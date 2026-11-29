# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Device extraction schema, derived generation, oracle and unchanged CLI controls."""
import contextlib
import copy
from decimal import Decimal
from fractions import Fraction
from functools import cache
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from generators.klayout import lvs, release
from generators.pcells import mos
from checks.lvs.devices import fixtures, oracle
from tools import zpdk45_lvs as cli


def reference():
    return dict(schema_version=2,circuit='TOP',expected_nets=[[x] for x in ('D','G','S','B')],
                devices=[dict(name='N1',device='nfet_core',terminals=dict(D='D',G='G',S='S',B='B'),
                              parameters=dict(W=92.5,L=52.5,NF=2,M=1)),
                         dict(name='P1',device='pfet_core',terminals=dict(D='D',G='G',S='S',B='B'),
                              parameters=dict(W=1000,L=1000,NF=1))])


def rejected():
    rows=[]
    def add(cause,edit):
        spec=reference();edit(spec);rows.append((cause,json.dumps(spec)))
    def param(key,value):
        return lambda s:s['devices'][0]['parameters'].__setitem__(key,value)
    add('UNKNOWN_DEVICE',lambda s:s['devices'][0].__setitem__('device','other'))
    add('UNKNOWN_OR_MISSING_TERMINAL',lambda s:s['devices'][0]['terminals'].__setitem__('X','D'))
    add('MISSING_PARAMETER',lambda s:s['devices'][0]['parameters'].pop('W'))
    add('UNKNOWN_PARAMETER',param('AD',1))
    add('OUT_OF_RANGE',param('W',20002.5))
    add('OFF_GRID',param('L',51))
    add('OUT_OF_RANGE',param('NF',0))
    add('NOT_INTEGER',param('NF',1.5))
    add('OUT_OF_RANGE: M',param('M',101))
    add('DUPLICATE_OR_INVALID_DEVICE_NAME',lambda s:s['devices'][1].__setitem__('name','N1'))
    add('TERMINAL_LABEL_NOT_IN_PARTITION',lambda s:s['devices'][0]['terminals'].__setitem__('B','ABSENT'))
    for value in (True,float('nan'),'92.5',None,float('inf')):
        add('NON_NUMERIC',param('W',value))
    add('NOT_DBU',param('W',92.25))
    add('OFF_GRID',param('W',90.5))
    add('OUT_OF_RANGE',param('W',87.5))
    precise=json.dumps(reference()).replace('92.5','92.50000000000000001')
    rows.append(('NOT_DBU',precise))
    duplicate=json.dumps(reference()).replace('"W": 92.5','"W": 92.5, "W": 92.5')
    rows.append(('Duplicate reference key',duplicate))
    return rows


class ExactReference(unittest.TestCase):
    def setUp(self):
        self.namespace={'__name__':'schema_test'}
        exec(compile(lvs.REFERENCE_HELPER.replace('__EXPECTED_TOOLS__','{}'),'reference_helper','exec'),self.namespace)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'ref.json'

    def load(self,text):
        self.path.write_text(text);return self.namespace['load_reference'](self.path)

    def test_valid_two_devices_lossless_roundtrip(self):
        spec=self.load(json.dumps(reference()))
        self.assertIsInstance(spec['devices'][0]['parameters']['W'],Decimal)
        canonical=self.namespace['canonical_parameters'](spec['devices'][0])
        self.assertEqual(canonical,dict(W=185,L=105,NF=2,M=1))
        for key,expected in [('W','92.5'),('L','52.5')]:
            self.assertEqual(self.namespace['exact_nm'](canonical[key]),expected)
            self.assertEqual(Fraction(spec['devices'][0]['parameters'][key]),Fraction(expected))
        self.assertEqual(self.namespace['canonical_parameters'](spec['devices'][1])['M'],1)

    def test_named_refusal_controls(self):
        for cause,text in rejected():
            with self.subTest(cause=cause,text=text),self.assertRaisesRegex(ValueError,cause):
                self.load(text)

    def test_multiplier_range_and_parallel_reference(self):
        for m in (1,2,100):
            spec=reference();spec['devices'][0]['parameters']['M']=m
            self.assertEqual(self.namespace['canonical_parameters'](self.load(json.dumps(spec))['devices'][0])['M'],m)
        for m,cause in ((0,'OUT_OF_RANGE: M'),(101,'OUT_OF_RANGE: M'),(2.5,'NOT_INTEGER: M')):
            spec=reference();spec['devices'][0]['parameters']['M']=m
            with self.subTest(m=m),self.assertRaisesRegex(ValueError,cause):self.load(json.dumps(spec))
        spec=reference();spec['devices']=spec['devices'][:1];spec['devices'][0]['parameters']['W']=95;spec['devices'][0]['parameters']['L']=55
        first=spec['devices'][0];first['parameters']['M']=2
        second=copy.deepcopy(first);second['name']='N2';second['parameters']['M']=3
        second['terminals']['D'],second['terminals']['S']=second['terminals']['S'],second['terminals']['D']
        spec['devices'].append(second)
        spec['expected_nets'][0].append('DALIAS');second['terminals']['S']='DALIAS'
        self.load(json.dumps(spec))
        combined=self.namespace['combined_reference_devices'](spec)
        self.assertEqual(len(combined),1);self.assertEqual(combined[0][1]['M'],5)
        self.assertEqual(first['parameters']['M'],2)  # No reference mutation.
        for terminal in ('G','B','D'):
            changed=copy.deepcopy(spec);changed['expected_nets'].append(['OTHER']);changed['devices'][1]['terminals'][terminal]='OTHER'
            self.assertEqual(len(self.namespace['combined_reference_devices'](changed)),2)
        for parameter in ('W','L','NF'):
            changed=copy.deepcopy(spec);changed['devices'][1]['parameters'][parameter]+=5
            self.assertEqual(len(self.namespace['combined_reference_devices'](changed)),2)
        second['parameters']['M']=100
        with self.assertRaisesRegex(ValueError,'OUT_OF_RANGE: M'):self.load(json.dumps(spec))

    def test_multiplier_refused_before_application_without_report(self):
        for m,cause in ((0,'OUT_OF_RANGE: M'),(101,'OUT_OF_RANGE: M'),(2.5,'NOT_INTEGER: M')):
            spec=reference();spec['devices'][0]['parameters']['M']=m
            self.path.write_text(json.dumps(spec));report=Path(self.temp.name)/'absent-report'
            layout=Path(self.temp.name)/'layout.gds';layout.write_text('spy layout')
            application=Path(self.temp.name)/'application';application.write_text('spy app')
            with patch.object(cli,'invoke') as app,contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(['--layout',str(layout),'--reference',str(self.path),'--report',str(report),'--klayout',str(application)]),2)
                app.assert_not_called();self.assertFalse(report.exists());self.assertIn(cause,errors.getvalue())

    def test_schema1_unchanged(self):
        spec=dict(schema_version=1,circuit='TOP',expected_nets=[['A','B']])
        self.assertEqual(self.load(json.dumps(spec)),spec)
        self.assertNotIn('devices',self.load(json.dumps(spec)))
        self.assertIn('mos_expected == mos_actual',lvs.render_api(lvs.load_tech()))

    def test_reference_helper_is_standalone(self):
        import re
        self.assertEqual(set(re.findall(r'__[A-Z_]+__',lvs.REFERENCE_HELPER)),{'__EXPECTED_TOOLS__'})
        self.assertNotIn('generators.',lvs.REFERENCE_HELPER)
        self.assertNotIn('import klayout',lvs.REFERENCE_HELPER.split('def main():')[0])
        with tempfile.TemporaryDirectory() as temp:
            deck=lvs.generate(temp)
            self.assertEqual(deck.with_name('zpdk45_reference.py').read_text(),
                             lvs.REFERENCE_HELPER.replace('__EXPECTED_TOOLS__',repr(self._identity())))

    def _identity(self):
        tools=__import__('generators.klayout.manifest', fromlist=['validate_manifest']).validate_manifest()['tools']
        return dict(python=tools['python'],klayout_version=tools['klayout']['version'],wheel=tools['klayout']['wheel'])

    def test_all_references_refused_before_cli_application(self):
        app=Path(self.temp.name)/'application';app.write_text('spy only')
        layout=Path(self.temp.name)/'layout.gds';layout.write_text('spy only')
        report=Path(self.temp.name)/'report'
        def invoke(command,*args):
            if '-v' in command:
                return subprocess.CompletedProcess(command,0,'KLayout 0.30.7\n','')
            report.write_text('fresh report')
            return subprocess.CompletedProcess(command,0,'ZPDK45_LVS_COMPARE MATCH\nZPDK45_LVS_PORTS COMPLETE\nZPDK45_LVS_MATCH\n','')
        args=['--layout',str(layout),'--reference',str(self.path),'--report',str(report),'--klayout',str(app)]
        self.path.write_text(json.dumps(reference()))
        with patch.object(cli,'invoke',side_effect=invoke) as spy,patch.object(cli,'prepare_reference',side_effect=lambda h,s,d,t,*,timeout=None:d.write_text('spy native')),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            for m in (1,2,100):
                spec=reference();spec['devices'][0]['parameters']['M']=m
                self.path.write_text(json.dumps(spec));spy.reset_mock()
                self.assertEqual(cli.main(args),0)
                self.assertEqual(spy.call_count,2)
                self.assertTrue(report.is_file())
            for cause,text in rejected():
                spy.reset_mock();self.path.write_text(text)
                with self.subTest(cause=cause,text=text):
                    self.assertEqual(cli.main(args),2)
                    spy.assert_not_called()


