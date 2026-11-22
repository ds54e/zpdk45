#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Analog examples through native schematic, DRC, LVS and pre-layout benches."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
from checks.common import CheckFailure, main, write_json
from checks.drc import runtime
from checks.examples import waveforms
from checks.schematic.check import Native
from examples.analog import schematic
from examples.analog.layout.build import build, negative, write_gds
from examples.analog.sim import benches, netlist
from generators.klayout import generate, netlist_ref
from generators.pcells.tapvia import Inputs
from tools.zpdk45_drc import report_counts

COMPARATOR_FAULTS = {
    'comparator_low': 'inputs_exchanged',
    'comparator_mid': 'inverter_removed',
    'comparator_high': 'bias_off',
}


def comparator_fault(text, fault):
    """Change the circuit while retaining the original stimuli and measurements."""
    changes = {
        'inputs_exchanged': [(r'(?m)^(XDUT vdd vss )vramp vin ', r'\1vin vramp ', 1)],
        'inverter_removed': [
            (r'(?im)^XM[NP]2[ \t][^\n]*(?:\n[ \t]*\+[^\n]*)*\n', '', 2),
            (r'(?im)^(XM[NP]1[ \t]+)RESTORE(?=[ \t])', r'\1CMP', 2),
        ],
        'bias_off': [(r'(?m)^(IBIAS vdd ibias )\S+$', r'\g<1>0', 1)],
    }
    for pattern, replacement, expected_count in changes[fault]:
        text, count = re.subn(pattern, replacement, text)
        if count != expected_count:
            raise AssertionError('comparator fault did not change the intended devices: '+fault)
    return text


def comparator_edge(simulate_at, vin, start, direction, failure):
    """Walk out from an accepted endpoint to bracket the first failing input."""
    passing = start
    step = direction*benches.COMPARATOR_EDGE_STEP_V
    vin += step
    while 0 < vin < benches.SUPPLY_V:
        row = simulate_at(vin)
        if row['errors']:
            raise AssertionError(f"comparator boundary at VIN={vin} V: {row['errors']}")
        if row['failed_checks']:
            if failure not in row['failed_checks']:
                raise AssertionError(f"comparator boundary at VIN={vin} V: expected {failure}, "
                                     f"found {row['failed_checks']}")
            return dict(passing=passing, failing=row)
        passing = row
        vin += step
    raise AssertionError(f'comparator did not reach {failure} before the supply rail')


def comparator_corner_observations(matrix, conditions):
    """Select observed missing trips and totals beyond the trip-error bound."""
    observations = []
    for row in matrix:
        if row['bench'] not in benches.COMPARATOR_INPUTS_V or row['errors']:
            continue
        if all(row[key] == value for key, value in conditions.items()):
            continue
        measured = row['measured']
        total = measured['offset_v']
        if total is None or abs(total) > float(benches.COMPARATOR_OFFSET_LIMIT_V):
            observations.append({key: row[key] for key in ('corner', 'temperature_c', 'measured')})
    return observations


def compare_comparator_record(edges, observations, expected):
    """Compare the inputs that identify the documented boundaries and observations."""
    edge_inputs = {end: {state: row['measured']['vin_v'] for state, row in rows.items()}
                   for end, rows in edges.items()}
    recorded_inputs = {end: {state: values['vin_v'] for state, values in rows.items()}
                       for end, rows in expected['comparator_edges'].items()}

    def observation_keys(rows):
        return {(row['corner'], row['temperature_c'], row['measured']['vin_v']) for row in rows}

    observed = observation_keys(observations)
    recorded = observation_keys(expected['comparator_corner_observations'])
    errors = []
    if edge_inputs != recorded_inputs:
        errors.append(f'comparator edge inputs: expected {recorded_inputs}, found {edge_inputs}')
    if observed != recorded:
        errors.append(f'comparator corner observations: missing {sorted(recorded - observed)}, '
                      f'unexpected {sorted(observed - recorded)}')
    return errors


