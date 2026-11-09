
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/errno.h>
#include <linux/blkdev.h>
#include <linux/bio.h>
#include <linux/highmem.h>
#include <linux/mm.h>
#include <linux/string.h>
#include <linux/vmalloc.h>

#include "rswap_dram.h"
#include "constants.h"

#define RSWAP_DRAM_DISK_NAME "hermitdram"

static u8 *local_dram;
static u64 local_mem_size;

static int rswap_dram_major;
static struct gendisk *rswap_dram_disk;


/*
 * Copy PAGE_SIZE bytes per iteration.
 *
 * A normal page takes one iteration.
 * A compound THP takes thp_size(page) / PAGE_SIZE iterations.
 *
 * The vmalloc buffer is virtually contiguous, but not necessarily
 * physically contiguous. We therefore copy through the CPU rather
 * than attempting DMA into the backing buffer.
 */
static int rswap_dram_copy_page_data(struct page *page,
                                     size_t roffset,
                                     bool to_dram)
{
    size_t len = thp_size(page);
    size_t copied;

    if (!local_dram)
        return -ENODEV;

    if (roffset > local_mem_size ||
        len > local_mem_size - roffset) {
        pr_err_ratelimited(
            "hermitdram: page transfer outside backing store "
            "(offset=%zu, length=%zu, capacity=%llu)\n",
            roffset, len,
            (unsigned long long)local_mem_size);
        return -EIO;
    }

    for (copied = 0; copied < len; copied += PAGE_SIZE) {
        struct page *subpage;
        void *page_vaddr;

        subpage = nth_page(page, copied >> PAGE_SHIFT);
        page_vaddr = kmap_atomic(subpage);

        if (to_dram) {
            copy_page(local_dram + roffset + copied, page_vaddr);
        } else {
            copy_page(page_vaddr,
                      local_dram + roffset + copied);
        }

        kunmap_atomic(page_vaddr);
    }

    return 0;
}


/*
 * Existing Hermit frontswap interface.
 *
 * Keep the completion and page-state handling here consistent with
 * the corresponding call sites in the custom Hermit kernel.
 */
int rswap_dram_write(struct page *page, size_t roffset)
{
    int ret;

    ret = rswap_dram_copy_page_data(page, roffset, true);
    if (ret)
        return ret;

    /* Preserve the current Hermit backend's completion behavior. */
    set_page_writeback(page);
    unlock_page(page);
    end_page_writeback(page);

    return 0;
}


int rswap_dram_read(struct page *page, size_t roffset)
{
    int ret;

    VM_BUG_ON_PAGE(!PageSwapCache(page), page);
    VM_BUG_ON_PAGE(!PageLocked(page), page);
    VM_BUG_ON_PAGE(PageUptodate(page), page);

    ret = rswap_dram_copy_page_data(page, roffset, false);
    if (ret)
        return ret;

    SetPageUptodate(page);
    unlock_page(page);

    return 0;
}


/*
 * Copy a block-I/O segment between the bio pages and local_dram.
 *
 * A bvec may describe multiple pages of a compound THP. Split that
 * segment into base-page-sized pieces and map each constituent page.
 *
 * disk_offset is a byte offset into local_dram.
 */
static int rswap_dram_copy_bvec(struct bio_vec *bvec,
                                u64 *disk_offset,
                                bool write)
{
    unsigned int page_offset = bvec->bv_offset;
    unsigned int remaining = bvec->bv_len;

    while (remaining) {
        struct page *page;
        void *page_vaddr;
        unsigned int in_page;
        unsigned int chunk;

        page = nth_page(bvec->bv_page,
                        page_offset >> PAGE_SHIFT);

        in_page = page_offset & (PAGE_SIZE - 1);
        chunk = min_t(unsigned int, remaining,
                      PAGE_SIZE - in_page);

        page_vaddr = kmap_atomic(page);

        if (write) {
            flush_dcache_page(page);
            memcpy(local_dram + *disk_offset,
                   (u8 *)page_vaddr + in_page, chunk);
        } else {
            memcpy((u8 *)page_vaddr + in_page,
                   local_dram + *disk_offset, chunk);
            flush_dcache_page(page);
        }

        kunmap_atomic(page_vaddr);

        page_offset += chunk;
        remaining -= chunk;
        *disk_offset += chunk;
    }

    return 0;
}


/*
 * Synchronous RAM-backed block-I/O implementation.
 *
 * Intentionally do not implement .rw_page. In Linux 5.14-rc5,
 * the swap I/O path can fall back from bdev_rw_page() to a bio
 * containing the full thp_size(page) when .rw_page is unavailable.
 */
