#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Share an installed kit across tests and select a complete fast test set."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import errno
from fractions import Fraction
import hashlib
import json
import math
import os
import shutil
import stat

from tools.shard_plan import parse_json


MANIFEST = 'fixture-manifest.json'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
MAX_SEARCH_NODES = 50_000


def _unlinked_path(path):
    path = Path(path).absolute()
    for candidate in (*reversed(path.parents), path):
        if candidate.is_symlink():
            raise ValueError(f'Symlink in fixture path: {candidate}')
    return Path(os.path.normpath(path))


def _paths(source, destination):
    source, destination = map(_unlinked_path, (source, destination))
    if destination.is_relative_to(source):
        raise ValueError('Destination must be outside the source tree')
    return source, destination


def _copy_tree(source_fd, destination):
    for name in sorted(os.listdir(source_fd)):
        target = destination / name
        mode = os.stat(name, dir_fd=source_fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            child_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=source_fd)
            try:
                target.mkdir(mode=0o700)
                _copy_tree(child_fd, target)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(mode):
            with os.fdopen(os.open(name, READ_FLAGS, dir_fd=source_fd), 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f'Source entry changed type: {name}')
                with target.open('xb') as copy:
                    shutil.copyfileobj(stream, copy)
        else:
            raise ValueError(f'Symlink or special file in source tree: {name}')


def _copy_directory(source, destination):
    fd = os.open(source, DIRECTORY_FLAGS)
    try:
        _copy_tree(fd, destination)
    finally:
        os.close(fd)


def create_readonly_fixture(src_pdk, dst_dir):
    """Copy a stable installed kit and return the absolute sealed fixture path."""
    source, destination = _paths(src_pdk, dst_dir)
    destination.mkdir(mode=0o700)
    try:
        _copy_directory(source, destination)
        files = {}
        for path in destination.rglob('*'):
            if path.is_file():
                with path.open('rb') as stream:
                    files[path.relative_to(destination).as_posix()] = (
                        hashlib.file_digest(stream, 'sha256').hexdigest()
                    )
        manifest = destination / MANIFEST
        with manifest.open('x', encoding='utf-8') as stream:
            json.dump({'schema_version': 1, 'files': files}, stream,
                      sort_keys=True, separators=(',', ':'))
            stream.write('\n')
        for directory, _, filenames in os.walk(destination, topdown=False):
            directory = Path(directory)
            for name in filenames:
                (directory / name).chmod(0o444)
            directory.chmod(0o555)
    except BaseException:
        teardown_readonly_fixture(destination)
        raise
    return destination


def _teardown_stat(parent, name, expected=None):
    info = os.lstat(name, dir_fd=parent)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f'Symlink in fixture tree: {name}')
    if expected is not None and not os.path.samestat(info, expected):
        raise ValueError(f'Fixture entry was replaced: {name}')
    return info


@contextmanager
def _teardown_fd(parent, name, info, flags):
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except OSError:
        _teardown_stat(parent, name, info)
        raise
    try:
        if not os.path.samestat(os.fstat(fd), info):
            raise ValueError(f'Fixture entry was replaced: {name}')
        yield fd
    finally:
        os.close(fd)


def _teardown_contents(directory, *, remove):
    for name in sorted(os.listdir(directory)):
        info = _teardown_stat(directory, name)
        if stat.S_ISDIR(info.st_mode):
            _teardown_directory(directory, name, info, remove=remove)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Special file in fixture tree: {name}')
        elif remove:
            with _teardown_fd(directory, name, info, READ_FLAGS) as fd:
                current = _teardown_stat(directory, name, info)
                if current.st_nlink == 1:
                    os.fchmod(fd, stat.S_IMODE(current.st_mode) | stat.S_IWUSR)
                _teardown_stat(directory, name, info)
                os.unlink(name, dir_fd=directory)


