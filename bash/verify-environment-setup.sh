#!/usr/bin/env bash
#
# verify-environment-setup.sh - check that rs3labsrv10 is ready for the Hermit THP experiments.
# Run after a boot + bash/setup-all.sh (which calls it). Checks only, changes nothing.
#
#   sudo bash/verify-environment-setup.sh [--dram]
#     --dram   expect the local DRAM_BLK backend (/dev/hermitdram) instead of RDMA (/dev/hermitrdma)
#
# The expected values below are rs3labsrv10's; override any of them from the environment.
set -uo pipefail

# ------------------------------------------------------------------ rs3labsrv10 expectations
KVER="${KVER:-5.14.0-rc5-hermit}"
BENCH_CPUS="${BENCH_CPUS:-0-47}"          # NUMA node 0: benchmarks, hermit cgroup, nohz_full
HK_CPUS="${HK_CPUS:-48-95}"               # everything else: IRQs, housekeeping
BOOT_PARAMS="${BOOT_PARAMS:-transparent_hugepage=madvise nosmt tsc=reliable nohz_full=$BENCH_CPUS rcu_nocbs=$BENCH_CPUS irqaffinity=$HK_CPUS mitigations=off}"
CXL_CARDS="${CXL_CARDS:-2}"               # SMART CXA-4F1W; one missing = the Dec 24 bad state
CGROUP="${CGROUP:-/sys/fs/cgroup/hermit}"
SWAP_GB="${SWAP_GB:-48}"
IB_DEV="${IB_DEV:-mlx5_1}"                # the CX-7, capped to HDR (setup-all.sh)
IB_IF="${IB_IF:-ibs5}"
LOCAL_IP="${LOCAL_IP:-192.168.100.6}"
MEM_SERVER_IP="${MEM_SERVER_IP:-192.168.100.5}"   # rs3labsrv9, rswap-server
# Hermit debugfs flags after setup-all.sh (default-config.sh + set-swapin.sh; run.sh changes
# thp_swapin / thp_swapin_keep_swap per config during a campaign). The N ones are boot defaults
# that nothing sets: also the campaign dec24 state. This Hermit has no swap_thread/prefetch_thread.
HERMIT_FLAGS="vaddr_swapout=Y batch_swapout=Y bypass_swapcache=Y speculative_io=Y speculative_lock=N
              batch_tlb=N batch_io=N batch_account=N lazy_poll=N apt_reclaim=N
              thp_swapin=Y thp_swapin_keep_swap=N sthd_cnt=16 reclaim_mode=0"

BACKEND=rdma
while [[ $# -gt 0 ]]; do
    case $1 in
        --dram) BACKEND=dram; shift ;;
        -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)"; exit 1 ;;
    esac
done
DISK="hermit$BACKEND"

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO/hermit/linux-5.14-rc5"
USER_HOME="$(getent passwd "${SUDO_USER:-$USER}" | cut -d: -f6)"
BUILD="${BUILD:-$USER_HOME/hermit-build}"
HMT=/sys/kernel/debug/hermit
THP=/sys/kernel/mm/transparent_hugepage

# ------------------------------------------------------------------ output helpers
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
PASSED=0; FAILED=0; WARNED=0
pass()   { echo -e "  [${GREEN}PASS${NC}] $1"; PASSED=$((PASSED + 1)); }
fail()   { echo -e "  [${RED}FAIL${NC}] $1"; FAILED=$((FAILED + 1)); }
warn()   { echo -e "  [${YELLOW}WARN${NC}] $1"; WARNED=$((WARNED + 1)); }
info()   { echo -e "  [${BLUE}INFO${NC}] $1"; }
header() { echo -e "\n${BOLD}=== $1 ===${NC}"; }
rd()     { cat "$1" 2>/dev/null || echo "n/a"; }
picked() { sed -n 's/.*\[\(.*\)\].*/\1/p' "$1" 2>/dev/null; }
# "0-3,8" -> "0,1,2,3,8": compare CPU lists whatever their spelling
cpus()   { tr ',' '\n' <<<"$1" | awk -F- 'NF == 2 { for (i = $1; i <= $2; i++) print i; next } $1 != "" { print $1 }' | sort -n | paste -sd,; }
# hex affinity mask ("ffff,0000ffff") -> CPU list
mask_cpus() { python3 -c 'import sys; m = int(sys.argv[1].replace(",", ""), 16); print(",".join(str(i) for i in range(m.bit_length()) if m >> i & 1))' "$1"; }

