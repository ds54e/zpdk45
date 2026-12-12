# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write and verify a directory of Euler v2 standard-cell views.

This is separate from the compiler so that building the kit does not load the release tools.
"""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import argparse
import json
import os
from tempfile import TemporaryDirectory

from generators.digital.stdcells import euler_v2 as euler
from tools._receipt_io import canonical, pinned_directory, read_file
from tools.clkbuf_handoff import _rename_noreplace
from tools.release_closure import open_directory, safe_path


def synthesize(out, seq_pad_sites=0):
    """Compile all views before atomically publishing a new directory."""
    out = safe_path(out)
    if out.exists():
        raise FileExistsError(f'Output already exists: {out}')
    artifacts, manifest = euler.compile_library(seq_pad_sites)
    with open_directory(out.parent, create=True) as parent:
        with TemporaryDirectory(prefix='.euler-v2-', dir=f'/proc/self/fd/{parent}') as stage:
            for path, data in (*artifacts.items(), (euler.MANIFEST, canonical(manifest))):
                with (Path(stage) / path).open('xb') as stream:
                    stream.write(data)
            if not os.path.samestat(out.parent.stat(), os.fstat(parent)) or safe_path(out) != out:
                raise ValueError('Output path changed during publication')
            _rename_noreplace(parent, Path(stage).name, out.name)
    return manifest


def verify(out):
    """Read published artifacts and recompute the canonical manifest from their contents."""
    out = safe_path(out)
    with open_directory(out.parent) as parent, pinned_directory(parent, out.name) as directory:
        if set(os.listdir(directory)) != {*euler.ARTIFACTS, euler.MANIFEST}:
            raise ValueError('Unexpected or missing Euler v2 artifact')
        raw = read_file(directory, euler.MANIFEST, limit=euler.ARTIFACT_LIMIT)
        artifacts = {path: read_file(directory, path, limit=euler.ARTIFACT_LIMIT) for path in euler.ARTIFACTS}
    data = json.loads(raw)
    if not isinstance(data, dict) or 'seq_pad_sites' not in data:
        raise ValueError('Invalid Euler v2 manifest')
    actual = euler.manifest_table(artifacts, data['seq_pad_sites'])
    if raw != canonical(actual):
        raise ValueError('Manifest or artifact SHA-256 mismatch')
    return actual


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('synthesize', 'verify', 'area-table'):
        command = commands.add_parser(name)
        command.add_argument('--out', required=True, type=Path, help='Directory of Euler v2 views')
        if name == 'synthesize':
            command.add_argument('--seq-pad-sites', type=int, default=0,
                                 help='Add this many sites to each sequential master')
    args = parser.parse_args(argv)
    try:
        if args.command == 'synthesize':
            result = synthesize(args.out, args.seq_pad_sites)
        else:
            result = verify(args.out)
        if args.command == 'area-table':
            print(euler.area_table(result))
        else:
            print(f'{len(result["cells"])} active cells verified')
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
