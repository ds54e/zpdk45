# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write and verify the contract's SRAM timing views from aggregated measurements."""
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, DecimalException, InvalidOperation, ROUND_UP
from fractions import Fraction
from itertools import product
import re
from sys import float_info
from tempfile import NamedTemporaryFile

from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import LEX, numbers, parse
from generators.digital.stdcells.junction import decimal
from generators.sram.contract import load_contract
from generators.sram.timing.power import ClockPower, EdgeEnergy, MODE_LEVELS
from generators.sram.timing.stimulus import Point, READBACK_OPEN_PS, ports_by_role
from generators.sram.timing.view_guard import POWER_ATTRIBUTE, POWER_MARKER, POWER_NAME_SUFFIX, refuse_power_only


_GRID = GRIDS['final']
# Scalar timing values and corner conditions are written in their input units.
# The writer converts only the slew and capacitance axes and pin capacitance.
_SUPPORTED_UNITS = dict(time='ns', slew='ps', load='fF', capacitance='pF',
                        voltage='V', temperature='degC')
_TIME_UNIT = _SUPPORTED_UNITS['time']
_SLEW_UNIT = _SUPPORTED_UNITS['slew']
_LOAD_UNIT = _SUPPORTED_UNITS['load']
_CAPACITANCE_UNIT = _SUPPORTED_UNITS['capacitance']
_VOLTAGE_UNIT = _SUPPORTED_UNITS['voltage']
_TEMPERATURE_UNIT = _SUPPORTED_UNITS['temperature']
_SI_PREFIX_EXPONENT = {'f': -15, 'p': -12, 'n': -9}
_PERIOD = 'minimum_period'
_LEAKAGE_UNIT = 'uW'
_CAPACITANCE_FIELDS = ('rise_capacitance', 'fall_capacitance', 'capacitance')
_POWER_TEMPLATE = 'clock_power'


def _check_units():
    actual = dict(time=_TIME_UNIT, slew=_SLEW_UNIT, load=_LOAD_UNIT, capacitance=_CAPACITANCE_UNIT,
                  voltage=_VOLTAGE_UNIT, temperature=_TEMPERATURE_UNIT)
    for name, expected in _SUPPORTED_UNITS.items():
        unit = actual[name]
        if unit != expected:
            raise ValueError(f'SRAM Liberty {name} unit {unit!r} is unsupported, expected {expected!r}')


def release_units():
    """Give the units of the measurement tables, grid and corner conditions."""
    _check_units()
    return dict(time=_TIME_UNIT, slew=_SLEW_UNIT, load=_LOAD_UNIT,
                voltage=_VOLTAGE_UNIT, temperature=_TEMPERATURE_UNIT)


def measured_units():
    return dict(release_units(), evidence_time='ps', input_capacitance='fF',
                liberty_capacitance=_CAPACITANCE_UNIT, standby_current='uA',
                leakage_power=_LEAKAGE_UNIT, access_energy='fJ/access')


def sampling(contract):
    nominal = Point()
    ends = (_GRID.slews_ps[0], _GRID.slews_ps[-1])
    max_load = ports_by_role(contract)['read_data']['max_capacitance_ff']
    return dict(constraint_pairs_ps=[list(pair) for pair in (*product(ends, repeat=2),
                                                           (nominal.clock_slew_ps, nominal.data_slew_ps))],
                constraint_load_ff=nominal.load_ff, clock_load_ff=max_load,
                readback_open_ps=READBACK_OPEN_PS, read_cycle_ps=nominal.period_ps,
                overload_cycle_ps=2 * nominal.period_ps,
                overload_loads_ff=[load for load in _GRID.loads_ff if load > max_load])


def _convert(value, source, destination):
    return value / 10 ** (_SI_PREFIX_EXPONENT[destination[0]] - _SI_PREFIX_EXPONENT[source[0]])


def time_ns(ps):
    return _convert(ps, _SLEW_UNIT, _TIME_UNIT)


def capacitance_pf(ff):
    return _convert(ff, _LOAD_UNIT, _CAPACITANCE_UNIT)


def _templates():
    slews = tuple(map(time_ns, _GRID.slews_ps))
    loads = tuple(map(capacitance_pf, _GRID.loads_ff))
    return {
        'delay': (('input_net_transition', 'total_output_net_capacitance'), (slews, loads)),
        'constraint': (('constrained_pin_transition', 'related_pin_transition'), (slews, slews)),
    }


@dataclass(frozen=True)
class Arc:
    pin: str
    related_pin: str
    timing_type: str
    when: str = ''


@dataclass(frozen=True)
class Measurements:
    """One bound at one corner, with times in ns and tables on the final grid.

    Propagation rows are clock slew, columns are output load. Constraint
    rows are measured input slew, columns are clock slew. Keys are scalar
    pins, including the index for each bus bit.
    """
    corner: str
    tables: Mapping[Arc, Mapping[str, Sequence[Sequence[float]]]]
    clock_limits: Mapping[str, float]
    input_capacitance: Mapping[str, Sequence[float]] | None = None
    leakage_power: float | None = None
    clock_power: ClockPower | None = None


