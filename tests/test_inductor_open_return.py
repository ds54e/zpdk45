# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the DC path in the generated open-underpass acquisition."""

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from math import cos, exp, pi
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
NUMBER = re.compile(r'[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
PARAMETER = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
DRIVE = re.compile(r'DC\s+(\S+)\s+AC\s+(\S+)\s+PULSE\(([^()]*)\)', re.I)
RETURN_OHMS = Decimal('1e12')


def circuit_cards(deck):
    """Read the emitted deck's circuit cards, retaining their subcircuit scope."""
    top, definitions = [], []
    body = None
    control = False
    for line in deck.splitlines()[1:]:  # The first physical line is the title.
        card = line.strip()
        if not card or card.startswith('*'):
            continue
        tag, *args = card.casefold().split()
        if control:
            if tag == '.endc':
                control = False
            continue
        if tag == '.control':
            control = True
        elif tag == '.subckt' and body is None and args:
            header, body = card, []
        elif tag == '.ends' and body is not None and args in ([], header.casefold().split()[1:2]):
            definitions.append((header, body))
            body = None
        elif tag == '.end' and body is None:
            return top, definitions
        elif tag in ('.subckt', '.ends', '.endc', '.end'):
            raise AssertionError(f'unexpected circuit boundary {card!r}')
        elif not tag.startswith('.') or tag == '.global':
            (top if body is None else body).append(card)
    raise AssertionError('missing final .end outside the subcircuit and control program')


def only(cards, label):
    if len(cards) != 1:
        raise AssertionError(f'expected one {label}, found {len(cards)} ({", ".join(cards)})')
    return cards[0]


def number(token, card):
    if NUMBER.fullmatch(token):
        try:
            return Decimal(token)
        except InvalidOperation:
            pass
    raise AssertionError(f'invalid numeric operand {token!r} on {card!r}')


def instance_fields(card):
    words = card.split()
    boundary = next((i for i, word in enumerate(words[1:], start=1) if '=' in word), len(words))
    return words[:boundary], words[boundary:]


def instance(card, model, label):
    fields, parameters = instance_fields(card)
    if len(fields) != 4 or fields[-1].casefold() != model:
        raise AssertionError(f'{label}: invalid instance {card!r}')
    operands = []
    seen = set()
    for parameter in parameters:
        key, separator, value = parameter.partition('=')
        if not separator or not PARAMETER.fullmatch(key):
            raise AssertionError(f'invalid instance parameter {parameter!r} on {card!r}')
        if key.casefold() in seen:
            raise AssertionError(f'duplicate instance parameter {key!r} on {card!r}')
        seen.add(key.casefold())
        operands.append(value)
    for value in operands:
        number(value, card)
    return tuple(fields[1:3])


def device_cards(body, name, model):
    return [card for card in body if card[0].casefold() == 'x'
            and (card.split()[0].casefold() == name
                 or instance_fields(card)[0][-1].casefold() == model)]


def resistor_cards(cards):
    return [card for card in cards if card[0].casefold() == 'r']


def drive_nodes(card):
    fields = card.split(maxsplit=3)
    source = DRIVE.fullmatch(fields[3]) if len(fields) == 4 else None
    if source is None:
        raise AssertionError(f'invalid top-level drive source {card!r}')
    dc, ac, pulse = source.groups()
    if len(pulse.split()) != 7:
        raise AssertionError(f'invalid top-level drive source {card!r}')
    for token in (dc, *pulse.split()):
        number(token, card)
    if number(ac, card) == 0 or fields[1] != '0' or fields[2] == '0':
        raise AssertionError(f'drive connection: expected current from 0 into the tank, found {card!r}')
    return fields[2].casefold(), fields[1]


def nodes_on(card):
    words = card.casefold().split()
    if words[0] == '.global':
        return words[1:]
    if words[0].startswith('x'):
        fields, _ = instance_fields(card.casefold())
        return fields[1:-1]
    if words[0][0] in 'rcliv':
        return words[1:3]
    raise AssertionError(f'unsupported circuit element {card!r}')


@dataclass(frozen=True)
class OpenReturn:
    pins: tuple[str, str]
    nodes: tuple[str, str]
    header: str
    dut: str
    coil: str
    mom: str
    resistor: str
    resistor_scope: str
    ohms: Decimal


def read_open_return(path):
    top, definitions = circuit_cards(path.read_text(encoding='utf-8'))
    dut = only([card for card in top if card[0].casefold() == 'x'], 'top-level tank instance')
    source = only([card for card in top if card[0].casefold() == 'i'], 'top-level drive source')
    actual = tuple(node.casefold() for node in instance(dut, 'tank', 'tank connection'))
    callee = instance_fields(dut)[0][-1].casefold()
    headers = [header for header, _ in definitions if header.casefold().split()[1] == callee]
    header = only(headers, 'selected TANK definition')
    body = next(body for candidate, body in definitions if candidate == header)
    formal = header.split()[2:]
    if len(formal) != 2 or len({pin.casefold() for pin in formal} | {'0'}) != 3:
        raise AssertionError(f'invalid TANK port definition {header!r}')
    driven, grounded = drive_nodes(source)
    if set(actual) != {driven, grounded}:
        raise AssertionError(f'tank connection: {dut!r} does not span {driven} and {grounded}')
    pins = tuple(formal[actual.index(node)] for node in (driven, grounded))
    port_map = dict(zip((pin.casefold() for pin in formal), actual, strict=True))
    port_map['0'] = '0'
    port = {driven, grounded}

    coil = only(device_cards(body, 'xcoil', 'ind_spiral'), 'coil connection in TANK')
    mom = only(device_cards(body, 'xcap', 'cap_mom'), 'MOM port connection in TANK')
    local_resistors = resistor_cards(body)
    outer_resistors = resistor_cards(top)
    returns = [('TANK', card) for card in local_resistors
               if {port_map.get(node) for node in nodes_on(card)} == port]
    returns.extend(('top level', card) for card in outer_resistors if set(nodes_on(card)) == port)
    where = f'{pins[0]}–{pins[1]} ({driven}–{grounded})'
    if len(returns) > 1:
        observed = ', '.join(f'{scope} {card!r}' for scope, card in returns)
        raise AssertionError(f'extra port return on {where}: {observed}')
    if not returns:
        observed = [f'TANK {card!r}' for card in local_resistors]
        observed.extend(f'top level {card!r}' for card in outer_resistors)
        found = ', '.join(observed) or 'no resistor cards'
        raise AssertionError(f'missing port return on {where}: found {found}')
    scope, resistor = returns[0]

    coil_drive, open_end = (node.casefold() for node in instance(coil, 'ind_spiral', 'coil connection'))
    if port_map.get(coil_drive) != driven or open_end in port_map:
        raise AssertionError(f'coil connection: expected {pins[0]} and an isolated end, found {coil!r}')
    for card in body + [card for card in top if card.casefold().split()[0] == '.global']:
        if card != coil and open_end in nodes_on(card):
            raise AssertionError(f'coil connection: {coil!r} shares {open_end} with {card!r}')
    mom_nodes = instance(mom, 'cap_mom', 'MOM port connection')
    if {port_map.get(node.casefold()) for node in mom_nodes} != port:
        raise AssertionError(f'MOM port connection: expected {where}, found {mom!r}')

    words = resistor.split()
    location = f'{scope} {resistor!r}'
    if len(words) != 4:
        raise AssertionError(f'invalid port resistor card {location}')
    ohms = number(words[3], f'{scope} {resistor}')
    if ohms != RETURN_OHMS:
        raise AssertionError(f'wrong port return resistance on {where}: {location} observed {ohms:f} Ω, '
                             f'expected {RETURN_OHMS:f} Ω')
    return OpenReturn(pins, (driven, grounded), header, dut, coil, mom, resistor, scope, ohms)


class _OpenDeckCaptured(Exception):
    """Stop electrical checks after reading the open deck."""


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral tank requires release 1.2')
class OpenReturnTest(unittest.TestCase):
    def acquire_open_deck(self, work):
        from checks.examples.tank import check
        from examples.inductor.tank import bench, design
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate

        kit = work/'install/zpdk45'
        generate(kit)
        installed = install(kit)
        native = SimpleNamespace(work=work, library_dir=kit/'libs.tech/ngspice')
        circuit = (installed/'netlist/tank.spice').read_text()
        changed = dict(design.MOM, fingers=design.MOM['fingers']//2)
        rlc = bench.components()
        sim = installed/'sim'
        opened = work/'open-underpass/fault.cir'

        def simulate(context, path, f0, *, transient=False):
            self.assertIs(context, native)
            self.assertEqual(f0, rlc.f0)
            if path == sim/'low-loss.cir':
                (sim/'impedance.dat').touch()  # Electrical retains this file after acquisition.
                return [(0.9*f0, 1), (f0, 2), (1.1*f0, 1)], None
            if path == opened:
                self.assertFalse(transient)
                raise _OpenDeckCaptured(read_open_return(path))
            self.assertEqual(path, sim/'nominal.cir')
            self.assertTrue(transient)
            points, start, stop = bench.ac_sweep(f0)
            frequencies = [start + index*(stop - start)/(points - 1) for index in range(points)]
            readings = rlc.response()
            start_s, stop_s, _ = bench.transient_request(f0)
            times = [start_s + index*(stop_s - start_s)/4800 for index in range(4801)]
            ring = [(t, exp(-t/readings['decay_s'])*cos(2*pi*t/readings['period_s'])) for t in times]
            return [(hz, abs(rlc.impedance(hz))) for hz in frequencies], ring

        with patch.object(check, 'simulation', side_effect=simulate):
            with self.assertRaises(_OpenDeckCaptured) as stopped:
                check.electrical(native, installed, circuit, changed)
        captured, = stopped.exception.args
        return opened, captured

    def replace_card(self, deck, old, new):
        self.assertEqual(deck.count(f'\n{old}\n'), 1, old)
        return deck.replace(f'\n{old}\n', f'\n{new}\n')

    def check_copy(self, path, clean, captured, modified, error=None):
        path.write_bytes(clean)
        try:
            self.assertNotEqual(modified.encode('utf-8'), clean)
            path.write_text(modified, encoding='utf-8')
            if error is None:
                return read_open_return(path)
            with self.assertRaisesRegex(AssertionError, error):
                read_open_return(path)
        finally:
            path.write_bytes(clean)
            self.assertEqual(path.read_bytes(), clean)
            self.assertEqual(read_open_return(path), captured)

    def test_open_acquisition_and_return_controls(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        opened, captured = self.acquire_open_deck(work)
        clean = opened.read_bytes()
        deck = clean.decode('utf-8')
        drive, ground = captured.pins
        driven_node, grounded_node = captured.nodes
        resistor, first, second, ohms = captured.resistor.split()
        coil, coil_drive, coil_end, *coil_args = captured.coil.split()
        mom, _, _, *mom_args = captured.mom.split()
        mom_parameter = mom_args[-1]
        key, _, value = mom_parameter.partition('=')
        invalid = value + '_0'
        port = f'{driven_node} {grounded_node}'
        return_drive = drive if captured.resistor_scope == 'TANK' else driven_node

        # Retain the good card in a comment and keep malformed extra paths visible.
        controls = (
            ('wrong-resistance', captured.resistor, f'* {captured.resistor}\n{resistor} {first} {second} 1e6',
             r'wrong port return resistance.*observed 1000000 Ω'),
            ('missing-return', captured.resistor, f'{resistor} {return_drive} isolated_return {ohms}',
             r'missing port return.*isolated_return'),
            ('extra-return', captured.resistor, f'{captured.resistor}\nRextra {first} {second} 1_000',
             r'extra port return.*Rextra'),
            ('after-endc', '.endc', f'.endc\nRouter {grounded_node} {driven_node} 1e12', r'extra port return.*Router'),
            ('closed-coil', captured.coil, ' '.join([coil, coil_drive, ground, *coil_args]),
             r'coil connection: expected .* an isolated end'),
            ('loaded-coil', captured.coil, f'{captured.coil}\nRload {coil_end} {ground} 1e6',
             r'coil connection: .* shares .* with .*Rload'),
            ('disconnected-mom', captured.mom, ' '.join([mom, drive, 'isolated_mom', *mom_args]),
             r'MOM port connection: expected .*isolated_mom'),
            ('duplicate-parameter', captured.mom, f'{captured.mom} {key.swapcase()}={value}',
             rf'duplicate instance parameter .* on .*{re.escape(mom)}'),
            ('invalid-number', captured.mom, captured.mom.removesuffix(mom_parameter) + f'{key}={invalid}',
             rf'invalid numeric operand {re.escape(repr(invalid))} on .*{re.escape(mom)}'),
            ('invalid-resistance', captured.resistor, f'{resistor} {first} {second} 1_000_000_000_000',
             r'invalid numeric operand .*1_000_000_000_000'),
        )
        for label, old, new, diagnostic in controls:
            with self.subTest(label=label):
                self.check_copy(work/f'{label}.cir', clean, captured, self.replace_card(deck, old, new), diagnostic)

        without_return = self.replace_card(deck, captured.resistor, '')
        top_return = f'Router {port} {ohms}'
        top_only = self.replace_card(without_return, captured.dut, f'{captured.dut}\n{top_return}')
        observed = self.check_copy(work/'top-level-return.cir', clean, captured, top_only)
        self.assertEqual(observed, replace(captured, resistor=top_return, resistor_scope='top level'))

        if captured.resistor_scope == 'TANK':
            both = self.replace_card(deck, captured.dut, f'{captured.dut}\n{top_return}')
            inner, outer = captured.resistor, top_return
        else:
            inner, outer = f'Rinner {drive} {ground} {ohms}', captured.resistor
            both = self.replace_card(deck, captured.coil, f'{captured.coil}\n{inner}')
        self.check_copy(work/'both-scopes.cir', clean, captured, both,
                        rf'extra port return.*TANK {re.escape(repr(inner))}.*top level {re.escape(repr(outer))}')

        wrong_top = f'Router {port} 1e6'
        wrong = self.replace_card(top_only, top_return, wrong_top)
        self.check_copy(work/'wrong-top-level-return.cir', clean, captured, wrong,
                        rf'wrong port return resistance.*top level {re.escape(repr(wrong_top))} observed 1000000 Ω')

        moved = f'{resistor} {drive} {coil_end} {ohms}'
        loaded = self.replace_card(without_return, captured.coil, f'{captured.coil}\n{moved}')
        self.check_copy(work/'return-to-open-end.cir', clean, captured, loaded,
                        rf'missing port return.*TANK {re.escape(repr(moved))}')

        renamed_resistor = f'Rreturn {first} {second} {ohms}'
        renamed = self.replace_card(deck, captured.resistor, renamed_resistor)
        observed = self.check_copy(work/'resistor-rename.cir', clean, captured, renamed)
        self.assertEqual(observed, replace(captured, resistor=renamed_resistor))

        renamed_coil = ' '.join([coil, coil_drive, 'floating_b', *coil_args])
        renamed = self.replace_card(deck, captured.coil, renamed_coil)
        observed = self.check_copy(work/'open-node-rename.cir', clean, captured, renamed)
        self.assertEqual(observed, replace(captured, coil=renamed_coil))

        _, _, rest = deck.partition('\n')
        ignored = (f'Rtitle {port} 1e12\n* Rcomment {port} 1e12\n'
                   '.subckt UNUSED P RET\nRunused P RET 1e12\n.ends UNUSED\n')
        ignored = self.replace_card(ignored + rest, '.control', f'.control\nRcommand {port} 1e12')
        observed = self.check_copy(work/'ignored-cards.cir', clean, captured, ignored + f'Rafter {port} 1e12\n')
        self.assertEqual(observed, captured)

        subckt, model, left, right = captured.header.split()
        reversed_header = ' '.join([subckt, model, right, left])
        name, left, right, *args = captured.dut.split()
        reversed_dut = ' '.join([name, right, left, *args])
        reversed_pins = self.replace_card(deck, captured.header, reversed_header)
        reversed_pins = self.replace_card(reversed_pins, captured.dut, reversed_dut)
        observed = self.check_copy(work/'reversed-pins.cir', clean, captured, reversed_pins)
        self.assertEqual(observed, replace(captured, header=reversed_header, dut=reversed_dut))

        equivalent = f'{resistor} {second} {first} 1.00E+12'
        modified = self.replace_card(deck, captured.resistor, equivalent)
        observed = self.check_copy(work/'equivalent-resistance.cir', clean, captured, modified)
        self.assertEqual(observed, replace(captured, resistor=equivalent))
        self.assertEqual(opened.read_bytes(), clean)