if [[ $EUID -ne 0 ]]; then
    echo -e "${RED}Run as root (debugfs and cgroup files are root-only): sudo $0${NC}"; exit 1
fi
echo -e "${BOLD}Verifying rs3labsrv10 for the Hermit experiments (backend: $BACKEND)${NC}"

# ================================================================== 1. kernel
header "1. Kernel"
CMDLINE="$(cat /proc/cmdline)"
if [[ "$(uname -r)" == "$KVER" ]]; then pass "running $KVER ($(uname -v))"
else fail "running $(uname -r), expected $KVER: grub-reboot into 'Hermit 5.14'"; fi

COMPILE_H="$BUILD/include/generated/compile.h"
if [[ -f "$COMPILE_H" ]]; then
    BUILT="$(sed -n 's/^#define UTS_VERSION "\(.*\)"/\1/p' "$COMPILE_H")"
    if [[ "$BUILT" == "$(uname -v)" ]]; then pass "running kernel is the build in $BUILD"
    else warn "running kernel ($(uname -v)) is not the build in $BUILD ($BUILT): reinstall or reboot"; fi
else
    warn "$COMPILE_H missing: cannot tie the running kernel to a build"
fi

# The Dec 22 kernel wrote out of bounds above 400 GB physical; the bounds patch fixes it.
if patch -p1 -R --dry-run -s -f -d "$SRC" < "$REPO/hermit/patches/hermit-page-vaddrs-bounds.patch" >/dev/null 2>&1; then
    pass "page-vaddrs bounds patch is in the source tree (no mem= limit needed)"
elif [[ "$CMDLINE" =~ (^| )mem=([0-9]+)G ]] && (( BASH_REMATCH[2] <= 400 )); then
    warn "bounds patch not in $SRC, but mem=${BASH_REMATCH[2]}G keeps Hermit below 400 GB"
else
    fail "bounds patch not in $SRC and no mem=<=400G: Hermit corrupts memory above 400 GB (apply-patches.sh, rebuild)"
fi

TAINT="$(rd /proc/sys/kernel/tainted)"
if (( TAINT & 128 )); then fail "kernel oopsed since boot (taint $TAINT has D): results are suspect, reboot"
elif (( TAINT & 16384 )); then warn "soft lockup since boot (taint $TAINT has L)"
else pass "no oops or soft lockup since boot (taint $TAINT; O/E bits come from rswap-client)"; fi
OOPS="$(dmesg 2>/dev/null | grep -cE 'Oops|BUG:|soft lockup|ghes_notify_nmi|Call Trace')"
(( OOPS == 0 )) && pass "dmesg: no Oops/BUG/lockup/GHES lines" || warn "dmesg has $OOPS Oops/BUG/lockup/GHES lines: dmesg | grep -E 'Oops|BUG:|lockup|ghes'"

CLK="$(rd /sys/devices/system/clocksource/clocksource0/current_clocksource)"
[[ "$CLK" == tsc ]] && pass "clocksource tsc" || fail "clocksource $CLK (hpet costs ~26% of swap-in time): boot with tsc=reliable"

# ================================================================== 2. platform health
header "2. Platform health"
info "CPU: $(lscpu | sed -n 's/^Model name:[[:space:]]*//p'), online $(rd /sys/devices/system/cpu/online)"
LOOP_MS="$(python3 -c 'import time
t = time.time(); s = 0
for i in range(1000000): s += i
print(round((time.time() - t) * 1000))')"
if (( LOOP_MS <= 200 )); then pass "speed check: 1M-iteration Python loop in ${LOOP_MS} ms (healthy ~80-130)"
else fail "speed check: ${LOOP_MS} ms (healthy ~80-130): SMI storm? check the BMC health log for PC-0046, cold power cycle"; fi