def _endpoint_bits(contract, endpoint):
    if endpoint.endswith('[*]'):
        return contract.port_bits[endpoint[:-3]]
    return (endpoint,)


def arc_tables(contract):
    """Expand the contract into an inventory of scalar arc and table identities."""
    timing = contract.data['timing']
    clock = timing['related_pin']
    modes = {mode['name']: mode['when'] for mode in contract.data['modes']}
    inventory = {}

    def add(endpoint, timing_type, when, tables):
        for pin in _endpoint_bits(contract, endpoint):
            arc = Arc(pin, clock, timing_type, when)
            if arc in inventory:
                raise ValueError(f'Duplicate contract timing arc {arc}')
            inventory[arc] = tables

    for arc in timing['propagation']:
        add(arc['to'], arc['type'], modes[arc['mode']], arc['tables'])
    constraint_tables = tuple(f'{edge}_constraint' for edge in timing['input_transitions'])
    for check in timing['input_checks']:
        predicates = [modes[mode] for mode in check['modes']] if 'modes' in check else [check['when']]
        for when in predicates:
            for timing_type in timing['input_check_types']:
                add(check['pin'], timing_type, '' if when == 'always' else when, constraint_tables)
    return inventory


def library_name(contract, corner, view):
    if corner not in CORNERS or view not in ('min', 'max'):
        raise ValueError(f'Invalid SRAM Liberty corner or view: {corner!r}, {view!r}')
    library = contract.data['library'].strip('/').split('/')[-1]
    return f'{library}__{CORNERS[corner][2]}__{view}'


def _require_members(actual, expected, label):
    missing = set(expected) - set(actual)
    extra = set(actual) - set(expected)
    if missing or extra:
        raise ValueError(f'{label}: missing {sorted(map(str, missing))}, '
                         f'unexpected {sorted(map(str, extra))}')


def _number(value, label, unit, *, positive=False, quantity='value'):
    if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
        raise ValueError(f'{label}: expected a finite {quantity} in {unit}')
    if positive and value <= 0:
        raise ValueError(f'{label}: expected a positive {quantity} in {unit}')
    return float(value)


def _time(value, label, *, positive=False):
    return _number(value, label, _TIME_UNIT, positive=positive, quantity='time')


def _template(kind, measured):
    if kind.endswith('_constraint'):
        return 'scalar' if measured else 'constraint'
    return 'delay'


def _shape(kind, measured):
    template = _template(kind, measured)
    if template == 'scalar':
        return 1, 1
    columns = _GRID.slews_ps if template == 'constraint' else _GRID.loads_ff
    return len(_GRID.slews_ps), len(columns)


def _input_pins(contract):
    return tuple(pin for port in contract.data['ports_in_order'] if port['direction'] == 'input'
                 for pin in contract.port_bits[port['name']])


def _power_conditions(contract):
    conditions = {mode['name']: mode['when'] for mode in contract.data['modes']}
    if conditions != {'read': 'CS & !WE', 'write': 'CS & WE', 'idle': '!CS'}:
        raise ValueError('Clock power requires the three exclusive SRAM mode predicates')
    return {mode: conditions[mode] for mode in MODE_LEVELS}


def _validated_power(power, contract):
    _power_conditions(contract)
    if (not isinstance(power, ClockPower) or not isinstance(power.modes, Mapping) or
            not isinstance(power.slew_ps, Sequence)):
        raise ValueError('Expected clock power slew and mode tables')
    _require_members(power.modes, MODE_LEVELS, 'Clock power modes')
    axis = tuple(_number(value, 'Clock power slew', 'ps', positive=True) for value in power.slew_ps)
    if not axis or any(left >= right for left, right in zip(axis, axis[1:])):
        raise ValueError('Clock power slew axis must be nonempty and strictly increasing')
    modes = {}
    for mode, values in power.modes.items():
        if not isinstance(values, EdgeEnergy):
            raise ValueError(f'{mode}: expected rise and fall power tables')
        edges = []
        for edge in (values.rise_fj, values.fall_fj):
            if not isinstance(edge, Sequence) or len(edge) != len(axis):
                raise ValueError(f'{mode}: expected one power value per clock slew')
            energy = tuple(_number(value, mode, 'fJ') for value in edge)
            if any(value < 0 for value in energy):
                raise ValueError(f'{mode}: expected nonnegative internal energy in fJ')
            edges.append(energy)
        modes[mode] = EdgeEnergy(*edges)
    return ClockPower(axis, modes)


