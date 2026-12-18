# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify installed SRAM timing with fresh public-port SPICE measurements."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, replace
import subprocess
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock
import time

from checks.common import ROOT, elastic_job_ceiling, elastic_slot_reader, job_budget, write_json
from checks.mixed.check import ngspice_version
from checks.sram.timing.inputs import verify_frozen_identity
from checks.sram.timing.samples import ordered, summarize, verify_freeze
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.liberty_release import read_release_pairs
from generators.sram.timing.liberty import Arc, read_library
from generators.sram.timing.pieces import piece_key, piece_key_from_hashes
from generators.sram.timing.replay_evidence import constraint_neighbors, grid_cases, read_points as _read_points
from generators.sram.timing.stimulus import endpoint_bits, input_check_modes, validate_evidence
from generators.sram.timing.sweep import (
    Case, CORNERS_ORDER, GRID, MODEL_FILES, REPLAY_OMP_THREAD_LIMIT, REPLAY_TIMEOUT_S, Store,
    atomic_json, canonical, case_path, compare_replay, digest, freeze as freeze_inputs,
    handoff, inventory, ngspice, pin_modes, probe_plan, probe_verdict, qualification_paths, qualified_numbering,
    qualify, read_json, receipt, replay_target, require_binary_sha256, run_case, settled_word,
)
from tools.strict_io import parse_strict_json


_READ_TOLERANCE_PS = .5
_VIEWS = ('min', 'max')
_TABLES = {'delay_ps': 'cell_{}', 'transition_ps': '{}_transition'}


class ReplayRefusal(AssertionError):
    """Handoff, evidence or electrical comparison refused."""


def _require(condition, message, error=ReplayRefusal):
    if not condition:
        raise error(message() if callable(message) else message)


class ReplaySimulationError(RuntimeError):
    """The simulator could not execute a replay."""


def _difference(claimed, actual):
    if isinstance(claimed, dict) and isinstance(actual, dict):
        if claimed.keys() != actual.keys():
            return ', '.join(sorted(claimed.keys() ^ actual.keys()))
        for field, value in actual.items():
            if claimed[field] != value:
                return f'{field} {_difference(claimed[field], value)}'.rstrip()
    return ''


def _match_sample(claimed, actual, label):
    if claimed != actual:
        field = _difference(claimed, actual)
        raise ReplayRefusal(f'{label}: corrupted sample or receipt at {field or "case"}')


def _read_installed(kit, contract, frozen_path, collection):
    directory = kit / contract.data['library'] / 'liberty'
    pairs = read_release_pairs(directory, contract)
    record = read_json(directory / 'record.json')
    handoff_data = {}
    for name, path in (('freeze', frozen_path), ('collection', collection)):
        raw = path.read_bytes()
        _require(digest(raw) == record[name+'_sha256'], lambda: f'Installed {name} SHA-256 differs from {path.name}')
        handoff_data[name] = parse_strict_json(raw, name)
    # Published evidence adds the sampling metadata and uses scalar constraint groups.
    installed = _read_pairs(contract, pairs, measured='sampling' in record)
    return installed, record, handoff_data['freeze'], handoff_data['collection']


def _read_pairs(contract, pairs, *, measured):
    return {corner: tuple(read_library(path.read_text(encoding='ascii'), corner, view,
                                      contract=contract, measured=measured)
                          for view, path in zip(_VIEWS, pair, strict=True))
            for corner, pair in pairs.items()}


def _samples(collection, owners, replay_cases):
    if (collection['complete'] is not True or collection['missing'] or collection['refused']
            or collection['expected_cases'] != len(owners)
            or collection['completed_cases'] != len(owners)
            or len(collection['samples']) != len(owners)):
        raise ReplayRefusal('Incomplete SRAM replay collection')
    labels = collection['verified_replay_bounds']
    if len(labels) != len(replay_cases) or set(labels) != {case.label for case in replay_cases}:
        raise ReplayRefusal('Missing, duplicate or unexpected verified replay cases')
    samples = {}
    for row in collection['samples']:
        case = Case(**row['case'])
        _require(case not in samples, lambda: f'{case.label}: duplicate collected sample')
        _require(case in owners, lambda: f'{case.label}: sample outside frozen inventory')
        samples[case] = row
    return samples


