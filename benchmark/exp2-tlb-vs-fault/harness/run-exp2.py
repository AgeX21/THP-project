#!/usr/bin/env python3
"""
run-exp2.py - experiment 2 harness: fault-in latency vs TLB efficiency.

Runs src/tlb_bench in the hermit cgroup (CPUs 0-7) under one of three sweeps, plus
a counter check. Every trial: populate -> set the memory limit (memory.max) and wait
for the eviction to finish -> warm-up -> measured phase. Page sizes ("configs"):
    4k          MADV_NOHUGEPAGE
    thp         MADV_HUGEPAGE, Hermit THP swap-in OFF (THPs come back as 4 KB pages)
    thp_swapin  MADV_HUGEPAGE, THP swap-in ON (one 2 MB read per fault)
The harness sets debugfs thp_swapin (and speculative_lock=N) itself before each trial.

Sweeps (run from benchmark/exp2-tlb-vs-fault, as root):
    sudo python3 harness/run-exp2.py validate
        Are the raw page-walk event codes right on this CPU? Are the probes there?
    sudo python3 harness/run-exp2.py footprint -n 3
        Graph A. No memory limit, uniform random accesses, footprint 4 MB .. 16 GB.
    sudo python3 harness/run-exp2.py pressure -n 3
        Graph B. Footprint 4 GB, memory budget 100/75/50/25/10 % of it, 1 and 8 threads,
        bare (timings) and bpftrace (per-fault latency) trials.
    sudo python3 harness/run-exp2.py reuse -n 3
        Graph C (break-even). Cyclic visits, R accesses per region visit, S subpages
        touched per region, limit = --budget % of the 4 KB touched set, so that every
        visit finds its region swapped out in both page sizes.
Every list option takes comma-separated values; see --help of each sweep.

Output: results/<sweep>_<timestamp>/
    trials.csv    one row per trial: parameters, tlb_bench RESULT fields, vmstat deltas
                  over the measured phase, limit/eviction facts
    traces.jsonl  per trial: op-latency histogram and bpftrace fault histograms
    bench.log     raw bench / bpftrace output
    flags.txt     command line and machine state (bash/print-state.sh)
"""

import argparse
import csv
import json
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
THP_ENABLED = Path("/sys/kernel/mm/transparent_hugepage/enabled")
SRC = common.EXP_DIR / "src"
BENCH = SRC / "tlb_bench"
BT_TEMPLATE = SRC / "fault_lat.bt"
MB = 1 << 20

CONFIGS = {"4k": ("4k", "N"), "thp": ("thp", "N"), "thp_swapin": ("thp", "Y")}
VMSTAT_KEYS = ["pgfault", "pgmajfault", "pswpin", "pswpout", "thp_fault_alloc", "thp_fault_fallback",
               "thp_collapse_alloc", "thp_split_page", "thp_split_pmd", "thp_swpout",
               "thp_swpout_fallback", "thp_swpin", "thp_swpin_fallback",
               "nr_tlb_remote_flush", "nr_tlb_remote_flush_received"]

PARAM_FIELDS = ["trial", "rep", "sweep", "config", "mode", "swapin_flag", "run_type", "threads",
                "footprint_mb", "order", "reuse", "subpages", "op", "budget_pct", "budget_of",
                "limit_bytes", "warmup_s", "duration_s"]
RESULT_FIELDS = ["ready_populate_ms", "ready_regions", "ready_rss_kb", "ready_anon_kb", "ready_anon_huge_kb",
                 "accesses", "ops", "visits", "mismatches", "wall_ns", "thread_wall_min_ns",
                 "thread_wall_max_ns", "user_ns", "sys_ns", "cycles_u", "instr_u", "cycles_all",
                 "walk_load_active", "walk_store_active", "walk_load_done", "walk_store_done", "majflt",
                 "counters_mux", "counters_missing", "op_p50_ns", "op_p90_ns", "op_p99_ns", "op_p999_ns",
                 "op_mean_ns", "op_max_ns", "end_rss_kb", "end_anon_kb", "end_anon_huge_kb"]
