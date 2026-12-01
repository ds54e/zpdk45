# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent reduction of the selected BSIM4 terminal and nominal DC traces."""
from decimal import Decimal
import json
import math
from shutil import copyfile

from checks.models.thkox import ac_criteria, ac_grid
from checks.models.thkox.check import trace_samples, trace_threshold, ROUNDOFF
from models.fit.thkox.ac13 import bench, inputs, search

NAMES = ('gm', 'gds', 'Cgs', 'Cgd', 'Cdb', 'on_Cdb')
# 1.3 documented high-current 25-to-27 °C gds temperature-difference limit.
HOLDOUT_LIMITS = {
    polarity: {
        (f'27|{polarity}fet_thkox_x|{width}|{length}|1|1|{body}|{vds}|0|3000|{frequency}',
         'temperature difference gds'): 1.05
        for width, length, vds in geometries
        for body in ('tied', 'separate')
        for frequency in (100000, 300000, 1000000)
    }
    for polarity, geometries in (
        ('n', [(1000, 1800, '0.9')]),
        ('p', [(1000, 180, '-0.9'), (1010, 180, '-0.9')]),
    )
}
ROW_LAYOUT = dict(key=list(ac_criteria.KEY_FIELDS), key_separator='|', observables=list(NAMES),
                  units=['S', 'S', 'F', 'F', 'F', 'F'],
                  residuals=['gm', 'gds', 'Cgs', 'Cgd', 'Cdb', 'saturation_Cdb_difference (only in saturation)', 'reach'])


def key_id(temperature, key):
    # The grid stores decimal quantities such as 0.90 and its serialized
    # table can spell the same key as 0.9. Preserve exact decimal equality.
    fields = [str(temperature)]
    for index, value in enumerate(key):
        if index in (0, 5):
            fields.append(str(value))
        else:
            number = Decimal(str(value))
            fields.append(format(number.normalize(), 'f') if number else '0')
    return '|'.join(fields)


def number_rows(path, size):
    rows = []
    for line in path.read_text('ascii').splitlines():
        values = tuple(map(float, line.split()))
        if len(values) != size or not all(math.isfinite(x) for x in values):
            raise ValueError(f'{path.name}: malformed or nonfinite raw sample')
        rows.append(values)
    return rows


def reduce_ac(directory, point, temperature):
    key = point.comparison_key
    label = key_id(temperature, key)
    try:
        (_, current, d, g, s, b, _, requested_gate), = number_rows(directory / 'on_dc.dat', 8)
        nodes = point.terminal_volts(0)
        nodes['G'] = requested_gate
        residual = {pin: observed - float(nodes[pin]) for pin, observed in zip('DGSB', (d, g, s, b))}
        if (not ac_criteria.bias_residual_ok(point, current, residual)
                or not 0 < point.sign*(g-s) < point.sign*float(point.gate_end_VGS_V)):
            raise ValueError('raw settled current or gate bracket differs')
        (_, _, *off_nodes, _), = number_rows(directory / 'off_dc.dat', 7)
        bench.check_clamps(off_nodes, point.terminal_volts(0))
        ports = {}
        for name, drive in (('gate', 'G'), ('source', 'S'), ('drain', 'D'), ('off', 'D')):
            data = number_rows(directory / (name + '.dat'), 21)
            if [row[0] for row in data] != list(bench.FREQUENCIES):
                raise ValueError(f'{name}: wrong discrete frequencies')
            for f, *values in data:
                currents = [complex(a, b) for a, b in zip(values[::2], values[1::2])]
                if any(abs(v - int(pin == drive)) > 1e-12 for pin, v in zip('DGSBR', currents[5:])):
                    raise ValueError(f'{name}: raw AC clamp differs at {f:g} Hz')
                ports[name, int(f)] = currents[:5]
        result = {}
        for f in bench.FREQUENCIES:
            device, clamp, load, gate, body = ports['drain', f]
            if abs(-clamp-load-device) > max(1e-12, 1e-8*abs(device)):
                raise ValueError(f'drain: terminal currents differ at {f} Hz')
            gds = ac_criteria.deembed_gds(bench.point_at(point, f), -clamp, load)
            omega = math.tau * f
            result[f] = [ports['gate', f][0].real, gds, ports['source', f][3].imag/omega,
                         gate.imag/omega, ports['off', f][4].imag/omega, body.imag/omega]
        return result
    except (ValueError, OSError) as exc:
        raise ValueError(f'{label}: {exc}') from exc


