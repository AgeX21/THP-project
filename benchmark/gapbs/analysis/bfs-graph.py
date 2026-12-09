#!/usr/bin/env python3
"""
BFS Per-percent Subplot & Analysis Generator (with Auto Broken-Axis Support)

Usage:
    python3 benchmark/gapbs/analysis/bfs-graph.py summary_never.csv summary_always.csv -o comparison.png
    python3 benchmark/gapbs/analysis/bfs-graph.py summary.csv -o single_run.png
"""

import argparse
import sys
from pathlib import Path
import pandas as pd
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter
import seaborn as sns


def parse_args():
    parser = argparse.ArgumentParser(
        description="Plot each CSV row (memory percent) as its own subplot with auto-broken axis for outliers."
    )
    parser.add_argument(
        "files",
        nargs="+",
        help="Path to 1 or 2 summary CSV files (e.g., never and always).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="bfs_glued_analysis.png",
        help="Output image path (default: bfs_glued_analysis.png)",
    )
    parser.add_argument(
        "--drop-first",
        action="store_true",
        help="Drop trial 1 (cold swap-in) to visualize steady-state runs only.",
    )
    return parser.parse_args()


def load_file(file_path, drop_first=False):
    path = Path(file_path)
    if not path.is_file():
        sys.exit(f"Error: File not found: {file_path}")

    df = pd.read_csv(path)
    if "percent" not in df.columns:
        sys.exit(f"Error: Missing 'percent' column in {file_path}")

    if "thp" not in df.columns:
        name = path.stem.lower()
        if "always" in name:
            df["thp"] = "always"
        elif "never" in name:
            df["thp"] = "never"
        else:
            df["thp"] = path.stem

    if "exit_code" in df.columns:
        df = df[df["exit_code"] == 0]

    trial_cols = [c for c in df.columns if c.startswith("trial_")]
    if drop_first and "trial_1" in trial_cols:
        print("[i] Dropping 'trial_1' (warmup/cold-swap-in) per --drop-first flag.")
        trial_cols.remove("trial_1")

    if trial_cols:
        melted = pd.melt(
            df,
            id_vars=["run_number", "thp", "percent"],
            value_vars=trial_cols,
            var_name="trial",
            value_name="time_sec",
        )
    else:
        melted = df[["run_number", "thp", "percent", "elapsed_sec"]].copy()
        melted.rename(columns={"elapsed_sec": "time_sec"}, inplace=True)
        melted["trial"] = "elapsed"

    melted["time_sec"] = pd.to_numeric(melted["time_sec"], errors="coerce")
    melted.dropna(subset=["time_sec"], inplace=True)
    return df, melted


