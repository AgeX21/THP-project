#!/usr/bin/env python3
"""Fig 3 variant: per-call latency distribution of each kernel function (THP private).
Usage: plot_fig3_thp_private.py [mode sharing access rw threads]   default: thp private linear read 1
Each row = one function. Filled step = share of calls per power-of-two latency bucket
(pooled over trials), height scaled per row; p50/p99 are bucket upper bounds."""
import json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402
RES = common.results_dir(); FIG = common.figures_dir(RES)
a = sys.argv[1:]; MODE, SHARING, ACCESS, RW, THREADS = (a + ["thp","private","linear","read","1"][len(a):])[:5]; THREADS = int(THREADS)
FUNCS = [("unmap_latency_ns","try_to_unmap (rmap)"),("add_to_swap_latency_ns","add_to_swap"),
         ("writepage_latency_ns","swap_writepage"),("pmd_split_latency_ns","__split_huge_pmd"),
         ("split_list_latency_ns","split_huge_page_to_list"),("hermit_readahead_latency_ns","hermit_swapin_readahead"),
         ("swapin_latency_ns","do_swap_page")]
GROUP = {"unmap_latency_ns":"#2b83ba","add_to_swap_latency_ns":"#2b83ba","writepage_latency_ns":"#2b83ba",
         "pmd_split_latency_ns":"#d7191c","split_list_latency_ns":"#d7191c",
         "hermit_readahead_latency_ns":"#1a9641","swapin_latency_ns":"#1a9641"}
M = {"K":1e3,"M":1e6,"G":1e9}
def ns(s):
    s = s.strip(); return float(s[:-1])*M[s[-1].upper()] if s[-1].upper() in M else float(s)
def bnd(r): lo, hi = r.strip("[)").split(","); return ns(lo), ns(hi)
def fmt(v): return f"{v/1e3:g} µs" if v < 1e6 else f"{v/1e6:g} ms"

H = defaultdict(lambda: defaultdict(int)); n = 0
for line in open(RES / "traces.jsonl"):
    if not line.strip(): continue
    e = json.loads(line)
    if (e["mode"],e["sharing"],e["access"],e["rw"],e["threads"]) != (MODE,SHARING,ACCESS,RW,THREADS): continue
    n += 1
    for f, info in e["bpftrace_histograms"].items():
        for b in info["buckets"]: H[f][b["range"]] += b["count"]

plt.rcParams.update({"font.size": 10, "axes.grid": True, "grid.alpha": .3, "grid.linestyle": "--", "axes.axisbelow": True})
rows = [(k, d) for k, d in FUNCS if sum(H[k].values()) > 0]
fig, ax = plt.subplots(figsize=(11, 1 + 1.05*len(rows)))
for i, (k, d) in enumerate(rows):
    bk = sorted(((bnd(r), c) for r, c in H[k].items() if c > 0), key=lambda t: t[0][0])
    tot = sum(c for _, c in bk); frac = np.array([c/tot for _, c in bk]); cum = np.cumsum(frac)
    p50 = bk[int(np.searchsorted(cum, .5))][0][1]; p99 = bk[int(np.searchsorted(cum, .99))][0][1]
    base = len(rows) - 1 - i
    for ((lo, hi), _), f in zip(bk, frac):
        ax.fill_between([lo, hi], base, base + .85*f/frac.max(), step="pre", color=GROUP[k], alpha=.85, ec="black", lw=.5)
    ax.plot([bk[0][0][0], bk[-1][0][1]], [base, base], color="black", lw=.8)
    ax.text(1.01, base + .4, f"{tot/n:,.0f} calls/trial\np50 ≤ {fmt(p50)}   p99 ≤ {fmt(p99)}\npeak {max(frac)*100:.0f}% of calls",
            transform=ax.get_yaxis_transform(), va="center", fontsize=8.5)
ax.set_xscale("log"); ax.set_xlim(100, 1e6); ax.set_ylim(-.1, len(rows))
ax.set_yticks([len(rows)-1-i + .3 for i in range(len(rows))]); ax.set_yticklabels([d for _, d in rows], fontweight="bold")
ax.grid(axis="y", visible=False)
for v in (1e3, 1e4, 1e5): ax.axvline(v, color="gray", ls=":", alpha=.7)
ax.set_xticks([1e2,1e3,1e4,1e5,1e6]); ax.set_xticklabels(["100 ns","1 µs","10 µs","100 µs","1 ms"])
ax.set_xlabel("Per-call latency (log scale; bars = share of calls in each power-of-two bucket, scaled per row)")
ax.set_title(f"Per-call latency distribution: {MODE.upper()} {SHARING}, {ACCESS}/{RW}, {THREADS} thread (n={n} trials)", fontweight="bold")
fig.tight_layout(); fig.subplots_adjust(right=.79)
out = FIG/f"fig3_latency_distribution_{MODE}_{SHARING}_{ACCESS}_{RW}.png"; fig.savefig(out, dpi=200); print(out)
