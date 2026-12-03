/*
 * tlb_bench - experiment 2: fault-in latency vs TLB efficiency.
 *
 * The buffer is cut into 2 MB regions. Each thread owns a disjoint slice of regions
 * (so two threads never fault the same THP) and repeats "visits":
 *
 *     pick a region (--order random: uniformly; cyclic: a fixed shuffled cycle)
 *     do --reuse R accesses in it, each to a random cache line of one of the
 *     region's first --subpages S 4 KB subpages (a fixed random subset of the 512)
 *
 * One access = read word 0 of the line (checked against the value written at
 * population: catches swap corruption) and increment word 1 (dirties the page, so
 * every eviction writes it back).
 *
 *   footprint sweep (TLB vs size): --order random --reuse 1 --subpages 512, no limit
 *   pressure sweep:                 --order random, cgroup memory.max below footprint
 *   reuse sweep (break-even):       --order cyclic, limit below the touched set, so
 *                                   every visit finds its region swapped out
 *
 * Phases: populate -> "READY" -> (--wait: SIGUSR1) -> warm-up -> measured phase.
 * The measured phase is bracketed by measure_begin()/measure_end() (uprobe targets
 * for bpftrace) and by "MEASURE_START"/"MEASURE_END" lines (vmstat snapshots).
 * Only the measured phase is counted: per-thread perf counters (user-only page-walk
 * cycles, cycles, instructions), getrusage(RUSAGE_THREAD) and a log-linear
 * histogram of "op" latencies (one op = --op K consecutive accesses).
 *
 * Output: "RESULT key=value" lines, parsed by harness/run-exp2.py.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/perf_event.h>
#include <omp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define HPAGE (2UL << 20)
#define PAGE 4096UL
#define LINE 64UL
#define SUBPAGES 512
#define LINES_PER_PAGE (PAGE / LINE)

/* ---------------------------------------------------------------- options */
static int use_thp, cyclic, threads = 1, wait_sig, counters = 1;
static size_t footprint_mb = 1024, reuse = 1, subpages = SUBPAGES, op_len = 16;
static double warmup_s = 2, duration_s = 10;
static uint64_t seed = 0x9E3779B97F4A7C15ULL;

/* Ice Lake-SP (Xeon Gold 6348) raw events: event | umask << 8 | cmask << 24.
 *   DTLB_LOAD_MISSES.WALK_ACTIVE   0x08/0x10 cmask 1   cycles with >= 1 load walk
 *   DTLB_STORE_MISSES.WALK_ACTIVE  0x49/0x10 cmask 1
 *   DTLB_LOAD_MISSES.WALK_COMPLETED  0x08/0x0e         completed walks, any size
 *   DTLB_STORE_MISSES.WALK_COMPLETED 0x49/0x0e
 * Override with --raw a,b,c,d (hex). `run-exp2.py validate` checks them against
 * perf's named events. */
static uint64_t raw_ev[4] = {0x01001008, 0x01001049, 0x0e08, 0x0e49};

enum { C_CYC_U, C_INS_U, C_CYC_ALL, C_LD_ACT, C_ST_ACT, C_LD_DONE, C_ST_DONE, C_MAJ, NC };
static const char *cname[NC] = {"cycles_u", "instr_u", "cycles_all", "walk_load_active",
                                "walk_store_active", "walk_load_done", "walk_store_done",
                                "majflt"};

/* ---------------------------------------------------------- op histogram */
/* log-linear: values < 64 ns exact, then 32 sub-buckets per power of two (~3%) */
#define HBUCKETS 1400
static inline int hidx(uint64_t v) {
    if (v < 64) return (int)v;
    int e = 63 - __builtin_clzll(v);
    int i = 64 + (e - 6) * 32 + (int)((v >> (e - 5)) & 31);
    return i < HBUCKETS ? i : HBUCKETS - 1;
}
static inline uint64_t hlow(int i) {
    if (i < 64) return (uint64_t)i;
    int e = (i - 64) / 32 + 6, s = (i - 64) % 32;
    return (1ULL << e) + ((uint64_t)s << (e - 5));
}

