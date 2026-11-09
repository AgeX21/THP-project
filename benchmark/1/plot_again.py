#!/usr/bin/env python3
"""
plot_benchmark_results.py

Generates the original three benchmark figures separately for Read and Write:

Figure 1: Macro Wall-Clock Breakdown
         Swap-in, eviction, and population.

Figure 2: In-Kernel Eviction Breakdown
         Reverse mapping, swap allocation, writeback, and THP splitting.

Figure 3: bpftrace Per-Call Latency Spectrum
         Min/max latency spread, peak bucket, and invocation count.

Input:
    results_read/macro_trials.csv
    results_read/traces.jsonl
    results_write/macro_trials.csv
    results_write/traces.jsonl

Output:
    results_plots/fig1_macro_execution_breakdown_read.png
    results_plots/fig2_kernel_eviction_breakdown_read.png
    results_plots/fig3_bpftrace_latency_hierarchy_read.png

    results_plots/fig1_macro_execution_breakdown_write.png
    results_plots/fig2_kernel_eviction_breakdown_write.png
    results_plots/fig3_bpftrace_latency_hierarchy_write.png

Only one-thread runs are considered.

Important:
    - mode is 4k/thp.
    - sharing is private/shared.
    - access is linear/random.
    - rw is read/write.
    - c_pop_ms and c_swapin_ms are used for macro timings.
    - The CSV does not contain c_evict_ms. Therefore py_evict_ms is
      used for the macro eviction segment.
    - Timed-out eviction rows are excluded from eviction statistics only.
    - No error bars are plotted.
"""

import csv
import json
import math
import re
import sys

from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np


# =============================================================================
# CONFIGURATION
# =============================================================================

INPUT_DIRS = {
    "read": Path("./results_read"),
    "write": Path("./results_write"),
}

RESULTS_DIR = Path("./results_plots")

THREADS = 1

MODES = ["4k", "thp"]
SHARING = ["private", "shared"]
ACCESS = ["linear", "random"]

# Keep the original configuration ordering, with access as an extra dimension.
CONFIGS = [
    (mode, sharing, access)
    for mode in MODES
    for sharing in SHARING
    for access in ACCESS
]

CONFIG_LABELS = {
    ("4k", "private", "linear"): "4K Private\nLinear",
    ("4k", "private", "random"): "4K Private\nRandom",
    ("4k", "shared", "linear"): "4K Shared\nLinear",
    ("4k", "shared", "random"): "4K Shared\nRandom",
    ("thp", "private", "linear"): "THP Private\nLinear",
    ("thp", "private", "random"): "THP Private\nRandom",
    ("thp", "shared", "linear"): "THP Shared\nLinear",
    ("thp", "shared", "random"): "THP Shared\nRandom",
}

# Preserve the original colors for the memory configurations.
MODE_COLORS = {
    "4k": "#74add1",
    "thp": "#4575b4",
}

SHARING_EDGE_COLORS = {
    "private": "black",
    "shared": "#555555",
}

plt.rcParams.update({
    "font.size": 10,
    "font.family": "serif",
    "axes.labelsize": 12,
    "axes.titlesize": 13,
    "xtick.labelsize": 9,
    "ytick.labelsize": 10,
    "legend.fontsize": 9,
    "figure.dpi": 300,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "grid.linestyle": "--",
})


# =============================================================================
# HELPERS
# =============================================================================

def compute_stats(values):
    """Return mean, sample standard deviation, and count."""
    n = len(values)

    if n == 0:
        return {"mean": 0.0, "std": 0.0, "n": 0}

    mean = sum(values) / n

    std = (
        math.sqrt(sum((x - mean) ** 2 for x in values) / (n - 1))
        if n > 1 else 0.0
    )

    return {"mean": mean, "std": std, "n": n}


def is_timed_out(value):
    """Interpret the evict_timed_out CSV field."""
    if value is None:
        return False

    return str(value).strip().lower() in {
        "1", "true", "yes", "y"
    }


def make_config_key(mode, sharing, access):
    return (mode.strip().lower(), sharing.strip().lower(),
            access.strip().lower())


def config_label(config):
    return CONFIG_LABELS.get(
        config,
        f"{config[0]} {config[1]}\n{config[2]}"
    )


