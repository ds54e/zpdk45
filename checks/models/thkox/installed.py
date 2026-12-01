#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score installed IO devices on DC slices, loaded DC and AC, and core sections."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from decimal import Decimal
import hashlib
import json
import math
import os
import random
import re
import tempfile

from checks.common import ROOT, CheckFailure, main
from checks.mixed.execution import timed_run
from checks.models import libraries as core_libraries
from checks.models.thkox import bench, criteria, loaded
from generators.klayout import release
from generators.symbols.generate import specifications
from generators.symbols.schematic import thkox_library_source
from models.fit.thkox import inputs, library

SEED = 18027
VERSION_HANG_GUARD_S = 60
CORE_TT = ('zpdk45_mc.lib', 'tt')
CORE_SS = ('zpdk45_corner.lib', 'ss')
CORE_FF_MC = ('zpdk45_mc.lib', 'ff_mc')
CORE_SECTIONS = tuple((name, section) for name in (CORE_TT[0], CORE_SS[0])
                      for section in core_libraries.MOS_LIBRARIES[name])
SECTION_CURRENTS = ('nmos_ID_A', 'pmos_ID_A', 'core_ID_A')


def widths(contract):
    bounds = specifications(contract)['W']
    lo, hi, grid = (bounds[key] for key in ('min', 'max', 'grid'))
    steps = random.Random(SEED).sample(range(1, int((hi - lo) / grid)), 3)
    return [float(w) for w in sorted([lo, hi, *(lo + i*grid for i in steps)])]


def road_entries(path, contract):
    match = re.search(r'^\* ' + re.escape(contract['spice_wrapper']) +
                      r' roadmap: reported Tox (\S+) nm, nominal gate (\S+) nm$', path.read_text(), re.M)
    return dict(reported_Tox_nm=Decimal(match[1]), nominal_gate_nm=Decimal(match[2])) if match else {}


def geometry_controls(executable, work, contract, devices, oxide):
    """A named guard diagnostic must precede any solved operating point."""
    spec = specifications(contract)
    w, grid = spec['W']['min'], spec['W']['grid']
    short, long = spec['L']['values']
    cases = [('below', 'w', f'{w-grid}n', 'width'),
             ('above', 'w', f"{spec['W']['max']+grid}n", 'width'),
             ('off-grid', 'w', f'{w+grid/2}n', 'width_grid'),
             ('length-gap', 'l', f'{(short+long)/2}n', 'length'),
             ('length-grid', 'l', f'{short+grid/2}n', 'length')]
    for key in ('nf', 'm'):
        for value in ('0', '0.5', '1.5', '2'):
            cases.append((key + '-' + value, key, value, key))
    controls = {}
    for label, key, value, guard in cases:
        instance, count = re.subn(r'\b' + key + r'=\S+', key+'='+value, devices[-1])
        if count != 1:
            raise ValueError('missing negative-control instance parameter')
        text = bench.deck(contract, [*devices[:-1], instance], oxide)
        code, log = bench.execute(executable, work / label, text)
        diagnostic = 'zpdk45_refuse_thkox_' + guard
        if code <= 0 or not re.search(r'\b' + diagnostic + r'\b', log) or 'No. of Data Rows' in log:
            raise AssertionError(f'{label}: expected {diagnostic}')
        controls[label] = diagnostic
    return controls


