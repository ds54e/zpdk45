# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the sealed publication, including live planted failures."""
import ast
import math
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all
from tools import artifact_ledger
from tools import v21_temp_publish as publication

ROOT = publication.ROOT
PUBLISHED = ROOT / publication.PUBLICATION
FILES = (*publication.ARTIFACTS, publication.RECEIPT)
ALLOWLIST = [
    *(publication.PUBLICATION / name for name in (*FILES, publication.MANIFEST)),
    Path('tools/v21_temp_publish.py'),
    Path('models/fit/limits.py'),
    Path('docs/limits.md'),
    Path('docs/decisions.md'),
    Path('REUSE.toml'),
    Path('tests/test_v21_temp_publication.py'),
]


def change_vth0(path):
    original = path.read_bytes()
    # Change one byte two places after the decimal point in the first threshold assignment.
    match = re.search(rb'^\+ vth0=[+-]?\d+\.\d(\d)', original, flags=re.M)
    if match is None:
        raise AssertionError('no generated threshold assignment')
    index = match.start(1)
    replacement = b'1' if match[1] == b'0' else b'0'
    path.write_bytes(original[:index] + replacement + original[index + 1:])


def rewrite_manifest(directory):
    (directory / publication.MANIFEST).write_bytes(publication.manifest_bytes(directory, FILES))


def coefficient_literals(tree):
    names = set(publication.diagnostics.TEMPERATURE_PARAMS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            assignments = [(key.value, value) for key, value in zip(node.keys, node.values, strict=True)
                           if isinstance(key, ast.Constant)]
        elif isinstance(node, ast.Call):
            assignments = [(keyword.arg, keyword.value) for keyword in node.keywords]
        else:
            continue
        for key, value in assignments:
            if key in names and is_number_literal(value):
                yield value.lineno
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) == 5:
            if all(is_number_literal(value) for value in node.elts):
                yield node.lineno


