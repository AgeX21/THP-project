#!/usr/bin/env bash
#
# verify-environment-setup.sh
# Verifies system configuration against Section 4.1 "General Experimental Setup"
#
# Usage:
#   sudo ./verify-environment-setup.sh [--cpus <isolated_cpus>] [--cgroup <cgroup_path>]
# Example:
#   sudo ./verify-environment-setup.sh --cpus 2-7 --cgroup /sys/fs/cgroup/benchmark

set -uo pipefail

# --- Color formatting ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
BOLD='\033[1m'
NC='\033[0m' # No Color

PASSED_COUNT=0
FAILED_COUNT=0
WARN_COUNT=0

TARGET_CPUS=""
TARGET_CGROUP="/sys/fs/cgroup/hermit"

# --- Argument Parsing ---
while [[ $# -gt 0 ]]; do
    case $1 in
        --cpus)
            TARGET_CPUS="$2"
            shift 2
            ;;
        --cgroup)
            TARGET_CGROUP="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: sudo $0 [--cpus <list_of_cpus>] [--cgroup <path>]"
            echo "Example: sudo $0 --cpus 2-7 --cgroup /sys/fs/cgroup/hermit"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            exit 1
            ;;
    esac
done

pass() {
    echo -e "  [${GREEN}PASS${NC}] $1"
    ((PASSED_COUNT++))
}

fail() {
    echo -e "  [${RED}FAIL${NC}] $1"
    ((FAILED_COUNT++))
}

warn() {
    echo -e "  [${YELLOW}WARN${NC}] $1"
    ((WARN_COUNT++))
}

info() {
    echo -e "  [${BLUE}INFO${NC}] $1"
}

header() {
    echo -e "\n${BOLD}=== $1 ===${NC}"
}

# Ensure root access
if [[ $EUID -ne 0 ]]; then
   echo -e "${RED}Error: This script must be run as root to access sysfs/cgroup interfaces.${NC}" 
   exit 1
fi

echo -e "${BOLD}Running Environment Verification...${NC}"

# ==============================================================================
# 1. HARDWARE TOPOLOGY & CACHES
# ==============================================================================
header "1. Hardware Platform, Caches & TLB Topology"

# CPU Model
CPU_MODEL=$(lscpu | grep "Model name:" | sed -e 's/Model name:[[:space:]]*//')
info "CPU Model: ${CPU_MODEL:-Unknown}"

# NUMA Nodes
NUMA_NODES=$(lscpu | grep "NUMA node(s):" | awk '{print $3}')
if [[ -n "$NUMA_NODES" ]]; then
    if [[ "$NUMA_NODES" -eq 1 ]]; then
        pass "NUMA configuration: Single socket/node detected ($NUMA_NODES node)."
    else
        warn "Multiple NUMA nodes detected ($NUMA_NODES nodes). Workloads MUST be bound to a single node via numactl/cgroups."
    fi
fi

# Caches
if [[ -d /sys/devices/system/cpu/cpu0/cache ]]; then
    for idx in /sys/devices/system/cpu/cpu0/cache/index*; do
        if [[ -f "$idx/level" && -f "$idx/size" ]]; then
            LVL=$(cat "$idx/level")
            TYPE=$(cat "$idx/type")
            SIZE=$(cat "$idx/size")
            info "Cache Level $LVL ($TYPE): $SIZE"
        fi
    done
else
    warn "Could not inspect /sys/devices/system/cpu/cpu0/cache directly."
fi

# TLB Information
TLB_INFO=$(lscpu | grep -i "tlb" || true)
if [[ -n "$TLB_INFO" ]]; then
    echo "$TLB_INFO" | while IFS= read -r line; do info "$line"; done
else
    info "TLB details not exposed via lscpu; inspect CPUID leaf 0x2 / 0x18 on this architecture."
fi

# ==============================================================================
# 2. HYPER-THREADING / SMT STATUS
# ==============================================================================
header "2. Simultaneous Multithreading (SMT / Hyper-Threading)"

if [[ -f /sys/devices/system/cpu/smt/control ]]; then
    SMT_CTRL=$(cat /sys/devices/system/cpu/smt/control)
    if [[ "$SMT_CTRL" == "off" || "$SMT_CTRL" == "notsupported" ]]; then
        pass "SMT is disabled in kernel/firmware (/sys/.../smt/control: $SMT_CTRL)."
    else
        fail "SMT is ENABLED (/sys/.../smt/control: $SMT_CTRL). Disable SMT in BIOS or via 'echo off > /sys/devices/system/cpu/smt/control'."
    fi
else
    # Fallback check using lscpu
    THREADS_PER_CORE=$(lscpu | grep "Thread(s) per core:" | awk '{print $4}')
    if [[ "$THREADS_PER_CORE" == "1" ]]; then
        pass "SMT is disabled (1 thread per core reported by lscpu)."
    else
        fail "SMT appears ENABLED ($THREADS_PER_CORE threads per core). Expected 1."
    fi