NCXL="$(lspci 2>/dev/null | grep -c 'CXA-4F1W')"
if (( NCXL == CXL_CARDS )); then pass "$NCXL/$CXL_CARDS CXL cards enumerated"
else warn "$NCXL/$CXL_CARDS CXL cards enumerated: on Dec 24 a missing card came with the SMI storm; a cold power cycle brought it back"; fi
info "NUMA: $(for n in /sys/devices/system/node/node[0-9]*; do printf '%s=%s ' "${n##*/}" "$(rd "$n/cpulist")"; done)"
info "memory: $(free -g | awk '/^Mem:/ {print $2 " GB total, " $7 " GB available"}')"

# ================================================================== 3. boot parameters
header "3. Boot parameters"
info "/proc/cmdline: $CMDLINE"
for p in $BOOT_PARAMS; do
    if [[ " $CMDLINE " == *" $p "* ]]; then pass "$p"
    else fail "missing $p (boot the 'Hermit 5.14' entry from /etc/grub.d/41_hermit)"; fi
done
N0="$(rd /sys/devices/system/node/node0/cpulist)"
[[ "$(cpus "$N0")" == "$(cpus "$BENCH_CPUS")" ]] && pass "NUMA node 0 = $BENCH_CPUS" \
    || fail "NUMA node 0 is $N0, expected $BENCH_CPUS: fix BENCH_CPUS/HK_CPUS and the boot entry"

# ================================================================== 4. CPU frequency and SMT
header "4. CPU frequency and SMT"
SMT="$(rd /sys/devices/system/cpu/smt/control)"
[[ "$SMT" == off || "$SMT" == forceoff || "$SMT" == notsupported ]] && pass "SMT $SMT" || fail "SMT $SMT (sudo bash/disable-smt.sh)"
GOVS="$(cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor 2>/dev/null | sort | uniq -c | awk '{printf "%s(x%s) ", $2, $1}')"
[[ "$GOVS" == "performance(x"* && "$GOVS" != *" "*"("* ]] && pass "governor $GOVS" || fail "governor $GOVS (sudo bash/set-cpu-preference.sh)"
if [[ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]]; then
    [[ "$(rd /sys/devices/system/cpu/intel_pstate/no_turbo)" == 1 ]] && pass "turbo off (intel_pstate no_turbo=1)" || fail "turbo on (sudo bash/set-cpu-preference.sh)"
elif [[ -f /sys/devices/system/cpu/cpufreq/boost ]]; then
    [[ "$(rd /sys/devices/system/cpu/cpufreq/boost)" == 0 ]] && pass "turbo off ($(rd /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver) boost=0)" || fail "turbo on: cpufreq/boost=1 (sudo bash/set-cpu-preference.sh)"
else
    warn "no turbo control file: check the BIOS"
fi

# ================================================================== 5. interrupts
header "5. Interrupts"
systemctl is-active --quiet irqbalance && fail "irqbalance is running: it moves IRQs back onto $BENCH_CPUS (sudo bash/disable-cpu-irq.sh)" \
                                        || pass "irqbalance not running"
DEF="$(mask_cpus "$(rd /proc/irq/default_smp_affinity)")"
[[ "$DEF" == "$(cpus "$HK_CPUS")" ]] && pass "default IRQ affinity = $HK_CPUS" \
    || fail "default IRQ affinity = $DEF, expected $HK_CPUS (sudo bash/disable-cpu-irq.sh)"
ON_BENCH=0
for f in /proc/irq/[0-9]*/effective_affinity_list; do
    [[ -n "$(comm -12 <(cpus "$(rd "$f")" | tr ',' '\n' | sort) <(cpus "$BENCH_CPUS" | tr ',' '\n' | sort))" ]] && ON_BENCH=$((ON_BENCH + 1))
done
info "$ON_BENCH IRQs still land on $BENCH_CPUS (managed per-queue IRQs such as mlx5/nvme cannot be moved)"

# ================================================================== 6. cgroup
header "6. hermit cgroup"
grep -q '^cgroup2 /sys/fs/cgroup ' /proc/mounts && pass "cgroup v2 at /sys/fs/cgroup" || fail "cgroup v2 not mounted at /sys/fs/cgroup"
for c in cpuset memory; do
    grep -qw "$c" /sys/fs/cgroup/cgroup.subtree_control && pass "$c controller delegated" || fail "$c not in cgroup.subtree_control (sudo bash/setup-cgroup.sh)"
done
if [[ -d "$CGROUP" ]]; then
    [[ "$(cpus "$(rd "$CGROUP/cpuset.cpus")")" == "$(cpus "$BENCH_CPUS")" ]] && pass "$CGROUP cpus = $BENCH_CPUS" || fail "$CGROUP cpus = $(rd "$CGROUP/cpuset.cpus"), expected $BENCH_CPUS"
    [[ "$(rd "$CGROUP/cpuset.mems")" == 0 ]] && pass "$CGROUP mems = 0" || fail "$CGROUP mems = $(rd "$CGROUP/cpuset.mems"), expected 0"
    PART="$(rd "$CGROUP/cpuset.cpus.partition")"
    [[ "$PART" == root || "$PART" == isolated ]] && pass "partition $PART" || fail "partition '$PART', expected root (5.14) or isolated"
    info "memory.max=$(rd "$CGROUP/memory.max") memory.high=$(rd "$CGROUP/memory.high") (the harness sets the limit per run)"
else
    fail "$CGROUP missing (sudo bash/setup-cgroup.sh)"
fi

# ================================================================== 7. THP and khugepaged
header "7. THP and khugepaged (baseline; run.sh changes them per config)"
[[ "$(picked $THP/enabled)" == madvise ]] && pass "THP enabled = madvise" || warn "THP enabled = $(picked $THP/enabled), baseline is madvise"
[[ "$(rd $THP/khugepaged/defrag)" == 0 ]] && pass "khugepaged defrag 0" || warn "khugepaged defrag $(rd $THP/khugepaged/defrag) (sudo bash/manage-khugepaged.sh disable --thp-mode madvise)"
[[ "$(rd $THP/khugepaged/max_ptes_swap)" == 0 ]] && pass "khugepaged max_ptes_swap 0" || warn "khugepaged max_ptes_swap $(rd $THP/khugepaged/max_ptes_swap), baseline 0"
SLEEP="$(rd $THP/khugepaged/scan_sleep_millisecs)"
[[ "$SLEEP" =~ ^[0-9]+$ ]] && (( SLEEP >= 86400000 )) && pass "khugepaged asleep (scan every ${SLEEP} ms)" \
    || warn "khugepaged scans every ${SLEEP} ms: it collapses pages behind the benchmark's back (baseline 604800000)"

# ================================================================== 8. Hermit
header "8. Hermit flags"
if [[ -d "$HMT" ]]; then
    for kv in $HERMIT_FLAGS; do
        k="${kv%%=*}"; want="${kv#*=}"
        if [[ ! -e "$HMT/$k" ]]; then fail "$HMT/$k missing (patch not built in?)"; continue; fi
        got="$(rd "$HMT/$k")"
        [[ "$got" == "$want" ]] && pass "$k = $got" || fail "$k = $got, expected $want (sudo bash/setup-all.sh)"
    done
    [[ "$(rd $HMT/thp_swapin)" == Y && "$(rd $HMT/speculative_lock)" == Y ]] && fail "speculative_lock=Y silently disables THP swap-in"
else
    fail "$HMT missing (debugfs not mounted, or not a Hermit kernel)"
fi

# ================================================================== 9. swap backend
header "9. Swap ($BACKEND backend, /dev/$DISK)"
grep -q '^rswap_client ' /proc/modules && pass "rswap_client loaded" || fail "rswap_client not loaded (sudo bash/setup-all.sh$([[ $BACKEND == dram ]] && echo ' dram'))"
[[ -d "/sys/block/$DISK" ]] && pass "/dev/$DISK registered (module built for $BACKEND)" \
    || fail "/sys/block/$DISK missing: module not loaded, or built for the other backend"
ACTIVE="$(awk 'NR > 1 {print $1}' /proc/swaps | paste -sd' ')"
if [[ "$ACTIVE" == "/dev/$DISK" ]]; then
    read -r SIZE USED < <(awk -v d="/dev/$DISK" '$1 == d {print $3, $4}' /proc/swaps)
    pass "only /dev/$DISK is active swap"
    (( SIZE >= SWAP_GB * 1048576 - 4 )) && pass "swap size $((SIZE / 1048576)) GB" || fail "swap size ${SIZE} kB, expected ${SWAP_GB} GB"
    (( USED < 1048576 )) && pass "swap used ${USED} kB" || warn "${USED} kB already in swap from an earlier run"
else
    fail "active swap: '${ACTIVE:-none}', expected only /dev/$DISK (/swap.img must be off)"
fi

# ================================================================== 10. RDMA link
if [[ $BACKEND == rdma ]]; then
    header "10. RDMA link to the memory server"
    P="/sys/class/infiniband/$IB_DEV/ports/1"
    [[ "$(rd $P/state)" == *ACTIVE* ]] && pass "$IB_DEV port ACTIVE" || fail "$IB_DEV port $(rd $P/state) (sudo bash/setup-all.sh redoes the IB setup)"
    [[ "$(rd $P/rate)" == "200 Gb/sec"* ]] && pass "$IB_DEV rate $(rd $P/rate)" \
        || fail "$IB_DEV rate $(rd $P/rate), expected 200 Gb/sec (HDR cap: OpenSM 3.3 cannot bring up NDR)"
    ip -br addr show "$IB_IF" 2>/dev/null | grep -q " $LOCAL_IP/" && pass "$IB_IF has $LOCAL_IP" || fail "$IB_IF has no $LOCAL_IP"
    ping -c2 -W1 "$MEM_SERVER_IP" >/dev/null 2>&1 && pass "memory server $MEM_SERVER_IP answers" || fail "memory server $MEM_SERVER_IP does not answer over IB"
    info "rswap-server on srv9 must be started fresh with $(lscpu -p=CPU -b | grep -vc '^#') host CPUs (online CPUs here)"
fi

# ================================================================== 11. tools
header "11. Benchmark tools"
PV="$(perf --version 2>/dev/null)"
[[ "$PV" == *5.14* ]] && pass "$PV" || fail "perf '$PV': need the 5.14 build (Ubuntu's perf does not cover this kernel)"
# Same events as the harness: named if perf knows this CPU, else the raw Sapphire Rapids codes
# (perf 5.14's tables stop at Ice Lake; DTLB_LOAD_MISSES.WALK_COMPLETED = event 0x12 umask 0xe).
if perf stat -a -e dtlb_load_misses.walk_completed -- sleep 0.1 >/dev/null 2>&1; then
    pass "perf reads dTLB walk counters (named events)"
elif perf stat -a -e cpu/event=0x12,umask=0xe,name=dtlb_load_walks/ -- sleep 0.1 >/dev/null 2>&1; then
    pass "perf reads dTLB walk counters (raw Sapphire Rapids codes, as the harness uses)"
else
    warn "perf cannot read dTLB walk counters (named or raw): the harness will stop unless PERF=0"
fi
for b in bfs pr; do
    [[ -x "$REPO/benchmark/gapbs/suite/$b" ]] && pass "GAPBS $b built" || fail "GAPBS $b missing (make -C benchmark/gapbs/suite)"
done
FREE_GB="$(df -BG --output=avail "$USER_HOME" | tail -n1 | tr -dc 0-9)"
(( FREE_GB >= 20 )) && pass "$FREE_GB GB free in $USER_HOME" || warn "only $FREE_GB GB free in $USER_HOME (a campaign writes ~1 GB of results, a kernel build ~3 GB)"

# ================================================================== summary
echo -e "\n${BOLD}Summary:${NC} ${GREEN}$PASSED passed${NC}, ${RED}$FAILED failed${NC}, ${YELLOW}$WARNED warnings${NC}"
if (( FAILED == 0 )); then echo -e "${GREEN}${BOLD}Ready.${NC}"; exit 0
else echo -e "${RED}${BOLD}Not ready: fix the FAIL lines above.${NC}"; exit 1; fi
