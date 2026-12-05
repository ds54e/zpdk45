# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Produce and resume separately validated native cell/corner pieces."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import product
import os
from pathlib import Path
import subprocess
import time

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from generators.digital.liberty.characterize.identity import identity, json_bytes, lock, write
from . import bench, record
from .inventory import CORNERS, FINAL_CELLS, GRID, PILOT, ROOT, classification, plan, states


def run_piece(work, binary, name, corner, spec, inputs, production):
    path = record.piece_path(work/'pieces', name, corner)
    with lock(path.with_suffix('.lock')):
        if path.exists():
            return record.read(path, name, corner, spec, inputs, production), True
        folder = work/'native'/path.stem
        dynamic, leakage, duration = [], [], []
        cases = list(record.measurements(name, spec, production))
        static = list(states(name, spec))
        if cases or static:
            bench.prepare(folder, name, corner)
        for event, slew, load in cases:
            try:
                row, seconds = bench.simulate(folder, binary, name, spec, corner, event, slew, load)
            except ValueError as exc:
                raise ValueError(f'{name}/{corner} {event}, {slew} ps/{load} fF: {exc}') from exc
            dynamic.append(row)
            duration.append(seconds)
        for before, q0 in static:
            try:
                row, seconds = bench.static(folder, binary, name, spec, corner, before, q0)
            except ValueError as exc:
                raise ValueError(f'{name}/{corner} leakage {before}, Q={q0}: {exc}') from exc
            leakage.append(row)
            duration.append(seconds)
        data = dict(header=record.header(name, corner, spec, inputs, production),
                    events=dynamic, leakage=leakage, runtime_s=sum(duration),
                    payload_sha256=identity([dynamic, leakage]))
        record.validate(data, name, corner, spec, inputs, production)
        write(path, json_bytes(data))
        return data, False


def run(work, directory, binary, specs, corners, jobs, production=False):
    version = subprocess.check_output([str(binary), '--version'], env=bench.ENV, text=True)
    if 'ngspice-44.2' not in version:
        raise ValueError('Expected pinned ngspice-44.2')
    inputs = record.binding(directory, binary, specs)

    def one(item):
        name, corner = item
        piece, resumed = run_piece(work, binary, name, corner, specs[name], inputs, production)
        result = (len(piece['events']), len(piece['leakage']), piece['runtime_s'])
        print(f'{name}/{corner}: {result[0]} events, {result[1]} static, {result[2]:.2f} native s'
              + (' (resumed)' if resumed else ''), flush=True)
        return name, corner, *result

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        rows = list(pool.map(one, product(specs, corners)))
    wall = time.monotonic()-started
    selected = plan()
    per_kind = Counter()
    for name, spec in selected.items():
        per_kind.update(event.kind for event, _, _ in record.measurements(name, spec, True))
        per_kind['static'] += sum(1 for _ in states(name, spec))
    by_corner = defaultdict(lambda: [0, 0.])
    for _, corner, dynamic, static, seconds in rows:
        by_corner[corner][0] += dynamic+static
        by_corner[corner][1] += seconds
    forecast = {
        corner: dict(calls=n, native_seconds=seconds,
                     production_native_seconds=seconds/n*sum(per_kind.values()) if n else None)
        for corner, (n, seconds) in by_corner.items()
    }
    summary = dict(wall_seconds=wall, jobs=jobs, results=rows, grid=dict(
        slews_ps=list(GRID.slews_ps), loads_ff=list(GRID.loads_ff)), production_calls_per_corner=dict(per_kind),
        classifications={name: classification(name, spec) for name, spec in selected.items()},
        forecast=forecast)
    if set(forecast) == set(CORNERS) and all(v['production_native_seconds'] is not None for v in forecast.values()):
        summary['estimated_production_wall_hours'] = sum(
            v['production_native_seconds'] for v in forecast.values())/(jobs*3600)
    write(work/'summary.json', json_bytes(summary))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--timing', type=Path, default=ROOT/'liberty')
    parser.add_argument('--cell', action='append', choices=FINAL_CELLS)
    parser.add_argument('--corner', action='append', choices=tuple(CORNERS))
    parser.add_argument('--production', action='store_true', help='run the full approved grid')
    limit = int(os.environ.get('ZPDK45_JOBS', 6))
    parser.add_argument('--jobs', type=int, default=limit)
    args = parser.parse_args()
    if not 1 <= args.jobs <= limit or len(set(args.corner or ())) != len(args.corner or ()):
        parser.error('invalid jobs count or duplicate corners')
    names = tuple(args.cell or (FINAL_CELLS if args.production else PILOT))
    run(args.work.resolve(), args.timing.resolve(), bench.simulator(), plan(names),
        args.corner or CORNERS, args.jobs, args.production)


if __name__ == '__main__':
    main()
