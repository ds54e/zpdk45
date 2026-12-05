# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Time fresh, inventory-identified timing and power measurement pieces."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import partial
import json
import math
from pathlib import Path
from shutil import copytree, rmtree
from statistics import mean
from tempfile import mkdtemp
import time
from types import FunctionType

from checks.common import job_budget
from generators.digital.liberty.bench import bisect_constraint
from generators.sram.timing import sweep
from generators.sram.timing.stimulus import READBACK_OPEN_PS, TIME_TOLERANCE_PS


def clock_verdict(contract, plan, evidence):
    """Reconstruct the clock labels and verdict from the scheduled reads."""
    words, expected, output = {}, {}, None
    cycles = plan.cycles()
    schedule = plan.schedule()
    windows = evidence.get('readback', {})
    failures = []
    empty = set()
    for index, (mode, address, word) in enumerate(cycles):
        if mode == 'write':
            words[address] = word
        else:
            output = words[address]
        if index < 3:
            continue
        label = str(index + 1)
        expected[label] = output
        rise = schedule[index][0]
        stop = schedule[index + 1][0] if index + 1 < len(schedule) else plan.end_ps - TIME_TOLERANCE_PS
        if mode == 'read' and rise + READBACK_OPEN_PS >= stop:
            empty.add(label)
    if evidence.get('expected_words') != expected or set(windows) != expected.keys() - empty:
        raise ValueError('Clock readback labels or expected words differ from the stimulus')

    observable_failure = False
    for label, word in expected.items():
        if label in empty:
            failures.append(f'{label}: frozen readback window has no duration')
            continue
        sentinel = label in ('4', '7')
        context = f'Clock sentinel cycle {label}' if sentinel else f'Clock cycle {label}'
        try:
            actual = sweep.settled_word(contract, windows[label], context)
        except sweep.UnsettledReadbackWord:
            if sentinel:
                raise
            if label in ('5', '6'):
                failures.append(f'{label}: stressed output did not settle or hold')
            else:
                address = cycles[int(label) - 1][1]
                failures.append(f'{label}: follow-up read at row {address} could not resolve expected word {word}')
            observable_failure = True
        else:
            if actual != word:
                if sentinel:
                    raise ValueError(f'{context} has the wrong word')
                failures.append(f'{label}: expected word {word}, observed {actual}')
                observable_failure = True
    clipped = evidence.get('clipped_clock_edges', [])
    if clipped != sorted(set(clipped)) or any(type(index) is not int or index not in range(8, 12)
                                             for index in clipped):
        raise ValueError('Clock clipped-edge labels differ from the stimulus')
    if clipped:
        failures.append('Stressed clock misses its 20–80% swing')
    if evidence.get('failures') != failures:
        raise ValueError('Clock failure labels differ from the observed readback')
    return not failures, observable_failure


def trial_offset(case, trial):
    field = 'interval_ps' if case.kind == 'clock' else 'offset_ps'
    value = trial.get('evidence', {}).get(field)
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError(f'Missing or invalid measured {field} in search history')
    return value


