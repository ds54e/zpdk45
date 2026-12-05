# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Local-voltage signal pad circuits for the private two-bank kit."""
from .catalog import BANKS, CELLS, Bank
from .shifters import Circuit, Device, inverter


def _mos(name, polarity, drain, gate, *, width=1250):
    ret, supply = BANKS[Bank.IO].rails
    rail = supply if polarity == 'p' else ret
    return Device('M' + name, polarity + 'fet_thkox', (drain, gate, rail, rail), width, 180)


def _receiver():
    return (*inverter('Receive', 'PAD', 'RECEIVE_BAR', Bank.IO),
            *inverter('Restore', 'RECEIVE_BAR', 'Y', Bank.IO))


def _enable(name, polarity, inputs, output):
    # Parallel rail-tied switches implement the NAND (p) or NOR (n) with
    # an opposite-rail pull. Two inverters restore the complete gate swing.
    node = name + '_RAW'
    other = name + '_BAR'
    ret, supply = BANKS[Bank.IO].rails
    rail = supply if polarity == 'n' else ret
    ends = (rail, *(f'{name}_R{i}' for i in range(1, 4)), node)
    return (*(_mos(f'{name}{i}', polarity, node, gate) for i, gate in enumerate(inputs, 1)),
            *(Device(f'R{name}{i}', 'res_poly', (a, b), 100, 50_000)
              for i, (a, b) in enumerate(zip(ends, ends[1:]), 1)),
            *inverter(name + 'Bar', node, other, Bank.IO),
            *inverter(name + 'True', other, output, Bank.IO))


def _driver(pull_up, pull_down):
    return tuple(_mos(f'Drive{pol.upper()}{unit}', pol, 'PAD', gate)
                 for pol, gate in (('n', pull_down), ('p', pull_up)) for unit in (1, 2))


def _pad(name, devices):
    pins = CELLS[name].pin_order
    nodes = dict.fromkeys(net for device in devices for net in device.nets if net not in pins)
    return Circuit(name, devices, tuple((net, Bank.IO) for net in nodes))


PADS = {circuit.name: circuit for circuit in (
    _pad('IO_IN_IO', _receiver()),
    _pad('IO_OUT_IO', (*inverter('DriveBar', 'A', 'DRIVE_BAR', Bank.IO),
                       *_driver('DRIVE_BAR', 'DRIVE_BAR'))),
    _pad('IO_BIDIR_IO', (*_receiver(), *inverter('EnableBar', 'OE', 'OE_BAR', Bank.IO),
                         *_enable('Nand', 'p', ('A', 'OE'), 'PULL_UP'),
                         *_enable('Nor', 'n', ('A', 'OE_BAR'), 'PULL_DOWN'),
                         *_driver('PULL_UP', 'PULL_DOWN'))),
)}
