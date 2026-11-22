# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build hierarchical CDL from explicit cell CDLs and structural Verilog.

The supported Verilog subset is one non-ANSI module, wire/port declarations,
scalar assign aliases, and named-pin cell instances. VDD/VSS are the default
supply connections when omitted by a signal-only netlist. Empty physical
cells are admitted only when their CDL has no elements and only supply ports.
No model library is opened; unsupported syntax fails closed.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
import re

from generators.klayout import netlist_ref as reference

NAME = r'[A-Za-z_$][A-Za-z0-9_$/]*(?:\[\d+\])?'


def build(verilog, cell_cdls, cell):
    """Return a self-contained hierarchical CDL, using CDL pin order only."""
    if not reference.IDENT.fullmatch(cell):
        raise ValueError('MISSING_OR_INVALID_CELL')
    library = {}
    for text in cell_cdls:
        definitions, ignored = reference.subcircuits(text)
        if ignored:
            raise ValueError('EXTERNAL_CELL_CARD')
        for key, definition in definitions.items():
            if key in library or key == cell.lower():
                raise ValueError('DUPLICATE_SUBCKT')
            library[key] = definition
    if not library:
        raise ValueError('MISSING_CELL_CDLS')
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', verilog, flags=re.S)
    text = re.sub(r'\\(\S+)\s', r'\1 ', text)
    match = re.fullmatch(r'\s*module\s+'+re.escape(cell)+r'\s*\((.*?)\)\s*;(.*?)\bendmodule\s*', text, re.S)
    if not match:
        raise ValueError('EXPECTED_ONE_STRUCTURAL_MODULE')
    header = [p.strip() for p in match[1].split(',')]
    if not header or any(not re.fullmatch(NAME, p) for p in header) or len(set(header)) != len(header):
        raise ValueError('INVALID_MODULE_PORTS')
    declarations, directions, aliases, instances = {}, {}, {}, []
    statements = match[2].split(';')
    if statements[-1].strip():
        raise ValueError('UNTERMINATED_VERILOG_STATEMENT')
    for statement in statements[:-1]:
        statement = statement.strip()
        declaration = re.fullmatch(r'(input|output|inout|wire)\s+(?:wire\s+)?(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*)?(.+)', statement, re.S)
        if declaration:
            kind, high, low, names = declaration.groups()
            for name in map(str.strip, names.split(',')):
                if not re.fullmatch(NAME, name):
                    raise ValueError('INVALID_DECLARATION')
                bounds = (int(high), int(low)) if high is not None else None
                if name in declarations and declarations[name] != bounds:
                    raise ValueError('CONFLICTING_DECLARATION')
                declarations[name] = bounds
                if kind != 'wire':
                    if name in directions:
                        raise ValueError('DUPLICATE_PORT')
                    directions[name] = kind
            continue
        alias = re.fullmatch(r'assign\s+('+NAME+r')\s*=\s*('+NAME+r')', statement)
        if alias:
            a, b = alias.groups()
            if a in aliases:
                raise ValueError('DUPLICATE_ALIAS')
            aliases[a] = b
            continue
        instance = re.fullmatch(r'('+NAME+r')\s+('+NAME+r')\s*\((.*?)\)', statement, re.S)
        if not instance:
            raise ValueError('UNSUPPORTED_VERILOG_STATEMENT')
        master, name, body = instance.groups()
        pins = {}
        if body.strip():
            for token in body.split(','):
                pin = re.fullmatch(r'\s*\.([A-Za-z][A-Za-z0-9_]*)\s*\(\s*('+NAME+r')\s*\)\s*', token)
                if not pin or pin[1].lower() in pins:
                    raise ValueError('INVALID_OR_DUPLICATE_CELL_PIN')
                pins[pin[1].lower()] = pin[2]
        instances.append((master, name, pins))
    if set(directions) != set(header):
        raise ValueError('MODULE_PORT_DECLARATIONS_DIFFER')
    def bits(name):
        bounds = declarations[name]
        if bounds is None:
            return [name]
        high, low = bounds
        if abs(high-low) > 100000:
            raise ValueError('VECTOR_TOO_LARGE')
        return [f'{name}[{i}]' for i in range(high, low+(1 if low>=high else -1), 1 if low>=high else -1)]
    nets = {bit for name in declarations for bit in bits(name)} | {'VDD', 'VSS'}
    if len({n.lower() for n in nets}) != len(nets):
        raise ValueError('CASE_COLLISION_IN_CDL')
    def resolve(net):
        seen = set()
        while net in aliases:
            if net in seen:
                raise ValueError('NET_ALIAS_CYCLE')
            seen.add(net)
            net = aliases[net]
        if net not in nets:
            raise ValueError('UNDECLARED_NET')
        return net
    for a, b in aliases.items():
        if a not in nets or b not in nets:
            raise ValueError('UNDECLARED_NET')
        resolve(a)
    ports = [p for name in header for p in bits(name)]
    # Aliased public pins need multiple labels on one net, which this CDL
    # subset cannot express. Refuse instead of silently splitting that net.
    if any(resolve(p) != p for p in ports):
        raise ValueError('ALIASED_PUBLIC_PORT')
    ports += [p for p in ('VDD', 'VSS') if p not in ports]
    rows = ['.subckt '+cell+' '+' '.join(ports)]
    seen = set()
    for master, name, pins in instances:
        if name.lower() in seen:
            raise ValueError('DUPLICATE_INSTANCE')
        seen.add(name.lower())
        definition = library.get(master.lower())
        if definition is None:
            raise ValueError('MISSING_CELL_CDL')
        actual, order, body = definition
        expected = {p.lower() for p in order}
        if set(pins)-expected:
            raise ValueError('UNKNOWN_CELL_PIN')
        for supply in ('VDD', 'VSS'):
            if supply.lower() in expected:
                pins.setdefault(supply.lower(), supply)
        if set(pins) != expected:
            raise ValueError('CELL_PIN_COUNT_MISMATCH')
        rows.append('X'+name+' '+' '.join(resolve(pins[p.lower()]) for p in order)+' '+actual)
    if not instances:
        raise ValueError('NO_STRUCTURAL_CELLS')
    rows += ['.ends '+cell]
    for key in sorted(library):
        name, ports, body = library[key]
        rows += ['.subckt '+name+' '+' '.join(ports), *(' '.join(w) for w in body), '.ends '+name]
    result = '\n'.join(rows)+'\n'
    reference.parse_hierarchical(result, cell)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verilog', required=True)
    parser.add_argument('--cdl', action='append', required=True)
    parser.add_argument('--cell', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    result = build(Path(args.verilog).read_text(), [Path(p).read_text() for p in args.cdl], args.cell)
    Path(args.output).write_text(result)


if __name__ == '__main__':
    main()
