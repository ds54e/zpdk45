#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reconstruct the routed SRAM coverage and bounds from collected public-port traces."""
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextvars import ContextVar
import ctypes
from functools import partial
from itertools import islice, product
import math
import multiprocessing
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory, mkdtemp

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, job_budget, main
from checks.sram.timing.inputs import accepted_handoff, resolve_release
from generators.sram.contract import load_contract
from generators.sram.liberty_release import regenerate_release
from generators.sram.timing.replay_evidence import grid_neighbors
from generators.sram.timing.sweep import (
    Case, CaseRefusal, GRID, MissingPiece, PAIRS, Store, atomic_json, canonical, case_path,
    case_refusal, compare_replay, digest, freeze, handoff, inventory, max_load_ff, probe_key, qualification_paths,
    read_json, replay_target, require_binary_sha256, require_verified_pieces, run_case, search_range,
)


# The reducer can set the collection job budget without changing the
# environment for other callers.
collection_jobs = ContextVar('collection_jobs', default=None)
_shard_runner = None


def _init_shard_runner(parent_pid, runner, shared_args):
    global _shard_runner
    if sys.platform.startswith('linux'):
        # A forked process inherits the parent's output locks. Tie its lifetime
        # to the parent even when the parent cannot run its cleanup handlers.
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
        prctl.restype = ctypes.c_int
        PR_SET_PDEATHSIG = 1
        if prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
            errno = ctypes.get_errno()
            raise OSError(errno, f'Cannot set shard process parent-death signal: {os.strerror(errno)}')
        if os.getppid() != parent_pid:
            os._exit(1)
    os.environ['OMP_THREAD_LIMIT'] = '1'
    sys.dont_write_bytecode = True
    _shard_runner = partial(runner, *shared_args)


def _run_shard(item):
    return _shard_runner(*item)


def _abort_shard_pool(pool):
    # Python 3.12 has no public API to stop running pool processes.
    processes = tuple(pool._processes.values())
    for process in processes:
        process.kill()
    # A process killed mid-send can leave a partial result. Closing the parent's
    # writer lets the manager see EOF once the child processes close their copies.
    pool._result_queue._writer.close()
    pool.shutdown(wait=True, cancel_futures=True)
    for process in processes:
        process.join()  # Also reap processes started before a failed pool launch.


def ordered_shard_results(runner, items, jobs=None, *, shared_args=()):
    """Run independent shard checks and return results in the input order."""
    items = tuple(items)
    if jobs is None:
        jobs = job_budget()
    if jobs <= 1 or len(items) <= 1:
        return [runner(*shared_args, *item) for item in items]

    entries = iter(enumerate(items))
    results = [None] * len(items)
    # These batch checks start from single-threaded callers. Fork shares the
    # immutable contract and handoff inputs, which need not cross the task queue.
    pool = ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context('fork'),
                               initializer=_init_shard_runner, initargs=(os.getpid(), runner, shared_args))
    try:
        # Deliver Ctrl-C to the parent after the initial submit has registered
        # every forked child. The children inherit the blocked signal.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            active = {pool.submit(_run_shard, item): index for index, item in islice(entries, jobs)}
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in sorted(done, key=active.__getitem__):
                index = active.pop(future)
                try:
                    results[index] = future.result()
                except Exception:
                    # Stop submitting work immediately, but allow an earlier
                    # failed shard to supply the canonical error before aborting
                    # the pool and handing scratch cleanup back to the caller.
                    for pending, position in active.items():
                        if position > index:
                            pending.cancel()
                    for earlier in sorted(active, key=active.__getitem__):
                        if active[earlier] < index:
                            earlier.result()
                    raise
            active.update((pool.submit(_run_shard, item), index)
                          for index, item in islice(entries, len(done)))
    except BaseException:
        _abort_shard_pool(pool)
        raise
    else:
        pool.shutdown(wait=True)
    return results


def ordered(low, high, label):
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (low, high)):
        raise ValueError(f'Non-finite {label} bounds')
    if low > high:
        raise ValueError(f'Inverted {label} bounds')


