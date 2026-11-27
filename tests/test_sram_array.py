# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cross-check the physical probes, positional hierarchy and transistor intent."""
from collections import Counter
import unittest

from checks.sram.array.check import REFERENCE, wordlines
from generators.klayout.netlist_ref import flatten, subcircuits
from generators.sram.contract import load_contract
from generators.sram.core.array import Array
from generators.sram.core.schematic import render


class PhysicalArrayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.array = Array()

    def test_all_sites_taps_and_reflected_probes(self):
        a = self.array
        self.assertEqual([(p.row, p.column) for p in a.placements],
                         [(r, c) for r in range(4) for c in range(2)])
        w, h = a.site.width, a.site.height
        self.assertEqual((w*a.tech.dbu_nm, h*a.tech.dbu_nm), (2940, 3360))
        self.assertEqual(len(a.probes), 16)
        for p in a.placements:
            for name, (x, y) in zip(('Q', 'QB'), a.site.nodes, strict=True):
                px = (x, 2*w-x)[p.column]
                py = (y, 2*h-y, 2*h+y, 4*h-y)[p.row]
                self.assertEqual(a.probes[f'{name}{p.row}{p.column}'], ('metal1', px, py))
        # The actual master is the complete, tapped tile, including rail vias.
        from examples.sram.tile.layout import Site
        self.assertEqual(a.site.rectangles, Site(a.tech).rectangles)

    def test_terminations_and_landing_polarity(self):
        a = self.array
        w, h, t = a.site.width, a.site.height, a.site.track

        def covered(layer, x, y):
            info = a.tech.layers[layer]
            return any(r.layer == info['gds_layer'] and r.datatype == info['purposes']['drawing']
                       and r.x1 < x < r.x2 and r.y1 < y < r.y2 for r in a.edges.rectangles)

        wy = a.site.wordline
        for row, y in enumerate((wy, 2*h-wy, 2*h+wy, 4*h-wy)):
            self.assertEqual(a.pins[f'WL{row}'], ('metal1', -t, y))
            for x in (-t, 2*w+t):
                self.assertTrue(all(covered(layer, x, y) for layer in ('poly', 'contact', 'metal1')))
        for col in (0, 1):
            for net, local in zip(('BL', 'BLB'), a.site.bitlines, strict=True):
                x = (local, 2*w-local)[col]
                self.assertEqual(a.pins[f'{net}{col}'], ('metal2', x, -t))
                for y in (-t, 4*h+t):
                    self.assertTrue(covered('metal2', x, y))
        for net, offset, ys in (('VSS', t, [0, 2*h, 4*h]), ('VDD', 2*t, [h, 3*h])):
            self.assertEqual(a.pins[net], ('metal2', -offset, ys[0]))
            for x in (-offset, 2*w+offset):
                for y in ys:
                    self.assertTrue(all(covered(layer, x, y) for layer in ('metal2', 'via2', 'metal3')))
                self.assertTrue(covered('metal2', x, 2*h))
        self.assertEqual(len(a.pins), 10)


def mos_inventory(text, cell):
    """Compare drawn devices, allowing S/D reversal on these symmetric MOS."""
    flat, _ = flatten(text, cell)
    inventory = Counter()
    for line in flat.splitlines()[1:-1]:
        name, d, g, s, b, model, *params = line.lower().split()
        if not name.startswith('m'):
            raise ValueError(f'{cell}: expected a transistor, got {name}')
        values = dict(token.split('=') for token in params)
        geometry = tuple(values[k] for k in ('w', 'l', 'nf', 'm'))
        inventory[model, g, b, tuple(sorted((d, s))), geometry] += 1
    return inventory


class CircuitIntentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        cls.actual = render()
        cls.reference = REFERENCE.read_text()
        cls.cells = subcircuits(cls.actual)[0]
        cls.intent = subcircuits(cls.reference)[0]

    def compare_instances(self, cell, netlist):
        _, _, instances = subcircuits(netlist)[0][cell]
        _, _, expected = self.intent[cell]
        self.assertCountEqual([tuple(i[1:]) for i in instances], [tuple(i[1:]) for i in expected])

    def test_macro_and_array_connections_against_independent_intent(self):
        master = self.contract.data['master']
        self.assertEqual(set(self.cells), set(self.intent))
        for cell, (name, ports, _) in self.cells.items():
            self.assertEqual((name, ports), self.intent[cell][:2])
        self.assertEqual(self.cells[master.lower()][:2], (master, list(self.contract.terminals)))
        self.assertIn(self.contract.sha256, self.actual)
        for cell in (master.lower(), 'sram_array'):
            self.compare_instances(cell, self.actual)

    def test_every_leaf_matches_independent_transistor_intent(self):
        for cell in self.cells.keys() - {self.contract.data['master'].lower(), 'sram_array'}:
            with self.subTest(cell=cell):
                self.assertEqual(mos_inventory(self.actual, cell), mos_inventory(self.reference, cell))

    def test_a_shared_row_permutation_and_data_swaps_change_circuit_intent(self):
        master = self.contract.data['master'].lower()
        for before, after in (
            ('Xarray WL0 WL1', 'Xarray WL1 WL0'),
            ('DIN[0] CLK D0_Q', 'DIN[1] CLK D0_Q'),
            ('SOB0 DOUT_B0 DOUT[0]', 'SOB0 DOUT_B0 DOUT[1]'),
            ('Xcolumn1 BL1 BLB1', 'Xcolumn1 BLB1 BL1'),
        ):
            with self.subTest(connection=before):
                self.assertEqual(self.actual.count(before), 1)
                faulty = self.actual.replace(before, after)
                with self.assertRaises(AssertionError):
                    self.compare_instances(master, faulty)

    def test_decoder_probe_rejects_alias_permutation_and_weak_high(self):
        times = [0, 190, 200, 250, 600, 750, 1100, 1150, 1200]
        volts = {f'xdut.wl{r}': [0]*len(times) for r in range(4)}
        for address in range(4):
            selected = f'xdut.wl{address}'
            volts[selected] = [0, 0, 0, 1, 1, 1, 0, 0, 0]
            self.assertEqual(wordlines(times, volts, 0, address), address)
            other = (address + 1) % 4
            with self.assertRaisesRegex(AssertionError, f'address {other}: active physical wordlines'):
                wordlines(times, volts, 0, other)
            volts[f'xdut.wl{other}'][3] = 1
            with self.assertRaisesRegex(AssertionError, 'active physical wordlines'):
                wordlines(times, volts, 0, address)
            volts[f'xdut.wl{other}'][3] = 0
            volts[selected][4] = .7
            with self.assertRaisesRegex(AssertionError, 'did not reach high'):
                wordlines(times, volts, 0, address)
            volts[selected][4] = 1
            volts[selected][1] = .3
            with self.assertRaisesRegex(AssertionError, f'WL{address} active before clock'):
                wordlines(times, volts, 0, address)
            volts[selected][1] = 0
            volts[selected][6:] = [.3, .3, .3]
            with self.assertRaisesRegex(AssertionError, f'WL{address} did not release'):
                wordlines(times, volts, 0, address)
            volts[selected] = [0]*len(times)
