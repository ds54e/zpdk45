# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit dual-domain IO switching receipts and replay routed spot points."""

import argparse
from collections import defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT
from checks.io import dual_domain_switching as dds, routed_prototype as rp
from checks.io.active import reference_cards
from checks.models.thkox import bench
from checks.schematic.installed import validate_file
from generators.io import active
from generators.io.catalog import BANKS
from generators.klayout import netlist_ref


FROZEN_SHA = '9d5a44938f440be91686606638c6af972a07085b'
THKOX_SHA256 = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
THKOX_LIBRARY = 'zpdk45_thkox.lib'
TEMPERATURE_C = 25
NGSPICE_VERSION = '44.2'
MAX_STEP_NS = dds.MAX_STEP_NS
BUILD = ROOT/'build'
DEFAULT_OUT = BUILD/'checks/v16_pex_closure/closure.json'
BIDIR = 'IO_BIDIR_IO'
FOUR_CELLS = ('IO_UP', 'IO_DOWN', 'IO_IN_IO', 'IO_OUT_IO')
CORE_CORNERS = ('tt', 'ss', 'ff', 'fs', 'sf')
SPOT_RAILS = {'nom': (1.0, 1.8), 'vskew': (0.9, 1.8)}
SUPPLY_TAGS = (*SPOT_RAILS, 'vlow', 'violo', 'vbrown', 'vcorelo')
TIMING = {'tPLH_ns': 'delay', 'tPHL_ns': 'delay', 'rise_ns': 'edge', 'fall_ns': 'edge'}
SPOT_LOADS = {'IO_UP': dds.SIGNAL_LOAD_F, BIDIR: dds.PAD_LOAD_F}
BIAS_OHMS = (10_000, 5_000)
BIAS_SIDES = ('pull_up', 'pull_down')
DISABLED_PHASES = ('disabled initially', 'released', 'external opposite', 'external restored', 'OE VIL')
INSTANCES = {
    'IO_UP': (('dut', 'IO_UP', ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'A', 'Y')),),
    BIDIR: (
        ('data', 'IO_UP', ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'A', 'DATA_IO')),
        ('enable', 'IO_UP', ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'OE', 'ENABLE_IO')),
        ('pad', BIDIR, ('VSSIO', 'VDDIO', 'PAD', 'DATA_IO', 'ENABLE_IO', 'RECEIVER_IO')),
        ('read', 'IO_DOWN', ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'RECEIVER_IO', 'Y')),
    ),
}


class ReceiptError(ValueError):
    """Invalid schema or provenance."""


class TerminalProbe(NamedTuple):
    name: str
    model: str
    nets: tuple[str, ...]


@dataclass(frozen=True, order=True)
class Point:
    cell: str
    supply_tag: str
    rc_corner: str
    core_corner: str
    v_core_V: float
    v_io_V: float
    slew_ns: float
    load_F: float
    max_step_ns: float

    @property
    def label(self):
        return (f'{self.cell}/{self.supply_tag}/{self.rc_corner}/{self.core_corner}'
                f'/{self.v_core_V:g}V-{self.v_io_V:g}V'
                f'/slew={self.slew_ns:g}ns/load={self.load_F:g}F/step={self.max_step_ns:g}ns')

    def volts(self, bank):
        return self.v_core_V if bank == dds.CORE else self.v_io_V


def stage_models(pdk, work):
    ac13 = ROOT/'models/fit/thkox/ac13'/THKOX_LIBRARY
    try:
        if sha256(ac13.read_bytes()).hexdigest() != THKOX_SHA256:
            raise ReceiptError(f'{THKOX_LIBRARY} SHA-256 mismatch in loaded AC source')
        _, directory, digests = dds.stage_models(pdk, work)
    except (AssertionError, OSError) as exc:
        raise ReceiptError(f'cannot stage installed models: {exc}') from exc
    if sha256((directory/THKOX_LIBRARY).read_bytes()).hexdigest() != THKOX_SHA256:
        raise ReceiptError(f'{THKOX_LIBRARY} SHA-256 mismatch after staging')
    corner = Path('libs.tech/ngspice/zpdk45_corner.lib')
    validate_file(pdk, corner, ROOT/'models/lib'/corner.name, copy_to=work)
    digests[corner.name] = sha256((work/corner).read_bytes()).hexdigest()
    return directory, digests


