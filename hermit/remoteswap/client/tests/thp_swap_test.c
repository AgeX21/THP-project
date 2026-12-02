/*
 * thp_swap_test: does a THP survive a swap round trip without being split,
 * and does the data come back intact?
 *
 * Run on a Hermit host that has a block-device swap area active
 * (BACKEND=DRAM_BLK or RDMA_BLK, see ../script.sh), THP set to madvise or
 * always, and cgroup/CPU limits as you like:
 *
 *   gcc -O2 -o thp_swap_test thp_swap_test.c
 *   ./thp_swap_test [-m MiB] [-r rounds] [-s seed] [-p]
 *
 *   -m  size of the test region in MiB (default 64, multiple of 2)
 *   -r  number of swap-out / swap-in round trips (default 3)
 *   -s  seed for the random access order (default 1)
 *   -p  pause before each phase so you can inspect /proc/vmstat, perf, ...
 *
 * Each round:
 *   1. write a per-page pattern into the whole region (huge pages),
 *   2. MADV_PAGEOUT the region (reclaims PMD-mapped THPs whole),
 *   3. read every 4 KB page back in random order and verify the pattern.
 *
 * It prints the /proc/vmstat deltas that matter and exits non-zero if any
 * data mismatched. Whether the counters look right depends on the setup, so
 * those are reported (with the expected values), not asserted.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#ifndef MADV_PAGEOUT
#define MADV_PAGEOUT 21
#endif

#define PAGE 4096UL
#define HPAGE (2UL * 1024 * 1024)
#define PAGES_PER_HPAGE (HPAGE / PAGE)

static const char *const counters[] = {
	"thp_fault_alloc", "thp_split_pmd", "thp_swpout",
	"thp_swpout_fallback", "thp_swpin", "thp_swpin_fallback",
	"pswpout", "pswpin", "pgmajfault",
};
#define NCOUNTERS (sizeof(counters) / sizeof(counters[0]))

static int read_vmstat(uint64_t *out)
{
	char name[64];
	uint64_t val;
	FILE *f = fopen("/proc/vmstat", "r");

	if (!f) {
		perror("/proc/vmstat");
		return -1;
	}
	memset(out, 0, NCOUNTERS * sizeof(*out));
	while (fscanf(f, "%63s %" SCNu64, name, &val) == 2)
		for (size_t i = 0; i < NCOUNTERS; i++)
			if (!strcmp(name, counters[i]))
				out[i] = val;
	fclose(f);
	return 0;
}

static long status_kb(const char *key)
{
	char line[256];
	long v = -1;
	FILE *f = fopen("/proc/self/status", "r");

	if (!f)
		return -1;
	while (fgets(line, sizeof(line), f))
		if (!strncmp(line, key, strlen(key))) {
			v = strtol(line + strlen(key), NULL, 10);
			break;
		}
	fclose(f);
	return v;
}

static long smaps_rollup_kb(const char *key)
{
	char line[256];
	long v = -1;
	FILE *f = fopen("/proc/self/smaps_rollup", "r");

	if (!f)
		return -1;
	while (fgets(line, sizeof(line), f))
		if (!strncmp(line, key, strlen(key))) {
			v = strtol(line + strlen(key), NULL, 10);
			break;
		}
	fclose(f);
	return v;
}

/* every 8 bytes of page p holds a value derived from (p, word, round) */
static inline uint64_t pat(uint64_t page, uint64_t word, uint64_t round)
{
	uint64_t x = page * 0x9E3779B97F4A7C15ULL ^ word * 0xC2B2AE3D27D4EB4FULL ^
		     round * 0x165667B19E3779F9ULL;
	x ^= x >> 29;
	x *= 0xBF58476D1CE4E5B9ULL;
	return x ^ (x >> 32);
}

static void fill_page(uint64_t *p, uint64_t page, uint64_t round)
{
	for (size_t w = 0; w < PAGE / 8; w++)
		p[w] = pat(page, w, round);
}

static int check_page(const uint64_t *p, uint64_t page, uint64_t round)
{
	for (size_t w = 0; w < PAGE / 8; w++)
		if (p[w] != pat(page, w, round)) {
			fprintf(stderr,
				"MISMATCH page %" PRIu64 " word %zu: got %016" PRIx64
				" want %016" PRIx64 "\n",
				page, w, p[w], pat(page, w, round));
			return -1;
		}
	return 0;
}