def check_bracket(result):
    lo, hi = result['fail_ps'], result['pass_ps']
    ordered(lo, hi, 'constraint')
    if (not 0 < hi-lo <= 1 or result['resolution_ps'] != 1 or result['pass_piece'] == result['fail_piece']
            or not {result['pass_piece'], result['fail_piece']} <= set(result['trials'])):
        raise ValueError('Failed constraint bracket')


def neighbor_read_timing(values):
    edge, delay, transition = (values.get(key) for key in
                               ('neighbor_edge', 'neighbor_delay_ps', 'neighbor_transition_ps'))
    if edge is None and delay is None and transition is None:
        return None
    if edge not in ('rise', 'fall') or any(
            type(value) not in (int, float) or not math.isfinite(value) or value <= 0
            for value in (delay, transition)):
        raise ValueError('Corrupted following-read propagation sample')
    return edge, delay, transition


def summarize(rows, contract):
    """Select actual observations, retaining every winning history and receipt."""
    reads = defaultdict(list)
    constraints = defaultdict(list)
    clock_limits = defaultdict(list)
    minimum_period = defaultdict(list)
    write_only_periods = defaultdict(list)
    select_limits = defaultdict(list)
    power = []
    energy = []
    select = next(port['name'] for port in contract.data['ports_in_order'] if port['role'] == 'select')
    following = contract.data['version'] != 1
    for row in rows:
        case = row['case']
        if case['kind'] == 'read':
            for access, value in row['evidence'].get('energy_fj', {}).items():
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError('Non-finite access energy')
                energy.append(dict(case=case, access=access, energy_fj=value, piece=row['piece']))
            for pin, values in row['evidence']['timing'].items():
                point = (case['clock_ps'], case['load_ff'])
                for quantity in ('delay_ps', 'transition_ps'):
                    value = values[quantity]
                    if not math.isfinite(value) or value <= 0:
                        raise ValueError('Corrupted propagation sample value')
                    key = (case['corner'], pin, values['edge'], *point, quantity)
                    entry = dict(value=value, case=case, piece=row['piece'])
                    if following:
                        entry['phase'] = 'target'
                    reads[key].append(entry)
                if following:
                    neighbor = neighbor_read_timing(values)
                    if neighbor is None:
                        continue
                    edge, delay, transition = neighbor
                    for quantity, value in (('delay_ps', delay), ('transition_ps', transition)):
                        key = (case['corner'], pin, edge, *point, quantity)
                        reads[key].append(dict(value=value, case=case, piece=row['piece'], phase='neighbor'))
        elif case['kind'] in ('setup', 'hold', 'clock'):
            check_bracket(row)
            key = tuple(case[k] for k in ('corner', 'kind', 'pin', 'mode', 'direction', 'clock_ps', 'data_ps'))
            entry = dict(value=row['pass_ps'], case=case, piece=row['pass_piece'])
            constraints[key].append(entry)
            if case['kind'] == 'clock':
                clock_point = (case['corner'], case['pin'], case['clock_ps'])
                if case['pin'] == 'minimum_period':
                    entry.update(fail_ps=row['fail_ps'], fail_piece=row['fail_piece'])
                    if 'read' not in case['mode'].split('/'):
                        write_only_periods[clock_point].append(entry)
                        continue
                    minimum_period[(case['corner'],)].append(entry)
                clock_limits[clock_point].append(entry)
            elif case['pin'] == select:
                select_limits[(case['corner'], case['kind'], case['direction'],
                               case['clock_ps'], case['data_ps'])].append(entry)
        elif case['kind'] in ('capacitance', 'standby'):
            for field in ('capacitance_ff',) if case['kind'] == 'capacitance' else ('standby_ua', 'leakage_uw'):
                value = row['evidence'][field]
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f'Invalid {field} measurement')
            power.append(row)
    bounds = []
    max_load = max_load_ff(contract)
    for key, group in sorted(reads.items()):
        low, high = (func(group, key=lambda item: item['value']) for func in (min, max))
        ordered(low['value'], high['value'], 'propagation')
        bounds.append(dict(point=key, earliest=low, latest=high, beyond_maximum_load=key[4] > max_load))
    def restrictive(groups):
        return [dict(point=key, most_restrictive=max(group, key=lambda item: item['value']))
                for key, group in sorted(groups.items())]

    return dict(propagation=bounds, constraints=restrictive(constraints),
                clock_limits=restrictive(clock_limits), minimum_period=restrictive(minimum_period),
                write_only_periods=restrictive(write_only_periods), select_limits=restrictive(select_limits),
                power=power, access_energy=energy)


