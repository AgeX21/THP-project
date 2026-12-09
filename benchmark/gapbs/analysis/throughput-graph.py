#!/usr/bin/env python3
"""
Plot benchmark performance curves (Throughput/hour) as a function of memory pressure (100% -> 10%).
Accepts an undefined number of CSV summary files and discards cold-start trial(s) for each run.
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
        description="Plot Throughput/hour vs Memory Pressure (100% -> 10%) dropping cold start trials."
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Summary CSV file paths or glob patterns (e.g. benchmark/gapbs/results/bfs/*/summary.csv). "
             "If omitted, scans automatically for summaries in the current directory.",
    )
    parser.add_argument(
        "-o", "--output",
        default="throughput_vs_memory_pressure.png",
        help="Path to save the output plot (default: throughput_vs_memory_pressure.png)",
    )
    parser.add_argument(
        "--title",
        default="Performance vs. Memory Pressure",
        help="Plot title",
    )
    parser.add_argument(
        "--drop-cold-start",
        type=int,
        default=1,
        help="Number of initial cold-start / warmup trials to drop for every run (default: 1, drops trial_1)",
    )
    parser.add_argument(
        "--metric",
        choices=["trials", "elapsed"],
        default="trials",
        help="Throughput calculation base: 'trials' (median warm trial execution time) or 'elapsed' (sum of warm trial times). Default: trials",
    )
    return parser.parse_args()


def extract_percentage(val):
    """Extract numeric percentage from string or number (e.g. '80%' -> 80.0)."""
    if pd.isna(val):
        return np.nan
    val_str = str(val).strip()
    match = re.search(r"(\d+(?:\.\d+)?)", val_str)
    return float(match.group(1)) if match else np.nan


def load_and_process_summary(file_path, drop_cold_start=1, metric="trials"):
    """
    Parses a summary CSV file and computes Throughput/hour for each memory percentage,
    excluding cold-start trials.
    """
    df = pd.read_csv(file_path)

    # 1. Identify percentage column
    if "percent" in df.columns:
        df["pct_clean"] = df["percent"].apply(extract_percentage)
    elif "limit" in df.columns:
        df["pct_clean"] = df["limit"].apply(extract_percentage)
    else:
        raise ValueError(f"Neither 'percent' nor 'limit' column found in {file_path}")

    # Drop rows without valid percentage
    df = df.dropna(subset=["pct_clean"])

    # 2. Extract and numerically sort trial columns (trial_1, trial_2, ..., trial_16)
    raw_trial_cols = [c for c in df.columns if re.match(r"^trial_\d+$", c)]
    trial_cols = sorted(raw_trial_cols, key=lambda c: int(re.search(r"\d+", c).group()))

    # 3. Discard cold-start trials (e.g. drop trial_1)
    if drop_cold_start > 0:
        if drop_cold_start >= len(trial_cols):
            raise ValueError(
                f"Cannot drop {drop_cold_start} trials; only {len(trial_cols)} trials exist in {file_path}"
            )
        warm_trial_cols = trial_cols[drop_cold_start:]
    else:
        warm_trial_cols = trial_cols

    throughputs = []

    for _, row in df.iterrows():
        # Check if run died or failed
        if "exit_code" in row and row["exit_code"] != 0:
            throughputs.append(np.nan)
            continue

        if warm_trial_cols:
            # Parse only the warm trial durations (seconds)
            warm_times = pd.to_numeric(row[warm_trial_cols], errors="coerce").dropna().values
            
            if len(warm_times) > 0 and np.median(warm_times) > 0:
                if metric == "trials":
                    # Throughput = 3600 / Median_Warm_Trial_Time (operations per hour)
                    tp = 3600.0 / np.median(warm_times)
                else:
                    # Elapsed warm time throughput
                    tp = (len(warm_times) * 3600.0) / np.sum(warm_times)
            else:
                tp = np.nan
        else:
            # Fallback if no trial columns exist
            elapsed_sec = float(row.get("elapsed_sec", np.nan))
            tp = 3600.0 / elapsed_sec if elapsed_sec > 0 else np.nan

        throughputs.append(tp)

    df["throughput_per_hour"] = throughputs

    # Sort strictly descending by percentage (100% -> 10%)
    df = df.sort_values(by="pct_clean", ascending=False)
    return df, len(warm_trial_cols)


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

    print(f"Dropping first {args.drop_cold_start} trial(s) from each run.")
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
            df, n_warm = load_and_process_summary(
                fpath,
                drop_cold_start=args.drop_cold_start,
                metric=args.metric,
            )
            if df.empty or df["throughput_per_hour"].dropna().empty:
                print(f"Skipping {fpath}: No valid data points.")
                continue

            label = derive_label(fpath, df)
            marker = markers[idx % len(markers)]

            plt.plot(
                df["pct_clean"],
                df["throughput_per_hour"],
                marker=marker,
                linewidth=2.0,
                markersize=7,
                label=f"{label} ({n_warm} warm trials)",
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
    plt.ylabel("Throughput (Operations / Hour)", fontsize=12, labelpad=10)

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