class MOSGeneration(unittest.TestCase):
    def test_tech_and_contract_mutations(self):
        doc=lvs.load_tech(); original=lvs.render_api(doc)
        self.assertEqual(lvs.mos_specification(doc)['grid_dbu'],5)
        for edit,expect in [('vtg','marker'),('sd_active','sd_active'),('tap','implant')]:
            changed=copy.deepcopy(doc)
            if edit=='vtg':
                next(v for v in changed['layers.json']['layers'] if v['name']=='vtg')['name']='vtg_new'
            elif edit=='sd_active':
                changed['layers.json']['derived']=[v for v in changed['layers.json']['derived'] if v['name']!='sd_active']
            else:
                next(v for v in changed['layers.json']['derived'] if v['name']=='ntap')['expression']='active AND nwell'
            with self.subTest(edit=edit),self.assertRaisesRegex(ValueError,expect):
                lvs.render_api(changed)
        changed=copy.deepcopy(doc);changed['devices']['nfet_core']['parameters']['W']['max']=20002.5
        self.assertEqual(lvs.mos_specification(changed)['devices']['nfet_core']['parameters']['W']['max'],40005)
        self.assertNotEqual(lvs.render_api(changed),original)
        del changed['devices']['nfet_core']['parameters']['NF']
        with self.assertRaisesRegex(ValueError,'contract'):
            lvs.render_api(changed)
        changed=copy.deepcopy(doc);changed['layers.json']['database_unit_nm']['value']=0.25
        self.assertEqual(lvs.mos_specification(changed)['grid_dbu'],10)
        self.assertNotEqual(lvs.render_api(changed),original)
        changed=copy.deepcopy(doc)
        next(r for r in changed['rules.json']['rules'] if r['id']=='GRID.1')['value']=5000
        self.assertEqual(lvs.mos_specification(changed)['grid_dbu'],10)
        self.assertNotEqual(lvs.render_api(changed),original)

    def test_class_parameters_and_multiplier_fixture_matrix(self):
        specs=lvs.device_specification(lvs.load_tech())['devices']
        for kind in ('nfet_core','pfet_core'):
            self.assertEqual(specs[kind]['class_parameters'],['W','L','NF','M'])
        for kind in ('res_poly','dio_np','dio_pn'):
            self.assertEqual(specs[kind]['class_parameters'],['W','L'])
        self.assertEqual(specs['cap_mom']['class_parameters'],['bottom','top','fingers','L'])
        from checks.lvs.mult import fixtures as mult
        rows=mult.samples();self.assertEqual(len(rows),46)
        for row in rows:
            self.assertEqual(mos(row['device'],**row['parameters']),mos(row['device'],**dict(row['parameters'],M=1)))
        row=rows[0];case=mult.fixture(row)
        self.assertEqual(len(case['labels']),4)
        self.assertEqual(len({label[1] for label in case['labels']}),4)
        self.assertEqual(case['reference']['devices'][0]['parameters']['M'],2)
        self.assertNotEqual(mult.fixture(row,wrong_d=True)['shapes'],case['shapes'])

    def test_geometry_extraction_contract(self):
        api=lvs.render_api(lvs.load_tech())
        for text in ('mos_gate = poly & mos_raw_active','active = mos_raw_active - mos_gate',
                     'zpdk45_mos_extract(owner, extracted','Rational(layout.dbu.to_s)',
                     'AMBIGUOUS_GATE_DIMENSIONS','NONRECTANGULAR_GATE','OUT_OF_RANGE_NF',
                     'mos_expected == mos_actual','MOS_EXTRACTED','owner.compare(comparer) && mos_equal'):
            self.assertIn(text,api)
        self.assertNotIn('.round',api)
        self.assertNotIn('DeviceExtractorMOS',api)
        self.assertNotIn('extracted.each_device',api)
        self.assertIn('mos_actual = zpdk45_mos_extract',api)
        self.assertIn('CONNECTIVITY ONLY',lvs.render(lvs.load_tech()))
        self.assertEqual(api.rstrip().splitlines()[-1],'$stdout.flush')


