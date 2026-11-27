# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check which guarded transistors the loaded DC fixture's ammeters serve."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import sys
import unittest

from generators.klayout import release


IDENTIFIER = re.compile(r'[a-z0-9_][a-z0-9_.-]*')
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?'
NODE_COUNTS = {'b': 2, 'e': 4, 'g': 4, 'r': 2, 'v': 2, 'x': 4}
CONTROL_COMMANDS = {'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op', 'quit'}
WRDATA = re.compile(rf'wrdata op\.dat(?: [vi]\({IDENTIFIER.pattern}\))+')
IO_SKIP = 'IO devices require their base technology'


def io_selected():
    # The IO component is owned by the thick-oxide technology declaration.
    # uses_oxide resolves that boundary without reading the device inventory.
    return release.uses_oxide(release.ROOT / 'tech', release.kit_version())


def load_tests(loader, tests, pattern):
    # Discovery omits this module at earlier releases. Explicit unittest
    # runs still report the class skip from setUpClass.
    if pattern is not None and not io_selected():
        return unittest.TestSuite()
    return tests


def strip_inline_comment(line):
    # A dollar starts a comment after whitespace or a comma. Quoted library
    # paths may contain either comment marker.
    for token in re.finditer(r"""'[^']*(?:'|$)|"[^"]*(?:"|$)|;|(?<=[\s,])\$""", line):
        if token[0] in (';', '$'):
            return line[:token.start()].rstrip()
    return line


def circuit_cards(deck, drive):
    """Read active element cards in the generated single-level deck."""
    cards = []
    control = ended = False
    # SPICE treats the first physical line as a title, regardless of its text.
    for number, raw in enumerate(deck.splitlines()[1:], 2):
        line = raw.strip().lower()
        if not line or (line.startswith(('*', '#', '//', '$')) and not line.startswith('*#')):
            continue
        if not control:
            line = strip_inline_comment(line)
            if not line:
                continue
        label = f'drive {drive}, line {number}'
        if ended:
            raise ValueError(f'{label}: active text after .end')
        if line.startswith(('+', '*#')) or line.endswith('\\'):
            raise ValueError(f'{label}: unsupported card {line!r}')
        if control:
            if line == '.endc':
                control = False
            elif line not in CONTROL_COMMANDS and not WRDATA.fullmatch(line):
                raise ValueError(f'{label}: unsupported command inside .control: {line!r}')
            continue
        if line == '.control':
            control = True
        elif line == '.end':
            ended = True
        elif re.fullmatch(r'\.lib\s+"[^"]+"\s+tt', line) or re.fullmatch(rf'\.temp\s+{NUMBER}', line):
            continue
        else:
            name, *fields = line.split()
            kind = name[0]
            if kind not in NODE_COUNTS or not IDENTIFIER.fullmatch(name):
                raise ValueError(f'{label}: unsupported card {line!r}')
            nodes = NODE_COUNTS[kind]
            values = fields[nodes:]
            if (len(fields) <= nodes or
                    not all(IDENTIFIER.fullmatch(node) for node in fields[:nodes]) or
                    (kind != 'x' and (len(values) != 1 or not re.fullmatch(
                        'v=temper' if kind == 'b' else NUMBER, values[0])))):
                raise ValueError(f'{label}: unsupported card {line!r}')
            cards.append((name, *fields))
    if control:
        raise ValueError(f'drive {drive}: missing .endc')
    if not ended:
        raise ValueError(f'drive {drive}: missing final .end')
    return cards


def expected_banks():
    # Nets are in D, G, S, B order. Populations come from the circuit
    # specification and are independent of the ammeter current divisors.
    banks = {
        'ref_n': ('n', ('ref_n', 'ref_n', '0', '0'), 1),
        'ref_p': ('p', ('ref_p', 'ref_p', 'raw', 'raw'), 1),
        'mirror_n': ('n', ('sink', 'ref_n', '0', '0'), 128),
        'mirror_p': ('p', ('feed', 'ref_p', 'raw', 'raw'), 128),
    }
    for side, other, gate in [('plus', 'minus', 'drive'), ('minus', 'plus', 'complement')]:
        latch, buffer, pad = (f'{node}_{side}' for node in ('latch', 'buffer', 'pad'))
        banks.update({
            f'latch_n_{side}': ('n', (latch, gate, '0', '0'), 8),
            f'latch_p_{side}': ('p', (latch, f'latch_{other}', 'raw', 'raw'), 1),
            f'buffer_n_{side}': ('n', (buffer, latch, '0', '0'), 2),
            f'buffer_p_{side}': ('p', (buffer, latch, 'raw', 'raw'), 2),
            f'steer_n_{side}': ('n', (pad, buffer, 'sink', '0'), 64),
            f'steer_p_{side}': ('p', (pad, buffer, 'feed', 'raw'), 64),
        })
    return banks


