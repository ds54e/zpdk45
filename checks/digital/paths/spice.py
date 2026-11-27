# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Transient path, isolated arc and flip-flop capture measurements at typical."""

import math
import re

from generators.digital.liberty.bench import bisect_constraint
from generators.digital.liberty.config import corner_cdl, corner_conditions, logic_value
from generators.klayout.manifest import executable
from .slice import Circuit, embed
from .vector import side_pins

LAUNCH = 2000.
END = 5000.
MIN_RAMP_PS = .01
LOW_PHASE_PULSE_PS = 50.


def pwl(points):
    if points[0][0] != 0 or any(a[0] >= b[0] for a, b in zip(points, points[1:])):
        raise ValueError('Unordered SPICE stimulus')
    tokens = [f'{t:.12g}p {v:.12g}' for t, v in points]
    return 'PWL(' + '\n+ '.join(' '.join(tokens[i:i+6]) for i in range(0, len(tokens), 6)) + ')'


def ramp(slew, rising):
    half = max(MIN_RAMP_PS, slew) / 1.2
    bit = int(rising)
    return ((-half, 1-bit), (0., .5), (half, bit))


def shifted(shape, at):
    return [(time+at, level) for time, level in shape]


def wave(initial, events, slew, end=END):
    points = [(0., initial)]
    for at, rising in events:
        points.extend(shifted(ramp(slew, rising), at))
    return pwl([*points, (end, points[-1][1])])


def clock(slew, latency, *, period=None, high_time=None, end=END):
    events = [(500+latency, True), (1000+latency, False), (LAUNCH+latency, True)]
    if period is not None:
        duration = period/2 if high_time is None else high_time
        events += [(LAUNCH+latency+duration, False), (LAUNCH+latency+period, True)]
    return wave(0, events, slew, end)


def capture_pulse(path, slew, source_latency, *, shared, phase):
    """Choose the unmeasured falling edge from the routed clock and data timing."""
    launch_clock, capture_clock = path.launch_clock[-1], path.capture_clock[-1]
    launch_q, data = path.data[0], path.data[-1]
    full_ramp = 2 * max(MIN_RAMP_PS, slew) / 1.2
    if phase == 'high':
        # Give the data edge time to complete even if its arrival differs
        # from STA. Leave room for the next rising ramp at its original time.
        width = max(path.period_ps / 2, 1.1 * path.arrival_ps - source_latency
                    + data.slew_ps + capture_clock.slew_ps)
    else:
        width = max(LOW_PHASE_PULSE_PS, full_ramp + MIN_RAMP_PS)
        if shared:
            # The shared source must keep the launch clock high long enough
            # for Q, then let the capture clock fall before D switches.
            launch_complete = launch_q.time_ps - launch_clock.time_ps + launch_q.slew_ps / 2
            capture_deadline = (path.arrival_ps - path.capture_latency_ps
                                - (data.slew_ps + capture_clock.slew_ps) / 2)
            width = max(width, launch_complete, (launch_complete + capture_deadline) / 2)
    return min(width, path.period_ps - full_ramp - MIN_RAMP_PS)


class Trace:
    """One or more sampled voltages on a shared time axis in picoseconds."""

    def __init__(self, samples, columns):
        if (len(samples) < 2 or len(columns) != len(set(columns))
                or any(len(row) != len(columns)+1 or not all(map(math.isfinite, row))
                       for row in samples)
                or any(a[0] >= b[0] for a, b in zip(samples, samples[1:]))):
            raise ValueError('Invalid SPICE waveform')
        self.samples = samples
        self.columns = {pin: i for i, pin in enumerate(columns, 1)}

    def crossings(self, pin, level, rising, start, stop):
        i = self.columns[pin]
        hits = []
        for a, b in zip(self.samples, self.samples[1:]):
            if b[0] < start:
                continue
            if a[0] > stop:
                break
            crosses = a[i] < level <= b[i] if rising else b[i] <= level < a[i]
            if crosses:
                hit = a[0] + (level - a[i]) * (b[0] - a[0]) / (b[i] - a[i])
                if start <= hit <= stop:
                    hits.append(hit)
        return hits

    def edge_thresholds(self, pin, rising, start, stop):
        low, high = (.2, .8) if rising else (.8, .2)
        centers = self.crossings(pin, .5, rising, start, stop)
        if len(centers) == 1:
            middle, = centers
            # A capture clock transition can make D recross a slew threshold
            # later in the cycle without making a second logic transition.
            before = self.crossings(pin, low, rising, start, middle)
            after = self.crossings(pin, high, rising, middle, stop)
            if before and after and before[-1] < middle < after[0]:
                return before[-1], middle, after[0]
        raise ValueError(f'Expected one complete edge on {pin} between {start:g} and {stop:g} ps')

    def edge(self, pin, rising, start, stop):
        first, middle, last = self.edge_thresholds(pin, rising, start, stop)
        return middle, last-first

    def at(self, pin, time):
        i = self.columns[pin]
        for a, b in zip(self.samples, self.samples[1:]):
            if a[0] <= time <= b[0]:
                return a[i] + (time - a[0]) * (b[i] - a[i]) / (b[0] - a[0])
        raise ValueError(f'SPICE waveform does not cover {time:g} ps')

    def shape(self, pin, rising, center, slew):
        """Replay the resolved edge with a sub-ps sample spacing near 50%."""
        half_window = max(60., 3 * slew + 10.)
        i = self.columns[pin]
        start = center - half_window
        latest = start
        bit = int(rising)
        points = [(-half_window, 1-bit)]
        for row in self.samples:
            time = row[0]
            if time > center + half_window:
                break
            if time >= latest + .5 and abs(time-center) > 1e-9:
                points.append((time-center, row[i]))
                latest = time
        points = [point for point in points if point[0] < half_window]
        return sorted([*points, (0., .5), (half_window, bit)])


