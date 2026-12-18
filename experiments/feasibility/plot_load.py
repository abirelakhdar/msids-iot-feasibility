"""Figure 8 of the architecture paper: the load test.

    python -m experiments.feasibility.plot_load

Reads results/load_rounds/medians.json (three runs of each configuration) and writes results/load_rounds/load.png (300 dpi) and
load.svg: the median 99th percentile of latency against the rate offered, one line
per configuration, with a bar from the lowest to the highest of the three runs, on
a logarithmic scale, with the one-second wait of the gateway after which a request
is refused (fail-closed). Colours are those of Figure 7 (plot.py).
"""
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from experiments.feasibility.plot import ACCENT, EDGE, INK, MUTED  # noqa: E402

OUT = Path("results/load_rounds")
STYLE = {("svm", 1): dict(color=ACCENT, marker="o", label="1 IDMS copy, SVM"),
         ("svm", 2): dict(color=INK, marker="s", label="2 IDMS copies, SVM"),
         ("svm", 3): dict(color=EDGE, marker="^", ls="--", label="3 IDMS copies, SVM"),
         ("none", 1): dict(color=MUTED, marker="D", ls=":", label="1 IDMS copy, no detector")}
SHIFT = {("svm", 1): 0.97, ("svm", 2): 0.99, ("svm", 3): 1.01, ("none", 1): 1.03}  # keeps the bars apart


def main() -> None:
    rows = json.loads((OUT / "medians.json").read_text(encoding="utf-8"))
    plt.rcParams.update({"font.family": "Arial", "font.size": 9})
    fig, ax = plt.subplots(figsize=(6.3, 3.0))
    for key, style in STYLE.items():
        # rates reached by at least two of the three runs
        mine = [r for r in rows if (r["detector"], r["copies"]) == key and r["runs"] >= 2 and r["latency_p99_ms"]]
        x = [r["rate"] * SHIFT[key] for r in mine]
        y = [r["latency_p99_ms"]["median"] / 1000 for r in mine]
        low = [v - r["latency_p99_ms"]["low"] / 1000 for v, r in zip(y, mine)]
        high = [r["latency_p99_ms"]["high"] / 1000 - v for v, r in zip(y, mine)]
        ax.errorbar(x, y, yerr=[low, high], lw=1.4, ms=5, capsize=2.5, elinewidth=0.9,
                    **{"ls": "-", **style})
    ax.axhline(1.0, color=MUTED, lw=0.8)
    ax.text(22, 1.1, "1 s", fontsize=7.5, color=EDGE)
    ax.axvspan(140, 215, color="#f1f1f1", zorder=0)
    ax.text(177, 0.065, "the laptop is\nsaturated", fontsize=7.5, color=EDGE, ha="center", va="bottom")
    ax.set_xlim(20, 215)
    ax.set_yscale("log")
    ax.set_ylim(0.05, 40)
    ax.set_xticks([25, 50, 100, 150, 200])
    ax.set_xlabel("Requests per second offered")
    ax.set_ylabel("99th percentile of latency (s)")
    ax.grid(color="#e5e5e5", lw=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.legend(loc="upper left", bbox_to_anchor=(1.01, 1.0), frameon=False, fontsize=8)
    fig.tight_layout()
    for ext in ("png", "svg"):
        fig.savefig(OUT / f"load.{ext}", dpi=300, bbox_inches="tight")
    print("wrote", OUT / "load.png")


if __name__ == "__main__":
    main()
