# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select conditional propagation edges by topology or measured history gaps."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from itertools import product
import json
import math
import time

from .. import record, writer
from ..config import CORNERS, contracts
from ..prestate import bench
from ..prestate.topology import pre_states
from ..run import Simulator
from .config import CELL_SETS, GRIDS, HISTORY_PROBE_POINTS, HISTORY_REPORT_THRESHOLDS_PS, HISTORY_THRESHOLD_PS
from .identity import cell_inputs, common_inputs, json_bytes, lock, write


class HistorySimulator(Simulator):
    def __init__(self, *args):
        super().__init__(*args)
        self.dc_references = bench.DcReferences()


def edge_key(cell, arc, output_edge):
    """The Liberty group and table edge, independent of slew and load."""
    return cell, arc['source'], arc['when'], output_edge


def inventory(specs):
    groups = {}
    for cell, spec in specs.items():
        for arc in writer.arcs(spec):
            if arc['timing'] != 'combinational' or 'measurement' in arc:
                continue
            for edge in arc['edges']:
                rising = (edge == 'rise') == arc['positive']
                starts = pre_states(cell, arc, rising)
                if starts:
                    groups[edge_key(cell, arc, edge)] = arc, starts
    return groups


def dc_observation(simulator, cell, arc, rising, x, y, before):
    text = bench.logic_deck(cell, arc, rising, x, y, simulator.specs, simulator.corner, grid=simulator.grid)
    log = simulator.execute(text)
    timing = bench.dc_timing(log, rising == arc['positive'], simulator.voltage)
    return timing, simulator.dc_references.output_v(cell, before, log)


def observe(simulator, cell, arc, edge, x, y, starts):
    """Return DC and optional preconditioned timings, in ns, in witness order."""
    rising = (edge == 'rise') == arc['positive']
    readings = []
    for state in (None, *starts):
        try:
            if state is None:
                if starts:
                    timing, dc_output_v = dc_observation(simulator, cell, arc, rising, x, y, starts[0].history[-1])
                else:
                    text = bench.logic_deck(cell, arc, rising, x, y, simulator.specs,
                                            simulator.corner, grid=simulator.grid)
                    timing = simulator.timing(text, edge == 'rise')
            else:
                timing = bench.measure_conditioned(simulator.execute, cell, arc, rising, x, y,
                                                   simulator.specs, simulator.corner, simulator.grid, state,
                                                   dc_output_v)
        except ValueError as exc:
            start = 'DC start' if state is None else f'history {state.history}'
            raise ValueError(
                f"{simulator.corner}/{cell} {arc['source']} ({arc['when']}) {edge} "
                f"at {x} ps, {y} fF from {start}: {exc}"
            ) from exc
        reading = dict(start=asdict(state) if state is not None else None,
                       delay=timing['delay']*1e9, transition=timing['transition']*1e9)
        if state is not None:
            reading.update({name: timing[name] for name in (
                'dwell_ps', 'dc_output_v', 'launch_error_v', 'settling_retries')})
        readings.append(reading)
    return readings


def extremes(samples):
    """Choose extrema per quantity, keeping the witness that gave each value."""
    result = {view: {} for view in ('default', 'min', 'max')}
    for quantity in ('delay', 'transition'):
        def value(sample):
            return sample[quantity]

        for view, sample in zip(result, (samples[0], min(samples, key=value), max(samples, key=value))):
            result[view][quantity] = dict(value=value(sample), start=sample['start'])
    return result


def quantity_gap_ps(samples, quantity):
    dc = samples[0][quantity]
    return 1000 * max(abs(sample[quantity] - dc) for sample in samples)


def gap_ps(samples):
    return max(quantity_gap_ps(samples, quantity) for quantity in ('delay', 'transition'))


def settling_retry_count(samples):
    return sum(len(sample['settling_retries']) for sample in samples[1:])


def validate_samples(samples, starts):
    witnesses = json.loads(json_bytes([None, *(asdict(state) for state in starts)]))
    if ([sample['start'] for sample in samples] != witnesses
            or any(not math.isfinite(s['delay']) or not math.isfinite(s['transition'])
                   or s['transition'] <= 0 for s in samples)):
        raise ValueError('Invalid history sample')
    for sample in samples[1:]:
        retries = sample['settling_retries']
        dwell = bench.HISTORY_DWELL_PS + bench.HISTORY_DWELL_STEP_PS*len(retries)
        if (sample['dwell_ps'] != dwell or dwell > bench.HISTORY_MAX_DWELL_PS
                or not math.isfinite(sample['dc_output_v'])
                or not 0 <= sample['launch_error_v'] <= bench.LAUNCH_TOLERANCE_V
                or any(retry['dwell_ps'] != bench.HISTORY_DWELL_PS + i*bench.HISTORY_DWELL_STEP_PS
                       or not math.isfinite(retry['launch_error_v'])
                       or retry['launch_error_v'] <= bench.LAUNCH_TOLERANCE_V
                       for i, retry in enumerate(retries))):
            raise ValueError('Invalid history launch')