def reduce_off(directory, point, temperature):
    label = key_id(temperature, point.comparison_key)
    try:
        (_, _, *nodes, _), = number_rows(directory / 'off_dc.dat', 7)
        bench.check_clamps(nodes, point.terminal_volts(0))
        rows = number_rows(directory / 'off.dat', 21)
        if [row[0] for row in rows] != list(bench.FREQUENCIES):
            raise ValueError('unexpected off-state frequencies')
        result = {}
        for frequency, *values in rows:
            ports = [complex(a, b) for a, b in zip(values[::2], values[1::2])]
            if any(abs(value - (pin == 'D')) > 1e-12 for pin, value in zip('DGSBR', ports[5:])):
                raise ValueError('off-state AC clamp differs')
            result[int(frequency)] = ports[4].imag/(math.tau*frequency)
        return result
    except (OSError, ValueError) as exc:
        raise ValueError(f'{label}: {exc}') from exc


def nominal_dc(directory, polarity, dc):
    sweep = dc[1]['condition']
    start, stop = map(Decimal, sweep['VGS_sweep_V'])
    step = Decimal(sweep['gate_step_magnitude_V']).copy_sign(stop-start)
    gates = [start + step*i for i in range(int((stop-start)/step)+1)]
    samples = trace_samples(polarity, directory / 'transfer.dat', gates, Decimal(sweep['VDS_V']), sweep=True)
    drive = dc[3]['condition']
    (_, *branches), = trace_samples(polarity, directory / 'drive.dat', [Decimal(drive['VGS_V'])],
                                    Decimal(drive['VDS_V']))
    values = [float(trace_threshold(polarity, row, samples, col)) for col, row in enumerate(dc[1:3], 1)]
    values.extend(float(branch * 10**9 / row['condition']['W_nm']) for branch, row in zip(branches, dc[3:]))
    return {row['id']: value for row, value in zip(dc[1:], values, strict=True)}


class ComparisonSimulator(bench.Simulator):
    """Select the declared temperature point for the AC comparison decks."""
    temperature = 25

    def run(self, deck, label):
        if label in ('bracket', 'ac', 'off'):
            if deck.count('\n.temp 25\n') != 1:
                raise ValueError('expected one AC temperature directive')
            deck = deck.replace('\n.temp 25\n', f'\n.temp {self.temperature}\n')
        self.last_directory, trace = super().run(deck, label)
        return self.last_directory, trace


def diagnostic(label, name, unit, target, lo, hi, observed, **conditions):
    residual = search.band_residual(observed, target, lo, hi) if observed is not None else None
    return dict(id=label, observable=name, unit=unit, conditions=conditions, target=target,
                lower=lo, upper=hi, observed=observed, signed_residual=residual)


def ac_diagnostics(row, values):
    t, *key = row['key']
    label = key_id(t, key)
    conditions = dict(zip(ac_criteria.KEY_FIELDS, map(str, row['key']), strict=True), N=row['N'])
    measured = dict(zip(NAMES, values, strict=True))
    for name in ac_criteria.OBSERVABLES:
        target = float(row['targets'][name])
        yield diagnostic(label, name, ac_criteria.OBSERVABLES[name].unit, target,
                         *ac_criteria.band(name, target), measured[name], **conditions)
    if row['regime'] == 'saturation':
        width = max(ac_criteria.CDB_SATURATION_RELATIVE*float(row['targets']['Cdb']), ac_criteria.OBSERVABLES['Cdb'].floor)
        difference = None
        if measured['on_Cdb'] is not None and measured['Cdb'] is not None:
            difference = measured['on_Cdb']-measured['Cdb']
        yield diagnostic(label, 'saturation_Cdb_difference', 'F', 0., -width, width, difference, **conditions)


