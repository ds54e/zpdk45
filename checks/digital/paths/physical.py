# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the flow's routed CDL and placement SPEF, and audit slice connections."""

from collections import defaultdict
from dataclasses import dataclass, field
import math
import re

from generators.digital.liberty.parse import parse


@dataclass(frozen=True)
class Instance:
    master: str
    pins: dict[str, str]


@dataclass
class Design:
    instances: dict[str, Instance]
    ports: set[str]
    pin_order: dict[str, tuple[str, ...]]

    def signal(self, terminal):
        if terminal in self.ports:
            return terminal
        instance, pin = terminal.rsplit('/', 1)
        try:
            return self.instances[instance].pins[pin]
        except KeyError as error:
            raise ValueError(f'Unknown routed terminal {terminal}') from error

    def terminals(self, liberty):
        nets = defaultdict(dict)
        for name, instance in self.instances.items():
            for pin, net in instance.pins.items():
                if pin not in ('VDD', 'VSS'):
                    nets[net][f'{name}/{pin}'] = liberty.pin(instance.master, pin).attrs['direction']
        for port in self.ports:
            nets[port][port] = 'port'
        return nets


def decode_name(encoded):
    if not re.fullmatch(r'[xXN][0-9a-f]+', encoded):
        raise ValueError(f'Invalid routed CDL name {encoded}')
    return bytes.fromhex(encoded[1:]).decode('utf-8')


def read_cdl(text, top, installed):
    """Use the flow CDL's own instance order and reversible name encoding."""
    def definitions(source):
        return {m[1]: tuple(m[2].split()) for m in
                re.finditer(r'^\.subckt[ \t]+(\S+)[ \t]+(.+)$', source, re.M | re.I)}

    pin_order = definitions(installed)
    if not pin_order or top in pin_order:
        raise ValueError('Missing installed CDL definitions')
    blocks = re.findall(r'^\.subckt[ \t]+(\S+)[ \t]+([^\n]+)\n(.*?)^\.ends[ \t]+(\S+)[ \t]*$',
                        text, re.M | re.I | re.S)
    if (len(blocks) != len(pin_order) + 1
            or {name for name, _, _, _ in blocks} != set(pin_order) | {top}
            or any(name != end for name, _, _, end in blocks)):
        raise ValueError('Malformed routed CDL hierarchy')
    routed_order = definitions(text)
    routed_order.pop(top)
    if routed_order != pin_order:
        raise ValueError('Routed CDL pin order differs from installed CDL')
    _, ports_text, body, _ = next(block for block in blocks if block[0] == top)
    ports = set(ports_text.split())
    instances = {}
    for line in body.splitlines():
        if not line.strip() or line.startswith('*'):
            continue
        label, *nodes, master = line.split()
        name = decode_name(label)
        if name in instances or not label.lower().startswith('x') or master not in pin_order:
            raise ValueError(f'Invalid routed CDL instance {label}')
        if len(nodes) != len(pin_order[master]):
            raise ValueError(f'Wrong pin count for routed CDL instance {name}')
        pins = {p: n if n in ports else decode_name(n) for p, n in zip(pin_order[master], nodes)}
        instances[name] = Instance(master, pins)
    return Design(instances, ports, pin_order)


class Liberty:
    def __init__(self, text):
        library = parse(text)
        if (library.attrs.get('time_unit') != '1ns'
                or library.attrs.get('capacitive_load_unit') != ('1', 'pf')):
            raise ValueError('Expected Liberty units ns and pF')
        for key, value in (('input_threshold_pct', 50), ('output_threshold_pct', 50),
                           ('slew_lower_threshold_pct', 20), ('slew_upper_threshold_pct', 80)):
            for edge in ('rise', 'fall'):
                if float(library.attrs[f'{key}_{edge}']) != value:
                    raise ValueError('Unexpected Liberty timing thresholds')
        self.templates = {table.args[0]: table for table in library.children('lu_table_template')}
        self.cells = {cell.args[0]: {pin.args[0]: pin for pin in cell.children('pin')}
                      for cell in library.children('cell')}

    def pin(self, master, pin):
        try:
            return self.cells[master][pin]
        except KeyError as error:
            raise ValueError(f'Unknown Liberty pin {master}/{pin}') from error

    def pin_load_ff(self, master, pin, rising):
        attrs = self.pin(master, pin).attrs
        key = 'rise_capacitance' if rising else 'fall_capacitance'
        # OpenSTA uses the transition-specific value when Liberty specifies it.
        return 1000 * float(attrs[key] if key in attrs else attrs['capacitance'])