class IndependentOracle(unittest.TestCase):
    def test_all_preregistered_range_samples(self):
        samples=fixtures.samples()
        self.assertEqual(len(samples),90)
        self.assertEqual([sum(s['category']==k for s in samples) for k in ('corner','grid','random')],[16,54,20])
        self.assertTrue(any(s['half_nm'] for s in samples))
        for sample in samples:
            with self.subTest(sample=sample['id']):
                geometry=mos(sample['device'],**sample['parameters'])
                self.assertEqual(oracle.drawn_parameters(geometry.rectangles),sample['canonical'])
        self.assertEqual(oracle.drawn_parameters(mos('nfet_core',W=92.5,L=52.5,NF=1,M=1).rectangles),dict(W_dbu=185,L_dbu=105,NF=1))

    def test_oracle_detects_real_geometry_parameter_change(self):
        a=oracle.drawn_parameters(mos('nfet_core',W=1000,L=1000,NF=2,M=1).rectangles)
        b=oracle.drawn_parameters(mos('nfet_core',W=1002.5,L=1000,NF=2,M=1).rectangles)
        self.assertEqual(b['W_dbu']-a['W_dbu'],5)
        self.assertNotEqual(a,b)

    def test_fixture_matrix_is_constructible_without_native_import(self):
        # The fixture translates the same via stacks and body taps throughout.
        # Each call site still receives the rectangles from the real generator.
        self.enterContext(patch.object(fixtures, 'via_stack', cache(fixtures.via_stack)))
        self.enterContext(patch.object(fixtures, 'tap', cache(fixtures.tap)))
        cases=fixtures.fault_cases()
        oxide = release.includes('devices/thkox')
        self.assertEqual(len(cases),28 + oxide)
        self.assertEqual(sum(c['expected']=='recognition' for c in cases),12 + oxide)
        for row in cases:
            self.assertTrue(row['baseline']['shapes']);self.assertTrue(row['fault']['shapes'])
            self.assertEqual(row['fault']['name'],row['fault']['reference']['circuit'])
        split=next(c for c in cases if c['id']=='N-NF-SPLIT')
        self.assertEqual(len(split['fault']['raw']),2)
        self.assertEqual(len(split['fault']['reference']['devices']),1)
        for kind in ('nfet_core','pfet_core'):
            cases=fixtures.positive_cases(kind)
            self.assertEqual(len(cases),6)
            self.assertEqual([len(c['samples']) for c in cases],[30,15,1,1,1,1])




class F1ReferenceRegistration(unittest.TestCase):
    """Schema-2 class transport must register the receiving API netlist first."""
    registration = ('reference_classes = {}\n'
                    'mos_spec.each do |kind, spec|\n'
                    '  zpdk45_mos_class(reference, kind, reference_classes, spec)\n'
                    'end\n')

    def check_registration(self, api):
        parse = api.index('reference.from_s(reference_native)')
        create = api.index('reference = RBA::Netlist.new', api.index('def zpdk45_mos_class'))
        self.assertLess(api.index('def zpdk45_mos_class'), create)
        self.assertLess(api.index('\nmos_spec = '), create)
        self.assertIn(self.registration, api[create:parse])
        for kind in lvs.load_tech()['devices']:
            self.assertIn('"'+kind+'" => ', api[api.index('\nmos_spec = '):create])

    def test_receiver_registers_all_contract_classes_before_parsing(self):
        api = lvs.render_api(lvs.load_tech())
        self.check_registration(api)
        self.assertEqual(api.count('\nmos_spec = '), 1)
        self.assertIn('zpdk45_mos_class(owner.netlist, group[:kind], classes, specs.fetch(group[:kind]))', api)

    def test_missing_or_late_registration_is_detected(self):
        api = lvs.render_api(lvs.load_tech())
        removed = api.replace(self.registration, '')
        moved = removed.replace('reference.from_s(reference_native)\n',
                                'reference.from_s(reference_native)\n'+self.registration)
        for mutation in (removed, moved):
            with self.subTest(mutation='removed' if mutation is removed else 'late'), self.assertRaises(AssertionError):
                self.check_registration(mutation)

    def test_helper_and_ruby_class_interfaces_share_mos_spec(self):
        from types import SimpleNamespace
        # Reordering contract fields changes terminal IDs. Both builders must
        # use the declared interface and resolve S/D by name, never fixed IDs.
        doc = lvs.load_tech()
        for contract in doc['devices'].values():
            contract['terminals'] = list(reversed(contract['terminals']))
            contract['parameters'] = dict(reversed(list(contract['parameters'].items())))
        namespace = {'__name__':'f1_helper_test'}
        exec(compile(lvs.reference_helper(doc).replace('__EXPECTED_TOOLS__','{}'), 'f1_helper', 'exec'), namespace)
        events = []
        class DeviceClass:
            def __init__(self): self.terminals=[]; self.parameters=[]; self.equivalences=[]
            def add_terminal(self, definition): self.terminals.append(definition.name)
            def terminal_id(self, name): return self.terminals.index(name)
            def equivalent_terminal_id(self, original, equivalent):
                self.equivalences.append((self.terminals[original],self.terminals[equivalent]))
            def add_parameter(self, definition): self.parameters.append(definition.name)
        class Netlist:
            def __init__(self): self.classes=[]; self.circuits=[]
            def add(self, value):
                if isinstance(value, DeviceClass):
                    self.classes.append(value);events.append(('register',value.name))
                else: self.circuits.append(value)
        class Circuit:
            def __init__(self): self.nets=[]
            def create_net(self,name):
                net=SimpleNamespace(name=name);self.nets.append(net);return net
            def each_net(self): return iter(self.nets)
            def create_pin(self,label): return label
            def connect_pin(self,pin,net): pass
            def create_device(self,cls,name):
                self_outer.assertIn(('register',cls.name),events)
                events.append(('device',cls.name))
                return SimpleNamespace(set_parameter=lambda key,value:None,
                                       connect_terminal=lambda terminal,net:None)
        self_outer=self
        db=SimpleNamespace(Netlist=Netlist,Circuit=Circuit,DeviceClass=DeviceClass,
                           DeviceTerminalDefinition=lambda name:SimpleNamespace(name=name),
                           DeviceParameterDefinition=lambda name:SimpleNamespace(name=name))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'reference.json'
            path.write_text(json.dumps(reference()))
            spec=namespace['load_reference'](path)
        result=namespace['build_reference'](spec,db)
        self.assertEqual({c.name for c in result.classes},set(doc['devices']))
        for cls in result.classes:
            contract=doc['devices'][cls.name]
            self.assertEqual(cls.terminals,[t['name'] for t in contract['terminals']])
            self.assertEqual(cls.parameters,list(contract['parameters']))
            self.assertEqual(cls.equivalences,[('S','D')])
        api=lvs.render_api(doc)
        self.check_registration(api)
        builder=api[api.index('def zpdk45_mos_class'):api.index('def zpdk45_net_name')]
        for field in ('terminals','class_parameters','terminal_equivalence'):
            self.assertIn('spec.fetch("'+field+'")',builder)
        self.assertIn('cls.terminal_id(original), cls.terminal_id(equivalent)',builder)
        self.assertIn('netlist.add(cls)',builder)


