# Experiment 3: khugepaged vs swap-backed memory

Question (3): how does the current hugepage management system interact with swap-backed memory?
- How do different khugepaged configurations trade collapses against swap I/O? (graph 2)
- What happens to a hugepage over its lifetime under memory pressure? (graph 1)

## Layout

| path | what |
|---|---|
| `harness/run-exp3.py` | runs GAPBS under each khugepaged configuration as root, writes `results/sweep_<timestamp>/` |
| `src/khugepaged.bt` | bpftrace template: khugepaged scan results, collapses, pages it swaps in, reads it issues, once per tick |
| `lib/common.py` | paths and parsers (standard library only, used by the harness) |
| `lib/exp3.py` | loading, verification, sanitizing, plots, hypothesis checks |
| `analysis/exp3.ipynb` | verify -> sanitize -> graph 1 -> graph 2 -> supporting plots -> hypotheses (committed without outputs) |
| `figures/<run>/` | PNG + PDF written by the notebook |

## Why GAPBS PR rather than a microbenchmark

khugepaged only has work when memory is mapped with 4 KB pages, and `max_ptes_swap` only matters for regions that are partly swapped out. PR at scale 25 creates both on its own under a memory limit:
- reclaim swaps the THPs built during graph construction out whole;
- with Hermit THP swap-in off, they come back as 512 separate 4 KB pages, and PR touches every page of the score arrays, so regions fill up again as 4 KB pages;
- reclaim then evicts single 4 KB pages from those regions, which leaves them partly swapped out.

The run length (fixed work) also gives the "total time" cost/benefit number directly. PR is also the positive case from the earlier GAPBS results, so khugepaged's effect has room to show. `--kernel bfs` runs the control.

If PR turns out not to leave partly swapped regions (the scan-result plot would show almost no "too many swap PTEs"), a microbenchmark that controls the swapped share per region would be the next step.

## One run

A fresh GAPBS process per run (`pr -u 25 -n <trials> -R 1`, 8 threads, CPUs 0-7, THP `enabled=always`):

1. reset the cgroup limits, drop caches; set Hermit `thp_swapin` (and `speculative_lock=N`); set `pages_to_scan`, `max_ptes_swap`, `scan_sleep_millisecs`, and read them all back
2. build the graph with no limit
3. start bpftrace and the sampler (vmstat, khugepaged sysfs counters, cgroup `memory.current` / `memory.stat`, every `--interval-ms`)
4. t = 0: trials start, still no limit
5. t = `--warm-s` (20 s): `memory.max` = `--budget` % (50) of the GAPBS footprint (~4.8 GB, the same "100 %" as `benchmark/gapbs/harness/run-gapbs.sh`). This is the pressure onset.
6. the run ends after the last trial. Total time = fixed work, so it measures the cost or benefit of the configuration.

Every run has a time series, so the same sweep feeds both graphs.

## Sweep

```bash
cd benchmark/exp3-khugepaged-swap
sudo python3 harness/run-exp3.py validate          # 1 min: probes, sysfs, bpftrace compiles
sudo python3 harness/run-exp3.py sweep -n 2        # defaults below, ~4 h
```

| option | default | |
|---|---|---|
| `--max-ptes-swap` | 0,32,64,128,256,511 | x-axis of graph 2 |
| `--scan-sleep-ms` | 100,1000 | scan interval; with `pages_to_scan` fixed this sets the scan rate |
| `--pages-to-scan` | 4096 (8 regions per wake-up) | fixed for every run: 100 ms = 80 regions/s, 1000 ms = 8 regions/s |
| `--swapin` | off,on | Hermit THP swap-in |
| baseline | on | one "khugepaged off" run per swap-in mode (`scan_sleep` = 1 h); `--no-baseline` skips it |
| `--budget` | 50 | % of `--base-bytes` |
| `--trials` | 30 | GAPBS trials per run (the fixed work) |
| `--warm-s` | 20 | seconds of trials before the limit |
| `-n` | 2 | repetitions |

