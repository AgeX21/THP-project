"""
Analysis of run-gapbs-tlb.sh sweeps that carry RDMA bandwidth columns (harness >= 2026-12-13).

One sweep = one directory results/<bfs|pr>/<thp>_tlb_t<threads>_<timestamp>/ with
    summary.csv                    one row per memory limit (100% .. 10%)
    rdma_run_<n>_<pct>pct.csv      RoCE link counters sampled every ~0.1 s during the 16 trials
    rdma_reclaim_<n>_<pct>pct.csv  same, during the reclaim step before the run
    run_<n>_<pct>pct.log           GAPBS output + cgroup/Hermit stats
    flags.txt                      machine state (bash/print-state.sh + harness extras)

Used by analysis/bandwidth.ipynb. Bytes are link bytes (RoCE vport octets, headers
included): tx = swap-out (RDMA WRITE), rx = swap-in (RDMA READ).
"""

import io
import re
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib
import matplotlib.pyplot as plt

# lib/ -> gapbs/
GAPBS_DIR = Path(__file__).resolve().parents[1]
RESULTS_ROOT = GAPBS_DIR / "results"
FIGURES_DIR = GAPBS_DIR / "figures" / "bandwidth"
DIR_RE = re.compile(r"(?P<thp>always|never|madvise)_tlb_t(?P<threads>\d+)_(?P<ts>\d{8}_\d{6})")

PAGE = 4096
LINK_GBPS = 100.0        # nominal NIC line rate; check with `ibv_devinfo -v` / `ethtool` on the host
SAMPLE_GAP_S = 0.5       # a gap between link samples longer than this is flagged

INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
# colour = THP mode (identity), line style = thread count
THP_COLOR = {"always": "#257de0", "never": "#f47230", "madvise": "#00b894"}
THP_LABEL = {"always": "THP always", "never": "THP never (4 KB)", "madvise": "THP madvise"}
THREAD_LS = {8: "--", 16: "-"}
THREAD_MK = {8: "s", 16: "o"}
TX_COLOR, RX_COLOR = "#6a4ce2", "#00b894"   # direction, only where THP mode is fixed


def style():
    plt.rcParams.update({
        "font.family": "serif", "font.size": 10, "figure.dpi": 100, "savefig.dpi": 200,
        "savefig.bbox": "tight", "text.color": INK, "axes.labelcolor": INK, "axes.titlesize": 11,
        "axes.titlelocation": "left", "xtick.color": MUTED, "ytick.color": MUTED,
        "axes.edgecolor": "#bbbbbb", "axes.grid": True, "grid.color": GRID, "grid.linewidth": .8,
        "axes.axisbelow": True, "legend.frameon": False, "axes.spines.top": False,
        "axes.spines.right": False, "lines.linewidth": 1.8, "lines.markersize": 6})


def show(fig, save_as=None, dpi=150):
    """Save png + pdf in figures/bandwidth/ and display as a PNG (no matplotlib-inline)."""
    if save_as:
        FIGURES_DIR.mkdir(parents=True, exist_ok=True)
        for ext in ("png", "pdf"):
            fig.savefig(FIGURES_DIR / f"{save_as}.{ext}")
    try:
        from IPython.display import Image, display
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=dpi)
        display(Image(buf.getvalue(), width=int(fig.get_size_inches()[0] * 85)))
    except ImportError:
        pass
    plt.close(fig)


# --------------------------------------------------------------------------- loading

def available():
    """Every sweep directory with its status (ok / empty), oldest first."""
    rows = []
    for d in sorted(RESULTS_ROOT.glob("*/*")):
        m = DIR_RE.fullmatch(d.name)
        if not (d.is_dir() and m):
            continue
        s = d / "summary.csv"
        n = 0
        if s.exists():
            n = sum(1 for line in s.read_text().splitlines()[1:] if line.strip())
        rows.append({"dir": f"{d.parent.name}/{d.name}", "workload": d.parent.name, "thp": m["thp"],
                     "threads": int(m["threads"]), "timestamp": m["ts"],
                     "has_rdma": bool(list(d.glob("rdma_run_*.csv"))), "rows": n,
                     "status": "ok" if n and list(d.glob("rdma_run_*.csv")) else "empty / no bandwidth data"})
    return pd.DataFrame(rows).sort_values("timestamp", ignore_index=True)


def read_flags(path: Path) -> dict:
    out = {}
    f = path / "flags.txt"
    if f.exists():
        for line in f.read_text().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                out[k.strip()] = v.strip()
    return out