def verify_bracket(store, case, result):
    """Replay the frozen bisection against the complete ordered evidence."""
    if case.kind not in ('setup', 'hold', 'clock'):
        return
    trace = result.get('trials')
    if not trace:
        raise ValueError('Unfinished search: empty trial history')
    if (not isinstance(trace, list) or any(not isinstance(key, str) for key in trace)
            or len(set(trace)) != len(trace) or any(key not in store.observations for key in trace)):
        raise ValueError('Search history has duplicate or missing observations')
    trials = [store.observations[key] for key in trace]
    if any(type(trial.get('passed')) is not bool for trial in trials):
        raise ValueError('Search trial lacks observed passing or failing verdict')
    offsets = [trial_offset(case, trial) for trial in trials]
    earliest_pass = min((offset for offset, trial in zip(offsets, trials) if trial['passed']), default=math.inf)
    latest_fail = max((offset for offset, trial in zip(offsets, trials) if not trial['passed']), default=-math.inf)
    if earliest_pass <= latest_fail:
        raise ValueError('Contradictory search history: observed pass at or below a failure')
    ordered = iter(zip(trace, offsets, trials))
    by_offset = {}

    def passes(offset):
        entry = next(ordered, None)
        if entry is None or abs(entry[1] - offset) > TIME_TOLERANCE_PS:
            raise ValueError('Search history differs from the ordered bisection offsets')
        identity, _, trial = entry
        plan = sweep.plan_for(store.contract, case, offset)
        if case.kind == 'clock':
            passed, observable_failure = clock_verdict(store.contract, plan, trial['evidence'])
        else:
            passed = sweep.probe_verdict(store.contract, plan, trial['evidence'])
            observable_failure = not passed
        if passed is not trial['passed']:
            raise ValueError('Search verdict differs from the observed readback')
        by_offset[offset] = (identity, observable_failure)
        return passed

    bounds = bisect_constraint(passes, *sweep.search_range(case))
    if next(ordered, None) is not None:
        raise ValueError('Search history contains trials after the final bracket')
    if any(result.get(key) != value for key, value in bounds.items()):
        raise ValueError('Unfinished search or bracket bounds differ from the measured history')
    fail_piece, observable_failure = by_offset[bounds['fail_ps']]
    if result.get('fail_piece') != fail_piece or result.get('pass_piece') != by_offset[bounds['pass_ps']][0]:
        raise ValueError('Search endpoint labels differ from the measured history')
    if not observable_failure:
        raise ValueError('Clock bracket lacks an observable electrical failure')


def timing_ngspice(directory, name, *, timeout):
    sweep.ngspice(directory, name, timeout=timeout, omp_thread_limit=1)


class PilotStore(sweep.Store):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The shared Store calls its module's launcher directly. Bind that
        # method to a pilot-local launcher without changing shared state.
        trial = sweep.Store.trial
        self._store_trial = FunctionType(trial.__code__, dict(trial.__globals__, ngspice=timing_ngspice),
                                         argdefs=trial.__defaults__, closure=trial.__closure__)

    def trial(self, case, offset=None, *, independent=False, prior_trials=None):
        piece = self._store_trial(self, case, offset, independent=independent, prior_trials=prior_trials)
        if case.kind == 'clock':
            plan = sweep.plan_for(self.contract, case, offset)
            passed, _ = clock_verdict(self.contract, plan, piece['evidence'])
            if (abs(trial_offset(case, piece) - offset) > TIME_TOLERANCE_PS
                    or passed is not piece['passed']):
                raise ValueError('Clock trial differs from the measured interval or readback')
        return piece


def measured_case(store, case):
    try:
        result = sweep.run_case(store, case)
        verify_bracket(store, case, result)
        if case.kind == 'replay':
            verify_bracket(store, sweep.Case(**result['primary_case']), result['primary'])
    except sweep.ProbeInterrupted as exc:
        return dict(case=asdict(case), status='refused', interrupted=True, error=str(exc))
    except (sweep.SliceComplete, ValueError) as exc:
        return dict(case=asdict(case), status='refused', error=str(exc) or 'Unfinished search',
                    **getattr(exc, 'details', {}))
    return dict(result, status='pass')


def resources(directory):
    return set(directory.rglob('resources.json'))


def attempt_receipts(directory, paths):
    return {path.relative_to(directory).as_posix(): sweep.digest(path.read_bytes()) for path in paths}


def bytes_saved(directory):
    return sum(path.stat().st_size for path in directory.rglob('*') if path.is_file())


def launch_stats(paths):
    samples = {path: sweep.read_json(path) for path in sorted(paths)}
    failed = sum(row['exit_status'] != 0 or bool(sweep.simulation_errors(path.with_name('spice.log')))
                 for path, row in samples.items())
    return dict(launches=len(samples), failed_launches=failed,
                transient_seconds=sum(row['wall_s'] for row in samples.values()),
                peak_rss_kib=max((row['peak_rss_kib'] for row in samples.values()), default=0))


