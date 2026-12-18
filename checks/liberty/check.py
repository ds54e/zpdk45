#!/usr/bin/env python3
"""Verify the published predictive pre-layout timing libraries."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess

from checks.cells.verilog import check_liberty_truth
from checks.common import ROOT, CheckFailure, job_budget, main, write_json
from checks.liberty.oracle import Oracle, checked_netlist
from checks.liberty.validation import (
    mutation_plan, mutations, ordering, sensitizing_states, sequential_timing_groups, terminal_order,
)
from checks.liberty import history, sta
from generators.digital.liberty.parse import parse
from generators.digital.liberty import writer
from generators.digital.liberty.config import ALL_NAMES as SHIPPED_CELLS, CORNERS, PILOT_CELLS, contracts, corner_conditions
from generators.digital.library import PUBLISH, _read_inventory, read
from generators.digital.liberty import record
from generators.digital.stdcells.generate import ALL_NAMES, build, cdl

# Project comparison bounds: two percent for continuous quantities. Constraint
# midpoints have up to 0.75 ps combined quantization (1 ps versus 0.5 ps search).
# A 1 ps absolute bound covers that quantization without hiding a missing bracket.
RELATIVE_TOLERANCE = .02
CONSTRAINT_ABSOLUTE_NS = .001
# The largest shipped min/max spread for positive timing values is below 1.52.
MAX_HISTORY_VIEW_RATIO = 2.0
# Pin the verifier outside its own source so it can reproduce the original seal.
COMPATIBLE_RELEASE_SOURCE_SHA256 = '55e208be4fc1276d16c2c91f9738fe4bb5faeb1f39c462c8b636640554afcda5'


def kind(key):
    if key[4] in ('cell_rise', 'cell_fall'): return 'delay'
    if 'transition' in key[4]: return 'transition'
    if 'capacitance' in key[4]: return 'capacitance'
    if key[4] == 'leakage_power': return 'leakage'
    return key[3].split('_')[0]


def sample_keys(values):
    rng = random.Random(20020)
    selected = set()
    keys = sorted(values)
    # Cover every cell with a measured device, including both tie cells.
    for cell in sorted({k[0] for k in keys}):
        selected.add(rng.choice([k for k in keys if k[0] == cell and kind(k) == 'leakage']))
        delays = [k for k in keys if k[0] == cell and kind(k) == 'delay']
        if delays: selected.add(rng.choice(delays))
    for category in sorted({kind(k) for k in keys}):
        candidates = [k for k in keys if kind(k) == category]
        constraint = category in ('setup','hold','recovery','removal')
        if constraint:
            for name in sorted({k[0] for k in candidates}):
                selected.add(rng.choice([k for k in candidates if k[0] == name]))
        selected.update(rng.sample(candidates, min(4 if constraint else 12, len(candidates))))
    if len(selected) < 60: raise ValueError('Independent sample has fewer than 60 entries')
    return sorted(selected)


def expression_value(expression, state):
    names = set(re.findall(r'[A-Za-z_][A-Za-z_0-9]*', expression))
    if not names <= state.keys(): raise ValueError('Unbound Liberty function')
    expression = re.sub(r'[A-Za-z_][A-Za-z_0-9]*', lambda m: str(state[m[0]]), expression)
    if re.search(r'[^01!&|()\s]', expression): raise ValueError('Unsupported function token')
    return int(bool(eval(expression.replace('!', ' not ').replace('&', ' and ').replace('|', ' or ').strip(), {'__builtins__': {}}, {})))


def case_from_liberty(lib, key):
    """Build the verification stimulus from parsed Liberty, not bench cases."""
    name, source, target, timing, table_kind, x, y, when = key
    cell, = [c for c in lib.children('cell') if c.args == (name,)]
    pins = cell.children('pin')
    output, = [p for p in pins if p.attrs['direction'] == 'output']
    inputs = [p.args[0] for p in pins if p.attrs['direction'] == 'input']
    spec = dict(inputs=inputs, output=output.args[0], arcs=[])
    def side_values(condition):
        return {token.lstrip('!'): int(not token.startswith('!')) for token in condition.split(' & ') if token}
    for arc in output.children('timing'):
        if arc.attrs['timing_type'] == 'combinational' and not cell.children('latch'):
            spec['arcs'].append(dict(source=arc.attrs['related_pin'], side=side_values(arc.attrs.get('when',''))))
    edge = 'fall' if 'fall' in table_kind else 'rise'
    if timing in ('capacitance','leakage'):
        case = dict(cell=name, source=source, quantity=timing)
        if timing == 'leakage':
            case['state'] = side_values(when)
            case['expected_output'] = (expression_value(output.attrs['function'],case['state'])
                if not cell.children('ff') and not cell.children('latch') else
                0 if case['state'].get('RN') == 0 else case['state']['D'])
        return spec, case, edge
    arc = dict(source=source, target=target, timing=timing)
    if cell.children('ff') or cell.children('latch'):
        category = timing.split('_')[0]
        arc['measurement'] = (category if category in ('clear','recovery','removal') else
                              'capture' if category in ('setup','hold') else
                              'data' if source == 'D' else 'gate' if source == 'G' else 'clock')
    else:
        arc['side'] = side_values(when)
        before = expression_value(output.attrs['function'], dict(arc['side'], **{source:0}))
        after = expression_value(output.attrs['function'], dict(arc['side'], **{source:1}))
        if before == after: raise ValueError('Unsensitized independent Liberty arc')
        arc['positive'] = after > before
    return spec, arc, edge


def sample_seed(texts):
    identities = ''.join(hashlib.sha256(texts[c].encode()).hexdigest() for c in sorted(texts))
    return hashlib.sha256(identities.encode()).hexdigest()


def short_sample_keys(values, seed, corner):
    rng = random.Random(hashlib.sha256(f'{seed}:{corner}'.encode()).hexdigest())
    return sorted(rng.choice(sorted(k for k in values if kind(k) == category))
                  for category in sorted({kind(k) for k in values}))


def measure_key(out, corner, parsed, key, binary, index):
    voltage, temperature, _ = corner_conditions(corner)
    folder = out/corner/f'sample-{index:04}'
    folder.mkdir(parents=True, exist_ok=True)
    name = key[0]
    (folder/(name+'.cdl')).write_text(checked_netlist(cdl(build(name))))
    for filename in record.MODELS:
        shutil.copyfile(ROOT/'models/lib'/filename, folder/filename)
    oracle = Oracle(folder, binary, voltage, temperature,
                    'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib', corner)
    spec, case, edge = case_from_liberty(parsed, key)
    ports = re.search(r'(?mi)^\.subckt\s+\S+\s+(.+)$', (folder/(name+'.cdl')).read_text())[1].split()
    if ports != [*spec['inputs'], spec['output'], 'VDD', 'VSS']:
        raise ValueError('Independent netlist terminal order mismatch')
    category = kind(key)
    if key[3] in ('capacitance', 'leakage'):
        return oracle.scalar(case, spec, edge, 'scalar')
    if category in ('setup', 'hold', 'recovery', 'removal'):
        return oracle.constraint(name, spec, case, edge, key[5], key[6], 'constraint')
    measured = oracle.timing(name, spec, case, edge, key[5], key[6], key[5], 'timing')
    if measured is None:
        raise ValueError('Independent timing is nonfunctional')
    return measured[category]


def comparison_summary(rows, corners=CORNERS):
    def summarize(selected):
        return dict(entries=len(selected), passed=sum(r['passed'] for r in selected),
            by_kind={category: dict(samples=sum(r['kind'] == category for r in selected),
                maximum_relative_difference=max((r['relative_difference'] for r in selected
                    if r['kind'] == category and 'relative_difference' in r), default=None),
                maximum_absolute_difference=max((r['absolute_difference'] for r in selected
                    if r['kind'] == category and 'absolute_difference' in r), default=None))
                for category in sorted({r['kind'] for r in selected})})
    return dict(summarize(rows), seed=20020,
                per_corner={c: summarize([r for r in rows if r['corner'] == c]) for c in corners})


def compare_value(category, expected, observed):
    difference = abs(observed-expected)
    if category in ('setup', 'hold', 'recovery', 'removal'):
        bound = CONSTRAINT_ABSOLUTE_NS
        # Constraint midpoints and the absolute bound are decimal quantities.
        # Subtract them before converting back to the comparison receipt.
        if math.isfinite(difference):
            difference = abs(Decimal(str(observed)) - Decimal(str(expected)))
            passed = difference <= Decimal(str(bound))
            difference = float(difference)
        else:
            passed = False
    else:
        bound = RELATIVE_TOLERANCE*abs(expected)
        passed = difference <= bound
    return dict(absolute_difference=difference, relative_difference=difference/max(abs(expected), 1e-30),
                bound=bound, passed=passed)


def control_error(expected, controls):
    def target_label(target):
        cell, pin, condition = target
        location = f'{cell or "?"}.{pin or "?"}'
        return f'{location} when {condition}' if condition else location

    def label(key, target=None):
        corner, name = key
        description = f'{corner or "shipped record"} {name}'
        target = target or expected.get(key)
        if target is not None:
            description += f' ({target_label(target)})'
        return description

    planned = Counter(expected.keys())
    observed = Counter()
    wrong_targets, undetected = [], []
    for row in controls:
        key = row.get('corner'), row['control']
        observed[key] += 1
        cell, pin, condition = (row.get(field) for field in ('cell', 'pin', 'condition'))
        target = (cell, pin, condition)
        expected_target = expected.get(key)
        if expected_target is not None and target != expected_target:
            wrong_targets.append(f'{label(key)} ran on {target_label(target)}')
        if not row['detected']:
            undetected.append(label(key, target if cell and pin else None))
    missing = [label(key) for key in planned - observed]
    extra = [label(key) for key in observed - planned]
    reasons = []
    if len(controls) != len(expected):
        reasons.append(f'Control count mismatch (expected {len(expected)}, ran {len(controls)})')
    if missing:
        reasons.append('Missing controls ('+', '.join(missing)+')')
    if extra:
        reasons.append('Unexpected or repeated controls ('+', '.join(extra)+')')
    if wrong_targets:
        reasons.append('Wrong control targets ('+', '.join(wrong_targets)+')')
    if undetected:
        reasons.append('Undetected controls ('+', '.join(undetected)+')')
    # The registered check returns only the first line of the error.
    return '. '.join(reasons)


def compare_release_value(category, expected, observed, view):
    result = compare_value(category, expected, observed)
    if view not in ('min', 'max') or category not in ('delay', 'transition'):
        return result
    if (not (math.isfinite(expected) and math.isfinite(observed))
            or (category == 'transition' and min(expected, observed) <= 0)):
        result['passed'] = False
    elif expected > 0 and observed > 0:
        # The independent DC start can lie inside the bounded history interval.
        low, high = (expected, observed) if view == 'min' else (observed, expected)
        result['passed'] |= low <= high <= low * MAX_HISTORY_VIEW_RATIO
    return result


def measure_history_point(out, corner, netlist, key, pins, before, starts, binary):
    name = key[0]
    out.mkdir(parents=True, exist_ok=True)
    (out/(name+'.cdl')).write_text(checked_netlist(netlist))
    for model in record.MODELS:
        shutil.copyfile(ROOT/'models/lib'/model, out/model)
    voltage, temperature, _ = corner_conditions(corner)
    oracle = history.HistoryOracle(out, binary, voltage, temperature,
                                   'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib', corner)
    return oracle.readings(key, pins, before, starts)


def ngspice_path():
    return Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/ngspice'


def sample_history_bounds(out, early, late):
    """Compare independently reached extrema and retain the witness for every bound."""
    binary = ngspice_path()
    comparisons, controls, launches, failures = [], [], [], []
    for corner, text in late.items():
        low = writer.read_values(early[corner])
        high, netlists, plan = history.release_sample(text, corner)
        def measure(item):
            index, (key, pins, before, starts) = item
            folder = out/corner/f'point-{index:02}'
            try:
                readings = measure_history_point(folder, corner, netlists[key[0]], key, pins, before, starts, binary)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return dict(key=key, pins=pins, error=str(exc))
            return dict(key=key, pins=pins, readings=readings)

        with ThreadPoolExecutor(max_workers=job_budget()) as pool:
            for launch in pool.map(measure, enumerate(plan)):
                key = launch['key']
                launches.append(dict(corner=corner, **launch))
                if 'error' in launch:
                    failures.append(f'{corner} independent history {key}: {launch["error"]}')
                    continue
                readings = launch['readings']
                rows = history.compare_extremes(readings, low, high, key)
                comparisons.extend(dict(corner=corner, **row) for row in rows)
                for row in rows:
                    if row['passed']:
                        continue
                    cell, pin, _, _, edge, slew, load, condition = row['key']
                    failures.append(
                        f'{corner} {row["view"]} history {cell}.{pin}, {condition or "unconditional"}, '
                        f'{edge}, {slew:g} ps / {load:g} fF: '
                        f'table {1000*row["table_ns"]:.9g} ps, replay {1000*row["observed_ns"]:.9g} ps')
                if any(c['corner'] == corner for c in controls):
                    continue
                # An artificially widened transition interval would pass DC
                # containment. Widen beyond every possible dwell reading.
                transitions = [reading['transition_ns'] for reading in readings]
                bounds = {'min': min(transitions)-.00001, 'max': max(transitions)+.00001}
                widened = {v: {} for v in ('min', 'max')}
                for row in rows:
                    widened[row['view']][row['key']] = (
                        bounds[row['view']] if 'transition' in row['key'][4] else row['table_ns'])
                altered = history.compare_extremes(readings, widened['min'], widened['max'], key)
                for row in altered:
                    if 'transition' in row['key'][4]:
                        controls.append(dict(corner=corner, detected=not row['passed'], **row))
        if plan and (detected := sum(c['detected'] for c in controls if c['corner'] == corner)) != 2:
            failures.append(f'{corner} independent history interval controls: {detected}/2 detected')
    summary = dict(seed=history.HISTORY_SAMPLE_SEED, absolute_tolerance_ps=history.ABSOLUTE_TOLERANCE_PS,
                   comparisons=len(comparisons), passed=sum(r['passed'] for r in comparisons),
                   controls_detected=sum(c['detected'] for c in controls), launch_points=len(launches))
    write_json(out/'history.json', dict(summary=summary, rows=comparisons, launches=launches,
                                      controls=controls, errors=failures))
    return summary, failures


def validate_release(out, directory, full=False):
    from generators.digital.liberty.characterize.release import verify_final

    directory = Path(directory)
    inventory = _read_inventory(directory)
    try:
        stored = record.verify(directory)
    except ValueError as exc:
        reason = str(exc.__cause__ or exc)
        file_map = inventory.get('files')
        files = {name: entry for name, entry in file_map.items()
                 if isinstance(entry, dict) and 'view' in entry and Path(name).name == name
                 } if isinstance(file_map, dict) else {}
        affected = [name for name in files if name in reason or not (directory/name).is_file()]
        views = ', '.join(f'{files[name]["view"]} view {name}' for name in (affected or files))
        recorded_views = inventory.get('views')
        command = PUBLISH
        if recorded_views in (['default'], ['min', 'max']):
            command = PUBLISH.split(' --view ', 1)[0] + ''.join(f' --view {view}' for view in recorded_views)
        raise CheckFailure([f'Final Liberty release verification failed ({views or "record.json"}): '
                            f'{reason}. Publish with {command}.'], {}, {}) from exc
    libraries = read(directory)
    changed = deepcopy(stored)
    changed['inputs']['common']['configuration'] = '0'*64
    try:
        verify_final(libraries.directory, changed)
    except ValueError as exc:
        stale_detected = 'inputs or selection changed' in str(exc)
    else:
        stale_detected = False
    out = Path(out)
    write_json(out/'release-controls.json', dict(stale_input=stale_detected))
    if not stale_detected:
        raise CheckFailure(['Final release stale input control escaped'], {}, {})
    names = tuple(stored['cell_set']['cells'])
    paths = {view: {corner: libraries.path(corner, 'min' if view == 'min' else 'max')
                    for corner in CORNERS} for view in stored['views']}
    return validate_final_views(out, paths, names, full=full, release=stored)


def validate_final_views(out, paths, names, *, full=False, release=None):
    """Run the table checks on a verified release or a real subset assembly."""
    from generators.digital.liberty.characterize import independent
    from generators.digital.liberty.characterize.config import GRIDS

    out = Path(out)
    if tuple(paths) not in (('default',), ('min', 'max')):
        raise ValueError('Expected one default view or a minimum and maximum pair')
    corners = next(iter(paths.values())).keys()
    if not corners or not corners <= CORNERS.keys() or any(p.keys() != corners for p in paths.values()):
        raise ValueError('Final view corner inventories differ')
    texts_by_view = {view: {c: path.read_text() for c, path in corners.items()}
                     for view, corners in paths.items()}
    counts = {'cells': len(names), 'libraries': sum(map(len, paths.values()))}
    if release is not None:
        counts['stale_input_controls'] = 1
    versions, limits, errors = {}, [], []
    for view, texts in texts_by_view.items():
        suffix = '' if view == 'default' else f'__{view}'
        data = {c: writer.read_library(text, c, names=names, grid=GRIDS['final'], library_suffix=suffix)
                for c, text in texts.items()}
        hashes = ({c: release['files'][path.name]['sha256'] for c, path in paths[view].items()}
                  if release is not None else {c: record.digest(text.encode()) for c, text in texts.items()})
        folder = out/view
        (folder/'comparisons.json').unlink(missing_ok=True)
        try:
            result = validate_tables(folder, texts, data, full=full, hashes=hashes, view=view,
                                     measure_sample=independent.measure_key, library_suffix=suffix,
                                     final=True, early_texts=texts_by_view.get('min') if view == 'max' else None)
            view_counts = result['counts']
            versions.update(result['tool_versions'])
            limits = result['limits']
        except CheckFailure as exc:
            errors.extend(f'{view}: {reason}' for reason in str(exc).splitlines())
            view_counts = exc.counts
            versions.update(exc.versions)
        reference = paths[view].get('tt', next(iter(paths[view].values()))).resolve()
        try:
            view_counts['liberty_truth_vectors_matched'] = check_liberty_truth(folder/'logic', reference, names)
        except AssertionError as exc:
            errors.append(f'{view}: {exc}')
        counts.update({f'{view}_{key}': value for key, value in view_counts.items()})
    if 'min' in paths:
        values = {view: {c: writer.read_values(text) for c, text in texts.items()}
                  for view, texts in texts_by_view.items()}
        intervals = []
        for view in paths:
            report = out/view/'comparisons.json'
            if not report.exists():
                continue
            for row in json.loads(report.read_text())['rows']:
                if row['kind'] not in ('delay', 'transition'):
                    continue
                key, corner = tuple(row['key']), row['corner']
                low, high = (values[v][corner][key] for v in ('min', 'max'))
                intervals.append(dict(view=view, corner=corner, key=key, min_ns=low, max_ns=high,
                                      width_ps=1000*(high-low), observed_ns=row.get('observed')))
        write_json(out/'dc-intervals.json', intervals)
        history_summary, history_errors = sample_history_bounds(out/'history', texts_by_view['min'],
                                                                 texts_by_view['max'])
        counts.update({f'history_{key}': history_summary[key]
                       for key in ('comparisons', 'passed', 'controls_detected', 'launch_points')})
        errors.extend(history_errors)
        limits.append('Independent history replay checks sampled extrema within 0.002 ps, '
                      'allowing adjacent dwells within 0.001 mV of the launch limit.')
    if errors:
        raise CheckFailure(errors, counts, versions)
    return dict(counts=counts, tool_versions=versions, limits=limits)


def validate(out, directory=None, full=False, *, corners=tuple(CORNERS)):
    if not corners or len(corners) != len(set(corners)) or not set(corners) <= CORNERS.keys():
        raise ValueError('Invalid check corners')
    if directory is None:
        if set(corners) != CORNERS.keys():
            raise ValueError('The published check requires all corners')
        sta.program()
        binary = ngspice_path()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise FileNotFoundError('missing prefix program: ' + binary.name)
        return validate_release(out, ROOT/'liberty', full)
    directory = Path(directory)
    data = {c: json.loads((directory/(c+'.json')).read_text()) for c in corners}
    texts = {c: (directory/(c+'.lib')).read_text() for c in corners}
    return validate_tables(out, texts, data, full=full)


def validate_tables(out, texts, data_by_corner, *, full, hashes=None, view='default',
                    measure_sample=None, library_suffix='', final=False, early_texts=None):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    sta.program()
    corners = tuple(texts)
    names = tuple(data_by_corner[corners[0]]['cells'])
    subset = set(names) not in (set(SHIPPED_CELLS), set(ALL_NAMES))
    measure_sample = measure_sample or measure_key
    pilot = set(names) <= set(PILOT_CELLS)
    if any(set(data['cells']) != set(names) for data in data_by_corner.values()):
        raise ValueError('Characterization cell inventory differs across corners')
    binary = ngspice_path()
    try:
        version = subprocess.check_output([str(binary), '--version'], timeout=900).decode('utf-8')
        if not re.search(r'\bngspice-44\.2(?![\w.])', version):
            raise ValueError('Wrong simulator version')
    except (OSError, subprocess.SubprocessError, ValueError):
        raise OSError('Liberty simulator version probe could not run with pinned ngspice 44.2') from None
    versions = dict(ngspice='44.2')
    counts = dict(round_trip_values=0, independent_entries=0, negative_controls=0, ordering_exceptions=0)
    all_values, comparisons, errors, controls = {}, [], [], []
    seed = 20020 if full else sample_seed(texts)
    expected = {}
    independent_control = 'independent_changed_value'
    # OpenSTA runs a changed-table and syntax control per corner, adds an
    # interpolation control for the pilot, and mutates the first mixed-sense
    # conditional pin when the directional paths are checked.
    sta_controls = dict.fromkeys((sta.VALUE_CONTROL, sta.SYNTAX_CONTROL))
    if pilot:
        sta_controls[sta.INTERIOR_VALUE_CONTROL] = None
    elif ((not final or view != 'min')
          and (sense_pin := sta.sense_control_pin(sta.conditional_pins(contracts(names)))) is not None):
        cell, pin, arcs = sense_pin
        sta_controls.update(dict.fromkeys(sta.sense_mutations(arcs[0]), (cell, pin, arcs[0]['when'])))
    for corner in corners:
        data, text = data_by_corner[corner], texts[corner]
        counts['round_trip_values'] += (writer.round_trip(data, text) if hashes is None
                                        else len(data['values']))
        values = writer.read_values(text); all_values[corner] = values
        # Each planned library mutation runs per corner. The independent
        # changed-value control also runs per corner for a cell subset.
        plan = mutation_plan(text)
        expected.update({(corner, name): None for name in plan})
        if subset:
            expected[corner, independent_control] = None
        expected.update({(corner, name): target for name, target in sta_controls.items()})
        faults = mutations(text, plan=plan)
        for name, mutated in faults.items():
            structure_error = None
            if name == 'conditional_arc':
                structure_error = 'Incomplete or extra sensitizing states or senses'
            elif name == 'scan_next_state':
                structure_error = 'Incorrect sequential state description'
            elif name in ('sequential_arc', 'double_drive_removal') or name.startswith('scan_'):
                structure_error = 'Incomplete or extra sequential timing groups'
            try:
                if name == 'conditional_arc':
                    sensitizing_states(parse(mutated))
                elif structure_error:
                    sequential_timing_groups(parse(mutated))
                elif hashes is None:
                    writer.round_trip(data, mutated)
                else:
                    writer.read_library(mutated, corner, names=names, library_suffix=library_suffix)
                    if record.digest(mutated.encode()) != hashes[corner]:
                        raise ValueError('Changed Liberty bytes')
            except ValueError as exc:
                detected = structure_error is None or structure_error in str(exc)
                if not detected:
                    errors.append(f'{corner} {name} {exc}')
            else:
                detected = False
            controls.append(dict(corner=corner, control=name, detected=detected))
        parsed = parse(text)
        try:
            counts['sensitizing_states'] = counts.get('sensitizing_states', 0) + sensitizing_states(parsed)
            counts['sequential_timing_groups'] = counts.get('sequential_timing_groups', 0) + sequential_timing_groups(parsed)
            if final and 'SDFF_X1' in names:
                scan, = [cell for cell in parsed.children('cell') if cell.args == ('SDFF_X1',)]
                netlist = cdl(build('SDFF_X1'))
                terminal_order(scan, netlist)
                counts['scan_terminal_orders'] = counts.get('scan_terminal_orders', 0) + 1
                control = 'scan_terminal_order'
                expected[corner, control] = None
                swapped = re.sub(r'(?mi)^(\.subckt SDFF_X1 )D SI ', r'\g<1>SI D ', netlist)
                try:
                    terminal_order(scan, swapped)
                except ValueError as exc:
                    detected = str(exc) == 'Independent netlist terminal order mismatch: SDFF_X1'
                else:
                    detected = False
                controls.append(dict(corner=corner, control=control, detected=detected))
        except ValueError as exc:
            counts['negative_controls'] = sum(row['detected'] for row in controls)
            raise CheckFailure([str(exc)], counts, versions) from exc
        selected = sample_keys(values) if full else short_sample_keys(values, seed, corner)
        def measure(item):
            index, key = item
            result = dict(corner=corner, key=list(key), kind=kind(key), table=values[key], passed=False)
            try:
                observed = measure_sample(out, corner, parsed, key, binary, index)
                result.update(observed=observed,
                              **compare_release_value(kind(key), values[key], observed, view))
            except ValueError as exc:
                result['error'] = str(exc)
            return result
        pool = ThreadPoolExecutor(max_workers=job_budget())
        try:
            rows = list(pool.map(measure, enumerate(selected)))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        comparisons.extend(rows); counts['independent_entries'] += len(rows)
        errors.extend(corner+' independent '+str(r['key'])+': '+r.get('error','outside tolerance') for r in rows if not r['passed'])
        if subset:
            reference = next((r for r in rows if r['kind'] == 'delay' and r['passed'] and r['table']), None)
            detected = bool(reference and not compare_value(
                'delay', reference['table']*1.1, reference['observed'])['passed'])
            controls.append(dict(corner=corner, control=independent_control, detected=detected))
        print(corner+f': independent {sum(r["passed"] for r in rows)}/{len(rows)}', flush=True)
    counts['independent_passed'] = sum(row['passed'] for row in comparisons)
    if set(corners) == CORNERS.keys():
        cross = ordering(all_values)
        counts['ordering_exceptions'] = len(cross['exceptions'])
        counts['leakage_fast_above_typical'] = cross['leakage_fast_above_typical']
        counts['leakage_slow_above_typical'] = cross['leakage_slow_above_typical']
        if cross['exceptions']: errors.append('Cross-corner ordering exceptions: '+str(len(cross['exceptions'])))
        write_json(out/'ordering.json', cross)
    try:
        path_options = dict(early_texts=early_texts, check_paths=view != 'min') if final else {}
        timing = sta.evaluate(out/'sta', texts, names=names, library_suffix=library_suffix, **path_options)
    except AssertionError as exc:
        timing = dict(error=str(exc))
    write_json(out/'sta.json', timing)
    controls.extend(timing.get('controls', []))
    if 'version' in timing:
        versions['sta'] = timing['version']
    if 'error' not in timing:
        counts['sta_entries'] = len(timing['rows'])
        counts['sta_passed'] = sum(r['passed'] for r in timing['rows'])
        counts['sta_path_entries'] = len(timing['path_rows'])
        counts['sta_path_passed'] = sum(r['passed'] for r in timing['path_rows'])
        if pilot:
            interior_rows = timing['interior_rows']
            counts['sta_interior_entries'] = len(interior_rows)
            counts['sta_interior_passed'] = sum(r['passed'] for r in interior_rows)
            if not interior_rows or not all(r['passed'] for r in interior_rows):
                errors.append('OpenSTA interpolated values differ')
        if counts['sta_passed'] != counts['sta_entries']:
            errors.append('OpenSTA grid values differ')
        if counts['sta_path_passed'] != counts['sta_path_entries']:
            errors.append('OpenSTA conditional path delays differ')
    summary = comparison_summary(comparisons, corners)
    summary['seed'] = seed
    write_json(out/'comparisons.json', dict(rows=comparisons, summary=summary))
    counts['negative_controls'] = sum(row['detected'] for row in controls)
    expected_controls = len(expected)
    write_json(out/'controls.json', dict(detected=counts['negative_controls'], expected=expected_controls, rows=controls))
    if reason := control_error(expected, controls):
        errors.insert(0, reason)
    # An OpenSTA error can explain why some controls never ran.
    if 'error' in timing:
        errors.insert(0, timing['error'])
    if errors: raise CheckFailure(errors, counts, versions)
    return dict(counts=counts, tool_versions=versions, independent=summary,
                limits=['Pre-layout and predictive; internal power is not characterized.',
                        'OpenSTA checks table use; separate simulations check sampled entries. No silicon comparison.'])


if __name__ == '__main__':
    raise SystemExit(main('liberty', validate))
