#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/errno.h>
#include <linux/blkdev.h>
#include <linux/genhd.h>
#include <linux/bio.h>
#include <linux/huge_mm.h>

#include "rswap_blk.h"

/*
 * Largest single transfer the swap layer can submit: one THP.
 * Requires CONFIG_TRANSPARENT_HUGEPAGE (HPAGE_PMD_NR is a BUILD_BUG()
 * otherwise), which the Hermit kernel config has.
 */
#define RSWAP_BLK_MAX_IO_BYTES ((unsigned int)(HPAGE_PMD_NR * PAGE_SIZE))

static int rswap_blk_major;
static struct gendisk *rswap_blk_disk;
static u64 rswap_blk_capacity;
static const struct rswap_blk_ops *rswap_blk_backend;
static char rswap_blk_name[DISK_NAME_LEN];

/*
 * Synchronous bio handler.
 *
 * Intentionally no .rw_page: swapon() sets SWP_SYNCHRONOUS_IO when the
 * driver has one, and bdev_read_page()/bdev_write_page() would hand it
 * compound pages. Without it __swap_writepage()/swap_readpage() build one
 * bio with bio_add_page(page, thp_size(page)).
 *
 * Every bio is completed before returning. Hermit's bypass swap-in path
 * (hermit_issue_read) calls swap_readpage(page, true) with preemption
 * disabled; that function loops on bio->bi_private and would go to sleep
 * in blk_io_schedule() on a bio-based queue (blk_poll() has no cookie)
 * unless the bio is already done.
 */
static blk_qc_t rswap_blk_submit_bio(struct bio *bio)
{
	const struct rswap_blk_ops *ops = READ_ONCE(rswap_blk_backend);
	unsigned int op = bio_op(bio);
	struct bio_vec bvec;
	struct bvec_iter iter;
	u64 off;
	bool write;

	if (unlikely(!ops)) {
		bio_io_error(bio);
		return BLK_QC_T_NONE;
	}

	/* No volatile write cache, so a flush has nothing to do. */
	if (op == REQ_OP_FLUSH) {
		bio_endio(bio);
		return BLK_QC_T_NONE;
	}

	if (op != REQ_OP_READ && op != REQ_OP_WRITE) {
		bio_io_error(bio);
		return BLK_QC_T_NONE;
	}

	off = (u64)bio->bi_iter.bi_sector << SECTOR_SHIFT;
	if (off > rswap_blk_capacity ||
	    (u64)bio->bi_iter.bi_size > rswap_blk_capacity - off) {
		pr_err_ratelimited("%s: I/O beyond device end (off=%llu size=%u cap=%llu)\n",
				   rswap_blk_name, off, bio->bi_iter.bi_size,
				   rswap_blk_capacity);
		bio_io_error(bio);
		return BLK_QC_T_NONE;
	}

	write = (op == REQ_OP_WRITE);

	/* bio_for_each_bvec gives multi-page bvecs: one 2 MB bvec per THP. */
	bio_for_each_bvec(bvec, bio, iter) {
		int ret = ops->xfer(bvec.bv_page, bvec.bv_offset, bvec.bv_len,
				    off, write);
		if (unlikely(ret)) {
			pr_err_ratelimited("%s: %s of %u bytes at %llu failed: %d\n",
					   rswap_blk_name,
					   write ? "write" : "read",
					   bvec.bv_len, off, ret);
			bio_io_error(bio);
			return BLK_QC_T_NONE;
		}
		off += bvec.bv_len;
	}

	bio_endio(bio);
	return BLK_QC_T_NONE;
}

static const struct block_device_operations rswap_blk_fops = {
	.owner = THIS_MODULE,
	.submit_bio = rswap_blk_submit_bio,
};

int rswap_blk_register(const char *name, u64 capacity_bytes,
		       const struct rswap_blk_ops *ops)
{
	struct gendisk *disk;
	int major;

	if (rswap_blk_disk)
		return -EBUSY;
	if (!ops || !ops->xfer || !capacity_bytes)
		return -EINVAL;

	strlcpy(rswap_blk_name, name, sizeof(rswap_blk_name));

	major = register_blkdev(0, rswap_blk_name);
	if (major < 0) {
		pr_err("%s: register_blkdev failed: %d\n", rswap_blk_name,
		       major);
		return major;
	}

	disk = blk_alloc_disk(NUMA_NO_NODE);
	if (!disk) {
		unregister_blkdev(major, rswap_blk_name);
		return -ENOMEM;
	}

	rswap_blk_capacity = capacity_bytes;
	WRITE_ONCE(rswap_blk_backend, ops);

	disk->major = major;
	disk->first_minor = 0;
	disk->minors = 1;
	disk->fops = &rswap_blk_fops;
	disk->private_data = NULL;
	disk->flags = GENHD_FL_EXT_DEVT | GENHD_FL_NO_PART_SCAN;
	strlcpy(disk->disk_name, rswap_blk_name, DISK_NAME_LEN);
	set_capacity(disk, capacity_bytes >> SECTOR_SHIFT);

	/*
	 * NONROT is what makes swapon() set SWP_SOLIDSTATE and allocate
	 * cluster_info, the free 512-slot clusters that THP swap-out needs.
	 */
	blk_queue_flag_set(QUEUE_FLAG_NONROT, disk->queue);
	blk_queue_flag_clear(QUEUE_FLAG_ADD_RANDOM, disk->queue);
	blk_queue_physical_block_size(disk->queue, PAGE_SIZE);
	blk_queue_io_min(disk->queue, PAGE_SIZE);
	/*
	 * A bio-based driver is not split by the block layer, but keep the
	 * advertised limits consistent with the 2 MB bios we accept.
	 */
	blk_queue_max_hw_sectors(disk->queue,
				 RSWAP_BLK_MAX_IO_BYTES >> SECTOR_SHIFT);
	blk_queue_max_segments(disk->queue, 128);
	blk_queue_max_segment_size(disk->queue, RSWAP_BLK_MAX_IO_BYTES);

	rswap_blk_major = major;
	rswap_blk_disk = disk;

	add_disk(disk);

	pr_info("%s: registered /dev/%s, major=%d, capacity=%llu bytes\n",
		rswap_blk_name, rswap_blk_name, major,
		(unsigned long long)capacity_bytes);
	return 0;
}

void rswap_blk_unregister(void)
{
	if (rswap_blk_disk) {
		/* Stop new I/O before the backend goes away. */
		del_gendisk(rswap_blk_disk);
		blk_cleanup_disk(rswap_blk_disk);
		rswap_blk_disk = NULL;
	}
	WRITE_ONCE(rswap_blk_backend, NULL);

	if (rswap_blk_major > 0) {
		unregister_blkdev(rswap_blk_major, rswap_blk_name);
		rswap_blk_major = 0;
	}
	rswap_blk_capacity = 0;
}
