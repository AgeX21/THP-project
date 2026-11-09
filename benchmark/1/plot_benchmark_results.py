#!/usr/bin/env python3
"""
plot_benchmark_results.py - Generates 3 Academic Figures for Thesis
Figure 1: Macro Wall-Clock Breakdown (Population on top, segmented labels)
Figure 2: In-Kernel Eviction Breakdown (Annotated segments)
Figure 3: True bpftrace Per-Call Latency Spectrum (Log scale with invocation volume)
"""

import os
import sys
import json
import csv
import math
from pathlib import Path
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

RESULTS_DIR = Path("./results")
MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

plt.rcParams.update({
    "font.size": 11,
    "font.family": "serif",
    "axes.labelsize": 12,
    "axes.titlesize": 13,
    "xtick.labelsize": 11,
    "ytick.labelsize": 11,
    "legend.fontsize": 10,
    "figure.dpi": 300,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "grid.linestyle": "--"
})

def compute_stats(vals):
    n = len(vals)
    if n == 0: return {"mean": 0.0, "std": 0.0, "n": 0}
    mean = sum(vals) / n
    std = math.sqrt(sum((x - mean) ** 2 for x in vals) / (n - 1)) if n > 1 else 0.0
    return {"mean": mean, "std": std, "n": n}

def parse_and_aggregate():
    if not MACRO_CSV.exists():
        sys.exit(f"Error: {MACRO_CSV} not found!")

    # 1. Parse Macro CSV (bare runs for unperturbed wall-clock timings)
    macro_data = defaultdict(lambda: defaultdict(list))
    with open(MACRO_CSV, "r") as f:
        for r in csv.DictReader(f):
            if r["run_type"] == "bare":
                cfg = f"{r['mode']}_{r['sharing']}"
                macro_data[cfg]["pop_ms"].append(float(r["pop_ms"]))
                macro_data[cfg]["evict_ms"].append(float(r["evict_ms"]))
                macro_data[cfg]["swapin_ms"].append(float(r["swapin_ms"]))
                macro_data[cfg]["total_ms"].append(float(r["total_ms"]))

    # 2. Parse Traces JSONL
    bpf_data = defaultdict(lambda: defaultdict(list))
    bpf_histograms = defaultdict(dict)

    if TRACES_JSONL.exists():
        with open(TRACES_JSONL, "r") as f:
            for line in f:
                if not line.strip(): continue
                e = json.loads(line)
                cfg = f"{e['mode']}_{e['sharing']}"
                hists = e.get("bpftrace_histograms", {})

                for raw_name, info in hists.items():
                    name = raw_name.replace("_latency_ns", "").replace("_ns", "")
                    mean_ms = info.get("est_mean_ns", 0.0) / 1e6
                    bpf_data[cfg][name].append(mean_ms)
                    # Keep latest detailed histogram buckets for Fig 3
                    bpf_histograms[cfg][name] = info

    return macro_data, bpf_data, bpf_histograms