def controls(executable, work, contract, paths, oxide):
    width = contract['parameters']['W']['min']
    length = min(contract['parameters']['L']['values'])
    devices = bench.circuit(contract, width, length, paths)
    result = geometry_controls(executable, work, contract, devices, oxide)
    good = bench.deck(contract, devices, oxide)
    raw = good.replace('Xdut ', 'Mdut ').replace(' ' + contract['spice_wrapper'] + ' w=',
                                                 ' ' + contract['spice_model'] + ' w=')
    code, log = bench.execute(executable, work / 'raw', raw)
    if code <= 0 or 'could not find a valid modelname' not in log.lower() or 'No. of Data Rows' in log:
        raise AssertionError('raw model substitution did not fail in ngspice')
    try:
        bench.terminal_nets(raw, contract)
    except ValueError as exc:
        if str(exc) != 'requires the guarded X device':
            raise
        result['raw'] = str(exc)
    else:
        raise AssertionError('unguarded substitution passed the bench')

    bias = contract['bench']
    rail = '0' if contract['layout']['source_and_body_net'] == 'ground' else 'vddio'
    sign = 1 if rail == '0' else -1
    dc = good.split('.control\n')[0]
    fixed_gate = f'Vg g {rail} 0'
    fixed_drain = f"Vd d {rail} {bias['slices']['transfer_VDS_V']}"
    faults = {
        'body': (dc.replace(f'Vb b {rail} 0', f"Vwrong wrong 0 {bias['source_and_body_V']}\nVb b wrong 0"),
                 'requires local source-tied body'),
        'rail': (dc.replace(f"Vrail vddio 0 {bias['supply_V']}", 'Vrail vddio 0 1.7'), 'settled nominal DC supply'),
        'temperature': (dc.replace(f".temp {bias['temperature_C']}", '.temp 28'), 'requires nominal temperature'),
        'outside-slices': (dc.replace(fixed_drain, f'Vd d {rail} {sign*.9}').replace(
                           fixed_gate, f'Vg g {rail} {sign*.9}'), 'DC point outside frozen slices'),
        'reversed-drain': (dc.replace(fixed_drain, f'Vd d {rail} {-sign*.1}'), 'rail or junction limit'),
        'outside-rail': (dc.replace(fixed_gate, f'Vg g {rail} {sign*1.9}'), 'rail or junction limit'),
    }
    for label, (fault, reason) in faults.items():
        directory = work / label
        text = fault + '.control\nset wr_vecnames\nset wr_singlescale\nset numdgt=17\nop\nwrdata op.dat '
        text += ' '.join(bench.VOLTAGES) + '\nquit\n.endc\n.end\n'
        code, log = bench.execute(executable, directory, text)
        if bench.convergence(code, log, ['op'], required=['op'])['verdict'] != 'PASS':
            raise AssertionError(f'{label}: no converged fault measurement')
        point, = bench.data(directory, 'op', bench.VOLTAGES, 1)
        try:
            bench.operating_point(contract, bench.terminal_nets(text, contract), point)
        except ValueError as exc:
            if reason not in str(exc):
                raise AssertionError(f'{label}: unexpected diagnostic {exc}') from exc
            result[label] = dict(reason=str(exc), D_G_S_B_V=point[:4], supply_V=point[4], temperature_C=point[5])
        else:
            raise AssertionError(f'{label}: bench accepted incorrect bias or topology')

    # An otherwise unchanged installed library copy must produce a measured row 04 failure.
    changed = work / library.LIBRARY
    original = paths[-1].read_text()
    changed.write_text(re.sub(r'^\+ toxe=\S+$', '+ toxe=4e-9', original, flags=re.M))
    devices = bench.circuit(contract, width, length, [*paths[:-1], changed])
    _, settings, _ = bench.measure(executable, work / 'oxide', contract, bench.deck(contract, devices, oxide),
                                   width, length, oxide)
    observed = settings['TOXE_nm']
    table = json.loads((ROOT / inputs.frozen(contract['polarity'][0])[0]).read_bytes())
    fixed = criteria.check_nominal(table, {}, settings, {})[oxide['id'], None, None]
    if fixed['status'] != 'fail' or fixed.get('values', {}).get('TOXE_nm') != observed:
        raise AssertionError(f"{oxide['id']}: did not detect the changed resolved TOXE")
    result['oxide'] = dict(row=oxide['id'], W_nm=width, L_nm=length,
                           measured_nm=observed, residual_nm=observed - oxide['value'])
    return result


def scored_row(row, width, length, result):
    detail = dict(id=row['id'], W_nm=width, L_nm=length, **result)
    if 'value' in result:
        detail['residual'] = result['value'] - criteria.number(row['value'])
    elif 'values' in result:
        detail['residual'] = {k: v - criteria.number(row['condition']['EPSROX'] if k == 'EPSROX'
                                                     else row['value']) for k, v in result['values'].items()}
    elif 'signed_ID_A' in result:
        currents = list(map(abs, result['signed_ID_A']))
        detail['successive_increases_A'] = [b-a for a, b in zip(currents, currents[1:])]
        if row['id'] == 'P-TO-12':
            d = list(map(abs, map(criteria.number, row['condition']['VDS_V'])))
            a, b = detail['successive_increases_A']
            detail['decrease_in_slope_A_per_V'] = a / (d[1]-d[0]) - b / (d[2]-d[1])
    elif 'points' not in result:
        detail['residual'] = None  # A missing observation has no numerical residual.
    if result['status'] != 'pass':
        detail['condition'] = row['condition']
    return detail


