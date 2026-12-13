#!/usr/bin/env bash
# disable-cpu-irq.sh - Steers all IRQs to housekeeping cores (8-55) on a 56-core server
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
# Cores 0-7 are the benchmark cores; everything above is housekeeping. Was hard-coded 8-55 (56-core
# rs3labsrv4); the range must end at the last CPU, and the kernel rejects CPUs that do not exist.
# Use the ONLINE list: `nproc --all` also counts SMT siblings that are switched off (48 on a 24-core
# node), and plain `nproc` only counts what the calling shell may use (less once cgroups exist).
LAST_CPU=$(awk -F'[-,]' '{print $NF}' /sys/devices/system/cpu/online)
HOUSEKEEPING_CORES="8-${LAST_CPU}"
echo "Steering hardware interrupts to housekeeping cores ${HOUSEKEEPING_CORES}..."

# Default for IRQs requested later. The kernel only has the hex-mask file (default_smp_affinity),
# not a _list variant: the old check on the _list file never matched, so this was never applied.
MASK=$(python3 -c "print(format(((1 << ($LAST_CPU + 1)) - 1) & ~0xff, 'x'))")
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

echo "Interrupts routed to cores ${HOUSEKEEPING_CORES} (Cores 0-7 isolated). Default mask: $(cat /proc/irq/default_smp_affinity)"