class _Receipts:
    """Verify selected cases and reread their underlying primary and independent measurements."""

    def __init__(self, root, work, contract, frozen, shards, samples):
        self.root = root
        self.work = work
        self.contract = contract
        self.frozen = frozen
        self.shards = shards
        self.samples = samples
        self.stores = {}
        self.locations = {}
        self.results = {}
        self.cores = {}

    def store(self, name):
        if name in self.stores:
            return self.stores[name]
        directory = self.root / name
        verify_freeze(self.frozen, read_json(directory/'freeze.json'))
        qualified = set()
        paths = qualification_paths(directory)
        _require(paths, lambda: f'{name}: missing routed-core qualification', ValueError)
        for path in paths:
            record = read_json(path)
            inputs = handoff(path.parent, record, self.contract, self.work)
            verify_freeze(self.frozen, freeze_inputs(self.contract, inputs, self.shards))
            binary = require_binary_sha256(record.get('ngspice_binary_sha256'))
            self.cores[binary] = path.parent, inputs
            qualified.add(binary)
        store = Store(directory, self.contract, inputs, collecting=True)
        self.stores[name] = store, qualified
        return store, qualified

    def case(self, name, case):
        if case in self.results:
            return self.results[case]
        label = case.label
        try:
            sample = self.samples[case]
            pieces = (f'independent piece {sample["piece"]}, primary piece {sample["primary_piece"]}'
                      if case.kind == 'replay' else
                      f'piece {sample["piece"]}' if case.kind == 'read' else
                      f'fail piece {sample["fail_piece"]}, pass piece {sample["pass_piece"]}')
            label = f'{label} ({pieces})'
            store, qualified = self.store(name)
            result = run_case(store, case)
            _match_sample(read_json(case_path(store.root, case)), result, f'{label} case file')
            _match_sample(sample, result, f'{label} collection')
            if missing := store.binaries - qualified:
                binary = min(missing)
                piece = next((key for key, item in store.observations.items()
                              if item['ngspice_binary_sha256'] == binary), 'terminal abort')
                raise ValueError(f'piece {piece} uses simulator {binary} without matching core qualification')
        except (KeyError, OSError, ValueError) as exc:
            raise ReplayRefusal(f'{label} in {name}: {exc}') from exc
        self.locations[case] = store
        self.results[case] = result
        return result

    def qualified_inputs(self, binary):
        if binary in self.cores:
            return self.cores[binary][1]
        # Builds of the same pinned version can have different binaries.
        # Qualify the local binary on the exact numbered extraction in that case.
        source, inputs = next(iter(self.cores.values()))
        numbering = qualified_numbering(source, inputs['tt'].circuit, self.contract)
        directory, current = qualify(self.work, self.contract, numbering)
        verify_freeze(self.frozen, freeze_inputs(self.contract, current, self.shards))
        record = read_json(directory/'qualification-result.json')
        if record.get('ngspice_binary_sha256') != binary:
            raise ReplayRefusal('Fresh routed-core qualification has a different ngspice binary SHA-256')
        return current


def _winner(claimed, actual, point, side, contract):
    if contract.data['version'] == 1:
        phase_matches = 'phase' not in claimed and 'phase' not in actual
    else:
        phase_matches = actual.get('phase') in ('target', 'neighbor') and claimed.get('phase') == actual['phase']
    if claimed != actual or not phase_matches:
        corner, pin, edge, slew, load, quantity = point
        phase = '' if phase_matches else f'; expected phase {actual.get("phase")!r}, claimed {claimed.get("phase")!r}'
        raise ReplayRefusal(
            f'{corner} {pin} {edge} {slew:g} ps / {load:g} fF {quantity} {side}: '
            f'bound differs from verified case {Case(**actual["case"]).label}, piece {actual["piece"]}; '
            f'claimed case {Case(**claimed["case"]).label}, piece {claimed["piece"]}{phase}')


