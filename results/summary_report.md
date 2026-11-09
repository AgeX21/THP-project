# Overhead of Swap Operations: Analysis Report

## 1. Instrumentation Observer Effect Validation

| Configuration | Metric | Bare Run | Instrumented Run | Overhead (Δ%) |
| :--- | :--- | :--- | :--- | :--- |
| 4k_private | `cycles` | 2,910,277,231 | 3,081,795,281 | **+5.89%** |
| 4k_private | `instructions` | 1,783,371,629 | 2,675,845,662 | **+50.04%** |
| 4k_private | `L1-icache-load-misses` | 9,760,131 | 63,131,409 | **+546.83%** |
| 4k_shared | `cycles` | 2,878,418,436 | 3,101,372,785 | **+7.75%** |
| 4k_shared | `instructions` | 1,794,860,782 | 2,710,395,824 | **+51.01%** |
| 4k_shared | `L1-icache-load-misses` | 9,752,228 | 51,784,123 | **+431.00%** |
| thp_private | `cycles` | 2,863,520,229 | 3,142,479,172 | **+9.74%** |
| thp_private | `instructions` | 1,784,219,721 | 2,722,495,040 | **+52.59%** |
| thp_private | `L1-icache-load-misses` | 9,766,324 | 62,905,835 | **+544.11%** |
| thp_shared | `cycles` | 2,894,846,143 | 3,128,594,067 | **+8.07%** |
| thp_shared | `instructions` | 1,813,268,575 | 2,725,501,433 | **+50.31%** |
| thp_shared | `L1-icache-load-misses` | 9,766,476 | 59,371,598 | **+507.91%** |

## 2. In-Kernel Swap Latency Breakdown and Time Bounds

| Configuration | Function Probed | Invocations | Bounded Duration `[T_min, T_max)` | Est. Mean Duration | Peak Mode Bucket |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 4k_private | `split_huge_page_to_list` | 0 | `[0 ns, 0 ns)` | **0.00 ns** | `N/A` |
| 4k_private | `add_to_swap` | 97,663 | `[27.78 ms, 55.56 ms)` | **41.67 ms** | `[256, 512)` |
| 4k_private | `hermit_readahead` | 262,165 | `[416.24 ms, 832.47 ms)` | **624.35 ms** | `[2K, 4K)` |
| 4k_private | `swapin` | 262,165 | `[593.89 ms, 1.188 s)` | **890.83 ms** | `[2K, 4K)` |
| 4k_private | `unmap` | 262,103 | `[103.06 ms, 206.12 ms)` | **154.59 ms** | `[256, 512)` |
| 4k_private | `writepage` | 97,663 | `[100.00 ms, 200.01 ms)` | **150.01 ms** | `[1K, 2K)` |
| 4k_shared | `split_huge_page_to_list` | 0 | `[0 ns, 0 ns)` | **0.00 ns** | `N/A` |
| 4k_shared | `add_to_swap` | 97,129 | `[27.66 ms, 55.32 ms)` | **41.49 ms** | `[256, 512)` |
| 4k_shared | `hermit_readahead` | 262,164 | `[422.88 ms, 845.76 ms)` | **634.32 ms** | `[2K, 4K)` |
| 4k_shared | `swapin` | 262,164 | `[595.84 ms, 1.192 s)` | **893.76 ms** | `[2K, 4K)` |
| 4k_shared | `unmap` | 262,112 | `[126.83 ms, 253.66 ms)` | **190.25 ms** | `[512, 1K)` |
| 4k_shared | `writepage` | 97,129 | `[100.38 ms, 200.77 ms)` | **150.58 ms** | `[1K, 2K)` |
| thp_private | `add_to_swap` | 97,484 | `[27.76 ms, 55.52 ms)` | **41.64 ms** | `[256, 512)` |
| thp_private | `hermit_readahead` | 262,164 | `[413.38 ms, 826.76 ms)` | **620.07 ms** | `[2K, 4K)` |
| thp_private | `split` | 190 | `[12.45 ms, 24.90 ms)` | **18.68 ms** | `[64K, 128K)` |
| thp_private | `swapin` | 262,164 | `[592.07 ms, 1.184 s)` | **888.11 ms** | `[2K, 4K)` |
| thp_private | `unmap` | 261,752 | `[97.45 ms, 194.89 ms)` | **146.17 ms** | `[256, 512)` |
| thp_private | `writepage` | 97,294 | `[100.54 ms, 201.08 ms)` | **150.81 ms** | `[1K, 2K)` |
| thp_shared | `add_to_swap` | 96,984 | `[27.63 ms, 55.26 ms)` | **41.44 ms** | `[256, 512)` |
| thp_shared | `hermit_readahead` | 262,172 | `[420.72 ms, 841.44 ms)` | **631.08 ms** | `[2K, 4K)` |
| thp_shared | `split` | 189 | `[24.77 ms, 49.55 ms)` | **37.16 ms** | `[128K, 256K)` |
| thp_shared | `swapin` | 262,173 | `[594.87 ms, 1.190 s)` | **892.30 ms** | `[2K, 4K)` |
| thp_shared | `unmap` | 261,914 | `[123.16 ms, 246.33 ms)` | **184.74 ms** | `[512, 1K)` |
| thp_shared | `writepage` | 96,795 | `[100.19 ms, 200.39 ms)` | **150.29 ms** | `[1K, 2K)` |
