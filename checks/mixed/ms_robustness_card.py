# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score a sealed calibration by leave-one-seed-out where possible, otherwise by replaying its intervals."""
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import stat

from checks.evidence_schema import validate_receipt
from checks.mixed import counterfactual_f0 as f0
from generators.zprobe import ms_check as zprobe
from models.fit.assume import decode_json, finite_number
from tools.strict_io import (_open_directory, atomic_write_file, canonical_json, parse_strict_json,
                             private_parent, require_int, safe_path)

LIMIT_IDS = ['limit.mixed-signal-top-assembly', 'limit.parasitic-extraction', 'limit.release-45-circuit-benches']
SAR_SUMMARY = dict(passed=True, bits=10, codes_verified=1024, cycle_count=12)


def _read_json(path):
    """Return a regular file's bytes and value, refusing numbers that decode inexactly to zero."""
    with _open_directory(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f'Expected a regular JSON file: {path}')
            raw = stream.read()
    value = parse_strict_json(raw, str(path))
    decode_json(raw)
    return raw, value


def _shards(directory):
    for entry in sorted(directory.iterdir()):
        path = safe_path(entry)
        if path.is_dir():
            yield from _shards(path)
        elif path.suffix == '.json':
            yield _read_json(path)[1]


def _row_key(row):
    fault, corner = row.get('fault_id'), row.get('corner')
    if type(fault) is not str or not fault.strip() or corner not in f0.CORNERS:
        raise ValueError('Expected a fault_id and calibrated corner')
    return fault, corner


def discover_calibration_samples(directory):
    """Find F0 sample objects annotated with fault_id, each carrying corner and seed."""
    samples = {}
    for sample in _shards(safe_path(directory)):
        if type(sample) is not dict:
            raise ValueError('Expected a calibration sample object')
        key = (*_row_key(sample), require_int(sample.get('seed'), 'seed'))
        if key in samples and canonical_json(samples[key]) != canonical_json(sample):
            raise ValueError(f'Conflicting calibration samples for {key}')
        samples[key] = sample
    return [samples[key] for key in sorted(samples)]


def _seal(matrix):
    payload = {key: value for key, value in matrix.items() if key != 'sha256'}
    return dict(payload, sha256=zprobe._digest(payload))


def _source(source, negative_controls):
    """Return a matrix object or its supplied bytes, assembling only a harvest directory."""
    source = source.encode('utf-8') if isinstance(source, str) and source.lstrip().startswith('{') else source
    path = None if isinstance(source, (dict, bytes)) else safe_path(source)
    if path is not None and path.is_dir():
        cells = defaultdict(list)
        for sample in discover_calibration_samples(path):
            cells[_row_key(sample)].append(sample)
        rows = [dict(fault_id=fault, corner=corner, samples=samples) for (fault, corner), samples in cells.items()]
        return _seal(dict(schema_version=1, rows=rows, negative_controls=negative_controls or []))
    if negative_controls is not None:
        raise ValueError('negative_controls apply only to a harvest directory, not to an assembled matrix')
    return source if path is None else _read_json(path)[0]


def _complete(matrix, seed_count):
    """Check cell coverage and the exact seed set of every cell. A sample without a seed is incomplete."""
    cells = {}
    for row in matrix['rows']:
        key = _row_key(row)
        if key in cells:
            raise ValueError(f'Duplicate calibration row for {key}')
        if any(sample.get('fault_id', key[0]) != key[0] for sample in row['samples']):
            raise ValueError(f'A sample fault_id differs from its row {key}')
        seeds = [require_int(sample['seed'], 'seed') for sample in row['samples'] if 'seed' in sample]
        exact = (len(row['samples']) == len(seeds) == len(set(seeds)) == seed_count
                 and all(0 <= seed < seed_count for seed in seeds))
        cells[key] = exact
    return len({fault for fault, _ in cells}) == 20 and len(cells) == 20 * len(f0.CORNERS) and all(cells.values())


def _verify(source, seed_count, *, limit=None):
    """Return the verdict, profiles or reason, parsed matrix, opposing paths and controls."""
    matrix = None
    try:
        # Supplied bytes reach the loader unchanged, so it applies its own number checks to them.
        raw = canonical_json(source) if isinstance(source, dict) else source
        matrix = parse_strict_json(raw, 'calibration matrix')
        decode_json(raw)
        if not _complete(matrix, seed_count):
            zprobe._seal(matrix)
            return 'UNSUPPORTED', 'The calibration needs all 20 faults, six corners and exact seed sets.', matrix, {}, []
        profiles, controls, opposing = zprobe._read_calibration(raw, limit=limit)
        return 'PASS', profiles, matrix, opposing, controls
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
        return 'FAIL', f'Calibration verification failed. {error}', matrix, {}, []


