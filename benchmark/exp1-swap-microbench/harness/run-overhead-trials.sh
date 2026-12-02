#!/usr/bin/env bash
# run-overhead-trials.sh - how much does attaching bpftrace change what we measure?
#
# Runs each of {4k,thp} x {private,shared} once bare (perf stat during swap-in) and
# once under bpftrace, 1 thread, 1 GB, with the older single-thread src/swap_bench.
# Prints vmstat deltas after allocation, eviction and swap-in.
#
# Run from benchmark/exp1-swap-microbench:  sudo harness/run-overhead-trials.sh
#
# Output: results/hermit_overhead_<timestamp>/ (perf, bpftrace and Hermit stats text
# files, flags.txt). Read it with analysis/exp1-extra.ipynb.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"
source "${REPO_ROOT}/bash/own.sh"
trap 'give_back "${SCRIPT_DIR}/.."' EXIT

# 1. Pin harness, bpftrace, perf, and background tasks to housekeeping cores (8-55)
taskset -cp 8-55 $$ >/dev/null

HERMIT_CGROUP="/sys/fs/cgroup/hermit"
RESULTS_DIR="./results/hermit_overhead_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$RESULTS_DIR"
"${REPO_ROOT}/bash/print-state.sh" | tee "$RESULTS_DIR/flags.txt"

# Define path to Hermit tools (override with HERMIT=/path/to/hermit)
HERMIT_DIR="${HERMIT:-${REPO_ROOT}/hermit}"
SYSCALLER_PY="${HERMIT_DIR}/linux-5.14-rc5/tools/hermit/syscaller.py"

# --- Hermit Syscaller Helpers ---
reset_hermit_driver_stats() {
    if [[ -f "$SYSCALLER_PY" ]]; then
        python3 "$SYSCALLER_PY" reset >/dev/null 2>&1 || true
    fi
}

get_hermit_driver_stats() {
    local outfile=$1
    if [[ -f "$SYSCALLER_PY" ]]; then
        python3 "$SYSCALLER_PY" stats > "$outfile" 2>&1 || true
    fi
}

# --- vmstat Snapshot & Diff Helper ---
snapshot_vmstat() {
    local target_file=$1
    awk '
        /thp_fault_alloc/    {print $1, $2}
        /thp_fault_fallback/ {print $1, $2}
        /thp_split_page/     {print $1, $2}
        /thp_swpout/         {print $1, $2}
        /thp_swpout_fallback/{print $1, $2}
        /pgmajfault/         {print $1, $2}
        /pswpin/             {print $1, $2}
        /pswpout/            {print $1, $2}
    ' /proc/vmstat > "$target_file"
}

diff_vmstat() {
    local before=$1
    local after=$2
    local label=$3
    
    awk -v phase="$label" '
        NR==FNR { b[$1] = $2; next }
        {
            diff = $2 - b[$1];
            if (diff != 0) {
                printf "      %-22s : +%'"'"'d\n", $1, diff
            }
        }
    ' "$before" "$after"
}

reset_hermit_environment() {
    echo "  [Reset] Dropping caches and compacting memory..."
    echo 3 > /proc/sys/vm/drop_caches
    echo 1 > /proc/sys/vm/compact_memory
    reset_hermit_driver_stats
    sleep 1
}

wait_for_hermit_swapout() {
    local target_pid=$1
    echo "  [Eviction] Setting memory.high = 0..."
    echo 0 > "${HERMIT_CGROUP}/memory.high"
    
    local timeout=30
    local elapsed=0

    while true; do
        if ! kill -0 "$target_pid" 2>/dev/null; then
            echo "Error: Benchmark process died during swapout!" >&2
            exit 1
        fi

        local anon_bytes=0
        if [[ -f "${HERMIT_CGROUP}/memory.stat" ]]; then
            anon_bytes=$(awk '/^anon / {print $2}' "${HERMIT_CGROUP}/memory.stat")
        fi

        if [[ $anon_bytes -le 65536 ]]; then
            break
        fi

        sleep 0.1
        elapsed=$((elapsed + 1))
        if [[ $elapsed -ge $((timeout * 10)) ]]; then
            echo "Warning: Timeout reached ($timeout s). Remaining anon: $anon_bytes bytes."
            break
        fi
    done

    sleep 0.5
    echo "  [Eviction] Completed. Anonymous memory in RAM: ${anon_bytes} bytes."
}

