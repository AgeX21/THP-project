"""
Analysis of a run.sh campaign (benchmark/gapbs/run.sh): 5 configs x {pr, bfs} x threads.

Layout: results/<campaign>/<config>/<workload>/<thp>_tlb_t<threads>_<ts>/ with the files of
run-gapbs-tlb.sh (summary.csv, rdma_run_*, rdma_reclaim_*, thp_run_*, run_*.log, flags.txt),
plus results/<campaign>/index.csv (one row per sweep, with status).

Used by analysis/campaign.ipynb. Reuses the loaders/helpers of lib/bandwidth.py.
Bytes: rx/tx = RoCE link octets (headers + request packets included);
swpin_gb/swpout_gb = vmstat pages x 4 KiB (use these for data volume).
"""

import re
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

import bandwidth as bw

import warnings
warnings.simplefilter("ignore", pd.errors.PerformanceWarning)   # many derived columns per sweep

PAGE = 4096
THP_BYTES = 512 * PAGE
LINK_GBPS = 200.0          # mlx5_1 port 1 on rs3labsrv10: "200 Gb/sec (4X HDR)"
CAMPAIGN = "campaign_dec24"
FIGURES_DIR = bw.GAPBS_DIR / "figures" / CAMPAIGN

# Rows that are loaded but kept out of figures and fits by default. Reason is shown in verify().
EXCLUDE = {
    ("bfs", "never", 32): "93 soft lockups (swap-in readahead spinning on the swap lock) during this sweep, "
                          "dmesg 23:01-23:05; 100/90/20/10 % rows abnormal",
}

CONFIGS = ["never", "4k-swapin-khuge", "thp-swapin-khuge", "thp-swapin", "thp-swapin-keep"]
LABEL = {"never": "4 KB pages (THP never)",
         "4k-swapin-khuge": "THP, 4 KB swap-in, khugepaged",
         "thp-swapin-khuge": "THP swap-in, khugepaged",
         "thp-swapin": "THP swap-in",
         "thp-swapin-keep": "THP swap-in, keep swap copy"}
SHORT = {"never": "4 KB", "4k-swapin-khuge": "4K-in+khuge", "thp-swapin-khuge": "THP-in+khuge",
         "thp-swapin": "THP-in", "thp-swapin-keep": "THP-in keep"}
# categorical slots 1-5 of the validated default palette, fixed order; marker = second encoding
COLOR = {"thp-swapin": "#257de0", "never": "#f47230", "4k-swapin-khuge": "#00b894",
         "thp-swapin-khuge": "#f2a600", "thp-swapin-keep": "#ee7fac"}
MARK = {"never": "s", "4k-swapin-khuge": "D", "thp-swapin-khuge": "^", "thp-swapin": "o", "thp-swapin-keep": "v"}
LS = {"never": "-", "4k-swapin-khuge": "--", "thp-swapin-khuge": "--", "thp-swapin": "-", "thp-swapin-keep": "-"}
INK, MUTED = bw.INK, bw.MUTED
RX_COLOR, TX_COLOR = bw.RX_COLOR, bw.TX_COLOR


def root(campaign=None):
    return bw.RESULTS_ROOT / (campaign or CAMPAIGN)


def index(campaign=None):
    # status can hold a comma ("failed(rows=6/10,bad=0)"): first 7 and last 5 fields are fixed
    lines = (root(campaign) / "index.csv").read_text().splitlines()
    cols = lines[0].split(",")
    rows = []
    for line in lines[1:]:
        if line.strip():
            f = line.split(",")
            rows.append(f[:7] + [",".join(f[7:-5])] + f[-5:])
    return pd.DataFrame(rows, columns=cols).astype({"threads": int})


