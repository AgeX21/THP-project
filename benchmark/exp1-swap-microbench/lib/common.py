"""
Shared helpers for the experiment-1 harness and analysis scripts.

Scripts in harness/ and analysis/ add this directory to sys.path:

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
    import common

Paths can be overridden with environment variables:
    HERMIT         Hermit checkout           (default: <repo>/hermit)
    FLAMEGRAPH_DIR Brendan Gregg FlameGraph  (default: ~/FlameGraph)
    RESULTS_DIR    results directory analysis scripts read (default: the newest run of
                   the matching type in results/)
"""

import atexit
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

# lib/ -> exp1-swap-microbench/ -> benchmark/ -> <repo root>
REPO_ROOT = Path(__file__).resolve().parents[3]

HERMIT_CGROUP = Path("/sys/fs/cgroup/hermit")
HERMIT_DIR = Path(os.environ.get("HERMIT", REPO_ROOT / "hermit"))
SYSCALLER_PY = HERMIT_DIR / "linux-5.14-rc5/tools/hermit/syscaller.py"
FLAMEGRAPH_DIR = Path(os.environ.get("FLAMEGRAPH_DIR", Path.home() / "FlameGraph"))

EXP_DIR = Path(__file__).resolve().parents[1]
RESULTS_ROOT = EXP_DIR / "results"          # every run goes to results/<type>_<timestamp>/
PRINT_STATE = REPO_ROOT / "bash/print-state.sh"


def give_back(*paths) -> None:
    """When running as root, hand files back to the repo owner (no sudo needed later)."""
    if os.geteuid() == 0:
        subprocess.run(["chown", "-R", f"--reference={REPO_ROOT}", "--", *map(str, paths)], check=False)


def new_results_dir(label: str = "experiments", path=None) -> Path:
    """Create results/<label>_<timestamp>/ (or `path`). On exit (also Ctrl-C or a crash)
    everything in the experiment directory and `path` is handed back to the repo owner."""
    if path is None:
        path = RESULTS_ROOT / f"{label}_{time.strftime('%Y%m%d_%H%M%S')}"
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    path = path.resolve()
    atexit.register(give_back, EXP_DIR, path)
    return path


def results_dir(label: str = "") -> Path:
    """Results directory to analyse: $RESULTS_DIR, else the newest results/<label>_<timestamp>/.
    No label means a main run (experiments_ or sweep_). Older results_... names count too."""
    if os.environ.get("RESULTS_DIR"):
        given = Path(os.environ["RESULTS_DIR"])
        for p in (given, RESULTS_ROOT / given, EXP_DIR / given):
            if p.is_dir():
                return p.resolve()
        sys.exit(f"Error: RESULTS_DIR={given} is not a directory")
    kind = {"": "(experiments|sweep|results)", "flamegraph": "(results_)?flamegraph(_4k|_thp)?"}.get(
        label, f"(results_)?{label}")
    pat = re.compile(rf"{kind}_\d{{8}}_\d{{6}}")
    dirs = [d for d in RESULTS_ROOT.glob("*") if d.is_dir()]
    found = sorted((d for d in dirs if pat.fullmatch(d.name)), key=lambda d: d.name[-15:])
    if not found:
        sys.exit(f"Error: no {label or 'main'} run found in {RESULTS_ROOT}. Choose one with "
                 f"RESULTS_DIR=<dir>: {', '.join(sorted(d.name for d in dirs))}")
    return found[-1]


def figures_dir(results: Path) -> Path:
    """figures/<results dir name>/, so figures from different runs never mix."""
    out = EXP_DIR / "figures" / results.name
    out.mkdir(parents=True, exist_ok=True)
    return out


_UNITS = {
    "K": 1024.0, "k": 1024.0,
    "M": 1024.0 ** 2, "m": 1024.0 ** 2,
    "G": 1024.0 ** 3, "g": 1024.0 ** 3,
}


def parse_bound(val_str: str) -> float:
    """Parse a bpftrace histogram bound such as '256', '4K' or '1M' into a number."""
    val_str = val_str.strip()
    if not val_str:
        return 0.0
    if val_str[-1] in _UNITS:
        return float(val_str[:-1]) * _UNITS[val_str[-1]]
    return float(val_str)


