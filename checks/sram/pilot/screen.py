# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Full-row electrical screening for the deeper routed SRAMs."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import product
import math

from checks.common import job_budget, write_json
from checks.mixed.check import NGSPICE_TIMEOUT_S
from checks.sram.core.bench import edge_time, probes as core_probes
from checks.sram.pilot.check import MODEL_FILES, NOMINAL
from examples.sram.bit.bench import LIMITS_V
from examples.sram.bit.measure import interpolate
from generators.digital.liberty.config import corner_conditions
from generators.sram.timing import sweep
from generators.sram.timing.pieces import piece_key
from generators.sram.timing.stimulus import (
    QUALIFIED_CYCLE_PS, READBACK_OPEN_PS, SETTLED_HIGH, SETTLED_LOW, TIME_TOLERANCE_PS,
    Stimulus, Waveform, _spice_nodes, checkerboards, observed_pins, ports_by_role,
    spice_deck, word_bits,
)


@dataclass(frozen=True)
class ScreeningCase:
    history: str
    plan: Stimulus

    @property
    def data_history(self):
        return int(self.plan.neighbor_data != self.plan.before)

    @property
    def label(self):
        p = self.plan.point
        label = (f'{p.corner}-{p.clock_slew_ps:g}ps-{p.load_ff:g}ff-'
                 f'r{self.plan.address}-{self.history}-{self.plan.before}')
        return f'{label}-h1' if self.data_history else label


