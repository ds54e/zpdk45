# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Per-master CLK capacitance, access measurements and deeper SRAM screening."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, job_budget, write_json
from checks.sram.core.check import electrical_work, extraction_inputs
from env.lock import load_lock
from examples.sram.bit.measure import load_samples
from generators.digital.liberty.bench import bisect_constraint
from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.klayout.manifest import executable
from generators.sram.contract import resolve_member
from generators.sram.timing.stimulus import (
    Constraint, QUALIFIED_CYCLE_PS, READBACK_OPEN_PS, SETTLED_HIGH, SETTLED_LOW,
    TIME_TOLERANCE_PS, Stimulus, Waveform, _ramp, _spice_nodes, capture_evidence,
    ports_by_role, spice_deck, validate_evidence, word_bits,
)


def clock_deck(contract, point, model):
    """Apply two idle clocks at the macro boundary and measure the second."""
    voltage, temperature, _ = corner_conditions(point.corner)
    nodes = _spice_nodes(contract)
    roles = ports_by_role(contract)
    clock = contract.data['sample']['pin']
    output = contract.port_bits[roles['read_data']['name']]
    period = point.period_ps
    stop = 3*period
    edges = ((period, 1), (1.5*period, 0), (2*period, 1), (2.5*period, 0))
    points = [(0, 0), *(pair for center, level in edges
                       for pair in _ramp(center, point.clock_slew_ps, level)), (stop, 0)]
    drive = ' '.join(f'{t:.15g}p {level*voltage:.15g}' for t, level in points)
    vectors = (f'v({nodes[clock]})', 'i(vclk)')
    probes = ' '.join(vectors)
    idle = {'CS': 1-roles['select']['active'], 'WE': 1-roles['write_enable']['active']}
    lines = [
        'ZPDK45 routed SRAM CLK pin charge', '.include "circuit.cdl"',
        f'.lib "{model}" {point.corner}', f'.temp {temperature}',
        f'Vsupply {nodes[roles["primary_power"]["name"]]} 0 {voltage:g}',
        f'Xmacro {" ".join(nodes.values())} {contract.data["master"]}',
        f'Vclk {nodes[clock]} 0 PWL({drive})',
    ]
    lines += [f'Vinput{i} {nodes[pin]} 0 {idle.get(pin, 0)}'
              for i, pin in enumerate(contract.terminals)
              if pin != clock and pin not in output and pin not in
              (roles['primary_power']['name'], roles['primary_ground']['name'])]
    lines += [f'Cload{i} {nodes[pin]} 0 {point.load_ff:g}f' for i, pin in enumerate(output)]
    lines += [
        '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15', f'save {probes}',
        f'tran {point.max_step_ps:g}p {stop:g}p 0 {point.max_step_ps:g}p',
        f'wrdata waveform.dat {probes}', 'quit', '.endc', '.end', '',
    ]
    return '\n'.join(lines), vectors, stop


def clock_charge(wave, point, voltage):
    period = point.period_ps
    rows = {}
    for edge, center in (('rise', 2*period), ('fall', 2.5*period)):
        rising = edge == 'rise'
        start, stop = center-period/4, center+period/4
        midpoint, slew = wave.edge('clock', rising, start, stop)
        assert abs(midpoint-center) <= TIME_TOLERANCE_PS, f'{edge}: CLK midpoint differs'
        assert abs(slew-point.clock_slew_ps) <= TIME_TOLERANCE_PS, f'{edge}: CLK slew differs'
        values = wave.window('clock', start, stop)
        delta_v = voltage*(values[-1][1]-values[0][1])
        assert abs(delta_v- (voltage if rising else -voltage)) <= 1e-6, f'{edge}: incomplete CLK step'
        samples = wave.window('current', start, stop)
        # Positive ngspice source current flows into the source. A·ps is pC.
        charge_fc = -1000*math.fsum((b-a)*(i+j)/2 for (a, i), (b, j) in zip(samples, samples[1:]))
        ff = charge_fc/delta_v
        assert math.isfinite(ff) and ff > 0, f'{edge}: nonpositive CLK capacitance'
        rows[edge] = dict(capacitance_ff=ff, signed_charge_fc=charge_fc, delta_v=delta_v,
                          measured_slew_ps=slew, integration_ps=[start, stop])
    return rows


