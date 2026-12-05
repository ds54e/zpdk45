# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build a four-rail converter from the routed controller and banked IO cells."""
import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, command, write_json
from checks.mixed import ramp_ctrl_sta
from examples.analog.layout import build as analog
from examples.analog.sim.netlist import render
from generators.io import active, segmented
from generators.io.frame import Frame
from generators.top.banked_assemble import BankedAssembly, ring
from generators.top.description import Placement, ROTATIONS


TOP = 'CONVERTER_DUAL_DOMAIN'
GDS = 'converter_dual_domain.gds'
CDL = 'converter_dual_domain.cdl'
DEFAULT_PDK = ROOT/'build/pdk'
INPUTS = ('clk', 'rst_n', 'start')
OUTPUTS = ('data0', 'data1', 'data2', 'data3', 'done', 'ramp_en')
ANALOG = {'vin': 'VIN', 'vramp': 'VRAMP', 'ibias': 'IBIAS'}
ANALOG_TIES = {port: {f'pad_{port}.ANA', f'comparator.{pin}'} for port, pin in ANALOG.items()}
SUPPLY_PADS = {'VDDC': 'pad_vddc', 'VSSC': 'pad_vssc',
               'VDDIO': 'pad_vddio', 'VSSIO': 'pad_vssio'}
PORT_ORDER = ('VDDC', 'VSSC', 'VDDIO', 'VSSIO', 'vin', 'vramp', 'ibias',
              'clk', 'rst_n', 'start', 'ramp_en', 'done', 'data0', 'data1', 'data2', 'data3')


class ConverterAssembly(BankedAssembly):
    """Permit the fixed analog clamp routes to the comparator inputs."""

    def netlist(self, bound):
        # Keep the positional interface in the schematic CDL's order. The
        # internal wires retain their names in the instance cards and GDS.
        if set(self.ports.values()) != set(PORT_ORDER):
            raise ValueError('Unexpected converter external ports')
        lines = super().netlist(bound).split('\n')
        header = f'.subckt {self.top.name} '
        index = next(i for i, line in enumerate(lines) if line.startswith(header))
        lines[index] = header + ' '.join(PORT_ORDER)
        return '\n'.join(lines)

    def bind_nets(self, nets, opens):
        # The pads clamp these analog signals against the IO rails. Only these
        # three comparator pins may meet IO pins directly. The banked binder
        # still checks rail ownership, external ports and all digital domains.
        if self.instances.get('comparator', {}).get('cell') != 'COMPARATOR':
            return super().bind_nets(nets, opens)
        analog_pins = set()
        for net in nets:
            wire = net['name']
            if (wire in ANALOG_TIES and set(net['pins']) == ANALOG_TIES[wire]
                    and self.instances.get(f'pad_{wire}', {}).get('cell') == 'IO_ANA_IO'):
                analog_pins.add(f'comparator.{ANALOG[wire]}')
        domains = {pin: self.domains.pop(pin) for pin in analog_pins}
        try:
            return super().bind_nets(nets, opens)
        finally:
            self.domains.update(domains)


def perimeter(pitch):
    """Clockwise pad plan. Each entry occupies one pitch."""
    sides = {
        'north': [
            ('nw', 'IO_CORNER_CORE'), ('pad_vddc', 'IO_VDDC'), ('pad_vssc', 'IO_VSSC'),
            ('fill_north_core', 'IO_FILL_1_CORE'), ('break_north', 'IO_BREAK_CORE_IO'),
            *((f'pad_{port}', 'IO_IN_IO', port) for port in INPUTS),
            ('pad_vddio', 'IO_VDDIO'), ('pad_vssio', 'IO_VSSIO'),
            ('fill_north_io', 'IO_FILL_1_IO'),
        ],
        'east': [
            ('ne', 'IO_CORNER_IO'),
            *((f'pad_{port}', 'IO_OUT_IO', port) for port in OUTPUTS),
            *((f'fill_east_{i}', 'IO_FILL_1_IO') for i in range(2)),
        ],
        'south': [
            ('se', 'IO_CORNER_IO'),
            *((f'fill_south_{i}', 'IO_FILL_1_IO') for i in range(5)),
            ('pad_ibias', 'IO_ANA_IO', 'ibias'), ('fill_south_mid', 'IO_FILL_1_IO'),
            ('pad_vramp', 'IO_ANA_IO', 'vramp'), ('pad_vin', 'IO_ANA_IO', 'vin'),
            ('fill_south_end', 'IO_FILL_1_IO'),
        ],
        'west': [
            ('sw', 'IO_CORNER_IO'), ('break_west', 'IO_BREAK_IO_CORE'),
            *((f'fill_west_{i}', 'IO_FILL_1_CORE') for i in range(7)),
        ],
    }
    pads = []
    for side, entries in sides.items():
        for slot, (instance, cell, *port) in enumerate(entries, start=-1):
            pad = dict(instance=instance, cell=cell, side=side, slot=slot)
            if port:
                pad['port'], = port
            pads.append(pad)
    return [12*pitch, 10*pitch], pads


