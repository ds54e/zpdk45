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
from tools.strict_io import parse_strict_json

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


def _holdout_name(value):
    return isinstance(value, str) and 'holdout' in value.strip().casefold()


def reject_excluded_path(path):
    # A checkout's location is independent of the names of its inputs.
    path = Path(path).absolute()
    if path.is_relative_to(ROOT):
        path = path.relative_to(ROOT)
    if any(_holdout_name(part) for part in path.parts):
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


def _holdout_tag(row):
    return any(key.strip().casefold() in ('split', 'use', 'role') and _holdout_name(value)
               for key, value in row.items())


def training_json(raw, *, cube=False):
    """Remove excluded JSON values before decoding the training document."""
    text = raw.decode('utf-8')
    tokens = iter(TOKEN.finditer(text))
    parts, receipts = [], []
    brackets = {'{': '}', '[': ']'}
    offset = 0
    for key in tokens:
        if not key['colon']:
            continue
        name = json.loads(key['string']).strip().casefold()
        if 'holdout' not in name:
            continue
        first = current = next(tokens, None)
        if first is None:
            raise ValueError('missing excluded JSON value')
        if first['colon'] or first[0] in (',', '}', ']', ':'):
            raise ValueError('invalid excluded JSON value')
        closing = [brackets[first[0]]] if first[0] in brackets else []
        while closing:
            current = next(tokens, None)
            if current is None:
                raise ValueError('unterminated excluded JSON value')
            if current[0] in brackets:
                closing.append(brackets[current[0]])
            elif current[0] in ('}', ']') and current[0] != closing.pop():
                raise ValueError('mismatched brackets in excluded JSON value')

        # Preserve only the truth value of a row flag until its parent is known.
        flag = False
        if name in ('holdout', 'holdout_flag', 'is_holdout'):
            if first[0] in brackets:
                flag = bool(text[first.end():current.start()].strip())
            elif first['string']:
                flag = first['string'] != '""'
            else:
                flag = bool(parse_strict_json(first[0], 'holdout flag'))
        parts.extend((text[offset:first.start()], 'true' if flag else 'null'))
        offset = current.end()
        receipts.append(digest(text[first.start():offset].encode()))

    def training_object(pairs):
        result = {}
        for key, value in pairs:
            if _holdout_name(key):
                if value:
                    result['holdout'] = True
                continue
            if key in result:
                raise ValueError(f'duplicate training key {key}')
            result[key] = value
        return result

    def keep_row(row):
        if not isinstance(row, dict) or not (row.get('holdout') or _holdout_tag(row)):
            return True
        if cube:
            # Vault indices refer to positions in the original cube files.
            raise ValueError('holdout row is excluded from training')
        return False

    def clean(value):
        if isinstance(value, dict):
            value.pop('holdout', None)
            for key, item in value.items():
                value[key] = clean(item)
        elif isinstance(value, list):
            return [clean(row) for row in value if keep_row(row)]
        return value

    parts.append(text[offset:])
    document = json.loads(''.join(parts), object_pairs_hook=training_object)
    if cube and isinstance(document, dict):
        keep_row(document)
    return clean(document), tuple(receipts)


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
        is_csv = path.suffix.casefold() == '.csv'
        if not is_csv:
            doc, receipts = training_json(raw, cube=True)
            if receipts:
                exclusions[source] = receipts
            rows = doc.get('rows', [doc]) if isinstance(doc, dict) else doc
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError(f'{source}: expected JSON cube row objects')
            if isinstance(doc, dict) and 'rows' in doc:
                defaults = {k: v for k, v in doc.items() if k != 'rows'}
                rows = [defaults | row for row in rows]
        else:
            rows = csv.DictReader(io.StringIO(raw.decode('utf-8')))
            headers = [field.strip().casefold() for field in rows.fieldnames or ()]
            if not headers or any(map(_holdout_name, headers)):
                raise ValueError(f'{source}: expected an unsplit training cube')
            if len(set(headers)) != len(headers):
                raise ValueError(f'{source}: duplicate CSV column')
        for index, row in enumerate(rows):
            invalid = (None in row or any(map(_holdout_name, row.values()))
                       if is_csv else _holdout_tag(row))
            if invalid:
                raise ValueError(f'{source}: expected an unsplit training cube')
            device = row.get('family', row.get('device'))
            if device not in FAMILIES:
                raise ValueError(f'{source}: unknown row family')
            if device == family:
                records.append((source, index, row))
    if not records:
        raise ValueError(f'{stage} has no training cube rows for {family}')
    if len(records) < 2:
        raise ValueError(f'{stage} needs at least two rows to split training and holdout for {family}')

    # Stable ranking keeps the split independent of row values and fit seed.
    def split_key(index):
        source, position, _ = records[index]
        return digest(f'{family}/{source}:{position}'.encode()), source, position

    excluded = set(sorted(range(len(records)), key=split_key)[:max(1, len(records) // 5)])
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
