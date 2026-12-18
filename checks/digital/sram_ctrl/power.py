# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit routed activity and reconcile OpenSTA power with independent event counts."""

from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal
from itertools import product
import re
from struct import pack, unpack

from generators.digital.flow.scripts import quote
from generators.digital.liberty.parse import numbers, parse
from . import sta
from .sta import DIGITS, NS, PF, Rejected, group, number, require

TIME_UNITS = {name: Decimal(scale) for name, scale in
              zip(('s', 'ms', 'us', 'ns', 'ps', 'fs'), ('1', '1e-3', '1e-6', '1e-9', '1e-12', '1e-15'))}
COMPONENTS = ('internal', 'switching', 'leakage', 'total')
NATIVE_GROUPS = ('Sequential', 'Combinational', 'Clock', 'Macro', 'Pad', 'Total')
POWER_DIGITS = 5  # OpenSTA accumulates power in single precision.
SWITCHING_BAND = Decimal('0.01')
SLEW_AXIS = 'input_transition_time'
LOAD_AXIS = 'total_output_net_capacitance'


@dataclass(frozen=True)
class Trace:
    # Timestamp in VCD ticks, followed by the binary value.
    changes: tuple

    def summary(self):
        bits = [bit for _, bit in self.changes]
        return dict(rises=bits[1:].count(1), falls=bits[1:].count(0), initial=bits[0], final=bits[-1])


@dataclass(frozen=True)
class Window:
    tick_s: Decimal
    start: int
    end: int
    traces: dict

    @property
    def seconds(self):
        return (self.end - self.start) * self.tick_s


def read_vcd(source, scope, required):
    """Read required scalar or vector bits once per id and verify their whole window."""
    tokens = (match[0] for match in re.finditer(r'\S+', source))

    def take():
        word = next(tokens, None)
        require(word is not None, 'activity', 'Truncated VCD')
        return word

    def payload():
        fields = []
        while (word := take()) != '$end':
            fields.append(word)
        return fields

    hierarchy, symbols, widths, scopes = [], {}, {}, set()
    scope = tuple(scope.split('/'))
    tick = None
    while (word := take()) != '$enddefinitions':
        fields = payload()
        if word == '$scope':
            require(len(fields) == 2, 'activity', 'Malformed VCD scope')
            hierarchy.append(fields[1])
            scopes.add(tuple(hierarchy))
        elif word == '$upscope':
            require(not fields and hierarchy, 'activity', 'Unbalanced VCD scopes')
            hierarchy.pop()
        elif word == '$timescale':
            scale = re.fullmatch(r'(1|10|100)(s|ms|us|ns|ps|fs)', ''.join(fields))
            require(tick is None and scale is not None, 'activity', 'Invalid VCD timescale')
            tick = int(scale[1]) * TIME_UNITS[scale[2]]
        elif word == '$var':
            require(len(fields) in (4, 5) and re.fullmatch(r'[1-9][0-9]*', fields[1]),
                    'activity', 'Malformed VCD variable')
            kind, width, ident, reference, *suffix = fields
            width = int(width)
            require(widths.setdefault(ident, width) == width, 'activity', 'VCD aliases have different widths')
            if tuple(hierarchy[:len(scope)]) != scope:
                continue
            name = '/'.join([*hierarchy[len(scope):], reference.removeprefix('\\')])
            if suffix:
                indices = re.fullmatch(r'\[(-?\d+)(?::(-?\d+))?\]', suffix[0])
                require(indices is not None, 'activity', f'Malformed vector range on {name}')
                left = int(indices[1])
                right = int(indices[2] or indices[1])
                require(abs(left - right) + 1 == width, 'activity', f'Vector width differs on {name}')
                step = 1 if right >= left else -1
                bits = [(f'{name}[{bit}]', offset) for offset, bit in enumerate(range(left, right + step, step))]
            elif width == 1:
                bits = [(name, 0)]
            else:
                bits = [(f'{name}[{bit}]', width - 1 - bit) for bit in range(width)]
            for bit, offset in bits:
                if bit in required:
                    location = ident, offset
                    require(bit not in symbols and kind not in ('real', 'realtime', 'string'),
                            'activity', f'Duplicate or non-binary VCD declaration for {bit}')
                    symbols[bit] = location
        else:
            require(word in ('$date', '$version', '$comment'), 'activity', f'Unsupported VCD declaration {word}')
    require(not payload() and not hierarchy and tick is not None and scope in scopes, 'activity',
            f'VCD scope {"/".join(scope)} or timescale missing')
    require(symbols.keys() == set(required), 'activity',
            f'Missing VCD symbols: {sorted(set(required) - symbols.keys())}')

    changes = {location: [] for location in symbols.values()}
    by_id = {}
    for ident, offset in changes:
        by_id.setdefault(ident, []).append(offset)
    timestamp = start = None
    dumping = False
    for word in tokens:
        if re.fullmatch(r'#\d+', word):
            new = int(word[1:])
            require(not dumping and (timestamp is None or new >= timestamp), 'activity',
                    'VCD timestamps are not in order')
            timestamp = new
            if start is None:
                start = timestamp
            continue
        if word.startswith('$'):
            if word == '$comment':
                payload()
            elif word in ('$dumpvars', '$dumpall', '$dumpon') and not dumping:
                dumping = True
            elif word == '$end' and dumping:
                dumping = False
            else:
                raise Rejected('activity', f'Unsupported VCD window command {word}')
            continue
        kind = word[0].lower()
        if kind in ('b', 'r', 's'):
            ident, value = take(), word[1:].lower()
        else:
            ident, value = word[1:], kind
        require(ident in widths, 'activity', f'VCD update for undeclared id {ident!r}')
        if ident not in by_id:
            continue
        if timestamp is None:
            timestamp = start = 0  # dumpvars may precede the first explicit tick.
        width = widths[ident]
        require(kind not in ('r', 's') and re.fullmatch(r'[01xz]+', value)
                and len(value) <= width and (kind == 'b' or width == 1),
                'activity', f'Invalid binary VCD value for {ident!r}')
        fill = value[0] if value[0] in 'xz' else '0'
        value = value.rjust(width, fill)
        for offset in by_id[ident]:
            trace = changes[ident, offset]
            bit = int(value[offset]) if value[offset] in '01' else value[offset]
            # Keep the settled value at each tick, dropping zero-duration changes.
            if trace and trace[-1][0] == timestamp:
                trace.pop()
            if not trace or trace[-1][1] != bit:
                trace.append((timestamp, bit))
    require(not dumping and start is not None and timestamp > start, 'activity',
            'VCD has no complete, nonempty time window')
    traces = {}
    for name, location in symbols.items():
        trace = changes[location]
        require(trace and trace[0][0] == start and all(bit in (0, 1) for _, bit in trace),
                'activity', f'Uninitialized or unknown VCD history for {name}')
        traces[name] = Trace(tuple(trace))
    return Window(tick, start, timestamp, traces)


