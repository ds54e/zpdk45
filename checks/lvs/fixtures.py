# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry from project PCells plus plain metal rectangles; no native imports."""
import json
import re
from dataclasses import replace
from generators.pcells import tap, via_stack
from generators.pcells.tapvia import Inputs


def cases():
    inputs = Inputs()
    stack = via_stack(bottom='metal1', top=4, rows=2, columns=2)
    def shifted(shapes, dx=0, dy=0):
        return [replace(s, x1=s.x1+dx, x2=s.x2+dx, y1=s.y1+dy, y2=s.y2+dy) for s in shapes]
    def landing(shapes, name):
        number = inputs.layers[name]['gds_layer']
        return next(s for s in shapes if s.layer == number)
    def label(shapes, name, text):
        s = landing(shapes, name)
        return (name, text, (s.x1+s.x2)//2, (s.y1+s.y2)//2)
    first = shifted(stack, 100000, 100000)
    second = shifted(stack, 120000, 100000)
    p1labels = [label(first, 'metal1', 'A'), label(first, 'metal4', 'B')]
    taps = shifted(tap(kind='ptap', W=1000, L=1000), 100000, 100000)
    ntaps = shifted(tap(kind='ntap', W=1000, L=1000), 120000, 100000)
    p2labels = [label(taps, 'metal1', 'VSS'), label(ntaps, 'metal1', 'VDD')]
    # Every fixture has density fill disconnected from the labelled structures.
    # Its 100 um square extent makes the existing DRC density windows explicit.
    tile=next(r['conditions']['window_nm'] for r in inputs.rules if r['kind']=='density_min')
    fill = []
    scale = inputs.dbu_nm
    for row in inputs.stack:
        if row['type'] == 'conductor' and 'label' in inputs.layers[row['layer']]['purposes']:
            for lo, hi in ((0, tile/4), (3*tile/4, tile)):
                fill.append(inputs.rectangle(row['layer'], (0, lo/scale, tile/scale, hi/scale)))
    def case(name, shapes, labels, pins, groups, positive):
        return dict(name=name, shapes=shapes+fill, labels=labels, pins=pins,
                    intended_groups=groups, positive=positive)
    p3labels = [label(first, 'metal1', 'A1'), label(first, 'metal4', 'B1'),
                label(second, 'metal1', 'A2'), label(second, 'metal4', 'B2')]
    a, b = landing(first, 'metal2'), landing(second, 'metal2')
    bridge = inputs.rectangle('metal2', (a.x1, a.y1, b.x2, a.y2))
    cut = inputs.layers['via2']['gds_layer']
    return [case('P1', first, p1labels, ['A','B'], [['A','B']], True),
            case('P2', taps+ntaps, p2labels, ['VSS','VDD'], [['VSS'],['VDD']], True),
            case('P3', first+second, p3labels, ['A1','B1','A2','B2'], [['A1','B1'],['A2','B2']], True),
            case('N1', [s for s in first if s.layer != cut], p1labels, ['A','B'], [['A','B']], False),
            case('N2', first+second+[bridge], p3labels, ['A1','B1','A2','B2'], [['A1','B1'],['A2','B2']], False),
            case('N3', first+second, p3labels, ['A1','B1','A2','B2'], [['A1'],['B1','A2','B2']], False),
            case('N4', taps+ntaps, [p2labels[0], label(taps, 'metal1', 'VDD')],
                 ['VSS','VDD'], [['VSS'],['VDD']], False)]



def generic_label_cases():
    """M1 controls: same physical net is valid; an open must fail closed."""
    fixtures = {case['name']: case for case in cases()}
    inputs = Inputs()
    first = fixtures['P1']
    # Both generic labels sit in the common metal1/metal4 landing footprint.
    lower = next(shape for shape in first['shapes']
                 if shape.layer == inputs.layers['metal1']['gds_layer'])
    upper = next(shape for shape in first['shapes']
                 if shape.layer == inputs.layers['metal4']['gds_layer'])
    x = (max(lower.x1, upper.x1) + min(lower.x2, upper.x2)) // 2
    y = (max(lower.y1, upper.y1) + min(lower.y2, upper.y2)) // 2
    labels = [('text', 'A', x, y), ('text', 'B', x, y)]
    return [dict(first, name='G1', labels=labels, generic_labels=True),
            dict(fixtures['N1'], name='G2', labels=labels, generic_labels=True)]

def write_layout(case, path):
    import klayout.db as db
    inputs = Inputs()
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    cell = layout.create_cell(case['name'])
    for s in case['shapes']:
        cell.shapes(layout.layer(s.layer, s.datatype)).insert(db.Box(s.x1,s.y1,s.x2,s.y2))
    for name, text, x, y in case['labels']:
        layer = inputs.layers[name]
        cell.shapes(layout.layer(layer['gds_layer'], layer['purposes']['drawing' if case.get('generic_labels') else 'label'])).insert(db.Text(text, db.Trans(x,y)))
    layout.write(str(path))


def reference_spec(case):
    """Explicit expected partition, independent of actual geometry."""
    groups = case['intended_groups']
    labels = [label for group in groups for label in group]
    if (not groups or any(not group for group in groups)
            or any(not isinstance(label, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9_]*', label) for label in labels)
            or len(labels) != len(set(labels)) or set(labels) != set(case['pins'])):
        raise ValueError('Expected partition must contain every declared pin exactly once')
    return dict(schema_version=1, circuit=case['name'], expected_nets=groups)


def write_reference(case, path):
    path.write_text(json.dumps(reference_spec(case), sort_keys=True, indent=2)+'\n')