# Additional passive-device cases.
def resistor_reference():
    return dict(schema_version=2,circuit='RES_TOP',expected_nets=[['A'],['B']],
                devices=[dict(name='RES1',device='res_poly',terminals=dict(A='A',B='B'),
                              parameters=dict(W=102.5,L=502.5))])


def resistor_rejected():
    rows=[]
    for cause,parameter,value in [('OUT_OF_RANGE','W',5002.5),('OFF_GRID','L',500.5),
                                  ('NOT_DBU','W',100.25),('NON_NUMERIC','W',True),
                                  ('UNKNOWN_PARAMETER','R',1),('UNKNOWN_PARAMETER','squares',5)]:
        spec=resistor_reference();spec['devices'][0]['parameters'][parameter]=value
        rows.append((cause,json.dumps(spec)))
    spec=resistor_reference();del spec['devices'][0]['parameters']['L']
    rows.append(('MISSING_PARAMETER',json.dumps(spec)))
    spec=resistor_reference();spec['devices'][0]['terminals']['SUB']='A'
    rows.append(('UNKNOWN_OR_MISSING_TERMINAL',json.dumps(spec)))
    rows.append(('NOT_DBU',json.dumps(resistor_reference()).replace('102.5','102.50000000000000000000000001')))
    return rows


class ResistorReference(unittest.TestCase):
    def setUp(self):
        self.namespace={'__name__':'resistor_reference_test'}
        exec(compile(lvs.REFERENCE_HELPER.replace('__EXPECTED_TOOLS__','{}'),'res_reference','exec'),self.namespace)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'reference.json'

    def test_exact_decimal_lengths_and_refusal_order(self):
        self.path.write_text(json.dumps(resistor_reference()))
        spec=self.namespace['load_reference'](self.path)
        params=self.namespace['canonical_parameters'](spec['devices'][0])
        self.assertEqual(params,dict(W=205,L=1005))
        self.assertEqual(self.namespace['exact_nm'](params['W']),'102.5')
        self.assertEqual(self.namespace['exact_nm'](params['L']),'502.5')
        for cause,text in resistor_rejected():
            self.path.write_text(text)
            with self.subTest(cause=cause,text=text),self.assertRaisesRegex(ValueError,cause):
                self.namespace['load_reference'](self.path)
        for text,cause in [('100.25','NOT_DBU'),('100.5','OFF_GRID'),('97.5','OUT_OF_RANGE')]:
            self.path.write_text(json.dumps(resistor_reference()).replace('102.5',text))
            with self.assertRaisesRegex(ValueError,cause):self.namespace['load_reference'](self.path)

    def test_unchanged_cli_preflights_every_resistor_refusal(self):
        app=Path(self.temp.name)/'application';app.write_text('spy')
        layout=Path(self.temp.name)/'layout.gds';layout.write_text('spy')
        report=Path(self.temp.name)/'report'
        def invoke(command,*args):
            if '-v' in command:return subprocess.CompletedProcess(command,0,'KLayout 0.30.7\n','')
            report.write_text('fresh spy report')
            return subprocess.CompletedProcess(command,0,'ZPDK45_LVS_COMPARE MATCH\nZPDK45_LVS_PORTS COMPLETE\nZPDK45_LVS_MATCH\n','')
        args=['--layout',str(layout),'--reference',str(self.path),'--report',str(report),'--klayout',str(app)]
        with patch.object(cli,'invoke',side_effect=invoke) as spy,patch.object(cli,'prepare_reference',side_effect=lambda h,s,d,t,*,timeout=None:d.write_text('spy native')),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            self.path.write_text(json.dumps(resistor_reference()))
            self.assertEqual(cli.main(args),0);self.assertEqual(spy.call_count,2)
            for cause,text in resistor_rejected():
                spy.reset_mock();self.path.write_text(text)
                with self.subTest(cause=cause):self.assertEqual(cli.main(args),2);spy.assert_not_called()

    def test_resistor_interface_is_generic_symmetric_and_registered_first(self):
        api=lvs.render_api(lvs.load_tech())
        specification=self.namespace['MOS_SPEC']['devices']['res_poly']
        self.assertEqual(specification['terminals'],['A','B'])
        self.assertEqual(specification['class_parameters'],['W','L'])
        self.assertEqual(specification['terminal_equivalence'],[['A','B']])
        self.assertNotIn('R',specification['parameters']);self.assertNotIn('M',specification['parameters'])
        F1ReferenceRegistration().check_registration(api)
        self.assertIn('"res_poly" => ',api[api.index('\nmos_spec = '):api.index('reference = RBA::Netlist.new',api.index('\nmos_spec = '))])
        self.assertNotIn('DeviceClassResistor',api)
        self.assertEqual(set(__import__('re').findall(r'__[A-Z_]+__',lvs.REFERENCE_HELPER)),{'__EXPECTED_TOOLS__'})