@dataclass
class Wire:
    terminals: dict[str, str] = field(default_factory=dict)
    masters: dict[str, str] = field(default_factory=dict)
    capacitors: dict[str, float] = field(default_factory=dict)
    resistors: list[tuple[str, str, float]] = field(default_factory=list)


@dataclass
class Spef:
    wires: dict[str, Wire]
    # Original rows are retained to add the control at the exact driver node.
    text: str
    cap_scale: float
    cap_rows: dict[str, tuple[int, int, int]]
    raw_nodes: dict[tuple[str, str], str]

    def with_load(self, net, terminal, added_ff):
        if not math.isfinite(added_ff) or added_ff <= 0:
            raise ValueError('Added load must be finite and positive')
        lines = self.text.splitlines()
        header, first, end = self.cap_rows[net]
        index = 1 + max((int(line.split()[0]) for line in lines[first:end]), default=0)
        keyword, name, total = lines[header].split()
        lines[header] = f'{keyword} {name} {float(total) + added_ff / self.cap_scale:.15g}'
        lines.insert(end, f'{index} {self.raw_nodes[net, terminal]} {added_ff / self.cap_scale:.15g}')
        return '\n'.join(lines) + '\n'


def read_spef(text):
    """Read uncoupled placement SPEF, converting to ohms and femtofarads."""
    lines = text.splitlines()
    names = {}
    wires = {}
    section = None
    delimit = cap_scale = resistance_scale = None
    no_pin_cap = False
    cap_rows, raw_nodes = {}, {}

    def unescape(value):
        return re.sub(r'\\(.)', r'\1', value)

    def name(raw):
        label, separator, suffix = raw.partition(delimit)
        label = names[label] if re.fullmatch(r'\*\d+', label) else label
        return unescape(label) + ('/' + unescape(suffix) if separator else '')

    def amount(value, scale):
        result = float(value) * scale
        if not math.isfinite(result) or result < 0:
            raise ValueError('Invalid SPEF element value')
        return result

    for index, row in enumerate(lines):
        if not row.strip() or row.lstrip().startswith('//'):
            continue
        key, *fields = row.split()
        if key == '*DESIGN_FLOW':
            no_pin_cap = '"PIN_CAP NONE"' in row
        elif key == '*DELIMITER':
            delimit, = fields
        elif key == '*C_UNIT':
            value, unit = fields
            cap_scale = amount(value, {'PF': 1000., 'FF': 1., 'F': 1e15}[unit.upper()])
        elif key == '*R_UNIT':
            value, unit = fields
            resistance_scale = amount(value, {'OHM': 1., 'KOHM': 1000.}[unit.upper()])
        elif key == '*NAME_MAP':
            section = 'names'
        elif key == '*PORTS':
            section = 'ports'
        elif key == '*D_NET':
            if section in ('net', 'conn', 'cap', 'res') or not all((delimit, cap_scale, resistance_scale)):
                raise ValueError('Missing SPEF units or unclosed net')
            if not no_pin_cap:
                raise ValueError('Expected placement SPEF without included pin capacitance')
            raw, value = fields
            net = name(raw)
            if net in wires:
                raise ValueError(f'Duplicate SPEF net {net}')
            wire = wires[net] = Wire()
            total = amount(value, cap_scale)
            header, first, end = index, None, None
            section = 'net'
        elif key in ('*CONN', '*CAP', '*RES'):
            expected = {'*CONN': 'net', '*CAP': 'conn', '*RES': 'cap'}[key]
            if section != expected:
                raise ValueError(f'Unexpected {key} section')
            section = key[1:].lower()
            if key == '*CAP':
                first = index + 1
            elif key == '*RES':
                end = index
        elif key == '*END':
            if section not in ('cap', 'res') or not wire.terminals:
                raise ValueError('Incomplete SPEF net')
            if not math.isclose(sum(wire.capacitors.values()), total, rel_tol=2e-5, abs_tol=1e-6):
                raise ValueError(f'SPEF capacitance sum differs on {net}')
            cap_rows[net] = (header, first, index if end is None else end)
            section = None
        elif section == 'names' and re.fullmatch(r'\*\d+', key):
            label, = fields
            if key in names:
                raise ValueError(f'Duplicate SPEF name {key}')
            names[key] = label
        elif section == 'conn':
            if key not in ('*I', '*P') or len(fields) < 2 or fields[1] not in ('I', 'O', 'B'):
                raise ValueError(f'Unsupported SPEF terminal: {row}')
            terminal = name(fields[0])
            if terminal in wire.terminals:
                raise ValueError(f'Duplicate SPEF terminal {terminal}')
            wire.terminals[terminal] = fields[1]
            if '*D' in fields[2:]:
                wire.masters[terminal] = fields[fields.index('*D', 2)+1]
            raw_nodes[net, terminal] = fields[0]
        elif section == 'cap':
            if not key.isdecimal() or len(fields) != 2:
                raise ValueError(f'Expected a ground capacitor in placement SPEF: {row}')
            raw, value = fields
            node = name(raw)
            wire.capacitors[node] = wire.capacitors.get(node, 0.) + amount(value, cap_scale)
        elif section == 'res':
            if not key.isdecimal() or len(fields) != 3:
                raise ValueError(f'Invalid SPEF resistor: {row}')
            a, b, value = fields
            wire.resistors.append((name(a), name(b), amount(value, resistance_scale)))
    if section in ('net', 'conn', 'cap', 'res') or not wires:
        raise ValueError('Incomplete placement SPEF')
    return Spef(wires, text, cap_scale, cap_rows, raw_nodes)