def compare_case(path, actual):
    if not path.is_file():
        raise MissingPiece(f'Missing completed case {actual["case"]}')
    stored = read_json(path)
    if 'fail_ps' in stored:
        check_bracket(stored)
    if stored != actual:
        raise ValueError(f'Corrupted sample value or bracket in {path.name}')


def inventory_errors(expected, actual):
    missing = expected.keys() - actual.keys()
    extra = actual.keys() - expected.keys()
    if missing or extra:
        raise ValueError(f'Missing or unexpected shard: {sorted(missing | extra)}')
    for name, value in expected.items():
        if value != actual[name]:
            label = 'write pin/mode inventory' if name.startswith('write-') else 'measurement point inventory'
            raise ValueError(f'Missing or changed {label} in {name}')


def verify_freeze(reference, current):
    inventory_errors(reference['inventory'], current['inventory'])
    if reference['contract'] != current['contract']:
        raise ValueError('Stale contract digest')
    if reference['inputs'].keys() != current['inputs'].keys():
        raise ValueError('Missing or unexpected corner in qualified handoff')
    for corner, identities in reference['inputs'].items():
        if identities.keys() != current['inputs'][corner].keys():
            raise ValueError(f'Missing input identity at {corner}')
        for component, value in identities.items():
            if current['inputs'][corner][component] != value:
                raise ValueError(f'Stale {component} digest at {corner}')


def first_missing_key(contract, case, inputs):
    # The first endpoint is known before a search. Interior keys are determined
    # by verified fail/pass verdicts and cannot be inferred for an absent shard.
    requested = replay_target(contract, case) if case.kind == 'replay' else case
    offset = None if requested.kind in ('read', 'capacitance', 'standby') else search_range(requested)[0]
    key = probe_key(contract, inputs, requested, offset)
    return dict(case=case.label, next_piece=digest(canonical(key)), offset_ps=offset)


def check_saved_assembly(saved, rebuilt, contract):
    if 'bounds' not in saved:
        return
    for record in saved['bounds']['propagation']:
        ordered(record['earliest']['value'], record['latest']['value'], 'propagation')
    expected = summarize(saved['samples'], contract)
    # Reopen assemblies saved before the period summaries were introduced.
    period_fields = ('minimum_period', 'write_only_periods')
    if all(not expected[field] and field not in saved['bounds'] for field in period_fields):
        for field in period_fields:
            del expected[field]
    if canonical(saved['bounds']) != canonical(expected):
        raise ValueError('Stored bounds differ from the measured samples')
    current = {canonical(row['case']): row for row in rebuilt['samples']}
    for row in saved['samples']:
        case = canonical(row['case'])
        if case in current and current[case] != row:
            raise ValueError('Corrupted sample value in stored assembly')


def collect_samples(root, frozen_path, core=None, qualification=None):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    report = root/'collection.json'
    saved = read_json(report) if report.exists() else {}
    # Invalidate any earlier assembly before checking the current inputs.
    atomic_json(report, dict(complete=False, provisional=True, state='checking'))
    try:
        contract = load_contract()
        summary = _collect(root, read_json(frozen_path), core, qualification, contract)
        check_saved_assembly(saved, summary, contract)
    except Exception as exc:
        atomic_json(report, dict(complete=False, provisional=True, error=str(exc)))
        raise
    atomic_json(report, summary)
    print(f'{summary["completed_cases"]}/{summary["expected_cases"]} cases verified; details in {report}')
    return summary


