# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shard inventory, public-port experiments and restartable routed SRAM measurements."""
import argparse
import base64
from collections import defaultdict
from bisect import bisect_right
from dataclasses import asdict, dataclass, field, replace
import errno
from functools import cached_property
from hashlib import sha256
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import zlib

from env.python_requirement import require_python
require_python()

from env.lock import DEFAULT_LOCK
from generators.digital.liberty.bench import bisect_constraint
from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.klayout.manifest import ROOT, executable
from generators.sram.contract import load_contract, member_names, resolve_member
from generators.sram.timing.pieces import piece_key, qualified_inputs
from generators.sram.timing.stimulus import (
    Constraint, Point, Stimulus, Waveform, READBACK_OPEN_PS, SETTLED_HIGH, SETTLED_LOW,
    TIME_TOLERANCE_PS, _ramp, _spice_nodes, capture_evidence, checkerboards, endpoint_bits, input_check_modes,
    observed_pins, ports_by_role, readback_windows, spice_deck, validate_evidence, word_bits,
)

GRID = GRIDS['pilot']
# A relocated release verifier must be able to rebuild the frozen inventory.
# Handoff checks that the pilot still uses the frozen sweep inputs.
NOMINAL = Point(max_step_ps=1.)
FULL_SEARCH_PS = (-64., 64.)
MODEL_FILES = {'tt': 'zpdk45_mc.lib', 'ss': 'zpdk45_corner.lib', 'ff': 'zpdk45_corner.lib'}
# The shipped limits table imports the legacy row pair.
ROWS = (0, 3)
FOLLOWUP_CLOCK_PS = NOMINAL.clock_slew_ps
CONSTRAINT_LOAD_FF = NOMINAL.load_ff
PERIOD_PS = NOMINAL.period_ps
PAIRS = (*product((GRID.slews_ps[0], GRID.slews_ps[-1]), repeat=2),
         (int(FOLLOWUP_CLOCK_PS), int(NOMINAL.data_slew_ps)))
# The overload experiment qualified complete settling in a 2000 ps cycle.
EXTENDED_PERIOD_PS = 2 * int(PERIOD_PS)
SLOW_WRITE_PROBE_S = 195
# Scheduling estimate from a loaded two-worker average of 187.3 s per independent deck.
SLOW_REPLAY_PROBE_S = 188
BATCH_MAX_HOURS = 24
CLOCK_PAIRS = ('read/read', 'read/write', 'write/read', 'write/write')
CLOCK_AXES = {'min_pulse_width_high': 'high', 'min_pulse_width_low': 'low', 'minimum_period': 'period'}
CORNERS_ORDER = tuple(CORNERS)
ACCESS_KINDS = ('read', 'setup', 'hold')
TERMINAL_REPAIR_KINDS = ('clock', 'setup', 'hold', 'capacitance', 'standby')
NGSPICE_TIMEOUT_S = 600
# Single-thread independent replay took 672.303 s for typical on-grid
# setup-fail under concurrent load. Fast between-grid hold-pass took 303.514 s.
REPLAY_TIMEOUT_S = 2400
REPLAY_OMP_THREAD_LIMIT = 1
PROBE_ATTEMPTS = 3
SIMULATION_ERROR = re.compile(r'^(?:error|fatal|doAnalyses\b|run simulation\(s\) aborted)', re.I)
TERMINAL_TIMESTEP = re.compile(r'doAnalyses: TRAN:\s+Timestep too small; time = ([\d.eE+-]+), timestep = .*')


def __getattr__(name):
    if name in ('SimulationSignal', 'SimulationTimeout'):
        from checks.mixed import check
        return getattr(check, name)
    if name == 'write_json':
        from checks.common import write_json
        return write_json
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def digest(data):
    return sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as temp:
        temp.write(canonical(value) + b'\n')
    os.replace(temp.name, path)


def max_load_ff(contract):
    return ports_by_role(contract)['read_data']['max_capacitance_ff']


def end_rows(contract):
    return 0, contract.data['words'] - 1


def tool_identity(version, *, legacy_binary=None):
    lock_digest = digest(DEFAULT_LOCK.read_bytes())
    # The old tuple is needed only to authenticate pieces before migration.
    fields = [version, lock_digest] if legacy_binary is None else [version, legacy_binary, lock_digest]
    return json.dumps(fields).encode('ascii')


