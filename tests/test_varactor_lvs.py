# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Two-terminal reference semantics and controls for MOS-varactor LVS."""
from copy import deepcopy
import unittest

from generators.klayout import lvs, netlist_ref
from checks.lvs.devices import var_fixtures, var_records


class VaractorReferenceTests(unittest.TestCase):
    def test_reference_contract_and_pin_orientation(self):
        spec=lvs.device_specification(lvs.load_tech())['devices']
        self.assertEqual(spec['var_nmos']['terminals'],['G','NW'])
        self.assertEqual(spec['var_nmos']['terminal_equivalence'],[])
        self.assertEqual(set(spec['var_nmos']['parameters']),{'W','L','NF'})
        for k in ('W','L','NF'):
            self.assertEqual(spec['var_nmos']['parameters'][k],spec['nfet_core']['parameters'][k])
        text='.subckt TOP G NW\nXV G NW var_nmos W=1000 L=1000 NF=2\n.ends\n'
        parsed=netlist_ref.parse(text,'TOP')
        # The parser returns a reference and selector metadata.
        reference=parsed[0] if isinstance(parsed,tuple) else parsed
        self.assertEqual(reference['devices'][0]['terminals'],{'G':'G','NW':'NW'})
        self.assertEqual(reference['devices'][0]['device'],'var_nmos')
        for changed,reason in [(text.replace(' NF=2',''),'MISSING_PARAMETER'),
            (text.replace('NF=2','NF=2 M=1'),'UNSUPPORTED_PARAMETER'),
            (text.replace('NF=2','NF=1.5'),'NOT_INTEGER'),
            (text.replace('NF=2','NF=65'),'OUT_OF_RANGE'),
            (text.replace('W=1000','W=1001'),'OFF_GRID'),
            (text.replace('XV G NW','XV G'),'WRONG_NODE_COUNT')]:
            with self.assertRaisesRegex(ValueError,reason):netlist_ref.parse(changed,'TOP')

    def test_parallel_devices_keep_separate_identity_without_m(self):
        case=var_fixtures.parallel()
        reference=deepcopy(case['reference'])
        reference['expected_nets']=[['X0G','X1G'],['X0NW','X1NW']]
        helper=netlist_ref.namespace()
        combined=helper['combined_reference_devices'](reference)
        self.assertEqual(len(combined),2)
        self.assertTrue(all('M' not in params for _,params in combined))
        self.assertIn('VAR_PARALLEL',{c['name'] for c in var_fixtures.positive_cases()})
        control=next(r for r in var_fixtures.fault_cases() if r['id']=='VAR_PARALLEL_MISSING')
        self.assertEqual(control['expected'],'mismatch')
        self.assertEqual(control['baseline']['shapes'],control['fault']['shapes'])
        self.assertEqual(len(control['baseline']['reference']['devices']),2)
        self.assertEqual(len(control['fault']['reference']['devices']),1)
        self.assertEqual(control['fault']['reference']['expected_nets'],reference['expected_nets'])
        independent=var_fixtures.fixture('INDEPENDENT',[dict(W=1000,L=1000,NF=2)]*2)
        self.assertGreater(len(case['shapes']),len(independent['shapes']))
        rows=var_records.expected_records(case)
        self.assertEqual(len(rows),2)
        wrong=deepcopy(rows[0]);wrong['G'],wrong['NW']=wrong['NW'],wrong['G']
        self.assertNotEqual(var_records.key(rows[0]),var_records.key(wrong))
        for p in ('W','L','NF'):
            wrong=deepcopy(rows[0]);wrong[p]+=1
            self.assertNotEqual(var_records.key(rows[0]),var_records.key(wrong))

    def test_type_controls_cover_both_polarities_and_directions(self):
        cases=var_fixtures.fault_cases()
        names={r['id'] for r in cases}
        for kind in ('nfet_core','pfet_core'):
            self.assertIn('VAR_AS_'+kind,names)
            self.assertIn('MOS_AS_VAR_'+kind,names)
        self.assertTrue(all(r['expected']=='mismatch' for r in cases))
        # The baseline remains independently recognizable with its original
        # class; faults change only the compared reference.
        for case in cases:
            self.assertEqual(case['baseline']['shapes'],case['fault']['shapes'])
            self.assertNotEqual(case['baseline']['reference']['devices'],case['fault']['reference']['devices'])
