#!/usr/bin/env bash
# Compatibility entrypoint delegating to the root pi-clock installer.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"

if [ ! -f "$REPO_ROOT/install.sh" ]; then
    printf 'Error: root installer not found at %s/install.sh\n' "$REPO_ROOT" >&2
    exit 1
fi

exec bash "$REPO_ROOT/install.sh" "$@"
