# Experiment 1: archived datasets

Archived 2026-11-30, before results moved to `results_<timestamp>/`.

| Folder | Date | Content |
| --- | --- | --- |
| `results_0` | Nov 23 | THP swap-in on, 1 thread, read, 4k + THP |
| `results_1` | Nov 24 | THP only, 2 and 4 threads, read, private/linear. **One file, three conditions** (trial_id restarts; 20 trials per block): blocks 1-2 are before the settle fix (bare about 2.1 s, invalid), blocks 3-4 after it (about 0.12 / 0.08 s), blocks 5-6 with THP swap-in off (about 0.55 / 0.30 s bare, 262k major faults instead of about 1.1k) |
| `results-dbg-1` | Nov 24 | THP only, 2 and 4 threads, all before the settle fix: bare rows invalid (about 2.1 s) |
| `results_swapin` | Nov 18 | THP swap-in on, 1-8 threads, read. Source of `figures_1` |
| `results_swap` | Nov 11 | Regular THP swap-out (no THP swap-in), RDMA, 1 and 4 threads, read + write. Source of `figures_0` |
| `results_read`, `results_write` | Nov 9 or earlier | First sweeps, 1-8 threads, no THP swap-in (about 262k major faults per GB) |
| `results_hermit_overhead` | Nov 9 or earlier | perf vs bpftrace observer-effect trials |

The backend of `results_swapin` (RDMA or DRAM) was not recorded; the owner believes RDMA.
Bare THP timings from before the settle fix (Nov 24) are suspect.

Analyse one with `RESULTS_DIR=../../archive/exp1/<folder> python3 analysis/<script>.py`
from `benchmark/exp1-swap-microbench`.
