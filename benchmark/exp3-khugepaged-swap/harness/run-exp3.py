#!/usr/bin/env python3
"""
run-exp3.py - experiment 3 harness: khugepaged configuration vs swap-backed memory.

Workload: GAPBS (default pr, scale 25 uniform, 8 threads on CPUs 0-7) with THP
enabled=always, in the hermit cgroup. One *run* = one fresh GAPBS process:

    set Hermit thp_swapin + khugepaged knobs -> build the graph (no limit)
    -> bpftrace + 1 Hz sampler start -> t = 0: trials start (no limit)
    -> t = --warm-s: memory.max = --budget % of the GAPBS footprint (pressure onset)
    -> fixed work: --trials trials -> total time = end of the last trial

Every run records a time series, so the same sweep feeds both graphs:
    graph 1 (lifecycle): THP events/s over time, pressure onset marked
    graph 2 (daemon configuration): collapses/min, khugepaged swap-in MB/s and total
                                    time vs max_ptes_swap, one line per scan interval

Run from benchmark/exp3-khugepaged-swap, as root:
    sudo python3 harness/run-exp3.py validate
        GAPBS built? khugepaged sysfs writable? Which tracepoints/kprobes exist?
        Does the bpftrace script compile?
    sudo python3 harness/run-exp3.py sweep -n 2
        Defaults: max_ptes_swap 0,32,64,128,256,511 x scan_sleep 100,1000 ms
        (pages_to_scan fixed at 4096) x swap-in off,on, plus a "khugepaged off"
        baseline per swap-in mode. See --help for every list option.

Output: results/sweep_<timestamp>/
    runs.csv        one row per run: knobs (set and read back), timings, trial times,
                    whole-run counter deltas, checks
    timeseries.csv  sampler rows: run, t, /proc/vmstat, khugepaged sysfs, cgroup memory
    bpf.csv         bpftrace TICK rows: run, t, scan results, collapses, khugepaged swap-ins
    bench.log       raw GAPBS / bpftrace output
    flags.txt       command line and machine state (bash/print-state.sh)
"""

import argparse
import csv
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import common  # noqa: E402

CG = Path(os.environ.get("CGROUP", "/sys/fs/cgroup/hermit"))
HMT = Path("/sys/kernel/debug/hermit")
THP = Path("/sys/kernel/mm/transparent_hugepage")
KH = THP / "khugepaged"
BT_TEMPLATE = common.EXP_DIR / "src/khugepaged.bt"

# GAPBS scale-25 uniform footprint used by benchmark/gapbs/harness/run-gapbs.sh as "100 %" (~4.8 GB)
BASE_BYTES = 5153960756
KH_OFF_SLEEP_MS = 3_600_000     # "khugepaged off" baseline: one scan per hour

VMSTAT_KEYS = ["pgfault", "pgmajfault", "pswpin", "pswpout", "thp_fault_alloc", "thp_fault_fallback",
               "thp_collapse_alloc", "thp_collapse_alloc_failed", "thp_split_page", "thp_split_page_failed",
               "thp_deferred_split_page", "thp_split_pmd", "thp_swpout", "thp_swpout_fallback",
               "thp_swpin", "thp_swpin_fallback", "nr_tlb_remote_flush_received"]
KH_COUNTERS = ["pages_collapsed", "full_scans"]
CG_STAT_KEYS = ["anon", "anon_thp", "thp_fault_alloc", "thp_collapse_alloc", "pgmajfault", "workingset_refault_anon"]
TS_FIELDS = (["run", "t", "trials_done", "cg_current", "cg_swap"] + [f"cg_{k}" for k in CG_STAT_KEYS]
             + VMSTAT_KEYS + KH_COUNTERS)
BPF_FIELDS = ["run", "t", "scan_ok", "scan_pmd_null", "scan_ex_none", "scan_ex_swap", "scan_lack_ref",
              "scan_other", "scan_ok_unmapped", "coll_ok", "coll_alloc_fail", "coll_charge_fail", "coll_other",
              "si_calls", "si_fail", "si_pages", "rd_sync", "rd_async"]

