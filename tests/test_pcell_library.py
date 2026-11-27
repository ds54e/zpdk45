# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Library contract and exact rectangle checks without importing KLayout."""
from collections import Counter
from functools import cache
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.pcells import zpdk45_pcells as library
from generators.pcells import nfet_core, pfet_core, res_poly, var_nmos, cap_mom, dio_np, dio_pn, tap, via_stack
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs
from generators.pcells.tapvia import guard_ring
from generators.pcells.mos import LAYOUT_OPTIONS
from checks.pcells.sampling import samples, invalids, specs, documents, registration, ROOT

APIS = {f.__name__: f for f in (nfet_core, pfet_core, res_poly, var_nmos, cap_mom, dio_np, dio_pn, tap, via_stack, guard_ring, ind_spiral)}


class Parameter:
    def __init__(self, name, kind, default):
        self.name, self.type, self.default = name, kind, default
        self.choices = []

    def add_choice(self, text, value):
        self.choices.append((text, value))


class Accessor:
    def __init__(self, index):
        self.index = index

    def __get__(self, instance, owner):
        if instance is None:
            return self
        return instance.values[self.index]

    def __set__(self, instance, value):
        instance.values[self.index] = value


class Helper:
    TypeString, TypeInt, TypeDouble = 'string', 'int', 'double'

    def __init__(self):
        self.params = []
        self.values = []

    def param(self, name, kind, description, default):
        p = Parameter(name, kind, default)
        setattr(type(self), name, Accessor(len(self.params)))
        self.params.append(p)
        self.values.append(default)
        return p


class Cell:
    def __init__(self):
        self.rectangles = []

    def shapes(self, layer):
        return SimpleNamespace(insert=lambda box: self.rectangles.append((*layer, *box)))


class Layout:
    def __init__(self):
        self.dbu = float(Inputs().dbu_nm/1000)
        self.declarations = {}

    def register_pcell(self, name, declaration):
        self.declarations[name] = declaration

    def layer(self, layer, datatype):
        return layer, datatype

    def create_cell(self, name, lib, params):
        declaration = StubLibrary.current.layout().declarations[name]
        for p in declaration.params:
            setattr(declaration, p.name, params.get(p.name, p.default))
        declaration.layout, declaration.cell = self, Cell()
        declaration.produce_impl()
        return declaration.cell


class StubLibrary:
    current = None

    def __init__(self):
        self._layout = Layout()

    def layout(self):
        return self._layout

    def register(self, name):
        self.name = name
        StubLibrary.current = self


DB = SimpleNamespace(PCellDeclarationHelper=Helper, Library=StubLibrary, Box=lambda *coords: coords)


