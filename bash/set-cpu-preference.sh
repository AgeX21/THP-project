#!/usr/bin/env bash
set -euo pipefail

echo "Setting all online CPUs to 'performance' governor..."
for gov in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    if [[ -f "$gov" ]]; then
        echo performance | sudo tee "$gov" > /dev/null
    fi
done

# Deactivate Dynamic Boost
if [[ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]]; then
    echo 1 | sudo tee /sys/devices/system/cpu/intel_pstate/no_turbo > /dev/null
fi
if [[ -f /sys/devices/system/cpu/cpufreq/boost ]]; then
    echo 0 | sudo tee /sys/devices/system/cpu/cpufreq/boost > /dev/null
fi
echo "All CPUs locked to 'performance' with Boost disabled."