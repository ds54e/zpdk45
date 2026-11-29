# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the published winding dimensions with the generated TANK circuit."""

from decimal import Decimal
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


README = Path(__file__).resolve().parents[1] / 'examples/inductor/tank/README.md'
TITLE = 'Current-driven LC tank'
LEAD = r'The .*?-turn coil has\b'
INTEGER = r'(?:0|[1-9][0-9]*)'
LENGTH_NUMBER = rf'{INTEGER}(?:\.[0-9]*[1-9])?'
PRINTED_LENGTH = rf'({LENGTH_NUMBER}) µm'
TURN_WORDS = ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine')
TURN_COUNT = rf'({"|".join(TURN_WORDS)}|{INTEGER})'
CLAIMS = (
    ('N', 'turn count', r'-turn coil has\b', rf'The {TURN_COUNT}-turn coil has'),
    ('DOUT', 'outside span', r'\boutside span\b', rf' an? {PRINTED_LENGTH} outside span'),
    ('W', 'trace width', r'\btraces?\b', rf', {PRINTED_LENGTH} traces'),
    ('S', 'edge gap', r'\bgaps?\b', rf' and {PRINTED_LENGTH} gaps'),
)


def winding_paragraph(page):
    from tests.test_inductor_tank_drive import INLINE, only, readme_blocks

    blocks = list(readme_blocks(page))
    start = only([i for i, block in enumerate(blocks) if block == (True, TITLE)], f'{TITLE} section')
    candidates = []
    for heading, lines in blocks[start + 1:]:
        if heading:
            break
        # A code span cannot supply or join pieces of a printed operand.
        text = INLINE.sub(lambda span: '\0' if span['code'] else '', '\n'.join(lines))
        # Reflow wrapped lines while preserving same-line spacing before the unit.
        prose = re.sub(r'(?P<unit_space>[^\S\n]+(?=µm))|\s+',
                       lambda space: space['unit_space'] or ' ', text).strip()
        if re.match(LEAD, prose):
            candidates.append(prose)
    return only(candidates, 'winding paragraph')


def printed_readings(page):
    from tests.test_inductor_tank_drive import only

    paragraph = winding_paragraph(page)
    ends = [only(list(re.finditer(anchor, paragraph)), f'{label} claim').end()
            for _, label, anchor, _ in CLAIMS]

    readings = {}
    start = 0
    for (key, label, _, form), end in zip(CLAIMS, ends):
        claim = paragraph[start:end]
        match = re.fullmatch(form, claim)
        if not match or (key == 'S' and paragraph[end:end + 1] != '.'):
            raise ValueError(f'invalid {label} ({key}) claim in winding paragraph: {claim!r}')
        readings[key] = match[1]
        start = end
    return readings


def emitted_dimensions(circuit):
    from tests.test_inductor_tank_drive import only

    cards = [line.split() for line in circuit.splitlines()]
    tank = only([i for i, card in enumerate(cards)
                 if [word.lower() for word in card[:2]] == ['.subckt', 'tank']], 'TANK definition')
    if tank != 0 or cards[tank][:2] != ['.subckt', 'TANK']:
        raise ValueError('expected .subckt TANK on the first line')

    calls = []
    depth = 0
    for index, card in enumerate(cards[tank + 1:], start=tank + 1):
        if not card or card[0].startswith('*'):
            continue
        keyword = card[0].lower()
        if keyword == '.subckt':
            depth += 1
        elif keyword == '.ends':
            if depth == 0:
                end_card = card
                break
            depth -= 1
        elif depth == 0 and keyword == 'xcoil':
            calls.append((index, card))
    else:
        raise ValueError('unterminated TANK definition')

    index, call = only(calls, 'active Xcoil call in TANK')
    if end_card != ['.ends', 'TANK']:
        raise ValueError('expected .ends TANK')
    if call[0] != 'Xcoil' or call[3:4] != ['ind_spiral']:
        raise ValueError('invalid Xcoil call in TANK, expected ind_spiral')
    following = next(fields[0] for fields in cards[index + 1:]
                     if fields and not fields[0].startswith('*'))
    if following.startswith('+'):
        raise ValueError('expected Xcoil parameters on a single card')

    operands = {}
    for field in call[4:]:
        name, _, value = field.partition('=')
        if name in operands:
            raise ValueError(f'repeated Xcoil parameter {name}')
        operands[name] = value
    if operands.keys() != {key for key, _, _, _ in CLAIMS}:
        raise ValueError('expected N, DOUT, W and S on Xcoil')

    dimensions = {}
    for key, value in operands.items():
        if not re.fullmatch(INTEGER if key == 'N' else LENGTH_NUMBER, value):
            raise ValueError(f'invalid Xcoil parameter {key}={value!r}')
        dimensions[key] = int(value) if key == 'N' else Decimal(value)
    return dimensions


