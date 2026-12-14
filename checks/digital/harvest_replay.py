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

from checks.evidence_schema import CAPABILITIES, VERDICTS, validate_receipt
from tools.strict_io import atomic_write_file, canonical_json, parse_strict_json, safe_path

GATE, SIMULATOR, MAX_BYTES = 'v55-digital-harvest-replay', 'ngspice-44.2', 32 << 20
TT_FIELDS = dict(corner='tt', pvt_corner='tt_1p00V_27C')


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
    names = ' '.join(str(v) for k, v in pairs if k in ('case_id', 'cell', 'vt_family', 'vt_flavor'))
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


def replay(roots, *, allow_hvt_lvf=False):
    known = parse_strict_json(CAPABILITIES.read_bytes(), 'capabilities')
    count, cases, limits, failures, formulas = Counter(), {}, set(), [], set()
    def refuse(kind, message):
        count[kind] += 1
        failures.append(message[:300])

    def accept(raw, label):
        record, inexact = validate_receipt(parse_strict_json(raw, 'receipt'), known), inexact_numbers(raw)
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
                     'variation receipt names no mc_formula_id'
                     if allow_hvt_lvf and (type(formula) is not str or not formula.strip()) else None)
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
