# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compact, flat routing for the seven-transistor regulator."""
from collections import defaultdict
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from examples.analog.layout.build import validate
from generators.klayout import release
from generators.pcells import mos, tap, via_stack
from generators.pcells.tapvia import Inputs, Rectangle, ROOT

# Placement order puts the amplifier output next to the pass gate. The pMOS
# and nMOS banks each share a well and a tap of the size used by layout RC extraction.
BANKS = (
    ('ntap', ('MPASS', 'MLOAD2', 'MLOAD1')),
    ('ptap', ('MREF', 'MFB', 'MTAIL', 'MBIAS')),
)
# The supply tracks sit next to their contacts on opposite ends of the same row.
TRACK_ROWS = (('VIN', 'VSS'), ('PASS_GATE',), ('LOAD',), ('TAIL',), ('IBIAS',))
LOCAL_PORTS = {'VOUT': ('MPASS', 'D'), 'VREF': ('MREF', 'G'), 'FB': ('MFB', 'G')}
TAP_SIZE_NM = 300
QUALIFIED_SIZES_SHA256 = 'faad345d7d92b9f265b340d968723f3daa535df9b423d9c7fb7ce88b738b522c'


@dataclass(frozen=True)
class Layout:
    name: str
    rectangles: tuple[Rectangle, ...]
    labels: tuple
    pins: tuple
    placements: dict
    output_cuts: tuple[Rectangle, ...]
    pass_source: Rectangle
    pass_drain: Rectangle


def translate(rect, x, y):
    return replace(rect, x1=rect.x1+x, x2=rect.x2+x, y1=rect.y1+y, y2=rect.y2+y)


def turn_pass(rect):
    # Mirror about local x, then rotate 90 degrees counterclockwise.
    return replace(rect, x1=rect.y1, x2=rect.y2, y1=rect.x1, y2=rect.x2)


def envelope(rectangles):
    return (min(r.x1 for r in rectangles), min(r.y1 for r in rectangles),
            max(r.x2 for r in rectangles), max(r.y2 for r in rectangles))


def center(low, high, grid):
    return (low + high) // (2 * grid) * grid


def transform(inputs, x, turned=False):
    return dict(origin_nm=[float(x * inputs.dbu_nm), 0], rotation=int(turned), mirror=turned)


def place(design, inputs, shapes, *, kit=ROOT):
    """Place cells left to right and extend the well across each bank."""
    selected = release.kit_version(kit/'tech')
    devices = {d['name']: d for d in design['devices']}
    if (set(devices) != {name for _, bank in BANKS for name in bank}
            or any((d['parameters']['NF'], d['parameters']['M']) != (1, 1)
                   for d in devices.values())):
        raise ValueError('Compact LDO layout requires its seven single-finger devices')
    single_well_gap = max(inputs.rule(rule) for rule in
                          ('ACTIVE.2', 'IMPLANT.1', 'POLY.2', 'WELL.3', 'METAL1.2')) + inputs.grid
    bank_gap = max(single_well_gap, inputs.rule('WELL.2') + inputs.grid)
    m1 = inputs.layers['metal1']['gds_layer']
    placements, accesses, bodies = {}, {}, []
    cursor = 0
    for kind, names in BANKS:
        polarity = 'pfet_core' if kind == 'ntap' else 'nfet_core'
        body_net, = {devices[name]['terminals']['B'] for name in names}
        well = inputs.tap_layers(kind)['well']
        well_layer = inputs.layers[well]['gds_layer']
        first_shape = len(shapes)
        for name in names:
            d = devices[name]
            if d['device'] != polarity:
                raise ValueError(f'{name} does not belong in the {kind} well')
            cell = mos(d['device'], root=inputs.root, **d['parameters'])
            turned = name == 'MPASS'
            local = tuple(map(turn_pass, cell.rectangles)) if turned else cell.rectangles
            x1, _, x2, _ = envelope(local)
            x = int(cursor - x1)
            shapes.extend(translate(rect, x, 0) for rect in local)
            placements['X'+name] = dict(mos=transform(inputs, x, turned))
            for role in 'SDG':
                access, = cell.terminals[role]
                access = turn_pass(access) if turned else access
                accesses[name, role] = translate(access, x, 0)
            cursor = x + x2 + single_well_gap

        local = tap(kind=kind, W=TAP_SIZE_NM, L=TAP_SIZE_NM, root=inputs.root)
        x1, _, x2, _ = envelope(local)
        x = int(cursor - x1)
        if selected >= (6, 0):
            tap_left = next(rect.x1 for rect in local if rect.layer == m1)
            x = max(x, int(accesses[names[-1], 'D'].x2 + inputs.rule('METAL1.6') - tap_left))
        placed = tuple(translate(rect, x, 0) for rect in local)
        shapes.extend(placed)
        bodies.append((names[-1], body_net, next(rect for rect in placed if rect.layer == m1)))
        for name in names:
            placements['X'+name]['tap'] = transform(inputs, x)
        wells = [r for r in shapes[first_shape:] if r.layer == well_layer]
        shapes.append(inputs.rectangle(well, envelope(wells)))
        cursor = x + x2 + bank_gap
    return accesses, bodies, placements


