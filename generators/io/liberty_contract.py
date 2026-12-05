# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Liberty for the banked IO cells from complete, cell-local extracted timing.

Each library represents one operating point. Measurements use each pin's
own return and supply for the 50% delay and 10–90% slew thresholds. Provide
tables for the catalog cells themselves, including locally powered pads.
"""

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Context, Decimal
import math
import re

from .catalog import BANKS, CELLS, LEGACY_CELLS, Bank, Kind


Units = tuple[str, str]
TABLES = ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition')
_UNIT_EXPONENT = {('ns', 'pF'): 3, ('ps', 'fF'): 0}
_CELLS = {name: spec for name, spec in sorted(CELLS.items()) if name not in LEGACY_CELLS}
_RAILS = (*BANKS[Bank.CORE].rails, *BANKS[Bank.IO].rails)
_SYMBOL_CELLS = {name for name, spec in _CELLS.items() if spec.kind in (Kind.PAD, Kind.SHIFTER)}
_IDENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')


class ContractError(ValueError):
    """An IO Liberty contract violation with a stable diagnostic code."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f'{code}: {detail}')


@dataclass(frozen=True)
class Arc:
    cell: str
    source: str
    target: str
    timing_type: str = 'combinational'


@dataclass(frozen=True)
class MeasuredGrid:
    """Declared axes and measurements keyed by (input slew, output load).

    Each point contains four times in TABLES order. Delay may be signed
    because it is a difference of two threshold-crossing times.
    """

    slews: tuple[float, ...]
    loads: tuple[float, ...]
    points: Mapping[tuple[float, float], tuple[float, float, float, float]]


@dataclass(frozen=True)
class ExtractedTiming:
    """Extracted tables at one explicitly supplied operating point.

    Rail voltages are absolute in V relative to the measurement reference.
    Units are (time, capacitance), either ('ns', 'pF') or ('ps', 'fF').
    """

    rail_voltages_v: Mapping[str, float]
    temperature_c: float
    process_section: str
    units: Units
    grids: Mapping[Arc, MeasuredGrid]


@dataclass(frozen=True)
class TimingQuery:
    """A consumer's requested slew and load in the emitted Liberty units."""

    arc: Arc
    slew: float
    load: float


def _arcs():
    for name, spec in _CELLS.items():
        if not spec.timing_eligible:
            continue
        if spec.kind is Kind.SHIFTER:
            yield Arc(name, 'A', 'Y'), None
            continue
        if name.startswith(('IO_IN_', 'IO_BIDIR_')):
            yield Arc(name, 'PAD', 'Y'), None
        if name.startswith(('IO_OUT_', 'IO_BIDIR_')):
            yield Arc(name, 'A', 'PAD'), 'OE' if name.startswith('IO_BIDIR_') else None
        if name.startswith('IO_BIDIR_'):
            yield Arc(name, 'OE', 'PAD', 'three_state_enable'), 'OE'
            yield Arc(name, 'OE', 'PAD', 'three_state_disable'), '!OE'


_ARCS = dict(_arcs())


def _finite(value):
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _axis(values, label):
    if (not values or any(not _finite(value) or value <= 0 for value in values)
            or any(left >= right for left, right in zip(values, values[1:]))):
        raise ContractError('GRID_COVERAGE', f'{label} must be finite, positive and strictly increasing')