def format_ns_human(ns: float) -> str:
    if ns >= 1_000_000_000:
        return f"{ns / 1_000_000_000:.3f} s"
    if ns >= 1_000_000:
        return f"{ns / 1_000_000:.2f} ms"
    if ns >= 1_000:
        return f"{ns / 1_000:.2f} us"
    return f"{ns:.1f} ns"


_PERF_EVENTS = {
    "cycles": "cycles",
    "cycles:k": "cycles_kernel",
    "instructions": "instructions",
    "L1-icache-load-misses": "L1-icache-load-misses",
    "raw_syscalls:sys_enter": "syscalls",
}


def parse_perf_text(text: str) -> Dict[str, Any]:
    """Extract counters from `perf stat` output by exact event name (so `cycles`
    never matches the `cycles:k` line). Also derives IPC."""
    metrics: Dict[str, Any] = {v: None for v in _PERF_EVENTS.values()}
    metrics["ipc"] = None
    for line in text.splitlines():
        m = re.match(r"\s*([\d,]+)\s+(\S+)", line)
        if not m:
            continue
        key = _PERF_EVENTS.get(m.group(2))
        if key and metrics[key] is None:
            metrics[key] = int(m.group(1).replace(",", ""))

    if metrics["cycles"] and metrics["instructions"] and metrics["cycles"] > 0:
        metrics["ipc"] = round(metrics["instructions"] / metrics["cycles"], 2)
    return metrics


def parse_perf_file(file_path: Path) -> Dict[str, Any]:
    if not file_path.exists():
        return parse_perf_text("")
    return parse_perf_text(file_path.read_text(errors="ignore"))


def parse_bpftrace_text(text: str, include_human: bool = False) -> Dict[str, Any]:
    """
    Parse bpftrace output into {"counters": {name: int}, "histograms": {name: {...}}}.

    Each histogram has invocations, min_time_ns, max_time_ns (sums of bucket bounds
    weighted by count), est_mean_ns, mode_bucket and the raw buckets. With
    include_human=True, *_human string fields are added as well.
    """
    counters: Dict[str, int] = {}
    raw: Dict[str, List[tuple]] = {}
    current_map = None

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        # Scalar counter: @name: 1234
        m = re.match(r"^@([a-zA-Z0-9_]+):\s*(\d+)$", line)
        if m:
            counters[m.group(1)] = int(m.group(2))
            current_map = None
            continue

        # Histogram header: @name:
        m = re.match(r"^@([a-zA-Z0-9_]+):", line)
        if m:
            current_map = m.group(1)
            raw.setdefault(current_map, [])
            continue

        # Histogram bucket: [256, 512) 95977 |@@@@|
        if current_map:
            m = re.match(r"^\[\s*([0-9A-Za-z.]+)\s*,\s*([0-9A-Za-z.]+)\s*[\)\]]\s+(\d+)", line)
            if m:
                raw[current_map].append((m.group(1), m.group(2), int(m.group(3))))

    histograms: Dict[str, Any] = {}
    for name, buckets in raw.items():
        total = 0
        min_ns = 0.0
        max_ns = 0.0
        mode_bucket = "N/A"
        mode_count = -1
        parsed = []

        for low_s, high_s, count in buckets:
            total += count
            min_ns += parse_bound(low_s) * count
            max_ns += parse_bound(high_s) * count
            parsed.append({"range": f"[{low_s}, {high_s})", "count": count})
            if count > mode_count and count > 0:
                mode_count = count
                mode_bucket = f"[{low_s}, {high_s})"

        est_mean = (min_ns + max_ns) / 2.0 if total > 0 else 0.0
        entry: Dict[str, Any] = {
            "invocations": total,
            "min_time_ns": min_ns,
            "max_time_ns": max_ns,
            "est_mean_ns": est_mean,
        }
        if include_human:
            entry["min_time_human"] = format_ns_human(min_ns)
            entry["max_time_human"] = format_ns_human(max_ns)
            entry["est_mean_human"] = format_ns_human(est_mean)
        entry["mode_bucket"] = mode_bucket
        entry["buckets"] = parsed
        histograms[name] = entry

    return {"counters": counters, "histograms": histograms}


def parse_bpftrace_file(file_path: Path, include_human: bool = True) -> Dict[str, Any]:
    if not file_path.exists():
        return {"counters": {}, "histograms": {}}
    return parse_bpftrace_text(file_path.read_text(errors="ignore"), include_human=include_human)