def require_binary_sha256(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('Missing or invalid ngspice binary SHA-256')
    return value


@dataclass(frozen=True)
class Case:
    kind: str
    corner: str
    row: int = 0
    history: int = 0
    pin: str = ''
    mode: str = ''
    direction: str = ''
    clock_ps: float = int(FOLLOWUP_CLOCK_PS)
    data_ps: float = int(NOMINAL.data_slew_ps)
    load_ff: float = int(CONSTRAINT_LOAD_FF)
    word: int = 1

    @property
    def label(self):
        return '/'.join(str(v) for v in asdict(self).values() if v != '')


def pin_modes(contract):
    roles = ports_by_role(contract)
    for check in contract.data['timing']['input_checks']:
        for pin in endpoint_bits(contract, check['pin']):
            if pin == roles['write_enable']['name']:
                modes = ('selected',)
            elif pin == roles['select']['name']:
                modes = ('read', 'write')
            else:
                modes = input_check_modes(contract, check)
            for mode in modes:
                yield pin, mode


def verify_scope(contract):
    if contract.data['sample']['edge'] != 'rising':
        raise ValueError('The frozen access patterns require rising CLK')
    if (NOMINAL.period_ps, FOLLOWUP_CLOCK_PS, NOMINAL.data_slew_ps, CONSTRAINT_LOAD_FF,
            FULL_SEARCH_PS, PAIRS, EXTENDED_PERIOD_PS) != (
                1000, 20, 20, 2, (-64, 64), ((2, 2), (2, 160), (160, 2), (160, 160), (20, 20)), 2000):
        raise ValueError('Pilot changed a frozen SRAM characterization point')


def verify_constraint_coverage(contract, shards):
    """Require each sampled input, mode and edge at every signed search point."""
    roles = ports_by_role(contract)
    modes = {'word_address': ('read', 'write'), 'write_data': ('write',),
             'write_enable': ('selected',), 'select': ('read', 'write')}
    expected = {
        Case(kind, corner, row, history, pin, mode, direction, clk, data)
        for role, operations in modes.items()
        for pin, mode in product(contract.port_bits[roles[role]['name']], operations)
        for corner, row, history, direction, (clk, data), kind in product(
            CORNERS_ORDER, end_rows(contract), range(2), ('rise', 'fall'), PAIRS, ('setup', 'hold'))
    }
    actual = [case for cases in shards.values() for case in cases if case.kind in ('setup', 'hold')]
    if len(actual) != len(set(actual)):
        raise ValueError('Duplicate signed constraint case')
    if missing := expected.difference(actual):
        raise ValueError(f'Incomplete signed constraint coverage at {min(case.label for case in missing)}')
    if set(actual) - expected:
        raise ValueError('Unexpected signed constraint case')


def inventory(contract, *, split=True):
    verify_scope(contract)
    shards = {}
    timing = contract.data['timing']
    modes = tuple(pin_modes(contract))
    kinds = [axis.removesuffix('_rising') for axis in timing['input_check_types']]
    max_load = max_load_ff(contract)
    rows = end_rows(contract)
    # Run the DIN cases first so the opening batch exercises the write path.
    data_pins = contract.port_bits[ports_by_role(contract)['write_data']['name']]
    modes = sorted(modes, key=lambda pair: pair[0] not in data_pins)
    for corner, row, history in product(CORNERS_ORDER, rows, range(2)):
        name = f'write-{corner}-r{row}-h{history}'
        for pin, mode in modes:
            group = [Case(kind, corner, row, history, pin, mode, direction, clk, data)
                     for direction, (clk, data), kind in product(timing['input_transitions'], PAIRS, kinds)]
            suffix = pin.lower().replace('[', '').replace(']', '')
            shards.setdefault(f'{name}-{suffix}-{mode}' if split else name, []).extend(group)
    for corner in CORNERS_ORDER:
        shards[f'read-{corner}'] = [
            Case('read', corner, row, history, clock_ps=slew, data_ps=slew, load_ff=load, word=word)
            for load, slew, row, history, word in product(
                GRID.loads_ff, GRID.slews_ps, rows, range(2), checkerboards(contract))]
        if contract.data['version'] != 1:
            width = contract.data['bits_per_word']
            mask = (1 << width) - 1
            for mode in ('', 'bank'):
                for row in range(contract.data['words']):
                    if not mode and row in rows:
                        continue
                    walking = 1 << (row % width)
                    patterns = (walking, mask ^ walking) if mode else checkerboards(contract)
                    name = f'read-{corner}'
                    if split:
                        name += f'-r{row}-{mode or "adj"}'
                    shards.setdefault(name, []).extend(
                        Case('read', corner, row, mode=mode, clock_ps=slew, data_ps=slew, load_ff=load, word=word)
                        for load, slew, word in product(GRID.loads_ff, GRID.slews_ps, patterns))
    for corner in CORNERS_ORDER:
        for row in rows:
            name = f'clock-{corner}-r{row}'
            limits = timing['clock_limits']
            if not split:
                shards[name] = [
                    Case('clock', corner, row, h, pin=limit, mode=pair, clock_ps=slew, load_ff=max_load)
                    for h, limit, pair, slew in product(range(2), limits, CLOCK_PAIRS, GRID.slews_ps)]
                continue
            for limit in limits:
                axis = CLOCK_AXES[limit]
                for pair in CLOCK_PAIRS:
                    shards[f'{name}-{axis}-{pair.replace("/", "-")}'] = [
                        Case('clock', corner, row, h, pin=limit, mode=pair, clock_ps=slew, load_ff=max_load)
                        for h, slew in product(range(2), GRID.slews_ps)]
    inputs = tuple(pin for port in contract.data['ports_in_order'] if port['direction'] == 'input'
                   for pin in contract.port_bits[port['name']])
    for corner in CORNERS_ORDER:
        shards[f'power-{corner}'] = [
            Case('capacitance', corner, pin=pin, direction=edge, data_ps=slew)
            for pin, edge, slew in product(inputs, timing['input_transitions'], GRID.slews_ps)
        ] + [Case('standby', corner, word=word) for word in range(1 << contract.data['bits_per_word'])]
    for corner in CORNERS_ORDER:
        shards[f'replay-{corner}'] = [Case('replay', corner, mode=sample, pin=endpoint)
            for sample, endpoint in product(('on-grid', 'between-grid'),
                ('read', 'setup-fail', 'setup-pass', 'hold-fail', 'hold-pass'))]
    verify_constraint_coverage(contract, shards)
    return shards


def estimate(cases):
    seconds = 116.02
    for case in cases:
        rate = {'setup': 264.84 / 36 * 9, 'hold': 789 / 36 * 9,
                'clock': (264.84 + 789) / 72 * 9,
                'replay': (926.74 + 68.46/10 + 9*(264.84+789)/36)/5}.get(case.kind, 68.46 / 10)
        if case.kind == 'read' and (case.clock_ps == GRID.slews_ps[-1] or case.load_ff == GRID.loads_ff[-1]):
            rate = 19.41 / 3
        seconds += rate
    return seconds / 3600


def vector(contract, op):
    mode, row, word = op
    roles = ports_by_role(contract)
    return {roles['select']['name']: int(not mode.startswith('idle')),
            roles['write_enable']['name']: int(mode.endswith('write')),
            **word_bits(contract.port_bits[roles['word_address']['name']], row),
            **word_bits(contract.port_bits[roles['write_data']['name']], word)}


@dataclass(frozen=True)
class WriteProbe(Stimulus):
    """Two distinguishable port executions, depending on the sampled pin level."""
    mode: str = ''
    direction: str = ''
    alternate: int = 0
    sampled: int = 0
    prime_row: int = 0
    prime_word: int = 0
    data_mask: int = 0
    address_mask: int = 0

    @property
    def alternate_before(self):
        return self.before ^ 3

    @cached_property
    def initial(self):
        words = {self.address: self.before, self.neighbor: self.neighbor_data}
        if self.address_mask:
            words[self.alternate] = self.alternate_before
        words[self.prime_row] = self.prime_word
        return words

    def operation(self, level):
        row = self.address
        word = self.after
        mode = self.mode
        if self.data_mask:
            word = (word & ~self.data_mask) | (level * self.data_mask)
        elif self.address_mask:
            row = (row & ~self.address_mask) | (level * self.address_mask)
        elif mode == 'selected':
            mode = 'write' if level else 'read'
        elif not level:
            mode = 'idle-' + mode
        return mode, row, word

    @property
    def followup(self):
        return tuple(dict.fromkeys((self.address, self.neighbor, self.alternate)))

    def cycles(self):
        return (*[('write', row, word) for row, word in self.initial.items()],
                ('read', self.prime_row, 0), self.operation(self.sampled),
                *[('read', row, 0) for row in self.followup])

    @property
    def probe_cycle(self):
        return len(self.initial) + 2

    def expected(self, level):
        words = dict(self.initial)
        mode, row, value = self.operation(level)
        if mode == 'write':
            words[row] = value
        output = words[row] if mode == 'read' else self.prime_word
        return [self.prime_word, output, *(words[row] for row in self.followup)]


@dataclass(frozen=True)
class MemberWriteProbe(WriteProbe):
    alternate_word: int = field(kw_only=True)

    @property
    def alternate_before(self):
        return self.alternate_word


@dataclass(frozen=True)
class ClockProbe(Stimulus):
    axis: str = ''
    pair: str = ''
    interval_ps: float = 0
    history: int = 0

    def cycles(self):
        prime_row = self.address ^ 2
        mask = self.before ^ self.after
        prime = mask * self.history
        target, neighbor = (self.before, self.after) if not self.history else (self.after, self.before)
        first, second = self.pair.split('/')
        return (('write', self.address, target), ('write', self.neighbor, neighbor),
                ('write', prime_row, prime), ('read', prime_row, 0),
                (first, self.address, prime ^ mask), (second, self.neighbor, prime),
                ('read', prime_row, 0),
                ('read', self.address, 0), ('read', self.neighbor, 0))

    def schedule(self):
        """Rising/falling 50% centers and 20–80% slews for each clock cycle."""
        period = self.point.period_ps
        separation = self.interval_ps if self.axis == 'minimum_period' else period
        first = 5 * period
        second = first + separation
        high = separation / 2
        if self.axis == 'min_pulse_width_high':
            high = self.interval_ps
        elif self.axis == 'min_pulse_width_low':
            high = separation - self.interval_ps
        rises = [i * period for i in range(1, 5)] + [first, second]
        rises.extend(second + i*period for i in range(1, len(self.cycles())-5))
        stress = self.point.clock_slew_ps
        return [(rise, rise + (high if index == 4 else period/2),
                 stress if index in (4, 5) else FOLLOWUP_CLOCK_PS)
                for index, rise in enumerate(rises)]


@dataclass(frozen=True)
class PowerProbe(Stimulus):
    pin: str = ''
    direction: str = ''
    pattern: int = 0
    row_count = 4

    def cycles(self):
        return tuple(('write', row, self.pattern) for row in range(self.row_count))

    @property
    def idle_start_ps(self):
        return (len(self.cycles()) + .75) * self.point.period_ps

    @property
    def edge_ps(self):
        return self.idle_start_ps + self.point.period_ps

    @property
    def end_ps(self):
        return self.edge_ps + self.point.period_ps


@dataclass(frozen=True)
class MemberPowerProbe(PowerProbe):
    row_count: int = field(kw_only=True)


def clock_range(case):
    if case.pin != 'minimum_period':
        return 1., PERIOD_PS / 2
    if case.mode.startswith('read/'):
        # A first read must have a nonempty receiver window before the second edge.
        return float(READBACK_OPEN_PS), PERIOD_PS
    # For a first write, start below the functional limit, with room for
    # the second command to cross midway between the two sampling edges.
    return 2*FOLLOWUP_CLOCK_PS/1.2, PERIOD_PS


def clock_ramps(events):
    """Join symmetric ramps at their midpoint when a short pulse clips the swing."""
    points = [(0., 0.)]
    for index, (center, level, slew) in enumerate(events):
        start, end = _ramp(center, slew, level)
        if index:
            previous, _, previous_slew = events[index - 1]
            # The paired stressed edges have equal slew. No overlap is legal
            # at the boundaries between qualified and stressed clocks.
            if previous + previous_slew / 1.2 > start[0]:
                join = (previous * slew + center * previous_slew) / (previous_slew + slew)
                start = (join, .5 + (join-center) / (2*slew/1.2) * (2*level-1))
        # Adjacent ramps can touch. Emit the shared point just once at the
        # precision used when formatting the SPICE deck.
        if f'{start[0]:.15g}' != f'{points[-1][0]:.15g}':
            points.append(start)
        if index + 1 < len(events):
            following, _, following_slew = events[index + 1]
            if following - following_slew / 1.2 < end[0]:
                # The following edge supplies the shared point.
                points.append((center, .5))
                continue
        points.append(end)
    return points


def port_waves(contract, cycles, end, *, clock_events, final_vectors=()):
    levels = vector(contract, ('idle-read', 0, 0))
    waves = {pin: [(0., value)] for pin, value in levels.items()}
    for center, op in (*cycles, *final_vectors):
        for pin, level in vector(contract, op).items():
            if levels[pin] != level:
                waves[pin].extend(_ramp(center, FOLLOWUP_CLOCK_PS, level))
                levels[pin] = level
    clock = contract.data['sample']['pin']
    clock_points = clock_ramps(clock_events)
    waves = {clock: [*clock_points, (end, clock_points[-1][1])], **waves}
    for pin in levels:
        waves[pin].append((end, levels[pin]))
    return waves


def clock_waves(contract, plan):
    schedule = plan.schedule()
    commands = [(rise-plan.point.period_ps/4, op)
                for (rise, _, _), op in zip(schedule, plan.cycles(), strict=True)]
    if plan.axis == 'minimum_period':
        commands[5] = ((schedule[4][0]+schedule[5][0])/2, commands[5][1])
    edges = [(center, level, slew) for rise, fall, slew in schedule for center, level in ((rise, 1), (fall, 0))]
    return port_waves(contract, commands, plan.end_ps, clock_events=edges)


def power_waves(contract, plan):
    period = plan.point.period_ps
    cycles = tuple(((index-.25)*period, op) for index, op in enumerate(plan.cycles(), 1))
    edges = [(center, level, FOLLOWUP_CLOCK_PS) for index in range(1, len(cycles)+1)
             for center, level in ((index*period, 1), ((index+.5)*period, 0))]
    waves = port_waves(contract, cycles, plan.end_ps, clock_events=edges,
                       final_vectors=((plan.idle_start_ps, ('idle-read', 0, 0)),))
    if plan.pin:
        rising = plan.direction == 'rise'
        before = plan.edge_ps - period/2
        points = waves[plan.pin][:-1]
        if not rising:
            points.extend(_ramp(before, FOLLOWUP_CLOCK_PS, 1))
        waves[plan.pin] = [*points, *_ramp(plan.edge_ps, plan.point.data_slew_ps, int(rising)),
                           (plan.end_ps, int(rising))]
    return waves


def without_terminal_point(points, end_ps):
    # Non-repeating PWL sources hold their last voltage after the final point.
    if points[-1] != (end_ps, points[-2][1]) or points[-2][0] >= end_ps:
        raise ValueError('Expected a redundant terminal PWL point')
    return points[:-1]


def deck_template(contract, plan):
    before, after = checkerboards(contract)
    seed = Stimulus(plan.point, plan.address, plan.neighbor, before, after, before)
    return spice_deck(contract, seed, model_file=MODEL_FILES[plan.point.corner])


def experiment_deck(contract, plan, waves, signals, *, terminal_points=True, stop_ps=None):
    """Use the pilot's model, instance, loads and waveform controls."""
    template = deck_template(contract, plan)
    prefix, rest = template.split('Vinput0 ', 1)
    _, tail = rest.split('Cload0 ', 1)
    loads, _ = tail.split('.tran ', 1)
    nodes = _spice_nodes(contract)
    voltage = corner_conditions(plan.point.corner)[0]
    lines = [prefix.rstrip()]
    for i, (pin, points) in enumerate(waves.items()):
        lines.append(f'Vinput{i} {nodes[pin]} 0 PWL(')
        if not terminal_points:
            points = without_terminal_point(points, plan.end_ps)
        lines.extend(f'+ {t:.15g}p {level*voltage:.15g}' for t, level in points)
        lines.append('+ )')
    probes = ' '.join(signals)
    step = plan.point.max_step_ps
    stop = plan.end_ps if stop_ps is None else stop_ps
    return '\n'.join([*lines, 'Cload0 '+loads.rstrip(),
                      f'.tran {step:g}p {stop:g}p 0 {step:g}p',
                      '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
                      f'save {probes}', 'run', f'wrdata waveform.dat {probes}', 'quit', '.endc', '.end', ''])


def clock_deck(contract, plan, *, terminal_points=True, stop_ps=None):
    nodes = _spice_nodes(contract)
    deck = experiment_deck(contract, plan, clock_waves(contract, plan),
                           [f'v({nodes[pin]})' for pin in observed_pins(contract, plan)],
                           terminal_points=terminal_points, stop_ps=stop_ps)
    return deck.replace('\nsave ', '\nsave i(vsupply) ').replace('\nquit', '\nwrdata supply.dat i(vsupply)\nquit')


def power_signals(contract, plan, waves):
    if not plan.pin:
        return ['i(vsupply)']
    index = list(waves).index(plan.pin)
    return [f'v({_spice_nodes(contract)[plan.pin]})', f'i(vinput{index})']


def power_deck(contract, plan, *, terminal_points=True):
    waves = power_waves(contract, plan)
    return experiment_deck(contract, plan, waves, power_signals(contract, plan, waves),
                           terminal_points=terminal_points)


def wave_columns(path, signals):
    with path.open() as stream:
        if stream.readline().lower().split() != ['time', *signals]:
            raise ValueError(f'Missing waveform columns: {signals}')
        rows = [tuple(map(float, line.split())) for line in stream]
    if not rows or any(len(row) != 1 + len(signals) for row in rows):
        raise ValueError(f'Incomplete waveform columns: {signals}')
    times, *values = zip(*rows, strict=True)
    return Waveform((t*1e12 for t in times), dict(zip(signals, values, strict=True)))


def integral(samples):
    return math.fsum((b-a)*(i+j)/2 for (a, i), (b, j) in zip(samples, samples[1:]))


def power_evidence(directory, contract, plan):
    voltage = corner_conditions(plan.point.corner)[0]
    period = plan.point.period_ps
    signals = power_signals(contract, plan, power_waves(contract, plan))
    wave = wave_columns(directory/'waveform.dat', signals)
    if plan.pin:
        signal, current = signals
        start, end = plan.edge_ps-period/4, plan.edge_ps+period/2
        rising = plan.direction == 'rise'
        _, slew = Waveform(wave.times, {signal: [v/voltage for v in wave.signals[signal]]}).edge(
            signal, rising, start, end)
        if abs(slew-plan.point.data_slew_ps) > TIME_TOLERANCE_PS:
            raise ValueError('Input capacitance probe slew differs from the requested slew')
        levels = wave.window(signal, start, end)
        delta = levels[-1][1]-levels[0][1]
        if abs(delta-(voltage if rising else -voltage)) > 1e-6:
            raise ValueError('Incomplete input capacitance voltage step')
        # A·ps/V is pF. Source current is positive out of the DUT.
        capacitance = -1000*integral(wave.window(current, start, end))/delta
        if not math.isfinite(capacitance) or capacitance <= 0:
            raise ValueError('Nonpositive input capacitance')
        return dict(capacitance_ff=capacitance, slew_ps=slew, integration_ps=[start, end])
    start, end = plan.edge_ps, plan.end_ps-TIME_TOLERANCE_PS
    amps = -integral(wave.window('i(vsupply)', start, end))/(end-start)
    if not math.isfinite(amps) or amps <= 0:
        raise ValueError('Nonpositive standby supply current')
    return dict(standby_ua=amps*1e6, leakage_uw=amps*voltage*1e6, integration_ps=[start, end])


def clock_evidence(directory, contract, plan, wave):
    clock, *pins = observed_pins(contract, plan)
    schedule = plan.schedule()
    clock_edges = [(t, level, slew) for rise, fall, slew in schedule for t, level in ((rise, True), (fall, False))]
    cuts = [0., *((a[0]+b[0])/2 for a, b in zip(clock_edges, clock_edges[1:])), plan.end_ps-TIME_TOLERANCE_PS]
    centers, clipped = [], []
    for index, (t, rising, slew) in enumerate(clock_edges):
        start, end = cuts[index:index+2]
        center = wave.crossing(clock, .5, rising, start, end)
        if abs(center-t) > TIME_TOLERANCE_PS:
            raise ValueError('Clock crossing differs from the trial')
        centers.append(center)
        try:
            _, actual = wave.edge(clock, rising, start, end)
        except ValueError:
            if index not in range(8, 12):
                raise
            clipped.append(index)
        else:
            if abs(actual-slew) > TIME_TOLERANCE_PS:
                raise ValueError('Clock slew differs from the trial')
    axes = {'min_pulse_width_high': (8, 9), 'min_pulse_width_low': (9, 10),
            'minimum_period': (8, 10)}
    left, right = axes[plan.axis]
    measured = centers[right]-centers[left]
    if abs(measured-plan.interval_ps) > TIME_TOLERANCE_PS:
        raise ValueError('Measured clock interval differs from the trial')

    words, output = {}, None
    bounds = {}
    expected = {}
    failures = []
    voltage = corner_conditions(plan.point.corner)[0]
    supply = wave_columns(directory/'supply.dat', ['i(vsupply)'])
    energy = {}
    for index, (mode, address, word) in enumerate(plan.cycles()):
        rise = centers[2*index]
        next_rise = centers[2*(index+1)] if index+1 < len(schedule) else plan.end_ps-TIME_TOLERANCE_PS
        if mode == 'write':
            words[address] = word
        else:
            output = words[address]
        if index < 3:
            continue
        label = str(index+1)
        opening = rise + READBACK_OPEN_PS if mode == 'read' else rise
        expected[label] = output
        empty_read_window = (index == 4 and mode == 'read' and plan.axis == 'minimum_period'
                             and plan.interval_ps <= READBACK_OPEN_PS)
        if opening >= next_rise or empty_read_window:
            failures.append(f'{label}: frozen readback window has no duration')
        else:
            bounds[label] = {pin: wave.bounds(pin, opening, next_rise) for pin in pins}
            try:
                actual = settled_word(contract, bounds[label], f'cycle {label}')
            except UnsettledReadbackWord:
                if index == 3:
                    raise
                if index in (4, 5):
                    failures.append(f'{label}: stressed output did not settle or hold')
                else:
                    failures.append(
                        f'{label}: follow-up read at row {address} could not resolve expected word {output}')
            else:
                if actual != output:
                    if index == 3:
                        raise ValueError('Clock probe priming read returned the wrong word')
                    failures.append(f'{label}: expected word {output}, observed {actual}')
        if index in (4, 5):
            energy[label] = dict(
                mode=mode, value_fj=-1000*voltage*integral(supply.window('i(vsupply)', rise, next_rise)))
    if clipped:
        failures.append('Stressed clock misses its 20–80% swing')
    return not failures, dict(interval_ps=measured, readback=bounds, expected_words=expected,
                              clipped_clock_edges=clipped, failures=failures, energy_fj=energy)


def replay_target(contract, case):
    between = case.mode == 'between-grid'
    start = GRID.slews_ps[0]
    near, far = end_rows(contract)
    if case.pin == 'read':
        slew = GRID.slews_ps[-1]
        load = max_load_ff(contract)
        if between:
            followup = GRID.slews_ps.index(FOLLOWUP_CLOCK_PS)
            slew = (GRID.slews_ps[followup] + GRID.slews_ps[followup+1])/2
            load = (max(x for x in GRID.loads_ff if x < load) + load)/2
        return Case('read', case.corner, far, clock_ps=slew, data_ps=slew, load_ff=load,
                    word=checkerboards(contract)[-1])
    slew = (start + FOLLOWUP_CLOCK_PS)/2 if between else start
    pin = contract.port_bits[ports_by_role(contract)['write_data']['name']][0]
    return Case(case.pin.split('-')[0], case.corner, near, pin=pin, mode='write',
                direction='rise', clock_ps=slew, data_ps=slew)


def independent_deck(contract, plan):
    """Generalize the pilot's separate event list and SPICE .meas replay."""
    point = plan.point
    clock = contract.data['sample']['pin']
    roles = ports_by_role(contract)
    output = contract.port_bits[roles['read_data']['name']]
    nodes = {pin: '0' if pin == roles['primary_ground']['name'] else f'node{i}'
             for i, pin in enumerate(contract.terminals)}
    voltage, temperature, _ = corner_conditions(point.corner)
    period = point.period_ps
    trial = plan.constraint
    events = {clock: [], **{pin: [] for pin in vector(contract, ('idle-read', 0, 0))}}
    for index, access in enumerate(plan.cycles(), 1):
        rise = index*period
        stressed = trial and index == plan.probe_cycle
        slew = point.clock_slew_ps if not trial or stressed else FOLLOWUP_CLOCK_PS
        events[clock].extend(((rise, 1, slew), (rise+period/2, 0, FOLLOWUP_CLOCK_PS if trial else slew)))
        for pin, level in vector(contract, access).items():
            command = rise-period/4
            if stressed and pin == trial.pin:
                if trial.kind == 'setup':
                    events[pin].extend(((command, 1-level, FOLLOWUP_CLOCK_PS),
                                        (rise-trial.offset_ps, level, point.data_slew_ps)))
                else:
                    events[pin].extend(((command, level, FOLLOWUP_CLOCK_PS),
                                        (rise+trial.offset_ps, 1-level, point.data_slew_ps)))
            else:
                events[pin].append((command, level, FOLLOWUP_CLOCK_PS if trial else point.data_slew_ps))

    lines = ['Independent routed SRAM', '.include "circuit.cdl"',
             f'.lib "{MODEL_FILES[point.corner]}" {point.corner}', f'.temp {temperature}',
             f'Vpower {nodes[roles["primary_power"]["name"]]} 0 {voltage:g}',
             f'Xm {" ".join(nodes.values())} {contract.data["master"]}',
             f'.tran {point.max_step_ps:g}p {plan.end_ps:g}p 0 {point.max_step_ps:g}p',
             '.options measdgt=15']
    tracked = (clock, *output, *((trial.pin,) if trial else ()))
    lines.append('.save ' + ' '.join(f'v({nodes[pin]})' for pin in tracked))
    for i, (pin, edges) in enumerate(events.items()):
        lines.append(f'V{i} {nodes[pin]} 0 PWL(0 0')
        prior = 0
        for time_ps, level, slew in edges:
            if level == prior:
                continue
            half = slew / 1.2
            lines.append(f'+ {time_ps-half:.12f}p {prior*voltage:g} {time_ps+half:.12f}p {level*voltage:g}')
            prior = level
        lines.append(f'+ {plan.end_ps:g}p {prior*voltage:g})')
    for i, pin in enumerate(output):
        lines.append(f'C{i} {nodes[pin]} 0 {point.load_ff:g}f')

    for idx, (start, stop) in enumerate(replay_windows(plan).values()):
        for i, pin in enumerate(output):
            for op in ('min', 'max'):
                lines.append(f'.meas tran w{idx}_{op}{i} {op} v({nodes[pin]}) FROM={start:.12f}p TO={stop:.12f}p')
    if trial:
        before = (plan.probe_cycle-.25)*period
        edge = plan.direction
        lines += [f'.meas tran clock_cross WHEN v({nodes[clock]})={.5*voltage:g} RISE=1 TD={before:g}p',
                  f'.meas tran data_cross WHEN v({nodes[trial.pin]})={.5*voltage:g} {edge}=1 TD={before:g}p']
    else:
        target, neighbor = (word_bits(output, word) for word in (plan.after, plan.neighbor_data))
        for i, pin in enumerate(output):
            bit = target[pin]
            node = nodes[pin]
            edge = 'rise' if bit else 'fall'
            start, stop = (.2, .8) if bit else (.8, .2)
            rail = SETTLED_HIGH if bit else SETTLED_LOW
            clock_trigger = f'TRIG v({nodes[clock]}) VAL={.5*voltage:g} RISE=1 TD={4.75*period:g}p'
            lines += [f'.meas tran delay{i} {clock_trigger} TARG v({node}) '
                      f'VAL={.5*voltage:g} {edge}=1 TD={5*period:g}p',
                      f'.meas tran slew{i} TRIG v({node}) VAL={start*voltage:g} {edge}=1 TD={5*period:g}p '
                      f'TARG v({node}) VAL={stop*voltage:g} {edge}=1 TD={5*period:g}p',
                      f'.meas tran rail{i} {clock_trigger} TARG v({node}) VAL={rail*voltage:g} '
                      f'{edge}=1 TD={5*period:g}p']
            if neighbor[pin] != bit:
                edge = 'fall' if bit else 'rise'
                rail = SETTLED_LOW if bit else SETTLED_HIGH
                trigger = f'TRIG v({nodes[clock]}) VAL={.5*voltage:g} RISE=1 TD={5.75*period:g}p'
                lines.append(f'.meas tran adjacent{i} {trigger} '
                             f'TARG v({node}) VAL={rail*voltage:g} {edge}=1 TD={6*period:g}p')
                if contract.data['version'] != 1:
                    n_start, n_stop = (.2, .8) if neighbor[pin] else (.8, .2)
                    lines += [f'.meas tran ndelay{i} {trigger} '
                              f'TARG v({node}) VAL={.5*voltage:g} {edge}=1 TD={6*period:g}p',
                              f'.meas tran nslew{i} TRIG v({node}) VAL={n_start*voltage:g} {edge}=1 TD={6*period:g}p '
                              f'TARG v({node}) VAL={n_stop*voltage:g} {edge}=1 TD={6*period:g}p']
    return '\n'.join([*lines, '.end', ''])


def replay_windows(plan):
    period = plan.point.period_ps
    if plan.constraint:
        windows = {str(i): (i*period+READBACK_OPEN_PS, min((i+1)*period, plan.end_ps-TIME_TOLERANCE_PS))
                   for i in range(plan.probe_cycle-1, len(plan.cycles())+1)}
        windows['output_hold'] = (plan.probe_cycle*period, (plan.probe_cycle+1)*period)
        return windows
    return {**readback_windows(plan), 'output_hold': (3*period+READBACK_OPEN_PS, 5*period)}


def independent_evidence(work, contract, plan):
    voltage = corner_conditions(plan.point.corner)[0]
    output = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    log = (work/'spice.log').read_text()
    values = {key.lower(): float(value) for key, value in re.findall(r'(?m)^(\w+)\s+=\s+([-+\d.eE]+)', log)}

    def value(name):
        if name not in values or not math.isfinite(values[name]):
            raise ValueError(f'Missing independent SPICE measurement {name}')
        return values[name]

    measured = {label: {pin: [value(f'w{idx}_{op}{i}')/voltage for op in ('min', 'max')]
                        for i, pin in enumerate(output)}
                for idx, label in enumerate(replay_windows(plan))}
    hold = measured.pop('output_hold')
    if plan.constraint:
        signed = (value('clock_cross')-value('data_cross'))*1e12
        evidence = dict(readback=measured, output_hold=hold,
                        offset_ps=signed if plan.constraint.kind == 'setup' else -signed)
        return probe_verdict(contract, plan, evidence), evidence

    timing = {}
    target, neighbor = (word_bits(output, word) for word in (plan.after, plan.neighbor_data))
    for i, pin in enumerate(output):
        bit, adjacent = target[pin], neighbor[pin]
        timing[pin] = dict(edge='rise' if bit else 'fall', delay_ps=value(f'delay{i}')*1e12,
                           transition_ps=value(f'slew{i}')*1e12, rail_crossing_ps=value(f'rail{i}')*1e12,
                           neighbor_rail_crossing_ps=value(f'adjacent{i}')*1e12 if adjacent != bit else None)
        if contract.data['version'] != 1:
            toggles = adjacent != bit
            timing[pin].update(neighbor_edge=('rise' if adjacent else 'fall') if toggles else None,
                               neighbor_delay_ps=value(f'ndelay{i}')*1e12 if toggles else None,
                               neighbor_transition_ps=value(f'nslew{i}')*1e12 if toggles else None)
    evidence = dict(readback=measured, timing=timing)
    passed = validate_evidence(contract, plan, evidence)
    if settled_word(contract, hold, 'independent output hold') != plan.before:
        raise ValueError('Independent pre-read and write hold returned the wrong word')
    return passed, dict(evidence, output_hold=hold)


def compare_replay(contract, primary, replay):
    if primary['passed'] is not replay['passed']:
        raise CaseRefusal('Independent bracket verdict differs from the primary verdict')
    actual, reference = replay['evidence'], primary['evidence']
    for label, bounds in reference['readback'].items():
        if settled_word(contract, actual['readback'][label], label) != settled_word(contract, bounds, label):
            raise CaseRefusal(f'Independent readback differs in {label}')
    if 'offset_ps' in reference:
        if abs(actual['offset_ps']-reference['offset_ps']) >= TIME_TOLERANCE_PS:
            raise CaseRefusal('Independent signed offset differs by 0.05 ps or more')
        return
    for pin, values in reference['timing'].items():
        for quantity, primary_value in values.items():
            replay_value = actual['timing'][pin][quantity]
            differs = (replay_value != primary_value if not isinstance(primary_value, (int, float)) else
                       replay_value is None or abs(replay_value-primary_value) >= .5)
            if differs:
                raise CaseRefusal(f'Independent {pin} {quantity} differs by 0.5 ps or more')


def run_replay(store, case):
    primary_case = replay_target(store.contract, case)
    primary = store.primary_results.get(primary_case)
    if primary is None:
        primary = run_case(store, primary_case)
        store.primary_results[primary_case] = primary
    if case.pin == 'read':
        offset, identity = None, primary['piece']
    else:
        endpoint = case.pin.split('-')[1]
        offset, identity = primary[endpoint+'_ps'], primary[endpoint+'_piece']
    piece = store.observations[identity]
    independent = store.trial(primary_case, offset, independent=True)
    try:
        compare_replay(store.contract, piece, independent)
    except CaseRefusal as exc:
        raise CaseRefusal(str(exc), primary_piece=identity, replay_piece=independent['id']) from exc
    return dict(case=asdict(case), piece=independent['id'], evidence=independent['evidence'],
                primary_case=asdict(primary_case), primary=primary, primary_piece=identity,
                offset_ps=offset, passed=independent['passed'])


def plan_for(contract, case, offset=None):
    row, neighbor = case.row, case.row ^ 1
    words = contract.data['words']
    patterns = checkerboards(contract)
    mask = (1 << contract.data['bits_per_word']) - 1
    legacy = contract.data['version'] == 1
    point = replace(NOMINAL, corner=case.corner, clock_slew_ps=case.clock_ps, data_slew_ps=case.data_ps,
                    load_ff=case.load_ff,
                    period_ps=EXTENDED_PERIOD_PS if case.load_ff > max_load_ff(contract) else PERIOD_PS)
    if case.kind == 'read':
        if case.mode != '':
            if legacy or case.mode != 'bank':
                raise ValueError(f'Unknown read mode {case.mode!r}')
            neighbor = row ^ (words // 2)
        before = case.word ^ mask
        return Stimulus(point, row, neighbor, before, case.word, case.word if case.history else before)
    if case.kind == 'clock':
        return ClockProbe(point, row, neighbor, *patterns, patterns[0], axis=case.pin, pair=case.mode,
                          interval_ps=offset, history=case.history)
    if case.kind in ('capacitance', 'standby'):
        args = (point, row, neighbor, *patterns, patterns[0])
        options = dict(pin=case.pin, direction=case.direction, pattern=case.word)
        if legacy:
            return PowerProbe(*args, **options)
        return MemberPowerProbe(*args, **options, row_count=words)
    if case.kind not in ('setup', 'hold'):
        raise ValueError(f'Unknown measurement kind {case.kind}')
    roles = ports_by_role(contract)
    pins = [tuple(reversed(contract.port_bits[roles[name]['name']])) for name in ('write_data', 'word_address')]
    data_mask, addr_mask = (1 << names.index(case.pin) if case.pin in names else 0 for names in pins)
    sampled = int((case.direction == 'rise') == (case.kind == 'setup'))
    before = patterns[case.history]
    after = mask * case.history
    if data_mask:
        background = after if legacy else before
        before = (background & ~data_mask) | ((1 - sampled) * data_mask)
        after = before ^ data_mask
    alternate_word = sentinel = before ^ mask
    alternate = row ^ addr_mask
    prime_row = next(r for r in range(words) if r not in (row, neighbor, alternate))
    prime_word = next(w for w in range(mask + 1) if w not in (before, after, sentinel))
    if alternate not in (row, neighbor):
        # Give the physical neighbor its own word when the alternate is a third row.
        sentinel = prime_word
    args = (point, row, neighbor, before, after, sentinel, Constraint(case.kind, case.pin, offset),
            case.mode, case.direction, alternate, sampled, prime_row, prime_word, data_mask, addr_mask)
    if legacy:
        plan = WriteProbe(*args)
    else:
        plan = MemberWriteProbe(*args, alternate_word=alternate_word)
    if plan.expected(0) == plan.expected(1):
        raise ValueError('The port history cannot distinguish the two sampled levels')
    return plan


def probe_waves(contract, plan):
    clock = contract.data['sample']['pin']
    levels = dict.fromkeys((clock, *vector(contract, ('idle-read', 0, 0))), 0)
    waves = {pin: [(0., level)] for pin, level in levels.items()}

    def drive(pin, time_ps, bit, slew):
        if levels[pin] != bit:
            ramp = _ramp(time_ps, slew, bit)
            if ramp[0][0] <= waves[pin][-1][0]:
                raise ValueError(f'Overlapping ramps on {pin}')
            waves[pin].extend(ramp)
            levels[pin] = bit

    trial = plan.constraint
    period = plan.point.period_ps
    for index, op in enumerate(plan.cycles(), 1):
        center = index * period
        stressed = index == plan.probe_cycle
        for pin, bit in vector(contract, op).items():
            if stressed and pin == trial.pin:
                setup = trial.kind == 'setup'
                drive(pin, center - period / 4, 1 - bit if setup else bit, FOLLOWUP_CLOCK_PS)
                crossing = center + (-trial.offset_ps if setup else trial.offset_ps)
                drive(pin, crossing, bit if setup else 1 - bit, plan.point.data_slew_ps)
            else:
                drive(pin, center - period / 4, bit, FOLLOWUP_CLOCK_PS)
        drive(clock, center, 1, plan.point.clock_slew_ps if stressed else FOLLOWUP_CLOCK_PS)
        drive(clock, center + period / 2, 0, FOLLOWUP_CLOCK_PS)
    return {pin: [*points, (plan.end_ps, levels[pin])] for pin, points in waves.items()}


def deck_for(contract, plan, *, terminal_points=True):
    if isinstance(plan, ClockProbe):
        return clock_deck(contract, plan, terminal_points=terminal_points)
    if isinstance(plan, PowerProbe):
        return power_deck(contract, plan, terminal_points=terminal_points)
    model = MODEL_FILES[plan.point.corner]
    if isinstance(plan, WriteProbe):
        # Reuse the pilot device, model, load, terminal ordering and simulator
        # controls. Only the public sources, probes and duration depend on the operation.
        template = deck_template(contract, plan)
        prefix, rest = template.split('Vinput0 ', 1)
        _, tail = rest.split('Cload0 ', 1)
        loads, _ = tail.split('.tran ', 1)
        nodes = _spice_nodes(contract)
        vdd = corner_conditions(plan.point.corner)[0]
        sources = []
        for index, (pin, points) in enumerate(probe_waves(contract, plan).items()):
            sources.append(f'Vinput{index} {nodes[pin]} 0 PWL(')
            if not terminal_points:
                points = without_terminal_point(points, plan.end_ps)
            sources.extend(f'+ {t:.15g}p {level * vdd:.15g}' for t, level in points)
            sources.append('+ )')
        probes = ' '.join(f'v({nodes[pin]})' for pin in observed_pins(contract, plan))
        controls = template[template.index('.control\n'):]
        controls = re.sub(r'(?m)^(save|wrdata waveform\.dat) .*$', rf'\1 {probes}', controls)
        step = plan.point.max_step_ps
        deck = (prefix + '\n'.join(sources) + '\nCload0 ' + loads
                + f'.tran {step:g}p {plan.end_ps:g}p 0 {step:g}p\n' + controls)
    else:
        deck = spice_deck(contract, plan, model_file=model)
    # Preserve the supply current for access energy without changing the public
    # voltage waveform columns consumed by the pilot.
    deck = re.sub(r'(?m)^save (.*)$', r'save \1 i(vsupply)', deck)
    return deck.replace('\nquit\n', '\nwrdata supply.dat i(vsupply)\nquit\n')


class UnsettledReadbackWord(ValueError):
    """A valid readback window in which an output missed both rail limits."""


def settled_word(contract, values, label):
    word = 0
    unsettled = None
    pins = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    for bit, pin in enumerate(reversed(pins)):
        if pin not in values:
            raise ValueError(f'{label}: missing readback pin {pin}')
        lo, hi = values[pin]
        if not math.isfinite(lo) or not math.isfinite(hi) or lo > hi:
            raise ValueError(f'{label}: invalid readback bounds')
        if lo >= SETTLED_HIGH:
            word |= 1 << bit
        elif hi > SETTLED_LOW and unsettled is None:
            unsettled = pin
    if unsettled is not None:
        raise UnsettledReadbackWord(f'{label}: unsettled output {unsettled}')
    return word


def probe_evidence(contract, plan, wave):
    cycle, period = plan.probe_cycle, plan.point.period_ps
    clock = contract.data['sample']['pin']
    center = cycle * period
    trial = plan.constraint
    signed = -trial.offset_ps if trial.kind == 'setup' else trial.offset_ps
    expected_cross = center + signed
    radius = plan.point.data_slew_ps / 1.2 + 1
    crossing, slew = wave.edge(trial.pin, plan.direction == 'rise', expected_cross - radius, expected_cross + radius)
    clk, clk_slew = wave.edge(clock, True, center - period / 4, center + period / 4)
    offset = clk - crossing if trial.kind == 'setup' else crossing - clk
    if (abs(offset - trial.offset_ps) > TIME_TOLERANCE_PS or
            abs(slew - plan.point.data_slew_ps) > TIME_TOLERANCE_PS or
            abs(clk_slew - plan.point.clock_slew_ps) > TIME_TOLERANCE_PS):
        raise ValueError('Measured constrained edge differs from the trial')
    pins = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    bounds = {}
    edges = {}
    for index in range(cycle - 1, len(plan.cycles()) + 1):
        t = index * period
        edge, measured = wave.edge(clock, True, t - period / 4, t + period / 4)
        if index != cycle and abs(measured - FOLLOWUP_CLOCK_PS) > TIME_TOLERANCE_PS:
            raise ValueError(f'Readback clock differs from {FOLLOWUP_CLOCK_PS:g} ps')
        edges[index] = edge
    for index, edge in edges.items():
        stop = edges.get(index + 1, plan.end_ps - TIME_TOLERANCE_PS)
        bounds[str(index)] = {pin: wave.bounds(pin, edge + READBACK_OPEN_PS, stop) for pin in pins}
    stop = edges[cycle + 1]
    hold = {pin: wave.bounds(pin, clk, stop) for pin in pins}
    return dict(offset_ps=offset, readback=bounds, output_hold=hold)


def _verify_probe_offset(plan, evidence):
    offset = evidence.get('offset_ps')
    if (type(offset) not in (int, float) or not math.isfinite(offset)
            or abs(offset - plan.constraint.offset_ps) > TIME_TOLERANCE_PS):
        raise ValueError('Measured offset differs from trial')


def probe_verdict(contract, plan, evidence):
    cycle = plan.probe_cycle
    windows = evidence.get('readback', {})
    indices = range(cycle - 1, len(plan.cycles()) + 1)
    if set(windows) != {str(i) for i in indices}:
        raise ValueError('Missing readback window')
    prime = settled_word(contract, windows[str(cycle - 1)], f'cycle {cycle - 1}')
    probe_error = None
    try:
        probe_word = settled_word(contract, windows[str(cycle)], f'cycle {cycle}')
    except UnsettledReadbackWord as exc:
        probe_error = exc
        probe_word = None
    try:
        followup = [settled_word(contract, windows[str(i)], f'cycle {i}')
                    for i in range(cycle + 1, indices.stop)]
    except Exception:
        # A saved refusal records the first decoding error in cycle order.
        if probe_error is not None:
            raise probe_error from None
        raise

    words = [prime, probe_word, *followup]
    if probe_error is None:
        for level in (plan.sampled, 1 - plan.sampled):
            if words == plan.expected(level):
                if plan.operation(level)[0] != 'read':
                    if settled_word(contract, evidence['output_hold'], 'output hold') != plan.prime_word:
                        raise ValueError('Output changed during a write or idle edge')
                _verify_probe_offset(plan, evidence)
                return level == plan.sampled

    non_writing = plan.operation(0)[0] != 'write' and plan.operation(1)[0] != 'write'
    if non_writing:
        expected0, expected1 = plan.expected(0), plan.expected(1)
        if prime == expected0[0] == expected1[0] and followup == expected0[2:] == expected1[2:]:
            _verify_probe_offset(plan, evidence)
            return False
    if probe_error is not None:
        raise probe_error
    raise ValueError(f'Wrong target, neighbor or sentinel readback: {words}')


def extended_read(contract, plan, wave):
    period = plan.point.period_ps
    clock, *pins = observed_pins(contract, plan)
    t5, _ = wave.edge(clock, True, 4.75 * period, 5.25 * period)
    t6, _ = wave.edge(clock, True, 5.75 * period, 6.25 * period)
    end = plan.end_ps - TIME_TOLERANCE_PS
    following = contract.data['version'] != 1
    # The extended cycle has no receiver deadline. Follow each measured rail
    # crossing to the next edge. An unchanged neighbor bit must hold throughout.
    readback = {'pre_read_and_write_hold': {pin: wave.bounds(pin, 4*period, t5) for pin in pins},
                'readback': {}, 'neighbor_readback': {}}
    timing = {}
    for pin, bit in word_bits(pins, plan.after).items():
        crossing, slew = wave.edge(pin, bool(bit), t5, t6)
        rail = SETTLED_HIGH if bit else SETTLED_LOW
        settled = wave.crossing(pin, rail, bool(bit), t5, t6)
        first_settled = wave.times[bisect_right(wave.times, settled)]
        readback['readback'][pin] = wave.bounds(pin, first_settled, t6)
        neighbor = word_bits(pins, plan.neighbor_data)[pin]
        adjacent = None
        n_edge = n_delay = n_slew = None
        first_settled = t6
        if neighbor != bit:
            hit = wave.crossing(pin, SETTLED_HIGH if neighbor else SETTLED_LOW, bool(neighbor), t6, end)
            if following:
                n_cross, n_slew = wave.edge(pin, bool(neighbor), t6, end)
                if not t6 < n_cross < hit < end:
                    raise ValueError('Invalid extended-cycle following-read propagation timing')
                n_edge = 'rise' if neighbor else 'fall'
                n_delay = n_cross - t6
            adjacent = hit - t6
            first_settled = wave.times[bisect_right(wave.times, hit)]
        readback['neighbor_readback'][pin] = wave.bounds(pin, first_settled, end)
        timing[pin] = dict(edge='rise' if bit else 'fall', delay_ps=crossing-t5, transition_ps=slew,
                           rail_crossing_ps=settled-t5, neighbor_rail_crossing_ps=adjacent)
        if following:
            timing[pin].update(neighbor_edge=n_edge, neighbor_delay_ps=n_delay, neighbor_transition_ps=n_slew)
        if not t5 < crossing < settled < t6:
            raise ValueError('Invalid extended-cycle propagation timing')
    for label, word in zip(readback, (plan.before, plan.after, plan.neighbor_data), strict=True):
        if settled_word(contract, readback[label], label) != word:
            raise ValueError(f'{label}: wrong extended-cycle readback')
    return dict(timing=timing, readback=readback, beyond_maximum_load=True, read_cycle_ps=period)


def access_energy(path, plan):
    period = plan.point.period_ps
    cycles = {'probe': plan.probe_cycle} if isinstance(plan, WriteProbe) else {'write': 4, 'read': 5}
    with path.open() as stream:
        if stream.readline().lower().split() != ['time', 'i(vsupply)']:
            raise ValueError('Missing supply current')
        pairs = [tuple(map(float, line.split())) for line in stream]
    times, amps = zip(*pairs, strict=True)
    current = Waveform((t * 1e12 for t in times), {'supply': amps})
    voltage = corner_conditions(plan.point.corner)[0]
    energy = {}
    for label, cycle in cycles.items():
        samples = current.window('supply', cycle * period, (cycle + 1) * period)
        # A enters the positive source terminal. V * A * ps * 1000 gives fJ.
        energy[label] = -1000 * voltage * math.fsum((b-a)*(i+j)/2 for (a,i),(b,j) in zip(samples, samples[1:]))
    return energy


def measure(directory, contract, plan):
    if isinstance(plan, PowerProbe):
        return True, power_evidence(directory, contract, plan)
    wave = Waveform.read(directory / 'waveform.dat', contract, plan)
    if isinstance(plan, ClockProbe):
        return clock_evidence(directory, contract, plan, wave)
    if isinstance(plan, WriteProbe):
        evidence = probe_evidence(contract, plan, wave)
        passed = probe_verdict(contract, plan, evidence)
    elif plan.point.load_ff > max_load_ff(contract):
        evidence = extended_read(contract, plan, wave)
        passed = True
    else:
        evidence = capture_evidence(contract, plan, wave)
        passed = validate_evidence(contract, plan, evidence)
        period = plan.point.period_ps
        clock, *pins = observed_pins(contract, plan)
        launch, _ = wave.edge(clock, True, 2.75*period, 3.25*period)
        next_read, _ = wave.edge(clock, True, 4.75*period, 5.25*period)
        bounds = {pin: wave.bounds(pin, launch + READBACK_OPEN_PS, next_read) for pin in pins}
        if settled_word(contract, bounds, 'pre-read and write hold') != plan.before:
            output = ports_by_role(contract)['read_data']['name']
            raise ValueError(f'{output} changed before the target read')
        evidence['output_hold'] = bounds
        evidence['beyond_maximum_load'] = False
    evidence['energy_fj'] = access_energy(directory / 'supply.dat', plan)
    return passed, evidence


def handoff(directory, result, contract, work):
    from checks.mixed.check import ngspice_version
    from checks.sram.core.bench import coverage
    from checks.sram.pilot import check as pilot

    if (pilot.NOMINAL, pilot.FULL_SEARCH_PS, pilot.MODEL_FILES) != (NOMINAL, FULL_SEARCH_PS, MODEL_FILES):
        raise ValueError('Pilot changed a frozen SRAM characterization point')
    if result.get('status') != 'pass':
        raise ValueError('Routed-core qualification did not pass')
    data = result['measurements']
    member = contract.data['version'] != 1
    numbered = directory/'timing-nominal-rc.json'
    if (directory/'rc-numbering.json').is_file():
        recovered = frozen_networks(read_json(directory/'nominal-rc.json'), read_json(directory/'rc-numbering.json'))
        if canonical(read_json(numbered)) != canonical(recovered):
            raise ValueError('Stored RC network differs from the verified extraction')
    exports = data['export_sha256']
    for name in ('stimulus.json', *(corner+'-trace.json' for corner in CORNERS)):
        if digest((directory/name).read_bytes()) != exports.get(name):
            raise ValueError(f'Stale routed-core trace digest for {name}')
    for corner in CORNERS:
        rows = read_json(directory / (corner + '-trace.json'))
        summary = data['corner_traces'][corner]
        vdd, temp, _ = corner_conditions(corner)
        if (len(rows) != summary['cycles'] or any(r['errors'] for r in rows)
                or sum(row['mode'] == 'read' for row in rows) != summary['reads']
                or (summary['vdd'], summary['temperature_c']) != (vdd, temp)):
            raise ValueError(f'Invalid {corner} routed-core trace')
        if member:
            coverage(rows, contract.data['words'], contract.data['bits_per_word'], extended=True)
        else:
            coverage(rows)
    version = ngspice_version(work)
    if version != result['tool_versions']['ngspice']:
        raise ValueError('Core and timing simulator versions differ')
    numbering = None
    if member:
        numbering = canonical(qualified_numbering(directory, (directory/'loaded.spice').read_bytes(), contract))
    inputs = qualified_inputs(directory, contract, data, required_corners=CORNERS, numbering=numbering,
                              model=(ROOT/'models/lib'/MODEL_FILES['tt']).read_bytes(),
                              grid=json.dumps(asdict(GRID), sort_keys=True).encode('ascii'),
                              tool=tool_identity(version))
    other = replace(inputs, model=(ROOT/'models/lib'/MODEL_FILES['ss']).read_bytes())
    return {'tt': inputs, 'ss': other, 'ff': other}


def freeze(contract, inputs, shards):
    return dict(contract=contract.sha256,
                inputs={corner: {k: digest(v) for k, v in vars(item).items()} for corner, item in inputs.items()},
                inventory={name: digest(canonical([asdict(c) for c in cases])) for name, cases in shards.items()})


def node_order(network):
    """Order anonymous wire nodes using ports, attached C and weighted neighbors.

    The final native-ID tie break can only succeed if the entire renumbered
    graph reproduces the frozen network digest exactly.
    """
    terminals = defaultdict(list)
    for name, node in network['ports'].items():
        terminals[node].append(name)
    caps = dict(network['caps_ff'])
    adjacent = defaultdict(list)
    for a, b, resistance in network['edges']:
        adjacent[a].append((b, resistance))
        adjacent[b].append((a, resistance))
    nodes = sorted(set(terminals) | set(caps) | set(adjacent))

    def colors(signatures):
        rank = {sig: i for i, sig in enumerate(sorted(set(signatures.values())))}
        return {n: rank[sig] for n, sig in signatures.items()}

    color = colors({n: (tuple(sorted(terminals[n])), caps.get(n, 0)) for n in nodes})
    while True:
        signatures = {n: (color[n], tuple(sorted((r, color[other]) for other, r in adjacent[n])))
                      for n in nodes}
        refined = colors(signatures)
        if refined == color:
            return sorted(nodes, key=lambda n: (color[n], n))
        color = refined


def freeze_numbering(networks):
    return dict(nominal_sha256=digest(canonical(networks)),
                nodes={name: node_order(net) for name, net in networks.items()})


def qualified_numbering(core, circuit_bytes, contract=None):
    from generators.sram.core.layout import Core
    from generators.sram.core.loads import Circuit

    path = core/'timing-nominal-rc.json'
    networks = read_json(path if path.is_file() else core/'nominal-rc.json')
    spice, aliases = Circuit(Core(contract)).loaded(networks)
    if spice.encode('ascii') != circuit_bytes or aliases != read_json(core/'port-nodes.json'):
        raise ValueError('Numbering source differs from the qualified loaded circuit')
    return freeze_numbering(networks)


def frozen_networks(networks, numbering):
    """Restore frozen labels and require an exact match for the graph and numbering map."""
    verified = freeze_numbering(networks)
    if verified['nominal_sha256'] != numbering['nominal_sha256']:
        if networks.keys() != numbering['nodes'].keys():
            raise ValueError('Stale routed-core RC net inventory')
        result = {}
        for name, net in networks.items():
            ordered = verified['nodes'][name]
            labels = numbering['nodes'][name]
            if (len(ordered) != len(labels) or len(set(labels)) != len(labels)
                    or any(type(n) is not int for n in labels)):
                raise ValueError(f'Stale routed-core RC node inventory in {name}')
            ids = dict(zip(ordered, labels, strict=True))
            edges = [[min(ids[a], ids[b]), max(ids[a], ids[b]), r] for a, b, r in net['edges']]
            result[name] = dict(net, edges=sorted(edges), ports={p: ids[n] for p, n in net['ports'].items()},
                                caps_ff=sorted([ids[n], c] for n, c in net['caps_ff']))
        verified = freeze_numbering(result)
        if verified['nominal_sha256'] != numbering['nominal_sha256']:
            raise ValueError('Stale routed-core RC network after restoring frozen node labels')
        networks = result
    if canonical(verified) != canonical(numbering):
        raise ValueError('Stale routed-core RC numbering map')
    return networks


def produce_core(directory, numbering, master=None):
    from checks.sram.core import check
    binary = digest(Path(executable('ngspice')).read_bytes())
    extract = check.extract_loads

    def extract_numbered(work, name, request):
        raw = extract(work, name, request)
        if name != 'nominal':
            return raw
        numbered = frozen_networks(raw, numbering)
        atomic_json(work/'timing-nominal-rc.json', numbered)
        return numbered

    # Only this isolated producer uses the wrapper. Core DRC, LVS, numerical
    # qualification and every corner trace run on the resulting exact handoff.
    check.extract_loads = extract_numbered
    try:
        result = check.run(directory) if master is None else check.run(directory, master=master)
    finally:
        check.extract_loads = extract
    atomic_json(directory/'qualification-result.json', dict(result, status='pass', ngspice_binary_sha256=binary))


def qualify(out, contract, numbering):
    base = out / 'qualifications'
    base.mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='core-', dir=base))
    atomic_json(directory/'rc-numbering.json', numbering)
    producer = ('import sys; from pathlib import Path; '
                'from generators.sram.timing.sweep import produce_core,read_json; '
                'work=Path(sys.argv[1]); produce_core(work, read_json(work/"rc-numbering.json"), *sys.argv[2:])')
    member = [contract.data['master']] if contract.data['version'] != 1 else []
    with (directory / 'qualification.log').open('w') as log:
        subprocess.run([sys.executable, '-B', '-c', producer, str(directory), *member], cwd=ROOT, stdout=log,
                       stderr=subprocess.STDOUT, check=True)
    return directory, handoff(directory, read_json(directory / 'qualification-result.json'), contract, directory)


