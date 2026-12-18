# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build hierarchical CDL from explicit cell CDLs and structural Verilog.

The supported Verilog subset is one non-ANSI module, scalar and vector
wire/port declarations, scalar assign aliases, and named-pin cell instances.
Vector ports are emitted in declaration order as bracketed CDL bits.
Omitted supply pins and constant ties use VDD/VSS or their declared single-bit supply vectors.
Multi-bit supplies require an explicit bit selection. Empty physical cells
are admitted only when their CDL has no elements and only supply ports.
Validation rejects unsupported syntax without opening model libraries.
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

NAME = r'[A-Za-z_][A-Za-z0-9_/]*(?:\[[0-9]+\])?'
VALUE = rf"(?:{NAME}|1'[bB][01])"
KEYWORDS = {'module', 'endmodule', 'input', 'output', 'inout', 'wire', 'assign'}


def normalize_verilog(text):
    """Strip comments and encode escaped names outside the CDL identifier grammar."""
    identifiers, encoded = set(), set()

    def token(match):
        name, plain = match.groups()
        if plain is not None:
            identifiers.add(plain.lower())
            return plain
        if name is None:
            return ' '
        if reference.IDENT.fullmatch(name) and name not in KEYWORDS:
            identifiers.add(name.lower())
            return ' '+name
        safe = 'ZEsc_'+name.encode('utf-8').hex()
        encoded.add(safe.lower())
        return ' '+safe

    pattern = r'\\(\S+)(?=\s|$)|/\*.*?\*/|//[^\n]*|([A-Za-z_](?:[A-Za-z0-9_]|/(?![/*]))*)'
    text = re.sub(pattern, token, text, flags=re.S)
    if identifiers & encoded:
        raise ValueError('ESCAPED_IDENTIFIER_COLLISION')
    return text


def build(verilog, cell_cdls, cell):
    """Return a self-contained hierarchical CDL, using CDL pin order only."""
    return build_with_port_map(verilog, cell_cdls, cell)[0]


def build_with_port_map(verilog, cell_cdls, cell, *, scalarize=None):
    """Build CDL and return the port map, optionally renaming vector bits."""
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
    text = normalize_verilog(verilog)
    match = re.fullmatch(r'\s*module\s+'+re.escape(cell)+r'\s*\((.*?)\)\s*;(.*?)\bendmodule\s*', text, re.S)
    if not match:
        raise ValueError('EXPECTED_ONE_STRUCTURAL_MODULE')
    header = [p.strip() for p in match[1].split(',')]
    if not header or any(not re.fullmatch(NAME, p) for p in header) or len(set(header)) != len(header):
        raise ValueError('INVALID_MODULE_PORTS')
    declarations, directions, aliases, instances = {}, {}, [], []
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
        alias = re.fullmatch(r'assign\s+('+NAME+r')\s*=\s*('+VALUE+r')', statement)
        if alias:
            aliases.append(alias.groups())
            continue
        instance = re.fullmatch(r'('+NAME+r')\s+('+NAME+r')\s*\((.*?)\)', statement, re.S)
        if not instance:
            raise ValueError('UNSUPPORTED_VERILOG_STATEMENT')
        master, name, body = instance.groups()
        pins = {}
        if body.strip():
            for token in body.split(','):
                pin = re.fullmatch(r'\s*\.\s*([A-Za-z][A-Za-z0-9_]*)\s*\(\s*('+VALUE+r')\s*\)\s*', token)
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

    declared_bits = {name: bits(name) for name in declarations}
    supplies = {'vdd': 'VDD', 'vss': 'VSS'}
    declared_supplies = [name for name in declarations if name.lower() in supplies]
    if len({name.lower() for name in declared_supplies}) != len(declared_supplies):
        raise ValueError('AMBIGUOUS_SUPPLY_DECLARATION')
    supplies.update((name.lower(), name) for name in declared_supplies)
    scalar_supplies = [name for name in supplies.values() if declarations.get(name) is None]
    expanded = [bit for bus in declared_bits.values() for bit in bus]
    expanded += [name for name in scalar_supplies if name not in declarations]
    if len({net.lower() for net in expanded}) != len(expanded):
        raise ValueError('NET_NAME_COLLISION_IN_CDL')
    nets = set(expanded)

    def scalar_net(net):
        if "'" in net:
            net = supplies['vss' if net[-1] == '0' else 'vdd']
        if net in nets:
            return net
        if net in declared_bits and net in supplies.values():
            if len(declared_bits[net]) != 1:
                raise ValueError(f'AMBIGUOUS_VECTOR_SUPPLY: {net}')
            return declared_bits[net][0]
        raise ValueError('UNDECLARED_NET')

    scalar_aliases = {}
    for lhs, rhs in aliases:
        lhs = scalar_net(lhs)
        if lhs in scalar_aliases:
            raise ValueError('DUPLICATE_ALIAS')
        scalar_aliases[lhs] = scalar_net(rhs)

    def resolve(net):
        seen = set()
        while net in scalar_aliases:
            if net in seen:
                raise ValueError('NET_ALIAS_CYCLE')
            seen.add(net)
            net = scalar_aliases[net]
        return net

    for net in scalar_aliases:
        resolve(net)
    ports = [p for name in header for p in declared_bits[name]]
    ports += [name for name in scalar_supplies if name not in header]
    # Aliased public pins need multiple labels on one net, which this CDL
    # subset cannot express. Refuse instead of silently splitting that net.
    if any(resolve(p) != p for p in ports):
        raise ValueError('ALIASED_PUBLIC_PORT')
    names = {}
    if scalarize is not None:
        names = scalarize(list(dict.fromkeys(ports + [net for net in expanded if '[' in net])))
        identifiers = {name.lower() for name in re.findall(NAME, text)}
        if any(bit != name and name.lower() in identifiers for bit, name in names.items()):
            raise ValueError('SCALAR_PORT_COLLISION')
    port_map = {p: names.get(p, p) for p in ports}
    ports = list(port_map.values())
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
        omitted = expected - pins.keys()
        if omitted - supplies.keys():
            raise ValueError('CELL_PIN_COUNT_MISMATCH')
        pins.update((pin, supplies[pin]) for pin in omitted)
        connections = [resolve(scalar_net(pins[p.lower()])) for p in order]
        connections = [names.get(net, net) for net in connections]
        rows.append('X'+name+' '+' '.join(connections)+' '+actual)
    if not instances:
        raise ValueError('NO_STRUCTURAL_CELLS')
    rows += ['.ends '+cell]
    for key in sorted(library):
        name, order, body = library[key]
        rows += ['.subckt '+name+' '+' '.join(order), *(' '.join(w) for w in body), '.ends '+name]
    result = '\n'.join(rows)+'\n'
    definitions, _ = reference.subcircuits(result)
    if definitions[cell.lower()][1] != ports:
        raise ValueError('CDL_PORTS_DIFFER')
    reference.parse_hierarchical(result, cell)
    return result, port_map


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