/* ------------------------------------------------------------- per thread */
struct tstate {
    uint64_t accesses, ops, visits, mismatch, wall_ns;
    uint64_t user_ns, sys_ns;
    uint64_t cnt[NC];
    int mux;                     /* 1 if any counter was multiplexed */
    int missing;                 /* counters that failed to open (bitmask) */
    uint64_t hist[HBUCKETS];
    char pad[64];
};

static volatile sig_atomic_t got_sig;
static sigset_t orig_mask;
static void on_sig(int s) { (void)s; got_sig = 1; }

static inline uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}
static inline uint64_t xs64(uint64_t *s) {
    uint64_t x = *s;
    x ^= x << 13; x ^= x >> 7; x ^= x << 17;
    return *s = x;
}
/* uniform in [0, n) without division */
static inline uint64_t below(uint64_t *s, uint64_t n) {
    return (uint64_t)(((unsigned __int128)xs64(s) * n) >> 64);
}

/* uprobe targets: bpftrace gates its probes on these */
__attribute__((noinline, used)) void measure_begin(void) { __asm__ volatile("" ::: "memory"); }
__attribute__((noinline, used)) void measure_end(void) { __asm__ volatile("" ::: "memory"); }

static int perf_open(uint32_t type, uint64_t config, int exclude_kernel) {
    struct perf_event_attr a;
    memset(&a, 0, sizeof(a));
    a.size = sizeof(a);
    a.type = type;
    a.config = config;
    a.disabled = 1;
    a.exclude_kernel = exclude_kernel;
    a.exclude_hv = 1;
    a.read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING;
    return (int)syscall(SYS_perf_event_open, &a, 0 /* this thread */, -1, -1, 0);
}

static void open_counters(int fd[NC], struct tstate *t) {
    for (int i = 0; i < NC; i++) fd[i] = -1;
    if (!counters) { t->missing = (1 << NC) - 1; return; }
    fd[C_CYC_U] = perf_open(PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES, 1);
    fd[C_INS_U] = perf_open(PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS, 1);
    fd[C_CYC_ALL] = perf_open(PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES, 0);
    for (int k = 0; k < 4; k++) fd[C_LD_ACT + k] = perf_open(PERF_TYPE_RAW, raw_ev[k], 1);
    fd[C_MAJ] = perf_open(PERF_TYPE_SOFTWARE, PERF_COUNT_SW_PAGE_FAULTS_MAJ, 0);
    for (int i = 0; i < NC; i++)
        if (fd[i] < 0) t->missing |= 1 << i;
}

static void read_counters(int fd[NC], struct tstate *t) {
    for (int i = 0; i < NC; i++) {
        if (fd[i] < 0) continue;
        uint64_t v[3] = {0, 0, 0};
        if (read(fd[i], v, sizeof(v)) == (ssize_t)sizeof(v)) {
            if (v[2] < v[1]) {           /* multiplexed: scale, and say so */
                t->mux = 1;
                v[0] = v[2] ? (uint64_t)((double)v[0] * v[1] / v[2]) : 0;
            }
            t->cnt[i] = v[0];
        } else {
            t->missing |= 1 << i;
        }
        close(fd[i]);
    }
}

static uint64_t tv_ns(struct timeval tv) {
    return (uint64_t)tv.tv_sec * 1000000000ULL + (uint64_t)tv.tv_usec * 1000ULL;
}

/* smaps_rollup of this process, kB */
static void rollup(long *rss, long *anon, long *huge) {
    *rss = *anon = *huge = -1;
    FILE *f = fopen("/proc/self/smaps_rollup", "r");
    if (!f) return;
    char line[256];
    long v;
    while (fgets(line, sizeof(line), f)) {
        if (sscanf(line, "Rss: %ld", &v) == 1) *rss = v;
        else if (sscanf(line, "Anonymous: %ld", &v) == 1) *anon = v;
        else if (sscanf(line, "AnonHugePages: %ld", &v) == 1) *huge = v;
    }
    fclose(f);
}