def timed_case(store, case):
    previous = resources(store.root)
    initial_count = store.launched
    start = time.monotonic()
    result = measured_case(store, case)
    elapsed = time.monotonic() - start
    fresh = resources(store.root) - previous
    if len(fresh) != store.launched - initial_count:
        raise ValueError(f'{case.label}: resource receipts differ from simulator launch count')
    refused = result['status'] == 'refused'
    if sweep.case_path(store.root, case, refused=not refused).exists():
        raise ValueError(f'{case.label}: conflicting pass and refusal receipts')
    receipt = {name: value for name, value in result.items() if name != 'status'}
    receipt.update(elapsed_s=elapsed, attempt_receipts=attempt_receipts(store.root, fresh))
    metrics = launch_stats(fresh)
    sweep.save_case(sweep.case_path(store.root, case, refused=refused), receipt, case.label)
    return dict(result, elapsed_s=elapsed, **metrics)


def samples(contract, shards):
    """Use actual planned cases, including an overload and a separate replay."""
    width = contract.data['bits_per_word']
    last = f'DIN[{width-1}]'
    far = contract.data['words'] - 1
    max_load = sweep.max_load_ff(contract)
    for corner in sweep.CORNERS_ORDER:
        reads = shards[f'read-{corner}']
        yield f'read-{corner}', [next(case for case in reads if case.row == far and
                                     (case.clock_ps, case.load_ff) == point)
                                 for point in ((20, 2), (160, max_load), (160, sweep.GRID.loads_ff[-1]))]
        power = shards[f'power-{corner}']
        yield f'power-{corner}', [next(case for case in power if case.kind == kind)
                                  for kind in ('standby', 'capacitance')]
        if corner in ('tt', 'ss'):
            name = f'write-{corner}-r{far}-h0-din{width-1}-write'
            yield name, [next(case for case in shards[name] if case.kind == kind and case.pin == last
                              and case.direction == 'rise' and (case.clock_ps, case.data_ps) == (20, 20))
                         for kind in ('setup', 'hold')]
    name = f'clock-ss-r{far}-period-write-write'
    yield name, [next(case for case in shards[name] if case.clock_ps == 20)]
    yield 'replay-tt', [next(case for case in shards['replay-tt'] if case.mode == 'on-grid' and case.pin == 'read'),
                        next(case for case in shards['replay-tt'] if case.mode == 'between-grid'
                             and case.pin == 'setup-pass')]


def read_receipt(path):
    try:
        return sweep.read_json(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f'Cannot read saved receipt {path.name}: {exc}') from exc


def verify_read_attempts(directory, case, bindings, probe, available, verified):
    if not isinstance(bindings, dict) or not bindings.keys() <= available.keys():
        raise ValueError(f'{case.label}: missing or invalid attempt resource receipt')
    paths = {available[name] for name in bindings}
    if probe not in paths or paths & verified:
        raise ValueError(f'{case.label}: attempt resource receipts differ from the verified read probe')
    try:
        if bindings != attempt_receipts(directory, paths):
            raise ValueError(f'{case.label}: attempt resource receipt digest differs')
        # Interrupted launches remain in the store's temporary probe directories.
        for path in paths - {probe}:
            attempt = path.parent
            status = read_receipt(path).get('exit_status')
            if (attempt.parent != directory/'pieces' or not attempt.name.startswith('.probe-')
                    or type(status) is not int or status >= 0
                    or any((attempt/name).read_bytes() != (probe.parent/name).read_bytes()
                           for name in ('bench.cir', 'stimulus.json'))):
                raise ValueError(f'{case.label}: interrupted attempt differs from the verified read probe')
        return paths, launch_stats(paths)
    except OSError as exc:
        raise ValueError(f'{case.label}: cannot read saved attempt evidence: {exc}') from exc