def _log_stats(log: Path) -> dict:
    """oom_kill, memory.max events and Hermit swap-in counters from a run log."""
    out = {"oom_kill": np.nan, "memcg_max_events": np.nan, "ondemand_swapin": np.nan, "prefetch_swapin": np.nan}
    if not log.exists():
        return out
    text = log.read_text(errors="replace")
    after = text.split("Cgroup memory.events AFTER run:")[-1]
    for key, pat in (("oom_kill", r"^oom_kill (\d+)"), ("memcg_max_events", r"^max (\d+)"),
                     ("ondemand_swapin", r"#\(On-demand Swapin\):\s*(\d+)"),
                     ("prefetch_swapin", r"#\(Prefetch Swapin\)\s*:\s*(\d+)")):
        m = re.findall(pat, after, re.M)
        if m:
            out[key] = int(m[-1])
    return out


def load(pick=None):
    """
    pick: None = every sweep with bandwidth data; else a list of names from available()["dir"].
    Returns {"runs": one row per (sweep, memory limit), "flags": {dir: dict}, "skipped": [...]}.
    """
    av = available()
    ok = av[av["status"] == "ok"]
    if pick is not None:
        ok = ok[ok["dir"].isin(pick)]
    frames, flags = [], {}
    for _, s in ok.iterrows():
        path = RESULTS_ROOT / s["dir"]
        df = pd.read_csv(path / "summary.csv")
        df.insert(0, "dir", s["dir"])
        df.insert(1, "workload", s["workload"])
        df["thp"] = s["thp"]
        df.insert(3, "threads", s["threads"])
        df["pct"] = df["percent"].str.rstrip("%").astype(int)
        trials = df[[c for c in df.columns if re.fullmatch(r"trial_\d+", c)]]
        df["n_trials"] = trials.notna().sum(axis=1)
        df["cold_s"] = trials["trial_1"]
        df["steady_s"] = trials.iloc[:, 1:].mean(axis=1)          # mean of trials 2..16
        df["steady_std"] = trials.iloc[:, 1:].std(axis=1)
        df["trial_sum_s"] = trials.sum(axis=1)
        for k in ("tx", "rx"):
            df[f"{k}_gb"] = df[f"rdma_{k}_bytes"] / 1e9
        df["link_gb"] = df["tx_gb"] + df["rx_gb"]
        df["est_gb"] = df["est_swap_bytes"] / 1e9
        df["swpin_gb"] = df["pswpin"] * PAGE / 1e9
        df["swpout_gb"] = df["pswpout"] * PAGE / 1e9
        df["link_over_est"] = df["link_gb"] / df["est_gb"].replace(0, np.nan)
        df["avg_total_gbps"] = df["rdma_avg_tx_gbps"] + df["rdma_avg_rx_gbps"]
        df["writeback_ratio"] = df["tx_gb"] / df["rx_gb"].replace(0, np.nan)
        df["gb_per_trial"] = df["link_gb"] / df["n_trials"]
        att = df["thp_swpin"] + df["thp_swpin_fallback"]
        df["thp_swpin_fallback_pct"] = 100 * df["thp_swpin_fallback"] / att.replace(0, np.nan)
        # Every THP swap-in attempt reads 2 MB (swap_readpage counts 512 in pswpin) before it can
        # fail the "PTEs still intact" recheck, so a fallback = 2 MB read and thrown away.
        df["fallback_read_gb"] = df["thp_swpin_fallback"] * 512 * PAGE / 1e9
        df["wasted_rx_pct"] = 100 * df["fallback_read_gb"] / df["swpin_gb"].replace(0, np.nan)
        df["useful_swpin_gb"] = df["swpin_gb"] - df["fallback_read_gb"]
        # share of the *useful* swapped-in bytes that arrived as whole 2 MB THPs
        df["thp_swpin_share_pct"] = 100 * df["thp_swpin"] * 512 / (df["pswpin"] - df["thp_swpin_fallback"] * 512).replace(0, np.nan)
        logs = [_log_stats(path / f"run_{r.run_number}_{r.pct}pct.log") for r in df.itertuples()]
        df = pd.concat([df, pd.DataFrame(logs, index=df.index)], axis=1)
        # pswpin should be exactly: 4 KB faults (Hermit on-demand) + 512 x (THP swap-ins + fallbacks)
        df["pswpin_unexplained"] = df["pswpin"] - df["ondemand_swapin"] - 512 * (df["thp_swpin"] + df["thp_swpin_fallback"])
        # memory.events "max" is cumulative for the cgroup: per-run delta (first run unknown)
        df["memcg_max_delta"] = df["memcg_max_events"].diff()
        df["reclaim"] = "on" if (df["reclaim_rdma_tx_bytes"].fillna(0) > 1e9).any() else "off"
        frames.append(df.copy())
        flags[s["dir"]] = read_flags(path)
    runs = pd.concat(frames, ignore_index=True).copy() if frames else pd.DataFrame()
    skipped = av.loc[av["status"] != "ok", "dir"].tolist()
    return {"runs": runs, "flags": flags, "skipped": skipped}


