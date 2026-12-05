#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the complete predictive transistor grid and compare outcome classes."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
import argparse
import json
import os
import re
import resource
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[3]
from checks.common import write_json, job_budget, single_thread_env
from checks.mixed.execution import child_process, invocation, timed_run
from checks.models.grid import capacitance, decks, readers, facts

CRITERIA = ('monotonic', 'gds', 'gm_over_id', 'gm_continuity', 'temperature', 'symmetry')
CONTROLS = ('discontinuity', 'exchange_asymmetry', 'exchange_asymmetry_small',
            'out_of_range_width', 'missing_point', 'absent_expected_miss')
EXPECTED = Path(__file__).with_name('expected.json')
BUILD = ROOT/'build/checks/models/grid'
INITIAL_HANG_GUARD_S = 300


class CouldNotRun(RuntimeError):
    """Infrastructure failure or an unevaluable criterion; never an acceptance."""


def validate_expected(expected, planned):
    ids = {decks.point_id(p) for p in planned}
    if not isinstance(expected, dict) or set(expected) != set(CRITERIA):
        raise ValueError('expected file must list exactly the physical criteria; never convergence')
    for name, values in expected.items():
        if (not isinstance(values, list) or any(not isinstance(v, str) for v in values)
                or len(values) != len(set(values)) or not set(values) <= ids):
            raise ValueError('invalid expected points: '+name)
    return expected


def compare(results, planned, expected):
    """Coverage and convergence remain mandatory even if physical misses match."""
    validate_expected(expected, planned)
    wanted = [decks.point_id(p) for p in planned]
    actual = [decks.point_id(r['point']) for r in results]
    coverage = len(actual) == len(wanted) and set(actual) == set(wanted)
    converged = [decks.point_id(r['point']) for r in results
                 if r['checks']['convergence']['verdict'] != 'PASS']
    missing_checks = [decks.point_id(r['point']) for r in results
                      if any(r['checks'].get(c, {}).get('verdict') not in ('PASS', 'FAIL')
                             for c in CRITERIA)]
    observed = {c: sorted(decks.point_id(r['point']) for r in results
                         if r['checks'].get(c, {}).get('verdict') == 'FAIL') for c in CRITERIA}
    changes = {c: dict(new=sorted(set(observed[c])-set(expected[c])),
                       absent=sorted(set(expected[c])-set(observed[c]))) for c in CRITERIA}
    passed = coverage and not converged and not missing_checks and not any(
        v['new'] or v['absent'] for v in changes.values())
    return dict(passed=passed, coverage_complete=coverage, convergence_failures=converged,
                unevaluated=missing_checks, observed=observed, changes=changes)


