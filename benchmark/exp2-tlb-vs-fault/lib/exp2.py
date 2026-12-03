"""
Loading, checking, cleaning and plotting experiment-2 results (harness/run-exp2.py).
Used by analysis/exp2.ipynb; the notebook only chooses what to show.

    run = exp2.load("pressure")          # newest pressure run (or a name / path)
    checks = exp2.verify(run)            # one row per problem: FAIL / WARN
    clean, dropped = exp2.sanitize(run, checks)
    exp2.plot_pressure(clean, run)
"""

import io
import json
import math
import re
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import common

CONFIGS = ["4k", "thp", "thp_swapin"]
NAME = {"4k": "4 KB", "thp": "THP, swap-in off", "thp_swapin": "THP + swap-in"}
SHORT = {"4k": "4K", "thp": "THP", "thp_swapin": "THP+si"}
# colour = page-size config, the same in every figure (validated: CVD-safe on white)
COLOR = {"4k": "#257de0", "thp": "#7a4fd6", "thp_swapin": "#f47230"}
MARKER = {"4k": "o", "thp": "s", "thp_swapin": "^"}
# time-breakdown components and "subpages touched" lines (validated set, own figures)
PART_COLOR = {"compute": "#c9c9c9", "page walks": "#00b894", "kernel": "#f2a600", "blocked": "#ee7fac"}
SERIES = ["#00b894", "#f2a600", "#ee7fac", "#5b3cc4"]
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"

# Ice Lake-SP second-level TLB: 2048 entries shared by 4 KB and 2 MB pages (check with
# `cpuid -1 -l 0x18` on the host). Reach = entries x page size.
STLB_ENTRIES = 2048

# a configuration = everything but the repetition (and the trial number)
KEYS = ["sweep", "config", "run_type", "threads", "footprint_mb", "order", "reuse", "subpages",
        "op", "budget_pct", "budget_of", "limit_bytes", "warmup_s", "duration_s"]


def style():
    plt.rcParams.update({
        "font.family": "serif", "font.size": 10, "figure.dpi": 100, "savefig.dpi": 200,
        "savefig.bbox": "tight", "text.color": INK, "axes.labelcolor": INK, "axes.titlesize": 11,
        "axes.titlelocation": "left", "xtick.color": MUTED, "ytick.color": MUTED,
        "axes.edgecolor": "#bbbbbb", "axes.grid": True, "grid.color": GRID, "grid.linewidth": .8,
        "axes.axisbelow": True, "legend.frameon": False, "axes.spines.top": False,
        "axes.spines.right": False, "lines.linewidth": 2, "lines.markersize": 6})


def show(fig, save_as=None, run=None, dpi=150):
    """Save (png + pdf in figures/<run>/) and display without matplotlib-inline."""
    if save_as and run is not None:
        out = common.figures_dir(run["path"])
        for ext in ("png", "pdf"):
            fig.savefig(out / f"{save_as}.{ext}")
    try:
        from IPython.display import Image, display
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=dpi)
        display(Image(buf.getvalue(), width=int(fig.get_size_inches()[0] * 85)))
    except ImportError:
        pass
    plt.close(fig)


# --- loading ----------------------------------------------------------------------

def available(sweep=None):
    return [d.name for d in common.results_dirs(sweep)]


def load(sweep=None, name=None) -> dict:
    """{"path", "sweep", "df" (one row per trial, with derived columns), "traces" {trial: ...},
    "flags" (text)}. None = newest run of that sweep."""
    path = common.results_dir(sweep, name)
    df = pd.read_csv(path / "trials.csv")
    traces = {}
    tj = path / "traces.jsonl"
    if tj.exists():
        for line in tj.read_text().splitlines():
            if line.strip():
                t = json.loads(line)
                traces[int(t["trial"])] = t
    flags = (path / "flags.txt").read_text(errors="ignore") if (path / "flags.txt").exists() else ""
    run = {"path": path, "sweep": df["sweep"].iloc[0] if len(df) else sweep, "traces": traces, "flags": flags}
    run["df"] = derive(df, traces)
    return run


def _f(df, col):
    return pd.to_numeric(df[col], errors="coerce") if col in df else pd.Series(np.nan, index=df.index)