def clock_maxima(clocks):
    maxima = {corner: {} for corner in CORNERS}
    edge_maxima = {}
    seen = set()
    for clock in clocks:
        for edge, trial in clock.get('edges', {}).items():
            value = dict(corner=clock['corner'], edge=edge, slew_ps=clock['requested_slew_ps'],
                         capacitance_ff=trial['capacitance_ff'], directory=clock['directory'])
            seen.add((value['corner'], value['slew_ps'], edge))
            for group in (maxima[clock['corner']], edge_maxima):
                if edge not in group or trial['capacitance_ff'] > group[edge]['capacitance_ff']:
                    group[edge] = value
    expected = set(product(CORNERS, GRIDS['pilot'].slews_ps, ('rise', 'fall')))
    largest = max(edge_maxima.values(), key=lambda row: row['capacitance_ff']) if seen == expected else None
    return maxima, edge_maxima, largest


def far_read_headroom(contract, plan, wave):
    """Report rail and timing headroom for each lane even when a read fails."""
    period = plan.point.period_ps
    clock = contract.data['sample']['pin']
    pins = contract.port_bits[ports_by_role(contract)['read_data']['name']]
    edges = {cycle: wave.edge(clock, True, (cycle-.25)*period,
                              min(wave.times[-1], (cycle+.25)*period))[0]
             for cycle in (3, 4, 5, 6, 7)}
    results, errors = {}, []
    for phase, cycle, word, following in (
        ('before_write', 3, plan.before, edges[4]),
        ('write_output_hold', 4, plan.before, edges[5]),
        ('far_read_after_write', 5, plan.after, edges[6]),
        ('neighbor_read', 6, plan.neighbor_data, edges[7]),
    ):
        start, end = edges[cycle]+READBACK_OPEN_PS, following
        if phase == 'write_output_hold':
            # Check the pre-read word through the complete write, including
            # the ramp of the next rising clock.
            start = edges[3]+READBACK_OPEN_PS
        lanes = {}
        for pin, bit in word_bits(pins, word).items():
            low, high = wave.bounds(pin, start, end)
            rail = SETTLED_HIGH if bit else SETTLED_LOW
            margin = low-rail if bit else rail-high
            row = dict(bit=bit, window_ps=[start, end], bounds_vdd=[low, high],
                       rail_headroom_vdd=margin)
            if margin < 0:
                errors.append(f'cycle {cycle} {phase} {pin}: expected {bit}, observed {low:g}..{high:g} VDD')
            if phase.startswith(('far_', 'neighbor_')):
                row.update(delay_ps=None, transition_ps=None, settle_ps=None, read_headroom_ps=None)
                try:
                    delay_at, slew = wave.edge(pin, bool(bit), edges[cycle], end)
                    settle = wave.crossing(pin, rail, bool(bit), edges[cycle], end)-edges[cycle]
                    row.update(delay_ps=delay_at-edges[cycle], transition_ps=slew, settle_ps=settle,
                               read_headroom_ps=READBACK_OPEN_PS-settle)
                except ValueError as exc:
                    errors.append(f'cycle {cycle} {phase} {exc}')
            lanes[pin] = row
        results[phase] = lanes
    return results, errors


