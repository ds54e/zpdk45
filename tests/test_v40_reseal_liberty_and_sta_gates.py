# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the re-seal and both STA gates, including deliberate failures."""
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from json import loads
from math import nextafter
import os
from pathlib import Path
import re
from shutil import copytree, which
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from checks.digital.paths.physical import Wire, read_spef
from checks.digital.paths.wire_spef import append_wires, header, merge_spef, net_rows, write_clock_spef
from generators.klayout.manifest import executable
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

    def test_extensionless_rc_rules_reject_nested_holdout_marker(self):
        role = 'rcx_2p5d_rules_sha256'
        self.freeze(role, json_bytes(dict(metadata=[dict(holdout_touched=True)])), 'rules')
        self.assert_invalid_seal(f'{role}: holdout_touched')

    def test_manifest_confines_paths_and_excludes_holdout(self):
        role = 'tech_schema_sha256'
        source = self.sources[role]
        raw = (self.root / source['path']).read_bytes()
        outside = Path(self.enterContext(TemporaryDirectory()))
        (outside / 'tech.json').write_bytes(raw)
        (self.root / 'outside').symlink_to(outside, target_is_directory=True)
        (self.root / 'nested/HoLdOuT').mkdir(parents=True)
        (self.root / 'nested/HoLdOuT/tech.json').write_bytes(raw)
        for path, reason in ((f'../{outside.name}/tech.json', 'relative'),
                             ('nested/../' + source['path'], 'relative'),
                             (str(self.root / source['path']), 'relative'),
                             ('outside/tech.json', 'symlink'),
                             ('nested/HoLdOuT/tech.json', 'holdout')):
            with self.subTest(path=path):
                self.inputs.write_bytes(json_bytes(self.sources | {role: source | dict(path=path)}))
                self.assertRaisesRegex(ValueError, reason, reseal._manifest, self.inputs)
        for provenance in (dict(holdout_touched=True), dict(history=[dict(holdout_touched=True)])):
            with self.subTest(provenance=provenance):
                self.freeze(role, json_bytes(provenance))
                self.assertRaisesRegex(ValueError, 'holdout_touched', reseal._manifest, self.inputs)
        self.freeze(role, json_bytes(dict(history=[dict(holdout_touched=False)])))
        self.assertEqual(reseal.seal_inputs(self.inputs, self.root), self.manifest)
        self.assertRaisesRegex(ValueError, 'holdout path refused', reseal.verify,
                               self.root / 'nested/HoLdOuT/../../inputs.json', self.manifest)

    def test_grid_refuses_zero_axis_points(self):
        for axis in ('slews_ps', 'loads_ff'):
            with self.subTest(axis=axis):
                self.freeze('grid_7x7_spec_sha256', json_bytes(self.grid | {axis: [0.0, *self.grid[axis][1:]]}))
                self.assertRaisesRegex(ValueError, f'{axis}:.*positive', reseal._manifest, self.inputs)

    def test_producer_seal_verifies_after_relocation(self):
        output = self.root / 'sealed'
        output.mkdir()
        self.assertEqual(runner.main(['seal-manifest', '--out-dir', str(output)]), 0)
        relocated = output.rename(self.root / 'relocated')
        inputs = relocated / 'inputs.json'
        manifest = relocated / reseal.MANIFEST_NAME
        sources = loads(inputs.read_bytes())
        self.assertEqual(set(sources), set(reseal.INPUT_DIGESTS))
        for source in sources.values():
            path = Path(source['path'])
            self.assertEqual(path.parts, (path.name,))
            self.assertNotEqual(path.name, '..')
            self.assertFalse((relocated / path).is_symlink())
        reseal.verify(inputs, manifest)
        runner.verified_inputs(manifest)
        (relocated / sources['bsim4_six_family_sha256']['path']).write_bytes(b'tampered')
        self.assertRaisesRegex(ValueError, 'SHA-256 mismatch', reseal.verify, inputs, manifest)

    def test_producer_cleans_failed_seal_before_retry(self):
        output = self.root / 'sealed'
        grid = dict(runner.GRID, slews_ps=[0.0, *runner.GRID['slews_ps'][1:]])
        with patch.object(runner, 'GRID', grid):
            self.assertRaisesRegex(ValueError, 'slews_ps:.*positive', runner.seal_manifest, output)
        self.assertEqual(list(output.iterdir()), [])
        runner.seal_manifest(output)
        reseal.verify(output / 'inputs.json', output / reseal.MANIFEST_NAME)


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

    def test_gates_require_positive_finite_delays(self):
        for row, fields in ((self.nominal, ('t_sta_nominal_ps', 't_spice_sis_ps')),
                            (self.derate, ('t_sta_early_ps', 't_sta_late_ps')),
                            (self.derate['spice_points'][0], ('t_spice_mis_ps',))):
            for field in fields:
                for bad in (-100.0, 0.0, True, float('inf')):
                    with self.subTest(field=field, value=bad), patch.dict(row, {field: bad}):
                        self.assertRaisesRegex(ValueError, field, reseal.check_gates, self.evidence)
        for bad in (-100.0, 0.0, True, float('inf')):
            with self.subTest(reference=bad):
                self.assertRaisesRegex(ValueError, 't_spice_sis_ps', reseal._gate2,
                                       [self.derate], self.sequential, {'p1': bad}, None)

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


