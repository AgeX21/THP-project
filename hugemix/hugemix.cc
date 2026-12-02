// hugemix: LD_PRELOAD shim that gives a chosen share of a program's large
// C++ allocations 2MB pages and the rest 4KB pages.
//
// Every operator new() of >= HUGEMIX_MIN bytes (default 2MB) is served from a
// 2MB-aligned mmap. Each 2MB chunk gets MADV_HUGEPAGE or MADV_NOHUGEPAGE so the
// overall share of huge chunks tracks HUGE_PCT. Run with THP=madvise so that
// everything else (small allocations, malloc'd memory) stays regular.
//
//   HUGE_PCT=<0..100>             share of 2MB chunks that are huge (default 100)
//   HUGE_LAYOUT=interleave|contig interleave: spread evenly, counted across all
//                                 allocations (default)
//                                 contig: per allocation, first f% huge, rest 4KB
//   HUGEMIX_MIN=<bytes>           smallest allocation that is intercepted
//
// Build: g++ -O2 -shared -fPIC -o libhugemix.so hugemix.cc -pthread
#include <sys/mman.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <new>

namespace {
const size_t HP = 2UL << 20;

struct Ent { void *base; size_t len; };
const int MAXENT = 1 << 16;
Ent tab[MAXENT];   // keyed by user pointer, which equals base (aligned)
int nent = 0;
pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;

double pct = 100.0;
bool contig = false;
size_t minsz = HP;
bool inited = false;
uint64_t tot_chunks = 0, huge_chunks = 0, nalloc = 0;

void init() {
    if (inited) return;
    inited = true;
    if (const char *s = getenv("HUGE_PCT")) pct = atof(s);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    if (const char *s = getenv("HUGE_LAYOUT")) contig = !strcmp(s, "contig");
    if (const char *s = getenv("HUGEMIX_MIN")) minsz = strtoull(s, 0, 0);
}

void *arena_alloc(size_t n) {
    size_t len = (n + HP - 1) & ~(HP - 1);
    char *raw = (char *)mmap(0, len + HP, PROT_READ | PROT_WRITE,
                             MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw == MAP_FAILED) return 0;
    char *a = (char *)(((uintptr_t)raw + HP - 1) & ~(HP - 1));
    if (a > raw) munmap(raw, a - raw);
    char *end = raw + len + HP;
    if (end > a + len) munmap(a + len, end - (a + len));

    size_t nch = len / HP;
    int cur = -1;      // 1 = huge, 0 = regular
    size_t run = 0;
    auto flush = [&](size_t upto) {
        if (cur < 0 || upto == run) return;
        madvise(a + run * HP, (upto - run) * HP, cur ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    };
    pthread_mutex_lock(&mu);
    nalloc++;
    for (size_t k = 0; k < nch; k++) {
        int huge;
        if (contig) {
            huge = (double)k < pct / 100.0 * nch;
        } else {
            tot_chunks++;
            uint64_t want = (uint64_t)(tot_chunks * pct / 100.0 + 1e-9);
            huge = want > huge_chunks;
        }
        if (huge) huge_chunks++;
        if (contig) tot_chunks++;
        if (huge != cur) { flush(k); cur = huge; run = k; }
    }
    pthread_mutex_unlock(&mu);
    flush(nch);

    pthread_mutex_lock(&mu);
    if (nent < MAXENT) { tab[nent].base = a; tab[nent].len = len; nent++; }
    pthread_mutex_unlock(&mu);
    return a;
}

bool arena_free(void *p) {
    pthread_mutex_lock(&mu);
    for (int i = nent - 1; i >= 0; i--) {
        if (tab[i].base == p) {
            size_t len = tab[i].len;
            tab[i] = tab[--nent];
            pthread_mutex_unlock(&mu);
            munmap(p, len);
            return true;
        }
    }
    pthread_mutex_unlock(&mu);
    return false;
}

void *do_new(size_t n) {
    init();
    void *p = 0;
    if (n >= minsz) p = arena_alloc(n);
    if (!p) p = malloc(n ? n : 1);
    if (!p) throw std::bad_alloc();
    return p;
}

void do_delete(void *p) {
    if (!p) return;
    if (((uintptr_t)p & (HP - 1)) == 0 && arena_free(p)) return;
    free(p);
}

__attribute__((destructor)) void report() {
    if (nalloc)
        fprintf(stderr, "[hugemix] pct=%.1f layout=%s allocs=%lu chunks=%lu huge=%lu (%.1f%%)\n",
                pct, contig ? "contig" : "interleave", nalloc, tot_chunks,
                huge_chunks, tot_chunks ? 100.0 * huge_chunks / tot_chunks : 0.0);
}
}  // namespace

void *operator new(size_t n) { return do_new(n); }
void *operator new[](size_t n) { return do_new(n); }
void operator delete(void *p) noexcept { do_delete(p); }
void operator delete[](void *p) noexcept { do_delete(p); }
void operator delete(void *p, size_t) noexcept { do_delete(p); }
void operator delete[](void *p, size_t) noexcept { do_delete(p); }
