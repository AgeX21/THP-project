"""
Loading, checking, cleaning and plotting experiment-3 results (harness/run-exp3.py).
Used by analysis/exp3.ipynb; the notebook only chooses what to show.

    run = exp3.load()                    # newest sweep (or a name / path)
    checks = exp3.verify(run)            # one row per problem: FAIL / WARN
    clean = exp3.sanitize(run, checks)   # same dict, failed runs and outliers removed
    exp3.plot_lifecycle(clean, swapin="off", max_ptes_swap=64, scan_sleep_ms=100)
    exp3.plot_config(clean, swapin="off")

Time: t = 0 is the start of the first GAPBS trial; the memory limit is written at
t = onset_s (warm_s). "Pressure phase" = onset -> end of the last trial; "steady state"
= the pressure phase minus its first SETTLE_S seconds.
"""

import io
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import common

PAGE = 4096
SETTLE_S = 30            # seconds after the onset that are not "steady state"
SPIKE_S = 20             # window after the onset searched for the split / swap-out spike

INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
RED, GREEN, BLUE, ORANGE, GREY = "#d62728", "#2ca02c", "#1f77b4", "#f47230", "#9a9a9a"
# scan intervals: line style + marker (colour is the metric, as in the mock-ups)
STYLE = {0: ("-", "o"), 1: ("--", "s"), 2: (":", "D"), 3: ("-.", "v")}
# max_ptes_swap thresholds in the saturation plot (sequential, light -> dark)
SEQ = ["#c6dbef", "#9ecae1", "#6baed6", "#3182bd", "#08519c", "#08306b"]
STATUS = [("scan_ok", "collapse attempted", GREEN), ("scan_ex_swap", "too many swap PTEs", RED),
          ("scan_lack_ref", "< 256 referenced present PTEs", ORANGE), ("scan_ex_none", "too many empty PTEs", "#8c6bb1"),
          ("scan_other", "other", GREY)]

KEYS = ["kernel", "budget_pct", "trials", "swapin", "khugepaged", "max_ptes_swap", "scan_sleep_ms", "pages_to_scan"]


def style():
    plt.rcParams.update({
        "font.family": "serif", "font.size": 10, "figure.dpi": 100, "savefig.dpi": 200,
        "savefig.bbox": "tight", "text.color": INK, "axes.labelcolor": INK, "axes.titlesize": 11,
        "axes.titlelocation": "left", "xtick.color": MUTED, "ytick.color": MUTED,
        "axes.edgecolor": "#bbbbbb", "axes.grid": True, "grid.color": GRID, "grid.linewidth": .8,
        "axes.axisbelow": True, "legend.frameon": False, "axes.spines.top": False,
        "axes.spines.right": False, "lines.linewidth": 1.8, "lines.markersize": 6})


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


def scan_rate(sleep_ms, pages_to_scan=4096):
    """2 MB regions khugepaged may scan per second."""
    return pages_to_scan / 512 / (sleep_ms / 1000)


def interval_label(sleep_ms, pages_to_scan=4096):
    return f"{int(sleep_ms):,} ms ({scan_rate(sleep_ms, pages_to_scan):g} regions/s)"


# --- loading ----------------------------------------------------------------------

def available():
    return [d.name for d in common.results_dirs("sweep")]


def load(name=None) -> dict:
    """{"path", "runs" (one row per run + derived metrics), "ts" (sampler), "bpf" (khugepaged
    ticks), "flags"}. None = newest sweep."""
    path = common.results_dir("sweep", name)
    runs = pd.read_csv(path / "runs.csv")
    ts = pd.read_csv(path / "timeseries.csv") if (path / "timeseries.csv").exists() else pd.DataFrame()
    bpf = pd.read_csv(path / "bpf.csv") if (path / "bpf.csv").exists() else pd.DataFrame()
    flags = (path / "flags.txt").read_text(errors="ignore") if (path / "flags.txt").exists() else ""
    runs["error"] = runs.get("error", pd.Series("", index=runs.index)).fillna("").astype(str)
    run = {"path": path, "ts": ts, "bpf": bpf, "flags": flags}
    run["runs"] = derive(runs, ts, bpf)
    return run


def _window(df, run_id, t_lo, t_hi):
    """First and last row of one run inside [t_lo, t_hi]."""
    d = df[(df["run"] == run_id) & (df["t"] >= t_lo - 1e-6) & (df["t"] <= t_hi + 1e-6)]
    return (d.iloc[0], d.iloc[-1]) if len(d) >= 2 else (None, None)


def _delta(df, run_id, t_lo, t_hi, cols):
    a, b = _window(df, run_id, t_lo, t_hi)
    if a is None:
        return {c: np.nan for c in cols}, np.nan
    out = {}
    for c in cols:
        out[c] = (pd.to_numeric(b.get(c), errors="coerce") - pd.to_numeric(a.get(c), errors="coerce")
                  if c in df else np.nan)
    return out, b["t"] - a["t"]


def trial_ends(row):
    """End time (s since t = 0) of every trial, from the cumulative trial times."""
    s = str(row.get("trial_times", "") or "")
    times = [float(x) for x in s.split() if x not in ("", "nan")]
    return np.cumsum(times), np.array(times)


