#!/usr/bin/env bash
# 03_setup_irqs.sh - Steers all IRQs to housekeeping cores (8-55) on a 56-core server
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: Must be run as root." >&2
    exit 1
fi

echo "=== [3/5] Configuring Hardware IRQ Affinity (56-Core Setup) ==="

# 1. Stop and mask Ubuntu's default irqbalance service
if systemctl is-active --quiet irqbalance; then
    echo "Stopping and disabling 'irqbalance' service..."
    systemctl stop irqbalance
    systemctl mask irqbalance 2>/dev/null || true
    echo "'irqbalance' disabled."
fi

# 2. Steer all interrupts to housekeeping cores 8-55
HOUSEKEEPING_CORES="8-55"
echo "Steering hardware interrupts to housekeeping cores ${HOUSEKEEPING_CORES}..."

if [[ -f /proc/irq/default_smp_affinity_list ]]; then
    echo "$HOUSEKEEPING_CORES" > /proc/irq/default_smp_affinity_list
fi

for irq_affinity in /proc/irq/*/smp_affinity_list; do
    echo "$HOUSEKEEPING_CORES" > "$irq_affinity" 2>/dev/null || true
done

echo "Interrupts routed exclusively to cores 8-55 (Cores 0-7 isolated)."