def _validate(data, units):
    if data.units not in _UNIT_EXPONENT or units not in _UNIT_EXPONENT:
        raise ContractError('UNITS', "expected ('ns', 'pF') or ('ps', 'fF')")
    if not isinstance(data.process_section, str) or not _IDENT.fullmatch(data.process_section):
        raise ContractError('OPERATING_POINT', 'expected a named process section')
    if not _finite(data.temperature_c) or data.temperature_c < -273.15:
        raise ContractError('OPERATING_POINT', 'invalid temperature in Celsius')
    voltages = data.rail_voltages_v
    if voltages.keys() != set(_RAILS) or not all(_finite(v) for v in voltages.values()):
        raise ContractError('VOLTAGE_MAP', 'expected finite voltages for ' + ', '.join(_RAILS))
    for reference, supply in (BANKS[bank].rails for bank in (Bank.CORE, Bank.IO)):
        if voltages[supply] <= voltages[reference]:
            raise ContractError('VOLTAGE_MAP', f'{supply} must be above {reference}')

    if data.grids.keys() != _ARCS.keys():
        mismatch = sorted(map(str, data.grids.keys() ^ _ARCS.keys()))
        raise ContractError('ARC_INVENTORY', f'missing or unexpected measured arcs {mismatch}')
    for arc, grid in data.grids.items():
        _axis(grid.slews, f'{arc} slew axis')
        _axis(grid.loads, f'{arc} load axis')
        expected = {(slew, load) for slew in grid.slews for load in grid.loads}
        if grid.points.keys() != expected:
            missing = sorted(expected - grid.points.keys())
            raise ContractError('GRID_COVERAGE', f'{arc} has an incomplete or extra point grid. Missing {missing}')
        for point, times in grid.points.items():
            if any(not _finite(value) for value in point):
                raise ContractError('GRID_COVERAGE', f'{arc} has invalid coordinates at {point}')
            if len(times) != len(TABLES) or not all(map(_finite, times)) or min(times[2:]) <= 0:
                raise ContractError('TABLE_VALUES', f'{arc} at {point} needs four finite times and positive slews')


def _decimal(value):
    return Decimal(str(value))


def _scaled(value, shift):
    sign, digits, exponent = _decimal(value).as_tuple()
    return Decimal((sign, digits, exponent + shift))


def _emit(data, units):
    shift = _UNIT_EXPONENT[data.units] - _UNIT_EXPONENT[units]

    def row(values):
        return '"' + ', '.join(format(_scaled(value, shift), 'f') for value in values) + '"'

    # Both unit pairs scale each axis and the timing values by the same factor.
    unique_axes = dict.fromkeys((tuple(data.grids[arc].slews), tuple(data.grids[arc].loads)) for arc in _ARCS)
    templates = {axes: f'delay_{index}' for index, axes in enumerate(unique_axes, 1)}
    core_return, core_power = BANKS[Bank.CORE].rails
    high, low = (_decimal(data.rail_voltages_v[rail]) for rail in (core_power, core_return))
    # Preserve every digit of the measured swing under any caller decimal context.
    last_place = min(high.as_tuple().exponent, low.as_tuple().exponent)
    precision = max(high.adjusted(), low.adjusted()) - last_place + 2
    core_swing = format(Context(prec=precision).subtract(high, low), 'f')
    process = data.process_section
    lines = [
        '/* Predictive IO timing from extracted cell-pin measurements. */',
        f'library (zpdk45_io_banked__{process}) {{',
        '  delay_model : table_lookup;',
        f'  time_unit : "1{units[0]}";',
        f'  capacitive_load_unit (1, {units[1].lower()});',
        '  voltage_unit : "1V";',
        f'  default_operating_conditions : {process};',
        f'  nom_temperature : {data.temperature_c};',
        f'  nom_voltage : {core_swing};',
        '  nom_process : 1;',
        f'  operating_conditions ({process}) {{',
        '    process : 1;',
        f'    temperature : {data.temperature_c};',
        f'    voltage : {core_swing};',
        '  }',
    ]
    # Liberty's scalar voltage refers to the core swing. The four voltage maps
    # and each signal's related rails define the actual local threshold levels.
    lines.extend(f'  voltage_map ({rail}, {data.rail_voltages_v[rail]});' for rail in _RAILS)
    for edge in ('rise', 'fall'):
        for attribute, value in (('input_threshold', 50), ('output_threshold', 50),
                                 ('slew_lower_threshold', 10), ('slew_upper_threshold', 90)):
            lines.append(f'  {attribute}_pct_{edge} : {value};')
    for (slews, loads), template in templates.items():
        lines.extend((f'  lu_table_template ({template}) {{',
                      '    variable_1 : input_net_transition;',
                      '    variable_2 : total_output_net_capacitance;',
                      f'    index_1 ({row(slews)});',
                      f'    index_2 ({row(loads)});', '  }'))

    for name, spec in _CELLS.items():
        lines.append(f'  cell ({name}) {{')
        for pin in spec.terminals:
            if pin.use != 'SIGNAL':
                lines.extend((f'    pg_pin ({pin.name}) {{',
                              f'      pg_type : primary_{pin.use.lower()};',
                              f'      voltage_name : "{pin.rail}";', '    }'))
                continue
            ground, power = BANKS[pin.bank].rails
            lines.extend((f'    pin ({pin.name}) {{',
                          f'      direction : {pin.direction.lower()};',
                          f'      related_power_pin : "{power}";',
                          f'      related_ground_pin : "{ground}";'))
            arcs = [arc for arc in _ARCS if arc.cell == name and arc.target == pin.name]
            for arc in arcs:
                if arc.timing_type == 'combinational':
                    lines.append(f'      function : "{arc.source}";')
                    if _ARCS[arc] == 'OE':
                        lines.append('      three_state : "!OE";')
                grid = data.grids[arc]
                template = templates[tuple(grid.slews), tuple(grid.loads)]
                sense = 'positive_unate' if arc.timing_type == 'combinational' else 'non_unate'
                lines.extend(('      timing () {', f'        related_pin : "{arc.source}";',
                              f'        timing_type : {arc.timing_type};', f'        timing_sense : {sense};'))
                if (when := _ARCS[arc]) is not None:
                    lines.append(f'        when : "{when}";')
                for index, table in enumerate(TABLES):
                    rows = [row(grid.points[slew, load][index] for load in grid.loads) for slew in grid.slews]
                    lines.extend((f'        {table} ({template}) {{',
                                  f'          values ({", ".join(rows)});', '        }'))
                lines.append('      }')
            lines.append('    }')
        lines.append('  }')
    return '\n'.join((*lines, '}', ''))


