# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit active F0 coupling using a sealed 20-fault by six-corner matrix.
Each row has fault_id, corner and samples (schema 1 or 2 F0 causal_receipt.json objects).
The matrix SHA-256 covers canonical JSON with its sha256 field omitted, and so
does that of the SAR write receipt; both include the closing newline.
Prediction intervals bound active disturbances. Pathway attribution uses
sample extrema with a resolution floor.

A role_map names another kit's pathways, SAR write and substrate receipt cases
and supply nets. With one, check() answers ownership defects with a FAIL receipt
and unreadable input with an UNSUPPORTED receipt instead of raising, signs the
receipt over its compact body without the closing newline, and takes the corners
and faults that the calibration's own rows declare, the same faults at each.
A substrate receipt may be unsigned; with a role_map a sha256 it carries must
match its body, with or without the closing newline.
"""
from hashlib import sha256
from itertools import product
from math import factorial, fsum, inf, nextafter, sqrt
import os
from pathlib import Path
import re
import stat
from statistics import fmean, stdev
from sys import float_info
from tempfile import TemporaryDirectory

from env.python_requirement import require_python

require_python()

from scipy.special import stdtrit

from generators.mixed.mom_cdac_array import FAULTS as SAR_WRITE_FAULTS
from generators.zprobe import _ms_ledger as ownership_ledger
from generators.zprobe.schema import validate_receipt
from models.fit.assume import decode_json, finite_number
from tools.strict_io import _open_directory, atomic_write_file, canonical_json, parse_strict_json, private_parent, safe_path

# The F0 contract (the same values as the F0 bench): package, substrate and wire pathways, and its corners.
PATHWAYS = ('P', 'S', 'W')
CORNERS = ('tt', 'ss', 'ff', 'sf', 'fs', 'ff_125c')
SHAPLEY_RESIDUAL_V = 1e-12
CLEAN_PROBE_FRACTION = 0.25
SUBSTRATE_LIMIT_ID = 'limit.mixed-signal-top-assembly'  # As the substrate ERC declares it.
ROLE_MAP_KEYS = {'pathways', 'sar_case_ids', 'substrate_case_id', 'supply_nets'}


def _off_masks(pathways):
    """Pathway -> the mask with only that drive disabled."""
    return {p: '1' * i + '0' + '1' * (len(pathways) - i - 1) for i, p in enumerate(pathways)}


OFF = _off_masks(PATHWAYS)
PROBES = {'P': 'Repeat the active victim sample with only the package return drive enabled.',
          'S': 'Repeat the active victim sample with only the substrate drive enabled.',
          'W': 'Repeat the active victim sample with only the wire aggressor drive enabled.'}
SAR_WRITE_CASE_IDS = {'sar-write', *(f'sar-write-{fault}' for fault in SAR_WRITE_FAULTS)}


class _OwnershipMismatch(ValueError):
    """The ownership report does not account for the extracted edges."""


def validate_substrate_receipt(receipt, sealed=False):
    """Apply the shared schema and require evidence of a pass (no finding, levers, controls); if sealed, check any sha256."""
    validate_receipt(receipt)
    if sealed and 'sha256' in receipt:  # The ERC writes none; one that is present must not outlive a changed body.
        body = canonical_json({key: value for key, value in receipt.items() if key != 'sha256'})
        if receipt['sha256'] not in (sha256(body).hexdigest(), sha256(body[:-1]).hexdigest()):
            raise ValueError('Substrate receipt SHA-256 mismatch')
    if receipt['verdict'] == 'PASS' and (receipt['findings'] or not (receipt['levers'] and receipt['negative_controls'])):
        raise ValueError('a passing receipt needs no finding, levers and negative controls')
    return receipt


def _shapley(values, pathways):
    """Exact Shapley value of every pathway from one metric per drive mask."""
    count = len(pathways)
    masks = tuple(''.join(bits) for bits in product('01', repeat=count))
    if values.keys() != set(masks) or not all(map(finite_number, values.values())):
        raise ValueError(f'Expected one finite metric for each of the {len(masks)} masks')
    attribution = {}
    for index, pathway in enumerate(pathways):
        contributions = []
        for mask in masks:
            if mask[index] == '0':
                with_path = mask[:index] + '1' + mask[index+1:]
                others = mask.count('1')
                weight = factorial(others)*factorial(count-others-1)/factorial(count)
                contributions.append(weight*(values[with_path] - values[mask]))
        attribution[pathway] = fsum(contributions)
    if abs(fsum(attribution.values()) - (values['1' * count] - values['0' * count])) > SHAPLEY_RESIDUAL_V:
        raise ValueError('Shapley conservation failed')
    return attribution


def _digest(value):
    """Digest of an input as its producer sealed it (matrix, SAR write receipt, ledger records)."""
    return sha256(canonical_json(value)).hexdigest()


def _signed(receipt):
    """Return a role_map receipt, signed over the compact body without the closing newline."""
    receipt['metrics']['waveform_bytes_retained'] = 0  # The audit reads receipts and keeps no waveform.
    return validate_receipt(receipt | {'sha256': sha256(canonical_json(receipt)[:-1]).hexdigest()})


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


def prediction_interval(values, *, limit=None, clean_fraction=CLEAN_PROBE_FRACTION):
    """Enclose the sample extrema and a 99.9% Student-t interval for a future disturbance."""
    band = _interval(values)
    lo, hi = band['lower'], band['upper']
    n = len(values)
    if n < 3 or lo == hi:
        return band
    multiplier = float(stdtrit(n - 1, 0.9995)) * sqrt(1 + 1 / n)
    # Scale before computing the statistics and cap extrapolated endpoints at finite voltages.
    scale = max(abs(lo), abs(hi))
    scaled = [value / scale for value in values]
    center = fmean(scaled)
    half_width = multiplier * stdev(scaled)
    lower, upper = -float_info.max, float_info.max
    if limit is not None:
        # Keep extrapolation from reaching the clean probe on either side of zero.
        quiet = clean_fraction * limit
        if lo > -quiet:
            lower = min(lo, limit)
        if hi < quiet:
            upper = max(hi, -limit)
    return dict(lower=max(lower, min(lo, scale * (center - half_width))),
                upper=min(upper, max(hi, scale * (center + half_width))))


def _sample(sample, corner, pathways=PATHWAYS):
    order = ''.join(pathways) if all(len(p) == 1 for p in pathways) else list(pathways)  # Long names are listed.
    if (type(sample['schema_version']) is not int or sample['schema_version'] not in (1, 2)
            or sample['corner'] != corner or sample['mask_order'] != order):
        raise ValueError('F0 sample version, corner or mask order differs')
    masks = sample['runs']['active']['masks']
    terms = _shapley(masks, pathways)
    delta = masks['1' * len(pathways)] - masks['0' * len(pathways)]
    repairs = {f'{p}_repair_v': abs(delta) - abs(masks[mask] - masks['0' * len(pathways)])
               for p, mask in _off_masks(pathways).items()}
    row = dict(terms, disturbance_v=delta) | repairs
    if not all(map(finite_number, row.values())):
        raise ValueError('Nonfinite F0 contrast')
    return row


def _read_calibration(raw, pathways=PATHWAYS, declared=False, *, limit=None):
    matrix = decode_json(raw)
    _seal(matrix)
    controls = matrix['negative_controls']
    diagonal = [c for c in controls if c['control_id'] == 'broken_mask_diagonal_invariance']
    if (len(diagonal) != 1 or any(diagonal[0][key].strip().upper() != 'FAIL' for key in ('expected', 'observed'))
            or any(control['passed'] is not True for control in controls)):
        raise ValueError('Failed broken_mask_diagonal_invariance or another calibration control')
    corners = [row['corner'] for row in matrix['rows']] if declared else CORNERS
    if not all(type(corner) is str and corner.strip() for corner in corners):
        raise ValueError('Expected a nonempty name for every calibration corner')
    profiles = {corner: {} for corner in corners}
    opposing_paths = {corner: {} for corner in corners}
    off = _off_masks(pathways)
    for row in matrix['rows']:
        fault, corner = row['fault_id'], row['corner']
        if type(fault) is not str or not fault.strip() or corner not in profiles or fault in profiles[corner]:
            raise ValueError('Invalid or duplicate calibration row')
        samples = [_sample(sample, corner, pathways) for sample in row['samples']]
        if not samples:
            raise ValueError('Empty calibration row')
        bands = {}
        for key in samples[0]:
            values = [point[key] for point in samples]
            if key == 'disturbance_v' and limit is not None:
                bands[key] = prediction_interval(values, limit=limit)
            else:
                bands[key] = _interval(values, min_half_width=SHAPLEY_RESIDUAL_V if key in off else 0)
        profiles[corner][fault] = bands
        opposing_paths[corner][fault] = {
            path: {other for other in off if any(point[path] < 0 < point[other] or point[other] < 0 < point[path]
                                                for point in samples)}
            for path in off
        }
    faults = {fault for rows in profiles.values() for fault in rows}
    if declared:
        if not faults or any(rows.keys() != faults for rows in profiles.values()):
            raise ValueError('Expected the same faults at every declared corner')
    elif len(faults) != 20 or any(rows.keys() != faults for rows in profiles.values()):
        raise ValueError('Expected the same 20 faults at all six F0 corners')
    return profiles, controls, opposing_paths


def load_calibration(raw):
    """Verify a calibration and return its observed same-corner signature bounds."""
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
        raise _OwnershipMismatch('Ownership report has missing or double-counted edges, or does not verify')
    return {f'ownership.{key}': report[key] for key in counts}


def _magnitude(interval):
    lo, hi = interval['lower'], interval['upper']
    return dict(lower=0 if lo <= 0 <= hi else min(abs(lo), abs(hi)), upper=max(abs(lo), abs(hi)))


def _classify(receipt, profiles, opposing_paths, lo, hi, limit, pathways=PATHWAYS):
    off = _off_masks(pathways)
    probes = PROBES if tuple(pathways) == PATHWAYS else {
        p: f'Repeat the active victim sample with only the {p} drive enabled.' for p in pathways}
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
        bands = {p: _magnitude(row[p]) for p in off}
        minimum = max(band['lower'] for band in bands.values())
        leaders.update(p for p, band in bands.items() if band['upper'] >= minimum)
    for key in (*off, *(f'{p}_repair_v' for p in off)):
        metric = f'{key}_attribution_v' if key in off else key
        receipt['metrics'][metric] = _interval([end for row in matches for end in row[key].values()])
    band = _magnitude(dict(lower=lo, upper=hi))
    worst_uncancelled = sum(_magnitude(receipt['metrics'][f'{p}_attribution_v'])['upper'] for p in off)
    if band['upper'] <= limit and worst_uncancelled <= limit:
        receipt.update(verdict='PASS',
                       summary='Active disturbance and all pathway contributions are within the limit.',
                       levers=[])
        return
    summary = 'The observation leaves multiple possibilities.'
    if len(leaders) > 1:
        candidates = sorted(leaders)
        path = candidates[0]
        probe = dict(probe_id=f'direct_{path}', measurement=probes[path], discriminates=candidates[:2])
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
        if len(candidates) == 1 and band['lower'] > limit:
            receipt.update(verdict='FAIL', summary=summary,
                           levers=['Evaluate combined mitigation of the coupled pathways to bring the disturbance '
                                   'within the limit.'])
            return
        if len(candidates) == 1:
            candidates = sorted(off)
        probe = dict(probe_id=f'leave_out_{path}', discriminates=['disturbance_reduced', 'disturbance_not_reduced'],
                     measurement=f'Measure the active disturbance with {path} disabled (mask {off[path]}) and '
                                 'compare its magnitude with the all-pathways-on run.')
    receipt.update(verdict='INCONCLUSIVE', summary=summary,
                   levers=['Measure the proposed probe before choosing a repair.'], indistinguishable_candidates=candidates,
                   next_best_probe=probe)


def _check_role_map(role_map):
    """Return (pathways, SAR write case ids, substrate case id, supply nets), or raise ValueError."""
    if type(role_map) is not dict or role_map.keys() != ROLE_MAP_KEYS:
        raise ValueError(f'role_map needs exactly {", ".join(sorted(ROLE_MAP_KEYS))}')
    pathways, sar_ids, substrate_id, nets = (role_map[k] for k in ('pathways', 'sar_case_ids', 'substrate_case_id', 'supply_nets'))
    if (type(pathways) not in (tuple, list) or not 2 <= len(pathways) <= 6
            or not all(type(p) is str and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', p) and p != 'disturbance_v'
                       and not p.endswith('_repair_v') for p in pathways) or len(set(pathways)) != len(pathways)):
        raise ValueError('role_map.pathways: expected 2 to 6 distinct pathway names')
    if (type(sar_ids) not in (set, frozenset, tuple, list) or not sar_ids
            or not all(type(x) is str and x.strip() for x in (*sar_ids, substrate_id))):
        raise ValueError('role_map: expected nonempty SAR write case ids and a substrate case id')
    if type(nets) is not dict or not {'vdd', 'vss'} <= nets.keys() <= {'vdd', 'vss', 'vpb', 'vnb'}:
        raise ValueError('role_map.supply_nets: expected a mapping of vdd and vss, optionally vpb and vnb')
    nets = {key: ownership_ledger._node(net) for key, net in nets.items()}
    high, low = ({nets[key] for key in side if key in nets} for side in (('vdd', 'vpb'), ('vss', 'vnb')))
    if high & low:
        raise ValueError(f'role_map.supply_nets: the high side (vdd, vpb) and low side (vss, vnb) share {sorted(high & low)}')
    return tuple(pathways), set(sar_ids), substrate_id, nets


def check(calibration, *, case_id, corner, disturbance_v, limit_v, ledger, extracted_edges,
          parasitic_block, substrate, sar_write, role_map=None):
    """Without a role_map return the unsigned receipt or raise; with one every outcome is a signed receipt."""
    case = dict(case_id=case_id, corner=corner, disturbance_v=disturbance_v, limit_v=limit_v, ledger=ledger,
                extracted_edges=extracted_edges, parasitic_block=parasitic_block, substrate=substrate, sar_write=sar_write)
    if role_map is None:
        return _audit(calibration, PATHWAYS, SAR_WRITE_CASE_IDS, 'dnwell_substrate_erc', **case)
    try:
        pathways, sar_ids, substrate_id, nets = _check_role_map(role_map)
        extracted_edges = case['extracted_edges'] = tuple(extracted_edges)
        receipt = _audit(calibration, pathways, sar_ids, substrate_id, declared=True, **case)
        for role, net in nets.items():  # Reported, not judged: parasitic edges that end on each supply net.
            receipt['metrics'][f'supply.{role}_edges'] = sum(
                net in key[1] for key, _ in map(ownership_ledger._checked, extracted_edges))
        return _signed(receipt)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError) as error:
        broken = isinstance(error, _OwnershipMismatch) or getattr(error, 'report', None) is not None
        return _signed(dict(
            schema_version=1, case_id=case_id if type(case_id) is str and case_id.strip() else 'zprobe_ms_check',
            domain='mixed_signal', verdict='FAIL' if broken else 'UNSUPPORTED', metrics={},
            summary=f'{"Parasitic ownership failed" if broken else "Input cannot be audited"}: {error}',
            limit_ids=sorted({'limit.parasitic-extraction', SUBSTRATE_LIMIT_ID}),
            levers=['Stamp every extracted parasitic exactly once and nothing else' if broken else
                    'Supply a complete role_map, a sealed calibration and the receipts it names'],
            indistinguishable_candidates=[], next_best_probe=None, consumer_gate='predictive F0 coupling', negative_controls=[]))


def _audit(calibration, pathways, sar_case_ids, substrate_case_id, *, case_id, corner, disturbance_v, limit_v,
           ledger, extracted_edges, parasitic_block, substrate, sar_write, declared=False):
    if not finite_number(limit_v) or limit_v <= 0:
        raise ValueError('Expected a calibrated corner and positive finite voltage limit')
    profiles, controls, opposing_paths = _read_calibration(calibration, pathways, declared, limit=limit_v)
    if corner not in profiles:
        raise ValueError('Expected a calibrated corner and positive finite voltage limit')
    metrics = dict(_ownership(ledger, extracted_edges, parasitic_block), disturbance_limit_v=limit_v)
    subchecks = dict(substrate_erc=validate_substrate_receipt(substrate, declared), sar_write=validate_receipt(sar_write))
    _seal(sar_write)
    if (substrate['domain'], substrate['case_id']) != ('mixed', substrate_case_id):
        raise ValueError('Expected a substrate ERC receipt')
    if sar_write['domain'] != 'mixed_signal' or sar_write['case_id'] not in sar_case_ids:
        raise ValueError('Expected a SAR write receipt')
    if declared:  # Show how much the foreign calibration covers; no completeness is claimed for it.
        metrics.update({'calibration.corners': len(profiles), 'calibration.faults': len(profiles[corner])})
    limits = sorted({'limit.parasitic-extraction', SUBSTRATE_LIMIT_ID, *substrate['limit_ids'], *sar_write['limit_ids']})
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
        if max(abs(lo), abs(hi)) <= CLEAN_PROBE_FRACTION * limit_v:
            receipt.update(verdict='PASS', summary='The clean observation raised no alarm.', levers=[])
        _classify(receipt, profiles[corner], opposing_paths[corner], lo, hi, limit_v, pathways)
    return validate_receipt(receipt)


def write_receipt(out, calibration, **case):
    """Publish a validated receipt in an existing caller-owned 0700 directory."""
    if '..' in Path(out).parts:  # Refused as written: safe_path returns the normalized spelling.
        raise ValueError('Receipt path must not contain ".."')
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
