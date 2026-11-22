"""Descriptive interior-grid error using the independent transient bench."""
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import statistics

from checks.common import ROOT, job_budget, write_json
from generators.digital.liberty import writer
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse


def bracket(axis, point):
    upper = bisect_left(axis, point)
    if not 0 < upper < len(axis) or point == axis[upper]:
        raise ValueError('Expected a point strictly between table indices')
    return axis[upper-1], axis[upper]


def interior_points(axis):
    return tuple(lo + (hi-lo)/3 for lo, hi in zip(axis, axis[1:]))


def bilinear(values, key, x, y, grid):
    xs, ys = bracket(grid.slews_ps, x), bracket(grid.loads_ff, y)
    a, b = (x-xs[0])/(xs[1]-xs[0]), (y-ys[0])/(ys[1]-ys[0])
    def at(i, j):
        return values[(*key[:5], xs[i], ys[j], key[7])]
    return (1-a)*(1-b)*at(0, 0) + a*(1-b)*at(1, 0) + (1-a)*b*at(0, 1) + a*b*at(1, 1)


def distribution(rows):
    if not rows:
        return dict(samples=0, relative_difference=None, absolute_difference_ns=None)
    def stats(values):
        ordered = sorted(values)
        return dict(minimum=ordered[0], median=statistics.median(ordered),
                    p95=ordered[int(.95*(len(ordered)-1))], maximum=ordered[-1])
    return dict(samples=len(rows), relative_difference=stats([r['relative_difference'] for r in rows]),
                absolute_difference_ns=stats([r['absolute_difference_ns'] for r in rows]))


def measure(directory, out, *, corners=tuple(CORNERS), arcs_per_corner=12):
    from checks.liberty.check import measure_key, kind

    directory, out = Path(directory), Path(out)
    binary = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/ngspice'
    rng = random.Random(20022)
    rows, controls = [], []
    # Rotate through all timed cells across corners, then choose an arc and edge.
    first = writer.read_values((directory/(corners[0]+'.lib')).read_text())
    cells = sorted({k[0] for k in first if kind(k) == 'delay'})
    rng.shuffle(cells)
    for ci, corner in enumerate(corners):
        text = (directory/(corner+'.lib')).read_text()
        values, parsed = writer.read_values(text), parse(text)
        grid = writer.read_grid(parsed)
        slews, loads = interior_points(grid.slews_ps), interior_points(grid.loads_ff)
        selected = []
        for offset in range(arcs_per_corner):
            cell = cells[(ci*arcs_per_corner+offset) % len(cells)]
            key = rng.choice(sorted(k for k in values if k[0] == cell and kind(k) == 'delay'
                                    and k[5:7] == (grid.slews_ps[0], grid.loads_ff[0])))
            start = 2*(ci + offset)
            for category in (key[4], key[4].replace('cell_', '')+'_transition'):
                for x in (slews[start % len(slews)], slews[(start+1) % len(slews)]):
                    for y in (loads[start % len(loads)], loads[(start+1) % len(loads)]):
                        selected.append((*key[:4], category, x, y, key[7]))
        key = selected[0]
        for name, x in (('on_grid', grid.slews_ps[0]), ('outside_grid', grid.slews_ps[-1]+1)):
            try:
                bilinear(values, key, x, key[6], grid)
            except ValueError as exc:
                detected = 'strictly between' in str(exc)
            else:
                detected = False
            controls.append(dict(corner=corner, control=name, detected=detected))
        def compare(item):
            index, key = item
            base = dict(corner=corner, key=list(key), kind=kind(key))
            try:
                observed = measure_key(out, corner, parsed, key, binary, index)
            except ValueError as exc:
                return dict(base, error=str(exc))
            estimate = bilinear(values, key, key[5], key[6], grid)
            difference = abs(estimate-observed)
            return dict(base, simulated_ns=observed, interpolated_ns=estimate, absolute_difference_ns=difference,
                        relative_difference=difference/max(abs(observed), 1e-30))
        pool = ThreadPoolExecutor(max_workers=job_budget())
        try:
            rows.extend(pool.map(compare, enumerate(selected)))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        print(corner+': interior interpolation measured', flush=True)
    successful = [r for r in rows if 'error' not in r]
    summary = dict(seed=20022, **distribution(successful), failed=len(rows)-len(successful),
        per_kind={k: distribution([r for r in successful if r['kind'] == k]) for k in ('delay', 'transition')},
        per_corner={c: distribution([r for r in successful if r['corner'] == c]) for c in corners},
        cells=sorted({r['key'][0] for r in rows}),
        method='Bilinear in slew and load; relative difference uses independent simulation as denominator')
    write_json(out/'interpolation.json', dict(summary=summary, rows=rows, controls=controls))
    if summary['failed']:
        raise ValueError(f"{summary['failed']} independent interpolation measurements failed")
    if not all(control['detected'] for control in controls):
        raise ValueError('Missed interpolation bracket control')
    return summary