def emit_io_liberty(data: ExtractedTiming, *, units: Units | None = None) -> str:
    """Emit one deterministic banked IO library, optionally converting units.

    Timing requires the two shifters and the input, output and bidirectional
    pads in both banks. Each bidirectional pad needs four grids: readback
    active in both OE modes, enabled data drive, enable and disable.
    """
    units = data.units if units is None else units
    _validate(data, units)
    return _emit(data, units)


# The digital reader assumes unique complex attributes. Read the emitted IO
# subset with repeated voltage_map statements intact and strict scalar syntax.
_NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
_STRING = r'"[^"\\\r\n]*"'
_ATOM = re.compile(rf'{_IDENT.pattern}|{_NUMBER}|{_STRING}')
_LEX = re.compile(rf'/\*.*?\*/|//[^\r\n]*|\\\r?\n|{_ATOM.pattern}|\S', re.DOTALL)


@dataclass
class _Group:
    name: str
    args: tuple = ()
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)


def _parse(text):
    tokens = deque(match[0] for match in _LEX.finditer(text)
                   if not match[0].startswith(('/*', '//', '\\\n', '\\\r\n')))

    def take(pattern=None):
        token = tokens.popleft() if tokens else ''
        if not token or (pattern is not None and not pattern.fullmatch(token)):
            raise ContractError('LIBERTY_SYNTAX', f'unexpected token {token!r}')
        return token

    def expect(mark):
        if (token := take()) != mark:
            raise ContractError('LIBERTY_SYNTAX', f'expected {mark!r}, got {token!r}')

    def atom():
        token = take(_ATOM)
        return Decimal(token) if re.fullmatch(_NUMBER, token) else token

    def body(group, depth=0):
        if depth > 6:
            raise ContractError('LIBERTY_SYNTAX', 'unexpected group nesting')
        while tokens and tokens[0] != '}':
            key = take(_IDENT)
            marker = take()
            if marker == ':':
                value = atom()
                expect(';')
            elif marker == '(':
                arguments = []
                if tokens and tokens[0] != ')':
                    arguments.append(atom())
                    while tokens and tokens[0] == ',':
                        take()
                        arguments.append(atom())
                expect(')')
                value = tuple(arguments)
                if tokens and tokens[0] == '{':
                    take()
                    child = _Group(key, value)
                    body(child, depth + 1)
                    expect('}')
                    group.children.append(child)
                    continue
                expect(';')
            else:
                raise ContractError('LIBERTY_SYNTAX', f'invalid separator {marker!r} after {key}')
            group.attrs.setdefault(key, []).append(value)

    root = _Group('')
    body(root)
    if tokens or root.attrs or len(root.children) != 1 or root.children[0].name != 'library':
        raise ContractError('LIBERTY_SYNTAX', 'expected exactly one library')
    return root.children[0]


