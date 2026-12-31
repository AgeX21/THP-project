#!/bin/bash
# Current campaign (Dec 31): rerun of dec24 with Hermit's default flags on (hermit/default-config.sh;
# dec24 ran without them), PR and BFS, 8 and 48 threads, 100 to 10 %, 4 KB vs thp-swapin vs
# thp-swapin-keep, a fresh process per memory limit. The dec24 lists are in git b6dfc1a.
# Kernel: patched with apply-patches.sh --debug (extra summary.csv columns: why THP swap-ins were
# skipped or fell back, and mmap_write_lock wait / hold times).
#
#   sudo benchmark/gapbs/run.sh [campaign-name]      (default: today's date and time)
#   DRY_RUN=1 benchmark/gapbs/run.sh                 (print the plan, run nothing)
#
# Rerun with the same campaign name to resume: finished runs are skipped, failed ones are retried.
# One failed run does not stop the campaign; a kernel oops does (later results would be suspect).
#
# Output: results/campaign_<name>/
#   index.csv                          one row per run: config, workload, threads, status, result dir
#   <config>/<workload>/<thp>_tlb_t<threads>_<timestamp>/   run-gapbs-tlb.sh output (summary.csv, ...)
#   logs/<config>_<workload>_t<threads>.log
# For lib/bandwidth.py: set RESULTS_ROOT to results/campaign_<name>/<config>.
#
# Change the lists below to change the campaign.
set -uo pipefail

WORKLOADS=(pr bfs)
THREADS_LIST=(8 48)
export PERCENTAGES="${PERCENTAGES:-100 90 80 70 60 50 40 30 20 10}"
export FRESH_PROCESS="${FRESH_PROCESS:-1}"   # 1: new process per limit, so limits do not affect each other

# name                THP mode  THP_SWAPIN  KEEP_SWAP  KHUGEPAGED
CONFIGS=(
    "never             never     0           0          0"   # Hermit with 4 KB pages only
    "thp-swapin        always    1           0          0"   # Hermit whole-THP swap-in
    "thp-swapin-keep   always    1           1          0"   # + keep the swap copy (bandwidth fix)
)

# khugepaged settings for the configs with KHUGEPAGED=1. The Linux default (10000 ms x 4096 pages)
# scans ~1.6 MB/s: one pass over the ~5 GB graph takes ~50 min, longer than a run, so khugepaged
# would barely act. 100 ms gives a full pass in ~30 s.
export KHUGE_SLEEP_MS="${KHUGE_SLEEP_MS:-100}"
export KHUGE_PAGES="${KHUGE_PAGES:-4096}"
export KHUGE_MAX_PTES_SWAP="${KHUGE_MAX_PTES_SWAP:-64}"
export KHUGE_DEFRAG="${KHUGE_DEFRAG:-1}"
# Passed through unchanged if set: SCALE, NUM_TRIALS, PERCENTAGES, RECLAIM, PERF, THP_SAMPLE_S, ...

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
HARNESS="$SCRIPT_DIR/harness/run-gapbs-tlb.sh"
source "$REPO_ROOT/bash/own.sh"

NAME="${1:-$(date +%Y%m%d_%H%M)}"
CAMPAIGN="$SCRIPT_DIR/results/campaign_${NAME}"
INDEX="$CAMPAIGN/index.csv"
CGROUP="/sys/fs/cgroup/hermit"
HMT="/sys/kernel/debug/hermit"

die() { echo "ERROR: $*" >&2; exit 1; }
max_threads() { printf '%s\n' "${THREADS_LIST[@]}" | sort -n | tail -1; }
expand_cpus() {
    tr ',' '\n' <<<"$1" | awk -F- 'NF == 2 { for (i = $1; i <= $2; i++) print i; next } $1 != "" { print $1 }'
}

