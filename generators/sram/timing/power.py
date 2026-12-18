# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Closed-cycle power workloads and the separate SRAM power analysis view."""
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from io import BytesIO
from itertools import pairwise, product
import json
from math import fsum, isfinite
from pathlib import Path
import re
import subprocess

from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.sram.timing.standby_convergence import standby_drift
from generators.sram.timing.stimulus import (
    Point, SETTLED_HIGH, SETTLED_LOW, Waveform, _spice_nodes, ports_by_role,
)
from generators.sram.timing.view_guard import POWER_MARKER, POWER_NAME_SUFFIX


MODE_LEVELS = {'read': (1, 0), 'write': (1, 1), 'idle': (0, 0)}
STANDBY_PERIODS = 32
# Project values frozen for the routed gross-energy comparison.
FIT_FLOOR_FJ = 1.
FIT_FRACTION = .10


@dataclass(frozen=True)
class EdgeEnergy:
    rise_fj: tuple[float, ...]
    fall_fj: tuple[float, ...]


@dataclass(frozen=True)
class ClockPower:
    slew_ps: tuple[float, ...]
    modes: Mapping[str, EdgeEnergy]


@dataclass(frozen=True)
class Counts:
    rise: int
    fall: int

    def __post_init__(self):
        if any(type(count) is not int or count < 0 for count in (self.rise, self.fall)):
            raise ValueError('Expected nonnegative integer edge counts')
        if self.rise != self.fall:
            raise ValueError('Expected a closed edge train with equal rises and falls')


@dataclass(frozen=True)
class Energy:
    internal_fj: float
    switching_fj: float
    leakage_fj: float

    def components(self):
        return dict(internal=self.internal_fj, switching=self.switching_fj, leakage=self.leakage_fj)

    @property
    def total(self):
        return fsum((self.internal_fj, self.switching_fj, self.leakage_fj))


def switching_fj(loads_ff, outputs, voltage):
    """One C V² per full charge/discharge pair, summed over output bits."""
    if not isfinite(voltage) or voltage <= 0:
        raise ValueError('Expected a positive supply voltage')
    terms = []
    for load, edges in zip(loads_ff, outputs, strict=True):
        if not isfinite(load) or load < 0:
            raise ValueError('Expected a finite nonnegative load in fF')
        terms.append(load * voltage**2 * edges.rise)
    return fsum(terms)


def leakage_fj(leakage_uw, elapsed_ps):
    if not isfinite(leakage_uw) or leakage_uw < 0 or not isfinite(elapsed_ps) or elapsed_ps <= 0:
        raise ValueError('Expected nonnegative leakage in µW and positive elapsed time in ps')
    return leakage_uw * elapsed_ps / 1000


def supply_fj(amp_ps, voltage):
    """ngspice current enters the positive VDD source terminal."""
    if not isfinite(amp_ps) or not isfinite(voltage) or voltage <= 0:
        raise ValueError('Expected finite integrated source current and positive voltage')
    return -1000 * voltage * amp_ps


def decompose(gross_fj, switching, leakage):
    if not all(map(isfinite, (gross_fj, switching, leakage))) or min(gross_fj, switching, leakage) < 0:
        raise ValueError('Expected finite nonnegative gross, switching and leakage energy')
    internal = fsum((gross_fj, -switching, -leakage))
    if internal < 0:
        raise ValueError('Expected nonnegative internal energy after subtracting switching and leakage')
    return Energy(internal, switching, leakage)


def fit_limit_fj(measured_gross_fj):
    return max(FIT_FLOOR_FJ, FIT_FRACTION * measured_gross_fj)


_POWER_SHAPES = {
    'ZPDK45_SRAM_4X2': (4, 2),
    'ZPDK45_SRAM_8X2': (8, 2),
    'ZPDK45_SRAM_8X4': (8, 4),
}
_PERIOD_PS = 1600.
_ANCHOR_FF = 2.
_STANDBY_REL_TOLERANCE = .001
# Project values for the independent waveform, between training coordinates.
_HOLDOUT = (30., 1.5)
_HISTORIES = ('held', 'cycling')
_VDD_CURRENT = 'i(vsupply)'
_WAVEFORM_FILE = 'waveform.dat'
_RUN_RECEIPT_FILE = 'power-run.json'
# Allow numerical roundoff in the exported times and ideal PWL source voltages.
_TRACE_TIME_TOLERANCE_PS = 1e-6
_DRIVEN_PIN_TOLERANCE_V = 1e-6