PARAM_FIELDS = ["run", "rep", "kernel", "scale", "threads", "trials", "budget_pct", "base_bytes", "limit_bytes",
                "swapin", "khugepaged", "max_ptes_swap", "scan_sleep_ms", "pages_to_scan", "warm_s", "interval_ms"]
READ_FIELDS = ["swapin_flag_read", "speculative_lock_read", "thp_enabled_read", "max_ptes_swap_read",
               "scan_sleep_ms_read", "pages_to_scan_read", "max_ptes_none_read", "alloc_sleep_ms_read",
               "khugepaged_defrag_read"]
OUT_FIELDS = ["build_s", "onset_s", "limit_write_s", "total_s", "trials_done", "trial_times", "bench_rc",
              "timed_out", "bpf_ok", "bpf_dropped", "cg_anon_thp_at_onset", "cg_anon_at_onset",
              "cg_current_max", "oom_kill", "memory_max_events", "error"]
FIELDS = PARAM_FIELDS + READ_FIELDS + OUT_FIELDS + [f"d_{k}" for k in VMSTAT_KEYS + KH_COUNTERS]

def _node0_cpus():
    """CPUs of NUMA node 0 = the benchmark CPUs (bash/setup-cgroup.sh gives them to the hermit cgroup)."""
    cpus = set()
    for part in Path("/sys/devices/system/node/node0/cpulist").read_text().strip().split(","):
        a, _, b = part.partition("-")
        cpus.update(range(int(a), int(b or a) + 1))
    return cpus


NODE0_CPUS = _node0_cpus()
HOUSEKEEPING_CPUS = set(range(os.cpu_count())) - NODE0_CPUS   # every CPU outside node 0

try:
    os.sched_setaffinity(0, HOUSEKEEPING_CPUS)      # harness on housekeeping CPUs (outside node 0)
except (OSError, AttributeError) as e:
    print(f"warning: could not pin the harness to the housekeeping CPUs: {e}")

CHILDREN = []
RESTORE = {}      # sysfs path -> original value, written back at exit


def wr(path: Path, value) -> None:
    with open(path, "w") as f:
        f.write(f"{value}\n")


def rd(path: Path, default="n/a") -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return default


def picked(path: Path) -> str:
    """'always [madvise] never' -> 'madvise'."""
    s = rd(path)
    return s[s.find("[") + 1:s.find("]")] if "[" in s else s


def set_knob(path: Path, value) -> None:
    if path not in RESTORE:
        RESTORE[path] = picked(path) if path.name in ("enabled", "defrag") and path.parent == THP else rd(path)
    wr(path, value)


def restore_knobs() -> None:
    for path, value in RESTORE.items():
        try:
            wr(path, value)
        except OSError as e:
            print(f"warning: could not restore {path} to {value}: {e}")


def reset_limits() -> None:
    for f in ("memory.max", "memory.high"):
        try:
            wr(CG / f, "max")
        except OSError:
            pass


def cleanup(*_):
    for p in CHILDREN:
        if p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
    reset_limits()
    restore_knobs()
    print("\n[!] interrupted: children killed, cgroup limits reset, khugepaged knobs restored")
    sys.exit(1)


signal.signal(signal.SIGINT, cleanup)
signal.signal(signal.SIGTERM, cleanup)


def vmstat() -> dict:
    out = {}
    for line in Path("/proc/vmstat").read_text().splitlines():
        k, _, v = line.partition(" ")
        if k in VMSTAT_KEYS or k == "nr_writeback":
            out[k] = int(v)
    return out


def kv_file(path: Path) -> dict:
    out = {}
    for line in rd(path, "").splitlines():
        p = line.split()
        if len(p) == 2:
            try:
                out[p[0]] = int(p[1])
            except ValueError:
                pass
    return out


def num(path: Path) -> int:
    v = rd(path, "-1")
    return -1 if v == "max" else int(v) if v.lstrip("-").isdigit() else -1