def derive(df: pd.DataFrame, traces: dict) -> pd.DataFrame:
    df = df.copy()
    df["error"] = df.get("error", pd.Series("", index=df.index)).fillna("").astype(str)
    wall = _f(df, "wall_ns") / 1e9
    thread_s = df["threads"] * wall
    cyc = _f(df, "cycles_u")
    df["wall_s"] = wall
    df["macc_s"] = _f(df, "accesses") / wall / 1e6
    df["walk_pct"] = 100 * ((_f(df, "walk_load_active") + _f(df, "walk_store_active")) / cyc).clip(upper=1)
    df["walks_pki"] = 1000 * (_f(df, "walk_load_done") + _f(df, "walk_store_done")) / _f(df, "instr_u")
    user = (_f(df, "user_ns") / 1e9 / thread_s).clip(0, 1)
    sys_ = (_f(df, "sys_ns") / 1e9 / thread_s).clip(0, 1)
    df["share_page walks"] = 100 * user * df["walk_pct"] / 100
    df["share_compute"] = 100 * user - df["share_page walks"]
    df["share_kernel"] = 100 * sys_
    df["share_blocked"] = (100 - 100 * user - 100 * sys_).clip(lower=0)
    df["huge_cov_ready"] = 100 * _f(df, "ready_anon_huge_kb") / _f(df, "ready_anon_kb")
    df["huge_cov_end"] = 100 * _f(df, "end_anon_huge_kb") / _f(df, "end_anon_kb")
    maj = _f(df, "majflt").where(_f(df, "majflt").notna(), _f(df, "pgmajfault"))
    df["faults"] = maj
    df["acc_per_fault"] = _f(df, "accesses") / maj.replace(0, np.nan)
    df["kb_in_per_kacc"] = _f(df, "pswpin") * 4 / (_f(df, "accesses") / 1000)
    df["swapin_mb_s"] = _f(df, "pswpin") * 4096 / 2 ** 20 / wall
    df["touched_per_visit"] = np.minimum(df["reuse"], df["subpages"])
    # fault-latency summary from bpftrace (NaN for bare trials)
    rows = {}
    for tr, t in traces.items():
        b = t.get("bpf")
        if b:
            rows[tr] = fault_summary(b)
    if rows:
        fs = pd.DataFrame.from_dict(rows, orient="index")
        df = df.merge(fs, left_on="trial", right_index=True, how="left")
    return df


# --- bpftrace fault histograms -----------------------------------------------------

def _composite(hists: dict, kind: str):
    """Fine (0.1 us units) below 200 us + coarse (1 us units) above, as [(lo_ns, hi_ns, n)]."""
    fine, coarse = hists.get(f"{kind}_fine", []), hists.get(f"{kind}_coarse", [])
    out = [(lo * 100, hi * 100, n) for lo, hi, n in fine if n and hi <= 2000]
    out += [(lo * 1000, hi * 1000, n) for lo, hi, n in coarse if n and lo >= 200]
    return out


def hist_quantile(buckets, q):
    """Quantile with linear interpolation inside the bucket; open buckets use their low bound."""
    n = sum(b[2] for b in buckets)
    if n == 0:
        return np.nan
    rank, c = q * n, 0
    for lo, hi, cnt in sorted(buckets):
        if c + cnt >= rank:
            if math.isinf(hi):
                return lo
            return lo + (hi - lo) * (rank - c) / cnt
        c += cnt
    return buckets[-1][0]