def dc_diagnostics(dc, observed):
    for row in dc[1:]:
        if row['id'] in observed:
            conditions = json.loads(json.dumps(row['condition'], default=str))
            conditions['temperature_C'] = 27
            yield diagnostic(row['id'], row['quantity'], row['unit'], float(row['value']),
                             *(float(row['tolerance'][k]) for k in ('min', 'max')), observed[row['id']],
                             **conditions)


def misses(diagnostics):
    return [r for r in diagnostics if r['signed_residual'] is None or not abs(r['signed_residual']) <= 1.]


def from_summary(best):
    values = {}
    for row in best['observations']:
        for f, scaled in row['scaled'].items():
            label = key_id(25, [*row['key'][:-1], f])
            if label in values:
                raise ValueError(f'{label}: duplicate summary row')
            values[label] = [scaled.get(n) for n in NAMES]
    return values


def compare_rows(expected_ids, raw, summary):
    ids = set(expected_ids)
    for name, rows in (('raw', raw), ('summary', summary)):
        if rows.keys() != ids:
            raise ValueError(f'{name}: missing or unexpected objective row {min(rows.keys() ^ ids)}')
    maximum = dict.fromkeys(NAMES, 0.)
    for label in sorted(raw):
        if len(raw[label]) != len(NAMES) or len(summary[label]) != len(NAMES):
            raise ValueError(f'{label}: incomplete raw or reported observable list')
        for name, derived, stored in zip(NAMES, raw[label], summary[label], strict=True):
            if not all(type(x) in (int, float) and math.isfinite(x) for x in (derived, stored)):
                raise ValueError(f'{label} {name}: nonfinite raw or reported observation')
            if not math.isclose(derived, stored, rel_tol=ROUNDOFF, abs_tol=0.0):
                raise ValueError(f'{label} {name}: raw {derived:.17g} differs from summary {stored:.17g}')
            if derived != stored:
                maximum[name] = max(maximum[name], abs(derived-stored)/max(abs(derived), abs(stored)))
    return maximum


def measured(rows, sim, polarity, card):
    points = search.points(polarity, rows)
    measured_values, failures, locations, signed = {}, [], {}, {}
    brackets, traces = {}, {}
    settings = search.method()['objective']
    missing_penalty = settings['missing_ac_residual']
    for (t, key), row in rows.items():
        sim.temperature = t
        point = points[t, key]
        geometry = t, key.W_nm, key.L_nm, key.VDS_V, key.VSB_V
        site = *geometry, point.unit_uA
        if site not in traces:
            if geometry not in brackets:
                try:
                    brackets[geometry] = bench.endpoints(sim, polarity, card, point)
                except ValueError as exc:
                    raise ValueError(f'{key_id(t, key)}: bracket: {exc}') from exc
            low, high = brackets[geometry]
            try:
                bench.measure_ac(sim, polarity, card, point, bench.FREQUENCIES, bracket=(low, high))
            except bench.Unreachable:
                bench.measure_off(sim, polarity, card, point, bench.FREQUENCIES)
                off = reduce_off(sim.last_directory, point, t)
                traces[site] = {f: [None, None, None, None, off[f], None] for f in bench.FREQUENCIES}, None
            except ValueError as exc:
                raise ValueError(f'{key_id(t, key)}: terminal measurement: {exc}') from exc
            else:
                traces[site] = reduce_ac(sim.last_directory, point, t), sim.last_directory
        values, directory = traces[site]
        label = key_id(t, key)
        scaled = [v*point.N if v is not None else None for v in values[key.frequency_Hz]]
        measured_values[label] = scaled
        if directory is not None:
            locations[label] = directory, point
        diagnostics = list(ac_diagnostics(row, scaled))
        low, high = brackets[geometry]
        current = float(point.unit_uA)*1e-6
        headroom = (high*point.sign-current)/current
        reach = max(0., 1.-headroom/settings['headroom_fraction'])
        if directory is None:
            shortfall = (low*point.sign-current)/current
            reach = max(math.nextafter(1., math.inf), reach, 1.+shortfall/settings['headroom_fraction'])
        diagnostics.append(diagnostic(label, 'reach', '1', 0., -1., 1., reach, low_A=low, high_A=high,
                                      key=list(map(str, row['key'])), N=point.N))
        signed[label] = [r['signed_residual'] for r in diagnostics]
        rejected = misses(diagnostics)
        for r in rejected:
            if r['observed'] is None:
                r.update(endpoint_currents_A=brackets[geometry], scored_residual=missing_penalty)
        failures.extend(rejected)
    return measured_values, signed, failures, locations