def wait_writeback(timeout=30.0) -> None:
    t0 = time.time()
    while vmstat().get("nr_writeback", 0) > 0 and time.time() - t0 < timeout:
        time.sleep(0.05)


def reset_environment() -> None:
    reset_limits()
    subprocess.run(["sync"], check=False)
    wr("/proc/sys/vm/drop_caches", 3)
    wait_writeback()
    time.sleep(0.5)


class Proc:
    """A child whose output lines (with arrival times) are read by threads."""

    def __init__(self, cmd, env=None, stdin=False):
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                                  env=env, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL)
        CHILDREN.append(self.p)
        self.lines, self.err, self.q = [], [], queue.Queue()
        threading.Thread(target=self._pump, args=(self.p.stdout, True), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.p.stderr, False), daemon=True).start()

    def _pump(self, stream, is_out):
        for line in stream:
            (self.lines if is_out else self.err).append(line)
            self.q.put((time.monotonic(), line))
        if is_out:
            self.q.put((time.monotonic(), None))

    def wait_for(self, marker: str, timeout: float):
        end = time.time() + timeout
        while time.time() < end:
            try:
                _, line = self.q.get(timeout=min(1.0, max(0.01, end - time.time())))
            except queue.Empty:
                continue
            if line is None:
                return None
            if marker in line:
                return line
        return None

    def send(self, text: str) -> None:
        self.p.stdin.write(text)
        self.p.stdin.flush()

    def finish(self, timeout: float, sig=None):
        if sig is not None and self.p.poll() is None:
            try:
                self.p.send_signal(sig)
            except OSError:
                pass
        try:
            self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        time.sleep(0.2)
        if self.p in CHILDREN:
            CHILDREN.remove(self.p)
        return self.p.returncode

    @property
    def out(self):
        return "".join(self.lines)

    @property
    def stderr(self):
        return "".join(self.err)


class Sampler(threading.Thread):
    """Reads vmstat, khugepaged sysfs and cgroup memory every `interval` seconds."""

    def __init__(self, run: int, interval: float, t0_ref: list, trials_done: list):
        super().__init__(daemon=True)
        self.run_id, self.interval, self.t0_ref, self.trials_done = run, interval, t0_ref, trials_done
        self.rows, self.stop_ev = [], threading.Event()

    def sample(self):
        now = time.monotonic()
        row = {"run": self.run_id, "t": round(now - self.t0_ref[0], 3), "trials_done": self.trials_done[0],
               "cg_current": num(CG / "memory.current"), "cg_swap": num(CG / "memory.swap.current")}
        st = kv_file(CG / "memory.stat")
        for k in CG_STAT_KEYS:
            row[f"cg_{k}"] = st.get(k, "")
        row.update(vmstat())
        row.pop("nr_writeback", None)
        for k in KH_COUNTERS:
            row[k] = num(KH / k)
        self.rows.append(row)

    def run(self):
        nxt = time.monotonic()
        while not self.stop_ev.is_set():
            self.sample()
            nxt += self.interval
            self.stop_ev.wait(max(0.0, nxt - time.monotonic()))
        self.sample()


# --- bpftrace ---------------------------------------------------------------------