def _read_bounds(receipts, sources, corner, points):
    """Rebuild extrema in freeze order, including each winning history and piece."""
    expected = {name for name in inventory(receipts.contract) if name.startswith('read-')}
    actual = {name for name in receipts.shards if name.startswith('read-')}
    if missing := expected - actual:
        raise ReplayRefusal(f'Missing replay read shard {min(missing)}')
    if unexpected := actual - expected:
        raise ReplayRefusal(f'Unexpected replay read shard {min(unexpected)}')
    base = f'read-{corner}'
    names = [name for name in receipts.shards if name == base or name.startswith(f'{base}-')]
    rows = [receipts.case(name, case) for name in names for case in receipts.shards[name]
            if (case.clock_ps, case.load_ff) in points]
    _match_read_bounds(rows, sources, receipts.contract)
    return rows


def _match_read_bounds(rows, sources, contract):
    expected = summarize(rows, contract)['propagation']
    for row in expected:
        point = row['point']
        for source, propagation in sources.items():
            try:
                claimed = propagation[point]
                for side in ('earliest', 'latest'):
                    _winner(claimed[side], row[side], point, side, contract)
                if claimed['beyond_maximum_load'] is not False:
                    raise ValueError('replay propagation bound marked beyond maximum load')
            except (KeyError, ValueError, ReplayRefusal) as exc:
                raise ReplayRefusal(f'{source} propagation at {point}: {exc}') from exc


def _propagation(records, contract, read, propagation, points):
    """Check installed entries against their measured extrema and return the envelope."""
    clock = contract.data['timing']['related_pin']
    when = next(mode['when'] for mode in contract.data['modes'] if mode['name'] == 'read')
    envelope = {}
    for pin, bit in read['evidence']['timing'].items():
        arc = Arc(pin, clock, 'rising_edge', when)
        edge = bit['edge']
        for quantity, table in _TABLES.items():
            values = []
            for slew, load in points:
                row = propagation[read['case']['corner'], pin, edge, slew, load, quantity]
                i, j = GRID.slews_ps.index(slew), GRID.loads_ff.index(load)
                entries = tuple(record.tables[arc][table.format(edge)][i][j] * 1000 for record in records)
                for view, side, value in zip(_VIEWS, ('earliest', 'latest'), entries, strict=True):
                    bound = row[side]
                    difference = abs(value - bound['value'])
                    _require(not difference >= _READ_TOLERANCE_PS,
                             lambda: f'{pin} {quantity} {view} {slew:g} ps / {load:g} fF: '
                                     f'installed entry differs by {difference:g} ps from '
                                     f'{Case(**bound["case"]).label}, piece {bound["piece"]}')
                values.append(entries)
            envelope[pin, quantity] = min(low for low, _ in values), max(high for _, high in values)
    return envelope


def _installed_constraint(records, contract, case):
    timing = contract.data['timing']
    if (case.pin, case.mode) in pin_modes(contract):
        modes = {mode['name']: mode['when'] for mode in contract.data['modes']}
        # A selected WE transition spans the read and write modes.
        required_modes = {'read', 'write'} if case.mode == 'selected' else {case.mode}
        for check in timing['input_checks']:
            when = check.get('when', modes.get(case.mode))
            if (when is None or case.pin not in endpoint_bits(contract, check['pin'])
                    or not required_modes.issubset(input_check_modes(contract, check))):
                continue
            timing_type = f"{case.kind}_{contract.data['sample']['edge']}"
            arc = Arc(case.pin, timing['related_pin'], timing_type, '' if when == 'always' else when)
            return tuple(record.tables[arc][f'{case.direction}_constraint'][0][0] for record in records)
    raise ValueError(f'{case.pin} in mode {case.mode!r}: no matching input check')