def consistency(rows, observations, *, temperatures, include=()):
    """Report frozen-band misses and any explicitly requested temperature diagnostics."""
    diagnostics = []
    series = {}
    for (t, key), row in rows.items():
        series.setdefault((t, key[:-1]), {})[key.frequency_Hz] = observations[key_id(t, key)]
    for (t, prefix), readings in series.items():
        key = ac_grid.ComparisonKey(*prefix, bench.CENTER)
        center = rows[t, key]
        for i, name in enumerate(NAMES[:-1]):
            values = {f: obs[i] for f, obs in readings.items()}
            if any(v is None for v in values.values()):
                continue
            target = float(center['targets'][name])
            if not ac_criteria.frequency_consistent(name, target, values):
                bound = max(abs(target)*ac_criteria.FREQUENCY_RELATIVE,
                            ac_criteria.CONSISTENCY_FLOOR_FRACTION * ac_criteria.OBSERVABLES[name].floor)
                diagnostics.append(diagnostic(key_id(t, key), 'frequency spread '+name, ac_criteria.OBSERVABLES[name].unit,
                                              0., -bound, bound, max(values.values())-min(values.values()), N=center['N']))
    if temperatures:
        for (key, count), pair in ac_criteria.temperature_pairs(rows).items():
            label = key_id(27, key)
            for i, name in enumerate(NAMES[:-1]):
                values = {t: observations[key_id(t, key)][i] for t in pair}
                if None in values.values():
                    continue
                targets = {t: float(row['targets'][name]) for t, row in pair.items()}
                observable = 'temperature difference '+name
                if (label, observable) in include or not ac_criteria.temperature_consistent(name, targets, values):
                    delta = targets[27] - targets[25]
                    width = max(max(map(abs, targets.values()))*ac_criteria.TEMPERATURE_RELATIVE,
                                ac_criteria.CONSISTENCY_FLOOR_FRACTION*ac_criteria.OBSERVABLES[name].floor)
                    diagnostics.append(diagnostic(label, observable, ac_criteria.OBSERVABLES[name].unit,
                                                  delta, delta-width, delta+width, values[27]-values[25], N=count))
    return diagnostics


def raw_control(output, locations, observations):
    label = next(iter(locations))
    directory, point = locations[label]
    temp = 25
    copy = output / 'raw-control'
    copy.mkdir()
    for name in ('gate', 'source', 'drain', 'off', 'on_dc', 'off_dc'):
        copyfile(directory / (name+'.dat'), copy / (name+'.dat'))
    path = copy / 'gate.dat'
    original = path.read_bytes()
    lines = original.decode().splitlines()
    fields = lines[0].split()
    fields[1] = str(float(fields[1])+0.001)
    lines[0] = ' '.join(fields)
    path.write_text('\n'.join(lines)+'\n')
    key = key_id(temp, [*point.comparison_key[:-1], bench.FREQUENCIES[0]])
    def compare():
        suite = reduce_ac(copy, point, temp)
        compare_rows([key], {key: [v*point.N for v in suite[bench.FREQUENCIES[0]]]}, {key: observations[key]})
    try:
        compare()
    except ValueError as exc:
        if key not in str(exc) or 'gm' not in str(exc):
            raise
        detected = str(exc)
    else:
        raise ValueError('edited raw AC sample escaped comparison')
    path.write_bytes(original)
    compare()
    return detected