def fault_summary(bpf: dict) -> dict:
    """Per-trial fault latency: counts, exact means, p50/p99 per kind and for all faults."""
    s, h = bpf.get("scalars", {}), bpf.get("hists", {})
    out = {}
    allb = []
    for kind in ("f4k", "thp"):
        b = _composite(h, kind)
        allb += b
        n = s.get(f"{kind}_n", 0)
        out[f"{kind}_n"] = n
        out[f"{kind}_mean_us"] = s.get(f"{kind}_sum_ns", 0) / n / 1e3 if n else np.nan
        out[f"{kind}_p50_us"] = hist_quantile(b, .5) / 1e3
        out[f"{kind}_p99_us"] = hist_quantile(b, .99) / 1e3
        out[f"{kind}_reclaim_pct"] = (100 * s.get(f"{kind}_reclaim_sum_ns", 0) / s[f"{kind}_sum_ns"]
                                      if s.get(f"{kind}_sum_ns") else np.nan)
        out[f"{kind}_with_reclaim_pct"] = 100 * s.get(f"{kind}_reclaim_n", 0) / n if n else np.nan
    n = out["f4k_n"] + out["thp_n"]
    tot = s.get("f4k_sum_ns", 0) + s.get("thp_sum_ns", 0)
    out["fault_n"] = n
    out["fault_mean_us"] = tot / n / 1e3 if n else np.nan
    out["fault_p50_us"] = hist_quantile(allb, .5) / 1e3
    out["fault_p99_us"] = hist_quantile(allb, .99) / 1e3
    out["fault_reclaim_pct"] = (100 * (s.get("f4k_reclaim_sum_ns", 0) + s.get("thp_reclaim_sum_ns", 0)) / tot
                                if tot else np.nan)
    out["reclaim_outside_ms"] = s.get("reclaim_out_sum_ns", 0) / 1e6
    return out


def op_hist(run, trial):
    """The bench's op-latency histogram of one trial as [(lo_ns, hi_ns, n)]."""
    pairs = [tuple(map(int, p.split(":"))) for p in run["traces"].get(trial, {}).get("ophist", "").split()]
    return [(lo, pairs[i + 1][0] if i + 1 < len(pairs) else lo * 1.03, n) for i, (lo, n) in enumerate(pairs)]


# --- verification -------------------------------------------------------------------

