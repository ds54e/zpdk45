# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit active F0 coupling using a sealed 20-fault by six-corner matrix.
Each row has fault_id, corner and samples (F0 causal_receipt.json objects).
The matrix SHA-256 covers canonical JSON with its sha256 field omitted.
Sample extrema bound the calibration measurements, with a resolution floor
for pathway attribution.
"""
from hashlib import sha256
from math import inf, nextafter
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from checks.evidence_schema import validate_receipt
from checks.mixed import counterfactual_f0 as f0, ownership_ledger, substrate_erc
from generators.mixed.mom_cdac_array import FAULTS as SAR_WRITE_FAULTS
from models.fit.assume import decode_json, finite_number
from tools.strict_io import _open_directory, atomic_write_file, canonical_json, parse_strict_json, private_parent, safe_path

OFF = dict(zip(f0.PATHWAYS, ('011', '101', '110'), strict=True))
PROBES = {'P': 'Repeat the active victim sample with only the package return drive enabled.',
          'S': 'Repeat the active victim sample with only the substrate drive enabled.',
          'W': 'Repeat the active victim sample with only the wire aggressor drive enabled.'}
SAR_WRITE_CASE_IDS = {'sar-write', *(f'sar-write-{fault}' for fault in SAR_WRITE_FAULTS)}


def _digest(value):
    return sha256(canonical_json(value)).hexdigest()


def _seal(record):
    if type(record['schema_version']) is not int or record['schema_version'] != 1:
        raise ValueError('Expected schema_version 1')
    if record['sha256'] != _digest({key: value for key, value in record.items() if key != 'sha256'}):
        raise ValueError('Receipt SHA-256 mismatch')


def _interval(values, *, min_half_width=0):
    lo, hi = min(values), max(values)
    padding = min_half_width - (hi - lo) / 2
    if padding > 0:
        lo, hi = nextafter(lo - padding, -inf), nextafter(hi + padding, inf)
    return dict(lower=lo, upper=hi)


def _sample(sample, corner):
    if (type(sample['schema_version']) is not int or sample['schema_version'] != 1
            or sample['corner'] != corner or sample['mask_order'] != f0.PATHWAYS):
        raise ValueError('F0 sample version, corner or mask order differs')
    masks = sample['runs']['active']['masks']
    terms, _ = f0.shapley(masks)
    delta = masks['111'] - masks['000']
    repairs = {f'{p}_repair_v': abs(delta) - abs(masks[mask] - masks['000']) for p, mask in OFF.items()}
    row = dict(terms, disturbance_v=delta) | repairs
    if not all(map(finite_number, row.values())):
        raise ValueError('Nonfinite F0 contrast')
    return row


def _read_calibration(raw):
    matrix = decode_json(raw)
    _seal(matrix)
    controls = matrix['negative_controls']
    diagonal = [c for c in controls if c['control_id'] == 'broken_mask_diagonal_invariance']
    if (len(diagonal) != 1 or any(diagonal[0][key].strip().upper() != 'FAIL' for key in ('expected', 'observed'))
            or any(control['passed'] is not True for control in controls)):
        raise ValueError('Failed broken_mask_diagonal_invariance or another calibration control')
    profiles = {corner: {} for corner in f0.CORNERS}
    opposing_paths = {corner: {} for corner in f0.CORNERS}
    resolution = f0.LIMITS['shapley_residual_v']
    for row in matrix['rows']:
        fault, corner = row['fault_id'], row['corner']
        if type(fault) is not str or not fault.strip() or corner not in profiles or fault in profiles[corner]:
            raise ValueError('Invalid or duplicate calibration row')
        samples = [_sample(sample, corner) for sample in row['samples']]
        if not samples:
            raise ValueError('Empty calibration row')
        profiles[corner][fault] = {
            key: _interval([point[key] for point in samples], min_half_width=resolution if key in OFF else 0)
            for key in samples[0]
        }
        opposing_paths[corner][fault] = {
            path: {other for other in OFF if any(point[path] < 0 < point[other] or point[other] < 0 < point[path]
                                                for point in samples)}
            for path in OFF
        }
    faults = profiles[f0.CORNERS[0]].keys()
    if len(faults) != 20 or any(rows.keys() != faults for rows in profiles.values()):
        raise ValueError('Expected the same 20 faults at all six F0 corners')
    return profiles, controls, opposing_paths


def load_calibration(raw):
    """Verify a calibration and return its same-corner signature bounds."""
    profiles, controls, _ = _read_calibration(raw)
    return profiles, controls


def _ownership(ledger, edges, block):
    edges = tuple(edges)
    report = parse_strict_json(ledger.verify_completeness(edges, block), 'ownership report')
    counts = ('edge_count', 'double_counted_edges', 'missing_edges')
    records = sorted((*key, value) for key, value in map(ownership_ledger._checked, edges))
    if (type(report['schema_version']) is not int or report['schema_version'] != 1 or report['verdict'] != 'pass'
            or any(type(report[key]) is not int for key in counts) or report['edge_count'] != len(records)
            or len({record[:-1] for record in records}) != len(records)
            or not records or report['double_counted_edges'] or report['missing_edges'] or report['sha256'] != _digest(records)):
        raise ValueError('Ownership report has missing or double-counted edges, or does not verify')
    return {f'ownership.{key}': report[key] for key in counts}


def _magnitude(interval):
    lo, hi = interval['lower'], interval['upper']
    return dict(lower=0 if lo <= 0 <= hi else min(abs(lo), abs(hi)), upper=max(abs(lo), abs(hi)))


def _classify(receipt, profiles, opposing_paths, lo, hi, limit):
    matching_faults, covered = [], lo
    for fault, row in sorted(profiles.items(), key=lambda item: item[1]['disturbance_v']['lower']):
        sign = row['disturbance_v']
        if max(lo, sign['lower']) <= min(hi, sign['upper']):
            matching_faults.append(fault)
            if sign['lower'] <= covered:
                covered = max(covered, sign['upper'])
    if not matching_faults or covered < hi:
        return
    matches = [profiles[fault] for fault in matching_faults]
    leaders = set()
    for row in matches:
        bands = {p: _magnitude(row[p]) for p in OFF}
        minimum = max(band['lower'] for band in bands.values())
        leaders.update(p for p, band in bands.items() if band['upper'] >= minimum)
    for key in (*OFF, *(f'{p}_repair_v' for p in OFF)):
        metric = f'{key}_attribution_v' if key in OFF else key
        receipt['metrics'][metric] = _interval([end for row in matches for end in row[key].values()])
    band = _magnitude(dict(lower=lo, upper=hi))
    worst_uncancelled = sum(_magnitude(receipt['metrics'][f'{p}_attribution_v'])['upper'] for p in OFF)
    if band['upper'] <= limit and worst_uncancelled <= limit:
        receipt.update(verdict='PASS',
                       summary='Active disturbance and all pathway contributions are within the limit.',
                       levers=[])
        return
    summary = 'The observation leaves multiple possibilities.'
    if len(leaders) > 1:
        candidates = sorted(leaders)
        path = candidates[0]
        probe = dict(probe_id=f'direct_{path}', measurement=PROBES[path], discriminates=candidates[:2])
    elif band['lower'] <= limit < band['upper']:
        candidates = ['within_limit', 'above_limit']
        probe = dict(probe_id='repeat_active', measurement='Repeat the differential active sample.',
                     discriminates=candidates)
    else:
        path, = leaders
        repair = receipt['metrics'][f'{path}_repair_v']
        if repair['lower'] > 0:
            receipt.update(verdict='PASS' if band['upper'] <= limit else 'FAIL',
                           summary=f'{path} dominates every matching calibration profile.',
                           levers=[f'Inspect {path}. The calibrated reduction from disabling it was '
                                   f'{repair["lower"]:+.6g} to {repair["upper"]:+.6g} V.'])
            return
        candidates = sorted({path}.union(*(opposing_paths[fault][path] for fault in matching_faults)))
        summary = f'Calibration allows the disturbance magnitude to stay the same or grow when {path} is disabled.'
        probe = dict(probe_id=f'leave_out_{path}', discriminates=['disturbance_reduced', 'disturbance_not_reduced'],
                     measurement=f'Measure the active disturbance with {path} disabled (mask {OFF[path]}) and '
                                 'compare its magnitude with the all-pathways-on run.')
    receipt.update(verdict='INCONCLUSIVE', summary=summary,
                   levers=['Measure the proposed probe before choosing a repair.'], indistinguishable_candidates=candidates,
                   next_best_probe=probe)


def check(calibration, *, case_id, corner, disturbance_v, limit_v, ledger, extracted_edges,
          parasitic_block, substrate, sar_write):
    profiles, controls, opposing_paths = _read_calibration(calibration)
    if corner not in profiles or not finite_number(limit_v) or limit_v <= 0:
        raise ValueError('Expected a calibrated corner and positive finite voltage limit')
    metrics = dict(_ownership(ledger, extracted_edges, parasitic_block), disturbance_limit_v=limit_v)
    subchecks = dict(substrate_erc=substrate_erc.validate(substrate), sar_write=validate_receipt(sar_write))
    _seal(sar_write)
    if (substrate['domain'], substrate['case_id']) != ('mixed', 'dnwell_substrate_erc'):
        raise ValueError('Expected a substrate ERC receipt')
    if sar_write['domain'] != 'mixed_signal' or sar_write['case_id'] not in SAR_WRITE_CASE_IDS:
        raise ValueError('Expected a SAR write receipt')
    limits = sorted({'limit.parasitic-extraction', substrate_erc.LIMIT_ID, *substrate['limit_ids'], *sar_write['limit_ids']})
    receipt = dict(schema_version=1, case_id=case_id, domain='mixed_signal', verdict='UNSUPPORTED', metrics=metrics,
                   summary='A bounded active observation within the calibration is required.', limit_ids=limits,
                   levers=['Provide a covered active disturbance interval.'], indistinguishable_candidates=[],
                   next_best_probe=None, consumer_gate='predictive F0 coupling', negative_controls=list(controls))
    for name, result in subchecks.items():
        metrics.update({f'{name}.{key}': value for key, value in result['metrics'].items()})
        receipt['negative_controls'].extend(dict(c, control_id=f'{name}.{c["control_id"]}') for c in result['negative_controls'])
    result = max(subchecks.values(), key=lambda row: ('PASS', 'INCONCLUSIVE', 'UNSUPPORTED', 'FAIL').index(row['verdict']))
    if result['verdict'] != 'PASS':
        receipt.update({key: result[key] for key in ('verdict', 'summary', 'levers', 'indistinguishable_candidates', 'next_best_probe')})
    elif disturbance_v is not None:
        lo, hi = disturbance_v['lower'], disturbance_v['upper']
        if not finite_number(lo) or not finite_number(hi) or hi < lo:
            raise ValueError('Invalid active disturbance interval')
        metrics['active_disturbance_v'] = dict(lower=lo, upper=hi)
        _classify(receipt, profiles[corner], opposing_paths[corner], lo, hi, limit_v)
    return validate_receipt(receipt)


def write_receipt(out, calibration, **case):
    """Publish a validated receipt in an existing caller-owned 0700 directory."""
    receipt = check(calibration, **case)
    out = safe_path(out, allow_missing=True)
    with _open_directory(out.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
            raise ValueError('Receipt parent must be mode 0700')
        with TemporaryDirectory(dir=out.parent) as directory:
            staged = Path(directory)/'receipt.json'
            atomic_write_file(staged, canonical_json(receipt))
            os.link(staged.relative_to(out.parent), out.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    return receipt
