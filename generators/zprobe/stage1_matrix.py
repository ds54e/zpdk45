# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score six probe receipts without carrying their contents into the scorecard."""
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import stat

from generators.zprobe.schema import validate_receipt
from tools.strict_io import _open_directory, canonical_json, parse_strict_json, safe_path

PROBES = ('match-audit', 'sta-audit', 'lut-size', 'ms-check', 'view-audit', 'pex-audit')
PROBE_NAMES = {probe: probe for probe in PROBES} | {'sta-card': 'sta-audit'}
PROBE_NAME = re.compile(r'\b(' + '|'.join(PROBE_NAMES) + r')\b')
SYNTHETIC, SCORECARD_CASE, SCORECARD_GATE = 'stage1_synthetic', 'zprobe-6probe-scorecard-', 'v60-zprobe-stage1-six-probe-matrix'
PRIVATE_PATH = re.compile(
    r"(?:(?<![\w./-])|(?<=file://))/(?:"
    r"""(?:home|users)/[^/\s<>"'\x60\\]+(?:/|(?<!\.)(?=\.*(?:[\s<>"'\x60]|$)))|"""
    r"""root(?:/|(?=\.*(?:[\s<>"'\x60,;:!?)\]}]|$))))"""
    r'|(?<!\w)[a-z]:(?:\\{1,2}|/)users(?:\\{1,2}|/)'
    r'|(?<![\w.-])zone-b[\\/]|[\\/]zone-b(?![\w.-])', re.IGNORECASE)
# Preserve the original Sky130 and SG13G2 matches even after a word character.
SPICE_DECK = re.compile(r'(?<!\w)\.(?:model|subckt)\s+\S+'
                        r'|\.(?:model|subckt)\s+(?:sky130|sg13g2)\w*', re.IGNORECASE)
FORBIDDEN_CLAIM = re.compile(
    r'(?:silicon[\s_-]+proven|yield[\s_-]+guarantee|lifetime[\s_-]+guarantee|'
    r'signoff[\s_-]+accuracy[\s_-]+100%|issue[\s_-]+#)', re.IGNORECASE)
PORTING_CLAIM = re.compile(r'real[\s_-]+pdk[\s_-]+ported', re.IGNORECASE)
NON_MEASUREMENT = re.compile(
    rf'\b(?:replay|defaults|self[-\s]+(?:check|calibrate)|fixture|scorecard|built-in-views|collected-receipts|{SCORECARD_GATE})\b')

def scan_cleanroom_hygiene(record, *, stage=SYNTHETIC):
    """Count strings, including keys, with prohibited paths, deck fragments or claims."""
    if type(stage) is not str or stage not in {SYNTHETIC, 'stage2_external'}:
        raise ValueError('Unknown scorecard stage')
    violations = 0
    pending = [record]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend([*value, *value.values()])
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
        elif isinstance(value, str) and (
            PRIVATE_PATH.search(value) or FORBIDDEN_CLAIM.search(value)
            or SPICE_DECK.search(re.sub(r'\r?\n(?:[ \t]*\*[^\r\n]*\r?\n)*[ \t]*\+', ' ', value))
            or (stage == SYNTHETIC and PORTING_CLAIM.search(value))
        ):
            violations += 1
    return violations

def _read_receipt(path):
    path = Path(path)
    if '..' in path.parts:
        raise ValueError('Parent components are not allowed in receipt paths')
    path = safe_path(path)
    with _open_directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('Receipt path must name a regular file')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return parse_strict_json(stream.read(), 'probe receipt')
        finally:
            os.close(fd)

