#!/usr/bin/env bash
# Thin wrapper for the pi-clock guided installer (deploy/manager.py).
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if ! command -v python3 >/dev/null 2>&1; then
    printf 'Error: python3 is required to run the pi-clock installer.\n' >&2
    exit 1
fi

exec python3 "$REPO_ROOT/deploy/manager.py" install "$@"
