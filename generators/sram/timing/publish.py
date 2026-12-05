# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Publish SRAM Liberty from the maintainer-accepted characterization receipts."""
import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import json
from pathlib import Path
import re
from shutil import rmtree
import tempfile

from env.python_requirement import require_python
require_python()

from env.lock import DEFAULT_LOCK
from checks.sram.timing.inputs import SOURCE, accepted_handoff
from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.config import ROOT, corner_conditions
from generators.sram.contract import load_contract, member_names, resolve_member
from generators.sram.liberty_release import (
    MEASURED, _read_bytes, _release_payload, _unique_fields, evidence_record, read_release_pairs, regenerate_release,
)
from generators.sram.timing import liberty, sweep
from generators.sram.timing.replay_evidence import capture_references


def _parse(raw, label):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise ValueError(f'{label}: invalid JSON: {exc}') from exc
    if not isinstance(value, dict):
        raise ValueError(f'{label}: expected a JSON object')
    return value


def _accepted_bytes(path, accepted, label):
    if not isinstance(accepted, str) or not re.fullmatch(r'[0-9a-f]{64}', accepted):
        raise ValueError(f'Invalid accepted {label} SHA-256')
    if not path.is_file():
        option = '--jobs' if label == 'freeze.json' else '--collection'
        raise ValueError(f'{label}: missing release input. Supply its directory with {option}.')
    raw = path.read_bytes()
    actual = sweep.digest(raw)
    if actual != accepted:
        raise ValueError(f'Stale {label}: SHA-256 {actual} differs from accepted {accepted}')
    return raw


def _verify_coverage(report, shards):
    expected_cases = sum(len(cases) for cases in shards.values())
    if (report.get('complete') is not True or report.get('expected_cases') != expected_cases
            or report.get('completed_cases') != expected_cases or report.get('missing') != []
            or report.get('refused') != []):
        raise ValueError(f'Accepted collection must be complete with {expected_cases}/{expected_cases} cases '
                         'and no missing or refused entries')
    expected_replays = {case.label for cases in shards.values() for case in cases if case.kind == 'replay'}
    labels = report.get('verified_replay_bounds')
    if (not isinstance(labels, list) or len(labels) != len(expected_replays)
            or not all(isinstance(v, str) for v in labels) or set(labels) != expected_replays):
        raise ValueError(f'Accepted collection must contain all {len(expected_replays)} '
                         'distinct verified replay bounds')
    samples = report.get('samples')
    if (not isinstance(samples, list) or len(samples) != expected_cases
            or not all(isinstance(row, dict) and 'case' in row for row in samples)
            or {sweep.canonical(row['case']) for row in samples} !=
            {sweep.canonical(asdict(case)) for cases in shards.values() for case in cases}):
        raise ValueError('Accepted collection case inventory differs from the frozen cases '
                         f'(expected {expected_cases})')


def _launch_order(path, reference, shards):
    listing = []
    for number, line in enumerate(path.read_text(encoding='ascii').splitlines(), 1):
        match = re.fullmatch(r'([0-9]{3}) ([a-z0-9-]+) +([0-9]+) cases +.+', line)
        if match is None or int(match[1]) != number:
            raise ValueError(f'shards.txt: invalid launch entry at line {number}')
        _, name, count = match.groups()
        if name not in shards or int(count) != len(shards[name]):
            raise ValueError(f'shards.txt: unexpected shard or case count for {name}')
        listing.append(name)
    if len(listing) != len(shards) or listing != list(shards):
        raise ValueError('shards.txt: launch order differs from the frozen shard inventory')
    expected = {name: sweep.digest(sweep.canonical([asdict(case) for case in cases]))
                for name, cases in shards.items()}
    if reference.get('inventory') != expected:
        raise ValueError('freeze.json: launch inventory digests differ from the frozen cases')
    return listing


