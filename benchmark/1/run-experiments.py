#!/usr/bin/env python3
"""
run_experiments.py - Automated Hermit THP Swap Benchmark Suite
Features independent external Python timing (perf_counter) alongside C benchmark timing.
"""

import os
import sys
import re
import time
import json
import csv
import signal
import subprocess
import argparse
from pathlib import Path
from typing import Dict, Any, Tuple

# --- Configuration & Paths ---
HERMIT_CGROUP = Path("/sys/fs/cgroup/hermit")
RESULTS_DIR = Path("./results")
MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
TRACES_JSONL = RESULTS_DIR / "traces.jsonl"

HERMIT_DIR = Path(os.environ.get("HERMIT", "/home/wrobert/THP-project/hermit"))
SYSCALLER_PY = HERMIT_DIR / "linux-5.14-rc5/tools/hermit/syscaller.py"

# Pin Python and all child tooling to housekeeping cores (8-55)
try:
    os.sched_setaffinity(0, set(range(8, 56)))
except Exception as e:
    print(f"Warning: Failed to set affinity to housekeeping cores: {e}")

CURRENT_SUBPROCS = []

def cleanup_subprocesses():
    for p in CURRENT_SUBPROCS:
        if p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=1)
            except Exception:
                try: p.kill()
                except Exception: pass

def sigint_handler(sig, frame):
    print("\n[!] Interrupted by user. Cleaning up...")
    cleanup_subprocesses()
    sys.exit(1)

signal.signal(signal.SIGINT, sigint_handler)
signal.signal(signal.SIGTERM, sigint_handler)