def is_number_literal(node):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) in (float, int)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='v21-temperature-test-')))
        self.copy = self.work / 'publication'

    def clone(self):
        shutil.copytree(PUBLISHED, self.copy)
        return self.copy

    def test_tampered_sha256sums(self):
        path = self.clone() / publication.MANIFEST
        manifest = path.read_bytes()
        path.write_bytes((b'1' if manifest[:1] == b'0' else b'0') + manifest[1:])
        with patch.object(publication.autofit, '_pinned_ngspice') as spice:
            with self.assertRaisesRegex(ValueError, 'manifest or artifact SHA-256 mismatch'):
                publication.verify(self.copy)
            spice.assert_not_called()

    def test_tampered_unselected_byte(self):
        path = self.clone() / publication.library_name('thkox')
        change_vth0(path)
        rewrite_manifest(self.copy)
        with self.assertRaisesRegex(ValueError, 'unselected-byte identity'):
            publication.verify(self.copy)

    def test_receipt_library_param_mismatch(self):
        device = publication.autofit.DEVICES[0]
        path = self.clone() / publication.fit_receipt(device)
        receipt = publication.read_receipt(path)
        lo, hi = publication.load_inputs(ROOT)[device][0]['param_bounds']['kt1']
        value = receipt['fitted_params']['kt1']
        receipt['fitted_params']['kt1'] = math.nextafter(value, hi if value == lo else lo)
        publication.write_receipt(path, receipt)
        rewrite_manifest(self.copy)
        with self.assertRaisesRegex(ValueError, 'receipt/library parameter mismatch'):
            publication.verify(self.copy)

    def test_nondefault_fit_settings_require_explicit_permission(self):
        with patch.object(publication.autofit, 'fit_temperature_params') as fit:
            for settings in ({'starts': publication.STARTS + 1}, {'max_nfev': publication.MAX_NFEV - 1}):
                with self.subTest(settings=settings):
                    with self.assertRaisesRegex(ValueError, 'production publication requires'):
                        publication.publish(self.copy, **settings)
            fit.assert_not_called()
        self.assertFalse(self.copy.exists())

    def test_existing_destination_requires_force(self):
        self.clone()
        with patch.object(publication.autofit, 'fit_temperature_params') as fit:
            with self.assertRaises(FileExistsError):
                publication.publish(self.copy)
            fit.assert_not_called()

    def test_nondefault_test_flag_passes_settings_to_live_fit_entry_point(self):
        starts = publication.STARTS + 1
        with patch.object(publication.autofit, 'fit_temperature_params', side_effect=ValueError('planted')) as fit:
            with self.assertRaisesRegex(ValueError, 'planted'):
                publication.publish(self.copy, starts=starts, allow_nondefault=True)
            fit.assert_called_once()
            self.assertEqual(fit.call_args.kwargs['starts'], starts)
        self.assertFalse(self.copy.exists())

    def test_force_exchanges_complete_directories(self):
        staging_parent = self.work / 'staging'
        staging_parent.mkdir()
        staged = staging_parent / 'publication'
        shutil.copytree(PUBLISHED, staged)
        publication.replace_publication(staged, self.copy, False)
        self.assertFalse(staged.exists())
        self.assertEqual(publication.manifest_bytes(self.copy, FILES),
                         (self.copy / publication.MANIFEST).read_bytes())
        shutil.copytree(PUBLISHED, staged)
        before = self.copy.stat().st_ino
        after = staged.stat().st_ino
        with self.assertRaises(FileExistsError):
            publication.replace_publication(staged, self.copy, False)
        (self.copy / publication.MANIFEST).write_text('corrupt\n')
        publication.replace_publication(staged, self.copy, True)
        self.assertEqual(self.copy.stat().st_ino, after)
        self.assertEqual(staged.stat().st_ino, before)
        self.assertEqual(publication.manifest_bytes(self.copy, FILES),
                         (self.copy / publication.MANIFEST).read_bytes())

    def test_fresh_publication_writes_0644_under_both_umasks(self):
        receipt = publication.read_receipt(PUBLISHED / publication.RECEIPT)

        def replay_fit(spec_path, *, out, **settings):
            source = PUBLISHED / publication.fit_receipt(spec_path.stem)
            out.mkdir()
            shutil.copyfile(source, out / source.name)
            return publication.read_receipt(source)

        with patch.object(publication.autofit, 'fit_temperature_params', side_effect=replay_fit), \
                patch.object(publication, 'live_metrics', return_value=(receipt['devices'], receipt['inverters'])):
            for mask in (0o022, 0o002):
                with self.subTest(umask=oct(mask)):
                    destination = self.work / f'publication-{mask:04o}'
                    previous = os.umask(mask)
                    try:
                        publication.publish(destination)
                    finally:
                        os.umask(previous)
                    for name in (*FILES, publication.MANIFEST):
                        self.assertEqual(stat.S_IMODE((destination / name).stat().st_mode), 0o644, name)

    def test_zero_hardcoded_coeffs_and_hygiene(self):
        planted = ast.parse(f"fitted = {{'kt1': {publication.STARTS!r}}}")
        self.assertEqual(list(coefficient_literals(planted)), [1])
        for path in (Path(publication.__file__), Path(__file__)):
            with self.subTest(path=path.name):
                self.assertEqual(list(coefficient_literals(ast.parse(path.read_text()))), [])

        publication.check_manifest(PUBLISHED, FILES)
        receipt = publication.read_receipt(PUBLISHED / publication.RECEIPT)
        self.assertEqual(receipt['artifacts'], {name: {'file_sha256': publication.digest(PUBLISHED / name)}
                                               for name in FILES if name != publication.RECEIPT})
        for name in (*FILES, publication.MANIFEST):
            path = PUBLISHED / name
            mode = path.lstat().st_mode
            self.assertTrue(stat.S_ISREG(mode), name)
            self.assertTrue(os.access(path, os.R_OK), name)
            self.assertFalse(mode & 0o111, name)
        self.assertEqual(len(ALLOWLIST), 14)
        impact = artifact_ledger.affected_artifacts(ALLOWLIST)
        self.assertEqual(impact['direct'], ['release_status'])
        self.assertEqual(impact['transitive'], [])
        self.assertEqual(impact['seal_table_warnings'], [])
        self.assertEqual(run_all.unregistered(), [])


