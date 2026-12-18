# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Public-port transients and readback for the SRAM timing pilot (ps, fF)."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import math
import re

from generators.digital.liberty.config import corner_conditions, corner_key
from generators.sram.contract import _condition_states

# Pilot project values. Slew and delay thresholds follow the cell libraries.
SETTLED_LOW = .1
SETTLED_HIGH = .9
TIME_TOLERANCE_PS = .05

# The contract samples on rising CLK. The qualified core bench exercises an
# 800 ps rising-to-rising cycle. Budget 50 ps for DFF_X1/D setup (49.5 ps
# worst across both setup tables in the three maximum Liberty views, rounded
# up) and 50 ps for clock/data arrival uncertainty (project value).
QUALIFIED_CYCLE_PS = 800
RECEIVER_SETUP_PS = 50
ARRIVAL_MARGIN_PS = 50
READBACK_OPEN_PS = QUALIFIED_CYCLE_PS - RECEIVER_SETUP_PS - ARRIVAL_MARGIN_PS


def ports_by_role(contract):
    return {port['role']: port for port in contract.data['ports_in_order']}


def input_check_modes(contract, check):
    """Find the declared operating modes in which the check applies."""
    if 'modes' in check:
        return check['modes']
    roles = ports_by_role(contract)
    controls = (roles['select']['name'], roles['write_enable']['name'])
    states = _condition_states(check['when'], controls)
    return tuple(mode['name'] for mode in contract.data['modes']
                 if states & _condition_states(mode['when'], controls))


def endpoint_bits(contract, endpoint):
    if endpoint.endswith('[*]'):
        return contract.port_bits[endpoint[:-3]]
    return (endpoint,)


def word_bits(bits, word):
    return dict(zip(reversed(bits), ((word >> i) & 1 for i in range(len(bits))), strict=True))


def checkerboards(contract):
    width = contract.data['bits_per_word']
    low = sum(1 << bit for bit in range(0, width, 2))
    return low, low ^ ((1 << width) - 1)


@dataclass(frozen=True)
class Point:
    corner: str = 'tt'
    clock_slew_ps: float = 20.
    data_slew_ps: float = 20.
    load_ff: float = 2.
    period_ps: float = 1000.
    max_step_ps: float = .2


@dataclass(frozen=True)
class Constraint:
    kind: str
    pin: str
    offset_ps: float


@dataclass(frozen=True)
class Stimulus:
    point: Point
    address: int
    neighbor: int
    before: int
    after: int
    neighbor_data: int
    constraint: Constraint | None = None

    def __post_init__(self):
        corner_conditions(self.point.corner)
        for name in ('clock_slew_ps', 'data_slew_ps', 'load_ff', 'period_ps', 'max_step_ps'):
            value = getattr(self.point, name)
            if not _finite(value) or value <= 0:
                raise ValueError(f'{name}: expected a positive finite value')
        period = self.point.period_ps
        if period <= READBACK_OPEN_PS + TIME_TOLERANCE_PS:
            raise ValueError('Frozen readback window must fit before the next clock')
        if max(self.point.clock_slew_ps, self.point.data_slew_ps) / 1.2 >= period / 4:
            raise ValueError('Input ramps must fit between cycle phases')
        if self.point.max_step_ps > min(self.point.clock_slew_ps, self.point.data_slew_ps) / 2:
            raise ValueError('Transient step is too coarse for the input ramps')
        if self.constraint:
            trial = self.constraint
            if trial.kind not in ('setup', 'hold') or not _finite(trial.offset_ps):
                raise ValueError('Invalid write constraint trial')
            if abs(trial.offset_ps) + self.point.data_slew_ps / 1.2 >= period / 4:
                raise ValueError('Trial data ramp overlaps a cycle boundary')

    @property
    def end_ps(self):
        return (len(self.cycles()) + 1) * self.point.period_ps

    def cycles(self):
        # Set up the stressed input during the pre-read. A constraint trial
        # primes DOUT with a sentinel word so even a failed write must change
        # an output bit on the subsequent legal read.
        pre_data = self.after if not self.constraint or self.constraint.kind == 'hold' else self.before
        pre_address = self.neighbor if self.constraint else self.address
        return (
            ('write', self.neighbor, self.neighbor_data),
            ('write', self.address, self.before),
            ('read', pre_address, pre_data),
            ('write', self.address, self.after),
            ('read', self.address, self.before),
            ('read', self.neighbor, self.neighbor_data ^ (self.before ^ self.after)),
        )


