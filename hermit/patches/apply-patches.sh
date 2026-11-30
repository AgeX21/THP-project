#!/usr/bin/env bash
# Apply the Hermit THP patches to a kernel tree, in order:
#   1. hermit-thp-swapin.patch    base modification (THP swap-in)
#   2. hermit-memcg-fixes.patch   fixes (memcg lock init/irq handling)
#   3. hermit-lock-owner-fixes.patch  fixes (page double unlock, NULL mm->owner)
# Idempotent: a patch that is already applied is skipped.
# Usage: ./apply-patches.sh [kernel-source-dir]   (default: ../linux-5.14-rc5)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${1:-$HERE/../linux-5.14-rc5}" && pwd)"
PATCHES=(hermit-thp-swapin.patch hermit-memcg-fixes.patch hermit-lock-owner-fixes.patch)

cd "$SRC"
for p in "${PATCHES[@]}"; do
    f="$HERE/$p"
    if patch -p1 -R --dry-run -s -f < "$f" >/dev/null 2>&1; then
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
