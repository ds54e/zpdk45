# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the predictive MOS qualification gate and run the pinned temperature sweep."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models import qualification_matrix as qualification
from generators.symbols.schematic import thkox_library_source


SUPPLIES = {'core': (1.00, 1.10), 'hvt': (1.00, 1.10), 'thkox': (1.80, 1.80)}
CORNERS = {'core': ['tt', 'ss', 'ff'], 'hvt': ['tt'], 'thkox': ['tt']}
SAMPLES = {'core': [-40, 27, 125], 'hvt': [27], 'thkox': [25, 27]}
TEMPERATURES = (-40, 25, 27, 85, 100, 125)


def passing_measurement(case):
    temperature = int(case.name.rsplit('_', 1)[-1][:-1])
    return dict(converged=True, error_summary='', returncode=0, ion_a=1e-3,
                ioff_a=(temperature + 41) * 1e-12, vth_v=0.4 - temperature * 0.001)


class QualificationMatrixTests(unittest.TestCase):
    def setUp(self):
        self.matrix = qualification.load_matrix()
        self.rows = self.matrix['devices']
        build = qualification.ROOT / 'build'
        build.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix='qualification-test-', dir=build)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def test_schema_and_shipped_device_coverage(self):
        self.assertEqual(self.matrix['schema_version'], 1)
        self.assertEqual(set(self.rows), {f'{polarity}fet_{family}' for family in SUPPLIES for polarity in ('n', 'p')})
        for device, row in self.rows.items():
            family = device.split('_', 1)[1]
            with self.subTest(device=device):
                self.assertEqual(row['spice_model'], device)
                self.assertEqual(row.get('spice_wrapper'), None if family == 'core' else device + '_x')
                self.assertEqual(row['corners'], CORNERS[family])
                self.assertEqual(row['temperatures_c'], SAMPLES[family])
                self.assertEqual(row['temperature_range_c'], [SAMPLES[family][0], SAMPLES[family][-1]])
                self.assertEqual((row['nominal_v'], row['max_v']), SUPPLIES[family])
                status = 'qualified' if family == 'core' else 'tt_nominal_only'
                self.assertEqual(row['qualification_status'], status)
                if family != 'core':
                    self.assertIn('ss/ff corners', row['unqualified_gaps'])

    def test_load_rejects_missing_device_contract(self):
        shutil.copytree(qualification.ROOT / 'devices', self.work / 'devices',
                        ignore=shutil.ignore_patterns('nfet_core.json'))
        with self.assertRaisesRegex(qualification.QualificationError, r'device contract: nfet_core\.json'):
            qualification.load_matrix(qualification.ROOT / qualification.MATRIX_PATH, root=self.work)

    def test_load_rejects_missing_lib_section(self):
        root = qualification.ROOT
        shutil.copytree(root / 'devices', self.work / 'devices')
        shutil.copytree(root / 'models/lib', self.work / 'models/lib')
        library = self.work / 'models/lib/zpdk45_corner.lib'
        text = library.read_text().replace('.lib ss\n', '.lib bogus\n')
        library.write_text(text.replace('.endl ss\n', '.endl bogus\n'))
        with self.assertRaisesRegex(qualification.QualificationError, r'\.lib section ss'):
            qualification.load_matrix(root / qualification.MATRIX_PATH, root=self.work)

    def test_thick_oxide_uses_installed_library(self):
        root = qualification.ROOT
        installed = thkox_library_source(root)
        relative = installed.relative_to(root).as_posix()
        self.assertEqual(relative, 'models/fit/thkox/ac13/zpdk45_thkox.lib')
        for device in ('nfet_thkox', 'pfet_thkox'):
            with self.subTest(device=device):
                entries = self.rows[device]['libraries']['tt']
                self.assertEqual(entries, [relative])
                self.assertEqual(qualification.library_sources(root, device, 'tt', entries), [installed])

        path = self.work / 'matrix.json'
        self.rows['nfet_thkox']['libraries']['tt'] = ['models/lib/zpdk45_thkox.lib']
        path.write_text(json.dumps(self.matrix))
        with self.assertRaisesRegex(qualification.QualificationError, 'must use the installed thick-oxide library'):
            qualification.load_matrix(path)

    def test_load_checks_section_in_installed_thick_oxide_library(self):
        root = qualification.ROOT
        for folder in ('devices', 'models/lib', 'tech'):
            shutil.copytree(root / folder, self.work / folder)
        installed = thkox_library_source(root)
        library = self.work / installed.relative_to(root)
        library.parent.mkdir(parents=True)
        text = installed.read_text().replace('.lib tt\n', '.lib bogus\n')
        library.write_text(text.replace('.endl tt\n', '.endl bogus\n'))
        with self.assertRaisesRegex(qualification.QualificationError, r'zpdk45_thkox\.lib: .*\.lib section tt'):
            qualification.load_matrix(root / qualification.MATRIX_PATH, root=self.work)

    def test_load_rejects_spice_binding_mismatch(self):
        path = self.work / 'matrix.json'
        row = self.rows['nfet_hvt']
        for field in ('spice_model', 'spice_wrapper'):
            with self.subTest(field=field), patch.dict(row, {field: 'undeclared'}):
                path.write_text(json.dumps(self.matrix))
                with self.assertRaisesRegex(qualification.QualificationError, 'differs from its device contract'):
                    qualification.load_matrix(path)

    def test_rejects_tampered_core_and_hvt_limits(self):
        path = self.work / 'matrix.json'
        for family, samples, limits in (
            ('core', [-40, 27, 85, 125], [-40, 125]),
            ('hvt', [27, 85], [27, 85]),
        ):
            for polarity in ('n', 'p'):
                device = f'{polarity}fet_{family}'
                row = self.rows[device]
                cases = (
                    (dict(temperatures_c=samples, temperature_range_c=limits), 85, 'temperatures'),
                    (dict(temperature_range_c=[27, 100]), 27, 'temperatures'),
                    (dict(max_v=1.8), 27, 'supply limits'),
                    (dict(nominal_v=1.2, max_v=1.2), 27, 'supply limits'),
                )
                for changes, temperature, error in cases:
                    with self.subTest(device=device, changes=changes), patch.dict(row, changes):
                        path.write_text(json.dumps(self.matrix))
                        with self.assertRaisesRegex(qualification.QualificationError, error):
                            qualification.qualification_row(self.matrix, device)
                        with self.assertRaisesRegex(qualification.QualificationError, error):
                            qualification.require_qualified(device, corner='tt', temperature_c=temperature,
                                                            vdd_v=1.0, matrix=self.matrix)
                        with self.assertRaisesRegex(qualification.QualificationError, error):
                            qualification.load_matrix(path)

    def test_load_requires_matching_core_contract_for_each_hvt(self):
        root = qualification.ROOT
        for folder in ('devices', 'models/lib'):
            shutil.copytree(root / folder, self.work / folder)
        matrix = root / qualification.MATRIX_PATH
        for polarity, other in (('n', 'p'), ('p', 'n')):
            relative = Path(f'devices/hvt/{polarity}fet_hvt.json')
            original = (root / relative).read_text()
            contract = json.loads(original)
            error = f'interface must come from {polarity}fet_core'
            for parent in (None, f'{other}fet_core'):
                with self.subTest(device=contract['name'], parent=parent):
                    tampered = dict(contract, interface_from=parent)
                    if parent is None:
                        del tampered['interface_from']
                    (self.work / relative).write_text(json.dumps(tampered))
                    with self.assertRaisesRegex(qualification.QualificationError, error):
                        qualification.load_matrix(matrix, root=self.work)
            (self.work / relative).write_text(original)

    def test_accepts_all_declared_points_and_continuous_temperature_interiors(self):
        for device, row in self.rows.items():
            lower, upper = row['temperature_range_c']
            for corner in row['corners']:
                for temperature in (*row['temperatures_c'], (lower + upper) / 2):
                    for supply in (0.01, row['nominal_v'], row['max_v']):
                        with self.subTest(device=device, corner=corner, temperature=temperature, supply=supply):
                            qualification.require_qualified(device, corner=corner, temperature_c=temperature,
                                                            vdd_v=supply, matrix=self.matrix)
        qualification.require_qualified('nfet_core', corner='ss', temperature_c=125, vdd_v=1.0)

    def test_rejects_unqualified_corners_temperatures_and_voltages(self):
        for device, row in self.rows.items():
            family = device.split('_', 1)[1]
            lower, upper = row['temperature_range_c']
            nominal, maximum = SUPPLIES[family]
            for corner in ('tt', 'ss', 'ff', 'fs', 'sf', 'TT', None):
                for temperature in (*TEMPERATURES, lower - 0.001, upper + 0.001):
                    if corner in CORNERS[family] and lower <= temperature <= upper:
                        continue
                    with self.subTest(device=device, corner=corner, temperature=temperature):
                        with self.assertRaises(qualification.QualificationError):
                            qualification.require_qualified(device, corner=corner, temperature_c=temperature,
                                                            vdd_v=nominal, matrix=self.matrix)
            for vdd in (0, -0.01, maximum + 0.001, maximum + 0.01, 1.98 if family == 'thkox' else 1.8):
                with self.subTest(device=device, vdd=vdd), self.assertRaises(qualification.QualificationError):
                    qualification.require_qualified(device, corner='tt', temperature_c=27,
                                                    vdd_v=vdd, matrix=self.matrix)

    def test_rejects_unknown_devices_and_invalid_numbers(self):
        valid = {'corner': 'tt', 'temperature_c': 27, 'vdd_v': 1.0, 'matrix': self.matrix}
        for device in ('nfet_io', 'nfet_lvt', True, []):
            with self.subTest(device=device), self.assertRaises(qualification.QualificationError):
                qualification.require_qualified(device, **valid)
        for key in ('temperature_c', 'vdd_v'):
            for value in (True, False, float('nan'), float('inf'), -float('inf'), '27', None):
                with self.subTest(key=key, value=value), self.assertRaises(qualification.QualificationError):
                    qualification.require_qualified('nfet_core', **(valid | {key: value}))

    def test_zero_exit_cannot_hide_simulator_error(self):
        error = 'doAnalyses: DC solution failed\nError: no such vector i(vd)\n'
        invocation = subprocess.CompletedProcess(['ngspice'], 0, stdout=error)
        case = self.work / 'failed'
        with patch.object(qualification, 'run_process', return_value=invocation) as simulate:
            row = qualification.measure('ngspice', case, 'Control deck\n', 1.0, 50)
        self.assertEqual(simulate.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '1')
        self.assertEqual(row['returncode'], 0)
        self.assertFalse(row['converged'])
        self.assertEqual(row['error_summary'], error.strip())
        self.assertEqual((case / 'ngspice.log').read_text(), error)
        self.assertIsNone(row['ion_a'])
        self.assertIsNone(row['ioff_a'])
        self.assertIsNone(row['vth_v'])

    def test_only_qualified_simulation_failures_fail_the_report(self):
        failed = dict(converged=False, error_summary='DC simulation aborted', returncode=1,
                      ion_a=None, ioff_a=None, vth_v=None)

        def measure(_, case, deck, supply, length):
            if case.name in failures:
                return failed.copy()
            return passing_measurement(case)

        failures = {'pfet_thkox_125c'}
        with (patch.object(qualification, 'pinned_ngspice', return_value=('ngspice', '44.2')),
              patch.object(qualification, 'measure', side_effect=measure)):
            result = qualification.run(self.work)
            self.assertEqual(result['status'], 'pass')
            gap = result['temperature_gap_diagnostics']['pfet_thkox']['125']
            self.assertEqual(gap['error_summary'], failed['error_summary'])
            self.assertFalse(gap['converged'])
            self.assertIsNone(gap['ioff_ratio_vs_27c'])
            failures.add('pfet_thkox_27c')
            result = qualification.run(self.work)
        self.assertEqual(result['status'], 'fail')
        self.assertEqual(result['errors'], ['pfet_thkox tt 27 C: DC simulation aborted'])

    def test_accepting_any_hvt_negative_control_fails_the_report(self):
        require_qualified = qualification.require_qualified

        def measure(_, case, deck, supply, length):
            return passing_measurement(case)

        def allow_one(device, *, corner, temperature_c, vdd_v, matrix):
            if (device, corner, temperature_c, vdd_v) != (*accepted, 1.0):
                require_qualified(device, corner=corner, temperature_c=temperature_c, vdd_v=vdd_v, matrix=matrix)

        with (patch.object(qualification, 'pinned_ngspice', return_value=('ngspice', '44.2')),
              patch.object(qualification, 'measure', side_effect=measure),
              patch.object(qualification, 'require_qualified', side_effect=allow_one)):
            for device in ('nfet_hvt', 'pfet_hvt'):
                for corner, temperature in (('tt', 85), ('tt', 125), ('ss', 27)):
                    accepted = (device, corner, temperature)
                    with self.subTest(accepted=accepted):
                        result = qualification.run(self.work)
                        self.assertEqual(result['status'], 'fail')
                        self.assertFalse(result['negative_control_detected'])
                        self.assertEqual(result['errors'], [
                            f'qualification gate accepted the {device} {corner} {temperature} C negative control'])

    def test_live_pinned_ngspice_sweep(self):
        result = qualification.run(self.work)
        self.assertEqual(result['tool_versions'], {'ngspice': '44.2'})
        self.assertEqual(result['status'], 'pass', result['errors'])
        self.assertEqual(result, json.loads((self.work / 'result.json').read_text()))
        self.assertTrue(result['negative_control_detected'])
        self.assertEqual(result['corner'], 'tt')
        installed = thkox_library_source(qualification.ROOT)
        expected_library = dict(path=installed.relative_to(qualification.ROOT).as_posix(),
                                sha256=sha256(installed.read_bytes()).hexdigest())
        for device in ('nfet_thkox', 'pfet_thkox'):
            self.assertEqual(result['probe_libraries'][device], expected_library)
        diagnostics = result['temperature_gap_diagnostics']
        self.assertEqual(diagnostics.keys(), self.rows.keys())
        qualified_count = 0
        for device, rows in diagnostics.items():
            family = device.split('_', 1)[1]
            self.assertEqual(set(rows), {str(t) for t in TEMPERATURES})
            for temperature in TEMPERATURES:
                row = rows[str(temperature)]
                with self.subTest(device=device, temperature=temperature):
                    self.assertTrue((self.work / row['log']).is_file())
                    self.assertTrue({'converged', 'error_summary', 'ion_a', 'ioff_a',
                                     'vth_v', 'ioff_ratio_vs_27c'}.issubset(row))
                    self.assertEqual(row['qualified'], family == 'core' or temperature in SAMPLES[family])
                    if row['qualified']:
                        qualified_count += 1
                        self.assertTrue(row['converged'], row['error_summary'])
                        self.assertEqual(row['returncode'], 0)
                        self.assertEqual(row['error_summary'], '')
                        self.assertGreater(row['ioff_a'], 0)
                        self.assertGreater(row['ion_a'], 1e3 * row['ioff_a'])
                        vdd = SUPPLIES[family][0]
                        self.assertLess(0.1 * vdd, row['vth_v'])
                        self.assertLess(row['vth_v'], 0.9 * vdd)
                    if row['ioff_a'] is not None:
                        self.assertEqual(row['ioff_ratio_vs_27c'], row['ioff_a'] / rows['27']['ioff_a'])
                    else:
                        self.assertIsNone(row['ioff_ratio_vs_27c'])
                        self.assertTrue(row['error_summary'])
        self.assertEqual(qualified_count, 18)
        for temperature, vsat in (('100', '-167.362'), ('125', '-2915.99')):
            with self.subTest(device='pfet_thkox', temperature=temperature):
                row = diagnostics['pfet_thkox'][temperature]
                fatal = f'Fatal: Vsat at current temperature = {vsat} is not positive.'
                self.assertEqual(row['returncode'], 0)
                self.assertIs(row['converged'], False)
                self.assertIn(fatal, row['error_summary'].splitlines())
                self.assertIn(fatal, (self.work / row['log']).read_text().splitlines())
                for key in ('ion_a', 'ioff_a', 'vth_v', 'ioff_ratio_vs_27c'):
                    self.assertIsNone(row[key])
        for device in ('nfet_core', 'pfet_core'):
            rows = diagnostics[device]
            self.assertLess(rows['-40']['ioff_a'], rows['27']['ioff_a'])
            self.assertLess(rows['27']['ioff_a'], rows['125']['ioff_a'])
            thresholds = [rows[str(t)]['vth_v'] for t in TEMPERATURES]
            self.assertTrue(all(low > high for low, high in zip(thresholds, thresholds[1:])))
