# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Closed public-port histories and independent VDD integrals on the routed 4×2."""
from dataclasses import asdict, dataclass, replace
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
import re
from tempfile import mkdtemp
from types import SimpleNamespace

from checks.common import ROOT, job_budget, write_json
from checks.mixed.check import simulate
from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.klayout.manifest import executable
from generators.sram.timing.pieces import qualified_inputs
from generators.sram.timing.power import Counts, MODE_LEVELS, decompose, leakage_fj, supply_fj, switching_fj
from generators.sram.timing.power import STANDBY_PERIODS
from generators.sram.timing.stimulus import Point, SETTLED_HIGH, SETTLED_LOW, TIME_TOLERANCE_PS
from generators.sram.timing.stimulus import Waveform, _spice_nodes, ports_by_role
from generators.sram.timing.sweep import MODEL_FILES, experiment_deck, integral, port_waves, vector, wave_columns


PERIOD_PS = 1600.
STANDBY_REFERENCE_PERIODS = 256
STANDBY_REL_TOLERANCE = .001
VOLTAGE = corner_conditions('tt')[0]
PATTERN = (0, 3, 0, 3)
SLEWS_PS = GRIDS['pilot'].slews_ps
ANCHOR_FF = 2.
CORE_WORK = ROOT / 'build/checks/sram/core'


@dataclass(frozen=True)
class History:
    mode: str
    kind: str
    pattern: tuple[int, ...]
    operations: tuple[tuple[str, int, int], ...]
    rail_words: tuple[int, ...]
    start_ps: float
    stop_ps: float
    leak_start_ps: float
    leak_stop_ps: float
    standby_clock_fall_ps: float | None = None

    @property
    def key(self):
        return f'{self.mode}_{self.kind}'


class IntegrationDisagreement(ValueError):
    """The native and exported current integrals disagree at this step size."""


class TransientConvergence(ValueError):
    """ngspice stopped before producing a complete transient."""


class Schedule:
    def __init__(self, point, holdout, *, iteration_limit=None):
        self.point = point
        self.iteration_limit = iteration_limit
        self.address, self.neighbor = 0, 3
        self.commands, self.clock, self.readbacks, self.histories = [], [], [], []
        self.now = PERIOD_PS
        self.command_phase, self.rise_phase = (.12, .32) if holdout else (.08, .28)
        self.repetitions = 2 if holdout else 1

    def access(self, operation):
        self.commands.append((self.now + PERIOD_PS * self.command_phase, operation))
        rise = self.now + PERIOD_PS * self.rise_phase
        self.clock.extend(((rise, 1, self.point.clock_slew_ps),
                           (rise + PERIOD_PS / 2, 0, self.point.clock_slew_ps)))
        self.now += PERIOD_PS

    def readback(self, pattern, label, addresses=(1, 2, 3, 0)):
        for address in addresses:
            self.access(('read', address, 0))
            self.readbacks.append((label, address, pattern[address], self.now))

    def initialize(self, pattern, label):
        for address, word in enumerate(pattern):
            self.access(('write', address, word))
        self.readback(pattern, label)

    def quiescent(self, operation, periods=3):
        self.commands.append((self.now + PERIOD_PS * self.command_phase, operation))
        self.now += periods * PERIOD_PS
        return self.now - PERIOD_PS, self.now

    def add(self, mode, cycling):
        kind = 'cycling' if cycling else 'held'
        op_mode = 'idle-read' if mode == 'idle' else mode
        base = (op_mode, 0, 0)
        other = {'read': (op_mode, 3, 0), 'write': (op_mode, 0, 3), 'idle': (op_mode, 3, 3)}
        pair = (other[mode] if cycling else base, base)
        expected = (3 if cycling and mode == 'read' else 0, 0)
        leak_start, leak_stop = self.quiescent(base)
        for operation in pair:  # Warm the repeating train through one complete pair.
            self.access(operation)
        start = self.now
        operations = pair * self.repetitions
        for operation in operations:
            self.access(operation)
        self.histories.append(History(mode, kind, PATTERN, operations, expected * self.repetitions,
                                      start, self.now, leak_start, leak_stop))
        label = f'{mode}_{kind}_closed'
        if self.iteration_limit is not None and mode == 'idle' and cycling:
            # On a retry, prepare the first verification address with CS
            # still low and switch one address bit at a time. Coincident
            # input ramps after this window caused minimum-timestep failures.
            self.commands.append((self.now + PERIOD_PS / 4, ('idle-read', 1, 0)))
            self.now += PERIOD_PS
            self.readback(PATTERN, label, (1, 3, 2, 0))
        else:
            self.readback(PATTERN, label)

    def standby(self, pattern, periods=STANDBY_PERIODS):
        name = 'standby' + ''.join(map(str, pattern))
        self.initialize(pattern, f'{name}_initialized')
        fall = self.clock[-1][0]
        start, stop = self.quiescent(('idle-read', 0, 0), periods)
        self.histories.append(History('idle', name, pattern, (), (),
                                      start, stop, start, stop, fall))

    @property
    def end_ps(self):
        return self.now + PERIOD_PS


