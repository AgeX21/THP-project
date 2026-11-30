#!/usr/bin/env python3
"""
analyze-overhead.py - Analyzes Hermit THP Swap Microbenchmark Results

Run from benchmark/exp1-swap-microbench:
    python3 analysis/analyze-overhead.py -i results_hermit_overhead -o results
Robustly parses perf stat files and bpftrace histograms/counters.
"""

import os
import sys
import re
import json
import csv
import argparse
from pathlib import Path
from typing import Dict, Any, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from common import parse_perf_file, parse_bpftrace_file, results_dir  # noqa: E402


def resolve_file(input_dir: Path, cfg: str, file_type: str) -> Optional[Path]:
    """Fuzzy resolver for file names to prevent naming mismatch bugs."""
    if file_type == "bare_perf":
        candidates = [input_dir / f"{cfg}_bare_perf.txt"]
    elif file_type == "inst_perf":
        candidates = [input_dir / f"{cfg}_bpftrace_perf.txt"]
    elif file_type == "bpftrace":
        candidates = [
            input_dir / f"{cfg}_bpftrace.txt",
            input_dir / f"{cfg}_bpftrace_bpftrace.txt", # Handles double-suffix from bash
            input_dir / f"{cfg}.txt"
        ]
    else:
        return None

    for c in candidates:
        if c.exists():
            return c

    # Fallback search
    if file_type == "bpftrace":
        for p in input_dir.glob(f"{cfg}*bpftrace*.txt"):
            if "_perf" not in p.name:
                return p

    return None

