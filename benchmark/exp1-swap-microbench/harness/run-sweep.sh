#!/usr/bin/env bash
# run-sweep.sh - run run-experiments.py for several thread counts into one directory.
#
# Edit the list of runs at the bottom to choose thread counts and read/write.
# Output: one results/sweep_<timestamp>/ for the whole sweep (RESULTS_DIR=<dir> appends to
# an existing one). trial_id restarts at 1 for every run of the list.
#
# Run from benchmark/exp1-swap-microbench:  sudo harness/run-sweep.sh [filters]
# Filters are passed to every run, e.g.:
#   sudo harness/run-sweep.sh --mode thp --sharing private --run-type bare --access linear

# All runs of one sweep share one results/sweep_<timestamp>/ directory.
OUT="${RESULTS_DIR:-results/sweep_$(date +%Y%m%d_%H%M%S)}"
set -- --results-dir "$OUT" "$@"

# python3 harness/run-experiments.py -n 10 -t 1 -r read "$@"
# python3 harness/run-experiments.py -n 10 -t 2 -r read "$@"
python3 harness/run-experiments.py -n 10 -t 1 -r read "$@" --sharing private --access linear
python3 harness/run-experiments.py -n 10 -t 8 -r read "$@" --sharing private --access linear
# python3 harness/run-experiments.py -n 10 -t 4 -r read "$@"
# python3 harness/run-experiments.py -n 10 -t 8 -r read "$@"



# python3 harness/run-experiments.py -n 10 -t 1 -r write
# python3 harness/run-experiments.py -n 16 -t 2 -r write
# python3 harness/run-experiments.py -n 10 -t 4 -r write
# python3 harness/run-experiments.py -n 16 -t 8 -r write