def qualified_circuit(contract, ngspice_version, corner, core_result):
    model = (ROOT / 'models/lib' / MODEL_FILES[corner]).read_bytes()
    record = json.loads(core_result.read_bytes())
    if record['status'] != 'pass' or record['tool_versions']['ngspice'] != ngspice_version:
        raise ValueError('Routed power requires a passing core extraction with matching ngspice')
    return qualified_inputs(CORE_WORK, contract, record['measurements'], model=model,
                            grid=json.dumps((SLEWS_PS, ANCHOR_FF)).encode('ascii'),
                            tool=Path(executable('ngspice')).read_bytes(),
                            required_corners=tuple(CORNERS))


def deck(contract, schedule):
    waves = port_waves(contract, schedule.commands, schedule.end_ps, clock_events=schedule.clock)
    nodes = _spice_nodes(contract)
    observed = tuple(pin for port in contract.data['ports_in_order'] if port['direction'] != 'inout'
                     for pin in contract.port_bits[port['name']])
    signals = [f'v({nodes[pin]})' for pin in observed] + ['i(vsupply)', 'i(vinput0)']
    plan = schedule
    if schedule.point.load_ff == 0:
        # The timing pilot requires a positive load to generate its template.
        # A zero-load power endpoint leaves both external capacitors out.
        plan = SimpleNamespace(point=replace(schedule.point, load_ff=ANCHOR_FF),
                               address=schedule.address, neighbor=schedule.neighbor,
                               end_ps=schedule.end_ps)
    text = experiment_deck(contract, plan, waves, signals)
    if plan is not schedule:
        text = re.sub(r'(?m)^Cload\d+ [^\n]*\n', '', text)
    # Gear damps the trapezoidal ringing seen in the stopped-clock current
    # of the extracted network. The exported integral still uses trapezoids.
    options = '.options method=gear maxord=2'
    if schedule.iteration_limit is not None:
        options += f' itl4={schedule.iteration_limit}'
    text = text.replace('\n.tran ', f'\n{options}\n.tran ', 1)
    measures = []
    for history in schedule.histories:
        windows = [('gross', history.start_ps, history.stop_ps),
                   ('leak', history.leak_start_ps, history.leak_stop_ps)]
        if history.standby_clock_fall_ps is not None:
            windows.append(('priorleak', history.leak_start_ps - PERIOD_PS, history.leak_start_ps))
        for kind, start, stop in windows:
            measures.append(f'meas tran {kind}_{history.key} INTEG i(vsupply) FROM={start:g}p TO={stop:g}p')
    return text.replace('\nwrdata ', '\n' + '\n'.join(measures) + '\nwrdata '), observed, signals