class Simulator:
    def __init__(self, executable, timeout=INITIAL_HANG_GUARD_S):
        self.executable, self.timeout = executable, timeout
        self.active = set()
        self.lock = threading.Lock()
        self.peak_tree_rss_kib = 0
        self.peak_simulator_rss_kib = 0
        self.stop = threading.Event()
        self.monitor = threading.Thread(target=self.sample_memory, daemon=True)
        self.monitor.start()

    def sample_memory(self):
        # Linux resident pages for this interpreter, watchdogs and simulators.
        # Sampled peak (20 ms), not the sum of unrelated lifetime maxima.
        while not self.stop.is_set():
            with self.lock:
                pids = [os.getpid(), *self.active]
            total = 0
            for pid in pids:
                try:
                    total += int(Path(f'/proc/{pid}/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')//1024
                except (OSError, ValueError, IndexError):
                    pass
            self.peak_tree_rss_kib = max(self.peak_tree_rss_kib, total)
            self.stop.wait(.02)

    def close(self):
        self.stop.set()
        self.monitor.join()

    def execute(self, directory, payload):
        directory.mkdir(parents=True, exist_ok=True)
        # Re-running may not consume stale tables after a failed simulation.
        for label in (*decks.ANALYSES, 'ac'):
            (directory/(label+'.dat')).unlink(missing_ok=True)
        (directory/'bench.cir').write_text(payload)
        started = time.monotonic()
        log = directory/'ngspice.log'
        argv = [str(self.executable), '-b', 'bench.cir']
        case = '/'.join(directory.parts[-2:])
        try:
            with invocation(log.with_suffix('.execution.json'), argv, case=case, mode='grid',
                            timeout=self.timeout, tool='ngspice', started=started) as row, \
                    log.open('w') as output, child_process(
                        argv, started=started, timeout=self.timeout, cwd=directory, stdout=output, stderr=subprocess.STDOUT,
                        env=single_thread_env(extra={'SPICE_ASCIIRAWFILE': '1'})) as process:
                pids = (process.supervisor_pid, process.pid)
                with self.lock:
                    self.active.update(pids)
                try:
                    usage, timed_out = process.wait()
                    if timed_out:
                        raise subprocess.TimeoutExpired(argv, self.timeout)
                finally:
                    row['exit_status'] = process.returncode
                    with self.lock:
                        self.active.difference_update(pids)
        except subprocess.TimeoutExpired as exc:
            raise CouldNotRun(f'{case}: simulator timeout after {self.timeout:g} s') from exc
        if process.returncode < 0:
            raise CouldNotRun(f'{case}: simulator terminated by signal {-process.returncode}')
        with self.lock:
            self.peak_simulator_rss_kib = max(self.peak_simulator_rss_kib, usage.ru_maxrss)
        return dict(exit_status=process.returncode, cpu_seconds=usage.ru_utime+usage.ru_stime,
                    wall_seconds=time.monotonic()-started, peak_rss_kib=usage.ru_maxrss)


def run_point(simulator, point, directory, library):
    receipt = simulator.execute(directory, decks.deck(point, library))
    tables = {}
    log = (directory/'ngspice.log').read_text()
    for label in decks.ANALYSES:
        try:
            tables[label] = readers.read_table(directory/(label+'.dat'), op=label == 'op')
        except (OSError, ValueError) as exc:
            log += '\nError: '+label+': '+type(exc).__name__
    result = readers.assess(point, tables, receipt['exit_status'], log)
    result['execution'] = receipt
    if (result['checks']['convergence']['verdict'] == 'PASS'
            and result['checks']['symmetry']['verdict'] == 'FAIL'):
        labels = tuple(result['exchange_misses'])
        retry_dir = directory/'tightened'
        retry = simulator.execute(retry_dir, decks.deck(point, library, analyses=labels, tightened=True))
        tightened = {}
        retry_log = (retry_dir/'ngspice.log').read_text()
        for label in labels:
            try:
                tightened[label] = readers.read_table(retry_dir/(label+'.dat'), op=label == 'op')
            except (OSError, ValueError) as exc:
                retry_log += '\nError: '+label+': '+type(exc).__name__
        assessed = readers.assess(point, {**tables, **tightened}, retry['exit_status'], retry_log)
        retry_convergence = readers.convergence(retry['exit_status'], retry_log, tightened, required=labels)
        if assessed['checks']['convergence']['verdict'] != 'PASS':
            retry_convergence = dict(assessed['checks']['convergence'], analyses=sorted(tightened))
        valid = retry_convergence['verdict'] == 'PASS'
        result['exchange_retry'] = dict(options=decks.TIGHT_OPTIONS, execution=retry,
            analyses=list(labels), convergence=retry_convergence,
            default=result['checks']['symmetry'], default_misses=result['exchange_misses'])
        if valid:
            result['exchange_retry'].update(tightened=assessed['checks']['symmetry'],
                tightened_misses=assessed['exchange_misses'],
                accuracy={label: readers.accuracy_difference(tables[label], tightened[label]) for label in labels})
            result['checks']['symmetry'] = assessed['checks']['symmetry']
        else:
            result['checks']['symmetry'] = dict(verdict='NOT_TESTED', reason='tightened exchange analysis failed')
    write_json(directory/'result.json', result)
    return result


def run_grid(simulator, planned, directory, library, jobs, results):
    failures = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(run_point, simulator, point,
                              directory/decks.point_id(point), library): point for point in planned}
        for future in as_completed(futures):
            if future.cancelled():
                continue
            try:
                results.append(future.result())
                if len(results) % 100 == 0:
                    print(f'Grid: {len(results)}/{len(planned)} points completed', flush=True)
            except (OSError, CouldNotRun) as exc:
                failures.append(decks.point_id(futures[future])+': '+str(exc))
                for pending in futures:
                    pending.cancel()
    if failures:
        raise CouldNotRun('; '.join(failures))


