#!/usr/bin/env bash
# Everything rs3labsrv10 needs after each boot into Hermit, then a full check.
#
#   sudo bash/setup-all.sh          RDMA swap (/dev/hermitrdma, memory server rs3labsrv9)
#   sudo bash/setup-all.sh dram     local DRAM swap (/dev/hermitdram, no memory server)
#
# Boot first:  sudo grub-reboot 'Hermit 5.14' && sudo reboot   (entry: hermit/grub/41_hermit)
# RDMA: restart rswap-server on srv9 BEFORE this script loads the module (it asks).
# Safe to rerun: steps that are already done are skipped.
set -euo pipefail

BACKEND=rdma
case "${1:-}" in
    "") ;;
    dram|--dram) BACKEND=dram ;;
    rdma|--rdma) ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "Unknown argument '$1' (expected: dram)" >&2; exit 1 ;;
esac
[[ $EUID -eq 0 ]] || { echo "Error: run as root: sudo $0 ${1:-}" >&2; exit 1; }

# rs3labsrv10 RDMA: the CX-7 (mlx5_1) runs NDR, which OpenSM 3.3 cannot bring up, so cap it to HDR.
IB_DEV=mlx5_1; IB_IF=ibs5; LOCAL_IP=192.168.100.6; MEM_SERVER_IP=192.168.100.5
OPENSM_UNIT="opensm@0xa088c20300aae29f"      # the SM for this cable runs on srv10 itself

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd -- "$HERE/.." && pwd)"
CLIENT="$REPO/hermit/remoteswap/client"
OWNER="${SUDO_USER:-root}"
OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
DISK="hermit$BACKEND"
step() { echo; echo "=== $* ==="; }
die()  { echo "ERROR: $*" >&2; exit 1; }

[[ "$(uname -r)" == *-hermit ]] || die "not running Hermit ($(uname -r)): sudo grub-reboot 'Hermit 5.14' && sudo reboot"
cd "$HERE"

# ------------------------------------------------------------------ CPUs, IRQs, cgroup, THP
step "CPUs: SMT off, performance governor, no turbo"
./disable-smt.sh
./set-cpu-preference.sh
step "IRQs to housekeeping CPUs"
./disable-cpu-irq.sh
step "THP madvise, khugepaged asleep"
./manage-khugepaged.sh disable --thp-mode madvise >/dev/null
echo "THP $(cat /sys/kernel/mm/transparent_hugepage/enabled), khugepaged scan every $(cat /sys/kernel/mm/transparent_hugepage/khugepaged/scan_sleep_millisecs) ms"
step "hermit cgroup"
./setup-cgroup.sh

# ------------------------------------------------------------------ Hermit flags (reset at every boot)
step "Hermit flags"
bash "$REPO/hermit/default-config.sh"     # async reclaim, batching, bypass swap cache, 16 reclaim threads
./set-swapin.sh                           # thp_swapin=Y, speculative_lock=N (Y silently disables THP swap-in)
echo N > /sys/kernel/debug/hermit/thp_swapin_keep_swap
for f in vaddr_swapout batch_swapout bypass_swapcache speculative_io speculative_lock batch_tlb batch_io \
         batch_account lazy_poll apt_reclaim thp_swapin thp_swapin_keep_swap sthd_cnt reclaim_mode; do
    printf '%s=%s ' "$f" "$(cat /sys/kernel/debug/hermit/$f)"
done; echo

