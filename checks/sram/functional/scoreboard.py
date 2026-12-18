# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Clocked SRAM stimulus and a reference trace independent of the Verilog."""
from collections import defaultdict
from dataclasses import dataclass
import re

from generators.sram.family import FAMILY


@dataclass(frozen=True)
class Access:
    selected: bool
    writing: bool
    address: int
    data: int

    @property
    def mode(self):
        if self.selected:
            return 'write' if self.writing else 'read'
        return 'idle'


@dataclass(frozen=True)
class Sample:
    cycle: int
    phase: str
    clock: int
    access: Access
    exported_pins: str | None = None
    sampled_access: Access | None = None


def _accesses(words, width):
    def read(address):
        return Access(True, False, address, mask)

    def write(address, data):
        return Access(True, True, address, data)

    mask = (1 << width) - 1
    if words > 4:
        high = words // 2
        low_word = sum(1 << bit for bit in range(0, width, 2))
        high_word = low_word ^ mask
        yield from (read(words - 1), write(1, low_word), read(1), read(words - 1))
        yield from (write(0, low_word), write(high, high_word), read(0), read(high), read(0))
        yield from (write(0, high_word), write(high, low_word), read(0), read(high), read(0))
        # Each idle targets a word different from DOUT and drives different DIN.
        yield from (Access(False, False, high, high_word), read(high),
                    Access(False, True, 0, low_word), read(0))
        # Matching low address bits get the same word in the first sweep.
        # This separates pairs that fold onto each other by XORing in A[2].
        for low_mask, high_mask in ((0, 0), (0, mask), (mask, 0)):
            for address in range(words):
                word = (address % high) & mask
                yield write(address, word ^ (low_mask if address < high else high_mask))
            for address in reversed(range(words)):
                yield read(address)
        return

    # Keep the four-word observation sequence used by core replay checks.
    read_order = (3, 1, 0, 2)
    # Read the unwritten row both at startup and after a known output.
    accesses = [read(3), write(0, 0), read(0), read(3)]
    accesses += [write(address, address) for address in range(1, words)]
    accesses += [read(address) for address in read_order]
    accesses += [write(0, mask), read(0)]  # Read back on the very next edge.
    accesses += [Access(False, False, 1, 0), Access(False, True, 0, 0), read(0)]
    accesses += [write(address, address ^ mask) for address in range(words)]
    accesses += [read(address) for address in read_order]
    yield from accesses


def _validate_dimensions(words, width):
    if (type(words) is not int or type(width) is not int
            or (words, width) not in {(member.words, member.bits_per_word) for member in FAMILY}):
        raise ValueError(f'Unsupported SRAM shape: {words} words by {width} bits')


def stimulus(words, width, sample_level):
    """Probe the powered macro at startup, edges and intervening input changes."""
    _validate_dimensions(words, width)
    mask = (1 << width) - 1
    inactive = 1 - sample_level
    yield Sample(0, 'startup', inactive, Access(False, False, 0, 0))
    for cycle, access in enumerate(_accesses(words, width), 1):
        changed = Access(access.selected, access.writing, words - 1 - access.address,
                         access.data ^ mask)
        yield Sample(cycle, 'setup', inactive, access)
        yield Sample(cycle, 'sample edge', sample_level, access)
        yield Sample(cycle, 'between edges', sample_level, changed)
        yield Sample(cycle, 'opposite edge', inactive, changed)


def expected_trace(samples, words, width, sample_level):
    """Track independent words and the last value captured by a read."""
    _validate_dimensions(words, width)
    output = 'x' * width
    contents = [output] * words
    previous_clock = None
    trace = []
    for sample in samples:
        access = sample.access
        if previous_clock == 1 - sample_level and sample.clock == sample_level:
            if access.mode == 'read':
                output = contents[access.address]
            elif access.mode == 'write':
                contents[access.address] = f'{access.data:0{width}b}'
        trace.append(output)
        previous_clock = sample.clock
    return trace


def source_transitions(sources, node_pins):
    """Group simultaneous 50% crossings of the normalized piecewise-linear sources."""
    events = defaultdict(dict)
    seen = set()
    for source in sources:
        match = re.fullmatch(r'V(\w+) \1 0 PWL\((.+)\)', source)
        if not match or match[1] not in node_pins or match[1] in seen:
            raise ValueError('Unexpected or repeated normalized SRAM source')
        node = match[1]
        pin = node_pins[node]
        seen.add(node)
        fields = match[2].split()
        if len(fields) < 2 or len(fields) % 2 or fields[0] != '0p':
            raise ValueError(f'{pin}: invalid initial PWL point')
        previous_time = -1
        previous_level = None
        for at, value in zip(fields[::2], fields[1::2], strict=True):
            if not re.fullmatch(r'\d+p', at) or value not in ('0', '1'):
                raise ValueError(f'{pin}: invalid normalized PWL point')
            time, level = int(at[:-1]), int(value)
            if time <= previous_time:
                raise ValueError(f'{pin}: unordered PWL points')
            if previous_level != level:
                crossing = 0 if previous_level is None else (previous_time + time) / 2
                events[crossing][pin] = level
            previous_time, previous_level = time, level
    if seen != node_pins.keys():
        raise ValueError('Missing normalized SRAM source')
    return events


