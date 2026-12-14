# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The 34/0 dnwell layer, its 5.0-only scope and the substrate continuity check."""
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.mixed import substrate_erc as erc
from examples.mixed.converter import substrate_isolation as example
from generators.klayout.generate import load_tech, render
from generators.klayout.release import Projection

ROOT = Path(__file__).resolve().parents[1]
# The top ring is 1,200 nm wide (y = 338800-340000 nm). THROUGH cuts all of it, NOTCH leaves 1,000 nm.
THROUGH, NOTCH = (170000, 338000, 190000, 341000), (170000, 339800, 190000, 341000)
TAP_HULL = [179500, 39500, 480500, 215500]  # controller tap on VSSC to the VSSIO tap, nm
BAR = (90200, 239000, 269800, 241000)  # nwell crossbar joining both sides of the ring, 2,000 nm wide
OVERLAY = json.loads((ROOT/'tech/dnwell_erc.json').read_text())


class TechScopeTest(unittest.TestCase):
    def test_overlay_declares_the_layer_and_rules_for_five_zero_only(self):
        layer, = OVERLAY['layers']
        self.assertEqual((OVERLAY['release'], layer['name'], layer['gds_layer'], layer['purposes'], layer['origin'], layer['release'],
                          layer['provenance']['class']), ('5.0', 'dnwell_iso', 34, {'drawing': 0}, 'PROJECT_ADDITION', 'v5.0', 'PROJECT_VALUE'))
        self.assertEqual([row['id'] for row in OVERLAY['rules']], list(erc.LIMITS))
        self.assertEqual({(row['applies_from'], row['provenance']['class']) for row in OVERLAY['rules']}, {('v5.0', 'PROJECT_VALUE')})
        for name in ('layers', 'rules'):  # the sealed files stay as they were
            text = (ROOT/'tech'/f'{name}.json').read_text()
            self.assertFalse(any(word in text for word in ('dnwell_iso', 'DNW34')), name)
        self.assertNotIn(34, [row['gds_layer'] for row in json.loads((ROOT/'tech/layers.json').read_text())['layers']])

    def test_four_five_projection_and_deck_do_not_see_the_overlay(self):
        for version in ((4, 5), (5, 0)):
            for name, data in Projection(ROOT/'tech', version).data.items():
                self.assertFalse(any(word in json.dumps(data) for word in ('dnwell_iso', 'DNW34')), name)
        self.assertFalse(any(word in json.dumps(render(load_tech())) for word in ('dnwell_iso', 'DNW34')))