@dataclass(frozen=True)
class PowerCase:
    kind: str
    corner: str
    mode: str
    history: str
    clock_slew_ps: float
    load_ff: float
    uniform_word: int | None = None

    @property
    def shard(self):
        return f'{self.kind}-{self.corner}-{self.mode}'


@dataclass(frozen=True)
class PowerCoverage:
    near_row: int
    far_row: int
    unsampled_rows: tuple[int, ...]
    lanes_lsb_first: tuple[tuple[str, str], ...]
    checkerboard_words: tuple[int, int]
    unsampled_read_write_words: tuple[int, ...]
    unsampled_idle_controls: tuple[tuple[int, int], ...]
    unsampled_stopped_clock_levels: tuple[int, ...]
    samples_nonuniform_storage_exhaustively: bool


@dataclass(frozen=True)
class PowerInventory:
    master: str
    contract_sha256: str
    coverage: PowerCoverage
    cases: tuple[PowerCase, ...]


def _power_coverage(contract):
    data = contract.data
    master = data['master']
    words, width = data['words'], data['bits_per_word']
    banks, ports = data['banks'], data['ports']
    roles = ports_by_role(contract)
    controls = tuple(roles[role]['active'] for role in ('select', 'write_enable'))
    max_load = roles['read_data']['max_capacitance_ff']
    if (any(type(value) is not int for value in (words, width, banks, ports, *controls))
            or _POWER_SHAPES.get(master) != (words, width) or (banks, ports) != (1, 1)
            or data['sample']['edge'] != 'rising'
            or controls != (1, 1)
            or type(max_load) not in (int, float) or not isfinite(max_load) or max_load < 4):
        raise ValueError(f'Unsupported closed-cycle power contract for {master}')
    pins = (reversed(contract.port_bits[roles[role]['name']]) for role in ('write_data', 'read_data'))
    lanes = tuple(zip(*pins, strict=True))
    if len(lanes) != width:
        raise ValueError(f'Incomplete closed-cycle power lanes for {master}')
    mask = (1 << width) - 1
    first = sum(1 << i for i in range(0, width, 2))
    pair = (first, mask ^ first)
    return PowerCoverage(0, words - 1, tuple(range(1, words - 1)), lanes, pair,
                         tuple(word for word in range(mask + 1) if word not in pair),
                         ((0, 1),), (1,), False)


def power_inventory(contract):
    """Plan the selected contract's separate power campaign in launch order.

    Rows in unsampled_rows are initialized and read back but do not take
    part in a measured clock train. Loads are per DOUT bit.
    """
    coverage = _power_coverage(contract)
    held_out = tuple(PowerCase('held-out', corner, mode, 'cycling', *_HOLDOUT)
                     for corner, mode in product(CORNERS, MODE_LEVELS))
    slews = GRIDS['pilot'].slews_ps
    grid = (*product(slews, (_ANCHOR_FF,)), *product((slews[0], slews[-1]), (.25, 4.)))
    training = tuple(PowerCase('training', corner, mode, history, slew, load)
                     for corner, mode, history, (slew, load) in product(CORNERS, MODE_LEVELS, _HISTORIES, grid))
    # Sample the checkerboard image and every uniform image, as in the
    # stopped-clock convention. Mixed images beyond the checkerboard are open.
    standby = tuple(PowerCase('standby', corner, 'idle', 'stopped', 20., _ANCHOR_FF, word)
                    for corner, word in product(CORNERS, (None, *range(1 << len(coverage.lanes_lsb_first)))))
    return PowerInventory(contract.data['master'], contract.sha256, coverage, held_out + training + standby)


