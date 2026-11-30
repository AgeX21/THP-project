#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <signal.h>
#include <fcntl.h>
#include <time.h>
#include <stdint.h>
#include <omp.h>

#define HPAGE_SIZE (2UL * 1024 * 1024)
#define DEFAULT_SIZE_MB 1024UL
#define PAGE_SIZE 4096UL

static volatile sig_atomic_t g_signal_received = 0;
static sigset_t g_blocked_mask, g_orig_mask;

static void sig_handler(int signum) {
    if (signum == SIGUSR1) {
        g_signal_received = 1;
    }
}

static inline uint64_t get_time_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static inline uint64_t xorshift64(uint64_t *state) {
    uint64_t x = *state;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    return *state = x;
}

static void wait_for_signal(const char *phase_msg) {
    printf("[PID %d] %s (waiting for SIGUSR1)...\n", getpid(), phase_msg);
    fflush(stdout);

    while (!g_signal_received) {
        sigsuspend(&g_orig_mask);
    }
    g_signal_received = 0;
}

int main(int argc, char **argv) {
    int use_thp = 0;
    int is_shared = 0;
    int is_random = 0;
    int is_read = 0;
    int num_threads = 1;
    size_t size_mb = DEFAULT_SIZE_MB;
    size_t wss_mb = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "thp") == 0) use_thp = 1;
        } else if (strcmp(argv[i], "--sharing") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "shared") == 0) is_shared = 1;
        } else if (strcmp(argv[i], "--size-mb") == 0 && i + 1 < argc) {
            size_mb = strtoul(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--wss-mb") == 0 && i + 1 < argc) {
            wss_mb = strtoul(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--threads") == 0 && i + 1 < argc) {
            num_threads = atoi(argv[++i]);
            if (num_threads < 1) num_threads = 1;
        } else if (strcmp(argv[i], "--pattern") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "random") == 0) is_random = 1;
        } else if (strcmp(argv[i], "--rw") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "read") == 0) is_read = 1;
        }
        
    }

    if (wss_mb == 0 || wss_mb > size_mb) {
        wss_mb = size_mb;
    }

    size_t total_bytes = size_mb * 1024UL * 1024UL;
    size_t wss_bytes = wss_mb * 1024UL * 1024UL;
    size_t total_pages = wss_bytes / PAGE_SIZE;

    // Generate page indices (linear or randomized)
    size_t *page_indices = (size_t *)malloc(total_pages * sizeof(size_t));
    if (!page_indices) {
        perror("malloc page_indices");
        exit(1);
    }
    for (size_t i = 0; i < total_pages; i++) {
        page_indices[i] = i;
    }

    if (is_random) {
        uint64_t rng = 0x123456789ABCDEFULL;
        for (size_t i = total_pages - 1; i > 0; i--) {
            size_t j = (size_t)(xorshift64(&rng) % (i + 1));
            size_t tmp = page_indices[i];
            page_indices[i] = page_indices[j];
            page_indices[j] = tmp;
        }
    }

    omp_set_num_threads(num_threads);

    sigemptyset(&g_blocked_mask);
    sigaddset(&g_blocked_mask, SIGUSR1);
    sigprocmask(SIG_BLOCK, &g_blocked_mask, &g_orig_mask);

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = sig_handler;
    sigaction(SIGUSR1, &sa, NULL);

    // 1. Allocate 2MB-aligned memory
    void *raw_mmap = mmap(NULL, total_bytes + HPAGE_SIZE, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw_mmap == MAP_FAILED) {
        perror("mmap");
        free(page_indices);
        exit(1);
    }
    uintptr_t addr = ((uintptr_t)raw_mmap + HPAGE_SIZE - 1) & ~(HPAGE_SIZE - 1);
    char *buffer = (char *)addr;

    // 2. Set Page Policy
    if (use_thp) {
        madvise(buffer, total_bytes, MADV_HUGEPAGE);
    } else {
        madvise(buffer, total_bytes, MADV_NOHUGEPAGE);
    }

    // 3. Parallel population
    uint64_t t0 = get_time_ns();
    uint32_t pop_sink = 0;  // unsigned: well-defined wraparound, matches swap-in sink
    #pragma omp parallel for reduction(+:pop_sink) schedule(static)
    for (size_t p = 0; p < total_pages; p++) {
        *(size_t *)&buffer[p * PAGE_SIZE] = p;
        pop_sink += (uint32_t)p;
    }
    uint64_t pop_time = get_time_ns() - t0;

    printf("[PID %d] Populated %zu MB (Alloc: %zu MB, WSS: %zu MB, %s, Threads: %d, Pattern: %s) in %.2f ms. (sink=%u)\n",
           getpid(), wss_mb, size_mb, wss_mb, use_thp ? "2MB THP" : "4KB",
           num_threads, is_random ? "random" : "linear", pop_time / 1e6, pop_sink);
    fflush(stdout);

    // 4. Handle shared memory mapping via fork()
    pid_t child_pid = 0;
    if (is_shared) {
        child_pid = fork();
        if (child_pid < 0) {
            perror("fork");
            exit(1);
        }
        if (child_pid == 0) {
            while (1) pause();
        }
        printf("[PID %d] Forked child PID %d for shared rmap.\n", getpid(), child_pid);
        fflush(stdout);
    }

    // Handshakes
    wait_for_signal("Memory primed. Ready for swap-out");
    wait_for_signal("Swap-out verified. Ready for swap-in");

    // 5. Parallel Swap-In
    uint32_t total_sink = 0;
    t0 = get_time_ns();
    if (is_read) {
        #pragma omp parallel for reduction(+:total_sink) schedule(static)
        for (size_t p = 0; p < total_pages; p++) {
            size_t pg = page_indices[p];
            size_t val = *(volatile size_t *)&buffer[pg * PAGE_SIZE];
            total_sink += (uint32_t)val;
            if (val != pg) {
                fprintf(stderr, "[PID %d] Data mismatch at page %zu: expected %zu, got %zu\n",
                        getpid(), pg, pg, val);
            }
        }
    } else {
        #pragma omp parallel for schedule(static)
        for (size_t p = 0; p < total_pages; p++) {
            *(volatile size_t *)&buffer[page_indices[p] * PAGE_SIZE] = page_indices[p];
        }
    }
    uint64_t swapin_time = get_time_ns() - t0;

    printf("[PID %d] Swap-in completed in %.2f ms. (sink=%u)\n",
           getpid(), swapin_time / 1e6, total_sink);
    fflush(stdout);

    if (is_shared && child_pid > 0) {
        kill(child_pid, SIGKILL);
        waitpid(child_pid, NULL, 0);
    }

    free(page_indices);
    munmap(raw_mmap, total_bytes + HPAGE_SIZE);
    return 0;
}