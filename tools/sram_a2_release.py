#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit Option A2 SRAM pieces and run the release pipeline for one member."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager, ExitStack
from importlib import import_module
import os
import stat
import time

from generators.sram import install
from generators.sram.contract import resolve_member
from generators.sram.liberty_release import MEASURED, _release_payload
from generators.sram.timing import liberty, publish, sweep
from generators.sram import _a2_helpers
from tools import shard_plan


MASTERS = tuple(_a2_helpers.MASTERS.values())
RECEIPT = 'pipeline-result.json'
STAGES = ('reduce', 'publish', 'install', 'opensta')


def _json_bytes(report):
    return shard_plan.canonical(report) + b'\n'


def _atomic_json(path, report):
    temporary = path.with_name(f'{path.name}.tmp.{os.getpid()}')
    raw = _json_bytes(report)
    stream = temporary.open('xb')
    try:
        with stream:
            stream.write(raw)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _no_symlinks(path):
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError(f'{component}: symbolic links are unsafe in release paths')


def _path(path):
    return path.expanduser().absolute()


def _input_paths(paths):
    expanded, error = {}, None
    for name, path in paths.items():
        if path is not None:
            try:
                expanded[name] = _path(path)
            except (OSError, ValueError, RuntimeError) as exc:
                error = error or exc
    return expanded, error


def _protected_paths(paths):
    return {candidate for path in paths
            for candidate in (Path(os.path.abspath(path)), Path(os.path.realpath(path)))}


