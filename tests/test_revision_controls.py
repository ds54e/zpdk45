# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent failure controls for native-check inputs and tool identity."""
import ast
from copy import deepcopy
from functools import cache
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from checks.drc.fixtures import all_cases, validate_case, load_tech, MULTILAYER_RULES
from checks.lvs.devices import records, res_records, dio_records, mom_records
from generators.klayout import manifest
from checks import run_all


class RevisionControls(unittest.TestCase):
    def test_every_declared_rule_subject_has_clean_and_bad_cases(self):
        doc=load_tech()
        for bad in (False,True):
            cases=all_cases(bad,doc)
            for rule in doc['rules.json']['rules']:
                if rule['id'] in MULTILAYER_RULES:
                    self.assertEqual({c['subject'] for c in cases if c['rule']==rule['id']}, set(rule['layers']))

    def test_entailed_id_on_wrong_layer_and_empty_reason(self):
        doc=load_tech()
        base=next(c for c in all_cases(True,doc) if c['rule']=='METAL4.3')
        bad=deepcopy(base);bad['entailed']['VIA3.4']=''
        with self.assertRaises(ValueError):validate_case(bad,doc)
        bad=deepcopy(base);bad['rule']='WELL.4'
        bad['expected']=['WELL.4','VIA3.4']
        # Permit the set here to exercise the separate operand-pair guard.
        with patch('checks.drc.expectations.validate_expected'), self.assertRaisesRegex(ValueError,'layer pair'):
            validate_case(bad,doc)

    def test_record_parsers_refuse_bad_coordinates_fields_and_device(self):
        for module, line in (
            (records,'MOS_EXTRACTED\tnfet_core\t180\t100\t2\tD\tG\tS\tB'),
            (res_records,'RES_EXTRACTED\tres_poly\t200\t1000\tA\tB'),
            (dio_records,'DIO_EXTRACTED\tdio_np\t200\t1000\tA\tK'),
            (mom_records,'MOM_EXTRACTED\tcap_mom\t1\t3\t8\t1000\tA\tB')):
            self.assertEqual(len(module.records(line)),1)
            for index in range(2, 5 if module is records else 6 if module is mom_records else 4):
                fields=line.split('\t'); fields[index]='1.5'
                with self.subTest(parser=module.__name__,coordinate=index),self.assertRaises(ValueError):
                    module.records('\t'.join(fields))
            for bad in (line+'\textra',line.replace(line.split('\t')[1],'wrong',1)):
                with self.subTest(parser=module.__name__),self.assertRaises(ValueError):module.records(bad)

    def test_tool_identity_version_controls(self):
        data=manifest.validate_manifest()
        manifest.check_python(data,data['tools']['python']['version']+'.99')
        with self.assertRaises(ValueError):manifest.check_python(data,'0.0.1')
        manifest.check_version(' 1.2.3\n','1.2.3')
        with self.assertRaises(ValueError):manifest.check_version('1.2.4','1.2.3')
        from checks.drc import runtime
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            with patch.object(runtime,'identities',return_value=data), \
                 patch.object(runtime.subprocess,'run',return_value=SimpleNamespace(stdout='KLayout 0.0.0')) as probe, \
                 self.assertRaisesRegex(ValueError,'version mismatch'):
                runtime.invoke(path/'deck',path/'layout',path/'report',route=str(path/'stub'))
            self.assertEqual(probe.call_count,1)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            with patch.object(runtime,'identities',return_value=data), self.assertRaises(FileNotFoundError):
                runtime.invoke(path/'deck',path/'layout',path/'report',route=str(path/'absent'))

    def test_unregistered_check_is_not_silently_ignored(self):
        self.assertEqual(run_all.unregistered(), [])
        self.assertEqual(run_all.missing_children(), [])
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'checks/new').mkdir(parents=True)
            (root/'checks/new/check.py').write_text('pass\n')
            self.assertEqual(run_all.unregistered(root),['checks/new/check.py'])
        self.assertEqual(run_all.exit_code([dict(status='pass')]),0)
        self.assertEqual(run_all.exit_code([dict(status='not run')]),1)
        text=run_all.render([dict(name='models',status='pass',counts={})],3601,6)
        self.assertIn('3601.0 seconds; process budget: 6', text)
        self.assertNotIn('Run time budget', text)
        self.assertNotIn('fail',text)

    def test_removed_registration_is_reported_without_scheduling_it(self):
        # Every removal scans the same source files with a different registry.
        # Reuse the syntax trees and rendered predicates for unchanged text.
        self.enterContext(patch.object(ast, 'parse', cache(ast.parse)))
        self.enterContext(patch.object(ast, 'unparse', cache(ast.unparse)))
        for name in run_all.CHECKS:
            remaining={key:value for key,value in run_all.CHECKS.items() if key!=name}
            with self.subTest(name=name),patch.object(run_all,'CHECKS',remaining):
                self.assertEqual(set(run_all.check_order()),set(remaining))
                self.assertNotIn(name,run_all.check_order())
                if name!='full-tests':
                    self.assertIn(run_all.SCRIPTS[name],run_all.unregistered())
                for child,owner in run_all.CHILD_SCRIPTS.items():
                    if owner==name:self.assertIn(child,run_all.unregistered())

    def test_child_registration_tracks_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.assertEqual(run_all.missing_children(root),sorted(run_all.CHILD_SCRIPTS))
            for name in run_all.CHILD_SCRIPTS:
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text('if __name__ == "__main__": pass\n')
            self.assertEqual(run_all.missing_children(root),[])
            child=next(iter(run_all.CHILD_SCRIPTS))
            (root/child).unlink()
            self.assertEqual(run_all.missing_children(root),[child])

    def test_result_footers_are_separate_list_items(self):
        row=dict(name='drc',status='pass',counts={},tool_versions={'klayout':'test'},
                 limits=['First measured limit.','Second measured limit.'])
        text=run_all.render([row],10,6)
        self.assertIn('\n- First measured limit.\n- Second measured limit.\n',text)
        self.assertIn('\n- '+run_all.CHECKS['drc']+': klayout test.\n',text)

    def test_shared_netgen_setup_bytes_and_contract_names(self):
        from generators.klayout import pdk, lvs
        from generators.pcells.contracts import load_contracts

        polarities = {'pwell': 'nmos', 'nwell': 'pmos'}
        targets = [(f'"-circuit{circuit} {name}"', polarities[contract['well']])
                   for name, contract in sorted(load_contracts().items())
                   for circuit in (1, 2)]
        expected = '\n'.join([
            '# Generated from devices; predictive MOS-only netgen setup.',
            *(f'model {target} {polarity}' for target, polarity in targets),
            'permute default',
            'property default',
            *(f'property {target} tolerance {{w 0.0}} {{l 0.0}} {{nf 0.0}}'
              for target, _ in targets),
        ]) + '\n'
        self.assertEqual(pdk.netgen_setup(),expected)
        doc=lvs.load_tech()
        contract=doc['devices'].pop('nfet_core');contract['name']='nfet_alternate'
        doc['devices']['nfet_alternate']=contract
        with patch.object(lvs,'load_tech',return_value=doc):
            self.assertEqual(pdk.netgen_setup(),expected.replace('nfet_core','nfet_alternate'))

    def test_mos_record_names_follow_contracts(self):
        line='MOS_EXTRACTED\tnfet_alternate\t180\t100\t2\tD\tG\tS\tB'
        with patch.object(records,'contracts',return_value=[dict(name='nfet_alternate')]):
            self.assertEqual(records.records(line)[0]['device'],'nfet_alternate')
            with self.assertRaises(ValueError):records.records(line.replace('nfet_alternate','nfet_core'))

    def test_each_contact_landing_has_an_independent_expectation(self):
        from checks.drc.fixtures import contact_support_cases
        doc=load_tech();cases=contact_support_cases(doc)
        rule=next(r for r in doc['rules.json']['rules'] if r['id']=='CONTACT.3')
        self.assertEqual({c['subject'] for c in cases},set(rule['relative_to']))
        for c in cases:
            self.assertEqual(c['expected'],[] if c['subject']=='metal1' else ['METAL1.3'])
            self.assertEqual({s[0] for s in c['shapes']} & {'active','poly'},
                             {c['subject']} & {'active','poly'})

    def test_declared_names_ranges_and_density_tile_drive_checks(self):
        from generators.klayout import lvs, netlist_ref
        from checks.drc.fixtures import case, tile_size
        from checks.pcells import check as pcells
        from checks.pcells.sampling import axes
        import json
        doc=load_tech(); changed=deepcopy(doc)
        for rule in changed['rules.json']['rules']:
            if rule['kind'] in ('density_min','density_max'):rule['conditions']['window_nm'] *= 2
        self.assertEqual(tile_size(changed),2*tile_size(doc))
        rule=next(r for r in changed['rules.json']['rules'] if r['id']=='METAL1.1')
        self.assertEqual(max(s[3] for s in case(rule,doc=changed)['shapes']),tile_size(changed))
        def smaller(name,cat,*args):
            result=axes(name,cat,*args)
            if name in ('nfet_core','pfet_core'):
                result=dict(result,W=(100,200,5),L=(75,100,5),NF=(2,4,1),M=(1,3,1))
            return result
        with patch('checks.pcells.sampling.axes',side_effect=smaller):
            drawn=[r['parameters'] for r in pcells.sampled_rows() if r['category']=='drawn']
        self.assertEqual({p['W'] for p in drawn},{100})
        self.assertEqual({p['L'] for p in drawn},{75})
        self.assertEqual({p['NF'] for p in drawn},{2,4})
        self.assertEqual({p['M'] for p in drawn},{2,3})
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'devices').mkdir()
            for c in netlist_ref.contracts():
                c = dict(c, release='1.1', spice_model=c['spice_model']+'_alternate')
                (root/'devices'/(c['name']+'.json')).write_text(json.dumps(c))
            text='.subckt TOP D G S B\nM0 D G S B nfet_core_alternate W=100n L=50n\n.ends\n'
            self.assertEqual(netlist_ref.parse(text,'TOP',root)[0]['devices'][0]['device'],'nfet_core')
            with self.assertRaises(ValueError):netlist_ref.parse(text.replace('_alternate',''),'TOP',root)
        native=lvs.load_tech();contract=native['devices'].pop('nfet_core')
        contract['name']='nfet_alternate';contract['spice_model']='nfet_alternate'
        native['devices']['nfet_alternate']=contract
        for spec in native['var_nmos']['parameters'].values():
            spec['reference']['device']='nfet_alternate'
        self.assertIn('nfet_alternate',lvs.mos_specification(native)['devices'])
        self.assertNotIn('nfet_core',lvs.mos_specification(native)['devices'])
        native['cap_mom']['layers'].append('metal6')
        self.assertIn('"metal6" => metal6',lvs.render_api(native))

    def test_body_ports_require_active_to_metal_connectivity(self):
        from checks.pcells import common
        from checks.pcells.sampling import samples
        from generators.pcells.tapvia import Inputs
        from generators.pcells import zpdk45_pcells as api
        i=Inputs()
        for row in samples():
            if row['device'] not in ('tap','guard_ring'):continue
            case,_=common.lvs_case(row)
            self.assertEqual(case['reference']['expected_nets'],[['BODY','ACTIVE']])
            shapes=api.geometry(common.ROOT,row['device'],row['parameters'])+tuple(case['shapes'])
            _,_,x,y=next(label for label in case['labels'] if label[1]=='ACTIVE')
            touched={r.layer for r in shapes if r.x1<=x<=r.x2 and r.y1<=y<=r.y2}
            self.assertIn(i.layers['active']['gds_layer'],touched)
            self.assertNotIn(i.layers['metal1']['gds_layer'],touched)
