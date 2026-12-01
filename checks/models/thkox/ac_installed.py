# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure and score the frozen loaded AC grid on installed guarded devices."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import math
import re
from subprocess import SubprocessError

from checks.common import ROOT, job_budget
from checks.models.thkox import ac_criteria, ac_grid, ac_replay, bench, loaded
from models.fit.thkox.ac13 import bench as fit_bench

NAMES = tuple(ac_criteria.OBSERVABLES)
JUNCTION = 'drain diagonal minus intrinsic and gate overlap'
DRIVE_PHASE = 30
AC_VECTORS = 'i(vdevice) i(vd) i(vload) i(vgate) i(vbody) v(di) v(gi) v(si) v(bi) v(ret)'
TIED_VECTORS = 'i(vtdevice) i(vtd) i(vtload) i(vtgate) i(vtsource) v(tdi) v(tgi) v(tsi) v(tsi) v(ret)'
OP_VECTORS = 'i(vdevice) i(vunit) v(di) v(gi) v(si) v(bi) v(ret)'
MODEL_VECTORS = ' '.join(f'@m.xbank_1.m1[{name}]' for name in ('vdsat', 'cdd', 'cgdo', 'capbd'))


def inventory(kit):
    points = {point.key: point for point in ac_grid.read_grid(kit)}
    references = {}
    for polarity in ('nmos', 'pmos'):
        fit, _ = ac_criteria.read_fit(polarity)
        holdout = ac_criteria.read_holdout(polarity)
        if fit.keys() & holdout.keys() or references.keys() & (fit.keys() | holdout.keys()):
            raise ValueError('KEY.duplicate: repeated frozen AC key')
        references.update(fit)
        references.update(holdout)
    if points.keys() != references.keys():
        key = min(points.keys() ^ references.keys())
        raise ValueError(f'{ac_replay.key_id(*key)}: frozen tables and declared AC grid differ')
    return points, references


def instance(point, name, pins):
    key = point.comparison_key
    return f'X{name} {pins} {key.wrapper} w={key.W_nm}n l={key.L_nm}n nf={key.NF} m={key.M}'


def execute(executable, work, text, temperature):
    try:
        code, log = bench.execute(executable, work, fit_bench.finish(text))
    except SubprocessError as exc:
        raise ValueError(f'CONVERGENCE: {work.name} ngspice did not complete') from exc
    temperatures = re.findall(r'Doing analysis at TEMP\s*=\s*([-+\d.]+)', log)
    verdict = bench.convergence(code, log, [], required=[])
    if (verdict['verdict'] != 'PASS' or fit_bench.ERROR_LINE.search(log)
            or fit_bench.SIMULATOR_REFUSAL_LINE.search(log)):
        raise ValueError('CONVERGENCE: ngspice rejected the deck or failed to solve, see ngspice.log')
    if not temperatures or any(float(value) != temperature for value in temperatures):
        raise ValueError(f'TEMPERATURE: expected {temperature} C, measured {sorted(set(temperatures))} C')
    return float(temperatures[-1])


def fixture(card, point, gate):
    volts = point.terminal_volts(gate)
    load = point.drain_load
    return ['Installed guarded thick-oxide loaded AC', f'.lib "{card}" tt',
            f'.temp {point.temperature_C}', '.options reltol=1e-9 abstol=1e-18 vntol=1e-10',
            *(f'v{pin.lower()} {pin.lower()} 0 dc {voltage} ac 0 {DRIVE_PHASE}'
              for pin, voltage in volts.items()),
            'vdevice d di 0', 'vload d dl 0',
            f'vreturn ret 0 {load.return_DC_V}',
            f'rparallel dl ret {load.resistance_ohm}', f'cparallel dl ret {load.capacitance_F}']


def control_lines():
    return ['.control', 'set numdgt=17', 'set wr_singlescale']