def verify_cases(directory, contract, inputs, binary, name, cases, records, *, complete=True):
    if not isinstance(records, list) or len(records) != len(cases):
        raise ValueError(f'{name}: checkpoint case count differs from the expected cases')
    store = PilotStore(directory, contract, inputs, collecting=True)
    verified_receipts, verified_resources = set(), set()
    available = {path.relative_to(directory).as_posix(): path for path in resources(directory)}
    for case, record in zip(cases, records, strict=True):
        passing = sweep.case_path(directory, case)
        refused = sweep.case_path(directory, case, refused=True)
        paths = [path for path in (passing, refused) if path.is_file()]
        if len(paths) != 1:
            raise ValueError(f'{case.label}: missing or conflicting case receipts')
        path, = paths
        saved = read_receipt(path)
        if not isinstance(saved, dict):
            raise ValueError(f'{case.label}: invalid case receipt')
        elapsed = saved.pop('elapsed_s', None)
        bindings = saved.pop('attempt_receipts', None)
        verified_receipts.add(path)
        previous = store.verified_ids | store.verified_refusals
        try:
            actual = measured_case(store, case)
        except OSError as exc:
            raise ValueError(f'{case.label}: cannot read saved probe evidence: {exc}') from exc
        verdict = 'pass' if path == passing else 'refused'
        expected_receipt = {key: value for key, value in actual.items() if key != 'status'}
        if actual['status'] != verdict or sweep.canonical(saved) != sweep.canonical(expected_receipt):
            raise ValueError(f'{case.label}: saved case differs from reconstructed verdict or evidence')
        if store.binaries != {binary}:
            raise ValueError(f'{case.label}: saved simulator binary digest differs from the verified binary')
        probes = [directory/folder/identity/'resources.json'
                  for folder, identities in (('pieces', store.verified_ids), ('refusals', store.verified_refusals))
                  for identity in identities - previous]
        if len(probes) != 1:
            raise ValueError(f'{case.label}: missing or unexpected verified read probe')
        fresh, metrics = verify_read_attempts(directory, case, bindings, probes[0], available, verified_resources)
        verified_resources.update(fresh)
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError(f'{case.label}: invalid elapsed time in case receipt')
        if not isinstance(record, dict) or record.get('elapsed_s') != elapsed:
            raise ValueError(f'{case.label}: checkpoint elapsed time differs from the case receipt')
        # Each sequential simulator receipt rounds wall time to the nearest millisecond.
        if elapsed + .0005 * metrics['launches'] < metrics['transient_seconds']:
            raise ValueError(f'{case.label}: elapsed time is below sequential simulator time')
        expected = dict(actual, elapsed_s=elapsed, **metrics)
        if sweep.canonical(record) != sweep.canonical(expected):
            raise ValueError(f'{case.label}: checkpoint case differs from reconstructed verdict or launch counters')
    if complete:
        receipts = {path for folder in ('cases', 'refused-cases') for path in (directory/folder).glob('*.json')}
        if receipts != verified_receipts or set(available.values()) != verified_resources:
            raise ValueError(f'{name}: unexpected case or resource receipts')
        sweep.require_verified_pieces(store, name)
    return store.reused


def verify_checkpoint(path, binding, fields):
    checkpoint = read_receipt(path)
    if (not isinstance(checkpoint, dict) or checkpoint.keys() != fields | {'binding', 'cases'}
            or sweep.canonical(checkpoint['binding']) != sweep.canonical(binding)):
        raise ValueError(f'{path.name}: checkpoint binding or fields differ from the selected shard')
    return checkpoint


