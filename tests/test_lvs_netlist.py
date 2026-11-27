# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure subset and CLI preflight checks; native evidence is separate."""
import contextlib
import io
import itertools
from decimal import Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from generators.klayout import release
from unittest.mock import patch
# Discovery may start in another checkout: candidate sources come first.
CANDIDATE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE_ROOT))

from generators.klayout import netlist_ref as n
from tools import zpdk45_lvs as cli
from checks.lvs.devices import fixtures

SEED = 320045


def render(case):
    spec = case['reference']
    lines = ['.subckt '+spec['circuit']+' '+' '.join(g[0] for g in spec['expected_nets'])]
    for d in spec['devices']:
        c = next(c for c in n.contracts() if c['name'] == d['device'])
        p = d['parameters']
        values = dict(W=Decimal(str(p['W']))*Decimal(str(p['NF']))*Decimal('1e-9'),
                      L=Decimal(str(p['L']))*Decimal('1e-9'),NF=p['NF'],M=p['M'])
        lines.append(' '.join([d['name'], *(d['terminals'][t['name']] for t in c['terminals']),
                               c['spice_model'], *(k+'='+str(v) for k,v in values.items())]))
    return '\n'.join(lines+['.ends'])+'\n'


class Netlist(unittest.TestCase):


    def test_independent_forward_mapping(self):
        text = '.subckt TOP D G S B\nM0 D G S B nfet_core W=0.37u L=52.5n NF=4 M=3\n.ends\n'
        actual, _ = n.parse(text, 'TOP')
        self.assertEqual(actual, dict(schema_version=2, circuit='TOP',
            expected_nets=[['D'],['G'],['S'],['B']], devices=[dict(name='M0', device='nfet_core',
            terminals=dict(D='D',G='G',S='S',B='B'), parameters=dict(W=92.5,L=52.5,NF=4,M=3))]))

    def test_exact_baselines(self):
        for kind in ('nfet_core','pfet_core'):
            case = fixtures.single(kind=kind)
            self.assertEqual(n.parse(render(case),case['name'])[0],case['reference'])

    def test_ports_differing_only_by_case_are_duplicates(self):
        text = '''.subckt TOP D G S d
M1 D G S d nfet_core W=100n L=50n
.ends
'''
        with self.assertRaisesRegex(ValueError, '^DUPLICATE_PORT$'):
            n.parse(text, 'TOP')

    def test_net_discovery_keeps_first_spelling_and_order_across_device_types(self):
        text = '''.subckt TOP Drain Bulk
M0 drain Shared Source bulk nfet_core W=100n L=50n
Xr0 shared Next res_poly W=1000 L=1000
M1 NEXT SHARED source Bulk nfet_core W=100n L=50n
.ends
'''
        actual, _ = n.parse(text, 'TOP')
        self.assertEqual(actual['expected_nets'], [['Drain'], ['Bulk'], ['Shared'], ['Source'], ['Next']])
        self.assertEqual([d['terminals'] for d in actual['devices']], [
            dict(D='Drain', G='Shared', S='Source', B='Bulk'),
            dict(A='Shared', B='Next'),
            dict(D='Next', G='Shared', S='Source', B='Bulk'),
        ])

    def test_contract_corners_and_seeded_random(self):
        from generators.pcells.zpdk45_pcells import contracts
        from generators.pcells.tapvia import Inputs

        # Each fixture translates the same body taps and via stacks into its
        # own drawing. Their unshifted rectangles only need to be built once.
        self.enterContext(patch.object(fixtures, 'via_stack', cache(fixtures.via_stack)))
        self.enterContext(patch.object(fixtures, 'tap', cache(fixtures.tap)))
        inputs = Inputs()
        device_contracts = contracts(CANDIDATE_ROOT)
        ns = n.namespace()
        rng = random.Random(SEED)
        netlist_contracts = n.contracts()
        models = [c['name'] for c in netlist_contracts if 'layout_class' not in c]
        self.assertCountEqual(models, [name for name, doc in device_contracts.items()
                                       if doc.get('spice_model') and 'layout_class' not in doc])
        # The checkout also holds PCell contracts for unselected releases.
        io_pcells = {name for name, doc in device_contracts.items() if 'layout_class' in doc}
        self.assertCountEqual([c['layout_class'] for c in netlist_contracts if 'layout_class' in c],
                              io_pcells if release.includes('devices/thkox') else set())
        for kind in models:
            specs = {k: dict(v, **{bound: Decimal(str(float(inputs.resolve(v[bound]))))
                                  for bound in ('min','max','grid')})
                     for k,v in device_contracts[kind]['parameters'].items()}
            axes = [specs[k] for k in ('W','L','NF')]
            points = list(itertools.product(*[(a['min'],a['max']) for a in axes]))
            points += [tuple(Decimal(rng.randint(int(a['min']/a['grid']),int(a['max']/a['grid'])))*a['grid'] for a in axes) for _ in range(10)]
            for w,l,nf in points:
                case = fixtures.single(kind=kind,W=float(w),L=float(l),NF=int(nf))
                # Render using exact decimals rather than binary float text.
                case['reference']['devices'][0]['parameters'].update(W=w,L=l,NF=int(nf))
                actual = n.parse(render(case),case['name'])[0]
                self.assertEqual(actual,case['reference'])
                self.assertEqual(ns['canonical_parameters'](actual['devices'][0])['W'],int(Fraction(w)/Fraction(ns['MOS_SPEC']['dbu_nm'])))

    def test_comments_continuation_and_ignored_cards(self):
        text="* comment\n.include private\n.LIB unused tt\n.SUBCKT TOP D G S B\nM1 D G S B nfet_core W=2u\n+ L=1u NF=2 M=1\n.ENDS top\n.end\n"
        spec,ignored=n.parse(text,'top')
        self.assertEqual(spec['devices'][0]['parameters']['W'],1000)
        self.assertEqual(len(ignored),3)

    def test_refusals_before_application_with_working_baseline(self):
        base='.subckt TOP D G S B\nM1 D G S B nfet_core W=2u L=1u NF=2 M=1\n.ends\n'
        cases=[(base.replace('M=1','M=101'),'OUT_OF_RANGE: M'),
               (base.replace('M1','X1'),'NOT_SUPPORTED_ELEMENT'),
               (base.replace('M1','RES1'),'NOT_SUPPORTED_ELEMENT'),
               (base.replace('W=2u','W=no'),'MALFORMED_NUMBER'),
               (base.replace('W=2u',''),'MISSING_PARAMETER'),
               (base.replace('L=1u',''),'MISSING_PARAMETER'),
               (base.replace('W=2u','W=2.0001u'),'NOT_DBU'),
               (base.replace('W=2u','W=2.001u'),'OFF_GRID'),
               (base.replace('W=2u','W=10n'),'OUT_OF_RANGE'),
               (base.replace('.ends','.param X=1\n.ends'),'UNSUPPORTED_DOT_CARD'),
               (base.replace('.ends','M1 D G S B nfet_core W=2u L=1u\n.ends'),'DUPLICATE_INSTANCE'),
               (base.replace('TOP D G S B','TOP D G S D'),'DUPLICATE_PORT')]
        cases += [(base.replace('nfet_core',kind),'NO_SPICE_MODEL_IN_CONTRACT') for kind in ('res_poly','cap_mom','dio_np','dio_pn','var_nmos','unknown')]
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'input.spice'; source.write_text(base)
            args=['--layout','unused','--netlist',str(source),'--cell','TOP','--report',str(Path(directory)/'report')]
            with patch.object(cli,'run',return_value=0) as run, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(args),0);run.assert_called_once()
                for text,cause in cases:
                    with self.subTest(cause=cause,text=text):
                        run.reset_mock();errors.seek(0);errors.truncate();source.write_text(text)
                        self.assertEqual(cli.main(args),2);self.assertIn(cause,errors.getvalue());run.assert_not_called()
                for bad in (args[:-4]+args[-2:],args+['--reference','unused']):
                    run.reset_mock();self.assertEqual(cli.main(bad),2);run.assert_not_called()

    def test_registered_native_controls_are_effective(self):
        from checks.lvs.netlist.mos_cases import spice
        case=fixtures.single(name='PFET',kind='pfet_core')
        original=spice(case)
        swapped=original.replace('M0 X0D X0G X0S X0B','M0 X0D X0B X0S X0G')
        self.assertNotEqual(original,swapped)
        spec=n.parse(swapped,'PFET')[0]
        self.assertEqual(spec['devices'][0]['terminals'],dict(D='X0D',G='X0B',S='X0S',B='X0G'))
        self.assertNotEqual(spec,case['reference'])

    def test_actual_native_builder_all_nine_cases(self):
        from checks.lvs.netlist.mos_cases import registered_cases, exact_api_number
        rows=registered_cases()
        self.assertEqual([r[0] for r in rows],['nfet','pfet','width','gate_bulk','extra','multiplier','hierarchy','number','passive'])
        parsed={}
        for name,case,text,expected,cause in rows:
            with self.subTest(case=name):
                self.assertTrue(case['shapes'])
                if expected == 2:
                    with self.assertRaisesRegex(ValueError,cause):n.parse(text,case['name'])
                else:
                    actual=n.parse(text,case['name'])[0]
                    parsed[name]=actual
                    if expected == 0:self.assertEqual(actual,case['reference'])
                    else:self.assertNotEqual(actual,case['reference'])
        ns=n.namespace();spec=ns['MOS_SPEC']
        step=spec['grid_dbu']
        self.assertEqual(step,spec['devices']['nfet_core']['parameters']['W']['grid'])
        before=ns['canonical_parameters'](parsed['nfet']['devices'][0])
        after=ns['canonical_parameters'](parsed['width']['devices'][0])
        self.assertEqual(after['W']-before['W'],step)
        self.assertEqual({k:v for k,v in after.items() if k!='W'},{k:v for k,v in before.items() if k!='W'})
        self.assertEqual(len(parsed['extra']['devices']),2)
        self.assertEqual(parsed['gate_bulk']['devices'][0]['terminals'],dict(D='X0D',G='X0B',S='X0S',B='X0G'))
        self.assertIs(type(exact_api_number(Decimal('1000'))),int)
        self.assertEqual(Fraction.from_float(exact_api_number(Decimal('1002.5'))),Fraction(2005,2))
        with self.assertRaisesRegex(ValueError,'not exactly representable'):exact_api_number(Decimal('0.1'))

    def test_exact_products_reject_rounding(self):
        self.assertEqual(n.number("'90*64*1e-9'"),Decimal('0.000005760'))
        for text in ('1junk','NaN','1e9999',"'2/3'",'1ufoo'):
            with self.assertRaises(ValueError):n.number(text)
        with self.assertRaisesRegex(ValueError,'NOT_DBU'):
            n.parse('.subckt TOP D G S B\nM1 D G S B nfet_core W=1u L=1u NF=3\n.ends','TOP')


