# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare persisted GDS, LEF and CDL ports and dimensions."""
from collections import Counter
from dataclasses import replace
from fractions import Fraction
from generators.digital.stdcells.generate import topology
from generators.pcells.tapvia import Inputs, Rectangle
from generators.klayout.netlist_ref import subcircuits, parse
from .oracle import check_lef


def read_gds(path, expected):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(path))
    tops = list(layout.top_cells())
    assert len(tops) == 1 and tops[0].name == expected.name
    cell = tops[0]
    assert cell.child_cells() == 0
    i = Inputs()
    assert Fraction(str(layout.dbu))*1000 == i.dbu_nm
    pin_purposes = {(i.layers[n]['gds_layer'], i.layers[n]['purposes']['pin']) for n in ('metal1', 'metal2')}
    rects, pins, labels = [], [], []
    for index in layout.layer_indexes():
        layer = layout.get_info(index)
        for shape in cell.shapes(index).each():
            if shape.is_text():
                text = shape.text
                labels.append((layer.layer, layer.datatype, text.string, text.x, text.y))
            else:
                assert shape.is_box(), 'Unexpected nonrectangular cell geometry'
                b = shape.box
                r = Rectangle(layer.layer, layer.datatype, b.left, b.bottom, b.right, b.top)
                target = pins if (r.layer,r.datatype) in pin_purposes else rects
                target.append(r)
    bbox = cell.bbox()
    assert bbox.left == bbox.bottom == 0
    assert (bbox.width(),bbox.height()) == (expected.width,expected.height)
    assert Counter(rects) == Counter(expected.rectangles), 'GDS drawing mismatch'
    assert Counter(pins) == Counter(expected.pins), 'GDS pin mismatch'
    assert Counter(labels) == Counter(expected.labels), 'GDS labels mismatch'
    return replace(expected, width=bbox.width(), height=bbox.height(),
                   rectangles=tuple(rects), pins=tuple(pins), labels=tuple(labels))


def check_views(gds, lef, cdl, expected):
    cell = read_gds(gds, expected)
    parsed = check_lef(lef, (cell,))
    definitions, ignored = subcircuits(cdl)
    assert not ignored and set(definitions) == {cell.name.lower()}
    ports = tuple(definitions[cell.name.lower()][1])
    expected_ports = topology(cell.name)[0]
    assert ports == expected_ports, (
        f'{cell.name} CDL terminal order mismatch '
        f'(expected {" ".join(expected_ports)}, observed {" ".join(ports)})')
    assert set(ports) == set(parsed['macros'][cell.name]['pins'])
    assert len(ports) == len(set(ports))
    spec, ignored = parse(cdl, cell.name)
    assert not ignored and len(spec['devices']) == len(cell.devices)
    return cell
