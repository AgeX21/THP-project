# Why does BFS thrash with THP swap-in + keep-swap?

Campaign `dec24` (server10, Hermit 5.14-rc5, RDMA swap, 200 Gb/s link). BFS with
`thp-swapin-keep` is 7-46x slower than `thp-swapin` and reads 17-46 TB per sweep.
Question: is that a bug in the implementation, a setup problem, or the behaviour
of the workload?

## Verdict

**Behaviour, not a bug.** The keep-swap patch does what an ideal LRU managing
memory in 2 MB units would do with BFS's access pattern. An exact LRU replay of
the BFS accesses predicts the measured reads to within 5% at limits from 10% to 70%
(table below). BFS touches a 2 MB region of its neighbour lists only a few
times (about 4 pages out of 512 at the 50% limit) before the region is evicted,
so a 2 MB swap-in reads 20-270x more than a 4 KB one.

The surprise is the other way round: `thp-swapin` *without* keep-swap avoids the
thrash only because many of its regions fall back to 4 KB pages for good. A
region faulted while its old copy is still being written back takes the 4 KB
path, and Hermit's 4 KB path never lets it become a THP again. Keep-swap makes
eviction free (clean pages, no write-back), that window disappears, every region
stays 2 MB, and BFS pays 2 MB per access. Keep-swap removed an accidental split
policy.

## 1. Ruled out (setup and implementation)

| Suspect | Check | Result |
|---|---|---|
| Wrong flags | `flags.txt` of every keep sweep | `thp_swapin=Y keep_swap=Y khugepaged off`, as intended |
| Swap full (`vm_swap_full`, slot leak) | `/proc/swaps`, cgroup swap samples | 48 GB device, BFS footprint 5.15 GB: never near half full |
| Hermit async reclaim over-reclaiming clean pages (its watermark grows every 1 ms, fed only by 4 KB refaults) | memcg anon / limit during the run | keep runs at 91-99% of the limit, the same as the other configs: no over-reclaim |
| Hermit fast rmap (`vpage`) misreading a PMD's accessed bit | `hermit_addr_vma_walk_nolock()` | `mm_find_pmd()` returns NULL for a PMD-mapped THP, so THPs take the normal `page_referenced()` |
| Hermit reclaim splitting THPs | `hermit_shrink_page_list()` | splits only THPs with no PMD mapping; `thp_swpout_fallback` = 0 for the whole campaign |
| Keep-swap patch logic | review of `swap_entries_to_swapcache()`, PMD clean/read-only mapping, `reuse_swap_page()` on write, `put_swap_page()` with the cluster re-marked huge | consistent; counters agree: `thp_swpin_clean` = 99.9% of `thp_swpin`, swap-out = only the dirtied data |
| LRU placement of swapped-in THPs | exact LRU replay (section 2) | the kernel matches an ideal LRU: LRU placement is not the problem |

## 2. The decisive test: exact LRU replay of the BFS accesses

`sim/trace_sim.cc` is a single-threaded copy of GAPBS `bfs.cc` and `pr.cc` on the
same graph (`-u 25`, same sources) in which every load and store of a graph or
per-trial array goes through an exact LRU stack-distance simulator, at 4 KB and at
2 MB granularity (Mattson: one pass gives every cache size). Freed per-trial
arrays leave the cache; the graph starts swapped out, new arrays start as
zero-fill. No kernel, no cgroup, no root: it ran on server10 as a normal user.

BFS, GB read per warm trial (trials 2-16), measured = link rx at 8 threads:

| limit | ideal LRU 4 KB | `never` measured | ideal LRU 2 MB | `thp-swapin-keep` measured | keep / ideal 2 MB | ideal 2 MB / 4 KB |
|---|---|---|---|---|---|---|
| 10% | 11.3 | 10.8 | 3112 | 2877 | 0.92 | 274x |
| 20% | 9.2 | 8.9 | 2094 | 2088 | 1.00 | 227x |
| 30% | 8.2 | 7.9 | 1681 | 1742 | 1.04 | 204x |
| 40% | 7.4 | 7.0 | 1396 | 1417 | 1.02 | 189x |
| 50% | 6.5 | 6.3 | 1124 | 1077 | 0.96 | 174x |
| 60% | 5.4 | 5.6 | 852 | 868 | 1.02 | 158x |
| 70% | 4.2 | 4.2 | 580 | 610 | 1.05 | 138x |
| 80% | 3.0 | 3.8 | 307 | 345 | 1.12 | 103x |
| 90% | 1.8 | 1.2 | 36 | 56 | 1.56 | 20x |

