#!/usr/bin/env python3
"""
inspect_evict.py - Decomposes shrink_page_list / memory_high_write during eviction
"""
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

def analyze_evict(data_file):
    cmd = f"sudo perf script -f -i {data_file} | {common.FLAMEGRAPH_DIR}/stackcollapse-perf.pl"
    p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, text=True)
    lines = p.stdout.splitlines()

    total_samples = 0
    categories = defaultdict(int)

    for line in lines:
        if not line.strip(): continue
        stack, count_str = line.rsplit(" ", 1)
        count = int(count_str)
        total_samples += count

        if "split_huge_page" in stack or "split_huge_pmd" in stack:
            categories["THP Splitting (__split_huge_page / split_pmd)"] += count
        elif "try_to_unmap" in stack or "rmap_walk" in stack:
            categories["Reverse Mapping (try_to_unmap)"] += count
        elif "swap_writepage" in stack or "frontswap" in stack or "rswap" in stack:
            categories["Writeback & Network (swap_writepage / rswap)"] += count
        elif "add_to_swap" in stack:
            categories["Swap Allocation (add_to_swap)"] += count
        else:
            categories["Other Reclaim Overhead"] += count

    print(f"\nDecomposition of {data_file} (Total Samples: {total_samples}):")
    print("-" * 65)
    for cat, count in sorted(categories.items(), key=lambda x: x[1], reverse=True):
        pct = (count / total_samples) * 100 if total_samples > 0 else 0
        print(f"  {cat:<45} | {pct:6.2f}% ({count} samples)")

if __name__ == "__main__":
    analyze_evict(common.results_dir("flamegraph") / "perf_evict.data")