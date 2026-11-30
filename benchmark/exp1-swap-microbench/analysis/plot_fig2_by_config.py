#!/usr/bin/env python3
"""Fig 2 (in-kernel eviction breakdown), one PNG per (access, rw).
Each PNG: 4 stacked bars = {4k,thp} x {private,shared}. Source: <results dir>/traces.jsonl
(bpftrace runs). Per-trial value = est_mean_ns/1e6, i.e. estimated TOTAL time (ms)
spent in that kernel function during the eviction (sum of count x bucket midpoint).
Bars = mean over trials (10); black ticks = std dev."""
import json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402
RES = common.results_dir(); FIG = common.figures_dir(RES)
THREADS = int(sys.argv[1]) if len(sys.argv) > 1 else 1
OUT = FIG
CONF = [(m, s) for m in ("4k", "thp") for s in ("private", "shared")]
LAB = {("4k","private"):"4K\nPrivate",("4k","shared"):"4K\nShared",
       ("thp","private"):"THP\nPrivate",("thp","shared"):"THP\nShared"}
SEG = [("unmap_latency_ns", ["unmap_latency_ns"], "Reverse mapping (try_to_unmap)", "#2b83ba", "white"),
       ("add_to_swap_latency_ns", ["add_to_swap_latency_ns"], "Swap allocation (add_to_swap)", "#abdda4", "black"),
       ("writepage_latency_ns", ["writepage_latency_ns"], "Writeback (swap_writepage)", "#fdae61", "black"),
       ("split", ["pmd_split_latency_ns", "split_list_latency_ns"], "THP splitting (pmd_split + split_list)", "#d7191c", "white")]

data = defaultdict(lambda: defaultdict(list))
for line in open(RES / "traces.jsonl"):
    if not line.strip(): continue
    e = json.loads(line)
    if e["threads"] != THREADS: continue
    h = e["bpftrace_histograms"]
    key = (e["access"], e["rw"], e["mode"], e["sharing"])
    for name, hs, *_ in SEG:
        data[key][name].append(sum(h.get(x, {}).get("est_mean_ns", 0) for x in hs) / 1e6)

plt.rcParams.update({"font.size": 10, "axes.grid": True, "grid.alpha": .3, "grid.linestyle": "--", "axes.axisbelow": True})
for access in ("linear", "random"):
    for rw in ("read", "write"):
        if not any(data[(access, rw, *c)] for c in CONF): continue  # not measured
        fig, ax = plt.subplots(figsize=(8, 6)); x = np.arange(4); bottom = np.zeros(4)
        for name, _, label, color, tc in SEG:
            v = np.array([np.mean(data[(access, rw, *c)][name] or [0]) for c in CONF])
            ax.bar(x, v, .6, bottom=bottom, label=label, color=color, edgecolor="black", lw=.8)
            for i, val in enumerate(v):
                if val > 1: ax.text(x[i], bottom[i] + val/2, f"{val:.0f}", ha="center", va="center", color=tc, fontsize=8, fontweight="bold")
            bottom += v
        n = [len(data[(access, rw, *c)]["unmap_latency_ns"]) for c in CONF]
        tot_sd = [np.std(np.sum([data[(access, rw, *c)][s[0]] for s in SEG], axis=0), ddof=1) if n[i] > 1 else 0 for i, c in enumerate(CONF)]
        ax.errorbar(x, bottom, yerr=tot_sd, fmt="none", ecolor="black", capsize=4, lw=1)
        for i in range(4): ax.text(x[i], bottom[i] + max(tot_sd[i], bottom.max()*.01) + bottom.max()*.01, f"{bottom[i]:.0f} ms\n(n={n[i]})", ha="center", va="bottom", fontsize=9, fontweight="bold")
        ax.set_xticks(x); ax.set_xticklabels([LAB[c] for c in CONF], fontweight="bold")
        ax.set_ylabel("Estimated time in kernel function per eviction (ms)")
        ax.set_title(f"In-kernel eviction breakdown: {access} / {rw} ({THREADS} thread{'s' if THREADS>1 else ''})", fontweight="bold", pad=40)
        ax.legend(loc="upper center", bbox_to_anchor=(.5, 1.13), ncol=2, framealpha=.95, fontsize=8)
        ax.set_ylim(0, bottom.max()*1.2); fig.tight_layout()
        p = OUT / f"fig2_kernel_eviction_breakdown_{access}_{rw}.png"; fig.savefig(p, dpi=200); plt.close(fig); print(p)
        print("  ", {LAB[c].replace("\n"," "): round(b) for c, b in zip(CONF, bottom)})