def _validated(record, contract, inventory, limits):
    if not isinstance(record.tables, Mapping):
        raise ValueError('Timing arcs: expected a mapping')
    if not isinstance(record.clock_limits, Mapping):
        raise ValueError('Clock limits: expected a mapping')
    _require_members(record.tables, inventory, 'Timing arcs')
    _require_members(record.clock_limits, limits, 'Clock limits')
    clock_limits = {limit: _time(record.clock_limits[limit], limit, positive=True) for limit in limits}
    measured = record.input_capacitance is not None
    if measured != (record.leakage_power is not None):
        raise ValueError('Measured views require input capacitance and leakage power')
    power = record.clock_power
    if power is not None:
        if not measured:
            raise ValueError('Clock power fixtures require measured-format capacitance and leakage')
        power = _validated_power(power, contract)
    capacitances, leakage = None, None
    if measured:
        if not isinstance(record.input_capacitance, Mapping):
            raise ValueError('Input capacitance: expected a mapping')
        pins = _input_pins(contract)
        _require_members(record.input_capacitance, pins, 'Input capacitance pins')
        capacitances = {}
        for pin in pins:
            edges = record.input_capacitance[pin]
            if not isinstance(edges, Sequence) or len(edges) != 2:
                raise ValueError(f'{pin}: expected rise and fall capacitance')
            capacitances[pin] = tuple(_number(value, pin, _CAPACITANCE_UNIT, positive=True)
                                      for value in edges)
        leakage = _number(record.leakage_power, 'cell_leakage_power', _LEAKAGE_UNIT, positive=True)
    tables = {}
    for arc, kinds in inventory.items():
        source = record.tables[arc]
        if not isinstance(source, Mapping):
            raise ValueError(f'{arc} tables: expected a mapping')
        _require_members(source, kinds, f'{arc} tables')
        tables[arc] = {}
        for kind in kinds:
            label = f'{arc} {kind}'
            rows = source[kind]
            height, width = _shape(kind, measured)
            if (not isinstance(rows, Sequence) or len(rows) != height or
                    any(not isinstance(row, Sequence) or len(row) != width for row in rows)):
                raise ValueError(f'{label}: expected a {height} x {width} table')
            tables[arc][kind] = tuple(
                tuple(_time(value, f'{label}[{i},{j}]', positive=kind.endswith('_transition'))
                      for j, value in enumerate(row))
                for i, row in enumerate(rows))
    return Measurements(record.corner, tables, clock_limits, capacitances, leakage, power)


def _operating_conditions(corner):
    voltage, temperature, _ = CORNERS[corner]
    return {'process': '1', 'voltage': f'{voltage:g}', 'temperature': str(temperature)}


def _library_attributes(contract, corner, measured):
    conditions = _operating_conditions(corner)
    attrs = {
        'delay_model': 'table_lookup',
        'time_unit': f'1{_TIME_UNIT}',
        'voltage_unit': f'1{_VOLTAGE_UNIT}',
        'capacitive_load_unit': ('1', _CAPACITANCE_UNIT.lower()),
        'bus_naming_style': contract.data['scalar_bit_format'],
        'nom_process': conditions['process'],
        'nom_voltage': conditions['voltage'],
        'nom_temperature': conditions['temperature'],
        'default_operating_conditions': corner,
    }
    for edge in ('rise', 'fall'):
        for prefix, threshold in (('input_threshold', 50), ('output_threshold', 50),
                                  ('slew_lower_threshold', 20), ('slew_upper_threshold', 80)):
            attrs[f'{prefix}_pct_{edge}'] = str(threshold)
    if measured:
        attrs['leakage_power_unit'] = f'1{_LEAKAGE_UNIT}'
    return attrs


def _bus_type(port):
    left, right = port['range']
    return {
        'base_type': 'array', 'data_type': 'bit', 'bit_width': str(port['width']),
        'bit_from': str(left), 'bit_to': str(right), 'downto': 'true',
    }


def _type_name(port):
    return port['name'] + '_type'


def _memory(contract):
    address = next(p for p in contract.data['ports_in_order'] if p['role'] == 'word_address')
    return {'type': 'ram', 'address_width': str(address['width']),
            'word_width': str(contract.data['bits_per_word'])}


def _signal_attrs(contract, port):
    roles = {p['role']: p['name'] for p in contract.data['ports_in_order']}
    attrs = {'direction': port['direction'], 'related_power_pin': roles['primary_power'],
             'related_ground_pin': roles['primary_ground']}
    if port['role'] == 'read_data':
        capacitance = capacitance_pf(port['max_capacitance_ff'])
        attrs['max_capacitance'] = f'{capacitance:g}'
    return attrs


def _arc_attrs(arc):
    attrs = {'related_pin': arc.related_pin, 'timing_type': arc.timing_type}
    if arc.when:
        attrs['when'] = arc.when
    if arc.timing_type.endswith('_edge'):
        attrs['timing_sense'] = 'non_unate'
    return attrs


def _quoted_list(values):
    return '"' + ', '.join(map(str, values)) + '"'


