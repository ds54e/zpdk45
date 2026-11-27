# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Four-class LVS contracts, independent reference records and generated decks."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from checks.lvs.devices.hvt import HAND_CDL, PCELL_CDL, cli_cases, guarded
from generators.klayout import cdl_builder, lvs, netlist_ref
from generators.klayout.pdk import netgen_setup
from tools import zpdk45_lvs as cli

CLASSES = ('nfet_core', 'nfet_hvt', 'pfet_core', 'pfet_hvt')


class ThresholdLVSTests(unittest.TestCase):
    def test_mos_specification_refuses_invalid_threshold_technology(self):
        doc = lvs.load_tech()

        unmatched = deepcopy(doc)
        unmatched['variants']['nfet_hvt']['well'] = doc['variants']['pfet_hvt']['well']

        duplicate = deepcopy(doc)
        duplicate['variants']['nfet_hvt_duplicate'] = deepcopy(doc['variants']['nfet_hvt'])

        shared_marker = deepcopy(doc)
        markers = shared_marker['hvt.json']['markers']
        markers['hvt'] = markers['svt']

        missing_layer = deepcopy(doc)
        missing_layer['devices']['nfet_core']['layers'].remove(doc['hvt.json']['markers']['svt'])

        cases = (
            (unmatched, 'Missing host for MOS threshold class'),
            (duplicate, 'Duplicate MOS class: nfet_hvt_duplicate'),
            (shared_marker, 'Missing MOS recognition marker'),
            (missing_layer, 'Unsupported MOS recognition layers: nfet_core'),
        )
        for changed, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(ValueError) as error:
                    lvs.mos_specification(changed)
                self.assertEqual(str(error.exception), message)

    def test_equal_geometry_and_nets_preserve_four_classes_in_both_forms(self):
        helper = netlist_ref.namespace()
        for cdl in (HAND_CDL, guarded(HAND_CDL)):
            spec, _ = netlist_ref.parse(cdl, 'FOUR')
            combined = helper['combined_reference_devices'](spec)
            self.assertEqual([d['device'] for d, p in combined], list(CLASSES))
            for device, values in combined:
                self.assertEqual(device['terminals'], {pin: pin for pin in ('D', 'G', 'S', 'B')})
                self.assertEqual(values, dict(W=400, L=100, NF=1, M=1))
            spec['devices'].append(deepcopy(spec['devices'][1]))
            self.assertEqual([v['M'] for _, v in helper['combined_reference_devices'](spec)], [1, 2, 1, 1])

    def test_pmos_reference_swap_only_exchanges_classes_on_c_and_d_pins(self):
        cases = list(cli_cases())
        modes = ('netlist', 'mixed-netlist', 'routed-netlist')
        exchanges = [row for row in cases if row[0].endswith('_pmos_reference_swap')]
        self.assertCountEqual([row[0] for row in exchanges],
                              [f'hvt_{mode}_pmos_reference_swap' for mode in modes])
        for identity, fixture, cdl, code, diagnostic, mode in exchanges:
            with self.subTest(case=identity):
                self.assertIn(mode, modes)
                self.assertEqual(identity, f'hvt_{mode}_pmos_reference_swap')
                self.assertEqual((fixture['name'], code, diagnostic), ('CELLS', 1, None))
                [clean] = [row for row in cases if row[0] == f'hvt_{mode}_cells']
                self.assertIs(fixture, clean[1])
                self.assertEqual(clean[3:], (0, None, mode))

                records = []
                for reference in (clean[2], cdl):
                    cards = [line.split() for line in reference.splitlines()
                             if line.strip() and not line.lstrip().startswith(('.', '*'))]
                    self.assertEqual([card[0][0] for card in cards], ['X'] * 4)
                    spec, _ = netlist_ref.parse_hierarchical(reference, 'CELLS')
                    self.assertEqual(len(spec['devices']), 4)
                    records.append((spec['expected_nets'],
                                    {d['terminals']['B']: d for d in spec['devices']}))

                (clean_nets, before), (changed_nets, after) = records
                self.assertEqual(clean_nets, changed_nets)
                self.assertEqual(before.keys(), after.keys())
                clean_classes = {body: d['device'] for body, d in before.items()}
                changed_classes = {body: d['device'] for body, d in after.items()}
                self.assertEqual(clean_classes, dict(zip(('Ba', 'Bb', 'Bc', 'Bd'), CLASSES)))
                self.assertEqual(Counter(clean_classes.values()), Counter(changed_classes.values()))
                changes = {body: (kind, changed_classes[body]) for body, kind in clean_classes.items()
                           if kind != changed_classes[body]}
                self.assertEqual(changes, {'Bc': ('pfet_core', 'pfet_hvt'),
                                           'Bd': ('pfet_hvt', 'pfet_core')}, 'class changes by body pin')
                for body in before:
                    with self.subTest(body=body):
                        self.assertEqual(before[body]['terminals'], after[body]['terminals'])
                        self.assertEqual(before[body]['parameters'], after[body]['parameters'])

    def test_cdl_builder_preserves_hierarchical_wrappers_pins_and_dimensions(self):
        ports = PCELL_CDL.splitlines()[0].split()[2:]
        verilog = ('module TOP('+','.join(ports)+'); inout '+','.join(ports)+'; CELLS u ('+
                   ','.join(f'.{p}({p})' for p in ports)+'); endmodule')
        cdl = cdl_builder.build(verilog, [guarded(PCELL_CDL)], 'TOP')
        flat, _ = netlist_ref.parse_hierarchical(cdl, 'TOP')
        spice, routed_ports = cli.netgen_reference_spice(cdl, 'TOP')
        self.assertEqual(routed_ports, [*ports, 'VDD', 'VSS'])
        for index, (kind, suffix) in enumerate(zip(CLASSES, 'abcd')):
            device = flat['devices'][index]
            terminals = {pin: pin+suffix for pin in 'DGSB'}
            self.assertEqual((device['device'], device['terminals']), (kind, terminals))
            self.assertEqual(device['parameters'], dict(W=Decimal('92.5'), L=Decimal('52.5'), NF=3, M=2))
            self.assertIn(' '.join([f'M{index}', *terminals.values(), kind, 'W=277.5n L=52.5n NF=3 M=2']), spice)

    def test_hvt_reference_refusals(self):
        for kind in ('nfet_hvt', 'pfet_hvt'):
            for prefix, model in (('M', kind), ('X', kind+'_x')):
                good = f'.subckt TOP D G S B\n{prefix}1 D G S B {model} w=200n l=50n nf=1 m=1\n.ends'
                for old, bad, reason in [('w=200n', 'w=202n', 'OFF_GRID'), ('l=50n', 'l=45n', 'OUT_OF_RANGE'),
                                         ('nf=1', 'nf=1.5', 'NOT_INTEGER'), ('m=1', 'm=101', 'OUT_OF_RANGE')]:
                    # Keep per-finger W valid for the direct-M fractional count control.
                    text = good.replace(old, bad)
                    if bad == 'nf=1.5':
                        text = text.replace('w=200n', 'w=300n')
                    with self.subTest(model=model, bad=bad), self.assertRaisesRegex(ValueError, reason):
                        netlist_ref.parse(text, 'TOP')
            with self.assertRaisesRegex(ValueError, 'LIBRARY_DEFINITION_NOT_SUPPORTED'):
                netlist_ref.subcircuits(f'.subckt {kind}_x D G S B\n.ends')

    def test_netgen_setup_declares_both_sides_and_exact_properties(self):
        setup = netgen_setup().splitlines()
        for circuit in (1, 2):
            for name in CLASSES:
                target = f'"-circuit{circuit} {name}"'
                polarity = 'nmos' if name.startswith('n') else 'pmos'
                self.assertIn(f'model {target} {polarity}', setup)
                self.assertIn(f'property {target} tolerance {{w 0.0}} {{l 0.0}} {{nf 0.0}}', setup)

    def test_supplied_kit_drives_cache_and_reference_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ('tech', 'devices'):
                shutil.copytree(lvs.ROOT/directory, root/directory)
            deck = cli.deck(root/'cache', root/'tech')
            original = deck.read_text()
            extension = root/'tech/hvt.json'
            data = json.loads(extension.read_text())
            data['rules'][0]['provenance']['justification'] += ' Changed reason.'
            extension.write_text(json.dumps(data))
            cli.deck(root/'cache', root/'tech')
            self.assertNotEqual(deck.read_text(), original)
            old = root/'devices/hvt/nfet_hvt.json'
            variant = json.loads(old.read_text())
            variant.update(name='nfet_custom', spice_model='n_custom', spice_wrapper='guarded_n')
            old.rename(old.with_name('nfet_custom.json'))
            old.with_name('nfet_custom.json').write_text(json.dumps(variant))
            cli.deck(root/'cache', root/'tech')
            helper = deck.with_name('zpdk45_reference.py').read_text()
            self.assertIn('nfet_custom', helper)
            self.assertNotIn('nfet_hvt', helper)
            self.assertIn('guarded_n', netlist_ref.guarded_contracts(root))
            self.assertNotIn('n_custom_x', netlist_ref.guarded_contracts(root))
            renamed = guarded(HAND_CDL).replace('nfet_hvt_x', 'guarded_n')
            self.assertEqual(netlist_ref.parse(renamed, 'FOUR', root)[0]['devices'][1]['device'], 'nfet_custom')
