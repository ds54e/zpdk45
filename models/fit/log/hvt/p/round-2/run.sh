#!/bin/sh
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Run from the repository root with the pinned tool prefix.
set -eu
: "${TOOLS_PREFIX:?set the pinned tool installation}"
export LC_ALL=C OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
location=models/fit/log/hvt/p
python="$TOOLS_PREFIX/bin/python"
"$python" -I -B -S env/python_requirement.py
mkdir -p build/model-fit/hvt/p
HVT_PRIVATE_TMP=$(mktemp -d "$PWD/build/model-fit/hvt/p/tmp-XXXXXX")
export HVT_PRIVATE_TMP
exec bwrap --bind / / --bind "$HVT_PRIVATE_TMP" /tmp -- \
    "$python" -I -S -B -X pycache_prefix=/nonexistent -c '
import hashlib, json, pathlib, sys
guard = pathlib.Path(sys.argv.pop(1))
manifest = json.loads(guard.with_name("inputs.json").read_bytes())
source = guard.read_bytes()
if hashlib.sha256(source).hexdigest() != manifest["sha256"][str(guard)]:
    raise ValueError("stale guard")
scope = {"__file__": str(guard.resolve()), "__name__": "guard"}
exec(compile(source, str(guard), "exec"), scope)
scope["main"]()
' "$location/guard.py" "$@"
