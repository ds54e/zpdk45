# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify all six production power views and compare OpenSTA against a circuit meter."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from itertools import product
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import job_budget, write_json
from checks.digital.power import sta
from checks.liberty.power import controls, production_fixture as fixture, replay
from generators.digital.liberty.characterize.release import filename
from generators.digital.liberty.config import CORNERS, ROOT
from generators.digital.liberty.parse import numbers, parse
from generators.digital.liberty.record import digest
from generators.digital.power import bench
from generators.digital.power.inventory import GRID, classification, condition, events, plan, states
from generators.digital.power.liberty import tables
from generators.digital.power.method import FIXTURE, READER, REPLAY, agreement

VIEWS = tuple(product(CORNERS, ('min', 'max')))
CLASS_COUNTS = {'active': 47, 'static_tie': 2, 'physical_only': 4}
SELECT = ('Y', 'S', 'A & !B')
SELECT_AB01 = ('Y', 'S', '!A & B')
LIMITS = {
    'select_ab01': 'OpenSTA 3.1.0 equally averages combinational internal_power groups with multiple '
                   'when conditions. The A=0, B=1 select measurement exercises only that state. '
                   'An internal-power difference outside the frozen band is recorded as a reader limit '
                   'only when every select table passes independent replay, the report matches the mean, '
                   'and the exercised table agrees with the circuit meter within the frozen internal band.',
    'leakage': 'The leakage comparison uses settled isolated-cell decks weighted by state durations '
               'observed in the connected circuit. In-circuit static plateaus do not supply leakage.',
    'receiver_bias': 'The Liberty cell leakage model covers rail current only. The meter subtracts '
                     'power drawn by receiver pin current on all five links from driver internal power. '
                     'The inv1 to SDFF_X1.SI link dominates, reaching about 12.15 nW at SS. '
                     'The comparison also checks raw connected total power.',
}


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate power record key')
    return result


def check_record(receipt, timing_bytes, specs):
    timing = json.loads(timing_bytes)
    if (receipt['schema'], receipt['scope']) != (1, 'production'):
        raise ValueError('Expected a production power record')
    if receipt['timing_record_sha256'] != digest(timing_bytes):
        raise ValueError('Timing record digest mismatch')
    if Counter(receipt['cells']) != Counter(specs.keys()):
        raise ValueError('Power record cell inventory mismatch')
    expected_pieces = {f'{name}/{corner}' for name, corner in product(specs, CORNERS)}
    pieces = receipt['pieces']
    if set(pieces) != expected_pieces or any(not re.fullmatch('[0-9a-f]{64}', h)
                                             for h in pieces.values()):
        raise ValueError('Power record piece inventory or digest format mismatch')
    names = {filename(*key) for key in VIEWS}
    if set(receipt['files']) != names or set(timing['files']) != names:
        raise ValueError('Power record view inventory mismatch')
    return {name: entry['sha256'] for name, entry in timing['files'].items()}


def table_key(group):
    return group.owner, group.related, group.when


def expected_groups(name, spec):
    groups = defaultdict(set)
    for event in events(name, spec):
        if event.kind == 'clock_input':
            before = dict(event.before)
            if before[tables.active_data_pin(spec, before)] != event.q0:
                continue
        owner, related = (spec['output'], event.pin) if event.switching else (event.pin, '')
        groups[owner, related, tables.table_condition(event, spec)].add(event.table_edge)
    return groups


