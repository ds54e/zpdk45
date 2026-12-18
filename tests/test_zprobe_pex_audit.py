# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Controls of the coupon parasitic-extraction audit. No field solver and no EDA tool is needed."""
import ast, collections, copy, decimal, hashlib, itertools, json, math, os, subprocess, sys, tempfile, unittest
from pathlib import Path; from unittest.mock import patch; from checks.digital.harvest_replay import body_digest
from generators.digital.rcx import spef as rcx
from generators.analog import ota5t_postpex as ota; from generators.zprobe import pex_audit as pex
from generators.klayout.release import Projection; from models.fit import limits
from generators.zprobe.schema import validate_receipt; from tools.strict_io import canonical_json
from tests.test_limits_projection_six import BASELINE
ROOT = Path(__file__).resolve().parents[1]
FAULTS = ('mutual_c_drop', 'coupling_location_shift', 'openrcx_cross_cc_zero', 'openrcx_diagmodel_overcap',
          'floating_shield_misreduced')
GOOD = [1.01e-15, 1e-15, 1.0e-16, 1.005e-16, 1.0e-16, 1.002e-16, [1e-16] * 3]  # passing convergence observations
Z = (('fox', 0, 3.9), ('LI', 300, 2.7), ('cut', 400, 4.1), ('TOP', 650, 3), ('c2', 900, 4.1), ('M3', 1100, 3),
     ('c3', 1300, 4.1), ('M4', 1500, 2.9), ('', 1800, 0))  # a foreign stack (name, bottom, eps_r); capitals route
ALIEN = {'rows': [dict(name=n, bottom_nm=z, top_nm=u[1], eps_r=e, sheet_res_ohm_sq=0.1, via_size_nm=80, via_res_ohm=9,
                       type='conductor' if n.isupper() else 'dielectric') for (n, z, e), u in zip(Z, Z[1:])]}
OPENRCX = ('*SPEF "ieee 1481-1999"|*DELIMITER :|*C_UNIT 1 PF|*R_UNIT 1 KOHM|*NAME_MAP|*1 a|*2 v|*PORTS|a_a I|'
           '*D_NET *1 0.003|*CONN|*P a_a I|*P a_z O|*N *1:1 *C 0 0|*CAP|1 *1:1 0.001|2 *1:1 *2:1 0.002 // once|'
           '*RES|1 a_a *1:1 0.1|2 *1:1 a_z 0.2|3 *1:1 a_z 0.2|*END|*D_NET *2 0.004|*CONN|*I u1:Z O|*I u2:A I|'
           '*CAP|1 *2:1 0.004|*RES|1 u1:Z *2:3 0.1|2 *2:3 u2:A 0.3|3 *2:3 *2:1 0.2|*END').replace('|', '\n')
LADDER = ('*C_UNIT 1 FF|*R_UNIT 1 OHM|*D_NET v 6.0|*CONN|*I d:Z O|*I r:A I|*CAP|1 v:1 2.0|2 v:2 2.0|3 v:{node} a:1 2.0|'
          '*RES|1 d:Z v:1 100|2 v:1 v:2 100|3 v:2 r:A 100|*END|*D_NET a 1.0|*CAP|1 a:1 1.0|*END').replace('|', '\n')
def clean_spefs(reference, stack=None):
    return {name: pex.emit_spef(pex._quantities(coupon, reference['coupons'][name]))
            for name, coupon in pex.build_coupons(stack).items()}
def solver(directory, name, body):
    (path := Path(directory, name)).write_text(f'#!{sys.executable}\nimport os, sys\n{body}\n')
    return path.chmod(0o700) or path
def contents(directory): return {path.name: path.read_bytes() for path in directory.iterdir()}
def native(rail): return '*DESIGN "c"\n%s\n' % rcx._metadata(rcx.Identity(  # the native writer's comment
    1, 'c', 1, rcx.Provenance('synthetic', 'a', 'b', 'c'), {rail: 'pg'}, {rail: 'power-ground'}))
