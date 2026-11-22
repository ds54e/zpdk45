#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
env_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ $# == 1 && $1 == --system-packages ]]; then
    exec "$env_dir/fetch.sh" --system-packages
fi
exec python3 "$env_dir/install_tools.py" "$@"
