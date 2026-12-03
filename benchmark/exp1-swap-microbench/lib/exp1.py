"""
Loading, checking and plotting exp1 results. Used by analysis/exp1.ipynb and
analysis/exp1-extra.ipynb; the notebooks only choose what to show.
"""

import io
import json
import re
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D
from matplotlib.patches import Patch

import common

ARCHIVE = common.REPO_ROOT / "archive/exp1"
KEYS = ["mode", "sharing", "access", "rw", "threads"]
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
MODE_COLOR = {"4k": "#257de0", "thp": "#f47230"}          # colour = page size
CONFIGS = [(m, s) for m in ("4k", "thp") for s in ("private", "shared")]
NAME = {"4k": "4K", "thp": "THP"}

# bpftrace histogram -> kernel function
# (the figures only show what a dataset measured, so the probes dropped from swap_ops.bt
# -- swap_writepage, hermit_swapin_readahead -- stay listed for datasets recorded with them)
FUNCS = [("shrink_page_list_latency_ns", "shrink_page_list_inner"),
         ("page_referenced_latency_ns", "page_referenced"),
         ("unmap_latency_ns", "try_to_unmap"), ("add_to_swap_latency_ns", "add_to_swap"),
         ("swap_writepage_io_latency_ns", "__swap_writepage"), ("writepage_latency_ns", "swap_writepage"),
         ("pmd_split_latency_ns", "__split_huge_pmd"), ("split_list_latency_ns", "split_huge_page_to_list"),
         ("deferred_split_add_latency_ns", "deferred_split_huge_page"),
         ("deferred_split_scan_latency_ns", "deferred_split_scan"),
         ("swapin_latency_ns", "do_swap_page"),
         ("hermit_readahead_latency_ns", "hermit_swapin_readahead"),
         ("readpage_latency_ns", "swap_readpage (4k)"), ("read_swap_cache_latency_ns", "__read_swap_cache_async"),
         ("hermit_thp_swapin_latency_ns", "hermit_thp_swapin"), ("thp_readpage_latency_ns", "THP: swap_readpage"),
         ("thp_lockwait_latency_ns", "THP: mmap lock wait"), ("thp_pmdflush_latency_ns", "THP: pmdp_collapse_flush"),
         ("thp_tail_latency_ns", "THP: PMD install + swap_free")]


def style():
    plt.rcParams.update({
        "font.size": 10, "figure.dpi": 100, "savefig.dpi": 200, "savefig.bbox": "tight",
        "text.color": INK, "axes.labelcolor": INK, "axes.titleweight": "bold", "axes.titlelocation": "left",
        "xtick.color": MUTED, "ytick.color": MUTED, "axes.edgecolor": "#cccccc", "axes.grid": True,
        "grid.color": GRID, "grid.linewidth": .8, "axes.axisbelow": True, "legend.frameon": False,
        "axes.spines.top": False, "axes.spines.right": False})


def show_png(fig, dpi=150):
    """Display a figure in a notebook without any matplotlib/Jupyter integration."""
    from IPython.display import Image, display
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi)
    plt.close(fig)
    display(Image(buf.getvalue(), width=int(fig.get_size_inches()[0] * 85)))


# --- Loading ----------------------------------------------------------------

# dataset kind -> a file every dataset of that kind contains
MARKERS = {"trials": "macro_trials.csv",             # run-experiments.py, run-sweep.sh
           "overhead": "*_bare_perf.txt",            # run-overhead-trials.sh
           "evict_comparison": "evict_4k.txt"}       # compare_eviction_bpftrace.sh


def datasets(kind="trials"):
    """Every dataset of one kind: the runs in results/, then the archive."""
    roots = [common.RESULTS_ROOT, ARCHIVE]
    if kind == "evict_comparison":   # its archived run predates the exp1 directory
        roots.append(common.REPO_ROOT / "archive/benchmark-1")
    return [d for root in roots for d in sorted(root.glob("*")) if any(d.glob(MARKERS[kind]))]