def solve_gate(executable, work, card, point):
    """Bracket and re-bias a guarded unit, then verify the physical bank separately."""
    source = point.terminal_volts(0)['S']
    upper = point.terminal_volts(point.gate_end_VGS_V)['G']
    target = fit_bench.number(float(point.unit_uA) * 1e-6)
    body = 's' if point.comparison_key.body == 'tied' else 'b'
    vectors = f'i(vdevice) v(di) v(g) v(s) v({body})'
    lines = fixture(card, point, 0) + [instance(point, 'probe', 'di g s ' + body)] + control_lines()
    lines += [
        f'let target = {target}', f'let direction = {point.sign}', f'let vsource = {source}',
        'let ilo = 0', 'let ihi = 0', 'let measured = 0',
        'op', 'wrdata low.dat ' + vectors, 'let const.ilo = direction * i(vdevice)',
        f'alter vg dc = {upper}', 'op', 'wrdata high.dat ' + vectors,
        'let const.ihi = direction * i(vdevice)', 'setplot const',
        'if ilo < target and ihi > target',
        '  let alo = 0', f'  let ahi = {abs(point.gate_end_VGS_V)}', '  let step = 0', '  let done = 0',
        f'  while step < {fit_bench.BISECTION_STEPS} and done = 0',
        '    let mid = (alo + ahi) / 2', '    let gate = vsource + direction * mid',
        '    alter vg dc = gate', '    op', '    let const.measured = direction * i(vdevice)',
        '    setplot const',
        f'    if abs(measured - target) <= {fit_bench.REACH_TOLERANCE / 2} * target',
        '      let done = 1', '    else', '      if measured < target', '        let alo = mid',
        '      else', '        let ahi = mid', '      end', '    end',
        '    let step = step + 1', '  end',
        '  op', '  wrdata settled.dat ' + vectors, 'end',
    ]
    execute(executable, work, lines, point.temperature_C)
    low, high = (fit_bench.samples(work, label, 6) for label in ('low', 'high'))
    ((_, off, *low_volts),), ((_, maximum, *high_volts),) = low, high
    fit_bench.check_clamps(low_volts, point.terminal_volts(0))
    fit_bench.check_clamps(high_volts, point.terminal_volts(point.gate_end_VGS_V))
    point.require_current_bracket(off * 1e6, maximum * 1e6)
    (_, current, _, gate, _, _), = fit_bench.samples(work, 'settled', 6)
    wanted = point.sign * float(target)
    if not math.isclose(current, wanted, rel_tol=fit_bench.REACH_TOLERANCE):
        raise ValueError(f'BIAS.current: guarded unit expected {wanted} A, measured {current} A')
    return gate, (off, maximum)


def bank_instances(point, tied):
    prefix = 'tbank' if tied else 'bank'
    pins = 'tgi tsi tsi' if tied else 'gi si bi'
    drain = 'tdi' if tied else 'di'
    return [instance(point, f'{prefix}_{i}', f'{drain if i > 1 else drain + "u"} {pins}')
            for i in range(1, point.N + 1)]


