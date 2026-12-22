#!/usr/bin/env bash
# Set up the CloudLab compute node ("host") for the THP/Hermit experiments.
#
#   cloudlab/setup-host.sh kernel [hermit-kernel.tar.gz | kernel-dir]   (no arg: tree already in the repo)
#       build + install the Hermit kernel, arm it for ONE boot, then: sudo reboot
#   cloudlab/setup-host.sh after-boot
#       check we booted Hermit, make it the default, build rswap-client (RDMA_BLK),
#       GAPBS and the exp benchmarks, print what the memory node needs.
#   cloudlab/setup-host.sh snapshot-prep
#       before "Create Disk Image": park the kernel build dir + source on the root disk.
#   cloudlab/setup-host.sh restore
#       on a node booted from that image: put them back under /mydata, then run after-boot.
#   cloudlab/setup-host.sh layout
#       just print the CPU/NUMA layout checks.
#
# Run from the repo clone (expected at /mydata/THP-project). Uses sudo where needed.
set -Eeuo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO/hermit/linux-5.14-rc5"            # bash/run-gapbs*.sh expect the tree here
BUILD="${BUILD:-/mydata/hermit-build}"
KCC="gcc-11"    # Linux 5.14 does not build with newer GCC (12+: -Werror in objtool; 15: C23 bool/false)
KMAKE=(make CC="$KCC" HOSTCC="$KCC")
NO_OFA="/mydata/ofa-none"                     # empty stand-in for MLNX_OFED (see build_rswap)
KVER="5.14.0-rc5-hermit"
GRUB_ENTRY="Advanced options for Ubuntu>Ubuntu, with Linux ${KVER}"
# Benchmarks get every CPU of NUMA node 0 (0-47 on rs3labsrv10); IRQs, helpers and Hermit's
# swap threads (highest CPU numbers) use the rest. bash/setup-cgroup.sh and
# bash/disable-cpu-irq.sh read the same node-0 list.
BENCH_CPUS="$(cat /sys/devices/system/node/node0/cpulist)"
NOHZ_CPUS="$BENCH_CPUS"

die() { echo "ERROR: $*" >&2; exit 1; }
step() { echo; echo "=== $* ==="; }

phys_cores() { lscpu -p=CORE,SOCKET | grep -v '^#' | sort -u | wc -l; }
# Online CPUs = what rswap-server must be given. NOT `nproc`: that is the calling shell's allowed set,
# which shrinks once the 'hermit' cgroup partition takes the node-0 CPUs away from the rest.
online_cpus() { lscpu -p=CPU -b | grep -vc '^#'; }
# Online CPUs outside NUMA node 0, as a range list (48-95).
housekeeping_cpus() {
    lscpu -p=CPU,NODE -b | awk -F, '!/^#/ && $2 != 0 {print $1}' | sort -n |
        awk 'NR==1 {s=p=$1; next} $1==p+1 {p=$1; next} {o=o (s==p ? s : s"-"p) ","; s=p=$1}
             END {if (NR) print o (s==p ? s : s"-"p)}'
}

layout() {
    step "CPU / NUMA layout"
    lscpu | grep -E 'Model name|Socket|Core\(s\) per|Thread\(s\) per|NUMA node[0-9]* CPU'
    echo "physical cores: $(phys_cores), online CPUs: $(online_cpus)"
    # Benchmarks (hermit cgroup, nohz_full) run on NUMA node 0; IRQs and helpers on the other CPUs.
    local hk; hk=$(housekeeping_cpus)
    echo "benchmark CPUs (node 0, nohz_full): ${BENCH_CPUS} | IRQ/housekeeping CPUs: ${hk:-none}"
    [[ -n "$hk" ]] || echo "WARNING: only one NUMA node: no CPU left for IRQs, helpers and Hermit's swap threads."
    [[ "$BENCH_CPUS" == 0-* ]] ||
        echo "WARNING: node 0 is not a 0-N range (${BENCH_CPUS}): harnesses pin threads to CPUs 0..threads-1."
}