def derive(runs: pd.DataFrame, ts: pd.DataFrame, bpf: pd.DataFrame) -> pd.DataFrame:
    runs = runs.copy()
    vm = ["thp_collapse_alloc", "thp_collapse_alloc_failed", "thp_swpout", "thp_swpout_fallback", "thp_split_page",
          "thp_split_pmd", "thp_swpin", "thp_swpin_fallback", "thp_fault_alloc", "pswpin", "pswpout", "pgmajfault",
          "full_scans"]
    bp = ["coll_ok", "coll_alloc_fail", "coll_charge_fail", "coll_other", "si_pages", "si_calls", "si_fail",
          "rd_sync", "rd_async"] + [s for s, _, _ in STATUS]
    rows = []
    for _, r in runs.iterrows():
        rid = r["run"]
        onset = r.get("onset_s") if pd.notna(r.get("onset_s")) else 0.0
        end = r.get("total_s") if pd.notna(r.get("total_s")) else np.nan
        o = {"run": rid}
        if not np.isnan(end) and len(ts):
            dv, dur = _delta(ts, rid, onset, end, vm)
            o.update({f"p_{k}": v for k, v in dv.items()})
            o["p_dur_s"] = dur
            ds, sdur = _delta(ts, rid, onset + SETTLE_S, end, vm)
            o.update({f"s_{k}": v for k, v in ds.items()})
            o["s_dur_s"] = sdur
            last = ts[(ts["run"] == rid) & (ts["t"] <= end + 1e-6)].tail(1)
            if len(last):
                o["huge_cov_end"] = 100 * pd.to_numeric(last["cg_anon_thp"], errors="coerce").iloc[0] / \
                    pd.to_numeric(last["cg_anon"], errors="coerce").iloc[0]
        if not np.isnan(end) and len(bpf):
            db, bdur = _delta(bpf, rid, onset, end, bp)
            o.update({f"pb_{k}": v for k, v in db.items()})
            o["pb_dur_s"] = bdur
        ends, times = trial_ends(r)
        after = times[(ends - times) >= onset] if len(times) else times
        o["trial_mean_s"] = float(np.mean(times)) if len(times) else np.nan
        o["trial_mean_pressure_s"] = float(np.mean(after)) if len(after) else np.nan
        rows.append(o)
    d = pd.DataFrame(rows)
    runs = runs.merge(d, on="run", how="left")
    if "p_dur_s" not in runs:
        return runs

    def div(a, b):
        return a / b.replace(0, np.nan)

    runs["collapses"] = runs["p_thp_collapse_alloc"]
    runs["collapses_per_min"] = 60 * div(runs["p_thp_collapse_alloc"], runs["p_dur_s"])
    runs["removed_per_s"] = div(runs["p_thp_swpout"] + runs["p_thp_split_page"], runs["p_dur_s"])
    runs["s_collapses_per_s"] = div(runs["s_thp_collapse_alloc"], runs["s_dur_s"])
    runs["s_removed_per_s"] = div(runs["s_thp_swpout"] + runs["s_thp_split_page"], runs["s_dur_s"])
    runs["s_thp_swpin_per_s"] = div(runs["s_thp_swpin"], runs["s_dur_s"])
    runs["swapin_mb_s"] = div(runs["p_pswpin"] * PAGE / 2 ** 20, runs["p_dur_s"])
    if "pb_si_pages" in runs:
        runs["kh_swapin_mb_s"] = div(runs["pb_si_pages"] * PAGE / 2 ** 20, runs["pb_dur_s"])
        runs["kh_read_mb_s"] = div((runs["pb_rd_sync"].fillna(0) + runs["pb_rd_async"].fillna(0)) * PAGE / 2 ** 20,
                                   runs["pb_dur_s"])
        runs["kh_kb_per_collapse"] = div(runs["pb_si_pages"] * PAGE / 1024, runs["pb_coll_ok"])
        runs["kh_share_of_swapin"] = 100 * div(runs["pb_si_pages"], runs["p_pswpin"])
    return runs


# --- rates over time ---------------------------------------------------------------

def rates(run, run_id, smooth_s=5.0) -> pd.DataFrame:
    """Per-second rates of one run (sampler + bpftrace), rolling mean over smooth_s."""
    ts = run["ts"][run["ts"]["run"] == run_id].sort_values("t").reset_index(drop=True)
    if ts.empty:
        return ts
    out = pd.DataFrame({"t": ts["t"]})
    dt = ts["t"].diff()

    def rate(series):
        return pd.to_numeric(series, errors="coerce").diff() / dt

    out["removed"] = rate(ts["thp_swpout"]) + rate(ts["thp_split_page"])
    out["swpout"] = rate(ts["thp_swpout"])
    out["split"] = rate(ts["thp_split_page"])
    out["collapse"] = rate(ts["thp_collapse_alloc"])
    out["thp_swpin"] = rate(ts["thp_swpin"])
    out["thp_fault"] = rate(ts["thp_fault_alloc"])
    out["pswpin_mb"] = rate(ts["pswpin"]) * PAGE / 2 ** 20
    anon = pd.to_numeric(ts["cg_anon"], errors="coerce")
    out["huge_gb"] = pd.to_numeric(ts["cg_anon_thp"], errors="coerce") / 2 ** 30
    out["anon_gb"] = anon / 2 ** 30
    out["huge_cov"] = 100 * out["huge_gb"] / out["anon_gb"].replace(0, np.nan)
    out["current_gb"] = pd.to_numeric(ts["cg_current"], errors="coerce") / 2 ** 30
    b = run["bpf"]
    if len(b):
        b = b[b["run"] == run_id].sort_values("t")
        if len(b) > 1:
            bdt = b["t"].diff()
            br = pd.DataFrame({"t": b["t"],
                               "kh_swapin_mb": b["si_pages"].diff() * PAGE / 2 ** 20 / bdt,
                               "kh_collapse": b["coll_ok"].diff() / bdt})
            out = pd.merge_asof(out.sort_values("t"), br.dropna().sort_values("t"), on="t", direction="nearest",
                                tolerance=1.0)
    n = max(1, int(round(smooth_s / max(dt.median() if dt.notna().any() else 1, 1e-3))))
    cols = [c for c in out.columns if c not in ("t", "huge_gb", "anon_gb", "huge_cov", "current_gb")]
    out[cols] = out[cols].rolling(n, min_periods=1, center=True).mean()
    return out


