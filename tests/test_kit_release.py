# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise both technologies and the installed thin-oxide reader from one tree."""
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.kit.inventory.check import expected_files, scan_contents, InventoryError, verify
from generators.klayout import generate, lvs, pdk, release
from generators.sram.install import verify_views
from tests.release_support import FUTURE, NEWER, NEWER_NUMBER, SELECTABLE, THIN_NUMBER, THIN_RELEASE


class KitReleaseTests(unittest.TestCase):
    def test_ac_range_ownership_normalizes_relative_paths(self):
        paths = (release.AC_RANGE, f'./{release.AC_RANGE}',
                 'devices//thkox/ac_range.json', 'devices/thkox/./ac_range.json')
        declaration = {'schema_version': 1}
        for relative in paths:
            for path_type in (str, Path, PurePosixPath):
                path = path_type(relative)
                for selected in ((1, 1), (1, 2), (1, 3)):
                    with self.subTest(relative=relative, path_type=path_type, selected=selected):
                        included = selected == (1, 3)
                        self.assertEqual(release.includes(path, selected), included)
                        self.assertEqual(release.includes(path, selected, declaration), included)
                self.assertIsNone(release.device_name(path, declaration))

    def test_ac_range_ownership_normalizes_absolute_paths(self):
        paths = (str(release.ROOT / release.AC_RANGE),
                 f'{release.ROOT}/./devices//thkox/./ac_range.json',
                 f'/{release.ROOT / release.AC_RANGE}')
        declaration = {'schema_version': 1}
        for absolute in paths:
            for path_type in (str, Path, PurePosixPath):
                path = path_type(absolute)
                for selected in ((1, 1), (1, 2), (1, 3)):
                    with self.subTest(absolute=absolute, path_type=path_type, selected=selected):
                        included = selected == (1, 3)
                        self.assertEqual(release.includes(path, selected), included)
                        self.assertEqual(release.includes(path, selected, declaration), included)

    def test_absolute_release_paths_must_be_inside_the_kit_root(self):
        paths = (release.ROOT, release.ROOT.parent / release.AC_RANGE,
                 release.ROOT.with_name(release.ROOT.name + '-other') / release.AC_RANGE)
        for absolute in paths:
            for path_type in (str, Path, PurePosixPath):
                with self.subTest(absolute=absolute, path_type=path_type):
                    with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                        release.includes(path_type(absolute), (1, 3))

    def test_absolute_release_paths_use_the_projected_kit_root(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('tech', 'devices'):
                shutil.copytree(release.ROOT / name, root / name)
            for selected in ((1, 1), (1, 2), (1, 3)):
                with self.subTest(selected=selected):
                    projection = release.Projection(root / 'tech', selected)
                    self.assertEqual(projection.includes(root / release.AC_RANGE), selected == (1, 3))
                    with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                        projection.includes(release.ROOT / release.AC_RANGE)

    def test_absolute_release_paths_resolve_symlinks_before_checking_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            kit = scratch / 'kit'
            for name in ('tech', 'devices'):
                shutil.copytree(release.ROOT / name, kit / name)
            kit_alias = scratch / 'alias'
            kit_alias.symlink_to(kit, target_is_directory=True)
            range_alias = kit / 'range.json'
            range_alias.symlink_to(release.AC_RANGE)
            outside_file = scratch / 'outside.json'
            outside_file.touch()
            outward_link = kit_alias / 'outward.json'
            outward_link.symlink_to(outside_file)

            missing_target = kit / 'models/targets/thkox/ac13/n-fit.json'
            self.assertFalse(missing_target.exists())
            for selected in ((1, 1), (1, 2), (1, 3)):
                projection = release.Projection(kit_alias / 'tech', selected)
                for path in (kit / release.AC_RANGE, kit_alias / release.AC_RANGE, range_alias):
                    with self.subTest(path=path, selected=selected):
                        self.assertEqual(projection.includes(path), selected == (1, 3))
                with self.subTest(selected=selected):
                    self.assertEqual(projection.includes(missing_target), selected >= (1, 2))
                with self.subTest(path=outward_link, selected=selected):
                    with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                        projection.includes(outward_link)

    def test_reject_parent_directory_segments_in_release_paths(self):
        paths = ('devices/thkox/../thkox/ac_range.json',
                 'devices/thkox/../thkox/ac13/n-fit.json',
                 'models/targets/thkox/../thkox/ac13/n-fit.json',
                 '../tech/kit.json', '../outside.json', 'devices/../../etc/passwd')
        for relative in paths:
            for path_type in (str, Path, PurePosixPath):
                path = path_type(relative)
                for selected in ((1, 1), (1, 2), (1, 3)):
                    with self.subTest(relative=relative, path_type=path_type, selected=selected):
                        with self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'"):
                            release.includes(path, selected)

    def test_reject_parent_directory_segments_in_absolute_release_paths(self):
        path = release.ROOT / 'devices/..' / release.AC_RANGE
        with self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'"):
            release.includes(path, (1, 3))

    def test_device_name_rejects_parent_directory_segments_before_extracting_suffix(self):
        declaration = {'schema_version': 1}
        paths = ('devices/thkox/../thkox/ac_range.json',
                 release.ROOT / 'devices/..' / release.AC_RANGE)
        for location in paths:
            with self.subTest(location=location):
                with self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'"):
                    release.device_name(location, declaration)

    def test_ac_model_target_path_inherits_thick_oxide_release(self):
        path = PurePosixPath('models/targets/thkox/ac13/n-fit.json')
        for selected, included in (((1, 1), False), ((1, 2), True), ((1, 3), True)):
            with self.subTest(selected=selected):
                self.assertEqual(release.includes(path, selected), included)
                self.assertEqual(release.includes(release.ROOT / path, selected), included)

    def test_routed_io_setup_is_installed_only_at_1_4(self):
        with tempfile.TemporaryDirectory() as folder:
            for selected in ((1, 3), (1, 4)):
                with self.subTest(selected=selected):
                    kit = Path(folder)/f'kit-{selected[1]}'
                    projection = release.Projection(selected=selected)
                    pdk.install_inputs(kit, projection)
                    pdk.install_netgen_setups(kit, kit/'tech')
                    enabled = selected == (1, 4)
                    for path in (lvs.ROUTED_IO_SETUP, 'checks/lvs/io_routed/check.py',
                                 'tests/test_io_routed_lvs.py'):
                        self.assertEqual(projection.includes(path), enabled, path)
                    self.assertEqual((kit/lvs.ROUTED_IO_SETUP).is_file(), enabled)
                    core = kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
                    self.assertTrue(core.is_file())
                    self.assertNotIn('nfet_thkox', core.read_text())
                    if enabled:
                        setup = (kit/lvs.ROUTED_IO_SETUP).read_text()
                        for device in ('nfet_thkox', 'pfet_thkox'):
                            for number in (1, 2):
                                self.assertIn(f'property "-circuit{number} {device}" parallel disable', setup)

    def test_clean_make_pdk_at_both_versions_and_installed_sram_at_1_1(self):
        self.assertTrue(release.reached('1.2', NEWER_NUMBER), 'The newer kit must reach thick oxide')
        cases = dict.fromkeys(SELECTABLE, SELECTABLE)
        cases.setdefault(THIN_RELEASE, (THIN_RELEASE, NEWER))
        cases.setdefault('1.2', ('1.2', '1.3'))
        for version, pair in cases.items():
            with self.subTest(version=version), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'source'
                shutil.copytree(pdk.ROOT, source, ignore=shutil.ignore_patterns(
                    '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
                marker = source / 'tech/kit.json'
                marker.write_text(json.dumps(dict(release.read(marker), version=version, selectable_versions=pair)))
                self.assertFalse((source/'build').exists())
                result = subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=source,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                installed = source/'build/pdk'
                self.assertEqual(release.kit_version(installed/'tech'), release.version(version))
                projection = release.Projection(source/'tech')
                modules = 'generators/pcells'
                expected = {p.name for p in (source/modules).glob('*.py')
                            if projection.includes(f'{modules}/{p.name}')}
                self.assertEqual({p.name for p in (installed/modules).glob('*.py')}, expected)
                self.check_inventory_body_modes(installed, projection.version)
                if projection.version >= (1, 3):
                    self.assertEqual((installed/release.AC_RANGE).read_bytes(),
                                     (source/release.AC_RANGE).read_bytes())
                if version == '1.2':
                    self.check_ac_leaks(installed, projection.version)
                self.assertEqual((installed/'examples/analog/ldo/bench.py').is_file(),
                                 projection.version >= (1, 4))
                if version == THIN_RELEASE:
                    self.check_thin_sram(source, installed)
                self.check_required_sram_timing(source, installed, projection)

    def check_ac_leaks(self, kit, selected):
        expected = {path.relative_to(kit).as_posix() for path in kit.rglob('*') if path.is_file()}
        for name, data, diagnostic in (
                (release.AC_RANGE, json.dumps({'schema_version': 1, 'release': '1.3'}),
                 f'{release.AC_RANGE}: range declaration belongs to a later release'),
                ('tests/test_thkox_ac_grid.py', '# AC grid test fixture\n',
                 'tests/test_thkox_ac_grid.py: unexpected installed file')):
            with self.subTest(leaked=name):
                self.assertNotIn(name, expected)
                path = kit/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data)
                try:
                    with self.assertRaises(InventoryError) as caught:
                        verify(kit, selected, expected=expected)
                    self.assertIn(diagnostic, caught.exception.faults)
                    if name == release.AC_RANGE:
                        with self.assertRaisesRegex(ValueError, 'range declaration belongs to a later release'):
                            release.device_contracts(kit)
                finally:
                    path.unlink()
        verify(kit, selected, expected=expected)

    def check_inventory_body_modes(self, kit, selected):
        expected = {path.relative_to(kit).as_posix() for path in kit.rglob('*') if path.is_file()}
        verify(kit, selected, expected=expected)

        marker = kit/'tech/kit.json'
        original = marker.read_bytes()
        document = json.loads(original)
        field = 'thkox_body_modes'
        oxide = release.reached('1.2', selected)
        if not oxide:
            self.assertNotIn(field, document)
            document[field] = ['tied']
        else:
            del document[field]

        try:
            marker.write_text(json.dumps(document)+'\n')
            with self.assertRaises(InventoryError) as caught:
                verify(kit, selected, expected=expected)
        finally:
            marker.write_bytes(original)
        if not oxide:
            self.assertIn(f'tech/kit.json: {field}: field must be absent', caught.exception.faults)
        else:
            self.assertEqual(caught.exception.faults, [f'tech/kit.json: {field}: missing required field'])
        verify(kit, selected, expected=expected)

    def check_required_sram_timing(self, source, kit, projection):
        selected = projection.version
        self.assertFalse(projection.ownership.required_installed((1, 0), source='sram/liberty'))
        required = projection.ownership.required_installed(selected, source='sram/liberty')
        self.assertEqual(len(required), 8)
        before = {name: (kit/name).read_bytes() for name in required}

        (source/'sram/liberty').rename(source.parent/'withheld-liberty')
        rebuild = subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=source,
                                 capture_output=True, text=True)
        self.assertNotEqual(rebuild.returncode, 0)
        self.assertIn('libs.ref/zpdk45_sram/liberty/record.json: missing required SRAM timing file',
                      rebuild.stderr)
        self.assertEqual({name: (kit/name).read_bytes() for name in required}, before)

        # A generated expectation without timing still cannot accept the kit.
        for name in required:
            (kit/name).unlink()
        core_files, _ = scan_contents(kit, selected)
        with self.assertRaises(InventoryError) as caught:
            verify(kit, selected, expected=set(core_files))
        self.assertEqual(set(caught.exception.faults),
                         {f'{name}: missing installed file' for name in required})

    def check_thin_sram(self, source, kit):
        expected = expected_files(THIN_NUMBER)
        files = verify(kit, THIN_NUMBER, expected=expected)
        _, views = verify_views(kit)
        for view in views:
            self.assertIn(view.relative_to(kit).as_posix(), files)

        for name in ('devices/nfet_core.json', 'libs.tech/ngspice/zpdk45_hvt.lib'):
            path = kit/name
            original = path.read_bytes()
            path.unlink()
            with self.assertRaises(InventoryError) as caught:
                verify(kit, THIN_NUMBER, expected=expected)
            self.assertIn(f'{name}: missing installed file', caught.exception.faults)
            path.write_bytes(original)
        extra = kit/'extra.txt'
        extra.write_text('unowned content')
        with self.assertRaises(InventoryError) as caught:
            verify(kit, THIN_NUMBER, expected=expected)
        self.assertIn('extra.txt: unexpected installed file', caught.exception.faults)
        extra.unlink()

        reader = 'generators/pcells/hvt_rules.py'
        shutil.copyfile(source / reader, kit / reader)
        with self.assertRaises(InventoryError) as caught:
            verify(kit, THIN_NUMBER, expected=expected)
        self.assertIn(reader, {fault.partition(':')[0] for fault in caught.exception.faults})
        with self.assertRaisesRegex(ValueError, r'generators/pcells/hvt_rules\.py.*kit version'):
            verify_views(kit)

    def test_decks_and_reference_classes(self):
        for selected, later in ((THIN_NUMBER, False), (NEWER_NUMBER, True)):
            with self.subTest(selected=selected):
                projection = release.Projection(selected=selected)
                self.assertEqual(projection.includes('tech/thkox.json'), later)
                tech = generate.load_tech(projection=projection)
                outputs = generate.render(tech)
                generate.audit(outputs, tech)
                deck = outputs['drc/zpdk45.drc']
                self.assertIn('errors.output("PRJ.VT.1"', deck)
                for token in ('thkox = input(', 'inductor = input(', 'PRJ.THKOX.1'):
                    self.assertEqual(token in deck, later)
                data = lvs.load_tech(selected=selected)
                api = lvs.render_api(data)
                self.assertIn('"nfet_hvt"', api)
                for token in ('"ind_spiral"', 'ind_layer = layout.find_layer', 'thkox = owner.make'):
                    self.assertEqual(token in api, later)
                self.assertEqual('ind_spiral' in lvs.reference_helper(data), later)

    def test_projected_install_and_faults(self):
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            selected = THIN_NUMBER
            pdk.install_inputs(kit, release.Projection(selected=selected))
            for name in ('devices/ind_spiral.json', 'devices/thkox', 'tech/thkox.json',
                         'generators/inductor/geometry.py', 'generators/pcells/inductor.py'):
                self.assertFalse((kit/name).exists(), name)
            read = """import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from generators.pcells.contracts import load_contracts
from generators.pcells.hvt_rules import load_rules
assert set(load_contracts()) == {'nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt'}
tech = load_rules()
assert tech.rules['PRJ.VT.1']['excluded_layers'] == []
assert not {'inductor', 'thkox'}.intersection(tech.drawings)
"""
            def probe():
                return subprocess.run([sys.executable, '-IB', '-c', read], cwd=kit,
                                      capture_output=True, text=True)
            result = probe()
            self.assertEqual(result.returncode, 0, result.stderr)
            hvt = kit/'tech/hvt.json'
            data = json.loads(hvt.read_bytes())
            coverage, = (row for row in data['rules'] if row['kind'] == 'whole_gate_single_marker')
            coverage['device_markers']['var_nmos'] = 'vth'
            hvt.write_text(json.dumps(data))
            bad = probe()
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('Invalid coverage replacement: PRJ.VT.1', bad.stderr)

    def test_lvs_identity_of_a_relocated_kit_is_independent_of_the_source_version(self):
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            pdk.install_inputs(kit, release.Projection(selected=THIN_NUMBER))
            (kit/'libs.tech').mkdir()
            with patch.object(generate, 'KIT_RELEASE', THIN_NUMBER):
                original = lvs.render_api(lvs.load_tech(kit/'tech'))
            with patch.object(generate, 'KIT_RELEASE', NEWER_NUMBER):
                self.assertEqual(lvs.render_api(lvs.load_tech(kit/'tech')), original)

    def test_inventory_identifies_file_layer_rule_and_device(self):
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            pdk.install_inputs(kit, release.Projection(selected=THIN_NUMBER))
            files, errors = scan_contents(kit, THIN_NUMBER)
            self.assertFalse(errors)
            self.assertIn('tech/rules.json', files)
            name = 'devices/ind_spiral.json'
            shutil.copyfile(release.ROOT/name, kit/name)
            cached = 'generators/pcells/__pycache__/inductor.cpython-312.pyc'
            (kit/cached).parent.mkdir(exist_ok=True)
            (kit/cached).write_bytes(b'')
            future_major, future_minor = release.version(FUTURE)
            layer_release = f'v{future_major}.{max(10, future_minor)}'
            for filename, key, row in [
                    ('layers', 'layers', {'name': 'future_layer', 'release': layer_release}),
                    ('rules', 'rules', {'id': 'FUTURE.1', 'applies_from': f'v{FUTURE}'})]:
                path = kit/'tech'/(filename+'.json')
                data = json.loads(path.read_bytes())
                data[key].append(row)
                path.write_text(json.dumps(data))
            (kit/'devices/planted.json').write_text(json.dumps(dict(name='later_device', release=FUTURE)))
            number, = [number for number, layer in release.Projection(selected=THIN_NUMBER).excluded_gds.items()
                       if layer == 'inductor']
            (kit/'foreign.gds').write_bytes(struct.pack('>HBBH', 6, 13, 2, number))
            _, errors = scan_contents(kit, THIN_NUMBER)
            for label in (name, cached, 'future_layer', 'FUTURE.1', 'later_device', 'foreign.gds: inductor'):
                self.assertIn(label, '\n'.join(errors))

    def test_inventory_compares_installed_body_modes_with_source_projection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root/'deferred'
            for name in ('tech', 'devices'):
                shutil.copytree(release.ROOT/name, source/name)
            option = source/release.LAYOUT_OPTION
            option.write_text(json.dumps(dict(release.read(option), release=FUTURE)))

            cases = (
                ('selected', release.Projection(selected=NEWER_NUMBER), ['tied', 'separate'], ['separate', 'tied']),
                ('tied-only', release.Projection(source/'tech', NEWER_NUMBER), ['tied'], ['tied', 'separate']),
                ('oxide-free', release.Projection(selected=THIN_NUMBER), None, None),
            )
            field = 'thkox_body_modes'
            for name, projection, modes, wrong_order_or_list in cases:
                with self.subTest(selection=name):
                    kit = root/name
                    pdk.install_inputs(kit, projection)
                    marker = kit/'tech/kit.json'
                    original = release.read(marker)

                    def faults():
                        return scan_contents(kit, projection.version, expected_projection=projection)[1]

                    self.assertEqual(faults(), [])
                    without_modes = original.copy()
                    without_modes.pop(field, None)
                    if modes is None:
                        self.assertNotIn(field, original)
                        edits = [(original | {field: value}, 'field must be absent') for value in (['tied'], None)]
                    else:
                        self.assertEqual(original[field], modes)
                        edits = [(without_modes, 'missing required field')]
                        edits.extend((original | {field: value}, f'expected {modes!r}, got {value!r}')
                                     for value in (wrong_order_or_list, [*modes, 'tied'], 'tied', None))
                    for document, diagnostic in edits:
                        with self.subTest(diagnostic=diagnostic):
                            marker.write_text(json.dumps(document))
                            self.assertIn(f'tech/kit.json: {field}: {diagnostic}', faults())

    def test_current_claims_match_the_selected_kit(self):
        from checks.run_all import CHECKS, render
        from docs.guide import generate_reference
        from models.fit import limits

        active = release.includes('devices/ind_spiral.json')
        later_checks = {'models/inductor', 'examples/tank', 'models/thkox', 'models/thkox/installed'}
        self.assertEqual(later_checks & CHECKS.keys(), later_checks if active else set())
        self.assertIn('kit/inventory', CHECKS)
        rows = [dict(name=name, status='not run', counts={}) for name in CHECKS]
        table = render(rows, 0, 1)
        for label in ('Spiral inductor:', 'Passive LC tank:', 'Nominal thick-oxide thresholds'):
            self.assertEqual(label in table, active)
        pages = generate_reference.render()
        for device in ('nfet_thkox', 'pfet_thkox', 'ind_spiral'):
            self.assertEqual('## '+device in pages['devices.md'].splitlines(), active)
        for page, item in [('models.md', 'zpdk45_inductor.lib'),
                           ('layers.md', 'inductor'), ('layers.md', 'thkox')]:
            table = '\n'.join(line for line in pages[page].splitlines() if line.startswith('|'))
            self.assertEqual(item in table, active, (page, item))
        text = limits.render()
        self.assertEqual('## Thick-oxide transistors' in text, active)
        self.assertEqual('## Thick-oxide layout' in text, active)
        self.assertEqual(text.count('cannot be used with it.'), 0 if active else 1)
        paragraphs = (' '.join(paragraph.split()) for paragraph in text.split('\n\n'))
        spiral_paragraphs = [paragraph for paragraph in paragraphs
                             if paragraph.startswith('The square spiral ')]
        self.assertEqual(len(spiral_paragraphs), int(active))
        if active:
            spiral = spiral_paragraphs[0]
            self.assertIn(
                'The `typ`, `high` and `low` sections of `zpdk45_inductor.lib` '
                'use the same nominal resistance and inductance.',
                spiral,
            )
            self.assertIn(
                'The passive library `zpdk45_passive.lib` does not define `ind_spiral`.',
                spiral,
                'The spiral limits must say that the passive library omits ind_spiral.',
            )
            self.assertIn(
                'The spiral has no characterized process corners.',
                spiral,
                'The spiral limits must qualify the lack of corners as characterized process corners.',
            )
            self.assertIn(
                "The extractor's formula for a right-angle metal10 bend adds "
                '2·ln(2) − 1 = 0.38629 squares. The extractor gave 0.38629 squares on the '
                '1.2 µm bend coupon.',
                spiral,
                'The spiral limits must tie the extractor formula to a right-angle metal10 bend '
                'and give the separate coupon result.',
            )

    def test_limits_bend_coupon_excess_matches_measurement(self):
        page = ' '.join((pdk.ROOT / 'docs/limits.md').read_text().split())
        if not release.includes('devices/ind_spiral.json'):
            self.assertNotIn('1.2 µm bend coupon.', page)
            return

        # Recorded bend result from examples/inductor/coupon/measure.py with KLayout 0.30.7.
        native_ohm = 1.5115888308335965
        counted_ohm = 1.5
        sheet_ohm_per_square = 0.03
        measured = f'{(native_ohm - counted_ohm) / sheet_ohm_per_square:.5f}'

        def check_figure(text):
            figures = re.findall(
                r'The extractor gave (\d+\.\d{5}) squares on the 1\.2 µm bend coupon\.', text)
            self.assertEqual(len(figures), 1, 'Expected one five-place bend coupon figure in docs/limits.md.')
            stated, = figures
            self.assertEqual(stated, measured,
                             f'docs/limits.md gives {stated} squares for the bend coupon. '
                             f'The coupon measured {measured} squares.')

        check_figure(page)
        wrong_page = page.replace(f'The extractor gave {measured} squares',
                                  'The extractor gave 0.38630 squares')
        with self.assertRaisesRegex(AssertionError, r'0\.38630.*measured 0\.38629 squares'):
            check_figure(wrong_page)