def require_matching_sweep_endpoint(endpoint):
    transfer = endpoint['transfer_ID_A']
    output = endpoint['output_ID_A']
    if not core_libraries.same_current(transfer, output):
        raise ValueError(f"sweep endpoint at VGS={endpoint['VGS_V']} V, VDS={endpoint['VDS_V']} V: "
                         f'transfer current {transfer} A differs from output current {output} A')


def measure_pair_member(executable, work, contract, table, comparison, paths, *, roadmap_source=None):
    oxide, short_vt, long_vt, *_ = criteria.fit_rows(table)
    roadmap = road_entries(roadmap_source or paths[-1], contract)
    coupons, observations, errors = {}, [], []
    measured_settings = {}
    nominal_width = short_vt['condition']['W_nm']
    nominal_length, = short_vt['condition']['L_nm']
    sizes = widths(contract)
    for width in sizes:
        for length in contract['parameters']['L']['values']:
            devices = bench.circuit(contract, width, length, paths)
            label = f'W{width:g}-L{length}'
            fields = {}
            try:
                currents, fields, observation = bench.measure(
                    executable, work / label, contract, bench.deck(contract, devices, oxide), width, length, oxide)
                coupons[width, length] = currents
                observations.append(dict(W_nm=width, L_nm=length, **observation))
                if length in short_vt['condition']['L_nm']:
                    fields['drawn_nominal_L_nm'] = round(observation['geometry']['l']*1e9, 12)
            except (ValueError, KeyError) as exc:
                errors.append(f'{label}: {exc}')
            measured_settings[width, length] = {**roadmap, **fields}
    nominal_size = (nominal_width, nominal_length)
    scores = criteria.check_nominal(table, comparison, measured_settings[nominal_size], coupons)
    # Supply and resolved oxide apply to every geometry. Keep the measured
    # point even when its observation is missing or another coupon passes.
    settings_rows = [oxide['id'][:-2] + '01', oxide['id']]
    for key in settings_rows + [oxide['id'][:-2] + '03']:
        scores[key, *nominal_size] = scores.pop((key, None, None))
    for size, settings in measured_settings.items():
        if size != nominal_size:
            local = criteria.check_nominal(table, comparison, settings, {})
            for key in settings_rows:
                scores[key, *size] = local[key, None, None]
    # Use the actual seeded widths for the same signed DC checks at each applicable L.
    rows = {r['id']: r for r in table['rows']}
    for key in table['holdout']['repeat_rows']:
        row = rows[key]
        for width in sizes[1:-1]:
            for length in row['condition']['L_nm']:
                try:
                    result = criteria._score_dc(row, criteria.number(width), length, coupons[width, length],
                                                comparison, long_vt)
                except (KeyError, ValueError) as exc:
                    result = dict(status='fail', reason=str(exc))
                scores[key, width, length] = result

    details = [scored_row(rows[key], w, l, result) for (key, w, l), result in scores.items()]
    # The measured maximum-drive trace is identified. Neither polarity has
    # labelled intermediate gates for an absolute-overdrive residual.
    comparison_width = comparison['project_conditions']['W_nm']
    comparison_length = comparison['project_conditions']['L_nm']
    vt = scores[long_vt['id'], comparison_width, comparison_length].get('value')
    polarity = table['polarity']
    row12 = next(r for r in details if r['id'].endswith('-12'))
    row12['absolute_overdrive'] = 'indeterminate'
    row12['absolute_mapping_limit'] = 'The measured family lacks identified bracketing gate traces.'
    row12['absolute_residual'] = None
    row12['mapping_difference'] = None
    row12['project_VDS_V'] = rows[row12['id']]['condition']['VDS_V']
    if polarity == 'pmos':
        # Only the order and the change of slope are frozen for this trace.
        reference = comparison['rows'][row12['id']]['reference']
        row12['reference_VGS_V'] = reference['VGS_V']
        row12['reference_VDS_V'] = reference['VDS_V']
    if vt is not None:
        marker = criteria.number(comparison['registration']['approximate_Vth_V'][polarity])
        full_gate = criteria.number(rows[row12['id']]['condition']['VGS_V'])
        row12['absolute_reference_VGS_V'] = marker + full_gate - vt
    for detail in details:
        if detail['status'] != 'pass':
            errors.append(json.dumps(detail, default=str))
    return dict(coupons=observations, rows=details), errors