def mean_rates(run, run_ids, smooth_s=5.0, step=1.0):
    """Rates of several repetitions on a common time grid: mean and per-repetition."""
    per = {rid: rates(run, rid, smooth_s) for rid in run_ids}
    per = {k: v for k, v in per.items() if len(v)}
    if not per:
        return pd.DataFrame(), per
    t_max = min(v["t"].max() for v in per.values())
    grid = np.arange(0, t_max, step)
    stacked = []
    for v in per.values():
        g = pd.DataFrame({"t": grid})
        stacked.append(pd.merge_asof(g, v.sort_values("t"), on="t", direction="nearest"))
    mean = pd.concat(stacked).groupby("t").mean().reset_index()
    return mean, per


# --- verification -------------------------------------------------------------------

def verify(run) -> pd.DataFrame:
    """Every problem found, one row each: run ('all' = whole sweep), level, check, detail.
    FAIL rows are dropped by sanitize(); WARN rows are for reading."""
    df, rows = run["runs"], []

    def add(rid, level, check, detail):
        rows.append({"run": rid, "level": level, "check": check, "detail": detail})

    for line in run["flags"].splitlines():
        if line.startswith("WARN"):
            add("all", "WARN", "machine state", line[5:].strip())
    if "-hermit" not in run["flags"]:
        add("all", "WARN", "machine state", "flags.txt does not show a hermit kernel")

    for _, r in df.iterrows():
        rid = r["run"]
        if r["error"]:
            add(rid, "FAIL", "run error", r["error"])
        if pd.notna(r.get("bench_rc")) and r.get("bench_rc") not in (0, "0"):
            add(rid, "FAIL", "GAPBS exit code", f"rc={r.get('bench_rc')}")
        if str(r.get("timed_out")) == "True":
            add(rid, "FAIL", "timeout", "run killed by --max-s")
        if r.get("trials_done", 0) != r.get("trials"):
            add(rid, "FAIL", "trial count", f"{r.get('trials_done')} of {r.get('trials')} trials")
        if r.get("oom_kill", 0) and r.get("oom_kill", 0) > 0:
            add(rid, "FAIL", "OOM kill", f"{r['oom_kill']} OOM kills in the cgroup")
        # knobs really applied
        want_flag = "Y" if r["swapin"] == "on" else "N"
        if str(r.get("swapin_flag_read")) not in (want_flag, "n/a"):
            add(rid, "FAIL", "thp_swapin flag", f"read {r.get('swapin_flag_read')}, wanted {want_flag}")
        if str(r.get("speculative_lock_read")) == "Y":
            add(rid, "FAIL", "speculative_lock", "Y silently disables THP swap-in")
        for k, rk in (("max_ptes_swap", "max_ptes_swap_read"), ("scan_sleep_ms", "scan_sleep_ms_read"),
                      ("pages_to_scan", "pages_to_scan_read")):
            if str(r.get(rk)) != str(r.get(k)):
                add(rid, "FAIL", f"knob {k}", f"read back {r.get(rk)}, wanted {r.get(k)}")
        if str(r.get("thp_enabled_read")) != "always":
            add(rid, "FAIL", "THP enabled", f"{r.get('thp_enabled_read')} (GAPBS needs 'always')")
        # the experiment really happened
        cov = pd.to_numeric(r.get("cg_anon_thp_at_onset"), errors="coerce") / \
            pd.to_numeric(r.get("cg_anon_at_onset"), errors="coerce")
        if pd.notna(cov) and cov < 0.5:
            add(rid, "WARN", "THP coverage at onset", f"only {100 * cov:.0f}% of anon memory is huge before pressure")
        if r.get("limit_bytes", 0) and pd.notna(r.get("cg_current_max")) and r["cg_current_max"] > 1.02 * r["limit_bytes"]:
            add(rid, "WARN", "limit", "memory.current went over memory.max (sampler saw a value above it)")
        if r.get("limit_bytes", 0) and not (r.get("p_pswpout", 0) > 0):
            add(rid, "FAIL", "no swap-out", "a limit was set but nothing was swapped out")
        if r["swapin"] == "on" and r.get("limit_bytes", 0) and not (r.get("d_thp_swpin", 0) > 0):
            add(rid, "FAIL", "THP swap-in silent", "swap-in on, but thp_swpin = 0 (4 KB fallback)")
        if r["swapin"] == "off" and r.get("d_thp_swpin", 0) > 0:
            add(rid, "FAIL", "THP swap-in leaked", f"swap-in off, but thp_swpin = {r['d_thp_swpin']}")
        if r.get("d_thp_swpin_fallback", 0) > 0:
            add(rid, "WARN", "THP swap-in fallback", f"thp_swpin_fallback = {r['d_thp_swpin_fallback']}")
        if r.get("d_thp_swpout_fallback", 0) > 0:
            add(rid, "WARN", "THP swap-out fallback", f"{r['d_thp_swpout_fallback']} THPs split at swap-out")
        # bpftrace
        if str(r.get("bpf_ok")) != "True":
            add(rid, "FAIL", "bpftrace", "no TICK lines: khugepaged swap-in and scan results missing")
        if isinstance(r.get("bpf_dropped"), str) and r["bpf_dropped"].strip():
            add(rid, "WARN", "bpftrace probes", f"dropped (missing on this kernel): {r['bpf_dropped']}")
        if r.get("khugepaged") == "on" and r.get("max_ptes_swap") == 0 and r.get("pb_si_pages", 0) > 0:
            add(rid, "WARN", "swap-in at max_ptes_swap=0", f"{r['pb_si_pages']:.0f} pages: the probe counts more than it should")
        if pd.notna(r.get("pb_coll_ok")) and pd.notna(r.get("p_thp_collapse_alloc")) and \
                abs(r["pb_coll_ok"] - r["p_thp_collapse_alloc"]) > max(2, 0.05 * r["p_thp_collapse_alloc"]):
            add(rid, "WARN", "collapse count", f"bpftrace {r['pb_coll_ok']:.0f} vs vmstat {r['p_thp_collapse_alloc']:.0f}")
        if r.get("khugepaged") == "on" and pd.notna(r.get("kh_kb_per_collapse")) and \
                r["kh_kb_per_collapse"] > 4 * r["max_ptes_swap"] + 1:
            add(rid, "WARN", "KB per collapse", f"{r['kh_kb_per_collapse']:.0f} KB > max_ptes_swap x 4 KB")
        if r.get("khugepaged") == "off" and r.get("p_thp_collapse_alloc", 0) > 2:
            add(rid, "WARN", "baseline", f"khugepaged 'off' still collapsed {r['p_thp_collapse_alloc']:.0f} pages")
        if r.get("max_ptes_swap", 0) > 256 and r.get("khugepaged") == "on":
            pass   # expected to behave like <= 256 (referenced check), see README
    return pd.DataFrame(rows, columns=["run", "level", "check", "detail"])