def assemble_calibration_matrix(source, *, seed_count=36, negative_controls=None):
    """Verify a seeded matrix, or assemble annotated samples with supplied measured controls."""
    require_int(seed_count, 'seed_count', minimum=1)
    verdict, result, matrix, _, _ = _verify(_source(source, negative_controls), seed_count)
    if verdict != 'PASS':
        raise ValueError(result)
    return matrix


def _negative_controls(matrix, seed_count):
    blind = [dict(control, passed=False) if control['control_id'] == 'broken_mask_diagonal_invariance'
             else control for control in matrix['negative_controls']]
    swapped = list(matrix['rows'])
    first = swapped[0]
    other = next(i for i, row in enumerate(swapped) if row['corner'] == first['corner']
                 and row['fault_id'] != first['fault_id'])
    second = swapped[other]
    # Relabel the samples with their new rows, so that only the seal can reveal the swap.
    for index, row, fault in ((0, first, second['fault_id']), (other, second, first['fault_id'])):
        swapped[index] = dict(row, fault_id=fault, samples=[dict(sample, fault_id=fault) for sample in row['samples']])
    cases = (('tampered_blind_control', 'FAIL', _seal(dict(matrix, negative_controls=blind))),
             ('swapped_fault_row', 'FAIL', dict(matrix, rows=swapped)),
             ('incomplete_seeds_or_missing_corner', 'UNSUPPORTED', _seal(dict(matrix, rows=[
                 row for row in matrix['rows'] if row['corner'] != f0.CORNERS[-1]]))))
    for name, expected, changed in cases:
        observed = _verify(changed, seed_count)[0]
        yield dict(control_id=name, expected=expected, observed=observed, passed=observed == expected)


def _trials(values, held_out):
    """Pair observed disturbances with the calibrating values that score them."""
    return [([v], values[:i] + values[i+1:]) for i, v in enumerate(values)] if held_out else [(values, values)]


def _score(trials, limit):
    """Count observations above the limit, and misses whose calibrating values all lie within it."""
    above = [known for seen, known in trials if zprobe._magnitude(zprobe._interval(seen))['lower'] > limit]
    return len(above), sum(max(map(abs, known)) <= limit for known in above)


def _missed_control(seed_count, held_out, limit):
    """Inject an above-limit observation that its calibration passes. It must be counted as a miss."""
    low, high = 0.25 * limit, 2.0 * limit
    trials = _trials([low] * (seed_count - 1) + [high], True) if held_out else [([high], [low])]
    observed = 'FAIL' if _score(trials, limit)[1] else 'PASS'
    return dict(control_id='missed_above_limit_control', expected='FAIL', observed=observed, passed=observed == 'FAIL')


def _profile(points, *, limit):
    """Build one fault's corner signature and cancellation witnesses as zprobe._read_calibration does."""
    bands = {key: zprobe._interval([p[key] for p in points],
                                  min_half_width=zprobe.SHAPLEY_RESIDUAL_V if key in zprobe.OFF else 0)
             for key in points[0] if key != 'disturbance_v'}
    bands['disturbance_v'] = zprobe.prediction_interval([p['disturbance_v'] for p in points], limit=limit)
    witnesses = {path: {other for other in zprobe.OFF
                        if any(p[path] < 0 < p[other] or p[other] < 0 < p[path] for p in points)}
                 for path in zprobe.OFF}
    return bands, witnesses


def _classify_trials(matrix, profiles, opposing, limit, held_out):
    """Classify every above-limit sample, rebuilding its own fault signature without its seed when held out."""
    counts, unmatched = Counter(), []
    for row in matrix['rows']:
        fault, corner = _row_key(row)
        points = [zprobe._sample(sample, corner) for sample in row['samples']]
        for index, point in enumerate(points):
            v = point['disturbance_v']
            if abs(v) <= limit:
                continue
            others = points[:index] + points[index+1:] if held_out else points
            known = [other['disturbance_v'] for other in others]
            bands, witnesses = (_profile(others, limit=limit) if held_out else
                                (profiles[corner][fault], opposing[corner][fault]))
            observed = dict(verdict='UNSUPPORTED', metrics={})
            zprobe._classify(observed, {**profiles[corner], fault: bands}, {**opposing[corner], fault: witnesses},
                             v, v, limit)
            unsupported = observed['verdict'] == 'UNSUPPORTED'
            # A miss is a passing verdict, or other seeds that never saw this fault above the limit.
            missed = (observed['verdict'] not in ('FAIL', 'INCONCLUSIVE', 'UNSUPPORTED')
                      or _score([([v], known)], limit)[1] > 0)
            counts['scored'] += 1
            counts['missed'] += missed
            counts['unsupported'] += unsupported
            unmatched += [f'{fault}/{corner}/{row["samples"][index]["seed"]}'] if unsupported else []
            counts['undetected'] += missed or unsupported
            counts['outside'] += not min(known) <= v <= max(known)  # Keep reporting raw training extrema.
    return counts, unmatched