def check_evaluable(results):
    for row in results:
        if row['checks']['convergence']['verdict'] != 'PASS':
            continue
        if row['checks']['symmetry']['verdict'] == 'NOT_TESTED':
            raise CouldNotRun(decks.point_id(row['point'])+': tightened exchange analysis failed')
        for key in ('vth_lin', 'ioff'):
            if key not in row['extractions']:
                raise CouldNotRun(decks.point_id(row['point'])+': cannot evaluate '+key)
        for value in row['checks']['gm_over_id']['analyses'].values():
            if value['undefined_samples']:
                raise CouldNotRun(decks.point_id(row['point'])+': gm/Id undefined')


def breakdown(results):
    report = {}
    for criterion in ('convergence', *CRITERIA):
        misses = [r for r in results if r['checks'].get(criterion, {}).get('verdict') == 'FAIL']
        report[criterion] = dict(total=len(misses), **{
            'by_'+key: dict(Counter(str(r['point'][key]) for r in misses))
            for key in ('polarity', 'corner', 'temp')})
    return report


def accuracy_summary(results):
    observations = [dict(point=row['point'], analysis=label, **value)
                    for row in results for label, value in
                    row.get('exchange_retry', {}).get('accuracy', {}).items()]
    if not observations:
        return dict(compared_points=0)
    return dict(compared_points=sum('exchange_retry' in row for row in results),
        max_absolute=max(observations, key=lambda v: v['max_absolute']['absolute_error']),
        max_relative=max(observations, key=lambda v: float('inf') if
            v['max_relative']['relative_error'] is None else v['max_relative']['relative_error']))


def width_refused(status, log):
    return (status > 0 and 'zpdk45_refuse_wf_below_min' in log.lower()
            and 'could not find a valid modelname' in log.lower()
            and 'no. of data rows' not in log.lower())


