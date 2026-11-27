# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the pinned OpenSTA expanded path and delay-calculation reports."""

from bisect import bisect_right
from dataclasses import dataclass, replace
from decimal import Decimal
import math
import re

from generators.digital.flow.scripts import quote
from generators.digital.liberty.parse import numbers


NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?'
POINT = re.compile(r'^\s*([-+\d.eE ]+)\s+([\^v])\s+(\S+) \((\S+)\)\s*$')
CLOCK = re.compile(rf'^\s*{NUMBER}\s+({NUMBER})\s+clock (\S+) \(rise edge\)\s*$',
                   re.M)


def scalar(text, pattern, label):
    matches = re.findall(pattern, text, re.M)
    if len(matches) != 1 or not math.isfinite(float(matches[0])):
        raise ValueError(f'Expected one finite {label}')
    return 1000 * float(matches[0])


@dataclass(frozen=True)
class Point:
    pin: str
    master: str
    rising: bool
    time_ps: float
    delay_ps: float
    slew_ps: float | None
    load_ff: float | None

    @property
    def instance(self):
        return self.pin.rpartition('/')[0]

    @property
    def port(self):
        return self.pin.rpartition('/')[2]

    @property
    def edge(self):
        return '^' if self.rising else 'v'


@dataclass(frozen=True)
class Arc:
    source: Point
    sink: Point

    @property
    def key(self):
        return self.source.pin, self.sink.pin


@dataclass(frozen=True)
class TimingPath:
    group: str
    launch_clock: tuple[Point, ...]
    data: tuple[Point, ...]
    capture_clock: tuple[Point, ...]
    origin_ps: float
    capture_origin_ps: float
    setup_ps: float
    crpr_ps: float
    slack_ps: float
    mode: str = 'max'
    hold_ps: float | None = None
    required_ps: float | None = None

    @property
    def arrival_ps(self):
        return self.data[-1].time_ps - self.origin_ps

    @property
    def period_ps(self):
        return self.capture_origin_ps - self.origin_ps

    @property
    def capture_latency_ps(self):
        return self.capture_clock[-1].time_ps - self.capture_origin_ps

    @property
    def data_arcs(self):
        return cell_arcs((*self.launch_clock[-1:], *self.data))

    @property
    def clock_arcs(self):
        return cell_arcs(self.launch_clock), cell_arcs(self.capture_clock)

    def points(self):
        return (*self.launch_clock, *self.data, *self.capture_clock)

    def signature(self):
        return tuple((point.pin, point.master, point.rising) for point in self.points())


def cell_arcs(points):
    return tuple(Arc(a, b) for a, b in zip(points, points[1:])
                 if a.instance and a.instance == b.instance and a.port not in ('Q', 'Y'))


