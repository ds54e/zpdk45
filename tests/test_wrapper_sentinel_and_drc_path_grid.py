# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify guarded wrapper defaults and stored GDS path widths at the release boundary."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db
import klayout.rdb as rdb

from generators.klayout import release
from generators.klayout.manifest import executable
from models.corner import generate as corner
from models.fit.thkox import library as nominal
from models.fit.thkox.ac13 import library as ac
from models.mc import generate as mc
from models.passive import generate as passive
from tools import zpdk45_drc as drc


ROOT = Path(__file__).resolve().parents[1]
LEGACY = (5, 5)
RELEASE = (6, 0)


class WrapperTests(unittest.TestCase):
    def test_unknown_instance_keys(self):
        corner.check_wrapper_instance_params('Xr r 0 res_poly W=100 L=500')
        corner.check_wrapper_instance_params(
            """Netlist title
Xr (r 0) ReS_PoLy params: W = {max(w_nom, 100)} ; wdth=5000
+ l = {threshold == 0 ? 500 : 1000}
Xother res_poly 0 unrelated wdth=5000
* Xignored r 0 res_poly wdth=5000
Xa a g 0 0 nfet_core_x w=1u l=1u ad=-1
Xr r 0 res_poly W={max({100}, 50)} L='max(200,
+ 500)' // wdth=5000
""")
        tail = '\\\\' + '\n'
        for card, key in (
            ('Xr r 0 res_poly W=100 L=500 wdth=5000', 'wdth'),
            ('Xr r 0 res_poly W=100 L=500\n+ WdTh = 5000', 'WdTh'),
            (f'Xr r 0 {tail}res_poly W=100 {tail}L=500 wdth=5000', 'wdth'),
            (f'Xr r 0 res_poly W=100 ; continued comment {tail}L=500 wdth=5000', 'wdth'),
            (f'Va r 0 1\n$ comment {tail}Xr r 0 res_poly W=100 L=500 wdth=5000', 'wdth'),
            ('Xr r 0 res_poly PaRaMs:wdth=5000 W=100 L=500', 'wdth'),
            ('Xr r 0 res_poly W={max({100}, 50)} L=500 wdth=5000', 'wdth'),
            ('Xr r 0 res_poly W={100}wdth=5000 L=500', 'wdth'),
            ("Xr r 0 res_poly W='100'wdth=5000 L=500", 'wdth'),
            ('Xa a g 0 0 nfet_core_x w=1u l=1u length=1u', 'length'),
            ('Xa a g 0 0 pfet_thkox_x w=1u l=1.8u typo=1', 'typo'),
        ):
            with self.subTest(card=card):
                with self.assertRaisesRegex(ValueError, rf'unknown parameter {key}$'):
                    corner.check_wrapper_instance_params(card)
                corner.check_wrapper_instance_params(card, kit_version=LEGACY)

    def test_formal_shadowing(self):
        head = 'Xb b g 0 0 nfet_core_x '
        tail = '\\\\' + '\n'
        for card, formal in (
            (head + 'w={2*w} l={w/10} nf=2 m=1', 'w'),
            (head + 'l={w/10} w={2*w} nf=2 m=1', 'w'),
            (head + "w='2*w' l='W/10' nf=2 m=1", 'w'),
            ('Xb b g 0 0 NFET_CORE_X w=1u L={W/10}', 'w'),
            (head + 'w=1u l=50n as={ad} ad={as} ps=0 pd=0', 'ad'),
            (head + 'w=1u l={50n\n+ *m} nf=1 m=2', 'm'),
            (head + 'w=1u l={w\n+ /10}', 'w'),
            (head + 'w={2*wf} l={50n*m} nf=2 m=2', 'm'),
            (head + 'w=1u l=w', 'w'),
            (head + 'w=1u l={max(w, 1n)}', 'w'),
            (head + 'w={2*w} l={0.1 ' + tail + ' *w}', 'w'),
            (head + 'w={2*w} l={0.1 ' + tail + '*w}', 'w'),
            (head + "w={2*w} l='0.1 " + tail + " *w'", 'w'),
            (head + 'w={2*w} l={0.1\n+ *w}', 'w'),
            (head + 'w={2*w} l={0.1 ' + tail + ' *wf*0+w[0]/10 + w/10}', 'w'),
            (head + 'w={2*w} l={w[0]/10 + w/10}', 'w'),
            (head + "w={2*w} l='w[0] + w'", 'w'),
            (head + 'w={2*w} l={a[0 * w / b]}', 'w'),
            (head + 'w={2*w} l={a[0*max(w,50n)/b]}', 'w'),
            (head + 'w={2*w} l={a[0 + w + b]}', 'w'),
            (head + 'w={2*w} l={width[0]w/10 + w/10}', 'w'),
            (head + 'w={2*w} l={w[ w ][0]/10}', 'w'),
        ):
            with self.subTest(card=card):
                with self.assertRaisesRegex(ValueError, rf'^Xb \(\w+\): parameter \w+ expression shadows '
                                                        rf'wrapper formal {formal}$'):
                    corner.check_wrapper_instance_params(card)
                corner.check_wrapper_instance_params(card, kit_version=LEGACY)
        for card in (
            head + 'w={2*wf} l={wf/10} nf=2 m=1',
            head + 'w=100m l=50n',
            head + 'w=1e-6 l=1e-7 nf=2.5e+3 m=1meg',
            head + 'w={max(w_nom, 100n)} l={100n}',
            head + 'w={2*w} l=100n nf=2 m=1',
            head + 'w=2u l=100n nf=2 m=1',
            head + 'w={2*wf} l=50n nf=2 m={2*m_cnt}',
            head + 'w={m(1)*wf} l=50n',
            'Xother o 0 unrelated_cell w={2*w} l={w/10}',
            head + 'w={2*w} l={0.1 ' + tail + ' *wf}',
            head + "w={2*w} l='0.1 " + tail + " *wf'",
            head + 'w={2*w} l={0.1\n+ *wf}',
            head + 'w={2*w} l=100n\n* w/10 full-line comment\n',
            head + 'w={2*w} nf=2 m=1 l={w[0]/10}',
            head + 'w={2*w} nf=2 m=1 l={width[w]/10}',
            head + 'w={2*w} nf=2 m=1 l={a[0 * wf / b]}',
            head + 'w={2*w} nf=2 m=1 l={width[0]w/10}',
            head + 'w={2*w} nf=2 m=1 l={w[0]m}',
            head + 'w={2*w} nf=2 m=1 l={[w]}',
            head + 'w={2*w} nf=2 m=1 l={w[0}',
        ):
            with self.subTest(card=card):
                corner.check_wrapper_instance_params(card)
                corner.check_wrapper_instance_params(card, kit_version=LEGACY)

    def test_live_formal_shadowing(self):
        ngspice = executable('ngspice')
        self.assertRegex(subprocess.check_output([ngspice, '-n', '--version'], text=True, timeout=30),
                         r'ngspice-44\.2\b')
        cards = {
            'b': 'Xb b g 0 0 nfet_core_x w={2*w} l={w/10} nf=2 m=1',
            'c': 'Xc c g 0 0 nfet_core_x w={2*wf} l={wf/10} nf=2 m=1',
            'd': 'Xd d g 0 0 nfet_core_x w=2u l=100n nf=2 m=1',
        }
        with TemporaryDirectory() as name:
            work = Path(name)
            (work / 'mc.lib').write_bytes(mc.render(kit_version=RELEASE).encode('ascii'))
            (work / 'base.lib').write_bytes((ROOT / 'models/lib/zpdk45.lib').read_bytes())
            netlist = '\n'.join((
                'Wrapper shadowing test', '.lib base.lib tt', '.lib mc.lib tt', '.param w=1u wf=1u',
                *(f'V{n} {n} 0 1' for n in 'abcdg'),
                'Ma a g 0 0 nfet_core w={2*w} l={w/10} nf=2 m=1', *cards.values(),
                '.control', 'set numdgt=17', 'op',
                'print @ma[l] @m.xb.m1[l] @m.xc.m1[l] @m.xd.m1[l] i(va) i(vb) i(vc) i(vd)',
                'quit', '.endc', '.end', ''))
            (work / 'probe.cir').write_text(netlist)
            run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', 'probe.cir'], cwd=work, text=True,
                                 capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertNotRegex(run.stdout + run.stderr, r'(?i)\bwarning\b')
            got = {k: float(v) for k, v in re.findall(r'^(\S+) = (\S+)$', run.stdout, re.M)}
            self.assertEqual(len(got), 8, run.stdout)
            for key in ('@ma[l]', '@m.xc.m1[l]', '@m.xd.m1[l]'):
                self.assertAlmostEqual(got[key], 100e-9, delta=1e-15, msg=key)
            self.assertAlmostEqual(got['@m.xb.m1[l]'], 200e-9, delta=1e-15)
            self.assertAlmostEqual(got['i(vc)'], got['i(vd)'], delta=1e-9 * abs(got['i(vd)']))
            self.assertAlmostEqual(got['i(va)'], got['i(vd)'], delta=1e-6 * abs(got['i(vd)']))
            self.assertLess(abs(got['i(vb)']), 0.7 * abs(got['i(vd)']))
        with self.assertRaisesRegex(ValueError, r'^Xb \(nfet_core_x\): parameter l expression shadows wrapper formal w$'):
            corner.check_wrapper_instance_params(netlist)
        for key in 'cd':
            corner.check_wrapper_instance_params(netlist.replace(cards['b'], cards[key]))
            corner.check_wrapper_instance_params(netlist, kit_version=LEGACY)

    def test_live_continuation_and_bracket_names(self):
        ngspice = executable('ngspice')
        tail = '\\\\' + '\n'
        with TemporaryDirectory() as name:
            work = Path(name)
            (work / 'mc.lib').write_bytes(mc.render(kit_version=RELEASE).encode('ascii'))
            (work / 'base.lib').write_bytes((ROOT / 'models/lib/zpdk45.lib').read_bytes())
            for expression, length, shadows in (
                ('{w/10}', 200, True),
                ('{wf/10}', 100, False),
                ('{0.1 ' + tail + ' *w}', 200, True),
                ("'0.1 " + tail + " *w'", 200, True),
                ('{0.1 ' + tail + ' *wf}', 100, False),
                ('{0.1\n+ *w}', 200, True),
                ('{w[0]/10}', 150, False),
                ('{width[w]/10}', 150, False),
                ('{w[0]/10 + w/10}', 350, True),
            ):
                with self.subTest(expression=expression):
                    netlist = '\n'.join((
                        'Continuation test', '.lib base.lib tt', '.lib mc.lib tt',
                        '.param w=1u wf=1u w[0]=1.5u width[w]=1.5u', 'Vg g 0 1', 'Vb b 0 1',
                        'Xb b g 0 0 nfet_core_x w={2*w} nf=2 m=1 l=' + expression,
                        '.control', 'set numdgt=17', 'op', 'print @m.xb.m1[l]', 'quit', '.endc', '.end', ''))
                    (work / 'probe.cir').write_text(netlist)
                    run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', 'probe.cir'], cwd=work,
                                         text=True, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertNotRegex(run.stdout + run.stderr, r'(?i)\b(?:warning|error)\b')
                    got = float(re.search(r'@m\.xb\.m1\[l\] = (\S+)', run.stdout)[1])
                    self.assertAlmostEqual(got * 1e9, length, delta=1e-6)
                    corner.check_wrapper_instance_params(netlist, kit_version=LEGACY)
                    if shadows:
                        with self.assertRaisesRegex(ValueError, r'^Xb \(nfet_core_x\): parameter l expression '
                                                                r'shadows wrapper formal w$'):
                            corner.check_wrapper_instance_params(netlist)
                    else:
                        corner.check_wrapper_instance_params(netlist)

    def test_live_instance_argument_syntax(self):
        library = ROOT / 'models/lib/zpdk45_passive.lib'
        tail = '\\\\' + '\n'
        header = f'Wrapper argument test\n.lib "{library}" typ\nVa r 0 1\n'
        footer = '\n.control\nop\nprint i(va)\nquit\n.endc\n.end\n'
        with TemporaryDirectory() as name:
            work = Path(name)
            deck = work / 'probe.cir'
            for card, current in (
                ('Xr r 0 res_poly W=100 L=500', 18.1818),
                ('Xr r 0 res_poly params:W=100 L=500', 18.1818),
                (f'Xr r 0 res_poly W=100 {tail}L=500', 18.1818),
                (f'Xr r 0 res_poly params:W=100 {tail}+ L=1000', 10.6383),
                (f'* Xold r 0 res_poly W=200 {tail}Xr r 0 res_poly W=100 L=500', 18.1818),
            ):
                with self.subTest(card=card):
                    netlist = header + card + footer
                    corner.check_wrapper_instance_params(netlist)
                    with self.assertRaisesRegex(ValueError, r'Xr \(res_poly\): unknown parameter wdth$'):
                        corner.check_wrapper_instance_params(header + card + ' wdth=5000' + footer)
                    deck.write_text(netlist)
                    run = subprocess.run([executable('ngspice'), '-n', '-Dno_spinit', '-b', deck.name],
                                         cwd=work, text=True, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stderr, '')
                    self.assertNotRegex(run.stdout, r'(?i)\bwarning\b')
                    match = re.search(r'i\(va\)\s*=\s*(\S+)', run.stdout)
                    self.assertIsNotNone(match, run.stdout)
                    self.assertAlmostEqual(-1e3 * float(match[1]), current, places=4)

    def test_legacy_library_bytes_and_release_headers(self):
        shipped = ROOT / 'models/lib'
        for path, render in (
            (shipped / 'zpdk45_corner.lib', lambda version: corner.render(ROOT, kit_version=version).encode('ascii')),
            (ROOT / 'models/fit/thkox/ac13/zpdk45_thkox.lib', lambda version: ac.render(kit_version=version)),
        ):
            with self.subTest(path=path):
                self.assertEqual(render(LEGACY), path.read_bytes())
                for selected in (RELEASE, (6, 1)):
                    headers = re.findall(rb'^\.subckt [np]fet_\w+_x .*$', render(selected), re.M)
                    self.assertTrue(headers)
                    self.assertTrue(all(b' w=-1 l=-1 ' in line for line in headers), headers)
        self.assertEqual(nominal.render().encode('ascii'), (shipped / 'zpdk45_thkox.lib').read_bytes())
        self.assertEqual(passive.render().encode('ascii'), (shipped / 'zpdk45_passive.lib').read_bytes())
        self.assertEqual(passive.render_inductor().encode('ascii'), (shipped / 'zpdk45_inductor.lib').read_bytes())

    def test_mc_release_headers(self):
        shipped = (ROOT / 'models/lib/zpdk45_mc.lib').read_bytes()
        for selected in (None, LEGACY, (5, 99)):
            with self.subTest(selected=selected):
                self.assertEqual(mc.render(kit_version=selected).encode('ascii'), shipped)
        for selected in (RELEASE, (6, 1)):
            rendered = mc.render(kit_version=selected).encode('ascii')
            for name in (b'tt', *(c.encode('ascii') + b'_mc' for c in mc.CORNERS)):
                with self.subTest(selected=selected, section=name):
                    section = re.search(rb'(?ms)^\.lib %s\n.*?^\.endl %s\n' % (name, name), rendered)[0]
                    headers = re.findall(rb'^\.subckt ([np]fet_core_x) d g s b (.*)$', section, re.M)
                    self.assertCountEqual([name for name, _ in headers], [b'nfet_core_x', b'pfet_core_x'])
                    for _, defaults in headers:
                        self.assertTrue(defaults.startswith(b'w=-1 l=-1 '), defaults)

    def test_live_wrapper_dimensions(self):
        ngspice = executable('ngspice')
        version = subprocess.check_output([ngspice, '-n', '--version'], text=True, timeout=30)
        self.assertRegex(version, r'ngspice-44\.2\b')
        for family, section, library, legacy, supply, length, n_current in (
            ('core', 'tt', mc.render(kit_version=RELEASE).encode('ascii'),
             (ROOT / 'models/lib/zpdk45_mc.lib').read_bytes(), 1, '1u', 50.4),
            ('core', 'tt_mc', mc.render(kit_version=RELEASE, deterministic=True).encode('ascii'),
             mc.render(kit_version=LEGACY, deterministic=True).encode('ascii'), 1, '1u', 50.4),
            ('thkox', 'tt', ac.render(kit_version=RELEASE),
             (ROOT / 'models/fit/thkox/ac13/zpdk45_thkox.lib').read_bytes(), 1.8, '1.8u', 58.3),
        ):
            with self.subTest(family=family, section=section), TemporaryDirectory() as name:
                work = Path(name)
                (work / 'models.lib').write_bytes(library)
                (work / 'legacy.lib').write_bytes(legacy)
                deck = work / 'probe.cir'

                def probe(filename, wrapper, rail, args):
                    deck.write_text(
                        f'Guarded wrapper test\n.lib {filename} {section}\nVa a 0 {rail}\nVg g 0 {rail}\n'
                        f'Xa a g 0 0 {wrapper} {args}\n.control\nset numdgt=17\nop\nprint i(va)\nquit\n.endc\n.end\n')
                    run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', deck.name], cwd=work, text=True,
                                         capture_output=True, timeout=30)
                    return run.returncode, run.stdout + run.stderr

                for polarity, rail in (('n', supply), ('p', -supply)):
                    wrapper = f'{polarity}fet_{family}_x'
                    with self.subTest(wrapper=wrapper):
                        currents = []
                        for filename in ('models.lib', 'legacy.lib'):
                            code, log = probe(filename, wrapper, rail, f'w=1u l={length}')
                            self.assertEqual(code, 0, log)
                            self.assertNotRegex(log, r'(?i)\bwarning\b')
                            match = re.search(r'i\(va\)\s*=\s*(\S+)', log)
                            self.assertIsNotNone(match, log)
                            currents.append(abs(1e6 * float(match[1])))
                        measured, reference = currents
                        self.assertEqual(measured, reference)
                        self.assertTrue(0 < measured < float('inf'), measured)
                        if polarity == 'n':
                            self.assertAlmostEqual(measured, n_current, delta=0.1)
                        for args in (f'w=1u length={length}', f'wdth=5000 l={length}', 'w=1u', f'l={length}', ''):
                            with self.subTest(args=args):
                                code, log = probe('models.lib', wrapper, rail, args)
                                self.assertNotEqual(code, 0, log)
                                self.assertIn('zpdk45_refuse_', log)


class DRCPathTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.report = self.work / 'path.lyrdb'
        self.doc = drc.generate.load_tech(projection=release.Projection(selected=RELEASE))

    def layout(self, width, name='metal1', purpose='drawing'):
        layout = db.Layout()
        layout.dbu = 0.0005
        top = layout.create_cell('TOP')
        middle = layout.create_cell('MID')
        wire = layout.create_cell('WIRE')
        layers = {layer['name']: layer for layer in self.doc['layers.json']['layers']}
        if name == 'unmapped':
            index = layout.layer(200, 99)
        else:
            layer = layers[name]
            index = layout.layer(layer['gds_layer'], layer['purposes'][purpose])
        wire.shapes(index).insert(db.Path([db.Point(0, 0), db.Point(2000, 0)], width))
        middle.insert(db.CellInstArray(wire.cell_index(), db.Trans(1, False, 1000, 1000)))
        top.insert(db.CellInstArray(middle.cell_index(), db.Trans()))
        path = self.work / f'p{width}-{name}-{purpose}.gds'
        layout.write(str(path))
        return path

    def run_drc(self, *args, doc=None):
        out = io.StringIO()
        with patch.object(drc.generate, 'load_tech', return_value=doc or self.doc), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = drc.main(['--klayout', executable('klayout'), *map(str, args)])
        return code, out.getvalue()

    def test_live_path_widths(self):
        cases = {120: {'METAL1.1'}, 128: {'GRID.1', 'METAL1.1'}, 129: {'GRID.1', 'METAL1.1'},
                 130: set(), 132: {'GRID.1'}, 135: {'GRID.1'}, 140: set()}
        for width, expected in cases.items():
            with self.subTest(width=width):
                result, log = self.run_drc('--layout', self.layout(width), '--report', self.report, '--top', 'TOP')
                self.assertEqual(result, bool(expected), log)
                report = rdb.ReportDatabase()
                report.load(str(self.report))
                stored_width = f'Stored PATH width: {width} DBU'
                categories = {report.category_by_id(item.category_id()).name() for item in report.each_item()
                              if any(value.is_string() and value.string() == stored_width
                                     for value in item.each_value())}
                self.assertEqual(categories, expected)
                if not expected:
                    self.assertIn('DRC: 0 violations', log)

    def test_release_boundary_and_batch(self):
        bad, good = self.layout(129), self.layout(130)
        prior = drc.generate.load_tech(projection=release.Projection(selected=LEGACY))
        code, log = self.run_drc('--layout', bad, '--report', self.report, doc=prior)
        self.assertEqual(code, 0, log)
        self.assertIn('DRC: 0 violations', log)
        manifest, summary = self.work / 'batch.json', self.work / 'summary.json'
        manifest.write_text(json.dumps([
            dict(id=path.stem, layout=os.fspath(path), report=os.fspath(path.with_suffix('.lyrdb')))
            for path in (bad, good)
        ]))
        code, log = self.run_drc('--batch', manifest, '--summary', summary)
        self.assertEqual(code, 1, log)
        self.assertEqual([row['returncode'] for row in json.loads(summary.read_text())], [1, 0])
        counts, warnings = drc.report_counts(bad.with_suffix('.lyrdb'), self.doc)
        self.assertEqual({rule: count for rule, count in counts.items() if rule not in warnings},
                         {'GRID.1': 1, 'METAL1.1': 1})

    def test_path_rule_layers_and_purposes(self):
        cases = (
            ('metal1', 'fill', 129, {'GRID.1': 1, 'METAL1.1': 1}),
            ('metal1', 'fill', 130, {}),
            ('metal1', 'label', 129, {}),
            ('metal1', 'pin', 129, {}),
            ('text', 'drawing', 129, {}),
            ('unmapped', 'drawing', 129, {}),
            ('vtg', 'drawing', 129, {'GRID.1': 1, 'VT.1': 1}),
        )
        manifest, summary = self.work / 'layers.json', self.work / 'summary.json'
        entries = []
        for name, purpose, width, _ in cases:
            path = self.layout(width, name, purpose)
            entries.append(dict(id=path.stem, layout=str(path), report=str(path.with_suffix('.lyrdb'))))
        manifest.write_text(json.dumps(entries))
        code, log = self.run_drc('--batch', manifest, '--summary', summary)
        self.assertEqual(code, 1, log)
        results = json.loads(summary.read_text())
        self.assertEqual([row['returncode'] for row in results], [bool(case[3]) for case in cases])
        for entry, (name, purpose, width, expected) in zip(entries, cases):
            with self.subTest(name=name, purpose=purpose, width=width):
                counts, warnings = drc.report_counts(entry['report'], self.doc)
                report = rdb.ReportDatabase()
                report.load(entry['report'])
                self.assertEqual(report.num_items(), sum(counts.values()))
                self.assertEqual({rule: count for rule, count in counts.items() if rule not in warnings},
                                 expected)
        path = self.layout(129, 'metal1', 'label')
        code, log = self.run_drc('--layout', path, '--report', self.report, '--top', 'TOP')
        self.assertEqual(code, 0, log)
        counts, warnings = drc.report_counts(self.report, self.doc)
        self.assertEqual(set(counts) - warnings, set())
