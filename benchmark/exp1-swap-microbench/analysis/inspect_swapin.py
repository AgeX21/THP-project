#!/usr/bin/env python3
"""
inspect_swapin.py - Quantifies sub-function weights inside do_swap_page_profiling
"""

import sys
import subprocess
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

def main():
    # Generate collapsed stacks if not present
    try:
        p = subprocess.run(
            f"sudo perf script -f -i {common.results_dir('flamegraph')}/perf_swapin.data | {common.FLAMEGRAPH_DIR}/stackcollapse-perf.pl",
            shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True
        )
        lines = p.stdout.splitlines()
    except Exception as e:
        sys.exit(f"Error reading perf_swapin.data: {e}")

    total_do_swap_samples = 0
    direct_children = defaultdict(int)
    readahead_children = defaultdict(int)
    rswap_children = defaultdict(int)

    for line in lines:
        if "do_swap_page_profiling" not in line:
            continue

        stack_str, count_str = line.rsplit(" ", 1)
        count = int(count_str)
        frames = stack_str.split(";")

        try:
            idx = frames.index("do_swap_page_profiling")
        except ValueError:
            continue

        total_do_swap_samples += count

        # Direct child of do_swap_page_profiling
        if idx + 1 < len(frames):
            child = frames[idx + 1]
            direct_children[child] += count

        # Children of hermit_swapin_readahead
        if "hermit_swapin_readahead" in frames:
            rh_idx = frames.index("hermit_swapin_readahead")
            if rh_idx + 1 < len(frames):
                readahead_children[frames[rh_idx + 1]] += count

        # Operations inside rswap_client
        for f in frames:
            if "rswap_client" in f:
                r_idx = frames.index(f)
                if r_idx + 1 < len(frames):
                    rswap_children[frames[r_idx + 1]] += count
                break

    if total_do_swap_samples == 0:
        print("No samples found inside do_swap_page_profiling.")
        return

    print("=" * 85)
    print("      QUANTITATIVE DECOMPOSITION OF do_swap_page_profiling")
    print("=" * 85)
    print(f"Total Page Fault Samples: {total_do_swap_samples:,} (100.00%)\n")

    print(f"{'Component / Subroutine':<45} | {'Samples':<10} | {'Share of Fault'}")
    print("-" * 85)

    # 1. Direct children of do_swap_page_profiling
    for child, count in sorted(direct_children.items(), key=lambda x: x[1], reverse=True):
        pct = (count / total_do_swap_samples) * 100
        print(f"├── {child:<41} | {count:<10,} | {pct:6.2f}%")

        # If it's readahead, drill down into its sub-calls
        if child == "hermit_swapin_readahead":
            for rh_child, rh_count in sorted(readahead_children.items(), key=lambda x: x[1], reverse=True):
                rh_pct = (rh_count / total_do_swap_samples) * 100
                print(f"│   ├── {rh_child:<37} | {rh_count:<10,} | {rh_pct:6.2f}%")

                if "frontswap" in rh_child or "swap_readpage" in rh_child:
                    for rs_child, rs_count in sorted(rswap_children.items(), key=lambda x: x[1], reverse=True):
                        rs_pct = (rs_count / total_do_swap_samples) * 100
                        print(f"│   │   └── {rs_child:<33} | {rs_count:<10,} | {rs_pct:6.2f}%")

    # Estimate remaining unprobed time (PTL locks, PTE commits, alloc)
    accounted = sum(direct_children.values())
    unaccounted = total_do_swap_samples - accounted
    if unaccounted > 0:
        pct = (unaccounted / total_do_swap_samples) * 100
        print(f"└── {'[PTL Commitment, Alloc & PTE Commit]':<41} | {unaccounted:<10,} | {pct:6.2f}%")

    print("=" * 85)

if __name__ == "__main__":
    main()