def qualification_paths(shard):
    return sorted(path for path in (shard/'qualifications').glob('*/qualification-result.json')
                  if not (path.parent/'launch-refusal.json').is_file())


def qualify_launch(out, contract, shards, numbering, expected):
    qualification, inputs = qualify(out, contract, numbering)
    frozen = freeze(contract, inputs, shards)
    if digest(canonical(frozen)) != expected:
        atomic_json(qualification/'launch-refusal.json', dict(expected=expected, actual=frozen))
        raise ValueError('Worker handoff or inventory differs from the frozen launch')
    binary = require_binary_sha256(read_json(qualification/'qualification-result.json').get('ngspice_binary_sha256'))
    return frozen, inputs, binary


class SliceComplete(Exception):
    """The invocation has reached its new-launch limit."""


class MissingPiece(ValueError):
    """The next deterministic search probe or its case receipt is absent."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class CaseRefusal(ValueError):
    """An executed experiment could not establish a usable measurement."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class ProbeInterrupted(RuntimeError):
    """A simulator interruption stopped the shard with the probe still pending."""


def simulation_errors(log):
    return [line.strip() for line in log.read_text().splitlines() if SIMULATION_ERROR.match(line.lstrip())]


def verify_saved_simulation(directory, case):
    trial = f'{case.label} trial {directory.name}'
    try:
        resources = read_json(directory/'resources.json')
        status = resources['exit_status']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f'{trial}: cannot read ngspice exit status from resources.json: {exc}') from exc
    if resources.get('outcome', 'exit') != 'exit':
        raise ValueError(f'{trial}: ngspice {resources["outcome"]} in resources.json')
    if type(status) is not int or status != 0:
        raise ValueError(f'{trial}: expected ngspice exit status 0, found {status!r}')
    try:
        errors = simulation_errors(directory/'spice.log')
    except (OSError, UnicodeError) as exc:
        raise ValueError(f'{trial}: cannot read saved spice.log: {exc}') from exc
    if errors:
        raise ValueError(f'{trial}: ngspice diagnostic in spice.log: {errors[0]}')


