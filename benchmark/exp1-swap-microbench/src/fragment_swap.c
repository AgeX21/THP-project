#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/mman.h>
#include <string.h>

#define HPAGE_SIZE (2UL * 1024 * 1024)
#define PAGE_SIZE 4096UL

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s <size_in_mb>\n", argv[0]);
        exit(1);
    }
    size_t size_mb = strtoul(argv[1], NULL, 10);
    size_t total_bytes = size_mb * 1024UL * 1024UL;

    char *buf = mmap(NULL, total_bytes, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (buf == MAP_FAILED) {
        perror("mmap");
        exit(1);
    }
    madvise(buf, total_bytes, MADV_NOHUGEPAGE);

    // Dirty every page
    for (size_t i = 0; i < total_bytes; i += PAGE_SIZE) {
        buf[i] = 1;
    }
    printf("[Fragmenter PID %d] Buffer populated (%zu MB). Ready for swap-out.\n", getpid(), size_mb);
    fflush(stdout);

    // Wait until caller swaps this process out
    getchar();

    // Punch 1 hole every 2 MB across the entire allocation
    printf("[Fragmenter] Punching 4KB holes every 2MB to destroy clusters...\n");
    for (size_t i = 0; i < total_bytes; i += HPAGE_SIZE) {
        madvise(buf + i, PAGE_SIZE, MADV_DONTNEED);
    }
    printf("[Fragmenter] Swap space fragmented. Holding memory (press ENTER to release)...\n");
    fflush(stdout);

    getchar();
    munmap(buf, total_bytes);
    return 0;
}