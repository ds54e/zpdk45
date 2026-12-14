# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check routed closure's Liberty selection, input errors and live timing receipt."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital import library
from generators.pex import layout_rc
from tools import m2_rtl_pnr_proof as proof


ROOT = proof.ROOT
SEALED = ROOT / 'liberty/v40'
TT_NAME = 'zpdk45_v40_tt_1p00V_27C.lib'
TT_DIGEST = '16ba894ab4ea9570a6db65ec24819e569a3b257e55baff1518ecf5b0bf50de8f'
POLICY = 'single_corner_selected_liberty_for_setup_and_hold'


class RoutedClosureLibertyTests(unittest.TestCase):
    def setUp(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=build)))
        self.kit = self.root / 'build/pdk'
        self.stage('tech/extraction_corners.json')
        self.stage('tech/extraction_corners.json', self.kit / proof.corners.INSTALLED)

    def stage(self, source, target=None):
        target = self.root / source if target is None else target
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / source, target)
        return target

    def verify(self, out, pvt, *options):
        stdout, stderr = StringIO(), StringIO()
        with patch.object(proof, 'ROOT', self.root), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                status = proof.main(['verify', '--rtl', 'sram_ctrl', '--wire-corner', 'typ',
                                     '--pvt-corner', pvt, '--out', str(out), *options])
            except SystemExit as error:
                status = error.code
        return status, stdout.getvalue(), stderr.getvalue()

    def test_default_digests_match_manifest_and_routed_receipt(self):
        manifest = json.loads((SEALED / 'assembly_manifest.json').read_bytes())
        receipt = json.loads((SEALED / 'spef_sta_3x3_summary.json').read_bytes())
        for pvt, (_, _, tag) in proof.CORNERS.items():
            with self.subTest(pvt=pvt):
                digest = sha256(proof.select_closure_liberty(pvt)).hexdigest()
                self.assertEqual(digest, manifest['files'][f'zpdk45_v40_{tag}.lib'])
                self.assertEqual(digest, receipt['liberty_sha256'][pvt])
                base = ROOT / 'liberty' / f'zpdk45_std__{tag}__max.lib'
                self.assertNotEqual(digest, sha256(base.read_bytes()).hexdigest())

    def test_invalid_seal_raises_and_cli_exits_two_with_base_installed(self):
        base_name = 'zpdk45_std__tt_1p00V_27C__max.lib'
        self.stage(f'liberty/{base_name}', self.kit / library.LIBERTY_PATH / base_name)
        self.stage(f'liberty/v40/{TT_NAME}')
        path = self.stage('liberty/v40/assembly_manifest.json')
        manifest = json.loads(path.read_bytes())
        cases = (
            ({'files': {TT_NAME: '0' * 64}}, 'SHA-256 mismatch'),
            ({'files': {}}, 'Missing or malformed SHA-256'),
            ({'files': {TT_NAME: 0}}, 'Missing or malformed SHA-256'),
            ({'files': []}, 'Missing or malformed SHA-256'),
            ({'cell_netlist_parasitics': 'base'}, 'must declare Euler v2'),
            ({'parasitic_ownership': {'double_counting': 0}}, 'must exclude double counting'),
        )
        out = self.root / 'receipt'
        for changes, diagnostic in cases:
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**manifest, **changes}), encoding='utf-8')
                with patch.object(proof, 'ROOT', self.root), self.assertRaisesRegex(ValueError, diagnostic):
                    proof.select_closure_liberty('tt')
                status, _, error = self.verify(out, 'tt')
                self.assertEqual(status, 2)
                self.assertIn(diagnostic, error)
                self.assertFalse(out.exists())

    def test_invalid_explicit_liberty_raises_and_cli_exits_two(self):
        wrong_corner = SEALED / 'zpdk45_v40_ff_1p10V_m40C.lib'
        out = self.root / 'receipt'
        bad = self.root / 'bad.lib'
        for invalid, diagnostic in (
            (b'', 'exactly one library group'),
            (b'not a Liberty file', 'unexpected token'),
            (b'library (fake) { nom_voltage : 0.9; nom_temperature : 125; }', 'has no cells'),
            (b'\xff', 'invalid start byte'),
            (None, 'nominal voltage or temperature differs from the ss corner'),
        ):
            with self.subTest(diagnostic=diagnostic):
                if invalid is not None:
                    bad.write_bytes(invalid)
                path = wrong_corner if invalid is None else bad
                with self.assertRaisesRegex(ValueError, diagnostic):
                    proof.select_closure_liberty('ss', path)
                status, _, error = self.verify(out, 'ss', '--liberty', str(path))
                self.assertEqual(status, 2)
                self.assertIn(diagnostic, error)
                self.assertFalse(out.exists())

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned OpenROAD and OpenSTA')
    def test_live_sram_ctrl_default_and_explicit_liberty(self):
        shutil.copytree(ROOT / 'tech', self.root / 'tech', dirs_exist_ok=True)
        shutil.copytree(ROOT / 'examples/digital/sram_ctrl', self.root / 'examples/digital/sram_ctrl')
        (self.root / 'generators').symlink_to(ROOT / 'generators', target_is_directory=True)
        (self.root / 'devices').symlink_to(ROOT / 'devices', target_is_directory=True)
        proof.klayout_pdk.install_inputs(self.kit)
        for reader in layout_rc.READERS:
            self.stage(reader, self.kit / reader)
        self.stage('generators/pex/rules.json', self.kit / 'libs.tech/pex/rules.json')
        self.stage('liberty/v40/assembly_manifest.json')
        sealed = self.stage(f'liberty/v40/{TT_NAME}')
        explicit = self.root / 'override.lib'
        raw = b'/* explicit same-corner override */\n' + sealed.read_bytes()
        explicit.write_bytes(raw)
        spef_digests = set()
        for name, options, digest in (
            ('default', (), TT_DIGEST),
            ('explicit', ('--liberty', str(explicit)), sha256(raw).hexdigest()),
        ):
            with self.subTest(selection=name):
                out = self.root / name
                status, stdout, stderr = self.verify(out, 'tt', *options)
                self.assertIn(status, (0, 1), stderr)
                receipt = json.loads((out / 'closure.json').read_bytes())
                self.assertEqual(receipt, json.loads(stdout))
                self.assertEqual(status, int(not receipt['passed']))
                self.assertEqual(receipt['schema'], 'zpdk45-v40-routed-closure-v1')
                self.assertEqual(receipt['liberty_sha256'], digest)
                self.assertEqual(receipt['timing_view_policy'], POLICY)
                spef_digests.add(receipt['spef_sha256'])
        self.assertEqual(len(spef_digests), 1)

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned Yosys and OpenSTA')
    def test_live_sram_ctrl_macro_boundary(self):
        top, rtl, sdc = proof.BENCHMARKS['sram_ctrl']
        example = ROOT / 'examples/digital/sram_ctrl'
        with patch.dict(os.environ, TERM='dumb', TMPDIR=''):
            proof.synthesize(self.root, top, example / rtl, proof.LIBERTY)
        source = (example / sdc).read_text()
        (self.root / 'boundary.tcl').write_text(
            f'read_liberty {proof.scripts.quote(proof.LIBERTY)}\nread_verilog synth.v\nlink_design {top}\n'
            f'if {{[catch {{\nread_sdc boundary.sdc\n{proof.SRAM_BOUNDARY_COVERAGE}}} msg]}} {{puts stderr $msg; exit 1}}\n'
            'puts COVERED\n')
        cases = {'intact': 'COVERED', 'wrapper': 'missing min path for macro_read_data[0]',
                 'min': 'missing min path for macro_request', 'max': 'missing max path for macro_request'}
        for case, diagnostic in cases.items():
            text = (example / 'sram_ctrl.sdc').read_text() if case == 'wrapper' else source
            (self.root / 'boundary.sdc').write_text(''.join(line for line in text.splitlines(keepends=True)
                if not line.startswith(f'set_output_delay -clock clk -{case} ')))
            sta = [proof.executable('sta'), '-threads', '1', '-exit', 'boundary.tcl']
            self.assertEqual(proof.run_tool(sta, self.root, 'boundary', verdict=True), int(case != 'intact'), case)
            self.assertIn(diagnostic, (self.root / 'boundary.log').read_text())