def simulate(*args, **kwargs):
    from checks.mixed.check import simulate as run_simulation
    return run_simulation(*args, **kwargs)


def ngspice(directory, name, *, timeout, mode='sweep', case=None, omp_thread_limit=None):
    log = directory/'spice.log'
    options = {} if omp_thread_limit is None else {'omp_thread_limit': omp_thread_limit}
    simulate([executable('ngspice'), '-n', '-b', name], directory, log,
             timeout=timeout, mode=mode, case=case, **options)
    if simulation_errors(log):
        raise AssertionError(f'Failed ngspice transient in {directory.name}')


def _launch_probe(launcher, directory, timeout, case, independent):
    # The pilot supplies a timeout-only launcher with its own child thread limit.
    if launcher is not ngspice:
        launcher(directory, 'bench.cir', timeout=timeout)
        return
    mode = 'sweep-independent' if independent else 'sweep-primary'
    thread_limit = REPLAY_OMP_THREAD_LIMIT if independent else None
    launcher(directory, 'bench.cir', timeout=timeout, mode=mode, case=case, omp_thread_limit=thread_limit)


def terminal_abort(directory, contract, plan):
    """Require a stop-time timestep diagnostic and all saved traces at the stop."""
    try:
        errors = simulation_errors(directory/'spice.log')
        if len(errors) != 2 or errors[1] != 'run simulation(s) aborted':
            return False
        match = TERMINAL_TIMESTEP.fullmatch(errors[0])
        if not match:
            return False
        resources = read_json(directory/'resources.json')
        if resources.get('exit_status') != 0 or resources.get('outcome', 'exit') != 'exit':
            return False
        times = [float(match[1])*1e12]
        if isinstance(plan, PowerProbe):
            signals = power_signals(contract, plan, power_waves(contract, plan))
            times.append(wave_columns(directory/'waveform.dat', signals).times[-1])
        else:
            times.append(Waveform.read(directory/'waveform.dat', contract, plan).times[-1])
            times.append(wave_columns(directory/'supply.dat', ['i(vsupply)']).times[-1])
        return all(math.isclose(time_ps, plan.end_ps, rel_tol=1e-12) for time_ps in times)
    except (OSError, ValueError):
        return False


