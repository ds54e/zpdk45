# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check OpenRCX diagonal tables, sealed evidence and live correlation."""

import sys
sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
from math import isclose
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from tools import _receipt_io
from tools import v22_openrcx_diagmodel as diag
from tools import v22_openrcx_rules as base


SPEF = '''\
*SPEF "ieee 1481-1999"
*DESIGN "correlation"
*DESIGN_FLOW "PIN_CAP NONE"
*DELIMITER :
*C_UNIT 1 PF
*R_UNIT 1 OHM
*NAME_MAP
*1 a
*2 b
*D_NET *1 0.003
*CONN
*P a_a I
*P a_z O
*CAP
1 a_z 0.001
2 a_z b_z 0.002
*RES
1 a_a a_z 10
*END
*D_NET *2 0.005
*CONN
*P b_a I
*P b_z O
*CAP
1 b_z 0.003
2 b_z a_z 0.002
*RES
1 b_a b_z 12
*END
'''


def _without_diagonal(data):
    return re.sub(rb'^Metal \d+ DIAGUNDER\n.*?(?=^Metal \d+ (?:OVERUNDER|RESOVER)\n)', b'',
                  data, flags=re.MULTILINE | re.DOTALL).replace(diag.ON_HEADER, diag.OFF_HEADER)


def diagmodel_rules_files(typ):
    return {file: typ if corner == 'typ' else typ + f'Corners 1 : {corner}\n'.encode()
            for corner, file in diag.CORNER_RULES.items()}


def diagmodel_report(tech, *, rules, additive_ground=False):
    """Build deterministic samples for every coupon without starting the tools."""
    def result(ground, mutual):
        return 1.0, base.Capacitance(ground * 1e-15, mutual * 1e-15)

    reports = {}
    rules_files = diagmodel_rules_files(rules)
    for corner in base.SELECTORS:
        coupons = tuple(diag._coupons(tech, corner))
        diagnostics = tuple(diag._diagnostic_coupons(tech)) if corner == 'typ' else ()
        off, on, triple, native = {}, {}, {}, {}
        for coupon in coupons:
            name = coupon.name
            responsive = name in diag.EXPECTED_RESPONSIVE[corner]
            native[name] = {}
            for index in range(len(coupon.routes)):
                key = f'{name}_n{index}'
                reference = result(5, 5 if responsive else 0)
                native[name][f'n{index}'] = reference
                off[key] = on[key] = triple[key] = reference
                if responsive:
                    ground = 7 if additive_ground else 5
                    off[key], on[key], triple[key] = result(7, 0), result(ground, 5), result(ground, 15)
        def reference(tech, factors, coupon, index):
            return native[coupon.name][f'n{index}'] if coupon.name in native else result(5, 0)

        for coupon in diagnostics:
            for index in range(len(coupon.routes)):
                key = f'{coupon.name}_n{index}'
                off[key] = on[key] = triple[key] = result(5, 0)
        with patch.object(diag, '_reference', side_effect=reference):
            rows = diag._measurements(tech, None, coupons, off, on, triple, native)
            diagnostic_rows = diag._measurements(tech, None, diagnostics, off, on, triple, {})
        reports[corner] = dict(parser_warnings=0, measurements=rows, off_rules_sha256=diag._digest(b'off'),
                               on_rules_sha256=diag._digest(rules_files[diag.CORNER_RULES[corner]]),
                               triple_rules_sha256=diag._digest(b'triple'),
                               openroad_diag_scope=dict(diagnostic_coupons=diag._diagnostic_scope(
                                   diagnostics, diagnostic_rows)),
                               **diag._corner_verdict(rows, diag._responsive_pairs(rows, corner)))
    return dict(openroad_version='fixture', extraction_version='2.0', corners=reports, **diag._verdict(reports))


class UnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = base._inputs()
        cls.tech = base._technology(cls.raw)
        cls.factors = base._corner(cls.raw, 'typ')
        cls.plane = {section: base.Capacitance(1e-10, 0 if section.gap is None else 1e-11)
                     for section in base._sections(cls.tech)}
        cls.diagonal = {section: 1e-10 / (index + 1) for row in diag._sections(cls.tech)
                        for index, section in enumerate(row)}
        cls.off, cls.on, cls.manifest = diag._models(cls.raw, cls.tech, 'typ', ((cls.plane, 0), (cls.diagonal, 0)))

    def test_exact_plane_and_via_tables(self):
        self.assertEqual(self.off, _without_diagonal(self.on))
        self.assertEqual(base._parse_rules(self.off, 10).corner, 'typ')
        pairs = {(int(a), int(b)) for a, b in re.findall(rb'^Metal (\d+) DIAGUNDER (\d+)$', self.on, re.M)}
        self.assertEqual(pairs, {(a, b) for b in range(2, 11) for a in range(1, b)})

    def test_diagonal_geometry_and_corner_scale(self):
        rows = list(diag._sections(self.tech))
        self.assertEqual(len(rows), 45 * len(base.WIDTH_FACTORS))
        for row in rows:
            zero, pitch, twice, five, isolated = row
            self.assertEqual((zero.offset, twice.offset, five.offset, isolated.offset),
                             (0, 2 * pitch.offset, 5 * pitch.offset, base.ISOLATED_UM * base.NM_PER_UM))
            axis = [diag._table_distance(section) for section in row]
            self.assertEqual(axis, sorted(set(axis)))
        for corner in base.SELECTORS:
            _, on, _ = diag._models(self.raw, self.tech, corner, ((self.plane, 0), (self.diagonal, 0)))
            line = re.search(rb'^Metal 1 DIAGUNDER 2\nDIST[^\n]*\n([^\n]*)', on, re.M)[1]
            offset, same_layer, coupling, resistance = map(float, line.split())
            expected = 1e-10 * float(base._corner(self.raw, corner).interconnect_c_multiplier)
            self.assertEqual((offset, same_layer, resistance), (0, 0, 0))
            self.assertAlmostEqual(coupling / base.FF_PER_NM_PER_F_PER_M / expected, 1.0)

    def test_threefold_changes_only_diagonal_capacitance(self):
        changed = diag._triple_diagunder(self.on)
        self.assertEqual(_without_diagonal(changed), self.off)
        differing = [(before.split(), after.split()) for before, after in zip(
            self.on.splitlines(), changed.splitlines(), strict=True) if before != after]
        self.assertEqual(len(differing), len(self.diagonal))
        for before, after in differing:
            self.assertEqual(before[:2] + before[3:], after[:2] + after[3:])
            self.assertEqual(float(after[2]), 3 * float(before[2]))

    def test_falling_capacitance_required(self):
        diag._require_decay((4, 3, 1, 0))
        for bad in ((4, 3, 3), (2, 4), (1, -1), (float('nan'), 0), (float('inf'), 0)):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'strictly decrease'):
                diag._require_decay(bad)

    def test_spef_coupling_and_unit_conversion(self):
        data = diag._read_live_spef(SPEF, {'a': {'b'}, 'b': {'a'}})
        self.assertAlmostEqual(data['a'][0], 10)
        self.assertAlmostEqual(data['b'][0], 12)
        self.assertAlmostEqual(data['a'][1].total * 1e15, 3)
        self.assertAlmostEqual(data['b'][1].total * 1e15, 5)
        self.assertAlmostEqual(data['a'][1].mutual * 1e15, 2)
        self.assertEqual(data['a'][1].mutual, data['b'][1].mutual)
        for changed in (SPEF.replace('b_z a_z 0.002', 'b_z a_z 0.003').replace('*2 0.005', '*2 0.006'),
                        SPEF.replace('a_z b_z', 'a_z other_z'), SPEF.replace('*1 0.003', '*1 0.300')):
            with self.assertRaises(ValueError):
                diag._read_live_spef(changed, {'a': {'b'}, 'b': {'a'}})

    def test_reduced_ground_passes_total_gate(self):
        def quantities(ground, mutual):
            return diag._quantities((1, base.Capacitance(ground * 1e-15, mutual * 1e-15)))

        refs = dict(fvm=quantities(5, 5), native=quantities(15, 5))

        def measured(ground, mutual):
            return diag._comparison((1, base.Capacitance(ground * 1e-15, mutual * 1e-15)), refs)

        for ground, expected, outcome in ((7, 1, 'negative_binary_additive_cgnd'), (5, 0, 'qualified')):
            with self.subTest(ground=ground):
                net = dict(off=measured(7, 0), on=measured(ground, 5), **refs)
                gates = diag._interlayer_gates({'pair': {'nets': {'n0': net}}}, ['pair'])
                self.assertEqual(gates['native_fvm_disjoint_total_windows'], ['pair_n0'])
                report = dict(baseline_failures=[], live_controls={}, **gates)
                verdict = diag._verdict({'typ': report})
                self.assertEqual(verdict, dict(status=expected, total_cap_gate_status=expected,
                                               mutual_cap_gate_status=0, qualification_outcome=outcome))

        off = measured(7, 0)
        self.assertTrue(diag._total_gate(measured(5.9999, 5), off))
        self.assertFalse(diag._total_gate(measured(6.0001, 5), off))
        self.assertFalse(diag._total_gate(measured(5, 5), measured(10, 0)))

    def test_zero_reference_mutual_retains_absolute_error(self):
        values = diag._quantities((1, base.Capacitance(2e-15, 0)))
        comparison = diag._comparison((1, base.Capacitance(2e-15, 1e-15)), {'native': values})
        self.assertIsNone(comparison['signed_error_pct']['native']['c_c_F'])
        self.assertEqual(comparison['c_c_error_F']['native'], 1e-15)

    def test_silenced_responsive_pair_refuses_qualification(self):
        for corner in base.SELECTORS:
            rows = {name: dict(context='inter_layer', diagunder_sensitive=True)
                    for name in diag.EXPECTED_RESPONSIVE[corner]}
            self.assertEqual(diag._responsive_pairs(rows, corner), sorted(rows))
            rows['m1_m2_0p']['diagunder_sensitive'] = False
            with self.subTest(corner=corner), self.assertRaisesRegex(ValueError, "missing \\['m1_m2_0p'\\]"):
                diag._responsive_pairs(rows, corner)

    def test_strict_json_probes_detect_a_lenient_parser(self):
        payload = {**diagmodel_rules_files(self.on), diag.MANIFEST: diag._json_bytes(self.manifest)}
        evidence = diag._seal_receipt(payload, diagmodel_report(self.tech, rules=self.on))
        with patch.object(diag, 'strict_json', side_effect=lambda raw, label: json.loads(raw)):
            hardening = diag._file_controls(payload, evidence)['hardening_probes']
        self.assertFalse(hardening['passed'])
        self.assertEqual(hardening['status'], 0)
        self.assertEqual({name for name, status in hardening['probes'].items() if status != 2},
                         {'duplicate_key', 'nonfinite', 'invalid_utf8'})

    def test_private_receipt_and_tamper_refusal(self):
        payload = {**diagmodel_rules_files(self.on), diag.MANIFEST: diag._json_bytes(self.manifest)}
        expected = diagmodel_report(self.tech, rules=self.on, additive_ground=True)
        self.assertEqual(expected['qualification_outcome'], 'negative_binary_additive_cgnd')
        evidence = diag._seal_receipt(payload, expected)
        controls = diag._file_controls(payload, evidence)
        self.assertEqual(controls['stale_manifest_digest'], {'status': 2, 'passed': True})
        self.assertTrue(controls['hardening_probes']['passed'])
        with TemporaryDirectory() as name:
            out = Path(name) / 'receipt'
            with diag.stage_output(out) as stage:
                diag._publish(stage, {**payload, diag.RECEIPT: evidence})
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
            self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in out.iterdir()}, {0o600})
            with redirect_stdout(StringIO()):
                self.assertEqual(diag.main(['verify', '--receipt', str(out)]), 1)
            (out / diag.RULES).write_bytes(self.on + b'\n')
            with redirect_stderr(StringIO()) as error:
                self.assertEqual(diag.main(['verify', '--receipt', str(out)]), 2)
            self.assertIn('stale_manifest_digest', error.getvalue())

    def test_publication_refuses_symlink_ancestor_and_nonprivate_group(self):
        with TemporaryDirectory() as name:
            work = Path(name)
            parent = work / 'parent'
            parent.mkdir(mode=0o700)
            alias = work / 'alias'
            alias.symlink_to(parent, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'Symlink'):
                with diag.stage_output(alias / '..' / 'output'):
                    self.fail('publication reached a symlink ancestor')
            parent.chmod(0o770)
            with patch.object(_receipt_io, 'private_group', return_value=False):
                with self.assertRaisesRegex(ValueError, 'group is not a private user group'):
                    with diag.stage_output(parent / 'output'):
                        self.fail('publication reached a group-writable parent')
            self.assertEqual(list(parent.iterdir()), [])

    def test_cli_seal_deterministic_across_hash_seeds(self):
        fixture = '''\
from tools.v22_openrcx_diagmodel import _seal_receipt
payload = {name: name.encode() for name in {'receipt-rules', 'manifest'}}
print(_seal_receipt(payload, {'measurements': {key: len(key) for key in {'a', 'ab', 'abc'}}}).decode())
'''
        results = []
        for seed in ('1', '42'):
            result = subprocess.run([sys.executable, '-B', '-c', fixture], cwd=base.ROOT, check=True,
                                    env=single_thread_env(extra={'PYTHONHASHSEED': seed}), capture_output=True,
                                    timeout=30)
            results.append(result.stdout)
        self.assertEqual(*results)

    def test_tool_error_is_refusal(self):
        with patch.object(diag, '_correlate', side_effect=ValueError('planted OpenROAD parser error')):
            with TemporaryDirectory() as name, redirect_stderr(StringIO()) as error:
                out = Path(name) / 'receipt'
                self.assertEqual(diag.main(['capture', '--out', str(out)]), 2)
                self.assertFalse(out.exists())
                self.assertIn('planted OpenROAD parser error', error.getvalue())

    def test_fast_mode_set_after_import_skips_live_capture(self):
        live = LiveTests('test_live_three_corner_capture')
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE': 'fast'}), patch.object(diag, 'capture') as capture:
            with self.assertRaises(unittest.SkipTest):
                live.test_live_three_corner_capture()
        capture.assert_not_called()