get_tree() {
    local from="$1"
    step "Kernel source -> $SRC"
    if [[ -f "$SRC/Makefile" ]]; then
        echo "already present, keeping it"
    elif [[ -d "$from" ]]; then
        rsync -a --exclude '*.o' --exclude '*.ko' --exclude '*.cmd' "$from"/ "$SRC"/
    elif [[ -f "$from" ]]; then
        mkdir -p "$SRC"
        # Accept a tarball whose top directory is linux-5.14-rc5/ or that holds the files directly.
        if tar -tzf "$from" | head -1 | grep -q '^linux-5.14-rc5/'; then
            tar -xzf "$from" -C "$(dirname "$SRC")"
        else
            tar -xzf "$from" -C "$SRC"
        fi
    else
        die "give the Hermit kernel tree: a .tar.gz or a directory (see cloudlab/README.md)"
    fi
    [[ -f "$SRC/mm/khugepaged.c" && -f "$SRC/config" ]] || die "$SRC does not look like the Hermit tree (no mm/khugepaged.c or config)"
    "$REPO/hermit/patches/apply-patches.sh" "$SRC"
    grep -q hermit_thp_swapin "$SRC/mm/khugepaged.c" || die "THP swap-in patch missing after apply-patches.sh"
}

# Kernel options for the NICs/disks this node actually uses. The Hermit config comes from
# rs3labsrv4, where the Mellanox DKMS (OFED) modules provide the Ethernet side of mlx5; here we
# use the in-tree drivers, so MLX5_CORE_EN must be on or the node has no network after reboot.
config_kernel() {
    step "Kernel config in $BUILD"
    mkdir -p "$BUILD"
    [[ -f "$BUILD/.config" ]] || cp "$SRC/config" "$BUILD/.config"
    local sc="$SRC/scripts/config --file $BUILD/.config"
    $sc --set-str SYSTEM_TRUSTED_KEYS "" --set-str SYSTEM_REVOCATION_KEYS "" \
        --disable DEBUG_INFO_BTF --disable DEBUG_INFO \
        --module MLX5_CORE --enable MLX5_CORE_EN --module MLX5_INFINIBAND \
        --module INFINIBAND --enable INFINIBAND_ADDR_TRANS \
        --module BLK_DEV_NVME
    # Every NIC / storage driver the stock CloudLab kernel is using right now.
    local drv opt
    for drv in $(for d in /sys/class/net/*/device/driver /sys/block/*/device/driver /sys/block/*/device/device/driver; do
                     [[ -e "$d" ]] && basename "$(readlink -f "$d")"; done | sort -u); do
        case "$drv" in
            mlx5_core) opt="MLX5_CORE" ;;  mlx4_core) opt="MLX4_EN" ;;
            ice) opt="ICE" ;;  i40e) opt="I40E" ;;  ixgbe) opt="IXGBE" ;;  igb) opt="IGB" ;;
            bnxt_en) opt="BNXT" ;;  tg3) opt="TIGON3" ;;  nvme) opt="BLK_DEV_NVME" ;;
            megaraid_sas) opt="MEGARAID_SAS" ;;  ahci) opt="SATA_AHCI" ;;  mpt3sas) opt="SCSI_MPT3SAS" ;;
            *) echo "NOTE: driver '$drv' in use, not mapped: check CONFIG for it by hand"; continue ;;
        esac
        echo "driver $drv -> CONFIG_$opt=m"
        $sc --module "$opt"
    done
    "${KMAKE[@]}" -C "$SRC" O="$BUILD" olddefconfig >/dev/null
    local need
    for need in MLX5_CORE MLX5_CORE_EN MLX5_INFINIBAND INFINIBAND BLK_DEV_NVME TRANSPARENT_HUGEPAGE; do
        grep -qE "^CONFIG_${need}=(y|m)" "$BUILD/.config" || die "CONFIG_${need} is not enabled after olddefconfig"
    done
    echo "config OK"
}

set_cpu_freq() {
    # Hermit converts cycles to time with RMGRID_CPU_FREQ (base MHz). rs3labsrv4 value is 2100.
    local mhz f="$SRC/include/linux/adc_macros.h"
    # The kernel measures time with rdtsc, so this must be the TSC rate. Intel model names carry
    # "@ 2.10GHz"; AMD ones do not, so read what the boot log detected first.
    mhz=$(dmesg 2>/dev/null | sed -n 's/.*tsc: Detected \([0-9]*\)\.[0-9]* MHz processor.*/\1/p' | head -1)
    [[ -n "$mhz" ]] || mhz=$(lscpu | sed -n 's/.*@ *\([0-9.]*\)GHz.*/\1/p' | head -1 | awk '{printf "%d", $1*1000}')
    [[ -n "$mhz" && "$mhz" -gt 0 ]] || { echo "WARNING: base frequency not found; RMGRID_CPU_FREQ left as is"; return; }
    sed -i "s/^#define RMGRID_CPU_FREQ [0-9]*/#define RMGRID_CPU_FREQ ${mhz}/" "$f"
    grep -n RMGRID_CPU_FREQ "$f"
}

set_grub() {
    step "GRUB: boot params, keep stock kernel as the safe default"
    local params="transparent_hugepage=madvise nosmt nohz_full=${NOHZ_CPUS} rcu_nocbs=${NOHZ_CPUS} irqaffinity=$(housekeeping_cpus) mitigations=off"
    # grub.d files are read after /etc/default/grub, so this wins over image defaults; CloudLab's own
    # console settings in GRUB_CMDLINE_LINUX are kept (we append).
    sudo mkdir -p /etc/default/grub.d
    printf 'GRUB_DEFAULT=saved\nGRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX %s"\n' "$params" |
        sudo tee /etc/default/grub.d/99-hermit.cfg >/dev/null
    sudo update-grub
    grep -qF "Ubuntu, with Linux ${KVER}'" /boot/grub/grub.cfg || die "no GRUB entry for ${KVER}"
    sudo grub-set-default 0                 # power-cycle from the CloudLab page = stock kernel
    sudo grub-reboot "$GRUB_ENTRY"          # next reboot only = Hermit
    echo "Boot params: $params"
}

cmd_kernel() {
    # No argument: the tree is already in the repo copy (whole THP-project directory brought over).
    [[ $# -ge 1 || -f "$SRC/Makefile" ]] || die "usage: $0 kernel [hermit-kernel.tar.gz | dir]  (none needed if $SRC exists)"
    layout
    command -v "$KCC" >/dev/null || die "$KCC not found: sudo apt install $KCC"
    get_tree "${1:-}"
    set_cpu_freq
    config_kernel
    step "Build ($(nproc) jobs)"
    "${KMAKE[@]}" -C "$SRC" O="$BUILD" -j"$(nproc)" LOCALVERSION=-hermit
    step "Install"
    df -h /boot / | sed 1d
    sudo "${KMAKE[@]}" -C "$SRC" O="$BUILD" -j"$(nproc)" INSTALL_MOD_STRIP=1 modules_install LOCALVERSION=-hermit
    sudo "${KMAKE[@]}" -C "$SRC" O="$BUILD" install LOCALVERSION=-hermit
    set_grub
    echo
    echo "Done. Now: sudo reboot   (comes back in a few minutes)."
    echo "If it never comes back: on the CloudLab experiment page, node 'host' -> Power cycle."
    echo "That boots the stock kernel again (Hermit was armed for one boot only)."
}

build_rswap() {
    step "rswap-client, BACKEND=RDMA_BLK (in-tree RDMA, no MLNX_OFED)"
    # The Makefile points at /usr/src/ofa_kernel/default; modpost aborts if its Module.symvers is
    # missing. An empty stand-in makes it use the kernel's own ib_core/rdma_cm symbols.
    # Create only if missing: the dir may be root-owned from an earlier sudo run.
    [[ -f "$NO_OFA/Module.symvers" ]] || { mkdir -p "$NO_OFA/include" && : > "$NO_OFA/Module.symvers"; }
    # cd, not `make -C`: the Makefile builds M=$(PWD), which is the caller's directory under -C.
    ( cd "$REPO/hermit/remoteswap/client" &&
      { "${KMAKE[@]}" clean OFA_DIR="$NO_OFA" >/dev/null || true; } &&
      "${KMAKE[@]}" BACKEND=RDMA_BLK OFA_DIR="$NO_OFA" )
    ls -l "$REPO/hermit/remoteswap/client/rswap-client.ko"
    if [[ -f "$REPO/hermit/remoteswap/client/tests/thp_swap_test.c" ]]; then
        gcc -O2 -o "$REPO/hermit/remoteswap/client/thp_swap_test" "$REPO/hermit/remoteswap/client/tests/thp_swap_test.c" || true
    fi
}

cmd_after_boot() {
    step "Running kernel"
    uname -r -v
    [[ "$(uname -r)" == "$KVER" ]] || die "not running ${KVER}: reboot into it first (setup-host.sh kernel arms it)"
    cat /proc/cmdline
    sudo grub-set-default "$GRUB_ENTRY"     # it booted, so make it the default from now on
    sudo dmesg --level=emerg,alert,crit,err | tail -n 20 || true
    sudo modprobe mlx5_core; sudo modprobe mlx5_ib; sudo modprobe rdma_cm   # separate calls, see memory notes
    step "RDMA devices"
    ibv_devices || true
    ip -br addr | grep 192.168.100 || echo "WARNING: no 192.168.100.x address: the experiment NIC driver is missing"
    layout
    build_rswap
    step "GAPBS + benchmarks"
    make -C "$REPO/benchmark/gapbs/suite" -j"$(nproc)"
    # hugemix shim for run-gapbs-mixed.sh (rebuilt: the committed .so is from another machine)
    g++ -std=c++11 -O2 -shared -fPIC -o "$REPO/benchmark/gapbs/hugemix/libhugemix.so" \
        "$REPO/benchmark/gapbs/hugemix/hugemix.cc" -pthread || echo "WARNING: hugemix build failed"
    for d in "$REPO"/benchmark/exp*/src; do make -C "$d" || echo "WARNING: build failed in $d"; done
    step "perf for this kernel (Ubuntu's linux-tools does not cover custom kernels)"
    if [[ -x /usr/local/bin/perf ]]; then
        echo "perf already installed ($(/usr/local/bin/perf --version 2>&1 | head -1)), skipping"
    elif "${KMAKE[@]}" -C "$SRC/tools/perf" O="$BUILD/perf" WERROR=0 -j"$(nproc)" >/mydata/perf-build.log 2>&1; then
        sudo install -m755 "$BUILD/perf/perf" /usr/local/bin/perf && echo "perf -> /usr/local/bin/perf"
    else
        echo "WARNING: perf build failed, see /mydata/perf-build.log"
    fi
    step "Next steps"
    echo "1. On the memory node:  cloudlab/setup-memory.sh $(online_cpus)"
    echo "   ($(online_cpus) = online CPUs here; rswap-server must get exactly this number or the client crashes.)"
    echo "2. Here:  sudo bash/setup-all.sh   (edit its last line to DISK_NAME=hermitrdma for the RDMA backend)"
    echo "3. Prove it works: sudo hermit/remoteswap/client/thp_swap_test -m 64 -r 3   (expect thp_swpin ~32)"
}

# A CloudLab disk image keeps only the root disk. /mydata (repo, kernel tree, build dir) is lost, and
# without the build dir the swap module cannot be rebuilt. So park compressed copies on the root disk.
SAVE="/opt/hermit-saved"

cmd_snapshot_prep() {
    step "Before the snapshot: sizes"
    du -sh "$BUILD" "$SRC" 2>/dev/null
    df -h / | sed 1d
    local avail; avail=$(df --output=avail -BG / | tail -1 | tr -dc 0-9)
    (( avail >= 6 )) || die "only ${avail} GB free on /: need about 6 GB for the saved copies; clean up first"
    [[ "$(uname -r)" == "$KVER" ]] || die "not running ${KVER}"
    sudo mkdir -p "$SAVE"; sudo chown "$(id -u):$(id -g)" "$SAVE"
    step "Saving to $SAVE"
    tar -C "$(dirname "$BUILD")" -czpf "$SAVE/hermit-build.tar.gz" "$(basename "$BUILD")"
    tar -C "$REPO" -czpf "$SAVE/linux-5.14-rc5.tar.gz" hermit/linux-5.14-rc5
    cp -p "$REPO/hermit/remoteswap/client/rswap-client.ko" "$SAVE/" 2>/dev/null || echo "NOTE: no rswap-client.ko to save"
    ls -lh "$SAVE"; df -h / | sed 1d
    step "Boot default (must be the Hermit entry, or the restored node boots the stock kernel)"
    sudo grub-editenv list
    echo
    echo "Ready. Create the image from the CloudLab experiment page (node 'host')."
    echo "Not in the image: /mydata and your home directory."
}

cmd_restore() {
    [[ -f "$SAVE/hermit-build.tar.gz" ]] || die "$SAVE/hermit-build.tar.gz missing: this image was not made after snapshot-prep"
    [[ "$(uname -r)" == "$KVER" ]] || die "not running ${KVER}; check the GRUB default"
    [[ -f "$REPO/benchmark/gapbs/suite/Makefile" ]] || die "repo not at $REPO (the profile's startup clones it)"
    step "Restoring kernel source + build dir (tar keeps timestamps, so nothing is rebuilt)"
    [[ -f "$SRC/Makefile" ]] || tar -C "$REPO" -xzpf "$SAVE/linux-5.14-rc5.tar.gz"
    [[ -d "$BUILD" ]] || tar -C "$(dirname "$BUILD")" -xzpf "$SAVE/hermit-build.tar.gz"
    ls -l "/lib/modules/$KVER/build"
    echo "Now: cloudlab/setup-host.sh after-boot"
}

case "${1:-}" in
    kernel) shift; cmd_kernel "$@" ;;
    after-boot) cmd_after_boot ;;
    snapshot-prep) cmd_snapshot_prep ;;
    restore) cmd_restore ;;
    layout) layout ;;
    *) sed -n '2,/^# Run from/p' "$0"; exit 1 ;;
esac
