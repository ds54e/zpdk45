# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify mixed-signal shard receipts and assemble harvest and calibration cards."""
from decimal import Decimal
import gzip
from hashlib import sha256
from io import BytesIO
from itertools import product
import json
import os
from pathlib import Path
import re
import stat
import zlib

from generators.zprobe import ms_check
from generators.zprobe.schema import CAPABILITIES, validate_receipt
from models.fit.assume import finite_number
from tools.strict_io import DIRECTORY_FLAGS, _open_directory, canonical_json, parse_strict_json, safe_path

MATRICES = {
    'bench36': ('r30v2', 'b', 36, ms_check.CORNERS),
    'sar_write_12c': ('r30v4', 'w', 27, ('tt', 'ss', 'ff', 'sf', 'fs')),
}
CASE_PREFIXES = {'r30v2': 'r30v2-bench36-ms8m', 'r30v4': 'r30v4-sar-write'}
LIMIT_IDS = ('limit.mixed-signal-top-assembly', 'limit.parasitic-extraction')
MAX_BYTES = 64 << 20
DIAGONAL_CONTROL = 'broken_mask_diagonal_invariance'
SHA256_HEX = re.compile(r'[0-9a-f]{64}')
SAR_PASSIVES = ('typ', 'low', 'high')
CALIBRATION_SEEDS = frozenset(range(36))


def _body_digest(body):
    return sha256(canonical_json(body)[:-1]).hexdigest()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _shard_files(parent_fd, name, label, *, skip_companions, explicit=False):
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent_fd)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise ValueError(f'{label}: directory changed during traversal')
            for child in sorted(os.listdir(fd)):
                yield from _shard_files(fd, child, f'{label}/{child}', skip_companions=skip_companions)
        finally:
            os.close(fd)
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'{label}: symbolic link or special file')
    suffix = name.lower()
    companion = skip_companions and suffix.endswith('.receipts.json.gz')
    if not explicit and (companion or not suffix.endswith(('.json', '.json.gz'))):
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent_fd), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_uid != os.geteuid():
            raise ValueError(f'{label}: expected an unchanged caller-owned regular file')
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError(f'{label}: file exceeds the size limit')
    if suffix.endswith('.gz'):
        with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError(f'{label}: decompressed data exceeds the size limit')
    yield label, raw


def _parse_shard(raw, label, capabilities):
    try:
        record = parse_strict_json(raw, label)
    except ValueError:
        raise ValueError(f'{label}: invalid JSON') from None
    if type(record) is not dict:
        raise ValueError(f'{label}: expected a receipt object')

    def exact_float(token):
        # A rounded literal could otherwise change without invalidating the seal.
        if Decimal(token) != Decimal(repr(float(token))):
            raise ValueError(f'{label}: number would be rounded before digest verification')

    json.loads(raw, parse_float=exact_float)
    if record.get('sha256') != _body_digest({k: v for k, v in record.items() if k != 'sha256'}):
        raise ValueError(f'{label}: sha256 does not match the shard body')
    try:
        validate_receipt(record, capabilities)
    except ValueError:
        raise ValueError(f'{label}: invalid receipt schema') from None
    if record['domain'] != 'mixed_signal':
        raise ValueError(f'{label}: domain must be mixed_signal')
    retained = record['metrics'].get('waveform_bytes_retained')
    if type(retained) is not int or retained != 0:
        raise ValueError(f'{label}: waveform_bytes_retained must be the integer 0')
    return record