def _validate(contract, stimulus):
    data = contract.data
    if data['sample']['edge'] != 'rising':
        raise ValueError('The SRAM timing pilot requires a rising sample edge')
    addresses = (stimulus.address, stimulus.neighbor)
    if any(type(n) is not int or not 0 <= n < data['words'] for n in addresses) or addresses[0] == addresses[1]:
        raise ValueError('Expected two distinct valid SRAM addresses')
    mask = (1 << data['bits_per_word']) - 1
    words = (stimulus.before, stimulus.after, stimulus.neighbor_data)
    if any(type(n) is not int or not 0 <= n <= mask for n in words):
        raise ValueError('Stimulus data is out of range')
    changed = stimulus.before ^ stimulus.after
    ports = ports_by_role(contract)
    if stimulus.constraint is None:
        if changed != mask:
            raise ValueError('A propagation stimulus must toggle each output bit')
        return
    trial = stimulus.constraint
    bits = contract.port_bits[ports['write_data']['name']]
    write_checks = {pin for check in data['timing']['input_checks'] if 'write' in input_check_modes(contract, check)
                    for pin in endpoint_bits(contract, check['pin'])}
    if (trial.pin not in bits or trial.pin not in write_checks
            or trial.kind + '_rising' not in data['timing']['input_check_types']):
        raise ValueError(f'{trial.pin}: no applicable write-data constraint')
    if changed != 1 << tuple(reversed(bits)).index(trial.pin):
        raise ValueError(f'{trial.pin}: write trial must toggle only the constrained bit')
    if stimulus.neighbor_data in (stimulus.before, stimulus.after):
        raise ValueError('Write trial needs a distinct sentinel on the unconstrained output bit')


def _ramp(center, slew, level):
    half = slew / 1.2
    return ((center - half, 1 - level), (center + half, level))


def pin_waves(contract, stimulus, *, final_idle_rise=False):
    """Return normalized PWL points, with only public input pins driven."""
    _validate(contract, stimulus)
    point = stimulus.point
    roles = ports_by_role(contract)
    clock = contract.data['sample']['pin']
    select, enable = roles['select'], roles['write_enable']
    address = contract.port_bits[roles['word_address']['name']]
    data = contract.port_bits[roles['write_data']['name']]
    levels = {clock: 0, select['name']: 1 - select['active'], enable['name']: 1 - enable['active'],
              **word_bits(address, 0), **word_bits(data, 0)}
    waves = {pin: [(0., bit)] for pin, bit in levels.items()}

    def drive(pin, center, bit):
        if bit != levels[pin]:
            slew = point.clock_slew_ps if pin == clock else point.data_slew_ps
            waves[pin].extend(_ramp(center, slew, bit))
            levels[pin] = bit

    for index, (mode, row, word) in enumerate(stimulus.cycles(), 1):
        center = index * point.period_ps
        command = center - point.period_ps / 4
        vector = {select['name']: select['active'],
                  enable['name']: enable['active'] if mode == 'write' else 1 - enable['active'],
                  **word_bits(address, row), **word_bits(data, word)}
        for pin, bit in vector.items():
            trial = stimulus.constraint if index == 4 else None
            if trial is None or pin != trial.pin:
                drive(pin, command, bit)
            elif trial.kind == 'setup':
                drive(pin, center - trial.offset_ps, bit)
            else:
                drive(pin, command, bit)
                drive(pin, center + trial.offset_ps, 1 - bit)
        drive(clock, center, 1)
        drive(clock, center + point.period_ps / 2, 0)

    stop = stimulus.end_ps
    if final_idle_rise:
        drive(select['name'], stop-point.period_ps/4, 1-select['active'])
        drive(clock, stop, 1)
        stop += point.period_ps/4
    return {pin: tuple([*points, (stop, levels[pin])]) for pin, points in waves.items()}