# =============================================================================
# FIGURE 1: Macro Execution Breakdown (Population ON TOP)
# =============================================================================
def plot_figure_1(macro_data):
    configs = ["4k_private", "4k_shared", "thp_private", "thp_shared"]
    labels = ["4K Private", "4K Shared", "THP Private", "THP Shared"]

    pop_means, pop_stds = [], []
    evict_means, evict_stds = [], []
    swapin_means, swapin_stds = [], []

    for cfg in configs:
        pop_means.append(compute_stats(macro_data[cfg]["pop_ms"])["mean"])
        pop_stds.append(compute_stats(macro_data[cfg]["pop_ms"])["std"])
        evict_means.append(compute_stats(macro_data[cfg]["evict_ms"])["mean"])
        evict_stds.append(compute_stats(macro_data[cfg]["evict_ms"])["std"])
        swapin_means.append(compute_stats(macro_data[cfg]["swapin_ms"])["mean"])
        swapin_stds.append(compute_stats(macro_data[cfg]["swapin_ms"])["std"])

    x = np.arange(len(labels))
    width = 0.55

    fig, ax = plt.subplots(figsize=(8.0, 5.2))

    # STACK ORDER REQUESTED:
    # 1. Bottom: Swap-In
    # 2. Middle: Eviction
    # 3. Top:    Population (Dirtying)
    bottom_evict = np.array(swapin_means)
    bottom_pop = bottom_evict + np.array(evict_means)

    bar_swapin = ax.bar(x, swapin_means, width, label="Swap-In (Major Faults)", color="#74add1", edgecolor="black", linewidth=0.8)
    bar_evict  = ax.bar(x, evict_means, width, bottom=bottom_evict, label="Eviction (Swap-Out)", color="#f46d43", edgecolor="black", linewidth=0.8)
    bar_pop    = ax.bar(x, pop_means, width, bottom=bottom_pop, yerr=pop_stds, capsize=4,
                         label="Population (Dirtying)", color="#4575b4", edgecolor="black", linewidth=0.8)

    # Annotate section durations inside each segment
    for i in range(len(labels)):
        # Inside Swap-In
        ax.text(x[i], swapin_means[i] / 2, f"{swapin_means[i]:.0f} ms", ha="center", va="center", color="black", fontsize=10, fontweight="bold")
        # Inside Eviction
        ax.text(x[i], bottom_evict[i] + (evict_means[i] / 2), f"{evict_means[i]:.0f} ms", ha="center", va="center", color="white", fontsize=10, fontweight="bold")
        # Inside Population
        ax.text(x[i], bottom_pop[i] + (pop_means[i] / 2), f"{pop_means[i]:.0f} ms", ha="center", va="center", color="white", fontsize=10, fontweight="bold")
        # Total on Top
        total = swapin_means[i] + evict_means[i] + pop_means[i]
        ax.text(x[i], total + 45, f"{total:.0f} ms", ha="center", va="bottom", fontsize=11, fontweight="bold")

    ax.set_ylabel("Wall-Clock Execution Time (ms)")
    ax.set_title("Macro Execution Breakdown (1 GB Footprint over Hermit)", pad=15, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, 1.15), ncol=3, framealpha=0.95)
    ax.set_ylim(0, max(bottom_pop + np.array(pop_means)) * 1.22)

    fig.tight_layout()
    plt.savefig(RESULTS_DIR / "fig1_macro_execution_breakdown.png")
    plt.savefig(RESULTS_DIR / "fig1_macro_execution_breakdown.pdf")
    plt.close()
    print("[+] Saved Figure 1: Macro Execution Breakdown (Population on Top).")

