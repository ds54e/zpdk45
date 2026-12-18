# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the six-probe verdicts, seals, and clean-room boundary."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.digital.harvest_replay import body_digest, replay
from generators.zprobe import lut_size, sta_audit, stage1_matrix as matrix
from tools.strict_io import canonical_json
PROBE, STA, VIEW = 'pex-audit', 'sta-audit', 'view-audit'
INPUT_SHA = sha256(b'alien input bundle').hexdigest()
def receipts(dialect='alien', input_sha=INPUT_SHA, **measurements):
    return {probe: dict(schema_version=1, domain='digital', case_id=probe.replace('-', '_'), verdict='PASS',
                        summary='Synthetic dialect evidence.', metrics=dict(waveform_bytes_retained=0, **measurements), limit_ids=[], levers=[],
                        indistinguishable_candidates=[], next_best_probe=None, dialect_id=dialect, input_sha256=input_sha,
                        consumer_gate='synthetic-probes', negative_controls=[], producer=probe, mode='measurement') for probe in matrix.PROBES}
class MatrixTests(unittest.TestCase):
    def test_complete_and_canonical(self):
        inputs = {probe: dict(body, sha256=body_digest(body)) for probe, body in receipts().items()}
        score = matrix.score_dialect_matrix('alien', inputs, expected_input_sha256=INPUT_SHA)
        self.assertEqual((score['verdict'], score['probe_sha256']), ('PASS', {p: r['sha256'] for p, r in inputs.items()}))
        self.assertEqual(score['probe_input_sha256'], dict.fromkeys(matrix.PROBES, INPUT_SHA))
        self.assertEqual(score['probe_verdicts'], dict.fromkeys(matrix.PROBES, 'PASS'))
        self.assertEqual(score['metrics'], dict(waveform_bytes_retained=0, probes_expected=6, probes_present=6,
                         probes_passed=6, probes_failed=0, probes_unsupported=0, probes_inconclusive=0, hygiene_violations=0))
        self.assertEqual(score.pop('sha256'), body_digest(score))
    def test_input_binding(self):
        base = receipts()
        unbound = {probe: {k: v for k, v in body.items() if k != 'input_sha256'} for probe, body in base.items()}
        conflicting = base | {PROBE: dict(base[PROBE], input_sha256='f' * 64)}
        for inputs, pin in ((unbound, None), (conflicting, None), (base, 'f' * 64)):
            score = matrix.score_dialect_matrix('alien', inputs, expected_input_sha256=pin)
            self.assertEqual((score['verdict'], score['probe_input_sha256']), ('FAIL', {}))
    def test_missing_and_nonpassing_probes(self):
        partial = receipts()
        receipt = partial.pop(PROBE)
        self.assertEqual(matrix.score_dialect_matrix('alien', partial)['verdict'], 'FAIL')
        for verdict in ('FAIL', 'UNSUPPORTED', 'INCONCLUSIVE'):
            receipt.update(verdict=verdict, levers=['Collect evidence.'], indistinguishable_candidates=['a', 'b'],
                           next_best_probe=dict(probe_id=PROBE, measurement='Repeat.', discriminates=['a', 'b']))
            self.assertEqual(matrix.score_dialect_matrix('alien', partial | {PROBE: receipt})['verdict'], verdict)
    def test_nested_hygiene_and_stage(self):
        inputs = receipts()
        for leak in ('/'.join(('', 'home', 'alice', 'zone-b', 'deck')), '/'.join(('', 'root', 'pdk')),
                     '/'.join(('', 'root')), '/'.join(('', 'Users', 'fixture', 'pdk')), '\\'.join(('C:', 'Users', 'fixture', 'deck')),
                     'zone-b/deck', '.lib /opt/zone-b', '.MODEL\tSKY130', '.model\n+ sky130_nfet', '.model\n  + sky130_nfet',
                     '.model\n* comment\n+ sky130_nfet', '.subckt sky130_inv', '.model sg13g2_nfet', '.subckt\r\n+ sg13g2_inv',
                     'SILICON-PROVEN', 'silicon  proven', 'yield_guarantee', 'lifetime--guarantee', 'signoff_accuracy  100%', 'issue #', 'Real_PDK-Ported'):
            inputs[PROBE]['evidence'] = [{'notes': [leak, 'synthetic evidence']}]
            score = matrix.score_dialect_matrix('alien', inputs)
            self.assertEqual((score['verdict'], score['metrics']['hygiene_violations']), ('FAIL', 1), leak)
            self.assertNotIn(leak.encode(), canonical_json(score))
        external = receipts('/rootless', sample_count=1)
        external[PROBE]['evidence'] = inputs[PROBE]['evidence']
        self.assertEqual(matrix.score_dialect_matrix('/rootless', external, stage='stage2_external',
                                                     expected_input_sha256=INPUT_SHA)['verdict'], 'PASS')
    def test_external_evidence_needs_a_pin_and_measurements(self):
        def score(inputs, **pin):
            return matrix.score_dialect_matrix('alien', inputs, stage='stage2_external', **pin)
        for pin in ({}, *({'expected_input_sha256': x} for x in (None, '', 'bad', INPUT_SHA.upper(), 123, True))):
            self.assertRaisesRegex(ValueError, 'stage2_external requires a 64-hex expected_input_sha256', score, receipts(), **pin)
        measured = receipts(sample_count=1)
        cases = [(receipts(**metrics), set(matrix.PROBES)) for metrics in ({}, {'sample_count': None}, {'sample_count': '  '})]
        for value, fails in ((1, False), (False, False), ('measured', False), ('', True), (None, True), ('  ', True), ({'lower': 0, 'upper': 1}, True)):
            cases.append((measured | {PROBE: receipts(sample_count=value)[PROBE]}, {PROBE} if fails else set()))
        for inputs, failed in cases:
            result = score(inputs, expected_input_sha256=INPUT_SHA)
            self.assertEqual(result['verdict'], 'FAIL' if failed else 'PASS')
            self.assertEqual(result['probe_verdicts'], dict.fromkeys(inputs, 'PASS') | dict.fromkeys(failed, 'FAIL'))
        self.assertEqual(score(measured, expected_input_sha256='0' * 64)['verdict'], 'FAIL')
    def test_dictionary_keys_and_unknown_stage(self):
        claim, path = 'yield guarantee', '/'.join(('', 'home', 'alice', 'deck'))
        inputs = receipts()
        score = matrix.score_dialect_matrix('alien', inputs | {PROBE: inputs[PROBE] | {claim: 1, 'input_sha256': {path: '0' * 64}}})
        self.assertEqual((score['verdict'], score['metrics']['hygiene_violations']), ('FAIL', 2))
        self.assertEqual([leak for leak in (claim, path) if leak.encode() in canonical_json(score)], [])
        self.assertRaisesRegex(ValueError, 'stage', matrix.scan_cleanroom_hygiene, {}, stage='typo')
        self.assertRaisesRegex(ValueError, 'stage', matrix.score_dialect_matrix, 'alien', receipts(), stage='typo')
    def test_duplicate_receipts(self):
        inputs = receipts()
        timing = inputs[STA] | sta_audit.receipt('timing-controls', 'PASS', 'Timing controls passed.', inputs[STA]['metrics'])
        mixed = dict(inputs['ms-check'], domain='mixed_signal', case_id='mixed-audit', consumer_gate='predictive F0 coupling')
        for native in (timing, mixed):
            compact, full = body_digest(native), sha256(canonical_json(native)).hexdigest()
            inputs[native['producer']] = dict(native, sha256=compact)
            relabelled_seal = sha256(canonical_json(dict(native, producer=PROBE))[:-1]).hexdigest()
            for extra in ({}, {'sha256': compact}, {'sha256': full}, dict(producer=PROBE, sha256=relabelled_seal)):
                score = matrix.score_dialect_matrix('alien', inputs | {PROBE: native | extra}, expected_input_sha256=INPUT_SHA)
                self.assertEqual((score['verdict'], score['probe_verdicts'][PROBE]), ('FAIL', 'FAIL'), extra)
                self.assertEqual(score['metrics']['probes_failed'], 1 if 'producer' in extra else 2)
    def test_newline_sealed_sizing_receipt(self):
        receipt = lut_size.zprobe_card({}, None, request={'quantity': 'flicker_noise'})
        self.assertEqual((receipt['verdict'], receipt.pop('sha256')), ('UNSUPPORTED', sha256(canonical_json(receipt)).hexdigest()))
        native = dict(receipt, producer='lut-size', mode='measurement', dialect_id='alien', bundle_sha256=INPUT_SHA,
                      metrics={'waveform_bytes_retained': 0})
        refusals = [dict(native, producer=probe, domain=domain, case_id=f'zprobe-{probe}-unsupported',
                         consumer_gate='v5.5 zprobe installed replay') for probe, domain in (('lut-size', 'analog'), ('ms-check', 'mixed_signal'))]
        for body in (native, dict(native, verdict='PASS'), *refusals):
            probe, verdict = body['producer'], body['verdict']
            sealed = dict(body, sha256=sha256(canonical_json(body)).hexdigest())
            score = matrix.score_dialect_matrix('alien', receipts() | {probe: sealed}, expected_input_sha256=INPUT_SHA)
            self.assertEqual((score['verdict'], score['probe_verdicts'][probe], score['probe_input_sha256'].get(probe)), (verdict, verdict, INPUT_SHA))
    def test_rejects_wrong_producer_mode_dialect_and_waveforms(self):
        inputs = receipts()
        calibration = sta_audit.receipt(f'{STA}-self-calibrate', 'PASS', 'OpenSTA fixture', inputs[STA]['metrics'])
        pex_damage = (dict(consumer_gate='ngspice-44.2 replay of the sized circuit'),
                      dict(sha256='0' * 64), dict(producer='match-audit'), dict(reference_source='synthetic-fixture'), dict(dialect_id='other'),
                      dict(input_sha256='F' * 64), dict(bundle_sha256='f' * 64), dict(self_check=True), dict(metrics={}),
                      *(dict(case_id=case) for case in ('not-pex-audited', 'pex-audit:match_audit', 'zprobe-pex-audit-self-check')),
                      *(dict(consumer_gate=gate) for gate in ('v50-digital-sta-card', 'fixture', 'v55-digital-harvest-replay')),
                      *(dict(mode=mode) for mode in (None, 'self_check', 'self_calibrate', 'fixture', 'synthetic_fixture')),
                      *(dict(metrics={'waveform_bytes_retained': value}) for value in (False, 0.0, 1)))
        fixtures = [(STA, calibration), (STA, dict(calibration, case_id=f'{STA}-self-calibrate:chain3')),
                    ('lut-size', dict(case_id='zprobe-lut-size-ota-replay', consumer_gate='v5.5 zprobe installed replay'))]
        for mode in ('built-in-views', 'collected-receipts', 'replay', 'defaults'):
            fixtures.extend([(VIEW, dict(case_id=f'view-audit-{mode}')), (VIEW, dict(evidence_mode=mode))])
        for probe, damage in [(PROBE, item) for item in pex_damage] + fixtures:
            receipt = inputs[probe] | damage
            receipt.setdefault('sha256', sha256(canonical_json(receipt)[:-1]).hexdigest())
            score = matrix.score_dialect_matrix('alien', inputs | {probe: receipt}, expected_input_sha256=INPUT_SHA)
            self.assertEqual((score['verdict'], score['probe_verdicts'][probe], probe in score['probe_input_sha256']), ('FAIL', 'FAIL', False))
    def test_native_timing_card_and_aggregate_evidence(self):
        from checks.digital import sta_card, zvariant_card
        from tests.test_zvariant_card import batch, grid
        native = sta_card.sta_card(paths=sta_card.fixture_paths())['receipts']['fracn']
        prior = matrix.score_dialect_matrix('alien', receipts(input_sha='f' * 64))
        ledger, probes = batch(), set(matrix.PROBES)
        seed = ledger['seeds'][0]
        cases = [((STA,), native, set()), ((PROBE,), native, {PROBE}), (matrix.PROBES, native, probes - {STA}),
                 ((VIEW,), grid._source_record(seed, ledger, seed['beol_rows'], seed['cell_rows']), {VIEW}),
                 ((VIEW,), dict(case_id='view-audit-supplied-views', consumer_gate='v60-view-audit-36defects'), set())]
        work, harvested = self.enterContext(TemporaryDirectory()), receipts()[STA]
        Path(work, 'sta.json').write_bytes(canonical_json(dict(harvested, sha256=body_digest(harvested))))
        for summary in (prior, replay([work]), zvariant_card.zvariant_card(), sta_card.sta_card()['receipts']['fracn']):
            self.assertEqual(summary['verdict'], 'PASS')
            cases.extend((slots, summary, set(slots)) for slots in ((PROBE,), matrix.PROBES))
        markers = ('case_id', 'consumer_gate', 'probe_verdicts', 'probe_sha256', 'probe_input_sha256')
        for slots, evidence, failed in cases + [((PROBE,), {key: prior[key]}, {PROBE}) for key in markers]:
            inputs, evidence_body = receipts(), {key: value for key, value in evidence.items() if key != 'sha256'}
            for probe in slots:
                body = inputs[probe] | evidence_body
                inputs[probe] = dict(body, sha256=body_digest(body))
            score = matrix.score_dialect_matrix('alien', inputs, expected_input_sha256=INPUT_SHA)
            self.assertEqual(score['verdict'], 'FAIL' if failed else 'PASS', (slots, evidence.get('case_id')))
            self.assertEqual(score['probe_verdicts'], {probe: 'FAIL' if probe in failed else 'PASS' for probe in inputs})
            self.assertEqual(score['probe_input_sha256'], dict.fromkeys(probes - failed, INPUT_SHA))
    def test_paths(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        path, link = work / 'receipt.json', work / 'link.json'
        path.write_bytes(canonical_json(receipts()[PROBE]))
        link.symlink_to(path)
        self.assertEqual(matrix.score_dialect_matrix('alien', receipts() | {PROBE: path})['verdict'], 'PASS')
        for unsafe in (work, link, work / '..' / work.name / path.name):
            self.assertRaises(ValueError, matrix.score_dialect_matrix, 'alien', receipts() | {PROBE: unsafe})
    def test_no_checks_imports(self):
        from tests.test_zprobe_lut_size import checks_imports, isolated
        self.assertEqual(checks_imports('stage1_matrix'), [])
        self.assertEqual(isolated("from generators.zprobe.stage1_matrix import score_dialect_matrix\n"
                                  "print(json.dumps(score_dialect_matrix('alien', data)['verdict']))", receipts()), 'PASS')

    def test_external_spice_deck_fragments(self):
        fragments = (
            '.model gf180mcu_fd_pr__nfet_03v3 nmos', '.subckt gf180mcu_inv a y vdd vss',
            '.model\n+ custom_ext_nfet', '.subckt\r\n* cmt\r\n+ foo_cell',
            'evidence .MODEL ext_nmos level=54', 'evidence;.SUBCKT _vendor.inv$-1 a y',
            '(.model sky130_nfet nmos)', '[.subckt sg13g2_inv a]', 'x:.model sky130_x',
            'x.model sky130_x', 'x.subckt sg13g2_inv',
            '.model 123_ext nmos', '.subckt\t/bar', '.model\t$ext',
            '.model\n+ 123_ext nmos', '.subckt\r\n* comment\r\n+ /bar a b',
        )
        for stage in (matrix.SYNTHETIC, 'stage2_external'):
            for fragment in fragments:
                with self.subTest(stage=stage, fragment=fragment):
                    inputs = receipts(sample_count=1)
                    inputs[PROBE]['evidence'] = [{'notes': [fragment]}]
                    inputs[PROBE]['sha256'] = body_digest(inputs[PROBE])
                    score = matrix.score_dialect_matrix('alien', inputs, stage=stage, expected_input_sha256=INPUT_SHA)
                    self.assertEqual((score['verdict'], score['metrics']['hygiene_violations']), ('FAIL', 1))
                    self.assertNotIn(canonical_json(fragment).rstrip(), canonical_json(score))
        self.assertEqual(matrix.scan_cleanroom_hygiene({'filename': 'inverter.model backup',
                                                       'summary': 'Model and subcircuit validation passed.'}), 0)