def safe_float(value):
    """Convert a CSV value to float, returning None for empty/invalid values."""
    if value is None or str(value).strip() == "":
        return None

    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_bound(bound_string):
    """
    Parse histogram bucket bounds such as:
        [100, 200)
        [1K, 2K)
        [1M, 2M)

    Returns the lower and upper bounds in nanoseconds.
    """
    multipliers = {
        "K": 1_000,
        "M": 1_000_000,
        "G": 1_000_000_000,
    }

    value = bound_string.strip().strip("[]() ")

    low_string, high_string = [
        item.strip() for item in value.split(",", 1)
    ]

    def to_ns(value):
        suffix = value[-1].upper()

        if suffix in multipliers:
            return float(value[:-1]) * multipliers[suffix]

        return float(value)

    return to_ns(low_string), to_ns(high_string)


def parse_histogram_name(raw_name):
    """Normalize histogram names from the JSONL trace."""
    name = raw_name

    name = name.replace("_latency_ns", "")
    name = name.replace("_ns", "")

    return name


def get_output_path(name, rw):
    return RESULTS_DIR / f"{name}_{rw}.png"


# =============================================================================
# DATA LOADING
# =============================================================================

def load_macro_csv(csv_path, expected_rw):
    """
    Load macro benchmark data.

    Population and swap-in:
        c_pop_ms
        c_swapin_ms

    Eviction:
        py_evict_ms (the only eviction timing column in the supplied schema)

    Timed-out eviction rows are excluded only from eviction statistics.
    """

    if not csv_path.exists():
        raise FileNotFoundError(f"Missing macro CSV: {csv_path}")

    required_columns = {
        "mode",
        "sharing",
        "access",
        "rw",
        "threads",
        "run_type",
        "c_pop_ms",
        "py_evict_ms",
        "c_swapin_ms",
        "evict_timed_out",
    }

    macro_data = defaultdict(lambda: defaultdict(list))

    with csv_path.open("r", newline="") as f:
        reader = csv.DictReader(f)

        missing = required_columns - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                f"{csv_path}: missing required columns: "
                f"{', '.join(sorted(missing))}"
            )

        for row in reader:

            # Only use the requested thread count.
            try:
                if int(row["threads"]) != THREADS:
                    continue
            except (TypeError, ValueError):
                continue

            # Preserve the original bare-run filtering.
            if row["run_type"].strip().lower() != "bare":
                continue

            # The input directory and rw column must agree.
            row_rw = row["rw"].strip().lower()

            if row_rw != expected_rw:
                continue

            config = make_config_key(
                row["mode"],
                row["sharing"],
                row["access"],
            )

            if config not in CONFIGS:
                continue

            # Population: C-side timing.
            pop_ms = safe_float(row["c_pop_ms"])

            if pop_ms is not None:
                macro_data[config]["pop_ms"].append(pop_ms)

            # Swap-in: C-side timing.
            swapin_ms = safe_float(row["c_swapin_ms"])

            if swapin_ms is not None:
                macro_data[config]["swapin_ms"].append(swapin_ms)

            # Eviction: py_evict_ms is the only eviction timing field
            # in the supplied CSV schema.
            #
            # Exclude timed-out evictions without discarding the other
            # measurements from this trial.
            if not is_timed_out(row["evict_timed_out"]):
                evict_ms = safe_float(row["py_evict_ms"])

                if evict_ms is not None:
                    macro_data[config]["evict_ms"].append(evict_ms)

    return macro_data


