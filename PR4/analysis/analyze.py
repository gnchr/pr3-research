import csv
import html
import itertools
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

METRICS = ("p50_ms", "p95_ms", "p99_ms", "successful_rps", "error_fraction", "sut_cpu_cores",
           "sut_anonymous_mib", "sut_memory_mib")
MODES = ("platform", "virtual")
COLORS = ("#075da8", "#c04b00", "#5a3b97", "#157054", "#862951", "#5b5f24")


def percentile(values, proportion):
    series = sorted(values)
    position = (len(series) - 1) * proportion
    left = int(position)
    right = min(left + 1, len(series) - 1)
    return series[left] + (series[right] - series[left]) * (position - left)


def interval(draws):
    return [percentile(draws, 0.025), percentile(draws, 0.975)] if draws else [None, None]


def write_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="") as stream:
        if fields:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


def flatten(manifest):
    row = {key: manifest.get(key) for key in ("run_id", "position", "phase", "mode", "workload",
           "target_rps", "repetition", "label", "attempt", "status", "quality_pass", "duration_seconds")}
    row["reasons"] = " | ".join(manifest.get("reasons", []))
    row.update(manifest.get("metrics", {}))
    if "started" in row:
        row["actual_started_rps"] = row["started"] / row["duration_seconds"]
    for service, sample in manifest.get("resources", {}).items():
        row[service + "_cpu_cores"] = sample["cpu_cores_mean"]
        row[service + "_cpu_quota_fraction_max"] = sample["cpu_quota_fraction_max"]
        row[service + "_anonymous_mib"] = sample["anonymous_mib_max"]
        row[service + "_memory_mib"] = sample["memory_mib_max"]
        row[service + "_samples"] = sample["samples"]
    return row


def summarize(groups, rng, samples):
    output = []
    for (workload, rate, mode), runs in sorted(groups.items()):
        for metric in METRICS:
            values = [run[metric] for run in runs if run.get(metric) is not None]
            if not values:
                continue
            draws = [statistics.median(rng.choices(values, k=len(values))) for _ in range(samples)] if len(values) > 1 else []
            lo, hi = interval(draws)
            output.append({"workload": workload, "target_rps": rate, "mode": mode, "metric": metric,
                           "n": len(values), "median": statistics.median(values),
                           "q1": percentile(values, 0.25), "q3": percentile(values, 0.75),
                           "iqr": percentile(values, 0.75) - percentile(values, 0.25),
                           "median_ci95_low": lo, "median_ci95_high": hi})
    return output


def paired_pvalue(values):
    observed = abs(sum(values))
    tolerance = 1e-10 * max(observed, 1)
    extreme = sum(abs(sum(sign * value for sign, value in zip(signs, values))) >= observed - tolerance
                  for signs in itertools.product((-1, 1), repeat=len(values)))
    return extreme / 2**len(values)


def compare(groups, rng, samples):
    output = []
    for workload, rate in sorted({(workload, rate) for workload, rate, _ in groups}):
        platform_runs = {r["repetition"]: r for r in groups.get((workload, rate, "platform"), [])}
        virtual_runs = {r["repetition"]: r for r in groups.get((workload, rate, "virtual"), [])}
        for metric in ("p95_ms", "successful_rps", "error_fraction"):
            pairs = [(platform_runs[block].get(metric), virtual_runs[block].get(metric))
                     for block in sorted(platform_runs.keys() & virtual_runs.keys())]
            differences = [vt - pt for pt, vt in pairs if pt is not None and vt is not None]
            if not differences:
                continue
            draws = [statistics.median(rng.choices(differences, k=len(differences)))
                     for _ in range(samples)] if len(differences) > 1 else []
            lo, hi = interval(draws)
            output.append({"workload": workload, "target_rps": rate, "metric": metric, "paired_n": len(differences),
                           "median_vt_minus_pt": statistics.median(differences), "ci95_low": lo,
                           "ci95_high": hi, "paired_dominance": sum((d > 0) - (d < 0) for d in differences) / len(differences),
                           "p_exact": paired_pvalue(differences) if 1 < len(differences) <= 16 else None})
    tested = sorted((row for row in output if row["p_exact"] is not None), key=lambda row: row["p_exact"])
    previous = 0
    for i, row in enumerate(tested):
        previous = max(previous, min(1, (len(tested) - i) * row["p_exact"]))
        row["p_holm"] = previous
    return output