def validate_power_inventory(contract, inventory):
    from generators.sram.timing.sweep import canonical

    expected = power_inventory(contract)
    if (inventory.master, inventory.contract_sha256) != (expected.master, expected.contract_sha256):
        raise ValueError('Power inventory master or contract mismatch')
    # The canonical grid distinguishes booleans, integers and floats even
    # when Python equality treats them as the same value.
    if canonical(asdict(inventory.coverage)) != canonical(asdict(expected.coverage)):
        raise ValueError('Power inventory row or lane coverage mismatch')
    reserved = {(c.corner, c.mode, c.clock_slew_ps, c.load_ff) for c in expected.cases if c.kind == 'held-out'}
    if any(c.kind == 'training' and (c.corner, c.mode, c.clock_slew_ps, c.load_ff) in reserved
           for c in inventory.cases):
        raise ValueError('Reserved held-out waveform in training grid')
    if canonical([asdict(c) for c in inventory.cases]) != canonical([asdict(c) for c in expected.cases]):
        raise ValueError('Power inventory differs from required mode, history, corner and holdout coverage')


def _require_power_case(inventory, case):
    from generators.sram.timing.sweep import canonical

    if isinstance(case, PowerCase):
        identity = canonical(asdict(case))
        if any(case == expected and identity == canonical(asdict(expected)) for expected in inventory.cases):
            return
    raise ValueError('Case is outside the selected power inventory')


@dataclass(frozen=True)
class PowerSchedule:
    point: Point
    initial_words: tuple[int, ...]
    operations: tuple[tuple[str, int, int], ...]
    commands: tuple[tuple[float, tuple[str, int, int]], ...]
    clock: tuple[tuple[float, int, float], ...]
    readbacks: tuple[tuple[float, int, int], ...]
    window_ps: tuple[float, float]
    prior_leakage_window_ps: tuple[float, float] | None
    end_ps: float
    din_activity: tuple[Counts, ...]
    dout_activity: tuple[Counts, ...]


def _lane_activity(width, words):
    # Include the last-to-first transition of the warmed repeating train.
    activity = []
    for lane in range(width):
        levels = tuple((word >> lane) & 1 for word in words)
        rises = sum(a < b for a, b in zip(levels[-1:] + levels[:-1], levels, strict=True))
        activity.append(Counts(rises, rises))
    return tuple(activity)


def _power_schedule(contract, case, coverage):
    near, far = coverage.near_row, coverage.far_row
    a, b = coverage.checkerboard_words
    held_out = case.kind == 'held-out'
    if held_out:
        a, b = b, a
    words = tuple(b if row % 2 else a for row in range(far + 1))
    if case.uniform_word is not None:
        words = (case.uniform_word,) * len(words)
    a, b = words[near], words[far]
    mode = 'idle-read' if case.mode == 'idle' else case.mode
    standby = case.kind == 'standby'
    operations = {
        'held': ((mode, near, a),) * 2,
        'cycling': {
            'read': ((mode, far, a), (mode, near, a)),
            'write': ((mode, far, a), (mode, near, b), (mode, far, b), (mode, near, a)),
            'idle': ((mode, far, b), (mode, near, a)),
        }[case.mode],
        'stopped': (),
    }[case.history]
    step = min(case.clock_slew_ps / 2, 4.) / (2 if held_out else 1)
    point = Point(case.corner, case.clock_slew_ps, load_ff=case.load_ff, period_ps=_PERIOD_PS, max_step_ps=step)
    command_phase, rise_phase = (.12, .32) if held_out else (.08, .28)
    commands, clock, readbacks = [], [], []
    now = _PERIOD_PS

    def access(operation):
        nonlocal now
        commands.append((now + _PERIOD_PS * command_phase, operation))
        rise = now + _PERIOD_PS * rise_phase
        clock.extend(((rise, 1, point.clock_slew_ps), (rise + _PERIOD_PS / 2, 0, point.clock_slew_ps)))
        now += _PERIOD_PS

    def readback():
        for row in (*range(1, len(words)), near):
            access(('read', row, a))
            readbacks.append((now, row, words[row]))

    for row, word in enumerate(words):
        access(('write', row, word))
    readback()
    prior = None
    if standby:
        # Match the legacy stop boundary and use the final full period.
        commands.append((now + _PERIOD_PS * command_phase, (mode, near, 0)))
        now += STANDBY_PERIODS * _PERIOD_PS
        start = now - _PERIOD_PS
        prior = (start - _PERIOD_PS, start)
        stop = now
    else:
        for operation in operations:
            access(operation)
        start = now
        operations *= 2 if held_out else 1
        for operation in operations:
            access(operation)
        stop = now
        readback()
    output = tuple(words[row] if case.mode == 'read' else a for _, row, _ in operations)
    width = len(coverage.lanes_lsb_first)
    return PowerSchedule(point, words, operations, tuple(commands), tuple(clock), tuple(readbacks),
                         (start, stop), prior, now + _PERIOD_PS,
                         _lane_activity(width, tuple(word for _, _, word in operations)),
                         _lane_activity(width, output))


