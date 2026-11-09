import csv
from collections import defaultdict

# Path to your CSV
csv_file = "results/macro_trials.csv"

rows = list(csv.DictReader(open(csv_file)))
by_cfg = defaultdict(lambda: {"swp": [], "ev": [], "trials": []})

for r in rows:
    cfg = f"{r['mode']}_{r['sharing']}_{r['run_type']}"
    by_cfg[cfg]["swp"].append(float(r["c_swapin_ms"]))
    by_cfg[cfg]["ev"].append(float(r["py_evict_ms"]))
    trial_num = r.get("iteration") or r.get("trial_id") or "?"
    by_cfg[cfg]["trials"].append((trial_num, float(r["py_evict_ms"]), float(r["c_swapin_ms"])))

for cfg, d in sorted(by_cfg.items()):
    print(f"\n=== {cfg} (n={len(d['ev'])}) ===")
    print(f"  Evict (ms) : min={min(d['ev']):.2f}, max={max(d['ev']):.2f}")
    print(f"  SwapIn (ms): min={min(d['swp']):.2f}, max={max(d['swp']):.2f}")
    print("  Per-trial breakdown (trial, evict_ms, swapin_ms):")
    for t_id, ev, swp in d["trials"]:
        print(f"    Trial {t_id:>2}: evict = {ev:>7.2f} ms | swapin = {swp:>7.2f} ms")