PASSIVE_SEED = 530045


class PassiveNetlist(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.lvs.netlist.passive_cases import spice, baselines
        cls.render = staticmethod(spice)
        cls.baselines = baselines()
        cls.ns = n.namespace()
        cls.contracts = {k: v for k, v in cls.ns['MOS_SPEC']['devices'].items()
                         if k not in {c['name'] for c in n.contracts()}}

    def test_exact_passive_baselines(self):
        for case in self.baselines:
            with self.subTest(device=case['reference']['devices'][0]['device']):
                self.assertEqual(n.parse(self.render(case['reference']), case['name'])[0], case['reference'])

    def test_contract_corners_grid_and_seeded_random(self):
        from generators.pcells.inductor import ind_spiral
        rng = random.Random(PASSIVE_SEED)
        count = 0
        spiral_refusals = 0
        for kind, contract in self.contracts.items():
            stacks = contract.get('stacks', {None: contract})
            for stack, bounds in stacks.items():
                axes = list(bounds['parameters'].items())
                endpoints = [(a['min'], a['max']) for key, a in axes]
                points = list(itertools.product(*endpoints))
                points += list(itertools.product(*[(a['min'], ((a['min']+a['max'])//(2*a['grid']))*a['grid'], a['max']) for key, a in axes]))
                points += [tuple(rng.randint(a['min']//a['grid'], a['max']//a['grid'])*a['grid'] for key, a in axes) for _ in range(10)]
                def reference(point):
                    params = {key: Decimal(self.ns['exact_nm'](v)) if key in ('W', 'L', 'DOUT', 'S') else v
                              for (key, a), v in zip(axes, point)}
                    if stack:
                        bottom, top = stack.split(':'); params.update(bottom=bottom, top=int(top))
                    return dict(schema_version=2, circuit='TOP', expected_nets=[['A'], ['B']], devices=[
                        dict(name='P0', device=kind, terminals=dict(zip(contract['terminals'], ('A', 'B'))), parameters=params)])
                for point in points:
                    with self.subTest(kind=kind, stack=stack, point=point):
                        ref = reference(point)
                        if kind == 'ind_spiral':
                            # Independent axis samples can close a spiral or violate
                            # a wide-spacing tier. Check every refusal against the PCell.
                            params = ref['devices'][0]['parameters']
                            try:
                                ind_spiral(**{k: Fraction(v) for k, v in params.items()})
                            except ValueError as error:
                                if str(error).startswith('Turn spacing violates'):
                                    cause = 'IND_WIDE_SPACE'
                                elif str(error) in ('Winding closes the inner opening',
                                                   'Inner landing has no clearance from the upper bend'):
                                    cause = 'IND_INNER_CLEARANCE'
                                else:
                                    raise
                                with self.assertRaisesRegex(ValueError, cause):
                                    n.parse(self.render(ref), 'TOP')
                                spiral_refusals += 1
                                continue
                        actual = n.parse(self.render(ref), 'TOP')[0]
                        self.assertEqual(actual, ref)
                        canonical = self.ns['canonical_parameters'](actual['devices'][0])
                        expected = dict(zip((k for k, a in axes), point))
                        if kind.startswith('dio_'):
                            expected = dict(zip(('W', 'L'), sorted(point)))
                        if stack:
                            expected.update(bottom=int(stack.split(':')[0][5:]), top=int(stack.split(':')[1]))
                        self.assertEqual(canonical, expected)
                        count += 1
                for index, (key, axis) in enumerate(axes):
                    for boundary, delta in (('min', -1), ('max', 1)):
                        # Diode sides are unordered: keep the other side at its
                        # maximum so an exceeded short-side bound cannot rotate.
                        point = [a['max'] for k, a in axes]
                        point[index] = axis[boundary]+delta*axis['grid']
                        with self.subTest(kind=kind, stack=stack, key=key, boundary=boundary):
                            with self.assertRaisesRegex(ValueError, 'OUT_OF_RANGE'):
                                n.parse(self.render(reference(point)), 'TOP')
        spiral_points = 0
        if release.includes('devices/ind_spiral.json'):
            spiral_points = 2**4 + 3**4 + 10
            self.assertGreater(spiral_refusals, 0)
            self.assertLess(spiral_refusals, spiral_points)
        else:
            self.assertEqual(spiral_refusals, 0)
        self.assertEqual(count + spiral_refusals, 13*23 + 45 + spiral_points)

    def test_library_interface_consistency_and_negative_controls(self):
        import re
        from checks.lvs.inductor import DEFAULT, REFERENCE

        lines = []
        for name in ('zpdk45_passive.lib', 'zpdk45_varactor.lib', 'zpdk45_inductor.lib'):
            if not release.includes('models/lib/'+name):
                continue
            depth = 0
            for line in (CANDIDATE_ROOT/'models/lib'/name).read_text().splitlines():
                tag = line.split(' ', 1)[0].lower()
                if tag == '.subckt':
                    if depth == 0:
                        lines.append(line)
                    depth += 1
                elif tag == '.ends':
                    depth -= 1
        references = {c['reference']['devices'][0]['device']: c['reference'] for c in self.baselines}
        if release.includes('devices/ind_spiral.json'):
            references['ind_spiral'] = dict(schema_version=2, circuit='TOP', expected_nets=[['P'], ['Q']], devices=[
                dict(name='coil', device='ind_spiral', terminals={'A': 'P', 'B': 'Q'}, parameters=DEFAULT)])
            self.assertEqual(self.render(references['ind_spiral']), REFERENCE)

        def check(lines):
            seen = set()
            for line in lines:
                words = line.split(); kind = words[1]
                self.assertIn(kind, self.contracts)
                contract = self.contracts[kind]
                split = words.index('params:')
                self.assertEqual(words[2:split], contract['terminals'])
                keys = [value.split('=')[0] for value in words[split+1:]]
                self.assertEqual(set(keys), set(contract['parameters']))
                self.assertEqual(len(keys), len(set(keys)))
                # Exercise the parser, rather than only checking helper metadata.
                ref = references[kind]
                text = self.render(ref)
                for key in keys:
                    self.assertRegex(text, r'\b'+re.escape(key)+'=')
                self.assertEqual(n.parse(text, ref['circuit'])[0], ref)
                seen.add(kind)
            self.assertEqual(seen, set(self.contracts))
        check(lines)
        for before, after in (('A B', 'B A'), ('W=-1', 'width=-1'), ('DOUT=-1', 'diameter=-1')):
            if before == 'DOUT=-1' and not release.includes('devices/ind_spiral.json'):
                continue
            mutated = [line.replace(before, after, 1) for line in lines]
            self.assertNotEqual(mutated, lines)
            with self.assertRaises(AssertionError): check(mutated)

    def test_passive_refusals_before_application(self):
        base = '.subckt TOP A B\nXR0 A B res_poly W=1000 L=1000\n.ends\n'
        mom = '.subckt TOP A B\nXC0 A B cap_mom bottom=1 top=3 fingers=8 L=1000\n.ends\n'
        cases = [(base.replace('res_poly', 'var_nmos'), 'MISSING_PARAMETER'),
                 (base.replace('res_poly', 'unknown'), 'NOT_SUPPORTED_ELEMENT_OR_HIERARCHY'),
                 (base.replace('XR0 A B', 'XR0 A'), 'WRONG_NODE_COUNT'),
                 (base.replace('XR0 A B', 'XR0 A B A'), 'WRONG_NODE_COUNT'),
                 (base.replace('XR0', 'X'), 'MISSING_INSTANCE_NAME'),
                 (base.replace(' W=1000', ''), 'MISSING_PARAMETER'),
                 (base.replace(' L=1000', ''), 'MISSING_PARAMETER'),
                 (base.replace('W=1000', 'W=1000 w=1000'), 'DUPLICATE_PARAMETER'),
                 (base.replace('W=1000', 'W=1000 q=1'), 'UNSUPPORTED_PARAMETER'),
                 (base.replace('W=1000', 'W=1000 M=1'), 'UNSUPPORTED_PARAMETER'),
                 (base.replace('W=1000', 'W=1000 m=2'), 'UNSUPPORTED_PARAMETER'),
                 (base.replace('.ends', base.splitlines()[1]+'\n.ends'), 'DUPLICATE_INSTANCE')]
        for value in ('1u', "'1000'", "'500*2'", '1e3', 'NaN', '1.0foo', '1'*201):
            cases.append((base.replace('W=1000', 'W='+value), 'MALFORMED'))
        for key in ('bottom', 'top', 'fingers'):
            import re
            cases.append((re.sub(key+r'=\d+', key+'=1.5', mom), 'NOT_INTEGER: '+key))
        for key, value in (('bottom', '5'), ('bottom', 'metal1'), ('top', '1')):
            import re
            cases.append((re.sub(key+r'=\d+', key+'='+value, mom),
                          'MALFORMED' if value == 'metal1' else 'UNSUPPORTED_MOM_STACK'))
        for kind in ('res_poly', 'dio_np', 'dio_pn'):
            text = base.replace('res_poly', kind)
            for key in ('W', 'L'):
                for value, cause in (('1000.01', 'NOT_DBU'), ('1001', 'OFF_GRID'), ('0', 'OUT_OF_RANGE'), ('200002.5', 'OUT_OF_RANGE')):
                    cases.append((text.replace(key+'=1000', key+'='+value), cause))
        for value, cause in (('1000.01', 'NOT_DBU'), ('1001', 'OFF_GRID'), ('0', 'OUT_OF_RANGE'), ('50002.5', 'OUT_OF_RANGE')):
            cases.append((mom.replace('L=1000', 'L='+value), cause))
        for key in ('bottom', 'top', 'fingers', 'L'):
            import re
            cases.append((re.sub(' '+key+r'=\d+', '', mom), 'MISSING_PARAMETER'))
        cases += [(base.replace('XR0', primitive+'0'), 'NOT_SUPPORTED_ELEMENT') for primitive in ('R', 'C', 'D')]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'input.spice'; source.write_text(base)
            report = Path(directory)/'report'
            args = ['--layout', 'unused', '--netlist', str(source), '--cell', 'TOP', '--report', str(report)]
            with patch.object(cli, 'run', return_value=0) as run, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(args), 0); run.assert_called_once()
                for text, cause in cases:
                    with self.subTest(text=text, cause=cause):
                        run.reset_mock(); errors.seek(0); errors.truncate(); source.write_text(text)
                        self.assertEqual(cli.main(args), 2)
                        self.assertIn(cause, errors.getvalue())
                        run.assert_not_called()
                        self.assertFalse(report.exists())

    def test_case_insensitive_parameters_and_connections(self):
        text = '.SUBCKT TOP A B\nxr0 a b RES_POLY w=1000 l=1000\n.ENDS top'
        actual = n.parse(text, 'top')[0]
        self.assertEqual(actual['devices'][0]['terminals'], dict(A='A', B='B'))
        self.assertEqual(actual['devices'][0]['parameters'], dict(W=1000, L=1000))
        actual = n.parse(text.replace('xr0', 'X1'), 'top')[0]
        self.assertEqual(actual['devices'][0]['name'], 'X1')

    def test_native_registration(self):
        from checks.lvs.netlist.passive_cases import registered_cases
        rows = registered_cases()
        self.assertEqual(len(rows), 18)
        self.assertEqual([r[3] for r in rows], [0,1,1,2]+[0]*5+[1]*5+[2]*4)
        for name, case, text, expected, cause in rows:
            with self.subTest(name=name):
                if expected == 2:
                    with self.assertRaisesRegex(ValueError, cause): n.parse(text, case['name'])
                else:
                    actual = n.parse(text, case['name'])[0]
                    if name in ('res', 'dio_np', 'dio_pn', 'mom', 'var_model'):
                        self.assertEqual(actual, case['reference'])
                    else:
                        self.assertNotEqual(actual, case['reference'])
        parsed = {name: n.parse(text, case['name'])[0] for name, case, text, expected, cause in rows if expected != 2}
        canon = self.ns['canonical_parameters']
        self.assertEqual(canon(parsed['res_length']['devices'][0])['L']-canon(parsed['res']['devices'][0])['L'], self.ns['MOS_SPEC']['grid_dbu'])
        self.assertEqual(canon(parsed['mom_fingers']['devices'][0])['fingers']-canon(parsed['mom']['devices'][0])['fingers'], 1)
        self.assertEqual(len(parsed['res_extra']['devices']), 2)


class HierarchicalNetlist(unittest.TestCase):
    LEAF = '.subckt LEAF D G S B\nM0 D G N B nfet_core W=1u L=1u\nM1 N G S B nfet_core W=1u L=1u\n.ends LEAF\n'
    TOP = '.subckt TOP A B C D\nX0 A B C D LEAF\nX1 C B A D LEAF\n.ends TOP\n'

    def test_nested_repeated_cells_and_scoped_nodes(self):
        spec, ignored = n.parse_hierarchical(self.TOP+self.LEAF, 'top')
        self.assertEqual(ignored, [])
        self.assertEqual(len(spec['devices']), 4)
        self.assertEqual(len({d['name'] for d in spec['devices']}), 4)
        a, b, c, d = spec['devices']
        self.assertEqual(a['terminals']['S'], b['terminals']['D'])
        self.assertNotEqual(a['terminals']['S'], c['terminals']['S'])
        self.assertEqual(a['terminals']['D'], d['terminals']['S'])
        wrapped = '.subckt WRAP A B C D\nXW A B C D TOP\n.ends\n'
        nested, _ = n.parse_hierarchical(wrapped+self.TOP+self.LEAF, 'WRAP')
        self.assertEqual(len(nested['devices']), 4)
        self.assertIn(n.hierarchy_name(('xw','x0'), 'n'), [g[0] for g in nested['expected_nets']])
        self.assertNotEqual(n.hierarchy_name(('a_b',), 'c'), n.hierarchy_name(('a','b'), 'c'))

    def test_wrapped_inv_preserves_original_top_ports(self):
        flat = '.subckt INV A Y VDD VSS\nM0 Y A VSS VSS nfet_core W=1u L=1u\nM1 Y A VDD VDD pfet_core W=1u L=1u\n.ends INV\n'
        wrapped = '.subckt TOP A Y VDD VSS\nX0 A Y VDD VSS INV\n.ends TOP\n'+flat
        expected = n.parse(flat,'INV')[0]['expected_nets']
        actual = n.parse_hierarchical(wrapped,'TOP')[0]
        self.assertEqual(expected,[['A'],['Y'],['VDD'],['VSS']])
        self.assertEqual(actual['expected_nets'],expected)
        self.assertEqual(actual['devices'][0]['terminals'],dict(D='Y',G='A',S='VSS',B='VSS'))

    def test_top_port_scoped_name_collision_rejected(self):
        # Reject the reserved pattern even if that label is not generated,
        # and reject an actual generated device name outside that pattern.
        for port in ('H61','hdead_beef',n.hierarchy_name(('x0',),'N'),
                     'M'+n.hierarchy_name(('x0',),'M0')):
            text = self.TOP.replace('TOP A ','TOP '+port+' ',1)+self.LEAF
            with self.subTest(port=port), self.assertRaisesRegex(ValueError,'TOP_PORT_SCOPED_NAME_COLLISION'):
                n.parse_hierarchical(text,'TOP')

    def test_hierarchy_negatives(self):
        base = self.TOP+self.LEAF
        cases = [(base.replace('D LEAF', 'D ABSENT', 1), 'MISSING_SUBCKT'),
                 (base.replace('A B C D LEAF', 'A B C LEAF', 1), 'WRONG_NODE_COUNT'),
                 (base.replace('A B C D LEAF', 'A B C D TOP', 1), 'RECURSIVE'),
                 (base+self.LEAF, 'DUPLICATE_SUBCKT'),
                 (base.replace('D LEAF', 'D LEAF M=2', 1), 'UNSUPPORTED_PARAMETER'),
                 (base.replace('W=1u', 'W=0'), 'OUT_OF_RANGE'),
                 (base.replace('X1', 'x0'), 'DUPLICATE_INSTANCE'),
                 (base.replace('.ends TOP', '.ends OTHER'), 'INVALID_ENDS'),
                 (base.replace('M0 D', 'RES0 D'), 'NOT_SUPPORTED')]
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                n.parse_hierarchical(text, 'TOP')
        passive = '.subckt P A B\nXR A B res_poly W=1000 L=1000\n.ends\n'
        spec, ignored = n.parse_hierarchical('.include private\n.subckt TOP A B\nX0 A B P\n.ends\n'+passive, 'TOP')
        self.assertEqual(spec['devices'][0]['device'], 'res_poly')
        self.assertEqual(ignored, ['.include private'])


    def test_structural_builder_and_negatives(self):
        from generators.klayout.cdl_builder import build
        leaf = '.subckt INV A Y VDD VSS\nM0 Y A VSS VSS nfet_core W=1u L=1u\nM1 Y A VDD VDD pfet_core W=1u L=1u\n.ends\n'
        verilog = 'module TOP(a,y); input a; output [1:0] y; wire n; assign n=a; INV u0(.A(n),.Y(y[0])); INV u1(.Y(y[1]),.A(y[0])); endmodule'
        # Public labels must satisfy the unchanged flat-reference schema;
        # preserving them now refuses bracketed ports instead of renaming them.
        with self.assertRaisesRegex(ValueError, 'Invalid or duplicate reference label'):
            build(verilog, [leaf], 'TOP')
        verilog = verilog.replace('module TOP(a,y); input a; output [1:0] y;',
                                  'module TOP(a,b,c); input a; output b,c; wire [1:0] y; assign y[0]=b; assign y[1]=c;')
        cdl = build(verilog, [leaf], 'TOP')
        self.assertIn('Xu0 a b VDD VSS INV', cdl)
        self.assertIn('Xu1 b c VDD VSS INV', cdl)
        self.assertEqual(len(n.parse_hierarchical(cdl, 'TOP')[0]['devices']), 4)
        cases = [(verilog.replace('INV u0', 'ABSENT u0'), 'MISSING_CELL_CDL'),
                 (verilog.replace('.A(n),', ''), 'CELL_PIN_COUNT'),
                 (verilog.replace('.A(n)', '.A(n),.A(a)'), 'DUPLICATE_CELL_PIN'),
                 (verilog.replace('assign n=a;', 'assign n=n;'), 'ALIAS_CYCLE'),
                 (verilog.replace('assign n=a;', 'assign n=missing;'), 'UNDECLARED_NET'),
                 (verilog.replace('wire n;', 'wire n; reg r;'), 'UNSUPPORTED_VERILOG'),
                 (verilog.replace('u1', 'u0'), 'DUPLICATE_INSTANCE'),
                 (verilog.replace('.A(n)', '.A(1\'b0)'), 'INVALID_OR_DUPLICATE_CELL_PIN')]
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error): build(text, [leaf], 'TOP')
        with self.assertRaisesRegex(ValueError, 'DUPLICATE_SUBCKT'): build(verilog, [leaf,leaf], 'TOP')