def read_path(text, *, detailed, mode='max', registers=False):
    """Select a rising-clock setup or hold path, excluding async checks."""
    if f'SUMMARY {mode}' in text:
        text = text.split(f'SUMMARY {mode}', 1)[1].split('SUMMARY min', 1)[0]
    possible = []
    for block in re.split(r'(?=^Startpoint: )', text, flags=re.M)[1:]:
        start = re.search(r'^Startpoint: (\S+) \((rising edge-triggered flip-flop|input port)', block, re.M)
        end = re.search(r'^Endpoint: (\S+) \((rising edge-triggered flip-flop|output port)', block, re.M)
        if not start or not end:
            continue
        input_port, output_port = start[2] == 'input port', end[2] == 'output port'
        if mode == 'max' and (input_port or output_port or 'library setup time' not in block):
            continue
        if registers and (input_port or output_port):
            continue
        if f'Path Type: {mode}' not in block:
            raise ValueError(f'Expected {mode} path report')
        if mode == 'min' and not output_port and 'library hold time' not in block:
            continue
        slack = scalar(block, rf'^\s*({NUMBER})\s+slack \((?:MET|VIOLATED)\)\s*$', 'slack')
        possible.append((slack, start[1], end[1], input_port, output_port, block))
    if not possible:
        raise ValueError(f'No rising-clock {mode} path in timing report')
    slack, start, end, input_port, output_port, block = min(possible, key=lambda item: item[0])
    groups = re.findall(r'^Path Group: (\S+)\s*$', block, re.M)
    if len(groups) != 1:
        raise ValueError('Expected one path group')
    expanded = block.split('data required time', 1)[0]
    clocks = list(CLOCK.finditer(expanded))
    if len(clocks) != 2:
        raise ValueError('Expected one rise on each expanded clock path')
    source_edge, target_edge = clocks
    launch, capture = expanded[:target_edge.start()], expanded[target_edge.start():]
    # The subtraction at the end repeats the arrival with a sign.
    arrivals = re.findall(r'^[ \t]*(?:(.*?)[ \t]+)?data arrival time[ \t]*\r?$',
                          launch[source_edge.end():], re.M)
    if (len(arrivals) != 1 or not re.fullmatch(NUMBER, arrivals[0])
            or not math.isfinite(1000 * float(arrivals[0]))):
        raise ValueError('Expected one finite data arrival time')
    arrival_ns = Decimal(arrivals[0])
    required = scalar(capture, rf'^\s*({NUMBER})\s*$', 'required time')
    source_origin, source_clock = source_edge.groups()
    target_origin, target_clock = target_edge.groups()
    if source_clock != target_clock:
        raise ValueError('The slice needs a common source clock')

    def points(section):
        result = []
        last_time_ns = None
        for line in section.splitlines():
            match = POINT.match(line)
            if not match:
                continue
            values, edge, pin, master = match.groups()
            values = values.split()
            columns = [1000 * float(value) for value in values]
            if any(not math.isfinite(value) for value in columns):
                raise ValueError('Nonfinite point in timing report')
            expected = (3, 5) if detailed else (2,)
            if len(columns) not in expected:
                raise ValueError(f'Unexpected timing report columns at {pin}')
            load = columns[1] if len(columns) == 5 else None
            slew = columns[-3] if detailed else None
            result.append(Point(pin, master, edge == '^', columns[-1], columns[-2], slew, load))
            last_time_ns = values[-1]
        return tuple(result), last_time_ns

    source_points, last_data_time_ns = points(launch)
    capture_points, _ = points(capture)
    boundary, = (i for i, point in enumerate(source_points)
                 if point.pin == (start if input_port else f'{start}/CLK'))
    if input_port:
        boundary -= 1
    launch_points, data = source_points[:boundary+1], source_points[boundary+1:]
    if (not data or data[0].pin != (start if input_port else f'{start}/Q')
            or data[-1].pin != (end if output_port else f'{end}/D')
            or (not output_port and
                (not capture_points or capture_points[-1].pin != f'{end}/CLK'))
            or (launch_points and capture_points and launch_points[0].pin != capture_points[0].pin)):
        raise ValueError('Unexpected launch or capture endpoints')
    reconcile_ps = .002
    # Use the printed decimals so both sides of the inclusive limit agree.
    if abs(arrival_ns - Decimal(last_data_time_ns)) * 1000 > Decimal(str(reconcile_ps)):
        raise ValueError('Path data arrival time does not reconcile with the last data pin')
    check = 'setup' if mode == 'max' else 'hold'
    constraint = (scalar(capture, rf'^\s*({NUMBER})\s+{NUMBER}\s+library {check} time\s*$', check)
                  if not output_port else None)
    crpr = (scalar(capture, rf'^\s*({NUMBER})\s+{NUMBER}\s+clock reconvergence pessimism\s*$', 'CRPR')
            if mode == 'max' or 'clock reconvergence pessimism' in capture else 0.)
    setup = -constraint if mode == 'max' else 0.
    path = TimingPath(groups[0], launch_points, data, capture_points, float(source_origin)*1000,
                      float(target_origin)*1000, setup, crpr, slack, mode,
                      constraint if mode == 'min' else None,
                      required - float(source_origin)*1000 if mode == 'min' else None)
    calculated = required - data[-1].time_ps
    if (mode == 'min' and (path.period_ps != 0 or abs(-calculated - slack) > reconcile_ps
            or (not output_port and abs(capture_points[-1].time_ps+crpr+constraint-required) > reconcile_ps))
            or mode == 'max' and (abs(calculated-slack) > reconcile_ps
                or abs(path.period_ps + path.capture_latency_ps + crpr
                       - setup - path.arrival_ps - slack) > reconcile_ps)):
        raise ValueError('Path arrival, constraint and slack do not reconcile')
    return path