def replay_samples(contract, export):
    """Replay transitions in each half-open cycle and record its final state."""
    ports = {p['role']: p for p in contract.data['ports_in_order']}
    bits = {role: contract.port_bits[p['name']] for role, p in ports.items()}
    # The public voltage-source node names in the core export.
    nodes = dict(clock=('clk',), select=('cs',), write_enable=('we',),
                 word_address=tuple(f'a{b}' for b in reversed(range(len(bits['word_address'])))),
                 write_data=tuple(f'd{b}' for b in reversed(range(len(bits['write_data'])))))
    node_pins = {node: pin for role, names in nodes.items()
                 for node, pin in zip(names, bits[role], strict=True)}
    events = source_transitions(export['normalized_sources'], node_pins)
    period = export['period_ps']
    rise, fall = export['clock_rise_ps'], export['clock_fall_ps']
    active = int(contract.data['sample']['edge'] == 'rising')
    edge_time, opposite_time = (rise, fall) if active else (fall, rise)
    if not 0 < edge_time < opposite_time < period:
        raise ValueError('Invalid exported clock timing')
    expected_clocks = [(edge_time, active), (opposite_time, 1 - active)]
    clock, = bits['clock']
    levels = {bits['primary_power'][0]: 1, bits['primary_ground'][0]: 0}
    observed = [pin for pin in contract.terminals if pin not in bits['read_data']]

    def sample(cycle, phase, sampled_access=None):
        def bus(role):
            return int(''.join(str(levels[pin]) for pin in bits[role]), 2)

        access = Access(bus('select') == ports['select']['active'],
                        bus('write_enable') == ports['write_enable']['active'],
                        bus('word_address'), bus('write_data'))
        return Sample(cycle, phase, levels[clock], access, ''.join(str(levels[p]) for p in observed),
                      sampled_access)

    timeline = iter(sorted(events.items()))
    event = next(timeline)
    for cycle, pins in enumerate(export['sampled_pin_levels']):
        begin = cycle * period
        end = begin + period
        clocks = []
        sampled_access = None
        while event and event[0] < end:
            time, changes = event
            levels.update(changes)
            phase = 'pin transition'
            if clock in changes and time != 0:
                clocks.append((time - begin, levels[clock]))
                if time == begin + edge_time:
                    phase = 'sample edge'
                    raw_edge = [levels.get(pin) for pin in contract.terminals]
                    if raw_edge != pins:
                        raise ValueError(f'Cycle {cycle}: waveform differs from ordered edge pins')
            observed_sample = sample(cycle, phase)
            if phase == 'sample edge':
                sampled_access = observed_sample.access
            yield observed_sample
            event = next(timeline, None)
        if clocks != expected_clocks:
            raise ValueError(f'Cycle {cycle}: waveform differs from exported clock timing')
        yield sample(cycle, 'settled', sampled_access)
    if event:
        raise ValueError('SRAM waveform extends beyond the exported cycles')


class TraceMismatch(AssertionError):
    def __init__(self, sample, index, expected, actual, output_bits, *, label=''):
        self.sample, self.expected, self.actual = sample, expected, actual
        self.label = label
        self.differing = tuple(bit for bit, want, got in
                               zip(output_bits, expected, actual, strict=True) if want != got)
        differing = ', '.join(self.differing)
        prefix = f'{label}: ' if label else ''
        access = sample.sampled_access or sample.access
        super().__init__(f'{prefix}Cycle {sample.cycle} ({sample.phase}, {access.mode}, '
                         f'address {access.address}), sample {index}: '
                         f'{differing} expected {expected}, got {actual}')


def compare_trace(samples, expected, actual, output_bits, *, label=''):
    if not (len(samples) == len(expected) == len(actual)):
        raise AssertionError(f'Expected {len(samples)} simulation samples, got {len(actual)}')
    for index, (sample, want, got) in enumerate(zip(samples, expected, actual, strict=True)):
        if len(got) != len(output_bits) or set(got) - set('01xz'):
            raise AssertionError(f'Sample {index}: invalid output vector {got!r}')
        if want != got:
            raise TraceMismatch(sample, index, want, got, output_bits, label=label)


def compare_replay(samples, expected, verilog, measured, output_bits, corner):
    """Require RTL X wherever the scoreboard is X, including output hold."""
    if len(samples) != len(expected) or len(samples) != len(verilog):
        raise AssertionError(f'{corner}: incomplete Verilog or scoreboard replay')
    indices = [i for i, sample in enumerate(samples) if sample.phase == 'settled']
    settled = [samples[i] for i in indices]
    wanted = [expected[i] for i in indices]
    compare_trace(settled, wanted, [verilog[i] for i in indices], output_bits,
                  label=f'{corner} Verilog versus scoreboard')
    if len(measured) != len(settled):
        raise AssertionError(f'{corner}: incomplete transistor replay')
    # The contract leaves the physical output unconstrained until a known read.
    transistor = [''.join('x' if want == 'x' else got for want, got in zip(word, row, strict=True))
                  for word, row in zip(wanted, measured, strict=True)]
    compare_trace(settled, wanted, transistor, output_bits, label=f'{corner} transistor versus scoreboard')
    return sum(word.count('0') + word.count('1') for word in wanted)