fi

# ==============================================================================
# 3. CPU FREQUENCY & CLOCK DETERMINISM
# ==============================================================================
header "3. Dynamic Frequency Scaling (DVFS) & Turbo Boost"

# Check CPU Governor
GOV_FAIL=0
TOTAL_CHECKED=0
for gov in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    if [[ -f "$gov" ]]; then
        ((TOTAL_CHECKED++))
        val=$(cat "$gov")
        if [[ "$val" != "performance" ]]; then
            GOV_FAIL=1
        fi
    fi
done

if [[ $TOTAL_CHECKED -eq 0 ]]; then
    warn "cpufreq scaling_governor interface not present (CPU may be running under fixed hardware P-state or VM)."
elif [[ $GOV_FAIL -eq 0 ]]; then
    pass "All $TOTAL_CHECKED CPUs have scaling_governor set to 'performance'."
else
    fail "One or more CPUs are NOT using the 'performance' governor. Set via: cpupower frequency-set -g performance"
fi

# Check Turbo Boost / AMD Core Performance Boost
BOOST_DISABLED=0

# Intel pstate
if [[ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]]; then
    NO_TURBO=$(cat /sys/devices/system/cpu/intel_pstate/no_turbo)
    if [[ "$NO_TURBO" == "1" ]]; then
        pass "Intel Turbo Boost is DEACTIVATED (/sys/.../intel_pstate/no_turbo = 1)."
        BOOST_DISABLED=1
    else
        fail "Intel Turbo Boost is ACTIVE (/sys/.../intel_pstate/no_turbo = 0). Deactivate via 'echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo'."
    fi
# AMD / Generic cpufreq boost
elif [[ -f /sys/devices/system/cpu/cpufreq/boost ]]; then
    BOOST=$(cat /sys/devices/system/cpu/cpufreq/boost)
    if [[ "$BOOST" == "0" ]]; then
        pass "CPU Boost is DEACTIVATED (/sys/.../cpufreq/boost = 0)."
        BOOST_DISABLED=1
    else
        fail "CPU Boost is ACTIVE (/sys/.../cpufreq/boost = 1). Deactivate via 'echo 0 > /sys/devices/system/cpu/cpufreq/boost'."
    fi
else
    warn "Dynamic CPU boost control interface not detected. Verify Turbo/Boost is disabled in BIOS."
fi

# ==============================================================================
# 4. TICK & INTERRUPT OFFLOADING (BOOT PARAMETERS)
# ==============================================================================
header "4. Boot Parameters: Tick & Interrupt Offloading"

CMDLINE=$(cat /proc/cmdline)
info "Kernel /proc/cmdline: $CMDLINE"

# nohz_full
if [[ "$CMDLINE" =~ nohz_full=([^ ]+) ]]; then
    NOHZ_CPUS="${BASH_REMATCH[1]}"
    pass "Tickless core configuration found: nohz_full=$NOHZ_CPUS"
else
    fail "Missing 'nohz_full' in kernel cmdline. Timer ticks are active on all cores."
fi

# rcu_nocbs
if [[ "$CMDLINE" =~ rcu_nocbs=([^ ]+) ]]; then
    RCU_CPUS="${BASH_REMATCH[1]}"
    pass "RCU callback offloading found: rcu_nocbs=$RCU_CPUS"
else
    fail "Missing 'rcu_nocbs' in kernel cmdline. RCU callbacks will preempt benchmark cores."
fi

# irqaffinity
if [[ "$CMDLINE" =~ irqaffinity=([^ ]+) ]]; then
    IRQ_AFF="${BASH_REMATCH[1]}"
    pass "Default IRQ affinity parameter found: irqaffinity=$IRQ_AFF"
else
    warn "Missing 'irqaffinity' in cmdline. Checking runtime default_smp_affinity..."
fi

# Runtime default IRQ affinity check
if [[ -f /proc/irq/default_smp_affinity ]]; then
    info "Runtime default_smp_affinity mask: $(cat /proc/irq/default_smp_affinity)"
fi

# ==============================================================================
# 5. CGROUP V2 CPU PARTITIONS (cpuset.cpus.partition = isolated)
# ==============================================================================
header "5. cgroup v2 Isolated CPU Partitions"

# Check cgroup v2 mount
# Read the type from /proc/mounts: uutils stat (Ubuntu 25.10+) prints
# "UNKNOWN (0x63677270)" instead of "cgroup2fs" for the cgroup2 magic.
CGROUP_FS_TYPE=$(awk '$2 == "/sys/fs/cgroup" { t = $3 } END { print t }' /proc/mounts 2>/dev/null || true)
if [[ -z "$CGROUP_FS_TYPE" ]]; then
    CGROUP_FS_TYPE=$(stat -fc %T /sys/fs/cgroup 2>/dev/null || true)