def _csv_rows(attributes, where):
    if len(attributes) != 1 or type(attributes[0]) is not tuple:
        raise ContractError('GRID_COVERAGE', f'{where} needs one numeric array')
    rows = []
    for arg in attributes[0]:
        if not isinstance(arg, str) or not re.fullmatch(_STRING, arg):
            raise ContractError('GRID_COVERAGE', f'{where} needs quoted numeric rows')
        values = [part.strip() for part in arg[1:-1].split(',')]
        if not all(re.fullmatch(_NUMBER, part) for part in values):
            raise ContractError('TABLE_VALUES', f'{where} contains invalid numbers')
        rows.append(tuple(map(Decimal, values)))
    return tuple(rows)


_ATTR_DIAGNOSTICS = {
    'time_unit': 'UNITS', 'capacitive_load_unit': 'UNITS', 'voltage_unit': 'UNITS',
    'voltage_map': 'VOLTAGE_MAP', 'voltage_name': 'PG_PIN', 'pg_type': 'PG_PIN',
    'related_power_pin': 'PIN_DOMAIN', 'related_ground_pin': 'PIN_DOMAIN',
    'when': 'ARC_CONDITION', 'three_state': 'ARC_CONDITION',
    'default_operating_conditions': 'OPERATING_POINT', 'nom_temperature': 'OPERATING_POINT',
    'temperature': 'OPERATING_POINT', 'nom_voltage': 'OPERATING_POINT', 'voltage': 'OPERATING_POINT',
    'nom_process': 'OPERATING_POINT', 'process': 'OPERATING_POINT',
}


def _contains_timing(group):
    return group.name == 'timing' or any(map(_contains_timing, group.children))


def _compare(actual, expected, parent=''):
    label = ', '.join(map(str, expected.args)) or expected.attrs.get('timing_type', [''])[0]
    where = f'{parent}/{expected.name}({label})'
    if (actual.name, actual.args) != (expected.name, expected.args):
        raise ContractError('LIBERTY_STRUCTURE', f'{where} found {actual.name}{actual.args}')
    if expected.name == 'cell' and not _CELLS[expected.args[0]].timing_eligible and _contains_timing(actual):
        raise ContractError('PASSIVE_TIMING', f'{where} contains a timing arc')
    for attr in sorted(actual.attrs.keys() | expected.attrs.keys()):
        got, want = actual.attrs.get(attr, []), expected.attrs.get(attr, [])
        if attr in ('index_1', 'index_2', 'values'):
            got, want = (_csv_rows(value, f'{where} {attr}') for value in (got, want))
            if tuple(map(len, got)) != tuple(map(len, want)):
                raise ContractError('GRID_COVERAGE', f'{where} {attr} does not cover the declared grid')
            code = 'TABLE_VALUES' if attr == 'values' else 'GRID_COVERAGE'
        else:
            code = _ATTR_DIAGNOSTICS.get(attr, 'LIBERTY_ATTRIBUTES')
        if got != want:
            raise ContractError(code, f'{where} {attr} differs. Expected {want}, got {got}')
    if len(actual.children) != len(expected.children):
        raise ContractError('LIBERTY_STRUCTURE', f'{where} has a missing or extra group')
    for got, want in zip(actual.children, expected.children, strict=True):
        _compare(got, want, where)


# A braced field can span lines, including the text of a graphical label.
_SYMBOL_FIELD = r'\{(?:[^{}\\]|\\[\s\S])*\}'
_SYMBOL_RECORD = re.compile(
    rf'^[ \t]*(?:K[ \t]+(?P<header>{_SYMBOL_FIELD})[ \t]*'
    rf'|[A-Za-z][ \t]+(?:[^{{}}\r\n]|{_SYMBOL_FIELD})*)\r?$',
    re.MULTILINE,
)
_SYMBOL_PROPERTY = re.compile(r'([^\s=]+)\s*=\s*("(?:[^"\\]|\\[\s\S])*"|[^\s"]+)')