@dataclass(frozen=True)
class Printed:
    value: Decimal
    half_digit: Decimal

    @classmethod
    def read(cls, text):
        value = number(text)
        require(value >= 0, 'power', f'Negative printed power {text}')
        # A printed zero in the scientific format is exact at the other
        # components' scale. Its exponent is always +00 even for tiny powers.
        half = Decimal(5).scaleb(value.as_tuple().exponent - 1) if value else Decimal(0)
        return cls(value, half)


def summed(values):
    return Printed(sum(value.value for value in values), sum(value.half_digit for value in values))


def reconcile(measured, expected, label, band=Decimal(0)):
    difference = abs(measured.value - expected.value)
    tolerance = measured.half_digit + expected.half_digit + abs(expected.value) * band
    require(difference <= tolerance, 'power',
            f'{label}: {measured.value} W versus {expected.value} W (allowance {tolerance} W)')
    return tolerance


def power_table(text, *, instances=False):
    require(text.count('Power (Watts)') == 1, 'power', 'OpenSTA power report lacks watt units')
    watt = rf'[+-]?\d\.\d{{{POWER_DIGITS}}}e[+-]\d+'
    values = r'\s+'.join([f'({watt})'] * 4)
    pattern = (rf'^\s*{values}\s+(\S+)\s*$' if instances else rf'^(\S+)\s+{values}\s+\d+\.\d+%\s*$')
    rows = {}
    for line in text.splitlines():
        match = re.fullmatch(pattern, line)
        if match is None:
            if line.strip() and not re.fullmatch(r'\s*(?:[-]+|(?:Group\s+)?Internal\s+Switching\s+Leakage\s+Total'
                                                  r'|(?:Power\s+){4}\(Watts\)|(?:\d+\.\d+%\s*){3})\s*', line):
                raise Rejected('power', f'Malformed OpenSTA power row {line!r}')
            continue
        if instances:
            *parts, name = match.groups()
        else:
            name, *parts = match.groups()
        require(name not in rows, 'power', f'Duplicate power row {name}')
        row = dict(zip(COMPONENTS, map(Printed.read, parts), strict=True))
        reconcile(row['total'], summed([row[key] for key in COMPONENTS[:3]]), f'{name} component sum')
        rows[name] = row
    require(rows and (instances or tuple(rows) == NATIVE_GROUPS), 'power', f'Incomplete power table: {list(rows)}')
    return rows


