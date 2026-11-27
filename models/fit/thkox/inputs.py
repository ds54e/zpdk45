# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verified input inventory and fresh outputs for one thick-oxide device."""
import hashlib
import json
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[3]
RUN_ROOT = Path('build/model-fit/thkox')
MANIFEST = 'models/targets/thkox/SHA256SUMS'
MANIFEST_SHA256 = 'e101dab16b6a47f81fae42b07020683a8db5d24c2c91e97624886317d57aaf8a'
CRITERIA = 'checks/models/thkox/criteria.py'
REPLAY_METHOD = 'models/fit/thkox/replay-method.yaml'


def frozen(polarity):
    if polarity not in ('n', 'p'):
        raise ValueError(f'unknown polarity {polarity}')
    return (f'models/targets/thkox/{polarity}mos.json',
            f'devices/thkox/{polarity}fet_thkox.json', CRITERIA)


def declared(polarity):
    return (
        *frozen(polarity), MANIFEST, 'sources/ngspice-44.2-bsim4-oxide.json',
        'env/tools.lock.json', 'env/python_requirement.py', REPLAY_METHOD,
        'models/fit/__init__.py',
        'models/fit/hvt/__init__.py', 'models/fit/hvt/inputs.py',  # shared file-access guard
        *(f'models/fit/thkox/{name}.py' for name in
          ('__init__', '__main__', 'inputs', 'nominal', 'spice', 'search', 'records')),
    )


def verified(polarity, *, root=ROOT):
    """Return the exact bytes verified against the freeze, including its manifest."""
    paths = frozen(polarity)
    manifest = (root / MANIFEST).read_bytes()
    if hashlib.sha256(manifest).hexdigest() != MANIFEST_SHA256:
        raise ValueError(f'stale frozen manifest {MANIFEST}')
    pins = {name: digest for digest, name in (line.split() for line in manifest.decode().splitlines())}
    files = {MANIFEST: manifest}
    for path in paths:
        files[path] = (root / path).read_bytes()
        if hashlib.sha256(files[path]).hexdigest() != pins[path]:
            raise ValueError(f'stale frozen input {path}')
    return files


def inventory(polarity):
    paths = declared(polarity)
    missing = [path for path in paths if not (ROOT / path).is_file()]
    if missing:
        raise ValueError(f'{polarity}MOS: missing thick-oxide inputs: ' + ', '.join(missing))
    files = verified(polarity)
    return {path: hashlib.sha256(files[path] if path in files else
                                 (ROOT / path).read_bytes()).hexdigest() for path in paths}


def contract(polarity, *, root=ROOT):
    name = polarity + 'fet_thkox'
    _, path, _ = frozen(polarity)
    doc = json.loads(verified(polarity, root=root)[path])
    from checks.models.thkox.criteria import validate_classes
    validate_classes([doc])
    if doc['name'] != name or doc['polarity'] != polarity + 'mos':
        raise ValueError(f'thick-oxide contract/model mismatch for {name}')
    return doc


def run_parent(polarity):
    frozen(polarity)  # validate the selector before constructing a path
    parent = ROOT / RUN_ROOT / polarity
    if parent.resolve() != parent:
        raise ValueError('thick-oxide output must be inside its polarity directory')
    return parent


def new_run(polarity, mode='defaults'):
    if mode not in ('defaults', 'fit', 'replay'):
        raise ValueError('unknown thick-oxide run mode')
    parent = run_parent(polarity)
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=parent, prefix=mode + '-'))


def run_paths(scratch, execution_log):
    """Native execution belongs to one fresh polarity-specific run."""
    if scratch is None:
        raise ValueError('a fresh thick-oxide output directory is required')
    output = Path(scratch).absolute()
    parent = ROOT / RUN_ROOT
    if (output.parent not in (parent / 'n', parent / 'p') or output.resolve() != output
            or not output.name.startswith(('defaults-', 'fit-', 'replay-'))):
        raise ValueError(f'invalid thick-oxide output directory: {output}')
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError('thick-oxide execution requires a fresh, empty run directory')
    log = output / 'executions.jsonl'
    if execution_log is not None and Path(execution_log) != log:
        raise ValueError('execution log outside thick-oxide run')
    return output, log