class ReceiptVerdictTests(unittest.TestCase):
    def setUp(self):
        raw = base._inputs()
        rules = b'Extraction Rules for OpenRCX\n\nDIAGMODEL ON\nMetal 1 DIAGUNDER\n'
        manifest = dict(schema_version=1, corner='typ', openrcx_rules_sha256=diag._digest(rules),
                        diagunder_mesh_convergence_max_pct=0.1, base_mesh_convergence_max_pct=0.1,
                        **{f'{name}_sha256': diag._digest(data) for name, data in raw.items()})
        self.payload = {**diagmodel_rules_files(rules), diag.MANIFEST: diag._json_bytes(manifest)}
        self.report = diagmodel_report(base._technology(raw), rules=rules)
        self.assertEqual((self.report['status'], self.report['qualification_outcome']), (0, 'qualified'))
        self.out = Path(self.enterContext(TemporaryDirectory())) / 'receipt'

    def capture_fixture(self, *, run_controls=False):
        with patch.object(diag, '_correlate', return_value=(self.payload, deepcopy(self.report))):
            receipt = diag.capture(self.out, run_controls=run_controls)
        return {key: receipt[key] for key in (*self.report, 'controls') if key in receipt}

    def assert_resealed_refusal(self, record, message):
        (self.out / diag.RECEIPT).write_bytes(diag._seal_receipt(self.payload, record))
        with self.assertRaisesRegex(ValueError, message):
            diag.verify_receipt(self.out)

    def assert_verify_cli_refusal(self, message):
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(diag.main(['verify', '--receipt', str(self.out)]), 2)
        self.assertRegex(error.getvalue(), message)

    def test_receipt_accepts_zero_ground_native_sample_with_positive_coupling(self):
        net = self.report['corners']['typ']['measurements']['m2_m3_0p']['nets']['n1']
        native = net['native']
        native.update(c_gnd_F=0.0, c_c_F=native['c_total_F'])
        refs = {model: net[model] for model in ('fvm', 'native')}
        for model in ('off', 'on', 'triple'):
            net[model] = diag._comparison(diag._sample_result(net[model], model), refs)
        record = self.capture_fixture()
        self.assertEqual(diag.verify_receipt(self.out)['corners']['typ'], record['corners']['typ'])

        rejected = record['corners']['typ']['measurements']['m2_m3_0p']['nets']['n1']['native']
        for ground, mutual in ((-1e-15, native['c_c_F']), (0.0, 0.0)):
            with self.subTest(ground=ground, mutual=mutual):
                rejected.update(c_gnd_F=ground, c_c_F=mutual, c_total_F=ground + mutual)
                self.assert_resealed_refusal(record, 'native resistance or capacitance')

    def test_capture_validation_failure_does_not_publish(self):
        net = self.report['corners']['typ']['measurements']['m2_m3_0p']['nets']['n1']
        net['native'].update(c_gnd_F=0.0, c_c_F=0.0, c_total_F=0.0)
        for run_controls in (False, True):
            with self.subTest(run_controls=run_controls):
                with self.assertRaisesRegex(ValueError, 'native resistance or capacitance'):
                    self.capture_fixture(run_controls=run_controls)
                self.assertEqual(list(self.out.parent.iterdir()), [])

    def test_receipt_rejects_resealed_zero_ground_non_native_samples(self):
        record = self.capture_fixture()
        typ = record['corners']['typ']
        measurements = typ['measurements']
        diagnostics = typ['openroad_diag_scope']['diagnostic_coupons']
        for rows, label, coupon, model in (
                (measurements, 'typ', 'm2_m3_0p', 'on'),
                (measurements, 'typ', 'm2_m3_0p', 'fvm'),
                (diagnostics, 'typ diagnostic_coupons', 'm1_m2_crossing', 'on'),
                (diagnostics, 'typ diagnostic_coupons', 'm1_m2_offset_45nm', 'fvm')):
            with self.subTest(scope=label, model=model):
                sample = rows[coupon]['nets']['n1'][model]
                original = sample.copy()
                sample.update(c_gnd_F=0.0, c_c_F=sample['c_total_F'])
                message = f'sample {label}/{coupon}/n1/{model} resistance or capacitance'
                self.assert_resealed_refusal(record, message)
                self.assert_verify_cli_refusal(message)
                sample.update(original)

    def test_receipt_rejects_resealed_diagnostic_coupon_samples(self):
        record = self.capture_fixture()
        coupons = record['corners']['typ']['openroad_diag_scope']['diagnostic_coupons']
        sample = coupons['m1_m2_crossing']['nets']['n1']['on']
        total = sample['c_total_F']
        for field, value in (('c_total_F', '1e-15'), ('r_ohm', True), ('c_gnd_F', -total),
                             ('c_c_F', -total), ('c_total_F', 0), ('c_total_F', 2 * total)):
            with self.subTest(field=field, value=value):
                original = sample[field]
                sample[field] = value
                self.assert_resealed_refusal(record, 'sample typ diagnostic_coupons/')
                self.assert_verify_cli_refusal('sample typ diagnostic_coupons/')
                sample[field] = original

        # A nonfinite number has no canonical encoding, so seal its raw JSON body.
        sample['c_total_F'] = 'nonfinite sample'
        body = dict(schema_version=1, files={key: diag._digest(data) for key, data in self.payload.items()}, **record)
        raw_body = diag._json_bytes(body).replace(b'"nonfinite sample"', b'1e999')
        sealed = diag._json_bytes({**body, 'receipt_sha256': diag._digest(raw_body)})
        (self.out / diag.RECEIPT).write_bytes(sealed.replace(b'"nonfinite sample"', b'1e999'))
        with self.assertRaisesRegex(ValueError, 'Nonfinite JSON number'):
            diag.verify_receipt(self.out)
        self.assert_verify_cli_refusal('Nonfinite JSON number')

    def test_receipt_rejects_resealed_on_rules_digests(self):
        record = self.capture_fixture()
        for corner in diag.CORNER_RULES:
            with self.subTest(corner=corner):
                report = record['corners'][corner]
                original = report['on_rules_sha256']
                report['on_rules_sha256'] = '0' * 64
                message = f'{corner} on_rules_sha256 disagrees with bundled rules'
                self.assert_resealed_refusal(record, message)
                self.assert_verify_cli_refusal(message)
                report['on_rules_sha256'] = original

    def test_receipt_rejects_resealed_raw_gate_changes(self):
        report = self.capture_fixture()
        net = report['corners']['typ']['measurements']['m1_m2_0p']['nets']['n0']
        net['on']['signed_error_pct']['fvm']['c_total_F'] = 20.0
        self.assert_resealed_refusal(report, 'signed_error_pct disagrees')

        # Change the capacitance and both signed errors together, leaving the gate verdict stale.
        measured = base.Capacitance(net['off']['c_gnd_F'], net['on']['c_c_F'])
        net['on'] = diag._comparison((net['on']['r_ohm'], measured), {model: net[model] for model in ('fvm', 'native')})
        self.assert_resealed_refusal(report, 'total_cap_gate_status disagrees')
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(diag.main(['verify', '--receipt', str(self.out)]), 2)
        self.assertIn('total_cap_gate_status disagrees', error.getvalue())
        corner = report['corners']['typ']
        corner.update(diag._interlayer_gates(corner['measurements'], corner['responsive_pairs']))
        self.assert_resealed_refusal(report, 'receipt status disagrees')

    def test_receipt_rejects_resealed_gate_summaries(self):
        report = self.capture_fixture()
        for key, value in (('total_cap_gate_status', 1), ('mutual_cap_gate_status', 1),
                           ('qualification_outcome', 'negative_binary_additive_cgnd'), ('status', 1),
                           ('mutual_cap_gate_status', False)):
            with self.subTest(key=key, value=value):
                self.assert_resealed_refusal({**report, key: value}, f'{key} disagrees')
        report['corners']['max']['baseline_failures'] = ['unobserved failure']
        self.assert_resealed_refusal(report, 'baseline_failures disagrees')

    def test_receipt_rejects_resealed_control_inconsistencies(self):
        record = self.capture_fixture(run_controls=True)
        self.assertEqual(record['status'], 0)
        self.assertTrue(all(control['passed'] is True for control in record['controls'].values()))
        live = 'corrupted_diagunder_live'
        for path, value, message in (
                (('controls', live, 'passed'), False, live),
                (('controls', live, 'passed'), 1, live),
                (('controls', live, 'corners', 'typ', 'passed'), False, live),
                (('corners', 'typ', 'live_controls', live, 'passed'), False, 'live_controls'),
                (('controls', 'hardening_probes', 'probes', 'duplicate_key'), 0, 'hardening_probes'),
                (('controls', 'stale_manifest_digest'), {'status': 0, 'passed': False}, 'status disagrees')):
            with self.subTest(path=path, value=value):
                altered = deepcopy(record)
                current = altered
                for key in path[:-1]:
                    current = current[key]
                current[path[-1]] = value
                self.assert_resealed_refusal(altered, message)
        stale = record['controls']['stale_manifest_digest']
        stale.update(status=0, passed=False)
        record.update(status=1, qualification_outcome='failed_diagnostic_checks')
        (self.out / diag.RECEIPT).write_bytes(diag._seal_receipt(self.payload, record))
        self.assertEqual(diag.verify_receipt(self.out)['status'], 1)

    def test_receipt_rejects_resealed_malformed_corners_and_samples(self):
        record = self.capture_fixture()
        corners = record['corners']
        missing_min = {key: value for key, value in corners.items() if key != 'min'}
        cases = (('list', [], 'corners fields'), ('missing', missing_min, 'corners fields'),
                 ('extra', {**corners, 'extra': corners['typ']}, 'corners fields'),
                 ('malformed', {**corners, 'min': []}, 'Invalid DIAGMODEL min report'))
        for name, value, message in cases:
            with self.subTest(case=name):
                self.assert_resealed_refusal({**record, 'corners': value}, message)
        rows = corners['typ']['measurements']
        coupon = rows.pop('m1_isolated')
        self.assert_resealed_refusal(record, 'typ measurements fields')
        rows['m1_isolated'] = coupon
        sample = coupon['nets']['n0']['on']
        for bad in ('1.0', True, None, 10**400):
            with self.subTest(bad=bad):
                sample['r_ohm'] = bad
                self.assert_resealed_refusal(record, 'sample .*quantities|sample metrics')
        sample.pop('r_ohm')
        self.assert_resealed_refusal(record, 'sample .*quantities')
        # JSON cannot canonically encode nonfinite numbers. Hash the raw body with an overflowing literal.
        sample['r_ohm'] = 'nonfinite sample'
        body = dict(schema_version=1, files={key: diag._digest(data) for key, data in self.payload.items()}, **record)
        raw_body = diag._json_bytes(body).replace(b'"nonfinite sample"', b'1e999')
        sealed = diag._json_bytes({**body, 'receipt_sha256': diag._digest(raw_body)})
        (self.out / diag.RECEIPT).write_bytes(sealed.replace(b'"nonfinite sample"', b'1e999'))
        with self.assertRaisesRegex(ValueError, 'Nonfinite JSON number'):
            diag.verify_receipt(self.out)