# =============================================================================
# FIGURE 2: In-Kernel Eviction Breakdown (With Section Durations)
# =============================================================================
def plot_figure_2(bpf_data):
    configs = ["4k_private", "4k_shared", "thp_private", "thp_shared"]
    labels = ["4K Private", "4K Shared", "THP Private", "THP Shared"]

    unmap_vals, alloc_vals, write_vals, split_vals = [], [], [], []

    for cfg in configs:
        u = compute_stats(bpf_data[cfg].get("unmap", []))["mean"]
        a = compute_stats(bpf_data[cfg].get("add_to_swap", []))["mean"]
        w = compute_stats(bpf_data[cfg].get("writepage", []))["mean"]
        pmd = compute_stats(bpf_data[cfg].get("pmd_split", []))["mean"]
        spl = compute_stats(bpf_data[cfg].get("split_list", []))["mean"]

        unmap_vals.append(u)
        alloc_vals.append(a)
        write_vals.append(w)
        split_vals.append(pmd + spl)

    x = np.arange(len(labels))
    width = 0.55

    fig, ax = plt.subplots(figsize=(8.0, 5.2))

    b_alloc = np.array(unmap_vals)
    b_write = b_alloc + np.array(alloc_vals)
    b_split = b_write + np.array(write_vals)

    ax.bar(x, unmap_vals, width, label="Reverse Mapping (try_to_unmap)", color="#2b83ba", edgecolor="black", linewidth=0.8)
    ax.bar(x, alloc_vals, width, bottom=b_alloc, label="Swap Allocation (add_to_swap)", color="#abdda4", edgecolor="black", linewidth=0.8)
    ax.bar(x, write_vals, width, bottom=b_write, label="Outbound Writeback (swap_writepage)", color="#fdae61", edgecolor="black", linewidth=0.8)
    ax.bar(x, split_vals, width, bottom=b_split, label="THP Splitting (__split_huge_pmd + split_page)", color="#d7191c", edgecolor="black", linewidth=0.8)

    totals = b_split + np.array(split_vals)

    # Annotate section numbers
    for i in range(len(labels)):
        ax.text(x[i], unmap_vals[i] / 2, f"{unmap_vals[i]:.0f}ms", ha="center", va="center", color="white", fontsize=9, fontweight="bold")
        ax.text(x[i], b_alloc[i] + (alloc_vals[i] / 2), f"{alloc_vals[i]:.0f}ms", ha="center", va="center", color="black", fontsize=9, fontweight="bold")
        ax.text(x[i], b_write[i] + (write_vals[i] / 2), f"{write_vals[i]:.0f}ms", ha="center", va="center", color="black", fontsize=9, fontweight="bold")
        if split_vals[i] > 1.0:
            ax.text(x[i], b_split[i] + (split_vals[i] / 2), f"{split_vals[i]:.0f}ms", ha="center", va="center", color="white", fontsize=9, fontweight="bold")
        # Total
        ax.text(x[i], totals[i] + 8, f"{totals[i]:.1f} ms", ha="center", va="bottom", fontsize=11, fontweight="bold")

    ax.set_ylabel("In-Kernel Eviction Latency (ms)")
    ax.set_title("In-Kernel Eviction Breakdown: 4K vs. 2MB THP", pad=15, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, 1.15), ncol=2, framealpha=0.95)
    ax.set_ylim(0, max(totals) * 1.25)

    fig.tight_layout()
    plt.savefig(RESULTS_DIR / "fig2_kernel_eviction_breakdown.png")
    plt.savefig(RESULTS_DIR / "fig2_kernel_eviction_breakdown.pdf")
    plt.close()
    print("[+] Saved Figure 2: In-Kernel Eviction Breakdown with Section Durations.")