def load_traces(jsonl_path, expected_rw):
    """
    Load bpftrace histogram data.

    The trace records must identify:
        mode
        sharing
        access

    The access field is needed to distinguish linear and random runs.

    The original histogram format is preserved.
    """

    if not jsonl_path.exists():
        raise FileNotFoundError(f"Missing trace file: {jsonl_path}")

    bpf_data = defaultdict(lambda: defaultdict(list))
    bpf_histograms = defaultdict(dict)

    with jsonl_path.open("r") as f:
        for line_number, line in enumerate(f, start=1):

            if not line.strip():
                continue

            event = json.loads(line)

            # If rw is present in the trace, verify it.
            trace_rw = event.get("rw")

            if trace_rw is not None:
                if str(trace_rw).strip().lower() != expected_rw:
                    continue

            # The access field is essential to separating linear/random.
            if "access" not in event:
                raise ValueError(
                    f"{jsonl_path}, line {line_number}: trace record has "
                    "no 'access' field. Cannot distinguish linear and "
                    "random traces from this file."
                )

            config = make_config_key(
                event["mode"],
                event["sharing"],
                event["access"],
            )

            if config not in CONFIGS:
                continue

            histograms = event.get("bpftrace_histograms", {})

            for raw_name, info in histograms.items():

                name = parse_histogram_name(raw_name)

                # Estimated mean is in nanoseconds; convert to milliseconds.
                mean_ms = info.get("est_mean_ns", 0.0) / 1e6

                if mean_ms > 0:
                    bpf_data[config][name].append(mean_ms)

                # Keep the latest detailed histogram for Figure 3.
                bpf_histograms[config][name] = info

    return bpf_data, bpf_histograms


def load_dataset(rw, input_dir):
    """Load both macro and trace data for one read/write dataset."""

    macro_csv = input_dir / "macro_trials.csv"
    traces_jsonl = input_dir / "traces.jsonl"

    print(f"\n[+] Loading {rw.upper()} dataset from {input_dir}")

    macro_data = load_macro_csv(macro_csv, rw)

    bpf_data, bpf_histograms = load_traces(traces_jsonl, rw)

    return macro_data, bpf_data, bpf_histograms


# =============================================================================
# FIGURE 1: MACRO EXECUTION BREAKDOWN
# =============================================================================

def plot_figure_1(macro_data, rw):
    """
    Stacked macro execution time.

    Stack order:
        Bottom: Swap-in
        Middle: Eviction
        Top: Population

    Population and swap-in use C-side timings.
    Eviction uses py_evict_ms because c_evict_ms is not present
    in the supplied CSV schema.
    """

    labels = [config_label(config) for config in CONFIGS]

    pop_means = []
    evict_means = []
    swapin_means = []

    for config in CONFIGS:

        pop_stats = compute_stats(macro_data[config]["pop_ms"])
        evict_stats = compute_stats(macro_data[config]["evict_ms"])
        swapin_stats = compute_stats(macro_data[config]["swapin_ms"])

        pop_means.append(pop_stats["mean"])
        evict_means.append(evict_stats["mean"])
        swapin_means.append(swapin_stats["mean"])

    x = np.arange(len(CONFIGS))
    width = 0.62

    fig, ax = plt.subplots(figsize=(13.0, 6.0))

    bottom_evict = np.array(swapin_means)
    bottom_pop = bottom_evict + np.array(evict_means)

    # Keep the original stack order and colors.
    ax.bar(
        x,
        swapin_means,
        width,
        label="Swap-In (Major Faults)",
        color="#74add1",
        edgecolor="black",
        linewidth=0.8,
    )

    ax.bar(
        x,
        evict_means,
        width,
        bottom=bottom_evict,
        label="Eviction (Swap-Out)",
        color="#f46d43",
        edgecolor="black",
        linewidth=0.8,
    )

    ax.bar(
        x,
        pop_means,
        width,
        bottom=bottom_pop,
        label="Population (Dirtying)",
        color="#4575b4",
        edgecolor="black",
        linewidth=0.8,
    )

    # Annotate segment durations. Avoid labels on tiny segments.
    for i in range(len(CONFIGS)):

        if swapin_means[i] > 0:
            ax.text(
                x[i],
                swapin_means[i] / 2,
                f"{swapin_means[i]:.0f} ms",
                ha="center",
                va="center",
                color="black",
                fontsize=8,
                fontweight="bold",
            )

        if evict_means[i] > 0:
            ax.text(
                x[i],
                bottom_evict[i] + evict_means[i] / 2,
                f"{evict_means[i]:.0f} ms",
                ha="center",
                va="center",
                color="white",
                fontsize=8,
                fontweight="bold",
            )

        if pop_means[i] > 0:
            ax.text(
                x[i],
                bottom_pop[i] + pop_means[i] / 2,
                f"{pop_means[i]:.0f} ms",
                ha="center",
                va="center",
                color="white",
                fontsize=8,
                fontweight="bold",
            )

        total = (
            swapin_means[i]
            + evict_means[i]
            + pop_means[i]
        )

        if total > 0:
            ax.text(
                x[i],
                total + max(1.0, total * 0.015),
                f"{total:.0f} ms",
                ha="center",
                va="bottom",
                fontsize=9,
                fontweight="bold",
            )

    ax.set_ylabel("Wall-Clock Execution Time (ms)")
    ax.set_title(
        f"Macro Execution Breakdown — {rw.capitalize()} "
        f"(1 Thread)",
        pad=15,
        fontweight="bold",
    )

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")

    ax.legend(
        loc="upper center",
        bbox_to_anchor=(0.5, 1.13),
        ncol=3,
        framealpha=0.95,
    )

    maximum = max(
        (
            swapin_means[i]
            + evict_means[i]
            + pop_means[i]
            for i in range(len(CONFIGS))
        ),
        default=0,
    )

    ax.set_ylim(0, maximum * 1.22 if maximum > 0 else 1)

    # Explain the eviction timing source directly in the figure.
    fig.text(
        0.5,
        0.015,
        "Population and swap-in: C-side timings; "
        "eviction: py_evict_ms (no c_evict_ms column available).",
        ha="center",
        fontsize=8,
        color="#555555",
    )

    fig.tight_layout(rect=(0, 0.04, 1, 1))

    output = get_output_path(
        "fig1_macro_execution_breakdown",
        rw,
    )

    fig.savefig(output)
    fig.savefig(output.with_suffix(".pdf"))

    plt.close(fig)

    print(f"[+] Saved Figure 1: {output}")