def audit_payload(payload, specs):
    for name, (groups, leakage) in payload.items():
        spec = specs[name]
        expected = expected_groups(name, spec)
        if Counter(map(table_key, groups)) != Counter(expected.keys()):
            raise ValueError(f'{name}: internal-power group inventory mismatch')
        for group in groups:
            if (group.slews_ps, group.loads_ff) != (GRID.slews_ps, GRID.loads_ff if group.related else ()):
                raise ValueError(f'{name}/{group.owner}: incomplete production power grid')
            for edge in set(tables.EDGES) - expected[table_key(group)]:
                if any(value for row in group.values_j[edge] for value in row):
                    raise ValueError(f'{name}/{group.owner}: power on an unreachable edge')
        outputs_by_input = defaultdict(set)
        for inputs, q in states(name, spec):
            outputs_by_input[tuple(inputs.items())].add(q)
        # Only distinguish stored Q values when both are reachable at these inputs.
        expected_leakage = []
        for inputs, outputs in outputs_by_input.items():
            if len(outputs) == 1:
                expected_leakage.append(condition(inputs))
            else:
                expected_leakage.extend(condition((*inputs, (spec['output'], q))) for q in outputs)
        if Counter(when for when, _ in leakage) != Counter(expected_leakage):
            raise ValueError(f'{name}: leakage condition inventory mismatch')
        if any(value < 0 for _, value in leakage):
            raise ValueError(f'{name}: negative leakage')


def without_power(root):
    cells = []
    for group in root.groups:
        if group.name == 'power_lut_template':
            continue
        if group.name == 'cell':
            pins = [replace(child, groups=[item for item in child.groups if item.name != 'internal_power'])
                    if child.name == 'pin' else child
                    for child in group.groups if child.name != 'leakage_power']
            group = replace(group, groups=pins,
                            attrs={k: v for k, v in group.attrs.items() if k != 'cell_leakage_power'})
        cells.append(group)
    return replace(root, groups=cells)


def audit_view(content, base, specs):
    root = parse(content)
    if Counter(cell.args for cell in root.children('cell')) != Counter((name,) for name in specs):
        raise ValueError('Liberty cell inventory mismatch')
    if any('cell_leakage_power' in cell.attrs for cell in root.children('cell')):
        raise ValueError('Unexpected unconditional cell leakage')
    payload = tables.read(content, specs)
    audit_payload(payload, specs)
    if without_power(root) != without_power(parse(base)):
        raise ValueError('Candidate timing or capacitance differs from the checkout view')
    return {name: ({table_key(group): group for group in groups}, dict(leakage))
            for name, (groups, leakage) in payload.items()}


def validate_candidates(candidate, timing=ROOT/'liberty'):
    specs = plan()
    classes = Counter(classification(name, spec) for name, spec in specs.items())
    if classes != CLASS_COUNTS:
        raise ValueError('Checkout cell classification mismatch')
    receipt = json.loads((candidate/'power-record.json').read_bytes(), object_pairs_hook=unique_object)
    timing_digests = check_record(receipt, (timing/'record.json').read_bytes(), specs)
    if {path.name for path in candidate.glob('*.lib')} != set(timing_digests):
        raise ValueError('Candidate Liberty file inventory mismatch')

    contents, payloads = {}, {}
    for key in VIEWS:
        name = filename(*key)
        content, base = (candidate/name).read_bytes(), (timing/name).read_bytes()
        entry = receipt['files'][name]
        if (entry['timing_sha256'] != timing_digests[name] or digest(base) != timing_digests[name]):
            raise ValueError(f'{name}: timing file digest mismatch')
        if entry['candidate_sha256'] != digest(content):
            raise ValueError(f'{name}: candidate digest mismatch')
        contents[key] = content.decode()
        try:
            payloads[key] = audit_view(contents[key], base.decode(), specs)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc
    for corner in CORNERS:
        if payloads[corner, 'min'] != payloads[corner, 'max']:
            raise ValueError(f'{corner}: min and max power payloads differ')
    return contents, payloads, receipt


def candidate_control(folder, contents, receipt, edits, *, rehash=True):
    folder.mkdir(parents=True, exist_ok=True)
    modified = deepcopy(receipt)
    for key, content in contents.items():
        name = filename(*key)
        content = edits.get(key, content).encode()
        (folder/name).write_bytes(content)
        if rehash:
            modified['files'][name]['candidate_sha256'] = digest(content)
    write_json(folder/'power-record.json', modified)
    return folder


