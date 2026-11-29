# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the prescribed supply and common-mode goal of the loaded IO pads."""
from collections import Counter
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


EXPECTED_V = Decimal('0.850')
ARM_OHM = 500
SIDES = ('plus', 'minus')
SOURCE_KINDS = 'vibefgh'


def active_cards(deck, node_counts):
    from tests.test_thkox_bank_instances import IDENTIFIER, NUMBER, strip_inline_comment

    depth = 0
    control = ended = False
    cards = []
    # The first physical line is the SPICE title.
    for raw in deck.splitlines()[1:]:
        line = raw.strip().lower()
        if line.startswith(('*', '#', '//', '$')) and not line.startswith('*#'):
            continue
        line = strip_inline_comment(line)
        fields = line.split()
        if not fields:
            continue
        name = fields[0]
        if ended:
            raise ValueError(f'active text after .end: {line}')
        if control:
            if fields == ['.endc']:
                control = False
        elif fields == ['.control'] and not depth:
            control = True
        elif name == '.subckt':
            depth += 1
        elif name == '.ends' and depth:
            depth -= 1
        elif depth:
            continue
        elif fields == ['.end']:
            ended = True
        elif re.fullmatch(r'\.lib\s+"[^"]+"\s+tt', line) or re.fullmatch(rf'\.temp\s+{NUMBER}', line):
            continue
        elif (name[0] in node_counts and IDENTIFIER.fullmatch(name)
              and not line.endswith('\\')):
            cards.append(fields)
        else:
            raise ValueError(f'unsupported active card: {line}')
    if not ended:
        raise ValueError('missing active .end')
    return cards


