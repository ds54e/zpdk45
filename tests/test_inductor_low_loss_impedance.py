# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the voltage and current operands of the installed low-loss AC output."""

from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
NAME = r'[a-z][a-z0-9_]*'
NODE = rf'(?:0|{NAME})'
NUMBER = r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?'
SOURCE = re.compile(
    rf'Iprobe 0 (?P<port>{NAME}) DC 0 AC (?P<ac>{NUMBER})'
    rf' PULSE\(0 (?P<pulse>{NUMBER}(?: {NUMBER}){{5}})\)'
)
ELEMENT = re.compile(rf'(?:Rseries|Lcoil|Cideal) ({NODE}) ({NODE}) ({NUMBER})')
SETUP = re.compile(rf'\.temp ({NUMBER})|\.options reltol=({NUMBER}) vntol=({NUMBER}) abstol=({NUMBER})')
AC = re.compile(rf'ac lin [1-9][0-9]* ({NUMBER}) ({NUMBER})')
TRAN = re.compile(rf'tran ({NUMBER}) ({NUMBER}) ({NUMBER}) ({NUMBER})')
LET = re.compile(rf'let ({NAME}) = (mag\(v\(({NODE})\)\)/({NUMBER}))')
WRITE = re.compile(rf'wrdata impedance\.dat ({NAME})')


def finite_decimal(text):
    try:
        number = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f'invalid decimal number {text!r}') from error
    if not isfinite(float(number)):
        raise ValueError(f'nonfinite number {text!r}')
    return number


def circuit_and_control(deck):
    """Collect top-level cards through .end and commands through .endc."""
    cards, commands = [], []
    in_control = seen_control = False
    for line in deck.split('\n')[1:]:
        card = line.strip(' \t\r')
        if not card or card.startswith('*'):
            continue
        if in_control:
            if card == '.endc':
                in_control = False
            else:
                commands.append(card)
        elif card == '.control' and not seen_control:
            in_control = seen_control = True
        elif card == '.end':
            return cards, commands
        else:
            cards.append(card)
    raise ValueError('expected .end outside the control block')


def only(items, label):
    if len(items) != 1:
        raise ValueError(f'expected one {label}, found {len(items)}')
    return items[0]


def active_commands(commands):
    for command in commands:
        if command == 'quit':
            break
        yield command


def source_operands(cards, source):
    match = SOURCE.fullmatch(source)
    if not match or match['port'] == 'gnd':
        raise ValueError(f'invalid top-level probe source {source!r}')
    ac = finite_decimal(match['ac'])
    if ac <= 0 or float(ac) == 0:
        raise ValueError(f'source AC amplitude must be positive, observed {match["ac"]} A')
    # The other circuit values are read only to check their literal form.
    for value in match['pulse'].split():
        finite_decimal(value)
    nodes = {match['port']}
    for card in cards:
        if card == source:
            continue
        if element := ELEMENT.fullmatch(card):
            nodes.update(element.group(1, 2))
            finite_decimal(element[3])
        elif setup := SETUP.fullmatch(card):
            for value in filter(None, setup.groups()):
                finite_decimal(value)
        else:
            raise ValueError(f'unsupported low-loss circuit card {card!r}')
    return match['port'], match['ac'], ac, nodes


def saved_divisor(commands, write, port, nodes):
    single_scale = on_ac_plot = False
    definitions = {}
    for command in commands:
        if command == 'set wr_singlescale':
            single_scale = True
        elif command == 'set numdgt=16':
            continue
        elif (analysis := AC.fullmatch(command)) or (analysis := TRAN.fullmatch(command)):
            for value in analysis.groups():
                finite_decimal(value)
            on_ac_plot = command.startswith('ac ')
            definitions.clear()
        elif assignment := LET.fullmatch(command):
            name, expression, node, divisor = assignment.groups()
            if name in nodes or name in {'all', 'frequency', 'time'}:
                raise ValueError(f'saved quantity: {name!r} must be a local vector')
            definitions[name] = (expression, node, divisor, finite_decimal(divisor))
        elif command == write:
            match = WRITE.fullmatch(command)
            definition = definitions.get(match[1]) if match else None
            if not on_ac_plot or definition is None:
                raise ValueError(f'saved quantity: {command!r} needs a local vector defined in the active AC plot')
            expression, node, divisor_text, divisor = definition
            if node != port:
                raise ValueError(f'saved quantity: expected mag(v({port})), observed {expression!r}')
            if not single_scale:
                raise ValueError('impedance write needs a single frequency scale')
            observed = divisor_text, divisor
        elif command.startswith('let '):
            raise ValueError(f'saved quantity: unsupported assignment {command!r}')
        else:
            raise ValueError(f'unsupported low-loss control command {command!r}')
    return observed