def negative_controls(simulator, planned, results, work, library):
    control_dir = work/'controls'
    control_lib = control_dir/'lib'
    control_lib.mkdir(parents=True, exist_ok=True)
    # Only a build copy is mutated, with the prototype's one-element pattern.
    original = (library/'zpdk45_corner.lib').read_text()
    (control_lib/'zpdk45_corner.lib').write_text(decks.control_card(original))
    point = decks.control_point()
    bad = run_point(simulator, point, control_dir/'discontinuity', control_lib)
    baseline = next(r for r in results if r['point'] == point)
    discontinuity = (bad['checks']['convergence']['verdict'] == 'PASS'
                     and baseline['checks']['gm_continuity']['verdict'] == 'PASS'
                     and bad['checks']['gm_continuity']['verdict'] == 'FAIL')
    params = decks.contract('n')['parameters']
    small_point = dict(point, w=params['W']['min']/1000, l=params['L']['max']/1000)
    exchange_controls = {}
    for name, case, resistance in (('exchange_asymmetry', point, 100000),
                                    ('exchange_asymmetry_small', small_point, 1000)):
        exchange_lib = control_dir/(name+'-lib')
        exchange_lib.mkdir(parents=True, exist_ok=True)
        (exchange_lib/'zpdk45_corner.lib').write_text(decks.exchange_control_card(original, resistance))
        exchange = run_point(simulator, case, control_dir/name, exchange_lib)
        retry = exchange.get('exchange_retry', {})
        baseline = next(r for r in results if r['point'] == case)
        exchange_controls[name] = (baseline['checks']['symmetry']['verdict'] == 'PASS'
            and exchange['checks']['convergence']['verdict'] == 'PASS'
            and retry.get('convergence', {}).get('verdict') == 'PASS'
            and retry.get('tightened', {}).get('verdict') == 'FAIL')
    refused = []
    for polarity in ('n', 'p'):
        for corner in decks.CORNERS:
            params = decks.contract(polarity)['parameters']
            invalid = dict(point, polarity=polarity, corner=corner,
                           w=params['W']['min']/2000)
            directory = control_dir/('width-'+polarity+'-'+corner)
            receipt = simulator.execute(directory, decks.deck(invalid, library, refusal=True))
            log = (directory/'ngspice.log').read_text()
            refused.append(width_refused(receipt['exit_status'], log))
    # Controls start from the observed classes, independently of the committed
    # empty expectation, so they cannot be "detected" by unrelated grid misses.
    actual = {c: sorted(decks.point_id(r['point']) for r in results
                        if r['checks'][c]['verdict'] == 'FAIL') for c in CRITERIA}
    removed = compare(results[:-1], planned, actual)
    forged = {c: list(v) for c, v in actual.items()}
    clean = next(r for r in results if r['checks']['gds']['verdict'] == 'PASS')
    clean_id = decks.point_id(clean['point'])
    forged['gds'].append(clean_id)
    absent = compare(results, planned, forged)
    return dict(discontinuity=discontinuity, **exchange_controls, out_of_range_width=all(refused),
                missing_point=not removed['passed'] and not removed['coverage_complete'],
                absent_expected_miss=not absent['passed'] and clean_id in absent['changes']['gds']['absent'],
                refused_width_cases=len(refused))


