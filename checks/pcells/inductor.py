# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Coupled spiral samples, GDS comparison and generated-deck checks."""

from collections import Counter
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import product
import random
from unittest.mock import patch

from checks.drc.runtime import invoke, items
from checks.drc.verify import marker_center, verify
from checks.models.inductor.static_gds import read_static_gds, write_static_gds
from checks.pcells.batches import check_batch, partition, prepare_batch, regions, same_geometry
from checks.pcells.hvt import expect_failure
from checks.pcells.sampling import number
from generators.klayout.generate import rules_v05
from generators.pcells import zpdk45_pcells as api
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs, ROOT


DEVICE = 'ind_spiral'
SEED = 305045


@dataclass(frozen=True)
class Sample:
    name: str
    category: str
    parameters: dict
    reason: str = ''


def samples(root=ROOT):
    """Classify range corners, grid points and seeded draws from the contract."""
    inputs = Inputs(root)
    specs = api.contracts(root)[DEVICE]['parameters']
    axes = {key: tuple(inputs.resolve(spec[k]) for k in ('min', 'max', 'grid'))
            for key, spec in specs.items()}
    low = {key: limits[0] for key, limits in axes.items()}
    high = {key: limits[1] for key, limits in axes.items()}
    grid = inputs.grid * inputs.dbu_nm
    tiers = sorted((rule['conditions']['width_gt_nm'], rule['value'], rule['id'])
                   for rule in inputs.rules if rule['kind'] == 'wide_space'
                   and 'metal10' in rule['layers'])
    # For this sample envelope, the outer two turns facing across a gap
    # below either tier's requirement exceed that tier's run-length trigger.
    def sample(category, index, parameters):
        span, width, gap, turns = (parameters[key] for key in ('DOUT', 'W', 'S', 'N'))
        opening = span - 2 * (turns * width + (turns - 1) * gap)
        reason = ''
        if opening <= 0:
            reason = 'closes the inner opening'
        elif opening <= width + gap:
            reason = 'no clearance from the upper bend'
        else:
            for threshold, required, rule in tiers:
                if width > threshold and gap < required:
                    reason = rule
                    break
        return Sample(f'{DEVICE}_{category}_{index:03d}', category,
                      {key: number(value) for key, value in parameters.items()}, reason)

    yield sample('default', 0, low)
    for n, corner in enumerate(product(*(limits[:2] for limits in axes.values()))):
        yield sample('corner', n, dict(zip(axes, corner)))

    mid_span = (low['DOUT'] + high['DOUT']) // (2 * grid) * grid
    mid_gap = (low['S'] + high['S']) // (2 * grid) * grid
    grid_points = [
        dict(low, DOUT=mid_span + grid, W=low['W'] + 2 * grid * n, S=mid_gap + grid, N=n)
        for n in range(int(low['N']), int(high['N']) + 1)
    ]
    for threshold, required, _ in tiers:
        width = threshold // (2 * grid) * (2 * grid)
        for w, s in product((width, width + 2 * grid), (required - grid, Fraction(required))):
            grid_points.append(dict(low, DOUT=high['DOUT'], W=w, S=s))
    width = 2 * low['W']
    gap = Fraction(tiers[-1][1])
    opening_boundary = 2 * (high['N'] * width + (high['N'] - 1) * gap)
    for boundary in (opening_boundary, opening_boundary + width + gap):
        for span in (boundary, boundary + grid):
            grid_points.append(dict(low, DOUT=span, W=width, S=gap, N=high['N']))
    for n, point in enumerate(grid_points):
        yield sample('grid', n, point)

    rng = random.Random(SEED)
    random_legal = 0
    for n in range(256):
        point = {}
        for key, (lo, hi, step) in axes.items():
            if key == 'W':
                step *= 2
            point[key] = rng.randint(int(-(-lo // step)), int(hi // step)) * step
        row = sample('random', n, point)
        yield row
        random_legal += not row.reason
        if random_legal == 24:
            break
    if random_legal != 24:
        raise AssertionError('Fixed-seed draws did not cover the legal spiral range')

    base = {key: number(value) for key, value in low.items()}
    for key, (lo, hi, step) in axes.items():
        for name, value, reason in (
                ('low', number(lo - step), 'outside its range or grid'),
                ('high', number(hi + step), 'outside its range or grid'),
                ('off_grid', number(lo + step / 2),
                 'must be an integer' if key == 'N' else 'outside its range or grid'),
                ('boolean', True, f'Invalid numeric {key}'),
                ('nan', float('nan'), f'Invalid numeric {key}'),
                ('infinity', float('inf'), f'Invalid numeric {key}'),
                ('negative_infinity', float('-inf'), f'Invalid numeric {key}')):
            yield Sample(f'{DEVICE}_{key}_{name}', 'invalid', dict(base, **{key: value}), reason)
    yield Sample(f'{DEVICE}_half_width', 'invalid', dict(base, W=number(low['W'] + grid)),
                 'require half-widths on the drawing grid')


def _layout(db, inputs):
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    return layout


def _expected_regions(db, rectangles, placement):
    expected = {}
    for r in rectangles:
        region = expected.setdefault((r.layer, r.datatype), db.Region())
        region.insert(db.Box(r.x1, r.y1, r.x2, r.y2).transformed(placement))
    return expected


def _round_trip(db, layout, top, path, expected, *, moved_layer=None):
    same_geometry(expected, regions(layout, top))
    write_static_gds(db, layout, path)

    def readback(saved):
        drawing = read_static_gds(db, saved)
        assert drawing.dbu == layout.dbu and len(drawing.top_cells()) == 1, saved.stem
        assert drawing.top_cell().name == top.name, saved.stem
        return drawing

    def compare_saved(saved, wanted):
        drawing = readback(saved)
        same_geometry(wanted, regions(drawing, drawing.top_cell()))
        return drawing

    loaded = readback(path)
    same_geometry(expected, regions(loaded, loaded.top_cell()))
    if moved_layer is None:
        return

    pair, grid = moved_layer
    layer = loaded.find_layer(*pair)
    (shape,) = (shape for cell in loaded.each_cell() for shape in cell.shapes(layer).each())
    assert shape.is_box(), pair
    clean_box = shape.box
    shift = db.Trans(grid, 0)
    shape.transform(shift)
    diagnostic = 'Batch copy changed physical geometry: ' + str(pair)
    expect_failure(diagnostic, same_geometry, expected, regions(loaded, loaded.top_cell()))

    moved_path = path.with_name(path.stem + '_moved_via9.gds')
    write_static_gds(db, loaded, moved_path)
    expect_failure(diagnostic, compare_saved, moved_path, expected)
    shifted = dict(expected)
    shifted[pair] = expected[pair].transformed(shift)
    moved = compare_saved(moved_path, shifted)
    moved_box = moved.top_cell().bbox(moved.find_layer(*pair))

    compare_saved(path, expected)
    print(f'via9 drawing {pair} moved from {clean_box} in {path.name} '
          f'to {moved_box} in {moved_path.name} (DBU). {diagnostic}')


def _positive(db, inputs, row, out, *, context_path=None):
    layout = _layout(db, inputs)
    g = ind_spiral(**row.parameters)
    variant = api.create(layout, DEVICE, {} if row.category == 'default' else row.parameters)
    top = layout.create_cell(row.name)
    top.insert(db.CellInstArray(variant.cell_index(), db.Trans()))
    path = out / (row.name + '.gds')
    moved_layer = None
    if row.category == 'default':
        via = inputs.layers['via9']
        moved_layer = ((via['gds_layer'], via['purposes']['drawing']), int(inputs.grid))
    _round_trip(db, layout, top, path, _expected_regions(db, g.rectangles, db.Trans()),
                moved_layer=moved_layer)
    if context_path is not None:
        options = db.SaveLayoutOptions()
        options.write_context_info = True
        layout.write(str(context_path), options)
    return dict(id=row.name), path, []


def _transformed(db, inputs, parameters, out):
    layout = _layout(db, inputs)
    g = ind_spiral(**parameters)
    cell = api.create(layout, DEVICE, parameters)
    top = layout.create_cell('ind_spiral_transforms')
    # Separate four copies of the same asymmetric variant on the drawing grid.
    step = 4 * int(Fraction(str(parameters['DOUT'])) / inputs.dbu_nm)
    placements = (db.Trans(), db.Trans(1, False, step, 0),
                  db.Trans(db.Trans.M0, 2 * step, 0), db.Trans(3 * step, 0))
    expected = {}
    for placement in placements:
        top.insert(db.CellInstArray(cell.cell_index(), placement))
        for pair, region in _expected_regions(db, g.rectangles, placement).items():
            expected.setdefault(pair, db.Region()).insert(region)
    path = out / (top.name + '.gds')
    _round_trip(db, layout, top, path, expected)
    return dict(id=top.name), path, []


def _refused(db, inputs, row):
    layout = _layout(db, inputs)
    try:
        api.create(layout, DEVICE, row.parameters)
    except ValueError as exc:
        assert row.reason in str(exc), (row.name, row.reason, str(exc))
    else:
        raise AssertionError('Accepted invalid parameters: ' + row.name)
    assert layout.cells() == 0, row.name
    # The native API handles produce_impl errors internally. Test the actual
    # shapes, since an empty underlying variant can still have a library proxy.
    raw = layout.create_cell(DEVICE, 'ZPDK45', row.parameters)
    assert raw is not None and all(r.is_empty() for r in regions(layout, raw).values()), row.name


def _faults(inputs, parameters):
    g = ind_spiral(**parameters)
    grid = int(inputs.grid)
    outer, inner = g.rectangles[0], g.rectangles[4]
    underpass, cut = g.rectangles[-5:-3]
    yield ('underspaced_turn', outer, replace(outer, y2=outer.y2 + grid),
           ('METAL10.2',),
           (inner.x1 - grid, outer.y2, inner.x2 + grid, inner.y1 + grid))
    yield ('shrunk_via9_enclosure', underpass, replace(underpass, x2=underpass.x2 - grid),
           ('METAL9.4', 'VIA9.3'),
           (cut.x1 - grid, cut.y1 - grid, cut.x2 + grid, cut.y2 + grid))
    yield ('off_grid_edge', outer, replace(outer, x1=outer.x1 - 1),
           ('GRID.1',),
           (outer.x1 - grid, outer.y1 - grid, outer.x1, outer.y2 + grid))


def _wide_space_faults(inputs, rows):
    rule_dbu = Inputs.rule
    for rule in ('METAL10.8', 'METAL10.9'):
        # Each rejected grid sample is one width step above the trigger and
        # one spacing step below the limit, with a legal companion at the limit.
        (row,) = (r for r in rows if r.category == 'grid' and r.reason == rule)

        def relaxed_spacing(drawing_inputs, rule_id):
            value = rule_dbu(drawing_inputs, rule_id)
            return value - inputs.grid if rule_id == rule else value

        # Bypass only this spacing rejection while drawing the control.
        with patch.object(Inputs, 'rule', relaxed_spacing):
            rectangles = ind_spiral(**row.parameters).rectangles

        outer_bottom, outer_right, outer_top, outer_left, bottom, right, top, left = rectangles[:8]
        gaps = {
            'bottom': (bottom.x1, outer_bottom.y2, bottom.x2, bottom.y1),
            'right': (right.x2, right.y1, outer_right.x1, right.y2),
            'top': (top.x1, top.y2, top.x2, outer_top.y1),
            'left': (outer_left.x2, left.y1, left.x1, left.y2),
        }
        name = 'underspaced_' + rule.lower().replace('.', '_')
        yield name, rectangles, [(name + '_' + side, (rule,), area) for side, area in gaps.items()]


def _drc_faults(db, inputs, parameters, rows, out, deck, doc):
    rectangles = ind_spiral(**parameters).rectangles
    density = {r['id'] for r in rules_v05(doc) if r['kind'] in ('density_min', 'density_max')}
    faults = [(name, tuple(mutated if r == original else r for r in rectangles), [(name, rules, area)])
              for name, original, mutated, rules, area in _faults(inputs, parameters)]
    faults.extend(_wide_space_faults(inputs, rows))
    results = {}
    for name, shapes, locations in faults:
        layout = _layout(db, inputs)
        top = layout.create_cell(name)
        for r in shapes:
            top.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))
        path = out / (name + '.gds')
        report = path.with_suffix('.lyrdb')
        layout.write(str(path))
        invoke(deck, path, report)
        markers = [item for item in items(report) if item['rule'] not in density]
        verify(markers, [dict(rule=case, expected=list(rules), bbox_um=[x * layout.dbu for x in area])
                         for case, rules, area in locations])
        results[name] = [dict(rule=m['rule'], center_um=marker_center(m)) for m in markers]
    return results


def _prepare_spiral_batch(db, index, entries, out, doc):
    # The shared batch writer reopens these paths with a plain KLayout read.
    for _, path, _ in entries:
        read_static_gds(db, path)
    return prepare_batch(index, entries, out, doc)


def check(out, deck, doc):
    """Check this device without sending its geometry through generic LVS."""
    import klayout.db as db

    out = out / 'inductor'
    out.mkdir(parents=True, exist_ok=True)
    inputs = Inputs()
    rows = list(samples())
    default = rows[0]
    context_path = out / (default.name + '_batch_with_context.gds')
    positives = []
    counts = Counter()
    refusals = Counter()
    for row in rows:
        if row.reason:
            _refused(db, inputs, row)
            refusals[row.reason] += 1
        else:
            positives.append(_positive(db, inputs, row, out,
                                       context_path=context_path if row is default else None))
            counts[row.category] += 1
    positives.append(_transformed(db, inputs, default.parameters, out))

    control_out = out / 'batch_context_control'
    control_out.mkdir(exist_ok=True)
    default_record, _, expected_rules = positives[0]
    diagnostic = f'{context_path}: GDS restored live spiral cell {DEVICE!r}'
    detected = expect_failure(diagnostic, _prepare_spiral_batch, db, 0,
                              [(default_record, context_path, expected_rules)], control_out, doc)
    assert not any(control_out.iterdir()), 'Context-bearing control wrote a batch'
    print(diagnostic)

    drc = Counter()
    for n, entries in enumerate(partition(positives)):
        stem, locations = _prepare_spiral_batch(db, n, entries, out, doc)
        drc.update(check_batch(stem, locations, deck, doc))
    faults = _drc_faults(db, inputs, default.parameters, rows, out, deck, doc)
    drc['negative'] = len(faults)
    return dict(positive_samples=dict(counts), gds_round_trips=len(positives),
                gds_negative_controls=2 * counts['default'] + detected, transformed_instances=4,
                refusals=dict(refusals), drc=dict(drc),
                drc_faults=faults)