def _metrics(matrix, profiles, opposing, limit, held_out):
    faults = sorted(profiles[f0.CORNERS[0]])
    counts = [len(row['samples']) for row in matrix['rows']]
    trials, unmatched = _classify_trials(matrix, profiles, opposing, limit, held_out)
    above = ambiguous = stability = cancellation = alarms = 0
    for corner, rows in profiles.items():
        # A known sub-limit 000 probe stays clean if no fault signature covers it.
        clean = dict(verdict='PASS', metrics={})
        zprobe._classify(clean, rows, opposing[corner], 0.0, zprobe.CLEAN_PROBE_FRACTION * limit, limit)
        alarms += clean['verdict'] != 'PASS'
    for fault in faults:
        leaders = Counter()
        for corner, rows in profiles.items():
            profile = rows[fault]
            band = zprobe._magnitude(profile['disturbance_v'])
            if band['lower'] > limit:
                above += 1
            elif band['upper'] > limit:
                ambiguous += 1
            leaders[max(f0.PATHWAYS, key=lambda p: abs(profile[p]['lower']/2 + profile[p]['upper']/2))] += 1
            cancellation += any(opposing[corner][fault].values())
        stability += max(leaders.values())
    miss = trials['missed'] / trials['scored'] if above else None
    # An unsupported trial is not a detection, so it lowers detection_rate without counting as a miss.
    detection = 1.0 - trials['undetected'] / trials['scored'] if above else None
    # Fault matching uses disturbance voltage, so only a gap in its bands can separate a pair.
    resolution = f0.LIMITS['shapley_residual_v']
    disturbance = [{fault: row['disturbance_v'] for fault, row in rows.items()} for rows in profiles.values()]
    confused = [(a, b) for a, b in combinations(faults, 2) if all(
        max(bands[a]['lower'], bands[b]['lower']) - min(bands[a]['upper'], bands[b]['upper']) <= resolution
        for bands in disturbance)]
    signatures = {canonical_json([profiles[corner][fault] for corner in f0.CORNERS]) for fault in faults}
    return dict(fault_count=len(faults), corner_count=len(profiles), cells_evaluated=len(counts),
                min_seeds_per_cell=min(counts), max_seeds_per_cell=max(counts), above_limit_cells=above,
                ambiguous_cells=ambiguous, detection_rate=detection, miss_rate=miss,
                false_alarm_rate=alarms/len(profiles), pathway_attribution_stability=stability/len(counts),
                opposing_path_cells=cancellation, above_limit_trials=trials['scored'],
                missed_above_limit_trials=trials['missed'], unsupported_trials=trials['unsupported'],
                distinct_fault_signatures=len(signatures), indistinguishable_fault_pairs=len(confused),
                held_out_above_limit_outside_range=trials['outside'] if held_out else None), confused, unmatched, trials


