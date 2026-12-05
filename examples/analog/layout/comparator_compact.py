# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate a flat two-row comparator GDS and its PEX placement bindings."""

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from examples.analog.layout import build as drawing
from generators.pcells import mos, tap, via_stack
from generators.pcells.tapvia import Inputs, ROOT, Rectangle
from generators.pex.layout_ports import TAP_SIZE_NM, Transform


@dataclass(frozen=True)
class Compact:
    layout: drawing.Layout
    placements: dict
    amp_jumper: Rectangle
    vss_rail: Rectangle


def build(root=ROOT):
    inputs = Inputs(root)
    design = drawing.load('comparator')
    drawing.validate(design, inputs)
    devices = {device['name']: device for device in design['devices']}
    masks, pads, placements = [], {}, {}
    m1 = inputs.layers['metal1']
    widths = {layer: int(inputs.rule(rule)) for layer, rule in
              (('metal1', 'METAL1.1'), ('metal2', 'METAL2.1'))}
    grid = int(inputs.grid)

    def center(box):
        return tuple((a + b) // (2 * grid) * grid for a, b in
                     ((box[0], box[2]), (box[1], box[3])))

    def draw(layer, box):
        shape = inputs.rectangle(layer, box)
        masks.append(shape)
        return shape

    def place(rectangles, transform):
        for shape in rectangles:
            masks.append(Rectangle(shape.layer, shape.datatype, *transform.box(shape)))

    def record(transform):
        return dict(origin_nm=[float(value * inputs.dbu_nm) for value in transform.origin],
                    rotation=transform.rotation, mirror=transform.mirror)

    def wire(a, b, layer='metal1'):
        if a[0] != b[0] and a[1] != b[1]:
            raise ValueError('Comparator routes must be Manhattan segments')
        width = widths[layer]
        inset = width // (2 * grid) * grid
        return draw(layer, (min(a[0], b[0]) - inset, min(a[1], b[1]) - inset,
                            max(a[0], b[0]) + width - inset, max(a[1], b[1]) + width - inset))

    def route(*points):
        for a, b in zip(points, points[1:]):
            wire(a, b)

    via = via_stack(bottom='metal1', top=2, rows=1, columns=1, root=root)
    lower = next(shape for shape in via if shape.layer == m1['gds_layer'])
    via_center = center((lower.x1, lower.y1, lower.x2, lower.y2))

    def bridge(a, b):
        for x, y in (a, b):
            place(via, Transform((x - via_center[0], y - via_center[1]), 0, False))
        wire(a, b, 'metal2')

    # Large devices put their diffusion contacts on the channel side. The
    # inverter gates face the channel to receive AMP and RESTORE directly.
    # Coordinates are layout track positions in integer database units.
    rows = (
        ('ptap', (-950, -900), (
            ('MBIAS', 0, 115, True), ('MTAIL', 2050, 115, True),
            ('MINP', 4100, 115, True), ('MINN', 6150, 115, True),
            ('MN1', 8200, -850, False), ('MN2', 9500, -1050, False),
        )),
        ('ntap', (3000, 2200), (
            ('MLOAD1', 4100, 885, False), ('MLOAD2', 6150, 885, False),
            ('MP1', 8200, 1900, True), ('MP2', 9500, 2300, True),
        )),
    )
    if {name for _, _, row in rows for name, *_ in row} != devices.keys():
        raise ValueError('Comparator device inventory differs from its floorplan')

    for tap_kind, tap_origin, row in rows:
        tap_transform = Transform(tap_origin, 0, False)
        body = tap(kind=tap_kind, W=TAP_SIZE_NM, L=TAP_SIZE_NM, root=root)
        place(body, tap_transform)
        tap_pad = next(shape for shape in body if shape.layer == m1['gds_layer'])
        pads[tap_kind] = center(tap_transform.box(tap_pad))
        well = inputs.tap_layers(tap_kind)['well']
        well_layer = inputs.layers[well]['gds_layer']
        wells = [tap_transform.box(next(shape for shape in body if shape.layer == well_layer))]
        for name, x, y, mirror in row:
            device = devices[name]
            transform = Transform((x, y), 0, mirror)
            geometry = mos(device['device'], root=root, **device['parameters'])
            place(geometry.rectangles, transform)
            placements['X' + name] = dict(mos=record(transform), tap=record(tap_transform))
            for terminal in ('S', 'D', 'G'):
                access, = geometry.terminals[terminal]
                pads[name, terminal] = center(transform.box(access))
            well_box, = geometry.terminals['B']
            wells.append(transform.box(well_box))
        # One continuous body well and one shared tap per row.
        draw(well, (min(b[0] for b in wells), min(b[1] for b in wells),
                    max(b[2] for b in wells), max(b[3] for b in wells)))

    def pad(device, terminal):
        return pads[device, terminal]

    vss_y, vdd_y = -3200, 6150
    vss = wire((pads['ptap'][0], vss_y), (pad('MN2', 'S')[0], vss_y))
    wire((pads['ntap'][0], vdd_y), (pad('MP2', 'S')[0], vdd_y))
    for source in (pads['ptap'], pad('MN1', 'S'), pad('MN2', 'S')):
        wire(source, (source[0], vss_y))
    for source in (pads['ntap'], pad('MP1', 'S'), pad('MP2', 'S')):
        wire(source, (source[0], vdd_y))
    # Leave space beside the gate head of each large source-connected device.
    for source, rail in ((pad('MBIAS', 'S'), vss_y), (pad('MLOAD1', 'S'), vdd_y)):
        x = source[0] - 75
        wire((x, source[1]), (x, rail))
    # Bridge the two supply branches where they cross the bias and load routes.
    for source, first, last, rail in ((pad('MTAIL', 'S'), -1950, -2750, vss_y),
                                      (pad('MLOAD2', 'S'), 4950, 5750, vdd_y)):
        a, b = (source[0], first), (source[0], last)
        wire(source, a)
        bridge(a, b)
        wire(b, (source[0], rail))

    bias = pad('MBIAS', 'G')
    wire(bias, pad('MTAIL', 'G'))
    wire(pad('MBIAS', 'D'), (pad('MBIAS', 'D')[0], bias[1]))
    tail_y = -550
    tail = (pad('MTAIL', 'D')[0], tail_y)
    wire(tail, (pad('MINN', 'S')[0], tail_y))
    for point in (pad('MTAIL', 'D'), pad('MINP', 'S'), pad('MINN', 'S')):
        wire(point, (point[0], tail_y))

    load = pad('MLOAD1', 'G')
    wire(load, pad('MLOAD2', 'G'))
    wire(pad('MINP', 'D'), (pad('MLOAD1', 'D')[0], load[1]))

    channel_y = 500
    amp = pad('MLOAD2', 'D')
    wire(amp, pad('MINN', 'D'))
    amp_gate = pad('MN1', 'G')
    wire(amp_gate, pad('MP1', 'G'))
    amp_jumper = wire((amp[0], channel_y), (amp_gate[0], channel_y))

    restore_x, output_x = 8950, 10250
    for lower_device, upper_device, x in (('MN1', 'MP1', restore_x), ('MN2', 'MP2', output_x)):
        lower_d, upper_d = pad(lower_device, 'D'), pad(upper_device, 'D')
        route(lower_d, (x, lower_d[1]), (x, upper_d[1]), upper_d)
    restore_gate = pad('MN2', 'G')
    wire(restore_gate, pad('MP2', 'G'))
    wire((restore_x, channel_y), (restore_gate[0], channel_y))

    anchors = dict(VSS=(0, vss_y), VDD=(4500, vdd_y),
                   VRAMP=pad('MINP', 'G'), VIN=pad('MINN', 'G'), IBIAS=bias,
                   CMP=(output_x, channel_y), AMP=amp, LOAD=load, TAIL=tail, RESTORE=restore_gate)
    labels = tuple((m1['gds_layer'], m1['purposes']['label'], net, *anchors[net])
                   for net in design['nets'])
    pins = tuple((m1['gds_layer'], m1['purposes']['pin'], net, *anchors[net])
                 for net in design['pins'])
    layout = drawing.Layout(design['name'], tuple(masks), labels, pins, (), ())
    return Compact(layout, dict(schema_version=1, instances=placements), amp_jumper, vss)


def write(compact, output, *, root=ROOT):
    """Write the geometry and placement data used by physical extraction."""
    output = Path(output)
    gds = output/'comparator_compact.gds'
    drawing.write_gds(compact.layout, gds, root)
    placements = output/'placements.json'
    placements.write_text(json.dumps(compact.placements, indent=2, sort_keys=True) + '\n')
    return gds, placements


def write_lvs(layout, path, *, root=ROOT):
    """Write the same masks with only formal pin labels exposed to Netgen."""
    ports = {pin[2] for pin in layout.pins}
    drawing.write_gds(replace(layout, labels=tuple(label for label in layout.labels if label[2] in ports)),
                      path, root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='Directory for GDS and placement JSON')
    args = parser.parse_args()
    write(build(), args.output)


if __name__ == '__main__':
    main()
