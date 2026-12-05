# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify regulator condition and acquisition coverage without ngspice."""
from dataclasses import astuple
import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


class ReleaseTests(unittest.TestCase):
    def test_conditions_require_a_canonical_matching_installed_release(self):
        from checks.examples.ldo.conditions import check

        build = check.ROOT/'build'
        build.mkdir(exist_ok=True)
        root = Path(self.enterContext(TemporaryDirectory(dir=build)))
        kit = root/'build/pdk'
        marker = kit/'tech/kit.json'
        marker.parent.mkdir(parents=True)
        (kit/check.DESIGN).parent.mkdir(parents=True)
        shutil.copyfile(check.ROOT/check.DESIGN, kit/check.DESIGN)
        (root/check.DESIGN).parent.mkdir(parents=True)
        shutil.copyfile(check.ROOT/check.DESIGN, root/check.DESIGN)
        error = '^select and install kit 1.4 or later with make pdk$'

        with patch.object(check, 'ROOT', root):
            for selected, invalid in (
                ((1, 4), ('v1.4', '1.04', '01.4', '１.４', '1.5')),
                ((1, 5), ('v1.5', '1.05', '01.5', '１.５', '1.4')),
            ):
                with patch.object(check, 'kit_version', return_value=selected):
                    marker.write_text(json.dumps({'version': '.'.join(map(str, selected))}))
                    with (self.subTest(accepted=selected),
                          patch.object(check.bench, 'load_spec', side_effect=RuntimeError('load installed spec')) as load,
                          self.assertRaisesRegex(RuntimeError, '^load installed spec$')):
                        check.run(root)
                    load.assert_called_once_with(kit/check.SPEC)

                    documents = ([], 123, None, {}, *({'version': value} for value in (*invalid, 1.4, None, True)))
                    for document in documents:
                        with self.subTest(selected=selected, document=document), self.assertRaisesRegex(ValueError, error):
                            marker.write_text(json.dumps(document))
                            check.run(root)
                    with self.assertRaisesRegex(ValueError, error):
                        marker.write_bytes(b'{')
                        check.run(root)
                    marker.unlink()
                    with self.assertRaisesRegex(ValueError, error):
                        check.run(root)
                    marker.mkdir()
                    with self.assertRaisesRegex(ValueError, error):
                        check.run(root)
                    marker.rmdir()

            with patch.object(check, 'kit_version', return_value=(1, 4)):
                for raw in (
                    '{"version": "1.4", "selectable_versions": ["1.2", "1.3"]}',
                    '{"version": "1.4", "components": []}',
                    '{"version": "1.4", "selectable_versions": ["1.4", "1.04"]}',
                    '{"version": "1.4", "selectable_versions": ["1.4", "1.3"]}',
                    '{"version": "1.5", "version": "1.4"}',
                    '{"version": "1.4", "version": "1.4"}',
                    '{"version":"1.4","x":NaN}',
                    '{"version":"1.4","x":Infinity}',
                    '{"version":"1.4","x":-Infinity}',
                ):
                    with self.subTest(marker=raw), self.assertRaisesRegex(ValueError, error):
                        marker.write_text(raw)
                        check.run(root)

            with patch.object(check, 'kit_version', return_value=(1, 3)), self.assertRaisesRegex(ValueError, error):
                marker.write_text('{"version":"1.3"}')
                check.run(root)