@dataclass
class _Replay:
    case: Case
    target: Case
    saved: dict
    primary: dict
    bounds: dict | tuple | None

    @property
    def label(self):
        stimulus = (f'DOUT[{len(self.primary["evidence"]["timing"])-1}:0]' if self.target.kind == 'read'
                    else f'signed trial {self.saved["offset_ps"]} ps')
        return (f'{self.case.label} ({self.target.label}, {stimulus}, '
                f'primary piece {self.primary["id"]}, independent piece {self.saved["piece"]})')


def _raw_reference(receipts, owners, case, target, on_grid):
    saved = receipts.case(f'replay-{case.corner}', case)
    primary = receipts.locations[case].observations[saved['primary_piece']]
    primary_row = saved['primary']
    if on_grid:
        grid = receipts.case(owners[target], target)
        if target.kind == 'read':
            if grid['piece'] != saved['primary_piece']:
                raise ReplayRefusal(f'same-stimulus read requires grid piece {grid["piece"]}')
        else:
            _match_sample(primary_row, grid, f'{target.label} piece {primary["id"]} bracket')
        primary = receipts.locations[target].observations[saved['primary_piece']]
    return saved, primary, primary_row


def _prepare(contract, installed, replay_cases, propagation, reference, grid_case):
    for case in replay_cases:
        target = replay_target(contract, case)
        on_grid = case.mode == 'on-grid'
        records = installed[case.corner]
        saved, primary, primary_row = reference(case, target, on_grid)
        try:
            if target.kind == 'read':
                points = _read_points(target, on_grid)
                bounds = _propagation(records, contract, primary_row, propagation, points)
            elif on_grid:
                bounds = _installed_constraint(records, contract, target)
            else:
                rows = [grid_case(neighbor) for neighbor in constraint_neighbors(target)]
                low = min(row['fail_ps'] for row in rows)
                high = max(row['pass_ps'] for row in rows)
                # The signed endpoint in the bracket addresses the exact deck.
                # Its measured crossing is compared with the primary in _compare_fresh.
                if not low <= primary_row['fail_ps'] < primary_row['pass_ps'] <= high:
                    pieces = ', '.join(row[key] for row in rows for key in ('fail_piece', 'pass_piece'))
                    raise ReplayRefusal(f'bracket outside adjacent [{low}, {high}] ps from pieces {pieces}')
                bounds = None
        except (KeyError, OSError, ValueError, ReplayRefusal) as exc:
            raise ReplayRefusal(
                f'{case.label} ({target.label}, primary piece {primary["id"]}, '
                f'independent piece {saved["piece"]}): {exc}') from exc
        yield _Replay(case, target, saved, primary, bounds)


def _index_propagation(rows, source):
    result = {}
    for row in rows:
        point = tuple(row['point'])
        _require(point not in result, lambda: f'{source} {point}: duplicate propagation bound')
        result[point] = row
    return result


def _named_control(name, check, expected):
    try:
        check()
    except ReplayRefusal as exc:
        if expected in str(exc):
            return dict(control=name, refusal=str(exc))
        raise
    raise ReplayRefusal(f'Negative control accepted {name}')