def verify_replays(rows, bounds, contract, expected_reads, endpoints):
    """Check on-grid references and the envelopes surrounding off-grid replays."""
    samples = {Case(**row['case']): row for row in rows}
    propagation = {tuple(bound['point']): bound for bound in bounds['propagation']}
    reads = Counter((case.corner, case.clock_ps, case.load_ff) for case in samples if case.kind == 'read')

    def check_envelope(pin, edge, quantity, value, points, label):
        adjacent = []
        for corner, slew, load in points:
            point = (corner, pin, edge, slew, load, quantity)
            bound = propagation.get(point)
            if bound is None:
                raise ValueError(f'{label}: missing propagation bound at {point}')
            adjacent.append(bound)
        low = min(row['earliest']['value'] for row in adjacent)
        high = max(row['latest']['value'] for row in adjacent)
        if not low <= value <= high:
            raise ValueError(f'{label} {pin} {quantity} outside [{low}, {high}] ps')

    checks, refused = [], []
    for case, replay in samples.items():
        if case.kind != 'replay':
            continue
        primary = replay_target(contract, case)
        try:
            if case.mode == 'on-grid':
                if primary not in samples:
                    continue
                reference = samples[primary]
                if primary.kind == 'read':
                    if replay['primary_piece'] != reference['piece']:
                        raise ValueError('Same-stimulus on-grid read key differs from collected samples')
                    compare_replay(contract, dict(passed=True, evidence=reference['evidence']), replay)
                else:
                    if replay['primary'] != reference:
                        raise ValueError('On-grid constraint fail/pass bracket disagrees with collected samples')
                    compare_replay(contract, endpoints[replay['primary_piece']], replay)
            elif primary.kind == 'read':
                slews = grid_neighbors(primary.clock_ps, GRID.slews_ps)
                loads = grid_neighbors(primary.load_ff, tuple(x for x in GRID.loads_ff if x <= max_load_ff(contract)))
                points = [(case.corner, slew, load) for slew, load in product(slews, loads)]
                if any(not expected_reads[point] or reads[point] != expected_reads[point] for point in points):
                    continue
                for pin, bit in replay['evidence']['timing'].items():
                    for quantity in ('delay_ps', 'transition_ps'):
                        check_envelope(pin, bit['edge'], quantity, bit[quantity], points, 'Between-grid')
                    if contract.data['version'] != 1:
                        neighbor = neighbor_read_timing(bit)
                        if neighbor is not None:
                            edge, delay, transition = neighbor
                            for quantity, value in (('delay_ps', delay), ('transition_ps', transition)):
                                check_envelope(pin, edge, quantity, value, points, 'Between-grid neighbor')
            else:
                diagonal = [(clock, data) for clock, data in PAIRS if clock == data]
                lower, upper = grid_neighbors(primary.clock_ps, tuple(clock for clock, _ in diagonal))
                neighbors = [Case(**dict(replay['primary_case'], clock_ps=slew, data_ps=slew))
                             for slew in (lower, upper)]
                if any(neighbor not in samples for neighbor in neighbors):
                    continue
                low = min(samples[neighbor]['fail_ps'] for neighbor in neighbors)
                high = max(samples[neighbor]['pass_ps'] for neighbor in neighbors)
                if not low <= replay['primary']['fail_ps'] <= replay['primary']['pass_ps'] <= high:
                    raise ValueError(f'Between-grid constraint bracket outside [{low}, {high}] ps')
        except ValueError as exc:
            refused.append(dict(shard=f'replay-{case.corner}', case=case.label, reason=str(exc)))
        else:
            checks.append(case.label)
    return checks, refused


