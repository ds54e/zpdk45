# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Trace the steering devices in the decks sent by the loaded schematic check."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


TERMINALS = 'dgsb'
NANOMETRES = r'[0-9]+(?:\.[0-9]+)?'
DIMENSIONS = {
    'w': re.compile(rf"'{NANOMETRES}\*1\*1e-9'"),
    'l': re.compile(rf"'{NANOMETRES}\*1e-9'"),
}


def deck_sections(deck, label):
    """Take local definitions out of the top-level deck, preserving line numbers."""
    from tests.test_thkox_bank_instances import IDENTIFIER, strip_inline_comment

    title, *lines = deck.splitlines()
    top, definitions, x_fields = [title], {}, []
    local, control, ended = None, False, False
    for number, raw in enumerate(lines, 2):
        line = raw.strip()
        if not line or (line.startswith(('*', '#', '//', '$')) and not line.startswith('*#')):
            top.append(raw)
            continue
        if not control:
            line = strip_inline_comment(line)
            if not line:
                top.append(raw)
                continue
        directive, *fields = line.lower().split()
        location = f'{label}, line {number}'
        top.append('')
        if not ended and not control and directive == '.subckt':
            if local is not None or len(fields) != 5 or len(set(fields[1:])) != 4 or any(
                    not IDENTIFIER.fullmatch(field) for field in fields):
                raise ValueError(f'{location}: invalid local definition header {line!r}')
            local, *ports = fields
            if local in definitions:
                raise ValueError(f'{location}: repeated local definition {local}')
            definitions[local] = (ports, [])
        elif local is not None:
            if directive == '.ends' and fields == [local]:
                local = None
            elif directive.startswith(('.', '+', '*#')) or line.endswith('\\'):
                raise ValueError(f'{location}: unsupported card in {local}: {line!r}')
            else:
                definitions[local][1].append(line)
        else:
            # The reference quotes its library paths, while Xschem emits bare paths.
            selector = re.fullmatch(r"""\.lib\s+([^\s'"]+)\s+tt""", line, re.IGNORECASE)
            top[-1] = f'.lib "{selector[1]}" tt' if selector and not control else raw
            if line.lower() == '.control':
                control = True
            elif line.lower() == '.endc':
                control = False
            elif not control and line.lower() == '.end':
                ended = True
            elif not control and not ended and directive.startswith('x'):
                # The shared card reader folds case. Keep the original X target and operands.
                x_fields.append(line.split()[5:])
    if local is not None:
        raise ValueError(f'{label}: missing .ends {local}')
    return '\n'.join(top), definitions, x_fields


def check_guarded_call(model, operands, contract, location, *, symbolic):
    keys = [operand.partition('=')[0].lower() for operand in operands]
    names = Counter(keys)
    repeated = sorted(key for key, count in names.items() if count > 1)
    if repeated:
        raise ValueError(f'{location}: repeated instance parameter {", ".join(repeated)}')
    if names.keys() != {'w', 'l', 'nf', 'm'} or any('=' not in operand for operand in operands):
        raise ValueError(f'{location}: requires w/l/nf/m parameters')
    if model.lower() != contract['spice_wrapper']:
        raise ValueError(f'{location}: expected guarded model {contract["spice_wrapper"]}, found {model}')
    parameters = contract['parameters']
    width, length = parameters['W']['max'], min(parameters['L']['values'])
    expected = dict(w=f'{width}n', l=f'{length}n', nf='1', m='1')
    if symbolic:
        expected.update(w=f"'{width}*1*1e-9'", l=f"'{length}*1e-9'")
    for key, operand in zip(keys, operands, strict=True):
        value = operand.partition('=')[2]
        if symbolic and key in DIMENSIONS and not DIMENSIONS[key].fullmatch(value):
            raise ValueError(f'{location}: invalid SPICE number for {key}: {value!r}')
        wanted = f'{key}={expected[key]}'
        if operand != wanted:
            reason = 'invalid leaf operand' if symbolic else 'invalid direct operand spelling'
            raise ValueError(f'{location}: {reason}: expected {wanted}, found {operand}')