def _teardown_directory(parent, name, info, *, remove):
    with _teardown_fd(parent, name, info, DIRECTORY_FLAGS) as directory:
        if os.fstat(directory).st_uid != os.geteuid():
            raise ValueError(f'Fixture directory must be owned by the effective UID: {name}')
        if remove:
            _teardown_stat(parent, name, info)
            os.fchmod(directory, 0o700)
        _teardown_contents(directory, remove=remove)
        if remove:
            _teardown_stat(parent, name, info)
            try:
                os.rmdir(name, dir_fd=parent)
            except OSError as error:
                # Diagnose a symlink added after the directory listing.
                _teardown_stat(parent, name, info)
                if error.errno == errno.ENOTEMPTY:
                    _teardown_contents(directory, remove=False)
                raise


def teardown_readonly_fixture(fixture):
    """Remove a quiescent fixture whose directories belong to the effective UID.

    The caller must keep the fixture tree and its entry in the parent directory
    stable throughout teardown, including coordinating with other processes
    running as the same UID. Teardown scans for symlinks and validates directory
    ownership before removal, then sets each opened directory to owner-only
    mode 0700 before removing its contents.
    """
    fixture = _unlinked_path(fixture)
    if fixture == fixture.parent:
        raise ValueError('The fixture cannot be the filesystem root')
    with ExitStack() as ancestors:
        parent = os.open(fixture.anchor, DIRECTORY_FLAGS)
        ancestors.callback(os.close, parent)
        for name in fixture.parent.parts[1:]:
            info = _teardown_stat(parent, name)
            parent = ancestors.enter_context(_teardown_fd(parent, name, info, DIRECTORY_FLAGS))
        info = _teardown_stat(parent, fixture.name)
        _teardown_directory(parent, fixture.name, info, remove=False)
        # Recheck entries at their use sites in case the tree changed since the scan.
        _teardown_directory(parent, fixture.name, info, remove=True)


def make_tech_overlay(readonly_fixture, overlay_dir):
    """Return a writable checkout with private tech/ and links into a sealed fixture."""
    source, destination = _paths(readonly_fixture, overlay_dir)
    if (source.stat().st_mode != stat.S_IFDIR | 0o555
            or (source / MANIFEST).lstat().st_mode != stat.S_IFREG | 0o444
            or (source / 'tech').lstat().st_mode != stat.S_IFDIR | 0o555):
        raise ValueError('Expected a sealed fixture containing tech/')
    destination.mkdir(mode=0o700)
    try:
        tech = destination / 'tech'
        tech.mkdir(mode=0o700)
        _copy_directory(source / 'tech', tech)
        for entry in source.iterdir():
            if entry.name != 'tech':
                if entry.lstat().st_mode not in (stat.S_IFDIR | 0o555, stat.S_IFREG | 0o444):
                    raise ValueError(f'Unsealed fixture entry: {entry.name}')
                (destination / entry.name).symlink_to(entry)
    except BaseException:
        shutil.rmtree(destination)
        raise
    return destination


def _seconds(value, label):
    if (type(value) not in (int, float) or value < 0
            or (type(value) is float and not math.isfinite(value))):
        raise ValueError(f'{label} must be a finite nonnegative number')
    return Fraction(str(value))


def _identifiers(values, label):
    if isinstance(values, (str, bytes)):
        raise ValueError(f'{label} must be a collection of names')
    result = tuple(values)
    if any(not isinstance(value, str) or not value.strip() for value in result):
        raise ValueError(f'{label} must contain nonempty names')
    return result


def _greedy_cover(remaining, kills, costs):
    selected = []
    while remaining:
        gains = {name: len(mutants & remaining) for name, mutants in kills.items()}
        name = min((name for name, gain in gains.items() if gain),
                   key=lambda name: (costs[name] / gains[name], costs[name], name))
        selected.append(name)
        remaining -= kills[name]
    return tuple(selected)


