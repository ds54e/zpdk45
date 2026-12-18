# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tool-free controls for mixed-signal attribution and publication."""
from hashlib import sha256
from itertools import product
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from checks.evidence_schema import FIELDS, validate_receipt
from checks.mixed import counterfactual_f0 as f0, ownership_ledger, substrate_erc, zprobe_ms_check as zprobe
from checks.mixed.ownership_ledger import LedgerError, ParasiticOwnershipLedger
from tests.test_budget_and_evidence_schema import receipt
from tests.test_zprobe_lut_size import assert_signed, checks_imports, isolated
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

    def test_saturated_positive_paths_require_combined_mitigation(self):
        trial = self.matrix['rows'][0]['samples'][0]
        trial['runs']['active']['masks'] = {
            '000': 0.0, '100': .010, '010': .001, '001': .001,
            '110': .011, '101': .011, '011': .012, '111': .012,
        }
        case = self.case | dict(limit_v=.005, disturbance_v=dict(lower=.012, upper=.012))
        result = zprobe.check(self.calibration(), **case)
        self.assertIs(validate_receipt(result), result)
        self.assertEqual(result['verdict'], 'FAIL')
        self.assertEqual(result['indistinguishable_candidates'], [])
        self.assertIsNone(result['next_best_probe'])
        self.assertIn('combined mitigation', result['levers'][0])
        metrics = result['metrics']
        self.assertEqual(metrics['P_repair_v'], dict(lower=0, upper=0))
        for path in ('S', 'W'):
            self.assertGreater(metrics[f'{path}_attribution_v']['lower'], 0)
            self.assertGreater(metrics['P_attribution_v']['lower'], metrics[f'{path}_attribution_v']['upper'])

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

    def test_check_predicts_an_unseen_extremum_and_keeps_quiet_observations_clear(self):
        self.replace_samples(0, *((size, 0, 0) for size in (7.875, 8, 8.125, 8.25)))
        profiles, _ = zprobe.load_calibration(self.calibration())
        self.assertEqual(profiles['tt']['0']['disturbance_v'], dict(lower=7.875/1024, upper=8.25/1024))
        for lower, upper, verdict in ((8.5, 8.5, 'FAIL'), (80, 80, 'UNSUPPORTED'), (0, 0.75, 'PASS')):
            with self.subTest(lower=lower, upper=upper):
                result = self.observe(lower, upper)
                self.assertIs(validate_receipt(result), result)
                self.assertEqual(result['verdict'], verdict)
                self.assertTrue(all(control['passed'] for control in result['negative_controls']))
        self.assertIn('P dominates', self.observe(8.5, 8.5)['summary'])
        self.assertEqual(self.observe(1, 1)['verdict'], 'UNSUPPORTED')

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

    def alien(self):
        """Another kit's case: long pathway names, its own case ids and VPWR/VGND/VPB/VNB nets."""
        names = ('pkg', 'bulk', 'wire')
        for point in (point for row in self.matrix['rows'] for point in row['samples']): point['mask_order'] = list(names)
        edge, ledger = ('b'*64, ('sense', 'VNB'), 'capacitance', 2e-15), ParasiticOwnershipLedger()
        write = {k: v for k, v in self.case['sar_write'].items() if k != 'sha256'} | dict(case_id='aln-adc-write')
        role_map = dict(pathways=names, sar_case_ids={'aln-adc-write'}, substrate_case_id='aln_isolation_erc', supply_nets=dict(vdd='VPWR', vss='VGND', vpb='VPB', vnb='VNB'))
        return self.case | dict(substrate=self.case['substrate'] | dict(case_id='aln_isolation_erc'), sar_write=write | dict(sha256=zprobe._digest(write)),
                                extracted_edges=[edge], ledger=ledger, parasitic_block=ledger.add('Calien', edge), role_map=role_map)

    def test_alien_role_map_passes_and_defects_get_receipts(self):
        self.assertNotIn('waveform_bytes_retained', zprobe.check(self.calibration(), **self.case)['metrics'])  # Default: as before.
        case = self.alien()
        result = zprobe.write_receipt(Path(self.enterContext(TemporaryDirectory()))/'alien.json', self.calibration(), **case)
        self.assertIs(validate_receipt(result), result)
        self.assertEqual((result['verdict'], result['metrics']['supply.vnb_edges'], result['metrics']['supply.vdd_edges']), ('PASS', 1, 0))
        self.assertIn('pkg_attribution_v', result['metrics'])
        assert_signed(self, result)
        rails = (role_map := case['role_map']) | dict(supply_nets=dict(vdd='VPWR', vss='VGND'))  # Without well nets.
        self.assertEqual(zprobe.check(self.calibration(), **(case | dict(role_map=rails)))['verdict'], 'PASS')
        probe = zprobe.check(self.calibration(), **(case | dict(disturbance_v=dict(lower=4/1024, upper=4/1024))))
        self.assertEqual((probe['verdict'], probe['indistinguishable_candidates']), ('INCONCLUSIVE', ['bulk', 'pkg']))
        self.assertIn('only the bulk drive', probe['next_best_probe']['measurement']); assert_signed(self, probe)
        for block in ('', case['parasitic_block'] + '\nCstray sense VPWR 1e-15'):
            assert_signed(self, record := zprobe.check(self.calibration(), **(case | dict(parasitic_block=block))))
            self.assertEqual(record['verdict'], 'FAIL', record)
        changes = [dict(role_map=role_map | change) for change in (
            dict(pathways=('pkg', 'pkg', 'wire')), dict(pathways=('pkg', 'disturbance_v')), dict(sar_case_ids=set()), dict(sar_case_ids='aln-adc-write'),
            dict(sar_case_ids={'other'}), dict(substrate_case_id='dnwell_substrate_erc'), dict(supply_nets={'vdd': 'VPWR'}), dict(extra=1),
            *(dict(supply_nets=dict(vdd='VPWR', vss='VGND') | nets) for nets in  # Opposing sides on one net, or an unknown role.
              (dict(vpb='VNB', vnb='VNB'), dict(vss='vpwr'), dict(vpb='VGND'), dict(vnb='VPWR'), dict(avdd='VPWR'))))]
        changes += [dict(role_map={}), dict(role_map=[]), dict(parasitic_block=None), dict(extracted_edges=None), dict(substrate={}), dict(corner='zz'),
                    dict(substrate=case['substrate'] | dict(sha256='0'*64))]
        for change in changes:
            with self.subTest(change=change):
                record = zprobe.check(self.calibration(), **(case | change))
                self.assertEqual((record['verdict'], validate_receipt(record) is record), ('UNSUPPORTED', True), record); assert_signed(self, record)
        with self.assertRaisesRegex(ValueError, 'mask order'):  # Without the map the alien calibration is refused as before.
            zprobe.check(self.calibration(), **(case | dict(role_map=None)))

    def test_substrate_digest_and_receipt_path_refusals(self):
        body = lambda substrate: substrate | dict(metrics={'wells_checked': 2})  # Below: signed with and without the newline, then changed.
        seals = lambda substrate: [body(substrate) | dict(sha256=sha256(canonical_json(body(substrate))[:end]).hexdigest(), metrics={'wells_checked': n}) for n in (2, 1) for end in (None, -1)]
        for substrate in seals(self.case['substrate']): self.assertEqual(self.observe(3, 3, substrate=substrate)['verdict'], 'PASS')  # Default: unread, as before.
        p = Path(self.enterContext(TemporaryDirectory()))
        with self.assertRaisesRegex(ValueError, r'"\.\."'):
            zprobe.write_receipt(p / '..' / p.name / 'out.json', self.calibration(), **self.case)
        self.assertEqual(list(p.iterdir()), []); case = self.alien()
        self.assertEqual([zprobe.check(self.calibration(), **(case | dict(substrate=s)))['verdict'] for s in seals(case['substrate'])], ['PASS', 'PASS', 'UNSUPPORTED', 'UNSUPPORTED'])

    def test_a_role_map_calibration_declares_its_own_corners_and_faults(self):
        self.matrix['rows'] = [row for row in self.matrix['rows'] if row['fault_id'] != '19' and row['corner'] != 'fs']
        with self.assertRaisesRegex(ValueError, '20 faults at all six'):  # The default contract is unchanged.
            self.observe(3, 3)
        case = self.alien() | dict(corner='aln_tt')
        for row in self.matrix['rows']:
            row['corner'] = 'aln_' + row['corner']
            row['samples'] = [point | dict(corner=row['corner']) for point in row['samples']]
        record = zprobe.check(self.calibration(), **case); self.assertEqual((record['verdict'], record['metrics']['calibration.corners'], record['metrics']['calibration.faults']), ('PASS', 5, 19))
        self.assertIn('Input cannot be audited', zprobe.check(self.calibration(), **(case | dict(corner='aln_fs')))['summary'])
        del self.matrix['rows'][-1]
        self.assertIn('same faults at every declared corner', zprobe.check(self.calibration(), **case)['summary'])

    def test_no_checks_imports_same_objects_and_the_inlined_contract(self):
        self.assertEqual(checks_imports('ms_check') + checks_imports('_ms_ledger'), [])
        self.assertIs(zprobe, sys.modules['generators.zprobe.ms_check'])
        self.assertIs(ownership_ledger, sys.modules['generators.zprobe._ms_ledger'])
        self.assertEqual((zprobe.CORNERS, ''.join(zprobe.PATHWAYS), zprobe.SHAPLEY_RESIDUAL_V, zprobe.SUBSTRATE_LIMIT_ID),
                         (f0.CORNERS, f0.PATHWAYS, f0.LIMITS['shapley_residual_v'], substrate_erc.LIMIT_ID))
        masks = {mask: (int(mask, 2) ** 2) / 4096 for mask in f0.MASKS}
        self.assertEqual(zprobe._shapley(masks, zprobe.PATHWAYS), f0.shapley(masks)[0])
        for change in (dict(findings=[1]), dict(negative_controls=[])):
            self.assertRaisesRegex(ValueError, 'passing receipt', zprobe.validate_substrate_receipt, self.case['substrate'] | change)
        case = self.alien()
        del case['ledger']
        role_map = case.pop('role_map') | dict(sar_case_ids=['aln-adc-write'])
        seen = isolated("""from generators.zprobe import _ms_ledger, ms_check as m
calibration, case, role_map = data
ledger = case['ledger'] = _ms_ledger.ParasiticOwnershipLedger()
case['parasitic_block'] = ledger.add('Calien', case['extracted_edges'][0])
run = lambda **change: m.check(calibration.encode(), role_map=role_map, **(case | change))['verdict']
print(json.dumps([run(), run(parasitic_block=''), run(substrate=None), sorted(n for n in sys.modules if n.startswith('checks'))]))""",
                        [self.calibration().decode(), case, role_map])
        self.assertEqual(seen, ['PASS', 'FAIL', 'UNSUPPORTED', []])