def bank_deck(card, point, frequencies, gate):
    # The four-terminal bank is also the loaded circuit for separate-body rows.
    # A second bank implements the real S/B connection for tied rows.
    source = point.terminal_volts(0)['S']
    lines = fixture(card, point, Decimal(str(gate))-source)
    lines += ['vunit di diu 0', 'vgate g gi 0', 'vsource s si 0', 'vbody b bi 0']
    lines += bank_instances(point, tied=False)
    tied = point.comparison_key.body == 'tied'
    if tied:
        drain = point.terminal_volts(0)['D']
        load = point.drain_load
        lines += [f'vtd td 0 dc {drain} ac 0 {DRIVE_PHASE}', 'vtdevice td tdi 0', 'vtunit tdi tdiu 0',
                  'vtgate g tgi 0', 'vtsource s tsi 0', 'vtload td tdl 0',
                  f'rtparallel tdl ret {load.resistance_ohm}', f'ctparallel tdl ret {load.capacitance_F}']
        lines += bank_instances(point, tied=True)
    lines += control_lines() + ['op', 'wrdata settled.dat ' + OP_VECTORS + ' ' + MODEL_VECTORS]
    if tied:
        lines += ['wrdata tied_dc.dat i(vtdevice) i(vtunit) v(tdi) v(tgi) v(tsi) v(tsi) v(ret)']
    lines += ['set appendwrite']
    ports = ('d', 'g', 's', 'b', 'td') if tied else ('d', 'g', 's', 'b')
    for drive, label in (('g', 'gate'), ('s', 'source'), ('d', 'drain'), ('b', 'body'), ('d', 'off')):
        if label == 'off':
            lines += [f'alter vg dc = {source}', 'op', 'wrdata off_dc.dat ' + OP_VECTORS]
        lines += [f'alter @v{pin}[acmag] = {int(pin == drive or (pin == "td" and drive == "d"))}'
                  for pin in ports]
        for frequency in frequencies:
            lines += [f'ac lin 1 {frequency} {frequency}', f'wrdata {label}.dat {AC_VECTORS}']
            if tied and label in ('gate', 'source', 'drain'):
                lines += [f'wrdata tied_{label}.dat {TIED_VECTORS}']
    return lines


def bank_count(deck, point, tied):
    prefix = 'Xtbank_' if tied else 'Xbank_'
    actual = [line for line in deck if line.startswith(prefix)]
    if len(actual) != point.N:
        raise ValueError(f'BANK.count: expected N={point.N}, measured N={len(actual)}')
    if actual != bank_instances(point, tied):
        raise ValueError('BANK.topology: expected identical guarded X units and declared terminal connections')
    return len(actual)


def validate_bias(point, contract, bounds, gate, temperature, count, samples, *, off=False):
    total, unit, *nodes, return_volts = samples
    requested = point.terminal_volts(Decimal(str(gate)) - point.terminal_volts(0)['S'])
    # Decimal rounding removes the binary representation error in the recorded voltages.
    volts = {pin: Decimal(str(round(value, 12))) for pin, value in zip('DGSB', nodes, strict=True)}
    bias = point.validate_settled_bias(contract, bounds, point.nets, volts)
    residuals = fit_bench.check_clamps(nodes, requested)
    if abs(return_volts - float(point.drain_load.return_DC_V)) > ac_criteria.BIAS_VOLTAGE_RESIDUAL_V:
        raise ValueError('LOAD.return: wrong drain-load return voltage')
    if not math.isclose(total, count * unit, rel_tol=1e-8, abs_tol=count * 1e-15):
        raise ValueError(f'BANK.current: measured total {total} A differs from {count} × {unit} A')
    headroom = point.sign * (point.gate_end_VGS_V - bias['VGS_V'])
    if not off:
        wanted = point.signed_total_uA * 1e-6
        if (not ac_criteria.bias_residual_ok(point, unit, residuals)
                or not math.isclose(total, wanted, rel_tol=ac_criteria.BIAS_CURRENT_RELATIVE)):
            raise ValueError(f'BIAS.current: expected bank {wanted} A and unit '
                             f'{float(point.signed_unit_uA)*1e-6} A, measured {total} A and {unit} A')
        if not (point.sign * bias['VGS_V'] > 0 and headroom > 0):
            raise ValueError(f'BIAS.window: settled gate {bias["VGS_V"]} V with {headroom} V headroom')
    return dict(N=count, total_ID_A=total, unit_ID_A=unit, terminal_V=dict(zip('DGSB', nodes, strict=True)),
                temperature_C=temperature, requested_gate_V=gate,
                gate_headroom_V=float(headroom), VGS_V=float(bias['VGS_V']))