def observed_pins(contract, stimulus):
    timing = contract.data['timing']
    endpoints = {bit for arc in timing['propagation'] for bit in endpoint_bits(contract, arc['to'])}
    output = tuple(pin for pin in contract.terminals if pin in endpoints)
    inputs = (timing['related_pin'],)
    if stimulus.constraint:
        inputs += (stimulus.constraint.pin,)
    return inputs + output


def _spice_nodes(contract):
    # Nutmeg treats square brackets as indexing, even in v() expressions.
    ground = ports_by_role(contract)['primary_ground']['name']
    return {pin: '0' if pin == ground else f'pin{index}'
            for index, pin in enumerate(contract.terminals)}


def spice_deck(contract, stimulus, *, circuit_file='circuit.cdl', model_file=None, final_idle_rise=False):
    """Render a transient for a loaded macro hierarchy in contract CDL order."""
    point = stimulus.point
    voltage, temperature, _ = corner_conditions(point.corner)
    roles = ports_by_role(contract)
    supply = roles['primary_power']['name']
    nodes = _spice_nodes(contract)
    output = contract.port_bits[roles['read_data']['name']]
    includes = (circuit_file,) if model_file is None else (circuit_file, model_file)
    if any(re.fullmatch(r'[A-Za-z0-9_.-]+', name) is None for name in includes):
        raise ValueError('SPICE include names must be local file names')
    lines = ['ZPDK45 SRAM pilot', f'.include "{circuit_file}"']
    if model_file is not None:
        lines.append(f'.lib "{model_file}" {corner_key(point.corner)}')
    lines += [f'.temp {temperature}', f'Vsupply {nodes[supply]} 0 {voltage:g}',
              f'Xmacro {" ".join(nodes[pin] for pin in contract.terminals)} {contract.data["master"]}']
    waves = pin_waves(contract, stimulus, final_idle_rise=final_idle_rise)
    for index, (pin, points) in enumerate(waves.items()):
        lines.append(f'Vinput{index} {nodes[pin]} 0 PWL(')
        lines.extend(f'+ {time:.15g}p {level * voltage:.15g}' for time, level in points)
        lines.append('+ )')
    for index, pin in enumerate(output):
        lines.append(f'Cload{index} {nodes[pin]} 0 {point.load_ff:g}f')
    probes = ' '.join(f'v({nodes[pin]})' for pin in observed_pins(contract, stimulus))
    stop = waves[contract.data['sample']['pin']][-1][0]
    lines += [f'.tran {point.max_step_ps:g}p {stop:g}p 0 {point.max_step_ps:g}p',
              '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15', f'save {probes}', 'run',
              f'wrdata waveform.dat {probes}', 'quit', '.endc', '.end', '']
    return '\n'.join(lines)


