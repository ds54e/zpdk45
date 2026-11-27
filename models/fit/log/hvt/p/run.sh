#!/bin/sh
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Run from the repository root with the pinned tool prefix.
set -eu
: "${TOOLS_PREFIX:?set the pinned tool installation}"
export LC_ALL=C OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
location=models/fit/log/hvt/p
python="$TOOLS_PREFIX/bin/python"
mkdir -p build/model-fit/hvt/p
HVT_PRIVATE_TMP=$(mktemp -d "$PWD/build/model-fit/hvt/p/tmp-XXXXXX")
export HVT_PRIVATE_TMP
exec bwrap --bind / / --bind "$HVT_PRIVATE_TMP" /tmp -- \
    "$python" -I -S -B -X pycache_prefix=/dev/null -c '
import sys
if sys.version_info[:2] != (3, 12):
    raise SystemExit("pMOS replay requires the pinned Python 3.12 interpreter")

import hashlib
import json

guard = sys.argv.pop(1)
with open(guard.rsplit("/", 1)[0] + "/inputs.json", "rb") as handle:
    manifest = json.load(handle)
with open(guard, "rb") as handle:
    source = handle.read()
if hashlib.sha256(source).hexdigest() != manifest["sha256"][guard]:
    raise ValueError("stale guard")
scope = {"__file__": guard, "__name__": "guard"}
exec(compile(source, guard, "exec"), scope)
scope["main"](manifest)
' "$location/guard.py" "$@"
