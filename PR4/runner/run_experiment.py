import argparse
import csv
import fcntl
import gzip
import hashlib
import json
import math
import os
import platform
import random
import re
import statistics
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
COMPOSE = ["docker", "compose", "--project-name", "pr4-threads"]
MODES = ("platform", "virtual")
ENDPOINTS = {"io": "http://sut:8080/io", "cpu": "http://sut:8080/cpu",
             "delay": "http://emulator:8081/delay"}
BASE_IMAGES = tuple(line.split()[1] for file in ("sut/Dockerfile", "emulator/Dockerfile")
                    for line in (ROOT / file).read_text().splitlines() if line.startswith("FROM "))


def utc():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, obj):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def command(*args, env=None, log=None, check=True):
    result = subprocess.run(args, cwd=ROOT, env=env, text=True, check=False,
                            stdout=log if log is not None else subprocess.PIPE,
                            stderr=subprocess.STDOUT if log is not None else subprocess.PIPE)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args)}: {result.stderr or result.stdout or 'see log'}")
    return result.returncode if log is not None else result.stdout.strip()


def load_config(path):
    data = json.loads(path.read_text())
    parent = data.pop("extends", None)
    if parent:
        return {**load_config(path.parent / parent), **data}
    return data


def cpu_digest(iterations):
    state = bytes(32)
    for _ in range(iterations):
        state = hashlib.sha256(state).digest()
    return state.hex()


CGROUP_SAMPLE = """
while IFS= read -r tick; do
    usage=
    anon=
    while read -r name value _; do
        if [ "$name" = usage_usec ]; then usage="$value"; break; fi
    done </sys/fs/cgroup/cpu.stat || exit 1
    while read -r name value _; do
        if [ "$name" = anon ]; then anon="$value"; break; fi
    done </sys/fs/cgroup/memory.stat || exit 1
    read -r memory </sys/fs/cgroup/memory.current || exit 1
    read -r uptime _ </proc/uptime || exit 1
    printf '%s %s %s %s\n' "$uptime" "$usage" "$anon" "$memory" || exit 1
done
"""


