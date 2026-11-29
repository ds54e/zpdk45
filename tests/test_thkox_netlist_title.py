# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check which Xschem cards reach the thick-oxide DC benches."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'Thick-oxide netlists require kit 1.2')
class ThickOxideNetlistTitleTests(unittest.TestCase):
    library_dir = Path('libs')
    selectors = [f'.lib libs/{name} tt'
                 for name in ('zpdk45_thkox.lib', 'zpdk45_mc.lib', 'zpdk45_hvt_x.lib')]
    preamble = 'Xschem flat netlist\n* top-level circuit\n\n'

    @classmethod
    def setUpClass(cls):
        from checks.schematic import thkox

        cls.thkox = thkox
        cls.contracts = {p: thkox.inputs.contract(p) for p in 'np'}
        cls.loaded_calls = {
            f'Xsteer_{p}_{side}': f"Xsteer_{p}_{side} pad_{side} buffer_{side} {source} {body} {p}fet_thkox_x "
            "w='1250*1*1e-9' l='180*1e-9' nf=1 m=1"
            for p, source, body in [('n', 'sink', 'vss'), ('p', 'feed', 'raw')]
            for side in ('plus', 'minus')
        }
        cls.sizes = {p: (1250, 180) for p in 'np'}

    def circuit_text(self, *calls):
        return '\n'.join([*calls, *self.selectors, '.end', ''])

    def unit(self, polarity):
        device = self.contracts[polarity]['name']
        call = f"Xdut d g s b {device}_x w='1000*1*1e-9' l='180*1e-9' nf=1 m=1"
        return call, (device, 1000, 180, self.library_dir)

    def test_unloaded_builder_copies_only_the_validated_call(self):
        for polarity in 'np':
            call, wiring = self.unit(polarity)
            circuit = self.circuit_text(call)
            for title in ('Xschem flat netlist', '', call):
                with self.subTest(polarity=polarity, title=title):
                    text = title + '\n* top-level circuit\n\n' + circuit
                    cards = self.thkox.prepare_unloaded(text, *wiring)
                    self.assertEqual(cards, [call, *self.selectors])
                    oxide = self.thkox.nominal.target(polarity)[0]
                    deck = self.thkox.bench.deck(self.contracts[polarity], cards, oxide)
                    self.assertEqual([line for line in deck.splitlines()[1:]
                                      if line.startswith(('X', 'x'))], [call])

    def test_unloaded_refuses_a_title_only_dut_for_both_polarities(self):
        for polarity in 'np':
            call, wiring = self.unit(polarity)
            clean = self.preamble + self.circuit_text(call)
            faulty = clean.removeprefix(self.preamble)
            self.assertEqual(faulty.splitlines()[0], call)
            with self.subTest(polarity=polarity), self.assertRaisesRegex(
                    ValueError, f'^missing Xdut for {wiring[0]}$'):
                self.thkox.prepare_unloaded(faulty, *wiring)

    def test_loaded_builder_gets_four_definitions_even_with_a_card_as_title(self):
        first = self.loaded_calls['Xsteer_n_plus']
        circuit = self.circuit_text(*self.loaded_calls.values())
        definitions = []
        for name, call in self.loaded_calls.items():
            local = 'schematic_' + name[1:]
            pins = ' '.join(call.split()[1:5])
            definitions.extend([f'.subckt {local} {pins}', call, f'.ends {local}'])

        for preamble in (self.preamble, first + '\n* top-level circuit\n\n'):
            with self.subTest(title=preamble.splitlines()[0]):
                calls, selectors = self.thkox.prepare_loaded(preamble + circuit, self.library_dir, self.sizes)
                self.assertEqual(calls, self.loaded_calls)
                self.assertEqual(selectors, self.selectors)
                bench = self.thkox.fixture.output_circuit([], self.contracts, 0)
                self.thkox.use_symbol_calls(bench, calls, selectors)
                cards = bench.deck(self.thkox.loaded.OP).splitlines()[1:]
                self.assertEqual(cards[:len(selectors) + len(definitions)], [*selectors, *definitions])
                self.assertEqual([line for line in cards if line.startswith(('Xsteer_', '.subckt ', '.ends '))],
                                 definitions)

    def test_loaded_title_only_bank_is_refused_before_binding(self):
        clean = self.preamble + self.circuit_text(*self.loaded_calls.values())
        faulty = clean.removeprefix(self.preamble)
        self.assertEqual(faulty.splitlines()[0], self.loaded_calls['Xsteer_n_plus'])
        reason = '^missing Xsteer_n_plus in loaded schematic$'
        with self.assertRaisesRegex(ValueError, reason):
            self.thkox.prepare_loaded(faulty, self.library_dir, self.sizes)
        native = SimpleNamespace(pdk=ROOT, library_dir=self.library_dir, netlist=lambda *args, **kwargs: faulty)
        with (patch.object(self.thkox, 'use_symbol_calls') as bind,
              patch.object(self.thkox, 'operating_point') as simulate):
            with self.assertRaisesRegex(ValueError, reason):
                self.thkox.run_loaded(native, {})
            bind.assert_not_called()
            simulate.assert_not_called()

    def test_refuses_repeated_parameters_and_non_ascii_numbers(self):
        call, wiring = self.unit('n')
        for changed, reason in (
            (call + ' nf=1', 'repeated instance parameter nf'),
            (call.replace('m=1', 'nf=2'), 'repeated instance parameter nf'),
            (call.replace("w='1000", "w='１０００"), 'requires an ASCII instance card'),
        ):
            with self.subTest(call=changed), self.assertRaisesRegex(ValueError, reason):
                self.thkox.prepare_unloaded(self.preamble + self.circuit_text(changed), *wiring)

    def test_unloaded_requires_quotes_to_enclose_the_entire_parameter_value(self):
        call, wiring = self.unit('n')
        quoted = "'1000*1*1e-9'"
        plain = call.replace(quoted, '+1.0E-6')
        cards = self.thkox.prepare_unloaded(self.preamble + self.circuit_text(plain), *wiring)
        self.assertEqual(cards, [plain, *self.selectors])

        for malformed in ("'1000*1'e-9", "'1000*1*1e-9''0'"):
            changed = call.replace(quoted, malformed)
            with self.subTest(value=malformed), self.assertRaisesRegex(ValueError, 'invalid SPICE number'):
                self.thkox.prepare_unloaded(self.preamble + self.circuit_text(changed), *wiring)
