# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tool-free controls for mixed-signal attribution and publication."""
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from checks.evidence_schema import FIELDS, validate_receipt
from checks.mixed import counterfactual_f0 as f0, zprobe_ms_check as zprobe
from checks.mixed.ownership_ledger import LedgerError, ParasiticOwnershipLedger
from tests.test_budget_and_evidence_schema import receipt
from tools.strict_io import canonical_json


def sample(corner, paths):
    masks = {mask: sum(v for bit, v in zip(mask, paths, strict=True) if bit == '1')/1024 for mask in f0.MASKS}
    return dict(schema_version=1, corner=corner, mask_order=f0.PATHWAYS, runs={'active': {'masks': masks}})


class ZProbeTests(unittest.TestCase):
    def setUp(self):
        rows = []
        for corner, fault in product(f0.CORNERS, range(20)):
            paths = ((3, 0, 0), (4, 0, 0), (0, 4, 0))[fault] if fault < 3 else (0, 0, 10 + fault)
            rows.append(dict(fault_id=str(fault), corner=corner, samples=[sample(corner, paths)]))
        control = dict(control_id='broken_mask_diagonal_invariance', expected='FAIL', observed='FAIL', passed=True)
        self.matrix = dict(schema_version=1, rows=rows, negative_controls=[control])
        ledger = ParasiticOwnershipLedger()
        edge = ('a'*64, ('victim', '0'), 'capacitance', 1e-15)
        self.case = dict(case_id='mixed-audit', corner='tt', limit_v=3/1024, ledger=ledger, extracted_edges=[edge],
                         parasitic_block=ledger.add('Ccoupling', edge), disturbance_v=dict(lower=3/1024, upper=3/1024),
                         substrate=receipt(case_id='dnwell_substrate_erc', domain='mixed', limit_ids=[],
                                           findings=[], levers=['Inspect wells.']),
                         sar_write=receipt(case_id='sar-write', domain='mixed_signal', limit_ids=[]))
        self.case['sar_write']['sha256'] = zprobe._digest(self.case['sar_write'])

    def calibration(self):
        return canonical_json(dict(self.matrix, sha256=zprobe._digest(self.matrix)))

    def replace_samples(self, fault, *paths):
        corner = self.case['corner']
        row = next(row for row in self.matrix['rows'] if row['fault_id'] == str(fault) and row['corner'] == corner)
        row['samples'] = [sample(corner, terms) for terms in paths]

    def observe(self, lower, upper, **changes):
        return zprobe.check(self.calibration(), **(self.case | changes |
                           {'disturbance_v': dict(lower=lower/1024, upper=upper/1024)}))

    def test_strict_verdicts(self):
        for verdict, case in (('PASS', {}), ('FAIL', {'limit_v': 1/1024}), ('UNSUPPORTED', {'disturbance_v': None}),
                              ('INCONCLUSIVE', {'disturbance_v': dict(lower=4/1024, upper=4/1024)})):
            with self.subTest(verdict=verdict):
                result = zprobe.check(self.calibration(), **(self.case | case))
                self.assertEqual((result['verdict'], result.keys()), (verdict, set(FIELDS)))
                self.assertIs(validate_receipt(result), result)
                self.assertEqual(result['limit_ids'], ['limit.mixed-signal-top-assembly', 'limit.parasitic-extraction'])
                if verdict == 'INCONCLUSIVE':
                    self.assertEqual(result['indistinguishable_candidates'], ['P', 'S'])
                    self.assertEqual(result['next_best_probe']['discriminates'], ['P', 'S'])

    def test_quiet_observations_pass_without_a_probe(self):
        for contribution in (0., 1e-7):
            with self.subTest(contribution=contribution):
                self.replace_samples(0, (1024*contribution, 1024*contribution, 0.))
                observation = 1024*(2*contribution)
                result = self.observe(observation, observation, limit_v=5e-3)
                self.assertEqual(result['verdict'], 'PASS')
                self.assertEqual(result['indistinguishable_candidates'], [])
                self.assertIsNone(result['next_best_probe'])
                self.assertEqual(result['levers'], [])
                self.assertIs(validate_receipt(result), result)

    def test_three_way_ambiguity_limits_the_single_drive_probe_to_one_pair(self):
        self.replace_samples(3, (0, 0, 4))
        result = self.observe(4, 4)
        self.assertEqual(result['verdict'], 'INCONCLUSIVE')
        self.assertEqual(result['indistinguishable_candidates'], ['P', 'S', 'W'])
        probe = result['next_best_probe']
        self.assertEqual((probe['probe_id'], probe['discriminates']), ('direct_P', ['P', 'S']))
        self.assertIn('only the package return drive enabled', probe['measurement'])

    def test_nonpositive_repair_calls_for_the_leave_one_out_probe(self):
        cases = (
            (((10, -9.75, .25),), .5, .1, ['P', 'S'], -9),
            (((-10, 9.75, -.25),), -.5, 1, ['P', 'S'], -9),
            (((10, -6, -2),), 2, 1, ['P', 'S', 'W'], -6),
            (((10, -5, 0), (10, -4, 0)), 5, 1, ['P', 'S'], 0),
        )
        for samples, observation, limit, candidates, lower in cases:
            with self.subTest(samples=samples):
                self.replace_samples(0, *samples)
                result = self.observe(observation, observation, limit_v=limit/1024)
                self.assertEqual(result['verdict'], 'INCONCLUSIVE')
                self.assertEqual(result['indistinguishable_candidates'], candidates)
                self.assertEqual(result['metrics']['P_repair_v']['lower'], lower/1024)
                probe = result['next_best_probe']
                self.assertEqual(probe['probe_id'], 'leave_out_P')
                self.assertIn('mask 011', probe['measurement'])
                self.assertEqual(probe['discriminates'], ['disturbance_reduced', 'disturbance_not_reduced'])
                self.assertTrue(all('Inspect P' not in lever for lever in result['levers']))

    def test_single_sample_below_f0_resolution_keeps_both_candidates(self):
        smaller = 4 * (1 - 1e-13)
        self.replace_samples(0, (4, smaller, 0))
        result = self.observe(4 + smaller, 4 + smaller)
        self.assertEqual(result['verdict'], 'INCONCLUSIVE')
        self.assertEqual(result['indistinguishable_candidates'], ['P', 'S'])
        for path in f0.PATHWAYS:
            band = result['metrics'][f'{path}_attribution_v']
            self.assertGreaterEqual((band['upper'] - band['lower']) / 2, f0.LIMITS['shapley_residual_v'])

    def test_overlapping_multisample_attribution_intervals(self):
        self.replace_samples(0, (5, 3, 0), (4, 6, 0))
        result = self.observe(8, 10)
        self.assertEqual(result['verdict'], 'INCONCLUSIVE')
        self.assertEqual(result['indistinguishable_candidates'], ['P', 'S'])
        self.assertEqual(result['next_best_probe']['discriminates'], ['P', 'S'])
        self.assertEqual(result['metrics']['P_attribution_v'], dict(lower=4/1024, upper=5/1024))
        self.assertEqual(result['metrics']['S_attribution_v'], dict(lower=3/1024, upper=6/1024))
        self.assertIs(validate_receipt(result), result)

    def test_negative_controls(self):
        with self.assertRaisesRegex(LedgerError, 'missing'):
            zprobe.check(self.calibration(), **(self.case | {'parasitic_block': ''}))
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            zprobe.load_calibration(self.calibration().replace(b'"fault_id":"0"', b'"fault_id":"x"', 1))
        self.matrix['negative_controls'][0]['passed'] = False
        with self.assertRaisesRegex(ValueError, 'broken_mask_diagonal_invariance'):
            zprobe.load_calibration(self.calibration())

    def test_independent_ledger_check_rejects_duplicate_physical_keys(self):
        digest, _, kind, value = edge = self.case['extracted_edges'][0]
        alias = (digest, ('GND', 'VICTIM'), kind, 2 * value)
        records = [(digest, ('0', 'victim'), kind, v) for v in (value, 2 * value)]
        report = dict(schema_version=1, verdict='pass', edge_count=2, missing_edges=0, double_counted_edges=0,
                      limit_ids=[], sha256=zprobe._digest(records))
        ledger = Mock()
        ledger.verify_completeness.return_value = canonical_json(report)
        with self.assertRaisesRegex(ValueError, 'double-counted edges'):
            zprobe.check(self.calibration(), **(self.case | dict(ledger=ledger, extracted_edges=[edge, alias])))

    def test_subreceipts_require_producer_identity(self):
        for name, message in (('substrate', 'substrate ERC'), ('sar_write', 'SAR write')):
            for change in (dict(domain='devices'), dict(case_id='unrelated')):
                with self.subTest(name=name, change=change):
                    subreceipt = self.case[name] | change
                    if name == 'sar_write':
                        del subreceipt['sha256']
                        subreceipt['sha256'] = zprobe._digest(subreceipt)
                    with self.assertRaisesRegex(ValueError, message):
                        zprobe.check(self.calibration(), **(self.case | {name: subreceipt}))

    def test_publication(self):
        out = Path(self.enterContext(TemporaryDirectory()))/'receipt.json'
        record = zprobe.write_receipt(out, self.calibration(), **self.case)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(out.read_bytes(), canonical_json(record))
        link = out.with_name('link')
        link.symlink_to(out)
        with self.assertRaises(ValueError):
            zprobe.write_receipt(link, self.calibration(), **self.case)
        out.parent.chmod(0o755)
        with self.assertRaisesRegex(ValueError, '0700'):
            zprobe.write_receipt(out.with_name('public'), self.calibration(), **self.case)