EXTRA_FIELDS = ["swapin_flag_read", "speculative_lock_read", "limit_write_s", "evict_wait_s",
                "evict_timed_out", "cg_current_at_start", "cg_anon_at_start", "bpf_ok", "bench_rc", "error"]
FIELDS = (PARAM_FIELDS + RESULT_FIELDS + EXTRA_FIELDS + VMSTAT_KEYS
          + [f"pop_{k}" for k in ("thp_fault_alloc", "thp_fault_fallback")])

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


def wr(path: Path, value) -> None:
    with open(path, "w") as f:
        f.write(f"{value}\n")


def rd(path: Path, default="n/a") -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return default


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
    print("\n[!] interrupted: children killed, cgroup limits reset to max")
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


def cg_stat(key: str) -> int:
    for line in rd(CG / "memory.stat", "").splitlines():
        if line.startswith(key + " "):
            return int(line.split()[1])
    return -1


def cg_current() -> int:
    return int(rd(CG / "memory.current", "-1"))


def wait_writeback(timeout=30.0) -> None:
    t0 = time.time()
    while vmstat().get("nr_writeback", 0) > 0 and time.time() - t0 < timeout:
        time.sleep(0.02)


def set_swapin(flag: str):
    """Set debugfs thp_swapin to Y/N and speculative_lock to N; return what reads back."""
    if not (HMT / "thp_swapin").exists():
        return "n/a", "n/a"
    try:
        wr(HMT / "speculative_lock", "N")
        wr(HMT / "thp_swapin", flag)
    except OSError as e:
        print(f"warning: cannot set hermit debugfs flags: {e}")
    return rd(HMT / "thp_swapin"), rd(HMT / "speculative_lock")


def reset_environment() -> None:
    reset_limits()
    subprocess.run(["sync"], check=False)
    wr("/proc/sys/vm/drop_caches", 3)
    wait_writeback()
    time.sleep(0.3)


