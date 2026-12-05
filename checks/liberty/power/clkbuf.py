# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify candidate SRAM clock-driver power with separate waveform measurements."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from itertools import product
import json
import math
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget
from checks.digital.power import fixture, sta
from checks.digital.tools.check import clean
from checks.liberty.oracle import Oracle, checked_netlist, integral, interpolate
from checks.liberty.power import controls, replay
from generators.digital.liberty.characterize.identity import json_bytes, lock, write
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import MODELS, digest
from generators.digital.power import bench
from generators.digital.power.inventory import events
from generators.digital.power.liberty import clkbuf, tables
from generators.digital.power.method import (
    FIXTURE, REPLAY, SETTLE_DRIFT_V_FRACTION, SETTLE_V_FRACTION, agreement,
)
from generators.digital.stdcells.generate import build, cdl

MASTER = clkbuf.MASTER
INSTANCE = 'driver'
LOADS_FF = (4, 25)
SLEW_PS = 20
# Allow the supply current to settle at SS with a 25 fF load.
PERIOD_PS = 4800
CYCLES = 4
DURATION_PS = CYCLES*PERIOD_PS
TRACE = ('a', 'y', f'{INSTANCE}/A', f'{INSTANCE}/Y')


def metered(folder, binary, corner, load_ff):
    """Integrate repeated cycles with a separate deck and input/output waveforms."""
    folder.mkdir(parents=True, exist_ok=True)
    voltage, temperature, _ = CORNERS[corner]
    model = MODELS[int(corner != 'tt')]
    (folder/model).write_bytes((ROOT/'models/lib'/model).read_bytes())
    (folder/f'{MASTER}.cdl').write_text(checked_netlist(cdl(build(MASTER))))
    oracle = Oracle(folder, binary, voltage, temperature, model, corner)
    origin = PERIOD_PS
    end = origin+DURATION_PS
    edges = [(cycle*PERIOD_PS+phase, bit) for cycle in range(CYCLES+1)
             for phase, bit in ((PERIOD_PS//4, 1), (3*PERIOD_PS//4, 0))]
    half_ramp = SLEW_PS/1.2
    ramps = [(time+offset, level) for time, bit in edges
             for offset, level in ((-half_ramp, 1-bit), (half_ramp, bit))]
    source = oracle.pwl([(0, 0), *ramps])
    samples = oracle.capture(MASTER, ('A',), 'Y', {'A': source}, load_ff, 'A', 'cycle',
                             stop=(end+100)*1e-12, step_ps=.5)
    transitions = {}
    for column, pin in ((1, 'a'), (2, 'y')):
        # Retain the measured threshold times, including output delay and duty.
        window = [(origin*1e-12, interpolate(samples, column, origin*1e-12)),
                  *((row[0], row[column]) for row in samples if origin*1e-12 < row[0] < end*1e-12),
                  (end*1e-12, interpolate(samples, column, end*1e-12))]
        changes = [(0, int(window[0][1] >= voltage/2))]
        for (t0, v0), (t1, v1) in zip(window, window[1:]):
            if (v0 >= voltage/2) != (v1 >= voltage/2):
                time = t0+(t1-t0)*(voltage/2-v0)/(v1-v0)
                changes.append((round(time*1e12-origin), int(v1 >= voltage/2)))
        if (changes[0] != (0, 0) or changes[-1][0] >= DURATION_PS
                or len(changes) != 2*CYCLES+1 or changes[-1][1] != 0):
            raise ValueError(f'{corner}/{load_ff} fF: invalid metered transitions on {pin}')
        transitions[pin] = changes
    expected = [(0, 0), *((time-origin, bit) for time, bit in edges[2:])]
    end_times = [*(time for time, _ in expected[2:]), DURATION_PS]
    output_edges = zip(expected[1:], transitions['y'][1:], end_times, strict=True)
    if transitions['a'] != expected or any(a_bit != y_bit or not a <= y < stop
                                           for (a, a_bit), (y, y_bit), stop in output_edges):
        raise ValueError(f'{corner}/{load_ff} fF: metered edges differ from the periodic stimulus')

    biases = {0: [], 1: []}
    swings = []
    for time, next_bit in edges[2:]:
        # Immediately before each ramp, sample the settled supply and capacitor.
        start, stop = (time-150)*1e-12, (time-50)*1e-12
        level = 1-next_bit
        start_v, stop_v = (interpolate(samples, 2, t) for t in (start, stop))
        if (abs(stop_v-level*voltage) > SETTLE_V_FRACTION*voltage
                or abs(stop_v-start_v) > SETTLE_DRIFT_V_FRACTION*voltage):
            raise ValueError(f'{corner}/{load_ff} fF: periodic output did not settle')
        biases[level].append((-voltage*integral(samples, 4, start, stop)/(stop-start), stop_v))
        if level:
            swings.append(stop_v-biases[0][-1][1])

    duration = DURATION_PS*1e-12
    activity = fixture.activity(transitions['a'], DURATION_PS)
    leakage_states = {bit: math.fsum(w for w, _ in rows)/len(rows) for bit, rows in biases.items()}
    leakage = (1-activity.duty)*leakage_states[0]+activity.duty*leakage_states[1]
    switching = voltage*load_ff*1e-15*math.fsum(swings)/duration
    total = -voltage*integral(samples, 4, origin*1e-12, end*1e-12)/duration
    return dict(watts=dict(internal=total-switching-leakage, switching=switching,
                          leakage=leakage, total=total),
                leakage_states_w=leakage_states, transitions=transitions,
                window_ps=[origin, end], deck_sha256=digest((folder/'cycle.cir').read_bytes()))


def vcd(transitions):
    lines = ['$timescale 1 ps $end', '$scope module tb $end', '$scope module dut $end',
             '$var wire 1 v0 a $end', '$var wire 1 v1 y $end',
             f'$scope module {INSTANCE} $end', '$var wire 1 v2 A $end', '$var wire 1 v3 Y $end',
             '$upscope $end', '$upscope $end', '$upscope $end', '$enddefinitions $end']
    values = defaultdict(list)
    for i, net in enumerate(('a', 'y', 'a', 'y')):
        for time, bit in transitions[net]:
            values[time].append(f'{bit}v{i}')
    for time, changes in sorted(values.items()):
        lines.extend((f'#{time}', *changes))
    return '\n'.join((*lines, f'#{DURATION_PS}', ''))


def opensta(folder, reader, liberty, load_ff, transitions):
    wave = vcd(transitions)
    source = f'module dut(input a, output y); {MASTER} {INSTANCE} (.A(a), .Y(y)); endmodule\n'
    script = '\n'.join((
        'read_liberty power.lib', 'read_verilog fixture.v', 'link_design dut',
        # OpenSTA requires a clock for read_vcd. The virtual clock leaves A's
        # activity to the measured trace.
        f'create_clock -name reference -period {PERIOD_PS/1000:g}',
        f'set_input_transition {SLEW_PS/1000:g} [get_ports a]',
        f'set_assigned_transition {SLEW_PS/1000:g} [get_pins {INSTANCE}/A]',
        f'set_load {load_ff/1000:g} [get_ports y]', f'read_vcd -scope {fixture.SCOPE} fixture.vcd',
        'report_units', 'puts ANNOTATIONS', 'report_activity_annotation -report_annotated',
        'puts END_ANNOTATIONS', 'puts INSTANCES',
        f'report_power -digits 12 -instances [get_cells {INSTANCE}]',
        'puts END_INSTANCES', 'puts DESIGN', 'report_power -digits 12', 'puts END_DESIGN', '',
    ))
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (('power.lib', liberty), ('fixture.v', source),
                       ('fixture.vcd', wave), ('run.tcl', script)):
        (folder/name).write_text(text)
    result = subprocess.run([str(reader), '-exit', 'run.tcl'], cwd=folder,
                            capture_output=True, text=True, timeout=60)
    log = result.stdout+result.stderr
    (folder/'sta.log').write_text(log)
    if not clean(result, allow_readline=True):
        raise ValueError(f'OpenSTA reported a diagnostic. See {folder}/sta.log')
    annotations = sta.check_annotations(log, TRACE)
    watts = sta.read_power(log, (INSTANCE,))[INSTANCE]
    return dict(opensta_w=watts, annotations=annotations, activity_sha256=digest(wave.encode()))


def compare(actual, expected, band, unit):
    difference = abs(actual-expected)
    return {f'actual_{unit}': actual, f'expected_{unit}': expected, f'absolute_error_{unit}': difference,
            'relative_error': difference/abs(expected) if expected else None,
            'passed': agreement(actual, expected, band)}


def compare_fixture(observed, reference):
    return {term: compare(observed[term], reference[term], FIXTURE[term], 'w')
            for term in sta.TERMS}


def compare_replays(samples, power):
    rows = []
    for sample in samples:
        group, _ = power[sample['corner'], sample['view']]
        x = group.slews_ps.index(sample['slew_ps'])
        y = group.loads_ff.index(sample['load_ff'])
        energy = group.values_j[sample['edge']][x][y]
        rows.append(dict(sample, **compare(energy, sample['metered']['internal_j'], REPLAY, 'j')))
    return rows


def independent_replays(work, binary, grid, jobs):
    spec = clkbuf.contract()
    points = ((grid.slews_ps[0], grid.loads_ff[0]), (grid.slews_ps[-1], grid.loads_ff[-1]))

    def observe(case):
        corner, (slew, load), event = case
        actual = replay.observe(work/corner/f'{slew:g}ps-{load:g}ff-{event.edge}',
                                binary, MASTER, spec, corner, event, slew, load)
        return [dict(corner=corner, view=view, slew_ps=slew, load_ff=load, edge=event.edge,
                     metered=actual) for view in clkbuf.VIEWS]

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return [row for pair in pool.map(observe, product(CORNERS, points, events(MASTER, spec)))
                for row in pair]


def negative_controls(work, reader, timing, views, power, reference, samples):
    def mutate(case, transform, targets=('min', 'max')):
        changed = dict(views)
        table, leakage = power['tt', 'min']
        cells = {MASTER: ((transform(table),), leakage)}
        for view in targets:
            changed['tt', view] = tables.overlay(timing.views['tt', view], cells, grid=timing.grid)
        folder = work/case
        clkbuf.write_views(folder, timing, changed)
        return folder

    def scale(table):
        return controls.map_values(table, lambda edge, x, y, value: value*1000)

    scaled = mutate('scale', scale)
    changed, _ = clkbuf.read_views(scaled, timing)
    measured = opensta(scaled/'sta', reader, changed['tt', 'max'], LOADS_FF[-1],
                       reference['transitions'])
    comparisons = compare_fixture(measured['opensta_w'], reference['watts'])
    outcomes = [dict(name='internal_units_x1000', comparisons=comparisons,
                     detected=(not comparisons['internal']['passed']
                               and comparisons['switching']['passed'] and comparisons['leakage']['passed']))]

    def swap(table):
        rise, fall = table.values_j['rise'], table.values_j['fall']
        return replace(table, values_j=dict(rise=fall, fall=rise))

    swapped = mutate('swap', swap)
    _, changed_power = clkbuf.read_views(swapped, timing)
    rows = compare_replays([row for row in samples if row['corner'] == 'tt'], changed_power)
    failures = [row for row in rows if not row['passed']]
    outcomes.append(dict(name='swapped_rise_fall_replay', detected=bool(failures), failures=failures))

    corrupt = work/'corrupt'
    clkbuf.write_views(corrupt, timing, views)
    record_path = corrupt/clkbuf.RECORD
    record = json.loads(record_path.read_bytes())
    record['files'][clkbuf.filename('tt', 'max')]['timing_sha256'] = '0'*64
    write(record_path, json_bytes(record))
    outcomes.append(controls.rejects('corrupt_timing_parent_digest', 'timing-parent digest differs',
                                     lambda: clkbuf.read_views(corrupt, timing)))

    divergent = mutate('divergent', scale, targets=('max',))
    outcomes.append(controls.rejects('different_min_max_power', 'min and max carry different power payloads',
                                     lambda: clkbuf.read_views(divergent, timing)))
    return outcomes


def run(work, timing_path):
    binary, reader = bench.simulator(), sta.binary()
    spice_version = subprocess.check_output([str(binary), '--version'], text=True)
    sta_version = subprocess.check_output([str(reader), '-version'], text=True).strip()
    if 'ngspice-44.2' not in spice_version or sta_version != '3.1.0':
        raise ValueError('Expected pinned ngspice 44.2 and OpenSTA 3.1.0')
    timing = clkbuf.read_timing(timing_path)
    if not (timing.grid.loads_ff[0] <= min(LOADS_FF) < max(LOADS_FF) <= timing.grid.loads_ff[-1]
            and timing.grid.slews_ps[0] <= SLEW_PS <= timing.grid.slews_ps[-1]):
        raise ValueError('Periodic fixture is outside the qualified timing axes')
    jobs = job_budget()
    cells = clkbuf.characterize(work/'characterization', binary, timing, jobs)
    views, power = clkbuf.assemble(work/'views', timing, cells)
    print('Six power views assembled and bound to the qualified timing parents', flush=True)

    def meter(case):
        corner, load = case
        return case, metered(work/'meter'/corner/f'{load:g}ff', binary, corner, load)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        meters = dict(pool.map(meter, product(CORNERS, LOADS_FF)))
    rows = []
    for corner, view, load in product(CORNERS, clkbuf.VIEWS, LOADS_FF):
        reference = meters[corner, load]
        observed = opensta(work/'sta'/corner/view/f'{load:g}ff', reader, views[corner, view],
                           load, reference['transitions'])
        rows.append(dict(corner=corner, view=view, load_ff=load, slew_ps=SLEW_PS, period_ps=PERIOD_PS,
                         metered=reference, **observed,
                         comparisons=compare_fixture(observed['opensta_w'], reference['watts'])))
    write(work/'fixture-results.json', json_bytes(rows))

    samples = independent_replays(work/'replay', binary, timing.grid, jobs)
    replay_rows = compare_replays(samples, power)
    write(work/'replay-results.json', json_bytes(replay_rows))
    outcomes = negative_controls(work/'controls', reader, timing, views, power,
                                 meters['tt', LOADS_FF[-1]], samples)
    write(work/'controls.json', json_bytes(outcomes))

    errors = [f'{r["corner"]}/{r["view"]}/{r["load_ff"]} fF {term}' for r in rows
              for term, comparison in r['comparisons'].items() if not comparison['passed']]
    errors += [f'{r["corner"]}/{r["view"]}/{r["edge"]} at {r["slew_ps"]} ps/{r["load_ff"]} fF'
               for r in replay_rows if not r['passed']]
    errors += [r['name'] for r in outcomes if not r['detected']]
    if errors:
        raise ValueError('Power verification failed: '+', '.join(errors))
    return dict(status='pass', tool_versions=dict(ngspice='44.2', opensta=sta_version),
                grid=asdict(timing.grid),
                power_record_sha256=digest((work/'views'/clkbuf.RECORD).read_bytes()),
                leakage_w={c: dict(power[c, 'max'][1]) for c in CORNERS},
                fixtures=rows, replays=replay_rows, controls=outcomes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--timing', type=Path, default=ROOT/'build/clock-driver',
                        help='directory containing the qualified timing receipt and views')
    args = parser.parse_args()
    with lock(args.out/'.lock'):
        result = args.out/'result.json'
        result.unlink(missing_ok=True)
        if args.timing.resolve().is_relative_to(args.out.resolve()):
            parser.error('qualified timing must be outside the power output directory')
        write(result, json_bytes(run(args.out, args.timing)))
    print(f'{MASTER}: candidate power verification passed', flush=True)


if __name__ == '__main__':
    main()