def read_thp_samples(rel_dir, run_number, pct):
    """0.5 s samples of the cgroup's anon / anon_thp bytes and THP counters during the run."""
    f = bw.RESULTS_ROOT / rel_dir / f"thp_run_{run_number}_{pct}pct.csv"
    if not f.exists() or f.stat().st_size == 0:
        return pd.DataFrame()
    s = pd.read_csv(f)
    s["t"] = s["t_s"] - s["t_s"].iloc[0]
    return s


def load(campaign=None):
    """One row per (sweep, memory limit). `excluded` marks EXCLUDE rows (kept, not plotted)."""
    campaign = campaign or CAMPAIGN
    idx = index(campaign)
    frames, flags = [], {}
    for s in idx.itertuples():
        rel = Path(s.dir).relative_to("results").as_posix()          # campaign/config/wl/dir
        path = bw.RESULTS_ROOT / rel
        if not (path / "summary.csv").exists():
            continue
        df = pd.read_csv(path / "summary.csv")
        df.insert(0, "dir", rel)
        df.insert(1, "workload", s.workload)
        df["config"] = s.config
        df.insert(3, "threads", int(s.threads))
        df["sweep_status"] = s.status
        df["pct"] = df["percent"].str.rstrip("%").astype(int)
        tr = df[[c for c in df.columns if re.fullmatch(r"trial_\d+", c)]]
        df["n_trials"] = tr.notna().sum(axis=1)
        df["cold_s"] = tr["trial_1"]
        df["steady_s"] = tr.iloc[:, 1:].mean(axis=1)
        df["steady_med_s"] = tr.iloc[:, 1:].median(axis=1)
        df["steady_std"] = tr.iloc[:, 1:].std(axis=1)
        df["trial_sum_s"] = tr.sum(axis=1)
        df["max_warm_s"] = tr.iloc[:, 1:].max(axis=1)
        df["tput"] = 3600 / df["steady_s"]
        df["dnf"] = df["n_trials"] == 0
        for k in ("tx", "rx"):
            df[f"{k}_gb"] = df[f"rdma_{k}_bytes"] / 1e9
        df["link_gb"] = df["tx_gb"] + df["rx_gb"]
        df["swpin_gb"] = df["pswpin"] * PAGE / 1e9
        df["swpout_gb"] = df["pswpout"] * PAGE / 1e9
        df["swap_gb"] = df["swpin_gb"] + df["swpout_gb"]
        df["avg_total_gbps"] = df["rdma_avg_tx_gbps"] + df["rdma_avg_rx_gbps"]
        df["writeback_ratio"] = df["swpout_gb"] / df["swpin_gb"].replace(0, np.nan)
        df["tx_over_out"] = df["tx_gb"] / df["swpout_gb"].replace(0, np.nan)
        df["rx_over_in"] = df["rx_gb"] / df["swpin_gb"].replace(0, np.nan)
        att = df["thp_swpin"] + df["thp_swpin_fallback"]
        df["thp_attempts"] = att
        df["thp_swpin_fallback_pct"] = 100 * df["thp_swpin_fallback"] / att.replace(0, np.nan)
        df["fallback_read_gb"] = df["thp_swpin_fallback"] * THP_BYTES / 1e9
        df["wasted_rx_pct"] = 100 * df["fallback_read_gb"] / df["swpin_gb"].replace(0, np.nan)
        df["thp_in_gb"] = df["thp_swpin"] * THP_BYTES / 1e9
        df["thp_swpin_share_pct"] = 100 * df["thp_swpin"] * 512 / (df["pswpin"] - df["thp_swpin_fallback"] * 512).replace(0, np.nan)
        # keep-swap: a kept THP is written back only if it was dirtied -> share of swapped-in THP bytes dirtied
        df["dirtied_pct_of_thp_in"] = 100 * df["swpout_gb"] / df["thp_in_gb"].replace(0, np.nan)
        df["walk_2m_share"] = df["dtlb_walks_2m"] / (df["dtlb_walks_2m"] + df["dtlb_walks_4k"]).replace(0, np.nan)
        df["walks_per_s"] = df["dtlb_walks"] / df["elapsed_sec"]
        logs = [bw._log_stats(path / f"run_{r.run_number}_{r.pct}pct.log") for r in df.itertuples()]
        df = pd.concat([df, pd.DataFrame(logs, index=df.index)], axis=1)
        df["pswpin_unexplained"] = df["pswpin"] - df["ondemand_swapin"] - 512 * att
        # hugeness during the run, from the 0.5 s cgroup samples (trial time only)
        hs = []
        for r in df.itertuples():
            t = read_thp_samples(rel, r.run_number, r.pct)
            if t.empty:
                hs.append({"anon_mean_gb": np.nan, "thp_mean_gb": np.nan, "huge_frac": np.nan})
                continue
            t = t[t["anon_bytes"] > 0.5 * t["anon_bytes"].max()]          # skip the load ramp
            hs.append({"anon_mean_gb": t["anon_bytes"].mean() / 1e9, "thp_mean_gb": t["anon_thp_bytes"].mean() / 1e9,
                       "huge_frac": t["anon_thp_bytes"].mean() / t["anon_bytes"].mean()})
        df = pd.concat([df, pd.DataFrame(hs, index=df.index)], axis=1)
        df["huge_end_frac"] = df["anon_thp_end_bytes"] / df["anon_end_bytes"].replace(0, np.nan)
        df["splits_per_thp_in"] = df["thp_split_pmd"] / df["thp_swpin"].replace(0, np.nan)
        reason = EXCLUDE.get((s.workload, s.config, int(s.threads)))
        df["excluded"] = reason is not None
        df["exclude_reason"] = reason or ""
        frames.append(df)
        flags[rel] = bw.read_flags(path)
    runs = pd.concat(frames, ignore_index=True)
    runs["config"] = pd.Categorical(runs["config"], CONFIGS, ordered=True)
    return {"runs": runs, "flags": flags, "index": idx}


