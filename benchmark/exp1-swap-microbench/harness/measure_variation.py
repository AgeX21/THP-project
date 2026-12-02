#!/usr/bin/env python3
"""
measure_variation.py - how many repetitions does a configuration need?

Repeats the same evict + swap-in trial -n times for 4k and for thp (private, 1 thread,
1 GB, older single-thread src/swap_bench), then prints mean, standard deviation, CV%
and a 95% confidence interval per phase, and recommends a number of trials.

Run from benchmark/exp1-swap-microbench:
    sudo python3 harness/measure_variation.py -n 10

Output: results/variance_<timestamp>/variance_calibration.csv
"""

import os
import sys
import re
import time
import math
import signal
import subprocess
import argparse
from pathlib import Path

HERMIT_CGROUP = Path("/sys/fs/cgroup/hermit")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

def run_cmd(cmd: str, check=True):
    return subprocess.run(cmd, shell=True, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

def reset_environment():
    """Drops caches and compacts memory safely without swapoff."""
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("3\n")
    with open("/proc/sys/vm/compact_memory", "w") as f:
        f.write("1\n")
    time.sleep(0.5)

def wait_for_eviction(target_pid: int, timeout=30) -> float:
    """Sets memory.high = 0 and waits until anon memory reaches 0."""
    t0 = time.monotonic()
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("0\n")

    while True:
        try:
            os.kill(target_pid, 0)
        except OSError:
            raise RuntimeError(f"Process {target_pid} died during eviction!")

        anon_bytes = 0
        stat_file = HERMIT_CGROUP / "memory.stat"
        if stat_file.exists():
            for line in stat_file.read_text().splitlines():
                if line.startswith("anon "):
                    anon_bytes = int(line.split()[1])
                    break

        if anon_bytes <= 65536: # < 64 KB
            break

        time.sleep(0.05)
        if time.monotonic() - t0 > timeout:
            break

    return (time.monotonic() - t0) * 1000.0

def run_single_trial(mode: str, size_mb: int) -> dict:
    reset_environment()

    # Reset memory.high to max
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    # Launch swap_bench inside hermit on Core 0 (without shell=True to preserve PID)
    cmd = (
        f"echo $$ > {HERMIT_CGROUP}/cgroup.procs && "
        f"exec taskset -c 0 ./src/swap_bench --mode {mode} --sharing private --size-mb {size_mb}"
    )
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1
    )

    # 1. Read stdout line-by-line to extract true PID and population time
    bench_pid = proc.pid
    pop_time_ms = 0.0

    while True:
        line = proc.stdout.readline()
        if not line:
            break

        # Extract true PID from benchmark's own announcement
        m_pid = re.search(r"\[PID\s+(\d+)\]", line)
        if m_pid:
            bench_pid = int(m_pid.group(1))

        if "Populated" in line and "in" in line:
            try:
                pop_time_ms = float(line.split("in")[1].split("ms")[0].strip())
            except Exception:
                pass

        if "Memory primed" in line:
            break

    # 2. Phase 1 -> Eviction
    os.kill(bench_pid, signal.SIGUSR1)
    evict_time_ms = wait_for_eviction(bench_pid)

    # 3. Reset memory.high for swap-in
    with open(HERMIT_CGROUP / "memory.high", "w") as f:
        f.write("max\n")

    # 4. Phase 2 -> Swap-in
    os.kill(bench_pid, signal.SIGUSR1)
    stdout, stderr = proc.communicate()

    swapin_time_ms = 0.0
    for line in stdout.splitlines():
        m = re.search(r"Swap-in completed in ([\d.]+) ms", line)
        if m:
            swapin_time_ms = float(m.group(1))
            break

    return {
        "pop_ms": pop_time_ms,
        "evict_ms": evict_time_ms,
        "swapin_ms": swapin_time_ms,
        "total_ms": pop_time_ms + evict_time_ms + swapin_time_ms
    }

def compute_stats(data: list) -> dict:
    n = len(data)
    if n == 0:
        return {}
    mean = sum(data) / n
    variance = sum((x - mean) ** 2 for x in data) / (n - 1) if n > 1 else 0.0
    stddev = math.sqrt(variance)
    cv = (stddev / mean) * 100.0 if mean > 0 else 0.0
    ci95 = (1.96 * stddev / math.sqrt(n)) if n > 1 else 0.0

    return {
        "mean": mean,
        "stddev": stddev,
        "cv_pct": cv,
        "ci95": ci95,
        "min": min(data),
        "max": max(data)
    }

