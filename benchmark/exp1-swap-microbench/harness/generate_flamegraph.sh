#!/usr/bin/env bash
set -euo pipefail

HERMIT_CGROUP="/sys/fs/cgroup/hermit"
FLAMEGRAPH_DIR="${FLAMEGRAPH_DIR:-$HOME/FlameGraph}"
MODE="${1:-4k}" # '4k' or 'thp'

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

echo "=========================================================="
echo "Recording REAL Swap FlameGraphs for MODE: ${MODE^^}"
echo "=========================================================="

# 1. Reset Environment
echo 3 > /proc/sys/vm/drop_caches
echo 1 > /proc/sys/vm/compact_memory
echo max > "${HERMIT_CGROUP}/memory.high"

# 2. Launch benchmark
(
    echo $BASHPID > "${HERMIT_CGROUP}/cgroup.procs"
    exec taskset -c 0 ./src/swap_bench --mode "$MODE" --sharing private --size-mb 1024
) > /tmp/bench_fg.log 2>&1 &
BENCH_PID=$!

# Wait for benchmark to populate memory
while ! grep -q "Memory primed" /tmp/bench_fg.log 2>/dev/null; do
    sleep 0.1
done
REAL_PID=$(grep -o "\[PID [0-9]*\]" /tmp/bench_fg.log | head -n 1 | tr -dc '0-9')
echo "[+] Benchmark ready (PID: $REAL_PID)."

# -----------------------------------------------------------------------------
# PHASE 1: Profile Eviction (Profile the thread executing reclaim!)
# -----------------------------------------------------------------------------
echo "[+] Profiling Eviction (Swap-Out)..."
kill -SIGUSR1 "$REAL_PID"

# Start perf record in the background FIRST (monitoring the core/task)
perf record -F 999 -g -a -o perf_evict.data &
PERF_EVICT_PID=$!

# Trigger eviction
echo 0 > "${HERMIT_CGROUP}/memory.high"

# Wait until anon memory reaches 0
while true; do
    anon=$(awk '/^anon / {print $2}' "${HERMIT_CGROUP}/memory.stat" 2>/dev/null || echo 0)
    if [[ $anon -le 65536 ]]; then break; fi
    sleep 0.05
done

# Stop perf ONLY AFTER memory is confirmed 100% evicted
kill -SIGINT "$PERF_EVICT_PID" 2>/dev/null || true
wait "$PERF_EVICT_PID" 2>/dev/null || true

# -----------------------------------------------------------------------------
# PHASE 2: Profile Swap-In (Profile the benchmark PID directly!)
# -----------------------------------------------------------------------------
echo "[+] Profiling Swap-In (Major Faults)..."
echo max > "${HERMIT_CGROUP}/memory.high"

# CRITICAL FIX: Attach perf to REAL_PID without sleep 0.1!
perf record -F 999 -g -p "$REAL_PID" -o perf_swapin.data &
PERF_PID=$!
sleep 0.5 # Allow perf to attach

# Wake benchmark up to execute swap-in loop
kill -SIGUSR1 "$REAL_PID"
wait "$BENCH_PID"

# Stop perf
kill -SIGINT "$PERF_PID" 2>/dev/null || true
wait "$PERF_PID" 2>/dev/null || true
echo "[+] Swap-in finished."

# -----------------------------------------------------------------------------
# Generate SVGs
# -----------------------------------------------------------------------------
echo "[+] Generating SVGs..."
perf script -i perf_evict.data | \
    "$FLAMEGRAPH_DIR/stackcollapse-perf.pl" | \
    "$FLAMEGRAPH_DIR/flamegraph.pl" --title "Hermit Swap-Out Eviction (${MODE^^})" > "flamegraph_${MODE}_evict.svg"

perf script -i perf_swapin.data | \
    "$FLAMEGRAPH_DIR/stackcollapse-perf.pl" | \
    "$FLAMEGRAPH_DIR/flamegraph.pl" --title "Hermit Swap-In (${MODE^^})" > "flamegraph_${MODE}_swapin.svg"

rm -f /tmp/bench_fg.log
echo -e "\n[✓] Done! Generated flamegraph_${MODE}_evict.svg and flamegraph_${MODE}_swapin.svg"