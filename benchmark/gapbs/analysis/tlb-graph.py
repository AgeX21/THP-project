#!/usr/bin/env python3
"""
Plot TLB shootdown counts as a function of memory pressure (100% -> 10%).
Accepts an undefined number of CSV summary files produced by benchmark/gapbs/harness/run-gapbs-tlb.sh.
"""

import argparse
import glob
import os
import re
from pathlib import Path
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def parse_args():
    parser = argparse.ArgumentParser(
        description="Plot TLB shootdowns vs Memory Pressure (100% -> 10%)."
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Summary CSV file paths or glob patterns (e.g. benchmark/gapbs/results/bfs/*/summary.csv). "
             "If omitted, scans automatically for summaries in the current directory.",
    )
    parser.add_argument(
        "-o", "--output",
        default="tlb_shootdowns_vs_memory_pressure.png",
        help="Path to save the output plot (default: tlb_shootdowns_vs_memory_pressure.png)",
    )
    parser.add_argument(
        "--title",
        default="TLB Shootdowns vs. Memory Pressure",
        help="Plot title",
    )
    parser.add_argument(
        "--column",
        choices=["tlb_ipis", "tlb_flush_events", "dtlb_load_walks", "dtlb_store_walks",
                 "dtlb_walks", "dtlb_walks_4k", "dtlb_walks_2m",
                 "rdma_tx_bytes", "rdma_rx_bytes", "rdma_avg_tx_gbps", "rdma_avg_rx_gbps",
                 "rdma_peak_tx_gbps", "rdma_peak_rx_gbps", "est_swap_bytes", "est_avg_gbps",
                 "reclaim_sec", "reclaim_rdma_tx_bytes", "reclaim_rdma_rx_bytes",
                 "reclaim_peak_tx_gbps", "reclaim_est_swap_bytes"],
        default="tlb_ipis",
        help="Summary column to plot (default: tlb_ipis = shootdown IPIs from /proc/interrupts)",
    )
    parser.add_argument(
        "--per-trial",
        action="store_true",
        help="Divide each run's total by its number of recorded trials",
    )
    parser.add_argument(
        "--log-y",
        action="store_true",
        help="Use a logarithmic Y axis",
    )
    return parser.parse_args()


def extract_percentage(val):
    """Extract numeric percentage from string or number (e.g. '80%' -> 80.0)."""
    if pd.isna(val):
        return np.nan
    val_str = str(val).strip()
    match = re.search(r"(\d+(?:\.\d+)?)", val_str)
    return float(match.group(1)) if match else np.nan


def load_and_process_summary(file_path, column="tlb_ipis", per_trial=False):
    """
    Parses a summary CSV (from run-gapbs-tlb.sh) and returns the chosen TLB metric
    for each memory percentage. Values are totals for the whole run (all trials);
    with per_trial=True they are divided by the number of recorded trials.
    """
    df = pd.read_csv(file_path)

    if "percent" in df.columns:
        df["pct_clean"] = df["percent"].apply(extract_percentage)
    elif "limit" in df.columns:
        df["pct_clean"] = df["limit"].apply(extract_percentage)
    else:
        raise ValueError(f"Neither 'percent' nor 'limit' column found in {file_path}")
    df = df.dropna(subset=["pct_clean"])

    if column not in df.columns:
        raise ValueError(
            f"Column '{column}' not found in {file_path} (was it produced by run-gapbs-tlb.sh?)"
        )

    trial_cols = [c for c in df.columns if re.match(r"^trial_\d+$", c)]

    values = []
    for _, row in df.iterrows():
        # Older run-gapbs-tlb.sh flagged the complete last run as failed: only drop
        # a failed row if it is missing trials.
        complete = bool(trial_cols) and pd.to_numeric(row[trial_cols], errors="coerce").notna().all()
        if "exit_code" in row and row["exit_code"] != 0 and not complete:
            values.append(np.nan)
            continue
        v = pd.to_numeric(row[column], errors="coerce")
        if per_trial and pd.notna(v) and not column.endswith("_gbps"):  # rates are not per-run totals
            n = pd.to_numeric(row[trial_cols], errors="coerce").notna().sum()
            v = v / n if n > 0 else np.nan
        values.append(v)

    df["tlb_value"] = values
    df = df.sort_values(by="pct_clean", ascending=False)
    return df


def derive_label(file_path, df):
    """Derives a human-friendly label from directory structure or CSV contents."""
    path_obj = Path(file_path)
    parent_dir = path_obj.parent.name

    thp_mode = None
    if "thp" in df.columns and not df["thp"].empty:
        thp_mode = df["thp"].iloc[0]

    if parent_dir and parent_dir != ".":
        return parent_dir
    elif thp_mode:
        return f"THP: {thp_mode} ({path_obj.name})"
    else:
        return path_obj.stem


def main():
    args = parse_args()

    # Resolve input files
    raw_files = args.files
    resolved_files = []

    if raw_files:
        for item in raw_files:
            matches = glob.glob(item)
            if matches:
                resolved_files.extend(matches)
            elif os.path.isfile(item):
                resolved_files.append(item)
    else:
        resolved_files = glob.glob("./**/summary.csv", recursive=True) + glob.glob("*.csv")

    resolved_files = sorted(list(set(resolved_files)))

    if not resolved_files:
        print("ERROR: No summary CSV files found. Specify files as arguments.")
        return

    print(f"Found {len(resolved_files)} summaries to plot:")
    for f in resolved_files:
        print(f" - {f}")

    # Set up matplotlib style
    plt.figure(figsize=(10, 6), dpi=300)
    plt.grid(True, linestyle="--", alpha=0.6)

    markers = ["o", "s", "^", "D", "v", "P", "X", "*", "<", ">"]
    plotted_curves = 0

    for idx, fpath in enumerate(resolved_files):
        try:
            df = load_and_process_summary(
                fpath, column=args.column, per_trial=args.per_trial
            )
            if df.empty or df["tlb_value"].dropna().empty:
                print(f"Skipping {fpath}: No valid data points.")
                continue

            label = derive_label(fpath, df)
            marker = markers[idx % len(markers)]

            plt.plot(
                df["pct_clean"],
                df["tlb_value"],
                marker=marker,
                linewidth=2.0,
                markersize=7,
                label=label,
            )
            plotted_curves += 1
        except Exception as e:
            print(f"WARNING: Failed to process {fpath}: {e}")

    if plotted_curves == 0:
        print("No curves were generated. Please check your CSV contents.")
        return

    # Invert the X-axis to flow from 100% -> 10% (increasing memory pressure)
    plt.gca().invert_xaxis()

    # Configure axes, labels, and ticks
    plt.title(args.title, fontsize=14, fontweight="bold", pad=12)
    plt.xlabel("Memory Limit (% of Baseline RAM)", fontsize=12, labelpad=10)
    ylabels = {
        "tlb_ipis": "TLB Shootdown IPIs",
        "tlb_flush_events": "TLB Flush Events (tlb:tlb_flush)",
        "dtlb_load_walks": "dTLB Load Page Walks",
        "dtlb_store_walks": "dTLB Store Page Walks",
        "dtlb_walks": "dTLB Page Walks (Intel: load+store, AMD: L2 DTLB misses)",
        "dtlb_walks_4k": "dTLB Page Walks, 4K pages (AMD)",
        "dtlb_walks_2m": "dTLB Page Walks, 2M pages (AMD)",
        "rdma_tx_bytes": "RDMA Bytes Sent (swap-out)",
        "rdma_rx_bytes": "RDMA Bytes Received (swap-in)",
        "rdma_avg_tx_gbps": "Avg RDMA TX (Gb/s)",
        "rdma_avg_rx_gbps": "Avg RDMA RX (Gb/s)",
        "rdma_peak_tx_gbps": "Peak RDMA TX (Gb/s)",
        "rdma_peak_rx_gbps": "Peak RDMA RX (Gb/s)",
        "est_swap_bytes": "Estimated Swap Bytes (pswpin+pswpout)",
        "est_avg_gbps": "Estimated Avg Swap Traffic (Gb/s)",
        "reclaim_sec": "Reclaim Time (s)",
        "reclaim_rdma_tx_bytes": "RDMA Bytes Sent during Reclaim",
        "reclaim_rdma_rx_bytes": "RDMA Bytes Received during Reclaim",
        "reclaim_peak_tx_gbps": "Peak RDMA TX during Reclaim (Gb/s)",
        "reclaim_est_swap_bytes": "Estimated Swap Bytes during Reclaim",
    }
    is_rate = args.column.endswith("_gbps")
    ylabel = ylabels[args.column] + ("" if is_rate else (" per Trial" if args.per_trial else " per Run"))
    plt.ylabel(ylabel, fontsize=12, labelpad=10)
    if args.log_y:
        plt.yscale("log")

    # Discrete 10% ticks from 100 down to 10
    pct_ticks = np.arange(100, 0, -10)
    plt.xticks(pct_ticks, [f"{int(t)}%" for t in pct_ticks])

    # Format Y axis with comma separators
    plt.gca().yaxis.set_major_formatter(plt.FuncFormatter(lambda x, p: f"{x:,.0f}"))

    plt.legend(frameon=True, facecolor="white", edgecolor="none", fontsize=10)
    plt.tight_layout()

    plt.savefig(args.output)
    print(f"\nPlot saved successfully to: {args.output}")


if __name__ == "__main__":
    main()