def extract_decks(work):
    pex = work/'pex'
    active.install(pex)
    library = pex/'libs.ref'/active.LIBRARY/'gds'
    references = reference_cards()
    decks, devices, summaries = {}, {}, {}
    for name in ('IO_UP', BIDIR, 'IO_DOWN'):
        cdl = pex/f'{name}.cdl'
        cdl.write_text(references[name])
        schematic, ignored = netlist_ref.parse(references[name], name)
        if ignored or rp.inventory(schematic) != rp.INVENTORY[name]:
            raise ValueError(f'{name}: unexpected reference inventory')
        output = pex/f'{name}-typ.spice'
        report = rp.run_pex(library/f'{name}.gds', cdl, name, output, 'typ', work.parent/'sections')
        deck = decks[name] = rp.audit_deck(output.read_text(), name, schematic)
        if (report['resistor_count'], report['capacitor_count']) != (len(deck.resistance), len(deck.capacitance)):
            raise ValueError(f'{name}: PEX report and deck element counts differ')
        devices[name] = [d for d in schematic['devices'] if d['device'] in dds.THIN_MODELS]
        summaries[name] = {
            'rc_corner': 'typ',
            'resistor_count': len(deck.resistance), 'capacitor_count': len(deck.capacitance),
            'wire_R_sum_ohm': math.fsum(row[3] for row in deck.resistance),
            'wire_C_sum_F': math.fsum(row[3] for row in deck.capacitance),
            'layout_sha256': report['layout_sha256'], 'deck_sha256': sha256(output.read_bytes()).hexdigest(),
        }
    return decks, devices, summaries


def routed_fixture(point, decks, devices):
    spec = dds.fixture(point.cell)
    loads = tuple(replace(load, farads=point.load_F) if load.node == spec.output else load for load in spec.loads)
    lines, monitored = [], []
    for instance, name, nodes in INSTANCES[point.cell]:
        lines.append(f'X{instance} {" ".join(nodes)} {name}')
        ports = dict(zip(rp.PINS[name], nodes, strict=True))
        for device in devices[name]:
            label = device['name']
            nets = decks[name].terminals[label]
            # Use extracted device-terminal nodes, including nodes behind wire resistors.
            vectors = tuple(ports.get(nets[pin], f'x{instance}.{nets[pin]}') for pin in 'DGSB')
            monitored.append(TerminalProbe(f'{instance}_{label}', device['device'], vectors))
    return replace(spec, loads=loads, devices=tuple(monitored)), lines


def pulse_steps(node, bank, fractions, ends, point):
    values = [value * point.volts(bank) for value in fractions]
    samples = [f'0 {values[0]:g}']
    for start, before, after in zip(ends[:-1], values[:-1], values[1:], strict=True):
        samples.extend((f'{start:g}n {before:g}', f'{start + point.slew_ns:g}n {after:g}'))
    return f'V{node} {node} {BANKS[bank].rails[0]} PWL({" ".join(samples)})'