class DiagSweepShardTests(unittest.TestCase):
    def setUp(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('diagonal FVM sweep is skipped in fast test mode')

    def check_shard(self, index):
        tech = base._technology(base._inputs())
        sections = tuple(section for row in diag._sections(tech) for section in row)
        values, delta = diag.solve_diag_sweep_shard(tech, index)
        self.assertEqual(tuple(values), sections[index::diag.DIAG_SWEEP_SHARDS])
        self.assertLessEqual(delta, base.MAX_MESH_DELTA)

    def test_diag_sweep_shard_0(self):
        self.check_shard(0)

    def test_diag_sweep_shard_1(self):
        self.check_shard(1)

    def test_diag_sweep_shard_2(self):
        self.check_shard(2)

    def test_diag_sweep_shard_3(self):
        self.check_shard(3)


class SweepStoreTests(unittest.TestCase):
    def test_diagonal_sweep_preserves_exact_values_and_checks_decay(self):
        local = diag._diagonal_sweep_local
        local.cache_clear()
        self.addCleanup(local.cache_clear)
        tech = base._technology(base._inputs())
        series = (next(diag._sections(tech)),)

        def exact(result):
            values, delta = result
            return [(section, cap.hex()) for section, cap in values.items()], delta.hex()

        with (TemporaryDirectory() as name, patch.dict(os.environ),
              patch.object(diag, '_sections', return_value=series),
              patch.object(diag, 'ProcessPoolExecutor', side_effect=AssertionError('unexpected process pool'))):
            os.environ.pop(base.SWEEP_STORE_ENV, None)
            with patch.object(diag, 'job_budget', return_value=2):
                direct = exact(diag._diagonal_sweep(tech))
            os.environ[base.SWEEP_STORE_ENV] = name
            diag.solve_diag_sweep_shard(tech, 0)
            self.assertEqual(exact(diag._diagonal_sweep(tech)), direct)
            with patch.object(diag, '_qualify_capacitance', side_effect=AssertionError('unexpected solve')):
                self.assertEqual(exact(diag._diagonal_sweep(tech)), direct)
                key = base._sweep_cache_key(tech, series[0], extra_paths=(Path(diag.__file__),))
                shard = Path(name) / key / 'diag-01-of-04.json'
                rows = json.loads(shard.read_bytes())
                rows[0][1] = float.fromhex(direct[0][0][1])
                shard.write_text(json.dumps(rows), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'strictly decrease'):
                    diag._diagonal_sweep(tech)

    def test_diagonal_sweep_recomputes_for_doubled_dielectrics(self):
        tech = base._technology(base._inputs())
        scaled_tech = replace(tech, bands=tuple((low, high, 2 * eps) for low, high, eps in tech.bands))
        sample = next(diag._sections(tech))[0]
        with (TemporaryDirectory() as name, patch.dict(os.environ, {base.SWEEP_STORE_ENV: name}),
              patch.object(diag, '_sections', return_value=((sample,),))):
            original, _ = diag.solve_diag_sweep_shard(tech, 0, shard_count=1)
            scaled, _ = diag._diagonal_sweep(scaled_tech, shard_count=1)
            with patch.object(diag, '_qualify_capacitance', side_effect=AssertionError('unexpected solve')):
                self.assertEqual(diag._diagonal_sweep(tech, shard_count=1)[0], original)
                self.assertEqual(diag.solve_diag_sweep_shard(scaled_tech, 0, shard_count=1)[0], scaled)
            self.assertEqual(len(list(Path(name).iterdir())), 2)
        self.assertTrue(isclose(scaled[sample], 2 * original[sample]))

    def test_refuses_zero_mutual_capacitance_for_diagonal_geometry(self):
        tech = base._technology(base._inputs())
        series = (next(diag._sections(tech)),)
        with (TemporaryDirectory() as name, patch.dict(os.environ, {base.SWEEP_STORE_ENV: name}),
              patch.object(diag, '_sections', return_value=series)):
            diag.solve_diag_sweep_shard(tech, 0, shard_count=1)
            key = base._sweep_cache_key(tech, series[0], extra_paths=(Path(diag.__file__),))
            shard = Path(name) / key / 'diag-00-of-01.json'
            rows = json.loads(shard.read_bytes())
            rows[-1][1] = 0.0
            shard.write_text(json.dumps(rows), encoding='utf-8')
            with (patch.object(diag, '_qualify_capacitance', side_effect=AssertionError('unexpected solve')),
                  self.assertRaisesRegex(ValueError, 'Invalid OpenRCX sweep shard row')):
                diag._diagonal_sweep(tech, shard_count=1)

    def test_fast_mode_set_after_import_skips_all_diagonal_shards(self):
        with (patch.dict(os.environ, {'ZPDK45_TEST_MODE': 'fast'}),
              patch.object(diag, 'solve_diag_sweep_shard') as solve):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(DiagSweepShardTests)
            result = unittest.TestResult()
            suite.run(result)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(len(result.skipped), diag.DIAG_SWEEP_SHARDS)
        solve.assert_not_called()


class LiveTests(unittest.TestCase):
    def test_live_three_corner_capture(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('live OpenROAD/FVM capture is skipped in fast test mode')
        work = Path(self.enterContext(TemporaryDirectory(prefix='openrcx-diagmodel-test-')))
        out = work / 'receipt'
        with redirect_stdout(StringIO()) as capture:
            self.assertEqual(diag.main(['capture', '--out', str(out), '--run-controls']), 1)
        receipt = diag.verify_receipt(out)
        with redirect_stdout(StringIO()) as verify:
            self.assertEqual(diag.main(['verify', '--receipt', str(out)]), 1)
        self.assertEqual(capture.getvalue(), verify.getvalue())
        for record in (json.loads(capture.getvalue()), receipt):
            self.assertEqual(record['status'], 1)
            self.assertEqual(record['total_cap_gate_status'], 1)
            self.assertEqual(record['mutual_cap_gate_status'], 0)
            self.assertEqual(record['qualification_outcome'], 'negative_binary_additive_cgnd')

        controls = receipt['controls']
        self.assertEqual({name: control['status'] for name, control in controls.items()},
                         dict(corrupted_diagunder_live=1, diagmodel_off_regression_control=1,
                              stale_manifest_digest=2, hardening_probes=2))
        self.assertTrue(all(control['passed'] for control in controls.values()))

        for corner, result in receipt['corners'].items():
            with self.subTest(corner=corner):
                self._check_corner(corner, result)
        self._check_diagnostic_coupons(receipt['corners']['typ'])
        self._check_table_physics(out)

    def _check_corner(self, corner, result):
        self.assertEqual(result['parser_warnings'], 0)
        self.assertEqual(result['baseline_failures'], [])
        self.assertEqual(result['mutual_cap_gate_status'], 0)
        self.assertEqual(result['mutual_cap_failures'], [])
        self.assertEqual(result['total_cap_gate_status'], 1)
        self.assertTrue(result['total_cap_failures'])
        self.assertEqual(result['total_cap_failures'], result['additive_ground_nets'])
        rows = result['measurements']
        responsive = {name for name, row in rows.items()
                      if row['context'] == 'inter_layer' and row['diagunder_sensitive']}
        self.assertEqual(responsive, diag.EXPECTED_RESPONSIVE[corner])
        self.assertEqual(result['responsive_pairs'], sorted(responsive))

        for name, row in rows.items():
            with self.subTest(coupon=name):
                for net in row['nets'].values():
                    self._check_net(row['context'], name in responsive, net)
        probe = result['live_controls']['corrupted_diagunder_live']
        self.assertTrue(probe['passed'])
        for key in ('sensitive_nets', 'nominal_gate_passed_nets', 'gate_failed_nets'):
            self.assertEqual(probe[key], 2 * len(responsive))
        for ratio in probe['mutual_ratio']:
            self.assertTrue(isclose(ratio, 3, rel_tol=diag.SENSITIVITY_REL))
        for bias in probe['triple_fvm_mutual_error_pct']:
            self.assertAlmostEqual(bias, 200, delta=6.01)
        off_control = result['live_controls']['diagmodel_off_regression_control']
        self.assertTrue(off_control['passed'])
        for bias in off_control['worst_fvm_c_total_error_pct'].values():
            self.assertLessEqual(bias, -14)

    def _check_net(self, context, responsive, net):
        for model in ('fvm', 'native', 'on', 'off', 'triple'):
            cap = net[model]
            self.assertGreater(cap['c_total_F'], 0)
            self.assertGreaterEqual(cap['c_c_F'], 0)
            self.assertAlmostEqual(cap['c_total_F'] * 1e15, (cap['c_gnd_F'] + cap['c_c_F']) * 1e15)
        off, on, triple = (net[model] for model in ('off', 'on', 'triple'))
        if context in ('isolated', 'same_layer'):
            self.assertEqual(on, off)
        if context in ('isolated', 'via'):
            for error in on['signed_error_pct'].values():
                self.assertLessEqual(abs(error['r_ohm']), 1)
                self.assertLessEqual(abs(error['c_total_F']), 10)
        if context == 'via':
            self.assertLessEqual(abs(base._bias(on['r_ohm'], off['r_ohm'])), 1)
            self.assertLessEqual(abs(base._bias(on['c_total_F'], off['c_total_F'])), 10)
            self.assertEqual(on['c_c_F'], 0)
        if responsive:
            self.assertLessEqual(abs(on['signed_error_pct']['fvm']['c_c_F']), 2)
            self.assertGreater(abs(triple['signed_error_pct']['fvm']['c_c_F']), 2)
            self.assertTrue(isclose(triple['c_c_F'] / on['c_c_F'], 3, rel_tol=diag.SENSITIVITY_REL))
            self.assertTrue(isclose(on['c_gnd_F'], off['c_gnd_F'], rel_tol=diag.SENSITIVITY_REL,
                                    abs_tol=diag.SENSITIVITY_F))

    def _check_diagnostic_coupons(self, typ):
        scope = typ['openroad_diag_scope']['diagnostic_coupons']
        for offset in (45, 50, 55, 60, 65, 70, 75, 80):
            row = scope[f'm1_m2_offset_{offset}nm']
            self.assertEqual(row['offset_nm'], offset)
            self.assertEqual(row['projected_overlap_nm'], max(0, sum(row['widths_nm']) / 2 - offset))
        self.assertGreater(scope['m1_m2_wider_upper']['widths_nm'][1], scope['m1_m2_offset_60nm']['widths_nm'][1])
        self.assertEqual(scope['m1_m2_crossing']['crossing_angle_degrees'], 90)
        self.assertEqual(set(typ['known_binary_limitations']['diagnostic_no_measurable_response']),
                         {name for name, row in scope.items() if not row['diagunder_sensitive']})
        for row in scope.values():
            self.assertEqual(set(row['nets']), {'n0', 'n1'})
            for net in row['nets'].values():
                for model in ('off', 'on', 'triple'):
                    self.assertGreater(net[model]['c_total_F'], 0)
                    self.assertGreaterEqual(net[model]['c_c_F'], 0)

    def _check_table_physics(self, out):
        raw = base._inputs()
        tech = base._technology(raw)
        sweeps = diag._sweeps(tech)
        values, maximum = sweeps[1]
        self.assertGreater(maximum, 0)
        self.assertLessEqual(maximum, 1)
        self.assertEqual(len(values), 45 * len(base.WIDTH_FACTORS) * 5)
        off, expected, manifest = diag._models(raw, tech, 'typ', sweeps)
        actual = (out / diag.RULES).read_bytes()
        self.assertEqual(actual, expected)
        self.assertEqual(_without_diagonal(actual), off)
        self.assertEqual((out / diag.MANIFEST).read_bytes(), diag._json_bytes(manifest))
        for row in diag._sections(tech):
            diag._require_decay(tuple(values[section] for section in row))
        for a, b in ((1, 2), (1, 3), (8, 10)):
            sample, = (s for s in values if (s.lower, s.upper, s.offset) == (a, b, 0)
                       and s.lower_width == tech.metals[a - 1].widths[0])
            independent = diag._field(tech, sample, 24)[0].mutual
            self.assertLessEqual(abs(base._bias(values[sample], independent)), 1.0)
