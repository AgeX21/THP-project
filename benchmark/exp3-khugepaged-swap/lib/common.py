"""
Shared helpers for the experiment-3 harness (runs as root, standard library only) and
the analysis code (lib/exp3.py).

    RESULTS_DIR   results directory the analysis reads (default: newest results/sweep_<ts>/)
"""

import atexit
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# lib/ -> exp3-khugepaged-swap/ -> benchmark/ -> <repo root>
EXP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EXP_DIR.parents[1]
RESULTS_ROOT = EXP_DIR / "results"
FIGURES_ROOT = EXP_DIR / "figures"
PRINT_STATE = REPO_ROOT / "bash/print-state.sh"
GAPBS = REPO_ROOT / "benchmark/gapbs/suite"
SWEEPS = ("sweep",)


def give_back(*paths) -> None:
    """When running as root, hand files back to the repo owner."""
    if os.geteuid() == 0:
        subprocess.run(["chown", "-R", f"--reference={REPO_ROOT}", "--", *map(str, paths)], check=False)


def new_results_dir(label: str) -> Path:
    """results/<label>_<timestamp>/, handed back to the repo owner at exit (also on Ctrl-C)."""
    path = RESULTS_ROOT / f"{label}_{time.strftime('%Y%m%d_%H%M%S')}"
    path.mkdir(parents=True, exist_ok=True)
    atexit.register(give_back, RESULTS_ROOT, path)
    return path


def results_dirs(sweep: str = None):
    """Every results directory (of one sweep), oldest first."""
    pat = re.compile(rf"({sweep or '|'.join(SWEEPS)})_\d{{8}}_\d{{6}}")
    found = [d for d in RESULTS_ROOT.glob("*") if d.is_dir() and pat.fullmatch(d.name)]
    return sorted(found, key=lambda d: d.name[-15:])


def results_dir(sweep: str = None, name: str = None) -> Path:
    """`name` (a path or a directory name in results/), else $RESULTS_DIR, else the newest run."""
    given = name or os.environ.get("RESULTS_DIR")
    if given:
        for p in (Path(given), RESULTS_ROOT / given, EXP_DIR / given):
            if p.is_dir():
                return p.resolve()
        sys.exit(f"Error: {given} is not a directory")
    found = results_dirs(sweep)
    if not found:
        sys.exit(f"Error: no {sweep or ''} run in {RESULTS_ROOT}")
    return found[-1]


def figures_dir(results: Path) -> Path:
    out = FIGURES_ROOT / results.name
    out.mkdir(parents=True, exist_ok=True)
    return out


def _num(v: str):
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def parse_tick(line: str):
    """'TICK ns=.. key=val ..' (khugepaged.bt) -> dict, or None."""
    if not line.startswith("TICK "):
        return None
    out = {}
    for kv in line.split()[1:]:
        k, _, v = kv.partition("=")
        if v:
            out[k] = _num(v)
    return out


TRIAL_RE = re.compile(r"^Trial Time:\s*([0-9.]+)")
GAPBS_TIME_RE = re.compile(r"^(Generate|Build|Read|Trial|Average) Time:\s*([0-9.]+)")