def sanitize(run, checks: pd.DataFrame, mad_k=3.5, rel=0.25) -> dict:
    """Copy of `run` without FAIL runs and total-time outliers inside a configuration
    (> mad_k MAD from the median with 5+ reps, > rel from it with fewer). The dropped runs
    are in out["dropped"] with the reason."""
    df = run["runs"]
    bad = set(checks.loc[(checks["level"] == "FAIL") & (checks["run"] != "all"), "run"])
    dropped = [{"run": r, "reason": "FAIL check"} for r in sorted(bad)]
    keep = df[~df["run"].isin(bad)].copy()
    for _, g in keep.groupby(KEYS, dropna=False):
        x = g["total_s"]
        med = x.median()
        if len(g) >= 5:
            mad = (x - med).abs().median() * 1.4826
            out = g[(x - med).abs() > mad_k * mad] if mad > 0 else g.iloc[0:0]
        elif len(g) >= 2:
            out = g[(x - med).abs() > rel * med]
        else:
            out = g.iloc[0:0]
        for rid in out["run"]:
            dropped.append({"run": rid, "reason": f"total time outlier ({x[g['run'] == rid].iloc[0]:.0f} s vs median {med:.0f} s)"})
    keep = keep[~keep["run"].isin([d["run"] for d in dropped])]
    clean = dict(run, runs=keep, dropped=pd.DataFrame(dropped, columns=["run", "reason"]))
    return clean


def summary(run) -> pd.DataFrame:
    """Mean and std per configuration of the graph metrics."""
    cols = ["total_s", "trial_mean_pressure_s", "collapses_per_min", "kh_swapin_mb_s", "kh_read_mb_s",
            "kh_kb_per_collapse", "removed_per_s", "s_collapses_per_s", "s_removed_per_s", "huge_cov_end",
            "swapin_mb_s", "kh_share_of_swapin"]
    cols = [c for c in cols if c in run["runs"]]
    g = run["runs"].groupby(["swapin", "khugepaged", "scan_sleep_ms", "max_ptes_swap"])[cols]
    out = g.mean().round(2)
    out.insert(0, "reps", g.size())
    return out


# --- graph 1: lifecycle --------------------------------------------------------------

def select(run, **kw):
    df = run["runs"]
    for k, v in kw.items():
        if v is not None:
            df = df[df[k] == v]
    return df