N_RUNS=$(( ${#WORKLOADS[@]} * ${#THREADS_LIST[@]} * ${#CONFIGS[@]} ))
echo "Campaign $NAME: ${#WORKLOADS[@]} workloads x ${#THREADS_LIST[@]} thread counts x ${#CONFIGS[@]} configs = $N_RUNS runs"
echo "Results: $CAMPAIGN"
if [[ "${DRY_RUN:-0}" == "1" ]]; then
    for wl in "${WORKLOADS[@]}"; do for t in "${THREADS_LIST[@]}"; do for c in "${CONFIGS[@]}"; do
        read -r cfg thp sw keep kh <<<"$c"
        st=""; [[ -f "$CAMPAIGN/$cfg/$wl/t$t.done" ]] && st="  (done, skipped)"
        echo "  $wl t=$t $cfg: THP=$thp THP_SWAPIN=$sw KEEP_SWAP=$keep KHUGEPAGED=$kh$st"
    done; done; done
    exit 0
fi

# ------------------------------------------------------------ pre-flight: fail now, not at 3 am
[[ $EUID -eq 0 ]] || die "run with sudo"
[[ -x "$HARNESS" ]] || die "$HARNESS missing or not executable"
[[ "$(uname -r)" == *-hermit* ]] || die "not running the Hermit kernel ($(uname -r))"
grep -q '^rswap_client ' /proc/modules || die "rswap_client module not loaded"
if ! grep -q hermitrdma /proc/swaps; then
    [[ "${ALLOW_DRAM:-0}" == "1" ]] || die "swap is not /dev/hermitrdma (RDMA_BLK backend): $(awk 'NR > 1 {print $1}' /proc/swaps | paste -sd' ')
       (bash/setup-all.sh installs DISK_NAME=hermitdram by default; ALLOW_DRAM=1 to run anyway)"
fi
[[ -d "$HMT" ]] || die "$HMT not readable (debugfs not mounted?)"
# Hermit's flags reset at boot. The harness sets thp_swapin and keep_swap per config, not these.
BAD_FLAGS=""
for kv in bypass_swapcache=Y batch_swapout=Y vaddr_swapout=Y speculative_io=Y speculative_lock=N; do
    got="$(cat "$HMT/${kv%=*}" 2>/dev/null || echo missing)"
    [[ "$got" == "${kv#*=}" ]] || BAD_FLAGS+=" ${kv%=*}=$got (want ${kv#*=})"
done
[[ -z "$BAD_FLAGS" || "${ALLOW_FLAGS:-0}" == "1" ]] ||
    die "Hermit flags are not the default config:$BAD_FLAGS
       Run sudo bash/setup-all.sh, or ALLOW_FLAGS=1 to run anyway"
[[ "${PERF:-1}" == "0" ]] || command -v perf >/dev/null || die "perf not found (install it, or PERF=0 to skip TLB counters)"
for c in "${CONFIGS[@]}"; do
    read -r _ _ _ keep _ <<<"$c"
    [[ "$keep" == 0 || -e "$HMT/thp_swapin_keep_swap" ]] \
        || die "a config needs KEEP_SWAP=1 but this kernel has no $HMT/thp_swapin_keep_swap (keep-swap patch not built in)"
done
for wl in "${WORKLOADS[@]}"; do [[ -x "$SCRIPT_DIR/suite/$wl" ]] || die "GAPBS binary $SCRIPT_DIR/suite/$wl missing"; done
[[ -d "$CGROUP" ]] || die "cgroup $CGROUP missing (sudo bash/setup-cgroup.sh)"
MISSING="$(comm -23 <(expand_cpus "0-$(( $(max_threads) - 1 ))" | sort) \
                     <(expand_cpus "$(cat "$CGROUP/cpuset.cpus.effective")" | sort) | sort -n | paste -sd,)"
[[ -z "$MISSING" ]] || die "CPUs $MISSING are not in the hermit cgroup ($(cat "$CGROUP/cpuset.cpus.effective")): rerun bash/setup-cgroup.sh"
TAINT0="$(cat /proc/sys/kernel/tainted)"
grep -q '^thp_swpin_skip_excl ' /proc/vmstat ||
    die "this kernel has no THP swap-in debug counters: rebuild it with hermit/patches/apply-patches.sh --debug"
(( TAINT0 & 128 )) && die "the kernel already oopsed since boot (taint D): reboot first"
(( TAINT0 & 16384 )) && [[ "${ALLOW_SOFTLOCKUP:-0}" != "1" ]] &&
    die "a CPU already had a soft lockup since boot (taint L): trial times can hide stalls.
       Check dmesg, reboot first, or ALLOW_SOFTLOCKUP=1 to run anyway"

mkdir -p "$CAMPAIGN/logs"
[[ -f "$INDEX" ]] || echo "workload,threads,config,thp,thp_swapin,keep_swap,khugepaged,status,exit_code,start,end,minutes,dir" > "$INDEX"
"$REPO_ROOT/bash/print-state.sh" > "$CAMPAIGN/machine_state_$(date +%Y%m%d_%H%M%S).txt"
{
    echo "campaign: $NAME  started $(date)"
    echo "workloads: ${WORKLOADS[*]} | threads: ${THREADS_LIST[*]}"
    printf 'config: %s\n' "${CONFIGS[@]}"
    echo "khugepaged (KHUGEPAGED=1): sleep_ms=$KHUGE_SLEEP_MS pages=$KHUGE_PAGES max_ptes_swap=$KHUGE_MAX_PTES_SWAP defrag=$KHUGE_DEFRAG"
    echo "overrides: SCALE=${SCALE:-} NUM_TRIALS=${NUM_TRIALS:-} PERCENTAGES=${PERCENTAGES:-} RECLAIM=${RECLAIM:-} FRESH_PROCESS=$FRESH_PROCESS"
} >> "$CAMPAIGN/campaign.txt"
give_back "$CAMPAIGN"

# ------------------------------------------------------------ runs
# Order: for each (workload, threads), all configs back to back, so a campaign that stops early
# still leaves complete comparisons.
i=0; failed=0
for wl in "${WORKLOADS[@]}"; do
for t in "${THREADS_LIST[@]}"; do
for c in "${CONFIGS[@]}"; do
    read -r cfg thp sw keep kh <<<"$c"
    i=$((i + 1))
    done_mark="$CAMPAIGN/$cfg/$wl/t$t.done"
    if [[ -f "$done_mark" ]]; then
        echo "[$i/$N_RUNS] $wl t=$t $cfg: already done, skipping"
        continue
    fi
    mkdir -p "$CAMPAIGN/$cfg/$wl"
    out="$CAMPAIGN/$cfg/$wl/${thp}_tlb_t${t}_$(date +%Y%m%d_%H%M%S)"
    log="$CAMPAIGN/logs/${cfg}_${wl}_t${t}.log"
    echo
    echo "################################################################"
    echo "[$i/$N_RUNS] $wl t=$t $cfg (THP=$thp THP_SWAPIN=$sw KEEP_SWAP=$keep KHUGEPAGED=$kh)  $(date)"
    echo "################################################################"
    used=$(awk 'NR > 1 {s += $4} END {print s + 0}' /proc/swaps)
    (( used < 1024 * 1024 )) || echo "WARNING: ${used} kB still in swap from an earlier run"

    dmesg_n0=$(dmesg | wc -l)
    start=$(date +%s)
    OUT_DIR="$out" LABEL="$cfg" THP_SWAPIN="$sw" KEEP_SWAP="$keep" KHUGEPAGED="$kh" \
        "$HARNESS" "$wl" "$thp" "$t" 2>&1 | tee "$log"
    rc=${PIPESTATUS[0]}
    end=$(date +%s)

    # The harness exits 0 even when it stops early: also require one row per memory limit.
    n_limits=$(wc -w <<<"${PERCENTAGES:-100 90 80 70 60 50 40 30 20 10}")
    rows=0; [[ -f "$out/summary.csv" ]] && rows=$(( $(wc -l < "$out/summary.csv") - 1 ))
    bad_rows=$(awk -F, 'NR > 1 && $6 != 0' "$out/summary.csv" 2>/dev/null | wc -l)
    # Kernel messages printed during the run; a soft lockup, RCU stall or hung task means some
    # trial times include a stall that is not the workload's.
    kmsg="$CAMPAIGN/logs/${cfg}_${wl}_t${t}.dmesg"
    dmesg | tail -n +$(( dmesg_n0 + 1 )) > "$kmsg"
    [[ -s "$kmsg" ]] || rm -f "$kmsg"
    stall=0
    [[ -s "$kmsg" ]] && grep -qiE 'soft lockup|rcu.*stall|blocked for more than' "$kmsg" && stall=1
    if [[ $stall -eq 1 ]]; then
        status="failed(stall: see ${kmsg##*/})"
        failed=$((failed + 1))
    elif [[ $rc -eq 0 && $rows -eq $n_limits && $bad_rows -eq 0 ]]; then
        status=ok
        echo "$out" > "$done_mark"
    else
        status="failed(rows=$rows/$n_limits,bad=$bad_rows)"
        failed=$((failed + 1))
    fi
    echo "$wl,$t,$cfg,$thp,$sw,$keep,$kh,$status,$rc,$(date -d "@$start" +%F_%T),$(date -d "@$end" +%F_%T),$(( (end - start) / 60 )),${out#"$SCRIPT_DIR/"}" >> "$INDEX"
    give_back "$CAMPAIGN"
    echo "[$i/$N_RUNS] $wl t=$t $cfg: $status in $(( (end - start) / 60 )) min"

    # A run that fails within 2 minutes is a setup problem (perf, flags, cgroup): every later run
    # would fail the same way, so stop and show it instead of burning through the list.
    if [[ "$status" != ok ]] && (( end - start < 120 )); then
        echo "STOPPING: $wl t=$t $cfg failed after $(( end - start )) s, before any memory limit ran." >&2
        echo "          See $log, fix the cause, then rerun: sudo $0 $NAME" >&2
        exit 3
    fi
    if [[ $stall -eq 1 ]]; then
        echo "STOPPING: a soft lockup / RCU stall / hung task during this run ($kmsg)." >&2
        echo "          Its times are not trustworthy. Find the cause, reboot, then rerun: sudo $0 $NAME" >&2
        exit 4
    fi
    if (( $(cat /proc/sys/kernel/tainted) & 128 )); then
        echo "STOPPING: the kernel oopsed during this run (taint D). Reboot, then rerun: sudo $0 $NAME" >&2
        exit 2
    fi
done
done
done

echo
echo "Campaign $NAME finished: $((N_RUNS - failed)) ok or skipped, $failed failed. Index: $INDEX"
(( failed == 0 )) || echo "Rerun 'sudo $0 $NAME' to retry the failed runs."