# --- Subsystem Helpers ---
def reset_environment():
    """Safe reset without the lru_add_drain_all deadlock."""
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("3\n")
    if SYSCALLER_PY.exists():
        subprocess.run(["python3", str(SYSCALLER_PY), "reset"], 
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    time.sleep(0.5)

def get_hermit_stats() -> Dict[str, Any]:
    if not SYSCALLER_PY.exists():
        return {}
    res = subprocess.run(["python3", str(SYSCALLER_PY), "stats"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return {"raw_stats": res.stdout.strip()}

def snapshot_vmstat() -> Dict[str, int]:
    targets = {
        "thp_fault_alloc", "thp_fault_fallback", "thp_split_page",
        "thp_swpout", "thp_swpout_fallback", "pgmajfault", "pswpin", "pswpout"
    }
    stats = {}
    with open("/proc/vmstat", "r") as f:
        for line in f:
            parts = line.split()
            if len(parts) == 2 and parts[0] in targets:
                stats[parts[0]] = int(parts[1])
    return stats

def compute_vmstat_diff(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    diff = {}
    for k, v in after.items():
        diff[k] = v - before.get(k, 0)
    return diff

def get_cgroup_anon_bytes() -> int:
    stat_file = HERMIT_CGROUP / "memory.stat"
    if stat_file.exists():
        for line in stat_file.read_text().splitlines():
            if line.startswith("anon "):
                return int(line.split()[1])
    return 0

def wait_for_eviction(target_pid: int, timeout=45) -> Tuple[float, int, int, bool]:
    """Sets memory.high = 0 and measures eviction duration via Python timer."""
    anon_before = get_cgroup_anon_bytes()
    t0 = time.perf_counter()
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("0\n")

    timed_out = False
    while True:
        try:
            os.kill(target_pid, 0)
        except OSError:
            raise RuntimeError(f"Benchmark PID {target_pid} died during eviction!")

        anon_bytes = get_cgroup_anon_bytes()
        if anon_bytes <= 65536: # < 64 KB
            break

        time.sleep(0.05)
        if time.perf_counter() - t0 > timeout:
            timed_out = True
            break

    py_evict_ms = (time.perf_counter() - t0) * 1000.0
    return py_evict_ms, anon_before, anon_bytes, timed_out

# --- Parsers ---
def parse_perf_output(text: str) -> Dict[str, Any]:
    res = {"cycles": None, "instructions": None, "L1-icache-load-misses": None, "ipc": None}
    for line in text.splitlines():
        if "cycles" in line and res["cycles"] is None:
            m = re.search(r"([\d,]+)\s+cycles", line)
            if m: res["cycles"] = int(m.group(1).replace(",", ""))
        if "instructions" in line and res["instructions"] is None:
            m = re.search(r"([\d,]+)\s+instructions", line)
            if m: res["instructions"] = int(m.group(1).replace(",", ""))
        if "L1-icache-load-misses" in line and res["L1-icache-load-misses"] is None:
            m = re.search(r"([\d,]+)\s+L1-icache-load-misses", line)
            if m: res["L1-icache-load-misses"] = int(m.group(1).replace(",", ""))

    if res["cycles"] and res["instructions"] and res["cycles"] > 0:
        res["ipc"] = round(res["instructions"] / res["cycles"], 2)
    return res

def parse_bpftrace_output(text: str) -> Dict[str, Any]:
    multipliers = {'K': 1024.0, 'k': 1024.0, 'M': 1048576.0, 'm': 1048576.0, 'G': 1073741824.0}
    def parse_bound(s: str) -> float:
        s = s.strip()
        if not s: return 0.0
        if s[-1] in multipliers:
            return float(s[:-1]) * multipliers[s[-1]]
        return float(s)

    counters = {}
    raw_histograms = {}
    current_map = None

    for line in text.splitlines():
        line = line.strip()
        if not line: continue

        sm = re.match(r"^@([a-zA-Z0-9_]+):\s*(\d+)$", line)
        if sm:
            counters[sm.group(1)] = int(sm.group(2))
            current_map = None
            continue

        hm = re.match(r"^@([a-zA-Z0-9_]+):", line)
        if hm:
            current_map = hm.group(1)
            if current_map not in raw_histograms:
                raw_histograms[current_map] = []
            continue

        if current_map:
            bm = re.match(r"^\[\s*([0-9A-Za-z.]+)\s*,\s*([0-9A-Za-z.]+)\s*[\)\]]\s+(\d+)", line)
            if bm:
                raw_histograms[current_map].append((bm.group(1), bm.group(2), int(bm.group(3))))

    histograms = {}
    for map_name, buckets in raw_histograms.items():
        total_calls = 0
        min_ns = 0.0
        max_ns = 0.0
        mode_bucket = "N/A"
        max_count = -1
        bucket_list = []

        for low_str, high_str, count in buckets:
            low = parse_bound(low_str)
            high = parse_bound(high_str)
            total_calls += count
            min_ns += low * count
            max_ns += high * count
            bucket_list.append({"range": f"[{low_str}, {high_str})", "count": count})
            if count > max_count and count > 0:
                max_count = count
                mode_bucket = f"[{low_str}, {high_str})"

        histograms[map_name] = {
            "invocations": total_calls,
            "min_time_ns": min_ns,
            "max_time_ns": max_ns,
            "est_mean_ns": (min_ns + max_ns) / 2.0 if total_calls > 0 else 0.0,
            "mode_bucket": mode_bucket,
            "buckets": bucket_list
        }

    return {"counters": counters, "histograms": histograms}

# --- Core Trial Runner ---
def execute_trial(trial_id: int, iteration: int, mode: str, sharing: str, access: str, rw: str, run_type: str, 
                  size_mb: int, wss_mb: int, threads: int) -> dict:
    reset_environment()
    vmstat_init = snapshot_vmstat()

    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    cpu_mask = f"0-{min(threads - 1, 7)}" if threads > 1 else "0"

    bench_cmd = (
        f"echo $$ > {HERMIT_CGROUP}/cgroup.procs && "
        f"exec taskset -c {cpu_mask} ./swap_bench --mode {mode} --sharing {sharing} "
        f"--size-mb {size_mb} --wss-mb {wss_mb} --threads {threads} --pattern {access}, --rw {rw}"
    )

    t_total_start = time.perf_counter()
    t_pop_start = time.perf_counter()

    bench_proc = subprocess.Popen(
        ["bash", "-c", bench_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1
    )
    CURRENT_SUBPROCS.append(bench_proc)

    # 1. Measure Population (Python wall-clock & C internal)
    bench_pid = bench_proc.pid
    c_pop_ms = 0.0
    while True:
        line = bench_proc.stdout.readline()
        if not line: break

        m_pid = re.search(r"\[PID\s+(\d+)\]", line)
        if m_pid:
            bench_pid = int(m_pid.group(1))

        if "Populated" in line and "in" in line:
            m_pop = re.search(r"in ([\d.]+) ms", line)
            if m_pop:
                c_pop_ms = float(m_pop.group(1))

        if "Memory primed" in line:
            break

    py_pop_ms = (time.perf_counter() - t_pop_start) * 1000.0

    # 2. Attach Bpftrace if instrumented run
    bpf_proc = None
    if run_type == "bpftrace":
        bpf_proc = subprocess.Popen(["bpftrace", "swap_ops.bt"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        CURRENT_SUBPROCS.append(bpf_proc)
        time.sleep(1.5)

    # 3. Trigger Eviction (Python external timing)
    os.kill(bench_pid, signal.SIGUSR1)
    py_evict_ms, anon_before, anon_after, evict_timed_out = wait_for_eviction(bench_pid)
    hermit_evict_stats = get_hermit_stats()

    # 4. Reset memory.high back to max for swap-in
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    # 5. Attach Perf Stat during Swap-In
    perf_proc = subprocess.Popen(
        ["perf", "stat", "-e", "cycles,instructions,L1-icache-load-misses", "-p", str(bench_pid)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    CURRENT_SUBPROCS.append(perf_proc)

    # 6. Trigger Swap-In (Python external timing & C internal)
    t_swapin_start = time.perf_counter()
    os.kill(bench_pid, signal.SIGUSR1)
    bench_stdout, _ = bench_proc.communicate()
    py_swapin_ms = (time.perf_counter() - t_swapin_start) * 1000.0
    CURRENT_SUBPROCS.remove(bench_proc)

    py_total_ms = (time.perf_counter() - t_total_start) * 1000.0

    # Safely terminate perf stat
    if perf_proc.poll() is None:
        try: perf_proc.send_signal(signal.SIGINT)
        except OSError: pass
    _, perf_stderr = perf_proc.communicate()
    CURRENT_SUBPROCS.remove(perf_proc)
    perf_stats = parse_perf_output(perf_stderr)

    # Parse C benchmark swap-in time
    c_swapin_ms = 0.0
    for line in bench_stdout.splitlines():
        m_sw = re.search(r"Swap-in completed in ([\d.]+) ms", line)
        if m_sw:
            c_swapin_ms = float(m_sw.group(1))
            break

    hermit_swapin_stats = get_hermit_stats()

    # Terminate bpftrace if active
    bpf_data = {"counters": {}, "histograms": {}}
    if bpf_proc:
        if bpf_proc.poll() is None:
            try: bpf_proc.send_signal(signal.SIGINT)
            except OSError: pass
        bpf_stdout, _ = bpf_proc.communicate()
        CURRENT_SUBPROCS.remove(bpf_proc)
        bpf_data = parse_bpftrace_output(bpf_stdout)

    vmstat_final = snapshot_vmstat()
    vmstat_delta = compute_vmstat_diff(vmstat_init, vmstat_final)

    return {
        "trial_id": trial_id,
        "iteration": iteration,
        "mode": mode,
        "sharing": sharing,
        "access": access,
        "rw": rw,
        "run_type": run_type,
        "threads": threads,
        "size_mb": size_mb,
        "wss_mb": wss_mb,
        "py_pop_ms": py_pop_ms,
        "c_pop_ms": c_pop_ms,
        "py_evict_ms": py_evict_ms,
        "py_swapin_ms": py_swapin_ms,
        "c_swapin_ms": c_swapin_ms,
        "py_total_ms": py_total_ms,
        "anon_before_mb": anon_before / 1048576.0,
        "anon_after_mb": anon_after / 1048576.0,
        "evict_timed_out": evict_timed_out,
        "cycles": perf_stats["cycles"],
        "instructions": perf_stats["instructions"],
        "ipc": perf_stats["ipc"],
        "icache_misses": perf_stats["L1-icache-load-misses"],
        "thp_fault_alloc": vmstat_delta.get("thp_fault_alloc", 0),
        "thp_split_page": vmstat_delta.get("thp_split_page", 0),
        "thp_swpout_fallback": vmstat_delta.get("thp_swpout_fallback", 0),
        "pgmajfault": vmstat_delta.get("pgmajfault", 0),
        "pswpin": vmstat_delta.get("pswpin", 0),
        "pswpout": vmstat_delta.get("pswpout", 0),
        "bpf_data": bpf_data,
        "hermit_evict_stats": hermit_evict_stats,
        "hermit_swapin_stats": hermit_swapin_stats
    }

# --- Main Suite ---
def main():
    parser = argparse.ArgumentParser(description="Hermit THP Swap Benchmark Suite (Dual Python/C Timing)")
    parser.add_argument("-n", "--iterations", type=int, default=5, help="Number of repetitions per configuration (default: 5)")
    parser.add_argument("--size-mb", type=int, default=1024, help="Total allocation buffer size in MB (default: 1024)")
    parser.add_argument("--wss-mb", type=int, default=None, help="Active working set size in MB (default: matches size-mb)")
    parser.add_argument("-t", "--threads", type=int, default=1, help="Number of OpenMP worker threads (default: 1)")
    parser.add_argument("-r", "--rw", type=str, default=None, help="Read or write mode (default: write)")
    args = parser.parse_args()

    wss_mb = args.wss_mb if args.wss_mb is not None else args.size_mb

    if os.geteuid() != 0:
        sys.exit("Error: Must be run as root.")

    thp_enabled = Path("/sys/kernel/mm/transparent_hugepage/enabled")
    if thp_enabled.exists() and "[never]" in thp_enabled.read_text():
        with open(thp_enabled, "w") as f:
            f.write("madvise\n")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run("make swap_bench_omp", shell=True, check=True)

    csv_fields = [
        "trial_id", "iteration", "mode", "sharing", "access", "rw", "run_type",
        "threads", "size_mb", "wss_mb",
        "py_pop_ms", "c_pop_ms",
        "py_evict_ms", "anon_before_mb", "anon_after_mb", "evict_timed_out",
        "py_swapin_ms", "c_swapin_ms",
        "py_total_ms",
        "cycles", "instructions", "ipc", "icache_misses",
        "thp_fault_alloc", "thp_split_page", "thp_swpout_fallback",
        "pgmajfault", "pswpin", "pswpout"
    ]

    if not MACRO_CSV.exists():
        with open(MACRO_CSV, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=csv_fields).writeheader()

    configurations = [
        ("4k", "private", "linear"),
        ("4k", "shared", "linear"),
        ("thp", "private", "linear"),
        ("thp", "shared", "linear"),
        ("4k", "private", "random"),
        ("4k", "shared", "random"),
        ("thp", "private", "random"),
        ("thp", "shared", "random")
    ]
    run_types = ["bare", "bpftrace"]

    total_trials = len(configurations) * len(run_types) * args.iterations
    print("=" * 90)
    print(f"   STARTING BENCHMARK SUITE ({total_trials} TOTAL TRIALS WITH EXTERNAL PYTHON TIMING)")
    print(f"   Threads: {args.threads} | Alloc Size: {args.size_mb} MB | WSS: {wss_mb} MB")
    print("=" * 90)

    trial_counter = 1
    for iteration in range(1, args.iterations + 1):
        print(f"\n>>> ITERATION {iteration}/{args.iterations} <<<")
        for mode, sharing, access in configurations:
            for run_type in run_types:
                cfg_name = f"{mode}_{sharing}_{access}_{run_type}"
                sys.stdout.write(f"  [{trial_counter:2d}/{total_trials}] {cfg_name:<24} | ")
                sys.stdout.flush()

                t_res = execute_trial(trial_counter, iteration, mode, sharing, access, args.rw, run_type, 
                                      args.size_mb, wss_mb, args.threads)

                csv_row = {k: t_res[k] for k in csv_fields}
                with open(MACRO_CSV, "a", newline="") as f:
                    csv.DictWriter(f, fieldnames=csv_fields).writerow(csv_row)

                if run_type == "bpftrace":
                    json_entry = {
                        "trial_id": trial_counter,
                        "iteration": iteration,
                        "mode": mode,
                        "sharing": sharing,
                        "access": access,
                        "rw": args.rw,
                        "threads": args.threads,
                        "size_mb": args.size_mb,
                        "wss_mb": wss_mb,
                        "bpftrace_counters": t_res["bpf_data"]["counters"],
                        "bpftrace_histograms": t_res["bpf_data"]["histograms"],
                        "hermit_post_evict": t_res["hermit_evict_stats"],
                        "hermit_post_swapin": t_res["hermit_swapin_stats"]
                    }
                    with open(TRACES_JSONL, "a") as f:
                        f.write(json.dumps(json_entry) + "\n")

                # Live progress line showing BOTH Python external & C internal timings + anon RAM
                timeout_flag = " [TIMEOUT!]" if t_res["evict_timed_out"] else ""
                print(f"Evict: {t_res['py_evict_ms']:6.1f}ms{timeout_flag} (anon: {t_res['anon_before_mb']:.0f}->{t_res['anon_after_mb']:.1f}MB) | "
                      f"SwapIn: Py={t_res['py_swapin_ms']:6.1f}ms / C={t_res['c_swapin_ms']:6.1f}ms")
                trial_counter += 1

    print("\n" + "=" * 90)
    print("                  ALL EXPERIMENTS FINISHED CLEANLY")
    print(f"[+] Consolidated CSV:   {MACRO_CSV}")
    print(f"[+] Consolidated JSONL: {TRACES_JSONL}\n")

if __name__ == "__main__":
    main()