def probe_plan(contract, case, offset, independent=False):
    plan = plan_for(contract, case, offset)
    if independent:
        plan = replace(plan, point=replace(plan.point, max_step_ps=.1))
        return plan, independent_deck(contract, plan), independent_evidence
    return plan, deck_for(contract, plan), measure


def padded_stop(plan):
    return plan.end_ps + plan.point.max_step_ps / 2


def retry_decks(contract, plan, ordinary, independent):
    """Render another deck only when its predecessor has a verified terminal abort."""
    repairable = not independent and isinstance(plan, (ClockProbe, WriteProbe, PowerProbe))
    yield ordinary, repairable
    if repairable:
        clock = isinstance(plan, ClockProbe)
        yield deck_for(contract, plan, terminal_points=False), clock
        if clock:
            yield clock_deck(contract, plan, terminal_points=False, stop_ps=padded_stop(plan)), False


def measure_padded_clock(directory, contract, plan):
    stop = padded_stop(plan)
    wave = Waveform.read(directory/'waveform.dat', contract, plan)
    supply = wave_columns(directory/'supply.dat', ['i(vsupply)'])
    resources = read_json(directory/'resources.json')
    if (simulation_errors(directory/'spice.log') or resources['exit_status'] != 0
            or resources.get('outcome', 'exit') != 'exit'
            or not all(math.isclose(w.times[-1], stop, rel_tol=1e-12) for w in (wave, supply))):
        raise ValueError('Incomplete padded clock transient')
    return clock_evidence(directory, contract, plan, wave)


def probe_key(contract, inputs, case, offset, independent=False):
    plan, deck, _ = probe_plan(contract, case, offset, independent)
    return piece_key(contract, plan, inputs[case.corner], deck)


