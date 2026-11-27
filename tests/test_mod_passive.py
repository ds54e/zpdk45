# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Passive contracts, whole-domain sampling and deliberately invalid inputs."""
import itertools
import json
import math
from pathlib import Path
import random
import re
import shutil
import tempfile
import unittest
from models.passive.generate import Inputs, render, render_inductor
from test_devices import resolve

ROOT = Path(__file__).resolve().parents[1]


class PassiveTests(unittest.TestCase):
    def setUp(self):
        self.data = Inputs(ROOT)
        self.rules = {r['id']:r for r in json.loads((ROOT/'tech/rules.json').read_text())['rules']}

    def domains(self):
        for name, c in self.data.contracts.items():
            choices = [(b,t) for b,tops in c.get('connections',{}).items() for t in tops] if name=='cap_mom' else [None]
            for selection in choices:
                yield name, selection, self.data.bounds(name,selection)

    def samples(self):
        rng=random.Random(4701)
        for name, selection, bounds in self.domains():
            if name == 'ind_spiral':
                # Use the legal corners, grid points and fixed-seed draws.
                from checks.pcells.inductor import samples
                for row in samples():
                    if not row.reason:
                        yield name, row.parameters
                continue
            base={'bottom':selection[0],'top':selection[1]} if selection else {}
            keys=[k for k in bounds if k not in base]
            axes=[]
            for k in keys:
                b=bounds[k]
                axes.append(sorted({b['min'],b['max'],*(b['min']+((b['max']-b['min'])*f//b['grid'])*b['grid'] for f in (.25,.5,.75))}))
            points=list(itertools.product(*axes))
            for _ in range(50):
                points.append(tuple(bounds[k]['min']+rng.randrange(int((bounds[k]['max']-bounds[k]['min'])/bounds[k]['grid'])+1)*bounds[k]['grid'] for k in keys))
            for point in points:
                yield name,dict(base,**dict(zip(keys,point)))

    def test_generator_deterministic_and_committed(self):
        for filename, generate, devices, nested in (
                ('zpdk45_passive.lib', render, ['res_poly', 'cap_mom', 'dio_np', 'dio_pn'], []),
                ('zpdk45_inductor.lib', render_inductor, ['ind_spiral'], ['spiral_body'])):
            with self.subTest(library=filename):
                text = generate(ROOT)
                self.assertEqual(text, generate(ROOT))
                self.assertEqual(text, (ROOT/'models/lib'/filename).read_text())
                self.assertEqual(re.findall(r'^\.subckt (\w+)', text, re.M), (devices+nested)*3)
                self.assertEqual(text.count('sqrt(-1)'), len(devices)*3)
                for name in devices:
                    contract = self.data.contracts[name]
                    header = next(line for line in text.splitlines() if line.startswith(f'.subckt {name} '))
                    terminals, parameters = header.split(' params: ')
                    self.assertEqual(terminals.split()[2:], [t['name'] for t in contract['terminals']])
                    self.assertEqual(parameters.split(), [p+'=-1' for p in contract['parameters']])

    def test_bounds_from_independent_contract_resolver(self):
        for name,selection,bounds in self.domains():
            metals=list(range(int(selection[0][5:]),selection[1]+1)) if selection else None
            for key,bound in bounds.items():
                spec=self.data.contracts[name]['parameters'][key]
                self.assertEqual(bound,{k:resolve(spec[k],self.rules,metals) for k in ('min','max','grid')})

    def test_full_domain_samples_and_electrical_formulas(self):
        for name,params in self.samples():
            self.data.validate(name,params)
            if name=='res_poly':
                stack=self.data.stack
                expected=stack['poly']['sheet_res_ohm_sq']['value']*params['L']/params['W']+2*stack['poly_dielectric']['via_res_ohm']['value']
                self.assertAlmostEqual(self.data.resistance(**params),expected)
            elif name=='cap_mom':
                self.assertGreater(self.data.capacitance(**params),0)

    def test_each_bound_grid_type_and_missing_parameter_refused(self):
        for name,selection,bounds in self.domains():
            base={k:v['min'] for k,v in bounds.items()}
            if selection:base.update(bottom=selection[0],top=selection[1])
            for key,b in bounds.items():
                for bad in (b['min']-b['grid'],b['max']+b['grid'],b['min']+b['grid']/2,True,None,'bad',math.nan,math.inf):
                    with self.subTest(name=name,selection=selection,key=key,bad=bad),self.assertRaises(ValueError):
                        self.data.validate(name,dict(base,**{key:bad}))
            for key in base:
                with self.assertRaises(ValueError):self.data.validate(name,{k:v for k,v in base.items() if k!=key})
            with self.assertRaises(ValueError):self.data.validate(name,dict(base,unknown=1))
            if selection:
                with self.assertRaises(ValueError):self.data.validate(name,dict(base,bottom='metal10'))

    def isolated(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);root=Path(tmp.name)
        for folder in ('tech','devices','models/lib'):
            destination = root/folder
            shutil.copytree(ROOT/folder, destination, copy_function=shutil.copyfile)
            # Do not carry read-only checkout permissions into mutation fixtures.
            for path in (destination, *destination.rglob('*')):
                if path.is_dir(): path.chmod(0o700)
        return root

    def test_missing_and_invalid_physical_data_refused(self):
        for value in (None,True,0,-1,math.nan,math.inf):
            root=self.isolated();path=root/'tech/stack.json';stack=json.loads(path.read_text())
            next(r for r in stack['rows'] if r['name']=='metal1')['eps_r']['value']=value
            path.write_text(json.dumps(stack))
            with self.assertRaisesRegex(ValueError,'metal1.eps_r'):render(root)
        root=self.isolated();path=root/'tech/stack.json';stack=json.loads(path.read_text())
        next(r for r in stack['rows'] if r['name']=='poly').pop('sheet_res_ohm_sq');path.write_text(json.dumps(stack))
        with self.assertRaisesRegex(ValueError,'poly.sheet_res_ohm_sq'):render(root)

    def test_junction_mapping_and_mutation(self):
        text=render(ROOT)
        for name,j in self.data.junctions.items():
            block=text.split('.subckt '+name+' ')[1].split('.ends')[0]
            for output,key in [('cjo','cjd'),('cjsw','cjswd'),('tnom','tnom')]:
                self.assertEqual(float(re.search(r'\b'+output+r'=([^\s)]+)',block)[1]),j[key])
        root=self.isolated();path=root/'models/lib/zpdk45.lib';text=path.read_text()
        path.write_text(re.sub(r'(?m)^\+ cjd=\S+','+ cjd=0.002',text,count=1))
        self.assertNotEqual(render(root),render(ROOT))
