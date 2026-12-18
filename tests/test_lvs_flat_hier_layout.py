# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flat KLayout LVS flattens hierarchical layouts and still fails closed."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
CANDIDATE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE_ROOT))

from tools import zpdk45_lvs as cli

SPICE = '''.subckt MY_INV IN OUT VDD VSS
XN OUT IN VSS VSS nfet_core_x w=400n l=100n nf=1 m=1
XP OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
.ends MY_INV
'''
LABELS = (('IN', 0.2, 0.8), ('OUT', 0.73, 0.8), ('VSS', -0.3, 0.05), ('VDD', -0.3, 1.95))
OUT_BAR = (0.665, -0.010, 0.800, 2.010)


class FlatHierarchicalLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from klayout import db
        from generators.pcells import zpdk45_pcells
        from generators.pcells.tapvia import Inputs
        cls.db, cls.pcells, cls.tech = db, zpdk45_pcells, Inputs(CANDIDATE_ROOT)
        zpdk45_pcells.register(db, CANDIDATE_ROOT)

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = shutil.which('klayout')
        if self.app is None and os.environ.get('ZPDK45_TEST_MODE') != 'full':
            self.skipTest('KLayout application is missing')
        self.assertIsNotNone(self.app, 'KLayout application is missing')
        (self.base/'inverter.spice').write_text(SPICE)

    def shapes(self, layout, cell, name, purpose='drawing'):
        layer = self.tech.layers[name]
        return cell.shapes(layout.layer(layer['gds_layer'], layer['purposes'][purpose]))

    def draw(self, mode='hier', *, width=400, labels=LABELS, strap=True, hook=None):
        """MY_INV with PCell instances; `mode` decides where the OUT bar lives."""
        db = self.db
        layout = db.Layout()
        layout.dbu = float(self.tech.dbu_nm / 1000)
        top = layout.create_cell('MY_INV')
        for name, params, x, y, mirror in (
                ('nfet_core', dict(W=width, L=100, NF=1, M=1), 0, 0, False),
                ('pfet_core', dict(W=800, L=100, NF=1, M=1), 0, 2, True),
                ('tap', dict(kind='ptap', W=300, L=300), -0.65, 0, False),
                ('tap', dict(kind='ntap', W=300, L=300), -0.65, 2, True)):
            device = self.pcells.create(layout, name, params)
            top.insert(db.DCellInstArray(device.cell_index(), db.DTrans(0, mirror, x, y)))
        self.shapes(layout, top, 'pwell').insert(db.DBox(-0.705, -0.055, 0.485, 0.455))
        self.shapes(layout, top, 'nwell').insert(db.DBox(-0.705, 1.145, 0.485, 2.055))
        metal = self.shapes(layout, top, 'metal1')
        metal.insert(db.DBox(0.135, 0.565, 0.270, 1.035))
        for y in (-0.010, 1.875):
            if strap or y > 0:  # Without `strap` the nMOS drain floats.
                metal.insert(db.DBox(0.305, y, 0.800, y + 0.135))
            metal.insert(db.DBox(-0.550, y, 0.125, y + 0.135))
        bar = db.DBox(*OUT_BAR).to_itype(layout.dbu)
        if mode == 'wire':
            # Rotated and offset: the child holds the bar in its own frame.
            place = db.Trans(1, False, 3000, 1000)
            wire = layout.create_cell('WIRE')
            self.shapes(layout, wire, 'metal1').insert(bar.transformed(place.inverted()))
            top.insert(db.CellInstArray(wire.cell_index(), place))
        elif mode == 'nested':
            # TOP -> MID -> LEAF, the bar split across both child levels.
            mid_place, leaf_place = db.Trans(1, False, 2000, -500), db.Trans(2, False, 700, 300)
            mid, leaf = layout.create_cell('MID'), layout.create_cell('LEAF')
            lower = db.Box(bar.left, bar.bottom, bar.right, bar.center().y)
            upper = db.Box(bar.left, bar.center().y, bar.right, bar.top)
            self.shapes(layout, leaf, 'metal1').insert(lower.transformed(mid_place.inverted()).transformed(leaf_place.inverted()))
            self.shapes(layout, mid, 'metal1').insert(upper.transformed(mid_place.inverted()))
            mid.insert(db.CellInstArray(leaf.cell_index(), leaf_place))
            top.insert(db.CellInstArray(mid.cell_index(), mid_place))
        else:
            metal.insert(bar)
        for name, x, y in labels:
            self.shapes(layout, top, 'metal1', 'label').insert(db.DText(name, x, y))
        if hook:
            hook(layout, top)
        if mode == 'flat':
            top.flatten(True)
        path = self.base/f'{mode}.gds'
        layout.write(str(path))
        return path

    def lvs(self, gds, option='--netlist'):
        source = self.base/('inverter.spice' if option == '--netlist' else 'reference.json')
        if option == '--reference':
            from generators.klayout import netlist_ref
            source.write_text(netlist_ref.dumps(netlist_ref.parse(SPICE, 'MY_INV')[0]))
        output = io.StringIO()
        with (patch.dict(os.environ), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            os.environ.pop('PDK_ROOT', None)
            os.environ.pop('PDK', None)
            code = cli.main(['--layout', str(gds), option, str(source), '--cell', 'MY_INV',
                             '--report', str(self.base/'out.lvsdb'), '--klayout', self.app, '--timeout', '120'])
        return code, output.getvalue()

    def assertVerdict(self, gds, code, text, option='--netlist'):
        actual, output = self.lvs(gds, option)
        self.assertEqual(actual, code, output)
        self.assertIn(text, output)

    def test_every_layout_style_matches_by_netlist_and_reference(self):
        for option in ('--netlist', '--reference'):
            for mode in ('flat', 'hier', 'wire', 'nested'):
                with self.subTest(option=option, mode=mode):
                    self.assertVerdict(self.draw(mode), 0, 'LVS: match', option)

    def test_fixtures_have_the_intended_hierarchy(self):
        for mode, extra in (('flat', set()), ('hier', set()), ('wire', {'WIRE'}), ('nested', {'MID', 'LEAF'})):
            layout = self.db.Layout()
            layout.read(str(self.draw(mode)))
            names = {cell.name for cell in layout.each_cell()}
            self.assertEqual(len(names) > 1, mode != 'flat', (mode, names))
            self.assertTrue(extra <= names, (mode, names))

    def test_hierarchical_defects_still_mismatch(self):
        swapped = (('IN', 0.73, 0.8), ('OUT', 0.2, 0.8), *LABELS[2:])
        cases = (('wrong nMOS width', dict(width=500)), ('IN and OUT swapped', dict(labels=swapped)),
                 ('nMOS drain disconnected from OUT', dict(strap=False)))
        for mode in ('hier', 'wire', 'nested'):
            for name, changes in cases[:1 if mode == 'nested' else None]:
                with self.subTest(mode=mode, defect=name):
                    self.assertVerdict(self.draw(mode, **changes), 1, 'LVS: mismatch')

    def test_missing_port_label_is_refused(self):
        for mode in ('hier', 'wire'):
            with self.subTest(mode=mode):
                self.assertVerdict(self.draw(mode, labels=LABELS[:1] + LABELS[2:]), 2, 'Error')

    def test_subcell_label_does_not_provide_a_top_port(self):
        """Same contract as --mixed-netlist: subcell text is local and never a public port."""
        def move_label(layout, top):
            child = layout.create_cell('LABELLED')
            self.shapes(layout, child, 'metal1', 'label').insert(self.db.DText('OUT', 0.73, 0.8))
            top.insert(self.db.CellInstArray(child.cell_index(), self.db.Trans()))
        self.assertVerdict(self.draw('wire', labels=LABELS[:1] + LABELS[2:], hook=move_label), 2, 'Error')

    def test_guards_inspect_subcells(self):
        def fill(layout, top):
            child = layout.create_cell('FILLED')
            self.shapes(layout, child, 'metal1', 'fill').insert(self.db.DBox(0.7, 0.0, 0.75, 0.1))
            top.insert(self.db.CellInstArray(child.cell_index(), self.db.Trans()))

        def text(layout, top, generic='X'):
            # Unconnected metal1 and metal2 islands share one generic text point.
            child = layout.create_cell('TEXTED')
            self.shapes(layout, child, 'metal1').insert(self.db.DBox(4.0, 4.0, 5.0, 5.0))
            self.shapes(layout, child, 'metal2').insert(self.db.DBox(4.5, 4.5, 5.5, 5.5))
            if generic:
                self.shapes(layout, child, 'text').insert(self.db.DText(generic, 4.75, 4.75))
            top.insert(self.db.CellInstArray(child.cell_index(), self.db.Trans()))
        for name, hook, cause in (('fill', fill, 'Fill touches drawn metal'), ('generic text', text, 'KLayout application failed')):
            with self.subTest(guard=name):
                code, output = self.lvs(self.draw('hier', hook=hook))
                self.assertEqual(code, 2, output)
                self.assertNotIn('LVS: match', output)
                self.assertIn(cause, output)
        # Control: the islands alone are harmless, so the refusal above is the text guard.
        code, output = self.lvs(self.draw('hier', hook=lambda layout, top: text(layout, top, None)))
        self.assertEqual(code, 0, output)

    def test_flat_layout_fill_is_refused_the_same_way(self):
        def fill(layout, top):
            self.shapes(layout, top, 'metal1', 'fill').insert(self.db.DBox(0.7, 0.0, 0.75, 0.1))
        code, output = self.lvs(self.draw('flat', hook=fill))
        self.assertEqual((code, output), (2, 'Error: Fill touches drawn metal\n'))


    def test_hierarchy_flatten_is_gated_to_kit_6_0(self):
        from generators.klayout import lvs
        doc = lvs.load_tech()
        drop, flat = 'cell.shapes(l).each(RBA::Shapes::STexts)', '  top.flatten(-1, true) # flat analog'
        for version in ((4, 5), (5, 0), (5, 5)):
            deck = lvs.render_api({**doc, 'kit_version': version})
            self.assertNotIn(drop, deck, version)
            self.assertEqual(deck.count('top.flatten(-1, true)'), 1 if 'ind_spiral' in doc else 0, version)
            self.assertEqual(deck.count(flat), 1 if 'ind_spiral' in doc else 0, version)
        deck = lvs.render_api({**doc, 'kit_version': (6, 0)})
        self.assertIn(drop, deck)
        self.assertEqual(deck.count('top.flatten(-1, true)'), 1)
        self.assertNotIn(flat, deck)
