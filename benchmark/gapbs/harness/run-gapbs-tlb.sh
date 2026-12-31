#!/bin/bash
# Same as run-gapbs.sh, plus TLB shootdown counters for every memory limit.
#
#   sudo benchmark/gapbs/harness/run-gapbs-tlb.sh <bfs|pr> <always|never|madvise> [threads]
#
# threads (default 8) = OMP_NUM_THREADS, one thread per CPU, pinned to CPUs 0..threads-1
# (override the CPU list with CPUSET=...). Those CPUs must be in the hermit cgroup's
# cpuset (bash/setup-cgroup.sh sets 0-7): the kernel silently intersects the taskset
# mask with the cgroup's CPUs, so more threads would be squeezed onto fewer CPUs.
# The script refuses to run in that case.
#
# Reclaim between runs (force swap-out before each limit):
#   default: on for bfs, off for pr.  Override with RECLAIM=1 or RECLAIM=0.
#
# TLB metrics, measured only between the trigger and the next "Waiting for input":
#   - /proc/interrupts "TLB:" row delta (shootdown IPIs received), always on.
#   - perf stat (counting mode, system-wide): tlb:tlb_flush + dTLB page walks.
#     Disable with PERF=0 (only /proc/interrupts is then collected).
#     Page-walk events depend on the CPU vendor (auto-detected, override with PERF_EVENTS):
#       Intel: dtlb_{load,store}_misses.walk_completed (completed walks, load/store split)
#       AMD:   raw event 0x45 LsL1DTlbMiss, umask 0xF0 = L1+L2 DTLB miss, i.e. a page walk
#              was requested (also counts speculative ones; no load/store split). 0x10 and
#              0x40 split it into walks for 4K and 2M pages. Zen 1-4 encoding.
#     dtlb_walks = load+store (Intel) or all L2 DTLB misses (AMD): use it to compare vendors.
#     The shootdown counters (/proc/interrupts TLB row, tlb:tlb_flush) are vendor neutral
#     (kernel 5.14 has no AMD INVLPGB broadcast flush, so every remote flush is an IPI).
#
# RDMA traffic, measured over the same window:
#   - Link counters: /sys/class/infiniband/<dev>/ports/<p>/counters/port_{xmit,rcv}_data
#     (x4 = bytes). On mlx5 RoCE these are the NIC's RoCE vport octet counters, i.e. only
#     RDMA traffic, headers included. tx = swap-out (RDMA WRITE), rx = swap-in (READ).
#     Port: the one whose netdev routes to MEM_SERVER_IP (default 192.168.100.5), else all
#     ACTIVE ports; force with RDMA_DEV=mlx5_0 [RDMA_PORT=1].
#     Sampled every RDMA_SAMPLE_S (default 0.1 s) on CPUs outside the benchmark set
#     (rdma_<run>.csv); peak = highest rate over windows of RDMA_PEAK_WINDOW_S (default 1 s),
#     shorter windows are dominated by counter-refresh jitter. RDMA_SAMPLE_S=0 keeps only totals.
#   - Estimate: (pswpin + pswpout) * 4 KiB from /proc/vmstat (THP counted as 512 pages),
#     always recorded; rdma_source says "estimate" when no link counter is readable.
#   - reclaim_* columns: the same, measured over the reclaim step before each run (forced
#     swap-out with RECLAIM=1, plus the swap-out caused by lowering memory.max).
#
# Configuration (environment variables; empty = leave the machine as it is):
#   THP_SWAPIN=1|0     Hermit whole-THP swap-in (debugfs thp_swapin; 1 also sets speculative_lock=N)
#   KEEP_SWAP=1|0      keep the swap copy on a read-fault THP swap-in (thp_swapin_keep_swap, needs
#                      hermit-thp-swapin-keep-swap.patch)
#   KHUGEPAGED=1|0     1: scan every KHUGE_SLEEP_MS (default 10000, the Linux default) over KHUGE_PAGES
#                      (4096) pages, collapse with up to KHUGE_MAX_PTES_SWAP (64) swapped PTEs,
#                      defrag KHUGE_DEFRAG (1). 0: sleep ~1 week, max_ptes_swap 0, defrag 0.
#   LABEL=name         configuration name, written to flags.txt and the "config" column
#   OUT_DIR=path       results directory (default below)
#   SCALE (25), NUM_TRIALS (16), PERCENTAGES ("100 90 ... 10"): workload size and memory limits
#   FRESH_PROCESS=1    start a new process (new graph build) for every memory limit. Default 0: one
#                      process for all limits, where regions that fell back to 4 KB pages at one
#                      limit can stay that way at the next, so results depend on the sweep order.
#
# Huge pages: every THP_SAMPLE_S (default 0.5 s, 0 = off) the cgroup's anon / anon_thp (memory.stat,
# the cgroup's AnonHugePages), swap use, khugepaged pages_collapsed and the THP vmstat counters go to
# thp_<run>.csv; summary.csv gets anon_thp at start/end/min/max/mean plus THP fault / collapse /
# split / swap-in counter deltas for each memory limit.
#
# Output: benchmark/gapbs/results/<kernel>/<thp>_tlb_t<threads>_<timestamp>/ (summary.csv, perf CSVs, logs,
# flags.txt). Plot with benchmark/gapbs/analysis/tlb-graph.py.
set -euo pipefail

usage() {
    echo "Usage: sudo $0 <bfs|pr> <always|never|madvise> [threads (default 8)]"
    exit 1
}

