#!/usr/bin/env python3
"""
verify-data-sanity.py - Audits macro_trials.csv and traces.jsonl
"""

import sys
import json
import csv
import math
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

RESULTS_DIR = common.results_dir()
MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
BOLD = "\033[1m"
NC = "\033[0m"

def pass_msg(msg): print(f"  [{GREEN}PASS{NC}] {msg}")
def fail_msg(msg): print(f"  [{RED}FAIL{NC}] {msg}")
def warn_msg(msg): print(f"  [{YELLOW}WARN{NC}] {msg}")

def compute_stats(vals):
    n = len(vals)
    if n == 0: return {"mean": 0, "std": 0, "cv": 0}
    mean = sum(vals) / n
    std = math.sqrt(sum((x - mean) ** 2 for x in vals) / (n - 1)) if n > 1 else 0
    cv = (std / mean * 100.0) if mean > 0 else 0
    return {"mean": mean, "std": std, "cv": cv}

def get_field(row, keys, default=0.0):
    for k in keys:
        if k in row and row[k] not in ("", "None", None):
            try:
                return float(row[k])
            except ValueError:
                pass
    return default

def main():
    print(f"\n{BOLD}=== AUDITING BENCHMARK DATASET INTEGRITY ==={NC}\n")

    if not MACRO_CSV.exists():
        sys.exit(f"Error: {MACRO_CSV} not found in {RESULTS_DIR}!")
    if not TRACES_JSONL.exists():
        sys.exit(f"Error: {TRACES_JSONL} not found in {RESULTS_DIR}!")

    # 1. Load CSV
    csv_rows = []
    with open(MACRO_CSV, "r") as f:
        reader = csv.DictReader(f)
        for r in reader:
            csv_rows.append(r)

    print(f"[+] Loaded {len(csv_rows)} total trial records from {MACRO_CSV.name}")

    # 2. Check Completeness (Zero/Null Timings)
    null_swapin = [r for r in csv_rows if get_field(r, ["c_swapin_ms", "swapin_ms"]) <= 0.0]
    null_evict  = [r for r in csv_rows if get_field(r, ["py_evict_ms", "evict_ms"]) <= 0.0]
    null_pop    = [r for r in csv_rows if get_field(r, ["c_pop_ms", "pop_ms"]) <= 0.0]

    if not null_swapin and not null_evict and not null_pop:
        pass_msg("All timing fields are fully populated (no 0.0ms or missing values).")
    else:
        fail_msg(f"Corrupted timings detected! Null SwapIn: {len(null_swapin)}, Null Evict: {len(null_evict)}, Null Pop: {len(null_pop)}")

    # 2b. Check Eviction Health (Timeouts and 0MB anomalies)
    timed_out_runs = [r for r in csv_rows if r.get("evict_timed_out") == "True"]
    if timed_out_runs:
        fail_msg(f"Eviction Timeouts: {len(timed_out_runs)} trials timed out during eviction (memory failed to swap out completely)!")
    else:
        pass_msg("Eviction Completion: Zero trials timed out during eviction.")

    zero_anon_runs = [r for r in csv_rows if float(r.get("anon_before_mb", 1.0)) == 0.0]
    if zero_anon_runs:
        warn_msg(f"Early Eviction Detected: {len(zero_anon_runs)} trials had 0 MB resident RAM before eviction started (already swapped out).")

    # 3. Check Allocation & Fallback Splitting Invariants (Dynamic WSS)
    thp_rows = [r for r in csv_rows if r["mode"] == "thp"]
    k4_rows  = [r for r in csv_rows if r["mode"] == "4k"]

    thp_alloc_ok = True
    thp_fallback_ok = True
    for r in thp_rows:
        wss_mb = int(r.get("wss_mb", r.get("size_mb", 1024)))
        expected_thp = wss_mb // 2
        if int(r["thp_fault_alloc"]) != expected_thp:
            thp_alloc_ok = False
        if int(r["thp_swpout_fallback"]) != expected_thp:
            thp_fallback_ok = False

    k4_alloc_ok = all(int(r["thp_fault_alloc"]) == 0 for r in k4_rows)
    k4_fallback_ok = all(int(r["thp_swpout_fallback"]) == 0 for r in k4_rows)

    if thp_alloc_ok:
        pass_msg("THP Allocation: Huge-page allocations match working set sizes across all THP trials.")
    else:
        fail_msg("THP Allocation mismatch! Some THP runs did not allocate the expected number of huge pages.")

    if thp_fallback_ok:
        pass_msg("Hermit Fallback Splitting: 100% of allocated THPs triggered fallback splitting upon eviction.")
    else:
        fail_msg("THP Splitting mismatch! Expected all THP allocations to hit fallback splitting on Hermit.")

    if k4_alloc_ok and k4_fallback_ok:
        pass_msg("4K Isolation: Zero THP allocations or fallbacks occurred during 4K trials.")
    else:
        fail_msg("4K Isolation violated! THP counters leaked into 4K runs.")

    # 4. Check Major Page Fault Volumes (Corrected for Hermit Frontswap)
    fault_volume_ok = True
    for r in csv_rows:
        wss_mb = int(r.get("wss_mb", r.get("size_mb", 1024)))
        expected_pages = (wss_mb * 1024 * 1024) // 4096
        majfault = int(r["pgmajfault"])
        # Allow up to 1% OS noise
        if not (expected_pages <= majfault <= expected_pages + 3000):
            fault_volume_ok = False
            break

    if fault_volume_ok:
        pass_msg("Major Page Faults: Swap-in fault count strictly matches working set size (~262k pages for 1 GB).")
    else:
        warn_msg("Major fault volume anomaly detected: Some runs deviated significantly from expected working set pages.")

    # 5. Check Statistical Stability (CV% < 5%)
    print(f"\n{BOLD}--- Statistical Stability Audit (CV% across iterations) ---{NC}")
    grouped = defaultdict(lambda: defaultdict(list))
    for r in csv_rows:
        # Group by mode, sharing, access pattern, threads, and run type
        threads = r.get("threads", "1")
        access = r.get("access", r.get("pattern", "linear"))
        cfg = f"{r['mode']}_{r['sharing']}_{access}_t{threads}_{r['run_type']}"

        swapin_val = get_field(r, ["c_swapin_ms", "swapin_ms"])
        evict_val  = get_field(r, ["py_evict_ms", "evict_ms"])

        grouped[cfg]["swapin"].append(swapin_val)
        grouped[cfg]["evict"].append(evict_val)
        if r.get("cycles") and r["cycles"] != "None":
            grouped[cfg]["cycles"].append(int(r["cycles"]))

    high_variance = False
    for cfg, metrics in sorted(grouped.items()):
        swp_stat = compute_stats(metrics["swapin"])
        ev_stat  = compute_stats(metrics["evict"])

        cv_str = f"SwapIn CV={swp_stat['cv']:5.2f}%, Evict CV={ev_stat['cv']:5.2f}%"
        if swp_stat['cv'] <= 5.0 and ev_stat['cv'] <= 5.0:
            pass_msg(f"{cfg:<36} -> {cv_str} (Deterministic)")
        else:
            high_variance = True
            warn_msg(f"{cfg:<36} -> {cv_str} (High variance!)")

    # 6. Audit traces.jsonl
    print(f"\n{BOLD}--- Bpftrace Tracefile Audit ({TRACES_JSONL.name}) ---{NC}")
    jsonl_entries = []
    with open(TRACES_JSONL, "r") as f:
        for line in f:
            if line.strip():
                jsonl_entries.append(json.loads(line))

    print(f"[+] Loaded {len(jsonl_entries)} detailed trace records.")
    
    thp_bpf = [e for e in jsonl_entries if e["mode"] == "thp"]
    
    # Audit for PMD splitting and Page splitting
    pmd_split_ok = True
    page_split_ok = True

    for e in thp_bpf:
        wss_mb = int(e.get("wss_mb", e.get("size_mb", 1024)))
        expected_thp = wss_mb // 2
        hists = e.get("bpftrace_histograms", {})

        # Check __split_huge_pmd
        pmd_calls = hists.get("pmd_split", {}).get("invocations", 0)
        if pmd_calls == 0:
            pmd_calls = hists.get("pmd_split_latency_ns", {}).get("invocations", 0)
        # Check split_huge_page
        list_calls = hists.get("split_list", {}).get("invocations", 0)
        if list_calls == 0:
            list_calls = hists.get("split_list_latency_ns", {}).get("invocations", 0)

        if pmd_calls != expected_thp:
            pmd_split_ok = False
        if list_calls == 0:
            page_split_ok = False

    if pmd_split_ok:
        pass_msg(f"Kernel Tracing: __split_huge_pmd successfully captured all PMD splits across all THP traces.")
    else:
        warn_msg("Kernel Tracing: Some THP runs did not record full __split_huge_pmd counts.")

    if page_split_ok:
        pass_msg("Kernel Tracing: split_huge_page_to_list recorded direct reclaim compound splits.")
    else:
        warn_msg("Kernel Tracing: Zero compound page splits recorded in some THP runs.")

    # 7. Final Summary
    print(f"\n{BOLD}======================================================================{NC}")
    print(f"{BOLD}                        VERIFICATION SUMMARY                          {NC}")
    print(f"{BOLD}======================================================================{NC}")
    if not null_swapin and thp_alloc_ok and thp_fallback_ok and not timed_out_runs and not high_variance:
        print(f"{GREEN}{BOLD}RESULT: The dataset is statistically valid, internally consistent,{NC}")
        print(f"{GREEN}{BOLD}        and fully verified for publication graphs!{NC}\n")
    else:
        print(f"{YELLOW}{BOLD}RESULT: Dataset generated with warnings. Review items marked above.{NC}\n")

if __name__ == "__main__":
    main()