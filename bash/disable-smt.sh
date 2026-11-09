#!/usr/bin/env bash
# 01_disable_smt.sh - Disables SMT / Hyper-Threading in the kernel
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: This script must be run as root." >&2
    exit 1
fi

echo "=== [1/5] Configuring SMT / Hyper-Threading ==="

if [[ -f /sys/devices/system/cpu/smt/control ]]; then
    CURRENT_STATE=$(cat /sys/devices/system/cpu/smt/control)
    echo "Current SMT state: $CURRENT_STATE"

    if [[ "$CURRENT_STATE" == "on" ]]; then
        echo "Disabling SMT..."
        echo off > /sys/devices/system/cpu/smt/control
        echo "SMT successfully set to: $(cat /sys/devices/system/cpu/smt/control)"
    else
        echo "SMT is already inactive ($CURRENT_STATE)."
    fi
else
    echo "Warning: /sys/devices/system/cpu/smt/control not found. Check BIOS settings."
fi

# Print threads per core
lscpu | grep "Thread(s) per core:"