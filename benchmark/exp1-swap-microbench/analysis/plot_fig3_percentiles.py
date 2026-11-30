#!/usr/bin/env python3
"""Fig 3 variant: p50 / p99 / max per-call latency, all 4 configs in one panel.
Usage: plot_fig3_percentiles.py [access rw threads]   default: linear read 1
Dot = p50, thick bar = p50..p99, thin line + tick = up to the highest non-empty bucket.
Percentiles come from pooled power-of-two histograms (bucket geometric midpoint for
p50/p99, bucket upper bound for max), so each is only accurate to within ~2x."""
import json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402
RES = common.results_dir(); FIG = common.figures_dir(RES)
a = sys.argv[1:]; ACCESS, RW, THREADS = (a + ["linear","read","1"][len(a):])[:3]; THREADS = int(THREADS)
FUNCS = [("unmap_latency_ns","try_to_unmap"),("add_to_swap_latency_ns","add_to_swap"),
         ("writepage_latency_ns","swap_writepage"),("pmd_split_latency_ns","__split_huge_pmd"),
         ("split_list_latency_ns","split_huge_page_to_list"),("hermit_readahead_latency_ns","hermit_swapin_readahead"),
         ("swapin_latency_ns","do_swap_page")]
CONF = [("4k","private","4K private","#4575b4"),("4k","shared","4K shared","#91bfdb"),
        ("thp","private","THP private","#d73027"),("thp","shared","THP shared","#fc8d59")]
M = {"K":1e3,"M":1e6,"G":1e9}
def ns(s):
    s = s.strip(); return float(s[:-1])*M[s[-1].upper()] if s[-1].upper() in M else float(s)
def bnd(r): lo, hi = r.strip("[)").split(","); return ns(lo), ns(hi)

H = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
for line in open(RES / "traces.jsonl"):
    if not line.strip(): continue
    e = json.loads(line)
    if (e["access"], e["rw"], e["threads"]) != (ACCESS, RW, THREADS): continue
    for f, info in e["bpftrace_histograms"].items():
        for b in info["buckets"]: H[(e["mode"], e["sharing"])][f][b["range"]] += b["count"]

def stats(h):
    bk = sorted(((bnd(r), c) for r, c in h.items() if c > 0), key=lambda t: t[0][0])
    if not bk: return None
    cum = np.cumsum([c for _, c in bk]) / sum(c for _, c in bk)
    mid = lambda i: (max(bk[i][0][0], 1) * bk[i][0][1]) ** .5
    return mid(int(np.searchsorted(cum, .5))), mid(int(np.searchsorted(cum, .99))), bk[-1][0][1]

plt.rcParams.update({"font.size": 10, "axes.grid": True, "grid.alpha": .3, "grid.linestyle": "--", "axes.axisbelow": True})
fig, ax = plt.subplots(figsize=(10, 7.4)); gap = 1.0; off = np.linspace(-.3, .3, 4)
ticks = []
for i, (key, name) in enumerate(FUNCS):
    y0 = (len(FUNCS) - 1 - i) * gap; ticks.append(y0)
    if i % 2 == 0: ax.axhspan(y0 - .5, y0 + .5, color="gray", alpha=.08, lw=0)
    for (mode, sh, lab, col), o in zip(CONF, off[::-1]):
        s = stats(H[(mode, sh)][key])
        if s is None: continue
        p50, p99, mx = s; y = y0 + o
        ax.plot([p50, mx], [y, y], color=col, lw=1, alpha=.7)
        ax.plot([mx, mx], [y - .05, y + .05], color=col, lw=1.5)
        ax.plot([p50, p99], [y, y], color=col, lw=5, solid_capstyle="butt")
        ax.scatter([p50], [y], color=col, edgecolor="black", s=45, zorder=5)
ax.set_xscale("log"); ax.set_xlim(150, 5e5); ax.set_ylim(-.6, len(FUNCS) - .4)
ax.set_yticks(ticks); ax.set_yticklabels([n for _, n in FUNCS], fontweight="bold"); ax.grid(axis="y", visible=False)
ax.set_xticks([1e2,1e3,1e4,1e5]); ax.set_xticklabels(["100 ns","1 µs","10 µs","100 µs"])
ax.set_xlabel("Per-call latency (log scale)")
ax.legend(handles=[Line2D([0],[0],color=c,lw=5,label=l) for _,_,l,c in CONF] +
          [Line2D([0],[0],marker="o",color="w",markerfacecolor="gray",markeredgecolor="black",label="p50"),
           Line2D([0],[0],color="gray",lw=5,label="p50 → p99"),
           Line2D([0],[0],color="gray",lw=1,marker="|",label="→ max")], loc="upper center", bbox_to_anchor=(.5, -.09), ncol=7, framealpha=.95, fontsize=8.5, columnspacing=1.2, handlelength=1.6)
ax.set_title(f"Per-call latency percentiles: {ACCESS}/{RW}, {THREADS} thread", fontweight="bold")
fig.tight_layout(); out = FIG/f"fig3_latency_percentiles_{ACCESS}_{RW}.png"; fig.savefig(out, dpi=200); print(out)