run_trial() {
    local mode=$1        # 4k or thp
    local sharing=$2     # private or shared
    local run_type=$3    # bare or bpftrace

    local run_name="${mode}_${sharing}_${run_type}"
    echo "=========================================================="
    echo "Running Hermit Trial: $run_name"
    echo "=========================================================="

    reset_hermit_environment

    # Checkpoint 0: Baseline
    snapshot_vmstat "/tmp/vmstat_cp0.txt"

    # Reset memory.high to allow allocation
    echo max > "${HERMIT_CGROUP}/memory.high"

    # Launch benchmark pinned to isolated Core 0
    (
        echo $BASHPID > "${HERMIT_CGROUP}/cgroup.procs"
        exec taskset -c 0 ./src/swap_bench --mode "$mode" --sharing "$sharing" --size-mb 1024
    ) > "/tmp/${run_name}.log" 2>&1 &
    local bench_pid=$!

    # Wait for memory population
    sleep 2
    if ! kill -0 "$bench_pid" 2>/dev/null; then
        echo "Error: Benchmark failed to start! Log:" >&2
        cat "/tmp/${run_name}.log" >&2
        exit 1
    fi

    # Checkpoint 1: Memory populated in RAM
    snapshot_vmstat "/tmp/vmstat_cp1.txt"
    echo "  --- [Checkpoint 1: Post-Allocation Memory State] ---"
    diff_vmstat "/tmp/vmstat_cp0.txt" "/tmp/vmstat_cp1.txt" "Allocation"

    # Attach bpftrace if instrumented run
    local trace_pid=0
    if [[ "$run_type" == "bpftrace" ]]; then
        echo "  [Tracing] Attaching bpftrace on housekeeping cores..."
        bpftrace src/swap_ops.bt > "${RESULTS_DIR}/${run_name}_bpftrace.txt" 2>&1 &
        trace_pid=$!
        sleep 2
    fi

    # Trigger Swap-Out
    kill -SIGUSR1 "$bench_pid"
    wait_for_hermit_swapout "$bench_pid"

    # Checkpoint 2: Evicted to Swap
    snapshot_vmstat "/tmp/vmstat_cp2.txt"
    get_hermit_driver_stats "${RESULTS_DIR}/${run_name}_hermit_post_evict.txt"
    echo "  --- [Checkpoint 2: Post-Eviction Swap State] ---"
    diff_vmstat "/tmp/vmstat_cp1.txt" "/tmp/vmstat_cp2.txt" "Eviction"

    # CRITICAL: Unlock cgroup memory limit for swap-in
    echo "  [Restore] Resetting memory.high = max for swap-in..."
    echo max > "${HERMIT_CGROUP}/memory.high"

    # Attach perf stat if bare run
    local perf_pid=0
    if [[ "$run_type" == "bare" ]]; then
        echo "  [PMU] Profiling with perf stat on isolated Core 0..."
        perf stat -e cycles,instructions,L1-icache-load-misses -p "$bench_pid" > "${RESULTS_DIR}/${run_name}_perf.txt" 2>&1 &
        perf_pid=$!
    fi

    # Trigger Swap-In
    kill -SIGUSR1 "$bench_pid"
    wait "$bench_pid"

    # Checkpoint 3: Faults resolved / Swap-in complete
    snapshot_vmstat "/tmp/vmstat_cp3.txt"
    get_hermit_driver_stats "${RESULTS_DIR}/${run_name}_hermit_post_swapin.txt"
    echo "  --- [Checkpoint 3: Post-Swapin Resolution State] ---"
    diff_vmstat "/tmp/vmstat_cp2.txt" "/tmp/vmstat_cp3.txt" "Swap-in"

    # Cleanup tooling
    if [[ $perf_pid -ne 0 ]]; then
        kill -SIGINT "$perf_pid" 2>/dev/null || true
        wait "$perf_pid" 2>/dev/null || true
    fi

    if [[ "$run_type" == "bpftrace" && $trace_pid -ne 0 ]]; then
        sleep 1
        kill -SIGINT "$trace_pid" 2>/dev/null || true
        wait "$trace_pid" 2>/dev/null || true
    fi

    cat "/tmp/${run_name}.log"
    echo "Trial $run_name completed."
}

# --- Build ---
make -C src clean && make -C src

# --- Execution Sweep ---
for mode in "4k" "thp"; do
    for sharing in "private" "shared"; do
        run_trial "$mode" "$sharing" "bare"
        run_trial "$mode" "$sharing" "bpftrace"
    done
done

echo -e "\nAll Hermit trials finished. Results and Hermit stats saved in ${RESULTS_DIR}/"