def capture_resources(container, output, stop):
    process = subprocess.Popen(
        ["docker", "exec", "-i", container, "sh", "-c", CGROUP_SAMPLE],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        with output.open("w") as file:
            while not stop.is_set():
                process.stdin.write("\n")
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    break
                uptime, usage, anon, memory = line.split()
                file.write(json.dumps({"at_unix": time.time(), "uptime_seconds": float(uptime),
                                       "usage_usec": int(usage), "anonymous_bytes": int(anon),
                                       "memory_bytes": int(memory)}) + "\n")
                stop.wait(0.5)
    except BrokenPipeError:
        pass
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.stdout.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def quantile(values, q):
    return statistics.quantiles(values, n=100, method="inclusive")[round(q * 100) - 1] if len(values) > 1 else values[0]


def read_samples(path, warmup, duration):
    origin = None
    started = 0
    outcomes = {"ok": 0, "error": 0, "timeout": 0}
    successes, drops = [], []
    with gzip.open(path, "rt", newline="") as stream:
        for sample in csv.DictReader(stream):
            name = sample["metric_name"]
            if name == "pr4_scenario_origin_ms":
                origin = float(sample["metric_value"]) / 1000
            elif name == "pr4_started":
                started += 1
            elif name == "pr4_outcome":
                outcome = sample["extra_tags"].split("outcome=", 1)[1].split("&", 1)[0]
                outcomes[outcome] += 1
            elif name == "pr4_success_ms":
                successes.append(float(sample["metric_value"]))
            elif name == "dropped_iterations":
                drops.append((int(sample["timestamp"]) / 1000, int(float(sample["metric_value"]))))
    if origin is None:
        raise ValueError("No timestamp for k6 scenario")
    start = origin + warmup
    end = start + duration
    return {
        "window_start": start, "window_end": end,
        "started": started, "completed": sum(outcomes.values()),
        "succeeded": outcomes["ok"], "timeouts": outcomes["timeout"],
        "successful_rps": outcomes["ok"] / duration,
        "error_fraction": (started - outcomes["ok"]) / started if started else None,
        "dropped_iterations": sum(count for at, count in drops if start <= at < end),
        **{f"p{p}_ms": quantile(successes, p / 100) if successes else None for p in (50, 95, 99)},
        "latency_count": len(successes),
    }


def summarize_resources(folder, metrics, resources, ids):
    summary = {}
    for service in ids:
        path = folder / f"{service}-cgroup.jsonl"
        points = [json.loads(line) for line in path.read_text().splitlines()]
        intervals = [(previous, current) for previous, current in zip(points, points[1:])
                     if metrics["window_start"] <= (previous["at_unix"] + current["at_unix"]) / 2 < metrics["window_end"]]
        cpu_cores = [(b["usage_usec"] - a["usage_usec"]) / 1e6 / (b["uptime_seconds"] - a["uptime_seconds"])
                     for a, b in intervals if b["uptime_seconds"] > a["uptime_seconds"]]
        summary[service] = {
            "samples": len(cpu_cores),
            "cpu_cores_mean": statistics.mean(cpu_cores) if cpu_cores else None,
            "cpu_quota_fraction_max": max(cpu_cores) / resources[service]["cpus"] if cpu_cores else None,
            "anonymous_mib_max": max((b["anonymous_bytes"] / 2**20 for _, b in intervals), default=None),
            "memory_mib_max": max((b["memory_bytes"] / 2**20 for _, b in intervals), default=None),
        }
    return summary


class Experiment:
    def __init__(self, cfg):
        self.cfg = cfg
        self.resources = cfg["resources"]
        self.digest = cpu_digest(cfg["cpu_iterations"])
        self.env = {**os.environ, "HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
        for key in ("delay_ms", "cpu_iterations", "upstream_timeout_ms", "platform_threads",
                    "platform_min_threads", "server_connections", "server_backlog", "java_options"):
            self.env[key.upper()] = str(cfg[key])
        for service, limits in self.resources.items():
            for key, value in limits.items():
                self.env[f"{service.upper()}_{key.upper()}"] = str(value)
        self.rng = random.Random(cfg["seed"])
        self.position = 0
        self.control_ceiling = 0

    def compose(self, *args, **kwargs):
        return command(*COMPOSE, *args, env=self.env, **kwargs)

    def prepare(self):
        if command("docker", "info", "--format", "{{.CgroupVersion}}") != "2":
            raise RuntimeError("The resource sampler requires a Docker daemon with cgroup v2.")
        self.compose("up", "-d", "--build", "emulator", "load")
        self.compose("build", "sut")
        self.compose("pull", "analysis")
        self.ids = {service: self.compose("ps", "-q", service) for service in ("emulator", "load")}
        self.ready("http://emulator:8081/health", "OK")

    def ready(self, url, expected):
        for _ in range(80):
            output = command("docker", "exec", self.ids["emulator"], "wget", "-qO-", "-T", "2",
                             url, check=False)
            try:
                if output == expected or (isinstance(expected, dict) and json.loads(output) == expected):
                    return
            except json.JSONDecodeError:
                pass
            time.sleep(0.25)
        raise RuntimeError(f"Readiness timeout: {url}")

    def start_sut(self, mode):
        self.env["VIRTUAL_THREADS"] = str(mode == "virtual").lower()
        self.compose("up", "-d", "--no-deps", "--force-recreate", "sut")
        self.ids["sut"] = self.compose("ps", "-q", "sut")
        self.ready("http://sut:8080/health", {"virtual": mode == "virtual"})

    def k6(self, script, variables, *flags, log):
        env = [part for key, value in variables.items() for part in ("-e", f"{key}={value}")]
        with log.open("w") as stream:
            return command("docker", "exec", *env, self.ids["load"], "k6", "run",
                           "--quiet", "--no-color", *flags, f"/work/{script}",
                           log=stream, check=False)

    def smoke(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        for mode in MODES:
            self.start_sut(mode)
            status = self.k6("smoke.js", {
                "EXPECT_VIRTUAL": self.env["VIRTUAL_THREADS"], "CPU_ITERATIONS": self.cfg["cpu_iterations"],
                "EXPECT_DIGEST": self.digest, "DELAY_MS": self.cfg["delay_ms"],
            }, log=folder / f"{mode}.log")
            if status:
                raise RuntimeError(f"Smoke failed in {mode}: {folder / (mode + '.log')}")
            print(f"Smoke {mode}: PASS", flush=True)

    def metadata(self):
        info = json.loads(command("docker", "info", "--format", "{{json .}}"))
        machine = {"os": platform.platform(), "arch": platform.machine(), "cpus": os.cpu_count()}
        if platform.system() == "Darwin":
            for key, sysctl in (("ram_bytes", "hw.memsize"), ("cpu_model", "machdep.cpu.brand_string")):
                machine[key] = command("sysctl", "-n", sysctl, check=False)
        elif Path("/proc/meminfo").is_file():
            machine["ram"] = Path("/proc/meminfo").read_text().splitlines()[0]
            machine["cpu_model"] = next((line.split(":", 1)[1].strip()
                                         for line in Path("/proc/cpuinfo").read_text().splitlines()
                                         if line.startswith("model name")), None)
        images = {}
        resolved = json.loads(self.compose("--profile", "tools", "config", "--format", "json"))["services"]
        service_refs = {service: resolved[service]["image"] for service in ("sut", "load", "emulator", "analysis")}
        for tag in service_refs.values():
            payload = command("docker", "image", "inspect", tag, check=False)
            if payload and json.loads(payload):
                image = json.loads(payload)[0]
                images[tag] = {key: image[key] for key in ("Id", "RepoDigests", "Os", "Architecture")}
            else:
                raise RuntimeError(f"No image identity for {tag}")
        return {
            "git_commit": command("git", "rev-parse", "--verify", "HEAD", check=False) or None,
            "git_dirty": bool(command("git", "status", "--porcelain", check=False)),
            "image_references": {"services": service_refs, "base": BASE_IMAGES},
            "images": images,
            "host": machine,
            "docker": {key: info.get(key) for key in ("ServerVersion", "NCPU", "MemTotal", "OSType",
                       "Architecture", "KernelVersion", "CgroupVersion", "Driver")},
            "compose_version": self.compose("version", "--short"),
            "jvm": command("docker", "exec", self.ids["sut"], "java", "--version"),
            "cpu_expected_digest": self.digest,
        }

    def run(self, phase, mode, workload, rate, repetition=0, label=None, attempt=0):
        cfg = self.cfg
        self.position += 1
        run_id = f"{self.position:03d}-{phase}-{mode}-{workload}-{rate}-b{repetition}-a{attempt}"
        folder = self.suite / "raw" / run_id
        folder.mkdir(parents=True)
        pilot = phase in {"pilot", "control"}
        warmup = cfg["pilot_warmup_seconds" if pilot else "warmup_seconds"]
        duration = cfg["pilot_duration_seconds" if pilot else "duration_seconds"]
        manifest = {
            **self.common, "run_id": run_id, "position": self.position, "phase": phase,
            "mode": mode, "workload": workload, "target_rps": rate, "repetition": repetition,
            "label": label, "attempt": attempt, "seed": cfg["seed"],
            "parameters": cfg, "warmup_seconds": warmup, "duration_seconds": duration,
            "started_at": utc(), "status": "in_progress", "control_ceiling_rps": self.control_ceiling,
        }
        write_json(folder / "manifest.json", manifest)
        print(run_id, flush=True)
        try:
            if workload != "delay":
                self.start_sut(mode)
                ids = self.ids.copy()
            else:
                ids = {service: self.ids[service] for service in ("load", "emulator")}
            manifest["containers"] = ids
            stop = threading.Event()
            workers = [threading.Thread(target=capture_resources,
                        args=(container, folder / f"{service}-cgroup.jsonl", stop), daemon=True)
                       for service, container in ids.items()]
            for worker in workers:
                worker.start()
            try:
                csv_path = folder / "k6.csv.gz"
                inside = "/results/" + csv_path.relative_to(RESULTS).as_posix()
                status = self.k6("experiment.js", {
                    "RPS": rate, "WARMUP_SECONDS": warmup, "DURATION_SECONDS": duration,
                    "CLIENT_TIMEOUT_MS": cfg["client_timeout_ms"], "TARGET": ENDPOINTS[workload],
                    "WORKLOAD": workload, "EXPECT_DIGEST": self.digest, "CPU_ITERATIONS": cfg["cpu_iterations"],
                    "PREALLOCATE_SECONDS": cfg["control_preallocate_seconds" if workload == "delay" else "preallocate_seconds"],
                    "EXPECT_VIRTUAL": "" if workload == "delay" else self.env["VIRTUAL_THREADS"],
                    "HEALTH": "http://emulator:8081/health" if workload == "delay" else "http://sut:8080/health",
                    "K6_CSV_TIME_FORMAT": "unix_milli",
                }, "--out", f"csv={inside}", log=folder / "k6.log")
            finally:
                stop.set()
                for worker in workers:
                    worker.join(timeout=2)
            if status:
                raise RuntimeError(f"k6 exit code {status}")
            metrics = read_samples(csv_path, warmup, duration)
            telemetry = summarize_resources(folder, metrics, self.resources, ids)
            reasons = []
            if abs(metrics["started"] / (rate * duration) - 1) > cfg["arrival_tolerance"] + 1e-12:
                reasons.append("arrival_deviation")
            if metrics["dropped_iterations"]:
                reasons.append("dropped_iterations")
            if metrics["started"] != metrics["completed"] or metrics["latency_count"] != metrics["succeeded"]:
                reasons.append("incomplete_raw")
            monitored = ["load", "emulator"] if workload != "cpu" else ["load"]
            for service in monitored:
                sample = telemetry[service]
                if sample["samples"] < max(1, duration // 3):
                    reasons.append(f"{service}_telemetry_missing")
                elif sample["cpu_quota_fraction_max"] >= cfg["control_cpu_limit"]:
                    reasons.append(f"{service}_cpu_saturated")
            if workload == "io" and rate > self.control_ceiling:
                reasons.append("emulator_capacity_unverified")
            quality = (metrics["p95_ms"] is not None
                       and metrics["p95_ms"] <= (cfg["delay_ms"] + cfg["emulator_extra_p95_ms"]
                                                 if workload == "delay" else cfg["p95_limit_ms"])
                       and metrics["error_fraction"] <= cfg["error_limit"])
            manifest.update(metrics=metrics, resources=telemetry, status="invalid" if reasons else "valid",
                            reasons=reasons, quality_pass=quality)
        except KeyboardInterrupt:
            manifest.update(status="interrupted", reasons=["runner_interrupted"], quality_pass=False,
                            finished_at=utc())
            write_json(folder / "manifest.json", manifest)
            raise
        except (RuntimeError, ValueError, OSError, KeyError) as error:
            manifest.update(status="invalid", reasons=[str(error)], quality_pass=False)
        manifest["finished_at"] = utc()
        write_json(folder / "manifest.json", manifest)
        quality_text = "pass" if manifest["quality_pass"] else "fail"
        print(f"  {manifest['status']} / {quality_text}"
              + (f" / {', '.join(manifest['reasons'])}" if manifest["reasons"] else ""), flush=True)
        return manifest

    def with_retries(self, phase, mode, workload, rate, repetition=0, label=None):
        for attempt in range(self.cfg["retries"] + 1):
            result = self.run(phase, mode, workload, rate, repetition, label, attempt)
            if result["status"] == "valid":
                break
        return result

    def pilot(self):
        cfg = self.cfg
        candidates = sorted(set(cfg["io_rps"] + cfg["pilot_rps"]))
        # Test the external path directly at the highest usable rate before stressing the SUT.
        self.compose("stop", "sut")
        for rate in reversed(candidates):
            control = self.with_retries("control", "emulator", "delay", rate)
            if control["status"] == "valid" and control["quality_pass"]:
                self.control_ceiling = rate
                break
        grids = {mode: set(cfg["io_rps"]) for mode in MODES}
        if not cfg["pilot_refinements"]:
            return grids
        for mode in MODES:
            low = high = None
            for rate in candidates:
                if rate > self.control_ceiling:
                    break
                result = self.with_retries("pilot", mode, "io", rate)
                if result["status"] != "valid":
                    break
                if not result["quality_pass"]:
                    high = rate
                    break
                low = rate
            if low is not None and high is not None:
                for _ in range(cfg["pilot_refinements"]):
                    if (high - low) / low <= cfg["relative_grid_step"] or high - low <= 1:
                        break
                    rate = (low + high) // 2
                    result = self.with_retries("pilot", mode, "io", rate)
                    if result["status"] != "valid":
                        break
                    if result["quality_pass"]:
                        low = rate
                    else:
                        high = rate
                grids[mode].update((low, high))
            elif low is not None:
                grids[mode].add(low)
            elif high is not None:
                grids[mode].add(high)
        return grids

    def execute(self):
        self.suite = RESULTS / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:6])
        self.suite.mkdir(parents=True)
        print(f"Results: {self.suite}", flush=True)
        self.smoke(self.suite / "smoke")
        self.common = self.metadata()
        write_json(self.suite / "configuration.json", self.cfg)
        write_json(self.suite / "environment.json", self.common)
        grids = self.pilot() if "io" in self.cfg["scenarios"] else {mode: set() for mode in MODES}
        count = self.cfg["aa_repetitions"]
        labels = ["A"] * (count // 2) + ["B"] * (count - count // 2)
        self.rng.shuffle(labels)
        for i, label in enumerate(labels, 1):
            self.with_retries("aa", "platform", "io", self.cfg["aa_rps"], i, label)
        conditions = []
        for mode in MODES:
            if "io" in self.cfg["scenarios"]:
                conditions.extend((mode, "io", rate) for rate in sorted(grids[mode]))
            if "cpu" in self.cfg["scenarios"]:
                conditions.extend((mode, "cpu", rate) for rate in self.cfg["cpu_rps"])
        blocks = []
        for _ in range(self.cfg["repetitions"]):
            block = conditions.copy()
            self.rng.shuffle(block)
            blocks.append(block)
        write_json(self.suite / "plan.json", {"blocks": blocks, "aa_labels": labels,
                                              "control_ceiling_rps": self.control_ceiling})
        for i, block in enumerate(blocks, 1):
            for mode, workload, rate in block:
                self.with_retries("main", mode, workload, rate, i)
        self.analyze(self.suite.name)
        if self.cfg["profile"] == "ci":
            with (self.suite / "processed" / "runs.csv").open() as stream:
                rows = {(row["phase"], row["mode"], row["workload"], row["target_rps"], row["repetition"]): row
                        for row in csv.DictReader(stream)}
            if not rows or any(row["status"] != "valid" or row["quality_pass"] != "True" for row in rows.values()):
                raise RuntimeError("CI load/telemetry smoke failed; see runs.csv")
        (RESULTS / "latest.txt").write_text(self.suite.name + "\n")

    def analyze(self, suite):
        with (RESULTS / suite / "analysis.log").open("w") as log:
            self.compose("--profile", "tools", "run", "--rm", "--no-deps", "analysis", suite, log=log)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("smoke", "experiment", "analyze"))
    parser.add_argument("--config", type=Path, default=ROOT / "configs" / "experiment.json")
    parser.add_argument("--suite", default="latest")
    args = parser.parse_args()
    RESULTS.mkdir(exist_ok=True)
    exp = Experiment(load_config(args.config))
    with (ROOT / ".runner.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another stand command is running in this checkout.")
        if args.action == "analyze":
            suite = (RESULTS / "latest.txt").read_text().strip() if args.suite == "latest" else args.suite
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", suite):
                parser.error("Invalid suite identifier.")
            exp.analyze(suite)
            return
        try:
            exp.prepare()
            if args.action == "smoke":
                exp.smoke(RESULTS / "smoke")
            else:
                exp.execute()
        finally:
            exp.compose("--profile", "tools", "down", check=False)


if __name__ == "__main__":
    main()
