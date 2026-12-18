# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Judge extractor evidence against the sealed four-bench pre-registration.

A candidate has an A/B candidate_id, shape_count, sealed_holdout_shape_count,
repeat_3x_hash_match, hygiene counts, and a benches object keyed by BENCHES.
Hygiene contains prod_loc, verif_loc, gpl_lgpl_bytes_in_repo, tools_py_delta,
and pdk_specific_if_lines. Reference samples must match the separate sealed 3D BEM inventory.
Supply nonempty [reference, extracted] rows for c_total_f, t50_s and sar_cdac_c_total_f (SAR only),
and nonempty [reference, extracted (zero if missing), reference total C] rows for coupling_f.
Supply the worst sheet_r_err per bench and ota_pm_err_deg on ota_5t. Put nominal
and named faults verdicts in nominal and faults. pin_cap_residual_f is
a [reference, absolute residual] row or an array of such rows in farads.
Each bench records wall_s and peak_rss_gib under ex44_cold_single_thread.
"""

from fractions import Fraction
from hashlib import sha256
import math

from generators.zprobe.schema import validate_receipt
from tools.strict_io import canonical_json, require_int

PREREG_SHA256 = '2da73d7b94ee0f7e8a8c4d250e0d6396e95e737c9739b8d0edf3571fa86ce8c8'
BENCHES = ('inv_x1', 'ota_5t', 'sram_6t_bl', 'sar_10b')
FAULTS = ('mutual_c_drop', 'coupling_location_shift', 'pin_cap_or_footprint_double_count')
# Rows follow BENCHES. Percent limits apply to total C, coupling C and t50.
ACCURACY_PERCENT = ((5, 10, 5), (7, 10, 7), (5, 8, 5), (7, 10, 8))
EX44_COLD_LIMITS = ((60, 1), (300, 4), (180, 2), (1800, 8))
LOC_LIMITS = ((750, 350), (350, 250))
SEALED_BENCHES = ('stdcells', 'analog', 'sram_6t', 'sar_10b')
REFERENCE_FIELDS = {'c_total_f': 'total_c', 'coupling_f': 'coupling_pairs',
                    'pin_cap_residual_f': 'pin_cap', 't50_s': 't50', 'sar_cdac_c_total_f': 'sar_cdac'}


def _object(value, label):
    if type(value) is not dict:
        raise ValueError(f'{label} must be an object')
    return value


def _number(value, label):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)) or value < 0:
        raise ValueError(f'{label} must be a finite nonnegative number')
    # Compare exact decimals from the JSON evidence at the inclusive boundaries.
    return Fraction(str(value))


def _samples(value, width, label):
    if type(value) not in (list, tuple):
        raise ValueError(f'{label} must be an array of measurements')
    for row in value:
        if type(row) not in (list, tuple) or len(row) != width:
            raise ValueError(f'{label} measurements must have {width} values')
        yield tuple(_number(item, label) for item in row)


def _sealed_inventory(reference):
    reference = _object(reference, 'sealed_reference')
    if reference.keys() != set(SEALED_BENCHES):
        raise ValueError('sealed_reference must cover all four benches')
    inventory = {name: {} for name in BENCHES}
    for name, sealed_name in zip(BENCHES, SEALED_BENCHES):
        bench = _object(reference[sealed_name], sealed_name)
        fields = {field: key for field, key in REFERENCE_FIELDS.items() if key != 'sar_cdac' or name == 'sar_10b'}
        if bench.keys() != set(fields.values()):
            raise ValueError(f'{sealed_name} must contain its required inventories')
        for field, key in fields.items():
            rows, label = bench[key], f'{sealed_name}.{key}'
            if type(rows) not in (list, tuple) or not rows:
                raise ValueError(f'{label} must be a nonempty array')
            samples = sorted(_samples(rows, 2, label) if key == 'coupling_pairs'
                             else ((_number(value, label),) for value in rows))
            if any(0 in row for row in samples):
                raise ValueError(f'{label} values must be positive')
            inventory[name][field] = samples
        max_total = max(inventory[name][field][-1][0] for field in ('c_total_f', 'sar_cdac_c_total_f') if field in fields)
        if any(not coupling <= total <= max_total for coupling, total in inventory[name]['coupling_f']):
            raise ValueError(f'{sealed_name}.coupling_pairs has an invalid reference total')
    return inventory


def _accuracy(name, bench, limits, failures, references):
    c_pct, cc_pct, t50_pct = (Fraction(value, 100) for value in limits)
    worst = Fraction(0)

    def judge(field, score):
        nonlocal worst
        worst = max(worst, score)
        if score > 1:
            failures.append(f'{name}.{field} exceeds its accuracy limit')

    def measurements(field, width):
        samples = list(_samples(bench.get(field), width, field))
        references[field] = sorted((ref, *context) for ref, _, *context in samples)
        if not samples:
            failures.append(f'{name}.{field} has no measurements')
        return samples

    comparisons = [('c_total_f', c_pct, Fraction('1e-18')), ('t50_s', t50_pct, Fraction('1e-13'))]
    if name == 'sar_10b':
        comparisons.append(('sar_cdac_c_total_f', Fraction('0.05'), Fraction('1e-18')))
    max_total = 0
    for field, tolerance, floor in comparisons:
        samples = measurements(field, 2)
        if not samples:
            continue
        if field != 't50_s':
            max_total = max(max_total, references[field][-1][0])
        score = max(abs(extracted - ref) / max(floor, tolerance * ref)
                    for ref, extracted in samples)
        judge(field, score)

    zero_drop_count = 0
    cc_score = Fraction(0)
    for ref, extracted, total in measurements('coupling_f', 3):
        if not ref <= total <= max_total:
            failures.append(f'{name}.coupling_f has an invalid reference total')
            continue
        if ref >= Fraction('20e-18') and extracted == 0:
            zero_drop_count += 1
        if ref >= max(Fraction('10e-18'), Fraction('0.02') * total):
            cc_score = max(cc_score, abs(extracted - ref) / (cc_pct * ref))
    judge('coupling_f', cc_score)
    if zero_drop_count:
        failures.append(f'{name}.zero_drop_count={zero_drop_count}')
    judge('sheet_r_err', _number(bench.get('sheet_r_err'), 'sheet_r_err') / Fraction('0.03'))
    if name == 'ota_5t':
        judge('ota_pm_err_deg', _number(bench.get('ota_pm_err_deg'), 'ota_pm_err_deg') / Fraction('2.5'))
    return worst


def _evaluate(candidate, inventory=None):
    canonical_json(candidate)  # Reject nonfinite or non-JSON evidence before using any field.
    kind = _object(candidate, 'candidate').get('candidate_id')
    if kind not in ('A', 'B'):
        raise ValueError('candidate_id must be A or B')
    benches = _object(candidate.get('benches'), 'benches')
    accuracy, faults, resources, hygiene = [], [], [], []
    worst = Fraction(0)
    shapes = require_int(candidate.get('shape_count'), 'shape_count', minimum=1)
    holdout = require_int(candidate.get('sealed_holdout_shape_count'), 'sealed_holdout_shape_count',
                          minimum=0, maximum=shapes)
    if 5 * holdout < shapes:
        accuracy.append('sealed holdout covers less than 20% of shapes')
    if candidate.get('repeat_3x_hash_match') is not True:
        resources.append('operational resource suitability: three repeat hashes must match')

    for name, limits, (wall, rss) in zip(BENCHES, ACCURACY_PERCENT, EX44_COLD_LIMITS):
        if name not in benches:
            for axis in (accuracy, faults, resources):
                axis.append(f'{name}: missing benchmark evidence')
            continue
        bench = _object(benches[name], name)
        references = {}
        worst = max(worst, _accuracy(name, bench, limits, accuracy, references))
        if bench.get('nominal') != 'PASS':
            faults.append(f'{name}.nominal must be PASS')
        mutants = _object(bench.get('faults', {}), 'faults')
        for fault in FAULTS:
            if mutants.get(fault) != 'FAIL':
                faults.append(f'{name}.{fault} must be FAIL')
        pins = bench.get('pin_cap_residual_f', [])
        if type(pins) in (list, tuple) and pins and type(pins[0]) not in (list, tuple):
            pins = [pins]
        pins = list(_samples(pins, 2, 'pin_cap_residual_f'))
        references['pin_cap_residual_f'] = sorted((ref,) for ref, _ in pins)
        if not pins:
            faults.append(f'{name}.pin_cap_residual_f is missing')
        if any(residual > max(Fraction('0.01') * ref, Fraction('5e-18')) for ref, residual in pins):
            faults.append(f'{name}.pin_cap_residual_f exceeds its fault residual limit')
        if inventory is not None:
            for field, samples in inventory[name].items():
                if references[field] != samples:
                    accuracy.append(f'{name}.{field} does not match the sealed reference inventory')

        usage = _object(bench.get('ex44_cold_single_thread'), 'ex44_cold_single_thread')
        for field, limit in (('wall_s', wall), ('peak_rss_gib', rss)):
            if _number(usage.get(field), field) > limit:
                resources.append(f'{name}.{field} exceeds its operational resource suitability limit')

    prod, verif = LOC_LIMITS[('A', 'B').index(kind)]
    counts = _object(candidate.get('hygiene'), 'hygiene')
    for field, limit in (('gpl_lgpl_bytes_in_repo', 0), ('tools_py_delta', 0), ('pdk_specific_if_lines', 0),
                         ('prod_loc', prod), ('verif_loc', verif)):
        if require_int(counts.get(field), field, minimum=0) > limit:
            hygiene.append(f'{field} exceeds {limit}')
    try:
        normalized = float(worst)
    except OverflowError as error:
        raise ValueError('worst normalized error is out of range') from error
    return dict(passed_accuracy=not accuracy, passed_faults=not faults, passed_resources=not resources,
                passed_hygiene=not hygiene, worst_norm_error=normalized,
                failures=list(dict.fromkeys(accuracy + faults + resources + hygiene))), worst


def evaluate_candidate(candidate):
    """Report axis outcomes using the submitted references for diagnostics."""
    return _evaluate(candidate)[0]


def adjudicate_candidates(candidate_a, candidate_b=None, *, p0_converged=True, sealed_reference=None):
    """Decide using the independent BEM inventories, with None for an absent candidate."""
    evaluations, scores, inventory = {}, {}, None
    if p0_converged is not True:
        summary = 'Wait for P0 to converge before evaluating extractors.'
    else:
        try:
            inventory = _sealed_inventory(sealed_reference)
        except ValueError as error:
            summary = f'Sealed reference is invalid: {error}'
    if inventory is None:
        decision, verdict = 'HOLD_P0_UNCONVERGED', 'UNSUPPORTED'
    else:
        for kind, candidate in (('A', candidate_a), ('B', candidate_b)):
            if candidate is None:
                continue
            try:
                evaluation, score = _evaluate(candidate, inventory)
                if candidate['candidate_id'] != kind:
                    raise ValueError(f'candidate_id does not match slot {kind}')
            except (ValueError, TypeError, RecursionError) as error:
                evaluations[kind] = dict(passed_accuracy=False, passed_faults=False, passed_resources=False,
                                         passed_hygiene=False, worst_norm_error=None, failures=[str(error)])
            else:
                evaluations[kind], scores[kind] = evaluation, score
        passing = [kind for kind, evaluation in evaluations.items() if not evaluation['failures']]
        if passing:
            selected = passing[0]
            if len(passing) == 2 and scores['B'] < scores['A'] and 2 * scores['B'] <= scores['A']:
                selected = 'B'
            decision, verdict = f'SELECT_CANDIDATE_{selected}', 'PASS'
            summary = f'Candidate {selected} qualifies. Explicit release approval is required before deployment.'
        else:
            decision, verdict = 'HOLD_KEEP_NATIVE_SPEF', 'FAIL'
            summary = 'Keep native SPEF. No candidate passed every mandatory axis.'

    body = dict(schema_version=1, domain='digital', case_id='v70-pex-prereg-decision-gate',
                verdict=verdict, summary=summary, metrics={'waveform_bytes_retained': 0},
                limit_ids=['limit.parasitic-extraction', 'limit.version-22-standalone-openrcx-rules-limits'],
                levers=[] if verdict == 'PASS' else [summary], indistinguishable_candidates=[],
                next_best_probe=None, consumer_gate=decision, negative_controls=[], decision=decision,
                prereg_contract_sha256=PREREG_SHA256, candidate_evaluations=evaluations)
    receipt = dict(body, sha256=sha256(canonical_json(body)[:-1]).hexdigest())
    return validate_receipt(receipt)