def plot_lifecycle(run, swapin="off", max_ptes_swap=64, scan_sleep_ms=100, khugepaged="on", log=False,
                   smooth_s=5.0, show_reps=True, t_max=None, save_as=None):
    """THP events/s over time for one configuration (mean of its repetitions; faint = each
    repetition), with the huge-page coverage of the cgroup underneath."""
    sel = select(run, swapin=swapin, khugepaged=khugepaged,
                 **({} if khugepaged == "off" else dict(max_ptes_swap=max_ptes_swap, scan_sleep_ms=scan_sleep_ms)))
    if sel.empty:
        print("no run for this configuration")
        return
    mean, per = mean_rates(run, sel["run"].tolist(), smooth_s)
    onset = sel["onset_s"].median()
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(8, 6), sharex=True, gridspec_kw={"height_ratios": [2.2, 1]})
    series = [("removed", "Huge pages removed by reclaim (swapped out whole or split)", RED, "-"),
              ("collapse", "Collapses by khugepaged", GREEN, "--")]
    if mean["thp_swpin"].fillna(0).sum() > 0:
        series.append(("thp_swpin", "Whole-THP swap-ins (Hermit)", ORANGE, ":"))
    if mean["thp_fault"].fillna(0).sum() > 0:
        series.append(("thp_fault", "THPs allocated at fault", GREY, "-."))
    for col, label, color, ls in series:
        if show_reps and len(per) > 1:
            for v in per.values():
                ax.plot(v["t"], v[col], color=color, lw=.6, alpha=.25, ls=ls)
        ax.plot(mean["t"], mean[col], color=color, ls=ls, label=label)
    if log:
        ax.set_yscale("symlog", linthresh=1)
    else:
        ax.set_ylim(bottom=0)
    ax.set_ylabel("THP events (per second)")
    cfg = "khugepaged off" if khugepaged == "off" else \
        f"max_ptes_swap = {max_ptes_swap}, scan interval {interval_label(scan_sleep_ms, sel['pages_to_scan'].iloc[0])}"
    ax.set_title(f"Huge page lifecycle under memory pressure\n{cfg}\nTHP swap-in {swapin}, "
                 f"budget {sel['budget_pct'].iloc[0]}%, {len(per)} rep(s), {smooth_s:g} s rolling mean",
                 fontsize=10)
    ax.legend(loc="upper right", fontsize=8.5)

    ax2.plot(mean["t"], mean["huge_cov"], color=BLUE, label="huge share of cgroup anon memory (%)")
    ax2.set_ylabel("Huge coverage (%)")
    ax2.set_ylim(0, 105)
    ax3 = ax2.twinx()
    ax3.plot(mean["t"], mean["huge_gb"], color=BLUE, lw=.8, ls="--", alpha=.6)
    ax3.set_ylabel("anon_thp (GB, dashed)", color=MUTED)
    ax3.grid(False)
    ax3.spines["right"].set_visible(True)
    ax3.set_ylim(bottom=0)
    ax2.set_xlabel("Elapsed time since the first trial (s)")
    for a in (ax, ax2):
        a.axvline(onset, color=INK, lw=1, ls=":")
        a.axvspan(onset, onset + SETTLE_S, color="#f3f3f3", zorder=0)
    ax.annotate("limit set", (onset, 1), xycoords=("data", "axes fraction"), xytext=(3, -12),
                textcoords="offset points", fontsize=8, color=MUTED)
    end = sel["total_s"].median()
    ax.set_xlim(0, t_max or end)
    fig.tight_layout()
    show(fig, save_as, run)


def steady_table(run) -> pd.DataFrame:
    """Steady-state rates per configuration (mean over repetitions)."""
    cols = ["s_collapses_per_s", "s_removed_per_s", "s_thp_swpin_per_s", "huge_cov_end", "total_s"]
    df = run["runs"].copy()
    df["regions_per_s"] = scan_rate(df["scan_sleep_ms"], df["pages_to_scan"])
    return df.groupby(["swapin", "khugepaged", "scan_sleep_ms", "regions_per_s", "max_ptes_swap"])[cols].mean().round(3)


def plot_steady(run, save_as=None):
    """Thrashing check: steady-state collapse and removal rates vs threshold, one line per
    scan interval, one column per swap-in mode. Both > 0 and similar = churn."""
    df = run["runs"][run["runs"]["khugepaged"] == "on"]
    modes = [m for m in ("off", "on") if m in set(df["swapin"])]
    if not modes:
        return
    fig, axes = plt.subplots(2, len(modes), figsize=(4.6 * len(modes), 5.6), sharex=True, squeeze=False)
    xs = sorted(df["max_ptes_swap"].unique())
    pos = {v: i for i, v in enumerate(xs)}
    for j, m in enumerate(modes):
        d = df[df["swapin"] == m]
        for k, (sl, g) in enumerate(d.groupby("scan_sleep_ms")):
            ls, mk = STYLE[k % 4]
            agg = g.groupby("max_ptes_swap")[["s_collapses_per_s", "s_removed_per_s"]].agg(["mean", "std"])
            x = [pos[v] for v in agg.index]
            lab = interval_label(sl, g["pages_to_scan"].iloc[0])
            axes[0, j].errorbar(x, agg[("s_collapses_per_s", "mean")], agg[("s_collapses_per_s", "std")],
                                color=GREEN, ls=ls, marker=mk, capsize=3, label=lab)
            axes[1, j].errorbar(x, agg[("s_removed_per_s", "mean")], agg[("s_removed_per_s", "std")],
                                color=RED, ls=ls, marker=mk, capsize=3, label=lab)
        axes[0, j].set_title(f"THP swap-in {m}")
        axes[1, j].set_xticks(range(len(xs)))
        axes[1, j].set_xticklabels(xs)
        axes[1, j].set_xlabel("max_ptes_swap threshold")
        for i in range(2):
            axes[i, j].set_ylim(bottom=0)
    axes[0, 0].set_ylabel("Steady collapses / s")
    axes[1, 0].set_ylabel("Steady huge pages\nremoved by reclaim / s")
    axes[0, 0].legend(fontsize=8)
    fig.suptitle(f"Steady state (from onset + {SETTLE_S} s): what khugepaged builds, reclaim removes",
                 x=0.01, ha="left", fontsize=11)
    fig.tight_layout()
    show(fig, save_as, run)