class Waveform:
    """Validated, shared-time samples of public pin voltages normalized to VDD."""

    def __init__(self, times, signals):
        self.times = tuple(times)
        self.signals = {pin: tuple(values) for pin, values in signals.items()}
        if (len(self.times) < 2 or self.times[0] != 0 or not all(map(math.isfinite, self.times))
                or any(a >= b for a, b in zip(self.times, self.times[1:]))
                or any(len(values) != len(self.times) or not all(map(math.isfinite, values))
                       for values in self.signals.values())):
            raise ValueError('Invalid SRAM waveform samples')

    @classmethod
    def read(cls, path, contract, stimulus):
        pins = observed_pins(contract, stimulus)
        nodes = _spice_nodes(contract)
        voltage, _, _ = corner_conditions(stimulus.point.corner)
        with path.open() as source:
            header = ['time', *(f'v({nodes[pin]})' for pin in pins)]
            if source.readline().lower().split() != header:
                raise ValueError('Missing readback or unexpected SPICE waveform columns')
            rows = [tuple(map(float, line.split())) for line in source]
        if not rows or any(len(row) != len(header) for row in rows):
            raise ValueError('Missing readback or incomplete SPICE waveform samples')
        times, *values = zip(*rows, strict=True)
        return cls((time * 1e12 for time in times),
                   {pin: [value / voltage for value in column]
                    for pin, column in zip(pins, values, strict=True)})

    def window(self, pin, start, stop):
        if pin not in self.signals or not self.times[0] <= start < stop <= self.times[-1]:
            raise ValueError(f'Missing readback waveform at {pin} from {start:g} to {stop:g} ps')
        values = self.signals[pin]

        def at(time, i):
            if self.times[i] == time:
                return values[i]
            left, right = self.times[i - 1], self.times[i]
            return values[i - 1] + (values[i] - values[i - 1]) * (time - left) / (right - left)

        first, last = bisect_left(self.times, start), bisect_left(self.times, stop)
        interior = slice(bisect_right(self.times, start), last)
        return ((start, at(start, first)), *zip(self.times[interior], values[interior]),
                (stop, at(stop, last)))

    def bounds(self, pin, start, stop):
        values = [value for _, value in self.window(pin, start, stop)]
        return [min(values), max(values)]

    def crossing(self, pin, level, rising, start, stop):
        points = self.window(pin, start, stop)
        crossings = []
        for (t0, v0), (t1, v1) in zip(points, points[1:]):
            if v0 < level <= v1 or v1 <= level < v0:
                crossings.append((t0 + (t1 - t0) * (level - v0) / (v1 - v0), v1 > v0))
        if len(crossings) != 1 or crossings[0][1] != rising:
            raise ValueError(f'{pin}: expected one {"rising" if rising else "falling"} '
                             f'crossing at {level:g} VDD')
        return crossings[0][0]

    def edge(self, pin, rising, start, stop):
        levels = (.2, .5, .8) if rising else (.8, .5, .2)
        hits = [self.crossing(pin, level, rising, start, stop) for level in levels]
        if not hits[0] < hits[1] < hits[2]:
            raise ValueError(f'{pin}: invalid edge threshold order')
        return hits[1], hits[2] - hits[0]


def readback_windows(stimulus):
    period = stimulus.point.period_ps
    half_clock = stimulus.point.clock_slew_ps / 1.2
    return {'pre_read_and_write_hold': (3 * period + READBACK_OPEN_PS, 5 * period - half_clock),
            'readback': (5 * period + READBACK_OPEN_PS, 6 * period),
            'neighbor_readback': (6 * period + READBACK_OPEN_PS, stimulus.end_ps - TIME_TOLERANCE_PS)}


def table_read_timing(contract, stimulus, wave):
    """Measure the Liberty crossings across the access cycle, including overloads."""
    _validate(contract, stimulus)
    if stimulus.constraint:
        raise ValueError('Propagation timing requires a read stimulus')
    limit = ports_by_role(contract)['read_data']['max_capacitance_ff']
    beyond = stimulus.point.load_ff > limit
    if beyond:
        timing = read_timing(contract, stimulus, wave, measure_rails=False)
    else:
        timing = capture_evidence(contract, stimulus, wave)['timing']
    return dict(load_ff=stimulus.point.load_ff, beyond_max_capacitance=beyond, timing=timing)


