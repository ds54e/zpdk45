# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent electrical and connectivity checks on serialized SPICE."""
from collections import defaultdict
import math


def elements(text, kind):
    rows = []
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0].startswith(kind):
            if len(fields) != 4:
                raise ValueError('Invalid parasitic element')
            value = float(fields[3])
            if not math.isfinite(value) or value <= 0:
                raise ValueError('Parasitic element must be finite and positive')
            rows.append((*fields[:3], value))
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


def shorted(text, nets):
    groups = []
    for _, a, b, _ in elements(text, 'R'):
        merged = {a, b}
        keep = []
        for group in groups:
            if group & merged:
                merged |= group
            else:
                keep.append(group)
        groups = keep + [merged]
    aliases = {}
    for group in groups:
        names = group & set(nets)
        if len(names) != 1:
            raise ValueError('Resistors merge or lose design nets')
        aliases.update(dict.fromkeys(group, next(iter(names))))
    output = []
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0][0] in 'RC':
            continue
        if fields and fields[0].startswith('X'):
            fields[1:5] = [aliases.get(n, n) for n in fields[1:5]]
            line = ' '.join(fields)
        output.append(line)
    return '\n'.join(output) + '\n'


def check_capacitors(text, expected):
    if [(a, b, c) for _, a, b, c in elements(text, 'C')] != expected:
        raise ValueError('Written plate capacitances differ')