def replace_cell(liberty, name, edit):
    changed, count = re.subn(rf'(?ms)^  cell \({name}\) \{{\n.*?^  \}}\n',
                             lambda match: edit(match[0]), liberty)
    if count != 1:
        raise ValueError(f'Control could not isolate {name}')
    return changed


def replace_select_group(liberty, group):
    def edit(cell):
        prefix = ('      internal_power () {\n        related_pin : "S";\n'
                  f'        when : "{group.when}";\n')
        pattern = rf'(?ms)^{re.escape(prefix)}.*?^      \}}\n'
        updated, count = re.subn(pattern, lambda _: tables.render_table(group), cell)
        if count != 1:
            raise ValueError('Control could not isolate the MUX select table')
        return updated

    return replace_cell(liberty, 'MUX2_X1', edit)


def structural_controls(folder, contents, payloads, receipt):
    key = ('tt', 'min')
    content = contents[key]
    mux = payloads[key]['MUX2_X1'][0][SELECT]
    changed = controls.map_values(mux, lambda edge, x, y, value: value*2)
    bad_receipt = deepcopy(receipt)
    bad_receipt['files'][filename(*key)]['candidate_sha256'] = '0'*64
    cases = (
        ('dropped_cell', 'cell inventory', {key: replace_cell(content, 'MUX2_X1', lambda _: '')},
         receipt, True),
        ('corrupt_digest', 'candidate digest mismatch', {}, bad_receipt, False),
        ('divergent_payload', 'min and max power payloads differ',
         {key: replace_select_group(content, changed)}, receipt, True),
        ('scaled_power_unit', 'power library units',
         {key: content.replace('leakage_power_unit : "1nW"', 'leakage_power_unit : "1uW"', 1)},
         receipt, True),
    )
    return [controls.rejects(name, why, lambda: validate_candidates(
        candidate_control(folder/name, contents, record, edits, rehash=rehash)))
            for name, why, edits, record, rehash in cases]


def select_samples(work, binary, corner):
    # Use a common slew to measure both directions separately. A paired cycle
    # alone can conceal an edge swap when the two energies cancel in its sum.
    spec = plan(('MUX2_X1',))['MUX2_X1']
    return {event.table_edge: replay.observe(
        work/event.table_edge, binary, 'MUX2_X1', spec, corner, event,
        fixture.MUX_SLEW_PS['fall'], fixture.LOAD_FF)['internal_j']
        for event in events('MUX2_X1', spec)
        if event.pin == 'S' and event.switching and event.condition(spec) == SELECT[2]}


def select_comparisons(group, samples):
    if set(samples) != {'rise', 'fall'}:
        raise ValueError('The negative-unate MUX select replay requires both rise and fall samples')
    load = group.loads_ff.index(fixture.LOAD_FF)
    slew = group.slews_ps.index(fixture.MUX_SLEW_PS['fall'])
    return {edge: dict(table_j=group.values_j[edge][slew][load], meter_j=metered,
                       passed=agreement(group.values_j[edge][slew][load], metered, REPLAY))
            for edge, metered in samples.items()}


def table_energy(group, edge, slew_ps, load_ff):
    def weights(axis, point):
        if not axis[0] <= point <= axis[-1]:
            raise ValueError('Select lookup outside the characterized power grid')
        high = min(bisect_right(axis, point), len(axis)-1)
        low = high-1
        fraction = (point-axis[low])/(axis[high]-axis[low])
        return ((low, 1-fraction), (high, fraction))

    return math.fsum(group.values_j[edge][x][y]*sx*ly
                     for x, sx in weights(group.slews_ps, slew_ps)
                     for y, ly in weights(group.loads_ff, load_ff))