@unittest.skipUnless(kit_version() >= (1, 4), 'regulator conditions require kit version 1.4')
class LdoConditionTests(unittest.TestCase):
    def setUp(self):
        from checks.examples.ldo.conditions import check
        from tests.test_ldo_bench import fake_log, good_traces

        self.check = check
        self.probe = check.probe
        self.spec = check.bench.load_spec()
        self.design = check.generate.load_design(check.ROOT/check.DESIGN, self.spec)
        self.circuit = check.netlist.render(self.design)
        self.points = check.approved_points(self.spec)
        self.fake_log = fake_log
        self.traces = good_traces()
        self.version = '44.2'
        build = check.ROOT/'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        self.kit = self.work/'kit with spaces'
        self.libdir = self.kit/check.LIBDIR
        self.libdir.mkdir(parents=True)
        for name in ('zpdk45_mc.lib', 'zpdk45_corner.lib', 'zpdk45_passive.lib'):
            shutil.copyfile(check.ROOT/'models/lib'/name, self.libdir/name)
        self.references = {
            point.temperature_c: {corner: (-i*1e-5, i*1e-6)
                                  for i, corner in enumerate(self.probe.CORNERS, start=1)}
            for point in self.points
        }
        self.resistances = {point.temperature_c: 55 for point in self.points}

    def prepare(self, point, text=None):
        return self.check.prepare(self.spec, point, self.kit,
                                  self.circuit if text is None else text, self.design)

    def simulate(self, prepared, acquisition, *, deck_text=None, omit=None, status=0, probe_temperature=None):
        point = prepared.point
        deck = prepared.decks[acquisition]
        trace = self.traces[acquisition]
        currents = self.references[point.temperature_c][point.corner]
        temperature = point.temperature_c if probe_temperature is None else probe_temperature
        values = (temperature, *currents, -self.probe.SUPPLY_V/self.resistances[point.temperature_c])
        readback = ' '.join(self.probe.COLUMNS)+'\n'+' '.join(map(str, values))+'\n'

        def child(argv, *, cwd, **kwargs):
            self.assertEqual(list(cwd.iterdir()), [cwd/'circuit.cir'])
            self.assertEqual(kwargs['timeout'], 300)
            for filename, contents in (('wave.dat', trace.wave), ('op.dat', trace.operating_point),
                                       (self.probe.READBACK, readback)):
                if contents is not None and filename != omit:
                    (cwd/filename).write_text(contents, encoding='ascii')
            plots = (1, 1) if acquisition.kind == 'ac' else (1,)
            log = self.fake_log(deck.token, (*plots, len(trace.wave.splitlines())-1),
                                self.version, point.temperature_c)
            return subprocess.CompletedProcess(argv, status, stdout=log)

        with patch.object(self.probe.subprocess, 'run', side_effect=child):
            return self.probe.simulate(Path('ngspice'), self.work, 'control', deck_text or deck.text)

    def read_case(self, prepared):
        invocations = {acquisition: self.simulate(prepared, acquisition) for acquisition in prepared.decks}
        return self.check.read_case(self.spec, prepared, invocations, self.version)

    def row(self, point, readback):
        return self.check.verified_row(point, readback, self.references, self.resistances)

    def test_each_acquisition_checks_the_selected_cards_and_both_outputs(self):
        self.assertEqual(tuple(map(astuple, self.points)), (('tt', 27), ('ss', 125), ('ff', -40)))
        for point in self.points:
            with self.subTest(point=point):
                prepared = self.prepare(point)
                core = 'zpdk45_mc.lib' if point.corner == 'tt' else 'zpdk45_corner.lib'
                cards = (f'.lib "{self.libdir/core}" {point.corner}',
                         f'.lib "{self.libdir/"zpdk45_passive.lib"}" typ', f'.temp {point.temperature_c}')
                for batch in prepared.decks.values():
                    self.assertEqual(self.check.selector_cards(batch.text), cards)
                    self.assertEqual(batch.text.count(self.circuit.strip()), 1)
                    self.assertIn('\n.control\n'+'\n'.join(self.probe.readback_commands())+'\n', batch.text)
                    self.assertEqual(batch.text.count('\n.control\n'), 1)
                result = self.row(point, self.read_case(prepared))
                self.assertEqual(result['verified_acquisitions'], 7)
                self.assertEqual(result['probe']['temperature_c'], point.temperature_c)
                n, p = self.references[point.temperature_c][point.corner]
                self.assertEqual((result['probe']['n_current_a'], result['probe']['p_current_a']), (n, p))
                self.assertEqual(result['verdict'], 'pass')
                self.assertEqual(result['maximum_dc_error_v'], 0)
                self.assertAlmostEqual(result['minimum_phase_margin_deg'], 80)

    def test_mixed_condition_missing_duplicate_extra_and_reordered_rows(self):
        readbacks = {point: self.read_case(self.prepare(point)) for point in self.points}
        rows = [self.row(point, readbacks[point]) for point in self.points]
        controls = self.check.native_controls(self.points, rows, readbacks, self.references, self.resistances)
        self.assertEqual([control['detected'] for control in controls], [True, True])
        self.assertEqual(controls[0]['control'], 'slow-hot-under-fast-cold-key')
        self.assertRegex(controls[0]['diagnostic'], '^MOS_CORNER_MISMATCH:.*TEMPERATURE_MISMATCH')
        self.assertEqual(controls[1]['diagnostic'], 'MISSING_CONDITION: ss/125')
        self.assertEqual(self.check.inventory_errors(self.points, reversed(rows)), [])
        self.assertEqual(self.check.inventory_errors(self.points, [rows[0], rows[0], rows[2]]),
                         ['MISSING_CONDITION: ss/125', 'DUPLICATE_CONDITION: tt/27'])
        extra = dict(rows[0], corner='fs')
        self.assertEqual(self.check.inventory_errors(self.points, rows+[extra]), ['UNEXPECTED_CONDITION: fs/27'])

    def test_mismatched_probe_in_last_acquisition_refuses_the_case(self):
        point = self.points[0]
        prepared = self.prepare(point)
        last = next(reversed(prepared.decks))
        invocations = {
            acquisition: self.simulate(prepared, acquisition, probe_temperature=125 if acquisition == last else None)
            for acquisition in prepared.decks
        }
        readback = self.check.read_case(self.spec, prepared, invocations, self.version)
        with self.assertRaisesRegex(self.probe.ReadbackError, '^TEMPERATURE_MISMATCH: ac:'):
            self.row(point, readback)

    def test_changed_section_with_original_key_and_typical_library_mismatch(self):
        typical, slow, _ = self.points
        prepared = self.prepare(slow)
        acquisition = next(iter(prepared.decks))
        deck = prepared.decks[acquisition].text
        changed = deck.replace(prepared.cards[0], prepared.cards[0].removesuffix(' ss')+' ff')
        invocation = self.simulate(prepared, acquisition, deck_text=changed)
        with self.assertRaisesRegex(self.probe.ReadbackError, '^SECTION_MISMATCH:'):
            self.check.read_acquisition(prepared, acquisition, invocation, self.version)

        # Give the copied library a TT section so selector validation succeeds.
        # The bench comparison must refuse the different library itself.
        corner = self.libdir/'zpdk45_corner.lib'
        with corner.open('a', encoding='utf-8') as library:
            library.write('\n.lib tt\n.endl tt\n')
        with patch.object(self.check.selection, 'selectors', return_value=[
            (corner.name, 'tt'), ('zpdk45_passive.lib', 'typ'),
        ]), self.assertRaisesRegex(ValueError, '^BENCH_CARD_MISMATCH:'):
            self.prepare(typical)

    def test_direct_pass_mos_and_changed_design_inventory_are_refused(self):
        original = next(line for line in self.circuit.splitlines() if line.startswith('XMPASS '))
        direct = original[1:].replace('pfet_core_x', 'pfet_core')
        changed_gate = original.replace('PASS_GATE', 'VREF')
        for text, diagnostic in (
            (self.circuit.replace(original, direct, 1), 'DIRECT_TYPICAL_MOS: pfet_core'),
            (self.circuit.replace(original, changed_gate, 1), 'LDO_DEVICE_INVENTORY'),
            (self.circuit.replace('VOUT FB\n', 'FB VOUT\n', 1), 'LDO_PORT_INVENTORY'),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(ValueError, f'^{diagnostic}$'):
                self.prepare(self.points[0], text)

    def test_old_tables_cannot_mask_omissions_and_tool_errors_are_distinct(self):
        prepared = self.prepare(self.points[0])
        acquisition = next(iter(prepared.decks))
        old = self.simulate(prepared, acquisition)
        self.check.read_acquisition(prepared, acquisition, old, self.version)
        for omitted, diagnostic in (
            ('wave.dat', r'LDO_BATCH_READBACK: ngspice_missing_table: wave\.dat'),
            (self.probe.READBACK, 'READBACK_MISSING'),
        ):
            fresh = self.simulate(prepared, acquisition, omit=omitted)
            self.assertNotEqual(fresh.directory, old.directory)
            self.assertEqual(fresh.directory.parent, old.directory.parent)
            self.assertTrue((old.directory/omitted).is_file())
            with self.subTest(omitted=omitted), self.assertRaisesRegex(self.probe.ReadbackError, f'^{diagnostic}$'):
                self.check.read_acquisition(prepared, acquisition, fresh, self.version)
        failed_child = self.simulate(prepared, acquisition, status=1)
        with self.assertRaisesRegex(self.probe.ReadbackError, '^SIMULATOR_EXIT: 1$'):
            self.check.read_acquisition(prepared, acquisition, failed_child, self.version)

    def test_regulator_failure_survives_valid_probes(self):
        from tests.test_ldo_bench import dc_table

        point = self.points[0]
        prepared = self.prepare(point)
        acquisition = next(iter(prepared.decks))
        self.traces[acquisition] = self.check.measure.Trace(dc_table(acquisition.load_a, (.766,)*3))
        result = self.row(point, self.read_case(prepared))
        self.assertEqual(result['verdict'], 'fail')
        self.assertIn('dc_accuracy', result['failed_checks'])
        self.assertIn('load_span', result['failed_checks'])
        self.assertEqual(result['maximum_dc_error_v'], .016)

    def test_release_owns_and_installs_both_files_only_at_1_4(self):
        from checks import run_all
        from generators.klayout import pdk, release

        check_path = f'checks/{self.check.NAME}/check.py'
        paths = (check_path, 'tests/test_ldo_conditions.py')
        owner = release.checkout_ownership()
        self.assertEqual(run_all.SCRIPTS[self.check.NAME], check_path)
        for selected in ((1, 4), (1, 1)):
            expected = selected == (1, 4)
            installation = self.work/f'install-{selected[1]}'
            with (patch.object(release, 'kit_version', return_value=selected),
                  patch.object(self.check.generate, 'install')):
                pdk.install_ldo_bench(installation)
            for path in paths:
                with self.subTest(selected=selected, path=path):
                    self.assertEqual(owner.files[path], '1.4')
                    self.assertEqual(owner.includes(path, selected), expected)
                    self.assertEqual((installation/path).is_file(), expected)
                    if expected:
                        self.assertEqual((installation/path).read_bytes(), (self.check.ROOT/path).read_bytes())
