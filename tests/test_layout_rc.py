# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast coverage for the user wire extraction command and electrical oracle."""
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
import io
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.pex.layout_rc import check
from generators.klayout import release
from generators.pex import corners, generate, layout_ports, layout_rc
from tools import zpdk45_pex

ROOT = Path(__file__).resolve().parents[1]
SCHEMATIC = """.subckt MY_INV IN OUT VDD VSS
XN OUT IN VSS VSS nfet_core_x w=400n l=100n nf=1 m=1
XP OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
.ends MY_INV
"""


class LayoutRCCommand(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        checkout = self.checkout = self.root/'checkout'
        shutil.copytree(ROOT/'tech', checkout/'tech')
        marker = checkout/'tech/kit.json'
        config = release.read(marker)
        config.update(version='1.5', selectable_versions=['1.4', '1.5'])
        marker.write_text(json.dumps(config))
        devices = ('nfet_core', 'pfet_core', 'tap')
        for name in (*layout_rc.READERS, 'generators/pex/rules.json',
                     *(f'devices/{device}.json' for device in devices)):
            path = checkout/name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT/name, path)
        self.enterContext(patch.object(layout_rc, 'selected_corner',
                                       partial(layout_rc.selected_corner, root=checkout)))

        self.kit = self.root/'relocated'
        self.kit.mkdir()
        for name in ('tech', 'devices'):
            (self.kit/name).mkdir()
        for name, data in release.Projection(checkout/'tech').data.items():
            (self.kit/'tech'/name).write_text(json.dumps(data))
        for name in devices:
            shutil.copyfile(ROOT/'devices'/f'{name}.json', self.kit/'devices'/f'{name}.json')
        (self.kit/'tech/kit.json').write_text('{"version":"1.5"}')
        generate.install_corners(self.kit, selected=(1, 5), owner='1.4')
        generate.install_layout_ports(self.kit, selected=(1, 5))
        generate.install_layout_rc(self.kit, selected=(1, 5))
        shutil.copyfile(ROOT/'generators/pex/rules.json', self.kit/'libs.tech/pex/rules.json')
        self.gds, self.spice, self.placements, self.output = (
            self.root/name for name in ('layout.gds', 'reference.spice', 'placements.json', 'protected.spice'))
        for path in (self.gds, self.spice, self.placements, self.output):
            path.write_text('existing bytes\n')
        self.cli = ['--layout', str(self.gds), '--cell', 'MY_INV', '--netlist', str(self.spice),
                    '--placements', str(self.placements), '--output', str(self.output),
                    '--klayout', str(self.gds)]
        environment = patch.dict('os.environ', PDK_ROOT=str(self.root), PDK=self.kit.name)
        environment.start()
        self.addCleanup(environment.stop)

    def status(self, argv, expected, diagnostic=''):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            try:
                status = zpdk45_pex.main(argv)
            except SystemExit as exc:
                status = exc.code
        self.assertEqual(status, expected, stderr.getvalue())
        self.assertIn(diagnostic, stderr.getvalue())
        return stderr.getvalue()

    def mock_native(self):
        ports = layout_ports.LayoutPorts('MY_INV', 0.5, ('IN',), 'VSS', {}, {})

        def solve(argv, **kwargs):
            request = Path(argv[-1].split('=', 1)[1])
            job = json.loads(request.read_text())
            Path(job['output']).write_text('mock deck\n')
            Path(job['report']).write_text(json.dumps({'rc_corner': job['corner']}))
            return SimpleNamespace(check_returncode=lambda: None)

        return (patch.object(layout_ports, 'read_layout_ports', return_value=ports),
                patch('tools.zpdk45_drc.run_tool', side_effect=solve))

    def test_mode_conflicts_and_default(self):
        legacy = ['--layout', str(self.gds), '--output', str(self.output), '--design', 'design.json']
        scenarios = [(self.cli + ['--design', 'design.json'], 'not allowed with argument')]
        scenarios.extend((legacy + [option, 'argument'], 'require --cell') for option in
                         ('--netlist', '--placements', '--rc-corner'))
        scenarios.append((legacy[:-2] + ['--cell', 'MY_INV'], 'requires --netlist and --placements'))
        for argv, diagnostic in scenarios:
            with self.subTest(argv=argv):
                self.status(argv, 2, diagnostic)
                self.assertEqual(self.output.read_text(), 'existing bytes\n')
        self.status(self.cli + ['--rc-corner', 'bad'], 2, 'unknown wire corner')
        probe, native = self.mock_native()
        with probe, native:
            wrong_cell = [value if value != 'MY_INV' else 'WRONG' for value in self.cli]
            self.status(wrong_cell, 2, '--cell must exactly match')
            self.assertEqual(self.output.read_text(), 'existing bytes\n')
            checkout_marker = self.checkout/'tech/kit.json'
            kit_marker = self.kit/'tech/kit.json'
            for version, pair in (('1.4', ['1.4', '1.5']), ('1.5', ['1.5', '1.6']), ('1.6', ['1.5', '1.6'])):
                with self.subTest(version=version):
                    config = dict(release.read(checkout_marker), version=version, selectable_versions=pair)
                    checkout_marker.write_text(json.dumps(config))
                    kit_marker.write_text(json.dumps({'version': version}))
                    self.status(self.cli, 0, '"rc_corner": "typ"')
            self.assertEqual(self.output.read_text(), 'mock deck\n')

    def test_missing_policy_and_stale_technology_preserve_existing_output(self):
        for path, corruption, diagnostic in (
            (self.kit/corners.INSTALLED, None, 'missing extraction input libs.tech/pex/extraction_corners.json'),
            (self.kit/'tech/layers.json', b'{}', 'stale installed technology: tech/layers.json'),
            (self.kit/'tech/kit.json', b'{"version":"1.3"}', 'requires kit release 1.4'),
            (self.kit/'tech/kit.json', b'{"version":"1.4"}', 'matching the checkout'),
            (self.kit/'devices/tap.json', b'{}', 'stale installed device contract: devices/tap.json'),
            (self.kit/'libs.tech/pex/rules.json', b'{}', 'stale installed extraction technology'),
            (self.kit/layout_rc.MODULE, b'# obsolete reader', 'stale installed reader'),
        ):
            with self.subTest(path=path):
                content = path.read_bytes()
                if corruption is None:
                    path.unlink()
                else:
                    path.write_bytes(corruption)
                self.status(self.cli, 2, diagnostic)
                self.assertEqual(self.output.read_text(), 'existing bytes\n')
                path.write_bytes(content)
                self.assertEqual(layout_rc.selected_corner(self.kit, 'typ').selector, 'typ')
        probe, native = self.mock_native()
        with probe as verifier, native as tool:
            self.status(self.cli + ['--rc-corner', 'low', '--timeout', '2.5'], 0, '"rc_corner": "low"')
            self.assertEqual(verifier.call_args.kwargs['timeout'], 2.5)
            self.assertEqual(tool.call_args.kwargs['timeout'], 2.5)
            self.assertEqual(self.output.read_text(), 'mock deck\n')

    def test_checkout_before_1_4_is_refused(self):
        marker = self.checkout/'tech/kit.json'
        marker.write_text(json.dumps(release.read(marker) | {
            'version': '1.3', 'selectable_versions': ['1.3', '1.4']}))
        self.status(self.cli, 2, 'requires kit release 1.4 or later')
        self.assertEqual(self.output.read_text(), 'existing bytes\n')

    def test_layout_extraction_requires_a_canonical_matching_installed_release(self):
        marker = self.kit/'tech/kit.json'
        checkout_marker = self.checkout/'tech/kit.json'
        error = 'requires kit release 1.4 or later matching the checkout'
        for selected, invalid in (
            ((1, 4), ('v1.4', '1.04', '01.4', '１.４', '1.5')),
            ((1, 5), ('v1.5', '1.05', '01.5', '１.５', '1.4')),
        ):
            checkout_marker.write_text(json.dumps({'version': '.'.join(map(str, selected))}))
            with patch.object(release, 'kit_version', return_value=selected):
                with self.subTest(accepted=selected):
                    marker.write_bytes(checkout_marker.read_bytes())
                    self.assertEqual(layout_rc.selected_corner(self.kit, 'typ').selector, 'typ')

                documents = ([], 123, None, {}, *({'version': value} for value in (*invalid, 1.4, None, True)))
                for document in documents:
                    with self.subTest(selected=selected, document=document), self.assertRaisesRegex(ValueError, error):
                        marker.write_text(json.dumps(document))
                        layout_rc.selected_corner(self.kit, 'typ')
                with self.assertRaisesRegex(ValueError, error):
                    marker.write_bytes(b'{')
                    layout_rc.selected_corner(self.kit, 'typ')
                marker.unlink()
                with self.assertRaisesRegex(ValueError, error):
                    layout_rc.selected_corner(self.kit, 'typ')
                marker.mkdir()
                with self.assertRaisesRegex(ValueError, error):
                    layout_rc.selected_corner(self.kit, 'typ')
                marker.rmdir()

        checkout_marker.write_text('{"version":"1.3"}')
        with patch.object(release, 'kit_version', return_value=(1, 3)), self.assertRaisesRegex(ValueError, error):
            marker.write_bytes(checkout_marker.read_bytes())
            layout_rc.selected_corner(self.kit, 'typ')

    def test_release_ownership_and_downgrade(self):
        owner = release.checkout_ownership()
        installed = {'checks/pex/layout_rc/check.py', layout_rc.MODULE,
                     'generators/pex/layout_rc_USAGE.md', 'tests/test_layout_rc.py'}
        self.assertEqual(owner.required_installed((1, 4), source=layout_rc.MODULE), installed)
        self.assertFalse(owner.required_installed((1, 3), source=layout_rc.MODULE))
        self.assertTrue(all(owner.files[name] == '1.4' for name in installed))
        for name in installed:
            self.assertEqual((self.kit/name).read_bytes(), (ROOT/name).read_bytes())
        before = {path.relative_to(self.kit).as_posix(): path.read_bytes()
                  for path in self.kit.rglob('*') if path.is_file()}
        generate.install_layout_rc(self.kit, selected=(1, 3))
        after = {path.relative_to(self.kit).as_posix(): path.read_bytes()
                 for path in self.kit.rglob('*') if path.is_file()}
        self.assertEqual(after, {name: data for name, data in before.items() if name not in installed})