def responses(work, name, drive, frequencies, *, tied=False):
    rows = fit_bench.samples(work, name, 21)
    if [row[0] for row in rows] != list(frequencies):
        raise ValueError(f'FREQUENCY.vector: {name} expected {list(frequencies)} Hz, '
                         f'measured {[row[0] for row in rows]} Hz')
    result = {}
    stimulus = complex(math.cos(math.radians(DRIVE_PHASE)), math.sin(math.radians(DRIVE_PHASE)))
    for frequency, *raw in rows:
        device, clamp, load, gate, body, *volts = map(complex, raw[::2], raw[1::2])
        driven = {drive, 'B'} if tied and drive == 'S' else {drive}
        if any(abs(v - (stimulus if pin in driven else 0)) > 1e-12
               for pin, v in zip('DGSBR', volts, strict=True)):
            raise ValueError(f'AC.clamp: {name} at {frequency:g} Hz has incorrect complex terminal drive')
        amplitude = volts['DGSB'.index(drive)]
        result[int(frequency)] = dict(device=device/amplitude, loaded=-clamp/amplitude, load=load/amplitude,
                                      gate=gate/amplitude, body=body/amplitude)
    return result


def drain_response(point, readings):
    loaded, load, device = (readings[k] for k in ('loaded', 'load', 'device'))
    gds = ac_criteria.deembed_gds(point, loaded, load)
    if abs(loaded - load - device) > max(1e-12, 1e-8 * abs(device)):
        raise ValueError('AC.drain: metered DUT and de-embedded drain admittances differ')
    return gds, loaded - load


def extract(point, normal, tied, intrinsic, overlap, junction):
    frequency = point.comparison_key.frequency_Hz
    omega = math.tau * frequency
    drain = normal['drain'][frequency]
    gds, ydd = drain_response(point, drain)
    gm = normal['gate'][frequency]['device'].real
    diagnostics = {}
    if tied:
        tied_gds, _ = drain_response(point, tied['drain'][frequency])
        tied_gm = tied['gate'][frequency]['device'].real
        for name, coupon, common in (('gm', gm, tied_gm), ('gds', gds, tied_gds)):
            if not math.isclose(coupon, common, rel_tol=1e-8, abs_tol=1e-12):
                raise ValueError(f'AC.tie: {name} four-terminal {coupon} S, tied {common} S')
        gm, gds = tied_gm, tied_gds
        diagnostics['common_S_B_gate_F'] = -tied['source'][frequency]['gate'].imag / omega
        diagnostics['common_S_B_into_D_F'] = -tied['source'][frequency]['device'].imag / omega
    total = ydd.imag / omega
    cdb = total - intrinsic - overlap
    if not math.isclose(cdb, junction, rel_tol=1e-6, abs_tol=1e-21):
        raise ValueError(f'Cdb.junction: extracted {cdb} F, OP junction {junction} F')
    values = dict(gm=gm, gds=gds, Cgs=-normal['source'][frequency]['gate'].imag / omega,
                  Cgd=-drain['gate'].imag / omega, Cdb=cdb)
    diagnostics.update(drain_total_F=total, intrinsic_drain_F=intrinsic, gate_overlap_F=overlap,
                       OP_junction_F=junction, D_from_B_F=-normal['body'][frequency]['device'].imag / omega,
                       on_B_from_D_F=-drain['body'].imag / omega,
                       off_B_from_D_F=-normal['off'][frequency]['body'].imag / omega)
    return dict(values=values, Cdb_definition=JUNCTION, diagnostics=diagnostics)