class CatalogAndScoring(unittest.TestCase):
    reference = pex.fixture_reference(); clean, converged = clean_spefs(reference), pex.check_oracle_convergence(*GOOD)
    def check_receipt(self, receipt):
        self.assertEqual(receipt['sha256'], body_digest({k: v for k, v in receipt.items() if k != 'sha256'}))
        self.assertEqual(validate_receipt(receipt)['metrics']['waveform_bytes_retained'], 0)
        self.assertEqual((receipt['case_id'], receipt['domain'], receipt['consumer_gate']),
                         ('zprobe-pex-audit', 'digital', 'v60-zprobe-pex-audit-mvp')); return receipt['metrics']
    def test_catalog_splits_do_not_share_layers_or_geometry(self):
        self.assertEqual(sorted(pex.COUPONS), sorted(f'{f}.{s}' for f in pex.FAMILIES for s in pex.SPLITS))
        for coupons in (pex.COUPONS, pex.build_coupons(ALIEN)):
            split_of = {s: [c for c in coupons.values() if c['split'] == s] for s in pex.SPLITS}
            used = [{z for c in group for box in c['boxes'] for z in box[3::3]} for group in split_of.values()]
            names = [{n for c in group for n in c['layers']} for group in split_of.values()]
            self.assertEqual((used[0] & used[1], names[0] & names[1]), (set(), set()))
        for f in pex.FAMILIES: self.assertNotEqual(*(pex.COUPONS[f'{f}.{split}']['mesh_nm'] for split in pex.SPLITS))
        rules = {r['id']: r.get('value') for r in json.loads((ROOT / 'tech/rules.json').read_text())['rules']}
        self.assertFalse([b for c in pex.COUPONS.values() for b in c['boxes'] if any(b[i] % 2.5 for i in (1, 2, 4, 5))])
        for split, via, m in zip(pex.SPLITS, ('VIA1.2', 'VIA3.2'), ('METAL1.4', 'METAL3.4')):
            _, pad, _, _, _, *cuts = pex.COUPONS[f'via_array_stack.{split}']['boxes']
            for a, b in itertools.combinations(cuts, 2):
                self.assertGreaterEqual(max(b[1] - a[4], a[1] - b[4], b[2] - a[5], a[2] - b[5]), rules[via])
            for c in cuts: self.assertGreaterEqual(min(c[1]-pad[1], c[2]-pad[2], pad[4]-c[4], pad[5]-c[5]), rules[m])
        for split, ohm in (('calibration', 9.2729), ('calibration', 9.491), ('holdout', 3.9675), ('holdout', 4.1017)):
            self.assertLess(abs(ohm / pex.COUPONS[f'via_array_stack.{split}']['nets']['a']['r_ohm'] - 1), 0.05, split)
    def test_clean_native_has_no_findings_and_a_fixture_cannot_pass(self):
        receipt = pex.score_extractors(self.reference, self.clean, self.clean); metrics = self.check_receipt(receipt)
        self.assertEqual((receipt['verdict'], receipt['findings']), ('UNSUPPORTED', dict(native={}, openrcx_shadow={})))
        self.assertEqual([metrics[f'{a}{b}_pass_count'] for a in ('', 'shadow_') for b in pex.SPLITS], [6] * 4)
        self.assertEqual((metrics['controls_passed'], metrics['controls_total']), (9, 9))
        self.assertLess(metrics['native_max_loc_centroid_err'], 1e-9)
        for bad in ({'loc_abs': 0.8}, {'cc_floor_f': 1.0}, {'unknown': 0.1}, {'cc_rel': float('nan')}):
            self.assertRaises(ValueError, pex.score_extractors, self.reference, self.clean, tolerances=bad)
        tight = pex.score_extractors(self.reference, self.clean, tolerances={'loc_abs': 0.01})
        self.assertEqual(tight['tolerances']['loc_abs'], 0.01)
        self.assertEqual(tight['shadow_spef_sha256'], {})
        self.assertEqual(tight['oracle_provenance'],
                         dict(source='synthetic-fixture', oracle_kind=None, binary_sha256=None))
    def test_receipt_binds_spef_bytes_and_oracle_provenance(self):
        binary_sha256 = hashlib.sha256(b'stand-in solver').hexdigest()
        provenance = dict(source='bem-oracle', oracle_kind='FasterCap', binary_sha256=binary_sha256)
        solved = pex.build_reference(self.reference['coupons'], convergence=self.converged, **provenance)
        self.assertEqual(pex.load_reference(canonical_json(solved)), solved)
        self.assertEqual(solved['sha256'], body_digest({k: v for k, v in solved.items() if k != 'sha256'}))
        native = {name: '// a\n' + text for name, text in self.clean.items()}
        shadow = {name: '// a café\r\n' + text for name, text in reversed(self.clean.items())}
        receipt = pex.score_extractors(canonical_json(solved), native, shadow)
        self.check_receipt(receipt)
        self.assertEqual(receipt['verdict'], 'PASS')
        self.assertEqual(receipt['reference_sha256'], solved['sha256'])
        self.assertEqual(receipt['oracle_provenance'], provenance)
        for index, (field, spefs) in enumerate(zip(('native_spef_sha256', 'shadow_spef_sha256'), (native, shadow))):
            expected = {name: hashlib.sha256(text.encode('utf-8')).hexdigest() for name, text in spefs.items()}
            self.assertEqual(receipt[field], expected)
            self.assertEqual(list(receipt[field]), sorted(spefs))
            for name, text in spefs.items():
                with self.subTest(field=field, coupon=name):
                    changed = [native, shadow]
                    changed[index] = dict(spefs, **{name: text.replace('// a', '// b', 1)})
                    updated = pex.score_extractors(solved, *changed)
                    self.assertNotEqual(updated[field][name], receipt[field][name])
                    self.assertNotEqual(updated['sha256'], receipt['sha256'])
                    self.assertEqual(updated['metrics'], receipt['metrics'])
        for field, key in (('native_spef_sha256', next(iter(native))), ('oracle_provenance', 'binary_sha256')):
            with self.subTest(tampered=field):
                edited = copy.deepcopy(receipt)
                edited[field][key] = '0' * 64
                self.assertNotEqual(edited.pop('sha256'), body_digest(edited))
    def test_reference_rejects_malformed_binary_sha256(self):
        options = dict(source='bem-oracle', oracle_kind='FasterCap', convergence=self.converged)
        reference = pex.build_reference(self.reference['coupons'], **options)
        body = {key: value for key, value in reference.items() if key != 'sha256'}
        for digest in ('0' * 63, '0' * 65, 'A' * 64, 'g' * 64, 'a' * 64 + '\n', 42):
            with self.subTest(binary_sha256=digest):
                self.assertRaisesRegex(ValueError, 'binary_sha256', pex.build_reference,
                                       self.reference['coupons'], binary_sha256=digest, **options)
                malformed = dict(body, binary_sha256=digest)
                sealed = dict(malformed, sha256=body_digest(malformed))
                for bundle in (sealed, canonical_json(sealed)):
                    self.assertRaisesRegex(ValueError, 'binary_sha256', pex.load_reference, bundle)
        for declared in (None, {}, *(dict(binary_sha256=c * 64) for c in 'Aga')):
            structured = dict(body, oracle_provenance=declared)
            sealed = dict(structured, sha256=body_digest(structured))
            self.assertRaisesRegex(ValueError, 'oracle_provenance', pex.load_reference, sealed)
            self.assertRaisesRegex(ValueError, 'oracle_provenance', pex.score_extractors, canonical_json(sealed), self.clean)
    def test_verdict_judges_native_and_only_reports_the_shadow(self):  # hand-set solver label
        solved = pex.build_reference(self.reference['coupons'], source='bem-oracle', convergence=self.converged)
        broken, name = dict(self.clean), 'finite_orthogonal_crossing.holdout'
        broken[name] = pex.emit_spef(pex._inject('openrcx_cross_cc_zero', pex.COUPONS[name], solved['coupons'][name]))
        good = pex.score_extractors(solved, self.clean, broken)
        self.assertIn('openrcx_cross_cc_zero', good['findings']['openrcx_shadow'][name])
        self.assertEqual((good['verdict'], self.check_receipt(good)['shadow_defect_count']), ('PASS', 2))
        bad = pex.score_extractors(solved, broken)
        self.assertEqual([bad['verdict'], *(bad['metrics'][f'{b}_pass_count'] for b in pex.SPLITS)], ['FAIL', 6, 5])
        del broken[name]; worse = pex.score_extractors(solved, dict(broken, **{'isolated_wire.holdout': 'not a SPEF'}))
        self.assertEqual((worse['findings']['native'][name], worse['findings']['native']['isolated_wire.holdout']),
                         (['missing_spef'], ['spef_rejected']))
        self.assertEqual((worse['verdict'], worse['metrics']['native_unscored_count']), ('FAIL', 2))
        self.assertNotIn(name, worse['native_spef_sha256'])
        self.assertEqual(worse['native_spef_sha256']['isolated_wire.holdout'],
                         hashlib.sha256(b'not a SPEF').hexdigest())
        (huge := pex._quantities(pex.COUPONS[name], solved['coupons'][name]))['a']['cg'] = 1.7e293  # ratio overflows
        over = '*C_UNIT 1e12 PF\n*R_UNIT 1 OHM\n*D_NET v 1e308\n*CAP\n1 v:1 1e308\n2 v:1 1e308\n*END'
        self.assertRaisesRegex(ValueError, 'differs', pex.parse_spef_rc, over)
        got = pex.score_extractors(solved, {**self.clean, name: pex.emit_spef(huge), 'isolated_wire.holdout': over})
        rejected = dict.fromkeys((name, 'isolated_wire.holdout'), ['spef_rejected'])
        self.assertEqual((got['verdict'], got['findings']['native']), ('FAIL', rejected))
        self.assertRaisesRegex(ValueError, 'unknown coupon', pex.score_extractors, solved, dict(self.clean, extra=''))
    def test_five_faults_and_any_relocation_are_found(self):
        controls = {c['control_id']: c for c in pex.run_defect_controls()}
        self.assertEqual([c['passed'] and c['measured'] for c in controls.values()], [True] * 9)
        for fault, split in itertools.product(FAULTS, pex.SPLITS):
            self.assertEqual(controls[fault]['detail']['clean_false_positives'], 0)
            self.assertIn(fault, controls[fault]['detail'][split]['defects'])
        for split in pex.SPLITS:
            shift = controls['coupling_location_shift']['detail'][split]
            self.assertEqual(shift['defects'], ['coupling_location_shift'])
            before, after = shift['before']['v'], shift['after']['v']
            self.assertEqual(*([side[k] for k in ('c_total_f', 'c_g_f', 'c_c_f', 'r_ohm')] for side in (before, after)))
            self.assertAlmostEqual(abs(after['centroid'] - before['centroid']), 0.7)
            self.assertGreater(max(after['m_c_s'] / before['m_c_s'], before['m_c_s'] / after['m_c_s']), 3)
            name = f'interlayer_parallel.{split}'  # the fault moves the capacitor on an unchanged resistor graph
            fault = pex._inject('coupling_location_shift', pex.COUPONS[name], self.reference['coupons'][name])
            self.assertNotEqual(*(texts := (pex.emit_spef(fault), self.clean[name])))
            self.assertEqual(*([net['res'] for net in pex.parse_spef_rc(text).values()] for text in texts))
        for name, coupon in pex.COUPONS.items():
            nets = pex._quantities(coupon, self.reference['coupons'][name])
            if 'v' not in nets: continue
            nets['v']['x'] = 0.0 if nets['v']['x'] > 0.5 else 1.0
            found = pex.score_spef(coupon, self.reference['coupons'][name], pex.emit_spef(nets))
            self.assertEqual(found['defects'], ['coupling_location_shift'], name)
        name = 'interlayer_parallel.calibration'; coupon, entry = pex.COUPONS[name], self.reference['coupons'][name]
        tree = self.clean[name].replace('*RES\n1 v_d:Z', '*RES\n9 v:1 v:77 6.5\n1 v_d:Z')  # add a side branch
        moved = tree.replace('a:1 v:1', 'a:1 v:77').replace('v:1 a:1', 'v:77 a:1')  # move the coupling onto it
        self.assertEqual([pex.score_spef(coupon, entry, t)['defects'] for t in (tree, moved)], [[], [FAULTS[1]]])
        self.assertRaisesRegex(ValueError, 'farther', pex.score_spef, coupon, entry, moved.replace('v:77 6', 'v:77 8'))
    def test_floating_shield_kept_as_a_net_is_reduced_not_grounded(self):
        name = 'floating_shield.calibration'; coupon, entry = pex.COUPONS[name], self.reference['coupons'][name]
        full = pex._effective(entry['conductors'], entry['matrix_f'], []); pin = '*I s_d:Z O\n'  # drives the shield
        nets = {n: dict(cg=full[n][0] - sum(full[n][1].values()), cc=full[n][1], r=1.0, x=0.5) for n in 'avs'}
        for net, data in coupon['nets'].items(): nets[net].update(r=data['r_ohm'], x=data['centroid'])
        self.assertEqual(pex.score_spef(coupon, entry, pex.emit_spef(nets).replace(pin, ''))['defects'], [])
        (a, v, s), m = map(entry['conductors'].index, 'avs'), entry['matrix_f']; clean = self.clean[name]
        effective = pex._quantities(coupon, entry)['a']['cc']['v']
        self.assertAlmostEqual(effective / (-m[a][v] + m[a][s] * m[s][v] / m[s][s]), 1.0)
        self.assertGreater(effective, -m[a][v] * 1.5)
        nets['v']['x'] = 0.195; text = pex.emit_spef(nets).replace(pin, '')  # direct C to the receiver, shield C stays
        moved = text.replace('a:1 v:1', 'a:1 v_r:A').replace('v:1 a:1', 'v_r:A a:1')  # so the reduced mean moves
        self.assertEqual(pex.score_spef(coupon, entry, moved)['defects'], ['coupling_location_shift'])
        broken = text.replace('v:1 s:1', 'v:1 s_r:A').replace('s:1 v:1', 's_r:A v:1')  # the shield cut between its taps
        broken = broken.replace('2 s:1 s:2 0\n', '').replace(f'3 s:2 s_r:A {nets["s"]["r"] * 0.5:.17g}\n', '')
        self.assertRaisesRegex(ValueError, 'floating conductor is not connected', pex.score_spef, coupon, entry, broken)
        rails, driven = ('*GROUND_NETS s\n', '*POWER_NETS s\n', native('s')), (pin, '*P s_d:Z I\n')
        bad = [(rail + kept, 'or ground') for rail, kept in itertools.product(rails, (text, clean))]
        for spef, why in bad + [(pex.emit_spef(nets).replace(pin, record), 'has a driver') for record in driven]:
            self.assertRaisesRegex(ValueError, why, pex.score_spef, coupon, entry, spef)  # shield kept or reduced
        self.assertEqual(pex.score_spef(coupon, entry, native('VSS') + '*GROUND_NETS VSS\n' + clean)['defects'], [])
    def test_a_lost_coupling_below_the_floor_is_still_found(self):
        name, pairs = 'finite_orthogonal_crossing.calibration', (('a', 'v'), ('v', 'a'))
        coupon, entry = pex.COUPONS[name], copy.deepcopy(self.reference['coupons'][name])
        a, v = map(entry['conductors'].index, 'av'); entry['matrix_f'][a][v] = entry['matrix_f'][v][a] = -5e-21
        for kept, x, want in ((0.0, .15, ['mutual_c_drop', 'openrcx_cross_cc_zero']), (1e-21, .15, ['mutual_c_drop']),
                                  (5e-21, .15, []), (5e-21, .85, ['coupling_location_shift'])):
            nets = pex._quantities(coupon, entry)
            for n, other in pairs: nets[n].update(cg=nets[n]['cg'] + 5e-21 - kept, cc={other: kept} if kept else {})
            nets['v']['x'] = x; self.assertEqual(pex.score_spef(coupon, entry, pex.emit_spef(nets))['defects'], want)
        for net, other in pairs: nets[net].update(cc={other: 5e-21})  # positive but short: a drop, not the zero case
        found = pex.score_spef(coupon, self.reference['coupons'][name], pex.emit_spef(nets))['defects']
        self.assertEqual(('mutual_c_drop' in found, 'openrcx_cross_cc_zero' in found), (True, False))
    def test_a_crashing_scorer_never_counts_as_detection(self):
        with patch.object(pex, 'score_spef', side_effect=RuntimeError('boom')): controls = pex.run_defect_controls()[:5]
        self.assertFalse(any(c['passed'] or c['measured'] for c in controls))
        with patch.object(pex, '_inject', side_effect=OSError): r = pex.score_extractors(self.reference, self.clean)
        self.assertEqual(r['control_measured'], {i: i not in FAULTS for i in r['control_measured']})
        self.assertEqual([r['verdict'], len(r['control_measured']), r['metrics']['controls_measured']], ['FAIL', 9, 4])
        with patch.object(pex, 'load_reference', side_effect=ValueError('unrelated')):
            self.assertFalse(pex.run_defect_controls()[5]['passed'])
        failed = dict(control_id='x', expected='x', observed='not detected', passed=False, measured=True)
        for controls in ([], [failed]):
            with patch.object(pex, 'run_defect_controls', return_value=controls):
                self.assertEqual(pex.score_extractors(self.reference, self.clean)['verdict'], 'FAIL')
    def test_sealed_reference_guards(self):
        raw, edited = canonical_json(self.reference), copy.deepcopy(self.reference)
        self.assertEqual(pex.load_reference(raw)['sha256'], self.reference['sha256'])
        edited['coupons']['isolated_wire.holdout']['matrix_f'][0][0] *= 1.000001
        body = {k: v for k, v in self.reference.items() if k != 'sha256'}
        short = dict(body, coupons={k: v for k, v in body['coupons'].items() if k != 'isolated_wire.holdout'})
        matrices, name = copy.deepcopy(self.reference['coupons']), 'interlayer_parallel.calibration'
        (m := matrices[name]['matrix_f'])[0][1], m[1][0] = 0, -5e-20
        got = pex.load_reference(pex.build_reference(matrices, source='synthetic-fixture'))['coupons'][name]['matrix_f']
        self.assertEqual((got[0][1], got[1][0]), (-2.5e-20, -2.5e-20))
        skew = dict(body, coupons=dict(body['coupons'], **{name: dict(body['coupons'][name], matrix_f=m)}))
        for bad, stack, message in ((edited, None, 'sha256'), (raw.replace(b'":', b'": ', 1), None, 'canonical'),
                (dict(skew, sha256=body_digest(skew)), None, 'not symmetric'), (dict(short,
                sha256=body_digest(short)), None, 'coupon set'), (self.reference, ALIEN, 'other geometry')):
            self.assertRaisesRegex(ValueError, message, pex.load_reference, bad, stack=stack)
        failed = pex.check_oracle_convergence(1.5e-15, *GOOD[1:])
        flags = dict(plate_ok=False, mesh_ok=False, window_ok=False, repeat_ok=False, passed=True)
        for record in (None, {'passed': True}, flags, failed, dict(failed, passed=True, plate_ok=True),
                       dict(self.converged, inputs=failed['inputs'])):
            self.assertRaisesRegex(ValueError, 'convergence', pex.build_reference, self.reference['coupons'],
                                   source='bem-oracle', convergence=record)
            f = dict(body, source='bem-oracle', convergence=record)
            self.assertRaisesRegex(ValueError, 'convergence', pex.load_reference, dict(f, sha256=body_digest(f)))
    def test_alien_stack(self):
        receipt = pex.score_extractors(ref := pex.fixture_reference(ALIEN), clean_spefs(ref, ALIEN), stack=ALIEN)
        self.assertEqual((receipt['metrics']['combined_pass'], receipt['metrics']['controls_passed']), (1, 9))
        self.assertEqual(pex.build_coupons(ALIEN)['via_array_stack.holdout']['layers'], ['M3', 'M4'])
        for count in (2, 4, 6):  # one routing layer, one pair, two pairs that share a layer: no disjoint holdout
            self.assertRaisesRegex(ValueError, 'layer-disjoint', pex.build_coupons, {'rows': ALIEN['rows'][:count]})