static blk_qc_t rswap_dram_submit_bio(struct bio *bio)
{
    unsigned int op = bio_op(bio);
    struct bio_vec bvec;
    struct bvec_iter iter;
    u64 disk_offset;
    bool write;

    /* A flush is a no-op for this synchronous memory backend. */
    if (op == REQ_OP_FLUSH) {
        bio_endio(bio);
        return BLK_QC_T_NONE;
    }

    if (op != REQ_OP_READ && op != REQ_OP_WRITE) {
        bio_io_error(bio);
        return BLK_QC_T_NONE;
    }

    if (!local_dram ||
        bio->bi_iter.bi_sector >
            (local_mem_size >> SECTOR_SHIFT)) {
        bio_io_error(bio);
        return BLK_QC_T_NONE;
    }

    disk_offset =
        (u64)bio->bi_iter.bi_sector << SECTOR_SHIFT;

    if ((u64)bio->bi_iter.bi_size >
        local_mem_size - disk_offset) {
        bio_io_error(bio);
        return BLK_QC_T_NONE;
    }

    write = (op == REQ_OP_WRITE);

    bio_for_each_segment(bvec, bio, iter) {
        if (rswap_dram_copy_bvec(&bvec, &disk_offset, write)) {
            bio_io_error(bio);
            return BLK_QC_T_NONE;
        }
    }

    /* Copying is complete before this bio is completed. */
    bio_endio(bio);
    return BLK_QC_T_NONE;
}


static const struct block_device_operations rswap_dram_fops = {
    .owner      = THIS_MODULE,
    .submit_bio = rswap_dram_submit_bio,
};


/*
 * Register a block device backed by the existing local_dram buffer.
 *
 * Device capacity is expressed in 512-byte sectors.
 */
static int rswap_dram_register_disk(void)
{
    struct gendisk *disk;
    int major;

    major = register_blkdev(0, RSWAP_DRAM_DISK_NAME);
    if (major < 0) {
        pr_err("hermitdram: register_blkdev failed: %d\n",
               major);
        return major;
    }

    disk = blk_alloc_disk(NUMA_NO_NODE);
    if (!disk) {
        unregister_blkdev(major, RSWAP_DRAM_DISK_NAME);
        return -ENOMEM;
    }

    disk->major = major;
    disk->first_minor = 0;
    disk->minors = 1;
    disk->fops = &rswap_dram_fops;
    disk->private_data = NULL;
    disk->flags = GENHD_FL_EXT_DEVT;

    strlcpy(disk->disk_name, RSWAP_DRAM_DISK_NAME,
            DISK_NAME_LEN);

    set_capacity(disk, local_mem_size >> SECTOR_SHIFT);

    blk_queue_physical_block_size(disk->queue, PAGE_SIZE);
    blk_queue_flag_set(QUEUE_FLAG_NONROT, disk->queue);
    blk_queue_flag_clear(QUEUE_FLAG_ADD_RANDOM, disk->queue);

    rswap_dram_major = major;
    rswap_dram_disk = disk;

    add_disk(disk);

    pr_info("hermitdram: registered /dev/%s, major=%d, "
            "capacity=%llu bytes\n",
            RSWAP_DRAM_DISK_NAME, major,
            (unsigned long long)local_mem_size);

    return 0;
}


static void rswap_dram_unregister_disk(void)
{
    if (rswap_dram_disk) {
        del_gendisk(rswap_dram_disk);
        blk_cleanup_disk(rswap_dram_disk);
        rswap_dram_disk = NULL;
    }

    if (rswap_dram_major > 0) {
        unregister_blkdev(rswap_dram_major,
                          RSWAP_DRAM_DISK_NAME);
        rswap_dram_major = 0;
    }
}


/*
 * Allocate the existing DRAM backing buffer and expose it as a disk.
 */
int rswap_init_local_dram(int _mem_size)
{
    int ret;

    if (_mem_size <= 0)
        return -EINVAL;

    local_mem_size = (u64)_mem_size * ONE_GB;

    local_dram = vzalloc(local_mem_size);
    if (!local_dram) {
        pr_err("hermitdram: could not allocate %llu bytes\n",
               (unsigned long long)local_mem_size);
        local_mem_size = 0;
        return -ENOMEM;
    }

    pr_info("hermitdram: allocated %llu bytes of backing DRAM\n",
            (unsigned long long)local_mem_size);

    ret = rswap_dram_register_disk();
    if (ret) {
        vfree(local_dram);
        local_dram = NULL;
        local_mem_size = 0;
        return ret;
    }

    return 0;
}


int rswap_remove_local_dram(void)
{
    /*
     * The swap device must already have been swapoff'd before
     * module removal. Removing the disk first prevents new I/O
     * from being submitted against the backing allocation.
     */
    rswap_dram_unregister_disk();

    if (local_dram) {
        vfree(local_dram);
        local_dram = NULL;
    }

    pr_info("hermitdram: released backing DRAM\n");
    local_mem_size = 0;

    return 0;
}