def group_sum(rows):
    return {key: summed([row[key] for row in rows]) for key in COMPONENTS}


def power_sums(design, instances, groups):
    members = [name for names in groups.values() for name in names]
    require(len(members) == len(set(members)) and set(members) == instances.keys(), 'power',
            f'Instance power inventory differs: {sorted(set(members) ^ instances.keys())}')
    logical = {name: group_sum([instances[inst] for inst in names]) for name, names in groups.items()}
    for source, rows in (('native groups', list(design.values())[:-1]),
                         ('instances', list(instances.values())), ('instance groups', list(logical.values()))):
        sums = group_sum(rows)
        for key in COMPONENTS:
            reconcile(design['Total'][key], sums[key], f'{source} {key} sum')
    return logical


def coupon_reports(config, terms, nets):
    pins = {f'{config["memory"]}/{term[key]}' for term in terms for key in ('pin', 'related_pin') if term[key]}
    outputs = {row['driver']: net for net, row in nets.items() if row['driver'] in pins}
    inputs = {pin for row in nets.values() for pin in row['terminals']
              if pin in pins and row['terminals'][pin] == 'input'}
    return sorted(inputs), outputs


def commands(top, netlist, views, sdc, spef, nets, config, window, vcd, coupon):
    pins = [quote(pin) for pin in config['constants']]
    constants = group('constants', 'foreach name [list ' + ' '.join(pins) + '] {'
                      'puts "$name\t[sta::pin_sim_logic_value [zpin $name]]"}')
    script = sta.setup(top, netlist, [f'read_liberty {quote(view)}' for view in views],
                       sdc, spef, after_link=constants)
    script += sta.network_commands(nets)
    script += group('clocks', 'zclocks')
    script += group('activity', f'read_vcd -scope {quote(window["scope"])} {quote(vcd)}',
                    'report_activity_annotation -report_unannotated -report_annotated')
    script += group('power', f'report_power -digits {POWER_DIGITS}')
    script += group('instances', 'foreach inst [sta::network_leaf_instances] {'
                    'puts "[get_full_name $inst]\t[get_property $inst ref_name]"}')
    script += group('instance-power', f'report_power -digits {POWER_DIGITS} -instances [sta::network_leaf_instances]')
    pins, outputs = coupon_reports(config, coupon['modes'][window['mode']]['energy'], nets)
    for index, pin in enumerate(pins):
        script += group(f'coupon-slew/{index}', f'report_slews -digits {DIGITS} [zpin {quote(pin)}]')
    for index, net in enumerate(power_load_nets(config, outputs)):
        script += group(f'power-load/{index}', f'report_net -digits {DIGITS} {quote(net)}')
    return sta.wrap(script)


def power_load_nets(config, outputs):
    return sorted(config['switching_nets'].keys() | outputs.values())


def annotated(text):
    sections = re.split(r'^(Annotated pins:|Unannotated pins:)\s*$', text, flags=re.M)
    require(len(sections) == 5 and sections[1:4:2] == ['Annotated pins:', 'Unannotated pins:'],
            'activity', 'Missing OpenSTA VCD annotation list')
    header, _, positive, _, negative = sections
    counts = {}
    for line in header.splitlines():
        if not line.strip():
            continue
        if match := re.fullmatch(r'Annotated (\d+) pin activities\.', line):
            key, count = 'read', match[1]
        elif match := re.fullmatch(r'(\S+)\s+(\d+)', line):
            key, count = match.groups()
        else:
            raise Rejected('activity', f'OpenSTA VCD diagnostic: {line.strip()}')
        require(key not in counts, 'activity', f'Duplicate annotation count {key}')
        counts[key] = int(count)
    found = {}
    for line in positive.splitlines():
        if not line.strip():
            continue
        origin, name = line.split()
        require(name not in found, 'activity', f'Duplicate annotated pin {name}')
        found[name] = origin
    missing = negative.split()
    require(counts.keys() <= {'read', 'vcd', 'unannotated'}
            and counts.get('read') == len(found) == counts.get('vcd', 0) and set(found.values()) <= {'vcd'}
            and len(missing) == counts.get('unannotated', 0)
            and len(set(missing)) == len(missing) and not set(missing) & found.keys(),
            'activity', 'Native VCD counts, origins and pin list disagree')
    return found, missing