def averaging_samples(work, binary, corner, point):
    if point is None:
        return {}
    name = 'MUX2_X1'
    spec = plan((name,))[name]
    samples = defaultdict(dict)
    for index, event in enumerate(events(name, spec)):
        if event.pin != 'S' or not event.switching:
            continue
        when, edge = tables.table_condition(event, spec), event.table_edge
        if edge in samples[when]:
            raise ValueError('Select table replay has multiple events for one edge')
        slew = point['slew_ps'][edge]
        result = replay.observe(work/str(index), binary, name, spec, corner, event, slew, point['load_ff'])
        samples[when][edge] = dict(meter_j=result['internal_j'], input_edge=event.edge)
    return dict(samples)


def band_evidence(actual, expected, band):
    error = actual-expected
    tolerance = max(band[0], band[1]*abs(expected))
    return dict(error=error, tolerance=tolerance, margin=tolerance-abs(error),
                passed=agreement(actual, expected, band))


def select_averaging_guard(groups, spec, point, samples, actual, metered):
    if point is None or 'sequential' in spec or spec['output'] != 'Y':
        return None
    state = condition((pin, point['side_inputs'][pin]) for pin in spec['inputs'] if pin != 'S')
    related = {when: group for (owner, pin, when), group in groups.items() if (owner, pin) == ('Y', 'S')}
    # An active input-owned group would add power to the instance report.
    if (state != SELECT_AB01[2] or state not in related or len(related) < 2 or '' in related
            or any(owner == 'S' and when in ('', state) for owner, _, when in groups)):
        return None

    replays, table_power = {}, {}
    complete = set(samples) == set(related)
    for when, group in related.items():
        rows = replays[when] = {}
        measured = samples.get(when, {})
        complete &= set(measured) == set(tables.EDGES)
        power = []
        for edge in tables.EDGES:
            # The reader uses same-direction slews for the non-unate select
            # arc. The transistor replay uses the physical input direction
            # in each state, at that table lookup's slew and load.
            slew = point['slew_ps'][edge]
            energy = table_energy(group, edge, slew, point['load_ff'])
            power.append(energy*point['edge_rate_hz'][edge])
            if edge in measured:
                sample = measured[edge]
                rows[edge] = dict(slew_ps=slew, table_j=energy, **sample,
                                  **band_evidence(energy, sample['meter_j'], REPLAY))
        table_power[when] = math.fsum(power)
    mean = math.fsum(table_power.values())/len(table_power)
    per_table = dict(tables=replays, complete=complete,
                     passed=complete and all(row['passed'] for rows in replays.values() for row in rows.values()))
    identity = dict(opensta_w=actual, mean_w=mean, table_power_w=table_power,
                    **band_evidence(actual, mean, READER))
    exercised = dict(when=state, table_w=table_power[state], metered_w=metered,
                     **band_evidence(table_power[state], metered, FIXTURE['internal']))
    return dict(instance='mux', cell='MUX2_X1', output_pin='Y', related_pin='S',
                operating_point=point, per_table_replay=per_table, unweighted_mean=identity,
                exercised_state=exercised,
                passed=per_table['passed'] and identity['passed'] and exercised['passed'])


def select_control(folder, contents, payloads, receipt, meter, baseline, samples):
    corner, view = 'tt', 'max'
    group = payloads[corner, view]['MUX2_X1'][0][SELECT]
    flipped = replace(group, values_j={'rise': group.values_j['fall'], 'fall': group.values_j['rise']})
    edits = {key: replace_select_group(contents[key], flipped)
             for key in ((corner, 'min'), (corner, 'max'))}
    candidate = candidate_control(folder/'candidate', contents, receipt, edits)
    changed, mutated, _ = validate_candidates(candidate)
    swapped, _, _ = fixture.report(folder, changed[corner, view], meter, 'select')
    outcome = controls.compare_term('swapped_select_edges', swapped, baseline, 'internal', 'mux')
    comparisons = select_comparisons(mutated[corner, view]['MUX2_X1'][0][SELECT], samples)
    outcome['replay'] = comparisons
    outcome['detected'] &= all(not row['passed'] for row in comparisons.values())
    return outcome