# --------------------------------------------------------------------------- verification

def verify(run):
    """FAIL = do not trust the row; WARN = kept, read before interpreting; INFO = expected by design."""
    df, out = run["runs"], []

    def add(level, check, r, detail):
        out.append({"level": level, "check": check, "workload": r.workload, "config": r.config,
                    "threads": r.threads, "pct": r.pct, "detail": detail})

    for s in run["index"].itertuples():
        if s.status != "ok":
            out.append({"level": "WARN", "check": "sweep status", "workload": s.workload, "config": s.config,
                        "threads": s.threads, "pct": np.nan, "detail": s.status})
    for (wl, cfg, thr), why in EXCLUDE.items():
        out.append({"level": "FAIL", "check": "excluded sweep", "workload": wl, "config": cfg, "threads": thr,
                    "pct": np.nan, "detail": why})
    exp = {"never": "NN0", "4k-swapin-khuge": "NN1", "thp-swapin-khuge": "YN1", "thp-swapin": "YN0", "thp-swapin-keep": "YY0"}
    for r in df.itertuples():
        if r.dnf:
            add("FAIL", "no trial finished", r, f"first trial > 3600 s run timeout (elapsed {r.elapsed_sec:.0f} s)")
            continue
        if r.exit_code != 0:
            add("FAIL", "GAPBS exit code", r, f"{r.exit_code}")
        if r.n_trials < 16:
            add("FAIL", "missing trials", r, f"{r.n_trials}/16")
        if r.rdma_source != "link":
            add("FAIL", "no link counters", r, r.rdma_source)
        if r.oom_kill and r.oom_kill > 0:
            add("FAIL", "OOM kill", r, f"{r.oom_kill}")
        if f"{r.thp_swapin_flag}{r.keep_swap_flag}{r.khugepaged}" != exp[r.config]:
            add("FAIL", "flags do not match config", r, f"{r.thp_swapin_flag}{r.keep_swap_flag}{r.khugepaged}")
        if r.config == "never" and (r.thp_swpin > 0 or r.anon_thp_max_bytes > 0):
            add("FAIL", "THP activity with THP never", r, f"thp_swpin={r.thp_swpin}")
        if r.config in ("never", "4k-swapin-khuge") and r.thp_swpin > 0:
            add("FAIL", "THP swap-in with thp_swapin off", r, f"{r.thp_swpin}")
        if r.config.startswith("thp-swapin") and r.pct < 100 and r.swpin_gb > 1 and r.thp_swpin == 0:
            add("FAIL", "THP swap-in never ran", r, "silent 4 KB fallback")
        if r.config in ("thp-swapin", "thp-swapin-keep") and r.thp_collapse_alloc > 0:
            add("WARN", "collapse with khugepaged off", r, f"{r.thp_collapse_alloc}")
        if r.swpin_gb > 1 and not (0.95 < r.rx_over_in < 1.1):
            add("WARN", "link rx vs pswpin", r, f"{r.rx_over_in:.2f}")
        if r.pswpin > 0 and abs(r.pswpin_unexplained) > 0.01 * r.pswpin:
            add("WARN", "pswpin accounting", r, f"{r.pswpin_unexplained:.0f} pages unexplained")
        if r.rdma_peak_rx_gbps > LINK_GBPS or r.rdma_peak_tx_gbps > LINK_GBPS:
            add("WARN", "peak above line rate", r, f"rx {r.rdma_peak_rx_gbps} tx {r.rdma_peak_tx_gbps}")
        if r.n_trials > 2 and r.max_warm_s > 5 * r.steady_med_s:
            add("WARN", "warm trial > 5x median", r, f"{r.max_warm_s:.1f} s vs median {r.steady_med_s:.1f} s")
        if r.pct == 100 and r.swpin_gb > 6:
            add("WARN", "heavy swapping at 100 %", r, f"{r.swpin_gb:.0f} GB swapped in")
    cols = ["level", "check", "workload", "config", "threads", "pct", "detail"]
    return pd.DataFrame(out, columns=cols).sort_values(["level", "check", "workload", "threads", "pct"], ignore_index=True)