class Spef(unittest.TestCase):  # OPENRCX: name map, PF, KOHM, parallel R, a side branch, one-sided coupling
    def test_openrcx_style_units_names_and_branches(self):  # LADDER: 3 x 100 ohm, 2 fF coupled
        nets = pex.parse_spef_rc(OPENRCX); self.assertEqual(nets['v']['couplings'], [('v:1', 'a', 0.002e-12)])
        a, v = pex.coupling_moment(nets['a']), pex.coupling_moment(nets['v'])
        near, far = (pex.coupling_moment(pex.parse_spef_rc(LADDER.format(node=n))['v']) for n in (1, 2))
        for got, want in ((a['r_line_ohm'], 200), (a['centroid'], 0.5), (v['centroid'], .75), (far['m_c_s'] / 4e-13, 1),
                          (near['m_c_s'] / 2e-13, 1), (far['centroid'] - near['centroid'], 1 / 3)):  # v: a side branch
            self.assertAlmostEqual(got, want)
    def test_comment_markers_are_lexed_and_bad_input_is_rejected(self):
        good = LADDER.format(node=1)
        noisy = '*DESIGN "a \\" \\\n*END // b /*"\n' + good.replace('*RES\n', '*RES // */\n/* x\n// y */\n', 1)
        self.assertEqual(pex.parse_spef_rc(noisy), pex.parse_spef_rc(good))
        text = good.replace('d:Z', 'p').replace('r:A', 'q').replace('*I p O', '*P p I').replace('*I q I', '*P q O')
        ported = text.replace('*D_NET v', '*GROUND_NETS V\n*PORTS\np I\nq O\nk I\n*D_NET v')
        self.assertEqual(pex.parse_spef_rc(ported)['v']['drivers'], ['p'])
        for bad, why in (('/* open\n' + good, 'unterminated'), ('*DESIGN "open\n' + good, 'unterminated'),
                         (ported.replace('*P p I', '*P p O'), 'PORTS'), (ported.replace('*P p I', '*I p I'), 'PORTS'),
                         (ported.replace('q O\n', 'q O\np O\n', 1), 'conflicting'), (text + '\n*PORTS\np I', 'late'),
                         (ported.replace('*P p I', '*I x:Y I'), 'no [*]P')):
            self.assertRaisesRegex(ValueError, why, pex.parse_spef_rc, bad)
        for old, new in (('1 v:1 2.0', '1 v:1 nan'), ('1 v:1 2.0', '1 v:1 inf'), ('1 v:1 2.0', '1 v:1 -2.0'),
                         ('v:2 100', 'v:2 -100'), ('v:2 100', 'v:2 1e999'), ('1 FF', '1 XF'), ('1 OHM', '0 OHM'),
                         ('v 6.0', 'v 7.0'), ('v:1 a:1', 'v:1 q:1'), ('*D_NET a', '*D_NET v'), ('*END\n*D', '*D'),
                         ('*RES\n', '*INDUC\n'), ('*R_UNIT 1 OHM\n', ''), ('1 a:1 1.0', '1 a:1 v:1 1.0')):
            self.assertIn(old, good); self.assertRaises(ValueError, pex.parse_spef_rc, good.replace(old, new, 1))
        for old, new, message in (('*RES\n', '*RES\n9 d:Z r:A 5\n', 'loop'), ('v:2 r:A', 'v:2 v:9', 'not connected'),
                                  ('*I r:A I', '*I r:A O', 'one driver'), ('*RES\n', '*RES\n9 x y 5\n', 'a resistor')):
            victim = pex.parse_spef_rc(good.replace(old, new))['v']
            self.assertRaisesRegex(ValueError, message, pex.coupling_moment, victim)