def fixture_connections():
    connections = {
        'btemp': ('celsius', '0'),
        'vraw': ('raw', '0'),
        'vcore': ('core', '0'),
        'varm': ('arm', '0'),
        'einput': ('drive', '0', 'core', '0'),
        'ecomplement': ('complement', '0', 'core', 'drive'),
    }
    # Each reference source and resistor has a separate series ammeter.
    series = {
        'gref_n': ('raw', 'ref_n'),
        'gref_p': ('ref_p', '0'),
        'rline_shunt': ('line_plus', 'line_minus'),
        'r100': ('clk_plus', 'clk_minus'),
    }
    for side in ('plus', 'minus'):
        series.update({
            f'rarm_{side}': (f'pad_{side}', 'arm'),
            f'rloop_{side}': (f'pad_{side}', f'land_{side}'),
            f'rline_in_{side}': (f'land_{side}', f'line_{side}'),
            f'rline_out_{side}': (f'line_{side}', f'clk_{side}'),
        })
    for name, (start, end) in series.items():
        sense = f'{name}_sense'
        connections[f'v{name}'] = (start, sense)
        connections[name] = (sense, end, 'core', '0') if name.startswith('g') else (sense, end)
    return connections


def trace_meters(banks, terminals, cards, names, drive):
    voltages = {card[0]: card[1:] for card in cards
                if card[0].startswith('v') and names[card[0]] == 1}
    pins, meters, problems = {}, set(), []
    for bank, (polarity, nets, _) in banks.items():
        external = dict(zip('dgsb', nets, strict=True))
        pins[bank] = []
        for terminal in terminals[polarity]:
            pin = f'{bank}_{terminal}'
            meter = f'v{pin}'
            meters.add(meter)
            label = f'drive {drive}, {bank}.{terminal.upper()} ({meter})'
            if names[meter] != 1:
                problems.append(f'{label}: expected 1 ammeter card, found {names[meter]}')
                continue
            start, end, value = voltages[meter]
            if (start, end) != (external[terminal], pin) or Decimal(value) != 0:
                problems.append(f'{label}: expected {external[terminal]} -> {pin} at 0 V, '
                                f'found {start} -> {end} at {value} V')
            pins[bank].append(end)
    return {bank: tuple(nodes) for bank, nodes in pins.items()}, meters, problems