def read_samples(run_dir, run_number, pct, phase="run") -> pd.DataFrame:
    """
    100 ms link samples -> t (s from first sample), tx/rx Gb/s over each interval,
    cumulative GB. Handles both sampler formats (t_s, or t_start_s/t_end_s).
    """
    f = RESULTS_ROOT / run_dir / f"rdma_{phase}_{run_number}_{pct}pct.csv"
    if not f.exists() or f.stat().st_size == 0:
        return pd.DataFrame(columns=["t", "dt", "tx_gbps", "rx_gbps", "tx_gb", "rx_gb"])
    s = pd.read_csv(f)
    ts = s["t_end_s"] if "t_end_s" in s else s["t_s"]
    t = ts - ts.iloc[0]
    dt = t.diff()
    out = pd.DataFrame({"t": t, "dt": dt,
                        "tx_gbps": s["tx_bytes"].diff() * 8 / dt / 1e9,
                        "rx_gbps": s["rx_bytes"].diff() * 8 / dt / 1e9,
                        "tx_gb": (s["tx_bytes"] - s["tx_bytes"].iloc[0]) / 1e9,
                        "rx_gb": (s["rx_bytes"] - s["rx_bytes"].iloc[0]) / 1e9})
    return out.iloc[1:].reset_index(drop=True)


def all_samples(runs, phase="run") -> pd.DataFrame:
    parts = []
    for r in runs.itertuples():
        s = read_samples(r.dir, r.run_number, r.pct, phase)
        if len(s):
            s = s.assign(dir=r.dir, workload=r.workload, thp=r.thp, threads=r.threads, pct=r.pct)
            parts.append(s)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


# --------------------------------------------------------------------------- verification

STATE_KEYS = ["kernel", "backend", "rswap_client", "thp_swapin", "speculative_lock", "thp_defrag",
              "khugepaged_defrag", "smt", "cpu_vendor", "rdma_counters"]


def machine_state(run) -> pd.DataFrame:
    rows = {d: {k: f.get(k, "") for k in ["date", "thp_enabled", "threads", *STATE_KEYS]}
            for d, f in run["flags"].items()}
    return pd.DataFrame(rows).T