def resolve(name=None, kind="trials") -> Path:
    """None = newest run in results/ (else newest archived dataset by file date).
    Otherwise a path or a name from datasets(kind)."""
    ds = datasets(kind)

    def age(d):   # timestamp in the name, else file date
        stamp = re.search(r"\d{8}_\d{6}$", d.name)
        return (stamp.group() if stamp else "", max(f.stat().st_mtime for f in d.glob(MARKERS[kind])))

    if name is None:
        new = [d for d in ds if d.parent == common.RESULTS_ROOT]
        if new:
            return max(new, key=age)
        if not ds:
            raise FileNotFoundError(f"no {kind} dataset found")
        return max(ds, key=lambda d: age(d)[1])
    for d in [Path(name)] + [d for d in ds if d.name == str(name)]:
        if any(d.glob(MARKERS[kind])):
            return d
    raise FileNotFoundError(f"{name}: choose one of {[d.name for d in ds]}")


def load_trials(d: Path) -> pd.DataFrame:
    """macro_trials.csv plus:
    run_block  trial_id restarts, i.e. which run-experiments.py call wrote the row (0, 1, ...)
    repeat     how many earlier blocks measured the same configuration (0 = first time)
    swapin_as  'whole THP' / '4K faults' / 'mixed', from the number of major faults
    timed_out  eviction hit its timeout
    suspect    bare trial of a configuration whose swap-in is >1.5x slower bare than under
               bpftrace: the settle-time artefact fixed on 2026-11-24 (evicting right after
               populating), not a real cost"""
    df = pd.read_csv(d / "macro_trials.csv")
    df["run_block"] = (df.trial_id.diff() <= 0).cumsum()
    blocks = df.groupby(KEYS).run_block.unique()
    df["repeat"] = [sorted(blocks[tuple(r[k] for k in KEYS)]).index(r.run_block) for _, r in df.iterrows()]
    pages = df.wss_mb * 256
    df["swapin_as"] = np.select([df.pgmajfault < .1 * pages, df.pgmajfault > .9 * pages],
                                ["whole THP", "4K faults"], "mixed")
    df["timed_out"] = df.evict_timed_out.astype(str).str.lower().eq("true")
    med = df[~df.timed_out].groupby(KEYS + ["repeat", "run_type"]).c_swapin_ms.median().unstack()
    ratio = (med.bare / med.bpftrace) if {"bare", "bpftrace"} <= set(med.columns) else pd.Series(dtype=float)
    bad = set(ratio[ratio > 1.5].index)
    df["suspect"] = [r.run_type == "bare" and tuple(r[k] for k in KEYS + ["repeat"]) in bad for _, r in df.iterrows()]
    return df


def load_traces(d: Path, df: pd.DataFrame):
    """traces.jsonl; every trace gets the `repeat` of the trials it belongs to."""
    f = d / "traces.jsonl"
    traces = [json.loads(l) for l in f.read_text().splitlines() if l.strip()] if f.exists() else []
    # trial_id restarts with every run, and runs are in the same order as in the CSV
    traced = {k: sorted(g.unique()) for k, g in df[df.run_type == "bpftrace"].groupby(KEYS)["repeat"]}
    block, last, seen = 0, 0, {}
    for e in traces:
        block += e["trial_id"] <= last
        last = e["trial_id"]
        key = tuple(e[k] for k in KEYS)
        blocks = seen.setdefault(key, [])
        if block not in blocks:
            blocks.append(block)
        reps = traced.get(key, [])
        e["repeat"] = int(reps[blocks.index(block)]) if blocks.index(block) < len(reps) else -1
    return traces


def select(df, run_type="bare", repeat=None, drop_suspect=True):
    """Trials to plot: one run type, without timed-out and (by default) suspect trials."""
    out = df[(df.run_type == run_type) & ~df.timed_out]
    if repeat is not None:
        out = out[out["repeat"] == repeat]
    if drop_suspect and out.suspect.any():
        n = out[out.suspect].groupby(KEYS + ["repeat"]).ngroups
        print(f"excluded {int(out.suspect.sum())} suspect {run_type} trials ({n} configurations, see the checks)")
        out = out[~out.suspect]
    return out


def summary(df) -> pd.DataFrame:
    """Median times per configuration (and per block, so different conditions never mix)."""
    g = df.groupby(KEYS + ["repeat", "run_type"])
    out = g.agg(trials=("trial_id", "size"), populate_ms=("c_pop_ms", "median"), evict_ms=("py_evict_ms", "median"),
                swapin_ms=("c_swapin_ms", "median"), majfaults=("pgmajfault", "median"),
                timeouts=("timed_out", "sum"), suspect=("suspect", "any"), swapin_as=("swapin_as", lambda s: "/".join(sorted(set(s)))))
    return out.round(1).reset_index()