def aa_check(rows):
    runs = [r for r in rows if r["phase"] == "aa" and r["status"] == "valid" and r.get("p95_ms") is not None]
    output = []
    for metric in ("p95_ms", "successful_rps", "error_fraction"):
        a = [r[metric] for r in runs if r["label"] == "A"]
        b = [r[metric] for r in runs if r["label"] == "B"]
        if min(len(a), len(b)) < 2:
            continue
        difference = statistics.median(b) - statistics.median(a)
        all_values = a + b
        noise = [abs(x - y) for x, y in itertools.combinations(all_values, 2)]
        extreme, permutations = 0, 0
        for indices in itertools.combinations(range(len(all_values)), len(a)):
            ga = set(indices)
            x = [v for i, v in enumerate(all_values) if i in ga]
            y = [v for i, v in enumerate(all_values) if i not in ga]
            extreme += abs(statistics.median(y) - statistics.median(x)) >= abs(difference) - 1e-12
            permutations += 1
        output.append({"metric": metric, "n_a": len(a), "n_b": len(b), "median_a": statistics.median(a),
                       "median_b": statistics.median(b), "median_b_minus_a": difference,
                       "p_permutation": extreme / permutations, "noise_pair_abs_q95": percentile(noise, 0.95)})
    return output


def stage_outcome(rates, runs_at_rate, required, repeats, step):
    points = []
    for rate in rates:
        runs = runs_at_rate(rate)
        state = "insufficient" if len(runs) != repeats else ("pass" if sum(r["quality_pass"] for r in runs) >= required else "fail")
        points.append((rate, state, runs))
    passed = [(rate, runs) for rate, state, runs in points if state == "pass"]
    if not passed:
        return {"status": "no_confirmed_rate"}
    low, runs = passed[-1]
    result = {"passing_target_rps": low, "capacity_successful_rps": statistics.median(r["successful_rps"] for r in runs)}
    next_ = next(((rate, state) for rate, state, _ in points if rate > low), None)
    if any(state == "fail" for rate, state, _ in points if rate < low):
        return {**result, "status": "nonmonotone"}
    if next_ is None or next_[1] != "fail":
        return {**result, "status": "upper_boundary_missing"}
    high = next_[0]
    result.update(failing_target_rps=high, relative_step=(high - low) / low)
    result["status"] = "bounded" if result["relative_step"] <= step + 1e-12 else "grid_too_coarse"
    return result


def estimate_capacity(groups, configured, cfg, rng):
    n = cfg["repetitions"]
    required = math.ceil(n * cfg["stable_fraction"])
    grids = {mode: sorted({rate for workload, rate, m in configured if workload == "io" and m == mode})
             for mode in MODES}
    original = {mode: stage_outcome(grids[mode], lambda rate: groups.get(("io", rate, mode), []),
                                    required, n, cfg["relative_grid_step"]) for mode in MODES}
    result = {"status": "undetermined", "required_qualities_per_level": required,
              "threshold_ratio": cfg["min_capacity_ratio"], "bootstrap_coverage": None}
    pt, vt = (original[mode] for mode in MODES)
    if pt.get("capacity_successful_rps") and vt.get("capacity_successful_rps"):
        result["observed_grid_ratio"] = vt["capacity_successful_rps"] / pt["capacity_successful_rps"]
    if pt["status"] != "bounded" or vt["status"] != "bounded" or n < 2:
        result["reason"] = "both_boundaries_required"
        return original, result
    by_block = { (mode, rate): {r["repetition"]: r for r in groups["io", rate, mode]}
                 for mode in MODES for rate in grids[mode] if ("io", rate, mode) in groups }
    blocks = range(1, n + 1)
    ratios, adjusted = [], []
    for _ in range(cfg["bootstrap_samples"]):
        draw = rng.choices(blocks, k=n)
        bootstrap = {}
        for mode in MODES:
            def at_rate(rate):
                block_rows = by_block.get((mode, rate), {})
                return [block_rows[i] for i in draw if i in block_rows]
            bootstrap[mode] = stage_outcome(grids[mode], at_rate, required, n, cfg["relative_grid_step"])
        p, v = (bootstrap[mode] for mode in MODES)
        if p["status"] == v["status"] == "bounded" and p["capacity_successful_rps"]:
            ratios.append(v["capacity_successful_rps"] / p["capacity_successful_rps"])
            adjusted.append(v["capacity_successful_rps"] / p["failing_target_rps"])
    coverage = len(ratios) / cfg["bootstrap_samples"]
    result["bootstrap_coverage"] = coverage
    if coverage < cfg["min_bootstrap_coverage"]:
        result["reason"] = "unstable_bootstrap_boundary"
        return original, result
    # Treat inconclusive resamples conservatively when building the one-sided bound.
    missing = cfg["bootstrap_samples"] - len(ratios)
    result["ratio_one_sided_low95"] = percentile(ratios + [0.0] * missing, 0.05)
    result["grid_adjusted_one_sided_low95"] = percentile(adjusted + [0.0] * missing, 0.05)
    result["status"] = ("supported" if result["grid_adjusted_one_sided_low95"] > cfg["min_capacity_ratio"]
                        else "not_supported")
    return original, result