def lvs_faults(design):
    """Physical controls, all compared with the unchanged native schematic."""
    original = build(design)
    i = Inputs()
    # Cut the first device's drain drop, leaving its contact and bus intact.
    from generators.pcells import mos
    drain = mos(design['devices'][0]['device'], **design['devices'][0]['parameters']).terminals['D'][0]
    x = drain.x1+int(2000/i.dbu_nm)
    candidates = [j for j, r in enumerate(original.rectangles)
                  if r.layer == i.layers['metal1']['gds_layer']
                  and r.x1 == x and r.y1 < drain.y1 and r.y2 == drain.y2]
    if len(candidates) != 1:
        raise ValueError('expected one drain drop')
    cut = replace(original, rectangles=tuple(r for j, r in enumerate(original.rectangles)
                                             if j != candidates[0]))
    swapped = deepcopy(design)
    pins = swapped['devices'][0]['terminals']
    pins['D'], pins['G'] = pins['G'], pins['D']
    sized = deepcopy(design)
    sized['devices'][0]['parameters']['W'] += float(i.grid*i.dbu_nm)
    return {'open': cut, 'swapped': build(swapped), 'size': build(sized)}


def check_native_netlist(text, design, corner):
    actual, _ = netlist_ref.parse(text, design['name'].upper())
    expected = netlist.specification(design)
    if (actual['devices'] != expected['devices'] or
            sorted(actual['expected_nets']) != sorted(expected['expected_nets'])):
        raise AssertionError('native schematic differs from design')
    match = re.search(r'(?im)^\.subckt\s+\S+\s+([^\n]+)', text)
    if not match or match[1].split() != design['pins']:
        raise AssertionError('native schematic port order differs from design')
    libraries = re.findall(r'(?im)^\.lib\s+(\S+)\s+(\S+)\s*$', text)
    if sorted((Path(lib.strip('"')).name, sec) for lib, sec in libraries) != sorted(schematic.selectors(corner)):
        raise AssertionError('native selectors differ')


def circuit_signature(text, name):
    """Keep device form/model identity as well as the strict parsed circuit."""
    actual, _ = netlist_ref.parse(text, name.upper())
    ports = re.search(r'(?im)^\s*\.subckt\s+\S+\s+([^\n]+)', text)[1].split()
    lines = re.sub(r'\n\s*\+\s*', ' ', text).splitlines()
    forms = {}
    for line in lines:
        words = re.findall(r"'[^']*'|\S+", line.strip())
        if words and words[0][0].upper() in ('M', 'X'):
            split = next((i for i, word in enumerate(words) if '=' in word), len(words))
            forms[netlist_ref.instance_name(words[0])] = (words[0][0].upper(), words[split-1].lower())
    return (ports, sorted(actual['devices'], key=lambda d: d['name']), forms)


def check_installed_netlist(installed, native, name):
    if circuit_signature(installed, name) != circuit_signature(native, name):
        raise AssertionError('installed netlist differs from Xschem: '+name)


def check_installed_deck(text, installed):
    """Require the sole embedded subcircuit and its source bytes unchanged."""
    pattern = r'(?ims)^\s*\.subckt\b.*?^\s*\.ends[^\n]*\n'
    blocks = re.findall(pattern, text)
    if text.count(installed) != 1 or blocks != re.findall(pattern, installed):
        raise AssertionError('installed deck netlist differs')


def check_installed_views(installed, name, schematic_path, layout):
    for path, expected in (
            (installed/'schematic'/(name.upper()+'.sch'), schematic_path.read_bytes()),
            (installed/'layout'/(name+'.json'), layout.canonical_bytes())):
        if path.read_bytes() != expected:
            raise AssertionError('installed view bytes differ: '+path.name)


def require_detected(check, *args):
    try:
        check(*args)
    except (AssertionError, ValueError):
        return
    raise AssertionError('installed-view fault escaped detection')