def build_leaves(work, pdk):
    """Generate real comparator and banked IO views and route ramp_ctrl."""
    comparator = analog.load('comparator')
    analog.write_gds(analog.build(comparator), work/'comparator.gds')
    (work/'comparator.cdl').write_text(render(comparator))
    library = work/'io'
    segmented.emit(library/'libs.ref'/segmented.LIBRARY)
    active.install(library)
    rtl = ROOT/'examples/digital/ramp_ctrl'
    sdc = work/'route.sdc'
    sdc.write_text(ramp_ctrl_sta.boundary_sdc(ramp_ctrl_sta.Boundary()))
    # OpenROAD's detailed router probes a two-thread OpenMP team.
    prefix = ['env', 'OMP_THREAD_LIMIT=2'] if os.environ.get('OMP_THREAD_LIMIT', '').strip() == '1' else []
    command([*prefix, sys.executable, ROOT/'tools/zpdk45_flow.py', '--pdk', pdk,
             '--top', 'ramp_ctrl', '--verilog', rtl/'ramp_ctrl.v', '--sdc', sdc,
             *(arg for net in ramp_ctrl_sta.HOLD_NETS for arg in ('--hold-dont-touch', net)),
             '--out', work/'flow'], work/'flow.log', timeout=300)
    return library


def interior():
    # All coordinates are in database units. The two long down shifters share
    # one row, the third has its own row, and the smaller up shifters sit below
    # the comparator. Each shifter has room for a pin escape on its south edge.
    shifters = [
        dict(instance=f'down_{port}', cell='IO_DOWN', origin=list(origin), orientation='R0')
        for port, origin in zip(INPUTS, ((450000, 600000), (880000, 600000), (515000, 680000)),
                                strict=True)
    ]
    shifters.extend(dict(instance=f'up_{port}', cell='IO_UP',
                         origin=[500000+55000*i, 290000], orientation='R0')
                    for i, port in enumerate(OUTPUTS))
    blocks = [
        dict(instance='comparator', cell='COMPARATOR', origin=[330000, 400000], orientation='R0',
             gds='comparator.gds', netlist='comparator.cdl'),
        dict(instance='controller', cell='ramp_ctrl', origin=[300000, 780000], orientation='R0',
             gds='flow/merged.gds', netlist='flow/routed.cdl'),
    ]
    return shifters, blocks


def connections():
    wires = {}
    for rail, pad in SUPPLY_PADS.items():
        pins = [f'{pad}.{rail}']
        pins += [f'down_{port}.{rail}' for port in INPUTS]
        pins += [f'up_{port}.{rail}' for port in OUTPUTS]
        if rail in ('VDDC', 'VSSC'):
            pins += [f'comparator.{rail[:-1]}', f'controller.{rail[:-1]}']
        wires[rail] = pins

    wires.update({port: [f'pad_{port}.ANA', f'comparator.{pin}']
                  for port, pin in ANALOG.items()})
    wires['cmp'] = ['comparator.CMP', 'controller.cmp']
    for port in INPUTS:
        wires[f'io_{port}'] = [f'pad_{port}.Y', f'down_{port}.A']
        wires[f'core_{port}'] = [f'down_{port}.Y', f'controller.{port}']
    for port in OUTPUTS:
        terminal = f'data[{port[-1]}]' if port.startswith('data') else port
        wires[f'core_{port}'] = [f'controller.{terminal}', f'up_{port}.A']
        wires[f'io_{port}'] = [f'up_{port}.Y', f'pad_{port}.A']
    return wires


@dataclass(frozen=True)
class Contact:
    metal: str
    pin: tuple[int, int]
    escape: tuple[int, int]


