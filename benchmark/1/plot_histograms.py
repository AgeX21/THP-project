#!/usr/bin/env python3
"""
plot_kernel_histograms_grid.py - 2x3 Grid of Kernel Latency Histograms
Plots true bpftrace bucket distributions for 6 core swap functions (4K vs THP).
"""

import sys
import json
from pathlib import Path
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

RESULTS_DIR = Path("./results")
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

plt.rcParams.update({
    "font.size": 10,
    "font.family": "serif",
    "axes.labelsize": 10,
    "axes.titlesize": 11,
    "xtick.labelsize": 8.5,
    "ytick.labelsize": 9,
    "figure.titlesize": 13,
    "figure.dpi": 300,
    "axes.grid": True,
    "grid.alpha": 0.25,
    "grid.linestyle": "--"
})

def parse_unit_label(range_str):
    """Simplifies [256, 512) or [1K, 2K) to short readable labels."""
    s = range_str.strip("[]() ")
    low_s, high_s = [x.strip() for x in s.split(",")]
    
    def fmt(val):
        if val.endswith("K") or val.endswith("k"):
            return f"{val[:-1]}µ"
        elif val.endswith("M") or val.endswith("m"):
            return f"{val[:-1]}m"
        else:
            num = int(val)
            if num >= 1024:
                return f"{num // 1024}µ"
            return f"{num}n"
            
    return f"{fmt(low_s)}-{fmt(high_s)}"

def main():
    if not TRACES_JSONL.exists():
        sys.exit(f"Error: {TRACES_JSONL} not found!")

    # 1. Aggregate bucket counts across runs for 4k_private and thp_private
    # Structure: aggregated[cfg][func][range_str] = total_count
    aggregated = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    trial_counts = defaultdict(int)

    with open(TRACES_JSONL, "r") as f:
        for line in f:
            if not line.strip(): continue
            e = json.loads(line)
            cfg = f"{e['mode']}_{e['sharing']}"
            if cfg not in ("4k_private", "thp_private"):
                continue

            trial_counts[cfg] += 1
            hists = e.get("bpftrace_histograms", {})

            for raw_name, info in hists.items():
                name = raw_name.replace("_latency_ns", "").replace("_ns", "")
                for b in info.get("buckets", []):
                    aggregated[cfg][name][b["range"]] += b["count"]

    # Compute average bucket counts across trials
    avg_hist = defaultdict(lambda: defaultdict(dict))
    for cfg in ("4k_private", "thp_private"):
        n = max(trial_counts[cfg], 1)
        for func, buckets in aggregated[cfg].items():
            for r_str, count in buckets.items():
                avg_hist[cfg][func][r_str] = count / n

    # Define the 6 functions for the 2x3 grid
    functions_grid = [
        # Row 1: Eviction Paths
        ("unmap", "Reverse Mapping (try_to_unmap)", "Outbound Rmap Walks"),
        ("add_to_swap", "Swap Ingestion (add_to_swap)", "Cluster Slot Allocation"),
        ("writepage", "Outbound Writeback (swap_writepage)", "Hermit Remote Pageout"),
        # Row 2: Splitting & Swap-In
        ("pmd_split", "PMD Shattering (__split_huge_pmd)", "Page Table Creation (512 PTEs)"),
        ("split_list", "Compound Page Split (split_huge_page)", "Folio Struct Teardown"),
        ("hermit_readahead", "Remote Readahead Engine", "Hermit Inbound Transport")
    ]

    fig, axes = plt.subplots(2, 3, figsize=(14.5, 7.8))
    axes = axes.flatten()

    for idx, (func_key, title, subtitle) in enumerate(functions_grid):
        ax = axes[idx]

        # Collect union of all bucket ranges present in either 4K or THP
        buckets_4k = avg_hist["4k_private"].get(func_key, {})
        buckets_thp = avg_hist["thp_private"].get(func_key, {})

        all_buckets_raw = list(dict.fromkeys(list(buckets_4k.keys()) + list(buckets_thp.keys())))
        
        # Sort buckets by their numerical lower bound
        def get_lower_bound(b_str):
            s = b_str.strip("[]() ").split(",")[0].strip()
            mult = {'K': 1024, 'k': 1024, 'M': 1048576, 'G': 1073741824}
            if s[-1] in mult: return float(s[:-1]) * mult[s[-1]]
            return float(s)

        all_buckets = sorted(all_buckets_raw, key=get_lower_bound)

        if not all_buckets:
            # Handle empty histograms (e.g. splitting on 4K)
            ax.text(0.5, 0.5, "0 Invocations\n(Function not executed in 4K/THP)", 
                    ha="center", va="center", color="gray", fontsize=11, fontstyle="italic")
            ax.set_title(f"{title}\n({subtitle})", pad=8)
            ax.set_xticks([])
            ax.set_yticks([])
            continue

        x = np.arange(len(all_buckets))
        width = 0.38

        counts_4k = [buckets_4k.get(b, 0) for b in all_buckets]
        counts_thp = [buckets_thp.get(b, 0) for b in all_buckets]

        # Plot bars
        has_4k = any(c > 0 for c in counts_4k)
        has_thp = any(c > 0 for c in counts_thp)

        if has_4k and has_thp:
            ax.bar(x - width/2, counts_4k, width, label="4K Base", color="#2b83ba", edgecolor="black", linewidth=0.6)
            ax.bar(x + width/2, counts_thp, width, label="2MB THP", color="#d7191c", edgecolor="black", linewidth=0.6)
        elif has_thp:
            ax.bar(x, counts_thp, width*1.3, label="2MB THP Only", color="#d7191c", edgecolor="black", linewidth=0.6)
        elif has_4k:
            ax.bar(x, counts_4k, width*1.3, label="4K Base Only", color="#2b83ba", edgecolor="black", linewidth=0.6)

        # Labels & Ticks
        clean_labels = [parse_unit_label(b) for b in all_buckets]
        ax.set_xticks(x)
        ax.set_xticklabels(clean_labels, rotation=35, ha="right")
        ax.set_title(f"{title}\n({subtitle})", pad=8)
        ax.set_ylabel("Invocations (Count)")

        # Scientific notation on Y axis for large counts (e.g., 262k)
        ax.ticklabel_format(style="scientific", axis="y", scilimits=(0, 0))

        if idx == 0:
            ax.legend(loc="upper right", framealpha=0.9)

    fig.suptitle("In-Kernel Swap Subsystem Latency Distributions (4K vs. 2MB THP)", fontsize=14, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.95])

    png_path = RESULTS_DIR / "fig_kernel_histograms_grid.png"
    pdf_path = RESULTS_DIR / "fig_kernel_histograms_grid.pdf"
    plt.savefig(png_path)
    plt.savefig(pdf_path)
    plt.close()
    print(f"[+] Successfully generated 2x3 grid figures:")
    print(f"    - {png_path}")
    print(f"    - {pdf_path}")

if __name__ == "__main__":
    main()