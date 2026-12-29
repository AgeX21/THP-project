#!/usr/bin/env bash
# Apply the Hermit THP patches to a kernel tree, in order:
#   1. hermit-thp-swapin.patch    base modification (THP swap-in)
#   2. hermit-memcg-fixes.patch   fixes (memcg lock init/irq handling)
#   3. hermit-lock-owner-fixes.patch  fixes (page double unlock, NULL mm->owner)
#   4. hermit-thp-swapin-keep-swap.patch  keep the swap copy on a read-fault THP swap-in
#      (less swap-out write-back; debugfs flag thp_swapin_keep_swap, off by default).
#      It changes lines of patch 1, so it must come after it.
#   5. hermit-page-vaddrs-bounds.patch  fix: size the per-pfn vaddr array by max_pfn and
#      bounds-check it (was a fixed 400 GB: pages above 400 GB physical wrote out of bounds).
#      Independent of patches 1-4.
#   6. hermit-thp-vpage-guard.patch  fix: keep THPs off Hermit's vpage fast path in reclaim
#      (hermit_try_to_unmap BUG_ONs on TTU_SPLIT_HUGE_PMD: kernel BUG at mm/rmap.c:1968,
#      seen Dec 29-30 with thp-swapin on BFS). Independent of patches 1-5.
#   7. hermit-thp-swapin-debug.patch  only with --debug: /proc/vmstat counters for why a THP
#      swap-in was skipped or fell back, and time in charge / read / mmap_write_lock.
#      Needs patches 1 and 4. Remove it again with: patch -p1 -R < hermit-thp-swapin-debug.patch
# Idempotent: a patch that is already applied is skipped.
# Usage: ./apply-patches.sh [--debug] [kernel-source-dir]   (default: ../linux-5.14-rc5)
set -euo pipefail

DEBUG=0
[[ "${1:-}" == "--debug" ]] && { DEBUG=1; shift; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${1:-$HERE/../linux-5.14-rc5}" && pwd)"
PATCHES=(hermit-thp-swapin.patch hermit-memcg-fixes.patch hermit-lock-owner-fixes.patch
         hermit-thp-swapin-keep-swap.patch hermit-page-vaddrs-bounds.patch
         hermit-thp-vpage-guard.patch)
(( DEBUG )) && PATCHES+=(hermit-thp-swapin-debug.patch)

is_applied() {
    patch -p1 -R --dry-run -s -f < "$HERE/$1" >/dev/null 2>&1
}

# Patches that edit lines an earlier patch added: once a later one is in, the earlier one no
# longer reverses cleanly on its own, so count it as applied when any later one is.
declare -A BUILT_ON_BY=(
    [hermit-thp-swapin.patch]="hermit-thp-swapin-keep-swap.patch hermit-thp-swapin-debug.patch"
    [hermit-thp-swapin-keep-swap.patch]="hermit-thp-swapin-debug.patch"
)
applied_or_built_on() {
    is_applied "$1" && return 0
    local later
    for later in ${BUILT_ON_BY[$1]:-}; do
        is_applied "$later" && return 0
    done
    return 1
}

cd "$SRC"
for p in "${PATCHES[@]}"; do
    f="$HERE/$p"
    if applied_or_built_on "$p"; then
        echo "skip   $p (already applied)"
    elif patch -p1 --dry-run -s -f < "$f" >/dev/null 2>&1; then
        patch -p1 -s < "$f"
        echo "applied $p"
    else
        echo "ERROR: $p neither applies nor is already applied in $SRC" >&2
        echo "       (partially applied? check: patch -p1 --dry-run < $f)" >&2
        exit 1
    fi
done
echo "done. Rebuild the kernel (and the rswap-client module against it)."