def scale_internal_power(liberty, name):
    def scale_row(match):
        return tables.vector(1000*value for value in numbers(match[1]))

    def scale_group(match):
        return re.sub(r'(?m)^          values \(.*\);$',
                      lambda values: re.sub(r'"([^"]+)"', scale_row, values[0]), match[0])

    return replace_cell(liberty, name, lambda cell: re.sub(
        r'(?ms)^      internal_power \(\) \{\n.*?^      \}\n', scale_group, cell))


def fixture_comparison(term, actual, expected):
    return dict(opensta_w=actual, metered_w=expected, passed=agreement(actual, expected, FIXTURE[term]))


def evaluate_report(corner, view, mode, observed, meter, leakage, payload, samples):
    metered = fixture.power_breakdown(meter, CORNERS[corner][0], leakage)
    limit = None
    if mode == 'select_ab01':
        name = 'MUX2_X1'
        limit = select_averaging_guard(payload[name][0], plan((name,))[name],
                                      fixture.mux_select_point(meter), samples,
                                      observed['mux']['internal'], metered['mux']['internal'])
    comparisons, gross, errors = {}, {}, []
    for instance, terms in observed.items():
        comparisons[instance] = {}
        for term in sta.TERMS:
            expected, actual = metered[instance][term], terms[term]
            comparison = fixture_comparison(term, actual, expected)
            comparisons[instance][term] = comparison
            if not comparison['passed']:
                if instance == 'mux' and term == 'internal' and limit and limit['passed']:
                    comparison['disposition'] = 'reader_averaging_limit'
                else:
                    errors.append(f'{corner}/{view}/{mode}/{instance}: {term} differs '
                                  f'(OpenSTA {actual:.6g} W, meter {expected:.6g} W)')
        gross[instance] = fixture_comparison('total', terms['total'], meter['gross_supply_w'][instance])
        if not gross[instance]['passed']:
            errors.append(f'{corner}/{view}/{mode}/{instance}: gross supply power differs')
    row = dict(corner=corner, view=view, mode=mode, comparisons=comparisons,
               gross_supply_comparisons=gross)
    if limit is not None:
        limit['separated'] = 'disposition' in comparisons['mux']['internal']
        row['reader_limit'] = limit
    return row, errors


def magnitude_control(folder, contents, receipt, meter, baseline):
    corner, view, mode = 'tt', 'max', 'select'
    instance, term = 'buf1', 'internal'
    master, _ = fixture.INSTANCES[instance]
    edits = {(corner, sense): scale_internal_power(contents[corner, sense], master)
             for sense in ('min', 'max')}
    candidate = candidate_control(folder/'candidate', contents, receipt, edits)
    changed, _, _ = validate_candidates(candidate)
    observed, _, _ = fixture.report(folder, changed[corner, view], meter, mode)
    comparison = fixture_comparison(term, observed[instance][term], baseline['metered_w'])
    return dict(name='scaled_buf_internal_x1000', detected=baseline['passed'] and not comparison['passed'],
                corner=corner, view=view, mode=mode, instance=instance, cell=master, term=term,
                scale=1000, baseline=baseline, comparison=comparison)