def verify(run) -> pd.DataFrame:
    """Every problem found, one row each: trial ('all' = whole run), level, check, detail.
    FAIL rows are dropped by sanitize(); WARN rows are for reading."""
    df, rows = run["df"], []

    def add(trial, level, check, detail):
        rows.append({"trial": trial, "level": level, "check": check, "detail": detail})

    for line in run["flags"].splitlines():
        if line.startswith("WARN"):
            add("all", "WARN", "machine state", line[5:].strip())
    if "backend:" in run["flags"] and "none" in re.findall(r"backend:\s*(\S+)", run["flags"]):
        add("all", "FAIL", "machine state", "no swap backend")

    for _, r in df.iterrows():
        t, cfg, lim = r["trial"], r["config"], float(r.get("limit_bytes") or 0)
        num = lambda c: pd.to_numeric(r.get(c), errors="coerce")  # noqa: E731
        if r["error"]:
            add(t, "FAIL", "trial error", r["error"])
            continue
        if num("bench_rc") != 0:
            add(t, "FAIL", "bench exit code", f"rc={r.get('bench_rc')} (3 = data mismatch, -9 = killed / OOM)")
        if num("mismatches") > 0:
            add(t, "FAIL", "data integrity", f"{int(num('mismatches'))} accesses read a wrong value")
        if not num("accesses") > 0:
            add(t, "FAIL", "no result", "no accesses recorded")
            continue
        miss = int(num("counters_missing") or 0)
        if miss & 0b1111011:          # everything but cycles_all (bit 2) and majflt (bit 7)
            add(t, "FAIL", "perf counters", f"counters failed to open (mask {miss:#x}): no page-walk data")
        if num("counters_mux") == 1:
            add(t, "WARN", "perf counters", "multiplexed (values scaled)")
        # page size really applied at population
        cov = r["huge_cov_ready"]
        if r["mode"] == "thp" and not cov >= 90:
            add(t, "FAIL", "THP allocation", f"only {cov:.0f}% of anon memory in THPs after population")
        if r["mode"] == "4k" and num("ready_anon_huge_kb") > 0:
            add(t, "FAIL", "4k has THPs", f"{num('ready_anon_huge_kb'):.0f} kB AnonHugePages")
        # hermit flags
        flag = str(r.get("swapin_flag_read", "n/a"))
        if flag not in ("n/a", "nan") and flag != str(r["swapin_flag"]):
            add(t, "FAIL", "thp_swapin flag", f"wanted {r['swapin_flag']}, read {flag}")
        if cfg == "thp_swapin" and str(r.get("speculative_lock_read")) == "Y":
            add(t, "FAIL", "speculative_lock", "Y silently disables THP swap-in")
        # memory limit
        if lim > 0:
            if str(r.get("evict_timed_out")) == "True":
                add(t, "FAIL", "limit", "eviction to the limit timed out")
            cur = num("cg_current_at_start")
            if cur > 1.05 * lim:
                add(t, "FAIL", "limit", f"memory.current {cur / 2**20:.0f} MB > limit {lim / 2**20:.0f} MB at start")
            if not num("pswpin") > 0:
                add(t, "WARN", "no pressure", "limit set but no swap-in during the measured phase")
            if cfg == "thp_swapin" and num("pswpin") > 0 and not num("thp_swpin") > 0:
                add(t, "FAIL", "THP swap-in", "thp_swpin = 0: silent 4 KB fallback (backend not *_BLK? flag?)")
            if cfg == "thp_swapin" and num("thp_swpin_fallback") > 0:
                add(t, "WARN", "THP swap-in", f"{int(num('thp_swpin_fallback'))} thp_swpin_fallback")
            if cfg == "thp" and num("thp_swpin") > 0:
                add(t, "FAIL", "THP swap-in", f"swap-in should be off but thp_swpin = {int(num('thp_swpin'))}")
        else:
            if num("faults") > 0:
                add(t, "WARN", "faults without limit", f"{int(num('faults'))} major faults")
        if num("thp_split_page") > 0:
            add(t, "WARN", "THP split", f"{int(num('thp_split_page'))} thp_split_page")
        # timing sanity
        wall, dur = r["wall_s"], float(r["duration_s"])
        if abs(wall - dur) > 0.1 * dur:
            add(t, "WARN", "phase length", f"measured {wall:.1f} s for {dur:.0f} s requested (a long stall at the end)")
        spread = (num("thread_wall_max_ns") - num("thread_wall_min_ns")) / num("wall_ns")
        if spread > 0.05:
            add(t, "WARN", "thread imbalance", f"thread phase lengths differ by {100 * spread:.0f}%")
        bm, vm = num("majflt"), num("pgmajfault")
        if bm == bm and vm > 100 and abs(bm - vm) > 0.1 * vm:
            add(t, "WARN", "other faulters", f"bench majflt {bm:.0f} vs system pgmajfault {vm:.0f}")
        # reuse sweep: does every visit really fault?
        if r["sweep"] == "reuse":
            visits = num("visits")
            if cfg == "thp_swapin":
                fpv = num("thp_swpin") / visits
            else:
                fpv = num("pswpin") / (visits * r["touched_per_visit"])
            if fpv < 0.8:
                add(t, "WARN", "visits not faulting", f"{fpv:.2f} swap-ins per expected (limit too high?)")
        if r["run_type"] == "bpftrace" and not str(r.get("bpf_ok")) == "True":
            add(t, "FAIL", "bpftrace", "no fault histograms")

    # observer effect: bpftrace trials vs bare trials of the same configuration
    keys = [k for k in KEYS if k != "run_type"]
    if (df["run_type"] == "bpftrace").any():
        bare = df[df["run_type"] == "bare"].groupby(keys)["macc_s"].median()
        for _, r in df[df["run_type"] == "bpftrace"].iterrows():
            k = tuple(r[c] for c in keys)
            if k in bare.index and bare[k] > 0 and r["macc_s"] / bare[k] < 0.8:
                add(r["trial"], "WARN", "observer effect",
                    f"bpftrace trial at {100 * r['macc_s'] / bare[k]:.0f}% of bare throughput")
    return pd.DataFrame(rows, columns=["trial", "level", "check", "detail"])


def summary(checks: pd.DataFrame) -> pd.DataFrame:
    if checks.empty:
        return checks
    return (checks.groupby(["level", "check"]).agg(trials=("trial", "nunique"), example=("detail", "first"))
            .reset_index().sort_values(["level", "trials"], ascending=[True, False]))


