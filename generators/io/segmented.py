# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Private passive cells for the proposed two-bank IO interface."""
from dataclasses import dataclass, replace
import math
from pathlib import Path
import re

from generators.pcells.tapvia import ROOT

from .cells import SPECS, Cell, Pin, Port, build
from .frame import RAIL_METAL, SUPPLIES, Frame
from .logic import LOGIC_PORTS
from .views import cdl, lef, write_gds

LIBRARY = 'zpdk45_io_segmented'


@dataclass(frozen=True)
class Bank:
    name: str
    supply: str
    return_net: str
    nominal_v: float

    @property
    def rails(self):
        return self.return_net, self.supply


BANKS = (Bank('CORE', 'VDDC', 'VSSC', 1.0), Bank('IO', 'VDDIO', 'VSSIO', 1.8))


@dataclass(frozen=True)
class Spec:
    name: str
    left: Bank
    right: Bank
    base: str | None
    plate: str | None = None

    @property
    def dimensions(self):
        sites, subclass, _ = SPECS[self.base] if self.base else (1, 'SPACER', None)
        return sites, subclass, self.plate


def catalog(banks=BANKS):
    try:
        low, high = banks
    except (TypeError, ValueError):
        raise ValueError('Expected exactly two Bank objects') from None
    banks = (low, high)
    if not all(isinstance(bank, Bank) for bank in banks):
        raise ValueError('Expected exactly two Bank objects')
    try:
        finite_voltages = all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                              for v in (low.nominal_v, high.nominal_v))
    except OverflowError:
        finite_voltages = False
    if not finite_voltages or not 0 < low.nominal_v < high.nominal_v:
        raise ValueError('Expected positive finite nominal voltages in increasing order')
    if low.name == high.name or len({*low.rails, *high.rails, 'ANA', 'AUX'}) != 6:
        raise ValueError('The two banks need distinct names and four distinct rail pins')
    if any(not re.fullmatch(r'[A-Z][A-Z0-9_]*', name) for bank in banks for name in (bank.name, *bank.rails)):
        raise ValueError('Expected uppercase bank and rail identifiers')
    for net in (*low.rails, *high.rails):
        # The shared LEF writer gives these pin and master names special roles.
        if net in ('PAD', 'CORNER') or net.startswith('CORNER_') or f'IO_{net}' in LOGIC_PORTS:
            raise ValueError(f'Reserved rail identifier {net}')
    specs = []
    for bank in banks:
        for net, base in zip(bank.rails, SUPPLIES, strict=True):
            specs.append(Spec(f'IO_{net}', bank, bank, f'IO_{base}', net))
        for base in ('IO_CORNER', 'IO_FILL_1', 'IO_FILL_5'):
            specs.append(Spec(f'{base}_{bank.name}', bank, bank, base))
    specs += [
        Spec(f'IO_AUX_{low.name}', low, low, 'IO_CVDD', 'AUX'),
        Spec(f'IO_ANA_{high.name}', high, high, 'IO_ANA', 'ANA'),
        Spec(f'IO_BREAK_{low.name}_{high.name}', low, high, None),
        Spec(f'IO_BREAK_{high.name}_{low.name}', high, low, None),
    ]
    result = {spec.name: spec for spec in specs}
    if len(result) != len(specs):
        raise ValueError('The bank and rail identifiers produce duplicate cell names')
    return result


def breaker_gap(frame):
    # The wide tracks meet the length and width conditions of the wide
    # spacing rules. Use the largest spacing so both cut ends clear DRC.
    return max(frame.dbu(rule['value']) for rule in frame.inputs.rules
               if rule['layers'] == [RAIL_METAL] and rule['kind'] in ('space', 'wide_space'))


def _breaker(spec, frame):
    info = frame.inputs.layers[RAIL_METAL]
    gap = breaker_gap(frame)
    grid = int(frame.inputs.grid)
    left = (frame.pitch - gap) // (2 * grid) * grid
    right = left + gap
    shapes, labels, pins = [], [], []
    for bank, x1, x2 in ((spec.left, 0, left), (spec.right, right, frame.pitch)):
        for role, net in zip(SUPPLIES, bank.rails, strict=True):
            y = frame.rail_y[role]
            shape = frame.inputs.rectangle(RAIL_METAL, (x1, y, x2, y + frame.rail_width))
            shapes.append(shape)
            pins.append(Pin(net, (Port(RAIL_METAL, replace(shape, datatype=info['purposes']['pin'])),)))
            labels.append((shape.layer, info['purposes']['label'], net,
                           (x1 + x2) // (2 * grid) * grid, frame.rail_center(role)))
    return Cell(spec.name, frame.pitch, frame.pitch, tuple(shapes), tuple(labels), tuple(pins))


def build_cell(spec, *, root=ROOT):
    if spec.base is None:
        return _breaker(spec, Frame(root))
    cell = build(spec.base, root=root)
    names = dict(zip(SUPPLIES, spec.left.rails, strict=True))
    base_plate = SPECS[spec.base][2]
    if base_plate is not None:
        names[base_plate] = spec.plate
    return replace(cell, name=spec.name,
                   terminals=tuple(replace(pin, name=names[pin.name]) for pin in cell.terminals),
                   labels=tuple((layer, dtype, names[net], x, y)
                                for layer, dtype, net, x, y in cell.labels),
                   devices=tuple(replace(d, name=names[d.name],
                                         anode=names[d.anode], cathode=names[d.cathode])
                                 for d in cell.devices))


def pin_uses(banks=BANKS):
    uses = {net: use for bank in banks
            for net, use in zip(bank.rails, ('GROUND', 'POWER'), strict=True)}
    uses['AUX'] = 'POWER'
    return uses


def emit(out, *, banks=BANKS, root=ROOT):
    """Write the proposed masters in a private output directory."""
    out = Path(out)
    specs = catalog(banks)
    dimensions = {name: spec.dimensions for name, spec in specs.items()}
    cells = {name: build_cell(spec, root=root) for name, spec in specs.items()}
    uses = pin_uses(spec.left for spec in specs.values())
    # These are passive masters with their own pins, including names shared with CELLS.
    lef_args = dict(root=root, specs=dimensions, uses=uses, cell_catalog={})
    for view in ('gds', 'lef', 'cdl'):
        (out/view).mkdir(parents=True, exist_ok=True)
    for name, cell in cells.items():
        write_gds(cell, out/'gds'/f'{name}.gds', root=root, library=LIBRARY)
        (out/'lef'/f'{name}.lef').write_text(lef((cell,), **lef_args))
        (out/'cdl'/f'{name}.cdl').write_text(cdl(cell))
    (out/'lef'/f'{LIBRARY}.lef').write_text(lef(cells.values(), **lef_args))
    (out/'cdl'/f'{LIBRARY}.cdl').write_text(''.join(map(cdl, cells.values())))
    return cells