def run(work, *, master, core_result=None, external_wire_ff=None):
    from checks.sram.pilot.check import FULL_SEARCH_PS, MODEL_FILES, NOMINAL, ngspice, native

    contract = resolve_member(master)
    core = work.with_name('core')
    core_result = core_result or core.with_suffix('.json')

    def read_json(path):
        return json.loads(path.read_bytes())

    extraction = read_json(core/'extraction.json')
    result_bytes = core_result.read_bytes()
    result = json.loads(result_bytes)
    measurements = result.get('measurements', {})
    if (result['name'] != electrical_work(master) or extraction['master'] != master
            or extraction['contract'] != contract.sha256
            or measurements.get('extraction_sha256') != sha256((core/'extraction.json').read_bytes()).hexdigest()
            or extraction['inputs'] != extraction_inputs()):
        raise ValueError('Stale extraction or routed-core result for this master')
    for name, digest in extraction['artifacts'].items():
        if sha256((core/name).read_bytes()).hexdigest() != digest:
            raise ValueError(f'Stale extracted artifact: {name}')
    circuit = (core/'loaded.spice').read_bytes()
    grid = GRIDS['pilot']
    ports = ports_by_role(contract)
    load = ports['read_data']['max_capacitance_ff']
    period = QUALIFIED_CYCLE_PS
    far = contract.data['words']-1
    width = contract.data['bits_per_word']
    mask = (1 << width)-1
    pattern = sum(1 << b for b in range(0, width, 2))
    model_data = {name: (ROOT/'models/lib'/name).read_bytes() for name in set(MODEL_FILES.values())}
    version_log = native('ngspice', ('--version',), work, 'ngspice-version.log').stdout
    version = next(row['version'] for row in load_lock() if row['name'] == 'ngspice')
    selected_version = re.search(r'ngspice-([\d.]+)', version_log)
    assert selected_version and selected_version[1] == version, 'Pilot requires the locked ngspice version'
    versions = {'ngspice': version}
    simulator_failures, errors = {}, []

    def attempt(label, point, deck, reader, stop_ps):
        target = work/label
        target.mkdir(exist_ok=True)
        model = MODEL_FILES[point.corner]
        (target/model).write_bytes(model_data[model])
        (target/'circuit.cdl').write_bytes(circuit)
        deck = deck.replace('\n.control\n', '\n.control\nset klu\n', 1)
        (target/'bench.cir').write_text(deck, encoding='ascii')
        (target/'waveform.dat').unlink(missing_ok=True)
        identities = dict(deck=sha256(deck.encode('ascii')).hexdigest(),
                          model=sha256(model_data[model]).hexdigest())
        try:
            log = ngspice(target, 'bench.cir')
            if 'Using KLU as Direct Linear Solver' not in log:
                raise RuntimeError('ngspice did not select KLU')
            wave = reader(target/'waveform.dat')
            if abs(wave.times[-1]-stop_ps) > TIME_TOLERANCE_PS:
                raise ValueError('Transient ended before the required observation window')
        except (AssertionError, RuntimeError, OSError, ValueError) as exc:
            return None, dict(directory=label, **identities, simulator_failure=str(exc))
        return wave, dict(directory=label, **identities,
                          waveform=sha256((target/'waveform.dat').read_bytes()).hexdigest())

    def clock_task(case):
        corner, slew = case
        point = replace(NOMINAL, corner=corner, clock_slew_ps=slew, load_ff=load, period_ps=period)
        deck, signals, stop = clock_deck(contract, point, MODEL_FILES[corner])
        voltage = CORNERS[corner][0]

        def read_clock(path):
            axis, data = load_samples(path, 'time', list(signals), 0, stop*1e-12)
            return Waveform((t*1e12 for t in axis), {
                'clock': [v/voltage for v in data[signals[0]]], 'current': data[signals[1]]})

        label = f'clock-{corner}-{slew:g}ps'
        wave, evidence = attempt(label, point, deck, read_clock, stop)
        record = dict(corner=corner, requested_slew_ps=slew, **evidence)
        if wave:
            try:
                record['edges'] = clock_charge(wave, point, voltage)
            except (AssertionError, ValueError) as exc:
                record['electrical_failure'] = str(exc)
            else:
                if corner == 'tt' and slew == grid.slews_ps[0]:
                    changed = Waveform(wave.times, {**wave.signals,
                                       'current': [-value for value in wave.signals['current']]})
                    try:
                        clock_charge(changed, point, voltage)
                    except AssertionError as exc:
                        assert str(exc) == 'rise: nonpositive CLK capacitance', str(exc)
                        record['negative_control'] = str(exc)
                    else:
                        raise AssertionError('Reversed CLK source current escaped charge check')
        return record

    def access_wave(plan, label, *, final_idle_rise=False):
        model = MODEL_FILES[plan.point.corner]
        deck = spice_deck(contract, plan, model_file=model, final_idle_rise=final_idle_rise)
        stop = plan.end_ps + (plan.point.period_ps/4 if final_idle_rise else 0)
        return attempt(label, plan.point, deck, lambda path: Waveform.read(path, contract, plan), stop)

    def read_task(case):
        corner, before, cycle_ps = case
        slow = grid.slews_ps[-1]
        point = replace(NOMINAL, corner=corner, clock_slew_ps=slow, data_slew_ps=slow,
                        load_ff=load, period_ps=cycle_ps)
        plan = Stimulus(point, far, far-1, before, mask^before, before)
        label = f'far-{corner}-{before}-{cycle_ps:g}ps'
        wave, record = access_wave(plan, label, final_idle_rise=True)
        record['stimulus'] = asdict(plan)
        if wave:
            try:
                record['lanes'], failures = far_read_headroom(contract, plan, wave)
            except ValueError as exc:
                record['electrical_failure'] = str(exc)
            else:
                if failures:
                    record['electrical_failure'] = '\n'.join(failures)
        return record

    def bracket_task(case):
        pin, kind, before_bit, cycle_ps = case
        # Use the slow legal clock and data ramps, SS and the far row. The
        # unconstrained bit supplies an independent readback sentinel.
        pins = contract.port_bits[ports['write_data']['name']]
        lane = 1 << tuple(reversed(pins)).index(pin)
        untouched = mask ^ lane
        sentinel = untouched & -untouched
        before = lane if before_bit else 0
        slow = grid.slews_ps[-1]
        point = replace(NOMINAL, corner='ss', clock_slew_ps=slow, data_slew_ps=slow,
                        load_ff=load, period_ps=cycle_ps)
        transition = 'rise' if before_bit == (kind == 'hold') else 'fall'
        label = f'{kind}-{pin.replace("[", "").replace("]", "")}-{transition}'
        trials = {}
        record = dict(directory=label, pin=pin, kind=kind, transition=transition,
                      point=asdict(point), far_row=far, trials=trials)

        def passes(offset):
            plan = Stimulus(point, far, far-1, before, before ^ lane, sentinel,
                            Constraint(kind, pin, offset))
            wave, trial = access_wave(plan, f'{label}-{offset:g}ps')
            trials[offset] = trial
            if wave is None:
                raise RuntimeError(trial['simulator_failure'])
            evidence = capture_evidence(contract, plan, wave)
            trial.update(evidence=evidence, passed=validate_evidence(contract, plan, evidence))
            return trial['passed']

        try:
            record['bounds'] = bisect_constraint(passes, *FULL_SEARCH_PS)
        except RuntimeError as exc:
            record['simulator_failure'] = str(exc)
        except ValueError as exc:
            record['electrical_failure'] = str(exc)
        else:
            available = cycle_ps/4 if kind == 'setup' else 3*cycle_ps/4
            record.update(unstressed_offset_ps=available,
                          input_headroom_ps=available-record['bounds']['pass_ps'])
        return record

    def collect(rows):
        for row in rows:
            label = row['directory']
            if 'simulator_failure' in row:
                simulator_failures[label] = row['simulator_failure']
            if 'electrical_failure' in row:
                errors.append(f'{label}: {row["electrical_failure"]}')
        return rows

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        clocks = collect(list(pool.map(clock_task, product(CORNERS, grid.slews_ps))))
        maxima, edge_maxima, largest = clock_maxima(clocks)
        clock = dict(master=master, contract_sha256=contract.sha256, core_status=result['status'],
                     core_result_sha256=sha256(result_bytes).hexdigest(),
                     extraction_sha256=measurements['extraction_sha256'],
                     slew_points_ps=grid.slews_ps, slew_thresholds_vdd=[.2, .8],
                     transient_solver='KLU',
                     macro_pin_only=True, idle=True, external_wire_allowance_ff=external_wire_ff,
                     corners={name: dict(vdd=conditions[0], temperature_c=conditions[1])
                              for name, conditions in CORNERS.items()},
                     output_load_ff=load, period_ps=period, samples=clocks,
                     maximum_by_corner_and_edge=maxima, maximum_by_edge=edge_maxima, maximum=largest,
                     driver_load_ff=None if largest is None or external_wire_ff is None
                     else largest['capacitance_ff']+external_wire_ff)
        write_json(work/'clock-input.json', clock)
        cycles = (period, NOMINAL.period_ps)
        reads = collect(list(pool.map(read_task, product(CORNERS, (pattern, mask ^ pattern), cycles))))
        bracket_cycle = next((cycle for cycle in cycles if all(
            'lanes' in row and 'electrical_failure' not in row for row in reads
            if row['stimulus']['point']['corner'] == 'ss' and row['stimulus']['point']['period_ps'] == cycle
        )), None)
        brackets = [] if bracket_cycle is None else collect(list(pool.map(bracket_task, product(
            contract.port_bits[ports['write_data']['name']], ('setup', 'hold'), (0, 1), (bracket_cycle,)))))

    if result['status'] != 'pass':
        errors.append('Routed-core qualification failed. CLK charge is available as a prototype measurement.')
    report = dict(master=master, contract_sha256=contract.sha256, core_status=result['status'],
                  extraction_sha256=measurements['extraction_sha256'], release_timing_authorized=False,
                  transient_solver='KLU', clock=clock,
                  far_row=far, settling_open_ps=READBACK_OPEN_PS, rail_thresholds_vdd=[.1, .9],
                  far_reads=reads, write_constraint_period_ps=bracket_cycle,
                  write_constraints=brackets, electrical_failures=errors,
                  simulator_failures=simulator_failures)
    write_json(work/'observations.json', report)
    counts = dict(clock_samples=sum(len(row.get('edges', {})) for row in clocks),
                  far_reads=len(reads), write_brackets=sum('bounds' in row for row in brackets),
                  electrical_failures=len(errors), simulator_failures=len(simulator_failures),
                  negative_controls=sum('negative_control' in row for row in clocks))
    if errors or simulator_failures:
        raise CheckFailure(errors+[f'Simulator failure {key}: {value}'
                                   for key, value in simulator_failures.items()],
                           counts, versions, measurements=report)
    return dict(counts=counts, measurements=report, tool_versions=versions)