def read_timing(contract, stimulus, wave, *, measure_rails=True):
    clock, *pins = observed_pins(contract, stimulus)
    period = stimulus.point.period_ps
    center, _ = wave.edge(clock, True, 4.75 * period, 5.25 * period)
    next_center, _ = wave.edge(clock, True, 5.75 * period, 6.25 * period)
    end = readback_windows(stimulus)['neighbor_readback'][1]
    adjacent = word_bits(pins, stimulus.neighbor_data)
    following = contract.data['version'] != 1
    timing = {}
    for pin, bit in word_bits(pins, stimulus.after).items():
        crossing, slew = wave.edge(pin, bool(bit), center, next_center)
        timing[pin] = dict(edge='rise' if bit else 'fall', delay_ps=crossing - center, transition_ps=slew)
        if following:
            edge = delay = transition = None
            if adjacent[pin] != bit:
                n_cross, transition = wave.edge(pin, bool(adjacent[pin]), next_center, end)
                edge = 'rise' if adjacent[pin] else 'fall'
                delay = n_cross - next_center
            timing[pin].update(neighbor_edge=edge, neighbor_delay_ps=delay, neighbor_transition_ps=transition)
        if not measure_rails:
            continue
        rail = SETTLED_HIGH if bit else SETTLED_LOW
        settle = wave.crossing(pin, rail, bool(bit), center, next_center)
        neighbor_cross = None
        if adjacent[pin] != bit:
            rail = SETTLED_HIGH if adjacent[pin] else SETTLED_LOW
            neighbor_cross = wave.crossing(pin, rail, bool(adjacent[pin]), next_center, end) - next_center
        timing[pin].update(rail_crossing_ps=settle - center, neighbor_rail_crossing_ps=neighbor_cross)
    return timing


def readback_bounds(contract, stimulus, wave):
    pins = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    return {label: {pin: wave.bounds(pin, start, stop) for pin in pins}
            for label, (start, stop) in readback_windows(stimulus).items()}


def _require_operating_load(contract, stimulus):
    limit = ports_by_role(contract)['read_data']['max_capacitance_ff']
    if stimulus.point.load_ff > limit:
        raise ValueError(f'Output load beyond maximum capacitance of {limit:g} fF')


def capture_evidence(contract, stimulus, wave):
    """Capture a qualified access. Above the pin limit only table timing applies."""
    _validate(contract, stimulus)
    _require_operating_load(contract, stimulus)
    clock = contract.data['sample']['pin']
    trial = stimulus.constraint
    period = stimulus.point.period_ps
    readback = readback_bounds(contract, stimulus, wave)
    evidence = {'readback': readback}
    # Diagnose a storage or settling fault before looking for crossings.
    validate_readback(contract, stimulus, readback)
    if trial:
        data = contract.port_bits[ports_by_role(contract)['write_data']['name']]
        rising = bool(word_bits(data, stimulus.after)[trial.pin])
        if trial.kind == 'hold':
            rising = not rising
        center, _ = wave.edge(clock, True, 3.75 * period, 4.25 * period)
        crossing, _ = wave.edge(trial.pin, rising, 3.75 * period, 4.25 * period)
        evidence['offset_ps'] = center - crossing if trial.kind == 'setup' else crossing - center
    else:
        evidence['timing'] = read_timing(contract, stimulus, wave)
    return evidence


class UnsettledOutput(ValueError):
    def __init__(self, window, pin, low, high):
        super().__init__(f'{window}: unsettled output {pin}')
        self.observation = dict(window=window, pin=pin, minimum_vdd=low, maximum_vdd=high)