def measure_bank(executable, work, point, contract, bounds, frequencies, gate, deck):
    temperature = execute(executable, work, deck, point.temperature_C)
    netlist = (work/'bench.cir').read_text().splitlines()
    tied = point.comparison_key.body == 'tied'
    count = bank_count(netlist, point, tied=False)
    (_, *dc, vdsat, cdd, cgdo, capbd), = fit_bench.samples(work, 'settled', 12)
    settled = validate_bias(point, contract, bounds, gate, temperature, count, dc)
    settled['VDSAT_V'] = abs(vdsat)
    settled['VDS_minus_VDSAT_V'] = abs(float(point.comparison_key.VDS_V)) - abs(vdsat)
    (_, *off), = fit_bench.samples(work, 'off_dc', 8)
    validate_bias(point, contract, bounds, float(point.terminal_volts(0)['G']), temperature, count, off, off=True)
    if tied:
        count = bank_count(netlist, point, tied=True)
        (_, *dc), = fit_bench.samples(work, 'tied_dc', 8)
        common = validate_bias(point, contract, bounds, gate, temperature, count, dc)
        settled.update(common)
    drives = (('gate', 'G'), ('source', 'S'), ('drain', 'D'), ('body', 'B'), ('off', 'D'))
    normal = {name: responses(work, name, drive, frequencies) for name, drive in drives}
    common = {name: responses(work, 'tied_'+name, drive, frequencies, tied=True)
              for name, drive in drives[:3]} if tied else {}
    rows = []
    for frequency in normal['drain']:
        at_frequency = fit_bench.point_at(point, frequency)
        try:
            reading = extract(at_frequency, normal, common, count*cdd, count*cgdo, count*capbd)
        except ValueError as exc:
            raise ValueError(f'{ac_replay.key_id(*at_frequency.key)}: {exc}') from exc
        rows.append((at_frequency.key, dict(reading, settled=settled)))
    return rows


def row_set_errors(expected, observed):
    def diagnostics(keys, reason):
        return [dict(id=ac_replay.key_id(*key), reason=reason) for key in sorted(keys)]
    return (diagnostics(expected - observed, 'KEY.missing')
            + diagnostics(observed - expected, 'KEY.foreign'))


def row_errors(key, reference, observed):
    label = ac_replay.key_id(*key)
    if observed.get('Cdb_definition') != JUNCTION:
        return [dict(id=label, reason='Cdb.definition', expected=JUNCTION,
                     observed=observed.get('Cdb_definition'))]
    values = observed['values']
    if values.keys() != set(NAMES) or not all(ac_criteria._finite(value) for value in values.values()):
        return [dict(id=label, reason='AC.observable: missing, foreign or nonfinite quantity')]
    diagnostics = observed['diagnostics']
    off = diagnostics.get('off_B_from_D_F')
    on = diagnostics.get('on_B_from_D_F')
    # Score the extracted junction and the frozen body-sensed criterion.
    ordered = [values[name] for name in NAMES]
    junction = ac_replay.ac_diagnostics(reference, [*ordered, None])
    errors = ac_replay.misses(item for item in junction if item['observable'] in NAMES)
    if not ac_criteria.cdb_accepted(reference, off_B_from_D=off, on_B_from_D=on):
        body_values = dict(values, Cdb=float(off) if ac_criteria._finite(off) else None)
        ordered = [body_values[name] for name in NAMES]
        ordered.append(float(on) if ac_criteria._finite(on) else None)
        if ac_criteria.accepts('Cdb', reference['targets']['Cdb'], off):
            observable = 'saturation_Cdb_difference'
        else:
            observable = 'Cdb'
        body_error = next((item for item in ac_replay.ac_diagnostics(reference, ordered)
                           if item['observable'] == observable), None)
        if body_error is None:
            errors.append(dict(id=label, reason='Cdb.body_sense: invalid reference regime'))
        else:
            if observable == 'Cdb':
                body_error['observable'] = 'Cdb.off_B_from_D'
            errors.append(body_error)
    return errors


def known_limit(diagnostic):
    label = diagnostic['id']
    key = label, diagnostic['observable']
    return ac_replay.HOLDOUT_LIMITS[label.split('|')[1][0]].get(key, 1.0)


