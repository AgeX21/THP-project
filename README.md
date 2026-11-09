# THP-project


## PYTHON COMMAND

```bash
# print graph from BFS/PR run command.
sudo python3 throughput-graph.py --drop-cold-start 1 ./bfs_results/*/summary.csv
sudo python3 bfs-graph.py summary.csv summary2.csv -o output.file

### EXPERIMENT 1 PYTHON SCRIPT
# Verify if the current result are statistically accurate
sudo python3 benchmark/1/verify-data-sanity.py

# Run a simpler test on the benchmark to calculate a correct number of run to 
sudo python3 benchmark/1/measure_variation.py

```