class ResistorGeneration(unittest.TestCase):
    def test_resolved_contract_and_mutations(self):
        doc=lvs.load_tech();original=lvs.render_api(doc)
        bounds=lvs.device_specification(doc)['devices']['res_poly']['parameters']
        self.assertEqual(bounds,dict(W=dict(min=200,max=10000,grid=5),L=dict(min=1000,max=400000,grid=5)))
        changed=copy.deepcopy(doc);changed['res_poly']['parameters']['W']['max']=5002.5
        self.assertEqual(lvs.device_specification(changed)['devices']['res_poly']['parameters']['W']['max'],10005)
        self.assertNotEqual(lvs.render_api(changed),original)
        changed=copy.deepcopy(doc);changed['layers.json']['layers']=[r for r in changed['layers.json']['layers'] if r['name']!='polyres']
        with self.assertRaisesRegex(ValueError,'polyres'):lvs.render_api(changed)
        changed=copy.deepcopy(doc);changed['res_poly']['parameters']['W']['min']=100.25
        with self.assertRaisesRegex(ValueError,'range'):lvs.render_api(changed)
        changed=copy.deepcopy(doc);changed['res_poly']['terminals'].append(dict(name='SUB'))
        with self.assertRaisesRegex(ValueError,'contract'):lvs.render_api(changed)

    def test_named_directory_inputs_change_generated_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'tech').mkdir();(root/'devices').mkdir()
            for name in ('layers.json','rules.json','stack.json'):
                (root/'tech'/name).write_bytes((lvs.ROOT/'tech'/name).read_bytes())
            for name in ('nfet_core','pfet_core','res_poly'):
                (root/'devices'/(name+'.json')).write_bytes((lvs.ROOT/'devices'/(name+'.json')).read_bytes())
            self.assertEqual(lvs.render_api(lvs.load_tech(root/'tech')),lvs.render_api(lvs.load_tech()))
            path=root/'devices/res_poly.json';contract=json.loads(path.read_text());contract['parameters']['L']['max']=199997.5;path.write_text(json.dumps(contract))
            doc=lvs.load_tech(root/'tech')
            self.assertEqual(lvs.device_specification(doc)['devices']['res_poly']['parameters']['L']['max'],399995)
            self.assertNotEqual(lvs.reference_helper(doc),lvs.REFERENCE_HELPER)

    def test_cut_conductor_and_integer_geometry_are_authoritative(self):
        api=lvs.render_api(lvs.load_tech())
        self.assertLess(api.index('res_body = poly & polyres'),api.index('poly = res_raw_poly - polyres'))
        self.assertLess(api.index('poly = res_raw_poly - polyres'),api.index('owner.connect(poly) # intra'))
        runtime=api[api.index('def zpdk45_res_extract'):api.index('def zpdk45_guard_generic_text')]
        self.assertNotIn('.parameter(',runtime)
        for text in ('.round','.to_f','tolerance','squares','sheet'):
            self.assertNotIn(text,runtime)
        self.assertIn('actual << ["res_poly", w, length, *names.sort]',runtime)
        self.assertIn('zpdk45_mos_class(owner.netlist, "res_poly", classes, spec)',runtime)
        self.assertIn('guard_poly = guard_poly - guard_polyres',api)
        self.assertEqual(api.rstrip().splitlines()[-1],'$stdout.flush')


class ResistorOracle(unittest.TestCase):
    def test_preregistered_samples_and_transformations(self):
        from dataclasses import replace
        from generators.pcells import res_poly
        from checks.lvs.devices import res_fixtures as f,res_oracle as o
        samples=f.samples();self.assertEqual(f.SEED,45151);self.assertEqual(len(samples),23)
        self.assertEqual([sum(s['category']==kind for s in samples) for kind in ('corner','grid','random')],[4,9,10])
        for sample in samples:
            geometry=res_poly(**sample['parameters'])
            with self.subTest(sample=sample['id']):
                self.assertEqual(o.drawn_parameters(geometry.rectangles),[sample['canonical']])
                turned=[replace(r,x1=-r.y2+500,x2=-r.y1+500,y1=r.x1-1000,y2=r.x2-1000) for r in geometry.rectangles]
                self.assertEqual(o.drawn_parameters(turned),[sample['canonical']])
        half=res_poly(W=102.5,L=502.5)
        self.assertEqual(o.drawn_parameters(half.rectangles),[dict(W_dbu=205,L_dbu=1005)])
        self.assertEqual([len(c['samples']) for c in f.positive_cases()],[23,1,1,1,1])

    def test_fault_geometry_and_cause_controls(self):
        from checks.lvs.devices import res_fixtures as f,res_oracle as o
        rows=f.fault_cases();self.assertEqual(len(rows),21)
        self.assertEqual([sum(r['expected']==kind for r in rows) for kind in ('mismatch','match','recognition')],[11,1,9])
        for row in rows:
            self.assertTrue(row['baseline']['shapes']);self.assertTrue(row['fault']['shapes'])
            self.assertEqual(row['fault']['name'],row['fault']['reference']['circuit'])
            self.assertEqual(len(o.drawn_parameters(row['baseline']['shapes'])),len(row['baseline']['reference']['devices']))
            if row['expected']=='recognition' and row['cause'] not in ('OUT_OF_RANGE_W','OUT_OF_RANGE_L'):
                with self.subTest(case=row['id']),self.assertRaisesRegex(ValueError,'^'+row['cause']+'$'):
                    o.drawn_parameters(row['fault']['shapes'])
        cases={r['id']:r for r in rows}
        self.assertEqual(o.drawn_parameters(cases['R-WLOW']['fault']['shapes'])[0]['W_dbu'],195)
        self.assertEqual(o.drawn_parameters(cases['R-LHIGH']['fault']['shapes'])[0]['L_dbu'],400005)
        self.assertEqual(cases['N-MARK']['expected'],'mismatch')
        self.assertEqual(o.drawn_parameters(cases['N-MARK']['fault']['shapes']),[])
        self.assertEqual(o.drawn_parameters(cases['P-AB-SWAP']['fault']['shapes']),[dict(W_dbu=2000,L_dbu=2000)])
        for identity,key,delta in [('N-W+','W_dbu',5),('N-W-','W_dbu',-5),('N-L+','L_dbu',5)]:
            row=cases[identity];self.assertTrue(row['drc'])
            before=o.drawn_parameters(row['baseline']['shapes'])[0];after=o.drawn_parameters(row['fault']['shapes'])[0]
            self.assertEqual(after[key]-before[key],delta)
            self.assertEqual(row['baseline']['reference']['devices'],row['fault']['reference']['devices'])
        self.assertEqual(cases['N-TERM']['baseline']['reference']['expected_nets'],cases['N-TERM']['fault']['reference']['expected_nets'])
        self.assertEqual(cases['N-TERM']['baseline']['shapes'],cases['N-TERM']['fault']['shapes'])

    def test_fewer_exits_nonintegral_coordinate_and_parameter_changes(self):
        from dataclasses import replace
        from generators.pcells import res_poly
        from checks.lvs.devices import res_oracle as o
        geometry=res_poly(W=1000,L=1000)
        names,_,_=o.inputs();poly=next(r for r in geometry.rectangles if (r.layer,r.datatype)==names['poly'])
        bad=[replace(r,x1=0) if r==poly else r for r in geometry.rectangles]
        with self.assertRaisesRegex(ValueError,'EXIT_EDGES'):o.drawn_parameters(bad)
        bad=[replace(r,x1=Fraction(r.x1)+Fraction(1,2)) if r==poly else r for r in geometry.rectangles]
        with self.assertRaisesRegex(ValueError,'NOT_DBU'):o.drawn_parameters(bad)
        a=o.drawn_parameters(geometry.rectangles)[0]
        b=o.drawn_parameters(res_poly(W=1002.5,L=1000).rectangles)[0]
        self.assertEqual(b['W_dbu']-a['W_dbu'],5)
        from checks.lvs.devices.res_fixtures import integer_dbu
        for value in (0,-5,Fraction(205)):
            self.assertIs(type(integer_dbu(value)),int)
        for value in (True,100.25,Fraction(1,2),'205'):
            with self.assertRaises(ValueError):integer_dbu(value)