def _energy_ranges(rows, contract):
    ranges = defaultdict(list)
    max_load = sweep.max_load_ff(contract)
    for row in rows:
        case = row['case']
        load = 'overload' if case['load_ff'] > max_load else 'legal'
        ranges[case['corner'], row['access'], load].append(row)
    return [dict(point=key,
                 minimum=min(group, key=lambda row: row['energy_fj']),
                 maximum=max(group, key=lambda row: row['energy_fj']))
            for key, group in sorted(ranges.items())]


def _bracket(row):
    return {name: row[name] for name in ('fail_ps', 'pass_ps', 'fail_piece')}


def _replays(rows):
    for row in rows:
        if row['case']['kind'] == 'replay':
            primary = row['primary']
            yield {name: row[name] for name in ('case', 'primary_case', 'primary_piece', 'piece',
                                                'offset_ps', 'passed')} | dict(
                primary_endpoints=_bracket(primary) | {'pass_piece': primary['pass_piece']}
                if 'pass_ps' in primary else None)


def _piece_receipts(directory, name, cases, inputs, contract_digest):
    """Group every verified piece by the qualified binary that produced it."""
    qualified = sorted({sweep.require_binary_sha256(sweep.read_json(path).get('ngspice_binary_sha256'))
                        for path in sweep.qualification_paths(directory)})
    if not qualified:
        raise ValueError(f'{name}: missing routed-core qualification')
    corner = cases[0].corner
    identities = inputs[corner] | {'contract': contract_digest,
                                   'corner': sweep.digest(sweep.canonical(corner_conditions(corner)))}
    grouped = defaultdict(list)
    for path in sorted((directory / 'pieces').glob('[!.]*/piece.json')):
        piece = sweep.read_json(path)
        key = piece['key']
        identity = piece['id']
        binary = sweep.require_binary_sha256(piece.get('ngspice_binary_sha256'))
        if binary not in qualified:
            raise ValueError(f'{name}: piece {identity} ngspice binary SHA-256 has no matching qualification')
        if (identity != path.parent.name or identity != sweep.digest(sweep.canonical(key))
                or any(key.get(component) != value for component, value in identities.items())):
            raise ValueError(f'{name}: stale primary or independent key for {identity}')
        grouped[binary].append(identity)
    return dict(name=name, qualified_binaries=qualified, pieces=dict(grouped))


def _shard_provenance(root, reference, contract_digest, name, cases):
    receipts = _piece_receipts(root / name, name, cases, reference['inputs'], contract_digest)
    return dict(receipts, inventory_sha256=reference['inventory'][name])


def _clock_endpoints(directory, row):
    for end in ('fail', 'pass'):
        piece = row[end + '_piece']
        saved = sweep.read_json(directory / 'pieces' / piece / 'piece.json')
        if saved['id'] != piece or saved['passed'] is not (end == 'pass'):
            raise ValueError(f'{piece}: clock endpoint receipt differs from the verified bracket')
        evidence = saved['evidence']
        fields = ('interval_ps', 'expected_words', 'readback', 'failures', 'clipped_clock_edges')
        yield piece, {field: evidence[field] for field in fields}


def compact_evidence(reference, collection, root, order, tool, contract, *, jobs=None):
    """Retain verified bounds, endpoint evidence and receipt identities."""
    from checks.sram.timing.samples import ordered_shard_results

    shards = sweep.inventory(contract)
    _verify_coverage(collection, shards)
    coverage = {name: collection[name] for name in ('expected_cases', 'completed_cases', 'verified_decks',
                                                     'verified_replay_bounds', 'ngspice_binaries')}
    if 'provisional' in collection:
        coverage['provisional'] = collection['provisional']
    coverage['replays'] = list(_replays(collection['samples']))

    bounds = dict(collection['bounds'])
    bounds['access_energy'] = _energy_ranges(bounds['access_energy'], contract)
    locations = {sweep.canonical(asdict(case)): name for name, cases in shards.items() for case in cases}
    samples = {sweep.canonical(row['case']): row for row in collection['samples']}
    brackets, clock_endpoints = {}, {}
    for entry in bounds['constraints']:
        winner = entry['most_restrictive']
        case = sweep.canonical(winner['case'])
        row = samples[case]
        if row['pass_piece'] != winner['piece'] or row['pass_ps'] != winner['value']:
            raise ValueError(f'{winner["piece"]}: winning constraint differs from the verified case receipt')
        brackets[winner['piece']] = _bracket(row)
        if winner['case']['kind'] == 'clock':
            clock_endpoints.update(_clock_endpoints(root / locations[case], row))

    provenance = ordered_shard_results(_shard_provenance, ((name, shards[name]) for name in order), jobs,
                                       shared_args=(root, reference, contract.sha256))
    return dict(cases=coverage, inputs=reference['inputs'], tool=tool, shards=provenance, bounds=bounds,
                brackets=brackets, clock_endpoints=clock_endpoints)