def trace_call(name, nodes, fields, repeated, definitions, contract, terminals, pins, native_call, location):
    from tests.test_thkox_bank_instances import IDENTIFIER

    if not name.startswith('x'):
        raise ValueError(f'{location}: non-device card on a private steering pin')
    target, *operands = fields
    definition = target.lower()
    leaf = None
    if definition in definitions:
        formals, body = definitions[definition]
        location += f' via definition {target}'
        if len(body) != 1:
            raise ValueError(f'{location}: requires a local definition with exactly one native X card')
        leaf, = body
        instance, *fields = leaf.split()
        location += f' -> leaf {instance}'
        if not instance.lower().startswith('x') or not IDENTIFIER.fullmatch(instance.lower()) or len(fields) < 5:
            raise ValueError(f'{location}: requires one guarded native X card')
        target, *leaf_operands = fields[4:]
        location += f' -> {target}'
        if operands:
            raise ValueError(f'{location}: unexpected operands on the local call: {" ".join(operands)}')
        operands = leaf_operands
        binding = dict(zip(formals, nodes, strict=True))
        nodes = [binding.get(formal.lower()) for formal in fields[:4]]
        if target.lower() in definitions:
            raise ValueError(f'{location}: local definition shadows guarded leaf {target}')
    else:
        location += f' via direct call -> {target}'

    if repeated:
        raise ValueError(f'{location}: repeated top-level instance')
    for pin, actual, expected in zip(terminals, nodes, pins, strict=True):
        if actual != expected:
            raise ValueError(f'{location}: terminal {pin.upper()} expected {expected}, found {actual}')
    symbolic = leaf is not None
    check_guarded_call(target, operands, contract, location, symbolic=symbolic)
    if symbolic and leaf != native_call:
        raise ValueError(f'{location}: native X card differs from the validated call')
    return symbolic, location


def trace_steering(deck, label, symbol_deck, banks, contracts, native_calls):
    from tests.test_thkox_bank_instances import NODE_COUNTS, circuit_cards, trace_meters

    top, definitions, x_fields = deck_sections(deck, label)
    cards = circuit_cards(top, label)
    names = Counter(card[0] for card in cards)
    terminals = {polarity: [pin['name'].lower() for pin in contract['terminals']]
                 for polarity, contract in contracts.items()}
    pins, meters, problems = trace_meters(banks, terminals, cards, names, label)
    if problems:
        raise ValueError('\n'.join(problems))
    owners = {pin: bank for bank, nodes in pins.items() for pin in nodes}
    candidates = {bank: [] for bank in banks}
    original = iter(x_fields)
    for name, *fields in cards:
        node_count = NODE_COUNTS[name[0]]
        nodes = fields[:node_count]
        call = next(original) if name.startswith('x') else fields[node_count:]
        connected = Counter(owners[node] for node in nodes if node in owners)
        if not connected or name in meters:
            continue
        bank = connected.most_common(1)[0][0]
        candidates[bank].append((name, nodes, call))

    counts = {}
    for bank, (polarity, _, count) in banks.items():
        direct, symbolic, invalid = [], [], []
        location = f'{label}, {bank}'
        for name, nodes, call in candidates[bank]:
            try:
                via_leaf, path = trace_call(name, nodes, call, names[name] != 1, definitions,
                                            contracts[polarity], terminals[polarity], pins[bank],
                                            native_calls[bank], f'{location} ({name})')
            except ValueError as error:
                invalid.append(str(error))
            else:
                (symbolic if via_leaf else direct).append(path)
        counts[bank] = len(direct), len(symbolic)
        if symbol_deck:
            expected, unexpected = symbolic, direct
            summary = (f'expected {count} reachable symbol paths, found {len(symbolic)}; '
                       f'direct bypasses: {len(direct)}')
        else:
            expected, unexpected = direct, symbolic
            summary = (f'expected {count} direct guarded calls, found {len(direct)}; '
                       f'reachable symbol paths: {len(symbolic)}')
        if invalid or len(expected) != count or unexpected:
            problems.append(f'{location}: {summary}; candidates: {len(candidates[bank])}')
            problems.extend(invalid)
            problems.extend(unexpected)
            if len(expected) > count:
                problems.extend(expected)
    if problems:
        raise ValueError('\n'.join(problems))
    return counts


class CapturedLoadedDecks(Exception):
    """Both loaded comparisons have reached the subsequent wiring control."""