def activity(blocks, nets, config, window, source):
    positive, negative = annotated(blocks['activity'])
    constants = dict(line.split('\t') for line in blocks['constants'].splitlines())
    require(constants == {pin: str(value) for pin, value in config['constants'].items()},
            'activity', f'Native static constants differ: {constants}')
    names = set(config['constants'])
    for net in window['expected']:
        pins = set(nets[net]['terminals'])
        require(pins <= positive.keys(), 'activity',
                f'Missing native VCD annotation on {net}: {sorted(pins - positive.keys())}')
        names.update(pins | {net})
    vcd = read_vcd(source, window['scope'], names)
    require([vcd.start, vcd.end] == window['interval_ticks'] and vcd.tick_s == number(window['tick_seconds']),
            'activity', 'VCD interval or timescale differs')
    traces, counts = {}, {}
    for net, expectation in window['expected'].items():
        trace = vcd.traces[net]
        require(all(vcd.traces[pin] == trace for pin in nets[net]['terminals']),
                'activity', f'Routed VCD aliases or terminal histories differ on {net}')
        count = trace.summary()
        require(count == expectation, 'activity', f'VCD activity on {net}: expected {expectation}, observed {count}')
        traces[net], counts[net] = trace, count
    for pin, value in config['constants'].items():
        require(vcd.traces[pin].changes == ((vcd.start, value),), 'activity',
                f'VCD changes an explicit constant at {pin}')
    return vcd, traces, dict(annotated_pins=sorted(positive), unannotated_pins=sorted(negative),
                             counts=counts, seconds=vcd.seconds, constants=constants)


def check_clock(blocks, config, vcd, traces):
    clock = config['clock']
    clocks = sta.clocks(blocks['clocks'])
    require(clock['name'] in clocks, 'activity', 'Power clock missing from the SDC')
    native = clocks[clock['name']]
    for net in clock['nets']:
        changes = traces[net].changes[1:]
        periods = {}
        for edge in (0, 1):
            times = [tick for tick, value in changes if value == edge]
            periods[edge] = [(b-a) * vcd.tick_s * NS for a, b in zip(times, times[1:])]
        widths = [((b-a) * vcd.tick_s * NS, 'high_ns' if value else 'low_ns')
                  for (a, value), (b, _) in zip(changes, changes[1:])]
        epsilon = max(vcd.tick_s * NS, Decimal('0.000002'))
        intervals = [period for edges in periods.values() for period in edges]
        if not intervals and len(changes) == 2 and traces[net].changes[0][1] == changes[-1][1]:
            intervals = [vcd.seconds * NS]
            # The opening and closing pieces of the other phase span the
            # window boundary when the trace contains a single complete cycle.
            widths.append((intervals[0] - widths[0][0], 'high_ns' if changes[-1][1] else 'low_ns'))
        require(any(value == 1 for _, value in changes) and any(value == 0 for _, value in changes)
                and intervals and all(abs(period - native['period_ns']) <= epsilon for period in intervals),
                'activity', f'VCD clock period differs on {net}')
        if net == clock['root']:
            require(all(abs(width - native[key]) <= epsilon for width, key in widths),
                    'activity', f'VCD clock root waveform differs on {net}')
    return native


def _condition_tokens(expression):
    pattern = r"(?P<atom>[A-Za-z_][\w./]*(?:\[-?\d+\])?|[01])|[!~*+&|^()']"
    matches = list(re.finditer(pattern, expression))
    require(''.join(match[0] for match in matches) == re.sub(r'\s+', '', expression), 'model coverage',
            f'Unsupported Liberty power condition {expression!r}')
    previous = None
    for match in matches:
        starts_term = match.lastgroup == 'atom' or match[0] in ('(', '!', '~')
        if previous is not None and previous.end() < match.start() and starts_term:
            if previous.lastgroup == 'atom' or previous[0] in (')', "'"):
                yield '*'
        yield match[0]
        previous = match


def _power_condition(expression):
    return sta.condition(''.join(_condition_tokens(expression)))


def predicate(expression, state):
    """Evaluate Liberty Boolean conditions over the coupon's binary controls."""
    tokens = list(_condition_tokens(expression))
    if not tokens:
        return True
    terms = iter([*tokens, ''])
    current = next(terms)

    def advance():
        nonlocal current
        old = current
        current = next(terms, '')
        return old

    def term():
        token = advance()
        if token in ('!', '~'):
            return not term()
        if token == '(':
            value = binary(0)
            require(advance() == ')', 'model coverage', f'Unbalanced power condition {expression!r}')
        else:
            require(token in state or token in ('0', '1'), 'model coverage',
                    f'Undeclared control {token!r} in power condition {expression!r}')
            value = state[token] if token in state else int(token)
        while current == "'":
            advance()
            value = not value
        return bool(value)

    precedence = {'+': 1, '|': 1, '^': 2, '*': 3, '&': 3}

    def binary(minimum):
        left = term()
        while (rank := precedence.get(current, -1)) >= minimum:
            operation = advance()
            right = binary(rank + 1)
            if operation in ('+', '|'):
                left = left or right
            elif operation == '^':
                left = left != right
            else:
                left = left and right
        return left

    result = binary(0)
    require(not current, 'model coverage', f'Unsupported Liberty power condition {expression!r}')
    return result


