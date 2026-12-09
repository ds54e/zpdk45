# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the re-seal and both STA gates, including deliberate failures."""
from decimal import Decimal
from hashlib import sha256
from json import loads
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from tools._receipt_io import canonical as json_bytes
from tools import m2_liberty_reseal as runner
from generators.digital import reseal_liberty as reseal


class ReSealTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.inputs, self.manifest = self.root / 'inputs.json', self.root / reseal.MANIFEST_NAME
        self.sources = {}
        self.grid = dict(slews_ps=[1, 2, 4, 8, 16, 60, 120], loads_ff=[1, 2, 4, 8, 16, 64, 128],
                         max_transition_ps=120, max_load_ff=128, include_internal_power=True, include_2d_setup_hold=True)
        for role in reseal.INPUT_DIGESTS:
            self.freeze(role, json_bytes(self.grid if role.startswith('grid') else {'role': role}))

    def freeze(self, role, raw, name=None):
        (path := self.root / (name or f'{role}.json')).write_bytes(raw)
        self.sources[role] = dict(path=path.name, sha256=sha256(raw).hexdigest())
        self.inputs.write_bytes(json_bytes(self.sources))

    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', reseal.__file__, *args], capture_output=True, text=True, cwd=runner.ROOT)

    def refused(self, *args):
        self.assertRaisesRegex(SystemExit, '^2$', runner.main, list(map(str, args)))

    def test_corner_inputs_and_destination(self):
        models = copytree(runner.LIB.parent, self.root / 'models')
        out = self.root / 'corners.lib'
        with patch.object(runner, 'LIB', models / runner.LIB.name):
            out.symlink_to(self.root / 'absent')
            self.refused('corners', '--out', out)
            out.unlink()
            for path in (runner.LIB, models / 'm1_reseal_handoff.json'):
                original = path.read_bytes()
                path.write_bytes(original + b'!')
                self.refused('corners', '--out', out)
                path.write_bytes(original)
        (self.root / 'HoLdOuT').mkdir()
        with patch.object(runner, 'LIB', self.root / 'HoLdOuT/../models' / runner.LIB.name):
            self.refused('corners', '--out', out)
        variation = loads(runner.VARIATION.read_bytes()) | {'provenance': [{'holdout_touched': True}]}
        self.inputs.write_bytes(json_bytes(variation))
        with patch.object(runner, 'VARIATION', self.inputs):
            self.refused('corners', '--out', out)
        self.assertFalse(out.exists())
        self.refused('seal-manifest', '--out-dir', models)
        for kind in ('timing', 'power'):
            self.refused(kind, '--out', models, '--cell', 'INV_X1', '--corner', 'tt')

    def test_loaded_flip_flop_keeps_clock_slew_after_initialization(self):
        deck = runner.run.bench.dff_deck(True, 512, 512, 128, grid=runner.AXES)
        clock = next(s for s in runner.settled_timing_deck(deck).splitlines() if s.startswith('VCLK '))
        times = list(map(float, clock.split('PWL(')[1][:-1].split()[::2]))
        self.assertGreater(times[3] - times[2], 5e-9)
        self.assertAlmostEqual((times[-2] - times[-3]) * 1e12, 40 / .6)
    def test_incomplete_or_stale_assembly(self):
        runner.seal_manifest(self.root / 'sealed')
        args = ['assemble', '--manifest', self.root / 'sealed' / reseal.MANIFEST_NAME, '--out', self.root / 'lib',
                '--timing-dir', self.root, '--power-dir', self.root]
        self.refused(*args)
        cdl, area = runner.cell_view('INV_X1')
        piece = runner.metadata('timing', 'INV_X1', 'tt', cdl, runner.verified_inputs(None)[2])
        piece.update(v40_lib_sha256='0'*64, area_um2=area)
        (self.root / 'tt').mkdir()
        (self.root / 'tt/INV_X1.json').write_bytes(json_bytes(dict(piece, piece_sha256=sha256(json_bytes(piece)).hexdigest())))
        self.refused(*args)

    def test_seal_and_verify_live_and_refuse_tampering(self):
        self.assertEqual(self.cli('seal-inputs', self.inputs, '--out-dir', self.root).returncode, 0)
        payload = loads(original := self.manifest.read_bytes())
        self.assertEqual(digest := payload.pop('manifest_sha256'), sha256(json_bytes(payload)).hexdigest())
        self.assertEqual(original, json_bytes(dict(payload, manifest_sha256=digest)))
        self.assertEqual(payload.pop('parasitic_ownership'),
                         dict(cell_internal_pex_in_liberty=True, route_external_in_spef=True, double_counting=False))
        self.assertEqual(payload, {key: value['sha256'] for key, value in self.sources.items()})
        self.assertEqual(self.cli('verify', self.inputs, self.manifest).returncode, 0)
        self.assertEqual(self.cli('seal-inputs', self.inputs, '--out-dir', self.root).returncode, 2)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.manifest.write_bytes(original + b' ')
        self.assertEqual(self.cli('verify', self.inputs, self.manifest).returncode, 2)
        self.manifest.write_bytes(original)
        (self.root / self.sources['tech_schema_sha256']['path']).write_bytes(b'{}')
        self.assertEqual(self.cli('verify', self.inputs, self.manifest).returncode, 2)

    def test_omitting_any_frozen_input_refuses_publication(self):
        for omitted in self.sources:
            with self.subTest(omitted=omitted):
                self.inputs.write_bytes(json_bytes({k: v for k, v in self.sources.items() if k != omitted}))
                self.assert_invalid_seal(omitted)

    def assert_invalid_seal(self, reason):
        self.assertRaisesRegex(ValueError, reason, reseal.seal_inputs, self.inputs, self.root)
        self.assertFalse(self.manifest.exists())

    def test_grid_size_limits_and_features_are_validated(self):
        for patch in (dict(max_load_ff=16, loads_ff=[1, 2, 4, 8, 12, 14, 16]), dict(max_transition_ps=121),
                      dict(loads_ff=[1, 2, 128]), dict(slews_ps=[1, 2, 4, 4, 16, 60, 120]),
                      dict(include_internal_power=1), dict(include_2d_setup_hold=False)):
            with self.subTest(patch=patch):
                self.freeze('grid_7x7_spec_sha256', json_bytes(self.grid | patch))
                self.assert_invalid_seal('grid|increasing|requires')

    def test_rejects_bad_digests_and_symlink_paths(self):
        role = 'tech_schema_sha256'
        source = self.sources[role]
        (self.root / 'alias.json').symlink_to(source['path'])
        (self.root / 'alias-dir').symlink_to(self.root, target_is_directory=True)
        for changes, message in ((dict(sha256='g' * 64), '64-hex'), (dict(sha256='0' * 64), 'mismatch'),
                                 (dict(path='alias.json'), 'symlink'), (dict(path='alias-dir/' + source['path']), 'symlink')):
            self.inputs.write_bytes(json_bytes(self.sources | {role: source | changes}))
            self.assert_invalid_seal(message)

    def test_rejects_duplicate_and_nonfinite_artifact_json_with_matching_digests(self):
        artifacts = (('variation_json_sha256', 'variation.json'),
                     ('tech_schema_sha256', 'technology.json'), ('tech_schema_sha256', 'technology'))
        for role, name in artifacts:
            for raw in (b'{"nested":{"x":1,"x":2}}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e309}'):
                with self.subTest(raw=raw, name=name):
                    self.freeze(role, raw, name)
                    result = self.cli('seal-inputs', self.inputs, '--out-dir', self.root)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertRegex(result.stderr, f'{role}: (duplicate|non-finite)')
                    self.assertFalse(self.manifest.exists())