def _settled(wave, outputs, word, stop, label):
    bounds = {}
    for index, pin in enumerate(reversed(outputs)):
        low, high = wave.bounds(pin, stop - PERIOD_PS / 20, stop)
        if (low < SETTLED_HIGH if word & (1 << index) else high > SETTLED_LOW):
            raise ValueError(f'{label}: {pin} failed settled readback')
        bounds[pin] = (low, high)
    return bounds


def _edges(wave, pin, start, stop):
    samples = wave.window(pin, start, stop)
    found = []
    for (left, a), (right, b) in zip(samples, samples[1:]):
        if a < .5 <= b or b <= .5 < a:
            found.append((left + (right - left) * (.5 - a) / (b - a), b > a))
    return found


def _counts(edges):
    rises = sum(rising for _, rising in edges)
    return Counts(rises, len(edges) - rises)


def _checked_integral(raw, native, kind, history, start, stop, independent, voltage=VOLTAGE):
    drawn = supply_fj(integral(raw.window('i(vsupply)', start, stop)), voltage)
    name = f'{kind}_{history.key}'
    if name not in native:
        raise ValueError(f'Missing independent ngspice integral {name}')
    if min(native[name], drawn) < 0:
        raise ValueError(f'{name}: wrong VDD source integral sign')
    # The ngspice command prints six significant digits. Allow for rounding
    # plus the measurement command's treatment of the two window boundaries.
    if not isclose(native[name], drawn, rel_tol=5e-4, abs_tol=1e-4):
        raise IntegrationDisagreement(
            f'{name}: ngspice integral {native[name]:g} fJ differs from trace {drawn:g} fJ')
    return (native[name] if independent else drawn), drawn, native[name]


def _clock_source_fj(raw, voltage_signal, start, stop):
    voltage = raw.window(voltage_signal, start, stop)
    current = raw.window('i(vinput0)', start, stop)
    # A enters the positive terminal of the clock source. Integrate the
    # instantaneous power delivered to the macro in W·ps and convert to fJ.
    return -1000 * integral(tuple((time, volts * amps) for (time, volts), (_, amps)
                                  in zip(voltage, current, strict=True)))


def _standby_settle(raw, native, history, leakage, independent, voltage=VOLTAGE):
    start = history.leak_start_ps
    earlier, trace, spice = _checked_integral(raw, native, 'priorleak', history,
                                             start - PERIOD_PS, start, independent, voltage)
    earlier_uw = earlier * 1000 / PERIOD_PS
    drift = (leakage - earlier_uw) / earlier_uw if earlier_uw > 0 else float('inf')
    if abs(drift) > STANDBY_REL_TOLERANCE:
        raise ValueError(f'{history.key}: standby leakage did not settle: period drift {drift:.3%} '
                         f'exceeds {STANDBY_REL_TOLERANCE:.3%}')
    fall = history.standby_clock_fall_ps
    early_start, early_stop = fall + 1250, fall + 2250
    early = supply_fj(integral(raw.window('i(vsupply)', early_start, early_stop)), voltage)
    return dict(windows_ps=((start - PERIOD_PS, start), (start, history.leak_stop_ps)),
                windows_from_clock_fall_ps=((start - PERIOD_PS - fall, start - fall),
                                            (start - fall, history.leak_stop_ps - fall)),
                period_leakage_uw=(earlier_uw, leakage), relative_period_drift=drift,
                relative_tolerance=STANDBY_REL_TOLERANCE, prior_trace_fj=trace, prior_native_fj=spice,
                early_window_from_clock_fall_ps=(1250, 2250),
                early_window_leakage_uw=early * 1000 / (early_stop - early_start))