class SpefMergeTests(unittest.TestCase):
    HEADER = ('*DESIGN "t"\n*DESIGN_FLOW "PIN_CAP NONE"\n*DIVIDER /\n*DELIMITER :\n'
              '*BUS_DELIMITER [ ]\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n')
    PLACEMENT = HEADER + '*D_NET pad 1\n*CONN\n*P pad I\n*CAP\n1 pad 1\n*END\n'

    ROUTED = HEADER + r'''*NAME_MAP
*03 BUF\$1
*D_NET route 3
*CONN
*I u0:Y O
*I u1:A I *D *3
*I u2:A I *D BUF\$2
*P top/port O
*CAP
1 u0:Y 1
2 u1:A 1
3 u2:A 1
*RES
1 u0:Y top\/port 2
*END
'''

    def test_driving_cell_names_are_resolved_and_unescaped(self):
        wire = read_spef(self.ROUTED).wires['route']
        self.assertEqual(wire.masters, {'u1/A': 'BUF$1', 'u2/A': 'BUF$2'})

    def test_merge_preserves_connection_kinds_and_decoded_masters(self):
        merged = merge_spef(self.PLACEMENT, self.ROUTED)
        self.assertEqual(merged.split('*D_NET route')[1].splitlines()[2:6],
                         [r'*P top\/port O', '*I u0:Y O', r'*I u1:A I *D BUF\$1', r'*I u2:A I *D BUF\$2'])
        self.assertEqual(read_spef(merged).wires['route'], read_spef(self.ROUTED).wires['route'])

    def test_retained_quoted_master_escapes_and_alias_reuse(self):
        quoted = r'"cell \\ name \"quoted\""'
        routed = self.ROUTED.replace(r'BUF\$1', quoted).replace(r'BUF\$2', '*03')
        wires = read_spef(routed).wires
        name = 'cell \\ name "quoted"'
        self.assertEqual(wires['route'].masters, {'u1/A': name, 'u2/A': name})
        new_map = append_wires(self.PLACEMENT, wires)
        self.assertIn(f'*NAME_MAP\n*1 {quoted}\n', new_map)
        self.assertEqual(new_map.count(f'{quoted}\n'), 1)
        self.assertEqual(new_map.count(' *D *1\n'), 2)
        existing_map = self.PLACEMENT.replace('*D_NET', f'*NAME_MAP\n*02 {quoted}\n*D_NET')
        merged = merge_spef(existing_map, routed)
        self.assertEqual(merged.count(f'{quoted}\n'), 1)
        self.assertEqual(merged.count(' *D *2\n'), 2)
        for text in (new_map, merged):
            self.assertEqual(read_spef(text).wires['route'], wires['route'])

    def test_retained_numeric_name_punctuation_is_escaped_in_each_position(self):
        routed = self.ROUTED.replace('route 3', r'123\/route 3').replace('u1:A', 'u1:1.abc')
        routed = routed.replace('u0:Y', r'1\[2\]:Y').replace(r'BUF\$1', r'path/1\[2\]')
        merged = merge_spef(self.PLACEMENT, routed)
        self.assertIn(r'*D_NET 123\/route 3', merged)
        self.assertIn(r'*I 1\[2\]:Y O', merged)
        self.assertIn(r'*I u1:1\.abc I *D path/1\[2\]', merged)
        self.assertEqual(read_spef(merged).wires['123/route'], read_spef(routed).wires['123/route'])

    def test_merge_ignores_line_and_block_comments_in_headers(self):
        placement = self.PLACEMENT.replace('*DELIMITER :', '*DELIMITER : // separator')
        routed = self.PLACEMENT.replace('pad', 'other').replace(
            '*DELIMITER :', '/*\n*D_NET hidden 0\n*DELIMITER ;\n*/\n*DELIMITER : /* separator */')
        self.assertTrue(merge_spef(placement, routed).startswith(placement))

    def test_clock_writer_keeps_comment_ending_before_first_net(self):
        comment = '/* start\n*D_NET hidden 0\n*/'
        reference = self.PLACEMENT.replace('*D_NET pad', comment + ' *D_NET pad')
        wires = read_spef(reference).wires
        written = write_clock_spef(reference, wires)
        self.assertTrue(written.startswith(self.HEADER + comment))
        self.assertEqual(read_spef(written).wires, wires)

    def test_strict_preamble_is_shared_by_the_readers_and_writers(self):
        controls = {
            'leading token': 'garbage\n' + self.ROUTED,
            'stray map row': self.ROUTED.replace('*D_NET', 'garbage\n*D_NET'),
            'extra map field': self.ROUTED.replace(r'BUF\$1', r'BUF\$1 garbage'),
            'missing mapped name': self.ROUTED.replace(r' BUF\$1', ''),
            'numeric mapped name': self.ROUTED.replace(r'BUF\$1', '123'),
            'invalid map index': self.ROUTED.replace('*03 ', '*+3 '),
            'non-ASCII map index': self.ROUTED.replace('*03 ', '*٠٣ '),
            'duplicate canonical index': self.ROUTED.replace('*D_NET', '*3 other\n*D_NET'),
            'unknown directive': self.ROUTED.replace('*D_NET', '*GARBAGE\n*D_NET'),
            'repeated short design flow': self.ROUTED.replace('*DESIGN_FLOW', '*DESIGN_FLOW "X"\n*DESIGN_FLOW'),
            'malformed design': self.ROUTED.replace('"t"', 't'),
            'malformed delimiter': self.ROUTED.replace('*DELIMITER :', '*DELIMITER ::'),
            'extra unit operand': self.ROUTED.replace('1 FF', '1 FF 1'),
            'missing unit operand': self.ROUTED.replace('1 FF', '1'),
            'unclosed block comment': self.ROUTED.replace('*NAME_MAP', '/* *NAME_MAP'),
            'unquoted dangling escape before LF': self.ROUTED.replace('*DELIMITER :', '*DELIMITER : \\'),
            'unquoted dangling escape at EOF': self.ROUTED + '\\',
            'malformed name escape': self.ROUTED.replace(r'BUF\$1', r'BUF\q'),
        }
        for space in ('\u00a0', '\x0b', '\x0c'):
            controls[f'whitespace {space!r}'] = self.ROUTED.replace('*DELIMITER :', '*DELIMITER' + space + ':')
            controls[f'RC whitespace {space!r}'] = self.ROUTED.replace('1 u0:Y', '1' + space + 'u0:Y')
        for case, text in controls.items():
            calls = ((header, (text, 'DELIMITER')), (read_spef, (text,)), (append_wires, (text, {})),
                     (merge_spef, (self.PLACEMENT, text)), (merge_spef, (text, self.PLACEMENT)))
            for operation, args in calls:
                with self.subTest(case=case, operation=operation.__name__, first=args[0] == text):
                    self.assertRaises(ValueError, operation, *args)

    def test_merge_requires_compatible_headers_and_units(self):
        for key, old, new in (('DESIGN', '"t"', '"other"'), ('DIVIDER', '/', '.'),
                              ('DELIMITER', ':', '|'), ('BUS_DELIMITER', '[ ]', '< >'),
                              ('C_UNIT', '1 FF', '2 FF'), ('C_UNIT', '1 FF', '.001 PF'),
                              ('R_UNIT', '1 OHM', '1 KOHM')):
            with self.subTest(key=key, new=new):
                routed = self.ROUTED.replace(f'*{key} {old}', f'*{key} {new}')
                self.assertRaisesRegex(ValueError, f'Incompatible SPEF {key}', merge_spef, self.PLACEMENT, routed)
        for key, old, new in (('T_UNIT', '1 NS', '1 PS'), ('L_UNIT', '1 HENRY', '1 MH')):
            with self.subTest(key=key):
                placement = f'*{key} {old}\n' + self.PLACEMENT
                routed = f'*{key} {new}\n' + self.ROUTED
                self.assertRaisesRegex(ValueError, f'Incompatible SPEF {key}', merge_spef, placement, routed)
        equivalent = self.ROUTED.replace('1 FF', '1.0 ff').replace('[ ]', '[]')
        self.assertEqual(merge_spef(self.PLACEMENT, equivalent), merge_spef(self.PLACEMENT, self.ROUTED))

    def test_parsed_spef_amounts_must_be_finite(self):
        for prefix, amount, unit in (('*C_UNIT ', '1', ' FF'), ('*D_NET pad ', '1', ''),
                                     ('1 pad ', '1', ''), (r'1 u0:Y top\/port ', '2', '')):
            field = prefix + amount + unit
            source = self.PLACEMENT if field in self.PLACEMENT else self.ROUTED
            for value in ('NaN', 'Inf', '1e309'):
                with self.subTest(field=field, value=value):
                    self.assertRaises(ValueError, read_spef, source.replace(field, prefix + value + unit))
        self.assertRaisesRegex(ValueError, 'Incomplete', read_spef, self.HEADER)

    def test_spef_integer_amounts_use_signed_bounds(self):
        source = self.PLACEMENT.replace('pad I', 'pad I *C -2147483648 +0002147483647')
        self.assertEqual(read_spef(source).wires, read_spef(self.PLACEMENT).wires)
        for field, outside in (('-2147483648', '-2147483649'), ('+0002147483647', '+0002147483648'),
                               ('*R_UNIT 1 OHM', '*R_UNIT 2147483648 OHM'),
                               ('*D_NET pad 1', '*D_NET pad 1 *V 2147483648')):
            with self.subTest(field=field):
                self.assertRaisesRegex(ValueError, r'out of range|Invalid SPEF \*R_UNIT',
                                       read_spef, source.replace(field, outside))

    def test_retained_comments_and_offsets(self):
        for escaped in ('\\\r', '\\\r\n'):
            vendor = '"a//b' + escaped + 'tail"'
            prefix = '// leading\\\r garbage\r\n/* multi\n*D_NET hidden 0\n*/ '
            text = prefix + self.PLACEMENT.replace('*DESIGN "t"', '*DESIGN "t"\r\n*VENDOR ' + vendor)
            text = text.replace('*DELIMITER :', '*DELIMITER /* between\noperands */ : // separator\\')
            text = text.replace('*R_UNIT 1 OHM', '// ignore\r*R_UNIT 1 KOHM\n*R_UNIT 1 OHM')
            text = text.replace('1 pad 1', '// ignore\r200 pad 100\n1 /* cap\nrecord */ pad 1')
            self.assertEqual(header(text, 'VENDOR'), vendor)
            self.assertEqual(header(text, 'R_UNIT'), '1 OHM')
            spef = read_spef(text)
            self.assertEqual(spef.wires, read_spef(self.PLACEMENT).wires)
            loaded = spef.with_load('pad', 'pad', 4.)
            self.assertIn('// ignore\r200 pad 100\n1 /* cap\nrecord */ pad 1', loaded)
            self.assertIn('2 pad 4\n', loaded)
            self.assertEqual(read_spef(loaded).wires['pad'].capacitors, {'pad': 5.})
            self.assertTrue(append_wires(text, {}).startswith(text))
            self.assertTrue(merge_spef(text, self.ROUTED).startswith(text))

    def test_literal_star_internal_branch_is_rejected(self):
        text = self.ROUTED.replace('*D_NET route', r'*D_NET \*3').replace(
            r'1 u0:Y top\/port 2', r'1 u0:Y \*3:1')
        self.assertRaisesRegex(ValueError, 'Literal-star', read_spef, text)
        self.assertRaisesRegex(ValueError, 'Literal-star', merge_spef, self.PLACEMENT, text)
        wire = Wire(terminals={'pin': 'I'}, capacitors={'*3/1': 1.}, resistors=[('pin', '*3/1', 2.)])
        self.assertRaisesRegex(ValueError, 'Literal-star', net_rows, '*3', wire, 1., 1.)
        self.assertRaisesRegex(ValueError, 'Literal-star.*RC branch', append_wires, self.PLACEMENT, {'*3': wire})

    def test_numbered_branch_cannot_reuse_a_terminal_key(self):
        source = self.ROUTED.replace('*D_NET', '*9 route\\/1\n*D_NET')
        source = source.replace('top/port', '*9').replace(r'top\/port', '*9')
        wire = read_spef(source).wires['route']
        self.assertEqual(wire.resistors, [('u0/Y', 'route/1', 2.)])
        self.assertRaisesRegex(ValueError, 'Ambiguous numbered SPEF endpoint', read_spef,
                               source.replace('u0:Y *9 2', 'u0:Y route:01 2'))
        wire = replace(wire, resistors=[('u0/Y', 'route/01', 2.)])
        self.assertRaisesRegex(ValueError, 'Ambiguous numbered SPEF endpoint', append_wires,
                               self.PLACEMENT, {'route': wire})


