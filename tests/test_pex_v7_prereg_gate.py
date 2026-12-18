# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

import ast
from pathlib import Path
import subprocess
import sys
import unittest

from generators.zprobe import pex_v7_gate as gate, schema


def candidate(kind='A', error=0):
    benches = {}
    for name, wall, rss in (('inv_x1', 60, 1), ('ota_5t', 300, 4), ('sram_6t_bl', 180, 2), ('sar_10b', 1800, 8)):
        benches[name] = dict(c_total_f=[[100e-18, float(f'{100 + error}e-18')]], t50_s=[[1e-10, 1e-10]],
                             coupling_f=[[20e-18, 20e-18, 100e-18]], sheet_r_err=0,
                             nominal='PASS', faults=dict(mutual_c_drop='FAIL', coupling_location_shift='FAIL',
                                                         pin_cap_or_footprint_double_count='FAIL'),
                             pin_cap_residual_f=[100e-18, 5e-18],
                             ex44_cold_single_thread=dict(wall_s=wall, peak_rss_gib=rss))
    benches['sar_10b']['sar_cdac_c_total_f'] = [[100e-18, 100e-18]]
    benches['sram_6t_bl']['c_total_f'].append([500e-18, 500e-18])
    benches['sram_6t_bl']['pin_cap_residual_f'] = [[100e-18, 5e-18], [70e-18, 0]]
    benches['inv_x1']['coupling_f'].append([25e-18, 25e-18, 100e-18])
    benches['ota_5t']['ota_pm_err_deg'] = 0
    prod, verif = (750, 350) if kind == 'A' else (350, 250)
    return dict(candidate_id=kind, benches=benches, shape_count=10, sealed_holdout_shape_count=2,
                repeat_3x_hash_match=True, hygiene=dict(prod_loc=prod, verif_loc=verif, tools_py_delta=0,
                                                       gpl_lgpl_bytes_in_repo=0, pdk_specific_if_lines=0))


def sealed_reference():
    reference = {name: dict(total_c=[100e-18], coupling_pairs=[[20e-18, 100e-18]], pin_cap=[100e-18], t50=[1e-10])
                 for name in ('stdcells', 'analog', 'sram_6t', 'sar_10b')}
    reference['stdcells']['coupling_pairs'].append([25e-18, 100e-18])
    reference['sram_6t'].update(total_c=[100e-18, 500e-18], pin_cap=[100e-18, 70e-18])
    reference['sar_10b']['sar_cdac'] = [100e-18]
    return reference


def decision_cases():
    bad_a, bad_b = dict(candidate(), repeat_3x_hash_match=False), candidate('B')
    bad_b['hygiene']['prod_loc'] += 1
    unarmed = (False, None, 1, 'false', float('nan'), float('inf'), -float('inf'))
    cases = [(object(), object(), flag, 'HOLD_P0_UNCONVERGED', 'UNSUPPORTED') for flag in unarmed]
    return cases + [(candidate(), bad_b, True, 'SELECT_CANDIDATE_A', 'PASS'),
                    (bad_a, candidate('B'), True, 'SELECT_CANDIDATE_B', 'PASS'),
                    (candidate(error=4), candidate('B', 3), True, 'SELECT_CANDIDATE_A', 'PASS'),
                    (candidate(error=4), candidate('B', 2), True, 'SELECT_CANDIDATE_B', 'PASS'),
                    (bad_a, bad_b, True, 'HOLD_KEEP_NATIVE_SPEF', 'FAIL')]


