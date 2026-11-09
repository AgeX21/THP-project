#!/usr/bin/env python3
"""
parse_evict_comparison.py - Side-by-side latency comparison of 4K vs THP Eviction
"""
import re
from pathlib import Path

OUT_DIR = Path("./results_evict_comparison")

def parse_bounds(val_str):
    mult = {'K': 1024, 'M': 1048576, 'G': 1073741824}
    val_str = val_str.strip()
    if not val_str: return 0.0
    if val_str[-1] in mult: return float(val_str[:-1]) * mult[val_str[-1]]
    return float(val_str)

def parse_bpf(file_path):
    if not file_path.exists(): return {}
    content = file_path.read_text()
    maps = {}
    current_map = None

    for line in content.splitlines():
        line = line.strip()
        hm = re.match(r"^@([a-zA-Z0-9_]+):", line)
        if hm:
            current_map = hm.group(1).replace("_latency_ns", "").replace("_ns", "")
            maps[current_map] = {"min_ns": 0.0, "max_ns": 0.0, "calls": 0, "mode": "N/A", "max_c": -1}
            continue

        if current_map:
            bm = re.match(r"^\[\s*([0-9A-Za-z.]+)\s*,\s*([0-9A-Za-z.]+)\s*[\)\]]\s+(\d+)", line)
            if bm:
                low = parse_bounds(bm.group(1))
                high = parse_bounds(bm.group(2))
                cnt = int(bm.group(3))
                maps[current_map]["calls"] += cnt
                maps[current_map]["min_ns"] += low * cnt
                maps[current_map]["max_ns"] += high * cnt
                if cnt > maps[current_map]["max_c"]:
                    maps[current_map]["max_c"] = cnt
                    maps[current_map]["mode"] = f"[{bm.group(1)}, {bm.group(2)})"

    return maps

k4_maps = parse_bpf(OUT_DIR / "evict_4k.txt")
thp_maps = parse_bpf(OUT_DIR / "evict_thp.txt")

all_funcs = sorted(list(set(list(k4_maps.keys()) + list(thp_maps.keys()))))

print("\n" + "=" * 95)
print("             EVICTION LATENCY BREAKDOWN: 4K vs. 2MB THP (in ms)")
print("=" * 95)
print(f"{'Kernel Function':<25} | {'4K Mean Time':<14} | {'THP Mean Time':<14} | {'Delta (THP - 4K)':<18} | {'THP Calls'}")
print("-" * 95)

for f in all_funcs:
    # Ignore swap-in functions if any leaked
    if "swapin" in f or "readahead" in f: continue

    k4_mean = (k4_maps[f]["min_ns"] + k4_maps[f]["max_ns"]) / 2e6 if f in k4_maps else 0.0
    thp_mean = (thp_maps[f]["min_ns"] + thp_maps[f]["max_ns"]) / 2e6 if f in thp_maps else 0.0
    delta = thp_mean - k4_mean
    calls = thp_maps[f]["calls"] if f in thp_maps else 0

    print(f"{f:<25} | {k4_mean:9.2f} ms   | {thp_mean:9.2f} ms   | {delta:+9.2f} ms ({delta/k4_mean*100:+5.1f}%)" if k4_mean > 0 else f"{f:<25} | {'0.00 ms':<14} | {thp_mean:9.2f} ms   | {delta:+9.2f} ms (NEW)    | {calls:<8}")

print("=" * 95 + "\n")