def frozen_rows(polarity):
    inputs.verify(polarity)
    return ac_criteria.read_fit(polarity+'mos')


def validate_coverage(fit, root=inputs.ROOT):
    """Rescore the receipt and return every listed temperature-difference diagnostic."""
    if fit['row_layout'] != ROW_LAYOUT:
        raise ValueError('AC receipt operating key or observable order differs')
    polarity = fit['polarity']+'mos'
    rows, dc = ac_criteria.read_fit(polarity, root)
    holdout = ac_criteria.read_holdout(polarity, root)
    for section, table in (('rows', rows), ('holdout', holdout)):
        expected = {key_id(*key) for key in table}
        data = fit[section]
        for name in ('observed', 'signed_residuals'):
            if data[name].keys() != expected:
                raise ValueError(f'{section}: missing or unexpected {name} row {min(data[name].keys() ^ expected)}')
        for key, row in table.items():
            label = key_id(*key)
            values = data['signed_residuals'][label]
            if (len(values) not in (6, 7) or len(data['observed'][label]) != 6
                    or not all(type(v) in (int, float) and math.isfinite(v) for v in data['observed'][label])
                    or not all(type(v) in (int, float) and math.isfinite(v) for v in values)):
                raise ValueError(f'{label}: invalid AC receipt observation or residual')
            diags = list(ac_diagnostics(row, data['observed'][label]))
            failed = misses(diags)
            if failed:
                first = failed[0]
                raise ValueError(f"{label}: {section} receipt disagrees with the frozen band "
                                 f"for {first['observable']} (signed residual {first['signed_residual']})")
            if [r['signed_residual'] for r in diags] != values[:-1] or abs(values[-1]) > 1.:
                raise ValueError(f'{label}: {section} receipt disagrees with the frozen band')
    limits = HOLDOUT_LIMITS[fit['polarity']]
    known = {}
    for diag in consistency(rows | holdout, fit['rows']['observed'] | fit['holdout']['observed'],
                            temperatures=True, include=limits):
        key = diag['id'], diag['observable']
        residual = diag['signed_residual']
        if key not in limits or not abs(residual) <= limits[key]:
            raise ValueError(f"{diag['id']}: {diag['observable']} signed residual {residual} "
                             f"outside ±{limits.get(key, 1.)}")
        known[key] = diag
    if known.keys() != limits.keys():
        raise ValueError(f'missing holdout temperature difference: {min(limits.keys() - known.keys())}')
    nominal = list(dc_diagnostics(dc, fit['dc']))
    if fit['dc'].keys() != {r['id'] for r in dc[1:]} or misses(nominal) or nominal != fit['nominal_dc_rows']:
        raise ValueError('missing or failed nominal DC objective')
    # Preserve the original verdict against the frozen bands, including the
    # exact signed residuals, alongside the rescored diagnostics.
    reported = fit['holdout']
    expected_misses = misses(known.values())
    for diag in expected_misses:
        if diag not in reported['misses']:
            raise ValueError(f"{diag['id']}: stored holdout miss for {diag['observable']} disagrees with rescoring")
    passed = not expected_misses
    if (reported['passed'] is not passed or reported['outcome'] != ('passed' if passed else 'miss')
            or len(reported['misses']) != len(expected_misses)):
        raise ValueError('stored holdout verdict or miss count disagrees with rescoring')
    return list(known.values())


