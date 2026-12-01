# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Saved IO coupons and their independently wired guarded-X references."""
from dataclasses import dataclass
from pathlib import Path
import random

from generators.pex.coefficients import Coefficients
from generators.pcells.tapvia import Inputs
from generators.pcells.thkox import DEVICES, contracts, thkox


MEASURED = 'XN'
DRAIN = 'DN'
REFERENCE = 'VSS'
LENGTHS = (20, 70)


@dataclass(frozen=True)
class Unit:
    name: str
    device: str
    width: float
    length: float
    mode: str
    nets: tuple[str, str, str, str]
    rotation: int = 0
    mirror: bool = False


@dataclass(frozen=True)
class Coupon:
    gds: Path
    schematic: Path
    units: tuple[Unit, ...]
    pins: tuple[str, ...]


def layer(layout, inputs, name, purpose='drawing'):
    row = inputs.layers[name]
    return layout.layer(row['gds_layer'], row['purposes'][purpose])


def save(db, layout, path):
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


def box(db, rectangle):
    return db.Box(rectangle.x1, rectangle.y1, rectangle.x2, rectangle.y2)


def label(db, layout, top, inputs, layer_name, net, point):
    top.shapes(layer(layout, inputs, layer_name, 'label')).insert(db.Text(net, db.Trans(point.x, point.y)))


def draw_extension(db, layout, top, inputs, landing, squares):
    """Draw a straight M1 strip between identical end treatments."""
    grid = int(inputs.grid)
    width = int(inputs.rule('METAL1.1'))
    size = int(inputs.value('cut_size', 'via1'))
    x = landing.center().x // grid * grid
    y = landing.bottom - squares * width
    # The upper edge of the lower via pad is the start of the extension.
    # The pad offset is measured using the installed enclosure rule.
    cut = (x, y, x + size, y + size)
    pad = tuple(map(int, inputs.landing('metal1', [('via1', cut)])))
    cut_bottom = y - (pad[3] - y)
    cut = (x, cut_bottom, x + size, cut_bottom + size)
    for name in ('metal1', 'metal2'):
        pad = db.Box(*map(int, inputs.landing(name, [('via1', cut)])))
        top.shapes(layer(layout, inputs, name)).insert(pad)
    assert landing.left <= x <= x + width <= landing.right
    top.shapes(layer(layout, inputs, 'metal1')).insert(db.Box(x, y, x + width, landing.bottom))
    top.shapes(layer(layout, inputs, 'via1')).insert(db.Box(*cut))
    # Continue M2 past the cut to give the via a finite M2 branch.
    m2_width = int(inputs.rule('METAL2.1'))
    lead = db.Box(pad.left, pad.bottom - 4 * m2_width, pad.left + m2_width, pad.bottom)
    top.shapes(layer(layout, inputs, 'metal2')).insert(lead)
    label(db, layout, top, inputs, 'metal2', DRAIN, db.Point(lead.left, lead.bottom))
    return db.Box(x, y, x + width, landing.bottom)


