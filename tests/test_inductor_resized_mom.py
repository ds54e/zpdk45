# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the capacitor geometry used by both tank controls."""

from decimal import Decimal
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
OPERANDS = ('bottom', 'top', 'fingers', 'L')
CONSUMERS = ('electrical', 'physical')
# The tank emitter uses normalized fixed-point decimals. Count and layer
# parameters are integers, and the drawn length can have a fractional part.
INTEGER = r'(?:0|[1-9][0-9]*)'
LENGTH = rf'{INTEGER}(?:\.[0-9]*[1-9])?'
NOMINAL_FINGERS = 128
RESIZED_FINGERS = 64


def tank_cards(text, *, has_title):
    """Read the active cards owned by the sole TANK definition."""
    from examples.analog.sim.benches import _strip_inline_comment

    lines = iter(text.splitlines())
    if has_title:
        next(lines, None)
    logical = []
    for line in lines:
        card = _strip_inline_comment(line.strip())
        if not card or card.startswith(('*', '#', '//', '$')):
            continue
        if card.startswith('+'):
            if not logical:
                raise ValueError('continuation without a circuit card')
            logical[-1] += ' ' + card[1:].strip()
        else:
            logical.append(card)
    owners = []
    cards = []
    definitions = 0
    control = False
    for card in logical:
        tag, *args = card.split()
        tag = tag.lower()
        if control:
            if tag == '.endc':
                control = False
        elif tag == '.control':
            control = True
        elif tag == '.end':
            break
        elif tag == '.subckt':
            if not args:
                raise ValueError('missing subcircuit name')
            name = args[0].lower()
            owners.append(name)
            definitions += name == 'tank'
        elif tag == '.ends':
            if not owners or (args and [arg.lower() for arg in args] != owners[-1:]):
                raise ValueError(f'invalid subcircuit end {card!r}')
            owners.pop()
        elif owners and owners[-1] == 'tank':
            cards.append(card)
    if owners or control:
        raise ValueError('unterminated subcircuit or control block')
    if definitions != 1:
        raise ValueError(f'expected one TANK definition, observed {definitions}')
    return cards


def tank_mom(text, *, has_title=False):
    """Read the sole MOM card in a generated tank netlist or bench."""
    candidates = []
    for card in tank_cards(text, has_title=has_title):
        words = card.split()
        name = words[0].lower()
        start = next((i for i, word in enumerate(words) if '=' in word), len(words))
        if name.startswith('x') and (name == 'xcap' or any(
                word.lower() == 'cap_mom' for word in words[1:start])):
            candidates.append((words, start))
    if len(candidates) != 1:
        raise ValueError(f'TANK: expected one MOM instance, observed {len(candidates)}')
    (words, start), = candidates
    if start != 4 or words[3].lower() != 'cap_mom':
        raise ValueError(f'TANK MOM: invalid subcircuit call {" ".join(words)!r}')

    fields = [field.partition('=') for field in words[start:]]
    keys = [key.lower() for key, _, _ in fields]
    for operand in OPERANDS:
        occurrences = [''.join(field) for field in fields if field[0].lower() == operand.lower()]
        if len(occurrences) != 1:
            raise ValueError(f'TANK MOM {operand}: expected one operand, observed {occurrences!r}')
    if set(keys) != {operand.lower() for operand in OPERANDS}:
        raise ValueError(f'TANK MOM: unexpected operands {keys!r}')
    supplied = dict(zip(keys, (value for _, _, value in fields), strict=True))
    geometry = {}
    for operand in OPERANDS:
        value = supplied[operand.lower()]
        if not re.fullmatch(LENGTH if operand == 'L' else INTEGER, value):
            raise ValueError(f'TANK MOM {operand}: expected a generated ASCII number, observed {value!r}')
        geometry[operand] = Decimal(value) if '.' in value else int(value)
    geometry['bottom'] = f"metal{geometry['bottom']}"
    return geometry


