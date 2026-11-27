# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent flat-reference and coupled spiral-domain controls."""
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import unittest

from checks.lvs.inductor import compare_orientations
from checks.pcells.inductor import samples
from generators.klayout import lvs, netlist_ref


REFERENCE = '.subckt TOP RF GND\nXcoil RF GND ind_spiral DOUT=30000 W=800 S=800 N=2\n.ends\n'


class InductorReferenceTests(unittest.TestCase):
    def test_range_orientation_coverage(self):
        pairs = [(2, True), (1, False), (0, True), (3, False),
                 (0, False), (3, True), (2, False), (1, True)]
        observed = pairs * 5 + pairs[:6]
        intact_counts, missing = compare_orientations(observed)
        self.assertEqual(intact_counts, {pair: 6 if index < 6 else 5 for index, pair in enumerate(pairs)})
        self.assertEqual(missing, [])

        without_reflections = [(turn, False) for turn, _ in observed]
        counts, missing = compare_orientations(without_reflections)
        self.assertEqual(counts, {(0, False): 12, (1, False): 11, (2, False): 11, (3, False): 12})
        self.assertEqual(missing, [(0, True), (1, True), (2, True), (3, True)])
        self.assertEqual(compare_orientations(observed), (intact_counts, []))
        self.assertEqual(compare_orientations(observed[::-1]), (intact_counts, []))

    def test_flat_card_and_exact_lengths(self):
        spec, ignored = netlist_ref.parse(REFERENCE.replace('S=800', 'S=802.5'), 'TOP')
        self.assertEqual(ignored, [])
        device, = spec['devices']
        self.assertEqual(device['terminals'], {'A': 'RF', 'B': 'GND'})
        self.assertEqual(device['parameters']['S'], Decimal('802.5'))
        helper = netlist_ref.namespace()
        scale = Fraction(helper['MOS_SPEC']['dbu_nm'])
        self.assertEqual(helper['canonical_parameters'](device),
                         dict(DOUT=30000/scale, W=800/scale, S=Fraction('802.5')/scale, N=2))
        for old, new, cause in [
                ('RF GND ind', 'RF ind', 'WRONG_NODE_COUNT'),
                (' N=2', '', 'MISSING_PARAMETER'),
                ('N=2', 'N=2 N=3', 'DUPLICATE_PARAMETER'),
                ('N=2', 'N=2.5', 'NOT_INTEGER'),
                ('N=2', 'N=1', 'OUT_OF_RANGE'),
                ('W=800', 'W=802.5', 'OFF_GRID'),
                ('S=800', 'S=NaN', 'MALFORMED_PASSIVE_NUMBER'),
                ('DOUT=30000', 'DOUT=30u', 'MALFORMED_PASSIVE_NUMBER'),
                ('N=2', 'M=2', 'UNSUPPORTED_PARAMETER'),
                ('W=800', 'W=1000', 'IND_WIDE_SPACE'),
                ('S=800', 'S=12000', 'IND_INNER_CLEARANCE')]:
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, cause):
                netlist_ref.parse(REFERENCE.replace(old, new), 'TOP')

    def test_contract_domain_matches_pcell_samples(self):
        helper = netlist_ref.namespace()
        # JSON lengths reach the generated standalone helper as exact decimals.
        for row in samples():
            params = {k: Decimal(str(v)) if type(v) is float else v for k, v in row.parameters.items()}
            instance = dict(device='ind_spiral', parameters=params)
            with self.subTest(sample=row.name):
                if row.reason:
                    with self.assertRaises(ValueError):
                        helper['canonical_parameters'](instance)
                else:
                    values = helper['canonical_parameters'](instance)
                    self.assertEqual(values['N'], params['N'])
                    scale = Fraction(helper['MOS_SPEC']['dbu_nm'])
                    for k in ('DOUT', 'W', 'S'):
                        self.assertEqual(values[k]*scale, params[k])

    def test_resolve_changed_contract_and_landing(self):
        doc = lvs.load_tech()
        resolve = lambda doc: lvs.device_specification(doc)['devices']['ind_spiral']
        original = resolve(doc)
        self.assertEqual(original['terminals'], ['A', 'B'])
        self.assertEqual(original['terminal_equivalence'], [])
        changed = deepcopy(doc)
        changed['ind_spiral']['parameters']['N']['max'] -= 1
        self.assertEqual(resolve(changed)['parameters']['N']['max'], original['parameters']['N']['max']-1)
        changed = deepcopy(doc)
        next(r for r in changed['rules.json']['rules'] if r['id'] == 'VIA9.1')['value'] *= 2
        wider = resolve(changed)
        self.assertEqual(wider['cut_half'], 2*original['cut_half'])
        self.assertGreater(wider['parameters']['W']['min'], original['parameters']['W']['min'])
