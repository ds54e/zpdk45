# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cold execution and downgrade of the six-probe kit."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfile, copytree
import subprocess
import sys
from tempfile import TemporaryDirectory

from generators.klayout import pdk, release
from generators.zprobe import pex_audit
from generators.zprobe.schema import validate_receipt
from tests import test_view_audit_alien_pdk as view, test_zprobe_cli as legacy, test_zprobe_ms_check as ms
from tests.test_zprobe_cli import Scratch, script, tree
from tests.test_zprobe_lut_size import alien
from tests.test_zprobe_pex_audit import clean_spefs
from tools.strict_io import canonical_json


class InstalledSixProbes(Scratch):
    @classmethod
    def setUpClass(cls):
        build = pdk.ROOT / 'build'
        build.mkdir(exist_ok=True)
        work = Path(cls.enterClassContext(TemporaryDirectory(dir=build)))
        cls.older = pdk.build(work / 'older', selected=(5, 5))
        cls.newer = pdk.build(work / 'newer', selected=(6, 0))

    def setUp(self):
        super().setUp()
        self.empty = self.root / 'empty'
        self.empty.mkdir()

    def installed(self, *args, kit=None, stdout=subprocess.PIPE, **env):
        self.assertEqual(list(self.empty.iterdir()), [])
        return subprocess.run([str((kit or self.newer) / 'bin/zprobe'), *map(str, args)], cwd=self.empty,
                              env=dict(os.environ, PYTHONPATH='', PATH=str(Path(sys.executable).parent)
                                       + os.pathsep + os.environ['PATH']) | env,
                              stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=60)

    def code(self, wanted, *args, **kwargs):
        run = self.installed(*args, **kwargs)
        self.assertEqual(run.returncode, wanted, (args, run.stdout, run.stderr))
        return run.stdout

    def receipt(self, verdict, *args):
        out = self.root / 'receipt.json'
        code = ('PASS', 'FAIL', 'UNSUPPORTED', 'INCONCLUSIVE').index(verdict)
        raw = self.code(code, *args, '--out', out).encode()
        self.assertEqual(raw, out.read_bytes())
        record = validate_receipt(json.loads(raw))
        self.assertEqual((record['verdict'], record['metrics']['waveform_bytes_retained']), (verdict, 0))
        body = {key: value for key, value in record.items() if key != 'sha256'}
        self.assertEqual(record['sha256'], sha256(canonical_json(body)[:-1]).hexdigest())
        self.code(0, 'validate-receipt', out)
        self.code(0, '--expect-verdict', verdict, *args)
        self.code(1, *args, '--expect-verdict', 'FAIL' if verdict == 'PASS' else 'PASS')
        return record

    def test_release_projection_and_downgrade(self):
        baseline = tree(self.older)
        for name, digest in (
                ('cli.py', 'b5dce0168e0c14963594f751b3843557634868c9190e56f642217ed255bbd667'),
                ('__init__.py', 'eb4b2b8b5e57bc9722b8fd5c1ef156840dc4fb43b3b4103a79be24c9f8f44161')):
            self.assertEqual(baseline['generators/zprobe/' + name][0], digest)
        installed = release.checkout_ownership().required_installed((6, 0), source='generators/zprobe/pex_audit.py')
        self.assertTrue(installed)
        for name in installed:
            self.assertNotIn(name, baseline)
            self.assertTrue((self.newer / name).is_file(), name)
        self.assertNotIn('pex-audit', self.code(0, '--help', kit=self.older))
        self.code(0, 'sta-audit', '--self-calibrate', kit=self.older)
        self.code(2, 'lut-size', '--lut', self.older / 'LICENSE', kit=self.older)
        with TemporaryDirectory(dir=self.newer.parent) as scratch:
            # Rebuild a copy to keep the six-probe kit available to the other tests.
            kit = copytree(self.newer, Path(scratch) / 'kit')
            cache = kit / 'generators/zprobe/__pycache__'
            cache.mkdir()
            (cache / f'pex_audit.{sys.implementation.cache_tag}.pyc').touch()
            pdk.build(kit, selected=(5, 5))
            self.assertEqual(tree(kit), baseline)

    def test_match_and_sta(self):
        self.receipt('INCONCLUSIVE', *legacy.MatchAuditCodes.layout(self, (0, 1000, 2000, 3000)))
        self.receipt('PASS', 'sta-audit', '--self-calibrate')

    def test_lut_size(self):
        cdl, roles = alien()
        for verdict, text in (('PASS', cdl), ('FAIL', cdl.replace('W=1.2u', 'W=1.2013u', 1)),
                              ('UNSUPPORTED', cdl.replace('W=1.2u', 'W={wn}', 1))):
            self.receipt(verdict, 'lut-size', '--cdl', self.write('ota.cdl', text),
                         '--role-map', self.write('roles.json', roles))

    def test_ms_check(self):
        fixture = ms.ZProbeTests()
        fixture.setUp()
        case = fixture.alien()
        del case['ledger']
        roles = case.pop('role_map') | dict(sar_case_ids=['aln-adc-write'])
        edge = case['extracted_edges'][0]
        case['stamps'] = {'Calien': edge}
        duplicate = dict(stamps=case['stamps'] | {'Calias': edge},
                         parasitic_block=case['parasitic_block'] + '\n' + case['parasitic_block'].replace('Calien', 'Calias'))
        calibration = json.loads(fixture.calibration())
        for verdict, changes in (('PASS', {}), ('FAIL', {'parasitic_block': ''}),
                                 ('FAIL', duplicate), ('UNSUPPORTED', dict(stamps=duplicate['stamps'] | {'Cbad': []})),
                                 ('UNSUPPORTED', {'substrate': None}), ('UNSUPPORTED', {'stamps': []})):
            record = self.receipt(verdict, 'ms-check', '--role-map', self.write('roles.json', roles),
                                  '--calibration', self.write('f0.json', dict(calibration=calibration, case=case | changes)))
            if changes is duplicate:
                self.assertIn('double-counted parasitic edge', record['summary'])

    def test_view_audit(self):
        folder = self.root / 'views'
        folder.mkdir()
        for name, body in view.views().items():
            (folder / name).write_bytes(body if isinstance(body, bytes) else body.encode())
        dialect = self.write('dialect.json', view.DIALECT)
        argv = ('view-audit', '--dir', folder, '--dialect', dialect)
        self.receipt('PASS', *argv)
        self.write(dialect.name, dict(view.DIALECT, require_timing_reference=True))
        self.receipt('INCONCLUSIVE', *argv)
        cdl = folder / 'a.cdl'
        cdl.write_text(cdl.read_text().replace('MP Y A VPWR', 'MP VPWR A VGND'))
        self.receipt('FAIL', *argv)

    def test_view_audit_installed_timing(self):
        from klayout import db

        std = self.newer / 'libs.ref/zpdk45_std'
        folder = self.root / 'views'
        folder.mkdir()
        for kind in ('cdl', 'gds', 'lef'):
            copyfile(std / kind / f'INV_X1.{kind}', folder / f'INV_X1.{kind}')
        modules = (std / 'verilog/zpdk45_std.v').read_text()
        (folder / 'INV_X1.v').write_text(re.search(r'(?ms)^module INV_X1\b.*?^endmodule\b', modules)[0])
        name = 'zpdk45_v50_tt_1p00V_27C.lib'
        library, reference = folder / name, std / 'liberty' / name
        header, *cells = re.split(r'(?m)^(?=  cell \()', reference.read_text())
        self.assertEqual(len(cells), 56)
        text = header + next(cell for cell in cells if cell.startswith('  cell (INV_X1)')) + '}\n'
        library.write_text(text)
        argv = ('view-audit', '--dir', folder)
        clean = json.loads(self.code(0, *argv, '--out', self.root / 'view-receipt.json'))
        self.assertEqual((clean['verdict'], clean['missing_timing_reference']), ('PASS', []))
        versioned = self.newer / 'liberty/v40/zpdk45_v40_tt_1p00V_27C.lib'
        for protected in (reference, reference.with_name('record.json'), versioned,
                          versioned.with_name('assembly_manifest.json'),
                          self.newer / 'tech/layers.json', self.newer / 'tech/stack.json'):
            with self.subTest(protected=protected.relative_to(self.newer)):
                original = protected.read_bytes()
                self.code(4, *argv, '--out', protected)
                self.assertEqual(protected.read_bytes(), original)
        doubled, count = re.subn(r'(cell_rise \(delay\) \{\s*values \(")([\d.e+-]+)',
                                 lambda match: match[1] + str(2 * float(match[2])), text, count=1)
        self.assertEqual(count, 1)
        library.write_text(doubled)
        dirty = json.loads(self.code(1, *argv))
        self.assertEqual(dirty['verdict'], 'FAIL')
        self.assertIn('lib_cdl_delay_table_doubled', {f['defect_slug'] for f in dirty['findings']})

        library.write_text(text)
        gds = folder / 'INV_X1.gds'
        layout = db.Layout()
        layout.read(str(gds))
        layers = release.read(self.newer / 'tech/layers.json')['layers']
        via, = (layer for layer in layers if layer['name'] == 'via1')
        # A crosses VSS on another metal layer at this point. Add a cut that joins them.
        short = db.DBox(0.110, 0.215, 0.120, 0.225).to_itype(layout.dbu)
        layout.top_cell().shapes(layout.layer(via['gds_layer'], via['purposes']['drawing'])).insert(short)
        layout.write(str(gds))
        joined = json.loads(self.code(2, *argv))
        self.assertIn('pins A and VSS may be joined through other GDS layers', joined['summary'])

    def test_pex_audit(self):
        controls = self.receipt('PASS', 'pex-audit', '--self-check')['negative_controls']
        self.assertGreaterEqual(len(controls), 7)
        self.receipt('UNSUPPORTED', 'pex-audit')
        reference = pex_audit.fixture_reference()
        sealed = self.root / 'reference.json'
        sealed.write_bytes(canonical_json(reference))
        folder = self.root / 'spefs'
        folder.mkdir()
        for name, text in clean_spefs(reference).items():
            (single := folder / (name + '.spef')).write_text(text)
        argv = ('pex-audit', '--reference', sealed)
        record = self.receipt('UNSUPPORTED', *argv, '--native-spef-dir', folder, '--shadow-spef-dir', folder)
        self.assertEqual(record['metrics']['shadow_scored'], 1)
        self.receipt('FAIL', *argv, '--spef', single)

    def test_error_codes(self):
        self.code(4, 'view-audit', '--dir', self.root / 'missing', '--expect-verdict', 'UNSUPPORTED')
        self.code(4, 'pex-audit', '--self-check', '--out', self.newer / 'tech/stack.json')
        self.code(64, 'pex-audit', '--unknown')
        self.code(2, 'validate-receipt', self.write('bad.json', '{}'))
        self.code(3, 'validate-receipt', self.root / 'absent')
        (self.root / 'bin').mkdir()
        script(self.root / 'bin/sta', '[ "$1" != -version ] || echo 3.1.0\nexit 0\n')
        self.code(5, 'sta-audit', '--self-calibrate', '--expect-verdict', 'FAIL', TOOLS_PREFIX=str(self.root))
        read, write = os.pipe()
        os.close(read)
        try:
            self.code(70, 'pex-audit', '--self-check', '--expect-verdict', 'PASS', stdout=write)
        finally:
            os.close(write)
