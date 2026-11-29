# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check each wire of the loaded IO board path in the generated decks."""
from collections import Counter
import math
from pathlib import Path
import re
import subprocess
import sys
import unittest

from generators.klayout import release


BOARD_NUMBER = re.compile(r'[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
SIDES = ('plus', 'minus')
SERIES = (
    ('rloop', 'loop', 'pad', 'land'),
    ('rline_in', 'input', 'land', 'line'),
    ('rline_out', 'output', 'line', 'clk'),
)
PATHS = {
    f'{prefix}_{side}': (f'{side} {section}-path', f'{start}_{side}', f'{end}_{side}')
    for prefix, section, start, end in SERIES for side in SIDES
}
PATHS['rline_shunt'] = ('line shunt', 'line_plus', 'line_minus')


def board_path_selected():
    selected = release.kit_version()
    return release.uses_oxide(release.ROOT / 'tech', selected) and all(
        release.includes(path, selected) for path in (
            'devices/thkox/nfet_thkox.json',
            'devices/thkox/pfet_thkox.json',
            'checks/models/thkox/loaded_bench.py',
        )
    )


BOARD_PATH_SELECTED = board_path_selected()


def circuit_cards(deck):
    """Read the emitted deck's component cards, retaining repeated names."""
    from examples.analog.sim.benches import _fold_cards

    physical = (line.strip() for line in deck.splitlines()[1:])
    lines = (line for line in physical if line and not line.startswith(('*', '#', '//', '$')))
    in_control = False
    for line in _fold_cards(lines, strip_comments=True):
        card = line.lower().split()
        if not card:
            continue
        name = card[0]
        if name == '.control':
            in_control = True
        elif name == '.endc':
            in_control = False
        elif not in_control:
            if name == '.end':
                return
            if not name.startswith('.'):
                yield card
    raise ValueError('board deck: missing active .end')


def replace_field(deck, name, field, value):
    """Change one field on a single component line in a copy of a fixture deck."""
    lines = deck.splitlines(keepends=True)
    index, = (i for i, line in enumerate(lines[1:], 1) if line.lower().split()[:1] == [name])
    card = lines[index].split()
    card[field] = str(value)
    lines[index] = ' '.join(card) + '\n'
    return ''.join(lines)


@unittest.skipUnless(BOARD_PATH_SELECTED, 'IO board path is absent in this release')
class BoardPathDiscoveryTests(unittest.TestCase):
    def test_older_release_skips_all_tests_without_reading_io_contracts(self):
        # Discovery in a fresh interpreter exercises imports even if other tests loaded the fixture.
        probe = """
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

blocked = {('devices', 'thkox', f'{polarity}fet_thkox.json') for polarity in 'np'}
attempts = []

def deny_contract_open(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        path = Path(os.fsdecode(args[0]))
        if path.parts[-3:] in blocked:
            attempts.append(path)
            raise PermissionError(f'IO contract is unreadable: {path.name}')

sys.addaudithook(deny_contract_open)
from generators.klayout import release

loader = unittest.TestLoader()
with patch.object(release, 'kit_version', return_value=(1, 1)):
    suite = loader.discover('tests', pattern='test_thkox_board_path.py')
check = unittest.TestCase()
check.assertEqual(loader.errors, [], '\\n'.join(loader.errors))
count = suite.countTestCases()
check.assertGreater(count, 0)
with patch('subprocess.run', side_effect=AssertionError('Discovery test ran at release 1.1')):
    result = suite.run(unittest.TestResult())
check.assertEqual(attempts, [])
check.assertTrue(result.wasSuccessful(), (result.errors, result.failures))
check.assertEqual(result.testsRun, count)
check.assertEqual(len(result.skipped), count)
"""
        result = subprocess.run([sys.executable, '-B', '-c', probe], cwd=release.ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(BOARD_PATH_SELECTED, 'IO board path is absent in this release')
class BoardPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import bench, loaded, loaded_bench
        from models.fit.thkox import inputs

        contracts = {p: inputs.contract(p) for p in 'np'}
        libraries = bench.libraries(Path('libs.tech/ngspice'))
        cls.decks = {
            drive: loaded_bench.output_circuit(libraries, contracts, drive).deck(loaded.OP)
            for drive in (0, 1)
        }
        cls.board = loaded_bench.BoardPath()

    def card_value(self, card):
        self.assertIsNotNone(BOARD_NUMBER.fullmatch(card[3]),
                             f'{card[0]}: expected a numeric value, observed {card[3]}')
        value = float(card[3])
        self.assertTrue(math.isfinite(value), f'{card[0]}: nonfinite value {card[3]}')
        return value

    def check_board_path(self, deck):
        cards = list(circuit_cards(deck))
        names = {name for resistor in PATHS for name in (resistor, 'v' + resistor)}
        counts = Counter(card[0] for card in cards if card[0] in names)
        for name in sorted(names):
            if counts[name] != 1:
                observed = ', '.join(' '.join(card) for card in cards if card[0] == name)
                self.fail(f'{name}: expected one card, observed {counts[name]} ({observed or "none"})')
        board_cards = {card[0]: card for card in cards if card[0] in names}

        values = {}
        for resistor, (path, start, end) in PATHS.items():
            meter = 'v' + resistor
            meter_card, resistor_card = board_cards[meter], board_cards[resistor]
            for card in (meter_card, resistor_card):
                self.assertEqual(len(card), 4, f'{path}: expected two nodes and a value, observed {card}')
            sense = meter_card[2]
            observed = (f'{meter} {meter_card[1]} -> {sense}, '
                        f'{resistor} {resistor_card[1]} -> {resistor_card[2]}')
            self.assertEqual((meter_card[1], resistor_card[1], resistor_card[2]), (start, sense, end),
                             f'{path}: expected {start} -> sense -> {end}, observed {observed}')
            attached = [card[0] for card in cards for field in card[1:] if field == sense]
            self.assertCountEqual(attached, [meter, resistor],
                                  f'{path}: {observed}; sense node {sense} appears on {attached}')
            self.assertEqual(self.card_value(meter_card), 0,
                             f'{path}: {meter} expected 0 V, observed {meter_card[3]} V')
            values[resistor] = self.card_value(resistor_card)

        gain, impedance = self.board.gain, self.board.impedance_ohm
        c = (1 / gain - gain) / (2 * impedance)
        # (A - 1) / (2C), using A - 1 = (1 - gain)^2 / (2 * gain).
        line_half = (1 - gain)**2 / (4 * gain * c)
        for (prefix, section, _, _), expected in zip(
            SERIES, (self.board.loop_ohm / 2, line_half, line_half), strict=True
        ):
            plus_name, minus_name = (f'{prefix}_{side}' for side in SIDES)
            plus, minus = values[plus_name], values[minus_name]
            self.assertAlmostEqual(plus, minus, places=12,
                                   msg=f'{section} balance: {plus_name}={plus} Ω, {minus_name}={minus} Ω')
            for name in (plus_name, minus_name):
                self.assert_resistance(name, values[name], expected)
        self.assert_resistance('rline_shunt', values['rline_shunt'], 1 / c)
        return values

    def assert_resistance(self, name, measured, expected):
        self.assertAlmostEqual(measured, expected, places=12,
                               msg=f'{name}: expected {expected} Ω, observed {measured} Ω')

    def test_generated_decks_have_balanced_board_paths(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                self.check_board_path(deck)

    def test_unequal_split_with_same_loop_sum_fails(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                clean = self.check_board_path(deck)
                plus, minus = clean['rloop_plus'] + .010, clean['rloop_minus'] - .010
                self.assertAlmostEqual(plus + minus, clean['rloop_plus'] + clean['rloop_minus'], places=12)
                altered = replace_field(deck, 'rloop_plus', 3, plus)
                altered = replace_field(altered, 'rloop_minus', 3, minus)
                with self.assertRaises(AssertionError) as failure:
                    self.check_board_path(altered)
                self.assertIn(f'loop balance: rloop_plus={plus} Ω, rloop_minus={minus} Ω', str(failure.exception))
                self.check_board_path(deck)

    def test_underscore_in_board_value_fails(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                altered = replace_field(deck, 'rloop_plus', 3, '0.0_700355')
                with self.assertRaisesRegex(
                    AssertionError, r'rloop_plus: expected a numeric value, observed 0\.0_700355'
                ):
                    self.check_board_path(altered)
                self.check_board_path(deck)

    def test_balanced_but_incorrect_loop_halves_fail(self):
        expected = self.board.loop_ohm / 2
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                altered = replace_field(deck, 'rloop_plus', 3, 0.08)
                altered = replace_field(altered, 'rloop_minus', 3, 0.08)
                with self.assertRaises(AssertionError) as failure:
                    self.check_board_path(altered)
                self.assertIn(f'rloop_plus: expected {expected} Ω, observed 0.08 Ω', str(failure.exception))
                self.check_board_path(deck)

    def test_wrong_plus_output_destination_fails(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                altered = replace_field(deck, 'rline_out_plus', 2, 'clk_minus')
                with self.assertRaisesRegex(AssertionError, r'plus output-path:.*rline_out_plus .* -> clk_minus'):
                    self.check_board_path(altered)
                self.check_board_path(deck)

    def test_duplicate_after_control_block_fails(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                card, = (' '.join(c) for c in circuit_cards(deck) if c[0] == 'rloop_plus')
                _, body = deck.split('\n', 1)
                # These four occurrences are outside the active component list.
                annotated = f'{card}\n* {card}\n' + body.replace('.control\n', f'.control\n{card}\n') + card + '\n'
                self.check_board_path(annotated)
                altered = annotated.replace('.endc\n', f'.endc\n{card.upper()}\n')
                with self.assertRaisesRegex(AssertionError, r'rloop_plus: expected one card, observed 2'):
                    self.check_board_path(altered)
                self.check_board_path(deck)

    def test_sense_node_cannot_connect_to_another_component(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                sense, = (card[2] for card in circuit_cards(deck) if card[0] == 'vrloop_plus')
                altered = deck.replace('.endc\n', f'.endc\nrprobe {sense} 0 1000\n')
                with self.assertRaisesRegex(AssertionError, r'plus loop-path:.*sense node .*rprobe'):
                    self.check_board_path(altered)
                self.check_board_path(deck)