def core_section_deck(io_path, core_path, section, contracts):
    geometry = 'w=1000n l=180n nf=1 m=1'
    nmos = contracts['n']['spice_wrapper']
    pmos = contracts['p']['spice_wrapper']
    return '\n'.join([
        'Installed IO currents beside a guarded core nMOS',
        f'.lib "{io_path}" tt', f'.lib "{core_path}" {section}',
        '.options reltol=1e-7 abstol=1e-18 vntol=1e-9', '.temp 27',
        'Vnd nd 0 1.8', 'Vng ng 0 1.8', f'Xio_n nd ng 0 0 {nmos} {geometry}',
        'Vrail vddio 0 1.8', 'Vpd pd vddio -1.8', 'Vpg pg vddio -1.8',
        f'Xio_p pd pg vddio vddio {pmos} {geometry}',
        'Vcd cd 0 1.0', 'Vcg cg 0 1.0', f'Xcore cd cg 0 0 nfet_core_x {geometry}',
        '.end', '',
    ])


def measure_core_section(executable, work, io_path, core_path, section, contracts):
    label = f'{core_path.stem}-{section}'
    directory = work / label
    payload = work / (label + '.cir')
    payload.write_text(core_section_deck(io_path, core_path, section, contracts))
    vectors = ['i(vnd)', 'i(vpd)', 'i(vcd)']
    driver = '\n'.join([
        'Seeded core section probe', '.control', f'setseed {core_libraries.SEED}',
        f'source ../{payload.name}', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
        'op', 'wrdata op.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', '',
    ])
    code, log = bench.execute(executable, directory, driver)
    present = ['op'] if (directory / 'op.dat').is_file() else []
    if bench.convergence(code, log, present, required=['op'])['verdict'] != 'PASS':
        raise ValueError('ngspice failed or missing output, see ngspice.log')
    branches, = bench.data(directory, 'op', vectors, 1)
    # Take the row identity from the sourced payload's library cards.
    cards = re.findall(r'^\.lib "([^"]+)" (\S+)$', payload.read_text(), re.M)
    if len(cards) != 2 or cards[0] != (str(io_path), 'tt') or Path(cards[1][0]).parent != io_path.parent:
        raise ValueError('expected nominal IO and one installed core library card')
    sourced_path, sourced_section = cards[1]
    # A drain voltage source's branch current is opposite to the drain current.
    return dict(library=Path(sourced_path).name, section=sourced_section,
                **dict(zip(SECTION_CURRENTS, (-amps for amps in branches), strict=True)))


def io_current_change(key, polarity, typical, measured):
    return f'{"/".join(key)}: {polarity} IO current changed from TT {typical} A to {measured} A'


def score_core_sections(rows):
    """Require one finite signed observation per guarded library and section."""
    errors, by_section = [], {}
    for row in rows:
        key = row['library'], row['section']
        label = '/'.join(key)
        if key in by_section:
            errors.append(f'{label}: duplicate core section')
        by_section[key] = row
        for name in SECTION_CURRENTS:
            current = row.get(name)
            if type(current) not in (float, int) or not math.isfinite(current):
                errors.append(f'{label}: missing or nonfinite {name}')
    expected = set(CORE_SECTIONS)
    errors.extend(f'{"/".join(key)}: missing core section' for key in sorted(expected - by_section.keys()))
    errors.extend(f'{"/".join(key)}: unexpected core section' for key in sorted(by_section.keys() - expected))
    if errors:
        return errors

    typical = by_section[CORE_TT]
    for key, row in by_section.items():
        for name, polarity, sign in [('nmos_ID_A', 'nMOS', 1), ('pmos_ID_A', 'pMOS', -1)]:
            measured = row[name]
            if sign * measured <= 0:
                errors.append(f'{"/".join(key)}: {polarity} IO current has wrong sign ({measured} A)')
            elif not core_libraries.same_current(typical[name], measured):
                errors.append(io_current_change(key, polarity, typical[name], measured))
    for key in (CORE_SS, CORE_FF_MC):
        measured = by_section[key]['core_ID_A']
        if core_libraries.same_current(typical['core_ID_A'], measured):
            errors.append(f'{"/".join(key)}: inactive core witness ({measured} A vs TT {typical["core_ID_A"]} A)')
    return errors


