# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise intrinsic diode smoke, HVT AC capacitance and native LVS notices."""
from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks.lvs.devices import res_fixtures
from checks.lvs.netlist.passive_cases import spice
from checks.schematic import waveforms
from generators.symbols import schematic, testbench
from models.fit import v40_lib_builder as builder


ROOT = builder.ROOT
DIODES = ('dio_np', 'dio_pn')
# Generated diode decks and metadata captured from the unmodified workspace.
LEGACY_DIODE_DIGEST = '5b153f8446ce092851623b0e4c93f0d5db9c218ac297a6d036e8035f4d1a14b3'


def diode_benches(selected):
    return [(deck, meta) for deck, meta in testbench.all_benches(selected=selected)
            if meta['contract'] in DIODES]


class DeviceVerification(unittest.TestCase):
    def setUp(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='test-device-verification-', dir=build)))

    def source_with_marker(self, tag):
        source = self.work/f'source-{tag}'
        copytree(ROOT/'tech', source/'tech')
        # HVT qualification requires its targets to resolve inside the source tree.
        copytree(ROOT/'models/targets', source/'models/targets')
        for folder in ('devices', 'generators'):
            (source/folder).symlink_to(ROOT/folder, target_is_directory=True)
        for path in (ROOT/'models').iterdir():
            if path.name != 'targets':
                (source/'models'/path.name).symlink_to(path, target_is_directory=path.is_dir())
        marker = source/'tech/kit.json'
        config = json.loads(marker.read_text())
        config.update(version=tag, selectable_versions=['4.5', '6.0'])
        marker.write_text(json.dumps(config))
        return source

    def test_legacy_diode_decks_and_bounds(self):
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5)):
            with self.subTest(selected=selected):
                raw = json.dumps(diode_benches(selected), default=str).encode()
                self.assertEqual(sha256(raw).hexdigest(), LEGACY_DIODE_DIGEST)

    def test_installing_5_5_from_6_0_preserves_legacy_bench_bytes(self):
        def installed_benches(out, source, **kwargs):
            symbols = schematic.install(out, source, **kwargs)
            decks = out/'libs.tech/ngspice/testbench/zpdk45'
            return {path.relative_to(out): path.read_bytes()
                    for path in (*decks.iterdir(), *symbols.glob('commands_*.sym'))}

        legacy = installed_benches(self.work/'legacy', self.source_with_marker('4.5'))
        projected = installed_benches(self.work/'projected', self.source_with_marker('6.0'),
                                      selected=(5, 5))
        self.assertEqual(projected.keys(), legacy.keys())
        for path, content in legacy.items():
            with self.subTest(path=path):
                self.assertEqual(projected[path], content)

    def test_maximum_diode_intrinsic_smoke(self):
        out = self.work/'projected'
        symbols = schematic.install(out, self.source_with_marker('4.5'), selected=(6, 0))
        deck_dir = out/'libs.tech/ngspice/testbench/zpdk45'
        manifest = json.loads((deck_dir/'manifest.json').read_text())
        benches = [meta for meta in manifest if meta['contract'] in DIODES
                   and meta['geometry_label'] == 'maximum']
        self.assertEqual({(meta['contract'], meta['section']) for meta in benches},
                         {(name, section) for name in DIODES for section in ('typ', 'high', 'low')})
        sim = builder.Ngspice(out)
        for meta in benches:
            with self.subTest(device=meta['contract'], section=meta['section']):
                deck = deck_dir/meta['file']
                command = f'commands_{deck.stem}.sym'
                self.assertEqual(meta.get('device_scope'), 'intrinsic junction only')
                self.assertEqual(meta['geometry'], dict(W='39840', L='100000'))
                deck_text = deck.read_text()
                self.assertIn('intrinsic-junction-only smoke bench', deck_text)
                sweep, = meta['sweeps']
                self.assertEqual(sweep['grid_v'], [0, 0.5, 0.005])
                self.assertIn(f'C {{{command}}}', deck.with_suffix('.sch').read_text())
                for content in (deck_text, (symbols/command).read_text()):
                    self.assertIn('dc VD 0 0.5 0.005\n', content)
                bound = meta['response_bound']
                self.assertIn('Shockley current at 0.5 V', bound['source'])
                self.assertGreater(bound['minimum'], 0)
                self.assertLess(bound['maximum'], 1)
                trace = out/sweep['file']
                trace.unlink(missing_ok=True)
                run = subprocess.run([*sim.command, '-b', str(deck)], cwd=out, text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
                self.assertEqual(run.returncode, 0, run.stdout)
                self.assertNotRegex(run.stdout, r'(?im)^\s*warning\b')
                data = trace.read_text()
                self.assertEqual(waveforms.assess(run.returncode, run.stdout, [data], meta), [])
                rows = waveforms.parse_sweep(data, sweep, passive=True)
                self.assertLess(max(current for _, current in rows), 1)
                altered = data.splitlines()
                altered[-1] = '0.5 1'
                self.assertEqual(waveforms.assess(run.returncode, run.stdout, ['\n'.join(altered)], meta),
                                 ['response_bound'])

    def test_direct_hvt_self_capacitance(self):
        sim = builder.Ngspice(self.work)
        optional = builder.hvt_self_capacitance_sentinel(sim)
        base = builder.hvt_self_capacitance_sentinel(sim, builder.LIB_DIR/'zpdk45_hvt.lib')
        expected_points = {(model, length, sign * vg)
                           for model, sign in (('nfet_hvt', 1), ('pfet_hvt', -1))
                           for length in (1, 10, 20) for vg in (0.45, 0.70)}
        by_library = []
        for result in (optional, base):
            self.assertEqual(result['frequency_hz'], 1e6)
            self.assertEqual((result['vds_v'], result['vbs_v']), (0, 0))
            samples = {(row['model'], row['length_um'], row['vgs_v']): row['self_capacitance_f']
                       for row in result['samples']}
            self.assertEqual(set(samples), expected_points)
            self.assertEqual(len(result['samples']), len(expected_points))
            by_library.append(samples)
        self.assertEqual([(row['model'], row['length_um'], row['vgs_v'], row['terminal'])
                          for row in optional['observations']],
                         [('nfet_hvt', 10, 0.45, 'css'), ('nfet_hvt', 20, 0.45, 'css')])
        self.assertAlmostEqual(optional['observations'][0]['value_f'] * 1e15, -0.2415, places=4)
        self.assertAlmostEqual(optional['observations'][1]['value_f'] * 1e15, -1.0714, places=4)
        self.assertEqual(base['observations'], [])
        self.assertAlmostEqual(by_library[1]['nfet_hvt', 20, 0.45]['css'] * 1e15, 7.5274, places=4)
        for samples in by_library:
            for model, sign in (('nfet_hvt', 1), ('pfet_hvt', -1)):
                self.assertGreater(samples[model, 1, sign * 0.70]['css'], 0)

    def test_hvt_sentinel_rejects_nonpositive_outside_shipped_observations(self):
        sim = builder.Ngspice(self.work)
        with self.assertRaisesRegex(builder.Rejected, 'nonpositive css for nfet_hvt at L=10 um'):
            builder.hvt_self_capacitance_sentinel(sim, allow_known=False)
        changed = self.work/'hvt.lib'
        base = (builder.LIB_DIR/'zpdk45_hvt.lib').read_text()
        changed.write_text(base.replace('.endl tt', 'Cfault s 0 -1p\n.endl tt'))
        with self.assertRaisesRegex(builder.Rejected, 'nonpositive css for nfet_hvt at L=1 um'):
            builder.hvt_self_capacitance_sentinel(sim, changed)

    def lvs(self, layout, reference, cell, report, *, mode='--netlist'):
        env = dict(os.environ)
        env.pop('PDK_ROOT', None)
        env.pop('PDK', None)
        return subprocess.run(
            [sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--layout', str(layout),
             mode, str(reference), '--cell', cell, '--report', str(report)],
            cwd=self.work, env=env, text=True, capture_output=True, timeout=60,
        )

    def assert_polyres_notice(self, stderr):
        self.assertIn('Legacy polyres mask LVS matches only 2-terminal res_poly.', stderr)
        self.assertIn('sheet resistance of 3-terminal res_poly_hr', stderr)
        self.assertIn('validate its SUB terminal', stderr)

    def test_lvs_notice_depends_on_layout_extraction(self):
        from generators.pcells.tapvia import Inputs

        case = res_fixtures.single()
        layout, reference = self.work/'res.gds', self.work/'res.spice'
        res_fixtures.write_layout(case, layout)
        source = spice(case['reference'])
        reference.write_text(source)
        for extension in ('.lvsdb', '.lvsdb.gz'):
            with self.subTest(extension=extension):
                result = self.lvs(layout, reference, case['name'], self.work/('report' + extension))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, 'LVS: match (connectivity and drawn device parameters)\n')
                self.assert_polyres_notice(result.stderr)

        marker = Inputs().layers['polyres']
        case['shapes'] = [s for s in case['shapes']
                          if (s.layer, s.datatype) != (marker['gds_layer'], marker['purposes']['drawing'])]
        res_fixtures.write_layout(case, layout)
        reference.write_text(source + '* XUNUSED A B SUB res_poly_hr\n')
        result = self.lvs(layout, reference, case['name'], self.work/'unmarked.lvsdb')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('LVS: mismatch', result.stdout)
        self.assertNotIn('res_poly_hr', result.stderr)

    def test_lvs_notices_unsupported_high_resistance_schematic(self):
        case = res_fixtures.single()
        layout, reference = self.work/'res.gds', self.work/'res.spice'
        res_fixtures.write_layout(case, layout)
        reference.write_text(f".subckt {case['name']} X0A X0B SUB\n"
                             "XHIGH X0A X0B SUB\n+ ReS_PoLy_Hr W=1000 L=1000\n.ends\n")
        report = self.work/'unsupported.lvsdb'
        result = self.lvs(layout, reference, case['name'], report)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assert_polyres_notice(result.stderr)
        self.assertFalse(report.exists())

        spec = case['reference']
        spec['expected_nets'].append(['SUB'])
        spec['devices'][0]['device'] = 'res_poly_hr'
        spec['devices'][0]['terminals']['SUB'] = 'SUB'
        reference.write_text(json.dumps(spec))
        result = self.lvs(layout, reference, case['name'], report, mode='--reference')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assert_polyres_notice(result.stderr)
        self.assertFalse(report.exists())

    def test_batch_lvs_notice(self):
        case = res_fixtures.single()
        layout, reference = self.work/'res.gds', self.work/'res.spice'
        res_fixtures.write_layout(case, layout)
        reference.write_text(spice(case['reference']))
        manifest, summary = self.work/'batch.json', self.work/'summary.json'
        manifest.write_text(json.dumps([dict(id='polyres', layout=layout.name, netlist=reference.name,
                                            cell=case['name'], report='res.lvsdb')]))
        env = {key: value for key, value in os.environ.items() if key not in ('PDK_ROOT', 'PDK')}
        result = subprocess.run(
            [sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--batch', manifest.name,
             '--summary', summary.name],
            cwd=self.work, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record, = json.loads(summary.read_text())
        self.assertEqual((record['status'], record['returncode']), ('match', 0))
        self.assert_polyres_notice(result.stderr)