def verify(run) -> pd.DataFrame:
    """FAIL = do not trust the row; WARN = kept, read before interpreting."""
    df, out = run["runs"], []

    def add(level, check, r, detail):
        out.append({"level": level, "check": check, "dir": r.dir if r is not None else "-",
                    "pct": r.pct if r is not None else np.nan, "detail": detail})

    for d in run["skipped"]:
        out.append({"level": "FAIL", "check": "empty sweep directory", "dir": d, "pct": np.nan,
                    "detail": "no summary.csv / rdma samples (aborted run?) - not loaded"})
    st = machine_state(run)
    for k in STATE_KEYS:
        if k in st and st[k].nunique() > 1:
            out.append({"level": "WARN", "check": f"machine state differs: {k}", "dir": "-", "pct": np.nan,
                        "detail": "; ".join(f"{d}={v}" for d, v in st[k].items())})
    for d, f in run["flags"].items():
        if f.get("speculative_lock", "N") != "N":
            out.append({"level": "WARN", "check": "speculative_lock on", "dir": d, "pct": np.nan, "detail": f["speculative_lock"]})
        if not f.get("backend", "").endswith("_BLK"):
            out.append({"level": "WARN", "check": "backend not *_BLK", "dir": d, "pct": np.nan, "detail": f.get("backend")})

    for r in df.itertuples():
        if r.exit_code != 0:
            add("FAIL", "GAPBS exit code", r, f"exit_code={r.exit_code}")
        if r.n_trials < 16:
            add("FAIL", "missing trials", r, f"{r.n_trials}/16")
        if r.rdma_source != "link":
            add("FAIL", "no link counters", r, f"rdma_source={r.rdma_source} (bytes are an estimate)")
        if r.oom_kill and r.oom_kill > 0:
            add("FAIL", "OOM kill", r, f"oom_kill={r.oom_kill}")
        if r.pct < 100 and r.pswpin == 0:
            add("WARN", "no swap-in under a limit", r, "")
        if r.thp == "always" and r.pct < 100 and r.thp_swpin == 0 and r.pswpin > 0:
            add("FAIL", "THP swap-in never ran", r, "thp_swpin=0 (silent 4 KB fallback)")
        if r.thp == "never" and (r.thp_swpin > 0 or r.thp_swpout > 0):
            add("WARN", "THP activity with THP=never", r, f"thp_swpin={r.thp_swpin} thp_swpout={r.thp_swpout}")
        if r.thp_swpout_fallback > 0:
            add("WARN", "THP swap-out fallback", r, f"{r.thp_swpout_fallback}")
        if r.thp == "always" and r.thp_swpin_fallback_pct > 10:
            add("WARN", "THP swap-in fallback > 10%", r,
                f"{r.thp_swpin_fallback_pct:.0f}% of attempts ({r.thp_swpin_fallback} of {r.thp_swpin + r.thp_swpin_fallback})")
        if r.pswpin > 0 and abs(r.pswpin_unexplained) > 0.01 * r.pswpin:
            add("WARN", "pswpin accounting", r, f"pswpin - ondemand - 512 x (thp_swpin + fallback) = {r.pswpin_unexplained:.0f} pages")
        if r.est_gb > 1 and not (0.8 < r.link_over_est < 1.25):
            add("WARN", "link bytes vs vmstat estimate", r, f"link/est = {r.link_over_est:.2f}")
        trial_gap = r.elapsed_sec - r.trial_sum_s
        if trial_gap > 0.05 * r.elapsed_sec + 1:
            add("WARN", "elapsed >> sum of trials", r, f"elapsed {r.elapsed_sec:.1f} s vs trials {r.trial_sum_s:.1f} s")
        s = read_samples(r.dir, r.run_number, r.pct)
        if len(s) == 0:
            add("WARN", "no link samples", r, "peak bandwidth unknown")
        elif s["dt"].max() > SAMPLE_GAP_S:
            add("WARN", "sampler gap", r, f"max interval {s['dt'].max():.2f} s ({(s['dt'] > SAMPLE_GAP_S).sum()} gaps)")
        if r.rdma_peak_rx_gbps > LINK_GBPS or r.rdma_peak_tx_gbps > LINK_GBPS:
            add("WARN", "peak above line rate", r, f"peak rx {r.rdma_peak_rx_gbps} tx {r.rdma_peak_tx_gbps} Gb/s (sampling jitter?)")
    cols = ["level", "check", "dir", "pct", "detail"]
    return pd.DataFrame(out, columns=cols).sort_values(["level", "check", "dir", "pct"], ignore_index=True)


# --------------------------------------------------------------------------- plotting helpers

def _configs(df):
    return df[["thp", "threads"]].drop_duplicates().sort_values(["thp", "threads"]).itertuples(index=False)


def _line(ax, d, y, thp, threads, err=None, **kw):
    d = d.sort_values("pct", ascending=False)
    kw = {"color": THP_COLOR[thp], "ls": THREAD_LS.get(threads, ":"), "marker": THREAD_MK.get(threads, "^"),
          "label": f"{THP_LABEL[thp]}, {threads} thr", **kw}
    if err is not None:
        ax.errorbar(d["pct"], d[y], d[err], capsize=2.5, **kw)
    else:
        ax.plot(d["pct"], d[y], **kw)


def _pct_axis(ax):
    ax.set_xlim(104, 6)              # pressure grows to the right
    ax.set_xticks(range(100, 0, -10))
    ax.set_xlabel("memory limit (% of footprint)")


def per_workload(df, metrics, titles, ylabels, err=None, sharey="row", logy=False, hlines=None):
    """Grid: rows = metrics, columns = workloads; one line per (THP, threads)."""
    wls = sorted(df["workload"].unique())
    fig, axes = plt.subplots(len(metrics), len(wls), figsize=(5.2 * len(wls), 3.4 * len(metrics)),
                             squeeze=False, sharey=sharey)
    for i, m in enumerate(metrics):
        for j, wl in enumerate(wls):
            ax, d = axes[i][j], df[df["workload"] == wl]
            for thp, thr in _configs(d):
                _line(ax, d[(d["thp"] == thp) & (d["threads"] == thr)], m, thp, thr,
                      err=(err[i] if isinstance(err, list) else err))
            ax.set_title(f"{wl.upper()}: {titles[i]}")
            ax.set_ylabel(ylabels[i])
            if logy:
                ax.set_yscale("log")
            if hlines and hlines.get(m):
                for yv, lab in hlines[m]:
                    ax.axhline(yv, color=MUTED, lw=1, ls=":")
                    ax.annotate(lab, (0.01, yv), xycoords=("axes fraction", "data"), xytext=(0, 3),
                                textcoords="offset points", fontsize=8, color=MUTED)
            _pct_axis(ax)
    _fig_legend(fig, axes[0][0])
    return fig


