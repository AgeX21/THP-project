#!/bin/bash
set -euo pipefail

CGROUP="/sys/fs/cgroup/hermit"

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <program> [args...]" >&2
    exit 1
fi

if [[ ! -d "$CGROUP" ]]; then
    echo "Error: cgroup does not exist: $CGROUP" >&2
    exit 1
fi

if [[ ! -w "$CGROUP/cgroup.procs" ]]; then
    echo "Error: need permission to write to $CGROUP/cgroup.procs" >&2
    echo "Run this script with sudo." >&2
    exit 1
fi

# Move this shell into the Hermit cgroup.
echo $$ > "$CGROUP/cgroup.procs"

# Replace the shell with the requested program.
exec "$@"