def load_shard_receipts(roots, *, expected_generation, expected_archive_sha=None):
    """Return verified receipts keyed by (variant_tag, corner) from files or directories."""
    if not _text(expected_generation) or expected_generation not in CASE_PREFIXES:
        raise ValueError('unsupported harvest generation')
    if expected_archive_sha is not None and not _text(expected_archive_sha):
        raise ValueError('expected_archive_sha must be a nonempty string')
    if isinstance(roots, (str, os.PathLike)):
        roots = (roots,)
    sar = expected_generation == 'r30v4'
    capabilities = parse_strict_json(CAPABILITIES.read_bytes(), 'capabilities')
    records, archive_sha = {}, expected_archive_sha
    for index, root in enumerate(roots):
        root_label = f'root{index}'
        if '..' in Path(root).parts:
            raise ValueError(f'{root_label}: ".." is not allowed in a path')
        try:
            path = safe_path(root)
        except (OSError, ValueError):
            raise ValueError(f'{root_label}: unreadable or unsafe path') from None
        try:
            with _open_directory(path.parent) as fd:
                label = root_label if path.is_dir() else f'{root_label}/{path.name}'
                for label, raw in _shard_files(fd, path.name or '.', label, skip_companions=sar, explicit=True):
                    record = _parse_shard(raw, label, capabilities)
                    if (not sar or 'generation' in record) and record.get('generation') != expected_generation:
                        raise ValueError(f'{label}: missing or mismatched generation')
                    key = record.get('variant_tag'), record.get('mos_corner' if sar else 'corner')
                    if not all(map(_text, key)):
                        raise ValueError(f'{label}: expected variant_tag and corner')
                    if record['case_id'] != '-'.join((CASE_PREFIXES[expected_generation], *key)):
                        raise ValueError(f'{label}: case_id does not match the shard identity')
                    shard_archive = record.get('archive_sha')
                    if (not sar or 'archive_sha' in record) and not _text(shard_archive):
                        raise ValueError(f'{label}: missing or invalid archive_sha')
                    if (records or expected_archive_sha is not None) and shard_archive != archive_sha:
                        raise ValueError(f'{label}: missing or mismatched archive_sha')
                    archive_sha = shard_archive
                    if archive_sha is None:
                        libraries = record.get('effective_lib_sha256_by_passive')
                        if (not isinstance(libraries, dict) or libraries.keys() != set(SAR_PASSIVES) or any(
                            not isinstance(sha, str) or not SHA256_HEX.fullmatch(sha) for sha in libraries.values()
                        )):
                            raise ValueError(f'{label}: invalid effective_lib_sha256_by_passive')
                        points = record.get('points', [])
                        if not isinstance(points, list) or any(
                            not isinstance(point, dict) or point.get('passive') not in SAR_PASSIVES
                            or point.get('effective_lib_sha256') != libraries[point['passive']] for point in points):
                            raise ValueError(f'{label}: invalid SAR point passive or effective_lib_sha256')
                        companion = record.get('receipts_archive')
                        if (not _text(companion) or not companion.endswith('.receipts.json.gz')
                                or any(part in companion for part in ('/', '\\', '..', '\0'))):
                            raise ValueError(f'{label}: missing or invalid receipts_archive')
                        digest = record.get('receipts_archive_sha256')
                        if not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest.lower()):
                            raise ValueError(f'{label}: missing or invalid receipts_archive_sha256')
                    if records.setdefault(key, record)['sha256'] != record['sha256']:
                        raise ValueError(f'{label}: conflicting digests for the shard identity')
        except (OSError, EOFError, ArithmeticError, RecursionError, zlib.error):
            raise ValueError(f'{root_label}: cannot read shard receipts') from None
    return dict(sorted(records.items()))


def _bounds(value):
    return (value['lower'], value['upper']) if isinstance(value, dict) else (value, value)


def _disturbance(record):
    # SAR producers report one nominal measurement per electrical point.
    if 'points' not in record and 'disturbance_v' in record['metrics']:
        return _bounds(record['metrics']['disturbance_v'])
    points = record.get('points')
    if type(points) is list and len(points) == 12:
        values = [point.get('nom_disturbance_v') if type(point) is dict else None for point in points]
        if all(map(finite_number, values)):
            return min(values), max(values)


def _measurements(kind, records):
    disturbances, residuals, fallbacks = [], [], []
    for record in records.values():
        passing = record['verdict'] == 'PASS'
        metrics = record['metrics']
        fallback = metrics.get('fallback_solves', metrics.get('fallback_solves_total'))
        if type(fallback) is int and fallback >= 0:
            fallbacks.append(fallback)
        elif passing:
            raise ValueError('fallback_solves must be a measured nonnegative integer on every passing shard')
        if kind == 'sar_write_12c':
            bounds = _disturbance(record)
            if passing and bounds is None:
                raise ValueError('missing or invalid SAR disturbance measurements')
            disturbances.append(bounds)
            continue
        shard_residuals = [abs(end) for key in ('max_shapley_residual_v', 'shapley_residual_v')
                           if key in metrics for end in _bounds(metrics[key])]
        if passing and not shard_residuals:
            raise ValueError('missing Shapley residual measurement on a passing shard')
        residuals.append(max(shard_residuals, default=None))
    measurements = {}
    if fallbacks and len(fallbacks) == len(records):
        total = sum(fallbacks)
        if not finite_number(total):
            raise ValueError('fallback_solves_total is outside the finite numeric range')
        measurements['fallback_solves_total'] = total
    if disturbances and None not in disturbances:
        lows, highs = zip(*disturbances)
        measurements['disturbance_v'] = dict(lower=min(lows), upper=max(highs))
    if residuals and None not in residuals:
        measurements['max_shapley_residual_v'] = max(residuals)
    return measurements


