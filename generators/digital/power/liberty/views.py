# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble candidate power-equipped timing views from a complete campaign."""
import argparse
from pathlib import Path

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from generators.digital.liberty.characterize.identity import json_bytes, write
from generators.digital.liberty.characterize.release import filename
from generators.digital.liberty.record import digest
from .. import bench, record
from ..inventory import CORNERS, FINAL_CELLS, PILOT, ROOT, plan
from . import tables


def assemble(destination, timing, specs, identities, pieces, production):
    if destination.resolve() == timing.resolve():
        raise ValueError('Write power candidates to a separate directory')
    by_corner, views, files = {}, {}, {}
    for corner in CORNERS:
        cells = {name: tables.payload(pieces[name, corner], spec) for name, spec in specs.items()}
        by_corner[corner] = cells
        parsed = {}
        for view in ('min', 'max'):
            name = filename(corner, view)
            base = (timing/name).read_text()
            lib = tables.overlay(base, cells)
            parsed[view] = tables.canonical(tables.verify(lib, cells))
            views[corner, view] = lib
            files[name] = dict(timing_sha256=digest(base.encode()), candidate_sha256=digest(lib.encode()))
        if parsed['min'] != parsed['max']:
            raise ValueError(f'{corner}: timing views carry different power payloads')
    for (corner, view), content in views.items():
        write(destination/filename(corner, view), content.encode())
    summary = dict(schema=1, timing_record_sha256=identities['common']['timing'],
                   scope='production' if production else 'pilot', cells=list(specs), files=files,
                   pieces={f'{n}/{c}': p['payload_sha256'] for (n,c),p in pieces.items()})
    write(destination/'power-record.json', json_bytes(summary))
    return by_corner, views


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pieces', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--timing', type=Path, default=ROOT/'liberty')
    parser.add_argument('--production', action='store_true')
    args = parser.parse_args()
    specs = plan(FINAL_CELLS if args.production else PILOT)
    ids = record.binding(args.timing, bench.simulator(), specs)
    pieces = record.campaign(args.pieces, specs, ids, args.production)
    assemble(args.out, args.timing, specs, ids, pieces, args.production)


if __name__ == '__main__':
    main()