class SpefOpenStaTests(unittest.TestCase):
    HEAD = '''*SPEF "IEEE 1481-1998"
*DESIGN "t"
*DATE ""
*VENDOR "a//b"
*PROGRAM "ZPDK45"
*VERSION "1"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 FF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
'''
    PORTS = '*PORTS\na I\nz O\n'
    INPUT = '''*D_NET a 1
*CONN
*P a I
*I u0:A I
*CAP
1 a 1
*RES
1 a u0:A 100
*END
'''
    ROUTE = '''*D_NET route 3
*CONN
*I u0:Y O
*I u1:A I
*CAP
1 u0:Y 1
2 u1:A 2
*RES
1 u0:Y route:1 100
2 route:1 u1:A 100
*END
'''
    OUTPUT = '''*D_NET z 1
*CONN
*I u1:Y O *D *3
*P z O
*CAP
1 z 1
*RES
1 u1:Y z 100
*END
'''
    NAME_MAP = '*NAME_MAP\n*03 BUF\\$1\n'

    def setUp(self):
        self.sta = which(executable('sta'))
        if self.sta is None and os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The fast suite can run without OpenSTA')
        self.assertIsNotNone(self.sta, 'Pinned OpenSTA is required')
        version = subprocess.run([self.sta, '-version'], capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(version.stdout.strip(), '3.1.0')
        build = runner.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='spef-opensta-', dir=build)))
        lib = runner.ROOT / 'liberty/v40/zpdk45_v40_tt_1p00V_27C.lib'
        (self.work / 'cells.lib').write_text(lib.read_text().replace('cell (BUF_X1)', 'cell ("BUF$1")'))
        self.design('u0')
        (self.work / 'read.tcl').write_text(
            'read_liberty cells.lib\nread_verilog design.v\nlink_design t\nread_spef design.spef\n'
            'report_parasitic_annotation -report_unannotated\n'
            'create_clock -name vclk -period 100\nset_input_delay -clock vclk 0 [get_ports a]\n'
            'set_output_delay -clock vclk 0 [get_ports z]\nreport_checks -from a -to z -digits 9\n')

    def design(self, driver):
        (self.work / 'design.v').write_text(
            'module t(input a, output z);\nwire route;\n'
            f'BUF$1 {driver} (.A(a), .Y(route));\n'
            'BUF$1 u1 (.A(route), .Y(z));\nendmodule\n')

    def run_sta(self, text):
        (self.work / 'design.spef').write_bytes(text.encode('utf-8'))
        return subprocess.run([self.sta, '-threads', '1', '-exit', 'read.tcl'], cwd=self.work,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def arrival(self, text):
        result = self.run_sta(text)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertNotRegex(output, r'(?m)^(?:Error|Warning)')
        self.assertIn('Found 0 unannotated drivers.', output)
        self.assertIn('Found 0 partially unannotated drivers.', output)
        arrival = re.search(r'(?m)^ +([0-9.]+) +data arrival time$', output)
        self.assertIsNotNone(arrival, output)
        return float(arrival[1])

    def assert_rejected_by_readers_and_writers(self, bad):
        result = self.run_sta(bad)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertRegex(output, r'(?m)^Error.*syntax error')
        self.assert_rejected_spef(bad)

    def assert_rejected_spef(self, bad, message='', placement=None):
        if placement is None:
            placement = self.HEAD + self.PORTS + self.INPUT
        for operation, args in (
            (header, (bad, 'DELIMITER')), (read_spef, (bad,)), (append_wires, (bad, {})),
            (merge_spef, (placement, bad)), (merge_spef, (bad, placement)),
        ):
            with self.subTest(operation=operation.__name__, first=args[0] == bad):
                self.assertRaisesRegex(ValueError, message, operation, *args)

    def test_name_map_precedes_supply_and_port_sections(self):
        self.design(r'\*5')
        link = (self.INPUT + self.ROUTE).replace('u0:', '*5:')
        out = self.OUTPUT.replace('*D *3', r'*D BUF\$1')
        power, ground = '*POWER_NETS\nVDD\n', '*GROUND_NETS\nVSS\n'
        mapping = self.NAME_MAP + '*05 \\*5\n'
        for supplies in (power, ground, power + ground):
            for ports in (self.PORTS, ''):
                with self.subTest(supplies=supplies, ports=ports):
                    sections = supplies + ports
                    left = self.HEAD + sections + out
                    right = self.HEAD + mapping + sections + link
                    for part in (left, right):
                        result = self.run_sta(part)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    expected = self.arrival(right + out)
                    for merged in (merge_spef(left, right), append_wires(left, read_spef(right).wires)):
                        self.assertLess(merged.index('*NAME_MAP'), merged.index(sections))
                        self.assertEqual(self.arrival(merged), expected)

    def test_out_of_order_preamble_sections_are_rejected(self):
        power, ground = '*POWER_NETS\nVDD\n', '*GROUND_NETS\nVSS\n'
        physical = '*PHYSICAL_PORTS\na I\n'
        for sections in (power + self.NAME_MAP, ground + self.NAME_MAP, ground + power + self.NAME_MAP,
                         self.PORTS + self.NAME_MAP, physical + self.PORTS + self.NAME_MAP):
            with self.subTest(sections=sections):
                self.assert_rejected_by_readers_and_writers(self.HEAD + sections + self.ROUTE + self.OUTPUT)

    def test_numeric_name_boundaries_agree_with_opensta(self):
        clean = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        for name in ('1.abc', '123/abc', '1[2]', '1:abc', '1|abc', '1(2)', '1{2}', '1<2>', 'abc/1[2]'):
            for bad in (clean.replace('*PORTS', f'*4 {name}\n*PORTS'), clean.replace('*D *3', f'*D {name}')):
                with self.subTest(name=name, in_map='*4 ' in bad):
                    self.assert_rejected_by_readers_and_writers(bad)
        expected = self.arrival(clean)
        for name in ('1abc/xy', '1e0/abc', '1e0//', '1e+0/abc', r'123\/abc', r'1\[2\]'):
            with self.subTest(name=name):
                text = clean.replace('*PORTS', f'*4 {name}\n*PORTS')
                self.assertEqual(read_spef(text).wires, read_spef(clean).wires)
                self.assertEqual(self.arrival(text), expected)

    def test_retained_numeric_master_keeps_required_escape(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        lib.write_text(lib.read_text().replace('BUF$1', '1.abc'))
        design.write_text(design.read_text().replace('BUF$1', r'\1.abc'))
        placement = self.HEAD + self.PORTS + self.INPUT
        mapped = self.NAME_MAP.replace(r'BUF\$1', r'1\.abc')
        routed = self.HEAD + mapped + self.PORTS + self.ROUTE + self.OUTPUT
        full = placement.replace(self.PORTS, mapped + self.PORTS) + self.ROUTE + self.OUTPUT
        expected = self.arrival(full)
        wires = read_spef(routed).wires
        self.assertEqual(wires['z'].masters, {'u1/Y': '1.abc'})
        for text in (merge_spef(placement, routed), append_wires(placement, wires),
                     write_clock_spef(full, read_spef(full).wires)):
            self.assertIn(r'*I u1:Y O *D 1\.abc', text)
            self.assertEqual(self.arrival(text), expected)

    def test_retained_quoted_numeric_masters_annotate(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        original_lib, original_design = lib.read_text(), design.read_text()
        placement = self.HEAD + self.PORTS + self.INPUT
        for name in ('123', '1e3', '0.5'):
            with self.subTest(name=name):
                lib.write_text(original_lib.replace('BUF$1', name))
                design.write_text(original_design.replace('BUF$1', '\\' + name))
                mapping = f'*NAME_MAP\n*03 "{name}"\n'
                routed = self.HEAD + mapping + self.PORTS + self.ROUTE + self.OUTPUT
                full = self.HEAD + mapping + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
                self.assert_rejected_by_readers_and_writers(routed.replace(f'"{name}"', name))
                expected = self.arrival(full)
                wires = read_spef(routed).wires
                self.assertEqual(wires['z'].masters, {'u1/Y': name})
                occupied = placement.replace('*PORTS', '*NAME_MAP\n*1 a\n*PORTS')
                for alias, text in (
                    ('*1', merge_spef(placement, routed)),
                    ('*2', append_wires(occupied, wires)),
                    ('*3', write_clock_spef(full, read_spef(full).wires)),
                ):
                    with self.subTest(alias=alias):
                        operand = r'0\.5' if name == '0.5' else alias
                        self.assertIn(f'*I u1:Y O *D {operand}\n', text)
                        self.assertEqual(read_spef(text).wires['z'].masters, {'u1/Y': name})
                        self.assertEqual(self.arrival(text), expected)

    def test_ordered_header_allows_multiple_fields_on_one_flow_directive(self):
        clean = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        directives = self.HEAD.splitlines(keepends=True)
        for first, second in zip(directives, directives[1:]):
            with self.subTest(first=first.strip(), second=second.strip()):
                self.assert_rejected_by_readers_and_writers(clean.replace(first + second, second + first))
        bad = clean.replace('*DESIGN_FLOW', '*DESIGN_FLOW "X"\n*DESIGN_FLOW')
        self.assert_rejected_by_readers_and_writers(bad)
        multiple = clean.replace('*DESIGN_FLOW "PIN_CAP NONE"', '*DESIGN_FLOW "X" "PIN_CAP NONE"')
        self.assertEqual(header(multiple, 'DESIGN_FLOW'), '"X" "PIN_CAP NONE"')
        self.assertEqual(self.arrival(multiple), self.arrival(clean))

    def test_full_header_directives_cannot_be_hidden_by_line_comments(self):
        placement = self.HEAD + self.PORTS + self.INPUT
        routed = self.HEAD + self.NAME_MAP + self.PORTS + self.ROUTE + self.OUTPUT
        expected = self.arrival(self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT)
        for line in self.HEAD.splitlines(keepends=True):
            with self.subTest(directive=line.split()[0]):
                visible = routed.replace(line, '// ignored\r\n' + line, 1)
                self.assertEqual(self.arrival(merge_spef(placement, visible)), expected)
                hidden = routed.replace(line, '// ignored\r' + line, 1)
                self.assert_rejected_by_readers_and_writers(hidden)
                self.assertRaisesRegex(ValueError, 'Missing required SPEF', write_clock_spef, hidden, {})

    def test_net_confidence_requires_an_integer_token(self):
        clean = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(clean)
        wires = read_spef(clean).wires
        for token in ('1', '01', '+1', '-0'):
            with self.subTest(token=token):
                good = clean.replace('route 3', f'route 3 *V {token}')
                self.assertEqual(read_spef(good).wires, wires)
                self.assertEqual(self.arrival(good), expected)
        routed = self.HEAD + self.NAME_MAP + self.PORTS + self.ROUTE + self.OUTPUT
        for token in ('1.5', '1.0', '1e0', '.5', '1.', '１'):
            with self.subTest(token=token):
                self.assert_rejected_by_readers_and_writers(routed.replace('route 3', f'route 3 *V {token}'))
        self.assertRaises(ValueError, read_spef, routed.replace('route 3', 'route 3 *V -1'))

    def test_comment_boundary_depends_on_numeric_spelling(self):
        clean = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(clean)
        for prefix, old, suffix, exponent, positive in (
            ('*R_UNIT ', '1', ' OHM', '1e0', ('1e0 ', '1.0e0', '1', '1.e0', '.1e1')),
            ('*C_UNIT ', '1', ' FF', '+01E+0', ('+01E+0 ', '1.0E+0', '+1')),
            ('1 u0:Y route:1 ', '100', '', '1e2', ('1e2 ', '1.0e2', '100')),
            ('2 u1:A ', '2', '', '2e+0', ('2e+0 ', '2.0e0', '2')),
            ('*D_NET route ', '3', '', '3e0', ('3e0 ', '3.0e0', '3')),
        ):
            hidden = '*R_UNIT 1 KOHM' if prefix == '*R_UNIT ' else '3 route:1 u1:A 9000'
            for comment in (f'// ignored\r{hidden}\n', '/* ignored */'):
                with self.subTest(prefix=prefix, comment=comment):
                    bad = clean.replace(prefix + old + suffix, prefix + exponent + comment + suffix)
                    self.assert_rejected_by_readers_and_writers(bad)
                    for spelling in positive:
                        control = clean.replace(prefix + old + suffix, prefix + spelling + comment + suffix)
                        self.assertEqual(self.arrival(control), expected)
                        self.assertEqual(read_spef(control).wires, read_spef(clean).wires)

    def test_comment_boundaries_and_retained_annotation(self):
        placement = self.HEAD + self.PORTS + self.INPUT
        routed = self.HEAD + self.NAME_MAP + self.PORTS + self.ROUTE + self.OUTPUT
        expected = self.arrival(placement.replace(self.PORTS, self.NAME_MAP + self.PORTS) + self.ROUTE + self.OUTPUT)
        self.assertGreater(self.arrival(merge_spef(placement, routed.replace('route:1 100', 'route:1 1000'))),
                           expected)
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=newline):
                commented = routed.replace('*VENDOR "a//b"', '*VENDOR "a//b\\\r' + ('\n' if newline == '\r\n' else '') + '"')
                commented = commented.replace('*R_UNIT', '// ignored\r*R_UNIT 1 KOHM\n*R_UNIT')
                commented = commented.replace('*DELIMITER :', '/* header\n *D_NET hidden 0\n*/ *DELIMITER : // \\')
                commented = commented.replace('*03 BUF', '*03 /* name\n map */ BUF')
                commented = commented.replace('2 u1:A 2', '// ignored\r9 u1:A 7\n2/* cap\n*/u1:A 2')
                if newline == '\r\n':
                    commented = re.sub(r'(?<!\r)\n', '\r\n', commented)
                self.assertEqual(read_spef(commented).wires, read_spef(routed).wires)
                merged = merge_spef(placement, commented)
                self.assertIn(r'*I u1:Y O *D BUF\$1', merged)
                self.assertIn('*I u0:Y O\n*I u1:A I', merged)
                self.assertIn('*P z O', merged)
                self.assertEqual(self.arrival(merged), expected)
                with_input = commented.replace('*D_NET route', self.INPUT.replace('\n', newline) + '*D_NET route', 1)
                self.assertEqual(self.arrival(append_wires(with_input, {})), expected)

    def test_invalid_grammar_agrees_with_opensta(self):
        clean = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        bad_inputs = ['garbage\n' + clean, clean.replace('*03 BUF\\$1', '*03 BUF\\$1\ngarbage'),
                      clean.replace('*DELIMITER :', '*DELIMITER : \\'), clean + '\\',
                      clean.replace('*R_UNIT', '// ignored\r*R_UNIT'),
                      clean.replace('*R_UNIT', '/* unclosed\n*R_UNIT')]
        bad_inputs += [clean.replace('*DELIMITER :', '*DELIMITER' + space + ':')
                       for space in ('\u00a0', '\x0b', '\x0c')]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, read_spef, bad)
                result = self.run_sta(bad)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertRegex(result.stdout + result.stderr, r'(?m)^Error.*(?:syntax|comment)')

    def test_literal_star_terminals_are_annotated_after_merge(self):
        for driver, replacement, mapping in ((r'\u*0', r'u\*0:', ''),
                                             (r'\*5', '*5:', '*05 \\*5\n')):
            with self.subTest(driver=driver):
                self.design(driver)
                input_net = self.INPUT.replace('u0:', replacement)
                route = self.ROUTE.replace('u0:', replacement)
                name_map = self.NAME_MAP + mapping
                placement = self.HEAD + name_map + self.PORTS + input_net
                routed = self.HEAD + name_map + self.PORTS + route + self.OUTPUT
                expected = self.arrival(placement + route + self.OUTPUT)
                self.assertEqual(self.arrival(merge_spef(placement, routed)), expected)
                self.assertEqual(self.arrival(append_wires(placement, read_spef(routed).wires)), expected)
                if mapping:
                    full = append_wires(self.HEAD + self.PORTS, read_spef(placement + route + self.OUTPUT).wires)
                    self.assertIn('*NAME_MAP\n*1 \\*5\n', full)
                    self.assertEqual(self.arrival(full), expected)
                    # The placement file already uses *1 and *5 for its ports.
                    existing = self.HEAD + self.NAME_MAP + '*1 a\n*5 z\n' + self.PORTS + self.OUTPUT
                    merged = merge_spef(existing, self.HEAD + name_map + self.PORTS + input_net + route)
                    self.assertIn('*2 \\*5\n', merged)
                    self.assertIn('*I *2:Y O', merged)
                    self.assertEqual(self.arrival(merged), expected)

    def test_literal_star_branch_collides_in_opensta(self):
        baseline = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        bad = baseline.replace('route:1', r'\*9:1')
        self.assertRaisesRegex(ValueError, 'Literal-star.*RC branch', read_spef, bad)
        result = self.run_sta(bad)
        self.assertIn('no name map entry for 9', result.stdout + result.stderr)
        self.assertNotIn('Found 0 partially unannotated drivers.', result.stdout + result.stderr)
        bad = baseline.replace('u0:', r'\*9:')
        self.assertRaisesRegex(ValueError, 'Unknown SPEF name-map reference', read_spef, bad)
        result = self.run_sta(bad)
        self.assertIn('no name map entry for 9', result.stdout + result.stderr)

    def test_mapped_numbered_instance_pins_are_retained(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        lib.write_text(lib.read_text().replace('pin (Y)', 'pin ("1")'))
        self.design(r'\*foo')
        design.write_text(design.read_text().replace('.Y(', r'.\1 ('))
        prefix = self.HEAD + self.NAME_MAP + '*9 \\*foo\n*10 \\*foo\n' + self.PORTS
        placement = prefix + self.INPUT.replace('u0:', '*9:')
        route = self.ROUTE.replace('u0:', '*9:').replace(':Y', ':1')
        output = self.OUTPUT.replace(':Y', ':1')
        baseline = placement + route + output
        expected = self.arrival(baseline)
        for endpoint in ('*09:1', '*10:1', r'\*9:1'):
            with self.subTest(endpoint=endpoint):
                mapped = route.replace('1 *9:1', f'1 {endpoint}')
                self.assertEqual(self.arrival(placement + mapped + output), expected)
                self.assertEqual(read_spef(placement + mapped + output).wires, read_spef(baseline).wires)
                self.assertEqual(self.arrival(merge_spef(placement, prefix + mapped + output)), expected)

    def test_mapped_literal_star_internal_nodes_are_rejected_in_caps_and_resistors(self):
        design = self.work / 'design.v'
        original = design.read_text()
        placement = self.HEAD + self.PORTS + self.INPUT
        expected = self.arrival(self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT)
        for name in ('*5', '*5abc', '*foo'):
            with self.subTest(name=name):
                design.write_text(original.replace('route', '\\' + name + ' '))
                mapping = self.NAME_MAP + f'*9 \\{name}\n'
                route = self.ROUTE.replace('route', '*9')
                direct = route.replace('1 u0:Y *9:1 100\n2 *9:1 u1:A 100', '1 u0:Y u1:A 200')
                prefix = self.HEAD + mapping + self.PORTS
                good = prefix + direct + self.OUTPUT
                self.assertEqual(self.arrival(prefix + self.INPUT + direct + self.OUTPUT), expected)
                for text in (merge_spef(placement, good), merge_spef(good, placement),
                             append_wires(placement, read_spef(good).wires)):
                    self.assertEqual(self.arrival(text), expected)
                result = self.run_sta(prefix + self.INPUT + route + self.OUTPUT)
                self.assertRegex(result.stdout + result.stderr, r'no name map entry for 5|Error: stoi')
                cap_branch = direct.replace('2 u1:A 2', '2 u1:A 1\n3 *9:01 1')
                quoted_prefix = prefix.replace(f'*9 \\{name}', f'*9 "{name}"')
                for bad in (prefix + route + self.OUTPUT, quoted_prefix + cap_branch + self.OUTPUT):
                    for operation, args in (
                        (header, (bad, 'DELIMITER')), (read_spef, (bad,)), (append_wires, (bad, {})),
                        (merge_spef, (placement, bad)), (merge_spef, (bad, placement)),
                    ):
                        with self.subTest(operation=operation.__name__, first=args[0] == bad, cap=cap_branch in bad):
                            self.assertRaisesRegex(ValueError, 'Literal-star.*RC branch', operation, *args)
                for cap, res in (({name + '/01': 3.}, [('u0/Y', 'u1/A', 200.)]),
                                 ({'u0/Y': 1., 'u1/A': 2.}, [('u0/Y', name + '/1', 100.),
                                                              (name + '/1', 'u1/A', 100.)])):
                    wire = Wire(terminals={'u0/Y': 'O', 'u1/A': 'I'}, port_kinds={'u0/Y': '*I', 'u1/A': '*I'},
                                capacitors=cap, resistors=res)
                    self.assertRaisesRegex(ValueError, 'Literal-star.*RC branch',
                                           append_wires, placement, {name: wire})

    def test_numeric_pins_require_exact_spelling(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        library, verilog = lib.read_text(), design.read_text()
        prefix = self.HEAD + self.NAME_MAP + '*9 u0\n*10 u0\n' + self.PORTS
        placement = self.HEAD + self.PORTS + self.INPUT
        for pin in ('1', '01', '2147483648'):
            with self.subTest(pin=pin):
                lib.write_text(library.replace('pin (Y)', f'pin ("{pin}")'))
                design.write_text(verilog.replace('.Y(', f'.\\{pin} ('))
                route = self.ROUTE.replace('u0:Y', f'*9:{pin}').replace('route:1', 'route:01')
                routed = route + self.OUTPUT.replace(':Y', f':{pin}')
                expected = self.arrival(prefix + self.INPUT + routed)
                aliased = routed.replace(f'1 *9:{pin}', f'1 *10:{pin}')
                self.assertEqual(self.arrival(prefix + self.INPUT + aliased), expected)
                self.assertEqual(read_spef(prefix + aliased).wires, read_spef(prefix + routed).wires)
                self.assertEqual(self.arrival(merge_spef(placement, prefix + aliased)), expected)
        lib.write_text(library.replace('pin (Y)', 'pin ("1")'))
        design.write_text(verilog.replace('.Y(', r'.\1 ('))
        route = self.ROUTE.replace('u0:Y', 'u0:1')
        output = self.OUTPUT.replace(':Y', ':1')
        for field in ('1 u0:1 1\n', '1 u0:1 route:1', '1 u0:1'):
            with self.subTest(field=field):
                bad = route.replace(field, field.replace('u0:1', 'u0:01'))
                result = self.run_sta(prefix + self.INPUT + bad + output)
                self.assertIn('pin u0:01 not found', result.stdout + result.stderr)
                self.assert_rejected_spef(prefix + bad + output, 'Unresolved numbered SPEF endpoint')
        bad = route.replace('u0:1 route:1', 'route:1 *10:01')
        self.assert_rejected_spef(prefix + bad + output, 'Unresolved numbered SPEF endpoint')
        bad = route.replace('route:1', 'z:01')
        result = self.run_sta(prefix + self.INPUT + bad + output)
        self.assertIn('z:01 not connected to net route', result.stdout + result.stderr)
        self.assert_rejected_spef(prefix + bad + output, 'Unresolved numbered SPEF endpoint')

    def test_internal_node_index_bound_on_read_and_write(self):
        prefix = self.HEAD + self.NAME_MAP + self.PORTS
        placement = self.HEAD + self.PORTS + self.INPUT
        full = prefix + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(full)
        maximum = full.replace('route:1', 'route:0002147483647')
        self.assertEqual(read_spef(maximum).wires['route'].resistors[0][1], 'route/2147483647')
        self.assertEqual(self.arrival(maximum), expected)
        self.assertEqual(self.arrival(write_clock_spef(maximum, read_spef(maximum).wires)), expected)
        wire = read_spef(full).wires['route']
        for index in ('2147483648', '0002147483648', '3000000000'):
            node = f'route:{index}'
            result = self.run_sta(full.replace('route:1', node))
            self.assertIn('Error: stoi', result.stdout + result.stderr)
            for route in (self.ROUTE.replace('2 u1:A 2', f'2 u1:A 1\n3 {node} 1'),
                          self.ROUTE.replace('u0:Y route:1', f'u0:Y {node}'),
                          self.ROUTE.replace('2 route:1', f'2 {node}')):
                with self.subTest(index=index, route=route):
                    self.assert_rejected_spef(prefix + route + self.OUTPUT, 'internal node index out of range')
            internal = f'route/{index}'
            for bad_wire in (replace(wire, capacitors={'u0/Y': 1., 'u1/A': 1., internal: 1.}),
                             replace(wire, resistors=[('u0/Y', internal, 100.)]),
                             replace(wire, resistors=[(internal, 'u1/A', 100.)])):
                for operation, args in (
                    (net_rows, ('route', bad_wire, 1., 1.)), (append_wires, (placement, {'route': bad_wire})),
                    (write_clock_spef, (full, {'route': bad_wire})),
                ):
                    with self.subTest(index=index, operation=operation.__name__, wire=bad_wire):
                        self.assertRaisesRegex(ValueError, 'internal node index out of range', operation, *args)

    def test_large_real_resistance_keeps_its_timing(self):
        def scaled(text):
            return text.replace('1 OHM', '1e-7 OHM').replace(' 100\n', ' 1000000000.0\n').replace(
                'u0:Y route:1 1000000000.0', 'u0:Y route:1 3000000000.0')

        prefix = self.HEAD + self.NAME_MAP + self.PORTS
        full = prefix + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(full.replace('u0:Y route:1 100', 'u0:Y route:1 300'))
        full = scaled(full)
        self.assertEqual(self.arrival(full), expected)
        self.assertEqual(read_spef(full).wires['route'].resistors[0][-1], 300.)
        placement = scaled(self.HEAD + self.PORTS + self.INPUT)
        routed = scaled(prefix + self.ROUTE + self.OUTPUT)
        written = merge_spef(placement, routed)
        self.assertEqual(read_spef(written).wires, read_spef(full).wires)
        self.assertEqual(self.arrival(written), expected)
        bad = routed.replace('3000000000.0', '3000000000')
        self.assertNotEqual(self.arrival(bad.replace(scaled(prefix), scaled(prefix + self.INPUT), 1)), expected)
        self.assert_rejected_spef(bad, 'SPEF integer value out of range', placement)

    def test_rc_row_index_limits_apply_to_load_edits(self):
        prefix = self.HEAD + self.NAME_MAP + self.PORTS
        full = prefix + self.INPUT + self.ROUTE + self.OUTPUT
        expected = read_spef(full).with_load('route', 'u0/Y', 4.)
        maximum = full.replace('1 u0:Y', '2147483647 u0:Y').replace('2 u1:A 2', '0 u1:A 2')
        self.assertEqual(self.arrival(maximum), self.arrival(full))
        loaded = read_spef(maximum).with_load('route', 'u0/Y', 4.)
        self.assertIn('\n1 u0:Y 4\n', loaded)
        self.assertEqual(read_spef(loaded).wires, read_spef(expected).wires)
        self.assertEqual(self.arrival(loaded), self.arrival(expected))
        for field in ('1 u0:Y 1\n', '1 u0:Y route:1'):
            bad = self.ROUTE.replace(field, '2147483648' + field[1:])
            result = self.run_sta(prefix + self.INPUT + bad + self.OUTPUT)
            self.assertIn('-2147483648 is not positive', result.stdout + result.stderr)
            self.assert_rejected_spef(prefix + bad + self.OUTPUT, 'row index out of range')

    def test_large_real_capacitance_and_load_keep_their_timing(self):
        def scaled(text):
            return re.sub(r'(?m) ([1-4])$', lambda match: f' {match[1]}000000000.0', text).replace('1 FF', '1e-9 FF')

        prefix = self.HEAD + self.NAME_MAP + self.PORTS
        route = self.ROUTE.replace('route 3', 'route 4').replace('2 u1:A 2', '2 u1:A 3')
        full = prefix + self.INPUT + route + self.OUTPUT
        expected = self.arrival(full)
        loaded_expected = self.arrival(full.replace('route 4', 'route 8').replace('1 u0:Y 1', '1 u0:Y 5'))
        source = scaled(full)
        self.assertEqual(self.arrival(source), expected)
        spef = read_spef(source)
        written = write_clock_spef(source, spef.wires)
        self.assertEqual(read_spef(written).wires, spef.wires)
        self.assertEqual(self.arrival(written), expected)
        loaded = read_spef(written).with_load('route', 'u0/Y', 4.)
        self.assertEqual(read_spef(loaded).wires['route'].capacitors['u0/Y'], 5.)
        self.assertEqual(self.arrival(loaded), loaded_expected)
        for real, message in (('4000000000', 'Invalid SPEF net total'),
                              ('3000000000', 'SPEF integer value out of range')):
            with self.subTest(real=real):
                bad = scaled(prefix + route + self.OUTPUT)
                placement = scaled(self.HEAD + self.PORTS + self.INPUT)
                self.assert_rejected_spef(bad.replace(real + '.0', real), message, placement)

    def test_quoted_numeric_network_names_remain_annotated(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog, commands = design.read_text(), tcl.read_text()
        left = self.HEAD + self.PORTS + self.INPUT
        right = self.HEAD + self.NAME_MAP + self.PORTS + self.ROUTE + self.OUTPUT
        full = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(full)
        for numeric in ('123', '1e3'):
            for role, name in (('instance', 'u1'), ('net', 'route'), ('port', 'z')):
                design.write_text(verilog.replace(name, f'\\{numeric} '))
                tcl.write_text(commands.replace('get_ports z', f'get_ports {numeric}').replace(
                    '-to z', f'-to [get_ports {numeric}]') if role == 'port' else commands)
                entry = f'*09 "{numeric}"\n'
                source = full.replace(name, '*9').replace('*PORTS', entry + '*PORTS')
                routed = right.replace(name, '*9').replace('*PORTS', entry + '*PORTS')
                placement = left.replace('z O\n', '') if role == 'port' else left
                occupied = placement.replace('*PORTS', '*NAME_MAP\n*1 a\n*PORTS')
                expected_wires = read_spef(source).wires
                with self.subTest(role=role, numeric=numeric):
                    self.assertEqual(self.arrival(source), expected)
                    for alias, text in (
                        ('*09', write_clock_spef(source, expected_wires)),
                        ('*1', merge_spef(placement, routed)),
                        ('*2', append_wires(occupied, read_spef(routed).wires)),
                    ):
                        with self.subTest(alias=alias):
                            self.assertIn(f'{alias} "{numeric}"\n', text)
                            self.assertEqual(text.count(f' "{numeric}"\n'), 1)
                            self.assertEqual(read_spef(text).wires, expected_wires)
                            self.assertEqual(self.arrival(text), expected)

    def test_mapped_delimiter_ports_keep_annotation_with_existing_and_new_aliases(self):
        baseline = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(baseline)
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog, commands = design.read_text(), tcl.read_text()
        for port in ('x:y', 'x:1'):
            with self.subTest(port=port):
                design.write_text(verilog.replace('z', f'\\{port} '))
                tcl.write_text(commands.replace('get_ports z', f'get_ports {port}').replace(
                    '-to z', f'-to [get_ports {port}]'))
                source = baseline.replace('z', '*9').replace('*PORTS', f'*9 "{port}"\n*PORTS')
                wires = read_spef(source).wires
                self.assertEqual(self.arrival(source), expected)
                kept = write_clock_spef(source, wires)
                escaped = port.replace(':', r'\:')
                direct_conn = source.replace('*P *9 O', f'*P {escaped} O')
                loaded = read_spef(direct_conn).with_load(port, port, 4.)
                self.assertIn('2 *9 4\n', loaded)
                self.assertGreater(self.arrival(loaded), expected)
                fresh = self.HEAD + self.PORTS.replace('z', escaped)
                occupied = fresh.replace('*PORTS', '*NAME_MAP\n*1 occupied\n*PORTS')
                left = occupied + self.INPUT
                right = source.replace(self.INPUT, '')
                for written, alias in ((kept, '*9'), (append_wires(fresh, wires), '*1'),
                                       (merge_spef(left, right), '*2')):
                    self.assertIn(f'{alias} "{port}"\n', written)
                    self.assertIn(f'*P {alias} O\n', written)
                    self.assertIn(f'1 {alias} 1\n', written)
                    self.assertIn(f'1 u1:Y {alias} 100\n', written)
                    parsed = read_spef(written)
                    self.assertEqual(parsed.wires, wires)
                    self.assertEqual(self.arrival(written), expected)
                    self.assertGreater(self.arrival(parsed.with_load(port, port, 4.)), expected)

    def test_representable_scaled_values_keep_timing(self):
        baseline = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        expected = self.arrival(baseline)
        scaled = re.sub(r'(?m) ([1-3])$', r' \g<1>e22', baseline).replace('1 FF', '1e-22 FF')
        scaled = scaled.replace('1 OHM', '1e-36 OHM').replace(' 100\n', ' 1e38\n')
        parsed = read_spef(scaled)
        written = write_clock_spef(scaled, parsed.wires)
        for text in (scaled, written):
            self.assertEqual(self.arrival(text), expected)
            loaded = read_spef(text).with_load('route', 'u0/Y', 4.)
            self.assertAlmostEqual(read_spef(loaded).wires['route'].capacitors['u0/Y'], 5.)
            self.assertGreater(self.arrival(loaded), expected)

    def test_direct_escaped_pin_delimiters_keep_the_native_endpoint_kind(self):
        baseline = self.HEAD + self.NAME_MAP + self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT
        escaped = baseline.replace('u0:Y', r'u0\:Y').replace('route:1', r'route\:1')
        wires = read_spef(escaped).wires
        self.assertEqual(wires, read_spef(baseline).wires)
        expected = self.arrival(baseline)
        self.assertEqual(self.arrival(escaped), expected)
        self.assertEqual(self.arrival(write_clock_spef(escaped, wires)), expected)

    def test_literal_port_dividers_and_instance_hierarchy_remain_annotated(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog = design.read_text().replace('BUF$1 u0 (.A(a), .Y(route));', 'stage h (.a(a), .y(route));')
        verilog += 'module stage(input a, output y);\nBUF$1 u0 (.A(a), .Y(y));\nendmodule\n'
        tcl.write_text(tcl.read_text().split('set_output_delay')[0] +
                       'report_checks -unconstrained -from a -digits 9\n')
        inputs = self.INPUT.replace('u0:', 'h/u0:')
        route = self.ROUTE.replace('u0:', 'h/u0:')
        for port, operand in (('foo/bar', r'foo\/bar'), ('foo/bar:baz', r'foo\/bar\:baz')):
            with self.subTest(port=port):
                design.write_text(verilog.replace('z', f'\\{port} '))
                head = self.HEAD + self.NAME_MAP + f'*9 {operand}\n' + self.PORTS.replace('z', '*9')
                routed = route + self.OUTPUT.replace('z', '*9')
                source = head + inputs + routed
                expected = self.arrival(source)
                wires = read_spef(source).wires
                fresh = self.HEAD + self.NAME_MAP + self.PORTS.replace('z', operand) + inputs
                outputs = [write_clock_spef(source, wires), append_wires(fresh, read_spef(head + routed).wires),
                           merge_spef(fresh, head + routed)]
                if ':' not in port:
                    direct = source.replace(f'*9 {operand}\n', '').replace('*9', operand)
                    self.assertEqual(self.arrival(direct), expected)
                    outputs.append(write_clock_spef(direct, read_spef(direct).wires))
                for written in outputs:
                    self.assertIn('*I h/u0:Y O', written)
                    self.assertEqual(read_spef(written).wires, wires)
                    self.assertEqual(self.arrival(written), expected)
                    self.assertGreater(self.arrival(read_spef(written).with_load(port, port, 4.)), expected)

    def test_literal_divider_in_cell_pins_keeps_full_annotation(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        lib.write_text(lib.read_text().replace('pin (Y)', r'pin ("Y\/Q")'))
        design.write_text(design.read_text().replace('.Y(', r'.\Y/Q ('))
        head = self.HEAD + self.NAME_MAP + self.PORTS
        placement = head + self.INPUT
        body = (self.ROUTE + self.OUTPUT).replace(':Y', r':Y\/Q')
        source = placement + body
        expected = self.arrival(source)
        self.assertEqual(round(expected, 3), 53.133)
        wires = read_spef(source).wires
        routed = read_spef(head + body).wires
        for writer, written in (
            ('merge', merge_spef(placement, head + body)),
            ('append', append_wires(placement, routed)),
            ('clock', write_clock_spef(source, wires)),
            ('rows', placement + ''.join(net_rows(net, wire, 1., 1.) for net, wire in routed.items())),
        ):
            with self.subTest(writer=writer):
                self.assertIn(r'*I u0:Y\/Q O', written)
                self.assertIn(r'*I u1:Y\/Q O *D ', written)
                self.assertEqual(read_spef(written).wires, wires)
                self.assertEqual(self.arrival(written), expected)

        for row in (r'1 u0:Y\/Q 1', r'1 u0:Y\/Q route:1 100'):
            with self.subTest(row=row):
                bad = body.replace(row, row.replace(r'\/', '/'))
                log = self.run_sta(placement + bad)
                self.assertRegex(log.stdout + log.stderr, r'Warning 1652: .*pin u0:Y/Q not found')
                self.assert_rejected_spef(head + bad, 'Unescaped SPEF divider in instance pin', placement)

    def assert_bus_writers(self, placement, routed, required_rows):
        source = placement + routed[routed.index('*D_NET'):]
        expected = self.arrival(source)
        self.assertEqual(round(expected, 3), 53.133)
        wires = read_spef(source).wires
        routed_wires = read_spef(routed).wires
        for writer, written in (
            ('merge', merge_spef(placement, routed)),
            ('append', append_wires(placement, routed_wires)),
            ('clock', write_clock_spef(source, wires)),
            ('rows', placement + ''.join(net_rows(net, wire, 1., 1.) for net, wire in routed_wires.items())),
        ):
            with self.subTest(writer=writer):
                for row in required_rows:
                    self.assertIn(row, written)
                self.assertEqual(read_spef(written).wires, wires)
                self.assertEqual(self.arrival(written), expected)

    def test_literal_bus_delimiters_in_cell_pins_round_trip(self):
        lib, design = self.work / 'cells.lib', self.work / 'design.v'
        lib.write_text(lib.read_text().replace('pin (Y)', 'pin ("Y[0]")'))
        head = self.HEAD + self.NAME_MAP + self.PORTS
        original = design.read_text().replace('.Y(', r'.\Y[0] (')
        for driver, escaped in (('u0', 'u0'), ('h/u0', r'h\/u0'), ('u0[0]', r'u0\[0\]')):
            with self.subTest(driver=driver):
                design.write_text(original.replace('u0', f'\\{driver}' if driver != 'u0' else driver))
                inputs = self.INPUT.replace('u0:', escaped + ':')
                body = (self.ROUTE + self.OUTPUT).replace('u0:', escaped + ':').replace(':Y', r':Y\[0\]')
                pin = escaped + r':Y\[0\]'
                self.assert_bus_writers(head + inputs, head + body,
                                        (f'*I {pin} O\n', r'*I u1:Y\[0\] O *D ', f'1 {pin} 1\n'))
                plain_pin = escaped + ':Y[0]'
                prefix = self.HEAD + self.NAME_MAP + f'*9 {driver}\n' + self.PORTS
                if driver != 'u0':
                    self.assertRaisesRegex(ValueError, 'Undeclared SPEF instance pin endpoint', read_spef,
                                           prefix + body.replace(f'1 {pin} 1', r'1 *9:Y\[0\] 1'))
                for row in (f'1 {pin} 1', f'1 {pin} route:1'):
                    bad = body.replace(row, row.replace(pin, plain_pin))
                    self.assertRaisesRegex(ValueError, 'Undeclared SPEF instance pin endpoint', read_spef, head + bad)
                self.assertNotEqual(read_spef(head + body).wires,
                                    read_spef(head + body.replace(pin, plain_pin)).wires)

    def test_literal_scalar_port_and_vector_bit_round_trip(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog = design.read_text()
        tcl.write_text(tcl.read_text().replace('get_ports z', 'all_outputs').replace('-to z', '-to [all_outputs]'))
        for scalar, port, other in ((True, r'z\[0\]', 'z[0]'), (False, 'z[0]', r'z\[0\]')):
            with self.subTest(scalar=scalar):
                design.write_text(verilog.replace('z', r'\z[0] ') if scalar else
                                  verilog.replace('output z', 'output [0:0] z').replace('.Y(z)', '.Y(z[0])'))
                quoted = '"' + port.replace('\\', '\\\\') + '"'
                head = self.HEAD + self.NAME_MAP + f'*9 {other}\n*10 {quoted}\n' + self.PORTS.replace('z', port)
                placement = head + self.INPUT
                body = self.ROUTE + self.OUTPUT.replace('z', port)
                required_rows = (f'*D_NET {port} 1\n', f'*P {port} O\n', f'1 {port} 1\n', f'1 u1:Y {port} 100\n')
                self.assert_bus_writers(placement, head + body, required_rows)
                mapped = body.replace(port, '*10')
                self.assert_bus_writers(placement, head + mapped, required_rows)
                self.assertEqual(read_spef(placement + mapped).wires, read_spef(placement + body).wires)
                self.assertGreater(self.arrival(read_spef(placement + mapped).with_load('z[0]', 'z[0]', 4.)),
                                   self.arrival(placement + mapped))
                for row in (f'1 {port} 1', f'1 u1:Y {port} 100'):
                    for operand in (other, '*9'):
                        with self.subTest(row=row, operand=operand):
                            bad = body.replace(row, row.replace(port, operand))
                            result = self.run_sta(placement + bad)
                            self.assertIn('Warning 1656', result.stdout + result.stderr)
                            self.assert_rejected_spef(head + bad, 'Undeclared SPEF port endpoint', placement)

    def test_literal_bus_port_keeps_escapes_in_a_new_quoted_alias(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        design.write_text(design.read_text().replace('z', r'\z[0]:q '))
        tcl.write_text(tcl.read_text().replace('get_ports z', 'all_outputs').replace('-to z', '-to [all_outputs]'))
        operand = r'z\[0\]\:q'
        ports = self.PORTS.replace('z', operand)
        placement = self.HEAD + ports + self.INPUT
        prefix = self.HEAD + self.NAME_MAP + f'*9 {operand}\n' + ports
        body = self.ROUTE + self.OUTPUT.replace('z', '*9')
        expected = self.arrival(prefix + self.INPUT + body)
        written = merge_spef(placement, prefix + body)
        self.assertIn(r'*1 "z\\[0\\]:q"' + '\n', written)
        self.assertEqual(self.arrival(written), expected)

    def test_inactive_bus_punctuation_preserves_aliases_and_capacitor_endpoints(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog = design.read_text()
        tcl.write_text(tcl.read_text().replace('get_ports z', 'all_outputs').replace('-to z', '-to [all_outputs]'))
        angle = self.HEAD.replace('*BUS_DELIMITER [ ]', '*BUS_DELIMITER < >')
        design.write_text(verilog.replace('output z', 'output [0:0] z').replace('.Y(z)', '.Y(z[0])'))
        head = angle + self.NAME_MAP + self.PORTS.replace('z', 'z[0]')
        self.assert_bus_writers(head + self.INPUT, head + self.ROUTE + self.OUTPUT.replace('z', 'z[0]'),
                                ('*D_NET z[0] 1\n', '*P z[0] O\n', '1 z[0] 1\n'))
        for head, (opening, closing) in ((self.HEAD, '()'), (self.HEAD, '{}'), (self.HEAD, '<>'), (angle, '<>'), (angle, '[]')):
            with self.subTest(bus=header(head, 'BUS_DELIMITER'), pair=opening + closing):
                name, escaped = f'z{opening}0{closing}', f'z\\{opening}0\\{closing}'
                quoted = escaped.replace('\\', '\\\\')
                alias_name = quoted if opening == '[' else name
                design.write_text(verilog.replace('z', f'\\{name}:q '))
                ports = self.PORTS.replace('z', escaped + r'\:q')
                placement = head + ports + self.INPUT
                prefix = head + self.NAME_MAP + f'*9 {escaped}\\:q\n' + ports
                body = self.ROUTE + self.OUTPUT.replace('z', '*9')
                expected = self.arrival(prefix + self.INPUT + body)
                self.assertAlmostEqual(expected, 53.132507324, places=6)
                for written in (merge_spef(placement, prefix + body),
                                append_wires(placement, read_spef(prefix + body).wires)):
                    self.assertIn(f'*1 "{alias_name}:q"\n', written)
                    self.assertEqual(self.arrival(written), expected)
                design.write_text(verilog.replace('z', f'\\{name} '))
                ports = self.PORTS.replace('z', escaped)
                placement = head + ports + self.INPUT
                body = self.ROUTE + self.OUTPUT.replace('z', escaped).replace(f'1 {escaped} 1', '1 *9 1')
                aliases = (f'"{quoted}"', name) if opening == '[' else (name, f'"{quoted}"')
                valid, invalid = (head + self.NAME_MAP + f'*9 {alias}\n' + ports + body for alias in aliases)
                full = valid.replace(body, self.INPUT + body)
                self.assertEqual(self.arrival(full), expected)
                self.assertEqual(header(valid, 'DELIMITER'), ':')
                self.assertEqual(read_spef(valid).wires[name].capacitors, {name: 1.})
                self.assertEqual(append_wires(valid, {}), valid)
                for inputs in ((placement, valid), (valid, placement)):
                    self.assertEqual(read_spef(merge_spef(*inputs)).wires, read_spef(full).wires)
                result = self.run_sta(invalid.replace(body, self.INPUT + body))
                log = result.stdout + result.stderr
                self.assertIn('Warning 1656', log)
                self.assertIn('45.236049652   data arrival time', log)
                self.assert_rejected_spef(invalid, 'Undeclared SPEF port endpoint', placement)

    def test_misplaced_instance_pin_delimiter_is_never_rewritten_as_hierarchy(self):
        design = self.work / 'design.v'
        verilog = design.read_text().replace('BUF$1 u0 (.A(a), .Y(route));', 'stage h (.a(a), .y(route));')
        design.write_text(verilog + 'module stage(input a, output y);\nBUF$1 u0 (.A(a), .Y(y));\nendmodule\n')
        head = self.HEAD + self.NAME_MAP + self.PORTS
        placement = head + self.INPUT.replace('u0:', 'h/u0:')
        route = self.ROUTE.replace('u0:', 'h/u0:')
        good = placement + route + self.OUTPUT
        self.arrival(good)
        escaped = r'h:u0\/Y'
        misplaced = route.replace('h/u0:Y', escaped)
        source = placement + misplaced + self.OUTPUT
        wires = read_spef(source).wires
        self.assertNotEqual(wires, read_spef(good).wires)
        for row in ('1 h/u0:Y 1', '1 h/u0:Y route:1 100'):
            with self.subTest(row=row):
                mixed = route.replace(row, row.replace('h/u0:Y', escaped))
                self.assert_rejected_spef(head + mixed, 'Undeclared SPEF instance pin endpoint', placement)

        routed = head + misplaced + self.OUTPUT
        for written in (
            source, merge_spef(placement, routed), append_wires(placement, read_spef(routed).wires),
            write_clock_spef(source, wires), placement + net_rows('route', wires['route'], 1., 1.) + self.OUTPUT,
        ):
            self.assertNotIn('*I h/u0:Y O', written)
            self.assertIn(f'*I {escaped} O', written)
            self.assertEqual(read_spef(written).wires, wires)
            result = self.run_sta(written)
            self.assertRegex(result.stdout + result.stderr, r'Warning 1652: .*pin h:u0\\/Y not found')

        unescaped = misplaced.replace(escaped, 'h:u0/Y') + self.OUTPUT
        result = self.run_sta(placement + unescaped)
        self.assertRegex(result.stdout + result.stderr, r'Warning 1652: .*pin h:u0/Y not found')
        self.assert_rejected_spef(head + unescaped, 'Unescaped SPEF divider in instance pin', placement)

    def test_load_edit_reuses_aliases_for_direct_literal_star_ports(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        verilog = design.read_text()
        tcl.write_text(tcl.read_text().replace('[get_ports z]', '[all_outputs]')
                       .replace('-to z', '-to [all_outputs]'))
        for port in ('*5', '*foo'):
            with self.subTest(port=port):
                design.write_text(verilog.replace('z', f'\\{port} '))
                source = (self.HEAD + self.NAME_MAP + f'*9 \\{port}\n' +
                          (self.PORTS + self.INPUT + self.ROUTE + self.OUTPUT).replace('z', '*9'))
                direct = source.replace('*P *9 O', f'*P \\{port} O')
                expected = self.arrival(source)
                self.assertEqual(self.arrival(direct), expected)
                loaded = read_spef(direct).with_load(port, port, 4.)
                self.assertIn('2 *9 4\n', loaded)
                self.assertAlmostEqual(read_spef(loaded).wires[port].capacitors[port], 5.)
                self.assertEqual(self.arrival(loaded), self.arrival(read_spef(source).with_load(port, port, 4.)))
                self.assertGreater(self.arrival(loaded), expected)

    def slash_port_spef(self):
        design, tcl = self.work / 'design.v', self.work / 'read.tcl'
        port, escaped = 'foo/bar', r'foo\/bar'
        design.write_text(design.read_text().replace('z', f'\\{port} '))
        tcl.write_text(tcl.read_text().split('set_output_delay')[0] +
                       'report_checks -unconstrained -from a -digits 9\n')
        head = self.HEAD + self.NAME_MAP + f'*8 "{port}"\n' + self.PORTS.replace('z', escaped)
        out = self.OUTPUT.replace('z', escaped).replace(f'*P {escaped} O', '*P *8 O')
        return head, out

    def test_slash_port_load_uses_an_rc_safe_operand(self):
        head, out = self.slash_port_spef()
        port, escaped = 'foo/bar', r'foo\/bar'
        source = head + self.INPUT + self.ROUTE + out
        baseline = self.arrival(source)
        control = source.replace(f'*D_NET {escaped} 1', f'*D_NET {escaped} 5')
        control = control.replace(f'1 {escaped} 1\n', f'1 {escaped} 1\n2 {escaped} 4\n')
        expected = self.arrival(control)
        self.assertGreater(expected, baseline)
        for alias in (False, True):
            with self.subTest(alias=alias):
                mapped = source.replace('*8 ', f'*9 {escaped}\n*8 ', 1) if alias else source
                loaded = read_spef(mapped).with_load(port, port, 4.)
                operand = '*9' if alias else escaped
                self.assertIn('*P *8 O\n', loaded)
                self.assertIn(f'2 {operand} 4\n', loaded)
                self.assertEqual(read_spef(loaded).wires[port].capacitors, {port: 5.})
                self.assertEqual(self.arrival(loaded), expected)

    def test_slash_port_rejects_unsafe_rc_endpoints(self):
        head, out = self.slash_port_spef()
        placement = head + self.INPUT + self.ROUTE
        self.arrival(placement + out)
        for row in (r'1 foo\/bar 1', r'1 u1:Y foo\/bar 100'):
            for operand in ('*8', 'foo/bar'):
                with self.subTest(row=row, operand=operand):
                    bad = out.replace(row, row.replace(r'foo\/bar', operand))
                    result = self.run_sta(placement + bad)
                    self.assertRegex(result.stdout + result.stderr, r'Warning 1656: .*pin foo/bar not found')
                    self.assert_rejected_spef(head + bad, 'Unsafe SPEF RC port endpoint', placement)


class EndpointTests(unittest.TestCase):
    HEAD = SpefMergeTests.HEADER
    PLACEMENT = SpefMergeTests.PLACEMENT
    ROUTE = SpefOpenStaTests.ROUTE

    def test_slash_keys_require_the_right_endpoint_kind(self):
        clean = self.ROUTE.replace('2 u1:A 2', '2 u1:A 1\n3 route:1 1')
        for row, endpoint, spelling in (('1 u0:Y 1', 'u0:Y', 'u0/Y'),
                                        ('1 u0:Y route:1 100', 'u0:Y', 'u0/Y'),
                                        ('2 route:1 u1:A 100', 'u1:A', 'u1/A'),
                                        ('2 route:1 u1:A 100', 'route:1', 'route/1'),
                                        ('3 route:1 1', 'route:1', 'route/1')):
            for alias in (False, True):
                with self.subTest(row=row, endpoint=endpoint, spelling=spelling, alias=alias):
                    route = clean.replace(row, row.replace(endpoint, '*6' if alias else spelling))
                    bad = self.HEAD + (f'*NAME_MAP\n*6 "{spelling}"\n' if alias else '') + route
                    for op, args in ((read_spef, (bad,)), (header, (bad, 'DELIMITER')),
                                     (append_wires, (bad, {})),
                                     (merge_spef, (self.PLACEMENT, bad)), (merge_spef, (bad, self.PLACEMENT))):
                        self.assertRaisesRegex(ValueError, 'Undeclared SPEF port endpoint', op, *args)

    def test_declared_slash_ports_and_delimited_nodes_round_trip(self):
        source = self.HEAD + '*NAME_MAP\n*1 route\n*5 u0\n*6 "top/out"\n' + self.ROUTE.replace(
            '*I u1:A I', '*P *6 O').replace('u1:A', r'top\/out').replace('u0:Y', '*5:Y').replace('route:1', '*1:1')
        wires = read_spef(source).wires
        wire = wires['route']
        self.assertEqual(wire.port_kinds, {'u0/Y': '*I', 'top/out': '*P'})
        self.assertEqual(wire.resistors, [('u0/Y', 'route/1', 100.), ('route/1', 'top/out', 100.)])
        merged = merge_spef(self.PLACEMENT, source)
        self.assertIn(r'*P top\/out O', merged)
        self.assertIn(r'2 route:1 top\/out 100', merged)
        self.assertEqual(read_spef(merged).wires['route'], wire)

    def test_mapless_writer_rejects_ports_with_pin_delimiters(self):
        for port in ('x:y', 'x:1'):
            with self.subTest(port=port):
                wire = Wire(terminals={port: 'O'}, capacitors={port: 1.})
                self.assertRaisesRegex(ValueError, 'pin delimiter.*name-map', net_rows, 'out', wire, 1., 1.)

    def test_load_edit_allocates_safe_alias_only_when_a_map_exists(self):
        for port in ('*5', '*foo', 'x:y'):
            with self.subTest(port=port):
                terminal = port.replace('*', r'\*').replace(':', r'\:')
                net = f'*D_NET out 0\n*CONN\n*P {terminal} O\n*CAP\n*END\n'
                self.assertRaisesRegex(ValueError, 'RC-safe name-map entry',
                                       read_spef(self.HEAD + net).with_load, 'out', port, 4.)
                mapped = read_spef(self.HEAD + '*NAME_MAP\n*1 occupied\n' + net)
                loaded = mapped.with_load('out', port, 4.)
                self.assertIn(f'*2 {terminal}\n', loaded)
                self.assertIn('1 *2 4\n', loaded)
                self.assertEqual(read_spef(loaded).wires['out'].capacitors, {port: 4.})

    def test_load_edit_allocates_safe_alias_for_mapped_mixed_separators(self):
        source = self.HEAD + '*NAME_MAP\n*1 "foo/bar:baz"\n*D_NET out 0\n*CONN\n*P *1 O\n*CAP\n*END\n'
        loaded = read_spef(source).with_load('out', 'foo/bar:baz', 4.)
        self.assertIn(r'*2 foo\/bar\:baz' + '\n', loaded)
        self.assertIn('1 *2 4\n', loaded)
        self.assertEqual(read_spef(loaded).wires['out'].capacitors, {'foo/bar:baz': 4.})


class Binary32Tests(unittest.TestCase):
    HEAD = SpefMergeTests.HEADER

    def source(self, *, cap_unit='1 FF', res_unit='1 OHM', total='1', cap='1', res='1', attribute=''):
        head = self.HEAD.replace('1 FF', cap_unit).replace('1 OHM', res_unit)
        return (head + f'*D_NET out {total}\n*CONN\n*P out O{attribute}\n*I u0:Y O\n'
                f'*CAP\n1 out {cap}\n*RES\n1 u0:Y out {res}\n*END\n')

    def test_reader_rejects_unsafe_unit_scales(self):
        for units in (dict(cap_unit='1e-31 FF'), dict(cap_unit='1e-30 FF'), dict(cap_unit='1e39 FF'),
                      dict(res_unit='1e36 KOHM'), dict(res_unit='1e-46 OHM'), dict(res_unit='1e-40 OHM'),
                      dict(res_unit='1e-39 KOHM')):
            with self.subTest(units=units):
                bad = self.source(**units)
                prefix = bad[:bad.index('*D_NET')]
                for op, args in ((read_spef, (bad,)), (header, (prefix, 'C_UNIT')),
                                 (append_wires, (prefix, {})), (write_clock_spef, (prefix, {}))):
                    self.assertRaisesRegex(ValueError, r'Invalid SPEF \*[CR]_UNIT', op, *args)

    def test_reader_rejects_unsafe_operands_and_si_products(self):
        for fields, message in (
            (dict(total='1e39'), 'net total'),
            (dict(total='1e-30', cap_unit='1e-10 FF'), 'net total'),
            (dict(total='0', cap='1e-46'), 'binary32'),
            (dict(total='0', cap='1e-40', cap_unit='1e20 FF'), 'binary32'),
            (dict(total='0', cap='1e-30', cap_unit='1e-10 FF'), 'binary32'),
            (dict(total='0', cap='1e-30'), 'binary32'),
            (dict(total='0', cap='1e30', cap_unit='1e30 FF'), 'binary32'),
            (dict(res='1e39', res_unit='1e-37 OHM'), 'binary32'),
            (dict(res='1e-46', res_unit='1e30 OHM'), 'binary32'),
            (dict(res='1e-26', res_unit='1e-20 OHM'), 'binary32'),
            (dict(res='1e-20', res_unit='1e-20 OHM'), 'binary32'),
            (dict(res='1e-45'), 'binary32'),
            (dict(res='1e16', res_unit='1e20 KOHM'), 'binary32'),
            (dict(attribute=' *C -1e-500 0'), 'binary32'),
            (dict(attribute=' *L 1e39'), 'binary32'),
            (dict(attribute=' *L 1e-30', cap_unit='1e-10 FF'), 'binary32'),
        ):
            with self.subTest(fields=fields):
                self.assertRaisesRegex(ValueError, message, read_spef, self.source(**fields))

    def test_writer_and_load_edits_reject_unsafe_values(self):
        wire = read_spef(self.source()).wires['out']
        for cap_scale, res_scale, bad_wire in (
            (1e-31, 1., wire),
            (1e-30, 1., wire),
            (1., 1e39, wire),
            (1., 1e-40, wire),
            (1e-22, 1., replace(wire, capacitors={'out': 1e17})),
            (1., 1., replace(wire, capacitors={'out': 1e-31})),
            (1e20, 1., replace(wire, capacitors={'out': 1e54})),
            (1., 1e-37, replace(wire, resistors=[('u0/Y', 'out', 100.)])),
            (1., 1e-20, replace(wire, resistors=[('u0/Y', 'out', 1e-46)])),
            (1., 1e23, replace(wire, resistors=[('u0/Y', 'out', 1e39)])),
        ):
            with self.subTest(cap_scale=cap_scale, res_scale=res_scale, wire=bad_wire):
                self.assertRaisesRegex(ValueError, 'binary32', net_rows, 'out', bad_wire, cap_scale, res_scale)
                prefix = self.HEAD.replace('1 FF', f'{cap_scale!r} FF').replace('1 OHM', f'{res_scale!r} OHM')
                for writer in (append_wires, write_clock_spef):
                    self.assertRaisesRegex(ValueError, r'binary32|Invalid SPEF \*[CR]_UNIT',
                                           writer, prefix, {'out': bad_wire})
        for fields, load in (({}, 1e-31), ({}, 1e-30), (dict(cap_unit='1e-22 FF'), 1e17),
                             (dict(cap_unit='1e20 FF'), 1e54), (dict(total='2e38', cap='2e38'), 2e38)):
            with self.subTest(fields=fields, load=load):
                self.assertRaisesRegex(ValueError, 'binary32', read_spef(self.source(**fields)).with_load,
                                       'out', 'out', load)

    def test_zero_and_minimum_normal_value_round_trip(self):
        minimum = repr(2.**-126)
        text = self.source(total='0', cap='0', res_unit=f'{minimum} OHM', attribute=' *C -0e-500 0e500')
        wires = read_spef(text).wires
        written = write_clock_spef(text, wires)
        self.assertEqual(read_spef(written).wires, wires)

    def test_writer_checks_range_before_shortening_decimal_values(self):
        minimum = 2.**-126
        maximum = (2. - 2.**-23) * 2.**127
        wire = read_spef(self.source(res=repr(maximum))).wires['out']
        self.assertIn(f'1 u0:Y out {maximum!r}\n', net_rows('out', wire, 1., 1.))
        for amount in (2.**-150, nextafter(minimum, 0.), nextafter(maximum, float('inf'))):
            with self.subTest(amount=amount):
                invalid = replace(wire, resistors=[('u0/Y', 'out', amount)])
                self.assertRaisesRegex(ValueError, 'binary32', net_rows, 'out', invalid, 1., 1.)