class ResistorFrozenPlanAndWriter(unittest.TestCase):
    def test_frozen_preregistration_equals_constructed_cases(self):
        from checks.lvs.devices.res_fixtures import registration
        self.assertEqual(len({json.dumps(r['baseline'],sort_keys=True) for r in registration()['controls']}),5)
        # The MOS extractor must receive only its original well-bearing specs.
        api=lvs.render_api(lvs.load_tech())
        self.assertIn('mos_spec.reject { |kind, spec| kind == "res_poly" }, mos_grid,',api)

    def test_all_resistor_writes_use_exact_native_integer_constructors(self):
        from dataclasses import replace
        from types import ModuleType
        import sys
        from checks.lvs.devices import res_fixtures as f
        count=0;expected=None
        class Sink:
            def insert(self,shape):
                nonlocal count
                count+=1
        class Cell:
            def shapes(self,layer):return Sink()
        class Layout:
            def create_cell(self,name):return Cell()
            def layer(self,*pair):return pair
            def write(self,path):self_outer.assertEqual(count,expected)
        self_outer=self
        def integer_constructor(*values):
            self.assertTrue(all(type(v) is int for v in values))
            return values
        db=ModuleType('klayout.db');db.Layout=Layout;db.Box=integer_constructor;db.Trans=integer_constructor
        db.Text=lambda text,trans:(text,trans)
        package=ModuleType('klayout');package.__path__=[];package.db=db
        cases=f.positive_cases()
        for row in f.fault_cases():cases.extend([row['baseline'],row['fault']])
        with patch.dict(sys.modules,{'klayout':package,'klayout.db':db}):
            for case in cases:
                count=0;expected=len(case['shapes'])+len(case['labels'])
                f.write_layout(case,Path('not-written.gds'))
            case=f.single();first=case['shapes'][0]
            case['shapes'][0]=replace(first,x1=Fraction(first.x1)+Fraction(1,2))
            with self.assertRaisesRegex(ValueError,'NOT_DBU'):f.write_layout(case,Path('not-written.gds'))


# Additional diode and capacitor cases.
def diode_reference(W=39837.5,L=99997.5,kind='dio_np'):
    return dict(schema_version=2,circuit='DIO_TOP',expected_nets=[['A'],['K']],
                devices=[dict(name='D1',device=kind,terminals=dict(A='A',K='K'),parameters=dict(W=W,L=L))])


def diode_rejected():
    rows=[]
    for W,L,cause in [(39842.5,50000,'OUT_OF_RANGE'),(50000,39842.5,'OUT_OF_RANGE'),
                       (1000,99997.25,'NOT_DBU'),(1000,99999,'OFF_GRID'),
                       (1000,100002.5,'OUT_OF_RANGE'),(True,1000,'NON_NUMERIC')]:
        rows.append((cause,json.dumps(diode_reference(W,L))))
    spec=diode_reference();spec['devices'][0]['terminals']['B']='A'
    rows.append(('UNKNOWN_OR_MISSING_TERMINAL',json.dumps(spec)))
    spec=diode_reference();spec['devices'][0]['parameters']['area']=1
    rows.append(('UNKNOWN_PARAMETER',json.dumps(spec)))
    return rows


class DiodeReference(ResistorReference):
    # Inheritance also reruns the accepted resistor checks against the extended
    # standalone helper; these do not replace or modify the original tests.
    def test_diode_lossless_side_multiset_and_refusals(self):
        for kind in ('dio_np','dio_pn'):
            for W,L in [(39837.5,99997.5),(99997.5,39837.5)]:
                self.path.write_text(json.dumps(diode_reference(W,L,kind)))
                spec=self.namespace['load_reference'](self.path)
                p=self.namespace['canonical_parameters'](spec['devices'][0])
                self.assertEqual(p,dict(W=79675,L=199995))
                self.assertEqual([Fraction(self.namespace['exact_nm'](p[k])) for k in ('W','L')],[Fraction('39837.5'),Fraction('99997.5')])
        for cause,text in diode_rejected():
            self.path.write_text(text)
            with self.subTest(cause=cause,text=text),self.assertRaisesRegex(ValueError,cause):self.namespace['load_reference'](self.path)

    def test_diode_unchanged_cli_preflight_with_working_spy_baseline(self):
        app=Path(self.temp.name)/'application';app.write_text('spy')
        layout=Path(self.temp.name)/'layout.gds';layout.write_text('spy')
        report=Path(self.temp.name)/'report'
        def invoke(command,*args):
            if '-v' in command:return subprocess.CompletedProcess(command,0,'KLayout 0.30.7\n','')
            report.write_text('fresh spy report')
            return subprocess.CompletedProcess(command,0,'ZPDK45_LVS_COMPARE MATCH\nZPDK45_LVS_PORTS COMPLETE\nZPDK45_LVS_MATCH\n','')
        args=['--layout',str(layout),'--reference',str(self.path),'--report',str(report),'--klayout',str(app)]
        with patch.object(cli,'invoke',side_effect=invoke) as spy,patch.object(cli,'prepare_reference',side_effect=lambda h,s,d,t,*,timeout=None:d.write_text('spy native')),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            self.path.write_text(json.dumps(diode_reference()));self.assertEqual(cli.main(args),0);self.assertEqual(spy.call_count,2)
            for cause,text in diode_rejected():
                spy.reset_mock();self.path.write_text(text)
                with self.subTest(cause=cause):self.assertEqual(cli.main(args),2);spy.assert_not_called()