fi
if [[ "$CGROUP_FS_TYPE" == "cgroup2" || "$CGROUP_FS_TYPE" == "cgroup2fs" ||
      "$CGROUP_FS_TYPE" == *0x63677270* ]]; then
    pass "cgroup v2 unified hierarchy is mounted at /sys/fs/cgroup."
else
    fail "cgroup v2 is NOT mounted at /sys/fs/cgroup (detected: ${CGROUP_FS_TYPE:-none}). Required for isolated CPU partitions."
fi

# Check controllers in root
if [[ -f /sys/fs/cgroup/cgroup.controllers ]]; then
    ROOT_CTRLS=$(cat /sys/fs/cgroup/cgroup.controllers)
    if [[ "$ROOT_CTRLS" =~ "cpuset" ]]; then
        pass "cpuset controller is available in cgroup v2."
    else
        fail "'cpuset' controller missing from /sys/fs/cgroup/cgroup.controllers."
    fi
    if [[ "$ROOT_CTRLS" =~ "memory" ]]; then
        pass "'memory' controller is available in cgroup v2."
    else
        fail "'memory' controller missing from /sys/fs/cgroup/cgroup.controllers."
    fi
fi

# Check target benchmark cgroup partition status
if [[ -d "$TARGET_CGROUP" ]]; then
    info "Inspecting benchmark cgroup: $TARGET_CGROUP"
    
    if [[ -f "$TARGET_CGROUP/cpuset.cpus.partition" ]]; then
        PARTITION_STATUS=$(cat "$TARGET_CGROUP/cpuset.cpus.partition")
        if [[ "$PARTITION_STATUS" == "isolated" || "$PARTITION_STATUS" == "root" ]]; then
            pass "$TARGET_CGROUP has cpuset.cpus.partition = $PARTITION_STATUS (exclusive partition domain active)."
        else
            fail "$TARGET_CGROUP partition is '$PARTITION_STATUS'. Expected 'isolated'."
        fi
    else
        fail "$TARGET_CGROUP/cpuset.cpus.partition does not exist. Ensure cpuset is delegated in subtree_control."
    fi
    
    if [[ -f "$TARGET_CGROUP/cpuset.cpus" ]]; then
        info "Assigned cores in $TARGET_CGROUP: $(cat "$TARGET_CGROUP/cpuset.cpus")"
    fi
else
    warn "Target cgroup '$TARGET_CGROUP' does not exist yet. Verify partition state after creating it."
fi

# ==============================================================================
# 6. BASELINE STORAGE & DAEMON POLICY (khugepaged & null_blk)
# ==============================================================================
header "6. Baseline Daemon & Swap Policies (khugepaged & null_blk)"

# khugepaged state
if [[ -f /sys/kernel/mm/transparent_hugepage/enabled ]]; then
    THP_STATE=$(cat /sys/kernel/mm/transparent_hugepage/enabled)
    info "THP sysfs state: $THP_STATE"
fi

if [[ -f /sys/kernel/mm/transparent_hugepage/khugepaged/defrag ]]; then
    DEFRAG_STATE=$(cat /sys/kernel/mm/transparent_hugepage/khugepaged/defrag)
    if [[ "$DEFRAG_STATE" == "0" ]]; then
        pass "khugepaged defrag is disabled (0)."
    else
        warn "khugepaged defrag is $DEFRAG_STATE. Should be 0 for Exps 1-3."
    fi
fi

# null_blk module availability
if lsmod | grep -q "null_blk"; then
    pass "null_blk kernel module is loaded."
    if [[ -d /sys/block/nullb0 ]]; then
        pass "nullb0 block device is active."
    fi
elif modinfo null_blk &>/dev/null; then
    info "null_blk module is available to load via 'modprobe null_blk'."
else
    warn "null_blk module not found in current kernel modules."
fi

# ==============================================================================
# SUMMARY
# ==============================================================================
echo -e "\n${BOLD}======================================================================${NC}"
echo -e "${BOLD}                     VERIFICATION SUMMARY                             ${NC}"
echo -e "${BOLD}======================================================================${NC}"
echo -e "  Passed checks:   ${GREEN}$PASSED_COUNT${NC}"
echo -e "  Failed checks:   ${RED}$FAILED_COUNT${NC}"
echo -e "  Warnings:        ${YELLOW}$WARN_COUNT${NC}"

if [[ $FAILED_COUNT -eq 0 ]]; then
    echo -e "\n${GREEN}${BOLD}Result: Host meets requirements.${NC}\n"
    exit 0
else
    echo -e "\n${RED}${BOLD}Result: Host DOES NOT meet all requirements. Correct failed items above.${NC}\n"
    exit 1
fi