@unittest.skipUnless(find_spec('klayout'), 'KLayout Python module not available')
class SubstrateErcTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = cls.enterClassContext(tempfile.TemporaryDirectory())

    def run_erc(self, name, **options):
        path = Path(self.scratch)/f'{name}.gds'
        example.build(path, **options)
        return erc.check(path)

    def test_nominal_converter_passes_with_both_controls_on_the_exact_short(self):
        receipt = self.run_erc('nominal')
        self.assertEqual([(c['control_id'], c['passed'], 'substrate_short VSSC/VSSIO' in c['expected'], c['expected'] == c['observed']) for c in receipt['negative_controls']],
                         [('broken_nwell_ring', True, True, True), ('missing_dnwell', True, True, True)])  # both controls see the exact short
        self.assertEqual((receipt['verdict'], receipt['findings'], receipt['limit_ids'], receipt['metrics']['isolated_regions'], receipt['metrics']['tap_nets']),
                         ('PASS', [], ['limit.mixed-signal-top-assembly'], 1, 2))
        self.assertEqual(erc.validate(receipt), receipt)

    def test_a_label_without_a_tap_is_not_a_ground_and_one_ground_has_one_control(self):
        with patch.object(example, 'TAPS', example.TAPS[:1]):
            receipt = self.run_erc('single', add=[('metal1', (700000, 400000, 701000, 401000))],
                                   labels=[('VDDC', 700500, 400500)])
        self.assertEqual((receipt['verdict'], receipt['metrics']['tap_nets'], [c['control_id'] for c in receipt['negative_controls']]),
                         ('PASS', 1, ['broken_nwell_ring']))

    def test_missing_dnwell_and_cuts_report_the_opening_and_the_cross_ground_short_at_the_taps(self):
        receipt = self.run_erc('no_dnwell', dnwell=False)
        short, = receipt['findings']
        self.assertEqual((receipt['verdict'], short['kind'], short['nets'], short['domain'], short['bbox_nm']),
                         ('FAIL', 'substrate_short', ['VSSC', 'VSSIO'], 'psub', TAP_HULL))
        receipt = self.run_erc('through', cut=THROUGH)
        gap, short = receipt['findings']
        self.assertEqual((gap['kind'], gap['rule'], gap['bbox_nm']), ('ring_gap', 'PRJ.DNW34.2', [170000, 339600, 190000, 340000]))
        self.assertEqual((short['kind'], short['nets'], short['bbox_nm'], receipt['verdict'], receipt['metrics']['isolated_regions']),
                         ('substrate_short', ['VSSC', 'VSSIO'], TAP_HULL, 'FAIL', 0))
        receipt = self.run_erc('notch', cut=NOTCH)  # a 200 nm notch breaks the rule band, not the isolation
        gap, = receipt['findings']
        self.assertEqual((receipt['verdict'], gap['kind'], gap['bbox_nm'], receipt['metrics']['isolated_regions'], receipt['metrics']['shorted_pairs']),
                         ('FAIL', 'ring_gap', [170000, 339800, 190000, 340000], 1, 0))

    def test_nwell_filling_the_tub_or_a_pwell_bridge_across_the_ring_fails(self):
        filled = self.run_erc('filled', add=[('nwell', example.TUB)])
        self.assertEqual((filled['verdict'], [(f['kind'], f['bbox_nm']) for f in filled['findings']]),
                         ('FAIL', [('pwell_over_nwell', [91200, 191200, 268800, 338800])]))
        bridge = self.run_erc('bridge', add=[('pwell', (170000, 330000, 190000, 345000))])
        self.assertEqual(([f['kind'] for f in bridge['findings']], bridge['findings'][-1]['nets'], bridge['metrics']['isolated_regions']),
                         (['pwell_crosses_dnwell', 'pwell_over_nwell', 'substrate_short'], ['VSSC', 'VSSIO'], 0))

    def test_a_crossbar_splits_one_tub_into_two_isolated_domains_without_a_short(self):
        taps = (('VSSB', 180000, 215000), ('VSSC', 180000, 265000), ('VSSIO', 480000, 40000))
        receipt = self.run_erc('bar', add=[('nwell', BAR)], drop=[('pwell', BAR)], taps=taps)  # no pwell under the bar
        metrics = [receipt['metrics'][key] for key in ('dnwell_tubs', 'isolated_regions', 'shorted_pairs', 'tap_nets')]
        self.assertEqual((receipt['verdict'], receipt['findings'], metrics), ('PASS', [], [1, 2, 0, 3]))
        self.assertTrue(all(control['passed'] for control in receipt['negative_controls']))

    def test_cutting_one_tub_opens_only_that_tub_and_not_its_isolated_neighbour(self):
        for name, box, pair in (('small', (271000, 260000, 281000, 270000), 'AVSS/VSSIO'),  # the smaller tub is cut
                                ('large', (300000, 190000, 500000, 350000), 'VSSC/VSSIO')):  # the core tub is cut
            tap = ('AVSS', (box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
            receipt = self.run_erc(name, tubs=(example.TUB, box), taps=example.TAPS + (tap,))
            self.assertEqual([i.split()[1::2] for i in self.cut(receipt) if i.startswith('substrate_short')], [[pair, 'psub']])

    def test_surrounded_first_tub_leaves_a_cut_on_another_tub(self):
        import klayout.db as db
        inner_tub = (150000, 150000, 200000, 200000)
        moat = ((139800, 149800, 149800, 200200), (200200, 149800, 210200, 200200),
                (150000, 139800, 200000, 149800), (150000, 200200, 200000, 210200))
        taps = (('VSSA_INNER', 175000, 175000), ('VSSA_MOAT', 175000, 145000), ('VSSIO', 480000, 40000))
        path = Path(self.scratch)/'moat.gds'
        example.build(path, tubs=(inner_tub, *moat), taps=taps)
        regions, labels, limits = erc.load(path)
        # Try the surrounded tub first, independent of KLayout's polygon order.
        tubs = sorted(regions['dnwell_iso'].each(), key=lambda p: p.bbox() != db.Box(*inner_tub))
        regions['dnwell_iso'] = db.Region(tubs)
        with patch.object(erc, 'load', return_value=(regions, labels, limits)):
            rep = erc.check(path)
        self.assertEqual((rep['verdict'], rep['findings']), ('PASS', []), rep)
        self.assertTrue(all(c['passed'] for c in rep['negative_controls']), rep)
        self.assertIn('substrate_short VSSA_MOAT/VSSIO', rep['negative_controls'][0]['observed'])

    def test_joined_nwell_rings_let_the_cut_open_its_own_tub_through_the_barrier_and_not_the_neighbour(self):
        near = dict(tubs=(example.TUB, (270100, 210000, 280100, 320000)), tap=(275100, 265000), boxes=[(269700, 264000, 270400, 266000)],
                    cut=['ring_gap 279700,260000,280100,270000'], short='274600,39500,480500,265500')  # 100 nm apart: only the far edge opens
        wide = dict(tubs=(example.TUB, (271000, 260000, 281000, 270000)), tap=(278000, 265000),
                    boxes=[(269000, 264000, 272000, 266000), (271000, 260000, 276500, 270000)],  # the bridge joins the core ring to this tub
                    cut=['ring_gap 271000,260000,276501,270000'], short='277500,39500,480500,265500')  # west ring 5,500 nm wide
        for case in (near, wide):
            for ground in ('AVSS', 'VSSC'):  # distinct and shared ground names
                receipt = self.run_erc(f'joined_{ground}', tubs=case['tubs'], taps=example.TAPS + ((ground, *case['tap']),),
                                       add=[('nwell', box) for box in case['boxes']], drop=[('pwell', box) for box in case['boxes']])
                self.assertEqual(self.cut(receipt), case['cut'] + [f'substrate_short {ground}/VSSIO {case["short"]} psub'])

    def test_a_control_whose_short_is_misplaced_or_in_the_wrong_domain_fails(self):
        for fault in (lambda f: dict(f, bbox_nm=[v + 1 for v in f['bbox_nm']]), lambda f: dict(f, domain='iso:999')):
            def analyze(*args, real=erc.analyze):
                found, *rest = real(*args)
                return ([fault(f) if f['kind'] == 'substrate_short' else f for f in found], *rest)
            with patch.object(erc, 'analyze', analyze):
                receipt = self.run_erc('fault')
            self.assertEqual((receipt['negative_controls'][0]['passed'], receipt['verdict']), (False, 'FAIL'))

    def cut(self, receipt):
        """Return the ring gaps and shorts the broken-ring control saw, after it passed with one of two isolated regions left."""
        ring = receipt['negative_controls'][0]
        items = ring['observed'].split(' ', 1)[1].split('; ')
        self.assertEqual((receipt['verdict'], receipt['metrics']['isolated_regions'], ring['passed'], ring['expected'] == ring['observed'],
                          'isolated_regions 1' in items), ('PASS', 2, True, True, True))
        return [i for i in items if not i.startswith('isolated')]

    def test_width_and_stray_labels_fail(self):
        import klayout.db as db
        example.build(Path(self.scratch)/'base.gds')
        regions, labels, limits = erc.load(Path(self.scratch)/'base.gds')
        thin = dict(regions, dnwell_iso=db.Region(db.Box(0, 0, 3000, 50000)))
        self.assertIn(('dnwell_width', 'PRJ.DNW34.1'), {(f['kind'], f['rule']) for f in erc.analyze(thin, labels, limits)[0]})
        self.assertIn('label_unbound_or_conflicting', [f['kind'] for f in erc.analyze(regions, [('VSSX', 'metal1', 1, 1)], limits)[0]])

    def test_native_half_nanometre_layout_matches_the_one_nanometre_layout(self):
        half, path = self.run_erc('half', dbu=0.0005), Path(self.scratch)/'half.gds'
        self.assertEqual(erc.load(path)[2]['dbu_nm'], 0.5)
        self.assertEqual(half, self.run_erc('whole'))
        self.assertEqual(self.run_erc('half_cut', cut=THROUGH, dbu=0.0005), self.run_erc('whole_cut', cut=THROUGH))
        self.assertEqual([f['bbox_nm'] for f in self.run_erc('half_bare', dnwell=False, dbu=0.0005)['findings']], [TAP_HULL])
        self.assertEqual(example.main(['--out', self.scratch, '--gds', str(path)]), 0)

    def test_receipt_is_one_strict_canonical_line_and_the_shared_schema_refuses_forged_ones(self):
        out = Path(self.scratch)
        with self.assertRaises(OSError):
            erc.write_receipt(out/'missing.gds', out/'x.json')
        for name, verdict in (('ok', 'PASS'), ('bad', 'FAIL')):
            example.build(out/f'{name}.gds', dnwell=name == 'ok')
            self.assertEqual(erc.write_receipt(out/f'{name}.gds', out/f'{name}.json')['verdict'], verdict)
            raw = (out/f'{name}.json').read_bytes()
            self.assertEqual(raw.count(b'\n'), 1)
            receipt = json.loads(raw)
            self.assertEqual((erc.validate(receipt)['verdict'], raw), (verdict, erc.canonical_json(receipt)))
            self.assertEqual((out/f'{name}.json').stat().st_mode & 0o777, 0o600)
        good, bad = self.run_erc('forge'), self.run_erc('forge_short', dnwell=False)
        controls = [dict(good['negative_controls'][0], passed=False)]
        for forged in (dict(good, schema_version=True), dict(good, verdict='pass'), dict(good, levers=[]), dict(good, summary=''),
                       dict(good, negative_controls=[]), dict(good, negative_controls=controls), dict(good, findings=bad['findings']),
                       dict(good, limit_ids=['limit.unknown']), dict(good, metrics={'tubs': float('nan')})):
            with self.assertRaises(ValueError, msg=forged):
                erc.validate(forged)
        with patch.object(example, 'TAPS', example.TAPS[:1]):  # no dnwell and one ground: no control can run
            plain = self.run_erc('plain', dnwell=False)
        self.assertEqual((plain['verdict'], plain['negative_controls'], bool(plain['levers'])), ('UNSUPPORTED', [], True))

    def test_example_command_checks_nominal_and_the_expected_short_of_its_control(self):
        out = Path(tempfile.mkdtemp(dir=self.scratch))
        self.assertEqual(example.main(['--out', str(out)]), 0)
        self.assertEqual((example.main(['--out', str(out), '--gds', str(out/'missing_dnwell.gds')]),
                          json.loads((out/'receipt.json').read_text())['verdict']), (1, 'FAIL'))
        with patch.object(example, 'TAPS', (('VSSC', 180000, 265000), ('VSSX', 480000, 40000))):
            self.assertEqual(example.main(['--out', str(out)]), 1)  # fails, but not with VSSC/VSSIO
