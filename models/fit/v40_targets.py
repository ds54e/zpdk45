# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read declared training inputs and keep excluded data out of fit state."""

from contextlib import contextmanager
import csv
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from types import MappingProxyType

from tools._receipt_io import read_file, trusted_parent
from tools.release_closure import open_directory, safe_path

ROOT = Path(__file__).resolve().parents[2]
VAULT = ROOT / 'build' / 'holdout_vault'
FAMILIES = tuple(f'{p}fet_{kind}' for kind in ('core', 'hvt', 'thkox') for p in 'np')
EXCLUDED = frozenset(('holdout', 'holdout_temperatures_c', 'holdout_targets'))
TOKEN = re.compile(r'(?P<string>"(?:\\.|[^"\\])*")(?P<colon>\s*:)?|[{}\[\]:,]|[^{}\[\]:,"\s]+')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()


@contextmanager
def output_parent(path):
    """Pin each directory without following symlinks, then check the parent mode."""
    path = Path(path).absolute()
    if '..' in path.parts or not path.name:
        raise ValueError('invalid output path')
    fd = os.open(path.anchor, DIR_FLAGS)
    try:
        for component in path.parent.parts[1:]:
            child = os.open(component, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        trusted_parent(fd)
        try:
            existing = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(existing.st_mode):
                raise ValueError('output must be a regular file')
        yield fd, path.name
    finally:
        os.close(fd)


def atomic_json(destination, data):
    fd, name = destination
    temp = '.refit-' + secrets.token_hex(16)
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json_bytes(data))
            stream.flush()
            os.fsync(stream.fileno())
        trusted_parent(fd)
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def reject_excluded_path(path):
    if any('holdout' in part.casefold() for part in path.parts):
        raise ValueError('holdout paths are excluded from training')


def training_path(path):
    path = Path(path).expanduser()
    # Refuse the lexical name before any filesystem access. Do not follow
    # symlinks, including aliases that would traverse an excluded component.
    reject_excluded_path(path)
    if '..' in path.parts:
        raise ValueError('training paths must not contain parent traversal')
    return safe_path(path)


def training_bytes(path):
    source = training_path(path)
    with open_directory(source.parent) as parent:
        return read_file(parent, source.name, limit=sys.maxsize - 1)


def training_json(raw):
    """Remove excluded JSON values before decoding the training document."""
    text = raw.decode('utf-8')
    tokens = iter(TOKEN.finditer(text))
    parts, receipts = [], []
    offset = 0
    for key in tokens:
        if not key['colon'] or json.loads(key['string']) not in EXCLUDED:
            continue
        first = current = next(tokens, None)
        if first is None:
            raise ValueError('missing excluded JSON value')
        depth = int(current[0] in ('{', '['))
        while depth:
            current = next(tokens, None)
            if current is None:
                raise ValueError('unterminated excluded JSON value')
            depth += int(current[0] in ('{', '[')) - int(current[0] in ('}', ']'))
        if first[0] in (',', '}', ']', ':'):
            raise ValueError('invalid excluded JSON value')
        parts.extend((text[offset:first.start()], 'null'))
        offset = current.end()
        receipts.append(digest(text[first.start():offset].encode()))

    def training_object(pairs):
        result = {}
        for key, value in pairs:
            if key in EXCLUDED:
                continue
            if key in result:
                raise ValueError(f'duplicate training key {key}')
            result[key] = value
        return result

    parts.append(text[offset:])
    return json.loads(''.join(parts), object_pairs_hook=training_object), tuple(receipts)


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(freeze, value))
    return value


@dataclass(frozen=True)
class TrainingTargets:
    rows: tuple
    sha256s: MappingProxyType
    exclusion_sha256s: MappingProxyType


def _cube_sources(directory):
    root = training_path(directory)
    if not root.is_dir():
        raise ValueError('training cube must be a directory')
    for path in sorted(root.rglob('*')):
        if path.suffix.casefold() not in ('.csv', '.json'):
            continue
        source = training_path(path)
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError('training cube file must be inside its input directory')
        yield path.relative_to(root).as_posix(), source


