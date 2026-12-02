
#!/usr/bin/env python3
"""
plot_swapin_overhead.py

Figure 1: swapin latency with additional Write overhead.
          Read latency is the baseline; Write overhead is
          represented by a floating segment above each point.

Figure 2: Eviction latency vs. thread count.
          Read/write and access patterns are pooled to examine
          whether eviction is independent of workload and threads.

Input:
    ../../archive/exp1/results_read/macro_trials.csv
    ../../archive/exp1/results_write/macro_trials.csv

Output:
    figures/swapin_overhead/fig1_swapin_write_overhead.{png,pdf}
    figures/swapin_overhead/fig2_eviction_latency.{png,pdf}
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
from matplotlib.lines import Line2D

# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------

READ_CSV = Path("../../archive/exp1/results_read/macro_trials.csv")
WRITE_CSV = Path("../../archive/exp1/results_write/macro_trials.csv")
OUTPUT_DIR = Path("./figures/swapin_overhead")

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

MODES = ["4k", "thp"]
SHARING = ["private", "shared"]
ACCESS = ["linear", "random"]

COLORS = {
    "4k": "#2878B5",
    "thp": "#D65F36",
}

SHARING_STYLES = {
    "private": "-",
    "shared": "--",
}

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
    "grid.linestyle": "--",
})


# ---------------------------------------------------------------------
# Data loading and cleaning
# ---------------------------------------------------------------------

def load_results():
    if not READ_CSV.exists():
        sys.exit(f"Error: {READ_CSV} not found!")

    if not WRITE_CSV.exists():
        sys.exit(f"Error: {WRITE_CSV} not found!")

    read = pd.read_csv(READ_CSV)
    write = pd.read_csv(WRITE_CSV)

    required = [
        "mode", "sharing", "access", "threads",
        "c_swapin_ms", "py_evict_ms"
    ]

    for name, df in [("READ", read), ("WRITE", write)]:
        missing = set(required) - set(df.columns)
        if missing:
            sys.exit(f"{name}: Missing columns: {missing}")

    # Normalize categorical values
    for df in [read, write]:
        for col in ["mode", "sharing", "access"]:
            df[col] = df[col].astype(str).str.lower().str.strip()

        # Only use uninstrumented runs
        if "run_type" in df.columns:
            df = df[df["run_type"].str.lower() == "bare"]

        # Remove timed-out evictions
        if "evict_timed_out" in df.columns:
            timed_out = df["evict_timed_out"].astype(str).str.lower().isin(
                ["true", "1", "yes"]
            )
            df.drop(df[timed_out].index, inplace=True)

        df["threads"] = pd.to_numeric(df["threads"], errors="coerce")
        df["c_swapin_ms"] = pd.to_numeric(
            df["c_swapin_ms"], errors="coerce"
        )
        df["py_evict_ms"] = pd.to_numeric(
            df["py_evict_ms"], errors="coerce"
        )

    # Apply run_type filtering without changing the original objects
    # (re-read here to ensure filtering is retained)
    def clean(df):
        if "run_type" in df.columns:
            df = df[df["run_type"].str.lower() == "bare"].copy()

        if "evict_timed_out" in df.columns:
            timed_out = df["evict_timed_out"].astype(str).str.lower().isin(
                ["true", "1", "yes"]
            )
            df = df[~timed_out].copy()

        return df.dropna(subset=["threads"])

    read = clean(read)
    write = clean(write)

    return read, write

def darker(color, factor=0.65):
    rgb = mcolors.to_rgb(color)
    return tuple(c * factor for c in rgb)

def remove_outliers_mad(group, column):
    x = group[column].astype(float)
    median = x.median()
    mad = np.median(np.abs(x - median))

    if mad == 0:
        return group

    modified_z = 0.6745 * (x - median) / mad
    return group[np.abs(modified_z) <= 5]

def aggregate(df, metric, keys):
    # 1. Apply the filtering group-by-group on the FULL DataFrame
    filtered_df = df.groupby(keys, group_keys=False).apply(
        lambda g: remove_outliers_mad(g, metric)
    )

    # 2. Run your final aggregation on the clean DataFrame
    return (
        filtered_df.groupby(keys)[metric]
        .agg(["mean", "std", "count"])
        .reset_index()
    )


def save_figure(fig, filename):
    fig.savefig(
        OUTPUT_DIR / f"{filename}.png",
        bbox_inches="tight"
    )
    fig.savefig(
        OUTPUT_DIR / f"{filename}.pdf",
        bbox_inches="tight"
    )
    plt.close(fig)
    print(f"[+] Saved {filename}")


# ---------------------------------------------------------------------
# FIGURE 1: Read baseline + additional Write overhead
# ---------------------------------------------------------------------

def plot_swapin_overhead(read, write):

    keys = ["mode", "sharing", "access", "threads"]

    read_stats = aggregate(read, "c_swapin_ms", keys)
    write_stats = aggregate(write, "c_swapin_ms", keys)

    merged = read_stats.merge(
        write_stats,
        on=keys,
        suffixes=("_read", "_write"),
        how="inner"
    )

    if merged.empty:
        print("[-] No matching Read/Write configurations.")
        return

    # Independent-sample standard error of the difference
    merged["delta"] = (
        merged["mean_write"] - merged["mean_read"]
    )

    merged["delta_se"] = np.sqrt(
        merged["std_write"].fillna(0) ** 2 /
        merged["count_write"] +
        merged["std_read"].fillna(0) ** 2 /
        merged["count_read"]
    )

    # Approximate 95% confidence interval for Write - Read
    merged["delta_ci"] = 1.96 * merged["delta_se"]

    fig, axes = plt.subplots(
        2, 2,
        figsize=(11, 8),
        sharex=True,
        sharey=True
        
    )

    for row, sharing in enumerate(SHARING):
        for col, access in enumerate(ACCESS):

            ax = axes[row, col]

            subset = merged[
                (merged["sharing"] == sharing) &
                (merged["access"] == access)
            ]

            for mode in MODES:

                data = subset[
                    subset["mode"] == mode
                ].sort_values("threads")

                if data.empty:
                    continue

                x = data["threads"].to_numpy()
                read_y = data["mean_read"].to_numpy()
                write_y = data["mean_write"].to_numpy()

                read_sd = data["std_read"].fillna(0).to_numpy()
                delta_ci = data["delta_ci"].to_numpy()

                color = COLORS[mode]

                # Read baseline: connected points with SD error bars
                # Read: solid line
                ax.plot(
                    x,
                    read_y,
                    color=color,
                    marker="o",
                    markersize=6,
                    linewidth=2,
                    linestyle="-",
                    label=f"{mode.upper()} Read",
                    zorder=3,
                )

                # Write: dashed line, same color
                ax.plot(
                    x,
                    write_y,
                    color=color,
                    marker="s",
                    markersize=6,
                    linewidth=2,
                    linestyle="--",
                    label=f"{mode.upper()} Write",
                    zorder=3,
                )

            ax.set_title(
                f"{sharing.capitalize()} - {access.capitalize()}",
                fontweight="bold"
            )

            ax.grid(True, linestyle="--", alpha=0.3)
            ax.set_xscale("log", base=2)
            ax.set_xticks([1, 2, 4, 8])
            ax.set_xticklabels(["1", "2", "4", "8"])

            if row == 1:
                ax.set_xlabel("Number of Threads")

            if col == 0:
                ax.set_ylabel("swapin Latency (ms)")

    # Shared legend
    from matplotlib.lines import Line2D

    legend = [
        Line2D([0], [0], color=COLORS["4k"], marker="o",
            linestyle="-", linewidth=2, label="4K Read"),
        Line2D([0], [0], color=COLORS["4k"], marker="s",
            linestyle="--", linewidth=2, label="4K Write"),
        Line2D([0], [0], color=COLORS["thp"], marker="o",
            linestyle="-", linewidth=2, label="THP Read"),
        Line2D([0], [0], color=COLORS["thp"], marker="s",
            linestyle="--", linewidth=2, label="THP Write"),
    ]

    fig.legend(
        handles=legend,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.96),
        ncol=2,
        framealpha=0.95
    )

    fig.suptitle(
        "Swapin Latency and Additional Write Overhead",
        fontsize=14,
        fontweight="bold",
        y=1.01
    )

    fig.tight_layout(rect=[0, 0, 1, 0.91])

    save_figure(fig, "fig1_swapin_write_overhead")


# ---------------------------------------------------------------------
# FIGURE 2: Eviction latency vs. thread count
# ---------------------------------------------------------------------

def plot_eviction_latency(read, write):
    keys = ["mode", "sharing", "threads"]

    read_stats = aggregate(read, "py_evict_ms", keys)
    write_stats = aggregate(write, "py_evict_ms", keys)

    if read_stats.empty and write_stats.empty:
        print("[-] No eviction measurements.")
        return

    fig, axes = plt.subplots(
        1, 2,
        figsize=(10, 4.8),
        sharey=True
    )

    for idx, sharing in enumerate(SHARING):
        ax = axes[idx]

        for mode in MODES:
            for stats, workload, linestyle, marker in [
                (read_stats, "Read", "-", "o"),
                (write_stats, "Write", "--", "s"),
            ]:
                data = stats[
                    (stats["sharing"] == sharing) &
                    (stats["mode"] == mode)
                ].sort_values("threads")

                if data.empty:
                    continue

                ax.plot(
                    data["threads"],
                    data["mean"],
                    marker=marker,
                    markersize=6,
                    linewidth=2,
                    linestyle=linestyle,
                    color=COLORS[mode],
                    label=f"{mode.upper()} {workload}"
                )

                for _, r in data.iterrows():
                    if int(r["count"]) != 10:
                        print(
                            f"[!] Eviction sample count: "
                            f"{sharing}/{mode}/{workload}/"
                            f"{int(r['threads'])} threads: "
                            f"{int(r['count'])}"
                        )

        ax.set_title(sharing.capitalize(), fontweight="bold")
        ax.set_xlabel("Number of Threads")
        ax.set_xscale("log", base=2)
        ax.set_xticks([1, 2, 4, 8])
        ax.set_xticklabels(["1", "2", "4", "8"])
        ax.grid(True, linestyle="--", alpha=0.3)

    axes[0].set_ylabel("Eviction Latency (ms)")

    handles, labels = axes[0].get_legend_handles_labels()

    fig.legend(
        handles,
        labels,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.96),
        ncol=4
    )

    fig.suptitle(
        "Eviction Latency vs. Thread Count",
        fontsize=14,
        fontweight="bold",
        y=1.01
    )

    fig.tight_layout(rect=[0, 0, 1, 0.90])
    save_figure(fig, "fig2_eviction_latency")


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main():

    print("[+] Loading benchmark results...")

    read, write = load_results()

    print(f"[+] Read observations:  {len(read)}")
    print(f"[+] Write observations: {len(write)}")

    print("[+] Generating swapin overhead figure...")
    plot_swapin_overhead(read, write)

    print("[+] Generating eviction figure...")
    plot_eviction_latency(read, write)

    print(f"\n[✓] All figures generated in {OUTPUT_DIR}/\n")


if __name__ == "__main__":
    main()