def _verify_pin_order(symbols, cdl):
    if symbols.keys() != _SYMBOL_CELLS:
        raise ContractError('SYMBOL_PIN_ORDER', 'symbol inventory differs from the catalog')
    for name, symbol in symbols.items():
        headers = [record['header'] for record in _SYMBOL_RECORD.finditer(symbol) if record['header']]
        if len(headers) != 1:
            raise ContractError('SYMBOL_PIN_ORDER', f'{name} must have exactly one K header')
        formats = [value for key, value in _SYMBOL_PROPERTY.findall(headers[0][1:-1]) if key == 'format']
        if formats != [f'"@name @pinlist {name}"']:
            raise ContractError('SYMBOL_PIN_ORDER', f'{name} K header must specify the ordered pinlist format')
        pins = []
        for line in re.findall(r'^\s*B\s+5\s+([^\r\n]*)', symbol, re.MULTILINE):
            match = re.fullmatch(r'[^{}]+\{name=(\w+)\s+dir=(?:in|out|inout)\}\s*', line)
            if match is None:
                raise ContractError('SYMBOL_PIN_ORDER', f'{name} has an unrecognized symbol pin record')
            pins.append(match[1])
        if tuple(pins) != _CELLS[name].pin_order:
            raise ContractError('SYMBOL_PIN_ORDER', f'{name} symbol pins {pins} differ from {_CELLS[name].pin_order}')

    definitions = {}
    # Check the definition boundaries and formal ports without reading cards.
    joined = re.sub(r'\r?\n[ \t]*\+', ' ', cdl)
    active = None
    for match in re.finditer(r'^[ \t]*\.(subckt|ends)\b([^\r\n]*)', joined, re.MULTILINE | re.IGNORECASE):
        words = match[2].split()
        if match[1].lower() == 'subckt':
            if not words or active is not None or words[0] in definitions:
                raise ContractError('CDL_PIN_ORDER', f'invalid or repeated subcircuit header {match[0]!r}')
            active = words[0]
            definitions[active] = tuple(words[1:])
        else:
            if active is None or (words and words != [active]):
                raise ContractError('CDL_PIN_ORDER', f'mismatched subcircuit end {match[0]!r}')
            active = None
    if active is not None or definitions.keys() != _CELLS.keys():
        raise ContractError('CDL_PIN_ORDER', 'CDL subcircuit inventory differs from the catalog')
    for name, spec in _CELLS.items():
        if definitions[name] != spec.pin_order:
            raise ContractError('CDL_PIN_ORDER',
                                f'{name} CDL pins {definitions[name]} differ from {spec.pin_order}')


def verify_io_liberty_contract(
    liberty: str, data: ExtractedTiming, *, symbols: Mapping[str, str], cdl: str,
    queries: Iterable[TimingQuery] = (), units: Units | None = None,
) -> int:
    """Verify the emitted Liberty dialect and ordered Xschem/CDL pin views.

    Supply symbols by cell name for all pads and shifters, and the combined
    CDL for the banked library. The Liberty group order follows the emitter.
    Raise ContractError on a mismatch. Return the number of verified grid
    points (four measured times per point). Queries check range admission on
    their specific arc, including the endpoints.
    """
    units = data.units if units is None else units
    expected = _parse(emit_io_liberty(data, units=units))
    _compare(_parse(liberty), expected)
    _verify_pin_order(symbols, cdl)
    shift = _UNIT_EXPONENT[data.units] - _UNIT_EXPONENT[units]
    for query in queries:
        if query.arc not in data.grids:
            raise ContractError('QUERY_ARC', f'no characterized grid for {query.arc}')
        grid = data.grids[query.arc]
        for label, value, axis in (('slew', query.slew, grid.slews), ('load', query.load, grid.loads)):
            low = _scaled(axis[0], shift)
            high = _scaled(axis[-1], shift)
            if not _finite(value) or not low <= _decimal(value) <= high:
                raise ContractError(f'QUERY_{label.upper()}', f'{query.arc} {label} {value} outside [{low}, {high}]')
    return sum(len(grid.points) for grid in data.grids.values())