def library_at_voltage(text, voltage):
    try:
        liberty = parse(text)
        name = liberty.attrs.get('default_operating_conditions')
        conditions = [item for item in liberty.children('operating_conditions') if item.args == (name,)]
        require(len(conditions) == 1 and number(conditions[0].attrs.get('voltage')) == voltage
                and number(liberty.attrs.get('nom_voltage')) == voltage, 'model coverage',
                'Power Liberty operating voltage differs from the manifest')
        return liberty
    except Rejected:
        raise
    except ValueError as error:
        raise Rejected('model coverage', f'Malformed power Liberty: {error}') from error


def model_groups(cell):
    groups = {}
    pins = [pin for parent in (cell, *cell.children('bus'), *cell.children('bundle'))
            for pin in parent.children('pin')]
    for pin in pins:
        for power in pin.children('internal_power'):
            common = power.children('power')
            for edge in ('rise', 'fall'):
                tables = power.children(f'{edge}_power') + common
                signature = (pin.args[0], power.attrs.get('related_pin', ''),
                             _power_condition(power.attrs.get('when', '')), edge)
                require(len(tables) == 1 and signature not in groups, 'model coverage',
                        f'Missing or duplicate internal power table {signature}')
                try:
                    numbers(tables[0].attrs['values'])
                except (KeyError, ValueError) as error:
                    raise Rejected('model coverage', f'Invalid internal power table {signature}') from error
                groups[signature] = pin, tables[0]
    return groups


def verify_leakage(cell):
    values = [number(item.attrs['value']) for item in cell.children('leakage_power')]
    if 'cell_leakage_power' in cell.attrs:
        values.append(number(cell.attrs['cell_leakage_power']))
    require(values and min(values) >= 0, 'model coverage',
            f'Missing or invalid leakage characterization for {cell.args[0]}')


def coupon_signature(term):
    return term['pin'], term['related_pin'], _power_condition(term['when']), term['edge']


def verify_coupon(config, coupon, memory_liberty):
    """Bind the supplier's mode energies and coverage to the loaded macro view."""
    cells = [cell for cell in memory_liberty.children('cell') if cell.args == (coupon['master'],)]
    require(len(cells) == 1, 'model coverage', f'Cannot identify macro {coupon["master"]} in power view')
    actual = model_groups(cells[0])
    allowed = {coupon_signature(term) for mode in coupon['modes'].values() for term in mode['energy']}
    require(actual.keys() == allowed, 'model coverage',
            f'Macro power tables differ. Missing {sorted(allowed - actual.keys())}; '
            f'extra {sorted(actual.keys() - allowed)}')
    keys = tuple(config['controls'])
    for values in product((0, 1), repeat=len(keys)):
        state = dict(zip(keys, values, strict=True))
        active = [mode for mode in coupon['modes'].values() if all(state[k] == v for k, v in mode['select'].items())]
        require(len(active) == 1, 'model coverage', f'Power modes overlap or leave a gap at {state}')
        expected = {coupon_signature(term) for term in active[0]['energy']}
        observed = {entry for entry in actual if predicate(entry[2], state)}
        require(expected == observed, 'model coverage', f'Exclusive power groups disagree with coupon at {state}')
    return actual


def liberty_power_units(liberty):
    def unit(name, default, scales):
        text = liberty.attrs.get(name, default).strip().lower()
        match = re.fullmatch(rf'({sta.NUMBER})\s*([a-z]+)', text)
        require(match is not None and match[2] in scales, 'model coverage',
                f'Unsupported {name} in macro power Liberty: {text}')
        return number(match[1]) * scales[match[2]]

    time = unit('time_unit', '1ns', TIME_UNITS)
    voltage = unit('voltage_unit', '1v', {'v': Decimal(1), 'mv': Decimal('1e-3')})
    magnitude, suffix = liberty.attrs.get('capacitive_load_unit', ('1', 'pf'))
    require(suffix in ('ff', 'pf') and min(time, voltage, number(magnitude)) > 0, 'model coverage',
            'Invalid macro power Liberty units')
    cap_pf = number(magnitude) * (Decimal('0.001') if suffix == 'ff' else 1)
    return time * NS, cap_pf, voltage ** 2 * cap_pf / PF


