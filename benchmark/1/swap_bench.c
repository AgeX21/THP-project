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

static void wait_for_signal(const char *phase_msg) {
    printf("[PID %d] %s (waiting for SIGUSR1)...\n", getpid(), phase_msg);
    fflush(stdout);
    
    // Atomically wait for SIGUSR1 without race conditions
    while (!g_signal_received) {
        sigsuspend(&g_orig_mask);
    }
    g_signal_received = 0;
}

int main(int argc, char **argv) {
    int use_thp = 0;
    int is_shared = 0;
    size_t size_mb = DEFAULT_SIZE_MB;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "thp") == 0) use_thp = 1;
        } else if (strcmp(argv[i], "--sharing") == 0 && i + 1 < argc) {
            if (strcmp(argv[++i], "shared") == 0) is_shared = 1;
        } else if (strcmp(argv[i], "--size-mb") == 0 && i + 1 < argc) {
            size_mb = strtoul(argv[++i], NULL, 10);
        }
    }

    size_t total_bytes = size_mb * 1024UL * 1024UL;

    // Block SIGUSR1 early so incoming signals are queued rather than lost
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

    // 3. Populate and dirty memory
    uint64_t t0 = get_time_ns();
    for (size_t i = 0; i < total_bytes; i += PAGE_SIZE) {
        buffer[i] = (char)(i & 0xFF);
    }
    uint64_t pop_time = get_time_ns() - t0;
    printf("[PID %d] Populated %zu MB (%s) in %.2f ms.\n",
           getpid(), size_mb, use_thp ? "2MB THP" : "4KB", pop_time / 1e6);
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

    // Handshake 1: Signal harness to attach tracing / trigger swap-out
    wait_for_signal("Memory primed. Ready for swap-out");

    // Handshake 2: Swap-out verified by harness. Ready for swap-in
    wait_for_signal("Swap-out verified. Ready for swap-in");

    // 5. Trigger Swap-In Path: Read across entire buffer
    t0 = get_time_ns();
    volatile char sink = 0;
    for (size_t i = 0; i < total_bytes; i += PAGE_SIZE) {
        sink += buffer[i];
    }
    uint64_t swapin_time = get_time_ns() - t0;
    printf("[PID %d] Swap-in completed in %.2f ms. (sink=%d)\n",
           getpid(), swapin_time / 1e6, sink);
    fflush(stdout);

    if (is_shared && child_pid > 0) {
        kill(child_pid, SIGKILL);
        waitpid(child_pid, NULL, 0);
    }

    munmap(raw_mmap, total_bytes + HPAGE_SIZE);
    return 0;
}