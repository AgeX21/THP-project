import pandas as pd
from pathlib import Path

DIRECTORIES = {
    "Read": Path("results_read"),
    "Write": Path("results_write"),
}

INPUT_FILE = "macro_trials.csv"
OUTPUT_FILE = "combined_inspection.csv"

# Keep experimental dimensions, measurements, and useful diagnostic counters.
COLUMNS = [
    "trial_id",
    "iteration",
    "mode",
    "sharing",
    "access",
    "run_type",
    "rw",
    "threads",
    "size_mb",
    "wss_mb",

    # Main measurements
    # "py_pop_ms",
    "c_pop_ms",
    "py_evict_ms",
    # "py_swapin_ms",
    "c_swapin_ms",
    "py_total_ms",

    # Timeout information
    "evict_timed_out",

    # Memory / swap diagnostics
    # "anon_before_mb",
    # "anon_after_mb",
    # "cycles",
    # "instructions",
    # "ipc",
    # "pgmajfault",
    # "pswpin",
    # "pswpout",
    # "thp_fault_alloc",
    # "thp_split_page",
    # "thp_swpout_fallback",
]

frames = []

for source, directory in DIRECTORIES.items():
    path = directory / INPUT_FILE

    if not path.exists():
        print(f"[!] Missing: {path}")
        continue

    df = pd.read_csv(path)

    available = [c for c in COLUMNS if c in df.columns]
    missing = sorted(set(COLUMNS) - set(available))

    df = df[available].copy()

    if missing:
        print(f"[!] {source}: missing columns: {missing}")

    frames.append(df)
    print(f"[+] {source}: {len(df)} rows")

if not frames:
    raise RuntimeError("No input CSV files found.")

combined = pd.concat(frames, ignore_index=True, sort=False)

combined.to_csv(OUTPUT_FILE, index=False)

print(f"\n[+] Wrote {len(combined)} rows to {OUTPUT_FILE}")