def _power_values(values):
    # ps to ns for the slew axis, fJ to pJ for energy (pF * V**2).
    # Scale the decimal spelling to preserve every float across readback.
    return _quoted_list(Decimal(str(value)).scaleb(-3) for value in values)


class _Writer:
    def __init__(self):
        self.lines = []
        self.depth = 0

    def line(self, text):
        self.lines.append('  ' * self.depth + text)

    def begin(self, name, arg=''):
        self.line(f'{name} ({arg}) {{')
        self.depth += 1

    def end(self):
        self.depth -= 1
        self.line('}')

    def attributes(self, attrs):
        quoted = {'time_unit', 'voltage_unit', 'leakage_power_unit', 'bus_naming_style', 'voltage_name',
                  'related_power_pin', 'related_ground_pin', 'related_pin', 'when', 'clocked_on',
                  'next_state', 'function'}
        for name, value in attrs.items():
            if isinstance(value, tuple):
                self.line(f'{name} ({", ".join(value)});')
            elif name in quoted:
                self.line(f'{name} : "{value}";')
            else:
                self.line(f'{name} : {value};')

    def group(self, name, arg, attrs):
        self.begin(name, arg)
        self.attributes(attrs)
        self.end()


def _emit_pin(out, contract, pin, attrs, record):
    out.begin('pin', f'"{pin}"')
    out.attributes(attrs)
    measured = record.input_capacitance is not None
    if measured and pin in record.input_capacitance:
        rise, fall = record.input_capacitance[pin]
        out.attributes(dict(zip(_CAPACITANCE_FIELDS, (rise, fall, max(rise, fall)), strict=True)))
    if pin == contract.data['sample']['pin']:
        widths = {kind: value for kind, value in record.clock_limits.items() if kind != _PERIOD}
        out.attributes({'clock': 'true', **widths})
        # OpenSTA reads the period from a clock timing check.
        out.begin('timing')
        out.attributes({'related_pin': pin, 'timing_type': _PERIOD})
        out.begin('rise_constraint', 'scalar')
        out.line(f'values ("{record.clock_limits[_PERIOD]}");')
        out.end()
        out.end()
        if record.clock_power is not None:
            for mode, condition in _power_conditions(contract).items():
                energies = record.clock_power.modes[mode]
                out.begin('internal_power')
                out.attributes({'when': condition})
                for edge, values in (('rise', energies.rise_fj), ('fall', energies.fall_fj)):
                    out.begin(f'{edge}_power', _POWER_TEMPLATE)
                    out.line(f'values ({_power_values(values)});')
                    out.end()
                out.end()
    for arc, tables in record.tables.items():
        if arc.pin != pin:
            continue
        out.begin('timing')
        out.attributes(_arc_attrs(arc))
        for kind, rows in tables.items():
            template = _template(kind, measured)
            out.begin(kind, template)
            if template == 'scalar':
                out.line(f'values ("{rows[0][0]}");')
            else:
                out.line('values (')
                out.depth += 1
                for i, row in enumerate(rows):
                    out.line(_quoted_list(row) + (',' if i < len(rows) - 1 else ''))
                out.depth -= 1
                out.line(');')
            out.end()
        out.end()
    out.end()


def _output_state_attrs(contract):
    return {'clocked_on': contract.data['sample']['pin'], 'next_state': 'IQ'}


def macro_area_um2(contract):
    from generators.sram.core.layout import Core, OUTLINE_LAYER
    from generators.sram.lef import read_layout
    core = Core(contract)
    units = 1000 / core.tech.dbu_nm
    with NamedTemporaryFile(suffix='.gds') as gds:
        core.write_gds(gds.name)
        outline = read_layout(gds.name, outline_layer=OUTLINE_LAYER, contract=contract, inputs=core.tech).outline
    return Decimal(decimal(Fraction(outline.width() * outline.height(), units ** 2)))


_AREA_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')


def _positive_area(value):
    text = str(value)
    if not _AREA_NUMBER.fullmatch(text):
        raise ValueError('SRAM area must be one numeric token')
    try:
        area = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError('SRAM area must be finite') from exc
    if not area.is_finite() or area <= 0:
        raise ValueError('SRAM area must be positive and finite')
    return area


def format_macro_area(value):
    """Render a positive area without applying the caller's Decimal context."""
    sign, digits, exponent = _positive_area(value).as_tuple()
    end = len(digits)
    while digits[end - 1] == 0:
        end -= 1
    return format(Decimal((sign, digits[:end], exponent + len(digits) - end)), 'G')


