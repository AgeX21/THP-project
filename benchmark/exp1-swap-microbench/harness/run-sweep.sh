#!/usr/bin/env bash
# Run from benchmark/exp1-swap-microbench:  sudo harness/run-sweep.sh

# python3 harness/run-experiments.py -n 10 -t 1 -r read
# python3 harness/run-experiments.py -n 16 -t 2 -r read
# python3 harness/run-experiments.py -n 10 -t 4 -r read
# python3 harness/run-experiments.py -n 16 -t 8 -r read

python3 harness/run-experiments.py -n 10 -t 1 -r write
# python3 harness/run-experiments.py -n 16 -t 2 -r write
python3 harness/run-experiments.py -n 10 -t 4 -r write
# python3 harness/run-experiments.py -n 16 -t 8 -r write