def score_dialect_matrix(dialect_id, probe_receipts, *, stage=SYNTHETIC, expected_input_sha256=None):
    """Score receipts bound to one dialect and input digest, pinned by the caller for external evidence."""
    if type(dialect_id) is not str or not dialect_id.strip():
        raise ValueError('dialect_id must be a nonempty string')
    if scan_cleanroom_hygiene((dialect_id, stage), stage=stage):
        raise ValueError('dialect_id or stage violates clean-room hygiene')
    external = stage == 'stage2_external'
    if external and (type(expected_input_sha256) is not str or not re.fullmatch(r'[0-9a-f]{64}', expected_input_sha256)):
        raise ValueError('stage2_external requires a 64-hex expected_input_sha256')
    if set(probe_receipts).difference(PROBES):
        raise ValueError('Unknown probe name in scorecard inputs')
    verdicts, digests, bindings, violations = {}, {}, {}, 0
    for probe, receipt in probe_receipts.items():
        if isinstance(receipt, (str, os.PathLike)):
            receipt = _read_receipt(receipt)
        metrics = receipt.get('metrics') if type(receipt) is dict else None
        retained = metrics.get('waveform_bytes_retained') if type(metrics) is dict else None
        # Validate metric keys with schema-compatible values, then score the original evidence.
        validate_receipt(dict(receipt, metrics={
            key: 0 if type(value) is bool and (external or key == 'waveform_bytes_retained')
            or external and key != 'waveform_bytes_retained' and type(value) in (str, type(None))
            else value for key, value in metrics.items()}) if type(metrics) is dict else receipt)
        encoded = canonical_json({key: value for key, value in receipt.items() if key != 'sha256'})
        digests[probe] = digest = hashlib.sha256(encoded[:-1]).hexdigest()
        violations += scan_cleanroom_hygiene(receipt, stage=stage)
        seal = receipt.get('sha256', digest)
        shas = [receipt[key] for key in ('input_sha256', 'dialect_sha256', 'bundle_sha256') if key in receipt]
        binding = shas[0] if shas else None
        case, gate = (receipt[key].lower().replace('_', '-') for key in ('case_id', 'consumer_gate'))
        evidence_mode = receipt.get('evidence_mode')
        if ((probe, case, gate) == ('lut-size', 'zprobe-lut-size', 'ngspice-44.2 replay of the sized circuit')
            or ((gate, receipt['verdict']) == ('v5.5 zprobe installed replay', 'UNSUPPORTED')
                and case in ('zprobe-lut-size-unsupported', 'zprobe-ms-check-unsupported'))):
            gate = ''
        native = {PROBE_NAMES[name] for field in (case, gate) for name in PROBE_NAME.findall(field)}
        native.update(('ms-check',) if gate == 'predictive f0 coupling' else ())
        intact = (
            (seal == digest or seal == hashlib.sha256(encoded).hexdigest()) and type(retained) is int and retained == 0
            and receipt.get('producer') == probe and receipt.get('probe_id', probe) == probe and receipt.get('mode') == 'measurement'
            and native == {probe} and (probe != 'view-audit' or 'view-audit' in PROBE_NAME.findall(case))
            and not (NON_MEASUREMENT.search(case) or NON_MEASUREMENT.search(gate) or re.search(r'\bcalibration(?=:|$)', case))
            and not receipt.keys() & {'probe_verdicts', 'probe_sha256', 'probe_input_sha256'}
            and not (isinstance(evidence_mode, str) and NON_MEASUREMENT.search(evidence_mode.lower().replace('_', '-')))
            and (probe == 'sta-audit' or evidence_mode not in ('supplied-paths', 'measured-comparison', 'sta_card'))
            and not any(receipt.get(flag) for flag in ('self_check', 'self_calibrate', 'fixture', 'synthetic_fixture'))
            and receipt.get('reference_source') != 'synthetic-fixture' and receipt.get('dialect_id') == dialect_id
            and type(binding) is str and re.fullmatch(r'[0-9a-f]{64}', binding) and all(sha == binding for sha in shas)
            and (expected_input_sha256 is None or binding == expected_input_sha256)
            and (not external or any(key != 'waveform_bytes_retained' and (type(value) in (int, float, bool)
                                     or type(value) is str and value.strip()) for key, value in metrics.items()))
        )
        if intact:
            bindings[probe] = binding
        verdicts[probe] = receipt['verdict'] if intact else 'FAIL'
    # Compare canonical bodies so either seal convention identifies the same evidence.
    digest_counts = Counter(digests.values())
    reject_all = len(set(bindings.values())) > 1
    for probe, digest in digests.items():
        if reject_all or digest_counts[digest] > 1:
            verdicts[probe] = 'FAIL'
            bindings.pop(probe, None)
    counts = Counter(verdicts.values())
    if len(verdicts) != len(PROBES) or counts['FAIL'] or violations:
        verdict, levers = 'FAIL', ['Review missing or failed probes and clean-room hygiene.']
    elif counts['UNSUPPORTED']:
        verdict, levers = 'UNSUPPORTED', ['Supply evidence for unsupported probes.']
    elif counts['INCONCLUSIVE']:
        verdict, levers = 'INCONCLUSIVE', ['Resolve inconclusive probe results.']
    else:
        verdict, levers = 'PASS', []
    body = dict(
        schema_version=1, domain='digital', case_id=SCORECARD_CASE + dialect_id, consumer_gate=SCORECARD_GATE,
        verdict=verdict, summary=f'Six-probe scorecard: {verdict}.', levers=levers,
        limit_ids=['limit.parasitic-extraction', 'limit.liberty-characterization'],
        metrics=dict(waveform_bytes_retained=0, probes_expected=len(PROBES), probes_present=len(verdicts),
                     probes_passed=counts['PASS'], probes_failed=counts['FAIL'], probes_unsupported=counts['UNSUPPORTED'],
                     probes_inconclusive=counts['INCONCLUSIVE'], hygiene_violations=violations),
        stage=stage, dialect_id=dialect_id, probe_verdicts=verdicts, probe_sha256=digests, probe_input_sha256=bindings,
        indistinguishable_candidates=[], next_best_probe=None, negative_controls=[],
    )
    if verdict == 'INCONCLUSIVE':
        candidates = ['probe requirement met', 'probe requirement unmet']
        probe = next(name for name in PROBES if verdicts[name] == 'INCONCLUSIVE')
        body.update(indistinguishable_candidates=candidates, next_best_probe=dict(
            probe_id=probe, measurement='Repeat the inconclusive probe with discriminating evidence.',
            discriminates=candidates))
    return validate_receipt(dict(body, sha256=hashlib.sha256(canonical_json(body)[:-1]).hexdigest()))