def build_calibration_payload(roots, *, variant_tag, expected_archive_sha=None):
    """Build the ms_check matrix for one complete passing Bench-36 variant."""
    _, prefix, size, corners = MATRICES['bench36']
    if variant_tag not in {f'{prefix}{i:02d}' for i in range(1, size + 1)}:
        raise ValueError('Unknown Bench-36 variant')
    records = load_shard_receipts(roots, expected_generation='r30v2', expected_archive_sha=expected_archive_sha)
    selected = {corner: records.get((variant_tag, corner)) for corner in corners}
    if any(row is None or row['verdict'] != 'PASS' for row in selected.values()):
        raise ValueError('Calibration requires six passing shards for the variant')
    _measurements('bench36', selected)
    rows, sources, controls = [], {}, []
    faults = None
    scales = selected[corners[0]].get('base_scales')
    for corner, shard in selected.items():
        diagonal = next((c for c in shard['negative_controls'] if c['control_id'] == DIAGONAL_CONTROL), None)
        if not diagonal or any(not _text(diagonal[key]) or diagonal[key].strip().upper() != 'FAIL'
                               for key in ('expected', 'observed')):
            raise ValueError('Missing or invalid broken_mask_diagonal_invariance control')
        shard_rows = shard.get('rows')
        if type(shard_rows) is not list or len(shard_rows) != 20:
            raise ValueError('Expected 20 calibration fault rows per corner')
        for row in shard_rows:
            if type(row) is not dict or row.get('corner') != corner or not _text(row.get('fault_id')):
                raise ValueError('Calibration rows must name their source shard corner and fault')
            samples = row.get('samples')
            if type(samples) is not list or len(samples) != len(CALIBRATION_SEEDS):
                raise ValueError('Expected 36 calibration seeds per fault and corner')
            seeds = [sample.get('seed') if type(sample) is dict else None for sample in samples]
            if any(type(seed) is not int for seed in seeds) or set(seeds) != CALIBRATION_SEEDS:
                raise ValueError('Calibration seeds must be distinct integers 0..35')
        corner_faults = {row['fault_id'] for row in shard_rows}
        if len(corner_faults) != 20 or (faults is not None and corner_faults != faults):
            raise ValueError('Expected the same 20 distinct calibration faults at every corner')
        faults = corner_faults
        if canonical_json(shard.get('base_scales')) != canonical_json(scales):
            raise ValueError('Calibration base_scales differ between corners')
        controls.append(diagonal)
        rows.extend(shard_rows)
        sources[corner] = shard['sha256']
    payload = dict(schema_version=1, variant_tag=variant_tag, rows=rows, base_scales=scales,
                   negative_controls=controls[:1], source_shard_sha256=sources)
    payload['sha256'] = sha256(canonical_json(payload)).hexdigest()
    try:
        ms_check.load_calibration(canonical_json(payload))
    except (ValueError, KeyError, TypeError, ArithmeticError):
        raise ValueError('Invalid measured calibration rows or samples') from None
    return payload


def build_calibration_card(roots, *, kind, expected_generation, expected_archive_sha=None, require_complete=True):
    """Seal a harvest summary in the shared mixed-signal receipt schema."""
    try:
        generation, prefix, size, corners = MATRICES[kind]
    except KeyError:
        raise ValueError('Unknown harvest kind') from None
    if expected_generation != generation:
        raise ValueError('Expected generation does not match the harvest kind')
    expected = set(product((f'{prefix}{i:02d}' for i in range(1, size + 1)), corners))
    rejection = None
    try:
        records = load_shard_receipts(roots, expected_generation=generation, expected_archive_sha=expected_archive_sha)
        if records.keys() - expected:
            raise ValueError(f'Shard outside the {kind} matrix')
        measurements = _measurements(kind, records)
    except ValueError as error:
        rejection = str(error)
        records, measurements = {}, {}

    missing = sorted(expected - records.keys())
    passed = sum(record['verdict'] == 'PASS' for record in records.values())
    failed = len(records) - passed
    candidates, probe = [], None
    if rejection:
        verdict, detail = 'FAIL', rejection
    elif failed:
        verdict, detail = 'FAIL', f'{failed} shards did not pass.'
    elif not records or (require_complete and missing):
        verdict, detail = 'FAIL', 'Required shard coverage is missing.'
    elif missing:
        verdict, detail = 'INCONCLUSIVE', 'Shard coverage is partial.'
        variant, corner = missing[0]
        candidates = ['missing_shard_passes', 'missing_shard_fails']
        probe = dict(probe_id=f'harvest_{variant}_{corner}', measurement=f'Verify the {variant} shard at {corner}.',
                     discriminates=candidates.copy())
    else:
        verdict, detail = 'PASS', 'Every shard passed.'

    archive_sha = next(iter(records.values()), {}).get('archive_sha')
    card = dict(
        schema_version=1, domain='mixed_signal', case_id=f'v60-harvest-{kind}', verdict=verdict,
        summary=f'Verified {len(records)}/{len(expected)} shards. {detail}',
        metrics=dict(shards_verified=len(records), shards_expected=len(expected), pass_count=passed, fail_count=failed,
                     corners_covered=len({corner for _, corner in records}),
                     variants_covered=len({variant for variant, _ in records}), waveform_bytes_retained=0, **measurements),
        limit_ids=list(LIMIT_IDS), levers=[] if verdict == 'PASS' else ['Inspect or collect the required shard receipts.'],
        indistinguishable_candidates=candidates, next_best_probe=probe, negative_controls=[],
        consumer_gate='v60-ms-bench36-harvest-card', generation=generation, archive_sha=archive_sha,
        source_shard_sha256={f'{v}:{c}': record['sha256'] for (v, c), record in records.items()},
    )
    return validate_receipt(dict(card, sha256=_body_digest(card)))