(`thp-swapin` without keep reads 5.6-14.5 GB per warm trial: 1.1-3.3x the ideal 4 KB
LRU, nowhere near 2 MB.)

Both kernel paths land on the ideal LRU of their granularity. At 80-90% the limit
is close to the footprint, and memory the replay does not model (page tables,
stacks, the 4 KB swap cache) matters most. Keep-swap at 48 threads reads the same
as at 8 (2125 vs 2088 GB at 20%), so it is not a concurrency artefact.

PR control (3 replayed trials, 4 iterations each, as GAPBS converges): the ideal
2 MB and 4 KB LRUs read the same (18.4-19.1 GB per warm trial at every limit,
ratio 1.00), because every PR region is touched completely in every residency
(> 96% of residencies touch all 512 pages, at every limit). Measured keep-swap:
13-27 GB, 0.71-1.39x the ideal. So the same replay that predicts BFS's 20-274x
predicts PR's 1x, as measured. (At high limits the kernel reads *less* than
LRU, 6-10 GB for `never` at 80-90%: PR is a cyclic scan, where LRU is the
worst possible policy and the kernel's active/inactive lists do better.)

## 3. Why `thp-swapin` without keep escapes

Established from the counters:

- With no memory pressure (100% limit) both THP configs fail the same 1-7% of
  THP swap-ins (concurrent faults on one region reading it twice).
- Under pressure, `thp-swapin` fails 20-85% (more with more threads), keep-swap
  only 2-13% (12-34% at 90%).
- `thp-swapin` keeps 58-97% of its memory huge; keep-swap 99%.

- Every counted fallback did its 2 MB read: `pswpin` = Hermit on-demand 4 KB
  reads + 512 x (`thp_swpin` + `thp_swpin_fallback`) exactly, in every row. So
  no counted fallback is an allocation or memcg charge failure (those exit
  before the read). They are reads lost after the fact: another fault installed
  the THP first, or the PTEs changed during the read.

The difference between the two configs is whether evicting a THP needs a 2 MB
write. In `thp-swapin` every swapped-in THP is mapped dirty, so each eviction
writes 2 MB (the 45-70 Gb/s swap-out ceiling). Two consequences, in order of
likely importance:

1. **The silent 4 KB path during write-back.** While an evicted THP is being
   written, its 512 slots carry `SWAP_HAS_CACHE`. A fault on the region in that
   window fails `swap_entries_exclusive()`, `hermit_thp_swapin()` returns 0
   (counted nowhere) and the fault takes the 4 KB path, mapping one 4 KB page of
   the THP from the swap cache. The region now has a present PTE: it is no
   longer intact.
2. **A longer race window.** The memcg charge of a THP swap-in must reclaim
   2 MB, which here means dirty THPs that need write-back, so the time between
   the "intact" check and the install grows. More threads fault on the same
   region in that window; each reads 2 MB and all but one lose (the 20-85%
   counted fallbacks, rising with threads). This wastes bandwidth; a loser that
   finds the PTEs changed also confirms that a 4 KB fault got in first.