def capture_decks(test, native_calls):
    from checks.schematic import thkox
    from tests.test_thkox_loaded import LoadedThickOxideTests

    labels = {f'thkox-loaded-drive-{drive}{suffix}': drive
              for drive in (0, 1) for suffix in ('-reference', '')}
    library_dir = Path('libs')
    selectors = [f'.lib {library_dir / name} tt'
                 for name in ('zpdk45_thkox.lib', 'zpdk45_mc.lib', 'zpdk45_hvt_x.lib')]

    def netlist(case, label, *, extra):
        if label == 'thkox-loaded-core-body':
            raise CapturedLoadedDecks
        test.assertEqual(label, 'thkox-loaded')
        return '\n'.join(['Loaded Xschem netlist', *native_calls.values(), *selectors, '.end'])

    captured = []

    def execute(executable, directory, deck):
        test.assertRegex(deck, r'(?m)^\.control\n(?:set [^\n]+\n)*op\nwrdata op\.dat [^\n]+\nquit\n\.endc$')
        captured.append((directory.name, deck))
        return 0, ''

    def read(circuit, directory, analyses, code, log):
        test.assertEqual(analyses, [('op', ['op'], 1)])
        point = LoadedThickOxideTests().output_point(circuit, labels[directory.name])
        yield 'op', [point], None

    native = SimpleNamespace(pdk=ROOT, library_dir=library_dir, work=ROOT / 'build',
                             executables={'ngspice': Path('ngspice')}, netlist=netlist)
    with (patch.object(thkox.bench, 'execute', execute),
          patch.object(thkox.fixture.Circuit, 'read', read),
          test.assertRaises(CapturedLoadedDecks)):
        thkox.run_loaded(native, {})
    test.assertEqual([label for label, _ in captured], list(labels))
    return dict(captured)


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded thick-oxide schematic requires kit 1.2')
class ThickOxideSchematicSteeringPaths(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from models.fit.thkox import inputs
        from tests.test_thkox_bank_instances import expected_banks

        cls.banks = {name: spec for name, spec in expected_banks().items() if name.startswith('steer_')}
        cls.contracts = {p: inputs.contract(p) for p in 'np'}
        # The native Xschem calls and selector cards used by the loaded schematic fixture.
        cls.native_calls = {
            f'steer_{p}_{side}': f"Xsteer_{p}_{side} pad_{side} buffer_{side} {source} {body} {p}fet_thkox_x "
            "w='1250*1*1e-9' l='180*1e-9' nf=1 m=1"
            for p, source, body in [('n', 'sink', 'vss'), ('p', 'feed', 'raw')]
            for side in ('plus', 'minus')
        }
        cls.decks = capture_decks(cls(), cls.native_calls)

    def trace(self, deck, label):
        return trace_steering(deck, label, not label.endswith('-reference'),
                              self.banks, self.contracts, self.native_calls)

    def bank_calls(self, deck, bank):
        top, _, _ = deck_sections(deck, bank)
        pins = [f'{bank}_{terminal}' for terminal in TERMINALS]
        return [line for line in top.splitlines() if line.startswith('x') and line.split()[1:5] == pins]

    def test_loaded_dispatches_trace_all_steering_paths(self):
        for label, deck in self.decks.items():
            with self.subTest(acquisition=label):
                counts = self.trace(deck, label)
                expected = {bank: (count, 0) if label.endswith('-reference') else (0, count)
                            for bank, (_, _, count) in self.banks.items()}
                self.assertEqual(counts, expected)

    def test_unreached_calls_do_not_hide_direct_bypasses(self):
        from tests.test_thkox_bank_instances import replace_card

        for drive in (0, 1):
            label = f'thkox-loaded-drive-{drive}'
            deck = self.decks[label]
            bank = 'steer_n_plus'
            original = self.bank_calls(deck, bank)[0]
            direct = self.bank_calls(self.decks[label + '-reference'], bank)[0]
            changed = replace_card(deck, original, direct)
            changed = changed.replace('.end\n', f'.subckt unused d g s b\n{original}\n.ends unused\n.end\n', 1)
            target = original.split()[5]
            with self.subTest(drive=drive):
                self.assertEqual(sum(line.startswith('x') and line.endswith(f' {target}')
                                     for line in changed.splitlines()), 64)
                with self.assertRaises(ValueError) as error:
                    self.trace(changed, label)
                self.assertEqual(str(error.exception).splitlines(), [
                    f'{label}, {bank}: expected 64 reachable symbol paths, found 63; '
                    'direct bypasses: 1; candidates: 64',
                    f'{label}, {bank} (xsteer_n_plus0) via direct call -> nfet_thkox_x',
                ])

    def test_reached_port_order_and_operand_faults(self):
        from tests.test_thkox_bank_instances import replace_card

        label = 'thkox-loaded-drive-0'
        deck = self.decks[label]
        bank = 'steer_p_plus'
        definition = self.bank_calls(deck, bank)[0].split()[5]
        header, = (line for line in deck.splitlines() if line.lower().startswith(f'.subckt {definition} '))
        fields = header.split()
        fields[-2], fields[-1] = fields[-1], fields[-2]
        original = self.native_calls[bank]
        path = f'{label}, {bank} (xsteer_p_plus0) via definition {definition} -> leaf Xsteer_p_plus -> pfet_thkox_x'
        for before, after, reason in (
            (header, ' '.join(fields), 'terminal S expected steer_p_plus_s, found steer_p_plus_b'),
            (original, original.replace('180*', '1_80*'), 'invalid SPICE number for l'),
            (original, original + " l='180*1e-9'", 'repeated instance parameter l'),
            (original, original.replace('180*', '١80*'), 'invalid SPICE number for l'),
            (original, original.replace('1250*1*', '1250*1*1*'), 'invalid SPICE number for w'),
            (original, original.replace("'180*1e-9'", '180nm'), 'invalid SPICE number for l'),
        ):
            with self.subTest(fault=after), self.assertRaisesRegex(ValueError, re.escape(f'{path}: {reason}')):
                self.trace(replace_card(deck, before, after), label)

        contracts = deepcopy(self.contracts)
        terminals = contracts['n']['terminals']
        terminals[0], terminals[1] = terminals[1], terminals[0]
        with self.assertRaises(ValueError) as error:
            trace_steering(deck, label, True, self.banks, contracts, self.native_calls)
        diagnostic = str(error.exception).splitlines()
        for side in ('plus', 'minus'):
            bank = f'steer_n_{side}'
            definition = self.bank_calls(deck, bank)[0].split()[5]
            with self.subTest(contract='swapped nMOS D/G', bank=bank):
                self.assertIn(f'{label}, {bank}: expected 64 reachable symbol paths, found 0; '
                              'direct bypasses: 0; candidates: 64', diagnostic)
                self.assertIn(f'{label}, {bank} (x{bank}0) via definition {definition} '
                              f'-> leaf X{bank} -> nfet_thkox_x: terminal G expected {bank}_g, found {bank}_d',
                              diagnostic)
        self.assertEqual(len(diagnostic), 2 * (1 + 64))

        label = 'thkox-loaded-drive-1-reference'
        deck = self.decks[label]
        bank = 'steer_n_plus'
        original = self.bank_calls(deck, bank)[0]
        path = f'{label}, {bank} (xsteer_n_plus0) via direct call -> nfet_thkox_x'
        for before, after in (
            ('w=1250n', 'w=1.25e-6'),
            ('w=1250n', 'w=1250.0n'),
            ('w=1250n', 'w=01250n'),
            ('w=1250n', 'W=1250N'),
            ('w=1250n', "w='1250*1*1e-9'"),
            ('nf=1', 'nf=1.0'),
            ('nf=1', 'nf=+01.'),
            ('m=1', 'm=+1'),
        ):
            reason = f'{path}: invalid direct operand spelling: expected {before}, found {after}'
            with self.subTest(operand=after), self.assertRaisesRegex(ValueError, re.escape(reason)):
                self.trace(replace_card(deck, original, original.replace(before, after)), label)

    def test_card_order_and_private_definition_name_do_not_assign_paths(self):
        label = 'thkox-loaded-drive-1'
        deck = self.decks[label]
        calls = self.bank_calls(deck, 'steer_n_minus')
        lines = deck.splitlines()
        indices = [lines.index(call) for call in calls]
        for index, call in zip(indices, reversed(calls), strict=True):
            lines[index] = call
        late = lines.pop(indices[0])
        target = late.split()[5]
        start = next(i for i, line in enumerate(lines) if line.startswith(f'.subckt {target} '))
        end = lines.index(f'.ends {target}', start) + 1
        definition = lines[start:end]
        del lines[start:end]
        lines[-1:-1] = [late, *definition]
        lines[0] = late
        lines.insert(1, '* ' + late)
        changed = re.sub(rf'\b{re.escape(target)}\b', 'renamed_private', '\n'.join(lines))
        self.assertEqual(self.trace(changed, label), self.trace(deck, label))

        extra = late.replace(late.split()[0], 'xextra', 1).replace(target, 'renamed_private')
        with self.assertRaisesRegex(ValueError, 'steer_n_minus: expected 64 reachable symbol paths, found 65'):
            self.trace(changed.replace('.endc\n', '.endc\n' + extra + '\n', 1), label)

        malformed = changed.replace('.endc\n', f'.endc\n{extra} l=bogus\n', 1)
        with self.assertRaises(ValueError) as error:
            self.trace(malformed, label)
        self.assertEqual(str(error.exception).splitlines(), [
            f'{label}, steer_n_minus: expected 64 reachable symbol paths, found 64; '
            'direct bypasses: 0; candidates: 65',
            f'{label}, steer_n_minus (xextra) via definition renamed_private -> leaf Xsteer_n_minus '
            '-> nfet_thkox_x: unexpected operands on the local call: l=bogus',
        ])
