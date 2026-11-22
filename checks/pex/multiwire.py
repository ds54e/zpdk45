# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Observed plane-model errors against complete finite wire sections."""
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations
import json
from pathlib import Path
import time

from checks.pex.stack_reference import conductor_rows, dimensions
from generators.pex.rules import ROOT

DATA = Path('checks/pex/multiwire.json')
ERROR_BAND_POINTS = 2
QUANTITIES = ('total', 'same_layer', 'inter_layer', 'substrate')
FAMILIES = {
    'bus3': 'Three-wire buses',
    'bus5': 'Five-wire buses',
    'one_over_3': 'One wire over three',
    'one_over_5': 'One wire over five',
    'one_under_3': 'One wire under three',
    'one_under_5': 'One wire under five',
    'flanked_stack': 'Flanked stack',
    'stacked_nets': 'Side-by-side stacked nets',
    'bus3_common_pitch': 'Three-wire buses, common pitch',
    'bus5_common_pitch': 'Five-wire buses, common pitch',
    'original_three': 'Centred three-wire stack',
}
# The four bus cases align the bus centres or offset the upper bus by
# half the lower pitch. The last case shorts corresponding wires in pairs.
SAMPLES = {
    'm1-m2-buses-aligned': ('metal1/metal2, centred buses', 'metal1', 'metal2', 3, 3, False, ()),
    'm1-m2-buses-shifted': ('metal1/metal2, shifted buses', 'metal1', 'metal2', 3, 3, True, ()),
    'm4-m5-buses-aligned': ('metal4/metal5, centred buses', 'metal4', 'metal5', 3, 3, False, ()),
    'm4-m5-buses-shifted': ('metal4/metal5, shifted buses', 'metal4', 'metal5', 3, 3, True, ()),
    'm4-m5-one-over-five': ('metal4/metal5, one wire over five', 'metal4', 'metal5', 5, 1, False, ()),
    'm4-m5-stacked-nets': ('metal4/metal5, side-by-side stacked nets', 'metal4', 'metal5', 2, 2, False, ('A', 'B', 'A', 'B')),
}


def overview_lines(data):
    two = data['two']
    three = data['three']
    a, b = two['worst'], three['worst']
    layouts = two['layouts'] + three['layouts']
    omissions = two['layouts_with_omitted_nearest_mutual'] + three['layouts_with_omitted_nearest_mutual']
    return [
        'The listed error figures apply to the qualified geometries for isolated wires',
        'and same-layer arrays, including those over or under wide planes. Several wires',
        'on neighbouring layers fall outside those figures, including a bus under a wide',
        'conductor with another bus below.',
        f'A project comparison against complete finite-section solves covered {two["layouts"]}',
        f'two-layer and {three["layouts"]} three-layer layouts. It used three- and five-wire buses,',
        'one wire over or under a bus, flanked stacks and side-by-side stacked nets,',
        'with widths of 1 and 4 times the minimum in the two-layer sweep.',
        'No layout was refused.',
        '',
        'Extracted netlists are unreliable for dense multi-layer routing because the',
        'capacitance errors go in both directions. Most wire totals were too high.',
        f'The largest underestimates were {-two["worst_low_total"]:.0f}% in two-layer layouts and',
        f'{-three["worst_low_total"]:.0f}% in three-layer layouts.',
        'The extraction omits the nearest inter-layer mutual entirely (−100%) wherever',
        'upper and lower wires have no overlap in projection.',
        f'This affected {omissions} of the {layouts} measured layouts.',
        '',
        f'In the two-layer layouts, a wire total was up to {a["total"]:.0f}% high, a same-layer',
        f'adjacent mutual up to {two["native_pitch_same_layer"]:.0f}% high ({a["same_layer"]:.0f}% with a common pitch), the nearest',
        f'inter-layer mutual up to {a["inter_layer"]:.0f}% high, and stacked-net substrate capacitance',
        f'up to {-a["substrate"]:.0f}% low. In the three-layer layouts, the corresponding worst errors',
        f'were {b["total"]:+.0f}%, {b["same_layer"]:+.0f}%, {b["inter_layer"]:+.0f}% and {b["substrate"]:+.0f}%.',
        'In the three-layer layouts with a wide upper conductor, wire totals were',
        f'up to {three["wide_upper_conductor_high_total"]:.0f}% high.',
    ]