def _cube(directory, stage, family, hashes, exclusions):
    """Read CSV rows or JSON rows with optional shared fields in a rows object.

    The driver consumes signed SI targets and bands by metric, with geometry
    in nm and temperature in Celsius.
    """
    records = []
    for name, path in _cube_sources(directory):
        raw = training_bytes(path)
        source = f'{stage}/{name}'
        hashes[source] = digest(raw)
        if path.suffix.casefold() == '.json':
            doc, receipts = training_json(raw)
            if receipts:
                exclusions[source] = receipts
            if isinstance(doc, dict):
                defaults = {k: v for k, v in doc.items() if k != 'rows'}
                rows = [defaults | row for row in doc['rows']]
            else:
                rows = doc
        else:
            rows = csv.DictReader(io.StringIO(raw.decode('utf-8')))
            if not rows.fieldnames or EXCLUDED.intersection(rows.fieldnames):
                raise ValueError(f'{source}: expected an unsplit training cube')
        for index, row in enumerate(rows):
            if any(row.get(key) == 'holdout' for key in ('split', 'use', 'role')):
                raise ValueError(f'{source}: expected an unsplit training cube')
            device = row.get('family', row.get('device'))
            if device not in FAMILIES:
                raise ValueError(f'{source}: unknown row family')
            if device == family:
                records.append((source, index, row))
    if not records:
        raise ValueError(f'{stage} has no training cube rows for {family}')

    # Stable ranking keeps the split independent of row values and fit seed.
    def split_key(index):
        source, position, _ = records[index]
        return digest(f'{family}/{source}:{position}'.encode()), source, position

    excluded = set(sorted(range(len(records)), key=split_key)[:len(records) // 5])
    VAULT.parent.mkdir(exist_ok=True)
    with open_directory(VAULT.parent) as parent:
        try:
            os.mkdir(VAULT.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    indices = [[source, index] for i, (source, index, _) in enumerate(records) if i in excluded]
    inventory = {name: sha for name, sha in hashes.items() if name.startswith(stage + '/')}
    split = digest(json_bytes(inventory))
    with output_parent(VAULT / f'{family}-{stage}-{split}.json') as destination:
        atomic_json(destination, indices)
    return [dict(row, source=source, id=f'{source}:{index}', kind='cube', cube=stage)
            for i, (source, index, row) in enumerate(records) if i not in excluded]


def load_training_targets(family, *, s3_dir=None, s4_dir=None):
    """Return immutable training rows, input hashes, and exclusion receipts."""
    if family not in FAMILIES:
        raise ValueError(f'unknown transistor family {family}')
    cubes = [(stage, training_path(directory))
             for stage, directory in (('s3', s3_dir), ('s4', s4_dir)) if directory is not None]
    polarity, kind = family[0], family.split('_')[1]
    hashes, exclusions = {}, {}

    def read(name):
        raw = training_bytes(ROOT / 'models' / 'targets' / name)
        document, receipts = training_json(raw)
        hashes[name] = digest(raw)
        if receipts:
            exclusions[name] = receipts
        return document

    name = polarity + 'mos.json'
    if kind == 'core':
        rows = [dict(row, kind='core') for row in read(name)]
    elif kind == 'hvt':
        doc = read('hvt/' + name)
        rows = [dict(row, kind='hvt', common_conditions=doc['common_conditions'])
                for row in doc['nominal']]
    else:
        doc = read('thkox/' + name)
        rows = [dict(row, kind='thkox', common_conditions=doc['common_conditions'])
                for row in doc['rows']
                if row['use'] in ('fit', 'fit_fixed')]
        ac = read(f'thkox/ac13/{polarity}-fit.json')
        if ac['use'] != 'fit':
            raise ValueError('AC input is not designated for fitting')
        rows.extend(dict(row, id=f'ac13:{i}', kind='ac13', observables=ac['observables'],
                         bias=dict(zip(ac['key_fields'], row['key'], strict=True)))
                    for i, row in enumerate(ac['rows']))

    if kind != 'core':
        temp = read(f'v21_temp/{family}.json')
        if temp['device'] != family:
            raise ValueError('temperature data belongs to another device')
        rows.extend(dict(temp['targets'][str(t)], id=f'temp:{t}', kind='temperature',
                         temperature_C=t, W_nm=temp['width_nm'], L_nm=temp['length_nm'],
                         supply_V=temp['supply_v'], param_bounds=temp['param_bounds'])
                    for t in temp['fit_temperatures_c'])

    for stage, directory in cubes:
        rows.extend(_cube(directory, stage, family, hashes, exclusions))
    return TrainingTargets(tuple(map(freeze, rows)), freeze(hashes), freeze(exclusions))