# --------------------------------------------------------------------------- figures

def show(fig, save_as=None):
    old = bw.FIGURES_DIR
    bw.FIGURES_DIR = FIGURES_DIR
    try:
        bw.show(fig, save_as)
    finally:
        bw.FIGURES_DIR = old


def _plot_df(df, include_excluded=False):
    return df if include_excluded else df[~df["excluded"]]


def _pct_axis(ax, label=True):
    ax.set_xlim(104, 6)
    ax.set_xticks(range(100, 0, -10))
    ax.set_xticklabels([f"{p}" for p in range(100, 0, -10)], fontsize=8)
    if label:
        ax.set_xlabel("memory limit (% of footprint)")


def _legend(fig, configs, ncol=5, extra=None):
    from matplotlib.lines import Line2D
    h = [Line2D([], [], color=COLOR[c], marker=MARK[c], ls=LS[c], label=LABEL[c]) for c in configs]
    h += extra or []
    fig.legend(handles=h, loc="lower center", ncol=ncol, fontsize=8.5, frameon=False)


def grid(df, metric, ylabel, title, configs=CONFIGS, logy=False, hline=None, ylim=None, pcts_below=101,
         workloads=("pr", "bfs"), err=None, sharey="row", mark_dnf=False):
    """Rows = workloads, columns = thread counts, one line per config."""
    d = _plot_df(df)
    d = d[d["pct"] < pcts_below]
    threads = sorted(d["threads"].unique())
    fig, axes = plt.subplots(len(workloads), len(threads), figsize=(3.6 * len(threads), 2.9 * len(workloads) + .6),
                             squeeze=False, sharey=sharey, sharex=True)
    for i, wl in enumerate(workloads):
        for j, thr in enumerate(threads):
            ax = axes[i][j]
            for c in configs:
                x = d[(d["workload"] == wl) & (d["threads"] == thr) & (d["config"] == c)].sort_values("pct", ascending=False)
                if x.empty:
                    continue
                kw = dict(color=COLOR[c], marker=MARK[c], ls=LS[c], lw=1.6, ms=4.5)
                if err:
                    ax.errorbar(x["pct"], x[metric], x[err], capsize=2, **kw)
                else:
                    ax.plot(x["pct"], x[metric], **kw)
                if mark_dnf:
                    for p in x.loc[x["dnf"], "pct"]:
                        ax.annotate("DNF", (p, 1), xycoords=("data", "axes fraction"), ha="center", va="top",
                                    fontsize=7, color=COLOR[c], fontweight="bold")
            if hline is not None:
                ax.axhline(hline[0], color=MUTED, lw=1, ls=":")
                if j == 0:
                    ax.annotate(hline[1], (0.02, hline[0]), xycoords=("axes fraction", "data"), xytext=(0, 3),
                                textcoords="offset points", fontsize=7.5, color=MUTED)
            if logy:
                ax.set_yscale("log")
            if ylim:
                ax.set_ylim(*ylim)
            ax.set_title(f"{wl.upper()}, {thr} threads", fontsize=10)
            if j == 0:
                ax.set_ylabel(ylabel)
            _pct_axis(ax, label=(i == len(workloads) - 1))
    fig.suptitle(title, x=0.01, ha="left", fontsize=11.5)
    fig.tight_layout(rect=(0, 0.06, 1, 0.97))
    _legend(fig, [c for c in configs if c in set(d["config"].astype(str))])
    return fig