def power_schedule(contract, case):
    """Build one legal, warmed closed train or stopped-clock window."""
    inventory = power_inventory(contract)
    _require_power_case(inventory, case)
    return _power_schedule(contract, case, inventory.coverage)


def _power_deck(contract, plan):
    from generators.sram.timing.sweep import MODEL_FILES, port_waves

    point = plan.point
    voltage, temperature, _ = corner_conditions(point.corner)
    roles = ports_by_role(contract)
    waves = port_waves(contract, plan.commands, plan.end_ps, clock_events=plan.clock)
    nodes = _spice_nodes(contract)
    supply = nodes[roles['primary_power']['name']]
    outputs = contract.port_bits[roles['read_data']['name']]
    terminals = ' '.join(nodes[pin] for pin in contract.terminals)
    lines = ['ZPDK45 SRAM closed-cycle power', '.include "circuit.cdl"',
             f'.lib "{MODEL_FILES[point.corner]}" {point.corner}', f'.temp {temperature}',
             f'Vsupply {supply} 0 {voltage:g}', f'Xmacro {terminals} {contract.data["master"]}']
    for index, (pin, points) in enumerate(waves.items()):
        lines.append(f'Vinput{index} {nodes[pin]} 0 PWL(')
        lines.extend(f'+ {time:.15g}p {voltage * level:.15g}' for time, level in points)
        lines.append('+ )')
    lines.extend(f'Cload{i} {nodes[pin]} 0 {point.load_ff:g}f' for i, pin in enumerate(outputs))
    signals = [*(f'v({nodes[pin]})' for pin in (*waves, *outputs)), _VDD_CURRENT]
    probes = ' '.join(signals)
    step = point.max_step_ps
    lines.extend(('.options method=gear maxord=2', f'.tran {step:g}p {plan.end_ps:g}p 0 {step:g}p',
                  '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
                  f'save {probes}', 'run', f'wrdata {_WAVEFORM_FILE} {probes}', 'quit', '.endc', '.end', ''))
    return '\n'.join(lines), signals


def power_deck(contract, case):
    """Return the SPICE deck and required waveform columns for one case."""
    return _power_deck(contract, power_schedule(contract, case))


@dataclass(frozen=True)
class PowerInputs:
    """One qualified member's loaded circuit, loads.json, models and simulator."""

    circuit: bytes
    rc: bytes
    models: Mapping[str, bytes]
    tool_version: str
    tool_binary_sha256: str


def _parse_strict_json(raw: bytes, label: str):
    """Parse strict JSON without the source-tree tools in a relocated verifier."""
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f'duplicate key {key!r}')
            fields[key] = value
        return fields

    def reject_constant(token):
        raise ValueError(f'non-standard constant {token}')

    def finite_float(token):
        value = float(token)
        if not isfinite(value):
            raise ValueError(f'non-finite number {token}')
        return value

    try:
        value = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=reject_constant,
                           parse_float=finite_float)
        # The decoder's recursion limit differs across Python versions.
        max_depth = 999
        stack = [(value, 1)]
        while stack:
            container, depth = stack.pop()
            if not isinstance(container, (dict, list)):
                continue
            if depth > max_depth:
                raise ValueError(f'nesting exceeds {max_depth} levels')
            children = container.values() if isinstance(container, dict) else container
            stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    except (ValueError, RecursionError) as error:
        raise ValueError(f'{label}: invalid JSON ({error})') from error
    return value


