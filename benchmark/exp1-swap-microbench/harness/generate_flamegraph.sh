#!/usr/bin/env bash
# generate_flamegraph.sh - CPU flame graphs of eviction and swap-in for one page size.
#
# Records perf (999 Hz, call graphs) while a 1 GB private buffer is evicted
# (system-wide) and then while it is swapped back in (benchmark process only).
#
# Run from benchmark/exp1-swap-microbench (after make -C src):
#   sudo harness/generate_flamegraph.sh [4k|thp]
# FlameGraph is expected in the repo owner's home; otherwise put
# FLAMEGRAPH_DIR=/path/to/FlameGraph after sudo.
#
# Output: results/flamegraph_<4k|thp>_<timestamp>/ (perf_{evict,swapin}.data, two SVGs, flags.txt).
# analysis/inspect_evict.py and inspect_swapin.py break the recordings down.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"
source "${REPO_ROOT}/bash/own.sh"

BENCH_PID=""; PERF_EVICT_PID=""; PERF_PID=""
cleanup() {
    # background jobs of a script ignore Ctrl-C, so stop them explicitly
    [[ -n "$PERF_EVICT_PID" ]] && kill -INT "$PERF_EVICT_PID" 2>/dev/null
    [[ -n "$PERF_PID" ]] && kill -INT "$PERF_PID" 2>/dev/null
    [[ -n "$BENCH_PID" ]] && kill -9 "$BENCH_PID" 2>/dev/null
    if [[ $EUID -eq 0 ]]; then echo max > "${HERMIT_CGROUP}/memory.high" 2>/dev/null; fi
    wait 2>/dev/null
    give_back "${SCRIPT_DIR}/.."
}
trap cleanup EXIT

HERMIT_CGROUP="/sys/fs/cgroup/hermit"
# Under sudo $HOME is /root, so look in the repo owner's home
OWNER_HOME="$(getent passwd "$(stat -c %U "$REPO_ROOT")" | cut -d: -f6)"
FLAMEGRAPH_DIR="${FLAMEGRAPH_DIR:-$OWNER_HOME/FlameGraph}"
MODE="${1:-4k}" # '4k' or 'thp'

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi
for tool in stackcollapse-perf.pl flamegraph.pl; do
    if [[ ! -x "$FLAMEGRAPH_DIR/$tool" ]]; then
        echo "Error: $FLAMEGRAPH_DIR/$tool not found (set FLAMEGRAPH_DIR)." >&2
        exit 1
    fi
done

OUT_DIR="./results/flamegraph_${MODE}_$(date +%Y%m%d_%H%M%S)"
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

echo "=========================================================="
echo "Recording REAL Swap FlameGraphs for MODE: ${MODE^^}"
echo "=========================================================="

# 1. Reset Environment
echo 3 > /proc/sys/vm/drop_caches
echo 1 > /proc/sys/vm/compact_memory
echo max > "${HERMIT_CGROUP}/memory.high"

# 2. Launch benchmark (no leftover log: its PID would be picked up below)
rm -f /tmp/bench_fg.log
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

# Start perf record in the background FIRST (monitoring the core/task)
perf record -F 999 -g -a -o "$OUT_DIR/perf_evict.data" &
PERF_EVICT_PID=$!
# perf needs time to open its events on every CPU, and a whole-THP eviction takes
# only 0.1-0.25 s. This also lets the freshly populated memory settle.
sleep 2
kill -0 "$PERF_EVICT_PID" 2>/dev/null || { echo "Error: perf record exited early." >&2; exit 1; }
kill -SIGUSR1 "$REAL_PID"

# Trigger eviction
echo 0 > "${HERMIT_CGROUP}/memory.high"

wait_evicted

# Stop perf ONLY AFTER memory is confirmed 100% evicted
kill -SIGINT "$PERF_EVICT_PID" 2>/dev/null || true
wait "$PERF_EVICT_PID" 2>/dev/null || true
RECLAIM_SAMPLES=$(perf script -i "$OUT_DIR/perf_evict.data" 2>/dev/null | grep -c "shrink_page_list" || true)
echo "[+] Eviction frames recorded (shrink_page_list*): $RECLAIM_SAMPLES"
[[ "$RECLAIM_SAMPLES" -gt 0 ]] || echo "WARNING: no eviction in the recording, do not use the eviction flame graph." >&2

# -----------------------------------------------------------------------------
# PHASE 2: Profile Swap-In (Profile the benchmark PID directly!)
# -----------------------------------------------------------------------------
echo "[+] Profiling Swap-In (Major Faults)..."
echo max > "${HERMIT_CGROUP}/memory.high"

# CRITICAL FIX: Attach perf to REAL_PID without sleep 0.1!
perf record -F 999 -g -p "$REAL_PID" -o "$OUT_DIR/perf_swapin.data" &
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
# Eviction is recorded system-wide: keep only the reclaim stacks (memory.high write + Hermit workers)
perf script -i "$OUT_DIR/perf_evict.data" | \
    "$FLAMEGRAPH_DIR/stackcollapse-perf.pl" | \
    { grep -E 'memory_high_write|hermit_high|shrink_' || true; } > "$OUT_DIR/evict.folded"
[[ -s "$OUT_DIR/evict.folded" ]] && \
    "$FLAMEGRAPH_DIR/flamegraph.pl" --title "Hermit Swap-Out Eviction (${MODE^^})" "$OUT_DIR/evict.folded" > "$OUT_DIR/flamegraph_${MODE}_evict.svg"

perf script -i "$OUT_DIR/perf_swapin.data" | \
    "$FLAMEGRAPH_DIR/stackcollapse-perf.pl" | \
    "$FLAMEGRAPH_DIR/flamegraph.pl" --title "Hermit Swap-In (${MODE^^})" > "$OUT_DIR/flamegraph_${MODE}_swapin.svg"

rm -f /tmp/bench_fg.log
echo -e "\n[✓] Done! Generated flamegraph_${MODE}_evict.svg and _swapin.svg in ${OUT_DIR}/"