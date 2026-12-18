"""Load test repeated under controlled conditions.

    python -m experiments.feasibility.load_rounds

Three rounds of the four configurations of load.py, the order rotated each round,
five minutes of rest between configurations, and a speed check of the laptop
before each rate: a fixed Python computation, median of 5 timings, against a
reference taken at the start with the stack down. If a check is more than 15%
slower than the reference, the test waits 60 s and checks again, up to 10 minutes;
a rate run on a laptop still slow is marked "slowed".

Writes results/load_rounds/summary.json (every run) and medians.json (median,
lowest and highest of the three runs, per configuration and rate).
"""
import json
import os
import platform
import statistics
import subprocess
import time
from pathlib import Path

from experiments.feasibility import load

OUT = Path("results/load_rounds")
ROUNDS = [
    [("svm", 1), ("svm", 2), ("svm", 3), ("none", 1)],
    [("none", 1), ("svm", 1), ("svm", 2), ("svm", 3)],
    [("svm", 3), ("none", 1), ("svm", 1), ("svm", 2)],
]
REST = 300.0
TOLERANCE = 1.15
WAIT, MAX_WAIT = 60.0, 600.0


def timing() -> float:
    """Seconds for a fixed arithmetic loop: the same work every time."""
    begin = time.perf_counter()
    total = 0
    for i in range(2_000_000):
        total += i * i % 7
    return time.perf_counter() - begin


def speed() -> float:
    return statistics.median(timing() for _ in range(5))


def checker(reference: float):
    def before_rate() -> dict:
        waited, value = 0.0, speed()
        while value > reference * TOLERANCE and waited < MAX_WAIT:
            time.sleep(WAIT)
            waited += WAIT
            value = speed()
        ratio = round(value / reference, 3)
        print(f"  speed check {ratio} (waited {waited:.0f} s)", flush=True)
        return {"ratio_to_reference": ratio, "waited_s": waited, "slowed": value > reference * TOLERANCE}
    return before_rate


def summarize(runs: list[dict]) -> list[dict]:
    out = []
    for detector, copies in ROUNDS[0]:
        mine = [r for r in runs if r["detector"] == detector and r["idms_copies"] == copies]
        for rate in load.RATES:
            levels = [lv for r in mine for lv in r["levels"] if lv["offered_per_s"] == rate]
            if not levels:
                continue

            def spread(values):
                return {"median": round(statistics.median(values), 1), "low": min(values), "high": max(values)}

            row = {"detector": detector, "copies": copies, "rate": rate, "runs": len(levels),
                   "slowed": sum(lv.get("speed_check", {}).get("slowed", False) for lv in levels),
                   "answered_per_s": spread([lv["answered_per_s"] for lv in levels]),
                   "errors_share": spread([lv["errors_share"] for lv in levels])}
            timed = [lv for lv in levels if lv["latency_ms"]]
            for key in ("median", "p95", "p99"):
                row[f"latency_{key}_ms"] = spread([lv["latency_ms"][key] for lv in timed]) if timed else None
            for service in ("idms", "gateway", "sgms", "dcms", "umms"):
                # with several copies, the IDMS value is the sum of the copies
                values = [sum(c["cpu_percent_mean"] for name, c in lv["containers"].items()
                              if name.startswith(service)) for lv in levels]
                row[f"cpu_{service}"] = spread([round(v, 1) for v in values])
            out.append(row)
    return out


def main() -> None:
    subprocess.run([*load.COMPOSE, "down", "--remove-orphans"], check=True, capture_output=True)
    reference = statistics.median(speed() for _ in range(5))
    print(f"reference speed check {reference:.3f} s", flush=True)
    runs, all_rows = [], []
    OUT.mkdir(parents=True, exist_ok=True)
    first = True
    for number, order in enumerate(ROUNDS, 1):
        for detector, copies in order:
            if not first:
                subprocess.run([*load.COMPOSE, "down", "--remove-orphans"], check=True, capture_output=True)
                time.sleep(REST)
            first = False
            print(f"round {number}: {detector} x{copies}", flush=True)
            result = load.configuration(detector, copies, all_rows, checker(reference))
            result["round"] = number
            runs.append(result)
            # written after every configuration, so that a stop keeps what was done
            (OUT / "summary.json").write_text(json.dumps({
                "machine": {"system": platform.platform(), "logical_cpus": os.cpu_count(),
                            "python": platform.python_version()},
                "reference_speed_check_s": round(reference, 4), "tolerance": TOLERANCE,
                "rest_s": REST, "rounds": ROUNDS, "runs": runs}, indent=1), encoding="utf-8")
    subprocess.run([*load.COMPOSE, "down", "--remove-orphans"], check=True, capture_output=True)
    medians = summarize(runs)
    (OUT / "medians.json").write_text(json.dumps(medians, indent=1), encoding="utf-8")
    for row in medians:
        print(row["detector"], row["copies"], row["rate"], "runs", row["runs"], "slowed", row["slowed"],
              "p99", row["latency_p99_ms"], "err", row["errors_share"]["median"],
              "cpu idms/gw/sgms", row["cpu_idms"]["median"], row["cpu_gateway"]["median"],
              row["cpu_sgms"]["median"], flush=True)


if __name__ == "__main__":
    main()