def measure(directory, contract, schedule, circuit, *, independent):
    corner = schedule.point.corner
    voltage = corner_conditions(corner)[0]
    (directory / 'circuit.cdl').write_bytes(circuit.circuit)
    (directory / MODEL_FILES[corner]).write_bytes(circuit.model)
    text, observed, signals = deck(contract, schedule)
    (directory / 'coupon.cir').write_text(text, encoding='ascii')
    log_path = directory / 'ngspice.log'
    simulate((executable('ngspice'), '-b', 'coupon.cir'), directory, log_path, timeout=1800)
    log = log_path.read_text()
    failure = re.search(r'(?m)^doAnalyses: TRAN:\s+Timestep too small;[^\r\n]+', log)
    if failure:
        raise TransientConvergence(failure[0])
    native = {key: supply_fj(float(value) * 1e12, voltage)
              for key, value in re.findall(r'(?m)^((?:gross|leak|priorleak)_\w+) *= *([-+\d.eE]+)', log)}
    raw = wave_columns(directory / 'waveform.dat', signals)
    evidence = dict(point=asdict(schedule.point), attempt=directory.name, iteration_limit=schedule.iteration_limit,
                    integration='ngspice INTEG' if independent else 'trace trapezoids',
                    circuit_sha256=sha256(circuit.circuit).hexdigest(),
                    deck_sha256=sha256(text.encode('ascii')).hexdigest(),
                    **_trace_evidence(contract, schedule, raw, native, observed, signals, independent))
    write_json(directory / 'evidence.json', evidence)
    return evidence


def _trace_evidence(contract, schedule, raw, native, observed, signals, independent):
    voltage = corner_conditions(schedule.point.corner)[0]
    clock, cs, we, *data = observed
    outputs = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    inputs = data[:-len(outputs)]
    wave = Waveform(raw.times, {pin: [value / voltage for value in raw.signals[signal]]
                               for pin, signal in zip(observed, signals[:len(observed)], strict=True)})
    readbacks = []
    for label, address, word, stop in schedule.readbacks:
        bounds = _settled(wave, outputs, word, stop, f'{label} row {address}')
        readbacks.append(dict(label=label, address=address, word=word, end_ps=stop, output_bounds_vdd=bounds))

    records = {}
    for history in schedule.histories:
        start, stop = history.start_ps, history.stop_ps
        clock_edges = _edges(wave, clock, start, stop)
        clock_count = _counts(clock_edges)
        if clock_count.rise != len(history.operations):
            raise ValueError(f'{history.key}: wrong number of rising and falling clock edges')
        standby = history.standby_clock_fall_ps is not None
        quiescent_start = history.leak_start_ps - PERIOD_PS if standby else history.leak_start_ps
        if wave.bounds(clock, quiescent_start, history.leak_stop_ps)[1] > SETTLED_LOW:
            raise ValueError(f'{history.key}: clock was not held low in the quiescent window')
        clock_observations = []
        for index in range(clock_count.rise):
            boundary = start + index * PERIOD_PS
            for rising, lo, hi, phase in ((True, 0., .5, schedule.rise_phase),
                                          (False, .5, 1., schedule.rise_phase + .5)):
                center, slew = wave.edge(clock, rising, boundary + lo * PERIOD_PS, boundary + hi * PERIOD_PS)
                if (abs(slew - schedule.point.clock_slew_ps) > TIME_TOLERANCE_PS or
                        abs(center - boundary - phase * PERIOD_PS) > TIME_TOLERANCE_PS):
                    raise ValueError(f'{history.key}: unexpected clock crossing or slew')
                clock_observations.append(dict(time_ps=center, rising=rising, slew_ps=slew))
        for pin, level in zip((cs, we), MODE_LEVELS[history.mode], strict=True):
            bounds = wave.bounds(pin, quiescent_start, stop)
            if not all(isclose(value, level, abs_tol=1e-6) for value in bounds):
                raise ValueError(f'{history.key}: {pin} changed or selected the wrong mode')
        input_activity = {}
        vectors = [vector(contract, op) for op in (history.operations[-1:] + history.operations)]
        for pin in inputs:
            events = _edges(wave, pin, start, stop)
            levels = [values[pin] for values in vectors]
            expected = [bool(b) for a, b in zip(levels, levels[1:]) if a != b]
            if [rise for _, rise in events] != expected:
                raise ValueError(f'{history.key}: {pin} input transitions differ from the closed history')
            count = _counts(events)
            duty = integral(wave.window(pin, start, stop)) / (stop - start)
            input_activity[pin] = dict(counts=asdict(count), duty=duty)
        output_edges = [_edges(wave, pin, start, stop) for pin in outputs]
        output_counts = [_counts(edges) for edges in output_edges]
        expected_pairs = clock_count.rise // 2 if history.key == 'read_cycling' else 0
        if any(count.rise != expected_pairs for count in output_counts):
            raise ValueError(f'{history.key}: unexpected DOUT transitions')
        start_output = _settled(wave, outputs, history.pattern[0], start, history.key)
        stop_output = _settled(wave, outputs, history.pattern[0], stop, history.key)
        for index, word in enumerate(history.rail_words, 1):
            _settled(wave, outputs, word, start + index * PERIOD_PS, history.key)

        gross, trace_gross, native_gross = _checked_integral(
            raw, native, 'gross', history, start, stop, independent, voltage)
        baseline, trace_leak, native_leak = _checked_integral(
            raw, native, 'leak', history, history.leak_start_ps, history.leak_stop_ps, independent, voltage)
        leakage = baseline * 1000 / (history.leak_stop_ps - history.leak_start_ps)
        switching = switching_fj([schedule.point.load_ff] * len(outputs), output_counts, voltage)
        energy = decompose(gross, switching, leakage_fj(leakage, stop - start))
        records[history.key] = dict(
            **asdict(history), clock_edges=clock_observations, clock_counts=asdict(clock_count),
            input_activity=input_activity,
            boundary_outputs_vdd=dict(start=start_output, stop=stop_output),
            output_edges=dict(zip(outputs, output_edges, strict=True)),
            output_counts=dict(zip(outputs, map(asdict, output_counts), strict=True)),
            elapsed_ps=stop-start, data_slew_ps=schedule.point.data_slew_ps,
            loads_ff=dict.fromkeys(outputs, schedule.point.load_ff), leakage_uw=leakage,
            leakage_window_kind='settled_standby' if standby else 'preclock_mode',
            gross_fj=gross, energy=asdict(energy), trace_gross_fj=trace_gross,
            native_gross_fj=native_gross, trace_baseline_fj=trace_leak, native_baseline_fj=native_leak,
            upstream_clock_source_fj=_clock_source_fj(raw, signals[0], start, stop))
        if standby:
            records[history.key]['standby_settle'] = _standby_settle(
                raw, native, history, leakage, independent, voltage)
    return dict(histories=records, state_readbacks=readbacks)


