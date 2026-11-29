# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the current paths in the generated single-device unloaded IO bench."""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


# The installed fixture emits decimal literals and nanometre dimensions.
UNSIGNED = r'(?:0|[1-9][0-9]*)'
DECIMAL = UNSIGNED + r'(?:\.[0-9]+)?'
VOLTAGE = '-?' + DECIMAL
ARGUMENTS = {'w': DECIMAL + 'n', 'l': DECIMAL + 'n', 'nf': UNSIGNED, 'm': UNSIGNED}
RAILS = {'ground': '0', 'VDDIO': 'vddio'}


def read_cards(text, contract):
    """Collect active cards before inspecting the instance or voltage sources."""
    pins = [terminal['name'].lower() for terminal in contract['terminals']]
    names = ['xdut', *('v' + pin for pin in pins)]
    polarity = contract['polarity']
    occurrences = defaultdict(list)
    in_control = False
    for line in text.splitlines()[1:]:
        fields = line.split()
        if not fields or fields[0].startswith('*'):
            continue
        name = fields[0].lower()
        if name == '.endc':
            in_control = False
        elif in_control:
            continue
        elif name == '.control':
            in_control = True
        elif name == '.end':
            break
        elif name.startswith('+'):
            raise ValueError(f'{polarity} unexpected continuation card')
        elif name in names:
            occurrences[name].append(fields)

    counts = [f'{name} has {len(occurrences[name])} active cards'
              for name in names if len(occurrences[name]) != 1]
    if counts:
        raise ValueError(f'{polarity} requires one of each card: ' + ', '.join(counts))
    cards = {name: occurrences[name][0] for name in names}
    call = cards['xdut']
    if call[1:6] != [*pins, contract['spice_wrapper']]:
        raise ValueError(f'{polarity} Xdut requires the guarded wrapper and ordered D/G/S/B pins')
    arguments = {}
    for token in call[6:]:
        key, _, value = token.partition('=')
        if key in arguments:
            raise ValueError(f'{polarity} Xdut repeated {key} parameter')
        if key not in ARGUMENTS or not re.fullmatch(ARGUMENTS[key], value):
            raise ValueError(f'{polarity} Xdut invalid parameter {token!r}')
        arguments[key] = value
    if arguments.keys() != ARGUMENTS.keys():
        raise ValueError(f'{polarity} Xdut requires w/l/nf/m parameters')
    for name in names[1:]:
        card = cards[name]
        sense = name in ('vs', 'vb')
        if len(card) != 4 or (not sense and not re.fullmatch(VOLTAGE, card[3])):
            operand = 'voltage' if sense else 'decimal voltage'
            raise ValueError(f'{polarity} {card[0]} requires two nodes and one {operand}')
    return cards


def meter_errors(cards, contract):
    rail = RAILS[contract['layout']['source_and_body_net']]
    polarity = contract['polarity']
    errors = []
    for terminal, node in zip(contract['terminals'], cards['xdut'][1:5], strict=True):
        pin = terminal['name'].lower()
        name, positive, returned, volts = cards['v' + pin]
        if positive != node:
            errors.append(f'{polarity} {name} expected positive node {node}, got {positive}')
        if returned != rail:
            errors.append(f'{polarity} {name} expected return {rail}, got {returned}')
        if pin in ('s', 'b') and volts != '0':
            # A milli suffix scales the voltage without changing whether it is zero.
            if not re.fullmatch(VOLTAGE + 'm?', volts) or Decimal(volts.removesuffix('m')).is_zero():
                errors.append(f"{polarity} {name} unsupported voltage spelling {volts!r}, expected '0'")
            else:
                errors.append(f'{polarity} {name} expected zero volts, got {volts}')
    return errors


def replace_card(text, card, replacement):
    """Edit one full card in a clean generated deck."""
    old = '\n' + ' '.join(card) + '\n'
    if text.count(old) != 1:
        raise AssertionError(f'expected one card {card[0]}')
    return text.replace(old, '\n' + replacement, 1)


def reroute(text, card, node):
    name, positive, _, volts = card
    return replace_card(text, card, f'{name} {positive} {node} {volts}\n')


def terminal_voltages(cards, contract):
    """Solve the ideal source equations for the clean and singly rerouted decks."""
    meters = {card[1]: card[2:] for name, card in cards.items() if name != 'xdut'}
    rails = {'0': Decimal(0), 'vddio': Decimal(str(contract['bench']['supply_V']))}

    def voltage(node):
        if node in rails:
            return rails[node]
        returned, bias = meters[node]
        return voltage(returned) + Decimal(bias)

    return tuple(voltage(node) for node in cards['xdut'][1:5])