class PreregisteredGateTest(unittest.TestCase):
    def decide(self, a, b=None, **options):
        return gate.adjudicate_candidates(a, b, sealed_reference=sealed_reference(), **options)

    def test_decisions_and_receipt_seals(self):
        from checks.digital.harvest_replay import body_digest
        for a, b, converged, decision, verdict in decision_cases():
            with self.subTest(decision=decision, p0=converged):
                receipt = self.decide(a, b, p0_converged=converged)
                self.assertEqual((receipt['decision'], receipt['verdict']), (decision, verdict))
                self.assertIs(schema.validate_receipt(receipt), receipt)
                self.assertEqual((receipt['domain'], receipt['case_id']), ('digital', 'v70-pex-prereg-decision-gate'))
                self.assertEqual(receipt['prereg_contract_sha256'],
                                 '2da73d7b94ee0f7e8a8c4d250e0d6396e95e737c9739b8d0edf3571fa86ce8c8')
                self.assertEqual(receipt['metrics'], {'waveform_bytes_retained': 0})
                self.assertEqual(receipt['limit_ids'], ['limit.parasitic-extraction',
                                                       'limit.version-22-standalone-openrcx-rules-limits'])
                self.assertEqual(set(receipt['candidate_evaluations']), {'A', 'B'} if converged is True else set())
                self.assertEqual(receipt['sha256'], body_digest({k: v for k, v in receipt.items() if k != 'sha256'}))
                summary = receipt['summary']
                self.assertNotRegex(summary, r'\bW-\d+\b|(?i:\b(?:the\s+owner|owner\s+decisions?)\b)')
                if verdict == 'PASS':
                    self.assertIn('Explicit release approval', summary)
        self.assertEqual(self.decide(None, candidate('B'))['decision'], 'SELECT_CANDIDATE_B')
        self.assertEqual(self.decide(candidate(), candidate('B'))['decision'], 'SELECT_CANDIDATE_A')

    def test_zero_drop_even_below_relative_coupling_cutoff(self):
        data = candidate()
        bench = data['benches']['inv_x1']
        bench['c_total_f'] = [[2e-15, 2e-15]]
        bench['coupling_f'] = [[20e-18, 0, 2e-15]] + [[20e-18, 20e-18, 2e-15]] * 999
        reference = sealed_reference()
        reference['stdcells'].update(total_c=[2e-15], coupling_pairs=[[20e-18, 2e-15]] * 1000)
        receipt = gate.adjudicate_candidates(data, sealed_reference=reference)
        self.assertEqual((receipt['verdict'], receipt['candidate_evaluations']['A']['failures']),
                         ('FAIL', ['inv_x1.zero_drop_count=1']))
        bench['coupling_f'][0][0] = 19.99e-18
        self.assertTrue(gate.evaluate_candidate(data)['passed_accuracy'])

    def test_single_candidate_coupling_coverage(self):
        a = candidate()
        bench = a['benches']['inv_x1']
        pairs = bench['coupling_f']
        for rows, passed in ((pairs, True), (pairs[::-1], True), (pairs + pairs[1:], False), (pairs[:1], False)):
            bench['coupling_f'] = rows
            receipt = self.decide(a)
            expected = ('SELECT_CANDIDATE_A', 'PASS') if passed else ('HOLD_KEEP_NATIVE_SPEF', 'FAIL')
            self.assertEqual((receipt['decision'], receipt['verdict']), expected)
        self.assertEqual(self.decide(a, candidate('B'))['decision'], 'SELECT_CANDIDATE_B')

    def test_reference_inventories(self):
        a = candidate(error=2)
        for field, altered in (('c_total_f', [[101e-18, 101e-18]]), ('t50_s', [[2e-10, 2e-10]]),
                               ('coupling_f', [[21e-18, 21e-18, 100e-18]]),
                               ('sar_cdac_c_total_f', [[101e-18, 101e-18]]),
                               ('pin_cap_residual_f', [1e-15, 8e-18])):
            b = candidate('B')
            for rows in (altered, []):
                b['benches']['sar_10b'][field] = rows
                receipt = self.decide(a, b)
                self.assertEqual(receipt['decision'], 'SELECT_CANDIDATE_A', field)
                self.assertFalse(receipt['candidate_evaluations']['B']['passed_accuracy'], field)
        self.assertEqual(self.decide(a, {})['decision'], 'SELECT_CANDIDATE_A')

    def test_missing_or_invalid_sealed_reference(self):
        sar = sealed_reference()['sar_10b']
        malformed_sar = [dict(sar, sar_cdac=cdac) for cdac in ([], [0], [float('inf')])]
        malformed_sar += [dict(sar, coupling_pairs=[[20e-18, total]]) for total in (19e-18, 101e-18)]
        references = [None, {}, dict(sealed_reference(), analog={})]
        references += [dict(sealed_reference(), sar_10b=bench) for bench in [{}, *malformed_sar]]
        for reference in references:
            receipt = gate.adjudicate_candidates(candidate(), sealed_reference=reference)
            self.assertEqual((receipt['decision'], receipt['verdict'], receipt['candidate_evaluations']),
                             ('HOLD_P0_UNCONVERGED', 'UNSUPPORTED', {}), reference)

    def test_fault_and_hygiene_controls(self):
        data = candidate()
        del data['benches']['sram_6t_bl']['faults']['coupling_location_shift']
        self.assertFalse(gate.evaluate_candidate(data)['passed_faults'])
        for field in ('gpl_lgpl_bytes_in_repo', 'tools_py_delta', 'pdk_specific_if_lines', 'prod_loc', 'verif_loc'):
            data = candidate('B')
            data['hygiene'][field] += 1
            self.assertFalse(gate.evaluate_candidate(data)['passed_hygiene'], field)
        for field, value, passed in (('pin_cap_residual_f', [1e-15, 1e-17], True),
                                     ('pin_cap_residual_f', [1e-15, 1.01e-17], False),
                                     ('pin_cap_residual_f', [], False), ('nominal', 'FAIL', False)):
            data = candidate()
            data['benches']['ota_5t'][field] = value
            self.assertEqual(gate.evaluate_candidate(data)['passed_faults'], passed, field)

    def test_independent_axis_boundaries(self):
        for name, field, at_limit, over_limit in (
            ('inv_x1', 'c_total_f', [[1e-18, 2e-18], [1e-16, 1e-16]], [[1e-18, 2.01e-18], [1e-16, 1e-16]]),
            ('ota_5t', 'c_total_f', [[100e-18, 107e-18]], [[100e-18, 108e-18]]),
            ('sram_6t_bl', 'coupling_f', [[10e-18, 10.8e-18, 500e-18]], [[10e-18, 10.81e-18, 500e-18]]),
            ('sar_10b', 'coupling_f', [[20e-18, 20e-18, 100e-18]], [[20e-18, 20e-18, 19e-18]]),
            ('sar_10b', 'coupling_f', [[20e-18, 20e-18, 100e-18]], [[20e-18, 1e-12, 1.0]]),
            ('inv_x1', 't50_s', [[1e-13, 2e-13]], [[1e-13, 2.01e-13]]),
            ('sar_10b', 't50_s', [[1e-10, 1.08e-10]], [[1e-10, 1.081e-10]]),
            ('sar_10b', 'sar_cdac_c_total_f', [[100e-18, 105e-18]], [[100e-18, 106e-18]]),
            ('ota_5t', 'ota_pm_err_deg', 2.5, 2.51), ('inv_x1', 'sheet_r_err', 0.03, 0.031),
        ):
            data = candidate()
            for value, passed in ((at_limit, True), (over_limit, False)):
                data['benches'][name][field] = value
                self.assertEqual(gate.evaluate_candidate(data)['passed_accuracy'], passed, (name, field, value))
        data = dict(candidate(), sealed_holdout_shape_count=1)
        self.assertFalse(gate.evaluate_candidate(data)['passed_accuracy'])
        del data['benches']['sar_10b']
        self.assertFalse(gate.evaluate_candidate(data)['passed_faults'])
        for name, field, value in (('inv_x1', 'wall_s', 60.1), ('sar_10b', 'peak_rss_gib', 8.01)):
            data = candidate()
            data['benches'][name]['ex44_cold_single_thread'][field] = value
            result = gate.evaluate_candidate(data)
            self.assertEqual((result['passed_resources'], result['passed_accuracy']), (False, True), field)

    def test_nonfinite_evidence_refused(self):
        for value in (float('nan'), float('inf'), -float('inf')):
            data = candidate()
            data['benches']['inv_x1']['c_total_f'][0][1] = value
            self.assertEqual(self.decide(data)['verdict'], 'FAIL')

    def test_python39_and_no_checks_dependency(self):
        tree = ast.parse(Path(gate.__file__).read_bytes(), feature_version=(3, 9))
        ast.parse(Path(__file__).read_bytes(), feature_version=(3, 9))
        modules = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
        modules += [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        self.assertNotIn('checks', {name.split('.')[0] for name in modules})
        subprocess.run([sys.executable, '-B', '-c', '''
import sys
class BlockChecks:
    def find_spec(self, fullname, *args):
        assert fullname.split('.')[0] != 'checks', fullname
sys.meta_path.insert(0, BlockChecks())
from tests.test_pex_v7_prereg_gate import candidate, gate, sealed_reference
assert gate.adjudicate_candidates(candidate(), sealed_reference=sealed_reference())['verdict'] == 'PASS'
'''], check=True)