def make_schedule(slew, load, step, holdout, *, corner='tt', iteration_limit=None, standby_reference=None):
    point = Point(corner=corner, clock_slew_ps=slew, load_ff=load, period_ps=PERIOD_PS, max_step_ps=step)
    schedule = Schedule(point, holdout, iteration_limit=iteration_limit)
    if standby_reference is not None:
        schedule.standby(standby_reference, STANDBY_REFERENCE_PERIODS)
        return schedule
    schedule.initialize(PATTERN, 'workload_initialized')
    for mode in MODE_LEVELS:
        for cycling in (False, True):
            schedule.add(mode, cycling)
    if not holdout and slew == 20.:
        for pattern in (PATTERN, *((word,) * len(PATTERN) for word in range(4))):
            schedule.standby(pattern)
    return schedule


def run_point(work: Path, contract, circuit, slew, load, *, corner='tt', holdout=False, standby_reference=None):
    label = 'standby-reference' if standby_reference is not None else 'holdout' if holdout else 'sample'
    # Keep the maximum interval at or below half of the shortest input
    # transition. The independent holdout halves the sample's interval.
    step = min(slew / 2, 4.)
    if holdout:
        step /= 2
    directory = work / f'{label}-{slew:g}ps-{load:g}fF'
    directory.mkdir(parents=True, exist_ok=True)
    piece = directory / 'piece.json'
    inputs = {name: sha256(value).hexdigest() for name, value in vars(circuit).items()}

    def identity(schedule):
        text, _, _ = deck(contract, schedule)
        return dict(
            inputs, contract=contract.sha256, deck=sha256(text.encode('ascii')).hexdigest(),
            meter=sha256(Path(__file__).read_bytes()).hexdigest(),
            history=_evidence_digest([asdict(row) for row in schedule.histories]),
            integration='native' if holdout else 'trace',
        )

    if piece.is_file():
        saved = json.loads(piece.read_bytes())
        evidence = saved['evidence']
        saved_step = evidence['point']['max_step_ps']
        schedule = make_schedule(slew, load, saved_step, holdout, corner=corner,
                                 iteration_limit=evidence['iteration_limit'], standby_reference=standby_reference)
        if (evidence['point'] == asdict(schedule.point) and saved['identity'] == identity(schedule)
                and saved['evidence_sha256'] == _evidence_digest(evidence)):
            print(f'Reusing {corner} {directory.name} at {saved_step:g} ps', flush=True)
            return evidence
    iteration_limit = None
    attempts = 3 if holdout else 4
    for attempt in range(attempts):
        schedule = make_schedule(slew, load, step, holdout, corner=corner,
                                 iteration_limit=iteration_limit, standby_reference=standby_reference)
        attempt_directory = Path(mkdtemp(prefix='attempt-', dir=directory))
        print(f'Running {corner} {directory.name} at {step:g} ps', flush=True)
        try:
            evidence = measure(attempt_directory, contract, schedule, circuit, independent=holdout)
            temporary = attempt_directory / 'piece.json'
            write_json(temporary, dict(identity=identity(schedule), evidence=evidence,
                                       evidence_sha256=_evidence_digest(evidence)))
            temporary.replace(piece)
            return evidence
        except (IntegrationDisagreement, TransientConvergence) as exc:
            if attempt == attempts - 1:
                raise
            if isinstance(exc, TransientConvergence):
                # Move the adaptive grid and give Newton more iterations.
                step *= .8
                iteration_limit = 80
            elif not holdout and step in (2., 1.5):
                step -= .5
            else:
                step /= 2
            print(f'{exc}. Replaying with a {step:g} ps maximum step.', flush=True)