def terminals(path, cell, frame, ports):
    """Read the metal labels of the actual masters used in the assembly."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    master = layout.cell(cell)
    if master is None:
        raise ValueError(f'Missing layout master {cell}')
    labels = {port: [] for port in ports}
    for metal, spec in frame.inputs.layers.items():
        if not metal.startswith('metal'):
            continue
        index = layout.find_layer(spec['gds_layer'], spec['purposes']['label'])
        if index is None:
            continue
        for shape in master.shapes(index).each():
            if shape.is_text() and shape.text.string in labels:
                point = shape.text.trans.disp
                labels[shape.text.string].append((metal, point.x, point.y))
    return labels


def contacts(spec, work, library, wires, frame):
    """Choose via access outside each pin row or at a controller power strap."""
    import klayout.db as db

    needed = set(pin for pins in wires.values() for pin in pins)
    result = {}
    placements = [
        (p, library/'libs.ref'/lib/'gds'/f'{p.cell}.gds', pad)
        for p, pad, _, lib in ring(spec['die_dbu'], spec['pads'], frame.pitch)
    ]
    for entry in spec['shifters'] + spec['blocks']:
        p = Placement(*(entry[key] for key in ('instance', 'cell', 'orientation', 'origin')))
        gds = (work/entry['gds'] if 'gds' in entry
               else library/'libs.ref'/active.LIBRARY/'gds'/f'{p.cell}.gds')
        placements.append((p, gds, None))

    for p, gds, pad in placements:
        prefix = p.instance+'.'
        ports = sorted(pin.removeprefix(prefix) for pin in needed if pin.startswith(prefix))
        if not ports:
            continue
        labels = terminals(gds, p.cell, frame, ports)
        transform = db.Trans(ROTATIONS.index(p.orientation), False, *p.origin)
        for i, port in enumerate(ports):
            anchors = sorted(labels[port])
            if not anchors:
                raise ValueError(f'{p.cell}.{port}: missing route access')
            if p.cell == 'ramp_ctrl' and port in ('VDD', 'VSS'):
                metal, x, y = anchors[len(anchors)//2]
                dx, dy = 0, 0
            else:
                (metal, x, y), = anchors
                if p.cell == 'COMPARATOR':
                    dx, dy = -12000-2000*i, 0
                elif p.cell == 'ramp_ctrl':
                    dx, dy = 14000+2000*i, 0
                else:
                    # East pad risers need different columns. Other pads and
                    # shifters already have distinct access along the row.
                    depth = 10000+2000*pad['slot'] if pad and pad['side'] == 'east' else 10000
                    dx, dy = 0, -depth
            start = transform*db.Point(x, y)
            end = transform*db.Point(x+dx, y+dy)
            result[prefix+port] = Contact(metal, (start.x, start.y), (end.x, end.y))
    return result


def routed_net(name, pins, accesses, track):
    """Connect pins through a common metal5 trunk and metal6 risers."""
    source, *targets = pins
    a = accesses[source]
    paths = []
    for target in targets:
        b = accesses[target]
        points = [a.pin, a.escape, (a.escape[0], track), (b.escape[0], track), b.escape, b.pin]
        metals = [a.metal, 'metal6', 'metal5', 'metal6', b.metal]
        steps = [(q, metal) for p, q, metal in zip(points[:-1], points[1:], metals, strict=True)
                 if p != q]
        paths.append({'from': source, 'to': target,
                      'points': [list(points[0]), *(list(q) for q, _ in steps)],
                      'segments': [metal for _, metal in steps]})
    return dict(name=name, pins=list(pins), layers=['metal5', 'metal6'], paths=paths)


def description(work, library, *, wires=None):
    frame = Frame()
    die, pads = perimeter(frame.pitch)
    shifters, blocks = interior()
    wires = connections() if wires is None else wires
    spec = dict(name=TOP, die_dbu=die, pads=pads, shifters=shifters, blocks=blocks)
    access = contacts(spec, work, library, wires, frame)
    spec['nets'] = [routed_net(name, pins, access, 925000+2500*i)
                    for i, (name, pins) in enumerate(wires.items())]
    # Cover the full comparator bus width at its off-center label. This keeps
    # the pin join on-grid and avoids a narrow step at the minimum-width bus.
    for net in spec['nets']:
        if any(pin.startswith('comparator.') for pin in net['pins']):
            net['width_multiple'] = 2
    return spec


def assemble(spec, work, library, out):
    """Publish the assembled die and deterministic inventory as one directory."""
    if out.exists():
        raise ValueError(f'Output already exists: {out}')
    assembly = ConverterAssembly(spec, work, library)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix='assemble-') as directory:
        staged = Path(directory)/'die'
        assembly.write(staged)
        (staged/'top.gds').rename(staged/GDS)
        (staged/'top.cdl').rename(staged/CDL)
        receipt = staged/'placement.json'
        record = json.loads(receipt.read_text())
        placements = {p['instance']: p['cell'] for p in record['placements']}
        record.update(
            die_um=[round(value*record['dbu_um'], 6) for value in record['die_dbu']],
            pad_counts=dict(sorted(Counter(placements[pin.split('.')[0]]
                                           for pin in record['ports']).items())),
            macro_counts=dict(Counter(placements[entry['instance']] for entry in spec['blocks'])),
            shifter_counts=dict(Counter(placements[entry['instance']] for entry in spec['shifters'])),
        )
        write_json(receipt, record)
        staged.rename(out)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', type=Path, default=DEFAULT_PDK)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.exists():
        parser.error(f'Output already exists: {out}')
    (ROOT/'build').mkdir(exist_ok=True)
    with TemporaryDirectory(dir=ROOT/'build', prefix='dual-domain-leaves-') as directory:
        work = Path(directory)
        library = build_leaves(work, args.pdk.resolve())
        assemble(description(work, library), work, library, out)


if __name__ == '__main__':
    main()