# =============================================================================
# FIGURE 2: IN-KERNEL EVICTION BREAKDOWN
# =============================================================================

def plot_figure_2(bpf_data, rw):
    """
    Stacked in-kernel eviction latency.

    Components:
        - Reverse mapping (unmap)
        - Swap allocation (add_to_swap)
        - Outbound writeback (writepage)
        - THP splitting (pmd_split + split_list)
    """

    labels = [config_label(config) for config in CONFIGS]

    unmap_values = []
    alloc_values = []
    write_values = []
    split_values = []

    for config in CONFIGS:

        unmap = compute_stats(
            bpf_data[config].get("unmap", [])
        )["mean"]

        alloc = compute_stats(
            bpf_data[config].get("add_to_swap", [])
        )["mean"]

        write = compute_stats(
            bpf_data[config].get("writepage", [])
        )["mean"]

        pmd = compute_stats(
            bpf_data[config].get("pmd_split", [])
        )["mean"]

        split_list = compute_stats(
            bpf_data[config].get("split_list", [])
        )["mean"]

        unmap_values.append(unmap)
        alloc_values.append(alloc)
        write_values.append(write)
        split_values.append(pmd + split_list)

    x = np.arange(len(CONFIGS))
    width = 0.62

    fig, ax = plt.subplots(figsize=(13.0, 6.0))

    bottom_alloc = np.array(unmap_values)
    bottom_write = bottom_alloc + np.array(alloc_values)
    bottom_split = bottom_write + np.array(write_values)

    ax.bar(
        x,
        unmap_values,
        width,
        label="Reverse Mapping (try_to_unmap)",
        color="#2b83ba",
        edgecolor="black",
        linewidth=0.8,
    )

    ax.bar(
        x,
        alloc_values,
        width,
        bottom=bottom_alloc,
        label="Swap Allocation (add_to_swap)",
        color="#abdda4",
        edgecolor="black",
        linewidth=0.8,
    )

    ax.bar(
        x,
        write_values,
        width,
        bottom=bottom_write,
        label="Outbound Writeback (swap_writepage)",
        color="#fdae61",
        edgecolor="black",
        linewidth=0.8,
    )

    ax.bar(
        x,
        split_values,
        width,
        bottom=bottom_split,
        label="THP Splitting (pmd_split + split_list)",
        color="#d7191c",
        edgecolor="black",
        linewidth=0.8,
    )

    totals = (
        bottom_split
        + np.array(split_values)
    )

    # Annotate each segment.
    for i in range(len(CONFIGS)):

        if unmap_values[i] > 0:
            ax.text(
                x[i],
                unmap_values[i] / 2,
                f"{unmap_values[i]:.0f}ms",
                ha="center",
                va="center",
                color="white",
                fontsize=8,
                fontweight="bold",
            )

        if alloc_values[i] > 0:
            ax.text(
                x[i],
                bottom_alloc[i] + alloc_values[i] / 2,
                f"{alloc_values[i]:.0f}ms",
                ha="center",
                va="center",
                color="black",
                fontsize=8,
                fontweight="bold",
            )

        if write_values[i] > 0:
            ax.text(
                x[i],
                bottom_write[i] + write_values[i] / 2,
                f"{write_values[i]:.0f}ms",
                ha="center",
                va="center",
                color="black",
                fontsize=8,
                fontweight="bold",
            )

        if split_values[i] > 1.0:
            ax.text(
                x[i],
                bottom_split[i] + split_values[i] / 2,
                f"{split_values[i]:.0f}ms",
                ha="center",
                va="center",
                color="white",
                fontsize=8,
                fontweight="bold",
            )

        if totals[i] > 0:
            ax.text(
                x[i],
                totals[i] + max(0.5, totals[i] * 0.015),
                f"{totals[i]:.1f} ms",
                ha="center",
                va="bottom",
                fontsize=9,
                fontweight="bold",
            )

    ax.set_ylabel("In-Kernel Eviction Latency (ms)")
    ax.set_title(
        f"In-Kernel Eviction Breakdown — {rw.capitalize()} "
        f"(1 Thread)",
        pad=15,
        fontweight="bold",
    )

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontweight="bold")

    ax.legend(
        loc="upper center",
        bbox_to_anchor=(0.5, 1.15),
        ncol=2,
        framealpha=0.95,
    )

    maximum = max(totals, default=0)
    ax.set_ylim(0, maximum * 1.25 if maximum > 0 else 1)

    fig.tight_layout()

    output = get_output_path(
        "fig2_kernel_eviction_breakdown",
        rw,
    )

    fig.savefig(output)
    fig.savefig(output.with_suffix(".pdf"))

    plt.close(fig)

    print(f"[+] Saved Figure 2: {output}")


