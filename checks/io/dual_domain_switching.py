# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure schematic switching for banked IO at 27 °C."""

import argparse
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from checks.io.shifter_dc import LIBRARIES
from checks.io.spice import crossing
from checks.models.thkox import bench
from checks.schematic.installed import validate_file
from env.lock import load_lock
from generators.io.active_circuits import PADS
from generators.io.active_layout import pad_layout
from generators.io.catalog import BANKS, CELLS, Bank
from generators.io.shifters import CIRCUITS, Device, device_line
from generators.io.views import cdl
from generators.klayout.manifest import executable
from generators.symbols.generate import all_contracts


THKOX_MODEL = 'zpdk45_thkox.lib'
THKOX_AC13_SHA256 = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
TEMPERATURE_C = 27

COVERAGE = (
    f'Schematic transient measurements at {TEMPERATURE_C} °C use the settled-DC thick-oxide model. '
    'These transient figures are unqualified for timing sign-off. '
    'Excursion figures apply to a 0.1 ns input edge without layout capacitance. '
    'The 10 kΩ pull-down drive condition is a project value. '
    'IO_OUT_IO was loaded only by the fixture capacitor.'
)
CORE, IO = Bank.CORE, Bank.IO
CIRCUIT_NAMES = (*CIRCUITS, *PADS)
THIN_MODELS = {'nfet_core', 'pfet_core'}
PAIRS = {'VGS': (1, 2), 'VGD': (1, 0), 'VDS': (0, 2)}
RAIL_CURRENTS = {'VDDC': 'i(vvddc)', 'VDDIO': 'i(vvddio)'}

# Project values for this check. VIL/VIH are exercised acceptance bounds.
# The terminal ceiling allows 100 mV of overshoot above the nominal core rail.
EDGE_NS = 0.1
MAX_STEP_NS = 0.02
SETTLE_NS = 5
VIL_FRACTION, VIH_FRACTION = 0.2, 0.8
VOL_FRACTION, VOH_FRACTION = 0.1, 0.9
LEVEL_MARGIN_V = 0.05
STIMULUS_TOLERANCE_V = 1e-6
TIMING_BANDS_NS = {'delay': (-0.05, 70), 'edge': (0.0, 70)}
# A resistively biased pad approaches its threshold on a much slower RC edge.
READBACK_DELAY_BAND_NS = (-10, 70)
CURRENT_BANDS_A = {'VDDC': {'peak': (0.0, 1e-3), 'static': (0.0, 1e-4)},
                   'VDDIO': {'peak': (0.0, 1e-2), 'static': (0.0, 5e-4)}}
THIN_MAX_V = 1.1
LOAD_BANDS_F = {'signal': (1e-15, 10e-15), 'pad': (10e-15, 2e-12)}
SIGNAL_LOAD_F = 10e-15
PAD_LOAD_F = 2e-12
PULL_OHM = 10_000
RELEASE_DELTA_V = 1e-3
LEAKAGE_MAX_A = RELEASE_DELTA_V / PULL_OHM

# Each phase finishes before the next ramp. Timing uses the initial full-rail
# transitions. The last two data phases test the VIL/VIH acceptance endpoints.
DATA_ENDS_NS = (10, 90, 170, 250, 330)
DATA_FRACTIONS = (0, 1, 0, VIH_FRACTION, VIL_FRACTION)
# After the initial operating point, allow 400 ns per bias phase, or twenty
# nominal time constants for the pull resistor and pad capacitor.
BIAS_ENDS_NS = (10, 410, 810, 1210, 1610, 2010, 2410)


def _require(condition, message, error=ValueError):
    if not condition:
        raise error(message() if callable(message) else message)


class LimitError(ValueError):
    def __init__(self, criterion, message):
        super().__init__(message)
        self.criterion = criterion


@dataclass(frozen=True)
class Load:
    node: str
    bank: Bank
    farads: float


@dataclass(frozen=True)
class Fixture:
    name: str
    devices: tuple[Device, ...]
    clamps: tuple[str, ...]
    source: str
    source_bank: Bank
    output: str
    output_bank: Bank
    loads: tuple[Load, ...]


def voltage(bank):
    return BANKS[bank].nominal_supply_v