def _minimum_cover(remaining, kills, costs, budget):
    best = _greedy_cover(remaining, kills, costs)
    best_cost = sum(costs[name] for name in best)
    if not best_cost:
        return best, best_cost

    ordered = sorted(kills, key=lambda name: (costs[name], name))
    covering = {mutant: [] for mutant in remaining}
    for name in ordered:
        for mutant in kills[name] & remaining:
            covering[mutant].append(name)

    # Branch on the least-covered mutant. The same uncovered set always
    # has the same options since picked modules have no remaining kills.
    seen = {}
    pending = [(remaining, 0, ())]
    for _ in range(MAX_SEARCH_NODES):
        if not pending:
            break
        uncovered, cost, selected = pending.pop()
        if cost > budget or cost >= min(best_cost, seen.get(uncovered, best_cost)):
            continue
        if not uncovered:
            best, best_cost = selected, cost
            continue
        seen[uncovered] = cost
        gains = [(name, len(mutants & uncovered)) for name, mutants in kills.items()]
        cheapest_kill = min(costs[name] / gain for name, gain in gains if gain)
        lower_bound = cost + cheapest_kill * len(uncovered)
        if lower_bound > budget or lower_bound >= best_cost:
            continue
        pivot = min(uncovered, key=lambda mutant: (len(covering[mutant]), mutant))
        for name in reversed(covering[pivot]):
            pending.append((uncovered - kills[name], cost + costs[name], (*selected, name)))
    return best, best_cost


def weighted_set_cover(modules, *, budget_s=300.0, mandatory=()):
    """Return the best complete cover found by greedy selection and bounded search.

    Each row supplies name, wall_s and mutants_killed. A row can also declare
    required_mutants to record known mutants independently of observed kills.
    Mandatory module names are included in the order supplied.
    """
    budget = _seconds(budget_s, 'budget_s')
    mandatory = tuple(dict.fromkeys(_identifiers(mandatory, 'mandatory')))
    costs, kills, required = {}, {}, set()
    for module in modules:
        if not isinstance(module, Mapping):
            raise ValueError('Expected a module object')
        name = module.get('name')
        if not isinstance(name, str) or not name.strip() or name in costs:
            raise ValueError(f'Invalid or duplicate module name: {name!r}')
        costs[name] = _seconds(module.get('wall_s'), f'{name} wall_s')
        kills[name] = frozenset(_identifiers(module['mutants_killed'], 'mutants_killed'))
        required.update(_identifiers(module.get('required_mutants', ()), 'required_mutants'))
    missing = set(mandatory) - costs.keys()
    if missing:
        raise ValueError(f'Missing mandatory modules: {", ".join(sorted(missing))}')
    universe = frozenset().union(*kills.values())
    if required - universe:
        raise ValueError(f'Uncoverable mutants: {", ".join(sorted(required - universe))}')
    if not universe:
        raise ValueError('Mutant universe is empty')
    remaining = universe.difference(*(kills.pop(name) for name in mandatory))
    mandatory_cost = sum(costs[name] for name in mandatory)
    if mandatory_cost > budget:
        raise ValueError('Mandatory modules alone exceed budget_s')
    selected, cost = _minimum_cover(remaining, kills, costs, budget - mandatory_cost)
    total = mandatory_cost + cost
    if total > budget:
        raise ValueError('Best cover found exceeds budget_s')
    return {'selected': [*mandatory, *selected], 'total_wall_s': float(total),
            'coverage_pct': 100.0}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build-fixture')
    build.add_argument('src_pdk', type=Path)
    build.add_argument('dst_dir', type=Path)
    select = commands.add_parser('select-fast-set')
    select.add_argument('modules', type=Path, help='JSON array of module timing and kill records')
    select.add_argument('--budget-s', type=float, default=300.0)
    select.add_argument('--mandatory', action='append', default=[])
    args = parser.parse_args(argv)
    try:
        if args.command == 'build-fixture':
            print(create_readonly_fixture(args.src_pdk, args.dst_dir) / MANIFEST)
        else:
            modules = parse_json(args.modules.read_bytes())
            if not isinstance(modules, list):
                raise ValueError('Expected a JSON array of module objects')
            result = weighted_set_cover(modules, budget_s=args.budget_s, mandatory=args.mandatory)
            print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    main()