def tt_slice(directory, contract, inputs, binary, name, cases, phase):
    binding = dict(master=contract.data['master'], shard=name, cases=[asdict(case) for case in cases],
                   freeze_sha256=sweep.digest(sweep.canonical(sweep.freeze(contract, inputs, sweep.inventory(contract)))),
                   ngspice_binary_sha256=sweep.require_binary_sha256(binary))
    stopped_path, resumed_path = directory/'stopped.json', directory/'resumed.json'
    if phase == 'stop':
        if directory.exists():
            raise ValueError('The selected-master shard already has a stop checkpoint')
        staged = Path(mkdtemp(dir=directory.parent, prefix=f'.{name}-stop-'))
        store = PilotStore(staged, contract, inputs, limit=1, binary=binary)
        first = timed_case(store, cases[0])
        stopped = dict(binding=binding, cases=[first], launched=store.launched, reused=store.reused)
        if first.get('interrupted'):
            first['error'] += f' Retry stop. Simulator logs were saved in {staged}.'
            return stopped
        try:
            store.trial(cases[1])
        except sweep.SliceComplete:
            pass
        else:
            raise ValueError('The selected-master shard ignored its launch limit')
        sweep.atomic_json(staged/stopped_path.name, stopped)
        staged.rename(directory)
        return stopped

    if phase == 'resume' and resumed_path.exists():
        raise ValueError('The selected-master shard has already resumed')
    stopped = verify_checkpoint(stopped_path, binding, {'launched', 'reused'})
    reuse = verify_cases(directory, contract, inputs, binary, name, cases[:1], stopped['cases'],
                         complete=phase == 'resume')
    if (type(stopped['launched']) is not int or stopped['launched'] != 1
            or type(stopped['reused']) is not int or stopped['reused'] != 0):
        raise ValueError('Stop checkpoint launch or reuse counters differ from the verified slice')

    def verify_resume(work, resumed):
        records = resumed['cases']
        verify_cases(work, contract, inputs, binary, name, cases, records)
        if (sweep.canonical(records[:1]) != sweep.canonical(stopped['cases'])
                or sweep.canonical([resumed['launched'], resumed['reused']]) !=
                sweep.canonical([sum(record['launches'] for record in records[1:]), reuse])):
            raise ValueError('Resume checkpoint launch or reuse counters or stopped case differ from verification')

    if phase == 'resume':
        # Keep the stopped shard intact until all new receipts pass verification.
        scratch = Path(mkdtemp(dir=directory.parent, prefix=f'.{name}-resume-'))
        staged = scratch/name
        try:
            copytree(directory, staged)
            store = PilotStore(staged, contract, inputs, binary=binary)
            resumed = dict(binding=binding, cases=list(stopped['cases']), launched=0, reused=reuse)
            for case in cases[1:]:
                record = timed_case(store, case)
                resumed['cases'].append(record)
                resumed['launched'] = store.launched
                if record.get('interrupted'):
                    record['error'] += f' Retry resume. Simulator logs were saved in {staged}.'
                    return resumed
            verify_resume(staged, resumed)
            sweep.atomic_json(staged/resumed_path.name, resumed)
        except (OSError, ValueError) as exc:
            raise ValueError(f'{exc}. Staged diagnostics were saved in {staged}.') from exc
        backup = scratch/'stopped'
        directory.rename(backup)
        try:
            staged.rename(directory)
        except BaseException:
            backup.rename(directory)
            raise
        # Keep only failed staging trees after the verified replacement.
        rmtree(scratch)
        return resumed

    resumed = verify_checkpoint(resumed_path, binding, {'launched', 'reused'})
    verify_resume(directory, resumed)
    return dict(stopped=dict(launched=stopped['launched'], reused=stopped['reused']),
                resumed=dict(launched=resumed['launched'], reused=resumed['reused']),
                verified_reuse=reuse == 1), resumed['cases']


def time_shard(work, contract, inputs, binary, sample, *, phase=None):
    name, cases = sample
    directory = work/name
    if phase not in (None, 'stop', 'resume', 'collect') or (phase and name != 'read-tt'):
        raise ValueError('Stop, resume and collect phases are for the TT read shard')
    if name == 'read-tt':
        if phase in ('stop', 'resume'):
            return tt_slice(directory, contract, inputs, binary, name, cases, phase)
        if phase is None:
            if not directory.exists():
                stopped = tt_slice(directory, contract, inputs, binary, name, cases, 'stop')
                if not directory.exists():
                    return dict(shard=name, **stopped)
            if not (directory/'resumed.json').exists():
                resumed = tt_slice(directory, contract, inputs, binary, name, cases, 'resume')
                if not (directory/'resumed.json').exists():
                    return dict(shard=name, **resumed)
        resume, records = tt_slice(directory, contract, inputs, binary, name, cases, 'collect')
    else:
        directory.mkdir()
        store = PilotStore(directory, contract, inputs, binary=binary)
        records = [timed_case(store, case) for case in cases]
        resume = None
    report = dict(shard=name, cases=records, bytes_saved=bytes_saved(directory), stop_resume=resume)
    sweep.atomic_json(directory/'timing.json', report)
    return report