def sanitize(run, checks: pd.DataFrame, mad_k: float = 3.5, rel: float = 0.25):
    """Drop FAIL trials (all of them if a FAIL applies to 'all'), then throughput outliers
    within their configuration: with >= 5 repetitions, more than mad_k scaled MADs from the
    median; with fewer (a MAD of 3 points is meaningless), more than `rel` (25%) from it.
    Returns (clean df, dropped df with a 'reason' column)."""
    df = run["df"].copy()
    fail = checks[checks["level"] == "FAIL"]
    reason = pd.Series("", index=df.index)
    if (fail["trial"] == "all").any():
        reason[:] = "run-wide FAIL: " + "; ".join(fail[fail["trial"] == "all"]["detail"])
    for t, g in fail[fail["trial"] != "all"].groupby("trial"):
        reason[df["trial"] == t] = "; ".join(g["check"].unique())
    ok = reason == ""
    for _, g in df[ok].groupby(KEYS, dropna=False):
        x = g["macc_s"]
        med = x.median()
        mad = 1.4826 * (x - med).abs().median()
        if len(g) >= 5 and mad > 0:
            reason[g.index[(x - med).abs() > mad_k * mad]] = f"outlier (> {mad_k} MAD)"
        elif len(g) >= 3 and med > 0:
            reason[g.index[(x - med).abs() > rel * med]] = f"outlier (> {100 * rel:.0f}% from median)"
    dropped = df[reason != ""].assign(reason=reason[reason != ""])
    return df[reason == ""], dropped[["trial", "config", "run_type", "threads", "footprint_mb", "reuse",
                                      "subpages", "budget_pct", "rep", "macc_s", "reason"]]


def agg(df, by, cols):
    """Median and min/max over repetitions."""
    g = df.groupby(by, dropna=False)[cols]
    out = g.median().add_suffix("_med").join(g.min().add_suffix("_min")).join(g.max().add_suffix("_max"))
    out["n"] = g.size()
    return out.reset_index()


# --- plotting helpers ---------------------------------------------------------------

def _line(ax, x, med, lo, hi, color, marker, label, ls="-"):
    ax.fill_between(x, lo, hi, color=color, alpha=.15, lw=0)
    ax.plot(x, med, ls, color=color, marker=marker, label=label, markeredgecolor="white", markeredgewidth=1)


def _label_end(ax, x, y, text, color):
    """Direct label right of the last point (text in ink, a coloured mark carries identity)."""
    if len(x):
        ax.annotate(text, (x[-1], y[-1]), xytext=(6, 0), textcoords="offset points", va="center",
                    fontsize=8.5, color=INK)


def _mb_label(mb):
    return f"{mb / 1024:g} GB" if mb >= 1024 else f"{mb:g} MB"


# --- graph A: footprint -------------------------------------------------------------

def plot_footprint(df, run=None, threads=None):
    """Page-walk share of user cycles and walks per kilo-instruction vs footprint (no limit)."""
    d = df[df["run_type"] == "bare"]
    if threads is not None:
        d = d[d["threads"] == threads]
    a = agg(d, ["config", "footprint_mb"], ["walk_pct", "walks_pki", "macc_s"])
    fig, axes = plt.subplots(1, 2, figsize=(11, 4))
    for ax, col, title in ((axes[0], "walk_pct", "Cycles spent in page walks (% of user cycles)"),
                           (axes[1], "walks_pki", "Page walks per 1000 instructions")):
        for c in [c for c in CONFIGS if c in set(a["config"])]:
            g = a[a["config"] == c].sort_values("footprint_mb")
            x = g["footprint_mb"].to_numpy()
            # no limit here, so swap-in on/off makes no difference: name the page size only
            label = "4 KB pages" if c == "4k" else f"2 MB THP ({NAME[c]})" if c == "thp_swapin" else "2 MB THP"
            _line(ax, x, g[f"{col}_med"], g[f"{col}_min"], g[f"{col}_max"], COLOR[c], MARKER[c], label)
            _label_end(ax, x, g[f"{col}_med"].to_numpy(), SHORT[c], COLOR[c])
        ax.set_xscale("log", base=2)
        ticks = sorted(a["footprint_mb"].unique())
        ax.set_xticks(ticks)
        ax.set_xticklabels([_mb_label(t) for t in ticks], rotation=45, ha="right", fontsize=8)
        ax.minorticks_off()
        ax.set_xlabel("Footprint (no memory limit)")
        ax.set_title(title)
        ax.set_ylim(bottom=0)
        for reach, txt in ((STLB_ENTRIES * 4 / 1024, "4 KB STLB reach"),
                           (STLB_ENTRIES * 2, "2 MB STLB reach")):
            if ticks and ticks[0] <= reach <= ticks[-1]:
                ax.axvline(reach, color=MUTED, ls=":", lw=1)
                ax.text(reach, 1, f" {txt}", transform=ax.get_xaxis_transform(), fontsize=7.5,
                        color=MUTED, va="top", rotation=90)
    axes[0].legend(loc="center right")
    th = sorted(d["threads"].unique())
    fig.suptitle(f"Page-walk cost vs footprint (uniform random access, {', '.join(map(str, th))} thread(s); "
                 "line = median, band = min-max)", x=0.01, ha="left", fontsize=10, color=MUTED)
    fig.tight_layout()
    if run is not None:
        show(fig, f"A_footprint_t{'-'.join(map(str, th))}", run)
    return a