def rejected_contenders(directory, fit, rows, dc):
    diagnostics = []
    index = {key_id(t, key): row for (t, key), row in rows.items()}
    def describe(data):
        stage = data['stage']
        rejected = misses(dc_diagnostics(dc, data['dc']))
        for label, values in from_summary(data).items():
            row = index[label]
            measurements = ac_diagnostics(row, values)
            if stage == 'J':
                measurements = (r for r in measurements if r['observable'] == 'Cdb')
            rejected.extend(misses(measurements))
        for sample in data['observations']:
            status = sample['bias']
            if status and status['reach'] > 1:
                rejected.append(diagnostic(key_id(25, sample['key']), 'reach', '1', 0., -1., 1.,
                                           status['reach'], key=sample['key'], N=sample['N'],
                                           low_A=status['low_A'], high_A=status['high_A']))
        settings = search.method()['objective']
        for r in rejected:
            if r['observed'] is None:
                r['scored_residual'] = (settings['missing_dc_residual'] if r['id'] in data['dc']
                                        else settings['missing_ac_residual'])
        return dict(capmod=data['capmod'], stage=stage, tier=data.get('tier'), start=data['start'],
                    max_abs_residual=data['max_abs_residual'], refusals=data['refusals'], misses=rejected)

    for mode in search.method()['capmod']:
        for stage in ('J', 'S', 'L'):
            if f'{stage}-{mode}' in fit['stage_selections']:
                continue
            choices = [r for r in fit['starts'] if r['capmod'] == mode and r['stage'] == stage]
            if choices:
                r = min(choices, key=lambda s: (bool(s['refusals']), *search.rank(s)))
                name = f"{stage}-{r['tier']}-{mode}-{r['start']}"
                data = json.loads((directory / name / 'contender.json').read_bytes())
                diagnostics.append(describe(data))
            break
    if fit['final_candidates']:
        final = json.loads((directory / 'fit.json').read_bytes())['final_candidates']
        diagnostics.extend(describe(r) for r in final if not search.admissible(r))
    return diagnostics



def holdout_rows(polarity):
    return ac_criteria.read_holdout(polarity+'mos')


def receipt_controls(output, fit, observations):
    """Damage independent copies of the actual winning receipt and restore the bytes."""
    from models.fit.thkox.ac13 import records
    folder = output / 'receipt-controls'
    folder.mkdir()
    path = folder / 'fit.yaml'
    original = records.encode(fit)
    polarity = fit['polarity']
    messages = {}

    def reject(name, expected, data, check):
        path.write_bytes(records.encode(data))
        try:
            check()
        except ValueError as exc:
            if expected not in str(exc):
                raise
            messages[name] = str(exc)
        else:
            raise ValueError(f'{name}: damaged receipt escaped comparison')

    reject('polarity', 'identity mismatch', dict(fit, polarity='p' if polarity == 'n' else 'n'),
           lambda: records.read(folder, 'fit', polarity))
    copy = records.decode(original)
    label = next(iter(copy['rows']['observed']))
    del copy['rows']['observed'][label]
    reject('missing_row', label, copy, lambda: compare_rows(observations, observations,
                                                            records.read(folder, 'fit', polarity)[0]['rows']['observed']))
    copy = records.decode(original)
    mode = fit['chosen']['capmod']
    start, tier = fit['stage_selections'][f'L-{mode}']
    winning, = (r for r in copy['starts'] if (r['stage'], r['capmod'], r['tier'], r['start']) == ('L', mode, tier, start))
    winning['evaluation_count'] -= 1
    reject('truncated_start', 'truncated AC start', copy,
           lambda: records.verify_starts(records.read(folder, 'fit', polarity)[0], search.method()))
    path.write_bytes(original)
    restored, _ = records.read(folder, 'fit', polarity)
    records.verify_starts(restored, search.method())
    compare_rows(observations, observations, restored['rows']['observed'])
    return messages



