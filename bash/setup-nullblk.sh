#!/usr/bin/env bash
set -euo pipefail
sudo swapoff /dev/nullb0 2>/dev/null || true
sudo modprobe -r null_blk 2>/dev/null || true

# CRITICAL: memory_backed=1 ensures swap header and pages are retained in RAM
sudo modprobe null_blk nr_devices=1 queue_mode=2 gb=16 hw_queue_depth=64 memory_backed=1

sudo mkswap -f /dev/nullb0
sudo swapon -p 32767 /dev/nullb0

echo "Swap successfully activated:"
swapon --show