def averaging_controls(folder, contents, payloads, receipt, meter, leakage, samples, baseline):
    corner, view, mode = 'tt', 'max', 'select_ab01'
    name = 'scaled_select_when'
    # Scale the idle state so the exercised state still agrees with the meter.
    group = payloads[corner, view]['MUX2_X1'][0][SELECT]
    changed = controls.map_values(group, lambda edge, x, y, value: 1.2*value)
    edits = {(corner, sense): replace_select_group(contents[corner, sense], changed)
             for sense in ('min', 'max')}
    candidate = candidate_control(folder/name/'candidate', contents, receipt, edits)
    modified, mutated, _ = validate_candidates(candidate)
    observed, _, _ = fixture.report(folder/name, modified[corner, view], meter, mode)
    inconsistent = deepcopy(baseline)
    offset = .005*inconsistent['mux']['internal']
    for instance, term in product(('mux', 'Total'), ('internal', 'total')):
        inconsistent[instance][term] += offset
    # Increase the receiver subtraction to shift MUX internal power by 10 nW
    # while preserving the raw supply, activity and independent table replays.
    bias = meter['receiver_bias_w']
    shifted = {**meter, 'receiver_bias_w': {**bias, 'mux': bias['mux'] + 10e-9}}
    outcomes = []
    for fault, reader, circuit, payload, failed_guard in (
        (name, observed, meter, mutated[corner, view], 'per_table_replay'),
        ('inconsistent_select_mean', inconsistent, meter, payloads[corner, view], 'unweighted_mean'),
        ('shifted_select_meter', baseline, shifted, payloads[corner, view], 'exercised_state'),
    ):
        row, errors = evaluate_report(corner, view, mode, reader, circuit, leakage, payload, samples)
        proof = row['reader_limit']
        comparison = row['comparisons']['mux']['internal']
        failures = {guard for guard in ('per_table_replay', 'unweighted_mean', 'exercised_state')
                    if not proof[guard]['passed']}
        detected = (not proof['separated'] and not comparison['passed']
                    and failures == {failed_guard}
                    and len(errors) == 1 and errors[0].startswith(f'{corner}/{view}/{mode}/mux: internal differs'))
        outcomes.append(dict(name=fault, detected=detected, errors=errors, comparison=comparison,
                             reader_limit=proof))
    return outcomes