def _controls(rows, propagation, contract):
    # Change the numeric evidence while retaining the same case and piece.
    sample = rows[0]
    case, piece = Case(**sample['case']), sample['piece']
    timing = sample['evidence']['timing']
    pin = next(iter(timing))
    corrupted = dict(sample, evidence=dict(sample['evidence'], timing={
        **timing, pin: dict(timing[pin], delay_ps=timing[pin]['delay_ps']+1)}))
    corrupt = _named_control(
        'corrupted sample',
        lambda: _match_sample(corrupted, sample, f'{case.label} piece {piece}'),
        f'{pin} delay_ps')

    # Substitute a genuine observation from the same point and polarity, so
    # this control is inside the numeric envelope even when the histories tie.
    edge = timing[pin]['edge']
    point = case.corner, pin, edge, case.clock_ps, case.load_ff, 'delay_ps'
    bound = propagation[point]
    winner = bound['earliest']
    winning_case = Case(**winner['case'])
    # The base shard has paired target histories. A bank or interior-row
    # winner can have just one history and can come from the following read.
    paired_case = winning_case if contract.data['version'] == 1 else case
    other_case = replace(paired_case, history=1-winning_case.history)
    other = next(row for row in rows if Case(**row['case']) == other_case)
    value = other['evidence']['timing'][pin]['delay_ps']
    if not winner['value'] <= value <= bound['latest']['value']:
        raise ReplayRefusal(f'{other_case.label} {pin} delay_ps piece {other["piece"]}: invalid control envelope')
    substituted = dict(value=value, case=other['case'], piece=other['piece'])
    if contract.data['version'] != 1:
        substituted['phase'] = 'target'
    history = _named_control(
        'substituted history',
        lambda: _winner(substituted, winner, point, 'earliest', contract),
        f'claimed case {other_case.label}, piece {other["piece"]}')
    return corrupt, history


def _compare_fresh(contract, item, fresh):
    compare_replay(contract, item.primary, fresh)
    reference, actual = item.primary['evidence'], fresh['evidence']
    if settled_word(contract, actual['output_hold'], 'output hold') != settled_word(
            contract, reference['output_hold'], 'primary output hold'):
        raise ReplayRefusal('DOUT held word differs')
    if item.target.kind != 'read':
        difference = abs(actual['offset_ps']-reference['offset_ps'])
        if item.case.mode == 'on-grid' and item.case.pin.endswith('-pass'):
            # The published scalar reduces the signed pass endpoints from the grid.
            required = item.saved['offset_ps']
            for view, bound in zip(_VIEWS, item.bounds, strict=True):
                if bound < required / 1000:
                    raise ReplayRefusal(f'{view} signed scalar {bound*1000:g} ps does not cover {required:g} ps')
        return dict(offset_ps=difference)

    on_grid = item.case.mode == 'on-grid'
    differences = {}
    for pin, bit in actual['timing'].items():
        for quantity, value in bit.items():
            if type(value) in (int, float):
                difference = abs(value-reference['timing'][pin][quantity])
                differences[quantity] = max(differences.get(quantity, 0), difference)
        if on_grid and contract.data['version'] != 1:
            # compare_replay checked this exact stimulus against its primary.
            # The verified installed extrema can come from other cases or phases.
            continue
        for quantity in _TABLES:
            value = bit[quantity]
            low, high = item.bounds[pin, quantity]
            if on_grid:
                for view, entry in zip(_VIEWS, (low, high), strict=True):
                    difference = abs(value-entry)
                    if difference >= _READ_TOLERANCE_PS:
                        raise ReplayRefusal(f'{pin} {quantity} {value:g} ps differs from installed '
                                            f'{view} entry {entry:g} ps by {difference:g} ps')
                    quantity_key = 'installed_'+quantity
                    differences[quantity_key] = max(differences.get(quantity_key, 0), difference)
            elif not low <= value <= high:
                raise ReplayRefusal(f'{pin} {quantity} {value:g} ps outside installed [{low:g}, {high:g}] ps')
    return differences


