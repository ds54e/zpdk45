# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay harvested digital receipts into one summary receipt, without any simulation.
    python3 -B -c "from checks.digital.harvest_replay import main; raise SystemExit(main())" \
        --receipts-dir DIR [--receipts-dir DIR ...] --out OUT_JSON
Not registered in checks.run_all: no entry-point block, so `python3 -m` does nothing.
Exit status: 0 PASS, 1 FAIL, 2 when no summary could be written. The directory of OUT_JSON must have mode 0700.
Every receipt must carry its body sha256, a batch needs at least one PASS and names at most one mc_formula_id,
and release 5.5 allows no HVT LVF receipt.
"""
import argparse
from collections import Counter
from decimal import Decimal
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import zlib

from checks.evidence_schema import CAPABILITIES, VERDICTS, _number, validate_receipt
from tools.strict_io import atomic_write_file, canonical_json, parse_strict_json, safe_path

GATE, SIMULATOR, MAX_BYTES = 'v55-digital-harvest-replay', 'ngspice-44.2', 32 << 20
TT_FIELDS = dict(corner='tt', pvt_corner='tt_1p00V_27C')


# Sealed 20-path timing comparisons: verdict, paths, paths at a macro boundary.
V50_STA_RECEIPTS={'fracn':('PASS',8,0),'ramp_ctrl':('PASS',8,0),'sram_ctrl':('INCONCLUSIVE',4,3)}
# SHA-256 of the combined card that held the three receipts.
V50_STA_CARD_SHA256='c8e4c80198d7083dcf4a2c26d9ddc045024a4d2cdd65915962df2bdae685ebf2'


def v50_receipts(root):
    """Read the sealed timing comparisons; refuse anything but the complete measured 20-path set.

    Every counted or quoted number is recomputed from the observations. The three receipts together
    are the combined card without their added digest field, so its bytes are rebuilt and hashed.
    """
    from checks.digital.sta_card import CONTROLS, GATE, judge
    from tools.strict_io import parse_strict_json

    receipts, sources = {}, set()
    for design, (verdict, paths, boundary) in V50_STA_RECEIPTS.items():
        name = f'models/lib/v50_receipts/sta_card_{design}.json'
        try:
            record = parse_strict_json((root/name).read_bytes(), name)
            validate_receipt(record)
            metrics, rows, source = record['metrics'], record['paths'], record['source_card_sha256']
            stats = judge(rows)
            judged = [row for row in stats['rows'] if not row['boundary']]
            observed = {key: value for key, value in stats.items() if key not in ('rows', 'verdict')}
            observed.update(
                delta_raw_ps=dict(lower=min(row['delta_raw_ps'] for row in judged),
                                  upper=max(row['delta_raw_ps'] for row in judged)),
                min_optimism_margin_ps=min(row['t_max_wide_ps']-row['spice_ps'] for row in judged))
            expected = dict(path_tier=20, path_count=paths, boundary_path_count=boundary,
                            judged_path_count=paths-boundary, widen_fraction=0.1, waveform_bytes_retained=0,
                            widened_false_optimism_count=0, widened_pessimism_count=0)
            accepted = (
                record['evidence_mode'] == 'measured-comparison' and record['verdict'] == verdict == stats['verdict']
                and record['consumer_gate'] == GATE and record['case_id'] == f'sta_card_{design}_tier20'
                # A row is a boundary row exactly when it has no simulated arrival.
                and stats['rows'] == rows
                and all(metrics[key] == value for key, value in (*expected.items(), *observed.items()))
                and [item['control_id'] for item in record['negative_controls']] == list(CONTROLS)
                and all(item['passed'] is True for item in record['negative_controls'])
                and (not boundary or bool(record['indistinguishable_candidates'] and record['next_best_probe'])))
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ValueError(f'{name}: unreadable or incomplete timing receipt: {error!r}') from error
        if not accepted:
            raise ValueError(f'{name}: not the sealed measured 20-path timing receipt')
        receipts[design] = record
        sources.add(source)
    # Field set and serialization of checks.digital.sta_card.sta_card and main.
    verdicts = {record['verdict'] for record in receipts.values()}
    card = dict(tier=20, evidence_mode='measured-comparison',
                verdict=next((v for v in ('FAIL', 'UNSUPPORTED', 'INCONCLUSIVE') if v in verdicts), 'PASS'),
                receipts={design: {key: value for key, value in record.items() if key != 'source_card_sha256'}
                          for design, record in receipts.items()})
    digest = hashlib.sha256((json.dumps(card, indent=1, sort_keys=True)+'\n').encode()).hexdigest()
    if not sources == {digest} == {V50_STA_CARD_SHA256}:
        raise ValueError('The timing receipts are not the contents of the one combined card they name')
    return receipts


def body_digest(value):
    # Producers sign the compact body without the newline with which canonical_json ends a file.
    return hashlib.sha256(canonical_json(value)[:-1]).hexdigest()


def inexact_numbers(raw):
    """Number literals that a binary float does not keep, so that a body digest cannot see them edited."""
    inexact = []
    try:
        json.loads(raw, parse_float=lambda text: Decimal(text) == Decimal(repr(float(text))) or inexact.append(text))
    except ArithmeticError as error:
        raise ValueError(f'number out of range ({error!r})') from error
    return inexact


def fields(value):
    """Every (key, value) pair at any depth: timing rows and tables state variation data, cells and corners."""
    stack = [value]
    while stack:
        node = stack.pop()
        if type(node) is dict:
            yield from node.items()
        stack += node.values() if type(node) is dict else node if type(node) is list else ()


def variation_and_hvt(pairs):
    """Whether a receipt carries variation (LVF, OCV) data, and whether it names a high-threshold flavour or cell."""
    words = [key for key, _ in pairs] + [str(v) for k, v in pairs if k in ('case_id', 'consumer_gate', 'control_id')]
    names = ' '.join(str(v) for k, v in pairs
                     if k in ('case_id', 'consumer_gate', 'cell', 'vt_family', 'vt_flavor', 'device_family',
                              'sensitivity_vt_family'))
    return (bool(re.search('lvf|ocv|sigma|variation|mc_formula_id', ' '.join(words).lower())),
            'hvt' in re.split('[^a-z0-9]+', names.lower()))


def checked_path(text, *, allow_missing=False):
    if '..' in Path(text).parts:
        raise ValueError("'..' is not allowed in a path")
    return safe_path(text, allow_missing=allow_missing)


def read_bounded(name, dir_fd):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_size > MAX_BYTES:
            raise ValueError('not a regular file within the size limit')
        reader = gzip.GzipFile(fileobj=stream) if name.lower().endswith('.gz') else stream
        data = bytearray()
        while chunk := reader.read1(min(1 << 20, MAX_BYTES + 1 - len(data))):  # read1 never reads ahead
            data += chunk
    if len(data) > MAX_BYTES:
        raise ValueError('decompressed data exceeds the size limit')
    return bytes(data)


def _hvt_evidence_fault(record, pairs):
    from checks.probes import hvt_lvf_gate as gate

    stages = record.get('stages')
    if (not isinstance(stages, dict) or not {'b1', 'b2', 'b3', 'provenance'} <= stages.keys()
            or any(not isinstance(v, dict) or any(stage != 'PASS' for stage in v.values())
                   for k, v in pairs if k == 'stages')):
        return 'HVT LVF requires passing B1, B2, B3 and provenance stages'
    identity = record.get('identity')
    if (not isinstance(identity, dict)
            or not gate._card_matches(identity.get('expanded_model_sha256'), gate._tt_model_digests())
            or not isinstance(digest := identity.get('sensitivity_json_sha256'), str)
            or not re.fullmatch('[0-9a-f]{64}', digest)):
        return 'HVT LVF requires TT model and HVT sensitivity digests'
    try:
        shipped = gate.SVT_CALIBRATION.read_bytes()
        canonical = canonical_json(parse_strict_json(shipped, 'SVT calibration'))
    except (OSError, ValueError):
        return 'HVT LVF cannot verify the shipped SVT calibration digests'
    if digest in (hashlib.sha256(shipped).hexdigest(), hashlib.sha256(canonical).hexdigest()):
        return 'HVT LVF uses a shipped SVT calibration digest'
    if ('sensitivity_record' not in record or
            any(not gate.verify_hvt_sensitivity_provenance(v, digest=digest)
                for k, v in pairs if k == 'sensitivity_record')):
        return 'HVT LVF requires consistent HVT sensitivity records'
    delta = record['metrics'].get('arrival_delta_ps')
    if not _number(delta) or delta <= gate.POCV_MIN_DELTA_PS:
        return 'HVT LVF requires a B3 arrival delta above the minimum'
    if not any(control['control_id'] == 'all_zero_sigma_table'
               and control['expected'] == control['observed'] == 'FAIL' and control['passed'] is True
               for control in record['negative_controls']):
        return 'HVT LVF requires a passing all-zero sigma negative control'
    return None


def replay(roots, *, allow_hvt_lvf=False):
    known = parse_strict_json(CAPABILITIES.read_bytes(), 'capabilities')
    count, cases, limits, failures, formulas = Counter(), {}, set(), [], set()
    def refuse(kind, message):
        count[kind] += 1
        failures.append(message[:300])

    def accept(raw, label):
        record = parse_strict_json(raw, 'receipt')
        try:
            validate_receipt(record, known)
        except ValueError:
            # A malformed digital receipt can still identify itself as HVT LVF.
            if (allow_hvt_lvf and isinstance(record, dict) and record.get('domain') == 'digital'
                    and all(variation_and_hvt(list(fields(record))))):
                count['hvt_lvf'] += 1
                count['hvt_lvf_quarantined'] += 1
            raise
        inexact = inexact_numbers(raw)
        if record['domain'] != 'digital':  # evidence from another domain is neither counted nor merged
            raise ValueError('domain is not digital')
        seen,digest = cases.setdefault(record['case_id'], set()), body_digest(raw.hex() if inexact else record)
        if digest in seen:
            count['duplicate_copy'] += 1
            return
        seen.add(digest)
        count[record['verdict']] += 1
        limits.update(record['limit_ids'])
        signed = record.get('sha256')
        if not (type(signed) is str and re.fullmatch('[0-9a-f]{64}', signed)):
            signed = None
            refuse('unsigned', f'{label}: no 64-hex sha256 of the body')
        if inexact or signed and signed != body_digest({k: v for k, v in record.items() if k != 'sha256'}):
            refuse('tampered', f'{label}: sha256 does not match the body')
        pairs = list(fields(record))
        formulas.update(str(value) for key, value in pairs if key == 'mc_formula_id' and value is not None)
        formula, (variation, hvt) = record.get('mc_formula_id'), variation_and_hvt(pairs)
        if variation:
            count['hvt_lvf'] += hvt
            at_tt = TT_FIELDS.keys() & record.keys() and all(v == TT_FIELDS[k] for k, v in pairs if k in TT_FIELDS)
            fault = ('release 5.5 allows no HVT LVF receipt' if hvt and not allow_hvt_lvf else
                     'HVT LVF is not stated at the TT corner' if hvt and not at_tt else
                     'HVT LVF requires a passing B1-B3 gate' if hvt and (
                         record.get('b1b3_gate_verdict') != 'PASS'
                         or any(v != 'PASS' for k, v in pairs if k == 'b1b3_gate_verdict')) else
                     'HVT LVF requires HVT-native sensitivity' if hvt and (
                         record.get('sensitivity_vt_family') != 'hvt'
                         or any(v != 'hvt' for k, v in pairs if k == 'sensitivity_vt_family')) else
                     'variation receipt names no mc_formula_id'
                     if allow_hvt_lvf and (type(formula) is not str or not formula.strip()) else None)
            if hvt and allow_hvt_lvf and not fault:
                fault = _hvt_evidence_fault(record, pairs)
            if fault:
                refuse('hvt_lvf_quarantined', f'{label}: {fault}')
        retained = record['metrics'].get('waveform_bytes_retained')
        if type(retained) is not int or retained != 0:
            refuse('waveform_violation', f'{label}: waveform_bytes_retained is not 0')
        count['simulator_declared'] += 'simulator' in record
        if record.get('simulator', SIMULATOR) != SIMULATOR:
            refuse('invalid', f'{label}: simulator is not {SIMULATOR}')

    for index, text in enumerate(roots):
        try:
            root = checked_path(text)
            os.listdir(root)  # refuses a root that is not a directory; fwalk would yield nothing
            for base, dirs, files, fd in os.fwalk(root, onerror=lambda e: refuse('invalid', f'root{index}: {e}')):
                dirs.sort()
                for name in sorted(dirs + files):
                    label = f'root{index}:{os.path.relpath(os.path.join(base, name), root)}'
                    try:
                        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                        if stat.S_ISDIR(mode):
                            continue
                        if not stat.S_ISREG(mode):
                            raise ValueError('symbolic link or special file')
                        if not name.lower().endswith(('.json', '.json.gz')):
                            count['ignored_file'] += 1
                            continue
                        accept(read_bounded(name, fd), label)
                    except (ArithmeticError, OSError, EOFError, ValueError, zlib.error) as error:
                        refuse('invalid', f'{label}: {error}')
        except (OSError, ValueError, RecursionError) as error:
            refuse('invalid', f'root{index}: unreadable or unsafe receipts directory ({type(error).__name__})')

    if len(formulas) > 1:  # under either policy, whatever the threshold flavour
        refuse('hvt_lvf_quarantined', f'batch mixes mc_formula_id values {", ".join(sorted(formulas))}')
    total = sum(map(len, cases.values()))
    conflicts = sorted(case for case, digests in cases.items() if len(digests) > 1)
    failures += [f'{case}: conflicting records under one case_id'[:300] for case in conflicts]
    zeroes = dict(zero_waveforms=count['waveform_violation'], body_sha256_integrity=count['tampered'],
                  zero_conflicting_duplicates=len(conflicts), every_input_accepted=count['invalid'],
                  every_input_signed=count['unsigned'], zero_quarantined_hvt_lvf=count['hvt_lvf_quarantined'])
    controls = [dict(control_id=name, expected=f'more than 0 {what}', observed=found, passed=found > 0)
                for name, what, found in (('nonzero_evidence', 'receipts', total),
                                          ('nonzero_pass_evidence', 'PASS receipts', count['PASS']))]
    controls += [dict(control_id=name, expected=0, observed=found, passed=not found) for name, found in zeroes.items()]
    levers = [f'resolve:{c["control_id"]}' for c in controls if not c['passed']]
    levers += ['resolve:failed_receipts'] * bool(count['FAIL'])
    verdict = 'FAIL' if levers else 'PASS'
    evidence = body_digest(sorted((case, sorted(digests)) for case, digests in cases.items()))
    kinds = (*VERDICTS, 'tampered', 'invalid', 'duplicate_copy', 'unsigned', 'waveform_violation',
             'simulator_declared', 'ignored_file', 'hvt_lvf', 'hvt_lvf_quarantined')
    metrics = dict({f'{kind.lower()}_count': count[kind] for kind in kinds}, total_receipts=total,
                   unique_case_ids=len(cases), conflicting_case_count=len(conflicts), waveform_bytes_retained=0,
                   allow_hvt_lvf=int(allow_hvt_lvf))
    summary = dict(
        schema_version=1, case_id=f'harvest-replay:{evidence[:16]}', domain='digital', verdict=verdict,
        summary=f'{verdict}: replayed {total} distinct harvested receipts without simulation', metrics=metrics,
        limit_ids=sorted(limits), levers=levers, indistinguishable_candidates=[], next_best_probe=None,
        consumer_gate=GATE, negative_controls=controls, evidence_set_sha256=evidence, failures=sorted(failures)[:50])
    summary['sha256'] = body_digest(summary)
    return validate_receipt(summary, known)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument('--receipts-dir', action='append', required=True)
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    try:
        out = checked_path(args.out, allow_missing=True)
        if any(out == root or root in out.parents or out in root.parents  # then by inode, for other spellings
               or any(part.exists() and root.exists() and part.samefile(root) for part in (out, *out.parents))
               for text in args.receipts_dir for root in map(Path, (os.path.abspath(text), os.path.realpath(text)))):
            raise ValueError('--out overlaps a receipts directory or file')
        out.parent.mkdir(mode=0o700, exist_ok=True)
        if stat.S_IMODE(out.parent.stat().st_mode) != 0o700:
            raise ValueError('the parent directory of --out does not have mode 0700')
        summary = replay(args.receipts_dir)
        atomic_write_file(out, canonical_json(summary))
    except (OSError, ValueError) as error:
        print(f'harvest replay refused: {error!r}', file=sys.stderr)
        return 2
    print(f'harvest replay {summary["summary"]}', file=sys.stderr)
    return 0 if summary['verdict'] == 'PASS' else 1