def build(design, root=ROOT, *, kit=ROOT):
    """Build the compact LDO mask for the seven qualified device parameter sets.

    Changing device sizes in design.json requires re-checking the compact
    layout and updating QUALIFIED_SIZES_SHA256.
    """
    inputs = Inputs(root)
    validate(design, inputs)
    parameters = {
        device['name']: {key: int(value) if value % 1 == 0 else value
                         for key, value in device['parameters'].items()}
        for device in design['devices']
    }
    encoded = json.dumps(parameters, sort_keys=True, separators=(',', ':'), default=str).encode()
    if hashlib.sha256(encoded).hexdigest() != QUALIFIED_SIZES_SHA256:
        raise ValueError('Compact LDO layout requires the seven qualified device parameter sets from design.json')
    grid = int(inputs.grid)
    track_nets = {net for row in TRACK_ROWS for net in row}
    if design['name'] != 'ldo' or set(design['nets']) != track_nets | LOCAL_PORTS.keys():
        raise ValueError('Unsupported compact LDO net inventory')
    shapes = []
    accesses, bodies, placements = place(design, inputs, shapes, kit=kit)
    m1 = inputs.layers['metal1']['gds_layer']
    m2 = inputs.layers['metal2']['gds_layer']
    stacks = {(rows, columns): via_stack(bottom='metal1', top=2, rows=rows, columns=columns, root=root)
              for rows, columns in ((1, 1), (2, 1), (2, 2))}
    lower_landings = {size: next(rect for rect in stack if rect.layer == m1)
                      for size, stack in stacks.items()}

    def land(rows, columns, x, y):
        lower = lower_landings[rows, columns]
        placed = tuple(translate(rect, x - lower.x1, y - lower.y1)
                       for rect in stacks[rows, columns])
        shapes.extend(placed)
        upper = next(rect for rect in placed if rect.layer == m2)
        cuts = tuple(rect for rect in placed if rect.layer not in (m1, m2))
        return upper, cuts

    # Two rows of cuts per trunk access. Keep the track pitch clear of any
    # wide-metal spacing tier that can apply to the selected track width.
    via = next(rect for rect in stacks[2, 1] if rect.layer == m2)
    track_width = via.y2 - via.y1
    track_space = max([inputs.rule('METAL2.2')] + [
        inputs.rule_dbu(rule) for rule in inputs.rules
        if rule['kind'] == 'wide_space' and 'metal2' in rule['layers']
        and track_width * inputs.dbu_nm > rule['conditions']['width_gt_nm']
    ]) + grid
    top = min(access.y1 for access in accesses.values()) - track_space
    track_y = {net: int(top - index * (track_width + track_space) - track_width)
               for index, row in enumerate(TRACK_ROWS) for net in row}

    source = accesses['MPASS', 'S']
    drain = accesses['MPASS', 'D']
    branches = defaultdict(dict)
    labels = {}
    output_cuts = ()

    def branch(net, key, access, role):
        # Limit each long local drop to the center lane or the outer edge
        # of its diffusion landing. Give the pass source and gate wider drops.
        columns = 2 if key == ('MPASS', 'S') or role == 'B' else 1
        lower = lower_landings[2, columns]
        pad_width = lower.x2 - lower.x1
        width = int(inputs.rule('METAL1.1'))
        if key in (('MPASS', 'S'), ('MPASS', 'G')):
            x = access.x1
            width = pad_width
        elif role == 'B':
            x = center(access.x1, access.x2, grid) - width // 2 // grid * grid
        elif role == 'G':
            left, right = (accesses[key[0], term] for term in 'SD')
            x = center(left.x2, right.x1, grid) - width // 2 // grid * grid
        else:
            x = access.x1 if role == 'S' else access.x2 - width
        pad_x = x - center(0, pad_width - width, grid)
        y = track_y[net]
        if x + width <= access.x1 or x >= access.x2:
            raise ValueError(f'{key} cannot reach its LDO route')
        branches[net][key], _ = land(2, columns, pad_x, y)
        shapes.append(inputs.rectangle('metal1', (x, y, x+width, access.y2)))

    for d in design['devices']:
        name = d['name']
        for role in 'SDG':
            key = (name, role)
            access = accesses[key]
            net = d['terminals'][role]
            if net in track_y:
                branch(net, key, access, role)
            elif LOCAL_PORTS.get(net) == key:
                if net == 'VOUT':
                    # Preserve the drain pad and put the four cuts next to
                    # its contact. Extend the bank away from the source.
                    lower = lower_landings[2, 2]
                    pad, output_cuts = land(2, 2, access.x2 - (lower.x2 - lower.x1), access.y1)
                else:
                    pad, _ = land(1, 1, access.x1, access.y1)
                labels[net] = (center(pad.x1, pad.x2, grid), center(pad.y1, pad.y2, grid))
            else:
                raise ValueError(f'{key} does not match a local LDO port')
    for name, net, access in bodies:
        branch(net, (name, 'B'), access, 'B')

    for net in track_y:
        landings = branches[net]
        x1, y1, x2, y2 = envelope(landings.values())
        shapes.append(inputs.rectangle('metal2', (x1, y1, x2, y2)))
        anchor = {'VIN': ('MPASS', 'S'), 'PASS_GATE': ('MPASS', 'G')}.get(net)
        landing = landings[anchor] if anchor else next(iter(landings.values()))
        labels[net] = (center(landing.x1, landing.x2, grid), center(landing.y1, landing.y2, grid))

    metal = inputs.layers['metal2']
    texts = tuple((m2, metal['purposes']['label'], net, *labels[net]) for net in design['nets'])
    pins = tuple((m2, metal['purposes']['pin'], pin, *labels[pin]) for pin in design['pins'])
    if not output_cuts:
        raise ValueError('Compact LDO layout requires a local pass drain connection')
    return Layout(design['name'], tuple(dict.fromkeys(shapes)), texts, pins,
                  placements, output_cuts, source, drain)


def write_placements(layout, path):
    """Write the MOS and tap transforms from the same placement as the mask."""
    Path(path).write_text(json.dumps(dict(schema_version=1, instances=layout.placements),
                                     indent=2, sort_keys=True)+'\n')


if __name__ == '__main__':
    import argparse

    from examples.analog.ldo import bench, generate

    parser = argparse.ArgumentParser(description='Write the regulator MOS and tap placements for PEX.')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    design = generate.load_design(generate.DESIGN, bench.load_spec())
    write_placements(build(design), args.output)