# --- graph B: pressure --------------------------------------------------------------

def plot_pressure(df, run=None, threads=1):
    """Six panels sharing the budget axis (100% -> 10%, more pressure to the right)."""
    d = df[df["threads"] == threads]
    bare, bpf = d[d["run_type"] == "bare"], d[d["run_type"] == "bpftrace"]
    budgets = sorted(d["budget_pct"].unique(), reverse=True)
    pos = {b: i for i, b in enumerate(budgets)}
    cfgs = [c for c in CONFIGS if c in set(d["config"])]
    parts = ["compute", "page walks", "kernel", "blocked"]
    a = agg(bare, ["config", "budget_pct"],
            ["macc_s", "walk_pct", "huge_cov_end"] + [f"share_{p}" for p in parts])
    fcols = [c for c in ("fault_p50_us", "fault_p99_us", "fault_mean_us", "fault_reclaim_pct") if c in bpf]
    fa = agg(bpf, ["config", "budget_pct"], fcols) if fcols and len(bpf) else pd.DataFrame()

    fig, ax = plt.subplots(2, 3, figsize=(15, 8.2))
    ax = ax.ravel()

    # (a) where thread time goes: stacked bars, one per config inside each budget group
    w = 0.8 / len(cfgs)
    for j, c in enumerate(cfgs):
        g = a[a["config"] == c].set_index("budget_pct")
        x = np.array([pos[b] for b in g.index]) - 0.4 + w * (j + 0.5)
        bottom = np.zeros(len(g))
        for p in parts:
            v = g[f"share_{p}_med"].to_numpy()
            ax[0].bar(x, v, w * 0.92, bottom=bottom, color=PART_COLOR[p], edgecolor="white", linewidth=1,
                      label=p if j == 0 else None)
            bottom += np.nan_to_num(v)
        for xi in x:
            ax[0].text(xi, -2, SHORT[c], rotation=90, ha="center", va="top", fontsize=7, color=INK)
    ax[0].set_ylim(0, 100)
    ax[0].set_title("(a) Where thread time goes (%)")
    ax[0].legend(loc="upper left", bbox_to_anchor=(0, -0.2), ncol=4, fontsize=8)
    ax[0].tick_params(axis="x", pad=26)

    def lines(axis, data, col, title, logy=False, ls="-", label_suffix="", ylim0=True):
        for c in cfgs:
            g = data[data["config"] == c] if len(data) else data
            if not len(g) or f"{col}_med" not in g:
                continue
            g = g.sort_values("budget_pct", ascending=False)
            x = np.array([pos[b] for b in g["budget_pct"]])
            _line(axis, x, g[f"{col}_med"], g[f"{col}_min"], g[f"{col}_max"], COLOR[c], MARKER[c],
                  NAME[c] + label_suffix, ls=ls)
        axis.set_title(title)
        if logy:
            axis.set_yscale("log")
        elif ylim0:
            axis.set_ylim(bottom=0)

    lines(ax[1], a, "walk_pct", "(b) Page walks (% of user cycles)")
    ax[1].legend(loc="best", fontsize=8)
    lines(ax[2], a[a["config"] != "4k"], "huge_cov_end", "(c) Resident memory in THPs at the end (%)")
    ax[2].set_ylim(0, 105)
    if len(fa):
        lines(ax[3], fa, "fault_p50_us", "(d) Swap-in fault latency (us): p50 solid, p99 dashed", logy=True)
        lines(ax[3], fa, "fault_p99_us", "(d) Swap-in fault latency (us): p50 solid, p99 dashed", logy=True,
              ls="--", label_suffix=" p99")
        lines(ax[5], fa, "fault_reclaim_pct", "(f) Share of fault time spent reclaiming (%)")
    else:
        for i in (3, 5):
            ax[i].text(.5, .5, "no bpftrace trials", ha="center", va="center", transform=ax[i].transAxes,
                       color=MUTED)
    lines(ax[4], a, "macc_s", "(e) Throughput (M accesses/s, log)", logy=True)

    for i, axis in enumerate(ax):
        axis.set_xticks(range(len(budgets)))
        axis.set_xticklabels([f"{b:g}%" for b in budgets])
        axis.set_xlim(-0.6, len(budgets) - 0.4)
        if i >= 3:
            axis.set_xlabel("Memory budget (% of footprint)")
    fp = d["footprint_mb"].iloc[0] if len(d) else 0
    fig.suptitle(f"Memory pressure, {threads} thread(s), footprint {_mb_label(fp)}, R={d['reuse'].iloc[0] if len(d) else ''} "
                 "accesses per region visit (median of repetitions, band = min-max)",
                 x=0.01, ha="left", fontsize=10, color=MUTED)
    fig.tight_layout()
    if run is not None:
        show(fig, f"B_pressure_t{threads}", run)
    return a, fa