def pmos_section_control(rows):
    # Only the copied ff_mc row changes, and its pMOS current keeps its sign.
    altered = [row.copy() for row in rows]
    by_section = {(row['library'], row['section']): row for row in altered}
    typical = by_section[CORE_TT]['pmos_ID_A']
    fault = by_section[CORE_FF_MC]
    fault['pmos_ID_A'] *= 2
    changed = fault['pmos_ID_A']
    expected = io_current_change(CORE_FF_MC, 'pMOS', typical, changed)
    errors = score_core_sections(altered)
    if errors != [expected]:
        raise AssertionError(f'pMOS current control: expected {expected}; observed {errors}')
    return dict(library=fault['library'], section=fault['section'], polarity='pMOS',
                tt_ID_A=typical, changed_ID_A=changed, diagnostic=expected)


def measure_core_sections(executable, work, io_path, contracts):
    work.mkdir()
    rows, errors, controls = [], [], {}
    for name, section in CORE_SECTIONS:
        try:
            rows.append(measure_core_section(executable, work, io_path, io_path.with_name(name), section, contracts))
        except (ValueError, OSError) as exc:
            errors.append(f'{name}/{section}: {exc}')
    errors.extend(score_core_sections(rows))
    if not errors:
        try:
            controls['pmos_current'] = pmos_section_control(rows)
        except AssertionError as exc:
            errors.append(str(exc))
        errors.extend(score_core_sections(rows))
    return dict(rows=rows, seed=core_libraries.SEED, controls=controls), errors


def selected_ac_library(kit, installed):
    """Verify the installed release, declaration and card before simulation."""
    source = thkox_library_source(ROOT)
    if source == ROOT/'models/lib'/library.LIBRARY:
        return False

    from checks.models.thkox import ac_criteria, ac_grid
    from checks.schematic.installed import validate_file
    from models.fit.thkox.ac13 import library as ac_library

    selected = release.read(ROOT/'tech/kit.json')['version']
    if release.read(kit/'tech/kit.json')['version'] != selected:
        raise AssertionError('Installed thick-oxide kit release differs from the selection')
    ac_criteria.verify_manifest(ROOT)
    for path in (release.AC_RANGE, release.LAYOUT_OPTION, loaded.DECLARATION,
                 *(inputs.frozen(p)[1] for p in 'np')):
        validate_file(kit, Path(path), ROOT/path)
    if ac_grid.read_grid(kit) != ac_grid.read_grid(ROOT):
        raise AssertionError('Installed thick-oxide AC grid differs from the freeze')
    rendered = ac_library.render(ROOT)
    if (source.read_bytes() != rendered or hashlib.sha256(rendered).hexdigest() !=
            'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'):
        raise AssertionError('Selected thick-oxide AC source differs from the verified records')
    validate_file(kit, installed.relative_to(kit), source)
    return True