def ratio_to(df, metric, base="never", key=("workload", "threads", "pct")):
    """metric of every config divided by the base config at the same workload/threads/limit."""
    d = _plot_df(df)
    b = d[d["config"] == base].set_index(list(key))[metric]
    out = d.set_index(list(key)).assign(base=b)
    out[f"{metric}_ratio"] = out[metric] / out["base"]
    return out.reset_index()


def fig_thread_scaling(df, metric, ylabel, title, pcts=(90, 50, 10), configs=CONFIGS, logy=False, hline=None):
    """x = threads, one panel per (workload, limit)."""
    d = _plot_df(df)
    fig, axes = plt.subplots(2, len(pcts), figsize=(3.8 * len(pcts), 6.4), squeeze=False, sharex=True)
    for i, wl in enumerate(("pr", "bfs")):
        for j, p in enumerate(pcts):
            ax = axes[i][j]
            for c in configs:
                x = d[(d["workload"] == wl) & (d["pct"] == p) & (d["config"] == c)].sort_values("threads")
                if not x.empty:
                    ax.plot(x["threads"], x[metric], color=COLOR[c], marker=MARK[c], ls=LS[c], lw=1.6, ms=4.5)
            if hline is not None:
                ax.axhline(hline[0], color=MUTED, lw=1, ls=":")
                ax.annotate(hline[1], (0.02, hline[0]), xycoords=("axes fraction", "data"), xytext=(0, 3),
                            textcoords="offset points", fontsize=7.5, color=MUTED)
            if logy:
                ax.set_yscale("log")
            ax.set_xticks([8, 16, 32, 48])
            ax.set_title(f"{wl.upper()}, limit {p} %", fontsize=10)
            if j == 0:
                ax.set_ylabel(ylabel)
            if i == 1:
                ax.set_xlabel("threads")
    fig.suptitle(title, x=0.01, ha="left", fontsize=11.5)
    fig.tight_layout(rect=(0, 0.06, 1, 0.97))
    _legend(fig, configs)
    return fig


