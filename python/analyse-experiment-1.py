#!/usr/bin/env python3
"""
analyze_results.py - Analyzes Hermit THP Swap Microbenchmark Results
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

def parse_bpftrace_bound(val_str: str) -> float:
    val_str = val_str.strip()
    if not val_str:
        return 0.0
    multipliers = {
        'K': 1024.0, 'k': 1024.0,
        'M': 1024.0 * 1024.0, 'm': 1024.0 * 1024.0,
        'G': 1024.0 * 1024.0 * 1024.0, 'g': 1024.0 * 1024.0 * 1024.0,
    }
    if val_str[-1] in multipliers:
        return float(val_str[:-1]) * multipliers[val_str[-1]]
    return float(val_str)

def format_ns_human(ns: float) -> str:
    if ns >= 1_000_000_000:
        return f"{ns / 1_000_000_000:.3f} s"
    elif ns >= 1_000_000:
        return f"{ns / 1_000_000:.2f} ms"
    elif ns >= 1_000:
        return f"{ns / 1_000:.2f} us"
    else:
        return f"{ns:.1f} ns"

def parse_perf_file(file_path: Path) -> Dict[str, Any]:
    metrics = {
        "cycles": None,
        "instructions": None,
        "L1-icache-load-misses": None,
        "ipc": None
    }
    if not file_path.exists():
        return metrics

    content = file_path.read_text(errors="ignore")
    for line in content.splitlines():
        line = line.strip()
        if "cycles" in line and metrics["cycles"] is None:
            m = re.search(r"([\d,]+)\s+cycles", line)
            if m: metrics["cycles"] = int(m.group(1).replace(",", ""))

        if "instructions" in line and metrics["instructions"] is None:
            m = re.search(r"([\d,]+)\s+instructions", line)
            if m: metrics["instructions"] = int(m.group(1).replace(",", ""))

        if "L1-icache-load-misses" in line and metrics["L1-icache-load-misses"] is None:
            m = re.search(r"([\d,]+)\s+L1-icache-load-misses", line)
            if m: metrics["L1-icache-load-misses"] = int(m.group(1).replace(",", ""))

    if metrics["cycles"] and metrics["instructions"] and metrics["cycles"] > 0:
        metrics["ipc"] = round(metrics["instructions"] / metrics["cycles"], 2)

    return metrics

def parse_bpftrace_file(file_path: Path) -> Dict[str, Any]:
    res = {"counters": {}, "histograms": {}}
    if not file_path.exists():
        return res

    content = file_path.read_text(errors="ignore")
    
    current_map = None
    raw_histograms: Dict[str, List[tuple]] = {}

    # State-machine line parser (immune to regex split issues)
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue

        # 1. Match scalar counters: @name: 1234
        scalar_match = re.match(r"^@([a-zA-Z0-9_]+):\s*(\d+)$", line)
        if scalar_match:
            res["counters"][scalar_match.group(1)] = int(scalar_match.group(2))
            current_map = None
            continue

        # 2. Match histogram map header: @name:
        map_match = re.match(r"^@([a-zA-Z0-9_]+):", line)
        if map_match:
            current_map = map_match.group(1)
            if current_map not in raw_histograms:
                raw_histograms[current_map] = []
            continue

        # 3. Match histogram bucket: [256, 512) 95977 |@@@@|
        if current_map:
            bucket_match = re.match(r"^\[\s*([0-9A-Za-z.]+)\s*,\s*([0-9A-Za-z.]+)\s*[\)\]]\s+(\d+)", line)
            if bucket_match:
                low_str, high_str, count_str = bucket_match.groups()
                raw_histograms[current_map].append((low_str, high_str, int(count_str)))

    # Compute bounds and human-readable stats for each histogram
    for map_name, buckets in raw_histograms.items():
        total_invocations = 0
        min_time_ns = 0.0
        max_time_ns = 0.0
        mode_bucket = "N/A"
        mode_count = -1
        parsed_buckets = []

        for low_str, high_str, count in buckets:
            low = parse_bpftrace_bound(low_str)
            high = parse_bpftrace_bound(high_str)

            total_invocations += count
            min_time_ns += low * count
            max_time_ns += high * count

            parsed_buckets.append({
                "range": f"[{low_str}, {high_str})",
                "count": count
            })

            if count > mode_count and count > 0:
                mode_count = count
                mode_bucket = f"[{low_str}, {high_str})"

        est_mean_ns = (min_time_ns + max_time_ns) / 2.0 if total_invocations > 0 else 0.0

        res["histograms"][map_name] = {
            "invocations": total_invocations,
            "min_time_ns": min_time_ns,
            "max_time_ns": max_time_ns,
            "est_mean_ns": est_mean_ns,
            "min_time_human": format_ns_human(min_time_ns),
            "max_time_human": format_ns_human(max_time_ns),
            "est_mean_human": format_ns_human(est_mean_ns),
            "mode_bucket": mode_bucket,
            "buckets": parsed_buckets
        }

    return res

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
    json_path.write_text(json.dumps(full_report, indent=2))

    md_path = output_dir / "summary_report.md"
    with open(md_path, "w") as f:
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
    parser.add_argument("-i", "--input-dir", type=Path, default=Path("./results_hermit_overhead"))
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("./results"))
    args = parser.parse_args()
    analyze_benchmark_dir(args.input_dir, args.output_dir)