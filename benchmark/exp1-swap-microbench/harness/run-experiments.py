#!/usr/bin/env python3
"""
run-experiments.py - main exp1 harness: cost of swapping 4 KB pages vs 2 MB THPs.

What it does, per trial (src/swap_bench_omp in the hermit cgroup, CPUs 0-7):
    1. populate a buffer (default 1 GB)
    2. settle (--settle-ms), then evict everything with memory.high = 0   -> py_evict_ms
    3. wait for swap-out writeback to drain
    4. fault everything back in with the worker threads                   -> c_swapin_ms
Every combination of mode (4k/thp), sharing (private/shared), access (linear/random)
and run type (bare/bpftrace) is repeated -n times. Use the filters to run fewer.
"bare" gives the timings, "bpftrace" the per-function latency histograms.

Run from benchmark/exp1-swap-microbench:
    sudo python3 harness/run-experiments.py -n 16 -t 1 -r read
    sudo python3 harness/run-experiments.py -t 4 -r read --mode thp --sharing private --run-type bare

Output, in results/experiments_<timestamp>/ (or --results-dir, which appends):
    macro_trials.csv   one row per trial (timings, perf counters, vmstat deltas)
    traces.jsonl       bpftrace histograms (bpftrace trials only)
    bench_output.log   raw benchmark and perf output, data-integrity check
    flags.txt          command line and machine state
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

# --- Configuration & Paths ---
HERMIT_CGROUP = common.HERMIT_CGROUP
# Output files, set in main() once the (timestamped) results directory is known
RESULTS_DIR = MACRO_CSV = TRACES_JSONL = BENCH_LOG = None
SETTLE_MS = 1500  # pause between "primed" and eviction; set from --settle-ms

SRC_DIR = Path("./src")
SYSCALLER_PY = common.SYSCALLER_PY

def _node0_cpus():
    """CPUs of NUMA node 0 = the benchmark CPUs (bash/setup-cgroup.sh gives them to the hermit cgroup)."""
    cpus = set()
    for part in Path("/sys/devices/system/node/node0/cpulist").read_text().strip().split(","):
        a, _, b = part.partition("-")
        cpus.update(range(int(a), int(b or a) + 1))
    return cpus


NODE0_CPUS = _node0_cpus()
HOUSEKEEPING_CPUS = set(range(os.cpu_count())) - NODE0_CPUS   # every CPU outside node 0

# Pin Python and all child tooling to the housekeeping CPUs (outside node 0)
try:
    os.sched_setaffinity(0, HOUSEKEEPING_CPUS)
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
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")
    with open(HERMIT_CGROUP / "memory.max", "w") as f:
        f.write("max\n")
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

def wait_for_eviction(target_pid: int, timeout=10) -> Tuple[float, int, int, bool]:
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
        if anon_bytes <= 8*65536: # < 64 KB
            time.sleep(0.5)
            break

        time.sleep(0.05)
        if time.perf_counter() - t0 > timeout:
            timed_out = True
            break

    py_evict_ms = (time.perf_counter() - t0) * 1000.0
    return py_evict_ms, anon_before, anon_bytes, timed_out

# --- Parsers (shared implementation lives in lib/common.py) ---
parse_perf_output = common.parse_perf_text
parse_bpftrace_output = common.parse_bpftrace_text


def read_swap_state() -> Dict[str, int]:
    """Writeback / swap-cache state of the system (kB for SwapCached, pages for nr_writeback)."""
    st = {"nr_writeback": 0, "swapcached_kb": 0}
    try:
        for line in Path("/proc/vmstat").read_text().splitlines():
            if line.startswith("nr_writeback "):
                st["nr_writeback"] = int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("SwapCached:"):
                st["swapcached_kb"] = int(line.split()[1])
    except (OSError, ValueError):
        pass
    return st


def wait_for_writeback_idle(timeout=15.0) -> Tuple[float, Dict[str, int]]:
    """After eviction, anon RSS is ~0 but swap-out writes may still be in flight.
    Wait until nr_writeback hits 0 so swap-in does not race with them."""
    t0 = time.perf_counter()
    st = read_swap_state()
    while st["nr_writeback"] > 0 and time.perf_counter() - t0 < timeout:
        time.sleep(0.01)
        st = read_swap_state()
    return (time.perf_counter() - t0) * 1000.0, st


# --- Core Trial Runner ---
def execute_trial(trial_id: int, iteration: int, mode: str, sharing: str, access: str, rw: str, run_type: str, 
                  size_mb: int, wss_mb: int, threads: int) -> dict:
    reset_environment()
    vmstat_init = snapshot_vmstat()

    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    cpu_mask = f"0-{min(threads - 1, max(NODE0_CPUS))}" if threads > 1 else "0"

    bench_cmd = (
        f"echo $$ > {HERMIT_CGROUP}/cgroup.procs && "
        f"exec taskset -c {cpu_mask} {SRC_DIR}/swap_bench_omp --mode {mode} --sharing {sharing} "
        f"--size-mb {size_mb} --wss-mb {wss_mb} --threads {threads} --pattern {access} --rw {rw}"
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
    pop_sink = None
    early_stdout = []  # lines consumed during the handshake phase (kept for the log)
    while True:
        line = bench_proc.stdout.readline()
        if not line: break
        early_stdout.append(line)

        m_pid = re.search(r"\[PID\s+(\d+)\]", line)
        if m_pid:
            bench_pid = int(m_pid.group(1))

        if "Populated" in line and "in" in line:
            m_pop = re.search(r"in ([\d.]+) ms", line)
            if m_pop:
                c_pop_ms = float(m_pop.group(1))
            m_ps = re.search(r"\(sink=(\d+)\)", line)
            if m_ps:
                pop_sink = int(m_ps.group(1))

        if "Memory primed" in line:
            break

    py_pop_ms = (time.perf_counter() - t_pop_start) * 1000.0

    # 2. Attach Bpftrace if instrumented run
    bpf_proc = None
    if run_type == "bpftrace":
        bpf_proc = subprocess.Popen(["bpftrace", str(SRC_DIR / "swap_ops.bt")], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        CURRENT_SUBPROCS.append(bpf_proc)
        time.sleep(1.5)  # let probes attach
    # Same settle time for every run type, so bare and bpftrace see the same state at eviction
    time.sleep(SETTLE_MS / 1000.0)

    # 3. Trigger Eviction (Python external timing)
    os.kill(bench_pid, signal.SIGUSR1)
    py_evict_ms, anon_before, anon_after, evict_timed_out = wait_for_eviction(bench_pid)
    hermit_evict_stats = get_hermit_stats()

    # 4. Reset memory.high back to max for swap-in
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    # 4b. Wait for swap-out writeback to drain (anon==0 does not mean writes are done)
    wb_wait_ms, swap_state = wait_for_writeback_idle()

    # 5. Attach Perf Stat during Swap-In
    perf_proc = subprocess.Popen(
        ["perf", "stat", "-e", "cycles,cycles:k,instructions,raw_syscalls:sys_enter", "-p", str(bench_pid)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    CURRENT_SUBPROCS.append(perf_proc)
    time.sleep(0.5)  # let perf finish attaching, otherwise it misses the start of swap-in

    # 6. Trigger Swap-In (Python external timing & C internal)
    t_swapin_start = time.perf_counter()
    os.kill(bench_pid, signal.SIGUSR1)
    bench_stdout, bench_stderr = bench_proc.communicate()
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

    # Data-integrity check (read mode): C prints one "Data mismatch" line per bad page
    mismatches = sum(1 for l in bench_stderr.splitlines() if "Data mismatch" in l)
    bench_rc = bench_proc.returncode

    # Sink check (read mode only): the checksum of values read back after swap-in
    # must equal the checksum of values written during population.
    swapin_sink = None
    for line in bench_stdout.splitlines():
        m_ss = re.search(r"Swap-in completed in [\d.]+ ms\. \(sink=(\d+)\)", line)
        if m_ss:
            swapin_sink = int(m_ss.group(1))
            break
    sink_ok = None
    if rw == "read":
        sink_ok = (pop_sink is not None and swapin_sink is not None and pop_sink == swapin_sink)
        if not sink_ok:
            mismatches += 1  # surfaces in CSV 'mismatches' column and the INTEGRITY message below
            sys.stdout.write(f"\n  [!] SINK MISMATCH: population={pop_sink} swap-in={swapin_sink}\n  ")

    # Persist the benchmark's raw output for later inspection
    with open(BENCH_LOG, "a") as lf:
        lf.write(f"=== trial {trial_id} iter {iteration} {mode}/{sharing}/{access} rw={rw} "
                 f"run_type={run_type} threads={threads} size_mb={size_mb} rc={bench_rc} "
                 f"pop_sink={pop_sink} swapin_sink={swapin_sink} sink_ok={sink_ok} "
                 f"wb_wait_ms={wb_wait_ms:.1f} nr_writeback={swap_state['nr_writeback']} "
                 f"swapcached_kb={swap_state['swapcached_kb']} ===\n")
        lf.write("--- stdout ---\n" + "".join(early_stdout) + bench_stdout)
        if bench_stderr:
            lf.write("--- stderr ---\n" + bench_stderr)
        lf.write("--- perf stat (stderr) ---\n" + (perf_stderr or "<empty>\n"))
        lf.write("\n")
    if mismatches or bench_rc != 0:
        first = next((l for l in bench_stderr.splitlines() if "Data mismatch" in l), "")
        sys.stdout.write(f"\n  [!] INTEGRITY: {mismatches} mismatched pages, rc={bench_rc}. {first}\n  ")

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
        "mismatches": mismatches,
        "bench_rc": bench_rc,
        "pop_sink": pop_sink,
        "swapin_sink": swapin_sink,
        "sink_ok": sink_ok,
        "py_total_ms": py_total_ms,
        "anon_before_mb": anon_before / 1048576.0,
        "anon_after_mb": anon_after / 1048576.0,
        "evict_timed_out": evict_timed_out,
        "cycles": perf_stats["cycles"],
        "instructions": perf_stats["instructions"],
        "ipc": perf_stats["ipc"],
        "cycles_kernel": perf_stats["cycles_kernel"],
        "syscalls": perf_stats["syscalls"],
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
    global SETTLE_MS, RESULTS_DIR, MACRO_CSV, TRACES_JSONL, BENCH_LOG
    parser = argparse.ArgumentParser(description="Hermit THP Swap Benchmark Suite (Dual Python/C Timing)")
    parser.add_argument("-n", "--iterations", type=int, default=5, help="Number of repetitions per configuration (default: 5)")
    parser.add_argument("--size-mb", type=int, default=1024, help="Total allocation buffer size in MB (default: 1024)")
    parser.add_argument("--wss-mb", type=int, default=None, help="Active working set size in MB (default: matches size-mb)")
    parser.add_argument("-t", "--threads", type=int, default=1, help="Number of OpenMP worker threads (default: 1)")
    parser.add_argument("-r", "--rw", choices=["read", "write"], default="write",
                        help="Whether the swap-in phase reads or writes each page (default: write)")
    parser.add_argument("--mode", default="4k,thp", help="Comma-separated subset of: 4k,thp (default: both)")
    parser.add_argument("--sharing", default="private,shared", help="Comma-separated subset of: private,shared (default: both)")
    parser.add_argument("--access", default="linear,random", help="Comma-separated subset of: linear,random (default: both)")
    parser.add_argument("--settle-ms", type=int, default=1500,
                        help="Pause between 'Memory primed' and eviction, for all run types (default: 1500)")
    parser.add_argument("--run-type", default="bare,bpftrace", help="Comma-separated subset of: bare,bpftrace (default: both)")
    parser.add_argument("--results-dir", type=Path, default=None,
                        help="Directory to write (and append) to (default: new results/experiments_<timestamp>/)")
    args = parser.parse_args()

    def pick(name, raw, allowed):
        vals = [v.strip() for v in raw.split(",") if v.strip()]
        bad = [v for v in vals if v not in allowed]
        if bad or not vals:
            parser.error(f"--{name}: invalid {bad or raw!r}; choose from {','.join(allowed)}")
        return vals

    modes = pick("mode", args.mode, ["4k", "thp"])
    sharings = pick("sharing", args.sharing, ["private", "shared"])
    accesses = pick("access", args.access, ["linear", "random"])
    run_types = pick("run-type", args.run_type, ["bare", "bpftrace"])

    SETTLE_MS = args.settle_ms
    wss_mb = args.wss_mb if args.wss_mb is not None else args.size_mb

    if os.geteuid() != 0:
        sys.exit("Error: Must be run as root.")

    thp_enabled = Path("/sys/kernel/mm/transparent_hugepage/enabled")
    if thp_enabled.exists() and "[never]" in thp_enabled.read_text():
        with open(thp_enabled, "w") as f:
            f.write("madvise\n")

    RESULTS_DIR = common.new_results_dir(path=args.results_dir)
    MACRO_CSV = RESULTS_DIR / "macro_trials.csv"
    TRACES_JSONL = RESULTS_DIR / "traces.jsonl"
    BENCH_LOG = RESULTS_DIR / "bench_output.log"

    # Print and save the machine state (kernel, rswap, THP swap-in, ...)
    state = subprocess.run([str(common.PRINT_STATE)], stdout=subprocess.PIPE, text=True).stdout
    print(state)
    with open(RESULTS_DIR / "flags.txt", "a") as f:
        f.write(f"command: {' '.join(sys.argv)}\n{state}\n")

    subprocess.run("make -C src swap_bench_omp", shell=True, check=True)

    csv_fields = [
        "trial_id", "iteration", "mode", "sharing", "access", "rw", "run_type",
        "threads", "size_mb", "wss_mb",
        "py_pop_ms", "c_pop_ms",
        "py_evict_ms", "anon_before_mb", "anon_after_mb", "evict_timed_out",
        "py_swapin_ms", "c_swapin_ms", "mismatches", "bench_rc",
        "py_total_ms",
        "cycles", "cycles_kernel", "instructions", "ipc", "syscalls",
        "thp_fault_alloc", "thp_split_page", "thp_swpout_fallback",
        "pgmajfault", "pswpin", "pswpout"
    ]

    if MACRO_CSV.exists():
        with open(MACRO_CSV, newline="") as f:
            old_header = next(csv.reader(f), [])
        if old_header != csv_fields:
            sys.exit(f"Error: {MACRO_CSV} has an old column layout (missing cycles_kernel/syscalls?). "
                     "Move or rename it before running.")
    else:
        with open(MACRO_CSV, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=csv_fields).writeheader()

    configurations = [(m, sh, ac) for ac in accesses for m in modes for sh in sharings]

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
                        "pop_sink": t_res["pop_sink"],
                        "swapin_sink": t_res["swapin_sink"],
                        "sink_ok": t_res["sink_ok"],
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
                      f"SwapIn: Py={t_res['py_swapin_ms']:6.1f}ms / C={t_res['c_swapin_ms']:6.1f}ms"
                      + (f" | MISMATCHES={t_res['mismatches']}" if t_res['mismatches'] else ""))
                trial_counter += 1

    print("\n" + "=" * 90)
    print("                  ALL EXPERIMENTS FINISHED CLEANLY")
    print(f"[+] Consolidated CSV:   {MACRO_CSV}")
    print(f"[+] Consolidated JSONL: {TRACES_JSONL}\n")

if __name__ == "__main__":
    main()