#!/bin/bash
# Mixed 2MB / 4KB page experiment for a GAPBS kernel under a fixed memory limit.
#
#   sudo benchmark/gapbs/harness/run-gapbs-mixed.sh [kernel=pr]
#
# For every (HUGE_PCT, limit) pair a fresh process is started with the
# libhugemix.so shim preloaded (THP is forced to 'madvise'), the graph is built
# without a limit, then the cgroup limit is applied and the trials run
# under pressure. There is no forced swap-out (no reclaim) between phases.
#
# Env overrides:
#   HUGE_PCTS="0 25 50 75 100"   share of 2MB chunks that are huge
#   LIMIT_PCTS="25 50"           cgroup limit as % of BASE_MAX_BYTES (25% = 1.2G, 50% = 2.4G)
#   HUGE_LAYOUT=interleave|contig
#   NUM_TRIALS=16  PERF=1  RUN_TIMEOUT=3600  BUILD_TIMEOUT=1800
#
# Output: benchmark/gapbs/results/<kernel>/mixed_<timestamp>/ (summary.csv, perf CSVs, logs, flags.txt).
set -euo pipefail

KERNEL="${1:-pr}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
GAPBS_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"
source "${REPO_ROOT}/bash/own.sh"

CGROUP="/sys/fs/cgroup/hermit"
BIN="${GAPBS_DIR}/suite/${KERNEL}"
SHIM="${GAPBS_DIR}/hugemix/libhugemix.so"
HERMIT="${REPO_ROOT}/hermit"

THREADS=8
CPUSET="0-7"
SCALE=25
NUM_TRIALS="${NUM_TRIALS:-16}"
BASE_MAX_BYTES=5153960756   # ~4.8 GB footprint at scale 25
HUGE_PCTS="${HUGE_PCTS:-0 12.5 25 50 75 87.5 100}"
LIMIT_PCTS="${LIMIT_PCTS:-25 50}"
HUGE_LAYOUT="${HUGE_LAYOUT:-interleave}"
BUILD_TIMEOUT="${BUILD_TIMEOUT:-1800}"
RUN_TIMEOUT="${RUN_TIMEOUT:-3600}"
PERF="${PERF:-1}"
PERF_EVENTS="tlb:tlb_flush,dtlb_load_misses.walk_completed,dtlb_store_misses.walk_completed"

RESULTS_DIR="${GAPBS_DIR}/results/${KERNEL}/mixed_$(date +%Y%m%d_%H%M%S)"

die() { echo "ERROR: $*" >&2; exit 1; }
sep() { printf '%*s\n' 70 '' | tr ' ' '='; }

[[ $EUID -eq 0 ]] || die "Run with sudo"
[[ -x "$BIN" ]]  || die "missing $BIN"
[[ -f "$SHIM" ]] || die "missing $SHIM (cd ${GAPBS_DIR}/hugemix && g++ -std=c++11 -O2 -shared -fPIC -o libhugemix.so hugemix.cc -pthread)"
[[ -f "$CGROUP/memory.max" ]] || die "cgroup $CGROUP not set up"
grep -q '^ *TLB:' /proc/interrupts || die "No TLB row in /proc/interrupts"
if [[ "$PERF" == "1" ]]; then
    command -v perf >/dev/null || die "perf not found (or PERF=0)"
fi
mkdir -p "$RESULTS_DIR"

echo madvise > /sys/kernel/mm/transparent_hugepage/enabled
echo "THP: $(cat /sys/kernel/mm/transparent_hugepage/enabled)"
{
    echo "huge_pcts: $HUGE_PCTS"; echo "limit_pcts: $LIMIT_PCTS"; echo "layout: $HUGE_LAYOUT"
    "$REPO_ROOT/bash/print-state.sh"
} | tee "$RESULTS_DIR/flags.txt"
give_back "$(dirname "$RESULTS_DIR")"

read_tlb_ipis() { awk '$1 == "TLB:" { for (i = 2; i <= NF && $i ~ /^[0-9]+$/; i++) print $i }' /proc/interrupts; }
vmstat_snap()   { grep -E '^(thp_swpout|thp_swpout_fallback|thp_split_page|thp_fault_alloc|thp_fault_fallback|pswpin|pswpout) ' /proc/vmstat; }
rollup()        { awk '/^(Rss|AnonHugePages):/ {sub(":", "", $1); printf "%s=%s ", $1, $2}' "/proc/$1/smaps_rollup" 2>/dev/null; echo; }