def fig_timeseries(df, workload, threads, pct, configs=CONFIGS, max_t=None, smooth=5):
    """Link rx/tx (top of each panel) and huge-page share of anon memory (bottom), per config."""
    d = df[(df["workload"] == workload) & (df["threads"] == threads) & (df["pct"] == pct)]
    cfgs = [c for c in configs if c in set(d["config"].astype(str))]
    fig, axes = plt.subplots(2 * len(cfgs), 1, figsize=(10, 2.6 * len(cfgs)), sharex=True,
                             gridspec_kw={"height_ratios": [2.2, 1] * len(cfgs)}, squeeze=False)
    for k, c in enumerate(cfgs):
        r = d[d["config"] == c].iloc[0]
        ax, ax2 = axes[2 * k, 0], axes[2 * k + 1, 0]
        s = bw.read_samples(r["dir"], r["run_number"], pct)
        for col, lab, col_c in (("rx_gbps", "rx (swap-in)", RX_COLOR), ("tx_gbps", "tx (swap-out)", TX_COLOR)):
            ax.plot(s["t"], s[col], color=col_c, lw=.5, alpha=.35)
            ax.plot(s["t"], s[col].rolling(smooth, center=True, min_periods=1).mean(), color=col_c, lw=1.3, label=lab)
        ax.axhline(LINK_GBPS, color=MUTED, lw=1, ls="--")
        ax.set_ylim(0, LINK_GBPS * 1.05)
        ax.set_ylabel("Gb/s")
        dnf = " - no trial finished" if r["dnf"] else ""
        ax.set_title(f"{LABEL[c]}   (run {r['elapsed_sec']:.0f} s, {r['swap_gb']:.0f} GB swapped{dnf})", fontsize=9.5)
        t = read_thp_samples(r["dir"], r["run_number"], pct)
        if not t.empty:
            ax2.fill_between(t["t"], 0, t["anon_bytes"] / 1e9, color="#cccccc", lw=0, label="anon (all)")
            ax2.plot(t["t"], t["anon_thp_bytes"] / 1e9, color=COLOR[c], lw=1.4, label="anon in THPs")
            ax2.set_ylabel("GB resident")
        if not r["dnf"]:
            starts = np.concatenate([[0], np.cumsum([r[f"trial_{i}"] for i in range(1, 16)])])
            for a in (ax, ax2):
                for t0 in starts:
                    a.axvline(t0, color=MUTED, lw=.5, ls=":")
        if k == 0:
            ax.legend(fontsize=8, loc="upper right", ncol=2)
            ax2.legend(fontsize=8, loc="lower right", ncol=2)
    axes[-1, 0].set_xlabel("time since the run started (s); dotted = trial starts")
    if max_t:
        axes[-1, 0].set_xlim(0, max_t)
    fig.suptitle(f"{workload.upper()}, {threads} threads, limit {pct} %", x=0.01, ha="left", fontsize=11.5)
    fig.tight_layout(rect=(0, 0, 1, 0.98))
    return fig


def samples(df, pcts=(90, 50, 10), workloads=("pr", "bfs")):
    parts = []
    for r in _plot_df(df).itertuples():
        if r.pct in pcts and r.workload in workloads:
            s = bw.read_samples(r.dir, r.run_number, r.pct)
            if len(s):
                parts.append(s.assign(workload=r.workload, config=r.config, threads=r.threads, pct=r.pct))
    s = pd.concat(parts, ignore_index=True)
    s["total"] = s["rx_gbps"] + s["tx_gbps"]
    return s


def sample_quantiles(s):
    g = s.groupby(["workload", "config", "threads", "pct"], observed=True)["total"]
    q = g.quantile([.5, .9, .99]).unstack()
    q.columns = ["p50", "p90", "p99"]
    q["frac_above_half_line"] = g.apply(lambda v: (v > LINK_GBPS / 2).mean())
    return q.reset_index()