class Oracle(unittest.TestCase):  # solver output formats come from stand-in scripts; no real solver was run
    def test_missing_binary_and_stand_in_solvers(self):
        with patch.dict(os.environ):
            os.environ.pop('ZPDK45_PEX_ORACLE_BIN', None)
            for binary in (None, '/nonexistent/FasterCap'):
                self.assertRaises(pex.OracleUnavailableError, pex.run_bem_oracle, 'x.lst', oracle_bin=binary)
        seen = ((r := pex.score_extractors(None, {}))['verdict'], r['reference_source'], r['metrics']['combined_pass'])
        self.assertEqual(seen, ('UNSUPPORTED', 'none', 0))
        self.assertEqual((r['native_spef_sha256'], r['shadow_spef_sha256']), ({}, {}))
        self.assertEqual(r['oracle_provenance'], dict(source='none', oracle_kind=None, binary_sha256=None))
        faster = ('assert sys.argv[1:] == ["-b", "x.lst", "-a0.005"] and os.environ["DISPLAY"] == ""\n'
                  'assert os.environ["OMP_NUM_THREADS"] == "1"\n'
                  'print("Capacitance matrix is:\\nDimension 2 x 2\\ng1_a 3e-16 -1e-16\\ng1_g -1e-16 4e-16")')
        legacy = ('assert sys.argv[1:] == ["-lx.lst"]\n'
                  'print("CAPACITANCE MATRIX, attofarads\\n 1 2\\na%GROUP1 1 300\\n -100\\ng%GROUP1 2 -100 400\\n")')
        with tempfile.TemporaryDirectory() as work:
            (lst := Path(work, 'x.lst')).write_text('* x\n')
            for name, body in (('FasterCap', faster), ('fastcap', legacy)):
                got = pex.run_bem_oracle(lst, oracle_bin=solver(work, name, body))
                self.assertEqual(got['conductors'], ['a', 'g'])
                self.assertAlmostEqual(got['matrix_f'][0][1], -1e-16, delta=1e-28)
            self.assertRaisesRegex(RuntimeError, 'exited 3', pex.run_bem_oracle, lst,
                                   oracle_bin=solver(work, 'fail', 'sys.exit(3)'))
            for limit in (None, float('inf'), float('nan'), 0, 10 ** 400):
                with patch.object(pex.subprocess, 'run') as launch, self.assertRaisesRegex(ValueError, 'timeout_s'):
                    pex.run_bem_oracle(lst, oracle_bin=sys.executable, timeout_s=limit)
                launch.assert_not_called()
        bad = ['2 x 2\na ' + rows for rows in ('3 -1\ng -2 4', '1 -2\ng -2 1', '3 1\ng 1 4', '3 nan\ng nan 4', '3 -1')]
        bad += ['1 x 2\ng 4 -2', '1 x 1\ng 4 -2', '2\na 3 -1\ng -1 4', '2 x 2\na 3\n-1\ng -1 4']  # shape errors
        for text in (f'Dimension {rows}' for rows in bad):
            self.assertRaises(ValueError, pex.parse_maxwell, 'Capacitance matrix is:\n' + text)
    def test_convergence_gate(self):
        self.assertTrue(pex.check_oracle_convergence(102e-18, 100e-18, *GOOD[2:])['passed'])  # plate error exactly 2 %
        for index, value, key in ((0, 1.0200001e-15, 'plate_ok'), (2, 1.2e-16, 'mesh_ok'), (4, 1.2e-16, 'window_ok'),
                                  (6, [1e-16, 1e-16, 1.01e-16], 'repeat_ok')):
            result = pex.check_oracle_convergence(*GOOD[:index], value, *GOOD[index + 1:])
            self.assertEqual((result[key], result['passed']), (False, False))
        self.assertRaises(ValueError, pex.check_oracle_convergence, *GOOD[:6], [1e-16] * 2)
    def test_emitted_panels_close_each_conductor_under_both_umasks(self):
        for mask, stack in ((0o022, None), (0o002, ALIEN)):
            self.addCleanup(os.umask, os.umask(mask))
            with tempfile.TemporaryDirectory() as work:
                (out := Path(work, 'out')).mkdir(); coupon = pex.build_coupons(stack)['via_array_stack.holdout']
                lst = pex.emit_bem_coupon(coupon, out); first = contents(out)
                pex.emit_bem_coupon(coupon, out); self.assertEqual(first, contents(out))
                edges = collections.Counter(); cards = [line.split() for line in lst.read_text().splitlines()[1:]]
                for line in (q for c in cards if c[0] == 'C' for q in (out / c[1]).read_text().splitlines()[1:]):
                    _, net, *numbers = line.split(); corners = [tuple(numbers[i:i + 3]) for i in range(0, 12, 3)]
                    edges.update((net, frozenset(pair)) for pair in zip(corners, corners[1:] + corners[:1]))
                self.assertFalse([edge for edge, count in edges.items() if count % 2])
                self.assertEqual({net for net, _ in edges}, {'a', 'v', 'g'})
                self.assertEqual(sum(card[0] == 'D' for card in cards), 0 if stack is None else 7)
                pex.emit_bem_coupon(coupon, out, window_scale=2.0); wide = contents(out)  # only the window grows
                for name in (name for name in first if name.endswith('.qui')):
                    self.assertEqual(wide[name] == first[name], name.split('.')[-2][0] == 'c', name)
                self.assertRaisesRegex(ValueError, 'window_scale', pex.emit_bem_coupon, coupon, out, window_scale=0.5)
                (out / 'child').mkdir(); up = out / 'child' / '..'; Path(work, 'link').symlink_to(out)
                self.assertRaisesRegex(ValueError, 'not allowed', pex.emit_bem_coupon, coupon, up)
                self.assertRaisesRegex(ValueError, 'not allowed', pex.load_reference, up / lst.name)
                self.assertRaisesRegex(ValueError, 'not allowed', pex.run_bem_oracle, up / lst.name, oracle_bin='sh')
                self.assertRaises(ValueError, pex.emit_bem_coupon, coupon, Path(work, 'link')); out.chmod(0o777)
                self.assertRaises(ValueError, pex.emit_bem_coupon, coupon, out)
