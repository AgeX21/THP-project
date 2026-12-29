#!/usr/bin/env bash
# Build trace_sim and replay BFS and PR (scale 25, 16 trials) through ideal LRU caches.
# User space only: no cgroup, no swap, no root. Each run needs ~6 GB RAM and one core.
# Usage: sim/run_sim.sh [outdir] [scale] [trials]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/out}"; SCALE="${2:-25}"; TRIALS="${3:-16}"
mkdir -p "$OUT"
g++-11 -std=c++11 -O3 -march=native -fopenmp -Wall -Wno-unused-variable \
    -I"$HERE/../suite/src" -o "$HERE/trace_sim" "$HERE/trace_sim.cc"
for wl in bfs pr; do
    # graph build is parallel (OpenMP), the replay is serial
    nohup nice env OMP_NUM_THREADS=8 "$HERE/trace_sim" "$wl" "$OUT/${wl}_s${SCALE}" \
        -u "$SCALE" -n "$TRIALS" > "$OUT/${wl}_s${SCALE}.log" 2>&1 &
    echo "started $wl (pid $!) -> $OUT/${wl}_s${SCALE}.log"
done