def spearman(xs, ys):
    def ranks(values):
        by_value = defaultdict(list)
        for i, value in enumerate(sorted(values), 1):
            by_value[value].append(i)
        return [statistics.mean(by_value[value]) for value in values]
    if min(len(xs), len(set(xs)), len(set(ys))) < 2:
        return None
    return statistics.correlation(ranks(xs), ranks(ys))


def chart(path, title, xlabel, ylabel, series, kind, xmax=None):
    if not series:
        return
    width, height = 1180, 480
    left, top, right, bottom = 85, 52, 875, 395
    ys = [y for _, points in series for _, y in points]
    if not ys:
        return
    upper = max(ys) * 1.08 or 1
    max_x = xmax or max(x for _, points in series for x, _ in points)
    min_x = 0 if kind == "box" else min(x for _, points in series for x, _ in points)
    def screen_x(x):
        return left + (right - left) * (x - min_x) / max(1, max_x - min_x)
    def screen_y(y):
        return bottom - (bottom - top) * y / upper
    def line(x1, y1, x2, y2, color="#526073", stroke=1):
        return f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" stroke="{color}" stroke-width="{stroke}"/>'
    def label(x, y, value, anchor="start", size=14):
        return f'<text x="{x:.2f}" y="{y:.2f}" text-anchor="{anchor}" font-size="{size}">{html.escape(str(value))}</text>'
    elements = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
                '<rect width="100%" height="100%" fill="white"/>',
                '<g font-family="system-ui, sans-serif" fill="#192b3f">',
                label(left, 31, title, size=21), label(left, 49, ylabel, size=12)]
    for i in range(6):
        val = upper * i / 5
        yy = screen_y(val)
        elements.extend([line(left, yy, right, yy, "#dce4ec"), label(left - 10, yy + 4, f"{val:.1f}", "end", 12)])
    elements.append(line(left, top, left, bottom))
    if kind == "box":
        for i, (name, points) in enumerate(series, 1):
            color = COLORS[(i - 1) % len(COLORS)]
            x = screen_x(i)
            values = [value for _, value in points]
            q1, median, q3 = [percentile(values, q) for q in (0.25, 0.5, 0.75)]
            elements.extend([line(x, screen_y(min(values)), x, screen_y(max(values)), color),
                             f'<rect x="{x - 16:.2f}" y="{screen_y(q3):.2f}" width="32" height="{max(1, screen_y(q1) - screen_y(q3)):.2f}" fill="white" stroke="{color}"/>',
                             line(x - 16, screen_y(median), x + 16, screen_y(median), color, 2),
                             label(x, bottom + 21, i, "middle")])
            for j, value in enumerate(values):
                elements.append(f'<circle cx="{x + ((j * 11) % 25) - 12:.2f}" cy="{screen_y(value):.2f}" r="3" fill="{color}" opacity="0.62"/>')
    else:
        ticks = sorted({x for _, points in series for x, _ in points}) if kind == "curve" else range(0, int(max_x) + 1, max(1, int(max_x) // 8))
        for tick in ticks:
            if min_x <= tick <= max_x:
                elements.append(label(screen_x(tick), bottom + 21, tick, "middle"))
        for i, (_, points) in enumerate(series):
            color = COLORS[i % len(COLORS)]
            coords = " ".join(f"{screen_x(x):.2f},{screen_y(y):.2f}" for x, y in points)
            elements.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="1.5"/>')
            for x, y in points:
                elements.append(f'<circle cx="{screen_x(x):.2f}" cy="{screen_y(y):.2f}" r="2.8" fill="{color}"/>')
    for i, (name, _) in enumerate(series):
        color = COLORS[i % len(COLORS)]
        col, row = divmod(i, 15)
        yy = 62 + 20 * row
        x = right + 14 + col * 145
        elements.extend([line(x, yy - 4, x + 15, yy - 4, color, 3),
                         label(x + 21, yy, f"{i + 1}. {name}" if kind == "box" else name, size=11)])
    elements.extend([label((left + right) / 2, bottom + 45, xlabel, "middle"), "</g></svg>"])
    path.write_text("\n".join(elements) + "\n")


def plots(folder, groups, rows):
    trend = []
    for workload in ("io", "cpu"):
        subsets = [(rate, mode, runs) for (w, rate, mode), runs in sorted(groups.items()) if w == workload]
        boxes, series, curves = [], [], []
        for rate, mode, runs in subsets:
            label = f"{mode} / {rate} RPS"
            data = [(r["position"], r["p95_ms"]) for r in runs if r.get("p95_ms") is not None]
            if not data:
                continue
            boxes.append((label, data))
            series.append((label, sorted(data)))
            curves.append((label, [(p, statistics.median(r[f"p{p}_ms"] for r in runs if r.get(f"p{p}_ms") is not None))
                                   for p in (50, 95, 99)]))
            xs, ys = zip(*data)
            trend.append({"workload": workload, "target_rps": rate, "mode": mode, "n": len(data),
                          "spearman_run_order_p95": spearman(xs, ys)})
        chart(folder / f"{workload}-boxplot.svg", f"{workload.upper()} · p95 по прогонам",
              "Конфигурация", "p95, мс", boxes, "box", len(boxes) + 1)
        chart(folder / f"{workload}-percentiles.svg", f"{workload.upper()} · профили задержки",
              "Перцентиль", "Медиана перцентиля по прогонам, мс", curves, "curve")
        chart(folder / f"{workload}-stability.svg", f"{workload.upper()} · стабильность по порядку прогонов",
              "Порядковый номер прогона", "p95, мс", series, "order")
    aa = [(r["position"], r["p95_ms"]) for r in rows if r["phase"] == "aa" and r["status"] == "valid" and r.get("p95_ms") is not None]
    chart(folder / "aa-stability.svg", "A/A · платформенные потоки", "Порядковый номер прогона",
          "p95, мс", [("A/A", sorted(aa))] if aa else [], "order")
    return trend


def main():
    suite = Path("/results") / sys.argv[1]
    cfg = json.loads((suite / "configuration.json").read_text())
    plan = json.loads((suite / "plan.json").read_text())
    manifests = sorted((suite / "raw").glob("*/manifest.json"))
    rows = sorted((flatten(json.loads(path.read_text())) for path in manifests), key=lambda r: r["position"])
    groups = defaultdict(list)
    for row in rows:
        if row["phase"] == "main" and row["status"] == "valid":
            groups[row["workload"], row["target_rps"], row["mode"]].append(row)
    configured = {(workload, rate, mode) for block in plan["blocks"] for mode, workload, rate in block}
    rng = random.Random(cfg["seed"])
    out = suite / "processed"
    out.mkdir(exist_ok=True)
    write_csv(out / "runs.csv", rows)
    write_csv(out / "summary.csv", summarize(groups, rng, cfg["bootstrap_samples"]))
    write_csv(out / "comparisons.csv", compare(groups, rng, cfg["bootstrap_samples"]))
    write_csv(out / "aa.csv", aa_check(rows))
    write_csv(out / "stability.csv", plots(out, groups, rows))
    capacity, hypothesis = estimate_capacity(groups, configured, cfg, rng)
    write_csv(out / "capacity_estimates.csv", [{"mode": mode, **estimate} for mode, estimate in capacity.items()])
    (out / "hypothesis.json").write_text(json.dumps(hypothesis, indent=2) + "\n")
    print(f"{len(rows)} attempts; {sum(r['status'] == 'valid' for r in rows)} technically valid; "
          f"H1: {hypothesis['status']}")


if __name__ == "__main__":
    main()