def strip(ground, couple=None, ohm=50, scale=1.0):  # {node: fF} on v; coupling goes to the middle of a wired net a
    couple, text = couple or {}, '*C_UNIT 1 FF\n*R_UNIT 1 OHM\n'
    def net(name, caps, total, step):
        res = [f'1 {name}d:Z {name}:1 {step}', f'2 {name}:1 {name}r:A {step}'] if step else []
        return '\n'.join([f'*D_NET {name} {total}', '*CONN', f'*I {name}d:Z O', f'*I {name}r:A I', '*CAP', *caps,
                          '*RES', *res, '*END', ''])
    caps = [f'1 {node} {value * scale}' for node, value in ground.items()]
    caps += [f'2 {node} a:1 {value * scale}' for node, value in couple.items()]
    text += net('v', caps, (sum(ground.values()) + sum(couple.values())) * scale, ohm)
    return text + (net('a', [], 0, ohm) if couple else '')  # the coupling is listed once, under v
MID, NEAR, FAR, ANISOTROPIC, LUMPED = 'v:1', 'vd:Z', 'vr:A', 'orientation_anisotropy', 'single_node_aggregation'
CHAIN = ('*C_UNIT 1 FF|*R_UNIT 1 OHM|*D_NET v %s|*CONN|*I n0 O|*I n%s I|*CAP|1 n%s a:1 %s|2 n%s b:1 %s|*RES|%s*END|'
         '*D_NET a 0|*CAP|1 a:1 0|*END|*D_NET b 0|*CAP|1 b:1 0|*END')
