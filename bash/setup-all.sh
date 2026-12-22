#!/usr/bin/env bash
# Prepare the host for the THP/Hermit experiments, then verify it.
#   sudo bash/setup-all.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Error: run as root: sudo $0" >&2
    exit 1
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

./disable-smt.sh
./set-cpu-preference.sh
./set-swapin.sh
./disable-cpu-irq.sh
# ./setup-nullblk.sh
./manage-khugepaged.sh disable --thp-mode madvise
./setup-cgroup.sh

./verify-environment-setup.sh --cpus "$(cat /sys/devices/system/node/node0/cpulist)"

#../hermit/remoteswap/client/script.sh install
DISK_NAME=hermitdram ../hermit/remoteswap/client/script.sh install