def _cell_area_token(text):
    # The shared parser joins adjacent tokens. Read the original scalar in the
    # single top-level cell already identified by the caller.
    raw_tokens = (match[0] for match in LEX.finditer(text)
                  if not match[0].startswith(('/*', '\\\n', '\\\r\n')))
    tokens = (token for token in raw_tokens if not token.startswith('//'))
    depth, in_cell = 0, False
    for name in tokens:
        if name == '}':
            depth -= 1
            continue
        if depth == 2 and in_cell and name == 'area':
            # A line comment cannot stand in for any part of the area statement.
            if next(raw_tokens, None) == ':':
                value = next(raw_tokens, None)
                if next(raw_tokens, None) == ';':
                    return value
            break
        if next(tokens, None) == ':':
            for token in tokens:
                if token == ';':
                    break
        else:
            for token in tokens:
                if token == ')':
                    break
            if next(tokens, None) == '{':
                depth += 1
                if depth == 2:
                    in_cell = name == 'cell'
    raise ValueError('SRAM area must be one numeric token')


def check_macro_area(text, cell, expected_area_um2=None, *, require_area=False):
    if 'area' in cell.attrs:
        area = _positive_area(_cell_area_token(text))
        if expected_area_um2 is not None:
            expected, tolerance = _positive_area(expected_area_um2), Decimal('0.0001')
            # Rounding away from zero preserves the inclusive one-digit tolerance.
            difference = Context(prec=1, rounding=ROUND_UP, traps=[]).subtract(area, expected)
            if difference.copy_abs() > tolerance:
                raise ValueError(f'SRAM cell area {area} differs from expected area {expected_area_um2}')
    elif require_area or expected_area_um2 is not None:
        raise ValueError('SRAM cell is missing area')


def _emit(contract, record, name, *, timing_sha256=None, area_um2=None):
    out = _Writer()
    measured = record.input_capacitance is not None
    output = next(p for p in contract.data['ports_in_order'] if p['role'] == 'read_data')
    beyond = ', '.join(f'{ff:g}' for ff in _GRID.loads_ff if ff > output['max_capacitance_ff'])
    if timing_sha256 is None:
        out.line('/* Predictive ZPDK45 SRAM timing view. */')
    else:
        out.line(f'/* {POWER_MARKER}: Power analysis only. Unusable for functional simulation, timing or synthesis. */')
        out.line(f'/* Timing view SHA-256: {timing_sha256} */')
    out.line(f'/* {output["name"]} load columns beyond max_capacitance ({_LOAD_UNIT}): {beyond}. */')
    if measured:
        out.line(f'/* Legal-load readback opens at {READBACK_OPEN_PS} ps. '
                 f'Overload columns were measured with a {2 * Point().period_ps:g} ps cycle. */')
    out.begin('library', name)
    if timing_sha256 is not None:
        out.line(f'define ({POWER_ATTRIBUTE}, library, string);')
        out.line(f'{POWER_ATTRIBUTE} : "power_only";')
    out.attributes(_library_attributes(contract, record.corner, measured))
    out.group('operating_conditions', record.corner, _operating_conditions(record.corner))
    ports = contract.data['ports_in_order']
    for port in ports:
        if 'range' in port:
            out.group('type', _type_name(port), _bus_type(port))
    for name, (variables, axes) in _templates().items():
        if measured and name == 'constraint':
            continue
        out.begin('lu_table_template', name)
        for i, (variable, axis) in enumerate(zip(variables, axes, strict=True), start=1):
            out.attributes({f'variable_{i}': variable})
            out.line(f'index_{i} ({_quoted_list(axis)});')
        out.end()
    if record.clock_power is not None:
        out.begin('power_lut_template', _POWER_TEMPLATE)
        out.attributes({'variable_1': 'input_transition_time'})
        out.line(f'index_1 ({_power_values(record.clock_power.slew_ps)});')
        out.end()
    out.begin('cell', contract.data['master'])
    out.attributes({'is_macro_cell': 'true'})
    if area_um2 is not None:
        out.attributes({'area': format_macro_area(area_um2)})
    if measured:
        out.attributes({'cell_leakage_power': record.leakage_power})
    out.group('memory', '', _memory(contract))
    if timing_sha256 is not None:
        out.group('ff', 'IQ, IQN', _output_state_attrs(contract))
    for port in ports:
        name = port['name']
        if port['direction'] == 'inout':
            out.group('pg_pin', name, {'pg_type': port['role'], 'voltage_name': name})
            continue
        attrs = _signal_attrs(contract, port)
        if 'range' in port:
            out.begin('bus', name)
            out.attributes({'bus_type': _type_name(port), **attrs})
        if timing_sha256 is not None and port['role'] == 'read_data':
            attrs = {**attrs, 'function': 'IQ'}
        for pin in contract.port_bits[name]:
            _emit_pin(out, contract, pin, attrs, record)
        if 'range' in port:
            out.end()
    out.end()
    out.end()
    return '\n'.join([*out.lines, ''])


def _attributes(group, expected, label, *, additional=()):
    _require_members(group.attrs, (*expected, *additional), f'{label} attributes')
    for name, value in expected.items():
        if group.attrs[name] != value:
            raise ValueError(f'{label} {name}: expected {value!r}, got {group.attrs[name]!r}')