def _evidence_digest(evidence):
    return sha256(json.dumps(evidence, sort_keys=True, allow_nan=False).encode('ascii')).hexdigest()


def reference_leakage(work, contract, spice_version, core_result, nominal, pattern):
    corner = nominal['point']['corner']
    circuit = qualified_circuit(contract, spice_version, corner, core_result)
    evidence = run_point(work, contract, circuit, nominal['point']['clock_slew_ps'], ANCHOR_FF,
                         corner=corner, standby_reference=tuple(pattern))
    reference, = evidence['histories'].values()
    return reference


def characterize(work, contract, spice_version, core_result, corners):
    """Measure the anchor grid and independent workloads at anchor and endpoints."""
    nominal = 20.
    maximum = ports_by_role(contract)['read_data']['max_capacitance_ff']
    order = (nominal, *(slew for slew in SLEWS_PS if slew != nominal))
    points = [(False, slew, ANCHOR_FF) for slew in order]
    points += [(True, slew, ANCHOR_FF) for slew in order]
    points += [(True, nominal, load) for load in (0., maximum)]
    by_corner = {corner: {} for corner in corners}
    failures = []
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        pending = {}
        for corner in corners:
            circuit = qualified_circuit(contract, spice_version, corner, core_result)
            for holdout, slew, load in points:
                future = pool.submit(run_point, work / corner, contract, circuit,
                                     slew, load, corner=corner, holdout=holdout)
                pending[future] = corner, (holdout, slew, load)
        for future in as_completed(pending):
            corner, point = pending[future]
            try:
                by_corner[corner][point] = future.result()
            except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                message = f'{corner}: {point}: {exc}'
                print(message, flush=True)
                failures.append(message)
    if failures:
        raise ValueError('\n'.join(failures))
    return by_corner
