#!/usr/bin/env bash
# Provision the pinned Piper release and English voice (Amy) on the target device.
# Czech voice (Kasandra) is optional and user-supplied; its absence does not fail setup.
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
V="${PI_CLOCK_VENDOR_DIR:-$DIR/vendor}"
if [[ "$V" != /* ]]; then
    echo "Vendor path must be an absolute path: $V" >&2
    exit 1
fi
while [[ "$V" != "/" && "$V" == */ ]]; do
    V="${V%/}"
done
if [[ "$V" == "/" || "$V" == */.. || "$V" == */../* || "$V" == */. || "$V" == */./* ]]; then
    echo "Refusing unsafe vendor path: $V" >&2
    exit 1
fi
VOICES="$V/voices"
LOCK="$V/.tts-install.lock"

refuse_non_dir() {
    if [[ -L "$1" ]] || { [[ -e "$1" ]] && [[ ! -d "$1" ]]; }; then
        echo "Refusing to use non-directory path: $1" >&2
        exit 1
    fi
}

refuse_non_dir "$V"
if [[ -n "${PI_CLOCK_VENDOR_DIR:-}" ]]; then
    ancestor="$(dirname -- "$V")"
    while [[ "$ancestor" != "/" && ! -e "$ancestor" && ! -L "$ancestor" ]]; do
        ancestor="$(dirname -- "$ancestor")"
    done
    refuse_non_dir "$ancestor"
    if [[ ! -d "$V" ]]; then
        mkdir -p -- "$(dirname -- "$V")"
        if ! mkdir -- "$V" 2>/dev/null; then
            refuse_non_dir "$V"
            [[ -d "$V" ]] || mkdir -- "$V"
        fi
    fi
else
    if [[ ! -d "$V" ]]; then
        if ! mkdir -- "$V" 2>/dev/null; then
            refuse_non_dir "$V"
            [[ -d "$V" ]] || mkdir -- "$V"
        fi
    fi
fi

if [[ -L "$LOCK" ]] || { [[ -e "$LOCK" ]] && [[ ! -f "$LOCK" ]]; }; then
    echo "Refusing to use non-regular lock path: $LOCK" >&2
    exit 1
fi
exec 9>>"$LOCK"
flock 9

refuse_non_dir "$(dirname -- "$V")"
refuse_non_dir "$V"
refuse_non_dir "$VOICES"
[[ -d "$VOICES" ]] || mkdir -- "$VOICES"

stage=""
completed=0
created_piper_dir=""
created_files=()

cleanup() {
    local rc=$?
    if (( ! completed )); then
        if (( ${#created_files[@]} > 0 )); then
            local f
            for f in "${created_files[@]}"; do
                rm -f -- "$f" || true
            done
        fi
        if [[ -n "$created_piper_dir" && -d "$created_piper_dir" && ! -L "$created_piper_dir" ]]; then
            rm -rf -- "$created_piper_dir" || true
        fi
    fi
    if [[ -n "$stage" && -d "$stage" ]]; then
        rm -rf -- "$stage" || true
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

stage="$(mktemp -d "$V/.tts-install.XXXXXX")"
chmod 0700 -- "$stage"

if command -v dpkg >/dev/null 2>&1; then
    host_arch="$(dpkg --print-architecture)"
else
    host_arch="$(uname -m)"
fi
case "$host_arch" in
    amd64|x86_64) arch=x86_64; digest=a50cb45f355b7af1f6d758c1b360717877ba0a398cc8cbe6d2a7a3a26e225992 ;;
    arm64|aarch64) arch=aarch64; digest=fea0fd2d87c54dbc7078d0f878289f404bd4d6eea6e7444a77835d1537ab88eb ;;
    armhf|armv7l) arch=armv7l; digest=c6946fcd57c705ed1d4666ea880f80ba0bbbd14de62ecbdd13460baf3bac8e37 ;;
    *) echo "Unsupported Piper architecture: $host_arch" >&2; exit 1 ;;
esac

verify() {
    [[ -f "$2" && ! -L "$2" ]] || return 1
    printf '%s  %s\n' "$1" "$2" | sha256sum --check --status
}

download() {
    curl --fail --location --silent --show-error --max-time 300 --output "$2" "$1"
    verify "$3" "$2" || { echo "Checksum mismatch for $1" >&2; exit 1; }
}

# Return 0 if target is already a valid regular file, 1 if absent; abort on any conflict.
check_voice_target() {
    local expected_hash="$1"
    local target="$2"
    if [[ -L "$target" ]]; then
        echo "Refusing to overwrite symlink voice file: $target" >&2
        exit 1
    fi
    if [[ ! -e "$target" ]]; then
        return 1
    fi
    if [[ ! -f "$target" ]]; then
        echo "Refusing to overwrite non-regular voice path: $target" >&2
        exit 1
    fi
    if verify "$expected_hash" "$target"; then
        return 0
    fi
    echo "Refusing to overwrite existing voice file with unexpected content: $target" >&2
    exit 1
}

install_voice_file() {
    local src="$1"
    local dst="$2"
    if [[ -e "$dst" || -L "$dst" ]]; then
        echo "Refusing to overwrite existing voice file: $dst" >&2
        exit 1
    fi
    if ln -- "$src" "$dst" 2>/dev/null; then
        created_files+=("$dst")
        return 0
    fi
    if [[ -e "$dst" || -L "$dst" ]]; then
        echo "Refusing to overwrite existing voice file: $dst" >&2
        exit 1
    fi
    echo "Failed to install voice file: $dst" >&2
    exit 1
}

release=2023.11.14-2
installed="$V/piper-$release-$arch"
current_link="$V/piper-current"

if [[ -e "$current_link" && ! -L "$current_link" ]]; then
    echo "Refusing to overwrite non-symlink path: $current_link" >&2
    exit 1
fi

need_piper=0
if [[ -L "$installed" ]]; then
    echo "Refusing to use symlink Piper path: $installed" >&2
    exit 1
elif [[ -e "$installed" ]]; then
    if [[ ! -d "$installed" ]]; then
        echo "Refusing to overwrite non-directory Piper path: $installed" >&2
        exit 1
    fi
    if [[ -L "$installed/piper" ]]; then
        echo "Refusing to use symlink Piper binary: $installed/piper" >&2
        exit 1
    fi
    if [[ ! -f "$installed/piper" || ! -x "$installed/piper" ]]; then
        echo "Existing Piper directory is incomplete: $installed" >&2
        exit 1
    fi
else
    need_piper=1
fi

name=en_US-amy-medium.onnx
base="https://huggingface.co/rhasspy/piper-voices/resolve/aaf304e3f429ee59f52e45adfdc85c3f2c406a62/en/en_US/amy/medium/$name"
model_hash=b3a6e47b57b8c7fbe6a0ce2518161a50f59a9cdd8a50835c02cb02bdd6206c18
metadata_hash=95a23eb4d42909d38df73bb9ac7f45f597dbfcde2d1bf9526fdeaf5466977d77

amy_model="$VOICES/$name"
amy_meta="$VOICES/$name.json"

if check_voice_target "$model_hash" "$amy_model"; then
    need_amy_model=0
else
    need_amy_model=1
fi
if check_voice_target "$metadata_hash" "$amy_meta"; then
    need_amy_meta=0
else
    need_amy_meta=1
fi

# Stage all required downloads and extraction before modifying vendor targets.
if (( need_piper )); then
    download "https://github.com/rhasspy/piper/releases/download/$release/piper_linux_$arch.tar.gz" "$stage/archive" "$digest"
    mkdir -- "$stage/extract"
    tar --no-same-owner -xzf "$stage/archive" -C "$stage/extract"
    if [[ ! -d "$stage/extract/piper" || -L "$stage/extract/piper" ]]; then
        echo "Extracted Piper archive missing piper directory" >&2
        exit 1
    fi
    if [[ ! -f "$stage/extract/piper/piper" || -L "$stage/extract/piper/piper" || ! -x "$stage/extract/piper/piper" ]]; then
        echo "Extracted Piper archive missing executable piper binary" >&2
        exit 1
    fi
    extract_root="$(readlink -f -- "$stage/extract/piper")"
    while IFS= read -r -d '' link; do
        resolved="$(readlink -m -- "$link")"
        case "$resolved" in
            "$extract_root"|"$extract_root"/*) ;;
            *)
                echo "Refusing symlink escaping Piper archive: $link" >&2
                exit 1
                ;;
        esac
    done < <(find "$extract_root" -type l -print0)
fi

if (( need_amy_model )); then
    download "$base" "$stage/$name" "$model_hash"
fi
if (( need_amy_meta )); then
    download "$base.json" "$stage/$name.json" "$metadata_hash"
fi

# Commit staged artifacts; cleanup rolls back newly created paths on any error.
if (( need_piper )); then
    if [[ -e "$installed" || -L "$installed" ]]; then
        echo "Refusing to overwrite existing Piper path: $installed" >&2
        exit 1
    fi
    mv -T -- "$stage/extract/piper" "$installed"
    created_piper_dir="$installed"
fi

if (( need_amy_model )); then
    install_voice_file "$stage/$name" "$amy_model"
fi
if (( need_amy_meta )); then
    install_voice_file "$stage/$name.json" "$amy_meta"
fi

target_rel="$(basename -- "$installed")"
if [[ ! -L "$current_link" || "$(readlink -- "$current_link")" != "$target_rel" ]]; then
    ln -s -- "$target_rel" "$stage/piper-current"
    mv -Tf -- "$stage/piper-current" "$current_link"
fi

completed=1

# Optional user-supplied Czech voice (Kasandra): never downloaded or overwritten.
kasandra_model="$VOICES/kasandra.onnx"
kasandra_meta="$VOICES/kasandra.onnx.json"
kasandra_url="https://github.com/ondrazarici/kasandra-local-voice-cz-piper"

if [[ -L "$kasandra_model" || -L "$kasandra_meta" ]]; then
    echo "Note: optional Czech voice (Kasandra) contains a symlink; leaving untouched." >&2
elif [[ -f "$kasandra_model" && -s "$kasandra_model" && -f "$kasandra_meta" && -s "$kasandra_meta" ]]; then
    echo "Optional Czech voice (Kasandra) present (left untouched)."
elif [[ -e "$kasandra_model" || -e "$kasandra_meta" ]]; then
    echo "Note: optional Czech voice (Kasandra) is incomplete; both $kasandra_model and $kasandra_meta are required. Leaving existing files untouched." >&2
    echo "Source: $kasandra_url" >&2
else
    echo "Optional Czech voice (Kasandra) not installed; English voice (Amy) is ready."
    echo "To add Czech speech, place kasandra.onnx and kasandra.onnx.json in $VOICES/ ($kasandra_url)."
fi

echo "Piper and English voice (Amy) ready"
