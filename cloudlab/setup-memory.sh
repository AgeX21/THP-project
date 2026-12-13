#!/usr/bin/env bash
# Set up the CloudLab memory node: build rswap-server and keep it running in tmux.
#
#   cloudlab/setup-memory.sh <host-online-cpus> [pool-GB]
#
# <host-online-cpus>: online CPUs of the compute node AFTER it booted Hermit: `lscpu -p=CPU -b | grep -vc '^#'`
# (not `nproc`, which is wrong once the hermit cgroup exists) (setup-host.sh after-boot
# prints it). The server sizes its RDMA queues from it; a wrong number crashes the client module.
# [pool-GB]: remote memory pool, default 48 = SWAP_PARTITION_SIZE_GB in client/script.sh (max 128).
# The memory node stays on the stock Ubuntu kernel: only the client needs Hermit.
set -Eeuo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_DIR="$REPO/hermit/remoteswap/server"
IP="192.168.100.5"
PORT="9400"

[[ $# -ge 1 && "$1" =~ ^[0-9]+$ ]] || { sed -n '2,10p' "$0"; exit 1; }
HOST_CPUS="$1"
POOL_GB="${2:-48}"
(( POOL_GB <= 128 )) || { echo "ERROR: pool max is 128 GB (MAX_REGION_NUM 16 x 8 GB)"; exit 1; }

echo "=== Node ==="
uname -r
free -g | sed -n 2p
ip -br addr | grep "$IP" || { echo "ERROR: $IP not configured on this node"; exit 1; }
ibv_devices

echo "=== Build rswap-server (in-tree rdma-core, no MLNX_OFED) ==="
# Makefile has -Werror; newer g++ adds warnings, so build without it.
make -C "$SERVER_DIR" CXXFLAGS="-std=c++11 -Wall -O2"

echo "=== Start rswap-server in tmux session 'rswap' ==="
tmux kill-session -t rswap 2>/dev/null || true
tmux new-session -d -s rswap \
    "cd '$SERVER_DIR' && ./rswap-server $IP $PORT $POOL_GB $HOST_CPUS 2>&1 | tee /mydata/rswap-server.log"
sleep 2
tmux ls
echo "Server: $IP:$PORT, ${POOL_GB} GB pool, ${HOST_CPUS} host CPUs. Log: /mydata/rswap-server.log"
echo "Attach: tmux attach -t rswap. Restart it fresh before every client install (see memory notes)."