def probe_points(grid):
    axes = GRIDS[grid]
    if any(x not in axes.slews_ps or y not in axes.loads_ff for x, y in HISTORY_PROBE_POINTS):
        raise ValueError('The grid must contain every history probe point')
    return HISTORY_PROBE_POINTS


def selection(archive, threshold):
    if not math.isfinite(threshold) or threshold <= 0:
        raise ValueError('History threshold must be finite and positive')
    return [group['edge'] for group in archive if group['maximum_gap_ps'] > threshold]


def threshold_report(archive, grid, threshold):
    chosen = set(map(tuple, selection(archive, threshold)))
    axes = GRIDS[grid]
    gaps = [group['maximum_gap_ps'] for group in archive]
    return dict(threshold_ps=threshold, group_edges=len(chosen),
                cells=len({key[0] for key in chosen}),
                largest_below_ps=max((g for g in gaps if g < threshold), default=None),
                smallest_above_ps=min((g for g in gaps if g > threshold), default=None),
                at_threshold=gaps.count(threshold),
                added_runs=len(CORNERS)*len(axes.slews_ps)*len(axes.loads_ff)*sum(
                    group['additional_starts'] for group in archive if tuple(group['edge']) in chosen))


def measure_probes(directory, grid, binary, jobs, specs, groups, points):
    findings = {key: [] for key in groups}
    executions = 0
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for corner in CORNERS:
            started = time.monotonic()
            simulator = HistorySimulator(directory/corner, specs, corner, binary, GRIDS[grid])

            def one(case):
                key, (x, y) = case
                arc, starts = groups[key]
                samples = observe(simulator, key[0], arc, key[3], x, y, starts)
                return key, dict(corner=corner, slew_ps=x, load_ff=y, samples=samples, gap_ps=gap_ps(samples))

            for key, row in pool.map(one, ((key, p) for key in groups for p in points)):
                findings[key].append(row)
            executions += simulator.executions
            print(f'{corner}: {simulator.executions} history probe runs in '
                  f'{time.monotonic()-started:.3f} s', flush=True)
    return findings, executions


def probe_report(grid, inputs, groups, findings, threshold):
    points = probe_points(grid)
    point_order = {(c, *p): i for i, (c, p) in enumerate(product(CORNERS, points))}
    archive = [dict(edge=list(key), additional_starts=len(groups[key][1]),
                    points=sorted(rows, key=lambda row: point_order[row['corner'], row['slew_ps'], row['load_ff']]),
                    maximum_gap_ps=max(row['gap_ps'] for row in rows))
               for key, rows in findings.items()]
    planned = sum(len(row['samples']) for group in archive for row in group['points'])
    retries = sum(settling_retry_count(row['samples']) for group in archive for row in group['points'])
    report = selection_report('probed', inputs, archive, points=points, planned=planned, retries=retries)
    return with_threshold(report, grid, threshold)


def selection_report(mode, inputs, archive, *, points=(), planned=0, retries=0):
    return dict(schema=3, mode=mode, simulator='ngspice-44.2', inputs=inputs,
                probe_points=[list(p) for p in points], groups=archive,
                planned_runs=planned, native_runs=planned+retries, retry_count=retries)


def complete_report(inputs, groups):
    archive = [dict(edge=list(key), additional_starts=len(starts), points=[], maximum_gap_ps=None)
               for key, (_, starts) in groups.items()]
    return dict(selection_report('complete', inputs, archive),
                threshold_ps=None, selected=[row['edge'] for row in archive], thresholds=[])


def complete(path, grid, *, redo=False):
    """Write or reuse a selection of all history edges without a simulator."""
    with lock(path.with_suffix(path.suffix + '.lock')):
        if path.exists() and not redo:
            return load(path, grid, mode='complete')
        specs = contracts(CELL_SETS['final']) if grid == 'final' else contracts()
        inputs = dict(common=common_inputs(grid), cells=cell_inputs(specs))
        report = complete_report(inputs, inventory(specs))
        raw = json_bytes(report)
        write(path, raw)
        return report, record.digest(raw)


