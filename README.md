# THP-project

Experiments on Transparent Huge Pages (THP) with the Hermit far-memory swap
system: GAPBS workloads (BFS, PageRank) under shrinking cgroup memory limits,
and a swap micro-benchmark (experiment 1) comparing 4 KB pages and 2 MB THPs.

## Layout

| Path | What it is |
| --- | --- |
| `bash/` | Host setup (`setup-all.sh` and the scripts it calls), `verify-environment-setup.sh`, cgroup helpers, `run-gapbs.sh` (BFS/PR runner) |
| `python/` | Plotting for the GAPBS runs: `throughput-graph.py`, `bfs-graph.py` |
| `benchmark/exp1-swap-microbench/` | Experiment 1, see below |
| `gapbs/` | GAP Benchmark Suite sources (build with `make`) |
| `hermit/` | Hermit kernel/remoteswap sources and helper scripts |
| `results/` | Output of `analysis/analyze-overhead.py` (report + parsed data) |
| `archive/` | Old, superseded runs and figures (kept for reference only) |
| `bfs_results/`, `pr_results/` | Created by `run-gapbs.sh` for new runs (not tracked until you commit them) |

### Experiment 1 (`benchmark/exp1-swap-microbench/`)

All commands below are run **from this directory**.

| Folder | Contents |
| --- | --- |
| `src/` | `swap_bench.c`, `swap_bench_omp.c`, `fragment_swap.c`, `swap_ops.bt` (bpftrace probes), `Makefile` |
| `harness/` | Things that run experiments (need root): `run-experiments.py`, `run-sweep.sh`, `run-overhead-trials.sh`, `compare_eviction_bpftrace.sh`, `generate_flamegraph.sh`, `measure_variation.py` |
| `analysis/` | Things that read results: `analyze-overhead.py`, `verify-data-sanity.py`, `inspect-*.py`, `plot_figures.py`, `plot_swapin_overhead.py`, `plot_histograms.py`, `trim_csv.py`, ... |
| `lib/common.py` | Shared parsers (bpftrace, perf) and paths |
| `results_read/`, `results_write/`, `results_hermit_overhead/`, `results/` | Current datasets |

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
sudo bash/run-gapbs.sh bfs always
sudo bash/run-gapbs.sh pr never
#    RECLAIM=1|0 forces the swap-out step between runs (default: on for bfs, off for pr)

# 3. Plot them (no sudo needed)
python3 python/throughput-graph.py --drop-cold-start 1 ./bfs_results/*/summary.csv
python3 python/bfs-graph.py never_summary.csv always_summary.csv -o output.png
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
python3 analysis/analyze-overhead.py          # writes ../../results/ style report into ./results
python3 analysis/plot_figures.py              # figures into ./results_plots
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

After boot, load the remote swap client with `hermit/remoteswap/client/manage_rswap_client.sh`
(run with sudo).

## Known issues

These were found during a repository review and have **not** been fixed yet.
Results produced with the affected code should be treated as suspect.

- **`harness/run-experiments.py` launches the wrong binary.** It builds `swap_bench_omp` but
  runs `src/swap_bench` (the old single-thread program, which silently ignores `--threads`,
  `--pattern`, `--rw`, `--wss-mb`). It also passes `--pattern <access>,` (stray comma, so
  `random` is never matched) and `--rw None` when `-r` is omitted. In `results_read/` and
  `results_write/` swap-in is ~4.2 s for every thread count, read/write and linear/random,
  consistent with this.
- **`--rw` in `swap_bench_omp.c` is wired to the wrong phase.** It switches the population
  loop; it should select whether the *swap-in* loop reads or writes (population must always
  write, otherwise only the zero page is mapped and nothing is swapped out).
- **`bash/clear-cgroup.sh`**: `((RETRY++))` under `set -e` exits the script when `RETRY` is 0.
- **`harness/generate_flamegraph.sh`** sends SIGUSR1 before `perf record` starts and records
  system-wide (`-a`).
- **`harness/compare_eviction_bpftrace.sh`** loops forever if the benchmark crashes before
  printing "Memory primed", and never runs `analysis/parse_evict_comparison.py` despite
  saying it will.
- **`harness/run-overhead-trials.sh`**: the awk pattern `/thp_swpout/` also matches
  `thp_swpout_fallback`.
- **`bash/disable-cpu-irq.sh`** hardcodes housekeeping cores 8-55 (56-core host).
- **`python/bfs-graph.py`** only knows the `never`/`always` palette; `madvise` runs will fail.
- **`hermit/remoteswap/client/rswap_dram modified.c`** is a divergent copy of `rswap_dram.c`;
  decide which one is canonical.
