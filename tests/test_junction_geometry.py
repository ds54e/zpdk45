# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent polygon geometry and generated SPICE terms over the declared range."""
import copy
import json
import math
from pathlib import Path
import random
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from checks.models.junction import check, dc, layout
from models.fit import junction_geometry as geometry
from models.fit import shipped
from models.fit.run import parse_library
from models.mc import generate as mc

ROOT = Path(__file__).resolve().parents[1]


def evaluated(width_nm, nf):
    variables = dict(w=width_nm*nf*1e-9, nf_count=nf, floor=math.floor, max=max)
    return {key:eval(expression, {'__builtins__':{}}, variables)
            for key,expression in re.findall(r'(as|ad|ps|pd)=\{([^}]+)\}', geometry.instance_terms())}


class JunctionGeometryTests(unittest.TestCase):
    def test_polygons_against_expressions_corners_grid_and_seeded_points(self):
        rng = random.Random(190045)
        points = {(w,nf) for w in check.WIDTHS for nf in check.FINGERS}
        contract = json.loads((ROOT/'devices/nfet_core.json').read_text())['parameters']
        # Every legal finger count, with seeded legal widths and transition grids.
        grid = float(layout.Inputs().grid*layout.Inputs().dbu_nm)
        for nf in range(contract['NF']['min'], contract['NF']['max']+1):
            points.add((rng.randint(int(contract['W']['min']/grid),int(contract['W']['max']/grid))*grid,nf))
        for p in 'np':
            for w,nf in sorted(points):
                reference = layout.measure(p+'fet_core',w,nf)
                terms = evaluated(w,nf)
                for t,v in reference['totals'].items():
                    self.assertAlmostEqual(terms['a'+t.lower()]*1e12,v['area_um2'],places=10)
                    self.assertAlmostEqual(terms['p'+t.lower()]*1e6,v['gate_um']+v['isolation_um'],places=10)
                    self.assertAlmostEqual(v['gate_um'], w*nf/1000,places=10)
                outer = (reference['diffusions'][0]['terminal'],reference['diffusions'][-1]['terminal'])
                self.assertEqual(outer, ('S','D' if nf%2 else 'S'))

    def test_two_named_steps_exactly_generated_parameters_and_pinned_predecessor(self):
        text,steps = shipped.render()
        self.assertEqual([s['name'] for s in steps], [shipped.RULE,geometry.RULE])
        cards = parse_library(text)
        for p,original in shipped.selected().items():
            symmetric,_ = shipped.symmetric_channel_capacitances(original)
            values = geometry.apply(symmetric)
            self.assertEqual(set(values)-set(symmetric), {'dmcg','dmci'})
            self.assertEqual({k:cards[p][k] for k in values},values)
        self.assertEqual(mc.previous_card_identity(ROOT),
                         json.loads((ROOT/mc.SOURCE).read_text())['base_card_sha256'])
        self.assertEqual(mc.previous_corner_identity(ROOT),
                         json.loads((ROOT/mc.SOURCE).read_text())['corner_card_sha256'])

    def test_all_shipped_wrappers_have_generated_terms_and_optional_interface(self):
        for filename in ('zpdk45_corner.lib','zpdk45_mc.lib'):
            text = (ROOT/'models/lib'/filename).read_text()
            for line in text.splitlines():
                if line.startswith(('M1 ','Mc1 ')):
                    self.assertIn(geometry.instance_terms(nf='nf' if line.startswith('Mc1 ') else 'nf_count', optional=True),line)
                if re.match(r'\.subckt [np]fet_core_x ',line):
                    self.assertEqual(set(re.findall(r'(\w+)=',line)),{'w','l','nf','m','as','ad','ps','pd'})
                    self.assertIn(geometry.DEFAULTS, line)
                if line.startswith('Xc'):
                    self.assertIn(geometry.FORWARD, line)
            self.assertTrue(check.distance_matches(text))
            for key in ('dmcg', 'dmci'):
                for match in re.finditer(r'(?m)^\+ '+key+r'=(\S+)$', text):
                    bad = text[:match.start(1)]+str(float(match[1])*1.1)+text[match.end(1):]
                    with self.assertRaises(AssertionError): check.assert_distances(bad)
                missing = re.sub(r'(?m)^\+ '+key+r'=\S+\n', '', text, count=1)
                with self.assertRaises(AssertionError): check.assert_distances(missing)
            self.assertFalse(check.distance_matches(check.variant(text,distance=True)))
            old = check.variant(text,old=True)
            self.assertFalse(any(' as=' in line for line in old.splitlines()
                                 if line.startswith(('M1 ', 'Mc1 '))))
            self.assertNotIn('+ dmcg=',old)

    def test_comparison_detects_changes_and_missing_nonfinite_measurements(self):
        values = dict(S=1.,D=2.)
        self.assertTrue(check.agrees(values,values))
        for t in values:
            bad = dict(values);bad[t]*=1.02
            self.assertFalse(check.agrees(bad,values))
            for value in (0,-1,math.nan,math.inf):
                bad[t]=value
                with self.assertRaises(ValueError): check.agrees(bad,values)
        with self.assertRaises(ValueError): check.agrees({'S':1},values)
        for p in 'np':
            card = parse_library((ROOT/'models/lib/zpdk45.lib').read_text())[p]
            original = check.expected(layout.measure(p+'fet_core',1000,1),card)
            changed = check.expected(layout.measure(p+'fet_core',1000,1,lengthen=True),card)
            self.assertFalse(check.agrees(original,changed))

    def test_ac_sample_requires_named_current_pairs_at_one_megahertz(self):
        header = ['frequency', 'imag(i(vs0))', 'imag(i(vd0))',
                  'imag(i(vs1))', 'imag(i(vd1))']
        values = '1.000E+06  3e-9\t8e-9 1e-9 2.5e-9'

        def sample(work, table):
            def replay(args, *, cwd, **kwargs):
                (cwd/'ac.dat').write_text('  ' + '\n '.join(table) + '\n')
                return subprocess.CompletedProcess(args, 0, '', '')

            with patch.object(check.subprocess, 'run', side_effect=replay):
                return check.sample('ngspice', work, layout.measure('nfet_core', 1000, 1), 'direct')

        (ROOT/'build').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/'build') as directory:
            work = Path(directory)
            (work/'normal').mkdir()
            (work/'normal/zpdk45.lib').write_bytes((ROOT/'models/lib/zpdk45.lib').read_bytes())
            clean = ['\t'.join(header), values]
            measured = sample(work, clean)
            self.assertEqual(set(measured), {'S', 'D'})
            self.assertAlmostEqual(measured['S'], (3e-9-1e-9)/(2*math.pi*1e6)*1e15, places=12)
            self.assertAlmostEqual(measured['D'], (8e-9-2.5e-9)/(2*math.pi*1e6)*1e15, places=12)

            swapped = header.copy()
            swapped[3], swapped[4] = swapped[4], swapped[3]
            for name, table, reason in (
                    ('swapped references', [' '.join(swapped), values],
                     r"header column 4, expected 'imag\(i\(vs1\)\)', got 'imag\(i\(vd1\)\)'"),
                    ('wrong first current', [clean[0].replace('vs0', 'vs9'), values],
                     r"header column 2, expected 'imag\(i\(vs0\)\)', got 'imag\(i\(vs9\)\)'"),
                    ('extra header field', [clean[0] + ' extra', values], 'header column 6'),
                    ('wrong axis label', [clean[0].replace('frequency', 'time'), values], 'header column 1'),
                    ('extra sample', [*clean, values], 'expected 1 AC sample row, got 2'),
                    ('missing sample', clean[:1], 'expected 1 AC sample row, got 0'),
                    ('wrong frequency', [clean[0], values.replace('1.000E+06', '1e3')],
                     r'expected frequency 1000000 Hz, got 1000\.0 Hz'),
                    ('nonfinite frequency', [clean[0], values.replace('1.000E+06', 'inf')],
                     'nonfinite value for frequency'),
                    ('nonfinite current', [clean[0], values.replace('2.5e-9', 'nan')],
                     r'nonfinite value for imag\(i\(vd1\)\)'),
                    ('nonnumeric current', [clean[0], values.replace('8e-9', 'invalid')],
                     r'invalid numeric value for imag\(i\(vd0\)\)'),
                    ('short sample', [clean[0], values.rsplit(maxsplit=1)[0]],
                     'expected 5 fields in AC sample, got 4'),
                    ('long sample', [clean[0], values + ' 0'], 'expected 5 fields in AC sample, got 6')):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, r'ac\.dat: ' + reason):
                    sample(work, table)

    def test_dc_comparison_requires_terminal_labels_and_signed_bias_grid(self):
        header = ['v-sweep'] + [f'i({terminal}0{variant})'
                                for variant in ('old', 'new', 'oldzero', 'newzero')
                                for terminal in ('vd', 'eg', 'vs', 'vb')]
        currents = '0 0 0 0 1e-12 2e-12 3e-12 4e-12 0 0 0 0 0 0 0 0'
        rows = [f'{index * .005:.3f} {currents}' for index in range(221)]
        rows[18] = f'0.09000000005 {currents}'
        clean = [' '.join(header), *rows]
        swapped = header.copy()
        swapped[1], swapped[2] = swapped[2], swapped[1]

        def compare(work, table):
            def replay(args, *, cwd, **kwargs):
                (cwd/'dc.dat').write_text('\n'.join(table) + '\n')
                return subprocess.CompletedProcess(args, 0, '', '')

            with patch.object(dc.subprocess, 'run', side_effect=replay):
                return dc.run('ngspice', work)

        (ROOT/'build').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/'build') as directory, \
                patch.object(dc, 'cases', return_value=dc.cases()[:1]):
            work = Path(directory)
            self.assertEqual(compare(work/'clean', clean), 1)
            report = json.loads((work/'clean/comparison.json').read_text())
            self.assertEqual(report['scalar_comparisons'], 884)
            self.assertEqual(report['rows'][0]['maximum_difference_by_terminal_a'],
                             dict(D=1e-12, G=2e-12, S=3e-12, B=4e-12))

            for name, bias, error in (
                    ('duplicate', '0.095', r'dc\.dat:.*expected bias 0\.1 V, got 0\.095 V'),
                    ('negative', '-0.100', r'dc\.dat:.*expected bias 0\.1 V, got -0\.1 V'),
                    ('nan', 'nan', r'dc\.dat:.*nonfinite bias.*expected 0\.1 V'),
                    ('inf', 'inf', r'dc\.dat:.*nonfinite bias.*expected 0\.1 V')):
                bad = clean.copy()
                bad[21] = f'{bias} {currents}'
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ValueError, error):
                        compare(work/name, bad)
                    self.assertFalse((work/name/'comparison.json').exists())

            with self.assertRaisesRegex(ValueError, r'dc\.dat:.*column 2.*i\(vd0old\).*i\(eg0old\)'):
                compare(work/'swapped', [' '.join(swapped), *rows])
            self.assertFalse((work/'swapped/comparison.json').exists())

    def test_explicit_controls_preserve_guards_forwarding_and_model_values(self):
        for name in ('zpdk45_mc.lib', 'zpdk45_corner.lib'):
            text = (ROOT/'models/lib'/name).read_text()
            ignored = check.variant(text, ignored=True)
            zero_select = check.variant(text, zero_select=True)
            for nf in ('nf_count', 'nf'):
                terms = geometry.instance_terms(nf=nf, optional=True)
                if terms in text:
                    self.assertNotIn(terms, ignored)
                    self.assertNotIn(terms, zero_select)
                    self.assertIn(terms.replace(' < 0 ?', ' <= 0 ?'), zero_select)
            for changed in (ignored, zero_select):
                self.assertEqual(re.findall(r'(?m)^\.subckt .*', changed),
                                 re.findall(r'(?m)^\.subckt .*', text))
                self.assertEqual(re.findall(r'(?m)^\.if .*', changed),
                                 re.findall(r'(?m)^\.if .*', text))
                self.assertEqual(re.findall(r'(?m)^Xc.*', changed),
                                 re.findall(r'(?m)^Xc.*', text))
                self.assertEqual(re.findall(r'(?ms)^\.model .*?\)', changed),
                                 re.findall(r'(?ms)^\.model .*?\)', text))

    def test_zero_reference_comparison_requires_exact_zero_and_finite_measurements(self):
        reference = dict(S=0., D=1.)
        self.assertTrue(check.agrees_zero(reference, reference))
        self.assertTrue(check.agrees_zero(dict(S=0., D=1.001), reference))
        for values in (dict(S=1e-30, D=1.), dict(S=0., D=1.02), dict(S=0., D=0.)):
            self.assertFalse(check.agrees_zero(values, reference))
        for value in (-1, math.nan, math.inf):
            for side in ('actual', 'reference'):
                bad = dict(reference, S=value)
                with self.subTest(side=side, value=value), self.assertRaises(ValueError):
                    check.agrees_zero(bad if side == 'actual' else reference,
                                      bad if side == 'reference' else reference)
        with self.assertRaises(ValueError):
            check.agrees_zero({'S':0.}, reference)

    def test_cell_report_does_not_claim_standalone_geometry_is_simulated(self):
        from checks.models.junction import cells
        from generators.digital.stdcells.generate import build, cdl
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            records = cells.report(work)
            self.assertEqual(json.loads((work/'standard-cells.json').read_text()), dict(drawn=records))
            for record in records:
                self.assertEqual((work/(record['cell']+'.cdl')).read_text(), cdl(build(record['cell'])))

    def test_explicit_zero_and_negative_measurements_cover_every_checked_section(self):
        from checks.models.libraries import LIBRARIES
        cards = parse_library((ROOT/'models/lib/zpdk45.lib').read_text())
        def simulated(executable, work, row, form, tag='normal', section='tt', multiplier=1, explicit=None):
            if not any(explicit.values()) and tag == 'normal':
                return dict(S=.01*multiplier, D=.02*multiplier)
            if min(explicit.values()) < 0 or tag != 'normal':
                reference = check.expected(row, cards[row['device'][0]])
            else:
                gate = row['w_nm']*row['nf']*1e-3
                reference = check.expected(dict(totals={t:dict(
                    area_um2=explicit['a'+t.lower()]*1e12, gate_um=gate,
                    isolation_um=explicit['p'+t.lower()]*1e6-gate) for t in ('S','D')}),
                    cards[row['device'][0]])
            return {t:multiplier*v for t,v in reference.items()}
        with tempfile.TemporaryDirectory() as directory, patch.object(check, 'sample', side_effect=simulated):
            results, controls = check.explicit_cases(None, Path(directory), cards)
        sections = {s for lib in ('zpdk45_mc.lib','zpdk45_corner.lib') for s in LIBRARIES[lib]}
        self.assertEqual({(r['section'],r['polarity'],r['case'],r['nf'],r['m']) for r in results},
                         {(s,p,c,nf,m) for s in sections for p in 'np' for c in ('positive','zero','negative')
                          for nf in (1,2,3) for m in (1,3)})
        self.assertEqual(len(controls), 4*len(sections))
        self.assertTrue(all(controls.values()))
        for case in ('zero', 'negative'):
            def broken(*args, **kwargs):
                result = simulated(*args, **kwargs)
                explicit = kwargs.get('explicit', args[7] if len(args)>7 else None)
                form = args[3]
                if form == 'checked' and explicit is not None and (
                        (not any(explicit.values())) if case == 'zero' else min(explicit.values()) < 0):
                    return {t:2*v for t,v in result.items()}
                return result
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    patch.object(check, 'sample', side_effect=broken):
                with self.assertRaisesRegex(AssertionError, 'checked '+case+' geometry'):
                    check.explicit_cases(None, Path(directory), cards)

    def test_historical_receipt_rejects_changed_distances_and_geometry_terms(self):
        import shutil
        import tempfile
        (ROOT/'build').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/'build') as directory:
            root = Path(directory)
            for name in ('models/lib/zpdk45.lib','models/lib/zpdk45_corner.lib',
                         'tech/rules.json','tech/layers.json','tech/stack.json',
                         'devices/nfet_core.json','devices/pfet_core.json'):
                path = root/name
                path.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(ROOT/name,path)
            path = root/'models/lib/zpdk45_corner.lib'
            original = path.read_text()
            expected = mc.previous_corner_identity(root)
            for bad in (original.replace('as={','as={1+',1),
                        original.replace('as=-1', 'as=0', 1),
                        original.replace('\n'.join(geometry.geometry_guard())+'\n', '', 1),
                        original.replace('+ dmcg=','+ dmcg=1',1)):
                path.write_text(bad)
                with self.assertRaises(ValueError): mc.previous_corner_identity(root)
            path.write_text(original.replace('nf={nf_count}','nf={nf}',1))
            self.assertNotEqual(mc.previous_corner_identity(root),expected)