def _run_fresh(work, contract, inputs, binary, item):
    target, offset = item.target, item.saved['offset_ps']
    plan, deck, measure = probe_plan(contract, target, offset, independent=True)
    inp = inputs[target.corner]
    key = piece_key(contract, plan, inp, deck)
    identity = digest(canonical(key))
    if identity != item.saved['piece']:
        raise ReplayRefusal(f'{item.label}: fresh deck key {identity} differs from the independent piece')

    directory = Path(mkdtemp(prefix=f'{target.corner}-{item.case.mode}-{item.case.pin}-', dir=work))
    (directory/'bench.cir').write_text(deck, encoding='ascii')
    (directory/'circuit.cdl').write_bytes(inp.circuit)
    (directory/MODEL_FILES[target.corner]).write_bytes(inp.model)
    write_json(directory/'stimulus.json', asdict(plan))
    try:
        # ngspice can request a larger team during setup despite OMP_NUM_THREADS.
        ngspice(directory, 'bench.cir', timeout=REPLAY_TIMEOUT_S, mode='installed-replay',
                case=item.case.label, omp_thread_limit=REPLAY_OMP_THREAD_LIMIT)
    except (OSError, RuntimeError, AssertionError) as exc:
        log = (directory/'spice.log').relative_to(ROOT) if directory.is_relative_to(ROOT) else Path('spice.log')
        reason = str(exc).replace(str(directory/'spice.log'), str(log))
        if isinstance(exc, OSError) and exc.filename and Path(exc.filename).is_absolute():
            reason = f'{Path(exc.filename).name}: {exc.strerror}'
        raise ReplaySimulationError(f'{item.label}: ngspice execution failed in {directory.name}: {reason}') from exc
    try:
        passed, evidence = measure(directory, contract, plan)
        fresh = receipt(key, passed, evidence, binary)
        write_json(directory/'piece.json', fresh)
        differences = _compare_fresh(contract, item, fresh)
    except (KeyError, OSError, ValueError, ReplayRefusal) as exc:
        raise ReplayRefusal(f'{item.label}: {exc}') from exc
    return dict(case=asdict(item.case), piece=identity, primary_piece=item.primary['id'],
                passed=passed, work=directory.name, differences_ps=differences)


def qualify_replay(work, kit, freeze, collection):
    """Verify the bound handoff and replay all 30 cases from a relocated installed kit."""
    work, kit, frozen_path, collection = map(Path, (work, kit, freeze, collection))
    contract = load_contract()
    installed, record, frozen, data = _read_installed(kit, contract, frozen_path, collection)
    shards = inventory(contract)
    owners = {case: name for name, members in shards.items() for case in members}
    cases = [case for corner in CORNERS_ORDER for case in shards[f'replay-{corner}']]
    _require(len(cases) == 30 and len(set(cases)) == 30, 'Expected 30 distinct cases in the frozen replay inventory')
    rows = _samples(data, owners, cases)
    propagation = _index_propagation(data['bounds']['propagation'], 'collection')
    sources = {'collection': propagation}
    if 'bounds' in record:
        sources['installed record'] = _index_propagation(record['bounds']['propagation'], 'installed record')
    work.mkdir(parents=True, exist_ok=True)
    run = Path(mkdtemp(prefix='replay-', dir=work))
    receipts = _Receipts(collection.parent, run, contract, frozen, shards, rows)
    read_rows = []
    for corner in CORNERS_ORDER:
        points = {point for case in shards[f'replay-{corner}'] if case.pin == 'read'
                  for point in _read_points(replay_target(contract, case), case.mode == 'on-grid')}
        read_rows.extend(_read_bounds(receipts, sources, corner, points))
    controls = _controls(read_rows, propagation, contract)
    write_json(run/'controls.json', controls)
    trials = tuple(_prepare(contract, installed, cases, propagation,
                            lambda *args: _raw_reference(receipts, owners, *args),
                            lambda case: receipts.case(owners[case], case)))
    version = ngspice_version(run)
    binary = digest(Path(executable('ngspice')).read_bytes())
    inputs = receipts.qualified_inputs(binary)
    return _execute_replays(run, contract, trials, inputs, version, binary, controls)