def analyze_benchmark_dir(input_dir: Path, output_dir: Path):
    output_dir.mkdir(parents=True, exist_ok=True)

    # Detect configs from perf files
    configs = set()
    for f in input_dir.glob("*_perf.txt"):
        name = f.stem.replace("_perf", "")
        parts = name.split("_")
        if len(parts) >= 3 and parts[-1] in ("bare", "bpftrace"):
            configs.add("_".join(parts[:-1]))

    configs = sorted(list(configs))
    if not configs:
        print(f"[-] No test files found in {input_dir}")
        return

    full_report = {}
    observer_rows = []
    bpftrace_rows = []

    for cfg in configs:
        bare_perf_file = resolve_file(input_dir, cfg, "bare_perf")
        inst_perf_file = resolve_file(input_dir, cfg, "inst_perf")
        bpftrace_file = resolve_file(input_dir, cfg, "bpftrace")

        if not bpftrace_file:
            print(f"[!] Warning: No bpftrace file found for configuration '{cfg}' in {input_dir}")
        else:
            print(f"[+] Loaded bpftrace file for {cfg}: {bpftrace_file.name}")

        bare_perf = parse_perf_file(bare_perf_file) if bare_perf_file else {}
        inst_perf = parse_perf_file(inst_perf_file) if inst_perf_file else {}
        bpftrace_data = parse_bpftrace_file(bpftrace_file) if bpftrace_file else {"counters": {}, "histograms": {}}

        # Perf comparison
        perf_comp = {}
        for metric in ["cycles", "instructions", "L1-icache-load-misses"]:
            b_val = bare_perf.get(metric)
            i_val = inst_perf.get(metric)
            delta_pct = None
            if b_val and i_val and b_val > 0:
                delta_pct = round(((i_val - b_val) / b_val) * 100.0, 2)

            perf_comp[metric] = {"bare": b_val, "instrumented": i_val, "delta_pct": delta_pct}
            observer_rows.append({
                "config": cfg,
                "metric": metric,
                "bare": b_val if b_val is not None else "N/A",
                "instrumented": i_val if i_val is not None else "N/A",
                "delta_pct": f"{delta_pct:+.2f}%" if delta_pct is not None else "N/A"
            })

        # Bpftrace summary
        # If split_invocations is 0 in counters, ensure it appears even if histogram was empty
        if "split_invocations" in bpftrace_data["counters"] and "split_latency_ns" not in bpftrace_data["histograms"]:
            bpftrace_rows.append({
                "config": cfg,
                "function": "split_huge_page_to_list",
                "calls": bpftrace_data["counters"]["split_invocations"],
                "range": "[0 ns, 0 ns)",
                "mean": "0.00 ns",
                "mode": "N/A"
            })

        for hist_name, info in bpftrace_data["histograms"].items():
            clean_name = hist_name.replace("_latency_ns", "").replace("@", "")
            bpftrace_rows.append({
                "config": cfg,
                "function": clean_name,
                "calls": info["invocations"],
                "range": f"[{info['min_time_human']}, {info['max_time_human']})",
                "mean": info["est_mean_human"],
                "mode": info["mode_bucket"]
            })

        full_report[cfg] = {
            "perf_bare": bare_perf,
            "perf_instrumented": inst_perf,
            "bpftrace_counters": bpftrace_data["counters"],
            "bpftrace_histograms": bpftrace_data["histograms"]
        }

    # =========================================================================
    # Terminal Display
    # =========================================================================
    print("\n" + "=" * 90)
    print("                     1. PERF OBSERVER EFFECT AUDIT")
    print("=" * 90)
    print(f"{'Configuration':<18} | {'Metric':<24} | {'Bare':<14} | {'Instrumented':<14} | {'Delta (%)':<10}")
    print("-" * 90)
    for r in observer_rows:
        b_str = f"{r['bare']:,}" if isinstance(r['bare'], int) else str(r['bare'])
        i_str = f"{r['instrumented']:,}" if isinstance(r['instrumented'], int) else str(r['instrumented'])
        print(f"{r['config']:<18} | {r['metric']:<24} | {b_str:<14} | {i_str:<14} | {r['delta_pct']:<10}")

    print("\n" + "=" * 95)
    print("         2. BPFTRACE KERNEL FUNCTION EXECUTION BOUNDS [MIN_TIME, MAX_TIME)")
    print("=" * 95)
    print(f"{'Configuration':<14} | {'Function Probed':<26} | {'Calls':<8} | {'[Min Time, Max Time)':<24} | {'Est. Mean':<10} | {'Mode Bucket'}")
    print("-" * 95)
    for r in bpftrace_rows:
        print(f"{r['config']:<14} | {r['function']:<26} | {r['calls']:<8,} | {r['range']:<24} | {r['mean']:<10} | {r['mode']}")
    print("=" * 95 + "\n")

    # =========================================================================
    # Save Artifacts
    # =========================================================================
    json_path = output_dir / "parsed_benchmark_data.json"
    json_path.write_text(json.dumps(full_report, indent=2), encoding="utf-8")

    md_path = output_dir / "summary_report.md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# Overhead of Swap Operations: Analysis Report\n\n")
        f.write("## 1. Instrumentation Observer Effect Validation\n\n")
        f.write("| Configuration | Metric | Bare Run | Instrumented Run | Overhead (Δ%) |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- |\n")
        for r in observer_rows:
            b_str = f"{r['bare']:,}" if isinstance(r['bare'], int) else str(r['bare'])
            i_str = f"{r['instrumented']:,}" if isinstance(r['instrumented'], int) else str(r['instrumented'])
            f.write(f"| {r['config']} | `{r['metric']}` | {b_str} | {i_str} | **{r['delta_pct']}** |\n")

        f.write("\n## 2. In-Kernel Swap Latency Breakdown and Time Bounds\n\n")
        f.write("| Configuration | Function Probed | Invocations | Bounded Duration `[T_min, T_max)` | Est. Mean Duration | Peak Mode Bucket |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- | :--- |\n")
        for r in bpftrace_rows:
            f.write(f"| {r['config']} | `{r['function']}` | {r['calls']:,} | `{r['range']}` | **{r['mean']}** | `{r['mode']}` |\n")

    print(f"[+] Complete report saved to: {md_path}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Analyze THP Swap Microbenchmark Results")
    parser.add_argument("-i", "--input-dir", type=Path, default=None, help="default: newest results_hermit_overhead_<timestamp>/")
    parser.add_argument("-o", "--output-dir", type=Path, default=None, help="default: the input directory")
    args = parser.parse_args()
    args.input_dir = args.input_dir or results_dir("hermit_overhead")
    args.output_dir = args.output_dir or args.input_dir
    analyze_benchmark_dir(args.input_dir, args.output_dir)