static uint64_t rng_state;
static uint64_t rng(void)
{
	rng_state ^= rng_state << 13;
	rng_state ^= rng_state >> 7;
	rng_state ^= rng_state << 17;
	return rng_state;
}

static void pause_phase(int enabled, const char *what)
{
	if (!enabled)
		return;
	printf("-- %s: press Enter to continue\n", what);
	getchar();
}

int main(int argc, char **argv)
{
	size_t mib = 64;
	int rounds = 3, pause_between = 0, opt, bad = 0;
	uint64_t seed = 1;

	while ((opt = getopt(argc, argv, "m:r:s:p")) != -1) {
		switch (opt) {
		case 'm': mib = strtoul(optarg, NULL, 10); break;
		case 'r': rounds = atoi(optarg); break;
		case 's': seed = strtoull(optarg, NULL, 10); break;
		case 'p': pause_between = 1; break;
		default:
			fprintf(stderr, "usage: %s [-m MiB] [-r rounds] [-s seed] [-p]\n",
				argv[0]);
			return 2;
		}
	}
	if (mib < 2 || mib % 2) {
		fprintf(stderr, "-m must be a positive multiple of 2\n");
		return 2;
	}
	rng_state = seed ? seed : 1;

	size_t len = mib << 20;
	size_t npages = len / PAGE;

	/* over-allocate to get a 2 MB aligned start */
	uint8_t *raw = mmap(NULL, len + HPAGE, PROT_READ | PROT_WRITE,
			    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (raw == MAP_FAILED) {
		perror("mmap");
		return 1;
	}
	uint8_t *buf = (uint8_t *)(((uintptr_t)raw + HPAGE - 1) & ~(HPAGE - 1));

	if (madvise(buf, len, MADV_HUGEPAGE)) {
		perror("madvise(MADV_HUGEPAGE)");
		return 1;
	}

	uint32_t *order = malloc(npages * sizeof(*order));
	if (!order)
		return 1;

	printf("region %zu MiB (%zu pages, %zu THPs), %d rounds\n", mib, npages,
	       npages / PAGES_PER_HPAGE, rounds);

	for (int r = 0; r < rounds; r++) {
		uint64_t before[NCOUNTERS], mid[NCOUNTERS], after[NCOUNTERS];

		pause_phase(pause_between, "write pattern");
		for (size_t p = 0; p < npages; p++)
			fill_page((uint64_t *)(buf + p * PAGE), p, r);
		printf("round %d: resident AnonHugePages %ld kB\n", r,
		       smaps_rollup_kb("AnonHugePages:"));

		read_vmstat(before);
		pause_phase(pause_between, "MADV_PAGEOUT");
		if (madvise(buf, len, MADV_PAGEOUT))
			perror("madvise(MADV_PAGEOUT)");
		read_vmstat(mid);
		printf("round %d: VmSwap after pageout %ld kB\n", r,
		       status_kb("VmSwap:"));

		/* random page order: the first touch in each THP decides */
		for (size_t i = 0; i < npages; i++)
			order[i] = i;
		for (size_t i = npages - 1; i > 0; i--) {
			size_t j = rng() % (i + 1);
			uint32_t t = order[i];

			order[i] = order[j];
			order[j] = t;
		}
		pause_phase(pause_between, "read back in random order");
		for (size_t i = 0; i < npages; i++)
			if (check_page((uint64_t *)(buf + (size_t)order[i] * PAGE),
				       order[i], r))
				bad++;
		read_vmstat(after);

		printf("round %d: %s\n", r, bad ? "DATA MISMATCH" : "data ok");
		printf("  %-22s %12s %12s\n", "counter", "pageout", "readback");
		for (size_t i = 0; i < NCOUNTERS; i++)
			printf("  %-22s %12" PRId64 " %12" PRId64 "\n", counters[i],
			       (int64_t)(mid[i] - before[i]),
			       (int64_t)(after[i] - mid[i]));
		printf("  expect with block-device swap: thp_swpout ~ %zu, "
		       "thp_swpout_fallback ~ 0, pswpout ~ %zu;\n"
		       "  with THP swap-in on: thp_swpin ~ %zu, pswpin ~ %zu, "
		       "thp_swpin_fallback ~ 0\n\n",
		       npages / PAGES_PER_HPAGE, npages, npages / PAGES_PER_HPAGE,
		       npages);
	}

	free(order);
	munmap(raw, len + HPAGE);
	if (bad) {
		fprintf(stderr, "FAIL: %d page(s) corrupted\n", bad);
		return 1;
	}
	printf("PASS: all data intact\n");
	return 0;
}
