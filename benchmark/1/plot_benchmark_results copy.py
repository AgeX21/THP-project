#!/usr/bin/env python3
"""
plot_benchmark_results.py - Aggregates multi-run CSV and JSONL datasets
Generates publication-quality figures with statistical error bars.
"""

import os
import sys
import json
import csv
import math
from pathlib import Path
from collections import defaultdict

# Use headless backend for remote servers without GUI/X11
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

RESULTS_DIR = Path("./results")
MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

# --- Styling for Academic Papers ---
plt.rcParams.update({
    "font.size": 11,
    "font.family": "serif",
    "axes.labelsize": 12,
    "axes.titlesize": 13,
    "xtick.labelsize": 11,
    "ytick.labelsize": 11,
    "legend.fontsize": 10,
    "figure.titlesize": 14,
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

    # 1. Parse macro_trials.csv
    macro_data = defaultdict(lambda: defaultdict(list))
    with open(MACRO_CSV, "r") as f:
        reader = csv.DictReader(f)
        for r in reader:
            cfg = f"{r['mode']}_{r['sharing']}"
            run_type = r["run_type"]
            # We use bare runs for macro timings to avoid probe perturbation
            if run_type == "bare":
                macro_data[cfg]["pop_ms"].append(float(r["pop_ms"]))
                macro_data[cfg]["evict_ms"].append(float(r["evict_ms"]))
                macro_data[cfg]["swapin_ms"].append(float(r["swapin_ms"]))
                macro_data[cfg]["total_ms"].append(float(r["total_ms"]))
                if r["cycles"] and r["cycles"] != "None":
                    macro_data[cfg]["cycles"].append(int(r["cycles"]))

    # 2. Parse traces.jsonl
    bpf_data = defaultdict(lambda: defaultdict(list))
    if TRACES_JSONL.exists():
        with open(TRACES_JSONL, "r") as f:
            for line in f:
                if not line.strip(): continue
                e = json.loads(line)
                cfg = f"{e['mode']}_{e['sharing']}"
                hists = e.get("bpftrace_histograms", {})

                for raw_name, info in hists.items():
                    name = raw_name.replace("_latency_ns", "").replace("_ns", "")
                    # Convert estimated mean ns to ms
                    mean_ms = info.get("est_mean_ns", 0.0) / 1e6
                    bpf_data[cfg][name].append(mean_ms)

    return macro_data, bpf_data

# =============================================================================
# FIGURE 1: Macro Wall-Clock Execution Breakdown (4K vs THP)
# =============================================================================
def plot_figure_1(macro_data):
    configs = ["4k_private", "4k_shared", "thp_private", "thp_shared"]
    labels = ["4K Private", "4K Shared", "THP Private", "THP Shared"]

    pop_means, pop_stds = [], []
    evict_means, evict_stds = [], []
    swapin_means, swapin_stds = [], []

    for cfg in configs:
        p_stat = compute_stats(macro_data[cfg]["pop_ms"])
        e_stat = compute_stats(macro_data[cfg]["evict_ms"])
        s_stat = compute_stats(macro_data[cfg]["swapin_ms"])

        pop_means.append(p_stat["mean"])
        pop_stds.append(p_stat["std"])
        evict_means.append(e_stat["mean"])
        evict_stds.append(e_stat["std"])
        swapin_means.append(s_stat["mean"])
        swapin_stds.append(s_stat["std"])

    x = np.arange(len(labels))
    width = 0.55

    fig, ax = plt.subplots(figsize=(7.5, 4.8))

    # Stacked bars: Population -> Eviction -> Swap-In
    p1 = ax.bar(x, pop_means, width, label="Population (Dirtying)", color="#4575b4", edgecolor="black", linewidth=0.8)
    p2 = ax.bar(x, evict_means, width, bottom=pop_means, label="Eviction (Swap-Out)", color="#f46d43", edgecolor="black", linewidth=0.8)

    bottom_swapin = np.array(pop_means) + np.array(evict_means)
    # Add error bar to top of stack (Swap-In std dev)
    p3 = ax.bar(x, swapin_means, width, bottom=bottom_swapin, yerr=swapin_stds, capsize=4,
                label="Swap-In (Major Faults)", color="#74add1", edgecolor="black", linewidth=0.8)

    ax.set_ylabel("Wall-Clock Execution Time (ms)")
    ax.set_title("Macro Execution Breakdown (1 GB Footprint over Hermit)", pad=12, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")
    ax.legend(loc="upper left", framealpha=0.9)

    # Annotate total mean on top of bars
    for i in range(len(labels)):
        total = pop_means[i] + evict_means[i] + swapin_means[i]
        ax.text(x[i], total + 40, f"{total:.0f} ms", ha="center", va="bottom", fontsize=10, fontweight="bold")

    ax.set_ylim(0, max(bottom_swapin + np.array(swapin_means)) * 1.18)

    fig.tight_layout()
    png_path = RESULTS_DIR / "fig1_macro_execution_breakdown.png"
    pdf_path = RESULTS_DIR / "fig1_macro_execution_breakdown.pdf"
    plt.savefig(png_path)
    plt.savefig(pdf_path)
    plt.close()
    print(f"[+] Saved Figure 1: {png_path.name} & {pdf_path.name}")

# =============================================================================
# FIGURE 2: In-Kernel Eviction Breakdown (The THP Splitting Differential)
# =============================================================================
def plot_figure_2(bpf_data):
    configs = ["4k_private", "thp_private", "4k_shared", "thp_shared"]
    labels = ["4K Private", "THP Private", "4K Shared", "THP Shared"]

    unmap_vals = []
    alloc_vals = []
    write_vals = []
    split_vals = []

    for cfg in configs:
        # 1. Unmap
        u = compute_stats(bpf_data[cfg].get("unmap", []))["mean"]
        # 2. Add to swap
        a = compute_stats(bpf_data[cfg].get("add_to_swap", []))["mean"]
        # 3. Writepage
        w = compute_stats(bpf_data[cfg].get("writepage", []))["mean"]
        # 4. Splitting = pmd_split + split_list
        pmd = compute_stats(bpf_data[cfg].get("pmd_split", []))["mean"]
        spl = compute_stats(bpf_data[cfg].get("split_list", []))["mean"]

        unmap_vals.append(u)
        alloc_vals.append(a)
        write_vals.append(w)
        split_vals.append(pmd + spl)

    x = np.arange(len(labels))
    width = 0.55

    fig, ax = plt.subplots(figsize=(7.5, 4.8))

    # Stack components: Unmap -> Alloc -> Writepage -> Splitting
    b_alloc = np.array(unmap_vals)
    b_write = b_alloc + np.array(alloc_vals)
    b_split = b_write + np.array(write_vals)

    ax.bar(x, unmap_vals, width, label="Reverse Mapping (try_to_unmap)", color="#2b83ba", edgecolor="black", linewidth=0.8)
    ax.bar(x, alloc_vals, width, bottom=b_alloc, label="Swap Allocation (add_to_swap)", color="#abdda4", edgecolor="black", linewidth=0.8)
    ax.bar(x, write_vals, width, bottom=b_write, label="Outbound Writeback (swap_writepage)", color="#fdae61", edgecolor="black", linewidth=0.8)
    ax.bar(x, split_vals, width, bottom=b_split, label="THP Splitting (__split_huge_pmd + split_page)", color="#d7191c", edgecolor="black", linewidth=0.8)

    ax.set_ylabel("In-Kernel Eviction Latency (ms)")
    ax.set_title("In-Kernel Eviction Breakdown: 4K vs. 2MB THP", pad=12, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")
    ax.legend(loc="upper left", framealpha=0.9)

    # Annotate total on top
    totals = b_split + np.array(split_vals)
    for i in range(len(labels)):
        ax.text(x[i], totals[i] + 6, f"{totals[i]:.1f} ms", ha="center", va="bottom", fontsize=10, fontweight="bold")

    ax.set_ylim(0, max(totals) * 1.20)

    fig.tight_layout()
    png_path = RESULTS_DIR / "fig2_kernel_eviction_breakdown.png"
    pdf_path = RESULTS_DIR / "fig2_kernel_eviction_breakdown.pdf"
    plt.savefig(png_path)
    plt.savefig(pdf_path)
    plt.close()
    print(f"[+] Saved Figure 2: {png_path.name} & {pdf_path.name}")

# =============================================================================
# Summary Table Generation
# =============================================================================
def generate_summary_csv(macro_data, bpf_data):
    out_csv = RESULTS_DIR / "aggregated_summary.csv"
    configs = ["4k_private", "4k_shared", "thp_private", "thp_shared"]

    with open(out_csv, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "configuration", "trials_n",
            "pop_mean_ms", "pop_std_ms",
            "evict_mean_ms", "evict_std_ms",
            "swapin_mean_ms", "swapin_std_ms",
            "total_mean_ms", "total_std_ms",
            "bpf_unmap_mean_ms", "bpf_alloc_mean_ms", "bpf_write_mean_ms", "bpf_split_mean_ms"
        ])

        for cfg in configs:
            p = compute_stats(macro_data[cfg]["pop_ms"])
            e = compute_stats(macro_data[cfg]["evict_ms"])
            s = compute_stats(macro_data[cfg]["swapin_ms"])
            t = compute_stats(macro_data[cfg]["total_ms"])

            u = compute_stats(bpf_data[cfg].get("unmap", []))["mean"]
            a = compute_stats(bpf_data[cfg].get("add_to_swap", []))["mean"]
            w = compute_stats(bpf_data[cfg].get("writepage", []))["mean"]
            pmd = compute_stats(bpf_data[cfg].get("pmd_split", []))["mean"]
            spl = compute_stats(bpf_data[cfg].get("split_list", []))["mean"]

            writer.writerow([
                cfg, p["n"],
                f"{p['mean']:.2f}", f"{p['std']:.2f}",
                f"{e['mean']:.2f}", f"{e['std']:.2f}",
                f"{s['mean']:.2f}", f"{s['std']:.2f}",
                f"{t['mean']:.2f}", f"{t['std']:.2f}",
                f"{u:.2f}", f"{a:.2f}", f"{w:.2f}", f"{pmd + spl:.2f}"
            ])

    print(f"[+] Consolidated summary written to: {out_csv.name}")

def main():
    macro_data, bpf_data = parse_and_aggregate()
    plot_figure_1(macro_data)
    plot_figure_2(bpf_data)
    generate_summary_csv(macro_data, bpf_data)
    print("\n[✓] All graphs and aggregated datasets created successfully in results/\n")

if __name__ == "__main__":
    main()