def disagreements(expected, captured):
    errors = []
    for consumer in CONSUMERS:
        observed = captured[consumer]
        for operand in (*expected, *sorted(observed.keys() - expected.keys())):
            if operand not in expected or operand not in observed or expected[operand] != observed[operand]:
                want = repr(expected[operand]) if operand in expected else 'absent'
                actual = repr(observed[operand]) if operand in observed else 'absent'
                errors.append(f'{consumer} MOM {operand}: expected {want}, observed {actual}')
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral tank requires kit 1.2')
class ResizedTankMOMTest(unittest.TestCase):
    def capture_inputs(self):
        from checks.examples.tank import check
        from examples.inductor.tank import design

        circuit = design.netlist()
        nominal = tank_mom(circuit)
        self.assertEqual(nominal['fingers'], NOMINAL_FINGERS, 'nominal TANK MOM fingers')
        expected = dict(nominal, fingers=RESIZED_FINGERS)
        captured = {}

        def capture(consumer, mom):
            self.assertNotIn(consumer, captured, f'{consumer} ran more than once')
            captured[consumer] = dict(mom)

        def electrical(native, installed, circuit, changed):
            capture('electrical', changed)
            # Nominal readbacks let the driver finish its separate guide check.
            return dict(measured=dict(peak_hz=2.87954e9, peak_ohm=79.66449,
                                      period_s=354.87e-12, decay_s=194.75e-12))

        def physical(work, installed, native_path, reference, changed):
            capture('physical', changed)
            return 0, 'test'

        scratch = ROOT/'build'
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='resized-tank-', dir=scratch) as folder:
            root = Path(folder)
            kit = root/'build/pdk'
            tank = kit/'examples/inductor/tank'
            libraries = kit/'libs.tech/ngspice'
            for directory in (tank/'netlist', tank/'schematic', libraries):
                directory.mkdir(parents=True)
            (tank/'netlist/tank.spice').write_text(circuit)
            (tank/'schematic/TANK.sch').touch()
            work = root/'work'
            work.mkdir()
            inventory = kit/check.netlist_ref.SELECTOR_INVENTORY_PATH
            inventory.parent.mkdir(parents=True)
            inventory.write_text(json.dumps({name: [design.SECTION] for name in design.LIBRARIES}))
            selectors = []
            for name in design.LIBRARIES:
                (libraries/name).touch()
                selectors.append(f'.lib {libraries/name} {design.SECTION}\n')

            def native_double(run):
                copy = run/'install/zpdk45'
                library_dir = copy/'libs.tech/ngspice'
                library_dir.mkdir(parents=True)
                return Mock(pdk=copy, library_dir=library_dir, rc=run/'xschemrc', env={},
                            preflight=Mock(return_value={}),
                            netlist_file=Mock(return_value=circuit + ''.join(selectors) + '.end\n'))

            with (patch.object(check, 'ROOT', root),
                  patch.object(check.netlist_ref, 'SELECTOR_INVENTORY', inventory),
                  patch.object(check, 'Native', native_double),
                  patch.object(check, 'electrical', electrical),
                  patch.object(check, 'physical', physical)):
                check.run(work)
        self.assertCountEqual(captured, CONSUMERS)
        return expected, captured

    def test_resized_mom_reaches_both_consumers(self):
        expected, captured = self.capture_inputs()
        errors = disagreements(expected, captured)
        self.assertFalse(errors, '\n'.join(errors))

    def test_count_and_length_faults_are_localized(self):
        for consumers, operand, value in (
            (('electrical',), 'fingers', 96),
            (('physical',), 'fingers', 96),
            (CONSUMERS, 'fingers', 96),
            (('physical',), 'L', 49000),
        ):
            with self.subTest(consumers=consumers, operand=operand):
                expected, captured = self.capture_inputs()
                for consumer in consumers:
                    captured[consumer][operand] = value
                original = expected[operand]
                self.assertEqual(disagreements(expected, captured), [
                    f'{consumer} MOM {operand}: expected {original!r}, observed {value!r}'
                    for consumer in consumers
                ])

    def test_scope_counts_malformed_candidates_after_endc(self):
        from examples.inductor.tank import design

        circuit = design.netlist()
        nominal = tank_mom(circuit)
        ghost = 'Xcap P RET cap_mom fingers=invalid'
        circuit = re.sub(r'(?m)^Xcap .+$', r'\g<0> ; fingers=invalid', circuit)
        inside = circuit.replace('.ends TANK', f'* {ghost}\n.control\n{ghost}\n.endc\n.ends TANK')
        deck = f'{ghost}\n.subckt OTHER P RET\n{ghost}\n.ends OTHER\n{inside}.end\n{circuit}'
        self.assertEqual(tank_mom(deck, has_title=True), nominal)
        duplicate = deck.replace('.ends TANK', 'Xcap_again P RET cap_mom malformed\n.ends TANK', 1)
        with self.assertRaisesRegex(ValueError, r'^TANK: expected one MOM instance, observed 2$'):
            tank_mom(duplicate, has_title=True)

    def test_rejects_duplicate_and_non_generated_finger_operands(self):
        from examples.inductor.tank import design

        circuit = design.netlist()
        field = f'fingers={NOMINAL_FINGERS}'
        duplicate = circuit.replace(field, f'{field} FINGERS=96')
        with self.assertRaisesRegex(ValueError, r'^TANK MOM fingers: expected one operand'):
            tank_mom(duplicate)
        for value in ('１２８', '1_28', '+128', '0128', '128.', '128.0', '1.28e2', '128n', '{128}'):
            with self.subTest(value=value):
                fault = circuit.replace(field, f'fingers={value}')
                with self.assertRaisesRegex(ValueError, r'^TANK MOM fingers: expected a generated ASCII number'):
                    tank_mom(fault)