def sample_units(kit):
    inputs = Inputs(kit)
    devices = contracts(kit)
    rng = random.Random(677)
    step = inputs.grid * inputs.dbu_nm
    for device in DEVICES:
        bounds = devices[device]['parameters']['W']
        low, high = (int(bounds[key] / step) for key in ('min', 'max'))
        for length in devices[device]['parameters']['L']['values']:
            interior = rng.sample(range(low + 1, high), 2)
            for grid_index in (low, (low + high) // 2, high, *interior):
                for mode in ('tied', 'separate'):
                    yield device, float(grid_index * step), length, mode


def fixtures(work, kit):
    from klayout import db

    inputs = Inputs(kit)
    all_units = list(sample_units(kit))
    compact = (
        Unit(MEASURED, 'nfet_thkox', 1000, 180, 'tied', (DRAIN, 'GN', REFERENCE, REFERENCE)),
        Unit('XP', 'pfet_thkox', 1000, 1800, 'tied', ('DP', 'GP', 'VDDIO', 'VDDIO')),
    )
    bank = []
    for i, (device, w, l, mode) in enumerate(all_units):
        terms = 'DGSS' if mode == 'tied' else 'DGSB'
        nets = tuple(f'{term}{i}' for term in terms)
        if i == 0:
            nets = (*nets[:2], REFERENCE, REFERENCE)
        bank.append(Unit(f'X{i}', device, w, l, mode, nets, i % 4, bool(i % 2)))
    cases = {}
    for squares in LENGTHS:
        cases[squares] = draw(db, work, f'lead-{squares}', inputs, compact, squares=squares, flat=squares == 20)
    cases['bank'] = draw(db, work, 'sampled', inputs, bank, squares=None, flat=False)
    return cases


def draw(db, work, name, inputs, units, *, squares, flat):
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm) / 1000
    top = layout.create_cell('TOP')
    ports = {}
    pitch = int(2 * Coefficients().environment('metal2')[0]['cutoff'] / inputs.dbu_nm)
    for index, unit in enumerate(units):
        drawn = thkox(unit.device, W=unit.width, L=unit.length, NF=1, M=1, body=unit.mode, root=inputs.root)
        cell = layout.create_cell(unit.name)
        transform = db.Trans(unit.rotation, unit.mirror, index * pitch, 0)
        top.insert(db.CellInstArray(cell.cell_index(), transform))
        for rectangle in drawn.rectangles:
            cell.shapes(layout.layer(rectangle.layer, rectangle.datatype)).insert(box(db, rectangle))
        for term, net in zip('DGSB', unit.nets, strict=True):
            if term == 'S' and unit.mode == 'tied':
                continue
            landing, = drawn.terminals[term]
            actual = box(db, landing).transformed(transform)
            assert net not in ports
            ports[net] = None
            if squares and unit.name == MEASURED and term == 'D':
                draw_extension(db, layout, top, inputs, actual, squares)
            else:
                point = actual.center()
                grid = int(inputs.grid)
                point = db.Point(point.x // grid * grid, point.y // grid * grid)
                label(db, layout, top, inputs, 'metal1', net, point)
    if flat:
        top.flatten(True)
    path = work/f'{name}.gds'
    schematic = path.with_suffix('.spice')
    save(db, layout, path)
    models = contracts(inputs.root)
    lines = ['.subckt TOP ' + ' '.join(ports)]
    for unit in units:
        model = models[unit.device]['spice_wrapper']
        lines.append(f"{unit.name} {' '.join(unit.nets)} {model} "
                     f"w={unit.width:g}n l={unit.length:g}n nf=1 m=1")
    schematic.write_text('\n'.join([*lines, '.ends TOP', '']))
    return Coupon(path, schematic, tuple(units), tuple(ports))


def wire_only_pair(work, kit):
    """Use the same route ends with no active, well or poly."""
    from klayout import db

    inputs = Inputs(kit)
    unit = thkox('nfet_thkox', W=1000, L=180, NF=1, M=1, root=kit)
    drain, = unit.terminals['D']
    source, = unit.terminals['S']
    body, = unit.terminals['B']
    strap_y = max(source.y1, body.y1)
    paths = {}
    for squares in LENGTHS:
        layout = db.Layout()
        layout.dbu = float(inputs.dbu_nm) / 1000
        top = layout.create_cell('WIRE')
        metal = top.shapes(layer(layout, inputs, 'metal1'))
        for landing in (drain, source, body):
            metal.insert(box(db, landing))
        metal.insert(db.Box(body.x1, strap_y, source.x2, strap_y + int(inputs.rule('METAL1.1'))))
        label(db, layout, top, inputs, 'metal1', REFERENCE, db.Point(body.x1, body.y1))
        draw_extension(db, layout, top, inputs, box(db, drain), squares)
        path = work/f'wire-{squares}.gds'
        save(db, layout, path)
        paths[squares] = path
    return paths
