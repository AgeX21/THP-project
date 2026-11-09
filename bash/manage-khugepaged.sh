#!/usr/bin/env bash
#
# manage-khugepaged.sh
# Enables, disables, or tunes khugepaged and transparent huge pages.
#
# Usage:
#   sudo ./manage-khugepaged.sh disable [--thp-mode never|madvise]
#   sudo ./manage-khugepaged.sh enable  [--thp-mode always|madvise] [--sleep-ms <ms>] 
#                                       [--pages <num>] [--max-swap <0-511>] [--defrag 0|1]
#   sudo ./manage-khugepaged.sh status
#

set -euo pipefail

THP_DIR="/sys/kernel/mm/transparent_hugepage"
KHUGE_DIR="${THP_DIR}/khugepaged"

if [[ $EUID -ne 0 ]]; then
    echo "Error: This script must be run as root." >&2
    exit 1
fi

if [[ ! -d "$THP_DIR" ]]; then
    echo "Error: Transparent Huge Page sysfs interface not found at $THP_DIR." >&2
    exit 1
fi

# Helper to safely write to sysfs if file exists
write_sysfs() {
    local val="$1"
    local file="$2"
    if [[ -f "$file" ]]; then
        echo "$val" > "$file"
    else
        echo "Warning: Sysfs file '$file' not found on this kernel." >&2
    fi
}

show_status() {
    echo "=== Transparent Huge Page (THP) & khugepaged Status ==="
    if [[ -f "${THP_DIR}/enabled" ]]; then
        echo "THP Mode (enabled):         $(cat "${THP_DIR}/enabled")"
    fi
    if [[ -f "${THP_DIR}/defrag" ]]; then
        echo "Direct Fault Defrag:        $(cat "${THP_DIR}/defrag")"
    fi
    
    if [[ -d "$KHUGE_DIR" ]]; then
        echo -e "\n--- khugepaged Configuration ---"
        [[ -f "${KHUGE_DIR}/defrag" ]]               && echo "Background Defrag (defrag):        $(cat "${KHUGE_DIR}/defrag")"
        [[ -f "${KHUGE_DIR}/scan_sleep_millisecs" ]] && echo "Scan Sleep Interval (ms):          $(cat "${KHUGE_DIR}/scan_sleep_millisecs")"
        [[ -f "${KHUGE_DIR}/alloc_sleep_millisecs" ]]&& echo "Alloc Fail Sleep (ms):             $(cat "${KHUGE_DIR}/alloc_sleep_millisecs")"
        [[ -f "${KHUGE_DIR}/pages_to_scan" ]]        && echo "Pages per Scan Pass:               $(cat "${KHUGE_DIR}/pages_to_scan")"
        [[ -f "${KHUGE_DIR}/max_ptes_swap" ]]        && echo "Max Swapped PTEs Allowed:          $(cat "${KHUGE_DIR}/max_ptes_swap")"
        [[ -f "${KHUGE_DIR}/max_ptes_none" ]]        && echo "Max Empty PTEs Allowed:            $(cat "${KHUGE_DIR}/max_ptes_none")"
        
        echo -e "\n--- khugepaged Statistics ---"
        [[ -f "${KHUGE_DIR}/pages_collapsed" ]]      && echo "Total Pages Collapsed:             $(cat "${KHUGE_DIR}/pages_collapsed")"
        [[ -f "${KHUGE_DIR}/full_scans" ]]           && echo "Total Full Scans Completed:        $(cat "${KHUGE_DIR}/full_scans")"
    fi
    echo "========================================================"
}

if [[ $# -eq 0 ]]; then
    echo "Usage: sudo $0 {enable|disable|status} [options]"
    exit 1
fi

ACTION="$1"
shift

case "$ACTION" in
    status)
        show_status
        exit 0
        ;;

    disable)
        # Default disable mode: completely shutdown ('never')
        # Use '--thp-mode madvise' if you want madvise(MADV_HUGEPAGE) available while silencing khugepaged
        THP_MODE="never"

        while [[ $# -gt 0 ]]; do
            case $1 in
                --thp-mode)
                    THP_MODE="$2"
                    shift 2
                    ;;
                *)
                    echo "Unknown option: $1"
                    exit 1
                    ;;
            esac
        done

        echo "Disabling khugepaged (THP mode: $THP_MODE)..."

        # 1. Set global THP mode
        write_sysfs "$THP_MODE" "${THP_DIR}/enabled"

        # 2. Disable background compaction
        write_sysfs 0 "${KHUGE_DIR}/defrag"

        # 3. Forbid proactive swap-ins
        write_sysfs 0 "${KHUGE_DIR}/max_ptes_swap"

        # 4. If in madvise mode, maximize sleep interval to prevent scanning
        if [[ "$THP_MODE" == "madvise" ]]; then
            # Set scan interval to ~1 week (604,800,000 ms) so daemon stays asleep
            write_sysfs 604800000 "${KHUGE_DIR}/scan_sleep_millisecs"
        fi

        echo "khugepaged successfully disabled."
        show_status
        ;;

    enable)
        # Defaults for Experiment 4
        THP_MODE="madvise"
        SLEEP_MS="10000"     # default: 10s (tune down to 100ms for aggressive)
        PAGES="4096"         # default batch size
        MAX_SWAP="64"        # default swap threshold (tune up to 511 for Exp 4)
        DEFRAG="1"           # enable background compaction

        while [[ $# -gt 0 ]]; do
            case $1 in
                --thp-mode)
                    THP_MODE="$2"
                    shift 2
                    ;;
                --sleep-ms)
                    SLEEP_MS="$2"
                    shift 2
                    ;;
                --pages)
                    PAGES="$2"
                    shift 2
                    ;;
                --max-swap)
                    MAX_SWAP="$2"
                    shift 2
                    ;;
                --defrag)
                    DEFRAG="$2"
                    shift 2
                    ;;
                *)
                    echo "Unknown option: $1"
                    exit 1
                    ;;
            esac
        done

        echo "Enabling and parameterizing khugepaged..."
        write_sysfs "$THP_MODE" "${THP_DIR}/enabled"
        write_sysfs "$DEFRAG"   "${KHUGE_DIR}/defrag"
        write_sysfs "$SLEEP_MS" "${KHUGE_DIR}/scan_sleep_millisecs"
        write_sysfs "$PAGES"    "${KHUGE_DIR}/pages_to_scan"
        write_sysfs "$MAX_SWAP" "${KHUGE_DIR}/max_ptes_swap"

        echo "khugepaged successfully configured."
        show_status
        ;;

    *)
        echo "Invalid action: '$ACTION'. Use 'enable', 'disable', or 'status'."
        exit 1
        ;;
esac