def compare_deck(deck, drive, contracts):
    cards = circuit_cards(deck, drive)
    names = Counter(card[0] for card in cards)
    banks = expected_banks()
    terminals = {p: tuple(pin['name'].lower() for pin in contract['terminals'])
                 for p, contract in contracts.items()}
    pins, meters, problems = trace_meters(banks, terminals, cards, names, drive)
    if problems:
        return {}, problems

    owners = {node: (bank, terminal) for bank, nodes in pins.items()
              for node, terminal in zip(nodes, terminals[banks[bank][0]], strict=True)}
    banks_by_pins = {nodes: bank for bank, nodes in pins.items()}
    arguments = {}
    for polarity, contract in contracts.items():
        parameters = contract['parameters']
        arguments[polarity] = (contract['spice_wrapper'].lower(), f"w={parameters['W']['max']}n",
                              f"l={min(parameters['L']['values'])}n", 'nf=1', 'm=1')

    populations = dict.fromkeys(banks, 0)
    connections = fixture_connections()
    for name, *fields in cards:
        kind = name[0]
        nodes = tuple(fields[:NODE_COUNTS[kind]])
        label = f'drive {drive}, {name}'
        if kind != 'x':
            if name in meters:
                continue
            if connections.get(name) != nodes:
                problems.append(f'{label}: unsupported {kind.upper()} card connections {" ".join(nodes)}')
            if names[name] > 1:
                problems.append(f'{label}: duplicate active card ({names[name]} copies)')
            for node in nodes:
                if node in owners:
                    bank, terminal = owners[node]
                    problems.append(f'{label}: {bank}.{terminal.upper()} private pin {node} '
                                    'also connects to a non-meter element')
            continue

        bank = banks_by_pins.get(nodes)
        if bank is None:
            connected = Counter(owners[node][0] for node in nodes if node in owners)
            if not connected:
                polarity = 'p' if fields[4] == arguments['p'][0] else 'n'
                assignments = ', '.join(f'{pin.upper()}={node}' for pin, node in
                                        zip(terminals[polarity], nodes, strict=True))
                problems.append(f'{label}: all terminals outside metered pins ({assignments})')
                continue
            # Use the bank with the most connected pins to locate each bad terminal.
            bank = connected.most_common(1)[0][0]
            for terminal, node, expected in zip(terminals[banks[bank][0]], nodes, pins[bank], strict=True):
                if node == expected:
                    continue
                if node in owners:
                    other, other_terminal = owners[node]
                    fault = 'split across banks' if other != bank else 'wrong terminal order'
                    observed = f'{node} ({other}.{other_terminal.upper()})'
                else:
                    fault, observed = 'outside metered pins', node
                problems.append(f'{label}: {bank}.{terminal.upper()} {fault}, '
                                f'expected {expected}, found {observed}')
            continue

        populations[bank] += 1
        label = f'drive {drive}, {bank} ({name})'
        if names[name] > 1:
            problems.append(f'{label}: duplicate active card ({names[name]} copies)')
        expected = arguments[banks[bank][0]]
        actual = tuple(fields[len(nodes):])
        if actual != expected:
            parameter_counts = Counter(argument.partition('=')[0] for argument in actual[1:])
            repeated = sorted(key.upper() for key, count in parameter_counts.items() if count > 1)
            if repeated:
                problems.append(f'{label}: duplicate device parameters {", ".join(repeated)}')
            else:
                problems.append(f'{label}: expected {" ".join(expected)}, found {" ".join(actual)}')

    for bank, (_, _, count) in banks.items():
        if populations[bank] != count:
            problems.append(f'drive {drive}, {bank}: population expected {count}, found {populations[bank]}')
    return populations, problems


def replace_card(deck, original, changed):
    return deck.replace(f'\n{original}\n', f'\n{changed}\n', 1)


