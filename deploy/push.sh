#!/usr/bin/env bash
# Push tracked runtime source files from a dev machine to a Raspberry Pi.
# Source transfer only: uses git ls-files over an explicit runtime allowlist,
# validates regular non-symlink files, and transfers via rsync without deletes
# into pi-clock-source/ (leaving any legacy ~/pi-clock kiosk install and
# device-local config.json, state/, vendor/, and .venv/ untouched).
# Follow with the installer or updater on the target device to apply updates
# and restart the service.
#
# Usage: bash deploy/push.sh [user@]host
set -euo pipefail

usage() {
    echo "usage: push.sh [user@]host" >&2
}

if [ "$#" -ne 1 ]; then
    usage
    exit 2
fi

TARGET="$1"
TARGET_RE='^([A-Za-z0-9_][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*$'
if [[ ! "$TARGET" =~ $TARGET_RE ]] \
    || [[ "$TARGET" == *..* ]] \
    || [[ "$TARGET" == *- ]] \
    || [[ "$TARGET" == *. ]]; then
    echo "error: invalid SSH target '$TARGET' (expected [user@]host)" >&2
    usage
    exit 2
fi

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_DIR="pi-clock-source"

if ! git -C "$DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "error: $DIR must be a git worktree to push tracked runtime files" >&2
    exit 1
fi

ALLOWLIST=(
    app
    sources
    tts
    assets
    deploy
    install.sh
    update.sh
    requirements.txt
    config.example.json
)

FILES=()
while IFS= read -r -d '' rel; do
    if [ -z "$rel" ] || [[ "$rel" == /* ]] || [[ "$rel" == -* ]] \
        || [[ "$rel" == ".." ]] || [[ "$rel" == ../* ]] \
        || [[ "$rel" == */../* ]] || [[ "$rel" == */.. ]]; then
        echo "error: unsafe tracked path: $rel" >&2
        exit 1
    fi
    if [ -L "$DIR/$rel" ] || [ ! -f "$DIR/$rel" ]; then
        echo "error: refusing symlink or non-regular file: $rel" >&2
        exit 1
    fi
    check_dir="$(dirname -- "$rel")"
    while [ "$check_dir" != "." ] && [ "$check_dir" != "/" ]; do
        if [ -L "$DIR/$check_dir" ]; then
            echo "error: refusing symlink directory component: $check_dir" >&2
            exit 1
        fi
        check_dir="$(dirname -- "$check_dir")"
    done
    case "$rel" in
        config.example.json) ;;
        config*.json | config*.json.* | */config*.json | */config*.json.* | *.local.json | \
        .env | .env.* | */.env | */.env.* | *.key | *.pem | *.secret | *.secrets | \
        *.onnx | *.onnx.json | state/* | vendor/* | .venv/* | .git/*)
            echo "error: refusing sensitive or device-local path: $rel" >&2
            exit 1
            ;;
    esac
    FILES+=("$rel")
done < <(git -C "$DIR" ls-files -z -- "${ALLOWLIST[@]}")

if [ "${#FILES[@]}" -eq 0 ]; then
    echo "error: no tracked runtime files found to push" >&2
    exit 1
fi

printf '%s\0' "${FILES[@]}" | rsync -ptz \
    --no-links \
    --no-devices \
    --no-specials \
    --from0 \
    --files-from=- \
    -e ssh \
    -- \
    "$DIR/" \
    "$TARGET:$REMOTE_DIR/"

echo "source pushed -> $TARGET:$REMOTE_DIR/ (state/, vendor/, and config.json preserved)"
echo "next: run the installer or updater on $TARGET to apply updates and restart pi-clock"