def main(argv=None):
    budget = job_budget()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'build/checks/models/grid.json')
    parser.add_argument('--jobs', type=int, default=budget, choices=range(1, 65),
                        help='number of processes, capped by the ZPDK45_JOBS budget')
    parser.add_argument('--record-facts', action='store_true',
                        help='deliberately replace measured.json after a successful complete run')
    args = parser.parse_args(argv)
    args.jobs = min(args.jobs, budget)
    started = time.monotonic()
    result = dict(name='models/grid', status='could not run', counts={'planned_points': 0, 'completed_points': 0},
                  tool_versions={}, jobs=args.jobs)
    simulator, rows, code = None, [], 2
    try:
        if args.jobs < 1:
            raise CouldNotRun('jobs must be positive')
        planned = decks.grid()
        result['counts']['planned_points'] = len(planned)
        expected = validate_expected(json.loads(EXPECTED.read_text()), planned)
        BUILD.mkdir(parents=True, exist_ok=True)
        prefix = os.environ.get('TOOLS_PREFIX')
        if not prefix:
            raise CouldNotRun('TOOLS_PREFIX is not set')
        executable = Path(prefix)/'bin/ngspice'
        version = timed_run([str(executable), '--version'], BUILD/'ngspice-version.log',
                            mode='version', capture_output=True, text=True,
                            timeout=INITIAL_HANG_GUARD_S, check=True).stdout
        match = re.search(r'ngspice-([^\s:]+)', version)
        if not match or match[1] != '44.2':
            raise CouldNotRun('pinned ngspice 44.2 is required')
        result['tool_versions']['ngspice'] = match[1]
        simulator = Simulator(executable)
        preflight = simulator.execute(BUILD/'preflight',
            'Trivial preflight\nVtest a 0 1\nRtest a 0 1000\n.op\n.end\n')
        if preflight['exit_status']:
            raise CouldNotRun('trivial simulation failed')
        simulator.timeout = max(INITIAL_HANG_GUARD_S, 3000*preflight['wall_seconds'])
        result['case_timeout_seconds'] = simulator.timeout
        result['preflight'] = preflight
        library = ROOT/'models/lib'
        run_grid(simulator, planned, BUILD/'points', library, args.jobs, rows)
        rows.sort(key=lambda r: decks.point_id(r['point']))
        check_evaluable(rows)
        readers.attach_temperature(rows)
        comparison = compare(rows, planned, expected)
        write_json(BUILD/'comparison.json', comparison)
        counts = result['counts']
        counts['converged_points'] = sum(r['checks']['convergence']['verdict'] == 'PASS' for r in rows)
        counts['default_analyses'] = sum(len(r['checks']['convergence']['analyses']) for r in rows)
        counts['misses'] = {c: len(v) for c, v in comparison['observed'].items()}
        retries = [r for r in rows if 'exchange_retry' in r]
        counts['tightened_exchange_points'] = len(retries)
        counts['tightened_exchange_analyses'] = sum(len(r['exchange_retry']['analyses']) for r in retries)
        counts['default_accuracy_points'] = sum(any(v['exceeds_allowance'] for v in
            r['exchange_retry'].get('accuracy', {}).values()) for r in retries)
        result['default_accuracy'] = accuracy_summary(rows)
        controls = negative_controls(simulator, planned, rows, BUILD, library)
        write_json(BUILD/'controls.json', controls)
        capacitances = capacitance.measure(simulator, BUILD/'capacitance', library)
        cap_symmetry = capacitance.measure_symmetry(simulator, BUILD/'capacitance-symmetry', library)
        result['capacitance_symmetry'] = cap_symmetry
        cap_control = capacitance.previous_values_control(simulator, BUILD/'controls/capacitance', library)
        controls['previous_source_capacitances'] = cap_control
        area_control = capacitance.previous_area_control(simulator, BUILD/'controls/junction-area', library)
        controls['previous_source_junction_area'] = area_control
        from checks.models.grid import gate_bias
        gate_sweep = gate_bias.sweep(simulator, BUILD/'gate-sweep', library)
        common_rows, common = gate_bias.measure_excitations(simulator, BUILD/'common-excitation', library)
        common_control = gate_bias.previous_values_control(simulator, BUILD/'controls/common-excitation', library)
        controls['previous_source_common_excitation'] = common_control
        result['common_excitation'] = common
        counts['gate_sweep_points'] = len(gate_sweep)
        counts['common_excitation_comparisons'] = common['comparisons']
        write_json(BUILD/'controls.json', controls)
        counts['capacitance_bias_points'] = len(capacitances)
        counts['capacitance_symmetry_comparisons'] = cap_symmetry['comparisons']
        counts['detected_controls'] = sum(controls[c] for c in CONTROLS) + int(cap_control) + int(area_control) + int(common_control)
        eligible = (comparison['passed'] and cap_symmetry['passed'] and common['passed']
                    and counts['detected_controls'] == len(CONTROLS)+3)
        report = facts.report(result['default_accuracy'], counts['default_accuracy_points'], capacitances,
                              planned_points=len(planned), gate_sweep=gate_sweep, common_excitation=common_rows)
        write_json(BUILD/'measured.json', report)
        result['reported_facts'] = facts.reconcile(report, record=args.record_facts, eligible=eligible)
        code = 0 if eligible and result['reported_facts']['matched'] else 1
        result['status'] = 'pass' if code == 0 else 'fail'
        result['execution'] = 'complete'
    except (OSError, ValueError, CouldNotRun, subprocess.SubprocessError) as exc:
        result['execution'] = 'could not run'
        # Keep environment-specific diagnostics in build output only.
        result['error'] = str(exc)
    finally:
        result['counts']['completed_points'] = len(rows)
        write_json(BUILD/'findings.json', dict(points=rows, counts=breakdown(rows)))
        if simulator:
            simulator.close()
            result['peak_tree_rss_kib_sampled'] = simulator.peak_tree_rss_kib
            result['peak_simulator_rss_kib'] = simulator.peak_simulator_rss_kib
        result['peak_interpreter_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result['wall_seconds'] = round(time.monotonic()-started, 3)
        write_json(args.out, result)
    print(json.dumps(result, allow_nan=False), flush=True)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
