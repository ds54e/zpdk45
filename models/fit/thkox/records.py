# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fit provenance, row-level comparisons and replay controls."""
import hashlib
import json
import math
from pathlib import PurePosixPath

from . import inputs, nominal

# The tracked records use the JSON subset of YAML 1.2 after a comment header.
# REUSE-IgnoreStart
HEADER = ('# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors\n'
          '# SPDX-License-Identifier: Apache-2.0\n')
# REUSE-IgnoreEnd


def encode(data):
    return HEADER + json.dumps(data, indent=2, allow_nan=False) + '\n'


def decode(data):
    text = data.decode('utf-8')
    if not text.startswith(HEADER):
        raise ValueError('missing thick-oxide record header')
    return json.loads(text[len(HEADER):])


def document(path, **data):
    path.write_text(encode(data), encoding='utf-8')


def manifest(polarity, hashes):
    return {'polarity': polarity, 'files_sha256': hashes, 'urls': []}


def current_inputs(published):
    """Resolve the reviewed source revisions in the original declaration."""
    if inputs.REPLAY_METHOD in published:
        return published
    data = (inputs.ROOT / inputs.REPLAY_METHOD).read_bytes()
    revisions = decode(data)
    paths = {f'models/fit/thkox/{module}.py' for module in ('__main__', 'records', 'inputs')}
    paths.add('models/fit/hvt/inputs.py')  # Shared repository read guard.
    if revisions.keys() != paths:
        raise ValueError(f'invalid replay method declaration: {inputs.REPLAY_METHOD}')
    unknown = sorted(path for path in paths if published.get(path) != revisions[path]['published'])
    if unknown:
        raise ValueError('stale thick-oxide input inventory: ' + ', '.join(unknown))
    hashes = dict(published)
    hashes.update({path: pair['current'] for path, pair in revisions.items()})
    hashes[inputs.REPLAY_METHOD] = hashlib.sha256(data).hexdigest()
    return hashes


def validate_manifest(actual, polarity, hashes):
    expected = actual['files_sha256']
    if inputs.REPLAY_METHOD in hashes:
        expected = current_inputs(expected)
    if {**actual, 'files_sha256': expected} != manifest(polarity, hashes):
        different = sorted(path for path in hashes.keys() | expected.keys()
                           if hashes.get(path) != expected.get(path))
        names = [path for path in different if not PurePosixPath(path).is_absolute()
                 and '..' not in PurePosixPath(path).parts]
        reason = f'{polarity}MOS: stale or foreign thick-oxide input inventory'
        raise ValueError(reason + (': ' + ', '.join(names) if names else ''))


def rows(sim, polarity, vector):
    resolved, measured = nominal.measure(sim, polarity, vector)
    score = nominal.score(polarity, resolved, measured)
    oxide, *dc = nominal.target(polarity)
    observations = [dict(id=oxide['id'], unit=oxide['unit'], target=oxide['value'],
                         observed=resolved['toxe'] * 1e9, epsrox=resolved['epsrox'],
                         residual=resolved['toxe'] * 1e9 - oxide['value'], passed=True)]
    for row, residual in zip(dc, score['residuals']):
        key = nominal.row_key(row)
        value = measured[key]
        observations.append(dict(id=key[0], W_nm=key[1], L_nm=key[2], unit=row['unit'],
                                 target=row['value'], observed=value, residual=value-row['value'],
                                 normalized_residual=residual, passed=row['id'] not in score['failed_rows']))
    return observations


def require_pass(observations):
    misses = [row for row in observations if not row['passed']]
    if misses:
        raise ValueError('outside frozen band: ' + json.dumps(misses, allow_nan=False))


def reproducible(record):
    result = dict(record)
    result.pop('wall_seconds')
    # The tool lock pins the simulator release and the interpreter major/minor.
    result.pop('ngspice_sha256')
    result.pop('python')
    result['starts'] = [{k: v for k, v in start.items() if k != 'wall_seconds'}
                        for start in result['starts']]
    return result


def compare_fit(saved, fresh, polarity):
    if saved['polarity'] != polarity or fresh['polarity'] != polarity:
        raise ValueError('foreign polarity in thick-oxide replay')
    expected, observed = reproducible(saved), reproducible(fresh)
    if isinstance(observed['inputs_sha256'], dict) and inputs.REPLAY_METHOD in observed['inputs_sha256']:
        expected['inputs_sha256'] = current_inputs(expected['inputs_sha256'])
    if expected != observed:
        different = sorted(k for k in expected.keys() | observed.keys() if expected.get(k) != observed.get(k))
        raise ValueError(f'{polarity}MOS fit replay differs in {different}')
    require_pass(fresh['rows'])


def controls(sim, polarity, vector, output):
    # Shift toward weaker turn-on in a build copy. A missing crossing cannot
    # count as the required measured, out-of-band threshold.
    threshold = nominal.target(polarity)[1]
    tolerance = threshold['tolerance']['amount']
    for factor in (2, 4, 8):
        shifted = dict(vector, vth0=vector['vth0'] + math.copysign(factor*tolerance, vector['vth0']))
        document(output / 'shifted-vector.yaml', vector=shifted)
        shifted_rows = rows(sim, polarity, shifted)
        failed = [r for r in shifted_rows[1:3] if not r['passed']]
        if failed:
            break
    else:
        raise ValueError('VTH0 perturbation did not fail a measured threshold row')

    rail = abs(threshold['condition']['VGS_sweep_V'][1])
    missing = dict(vector, vth0=vector['vth0'] + math.copysign(2*rail, vector['vth0']))
    try:
        rows(sim, polarity, missing)
    except ValueError as exc:
        if str(exc) != 'missing or ambiguous constant-current crossing':
            raise
    else:
        raise ValueError('missing-crossing control produced a score')
    return dict(shifted_vector=shifted, shifted_rows=shifted_rows,
                missing_crossing_vector=missing, missing_crossing_rejected=True)