[[ $# -ge 2 ]] || usage

KERNEL="$1"
if [[ "$KERNEL" != "bfs" && "$KERNEL" != "pr" ]]; then
    echo "ERROR: Invalid kernel '$KERNEL'. Choose from: bfs, pr."
    exit 1
fi

THP_MODE="$2"
if [[ "$THP_MODE" != "always" && "$THP_MODE" != "never" && "$THP_MODE" != "madvise" ]]; then
    echo "ERROR: Invalid THP mode '$THP_MODE'. Choose from: always, never, madvise."
    exit 1
fi

THREADS="${3:-8}"
# Online CPUs only: `nproc --all` also counts SMT siblings switched off by nosmt (48 on a 24-core node).
ONLINE_CPUS="$(cat /sys/devices/system/cpu/online)"
NCPU=$(tr "," "\n" <<<"$ONLINE_CPUS" | awk -F- '{ n += (NF == 2 ? $2 - $1 + 1 : 1) } END { print n }')
if ! [[ "$THREADS" =~ ^[1-9][0-9]*$ ]] || (( THREADS > NCPU )); then
    echo "ERROR: Invalid thread count '$THREADS'. Choose 1..${NCPU}."
    exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
GAPBS_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"
source "${REPO_ROOT}/bash/own.sh"
KERNEL_UC="${KERNEL^^}"

if [[ "$KERNEL" == "bfs" ]]; then
    RECLAIM="${RECLAIM:-1}"
else
    RECLAIM="${RECLAIM:-0}"
fi

CGROUP="/sys/fs/cgroup/hermit"
BIN="${GAPBS_DIR}/suite/${KERNEL}"
HERMIT="${REPO_ROOT}/hermit"

CPUSET="${CPUSET:-0-$(( THREADS - 1 ))}"
SCALE="${SCALE:-25}"
NUM_TRIALS="${NUM_TRIALS:-16}"

# Base 100% memory consumption: 5,153,960,756 bytes (~4.8 GB) at scale 25
BASE_MAX_BYTES=5153960756
read -ra PERCENTAGES <<<"${PERCENTAGES:-100 90 80 70 60 50 40 30 20 10}"

# Configuration (see header)
THP_SWAPIN="${THP_SWAPIN:-}"
KEEP_SWAP="${KEEP_SWAP:-}"
KHUGEPAGED="${KHUGEPAGED:-}"
KHUGE_SLEEP_MS="${KHUGE_SLEEP_MS:-10000}"
KHUGE_PAGES="${KHUGE_PAGES:-4096}"
KHUGE_MAX_PTES_SWAP="${KHUGE_MAX_PTES_SWAP:-64}"
KHUGE_DEFRAG="${KHUGE_DEFRAG:-1}"
LABEL="${LABEL:-}"
THP_SAMPLE_S="${THP_SAMPLE_S:-0.5}"
HMT_DIR="/sys/kernel/debug/hermit"
KHUGE_DIR="/sys/kernel/mm/transparent_hugepage/khugepaged"
NUM_REPEATS=${#PERCENTAGES[@]}
FRESH_PROCESS="${FRESH_PROCESS:-0}"

# Max seconds to wait for the next line from the benchmark (a stalled run
# fails loudly instead of hanging forever).
BUILD_TIMEOUT="${BUILD_TIMEOUT:-1800}"
RUN_TIMEOUT="${RUN_TIMEOUT:-3600}"

PERF="${PERF:-1}"
CPU_VENDOR="$(awk -F': *' '/^vendor_id/ {print $2; exit}' /proc/cpuinfo)"
case "$CPU_VENDOR" in
    AuthenticAMD)
        DEFAULT_PERF_EVENTS="tlb:tlb_flush,cpu/event=0x45,umask=0xf0,name=dtlb_walks/,cpu/event=0x45,umask=0x10,name=dtlb_walks_4k/,cpu/event=0x45,umask=0x40,name=dtlb_walks_2m/" ;;
    *)
        # Named events need this CPU in perf's built-in tables; perf 5.14 stops at Ice Lake. For
        # Golden Cove cores (Sapphire/Emerald Rapids, Alder/Raptor Lake) use the raw codes from
        # tools/perf/pmu-events/arch/x86/sapphirerapids/virtual-memory.json (newer kernels):
        # DTLB_{LOAD,STORE}_MISSES.WALK_COMPLETED = event 0x12 / 0x13, umask 0xe (all sizes),
        # 0x2 (4K), 0x4 (2M/4M). Same names as the named events, so the parsing below is shared.
        CPU_MODEL="$(awk -F': *' '/^model[[:space:]]*:/ {print $2; exit}' /proc/cpuinfo)"
        if command -v perf >/dev/null && perf stat -e dtlb_load_misses.walk_completed -- true >/dev/null 2>&1; then
            DEFAULT_PERF_EVENTS="tlb:tlb_flush,dtlb_load_misses.walk_completed,dtlb_store_misses.walk_completed"
        else
            case "$CPU_MODEL" in
                143|207|151|154|183|186|191)
                    DEFAULT_PERF_EVENTS="tlb:tlb_flush,cpu/event=0x12,umask=0xe,name=dtlb_load_walks/,cpu/event=0x13,umask=0xe,name=dtlb_store_walks/"
                    DEFAULT_PERF_EVENTS="${DEFAULT_PERF_EVENTS},cpu/event=0x12,umask=0x2,name=dtlb_load_walks_4k/,cpu/event=0x13,umask=0x2,name=dtlb_store_walks_4k/"
                    DEFAULT_PERF_EVENTS="${DEFAULT_PERF_EVENTS},cpu/event=0x12,umask=0x4,name=dtlb_load_walks_2m/,cpu/event=0x13,umask=0x4,name=dtlb_store_walks_2m/" ;;
                106|108|126|125)   # Ice Lake: event 0x08 / 0x49, umask 0xe
                    DEFAULT_PERF_EVENTS="tlb:tlb_flush,cpu/event=0x08,umask=0xe,name=dtlb_load_walks/,cpu/event=0x49,umask=0xe,name=dtlb_store_walks/" ;;
                *)
                    DEFAULT_PERF_EVENTS="tlb:tlb_flush,dtlb_load_misses.walk_completed,dtlb_store_misses.walk_completed" ;;
            esac
        fi ;;
esac
PERF_EVENTS="${PERF_EVENTS:-$DEFAULT_PERF_EVENTS}"

# RDMA bandwidth measurement
MEM_SERVER_IP="${MEM_SERVER_IP:-192.168.100.5}"
RDMA_DEV="${RDMA_DEV:-}"
RDMA_PORT="${RDMA_PORT:-1}"
RDMA_SAMPLE_S="${RDMA_SAMPLE_S:-0.1}"
RDMA_PEAK_WINDOW_S="${RDMA_PEAK_WINDOW_S:-1}"

# "0-3,6" -> one CPU number per line
expand_cpus() {
    tr ',' '\n' <<<"$1" | awk -F- 'NF == 2 { for (i = $1; i <= $2; i++) print i; next } $1 != "" { print $1 }'
}
# CPUs for the sampler: every CPU not in CPUSET (empty if the benchmark uses them all)
HELPER_CPUS="${HELPER_CPUS:-$(comm -23 <(expand_cpus "$ONLINE_CPUS" | sort) <(expand_cpus "$CPUSET" | sort) | sort -n | paste -sd,)}"

RESULTS_DIR="${OUT_DIR:-${GAPBS_DIR}/results/${KERNEL}/${THP_MODE}_tlb_t${THREADS}_$(date +%Y%m%d_%H%M%S)}"
mkdir -p "$RESULTS_DIR"

# ------------------------------------------------------------
# Helper Functions
# ------------------------------------------------------------

die() {
    echo "ERROR: $*" >&2
    exit 1
}

require_root() {
    if [[ $EUID -ne 0 ]]; then
        die "Run with sudo: sudo $0 <bfs|pr> <always|never|madvise>"
    fi
}

print_separator() {
    printf '%*s\n' 70 '' | tr ' ' '='
}

reset_hermit_stats() {
    python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" reset
}

get_hermit_stats() {
    python3 "$HERMIT/linux-5.14-rc5/tools/hermit/syscaller.py" stats
}

get_cgroup_events() {
    cat "$CGROUP/memory.events"
}

get_memory_current() {
    cat "$CGROUP/memory.current"
}

# Per-CPU TLB shootdown IPI counts (one number per line)
read_tlb_ipis() {
    awk '$1 == "TLB:" { for (i = 2; i <= NF && $i ~ /^[0-9]+$/; i++) print $i }' /proc/interrupts
}

PERF_PID=""

start_perf() {
    local out="$1"
    [[ "$PERF" == "1" ]] || return 0
    # No workload command: system-wide perf stat just waits for a signal.
    # (With "-- sleep infinity" perf kept waiting for its sleep child after
    # SIGINT, and the wait in stop_perf blocked forever.)
    perf stat -a -x, -e "$PERF_EVENTS" -o "$out" 2>"${out}.err" &
    PERF_PID=$!
    sleep 0.5   # let perf open its events before the workload starts
    if ! kill -0 "$PERF_PID" 2>/dev/null; then
        echo "WARNING: perf exited at startup: $(head -c 300 "${out}.err" 2>/dev/null)" >&2
        PERF_PID=""
    fi
}

stop_perf() {
    [[ -n "$PERF_PID" ]] || return 0
    # SIGINT makes perf stat print its totals. Never wait unbounded: escalate.
    kill -INT "$PERF_PID" 2>/dev/null || true
    local i
    for ((i = 0; i < 50; i++)); do   # up to 5 s
        kill -0 "$PERF_PID" 2>/dev/null || break
        sleep 0.1
    done
    if kill -0 "$PERF_PID" 2>/dev/null; then
        echo "WARNING: perf did not exit after SIGINT, killing it" >&2
        kill -9 "$PERF_PID" 2>/dev/null || true
    fi
    wait "$PERF_PID" 2>/dev/null || true
    PERF_PID=""
}