class DiodeGeneration(unittest.TestCase):
    def test_resolved_ranges_mutated_tech_and_contract_roles(self):
        from generators.pcells.passive import DiodeInputs
        doc=lvs.load_tech();i=DiodeInputs();spec=lvs.device_specification(doc)
        for kind in ('dio_np','dio_pn'):
            d=spec['devices'][kind];contract=doc['diodes'][kind]
            for key in ('W','L'):
                self.assertEqual(d['parameters'][key],{b:int(i.resolve(contract['parameters'][key][b])/i.dbu_nm) for b in ('min','max','grid')})
            self.assertEqual(d['parameters']['W']['max'],79680)
            self.assertEqual(d['parameters']['L']['max'],200000)
            self.assertEqual(d['terminal_equivalence'],[])
            self.assertEqual(d['class_parameters'],['W','L'])
            self.assertEqual(d['junction_terminal'],'K' if kind=='dio_np' else 'A')
            self.assertEqual(d['well_terminal'],'A' if kind=='dio_np' else 'K')
        changed=copy.deepcopy(doc)
        next(r for r in changed['rules.json']['rules'] if r['id']=='PRJ.WELL.TAP.1')['value']=10000
        self.assertEqual(lvs.device_specification(changed)['devices']['dio_np']['parameters']['W']['max'],39680)
        self.assertNotEqual(lvs.render_api(changed),lvs.render_api(doc))
        changed=copy.deepcopy(doc);changed['diodes']['dio_np']['parameters']['L']['max']=100000.25
        with self.assertRaisesRegex(ValueError,'range'):lvs.render_api(changed)
        # Changing the terminal roles changes extraction mapping, not net symmetry.
        changed=copy.deepcopy(doc)
        a,k=changed['diodes']['dio_np']['terminals'];a['role'],k['role']=k['role'],a['role']
        self.assertEqual(lvs.device_specification(changed)['devices']['dio_np']['junction_terminal'],'A')

    def test_named_tech_directory_changes_generated_bound(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'tech').mkdir();(root/'devices').mkdir()
            for name in ('layers.json','rules.json','stack.json'):(root/'tech'/name).write_bytes((lvs.ROOT/'tech'/name).read_bytes())
            for name in ('nfet_core','pfet_core','res_poly','dio_np','dio_pn'):(root/'devices'/(name+'.json')).write_bytes((lvs.ROOT/'devices'/(name+'.json')).read_bytes())
            path=root/'tech/rules.json';rules=json.loads(path.read_text());next(r for r in rules['rules'] if r['id']=='PRJ.WELL.TAP.1')['value']=10000;path.write_text(json.dumps(rules))
            self.assertEqual(lvs.device_specification(lvs.load_tech(root/'tech'))['devices']['dio_pn']['parameters']['W']['max'],39680)

    def test_registration_order_and_integer_geometry_runtime(self):
        api=lvs.render_api(lvs.load_tech());F1ReferenceRegistration().check_registration(api)
        registration=api[api.index('\nmos_spec = '):api.index('reference.from_s')]
        for kind in ('dio_np','dio_pn','res_poly','nfet_core','pfet_core'):self.assertIn('"'+kind+'" => ',registration)
        runtime=lvs.DIO_RUNTIME
        self.assertLess(runtime.index('next if overlaps.call(island, gate)'),runtime.index('DIO_MISSING_IMPLANT'))
        self.assertIn('[sides, sides.reverse].any?',runtime)
        self.assertIn('names = %w[A K]',runtime)
        self.assertIn('actual << [kind,w,length,*names]',runtime)
        for forbidden in ('.parameter(','.round','.to_f','DeviceClassDiode','DeviceExtractorDiode','tolerance'):self.assertNotIn(forbidden,runtime)






class DiodeRangePolarityControls(unittest.TestCase):
    def test_range_and_grid_recognition_in_both_wells(self):
        from dataclasses import replace
        from checks.lvs.devices import dio_fixtures as f,dio_oracle as o
        from generators.pcells.passive import DiodeInputs
        i=DiodeInputs();swap={i.layers[a]['gds_layer']:i.layers[b]['gds_layer'] for a,b in [('nwell','pwell'),('pwell','nwell'),('nimplant','pimplant'),('pimplant','nimplant')]}
        selected={'R-WHIGH','R-WHIGH-ROTATE','R-LHIGH','R-WLOW','R-GRID'}
        for row in f.fault_cases():
            if row['id'] not in selected:continue
            for inverted in (False,True):
                def shapes(case):return [replace(r,layer=swap.get(r.layer,r.layer)) for r in case['shapes']] if inverted else case['shapes']
                with self.subTest(case=row['id'],inverted=inverted):
                    self.assertEqual(len(o.extracted(shapes(row['baseline']))),1)
                    with self.assertRaisesRegex(ValueError,'^'+row['cause']+'$'):o.extracted(shapes(row['fault']))