def native_controls(output, sim, polarity, rows, card, fit, observations, locations):
    receipt_errors = receipt_controls(output, fit, observations)
    edited = raw_control(output, locations, observations)
    # Exercise one tied coordinate at the farther of its frozen bounds.
    bounds = search.method()['stages']['S']['coordinates']['cgso_cgdo']['bounds']
    changed = max(bounds, key=lambda v: abs(v-card['cgso']))
    perturbed_card = dict(card, cgso=changed, cgdo=changed)
    _, _, perturbed, _ = measured(rows, sim, polarity, perturbed_card)
    finite = [m for m in perturbed if m['observed'] is not None]
    if not finite:
        raise ValueError('perturbed tied overlap escaped every frozen AC band')
    restored, _, missed, _ = measured(rows, sim, polarity, card)
    compare_rows(observations, restored, observations)
    if missed:
        raise ValueError('restored card missed an AC band')
    return dict(raw_edit=edited, overlap_control_F_per_m=dict(original=card['cgso'], changed=changed),
                changed_overlap=finite[0], restored_rows=len(restored), receipt_controls=receipt_errors)


def archived_fit(directory, fit, best, rows, dc, output):
    """Bind the winner's optimizer summary to its own final raw deck sequence."""
    polarity = fit['polarity']
    mode = best['capmod']
    oxide = {name: fit['fixed_parameters'][name] for name in ('toxe', 'epsrox')}
    card = search.model(oxide, fit['defaults'][str(mode)], mode, best['vector'])
    points = search.points(polarity, rows)
    rail = next(iter(points.values())).body_V
    nominal = bench.dc_deck(polarity, rail, card, dc)
    candidates = []
    for path in sorted(directory.glob('[0-9]*-dc')):
        if (path / 'bench.cir').read_text() == nominal:
            index = int(path.name.split('-')[0])
            ac = directory / f'{index-1:05d}-ac' / 'bench.cir'
            if ac.is_file():
                lines = ac.read_text().splitlines()
                if all(f'ac lin 1 {f} {f}' in lines for f in bench.FREQUENCIES):
                    candidates.append(index)
    if len(candidates) != 1:
        raise ValueError(f'{polarity}MOS: expected one final three-frequency deck sequence, found {len(candidates)}')
    end, = candidates
    center = [point for point in points.values() if point.comparison_key.frequency_Hz == bench.CENTER]
    unique = {search.bias_key(p) for p in center}
    brackets = {key[:3] for key in unique}
    # The pending DC deck follows one bracket for each geometry/bias and
    # one three-frequency AC deck for each distinct per-unit current.
    first = end - len(unique) - len(brackets)

    class SavedDecks:
        index = first
        last_directory = None

        def run(self, expected, label):
            path = directory / f'{self.index:05d}-{label}'
            if (path / 'bench.cir').read_text() != expected:
                raise ValueError(f'{polarity}MOS {path.name}: selected measurement deck differs')
            self.last_directory = path
            self.index += 1
            return path, (path / 'ngspice.log').read_text()

    traces = SavedDecks()
    ordered = {}
    for point in center:
        for f in bench.FREQUENCIES:
            key = (25, bench.point_at(point, f).comparison_key)
            ordered[key] = rows[key]
    observed, _, failed, locations = measured(ordered, traces, polarity, card)
    if failed or traces.index != end:
        raise ValueError(f'{polarity}MOS selected raw AC failed: {failed[:1]}')
    maximum = compare_rows((key_id(*key) for key in rows), observed, from_summary(best))
    path, trace = traces.run(nominal, 'dc')
    bench.read_model(trace, card)
    actual_dc = nominal_dc(path, polarity, dc)
    for key, value in actual_dc.items():
        if not math.isclose(value, best['dc'][key], rel_tol=ROUNDOFF, abs_tol=ROUNDOFF):
            raise ValueError(f'{key}: independent reduction of the selected nominal trace differs')
    control = output / 'optimizer-trace-control'
    control.mkdir()
    edited = raw_control(control, locations, from_summary(best))
    return dict(row_count=len(observed), first_deck=first, last_deck=end, maximum_relative_difference=maximum,
                dc=actual_dc, identified_raw_edit=edited)