def _fig_legend(fig, ax, ncol=4):
    """One legend under the grid, so it never covers data or reference lines."""
    h, lab = ax.get_legend_handles_labels()
    fig.tight_layout(rect=(0, 0.06 if len(fig.axes) <= 2 else 0.035, 1, 1))
    fig.legend(h, lab, loc="lower center", ncol=ncol, fontsize=8.5, frameon=False)


def _ratio_axis(ax):
    from matplotlib.ticker import FixedLocator, NullLocator, FuncFormatter
    ax.yaxis.set_major_locator(FixedLocator([0.5, 0.75, 1, 1.5, 2, 3, 5, 10, 20, 30]))
    ax.yaxis.set_minor_locator(NullLocator())
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))


# --------------------------------------------------------------------------- figures

def fig_time(df):
    return per_workload(df, ["steady_s", "elapsed_sec"],
                        ["trial time (mean of trials 2-16, ±1 sd)", "whole run (16 trials, cold one included)"],
                        ["seconds per trial", "seconds"], err=["steady_std", None], sharey=False)


def fig_throughput(df):
    """fig_time as a rate: trials per hour (higher is better)."""
    d = df.assign(steady_tput=3600 / df["steady_s"],
                  steady_tput_std=3600 * df["steady_std"] / df["steady_s"] ** 2,    # first-order 1/t propagation
                  run_tput=3600 * df["n_trials"] / df["elapsed_sec"])
    fig = per_workload(d, ["steady_tput", "run_tput"],
                       ["throughput (trials 2-16, ±1 sd)", "whole-run throughput (16 trials, cold one included)"],
                       ["trials per hour", "trials per hour"], err=["steady_tput_std", None], sharey=False)
    from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter
    for ax in fig.axes:
        if ax.get_title(loc="left").startswith("BFS"):    # 100 % is ~20x the tightest limit
            ax.set_yscale("log")
            ax.yaxis.set_major_locator(LogLocator(subs=(1, 2, 5)))
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
            ax.yaxis.set_minor_formatter(NullFormatter())
            ax.set_ylabel("trials per hour (log)")
        else:
            ax.set_ylim(bottom=0)
    return fig


def fig_traffic(df):
    return per_workload(df, ["rx_gb", "tx_gb"],
                        ["swap-in traffic (RDMA READ, rx)", "swap-out traffic (RDMA WRITE, tx)"],
                        ["GB over the run", "GB over the run"], sharey=False)


def fig_thp_counts(df):
    """THP swap-in attempts per run (THP always): succeeded and fell back."""
    d = df[df["thp"] == "always"]
    wls = sorted(d["workload"].unique())
    fig, axes = plt.subplots(1, len(wls), figsize=(5.2 * len(wls), 3.6), squeeze=False)
    for ax, wl in zip(axes[0], wls):
        w = d[d["workload"] == wl]
        for thr in sorted(w["threads"].unique()):
            dd = w[w["threads"] == thr].sort_values("pct", ascending=False)
            for col, lab, c in (("thp_swpin", "swap-in (succeeded)", INK), ("thp_swpin_fallback", "fallback", "#d62728")):
                ax.plot(dd["pct"], dd[col] / 1e3, color=c, ls=THREAD_LS.get(thr, ":"), marker=THREAD_MK.get(thr, "^"),
                        label=f"{lab}, {thr} thr")
        ax.set_title(f"{wl.upper()}: THP swap-in attempts, THP always")
        ax.set_ylabel("thousands over the run")
        ax.set_ylim(bottom=0)
        _pct_axis(ax)
    _fig_legend(fig, axes[0][0])
    return fig