def check_impedance(path):
    cards, commands = circuit_and_control(path.read_bytes().decode())
    commands = list(active_commands(commands))
    source = only([card for card in cards if card[0] in 'Ii'], 'top-level current source')
    write = only([command for command in commands
                  if command.lower().split()[:2] == ['wrdata', 'impedance.dat']],
                 'active impedance write')
    port, ac_text, ac, nodes = source_operands(cards, source)
    divisor_text, divisor = saved_divisor(commands, write, port, nodes)
    if divisor != ac:
        raise ValueError(f'normalization: source AC amplitude {ac_text} A, saved divisor {divisor_text} A')


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class LowLossImpedanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        kit = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=scratch)))
        generate(kit)
        cls.path = install(kit) / 'sim/low-loss.cir'
        cls.installed = cls.path.read_bytes()

    def replace(self, old, new, deck=None):
        deck = self.installed if deck is None else deck
        self.assertEqual(deck.count(old), 1, old)
        return deck.replace(old, new)

    def check_control(self, deck, diagnostic=None):
        self.assertNotEqual(deck, self.installed)
        try:
            self.path.write_bytes(deck)
            if diagnostic is None:
                check_impedance(self.path)
            else:
                with self.assertRaisesRegex(ValueError, diagnostic):
                    check_impedance(self.path)
        finally:
            self.path.write_bytes(self.installed)
        self.assertEqual(self.path.read_bytes(), self.installed)
        check_impedance(self.path)

    def test_installed_impedance_uses_observed_drive(self):
        check_impedance(self.path)

    def test_divisor_only_fault(self):
        self.check_control(self.replace(b'/1e-06\n', b'/5e-07\n'),
                           r'normalization: source AC amplitude 1e-06 A, saved divisor 5e-07 A')

    def test_source_only_fault(self):
        self.check_control(self.replace(b' AC 1e-06 ', b' AC 2e-06 '),
                           r'normalization: source AC amplitude 2e-06 A, saved divisor 1e-06 A')

    def test_saved_quantity_with_correct_decoy(self):
        write = b'wrdata impedance.dat z\n'
        for replacement in (b'wrdata impedance.dat v(p)\n',
                            b'let other = mag(v(mid))/1e-06\nwrdata impedance.dat other\n'):
            with self.subTest(replacement=replacement):
                self.check_control(self.replace(write, replacement), r'saved quantity:')

    def test_consistent_changes_preserve_normalization(self):
        renamed = self.replace(b'let z = ', b'let magnitude = ')
        self.check_control(self.replace(b'wrdata impedance.dat z\n', b'wrdata impedance.dat magnitude\n', renamed))
        increased = self.replace(b' AC 1e-06 ', b' AC 2e-06 ')
        self.check_control(self.replace(b'/1e-06\n', b'/0.000002\n', increased))

    def test_write_reads_the_current_definition_in_the_active_plot(self):
        assignment = b'let z = mag(v(p))/1e-06\n'
        write = b'wrdata impedance.dat z\n'
        for replacement in (write + assignment, b'* ' + assignment + write,
                            assignment + b'ac lin 3 1e9 2e9\n' + write,
                            assignment + b'tran 1e-12 1e-9 0 1e-12\n' + write):
            with self.subTest(replacement=replacement):
                self.check_control(self.replace(assignment + write, replacement), r'saved quantity:')
        changed = b'let z = mag(v(p))/5e-07\n'
        self.check_control(self.replace(write, changed + write + assignment), r'normalization:')
        self.check_control(self.replace(write, write + changed))

    def test_write_requires_single_scale_at_the_time_of_write(self):
        write = b'wrdata impedance.dat z\n'
        changed = self.replace(b'set wr_singlescale\n', b'* set wr_singlescale\n')
        self.check_control(self.replace(write, write + b'set wr_singlescale\n', changed),
                           'single frequency scale')

    def test_count_active_writes_before_validating_operands(self):
        write = b'wrdata impedance.dat z\n'
        self.check_control(self.replace(write, write + b'wrdata impedance.dat\n'),
                           'expected one active impedance write, found 2')
        self.check_control(self.replace(write + b'quit\n', b'* ' + write + b'quit\n' + write),
                           'expected one active impedance write, found 0')
        self.check_control(self.replace(b'quit\n', b'quit\n' + write))

    def test_count_top_level_sources_through_end(self):
        self.check_control(self.replace(b'.endc\n', b'.endc\nIextra malformed\n'),
                           'expected one top-level current source, found 2')
        _, _, body = self.installed.partition(b'\n')
        self.check_control(b'Iextra title\n* Iextra comment\n' + body + b'Iextra after end\n')

    def test_refuse_unsupported_operand_spellings(self):
        for amplitude in (b'1u', '١e-06'.encode(), b'1e999', b'NaN', b'0', b'1e-06 AC 1e-06'):
            with self.subTest(amplitude=amplitude):
                changed = self.replace(b' AC 1e-06 ', b' AC ' + amplitude + b' ')
                self.check_control(changed, 'probe source|nonfinite number|source AC amplitude')
        for divisor in (b'1u', b'(1e-06)', b'1e999'):
            with self.subTest(divisor=divisor):
                self.check_control(self.replace(b'/1e-06\n', b'/' + divisor + b'\n'),
                                   'saved quantity:|nonfinite number')