def _member_qualification(collection, shards, contract, core, qualification):
    """Check qualification identities before staging or interpreting traces."""
    shard_qualifications = [path for name in shards for path in sweep.qualification_paths(collection / name)]
    from_shard = core is None and bool(shard_qualifications)
    if from_shard:
        qualification = shard_qualifications[0]
        core = qualification.parent
    elif core is None:
        core, qualification = sweep.core_paths(contract)
    for path in dict.fromkeys([qualification, *shard_qualifications]):
        result = _parse(path.read_bytes(), path.name)
        measurements = result.get('measurements')
        if not isinstance(measurements, dict) or measurements.get('contract_sha256') != contract.sha256:
            raise ValueError(f'{path}: stale contract digest in routed-core qualification '
                             f'for {contract.data["master"]}')
    return core, qualification, from_shard


def _collection_shards(collection, shards):
    """Validate all source shard directories before accessing their contents."""
    targets = {}
    for name in shards:
        directory = collection / name
        if directory.is_symlink() or not directory.resolve().is_relative_to(collection):
            raise ValueError(f'{name}: symbolic link or shard path escapes the collection')
        if not directory.is_dir():
            raise ValueError(f'{name}: missing shard directory in the collection')
        targets[name] = directory
    return targets


@contextmanager
def _verify_receipts(collection, freeze_raw, collection_raw, shards, contract=None, *,
                     core=None, qualification=None, out=None):
    """Provide private rebuilt receipts backed by read-only access to the collection."""
    from checks.mixed.check import ngspice_version
    from checks.sram.timing.samples import _collect, collect_samples

    legacy = contract is None or contract.data['version'] == 1
    if legacy and (core is not None or qualification is not None):
        raise ValueError('--core and --qualification are supported for Option A2 members')
    if (core is None) != (qualification is None):
        raise ValueError('Supply both the core directory and qualification receipt')
    collection = collection.resolve()
    targets = _collection_shards(collection, shards)
    if not legacy:
        core, qualification, from_shard = _member_qualification(collection, shards, contract, core, qualification)
        reference = _parse(freeze_raw, 'freeze.json')
    accepted = _parse(collection_raw, 'collection.json')
    private = ROOT / 'build' if out is None else Path(out)
    if private.resolve().is_relative_to(collection):
        raise ValueError('Verification work directory must be outside the accepted collection')
    private.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix='sram-liberty-verify-', dir=private))
    try:
        manifest = scratch / 'freeze.json'
        manifest.write_bytes(freeze_raw)
        work = scratch / 'collected'
        work.mkdir()
        report = work / 'collection.json'
        version = ngspice_version(scratch)
        print(f'Working receipt directory: {work}', flush=True)
        for name, directory in targets.items():
            (work / name).symlink_to(directory, target_is_directory=True)
        if legacy:
            report.write_bytes(collection_raw)
            verified = collect_samples(work, manifest)
        else:
            if from_shard:
                qualification = work / qualification.relative_to(collection)
                core = qualification.parent
            verified = _collect(work, reference, core, qualification, contract)
        _verify_coverage(verified, shards)
        # Compare all samples, bounds and replays, allowing the provisional flag to differ.
        def measurements(data):
            return {name: value for name, value in data.items() if name != 'provisional'}

        if sweep.canonical(measurements(verified)) != sweep.canonical(measurements(accepted)):
            raise ValueError('Rebuilt collection coverage or bounds differ from the accepted collection')
        if not legacy:
            report.write_bytes(collection_raw)
        tool = dict(ngspice_version=version, lock_sha256=sweep.digest(DEFAULT_LOCK.read_bytes()))
        yield work, accepted, tool
    finally:
        rmtree(scratch)


