# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact cell diffusion integration, allocation, and deliberate wrong geometry."""
from dataclasses import replace
from fractions import Fraction
from functools import cache
import hashlib
import itertools
import json
from pathlib import Path
import random
import re
import unittest
from unittest.mock import patch

from checks.cells.junction_geometry import compare, measure, GeometryError
from checks.cells.junction import agrees, without_terms
from generators.digital.stdcells import generate as cell_generator
from generators.digital.stdcells import rail
from generators.digital.stdcells.generate import ALL_NAMES, build, cdl
from generators.digital.stdcells.junction import decimal, divide
from generators.digital.stdcells.gds import encode
from generators.digital.stdcells.lef import generate
from generators.klayout.netlist_ref import parse
from generators.pcells.tapvia import Inputs
from tests.sampling_support import points


def mutate_terms(text, transform, identity='MN0'):
    lines = []
    for line in text.splitlines():
        if line.startswith(identity+' '):
            words = line.split()
            terms = dict(w.split('=') for w in words[6:])
            transform(terms)
            line = ' '.join(words[:6]+[k+'='+v for k,v in terms.items()])
        lines.append(line)
    return '\n'.join(lines)+'\n'


class CellJunctionTests(unittest.TestCase):
    def test_all_default_nets_and_unchanged_physical_bytes(self):
        frozen = json.loads(Path(__file__).with_name('cell_physical_bytes.json').read_text())
        self.assertEqual(set(frozen),set(ALL_NAMES))
        for name in ALL_NAMES:
            with self.subTest(cell=name):
                cell = build(name)
                netlist = cdl(cell)
                compare(cell,netlist)
                self.assertEqual(netlist,cdl(build(name)))
                self.assertEqual(hashlib.sha256(netlist.encode()).hexdigest(),frozen[name]['cdl'])
                self.assertEqual(hashlib.sha256(encode(cell)).hexdigest(),frozen[name]['gds'])
                # The LEF oracle checks each antenna statement independently
                # from the transistor list and drawn diffusion. This hash
                # pins the LEF geometry that the antenna statements annotate.
                lef = re.sub(r'^    ANTENNA(?:GATE|DIFF)AREA .*\n', '', generate((cell,)), flags=re.M)
                self.assertEqual(hashlib.sha256(lef.encode()).hexdigest(),frozen[name]['lef'])

    def test_width_corners_grid_and_seeded_joint_points(self):
        rng = random.Random(21045)
        axis = [Fraction(v,2) for v in range(230,501,5)]
        samples = points(itertools.product((115,250),repeat=2),
                         [(w,200) for w in axis]+[(200,w) for w in axis],
                         [(rng.choice(axis),rng.choice(axis)) for _ in range(32)])
        self.enterContext(patch.object(cell_generator, 'load', cache(cell_generator.load)))
        # The fixed-rail generator uses the same rail width for every sample.
        self.enterContext(patch.object(rail, 'rail_width', cache(rail.rail_width)))
        for name in ALL_NAMES:
            for wn,wp in samples:
                with self.subTest(cell=name,wn=wn,wp=wp):
                    cell = build(name,Wn=wn,Wp=wp)
                    compare(cell,cdl(cell))

    def test_swapped_shared_and_lengthened_controls(self):
        cell = build('NAND2_X1')
        text = cdl(cell)
        compare(cell,text)
        def swap(t):
            t['AS'],t['AD'] = t['AD'],t['AS']
            t['PS'],t['PD'] = t['PD'],t['PS']
        with self.assertRaisesRegex(AssertionError,'differs from drawing'):
            compare(cell,mutate_terms(text,swap))
        def whole(terminal):
            def change(t):
                t['A'+terminal] = decimal(2*Fraction(t['A'+terminal]))
                gate = Fraction(t['W'][:-1])/10**9
                t['P'+terminal] = decimal(2*Fraction(t['P'+terminal])-gate)
            return change
        bad = mutate_terms(mutate_terms(text,whole('D')),whole('S'),'MN1')
        with self.assertRaisesRegex(AssertionError,'differs from drawing'):
            compare(cell,bad)
        active = Inputs().layers['active']['gds_layer']
        shapes = list(cell.rectangles)
        index = next(j for j,r in enumerate(shapes) if r.layer == active)
        shapes[index] = replace(shapes[index],x1=shapes[index].x1-10)
        with self.assertRaisesRegex(AssertionError,'differs from drawing'):
            compare(replace(cell,rectangles=tuple(shapes)),text)
        with self.assertRaisesRegex(AssertionError,'Missing junction'):
            compare(cell,without_terms(text))

    def test_missing_and_ambiguous_contact_labels_fail_closed(self):
        cell = build('INV_X1')
        with self.assertRaises(GeometryError):
            measure(replace(cell,labels=tuple(v for v in cell.labels if v[2]!='Y')))
        label = next(v for v in cell.labels if v[2]=='Y')
        with self.assertRaises(GeometryError):
            measure(replace(cell,labels=cell.labels+((*label[:2],'FAULT',*label[3:]),)))

    def test_exact_decimal_and_gate_weight_allocation(self):
        self.assertEqual(decimal(Fraction(51,2*10**15)),'0.0000000000000255')
        with self.assertRaises(ValueError): decimal(Fraction(1,3))
        for gates in ([20],[20,20],[10,20,30]):
            shares = divide(120,60,gates)
            self.assertEqual(sum(a for a,p in shares),120)
            self.assertEqual(sum(p for a,p in shares),60+sum(gates))
        self.assertEqual(divide(120,60,[10,20,30]),[(20,20),(40,40),(60,60)])
        self.assertEqual(divide(120,60,[10,30]),[(60,40),(60,60)])
        with self.assertRaises(ValueError): divide(0,10,[20])

    def test_lvs_accepts_valid_direct_terms_but_does_not_compare_them(self):
        text = cdl(build('INV_X1'))
        parsed = parse(text,'INV_X1')[0]
        self.assertEqual(parsed,parse(without_terms(text),'INV_X1')[0])
        altered = mutate_terms(text,lambda t:t.update(AS='1'),'MIN')
        self.assertEqual(parsed,parse(altered,'INV_X1')[0])
        for key,value in [('AS','-1'),('PS','nan'),('AD','1junk'),('PD','inf')]:
            with self.assertRaises(ValueError):
                parse(mutate_terms(text,lambda t:t.update({key:value}),'MIN'),'INV_X1')
        with self.assertRaisesRegex(ValueError,'DUPLICATE_PARAMETER'):
            parse(text.replace('NF=1','AS=1 NF=1'),'INV_X1')
        with self.assertRaisesRegex(ValueError,'UNSUPPORTED_PARAMETER'):
            parse(text.replace('NF=1','UNKNOWN=1 NF=1'),'INV_X1')

    def test_capacitance_comparator_controls(self):
        self.assertTrue(agrees({'Y':1},{'Y':1}))
        self.assertTrue(agrees({'A':0},{'A':0}))
        self.assertFalse(agrees({'A':1e-30},{'A':0}))
        for value in (0,1.02,float('nan'),float('inf')):
            self.assertFalse(agrees({'Y':value},{'Y':1}))
        self.assertFalse(agrees({},{}))
        self.assertFalse(agrees({'Y':1},{'Y':1,'VSS':1}))