Once a region has had a 4 KB fault, its PTEs are no longer 512 intact swap
entries, so every later fault in it is 4 KB too (with Hermit's readahead). It
does not come back: with `bypass_swapcache` (Hermit's default config) the 4 KB
path frees the slot of each page it maps, so when that page is evicted again it
gets a new slot elsewhere and the region's 512 slots are never contiguous again
(and khugepaged is off).

Under keep-swap, eviction is free: nothing is written, the slots are never under
write-back and the charge is quick, so almost no region gets that first 4 KB
fault. Its 2-13% fallbacks are close to the 1-7% seen with no pressure at all,
which are two threads reading the same region: the loser's retry finds the
winner's THP and nothing splits.

Mechanism 1 is inferred from the code, not measured: the silent exits are not
counted yet (section 7, test 1, counts them as `thp_swpin_skip_excl`).

## 4. Implementation issues found on the way (real, but not the cause)

1. **THP swap-in is serialized.** Keep-swap completes 5,400-6,100 THP swap-ins/s
   whatever the thread count (8 -> 48 threads makes it *slower*), about 95 Gb/s
   on average while short peaks reach 175-195 Gb/s. `hermit_thp_swapin()` takes
   `mmap_write_lock` and flushes the TLB of every CPU of the process for every
   THP, which blocks every other fault of the process. Likely the ceiling; a
   kernel profile would confirm it. Fix directions: keep a PMD-level swap entry
   at swap-out (the PMD swap-entry series), so swap-in replaces one PMD under the
   PMD lock instead of a whole page table; or map the 2 MB page with PTEs under
   `mmap_read_lock`, as upstream mTHP swap-in does.
2. **Duplicate 2 MB reads.** Nothing marks a region as being read, so
   concurrent faulters each read the same 2 MB; the losers count as fallbacks.
   1-7% of THP reads with no pressure, 2-34% under keep-swap. Fix: set
   `SWAP_HAS_CACHE` on the 512 slots (`swapcache_prepare()`) before the read,
   as the 4 KB path does, and make the others wait.
3. **No refault information on the THP path.** The 4 KB path calls
   `hermit_workingset_refault()`; `hermit_thp_swapin()` does not, and keep-swap
   passes `NULL` for the shadow entry to `add_to_swap_cache()`, discarding it.
   It does not matter here (the kernel already matches an ideal LRU), but
   Hermit's adaptive reclaim (`hmt_update_low_watermark()`) is fed only by 4 KB
   refault distances, so it sees nothing of THP traffic.

## 5. What the data says for a policy

Density per residency (replay, LRU of 2 MB regions sized to the limit, warm
trials): 4 KB pages touched in a region between being swapped in and evicted.

| array (BFS) | size | 90% limit | 50% limit | 10% limit | written? |
|---|---|---|---|---|---|
| neighbour lists | 4.3 GB (84%) | 102 of 512 | 4 | 2 | never |
| vertex offsets | 0.27 GB | 442 | 291 | 3 | never |
| `parent` | 0.13 GB | 497 | 485 | 30 | yes, almost all |
| queue | 0.13 GB | 503 | 503 | 35 | half |
| over a whole trial | | every region touched (>98% touch all 512 pages) | | | |

1. **Density is a property of time, not of the region.** Over a trial, every
   BFS region is touched completely; within one residency, almost none is.
   The window that matters is how long a region stays in memory, which shrinks
   with the limit. Any policy must measure density over the residency window,
   not over the run.
2. **One process holds both kinds.** In BFS the neighbour lists should be 4 KB
   under almost any pressure; `parent` and the queue should stay 2 MB
   down to ~20% (dense and dirty). In PR every array is dense at every limit
   (> 96% of residencies touch all 512 pages): always 2 MB. "Which pages to hold
   together" is at least a per-array, better a per-region decision.
3. **Sparse is very predictable, dense is not.** A region that was sparse
   (<= 15 pages) in its last residency is sparse again 99.6% (50% limit) and
   99.8% (10%) of the time. A dense residency is followed by a sparse one 89% of
   the time (BFS alternates whole-graph bottom-up scans with random top-down
   steps). So "split after a sparse residency" is a safe rule; "keep huge after a
   dense one" is not.
4. **The stakes are asymmetric.** With nothing swapped, THP makes BFS 1.24-1.32x
   faster and PR 1.56-1.64x (TLB). Swapping a sparse region in 2 MB units costs
   20-274x more reads. Getting a sparse region wrong costs far more than
   getting a dense one wrong.
5. **Write-back is a separate decision.** Keep-swap cut PR's swap-out from
   230-320 GB to 7-12 GB, and BFS dirties only 0.06-0.4% of what it swaps in. Keeping the clean
   copy is worth doing whatever the granularity; it should not be tied to
   swapping in at 2 MB.
6. **The accidental policy already works.** `thp-swapin` without keep
   reaches 1.1-3.3x the ideal 4 KB reads by splitting regions that are faulted
   again soon after eviction, which is a crude "split what comes back quickly"
   rule. A deliberate version should do better.

## 6. Data needed

### For a simple policy (split a region after a sparse residency)

Rule: a region comes back as 2 MB unless its last residency touched fewer than
T of its 4 KB pages; then it comes back 4 KB and stays 4 KB until it looks
dense again (k 4 KB faults within a window -> read the rest as 2 MB, the slots
are still contiguous).

| data | why | how |
|---|---|---|
| touched pages per residency, per region | the signal itself | replay (done for BFS; PR running); in the kernel a PMD has one accessed bit, so count 4 KB faults per swap cluster while a region is 4 KB, or map new THPs with PTEs for a sampling period |
| stability of that count across residencies | does history predict? | replay `_predict.csv` (done) |
| cost of one 4 KB vs one 2 MB swap-in, and the rate limits of each path | where the threshold T sits | fault latency histogram per path (needs bpftrace/perf, root); the 4 KB plateau (~26 Gb/s) and the THP ceiling (~5.5k/s) from this campaign |
| fallback reasons in `hermit_thp_swapin()` | what splits regions today | counters patch (below) |
| reads with the rule vs always-4K / always-2M | does it win? | variable-size LRU replay at the campaign limits (next step: extend `trace_sim`), then the kernel rule |

### For a more complex policy (cost model per region)

Everything above, plus:

| data | why |
|---|---|
| TLB misses per region (PEBS `MEM_LOAD_RETIRED.STLB_MISS` data addresses) | the benefit side: which regions earn their 2 MB |
| access frequency and recency per region over time (refault distance per region; the THP path must record shadow entries) | hot dense regions stay huge, cold ones get split first |
| dirty 4 KB pages per residency | a region with few dirty pages could be written back as 4 KB |
| phase information (BFS top-down vs bottom-up) | the same region is dense in one phase and sparse in the next |
| link utilisation and both paths' ceilings | when the link is saturated, read amplification costs more |
| more workloads with dense random access (e.g. key-value, XSBench) | BFS and PR are two corners only |

## 7. Tests that need root (for the user to run)

In order of value:

1. **Fallback-reason counters**: `hermit/patches/hermit-thp-swapin-debug.patch`
   (apply after the keep-swap patch, rebuild). New `/proc/vmstat` counters:
   `thp_swpin_skip_ptes` / `_skip_excl` (THP swap-in not tried: region no longer
   intact / slots shared or in the swap cache), `thp_swpin_fb_alloc` / `_charge` /
   `_io` / `_vma` / `_pmd` (another fault installed the THP first) / `_recheck`,
   and the microseconds spent in the charge, the read, waiting for and holding
   `mmap_write_lock`. It applies to the deployed tree and both files compile
   with the kernel's flags (checked on server10, tree untouched). One sweep of
   BFS 8 threads at 90/50/10%, `thp-swapin` and `thp-swapin-keep`, settles
   section 3 and issue 4.1 at once. To record them, add the new names to
   `THP_VMSTAT_KEYS` in `harness/run-gapbs-tlb.sh` (absent keys read as 0, so
   the harness still works on a kernel without the patch).
2. **Kernel profile of a keep-swap sweep** (no rebuild):
   `perf record -a -g -- sleep 20` during BFS keep at 50%. If the time is in
   `rwsem_down_write_slowpath` and `smp_call_function_many_cond`, issue 4.1 is
   confirmed.
3. **memory.stat deltas per run** (harness change only): `workingset_*`,
   `pgactivate`, `pgdeactivate`, `pgscan`, `pgsteal`, `thp_*` before and after
   each limit. Cheap, and useful for every later campaign.

## Files

- `sim/trace_sim.cc`, `sim/run_sim.sh`: the replay (user space, ~16 s per BFS trial).
- `sim/out2/`: replay output (`*_misses.csv`, `*_density.csv`, `*_predict.csv`).
