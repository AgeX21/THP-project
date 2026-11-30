#!/usr/bin/env python3
"""Fig 3 (bpftrace per-call latency hierarchy) for linear/read, 1 thread.
2x2 panels = {4k,thp} x {private,shared}. Histograms are pooled over all trials
(bucket counts summed). Line = lowest..highest non-empty bucket, red dot = peak bucket."""
import json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
ACCESS, RW, THREADS = "linear", "read", 1
FUNCS = [("unmap_latency_ns","try_to_unmap (rmap)"),("add_to_swap_latency_ns","add_to_swap"),
         ("writepage_latency_ns","swap_writepage (outbound)"),("pmd_split_latency_ns","__split_huge_pmd"),
         ("split_list_latency_ns","split_huge_page_to_list"),("hermit_readahead_latency_ns","hermit_swapin_readahead"),
         ("swapin_latency_ns","do_swap_page (swap-in)")]
CONF = [("4k","private"),("4k","shared"),("thp","private"),("thp","shared")]
MULT = {"K":1e3,"M":1e6,"G":1e9}
def ns(s):
    s = s.strip(); return float(s[:-1])*MULT[s[-1].upper()] if s[-1].upper() in MULT else float(s)
def bounds(r):
    lo, hi = r.strip("[)").split(","); return ns(lo), ns(hi)

H = defaultdict(lambda: defaultdict(lambda: defaultdict(int))); N = defaultdict(int)
for line in open(ROOT/"results_swapin/traces.jsonl"):
    if not line.strip(): continue
    e = json.loads(line)
    if (e["access"], e["rw"], e["threads"]) != (ACCESS, RW, THREADS): continue
    c = (e["mode"], e["sharing"]); N[c] += 1
    for f, info in e["bpftrace_histograms"].items():
        for b in info["buckets"]: H[c][f][b["range"]] += b["count"]

plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": .3, "grid.linestyle": "--", "axes.axisbelow": True})
fig, axes = plt.subplots(2, 2, figsize=(15, 9), sharex=True)
for ax, c in zip(axes.flat, CONF):
    rows = []
    for key, disp in FUNCS:
        bk = {r: n for r, n in H[c][key].items() if n > 0}
        if not bk: continue
        rs = sorted(bk, key=lambda r: bounds(r)[0]); peak = max(bk, key=bk.get)
        rows.append((disp, max(bounds(rs[0])[0], 1), bounds(rs[-1])[1], sum(bounds(peak))/2, peak, sum(bk.values())/N[c]))
    for i, (d, lo, hi, m, p, calls) in enumerate(rows):
        ax.plot([lo, hi], [i, i], color="#2b83ba", lw=3, solid_capstyle="round")
        ax.scatter([m], [i], color="#d7191c", s=70, zorder=5)
        ax.text(hi*1.3, i, f"{calls:,.0f} calls/trial (peak {p})", va="center", fontsize=8, fontweight="bold")
    ax.set_xscale("log"); ax.set_yticks(range(len(rows))); ax.set_yticklabels([r[0] for r in rows], fontweight="bold")
    ax.set_ylim(len(rows)-.4, -.6); ax.set_xlim(100, 3e8)
    for v, l in [(1e3,"1 µs"),(1e4,"10 µs"),(1e5,"100 µs"),(1e6,"1 ms"),(1e7,"10 ms")]:
        ax.axvline(v, color="gray", ls=":", alpha=.6)
    ax.set_title(f"{c[0].upper()} {c[1]} (n={N[c]} trials)", fontweight="bold")
    if c[0] == "thp": ax.set_xlabel("Per-call latency (ns, log scale; dotted = 1µs/10µs/100µs/1ms/10ms)")
fig.suptitle(f"bpftrace per-call latency hierarchy: {ACCESS} / {RW} ({THREADS} thread)", fontweight="bold")
fig.tight_layout(); out = ROOT/"figures"/f"fig3_bpftrace_latency_hierarchy_{ACCESS}_{RW}.png"
fig.savefig(out, dpi=200); print(out)
