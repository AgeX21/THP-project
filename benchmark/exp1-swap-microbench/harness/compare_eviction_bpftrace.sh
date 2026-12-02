#!/usr/bin/env bash
# compare_eviction_bpftrace.sh - where does eviction time go, 4 KB pages vs THP?
#
# Evicts a 1 GB private buffer once per mode with bpftrace attached and stops
# before swap-in, so the histograms only contain the eviction path.
#
# Run from benchmark/exp1-swap-microbench (after make -C src):
#   sudo harness/compare_eviction_bpftrace.sh
#
# Output: results/evict_comparison_<timestamp>/evict_{4k,thp}.txt and flags.txt.
# Read it with analysis/exp1-extra.ipynb.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"
source "${REPO_ROOT}/bash/own.sh"
trap 'give_back "${SCRIPT_DIR}/.."' EXIT

HERMIT_CGROUP="/sys/fs/cgroup/hermit"
OUT_DIR="./results/evict_comparison_$(date +%Y%m%d_%H%M%S)"

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
"${REPO_ROOT}/bash/print-state.sh" | tee "$OUT_DIR/flags.txt"

# Wait for the buffer to be swapped out. A few dozen kB always stay (stack, libc), so
# "evicted" means under 1 MB (0.1% of the buffer), and never wait forever.
EVICT_POLLS="${EVICT_POLLS:-1200}"   # x 0.05 s = 60 s
wait_evicted() {
    local anon i
    for ((i = 0; i < EVICT_POLLS; i++)); do
        anon=$(awk '/^anon / {print $2}' "${HERMIT_CGROUP}/memory.stat" 2>/dev/null || echo 0)
        if [[ $anon -le 1048576 ]]; then return 0; fi
        sleep 0.05
    done
    echo "WARNING: eviction incomplete (timeout), $anon bytes of anon memory left." >&2
}

run_evict_bpf() {
    local mode=$1
    echo "=========================================================="
    echo "Running Eviction bpftrace for MODE: ${mode^^}"
    echo "=========================================================="

    # 1. Reset Environment
    echo 3 > /proc/sys/vm/drop_caches
    echo 1 > /proc/sys/vm/compact_memory
    echo max > "${HERMIT_CGROUP}/memory.high"

    # 2. Launch benchmark inside hermit (no leftover log: its PID would be picked up below)
    rm -f /tmp/bench_evict.log
    (
        echo $BASHPID > "${HERMIT_CGROUP}/cgroup.procs"
        exec taskset -c 0 ./src/swap_bench --mode "$mode" --sharing private --size-mb 1024
    ) > /tmp/bench_evict.log 2>&1 &
    local bench_pid=$!

    while ! grep -q "Memory primed" /tmp/bench_evict.log 2>/dev/null; do
        sleep 0.1
    done
    local real_pid
    real_pid=$(grep -o "\[PID [0-9]*\]" /tmp/bench_evict.log | head -n 1 | tr -dc '0-9')

    # 3. Attach bpftrace on housekeeping cores
    bpftrace src/swap_ops.bt > "${OUT_DIR}/evict_${mode}.txt" 2>&1 &
    local bpf_pid=$!
    sleep 1.5

    # 4. Trigger Eviction
    kill -SIGUSR1 "$real_pid"
    echo 0 > "${HERMIT_CGROUP}/memory.high"

    wait_evicted
    echo "[+] Eviction complete."

    # 5. Stop bpftrace immediately (we only care about the eviction phase!)
    kill -SIGINT "$bpf_pid" 2>/dev/null || true
    wait "$bpf_pid" 2>/dev/null || true

    # Clean up benchmark
    kill -SIGKILL "$bench_pid" 2>/dev/null || true
    wait "$bench_pid" 2>/dev/null || true
    rm -f /tmp/bench_evict.log
}

# Run 4K then THP
run_evict_bpf "4k"
run_evict_bpf "thp"

echo -e "\n[+] Data collected in ${OUT_DIR}/"