def expected(name, params, root=ROOT):
    value = APIS[name](**params, root=root)
    shapes = value.rectangles if hasattr(value, 'rectangles') else value
    return Counter((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in shapes)


class PCellLibraryTests(unittest.TestCase):
    def setUp(self):
        self.lib = library.register(DB, ROOT)

    def reuse_preflight_geometry(self):
        geometry = library.geometry
        previous = None
        rectangles = ()

        def reuse(root, device, parameters):
            nonlocal previous, rectangles
            # The wrapper and the declaration describe the same geometry with
            # different parameter order. Keep types in the key for validation.
            request = root, device, {name: (type(value), value) for name, value in parameters.items()}
            if request != previous:
                rectangles = geometry(root, device, parameters)
                previous = request
            return rectangles

        self.enterContext(patch.object(library, 'geometry', reuse))

    def test_declarations_equal_contracts(self):
        names = {path.stem for path in (ROOT / 'devices').glob('*.json')}
        self.assertEqual(set(self.lib.declarations), names)
        self.assertEqual(self.lib.name, 'ZPDK45')
        self.assertEqual(len({type(d) for d in self.lib.declarations.values()}), len(names))
        mapping = {'enum': Helper.TypeString, 'integer': Helper.TypeInt, 'number': Helper.TypeDouble}
        for name, declaration in self.lib.declarations.items():
            if name == 'ind_spiral':
                contract = json.loads((ROOT / 'devices/ind_spiral.json').read_text())['parameters']
            else:
                contract = specs(name)
            if name in ('nfet_core','pfet_core'):
                contract = dict(contract,**{k:dict(type='enum',values=list(v)) for k,v in LAYOUT_OPTIONS.items()})
            self.assertEqual([p.name for p in declaration.params], list(contract))
            for p in declaration.params:
                spec = contract[p.name]
                self.assertEqual(p.type, mapping[spec['type']])
                self.assertEqual(p.choices, [(v, v) for v in spec.get('values', [])])
            defaults = {p.name: p.default for p in declaration.params}
            self.assertEqual(Counter(library.create(Layout(), name, {}).rectangles), expected(name, defaults))

    def test_exact_rectangles_corners_grid_seeded_random(self):
        self.reuse_preflight_geometry()
        counts = Counter()
        for row in samples(light=True):
            with self.subTest(id=row['id']):
                cell = library.create(Layout(), row['device'], row['parameters'])
                self.assertEqual(Counter(cell.rectangles), expected(row['device'], row['parameters']))
                counts[row['device']] += 1
        self.assertTrue(all(counts[name] >= 20 for name in documents()))

    def test_each_invalid_axis_is_refused_before_shapes(self):
        for row in invalids():
            with self.subTest(id=row['id']):
                with self.assertRaises(ValueError):
                    library.create(Layout(), row['device'], row['parameters'])
                declaration = self.lib.declarations[row['device']]
                for key, value in row['parameters'].items():
                    setattr(declaration, key, value)
                declaration.layout, declaration.cell = Layout(), Cell()
                with self.assertRaises(ValueError):
                    declaration.produce_impl()
                self.assertEqual(declaration.cell.rectangles, [])

    def test_bad_dbu_unknown_device_and_key(self):
        layout = Layout(); layout.dbu *= 2
        with self.assertRaisesRegex(ValueError, 'DBU'):
            library.create(layout, 'tap', {})
        declaration = self.lib.declarations['tap']
        declaration.layout, declaration.cell = layout, Cell()
        with self.assertRaisesRegex(ValueError, 'DBU'):
            declaration.produce_impl()
        self.assertEqual(declaration.cell.rectangles, [])
        with self.assertRaises(ValueError):
            library.create(Layout(), 'missing', {})
        with self.assertRaises(ValueError):
            library.create(Layout(), 'tap', {'missing': 1})

    def test_reads_only_directory_D_and_current_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('tech', 'devices'):
                shutil.copytree(ROOT/name, root/name)
            shutil.copytree(ROOT/'generators/pcells', root/'generators/pcells', ignore=shutil.ignore_patterns('__pycache__'))
            path = root/'devices/tap.json'
            doc = json.loads(path.read_text()); doc['parameters']['kind']['values'].reverse()
            doc['parameters']['W']['max'] = 1000
            path.write_text(json.dumps(doc))
            lib = library.register(DB, root)
            declaration = lib.declarations['tap']
            self.assertEqual(declaration.params[0].default, 'ntap')
            with self.assertRaises(ValueError):
                library.create(Layout(), 'tap', dict(W=1002.5))
            script = "import sys; sys.path.insert(0, sys.argv[1]); import generators.pcells.zpdk45_pcells as m; assert not any(n in sys.modules for n in ('pya', 'klayout', 'klayout.db')); assert m.contracts(sys.argv[1])['tap']['parameters']['W']['max']==1000"
            subprocess.run([sys.executable, '-I', '-c', script, str(root)], cwd=root, check=True)

    def test_plan_frozen_and_covers_corners_and_stacks(self):
        rows = samples()
        for name in documents():
            subset = [r for r in rows if r['device'] == name]
            self.assertGreaterEqual(sum(r['category']=='random' for r in subset), 5)
        stacks = {(r['parameters']['bottom'], r['parameters']['top']) for r in rows if r['device']=='cap_mom'}
        self.assertEqual(len(stacks), 10)
        via = [r for r in rows if r['device']=='via_stack']
        for b, tops in documents()['via_stack']['connections'].items():
            for t in tops:
                for n in (1, 8):
                    self.assertTrue(any(r['parameters']==dict(bottom=b,top=t,rows=n,columns=n) for r in via))
        for name in ('nfet_core','pfet_core'):
            self.assertEqual({r['parameters']['M'] for r in rows if r['device']==name and r['category']=='corner'}, {1,100})

    def test_harness_substitution_removes_only_device_rectangles(self):
        from checks.pcells import common
        from checks.lvs.devices import fixtures

        self.enterContext(patch.object(fixtures, 'via_stack', cache(fixtures.via_stack)))
        self.enterContext(patch.object(fixtures, 'tap', cache(fixtures.tap)))
        with patch.object(common, 'D', ROOT):
            tested_negative = False
            for row in samples():
                # This retained raw-MOS/passive substitution harness has no
                # guard-ring extraction path. Ring geometry is checked above
                # and in test_pcell_guard_ring, not sent to the via fallback.
                if row['device'] in ('tap','via_stack','guard_ring') or row['parameters'].get('M',1)!=1:
                    continue
                case,(dx,dy) = common.lvs_case(row)
                raw = case['raw'][0]
                geometry = raw['geometry']
                moved = Counter((r.layer,r.datatype,r.x1+dx,r.y1+dy,r.x2+dx,r.y2+dy) for r in geometry.rectangles)
                self.assertEqual(moved, Counter((a,b,x1+dx,y1+dy,x2+dx,y2+dy) for (a,b,x1,y1,x2,y2),n in expected(row['device'],row['parameters']).items() for _ in range(n)))
                self.assertEqual(case['reference']['devices'][0]['parameters'], row['parameters'])
                # Corrupt the builder's declared raw rectangle: the harness must
                # reject instead of silently leaving both old and new devices.
                if row['device']=='nfet_core' and row['category']=='corner' and not tested_negative:
                    from dataclasses import replace
                    original = fixtures.fixture
                    def broken(*args,**kwargs):
                        c = original(*args,**kwargs)
                        g = c['raw'][0]['geometry']
                        c['raw'][0]['geometry'] = replace(g, rectangles=g.rectangles+(replace(g.rectangles[0],x1=-12345),))
                        return c
                    with patch.object(fixtures,'fixture',broken):
                        with self.assertRaisesRegex(ValueError,'substitution'):
                            common.lvs_case(row)
                    tested_negative = True

    def test_layout_choices_equal_generator_and_are_not_device_parameters(self):
        import itertools
        self.reuse_preflight_geometry()
        for name in ('nfet_core','pfet_core'):
            self.assertFalse(set(LAYOUT_OPTIONS) & set(specs(name)))
            for drawn,dummy,m,nf in itertools.product(('off','on'),('off','on'),(1,2,100),(1,64)):
                p=dict(W=90,L=50,NF=nf,M=m,drawn_m=drawn,dummies=dummy)
                self.assertEqual(Counter(library.create(Layout(),name,p).rectangles),expected(name,p))
                declaration=self.lib.declarations[name]
                self.assertEqual({p.name:p.default for p in declaration.params if p.name in LAYOUT_OPTIONS},
                                 dict(drawn_m='off',dummies='off'))

    def test_raw_and_synchronous_layout_option_refusals(self):
        for name in ('nfet_core','pfet_core'):
            cases={key:(True,False,None,0,1,'ON','yes','',[],{}) for key in LAYOUT_OPTIONS}
            cases['M']=(0,101,1.5,True,None)
            for key,values in cases.items():
                for value in values:
                    p=library.defaults(ROOT,name,library.contracts(ROOT)[name])
                    p.update(M=2,drawn_m='on',dummies='on')
                    p[key]=value
                    with self.subTest(name=name,key=key,value=value):
                        with self.assertRaises(ValueError): library.create(Layout(),name,p)
                        declaration=self.lib.declarations[name]
                        for k,v in p.items(): setattr(declaration,k,v)
                        declaration.layout,declaration.cell=Layout(),Cell()
                        with self.assertRaises(ValueError): declaration.produce_impl()
                        self.assertEqual(declaration.cell.rectangles,[])