def probe_exists(probe: str) -> bool:
    r = subprocess.run(["bpftrace", "-l", probe], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return bool(r.stdout.strip())


_PROBE_CACHE = {}


def bt_script(interval_ms: int):
    """Template with __INTERVAL_MS__ filled and blocks of missing probes removed."""
    blocks, dropped = [], []
    for block in BT_TEMPLATE.read_text().split("\n\n"):
        first = block.strip().splitlines()[0] if block.strip() else ""
        if first.startswith("// needs:"):
            probe = first.split(":", 1)[1].strip()
            if probe not in _PROBE_CACHE:
                _PROBE_CACHE[probe] = probe_exists(probe)
            if not _PROBE_CACHE[probe]:
                dropped.append(probe)
                continue
        blocks.append(block)
    return "\n\n".join(blocks).replace("__INTERVAL_MS__", str(interval_ms)), dropped


# --- one run ----------------------------------------------------------------------

def configure(t: dict) -> dict:
    """Hermit flags + THP/khugepaged knobs for this run; returns what reads back."""
    got = {}
    if (HMT / "thp_swapin").exists():
        try:
            wr(HMT / "speculative_lock", "N")
            wr(HMT / "thp_swapin", "Y" if t["swapin"] == "on" else "N")
        except OSError as e:
            print(f"warning: cannot set hermit debugfs flags: {e}")
    set_knob(THP / "enabled", "always")
    set_knob(KH / "pages_to_scan", t["pages_to_scan"])
    set_knob(KH / "max_ptes_swap", t["max_ptes_swap"])
    set_knob(KH / "scan_sleep_millisecs", t["scan_sleep_ms"])   # the write also wakes khugepaged
    got["swapin_flag_read"] = rd(HMT / "thp_swapin")
    got["speculative_lock_read"] = rd(HMT / "speculative_lock")
    got["thp_enabled_read"] = picked(THP / "enabled")
    got["max_ptes_swap_read"] = rd(KH / "max_ptes_swap")
    got["scan_sleep_ms_read"] = rd(KH / "scan_sleep_millisecs")
    got["pages_to_scan_read"] = rd(KH / "pages_to_scan")
    got["max_ptes_none_read"] = rd(KH / "max_ptes_none")
    got["alloc_sleep_ms_read"] = rd(KH / "alloc_sleep_millisecs")
    got["khugepaged_defrag_read"] = rd(KH / "defrag")
    return got


def run_one(t: dict, outdir: Path, log, ts_writer, bpf_writer) -> dict:
    row = dict(t)
    reset_environment()
    row.update(configure(t))

    binary = common.GAPBS / t["kernel"]
    cpus = f"0-{t['threads'] - 1}"
    inner = (f'echo $$ > {CG}/cgroup.procs && exec env OMP_NUM_THREADS={t["threads"]} '
             f'taskset -c {cpus} {binary} -u {t["scale"]} -n {t["trials"]} -R 1')
    ev0 = kv_file(CG / "memory.events")
    v_start = vmstat()
    kh_start = {k: num(KH / k) for k in KH_COUNTERS}
    t_launch = time.monotonic()
    b = Proc(["bash", "-c", inner], stdin=True)
    bpf, sampler = None, None
    t0_ref, trials_done = [time.monotonic()], [0]
    times = []
    try:
        if not b.wait_for("Waiting for input", timeout=1800):
            raise RuntimeError("GAPBS did not finish building the graph")
        row["build_s"] = round(time.monotonic() - t_launch, 2)

        script, dropped = bt_script(t["interval_ms"])
        row["bpf_dropped"] = " ".join(dropped)
        (outdir / "khugepaged.bt").write_text(script)
        bpf = Proc(["bpftrace", str(outdir / "khugepaged.bt")])
        if not bpf.wait_for("Attaching", timeout=90):
            raise RuntimeError("bpftrace did not attach: " + bpf.stderr[-500:])
        time.sleep(1.0)

        t0_ref[0] = time.monotonic() + 1.0      # sampler rows before t = 0 are the baseline
        sampler = Sampler(t["run"], t["interval_ms"] / 1000, t0_ref, trials_done)
        sampler.start()
        while time.monotonic() < t0_ref[0]:
            time.sleep(0.01)
        t0 = t0_ref[0]
        b.send("\n")

        limit_thread, onset = None, None
        deadline = t0 + t["max_s"]
        while True:
            now = time.monotonic()
            if t["limit_bytes"] and limit_thread is None and now >= t0 + t["warm_s"]:
                st = kv_file(CG / "memory.stat")
                row["cg_anon_thp_at_onset"], row["cg_anon_at_onset"] = st.get("anon_thp"), st.get("anon")
                onset = now

                def set_limit():
                    wr(CG / "memory.max", t["limit_bytes"])     # reclaims synchronously
                    row["limit_write_s"] = round(time.monotonic() - onset, 3)
                limit_thread = threading.Thread(target=set_limit, daemon=True)
                limit_thread.start()
                row["onset_s"] = round(onset - t0, 3)
            if now > deadline:
                row["timed_out"] = True
                raise RuntimeError(f"run exceeded --max-s {t['max_s']} s")
            try:
                ts, line = b.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            m = common.TRIAL_RE.match(line)
            if m:
                times.append(float(m.group(1)))
                trials_done[0] = len(times)
            if line.startswith("Average Time"):
                row["total_s"] = round(ts - t0, 3)
                break
        row["timed_out"] = row.get("timed_out", False)
        row["bench_rc"] = b.finish(timeout=120)
    except Exception as e:  # noqa: BLE001 - one failed run must not stop the sweep
        row["error"] = str(e)
        print(f"\n  [!] {e}")
        row["bench_rc"] = b.finish(timeout=10, sig=signal.SIGKILL)

    if sampler:
        sampler.stop_ev.set()
        sampler.join(timeout=10)
    if bpf:
        bpf.finish(timeout=60, sig=signal.SIGINT)
        ticks = [common.parse_tick(l) for l in bpf.lines]
        ticks = [x for x in ticks if x]
        row["bpf_ok"] = bool(ticks)
        for x in ticks:
            x["run"] = t["run"]
            x["t"] = round((x.pop("ns") - t0_ref[0] * 1e9) / 1e9, 3)     # bpftrace nsecs = CLOCK_MONOTONIC
            bpf_writer.writerow(x)
    if sampler:
        for r in sampler.rows:
            ts_writer.writerow(r)
        # highest memory.current once the limit write has returned (should stay <= limit)
        if row.get("onset_s") is not None:
            settled = row["onset_s"] + (row.get("limit_write_s") or 0) + 1.0
            cur = [r["cg_current"] for r in sampler.rows
                   if r["t"] >= settled and isinstance(r["cg_current"], int) and r["cg_current"] >= 0]
            row["cg_current_max"] = max(cur) if cur else ""

    ev1 = kv_file(CG / "memory.events")
    row["oom_kill"] = ev1.get("oom_kill", 0) - ev0.get("oom_kill", 0)
    row["memory_max_events"] = ev1.get("max", 0) - ev0.get("max", 0)
    v_end = vmstat()
    for k in VMSTAT_KEYS:
        row[f"d_{k}"] = v_end.get(k, 0) - v_start.get(k, 0)
    for k in KH_COUNTERS:
        row[f"d_{k}"] = num(KH / k) - kh_start[k]
    row["trials_done"] = len(times)
    row["trial_times"] = " ".join(f"{x:.5f}" for x in times)
    reset_limits()

    log.write(f"=== run {t['run']} {t} rc={row.get('bench_rc')} error={row.get('error', '')}\n")
    log.write(b.out + (("--- stderr ---\n" + b.stderr) if b.stderr else ""))
    if bpf:
        log.write("--- bpftrace stderr ---\n" + bpf.stderr)
    log.write("\n")
    log.flush()
    return row


# --- sweep ------------------------------------------------------------------------

def ints(s):
    return [int(x) for x in str(s).split(",") if x.strip()]


def runs_for(args):
    base = dict(kernel=args.kernel, scale=args.scale, threads=args.threads, trials=args.trials,
                budget_pct=args.budget, base_bytes=args.base_bytes, pages_to_scan=args.pages_to_scan,
                warm_s=args.warm_s, interval_ms=args.interval_ms, max_s=args.max_s,
                limit_bytes=0 if args.budget >= 100 else int(args.base_bytes * args.budget / 100))
    out = []
    for si in [s.strip() for s in args.swapin.split(",") if s.strip()]:
        if si not in ("off", "on"):
            sys.exit(f"--swapin takes off,on (got {si!r})")
        if args.baseline:
            out.append(dict(base, swapin=si, khugepaged="off", max_ptes_swap=args.baseline_ptes_swap,
                            scan_sleep_ms=KH_OFF_SLEEP_MS))
        for sl in ints(args.scan_sleep_ms):
            for mps in ints(args.max_ptes_swap):
                if not 0 <= mps <= 511:
                    sys.exit(f"max_ptes_swap must be 0..511 (got {mps})")
                out.append(dict(base, swapin=si, khugepaged="on", max_ptes_swap=mps, scan_sleep_ms=sl))
    return out


def preflight(args):
    if os.geteuid() != 0:
        sys.exit("Error: run as root (cgroup writes, debugfs, sysfs, bpftrace).")
    if not CG.is_dir():
        sys.exit(f"Error: cgroup {CG} missing (bash/setup-cgroup.sh)")
    if not (KH / "max_ptes_swap").exists():
        sys.exit(f"Error: {KH} missing: kernel without THP?")
    binary = common.GAPBS / args.kernel
    if not os.access(binary, os.X_OK):
        print(f"{binary} missing: building it")
        subprocess.run(["make", "-C", str(common.GAPBS), args.kernel], check=True)
    if "on" in args.swapin and not (HMT / "thp_swapin").exists():
        sys.exit(f"Error: {HMT}/thp_swapin missing: not a hermit kernel or debugfs not mounted")


def save_state(outdir: Path):
    state = subprocess.run([str(common.PRINT_STATE)], stdout=subprocess.PIPE, text=True).stdout
    print(state)
    knobs = "\n".join(f"{p}: {rd(p)}" for p in sorted(KH.glob("*")) if p.is_file())
    (outdir / "flags.txt").write_text(f"command: {' '.join(sys.argv)}\n{state}\n--- khugepaged at start ---\n{knobs}\n")


def sweep(args):
    preflight(args)
    runs = runs_for(args)
    outdir = common.new_results_dir("sweep")
    save_state(outdir)
    total = len(runs) * args.reps
    guess = sum(args.trials * (4 if t["swapin"] == "on" else 9) + 90 for t in runs) * args.reps / 3600
    print(f"sweep: {len(runs)} configurations x {args.reps} reps = {total} runs -> {outdir}")
    print(f"rough duration: {guess:.1f} h (graph build ~1 min + {args.trials} trials per run)")

    try:
        with open(outdir / "runs.csv", "w", newline="") as fr, open(outdir / "timeseries.csv", "w", newline="") as fts, \
                open(outdir / "bpf.csv", "w", newline="") as fb, open(outdir / "bench.log", "w") as log:
            wr_runs = csv.DictWriter(fr, fieldnames=FIELDS, extrasaction="ignore", restval="")
            wr_ts = csv.DictWriter(fts, fieldnames=TS_FIELDS, extrasaction="ignore", restval="")
            wr_bpf = csv.DictWriter(fb, fieldnames=BPF_FIELDS, extrasaction="ignore", restval="")
            for w in (wr_runs, wr_ts, wr_bpf):
                w.writeheader()
            n = 0
            for rep in range(1, args.reps + 1):
                for t in runs:
                    n += 1
                    t = dict(t, run=n, rep=rep)
                    label = (f"swapin={t['swapin']:<3} khugepaged={t['khugepaged']:<3} "
                             f"max_ptes_swap={t['max_ptes_swap']:<3} sleep={t['scan_sleep_ms']} ms")
                    print(f"[{n:3d}/{total}] {label} | ", end="", flush=True)
                    t_start = time.time()
                    row = run_one(t, outdir, log, wr_ts, wr_bpf)
                    wr_runs.writerow(row)
                    for f in (fr, fts, fb):
                        f.flush()
                    if row.get("error"):
                        continue
                    print(f"total {row.get('total_s')} s  trials {row['trials_done']}  "
                          f"collapses {row['d_thp_collapse_alloc']}  thp_swpout {row['d_thp_swpout']}  "
                          f"thp_swpin {row['d_thp_swpin']}  pswpin {row['d_pswpin']}  "
                          f"[{time.time() - t_start:.0f} s]")
    finally:
        reset_limits()
        restore_knobs()
    print(f"\ndone: {outdir}")


# --- validate ---------------------------------------------------------------------

def validate(args):
    preflight(args)
    outdir = common.new_results_dir("validate")
    save_state(outdir)
    report = []

    def say(s=""):
        print(s)
        report.append(s)

    say("== probes used by src/khugepaged.bt ==")
    for block in BT_TEMPLATE.read_text().split("\n\n"):
        first = block.strip().splitlines()[0] if block.strip() else ""
        if first.startswith("// needs:"):
            probe = first.split(":", 1)[1].strip()
            say(f"{'OK     ' if probe_exists(probe) else 'MISSING'} {probe}")

    say("\n== khugepaged sysfs ==")
    for k in ("pages_to_scan", "scan_sleep_millisecs", "alloc_sleep_millisecs", "max_ptes_swap",
              "max_ptes_none", "defrag", "pages_collapsed", "full_scans"):
        say(f"{k:<24} {rd(KH / k)}")
    try:
        old = rd(KH / "max_ptes_swap")
        wr(KH / "max_ptes_swap", old)
        say("max_ptes_swap writable: OK")
    except OSError as e:
        say(f"max_ptes_swap NOT writable: {e}")

    say("\n== memory.stat has anon_thp (huge coverage over time) ==")
    say("OK" if "anon_thp" in kv_file(CG / "memory.stat") else "MISSING: coverage curves will be empty")

    say("\n== bpftrace script compiles and ticks (3 s) ==")
    script, dropped = bt_script(500)
    (outdir / "khugepaged.bt").write_text(script)
    p = Proc(["bpftrace", str(outdir / "khugepaged.bt")])
    time.sleep(3.5)
    p.finish(timeout=20, sig=signal.SIGINT)
    ticks = [x for x in map(common.parse_tick, p.lines) if x]
    say(f"{len(ticks)} TICK lines, dropped probes: {dropped or 'none'}")
    if not ticks:
        say("FAIL: " + p.stderr[-800:])
    elif ticks:
        say("last tick: " + " ".join(f"{k}={v}" for k, v in ticks[-1].items()))
    (outdir / "validate.txt").write_text("\n".join(report) + "\n")
    print(f"\nsaved {outdir / 'validate.txt'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def opts(p):
        p.add_argument("--kernel", default="pr", help="GAPBS kernel (default pr; bfs = control)")
        p.add_argument("--swapin", default="off,on", help="Hermit THP swap-in: off,on (default both)")

    p = sub.add_parser("validate", help="check probes, sysfs and the bpftrace script")
    opts(p)

    p = sub.add_parser("sweep", help="khugepaged configurations under one memory budget")
    opts(p)
    p.add_argument("-n", "--reps", type=int, default=2, help="repetitions of every configuration (default 2)")
    p.add_argument("--max-ptes-swap", default="0,32,64,128,256,511", help="thresholds (default 0,32,64,128,256,511)")
    p.add_argument("--scan-sleep-ms", default="100,1000", help="khugepaged scan intervals (default 100,1000)")
    p.add_argument("--pages-to-scan", type=int, default=4096, help="fixed for every run (default 4096 = 8 regions)")
    p.add_argument("--no-baseline", dest="baseline", action="store_false",
                   help="skip the 'khugepaged off' run (scan_sleep = 1 h)")
    p.add_argument("--baseline-ptes-swap", type=int, default=64, help=argparse.SUPPRESS)
    p.add_argument("--budget", type=int, default=50, help="memory.max as %% of --base-bytes (default 50)")
    p.add_argument("--base-bytes", type=int, default=BASE_BYTES, help="GAPBS footprint = 100 %% (default ~4.8 GB)")
    p.add_argument("--trials", type=int, default=30, help="GAPBS trials per run = fixed work (default 30)")
    p.add_argument("--warm-s", type=float, default=20, help="seconds of trials before the limit (default 20)")
    p.add_argument("--interval-ms", type=int, default=1000, help="sampling / bpftrace tick (default 1000)")
    p.add_argument("--scale", type=int, default=25)
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--max-s", type=float, default=3600, help="kill a run after this many seconds (default 3600)")

    args = ap.parse_args()
    if args.cmd == "validate":
        validate(args)
    else:
        sweep(args)


if __name__ == "__main__":
    main()