def run(work):
    kit = ROOT / 'build/pdk'
    paths = bench.libraries(kit / 'libs.tech/ngspice')
    if not all(p.is_file() for p in paths):
        raise FileNotFoundError('missing installed model libraries, run make pdk')
    executable = Path(os.environ['TOOLS_PREFIX']).resolve() / 'bin/ngspice'
    version = timed_run([executable, '--version'], work/'ngspice-version.log', mode='version',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    pin = next(r['version'] for r in json.loads((ROOT/'env/tools.lock.json').read_bytes())['inputs']
               if r['name'] == 'ngspice')
    if not re.search(r'\bngspice-' + re.escape(pin) + r'\b', version):
        raise ValueError('pinned ngspice is required')
    versions = dict(ngspice=pin)
    ac_selected = selected_ac_library(kit, paths[-1])
    name = 'models/targets/thkox/comparison.json'
    manifest = inputs.verified('n')[inputs.MANIFEST]
    pins = {p: h for h, p in (line.split() for line in manifest.decode().splitlines())}
    data = (ROOT / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != pins[name]:
        raise AssertionError('frozen comparison changed')
    comparison = json.loads(data)
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    members, contracts, tables, errors = {}, {}, {}, []
    if not ac_selected and paths[-1].read_bytes() != library.render().encode():
        errors.append('installed nominal library differs from the selected records')
    # The roadmap dimensions are publication metadata carried by the DC
    # library comments. Electrical settings come from the selected X device.
    roadmap_source = ROOT/'models/lib'/library.LIBRARY if ac_selected else None
    for p in 'np':
        directory = work / p
        directory.mkdir()
        contract = contracts[p] = inputs.contract(p)
        target_path, contract_path, _ = inputs.frozen(p)
        frozen = inputs.verified(p)
        if (kit / contract_path).read_bytes() != frozen[contract_path]:
            errors.append(f'{p}MOS installed device contract differs from the frozen contract')
        table = tables[p] = json.loads(frozen[target_path])
        member, misses = measure_pair_member(executable, directory, contract, table, comparison, paths,
                                            roadmap_source=roadmap_source)
        members[p] = member
        errors.extend(misses)
        for coupon in member['coupons']:
            try:
                require_matching_sweep_endpoint(coupon['sweep_endpoint'])
            except (ValueError, KeyError) as exc:
                errors.append(f"{p}MOS W{coupon['W_nm']:g}-L{coupon['L_nm']}: {exc}")
        try:
            member['controls'] = controls(executable, directory, contract, paths, criteria.fit_rows(table)[0])
        except (ValueError, AssertionError) as exc:
            errors.append(f'{p}MOS control: {exc}')
    counts = dict(coupons=sum(len(m['coupons']) for m in members.values()),
                  row_evaluations=sum(len(m['rows']) for m in members.values()),
                  passed=sum(r['status'] == 'pass' for m in members.values() for r in m['rows']),
                  negative_controls=sum(len(m.get('controls', {})) for m in members.values()))
    try:
        report, misses = loaded.run(executable, work / 'loaded', kit, paths, contracts, tables, widths,
                                    expected=loaded.expected_vsb_reach(ac_selected))
        members['loaded'] = report
        errors.extend(misses)
        counts.update(loaded_states=len(report['loaded_states']),
                      reverse_sweeps=len(report['reverse_sweeps']),
                      reverse_crossings=sum(step['Vth_V'] is not None for sweep in report['reverse_sweeps']
                                            for step in sweep['steps']),
                      loaded_negative_controls=len(report['controls']))
    except (ValueError, KeyError, OSError, AssertionError) as exc:
        errors.append(f'loaded DC and reverse bias: {exc}')
    report, misses = measure_core_sections(executable, work / 'core-sections', paths[-1], contracts)
    members['core_sections'] = report
    errors.extend(misses)
    counts.update(core_section_cases=len(report['rows']), core_section_negative_controls=len(report['controls']))
    if ac_selected:
        from checks.models.thkox import ac_installed

        report, misses = ac_installed.run(executable, work/'ac', kit, paths[-1], contracts)
        members['ac'] = report
        errors.extend(misses)
        counts.update({f'ac_{label}_rows': sum(groups.values()) for label, groups in report['counts'].items()})
        counts['ac_negative_controls'] = len(report['controls']) - int('restored_fixture' in report['controls'])
    (work / 'measurements.json').write_text(json.dumps(members, indent=2, default=str, allow_nan=False) + '\n')
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=dict(
            file=(work / 'measurements.json').relative_to(ROOT).as_posix()))
    return dict(counts=counts, tool_versions=versions, seed=SEED,
                measurements_file=(work / 'measurements.json').relative_to(ROOT).as_posix(),
                limits=['The output comparison uses the frozen rail-fraction traces. The absolute-overdrive '
                        'residual and mapping sensitivity are indeterminate for both polarities.'])


if __name__ == '__main__':
    raise SystemExit(main('models/thkox/installed', run))