def disagreements(page, circuit):
    printed = printed_readings(page)
    emitted = emitted_dimensions(circuit)
    errors = []
    for key, label, _, _ in CLAIMS:
        reading, actual = printed[key], emitted[key]
        if key == 'N':
            expected = TURN_WORDS.index(reading) if reading in TURN_WORDS else int(reading)
            printed_unit = emitted_unit = 'turns'
        else:
            expected = Decimal(f'{reading}e3')
            printed_unit, emitted_unit = 'µm', 'nm'
        if expected != actual:
            errors.append(f'{key} ({label}): README gives {reading} {printed_unit}, '
                          f'emitted Xcoil gives {actual} {emitted_unit}')
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit version 1.2')
class TankCoilDimensionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import design

        cls.page = README.read_text(encoding='utf-8')
        cls.circuit = design.netlist()

    def assert_dimensions_match(self, page, circuit):
        errors = disagreements(page, circuit)
        if errors:
            self.fail('\n'.join(errors))

    def test_readme_matches_emitted_coil(self):
        self.assert_dimensions_match(self.page, self.circuit)

    def test_independent_readme_changes(self):
        cases = (
            ('four-turn', 'three-turn', [
                'N (turn count): README gives three turns, emitted Xcoil gives 4 turns',
            ]),
            ('80 µm outside span', '85 µm outside span', [
                'DOUT (outside span): README gives 85 µm, emitted Xcoil gives 80000 nm',
            ]),
            ('1.6 µm traces and 1.5 µm', '1.5 µm traces and 1.6 µm', [
                'W (trace width): README gives 1.5 µm, emitted Xcoil gives 1600 nm',
                'S (edge gap): README gives 1.6 µm, emitted Xcoil gives 1500 nm',
            ]),
        )
        for old, new, errors in cases:
            with self.subTest(change=new):
                changed = self.page.replace(old, new, 1)
                self.assertNotEqual(changed, self.page)
                self.assertEqual(disagreements(changed, self.circuit), errors)
                self.assert_dimensions_match(self.page, self.circuit)

    def test_independent_generator_span_change(self):
        from examples.inductor.tank import design

        with patch.dict(design.COIL, DOUT=85000):
            changed = design.netlist()
            self.assertEqual(changed, self.circuit.replace('DOUT=80000', 'DOUT=85000', 1))
            self.assertEqual(emitted_dimensions(changed)['DOUT'], 85000)
            error = 'DOUT (outside span): README gives 80 µm, emitted Xcoil gives 85000 nm'
            with self.assertRaises(AssertionError) as failure:
                self.assert_dimensions_match(self.page, changed)
            self.assertEqual(str(failure.exception), error)
        self.assertEqual(design.netlist(), self.circuit)
        self.assert_dimensions_match(self.page, self.circuit)

    def test_malformed_lead_and_repeated_parameter_fail_distinctly(self):
        paragraph = winding_paragraph(self.page)
        page = f'# {TITLE}\n\n{paragraph}\n\nThe too many-turn coil has an unknown span.\n'
        with self.assertRaisesRegex(ValueError, 'expected one winding paragraph, found 2'):
            self.assert_dimensions_match(page, self.circuit)
        changed = self.circuit.replace('W=1600', 'W=1600 W=1600', 1)
        with self.assertRaisesRegex(ValueError, 'repeated Xcoil parameter W'):
            self.assert_dimensions_match(self.page, changed)
        self.assert_dimensions_match(self.page, self.circuit)

    def page_with_winding(self, prose):
        return f'# {TITLE}\n\n{prose}\n'

    def test_paragraph_and_section_boundaries(self):
        paragraph = winding_paragraph(self.page)
        original, tail = paragraph.split(' and 1.5 µm gaps', 1)
        for separator in ('\n\n', '\n## Reading the measurements\n\n',
                          '\n\nReading the measurements\n---\n\n'):
            with self.subTest(separator=separator):
                page = self.page_with_winding(f'{original}{separator} and 1.5 µm gaps{tail}')
                with self.assertRaisesRegex(ValueError, 'expected one edge gap claim, found 0'):
                    printed_readings(page)
        page = self.page_with_winding(f'{paragraph}\n\n{TITLE}\n===\n\nBad data.')
        with self.assertRaisesRegex(ValueError, f'expected one {TITLE} section, found 2'):
            printed_readings(page)

    def test_code_and_comments_are_ignored_within_their_blocks(self):
        paragraph = winding_paragraph(self.page)
        decoys = (
            f'<!--\n# {TITLE}\n\n{paragraph}\n-->',
            f'```text\n# {TITLE}\n\n{paragraph}\n```',
            f'An unmatched `\n~~~\n`\n\n{paragraph}\n~~~~',
            f'    <!--\n    {paragraph}',
            f'`` <!-- {paragraph} ``',
            f'``` invalid ` info\n\n{paragraph}',
        )
        # The last block's info string cannot open a backtick fence.
        page = self.page_with_winding('\n\n'.join(decoys))
        self.assert_dimensions_match(page, self.circuit)
        wrapped = paragraph.replace('1.6 µm traces', '1.6 <!-- fake 2 µm traces -->\nµm traces')
        self.assert_dimensions_match(self.page_with_winding(wrapped), self.circuit)

    def test_duplicate_quantity_anchors_precede_operand_validation(self):
        paragraph = winding_paragraph(self.page)
        for label, duplicate in (
            ('turn count', 'A literal `<!--`. The ???-turn coil has no dimensions.'),
            ('outside span', 'The outside span is unknown.'),
            ('trace width', 'Its ??? µm traces are missing.'),
            ('edge gap', 'Its ??? µm gaps are missing.'),
        ):
            with self.subTest(label=label):
                page = self.page_with_winding(f'{paragraph} {duplicate}')
                with self.assertRaisesRegex(ValueError, f'expected one {label} claim, found 2'):
                    printed_readings(page)

    def test_comments_and_other_definitions_cannot_supply_coil(self):
        coil = next(line for line in self.circuit.splitlines() if line.startswith('Xcoil '))
        sibling = f'* .subckt TANK\n.subckt SIBLING P RET\n{coil}\n.ends SIBLING\n'
        self.assert_dimensions_match(self.page, self.circuit + sibling)
        for replacement, error in (
            (f'* {coil}', 'expected one active Xcoil call in TANK, found 0'),
            ('Xcoil P RET other', 'invalid Xcoil call in TANK'),
            (f'{coil}\nXcoil malformed', 'expected one active Xcoil call in TANK, found 2'),
        ):
            with self.subTest(error=error):
                changed = self.circuit.replace(coil, replacement, 1) + sibling
                with self.assertRaisesRegex(ValueError, error):
                    emitted_dimensions(changed)
        duplicate = '.subckt TANK bad\n.ends TANK\n'
        with self.assertRaisesRegex(ValueError, 'expected one TANK definition, found 2'):
            emitted_dimensions(self.circuit + duplicate)

    def test_refuses_numbers_outside_emitted_syntax(self):
        for key, original, invalid in (
            ('DOUT', '80000', '8e4'),
            ('DOUT', '80000', '80000.0'),
            ('W', '1600', '1.6u'),
            ('W', '1600', '+1600'),
            ('S', '1500', '１500'),
            ('N', '4', '4.5'),
        ):
            with self.subTest(key=key, value=invalid):
                changed = self.circuit.replace(f'{key}={original}', f'{key}={invalid}', 1)
                with self.assertRaisesRegex(ValueError, f'invalid Xcoil parameter {key}='):
                    emitted_dimensions(changed)
        continued = self.circuit.replace('N=4', 'N=4\n* comment\n+ W=1600', 1)
        with self.assertRaisesRegex(ValueError, 'expected Xcoil parameters on a single card'):
            emitted_dimensions(continued)

    def test_requires_published_length_spelling(self):
        for original, invalid, quantity in (
            ('80 µm', '80.0 µm', r'outside span \(DOUT\)'),
            ('80 µm', '080 µm', r'outside span \(DOUT\)'),
            ('1.6 µm', '1.60 µm', r'trace width \(W\)'),
            ('1.6 µm', '1.6µm', r'trace width \(W\)'),
            ('1.6 µm', '1.6  µm', r'trace width \(W\)'),
        ):
            with self.subTest(reading=invalid):
                page = self.page.replace(original, invalid, 1)
                with self.assertRaisesRegex(ValueError, rf'invalid {quantity}.*{re.escape(invalid)}'):
                    printed_readings(page)

    def test_printed_decimal_conversion_is_exact(self):
        for invalid in ('8e1', '８0', '8`example`0'):
            with self.subTest(reading=invalid):
                page = self.page.replace('80 µm outside span', f'{invalid} µm outside span', 1)
                with self.assertRaisesRegex(ValueError, r'invalid outside span \(DOUT\)'):
                    printed_readings(page)
        precise = '80.000000000000000000000000000001'
        page = self.page.replace('80 µm outside span', f'{precise} µm outside span', 1)
        self.assertEqual(disagreements(page, self.circuit), [
            f'DOUT (outside span): README gives {precise} µm, emitted Xcoil gives 80000 nm',
        ])
