# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Transistor circuits and private kit views for the two IO shifter candidates."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from dataclasses import dataclass

from generators.io.catalog import BANKS, CELLS, Bank
from generators.symbols import generate as symbols
from generators.symbols import io as io_symbols
from generators.symbols.schematic import validated_values
from generators.symbols.testbench import instance_line


@dataclass(frozen=True)
class Device:
    name: str
    model: str
    nets: tuple[str, ...]
    width: int  # Per-finger nm for MOS, drawn nm for poly.
    length: int

    @property
    def parameters(self):
        dimensions = {'W': self.width, 'L': self.length}
        return dimensions if self.model == 'res_poly' else dict(dimensions, NF=1, M=1)


def inverter(name, gate, drain, bank):
    ret, supply = BANKS[bank].rails
    suffix, width, length = ('core', 90, 50) if bank == Bank.CORE else ('thkox', 1000, 180)
    return (Device('M' + name + 'N', 'nfet_' + suffix, (drain, gate, ret, ret), width, length),
            Device('M' + name + 'P', 'pfet_' + suffix, (drain, gate, supply, supply), width, length))


@dataclass(frozen=True)
class Circuit:
    name: str
    devices: tuple[Device, ...]
    nodes: tuple[tuple[str, Bank], ...]

    @property
    def domains(self):
        return {**{pin.name: pin.bank for pin in CELLS[self.name].terminals}, **dict(self.nodes)}


CIRCUITS = {
    'IO_UP': Circuit('IO_UP', (
        *inverter('InputBar', 'A', 'INPUT_BAR', Bank.CORE),
        *inverter('InputTrue', 'INPUT_BAR', 'INPUT_TRUE', Bank.CORE),
        Device('MLatchBarP', 'pfet_thkox', ('LATCH_BAR', 'Y', 'VDDIO', 'VDDIO'), 1000, 1800),
        Device('MLatchP', 'pfet_thkox', ('Y', 'LATCH_BAR', 'VDDIO', 'VDDIO'), 1000, 1800),
        *(Device(f'M{branch}N{i}', 'nfet_thkox', (drain, gate, 'VSSIO', 'VSSIO'), 1250, 180)
          for branch, drain, gate in (('LatchBar', 'LATCH_BAR', 'INPUT_TRUE'),
                                      ('Latch', 'Y', 'INPUT_BAR'))
          for i in range(1, 3)),
    ), (('INPUT_BAR', Bank.CORE), ('INPUT_TRUE', Bank.CORE), ('LATCH_BAR', Bank.IO))),
    'IO_DOWN': Circuit('IO_DOWN', (
        Device('MSwitch', 'nfet_thkox', ('SENSE', 'A', 'VSSIO', 'VSSIO'), 1000, 180),
        Device('RPull', 'res_poly', ('VDDC', 'SENSE'), 100, 200000),
        *inverter('Restore', 'SENSE', 'Y', Bank.CORE),
    ), (('SENSE', Bank.CORE),)),
}


def device_line(device, contracts, *, cdl=False, root=symbols.ROOT):
    contract = contracts[device.model]
    values = device.parameters
    ports = [pin['name'] for pin in contract['terminals']]
    nets = dict(zip(ports, device.nets, strict=True))
    if 'spice_model' not in contract:
        # Poly resistor parameters are in drawn nm in both views.
        validated_values(contract, values, root)
        return ' '.join(('X' + device.name, *nets.values(), contract['name'],
                         *(f'{key}={value}' for key, value in values.items())))
    guard = instance_line(contract, values, root, nets)
    if not cdl:
        return 'X' + device.name + guard[len('X1'):]
    _, _, parameters = guard.partition(' ' + symbols.wrapper_name(contract) + ' ')
    return ' '.join((device.name, *nets.values(), contract['spice_model'], parameters))


def render(circuit, contracts, *, cdl=False, root=symbols.ROOT):
    pins = CELLS[circuit.name].pin_order
    # REUSE-IgnoreStart
    lines = ['* SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
             '* SPDX-License-Identifier: Apache-2.0',
             '.subckt ' + ' '.join((circuit.name, *pins))]
    # REUSE-IgnoreEnd
    lines.extend(device_line(device, contracts, cdl=cdl, root=root) for device in circuit.devices)
    return '\n'.join((*lines, '.ends ' + circuit.name, ''))


def install(kit, root=symbols.ROOT):
    """Install only prototype views at a destination supplied by the caller."""
    contracts = symbols.all_contracts(root)
    if not {'nfet_thkox', 'pfet_thkox'} <= contracts.keys():
        raise ValueError('Shifter candidates require the thick-oxide device contracts')
    views = {}
    library = kit / 'libs.ref/zpdk45_shifters'
    for name, circuit in CIRCUITS.items():
        views[library / 'spice' / (name + '.spice')] = render(circuit, contracts, root=root)
        views[library / 'cdl' / (name + '.cdl')] = render(circuit, contracts, cdl=True, root=root)
        views[kit / 'libs.tech/xschem/zpdk45' / (name + '.sym')] = io_symbols.shifter(name)
    for path, content in views.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='ascii')
    return views.keys()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    install(parser.parse_args().out)