class Simulator:
    def __init__(self, directory, model, cdl, native, *, corner='tt'):
        self.directory = directory
        self.native = native
        self.model = model
        self.corner = corner
        self.voltage, self.temperature, _ = corner_conditions(corner)
        directory.mkdir()
        (directory/'cells.cdl').write_text(corner_cdl(cdl, corner))

    def source(self, line):
        if self.voltage == 1 or not line.startswith('V'):
            return line
        name, node, ground, signal = line.split(maxsplit=3)
        if signal.startswith('PWL('):
            tokens = signal[4:-1].replace('\n+', '').split()
            tokens[1::2] = [f'{float(value)*self.voltage:.16g}' for value in tokens[1::2]]
            wrapped = [' '.join(tokens[index:index+12]) for index in range(0, len(tokens), 12)]
            signal = 'PWL('+'\n+ '.join(wrapped)+')'
        else:
            signal = f'{float(signal)*self.voltage:.16g}'
        return f'{name} {node} {ground} {signal}'

    def run(self, label, circuit, tail, step, end):
        deck = self.directory/(label+'.cir')
        lines = [f'ZPDK45 predictive {self.corner.upper()} path timing', '.include cells.cdl',
                 f'.lib "{self.model}" {self.corner}', f'.temp {self.temperature}', '.options tnom=27',
                 *(self.source(line) for line in ('VDD VDD 0 1', 'VSS VSS 0 0', *circuit.lines)),
                 f'.tran {step:g}p {end:g}p 0 {step:g}p', *tail, '.end', '']
        deck.write_text('\n'.join(lines))
        log = self.directory/(label+'.log')
        self.native([executable('ngspice'), '-n', '-b', deck.name], self.directory, log)
        text = log.read_text()
        if re.search(r'(?im)^\s*(?:Error on line|doAnalyses:|fatal error)', text):
            raise ValueError(f'Failed SPICE transient: {label}')
        return text

    def trace(self, label, circuit, observations, end, *, step=.2):
        # Aliased nodes occur on ideal clock wires and when lumping. Write them once.
        nodes = list(dict.fromkeys(observations.values()))
        raw = self.directory/(label+'.dat')
        footer = ['.control', 'set wr_singlescale', 'set numdgt=15', 'run',
                  'wrdata ' + raw.name + ' ' + ' '.join(f'v({node})' for node in nodes),
                  'quit', '.endc']
        self.run(label, circuit, footer, step, end)
        positions = {node: index for index, node in enumerate(nodes, 1)}
        indices = [positions[node] for node in observations.values()]
        with raw.open() as rows:
            samples = []
            for line in rows:
                row = tuple(map(float, line.split()))
                if len(row) != len(nodes)+1:
                    raise ValueError(f'Incomplete SPICE sample in {raw.name}')
                samples.append((row[0]*1e12, *(row[i]/self.voltage for i in indices)))
        if not samples or samples[-1][0] < end - .01:
            raise ValueError(f'Truncated SPICE waveform in {raw.name}')
        return Trace(samples, list(observations))

    def measure(self, label, circuit, trigger, trigger_edge, target, target_edge,
                *, sequential, required):
        low, high = (.2, .8) if target_edge else (.8, .2)
        tin, tout = ('rise' if trigger_edge else 'fall'), ('rise' if target_edge else 'fall')
        after = '1.3n' if sequential else '0.9n'
        before = '1.2n' if sequential else '0.9n'
        footer = [
            f'.meas tran delay trig v({trigger}) val={.5*self.voltage:.16g} {tin}=1 td={after} '
            f'targ v({target}) val={.5*self.voltage:.16g} {tout}=1 td={after}',
            f'.meas tran slew trig v({target}) val={low*self.voltage:.16g} {tout}=1 td={after} '
            f'targ v({target}) val={high*self.voltage:.16g} {tout}=1 td={after}',
            f'.meas tran before find v({target}) at={before}',
            f'.meas tran settled find v({target}) at=4n',
            f'.meas tran late find v({target}) at=4.9n',
        ]
        text = self.run(label, circuit, footer, .1, END)
        measurements = {}
        for name, value in re.findall(
                r'^[ \t]*(delay|slew|before|settled|late)[ \t]*=[ \t]*(\S*)', text, re.M):
            if name in measurements:
                raise ValueError(f'Duplicate SPICE measurement {name} in {label}')
            measurements[name] = value
        values = {name: float(value) for name, value in measurements.items()}
        if not {'before', 'settled', 'late'} <= values.keys() or not all(map(math.isfinite, values.values())):
            raise ValueError(f'SPICE did not complete all plateau measurements: {label}')
        before_value, settled, late = (values[k]/self.voltage for k in ('before', 'settled', 'late'))
        first, last = (before_value, settled) if target_edge else (settled, before_value)
        measured = {'delay', 'slew'} <= values.keys() and values['slew'] > 0
        if not measured or first > .2 or last < .8 or abs(late-settled) > .02:
            if required:
                raise ValueError(f'Expected a functional isolated edge: {label}')
            return None
        return {key: values[key]*1e12 for key in ('delay', 'slew')}