def projection(shards, records, processes):
    """Project from completed cases and keep refusals and sample sizes visible."""
    population = Counter(case.kind for group in shards.values() for case in group)
    measured = defaultdict(list)
    for record in records:
        measured[record['case']['kind']].append(record)
    by_class = {}
    for kind, planned in population.items():
        rows = measured[kind]
        passed = [row for row in rows if row['status'] == 'pass']
        seconds = mean(row['elapsed_s'] for row in passed) if passed else None
        by_class[kind] = dict(
            inventory_cases=planned, sampled_cases=len(rows), completed_cases=len(passed),
            refused_cases=len(rows) - len(passed), launches=sum(row['launches'] for row in rows),
            failed_launches=sum(row['failed_launches'] for row in rows),
            transient_seconds=sum(row['transient_seconds'] for row in rows),
            elapsed_seconds=sum(row['elapsed_s'] for row in rows),
            peak_rss_kib=max((row['peak_rss_kib'] for row in rows), default=0),
            bracket_lengths=[len(row['trials']) for row in passed if 'fail_piece' in row],
            bracket_widths_ps=[row['pass_ps'] - row['fail_ps'] for row in passed if 'fail_piece' in row],
            seconds_per_completed_case=seconds,
            launches_per_completed_case=mean(row['launches'] for row in passed) if passed else None,
            projected_process_hours=planned*seconds/3600 if seconds is not None else None,
        )
    rates = [row['projected_process_hours'] for row in by_class.values()]
    known = sum(rate for rate in rates if rate is not None)
    complete = all(row['completed_cases'] and not row['refused_cases'] for row in by_class.values())
    return dict(by_class=by_class, processes=processes, known_process_hours=known,
                process_hours=known if complete else None,
                ideal_known_wall_hours=known/processes,
                ideal_wall_hours=known/processes if complete else None,
                covers_all_classes=complete,
                excludes=['routed-core qualification per shard', 'queue wait and scheduling imbalance',
                          'dedicated closed-cycle power', 'additional rows and histories'])


def run_feasibility(work, contract, inputs, binary, *, tt_read_phase=None):
    if tt_read_phase in (None, 'stop'):
        work.mkdir(exist_ok=tt_read_phase == 'stop')
    shards = sweep.inventory(contract)
    frozen = sweep.freeze(contract, inputs, shards)
    inventory = {name: [asdict(case) for case in cases] for name, cases in shards.items()}
    numbering = json.loads(inputs['tt'].numbering)
    for name, data in (('freeze.json', frozen), ('inventory.json', inventory), ('rc-numbering.json', numbering)):
        path = work/name
        if tt_read_phase in ('resume', 'collect') or path.exists():
            if sweep.canonical(read_receipt(path)) != sweep.canonical(data):
                raise ValueError(f'{name}: saved timing inputs differ from the selected master')
        else:
            sweep.atomic_json(path, data)
    processes = job_budget()
    if tt_read_phase:
        tt = next(sample for sample in samples(contract, shards) if sample[0] == 'read-tt')
        reports = [time_shard(work, contract, inputs, binary, tt, phase=tt_read_phase)]
    else:
        with ThreadPoolExecutor(max_workers=processes) as pool:
            reports = list(pool.map(partial(time_shard, work, contract, inputs, binary), samples(contract, shards)))
    records = [row for report in reports for row in report['cases']]
    return dict(inventory_cases=sum(map(len, shards.values())), inventory_shards=len(shards),
                sampled_shards=reports, refused_cases=sum(row['status'] == 'refused' for row in records),
                forecast=projection(shards, records, processes))