def print_statistics(melted_df):
    print("\n" + "=" * 80)
    print("                    BFS EXECUTION TIME SUMMARY (seconds)")
    print("=" * 80)

    def iqr(x):
        return x.quantile(0.75) - x.quantile(0.25)

    stats = (
        melted_df.groupby(["percent", "thp"], sort=False)["time_sec"]
        .agg(
            Count="count",
            Mean="mean",
            Std="std",
            Median="median",
            IQR=iqr,
            Min="min",
            Max="max",
        )
        .reset_index()
    )

    print(stats.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("=" * 80 + "\n")


def format_seconds(y, _):
    if y >= 10:
        return f"{y:.1f}s"
    elif y >= 1:
        return f"{y:.1f}s"
    else:
        return f"{y:.2f}s"


def should_break_axis(sub_df):
    """Detect if cold swap-in creates a massive void that squashes steady-state."""
    steady = sub_df[sub_df["trial"] != "trial_1"]["time_sec"]
    cold = sub_df[sub_df["trial"] == "trial_1"]["time_sec"]
    if steady.empty or cold.empty:
        return False
    # Huge gap: cold run is > 3x larger than steady max and absolute gap is > 2 seconds
    return (cold.min() > 3.0 * steady.max()) and ((cold.min() - steady.max()) > 2.0)


def draw_break_marks(ax_top, ax_bottom):
    """Draw classic // break marks on the left axis spine."""
    d = 0.015
    kwargs = dict(transform=ax_top.transAxes, color="black", clip_on=False, linewidth=1.5)
    ax_top.plot((-d, +d), (-d * 2, +d * 2), **kwargs)

    kwargs.update(transform=ax_bottom.transAxes)
    ax_bottom.plot((-d, +d), (1 - d * 2, 1 + d * 2), **kwargs)


def plot_glued_graphs(melted_df, percent_order, output_file, is_two_files):
    sns.set_theme(style="whitegrid", font_scale=1.0)

    n_percents = len(percent_order)
    if n_percents == 0:
        sys.exit("Error: No data available to plot.")

    fig = plt.figure(figsize=(4.8 * n_percents, 6.0))
    # Master grid for percents side-by-side
    master_gs = fig.add_gridspec(1, n_percents, wspace=0.28)

    palette = {"never": "#4C72B0", "always": "#DD8452"}

    for idx, percent_val in enumerate(percent_order):
        sub_df = melted_df[melted_df["percent"] == percent_val]
        if sub_df.empty:
            continue

        steady_df = sub_df[sub_df["trial"] != "trial_1"]
        cold_df = sub_df[sub_df["trial"] == "trial_1"]

        x_col = "thp" if is_two_files else "percent"

        if should_break_axis(sub_df):
            # --------------------------------------------------------
            # Broken Y-Axis Subplot (Top: Cold, Bottom: Steady-State)
            # --------------------------------------------------------
            sub_gs = master_gs[idx].subgridspec(2, 1, height_ratios=[1, 3], hspace=0.10)
            ax_top = fig.add_subplot(sub_gs[0])
            ax_bottom = fig.add_subplot(sub_gs[1], sharex=ax_top)

            # --- Bottom: Full-height Steady-State Boxplot ---
            sns.boxplot(
                data=steady_df,
                x=x_col,
                y="time_sec",
                hue="thp" if is_two_files else None,
                palette=palette if is_two_files else None,
                dodge=False,
                width=0.45,
                showmeans=True,
                meanprops={"marker": "^", "markerfacecolor": "white", "markeredgecolor": "black", "markersize": 7},
                ax=ax_bottom,
            )
            sns.stripplot(
                data=steady_df,
                x=x_col,
                y="time_sec",
                color="black",
                alpha=0.65,
                jitter=0.15,
                size=6,
                marker="o",
                ax=ax_bottom,
            )

            # Set tight, readable bounds for steady state
            s_min, s_max = steady_df["time_sec"].min(), steady_df["time_sec"].max()
            margin = max((s_max - s_min) * 0.3, 0.03)
            ax_bottom.set_ylim(max(0, s_min - margin), s_max + margin)
            ax_bottom.yaxis.set_major_formatter(FuncFormatter(format_seconds))

            # --- Top: Cold Swap-in Points ---
            sns.stripplot(
                data=cold_df,
                x=x_col,
                y="time_sec",
                color="#C44E52",
                alpha=0.95,
                jitter=0.0,
                size=9,
                marker="D",
                edgecolor="black",
                linewidth=1,
                ax=ax_top,
            )

            # Tight bounds around the cold points
            c_min, c_max = cold_df["time_sec"].min(), cold_df["time_sec"].max()
            c_margin = max((c_max - c_min) * 0.5, 0.4)
            ax_top.set_ylim(c_min - c_margin, c_max + c_margin)
            ax_top.yaxis.set_major_formatter(FuncFormatter(format_seconds))

            # Annotate exact cold latencies above the diamonds
            for _, row in cold_df.iterrows():
                x_pos = 0 if (is_two_files and row["thp"] == "never") else (1 if is_two_files else 0)
                ax_top.text(
                    x_pos,
                    row["time_sec"] + (c_margin * 0.15),
                    f"{row['time_sec']:.2f}s",
                    ha="center",
                    va="bottom",
                    fontsize=9,
                    fontweight="bold",
                    color="#900C3F",
                )

            # Spines & Cut marks
            ax_top.spines["bottom"].set_visible(False)
            ax_bottom.spines["top"].set_visible(False)
            ax_top.tick_params(bottom=False, labelbottom=False)
            draw_break_marks(ax_top, ax_bottom)

            ax_top.set_title(f"percent: {percent_val} [Broken Axis]", fontsize=13, weight="bold")
            ax_top.set_xlabel("")
            ax_top.set_ylabel("")
            ax_bottom.set_xlabel("THP Mode" if is_two_files else "percent")
            ax_bottom.set_ylabel("Execution Time" if idx == 0 else "")

            if ax_top.get_legend() is not None:
                ax_top.get_legend().remove()
            if ax_bottom.get_legend() is not None:
                ax_bottom.get_legend().remove()

        else:
            # --------------------------------------------------------
            # Normal Single Subplot (e.g., 4G and 2G)
            # --------------------------------------------------------
            sub_gs = master_gs[idx].subgridspec(1, 1)
            ax = fig.add_subplot(sub_gs[0])

            sns.boxplot(
                data=sub_df,
                x=x_col,
                y="time_sec",
                hue="thp" if is_two_files else None,
                palette=palette if is_two_files else None,
                dodge=False,
                width=0.45,
                showmeans=True,
                meanprops={"marker": "^", "markerfacecolor": "white", "markeredgecolor": "black", "markersize": 7},
                ax=ax,
            )

            if not steady_df.empty:
                sns.stripplot(
                    data=steady_df,
                    x=x_col,
                    y="time_sec",
                    color="black",
                    alpha=0.65,
                    jitter=0.15,
                    size=6,
                    marker="o",
                    ax=ax,
                )

            if not cold_df.empty:
                sns.stripplot(
                    data=cold_df,
                    x=x_col,
                    y="time_sec",
                    color="#C44E52",
                    alpha=0.9,
                    jitter=0.0,
                    size=9,
                    marker="D",
                    edgecolor="black",
                    linewidth=1,
                    ax=ax,
                )

            ax.set_title(f"percent: {percent_val}", fontsize=13, weight="bold")
            ax.set_ylabel("Execution Time" if idx == 0 else "")
            ax.set_xlabel("THP Mode" if is_two_files else "percent")
            ax.yaxis.set_major_formatter(FuncFormatter(format_seconds))

            if ax.get_legend() is not None:
                ax.get_legend().remove()

    # Elevated global banner legend (no overlap with titles)
    legend_elements = [
        plt.Line2D([0], [0], marker="^", color="w", markeredgecolor="black", markerfacecolor="white", markersize=8, label="Mean"),
        plt.Line2D([0], [0], marker="o", color="w", markerfacecolor="black", alpha=0.7, markersize=7, label="Trials 2..N (Steady-State)"),
        plt.Line2D([0], [0], marker="D", color="w", markeredgecolor="black", markerfacecolor="#C44E52", markersize=8, label="Trial 1 (Cold / Swap-in)"),
    ]
    fig.legend(
        handles=legend_elements,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.99),
        ncol=3,
        frameon=True,
        fontsize=10.5,
    )

    # Reserve top space so the legend never overlaps titles
    plt.subplots_adjust(top=0.88, bottom=0.12)
    plt.savefig(output_file, dpi=300, bbox_inches="tight")
    print(f"[✓] Graph saved with proper scaling to: {output_file}")


def main():
    args = parse_args()
    if len(args.files) > 2:
        sys.exit("Error: Please provide at most 2 files.")

    is_two_files = len(args.files) == 2

    orig_dfs, melted_dfs = [], []
    for f in args.files:
        odf, mdf = load_file(f, drop_first=args.drop_first)
        orig_dfs.append(odf)
        melted_dfs.append(mdf)

    combined_melted = pd.concat(melted_dfs, ignore_index=True)
    percent_order = list(dict.fromkeys(orig_dfs[0]["percent"].tolist()))

    print_statistics(combined_melted)
    plot_glued_graphs(combined_melted, percent_order, args.output, is_two_files)


if __name__ == "__main__":
    main()