def signed_readings(cards, dut_currents):
    """Balance the branch currents for a single reroute, then apply -i(Vpin)."""
    branches = {pin: -amps for pin, amps in dut_currents.items()}
    for name, card in cards.items():
        if name != 'xdut':
            _, pin, returned, _ = card
            if returned in branches:
                branches[returned] -= dut_currents[pin]
    return {pin: -amps for pin, amps in branches.items()}


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the 1.2 IO device contracts')
class BiasMeterReturns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import bench
        from models.fit.thkox import inputs, nominal

        cls.fixtures = {}
        for member in 'np':
            contract = inputs.contract(member)
            oxide, *_ = nominal.target(member)
            devices = bench.circuit(contract, 1000.0, 180, bench.libraries(Path('lib')))
            cls.fixtures[member] = bench.deck(contract, devices, oxide), contract

    def test_generated_fixture(self):
        for text, contract in self.fixtures.values():
            with self.subTest(polarity=contract['polarity']):
                self.assertEqual(meter_errors(read_cards(text, contract), contract), [])

    def test_single_return_edits(self):
        for member, (text, contract) in self.fixtures.items():
            clean = read_cards(text, contract)
            rail = RAILS[contract['layout']['source_and_body_net']]
            nominal = terminal_voltages(clean, contract)
            # Distinct, balanced DUT currents in microamps.
            sign = 1 if member == 'n' else -1
            dut = {pin: sign * Decimal(value)
                   for pin, value in zip('dgsb', ('300', '0.01', '-300.03', '0.02'), strict=True)}
            self.assertEqual(signed_readings(clean, dut), dut)
            for source, returned in [('vd', 's'), ('vd', 'b'), ('vg', 's')]:
                with self.subTest(polarity=contract['polarity'], source=source, returned=returned):
                    original = clean[source]
                    edited = read_cards(reroute(text, original, returned), contract)
                    expected = {**clean, source: [*original[:2], returned, original[3]]}
                    self.assertNotEqual(original[2], returned)
                    self.assertEqual(edited, expected)
                    self.assertEqual(terminal_voltages(edited, contract), nominal)
                    self.assertEqual(meter_errors(edited, contract), [
                        f"{contract['polarity']} {original[0]} expected return {rail}, got {returned}",
                    ])
                    if source == 'vd':
                        self.assertEqual(signed_readings(edited, dut), {
                            **dut, returned: dut[returned] + dut['d'],
                        })

    def test_positive_ends_and_zero_volt_meters(self):
        for text, contract in self.fixtures.values():
            clean = read_cards(text, contract)
            polarity = contract['polarity']
            for key in ('vd', 'vg', 'vs', 'vb'):
                card = clean[key]
                name, pin, returned, volts = card
                with self.subTest(polarity=polarity, source=name):
                    fault = replace_card(text, card, f'{name} wrong {returned} {volts}\n')
                    self.assertEqual(meter_errors(read_cards(fault, contract), contract), [
                        f'{polarity} {name} expected positive node {pin}, got wrong',
                    ])
            for key in ('vs', 'vb'):
                card = clean[key]
                name, pin, returned, _ = card
                for volts, diagnosis in [
                    ('0.0', "unsupported voltage spelling '0.0', expected '0'"),
                    ('0e0', "unsupported voltage spelling '0e0', expected '0'"),
                    ('-0', "unsupported voltage spelling '-0', expected '0'"),
                    ('1m', 'expected zero volts, got 1m'),
                    ('0.001', 'expected zero volts, got 0.001'),
                    ('0.1', 'expected zero volts, got 0.1'),
                ]:
                    with self.subTest(polarity=polarity, source=name, volts=volts):
                        fault = replace_card(text, card, f'{name} {pin} {returned} {volts}\n')
                        self.assertEqual(meter_errors(read_cards(fault, contract), contract), [
                            f'{polarity} {name} {diagnosis}',
                        ])
            self.assertEqual(meter_errors(read_cards(text, contract), contract), [])

    def test_active_card_counts(self):
        text, contract = self.fixtures['n']
        clean = read_cards(text, contract)
        for name, card in clean.items():
            line = ' '.join(card) + '\n'
            missing = replace_card(text, card, '')
            active = replace_card(text, card, line + line)
            with self.subTest(card=name, location='active'):
                with self.assertRaisesRegex(ValueError, f'{name} has 2 active cards'):
                    read_cards(active, contract)
            for location, decoy in [
                ('title', lambda deck: line + deck.split('\n', 1)[1]),
                ('comment', lambda deck: deck.replace('\n.control\n', '\n  * ' + line + '.control\n')),
                ('control', lambda deck: deck.replace('\n.control\n', '\n.control\n' + line)),
                ('after end', lambda deck: deck + line),
            ]:
                with self.subTest(card=name, location=location):
                    self.assertEqual(read_cards(decoy(text), contract), clean)
                    with self.assertRaisesRegex(ValueError, f'{name} has 0 active cards'):
                        read_cards(decoy(missing), contract)

    def test_emitted_operand_syntax(self):
        text, contract = self.fixtures['n']
        clean = read_cards(text, contract)
        call = clean['xdut']
        reordered = ' '.join([call[0], call[2], call[1], *call[3:]]) + '\n'
        with self.assertRaisesRegex(ValueError, 'ordered D/G/S/B pins'):
            read_cards(replace_card(text, call, reordered), contract)
        for index, token in [
            (6, 'w=1_000n'), (6, 'w=１０００n'), (6, 'w=+1000n'), (6, 'w=1u'),
            (7, 'l=180'), (7, 'l=180N'), (8, 'nf=1.0'), (9, 'm=1e0'),
        ]:
            with self.subTest(token=token):
                edited = [*call[:index], token, *call[index + 1:]]
                with self.assertRaisesRegex(ValueError, 'Xdut invalid parameter'):
                    read_cards(replace_card(text, call, ' '.join(edited) + '\n'), contract)
        for token in call[6:]:
            with self.subTest(repeated=token):
                edited = ' '.join([*call, token])
                with self.assertRaisesRegex(ValueError, 'Xdut repeated'):
                    read_cards(replace_card(text, call, edited + '\n'), contract)
        continued = ' '.join(call) + '\n+ ' + call[6] + '\n'
        with self.assertRaisesRegex(ValueError, 'unexpected continuation card'):
            read_cards(replace_card(text, call, continued), contract)
        for token in ('DC 0.1', '+0.1', '.1', '0.1V', '1e-1', '0.1_0', '０.１', 'NaN'):
            with self.subTest(token=token):
                card = clean['vd']
                edited = ' '.join([*card[:3], token]) + '\n'
                with self.assertRaisesRegex(ValueError, 'Vd requires two nodes and one decimal voltage'):
                    read_cards(replace_card(text, card, edited), contract)