def full_trace(sim, label, slice_, path, vector, *, clock_branch, capture_phase,
               lumped=False, blocked=False):
    circuit, nodes = embed(slice_, lumped=lumped)
    end = max(END, LAUNCH+1.5*path.period_ps)
    launch_bit = int(path.data[0].rising)
    clock_points = {'launch clock': (path.launch_clock[-1], path.origin_ps),
                    'capture clock': (path.capture_clock[-1], path.capture_origin_ps),
                    'clock root': (path.launch_clock[0], path.origin_ps)}
    sources = {}
    for terminal, source in slice_.sources.items():
        if source in clock_points:
            point, origin = clock_points[source]
            latency = point.time_ps - origin
            high_time = None if source == 'launch clock' else capture_pulse(
                path, point.slew_ps, latency, shared=source == 'clock root', phase=capture_phase)
            signal = clock(point.slew_ps, latency, period=path.period_ps,
                           high_time=high_time, end=end)
        elif source == 'launch data':
            signal = wave(1-launch_bit, [(1350, bool(launch_bit))], 40, end)
        elif source == 'released reset':
            signal = '1'
        else:
            net = source.removeprefix('side:')
            signal = str(vector.fixed[net] ^ int(blocked and net == vector.blocked_net))
        sources[nodes[terminal]] = signal
    for node, signal in sources.items():
        circuit.voltage(node, signal)
    points = path.points() if clock_branch else (path.launch_clock[-1], *path.data, path.capture_clock[-1])
    observations = {point.pin: nodes[point.pin] for point in points}
    observations[slice_.capture_q] = nodes[slice_.capture_q]
    return sim.trace(label, circuit, observations, end)


def clock_edge(trace, path, point, *, next_cycle=False):
    # Separate the two expected clock rises. This boundary does not bound D arrival.
    between = LAUNCH + path.period_ps/2
    start, stop = (between, trace.samples[-1][0]) if next_cycle else (1500., between)
    return trace.edge(point.pin, point.rising, start, stop)


def arrival_window(trace, path):
    start, _ = clock_edge(trace, path, path.launch_clock[-1])
    stop, _ = clock_edge(trace, path, path.capture_clock[-1], next_cycle=True)
    return start, stop


def capture_clock_level(trace, clk, data, start, stop, phase):
    first, middle, last = trace.edge_thresholds(data.pin, data.rising, start, stop)
    high = phase == 'high'
    threshold = .8 if high else .2
    levels = [trace.at(clk, first), trace.at(clk, last)]
    settled = all(v >= threshold if high else v <= threshold for v in levels)
    if not settled or trace.crossings(clk, threshold, not high, first, last):
        raise ValueError(f'Capture clock {clk} was not {phase} throughout the D edge at {data.pin}')
    return trace.at(clk, middle)


def path_edges(trace, path, slice_, clock_branch, capture_phase):
    source = path.launch_clock if clock_branch else path.launch_clock[-1:]
    sink = path.capture_clock if clock_branch else path.capture_clock[-1:]
    launch = {p.pin: clock_edge(trace, path, p) for p in source}
    capture = {p.pin: clock_edge(trace, path, p, next_cycle=True) for p in sink}
    start, stop = launch[source[-1].pin][0], capture[sink[-1].pin][0]
    data = {p.pin: trace.edge(p.pin, p.rising, start, stop) for p in path.data}
    clock_level = capture_clock_level(trace, sink[-1].pin, path.data[-1], start, stop, capture_phase)
    q = slice_.capture_q
    direction = path.data[-1].rising
    end = trace.samples[-1][0]
    before = trace.at(q, stop)
    settled = trace.at(q, end)
    low, high = (before, settled) if direction else (settled, before)
    if low > .2 or high < .8:
        raise ValueError(f'Capture output {q} did not settle to its intended states')
    captured = trace.edge(q, direction, stop, end)
    return launch, data, capture, captured, clock_level