def table_grid(table, liberty):
    def row(text):
        return [number(value.strip()) for value in text.split(',')]

    raw_values = table.attrs['values']
    require(isinstance(raw_values, tuple), 'model coverage', 'Internal power values must be table rows')
    values = [row(text) for text in raw_values]
    grid = {}
    if table.args != ('scalar',):
        templates = [item for item in liberty.children('power_lut_template') if item.args == table.args]
        require(len(table.args) == len(templates) == 1, 'model coverage',
                f'Missing or duplicate power LUT template {table.args}')
        attrs = templates[0].attrs
        axes = sorted(key for key in attrs if key.startswith('variable_'))
        require(axes in (['variable_1'], ['variable_1', 'variable_2']), 'model coverage',
                f'Unsupported power LUT dimensions {axes}')
        for index, axis in enumerate(axes, 1):
            variable = attrs[axis]
            require(variable in (SLEW_AXIS, LOAD_AXIS) and variable not in grid, 'model coverage',
                    f'Unsupported or duplicate power LUT variable {variable}')
            key = f'index_{index}'
            indices = table.attrs.get(key, attrs.get(key))
            require(isinstance(indices, tuple) and len(indices) == 1, 'model coverage',
                    f'Missing or invalid power LUT indices for {variable}')
            grid[variable] = row(indices[0])
            require(all(a < b for a, b in zip(grid[variable], grid[variable][1:])), 'model coverage',
                    f'Unordered power LUT indices for {variable}')
    require({key for key in table.attrs if key.startswith('index_')}
            <= {f'index_{i}' for i in range(1, len(grid) + 1)}, 'model coverage',
            'Power LUT index has no template axis')
    height, width = ([1, 1] + [len(axis) for axis in grid.values()])[-2:]
    require(len(values) == height and all(len(row) == width for row in values), 'model coverage',
            'Internal power values do not match power LUT dimensions')
    return grid, values


def float32(value):
    return unpack('!f', pack('!f', float(value)))[0]


def interpolate(axis, values, point):
    if len(axis) == 1:
        return values[0]
    # Extend the nearest interval at the ends, as in the native table lookup.
    i = min(max(bisect_right(axis, point) - 1, 0), len(axis) - 2)
    # OpenSTA reports float32 coordinates. A printed grid point can differ
    # from the decimal Liberty index and must still select the stored value.
    native_point = float32(point)
    for index in (i, i + 1):
        if native_point == float32(axis[index]):
            return values[index]
    fraction = (point - axis[i]) / (axis[i + 1] - axis[i])
    return values[i] + fraction * (values[i + 1] - values[i])


def evaluate_table(grid, values, point):
    if not grid:
        return values[0][0]
    *outer, inner = grid
    rows = [interpolate(grid[inner], row, point[inner]) for row in values]
    return interpolate(grid[outer[0]], rows, point[outer[0]]) if outer else rows[0]


def related_edge(pin, related, edge):
    senses = {arc.attrs.get('timing_sense', 'non_unate') for arc in pin.children('timing')
              if related in arc.attrs.get('related_pin', '').split()}
    require(not ('negative_unate' in senses and len(senses) > 1), 'model coverage',
            f'Ambiguous slew direction for {related} to {pin.args[0]}')
    if 'negative_unate' in senses:
        return 'fall' if edge == 'rise' else 'rise'
    return edge


