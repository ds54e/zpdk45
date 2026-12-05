# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flat IO references and bank assignments for the opt-in extraction path."""
from pathlib import Path
import unittest

from checks.io.routed_prototype import Deck, check_clamp_rail_resistance, check_supply_resistance
from generators.klayout import lvs, release, routed_io
from generators.pex import routed_io as pex
from generators.pex import thkox
from tools.zpdk45_lvs import routed_layout_policy


ROOT = Path(__file__).resolve().parents[1]
CDL = '''.subckt TOP VSSC VSSIO IN OUT
Xpull OUT VSSC res_poly W=100 L=2500
Xclamp VSSIO OUT dio_np W=1000 L=2000
Mthin OUT IN VSSC VSSC nfet_core W=90n L=50n NF=1 M=1
Xthick OUT IN VSSIO VSSIO nfet_thkox_x w=1000n l=180n nf=1 m=1
.ends TOP
'''


class RoutedIOSupplyResistance(unittest.TestCase):
    def test_worst_source_over_return_limit_is_refused(self):
        schematic = {'devices': [
            dict(name='M1', device='nfet_thkox', terminals={'S': 'VSSIO'}),
            dict(name='M2', device='pfet_thkox', terminals={'S': 'VDDIO'}),
            dict(name='M3', device='nfet_thkox', terminals={'S': 'VSSIO'}),
        ]}
        sources = {name: {'S': name + '_S'} for name in ('M1', 'M2', 'M3')}
        for worst_ohm in (10, 10.25):
            with self.subTest(worst_ohm=worst_ohm):
                text = (f'Rsource_a VSSIO M1_S 9\nRsource_b VDDIO M2_S 15\n'
                        f'Rsource_c VSSIO M3_S {worst_ohm}\n')
                deck = Deck(text, [], [], sources)
                measurements, errors = check_supply_resistance('IO_IN_IO', deck, schematic)
                self.assertEqual(measurements['VSSIO'], dict(device='M3', resistance_ohm=worst_ohm))
                self.assertEqual(measurements['VDDIO'], dict(device='M2', resistance_ohm=15))
                self.assertEqual(errors, [] if worst_ohm == 10 else [
                    'IO_IN_IO M3.S to VSSIO: 10.25 ohm, expected above 0 and at most 10 ohm'])

    def test_clamp_rail_resistance_over_limit_is_refused(self):
        schematic = {'devices': [
            dict(name='low', device='dio_np', terminals={'A': 'VSSIO', 'K': 'PAD'}),
            dict(name='high', device='dio_pn', terminals={'A': 'PAD', 'K': 'VDDIO'}),
        ]}
        terminals = {'low': {'A': 'low_A', 'K': 'low_K'}, 'high': {'A': 'high_A', 'K': 'high_K'}}
        for high_ohm in (15, 15.25):
            with self.subTest(high_ohm=high_ohm):
                text = (f'Rlow_rail VSSIO low_A 12\nRhigh_rail VDDIO high_K {high_ohm}\n'
                        'Rlow_pad PAD low_K 65\nRhigh_pad PAD high_A 65\n')
                deck = Deck(text, [], [], terminals)
                measurements, errors = check_clamp_rail_resistance('IO_IN_IO', deck, schematic)
                self.assertEqual(measurements, {
                    'VSSIO': dict(device='low', resistance_ohm=12),
                    'VDDIO': dict(device='high', resistance_ohm=high_ohm),
                })
                self.assertEqual(errors, [] if high_ohm == 15 else [
                    'IO_IN_IO high.K to VDDIO: 15.25 ohm, expected above 0 and at most 15 ohm'])


@unittest.skipUnless(release.kit_version() >= (1, 4), 'requires routed IO extraction')
class RoutedIOPrototype(unittest.TestCase):
    def test_resistor_width_is_a_parameter_and_not_a_terminal(self):
        reference = routed_io.read_reference(CDL, 'TOP', ROOT)
        self.assertEqual(reference.nets, ('VSSC', 'VSSIO', 'IN', 'OUT'))
        self.assertEqual(reference.specification['devices'][0]['terminals'], {'A': 'OUT', 'B': 'VSSC'})
        self.assertEqual(reference.specification['devices'][0]['parameters'], {'W': 100, 'L': 2500})
        with self.assertRaisesRegex(ValueError, 'WRONG_NODE_COUNT: res_poly'):
            routed_io.read_reference(CDL.replace('OUT VSSC res_poly', 'OUT VSSC IN res_poly'), 'TOP', ROOT)
        with self.assertRaisesRegex(ValueError, 'expected guarded thick-oxide X instances'):
            thkox.read_reference(CDL.replace('VSSC', 'VSS'), 'TOP', ROOT)

    def test_shifter_assignments_keep_both_returns(self):
        reference = routed_io.read_reference(CDL, 'TOP', ROOT)
        self.assertEqual(pex.field_references(reference, ('IN=VSSC', 'OUT=VSSIO')),
                         dict(VSSC='VSSC', VSSIO='VSSIO', IN='VSSC', OUT='VSSIO'))
        for assignments in ((), ('IN=VSSC',), ('IN=VSSC', 'IN=VSSIO', 'OUT=VSSIO'),
                            ('VSSC=VSSIO', 'OUT=VSSIO'), ('IN=0', 'OUT=VSSIO')):
            with self.subTest(assignments=assignments), self.assertRaises(ValueError):
                pex.field_references(reference, assignments)
        single_bank = CDL.replace('TOP VSSC VSSIO', 'TOP VSSIO').replace('VSSC', 'VSSIO')
        single = routed_io.read_reference(single_bank, 'TOP', ROOT)
        self.assertEqual(pex.field_references(single, ()), dict.fromkeys(single.nets, 'VSSIO'))

    def test_full_stack_and_pin_purposes_require_the_prototype(self):
        tech = lvs.load_tech()
        nominal = routed_layout_policy(tech, True)
        prototype = routed_layout_policy(tech, True, prototype=True)
        layers = {layer['name']: layer for layer in tech['layers.json']['layers']}
        for name, purpose in (('metal3', 'drawing'), ('via2', 'drawing'), ('metal10', 'drawing'),
                              ('via9', 'drawing'), ('metal1', 'pin'), ('pad', 'drawing')):
            layer = layers[name]
            pair = layer['gds_layer'], layer['purposes'][purpose]
            with self.subTest(layer=name, purpose=purpose):
                self.assertIn(pair, prototype['drawings'])
                self.assertNotIn(pair, nominal['drawings'])

    def test_field_binding_preserves_direct_coupling_between_banks(self):
        plane = pex.FIELD_PLANE
        records = [dict(a=a, b=b, farads=value) for a, b, value in (
            (plane, 'IN', 1e-15), (plane, 'OUT', 2e-15), (plane, 'VSSC', 3e-15),
            ('IN', 'VSSC', 1e-15), ('IN', 'OUT', 3e-15), ('VSSC', 'VSSIO', 4e-15))]
        targets = dict(IN='VSSC', OUT='VSSIO', VSSC='VSSC', VSSIO='VSSIO')
        caps, field = pex.bind_capacitances(records, targets)
        pairs = {(cap['a'], cap['b']): cap['farads'] for cap in caps}
        self.assertEqual(pairs, {('IN', 'OUT'): 3e-15, ('IN', 'VSSC'): 2e-15,
                                 ('OUT', 'VSSIO'): 2e-15, ('VSSC', 'VSSIO'): 4e-15})
        self.assertEqual(field, {'IN': 1e-15, 'OUT': 2e-15})