def screening_handoff(work, contract, core, certificate):
    """Bind the screen and timed samples to the same passing routed core."""
    from generators.sram.timing import sweep

    raw = certificate.read_bytes()
    result = json.loads(raw)
    master = contract.data['master']
    extraction = (core/'extraction.json').read_bytes()
    receipt = json.loads(extraction)
    if (result.get('name') != electrical_work(master) or receipt['master'] != master
            or receipt['contract'] != contract.sha256
            or result['measurements'].get('extraction_sha256') != sha256(extraction).hexdigest()
            or receipt['inputs'] != extraction_inputs()):
        raise ValueError('Stale extraction or routed-core result for this master')
    for name, digest in receipt['artifacts'].items():
        if sha256((core/name).read_bytes()).hexdigest() != digest:
            raise ValueError(f'Stale extracted artifact: {name}')
    inputs = sweep.handoff(core, result, contract, work)
    return inputs, sweep.read_json(core/'port-nodes.json'), dict(
        core_result_sha256=sha256(raw).hexdigest(),
        extraction_sha256=sha256(extraction).hexdigest(),
        ngspice_sha256=sha256(Path(executable('ngspice')).read_bytes()).hexdigest())


def campaign(argv=None):
    """Run the deeper-master screen or timing samples on a qualified handoff."""
    import argparse
    import time

    from checks.sram.pilot.screen import run_screen, screening_cases

    parser = argparse.ArgumentParser(description=campaign.__doc__, allow_abbrev=False)
    parser.add_argument('--master', required=True, choices=('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4'))
    parser.add_argument('--core', required=True, type=Path)
    parser.add_argument('--core-result', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--stage', choices=('screen', 'timing', 'both'), default='both')
    parser.add_argument('--history-diagnostic', action='store_true',
                        help='Screen paired read histories at the known SS departure points')
    parser.add_argument('--tt-read-phase', choices=('stop', 'resume', 'collect'),
                        help='Run just one phase of the TT read timing shard')
    args = parser.parse_args(argv)
    if args.tt_read_phase and args.stage != 'timing':
        parser.error('--tt-read-phase requires --stage timing')
    if args.history_diagnostic and args.stage != 'screen':
        parser.error('--history-diagnostic requires --stage screen')
    out = args.out.resolve()
    if not out.is_relative_to(ROOT/'build'):
        parser.error('--out must be under build/')
    core = args.core.resolve()
    contract = resolve_member(args.master)
    next(screening_cases(contract))  # Check the selected contract and proposed envelope.
    out.mkdir(parents=True, exist_ok=True)
    inputs, aliases, receipt = screening_handoff(out, contract, core, args.core_result or core.with_suffix('.json'))
    stages = ('screen', 'timing') if args.stage == 'both' else (args.stage,)
    failed = False
    for stage in stages:
        start = time.monotonic()
        if stage == 'screen':
            report = run_screen(out/stage, contract, inputs, aliases, diagnostic=args.history_diagnostic)
            stage_failed = report['two_row_envelope_open']
        else:
            from checks.sram.pilot.feasibility import run_feasibility

            report = run_feasibility(out/stage, contract, inputs, receipt['ngspice_sha256'],
                                     tt_read_phase=args.tt_read_phase)
            stage_failed = report['refused_cases'] > 0
        failed |= stage_failed
        label = f'{stage}-{args.tt_read_phase}' if args.tt_read_phase else stage
        path = out/f'{label}-result.json'
        write_json(path, dict(master=args.master, handoff=receipt, **report,
                              wall_seconds=time.monotonic()-start))
        print(f'{args.master} {label}: {"open" if stage_failed else "complete"}. {path}', flush=True)
    return int(failed)


if __name__ == '__main__':
    sys.exit(campaign())