def coupon_edges(config, coupon, mode, nets, blocks, loads, liberty):
    models = verify_coupon(config, coupon, liberty)
    terms = coupon['modes'][mode]['energy']
    inputs, outputs = coupon_reports(config, terms, nets)
    slews = {pin: blocks.get(f'coupon-slew/{index}', '') for index, pin in enumerate(inputs)}
    time_ns, cap_pf, energy_j = liberty_power_units(liberty)
    band = number(coupon['relative_band'])
    result = []
    for term in terms:
        name, related, when, edge = coupon_signature(term)
        pin, table = models[name, related, when, edge]
        path = f'{config["memory"]}/{name}'
        label = f'{mode} {name} {edge} coupon edge'
        try:
            grid, values = table_grid(table, liberty)
            output = path in outputs
            require(not grid or output or path in slews, 'model coverage', f'Missing routed power pin {path}')
            lookup, point = {}, {}
            if SLEW_AXIS in grid:
                source = f'{config["memory"]}/{related}' if output else path
                sense = related_edge(pin, related, edge) if output else edge
                require(source in slews, 'model coverage', f'Missing routed slew pin {source}')
                slew = sta.pin_slews(slews[source], source)[sense][1]
                point.update(slew_pin=source, slew_edge=sense, slew_ns=slew)
                grid[SLEW_AXIS] = [index * time_ns for index in grid[SLEW_AXIS]]
                lookup[SLEW_AXIS] = slew
            if LOAD_AXIS in grid:
                require(not output or outputs[path] in loads, 'model coverage', f'Missing routed load for {path}')
                load = loads[outputs[path]][1] if output else Decimal(0)
                point.update(load_pf=load)
                grid[LOAD_AXIS] = [index * cap_pf for index in grid[LOAD_AXIS]]
                lookup[LOAD_AXIS] = load
            observed = evaluate_table(grid, values, lookup) * energy_j
        except (KeyError, ValueError) as error:
            raise Rejected('model coverage', f'{label}: {error}') from error
        expected = number(term['joules'])
        allowance = expected * band
        if observed < 0 or abs(observed - expected) > allowance:
            coordinates = []
            if 'slew_ns' in point:
                coordinates.append(f'{point["slew_pin"]} {point["slew_edge"]} slew {point["slew_ns"]} ns')
            if 'load_pf' in point:
                coordinates.append(f'load {point["load_pf"]} pF')
            location = ', '.join(coordinates) or 'scalar table'
            raise Rejected('model coverage', f'{label} ({when}): Liberty {observed.normalize():.6g} J versus coupon '
                           f'{expected:.6g} J at {location} (allowance {allowance.normalize():.6g} J)')
        result.append(dict(point, table_joules=observed, coupon_joules=expected, allowance_j=allowance))
    return result


def macro_power(config, coupon, window, vcd, traces, measured, edges):
    mode = coupon['modes'][window['mode']]
    for pin, value in mode['select'].items():
        net = config['controls'][pin]
        changes = traces[net].changes
        require(len(changes) == 1, 'activity',
                f'Unsupported mixed workload: {net} changes inside a mode-isolated window')
        require(changes[0][1] == value, 'activity',
                f'Expected {window["mode"]} VCD mode, observed {net}={changes[0][1]}')
    energy = Decimal(0)
    contributions = []
    for term, model in zip(mode['energy'], edges, strict=True):
        net = term['event_net']
        transition = 'rises' if term['edge'] == 'rise' else 'falls'
        count = traces[net].summary()[transition]
        contribution = number(term['joules']) * count
        energy += contribution
        contributions.append(dict(model, pin=term['pin'], net=net, edge=term['edge'], events=count,
                                  energy_j=contribution, watts=contribution / vcd.seconds,
                                  table_watts=model['table_joules'] * count / vcd.seconds))
    expected = energy / vcd.seconds
    allowance = reconcile(measured, Printed(expected, Decimal(0)), f'{window["mode"]} macro coupon',
                          number(coupon['relative_band']))
    return dict(mode=window['mode'], controls=mode['select'], contributions=contributions,
                expected_w=expected, measured_w=measured.value, allowance_w=allowance)


def switching_power(loads, instances, nets, config, vcd, traces):
    by_instance = {}
    measured_loads = {}
    for net, instance in config['switching_nets'].items():
        low, high = loads[net]
        require(low == high, 'power', f'OpenSTA reported ambiguous power load on {net}')
        measured_loads[net] = high
        count = traces[net].summary()
        transitions = count['rises'] + count['falls']
        rate = transitions * number(config['voltage_v']) ** 2 / (2 * PF * vcd.seconds)
        # Propagate the last printed digit of the native capacitance.
        load_rounding = Decimal(5).scaleb(high.as_tuple().exponent - 1)
        by_instance.setdefault(instance, []).append(Printed(rate * high, rate * load_rounding))
        require(nets[net]['driver'].startswith(instance + '/'), 'power',
                f'Switching net {net} is not driven by {instance}')
    measured = {}
    for name, entries in by_instance.items():
        measured[name] = expected = summed(entries)
        # The power engine and the independent calculation use different
        # arithmetic precision. Use the project's switching comparison band.
        reconcile(instances[name]['switching'], expected, f'{name} VCD switching', band=SWITCHING_BAND)
    return measured_loads, {name: value.value for name, value in measured.items()}