def _collect_shard(root, reference, inputs, contract, referenced, diagnostics, name, cases):
    directory = root / name
    if not (directory / 'freeze.json').is_file():
        absent = dict(shard=name, cases=[first_missing_key(contract, case, inputs) for case in cases],
                      reason='Missing shard')
        return name, [absent], [], [], 0, set(), {}
    verify_freeze(reference, read_json(directory / 'freeze.json'))
    quals = qualification_paths(directory)
    if not quals:
        raise ValueError(f'{name}: missing routed-core qualification')
    work = diagnostics / name
    work.mkdir()
    qualified_binaries = set()
    for qual in quals:
        record = read_json(qual)
        qualified = handoff(qual.parent, record, contract, work)
        # The inventory is independent of the qualification. Its digest was
        # rebuilt once before any shard checks and compared with the reference.
        current = dict(freeze(contract, qualified, {}), inventory=reference['inventory'])
        verify_freeze(reference, current)
        qualified_binaries.add(require_binary_sha256(record.get('ngspice_binary_sha256')))
    store = Store(directory, contract, inputs, collecting=True)
    missing, refused, rows, endpoints = [], [], [], {}
    expected_receipts = set()
    for case in cases:
        path = case_path(directory, case)
        refusal_path = case_path(directory, case, refused=True)
        try:
            result = run_case(store, case)
            compare_case(path, result)
        except MissingPiece as exc:
            if refusal_path.exists():
                raise ValueError(f'{case.label}: refusal receipt has missing probe evidence') from exc
            missing.append(dict(shard=name, case=case.label, reason=str(exc), **exc.details))
        except CaseRefusal as exc:
            if path.exists():
                raise ValueError(f'{case.label}: passing receipt has refused probe evidence') from exc
            receipt = case_refusal(case, exc)
            if refusal_path.is_file():
                if read_json(refusal_path) != receipt:
                    raise ValueError(f'{case.label}: changed case refusal receipt') from exc
                expected_receipts.add(refusal_path)
            refused.append(dict(shard=name, case=case.label, reason=str(exc), receipt=receipt))
        else:
            expected_receipts.add(path)
            rows.append(result)
            if case in referenced:
                for endpoint in ('fail_piece', 'pass_piece'):
                    identity = result[endpoint]
                    endpoints[identity] = store.observations[identity]
    for folder in ('cases', 'refused-cases'):
        extra = set((directory / folder).glob('*.json')) - expected_receipts
        if extra:
            raise ValueError(f'{name}: unexpected or unsupported case receipt {min(extra).name}')
    require_verified_pieces(store, name)
    unqualified = store.binaries - qualified_binaries
    if unqualified:
        raise ValueError(f'{name}: piece ngspice binary SHA-256 has no matching qualification: {min(unqualified)}')
    return name, missing, refused, rows, store.reused, store.binaries, endpoints


def _collect(root, reference, core, qualification, contract, *, jobs=None):
    shards = inventory(contract)
    if core is None and qualification is None:
        copied = next((path for name in shards for path in qualification_paths(root/name)), None)
        if copied is not None:
            core, qualification = copied.parent, copied
        else:
            core = ROOT/'build/checks/sram/core'
            qualification = ROOT/'build/checks/sram/core.json'
    if core is None or qualification is None:
        raise ValueError('Supply both the core directory and qualification receipt')
    expected_reads = Counter((case.corner, case.clock_ps, case.load_ff)
                             for cases in shards.values() for case in cases if case.kind == 'read')
    replay_cases = [case for cases in shards.values() for case in cases if case.kind == 'replay']
    referenced = {replay_target(contract, case) for case in replay_cases
                  if case.mode == 'on-grid' and case.pin != 'read'}
    with TemporaryDirectory(prefix='.sram-collect-', dir=root) as temporary:
        diagnostics = Path(temporary)
        inputs = handoff(core, read_json(qualification), contract, diagnostics)
        verify_freeze(freeze(contract, inputs, shards), reference)

        results = ordered_shard_results(_collect_shard, shards.items(),
                                        collection_jobs.get() if jobs is None else jobs,
                                        shared_args=(root, reference, inputs, contract, referenced, diagnostics))

    missing, refused, rows = [], [], []
    verified = 0
    binaries, endpoints = set(), {}
    for _, shard_missing, shard_refused, shard_rows, shard_verified, shard_binaries, shard_endpoints in results:
        missing.extend(shard_missing)
        refused.extend(shard_refused)
        rows.extend(shard_rows)
        verified += shard_verified
        binaries.update(shard_binaries)
        endpoints.update(shard_endpoints)
    bounds = summarize(rows, contract)
    replays, inconsistent = verify_replays(rows, bounds, contract, expected_reads, endpoints)
    refused.extend(inconsistent)
    if not missing and not refused and len(replays) != len(replay_cases):
        raise ValueError('Missing reference coverage for independent replay bounds')
    return dict(complete=not (missing or refused), provisional=True, completed_cases=len(rows), verified_decks=verified,
                expected_cases=sum(map(len, shards.values())), samples=rows, missing=missing, refused=refused,
                bounds=bounds, ngspice_binaries=sorted(binaries), verified_replay_bounds=replays)