def _children(group, expected, label, *, ordered=False):
    actual = [(child.name, child.args) for child in group.groups]
    if (actual != expected if ordered else Counter(actual) != Counter(expected)):
        raise ValueError(f'{label}: expected groups {expected}, got {actual}')
    return {(child.name, child.args): child for child in group.groups}


def _numeric(value, label, *, complex_attribute):
    if isinstance(value, tuple) != complex_attribute:
        raise ValueError(f'{label}: wrong kind of numeric attribute')
    try:
        return numbers(value)
    except ValueError as exc:
        raise ValueError(f'{label}: {exc}') from exc


def _read_templates(groups, templates):
    for name, (variables, axes) in templates.items():
        label = f'Table template {name}'
        template = groups['lu_table_template', (name,)]
        _children(template, [], label)
        _attributes(template, dict(zip(('variable_1', 'variable_2'), variables, strict=True)),
                    label, additional=('index_1', 'index_2'))
        for i, axis in enumerate(axes, start=1):
            index = f'index_{i}'
            value = template.attrs[index]
            if (not isinstance(value, tuple) or len(value) != 1 or
                    tuple(_numeric(value, f'{label} {index}', complex_attribute=True)) != axis):
                raise ValueError(f'{label} {index}: axis differs from the final grid')


def _read_table(table, arc, measured):
    kind = table.name
    label = f'{arc} {kind}'
    _children(table, [], label)
    _attributes(table, {}, label, additional=('values',))
    rows = table.attrs['values']
    height, width = _shape(kind, measured)
    if not isinstance(rows, tuple) or len(rows) != height:
        raise ValueError(f'{label}: expected {height} table rows')
    result = []
    for i, row in enumerate(rows):
        values = _numeric(row, f'{label} row {i}', complex_attribute=False)
        if len(values) != width:
            raise ValueError(f'{label} row {i}: expected {width} table columns')
        result.append(tuple(values))
    return tuple(result)


def _read_period(timing, pin):
    label = f'{pin} {_PERIOD}'
    _attributes(timing, {'related_pin': pin, 'timing_type': _PERIOD}, label)
    check = ('rise_constraint', ('scalar',))
    table = _children(timing, [check], label)[check]
    _children(table, [], label)
    _attributes(table, {}, label, additional=('values',))
    rows = table.attrs['values']
    values = _numeric(rows, label, complex_attribute=True)
    if len(rows) != 1 or len(values) != 1:
        raise ValueError(f'{label}: expected one time')
    return values[0]


def _scalar(value, label):
    values = _numeric(value, label, complex_attribute=False)
    if len(values) != 1:
        raise ValueError(f'{label}: expected one value')
    return values[0]


def _read_scaled_power_row(value, label, *, energy=False):
    if not isinstance(value, tuple) or len(value) != 1:
        raise ValueError(f'{label}: expected one numeric row')
    _numeric(value, label, complex_attribute=True)
    try:
        decimals = tuple(Decimal(number.strip()) for number in value[0].split(','))
        # A negative decimal can become signed zero when converted to float.
        if energy and any(number < 0 for number in decimals):
            raise ValueError(f'{label}: expected nonnegative internal energy in fJ')
        return tuple(float(number.scaleb(3)) for number in decimals)
    except DecimalException as exc:
        raise ValueError(f'{label}: invalid decimal table data') from exc


def _read_power_template(group):
    label = 'Clock power slew template'
    _children(group, [], label)
    _attributes(group, {'variable_1': 'input_transition_time'}, label, additional=('index_1',))
    return _read_scaled_power_row(group.attrs['index_1'], label)


def _read_power_groups(groups, contract, axis):
    conditions = _power_conditions(contract)
    seen = set()
    modes = {}
    names = {condition: mode for mode, condition in conditions.items()}
    for group in groups:
        when = group.attrs.get('when')
        if group.args or when not in names or when in seen:
            raise ValueError(f'Unexpected or overlapping clock power condition {when!r}')
        seen.add(when)
        _attributes(group, {'when': when}, 'Clock internal power')
        expected = [(f'{edge}_power', (_POWER_TEMPLATE,)) for edge in ('rise', 'fall')]
        children = _children(group, expected, f'Clock power {when}')
        edges = []
        for key in expected:
            table = children[key]
            label = f'Clock power {when} {table.name}'
            _children(table, [], label)
            _attributes(table, {}, label, additional=('values',))
            edges.append(_read_scaled_power_row(table.attrs['values'], label, energy=True))
        modes[names[when]] = EdgeEnergy(*edges)
    _require_members(modes, conditions, 'Clock power modes')
    return ClockPower(axis, modes)


