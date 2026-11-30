#!/usr/bin/env python3
"""
inspect-anomalies.py - Drills down into warnings reported by verify-data-sanity.py
"""

import csv
import json
import sys
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

RESULTS_DIR = common.results_dir()
MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

def main():
    print("================================================================================")
    print("                     BENCHMARK ANOMALY DEEP-DIVE")
    print("================================================================================\n")

    # -------------------------------------------------------------------------
    # 1. PAGE VOLUME ANOMALIES (pswpin / pswpout)
    # -------------------------------------------------------------------------
    print("--- 1. Page Volume Deviations (Expected ~262,144 pages) ---")
    volume_anomalies = []
    with open(MACRO_CSV, "r") as f:
        reader = csv.DictReader(f)
        for r in reader:
            swpin = int(r["pswpin"])
            swpout = int(r["pswpout"])
            # Flag anything deviating by more than 0.5% (approx 1,300 pages)
            if not (260800 <= swpin <= 263500) or not (260800 <= swpout <= 263500):
                volume_anomalies.append(r)

    if not volume_anomalies:
        print("  [✓] All runs are strictly within normal bounds (~262,144 pages).\n")
    else:
        print(f"  Found {len(volume_anomalies)} runs with page volume variations:\n")
        print(f"  {'Trial':<6} | {'Config':<20} | {'Type':<8} | {'pswpout':<10} | {'pswpin':<10} | {'pgmajfault':<10}")
        print("  " + "-" * 72)
        for r in volume_anomalies:
            cfg = f"{r['mode']}_{r['sharing']}"
            print(f"  {r['trial_id']:<6} | {cfg:<20} | {r['run_type']:<8} | {int(r['pswpout']):<10,d} | {int(r['pswpin']):<10,d} | {int(r['pgmajfault']):<10,d}")
        print()

    # -------------------------------------------------------------------------
    # 2. VARIANCE IN 4k_shared_bare EVICTION (Evict CV = 6.46%)
    # -------------------------------------------------------------------------
    print("--- 2. Breakdown of 4k_shared_bare Eviction Latencies ---")
    evict_times = []
    with open(MACRO_CSV, "r") as f:
        reader = csv.DictReader(f)
        for r in reader:
            if r["mode"] == "4k" and r["sharing"] == "shared" and r["run_type"] == "bare":
                evict_times.append({
                    "trial_id": r["trial_id"],
                    "iteration": r["iteration"],
                    "evict_ms": float(r["py_evict_ms"]),
                    "swapin_ms": float(r["c_swapin_ms"]),
                    "cycles": int(r["cycles"]) if r["cycles"] and r["cycles"] != "None" else "N/A"
                })

    if evict_times:
        mean_evict = sum(x["evict_ms"] for x in evict_times) / len(evict_times)
        print(f"  Average Eviction: {mean_evict:.2f} ms\n")
        print(f"  {'Trial':<6} | {'Iter':<5} | {'Evict (ms)':<12} | {'Delta vs Mean':<14} | {'SwapIn (ms)':<12}")
        print("  " + "-" * 60)
        for x in evict_times:
            delta = x["evict_ms"] - mean_evict
            delta_pct = (delta / mean_evict) * 100
            print(f"  {x['trial_id']:<6} | {x['iteration']:<5} | {x['evict_ms']:<12.2f} | {delta_pct:+6.2f}% ({delta:+5.1f}ms) | {x['swapin_ms']:<12.2f}")
        print()

    # -------------------------------------------------------------------------
    # 3. THP SPLIT INVOCATIONS IN traces.jsonl
    # -------------------------------------------------------------------------
    print("--- 3. THP split_huge_page Invocations in bpftrace Traces ---")
    thp_splits = []
    with open(TRACES_JSONL, "r") as f:
        for line in f:
            if not line.strip(): continue
            entry = json.loads(line)
            if entry["mode"] == "thp":
                split_calls = entry.get("bpftrace_counters", {}).get("split_invocations", 0)
                # Check histogram call count as fallback
                hist_calls = entry.get("bpftrace_histograms", {}).get("split_huge_page_to_list", {}).get("invocations", 0)
                thp_splits.append({
                    "trial_id": entry["trial_id"],
                    "iteration": entry["iteration"],
                    "sharing": entry["sharing"],
                    "split_invocations": split_calls,
                    "histogram_calls": hist_calls
                })

    print(f"  {'Trial':<6} | {'Iter':<5} | {'Sharing':<10} | {'split_invocations':<18} | {'Histogram Calls':<16} | Status")
    print("  " + "-" * 75)
    for s in thp_splits:
        effective = max(s["split_invocations"], s["histogram_calls"])
        status = "[✓] Exactly 512" if effective == 512 else f"[!] {effective} (Expected 512)"
        print(f"  {s['trial_id']:<6} | {s['iteration']:<5} | {s['sharing']:<10} | {s['split_invocations']:<18} | {s['histogram_calls']:<16} | {status}")
    print("\n================================================================================")

if __name__ == "__main__":
    main()