class MomReference(unittest.TestCase):
    setUp = ExactReference.setUp
    load = ExactReference.load

    def instance(self):
        from checks.lvs.devices.mom_fixtures import single
        return single(top=2,L=49997.5)['reference']

    def test_exact_nm_roundtrip_and_named_refusals(self):
        spec=self.load(json.dumps(self.instance()));instance=spec['devices'][0]
        values=self.namespace['canonical_parameters'](instance)
        self.assertEqual(values,dict(bottom=1,top=2,fingers=8,L=99995))
        self.assertEqual(Fraction(self.namespace['exact_nm'](values['L'])),Fraction('49997.5'))
        for key,value,cause in [('L',49997.25,'NOT_DBU'),('L',49999,'OFF_GRID'),('fingers',2.5,'NOT_INTEGER'),('fingers',129,'OUT_OF_RANGE'),('L',157.5,'OUT_OF_RANGE'),('bottom','metal5','UNSUPPORTED_MOM_STACK'),('top',1,'UNSUPPORTED_MOM_STACK'),('top',2.5,'NOT_INTEGER')]:
            bad=self.instance();bad['devices'][0]['parameters'][key]=value
            with self.subTest(key=key,value=value),self.assertRaisesRegex(ValueError,cause):self.load(json.dumps(bad))
        bad=self.instance();bad['devices'][0]['terminals']['X']='X0A'
        with self.assertRaisesRegex(ValueError,'UNKNOWN_OR_MISSING_TERMINAL'):self.load(json.dumps(bad))

    def test_cli_refuses_before_any_application_invocation(self):
        from tools import zpdk45_lvs as cli
        app=Path(self.temp.name)/'application';app.write_text('UNIT_TEST spy')
        layout=Path(self.temp.name)/'layout.gds';layout.write_text('UNIT_TEST spy')
        args=['--layout',str(layout),'--reference',str(self.path),'--report',str(Path(self.temp.name)/'report'),'--klayout',str(app)]
        for key,value in [('fingers',129),('L',157.5),('bottom','metal5')]:
            bad=self.instance();bad['devices'][0]['parameters'][key]=value;self.path.write_text(json.dumps(bad))
            with patch.object(cli,'invoke') as app_spy,patch.object(cli,'prepare_reference') as helper_spy,contextlib.redirect_stderr(io.StringIO()),contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args),2);app_spy.assert_not_called();helper_spy.assert_not_called()
        bad=self.instance();bad['devices'][0]['terminals']['X']='X0A';self.path.write_text(json.dumps(bad))
        with patch.object(cli,'invoke') as app_spy,contextlib.redirect_stderr(io.StringIO()),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(args),2);app_spy.assert_not_called()

    def test_per_stack_bounds_and_generation_mutations(self):
        from generators.pcells.passive import PassiveInputs
        original=lvs.load_tech();resolved=lvs.device_specification(original)['devices']['cap_mom']
        self.assertEqual(len(resolved['stacks']),10)
        for bottom,tops in original['cap_mom']['connections'].items():
            for top in tops:
                i=PassiveInputs(lvs.ROOT,bottom,top);stack=resolved['stacks'][bottom+':'+str(top)]
                for key in ('fingers','L'):
                    scale=i.dbu_nm if key=='L' else 1
                    self.assertEqual(stack['parameters'][key],{b:int(i.resolve(original['cap_mom']['parameters'][key][b])/scale) for b in ('min','max','grid')})
        changed=copy.deepcopy(original)
        next(r for r in changed['rules.json']['rules'] if r['id']=='METAL3.2')['value']+=1000
        self.assertNotEqual(lvs.render_api(original),lvs.render_api(changed))
        self.assertNotEqual(resolved,lvs.device_specification(changed)['devices']['cap_mom'])
        changed=copy.deepcopy(original);changed['cap_mom']['connections']['metal1'].remove(3)
        self.assertNotEqual(resolved,lvs.device_specification(changed)['devices']['cap_mom'])
        changed=copy.deepcopy(original);next(l for l in changed['layers.json']['layers'] if l['name']=='momcap')['name']='renamed'
        with self.assertRaisesRegex(ValueError,'momcap'):lvs.render_api(changed)
        deck=lvs.render_api(original)
        self.assertLess(deck.index('zpdk45_mos_class(reference'),deck.index('reference.from_s'))
        self.assertIn('zpdk45_mom_extract',deck);self.assertIn('MOM_CAUSE',deck)
        self.assertNotIn('DeviceClassCapacitor',deck)






class MomWriterControls(unittest.TestCase):
    def test_all_fixture_coordinates_are_exact_integers(self):
        from types import ModuleType
        import sys
        from checks.lvs.devices import mom_fixtures as f
        count=0;expected=0;outer=self
        class Sink:
            def insert(self,shape):
                nonlocal count
                count+=1
        class Cell:
            def shapes(self,layer):return Sink()
        class Layout:
            def create_cell(self,name):return Cell()
            def layer(self,*pair):return pair
            def write(self,path):outer.assertEqual(count,expected)
        def integer(*values):outer.assertTrue(all(type(v) is int for v in values));return values
        db=ModuleType('klayout.db');db.Layout=Layout;db.Box=integer;db.Trans=integer;db.Text=lambda text,trans:(text,trans)
        package=ModuleType('klayout');package.__path__=[];package.db=db
        cases=f.positive_cases()
        for row in f.fault_cases():cases.extend([row['baseline'],row['fault']])
        with patch.dict(sys.modules,{'klayout':package,'klayout.db':db}):
            for case in cases:
                count=0;expected=len(case['shapes'])+len(case['labels']);f.write_layout(case,Path('UNIT_TEST_not_written.gds'))




class RestoredRecordTests(unittest.TestCase):
    def test_native_record_parser_requires_integer_coordinates(self):
        from checks.lvs.devices.records import records
        line='MOS_EXTRACTED\tnfet_core\t185\t105\t2\tD\tG\tS\tB\n'
        row=records(line)[0]
        self.assertEqual((row['W_dbu'],row['W_nm'],row['L_dbu'],row['L_nm']),(185,'92.5',105,'52.5'))
        for text in (line.replace('\t185\t','\t184.5\t'),line.replace('\tB\n','\tB\textra\n')):
            with self.assertRaises(ValueError): records(text)

    def test_records_are_integer_and_symmetry_is_positive(self):
        from checks.lvs.devices.res_records import records,key
        line='RES_EXTRACTED\tres_poly\t205\t1005\tA\tB\n'
        row=records(line)[0];self.assertEqual(row['W_dbu'],205)
        self.assertEqual(key(row),key(dict(row,terminals=dict(A='B',B='A'))))
        for text in (line.replace('\t205\t','\t205.0\t'),line.replace('res_poly','nfet_core'),line.replace('\tB\n','\tB\textra\n')):
            with self.assertRaises(ValueError):records(text)

    def test_strict_records_and_asymmetric_keys(self):
        from checks.lvs.devices.dio_records import records,key
        line='DIO_EXTRACTED\tdio_np\t205\t1005\tA\tK\n';row=records(line)[0]
        self.assertEqual(row['W_dbu'],205)
        self.assertEqual(key(row),key(dict(row,W_dbu=1005,L_dbu=205)))
        self.assertNotEqual(key(row),key(dict(row,terminals=dict(A='K',K='A'))))
        for text in (line.replace('\t205\t','\t205.0\t'),line.replace('dio_np','res_poly'),line.replace('\tK\n','\tK\textra\n')):
            with self.assertRaises(ValueError):records(text)

    def test_native_records_are_strict_and_ab_symmetric(self):
        from checks.lvs.devices import mom_records as r
        good='MOM_EXTRACTED\tcap_mom\t1\t3\t8\t2000\tA\tB\n'
        row=r.records(good)[0];self.assertEqual(row['L_dbu'],2000)
        self.assertEqual(r.key(row),r.key(r.records(good.replace('\tA\tB','\tB\tA'))[0]))
        with self.assertRaisesRegex(ValueError,'Malformed'):r.records(good.replace('2000','2000.0'))
        self.assertEqual(r.records('ZPDK45_LVS_MATCH'),[])
