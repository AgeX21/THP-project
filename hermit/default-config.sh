# Hermit debugfs flags for the experiments (all flags are N at boot, sthd_cnt 16, reclaim_mode 0).
# Flags of this Hermit version: bypass_swapcache batch_swapout batch_tlb batch_io batch_account
# vaddr_swapout speculative_io speculative_lock lazy_poll apt_reclaim thp_swapin thp_swapin_keep_swap;
# variables: sthd_cnt reclaim_mode. Older Hermit releases also had swap_thread and prefetch_thread:
# here async reclaim is always on (sthd_cnt threads on the last CPUs, scheduled by reclaim_mode 0)
# and there is no prefetch switch.
echo Y > /sys/kernel/debug/hermit/vaddr_swapout # to reduce the overhead of reverse mapping. We record a PA->VA mapping manually for now
echo Y > /sys/kernel/debug/hermit/batch_swapout # batched paging out dirty pages in the page reclamation
echo Y > /sys/kernel/debug/hermit/bypass_swapcache # for pages that are not shared by multiple PTEs, we can skip adding it into the swap cache and map it directly to the faulting PTE
echo Y > /sys/kernel/debug/hermit/speculative_io # speculative RDMA read
echo Y > /sys/kernel/debug/hermit/speculative_lock # speculative mmap_lock. Mostly useful for java applications (bash/set-swapin.sh turns it off: Y disables THP swap-in)

echo 16 > /sys/kernel/debug/hermit/sthd_cnt # max number of async reclaim threads (cores: last online CPUs, mm/hermit.c hermit_init)