def robustness_card(calibration, *, limit_v, expected_seed_count=36, variant_id=None,
                    sar_rtl_verification=None, negative_controls=None):
    """Evaluate detection, ambiguity, fault separation and attribution of a calibration."""
    require_int(expected_seed_count, 'expected_seed_count', minimum=1)
    if not finite_number(limit_v) or limit_v <= 0:
        raise ValueError('Expected a positive finite voltage limit')
    if variant_id is not None and (type(variant_id) is not str or not variant_id.strip()):
        raise ValueError('Expected a nonempty variant_id')
    try:  # A SAR summary that is not finite JSON of bounded depth is refused and never copied into the receipt.
        parse_strict_json(attached := canonical_json([sar_rtl_verification]), 'SAR summary')  # nested as in the receipt
    except (TypeError, ValueError, RecursionError):
        attached = None
    source = _source(calibration, negative_controls)
    verdict, result, matrix, opposing, controls = _verify(source, expected_seed_count, limit=limit_v)
    next_probe, candidates, evidence = None, [], {}
    metrics = dict(disturbance_limit_v=limit_v)
    summary, lever = result, 'Check the calibration seal, controls and full fault, corner and seed coverage.'
    if matrix is not None:
        evidence['calibration_sha256'] = zprobe._digest(matrix)
    if verdict == 'PASS':
        held_out = expected_seed_count > 1
        evidence.update(evaluation_mode='leave-one-seed-out' if held_out else 'calibration-interval-replay',
                        seed_completeness_verified=True)
        measured, confused, unmatched, trials = _metrics(matrix, result, opposing, limit_v, held_out)
        # Receipt metrics must be finite numbers, so an undefined rate is left out.
        metrics.update((name, value) for name, value in measured.items() if value is not None)
        controls = [*controls, *_negative_controls(matrix, expected_seed_count),
                    _missed_control(expected_seed_count, held_out, limit_v)]
        # An attached summary must be the complete 10-bit one and name which verifier produced it.
        accepted = [canonical_json([dict(SAR_SUMMARY, verified_by=by)]) for by in ('python-golden-model', 'icarus-verilog')]
        named = (f'Inspect the seed spread of the {len(unmatched)} unsupported held-out trials. The first '
                 f'(fault/corner/seed) are {", ".join(unmatched[:6])}.')
        covered_miss = trials['undetected'] > trials['unsupported']  # A miss that is not also unsupported.
        if ((sar_rtl_verification is not None and attached not in accepted) or not all(c['passed'] for c in controls)
                or covered_miss or measured['false_alarm_rate'] > 0):
            verdict, summary = 'FAIL', 'Detection, false alarms, verification or a negative control failed.'
            lever = 'Inspect the detection metrics and verification results.' + (f' {named}' if unmatched else '')
        elif unmatched:
            verdict, summary, lever = 'UNSUPPORTED', 'Some above-limit disturbances match no calibrated signature.', named
        elif measured['ambiguous_cells']:
            verdict, summary = 'INCONCLUSIVE', 'Calibrated disturbance intervals straddle the voltage limit.'
            candidates = ['within_limit', 'above_limit']
            lever = 'Repeat the active differential measurement in the affected cells.'
            next_probe = dict(probe_id='repeat_active', measurement=lever, discriminates=candidates)
        elif not measured['above_limit_cells']:
            verdict, summary = 'UNSUPPORTED', 'No fault-corner cell exceeded limit_v, so detection proof is undefined.'
            lever = 'Check that limit_v is intended. Detection proof needs a calibrated disturbance above it.'
        elif confused:
            verdict, summary = 'INCONCLUSIVE', 'Some faults have signatures that the calibration cannot separate.'
            candidates = [f'fault:{fault}' for fault in sorted({fault for pair in confused for fault in pair})]
            lever = 'Add a measurement that separates the listed faults, or merge them into one fault class.'
            next_probe = dict(probe_id='separate_faults', measurement=lever,
                              discriminates=[f'fault:{fault}' for fault in confused[0]])
        elif sar_rtl_verification is None or sar_rtl_verification['verified_by'] != 'icarus-verilog':
            verdict, summary = 'INCONCLUSIVE', 'The SAR controller RTL has no Icarus Verilog verification.'
            candidates = ['python_model_only', 'rtl_silicon_parity']
            lever = 'Attach an icarus-verilog cycle-parity summary of the SAR controller RTL.'
            next_probe = dict(probe_id='iverilog_cycle_parity', discriminates=candidates,
                              measurement='Compare the RTL under iverilog and vvp with the Python model each cycle.')
        else:
            summary = ('Leave-one-seed-out detected every held-out above-limit disturbance.' if held_out else
                       'Calibration self-consistency replay without seed hold-out, not an out-of-sample detection proof.')
            summary += ' The clean baseline raised no alarm and all faults are separable.'
    receipt = dict(schema_version=1, case_id='ms-robustness', domain='mixed_signal', verdict=verdict,
                   summary=summary, metrics=metrics, limit_ids=list(LIMIT_IDS),
                   levers=[] if verdict == 'PASS' else [lever], indistinguishable_candidates=candidates,
                   next_best_probe=next_probe, consumer_gate='20-fault mixed-signal robustness proof',
                   negative_controls=controls, expected_seed_count=expected_seed_count, **evidence)
    if variant_id is not None:
        receipt['variant_id'] = variant_id
    if sar_rtl_verification is not None:
        receipt['sar_rtl_verification'] = sar_rtl_verification if attached else 'refused: not finite JSON'
    return validate_receipt(receipt)


def publish(out, receipt):
    """Create a validated receipt in an existing 0700 directory."""
    out = safe_path(out, allow_missing=True)
    with _open_directory(out.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
            raise ValueError('Receipt parent must be mode 0700')
        data = canonical_json(validate_receipt(receipt))
        with TemporaryDirectory(dir=out.parent) as directory:
            staged = Path(directory)/'receipt.json'
            atomic_write_file(staged, data)
            os.link(staged.relative_to(out.parent), out.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
    return receipt


def write_receipt(out, calibration, **case):
    """Evaluate the calibration and publish the resulting receipt."""
    return publish(out, robustness_card(calibration, **case))