# --- graph 2: daemon configuration ---------------------------------------------------

def _agg(df, col):
    return df.groupby("max_ptes_swap")[col].agg(["mean", "std"])


def plot_config(run, swapin="off", read_col="kh_swapin_mb_s", save_as=None):
    """The mock-up: collapses/min (left) and khugepaged swap-in MB/s (right) vs max_ptes_swap,
    solid/dashed per scan interval. read_col='kh_read_mb_s' uses the reads khugepaged issued
    (incl. readahead) instead of the PTEs it swapped in."""
    df = select(run, swapin=swapin, khugepaged="on")
    if df.empty or read_col not in df:
        print("nothing to plot")
        return
    xs = sorted(df["max_ptes_swap"].unique())
    pos = {v: i for i, v in enumerate(xs)}
    fig, ax = plt.subplots(figsize=(8, 4.8))
    ax2 = ax.twinx()
    handles = []
    for k, (sl, g) in enumerate(df.groupby("scan_sleep_ms")):
        ls = STYLE[k % 4][0]
        a, b = _agg(g, "collapses_per_min"), _agg(g, read_col)
        h1 = ax.errorbar([pos[v] for v in a.index], a["mean"], a["std"], color=BLUE, ls=ls,
                         marker="o" if k == 0 else "s", capsize=3, label=f"Collapses: {int(sl):,} ms (left)")
        h2 = ax2.errorbar([pos[v] for v in b.index], b["mean"], b["std"], color=RED, ls=ls,
                          marker="^" if k == 0 else "v", capsize=3, label=f"Swap read BW: {int(sl):,} ms (right)")
        handles += [h1, h2]
    handles = handles[0::2] + handles[1::2]
    ax.set_xticks(range(len(xs)))
    ax.set_xticklabels(xs)
    ax.set_xlabel("max_ptes_swap threshold")
    ax.set_ylabel("PMD collapses / minute")
    ax2.set_ylabel("khugepaged swap-in throughput (MB/s)")
    ax2.spines["right"].set_visible(True)
    ax2.grid(False)
    ax.set_ylim(bottom=0)
    ax2.set_ylim(bottom=0)
    if 511 in pos and 256 in pos:
        ax.axvspan(pos[256] + .02, pos[511] + .4, color="#f5f5f5", zorder=0)
        ax.text(pos[256] + .1, .03, "> 256: capped by the\nreferenced-page check", transform=ax.get_xaxis_transform(),
                fontsize=7.5, color=MUTED, va="bottom")
    ax.set_title(f"Daemon configuration: collapse rate vs swap-in I/O (THP swap-in {swapin}, "
                 f"pages_to_scan {df['pages_to_scan'].iloc[0]})", fontsize=10)
    ax.legend(handles=handles, loc="upper left", fontsize=8.5)
    fig.tight_layout()
    show(fig, save_as, run)


def plot_config_panels(run, save_as=None):
    """Same data without twin axes, plus the cost/benefit: collapses/min, khugepaged swap-in
    MB/s, KB swapped in per collapse (with the max_ptes_swap x 4 KB bound) and total time
    (dotted = khugepaged off). Columns = swap-in mode."""
    df = run["runs"]
    on = df[df["khugepaged"] == "on"]
    modes = [m for m in ("off", "on") if m in set(on["swapin"])]
    if not modes:
        return
    xs = sorted(on["max_ptes_swap"].unique())
    pos = {v: i for i, v in enumerate(xs)}
    rows = [("collapses_per_min", "Collapses / min", BLUE), ("kh_swapin_mb_s", "khugepaged swap-in (MB/s)", RED),
            ("kh_kb_per_collapse", "KB swapped in / collapse", "#8c564b"), ("total_s", "Total time (s)", INK)]
    rows = [r for r in rows if r[0] in df]
    fig, axes = plt.subplots(len(rows), len(modes), figsize=(4.6 * len(modes), 2.3 * len(rows)), sharex=True,
                             squeeze=False)
    for j, m in enumerate(modes):
        d = on[on["swapin"] == m]
        for i, (col, lab, color) in enumerate(rows):
            ax = axes[i, j]
            for k, (sl, g) in enumerate(d.groupby("scan_sleep_ms")):
                ls, mk = STYLE[k % 4]
                a = _agg(g, col)
                ax.errorbar([pos[v] for v in a.index], a["mean"], a["std"], color=color, ls=ls, marker=mk,
                            capsize=3, label=interval_label(sl, g["pages_to_scan"].iloc[0]))
            if col == "kh_kb_per_collapse":
                ax.plot(range(len(xs)), [4 * x for x in xs], color=MUTED, lw=.8, ls=":", label="bound: threshold x 4 KB")
            if col == "total_s":
                base = df[(df["khugepaged"] == "off") & (df["swapin"] == m)]["total_s"]
                if len(base):
                    ax.axhline(base.mean(), color=MUTED, ls=":", lw=1.2, label="khugepaged off")
            if col != "total_s":
                ax.set_ylim(bottom=0)
            if j == 0:
                ax.set_ylabel(lab)
            if i == 0:
                ax.set_title(f"THP swap-in {m}")
        axes[-1, j].set_xticks(range(len(xs)))
        axes[-1, j].set_xticklabels(xs)
        axes[-1, j].set_xlabel("max_ptes_swap threshold")
    axes[0, 0].legend(fontsize=7.5)
    for i, (col, _, _) in enumerate(rows):
        if col in ("kh_kb_per_collapse", "total_s"):
            axes[i, 0].legend(fontsize=7.5)
    fig.tight_layout()
    show(fig, save_as, run)