def simulate(tool, model_dir, decks, instances, spec, point, work, ends, sources):
    dds.validate_loads(spec)
    vectors = [dds.v(spec.source), dds.v(spec.output), *dds.RAIL_CURRENTS.values()]
    core_lib = 'zpdk45_mc.lib' if point.core_corner == 'tt' else 'zpdk45_corner.lib'
    libraries = ((core_lib, point.core_corner), *dds.LIBRARIES[1:])
    lines = [point.label, *(f'.lib "{model_dir/name}" {section}' for name, section in libraries),
             f'.temp {TEMPERATURE_C}', '.options reltol=1e-5 abstol=1e-14 vntol=1e-8 itl1=500 pivrel=1e-5',
             *(deck.text for deck in decks.values())]
    for bank in (dds.CORE, dds.IO):
        ret, supply = BANKS[bank].rails
        lines.extend((f'V{ret} {ret} 0 0', f'V{supply} {supply} {ret} {point.volts(bank):g}'))
        vectors.extend((dds.v(ret), dds.v(supply)))
    for device in spec.devices:
        vectors.extend(map(dds.v, device.nets[:3]))
    vectors = tuple(dict.fromkeys(vectors))
    lines.extend((*sources, *instances))
    lines.extend(f'C_{load.node} {load.node} {BANKS[load.bank].rails[0]} {load.farads:.9g}'
                 for load in spec.loads)
    step = point.max_step_ns
    lines.extend(('.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
                  f'tran {step:g}n {ends[-1]:g}n 0 {step:g}n',
                  'wrdata tran.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''))
    work.mkdir()
    (work/'bench.cir').write_text('\n'.join(lines))
    table = work/'tran.dat'
    try:
        run = subprocess.run([tool, '-n', '-Dno_spinit', '-b', 'bench.cir'], cwd=work,
                             capture_output=True, text=True, timeout=300,
                             env={**os.environ, 'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1'})
        log = run.stdout + run.stderr
        (work/'ngspice.log').write_text(log)
        convergence = bench.convergence(run.returncode, log, ['tran'] if table.is_file() else [],
                                        required=['tran'])
        if convergence['verdict'] != 'PASS':
            raise ValueError(f'{point.label}: ngspice did not converge in {work.name}')
        axis, traces = dds.read_waveform(table, vectors, ends[-1])
        if any(b - a > step + 1e-9 for a, b in zip(axis, axis[1:])):
            raise ValueError(f'{point.label}: transient exceeded the requested timestep')
        for bank in (dds.CORE, dds.IO):
            ret, supply = BANKS[bank].rails
            dds.expect_stimulus(ret, traces[dds.v(ret)], 0)
            dds.expect_stimulus(supply, traces[dds.v(supply)], point.volts(bank))
        return axis, traces
    finally:
        table.unlink(missing_ok=True)


def replay_data(simulate_point, spec, point, work):
    ends = dds.DATA_ENDS_NS
    sources = [pulse_steps(spec.source, spec.source_bank, dds.DATA_FRACTIONS, ends, point)]
    if point.cell == BIDIR:
        sources.append(f'VOE OE VSSC {point.v_core_V:g}')
    axis, traces = simulate_point(work, ends, sources)
    thin = dds.audit_terminals(spec, axis, traces)
    violations = list(thin['violations'])
    drive, output = (traces[dds.v(node)] for node in (spec.source, spec.output))
    windows = dds.settled_windows(axis, ends)
    input_v, output_v = point.volts(spec.source_bank), point.volts(spec.output_bank)
    levels = {}
    for label, fraction, window in zip(('initial_low', 'high', 'low', 'VIH', 'VIL'),
                                        dds.DATA_FRACTIONS, windows, strict=True):
        dds.expect_stimulus(f'{point.label} {label} {spec.source}', drive[window], fraction * input_v)
        high = fraction >= dds.VIH_FRACTION
        levels[label] = {'input_V': min(drive[window]) if high else max(drive[window]),
                         'output_V': dds.signal_level(violations, f'{label} {spec.output}',
                                                      output[window], high, output_v)}
    timing = {}
    for index, (delay, edge, rising) in enumerate((('tPLH_ns', 'rise_ns', True), ('tPHL_ns', 'fall_ns', False))):
        result = dds.edge_timing(violations, edge, axis, drive, output, input_v, output_v,
                                 ends[index:index+2], rising=rising, output_rising=rising)
        timing.update({delay: result.get('delay_ns'), edge: result.get('edge_ns')})
    return {'converged': True, 'VOH_V': levels['high']['output_V'],
            'VOL_V': max(levels[key]['output_V'] for key in ('initial_low', 'low')),
            'timing': timing, 'levels': levels, 'thin_oxide': thin,
            'rail_currents': dds.supply_currents(violations, point.label, traces, windows),
            'violations': violations}


def default_spots():
    return [Point(cell, tag, 'typ', 'tt', *rails, dds.EDGE_NS, load, MAX_STEP_NS)
            for tag, rails in SPOT_RAILS.items() for cell, load in SPOT_LOADS.items()]


def live_spot(pdk, work, points):
    model_dir, digests = stage_models(pdk, work)
    tool, version = dds.pinned_ngspice()
    if version != NGSPICE_VERSION:
        raise ValueError(f'expected ngspice {NGSPICE_VERSION}, found {version}')
    decks, devices, pex = extract_decks(work)
    results = {}
    for index, point in enumerate(points):
        spec, instances = routed_fixture(point, decks, devices)

        def run(directory, ends, sources):
            return simulate(tool, model_dir, decks, instances, spec, point, directory, ends, sources)

        try:
            results[point] = replay_data(run, spec, point, work/f'spot-{index}')
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            results[point] = {'converged': False, 'violations': [{'diagnostic': str(exc)}]}
    return {'ngspice': version, 'model_sha256': digests, 'pex': pex}, results


def unique_fields(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ReceiptError(f'duplicate JSON field {key!r}')
        record[key] = value
    return record


def finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ReceiptError(f'nonfinite number {token}')
    return value


def require(condition, message):
    if not condition:
        raise ReceiptError(message)


def number(record, key, *, nonnegative=False):
    value = record[key]
    require(type(value) in (int, float) and math.isfinite(value), f'{key}: expected finite number')
    require(not nonnegative or value >= 0, f'{key}: expected nonnegative number')
    return value


def items(record, key):
    values = record[key]
    require(isinstance(values, list), f'{key}: expected list')
    return values


def choice(record, key, options):
    value = record[key]
    require(value in options, f'{key}: unsupported value {value!r}')
    return value


def recorded_violations(row, label):
    diagnostics = [item['diagnostic'] for item in items(row, 'violations')]
    require(all(isinstance(value, str) and value.strip() for value in diagnostics),
            'violations: expected nonempty diagnostics')
    return [{'diagnostic': f'{label}: {value}'} for value in diagnostics]


def converged(row):
    value = row['converged']
    require(type(value) is bool, 'converged: expected boolean')
    return value


def limits(errors, label, value, band, unit):
    dds.record_limit(errors, dds.require_band, 'receipt', label, value, band, unit)


@dataclass
class Measurement:
    converged: bool
    timing: dict
    voh_V: float | None
    vol_V: float | None
    currents_A: dict
    thin_checks: list
    release: list
    errors: list


def thin_count(row, label, errors):
    if 'thin_oxide' not in row:
        return None
    peaks = row['thin_oxide']['max_abs_V']
    count = 0
    for pair in dds.PAIRS:
        peak = number(peaks, pair, nonnegative=True)
        if peak > dds.THIN_MAX_V:
            count += 1
            limits(errors, f'{label} thin-oxide {pair}', peak, (0, dds.THIN_MAX_V), 'V')
    return count


def rail_peaks(row, label, errors):
    peaks = {}
    for rail, bands in dds.CURRENT_BANDS_A.items():
        currents = row['rail_currents'][rail]
        peak = number(currents, 'peak_abs_A', nonnegative=True)
        limits(errors, f'{label} {rail} peak current', peak, bands['peak'], 'A')
        if 'static_max_abs_A' in currents:
            static = number(currents, 'static_max_abs_A', nonnegative=True)
            limits(errors, f'{label} {rail} static current', static, bands['static'], 'A')
        peaks[rail] = peak
    return peaks


def bidir_bias(outer, data, measured):
    if 'bias' in outer:
        require('external_bias' not in data, 'ambiguous bias measurements')
        bias = outer['bias']
        require(set(bias) == set(map(str, BIAS_OHMS)), 'bias: expected 10000 and 5000 ohm blocks')
        for ohms in BIAS_OHMS:
            sides = bias[str(ohms)]
            require(set(sides) == set(BIAS_SIDES), f'bias/{ohms}: expected pull_up and pull_down')
            for side in BIAS_SIDES:
                yield ohms, side, sides[side], False
    elif measured or 'external_bias' in data:
        # Wave 6B recorded the two polarities as four named data sub-blocks.
        suffix = {10_000: '10k', 5_000: '5k'}
        bias = data['external_bias']
        require(set(bias) == {f'{side}_{suffix[ohms]}' for ohms in BIAS_OHMS for side in BIAS_SIDES},
                'data.external_bias: expected both sides at 10000 and 5000 ohm')
        for ohms in BIAS_OHMS:
            for side in BIAS_SIDES:
                yield ohms, side, bias[f'{side}_{suffix[ohms]}'], True


def release_measurement(row, ohms, historical):
    if historical:
        require(number(row, 'pull_ohm') == ohms, 'pull_ohm differs from bias block')
        leakage = max(number(row['points'][phase], 'bias_current_max_abs_A', nonnegative=True)
                      for phase in DISABLED_PHASES)
        # BIAS connects to PAD only through Rbias, so its peak current gives the peak drop.
        return leakage * ohms, leakage
    return (number(row, 'disabled_pad_delta_V', nonnegative=True),
            number(row, 'disabled_leak_max_A', nonnegative=True))


def measure_receipt(point, outer):
    data = outer['data'] if point.cell == BIDIR else outer
    passed = converged(data)
    label = point.label
    measurement = Measurement(passed, {}, None, None, {}, [], [], [])
    errors = measurement.errors
    if passed:
        errors.extend(recorded_violations(data, label))
        output_v = point.v_core_V if point.cell in ('IO_DOWN', 'IO_IN_IO') else point.v_io_V
        measurement.voh_V = number(data, 'VOH_V')
        measurement.vol_V = number(data, 'VOL_V')
        limits(errors, f'{label} VOH_V', measurement.voh_V,
               (dds.VOH_FRACTION * output_v, output_v + dds.LEVEL_MARGIN_V), 'V')
        limits(errors, f'{label} VOL_V', measurement.vol_V,
               (-dds.LEVEL_MARGIN_V, dds.VOL_FRACTION * output_v), 'V')
        for field, band in TIMING.items():
            timing = data['timing']
            if timing[field] is None:
                errors.append({'diagnostic': f'{label}: {field} was not measured'})
                continue
            value = measurement.timing[field] = number(timing, field)
            limits(errors, f'{label} {field}', value, dds.TIMING_BANDS_NS[band], 'ns')
        measurement.currents_A = rail_peaks(data, label, errors)
        measurement.thin_checks.append(thin_count(data, label, errors))
    else:
        errors.append({'diagnostic': f'{label}: data did not converge'})

    if point.cell == BIDIR:
        for ohms, side, bias, historical in bidir_bias(outer, data, passed):
            bias_label = f'{label}/Rbias={ohms}/{side}'
            if not converged(bias):
                measurement.converged = False
                errors.append({'diagnostic': f'{bias_label}: bias did not converge'})
                continue
            delta, leakage = release_measurement(bias, ohms, historical)
            measurement.release.append((delta, leakage))
            limits(errors, f'{bias_label} disabled_pad_delta_V', delta, (0, dds.RELEASE_DELTA_V), 'V')
            limits(errors, f'{bias_label} disabled_leak_max_A', leakage, (0, dds.LEAKAGE_MAX_A), 'A')
            measurement.thin_checks.append(thin_count(bias, bias_label, errors))
            if historical or 'violations' in bias:
                errors.extend(recorded_violations(bias, bias_label))
            if historical or 'rail_currents' in bias:
                for rail, peak in rail_peaks(bias, bias_label, errors).items():
                    measurement.currents_A[rail] = max(peak, measurement.currents_A.get(rail, 0))
    return measurement


def receipt_points(record, expected_thkox_sha256, expected_frozen_sha):
    for field, expected in (('frozen_sha', expected_frozen_sha), ('thkox_sha256', expected_thkox_sha256),
                            ('temperature_C', TEMPERATURE_C), ('ngspice', NGSPICE_VERSION),
                            ('thkox_corner', 'tt')):
        require(record[field] == expected, f'{field}: expected {expected}, found {record[field]!r}')
    if 'model_sha256' in record:
        require(record['model_sha256'][THKOX_LIBRARY] == expected_thkox_sha256,
                f'model_sha256.{THKOX_LIBRARY}: digest mismatch')
    tag = choice(record, 'supply_tag', SUPPLY_TAGS)
    v_core, v_io = (number(record, key) for key in ('v_core_V', 'v_io_V'))
    require(0 < v_core <= 1.0, f'v_core_V outside envelope: {v_core:g}')
    require(0 < v_io <= 1.8, f'v_io_V outside envelope: {v_io:g}')
    step = number(record, 'max_step_ns')
    require(0 < step <= MAX_STEP_NS, f'max_step_ns outside envelope: {step:g}')
    core = choice(record, 'core_corner', CORE_CORNERS)
    if 'points' in record:
        choice(record, 'cell', (BIDIR,))
        rc = choice(record, 'rc_corner', rp.CORNERS)
        require('cells' not in record, 'receipt has both points and cells')
        groups = [(BIDIR, rc, row) for row in items(record, 'points')]
    else:
        cells = record['cells']
        require(isinstance(cells, dict) and cells.keys() == set(FOUR_CELLS),
                'cells: expected IO_UP, IO_DOWN, IO_IN_IO, and IO_OUT_IO')
        require(set(items(record, 'rc_corners')) == set(rp.CORNERS), 'rc_corners: expected min, typ, and max')
        groups = []
        for cell in FOUR_CELLS:
            rows = items(cells, cell)
            by_corner = [(choice(row, 'rc_corner', rp.CORNERS), row) for row in rows]
            require({rc for rc, _ in by_corner} == set(rp.CORNERS), f'{cell}: missing RC corner points')
            groups.extend((cell, rc, row) for rc, row in by_corner)
    require(groups, 'receipt has no points')

    for cell, rc, row in groups:
        slew, load = (number(row, field) for field in ('slew_ns', 'load_F'))
        band = 'pad' if cell in (BIDIR, 'IO_OUT_IO') else 'signal'
        low, high = dds.LOAD_BANDS_F[band]
        require(slew > 0 and low <= load <= high, f'{cell}: unsupported slew_ns or load_F ({slew:g}, {load:g})')
        point = Point(cell, tag, rc, core, v_core, v_io, slew, load, step)
        try:
            yield point, row, measure_receipt(point, row)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ReceiptError(f'{point.label}: {exc}') from exc


def summarize(points):
    grouped = defaultdict(list)
    for point, measurement in sorted(points.items()):
        grouped[point.cell, point.supply_tag, point.rc_corner].append((point, measurement))
    summary = []
    for (cell, tag, corner), group in sorted(grouped.items()):
        thin = [count for _, row in group for count in row.thin_checks]
        measured_thin = [count for count in thin if count is not None]
        release = [pair for _, row in group for pair in row.release]
        output_bank = dds.CORE if cell in ('IO_DOWN', 'IO_IN_IO') else dds.IO
        levels = [(point.volts(output_bank), row.voh_V, row.vol_V) for point, row in group if row.voh_V is not None]
        converged_points = sum(row.converged for _, row in group)
        summary.append({
            'cell': cell, 'supply_tag': tag, 'rc_corner': corner,
            'converged': converged_points, 'total': len(group), 'convergence_ratio': converged_points / len(group),
            'worst_timing_ns': {key: max((row.timing[key] for _, row in group if key in row.timing), default=None)
                                for key in TIMING},
            'min_VOH_V': min((voh for _, voh, _ in levels), default=None),
            'max_VOL_V': max((vol for _, _, vol in levels), default=None),
            'min_VOH_margin_V': min((voh - dds.VOH_FRACTION * rail for rail, voh, _ in levels), default=None),
            'min_VOL_margin_V': min((dds.VOL_FRACTION * rail - vol for rail, _, vol in levels), default=None),
            'peak_current_A': {rail: max((row.currents_A[rail] for _, row in group if rail in row.currents_A),
                                        default=None) for rail in dds.CURRENT_BANDS_A},
            'max_disabled_pad_delta_V': max((delta for delta, _ in release), default=None),
            'max_disabled_leak_A': max((leakage for _, leakage in release), default=None),
            'thin_oxide_violations': sum(measured_thin) if measured_thin else None,
            'thin_oxide_measured_runs': len(measured_thin), 'thin_oxide_missing_runs': thin.count(None),
        })
    return summary


def read_receipts(paths, expected_thkox_sha256, expected_frozen_sha):
    points, measurements, pieces = {}, {}, []
    for path in sorted(map(Path, paths)):
        try:
            payload = path.read_bytes()
            record = json.loads(payload, parse_float=finite_float, parse_constant=finite_float,
                                object_pairs_hook=unique_fields)
            pieces.append({'sha256': sha256(payload).hexdigest(), 'point_count': 0})
            for point, raw, measured in receipt_points(record, expected_thkox_sha256, expected_frozen_sha):
                require(point not in points, f'duplicate point {point.label}')
                points[point], measurements[point] = raw, measured
                pieces[-1]['point_count'] += 1
        except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError) as exc:
            raise ReceiptError(f'{path.parent.name}/{path.name}: {exc}') from exc
    require(points, 'no receipt points found')
    summary = summarize(measurements)
    errors = [item['diagnostic'] for point in sorted(measurements) for item in measurements[point].errors]
    for row in summary:
        if row['thin_oxide_missing_runs']:
            label = '/'.join(row[key] for key in ('cell', 'supply_tag', 'rc_corner'))
            errors.append(f'{label}: thin-oxide measurements missing from {row["thin_oxide_missing_runs"]} runs')
    return {
        'status': 'fail' if errors else 'pass',
        'frozen_sha': expected_frozen_sha, 'thkox_sha256': expected_thkox_sha256,
        'temperature_C': TEMPERATURE_C, 'ngspice': NGSPICE_VERSION,
        'pieces': sorted(pieces, key=lambda piece: piece['sha256']), 'summary': summary, 'errors': errors,
    }, points


def audit_receipts(paths, *, expected_thkox_sha256, expected_frozen_sha):
    """Reduce parsed receipt files. Invalid provenance or schema raises ReceiptError."""
    result, _ = read_receipts(paths, expected_thkox_sha256, expected_frozen_sha)
    return result


def select_spots(offline):
    chosen, missing = [], []
    for default in default_spots():
        candidates = [point for point in offline if (
            point.cell, point.supply_tag, point.rc_corner, point.v_core_V, point.v_io_V, point.max_step_ns
        ) == (default.cell, default.supply_tag, default.rc_corner, default.v_core_V,
              default.v_io_V, default.max_step_ns)]
        if candidates:
            chosen.append(min(candidates, key=lambda point: (point.core_corner != 'tt',
                              abs(point.slew_ns - default.slew_ns), abs(point.load_F - default.load_F), point)))
        else:
            chosen.append(default)
            missing.append(f'{default.label}: no matching receipt spot')
    return chosen, missing


def compare_spot(point, archived, live):
    offline = archived['data'] if point.cell == BIDIR else archived
    checks, errors = {}, []
    if not offline['converged']:
        return checks, [f'{point.label}: receipt spot did not converge']
    metrics = {field: (offline['timing'][field], live['timing'][field], 0.02) for field in TIMING}
    # The 20 ps floor applies to times. Levels have their own physical unit.
    metrics.update({field: (offline[field], live[field], 0.0) for field in ('VOH_V', 'VOL_V')})
    for field, (prior, replay, floor) in metrics.items():
        if prior is None or replay is None:
            errors.append(f'{point.label}: cannot compare {field} without both measurements')
            continue
        delta = abs(prior - replay)
        tolerance = max(0.01 * abs(replay), floor)
        checks[field] = {'receipt': prior, 'live': replay, 'abs_delta': delta, 'tolerance': tolerance}
        if delta > tolerance:
            errors.append(f'{point.label}: replay mismatch for {field}: '
                          f'receipt={prior:.9g}, live={replay:.9g}, delta={delta:.9g}, limit={tolerance:.9g}')
    return checks, errors


def display(value):
    return '—' if value is None else f'{value:.7g}'


def markdown(report):
    lines = ['# Dual-domain IO switching closure', '', f'Verdict **{report["status"].upper()}**', '']
    if report.get('summary'):
        lines.extend((
            '| Cell | Supply | RC | Converged | tPLH / tPHL (ns) | Rise / fall (ns) | VOH / VOL margin (V) | Peak VDDC / VDDIO (A) | Disabled delta (V) / leakage (A) | Thin-oxide violations / missing runs |',
            '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |',
        ))
        for row in report['summary']:
            timing = row['worst_timing_ns']
            current = row['peak_current_A']
            fields = (
                row['cell'], row['supply_tag'], row['rc_corner'], f'{row["converged"]}/{row["total"]}',
                f'{display(timing["tPLH_ns"])} / {display(timing["tPHL_ns"])}',
                f'{display(timing["rise_ns"])} / {display(timing["fall_ns"])}',
                f'{display(row["min_VOH_margin_V"])} / {display(row["min_VOL_margin_V"])}',
                f'{display(current["VDDC"])} / {display(current["VDDIO"])}',
                f'{display(row["max_disabled_pad_delta_V"])} / {display(row["max_disabled_leak_A"])}',
                f'{display(row["thin_oxide_violations"])} / {row["thin_oxide_missing_runs"]}',
            )
            lines.append('| ' + ' | '.join(fields) + ' |')
        lines.append('')
    if report.get('live', {}).get('spots'):
        lines.extend(('## Live routed replay', '',
                      '| Point | tPLH (ns) | tPHL (ns) | VOH (V) | VOL (V) | Max thin-oxide (V) |',
                      '| --- | --- | --- | --- | --- | --- |'))
        for spot in report['live']['spots']:
            row = spot['data']
            if not row['converged']:
                lines.append(f'| {spot["point"]} | — | — | — | — | — |')
                continue
            fields = (spot['point'], *(display(row['timing'][field]) for field in ('tPLH_ns', 'tPHL_ns')),
                      display(row['VOH_V']), display(row['VOL_V']), display(max(row['thin_oxide']['max_abs_V'].values())))
            lines.append('| ' + ' | '.join(fields) + ' |')
        lines.append('')
    if report['errors']:
        lines.extend(('## Findings', '', *(f'- {error}' for error in report['errors']), ''))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt-dir', type=Path)
    parser.add_argument('--live-spot', action='store_true')
    parser.add_argument('--temperature-C', '--temperature', dest='temperature_C', type=float, default=TEMPERATURE_C)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if not (args.receipt_dir or args.live_spot):
        parser.error('supply --receipt-dir, --live-spot, or both')

    status = 0
    report = {'frozen_sha': FROZEN_SHA, 'thkox_sha256': THKOX_SHA256, 'temperature_C': TEMPERATURE_C,
              'errors': [], 'summary': []}
    offline = {}
    try:
        require(args.temperature_C == TEMPERATURE_C, f'temperature_C must be {TEMPERATURE_C:g}')
        if args.receipt_dir:
            out = args.out.resolve()
            paths = (path for path in args.receipt_dir.rglob('*.json') if path.resolve() != out)
            receipt_report, offline = read_receipts(paths, THKOX_SHA256, FROZEN_SHA)
            report.update(receipt_report)
        if args.live_spot:
            points, gaps = select_spots(offline) if offline else (default_spots(), [])
            report['errors'].extend(gaps)
            directory = BUILD/'checks/v16_pex_closure'
            directory.mkdir(parents=True, exist_ok=True)
            work = Path(mkdtemp(prefix='run-', dir=directory))
            pdk = rp.KIT.resolve(strict=True)
            live, rows = live_spot(pdk, work, points)
            report['live'] = live
            live['spots'] = []
            for point, row in sorted(rows.items()):
                spot = {'point': point.label, 'conditions': vars(point), 'data': row}
                live['spots'].append(spot)
                report['errors'].extend(f'{point.label}: {item["diagnostic"]}' for item in row['violations'])
                if point in offline and row['converged']:
                    spot['receipt_comparison'], errors = compare_spot(point, offline[point], row)
                    report['errors'].extend(errors)
        status = int(bool(report['errors']))
    except ReceiptError as exc:
        report['errors'].append(str(exc))
        status = 2
    except (AssertionError, KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        report['errors'].append(str(exc))
        status = 1
    report['status'] = 'pass' if status == 0 else 'fail'
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + '\n')
    table = args.out.with_suffix('.md')
    if table == args.out:
        table = args.out.with_suffix('.summary.md')
    table.write_text(markdown(report))
    for error in report['errors']:
        print(error, file=sys.stderr)
    print(f'Dual-domain IO switching closure {report["status"]}')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