def operand(card):
    from tests.test_thkox_bank_instances import NUMBER

    name, values = card[0], card[3:]
    assignments = Counter(value.partition('=')[0] for value in values if '=' in value)
    repeated = sorted(key for key, count in assignments.items() if count > 1)
    if repeated:
        raise ValueError(f'{name}: repeated instance parameters {", ".join(repeated)}')
    if len(values) == 1 and re.fullmatch(NUMBER, values[0]):
        try:
            return Decimal(values[0])
        except InvalidOperation:
            pass
    raise ValueError(f'{name}: expected one bare ASCII number, found {" ".join(values)!r}')


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded IO arms require kit 1.2')
class ThickOxideArmSupplyTests(unittest.TestCase):
    def setUp(self):
        from checks.models.thkox import bench
        from models.fit.thkox import inputs

        self.contracts = {p: inputs.contract(p) for p in 'np'}
        self.paths = bench.libraries(Path('libs.tech/ngspice'))

    def decks(self):
        from checks.models.thkox import loaded
        from checks.models.thkox import loaded_bench as fixture

        return {drive: fixture.output_circuit(self.paths, self.contracts, drive).deck(loaded.OP)
                for drive in (0, 1)}

    def check_deck(self, deck):
        from tests.test_thkox_bank_instances import NODE_COUNTS

        # F and H name a controlling voltage source after their two output nodes.
        node_counts = {**NODE_COUNTS, 'i': 2, 'f': 2, 'h': 2}
        cards = active_cards(deck, node_counts)
        branches = {}
        for side in SIDES:
            resistor_name = f'rarm_{side}'
            for name in (f'v{resistor_name}', resistor_name):
                candidates = [card for card in cards if card[0] == name]
                self.assertEqual(len(candidates), 1,
                                 f'{side} arm: expected one {name} card, found {len(candidates)}')
                self.assertGreaterEqual(len(candidates[0]), 3, f'{side} arm: missing {name} endpoints')
                branches[name] = candidates[0]

        arms = {}
        for side in SIDES:
            meter, resistor = (branches[f'{prefix}rarm_{side}'] for prefix in ('v', ''))
            pad, sense = meter[1:3]
            start, end = resistor[1:3]
            self.assertEqual((pad, start), (f'pad_{side}', sense),
                             f'{side} arm connection: {pad} -> {sense}, {start} -> {end}')
            attached = [card[0] for card in cards if sense in card[1:1 + node_counts[card[0][0]]]]
            self.assertCountEqual(attached, [meter[0], resistor[0]],
                                  f'{side} arm connection: sense node {sense} connects to {attached}')
            arms[side] = end

        arm = arms['plus']
        self.assertEqual(arms['minus'], arm,
                         f'minus arm connection: expected {arm}, found {arms["minus"]}')
        self.assertNotEqual(arm, '0', 'arm supply node must differ from ground')
        resistors = [card[0] for card in cards if card[0].startswith('r') and arm in card[1:3]]
        self.assertCountEqual(resistors, ['rarm_plus', 'rarm_minus'],
                              f'expected two resistive branches at {arm}, found {resistors}')
        sources = [card for card in cards
                   if card[0][0] in SOURCE_KINDS and set(card[1:3]) == {arm, '0'}]
        source_names = [card[0] for card in sources]
        self.assertEqual(len(sources), 1,
                         f'arm supply {arm} to ground: expected one source, found {len(sources)} {source_names}')
        source, = sources
        self.assertTrue(source[0].startswith('v'),
                        f'arm supply {arm}: expected an independent voltage source, found {source[0]}')

        for name, card in branches.items():
            expected = 0 if name.startswith('v') else ARM_OHM
            value = operand(card)
            self.assertEqual(value, expected, f'{name}: expected {expected}, found {value}')
        voltage = operand(source)
        if source[1] == '0':
            voltage = voltage.copy_negate()
        self.assertEqual(voltage, EXPECTED_V,
                         f'arm supply {arm} to ground: expected {EXPECTED_V:+.3f} V, found {voltage:+.3f} V')
        return source[0]

    def report_observations(self, arm_shift=0):
        from checks.models.thkox import loaded, loaded_controls
        from models.fit.thkox import inputs
        from tests.test_thkox_loaded import LoadedThickOxideTests

        output_point = LoadedThickOxideTests().output_point
        points = {}

        def acquire(circuit, analyses, executable, work, audit, state):
            drive = len(points)
            point = output_point(circuit, drive)
            # The report also scores the rounded reverse-bias reach across both states.
            point.update({'v(sink)': 0.509, 'v(feed)': 1.299})
            shifted = {'arm', 'pad_plus', 'pad_minus'}
            for node in shifted:
                point[f'v({node})'] += arm_shift
            for group in circuit.banks.values():
                for pin, net in zip(group.pins.values(), group.nets, strict=True):
                    point[f'v({pin})'] = point[f'v({net})']
            # The helper supplies currents for the ordinary branch names.
            # Derive the supply current from the signed arm currents so that
            # this acquisition also works with a renamed supply.
            (supply, start), = [(name, start) for name, (start, end) in circuit.branches.items()
                                if {start, end} == {'arm', '0'}]
            arm_current = sum(point[f'i(vrarm_{side})'] for side in SIDES)
            point[f'i({supply})'] = arm_current if start == 'arm' else -arm_current
            points[drive] = point
            return [('op', [point])]

        tables = {p: json.loads(inputs.verified(p)[inputs.frozen(p)[0]]) for p in 'np'}
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as scratch:
            root = Path(scratch)
            kit = root / 'kit'
            declaration = kit / loaded.DECLARATION
            declaration.parent.mkdir(parents=True)
            declaration.write_bytes((ROOT / loaded.DECLARATION).read_bytes())
            with (patch.object(loaded, 'solve', side_effect=acquire),
                  patch.multiple(loaded_controls, **{name: lambda *args: {} for name in
                                 ('output_faults', 'bias_faults', 'sweep_faults')})):
                report, errors = loaded.run(None, root / 'work', kit, self.paths, self.contracts,
                                            tables, lambda _: ())
        self.assertEqual(errors, [])
        self.assertEqual([(state['held_input_V'], state['state']) for state in report['loaded_states']],
                         [(0, 'positive'), (1, 'negative')])
        return report, points

    def report_disagreements(self, report, points):
        problems = []
        goal = report['project_goals']['termination_mean_V']
        if goal != float(EXPECTED_V):
            problems.append(f'termination mean goal: expected {EXPECTED_V:.3f} V, found {goal:.3f} V')
        for drive, state in enumerate(report['loaded_states']):
            point = points[drive]
            mean = (point['v(clk_plus)'] + point['v(clk_minus)']) / 2
            deviation = mean - float(EXPECTED_V)
            for name, actual, expected in (
                ('termination mean', state['termination_mean_V'], mean),
                ('termination mean deviation', state['deviations']['termination_mean_V'], deviation),
            ):
                if not math.isclose(actual, expected, rel_tol=0, abs_tol=1e-15):
                    problems.append(f'drive {drive}, {name}: expected {expected:+.9f} V, found {actual:+.9f} V')
            for side in SIDES:
                arm_current = (point[f'v(pad_{side})'] - point['v(arm)']) / ARM_OHM
                self.assertAlmostEqual(state['arm_currents'][side]['calculated_A'], arm_current, delta=1e-15,
                                       msg=f'drive {drive}, {side} arm: current from observed arm node')
        return problems

    def test_output_decks(self):
        for drive, deck in self.decks().items():
            with self.subTest(drive=drive):
                self.check_deck(deck)

    def test_report_goal_and_deviations(self):
        report, points = self.report_observations()
        problems = self.report_disagreements(report, points)
        self.assertEqual(problems, [], '\n'.join(problems))

    def test_source_rename_and_inactive_cards(self):
        for drive, deck in self.decks().items():
            with self.subTest(drive=drive):
                # Rename both the instance and its control-program current vector.
                name = self.check_deck(deck)
                escaped = re.escape(name)
                renamed, count = re.subn(rf'(?m)^{escaped}(?= )|(?<=i\(){escaped}(?=\))',
                                         f'{name}_renamed', deck, flags=re.IGNORECASE)
                self.assertEqual(count, 2)
                self.check_deck(renamed)
                _, body = renamed.split('\n', 1)
                decoy = 'vdecoy arm 0 0.900'
                body = body.replace('.control\n', f'.control\n{decoy}\n')
                body = body.replace('.end\n', f'.subckt local arm\n{decoy}\n.ends local\n.end\n')
                self.check_deck(f'{decoy}\n* {decoy}\n{body}')

    def test_source_only_fault(self):
        from checks.models.thkox import loaded_bench as fixture

        source = fixture.Circuit.source

        def changed(circuit, name, start, end, value):
            source(circuit, name, start, end, 0.900 if (start, end) == ('arm', '0') else value)

        with patch.object(fixture.Circuit, 'source', changed):
            for drive, deck in self.decks().items():
                with self.subTest(drive=drive), self.assertRaisesRegex(
                    AssertionError, r'arm supply arm to ground: expected \+0\.850 V, found \+0\.900 V'
                ):
                    self.check_deck(deck)
            # Preserve the measured drops while the observed arm voltage moves.
            report, points = self.report_observations(arm_shift=0.050)
        problems = self.report_disagreements(report, points)
        self.assertEqual(problems, [], '\n'.join(problems))

    def test_minus_arm_connection_fault(self):
        from tests.test_thkox_bank_instances import replace_card

        for drive, deck in self.decks().items():
            altered = replace_card(deck, 'rarm_minus rarm_minus_sense arm 500',
                                   'rarm_minus rarm_minus_sense core 500')
            with self.subTest(drive=drive), self.assertRaisesRegex(
                AssertionError, 'minus arm connection: expected arm, found core'
            ):
                self.check_deck(altered)

    def test_goal_only_fault(self):
        from checks.models.thkox import loaded_bench as fixture

        goal = fixture.BoardPath.goal
        with patch.object(fixture.BoardPath, 'goal', lambda board: {**goal(board), 'termination_mean_V': .900}):
            for drive, deck in self.decks().items():
                with self.subTest(drive=drive):
                    self.check_deck(deck)
            report, points = self.report_observations()
        self.assertEqual(self.report_disagreements(report, points), [
            'termination mean goal: expected 0.850 V, found 0.900 V',
            'drive 0, termination mean deviation: expected -0.042568500 V, found -0.092568500 V',
            'drive 1, termination mean deviation: expected -0.042568500 V, found -0.092568500 V',
        ])

    def test_selected_card_operands_and_counts(self):
        from tests.test_thkox_bank_instances import replace_card

        deck = self.decks()[0]
        name = self.check_deck(deck)
        source, = (line for line in deck.splitlines() if line.lower().split(maxsplit=1)[:1] == [name])
        self.check_deck(replace_card(deck, source, f'{name} 0 arm -0.85'))
        for before, after, exception, diagnostic in [
            (source, f'{name} arm 0 0.8_5', ValueError, f'{re.escape(name)}: expected one bare ASCII number'),
            (source, f'{name} arm 0 dc 0.85', ValueError, f'{re.escape(name)}: expected one bare ASCII number'),
            (source, f'{name} 0 arm 0.85', AssertionError, r'expected \+0\.850 V, found -0\.850 V'),
            ('rarm_minus rarm_minus_sense arm 500', 'rarm_minus rarm_minus_sense arm 500 tc1=0 TC1=0',
             ValueError, 'rarm_minus: repeated instance parameters tc1'),
        ]:
            with self.subTest(card=after), self.assertRaisesRegex(exception, diagnostic):
                self.check_deck(replace_card(deck, before, after))

        for card, diagnostic in [
            ('vextra arm 0 0.900', 'arm supply arm to ground: expected one source, found 2'),
            ('vextra arm 0 malformed', 'arm supply arm to ground: expected one source, found 2'),
            ('rarm_minus rarm_minus_sense arm malformed', 'minus arm: expected one rarm_minus card, found 2'),
        ]:
            with self.subTest(card=card), self.assertRaisesRegex(AssertionError, diagnostic):
                self.check_deck(deck.replace('.endc\n', f'.endc\n{card}\n'))

    def test_additional_arm_sources(self):
        from tests.test_thkox_bank_instances import replace_card

        for drive, deck in self.decks().items():
            reference, = (line for line in deck.splitlines() if line.startswith('gref_p '))
            moved_reference = reference.replace('gref_p gref_p_sense ', 'gref_p arm ', 1)
            for name, altered in [
                ('gref_p', replace_card(deck, reference, moved_reference)),
                ('iextra', deck.replace('.endc\n', '.endc\niextra arm 0 0.001\n')),
            ]:
                with self.subTest(drive=drive, source=name):
                    with self.assertRaisesRegex(
                        AssertionError, rf'arm supply arm to ground: expected one source, found 2 .*\b{name}\b'
                    ):
                        self.check_deck(altered)
                    restored = self.decks()[drive]
                    self.assertEqual(restored, deck)
                    self.check_deck(restored)
