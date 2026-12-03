import csv
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RESULTS = Path("/results")
EVIDENCE = Path("/evidence")
CLIENT_METRICS = (
    "p50_ms", "p95_ms", "p99_ms", "successful_rps", "error_fraction", "started",
    "completed", "succeeded", "timeouts", "dropped_iterations",
)
RESOURCES = ("sut", "load", "emulator")
RESOURCE_COLUMNS = {"cpu_cores_mean": "cpu_cores", "cpu_quota_fraction_max": "cpu_quota_fraction_max",
                    "memory_mib_max": "memory_mib"}


def sample(metric, labels, value):
    values = ",".join(f"{key}={json.dumps(str(val), ensure_ascii=False)}" for key, val in labels.items())
    return f"{metric}{{{values}}} {value}"


def export_attempt(suite, run, measurements):
    labels = {"suite": suite,
              **{name: run[name] for name in ("run_id", "phase", "mode", "workload", "target_rps", "status")}}
    quality = run.get("quality_pass")
    yield sample("pr4_run_info", {**labels, "quality": str(quality).lower() if quality not in (None, "") else "pending",
                                 "attempt": run["attempt"]}, 1)
    for metric, value in measurements.items():
        if value not in (None, "") and math.isfinite(float(value)):
            yield sample("pr4_run_measurement", {**labels, "metric": metric}, value)


def export(root, evidence):
    yield "# HELP pr4_run_info One recorded PR4 attempt."
    yield "# TYPE pr4_run_info gauge"
    yield "# HELP pr4_run_measurement Per-attempt measurements in the units indicated by the metric label."
    yield "# TYPE pr4_run_measurement gauge"
    live = set()
    for manifest in sorted(root.glob("*/raw/*/manifest.json")):
        run = json.loads(manifest.read_text())
        suite = manifest.parents[2].name
        live.add(suite)
        client = run.get("metrics", {})
        measurements = {name: client.get(name) for name in CLIENT_METRICS}
        if "started" in client:
            measurements["started_rps"] = client["started"] / run["duration_seconds"]
        for service, resource in run.get("resources", {}).items():
            measurements[f"{service}_cpu_cores_mean"] = resource.get("cpu_cores_mean")
            measurements[f"{service}_cpu_quota_fraction_max"] = resource.get("cpu_quota_fraction_max")
            measurements[f"{service}_memory_mib_max"] = resource.get("memory_mib_max", resource.get("working_set_mib_max"))
        yield from export_attempt(suite, run, measurements)
    for snapshot in sorted(evidence.glob("*/runs.csv")):
        suite = snapshot.parent.name
        if suite in live:
            continue
        with snapshot.open(newline="") as stream:
            for run in csv.DictReader(stream):
                measurements = {name: run.get(name) for name in CLIENT_METRICS}
                measurements["started_rps"] = run.get("actual_started_rps")
                for service in RESOURCES:
                    for metric, column in RESOURCE_COLUMNS.items():
                        measurements[f"{service}_{metric}"] = run.get(f"{service}_{column}")
                yield from export_attempt(suite, run, measurements)


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = ("\n".join(export(RESULTS, EVIDENCE)) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9101), MetricsHandler).serve_forever()