chain = lambda a, b, ohms=(10, 8, 62, 8, 12): (CHAIN % (a[1] + b[1], len(ohms), *a, *b, ''.join(  # (tap, fF)
    f'{i} n{i} n{i + 1} {ohm}|' for i, ohm in enumerate(ohms)))).replace('|', '\n')
class Orientation(unittest.TestCase):
    def test_receipt_binds_both_orientations(self):
        first = strip({MID: 13.165})
        second = '// café\r\n' + first
        receipt = pex.check_orientation_invariance(first, second)
        self.assertEqual(receipt['verdict'], 'PASS')
        self.assertEqual(validate_receipt(receipt)['metrics']['waveform_bytes_retained'], 0)
        self.assertEqual(receipt['sha256'], body_digest({k: v for k, v in receipt.items() if k != 'sha256'}))
        for angle, text in ((0, first), (90, second)):
            self.assertEqual(receipt[f'spef_{angle}deg_sha256'], hashlib.sha256(text.encode('utf-8')).hexdigest())
    def found(self, first, second, **options):
        result = pex.check_orientation_invariance(first, second, **options)
        self.assertEqual(result['verdict'], 'FAIL' if result['defects'] else 'PASS')
        return result['defects']
    def test_rotation_keeps_the_shapes_and_four_turns_return_them(self):
        def shape(boxes):  # per box: net, z, size along x and y; per pair: gap along x and y
            own = [(b[0], b[3], b[6], round(b[4] - b[1], 3), round(b[5] - b[2], 3)) for b in boxes]
            return own, [[round(max(b[i] - a[i + 3], a[i] - b[i + 3]), 3) for i in (1, 2)]
                         for a, b in itertools.combinations(boxes, 2)]
        for coupon in (*pex.COUPONS.values(), *pex.build_coupons(ALIEN).values()):
            frozen, turned = copy.deepcopy(coupon), pex.rotate_coupon_90(coupon)
            own, gaps = shape(coupon['boxes']); low = [min(box[i] for box in coupon['boxes']) for i in (1, 2)]
            self.assertEqual(shape(turned['boxes']), ([(n, a, b, y, x) for n, a, b, x, y in own],
                                                      [gap[::-1] for gap in gaps]))
            self.assertEqual([min(box[i] for box in turned['boxes']) for i in (1, 2)], [0, 0])
            for _ in range(3): turned = pex.rotate_coupon_90(turned)
            self.assertEqual((turned['boxes'], coupon), ([[b[0], *(round(v - low[i % 3] if i % 3 < 2 else v, 3)
                             for i, v in enumerate(b[1:]))] for b in coupon['boxes']], frozen))
        box = dict(boxes=[['a', 0, 0, 5, 30, 10, 9]]); two = dict(boxes=[*box['boxes'], ['v', 0, 20, 5, 4, 24, 9]])
        self.assertEqual(pex.rotate_coupon_90(box)['boxes'], [['a', 0, 0, 5, 10, 30, 9]])  # the direction: x becomes y
        self.assertEqual(pex.rotate_coupon_90(two)['boxes'], [['a', 14, 0, 5, 24, 30, 9], ['v', 0, 0, 5, 4, 4, 9]])
        fine = dict(boxes=[['a', 0, 0, 100.0625, 70.0625, 1000, 195.0625],  # off the 0.001 nm grid; z is copied
                           ['v', .1, .1 + .2, 70.0004, 70.0004, 1000.2, 80], ['w', 100, 100 / 3, 30, 1875, 875, 40]])
        with decimal.localcontext(decimal.Context(prec=3)):  # the caller's Decimal context has no say, nothing rounds
            turned = pex.rotate_coupon_90(fine)
            self.assertEqual(turned['boxes'][0], ['a', .2, 0, 100.0625, 1000.2, 70.0625, 195.0625])
            self.assertEqual(pex.rotate_coupon_90(pex.rotate_coupon_90(pex.rotate_coupon_90(turned))), fine)
        self.assertRaisesRegex(ValueError, 'finite', pex.rotate_coupon_90, dict(boxes=[['a', 0, 0, 0, 1, math.nan, 1]]))
    def test_symmetric_pair_passes_and_a_moved_or_changed_value_fails(self):
        middle = strip({MID: 13.165})
        for other in (middle, strip({MID: 13.165}, scale=1.05)): self.assertEqual(self.found(middle, other), [])
        for end in (NEAR, FAR):
            result = pex.check_orientation_invariance(middle, moved := strip({end: 13.165}))
            self.assertEqual([result['defects'], self.found(moved, middle)], [[ANISOTROPIC]] * 2)
            self.assertEqual([side['c_g_f'] for side in result['nets']['v']], [13.165e-15] * 2)
        coupled = strip({MID: 2.0}, {MID: 4.0}); self.assertEqual(self.found(coupled, coupled), [])
        for other in (strip({MID: 2.0}, {MID: 4.8}), strip({MID: 2.0}, {NEAR: 4.0}), strip({MID: 2.0}),
                      strip({MID: 2.0}, {MID: 4.0}, ohm=56), strip({MID: 6.0}, {MID: 4.0})):
            self.assertIn(ANISOTROPIC, self.found(coupled, other))
        third = '*D_NET b 0\n*CONN\n*I bd:Z O\n*I br:A I\n*RES\n1 bd:Z b:1 50\n2 b:1 br:A 50\n*END\n'
        self.assertEqual(self.found(coupled + third, coupled + third), [])
        self.assertEqual(self.found(coupled + third, coupled.replace('v:1 a:1', 'v:1 b:1') + third), [ANISOTROPIC])
        self.assertEqual(self.found(coupled, coupled + third), [ANISOTROPIC])  # a net in one file only
        self.assertEqual(self.found(middle, strip({MID: 13.9}), tolerances={'ctot_rel': 0.01}), [ANISOTROPIC])
        self.assertRaisesRegex(ValueError, 'looser', self.found, middle, middle, tolerances={'loc_abs': 0.9})
        self.assertRaisesRegex(ValueError, 'one receiver', self.found, *[middle.replace('*CAP', '*I x:A I\n*CAP')] * 2)
    def test_collapse_summed_coupling_inclusive_limits_and_equal_networks(self):
        both = lambda x, y, f=3e-15: pex._strip(100, {f'{x} a:1': f, f'{y} b:1': f})  # coupled to two nets
        apart, one, mid, lumped = both('d:Z', 'r:A'), strip({MID: 1.0}), strip({MID: 12.0}), strip({MID: 12.0}, ohm=0)
        spread, coupled = strip({NEAR: 6.0, FAR: 6.0}), strip({}, {NEAR: 3.0, MID: 3.0, FAR: 3.0})
        near, far = (chain((tap, 6), (tap, 6), (.1,) * 200) for tap in (160, 180))  # position 0.8 and 0.9, 200 steps
        parallel = one.replace('d:Z v:1 50\n', 'd:Z v:1 100\n3 v:1 vd:Z 100\n'); self.assertNotEqual(parallel, one)
        shorted = strip({MID: 6.0, 'v:9': 6.0}).replace('*RES\n', '*RES\n9 v:1 v:9 0\n')  # 0 ohm: one location
        c = lambda femto: strip({MID: 13.165}, {MID: femto})
        stub = lambda node, ohm=50: strip({node: 13.165}).replace('*RES\n', f'*RES\n3 vd:Z v:2 {ohm}\n')  # side branch
        for first, second, want in (
                (spread, strip({NEAR: 12.0}), [ANISOTROPIC, LUMPED]), (spread, lumped, [ANISOTROPIC, LUMPED]),
                (coupled, strip({}, {FAR: 9.0}), [ANISOTROPIC, LUMPED]), (spread, mid, [LUMPED]),  # same first moment
                *((apart, both(x, x), [ANISOTROPIC, LUMPED]) for x in ('d:Z', 'v:1')),  # v:1 keeps the mean position
                (strip({}, {NEAR: 3.0, FAR: 3.0}), strip({}, {MID: 6}), [LUMPED]), (mid, lumped, [ANISOTROPIC, LUMPED]),
                (chain((1, 8), (3, 7)), chain((2, 7), (4, 8)), [ANISOTROPIC]),  # each partner passes
                (both('v:1', 'v:1', .5e-20), both('v:1', 'v:1', .9e-20), [ANISOTROPIC]),  # each below the floor
                (c(2e-5), c(2.8e-5), [ANISOTROPIC]), (c(4e-6), c(9e-6), []), (stub(MID), stub('v:2'), [ANISOTROPIC]),
                (strip({MID: 1}, ohm=1e-21), strip({MID: 1}, ohm=2e-21), [ANISOTROPIC]), (*[stub('v:2', 150)] * 2, []),
                (one, strip({MID: 1.1}), []), (one, strip({MID: 1.1001}), [ANISOTROPIC]), (near, far, []),  # inclusive
                (one, parallel, []), (mid, shorted, []), (lumped, lumped, []), (*[LADDER.format(node=1)] * 2, [])):
            self.assertEqual(self.found(first, second), want, (first, second))
        for other, limit in ((far, 0.0999), (chain((1, 6), (1, 6), (16 + 1e-11, 2, 2 - 1e-11, 0, 0)), 1e-15)):
            self.assertEqual(self.found(near, other, tolerances={'loc_abs': limit}), [ANISOTROPIC])
        self.assertEqual(pex.check_orientation_invariance(*[strip({})] * 2)['verdict'], 'UNSUPPORTED')  # no capacitor
    def test_both_controls_need_a_working_check(self):
        for defects, observed in (([], 'not detected'), ([ANISOTROPIC, LUMPED], None)):  # sees nothing, flags all
            with patch.object(pex, 'check_orientation_invariance', return_value=dict(defects=defects)):
                for control in pex.run_defect_controls()[7:]:
                    self.assertEqual((control['passed'], control['measured']), (False, True))
                    self.assertEqual(control['observed'], observed or control['control_id'])
        controls = pex.run_defect_controls()[7:]
        self.assertEqual([(c['control_id'], c['passed'], c['detail']['clean_false_positives']) for c in controls],
                         [(ANISOTROPIC, True, 0), (LUMPED, True, 0)])