# Print the counter value for an event from a perf -x, CSV; warn if multiplexed.
perf_value() {
    local file="$1" event="$2"
    awk -F, -v ev="$event" '
        $3 == ev {
            if ($1 ~ /^</) { print "NaN"; found = 1; exit }
            print $1
            if ($5 != "" && $5 + 0 < 99.99) print "WARNING: " ev " ran " $5 "% of the time (multiplexed)" > "/dev/stderr"
            found = 1; exit
        }
        END { if (!found) print "NaN" }' "$file"
}

# --- RDMA counters ---------------------------------------------------------

RDMA_PORTS=()        # sysfs port dirs, e.g. /sys/class/infiniband/mlx5_0/ports/1
RDMA_SOURCE="estimate"

discover_rdma_ports() {
    local p nd=""
    if [[ -n "$RDMA_DEV" ]]; then
        RDMA_PORTS=("/sys/class/infiniband/$RDMA_DEV/ports/$RDMA_PORT")
    else
        # RoCE: the port whose netdev carries the route to the memory server
        nd=$(ip -o route get "$MEM_SERVER_IP" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p')
        if [[ -n "$nd" ]]; then
            for p in /sys/class/infiniband/*/ports/*; do
                [[ "$(cat "$p/gid_attrs/ndevs/0" 2>/dev/null)" == "$nd" ]] && RDMA_PORTS+=("$p")
            done
        fi
        # InfiniBand link layer, or no route: every ACTIVE port
        if [[ ${#RDMA_PORTS[@]} -eq 0 ]]; then
            for p in /sys/class/infiniband/*/ports/*; do
                grep -q ACTIVE "$p/state" 2>/dev/null && RDMA_PORTS+=("$p")
            done
        fi
    fi
    local ok=()
    for p in ${RDMA_PORTS[@]+"${RDMA_PORTS[@]}"}; do
        if [[ -r "$p/counters/port_xmit_data" && -r "$p/counters/port_rcv_data" ]] \
            && read -r _ 2>/dev/null < "$p/counters/port_xmit_data"; then
            ok+=("$p")
        else
            echo "WARNING: RDMA counters not readable in $p" >&2
        fi
    done
    RDMA_PORTS=(${ok[@]+"${ok[@]}"})
    if [[ ${#RDMA_PORTS[@]} -gt 0 ]]; then
        RDMA_SOURCE="link"
        echo "RDMA link counters: ${RDMA_PORTS[*]} (netdev to $MEM_SERVER_IP: ${nd:-n/a})"
    else
        echo "WARNING: no readable RDMA port counters: RDMA traffic will only be estimated from /proc/vmstat"
    fi
}

# Prints "tx_bytes,rx_bytes" summed over RDMA_PORTS (counters are in 4-byte words).
read_rdma_bytes() {
    local p tx=0 rx=0 v
    for p in ${RDMA_PORTS[@]+"${RDMA_PORTS[@]}"}; do
        read -r v < "$p/counters/port_xmit_data"; tx=$((tx + v))
        read -r v < "$p/counters/port_rcv_data";  rx=$((rx + v))
    done
    echo "$((tx * 4)),$((rx * 4))"
}

RDMA_SAMPLER_PID=""

# Each line: time before and after the counter read, then the counters. Reading port_*_data is a
# firmware query on mlx5 and can take tens of ms under load, so one timestamp is not enough:
# rdma_peaks uses the midpoint. ("." even in a "," locale.)
rdma_sampler_loop() {
    local out="$1" t0 v
    echo "t_start_s,t_end_s,tx_bytes,rx_bytes" > "$out"
    while :; do
        t0="${EPOCHREALTIME/[^0-9]/.}"
        v="$(read_rdma_bytes)"
        echo "${t0},${EPOCHREALTIME/[^0-9]/.},${v}" >> "$out"
        sleep "$RDMA_SAMPLE_S"
    done
}

start_rdma_sampler() {
    [[ "$RDMA_SOURCE" == "link" && "$RDMA_SAMPLE_S" != "0" ]] || return 0
    rdma_sampler_loop "$1" &
    RDMA_SAMPLER_PID=$!
    [[ -n "$HELPER_CPUS" ]] || return 0   # no free CPU: warned at startup
    taskset -pc "$HELPER_CPUS" "$RDMA_SAMPLER_PID" >/dev/null 2>&1 \
        || echo "WARNING: could not pin the RDMA sampler to CPUs $HELPER_CPUS" >&2
}

stop_rdma_sampler() {
    [[ -n "$RDMA_SAMPLER_PID" ]] || return 0
    kill "$RDMA_SAMPLER_PID" 2>/dev/null || true
    wait "$RDMA_SAMPLER_PID" 2>/dev/null || true
    RDMA_SAMPLER_PID=""
}

# Peak tx / rx bandwidth (Gb/s) over windows of at least RDMA_PEAK_WINDOW_S: prints "tx,rx".
# Consecutive 0.1 s samples alone are too noisy: the read time jitters and the NIC refreshes these
# counters in steps, which gave impossible values (123 Gb/s on a 100 Gb link). Sample times are the
# midpoint of each read. Windows are cut back to back; a run shorter than one window gives NaN.
rdma_peaks() {
    local f="$1"
    [[ -s "$f" ]] || { echo "NaN,NaN"; return; }
    awk -F, -v w="$RDMA_PEAK_WINDOW_S" '
        NR == 1 { next }
        { t = ($1 + $2) / 2 }
        !started { t0 = t; tx0 = $3; rx0 = $4; started = 1; next }
        t - t0 >= w { dt = t - t0
                      a = ($3 - tx0) * 8 / dt / 1e9; b = ($4 - rx0) * 8 / dt / 1e9
                      if (a > mt) mt = a; if (b > mr) mr = b; n++
                      t0 = t; tx0 = $3; rx0 = $4 }
        END { if (n) printf "%.3f,%.3f\n", mt, mr; else print "NaN,NaN" }' "$f"
}

# --- swap counters (for the estimate) --------------------------------------

VMSTAT_KEYS="pswpin pswpout thp_swpin thp_swpin_fallback thp_swpout thp_swpout_fallback"

# Prints the VMSTAT_KEYS values, space separated, in that order.
read_vmstat_swap() {
    awk -v keys="$VMSTAT_KEYS" '
        BEGIN { n = split(keys, k, " ") }
        { v[$1] = $2 }
        END { for (i = 1; i <= n; i++) printf "%s%s", (k[i] in v ? v[k[i]] : 0), (i < n ? " " : "\n") }' /proc/vmstat
}

# Extra counters for the huge-page columns (appended after the original columns).
THP_VMSTAT_KEYS="thp_fault_alloc thp_fault_fallback thp_collapse_alloc thp_collapse_alloc_failed thp_split_pmd thp_split_page thp_deferred_split_page thp_swpin_clean"

read_vmstat_thp() {
    awk -v keys="$THP_VMSTAT_KEYS" '
        BEGIN { n = split(keys, k, " ") }
        { v[$1] = $2 }
        END { for (i = 1; i <= n; i++) printf "%s%s", (k[i] in v ? v[k[i]] : 0), (i < n ? " " : "\n") }' /proc/vmstat
}

# Counters of hermit-thp-swapin-debug.patch, recorded only on a kernel built with it (extra
# columns at the end of summary.csv): why a THP swap-in was not tried (skip_*) or fell back
# (fb_*), and the microseconds spent in the memcg charge, the 2 MB read, waiting for and holding
# mmap_write_lock.
DEBUG_VMSTAT_KEYS=""
grep -q '^thp_swpin_skip_excl ' /proc/vmstat &&
    DEBUG_VMSTAT_KEYS="thp_swpin_skip_ptes thp_swpin_skip_excl thp_swpin_fb_alloc thp_swpin_fb_charge thp_swpin_fb_io thp_swpin_fb_vma thp_swpin_fb_pmd thp_swpin_fb_recheck thp_swpin_charge_us thp_swpin_read_us thp_swpin_lockwait_us thp_swpin_locked_us"

read_vmstat_debug() {
    [[ -n "$DEBUG_VMSTAT_KEYS" ]] || { echo; return; }
    awk -v keys="$DEBUG_VMSTAT_KEYS" '
        BEGIN { n = split(keys, k, " ") }
        { v[$1] = $2 }
        END { for (i = 1; i <= n; i++) printf "%s%s", (k[i] in v ? v[k[i]] : 0), (i < n ? " " : "\n") }' /proc/vmstat
}

# "pages_collapsed full_scans" of khugepaged
read_khuge() {
    echo "$(cat "$KHUGE_DIR/pages_collapsed" 2>/dev/null || echo 0) $(cat "$KHUGE_DIR/full_scans" 2>/dev/null || echo 0)"
}

# "anon anon_thp swap" bytes of the cgroup
read_cg_mem() {
    echo "$(awk '$1 == "anon" {a = $2} $1 == "anon_thp" {t = $2} END {print a + 0, t + 0}' "$CGROUP/memory.stat") $(cat "$CGROUP/memory.swap.current" 2>/dev/null || echo 0)"
}

THP_SAMPLER_PID=""

thp_sampler_loop() {
    local out="$1"
    echo "t_s,anon_bytes,anon_thp_bytes,swap_bytes,pages_collapsed,thp_swpin,thp_swpin_fallback,thp_swpin_clean,thp_split_pmd,cg_thp_collapse_alloc,cg_thp_fault_alloc" > "$out"
    while :; do
        {
            echo "t ${EPOCHREALTIME/[^0-9]/.}"
            echo "swap $(cat "$CGROUP/memory.swap.current" 2>/dev/null || echo 0)"
            echo "pages_collapsed $(cat "$KHUGE_DIR/pages_collapsed" 2>/dev/null || echo 0)"
            sed 's/^/cg_/' "$CGROUP/memory.stat"
            cat /proc/vmstat
        } | awk '{ v[$1] = $2 }
            END { printf "%s,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d\n", v["t"], v["cg_anon"], v["cg_anon_thp"], v["swap"],
                  v["pages_collapsed"], v["thp_swpin"], v["thp_swpin_fallback"], v["thp_swpin_clean"],
                  v["thp_split_pmd"], v["cg_thp_collapse_alloc"], v["cg_thp_fault_alloc"] }' >> "$out"
        sleep "$THP_SAMPLE_S"
    done
}

start_thp_sampler() {
    [[ "$THP_SAMPLE_S" != "0" ]] || return 0
    thp_sampler_loop "$1" &
    THP_SAMPLER_PID=$!
    [[ -n "$HELPER_CPUS" ]] || return 0
    taskset -pc "$HELPER_CPUS" "$THP_SAMPLER_PID" >/dev/null 2>&1 || true
}

stop_thp_sampler() {
    [[ -n "$THP_SAMPLER_PID" ]] || return 0
    kill "$THP_SAMPLER_PID" 2>/dev/null || true
    wait "$THP_SAMPLER_PID" 2>/dev/null || true
    THP_SAMPLER_PID=""
}

# "min max mean" of anon_thp_bytes in a sampler file
thp_stats() {
    [[ -s "$1" ]] || { echo "NaN NaN NaN"; return; }
    awk -F, 'NR > 1 { v = $3; if (n == 0 || v < mn) mn = v; if (v > mx) mx = v; s += v; n++ }
             END { if (n) printf "%d %d %.0f\n", mn, mx, s / n; else print "NaN NaN NaN" }' "$1"
}

set_sysfs() {   # set_sysfs <file> <value>: write, read back, die if it did not stick
    local f="$1" want="$2" got
    [[ -e "$f" ]] || die "$f does not exist (patch missing from this kernel, or not root?)"
    echo "$want" > "$f" || die "could not write '$want' to $f"
    got="$(cat "$f")"
    [[ "$got" == "$want" ]] || die "$f reads '$got' after writing '$want'"
}

apply_config() {
    case "$THP_SWAPIN" in
        1) set_sysfs "$HMT_DIR/speculative_lock" N; set_sysfs "$HMT_DIR/thp_swapin" Y ;;
        0) set_sysfs "$HMT_DIR/thp_swapin" N ;;
        "") ;;
        *) die "THP_SWAPIN must be 1, 0 or empty" ;;
    esac
    case "$KEEP_SWAP" in
        1) set_sysfs "$HMT_DIR/thp_swapin_keep_swap" Y ;;
        0) [[ ! -e "$HMT_DIR/thp_swapin_keep_swap" ]] || set_sysfs "$HMT_DIR/thp_swapin_keep_swap" N ;;
        "") ;;
        *) die "KEEP_SWAP must be 1, 0 or empty" ;;
    esac
    if [[ "$KEEP_SWAP" == "1" && "$(cat "$HMT_DIR/thp_swapin")" != "Y" ]]; then
        echo "WARNING: KEEP_SWAP=1 without thp_swapin=Y does nothing"
    fi
    case "$KHUGEPAGED" in
        1) set_sysfs "$KHUGE_DIR/pages_to_scan" "$KHUGE_PAGES"
           set_sysfs "$KHUGE_DIR/max_ptes_swap" "$KHUGE_MAX_PTES_SWAP"
           set_sysfs "$KHUGE_DIR/defrag" "$KHUGE_DEFRAG"
           set_sysfs "$KHUGE_DIR/scan_sleep_millisecs" "$KHUGE_SLEEP_MS" ;;   # last: wakes khugepaged
        0) set_sysfs "$KHUGE_DIR/max_ptes_swap" 0
           set_sysfs "$KHUGE_DIR/defrag" 0
           set_sysfs "$KHUGE_DIR/scan_sleep_millisecs" 604800000 ;;
        "") ;;
        *) die "KHUGEPAGED must be 1, 0 or empty" ;;
    esac
}

# ------------------------------------------------------------
# System Pre-checks
# ------------------------------------------------------------

require_root

[[ -d "$CGROUP" ]] || die "Cgroup does not exist: $CGROUP"
[[ -x "$BIN" ]]    || die "${KERNEL_UC} executable not found or not executable: $BIN"
[[ -f /sys/kernel/mm/transparent_hugepage/enabled ]] || die "THP sysfs interface not found"
[[ -f "$CGROUP/memory.max" ]]  || die "cgroup v2 memory.max not available"
[[ -f "$CGROUP/memory.high" ]] || die "cgroup v2 memory.high not available"

command -v taskset >/dev/null || die "taskset not found"
command -v python3 >/dev/null || die "python3 not found"
grep -q '^ *TLB:' /proc/interrupts || die "No TLB row in /proc/interrupts"
if [[ "$PERF" == "1" ]]; then
    command -v perf >/dev/null || die "perf not found (or run with PERF=0)"
    [[ -r /sys/kernel/tracing/events/tlb/tlb_flush/id || -r /sys/kernel/debug/tracing/events/tlb/tlb_flush/id ]] \
        || die "tlb:tlb_flush tracepoint not readable (need root/tracefs, or run with PERF=0)"
    # Fail now, not after the graph build, if this CPU/kernel rejects an event.
    PERF_TEST="$(perf stat -a -x, -e "$PERF_EVENTS" -- sleep 0.2 2>&1 >/dev/null)" \
        || die "perf stat rejected the events ($CPU_VENDOR): $PERF_TEST"
    if grep -q '<not supported>' <<<"$PERF_TEST"; then
        die "perf event not supported on this CPU ($CPU_VENDOR), set PERF_EVENTS or PERF=0:
$PERF_TEST"
    fi
fi

# Benchmark CPUs: taskset is silently intersected with the cgroup's cpuset, so
# CPUs outside it would leave several OpenMP threads sharing one CPU.
CG_CPUS_FILE="$CGROUP/cpuset.cpus.effective"
[[ -r "$CG_CPUS_FILE" ]] || CG_CPUS_FILE="/sys/fs/cgroup/cpuset.cpus.effective"
if [[ -r "$CG_CPUS_FILE" ]]; then
    MISSING_CPUS="$(comm -23 <(expand_cpus "$CPUSET" | sort) <(expand_cpus "$(cat "$CG_CPUS_FILE")" | sort) | sort -n | paste -sd,)"
    [[ -z "$MISSING_CPUS" ]] || die "CPUs $MISSING_CPUS of CPUSET=$CPUSET are not in $CG_CPUS_FILE ($(cat "$CG_CPUS_FILE")).
       Widen the cgroup first, e.g. echo $CPUSET > $CGROUP/cpuset.cpus (see bash/setup-cgroup.sh)."
else
    echo "WARNING: cannot read the cgroup's cpuset, not checking CPUSET=$CPUSET against it"
fi
NSET=$(expand_cpus "$CPUSET" | wc -l)
(( NSET >= THREADS )) || echo "WARNING: $THREADS threads on $NSET CPUs (CPUSET=$CPUSET): threads will share CPUs"
[[ -n "$HELPER_CPUS" ]] || echo "WARNING: the benchmark uses every CPU: RDMA sampler and perf will run on benchmark CPUs"
echo "Threads: $THREADS on CPUs $CPUSET | helper CPUs: ${HELPER_CPUS:-none}"

echo "CPU vendor: $CPU_VENDOR | perf events: $([[ "$PERF" == "1" ]] && echo "$PERF_EVENTS" || echo off)"
discover_rdma_ports

# ------------------------------------------------------------
# Apply THP Setting (Set once at startup, never touched again)
# ------------------------------------------------------------

echo "$THP_MODE" > /sys/kernel/mm/transparent_hugepage/enabled
ACTUAL_THP=$(cat /sys/kernel/mm/transparent_hugepage/enabled)
echo "Configured THP mode: $ACTUAL_THP"
apply_config

# Record the machine state so each result set says how it was produced
"$REPO_ROOT/bash/print-state.sh" | tee "$RESULTS_DIR/flags.txt"
{
    printf '%-20s %s\n' "cpu_vendor:" "$CPU_VENDOR ($(awk -F': *' '/^model name/ {print $2; exit}' /proc/cpuinfo))"
    printf '%-20s %s\n' "perf_events:" "$([[ "$PERF" == "1" ]] && echo "$PERF_EVENTS" || echo off)"
    printf '%-20s %s\n' "rdma_counters:" "${RDMA_PORTS[*]:-none (estimate only)}"
    printf '%-20s %s\n' "threads:" "$THREADS on CPUs $CPUSET (helper CPUs: ${HELPER_CPUS:-none})"
    printf '%-20s %s\n' "config:" "${LABEL:-none} (THP_SWAPIN=${THP_SWAPIN:-asis} KEEP_SWAP=${KEEP_SWAP:-asis} KHUGEPAGED=${KHUGEPAGED:-asis})"
    printf '%-20s %s\n' "workload:" "scale=$SCALE trials=$NUM_TRIALS limits=${PERCENTAGES[*]} reclaim=$RECLAIM fresh_process=$FRESH_PROCESS"
    printf '%-20s %s\n' "khugepaged:" "$(for f in scan_sleep_millisecs pages_to_scan max_ptes_swap max_ptes_none defrag; do printf '%s=%s ' "$f" "$(cat "$KHUGE_DIR/$f" 2>/dev/null)"; done)"
    printf '%-20s %s\n' "keep_swap:" "$(cat "$HMT_DIR/thp_swapin_keep_swap" 2>/dev/null || echo 'n/a (patch not in kernel)')"
} | tee -a "$RESULTS_DIR/flags.txt"
give_back "$(dirname "$RESULTS_DIR")"

# ------------------------------------------------------------
# Named Pipe (FIFO) Setup for IPC
# ------------------------------------------------------------

FIFO_IN="$(mktemp -u "/tmp/${KERNEL}_in.XXXXXX")"
FIFO_OUT="$(mktemp -u "/tmp/${KERNEL}_out.XXXXXX")"
mkfifo "$FIFO_IN" "$FIFO_OUT"

cleanup() {
    give_back "$(dirname "$RESULTS_DIR")" || true
    echo "Cleaning up processes and FIFOs..."
    if [[ -n "${RDMA_SAMPLER_PID:-}" ]]; then
        kill "$RDMA_SAMPLER_PID" 2>/dev/null || true
    fi
    if [[ -n "${THP_SAMPLER_PID:-}" ]]; then
        kill "$THP_SAMPLER_PID" 2>/dev/null || true
    fi
    if [[ -n "${PERF_PID:-}" ]]; then
        kill -9 "$PERF_PID" 2>/dev/null || true
        pkill -P "$PERF_PID" 2>/dev/null || true
    fi
    if [[ -n "${BIN_PID:-}" ]] && kill -0 "$BIN_PID" 2>/dev/null; then
        kill -9 "$BIN_PID" 2>/dev/null || true
    fi
    exec 3>&- 2>/dev/null || true
    exec 4<&- 2>/dev/null || true
    rm -f "$FIFO_IN" "$FIFO_OUT" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ------------------------------------------------------------
# Summary CSV Header Initialization
# ------------------------------------------------------------

SUMMARY_CSV="$RESULTS_DIR/summary.csv"
CSV_HEADER="run_number,thp,percent,limit_bytes,elapsed_sec,exit_code"
for ((t = 1; t <= NUM_TRIALS; t++)); do
    CSV_HEADER="${CSV_HEADER},trial_${t}"
done
CSV_HEADER="${CSV_HEADER},tlb_ipis,tlb_flush_events,dtlb_load_walks,dtlb_store_walks"
CSV_HEADER="${CSV_HEADER},cpu_vendor,dtlb_walks,dtlb_walks_4k,dtlb_walks_2m"
CSV_HEADER="${CSV_HEADER},rdma_source,rdma_tx_bytes,rdma_rx_bytes,rdma_avg_tx_gbps,rdma_avg_rx_gbps,rdma_peak_tx_gbps,rdma_peak_rx_gbps"
CSV_HEADER="${CSV_HEADER},pswpin,pswpout,thp_swpin,thp_swpin_fallback,thp_swpout,thp_swpout_fallback,est_swap_bytes,est_avg_gbps"
CSV_HEADER="${CSV_HEADER},reclaim_sec,reclaim_rdma_tx_bytes,reclaim_rdma_rx_bytes,reclaim_peak_tx_gbps,reclaim_est_swap_bytes"
CSV_HEADER="${CSV_HEADER},config,thp_swapin_flag,keep_swap_flag,khugepaged"
CSV_HEADER="${CSV_HEADER},$(tr ' ' ',' <<<"$THP_VMSTAT_KEYS"),khuge_pages_collapsed,khuge_full_scans"
CSV_HEADER="${CSV_HEADER},anon_start_bytes,anon_thp_start_bytes,swap_start_bytes,anon_end_bytes,anon_thp_end_bytes,swap_end_bytes"
CSV_HEADER="${CSV_HEADER},anon_thp_min_bytes,anon_thp_max_bytes,anon_thp_mean_bytes"
[[ -n "$DEBUG_VMSTAT_KEYS" ]] && CSV_HEADER="${CSV_HEADER},$(tr ' ' ',' <<<"$DEBUG_VMSTAT_KEYS")"
echo "$CSV_HEADER" > "$SUMMARY_CSV"

# ------------------------------------------------------------
# Reset & Reclaim Routine
# ------------------------------------------------------------

prepare_and_reclaim() {
    local limit_bytes="$1"

    if [[ "$RECLAIM" == "1" ]]; then
        sync

        echo "  [Reclaim] 2. Triggering deterministic swap-out (memory.high = 0)..."
        echo 0 > "$CGROUP/memory.high"

        # Poll until resident anonymous memory reaches zero, or the timeout. Do not stop
        # earlier (tried Dec 29: stop below 2 MiB): memory.stat anon counts only mapped
        # pages, so the swap-out is still in flight, and the thp-swapin configs (which
        # always sat out the timeout on Dec 24) then hit kernel BUG mm/rmap.c:1968 in
        # hermit_try_to_unmap within a second of the trial starting.
        local timeout=15
        local start_time
        start_time=$(date +%s)

        while true; do
            local anon
            anon=$(awk '/^anon / {print $2}' "$CGROUP/memory.stat" 2>/dev/null || echo 0)
            local cur
            cur=$(cat "$CGROUP/memory.current" 2>/dev/null || echo 0)

            if [[ "$anon" -eq 0 ]] || [[ "$cur" -eq 0 ]]; then
                echo "  [Reclaim] Swap-out complete. Resident anon: $anon bytes, current: $cur bytes."
                break
            fi

            local now
            now=$(date +%s)
            if (( now - start_time > timeout )); then
                echo "  [Reclaim] WARNING: Swap-out poll timed out (${timeout}s). Anon remaining: $anon bytes."
                break
            fi
            sleep 0.2
        done

        echo "  [Reclaim] 3. Evicting clean physical frames from SwapCached..."
        sync
        echo 3 > /proc/sys/vm/drop_caches
    fi

    echo "  [Reclaim] 4. Setting memory.max = ${limit_bytes} bytes and memory.high = max..."
    echo "$limit_bytes" > "$CGROUP/memory.max"
    echo "max" > "$CGROUP/memory.high"
}

# ------------------------------------------------------------
# Step 1: Start ${KERNEL_UC} with Unrestricted Memory to Build Graph
# ------------------------------------------------------------

print_separator
echo "STARTING ${KERNEL_UC} & BUILDING GRAPH"
print_separator

# start_benchmark: launch it, build the graph, return once it waits for its first newline.
start_benchmark() {
    # Set cgroup to unlimited for the build phase
    echo "max" > "$CGROUP/memory.max"
    echo "max" > "$CGROUP/memory.high"

    # FRESH_PROCESS=1: two repeats, so the process is still alive (waiting for the second newline)
    # when the end-of-run memory counters are read; stop_benchmark then ends it.
    local repeats="$NUM_REPEATS"
    [[ "$FRESH_PROCESS" == "1" ]] && repeats=2
    echo "Command: OMP_NUM_THREADS=$THREADS taskset -c $CPUSET $BIN -u $SCALE -n $NUM_TRIALS -R $repeats"

    # Launch the kernel backgrounded inside the cgroup, attached to FIFOs
    /bin/bash -c "echo \$\$ > $CGROUP/cgroup.procs && exec env OMP_NUM_THREADS=$THREADS taskset -c $CPUSET $BIN -u $SCALE -n $NUM_TRIALS -R $repeats" < "$FIFO_IN" > "$FIFO_OUT" 2>&1 &
    BIN_PID=$!

    # Open file descriptors to keep the pipes open
    exec 3> "$FIFO_IN"
    exec 4< "$FIFO_OUT"

    echo "Building graph... waiting for initial prompt..."
    local got=0 line
    while IFS= read -t "$BUILD_TIMEOUT" -r line <&4; do
        echo "$line" | tee -a "$BUILD_LOG"
        if [[ "$line" =~ "Waiting for input" ]]; then
            echo "Graph construction complete. ${KERNEL_UC} is paused."
            got=1
            break
        fi
    done
    [[ "$got" == "1" ]] || die "No 'Waiting for input' from ${KERNEL_UC} after graph build (exited or timed out)."
}

# FRESH_PROCESS=1: end the benchmark after its limit; its memory and swap slots are freed on exit.
stop_benchmark() {
    kill "$BIN_PID" 2>/dev/null || true
    wait "$BIN_PID" 2>/dev/null || true
    BIN_PID=""
    exec 3>&-
    exec 4<&-
}

BUILD_LOG="$RESULTS_DIR/graph_build.log"
start_benchmark

# ------------------------------------------------------------
# Step 2: Run Experiments for each Memory Percentage
# ------------------------------------------------------------

RUN_NUMBER=0

for PCT in "${PERCENTAGES[@]}"; do
    RUN_NUMBER=$((RUN_NUMBER + 1))
    LIMIT_BYTES=$(( BASE_MAX_BYTES * PCT / 100 ))
    RUN_LOG="$RESULTS_DIR/run_${RUN_NUMBER}_${PCT}pct.log"

    [[ "$FRESH_PROCESS" == "1" && $RUN_NUMBER -gt 1 ]] && start_benchmark

    print_separator
    echo "RUN $RUN_NUMBER / $NUM_REPEATS (${PCT}% RAM = ${LIMIT_BYTES} bytes)"
    print_separator

    {
        echo "============================================================"
        echo "Run: $RUN_NUMBER | THP: $THP_MODE | Percent: ${PCT}% | Limit: ${LIMIT_BYTES} bytes"
        echo "Date: $(date)"
        echo "============================================================"
    } | tee "$RUN_LOG"

    # 1. Reset / Prepare Run
    # Reclaim window: forced swap-out (RECLAIM=1) plus the swap-out that lowering
    # memory.max itself triggers. Measured apart from the run.
    RECLAIM_SAMPLES="$RESULTS_DIR/rdma_reclaim_${RUN_NUMBER}_${PCT}pct.csv"
    read -ra RVM_BEFORE <<<"$(read_vmstat_swap)"
    RRDMA_BEFORE="$(read_rdma_bytes)"
    RSTART_NS=$(date +%s%N)
    start_rdma_sampler "$RECLAIM_SAMPLES"
    prepare_and_reclaim "$LIMIT_BYTES" | tee -a "$RUN_LOG"
    stop_rdma_sampler
    RECLAIM_SEC=$(awk -v n="$(( $(date +%s%N) - RSTART_NS ))" 'BEGIN { printf "%.3f", n / 1e9 }')
    RRDMA_AFTER="$(read_rdma_bytes)"
    read -ra RVM_AFTER <<<"$(read_vmstat_swap)"
    # VMSTAT_KEYS order: pswpin pswpout ...
    R_EST_BYTES=$(( (RVM_AFTER[0] - RVM_BEFORE[0] + RVM_AFTER[1] - RVM_BEFORE[1]) * 4096 ))
    if [[ "$RDMA_SOURCE" == "link" ]]; then
        R_TX=$(( ${RRDMA_AFTER%,*} - ${RRDMA_BEFORE%,*} ))
        R_RX=$(( ${RRDMA_AFTER#*,} - ${RRDMA_BEFORE#*,} ))
        IFS=, read -r R_PEAK_TX _ < <(rdma_peaks "$RECLAIM_SAMPLES")
    else
        R_TX="NaN"; R_RX="NaN"; R_PEAK_TX="NaN"
    fi
    echo "Reclaim: ${RECLAIM_SEC} s | RDMA ($RDMA_SOURCE) tx=${R_TX} B rx=${R_RX} B peak tx=${R_PEAK_TX} Gb/s | est swap ${R_EST_BYTES} B" \
        | tee -a "$RUN_LOG"

    echo "Resetting Hermit stats..." | tee -a "$RUN_LOG"
    reset_hermit_stats

    echo "Cgroup events BEFORE run:" | tee -a "$RUN_LOG"
    get_cgroup_events | tee -a "$RUN_LOG"

    # 2. Trigger run
    echo "Sending newline to trigger ${KERNEL_UC} execution..."
    PERF_CSV="$RESULTS_DIR/perf_run_${RUN_NUMBER}_${PCT}pct.csv"
    RDMA_SAMPLES="$RESULTS_DIR/rdma_run_${RUN_NUMBER}_${PCT}pct.csv"
    mapfile -t TLB_BEFORE < <(read_tlb_ipis)
    read -ra VM_BEFORE <<<"$(read_vmstat_swap)"
    read -ra THPVM_BEFORE <<<"$(read_vmstat_thp)"
    read -ra DBG_BEFORE <<<"$(read_vmstat_debug)"
    read -ra KH_BEFORE <<<"$(read_khuge)"
    read -ra CG_START <<<"$(read_cg_mem)"
    THP_SAMPLES="$RESULTS_DIR/thp_run_${RUN_NUMBER}_${PCT}pct.csv"
    RDMA_BEFORE="$(read_rdma_bytes)"
    start_rdma_sampler "$RDMA_SAMPLES"
    start_thp_sampler "$THP_SAMPLES"
    start_perf "$PERF_CSV"
    START_NS=$(date +%s%N)
    echo "" >&3

    # 3. Read output and parse trial execution times
    declare -a TRIAL_TIMES=()
    EXIT_CODE=0

    GOT_PROMPT=0
    while IFS= read -t "$RUN_TIMEOUT" -r line <&4; do
        echo "$line" | tee -a "$RUN_LOG"

        if [[ "$line" =~ Trial[[:space:]]+Time:[[:space:]]*([0-9.]+) ]]; then
            TRIAL_TIMES+=("${BASH_REMATCH[1]}")
        fi

        if [[ "$line" =~ "Waiting for input" ]]; then
            GOT_PROMPT=1
            break
        fi
    done
    # GAPBS exits after its last repeat instead of prompting again.
    if [[ $RUN_NUMBER -eq $NUM_REPEATS && ${#TRIAL_TIMES[@]} -eq $NUM_TRIALS ]]; then
        GOT_PROMPT=1
    fi
    if [[ "$GOT_PROMPT" != "1" ]]; then
        echo "WARNING: no 'Waiting for input' from ${KERNEL_UC} (exited or ${RUN_TIMEOUT}s timeout)" | tee -a "$RUN_LOG"
        EXIT_CODE=1
    fi

    END_NS=$(date +%s%N)
    mapfile -t TLB_AFTER < <(read_tlb_ipis)
    RDMA_AFTER="$(read_rdma_bytes)"
    read -ra VM_AFTER <<<"$(read_vmstat_swap)"
    read -ra THPVM_AFTER <<<"$(read_vmstat_thp)"
    read -ra DBG_AFTER <<<"$(read_vmstat_debug)"
    read -ra KH_AFTER <<<"$(read_khuge)"
    read -ra CG_END <<<"$(read_cg_mem)"
    stop_perf
    stop_rdma_sampler
    stop_thp_sampler
    THPVM_DELTA=()
    for ((k = 0; k < ${#THPVM_AFTER[@]}; k++)); do
        THPVM_DELTA+=($(( THPVM_AFTER[k] - ${THPVM_BEFORE[k]:-0} )))
    done
    DBG_DELTA=()
    for ((k = 0; k < ${#DBG_AFTER[@]}; k++)); do
        DBG_DELTA+=($(( DBG_AFTER[k] - ${DBG_BEFORE[k]:-0} )))
    done
    KH_COLLAPSED=$(( KH_AFTER[0] - KH_BEFORE[0] )); KH_SCANS=$(( KH_AFTER[1] - KH_BEFORE[1] ))
    read -r THP_MIN THP_MAX THP_MEAN < <(thp_stats "$THP_SAMPLES")
    {
        echo "THP vmstat delta ($THP_VMSTAT_KEYS): ${THPVM_DELTA[*]}"
        echo "khugepaged: pages_collapsed +${KH_COLLAPSED}, full_scans +${KH_SCANS}"
        [[ -n "$DEBUG_VMSTAT_KEYS" ]] && echo "THP swap-in debug delta ($DEBUG_VMSTAT_KEYS): ${DBG_DELTA[*]}"
        echo "cgroup anon/anon_thp/swap bytes: start ${CG_START[*]} -> end ${CG_END[*]} | anon_thp min/max/mean ${THP_MIN}/${THP_MAX}/${THP_MEAN}"
    } | tee -a "$RUN_LOG"

    TLB_TOTAL=0
    TLB_PER_CPU=""
    for ((c = 0; c < ${#TLB_AFTER[@]}; c++)); do
        d=$(( TLB_AFTER[c] - ${TLB_BEFORE[c]:-0} ))
        TLB_TOTAL=$((TLB_TOTAL + d))
        TLB_PER_CPU="${TLB_PER_CPU}${d} "
    done

    TLB_FLUSH="NaN"; DTLB_LD="NaN"; DTLB_ST="NaN"
    DTLB_ALL="NaN"; DTLB_4K="NaN"; DTLB_2M="NaN"
    if [[ "$PERF" == "1" && -s "$PERF_CSV" ]]; then
        TLB_FLUSH=$(perf_value "$PERF_CSV" "tlb:tlb_flush")
        if [[ "$CPU_VENDOR" == "AuthenticAMD" ]]; then
            DTLB_ALL=$(perf_value "$PERF_CSV" "dtlb_walks")
            DTLB_4K=$(perf_value "$PERF_CSV" "dtlb_walks_4k")
            DTLB_2M=$(perf_value "$PERF_CSV" "dtlb_walks_2m")
        else
            DTLB_LD=$(perf_value "$PERF_CSV" "dtlb_load_misses.walk_completed")
            DTLB_ST=$(perf_value "$PERF_CSV" "dtlb_store_misses.walk_completed")
            if [[ "$DTLB_LD" == "NaN" ]]; then   # raw-code events (see DEFAULT_PERF_EVENTS)
                DTLB_LD=$(perf_value "$PERF_CSV" "dtlb_load_walks")
                DTLB_ST=$(perf_value "$PERF_CSV" "dtlb_store_walks")
                sum2() { awk -v a="$1" -v b="$2" 'BEGIN { if (a ~ /^[0-9]+$/ && b ~ /^[0-9]+$/) printf "%.0f\n", a + b; else print "NaN" }'; }
                DTLB_4K=$(sum2 "$(perf_value "$PERF_CSV" dtlb_load_walks_4k 2>/dev/null)" "$(perf_value "$PERF_CSV" dtlb_store_walks_4k 2>/dev/null)")
                DTLB_2M=$(sum2 "$(perf_value "$PERF_CSV" dtlb_load_walks_2m 2>/dev/null)" "$(perf_value "$PERF_CSV" dtlb_store_walks_2m 2>/dev/null)")
            fi
            DTLB_ALL=$(awk -v a="$DTLB_LD" -v b="$DTLB_ST" \
                'BEGIN { if (a ~ /^[0-9]+$/ && b ~ /^[0-9]+$/) printf "%.0f\n", a + b; else print "NaN" }')
        fi
    fi
    {
        echo "TLB shootdown IPIs (/proc/interrupts): total=$TLB_TOTAL per-cpu=[ ${TLB_PER_CPU}]"
        echo "perf: tlb_flush=$TLB_FLUSH dtlb_walks=$DTLB_ALL (load=$DTLB_LD store=$DTLB_ST 4k=$DTLB_4K 2m=$DTLB_2M)"
    } | tee -a "$RUN_LOG"

    ELAPSED_NS=$((END_NS - START_NS))
    ELAPSED_SEC=$(awk "BEGIN {printf \"%.6f\", $ELAPSED_NS / 1000000000}")

    # RDMA traffic over the run window
    VM_DELTA=()
    for ((k = 0; k < ${#VM_AFTER[@]}; k++)); do
        VM_DELTA+=($(( VM_AFTER[k] - ${VM_BEFORE[k]:-0} )))
    done
    # VMSTAT_KEYS order: pswpin pswpout ...; both count 4 KiB pages (a THP adds 512)
    EST_BYTES=$(( (VM_DELTA[0] + VM_DELTA[1]) * 4096 ))
    EST_GBPS=$(awk -v b="$EST_BYTES" -v t="$ELAPSED_SEC" 'BEGIN { printf "%.3f", (t > 0 ? b * 8 / t / 1e9 : 0) }')
    if [[ "$RDMA_SOURCE" == "link" ]]; then
        RDMA_TX=$(( ${RDMA_AFTER%,*} - ${RDMA_BEFORE%,*} ))
        RDMA_RX=$(( ${RDMA_AFTER#*,} - ${RDMA_BEFORE#*,} ))
        read -r RDMA_AVG_TX RDMA_AVG_RX < <(awk -v a="$RDMA_TX" -v b="$RDMA_RX" -v t="$ELAPSED_SEC" \
            'BEGIN { if (t > 0) printf "%.3f %.3f\n", a * 8 / t / 1e9, b * 8 / t / 1e9; else print "NaN NaN" }')
        IFS=, read -r RDMA_PEAK_TX RDMA_PEAK_RX < <(rdma_peaks "$RDMA_SAMPLES")
    else
        RDMA_TX="NaN"; RDMA_RX="NaN"; RDMA_AVG_TX="NaN"; RDMA_AVG_RX="NaN"
        RDMA_PEAK_TX="NaN"; RDMA_PEAK_RX="NaN"
    fi
    {
        echo "RDMA ($RDMA_SOURCE): tx=${RDMA_TX} B rx=${RDMA_RX} B | avg tx=${RDMA_AVG_TX} rx=${RDMA_AVG_RX} Gb/s | peak tx=${RDMA_PEAK_TX} rx=${RDMA_PEAK_RX} Gb/s"
        echo "vmstat delta ($VMSTAT_KEYS): ${VM_DELTA[*]}"
        echo "estimated swap traffic (pswpin+pswpout)*4KiB: ${EST_BYTES} B (${EST_GBPS} Gb/s avg)"
        # (RDMA_TX is "NaN" without link counters: only do arithmetic on it inside this branch)
        if [[ "$RDMA_SOURCE" == "link" ]] && (( EST_BYTES > 64 * 1024 * 1024 )); then
            if (( RDMA_TX + RDMA_RX < EST_BYTES / 10 )); then
                echo "WARNING: link counters saw <10% of the swap traffic: wrong port, or swap is not on RDMA (DRAM_BLK?)"
            fi
        fi
    } | tee -a "$RUN_LOG"

    # Check if process died unexpectedly
    if ! kill -0 "$BIN_PID" 2>/dev/null && [[ $RUN_NUMBER -lt $NUM_REPEATS ]]; then
        echo "WARNING: ${KERNEL_UC} process died prematurely!" | tee -a "$RUN_LOG"
        EXIT_CODE=1
    fi

    # 4. Collect post-run stats
    echo | tee -a "$RUN_LOG"
    echo "Cgroup memory.current AFTER run:" | tee -a "$RUN_LOG"
    get_memory_current | tee -a "$RUN_LOG"

    echo "Cgroup memory.events AFTER run:" | tee -a "$RUN_LOG"
    get_cgroup_events | tee -a "$RUN_LOG"

    echo "Hermit stats AFTER run:" | tee -a "$RUN_LOG"
    get_hermit_stats | tee -a "$RUN_LOG"

    # 5. Write to Wide Summary CSV
    CSV_ROW="$RUN_NUMBER,$THP_MODE,${PCT}%,$LIMIT_BYTES,$ELAPSED_SEC,$EXIT_CODE"
    for ((t = 0; t < NUM_TRIALS; t++)); do
        TIME_VAL="${TRIAL_TIMES[t]:-NaN}"
        CSV_ROW="${CSV_ROW},${TIME_VAL}"
    done
    CSV_ROW="${CSV_ROW},${TLB_TOTAL},${TLB_FLUSH},${DTLB_LD},${DTLB_ST}"
    CSV_ROW="${CSV_ROW},${CPU_VENDOR},${DTLB_ALL},${DTLB_4K},${DTLB_2M}"
    CSV_ROW="${CSV_ROW},${RDMA_SOURCE},${RDMA_TX},${RDMA_RX},${RDMA_AVG_TX},${RDMA_AVG_RX},${RDMA_PEAK_TX},${RDMA_PEAK_RX}"
    CSV_ROW="${CSV_ROW},$(IFS=,; echo "${VM_DELTA[*]}"),${EST_BYTES},${EST_GBPS}"
    CSV_ROW="${CSV_ROW},${RECLAIM_SEC},${R_TX},${R_RX},${R_PEAK_TX},${R_EST_BYTES}"
    CSV_ROW="${CSV_ROW},${LABEL:-none},$(cat "$HMT_DIR/thp_swapin" 2>/dev/null || echo NaN),$(cat "$HMT_DIR/thp_swapin_keep_swap" 2>/dev/null || echo NaN),${KHUGEPAGED:-asis}"
    CSV_ROW="${CSV_ROW},$(IFS=,; echo "${THPVM_DELTA[*]}"),${KH_COLLAPSED},${KH_SCANS}"
    CSV_ROW="${CSV_ROW},${CG_START[0]},${CG_START[1]},${CG_START[2]},${CG_END[0]},${CG_END[1]},${CG_END[2]}"
    CSV_ROW="${CSV_ROW},${THP_MIN},${THP_MAX},${THP_MEAN}"
    [[ -n "$DEBUG_VMSTAT_KEYS" ]] && CSV_ROW="${CSV_ROW},$(IFS=,; echo "${DBG_DELTA[*]}")"
    echo "$CSV_ROW" >> "$SUMMARY_CSV"

    echo "Completed Run $RUN_NUMBER (${PCT}%). Recorded ${#TRIAL_TIMES[@]} trials."
    if [[ "$EXIT_CODE" != "0" ]]; then
        echo "Aborting: run $RUN_NUMBER failed, later runs would not be valid." >&2
        break
    fi
    [[ "$FRESH_PROCESS" == "1" ]] && stop_benchmark
    sleep 2
done

# Wait for the kernel to exit cleanly after final iteration
wait "$BIN_PID" 2>/dev/null || true

# ------------------------------------------------------------
# Final Summary
# ------------------------------------------------------------

print_separator
echo "ALL EXPERIMENTS COMPLETE"
print_separator
echo "Summary results ($SUMMARY_CSV):"
column -s, -t < "$SUMMARY_CSV"