def validate_readback(contract, stimulus, readback):
    """Return the write/read verdict. A settled old trial bit is a valid failure."""
    roles = ports_by_role(contract)
    pins = contract.port_bits[roles['read_data']['name']]
    pre_word = stimulus.neighbor_data if stimulus.constraint else stimulus.before
    expected = {'pre_read_and_write_hold': pre_word, 'readback': stimulus.after,
                'neighbor_readback': stimulus.neighbor_data}
    if not isinstance(readback, dict) or readback.keys() != expected.keys():
        raise ValueError('Missing readback window')
    matches = True
    for label, word in expected.items():
        values = readback[label]
        if not isinstance(values, dict) or values.keys() != set(pins):
            raise ValueError(f'{label}: missing readback pin')
        observed = 0
        for i, pin in enumerate(reversed(pins)):
            bounds = values[pin]
            if (not isinstance(bounds, list) or len(bounds) != 2 or not all(map(_finite, bounds))
                    or bounds[1] < bounds[0]):
                raise ValueError(f'{label}: invalid readback bounds at {pin}')
            low, high = bounds
            if low >= SETTLED_HIGH:
                observed |= 1 << i
            elif high > SETTLED_LOW:
                raise UnsettledOutput(label, pin, low, high)
        if observed != word:
            if stimulus.constraint and label == 'readback' and observed == stimulus.before:
                matches = False
            elif label == 'readback' and observed == pre_word:
                raise ValueError('Missing legal readback: output retained the pre-read word')
            else:
                differing = ', '.join(pin for pin, bit in word_bits(pins, observed ^ word).items() if bit)
                raise ValueError(f'{label}: wrong readback at {differing} ({observed} instead of {word})')
    return matches


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_evidence(contract, stimulus, evidence):
    """Check a persisted observation against the exact stimulus that produced it."""
    _validate(contract, stimulus)
    _require_operating_load(contract, stimulus)
    if not isinstance(evidence, dict) or 'readback' not in evidence:
        raise ValueError('Missing readback evidence')
    passed = validate_readback(contract, stimulus, evidence['readback'])
    if stimulus.constraint:
        offset = evidence.get('offset_ps')
        if (evidence.keys() != {'readback', 'offset_ps'} or not _finite(offset)
                or abs(offset - stimulus.constraint.offset_ps) > TIME_TOLERANCE_PS):
            raise ValueError('Write stimulus offset differs from the measured pin crossing')
    else:
        timing = evidence.get('timing')
        pins = observed_pins(contract, stimulus)[1:]
        if evidence.keys() != {'readback', 'timing'} or not isinstance(timing, dict) or timing.keys() != set(pins):
            raise ValueError('Missing per-bit propagation timing')
        adjacent = word_bits(pins, stimulus.neighbor_data)
        keys = {'edge', 'delay_ps', 'transition_ps', 'rail_crossing_ps', 'neighbor_rail_crossing_ps'}
        following = contract.data['version'] != 1
        neighbor_keys = {'neighbor_edge', 'neighbor_delay_ps', 'neighbor_transition_ps'}
        if following:
            keys.update(neighbor_keys)
        for pin, bit in word_bits(pins, stimulus.after).items():
            record = timing[pin]
            if (not isinstance(record, dict) or record.keys() != keys
                    or record['edge'] != ('rise' if bit else 'fall')
                    or any(not _finite(record[k]) or not 0 < record[k] <= READBACK_OPEN_PS
                           for k in ('delay_ps', 'transition_ps', 'rail_crossing_ps'))
                    or record['delay_ps'] >= record['rail_crossing_ps']):
                raise ValueError(f'{pin}: invalid propagation timing')
            neighbor_cross = record['neighbor_rail_crossing_ps']
            if ((adjacent[pin] == bit and neighbor_cross is not None)
                    or (adjacent[pin] != bit and (not _finite(neighbor_cross)
                                                  or not 0 < neighbor_cross <= READBACK_OPEN_PS))):
                raise ValueError(f'{pin}: invalid propagation timing')
            if following:
                if adjacent[pin] == bit:
                    valid = all(record[key] is None for key in neighbor_keys)
                else:
                    delay, transition = record['neighbor_delay_ps'], record['neighbor_transition_ps']
                    valid = (record['neighbor_edge'] == ('rise' if adjacent[pin] else 'fall')
                             and _finite(delay) and 0 < delay < neighbor_cross
                             and _finite(transition) and 0 < transition <= READBACK_OPEN_PS)
                if not valid:
                    raise ValueError(f'{pin}: invalid following-read propagation timing')
    return passed