def isolated_arc(sim, label, design, arc, lookup, state, *, sequential=False):
    circuit = Circuit()
    src, sink = arc.source, arc.sink
    inputs = side_pins(design, arc)
    if sequential:
        bit = int(sink.rising)
        circuit.voltage('D', wave(1-bit, [(LAUNCH-512., sink.rising),
                                        (LAUNCH+512., not sink.rising)], lookup.input_ps))
        circuit.voltage(src.port, clock(lookup.input_ps, 0.))
    else:
        values = {pin: state[net] for pin, net in inputs.items()}
        if any(logic_value(sink.master, {**values, src.port: bit}) != out
               for bit, out in ((int(not src.rising), int(not sink.rising)),
                                (int(src.rising), int(sink.rising)))):
            raise ValueError(f'Isolated {arc.key} is not sensitized by the slice vector')
        for pin, value in values.items():
            circuit.voltage(pin, value)
        circuit.voltage(src.port, wave(int(not src.rising), [(1000., src.rising)], lookup.input_ps))
    if 'RN' in design.pin_order[sink.master]:
        circuit.voltage('RN', '1')
    circuit.cell(sink.master, design.pin_order[sink.master])
    circuit.cap(sink.port, lookup.second)
    return sim.measure(label, circuit, src.port, src.rising, sink.port, sink.rising,
                       sequential=sequential, required=True)


def pulse(first, second, at, hold, rising):
    """Superpose the two data ramps, including coincident nominal crossings."""
    first, second = shifted(first, LAUNCH-at), shifted(second, LAUNCH+hold)

    def value(shape, t):
        if t <= shape[0][0]:
            return shape[0][1]
        for a, b in zip(shape, shape[1:]):
            if t <= b[0]:
                return a[1] + (t-a[0]) * (b[1]-a[1]) / (b[0]-a[0])
        return shape[-1][1]

    times = sorted({0., END, *(t for t, _ in (*first, *second))})
    return pwl([(t, value(first, t) + value(second, t) - int(rising)) for t in times])


def setup_search(sim, label, design, path, data_slew, clock_slew, *, load,
                 lumped=False, data_shape=None, clock_shape=None, capture_rising=None):
    """Use the Liberty bench's 20% push-out with settled functional capture."""
    pin = path.data[-1]
    rising = pin.rising if capture_rising is None else capture_rising
    data_shape = data_shape or ramp(data_slew, rising)
    reverse_shape = ramp(data_slew, not rising)
    clock_shape = clock_shape or ramp(clock_slew, True)
    clock_points = [(0., 0.), *shifted(ramp(clock_slew, True), 500.),
                    *shifted(ramp(clock_slew, False), 1000.),
                    *shifted(clock_shape, LAUNCH), (END, 1.)]
    clock_pwl = pwl(clock_points)
    index = 0

    def trial(setup, hold):
        nonlocal index
        circuit = Circuit()
        if isinstance(load, (int, float)):
            q = 'Q'
            circuit.cap(q, load)
        else:
            q = circuit.emit_network(load, lumped=lumped)[load.driver]
        circuit.voltage('D', pulse(data_shape, reverse_shape, setup, hold, rising))
        circuit.voltage('CLK', clock_pwl)
        order = design.pin_order[pin.master]
        if 'RN' in order:
            circuit.voltage('RN', '1')
        circuit.cell(pin.master, tuple(q if p == 'Q' else p for p in order))
        index += 1
        result = sim.measure(f'{label}-{index:02d}', circuit, 'CLK', True, q, rising,
                             sequential=True, required=False)
        return result['delay'] if result else None

    early, nominal = trial(256., 256.), trial(512., 512.)
    if early is None or nominal is None or min(early, nominal) <= 0 or abs(early-nominal) > 1.:
        raise ValueError(f'Unsettled setup reference: {label}')

    def passes(setup):
        value = trial(setup, 512.)
        return value is not None and 0 < value <= 1.2 * nominal

    return dict(bisect_constraint(passes, -512., 512.), baseline_delay_ps=nominal,
                maximum_delay_ps=1.2*nominal, data_slew_ps=data_slew, clock_slew_ps=clock_slew,
                q_load_ff=load if isinstance(load, (int, float)) else load.total_ff,
                simulator_calls=index)