def check_same_path(ordinary, detailed):
    if (ordinary.group, ordinary.mode) != (detailed.group, detailed.mode):
        raise ValueError('Detailed timing selected a different path group or mode')
    for key in ('launch_clock', 'data', 'capture_clock'):
        a, b = getattr(ordinary, key), getattr(detailed, key)
        visible = (point for index, point in enumerate(b)
                   if point.load_ff is not None or index == len(b)-1)
        if [(p.pin, p.master, p.rising) for p in a] != [(p.pin, p.master, p.rising) for p in visible]:
            raise ValueError(f'Detailed timing selected a different {key} path')
    for key in ('arrival_ps', 'setup_ps', 'hold_ps', 'slack_ps'):
        a, b = getattr(ordinary, key), getattr(detailed, key)
        if (a is None) != (b is None) or (
                a is not None and b is not None and abs(a-b) > .002):
            raise ValueError(f'Detailed timing changed reported {key}')


@dataclass(frozen=True)
class Lookup:
    input_ps: float
    second: float
    value_ps: float
    table_slew_ps: float | None
    condition: str
    grid: tuple[tuple[float, ...], tuple[float, ...]]

    @property
    def extrapolated(self):
        # STA prints single precision table entries and 9 decimals in ns/pF.
        return any(x < min(axis) - .00001 or x > max(axis) + .00001
                   for x, axis in zip((self.input_ps, self.second), self.grid))


@dataclass(frozen=True)
class Table:
    condition: str
    grid: tuple[tuple[float, ...], tuple[float, ...]]
    values: tuple
    transitions: tuple | None

    def interpolate(self, x, y, *, transition=False):
        def interval(axis, value):
            low = max(0, min(len(axis)-2, bisect_right(axis, value)-1))
            return low, (value-axis[low])/(axis[low+1]-axis[low])

        (i, a), (j, b) = (interval(axis, value) for axis, value in zip(self.grid, (x, y)))
        values = self.transitions if transition else self.values
        low = values[i][j]*(1-b) + values[i][j+1]*b
        high = values[i+1][j]*(1-b) + values[i+1][j+1]*b
        return low*(1-a) + high*a


def arc_tables(liberty, arc, setup=False, *, hold=False):
    source, sink = arc.source, arc.sink
    edge = 'rise' if sink.rising else 'fall'
    check = setup or hold
    quantity = f'{edge}_constraint' if check else f'cell_{edge}'

    def grid(group):
        template = liberty.templates.get(group.args[0])
        defaults = template.attrs if template else {}
        axes = tuple(tuple(1000*x for x in numbers(({**defaults, **group.attrs})[f'index_{i}']))
                     for i in (1, 2))
        if any(len(axis) < 2 or any(a >= b for a, b in zip(axis, axis[1:])) for axis in axes):
            raise ValueError('Invalid Liberty lookup axis')
        return axes

    def data(group, axes):
        if grid(group) != axes:
            raise ValueError('Delay and slew lookup axes differ')
        values = tuple(tuple(1000*x for x in numbers(row)) for row in group.attrs['values'])
        if len(values) != len(axes[0]) or any(len(row) != len(axes[1]) for row in values):
            raise ValueError('Invalid Liberty table dimensions')
        return values

    tables = []
    for timing in liberty.pin(sink.master, sink.port).children('timing'):
        if timing.attrs.get('related_pin') != source.port:
            continue
        if check and timing.attrs.get('timing_type') != ('hold_rising' if hold else 'setup_rising'):
            continue
        if not check and timing.attrs.get('timing_type') not in ('rising_edge', 'combinational'):
            continue
        for group in timing.children(quantity):
            axes = grid(group)
            transition = None
            if not check:
                slew, = timing.children(f'{edge}_transition')
                transition = data(slew, axes)
            tables.append(Table(timing.attrs.get('when', ''), axes, data(group, axes), transition))
    if not tables:
        raise ValueError(f'No Liberty table for {arc.key}')
    return tables


