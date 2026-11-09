#!/usr/bin/env bash
#
# clear-cgroup.sh - Completely clear processes and sub-cgroups from a cgroup.
#
# Usage:
#   sudo ./clear-cgroup.sh [--delete] <path_to_cgroup>
#
# Options:
#   --delete, -d    Also remove the target cgroup directory itself after emptying it.

set -euo pipefail

# 1. Check for root privileges
if [[ $EUID -ne 0 ]]; then
    echo "Error: This script must be run as root." >&2
    exit 1
fi

DELETE_TARGET=false

# Parse arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        -d|--delete)
            DELETE_TARGET=true
            shift
            ;;
        -h|--help)
            echo "Usage: sudo $0 [--delete] <path_to_cgroup>"
            exit 0
            ;;
        *)
            TARGET_CGROUP="$1"
            shift
            ;;
    esac
done

if [[ -z "${TARGET_CGROUP:-}" ]]; then
    echo "Usage: sudo $0 [--delete] <path_to_cgroup>" >&2
    exit 1
fi

# Resolve canonical path
TARGET_CGROUP=$(realpath "$TARGET_CGROUP" 2>/dev/null || true)

# 2. Safety Guards
if [[ ! -d "$TARGET_CGROUP" ]]; then
    echo "Error: Directory '$TARGET_CGROUP' does not exist." >&2
    exit 1
fi

# Prevent running on root or system base directories
case "$TARGET_CGROUP" in
    "/"|"/sys"|"/sys/fs"|"/sys/fs/cgroup"|"/sys/fs/cgroup/unified")
        echo "Error: Refusing to clear root or top-level cgroup directory: $TARGET_CGROUP" >&2
        exit 1
        ;;
esac

if [[ "$TARGET_CGROUP" != /sys/fs/cgroup/* ]]; then
    echo "Warning: Target path '$TARGET_CGROUP' does not appear to be inside /sys/fs/cgroup." >&2
    read -rp "Are you sure you want to proceed? (y/N): " confirm
    if [[ "$confirm" != [yY] && "$confirm" != [yY][eE][sS] ]]; then
        echo "Aborted."
        exit 0
    fi
fi

echo "[*] Target cgroup: $TARGET_CGROUP"

# 3. Unfreeze if frozen (processes cannot process SIGKILL while frozen)
if [[ -f "$TARGET_CGROUP/cgroup.freeze" ]]; then
    # cgroups v2
    if [[ "$(cat "$TARGET_CGROUP/cgroup.freeze")" == "1" ]]; then
        echo "[*] Unfreezing cgroup v2..."
        echo 0 > "$TARGET_CGROUP/cgroup.freeze"
    fi
elif [[ -f "$TARGET_CGROUP/freezer.state" ]]; then
    # cgroups v1 freezer
    if [[ "$(cat "$TARGET_CGROUP/freezer.state")" == "FROZEN" ]]; then
        echo "[*] Thawing cgroup v1..."
        echo "THAWED" > "$TARGET_CGROUP/freezer.state"
    fi
fi

# 4. Terminate all processes
echo "[*] Terminating processes..."

# Method A: cgroup v2 atomic kill (Linux kernel 5.14+)
if [[ -f "$TARGET_CGROUP/cgroup.kill" ]]; then
    echo 1 > "$TARGET_CGROUP/cgroup.kill"
fi

# Method B: Fallback / cgroup v1 manual signal loop
MAX_RETRIES=20
RETRY=0

get_pids() {
    # Check cgroup.procs or tasks across target and all sub-cgroups
    find "$TARGET_CGROUP" \( -name "cgroup.procs" -o -name "tasks" \) -type f -exec cat {} + 2>/dev/null | sort -u | grep -v '^$' || true
}

PIDS=$(get_pids)

if [[ -n "$PIDS" ]]; then
    # First send SIGTERM for graceful exit
    echo "$PIDS" | xargs -r kill -15 2>/dev/null || true
    sleep 0.2
fi

# Send SIGKILL to remaining processes until none left or timeout
while [[ -n "$(get_pids)" && $RETRY -lt $MAX_RETRIES ]]; do
    PIDS=$(get_pids)
    if [[ -n "$PIDS" ]]; then
        echo "$PIDS" | xargs -r kill -9 2>/dev/null || true
    fi
    sleep 0.2
    ((RETRY++))
done

REMAINING_PIDS=$(get_pids)
if [[ -n "$REMAINING_PIDS" ]]; then
    echo "Warning: Some processes could not be killed (may be zombies or in D-state uninterruptible sleep):" >&2
    echo "$REMAINING_PIDS" >&2
else
    echo "[+] All processes successfully cleared."
fi

# 5. Remove sub-cgroups (bottom-up)
echo "[*] Removing nested sub-cgroups..."
find "$TARGET_CGROUP" -mindepth 1 -depth -type d -exec rmdir {} + 2>/dev/null || true

# 6. Delete the target cgroup itself if requested
if [[ "$DELETE_TARGET" == true ]]; then
    echo "[*] Deleting target cgroup directory..."
    if rmdir "$TARGET_CGROUP" 2>/dev/null; then
        echo "[+] Successfully deleted: $TARGET_CGROUP"
    else
        echo "Error: Failed to delete '$TARGET_CGROUP'. Ensure no processes (or un-reaped zombies) remain." >&2
        exit 1
    fi
fi

echo "[+] Done."