def _power_input_keys(contract, inputs):
    from env.lock import load_lock
    from generators.sram.timing.sweep import require_binary_sha256, tool_identity

    if not isinstance(inputs.circuit, bytes) or not isinstance(inputs.rc, bytes) or not inputs.rc:
        raise ValueError('Missing routed circuit or RC identity')
    master = contract.data['master']
    headers = [line.split() for line in inputs.circuit.decode('ascii').splitlines()
               if re.match(r'(?i)^\s*\.subckt\s+' + re.escape(master) + r'\s', line)]
    if len(headers) != 1 or tuple(headers[0][2:]) != contract.terminals:
        raise ValueError('Routed circuit master or terminal order mismatch')
    circuit_sha256 = sha256(inputs.circuit).hexdigest()
    rc = _parse_strict_json(inputs.rc, 'Power RC manifest')
    if not isinstance(rc, dict) or rc.get('master', master) != master:
        raise ValueError('Power RC manifest master mismatch')
    # The routed-core manifest identifies the member through the contract
    # digest and the loaded circuit's master and terminal header.
    if rc.get('contract_sha256') != contract.sha256:
        raise ValueError('Power RC manifest contract_sha256 mismatch')
    files = rc.get('files')
    if not isinstance(files, dict) or files.get('loaded.spice') != circuit_sha256:
        raise ValueError('Power RC manifest loaded.spice digest mismatch')
    version = next(pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
    if inputs.tool_version != version:
        raise ValueError('Power pieces require the pinned ngspice version')
    binary = require_binary_sha256(inputs.tool_binary_sha256)
    return dict(master=master, contract_sha256=contract.sha256,
                circuit_sha256=circuit_sha256, rc_sha256=sha256(inputs.rc).hexdigest(),
                tool_sha256=sha256(tool_identity(version, legacy_binary=binary)).hexdigest())


def _model_key(inputs, corner):
    from generators.sram.timing.sweep import MODEL_FILES

    filename = MODEL_FILES[corner]
    model = inputs.models.get(filename)
    if not isinstance(model, bytes) or any(
            len(re.findall(rb'(?im)^[ \t]*\.' + directive + rb'[ \t]+' + corner.encode() + rb'[ \t]*\r?$', model)) != 1
            for directive in (b'lib', b'endl')):
        raise ValueError(f'Missing {corner.upper()} model section in {filename}')
    return dict(model_file=filename, model_section=corner, model_sha256=sha256(model).hexdigest())


def _power_piece_key(case, plan, deck, common, model, grid):
    from generators.sram.timing.sweep import canonical, digest

    voltage, temp, _ = corner_conditions(case.corner)
    return dict(**common, **model, grid_sha256=grid, pvt=dict(process=case.corner, voltage=voltage, temperature_c=temp),
                case=asdict(case), stimulus_sha256=digest(canonical(asdict(plan))),
                deck_sha256=digest(deck.encode('ascii')))


def freeze_power_inventory(contract, inventory, inputs):
    """Freeze disjoint per-mode/corner shards and every exact deck key."""
    from generators.sram.timing.sweep import canonical, digest

    validate_power_inventory(contract, inventory)
    common = _power_input_keys(contract, inputs)
    grid = digest(canonical(asdict(inventory)))
    models = {corner: _model_key(inputs, corner) for corner in CORNERS}
    shards = {}
    for case in inventory.cases:
        plan = _power_schedule(contract, case, inventory.coverage)
        deck, _ = _power_deck(contract, plan)
        key = _power_piece_key(case, plan, deck, common, models[case.corner], grid)
        shards.setdefault(case.shard, {})[digest(canonical(key))] = key
    frozen = {name: dict(sha256=digest(canonical(pieces)), pieces=pieces) for name, pieces in shards.items()}
    return dict(schema=1, **common, grid_sha256=grid, shards=frozen)


def verify_power_inventory(contract, inventory, inputs, frozen):
    """Refuse stale identities or incomplete shards before any reuse."""
    from generators.sram.timing.sweep import canonical

    expected = freeze_power_inventory(contract, inventory, inputs)
    if not isinstance(frozen, dict) or frozen.keys() != expected.keys():
        raise ValueError('Invalid frozen power inventory schema')
    for name, value in expected.items():
        if canonical(frozen[name]) != canonical(value):
            raise ValueError(f'Frozen power inventory {name} mismatch')


def _verified_power_piece(contract, case, inputs, key):
    from generators.sram.timing.sweep import canonical, digest

    inventory = power_inventory(contract)
    _require_power_case(inventory, case)
    plan = _power_schedule(contract, case, inventory.coverage)
    deck, signals = _power_deck(contract, plan)
    expected = _power_piece_key(case, plan, deck, _power_input_keys(contract, inputs),
                                _model_key(inputs, case.corner), digest(canonical(asdict(inventory))))
    if not isinstance(key, dict) or key.keys() != expected.keys():
        raise ValueError('Invalid power piece identity')
    for name, value in expected.items():
        if canonical(key[name]) != canonical(value):
            raise ValueError(f'Power piece {name} mismatch')
    return digest(canonical(expected)), plan, deck, signals, expected


def run_power_piece(contract, case, inputs, key, output_directory):
    """Launch the frozen deck in a new directory and save its waveform receipt."""
    from checks.mixed.check import simulate
    from generators.klayout.manifest import executable
    from generators.sram.timing.sweep import atomic_json, simulation_errors

    piece_id, plan, deck, signals, expected = _verified_power_piece(contract, case, inputs, key)
    model_file = expected['model_file']
    model = inputs.models[model_file]
    if sha256(model).hexdigest() != expected['model_sha256']:
        raise ValueError('Power piece model changed before launch')
    binary = Path(executable('ngspice')).resolve(strict=True)
    if sha256(binary.read_bytes()).hexdigest() != inputs.tool_binary_sha256:
        raise ValueError('Power piece ngspice binary digest mismatch')
    probe = subprocess.run([binary, '--version'], capture_output=True, text=True, check=True, timeout=30)
    if re.findall(r'\bngspice-([^\s:]+)', probe.stdout + probe.stderr) != [inputs.tool_version]:
        raise ValueError('Power piece ngspice version mismatch')

    # Exclusive creation prevents a retry or another piece from leaving a
    # waveform here that could be mistaken for output from this launch.
    output_directory.mkdir()
    (output_directory / 'power.cir').write_bytes(deck.encode('ascii'))
    (output_directory / 'circuit.cdl').write_bytes(inputs.circuit)
    (output_directory / model_file).write_bytes(model)
    log = output_directory / 'spice.log'
    simulate([binary, '-n', '-b', 'power.cir'], output_directory, log)
    errors = simulation_errors(log)
    if errors:
        raise ValueError(f'Power piece ngspice diagnostic: {errors[0]}')

    data = (output_directory / _WAVEFORM_FILE).read_bytes()
    _scheduled_power_waveform(contract, plan, signals, expected['pvt']['voltage'], data)
    receipt = dict(piece_id=piece_id, waveform_sha256=sha256(data).hexdigest())
    atomic_json(output_directory / _RUN_RECEIPT_FILE, receipt)
    return receipt


def record_power_run(contract, case, inputs, key, waveform_path):
    """Recover the receipt from a completed launch of this piece."""
    piece_id, plan, _, signals, expected = _verified_power_piece(contract, case, inputs, key)
    data = waveform_path.read_bytes()
    _scheduled_power_waveform(contract, plan, signals, expected['pvt']['voltage'], data)
    try:
        receipt = _parse_strict_json(waveform_path.with_name(_RUN_RECEIPT_FILE).read_bytes(), 'Power run receipt')
    except (FileNotFoundError, ValueError) as error:
        raise ValueError('Missing or invalid receipt from a power piece launch') from error
    if waveform_path.name != _WAVEFORM_FILE or receipt != dict(
            piece_id=piece_id, waveform_sha256=sha256(data).hexdigest()):
        raise ValueError('Power waveform does not match its saved run receipt')
    return receipt


def _power_waveform(data, signals):
    with BytesIO(data) as stream:
        if stream.readline().decode('ascii').lower().split() != ['time', *signals]:
            raise ValueError(f'Missing waveform columns: {signals}')
        rows = [tuple(map(float, line.split())) for line in stream]
    if not rows or any(len(row) != 1 + len(signals) for row in rows):
        raise ValueError(f'Incomplete waveform columns: {signals}')
    times, *values = zip(*rows, strict=True)
    return Waveform((time * 1e12 for time in times), dict(zip(signals, values, strict=True)))


def _scheduled_power_waveform(contract, plan, signals, voltage, data):
    from generators.sram.timing.sweep import clock_ramps, port_waves

    raw = _power_waveform(data, signals)
    end = raw.times[-1]
    if abs(end - plan.end_ps) > _TRACE_TIME_TOLERANCE_PS:
        raise ValueError('Power waveform duration does not match the piece schedule')
    if any(b - a > plan.point.max_step_ps + _TRACE_TIME_TOLERANCE_PS for a, b in pairwise(raw.times)):
        raise ValueError('Power waveform time step exceeds the piece schedule')
    nodes = _spice_nodes(contract)
    clock = contract.data['sample']['pin']
    if plan.prior_leakage_window_ps is not None:
        quiet_start = clock_ramps(plan.clock)[-1][0]
        if raw.bounds(f'v({nodes[clock]})', quiet_start, plan.window_ps[1])[1] > voltage * SETTLED_LOW:
            raise ValueError('Clock did not remain low throughout standby')

    waves = port_waves(contract, plan.commands, plan.end_ps, clock_events=plan.clock)
    for pin, points in waves.items():
        signal = f'v({nodes[pin]})'
        # The observed end can round to either side of the deck's stop time.
        points[-1] = end, points[-1][1]
        for (start, before), (stop, after) in pairwise(points):
            initial = voltage * before
            slope = voltage * (after - before) / (stop - start)
            # Compare both sets of PWL knots. All intermediate differences are
            # linear, so neither a missing edge nor an extra pulse can hide.
            if any(abs(value - (initial + slope * (time - start))) > _DRIVEN_PIN_TOLERANCE_V
                   for time, value in raw.window(signal, start, stop)):
                label = 'clock edge schedule' if pin == clock else f'driven pin {pin}'
                raise ValueError(f'Power waveform {label} does not match the piece schedule')

    read_data = ports_by_role(contract)['read_data']['name']
    outputs = contract.port_bits[read_data][::-1]
    period = plan.point.period_ps
    # Skip the initial write and verification pass over all rows. The train
    # includes both warm-up reads and every read in the measurement window.
    train_reads = tuple(((time // period + 1) * period, row, plan.initial_words[row])
                        for time, (mode, row, _) in plan.commands[2 * len(plan.initial_words):]
                        if mode == 'read' and time < plan.window_ps[1])
    # Use the routed check's settled window at the end of each cycle.
    for stop, row, word in (*plan.readbacks, *train_reads):
        for bit, pin in enumerate(outputs):
            low, high = raw.bounds(f'v({nodes[pin]})', stop - period / 20, stop)
            if (low < voltage * SETTLED_HIGH if word & (1 << bit) else high > voltage * SETTLED_LOW):
                raise ValueError(f'Power waveform {pin} failed settled readback for row {row} at {stop:g} ps')

    half_supply = voltage / 2
    for pin, expected in zip(outputs, plan.dout_activity, strict=True):
        levels = (value >= half_supply for _, value in raw.window(f'v({nodes[pin]})', *plan.window_ps))
        rises = falls = 0
        for before, after in pairwise(levels):
            rises += not before and after
            falls += before and not after
        if (rises, falls) != (expected.rise, expected.fall):
            raise ValueError(f'Power waveform {pin} transitions differ from the piece schedule')
    return raw


def integrate_power_piece(contract, case, inputs, key, waveform_path, *, receipt):
    """Measure the frozen window from the VDD trace matching its run receipt."""
    from generators.sram.timing.sweep import integral

    piece_id, plan, _, signals, expected = _verified_power_piece(contract, case, inputs, key)
    voltage = expected['pvt']['voltage']
    if not isinstance(receipt, dict) or receipt.keys() != {'piece_id', 'waveform_sha256'}:
        raise ValueError('Invalid power waveform receipt')
    if receipt['piece_id'] != piece_id:
        raise ValueError('Power waveform receipt piece ID mismatch')
    # Parse the same snapshot that was hashed, even if the path is replaced.
    data = waveform_path.read_bytes()
    if sha256(data).hexdigest() != receipt['waveform_sha256']:
        raise ValueError('Power waveform digest mismatch')
    raw = _scheduled_power_waveform(contract, plan, signals, voltage, data)
    start, stop = plan.window_ps
    drawn = supply_fj(integral(raw.window(_VDD_CURRENT, start, stop)), voltage)
    if drawn < 0:
        raise ValueError('Wrong VDD source integral sign')
    result = dict(piece_id=piece_id, window_ps=plan.window_ps, supply_fj=drawn)
    if plan.prior_leakage_window_ps is not None:
        standby_drift(lambda a, b: -integral(raw.window(_VDD_CURRENT, a, b)) / (b - a), stop)
        prior_start, prior_stop = plan.prior_leakage_window_ps
        prior = supply_fj(integral(raw.window(_VDD_CURRENT, prior_start, prior_stop)), voltage)
        if prior <= 0:
            raise ValueError('Expected positive VDD consumption in the prior standby window')
        drift = (drawn - prior) / prior
        if abs(drift) > _STANDBY_REL_TOLERANCE:
            raise ValueError(f'Standby leakage period drift {drift:.3%} exceeds {_STANDBY_REL_TOLERANCE:.3%}')
        result.update(leakage_uw=drawn * 1000 / (stop - start), relative_period_drift=drift)
    return result


def power_filename(contract, corner):
    from generators.sram.timing.liberty import library_name

    return library_name(contract, corner, 'max') + POWER_NAME_SUFFIX + '.power.lib'


def read_power_view(text, timing, corner, *, contract):
    """Opt in to the power view bound to these exact late timing bytes."""
    from generators.sram.timing.liberty import _read_library, read_library

    if not text.startswith(f'/* {POWER_MARKER}:'):
        raise ValueError('Missing SRAM power-only Liberty header')
    bound = re.findall(r'(?m)^/\* Timing view SHA-256: ([0-9a-f]{64}) \*/$', text)
    if bound != [sha256(timing).hexdigest()]:
        raise ValueError('SRAM power-only timing view SHA-256 mismatch')
    baseline = read_library(timing.decode('ascii'), corner, 'max', contract=contract, measured=True)
    power = _read_library(text, corner, 'max', contract=contract, measured=True, power=True, power_only=True)
    if replace(baseline, clock_power=power.clock_power, leakage_power=power.leakage_power) != power:
        raise ValueError('SRAM power-only view differs from the timing view outside the power data')
    return power


def emit_power_view(timing, corner, table, leakage_uw, *, contract):
    """Generate a separate power analysis file from the corresponding timing view."""
    from generators.sram.timing.liberty import _emit, _validated_power, library_name, read_library

    if type(leakage_uw) not in (int, float) or not isfinite(leakage_uw) or leakage_uw <= 0:
        raise ValueError('Expected finite positive power-view leakage in µW')
    record = read_library(timing.decode('ascii'), corner, 'max', contract=contract, measured=True)
    record = replace(record, clock_power=_validated_power(table, contract), leakage_power=leakage_uw)
    name = library_name(contract, corner, 'max') + POWER_NAME_SUFFIX
    text = _emit(contract, record, name, timing_sha256=sha256(timing).hexdigest())
    if read_power_view(text, timing, corner, contract=contract) != record:
        raise ValueError(f'{name}: power differs after Liberty round trip')
    return text
