# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Placed spiral masks, hand-written flat SPICE and physical report oracles."""
from collections import Counter
from fractions import Fraction
import subprocess
import sys

from checks.common import ROOT
from checks.pcells.inductor import samples
from generators.klayout import netlist_ref
from generators.klayout.manifest import executable
from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs
from tools import zpdk45_lvs as cli


DEFAULT = dict(DOUT=30000, W=800, S=800, N=2)
REFERENCE = '.subckt TOP P Q\nXcoil P Q ind_spiral DOUT=30000 W=800 S=800 N=2\n.ends\n'
KEYS = ('DOUT', 'W', 'S', 'N')
REQUIRED_ORIENTATIONS = frozenset((turn, reflected) for turn in range(4) for reflected in (False, True))


def layer(layout, inputs, name, purpose='drawing'):
    entry = inputs.layers[name]
    return layout.layer(entry['gds_layer'], entry['purposes'][purpose])


def dimensions(inputs, params):
    return tuple(Fraction(str(params[k])) / (1 if k == 'N' else inputs.dbu_nm) for k in KEYS)


def write_single(db, inputs, path, fault=None, *, b_wide_box=None):
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell('TOP')
    coil = api.create(layout, 'ind_spiral', DEFAULT)
    top.insert(db.CellInstArray(coil.cell_index(), db.Trans()))
    # A GDS read with the PCell library registered can regenerate the coil.
    # Write the B-route geometry flat so its pair check sees the stored shapes.
    if fault or b_wide_box is not None:
        top.flatten(True)
    span, w, gap, n = map(int, dimensions(inputs, DEFAULT))
    h = w // 2
    y = n * (w + gap)

    def shapes(name, purpose='drawing'):
        return top.shapes(layer(layout, inputs, name, purpose))

    if fault == 'missing_marker':
        shapes('inductor').clear()
    elif fault == 'duplicate_marker':
        shapes('inductor').insert(db.Box(0, 0, span, span))
    elif fault == 'undersize_marker':
        shapes('inductor').clear()
        edge = span - int(inputs.grid)
        shapes('inductor').insert(db.Box(0, 0, edge, edge))
    elif fault == 'missing_via':
        shapes('via9').clear()
    elif fault == 'extra_via':
        shapes('via9').insert(db.Box(0, y, w, y+w))
    elif fault == 'misplaced_via':
        cut, = shapes('via9').each()
        cut.transform(db.Trans(0, int(inputs.grid)))
    elif fault == 'turn_bridge':
        shapes('metal10').insert(db.Box(span//2, 0, span//2+w, w+gap))
    elif fault == 'foreign_branch':
        shapes('metal10').insert(db.Box(span, span//2, span+w, span//2+w))
    elif fault == 'lower_layer_tap':
        shapes('via8').insert(db.Box(0, y, w, y+w))
    elif fault == 'truncated_lead':
        material = db.Region(shapes('metal9')) - db.Region(db.Box(-h, y, 0, y+w))
        shapes('metal9').clear()
        shapes('metal9').insert(material)
    elif fault == 'fractured':
        # Re-tile the *union*, cutting through bends, the landing and marker.
        for name in ('metal10', 'metal9', 'via9', 'inductor'):
            drawing = shapes(name)
            mask = db.Region(drawing).merged()
            drawing.clear()
            for x in range(-w-h, span, w):
                drawing.insert(mask & db.Region(db.Box(x, 0, x+w, span)))
        for name in ('metal9', 'metal10'):
            shapes(name, 'pin').clear()

    # Attach A to a remote metal9 label through ordinary unmarked M10/via9.
    shapes('metal10').insert(db.Box(-5*w, 0, 0, w))
    shapes('via9').insert(db.Box(-5*w, 0, -4*w, w))
    shapes('metal9').insert(db.Box(-6*w, 0, -4*w, w))
    shapes('metal9', 'label').insert(db.Text('P', -6*w+h, h))
    if b_wide_box is None:
        shapes('text').insert(db.Text('Q', 0, y+h))
    else:
        # The neck overlaps the B stub and the wide route. Q lies beyond
        # the neck, so it can name the B terminal only through that metal.
        shapes('metal9').insert(db.Box(-2*w, y, 0, y+w))
        shapes('metal9').insert(b_wide_box)
        shapes('text').insert(db.Text('Q', -5*w//2, y+h))
    if fault == 'exterior_bypass':
        shapes('metal9').insert(db.Box(-5*w, 0, -4*w, y+w))
        shapes('metal9').insert(db.Box(-5*w, y, 0, y+w))
    elif fault == 'ambiguous_text':
        # Bring B over A's exterior M10 route. A generic label at the
        # crossing would short two physical nets if checked before the cut.
        shapes('metal9').insert(db.Box(-2*w, 0, -w, y+w))
        shapes('metal9').insert(db.Box(-2*w, y, 0, y+w))
        shapes('text').insert(db.Text('CROSS', -2*w+h, h))
    layout.write(str(path))


def check_b_route_pair(db, inputs, remote, at_marker, wide_box):
    expected = db.Layout()
    expected.read(str(remote))
    actual = db.Layout()
    actual.read(str(at_marker))
    metal9 = expected.top_cell().shapes(layer(expected, inputs, 'metal9'))
    wide_shape, = (shape for shape in metal9.each() if shape.is_box() and shape.box == wide_box)
    # Extend the remote box in memory and compare the complete flat layouts,
    # including text and pin layers, with zero coordinate tolerance.
    wide_shape.box = db.Box(wide_box.left, wide_box.bottom, 0, wide_box.top)
    assert db.LayoutDiff().compare(expected, actual, 0, 0), 'B route pair differs beyond the wide metal9 extension'


def write_placed(db, inputs, path, parameters, *, shared=False):
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell('TOP')
    records, cards, ports = [], [], []
    b_points = []
    step = 3 * max(int(dimensions(inputs, params)[0]) for params in parameters)
    for i, params in enumerate(parameters):
        _, width, gap, turns = map(int, dimensions(inputs, params))
        # In the two-device circuit the B exits both face down. Join them
        # outside the two markers. The range matrix visits all eight frames.
        rotation, mirror = (1, bool(i)) if shared else (i % 4, bool(i % 8 >= 4))
        place = db.Trans(rotation, mirror, step*i, 0)
        variant = api.create(layout, 'ind_spiral', params)
        top.insert(db.CellInstArray(variant.cell_index(), place))
        a, b = f'P{i}', ('LINK' if shared else f'Q{i}')
        for metal, net, y in [('metal10', a, width//2), ('metal9', b, width//2 + turns*(width+gap))]:
            point = place * db.Point(0, y)
            if shared and net == b:
                b_points.append(point)
            else:
                top.shapes(layer(layout, inputs, metal, 'label')).insert(db.Text(net, point.x, point.y))
            if net not in ports:
                ports.append(net)
        records.append((*dimensions(inputs, params), a, b))
        terms = ' '.join(f'{k}={params[k]}' for k in KEYS)
        cards.append(f'XL{i} {a} {b} ind_spiral {terms}')
    if shared:
        width = int(dimensions(inputs, parameters[0])[1])
        wires = top.shapes(layer(layout, inputs, 'metal9'))
        for p in b_points:
            wires.insert(db.Box(p.x-width//2, -3*width, p.x+width//2, 0))
        left, right = sorted(p.x for p in b_points)
        wires.insert(db.Box(left, -3*width, right, -2*width))
        top.shapes(layer(layout, inputs, 'metal9', 'label')).insert(db.Text('LINK', (left+right)//2, -5*width//2))
    layout.write(str(path))
    return '\n'.join(['.subckt TOP '+' '.join(ports), *cards, '.ends', '']), records


def compare_orientations(observed):
    """Count (quarter-turns, reflection) pairs and find gaps across the matrix."""
    counts = Counter(observed)
    return counts, sorted(REQUIRED_ORIENTATIONS - counts.keys())


def check_range_orientations(db, inputs, path):
    layout = db.Layout()
    layout.read(str(path))
    marker = layer(layout, inputs, 'inductor')
    observed = []
    for instance in layout.cell('TOP').each_inst():
        if instance.cell.shapes(marker).is_empty():
            continue
        transform = instance.cplx_trans
        assert transform.angle in (0, 90, 180, 270), (path.stem, 'non-quarter-turn spiral', transform)
        observed.extend([(int(transform.angle) // 90, transform.is_mirror())] * instance.size())

    counts, missing = compare_orientations(observed)
    total = sum(counts.values())
    assert not missing, f'{path.stem}: missing spiral orientations {missing} across {total} placements'
    without_reflections = [(turn, False) for turn, _ in observed]
    _, control_missing = compare_orientations(without_reflections)
    assert control_missing == [(turn, True) for turn in range(4)], (path.stem, control_missing)
    assert compare_orientations(observed) == (counts, []), f'{path.stem}: orientation readback changed'
    return dict(range_instances=total,
                range_orientation_counts=[dict(quarter_turns=turn, reflected=reflected, count=count)
                                          for (turn, reflected), count in sorted(counts.items())],
                range_orientation_control_missing=control_missing)


def compare(db, path, name, reference, expected_exit, expected_records, expected_nets):
    source = path.with_name(name+'.spice')
    source.write_text(reference)
    report = path.with_name(name+'.lvsdb')
    report.unlink(missing_ok=True)
    result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--layout', str(path),
                             '--netlist', str(source), '--cell', 'TOP', '--report', str(report)],
                            capture_output=True, text=True)
    path.with_name(name+'.log').write_text(result.stdout+'\n'+result.stderr)
    assert result.returncode == expected_exit, (name, result.stdout, result.stderr)
    database = db.LayoutVsSchematic()
    database.read(str(report))
    physical = database.netlist().top_circuit()
    records = []
    for device in physical.each_device():
        assert device.device_class().name == 'ind_spiral', name
        records.append(tuple(device.parameter(k) for k in KEYS)
                       + tuple(device.net_for_terminal(t).name for t in ('A', 'B')))
    assert sorted(records) == sorted(expected_records), (name, records, expected_records)
    assert sorted(net.name for net in physical.each_net()) == sorted(expected_nets), name


def refused(path, cause, source):
    # The public CLI abbreviates tool errors. Inspect the original stderr
    # from the same analog run() invocation to distinguish recognition faults.
    report = path.with_suffix('.lvsdb')
    report.unlink(missing_ok=True)
    try:
        cli.run(path, source, report, executable('klayout'))
    except cli.CLIError as error:
        failure = error.__cause__
        assert isinstance(failure, subprocess.CalledProcessError), (path.stem, error)
        path.with_suffix('.log').write_text(failure.stderr)
        if cause.startswith('IND_'):
            causes = [line for line in failure.stderr.splitlines() if line.startswith('IND_CAUSE ')]
            assert causes == ['IND_CAUSE '+cause], (path.stem, causes)
        else:
            assert cause in failure.stderr, (path.stem, failure.stderr)
        assert not report.exists(), path.stem
    else:
        raise AssertionError('Compared invalid spiral: '+path.stem)


def run(out):
    import klayout.db as db

    out.mkdir(parents=True, exist_ok=True)
    inputs = Inputs()
    api.register(db, ROOT)
    default = dimensions(inputs, DEFAULT)
    records = [(*default, 'P', 'Q')]
    layout = out/'single.gds'
    write_single(db, inputs, layout)
    for name, text, code in [('single', REFERENCE, 0), ('swapped', REFERENCE.replace('Xcoil P Q', 'Xcoil Q P'), 1),
                             ('wrong_gap', REFERENCE.replace('S=800', 'S=802.5'), 1)]:
        compare(db, layout, name, text, code, records, ['P', 'Q'])
    for name, code, devices, nets in [
            ('fractured', 0, records, ['P', 'Q']),
            ('missing_marker', 1, [], ['P,Q']),
            ('exterior_bypass', 1, [(*default, 'P,Q', 'P,Q')], ['P,Q'])]:
        path = out/(name+'.gds')
        write_single(db, inputs, path, name)
        compare(db, path, name, REFERENCE, code, devices, nets)

    for name, params in [('pair', [DEFAULT, dict(DEFAULT, DOUT=40002.5, S=802.5, N=3)]),
                         ('range', [row.parameters for row in samples() if not row.reason])]:
        path = out/(name+'.gds')
        text, devices = write_placed(db, inputs, path, params, shared=name == 'pair')
        if name == 'range':
            range_counts = check_range_orientations(db, inputs, path)
        compare(db, path, name, text, 0, devices, {net for row in devices for net in row[-2:]})

    source = out/'reference.json'
    source.write_text(netlist_ref.dumps(netlist_ref.parse(REFERENCE, 'TOP')[0]))

    _, w, gap, n = map(int, default)
    y = n * (w + gap)
    grid = int(inputs.grid)
    remote = out/'b_wide_remote.gds'
    at_marker = out/'b_wide_at_marker.gds'
    wide_box = db.Box(-3*w, y-grid, -w, y+w+grid)
    write_single(db, inputs, remote, b_wide_box=wide_box)
    write_single(db, inputs, at_marker, b_wide_box=db.Box(-3*w, y-grid, 0, y+w+grid))
    check_b_route_pair(db, inputs, remote, at_marker, wide_box)
    compare(db, remote, remote.stem, REFERENCE, 0, records, ['P', 'Q'])
    refused(at_marker, 'IND_FOREIGN_EXIT', source)

    faults = {'duplicate_marker': 'IND_OVERLAPPING_MARKERS', 'missing_via': 'IND_VIA9_LANDING',
              'extra_via': 'IND_VIA9_LANDING', 'misplaced_via': 'IND_VIA9_LANDING',
              'undersize_marker': 'IND_OUT_OF_RANGE_DOUT', 'turn_bridge': 'IND_WINDING',
              'foreign_branch': 'IND_FOREIGN_EXIT', 'lower_layer_tap': 'IND_FOREIGN_VIA',
              'truncated_lead': 'IND_TERMINAL_EXIT',
              'ambiguous_text': 'Ambiguous generic text label touches multiple physical nets'}
    for name, cause in faults.items():
        path = out/(name+'.gds')
        write_single(db, inputs, path, name)
        refused(path, cause, source)
    return dict(matches=5, mismatches=4, recognition_refusals=len(faults)+1, **range_counts)