class Store:
    def __init__(self, out, contract, inputs, limit=None, *, binary=None, collecting=False, legacy=False):
        self.root = out
        self.contract = contract
        self.inputs = inputs
        self.limit = limit
        self.collecting = collecting
        self.binary = None if collecting else require_binary_sha256(binary)
        self.legacy = legacy
        self.current_case = None  # The shard case may wrap this probe in a replay.
        self.launched = self.reused = 0
        self.verified_ids = set()
        self.verified_refusals = set()
        self.verified_terminal_aborts = set()
        self.verified_clock_retries = set()
        self.binaries = set()
        self.observations = {}
        self.primary_results = {}

    def check_files(self, path, key, plan, deck, case):
        inp = self.inputs[case.corner]
        if (path/'bench.cir').read_bytes() != deck.encode('ascii') or read_json(path/'stimulus.json') != asdict(plan):
            raise ValueError(f'Stale deck or stimulus for {case.label}')
        if ((path/'circuit.cdl').read_bytes() != inp.circuit
                or (path/MODEL_FILES[case.corner]).read_bytes() != inp.model):
            raise ValueError(f'Stale saved circuit or model for {case.label}')
        record = read_json(path/('piece.json' if path.parent.name == 'pieces' else 'refusal.json'))
        if record.get('key') != key:
            raise ValueError(f'Stale handoff for {case.label}')
        return record

    def reject_saved(self, path, key, plan, deck, case, read, prior_trials):
        record = self.check_files(path, key, plan, deck, case)
        identity = path.name
        binary = verify_probe_refusal(path, case, record)
        if record.get('stage') == 'measurement':
            try:
                read(path, self.contract, plan)
            except (ValueError, OSError) as exc:
                if refusal_error(exc) != record.get('error'):
                    raise ValueError(f'Changed refusal verdict for {case.label}') from exc
            else:
                raise ValueError(f'Refused probe now yields a measurement for {case.label}')
        elif record.get('stage') != 'simulation':
            raise ValueError(f'Unknown refusal stage for {case.label}')
        elif not self.collecting and legacy_launch_error(record):
            archive_launch_refusal(self.root, self.contract, path, case, record, prior_trials,
                                   self.current_case or case)
            return
        self.verified_refusals.add(identity)
        self.binaries.add(binary)
        raise CaseRefusal(record['error'], refused_piece=identity)

    def trial(self, case, offset=None, *, independent=False, prior_trials=None):
        plan, deck, read = probe_plan(self.contract, case, offset, independent)
        inp = self.inputs[case.corner]
        pieces = self.root / 'pieces'
        original_abort = None
        for repair, (deck, can_retry) in enumerate(retry_decks(self.contract, plan, deck, independent)):
            key = piece_key(self.contract, plan, inp, deck)
            identity = digest(canonical(key))
            aborted = self.root/'terminal-aborts'/identity
            if not aborted.exists():
                break
            if not can_retry or (pieces/identity).exists() or (self.root/'refusals'/identity).exists():
                raise ValueError(f'Conflicting terminal abort evidence for {identity}')
            binary = verify_terminal_bundle(aborted, self.contract, case, plan, deck, key)
            if original_abort is None:
                original_abort = aborted
            else:
                verify_clock_retry(self.root, original_abort, aborted, case, prior_trials)
                self.verified_clock_retries.add(identity)
            self.binaries.add(binary)
            self.verified_terminal_aborts.add(identity)
        if repair == 2:
            read = measure_padded_clock
        target = pieces / identity
        refused = self.root / 'refusals' / identity
        if target.exists() and refused.exists():
            raise ValueError(f'Probe has both a measurement and a refusal: {identity}')
        if refused.exists():
            self.reject_saved(refused, key, plan, deck, case, read, prior_trials)
        if target.exists():
            verify_saved_simulation(target, case)
            if identity in self.observations:
                return self.observations[identity]
            stored = self.check_files(target, key, plan, deck, case)
            if stored.get('evidence_sha256') != digest(canonical(stored.get('evidence'))):
                raise ValueError(f'Corrupted sample values for {case.label}')
            binary = None if self.legacy else require_binary_sha256(stored.get('ngspice_binary_sha256'))
            passed, evidence = read(target, self.contract, plan)
            expected = receipt(key, passed, evidence, binary)
            if canonical(stored) != canonical(expected):
                raise ValueError(f'Saved verdict or sample differs from waveform for {case.label}')
            if binary is not None:
                self.binaries.add(binary)
            self.verified_ids.add(identity)
            self.observations[identity] = stored
            self.reused += 1
            return stored
        if self.collecting:
            raise MissingPiece(f'{case.label}: missing piece {identity} (offset {offset})',
                               next_piece=identity, offset_ps=offset)
        if self.limit is not None and self.launched >= self.limit:
            raise SliceComplete
        from checks.common import write_json
        from checks.mixed.check import SimulationSignal, SimulationTimeout

        pieces.mkdir(exist_ok=True)
        timeout = REPLAY_TIMEOUT_S if independent else NGSPICE_TIMEOUT_S
        for attempt in range(1, PROBE_ATTEMPTS + 1):
            work = Path(tempfile.mkdtemp(prefix='.probe-', dir=pieces))
            (work/'bench.cir').write_text(deck, encoding='ascii')
            write_json(work/'stimulus.json', asdict(plan))
            (work/'circuit.cdl').write_bytes(inp.circuit)
            (work/MODEL_FILES[case.corner]).write_bytes(inp.model)
            self.launched += 1
            stage = 'simulation'
            try:
                _launch_probe(ngspice, work, attempt * timeout, case.label, independent)
                stage = 'measurement'
                passed, evidence = read(work, self.contract, plan)
            except (ValueError, OSError, RuntimeError, AssertionError) as exc:
                if stage == 'simulation' and isinstance(exc, (SimulationTimeout, SimulationSignal)):
                    message = f'{case.label} offset {offset} probe {identity}, attempt {attempt}: {exc}'
                    if attempt == PROBE_ATTEMPTS or (self.limit is not None and self.launched >= self.limit):
                        raise ProbeInterrupted(f'{message}. Requeue the shard to resume this probe.') from exc
                    print(f'{message}. Retrying with a {(attempt + 1) * timeout} s limit.', file=sys.stderr, flush=True)
                    continue
                if stage == 'simulation' and isinstance(exc, OSError):
                    raise
                if stage == 'measurement' and isinstance(exc, (RuntimeError, AssertionError)):
                    raise
                error = refusal_error(exc)
                refusal = dict(key=key, id=identity, case=asdict(case), passed=False, error=error, stage=stage,
                               ngspice_binary_sha256=self.binary, files=probe_files(work))
                if (not independent and case.kind == 'read' and case.load_ff <= max_load_ff(self.contract)
                        and (work/'waveform.dat').is_file()):
                    try:
                        from checks.sram.pilot.check import refused_read

                        wave = Waveform.read(work/'waveform.dat', self.contract, plan)
                        refusal['observations'] = refused_read(self.contract, plan, wave, exc)
                    except ValueError as diagnostic:
                        refusal['diagnostic_error'] = str(diagnostic)
                atomic_json(work/'refusal.json', refusal)
                if (can_retry and stage == 'simulation' and isinstance(exc, AssertionError)
                        and terminal_abort(work, self.contract, plan)):
                    aborted.parent.mkdir(exist_ok=True)
                    if original_abort is None:
                        work.rename(aborted)
                        detail = 'without final PWL points'
                    else:
                        # Publish the refusal first. Requeue can finish an interrupted archive.
                        refused.parent.mkdir(exist_ok=True)
                        work.rename(refused)
                        verify_terminal_bundle(refused, self.contract, case, plan, deck, key)
                        archive_clock_retry(self.root, original_abort, refused, None)
                        detail = 'with an extra half-step at the stop'
                    print(f'{case.label} {offset}: retrying the terminal timestep abort {detail}', flush=True)
                    return self.trial(case, offset, independent=independent, prior_trials=prior_trials)
                refused.parent.mkdir(exist_ok=True)
                work.rename(refused)
                raise CaseRefusal(error, refused_piece=identity) from exc
            piece = receipt(key, passed, evidence, self.binary)
            atomic_json(work/'piece.json', piece)
            work.rename(target)
            self.observations[identity] = piece
            print(f'{case.label} {offset} {identity} {"pass" if passed else "fail"}', flush=True)
            return piece


def refusal_error(exc):
    if isinstance(exc, OSError) and exc.filename:
        return f'{exc.strerror or type(exc).__name__}: {Path(exc.filename).name}'
    return str(exc)


def probe_files(path):
    return {p.name: digest(p.read_bytes()) for p in path.iterdir() if p.is_file() and p.name != 'refusal.json'}


def verify_probe_refusal(path, case, record):
    identity = path.name
    if (record.get('files') != probe_files(path) or record.get('case') != asdict(case)
            or record.get('id') != identity or digest(canonical(record.get('key'))) != identity
            or record.get('passed') is not False):
        raise ValueError(f'Corrupted refused probe {identity}')
    return require_binary_sha256(record.get('ngspice_binary_sha256'))


def legacy_launch_error(record):
    error = record.get('error')
    if 'resources.json' in record['files'] or not isinstance(error, str):
        return False
    reason, _, command = error.partition(': ')
    errors = (errno.ENOENT, errno.EACCES, errno.ENOEXEC, errno.ENOTDIR, errno.ELOOP, errno.ETXTBSY)
    return (reason in {os.strerror(code) for code in errors}
            and command not in ('', '.', '..') and '/' not in command and '\0' not in command)


def archive_launch_refusal(out, contract, probe, case, record, prior_trials, current_case):
    # A failed exec left only the prepared inputs and the empty log opened
    # before Popen. The caller has already verified all input bytes and hashes.
    names = {'bench.cir', 'stimulus.json', 'circuit.cdl', MODEL_FILES[case.corner], 'spice.log'}
    entries = list(probe.iterdir())
    if (set(record['files']) != names or record['files']['spice.log'] != digest(b'')
            or {path.name for path in entries} != names | {'refusal.json'}
            or any(path.is_symlink() or not path.is_file() for path in entries)
            or set(record) != {'key', 'id', 'case', 'passed', 'error', 'stage', 'ngspice_binary_sha256', 'files'}):
        raise ValueError(f'Invalid legacy launcher refusal for {case.label}')

    current_path = case_path(out, current_case, refused=True)
    paths = sorted(set(current_path.parent.glob('*.json')) - {current_path})
    if current_path.exists() or current_path.is_symlink():
        if current_path.is_symlink() or not current_path.is_file():
            raise ValueError(f'Invalid legacy launcher case receipt for {current_case.label}')
        paths.insert(0, current_path)
    cases = []
    for path in paths:
        saved = read_json(path)
        if saved.get('refused_piece') != probe.name:
            if path == current_path:
                raise ValueError(f'Invalid legacy launcher case receipt for {current_case.label}')
            continue
        saved_case = Case(**saved['case'])
        target = replay_target(contract, saved_case) if saved_case.kind == 'replay' else saved_case
        expected = dict(case=asdict(saved_case), error=record['error'], refused_piece=probe.name)
        if prior_trials is not None:
            expected['trials'] = list(prior_trials)
        if (target != case or path != case_path(out, saved_case, refused=True) or saved != expected
                or case_path(out, saved_case).exists()):
            raise ValueError(f'Invalid legacy launcher case receipt for {saved_case.label}')
        cases.append(path)

    archive_base = out/'requeued-launches'
    archive_base.mkdir(exist_ok=True)
    archive = Path(tempfile.mkdtemp(prefix='run-', dir=archive_base))
    # Move case receipts first so an interruption can resume the probe move.
    for path in cases:
        path.rename(archive/path.name)
    probe.rename(archive/probe.name)


def verify_terminal_bundle(path, contract, case, plan, deck, key):
    record = read_json(path/'refusal.json')
    binary = verify_probe_refusal(path, case, record)
    if (record['key'] != key or record['stage'] != 'simulation'
            or not record['error'].startswith('Failed ngspice transient in ')
            or (path/'bench.cir').read_bytes() != deck.encode('ascii')
            or read_json(path/'stimulus.json') != asdict(plan)
            or digest((path/'circuit.cdl').read_bytes()) != key['circuit']
            or digest((path/MODEL_FILES[case.corner]).read_bytes()) != key['model']
            or not terminal_abort(path, contract, plan)):
        raise ValueError(f'Invalid terminal abort evidence for {path.name}')
    return binary


def clock_retry_hashes(original, repaired, case_receipt):
    return dict(original=digest((original/'refusal.json').read_bytes()),
                repaired=digest((repaired/'refusal.json').read_bytes()),
                case=digest(case_receipt.read_bytes()) if case_receipt.is_file() else None)


def archive_clock_retry(out, original, repaired, case_receipt):
    # Save the receipt hashes before either rename. Requeue can resume after each step.
    archive = out/'clock-retries'/repaired.name
    archive.mkdir(parents=True, exist_ok=True)
    saved = archive/'case.json'
    fingerprints = clock_retry_hashes(original, repaired, case_receipt or saved)
    save_case(archive/'chain.json', fingerprints, repaired.name)
    if case_receipt is not None:
        if saved.exists() and saved.read_bytes() != case_receipt.read_bytes():
            raise ValueError(f'Conflicting archived case receipt for {repaired.name}')
        case_receipt.rename(saved)
    repaired.rename(out/'terminal-aborts'/repaired.name)


def verify_clock_retry(out, original, repaired, case, prior_trials):
    archive = out/'clock-retries'/repaired.name
    saved = archive/'case.json'
    if read_json(archive/'chain.json') != clock_retry_hashes(original, repaired, saved):
        raise ValueError(f'Changed archived clock retry receipt for {repaired.name}')
    if saved.is_file() and prior_trials is not None:
        error = read_json(repaired/'refusal.json')['error']
        refused = CaseRefusal(error, trials=list(prior_trials), refused_piece=repaired.name)
        if read_json(saved) != case_refusal(case, refused):
            raise ValueError(f'Archived clock refusal differs from reconstructed trials for {case.label}')


def receipt(key, passed, evidence, binary):
    result = dict(schema=1, id=digest(canonical(key)), key=key, passed=passed, evidence=evidence,
                  evidence_sha256=digest(canonical(evidence)))
    if binary is not None:
        result['ngspice_binary_sha256'] = binary
    return result


def require_verified_pieces(store, shard):
    for folder, verified in (('pieces', store.verified_ids), ('refusals', store.verified_refusals),
                             ('terminal-aborts', store.verified_terminal_aborts),
                             ('clock-retries', store.verified_clock_retries)):
        completed = {path.name for path in (store.root/folder).glob('[!.]*') if path.is_dir()}
        unexpected = completed - verified
        if unexpected:
            raise ValueError(f'{shard}: stale deck or unexpected completed {folder} entry {min(unexpected)}')


def case_path(root, case, refused=False):
    folder = 'refused-cases' if refused else 'cases'
    return root/folder/(digest(canonical(asdict(case)))+'.json')


def case_refusal(case, error):
    return dict(case=asdict(case), error=str(error), **error.details)


def search_range(case):
    return clock_range(case) if case.kind == 'clock' else FULL_SEARCH_PS


def run_case(store, case):
    if case.kind == 'replay':
        return run_replay(store, case)
    if case.kind in ('setup', 'hold', 'clock'):
        probes = {}

        def passes(offset):
            piece = store.trial(case, offset, prior_trials=probes.values())
            probes[offset] = piece['id']
            return piece['passed']

        try:
            bounds = bisect_constraint(passes, *search_range(case))
        except CaseRefusal as exc:
            raise CaseRefusal(str(exc), trials=list(probes.values()), **exc.details) from exc
        except MissingPiece:
            raise
        except ValueError as exc:
            if str(exc) != 'Unbracketed constraint search':
                raise
            raise CaseRefusal(str(exc), trials=list(probes.values())) from exc
        return dict(case=asdict(case), **bounds, fail_piece=probes[bounds['fail_ps']],
                    pass_piece=probes[bounds['pass_ps']], trials=list(probes.values()))
    piece = store.trial(case)
    if not piece['passed']:
        raise CaseRefusal('Measurement does not have a passing readback', refused_trial=piece['id'])
    return dict(case=asdict(case), piece=piece['id'], evidence=piece['evidence'])