def fig_bandwidth(df):
    hl = {"rdma_peak_rx_gbps": [(LINK_GBPS, f"line rate {LINK_GBPS:.0f} Gb/s")],
          "avg_total_gbps": [(LINK_GBPS, f"line rate {LINK_GBPS:.0f} Gb/s")]}
    fig = per_workload(df, ["avg_total_gbps", "rdma_peak_rx_gbps", "rdma_peak_tx_gbps"],
                       ["average link bandwidth (rx + tx) over the run", "peak swap-in bandwidth (100 ms window)",
                        "peak swap-out bandwidth (100 ms window)"],
                       ["Gb/s", "Gb/s", "Gb/s"], sharey=True, hlines=hl)
    for ax in fig.axes:
        ax.set_ylim(0, LINK_GBPS * 1.08)
    return fig


def fig_ratios(df):
    """THP always / never at the same thread count: time and bytes."""
    key = ["workload", "threads", "pct"]
    a = df[df["thp"] == "always"].set_index(key)
    n = df[df["thp"] == "never"].set_index(key)
    j = a.join(n, lsuffix="_a", rsuffix="_n", how="inner").reset_index().copy()
    j["time_ratio"] = j["steady_s_a"] / j["steady_s_n"]
    j["bytes_ratio"] = j["link_gb_a"] / j["link_gb_n"]
    j["rx_ratio"] = j["rx_gb_a"] / j["rx_gb_n"]
    j["tx_ratio"] = j["tx_gb_a"] / j["tx_gb_n"]
    j = j[j["pct"] < 100]
    wls = sorted(j["workload"].unique())
    fig, axes = plt.subplots(1, len(wls), figsize=(5.2 * len(wls), 3.6), squeeze=False, sharey=True)
    series = [("time_ratio", "trial time", INK), ("rx_ratio", "swap-in bytes", RX_COLOR), ("tx_ratio", "swap-out bytes", TX_COLOR)]
    for ax, wl in zip(axes[0], wls):
        d = j[j["workload"] == wl]
        for thr in sorted(d["threads"].unique()):
            dd = d[d["threads"] == thr].sort_values("pct", ascending=False)
            for col, lab, c in series:
                ax.plot(dd["pct"], dd[col], color=c, ls=THREAD_LS.get(thr, ":"), marker=THREAD_MK.get(thr, "^"),
                        label=f"{lab}, {thr} thr")
        ax.axhline(1, color=MUTED, lw=1)
        ax.set_yscale("log")
        _ratio_axis(ax)
        ax.set_title(f"{wl.upper()}: THP always / THP never")
        ax.set_ylabel("ratio (log; > 1 = THP costs more)")
        _pct_axis(ax)
    _fig_legend(fig, axes[0][0], ncol=3)
    return fig, j


def fig_cost(df):
    """Run time against link bytes moved: the slope is the effective (latency-bound) bandwidth."""
    wls = sorted(df["workload"].unique())
    fig, axes = plt.subplots(1, len(wls), figsize=(5.2 * len(wls), 3.8), squeeze=False)
    fits = []
    for ax, wl in zip(axes[0], wls):
        d = df[df["workload"] == wl]
        for thp, thr in _configs(d):
            dd = d[(d["thp"] == thp) & (d["threads"] == thr)]
            ax.scatter(dd["link_gb"], dd["elapsed_sec"], color=THP_COLOR[thp], marker=THREAD_MK.get(thr, "^"),
                       s=36, edgecolor="white", linewidth=1, label=f"{THP_LABEL[thp]}, {thr} thr", zorder=3)
            p = dd[dd["pct"] < 100]
            if len(p) >= 3:
                slope, icpt = np.polyfit(p["link_gb"], p["elapsed_sec"], 1)
                r = np.corrcoef(p["link_gb"], p["elapsed_sec"])[0, 1]
                xs = np.linspace(0, p["link_gb"].max(), 20)
                ax.plot(xs, icpt + slope * xs, color=THP_COLOR[thp], ls=THREAD_LS.get(thr, ":"), lw=1, alpha=.7)
                fits.append({"workload": wl, "thp": thp, "threads": thr, "s_per_GB": slope, "intercept_s": icpt,
                             "eff_gbps": 8 / slope if slope > 0 else np.nan, "r": r})
        ax.set_xlim(left=0)
        ax.set_ylim(bottom=0)
        ax.set_title(f"{wl.upper()}: run time vs bytes on the link")
        ax.set_xlabel("link GB (rx + tx) over the run")
        ax.set_ylabel("run time (s)")
    _fig_legend(fig, axes[0][0])
    return fig, pd.DataFrame(fits)


