# Experiment 2: fault-in latency vs TLB efficiency

Question: what is the trade-off between fault-in latency and TLB efficiency?
- How much does THP reduce dTLB misses and page-walk cycles across footprints? (graph A)
- Do the TLB benefits persist under memory pressure, or does swap activity neutralize them? Does fault-in latency rise with pressure, especially with several threads? (graph B)
- From how many accesses per fault does a 2 MB page beat 4 KB pages, and does that threshold depend on the access pattern and on the metric (throughput vs p99)? (graph C)

## Layout

| path | what |
|---|---|
| `src/tlb_bench.c` | microbenchmark (OpenMP, per-thread perf counters, op-latency histogram) |
| `src/fault_lat.bt` | bpftrace template: per-fault swap-in latency, reclaim inside faults |
| `harness/run-exp2.py` | runs the sweeps as root, writes `results/<sweep>_<timestamp>/` |
| `lib/common.py` | paths and parsers (standard library only, used by the harness) |
| `lib/exp2.py` | loading, verification, sanitizing, plots |
| `analysis/exp2.ipynb` | verify -> sanitize -> graphs -> hypotheses (committed without outputs) |
| `figures/<run>/` | PNG + PDF written by the notebook |

## The benchmark

The buffer is cut into 2 MB regions; each thread owns a disjoint slice, so two threads never fault the same THP. A thread repeats *visits*: pick a region (`--order random`, or `cyclic` over a fixed shuffled order), then do `--reuse R` accesses in it, each to a random cache line of one of `--subpages S` subpages (a fixed random subset of the 512). An access reads word 0 of the line, checks it against the value written at population (a swap-corruption check), and increments word 1, so every eviction has to write the page back.

Only the measured phase (after `--warmup-s`) is counted:
- `perf_event_open` per thread, user mode only: cycles, instructions, `DTLB_{LOAD,STORE}_MISSES.WALK_ACTIVE` and `.WALK_COMPLETED`. These are raw Ice Lake-SP codes; `run-exp2.py validate` checks them against perf's named events.
- `getrusage(RUSAGE_THREAD)`: user / kernel / blocked time
- op latency (one op = `--op 16` accesses), log-linear histogram (~3%)
- `smaps_rollup` at the end: share of resident memory still in THPs

## Sweeps

Each sweep has three configs: `4k`, `thp` (THP swap-in off) and `thp_swapin` (on). The harness sets `thp_swapin` and `speculative_lock=N` in debugfs before every trial. Limits use `memory.max`, like `benchmark/gapbs/harness/run-gapbs.sh`.

| sweep | graph | setup (defaults) | approx. time at -n 3 |
|---|---|---|---|
| `validate` | | probes exist? raw event codes match perf's named events? | 1 min |
| `footprint` | A | no limit, uniform random (R=1), 4 MB to 16 GB, 1 thread | ~15 min |
| `pressure` | B | 4 GB footprint, budget 100/75/50/25/10 %, R=256, 1 and 8 threads, bare + bpftrace | ~2 h |
| `reuse` | C | 16 GB, cyclic, R = 1 to 65536, S = 32/128/512, 8 threads, limit = 50 % of the 4 KB touched set | ~3.5 h |

Run them from this directory:

```bash
sudo python3 harness/run-exp2.py validate
sudo python3 harness/run-exp2.py footprint -n 3
sudo python3 harness/run-exp2.py pressure -n 3
sudo python3 harness/run-exp2.py reuse -n 3
```

To try a sweep quickly, shrink it, e.g. `pressure -n 1 --threads 8 --budgets 100,50 --duration-s 5`.

### Definitions that matter for reading the graphs

- **Budget** (pressure sweep): % of the footprint. 100 % means no limit. The limit never goes below `--min-limit-mb` (256 MB), to avoid an OOM kill.
- **Accesses per fault** (reuse sweep, the x-axis of graph C) = accesses per region visit. The cyclic order with a limit below what one cycle touches (LRU) should make every visit a swap-in in both page sizes. The limit is a % of the *4 KB touched set* (footprint x S/512), because with sparse S a footprint-based limit would let 4 KB keep everything resident and never fault. When R < S, a 4 KB visit only faults the R pages it touches, while THP still moves 2 MB. That is the sparse-access penalty the graph is meant to show. The notebook prints the measured accesses per major fault and kB read per 1000 accesses, and warns where visits do not fault.
- **p99**: p99 of op latency (16 accesses), inside the benchmark. THP's p99 should stay worse for longer than its throughput, because one 2 MB fault is one long stall.

## Verification (notebook, section 3)

FAIL (trial dropped):
- bench crash or OOM kill
- data mismatch after swap-in
- page-walk counters missing
- THPs not allocated in `thp` configs, or present in `4k`
- `thp_swapin` flag not what the config says
- `speculative_lock=Y`
- `thp_swpin = 0` under pressure with swap-in on (silent 4 KB fallback), or `> 0` with it off
- limit not reached, eviction timed out
- bpftrace trial without histograms

WARN (kept, to read):
- machine-state warnings
- counter multiplexing
- no swap-in despite a limit
- faults without a limit
- THP splits
- a measured phase much longer than requested, thread imbalance
- system-wide major faults that do not match the bench's own count
- visits not faulting (reuse sweep)
- bpftrace slowing a trial by more than 20 % vs bare

Sanitizing also drops throughput outliers inside a configuration: more than 3.5 MAD from the median with 5+ repetitions, more than 25 % from it with fewer.

## Not yet checked on the host

- Raw event codes: run `validate` first. If its verdict says CHECK, find the right codes in `perf list --details` and pass them to the bench with `--raw`.
- Probe names `do_swap_page_profiling`, `hermit_thp_swapin` and `*try_to_free_mem_cgroup_pages`: `validate` lists them. If the reclaim probe matches nothing, bpftrace refuses the whole script.
- `STLB_ENTRIES = 2048` in `lib/exp2.py`, used for the "STLB reach" lines in graph A. Confirm with `cpuid -1 -l 0x18`.