def save_case(path, result, label):
    path.parent.mkdir(exist_ok=True)
    if path.is_file():
        if read_json(path) != result:
            raise ValueError(f'Stored case differs from reconstructed samples: {label}')
    else:
        atomic_json(path, result)


def run_shard(args, contract, shards):
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest = out/'freeze.json'
    jobs = jobs_directory(contract)
    expected = args.freeze
    if expected is None:
        reference = manifest if manifest.is_file() else jobs/'freeze.json'
        expected = digest(canonical(read_json(reference)))
    if args.rc_order:
        numbering = json.loads(zlib.decompress(base64.b64decode(args.rc_order, validate=True)))
    else:
        numbering = read_json(jobs/'rc-numbering.json')
    frozen, inputs, binary = qualify_launch(out, contract, shards, numbering, expected)
    if manifest.exists() and read_json(manifest) != frozen:
        raise ValueError('Stale loads, tool or inventory in shard output')
    atomic_json(manifest, frozen)
    store = Store(out, contract, inputs, args.limit, binary=binary)
    finished, refused = 0, 0
    interruption = None
    cases = shards[args.shard]
    if cases[0].kind == 'read':
        # Exercise the maximum and overload points early.
        max_load = max_load_ff(contract)
        far = end_rows(contract)[-1]
        cases = sorted(cases, key=lambda c: (c.clock_ps != GRID.slews_ps[-1] or c.row != far,
                                            c.load_ff != max_load, c.load_ff <= max_load, c.load_ff))
    for case in cases:
        store.current_case = case
        try:
            result = run_case(store, case)
        except SliceComplete:
            break
        except ProbeInterrupted as exc:
            interruption = str(exc)
            print(f'{args.shard}: {interruption}', file=sys.stderr, flush=True)
            break
        except CaseRefusal as exc:
            if case_path(out, case).exists():
                raise ValueError(f'Previously passing case is now refused: {case.label}') from exc
            save_case(case_path(out, case, refused=True), case_refusal(case, exc), case.label)
            print(f'{case.label}: refused: {exc}', flush=True)
            refused += 1
        else:
            if case_path(out, case, refused=True).exists():
                raise ValueError(f'Previously refused case now passed: {case.label}')
            save_case(case_path(out, case), result, case.label)
            finished += 1
    summary = dict(shard=args.shard, launched=store.launched, reused=store.reused, complete_cases=finished,
                   refused_cases=refused, planned_cases=len(cases), elapsed_s=round(time.monotonic()-args.start, 3))
    if interruption is not None:
        summary['interrupted_probe'] = interruption
    atomic_json(out/'progress.json', summary)
    print(json.dumps(summary), flush=True)
    return int(bool(refused) or interruption is not None)


def requeue_timeouts(out):
    """Archive legacy simulation interruptions from a stopped shard."""
    out = out.expanduser().resolve()
    if not (out/'freeze.json').is_file():
        raise ValueError(f'No frozen launch in shard output {out}')
    retries = {}
    for path in sorted((out/'refusals').glob('*/refusal.json')):
        record = read_json(path)
        if record.get('stage') != 'simulation':
            continue
        error = record.get('error', '')
        timed_out = re.fullmatch(r'ngspice exceeded 600 s, see .*/spice\.log', error)
        signalled = re.fullmatch(r'ngspice exited with (-[1-9][0-9]*), see .*/spice\.log', error)
        if not (timed_out or signalled):
            continue
        identity = path.parent.name
        if (record.get('id') != identity or digest(canonical(record.get('key'))) != identity
                or record.get('passed') is not False or record.get('files') != probe_files(path.parent)
                or (out/'pieces'/identity).exists()):
            raise ValueError(f'Invalid legacy interruption receipt {path}')
        resources = read_json(path.parent/'resources.json')
        # A timed-out child could exit between the last poll and SIGKILL.
        wall_s = resources.get('wall_s', 0)
        if timed_out and (not isinstance(wall_s, (int, float)) or not math.isfinite(wall_s) or wall_s < 600):
            raise ValueError(f'Invalid legacy timeout resources {path}')
        if signalled and resources.get('exit_status') != int(signalled[1]):
            raise ValueError(f'Invalid legacy signal resources {path}')
        retries[identity] = (path.parent, error)
    if not retries:
        print(f'No legacy timeouts or signal terminations in {out}')
        return

    cases = []
    for path in sorted((out/'refused-cases').glob('*.json')):
        record = read_json(path)
        identity = record.get('refused_piece')
        if identity not in retries:
            continue
        case = Case(**record['case'])
        if (path != case_path(out, case, refused=True) or record.get('error') != retries[identity][1]
                or case_path(out, case).exists()):
            raise ValueError(f'Invalid legacy interrupted case receipt {path}')
        cases.append(path)

    archive_base = out/'requeued-timeouts'
    archive_base.mkdir(exist_ok=True)
    archive = Path(tempfile.mkdtemp(prefix='run-', dir=archive_base))
    # Move case receipts first so retrying this command after interruption can finish the probe moves.
    for folder, paths in (('refused-cases', cases), ('refusals', [path for path, _ in retries.values()])):
        destination = archive/folder
        destination.mkdir()
        for path in paths:
            path.rename(destination/path.name)
    print(f'Requeued {len(retries)} interrupted probes and {len(cases)} case receipts. Archived in {archive}')


def requeue_refused(out, contract, shards):
    """Make saved stop-time aborts eligible for a repaired transient."""
    out = out.expanduser().resolve()
    manifest = out/'freeze.json'
    if not manifest.is_file():
        raise ValueError(f'No frozen launch in shard output {out}')
    frozen = read_json(manifest)
    planned_cases = {case for cases in shards.values() for case in cases}
    replay_references = {case: replay_target(contract, case) for case in planned_cases if case.kind == 'replay'}
    probe_cases = {case for case in planned_cases.union(replay_references.values())
                   if case.kind in TERMINAL_REPAIR_KINDS}
    retries = {}
    clock_originals = {}
    for path in sorted((out/'refusals').glob('*/refusal.json')):
        record = read_json(path)
        if record.get('stage') != 'simulation':
            continue
        case = Case(**record['case'])
        if case not in probe_cases:
            continue
        plan_data = read_json(path.parent/'stimulus.json')
        constrained = case.kind in ('setup', 'hold')
        offset = plan_data['constraint']['offset_ps'] if constrained else plan_data.get('interval_ps')
        plan = plan_for(contract, case, offset)
        deck = (path.parent/'bench.cir').read_bytes()
        original = deck_for(contract, plan)
        repaired = deck_for(contract, plan, terminal_points=False)
        is_original = deck == original.encode('ascii')
        is_repaired = deck == repaired.encode('ascii')
        if not is_original and not is_repaired and isinstance(plan, ClockProbe):
            padded = clock_deck(contract, plan, terminal_points=False, stop_ps=padded_stop(plan))
            if deck == padded.encode('ascii'):
                print(f'Left simulation refusal on padded deck {path.parent.name}: {record["error"]}')
                continue
        eligible = (record.get('error', '').startswith('Failed ngspice transient in ')
                    and terminal_abort(path.parent, contract, plan))
        if not eligible or (is_repaired and not isinstance(plan, ClockProbe)):
            if is_repaired:
                verify_probe_refusal(path.parent, case, record)
                reason = 'the repaired deck also aborted' if eligible else 'simulation refusal on repaired deck'
                print(f'Left ordinary refusal for {case.label} offset {offset}, probe {path.parent.name}: '
                      f'{reason}: {record["error"]}')
            continue
        if not is_original and not is_repaired:
            raise ValueError(f'Invalid or conflicting terminal abort receipt {path}')

        identity = path.parent.name
        destination = out/'terminal-aborts'/identity
        lo, hi = search_range(case)
        if (frozen['contract'] != contract.sha256 or (offset is not None and not lo <= offset <= hi)
                or destination.exists() or (out/'pieces'/identity).exists() or case_path(out, case).exists()):
            raise ValueError(f'Invalid or conflicting terminal abort receipt {path}')
        # The freeze supplies the qualified input hashes. piece_key supplies the
        # stimulus, history, corner and contract fields from the regenerated deck.
        def frozen_key(text):
            return frozen['inputs'][case.corner] | piece_key(contract, plan, SimpleNamespace(), text)

        text = repaired if is_repaired else original
        verify_terminal_bundle(path.parent, contract, case, plan, text, frozen_key(text))
        if is_repaired:
            key = frozen_key(original)
            original_id = digest(canonical(key))
            previous = out/'terminal-aborts'/original_id
            if not previous.is_dir() or any((out/d/original_id).exists() for d in ('pieces', 'refusals')):
                raise ValueError(f'Missing or conflicting original terminal abort for {identity}')
            verify_terminal_bundle(previous, contract, case, plan, original, key)
            clock_originals[identity] = previous
        retries[identity] = (path.parent, destination, record)
    if not retries:
        print(f'No eligible stop-time refusals in {out}')
        return

    ordinary_cases = []
    clock_cases = {}
    for path in sorted((out/'refused-cases').glob('*.json')):
        record = read_json(path)
        identity = record.get('refused_piece')
        if identity not in retries:
            continue
        probe = retries[identity][2]
        case = Case(**record['case'])
        if (case not in planned_cases or asdict(replay_references.get(case, case)) != probe['case']
                or record.get('error') != probe['error'] or path != case_path(out, case, refused=True)
                or case_path(out, case).exists()):
            raise ValueError(f'Invalid terminal abort case receipt {path}')
        if identity in clock_originals:
            clock_cases[identity] = path
        else:
            ordinary_cases.append(path)

    if ordinary_cases:
        archive_base = out/'requeued-refusals'
        archive_base.mkdir(exist_ok=True)
        archive = Path(tempfile.mkdtemp(prefix='run-', dir=archive_base))
        for path in ordinary_cases:
            path.rename(archive/path.name)
    (out/'terminal-aborts').mkdir(exist_ok=True)
    for identity, (source, destination, _) in retries.items():
        if identity in clock_originals:
            archive_clock_retry(out, clock_originals[identity], source, clock_cases.get(identity))
        else:
            source.rename(destination)
    print(f'Requeued {len(retries)} stop-time probes and {len(ordinary_cases) + len(clock_cases)} case receipts. '
          f'Original probes retained in {out / "terminal-aborts"} '
          'and case receipts under requeued-refusals/ or clock-retries/')


def crosscheck(args, contract, shards):
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True)
    numbering = read_json(args.rc_numbering)
    expected = digest(canonical(read_json(args.freeze)))
    _, inputs, binary = qualify_launch(out, contract, shards, numbering, expected)
    store = Store(out, contract, inputs, binary=binary)
    cases = [
        (Case('read', 'ss', 3, clock_ps=160, data_ps=160, load_ff=max_load_ff(contract), word=2), None),
        (Case('setup', 'tt', pin='DIN[1]', mode='write', direction='rise', clock_ps=2, data_ps=2), 15.),
    ]
    measurements = []
    for case, offset in cases:
        piece = store.trial(case, offset)
        if not piece['passed']:
            raise ValueError(f'Crosscheck probe failed: {case.label} at {offset}')
        measurements.append(dict(case=asdict(case), offset_ps=offset, passed=piece['passed'],
                                 piece=piece['id'], evidence=piece['evidence']))
    data = out/'measurements.json'
    atomic_json(data, measurements)
    report = dict(ngspice_binary_sha256=binary, freeze_sha256=expected,
                  measurements_sha256=digest(data.read_bytes()))
    atomic_json(out/'crosscheck.json', report)
    print(json.dumps(report), flush=True)


def rekey_shard(args, contract, shards):
    """Verify a stopped legacy shard and atomically publish a migrated copy."""
    source = args.source.expanduser().resolve()
    out = args.out.expanduser().resolve()
    if out.exists() or source in out.parents:
        raise ValueError('Rekey requires a new output directory outside the source shard')
    cases = shards[args.shard]
    if cases[0].kind not in ACCESS_KINDS:
        raise ValueError(f'{args.shard}: no legacy measurements for this stage')
    binary = require_binary_sha256(args.from_binary_sha256)
    old_freeze = read_json(source/'freeze.json')
    quals = qualification_paths(source)
    if not quals:
        raise ValueError('Missing routed-core qualification for legacy shard')
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.rekey-', dir=out.parent) as temp:
        stage = Path(temp)/out.name
        stage.mkdir()
        for path in quals:
            record = read_json(path)
            if record.get('ngspice_binary_sha256', binary) != binary:
                raise ValueError('Legacy qualification has a different ngspice binary SHA-256')
            inputs = handoff(path.parent, record, contract, stage)
            version = record['tool_versions']['ngspice']
            legacy_tool = tool_identity(version, legacy_binary=binary)
            legacy_inputs = {corner: replace(inp, tool=legacy_tool) for corner, inp in inputs.items()}
            if freeze(contract, legacy_inputs, shards) != old_freeze:
                raise ValueError('Legacy freeze does not match the supplied ngspice binary SHA-256 or current handoff')
            dest = stage/path.relative_to(source)
            shutil.copytree(path.parent, dest.parent)
            atomic_json(dest, dict(record, ngspice_binary_sha256=binary))
        store = Store(source, contract, legacy_inputs, collecting=True, legacy=True)
        results = []
        for case in cases:
            path = case_path(source, case)
            try:
                result = run_case(store, case)
            except MissingPiece:
                if path.exists():
                    raise ValueError(f'Legacy case is missing a saved probe: {case.label}') from None
                continue
            if path.exists() and read_json(path) != result:
                raise ValueError(f'Legacy case differs from its saved probes: {case.label}')
            results.append((path.name, result))
        require_verified_pieces(store, args.shard)
        if {p.name for p in (source/'cases').glob('*.json')} - {name for name, _ in results}:
            raise ValueError(f'{args.shard}: unexpected legacy case receipt')

        ids = {}
        (stage/'pieces').mkdir()
        (stage/'cases').mkdir()
        for identity in sorted(store.verified_ids):
            path = source/'pieces'/identity
            old = read_json(path/'piece.json')
            # Full legacy verification bound this exact deck and its binary.
            # The tool field is common to all corners and is the only key change.
            key = dict(old['key'], tool=digest(inputs['tt'].tool))
            piece = receipt(key, old['passed'], old['evidence'], binary)
            ids[identity] = piece['id']
            dest = stage/'pieces'/piece['id']
            shutil.copytree(path, dest)
            atomic_json(dest/'piece.json', piece)
        for name, result in results:
            if 'piece' in result:
                result['piece'] = ids[result['piece']]
            else:
                for endpoint in ('fail_piece', 'pass_piece'):
                    result[endpoint] = ids[result[endpoint]]
                result['trials'] = [ids[identity] for identity in result['trials']]
            atomic_json(stage/'cases'/name, result)
        atomic_json(stage/'freeze.json', freeze(contract, inputs, shards))
        stage.rename(out)
    print(f'{args.shard}: rekeyed {len(ids)} pieces and {len(results)} completed cases into {out}', flush=True)