def read_lookup(text, liberty, arc, value_ps, *, setup=False, hold=False):
    """Identify a native lookup by the path delay and original Liberty values."""
    source, sink = arc.source, arc.sink
    marker = rf'^{re.escape(source.port)} {re.escape(source.edge)} -> {re.escape(sink.port)} {re.escape(sink.edge)}\s*$'
    tables = arc_tables(liberty, arc, setup=setup, hold=hold)
    check = setup or hold
    candidates = []
    for report in text.split('Library: ')[1:]:
        if not re.search(rf'^Cell: {re.escape(sink.master)}$', report, re.M):
            raise ValueError(f'Native delay report names a different cell for {arc.key}')
        for section in re.split(r'^\.{10,}\s*$', report, flags=re.M):
            if not re.search(marker, section, re.M):
                continue
            kind = 'Check' if check else 'Delay'
            pattern = rf'^{kind} = ({NUMBER})\s*$'
            if not re.search(pattern, section, re.M):
                continue
            value = scalar(section, pattern, kind)
            if abs(value - value_ps) > .002:
                continue
            x, y = ('constrained_pin_transition', 'related_pin_transition') if check else (
                'input_net_transition', 'total_output_net_capacitance')
            # Two tables (delay and output slew) report the same coordinates.
            coordinates = [
                {1000 * float(v) for v in re.findall(rf'^[-|]+\s*{key} = ({NUMBER})\s*$',
                                                     section, re.M)}
                for key in (x, y)
            ]
            if any(len(values) != 1 for values in coordinates):
                raise ValueError(f'Inconsistent lookup coordinates on {arc.key}')
            a, b = (values.pop() for values in coordinates)
            slew = None if check else scalar(section, rf'^Slew = ({NUMBER})\s*$', 'table slew')
            matches = [table for table in tables if abs(table.interpolate(a, b) - value) <= .002
                       and (check or abs(table.interpolate(a, b, transition=True)-slew) <= .002)]
            if not matches:
                raise ValueError(f'Native delay calculation differs from Liberty tables on {arc.key}')
            condition = ' / '.join(t.condition for t in matches)
            candidates.append(Lookup(a, b, value, slew, condition, matches[0].grid))
    if not candidates:
        raise ValueError(f'No delay calculation matches the reported path on {arc.key}: {value_ps:.6f} ps')
    return min(candidates, key=lambda match: abs(match.value_ps - value_ps))


def sensitized_lookup(liberty, arc, lookup, side):
    """Re-evaluate the physically possible condition at the exact STA axes."""
    def state(condition):
        return {term.lstrip('!'): int(not term.startswith('!'))
                for term in condition.split(' & ') if term}

    active = [table for table in arc_tables(liberty, arc)
              if all(side.get(pin) == value for pin, value in state(table.condition).items())]
    if len(active) != 1:
        raise ValueError(f'Expected one Liberty condition for the slice vector on {arc.key}')
    table, = active
    a, b = lookup.input_ps, lookup.second
    return replace(lookup, condition=table.condition, grid=table.grid,
                   value_ps=table.interpolate(a, b),
                   table_slew_ps=table.interpolate(a, b, transition=True))


def canonical_port_loads(sdc, ports):
    result = {}
    pattern = re.compile(rf'^set_load (-pin_load|-wire_load) ({NUMBER}) '
                         r'\[get_ports \{([^{}]+)\}\]$')
    for line in sdc.splitlines():
        if not line.startswith('set_load '):
            continue
        match = pattern.fullmatch(line)
        if match is None or match[3] not in ports or float(match[2]) < 0:
            raise ValueError(f'Unsupported canonical port load: {line}')
        key = match[1], match[3]
        if key in result:
            raise ValueError(f'Duplicate canonical port load: {line}')
        result[key] = float(match[2]) * 1000
    return {port: sum(value for (_, name), value in result.items() if name == port)
            for port in sorted({name for _, name in result})}


def report_command(group, path=None, *, mode='max', registers=False, through=None, to=None,
                   path_count=None):
    args = [f'report_checks -path_delay {mode} -path_group', quote(group),
            '-format full_clock_expanded -fields {capacitance slew fanout input_pin net}',
            '-digits 9 -no_line_splits']
    if path:
        start = path.data[0]
        if start.instance:
            args += ['-from [get_cells ' + quote(start.instance) + ']']
        else:
            args += [f'-{"rise" if start.rising else "fall"}_from [get_ports {quote(start.pin)}]']
        for point in path.data[:-1]:
            if not point.instance:
                continue
            direction = 'rise' if point.rising else 'fall'
            args.append(f'-{direction}_through [get_pins {quote(point.pin)}]')
        end = path.data[-1]
        direction = 'rise' if end.rising else 'fall'
        collection = 'get_pins' if end.instance else 'get_ports'
        args.append(f'-{direction}_to [{collection} {quote(end.pin)}]')
    elif registers:
        args += ['-from [all_registers]', '-to ' + (to or '[all_registers -data_pins]')]
    elif to:
        args += ['-to '+to]
    if through:
        args += [f'-through [get_pins {quote(through)}]']
    if path_count is not None:
        args += [f'-group_path_count {path_count} -endpoint_path_count {path_count}']
    return ' '.join(args)


def setup_candidates(text):
    blocks = re.split(r'(?=^Startpoint: )', text, flags=re.M)[1:]
    return sorted((read_path(block, detailed=True) for block in blocks),
                  key=lambda path: path.slack_ps)
