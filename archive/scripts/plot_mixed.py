#!/usr/bin/env python3
"""PR with a mix of 2 MB / 4 KB pages at a fixed memory limit (one-off figure).
Usage: plot_mixed.py <run-gapbs-mixed summary.csv> <out.png>"""
import sys
import pandas as pd
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt

df = pd.read_csv(sys.argv[1])
trials = [c for c in df.columns if c.startswith("trial_")][1:]  # drop the first (cold) trial
df["t"] = df[trials].mean(axis=1)
INK, MUTED = "#191919", "#666666"
SER = {25: ("#257de0", "o"), 50: ("#f47230", "s")}
plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": INK, "xtick.color": MUTED,
                     "ytick.color": MUTED, "axes.edgecolor": "#cccccc", "axes.spines.top": False, "axes.spines.right": False})
fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.4))
for ax, col, scale, title, unit in ((axes[0], "t", 1, "Mean trial time", "seconds"),
                                    (axes[1], "tlb_ipis", 1e6, "TLB shootdown IPIs", "millions, whole run")):
    for lim, (c, m) in SER.items():
        d = df[df.limit_pct == lim].sort_values("huge_pct")
        ax.plot(d.huge_pct, d[col] / scale, color=c, marker=m, ms=8, lw=2, mec="white", mew=2, label=f"limit {lim}% of footprint")
        ax.set_xlim(-6, 114)
        for x in (0, 100):
            v = d[d.huge_pct == x][col].iloc[0] / scale
            up = (lim == 25)
            ax.annotate(f"{v:.1f}", (x, v), xytext=(0, 10) if up else ((22, -4) if x else (0, -19)), textcoords="offset points", ha="center", fontsize=9, color=MUTED)
    ax.set_title(title, loc="left", fontweight="bold"); ax.set_ylabel(unit); ax.set_xlabel("Share of 2 MB chunks backed by huge pages (%)")
    ax.set_xticks(sorted(df.huge_pct.unique())); ax.set_xticklabels([f"{x:g}" for x in sorted(df.huge_pct.unique())], fontsize=8.5)
    ax.set_ylim(0, df[col].max() / scale * 1.18); ax.grid(axis="y", color="#e6e6e6", lw=.8); ax.set_axisbelow(True)
h, l = axes[0].get_legend_handles_labels()
fig.legend(h, l, loc="upper right", ncol=2, frameon=False, bbox_to_anchor=(.99, .94))
fig.suptitle("PR, scale 25, 8 threads: more huge pages, less time and fewer shootdowns", x=.01, ha="left", fontweight="bold", y=.99)
fig.tight_layout(rect=(0, 0, 1, .91)); fig.savefig(sys.argv[2], dpi=200); print(sys.argv[2])
