#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# This is the network boundary, including explicitly requested OS provisioning.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
env_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

if [[ $# == 1 && $1 == --system-packages ]]; then
    if [[ $(id -u) != 0 ]]; then
        echo 'The explicit --system-packages step must be run as root.' >&2
        exit 1
    fi
    mapfile -t packages < <(cat "$env_dir/packages-build.txt" "$env_dir/packages-run.txt")
    exec dnf -y --allowerasing --setopt=gpgcheck=1 \
        --setopt=install_weak_deps=False install "${packages[@]}"
fi

if [[ $# == 0 ]]; then
    echo 'Usage: fetch.sh <cache-dir> [--files-only] [--lock <file>]' >&2
    exit 2
fi
cache=$1
shift
lock=$env_dir/tools.lock.json
filters=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --files-only) filters+=(--files-only); shift ;;
        --lock) lock=${2:?missing lock file}; shift 2 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
mkdir -p -- "$cache"
cache=$(cd -- "$cache" && pwd)
# Reject poisoned entries in either lock before attempting any download.
locks=("$lock" "$env_dir/librelane.lock.json")
for input_lock in "${locks[@]}"; do
    python3 "$env_dir/lock.py" verify --lock "$input_lock" --cache "$cache" --existing "${filters[@]}"
done

partial=
image_dir=
trap 'if [[ -n $partial ]]; then rm -f -- "$partial"; fi; if [[ -n $image_dir ]]; then rm -rf -- "$image_dir"; fi' EXIT

fetch_inputs() {
    local input_lock=$1 listing kind filename url
    listing=$(python3 "$env_dir/lock.py" list --lock "$input_lock" "${filters[@]}")
    while IFS=$'\t' read -r kind filename url; do
        [[ -n $kind ]] || continue
        [[ ! -e $cache/$filename ]] || continue
        partial=$(mktemp "$cache/.fetch.XXXXXXXX")
        if [[ $kind == image ]]; then
            image_dir=$(mktemp -d "$cache/.image.XXXXXXXX")
            skopeo copy --all --preserve-digests --override-os linux --override-arch amd64 \
                "docker://$url" "dir:$image_dir"
            python3 "$env_dir/archive_image.py" --lock "$input_lock" --filename "$filename" \
                --directory "$image_dir" --output "$partial"
            rm -rf -- "$image_dir"
            image_dir=
        else
            curl --fail --location --proto '=https' --proto-redir '=https' \
                --retry 3 --output "$partial" "$url"
        fi
        # Validate before promoting the temporary download into the shared cache.
        python3 - "$env_dir" "$input_lock" "$filename" "$partial" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from lock import load_lock, verify_input
item = next(i for i in load_lock(sys.argv[2]) if i.get('filename') == sys.argv[3])
verify_input(item, sys.argv[4])
PY
        mv -- "$partial" "$cache/$filename"
        partial=
    done <<< "$listing"
    python3 "$env_dir/lock.py" verify --lock "$input_lock" --cache "$cache" "${filters[@]}"
}

for input_lock in "${locks[@]}"; do
    fetch_inputs "$input_lock"
done
