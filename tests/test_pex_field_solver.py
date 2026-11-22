# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Field physics, convergence, charge accounting and deliberate fault controls."""
from dataclasses import replace
import unittest

import numpy as np

from checks.pex.field import compare, exact_checks, matrix_checks, metrics
from generators.pex.field_solver import Rectangle, graded_axis, solve, wire_section
from generators.pex.rules import EPSILON_0_F_PER_M


class FieldSolverTests(unittest.TestCase):
    def test_native_failure_keeps_the_registered_result_protocol(self):
        import json,tempfile
        from pathlib import Path
        from unittest.mock import patch
        from checks.pex import field
        with tempfile.TemporaryDirectory() as directory:
            output=Path(directory)/'result.json'
            with patch('sys.argv',['field','--out',str(output)]), \
                    patch.object(field,'verify',return_value={'status':'pass'}), \
                    patch('checks.pex.qualification.load_record',return_value={'summary':{}}), \
                    patch('checks.pex.coupling.verify',return_value={'passed':True}), \
                    patch('tempfile.mkdtemp',return_value=directory), \
                    patch('checks.common.command',side_effect=RuntimeError('synthetic native failure')):
                self.assertEqual(field.main(),2)
            result=json.loads(output.read_text())
            self.assertEqual(result['status'],'could not run')
            self.assertIn('synthetic native failure',result['error'])

    def test_exact_layered_plate_and_coax_convergence(self):
        rows = exact_checks()
        for row in rows[:2]+rows[-1:]:
            self.assertTrue(row['pass'],row)
        errors = [abs(r['ratio']-1) for r in rows[2:]]
        self.assertGreater(errors[0],errors[1])
        self.assertGreater(errors[1],errors[2])
        self.assertFalse(compare(rows[-1]['actual_F_per_m'],rows[-1]['expected_F_per_m']/2,.02))

    def test_matrix_flux_symmetry_and_charge(self):
        solution = wire_section(1,1,1,2.5,spacing=.7,resolution=12)
        for name,value in matrix_checks(solution).items():
            self.assertTrue(value if isinstance(value,bool) else value < 1e-9,(name,value))
        c = solution.matrix_F_per_m
        self.assertAlmostEqual(c[1,1]/c[2,2],1,places=10)
        self.assertTrue(np.all(np.linalg.eigvalsh(c) > -1e-20))
        # A deliberately swapped flux column must fail a voltage/charge check.
        wrong = replace(solution,matrix_F_per_m=c[:,[0,2,1]])
        self.assertGreater(matrix_checks(wrong)['arbitrary_voltage_charge_relative'],.1)
        with self.assertRaises(ValueError):
            solution.charges([float('nan')]*3)
        with self.assertRaises(ValueError):
            solution.charges([1,0])

    def test_scale_permittivity_translation_and_mesh(self):
        base = wire_section(1,1,1,2.5,.7,resolution=12)
        fine = wire_section(1,1,1,2.5,.7,resolution=24)
        scaled = wire_section(100,100,100,2.5,70,resolution=12)
        double = wire_section(1,1,1,5,.7,resolution=12)
        np.testing.assert_allclose(scaled.matrix_F_per_m,base.matrix_F_per_m,rtol=1e-10,atol=1e-22)
        np.testing.assert_allclose(double.matrix_F_per_m,2*base.matrix_F_per_m,rtol=1e-10,atol=1e-22)
        for key,value in metrics(base).items():
            self.assertTrue(compare(value,metrics(fine)[key],.01))
        self.assertFalse(compare(metrics(double)['total_F_per_m'],metrics(base)['total_F_per_m'],.15))
        x,y = np.linspace(0,3,16),np.linspace(0,2,21)
        a = solve(x,y,[],[(0,2,2.5)],{'bottom':'a','top':'b'})
        b = solve(x+7,y-4,[],[(-4,-2,2.5)],{'bottom':'a','top':'b'})
        np.testing.assert_allclose(a.matrix_F_per_m,b.matrix_F_per_m,rtol=1e-11,atol=1e-22)

    def test_three_plate_shield_and_layered_series(self):
        # Middle plate divides the domain: exact outer mutual is zero.
        x,y = np.linspace(0,3,13),np.linspace(0,4,17)
        section = solve(x,y,[Rectangle('middle',0,1,3,2)],
                        [(0,1,2),(1,2,3),(2,4,5)],{'bottom':'bottom','top':'top'})
        expected = EPSILON_0_F_PER_M*np.array([[6,-6,0],[-6,13.5,-7.5],[0,-7.5,7.5]])
        np.testing.assert_allclose(section.matrix_F_per_m,expected,rtol=1e-11,atol=1e-22)
        missing = solve(x,y,[],[(0,1,2),(1,2,3),(2,4,5)],{'bottom':'bottom','top':'top'})
        self.assertGreater(-missing.matrix_F_per_m[0,1],1e-12)

    def test_layered_plate_seeded_parameters(self):
        # Synthetic project geometries sample unlike dielectric jumps and meshes.
        random = np.random.default_rng(814)
        for unused in range(12):
            widths = random.uniform(.1,3,5)
            epsilon = random.uniform(.5,8,5)
            y = np.concatenate(([0],np.cumsum(widths)))
            x = np.linspace(0,random.uniform(.1,10),11)
            bands = list(zip(y[:-1],y[1:],epsilon))
            solution = solve(x,y,[],bands,{'bottom':'a','top':'b'})
            exact = EPSILON_0_F_PER_M*(x[-1]-x[0])/np.sum(widths/epsilon)
            self.assertTrue(compare(solution.matrix_F_per_m[0,0],exact,1e-10))

    def test_grading_and_input_refusals(self):
        axis = graded_axis([0,.3,1,2],.01)
        self.assertTrue(np.all(np.diff(axis)>0))
        self.assertTrue(all(v in axis for v in (0,.3,1,2)))
        for step in (0,-1,float('nan')):
            with self.assertRaises(ValueError):
                graded_axis([0,1],step)
        for bad in (0,-1,float('nan'),float('inf')):
            for index in range(5):
                args = [1,1,1,2.5,.7]
                args[index] = bad
                with self.subTest(index=index,bad=bad),self.assertRaises(ValueError):
                    wire_section(*args)
        for resolution in (0,3,4.5,True):
            with self.assertRaises(ValueError):
                wire_section(1,1,1,2.5,resolution=resolution)
        x=y=np.linspace(0,2,5)
        cases = [
            (x[::-1],y,[],[(0,2,2.5)],{'bottom':'a','top':'b'}),
            (x,y,[],[(0,1,2.5)],{'bottom':'a','top':'b'}),
            (x,y,[],[(0,1,2.5),(1.5,2,2.5)],{'bottom':'a','top':'b'}),
            (x,y,[],[(0,2,-1)],{'bottom':'a','top':'b'}),
            (x,y,[],[(0,.7,2),(.7,2,3)],{'bottom':'a','top':'b'}),
            (x,y,[Rectangle('b',.2,.5,1,1)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[Rectangle('b',-1,.5,1,1)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[Rectangle('b',0,0,1,1)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[Rectangle('b',0,.5,1,1),Rectangle('c',1,.5,1.5,1)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[Rectangle('b',0,.5,1,1),Rectangle('c',.5,.5,1.5,1)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[Rectangle('b',0,.5,1,1),Rectangle('c',1,1,1.5,1.5)],[(0,2,2.5)],{'bottom':'a'}),
            (x,y,[],[(0,2,2.5)],{'bottom':'a','left':'b'}),
            (x,y,[],[(0,2,2.5)],{}),
            (x,y,[],[(0,2,2.5)],{'unknown':'a','top':'b'}),
        ]
        for args in cases:
            with self.subTest(args=args),self.assertRaises(ValueError):
                solve(*args)

    def test_screened_mutual_survives_terminal_reference_choice(self):
        # Synthetic project geometry: a very small mutual must come from
        # directly solved wire columns, not cancellation of unit potentials.
        x=graded_axis([-60,-31,-30,30,31,60],.05,1.1)
        y=graded_axis([0,1,2,3],.05,1.1)
        rects=[Rectangle('a',-31,1,-30,2),Rectangle('z',30,1,31,2)]
        solutions=[solve(x,y,rects,[(0,3,2.5)],{'bottom':name,'top':'upper'})
                   for name in ('lower','zz_ground')]
        mutuals=[]
        for solution in solutions:
            i,j=map(solution.terminals.index,('a','z'))
            a,b=-solution.matrix_F_per_m[i,j],-solution.matrix_F_per_m[j,i]
            self.assertGreater(a,0)
            self.assertAlmostEqual(a/b,1,places=7)
            mutuals.append(a)
        self.assertAlmostEqual(mutuals[0]/mutuals[1],1,places=7)