def fig_thp_swapin(df):
    d = df[(df["thp"] == "always") & (df["pct"] < 100)]
    return per_workload(d, ["thp_swpin_fallback_pct", "wasted_rx_pct", "thp_swpin_share_pct"],
                        ["THP swap-in attempts that fell back (2 MB read, then PTEs no longer intact)",
                         "swap-in bytes read and thrown away by fallbacks",
                         "useful swap-in bytes that came back as whole THPs"],
                        ["% of attempts", "% of pswpin bytes", "% of useful bytes"], sharey=False)


def fig_tlb(df):
    return per_workload(df, ["tlb_ipis", "dtlb_walks"],
                        ["TLB shootdown IPIs received (all CPUs)", "L2 DTLB misses = page walks requested (AMD 0x45)"],
                        ["count (log)", "count (log)"], sharey=False, logy=True)


def fig_writeback(df):
    return per_workload(df[df["pct"] < 100], ["writeback_ratio"], ["bytes written back per byte read (tx / rx)"],
                        ["tx / rx"], sharey=True)


def fig_timeseries(runs, workload, pct, smooth=5, max_t=None):
    """Link bandwidth over time for every config of one workload at one limit, trial starts marked."""
    d = runs[(runs["workload"] == workload) & (runs["pct"] == pct)]
    cfgs = list(_configs(d))
    fig, axes = plt.subplots(len(cfgs), 1, figsize=(10, 2.3 * len(cfgs)), sharex=True, sharey=True, squeeze=False)
    for ax, (thp, thr) in zip(axes[:, 0], cfgs):
        r = d[(d["thp"] == thp) & (d["threads"] == thr)].iloc[0]
        s = read_samples(r["dir"], r["run_number"], pct)
        for col, lab, c in (("rx_gbps", "rx (swap-in)", RX_COLOR), ("tx_gbps", "tx (swap-out)", TX_COLOR)):
            ax.plot(s["t"], s[col], color=c, lw=.5, alpha=.35)
            ax.plot(s["t"], s[col].rolling(smooth, center=True, min_periods=1).mean(), color=c, lw=1.4,
                    label=f"{lab}, {smooth * 0.1:.1f} s mean")
        starts = np.concatenate([[0], np.cumsum([r[f"trial_{i}"] for i in range(1, 16)])])
        for t0 in starts:
            ax.axvline(t0, color=MUTED, lw=.6, ls=":")
        ax.axhline(LINK_GBPS, color=MUTED, lw=1, ls="--")
        ax.set_title(f"{workload.upper()} {pct}%: {THP_LABEL[thp]}, {thr} threads   "
                     f"(run {r['elapsed_sec']:.0f} s, {r['link_gb']:.0f} GB on the link)", fontsize=10)
        ax.set_ylabel("Gb/s")
    axes[0, 0].legend(fontsize=8, loc="upper right", ncol=2)
    axes[-1, 0].set_xlabel("time since the run started (s); dotted = trial starts (from trial times)")
    axes[0, 0].set_ylim(0, LINK_GBPS * 1.05)
    if max_t:
        axes[0, 0].set_xlim(0, max_t)
    fig.tight_layout()
    return fig


def fig_sample_cdf(samples, workload, pcts=(50, 10)):
    """How much of the run the link spends at each bandwidth (100 ms samples, rx + tx)."""
    fig, axes = plt.subplots(1, len(pcts), figsize=(5.2 * len(pcts), 3.5), squeeze=False, sharey=True)
    s = samples[samples["workload"] == workload].assign(total=lambda x: x["rx_gbps"] + x["tx_gbps"])
    for ax, pct in zip(axes[0], pcts):
        d = s[s["pct"] == pct]
        for thp, thr in _configs(d):
            v = np.sort(d[(d["thp"] == thp) & (d["threads"] == thr)]["total"].dropna().values)
            if len(v):
                ax.plot(v, np.arange(1, len(v) + 1) / len(v), color=THP_COLOR[thp], ls=THREAD_LS.get(thr, ":"),
                        label=f"{THP_LABEL[thp]}, {thr} thr")
        ax.axvline(LINK_GBPS, color=MUTED, lw=1, ls="--")
        ax.set_xlim(0, LINK_GBPS * 1.05)
        ax.set_title(f"{workload.upper()} {pct}%: link bandwidth distribution")
        ax.set_xlabel("rx + tx Gb/s in a 100 ms sample")
        ax.set_ylabel("fraction of samples ≤ x")
    _fig_legend(fig, axes[0][0])
    return fig