Quick try: `sweep -n 1 --swapin off --max-ptes-swap 0,64,511 --scan-sleep-ms 100 --trials 10`.
The harness restores the original THP/khugepaged settings at the end and on Ctrl-C.

## Output (`results/sweep_<timestamp>/`)

- `runs.csv`: one row per run: knobs set and read back, build time, onset, total time, every trial time, whole-run vmstat deltas, OOM kills, dropped probes, errors
- `timeseries.csv`: sampler rows (`run`, `t`, cumulative counters and cgroup gauges)
- `bpf.csv`: bpftrace ticks (`run`, `t`, cumulative khugepaged counters)
- `bench.log`, `flags.txt` (machine state + khugepaged knobs before the sweep), `khugepaged.bt` (the script as it ran)

## Definitions that matter for reading the graphs

- **Removed by reclaim** (graph 1, red) = `thp_swpout` + `thp_split_page`. With a block swap device, reclaim swaps a THP out *whole* rather than splitting it, so splits alone would read close to 0 (as in the earlier mixed-page runs). `thp_swpout_fallback` is not added: a fallback is already counted as a split.
- **Collapses** = `thp_collapse_alloc` (vmstat), checked against the bpftrace count.
- **khugepaged swap-in** (graph 2, right axis) = pages khugepaged faulted back in to finish collapses (`mm_collapse_huge_page_swapin`, `swapped_in` field) x 4 KB, over the pressure phase. `kh_read_mb_s` = reads khugepaged issued itself (`swap_readpage*` with `comm == "khugepaged"`), which also includes readahead.
- **Pressure phase** = onset -> end of the last trial. **Steady state** = the pressure phase minus its first 30 s (`exp3.SETTLE_S`).
- **Huge coverage** = cgroup `anon_thp / anon`.
- **Churn** (lifecycle H2): collapses and removals both > 0 in steady state. With swap-in off, khugepaged is the only source of new huge pages after the onset, so steady removals are removals of khugepaged's work.

### The 256 limit

`khugepaged_scan_pmd` (mm/khugepaged.c, ~line 1607 in this tree) refuses a region with any swap PTE unless at least 256 of its present pages are referenced (`SCAN_LACK_REFERENCED_PAGE`). So `max_ptes_swap` above 256 adds almost nothing. If 256 and 511 look the same, the scan-result plot shows whether this check is the reason.

## Verification (notebook, section 3)

FAIL (run dropped): run error, timeout or GAPBS exit code; missing trials; OOM kill; a knob that does not read back as set; `speculative_lock=Y`; no swap-out despite the limit; `thp_swpin = 0` with swap-in on, or `> 0` with it off; no bpftrace ticks.

WARN (kept, to read): machine-state warnings; under 50 % THP coverage before the limit; memory.current above the limit; THP swap-in / swap-out fallbacks; dropped probes; khugepaged swap-ins at `max_ptes_swap = 0`; bpftrace and vmstat collapse counts disagreeing; more KB per collapse than `threshold x 4 KB`; collapses in the baseline.

Sanitizing also drops total-time outliers inside a configuration: more than 3.5 MAD from the median with 5+ repetitions, more than 25 % from it with fewer.

## Not yet checked on the host

- `validate` first: tracepoints `huge_memory:mm_khugepaged_scan_pmd`, `mm_collapse_huge_page` and `mm_collapse_huge_page_swapin`, and kprobes `swap_readpage` and `swap_readpage_async`. A missing probe is dropped from the script (and listed in `runs.csv`) instead of making bpftrace refuse the whole script.
- `memory.stat` must have `anon_thp`, otherwise the coverage curves are empty (`validate` checks this).
- The sampler and bpftrace run in every run, so their overhead is the same for every configuration. It has not been measured against a bare run.
- Tested only on synthetic data (WSL); never run on rs3labsrv4.
