#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Load check manifests and partition checks by estimated wall time."""

import sys
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from collections.abc import Mapping
from fractions import Fraction
import heapq
import json
import math
import os
import stat


KINDS = ('check', 'standalone')
SRAM_REPLAY = ('sram/core', 'sram/functional')
MANIFEST_FIELDS = {'schema_version', 'kind', 'name', 'script', 'typical_seconds',
                   'colocation_group'}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key!r}')
        result[key] = value
    return result


def _finite_float(literal):
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f'Nonfinite JSON number: {literal}')
    return value


def _read_manifest(directory, name):
    try:
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError('Expected a regular file without symlinks')
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, dir_fd=directory), encoding='utf-8') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Manifest changed file type')
            return json.load(stream, object_pairs_hook=_unique_object,
                             parse_float=_finite_float, parse_constant=_finite_float)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f'{name}: {error}') from error


def _name(value, label):
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f'Invalid {label}: {value!r}')
    return value


def _script(value):
    value = _name(value, 'script')
    script = PurePosixPath(value)
    if script.is_absolute() or not script.parts or '..' in script.parts or (
            script.as_posix() != value or '\\' in value):
        raise ValueError(f'Expected a repository-relative script path: {value!r}')
    return value


def _duration(value):
    if (type(value) not in (int, float) or value <= 0
            or (type(value) is float and not math.isfinite(value))):
        raise ValueError('typical_seconds must be a finite positive number')
    return Fraction(str(value))


def _timing_entry(entry):
    name = _name(entry.get('name'), 'name')
    duration = _duration(entry.get('typical_seconds'))
    group = entry.get('colocation_group')
    if 'colocation_group' in entry:
        _name(group, 'colocation_group')
    return name, duration, group


def _manifest(entry):
    if not isinstance(entry, dict):
        raise ValueError('Expected a JSON object')
    unknown = entry.keys() - MANIFEST_FIELDS
    if unknown:
        raise ValueError(f'Unknown manifest keys: {", ".join(sorted(unknown))}')
    if type(entry.get('schema_version')) is not int or entry['schema_version'] != 1:
        raise ValueError('Expected schema_version 1')
    if entry.get('kind') not in KINDS:
        raise ValueError(f'Unknown kind: {entry.get("kind")!r}')
    _timing_entry(entry)
    _script(entry.get('script'))
    return entry


def _base_entries(entries, kind):
    if isinstance(entries, Mapping):
        for name, entry in sorted(entries.items()):
            if isinstance(entry, str):
                entry = {'script': entry}
            if entry.get('name', name) != name:
                raise ValueError(f'Base registry name differs from key: {name!r}')
            yield dict(entry, name=name, kind=kind)
    elif entries is not None:
        for entry in entries:
            if kind == 'standalone' and isinstance(entry, str):
                entry = {'name': entry, 'script': entry}
            yield dict(entry, kind=kind)


def load_registry(registry_dir, *, base_checks=None, base_standalone=None):
    """Return checks and standalone maps keyed by name, with unique names and scripts.

    Base entries can be row iterables or name-to-row or name-to-script mappings.
    Base standalone entries can also be script paths, used as their names.
    Base rows may omit estimates until they are passed to the shard planner.
    """
    result = {'checks': {}, 'standalone': {}}
    names, scripts = set(), set()

    def add(entry):
        name = _name(entry.get('name'), 'name')
        script = _script(entry.get('script'))
        if name in names:
            raise ValueError(f'Duplicate check name: {name!r}')
        if script in scripts:
            raise ValueError(f'Duplicate script path: {script!r}')
        names.add(name)
        scripts.add(script)
        bucket = 'checks' if entry['kind'] == 'check' else 'standalone'
        result[bucket][name] = entry

    for kind, entries in zip(KINDS, (base_checks, base_standalone)):
        for entry in _base_entries(entries, kind):
            if 'typical_seconds' in entry:
                _timing_entry(entry)
            add(entry)

    path = Path(registry_dir).absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError(f'Symlink in registry path: {part}')
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in sorted(os.listdir(fd)):
            if name.endswith('.json'):
                entry = _read_manifest(fd, name)
                try:
                    add(_manifest(entry))
                except ValueError as error:
                    raise ValueError(f'{name}: {error}') from error
    finally:
        os.close(fd)
    return result


def partition_lpt_shards(items, *, shard_count, shard_index):
    """Return the input rows assigned to the given one-based LPT shard.

    Rows with the same colocation_group form one job with their summed estimate.
    The SRAM replay pair also forms one job, joining their groups if necessary.
    Ties use the first member name alphabetically and then the lowest shard index.
    """
    if (type(shard_count) is not int or type(shard_index) is not int
            or not 1 <= shard_index <= shard_count):
        raise ValueError('Expected integers with 1 <= shard_index <= shard_count')

    groups, rows, seconds, memberships = {}, {}, {}, {}
    for entry in items:
        name, duration, group = _timing_entry(entry)
        if name in rows:
            raise ValueError(f'Duplicate check name: {name!r}')
        key = ('group', group) if group is not None else ('name', name)
        groups.setdefault(key, []).append(name)
        rows[name], seconds[name], memberships[name] = entry, duration, key
    if all(name in memberships for name in SRAM_REPLAY):
        core, replay = (memberships[name] for name in SRAM_REPLAY)
        if core != replay:
            groups[core].extend(groups.pop(replay))

    jobs = [(sum(seconds[name] for name in members), min(members), members)
            for members in groups.values()]
    # More shards than jobs just produce trailing empty shards.
    loads = [(0, index) for index in range(1, min(shard_count, len(jobs)) + 1)]
    shards = {}
    for duration, _, members in sorted(jobs, key=lambda job: (-job[0], job[1])):
        load, index = loads[0]
        heapq.heapreplace(loads, (load + duration, index))
        shards.setdefault(index, []).extend(sorted(members, key=lambda name: (-seconds[name], name)))
    assigned = [name for shard in shards.values() for name in shard]
    if len(assigned) != len(rows) or set(assigned) != rows.keys():
        raise RuntimeError('Shards must assign every item exactly once')
    return [rows[name] for name in shards.get(shard_index, ())]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    load = commands.add_parser('load')
    load.add_argument('registry_dir', type=Path)
    partition = commands.add_parser('partition-shards')
    partition.add_argument('registry_dir', type=Path)
    partition.add_argument('--shard', required=True, metavar='K/N')
    args = parser.parse_args(argv)
    try:
        result = load_registry(args.registry_dir)
        if args.command == 'partition-shards':
            index, count = map(int, args.shard.split('/'))
            items = [*result['checks'].values(), *result['standalone'].values()]
            shard = partition_lpt_shards(items, shard_count=count, shard_index=index)
            result = {'shard_index': index, 'shard_count': count, 'items': shard}
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (OSError, ValueError) as error:
        parser.exit(2, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    main()