# --- Sanity checks ----------------------------------------------------------

def check(df, traces, cv_limit=5.0, min_trials=5) -> pd.DataFrame:
    """Return one row per check: status is PASS, WARN or FAIL."""
    rows = []

    def add(name, bad, ok, msg, level="FAIL"):
        rows.append({"check": name, "status": level if bad else "PASS", "detail": msg if bad else ok})

    def cfg(idx):
        return "_".join(str(x) for x in (idx if isinstance(idx, tuple) else (idx,)))

    times = df[["c_pop_ms", "py_evict_ms", "c_swapin_ms"]].apply(pd.to_numeric, errors="coerce")
    n = int((~(times > 0)).any(axis=1).sum())
    add("timings present", n, f"{len(df)} trials", f"{n} trials with a missing or zero timing")
    n = int(df.timed_out.sum())
    add("eviction finished", n, "no timeouts", f"{n} trials timed out (dropped from the plots)", "WARN")
    n = int((df.anon_before_mb == 0).sum())
    add("memory resident before eviction", n, "yes", f"{n} trials were already swapped out", "WARN")
    if "mismatches" in df:
        n = int((df.mismatches.fillna(0) > 0).sum() + (df.bench_rc.fillna(0) != 0).sum())
        add("data read back intact", n, "no mismatch, rc=0", f"{n} trials with a mismatch or non-zero exit")
    else:
        rows.append({"check": "data read back intact", "status": "WARN", "detail": "not recorded in this dataset"})

    thp = df[df["mode"] == "thp"]
    n = int((thp.thp_fault_alloc < thp.wss_mb // 2).sum())
    add("THP trials got their huge pages", n, f"{len(thp)} trials", f"{n} of {len(thp)} trials got fewer")
    # the counter is system-wide, so other processes show up when THP is set to 'always'
    extra = df.thp_fault_alloc - (df["mode"] == "thp") * (df.wss_mb // 2)
    n = int((extra > 0).sum())
    add("no other huge pages allocated", n, "none", f"{n} of {len(df)} trials, median {extra[extra > 0].median():.0f} extra"
        " (THP=always during the run? or 4K trials got huge pages)" if n else "", "WARN")
    n = int((thp.thp_swpout_fallback > 0).sum())
    add("THPs swapped out whole", n, "no fallback", f"{n} of {len(thp)} trials split THPs at swap-out "
        "(normal on frontswap, wrong on DRAM_BLK/RDMA_BLK)", "WARN")

    pages = df.wss_mb * 256
    if (df.pswpin.sum() + df.pswpout.sum()) == 0:
        add("swap volume", True, "", "pswpin/pswpout are 0: not counted by this backend", "WARN")
    else:
        n = int(((df.pswpin / pages - 1).abs().gt(.005) | (df.pswpout / pages - 1).abs().gt(.005)).sum())
        add("swap volume", n, "pswpin and pswpout within 0.5% of the working set",
            f"{n} trials are more than 0.5% off", "WARN")

    kinds = df.groupby(KEYS + ["repeat"]).swapin_as.unique()
    bad = [cfg(i) for i, v in kinds.items() if len(v) > 1 or "mixed" in v]
    add("one swap-in path per configuration", bad, "yes",
        f"whole-THP and 4K swap-ins mixed in {len(bad)} configs: {', '.join(bad[:3])}", "WARN")
    over = df.groupby(KEYS)["repeat"].nunique()
    bad = [cfg(i) for i, v in over.items() if v > 1]
    add("one run per configuration", bad, "yes",
        f"{len(bad)} configs measured several times (shown apart, see REPEATS): {', '.join(bad[:3])}", "WARN")

    g = df[~df.timed_out].groupby(KEYS + ["repeat", "run_type"])
    size = g.size()
    bad = [cfg(i) for i in size[size < min_trials].index]
    add("enough trials", bad, f"at least {min_trials} everywhere",
        f"{len(bad)} groups below {min_trials}: {', '.join(bad[:3])}", "WARN")
    for col, name in (("c_swapin_ms", "swap-in"), ("py_evict_ms", "eviction")):
        cv = (g[col].std() / g[col].mean() * 100).dropna()
        bad = cv[cv > cv_limit].sort_values(ascending=False)
        add(f"{name} is stable (CV)", len(bad), f"CV <= {cv_limit:g}% everywhere",
            f"{len(bad)} of {len(cv)} groups above {cv_limit:g}%, worst {bad.max() if len(bad) else 0:.0f}%"
            + (f" ({cfg(bad.index[0])})" if len(bad) else ""), "WARN")

    med = df[~df.timed_out].groupby(KEYS + ["repeat", "run_type"]).c_swapin_ms.median().unstack()
    if {"bare", "bpftrace"} <= set(med.columns):
        ratio = (med.bare / med.bpftrace).dropna()
        bad = ratio[ratio > 1.5].sort_values(ascending=False)
        add("bare not slower than bpftrace", len(bad), "yes",
            f"{len(bad)} configs, worst {bad.max() if len(bad) else 0:.0f}x "
            f"({cfg(bad.index[0]) if len(bad) else ''}): settle-time artefact?", "FAIL")
    if "cycles" in df:
        n = int(df.cycles.isna().sum())
        add("perf counters present", n, "yes", f"{n} trials without counters (perf attached too late?)", "WARN")
    nb = int((df.run_type == "bpftrace").sum())
    add("one trace per bpftrace trial", nb != len(traces), f"{nb}", f"{nb} trials, {len(traces)} traces", "WARN")
    return pd.DataFrame(rows)


def show_checks(table):
    color = {"PASS": "#008a17", "WARN": "#a86400", "FAIL": "#c62828"}
    styler = table.style
    elementwise = getattr(styler, "map", None) or styler.applymap   # applymap was removed in pandas 3
    return elementwise(lambda v: f"color: {color[v]}; font-weight: bold", subset=["status"]) \
        .set_properties(**{"text-align": "left"})


# --- Histograms -------------------------------------------------------------

def _bounds(r):
    lo, hi = r.strip("[)").split(",")
    return common.parse_bound(lo), common.parse_bound(hi)


def pooled(traces, **match):
    """Pool histograms of the matching traces: {hist: [((lo, hi), count), ...]}, number of traces."""
    hist, n = {}, 0
    for e in traces:
        if any(e.get(k) != v for k, v in match.items()):
            continue
        n += 1
        for name, info in e["bpftrace_histograms"].items():
            h = hist.setdefault(name, {})
            for b in info["buckets"]:
                h[b["range"]] = h.get(b["range"], 0) + b["count"]
    return {k: sorted(((_bounds(r), c) for r, c in h.items() if c), key=lambda t: t[0][0])
            for k, h in hist.items()}, n


def percentiles(buckets):
    """p50 and p99 (geometric bucket midpoints) and the upper bound of the last bucket."""
    if not buckets:
        return None
    cum = np.cumsum([c for _, c in buckets]) / sum(c for _, c in buckets)
    mid = lambda q: (max(buckets[np.searchsorted(cum, q)][0][0], 1) * buckets[np.searchsorted(cum, q)][0][1]) ** .5
    return mid(.5), mid(.99), buckets[-1][0][1]


def _time_axis(ax, lo, hi):
    ax.set_xscale("log"); ax.set_xlim(lo, hi)
    t = [(1e2, "100 ns"), (1e3, "1 µs"), (1e4, "10 µs"), (1e5, "100 µs"), (1e6, "1 ms"), (1e7, "10 ms"), (1e8, "100 ms")]
    t = [x for x in t if lo <= x[0] <= hi]
    ax.set_xticks([x for x, _ in t]); ax.set_xticklabels([l for _, l in t]); ax.minorticks_off()


# --- Figures (each returns a matplotlib figure, or None when not measured) ---

def fig_times_by_threads(df, metric, title, rw="read"):
    """Median of `metric` against threads; whiskers = min..max."""
    df = df[df.rw == rw]
    if df.empty:
        return None
    accesses = sorted(df.access.unique())
    fig, axes = plt.subplots(1, len(accesses), figsize=(1.5 + 4.6 * len(accesses), 4.2), sharey=True, squeeze=False)
    for ax, acc in zip(axes[0], accesses):
        for mode, sharing in CONFIGS:
            d = df[(df["mode"] == mode) & (df.sharing == sharing) & (df.access == acc)]
            if d.empty:
                continue
            s = d.groupby("threads")[metric].agg(["median", "min", "max"])
            c, solid = MODE_COLOR[mode], sharing == "private"
            ax.errorbar(s.index, s["median"], yerr=[s["median"] - s["min"], s["max"] - s["median"]], color=c,
                        ls="-" if solid else "--", lw=2, marker="o", ms=8, mfc=c if solid else "white", mec=c, mew=1.5,
                        capsize=3, elinewidth=1, label=f"{NAME[mode]} {sharing}")
        th = sorted(df.threads.unique())
        ax.set_xscale("log", base=2); ax.set_xticks(th); ax.set_xticklabels(th); ax.minorticks_off()
        ax.set_xlabel("threads"); ax.set_title(f"{acc} access")
    axes[0][0].set_ylabel("ms"); axes[0][0].set_ylim(bottom=0)
    h, l = axes[0][0].get_legend_handles_labels()
    fig.suptitle(f"{title} ({rw}, bare, median with min-max)", x=.01, ha="left", fontweight="bold")
    fig.tight_layout(rect=(0, .08, 1, .99)); fig.legend(h, l, loc="lower center", ncol=4)
    return fig


def _breakdown(traces, access, rw, threads, split, labels, colors, title, xlabel):
    """Stacked bar per configuration. split(histograms) gives one time (ms) per label."""
    vals = {c: [] for c in CONFIGS}
    for e in traces:
        if (e["access"], e["rw"], e["threads"]) == (access, rw, threads):
            vals[(e["mode"], e["sharing"])].append(split(e["bpftrace_histograms"], (e["mode"], e["sharing"])))
    conf = [c for c in CONFIGS if vals[c]]
    if not conf:
        return None
    mean = np.array([np.mean(vals[c], axis=0) for c in conf])
    fig, ax = plt.subplots(figsize=(8.5, .9 + .75 * len(conf)))
    left, total = np.zeros(len(conf)), mean.sum(axis=1)
    for j, (label, color) in enumerate(zip(labels, colors)):
        ax.barh(range(len(conf)), mean[:, j], .6, left=left, color=color, edgecolor="white", lw=2, label=label)
        for i, v in enumerate(mean[:, j]):
            if v > .07 * total.max():
                ax.text(left[i] + v / 2, i, f"{v:.0f}", ha="center", va="center", fontsize=9, color=INK)
        left += mean[:, j]
    for i, c in enumerate(conf):
        ax.text(total[i] + .01 * total.max(), i, f"{total[i]:.0f} ms (n={len(vals[c])})", va="center", fontsize=9)
    ax.set_yticks(range(len(conf))); ax.set_yticklabels([f"{NAME[m]} {s}" for m, s in conf], color=INK)
    ax.invert_yaxis(); ax.set_xlim(0, total.max() * 1.22); ax.grid(axis="y", visible=False)
    ax.set_xlabel(xlabel)
    ax.set_title(f"{title}: {access}, {rw}, {threads} thread{'s' * (threads > 1)}")
    ax.legend(loc="upper left", bbox_to_anchor=(0, -.25 - .12 * (4 - len(conf))), ncol=2)
    return fig


def _total_ms(h, name):
    return h.get(name, {}).get("est_mean_ns", 0) / 1e6


def fig_eviction_breakdown(traces, access, rw, threads):
    """Estimated total time per kernel function during one eviction (mean over trials, summed over threads).
    The parts do not overlap, and "other" is what remains of shrink_page_list_inner once they are removed."""
    def split(h, conf):
        t = lambda n: _total_ms(h, n)
        io = t("swap_writepage_io_latency_ns") or t("writepage_latency_ns")   # older datasets: swap_writepage
        parts = [io, t("unmap_latency_ns"), t("add_to_swap_latency_ns"), t("page_referenced_latency_ns")]
        return parts + [max(t("shrink_page_list_latency_ns") - sum(parts), 0)]
    return _breakdown(traces, access, rw, threads, split,
                      ["Writeback submit (__swap_writepage)", "Reverse mapping (try_to_unmap)",
                       "Swap allocation (add_to_swap)", "Aging (page_referenced)", "other in shrink_page_list"],
                      ["#00b894", "#257de0", "#f47230", "#7e57c2", "#d9d9d9"], "Eviction breakdown",
                      "estimated time in kernel function per eviction (ms, factor-of-2 buckets)")


def fig_swapin_breakdown(traces, access, rw, threads, trials=None):
    """Where the swap-in wall-clock time went, for one thread on average (mean over trials).
    Each traced function's time is summed over threads, then divided by the thread count.
    The parts are the same for both page sizes, each filled from its own functions:
      I/O          4k: swap_readpage             THP: swap_readpage inside hermit_thp_swapin
      alloc+charge 4k only: __read_swap_cache_async (the THP allocation is under 1%: not traced)
      lock + flush THP only: mmap_write_lock wait, revalidation, pmdp_collapse_flush
      install+free THP only: PMD install, 512 x swap_free, unlock
      other        the rest of do_swap_page (what the probes do not name)
    With `trials` (bpftrace-run rows), the bar is completed up to the measured swap-in time by a
    last part: time outside do_swap_page (thread start/join, probe overhead, estimate error)."""
    wall = {}
    if trials is not None and len(trials):
        d = trials[(trials.access == access) & (trials.rw == rw) & (trials.threads == threads)]
        wall = d.groupby(["mode", "sharing"])["c_swapin_ms"].median().to_dict()

    def split(h, conf):
        t = lambda n: _total_ms(h, n) / threads
        outer = t("swapin_latency_ns")
        parts = [t("readpage_latency_ns") + t("thp_readpage_latency_ns"),
                 t("read_swap_cache_latency_ns"),
                 t("thp_lockwait_latency_ns") + t("thp_pmdflush_latency_ns"),
                 t("thp_tail_latency_ns")]
        parts.append(max(outer - sum(parts), 0))
        if wall:
            parts.append(max(wall.get(conf, 0) - outer, 0))
        return parts
    labels = ["I/O (swap_readpage)", "page alloc + memcg charge (4k)", "mmap lock wait + PMD flush (THP)",
              "PMD install + swap_free (THP)", "other in do_swap_page"]
    colors = ["#00b894", "#257de0", "#f47230", "#7e57c2", "#9fc5e8"]
    if wall:
        labels.append("outside do_swap_page (or estimate error)"); colors.append("#d9d9d9")
    return _breakdown(traces, access, rw, threads, split, labels, colors, "Swap-in breakdown",
                      "swap-in wall-clock time (ms): mean time per thread in each function"
                      if wall else "estimated time per thread per swap-in (ms, factor-of-2 buckets)")


def fig_percentiles(traces, access, rw, threads):
    """Per-call latency of every traced function: dot p50, thick bar to p99, thin line to max."""
    data = {c: pooled(traces, mode=c[0], sharing=c[1], access=access, rw=rw, threads=threads) for c in CONFIGS}
    conf = [c for c in CONFIGS if data[c][1]]
    if not conf:
        return None
    fig, ax = plt.subplots(figsize=(9.5, 6.6))
    off = np.linspace(.3, -.3, len(CONFIGS)); hi = 1e5
    FUNCS_ = [f for f in FUNCS if any(data[c][0].get(f[0]) for c in conf)]   # only what this dataset measured
    for i, (key, _) in enumerate(FUNCS_):
        y0 = len(FUNCS_) - 1 - i
        if i % 2 == 0:
            ax.axhspan(y0 - .5, y0 + .5, color="#f5f5f5", lw=0)
        for (m, s), o in zip(CONFIGS, off):
            p = percentiles(data[(m, s)][0].get(key))
            if p is None:
                continue
            c, y = MODE_COLOR[m], y0 + o
            hi = max(hi, p[2] * 1.5)
            ax.plot([p[0], p[2]], [y, y], color=c, lw=1)
            ax.plot([p[0], p[1]], [y, y], color=c, lw=4, solid_capstyle="butt")
            ax.scatter([p[0]], [y], s=55, color=c if s == "private" else "white", edgecolor=c, linewidth=1.5, zorder=5)
    _time_axis(ax, 100, hi); ax.set_ylim(-.6, len(FUNCS_) - .4); ax.grid(axis="y", visible=False)
    ax.set_yticks(range(len(FUNCS_))); ax.set_yticklabels([n for _, n in reversed(FUNCS_)], color=INK)
    fig.set_size_inches(9.5, 1.8 + .42 * len(FUNCS_))
    ax.set_xlabel("per-call latency (log scale, accurate to a factor of 2)")
    ax.set_title(f"Per-call latency: {access}, {rw}, {threads} thread{'s' * (threads > 1)}")
    h = [Line2D([], [], color=MODE_COLOR[m], lw=4, marker="o", ms=8, mfc=MODE_COLOR[m] if s == "private" else "white",
                mec=MODE_COLOR[m], label=f"{NAME[m]} {s}") for m, s in conf]
    h += [Line2D([], [], color=MUTED, lw=4, label="p50 to p99"), Line2D([], [], color=MUTED, lw=1, label="to max")]
    ax.legend(handles=h, loc="upper center", bbox_to_anchor=(.5, -.1), ncol=6)
    return fig


def fig_distribution(traces, mode, sharing, access, rw, threads):
    """Full per-call latency distribution of one configuration."""
    hist, n = pooled(traces, mode=mode, sharing=sharing, access=access, rw=rw, threads=threads)
    rows = [(k, d) for k, d in FUNCS if hist.get(k)]
    if not rows:
        return None
    fig, ax = plt.subplots(figsize=(10, 1 + .95 * len(rows))); hi = 1e5
    for i, (k, _) in enumerate(rows):
        bk, base = hist[k], len(rows) - 1 - i
        tot = sum(c for _, c in bk); top = max(c for _, c in bk); p = percentiles(bk)
        hi = max(hi, bk[-1][0][1] * 1.5)
        for (lo, up), c in bk:
            ax.fill_between([max(lo, 1), up], base, base + .82 * c / top, color=MODE_COLOR[mode], ec="white", lw=1)
        ax.text(1.01, base + .4, f"{tot / n:,.0f} calls/trial\np50 {p[0] / 1e3:.1f} µs, p99 {p[1] / 1e3:,.1f} µs",
                transform=ax.get_yaxis_transform(), va="center", fontsize=9)
    _time_axis(ax, 100, hi); ax.set_ylim(-.1, len(rows)); ax.grid(axis="y", visible=False)
    ax.set_yticks([len(rows) - 1 - i + .3 for i in range(len(rows))]); ax.set_yticklabels([d for _, d in rows], color=INK)
    ax.set_xlabel("per-call latency (log scale; height = share of calls, scaled per row)")
    ax.set_title(f"Latency distribution: {NAME[mode]} {sharing}, {access}, {rw}, {threads} thread{'s' * (threads > 1)} (n={n})")
    return fig


def compare(a, b, metric="c_swapin_ms", per_repeat=False) -> pd.DataFrame:
    """Median `metric` of two trial tables on the configurations they share, and the ratio b/a.
    per_repeat keeps repeats apart (same dataset); otherwise each table must hold one repeat."""
    keys = KEYS + ["repeat"] if per_repeat else KEYS
    if not per_repeat:
        for name, t in (("a", a), ("b", b)):
            if (t.groupby(KEYS)["repeat"].nunique() > 1).any():
                raise ValueError(f"{name} measured some configurations several times, possibly under different "
                                 f"conditions: choose one repeat out of {sorted(t['repeat'].unique())}")
    m = pd.concat({"a": a.groupby(keys)[metric].median(), "b": b.groupby(keys)[metric].median()}, axis=1).dropna()
    m["b/a"] = m.b / m.a
    return m.round(2).reset_index()


# --- Side harnesses ---------------------------------------------------------

def observer_effect(d: Path) -> pd.DataFrame:
    """run-overhead-trials.sh: perf counters of the bare and the bpftrace run. A dataset
    without bpftrace perf files (perf only runs bare now) gives an empty bpftrace column."""
    rows = []
    for f in sorted(d.glob("*_bare_perf.txt")):
        cfg = f.name[:-len("_bare_perf.txt")]
        bare, inst = common.parse_perf_file(f), common.parse_perf_file(d / f"{cfg}_bpftrace_perf.txt")
        for m in ("cycles", "instructions", "L1-icache-load-misses"):
            if bare[m] is not None:
                rows.append({"config": cfg, "metric": m, "bare": bare[m], "bpftrace": inst[m],
                             "change %": round((inst[m] / bare[m] - 1) * 100, 1) if inst[m] else None})
    return pd.DataFrame(rows)


def function_times(files: dict) -> pd.DataFrame:
    """{label: bpftrace output file} -> estimated total ms and number of calls per function."""
    rows = []
    for label, f in files.items():
        for name, h in common.parse_bpftrace_file(f)["histograms"].items():
            rows.append({"function": name.replace("_latency_ns", ""), "run": label, "calls": h["invocations"],
                         "total ms": round(h["est_mean_ns"] / 1e6, 1)})
    df = pd.DataFrame(rows)
    return df.pivot(index="function", columns="run", values=["total ms", "calls"]).fillna(0) if len(df) else df