class LivePublicationTests(unittest.TestCase):
    def setUp(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The live verification requires pinned ngspice')
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='v21-temperature-live-')))

    def test_combined_publication_verifies_live(self):
        receipt = publication.verify(PUBLISHED)
        for device, row in receipt['devices'].items():
            with self.subTest(device=device):
                self.assertEqual(row['nominal_27c_max_rel_delta'], 0.0)
                self.assertEqual(len(row['contract_temperatures_c']), 11)
                self.assertEqual(row['failed_targets'], [])
                self.assertEqual(row['gate'], {'status': 'pass', 'reasons': []})
                dense = row['dense_sweep']
                self.assertEqual((dense['points'], dense['converged'], dense['vsat_aborts']), (77, 77, 0))
                self.assertTrue(all(dense[key] for key in ('ion_decreasing', 'vth_decreasing', 'ioff_increasing')))
        for family, row in receipt['inverters'].items():
            with self.subTest(family=family):
                self.assertEqual(row['nominal_27c_delta_v'], 0.0)
                self.assertEqual([point['temperature_c'] for point in row['switching_thresholds']],
                                 list(publication.INVERTER_GRID))
                self.assertTrue(all(0 < point['vm_v'] < row['supply_v'] for point in row['switching_thresholds']))

    def test_verify_accepts_group_writable_files(self):
        copy = self.work / 'publication'
        shutil.copytree(PUBLISHED, copy)
        for name in (*FILES, publication.MANIFEST):
            (copy / name).chmod(0o664)
        self.assertEqual(publication.verify(copy), publication.read_receipt(PUBLISHED / publication.RECEIPT))

    def test_hvt_inverter_decks_use_bare_models(self):
        inputs = publication.load_inputs(ROOT)
        spice = publication.autofit._pinned_ngspice()
        results = publication.check_inverters(PUBLISHED, ROOT, inputs, spice, self.work)
        receipt = publication.read_receipt(PUBLISHED / publication.RECEIPT)
        self.assertEqual(results['hvt'], receipt['inverters']['hvt'])
        candidates = {f'hvt-{temp}': PUBLISHED / publication.library_name('hvt')
                      for temp in publication.INVERTER_GRID}
        for case, library in (candidates | {'hvt-base': ROOT / publication.FAMILY_BASE['hvt']}).items():
            with self.subTest(case=case):
                deck = (self.work / case / 'inverter.cir').read_text().splitlines()
                self.assertEqual([line for line in deck if line.startswith(('.lib', '.inc'))],
                                 [f'.lib "{library.as_posix()}" tt'])
                self.assertEqual([line.split()[:6] for line in deck if line.startswith(('M', 'X'))],
                                 [['Mn', 'out', 'in', '0', '0', 'nfet_hvt'],
                                  ['Mp', 'out', 'in', 'dd', 'dd', 'pfet_hvt']])

    def probe(self, device):
        spec, row = publication.load_inputs(ROOT)[device]
        return spec, publication.autofit.Probe(device, row, publication.autofit._pinned_ngspice(),
                                               spec['supply_v'], spec['length_nm'], spec['width_nm'])

    def measure(self, probe, library, temperatures, label):
        case = self.work / label
        case.mkdir()
        return publication.autofit._measure(probe, library, temperatures, case)

    def test_nominal_27c_dc_drift(self):
        _, probe = self.probe('nfet_hvt')
        name = publication.library_name('hvt')
        library = self.work / name
        shutil.copyfile(PUBLISHED / name, library)
        change_vth0(library)
        grid = (publication.NOMINAL,)
        base = self.measure(probe, ROOT / publication.FAMILY_BASE['hvt'], grid, 'baseline')[publication.NOMINAL]
        samples = self.measure(probe, library, grid, 'drift')
        with self.assertRaisesRegex(ValueError, '27 C relative DC delta .* is nonzero'):
            publication.exact_nominal(samples, base)

    def test_shipped_unfitted_negative_control(self):
        _, probe = self.probe('pfet_thkox')
        source = ROOT / publication.FAMILY_BASE['thkox']
        samples = self.measure(probe, source, publication.DENSE_GRID, 'thick-oxide')
        with self.assertRaisesRegex(ValueError, 'dense sweep failed.*Vsat.*not positive'):
            publication.check_dense(samples)
        aborts = [temp for temp, row in samples.items() if publication.diagnostics.VSAT_ABORT.search(
            row['error_summary'])]
        self.assertGreaterEqual(min(aborts), 99)

        spec, probe = self.probe('nfet_hvt')
        source = ROOT / publication.FAMILY_BASE['hvt']
        audit = publication.diagnostics.audit_model_temperature_params(
            source, probe.declaration['spice_model'], length_nm=probe.length_nm)
        contract = sorted(set(spec['fit_temperatures_c'] + spec['holdout_temperatures_c'])
                          | set(publication.diagnostics.REQUIRED_TEMPERATURES))
        samples = self.measure(probe, source, sorted(set(publication.DENSE_GRID) | set(contract)), 'high-threshold')
        with self.assertRaisesRegex(ValueError, 'vth_slope_(?:out_of_bounds|range_v_per_c)'):
            publication.check_contract(probe, audit, {temp: samples[temp] for temp in contract},
                                       spec, samples[publication.NOMINAL])