def fault_table(df, threads=None):
    """Per config and budget: fault counts by kind and their latency (bpftrace trials, medians)."""
    d = df[df["run_type"] == "bpftrace"]
    if threads is not None:
        d = d[d["threads"] == threads]
    cols = [c for c in ("f4k_n", "f4k_p50_us", "f4k_p99_us", "f4k_reclaim_pct", "thp_n", "thp_p50_us",
                        "thp_p99_us", "thp_reclaim_pct", "fault_mean_us", "reclaim_outside_ms") if c in d]
    if not cols:
        return pd.DataFrame()
    d = d[d["budget_pct"] < 100]          # no limit = no swap-in faults
    return d.groupby(["threads", "budget_pct", "config"])[cols].median().round(1).sort_index(
        level=[0, 1], ascending=[True, False])


# --- graph C: break-even --------------------------------------------------------------

def breakeven(df, base="4k", vs="thp_swapin"):
    """Ratios per (threads, subpages, reuse): throughput vs/base, and p99 op latency base/vs
    (both > 1 = THP better). Medians over repetitions."""
    d = df[df["run_type"] == "bare"]
    m = d.groupby(["config", "threads", "subpages", "reuse"])[["macc_s", "op_p99_ns", "acc_per_fault",
                                                                 "kb_in_per_kacc"]].median()
    out = []
    for (th, s, r), _ in d.groupby(["threads", "subpages", "reuse"]):
        try:
            b, v = m.loc[(base, th, s, r)], m.loc[(vs, th, s, r)]
        except KeyError:
            continue
        out.append({"threads": th, "subpages": s, "reuse": r, "speedup": v["macc_s"] / b["macc_s"],
                    "p99_ratio": b["op_p99_ns"] / v["op_p99_ns"],
                    f"acc_per_fault_{base}": b["acc_per_fault"], f"acc_per_fault_{vs}": v["acc_per_fault"],
                    f"kB_in_per_kacc_{base}": b["kb_in_per_kacc"], f"kB_in_per_kacc_{vs}": v["kb_in_per_kacc"]})
    return pd.DataFrame(out)