def run(work):
    counts = dict(designs=0, drc_clean=0, lvs_matched=0, benches_run=0,
                  known_failures=0, density_warnings=0, negative_controls=0,
                  corner_temperature_benches=0, installed_netlists=0,
                  installed_decks=0, installed_benches_run=0, comparator_range_points=0)
    versions = {}
    errors = []
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work)).resolve()
    native = Native(work/'native')
    versions.update(native.preflight())
    versions['klayout'] = runtime.identities()['tools']['klayout']['version']
    schematics = work/'schematic'; schematic.generate(schematics)
    with native.rc.open('a') as f:
        f.write('set top_is_subckt 1\nset XSCHEM_LIBRARY_PATH {'+str(schematics)+':'+str(native.symbol_dir)+'}\n')
    deck = ROOT/'build/pdk/libs.tech/klayout/drc/zpdk45.drc'
    native_netlists = {}
    installed = ROOT/'build/pdk/examples/analog'
    measurements = []

    def drc(layout, label, fault=False, public=False):
        gds, report = work/(label+'.gds'), work/(label+'.lyrdb')
        write_gds(layout, gds)
        repeat = work/(label+'.repeat.gds')
        write_gds(layout, repeat)
        if gds.read_bytes() != repeat.read_bytes():
            raise AssertionError('GDS output is not deterministic')
        if public:
            proc = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_drc.py'),
                '--layout', str(gds), '--report', str(report)],
                capture_output=True, text=True, timeout=120)
            (work/(label+'.log')).write_text(proc.stdout+'\n'+proc.stderr)
            if proc.returncode != int(fault) or not report.is_file():
                raise AssertionError('DRC outcome differs: '+label)
        else:
            runtime.invoke(deck, gds, report)
        markers, warnings = report_counts(report, generate.load_tech())
        violations = {k: v for k, v in markers.items() if k not in warnings}
        if fault:
            if set(violations) != {'METAL1.2'}:
                raise AssertionError('spacing fault produced unexpected DRC categories')
        elif violations:
            raise AssertionError('example DRC violations: '+str(violations))
        return gds, sum(markers[k] for k in warnings)

    def lvs(gds, netlist_path, name, label, fault=False):
        report = work/(label+'.lvsdb')
        proc = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'),
            '--layout', str(gds), '--netlist', str(netlist_path), '--cell', name.upper(),
            '--report', str(report)], capture_output=True, text=True, timeout=120)
        output = proc.stdout+'\n'+proc.stderr
        (work/(label+'.log')).write_text(output)
        result = 'MISMATCH' if fault else 'MATCH'
        if (proc.returncode != int(fault) or not report.is_file()
                or not report.stat().st_size
                or proc.stdout.strip() != 'LVS: '+result.lower()+' (connectivity and drawn device parameters)'):
            raise AssertionError('LVS outcome differs: '+label)

    def simulate(bench, corner, temperature, wrong_expected=False, *, vin=None, fault=None):
        name = bench.split('_', 1)[0]
        text, meta = benches.deck(bench, native_netlists[name, corner].read_text(), corner,
                                  temperature, comparator_vin=vin)
        label = f'{corner}_{temperature}_{bench}'
        if vin is not None:
            label += f'-vin-{vin}'
        if fault:
            label += '-'+fault
            text = comparator_fault(text, fault)
        if wrong_expected:
            label += '-wrong-expected'
        directory = work/label
        directory.mkdir()
        (directory/'bench.cir').write_text(text)
        proc = native.invoke('ngspice', ['-b', 'bench.cir'], directory, 'ngspice')
        path = directory/'wave.dat'
        row = waveforms.assess(proc.returncode, proc.stdout+'\n'+proc.stderr,
                               path.read_text() if path.exists() else '', meta,
                               minimum_current_a=1 if wrong_expected else 0)
        write_json(directory/'measurement.json', row)
        return row

    def simulate_installed(bench):
        source = installed/'sim'/(bench+'.cir')
        name = bench.split('_', 1)[0]
        check_installed_deck(source.read_text(), (installed/'netlist'/(name+'.spice')).read_text())
        counts['installed_decks'] += 1
        _, meta = benches.deck(bench, native_netlists[name, 'tt'].read_text())
        benches.lint(source.read_text())
        # Preserve the installed deck bytes and relative library paths, with
        # independent waveform/log directories for each user command.
        base = work/'installed'/bench
        directory = base/'examples/analog/sim'
        directory.mkdir(parents=True)
        (base/'libs.tech').symlink_to(ROOT/'build/pdk/libs.tech', target_is_directory=True)
        shutil.copyfile(source, directory/source.name)
        proc = native.invoke('ngspice', ['-b', source.name], directory, 'ngspice')
        path = directory/'wave.dat'
        row = waveforms.assess(proc.returncode, proc.stdout+'\n'+proc.stderr,
                               path.read_text() if path.exists() else '', meta)
        write_json(directory/'measurement.json', row)
        return row

    try:
        for name in netlist.DESIGN_NAMES:
            design = netlist.load(name)
            layout = build(design)
            path = schematics/(name.upper()+'.sch')
            check_installed_views(installed, name, path, layout)
            for corner in schematic.CORNERS:
                path.write_text(schematic.render(design, corner))
                text = native.netlist_file(path, name+'-'+corner)
                check_native_netlist(text, design, corner)
                netlist_path = work/(name+'-'+corner+'.spice'); netlist_path.write_text(text)
                native_netlists[name, corner] = netlist_path
            check_installed_netlist((installed/'netlist'/(name+'.spice')).read_text(),
                                    native_netlists[name, 'tt'].read_text(), name)
            counts['installed_netlists'] += 1
            counts['designs'] += 1
            comparator = name == 'comparator'
            gds, warnings = drc(layout, name, public=comparator)
            counts['drc_clean'] += 1; counts['density_warnings'] += warnings
            reference = installed/'netlist/comparator.spice' if comparator else native_netlists[name, 'tt']
            lvs(gds, reference, name, name+'-lvs')
            counts['lvs_matched'] += 1
            if comparator:
                drc(negative(layout, 'm1_spacing'), name+'-drc-spacing', True, public=True)
                counts['negative_controls'] += 1
                for label, changed in lvs_faults(design).items():
                    path = work/(name+'-'+label+'.gds'); write_gds(changed, path)
                    lvs(path, reference, name, name+'-lvs-'+label, True)
                    counts['negative_controls'] += 1
        design = netlist.load('inv')
        drc(negative(build(design), 'm1_spacing'), 'drc-spacing', True)
        counts['negative_controls'] += 1
        installed_inv = (installed/'netlist/inv.spice').read_text()
        changed = installed_inv.replace('w=0.000001 ', 'w=0.0000010025 ', 1)
        if changed == installed_inv:
            raise AssertionError('installed width control did not mutate a device')
        (work/'installed-width.spice').write_text(changed)
        require_detected(check_installed_netlist, changed, native_netlists['inv', 'tt'].read_text(), 'inv')
        counts['negative_controls'] += 1
        changed_deck = (installed/'sim/inv_dc.cir').read_text().replace(installed_inv, changed)
        (work/'installed-netlist-differs.cir').write_text(changed_deck)
        require_detected(check_installed_deck, changed_deck, installed_inv)
        counts['negative_controls'] += 1
        for label, layout in lvs_faults(design).items():
            path = work/(label+'.gds'); write_gds(layout, path)
            lvs(path, native_netlists['inv', 'tt'], 'inv', 'lvs-'+label, True)
            counts['negative_controls'] += 1
        for bench in benches.BENCHES:
            measurements.append(simulate(bench, 'tt', 27))
            counts['benches_run'] += 1
        write_json(work/'typical.json', measurements)
        expected = json.loads((Path(__file__).with_name('expected.json')).read_text())
        errors.extend(waveforms.compare(measurements, expected))
        counts['known_failures'] = sum(len(r['failed_checks']) for r in measurements if not r['errors'])
        installed_measurements = [simulate_installed(bench) for bench in benches.BENCHES]
        counts['installed_benches_run'] = len(installed_measurements)
        largest_difference = waveforms.compare_paths(installed_measurements, measurements)
        write_json(work/'installed.json', dict(measurements=installed_measurements,
                   largest_relative_difference=largest_difference, relative_tolerance=1e-9))
        wrong = simulate('mirror_dc', 'tt', 27, wrong_expected=True)
        if wrong['errors'] or wrong['failed_checks'] != ['mirror_nonpositive_current']:
            raise AssertionError('wrong expected current threshold escaped detection')
        counts['negative_controls'] += 1
        fault_rows = {}
        static_faults = dict(zip(benches.COMPARATOR_STATIC_INPUTS_V, COMPARATOR_FAULTS.values(), strict=True))
        for bench, fault in (COMPARATOR_FAULTS | static_faults).items():
            row = simulate(bench, 'tt', 27, fault=fault)
            fault_rows['static_'+fault if bench in static_faults else fault] = row
            if row['errors'] or 'comparator_transition' not in row['failed_checks']:
                errors.append(f'{bench}: {fault} did not cause a valid waveform with a wrong transition')
            else:
                counts['negative_controls'] += 1
        write_json(work/'comparator-faults.json', fault_rows)

        lo, hi = benches.COMPARATOR_RANGE_V
        if hi-lo < Decimal('0.3'):
            errors.append('comparator input range is narrower than 0.3 V')
        comparator_points = {benches.COMPARATOR_INPUTS_V[r['bench']]: r for r in measurements
                             if r['bench'] in benches.COMPARATOR_INPUTS_V}
        grid = benches.comparator_range_points()
        for vin in grid:
            if vin not in comparator_points:
                comparator_points[vin] = simulate('comparator_mid', 'tt', 27, vin=vin)
        range_rows = [comparator_points[vin] for vin in grid]
        counts['comparator_range_points'] = len(range_rows)
        for row in range_rows:
            if row['errors'] or row['failed_checks']:
                errors.append(f"comparator range at VIN={row['measured'].get('vin_v')} V: "
                              f"{row['errors'] + row['failed_checks']}")
        spread, spread_failures = waveforms.comparator_offset_spread(
            range_rows, float(benches.COMPARATOR_OFFSET_LIMIT_V))
        errors.extend(spread_failures)
        range_result = dict(range_v=[float(lo), float(hi)], step_v=float(benches.COMPARATOR_RANGE_STEP_V),
                            offset_spread_v=spread, measurements=range_rows)
        for key in ('offset_v', 'delay_s'):
            values = [row['measured'].get(key) for row in range_rows]
            if None not in values:
                range_result[key] = [min(values), max(values)]
        write_json(work/'comparator-range.json', range_result)

        def simulate_at(vin):
            return simulate('comparator_mid', 'tt', 27, vin=vin)

        edges = {
            'low': comparator_edge(simulate_at, lo, range_rows[0], -1, 'comparator_offset'),
            'high': comparator_edge(simulate_at, hi, range_rows[-1], 1, 'comparator_high_rail'),
        }
        write_json(work/'comparator-edges.json', edges)
        matrix = []
        for corner in schematic.CORNERS:
            for temperature in (-40, 27, 125):
                for bench in benches.CORNER_BENCHES:
                    row = simulate(bench, corner, temperature) if (corner, temperature) != ('tt', 27) else next(
                        r for r in measurements if r['bench'] == bench)
                    matrix.append(row)
                    counts['corner_temperature_benches'] += 1
                    if row['errors']: errors.append(f'{corner}/{temperature}/{bench}: invalid simulation')
        write_json(work/'corners.json', matrix)
        observations = comparator_corner_observations(matrix, expected['conditions'])
        errors.extend(compare_comparator_record(edges, observations, expected))
        # Project functional bounds apply only at tt/27.
        write_json(work.parent/'measurements.json', dict(typical=measurements, corners=matrix,
                   installed_typical=installed_measurements,
                   comparator_range=range_result, comparator_faults=fault_rows,
                   comparator_edges=edges, comparator_corner_observations=observations,
                   largest_installed_relative_difference=largest_difference,
                   matrix_scope='Reported separately; project bounds apply only at tt, 27 C.'))
    except Exception as exc:
        errors.append(str(exc))
        write_json(work.parent/'partial.json', dict(counts=counts, measurements=measurements))
        raise CheckFailure(errors, counts, versions) from exc
    if errors: raise CheckFailure(errors, counts, versions)
    return dict(counts=counts, tool_versions=versions, limits=[
        'Analog examples retain the inverter strict DC monotonicity failure at tt, 27 C; all outcome classes must equal the recorded expectations.',
        'At tt, 27 C the comparator is checked for a clean rising trip and valid rails. The magnitude and spread of the total ramp trip error must each stay within 25 mV, the ramp rise over the controller’s 2 ns timing constraint.',
        'The five-corner, three-temperature analog measurements are reported separately; gain, bandwidth, phase margin and directly reported delays have no acceptance bounds.'])


if __name__ == '__main__':
    raise SystemExit(main('examples', run))