# =============================================================================
# FIGURE 3: The True bpftrace Graph — Per-Call Latency Spectrum (Log Scale)
# =============================================================================
def plot_figure_3(bpf_histograms):
    """
    Plots the true histogram distribution of each probed function:
    - Min bucket bound to Max bucket bound (Range line)
    - Mode bucket (Peak marker)
    - Invocation count annotations
    On a Logarithmic Nanosecond/Microsecond time scale!
    """
    cfg = "thp_private" if "thp_private" in bpf_histograms else list(bpf_histograms.keys())[0]
    hists = bpf_histograms[cfg]

    funcs = [
        ("unmap", "try_to_unmap (rmap)"),
        ("add_to_swap", "add_to_swap_profiling"),
        ("writepage", "swap_writepage (outbound)"),
        ("pmd_split", "__split_huge_pmd"),
        ("split_list", "split_huge_page_to_list"),
        ("hermit_readahead", "hermit_swapin_readahead"),
        ("swapin", "do_swap_page_profiling")
    ]

    plot_rows = []
    for key, display_name in funcs:
        info = hists.get(key)
        if not info or info.get("invocations", 0) == 0:
            continue

        buckets = info.get("buckets", [])
        if not buckets:
            continue

        # Extract per-call bounds from non-zero buckets
        non_zero_buckets = [b for b in buckets if b["count"] > 0]
        if not non_zero_buckets:
            continue

        def parse_bound(b_str):
            m = {'K': 1024, 'M': 1048576, 'G': 1073741824}
            s = b_str.strip("[]() ")
            low_s, high_s = [x.strip() for x in s.split(",")]
            def to_ns(val):
                if val[-1] in m: return float(val[:-1]) * m[val[-1]]
                return float(val)
            return to_ns(low_s), to_ns(high_s)

        first_low, _ = parse_bound(non_zero_buckets[0]["range"])
        _, last_high = parse_bound(non_zero_buckets[-1]["range"])
        mode_low, mode_high = parse_bound(info["mode_bucket"])
        mode_mid = (mode_low + mode_high) / 2.0

        plot_rows.append({
            "name": display_name,
            "calls": info["invocations"],
            "min_ns": max(first_low, 1.0),
            "max_ns": last_high,
            "mode_ns": mode_mid,
            "mode_str": info["mode_bucket"]
        })

    if not plot_rows:
        print("[-] Notice: Insufficient histogram buckets for Figure 3.")
        return

    fig, ax = plt.subplots(figsize=(9.0, 5.0))
    y_pos = np.arange(len(plot_rows))

    for idx, r in enumerate(plot_rows):
        # Draw full min-to-max latency spread as a floating horizontal span
        ax.plot([r["min_ns"], r["max_ns"]], [idx, idx], color="#2b83ba", linewidth=3, solid_capstyle="round")
        # Draw Peak Mode Marker
        ax.scatter([r["mode_ns"]], [idx], color="#d7191c", s=100, zorder=5)
        # Annotate invocation volume on the right
        ax.text(r["max_ns"] * 1.3, idx, f"{r['calls']:,} calls (Peak: {r['mode_str']})",
                va="center", fontsize=9.5, fontweight="bold", color="#333333")

    ax.set_xscale("log")
    ax.set_yticks(y_pos)
    ax.set_yticklabels([r["name"] for r in plot_rows], fontweight="bold")
    ax.set_xlabel("Per-Call Execution Latency (Nanoseconds, Log Scale)")
    ax.set_title(f"Micro-Architectural Latency Hierarchy & Dispersion ({cfg.upper()})", pad=12, fontweight="bold")

    # Custom time milestone labels on log scale
    ax.axvline(1_000, color="gray", linestyle=":", alpha=0.6)
    ax.text(1_000, len(plot_rows) - 0.4, "1 μs", color="gray", fontsize=9, ha="center")
    ax.axvline(10_000, color="gray", linestyle=":", alpha=0.6)
    ax.text(10_000, len(plot_rows) - 0.4, "10 μs", color="gray", fontsize=9, ha="center")
    ax.axvline(100_000, color="gray", linestyle=":", alpha=0.6)
    ax.text(100_000, len(plot_rows) - 0.4, "100 μs", color="gray", fontsize=9, ha="center")

    ax.set_xlim(100, 10_000_000)
    ax.set_ylim(-0.8, len(plot_rows) + 0.2)

    # Custom legend
    from matplotlib.lines import Line2D
    legend_elements = [
        Line2D([0], [0], color="#2b83ba", lw=3, label="[T_min, T_max) Latency Spread"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor="#d7191c", markersize=8, label="Peak Mode Bucket")
    ]
    ax.legend(handles=legend_elements, loc="lower right", framealpha=0.95)

    fig.tight_layout()
    plt.savefig(RESULTS_DIR / "fig3_bpftrace_latency_hierarchy.png")
    plt.savefig(RESULTS_DIR / "fig3_bpftrace_latency_hierarchy.pdf")
    plt.close()
    print("[+] Saved Figure 3: True bpftrace Per-Call Latency Hierarchy (Log Scale).")

def main():
    macro_data, bpf_data, bpf_hists = parse_and_aggregate()
    plot_figure_1(macro_data)
    plot_figure_2(bpf_data)
    plot_figure_3(bpf_hists)
    print("\n[✓] All 3 figures generated in results/\n")

if __name__ == "__main__":
    main()