def verify(candidate, work):
    contents, payloads, receipt = validate_candidates(candidate)
    binary = bench.simulator()
    sta_version = subprocess.check_output([str(sta.binary()), '-version'], text=True, timeout=30).strip()
    spice_version = subprocess.check_output([str(binary), '--version'], env=bench.ENV, text=True, timeout=30)
    if sta_version != '3.1.0' or not re.search(r'\bngspice-44\.2(?=\s|$)', spice_version):
        raise ValueError('Expected pinned OpenSTA 3.1.0 and ngspice 44.2')
    versions = dict(opensta=sta_version, ngspice='44.2')
    jobs = job_budget()

    def measure(case):
        corner, mode = case
        loads = fixture.receiver_loads(contents[corner, 'max'])
        if loads != fixture.receiver_loads(contents[corner, 'min']):
            raise ValueError(f'{corner}: fixture receiver capacitance differs between views')
        return case, fixture.meter(work/'meter'/corner/mode, binary, corner, mode, loads)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        meters = dict(pool.map(measure, product(CORNERS, fixture.MODES)))
        settled = dict(zip(CORNERS, pool.map(lambda corner: fixture.settled_leakage(
            work/'leakage'/corner, binary, corner, {mode: meters[corner, mode] for mode in fixture.MODES}),
            CORNERS), strict=True))
        samples = dict(zip(CORNERS, pool.map(
            lambda corner: select_samples(work/'select-replay'/corner, binary, corner), CORNERS), strict=True))
        averaging = dict(zip(CORNERS, pool.map(lambda corner: averaging_samples(
            work/'select-averaging-replay'/corner, binary, corner,
            fixture.mux_select_point(meters[corner, 'select_ab01'])), CORNERS), strict=True))
    write_json(work/'settled-leakage.json', {corner: rows for corner, (_, rows) in settled.items()})
    reports, errors = [], []
    baseline = {}
    for (corner, view), mode in product(VIEWS, fixture.MODES):
        meter = meters[corner, mode]
        observed, annotations, lib_cells = fixture.report(
            work/'opensta'/corner/view/mode, contents[corner, view], meter, mode)
        report, failures = evaluate_report(corner, view, mode, observed, meter, settled[corner][0][mode],
                                           payloads[corner, view], averaging[corner])
        report.update(queried_cells=lib_cells, annotations=annotations, meter=meter)
        reports.append(report)
        errors.extend(failures)
        if (corner, view) == ('tt', 'max'):
            baseline[mode] = observed
    write_json(work/'fixture-results.json', reports)

    select = {corner: select_comparisons(payloads[corner, 'max']['MUX2_X1'][0][SELECT], samples[corner])
              for corner in CORNERS}
    for corner, edges in select.items():
        for edge, row in edges.items():
            if not row['passed']:
                errors.append(f'{corner}/MUX2_X1: negative-unate select {edge} fails independent replay')
    write_json(work/'select-replay.json', select)

    faults = structural_controls(work/'controls', contents, payloads, receipt)
    original = next(report['comparisons'] for report in reports
                    if (report['corner'], report['view'], report['mode']) == ('tt', 'max', 'select'))
    faults.append(select_control(work/'controls/swapped_select_edges', contents, payloads, receipt,
                                 meters['tt', 'select'], baseline['select'], samples['tt']))
    faults.append(magnitude_control(work/'controls/scaled_buf_internal_x1000', contents, receipt,
                                    meters['tt', 'select'], original['buf1']['internal']))
    faults.extend(averaging_controls(work/'controls', contents, payloads, receipt,
                                     meters['tt', 'select_ab01'], settled['tt'][0]['select_ab01'],
                                     averaging['tt'], baseline['select_ab01']))
    write_json(work/'controls.json', faults)
    errors += [f'Control undetected: {fault["name"]}' for fault in faults if not fault['detected']]
    counts = dict(cells=sum(CLASS_COUNTS.values()), **CLASS_COUNTS, views=len(VIEWS),
                  pieces=len(receipt['pieces']), metered_cycles=len(meters), power_reports=len(reports),
                  select_replays=sum(map(len, samples.values())),
                  averaging_replays=sum(len(edges) for states in averaging.values() for edges in states.values()),
                  reader_limits=sum(report.get('reader_limit', {}).get('separated', False) for report in reports),
                  controls=len(faults), controls_detected=sum(fault['detected'] for fault in faults))
    fields = ('corner', 'view', 'mode', 'comparisons', 'gross_supply_comparisons')
    measurements = [report if report['mode'] == 'select_ab01' else {field: report[field] for field in fields}
                    for report in reports]
    max_scan_receiver_bias = max(meter['receiver_bias_w']['inv1'] for (corner, _), meter in meters.items()
                                 if corner == 'ss')
    return dict(status='fail' if errors else 'pass', tool_versions=versions, counts=counts, errors=errors,
                limits=LIMITS, max_ss_scan_receiver_bias_w=max_scan_receiver_bias,
                measurements=measurements, select_replay=select, controls=faults)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-dir', type=Path, default=ROOT/'build/candidate-liberty')
    parser.add_argument('--out', type=Path, required=True, help='directory for results and native logs')
    args = parser.parse_args()
    candidate, work = args.candidate_dir.resolve(), args.out.resolve()
    if work.is_relative_to(candidate) or work.is_relative_to(ROOT/'liberty'):
        parser.error('Write results outside the input libraries')
    result_path = work/'result.json'
    start = time.monotonic()
    try:
        result_path.unlink(missing_ok=True)
        result = verify(candidate, work)
        result['wall_seconds'] = round(time.monotonic()-start, 3)
        write_json(result_path, result)
    except Exception as exc:
        result = dict(status='fail', errors=[str(exc) or type(exc).__name__], counts={}, tool_versions={},
                      wall_seconds=round(time.monotonic()-start, 3))
        try:
            write_json(result_path, result)
        except OSError as error:
            print(f'Could not write production Liberty power result: {error}', file=sys.stderr)
    print(f'Production Liberty power check {result["status"]}', flush=True)
    for error in result['errors'][:5]:
        print(error, file=sys.stderr)
    return int(result['status'] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
