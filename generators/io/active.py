# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate fixed-cell views for the banked IO library."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from dataclasses import replace

from generators.pcells.tapvia import ROOT
from generators.symbols import generate as symbols, io as io_symbols

from generators.io.active_circuits import PADS
from generators.io.active_layout import pad_layout, shifter_layout
from generators.io.catalog import BANKS, CELLS, LEGACY_CELLS, Kind
from generators.io.cells import Diode, _pad_class, build
from generators.io.frame import SUPPLIES
from generators.io.segmented import Bank as TrackBank, Spec as TrackSpec, build_cell as tracks
from generators.io.shifters import CIRCUITS, device_line, render
from generators.io.views import cdl, lef, write_gds

LIBRARY = 'zpdk45_io_banked'
SPECS = {name: spec for name, spec in CELLS.items() if name not in LEGACY_CELLS}
LOW_SIGNAL_BINDINGS = {'IO_IN_C': 'IO_IN', 'IO_OUT_C': 'IO_OUT', 'IO_BIDIR_C': 'IO_BIDIR'}
PHYSICAL = frozenset((Kind.CORNER, Kind.FILLER, Kind.BREAKER, Kind.RAIL_CLAMP))
LOGIC = (*LOW_SIGNAL_BINDINGS, *PADS, *CIRCUITS)
DIMENSIONS = {name: (spec.pitches, _pad_class(spec), spec.plate) for name, spec in SPECS.items()}
USES = {pin.name: pin.use for spec in SPECS.values() for pin in spec.terminals}


def _rebind(base, name, binding):
    def node(net):
        return binding.get(net, net)

    devices = []
    for d in base.devices:
        if isinstance(d, Diode):
            devices.append(replace(d, name=node(d.name), anode=node(d.anode), cathode=node(d.cathode)))
        else:
            devices.append(replace(d, drain=node(d.drain), gate=node(d.gate),
                                   source=node(d.source), body=node(d.body)))
    return replace(base, name=name, devices=tuple(devices),
                   terminals=tuple(replace(p, name=node(p.name)) for p in base.terminals),
                   labels=tuple((layer, dtype, node(net), x, y) for layer, dtype, net, x, y in base.labels))


def master(name, *, root=ROOT):
    spec = SPECS[name]
    if name in PADS:
        return pad_layout(PADS[name], root=root)
    if name in CIRCUITS:
        return shifter_layout(CIRCUITS[name], root=root)
    if spec.kind == Kind.BREAKER:
        rails = [TrackBank(bank.name, supply.name, ret.name, BANKS[bank].nominal_supply_v)
                 for bank, (ret, supply) in zip(spec.banks, (spec.terminals[:2], spec.terminals[2:]), strict=True)]
        return tracks(TrackSpec(name, *rails, None), root=root)
    bank, = spec.banks
    binding = dict(zip(SUPPLIES, BANKS[bank].rails, strict=True))
    if spec.feeds:
        base, = (f'IO_{role}' for role, net in binding.items() if net == spec.feeds)
    elif name in LOW_SIGNAL_BINDINGS:
        base = LOW_SIGNAL_BINDINGS[name]
    elif spec.kind == Kind.RAIL_CLAMP:
        base = 'IO_FILL_1'
    else:
        base = name.rsplit('_', 1)[0]
    return _rebind(build(base, root=root), name, binding)


def circuit_cdl(cell, contracts, *, root=ROOT):
    name = cell.name
    if name in CIRCUITS:
        return render(CIRCUITS[name], contracts, cdl=True, root=root)
    text = cdl(cell)
    if name in PADS:
        cards = [device_line(d, contracts, cdl=True, root=root) for d in PADS[name].devices]
        text = text.replace(f'.ends {name}', '\n'.join((*cards, f'.ends {name}')))
    return text


def logic_view(name):
    spec = SPECS[name]
    lines = [f'module {name}({", ".join(spec.pin_order)});']
    lines.extend(f'  {pin.direction.value.lower()} {pin.name};' for pin in spec.terminals)
    if name in CIRCUITS or name.startswith('IO_IN_'):
        lines.append('  assign Y = ' + ('A;' if name in CIRCUITS else 'PAD;'))
    elif name.startswith('IO_OUT_'):
        lines.append('  assign PAD = A;')
    elif name.startswith('IO_BIDIR_'):
        lines.extend(("  assign PAD = OE ? A : 1'bz;", '  assign Y = PAD;'))
    else:
        raise ValueError(f'{name}: no functional logic interface')
    return '\n'.join((*lines, 'endmodule', ''))


def install(out, *, root=ROOT):
    """Write the banked IO library under the requested output directory."""
    out = Path(out)
    contracts = symbols.all_contracts(root)
    if not {'nfet_thkox', 'pfet_thkox'} <= contracts.keys():
        raise ValueError('The banked IO library requires thick-oxide device contracts')
    cells = {name: master(name, root=root) for name in SPECS}
    library = out/'libs.ref'/LIBRARY
    symbol_dir = out/'libs.tech/xschem/zpdk45'
    for directory in (symbol_dir, *(library/view for view in ('gds', 'lef', 'cdl', 'spice', 'verilog'))):
        directory.mkdir(parents=True, exist_ok=True)
    netlists, logic = {}, []
    for name, cell in cells.items():
        spec = SPECS[name]
        if tuple(p.name for p in cell.terminals) != spec.pin_order:
            raise ValueError(f'{name}: drawing pin order disagrees with the catalog')
        write_gds(cell, library/'gds'/f'{name}.gds', root=root, library=LIBRARY)
        text = circuit_cdl(cell, contracts, root=root)
        (library/'cdl'/f'{name}.cdl').write_text(text)
        netlists[name] = text
        (library/'lef'/f'{name}.lef').write_text(
            lef((cell,), root=root, specs=DIMENSIONS, uses=USES, cdls=netlists))
        if spec.kind not in PHYSICAL:
            symbol = io_symbols.shifter(name) if spec.kind == Kind.SHIFTER else io_symbols.pad(name)
            (symbol_dir/f'{name}.sym').write_text(symbol)
        if name in LOGIC:
            model = logic_view(name)
            (library/'verilog'/f'{name}.v').write_text(model)
            logic.append(model)
        if name in PADS or name in CIRCUITS:
            circuit = (PADS | CIRCUITS)[name]
            (library/'spice'/f'{name}.spice').write_text(render(circuit, contracts, root=root))
    (library/'lef'/f'{LIBRARY}.lef').write_text(
        lef(cells.values(), root=root, specs=DIMENSIONS, uses=USES, cdls=netlists))
    (library/'cdl'/f'{LIBRARY}.cdl').write_text(''.join(netlists.values()))
    (library/'verilog'/f'{LIBRARY}.v').write_text('\n'.join(logic))
    return cells


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    install(parser.parse_args().out)
