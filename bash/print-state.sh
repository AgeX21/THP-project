#!/usr/bin/env bash
# Print the machine state that decides what a benchmark actually measures.
# Called at the start of every benchmark (output also saved as flags.txt in the
# results directory). Never fails a run: problems are printed as "WARN" lines.
#   sudo bash/print-state.sh
set -uo pipefail

HMT=/sys/kernel/debug/hermit
CG="${CGROUP:-/sys/fs/cgroup/hermit}"
WARNINGS=()
warn() { WARNINGS+=("$1"); }
show() { printf '%-20s %s\n' "$1:" "$2"; }
rd()   { cat "$1" 2>/dev/null || echo n/a; }
picked() { sed -n 's/.*\[\(.*\)\].*/\1/p' "$1" 2>/dev/null; }

show date "$(date)"
show kernel "$(uname -r) $(uname -v)"
[[ "$(uname -r)" == *-hermit* ]] || warn "not a hermit kernel"

if grep -q '^rswap_client ' /proc/modules; then show rswap_client loaded
else show rswap_client "NOT loaded"; warn "rswap_client module not loaded"; fi

SWAPS="$(awk 'NR > 1 {printf "%s(%s, used %d kB) ", $1, $2, $4}' /proc/swaps)"
show swap "${SWAPS:-none}"
case "$SWAPS" in
    *hermitdram*) show backend "DRAM_BLK" ;;
    *hermitrdma*) show backend "RDMA_BLK" ;;
    "") show backend none; warn "no swap device active" ;;
    *) show backend "other (frontswap or plain disk)"; warn "swap is not a hermit block device: no THP swap-in" ;;
esac

SWPIN="$(rd $HMT/thp_swapin)"; SPEC="$(rd $HMT/speculative_lock)"
show thp_swapin "$SWPIN"
show speculative_lock "$SPEC"
show keep_swap "$(rd $HMT/thp_swapin_keep_swap)"
# Every Hermit flag: they reset at boot, and dec24 ran without default-config.sh unnoticed.
FLAGS=""
for f in bypass_swapcache batch_swapout vaddr_swapout speculative_io speculative_lock batch_tlb batch_io \
         batch_account lazy_poll apt_reclaim thp_swapin thp_swapin_keep_swap sthd_cnt reclaim_mode; do
    FLAGS+="$f=$(rd $HMT/$f) "
done
show hermit_flags "$FLAGS"
show cmdline "$(rd /proc/cmdline)"
[[ "$SWPIN" == n/a ]] && warn "cannot read $HMT (not root, or not a hermit kernel)"
[[ "$SWPIN" == Y && "$SPEC" == Y ]] && warn "speculative_lock=Y silently disables THP swap-in"

T=/sys/kernel/mm/transparent_hugepage
show thp_enabled "$(rd $T/enabled)"
show thp_defrag "$(picked $T/defrag)"
show khugepaged_defrag "$(rd $T/khugepaged/defrag)"
show khugepaged "sleep_ms=$(rd $T/khugepaged/scan_sleep_millisecs) pages=$(rd $T/khugepaged/pages_to_scan) max_ptes_swap=$(rd $T/khugepaged/max_ptes_swap) collapsed=$(rd $T/khugepaged/pages_collapsed)"
show smt "$(rd /sys/devices/system/cpu/smt/control)"
show governor "$(cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor 2>/dev/null | sort | uniq -c | awk '{printf "%s(x%s) ", $2, $1}')"
if [[ -d "$CG" ]]; then
    show cgroup "$CG cpus=$(rd "$CG/cpuset.cpus") mems=$(rd "$CG/cpuset.mems") max=$(rd "$CG/memory.max") high=$(rd "$CG/memory.high")"
else
    show cgroup "missing"; warn "cgroup $CG does not exist"
fi

# Counters are cumulative since boot: diff them around a run.
show vmstat "$(awk '/^(thp_swpout|thp_swpout_fallback|thp_swpin|thp_swpin_fallback|pswpin|pswpout) / {printf "%s=%s ", $1, $2}' /proc/vmstat)"
TAINT="$(rd /proc/sys/kernel/tainted)"
show tainted "$TAINT"
[[ "$TAINT" =~ ^[0-9]+$ ]] && (( TAINT & 128 )) && warn "kernel oopsed since boot (taint D): results are suspect, reboot"
[[ "$TAINT" =~ ^[0-9]+$ ]] && (( TAINT & 16384 )) && warn "a CPU had a soft lockup since boot (taint L): trial times can hide stalls, check dmesg"

for w in ${WARNINGS[@]+"${WARNINGS[@]}"}; do echo "WARN: $w"; done
exit 0