class Proc:
    """A child whose stdout lines are read by a thread, so we can wait for markers."""

    def __init__(self, cmd, env=None):
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  bufsize=1, env=env)
        CHILDREN.append(self.p)
        self.lines, self.q = [], queue.Queue()
        self.err = []
        threading.Thread(target=self._pump, args=(self.p.stdout, True), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.p.stderr, False), daemon=True).start()

    def _pump(self, stream, is_out):
        for line in stream:
            (self.lines if is_out else self.err).append(line)
            self.q.put(line)          # markers are looked for in both streams
        if is_out:
            self.q.put(None)

    def wait_for(self, marker: str, timeout: float):
        """Return the first stdout line containing `marker`, or None (exit/timeout)."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.q.get(timeout=min(1.0, max(0.01, end - time.time())))
            except queue.Empty:
                continue
            if line is None:
                return None
            if marker in line:
                return line
        return None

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
        time.sleep(0.2)   # let the reader threads drain
        if self.p in CHILDREN:
            CHILDREN.remove(self.p)
        return self.p.returncode

    @property
    def out(self):
        return "".join(self.lines)

    @property
    def stderr(self):
        return "".join(self.err)


def bench_args(t: dict, wait=True):
    a = [str(BENCH), "--mode", t["mode"], "--footprint-mb", str(t["footprint_mb"]),
         "--threads", str(t["threads"]), "--order", t["order"], "--reuse", str(t["reuse"]),
         "--subpages", str(t["subpages"]), "--op", str(t["op"]),
         "--warmup-s", str(t["warmup_s"]), "--duration-s", str(t["duration_s"])]
    return a + (["--wait"] if wait else [])


def bench_env(threads: int):
    env = dict(os.environ, OMP_PROC_BIND="close", OMP_PLACES="cores", OMP_WAIT_POLICY="passive")
    return env


def run_trial(t: dict, outdir: Path, log) -> dict:
    row = dict(t)
    reset_environment()
    row["swapin_flag_read"], row["speculative_lock_read"] = set_swapin(t["swapin_flag"])

    cpus = f"0-{t['threads'] - 1}" if t["threads"] > 1 else "0"
    cmd = ["bash", "-c", f'echo $$ > {CG}/cgroup.procs && exec taskset -c {cpus} "$@"', "bench",
           *bench_args(t)]
    v_pre = vmstat()
    b = Proc(cmd, env=bench_env(t["threads"]))
    bpf = None
    try:
        if not b.wait_for("READY", timeout=1200):
            raise RuntimeError("bench did not reach READY")
        pid = int(common.parse_bench("".join(b.lines))["ready_pid"])

        # memory limit: the write reclaims synchronously down to the limit
        if t["limit_bytes"]:
            t0 = time.time()
            wr(CG / "memory.max", t["limit_bytes"])
            row["limit_write_s"] = round(time.time() - t0, 3)
            t0, row["evict_timed_out"] = time.time(), False
            while cg_current() > t["limit_bytes"]:
                if time.time() - t0 > 180:
                    row["evict_timed_out"] = True
                    break
                time.sleep(0.05)
            wait_writeback()
            row["evict_wait_s"] = round(time.time() - t0, 3)
            time.sleep(1.5)       # settle (exp1: swap-in right after eviction is distorted)
        row["cg_current_at_start"] = cg_current()
        row["cg_anon_at_start"] = cg_stat("anon")

        if t["run_type"] == "bpftrace":
            script = outdir / "fault_lat.bt"
            script.write_text(BT_TEMPLATE.read_text().replace("__PID__", str(pid))
                              .replace("__BENCH__", str(BENCH.resolve())))
            bpf = Proc(["bpftrace", str(script)])
            if not bpf.wait_for("Attaching", timeout=90):
                raise RuntimeError("bpftrace did not attach: " + bpf.stderr[-500:])
            time.sleep(1.0)

        v0 = vmstat()
        os.kill(pid, signal.SIGUSR1)
        if not b.wait_for("MEASURE_START", timeout=t["warmup_s"] + 300):
            raise RuntimeError("no MEASURE_START")
        v1 = vmstat()
        if not b.wait_for("MEASURE_END", timeout=t["duration_s"] + 600):
            raise RuntimeError("no MEASURE_END")
        v2 = vmstat()
        row["bench_rc"] = b.finish(timeout=300)
        for k in VMSTAT_KEYS:
            row[k] = v2.get(k, 0) - v1.get(k, 0) if k in v2 else ""
        for k in ("thp_fault_alloc", "thp_fault_fallback"):
            row[f"pop_{k}"] = v0.get(k, 0) - v_pre.get(k, 0)
    except Exception as e:  # noqa: BLE001 - one failed trial must not stop the sweep
        row["error"] = str(e)
        print(f"\n  [!] {e}")
        row["bench_rc"] = b.finish(timeout=10, sig=signal.SIGKILL)

    bpf_data = None
    if bpf:
        bpf.finish(timeout=60, sig=signal.SIGINT)
        bpf_data = common.parse_bpftrace(bpf.out)
        row["bpf_ok"] = bool(bpf_data["hists"] or bpf_data["scalars"])
    res = common.parse_bench(b.out)
    for k in RESULT_FIELDS:
        if k in res:
            row[k] = res[k]
    reset_limits()

    log.write(f"=== trial {t['trial']} {json.dumps(t)} rc={row.get('bench_rc')} error={row.get('error', '')}\n")
    log.write(b.out + (("--- stderr ---\n" + b.stderr) if b.stderr else ""))
    if bpf:
        log.write("--- bpftrace ---\n" + bpf.out + bpf.stderr)
    log.write("\n")
    log.flush()
    return row, {"trial": t["trial"], "ophist": res.get("ophist", ""), "bpf": bpf_data}


# --- sweeps ---------------------------------------------------------------------

def ints(s):
    return [int(x) for x in str(s).split(",") if x.strip()]


def trials_for(args):
    base = dict(sweep=args.sweep, op=args.op, warmup_s=args.warmup_s, duration_s=args.duration_s)
    out = []
    configs = [c.strip() for c in args.configs.split(",")]
    for c in configs:
        if c not in CONFIGS:
            sys.exit(f"unknown config {c!r}; choose from {','.join(CONFIGS)}")
    run_types = [r.strip() for r in getattr(args, "run_type", "bare").split(",")]

    def add(**kw):
        for rt in run_types:
            for c in configs:
                mode, flag = CONFIGS[c]
                out.append(dict(base, config=c, mode=mode, swapin_flag=flag, run_type=rt, **kw))

    if args.sweep == "footprint":
        for th in ints(args.threads):
            for fp in ints(args.footprints):
                add(threads=th, footprint_mb=fp, order="random", reuse=args.reuse, subpages=512,
                    budget_pct=100, budget_of="footprint", limit_bytes=0)
    elif args.sweep == "pressure":
        for th in ints(args.threads):
            for bud in ints(args.budgets):
                lim = 0 if bud >= 100 else max(int(args.footprint_mb * MB * bud / 100), args.min_limit_mb * MB)
                add(threads=th, footprint_mb=args.footprint_mb, order="random", reuse=args.reuse,
                    subpages=args.subpages, budget_pct=bud, budget_of="footprint", limit_bytes=lim)
    elif args.sweep == "reuse":
        for th in ints(args.threads):
            for s in ints(args.subpages):
                touched = args.footprint_mb * MB // 512 * s
                lim = max(int(touched * args.budget / 100), args.min_limit_mb * MB)
                if lim >= touched:
                    print(f"warning: S={s}: limit {lim // MB} MB >= touched set {touched // MB} MB, "
                          "4k may not fault at all; raise --footprint-mb")
                for r in ints(args.reuse):
                    add(threads=th, footprint_mb=args.footprint_mb, order="cyclic", reuse=r, subpages=s,
                        budget_pct=args.budget, budget_of="touched", limit_bytes=lim)
    return out


def preflight(need_swapin: bool):
    if os.geteuid() != 0:
        sys.exit("Error: run as root (cgroup writes, debugfs, perf, bpftrace).")
    if not CG.is_dir():
        sys.exit(f"Error: cgroup {CG} missing (bash/setup-cgroup.sh)")
    if "[never]" in rd(THP_ENABLED, ""):
        wr(THP_ENABLED, "madvise")
    if need_swapin and not (HMT / "thp_swapin").exists():
        sys.exit(f"Error: {HMT}/thp_swapin missing: not a hermit kernel or debugfs not mounted")
    subprocess.run(["make", "-C", str(SRC)], check=True)


def save_state(outdir: Path):
    state = subprocess.run([str(common.PRINT_STATE)], stdout=subprocess.PIPE, text=True).stdout
    print(state)
    (outdir / "flags.txt").write_text(f"command: {' '.join(sys.argv)}\n{state}\n")


def run_sweep(args):
    trials = trials_for(args)
    preflight(any(t["config"] != "4k" for t in trials))
    outdir = common.new_results_dir(args.sweep)
    save_state(outdir)
    total = len(trials) * args.reps
    print(f"{args.sweep}: {len(trials)} configurations x {args.reps} reps = {total} trials -> {outdir}")

    with open(outdir / "trials.csv", "w", newline="") as fcsv, open(outdir / "traces.jsonl", "w") as fj, \
            open(outdir / "bench.log", "w") as log:
        w = csv.DictWriter(fcsv, fieldnames=FIELDS, extrasaction="ignore", restval="")
        w.writeheader()
        n = 0
        for rep in range(1, args.reps + 1):
            for t in trials:
                n += 1
                t = dict(t, trial=n, rep=rep)
                label = (f"{t['config']:<10} {t['run_type']:<8} T={t['threads']} F={t['footprint_mb']}MB "
                         f"R={t['reuse']} S={t['subpages']} budget={t['budget_pct']}%")
                print(f"[{n:3d}/{total}] {label} | ", end="", flush=True)
                t0 = time.time()
                row, trace = run_trial(t, outdir, log)
                w.writerow(row)
                fcsv.flush()
                fj.write(json.dumps(trace) + "\n")
                fj.flush()
                if row.get("error"):
                    continue
                wall = float(row.get("wall_ns") or 0) / 1e9 or float("nan")
                macc = float(row.get("accesses") or 0) / wall / 1e6
                walk = (float(row.get("walk_load_active") or 0) + float(row.get("walk_store_active") or 0)) \
                    / max(float(row.get("cycles_u") or 1), 1)
                print(f"{macc:8.2f} Macc/s  walk {100 * walk:5.1f}%  majflt {row.get('pgmajfault')}  "
                      f"thp_swpin {row.get('thp_swpin')}  p99 op {float(row.get('op_p99_ns') or 0) / 1e3:.1f} us"
                      f"  [{time.time() - t0:.0f} s]"
                      + (f"  MISMATCHES={row['mismatches']}" if row.get("mismatches") else ""))
    print(f"\ndone: {outdir}")


# --- validate ---------------------------------------------------------------------

NAMED = ["cycles:u", "instructions:u", "dtlb_load_misses.walk_active:u", "dtlb_store_misses.walk_active:u",
         "dtlb_load_misses.walk_completed:u", "dtlb_store_misses.walk_completed:u"]
BENCH_KEY = ["cycles_u", "instr_u", "walk_load_active", "walk_store_active", "walk_load_done", "walk_store_done"]


def validate(args):
    preflight(False)
    outdir = common.new_results_dir("validate")
    save_state(outdir)
    report = []

    def say(s=""):
        print(s)
        report.append(s)

    say("== probes ==")
    for probe in ("kprobe:do_swap_page_profiling", "kprobe:hermit_thp_swapin",
                  "kprobe:*try_to_free_mem_cgroup_pages", f"uprobe:{BENCH.resolve()}:measure_*"):
        r = subprocess.run(["bpftrace", "-l", probe], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        found = [l for l in r.stdout.splitlines() if l.strip()]
        say(f"{'OK  ' if found else 'MISSING'} {probe}: {', '.join(found[:4]) or r.stdout.strip()[:200]}")

    say("\n== raw page-walk events vs perf's named events ==")
    r = subprocess.run(["perf", "list", "--details"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = r.stdout.splitlines()
    for ev in ("dtlb_load_misses.walk_active", "dtlb_store_misses.walk_active",
               "dtlb_load_misses.walk_completed", "dtlb_store_misses.walk_completed"):
        idx = [i for i, l in enumerate(lines) if l.strip().startswith(ev)]
        detail = " ".join(l.strip() for l in lines[idx[0]:idx[0] + 4]) if idx else "NOT IN perf list"
        say(f"{ev}: {detail[:240]}")

    for mode in ("4k", "thp"):
        t = dict(mode=mode, footprint_mb=2048, threads=1, order="random", reuse=1, subpages=512, op=16,
                 warmup_s=0, duration_s=10)
        cmd = ["perf", "stat", "-x,", "-e", ",".join(NAMED), "--", "taskset", "-c", "0", *bench_args(t, wait=False)]
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        bench = common.parse_bench(p.stdout)
        perf = {}
        for l in p.stderr.splitlines():
            f = l.split(",")
            if len(f) > 3 and f[2] in NAMED:
                try:
                    perf[f[2]] = float(f[0])
                except ValueError:
                    perf[f[2]] = float("nan")
        say(f"\n-- {mode}, 2 GB, uniform random, 10 s (perf also counts population, so bench/perf < 1) --")
        say(f"{'event':<38}{'perf (whole run)':>18}{'bench (phase)':>16}{'bench/perf':>12}")
        for name, key in zip(NAMED, BENCH_KEY):
            a, bv = perf.get(name, float("nan")), float(bench.get(key, float("nan")))
            say(f"{name:<38}{a:>18.4g}{bv:>16.4g}{bv / a if a else float('nan'):>12.3f}")
        pw = (perf.get(NAMED[2], 0) + perf.get(NAMED[3], 0)) / max(perf.get(NAMED[0], 1), 1)
        bw = (float(bench.get("walk_load_active", 0)) + float(bench.get("walk_store_active", 0))) \
            / max(float(bench.get("cycles_u", 1)), 1)
        say(f"walk cycles / user cycles: perf {100 * pw:.1f}%  bench {100 * bw:.1f}%  "
            f"-> {'OK' if abs(pw - bw) < 0.1 * max(pw, 1e-9) + 0.02 else 'CHECK the raw codes (--raw)'}")
        if p.returncode:
            say(f"bench rc={p.returncode}: {p.stderr[-300:]}")
    (outdir / "validate.txt").write_text("\n".join(report) + "\n")
    print(f"\nsaved {outdir / 'validate.txt'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="sweep", required=True)
    sub.add_parser("validate", help="check perf events and probes")

    def common_opts(p, configs, threads, warmup, duration):
        p.add_argument("-n", "--reps", type=int, default=3, help="repetitions of every configuration (default 3)")
        p.add_argument("--configs", default=configs, help=f"subset of 4k,thp,thp_swapin (default {configs})")
        p.add_argument("--threads", default=threads, help=f"thread counts (default {threads})")
        p.add_argument("--op", type=int, default=16, help="accesses per timed op (default 16)")
        p.add_argument("--warmup-s", type=float, default=warmup, help=f"default {warmup}")
        p.add_argument("--duration-s", type=float, default=duration, help=f"measured phase (default {duration})")

    p = sub.add_parser("footprint", help="graph A: page walks vs footprint, no memory limit")
    common_opts(p, "4k,thp", "1", 1, 5)
    p.add_argument("--footprints", default="4,8,16,32,64,128,256,512,1024,2048,4096,8192,16384",
                   help="MB (default 4..16384, powers of two)")
    p.add_argument("--reuse", type=int, default=1, help="accesses per region visit (default 1 = uniform)")

    p = sub.add_parser("pressure", help="graph B: walks, fault latency, coverage vs memory budget")
    common_opts(p, "4k,thp,thp_swapin", "1,8", 5, 15)
    p.add_argument("--footprint-mb", type=int, default=4096)
    p.add_argument("--budgets", default="100,75,50,25,10", help="%% of the footprint (default 100,75,50,25,10)")
    p.add_argument("--reuse", type=int, default=256, help="accesses per region visit (default 256)")
    p.add_argument("--subpages", type=int, default=512)
    p.add_argument("--run-type", default="bare,bpftrace", help="bare (timings), bpftrace (fault latency)")
    p.add_argument("--min-limit-mb", type=int, default=256, help="never set memory.max below this (OOM guard)")

    p = sub.add_parser("reuse", help="graph C: break-even vs accesses per fault")
    common_opts(p, "4k,thp,thp_swapin", "8", 5, 15)
    p.add_argument("--footprint-mb", type=int, default=16384)
    p.add_argument("--reuse", default="1,4,16,64,256,1024,4096,16384,65536", help="accesses per region visit")
    p.add_argument("--subpages", default="32,128,512", help="subpages touched per region (default 32,128,512)")
    p.add_argument("--budget", type=int, default=50, help="limit as %% of the 4k touched set (default 50)")
    p.add_argument("--min-limit-mb", type=int, default=256)
    p.add_argument("--run-type", default="bare")

    args = ap.parse_args()
    if args.sweep == "validate":
        validate(args)
    else:
        run_sweep(args)


if __name__ == "__main__":
    main()