PERF_PID=""
start_perf() {
    [[ "$PERF" == "1" ]] || return 0
    perf stat -a -x, -e "$PERF_EVENTS" -o "$1" 2>"${1}.err" &
    PERF_PID=$!
    sleep 0.5
    kill -0 "$PERF_PID" 2>/dev/null || { echo "WARNING: perf failed to start" >&2; PERF_PID=""; }
}
stop_perf() {
    [[ -n "$PERF_PID" ]] || return 0
    kill -INT "$PERF_PID" 2>/dev/null || true
    for ((i = 0; i < 50; i++)); do kill -0 "$PERF_PID" 2>/dev/null || break; sleep 0.1; done
    kill -9 "$PERF_PID" 2>/dev/null || true
    wait "$PERF_PID" 2>/dev/null || true
    PERF_PID=""
}
perf_value() {
    awk -F, -v ev="$2" '$3 == ev { if ($1 ~ /^</) print "NaN"; else print $1; f=1; exit } END { if (!f) print "NaN" }' "$1"
}

FIFO_IN="$(mktemp -u "/tmp/${KERNEL}_in.XXXXXX")"; FIFO_OUT="$(mktemp -u "/tmp/${KERNEL}_out.XXXXXX")"
mkfifo "$FIFO_IN" "$FIFO_OUT"
BIN_PID=""
stop_bin() {
    exec 3>&- 2>/dev/null || true
    exec 4<&- 2>/dev/null || true
    if [[ -n "$BIN_PID" ]] && kill -0 "$BIN_PID" 2>/dev/null; then kill -9 "$BIN_PID" 2>/dev/null || true; fi
    wait "$BIN_PID" 2>/dev/null || true
    BIN_PID=""
}
cleanup() {
    give_back "$(dirname "$RESULTS_DIR")" || true
    [[ -n "$PERF_PID" ]] && kill -9 "$PERF_PID" 2>/dev/null || true
    stop_bin
    rm -f "$FIFO_IN" "$FIFO_OUT"
    echo max > "$CGROUP/memory.max" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

SUMMARY_CSV="$RESULTS_DIR/summary.csv"
HDR="run_number,huge_pct,layout,limit_pct,limit_bytes,elapsed_sec,exit_code,rss_kb,anon_huge_kb,achieved_huge_pct"
for ((t = 1; t <= NUM_TRIALS; t++)); do HDR="${HDR},trial_${t}"; done
HDR="${HDR},tlb_ipis,tlb_flush_events,dtlb_load_walks,dtlb_store_walks,thp_swpout,thp_swpout_fallback,thp_split_page,pswpin,pswpout"
echo "$HDR" > "$SUMMARY_CSV"

RUN=0
for HP in $HUGE_PCTS; do
for LP in $LIMIT_PCTS; do
    RUN=$((RUN + 1))
    LIMIT_BYTES=$(( BASE_MAX_BYTES * LP / 100 ))
    TAG="run${RUN}_huge${HP}_lim${LP}"
    LOG="$RESULTS_DIR/${TAG}.log"
    sep; echo "RUN $RUN: huge=${HP}% layout=$HUGE_LAYOUT limit=${LP}% (${LIMIT_BYTES} B)"; sep

    # fresh process, unlimited memory while the graph is built
    echo max > "$CGROUP/memory.max"; echo max > "$CGROUP/memory.high"
    echo 3 > /proc/sys/vm/drop_caches
    /bin/bash -c "echo \$\$ > $CGROUP/cgroup.procs && exec env LD_PRELOAD=$SHIM HUGE_PCT=$HP HUGE_LAYOUT=$HUGE_LAYOUT OMP_NUM_THREADS=$THREADS taskset -c $CPUSET $BIN -u $SCALE -n $NUM_TRIALS -R 1" < "$FIFO_IN" > "$FIFO_OUT" 2>&1 &
    BIN_PID=$!
    exec 3> "$FIFO_IN"
    exec 4< "$FIFO_OUT"

    GOT=0
    while IFS= read -t "$BUILD_TIMEOUT" -r line <&4; do
        echo "$line" >> "$LOG"
        [[ "$line" =~ "Waiting for input" ]] && { GOT=1; break; }
    done
    [[ "$GOT" == "1" ]] || die "no prompt after graph build ($TAG)"

    RSS_LINE="$(rollup "$BIN_PID")"
    RSS_KB=$(sed -n 's/.*Rss=\([0-9]*\).*/\1/p' <<< "$RSS_LINE")
    AHP_KB=$(sed -n 's/.*AnonHugePages=\([0-9]*\).*/\1/p' <<< "$RSS_LINE")
    ACH=$(awk -v a="${AHP_KB:-0}" -v r="${RSS_KB:-0}" 'BEGIN { v = (r > 0) ? 100 * a / r : 0; printf "%.1f", v }')
    echo "Before limit: $RSS_LINE achieved_huge=${ACH}%" | tee -a "$LOG"

    # apply the limit now; the kernel has to reclaim from the running process
    echo "$LIMIT_BYTES" > "$CGROUP/memory.max"
    reset=$(python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" reset 2>&1) || true
    vmstat_snap > "$RESULTS_DIR/.vm_before"
    mapfile -t TLB_BEFORE < <(read_tlb_ipis)
    PERF_CSV="$RESULTS_DIR/perf_${TAG}.csv"
    start_perf "$PERF_CSV"
    START_NS=$(date +%s%N)
    echo "" >&3

    declare -a TRIALS=()
    EXIT_CODE=0; GOT=0
    while IFS= read -t "$RUN_TIMEOUT" -r line <&4; do
        echo "$line" | tee -a "$LOG"
        [[ "$line" =~ Trial[[:space:]]+Time:[[:space:]]*([0-9.]+) ]] && TRIALS+=("${BASH_REMATCH[1]}")
        [[ "$line" =~ "Waiting for input" ]] && { GOT=1; break; }
        [[ "$line" =~ "Average Time" ]] && { GOT=1; break; }
    done
    [[ "$GOT" == "1" ]] || { echo "WARNING: run incomplete" | tee -a "$LOG"; EXIT_CODE=1; }
    END_NS=$(date +%s%N)
    mapfile -t TLB_AFTER < <(read_tlb_ipis)
    stop_perf
    vmstat_snap > "$RESULTS_DIR/.vm_after"

    TLB_TOTAL=0
    for ((c = 0; c < ${#TLB_AFTER[@]}; c++)); do TLB_TOTAL=$((TLB_TOTAL + TLB_AFTER[c] - ${TLB_BEFORE[c]:-0})); done
    TLB_FLUSH=NaN; DL=NaN; DS=NaN
    if [[ "$PERF" == "1" && -s "$PERF_CSV" ]]; then
        TLB_FLUSH=$(perf_value "$PERF_CSV" tlb:tlb_flush)
        DL=$(perf_value "$PERF_CSV" dtlb_load_misses.walk_completed)
        DS=$(perf_value "$PERF_CSV" dtlb_store_misses.walk_completed)
    fi
    vmd() { awk -v k="$1" 'NR==FNR { b[$1]=$2; next } $1==k { print $2 - b[k] }' "$RESULTS_DIR/.vm_before" "$RESULTS_DIR/.vm_after"; }
    {
        echo "TLB IPIs total=$TLB_TOTAL  perf tlb_flush=$TLB_FLUSH dtlb_ld=$DL dtlb_st=$DS"
        echo "Rss at end: $(rollup "$BIN_PID")"
        echo "memory.events:"; cat "$CGROUP/memory.events"
        python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" stats 2>&1 || true
    } | tee -a "$LOG"

    ELAPSED=$(awk -v e="$END_NS" -v s="$START_NS" 'BEGIN {printf "%.6f", (e - s) / 1e9}')
    ROW="$RUN,$HP,$HUGE_LAYOUT,$LP,$LIMIT_BYTES,$ELAPSED,$EXIT_CODE,${RSS_KB:-NaN},${AHP_KB:-NaN},$ACH"
    for ((t = 0; t < NUM_TRIALS; t++)); do ROW="${ROW},${TRIALS[t]:-NaN}"; done
    ROW="${ROW},$TLB_TOTAL,$TLB_FLUSH,$DL,$DS,$(vmd thp_swpout),$(vmd thp_swpout_fallback),$(vmd thp_split_page),$(vmd pswpin),$(vmd pswpout)"
    echo "$ROW" >> "$SUMMARY_CSV"
    unset TRIALS

    stop_bin
    sleep 2
done
done

sep; echo "DONE: $SUMMARY_CSV"; column -s, -t < "$SUMMARY_CSV" | cut -c1-200
