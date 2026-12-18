# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Retain the accepted observations needed to replay the public timing release."""
from dataclasses import replace
from itertools import product

from generators.sram.timing import sweep


def grid_neighbors(value, axis):
    """Bracket a value on a grid whose measured points may be unordered."""
    if value in axis:
        return (value,)
    lower = max((point for point in axis if point < value), default=None)
    upper = min((point for point in axis if point > value), default=None)
    if lower is None or upper is None:
        raise ValueError(f'{value} is outside the replay grid')
    return lower, upper


def read_points(target, on_grid):
    if on_grid:
        return ((target.clock_ps, target.load_ff),)
    slews = grid_neighbors(target.clock_ps, sweep.GRID.slews_ps)
    loads = grid_neighbors(target.load_ff, sweep.GRID.loads_ff)
    return tuple(product(slews, loads))


def constraint_neighbors(target):
    # The measured constraint pairs form a sparse grid. Each endpoint must
    # bound the replay point in both coordinates.
    lower = max(((clock, data) for clock, data in sweep.PAIRS
                 if clock <= target.clock_ps and data <= target.data_ps), default=None)
    upper = min(((clock, data) for clock, data in sweep.PAIRS
                 if clock >= target.clock_ps and data >= target.data_ps), default=None)
    if lower is None or upper is None:
        raise ValueError(f'Clock and data slews ({target.clock_ps}, {target.data_ps}) '
                         'are outside the measured constraint grid')
    return tuple(replace(target, clock_ps=clock, data_ps=data)
                 for clock, data in dict.fromkeys((lower, upper)))


def grid_cases(contract, shards):
    for corner in sweep.CORNERS_ORDER:
        points, writes = set(), set()
        for case in shards[f'replay-{corner}']:
            target = sweep.replay_target(contract, case)
            on_grid = case.mode == 'on-grid'
            if target.kind == 'read':
                points.update(read_points(target, on_grid))
            elif on_grid:
                writes.add(target)
            else:
                writes.update(constraint_neighbors(target))
        read = f'read-{corner}'
        yield from (case for name, cases in shards.items() if name == read or name.startswith(f'{read}-')
                    for case in cases if (case.clock_ps, case.load_ff) in points)
        yield from (case for cases in shards.values() for case in cases if case in writes)


def compact_grid_row(row):
    if row['case']['kind'] == 'read':
        return dict(case=row['case'], piece=row['piece'], evidence=dict(timing=row['evidence']['timing']))
    return {field: row[field] for field in ('case', 'fail_ps', 'pass_ps', 'fail_piece', 'pass_piece')}


def capture_references(root, collection, contract, shards):
    """Extract the minimal replay references from a verified raw collection."""
    owners = {case: name for name, cases in shards.items() for case in cases}
    samples = {sweep.Case(**row['case']): row for row in collection['samples']}
    grid = [compact_grid_row(samples[case]) for case in grid_cases(contract, shards)]
    primary = {}
    for case, row in samples.items():
        if case.kind != 'replay':
            continue
        target = sweep.replay_target(contract, case)
        shard = owners[target] if case.mode == 'on-grid' else owners[case]
        identity = row['primary_piece']
        saved = sweep.read_json(root/shard/'pieces'/identity/'piece.json')
        if saved['id'] != identity or saved['evidence_sha256'] != sweep.digest(sweep.canonical(saved['evidence'])):
            raise ValueError(f'{shard}: changed primary replay piece {identity}')
        primary[identity] = {field: saved[field] for field in ('passed', 'evidence', 'evidence_sha256')}
    qualifications = sweep.qualification_paths(root/'replay-tt')
    if not qualifications:
        raise ValueError('replay-tt: missing routed-core qualification')
    source = qualifications[0].parent
    numbering = sweep.qualified_numbering(source, (source/'loaded.spice').read_bytes(), contract)
    return dict(numbering=numbering, grid=grid, primary=primary)
