#!/usr/bin/env bash
set -Eeuo pipefail

### Configuration ###

# Block-device swap (BACKEND=DRAM_BLK or BACKEND=RDMA_BLK):
#   DRAM_BLK exposes /dev/hermitdram (default), RDMA_BLK exposes /dev/hermitrdma:
#     DISK_NAME=hermitrdma ./script.sh install
mem_server_ip="${MEM_SERVER_IP:-192.168.100.5}"
mem_server_port="${MEM_SERVER_PORT:-9400}"

SWAP_PARTITION_SIZE_GB="${SWAP_PARTITION_SIZE_GB:-48}"
DISK_NAME="${DISK_NAME:-hermitrdma}"
SWAP_DEVICE="/dev/${DISK_NAME}"
MODULE_NAME="rswap-client"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
MODULE_FILE="${SCRIPT_DIR}/rswap-client.ko"
SYSFS_DEV="/sys/block/${DISK_NAME}/dev"

die() {
    echo "ERROR: $*" >&2
    exit 1
}

run_root() {
    if [[ $EUID -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

# Find the calling user's home directory when invoked through sudo.
home_dir="${HOME:-/root}"
if [[ -n "${SUDO_USER:-}" ]]; then
    sudo_home="$(getent passwd "$SUDO_USER" | cut -d: -f6 || true)"
    if [[ -n "$sudo_home" ]]; then
        home_dir="$sudo_home"
    fi
fi

# Legacy swapfiles from the previous setup.
OLD_SWAP_FILES=(
    "${home_dir}/swapfile"
    "${HOME:-/root}/swapfile"
    "/root/swapfile"
    "/swapfile"
    "/swap.img"
)

if [[ "$DISK_NAME" == "hermitrdma" ]]; then
    echo "Hermit RDMA-backed swap setup (BACKEND=RDMA_BLK)"
    echo "Memory server: ${mem_server_ip}:${mem_server_port}"
    echo "Remote memory: ${SWAP_PARTITION_SIZE_GB} GiB"
else
    echo "Hermit DRAM-backed swap setup (BACKEND=DRAM_BLK, local debugging)"
    echo "DRAM buffer:   ${SWAP_PARTITION_SIZE_GB} GiB (memory server unused)"
fi

### Swap helpers ###

active_swaps() {
    swapon -s | awk 'NR > 1 { print $1 }'
}

swap_is_active() {
    local target="$1"
    local active

    active="$(active_swaps)"
    [[ -n "$active" ]] &&
        grep -Fxq -- "$target" <<< "$active"
}

swapoff_if_active() {
    local target="$1"

    if swap_is_active "$target"; then
        echo "Disabling swap: ${target}"

        if ! run_root swapoff -- "$target"; then
            die "swapoff failed for ${target}; refusing to continue."
        fi
    fi
}

disable_known_swaps() {
    local target

    for target in "${OLD_SWAP_FILES[@]}" "$SWAP_DEVICE"; do
        swapoff_if_active "$target"
    done
}

require_no_active_swaps() {
    local active

    active="$(active_swaps)"

    if [[ -n "$active" ]]; then
        echo "Unexpected active swap areas remain:"
        printf '  %s\n' "$active"
        die "Disable these swap areas manually before continuing."
    fi
}

module_is_loaded() {
    awk -v name="$MODULE_NAME" '
        $1 == name || $1 == "rswap_client" {
            found = 1
        }
        END {
            exit !found
        }
    ' /proc/modules
}

require_module_loaded() {
    module_is_loaded ||
        die "${MODULE_NAME} is not loaded; run install first."
}

### Block-device helpers ###

wait_for_device() {
    local attempt

    # Allow time for module initialization and disk registration.
    for attempt in {1..300}; do
        [[ -r "$SYSFS_DEV" ]] && break
        sleep 0.1
    done

    [[ -r "$SYSFS_DEV" ]] ||
        die "Block device was not registered: ${DISK_NAME}"
}

ensure_device_node() {
    local major minor expected actual
    local expected_sectors actual_sectors

    wait_for_device

    IFS=: read -r major minor < "$SYSFS_DEV"

    # Verify the configured capacity: 48 GiB expressed in 512-byte sectors.
EXPECTED_SECTORS=$((SWAP_PARTITION_SIZE_GB * 2097152))
ACTUAL_SECTORS=$(cat "/sys/block/${DISK_NAME}/size")

if [[ "$ACTUAL_SECTORS" -ne "$EXPECTED_SECTORS" ]]; then
    echo "ERROR: Unexpected device size: ${ACTUAL_SECTORS} sectors; expected ${EXPECTED_SECTORS}."
    exit 1
fi

    expected="$(printf '%x:%x' "$major" "$minor")"

    # Handle a stale node left over after a previous module reload.
    if [[ -b "$SWAP_DEVICE" ]]; then
        actual="$(stat -c '%t:%T' "$SWAP_DEVICE")"

        if [[ "$actual" != "$expected" ]]; then
            echo "Removing stale device node: ${SWAP_DEVICE}"
            run_root rm -f -- "$SWAP_DEVICE"
        fi
    elif [[ -e "$SWAP_DEVICE" || -L "$SWAP_DEVICE" ]]; then
        die "${SWAP_DEVICE} exists but is not a block device."
    fi

    if [[ ! -b "$SWAP_DEVICE" ]]; then
        echo "Creating block-device node: ${SWAP_DEVICE}"
        run_root mknod -m 600 "$SWAP_DEVICE" b "$major" "$minor"
    fi

    run_root chmod 600 "$SWAP_DEVICE"

    actual="$(stat -c '%t:%T' "$SWAP_DEVICE")"
    [[ "$actual" == "$expected" ]] ||
        die "Device node does not match the registered block device."
}

activate_swap() {
    require_module_loaded
    require_no_active_swaps
    ensure_device_node

    echo "Initializing swap on ${SWAP_DEVICE}"
    run_root mkswap -f "$SWAP_DEVICE"

    echo "Activating ${SWAP_DEVICE}"
    run_root swapon --priority -2 "$SWAP_DEVICE"

    swap_is_active "$SWAP_DEVICE" ||
        die "The block device did not become an active swap area."

    echo
    echo "Current swap configuration:"
    swapon --show
}

load_module() {
    [[ -f "$MODULE_FILE" ]] ||
        die "Module file not found: ${MODULE_FILE}"

    echo "Loading ${MODULE_FILE}"

    run_root insmod "$MODULE_FILE" \
        "sip=${mem_server_ip}" \
        "sport=${mem_server_port}" \
        "rmsize=${SWAP_PARTITION_SIZE_GB}"

    activate_swap
}

### Actions ###

install_client() {
    if module_is_loaded; then
        die "Module is already loaded. Use replace or uninstall."
    fi

    disable_known_swaps
    require_no_active_swaps

    load_module
}

replace_client() {
    require_module_loaded

    # All swap data must be brought back before releasing local_dram.
    disable_known_swaps
    require_no_active_swaps

    echo "Unloading ${MODULE_NAME}"
    run_root rmmod "$MODULE_NAME"

    echo
    echo "Restart rswap-server on the memory server if required."
    read -r -p "Press Enter to reload the client module..." _

    load_module
}

uninstall_client() {
    # Never free local_dram while a swap device is still active.
    disable_known_swaps
    require_no_active_swaps

    if module_is_loaded; then
        echo "Unloading ${MODULE_NAME}"
        run_root rmmod "$MODULE_NAME"
    else
        echo "${MODULE_NAME} is not loaded."
    fi

    # Remove any manually created node left behind by udev-less systems.
    if [[ -b "$SWAP_DEVICE" && ! -e "$SYSFS_DEV" ]]; then
        run_root rm -f -- "$SWAP_DEVICE"
    fi

    echo "Uninstall complete."
}

create_swap() {
    # Reinitialize the device exposed by an already loaded module.
    require_module_loaded

    disable_known_swaps
    require_no_active_swaps

    activate_swap
}

### Main ###

action="${1:-}"

if [[ -z "$action" ]]; then
    echo "Select an action: [install | replace | uninstall | create_swap]"
    read -r action
fi

case "$action" in
    install)
        install_client
        ;;
    replace)
        replace_client
        ;;
    uninstall)
        uninstall_client
        ;;
    create_swap)
        create_swap
        ;;
    *)
        die "Unknown action: ${action}"
        ;;
esac