def _write_release(destination, record, views, contract):
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError(f'{destination.name}: release destination already exists')
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.sram-liberty-', dir=destination.parent))
    try:
        (stage / 'record.json').write_bytes(json_bytes(record))
        for filename, raw in views.items():
            (stage / filename).write_bytes(raw)
        read_release_pairs(stage, contract, provenance=record['provenance'])
        stage.rename(destination)
    finally:
        if stage.exists():
            rmtree(stage)


def _rebuild_release(work, reference, verified, shards, tool, contract, *, freeze_sha256, collection_sha256):
    evidence = compact_evidence(reference, verified, work, list(shards), tool, contract)
    record, views = evidence_record(evidence, freeze_sha256=freeze_sha256, collection_sha256=collection_sha256,
                                    contract=contract, provenance=MEASURED)
    # The shipped record appends replay references after the Liberty file identities.
    record['replay_reference'] = capture_references(work, verified, contract, shards)
    return record, views


def _collection_directory(contract):
    return ROOT / 'build' / f'{contract.data["master"].lower()}-collected'


def publish(jobs, collection, destination, *, freeze_sha256, collection_sha256,
            master=None, core=None, qualification=None, work_dir=None):
    """Replay the accepted handoff, then write the complete measured release."""
    contract = resolve_member(master) if master else load_contract()
    if jobs is None:
        jobs = sweep.jobs_directory(contract) if master else ROOT / 'build/8a-jobs'
    if collection is None:
        collection = _collection_directory(contract) if master else ROOT / 'build/8a-collected'
    jobs, collection = Path(jobs), Path(collection)
    freeze_raw = _accepted_bytes(jobs / 'freeze.json', freeze_sha256, 'freeze.json')
    collection_raw = _accepted_bytes(collection / 'collection.json', collection_sha256, 'collection.json')
    reference = _parse(freeze_raw, 'freeze.json')
    accepted = _parse(collection_raw, 'collection.json')
    shards = sweep.inventory(contract)
    _verify_coverage(accepted, shards)
    if reference.get('contract') != contract.sha256:
        raise ValueError('freeze.json: stale SRAM contract')
    _launch_order(jobs / 'shards.txt', reference, shards)
    with _verify_receipts(collection, freeze_raw, collection_raw, shards, contract,
                          core=core, qualification=qualification, out=work_dir) as (work, verified, tool):
        record, views = _rebuild_release(work, reference, verified, shards, tool, contract,
                                         freeze_sha256=freeze_sha256, collection_sha256=collection_sha256)
        _write_release(destination, record, views, contract)