def error_cells(errors):
    return ' | '.join(f'{errors[q]:+.1f}%' if q in errors else '—' for q in QUANTITIES)


def limits_lines(root=ROOT):
    data = json.loads((Path(root)/DATA).read_text())
    lines = overview_lines(data) + ['', 'The table shows the largest absolute error in each family, with its sign.',
        'Three-layer rows combine the added single-wire, bus and wide-conductor cases.',
        'The worst-error figures exclude mutuals below 1% of the smaller wire total',
        'from the complete-section solve.', '',
        '| Layers | Layout family | Wire total | Same-layer adjacent mutual | Nearest inter-layer mutual | Stacked-net substrate |',
        '| --- | --- | ---: | ---: | ---: | ---: |']
    for group, count in (('two', 2), ('three', 3)):
        families = data[group]['families']
        lines.extend(f'| {count} | {label} | {error_cells(families[key])} |'
                     for key, label in FAMILIES.items() if key in families)
    lines += ['', 'The field check repeats the following observations at minimum width and spacing.',
        'Shifted buses move by half the lower bus pitch.',
        f'Each observed error must stay within {ERROR_BAND_POINTS} percentage points of its recorded figure (project setting).', '',
        '| Observed layout | Wire total | Same-layer adjacent mutual | Nearest inter-layer mutual | Stacked-net substrate |',
        '| --- | ---: | ---: | ---: | ---: |']
    lines.extend(f'| {sample[0]} | {error_cells(data["samples"][name])} |'
                 for name, sample in SAMPLES.items())
    return lines


def reference(wires, stack, resolution=24, extent=32):
    """Build the complete section independently of production coefficient requests."""
    from generators.pex.field_solver import Rectangle, graded_axis, solve

    conductors = conductor_rows(stack)
    depth = stack['field_oxide_reference']['depth_nm']['value']
    left = min(a for _, a, _ in wires)
    right = max(b for _, _, b in wires)
    centre = (left+right)/2
    rects = [Rectangle(f'w{i}', a-centre, conductors[layer]['bottom_nm']['value']+depth,
                       b-centre, conductors[layer]['top_nm']['value']+depth)
             for i, (layer, a, b) in enumerate(wires)]
    features = [v for r in rects for v in (r.right-r.left, r.top-r.bottom, r.bottom)]
    for a, b in combinations(rects, 2):
        features.extend(v for v in (max(a.left-b.right, b.left-a.right),
                                    max(a.bottom-b.top, b.bottom-a.top)) if v > 0)
    distance = extent*max(features)
    top = max(r.top for r in rects)+distance
    highest = max((layer for layer, _, _ in wires), key=list(conductors).index)
    bands = list(dimensions(stack, highest, 'substrate', 'open')[3])
    bands[-1] = (bands[-1][0], top, bands[-1][2])
    step = min(features+[b-a for a, b, _ in bands])/resolution
    growth = 1+2/resolution
    x = graded_axis([left-centre-distance, right-centre+distance] +
                    [v for r in rects for v in (r.left, r.right)], step, growth)
    y = graded_axis([0, top]+[v for r in rects for v in (r.bottom, r.top)] +
                    [v for a, b, _ in bands for v in (a, b)], step, growth)
    solution = solve(x, y, rects, bands, {'bottom': 'substrate'})
    matrix, names = solution.matrix_F_per_m, solution.terminals
    scale = float(abs(matrix).max())
    diagnostics = dict(residual=solution.residual,
                       reciprocity=float(abs(matrix-matrix.T).max()/scale),
                       row_sum=float(abs(matrix.sum(axis=1)).max()/scale))
    if max(diagnostics.values()) > 1e-9:
        raise ArithmeticError('Finite reference matrix diagnostics exceed the numerical limit')
    ix = [names.index(r.terminal) for r in rects]
    ground = names.index('substrate')
    total = [float(matrix[i, i]) for i in ix]
    substrate = [-float(matrix[i, ground]) for i in ix]
    mutual = [[-float(matrix[i, j]) if i != j else 0. for j in ix] for i in ix]
    return total, substrate, mutual, dict(diagnostics, unknowns=solution.unknowns)


def peak(entries):
    rows = [dict(location=location, extraction_F_per_m=p, reference_F_per_m=r,
                 error_percent=100*(p/r-1)) for location, p, r in entries]
    return max(rows, key=lambda row: abs(row['error_percent']))


