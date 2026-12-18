# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the power interfaces of banked IO Liberty and Verilog views."""
import re
from types import MappingProxyType

from generators.digital.liberty.parse import parse
from generators.io.active_circuits import PADS
from generators.io.catalog import BANKS, CELLS, Bank

COMPOSITE_ALIASES = MappingProxyType({cell: f'{cell}_COMPOSITE' for cell in PADS})
COMPOSITE_RAILS = set(BANKS[Bank.CORE].rails + BANKS[Bank.IO].rails)
IDENTIFIER = r'[A-Za-z_][A-Za-z0-9_$]*'
MODULE = re.compile(rf'\bmodule\s+({IDENTIFIER})\s*\(([^()]*)\)\s*;(.*?)\bendmodule\b', re.S)
# The shared parser expects unique attributes. Liberty allows multiple voltage maps.
VOLTAGE_MAP = re.compile(r'^([ \t]*)voltage_map\s*\(([^(),]+),([^()]+)\)\s*;', re.M)


def _check_names(scope, observed, expected):
    missing, extra = expected - observed, observed - expected
    if missing or extra:
        raise ValueError(f'{scope} differ (missing {sorted(missing)}, unexpected {sorted(extra)})')


def _verilog_ports(text):
    """Read the scalar, non-ANSI port declarations used by the banked IO views."""
    text = re.sub(r'/\*.*?\*/|//[^\n]*', ' ', text, flags=re.S)
    modules, end = {}, 0
    for match in MODULE.finditer(text):
        cell, header, body = match.groups()
        if text[end:match.start()].strip() or re.search(r'\bmodule\b', body):
            raise ValueError(f'{cell}: malformed Verilog module text')
        if cell in modules:
            raise ValueError(f'{cell}: duplicate Verilog module')
        ports = [name.strip() for name in header.split(',')]
        declarations = [name.strip() for group in re.findall(r'\b(?:input|output|inout)\s+([^;]+);', body)
                        for name in group.split(',')]
        for names in (ports, declarations):
            if len(names) != len(set(names)) or any(not re.fullmatch(IDENTIFIER, name) for name in names):
                raise ValueError(f'{cell}: invalid or duplicate Verilog ports {names}')
        _check_names(f'{cell}: Verilog port declarations', set(declarations), set(ports))
        modules[cell] = set(ports)
        end = match.end()
    if not modules or text[end:].strip():
        raise ValueError(f'Expected banked IO Verilog modules near {text[end:].strip()[:80]!r}')
    return modules


def _liberty_groups(group, kind, scope):
    result = {}
    for child in group.children(kind):
        if len(child.args) != 1 or not child.args[0]:
            raise ValueError(f'{scope}: expected named Liberty {kind} groups')
        name, = child.args
        if name in result:
            raise ValueError(f'{scope}: duplicate Liberty {kind} {name}')
        result[name] = child
    return result


def _check_domains(cell, rails, pins, expected_rails, banks):
    _check_names(f'{cell}: Liberty supply rails', rails, expected_rails)
    _check_names(f'{cell}: Liberty signal pins', pins.keys(), banks.keys())
    for pin, bank in banks.items():
        ground, power = BANKS[bank].rails
        attrs = pins[pin].attrs
        actual = attrs.get('related_power_pin'), attrs.get('related_ground_pin')
        if actual != (power, ground):
            raise ValueError(f'{cell} pin {pin}: expected related_power_pin={power} and '
                             f'related_ground_pin={ground}, got {actual!r}')


def audit_cross_view_domains(verilog_text, liberty_text, *, composite_aliases=COMPOSITE_ALIASES):
    """Raise ValueError on a domain mismatch. Aliases map local pads to timing cells."""
    verilog = _verilog_ports(verilog_text)
    tree = parse(VOLTAGE_MAP.sub(r'\1voltage_map (\2) { voltage : \3; }', liberty_text))
    cells = _liberty_groups(tree, 'cell', 'library')
    aliases = {alias: local for local, alias in composite_aliases.items()}
    if len(aliases) != len(composite_aliases) or aliases.keys() & composite_aliases.keys():
        raise ValueError('Composite aliases must be distinct from each other and their local pad names')
    if not cells.keys() & (verilog.keys() | aliases.keys()):
        raise ValueError('No matching banked IO Liberty cells or composite aliases to audit')
    for cell, group in cells.items():
        rails = _liberty_groups(group, 'pg_pin', cell).keys()
        pins = _liberty_groups(group, 'pin', cell)
        if cell in aliases:
            local = aliases[cell]
            if cell in verilog:
                raise ValueError(f'{cell}: composite Liberty alias collides with a Verilog master '
                                 f'with ports {sorted(verilog[cell])}')
            if local not in PADS:
                raise ValueError(f'{cell}: unknown local pad {local}')
            banks = {pin.name: Bank.IO if pin.name == 'PAD' else Bank.CORE
                     for pin in CELLS[local].terminals if pin.use == 'SIGNAL'}
            _check_domains(cell, rails, pins, COMPOSITE_RAILS, banks)
        elif cell in verilog:
            if cell not in CELLS:
                raise ValueError(f'{cell}: no IO catalog domain for Verilog ports {sorted(verilog[cell])}')
            terminals = CELLS[cell].terminals
            _check_names(f'{cell}: Verilog ports against the IO catalog', verilog[cell],
                         {pin.name for pin in terminals})
            banks = {pin.name: pin.bank for pin in terminals if pin.use == 'SIGNAL'}
            _check_domains(cell, rails, pins, verilog[cell] - banks.keys(), banks)