def shard_parents(contract, shards, old=None):
    old = inventory(contract, split=False) if old is None else old
    parent_by_case = {case: name for name, cases in old.items() for case in cases}
    return {name: parent_by_case[cases[0]] for name, cases in shards.items()}


def carry_shards(args, contract, shards):
    """Distribute verified round-two pieces to the new shard directories."""
    from checks.sram.timing.samples import verify_freeze

    source = args.source.expanduser().resolve()
    out = args.out.expanduser().resolve()
    if out.exists() or source in out.parents:
        raise ValueError('Carry requires a new output directory outside the old collection')
    old = inventory(contract, split=False)
    parents = shard_parents(contract, shards, old)
    approved = read_json(args.freeze)
    present = {name for name in set(parents.values()) if (source/name/'freeze.json').is_file()}
    if not present:
        raise ValueError('No round-two shards with a frozen launch were found')
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.carry-', dir=out.parent) as temp:
        stage = Path(temp)/out.name
        stage.mkdir()
        counts = {}
        for parent in sorted(present):
            directory = source/parent
            quals = qualification_paths(directory)
            if not quals:
                raise ValueError(f'{parent}: missing passing routed-core qualification')
            binaries = set()
            for path in quals:
                record = read_json(path)
                inputs = handoff(path.parent, record, contract, stage)
                verify_freeze(approved, freeze(contract, inputs, shards))
                verify_freeze(read_json(directory/'freeze.json'), freeze(contract, inputs, old))
                binaries.add(require_binary_sha256(record.get('ngspice_binary_sha256')))
            store = Store(directory, contract, inputs, collecting=True)
            checked_cases = set()
            for name, cases in shards.items():
                if parents[name] != parent:
                    continue
                carried = store.verified_ids.copy()
                results = []
                for case in cases:
                    path = case_path(directory, case)
                    try:
                        result = run_case(store, case)
                    except (MissingPiece, CaseRefusal):
                        if path.exists():
                            raise ValueError(f'{parent}: invalid completed case {case.label}') from None
                        continue
                    if path.exists():
                        if read_json(path) != result:
                            raise ValueError(f'{parent}: changed completed case {case.label}')
                        checked_cases.add(path.name)
                    results.append((case, result))

                ids = store.verified_ids - carried
                if not ids:
                    continue
                dest = stage/name
                dest.mkdir()
                atomic_json(dest/'freeze.json', approved)
                (dest/'pieces').mkdir()
                for identity in sorted(ids):
                    shutil.copytree(directory/'pieces'/identity, dest/'pieces'/identity)
                for case, result in results:
                    save_case(case_path(dest, case), result, case.label)
                for path in quals:
                    shutil.copytree(path.parent, dest/path.parent.relative_to(directory))
                counts[name] = dict(replaces=parent, pieces=len(ids), completed_cases=len(results))
            require_verified_pieces(store, parent)
            if store.binaries - binaries:
                raise ValueError(f'{parent}: carried piece has no matching binary qualification')
            if {p.name for p in (directory/'cases').glob('*.json')} - checked_cases:
                raise ValueError(f'{parent}: unexpected completed case receipt')
        atomic_json(stage/'carry.json', counts)
        stage.rename(out)
    print(json.dumps(counts, sort_keys=True), flush=True)


def slow_estimate(cases):
    """Budget process-hours using the measured stressed write rate where applicable."""
    qualification_s = 116.02
    if cases[0].kind == 'clock':
        lower, upper = search_range(cases[0])
        probes = math.ceil(math.log2(upper-lower))+2
        return (qualification_s + len(cases)*probes*SLOW_WRITE_PROBE_S)/3600
    case_rates = {
        'setup': 9*SLOW_WRITE_PROBE_S, 'hold': 9*SLOW_WRITE_PROBE_S,
        # Each five-case set rebuilds 19 primary trials as well as five
        # fine-step replays. Both rates are scheduling estimates.
        'replay': SLOW_REPLAY_PROBE_S + 19*SLOW_WRITE_PROBE_S/5,
        # The reported loaded rate of 71 s is a conservative allowance
        # for the ordinary read and power decks.
        'read': 71, 'capacitance': 71, 'standby': 71,
    }
    return (qualification_s + sum(case_rates[case.kind] for case in cases))/3600


def jobs_directory(contract):
    if contract.data['version'] == 1:
        return ROOT/'build/8a-jobs'
    return ROOT/'build/sram-timing'/contract.data['master'].lower()/'jobs'


def core_paths(contract):
    from checks.sram.core.check import electrical_work

    name = 'sram/core' if contract.data['version'] == 1 else electrical_work(contract.data['master'])
    core = ROOT/'build/checks'/name
    return core, core.with_suffix('.json')


def write_jobs(args, contract, shards):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest = out/'freeze.json'
    if manifest.is_file() and read_json(manifest)['contract'] != contract.sha256:
        raise ValueError('Jobs directory already contains a different SRAM contract')
    core = args.core.resolve()
    inputs = handoff(core, read_json(args.qualification), contract, out)
    member = contract.data['version'] != 1
    numbering = (json.loads(inputs['tt'].numbering) if member
                 else qualified_numbering(core, inputs['tt'].circuit))
    atomic_json(out/'rc-numbering.json', numbering)
    encoded_order = base64.b64encode(zlib.compress(canonical(numbering), 9)).decode('ascii')
    frozen = freeze(contract, inputs, shards)
    atomic_json(out/'inventory.json', {name: [asdict(case) for case in cases] for name, cases in shards.items()})
    atomic_json(manifest, frozen)
    lines = []
    old = inventory(contract, split=False)
    parents = shard_parents(contract, shards, old)
    master = contract.data['master']
    job_prefix = master.lower() if member else '8a'
    selection = f'--master {master} ' if member else ''
    for index, (name, cases) in enumerate(shards.items(), 1):
        hours = estimate(cases)
        slow = slow_estimate(cases)
        # Leave room for shared-machine load within the batch service's
        # allocation ceiling. Estimates cannot exclude a frozen shard.
        budget = min(BATCH_MAX_HOURS, max(2, math.ceil(3*max(hours, slow))))
        root = args.results.expanduser().resolve()
        cmd = ('export ZPDK45_JOBS=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1; '
               + f'export TOOLS_PREFIX={shlex.quote(str(args.tools_prefix.resolve()))}; '
               + '"$TOOLS_PREFIX/bin/python3.12" -m generators.sram.timing.sweep run '
               + f'{selection}--shard {name} --freeze {digest(canonical(frozen))} --rc-order {encoded_order} '
               + f'--out {shlex.quote(str(root/name))}')
        job = out/f'{index:03}-{name}.job'
        job.write_text(f'PROJECT=zpdk45\nNAME={job_prefix}-{name}\n'
                       f'DIR={args.worker_dir.expanduser().resolve()}\nCMD={cmd}\n'
                       f'THREADS=1\nMEM_GB=2\nHOURS={budget}\n')
        replaces = f'   replaces {parents[name]}' if parents[name] != name else ''
        lines.append(f'{index:03} {name:37} {len(cases):4} cases   {hours:5.2f} pilot h   '
                     f'{slow:5.2f} stressed h   HOURS={budget}{replaces}')
    for index, name in enumerate(old, 1):
        (out/f'{index:02}-{name}.job').unlink(missing_ok=True)
    listing = '\n'.join(lines) + '\n'
    (out/'shards.txt').write_text(listing)
    print(listing, end='')


def collect_member(args, contract, shards):
    from checks.sram.timing.samples import _collect, check_saved_assembly

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    report = out/'collection.json'
    saved = read_json(report) if report.is_file() else {}
    atomic_json(report, dict(complete=False, provisional=True, state='checking'))
    try:
        core, qualification = args.core, args.qualification
        if core is None and qualification is None:
            copied = next((path for name in shards for path in qualification_paths(out/name)), None)
            core, qualification = (copied.parent, copied) if copied else core_paths(contract)
        summary = _collect(out, read_json(args.freeze), core, qualification, contract)
        check_saved_assembly(saved, summary, contract)
    except Exception as exc:
        atomic_json(report, dict(complete=False, provisional=True, error=str(exc)))
        raise
    atomic_json(report, summary)
    print(f'{summary["completed_cases"]}/{summary["expected_cases"]} cases verified; details in {report}')
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('--shard', required=True)
    run.add_argument('--out', type=Path, required=True)
    run.add_argument('--limit', type=int, help='maximum new transients on this invocation')
    run.add_argument('--freeze', help='expected SHA-256 of the pre-launch manifest')
    run.add_argument('--rc-order', help='compressed frozen RC numbering embedded by jobs')
    jobs = sub.add_parser('jobs', aliases=['list'])
    jobs.add_argument('--out', type=Path)
    jobs.add_argument('--core', type=Path)
    jobs.add_argument('--qualification', type=Path)
    jobs.add_argument('--worker-dir', type=Path, default=ROOT)
    jobs.add_argument('--tools-prefix', type=Path, default=Path(os.environ.get('TOOLS_PREFIX', 'build/tools')))
    jobs.add_argument('--results', type=Path)
    collect = sub.add_parser('collect')
    collect.add_argument('--out', type=Path, required=True, help='directory containing the copied shard directories')
    collect.add_argument('--freeze', type=Path)
    collect.add_argument('--core', type=Path, help='also compare with this freshly qualified core')
    collect.add_argument('--qualification', type=Path, help='qualification receipt for --core')
    for command in (run, jobs, collect):
        command.add_argument('--master', choices=member_names(), help='SRAM master to characterize')
    compare = sub.add_parser('crosscheck', help='run the same two decks on each pinned ngspice build')
    compare.add_argument('--out', type=Path, required=True, help='new crosscheck output directory')
    compare.add_argument('--freeze', type=Path, default=ROOT/'build/8a-jobs/freeze.json')
    compare.add_argument('--rc-numbering', type=Path, default=ROOT/'build/8a-jobs/rc-numbering.json')
    rekey = sub.add_parser('rekey', help='verify and migrate a stopped shard from the binary-keyed format')
    rekey.add_argument('--shard', required=True)
    rekey.add_argument('--source', type=Path, required=True, help='stopped legacy shard directory')
    rekey.add_argument('--out', type=Path, required=True, help='new shard directory for the migrated copy')
    rekey.add_argument('--from-binary-sha256', required=True, help='full SHA-256 of the approved legacy ngspice binary')
    carry = sub.add_parser('carry', help='verify and redistribute round-two pieces to the split shards')
    carry.add_argument('--source', type=Path, required=True, help='directory of stopped round-two shard outputs')
    carry.add_argument('--out', type=Path, required=True, help='new result root for the split shards')
    carry.add_argument('--freeze', type=Path, default=ROOT/'build/8a-jobs/freeze.json')
    requeue = sub.add_parser('requeue-timeouts', help='archive legacy timeout and signal refusals for retry')
    requeue.add_argument('--out', type=Path, required=True, help='stopped shard output directory')
    requeue = sub.add_parser('requeue-refused', help='retry probes that aborted at the transient stop time')
    requeue.add_argument('--out', type=Path, required=True, help='stopped shard output directory')
    args = parser.parse_args(argv)
    args.start = time.monotonic()
    master = getattr(args, 'master', None)
    contract = resolve_member(master) if master else load_contract()
    shards = inventory(contract)
    if args.command == 'run':
        if args.shard not in shards:
            run.error(f'Unknown shard {args.shard!r} for {contract.data["master"]}')
        if args.limit is not None and args.limit < 0:
            parser.error('--limit must be nonnegative')
        return run_shard(args, contract, shards)
    elif args.command == 'collect':
        args.freeze = args.freeze or jobs_directory(contract)/'freeze.json'
        if contract.data['version'] != 1:
            return int(not collect_member(args, contract, shards)['complete'])
        from checks.sram.timing.samples import collect_samples
        return int(not collect_samples(args.out, args.freeze, args.core, args.qualification)['complete'])
    elif args.command == 'crosscheck':
        crosscheck(args, contract, shards)
    elif args.command == 'rekey':
        old_shards = inventory(contract, split=False)
        if args.shard not in old_shards:
            rekey.error(f'Unknown shard {args.shard!r}')
        rekey_shard(args, contract, old_shards)
    elif args.command == 'carry':
        carry_shards(args, contract, shards)
    elif args.command == 'requeue-timeouts':
        requeue_timeouts(args.out)
    elif args.command == 'requeue-refused':
        requeue_refused(args.out, contract, shards)
    else:
        core, qualification = core_paths(contract)
        args.out = args.out or jobs_directory(contract)
        args.core = args.core or core
        args.qualification = args.qualification or qualification
        member_result = contract.data['master'].lower() if contract.data['version'] != 1 else '8a'
        args.results = args.results or Path('~/zpdk45-results')/member_result
        write_jobs(args, contract, shards)
    return 0


if __name__ == '__main__':
    sys.exit(main())