def _read_pin(group, pin, attrs, inventory, limits, tables, capacitances, power_groups=None):
    widths = tuple(limit for limit in limits if limit != _PERIOD)
    measured = capacitances is not None
    fields = _CAPACITANCE_FIELDS if measured and attrs['direction'] == 'input' else ()
    _attributes(group, attrs, pin, additional=(*widths, *fields))
    clock_limits = {limit: _scalar(group.attrs[limit], f'{pin} {limit}') for limit in widths}
    if fields:
        rise, fall, total = (_scalar(group.attrs[field], f'{pin} {field}') for field in fields)
        if total != max(rise, fall):
            raise ValueError(f'{pin} capacitance: expected the larger edge capacitance')
        capacitances[pin] = rise, fall
    for timing in group.groups:
        if power_groups is not None and timing.name == 'internal_power':
            power_groups.append(timing)
            continue
        if timing.name != 'timing' or timing.args:
            raise ValueError(f'{pin}: unexpected group {timing.name} {timing.args}')
        if _PERIOD in limits and timing.attrs.get('timing_type') == _PERIOD:
            if _PERIOD in clock_limits:
                raise ValueError(f'{pin}: duplicate {_PERIOD} check')
            clock_limits[_PERIOD] = _read_period(timing, pin)
            continue
        arc = Arc(pin, timing.attrs.get('related_pin'), timing.attrs.get('timing_type'),
                  timing.attrs.get('when', ''))
        if arc not in inventory:
            raise ValueError(f'{pin}: unexpected timing arc {arc}')
        if arc in tables:
            raise ValueError(f'{pin}: duplicate timing arc {arc}')
        _attributes(timing, _arc_attrs(arc), str(arc))
        kinds = inventory[arc]
        children = _children(timing, [(kind, (_template(kind, measured),)) for kind in kinds], str(arc))
        tables[arc] = {kind: _read_table(children[kind, (_template(kind, measured),)], arc, measured)
                       for kind in kinds}
    return clock_limits


def _pin_group(port):
    if port['direction'] == 'inout':
        return 'pg_pin'
    return 'bus' if 'range' in port else 'pin'


def _read_cell(cell, contract, inventory, limits, measured, power_axis, power_only):
    field = 'cell_leakage_power'
    additional = ('area',) if 'area' in cell.attrs else ()
    _attributes(cell, {'is_macro_cell': 'true'}, 'SRAM cell', additional=(field, *additional) if measured else additional)
    leakage = _scalar(cell.attrs[field], field) if measured else None
    capacitances = {} if measured else None
    ports = contract.data['ports_in_order']
    expected = [('memory', ())]
    state = 'ff', ('IQ', 'IQN')
    if power_only:
        expected.append(state)
    expected.extend((_pin_group(port), (port['name'],)) for port in ports)
    groups = _children(cell, expected, 'SRAM cell', ordered=measured)
    memory = groups['memory', ()]
    _attributes(memory, _memory(contract), 'SRAM memory')
    _children(memory, [], 'SRAM memory')
    if power_only:
        _attributes(groups[state], _output_state_attrs(contract), 'Output state stub')
        _children(groups[state], [], 'Output state stub')

    tables, clock_limits = {}, {}
    power_groups = [] if power_axis is not None else None
    for port in ports:
        name = port['name']
        kind = _pin_group(port)
        group = groups[kind, (name,)]
        if kind == 'pg_pin':
            _attributes(group, {'pg_type': port['role'], 'voltage_name': name}, name)
            _children(group, [], name)
            continue
        attrs = _signal_attrs(contract, port)
        if kind == 'bus':
            _attributes(group, {'bus_type': _type_name(port), **attrs}, name)
            bits = contract.port_bits[name]
            members = _children(group, [('pin', (bit,)) for bit in bits],
                                f'{name} bus member order', ordered=True)
            if power_only and port['role'] == 'read_data':
                attrs = {**attrs, 'function': 'IQ'}
            for bit in bits:
                _read_pin(members['pin', (bit,)], bit, attrs, inventory, (), tables, capacitances)
        elif name == contract.data['sample']['pin']:
            clock_limits = _read_pin(group, name, {'clock': 'true', **attrs},
                                     inventory, limits, tables, capacitances, power_groups)
        else:
            _read_pin(group, name, attrs, inventory, (), tables, capacitances)
    power = _read_power_groups(power_groups, contract, power_axis) if power_groups is not None else None
    return tables, clock_limits, capacitances, leakage, power


def read_library(text, corner, view, *, expected_area_um2=None, require_area=False, contract=None, measured=False, power=False):
    """Parse a fixture or timing view and fail closed on contract or table differences."""
    refuse_power_only(text)
    return _read_library(text, corner, view, contract=contract, measured=measured, power=power,
                         expected_area_um2=expected_area_um2, require_area=require_area)