def placed(name, prefix, **ports):
    """Bind a source circuit's guarded devices to the bench's actual nets."""
    circuit = (CIRCUITS | PADS)[name]
    rails = {rail: rail for bank in CELLS[name].banks for rail in BANKS[bank].rails}
    bindings = rails | ports
    _require(bindings.keys() == set(CELLS[name].pin_order), lambda: f'{name}: fixture requires all formal ports')
    return tuple(replace(device, name=prefix + '_' + device.name,
                         nets=tuple(bindings.get(net, prefix + '_' + net) for net in device.nets))
                 for device in circuit.devices)


def fixture(name):
    if name in CIRCUITS:
        source_bank, target_bank = CELLS[name].banks
        return Fixture(name, placed(name, 'dut', A='A', Y='Y'), (), 'A', source_bank,
                       'Y', target_bank, (Load('Y', target_bank, SIGNAL_LOAD_F),))

    # The existing pad views are IO-bank local. Instantiate the existing
    # shifters at the fixture boundary to obtain the requested core ports.
    # Reuse the pad generator's diode cards, including their drawn dimensions.
    clamps = tuple(line for line in cdl(pad_layout(PADS[name])).splitlines()
                   if line.startswith('XCLAMP_'))
    _require(len(clamps) == len(CELLS[name].clamps), lambda: f'{name}: incomplete pad clamp inventory')
    loads = (Load('PAD', IO, PAD_LOAD_F),)
    if name == 'IO_IN_IO':
        devices = (*placed(name, 'pad', PAD='PAD', Y='RECEIVER_IO'),
                   *placed('IO_DOWN', 'read', A='RECEIVER_IO', Y='Y'))
        return Fixture(name, devices, clamps, 'PAD', IO, 'Y', CORE,
                       (*loads, Load('Y', CORE, SIGNAL_LOAD_F)))

    devices = placed('IO_UP', 'data', A='A', Y='DATA_IO')
    if name == 'IO_OUT_IO':
        devices += placed(name, 'pad', PAD='PAD', A='DATA_IO')
    else:
        devices += (*placed('IO_UP', 'enable', A='OE', Y='ENABLE_IO'),
                    *placed(name, 'pad', PAD='PAD', A='DATA_IO', OE='ENABLE_IO', Y='RECEIVER_IO'),
                    *placed('IO_DOWN', 'read', A='RECEIVER_IO', Y='Y'))
        loads += (Load('Y', CORE, SIGNAL_LOAD_F),)
    return Fixture(name, devices, clamps, 'A', CORE, 'PAD', IO, loads)


def require_band(criterion, label, measured, limits, unit):
    low, high = limits
    if not isfinite(measured) or not low <= measured <= high:
        raise LimitError(criterion, f'{label}: {measured:.9g} {unit} outside [{low:g}, {high:g}] {unit}')


def finding(exc):
    return {'criterion': exc.criterion, 'diagnostic': str(exc)}


def record_limit(violations, check, *args, **kwargs):
    try:
        return check(*args, **kwargs)
    except LimitError as exc:
        violations.append(finding(exc))
        return None


def validate_loads(spec):
    for load in spec.loads:
        band = LOAD_BANDS_F['pad' if load.node == 'PAD' else 'signal']
        require_band('load', f'{spec.name} {load.node} load', load.farads, band, 'F')


def pulse_steps(node, bank, fractions, ends):
    values = [v * voltage(bank) for v in fractions]
    points = [f'0 {values[0]:g}']
    for start, previous, value in zip(ends[:-1], values[:-1], values[1:], strict=True):
        points.extend((f'{start:g}n {previous:g}', f'{start + EDGE_NS:g}n {value:g}'))
    return f'V{node} {node} {BANKS[bank].rails[0]} PWL({" ".join(points)})'


def v(node):
    return f'v({node.lower()})'


