# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reserve holdout burns durably before any sealed evaluation can run."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import fcntl
import json
import math
import os
from pathlib import Path
import tempfile

MAX_BURNS = 3
GENESIS = '0' * 64
_OPTIMIZING = ContextVar('v40_optimizing', default=False)


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def parse_json(payload):
    """Decode JSON without discarding duplicate members or accepting nonfinite numbers."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate JSON key {key!r}')
            result[key] = value
        return result

    def finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError('JSON numbers must be finite')
        return value

    return json.loads(payload, object_pairs_hook=unique_object, parse_float=finite_float,
                      parse_constant=finite_float)


def digest(value):
    return sha256(canonical_json(value)).hexdigest()


@contextmanager
def optimization_scope():
    token = _OPTIMIZING.set(True)
    try:
        yield
    finally:
        _OPTIMIZING.reset(token)


def in_optimization():
    return _OPTIMIZING.get() or os.environ.get('ZPDK45_OPT_LOOP') == '1'


def _read_ledger(path):
    if not path.exists():
        return []
    try:
        data = parse_json(path.read_bytes())
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'burns'}
                or type(data['schema_version']) is not int or data['schema_version'] != 1):
            raise ValueError('invalid holdout ledger schema')
        burns = data['burns']
        if not isinstance(burns, list):
            raise ValueError('invalid holdout burn list')
        head = GENESIS
        counts = {}
        for record in burns:
            if (not isinstance(record, dict)
                    or set(record) != {'release', 'burn', 'candidate_sha256', 'previous_sha256', 'sha256'}):
                raise ValueError('invalid holdout burn record')
            release = record['release']
            if not isinstance(release, str) or not release.strip():
                raise ValueError('invalid holdout release')
            counts[release] = counts.get(release, 0) + 1
            if (type(record['burn']) is not int or record['burn'] != counts[release]
                    or counts[release] > MAX_BURNS or record['previous_sha256'] != head
                    or not isinstance(record['candidate_sha256'], str)
                    or len(record['candidate_sha256']) != 64
                    or any(c not in '0123456789abcdef' for c in record['candidate_sha256'])):
                raise ValueError('invalid holdout burn record')
            head = digest({name: value for name, value in record.items() if name != 'sha256'})
            if record['sha256'] != head:
                raise ValueError('invalid holdout burn hash')
        return burns
    except (ValueError, RecursionError) as error:
        raise ValueError('holdout ledger failed integrity verification') from error


def _write_atomic(path, payload):
    fd, name = tempfile.mkstemp(prefix='.holdout-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(name).unlink(missing_ok=True)


def evaluate_holdout(directory, release, candidate, evaluate, *, trusted_head=None):
    """Burn once for a JSON-serializable candidate, then return evaluate(candidate).

    Save the ledger and its head in the release owner's controlled directory.
    An optional independently saved head also detects replacement of the
    directory's state. A failed evaluation still consumes its reservation.
    """
    if in_optimization():
        raise ValueError('holdout is sealed during optimization')
    if not isinstance(release, str) or not release.strip() or not callable(evaluate):
        raise ValueError('a model release and evaluation callable are required')
    candidate_snapshot = canonical_json(candidate)
    candidate_hash = sha256(candidate_snapshot).hexdigest()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'holdout_ledger.json'
    anchor = directory / 'holdout_ledger.head'
    with (directory / '.holdout_ledger.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not anchor.exists():
            if path.exists():
                raise ValueError('holdout ledger is missing its commit head')
            _write_atomic(anchor, (GENESIS + '\n').encode())
        burns = _read_ledger(path)
        history = {GENESIS, *(burn['sha256'] for burn in burns)}
        if anchor.read_bytes().strip() not in {head.encode() for head in history}:
            raise ValueError('holdout ledger was rolled back or replaced')
        if trusted_head is not None and trusted_head not in history:
            raise ValueError('holdout ledger is missing the trusted history')
        number = 1 + sum(burn['release'] == release for burn in burns)
        if number > MAX_BURNS:
            raise ValueError(f'holdout burn limit reached for {release}')
        record = {'release': release, 'burn': number, 'candidate_sha256': candidate_hash,
                  'previous_sha256': burns[-1]['sha256'] if burns else GENESIS}
        record['sha256'] = digest(record)
        _write_atomic(path, canonical_json({'schema_version': 1, 'burns': [*burns, record]}) + b'\n')
        # A crash between writes leaves a longer valid history. The callback
        # starts only after its reservation is anchored.
        _write_atomic(anchor, (record['sha256'] + '\n').encode())
    return evaluate(parse_json(candidate_snapshot))