def verify_raw(work, frozen, accepted, record):
    """Rebuild the accepted raw collection privately for release verification."""
    from checks.mixed.check import ngspice_version

    try:
        frozen_bytes, accepted_bytes = accepted_handoff(record, frozen, accepted)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CheckFailure([str(exc)], {}, {}) from exc
    contract = load_contract()
    shards = inventory(contract)
    source = accepted.parent.resolve()
    qualification = next((path for shard in shards for path in qualification_paths(source/shard)), None)
    if qualification is None:
        raise CheckFailure(
            [f'{accepted.name}: missing routed-core qualifications. '
             'Supply the accepted receipt and adjacent shard directories with --collection.'], {}, {})
    work.mkdir(parents=True, exist_ok=True)
    version = ngspice_version(work)
    private = Path(mkdtemp(prefix='verify-', dir=work))
    private_freeze = private/'freeze.json'
    private_freeze.write_bytes(frozen_bytes)
    report = private/'collection.json'
    report.write_bytes(accepted_bytes)
    for shard in shards:
        (private/shard).symlink_to(source/shard, target_is_directory=True)
    data = collect_samples(private, private_freeze, qualification.parent, qualification)
    counts = dict(verified_cases=data['completed_cases'], expected_cases=data['expected_cases'],
                  refused_cases=len(data['refused']))
    if not data['complete']:
        errors = [f'Incomplete SRAM measurements. Supply all frozen shard folders beside {accepted.name}.']
        errors.extend(f'{row["case"]}: {row["reason"]}' for row in data['refused'])
        raise CheckFailure(errors, counts, {'ngspice': version})
    if report.read_bytes() != accepted_bytes:
        raise CheckFailure(['Rebuilt SRAM collection differs from the accepted collection'],
                           counts, {'ngspice': version})
    return dict(counts=counts, tool_versions={'ngspice': version}, report=report)


def run(work):
    from checks.sram.timing.replay import prepare_release_replay

    kit = ROOT/'build/pdk'
    if not kit.is_dir():
        raise FileNotFoundError('build/pdk: missing installed kit. Run make pdk.')
    contract = load_contract()
    record, pairs, shards = resolve_release(ROOT, kit, contract)
    trials, controls = prepare_release_replay(contract, record, pairs, shards)

    # Refuse an actual shipped propagation bound with the endpoints exchanged.
    bounds = record['bounds']
    propagation = list(bounds['propagation'])
    index = next(i for i, row in enumerate(propagation) if row['earliest']['value'] < row['latest']['value'])
    row = propagation[index]
    propagation[index] = dict(row, earliest=row['latest'], latest=row['earliest'])
    damaged = dict(record, bounds=dict(bounds, propagation=propagation))
    try:
        regenerate_release(damaged, contract=contract)
    except ValueError as exc:
        assert 'inverted' in str(exc), f'Expected inverted propagation refusal, got {exc}'
    else:
        raise AssertionError('Accepted inverted propagation bounds')

    cases = record['cases']
    return dict(counts=dict(verified_cases=cases['completed_cases'], expected_cases=cases['expected_cases'],
                            verified_piece_receipts=cases['verified_decks'], replay_references=len(trials),
                            clock_endpoints=len(record['clock_endpoints']), negative_controls=1 + len(controls)))


if __name__ == '__main__':
    sys.exit(main('sram/timing/samples', run))
