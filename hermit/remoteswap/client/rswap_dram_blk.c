/**
 * DRAM backend for the block-device frontend (BACKEND=DRAM_BLK).
 *
 * The "remote memory" is a local vmalloc buffer. Used to validate the THP
 * swap-out path (and later THP swap-in) without any RDMA hardware.
 */
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/errno.h>
#include <linux/highmem.h>
#include <linux/mm.h>
#include <linux/string.h>
#include <linux/vmalloc.h>

#include "constants.h"
#include "rswap_blk.h"
#include "rswap_ops.h"

#define RSWAP_DRAM_DISK_NAME "hermitdram"

static u8 *local_dram;
static u64 local_mem_size;

/*
 * Copy between the (possibly compound) page range and the buffer.
 *
 * The vmalloc buffer is only virtually contiguous and a THP bvec spans many
 * struct pages, so copy one PAGE_SIZE piece at a time through kmap_atomic.
 */
static int rswap_dram_xfer(struct page *page, unsigned int page_off,
			   unsigned int len, u64 off, bool write)
{
	if (unlikely(!local_dram))
		return -ENODEV;

	if (unlikely(off > local_mem_size || len > local_mem_size - off))
		return -EIO;

	while (len) {
		struct page *sub = nth_page(page, page_off >> PAGE_SHIFT);
		unsigned int in_page = page_off & (PAGE_SIZE - 1);
		unsigned int chunk = min_t(unsigned int, len, PAGE_SIZE - in_page);
		void *vaddr = kmap_atomic(sub);

		if (write)
			memcpy(local_dram + off, (u8 *)vaddr + in_page, chunk);
		else
			memcpy((u8 *)vaddr + in_page, local_dram + off, chunk);

		kunmap_atomic(vaddr);

		page_off += chunk;
		off += chunk;
		len -= chunk;
	}

	return 0;
}

static const struct rswap_blk_ops rswap_dram_blk_ops = {
	.xfer = rswap_dram_xfer,
};

int rswap_client_init(char *server_ip, int server_port, int mem_size)
{
	int ret;

	if (mem_size <= 0)
		return -EINVAL;

	local_mem_size = (u64)mem_size * ONE_GB;
	local_dram = vzalloc(local_mem_size);
	if (!local_dram) {
		pr_err("%s: could not allocate %llu bytes\n",
		       RSWAP_DRAM_DISK_NAME,
		       (unsigned long long)local_mem_size);
		local_mem_size = 0;
		return -ENOMEM;
	}
	pr_info("%s: allocated %llu bytes of backing DRAM\n",
		RSWAP_DRAM_DISK_NAME, (unsigned long long)local_mem_size);

	ret = rswap_blk_register(RSWAP_DRAM_DISK_NAME, local_mem_size,
				 &rswap_dram_blk_ops);
	if (ret) {
		vfree(local_dram);
		local_dram = NULL;
		local_mem_size = 0;
	}
	return ret;
}

void rswap_client_exit(void)
{
	/*
	 * The swap device must already be swapoff'd. Removing the disk first
	 * stops new I/O from reaching the buffer we are about to free.
	 */
	rswap_blk_unregister();

	vfree(local_dram);
	local_dram = NULL;
	local_mem_size = 0;
	pr_info("%s: released backing DRAM\n", RSWAP_DRAM_DISK_NAME);
}
