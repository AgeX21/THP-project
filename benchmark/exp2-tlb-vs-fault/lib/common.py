"""
Shared helpers for the experiment-2 harness (runs as root, standard library only) and
the analysis code (lib/exp2.py).

    RESULTS_DIR   results directory the analysis reads (default: newest results/<sweep>_<ts>/)
"""

import atexit
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# lib/ -> exp2-tlb-vs-fault/ -> benchmark/ -> <repo root>
EXP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EXP_DIR.parents[1]
RESULTS_ROOT = EXP_DIR / "results"
FIGURES_ROOT = EXP_DIR / "figures"
PRINT_STATE = REPO_ROOT / "bash/print-state.sh"
SWEEPS = ("footprint", "pressure", "reuse")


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


# --- tlb_bench output ---------------------------------------------------------

def _num(v: str):
    if v == "nan":
        return float("nan")
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def parse_bench(text: str) -> dict:
    """RESULT key=value lines -> dict; READY line -> ready_* keys; OPHIST -> 'ophist'."""
    out = {}
    for line in text.splitlines():
        if line.startswith("RESULT ") or line.startswith("READY "):
            prefix = "ready_" if line.startswith("READY ") else ""
            for kv in line.split()[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    out[prefix + k] = _num(v)
        elif line.startswith("OPHIST"):
            out["ophist"] = " ".join(line.split()[1:])
    return out


# --- bpftrace output ----------------------------------------------------------

_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}


def _bound(s: str) -> float:
    s = s.strip()
    if s in ("...", ""):
        return float("inf")
    if s[-1] in _UNITS:
        return float(s[:-1]) * _UNITS[s[-1]]
    return float(s)


def parse_bpftrace(text: str) -> dict:
    """{"scalars": {name: int}, "hists": {name: [[low, high, count], ...]}} (high may be inf)."""
    scalars, hists, cur = {}, {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^@(\w+):\s*(-?\d+)$", line)
        if m:
            scalars[m.group(1)] = int(m.group(2))
            cur = None
            continue
        m = re.match(r"^@(\w+):$", line)
        if m:
            cur = m.group(1)
            hists[cur] = []
            continue
        if cur:
            m = re.match(r"^[\[(]\s*([^,]+?)\s*,\s*([^\])]+?)\s*[\])]\s+(\d+)", line)
            if m:
                lo = m.group(1)
                lo = float("-inf") if lo == "..." else _bound(lo)
                hists[cur].append([lo, _bound(m.group(2)), int(m.group(3))])
    return {"scalars": scalars, "hists": hists}