def make_deck(spec, contracts, model_dir, sources, stop_ns, extra_vectors):
    vectors = [v(spec.source), v(spec.output), *extra_vectors, *RAIL_CURRENTS.values()]
    for bank in (CORE, IO):
        vectors.extend(map(v, BANKS[bank].rails))
    for device in spec.devices:
        if device.model in THIN_MODELS:
            vectors.extend(map(v, device.nets[:3]))
    vectors = tuple(dict.fromkeys(vectors))
    lines = [f'{spec.name} nominal two-supply IO switching',
             *(f'.lib "{model_dir / name}" {section}' for name, section in LIBRARIES),
             f'.temp {TEMPERATURE_C}', '.options reltol=1e-5 abstol=1e-14 vntol=1e-8']
    for bank in (CORE, IO):
        ret, supply = BANKS[bank].rails
        lines.extend((f'V{ret} {ret} 0 0', f'V{supply} {supply} {ret} {voltage(bank):g}'))
    lines.extend(sources)
    lines.extend(device_line(device, contracts) for device in spec.devices)
    lines.extend(spec.clamps)
    lines.extend(f'C_{load.node} {load.node} {BANKS[load.bank].rails[0]} {load.farads:.9g}'
                 for load in spec.loads)
    lines.extend(('.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
                  f'tran {MAX_STEP_NS:g}n {stop_ns:g}n 0 {MAX_STEP_NS:g}n',
                  'wrdata tran.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''))
    return '\n'.join(lines), vectors


def read_waveform(path, vectors, stop_ns):
    with path.open() as stream:
        _require(stream.readline().lower().split() == ['time', *vectors], 'unexpected transient vector header')
        columns = [[] for _ in range(len(vectors) + 1)]
        for line in stream:
            values = list(map(float, line.split()))
            if len(values) != len(columns) or not all(map(isfinite, values)):
                raise ValueError('missing or nonfinite transient sample')
            for column, value in zip(columns, values, strict=True):
                column.append(value)
    time_s, *samples = columns
    axis = [t * 1e9 for t in time_s]
    if (len(axis) < 2 or abs(axis[0]) > 1e-9 or abs(axis[-1] - stop_ns) > 1e-8
            or any(not 0 < b - a <= MAX_STEP_NS + 1e-9 for a, b in zip(axis, axis[1:]))):
        raise ValueError('incomplete or non-monotonic transient time grid')
    return axis, dict(zip(vectors, samples, strict=True))


def audit_terminals(spec, axis, traces):
    devices = {}
    maxima = dict.fromkeys(PAIRS, 0.0)
    violations = []
    for device in spec.devices:
        if device.model not in THIN_MODELS:
            continue
        terminals = [traces[v(net)] for net in device.nets[:3]]
        pairs = {}
        for pair, (a, b) in PAIRS.items():
            peak, index = max((abs(x-y), i) for i, (x, y) in
                              enumerate(zip(terminals[a], terminals[b], strict=True)))
            record_limit(violations, require_band, 'overdrive',
                         f'{spec.name} {device.name} |{pair}| at {axis[index]:.9g} ns',
                         peak, (0, THIN_MAX_V), 'V')
            pairs[pair] = {'max_abs_V': peak, 'time_ns': axis[index]}
            maxima[pair] = max(maxima[pair], peak)
        devices[device.name] = {'model': device.model,
                                'nodes': dict(zip('DGSB', device.nets, strict=True)),
                                'pairs': pairs}
    return {'samples': len(axis), 'devices': devices, 'max_abs_V': maxima, 'violations': violations}


def settled_windows(axis, ends):
    windows = tuple(slice(bisect_left(axis, end - SETTLE_NS), bisect_right(axis, end))
                    for end in ends)
    _require(not any(window.start == window.stop for window in windows), 'missing settled samples')
    return windows


def signal_level(violations, label, samples, high, supply):
    band = ((VOH_FRACTION * supply, supply + LEVEL_MARGIN_V) if high
            else (-LEVEL_MARGIN_V, VOL_FRACTION * supply))
    level = 'VOH' if high else 'VOL'
    low, high_sample = min(samples), max(samples)
    for value, outside in ((low, low < band[0]), (high_sample, high_sample > band[1])):
        if outside:
            record_limit(violations, require_band, 'settling', f'{label} {level}', value, band, 'V')
    return low if high else high_sample


def expect_stimulus(label, samples, nominal):
    error = max(abs(value - nominal) for value in samples)
    require_band('stimulus', label, error, (0, STIMULUS_TOLERANCE_V), 'V')


def edge_timing(violations, label, axis, drive, output, source_v, output_v, window, *, rising, output_rising,
                delay_band=TIMING_BANDS_NS['delay']):
    launch_edge = 'rise' if rising else 'fall'
    output_edge = 'rise' if output_rising else 'fall'
    first, last = (0.1, 0.9) if output_rising else (0.9, 0.1)
    def threshold(trace, level, direction):
        try:
            return crossing(axis, trace, level, direction, *window)
        except AssertionError as exc:
            violations.append({'criterion': 'timing', 'diagnostic': f'{label}: {exc}'})
            return None

    launch = threshold(drive, source_v / 2, launch_edge)
    arrive = threshold(output, output_v / 2, output_edge)
    start = threshold(output, first * output_v, output_edge)
    finish = threshold(output, last * output_v, output_edge)
    timing = {}
    if launch is not None and arrive is not None:
        timing['delay_ns'] = arrive - launch
        record_limit(violations, require_band, 'timing', f'{label} propagation delay',
                     timing['delay_ns'], delay_band, 'ns')
    if start is not None and finish is not None:
        timing['edge_ns'] = finish - start
        record_limit(violations, require_band, 'timing', f'{label} edge time',
                     timing['edge_ns'], TIMING_BANDS_NS['edge'], 'ns')
        if arrive is not None and not start < arrive < finish:
            violations.append({'criterion': 'timing',
                               'diagnostic': f'{label}: output midpoint lies outside the output edge'})
    return timing


def supply_currents(violations, label, traces, windows):
    readings = {}
    for rail, vector in RAIL_CURRENTS.items():
        current = list(map(abs, traces[vector]))
        peak, static = max(current), [max(current[window]) for window in windows]
        for kind, value in (('peak', peak), ('static', max(static))):
            record_limit(violations, require_band, 'supply_current', f'{label} {rail} {kind} |I|',
                         value, CURRENT_BANDS_A[rail][kind], 'A')
        readings[rail] = {'peak_abs_A': peak, 'static_max_abs_A': max(static),
                          'settled_abs_A': static}
    return readings


class Simulation:
    def __init__(self, tool, contracts, model_dir):
        self.tool = tool
        self.contracts = contracts
        self.model_dir = model_dir

    def run(self, spec, work, sources, ends, extra_vectors=()):
        validate_loads(spec)
        deck, vectors = make_deck(spec, self.contracts, self.model_dir, sources, ends[-1], extra_vectors)
        code, log = bench.execute(self.tool, work, deck)
        tables = ['tran'] if (work/'tran.dat').is_file() else []
        if bench.convergence(code, log, tables, required=['tran'])['verdict'] != 'PASS':
            raise ValueError(f'{work.name}: ngspice transient failed, see ngspice.log')
        axis, traces = read_waveform(work/'tran.dat', vectors, ends[-1])
        for bank in (CORE, IO):
            ret, supply = BANKS[bank].rails
            expect_stimulus(ret, traces[v(ret)], 0)
            expect_stimulus(supply, traces[v(supply)], voltage(bank))
        return axis, traces, audit_terminals(spec, axis, traces)


def data_sources(spec):
    sources = [pulse_steps(spec.source, spec.source_bank, DATA_FRACTIONS, DATA_ENDS_NS)]
    if spec.name == 'IO_BIDIR_IO':
        sources.append(f'VOE OE VSSC {voltage(CORE):g}')
    return sources


def measure_data(sim, spec, work):
    ends = DATA_ENDS_NS
    sources = data_sources(spec)
    axis, traces, audit = sim.run(spec, work, sources, ends)
    violations = list(audit['violations'])
    drive, out = traces[v(spec.source)], traces[v(spec.output)]
    windows = settled_windows(axis, ends)
    input_v, output_v = voltage(spec.source_bank), voltage(spec.output_bank)
    levels = {}
    for label, fraction, window in zip(('initial_low', 'high', 'low', 'VIH', 'VIL'),
                                       DATA_FRACTIONS, windows, strict=True):
        expect_stimulus(f'{spec.name} {label} {spec.source}', drive[window], fraction * input_v)
        levels[label] = {
            'input_V': max(drive[window]) if fraction <= VIL_FRACTION else min(drive[window]),
            'output_V': signal_level(violations, f'{spec.name} {label} {spec.output}', out[window],
                                     fraction >= VIH_FRACTION, output_v),
        }
    timing = {}
    for index, rising in enumerate((True, False)):
        edge = 'rise' if rising else 'fall'
        measured = edge_timing(violations, f'{spec.name} {edge}', axis, drive, out, input_v, output_v,
                               ends[index:index+2], rising=rising, output_rising=rising)
        timing['tPLH_ns' if rising else 'tPHL_ns'] = measured.get('delay_ns')
        timing[edge + '_ns'] = measured.get('edge_ns')
    return {'input': {'node': spec.source, 'bank': spec.source_bank.value, 'rail_V': input_v},
            'output': {'node': spec.output, 'bank': spec.output_bank.value, 'rail_V': output_v},
            'VOH_V': levels['high']['output_V'],
            'VOL_V': max(levels[k]['output_V'] for k in ('initial_low', 'low')),
            'levels': levels, 'timing': timing,
            'rail_currents': supply_currents(violations, spec.name, traces, windows),
            'thin_oxide': audit, 'violations': violations}


def measure_bias(sim, spec, work, *, pull_high, inverted=False):
    ends = BIAS_ENDS_NS
    bias, data = int(pull_high), int(not pull_high)
    bias_levels = (bias, bias, bias, data, bias, bias, bias)
    oe_levels = (0, 1, 0, 0, 0, VIH_FRACTION, VIL_FRACTION)
    sources = [f'VA A VSSC {voltage(CORE)*data:g}',
               pulse_steps('OE', CORE, oe_levels, ends),
               pulse_steps('BIAS', IO, bias_levels, ends),
               f'Rbias BIAS PAD {PULL_OHM}']
    if inverted:
        devices = tuple(replace(device, nets=tuple('OE_INVERTED' if net == 'OE' else net
                                                   for net in device.nets))
                        for device in spec.devices)
        spec = replace(spec, devices=devices)
        sources.append('Bpolarity OE_INVERTED VSSC V=V(VDDC,VSSC)-V(OE,VSSC)')
    axis, traces, audit = sim.run(spec, work, sources, ends,
                                  (v('OE'), v('BIAS'), v('Y'), 'i(vbias)'))
    violations = list(audit['violations'])
    io_v, core_v = voltage(IO), voltage(CORE)
    side = 'pull-up' if pull_high else 'pull-down'
    label = f'{spec.name} {side}'
    pad, y, oe, external = [traces[v(node)] for node in ('PAD', 'Y', 'OE', 'BIAS')]
    expect_stimulus(f'{label} A', traces[v('A')], data * core_v)
    bias_current = traces['i(vbias)']
    windows = settled_windows(axis, ends)
    points = {}
    phase_names = ('disabled initially', 'enabled', 'released', 'external opposite', 'external restored',
                   'OE VIH', 'OE VIL')
    for phase, oe_state, bias_state, window in zip(phase_names, oe_levels, bias_levels, windows, strict=True):
        expect_stimulus(f'{label} {phase} OE', oe[window], oe_state * core_v)
        expect_stimulus(f'{label} {phase} bias', external[window], bias_state * io_v)
        current = max(map(abs, bias_current[window]))
        enabled = oe_state >= VIH_FRACTION
        high = data if enabled else bias_state
        if enabled:
            record_limit(violations, require_band, 'drive', f'{label} {phase} opposing bias current',
                         current, (VOH_FRACTION*io_v/PULL_OHM, (io_v+LEVEL_MARGIN_V)/PULL_OHM), 'A')
        else:
            delta = max(abs(value - high * io_v) for value in pad[window])
            record_limit(violations, require_band, 'release', f'{label} {phase} PAD distance from bias',
                         delta, (0, RELEASE_DELTA_V), 'V')
            record_limit(violations, require_band, 'release', f'{label} {phase} disabled leakage',
                         current, (0, LEAKAGE_MAX_A), 'A')
        points[phase] = {
            'pad_V': signal_level(violations, f'{label} {phase} PAD', pad[window], high, io_v),
            'readback_Y_V': signal_level(violations, f'{label} {phase} readback Y', y[window], high, core_v),
            'bias_current_max_abs_A': current,
        }
    timings = {}
    for phase, index, rising, output_rising in (('assert', 0, True, not pull_high),
                                                 ('release', 1, False, pull_high)):
        timings[phase] = edge_timing(violations, label + ' OE ' + phase, axis, oe, pad, core_v, io_v,
                                     ends[index:index+2], rising=rising, output_rising=output_rising)
    for edge, index, rising in (('opposite', 2, not pull_high), ('restored', 3, pull_high)):
        timings['readback_' + edge] = edge_timing(violations, label + ' readback ' + edge, axis, pad, y,
                                                  io_v, core_v, ends[index:index+2], rising=rising,
                                                  output_rising=rising, delay_band=READBACK_DELAY_BAND_NS)
    return {'points': points, 'timing': timings,
            'rail_currents': supply_currents(violations, label, traces, windows),
            'thin_oxide': audit, 'violations': violations}


def expect_rejection(criterion, diagnostic, measure):
    try:
        violations = measure()
    except LimitError as exc:
        violations = [finding(exc)]
    for violation in violations:
        if violation['criterion'] == criterion and diagnostic in violation['diagnostic']:
            return {'status': 'detected', **violation}
    raise ValueError(f'negative control did not report {diagnostic}: {violations}')


def disconnect_feedback(spec):
    leg, = (device for device in spec.devices if device.name == 'dut_MLatchP')
    # Open the cross-coupled pull-up leg feeding Y; begin with Y driven low.
    return replace(spec, devices=tuple(device for device in spec.devices if device != leg))


def bypass_receiver(spec):
    # Reroute the final core inverter's gates directly to the external pad.
    # The original thick-oxide receiver and clamps still load the pad.
    gates = {'read_MRestoreN', 'read_MRestoreP'}
    if {device.name for device in spec.devices if device.name in gates} != gates:
        raise ValueError('receiver bypass requires both core restore devices')
    return replace(spec, devices=tuple(replace(device, nets=(device.nets[0], 'PAD', *device.nets[2:]))
                                       if device.name in gates else device for device in spec.devices))


def measure_overdrive(sim, spec, work):
    """Measure sustained overdrive in the receiver bypass control."""
    axis, traces, _ = sim.run(spec, work, data_sources(spec), DATA_ENDS_NS)
    held = [index for window in settled_windows(axis, DATA_ENDS_NS)
            for index in range(window.start, window.stop)]
    audit = audit_terminals(spec, [axis[index] for index in held],
                            {name: [trace[index] for index in held] for name, trace in traces.items()})
    return audit['violations']


def verify_controls(sim, specs, work, results):
    results['disconnected_feedback'] = expect_rejection(
        'settling', 'IO_UP high Y VOH',
        lambda: measure_data(sim, disconnect_feedback(specs['IO_UP']), work/'open-feedback')['violations'])
    results['bypassed_receiver'] = expect_rejection(
        'overdrive', 'IO_IN_IO read_MRestoreN |VGS|',
        lambda: measure_overdrive(sim, bypass_receiver(specs['IO_IN_IO']), work/'bypassed-receiver'))
    results['inverted_oe'] = expect_rejection(
        'release', 'IO_BIDIR_IO pull-up disabled initially PAD distance from bias',
        lambda: measure_bias(sim, specs['IO_BIDIR_IO'], work/'inverted-oe',
                             pull_high=True, inverted=True)['violations'])
    out = specs['IO_OUT_IO']
    bad_load = replace(out, loads=(Load('PAD', IO, 2 * LOAD_BANDS_F['pad'][1]),))
    bad_work = work/'outside-load-envelope'
    results['outside_load_envelope'] = expect_rejection(
        'load', 'IO_OUT_IO PAD load', lambda: measure_data(sim, bad_load, bad_work))
    _require(not bad_work.exists(), 'load control reached ngspice')
    results['outside_load_envelope']['simulation_started'] = False


def stage_models(pdk, work, root=ROOT, *, thkox_ac13=True):
    version = json.loads((pdk/'tech/kit.json').read_bytes())['version']
    selected = json.loads((root/'tech/kit.json').read_bytes())['version']
    _require(version == selected, lambda: f'Installed kit version {version} differs from selected kit {selected}')
    directory = Path('libs.tech/ngspice')
    digests = {}
    for name, _ in LIBRARIES:
        path = directory/name
        if name == THKOX_MODEL and thkox_ac13:
            ac13 = root/'models/fit/thkox/ac13'/name
            data = ac13.read_bytes()
            digest = sha256(data).hexdigest()
            _require(digest == THKOX_AC13_SHA256, lambda: f'{name} SHA-256 differs from the frozen loaded AC model')
            destination = work/path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            digests[name] = digest
        else:
            validate_file(pdk, path, root/'models/lib'/name, copy_to=work)
            digests[name] = sha256((work/path).read_bytes()).hexdigest()
    return version, work/directory, digests


def pinned_ngspice():
    tool = executable('ngspice')
    pin = next(row['version'] for row in load_lock(ROOT/'env/tools.lock.json') if row['name'] == 'ngspice')
    actual = subprocess.check_output([tool, '--version'], stderr=subprocess.STDOUT, text=True, timeout=10)
    if not re.search(r'\bngspice-' + re.escape(pin) + r'\b', actual):
        raise ValueError(f'ngspice version differs from pinned version {pin}')
    return tool, pin


def conditions():
    return {
        'corner_sections': dict(LIBRARIES), 'temperature_C': TEMPERATURE_C,
        'rails_V': {rail: value for bank in (CORE, IO) for rail, value in
                    zip(BANKS[bank].rails, (0, voltage(bank)), strict=True)},
        'project_values': {
            'max_step_ns': MAX_STEP_NS, 'input_edge_ns': EDGE_NS,
            'settled_window_ns': SETTLE_NS, 'VIL_fraction': VIL_FRACTION,
            'VIH_fraction': VIH_FRACTION, 'VOL_max_fraction': VOL_FRACTION,
            'VOH_min_fraction': VOH_FRACTION, 'settled_rail_margin_V': LEVEL_MARGIN_V,
            'input_tolerance_V': STIMULUS_TOLERANCE_V,
            'midpoints_V': {'core': voltage(CORE)/2, 'io': voltage(IO)/2},
            'data_phase_ends_ns': DATA_ENDS_NS, 'bias_phase_ends_ns': BIAS_ENDS_NS,
            'edge_fractions': [0.1, 0.9], 'timing_bands_ns': TIMING_BANDS_NS,
            'readback_delay_band_ns': READBACK_DELAY_BAND_NS,
            'rail_current_bands_A': CURRENT_BANDS_A, 'thin_oxide_max_abs_V': THIN_MAX_V,
            'load_bands_F': LOAD_BANDS_F, 'signal_load_F': SIGNAL_LOAD_F, 'pad_load_F': PAD_LOAD_F,
            'pull_ohm': PULL_OHM, 'release_delta_V': RELEASE_DELTA_V, 'disabled_leakage_max_A': LEAKAGE_MAX_A,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    start = time.monotonic()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='run-', dir=out))
    result = {'coverage': COVERAGE, 'conditions': conditions(), 'run_directory': work.name,
              'status': 'fail', 'circuits': {}, 'negative_controls': {}, 'errors': []}
    try:
        pdk = args.pdk.resolve(strict=True)
        # This check uses the settled-DC model at 27 °C.
        version, model_dir, digests = stage_models(pdk, work, thkox_ac13=False)
        tool, pin = pinned_ngspice()
        result.update(installed_kit_version=version, ngspice_version=pin, model_sha256=digests)
        sim = Simulation(tool, all_contracts(pdk), model_dir)
        specs = {name: fixture(name) for name in CIRCUIT_NAMES}
        for name, spec in specs.items():
            try:
                row = measure_data(sim, spec, work/name)
            except ValueError as exc:
                result['errors'].append(str(exc))
                continue
            result['circuits'][name] = row
            result['errors'].extend(violation['diagnostic'] for violation in row['violations'])
            if name == 'IO_BIDIR_IO':
                row['external_bias'] = {}
                for side, high in (('pull-up', True), ('pull-down', False)):
                    try:
                        bias = measure_bias(sim, spec, work/side, pull_high=high)
                    except ValueError as exc:
                        result['errors'].append(str(exc))
                        continue
                    row['external_bias'][side] = bias
                    result['errors'].extend(violation['diagnostic'] for violation in bias['violations'])
        verify_controls(sim, specs, work, result['negative_controls'])
    except (AssertionError, KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result['errors'].append(str(exc))
    if result['errors']:
        for error in result['errors']:
            print(error, file=sys.stderr)
    else:
        result['status'] = 'pass'
    result['wall_seconds'] = round(time.monotonic() - start, 3)
    write_json(out/'result.json', result)
    print(f"Dual-domain switching: {result['status']}")
    return int(result['status'] != 'pass')


if __name__ == '__main__':
    sys.exit(main())