def checked_wire(net, driver, terminals, spef, *, design=None):
    """Require routed terminals, directions and a connected explicit RC graph."""
    if driver not in terminals or terminals[driver] not in ('output', 'port'):
        raise ValueError(f'Path driver {driver} differs from routed net {net}')
    if {pin for pin, direction in terminals.items() if direction == 'output'} - {driver}:
        raise ValueError(f'Multiple drivers on {net}')
    wire = spef.wires.get(net)
    if wire is None:
        # The placer does not annotate every net. STA also has no wire on these.
        return None
    if set(wire.terminals) != set(terminals):
        raise ValueError(f'SPEF/routed CDL terminals differ on {net}: '
                         f'{sorted(set(wire.terminals) ^ set(terminals))}')
    for pin, direction in terminals.items():
        expected = {'input': 'I', 'output': 'O'}.get(direction)
        if direction == 'port':
            expected = 'I' if pin == driver else 'O'
        if wire.terminals[pin] != expected:
            raise ValueError(f'SPEF direction differs on {net} at {pin}')
    if design is not None:
        for pin, master in wire.masters.items():
            if design.instances[pin.rsplit('/', 1)[0]].master != master:
                raise ValueError(f'SPEF master differs from routed CDL on {net} at {pin}')
    neighbors = defaultdict(set)
    for a, b, _ in wire.resistors:
        neighbors[a].add(b)
        neighbors[b].add(a)
    seen = {driver}
    pending = [driver]
    while pending:
        node = pending.pop()
        unseen = neighbors[node] - seen
        seen.update(unseen)
        pending.extend(unseen)
    if (set(terminals) | set(wire.capacitors) | set(neighbors)) != seen:
        raise ValueError(f'Disconnected SPEF network on {net}')
    return wire
