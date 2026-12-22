#!/usr/bin/env bash
set -euo pipefail

CGROUP_ROOT="/sys/fs/cgroup"
HERMIT_CGROUP="${CGROUP_ROOT}/hermit"
# Benchmark CPUs = all of NUMA node 0 (0-47 on rs3labsrv10), memory from node 0 only.
BENCH_CPUS="$(cat /sys/devices/system/node/node0/cpulist)"

echo "=== Creating cgroup v2 'hermit' for CPUs ${BENCH_CPUS} (NUMA node 0) ==="

# 1. Enable controllers in root
for ctrl in "+cpuset" "+memory"; do
    if ! grep -q "${ctrl#+}" "${CGROUP_ROOT}/cgroup.subtree_control"; then
        echo "$ctrl" | sudo tee "${CGROUP_ROOT}/cgroup.subtree_control" > /dev/null
    fi
done

# 2. Create hermit directory
sudo mkdir -p "$HERMIT_CGROUP"

# 3. Assign the node-0 CPUs and NUMA Node 0
echo "$BENCH_CPUS" | sudo tee "${HERMIT_CGROUP}/cpuset.cpus" > /dev/null
echo "0"   | sudo tee "${HERMIT_CGROUP}/cpuset.mems" > /dev/null

# 4. Kernel 5.14 vs 6.1+ partition compatibility
# Try 'isolated' (6.1+); if it returns Invalid argument, fall back to 'root' (5.14)
if ! echo isolated 2>/dev/null | sudo tee "${HERMIT_CGROUP}/cpuset.cpus.partition" > /dev/null; then
    echo "Kernel 5.14 detected: using 'root' partition mode..."
    echo root | sudo tee "${HERMIT_CGROUP}/cpuset.cpus.partition" > /dev/null
fi

echo "Hermit cgroup state:"
echo "  CPUs:      $(cat "${HERMIT_CGROUP}/cpuset.cpus")"
echo "  NUMA Mem:  Node $(cat "${HERMIT_CGROUP}/cpuset.mems")"
echo "  Partition: $(cat "${HERMIT_CGROUP}/cpuset.cpus.partition")"