def score(references, rows):
    """Require exact coverage before paired scoring, preserving diagnostic keys."""
    observed = {}
    errors = []
    for key, row in rows:
        if key in observed:
            errors.append(dict(id=ac_replay.key_id(*key), reason='KEY.duplicate'))
        observed[key] = row
    errors.extend(row_set_errors(references.keys(), observed.keys()))
    passing = set()
    for key in sorted(references.keys() & observed.keys()):
        failures = row_errors(key, references[key], observed[key])
        errors.extend(failures)
        if not failures:
            passing.add(key)
    known = []
    if not errors:
        for polarity in 'np':
            member = {k: r for k, r in references.items() if k[1].wrapper.startswith(polarity)}
            arrays = {ac_replay.key_id(*key): [observed[key]['values'][name] for name in NAMES]
                      for key in member if key in observed}
            if len(arrays) != len(member):
                continue
            limits = ac_replay.HOLDOUT_LIMITS[polarity]
            diagnostics = ac_replay.consistency(member, arrays, temperatures=True, include=limits)
            for item in diagnostics:
                limit = known_limit(item)
                if (item['id'], item['observable']) in limits:
                    known.append(dict(item, limit=limit))
                if not abs(item['signed_residual']) <= limit:
                    errors.append(dict(item, limit=limit))
            if {(d['id'], d['observable']) for d in diagnostics} & limits.keys() != limits.keys() & {
                    (ac_replay.key_id(*key), 'temperature difference gds') for key in member}:
                errors.append(dict(reason='TEMPERATURE.pair: missing known-limit diagnostic'))
    failed_ids = {error.get('id') for error in errors}
    passing = {key for key in passing if ac_replay.key_id(*key) not in failed_ids}
    return observed, passing, errors, known


def run(executable, work, kit, card, contracts):
    from checks.models.thkox import ac_controls

    work.mkdir()
    points, references = inventory(kit)
    ranges = loaded.read_range(kit/loaded.DECLARATION, contracts)['devices']
    groups = defaultdict(list)
    for point in points.values():
        groups[point.temperature_C, point.comparison_key[:-1]].append(point)

    def measure(group):
        point = group[0]
        contract = contracts[point.comparison_key.wrapper[0]]
        bounds = ranges[contract['name']]
        frequencies = tuple(p.comparison_key.frequency_Hz for p in group)
        label = ac_replay.key_id(*point.key).rsplit('|', 1)[0]
        directory = work/label.replace('|', '_')
        directory.mkdir()
        try:
            gate, bracket = solve_gate(executable, directory/'gate', card, point)
            deck = bank_deck(card, point, frequencies, gate)
            results = measure_bank(executable, directory/'bank', point, contract, bounds, frequencies, gate, deck)
            for _, row in results:
                row['settled'].update(endpoint_unit_ID_A=bracket)
            return results, None
        except (ValueError, OSError) as exc:
            return [], dict(id=label, reason=str(exc))

    rows, errors = [], []
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        for measured, error in pool.map(measure, groups.values()):
            rows.extend(measured)
            if error:
                errors.append(error)
    observed, passing, failures, known = score(references, rows)
    errors.extend(failures)
    counts = {}
    labels = [f'{p}MOS {t} C' for p in 'np' for t in ac_criteria.TEMPERATURES_C]
    for label, keys in [('expected', points), ('measured', observed), ('passing', passing)]:
        totals = Counter(f'{key.wrapper[0]}MOS {t} C' for t, key in keys)
        counts[label] = {group: totals[group] for group in labels}
    high = {}
    for polarity in 'np':
        for t in ac_criteria.TEMPERATURES_C:
            candidates = [p for p in points.values() if p.comparison_key.wrapper.startswith(polarity)
                          and p.temperature_C == t]
            point = max(candidates, key=lambda p: p.N)
            if point.key in observed:
                high[f'{polarity}MOS {t} C'] = observed[point.key]['settled']
    controls = {}
    if not errors:
        try:
            controls = ac_controls.run(
                executable, work/'controls', card, contracts, ranges, points, references, rows, known)
        except (AssertionError, ValueError, OSError) as exc:
            errors.append(dict(reason=str(exc)))
    evidence = work/'rows.json'
    evidence.write_text(json.dumps({ac_replay.key_id(*key): row for key, row in rows}, allow_nan=False) + '\n')
    return dict(counts=counts, high_current_banks=high, known_limits=known, controls=controls,
                rows_file=evidence.relative_to(ROOT).as_posix(), failures=errors), [
                    json.dumps(error, default=str) for error in errors]