def verify_release(record_path, frozen, accepted, work, *, master=None, core=None, qualification=None,
                   shipped_dir=None):
    """Verify raw receipts, then reproduce the release record and shipped views."""
    from checks.sram.timing.samples import verify_raw

    if not record_path.is_file():
        raise ValueError(f'{record_path.name}: missing release input. Supply the release record with --record.')
    record_raw = record_path.read_bytes()
    record = _parse(record_raw, record_path.name)
    contract = resolve_member(master) if master else load_contract()
    shards = sweep.inventory(contract)
    if accepted is None:
        accepted = _collection_directory(contract) / 'collection.json'
    with ExitStack() as stack:
        if contract.data['version'] == 1:
            if core is not None or qualification is not None:
                raise ValueError('--core and --qualification are supported for Option A2 members')
            result = verify_raw(work, frozen, accepted, record)
            report = result['report']
            receipts = report.parent
            freeze_raw = (receipts / 'freeze.json').read_bytes()
            collection_raw = report.read_bytes()
            reference = _parse(freeze_raw, 'freeze.json')
            tool = dict(ngspice_version=result['tool_versions']['ngspice'],
                        lock_sha256=sweep.digest(DEFAULT_LOCK.read_bytes()))
            verified = _parse(collection_raw, 'collection.json')
        else:
            freeze_raw, collection_raw = accepted_handoff(record, frozen, accepted)
            reference = _parse(freeze_raw, 'freeze.json')
            if reference.get('contract') != contract.sha256:
                raise ValueError('freeze.json: stale SRAM contract')
            receipts, verified, tool = stack.enter_context(_verify_receipts(
                accepted.parent, freeze_raw, collection_raw, shards, contract,
                core=core, qualification=qualification, out=work))
            if shipped_dir is None:
                shipped_dir = record_path.parent
        rebuilt, views = _rebuild_release(
            receipts, reference, verified, shards, tool, contract,
            freeze_sha256=sweep.digest(freeze_raw), collection_sha256=sweep.digest(collection_raw))
        if json_bytes(rebuilt) != record_raw:
            raise ValueError(f'{record_path.name}: rebuilt SRAM release record differs from --record')
        if shipped_dir is None:
            view_dir = ROOT / SOURCE
            payload = {name: _read_bytes(view_dir / name, context='shipped SRAM Liberty directory') for name in views}
        else:
            view_dir = Path(shipped_dir).absolute()
            payload = _release_payload(view_dir, contract)
            if payload['record.json'] != record_raw:
                raise ValueError(f'{view_dir / "record.json"}: rebuilt SRAM release record differs from shipped bytes')
        for filename, raw in views.items():
            if payload[filename] != raw:
                raise ValueError(f'{view_dir / filename}: rebuilt SRAM Liberty view differs from shipped bytes')
        print(f'{record_path.name} and {len(views)} shipped SRAM Liberty views match the verified receipts')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    release = commands.add_parser('publish')
    release.add_argument('--jobs', type=Path)
    release.add_argument('--collection', type=Path)
    release.add_argument('--freeze-sha256', required=True)
    release.add_argument('--collection-sha256', required=True)
    release.add_argument('--out', type=Path, required=True)
    verify = commands.add_parser(
        'verify', help='rebuild and verify the shipped release from the accepted raw collection',
        description='Supply the accepted collection receipt beside its shard directories.')
    verify.add_argument('--record', type=Path, required=True)
    verify.add_argument('--freeze', type=Path, required=True)
    verify.add_argument('--collection', type=Path)
    verify.add_argument('--shipped-dir', type=Path, help='directory containing the release record and Liberty views')
    verify.add_argument('--out', type=Path, required=True, help='directory for a private verification report')
    regenerate = commands.add_parser('regenerate')
    regenerate.add_argument('--record', type=Path, required=True)
    regenerate.add_argument('--out', type=Path, required=True)
    for command in (release, verify, regenerate):
        command.add_argument('--master', choices=member_names())
    for command in (release, verify):
        command.add_argument('--core', type=Path, help='qualified routed-core directory for an Option A2 member')
        command.add_argument('--qualification', type=Path, help='qualification receipt for --core')
    args = parser.parse_args(argv)
    try:
        if args.command == 'publish':
            publish(args.jobs, args.collection, args.out, freeze_sha256=args.freeze_sha256,
                    collection_sha256=args.collection_sha256, master=args.master,
                    core=args.core, qualification=args.qualification)
        elif args.command == 'verify':
            if args.collection is None and args.master is None:
                verify.error('the following arguments are required: --collection')
            verify_release(args.record, args.freeze, args.collection, args.out, master=args.master,
                           core=args.core, qualification=args.qualification, shipped_dir=args.shipped_dir)
        else:
            contract = resolve_member(args.master) if args.master else load_contract()
            record = _parse(args.record.read_bytes(), args.record.name)
            _write_release(args.out, record, regenerate_release(record, contract=contract), contract)
    except (AssertionError, ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f'{exc}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