class ThickOxideBankInstances(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not io_selected():
            raise unittest.SkipTest(IO_SKIP)

        from checks.models.thkox import bench, loaded
        from checks.models.thkox import loaded_bench as fixture

        contracts = release.device_contracts()
        cls.contracts = {p: contracts[f'{p}fet_thkox'] for p in 'np'}
        # Use the installed check's deck shape. The library paths are card
        # text only, so this runs without building or reading the libraries.
        paths = bench.libraries(Path('libs.tech/ngspice'))
        cls.decks = {drive: fixture.output_circuit(paths, cls.contracts, drive).deck(loaded.OP)
                     for drive in (0, 1)}

    def compare(self, deck, drive):
        return compare_deck(deck, drive, self.contracts)

    def assert_clean(self, drive):
        _, problems = self.compare(self.decks[drive], drive)
        self.assertEqual(problems, [], '\n'.join(problems))

    def last_call(self, deck, bank):
        polarity = expected_banks()[bank][0]
        pins = [f"{bank}_{pin['name'].lower()}" for pin in self.contracts[polarity]['terminals']]
        for line in reversed(deck.splitlines()):
            fields = line.lower().split()
            if fields and fields[0].startswith('x') and fields[1:5] == pins:
                return line
        self.fail(f'expected a call on {bank} pins')

    def test_actual_output_decks(self):
        problems = [problem for drive, deck in self.decks.items()
                    for problem in self.compare(deck, drive)[1]]
        self.assertEqual(problems, [], '\n'.join(problems))

    def test_instance_names_and_card_order_do_not_assign_banks(self):
        lines = self.decks[0].splitlines()
        indices = [i for i, line in enumerate(lines) if line.lstrip().lower().startswith('x')]
        renamed = [f'xunit_{i} ' + lines[j].split(maxsplit=1)[1] for i, j in enumerate(reversed(indices))]
        for index, line in zip(indices, renamed, strict=True):
            lines[index] = line
        # A card-shaped title or comment must not be counted as an instance.
        lines[0] = renamed[0]
        lines.insert(1, '* ' + renamed[0])
        lines[indices[0] + 1] += ' ; ' + renamed[0]
        self.assertEqual(self.compare('\n'.join(lines), 0), self.compare(self.decks[0], 0))

    def test_whole_unit_redirection(self):
        for drive, deck in self.decks.items():
            with self.subTest(drive=drive):
                target = self.last_call(deck, 'steer_n_plus')
                name, *fields = target.split()
                moved = ' '.join([name, *(node.lower().replace('_plus_', '_minus_') for node in fields[:4]),
                                  *fields[4:]])
                _, problems = self.compare(replace_card(deck, target, moved), drive)
                self.assertEqual(problems, [
                    f'drive {drive}, steer_n_plus: population expected 64, found 63',
                    f'drive {drive}, steer_n_minus: population expected 64, found 65',
                ])
                self.assert_clean(drive)

    def test_mixed_gate(self):
        deck = self.decks[0]
        target = self.last_call(deck, 'steer_n_plus')
        fields = target.split()
        fields[2] = 'steer_n_minus_g'
        _, problems = self.compare(replace_card(deck, target, ' '.join(fields)), 0)
        self.assertEqual(problems, [
            f'drive 0, {fields[0].lower()}: steer_n_plus.G split across banks, '
            'expected steer_n_plus_g, found steer_n_minus_g (steer_n_minus.G)',
            'drive 0, steer_n_plus: population expected 64, found 63',
        ])
        self.assert_clean(0)

    def test_extra_call_after_control(self):
        deck = self.decks[1]
        target = self.last_call(deck, 'steer_n_minus')
        names = {card[0] for card in circuit_cards(deck, 1)}
        extra_name = 'xextra'
        while extra_name in names:
            extra_name += '_'
        extra = extra_name + ' ' + target.split(maxsplit=1)[1]
        _, problems = self.compare(deck.replace('.endc\n', f'.endc\n{extra}\n'), 1)
        self.assertEqual(problems, ['drive 1, steer_n_minus: population expected 64, found 65'])
        self.assert_clean(1)

    def test_pin_identity_and_meter_direction_on_tied_nets(self):
        deck = self.decks[0]
        ref_call = self.last_call(deck, 'ref_n')
        swapped = ref_call.split()
        swapped[3], swapped[4] = swapped[4], swapped[3]
        steer_call = self.last_call(deck, 'steer_n_plus')
        outside = steer_call.split()
        outside[2] = 'buffer_plus'
        for before, after, diagnostic in [
            ('vref_n_s 0 ref_n_s 0', 'vref_n_s ref_n_s 0 0', 'ref_n.S (vref_n_s): expected 0 -> ref_n_s'),
            ('vref_n_s 0 ref_n_s 0', 'vref_n_s 0 ref_n_s 1', 'ref_n.S (vref_n_s): expected 0 -> ref_n_s'),
            ('vref_n_s 0 ref_n_s 0', 'vref_n_s 0 ref_n_b 0', 'ref_n.S (vref_n_s): expected 0 -> ref_n_s'),
            ('vref_n_g ref_n ref_n_g 0', 'vref_n_g drive ref_n_g 0',
             'ref_n.G (vref_n_g): expected ref_n -> ref_n_g'),
            (ref_call, ' '.join(swapped), 'ref_n.S wrong terminal order'),
            (steer_call, ' '.join(outside), 'steer_n_plus.G outside metered pins'),
        ]:
            with self.subTest(after=after):
                _, problems = self.compare(replace_card(deck, before, after), 0)
                self.assertTrue(any(diagnostic in problem for problem in problems), problems)
                self.assert_clean(0)

    def test_each_call_has_the_bank_device_and_unit_geometry(self):
        deck = self.decks[0]
        target = self.last_call(deck, 'ref_n')
        name = target.split()[0].lower()
        parameters = self.contracts['n']['parameters']
        wrong_args = (self.contracts['p']['spice_wrapper'], f"w={parameters['W']['min']}n",
                      f"l={max(parameters['L']['values'])}n", 'nf=2', 'm=2')
        for index, wrong in enumerate(wrong_args, 5):
            with self.subTest(argument=wrong):
                fields = target.split()
                fields[index] = wrong
                _, problems = self.compare(replace_card(deck, target, ' '.join(fields)), 0)
                problem, = problems
                self.assertIn(f'drive 0, ref_n ({name}): expected', problem)
                self.assertIn(wrong, problem.split(', found ')[1].split())
                self.assert_clean(0)

        with self.subTest(argument='repeated W and L'):
            repeated = ' '.join(target.split()[6:8])
            _, problems = self.compare(replace_card(deck, target, f'{target} {repeated}'), 0)
            self.assertEqual(problems, [f'drive 0, ref_n ({name}): duplicate device parameters L, W'])
            self.assert_clean(0)

    def test_active_names_are_unique_before_lookup(self):
        deck = self.decks[0]
        meter, = (line for line in deck.splitlines() if line.startswith('vref_n_d '))
        call = self.last_call(deck, 'ref_n')
        name = call.split()[0].lower()
        for card, diagnostic in [
            (meter, 'drive 0, ref_n.D (vref_n_d): expected 1 ammeter card, found 2'),
            (call, f'drive 0, ref_n ({name}): duplicate active card (2 copies)'),
        ]:
            with self.subTest(card=card):
                _, problems = self.compare(deck.replace('.endc\n', f'.endc\n{card.upper()}\n'), 0)
                self.assertIn(diagnostic, problems)
                self.assert_clean(0)

    def test_unsupported_circuit_forms_are_refused(self):
        deck = self.decks[0]
        for card in ('.subckt nested d g s b', '.include "other.cir"', '+ m=2', 'mraw d g s b nfet_thkox'):
            with self.subTest(card=card):
                with self.assertRaisesRegex(ValueError, 'drive 0, line .*unsupported card'):
                    self.compare(deck.replace('.end\n', f'{card}\n.end\n'), 0)
                self.assert_clean(0)
        with self.assertRaisesRegex(ValueError, 'drive 0, line .*active text after .end'):
            self.compare(deck + 'vextra drive 0 0\n', 0)
        self.assert_clean(0)

    def test_non_control_cards_inside_control_are_refused(self):
        for drive, deck in self.decks.items():
            line = deck.splitlines().index('.endc') + 1
            call = self.last_call(deck, 'steer_n_plus')
            for card in (call, 'ireview pad_plus 0 1', 'op; run'):
                with self.subTest(drive=drive, card=card):
                    diagnostic = f"drive {drive}, line {line}: unsupported command inside .control: {card.lower()!r}"
                    with self.assertRaisesRegex(ValueError, re.escape(diagnostic)):
                        self.compare(deck.replace('.endc\n', f'{card}\n.endc\n'), drive)
                    self.assert_clean(drive)

    def test_non_fixture_connections_are_refused(self):
        for drive, deck in self.decks.items():
            reference, = (line for line in deck.splitlines() if line.startswith('gref_n '))
            after_control = '.endc\n'
            for original, card in (
                (None, 'greview pad_plus 0 core 0 1'),
                (None, 'vreview pad_plus 0 1'),
                (reference, reference.replace(' core ', ' drive ')),
            ):
                with self.subTest(drive=drive, card=card):
                    fault = (replace_card(deck, original, card) if original else
                             deck.replace(after_control, f'{after_control}{card}\n'))
                    name, *nodes, _ = card.split()
                    _, problems = self.compare(fault, drive)
                    self.assertEqual(problems, [
                        f'drive {drive}, {name}: unsupported {name[0].upper()} card connections {" ".join(nodes)}',
                    ])
                    self.assert_clean(drive)

    def test_release_11_discovery_leaves_device_contracts_unopened(self):
        probe = """
from importlib import import_module
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

root = Path.cwd()
reading_selection = False
blocked = []

def guard_inputs(event, args):
    if event != 'open' or not isinstance(args[0], (str, bytes)):
        return
    path = Path(os.fsdecode(args[0])).resolve()
    if reading_selection and path in (root / 'tech/kit.json', root / 'tech/thkox.json'):
        return
    if path.is_relative_to(root / 'devices') or path.is_relative_to(root / 'tech'):
        blocked.append(path.relative_to(root))
        raise PermissionError(f'fixture input is unreadable: {blocked[-1]}')

sys.addaudithook(guard_inputs)
from generators.klayout import release

filename, skip_reason = sys.argv[1:]
module = 'tests.' + Path(filename).stem
check = unittest.TestCase()
with patch.object(release, 'kit_version', return_value=(1, 1)):
    import_module(module)
    reading_selection = True
    loader = unittest.TestLoader()
    suite = loader.discover('tests', pattern=filename, top_level_dir='.')
    check.assertEqual(blocked, [])
    check.assertEqual(loader.errors, [])
    check.assertEqual(suite.countTestCases(), 0)
    result = unittest.TestResult()
    loader.loadTestsFromName(module).run(result)
    check.assertEqual(blocked, [])
    check.assertEqual(result.errors, [])
    check.assertEqual(result.testsRun, 0)
    check.assertEqual([reason for _, reason in result.skipped], [skip_reason])
"""
        result = subprocess.run([sys.executable, '-B', '-c', probe, Path(__file__).name, IO_SKIP],
                                cwd=release.ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