def _overlap(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _directory(path, *, allow_missing=False):
    _no_symlinks(path)
    if not path.is_dir() and (not allow_missing or path.exists()):
        raise ValueError(f'{path}: expected a directory')
    return path.resolve()


def _file(path):
    _no_symlinks(path)
    if not path.is_file():
        raise ValueError(f'{path}: expected a regular file')
    return path.resolve()


def _member(master):
    contract = resolve_member(master)
    if contract.data['version'] == 1 or master not in MASTERS:
        raise ValueError(f'{master}: the release pipeline requires an Option A2 master')
    return contract


def _freeze(path, contract, shards):
    raw = _file(path).read_bytes()
    frozen = shard_plan.parse_json(raw)
    expected = sweep.freeze(contract, {}, shards)
    shard_plan.fields(frozen, set(expected), 'freeze manifest')
    if any(frozen[key] != expected[key] for key in ('contract', 'inventory')):
        raise ValueError(f'{path}: freeze manifest differs from the sweep inventory')
    if not isinstance(frozen['inputs'], dict) or not frozen['inputs']:
        raise ValueError(f'{path}: freeze inputs must be a non-empty object')
    return frozen, shard_plan.sha256(raw)


def _readiness(store, master, shards, freeze_sha256):
    source = store / master.lower()
    missing, invalid = _a2_helpers.inspect_pieces(source, master, shards, freeze_sha256)
    partial = [name for name in invalid if _a2_helpers.is_partial(name)
               and not (source / name).is_symlink() and (source / name).is_dir()]
    present = len(shards) - len(missing)
    valid = present - len(shards.keys() & set(invalid))
    return dict(present_count=present, expected_count=len(shards),
                completion_pct=100 * valid / len(shards),
                missing_shards=missing, invalid_shards=invalid, partial_dirs=partial,
                ready=not (missing or invalid), freeze_sha256=freeze_sha256)


def preflight(piece_store, out, freezes, master='all'):
    """Write readiness against the selected local or explicitly supplied freezes."""
    out = _path(out)
    _no_symlinks(out)
    out = out.resolve()
    selected = MASTERS if master == 'all' else (master,)
    explicit = {name: freezes[name] for name in selected if freezes.get(name) is not None}
    paths, error = _input_paths(dict(explicit, piece_store=piece_store))
    store = paths.pop('piece_store', None)
    if store is not None and any(_overlap(out, path) for path in _protected_paths((store,))):
        raise ValueError('--out must be separate from the piece store')
    reports = {}
    try:
        contracts = {name: _member(name) for name in selected}
        for name, contract in contracts.items():
            if name not in explicit:
                paths[name] = _path(sweep.jobs_directory(contract) / 'freeze.json')
        if master == 'all' and len(explicit) == 1:
            raise ValueError('--master all requires both --freeze-8x2 and --freeze-8x4 or neither')
        if error is not None:
            raise error
        store = _directory(store, allow_missing=True)
        for name, contract in contracts.items():
            shards = sweep.inventory(contract)
            _, digest = _freeze(paths[name], contract, shards)
            reports[name] = _readiness(store, name, shards, digest)
    except (Exception, KeyboardInterrupt) as exc:
        error = exc
    if any(_overlap(out, path) for path in _protected_paths(paths.values())):
        raise ValueError('--out must be separate from the freeze manifest')
    ready = error is None and all(report['ready'] for report in reports.values())
    report = dict(schema_version=1, ready=ready, masters=reports)
    if error is not None:
        report['error'] = f'{type(error).__name__}: {error}'
    out.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(out, report)
    if error is not None:
        raise error
    return 0 if ready else 2


def _qualifier():
    module = 'checks.sram.timing.check'
    try:
        check = import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name and (module == exc.name or module.startswith(exc.name + '.')):
            return None
        raise
    return getattr(check, 'qualify_member_timing', None)


def _plan(args, contract, shards, digest):
    ready = _readiness(args.piece_store, args.master, shards, digest)
    collected, published = (args.out / name for name in ('collected', 'published'))
    library = args.kit / contract.data['library']
    views = [liberty.library_name(contract, corner, view) + '.lib'
             for corner in sweep.CORNERS_ORDER for view in ('min', 'max')]
    release = [published / name for name in ['record.json', *views]]
    inputs = dict(master=args.master, core=str(args.core) if args.core else None,
                  qualification=str(args.qualification) if args.qualification else None)
    qualifier = None if args.skip_install else _qualifier()
    planned = dict(
        reduce=dict(inputs=dict(inputs, piece_store=str(args.piece_store / args.master.lower()),
                                freeze=str(args.freeze), freeze_sha256=digest, require_same_fs=args.require_same_fs),
                    outputs=[str(collected / name) for name in ('reduce-status.json', 'collection.json')]),
        publish=dict(inputs=dict(inputs, jobs=str(args.jobs), shards=str(args.jobs / 'shards.txt'),
                                 freeze=str(args.freeze), freeze_sha256=digest,
                                 collection=str(collected / 'collection.json')),
                     outputs=list(map(str, release)), verification_work=str(args.out / 'verify'),
                     publish_work=str(args.out / 'publish-verify')),
        install=dict(inputs=dict(master=args.master, kit=str(args.kit), published=str(published),
                                 provenance=MEASURED),
                     outputs=[str(library / name) for name in (*install._view_names(contract),
                                                               'macro.json', 'views.json')]
                             + [str(library / 'liberty' / path.name) for path in release]
                             + [str(args.kit / install._loader_path(contract))]),
        opensta=dict(inputs=dict(master=args.master, kit=str(args.kit), installed_liberty=str(library / 'liberty'),
                                 required=args.require_opensta),
                     outputs=[str(args.out / 'opensta')]))
    for stage in planned.values():
        stage['status'] = 'planned'
    if args.skip_install:
        planned['install']['status'] = planned['opensta']['status'] = 'skipped'
    elif qualifier is None:
        planned['opensta']['status'] = 'unavailable'
    _atomic_json(args.out / 'pipeline-plan.json',
                 dict(schema_version=1, master=args.master, freeze_sha256=digest,
                      ready=ready['ready'], preflight=ready, stages=planned))
    return ready, planned


@contextmanager
def _stage(summary, **digests):
    start = time.monotonic()
    summary.update(status='pass', **digests)
    try:
        yield summary
    except (Exception, KeyboardInterrupt):
        summary['status'] = 'fail'
        raise
    finally:
        summary['elapsed_s'] = round(time.monotonic() - start, 6)


def _publish(args, collected, published, freeze_sha256, collection_sha256):
    options = dict(master=args.master, core=args.core, qualification=args.qualification)
    publish.publish(args.jobs, collected, published, freeze_sha256=freeze_sha256,
                    collection_sha256=collection_sha256, work_dir=args.out / 'publish-verify', **options)
    record = published / 'record.json'
    digest = shard_plan.sha256(_file(record).read_bytes())
    publish.verify_release(record, args.freeze, collected / 'collection.json', args.out / 'verify',
                           shipped_dir=published, **options)
    if shard_plan.sha256(_file(record).read_bytes()) != digest:
        raise ValueError('record.json changed during release verification')
    return digest


def _install(kit, master, published):
    legacy = any(os.path.lexists(kit / path) for path in (install._VIEW_LIBRARY, install._LOADER))
    if legacy:
        install.verify_views(kit)
    install.install_member_views(kit, master, published, provenance=MEASURED)
    install.verify_member_views(kit, master, provenance=MEASURED)
    if legacy:
        install.verify_views(kit)
    return legacy


def _verify_installed_release(directory, contract, record_sha256):
    _no_symlinks(directory)
    payload = _release_payload(directory, contract)
    raw = payload['record.json']
    if shard_plan.sha256(raw) != record_sha256:
        raise ValueError('Installed record.json differs from the verified publication digest')
    for entry in shard_plan.parse_json(raw)['files']:
        name = entry['filename']
        if shard_plan.sha256(payload[name]) != entry['sha256']:
            raise ValueError(f'Installed {name} differs from the verified publication digest')


def _execute(args, result, contract, locks):
    stages = result['stages']
    digest = result['freeze_sha256']
    collected, published = (args.out / name for name in ('collected', 'published'))
    with _stage(stages['reduce'], freeze_sha256=digest) as stage:
        code = _a2_helpers.reduce(argparse.Namespace(
            master=args.master, piece_store=args.piece_store, out=collected, freeze=args.freeze,
            prune_orphans=False, min_age_seconds=300, legacy_quiesced=False,
            core=args.core, qualification=args.qualification, verify_only=False,
            require_same_fs=args.require_same_fs))
        report = collected / 'reduce-status.json'
        if not code or report.is_file():
            status = shard_plan.parse_json(_file(report).read_bytes())
            if not isinstance(status, dict):
                raise ValueError('reduce-status.json: expected an object')
            keys = ('present_count', 'expected_count', 'missing_shards', 'invalid_shards')
            stage.update({key: status[key] for key in keys if key in status})
        if code:
            raise ValueError(f'SRAM reduction failed, see {report}')
        if status.get('status') != 'complete' or status.get('complete') is not True:
            raise ValueError('reduce-status.json: expected a completed reduction receipt')
        raw = _file(collected / 'collection.json').read_bytes()
        collection = shard_plan.parse_json(raw)
        if not isinstance(collection, dict) or collection.get('complete') is not True:
            raise ValueError('collection.json: expected complete coverage after reduction')
        collection_sha256 = shard_plan.sha256(raw)
        if status.get('collection_json_sha256') != collection_sha256:
            raise ValueError('collection.json: SHA-256 differs from reduce-status.json')
        stage['collection_sha256'] = result['collection_sha256'] = collection_sha256

    with _stage(stages['publish'], freeze_sha256=digest, collection_sha256=result['collection_sha256']) as stage:
        record = _publish(args, collected, published, digest, result['collection_sha256'])
        stage['record_sha256'] = result['record_sha256'] = record

    if args.skip_install:
        stages['install']['status'] = stages['opensta']['status'] = 'skipped'
        return
    installed = args.kit / contract.data['library'] / 'liberty'
    with _stage(stages['install'], record_sha256=record) as stage:
        stage['legacy_verified'] = _install(args.kit, args.master, published)
        _no_symlinks(installed)
        # Hold the installer's publication lock through qualification and the final receipt.
        locks.enter_context(shard_plan.output_lock(installed.parent.parent))
        _verify_installed_release(installed, contract, record)
    with _stage(stages['opensta'], record_sha256=record) as stage:
        qualify = _qualifier()
        if qualify is None:
            if args.require_opensta:
                raise ValueError('OpenSTA member qualification is unavailable')
            stage['status'] = 'unavailable'
        else:
            qualification = qualify(args.out / 'opensta', args.kit, args.master, installed)
            _verify_installed_release(installed, contract, record)
            stage['qualification'] = qualification


def _arguments(args, result):
    contract = _member(args.master)
    args.piece_store = _directory(args.piece_store, allow_missing=True)
    args.require_same_fs = getattr(args, 'require_same_fs', False) or args.piece_store.parent == args.out.parent
    _no_symlinks(args.piece_store / args.master.lower())
    args.jobs = _directory(args.jobs)
    args.kit = _directory(args.kit)
    if (args.core is None) != (args.qualification is None):
        raise ValueError('Supply both --core and --qualification')
    if args.core is not None:
        args.core = _directory(args.core)
        args.qualification = _file(args.qualification)
    if args.require_opensta and args.skip_install:
        raise ValueError('--require-opensta requires installation')
    if args.allow_incomplete_dry_run and not args.dry_run:
        raise ValueError('--allow-incomplete-dry-run requires --dry-run')
    args.freeze = args.jobs / 'freeze.json'
    shards = sweep.inventory(contract)
    frozen, result['freeze_sha256'] = _freeze(args.freeze, contract, shards)
    publish._launch_order(_file(args.jobs / 'shards.txt'), frozen, shards)
    for name in ('collected', 'published', 'publish-verify', 'verify', 'opensta'):
        _directory(args.out / name, allow_missing=True)
    for name in ('collection.json', 'reduce-status.json'):
        _no_symlinks(args.out / 'collected' / name)
    if not args.dry_run:
        if (args.out / 'published').exists():
            raise ValueError('published: release destination already exists')
        opensta = args.out / 'opensta'
        if not args.skip_install and any(path.is_symlink() for path in opensta.rglob('*')):
            raise ValueError('opensta: symbolic links are unsafe in the qualification directory')
    return contract, shards


def _refused_receipt(out, protected, report):
    label = shard_plan.sha256(os.fsencode(out))[:16]
    name = f'pipeline-result.{label}.json'
    normalized = Path('/') / os.path.abspath(out).lstrip('/')
    for parent in normalized.parents:
        receipt = parent / name
        if any(_overlap(receipt, path) for path in protected):
            continue
        with ExitStack() as stack:
            try:
                # Check ownership and pin each directory without following symlinks.
                directory = stack.enter_context(_a2_helpers.open_store(parent))
            except (OSError, ValueError):
                continue
            mode = os.fstat(directory).st_mode
            if mode & (stat.S_ISVTX | 0o022) or not mode & stat.S_IWUSR:
                continue
            raw = _json_bytes(report)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(name, flags, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(raw)
            except BaseException:
                os.unlink(name, dir_fd=directory)
                raise
            return receipt
    raise ValueError('No safe directory for the failure receipt')


def run(args):
    """Run or plan the release and record its outcome."""
    args = argparse.Namespace(**vars(args))
    result = dict(schema_version=1, master=args.master, mode='plan' if args.dry_run else 'run',
                  status='fail', freeze_sha256=None, collection_sha256=None, record_sha256=None,
                  stages={name: dict(status='not_run', elapsed_s=0) for name in STAGES})
    output, protected = None, set()
    try:
        output = _path(args.out)
        names = ('piece_store', 'jobs', 'kit', 'core', 'qualification')
        inputs, path_error = _input_paths({name: getattr(args, name) for name in names})
        protected = _protected_paths(inputs.values())
        vars(args).update(inputs)
        args.out = _directory(output, allow_missing=True)
        if any(_overlap(args.out, path) for path in protected):
            raise ValueError('--out must be separate from the piece store, jobs, kit and qualification inputs')
        args.out.mkdir(parents=True, exist_ok=True)
        receipt = args.out / RECEIPT
        with shard_plan.output_lock(args.out), ExitStack() as locks:
            if (args.dry_run and os.path.lexists(receipt)
                    and _a2_helpers.read_receipt(_file(receipt)).get('mode') != 'plan'):
                receipt = args.out / 'pipeline-plan-result.json'
            try:
                receipt.unlink(missing_ok=True)
                if path_error is not None:
                    raise path_error
                contract, shards = _arguments(args, result)
                if args.dry_run:
                    ready, planned = _plan(args, contract, shards, result['freeze_sha256'])
                    for name, stage in planned.items():
                        result['stages'][name]['status'] = stage['status']
                    if args.require_opensta and planned['opensta']['status'] == 'unavailable':
                        raise ValueError('OpenSTA member qualification is unavailable')
                    if not ready['ready'] and not args.allow_incomplete_dry_run:
                        raise ValueError('Piece store is incomplete, see pipeline-plan.json')
                else:
                    _execute(args, result, contract, locks)
                result['status'] = 'pass'
            except (Exception, KeyboardInterrupt) as exc:
                result['error'] = f'{type(exc).__name__}: {exc}'
            _atomic_json(receipt, result)
    except (Exception, KeyboardInterrupt) as exc:
        result.update(status='fail', error=f'{type(exc).__name__}: {exc}')
        try:
            if output is None:
                raise ValueError('No safe directory for the failure receipt')
            receipt = _refused_receipt(output, protected, result)
        except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as error:
            print(f'run: cannot write failure receipt: {error}', file=sys.stderr)
            print(shard_plan.canonical(result).decode('ascii'), file=sys.stderr)
            receipt = None
    if result['status'] == 'pass':
        return 0
    location = f' (receipt: {receipt})' if receipt is not None else ''
    print(f"run: {result['error']}{location}", file=sys.stderr)
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    audit = commands.add_parser('preflight', allow_abbrev=False, help='audit the piece store without simulation')
    audit.add_argument('--master', required=True, choices=(*MASTERS, 'all'))
    for slug in _a2_helpers.MASTERS:
        audit.add_argument(f'--freeze-{slug}', type=Path, help='defaults to freeze.json in the local jobs directory')
    release = commands.add_parser('run', allow_abbrev=False, help='reduce, publish, install and qualify a member')
    release.add_argument('--master', required=True, help='Option A2 master (' + ', '.join(MASTERS) + ')')
    for option in ('jobs', 'kit'):
        release.add_argument(f'--{option}', type=Path, required=True)
    for option in ('core', 'qualification'):
        release.add_argument(f'--{option}', type=Path)
    release.add_argument('--skip-install', action='store_true', help='stop after verifying the published release')
    release.add_argument('--require-same-fs', action='store_true',
                         help='refuse cross-filesystem copies (also enabled for sibling --piece-store and --out)')
    release.add_argument('--require-opensta', action='store_true', help='fail if member qualification is unavailable')
    release.add_argument('--dry-run', '--plan-only', action='store_true',
                         help='audit inputs and write a plan without running any stage')
    release.add_argument('--allow-incomplete-dry-run', action='store_true',
                         help='allow a plan to succeed while pieces are missing or invalid')
    for command in (audit, release):
        command.add_argument('--piece-store', type=Path, required=True)
        command.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'run':
        return run(args)
    freezes = {master: getattr(args, f'freeze_{slug}') for slug, master in _a2_helpers.MASTERS.items()}
    try:
        return preflight(args.piece_store, args.out, freezes, args.master)
    except (Exception, KeyboardInterrupt) as exc:
        print(f'preflight: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