class LimitsPage(unittest.TestCase):
    def test_only_release_60_states_the_orientation_limit(self):
        added = '\n'.join(limits.orientation_lines()) + '\n'
        pages = {}
        for release in (*BASELINE, (6, 0)):
            with patch.object(limits, 'Projection', lambda directory: Projection(directory, selected=release)):
                pages[release] = limits.render()
        for release, digest in BASELINE.items():
            with self.subTest(release=release):
                page = pages[release]
                self.assertEqual(hashlib.sha256(page.encode('utf-8')).hexdigest(), digest)
                for phrase in ('check_orientation_invariance', ANISOTROPIC, LUMPED):
                    self.assertNotIn(phrase, page)
        self.assertEqual(pages[6, 0].count(added), 1)
        section = pages[6, 0].partition('\n## Parasitic extraction\n')[2].partition('\n##')[0]
        self.assertIn(added, section + '\n')
        for w in (ANISOTROPIC, LUMPED, '90-degree', 'release 7.0', 'both directions share'): self.assertIn(w, section)
class IsolationAndWording(unittest.TestCase):
    def test_no_checks_import(self):
        tree = ast.parse(Path(pex.__file__).read_text())
        names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
        names += [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        self.assertFalse([name for name in names if name.split('.')[0] == 'checks']); script = '''import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] == 'checks': raise AssertionError('imported ' + name)
sys.meta_path.insert(0, Block()); from generators.zprobe import pex_audit
assert [c['passed'] for c in pex_audit.run_defect_controls()] == [True] * 9
assert not [name for name in sys.modules if name.split('.')[0] == 'checks']'''
        subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, check=True, timeout=120)
    def test_python39_grammar_and_ota_wording(self):
        for name in ('generators/zprobe/pex_audit.py', 'generators/analog/ota5t_postpex.py', 'models/fit/limits.py',
                     __file__):
            ast.parse((ROOT / name).read_text(), feature_version=(3, 9))
        phrase = 'fixed-load RC sensitivity test (not layout re-extraction)'; self.assertIn(phrase, ota.__doc__)
        fields = dict(case_id='x', verdict='PASS', summary='s', levers=[], limit_ids=[], negative_controls=[])
        self.assertNotIn(phrase, ota._seal({}, **fields)['consumer_gate'])
        self.assertEqual(ota._seal({}, consumer_gate=phrase, **fields)['consumer_gate'], phrase)
