# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent electrical and connectivity checks on serialized SPICE."""
from collections import defaultdict
import math
import re

from generators.klayout.netlist_ref import card_words, logical_lines

_SPICE_SCALE = {'': 0, 'f': -15, 'p': -12, 'n': -9, 'u': -6, 'm': -3,
                'k': 3, 'meg': 6, 'g': 9, 't': 12}
_SPICE_VALUE = re.compile(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:e([+-]?\d+))?([a-z]*)',
                          re.ASCII | re.IGNORECASE)


def _parasitic_element(fields):
    """Read a decimal with one optional scale or a signed integer exponent.

    The SRAM writer appends f to a .12g value, which can include an exponent.
    Only f or p may follow an exponent. All letters are case insensitive.
    """
    if len(fields) != 4:
        raise ValueError('Invalid parasitic element')
    match = _SPICE_VALUE.fullmatch(fields[3])
    if not match:
        raise ValueError(f'Invalid parasitic element value: {fields[3]}')
    number, exponent, suffix = match.groups('')
    suffix = suffix.lower()
    if suffix not in _SPICE_SCALE or (exponent and suffix not in ('', 'f', 'p')):
        raise ValueError(f'Invalid parasitic element value: {fields[3]}')
    power = int(exponent or 0) + _SPICE_SCALE[suffix]
    value = float(f'{number}e{power}')
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Parasitic element must be finite and positive')
    return (*fields[:3], value)


def elements(text, kind):
    rows = []
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0][0].upper() == kind:
            rows.append(_parasitic_element(fields))
    return rows


def resistance(text, source, sink):
    edges = elements(text, 'R')
    if source == sink:
        return 0.0
    adjacent = defaultdict(dict)
    for _, a, b, value in edges:
        adjacent[a][b] = adjacent[a].get(b, 0) + 1/value
        adjacent[b][a] = adjacent[b].get(a, 0) + 1/value
    reached, pending = {source}, [source]
    while pending:
        for node in adjacent[pending.pop()]:
            if node not in reached:
                reached.add(node)
                pending.append(node)
    if sink not in reached:
        raise ValueError('Written network is open')
    nodes = sorted(reached - {sink})
    matrix = [[sum(adjacent[a].values()) if a == b else -adjacent[a].get(b, 0)
               for b in nodes] + [float(a == source)] for a in nodes]
    for col in range(len(nodes)):
        pivot = max(range(col, len(nodes)), key=lambda row: abs(matrix[row][col]))
        matrix[col], matrix[pivot] = matrix[pivot], matrix[col]
        scale = matrix[col][col]
        if scale == 0:
            raise ValueError('Singular written network')
        matrix[col] = [value/scale for value in matrix[col]]
        for row in range(len(nodes)):
            if row != col:
                scale = matrix[row][col]
                matrix[row] = [a-scale*b for a, b in zip(matrix[row], matrix[col])]
    return matrix[nodes.index(source)][-1]


def _parameter_start(fields):
    return next((i for i, word in enumerate(fields)
                 if '=' in word or word.upper() == 'PARAMS:'), len(fields))


def shorted(text, nets):
    """Contract wire resistors and verify the resulting design-net inventory."""
    expected = set(nets)
    names = {net.lower(): net for net in expected}
    if len(names) != len(expected):
        raise ValueError('Case-colliding design nets')
    # SPICE accepts commas and parentheses as parasitic node delimiters.
    cards = [(line, re.findall(r'[^\s(),]+', line) if line[0].upper() in 'RC' else card_words(line))
             for line in logical_lines(text)]
    header = next((fields for _, fields in cards if fields[0].upper() == '.SUBCKT'), ())
    ports = {pin.lower() for pin in header[2:_parameter_start(header)]}
    ground = {'0'} | ({'gnd'} - ports)

    def reject_ground(nodes):
        for node in nodes:
            if node.lower() in ground:
                raise ValueError(f'Unexpected global ground node {node!r}')

    inside = False
    groups = []
    for _, fields in cards:
        tag = fields[0].upper()
        if tag in ('.SUBCKT', '.ENDS'):
            inside = tag == '.SUBCKT'
        if tag[0] not in 'RC':
            continue
        if header and not inside:
            raise ValueError(f'Parasitic element {fields[0]} outside the subcircuit')
        _, a, b, _ = _parasitic_element(fields)
        reject_ground((a, b))
        if tag[0] == 'C':
            continue
        merged = {a.lower(), b.lower()}
        keep = []
        for group in groups:
            if group & merged:
                merged |= group
            else:
                keep.append(group)
        groups = keep + [merged]
    aliases = names.copy()
    for group in groups:
        anchors = group & names.keys()
        if len(anchors) != 1:
            raise ValueError('Resistors merge or lose design nets')
        aliases.update(dict.fromkeys(group, names[next(iter(anchors))]))
    seen = set()
    output = []
    for line, fields in cards:
        tag = fields[0].upper()
        if tag[0] in 'RC':
            continue
        if tag[0] in 'XM' or tag == '.SUBCKT':
            parameters = _parameter_start(fields)
            if parameters < 3:
                raise ValueError(f'Invalid subcircuit card: {fields[0]}')
            if tag == '.SUBCKT':
                nodes = fields[2:parameters]
                reject_ground(nodes)
            else:
                end = 5 if tag.startswith('M') else parameters-1
                nodes = fields[1:end]
                reject_ground(nodes)
                nodes = [aliases.get(n.lower(), n) for n in nodes]
                line = ' '.join([fields[0], *nodes, *fields[end:]])
            seen.update(nodes)
        output.append(line)
    if seen != expected:
        raise ValueError(f'Design nets differ after shorting (missing {sorted(expected - seen)}, '
                         f'unresolved {sorted(seen - expected)})')
    return '\n'.join(output) + '\n'


def check_capacitors(text, expected):
    if [(a, b, c) for _, a, b, c in elements(text, 'C')] != expected:
        raise ValueError('Written plate capacitances differ')