def _read_library(text, corner, view, *, contract, measured, power, power_only=False, **area_checks):
    _check_units()
    contract = contract if contract is not None else load_contract()
    name = library_name(contract, corner, view)
    attrs = _library_attributes(contract, corner, measured)
    if power_only:
        name += POWER_NAME_SUFFIX
        attrs = {**attrs, 'define': (POWER_ATTRIBUTE, 'library', 'string'), POWER_ATTRIBUTE: 'power_only'}
    lib = parse(text)
    if lib.args != (name,):
        raise ValueError(f'Expected SRAM library {name}, got {lib.args}')
    _attributes(lib, attrs, 'SRAM library')
    buses = [p for p in contract.data['ports_in_order'] if 'range' in p]
    master = contract.data['master']
    expected = [('operating_conditions', (corner,)), ('cell', (master,))]
    expected += [('type', (_type_name(port),)) for port in buses]
    templates = _templates()
    if measured:
        del templates['constraint']
    expected += [('lu_table_template', (template,)) for template in templates]
    power_template = 'power_lut_template', (_POWER_TEMPLATE,)
    if power:
        expected.append(power_template)
    groups = _children(lib, expected, 'SRAM library')
    conditions = groups['operating_conditions', (corner,)]
    _attributes(conditions, _operating_conditions(corner), 'Operating conditions')
    _children(conditions, [], 'Operating conditions')
    for port in buses:
        bus = groups['type', (_type_name(port),)]
        label = f'{port["name"]} bus type'
        _attributes(bus, _bus_type(port), label)
        _children(bus, [], label)
    _read_templates(groups, templates)
    inventory = arc_tables(contract)
    limits = contract.data['timing']['clock_limits']
    axis = _read_power_template(groups[power_template]) if power else None
    check_macro_area(text, groups['cell', (master,)], **area_checks)
    cell = _read_cell(groups['cell', (master,)], contract, inventory, limits, measured, axis,
                      power_only)
    return _validated(Measurements(corner, *cell), contract, inventory, limits)


def emit_pair(early, late, *, contract=None):
    """Return a filename-to-text mapping after verifying both views and their bounds."""
    return _emit_pair(early, late, contract, release_bounds=False)


def emit_release_pair(early, late, *, contract, area_um2=None):
    """Emit a release pair whose tables and clock limits have ordered bounds."""
    return _emit_pair(early, late, contract, release_bounds=True, area_um2=area_um2)


def _emit_pair(early, late, contract, *, release_bounds, area_um2=None):
    _check_units()
    contract = contract if contract is not None else load_contract()
    if early.corner != late.corner:
        raise ValueError('SRAM Liberty pair requires the same corner')
    corner = early.corner
    names = [library_name(contract, corner, view) for view in ('min', 'max')]
    inventory = arc_tables(contract)
    limits = contract.data['timing']['clock_limits']
    early, late = (_validated(record, contract, inventory, limits) for record in (early, late))
    measured = early.input_capacitance is not None
    check_pair_bounds(early, late, release_bounds=release_bounds)
    power = early.clock_power is not None
    if power and release_bounds:
        raise ValueError('Clock power tables are only supported in prototype fixtures')
    result = {}
    for view, name, record in zip(('min', 'max'), names, (early, late), strict=True):
        text = _emit(contract, record, name, area_um2=area_um2)
        if read_library(text, corner, view, contract=contract, measured=measured, power=power) != record:
            raise ValueError(f'{name}: measurements differ after Liberty round trip')
        if area_um2 is not None and _positive_area(_cell_area_token(text)) != _positive_area(area_um2):
            raise ValueError(f'{name}: area differs after Liberty round trip')
        result[name + '.lib'] = text
    return result


def check_pair_bounds(early, late, *, release_bounds=True):
    """Check ordering and shared checks in a pair of validated views."""
    measured = early.input_capacitance is not None
    if measured != (late.input_capacitance is not None):
        raise ValueError('SRAM Liberty pair requires the same table and power format')
    if measured and (early.input_capacitance != late.input_capacitance or
                     early.leakage_power != late.leakage_power):
        raise ValueError('SRAM Liberty pair requires identical input capacitance and leakage power')
    if early.clock_power != late.clock_power:
        raise ValueError('SRAM Liberty pair requires identical clock power tables')
    for arc, kinds in early.tables.items():
        for kind, rows in kinds.items():
            delay = kind in ('cell_rise', 'cell_fall')
            if not (delay or release_bounds):
                continue
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    if value > late.tables[arc][kind][i][j]:
                        reason = 'min delay exceeds max delay' if delay else 'min exceeds max'
                        raise ValueError(f'{arc} {kind}[{i},{j}]: {reason}')
                    if measured and kind.endswith('_constraint') and value != late.tables[arc][kind][i][j]:
                        raise ValueError(f'{arc} {kind}: min and max scalar constraints differ')
    if release_bounds:
        for limit, value in early.clock_limits.items():
            if value > late.clock_limits[limit]:
                raise ValueError(f'{limit}: min exceeds max')
            if measured and value != late.clock_limits[limit]:
                raise ValueError(f'{limit}: min and max clock checks differ')