class WireElectrical(unittest.TestCase):
    def setUp(self):
        self.schematic = layout_ports.parse_schematic(SCHEMATIC)
        self.low = corners.parse_corners((ROOT/'tech/extraction_corners.json').read_bytes(), 'policy')['low']

    def deck(self, corner, sheet, cut, caps):
        resistors = [('OUT', 'k', sheet), ('k', 'd', cut)]
        capacitors = [('IN', 'OUT', caps[0]), ('OUT', 'VSS', caps[1])]
        parasitics = '\n'.join(f'{kind}{index} {a} {b} {value}'
                              for kind, elements in (('R', resistors), ('C', capacitors))
                              for index, (a, b, value) in enumerate(elements))
        return f"""{check.expected_header(corner)}
.subckt MY_INV IN OUT VDD VSS
XN d IN VSS VSS nfet_core_x w=400n l=100n nf=1 m=1
XP OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
{parasitics}
.ends MY_INV
"""

    def test_hand_computed_sheet_cut_and_capacitance(self):
        # 2 squares of 10 ohms/square, in series with a 5-ohm cut of area 0.01 um².
        tech = {'layers': {'metal1': dict(type='conductor', resistance=10),
                           'via1': dict(type='via', resistance=0.05, cut_size_nm=100)}}
        caps = [dict(a='IN', b='OUT', farads=2e-15), dict(a='OUT', b='VSS', farads=4e-15)]
        case = SimpleNamespace(cell='MY_INV', devices={
            'XN': ('nfet_core', 400, 100, dict(D=('OUT', ()), G=('IN', ()), S=('VSS', ()), B=('VSS', ()))),
            'XP': ('pfet_core', 800, 100, dict(D=('OUT', ()), G=('IN', ()), S=('VDD', ()), B=('VDD', ())))})
        expected = {name: dict.fromkeys(('D', 'G', 'S', 'B'), 0) for name in case.devices}
        typical = check.read_deck(self.deck('typ', 20, 5, (2e-15, 4e-15)), self.schematic, 'typ', ROOT)
        expected['XN']['D'] = 25
        check.compare_resistances(typical, case, expected)

        scaled = layout_rc.scaled_technology(tech, self.low)['layers']
        self.assertEqual(tech['layers']['via1']['resistance'], 0.05)
        sheet = scaled['metal1']['resistance'] * 2
        cut = scaled['via1']['resistance'] / 0.01
        scaled_caps = tuple(row['farads'] for row in layout_rc.scale_capacitances(caps, self.low))
        for measured, ideal in zip((sheet, cut, *scaled_caps), (18, 4.25, 1.9e-15, 3.8e-15), strict=True):
            check.compare_ratio(measured, ideal)
        text = self.deck('low', sheet, cut, scaled_caps)

        def verify(text):
            parsed = check.read_deck(text, self.schematic, 'low', ROOT)
            check.compare_capacitances(parsed, typical, 0.95)
            check.compare_resistances(parsed, case, expected)

        expected['XN']['D'] = 22.25
        verify(text)
        twice = self.deck('low', sheet, cut * 0.85, scaled_caps)
        with self.assertRaisesRegex(ValueError, r'XN\.D on OUT'):
            verify(twice)
        verify(text)

    def test_strict_deck_rejects_singly_corrupted_copies(self):
        text = self.deck('typ', 20, 5, ('2e-15', '4e-15'))
        check.read_deck(text, self.schematic, 'typ', ROOT)
        sheet, cut, _, substrate = (line for line in text.splitlines() if line.startswith(('R', 'C')))
        sheet_name = sheet.split()[0]
        cap_name = substrate.split()[0]

        for old, corrupt in (
            (sheet, f'{sheet}ohm'),
            (sheet, f'{sheet_name} OUT k 0'),
            (sheet, f'{sheet}\n{sheet_name} OUT k 30'),
            (substrate, f'{cap_name} OUT IN 4e-15'),
            (substrate, f'{cap_name} OUT VSS 0'),
            (substrate, f'{cap_name} OUT VSS 1e400'),
            (substrate, f'{cap_name} SIDE VSS 4e-15'),
            (cut, f'{cut}\nL0 OUT IN 3'),
            (cut, f'{cut}\nR{2} IN OUT 3'),
            ('XN d IN VSS VSS', 'XN IN d VSS VSS'),
            ('m=1', 'm=1 m=1'),
            ('IN OUT VDD VSS', 'OUT IN VDD VSS'),
            ('.ends MY_INV', ''),
        ):
            with self.subTest(corruption=corrupt), self.assertRaises(ValueError):
                check.read_deck(text.replace(old, corrupt, 1), self.schematic, 'typ', ROOT)
        check.read_deck(text, self.schematic, 'typ', ROOT)

    def test_lowercase_guarded_instance_name_is_preserved(self):
        reference = layout_ports.parse_schematic(SCHEMATIC.replace('XN ', 'xN '))
        text = self.deck('typ', 20, 5, ('2e-15', '4e-15')).replace('XN ', 'xN ')
        self.assertEqual(check.read_deck(text, reference, 'typ', ROOT).terminals['xN'][0], 'd')
