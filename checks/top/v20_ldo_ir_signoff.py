# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Predictively check the stand-alone extracted LDO on a representative grid.

The results apply to the simulation fixture. Manufacturing sign-off is outside
the scope of this check.
"""

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp

from checks.common import ROOT
from checks.examples.conditions import probe
from checks.examples.ldo import measure
from checks.examples.ldo.post_layout import extraction
from checks.examples.ldo.views import check as views
from checks.top import v20_power_ir_check as grid
from env.lock import load_lock
from examples.analog.ldo import bench, generate
from examples.analog.schematic import selectors
from generators.pex import corners


# Project values for the coupled fixture.
RC_CORNER = 'high'
CORE_SUPPLY_V = 1.0
CORE_LOAD_A = 5e-3
MIN_HEADROOM_V = .90
MAX_DC_ERROR_V = .020
IR_BUDGET_V = {name: limit_mv / 1000 for name, _, _, _, limit_mv in grid.DOMAINS}
COUT_F = 200e-12
ESR_OHM = (.25, 1.0, 5.0)
MAX_STEP_S = 5e-9
WAVE_VECTORS = {
    'headroom_v': 'v(vin)-v(vss)',
    'vout_v': 'v(vout)-v(vss)',
    'load_v': 'v(comparator_vdd_load)-v(vss)',
    'load_a': 'i(vload)',
}
AC_VECTORS = {
    'vout_real': 'real(v(vout)-v(vss))',
    'vout_imag': 'imag(v(vout)-v(vss))',
    'fb_real': 'real(v(fb)-v(vss))',
    'fb_imag': 'imag(v(fb)-v(vss))',
}


@dataclass(frozen=True)
class Series:
    vddc_ohm: float
    vssc_ohm: float
    analog_ohm: float


@dataclass(frozen=True)
class Fixture:
    work: Path
    kit: Path
    spec: dict
    ldo: extraction.Extracted
    simulator: Path
    version: str


def power_grid(kit):
    selections = {name: corners.load_corner(name, kit_root=kit) for name in grid.CORNERS}
    report = grid.run_check(selections)
    if not (report['status'] == 'pass' and report['corner_monotonic']
            and report['domain_isolation']):
        raise ValueError('power grid did not establish IR budgets, corner order and isolation')
    loads = {
        net: domain['corners'][RC_CORNER]['load']
        for domain in report['domains'].values() for net in domain['rails']
    }
    resistances = {
        net: report['trunks'][net]['loads'][load][RC_CORNER]['R_plate_to_load_ohm']
        for net, load in loads.items()
    }
    return dict(rc_corner=RC_CORNER, path_loads=loads, resistance_ohm=resistances,
                corner_monotonic=report['corner_monotonic'],
                domain_isolation=report['domain_isolation'], domains=report['domains'])


def simulation_extraction(ldo, reference, kit):
    # KLayout's native resistor values can vary in the last few bits.
    # Keep the raw extraction and bind the verified subcircuit used by ngspice.
    lines = ldo.deck.text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith('R'):
            element, value = line.rsplit(maxsplit=1)
            lines[index] = f'{element} {float(value):.14g}'
    path = ldo.path.with_suffix('.simulation.spice')
    with path.open('x', encoding='ascii') as stream:
        stream.write('\n'.join(lines) + '\n')
    identity = {**ldo.identity, **extraction.fingerprints((path,))}
    deck, measurements = extraction.verify_output(
        path, identity, reference, ldo.corner, kit, ldo.path.with_suffix('.report.json'))
    return extraction.Extracted(ldo.corner, path, deck, identity, measurements)


def prepare_ldo(installed, work):
    kit, spec = views.relocate(installed, work)
    env = views.kit_environment(kit, work)
    xschem_version = next(pin['version'] for pin in load_lock() if pin['name'] == 'xschem')
    views.native_version(work, env, xschem_version)
    design = generate.load_design(kit/views.EXAMPLE/'design.json', spec, kit)
    native = views.netlist_schematic(kit, 'tt', work, env)
    guarded = native.with_name('guarded.spice')
    guarded.write_text(views.verified_netlist(native.read_text(), design, kit, 'tt'), encoding='ascii')
    drawing, pins, drc, lvs, identity = extraction.replay_mask(
        kit, work, env, design, native, guarded)
    if drc['violations_by_rule'] or not all(lvs[key] for key in
                                           ('match', 'dimensions_match', 'connectivity_match')):
        raise ValueError('LDO mask did not pass DRC and LVS')
    reference = extraction.schematic_reference(guarded, kit, pins)
    ldo = extraction.extract(drawing, reference, RC_CORNER, kit, work, env, identity)
    ldo = simulation_extraction(ldo, reference, kit)
    simulator, version = probe.pinned_ngspice()
    return Fixture(work, kit, spec, ldo, simulator, version)


def deck(fixture, condition, series, esr, cout, load_a, token):
    spec = fixture.spec
    interface = spec['interface']
    cap_and_resistances = (esr, cout, series.vddc_ohm, series.vssc_ohm, series.analog_ohm)
    if any(not math.isfinite(value) or value <= 0 for value in cap_and_resistances):
        raise ValueError('series resistances and output capacitance must be finite and positive')
    circuit = bench._subcircuit(fixture.ldo.deck.text, views.TOP, interface['pins'])
    libdir = fixture.kit/views.LIBRARIES
    if any(char in str(libdir) for char in '"\r\n'):
        raise ValueError('invalid library directory')
    models = [f'.lib "{libdir/name}" {section}' for name, section in selectors(condition['corner'])]
    commands = ['.control', 'set noaskquit', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
    if load_a is None:
        knots = bench.load_knots(spec)
        load = 'PWL(' + ' '.join(f'{time} {current}' for time, current in knots) + ')'
        commands += [f"tran {MAX_STEP_S} {spec['transient']['stop_s']} 0 {MAX_STEP_S}",
                     *bench._write_vectors('wave.dat', WAVE_VECTORS)]
    else:
        load = str(load_a)
        ac = spec['ac']
        lo, hi = ac['frequency_hz']
        commands += ['op', 'let op_index = 0', 'setscale op_index',
                     *bench._write_vectors('op.dat', WAVE_VECTORS),
                     f"ac dec {ac['points_per_decade']} {lo} {hi}",
                     *bench._write_vectors('wave.dat', AC_VECTORS)]
    # VSS is the common local return for the LDO and the comparator.
    return '\n'.join([
        f'LDO_BATCH {token}', *models, f".temp {condition['temperature_c']}", circuit,
        f'VDDC vddc_ext 0 {CORE_SUPPLY_V}',
        'VSSC vssc_ext 0 0',
        f'R_VDDC vddc_ext vin {series.vddc_ohm}',
        f'R_VSSC vss vssc_ext {series.vssc_ohm}',
        f'I_CORE_BG vin vss {CORE_LOAD_A}',
        f"VREF vref vss {interface['vref_v']}",
        f"IBIAS vss ibias {interface['bias_a']}",
        'VFB fb vout DC 0' + (' AC 1' if load_a is not None else ''),
        f'RESR vout cap {esr}',
        f'COUT cap vss {cout}',
        f'R_VDD_ANALOG vout comparator_vdd_load {series.analog_ohm}',
        'VLOAD comparator_vdd_load load_sink 0',
        f'ILOAD load_sink vss {load}',
        'XDUT ' + ' '.join(pin.lower() for pin in interface['pins']) + ' ' + views.TOP,
        *commands, f'echo LDO_COMPLETE {token}', 'quit 0', '.endc', '.end', '',
    ])


def acquire(fixture, condition, series, esr, cout, load_a=None):
    kind = 'transient' if load_a is None else f'ac_{load_a:.0e}'.replace('-', '_')
    token = f"{condition['corner']}_{kind}"
    payload = deck(fixture, condition, series, esr, cout, load_a, token)
    directory = Path(mkdtemp(prefix=token+'-', dir=fixture.work))
    (directory/'circuit.cir').write_text(payload, encoding='ascii')
    op_path, wave_path, log = (directory/name for name in ('op.dat', 'wave.dat', 'ngspice.log'))
    try:
        with log.open('wb') as output:
            invocation = subprocess.run(
                [fixture.simulator, '-n', '-Dno_spinit', '-b', 'circuit.cir'],
                cwd=directory, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                timeout=300, env=dict(os.environ, LC_ALL='C', OMP_NUM_THREADS='1',
                                      TMPDIR=str(directory)))
        diagnostics = log.read_text()
        probe.require_success(invocation.returncode, diagnostics)
        counts = measure._batch_log(invocation.returncode, diagnostics, token,
                                    condition['temperature_c'], fixture.version,
                                    1 if load_a is None else 2)
        wave = wave_path.read_text(encoding='ascii')
        if load_a is None:
            return measure._table(wave, 'time', WAVE_VECTORS, counts[0])
        op, = measure._table(op_path.read_text(encoding='ascii'), 'op_index', WAVE_VECTORS, 1)
        measure._close(op['op_index'], 0, 0, 'coupled_op_axis')
        measure._close(op['load_a'], load_a, measure.DRIVE_A_ATOL, 'comparator_dc_load')
        return op, measure._table(wave, 'frequency', AC_VECTORS, counts[1])
    finally:
        op_path.unlink(missing_ok=True)
        wave_path.unlink(missing_ok=True)


def score_ac(spec, op, rows, failed):
    cfg = spec['ac']
    lo, hi = cfg['frequency_hz']
    density = cfg['points_per_decade']
    if len(rows) != round(density*math.log10(hi/lo)) + 1:
        raise ValueError('coupled_ac_point_count')
    for i, row in enumerate(rows):
        expected = lo*10**(i/density)
        measure._close(row['frequency'], expected, expected*1e-12, 'coupled_ac_axis')
        for part, amplitude in (('real', 1), ('imag', 0)):
            measure._close(row[f'fb_{part}'] - row[f'vout_{part}'], amplitude,
                           measure.DRIVE_V_ATOL, 'coupled_fb_injection')
    return measure._ac(spec, rows, op, failed)


def score_transient(spec, rows, failed):
    times = [row['time'] for row in rows]
    stop = spec['transient']['stop_s']
    measure._close(times[0], 0, 0, 'coupled_transient_start')
    measure._close(times[-1], stop, 2*math.ulp(stop), 'coupled_transient_stop')
    if any(not 0 < b-a <= MAX_STEP_S + 2*math.ulp(b) for a, b in zip(times, times[1:])):
        raise ValueError('coupled_transient_step')
    knots = bench.load_knots(spec)
    segment = 0
    for row in rows:
        time = row['time']
        while segment < len(knots)-2 and time > knots[segment+1][0]:
            segment += 1
        (t0, i0), (t1, i1) = knots[segment:segment+2]
        expected = i0 + (i1-i0)*(time-t0)/(t1-t0)
        measure._close(row['load_a'], expected, measure.DRIVE_A_ATOL, 'comparator_transient_load')
    return measure._transient(spec, [dict(time=row['time'], vout_v=row['load_v']) for row in rows],
                              failed)


def run_case(fixture, condition, series, esr, *, cout=COUT_F):
    failed, points, operating_points = [], [], []
    for load in fixture.spec['ac']['load_a']:
        op, rows = acquire(fixture, condition, series, esr, cout, load)
        operating_points.append(op)
        checks = []
        result = score_ac(fixture.spec, op, rows, checks)
        failed.extend(f'{check}/{load:g}A' for check in checks)
        points.append(result)

    transient = acquire(fixture, condition, series, esr, cout)
    step = score_transient(fixture.spec, transient, failed)
    reference_v = fixture.spec['interface']['vref_v']
    dc_error = max(abs(row['load_v'] - reference_v) for row in operating_points)
    analog_drop = max(row['vout_v'] - row['load_v'] for row in [*operating_points, *transient])
    headroom = min(row['headroom_v'] for row in [*operating_points, *transient])
    core_drop = CORE_SUPPLY_V - headroom
    for guard, limit_exceeded in (
        ('comparator_dc_accuracy', dc_error > MAX_DC_ERROR_V),
        ('analog_trunk_ir', analog_drop > IR_BUDGET_V['analog']),
        ('core_supply_ir', core_drop > IR_BUDGET_V['core']),
        ('ldo_headroom', headroom < MIN_HEADROOM_V),
    ):
        if limit_exceeded:
            failed.append(guard)
    return dict(status='fail' if failed else 'pass', failed_checks=failed, corner=condition['corner'],
                temperature_c=condition['temperature_c'], esr_ohm=esr, cout_f=cout, ac=points,
                transient=step, maximum_dc_error_v=dc_error, maximum_analog_drop_v=analog_drop,
                maximum_core_drop_v=core_drop, minimum_headroom_v=headroom)


def run():
    installed = ROOT/'build/pdk'
    power = power_grid(installed)
    high = power['resistance_ohm']
    series = Series(high['VDDC'], high['VSSC'], high['VDD_ANALOG'])
    work = Path(mkdtemp(prefix='v20-ldo-ir-', dir=installed.parent))
    fixture = prepare_ldo(installed, work)
    extraction.verify_files(fixture.ldo.identity)
    cases = [run_case(fixture, condition, series, esr)
             for condition in fixture.spec['cases'] for esr in ESR_OHM]
    extraction.verify_files(fixture.ldo.identity)
    return dict(schema_version=1,
                status='fail' if any(case['failed_checks'] for case in cases) else 'pass',
                ngspice=fixture.version, power_grid=power,
                extraction=dict(rc_corner=fixture.ldo.corner,
                                netlist_sha256=fixture.ldo.identity[fixture.ldo.path],
                                **fixture.ldo.measurements),
                supply_v=CORE_SUPPLY_V, core_load_a=CORE_LOAD_A, cases=cases)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = run()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        report = dict(schema_version=1, status='fail', diagnostic=str(exc))
        if isinstance(exc, grid.Violation):
            report['guard'] = exc.guard
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False)+'\n')
    return int(report['status'] != 'pass')