def evaluate(blocks, nets, spef, allowed, config, window, source, views, coupon):
    units = sta.units(blocks['units'])
    annotation = sta.network(blocks, nets, spef, allowed)
    vcd, traces, observed = activity(blocks, nets, config, window, source)
    clock = check_clock(blocks, config, vcd, traces)
    voltage = number(config['voltage_v'])
    cells, memory = (library_at_voltage(view, voltage) for view in views)
    mode = window['mode']
    _, outputs = coupon_reports(config, coupon['modes'][mode]['energy'], nets)
    loads = {net: sta.capacitive_load(blocks[f'power-load/{index}'], net)['total_pf']
             for index, net in enumerate(power_load_nets(config, outputs))}
    edges = coupon_edges(config, coupon, mode, nets, blocks, loads, memory)
    design = power_table(blocks['power'])
    instances = power_table(blocks['instance-power'], instances=True)
    masters = dict(line.split('\t') for line in blocks['instances'].splitlines())
    require(masters.keys() == instances.keys() and masters.get(config['memory']) == coupon['master'],
            'model coverage', 'Native power instance or macro master differs')
    groups = power_sums(design, instances, config['groups'])
    all_cells = {cell.args[0]: cell for lib in (cells, memory) for cell in lib.children('cell')}
    for master in set(masters.values()):
        require(master in all_cells, 'model coverage', f'Missing power model for {master}')
        verify_leakage(all_cells[master])
    for name, members in config['groups'].items():
        if 'internal' in window['positive'].get(name, ()):
            require(any(model_groups(all_cells[masters[inst]]) for inst in members), 'model coverage',
                    f'No characterized internal power table in group {name}')
    require(design['Total']['leakage'].value > 0, 'power', 'Design leakage must be positive')
    if window['mode'] != 'clocked-idle':
        require(all(design['Total'][key].value > 0 for key in ('internal', 'switching')),
                'power', 'Active design internal and switching power must be positive')
    require(groups['clock']['leakage'].value > 0 and groups['memory']['leakage'].value > 0, 'power',
            'Clock and memory leakage must be positive')
    for name, components in window['positive'].items():
        require(all(groups[name][key].value > 0 for key in components), 'power',
                f'{name} lacks positive expected {components} in the {window["mode"]} window')
    coupon_result = macro_power(config, coupon, window, vcd, traces, instances[config['memory']]['internal'], edges)
    caps, switching = switching_power(loads, instances, nets, config, vcd, traces)

    def values(table):
        return {name: {key: value.value for key, value in row.items()} for name, row in table.items()}

    result = dict(units=dict(units, report_power='W'), annotation=annotation, activity=observed,
                  clock=clock, voltage_v=voltage, native_groups_w=values(design),
                  instances_w=values(instances), instance_groups_w=values(groups), macro_coupon=coupon_result,
                  switching_from_vcd_w=switching, measured_loads_pf=caps)
    return result, instances, design['Total']


def compare_delta(config, baseline, loaded):
    net = config['delta_load']['net']
    voltage = number(config['voltage_v'])
    base_report, base_inst, base_total = baseline
    loaded_report, loaded_inst, loaded_total = loaded
    count = base_report['activity']['counts'][net]
    seconds = base_report['activity']['seconds']
    delta_pf = number(config['delta_load']['picofarads'])
    require(count['initial'] == count['final'] and count['rises'] > 0, 'activity',
            'Switching load probe requires a toggling net with identical beginning and end states')
    for name, load in loaded_report['measured_loads_pf'].items():
        change = load - base_report['measured_loads_pf'][name]
        target = delta_pf if name == net else 0
        require(abs(change - target) <= Decimal('0.000001'), 'power',
                f'Switching load probe changed {name} by {change} pF; expected {target}')
    expected = delta_pf / PF * voltage ** 2 * count['rises'] / seconds
    results = {}
    instance = config['switching_nets'][net]
    for name, first, last in (('design', base_total, loaded_total),
                              (instance, base_inst[instance], loaded_inst[instance])):
        a, b = first['switching'], last['switching']
        delta = Printed(b.value - a.value, a.half_digit + b.half_digit)
        rounding = reconcile(delta, Printed(expected, Decimal(0)), f'{name} added ground load', band=SWITCHING_BAND)
        for key in ('internal', 'leakage'):
            reconcile(last[key], first[key], f'{name} unchanged {key}')
        results[name] = dict(baseline_w=a.value, loaded_w=b.value, difference_w=delta.value, allowance_w=rounding)
    for name, row in base_inst.items():
        if name != instance:
            reconcile(loaded_inst[name]['switching'], row['switching'], f'{name} unchanged switching')
    return dict(net=net, added_pf=delta_pf, voltage_v=voltage, rising_transitions=count['rises'],
                window_seconds=seconds, expected_switching_delta_w=expected, measured=results)
