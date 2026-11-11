/**
 * Block-device frontend of remoteswap.
 *
 * Instead of registering as a frontswap backend (which only ever sees one
 * 4 KB page per call and therefore forces THPs to be split), the client
 * exposes the remote memory as a non-rotational block device that is used
 * directly as a swap area. With a block-device swap area, Linux 5.14 can
 * allocate 512-slot swap clusters for THPs and submits one 2 MB bio per
 * THP (see mm/swapfile.c: get_swap_pages() / swap_alloc_cluster()).
 *
 * The device is intentionally synchronous: every bio has completed (and
 * bio_endio() has been called) before submit_bio() returns. The Hermit
 * swap-in path (hermit_issue_read() -> swap_readpage(synchronous)) relies
 * on this to avoid sleeping on a bio-based queue.
 *
 * Backends (local DRAM, RDMA) only implement xfer().
 */

#ifndef __RSWAP_BLK_H
#define __RSWAP_BLK_H

#include <linux/types.h>
#include <linux/mm_types.h>

struct rswap_blk_ops {
	/**
	 * Synchronously copy @len bytes between the memory at
	 * (@page, @page_off) and byte offset @off of the backing store.
	 *
	 * @page_off may be larger than PAGE_SIZE: for a THP the bio carries
	 * one multi-page bvec that starts at the head page. The memory is
	 * physically contiguous.
	 *
	 * May be called with preemption disabled; must not sleep.
	 * Returns 0 on success, a negative errno otherwise.
	 */
	int (*xfer)(struct page *page, unsigned int page_off, unsigned int len,
		    u64 off, bool write);
};

/**
 * Create and add the block device /dev/<name> with the given capacity.
 */
int rswap_blk_register(const char *name, u64 capacity_bytes,
		       const struct rswap_blk_ops *ops);

/**
 * Remove the block device. The swap area must already have been swapoff'd.
 */
void rswap_blk_unregister(void);

#endif // __RSWAP_BLK_H