static void usage(const char *p) {
    fprintf(stderr,
            "usage: %s --mode 4k|thp --footprint-mb N [--threads T] [--order random|cyclic]\n"
            "          [--reuse R] [--subpages S] [--op K] [--warmup-s W] [--duration-s D]\n"
            "          [--seed X] [--wait] [--no-counters] [--raw ld_act,st_act,ld_done,st_done]\n",
            p);
    exit(2);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
#define ARG(name) (strcmp(a, name) == 0 && v && ++i)
        if (ARG("--mode")) use_thp = strcmp(v, "thp") == 0;
        else if (ARG("--footprint-mb")) footprint_mb = strtoul(v, NULL, 10);
        else if (ARG("--threads")) threads = atoi(v);
        else if (ARG("--order")) cyclic = strcmp(v, "cyclic") == 0;
        else if (ARG("--reuse")) reuse = strtoul(v, NULL, 10);
        else if (ARG("--subpages")) subpages = strtoul(v, NULL, 10);
        else if (ARG("--op")) op_len = strtoul(v, NULL, 10);
        else if (ARG("--warmup-s")) warmup_s = atof(v);
        else if (ARG("--duration-s")) duration_s = atof(v);
        else if (ARG("--seed")) seed = strtoull(v, NULL, 0);
        else if (ARG("--raw"))
            sscanf(v, "%lx,%lx,%lx,%lx", &raw_ev[0], &raw_ev[1], &raw_ev[2], &raw_ev[3]);
        else if (strcmp(a, "--wait") == 0) wait_sig = 1;
        else if (strcmp(a, "--no-counters") == 0) counters = 0;
        else usage(argv[0]);
#undef ARG
    }
    size_t nreg = footprint_mb * (1UL << 20) / HPAGE;
    if (threads < 1 || reuse < 1 || op_len < 1 || subpages < 1 || subpages > SUBPAGES ||
        nreg < (size_t)threads) {
        fprintf(stderr, "bad arguments (need footprint >= 2 MB x threads, 1 <= subpages <= 512)\n");
        usage(argv[0]);
    }
    size_t bytes = nreg * HPAGE;

    /* signals first, so a SIGUSR1 sent early is not lost */
    sigset_t block;
    sigemptyset(&block);
    sigaddset(&block, SIGUSR1);
    sigprocmask(SIG_BLOCK, &block, &orig_mask);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_sig;
    sigaction(SIGUSR1, &sa, NULL);

    char *raw = mmap(NULL, bytes + HPAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw == MAP_FAILED) { perror("mmap"); return 1; }
    char *buf = (char *)(((uintptr_t)raw + HPAGE - 1) & ~(HPAGE - 1));
    if (madvise(buf, bytes, use_thp ? MADV_HUGEPAGE : MADV_NOHUGEPAGE)) perror("madvise");

    /* the subset of subpages each region uses: the first S of one random permutation */
    uint16_t sub[SUBPAGES];
    uint64_t rs = seed ^ 0xA5A5A5A5ULL;
    for (int i = 0; i < SUBPAGES; i++) sub[i] = (uint16_t)i;
    for (int i = SUBPAGES - 1; i > 0; i--) {
        int j = (int)below(&rs, (uint64_t)i + 1);
        uint16_t t = sub[i]; sub[i] = sub[j]; sub[j] = t;
    }

    struct tstate *ts = aligned_alloc(64, sizeof(struct tstate) * (size_t)threads);
    if (!ts) { perror("alloc"); return 1; }
    memset(ts, 0, sizeof(struct tstate) * (size_t)threads);
    omp_set_num_threads(threads);

    /* populate: each thread first-touches its own regions; word 0 of every line = line index */
    uint64_t t0 = now_ns();