def screening_cases(contract, *, diagnostic=False):
    grid = sweep.GRID
    rows, width = contract.data['words'], contract.data['bits_per_word']
    max_load = sweep.max_load_ff(contract)
    if rows != 8 or width not in (2, 4) or max_load != 4:
        raise ValueError('The deeper SRAM screen requires eight rows and a 4 fF pin ceiling')
    extremes = product((grid.slews_ps[0], grid.slews_ps[-1]), (grid.loads_ff[0], max_load))
    points = ((NOMINAL.clock_slew_ps, NOMINAL.load_ff), *extremes)
    mask = (1 << width) - 1
    all_rows = (2, .25) if width == 2 else (160, 4)
    for corner, (slew, load), row in product(sweep.CORNERS_ORDER, points, range(rows)):
        if diagnostic and corner != 'ss':
            continue
        point = replace(NOMINAL, corner=corner, clock_slew_ps=slew, data_slew_ps=slew,
                        load_ff=load, period_ps=QUALIFIED_CYCLE_PS)
        walking = 1 << (row % width)
        for name, neighbor, words in (
            ('adjacent-mixed', row ^ 1, checkerboards(contract)),
            ('bank-walking', row ^ (rows // 2), (walking, mask ^ walking)),
        ):
            # Pair both histories across all rows at the known delay escape
            # point. Also cover the SS late-settling point for rows 2 and 6
            # on 8x2, and the row 1 -> 5 differential departure on 8x4.
            extra = (name == 'bank-walking' and (
                (width == 2 and row == 2 and (slew, load) == (160, 4))
                or (width == 4 and row == 1)))
            if diagnostic and (slew, load) != all_rows and not extra:
                continue
            for before in words:
                after = mask ^ before
                for data in (before, after):
                    yield ScreeningCase(name, Stimulus(point, row, neighbor, before, after, data))


def screen_deck(contract, plan, aliases, *, independent=False):
    roles = ports_by_role(contract)
    rows, bits = contract.data['words'], contract.data['bits_per_word']
    internal = core_probes(aliases, rows, bits)
    address = contract.port_bits[roles['word_address']['name']][0]
    pins = (*observed_pins(contract, plan), address)
    if independent:
        deck = sweep.independent_deck(contract, plan)
        ground = roles['primary_ground']['name']
        nodes = {pin: '0' if pin == ground else f'node{i}' for i, pin in enumerate(contract.terminals)}
        instance = 'xm'
    else:
        deck = spice_deck(contract, plan, model_file=MODEL_FILES[plan.point.corner])
        nodes, instance = _spice_nodes(contract), 'xmacro'
    vectors = {pin: f'v({nodes[pin]})' for pin in pins}
    for bit in range(bits):
        names = [f'sense{bit}', f'bl_sense{bit}', f'blb_sense{bit}']
        for row in (plan.address, plan.neighbor):
            names += [f'bl{row}{bit}', f'blb{row}{bit}', f'wl{row}{bit}q']
        vectors.update({name: internal[name].replace('xdut.', instance+'.') for name in names})
    # Some physically coincident taps share a vector. Write each column once.
    signals = ' '.join(dict.fromkeys(vectors.values()))
    if independent:
        # Preserve the independent sources and inspect their full waveform,
        # including a missing crossing that would cause a .meas failure.
        header = '\n'.join(line for line in deck.splitlines()
                           if not line.startswith(('.save ', '.meas ', '.end')))
    else:
        header = deck.split('.control\n', 1)[0]
    controls = ['.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
                f'save {signals}', 'run', f'wrdata waveform.dat {signals}', 'quit', '.endc', '.end', '']
    return '\n'.join([header.rstrip(), *controls]), vectors


def read_screen_wave(target, plan, vectors):
    wave = sweep.wave_columns(target/'waveform.dat', list(dict.fromkeys(vectors.values())))
    if abs(wave.times[-1] - plan.end_ps) > TIME_TOLERANCE_PS:
        raise ValueError('Incomplete screen transient')
    voltage = corner_conditions(plan.point.corner)[0]
    return Waveform(wave.times, {pin: [v/voltage for v in wave.signals[vector]]
                                 for pin, vector in vectors.items()})


def observe_read(wave, pin, bit, start, end, *, transition):
    """Measure settling separately from the 50% timing, through the next edge."""
    opening = start + READBACK_OPEN_PS
    rail = SETTLED_HIGH if bit else SETTLED_LOW
    low, high = wave.bounds(pin, opening, end)
    margin = low - rail if bit else rail - high
    data = dict(expected_bit=bit, readback_vdd=[low, high], rail_margin_vdd=margin,
                delay_ps=None, transition_ps=None, settle_ps=None, errors=[])
    if margin < 0:
        data['errors'].append(f'{pin}: escaped the {READBACK_OPEN_PS:g} ps read window')
    if transition:
        for level, name in ((.5, 'delay_ps'), (rail, 'settle_ps')):
            try:
                data[name] = wave.crossing(pin, level, bool(bit), start, end) - start
            except ValueError as exc:
                data['errors'].append(str(exc))
        try:
            _, data['transition_ps'] = wave.edge(pin, bool(bit), start, end)
        except ValueError as exc:
            data['errors'].append(str(exc))
        if data['settle_ps'] is not None and data['settle_ps'] > READBACK_OPEN_PS:
            data['errors'].append(f'{pin}: rail crossing exceeded {READBACK_OPEN_PS:g} ps')
    return data


def late_read_control():
    """Deliberately move a valid rising edge's final approach past the deadline."""
    start = 100.
    axis = [0., start, start + 590, start + 650, start + 680,
            start + 710, start + QUALIFIED_CYCLE_PS]
    wave = Waveform(axis, {'DOUT[0]': [0., 0., .2, .5, .8, .92, 1.]})
    lane = observe_read(wave, 'DOUT[0]', 1, start, axis[-1], transition=True)
    if not (lane['delay_ps'] == 650 and lane['settle_ps'] > READBACK_OPEN_PS
            and any('escaped the 700 ps read window' in error for error in lane['errors'])):
        raise AssertionError('A valid half-rail crossing concealed a late readback')
    return lane


def differential(wave, bit, lane, row, start, end, voltage):
    times, values = zip(*wave.window(f'wl{row}{lane}q', start, end), strict=True)
    wl = edge_time(times, values, .2, True)
    release = edge_time(times, values, .2, False)
    times, values = zip(*wave.window(f'sense{lane}', start, end), strict=True)
    sense = edge_time(times, values, .2, True)
    if None in (wl, sense, release) or not wl < sense < release:
        raise ValueError('Sense enable outside the selected wordline')
    sign = (2*bit - 1) * voltage
    delta = {}
    for label, tap in (('sense', f'_sense{lane}'), ('selected', f'{row}{lane}')):
        bl, blb = (interpolate(wave.times, wave.signals[f'{stem}{tap}'], sense)
                   for stem in ('bl', 'blb'))
        delta[label] = sign * (bl - blb)
    return dict(sense_enable_ps=sense-start, wordline_on_ps=wl-start, signed_delta_v=delta)


def observe_screen(contract, plan, wave):
    period = plan.point.period_ps
    clock, *pins = observed_pins(contract, plan)
    edges = []
    for cycle in range(3, 7):
        edge, slew = wave.edge(clock, True, (cycle-.25)*period, (cycle+.25)*period)
        if (abs(edge - cycle*period) > TIME_TOLERANCE_PS
                or abs(slew - plan.point.clock_slew_ps) > TIME_TOLERANCE_PS):
            raise ValueError('Screen clock midpoint or slew differs from its schedule')
        edges.append(edge)
    pre, write, target, neighbor = edges
    voltage = corner_conditions(plan.point.corner)[0]
    outcomes = {}
    stop = plan.end_ps - TIME_TOLERANCE_PS
    for phase, start, end, row, word in (
        ('pre_read', pre, write, plan.address, plan.before),
        ('target', target, neighbor, plan.address, plan.after),
        ('neighbor', neighbor, stop, plan.neighbor, plan.neighbor_data),
    ):
        transition = read_has_transition(plan.before, plan.neighbor_data, phase)
        lanes = {}
        for lane, (pin, bit) in enumerate(word_bits(pins, word).items()):
            verdict = observe_read(wave, pin, bit, start, end, transition=transition)
            try:
                verdict['differential'] = differential(wave, bit, lane, row, start, end, voltage)
                if min(verdict['differential']['signed_delta_v'].values()) < LIMITS_V['read_delta']:
                    verdict['errors'].append(f'{pin}: signed bitline differential below 50 mV')
            except ValueError as exc:
                verdict['errors'].append(str(exc))
            lanes[pin] = verdict
        outcomes[phase] = dict(row=row, lanes=lanes)
    held = {pin: wave.bounds(pin, pre + READBACK_OPEN_PS, target) for pin in pins}
    hold_errors = [f'{pin}: output escaped readback during the write'
                   for pin, bit in word_bits(pins, plan.before).items()
                   if (held[pin][0] < SETTLED_HIGH if bit else held[pin][1] > SETTLED_LOW)]
    address_pins = contract.port_bits[ports_by_role(contract)['word_address']['name']]
    address = address_pins[0]
    a2_crossing = None
    if (plan.address ^ plan.neighbor) == contract.data['words']//2:
        level = word_bits(address_pins, plan.neighbor)[address]
        a2_crossing = wave.crossing(address, .5, bool(level), target, neighbor)
        if abs(a2_crossing - (neighbor - period/4)) > TIME_TOLERANCE_PS:
            raise ValueError('Bank-select transition differs from its schedule')
    return dict(phases=outcomes, write_hold_vdd=held, errors=hold_errors,
                bank_select_crossing_ps=a2_crossing)


def read_has_transition(before, neighbor_data, phase):
    # The write complements every bit. History 1 leaves the output word
    # unchanged on the second read, but still exercises the sense path.
    return phase == 'target' or (phase == 'neighbor' and neighbor_data == before)


def screen_trial(work, contract, inputs, aliases, case, *, independent=False):
    directory = work/case.label
    directory.mkdir()
    plan = case.plan
    if independent:
        plan = replace(plan, point=replace(plan.point, max_step_ps=.1))
    deck, vectors = screen_deck(contract, plan, aliases, independent=independent)
    corner = plan.point.corner
    inp = inputs[corner]
    for name, data in ((MODEL_FILES[corner], inp.model), ('circuit.cdl', inp.circuit)):
        (directory/name).write_bytes(data)
    (directory/'bench.cir').write_text(deck, encoding='ascii')
    key = piece_key(contract, plan, inp, deck)
    result = dict(label=case.label, history=case.history, stimulus=asdict(plan), key=key)
    try:
        timeout = sweep.REPLAY_TIMEOUT_S if independent else NGSPICE_TIMEOUT_S
        sweep.ngspice(directory, 'bench.cir', timeout=timeout, omp_thread_limit=1)
        if 'Using KLU as Direct Linear Solver' not in (directory/'spice.log').read_text():
            raise ValueError('Screen transient did not select KLU')
        wave = read_screen_wave(directory, plan, vectors)
        result.update(observe_screen(contract, plan, wave))
        result['waveform_sha256'] = sweep.digest((directory/'waveform.dat').read_bytes())
    except (ValueError, OSError, RuntimeError, AssertionError) as exc:
        result['refusal'] = sweep.refusal_error(exc)
    write_json(directory/'screen.json', result)
    return result


def validate_screen(contract, records, *, diagnostic=False):
    """Require all expected experiments and lane windows before using extrema."""
    expected = {case.label: case for case in screening_cases(contract, diagnostic=diagnostic)}
    labels = [record['label'] for record in records]
    errors = []
    if len(labels) != len(set(labels)) or set(labels) != expected.keys():
        errors.append('Incomplete or duplicate row, corner, grid or history coverage')
    pins = set(contract.port_bits[ports_by_role(contract)['read_data']['name']])
    for record in records:
        label = record['label']
        if label not in expected:
            continue
        case = expected[label]
        plan = case.plan
        if record['stimulus'] != asdict(plan) or record['history'] != case.history:
            errors.append(f'{label}: screen stimulus differs from the 800 ps / 4 fF envelope')
        if 'refusal' in record:
            errors.append(f'{label}: refused: {record["refusal"]}')
            continue
        phases = record.get('phases', {})
        if (set(phases) != {'pre_read', 'target', 'neighbor'} or
                any(set(phase['lanes']) != pins for phase in phases.values()) or
                set(record.get('write_hold_vdd', {})) != pins):
            errors.append(f'{label}: incomplete row/lane readback coverage')
            continue
        if case.history == 'bank-walking':
            bank = record.get('bank_select_crossing_ps')
            if bank is None or not abs(bank - 5.75 * QUALIFIED_CYCLE_PS) <= TIME_TOLERANCE_PS:
                errors.append(f'{label}: missing measured A[2] transition')
        errors.extend(f'{label}: {error}' for error in record['errors'])
        for name, phase in phases.items():
            row = plan.neighbor if name == 'neighbor' else plan.address
            word = {'pre_read': plan.before, 'target': plan.after, 'neighbor': plan.neighbor_data}[name]
            if phase['row'] != row:
                errors.append(f'{label} {name}: readback row differs from stimulus')
            transition = read_has_transition(plan.before, plan.neighbor_data, name)
            for pin, bit in word_bits(contract.port_bits['DOUT'], word).items():
                lane = phase['lanes'][pin]
                if lane['expected_bit'] != bit:
                    errors.append(f'{label} {name} {pin}: readback bit differs from stimulus')
                errors.extend(f'{label} {name}: {error}' for error in lane['errors'])
                low, high = lane['readback_vdd']
                delta = lane.get('differential', {}).get('signed_delta_v', {})
                if not (math.isfinite(low) and math.isfinite(high) and low <= high
                        and (low >= SETTLED_HIGH if bit else high <= SETTLED_LOW)):
                    errors.append(f'{label} {name} {pin}: rail bounds escaped the read window')
                if (delta.keys() != {'sense', 'selected'} or
                        not all(math.isfinite(value) and value >= LIMITS_V['read_delta'] for value in delta.values())):
                    errors.append(f'{label} {name} {pin}: missing or insufficient signed differential')
                timing = [lane.get(quantity) for quantity in ('delay_ps', 'settle_ps', 'transition_ps')]
                if transition:
                    if any(value is None or not 0 < value <= READBACK_OPEN_PS for value in timing):
                        errors.append(f'{label} {name} {pin}: timing escaped the read window')
                elif any(value is not None for value in timing):
                    errors.append(f'{label} {name} {pin}: unexpected timing on a read without a measured transition')
        for pin, bit in word_bits(contract.port_bits['DOUT'], plan.before).items():
            low, high = record['write_hold_vdd'][pin]
            if not (math.isfinite(low) and math.isfinite(high) and low <= high
                    and (low >= SETTLED_HIGH if bit else high <= SETTLED_LOW)):
                errors.append(f'{label} {pin}: rail bounds escaped during the write')
    return errors


def screen_extrema(contract, records):
    extrema = defaultdict(dict)
    populations = defaultdict(list)
    earliest = latest = far_ss = None
    for record in records:
        point = record['stimulus']['point']
        for phase, data in record.get('phases', {}).items():
            for pin, lane in data['lanes'].items():
                sample = dict(label=record['label'], row=data['row'], phase=phase, pin=pin,
                              history=record['history'], source_row=record['stimulus']['address'],
                              data_history=int(record['stimulus']['neighbor_data'] != record['stimulus']['before']),
                              before=record['stimulus']['before'], expected_bit=lane['expected_bit'],
                              corner=point['corner'], slew_ps=point['clock_slew_ps'], load_ff=point['load_ff'])
                delta = min(lane.get('differential', {}).get('signed_delta_v', {}).values(), default=None)
                for quantity, value in (
                    ('delay_ps', lane['delay_ps']), ('transition_ps', lane['transition_ps']),
                    ('settle_ps', lane['settle_ps']), ('min_differential_v', delta),
                ):
                    if value is not None:
                        key = (sample['corner'], sample['slew_ps'], sample['load_ff'], pin,
                               lane['expected_bit'], quantity)
                        populations[key].append(dict(sample, value=value))
                for quantity, largest, value in (
                    ('min_delay', False, lane['delay_ps']), ('max_delay', True, lane['delay_ps']),
                    ('min_transition', False, lane['transition_ps']),
                    ('max_transition', True, lane['transition_ps']),
                    ('max_settle', True, lane['settle_ps']),
                    ('min_readback_margin', False, lane['rail_margin_vdd']),
                    ('min_differential', False, delta),
                ):
                    if value is None:
                        continue
                    group = extrema[pin]
                    if quantity not in group or (value > group[quantity]['value'] if largest
                                                 else value < group[quantity]['value']):
                        group[quantity] = dict(sample, value=value)
                    if quantity == 'max_settle':
                        if latest is None or value > latest['value']:
                            latest = dict(sample, value=value)
                        if (point['corner'], point['clock_slew_ps'], point['load_ff'], data['row']) == (
                                'ss', sweep.GRID.slews_ps[-1], 4, 7) and (
                                far_ss is None or value > far_ss['value']):
                            far_ss = dict(sample, value=value)
                    elif quantity == 'min_delay' and (earliest is None or value < earliest['value']):
                        earliest = dict(sample, value=value)
    escapes, uncompared = two_row_escapes(contract, populations)
    delays = [dict({key: value for key, value in row.items() if key not in ('quantity', 'endpoint', 'distance')},
                   endpoint_delay_ps=row['endpoint']['value'], distance_ps=row['distance'])
              for row in escapes if row['quantity'] == 'delay_ps']
    return dict(per_lane=dict(extrema), earliest_delay=earliest, latest_settling=latest,
                far_ss_160ps_4ff=far_ss, two_row_delay_escapes=delays, two_row_escapes=escapes,
                uncompared_groups=uncompared)


def two_row_escapes(contract, populations):
    """Compare each lane and polarity against its characterized reads."""
    directions = {
        'delay_ps': (('early', min, -1), ('late', max, 1)),
        'transition_ps': (('fast', min, -1), ('slow', max, 1)),
        'settle_ps': (('late', max, 1),),
        'min_differential_v': (('low', min, -1),),
    }
    ends = sweep.end_rows(contract)
    adjacent = ('adjacent-mixed',)
    endpoints = set(product(ends, adjacent, ('target',), (0,)))
    rows = range(contract.data['words'])
    paths = (*adjacent, 'bank-walking')
    read_phases = ('target', 'neighbor')
    all_phases = ('pre_read', *read_phases)
    timing_reads = set(product(rows, paths, read_phases, (0,)))
    timing_reads.update(product(ends, adjacent, ('target',), (1,)))
    differential_reads = set(product(rows, paths, all_phases, (0,)))
    differential_reads.update(product(ends, adjacent, all_phases, (1,)))
    escapes, uncompared = [], []
    for group, samples in populations.items():
        quantity = group[-1]
        if contract.data['version'] == 1:
            required = endpoints
        else:
            required = differential_reads if quantity == 'min_differential_v' else timing_reads
        # Both read phases belong to the case at the source row.
        observed = {(sample['source_row'], sample['history'], sample['phase'], sample['data_history']): sample
                    for sample in samples}
        if not required <= observed.keys():
            uncompared.append(group)
            continue
        reference = [sample for key, sample in observed.items() if key in required]
        for edge, select, sign in directions[quantity]:
            measured = select(samples, key=lambda row: row['value'])
            limit = select(reference, key=lambda row: row['value'])
            if (distance := sign*(measured['value'] - limit['value'])) > 0:
                escapes.append(dict(measured, quantity=quantity, edge=edge, endpoint=limit, distance=distance))
    return escapes, sorted(uncompared)


def fine_cases(records, extrema):
    labels = {row['label'] for row in (extrema['earliest_delay'], extrema['latest_settling'],
                                      extrema['far_ss_160ps_4ff']) if row}
    bounding = {}
    for escape in extrema['two_row_escapes']:
        quantity = escape['quantity']
        if quantity not in bounding or escape['distance'] > bounding[quantity]['distance']:
            bounding[quantity] = escape
    labels.update(row['label'] for row in bounding.values())
    # Recheck the first electrical escape too if its delayed crossing is missing.
    escaping = next((r for r in records if r.get('errors') or any(
        lane['errors'] for phase in r.get('phases', {}).values() for lane in phase['lanes'].values())), None)
    if escaping:
        labels.add(escaping['label'])
    return labels


def compare_fine(primary, fine, escapes=()):
    if 'refusal' in fine:
        return [fine['refusal']]
    if 'refusal' in primary:
        return [f'Primary trial refused: {primary["refusal"]}']
    errors = []
    for phase, window in primary['phases'].items():
        for pin, values in window['lanes'].items():
            replay = fine['phases'][phase]['lanes'][pin]
            if bool(values['errors']) != bool(replay['errors']):
                errors.append(f'{phase} {pin}: fine-step electrical verdict differs')
            for name in ('delay_ps', 'settle_ps', 'transition_ps'):
                reference, actual = values[name], replay[name]
                if ((reference is None) != (actual is None) or
                        reference is not None and abs(reference - actual) >= .5):
                    errors.append(f'{phase} {pin}: fine-step {name} differs by 0.5 ps or more')
    for escape in escapes:
        if escape['quantity'] != 'min_differential_v':
            continue
        phase, pin = escape['phase'], escape['pin']
        lane = fine['phases'][phase]['lanes'][pin]
        actual = min(lane.get('differential', {}).get('signed_delta_v', {}).values(), default=None)
        endpoint = escape['endpoint']['value']
        if actual is None or (actual < endpoint) != (escape['value'] < endpoint):
            errors.append(f'{phase} {pin}: fine-step signed differential disagrees with the two-row bound')
    if bool(primary['errors']) != bool(fine['errors']):
        errors.append('Fine-step write-hold verdict differs')
    return errors


def run_screen(work, contract, inputs, aliases, *, diagnostic=False):
    work.mkdir()
    negative = late_read_control()
    cases = tuple(screening_cases(contract, diagnostic=diagnostic))

    def run(case):
        return screen_trial(work, contract, inputs, aliases, case)

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        records = []
        for record in pool.map(run, cases):
            records.append(record)
            if len(records) % 16 == 0 or len(records) == len(cases):
                print(f'{contract.data["master"]}: {len(records)}/{len(cases)} screen trials complete', flush=True)
    errors = validate_screen(contract, records, diagnostic=diagnostic)
    extrema = screen_extrema(contract, records)
    if not diagnostic and extrema['uncompared_groups']:
        raise ValueError('Incomplete characterized read reference')
    fine_reports = []
    escapes = extrema['two_row_escapes']
    escapes_by_label = defaultdict(list)
    for escape in escapes:
        escapes_by_label[escape['label']].append(escape)
    histories = {}
    for history in (0, 1):
        subset = [row for case, row in zip(cases, records, strict=True) if case.data_history == history]
        observed = screen_extrema(contract, subset)
        histories[str(history)] = dict(cases=len(subset), per_lane=observed['per_lane'],
                                       earliest_delay=observed['earliest_delay'],
                                       latest_settling=observed['latest_settling'])
    labels = fine_cases(records, extrema)
    if diagnostic:
        for report in histories.values():
            minima = [lane['min_differential'] for lane in report['per_lane'].values()
                      if 'min_differential' in lane]
            if minima:
                labels.add(min(minima, key=lambda row: row['value'])['label'])
    # Use the same fine-step stimulus pair even when only one history set
    # the bound. History 1 requires a rail and differential measurement.
    paired_labels = {label.removesuffix('-h1') for label in labels}
    labels = {case.label for case in cases if case.label.removesuffix('-h1') in paired_labels}
    if labels:
        fine = work/'fine'
        fine.mkdir()
        selected = [(case, primary) for case, primary in zip(cases, records, strict=True)
                    if case.label in labels]
        replay = partial(screen_trial, fine, contract, inputs, aliases, independent=True)
        with ThreadPoolExecutor(max_workers=job_budget()) as pool:
            results = pool.map(replay, (case for case, _ in selected))
            for (case, primary), result in zip(selected, results, strict=True):
                differences = compare_fine(primary, result, escapes_by_label[case.label])
                errors.extend(f'{case.label} fine-step: {error}' for error in differences)
                fine_reports.append(dict(result, differences=differences))
    receipts = [sweep.read_json(path) for path in work.rglob('resources.json')]
    result = dict(cases=len(records), refused_cases=sum('refusal' in row for row in records),
                  fine_refused_cases=sum('refusal' in row for row in fine_reports),
                  launches=len(receipts), transient_seconds=sum(row['wall_s'] for row in receipts),
                  peak_rss_kib=max((row['peak_rss_kib'] for row in receipts), default=0),
                  errors=errors, extrema=extrema, fine_step=fine_reports, history_comparison=histories,
                  late_read_control=dict(negative, source='synthetic control'),
                  targeted_history_diagnostic=diagnostic,
                  operating_envelope_open=bool(errors), two_row_envelope_open=bool(errors or escapes))
    write_json(work/'screening.json', result)
    return result