def plot_saturation(run, swapin="off", thresholds=None, save_as=None):
    """Hypothesis 3: cumulative collapses since the onset, one line per configuration
    (colour = threshold, style = scan interval). Mean of the repetitions."""
    df = select(run, swapin=swapin, khugepaged="on")
    if thresholds:
        df = df[df["max_ptes_swap"].isin(thresholds)]
    if df.empty:
        return
    ths = sorted(df["max_ptes_swap"].unique())
    cmap = {t: SEQ[min(len(SEQ) - 1, int(i * (len(SEQ) - 1) / max(1, len(ths) - 1)))] for i, t in enumerate(ths)}
    ts = run["ts"]
    fig, ax = plt.subplots(figsize=(8, 4.6))
    for k, (sl, g0) in enumerate(df.groupby("scan_sleep_ms")):
        ls = STYLE[k % 4][0]
        for th, g in g0.groupby("max_ptes_swap"):
            curves = []
            for _, r in g.iterrows():
                d = ts[(ts["run"] == r["run"]) & (ts["t"] >= r["onset_s"]) & (ts["t"] <= r["total_s"])]
                if len(d) < 2:
                    continue
                c = pd.Series(d["thp_collapse_alloc"].values - d["thp_collapse_alloc"].iloc[0],
                              index=np.round(d["t"].values - r["onset_s"]))
                curves.append(c[~c.index.duplicated()])
            if not curves:
                continue
            m = pd.concat(curves, axis=1).dropna().mean(axis=1)
            ax.plot(m.index, m.values, color=cmap[th], ls=ls,
                    label=f"{th:>3}, {int(sl):,} ms")
    ax.set_xlabel("Seconds since the memory limit was set")
    ax.set_ylabel("Cumulative PMD collapses")
    ax.set_ylim(bottom=0)
    ax.set_xlim(left=0)
    ax.set_title(f"Collapse saturation over time (THP swap-in {swapin}); legend: max_ptes_swap, scan interval",
                 fontsize=10)
    ax.legend(fontsize=7.5, ncol=2)
    fig.tight_layout()
    show(fig, save_as, run)


def plot_scan_status(run, swapin="off", save_as=None):
    """Why khugepaged skipped regions during the pressure phase: share of scanned
    PTE-mapped regions per result, per threshold and scan interval."""
    df = select(run, swapin=swapin, khugepaged="on")
    cols = [f"pb_{s}" for s, _, _ in STATUS]
    if df.empty or not all(c in df for c in cols):
        print("no bpftrace scan data")
        return
    g = df.groupby(["scan_sleep_ms", "max_ptes_swap"])[cols].mean()
    tot = g.sum(axis=1).replace(0, np.nan)
    share = 100 * g.div(tot, axis=0)
    sleeps = sorted(df["scan_sleep_ms"].unique())
    fig, axes = plt.subplots(1, len(sleeps), figsize=(4.6 * len(sleeps), 4), sharey=True, squeeze=False)
    for j, sl in enumerate(sleeps):
        ax = axes[0, j]
        s = share.loc[sl]
        bottom = np.zeros(len(s))
        for (key, lab, color) in STATUS:
            v = s[f"pb_{key}"].fillna(0).values
            ax.bar(range(len(s)), v, bottom=bottom, color=color, label=lab, width=.7)
            bottom += v
        ax.set_xticks(range(len(s)))
        ax.set_xticklabels(s.index)
        ax.set_xlabel("max_ptes_swap threshold")
        ax.set_title(f"{interval_label(sl)}")
        ax.grid(axis="x", visible=False)
    axes[0, 0].set_ylabel("% of scanned PTE-mapped regions")
    axes[0, -1].legend(fontsize=8, loc="upper left", bbox_to_anchor=(1, 1))
    fig.suptitle(f"khugepaged scan results under pressure (THP swap-in {swapin})", x=0.01, ha="left", fontsize=11)
    fig.tight_layout()
    show(fig, save_as, run)


# --- hypotheses ----------------------------------------------------------------------

def _spearman(x, y):
    x, y = pd.Series(np.asarray(x, dtype=float)), pd.Series(np.asarray(y, dtype=float))
    ok = x.notna() & y.notna()
    if ok.sum() < 3:
        return np.nan
    return x[ok].rank().corr(y[ok].rank())


