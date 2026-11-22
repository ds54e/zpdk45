# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write and combine uncoupled SPEF for the routed examples."""

import math
import re

from .physical import read_spef


def preamble(text):
    return re.split(r'^\*D_NET\s', text, maxsplit=1, flags=re.M)[0]


def header(text, key):
    values = re.findall(rf'^\*{key}\s+(.+)$', preamble(text), re.M)
    if len(values) != 1:
        raise ValueError(f'Expected one SPEF {key} header')
    return values[0].strip()


def label(name):
    if not name or re.search(r'\s', name):
        raise ValueError(f'Unsupported SPEF name {name!r}')
    # OpenROAD uses literal bus brackets and divider slashes in placement SPEF.
    return re.sub(r'[^\w./$\[\]-]', lambda match: '\\' + match[0], name)


def net_rows(net, wire, cap_scale, res_scale):
    terminals = {pin: (':'.join(map(label, pin.rsplit('/', 1))) if pin in wire.masters
                       else label(pin)) for pin in wire.terminals}
    raw_net = label(net)

    def node(key):
        if key in terminals:
            return terminals[key]
        index = key.removeprefix(net+'/')
        if index == key or not index.isdecimal():
            raise ValueError(f'Invalid internal SPEF node {key} on {net}')
        return f'{raw_net}:{index}'

    total = math.fsum(wire.capacitors.values())
    rows = [f'*D_NET {raw_net} {total/cap_scale:.15g}', '*CONN']
    for pin, direction in sorted(wire.terminals.items()):
        if pin in wire.masters:
            rows.append(f'*I {terminals[pin]} {direction} *D {label(wire.masters[pin])}')
        else:
            rows.append(f'*P {terminals[pin]} {direction}')
    rows.append('*CAP')
    for index, (pin, value) in enumerate(sorted(wire.capacitors.items()), 1):
        rows.append(f'{index} {node(pin)} {value/cap_scale:.15g}')
    rows.append('*RES')
    for index, (a, b, value) in enumerate(wire.resistors, 1):
        rows.append(f'{index} {node(a)} {node(b)} {value/res_scale:.15g}')
    return '\n'.join([*rows, '*END', ''])


def append_wires(text, wires):
    if header(text, 'DELIMITER') != ':' or header(text, 'DIVIDER') != '/':
        raise ValueError('Expected routed SPEF separators / and :')
    cap, unit = header(text, 'C_UNIT').upper().split()
    resistance, res_unit = header(text, 'R_UNIT').upper().split()
    cap_scale = float(cap) * {'FF': 1., 'PF': 1000., 'F': 1e15}[unit]
    res_scale = float(resistance) * {'OHM': 1., 'KOHM': 1000.}[res_unit]
    return text.rstrip() + '\n\n' + '\n'.join(
        net_rows(net, wire, cap_scale, res_scale) for net, wire in sorted(wires.items()))


def write_clock_spef(reference, wires):
    """Keep the design and ports and write the supplied routed networks."""
    text = append_wires(preamble(reference), wires)
    if read_spef(text).wires.keys() != wires.keys():
        raise ValueError('Written routed SPEF net names differ from input')
    return text


def merge_spef(placement, routed):
    """Preserve the placement rows and add disjoint routed RC in placement units."""
    for key in ('DESIGN', 'DIVIDER', 'DELIMITER', 'BUS_DELIMITER'):
        if header(placement, key) != header(routed, key):
            raise ValueError(f'Incompatible SPEF {key} headers')
    first, second = read_spef(placement), read_spef(routed)
    overlap = first.wires.keys() & second.wires.keys()
    if overlap:
        raise ValueError(f'Duplicate SPEF nets: {", ".join(sorted(overlap))}')
    merged = append_wires(placement, second.wires)
    if read_spef(merged).wires.keys() != first.wires.keys() | second.wires.keys():
        raise ValueError('Merged SPEF net names differ from input')
    return merged