def sample_quantiles(samples):
    s = samples.assign(total=samples["rx_gbps"] + samples["tx_gbps"])
    g = s.groupby(["workload", "thp", "threads", "pct"])["total"]
    q = g.quantile([.5, .9, .99]).unstack()
    q.columns = ["p50_gbps", "p90_gbps", "p99_gbps"]
    q["frac_above_50pct_line"] = g.apply(lambda v: (v > LINK_GBPS / 2).mean())
    return q.reset_index()


def fig_threads(df):
    """16 / 8 threads at the same THP mode: does more concurrency buy bandwidth (latency-bound) or not."""
    key = ["workload", "thp", "pct"]
    a = df[df["threads"] == 16].set_index(key)
    b = df[df["threads"] == 8].set_index(key)
    j = a.join(b, lsuffix="_16", rsuffix="_8", how="inner").reset_index().copy()
    j["speedup"] = j["elapsed_sec_8"] / j["elapsed_sec_16"]
    j["bw_gain"] = j["avg_total_gbps_16"] / j["avg_total_gbps_8"]
    j["bytes_ratio"] = j["link_gb_16"] / j["link_gb_8"]
    j = j[j["pct"] < 100]
    wls = sorted(j["workload"].unique())
    fig, axes = plt.subplots(1, len(wls), figsize=(5.2 * len(wls), 3.5), squeeze=False, sharey=True)
    for ax, wl in zip(axes[0], wls):
        d = j[j["workload"] == wl]
        for thp in sorted(d["thp"].unique()):
            dd = d[d["thp"] == thp].sort_values("pct", ascending=False)
            ax.plot(dd["pct"], dd["speedup"], color=THP_COLOR[thp], marker="o", label=f"{THP_LABEL[thp]}: run speed-up")
            ax.plot(dd["pct"], dd["bw_gain"], color=THP_COLOR[thp], marker="s", ls="--", label=f"{THP_LABEL[thp]}: avg bandwidth gain")
        ax.axhline(1, color=MUTED, lw=1)
        ax.axhline(2, color=MUTED, lw=1, ls=":")
        ax.set_title(f"{wl.upper()}: 16 threads / 8 threads")
        ax.set_ylabel("ratio (2 = perfect scaling)")
        _pct_axis(ax)
    _fig_legend(fig, axes[0][0], ncol=2)
    return fig, j


def fig_reclaim(df):
    d = df[df["reclaim"] == "on"]
    if d.empty:
        return None
    return per_workload(d, ["reclaim_sec", "reclaim_peak_tx_gbps"],
                        ["forced reclaim duration", "peak write bandwidth during reclaim"],
                        ["seconds", "Gb/s"], sharey=False)


def summary_table(df, pcts=(90, 50, 10)):
    cols = ["workload", "thp", "threads", "pct", "steady_s", "elapsed_sec", "rx_gb", "tx_gb", "writeback_ratio",
            "rdma_avg_rx_gbps", "rdma_peak_rx_gbps", "rdma_peak_tx_gbps", "tlb_ipis", "thp_swpin_fallback_pct"]
    t = df[df["pct"].isin(pcts)][cols].sort_values(["workload", "pct", "thp", "threads"], ascending=[True, False, True, True])
    return t.round({"steady_s": 2, "elapsed_sec": 1, "rx_gb": 1, "tx_gb": 1, "writeback_ratio": 2,
                    "rdma_avg_rx_gbps": 1, "rdma_peak_rx_gbps": 1, "rdma_peak_tx_gbps": 1, "thp_swpin_fallback_pct": 0})


def cold_vs_warm(df, workload="bfs"):
    """Link traffic in trial 1 (cold, right after reclaim) vs trials 2-16, from the 100 ms samples."""
    rows = []
    for r in df[(df["workload"] == workload) & (df["pct"] < 100)].itertuples():
        s = read_samples(r.dir, r.run_number, r.pct)
        if s.empty:
            continue
        c, w = s[s["t"] <= r.cold_s], s[s["t"] > r.cold_s]
        rows.append({"thp": r.thp, "threads": r.threads, "pct": r.pct, "cold_s": r.cold_s, "steady_s": r.steady_s,
                     "cold_over_steady": r.cold_s / r.steady_s,
                     "cold_tx_gb": c["tx_gb"].max(), "cold_tx_gbps": c["tx_gbps"].mean(),
                     "cold_rx_gbps": c["rx_gbps"].mean(), "warm_tx_gbps": w["tx_gbps"].mean(),
                     "warm_rx_gbps": w["rx_gbps"].mean()})
    return pd.DataFrame(rows)