def fig_trials(df, workload, pct, configs=CONFIGS):
    """Time of each of the 16 trials (cold trial 1 included), one panel per thread count."""
    d = _plot_df(df)
    d = d[(d["workload"] == workload) & (d["pct"] == pct)]
    threads = sorted(d["threads"].unique())
    fig, axes = plt.subplots(1, len(threads), figsize=(3.6 * len(threads), 3.3), squeeze=False, sharey=True)
    for ax, thr in zip(axes[0], threads):
        for c in configs:
            x = d[(d["threads"] == thr) & (d["config"] == c)]
            if x.empty or x.iloc[0]["dnf"]:
                continue
            tr = [x.iloc[0][f"trial_{i}"] for i in range(1, 17)]
            ax.plot(range(1, 17), tr, color=COLOR[c], marker=MARK[c], ls=LS[c], lw=1.4, ms=3.5)
        ax.set_yscale("log")
        ax.set_title(f"{workload.upper()} {pct} %, {thr} threads", fontsize=10)
        ax.set_xlabel("trial")
        ax.set_xticks([1, 4, 8, 12, 16])
    axes[0][0].set_ylabel("seconds (log)")
    fig.tight_layout(rect=(0, 0.1, 1, 1))
    _legend(fig, configs)
    return fig


def hugeness_phases(df, workloads=("pr", "bfs")):
    """Huge-page share of anon memory: mean over trial 1 (cold), mean and min over trials 2-16 (warm)."""
    rows = []
    for r in _plot_df(df).itertuples():
        if r.workload not in workloads or r.dnf or r.pct == 100 or r.config == "never":
            continue
        t = read_thp_samples(r.dir, r.run_number, r.pct)
        if t.empty:
            continue
        t = t[t["anon_bytes"] > 0.5 * t["anon_bytes"].max()]          # skip the load ramp
        frac = t["anon_thp_bytes"] / t["anon_bytes"]
        cold, warm = frac[t["t"] <= r.cold_s], frac[t["t"] > r.cold_s]
        rows.append({"workload": r.workload, "config": r.config, "threads": r.threads, "pct": r.pct,
                     "cold_mean": cold.mean(), "warm_mean": warm.mean(), "warm_min": warm.min()})
    out = pd.DataFrame(rows)
    out["config"] = pd.Categorical(out["config"], CONFIGS, ordered=True)
    return out


def thread_scaling(df, base=8):
    """Throughput and average bandwidth relative to `base` threads, same workload/config/limit."""
    d = _plot_df(df)
    d = d[(d["pct"] < 100) & ~d["dnf"]]
    b = d[d["threads"] == base].set_index(["workload", "config", "pct"])
    out = d.set_index(["workload", "config", "pct"]).join(b[["tput", "avg_total_gbps"]], rsuffix="_base")
    out["speedup"] = out["tput"] / out["tput_base"]
    out["bw_gain"] = out["avg_total_gbps"] / out["avg_total_gbps_base"]
    return out.reset_index()


def cold_vs_warm(df, workload="bfs"):
    """Link traffic in trial 1 (cold, right after the forced reclaim) vs trials 2-16."""
    rows = []
    for r in _plot_df(df).itertuples():
        if r.workload != workload or r.pct == 100 or r.dnf:
            continue
        s = bw.read_samples(r.dir, r.run_number, r.pct)
        if s.empty:
            continue
        c, w = s[s["t"] <= r.cold_s], s[s["t"] > r.cold_s]
        rows.append({"config": r.config, "threads": r.threads, "pct": r.pct, "cold_s": r.cold_s, "steady_s": r.steady_s,
                     "cold_rx_gbps": c["rx_gbps"].mean(), "cold_tx_gbps": c["tx_gbps"].mean(),
                     "warm_rx_gbps": w["rx_gbps"].mean(), "warm_tx_gbps": w["tx_gbps"].mean(),
                     "cold_tx_share": c["tx_gb"].max() / s["tx_gb"].max() if s["tx_gb"].max() > 0 else np.nan})
    out = pd.DataFrame(rows)
    out["config"] = pd.Categorical(out["config"], CONFIGS, ordered=True)
    return out
