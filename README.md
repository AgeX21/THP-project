# THP-project

Experiments on Transparent Huge Pages (THP) with the Hermit far-memory swap
system: GAPBS workloads (BFS, PageRank) under shrinking cgroup memory limits,
and a swap micro-benchmark (experiment 1) comparing 4 KB pages and 2 MB THPs.

## Layout

| Path | What it is |
| --- | --- |
| `bash/` | Shared host setup (`setup-all.sh` and the scripts it calls), `verify-environment-setup.sh`, `print-state.sh` (machine state, printed and saved as `flags.txt` by every benchmark), cgroup helpers |
| `benchmark/gapbs/` | Everything GAPBS, see below |
| `benchmark/exp1-swap-microbench/` | Experiment 1, see below |
| `hermit/` | Hermit kernel/remoteswap sources and helper scripts |
| `hermit/patches/` | Our kernel changes as patches (the kernel tree itself is not tracked); `apply-patches.sh` applies all of them |
| `archive/` | Old, superseded runs, figures and scripts (kept for reference only) |

### GAPBS (`benchmark/gapbs/`)

| Folder | Contents |
| --- | --- |
| `suite/` | GAP Benchmark Suite sources (build with `make`) |
| `harness/` | `run-gapbs.sh` (throughput), `run-gapbs-tlb.sh` (TLB shootdowns), `run-gapbs-mixed.sh` (huge/regular page mix); need root |
| `analysis/` | Plotting: `throughput-graph.py`, `tlb-graph.py`, `bfs-graph.py` |
| `hugemix/` | `LD_PRELOAD` shim giving a chosen share of a program's memory huge pages (`run-gapbs-mixed.sh`) |
| `results/<bfs\|pr>/` | Runs; the harness scripts add `<thp>_<timestamp>/` directories here |
| `figures/` | GAPBS figures |
| `../../archive/gapbs/` | Older runs, figures and the mixed-pages plot script |

### Experiment 1 (`benchmark/exp1-swap-microbench/`)

All commands below are run **from this directory**.

| Folder | Contents |
| --- | --- |
| `src/` | `swap_bench.c`, `swap_bench_omp.c`, `fragment_swap.c`, `swap_ops.bt` (bpftrace probes), `Makefile` |
| `harness/` | Things that run experiments (need root): `run-experiments.py`, `run-sweep.sh`, `run-overhead-trials.sh`, `compare_eviction_bpftrace.sh`, `generate_flamegraph.sh`, `measure_variation.py` |
| `analysis/` | `exp1.ipynb` (main results: sanity checks, times, eviction breakdown, latencies, comparisons), `exp1-extra.ipynb` (side harnesses), and the older scripts. Everything reads the newest matching run in `results/` by default; choose another with `DATASET` in the notebook or `RESULTS_DIR=<dir>` for the scripts |
| `lib/` | `common.py`: shared parsers (bpftrace, perf) and paths. `exp1.py`: loading, checks and figures used by the notebooks |
| `results/<type>_<timestamp>/` | One directory per run, with `flags.txt`. Types: `experiments`, `sweep`, `hermit_overhead`, `evict_comparison`, `flamegraph_<4k\|thp>`, `variance` |
| `../../archive/exp1/` | Older datasets, from before timestamped output |

## Prerequisites

- Linux host booted into the Hermit kernel (see below), cgroup v2, root access.
- The Hermit kernel tree must provide `hermit/linux-5.14-rc5/tools/hermit/syscaller.py`.
  Only dotfiles of that tree are tracked here, so a fresh clone needs the tree copied in
  (or set `HERMIT=/path/to/hermit`).
- Python 3 with pandas, numpy, matplotlib, seaborn for plotting; `bpftrace` and `perf` for experiment 1.
- Optional: [FlameGraph](https://github.com/brendangregg/FlameGraph) (default `~/FlameGraph`, override with `FLAMEGRAPH_DIR`).

## Typical workflow

```bash
# 1. Prepare the host (SMT off, performance governor, IRQ steering, khugepaged off, hermit cgroup)
sudo bash/setup-all.sh

# 2. GAPBS runs: kernel = bfs|pr, THP mode = always|never|madvise
sudo benchmark/gapbs/harness/run-gapbs.sh bfs always
sudo benchmark/gapbs/harness/run-gapbs.sh pr never
#    RECLAIM=1|0 forces the swap-out step between runs (default: on in run-gapbs.sh; run-gapbs-tlb.sh: on for bfs, off for pr)

# 3. Plot them (no sudo needed)
python3 benchmark/gapbs/analysis/throughput-graph.py --drop-cold-start 1 benchmark/gapbs/results/bfs/*/summary.csv
python3 benchmark/gapbs/analysis/bfs-graph.py never_summary.csv always_summary.csv -o output.png
```

Experiment 1:

```bash
cd benchmark/exp1-swap-microbench
make -C src                                   # build the benchmarks

sudo python3 harness/run-experiments.py -n 16 -t 1 -r read   # one configuration
sudo harness/run-sweep.sh                                    # all thread counts, read + write
sudo harness/run-overhead-trials.sh                          # perf vs bpftrace observer-effect trials

python3 analysis/verify-data-sanity.py        # are the current results statistically sane?
sudo python3 harness/measure_variation.py     # estimate how many runs per config are needed
python3 analysis/analyze-overhead.py          # report next to the newest results/hermit_overhead_<timestamp>/
python3 analysis/plot_fig2_by_config.py       # figures/<results dir>/; RESULTS_DIR=../../archive/exp1/results_swapin picks an old dataset
```

## Building and booting the Hermit kernel

```bash
# from the main Linux directory
make -j32 LOCALVERSION=-hermit O=<build-dir>

# from the build folder
sudo make -j32 INSTALL_MOD_STRIP=1 modules_install LOCALVERSION=-hermit
sudo make install LOCALVERSION=-hermit
sudo update-grub

# boot it once
sudo grub-reboot "Advanced options for Ubuntu>Ubuntu, with Linux 5.14.0-rc5-hermit"
```

After boot, load the remote swap client with `hermit/remoteswap/client/script.sh`.
The swap backend is chosen when building the module, and `DISK_NAME` must match it:
`make BACKEND=DRAM_BLK` with `DISK_NAME=hermitdram` (one server), or
`make BACKEND=RDMA_BLK` with `DISK_NAME=hermitrdma` (needs the memory server).
THP swap-in needs one of these two backends and `bash/set-swapin.sh` after every boot
(`hermit/default-config.sh` turns `speculative_lock` back on, which disables it).