# ------------------------------------------------------------------ InfiniBand (RDMA only, lost at reboot)
ib_ready() {
    [[ "$(cat /sys/class/infiniband/$IB_DEV/ports/1/state)" == *ACTIVE* ]] &&
    ip -br addr show "$IB_IF" | grep -q " $LOCAL_IP/"
}
wait_for() {   # wait_for <seconds> <what> <command...>
    local t="$1" what="$2"; shift 2
    for ((i = 0; i < t; i++)); do "$@" && return 0; sleep 1; done
    die "timed out after ${t}s waiting for $what"
}
if [[ $BACKEND == rdma ]]; then
    step "InfiniBand $IB_DEV / $IB_IF"
    if ib_ready; then
        echo "already up: $(cat /sys/class/infiniband/$IB_DEV/ports/1/rate), $LOCAL_IP on $IB_IF"
    else
        ibportstate -C "$IB_DEV" -D 0 1 espeed 7 >/dev/null     # HDR cap
        ibportstate -C "$IB_DEV" -D 0 1 reset >/dev/null
        sleep 10
        systemctl restart "$OPENSM_UNIT"
        wait_for 90 "$IB_DEV ACTIVE" grep -q ACTIVE "/sys/class/infiniband/$IB_DEV/ports/1/state"
        ip -br addr show "$IB_IF" | grep -q " $LOCAL_IP/" || ip addr add "$LOCAL_IP/24" dev "$IB_IF"
        wait_for 30 "$IB_IF up" bash -c "ip -br link show $IB_IF | grep -qw UP"
        echo "up: $(cat /sys/class/infiniband/$IB_DEV/ports/1/rate), $LOCAL_IP on $IB_IF"
    fi
    wait_for 30 "memory server $MEM_SERVER_IP to answer" ping -c1 -W1 "$MEM_SERVER_IP" >/dev/null
    echo "memory server $MEM_SERVER_IP answers"
fi

# ------------------------------------------------------------------ rswap-client
step "rswap-client ($BACKEND backend, /dev/$DISK)"
KO="$CLIENT/rswap-client.ko"
KBUILD="/lib/modules/$(uname -r)/build"
# Rebuild when the module is missing, built for the other backend, or older than the kernel.
if [[ ! -f "$KO" ]] || ! grep -aq "$DISK" "$KO" ||
   [[ "$(modinfo -F vermagic "$KO" | awk '{print $1}')" != "$(uname -r)" || "$KBUILD/Module.symvers" -nt "$KO" ]]; then
    MAKE_BACKEND="$([[ $BACKEND == rdma ]] && echo RDMA_BLK || echo DRAM_BLK)"
    echo "building BACKEND=$MAKE_BACKEND as $OWNER against $KBUILD"
    # Empty stand-in for MLNX_OFED: modpost then uses the kernel's own ib_core/rdma_cm symbols.
    sudo -u "$OWNER" bash -c "mkdir -p '$OWNER_HOME/ofa-none/include' && touch '$OWNER_HOME/ofa-none/Module.symvers' &&
        cd '$CLIENT' &&
        make CC=gcc-11 HOSTCC=gcc-11 clean OFA_DIR='$OWNER_HOME/ofa-none' KDIR='$KBUILD' >/dev/null &&
        make CC=gcc-11 HOSTCC=gcc-11 BACKEND=$MAKE_BACKEND OFA_DIR='$OWNER_HOME/ofa-none' KDIR='$KBUILD' >/dev/null"
    grep -aq "$DISK" "$KO" || die "built $KO does not register $DISK"
fi

if grep -q '^rswap_client ' /proc/modules; then
    if [[ -d "/sys/block/$DISK" ]] && grep -q "^/dev/$DISK " /proc/swaps; then
        echo "already loaded with /dev/$DISK active: keeping it"
    else
        echo "loaded for the other backend (or without swap): unloading"
        "$CLIENT/script.sh" uninstall
    fi
fi
if ! grep -q '^rswap_client ' /proc/modules; then
    if [[ $BACKEND == rdma ]]; then
        CPUS="$(lscpu -p=CPU -b | grep -vc '^#')"
        echo "On srv9, (re)start rswap-server fresh now:  ./rswap-server $MEM_SERVER_IP 9400 48 $CPUS"
        echo "(a server that already served a client rejects the next one: insmod 'Operation not permitted')"
        if [[ -t 0 ]]; then read -r -p "Press Enter once it is listening... " _; fi
    fi
    DISK_NAME="$DISK" "$CLIENT/script.sh" install      # also turns /swap.img off
fi

# ------------------------------------------------------------------ check
step "Verification"
VERIFY_ARGS=(); [[ $BACKEND == dram ]] && VERIFY_ARGS=(--dram)
./verify-environment-setup.sh "${VERIFY_ARGS[@]}"