# =============================================================================
# FIGURE 3: BPFTRACE PER-CALL LATENCY SPECTRUM
# =============================================================================

def plot_figure_3(bpf_histograms, rw):
    """
    Plot the original histogram latency spectrum.

    To preserve the original figure's focus on THP private runs, this
    figure selects:
        - mode = thp
        - sharing = private

    Both access patterns are displayed:
        - linear
        - random

    Each function's horizontal line represents its non-zero bucket range.
    The red marker represents the mode bucket.
    """

    funcs = [
        ("unmap", "try_to_unmap (rmap)"),
        ("add_to_swap", "add_to_swap_profiling"),
        ("writepage", "swap_writepage (outbound)"),
        ("pmd_split", "__split_huge_pmd"),
        ("split_list", "split_huge_page_to_list"),
        ("hermit_readahead", "hermit_swapin_readahead"),
        ("swapin", "do_swap_page_profiling"),
    ]

    plot_rows = []

    for access in ACCESS:

        config = ("thp", "private", access)
        histograms = bpf_histograms.get(config, {})

        for key, display_name in funcs:

            info = histograms.get(key)

            if not info or info.get("invocations", 0) == 0:
                continue

            buckets = info.get("buckets", [])

            if not buckets:
                continue

            non_zero_buckets = [
                bucket
                for bucket in buckets
                if bucket.get("count", 0) > 0
            ]

            if not non_zero_buckets:
                continue

            try:
                first_low, _ = parse_bound(
                    non_zero_buckets[0]["range"]
                )

                _, last_high = parse_bound(
                    non_zero_buckets[-1]["range"]
                )

                mode_low, mode_high = parse_bound(
                    info["mode_bucket"]
                )

            except (KeyError, ValueError, IndexError):
                print(
                    f"[-] Skipping malformed histogram: "
                    f"{access}/{key}"
                )
                continue

            mode_mid = (mode_low + mode_high) / 2.0

            plot_rows.append({
                "name": f"{access.capitalize()} — {display_name}",
                "access": access,
                "calls": info["invocations"],
                "min_ns": max(first_low, 1.0),
                "max_ns": last_high,
                "mode_ns": mode_mid,
                "mode_str": info["mode_bucket"],
            })

    if not plot_rows:
        print(
            f"[-] No suitable THP-private histograms for "
            f"Figure 3 ({rw})."
        )
        return

    fig, ax = plt.subplots(figsize=(10.0, 6.0))

    y_pos = np.arange(len(plot_rows))

    access_colors = {
        "linear": "#2b83ba",
        "random": "#f46d43",
    }

    for idx, row in enumerate(plot_rows):

        color = access_colors[row["access"]]

        # Full min-to-max latency spread.
        ax.plot(
            [row["min_ns"], row["max_ns"]],
            [idx, idx],
            color=color,
            linewidth=3,
            solid_capstyle="round",
        )

        # Peak mode marker.
        ax.scatter(
            [row["mode_ns"]],
            [idx],
            color="#d7191c",
            s=80,
            zorder=5,
        )

        # Invocation count annotation.
        ax.text(
            row["max_ns"] * 1.3,
            idx,
            f"{row['calls']:,} calls "
            f"(Peak: {row['mode_str']})",
            va="center",
            fontsize=8.5,
            fontweight="bold",
            color="#333333",
        )

    ax.set_xscale("log")

    ax.set_yticks(y_pos)
    ax.set_yticklabels(
        [row["name"] for row in plot_rows],
        fontweight="bold",
    )

    ax.set_xlabel(
        "Per-Call Execution Latency (Nanoseconds, Log Scale)"
    )

    ax.set_title(
        f"Micro-Architectural Latency Hierarchy & Dispersion "
        f"(THP Private — {rw.capitalize()})",
        pad=12,
        fontweight="bold",
    )

    # Custom time milestone labels.
    milestones = [
        (1_000, "1 μs"),
        (10_000, "10 μs"),
        (100_000, "100 μs"),
    ]

    for value, label in milestones:
        ax.axvline(
            value,
            color="gray",
            linestyle=":",
            alpha=0.6,
        )

        ax.text(
            value,
            len(plot_rows) - 0.4,
            label,
            color="gray",
            fontsize=9,
            ha="center",
        )

    ax.set_xlim(100, 10_000_000)
    ax.set_ylim(-0.8, len(plot_rows) + 0.2)

    from matplotlib.lines import Line2D

    legend_elements = [
        Line2D(
            [0], [0],
            color="#2b83ba",
            lw=3,
            label="Linear access",
        ),
        Line2D(
            [0], [0],
            color="#f46d43",
            lw=3,
            label="Random access",
        ),
        Line2D(
            [0], [0],
            marker="o",
            color="w",
            markerfacecolor="#d7191c",
            markersize=8,
            label="Peak Mode Bucket",
        ),
    ]

    ax.legend(
        handles=legend_elements,
        loc="lower right",
        framealpha=0.95,
    )

    fig.tight_layout()

    output = get_output_path(
        "fig3_bpftrace_latency_hierarchy",
        rw,
    )

    fig.savefig(output)
    fig.savefig(output.with_suffix(".pdf"))

    plt.close(fig)

    print(f"[+] Saved Figure 3: {output}")


# =============================================================================
# MAIN
# =============================================================================

def main():

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    for rw, input_dir in INPUT_DIRS.items():

        try:
            macro_data, bpf_data, bpf_histograms = load_dataset(
                rw,
                input_dir,
            )

        except (FileNotFoundError, ValueError, KeyError) as error:
            sys.exit(f"\n[!] Error loading {rw} dataset: {error}")

        print(f"\n[+] Generating {rw.upper()} figures")

        plot_figure_1(macro_data, rw)
        plot_figure_2(bpf_data, rw)
        plot_figure_3(bpf_histograms, rw)

    print(
        f"\n[✓] All available figures generated in "
        f"{RESULTS_DIR}/\n"
    )


if __name__ == "__main__":
    main()