def _execute_replays(run, contract, trials, inputs, version, binary, controls):
    _require(len({item.saved['piece'] for item in trials}) == len(trials), 'Duplicate independent replay piece')

    admission = Lock()
    failed = False

    def execute(item):
        nonlocal failed
        try:
            return _run_fresh(run, contract, inputs, binary, item)
        except BaseException:
            # Publish the failure before the future completes. The last wait
            # may have returned a different future in the meantime.
            with admission:
                failed = True
            raise

    initial_budget = job_budget()
    ceiling = elastic_job_ceiling()
    current_budget = elastic_slot_reader(initial_budget, ceiling)
    peak_budget = initial_budget
    peak_in_flight = 0
    results = [None] * len(trials)
    submitted = 0
    in_flight = {}
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=ceiling) as pool:
        while submitted < len(trials) or in_flight:
            with admission:
                allowed = 0 if failed else current_budget()
            peak_budget = max(peak_budget, allowed)
            while len(in_flight) < allowed and submitted < len(trials):
                with admission:
                    if failed:
                        break
                    in_flight[pool.submit(execute, trials[submitted])] = submitted
                    submitted += 1
            peak_in_flight = max(peak_in_flight, len(in_flight))
            done, _ = wait(in_flight, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in sorted(done, key=in_flight.__getitem__):
                results[in_flight.pop(future)] = future.result()
    elapsed = round(time.monotonic() - start, 3)

    worst = {}
    for result in results:
        for quantity, difference in result['differences_ps'].items():
            worst[quantity] = max(worst.get(quantity, 0), difference)
    reads = sum(item.target.kind == 'read' for item in trials)
    counts = dict(replay_decks=len(results), replay_read_decks=reads,
                  replay_write_decks=len(results) - reads, replay_controls=len(controls))
    result = dict(counts=counts, worst_abs_differences_ps=worst, controls=controls,
                  tool_versions=dict(ngspice=version), ngspice_binary_sha256=binary,
                  replay_process_budget=peak_budget, replay_wall_seconds=elapsed)
    write_json(run/'observations.json', dict(result, cases=results, replay_initial_process_budget=initial_budget,
                                            replay_peak_in_flight=peak_in_flight))
    return result


def prepare_release_replay(contract, record, pairs, shards):
    """Verify the shipped replay witnesses and prepare trials without a simulator."""
    reference = record.get('replay_reference')
    if not isinstance(reference, dict) or reference.keys() != {'grid', 'primary', 'numbering'}:
        raise ReplayRefusal('record.json: incomplete replay reference')
    if not isinstance(reference['grid'], list) or not isinstance(reference['primary'], dict):
        raise ReplayRefusal('record.json: invalid replay grid or primary references')
    cases = [case for corner in CORNERS_ORDER for case in shards[f'replay-{corner}']]
    saved = {Case(**row['case']): row for row in record['cases']['replays']}
    grid = {Case(**row['case']): row for row in reference['grid']}
    expected_grid = tuple(grid_cases(contract, shards))
    primary = reference['primary']
    if saved.keys() != set(cases) or set(primary) != {row['primary_piece'] for row in saved.values()}:
        raise ReplayRefusal('record.json: missing or unexpected replay references')
    if grid.keys() != set(expected_grid) or len(grid) != len(reference['grid']):
        raise ReplayRefusal('record.json: missing, duplicate or unexpected replay grid references')

    owners = {case: name for name, members in shards.items() for case in members if case in grid}
    grid_shards = set(owners.values())
    qualified = {shard['name']: {piece for pieces in shard['pieces'].values() for piece in pieces}
                 for shard in record['shards'] if shard['name'] in grid_shards}

    def check_piece(case, identity, offset=None, *, independent=False):
        plan, deck, _ = probe_plan(contract, case, offset, independent)
        key = piece_key_from_hashes(contract, plan, record['inputs'][case.corner], deck)
        if digest(canonical(key)) != identity:
            raise ReplayRefusal(f'{case.label}: piece {identity} differs from the frozen deck key')
        return plan

    for case, row in grid.items():
        if case.kind == 'read':
            endpoints = ((row['piece'], None),)
        else:
            low, high = row['fail_ps'], row['pass_ps']
            ordered(low, high, case.label)
            _require(0 < high - low <= 1, lambda: f'{case.label}: invalid replay grid bracket')
            endpoints = ((row['fail_piece'], low), (row['pass_piece'], high))
        for identity, offset in endpoints:
            if identity not in qualified.get(owners[case], ()):
                raise ReplayRefusal(f'{case.label}: grid piece {identity} has no qualified receipt')
            check_piece(case, identity, offset)

    propagation = _index_propagation(record['bounds']['propagation'], 'installed record')
    read_rows = [grid[case] for case in expected_grid if case.kind == 'read']
    _match_read_bounds(read_rows, {'installed record': propagation}, contract)
    controls = _controls(read_rows, propagation, contract)

    def reference_for(case, target, on_grid):
        row = saved[case]
        identity, offset = row['primary_piece'], row['offset_ps']
        observation = primary[identity]
        try:
            _require(Case(**row['primary_case']) == target, 'primary case differs from the frozen replay target')
            plan = check_piece(target, identity, offset)
            check_piece(target, row['piece'], offset, independent=True)
            evidence = observation['evidence']
            _require(observation['evidence_sha256'] == digest(canonical(evidence)), 'primary evidence SHA-256 differs')
            if target.kind == 'read':
                verdict = validate_evidence(contract, plan, {key: evidence[key] for key in ('readback', 'timing')})
                if settled_word(contract, evidence['output_hold'], 'primary output hold') != plan.before:
                    raise ReplayRefusal('primary DOUT held word differs')
                if on_grid:
                    grid_row = grid[target]
                    _match_sample(dict(piece=grid_row['piece'], timing=grid_row['evidence']['timing']),
                                  dict(piece=identity, timing=evidence['timing']), 'same-stimulus read')
                primary_row = dict(case=row['primary_case'], evidence=evidence, piece=identity)
            else:
                verdict = probe_verdict(contract, plan, evidence)
                primary_row = row['primary_endpoints']
                if on_grid:
                    _match_sample({field: grid[target][field] for field in primary_row},
                                  primary_row, 'same-stimulus write bracket')
            if verdict is not observation['passed'] or verdict is not row['passed']:
                raise ReplayRefusal('primary readback verdict differs from the replay endpoint')
        except (KeyError, ValueError, ReplayRefusal) as exc:
            raise ReplayRefusal(
                f'{case.label}, primary piece {identity}, independent piece {row["piece"]}: {exc}') from exc
        return row, dict(observation, id=identity), primary_row

    installed = _read_pairs(contract, pairs, measured=True)
    trials = tuple(_prepare(contract, installed, cases, propagation, reference_for, grid.__getitem__))
    return trials, controls


def replay_release(work, contract, record, shards, trials, controls):
    """Re-extract and freshly qualify the frozen circuit before running the trials."""
    run = Path(mkdtemp(prefix='replay-', dir=work))
    try:
        qualification, inputs = qualify(run, contract, record['replay_reference']['numbering'])
    except subprocess.CalledProcessError as exc:
        logs = sorted(run.glob('qualifications/*/qualification.log'))
        log = logs[-1].relative_to(ROOT) if logs else run.relative_to(ROOT)
        raise ReplaySimulationError(f'Frozen routed-core qualification failed. See {log}') from exc
    frozen = freeze_inputs(contract, inputs, shards)
    verify_frozen_identity(frozen, record)
    atomic_json(run/'freeze.json', frozen)
    write_json(run/'inventory.json', {name: [asdict(case) for case in members] for name, members in shards.items()})
    write_json(run/'controls.json', controls)
    result = read_json(qualification/'qualification-result.json')
    binary = require_binary_sha256(result['ngspice_binary_sha256'])
    return _execute_replays(run, contract, trials, inputs, result['tool_versions']['ngspice'], binary, controls)