def main():
    parser = argparse.ArgumentParser(description="Measure variance and determine optimal N for THP swap trials.")
    parser.add_argument("-n", "--iterations", type=int, default=10, help="Number of repetitions per mode (default: 10)")
    parser.add_argument("--size-mb", type=int, default=1024, help="Allocation buffer size in MB (default: 1024)")
    args = parser.parse_args()

    if os.geteuid() != 0:
        sys.exit("Error: Must be run as root.")

    # Check THP state: ensure it is 'madvise', not '[never]'
    thp_enabled = Path("/sys/kernel/mm/transparent_hugepage/enabled")
    if thp_enabled.exists() and "[never]" in thp_enabled.read_text():
        print("Notice: Setting THP enabled from [never] to 'madvise'...")
        with open(thp_enabled, "w") as f:
            f.write("madvise\n")

    RESULTS_DIR = common.new_results_dir("variance")
    csv_file = RESULTS_DIR / "variance_calibration.csv"

    # Build benchmark binary
    run_cmd("make -C src swap_bench")

    print("=" * 80)
    print(f"       STATISTICAL CALIBRATION: {args.iterations} RUNS (4KB vs 2MB THP)")
    print("=" * 80)

    results = {"4k": [], "thp": []}
    csv_rows = []

    for mode in ["4k", "thp"]:
        print(f"\n[+] Executing {args.iterations} trials for mode: {mode.upper()}...")
        for i in range(1, args.iterations + 1):
            sys.stdout.write(f"    Trial {i:2d}/{args.iterations}: ")
            sys.stdout.flush()

            trial_data = run_single_trial(mode, args.size_mb)
            results[mode].append(trial_data)

            print(f"Pop: {trial_data['pop_ms']:6.1f} ms | Evict: {trial_data['evict_ms']:6.1f} ms | SwapIn: {trial_data['swapin_ms']:6.1f} ms | Total: {trial_data['total_ms']:6.1f} ms")

            csv_rows.append({
                "trial": i,
                "mode": mode,
                "pop_ms": trial_data["pop_ms"],
                "evict_ms": trial_data["evict_ms"],
                "swapin_ms": trial_data["swapin_ms"],
                "total_ms": trial_data["total_ms"]
            })

    # Save to single CSV
    with open(csv_file, "w") as f:
        f.write("trial,mode,pop_ms,evict_ms,swapin_ms,total_ms\n")
        for r in csv_rows:
            f.write(f"{r['trial']},{r['mode']},{r['pop_ms']:.2f},{r['evict_ms']:.2f},{r['swapin_ms']:.2f},{r['total_ms']:.2f}\n")

    # =========================================================================
    # Print Summary Table
    # =========================================================================
    print("\n" + "=" * 90)
    print("                      STATISTICAL SUMMARY & VARIANCE AUDIT")
    print("=" * 90)
    print(f"{'Mode':<6} | {'Phase':<10} | {'Mean (μ)':<12} | {'StdDev (σ)':<10} | {'CV (%)':<8} | {'95% CI Margin':<14} | {'[Min, Max]'}")
    print("-" * 90)

    recommendations = []
    for mode in ["4k", "thp"]:
        for phase in ["evict_ms", "swapin_ms", "total_ms"]:
            vals = [t[phase] for t in results[mode]]
            s = compute_stats(vals)
            label = phase.replace("_ms", "").capitalize()
            print(f"{mode.upper():<6} | {label:<10} | {s['mean']:8.2f} ms | {s['stddev']:7.2f} ms | {s['cv_pct']:5.2f}% | ±{s['ci95']:6.2f} ms ({s['ci95']/s['mean']*100:4.1f}%) | [{s['min']:.1f}, {s['max']:.1f}]")
            if phase == "total_ms":
                recommendations.append((mode, s["cv_pct"]))

    print("=" * 90)
    print(f"\n[+] Consolidated dataset saved to: {csv_file}")

    # =========================================================================
    # Recommendation for N
    # =========================================================================
    print("\n" + "=" * 90)
    print("                      RECOMMENDATION FOR N (TRIALS)")
    print("=" * 90)
    for mode, cv in recommendations:
        if cv <= 3.0:
            rec = "N = 5 is sufficient (CV ≤ 3%, setup is highly deterministic)."
        elif cv <= 6.0:
            rec = "N = 10 is recommended for publication (moderate variance)."
        else:
            rec = "N = 15-20 recommended (high variance, investigate background noise)."
        print(f"  • {mode.upper()} Mode: Total Runtime CV = {cv:.2f}% -> {rec}")
    print("=" * 90 + "\n")

if __name__ == "__main__":
    main()