class GateTests(unittest.TestCase):
    def setUp(self):
        self.nominal = dict(path_id='p1', r_wire_over_r_drv=0.35, transition_ps=120, t_sta_nominal_ps=102, t_spice_sis_ps=100)
        self.derate = dict(path_id='p1', t_sta_early_ps=90, t_sta_late_ps=110, spice_points=[dict(t_spice_mis_ps=x) for x in (90, 110)])
        self.sequential = dict(setup_bound_ps=10, hold_bound_ps=5,
                               spice_points=[dict(setup_ps=x, hold_ps=y, spice_pass=passed)
                                             for x, y, passed in ((11, 6, True), (10, 5, True), (9, 4, False))])
        self.evidence = dict(nominal_paths=[self.nominal], derate_paths=[self.derate], setup_hold=self.sequential)

    def assert_gate_results(self, result, first, second):
        self.assertEqual((result['gate1']['passed'], result['gate2']['passed']), (first, second))

    def test_width_distribution_and_cap_use_one_sample_per_interval(self):
        self.evidence['nominal_paths'].append(dict(self.nominal, path_id='p2'))
        self.evidence['derate_paths'].append(dict(self.derate, path_id='p2', t_sta_late_ps=130,
                                                  spice_points=[dict(t_spice_mis_ps=100)]))
        result = reseal.check_gates(self.evidence, max_p95_width_pct=40)
        self.assertTrue(result['passed'])
        self.assertEqual(result['gate2']['median_interval_width_pct'], 30)
        self.assertEqual(result['gate2']['p95_interval_width_pct'], 40)
        result = reseal.check_gates(self.evidence, max_p95_width_pct=39)
        self.assert_gate_results(result, True, False)
        self.assertEqual(result['gate2']['false_optimism_count'], 0)

    def test_gate1_accuracy_and_flow_bounds_are_independent_of_gate2(self):
        self.nominal.update(t_sta_nominal_ps=102.5, transition_ps=120.01)
        result = reseal.check_gates(self.evidence, max_r_ratio=0.20)
        self.assert_gate_results(result, False, True)
        self.assertEqual({row['reason'] for row in result['gate1']['violations']},
                         {'nominal_accuracy', 'resistance_ratio', 'transition'})
        self.nominal.update(r_wire_over_r_drv=0.20, transition_ps=120, t_sta_nominal_ps=102.102, t_spice_sis_ps=100.1)
        self.assertTrue(reseal.check_gates(self.evidence, max_r_ratio=0.20)['passed'])

    def test_accuracy_bound_does_not_round_a_violation_to_equality(self):
        self.nominal['t_sta_nominal_ps'] = Decimal('102.00000000000000000000000000001')
        self.assert_gate_results(reseal.check_gates(self.evidence), False, True)

    def test_early_and_late_point_violations_each_count_once(self):
        for spice, reason in ((110.05, 'late'), (89.95, 'early')):
            with self.subTest(reason=reason):
                self.derate['spice_points'][-1]['t_spice_mis_ps'] = spice
                result = reseal.check_gates(self.evidence)
                self.assert_gate_results(result, True, False)
                self.assertEqual(result['gate2']['false_optimism_count'], 1)
                self.assertEqual(result['gate2']['timing_violations'][0]['reason'], reason)

    def test_sequential_regions_include_their_boundaries(self):
        for setup, hold, passed, count in ((12, 8, False, 1), (10, 5, False, 1), (9, 5, True, 0)):
            with self.subTest(setup=setup, hold=hold, passed=passed):
                self.sequential['spice_points'][-1] = dict(setup_ps=setup, hold_ps=hold, spice_pass=passed)
                result = reseal.check_gates(self.evidence)
                self.assertFalse(result['gate2']['passed'])
                self.assertEqual(result['gate2']['false_optimism_count'], count)

    def test_refuses_weakened_thresholds_and_missing_evidence(self):
        for options in (dict(floor_ps=3), dict(floor_ps=0.99), dict(gate1_rel_tol=0.03), dict(max_r_ratio=0.36)):
            self.assertRaises(ValueError, reseal.check_gates, self.evidence, **options)
        self.assertRaisesRegex(ValueError, 'nonempty', reseal.check_gates, self.evidence | dict(derate_paths=[]))
        self.derate['t_sta_early_ps'] = 111
        self.assertRaisesRegex(ValueError, 'exceeds', reseal.check_gates, self.evidence)

    def test_check_gates_cli_reports_pass_fail_and_refusals(self):
        evidence = Path(self.enterContext(TemporaryDirectory())) / 'evidence.json'
        command = [sys.executable, '-B', '-m', 'generators.digital.reseal_liberty', 'check-gates', str(evidence)]
        for nominal, flag, expected in ((102, [], 0), (102.5, [], 1),
                                        (102, ['--floor-ps', '3'], 2), (102, ['--gate1-rel-tol', '0.03'], 2)):
            self.nominal['t_sta_nominal_ps'] = nominal
            evidence.write_bytes(json_bytes(self.evidence))
            result = subprocess.run(command + flag, capture_output=True, text=True, cwd=runner.ROOT, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            if expected < 2:
                self.assertEqual(loads(result.stdout)['passed'], expected == 0)
        self.evidence['nominal_paths'].append(dict(self.nominal, path_id='p2'))
        evidence.write_bytes(json_bytes(self.evidence))
        result = subprocess.run(command, capture_output=True, text=True, cwd=runner.ROOT, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("derate paths missing for ['p2']", result.stderr)