def hypotheses(run) -> pd.DataFrame:
    """One row per testable statement: the numbers and a verdict (supported / not / unclear)."""
    df, out = run["runs"], []

    def add(h, swapin, detail, ok):
        out.append({"hypothesis": h, "swapin": swapin, "evidence": detail,
                    "verdict": "unclear" if ok is None else ("supported" if ok else "not supported")})

    on = df[df["khugepaged"] == "on"]
    for m, d in on.groupby("swapin"):
        a = d.groupby(["scan_sleep_ms", "max_ptes_swap"])[
            [c for c in ("collapses_per_min", "kh_swapin_mb_s", "kh_kb_per_collapse") if c in d]].mean()
        for sl in sorted(d["scan_sleep_ms"].unique()):
            s = a.loc[sl]
            th = s.index.values
            rc = _spearman(th, s["collapses_per_min"])
            add("G2-H1 collapses rise with the threshold", m, f"{sl} ms: Spearman {rc:.2f}",
                None if np.isnan(rc) else rc > 0.6)
            if "kh_swapin_mb_s" in s:
                rs = _spearman(th, s["kh_swapin_mb_s"])
                add("G2-H1 khugepaged swap-in rises with the threshold", m, f"{sl} ms: Spearman {rs:.2f}",
                    None if np.isnan(rs) else rs > 0.6)
            hi = [t for t in th if t >= 128]
            if len(hi) >= 2 and "kh_swapin_mb_s" in s:
                c0, c1 = s.loc[hi[0], "collapses_per_min"], s.loc[hi[-1], "collapses_per_min"]
                b0, b1 = s.loc[hi[0], "kh_swapin_mb_s"], s.loc[hi[-1], "kh_swapin_mb_s"]
                gc, gb = (c1 - c0) / c0 if c0 else np.nan, (b1 - b0) / b0 if b0 else np.nan
                add("G2-H1 collapses saturate while swap-in keeps rising", m,
                    f"{sl} ms, {hi[0]}->{hi[-1]}: collapses {100 * gc:+.0f}%, swap-in {100 * gb:+.0f}%",
                    None if np.isnan(gc) or np.isnan(gb) else (gc < 0.15 and gb > gc + 0.15))
        if "kh_kb_per_collapse" in a and d["scan_sleep_ms"].nunique() >= 2:
            k = a["kh_kb_per_collapse"].unstack(0)
            ratio = (k.iloc[:, 0] / k.iloc[:, -1]).replace([np.inf, -np.inf], np.nan).dropna()
            ratio = ratio[ratio.index > 0]
            add("G2-H2 KB per collapse depends on the threshold, not the interval", m,
                "ratio per threshold (shortest / longest interval): "
                + ", ".join(f"{t}: {v:.2f}" for t, v in ratio.items()),
                None if ratio.empty else bool(((ratio > 0.8) & (ratio < 1.25)).all()))
        # H3: time to 90 % of the final cumulative collapses, high threshold
        t90 = {}
        top = d[d["max_ptes_swap"] == d["max_ptes_swap"].max()]
        for sl, g in top.groupby("scan_sleep_ms"):
            vals = []
            for _, r in g.iterrows():
                ts = run["ts"]
                x = ts[(ts["run"] == r["run"]) & (ts["t"] >= r["onset_s"]) & (ts["t"] <= r["total_s"])]
                if len(x) < 2:
                    continue
                c = x["thp_collapse_alloc"] - x["thp_collapse_alloc"].iloc[0]
                if c.iloc[-1] > 0:
                    vals.append(float(x["t"][c >= 0.9 * c.iloc[-1]].iloc[0] - r["onset_s"]))
            if vals:
                t90[sl] = np.mean(vals)
        if len(t90) >= 2:
            ks = sorted(t90)
            add("G2-H3 short interval saturates earlier", m,
                f"max_ptes_swap {top['max_ptes_swap'].iloc[0]}: time to 90% of collapses "
                + ", ".join(f"{k} ms: {t90[k]:.0f} s" for k in ks), t90[ks[0]] < t90[ks[-1]])

    # lifecycle
    for m, d in df[df["khugepaged"] == "on"].groupby("swapin"):
        spikes, both = [], []
        for _, r in d.iterrows():
            rt = rates(run, r["run"], smooth_s=1)
            if rt.empty:
                continue
            win = rt[(rt["t"] >= r["onset_s"]) & (rt["t"] <= r["onset_s"] + SPIKE_S)]["removed"]
            steady = rt[rt["t"] >= r["onset_s"] + SETTLE_S]["removed"]
            if len(win) and len(steady) and steady.median() > 0:
                spikes.append(win.max() / steady.median())
            both.append((r.get("s_collapses_per_s", 0) > 0) and (r.get("s_removed_per_s", 0) > 0))
        if spikes:
            add("G1-H1 removals spike when pressure begins", m,
                f"peak in the first {SPIKE_S} s / steady median: median {np.median(spikes):.1f}x over {len(spikes)} runs",
                np.median(spikes) > 2)
        if both:
            add("G1-H2 sustained collapse + removal (churn)", m,
                f"{sum(both)} of {len(both)} runs collapse and remove huge pages in steady state",
                sum(both) > len(both) / 2)
        if "s_removed_per_s" in d:
            rs = _spearman(scan_rate(d["scan_sleep_ms"], d["pages_to_scan"]), d["s_removed_per_s"])
            add("G1-H3 higher scan rate -> more churn", m, f"Spearman(scan rate, steady removals/s) = {rs:.2f}",
                None if np.isnan(rs) else rs > 0.3)
    return pd.DataFrame(out)
