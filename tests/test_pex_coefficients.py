# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""On-demand section caching, geometry and fail-closed controls."""
from copy import deepcopy
import json
import math
from pathlib import Path
import tempfile
import unittest
import numpy as np
from checks.pex.stack_reference import dimensions, named_environments
from generators.pex.coefficients import Environment, coefficients, inventory, Coefficients
from generators.pex.field_solver import wire_section
from generators.pex.rules import EPSILON_0_F_PER_M as E, ROOT

class CoefficientTests(unittest.TestCase):
    def test_cache_mirrors_pairs_and_counts_actual_solves(self):
        from unittest.mock import patch
        value=dict(edge=[[1.,2.],[3.,4.]],matched_isolated_edge=[[.1,.2],[.3,.4]],mutual=5.)
        provider=Coefficients()
        with patch('generators.pex.coefficients._solve_request',return_value=value) as solve:
            forward=provider.pair('metal1',65,130,65,'poly')
            reverse=provider.pair('metal1',130,65,65,'poly')
            self.assertEqual(forward['mutual'],reverse['mutual'])
            self.assertEqual(forward['delta'],list(reversed(reverse['delta'])))
            self.assertEqual(solve.call_count,1)
            self.assertEqual(provider.report()['section_solves'],3)
            self.assertEqual(provider.report()['distinct_sections'],1)

    def test_collect_refuses_full_count_before_any_solve(self):
        from unittest.mock import patch
        provider=Coefficients(section_limit=1)
        provider.collect()
        for width in (65,130,260):provider.isolated('metal1',width)
        with patch('generators.pex.coefficients._solve_request') as solve:
            with self.assertRaisesRegex(ValueError,'3 distinct cross sections; raise --section-limit'):
                provider.finish(1)
            solve.assert_not_called()
        for invalid in (0,True,1.5,None):
            with self.assertRaises(ValueError):Coefficients(section_limit=invalid)

    def test_log_continuation_has_exact_anchors_and_plate(self):
        from unittest.mock import patch
        def synthetic(request):
            env,widths,gap=request
            return dict(edge=[[math.log(w),0.] for w in widths],
                        matched_isolated_edge=[[0.,0.] for w in widths],mutual=sum(map(math.log,widths)))
        provider=Coefficients()
        with patch('generators.pex.coefficients._solve_request',side_effect=synthetic):
            for multiple in (1,2,4,8,16):
                width=64*65*multiple
                iso=provider.isolated('metal1',width,'poly')
                self.assertAlmostEqual(iso['edge'][0],math.log(width))
                self.assertEqual(iso['unverified_width'],multiple>8)
                _,_,env=provider.environment('metal1','poly')
                self.assertEqual(iso['plate'],env.plates(width))
                pair=provider.pair('metal1',width,width*2,65,'poly')
                np.testing.assert_allclose(pair['delta'],[[math.log(width),0],[math.log(2*width),0]])
            self.assertTrue(all(max(key[1])<=64*65 for key in provider.requests))

    def test_invalid_process_budget_precedes_solves(self):
        from unittest.mock import patch
        provider=Coefficients()
        with patch('checks.common.job_budget',return_value=2):
            for bad in (True,0,3,7,None):
                with self.assertRaisesRegex(ValueError,'allocated budget'):provider.finish(bad)

    def test_batched_geometry_matches_direct_and_keeps_fractional_nm(self):
        from unittest.mock import patch
        from generators.pex.capacitance import Shape,extract
        from generators.pex.solve_layout import calculate
        request=dict(shapes=[dict(net='A',layer='metal1',rect=[0,0,67.5,650]),
                             dict(net='B',layer='metal1',rect=[132.5,0,197.5,650])],
                     substrate='GND',order=['metal1'])
        def synthetic(job):
            _,widths,_=job
            return dict(edge=[[w*1e-13,0.] for w in widths],
                        matched_isolated_edge=[[w*1e-13,0.] for w in widths],mutual=1e-11)
        provider=Coefficients()
        with patch('generators.pex.coefficients._solve_request',side_effect=synthetic) as solve:
            result=calculate(request,provider,jobs=1)
            self.assertEqual(solve.call_count,3)
            self.assertEqual(result['report']['section_solves'],5)
            self.assertTrue(any(key[1]==(67.5,) for key in provider.requests))
            expected,_=extract([Shape(**s) for s in request['shapes']],Coefficients(),'GND',['metal1'])
            self.assertEqual(result['caps'],expected)

    def test_layouts_share_exact_solves_and_apply_limits_per_layout(self):
        from unittest.mock import patch
        from generators.pex.solve_layout import calculate_many

        def request(width):
            return dict(shapes=[dict(net='wire',layer='metal1',rect=[0,0,width,650])],
                        substrate='body',order=['metal1'],section_limit=1)

        with patch('generators.pex.solve_layout.job_budget',return_value=1), \
                patch('generators.pex.coefficients._solve_request',
                      return_value=dict(edge=[[1e-11,0.]])) as solve:
            first,second,repeat=calculate_many([request(65),request(70),request(65)])
        self.assertEqual(solve.call_count,2)
        self.assertEqual([r['report']['distinct_sections'] for r in (first,second,repeat)],[1,1,1])
        self.assertEqual([r['report']['section_solves'] for r in (first,second,repeat)],[1,1,0])
        self.assertEqual(first['caps'],repeat['caps'])
        self.assertNotEqual(first['caps'],second['caps'])

    def test_environment_inventory_and_geometry_identity(self):
        mapping,geometries=inventory()
        self.assertEqual(len(mapping),286)
        self.assertLess(len(geometries),len(mapping))
        for key,row in geometries.items():
            env=Environment(**row['environment'])
            self.assertEqual(env.key,key)
            self.assertEqual(row['widths'],sorted(set(row['widths'])))
            self.assertTrue(all(x>0 for x in env.plates(row['widths'][0])[:1]))
            self.assertTrue(all(item['cutoff']>=32*env.horizon for item in mapping.values() if item['key']==key))
        a=mapping['metal1/poly/open']; b=mapping['metal1/substrate/open']
        self.assertNotEqual(a['key'],b['key'])

    def test_named_environments_match_the_stack(self):
        stack = json.loads((ROOT/'tech/stack.json').read_text())
        expected = {name: dimensions(stack, *name) for name in named_environments(stack)}
        self.assertEqual(expected['metal1', 'substrate', 'open'],
                         (130, 470, None, ((0, 300, 3.9), (300, 600, 2.5))))
        self.assertEqual(expected['poly', 'substrate', 'metal1'],
                         (85, 300, 85, ((0, 300, 3.9), (300, 470, 2.5))))
        self.assertEqual(expected['metal1', 'poly', 'metal2'],
                         (130, 85, 120, ((0, 335, 2.5),)))

        def read_provider(provider):
            self.assertEqual(set(provider.data['mapping']), {'/'.join(name) for name in expected})
            actual = {}
            for name in expected:
                _, _, env = provider.environment(*name)
                actual[name] = (env.thickness, env.height, env.upper, env.bands)
            return actual

        self.assertEqual(read_provider(Coefficients()), expected)
        changed = deepcopy(stack)
        changed['field_oxide_reference']['depth_nm']['value'] *= 2
        with tempfile.TemporaryDirectory() as scratch:
            tech = Path(scratch)/'tech'
            tech.mkdir()
            (tech/'stack.json').write_text(json.dumps(changed))
            (tech/'rules.json').write_bytes((ROOT/'tech/rules.json').read_bytes())
            actual = read_provider(Coefficients(root=tech.parent))
        mismatches = {name for name, geometry in expected.items() if actual[name] != geometry}
        self.assertEqual(mismatches, {name for name in expected if name[1] == 'substrate'})
        self.assertEqual(actual['metal1', 'substrate', 'open'][1], 770)
        self.assertEqual(actual, {name: dimensions(changed, *name) for name in expected})

    def test_section_agrees_with_existing_homogeneous_coupon_and_scaling(self):
        env=Environment(1,2,None,((0,3,2.5),))
        value=coefficients(env,[1,2],.7,resolution=12)
        scaled=coefficients(Environment(10,20,None,((0,30,2.5),)),[10,20],7,resolution=12)
        np.testing.assert_allclose(value['edge'],scaled['edge'],rtol=1e-9)
        self.assertAlmostEqual(value['mutual']/scaled['mutual'],1,places=9)
        same=coefficients(env,[1,1],.7,resolution=12)
        reference=wire_section(1,1,2,2.5,.7,resolution=12)
        i=reference.terminals.index('wire0')
        self.assertAlmostEqual(same['total'][0]/reference.matrix_F_per_m[i,i],1,places=9)
        doubled=coefficients(Environment(1,2,None,((0,3,5),)),[1,2],.7,resolution=12)
        self.assertGreater(abs(doubled['total'][0]/value['total'][0]-1),.15)


    def test_plates_are_series_dielectrics_and_upper_plane_shields(self):
        env=Environment(1,2,3,((0,1,2),(1,6,4)))
        self.assertAlmostEqual(env.plates(5)[0]/(E*5/(1/2+1/4)),1,places=12)
        self.assertAlmostEqual(env.plates(5)[1]/(E*5/(3/4)),1,places=12)
        r=coefficients(env,[1,1],1,resolution=12)
        for total,edge in zip(r['total'],r['edge']):
            self.assertAlmostEqual(total/(sum(env.plates(1))+sum(edge)+r['mutual']),1,places=9)
        no_upper=coefficients(Environment(1,2,None,((0,1,2),(1,3,4))),[1,1],1,resolution=12)
        self.assertGreater(no_upper['mutual'],r['mutual'])


    def test_uniform_interval_clamps_only_the_complete_plane(self):
        from generators.pex.coefficients import Coefficients
        table=object.__new__(Coefficients)
        table.isolated=lambda *a:dict(plane=[4.,0.],unverified_width=False)
        table.pair=lambda *a:dict(delta=[[-3.,0.],[-3.,0.]],mutual=4.)
        free=table.wire('layer',1)
        pair=table.wire('layer',1,[(2,1)])
        flanked=table.wire('layer',1,[(2,1),(2,1)])
        self.assertEqual(free['total'],4.)
        self.assertEqual(pair['plane'],[1.,0.])
        self.assertFalse(pair['clamped'])
        self.assertEqual(flanked['total'],8.)
        self.assertEqual(flanked['plane'],[0.,0.])
        self.assertTrue(flanked['clamped'])
        with self.assertRaisesRegex(ValueError,'At most one neighbour'):
            table.wire('layer',1,[(2,1)]*3)


    def test_pair_isolation_uses_the_identical_mesh(self):
        # Synthetic project geometry with unlike dielectric bands. The common
        # grid removes a subtraction of unrelated isolated discretization errors.
        env=Environment(1,3,1,((0,3,4),(3,5,2)))
        pair=coefficients(env,[.7,1.3],4,resolution=12,matched_isolation=True)
        for i,width in enumerate((.7,1.3)):
            iso=pair['matched_isolated_edge'][i]
            delta=[p-s for p,s in zip(pair['edge'][i],iso)]
            self.assertTrue(all(v<0 for v in delta))
            reconstructed=sum(env.plates(width))+sum(iso)+sum(delta)+pair['mutual']
            self.assertAlmostEqual(reconstructed/pair['total'][i],1,places=9)
        doubled=coefficients(Environment(1,3,1,((0,3,8),(3,5,4))),[.7,1.3],4,
                             resolution=12,matched_isolation=True)
        np.testing.assert_allclose(doubled['matched_isolated_edge'],
                                   2*np.array(pair['matched_isolated_edge']),rtol=1e-9)


    def test_cutoff_does_not_accept_nonfinite_geometry(self):
        from generators.pex.coefficients import Coefficients
        table=object.__new__(Coefficients)
        table.environment=lambda *a:(dict(minimum_width=1,minimum_spacing=1,cutoff=10),{},None)
        self.assertEqual(table.pair('layer',1,1,11)['mutual'],0.)
        for bad in (float('inf'),float('nan'),-1,0,True):
            for values in ((bad,1,11),(1,bad,11),(1,1,bad)):
                with self.subTest(values=values),self.assertRaises(ValueError):
                    table.pair('layer',*values)



    def test_poly_spacing_uses_field_poly_rule_not_gate_rule(self):
        import json
        from generators.pex.rules import ROOT
        rules=json.loads((ROOT/'tech/rules.json').read_text())['rules']
        mapping,_=inventory()
        expected=max(r['value'] for r in rules if r['kind']=='space' and 'poly' in r.get('layers',[]))
        self.assertEqual(mapping['poly/substrate/open']['minimum_spacing'],expected)
        gates=next(r['value'] for r in rules if r['id']=='POLY.2')
        self.assertNotEqual(expected,gates)
