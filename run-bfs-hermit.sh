#!/bin/bash
set -euo pipefail

# ------------------------------------------------------------
# Configuration & CLI Argument Check
# ------------------------------------------------------------

if [[ $# -lt 1 ]]; then
    echo "Usage: sudo $0 <always|never|madvise>"
    exit 1
fi

THP_MODE="$1"
if [[ "$THP_MODE" != "always" && "$THP_MODE" != "never" && "$THP_MODE" != "madvise" ]]; then
    echo "ERROR: Invalid THP mode '$THP_MODE'. Choose from: always, never, madvise."
    exit 1
fi

CGROUP="/sys/fs/cgroup/hermit"
BFS="./gapbs/bfs"
HERMIT="./hermit"

THREADS=8
CPUSET="0-7"
SCALE=25
NUM_TRIALS=16

# Base 100% memory consumption: 5,153,960,756 bytes (~4.8 GB)
BASE_MAX_BYTES=5153960756
PERCENTAGES=(100 90 80 70 60 50 40 30 20 10)
NUM_REPEATS=${#PERCENTAGES[@]}

RESULTS_DIR="./bfs_results/${THP_MODE}_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$RESULTS_DIR"

# ------------------------------------------------------------
# Helper Functions
# ------------------------------------------------------------

die() {
    echo "ERROR: $*" >&2
    exit 1
}

require_root() {
    if [[ $EUID -ne 0 ]]; then
        die "Run with sudo: sudo $0 <always|never|madvise>"
    fi
}

print_separator() {
    printf '%*s\n' 70 '' | tr ' ' '='
}

reset_hermit_stats() {
    python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" reset
}

get_hermit_stats() {
    python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" stats
}

get_cgroup_events() {
    cat "$CGROUP/memory.events"
}

get_memory_current() {
    cat "$CGROUP/memory.current"
}

# ------------------------------------------------------------
# System Pre-checks
# ------------------------------------------------------------

require_root

[[ -d "$CGROUP" ]] || die "Cgroup does not exist: $CGROUP"
[[ -x "$BFS" ]]    || die "BFS executable not found or not executable: $BFS"
[[ -f /sys/kernel/mm/transparent_hugepage/enabled ]] || die "THP sysfs interface not found"
[[ -f "$CGROUP/memory.max" ]]  || die "cgroup v2 memory.max not available"
[[ -f "$CGROUP/memory.high" ]] || die "cgroup v2 memory.high not available"

command -v taskset >/dev/null || die "taskset not found"
command -v python3 >/dev/null || die "python3 not found"

# ------------------------------------------------------------
# Apply THP Setting (Set once at startup, never touched again)
# ------------------------------------------------------------

echo "$THP_MODE" > /sys/kernel/mm/transparent_hugepage/enabled
ACTUAL_THP=$(cat /sys/kernel/mm/transparent_hugepage/enabled)
echo "Configured THP mode: $ACTUAL_THP"

# ------------------------------------------------------------
# Named Pipe (FIFO) Setup for IPC
# ------------------------------------------------------------

FIFO_IN="$(mktemp -u /tmp/bfs_in.XXXXXX)"
FIFO_OUT="$(mktemp -u /tmp/bfs_out.XXXXXX)"
mkfifo "$FIFO_IN" "$FIFO_OUT"

cleanup() {
    echo "Cleaning up processes and FIFOs..."
    if [[ -n "${BFS_PID:-}" ]] && kill -0 "$BFS_PID" 2>/dev/null; then
        kill -9 "$BFS_PID" 2>/dev/null || true
    fi
    exec 3>&- 2>/dev/null || true
    exec 4<&- 2>/dev/null || true
    rm -f "$FIFO_IN" "$FIFO_OUT" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# ------------------------------------------------------------
# Summary CSV Header Initialization
# ------------------------------------------------------------

SUMMARY_CSV="$RESULTS_DIR/summary.csv"
CSV_HEADER="run_number,thp,percent,limit_bytes,elapsed_sec,exit_code"
for ((t = 1; t <= NUM_TRIALS; t++)); do
    CSV_HEADER="${CSV_HEADER},trial_${t}"
done
echo "$CSV_HEADER" > "$SUMMARY_CSV"

# ------------------------------------------------------------
# Reset & Reclaim Routine
# ------------------------------------------------------------

prepare_and_reclaim() {
    local limit_bytes="$1"

    # echo "  [Reclaim] 1. Re-initializing swap device and compacting memory..."
    # echo "max" > "$CGROUP/memory.max"
    # echo "max" > "$CGROUP/memory.high"

    sync
    # echo "  Dropping cache"
    # echo 3 > /proc/sys/vm/drop_caches
    # echo "  Compacting memory"
    # echo 1 > /proc/sys/vm/compact_memory 2>/dev/null || true

    echo "  [Reclaim] 2. Triggering deterministic swap-out (memory.high = 0)..."
    echo 0 > "$CGROUP/memory.high"

    # Poll until resident anonymous memory reaches zero (or stops decreasing)
    local timeout=15
    local start_time
    start_time=$(date +%s)

    while true; do
        local anon
        anon=$(awk '/^anon / {print $2}' "$CGROUP/memory.stat" 2>/dev/null || echo 0)
        local cur
        cur=$(cat "$CGROUP/memory.current" 2>/dev/null || echo 0)

        if [[ "$anon" -eq 0 ]] || [[ "$cur" -eq 0 ]]; then
            echo "  [Reclaim] Swap-out complete. Resident anon: $anon bytes, current: $cur bytes."
            break
        fi

        local now
        now=$(date +%s)
        if (( now - start_time > timeout )); then
            echo "  [Reclaim] WARNING: Swap-out poll timed out (${timeout}s). Anon remaining: $anon bytes."
            break
        fi
        sleep 0.2
    done

    echo "  [Reclaim] 3. Evicting clean physical frames from SwapCached..."
    sync
    echo 3 > /proc/sys/vm/drop_caches

    echo "  [Reclaim] 4. Setting memory.max = ${limit_bytes} bytes and memory.high = max..."
    echo "$limit_bytes" > "$CGROUP/memory.max"
    echo "max" > "$CGROUP/memory.high"
}

# ------------------------------------------------------------
# Step 1: Start BFS with Unrestricted Memory to Build Graph
# ------------------------------------------------------------

print_separator
echo "STARTING BFS & BUILDING GRAPH"
print_separator

# Set cgroup to unlimited for the build phase
echo "max" > "$CGROUP/memory.max"
echo "max" > "$CGROUP/memory.high"

BFS_CMD="OMP_NUM_THREADS=$THREADS taskset -c $CPUSET $BFS -u $SCALE -n $NUM_TRIALS -R $NUM_REPEATS"
echo "Command: $BFS_CMD"

# Launch BFS backgrounded inside the cgroup, attached to FIFOs
/bin/bash -c "echo \$\$ > $CGROUP/cgroup.procs && exec env OMP_NUM_THREADS=$THREADS taskset -c $CPUSET $BFS -u $SCALE -n $NUM_TRIALS -R $NUM_REPEATS" < "$FIFO_IN" > "$FIFO_OUT" 2>&1 &
BFS_PID=$!

# Open file descriptors to keep the pipes open
exec 3> "$FIFO_IN"
exec 4< "$FIFO_OUT"

BUILD_LOG="$RESULTS_DIR/graph_build.log"
echo "Building graph... waiting for initial prompt..."

while IFS= read -r line <&4; do
    echo "$line" | tee -a "$BUILD_LOG"
    if [[ "$line" =~ "Waiting for input" ]]; then
        echo "Graph construction complete. BFS is paused."
        break
    fi
done

# ------------------------------------------------------------
# Step 2: Run Experiments for each Memory Percentage
# ------------------------------------------------------------

RUN_NUMBER=0

for PCT in "${PERCENTAGES[@]}"; do
    RUN_NUMBER=$((RUN_NUMBER + 1))
    LIMIT_BYTES=$(( BASE_MAX_BYTES * PCT / 100 ))
    RUN_LOG="$RESULTS_DIR/run_${RUN_NUMBER}_${PCT}pct.log"

    print_separator
    echo "RUN $RUN_NUMBER / $NUM_REPEATS (${PCT}% RAM = ${LIMIT_BYTES} bytes)"
    print_separator

    {
        echo "============================================================"
        echo "Run: $RUN_NUMBER | THP: $THP_MODE | Percent: ${PCT}% | Limit: ${LIMIT_BYTES} bytes"
        echo "Date: $(date)"
        echo "============================================================"
    } | tee "$RUN_LOG"

    # 1. Reset / Prepare Run
    prepare_and_reclaim "$LIMIT_BYTES" | tee -a "$RUN_LOG"

    echo "Resetting Hermit stats..." | tee -a "$RUN_LOG"
    reset_hermit_stats

    echo "Cgroup events BEFORE run:" | tee -a "$RUN_LOG"
    get_cgroup_events | tee -a "$RUN_LOG"

    # 2. Trigger BFS run
    echo "Sending newline to trigger BFS execution..."
    START_NS=$(date +%s%N)
    echo "" >&3

    # 3. Read output and parse trial execution times
    declare -a TRIAL_TIMES=()
    EXIT_CODE=0

    while IFS= read -r line <&4; do
        echo "$line" | tee -a "$RUN_LOG"

        if [[ "$line" =~ Trial[[:space:]]+Time:[[:space:]]*([0-9.]+) ]]; then
            TRIAL_TIMES+=("${BASH_REMATCH[1]}")
        fi

        if [[ "$line" =~ "Waiting for input" ]]; then
            break
        fi
    done

    END_NS=$(date +%s%N)
    ELAPSED_NS=$((END_NS - START_NS))
    ELAPSED_SEC=$(awk "BEGIN {printf \"%.6f\", $ELAPSED_NS / 1000000000}")

    # Check if process died unexpectedly
    if ! kill -0 "$BFS_PID" 2>/dev/null && [[ $RUN_NUMBER -lt $NUM_REPEATS ]]; then
        echo "WARNING: BFS process died prematurely!" | tee -a "$RUN_LOG"
        EXIT_CODE=1
    fi

    # 4. Collect post-run stats
    echo | tee -a "$RUN_LOG"
    echo "Cgroup memory.current AFTER run:" | tee -a "$RUN_LOG"
    get_memory_current | tee -a "$RUN_LOG"

    echo "Cgroup memory.events AFTER run:" | tee -a "$RUN_LOG"
    get_cgroup_events | tee -a "$RUN_LOG"

    echo "Hermit stats AFTER run:" | tee -a "$RUN_LOG"
    get_hermit_stats | tee -a "$RUN_LOG"

    # 5. Write to Wide Summary CSV
    CSV_ROW="$RUN_NUMBER,$THP_MODE,${PCT}%,$LIMIT_BYTES,$ELAPSED_SEC,$EXIT_CODE"
    for ((t = 0; t < NUM_TRIALS; t++)); do
        TIME_VAL="${TRIAL_TIMES[t]:-NaN}"
        CSV_ROW="${CSV_ROW},${TIME_VAL}"
    done
    echo "$CSV_ROW" >> "$SUMMARY_CSV"

    echo "Completed Run $RUN_NUMBER (${PCT}%). Recorded ${#TRIAL_TIMES[@]} trials."
    sleep 2
done

# Wait for BFS to exit cleanly after final iteration
wait "$BFS_PID" 2>/dev/null || true

# ------------------------------------------------------------
# Final Summary
# ------------------------------------------------------------

print_separator
echo "ALL EXPERIMENTS COMPLETE"
print_separator
echo "Summary results ($SUMMARY_CSV):"
column -s, -t < "$SUMMARY_CSV"