def with_threshold(report, grid, threshold):
    archive = report['groups']
    return dict(report, threshold_ps=threshold, selected=selection(archive, threshold),
                thresholds=[threshold_report(archive, grid, t) for t in
                            dict.fromkeys((*HISTORY_REPORT_THRESHOLDS_PS, threshold))])


def probe(path, grid, binary, jobs, *, threshold=HISTORY_THRESHOLD_PS, redo=False):
    """Write one probe file for the grid’s full history inventory."""
    points = probe_points(grid)
    if not math.isfinite(threshold) or threshold <= 0:
        raise ValueError('History threshold must be finite and positive')
    specs = contracts(CELL_SETS['final']) if grid == 'final' else contracts()
    inputs = dict(common=common_inputs(grid), cells=cell_inputs(specs))
    groups = inventory(specs)
    with lock(path.with_suffix(path.suffix + '.lock')):
        if path.exists() and not redo:
            stored, _ = load(path, grid, mode='probed')
            if stored['threshold_ps'] != threshold:
                raise ValueError(f'Stale selection {path.name} (use --redo)')
            return stored
        findings, executions = measure_probes(path.parent/'probe-runs', grid, binary, jobs, specs, groups, points)
        report = probe_report(grid, inputs, groups, findings, threshold)
        if report['native_runs'] != executions:
            raise ValueError('History probe plan and native run count differ')
        if inputs != dict(common=common_inputs(grid), cells=cell_inputs(specs)):
            raise ValueError('Inputs changed during history probes')
        write(path, json_bytes(report))
        return report


def validate_probe(data, grid, groups):
    archive = data['groups']
    points = probe_points(grid)
    if (data['probe_points'] != [list(p) for p in points]
            or len(archive) != len(groups) or {tuple(row['edge']) for row in archive} != groups.keys()
            or data['selected'] != selection(archive, data['threshold_ps'])):
        raise ValueError('Invalid history selection')
    expected_points = {(c, *p) for c in CORNERS for p in points}
    count = retries = 0
    for row in archive:
        starts = groups[tuple(row['edge'])][1]
        measurements = row['points']
        if (row['additional_starts'] != len(starts) or len(measurements) != len(expected_points)
                or {(p['corner'], p['slew_ps'], p['load_ff']) for p in measurements} != expected_points):
            raise ValueError('Incomplete history probe')
        for point in measurements:
            samples = point['samples']
            validate_samples(samples, starts)
            if point['gap_ps'] != gap_ps(samples):
                raise ValueError('Invalid history probe sample')
            count += len(samples)
            retries += settling_retry_count(samples)
        if row['maximum_gap_ps'] != max(point['gap_ps'] for point in measurements):
            raise ValueError('Invalid history probe gap')
    if (data['planned_runs'] != count or data['native_runs'] != count+retries
            or data['retry_count'] != retries):
        raise ValueError('Invalid history probe count')
    if data['thresholds'] != with_threshold(data, grid, data['threshold_ps'])['thresholds']:
        raise ValueError('Invalid history threshold report')


def load(path, grid, *, threshold=None, mode=None):
    raw = path.read_bytes()
    try:
        data = json.loads(raw)
        specs = contracts(CELL_SETS['final']) if grid == 'final' else contracts()
        inputs = dict(common=common_inputs(grid), cells=cell_inputs(specs))
        if (data['schema'] != 3 or data['simulator'] != 'ngspice-44.2' or data['inputs'] != inputs
                or data['mode'] not in ('complete', 'probed')):
            raise ValueError('Invalid selection inputs or mode')
        groups = inventory(specs)
        if data['mode'] == 'complete':
            if data != complete_report(inputs, groups):
                raise ValueError('Invalid complete selection')
        else:
            validate_probe(data, grid, groups)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        raise ValueError(f'Stale or incomplete selection {path.name} (use --redo when creating it)') from exc
    if mode is not None and data['mode'] != mode:
        raise ValueError(f'Selection {path.name} is {data["mode"]}. Expected {mode}. '
                         'Use --selection to name a selection or --redo when creating it.')
    if threshold is not None:
        if data['mode'] == 'complete':
            raise ValueError(f'Complete selection {path.name} takes no --threshold-ps')
        if data['threshold_ps'] != threshold:
            raise ValueError(f'Selection {path.name} holds {data["threshold_ps"]:g} ps, '
                             f'but --threshold-ps requests {threshold:g} ps')
    return data, record.digest(raw)