def observe(name):
    from generators.pex.coefficients import Coefficients
    from generators.pex.solve_layout import calculate

    start = time.monotonic()
    _, lower, upper, below, above, shifted, stacked = SAMPLES[name]
    stack = json.loads((ROOT/'tech/stack.json').read_text())
    order = list(conductor_rows(stack))
    provider = Coefficients()
    dimensions_by_layer = [provider.environment(layer)[0] for layer in (lower, upper)]

    wires = []
    shift = 0
    for layer, count, item in zip((lower, upper), (below, above), dimensions_by_layer):
        width = item['minimum_width']
        pitch = width+item['minimum_spacing']
        for i in range(count):
            centre = (i-(count-1)/2)*pitch+shift
            wires.append((layer, centre-width/2, centre+width/2))
        shift = pitch/2 if shifted else 0

    length_nm = 10_000_000  # Project length used in the original comparison.
    length_m = length_nm*1e-9
    names = [f'w{i}' for i in range(len(wires))]

    def extraction(nets):
        request = dict(substrate='substrate', order=order,
                       shapes=[dict(net=net, layer=layer, rect=[a, 0, b, length_nm])
                               for net, (layer, a, b) in zip(nets, wires)])
        result = calculate(request, provider, jobs=1)
        caps = {frozenset((r['a'], r['b'])): r['farads']/length_m for r in result['caps']}
        totals = {n: v/length_m for n, v in result['report']['net_totals_F'].items()}
        return caps, totals

    row = dict(name=name, wires_nm=wires, stacked_nets=stacked)
    try:
        caps, totals = extraction(names)
        if stacked:
            shorted, _ = extraction(stacked)
    except ValueError as error:
        return dict(row, refusal=str(error), seconds=time.monotonic()-start)

    total, substrate, mutual, diagnostics = reference(wires, stack)
    peaks = {'total': peak((n, totals[n], ref) for n, ref in zip(names, total))}
    same = [(i, i+1) for i in range(len(wires)-1) if wires[i][0] == wires[i+1][0]]
    gaps = {(i, j): max(0, wires[i][1]-wires[j][2], wires[j][1]-wires[i][2])
            for i in range(below) for j in range(below,len(wires))}
    nearest = {wire: min(gap for pair, gap in gaps.items() if wire in pair)
               for wire in range(len(wires))}
    cross = [(i, j) for (i, j), gap in gaps.items() if gap in (nearest[i], nearest[j])]
    for key, pairs in (('same_layer', same), ('inter_layer', cross)):
        peaks[key] = peak(([names[i], names[j]], caps.get(frozenset((names[i],names[j])), 0),
                           mutual[i][j]) for i,j in pairs if mutual[i][j] >= .01*min(total[i],total[j]))
    if stacked:
        peaks['substrate'] = peak((net, shorted.get(frozenset((net,'substrate')), 0),
                                   sum(v for n,v in zip(stacked,substrate) if n==net))
                                  for net in dict.fromkeys(stacked))
    return dict(row, peaks=peaks, reference=diagnostics, seconds=time.monotonic()-start)


def mismatches(row, stated):
    if 'refusal' in row:
        return [row['refusal']]
    peaks = row['peaks']
    return [key for key in set(peaks) | set(stated) if key not in peaks or key not in stated
            or not abs(peaks[key]['error_percent']-stated[key]) <= ERROR_BAND_POINTS]


def verify(jobs):
    start = time.monotonic()
    stated = json.loads((ROOT/DATA).read_text())['samples']
    if set(stated) != set(SAMPLES):
        raise ValueError('Multi-wire observation inventory differs from the limits')
    if jobs == 1:
        rows = list(map(observe, SAMPLES))
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            rows = list(pool.map(observe, SAMPLES))
    for row in rows:
        row['stated_error_percent'] = stated[row['name']]
        row['mismatches'] = sorted(mismatches(row, row['stated_error_percent']))
    controlled = next(row for row in rows if row['name']=='m4-m5-one-over-five')
    changed = dict(controlled['stated_error_percent'])
    changed['inter_layer'] += 10
    detected = not controlled['mismatches'] and mismatches(controlled, changed)==['inter_layer']
    return dict(layouts=rows, negative_controls={'stated_error_plus_ten_points': detected},
                band_percentage_points=ERROR_BAND_POINTS, seconds=time.monotonic()-start,
                passed=detected and not any(row['mismatches'] for row in rows))
