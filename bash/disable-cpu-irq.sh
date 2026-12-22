#!/usr/bin/env bash
# disable-cpu-irq.sh - Steers all IRQs to the housekeeping CPUs: every online CPU outside NUMA
# node 0 (node 0 = benchmark CPUs, see setup-cgroup.sh). 48-95 on rs3labsrv10.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

echo "=== Configuring Hardware IRQ Affinity ==="

# 1. Stop and mask Ubuntu's default irqbalance service
if systemctl is-active --quiet irqbalance; then
    echo "Stopping and disabling 'irqbalance' service..."
    systemctl stop irqbalance
    systemctl mask irqbalance 2>/dev/null || true
    echo "'irqbalance' disabled."
fi

# 2. Steer all interrupts to the housekeeping cores
# NUMA node 0 holds the benchmark CPUs; every other ONLINE CPU is housekeeping. Use the online list:
# `nproc --all` also counts SMT siblings that are switched off, plain `nproc` only what the calling
# shell may use (less once cgroups exist), and the kernel rejects CPUs that do not exist.
read -r HOUSEKEEPING_CORES MASK < <(python3 - <<'EOF'
def cpus(path):
    s = set()
    for part in open(path).read().strip().split(","):
        a, _, b = part.partition("-")
        s.update(range(int(a), int(b or a) + 1))
    return s
hk = sorted(cpus("/sys/devices/system/cpu/online") - cpus("/sys/devices/system/node/node0/cpulist"))
ranges, start = [], None
for i, c in enumerate(hk):
    if start is None:
        start = c
    if i + 1 == len(hk) or hk[i + 1] != c + 1:
        ranges.append(f"{start}-{c}" if start != c else f"{start}")
        start = None
m = format(sum(1 << c for c in hk), "x")
m = m.zfill(-(-len(m) // 8) * 8)                       # kernel format: 32-bit groups, comma-separated
print(",".join(ranges), ",".join(m[i:i + 8] for i in range(0, len(m), 8)))
EOF
)
[[ -n "$HOUSEKEEPING_CORES" ]] || { echo "Error: no CPU outside NUMA node 0 to take the IRQs." >&2; exit 1; }
echo "Steering hardware interrupts to housekeeping cores ${HOUSEKEEPING_CORES}..."

# Default for IRQs requested later. The kernel only has the hex-mask file (default_smp_affinity),
# not a _list variant.
if [[ -f /proc/irq/default_smp_affinity ]]; then
    # The kernel rejects a mask with bits for CPUs it does not have ("Value too large"); do not let
    # that abort the whole setup (set -e), the per-IRQ steering below is what matters.
    echo "$MASK" > /proc/irq/default_smp_affinity ||
        echo "WARNING: could not set default IRQ mask '$MASK' (online CPUs: $(cat /sys/devices/system/cpu/online))"
fi

# Per-IRQ: some IRQs cannot be moved (per-CPU ones), so failures are expected and ignored.
for irq_affinity in /proc/irq/*/smp_affinity_list; do
    echo "$HOUSEKEEPING_CORES" > "$irq_affinity" 2>/dev/null || true
done

echo "Interrupts routed to cores ${HOUSEKEEPING_CORES} (NUMA node 0 isolated). Default mask: $(cat /proc/irq/default_smp_affinity)"