#pragma omp parallel
    {
        int id = omp_get_thread_num();
        size_t r0 = nreg * id / threads, r1 = nreg * (id + 1) / threads;
        for (size_t off = r0 * HPAGE; off < r1 * HPAGE; off += LINE) {
            uint64_t *w = (uint64_t *)(buf + off);
            w[0] = off / LINE;
            w[1] = 0;
        }
    }
    long rss, anon, huge;
    rollup(&rss, &anon, &huge);
    printf("READY pid=%d populate_ms=%.1f regions=%zu rss_kb=%ld anon_kb=%ld anon_huge_kb=%ld\n",
           getpid(), (now_ns() - t0) / 1e6, nreg, rss, anon, huge);
    fflush(stdout);

    if (wait_sig) {
        while (!got_sig) sigsuspend(&orig_mask);
    }

    uint64_t measure_start = 0, measure_stop = 0;
#pragma omp parallel
    {
        int id = omp_get_thread_num();
        struct tstate *t = &ts[id];
        size_t r0 = nreg * id / threads, r1 = nreg * (id + 1) / threads, mine = r1 - r0;
        uint64_t s = seed + 0x632BE59BD9B4E019ULL * (uint64_t)(id + 1);
        for (int k = 0; k < 8; k++) xs64(&s);

        /* cyclic order: a fixed shuffled cycle over this thread's regions */
        size_t *cycle = NULL, cpos = 0;
        if (cyclic) {
            cycle = malloc(mine * sizeof(size_t));
            for (size_t i = 0; i < mine; i++) cycle[i] = r0 + i;
            for (size_t i = mine - 1; i > 0; i--) {
                size_t j = below(&s, i + 1), x = cycle[i];
                cycle[i] = cycle[j]; cycle[j] = x;
            }
        }

        int fd[NC];
        open_counters(fd, t);
        struct rusage ru0, ru1;

        /* phase 0 = warm-up, phase 1 = measured */
        for (int phase = 0; phase < 2; phase++) {
#pragma omp barrier
#pragma omp single
            {
                if (phase == 1) {
                    printf("MEASURE_START\n");
                    fflush(stdout);
                    measure_begin();
                    measure_start = now_ns();
                }
            }
            /* implicit barrier after single: everybody starts together */
            uint64_t start = now_ns();
            uint64_t end = start + (uint64_t)((phase ? duration_s : warmup_s) * 1e9);
            if (phase == 1) {
                getrusage(RUSAGE_THREAD, &ru0);
                for (int i = 0; i < NC; i++)
                    if (fd[i] >= 0) ioctl(fd[i], PERF_EVENT_IOC_ENABLE, 0);
            }
            uint64_t acc = 0, ops = 0, visits = 0, bad = 0, sink = 0;
            uint64_t last = now_ns(), left_in_visit = 0, cnt_in_op = 0;
            char *region = NULL;
            for (;;) {
                if (left_in_visit == 0) {
                    size_t r = cyclic ? cycle[cpos++ % mine] : r0 + below(&s, mine);
                    region = buf + r * HPAGE;
                    left_in_visit = reuse;
                    visits++;
                }
                size_t sp = sub[below(&s, subpages)];
                size_t off = sp * PAGE + below(&s, LINES_PER_PAGE) * LINE;
                uint64_t *w = (uint64_t *)(region + off);
                uint64_t expect = (uint64_t)(region - buf + off) / LINE;
                uint64_t v = w[0];
                bad += v != expect;
                sink += v;
                w[1]++;
                acc++;
                left_in_visit--;
                if (++cnt_in_op == op_len) {
                    cnt_in_op = 0;
                    uint64_t now = now_ns();
                    if (phase) t->hist[hidx(now - last)]++;
                    ops++;
                    last = now;
                    if (now >= end) break;
                }
            }
            if (phase == 1) {
                for (int i = 0; i < NC; i++)
                    if (fd[i] >= 0) ioctl(fd[i], PERF_EVENT_IOC_DISABLE, 0);
                getrusage(RUSAGE_THREAD, &ru1);
                t->wall_ns = now_ns() - start;
                t->accesses = acc; t->ops = ops; t->visits = visits; t->mismatch = bad;
                t->user_ns = tv_ns(ru1.ru_utime) - tv_ns(ru0.ru_utime);
                t->sys_ns = tv_ns(ru1.ru_stime) - tv_ns(ru0.ru_stime);
            }
            if (sink == 42) fprintf(stderr, " ");   /* keep the reads */
        }
#pragma omp barrier
#pragma omp single
        {
            measure_stop = now_ns();
            measure_end();
            printf("MEASURE_END\n");
            fflush(stdout);
        }
        read_counters(fd, t);
        free(cycle);
    }

    rollup(&rss, &anon, &huge);

    /* aggregate */
    struct tstate tot;
    memset(&tot, 0, sizeof(tot));
    uint64_t wall_max = 0, wall_min = UINT64_MAX;
    for (int i = 0; i < threads; i++) {
        struct tstate *t = &ts[i];
        tot.accesses += t->accesses; tot.ops += t->ops; tot.visits += t->visits;
        tot.mismatch += t->mismatch; tot.user_ns += t->user_ns; tot.sys_ns += t->sys_ns;
        tot.mux |= t->mux; tot.missing |= t->missing;
        for (int c = 0; c < NC; c++) tot.cnt[c] += t->cnt[c];
        for (int b = 0; b < HBUCKETS; b++) tot.hist[b] += t->hist[b];
        if (t->wall_ns > wall_max) wall_max = t->wall_ns;
        if (t->wall_ns < wall_min) wall_min = t->wall_ns;
    }
    /* percentiles: midpoint of the bucket holding the rank */
    double pq[] = {0.5, 0.9, 0.99, 0.999};
    const char *pn[] = {"op_p50_ns", "op_p90_ns", "op_p99_ns", "op_p999_ns"};
    double pv[4] = {0}, mean = 0, maxv = 0;
    uint64_t n = 0;
    for (int b = 0; b < HBUCKETS; b++) n += tot.hist[b];
    for (int q = 0; q < 4; q++) {
        uint64_t rank = (uint64_t)(pq[q] * (double)n), c = 0;
        for (int b = 0; b < HBUCKETS; b++) {
            c += tot.hist[b];
            if (c > rank) { pv[q] = (hlow(b) + hlow(b + 1)) / 2.0; break; }
        }
    }
    for (int b = 0; b < HBUCKETS; b++)
        if (tot.hist[b]) {
            mean += tot.hist[b] * (hlow(b) + hlow(b + 1)) / 2.0;
            maxv = hlow(b + 1);
        }
    if (n) mean /= (double)n;

    printf("RESULT mode=%s order=%s threads=%d footprint_mb=%zu reuse=%zu subpages=%zu op=%zu\n",
           use_thp ? "thp" : "4k", cyclic ? "cyclic" : "random", threads, footprint_mb, reuse,
           subpages, op_len);
    printf("RESULT accesses=%lu ops=%lu visits=%lu mismatches=%lu\n", tot.accesses, tot.ops,
           tot.visits, tot.mismatch);
    printf("RESULT wall_ns=%lu thread_wall_min_ns=%lu thread_wall_max_ns=%lu user_ns=%lu sys_ns=%lu\n",
           measure_stop - measure_start, wall_min, wall_max, tot.user_ns, tot.sys_ns);
    printf("RESULT");
    for (int c = 0; c < NC; c++)
        if (tot.missing & (1 << c)) printf(" %s=nan", cname[c]);
        else printf(" %s=%lu", cname[c], tot.cnt[c]);
    printf(" counters_mux=%d counters_missing=%d\n", tot.mux, tot.missing);
    printf("RESULT");
    for (int q = 0; q < 4; q++) printf(" %s=%.0f", pn[q], pv[q]);
    printf(" op_mean_ns=%.1f op_max_ns=%.0f\n", mean, maxv);
    printf("RESULT end_rss_kb=%ld end_anon_kb=%ld end_anon_huge_kb=%ld\n", rss, anon, huge);
    printf("OPHIST");
    for (int b = 0; b < HBUCKETS; b++)
        if (tot.hist[b]) printf(" %lu:%lu", hlow(b), tot.hist[b]);
    printf("\n");
    fflush(stdout);

    if (tot.mismatch) fprintf(stderr, "DATA MISMATCH: %lu accesses read a wrong value\n", tot.mismatch);
    munmap(raw, bytes + HPAGE);
    return tot.mismatch ? 3 : 0;
}
