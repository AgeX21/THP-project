#!/usr/bin/env bash
set -euo pipefail

HERMIT_CGROUP="/sys/fs/cgroup/hermit"
OUT_DIR="./results_evict_comparison_$(date +%Y%m%d_%H%M%S)"

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
chown "${SUDO_UID:-0}:${SUDO_GID:-0}" "$OUT_DIR"
"$(dirname "$0")/../../../bash/print-state.sh" | tee "$OUT_DIR/flags.txt"

run_evict_bpf() {
    local mode=$1
    echo "=========================================================="
    echo "Running Eviction bpftrace for MODE: ${mode^^}"
    echo "=========================================================="

    # 1. Reset Environment
    echo 3 > /proc/sys/vm/drop_caches
    echo 1 > /proc/sys/vm/compact_memory
    echo max > "${HERMIT_CGROUP}/memory.high"

    # 2. Launch benchmark inside hermit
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

    while true; do
        local anon
        anon=$(awk '/^anon / {print $2}' "${HERMIT_CGROUP}/memory.stat" 2>/dev/null || echo 0)
        if [[ $anon -le 65536 ]]; then break; fi
        sleep 0.05
    done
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

echo -e "\n[+] Data collected in ${OUT_DIR}/. Parsing results..."