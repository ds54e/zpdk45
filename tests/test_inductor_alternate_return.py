# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check for a second DC return in the acquired open-underpass deck."""

from collections import Counter, defaultdict, deque
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
TOP = 'top level'
TANK = 'TANK'
NAME = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')


def check_ascii_tokens(cards, scope):
    for card in cards:
        # Parentheses delimit the drive keyword and its operands.
        for token in re.findall(r'[^\s()]+', card, flags=re.ASCII):
            if not token.isascii():
                raise AssertionError(f'non-ASCII token {token!r} on {scope} {card!r}')


def check_nodes(nodes, location):
    for node in nodes:
        if node != '0' and (not NAME.fullmatch(node) or node.casefold() == 'gnd'):
            raise AssertionError(f'unsupported node {node!r} on {location}')


def dc_path(graph, start, end):
    pending = deque([(start, ())])
    seen = {start}
    while pending:
        node, path = pending.popleft()
        if node == end:
            return path
        for neighbor, component in graph[node]:
            if neighbor not in seen:
                seen.add(neighbor)
                pending.append((neighbor, (*path, (component, neighbor))))
    return None


def check_isolated_after_lift(path):
    from tests.test_inductor_open_return import circuit_cards, number, read_open_return

    top, definitions = circuit_cards(path.read_text(encoding='utf-8'))
    check_ascii_tokens(top, TOP)
    # The acquisition reader requires the top-level instance to select TANK.
    for header, cards in definitions:
        if header.split()[1].casefold() == TANK.casefold():
            check_ascii_tokens([header, *cards], TANK)
    verified = read_open_return(path)
    body = next(cards for header, cards in definitions if header == verified.header)
    formal = verified.header.split()[2:]
    actual = verified.dut.split()[1:3]
    check_nodes([*formal, *actual], verified.dut)
    port_map = dict(zip(map(str.casefold, formal), map(str.casefold, actual), strict=True))

    def node_key(scope, node):
        node = node.casefold()
        if node == '0':
            return TOP, node
        if scope == TANK and node in port_map:
            return TOP, port_map[node]
        return scope, node

    graph = defaultdict(list)
    for scope, cards in ((TOP, top), (TANK, body)):
        names = Counter(card.split()[0].casefold() for card in cards)
        for name, count in names.items():
            if count > 1:
                raise AssertionError(f'{scope}: duplicate circuit element {name!r} ({count} cards)')
        for card in cards:
            name, *fields = card.split()
            location = f'{scope} {card!r}'
            if not NAME.fullmatch(name):
                raise AssertionError(f'unsupported active circuit card {location}')
            if (scope, card) == (verified.resistor_scope, verified.resistor):
                continue
            if (scope, card) == (TOP, verified.dut):
                continue
            if scope == TOP and name[0].casefold() == 'i':
                # The open-return reader already validated the sole source and its operands.
                if number(fields[3], card) != 0:
                    raise AssertionError(f'expected zero DC current on {location}')
                continue
            if scope == TANK and card in (verified.coil, verified.mom):
                left, right = fields[:2]
                conducts = card == verified.coil
            elif name[0].casefold() in 'rlc' and len(fields) == 3:
                left, right, value = fields
                number(value, f'{scope} {card}')
                conducts = name[0].casefold() in 'rl'
            else:
                raise AssertionError(f'unsupported active circuit card {location}')
            check_nodes((left, right), location)
            if conducts:
                a, b = node_key(scope, left), node_key(scope, right)
                component = f'{scope} {name}'
                graph[a].append((b, component))
                graph[b].append((a, component))

    start, end = ((TOP, node) for node in verified.nodes)
    route = dc_path(graph, start, end)
    if route is not None:
        description = ' '.join(start)
        for component, node in route:
            description += f' --[{component}]-- {" ".join(node)}'
        raise AssertionError(f'alternate DC return: {description}')
    return verified


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral tank requires release 1.2')
class AlternateReturnTest(unittest.TestCase):
    def test_open_acquisition_and_alternate_returns(self):
        from tests.test_inductor_open_return import OpenReturnTest, circuit_cards

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        acquisition = OpenReturnTest()
        opened, verified = acquisition.acquire_open_deck(work)
        clean = opened.read_bytes()
        deck = clean.decode('utf-8')
        self.assertEqual(check_isolated_after_lift(opened), verified)

        drive, ret = verified.pins
        driven, ground = verified.nodes
        bleed_name = verified.resistor.split()[0]
        first = f'Rdrive_leg DC_Link {drive} 5e5'
        second = f'Rreturn_leg {ret} dc_link 5e5'

        def in_tank(*cards):
            return acquisition.replace_card(deck, verified.coil, '\n'.join((verified.coil, *cards)))

        def after_control(circuit, card):
            return acquisition.replace_card(circuit, '.endc', f'.endc\n{card}')

        # These cards would complete a route if mistaken for active top-level elements.
        ignored = (f'Ltitle {driven} {ground} 1e-9\n'
                   f'* Lcomment {driven} {ground} 1e-9\n'
                   f'.subckt UNUSED A B\nLunused {driven} {ground} 1e-9\n.ends UNUSED\n'
                   + deck.partition('\n')[2])
        ignored = acquisition.replace_card(ignored, '.control',
                                           f'.control\nLcommand {driven} {ground} 1e-9')
        ignored += f'Lafter {driven} {ground} 1e-9\n'

        key, _, value = verified.mom.split()[-1].partition('=')
        repeated_key = key.swapcase()
        bad_mom = f'{verified.mom} {repeated_key}={value}'
        unsupported = f'Vouter {ground} {driven} 0'
        bad_resistor = f'Rdrive_leg DC_Link {drive} 5_00000'
        bad_inductor = f'Louter {ground} {driven} １e-9'
        bad_capacitor = f'Creturn_leg {ret} dc_link 1p'

        bad_coil_model = 'ind_\u017fpiral'
        bad_tank_model = 'TAN\u212a'
        bad_pulse = 'PUL\u017fE'
        top, _ = circuit_cards(deck)
        source = next(card for card in top if card[0].casefold() == 'i')
        bad_coil = verified.coil.replace('ind_spiral', bad_coil_model)
        bad_header = verified.header.replace('TANK', bad_tank_model)
        bad_dut = verified.dut.replace('TANK', bad_tank_model)
        bad_source = source.replace('PULSE', bad_pulse)

        series = f'alternate DC return: top level {driven} --[TANK Rdrive_leg]-- TANK dc_link'
        series_route = f'{series} --[TANK Rreturn_leg]-- top level {ground}'
        top_leg = f'Rtop_return {ret} {ground} 5e5'
        top_route = (f'alternate DC return: top level {driven} --[top level {bleed_name}]-- '
                     f'top level {ret.casefold()} --[top level Rtop_return]-- top level {ground}')
        # In the emitted deck, the driven node p also matches the spelling of formal pin P.
        self.assertEqual(driven, drive.casefold())
        cases = (
            ('series', in_tank(first, second), series_route),
            ('series-travel-order', in_tank(f'Rdrive_leg {drive} dc_link 5e5',
                                            f'Rreturn_leg dc_link {ret} 5e5'), series_route),
            ('series-bleed-value', in_tank(f'Rdrive_leg DC_Link {drive} 1e12',
                                           f'Rreturn_leg {ret} dc_link 1e12'), series_route),
            ('top-bleed-name', after_control(deck, f'{bleed_name} {driven} {ret} 5e5\n{top_leg}'),
             top_route),
            ('top-bleed-card', after_control(deck, f'{verified.resistor}\n{top_leg}'), top_route),
            ('top-inductor', after_control(deck, f'Louter {ground} {driven} 1e-9'),
             f'alternate DC return: top level {driven} --[top level Louter]-- top level {ground}'),
            ('global-ground', in_tank(first, f'Rground 0 dc_link 5e5'),
             f'{series} --[TANK Rground]-- top level {ground}'),
            ('detached', in_tank(first, f'Rreturn_leg {ret} other_link 5e5'), None),
            ('capacitor', in_tank(first, f'Creturn_leg {ret} dc_link 1e-12'), None),
            ('separate-scopes', after_control(in_tank(first), f'Rdrive_leg {ground} dc_link 5e5'), None),
            ('ignored-cards', ignored, None),
            ('duplicate-name', in_tank(first, f'rdrive_leg {ret} dc_link 5e5'),
             "TANK: duplicate circuit element 'rdrive_leg' (2 cards)"),
            ('duplicate-parameter', acquisition.replace_card(deck, verified.mom, bad_mom),
             f'duplicate instance parameter {repeated_key!r} on {bad_mom!r}'),
            ('unsupported-element', after_control(deck, unsupported),
             f'unsupported active circuit card {TOP} {unsupported!r}'),
            ('resistor-spelling', in_tank(bad_resistor, second),
             f"invalid numeric operand '5_00000' on 'TANK {bad_resistor}'"),
            ('inductor-spelling', after_control(deck, bad_inductor),
             f"non-ASCII token '１e-9' on {TOP} {bad_inductor!r}"),
            ('capacitor-spelling', in_tank(first, bad_capacitor),
             f"invalid numeric operand '1p' on 'TANK {bad_capacitor}'"),
            ('coil-model-spelling', acquisition.replace_card(deck, verified.coil, bad_coil),
             f'non-ASCII token {bad_coil_model!r} on {TANK} {bad_coil!r}'),
            ('tank-header-spelling', acquisition.replace_card(deck, verified.header, bad_header),
             f'non-ASCII token {bad_tank_model!r} on {TANK} {bad_header!r}'),
            ('tank-instance-spelling', acquisition.replace_card(deck, verified.dut, bad_dut),
             f'non-ASCII token {bad_tank_model!r} on {TOP} {bad_dut!r}'),
            ('drive-keyword-spelling', acquisition.replace_card(deck, source, bad_source),
             f'non-ASCII token {bad_pulse!r} on {TOP} {bad_source!r}'),
        )
        for label, text, diagnostic in cases:
            with self.subTest(case=label):
                copy = work/f'{label}.cir'
                copy.write_text(text, encoding='utf-8')
                try:
                    if diagnostic is None:
                        self.assertEqual(check_isolated_after_lift(copy), verified)
                    else:
                        with self.assertRaisesRegex(AssertionError, f'^{re.escape(diagnostic)}$'):
                            check_isolated_after_lift(copy)
                finally:
                    copy.write_bytes(clean)
                    self.assertEqual(check_isolated_after_lift(copy), verified)
        self.assertEqual(opened.read_bytes(), clean)
        self.assertEqual(check_isolated_after_lift(opened), verified)