def crossing(x, y):
    """First reuse where the ratio crosses 1 (log-linear interpolation), else NaN."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    for i in range(len(x) - 1):
        if np.isfinite(y[i]) and np.isfinite(y[i + 1]) and (y[i] - 1) * (y[i + 1] - 1) <= 0 and y[i] != y[i + 1]:
            lx = np.log10(x[i]) + (np.log10(x[i + 1]) - np.log10(x[i])) * (1 - y[i]) / (y[i + 1] - y[i])
            return 10 ** lx
    return np.nan


def plot_breakeven(df, run=None, threads=None, base="4k", vs="thp_swapin"):
    be = breakeven(df, base, vs)
    if threads is not None:
        be = be[be["threads"] == threads]
    th = sorted(be["threads"].unique())
    fig, ax = plt.subplots(figsize=(9, 5))
    marks = ["o", "s", "D", "v"]
    rows = []
    for i, s in enumerate(sorted(be["subpages"].unique())):
        g = be[be["subpages"] == s].sort_values("reuse")
        col = SERIES[i % len(SERIES)]
        lab = f"S={s} of 512 subpages ({100 * s / 512:.0f}%)"
        ax.plot(g["reuse"], g["speedup"], "-", color=col, marker=marks[i % 4], label=lab + ": throughput",
                markeredgecolor="white")
        ax.plot(g["reuse"], g["p99_ratio"], "--", color=col, marker=marks[i % 4], label=lab + ": p99 op latency",
                markerfacecolor="white", markeredgecolor=col)
        for metric, lsy in (("speedup", "throughput"), ("p99_ratio", "p99")):
            xc = crossing(g["reuse"], g[metric])
            rows.append({"subpages": s, "metric": lsy, "break_even_reuse": xc})
            if np.isfinite(xc):
                ax.plot([xc], [1], marker="o", ms=9, mfc="none", mec=INK, mew=1.2, zorder=5)
        _label_end(ax, g["reuse"].to_numpy(), g["speedup"].to_numpy(), f"S={s}", col)
    ax.axhline(1, color=INK, ls=":", lw=1)
    ax.set_xscale("log")
    ax.set_yscale("log", base=2)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:g}x"))
    ax.set_xlabel("Accesses per region visit = per 2 MB swap-in (log)")
    ax.set_ylabel(f"{NAME[vs]} over {NAME[base]}  (>1 = THP better)")
    ax.set_title(f"Break-even of 2 MB pages vs reuse per fault ({', '.join(map(str, th))} thread(s))")
    ax.legend(fontsize=7.5, loc="upper left", bbox_to_anchor=(1.02, 1))
    ax.text(0.99, 0.02, "open circle = break-even (ratio crosses 1)", transform=ax.transAxes, ha="right",
            fontsize=7.5, color=MUTED)
    fig.tight_layout()
    if run is not None:
        show(fig, f"C_breakeven_{vs}_t{'-'.join(map(str, th))}", run)
    return be, pd.DataFrame(rows).pivot(index="subpages", columns="metric", values="break_even_reuse")


# --- hypotheses ------------------------------------------------------------------------

def hypotheses(pressure_df, threads=1):
    """The user's three hypotheses for graph B, with the numbers that decide them."""
    d = pressure_df[(pressure_df["threads"] == threads)]
    bare = d[d["run_type"] == "bare"].groupby(["config", "budget_pct"])["walk_pct"].median().unstack(0)
    rows = []
    if {"4k", "thp"} <= set(bare.columns) or {"4k", "thp_swapin"} <= set(bare.columns):
        top = bare.index.max()
        for c in ("thp", "thp_swapin"):
            if c in bare:
                gain = bare["4k"] - bare[c]
                rows.append({"hypothesis": f"H1 TLB gain at {top:g}% ({NAME[c]})",
                             "numbers": f"walk % 4K {bare.loc[top, '4k']:.1f} vs {bare.loc[top, c]:.1f}",
                             "holds": bool(gain.loc[top] > 0)})
                g = gain.sort_index(ascending=False)
                rows.append({"hypothesis": f"H2 gain shrinks with pressure ({NAME[c]})",
                             "numbers": " -> ".join(f"{b:g}%:{v:.1f}" for b, v in g.items()),
                             "holds": bool(g.iloc[-1] < g.iloc[0])})
    b = d[d["run_type"] == "bpftrace"]
    if "fault_p50_us" in b:
        lim = b[b["budget_pct"] < 100]
        for c in sorted(lim["config"].unique(), key=CONFIGS.index):
            g = lim[lim["config"] == c].groupby("budget_pct")[["fault_p50_us", "fault_p99_us"]].median() \
                .sort_index(ascending=False)
            if len(g) >= 2:
                rho = pd.Series(range(len(g)), index=g.index).corr(g["fault_p50_us"], method="spearman")
                rows.append({"hypothesis": f"H3 fault latency rises with pressure ({NAME[c]})",
                             "numbers": "p50 " + " -> ".join(f"{bb:g}%:{v:.0f}us" for bb, v in g["fault_p50_us"].items())
                             + f" (Spearman {rho:+.2f})", "holds": bool(rho > 0.5)})
    return pd.DataFrame(rows)
