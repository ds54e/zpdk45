# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the limits page's tank temperature to the installed nominal bench."""
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import kit_version
from tests.test_inductor_tank_drive import ATX, COMMENT_OPEN, FENCE_OPEN, INDENTED, INLINE, SETEXT


ROOT = Path(__file__).resolve().parents[1]
PAGE = 'docs/limits.md'
DECK = 'sim/nominal.cir'
HEADING = 'Passive and multiplier checks'
LEAD = 'In the [LC tank](guide/spiral-inductor.md),'
NOMINAL_C = Decimal('27')
TEMPERATURE_COMMENT = '<!-- It also runs at 37 °C. -->'
DECIMAL = r'-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?'
PRINTED_TEMPERATURE = re.compile(rf'{DECIMAL}\s+°C')
# Recognize temperature units before checking the operand and exact unit spelling.
PRINTED_CANDIDATE = re.compile(
    r'(?P<operand>[^\s°(),;:!?]+)(?:\s*°[^\s(),;:!?.]+|\s+(?:Celsius|Fahrenheit|Kelvin|[CFK])\b)',
    re.I,
)
CARD_TEMPERATURE = re.compile(rf'\.temp[ \t]+({DECIMAL})')
TEMPERATURE_WORD = r'temp(?:erature)?'
TEMPERATURE_COMMAND = re.compile(rf'\.?{TEMPERATURE_WORD}\b', re.I)
OPTION_COMMAND = re.compile(r'\.?(?:opt|option|options)\b', re.I)
SET_COMMAND = re.compile(r'(?:set|unset)\b', re.I)
CONTROL_TARGET = re.compile(rf'(?:let|alter|alterparam|setcirc)\b[\s(]*{TEMPERATURE_WORD}\b', re.I)
TEMPERATURE_SWEEP = re.compile(rf'\.?(?:dc|step)\b[\s(]+{TEMPERATURE_WORD}\b', re.I)
TEMPERATURE_KEY = re.compile(TEMPERATURE_WORD, re.I)
OPTION_FIELD = re.compile(r'''([A-Za-z_][\w.]*) (?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s,)]+))?''', re.X)
ASSIGNMENT = re.compile(r'(?<!\S)([a-zA-Z_][a-zA-Z_0-9]*)\s*=')
COMMENT_OR_QUOTE = re.compile(r""" "(?:\\.|[^"\\])*" | '(?:\\.|[^'\\])*'
                                 | (?P<comment>;|//|(?<=[ \t,])\$) """, re.X)


def prose_blocks(page):
    """Yield (heading, line number, text) before interpreting inline markup."""
    paragraph = []
    start = None
    fence_close = None
    in_comment = False
    for number, line in enumerate(page.splitlines(), 1):
        if fence_close:
            if fence_close.fullmatch(line):
                fence_close = None
            continue
        if in_comment:
            in_comment = '-->' not in line
            continue
        if paragraph and SETEXT.fullmatch(line):
            yield True, start, '\n'.join(paragraph)
            paragraph.clear()
            continue
        if not paragraph and INDENTED.match(line):
            continue

        heading = ATX.fullmatch(line)
        fence = FENCE_OPEN.fullmatch(line)
        comment = COMMENT_OPEN.match(line)
        if heading or fence or comment or not line.strip():
            if paragraph:
                yield False, start, '\n'.join(paragraph)
                paragraph.clear()
            if heading:
                title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', heading[1] or '')
                yield True, number, title
            if fence:
                marker = fence[1] or fence[2]
                fence_close = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
            if comment:
                in_comment = '-->' not in line[comment.end():]
            continue

        if not paragraph:
            start = number
        paragraph.append(line)
    if paragraph:
        yield False, start, '\n'.join(paragraph)


def visible_text(text, *, heading):
    def replace(span):
        if not span['code']:
            return ''
        if heading:
            width = len(span['quote'])
            return span['code'][width:-width]
        # Keep a boundary so markup cannot join pieces into a prose claim.
        return '\0'

    return INLINE.sub(replace, text)


def only(items, label, source):
    if len(items) != 1:
        detail = ' (missing)' if not items else ' (lines ' + ', '.join(
            str(number) for number, _ in items) + ')'
        raise ValueError(f'{source}: expected one {label}, found {len(items)}{detail}')
    return items[0]


def tank_paragraph(page):
    blocks = list(prose_blocks(page))
    _, section = only([(number, index) for index, (heading, number, text) in enumerate(blocks)
                       if heading and ' '.join(visible_text(text, heading=True).split()) == HEADING],
                      f'{HEADING} heading', PAGE)
    candidates = []
    for heading, number, text in blocks[section + 1:]:
        if heading:
            break
        if ' '.join(visible_text(text, heading=False).split()).startswith(LEAD):
            candidates.append((number, text))
    return only(candidates, 'LC tank paragraph', PAGE)


def finite_decimal(operand, source):
    try:
        value = Decimal(operand)
    except InvalidOperation:
        raise ValueError(f'{source}: invalid temperature number {operand!r}') from None
    if not isfinite(value):
        raise ValueError(f'{source}: expected a finite temperature, found {operand!r}')
    return value


def published_temperature_claim(paragraph, source):
    candidates = list(PRINTED_CANDIDATE.finditer(visible_text(paragraph, heading=False)))
    if not candidates:
        raise ValueError(f'{source}: invalid temperature clause: no visible temperature reading')
    if len(candidates) != 1:
        raise ValueError(f'{source}: expected one temperature clause, found {len(candidates)}')
    reading, = candidates
    if not PRINTED_TEMPERATURE.fullmatch(reading[0]):
        raise ValueError(f'{source}: invalid temperature clause: {reading[0]!r}')
    return reading


def published_temperature(page):
    number, paragraph = tank_paragraph(page)
    source = f'{PAGE}:{number}'
    reading = published_temperature_claim(paragraph, source)
    return finite_decimal(reading['operand'], source)


def deck_cards(deck):
    """Yield logical cards with their first physical line number, after the title."""
    card = ''
    start = None
    in_control = False
    for number, raw in enumerate(deck.splitlines()[1:], 2):
        line = raw.strip(' \t')
        if not line or line.startswith(('*', '#', '$')):
            continue
        # A dollar followed by a name can expand a variable in a control command.
        comment = next((token for token in COMMENT_OR_QUOTE.finditer(line) if token['comment']
                        and (token[0] != '$' or not in_control or line[token.end():].startswith(' '))), None)
        if comment:
            line = line[:comment.start()].rstrip(' \t')
        if not line:
            continue
        if line.startswith('+'):
            if not card:
                raise ValueError(f'{DECK}:{number}: orphan continuation')
            card += '\n' + line[1:].lstrip(' \t')
        else:
            if card:
                yield start, card
            start, card = number, line
            directive = line.split()[0].lower()
            if directive in ('.control', '.endc'):
                in_control = directive == '.control'
    if card:
        yield start, card


def has_temperature_option(card, command):
    return command and any(TEMPERATURE_KEY.fullmatch(key)
                           for key in OPTION_FIELD.findall(card[command.end():]))


def top_level_temperature_card(deck):
    candidates = []
    depth = 0
    control = False
    for number, card in deck_cards(deck):
        source = f'{DECK}:{number}'
        directive, *operands = card.split(maxsplit=1)
        directive = directive.lower()
        arguments = operands[0] if operands else ''
        if control:
            if directive == '.endc':
                control = False
            elif (TEMPERATURE_COMMAND.match(card) or CONTROL_TARGET.match(card) or TEMPERATURE_SWEEP.match(card)
                  or has_temperature_option(card, SET_COMMAND.match(card) or OPTION_COMMAND.match(card))):
                raise ValueError(f'{source}: competing temperature setting in control: {card!r}')
        elif directive == '.control':
            control = True
        elif directive == '.subckt':
            depth += 1
        elif directive == '.ends':
            if not depth:
                raise ValueError(f'{source}: .ends outside a subcircuit')
            depth -= 1
        elif directive == '.end' and not depth:
            break
        elif not depth and TEMPERATURE_COMMAND.match(card):
            candidates.append((number, card))
        elif not depth and has_temperature_option(card, OPTION_COMMAND.match(card)):
            raise ValueError(f'{source}: competing temperature setting in option: {card!r}')
        elif not depth and TEMPERATURE_SWEEP.match(card):
            raise ValueError(f'{source}: competing temperature sweep: {card!r}')
        elif not directive.startswith('.'):
            seen = set()
            for key in ASSIGNMENT.findall(arguments.lower()):
                if key in seen:
                    raise ValueError(f'{source}: {directive} repeats instance parameter {key}')
                seen.add(key)
    else:
        raise ValueError(f'{DECK}: missing .end outside control and subcircuits')

    return only(candidates, 'top-level .temp card', DECK)


def installed_temperature(deck):
    number, card = top_level_temperature_card(deck)
    source = f'{DECK}:{number}'
    reading = CARD_TEMPERATURE.fullmatch(card)
    if not reading:
        raise ValueError(f'{source}: invalid .temp card, expected one ASCII decimal operand: {card!r}')
    return finite_decimal(reading[1], source)


def installed_file_disagreements(page, deck):
    readings = ((PAGE, published_temperature(page.read_text(encoding='utf-8'))),
                (DECK, installed_temperature(deck.read_text(encoding='utf-8'))))
    # Agreement with the fixed nominal condition also requires pairwise agreement.
    return [f'{source}: expected {NOMINAL_C} °C, found {value} °C'
            for source, value in readings if value != NOMINAL_C]


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral tank requires release 1.2')
class TankTemperatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=scratch)))
        kit = cls.work / 'kit'
        generate(kit)
        cls.page = ROOT / PAGE
        cls.deck = install(kit) / DECK

    def test_installed_nominal_temperature_matches_limits(self):
        errors = installed_file_disagreements(self.page, self.deck)
        self.assertFalse(errors, '\n'.join(errors))

    def test_page_temperature_drift_and_restoration(self):
        original_page = self.page.read_text(encoding='utf-8')
        original_deck = self.deck.read_text(encoding='utf-8')
        number, paragraph = tank_paragraph(original_page)
        first, newline, rest = paragraph.partition('\n')
        commented = f'{first} {TEMPERATURE_COMMENT}{newline}{rest}'
        original_page = self.replace_once(original_page, paragraph, commented)
        altered = self.with_published_operand(number, commented, '37')
        self.assertIn(TEMPERATURE_COMMENT, altered)
        self.assert_temperature_drift(original_page, original_deck, PAGE, 37,
                                      self.replace_once(original_page, commented, altered))

    def test_deck_temperature_drift_and_restoration(self):
        original_page = self.page.read_text(encoding='utf-8')
        original_deck = self.deck.read_text(encoding='utf-8')
        nested = '\n.temp 27\n.ends TANK\n'
        original_deck = self.replace_once(original_deck, '\n.ends TANK\n', nested)
        altered = self.with_temp_card(original_deck, '.temp 57')
        self.assertIn(nested, altered)
        self.assert_temperature_drift(original_page, original_deck, DECK, 57, altered)

    def assert_temperature_drift(self, original_page, original_deck, changed, observed, text):
        copy = self.work / f'{observed}-degrees'
        page, deck = copy / PAGE, copy / DECK
        for path, original in ((page, original_page), (deck, original_deck)):
            path.parent.mkdir(parents=True)
            path.write_text(original, encoding='utf-8')
        self.assertEqual(installed_file_disagreements(page, deck), [])
        fault = copy / changed
        original = fault.read_bytes()
        try:
            fault.write_text(text, encoding='utf-8')
            self.assertEqual(installed_file_disagreements(page, deck),
                             [f'{changed}: expected 27 °C, found {observed} °C'])
        finally:
            fault.write_bytes(original)
        self.assertEqual(installed_file_disagreements(page, deck), [])

    def replace_once(self, text, old, new):
        self.assertEqual(text.count(old), 1)
        return text.replace(old, new)

    def with_published_operand(self, number, paragraph, replacement):
        reading = published_temperature_claim(paragraph, f'{PAGE}:{number}')
        start, end = reading.span('operand')
        # Translate the visible span back through preceding inline markup.
        for span in INLINE.finditer(paragraph):
            if span.start() >= end:
                break
            self.assertLessEqual(span.start(), start, 'temperature operand must be contiguous')
            removed = len(span[0]) - (1 if span['code'] else 0)
            start += removed
            end += removed
        return paragraph[:start] + replacement + paragraph[end:]

    def with_temp_card(self, deck, replacement):
        number, _ = top_level_temperature_card(deck)
        lines = deck.splitlines(keepends=True)
        line = lines[number - 1]
        lines[number - 1] = replacement + line[len(line.rstrip('\r\n')):]
        return ''.join(lines)

    def test_deck_temperature_card_count_and_dialect(self):
        deck = self.deck.read_text(encoding='utf-8')
        for changed, error in (
            (self.with_temp_card(deck, '* .temp 27'), r': expected one top-level \.temp card, found 0'),
            (self.replace_once(deck, '\n.endc\n', '\n.endc\n.temp broken\n'),
             r': expected one top-level \.temp card, found 2 \(lines \d+, \d+\)'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, re.escape(DECK) + error):
                installed_temperature(changed)

        for card in ('.temp 2_7', '.temp ٢٧', '.temp 27C', '.temp=27', '.temp 27 57',
                     '.temp 27$extra', '.temperature 27', '.temp 1e999',
                     '.temp +27', '.temp .5', '.temp 27.'):
            reason = 'expected a finite temperature' if card.endswith('1e999') else r'invalid \.temp card'
            with (self.subTest(card=card),
                  self.assertRaisesRegex(ValueError, rf'{DECK}:\d+: {reason}.*{re.escape(card.split()[-1])}')):
                installed_temperature(self.with_temp_card(deck, card))

    def test_deck_temperature_settings_compete(self):
        deck = self.deck.read_text(encoding='utf-8')
        for old, new, scope, card in (
            ('\n.endc\n', '\n.endc\n.options reltol=1e-6 temp=57\n', 'option', r'\.options.*temp=57'),
            ('\n.control\n', '\n.control\nset temp = 57\n', 'control', r'set temp = 57'),
            ('\n.endc\n', '\n.endc\n.option temperature=57\n', 'option', r'\.option temperature=57'),
            ('\n.endc\n', '\n.endc\n.options(temp=57)\n', 'option', r'\.options\(temp=57\)'),
            ('\n.control\n', '\n.control\nset temp=57 $ annotation\n', 'control', r'set temp=57'),
            ('\n.control\n', '\n.control\nset $other temp=57\n', 'control', r'set \$other temp=57'),
            ('\n.control\n', '\n.control\ndc temp 27 57 1\n', 'control', r'dc temp 27 57 1'),
        ):
            with (self.subTest(scope=scope, card=new),
                  self.assertRaisesRegex(ValueError, rf'{DECK}:\d+: competing temperature setting in {scope}:.*{card}')):
                installed_temperature(self.replace_once(deck, old, new))
        circuit_sweep = self.replace_once(deck, '\n.endc\n', '\n.endc\n.dc temp 27 57 1\n')
        with self.assertRaisesRegex(ValueError, rf'{DECK}:\d+: competing temperature sweep'):
            installed_temperature(circuit_sweep)

    def test_repeated_instance_parameter_is_rejected(self):
        deck = self.deck.read_text(encoding='utf-8')
        coil, = [line for line in deck.splitlines() if line.startswith('Xcoil ')]
        name, _, _, _, parameter, *_ = coil.split()
        key = parameter.split('=')[0].lower()
        changed = self.replace_once(deck, coil, f'{coil} {key}=0')
        with self.assertRaisesRegex(ValueError, rf'{DECK}:\d+: {name.lower()} repeats instance parameter {key}'):
            installed_temperature(changed)

    def test_deck_title_comments_and_nested_definitions_are_outside_count(self):
        deck = self.deck.read_text(encoding='utf-8')
        _, _, circuit = deck.partition('\n')
        circuit = self.replace_once(circuit, '\n.ends TANK\n',
                                    '\n.subckt nested a b\n.temp broken\n.ends nested\n.ends TANK\n')
        changed = f'.temp title\n* .temp 57\n{circuit}.temp after_end\n'
        self.assertEqual(installed_temperature(changed), NOMINAL_C)

    def test_unrelated_deck_settings_and_decimal_exponent_are_accepted(self):
        deck = self.deck.read_text(encoding='utf-8')
        changed = re.sub(r'^set numdgt=[^\n]+\n', '', deck, flags=re.M)
        changed = self.replace_once(changed, '\n.control\n',
                                    '\n.control\nset numdgt=13\nset label="a temp reading"\n'
                                    'let z = v(temp)\nwrdata probe.dat temp\n')
        changed = self.replace_once(changed, '\n.endc\n', '\n.endc\n.options tnom=57 reltol=2e-6\n')
        changed = self.with_temp_card(changed, '.temp 2.7e+1 ; explanatory comment')
        self.assertEqual(installed_temperature(changed), NOMINAL_C)

    def page_with(self, prose, heading=f'## {HEADING}'):
        return f'{heading}\n\n{prose}\n\n## Another section\n'

    def test_page_heading_and_paragraph_counts_precede_temperature_validation(self):
        bad = f'{LEAD} at broken kelvin.'
        for page, error in (
            (self.page_with(f'### Child heading\n\n{bad}'), 'expected one LC tank paragraph, found 0'),
            (self.page_with(f'Child heading\n-------------\n\n{bad}'), 'expected one LC tank paragraph, found 0'),
            (self.page_with(f'{bad}\n\n{bad}'), 'expected one LC tank paragraph, found 2'),
            (self.page_with(f'{bad}\n\n{HEADING} <!-- draft -->\n============================'),
             f'expected one {HEADING} heading, found 2'),
        ):
            with self.subTest(page=page), self.assertRaisesRegex(ValueError, error):
                published_temperature(page)

        page = self.page.read_text(encoding='utf-8')
        _, paragraph = tank_paragraph(page)
        moved = self.replace_once(page, paragraph, f'### Tank\n\n{paragraph}')
        with self.assertRaisesRegex(ValueError, 'expected one LC tank paragraph, found 0'):
            published_temperature(moved)

    def test_page_counts_malformed_second_temperature(self):
        for extra in ('It also runs at broken kelvin.', 'A literal `<!--`. It runs at broken °Q.'):
            with (self.subTest(extra=extra),
                  self.assertRaisesRegex(ValueError, 'expected one temperature clause, found 2')):
                published_temperature(self.page_with(f'{LEAD} it runs at 27 °C. {extra} <!-- draft -->'))

    def test_page_counts_temperatures_across_the_paragraph(self):
        for prose in ('it runs at 27 °C and 57 °C.',
                      'it runs at 27 °C; the band is 37 °C.',
                      'it runs at 27 °C.\n    It also runs at 37 °C.'):
            with (self.subTest(prose=prose),
                  self.assertRaisesRegex(ValueError, 'expected one temperature clause, found 2')):
                published_temperature(self.page_with(f'{LEAD} {prose}'))

    def test_page_refuses_handwritten_temperature_syntax(self):
        for operand in ('27°C', '27 °F', '27 Celsius', '2_7 °C', '２７ °C', '`27 °C`',
                        '+27 °C', '.5 °C', '27. °C'):
            with self.subTest(operand=operand), self.assertRaisesRegex(ValueError, 'invalid temperature clause'):
                published_temperature(self.page_with(f'{LEAD} it runs at {operand}.'))

    def test_page_block_boundaries_and_comments(self):
        claim = f'{LEAD} it runs at 27 °C.'
        for prose in (
            f'{claim} Another reading at\n\n37 °C.',
            f'{claim}\n\n```markdown\n{LEAD} it runs at broken °C.\n```',
            f'{claim}\n~~~ markdown\n{LEAD} it runs at broken °C.\n~~~',
            f'{claim}\n\n    {LEAD} it runs at broken °C.',
            f'{claim}\n<!--\n{LEAD} it runs at broken °C.\n-->',
            f'{claim} {TEMPERATURE_COMMENT}',
        ):
            with self.subTest(prose=prose):
                self.assertEqual(published_temperature(self.page_with(prose)), NOMINAL_C)

    def test_invalid_backtick_fence_does_not_hide_paragraph(self):
        prose = f'```invalid`info\n\n{LEAD} it runs at 37 °C.\n\n```'
        self.assertEqual(published_temperature(self.page_with(prose)), Decimal('37'))

    def test_inline_span_cannot_cross_fence_or_paragraph_boundary(self):
        for gap in ('\n\n', '\n~~~\nignored\n~~~\n'):
            prose = f'Unmatched `{gap}` a literal closer.\n\n{LEAD} it runs at 27 °C.'
            with self.subTest(gap=gap):
                self.assertEqual(published_temperature(self.page_with(prose)), NOMINAL_C)
        prose = f'{LEAD} this ` stays visible at 37 °C.\n\n`'
        self.assertEqual(published_temperature(self.page_with(prose)), Decimal('37'))

    def test_rewrapped_visible_claim_is_accepted(self):
        page = self.page.read_text(encoding='utf-8')
        number, paragraph = tank_paragraph(page)
        rewrapped = ' '.join(paragraph.split()).replace('at ', 'at\n', 1)
        wrapped = self.replace_once(page, paragraph, rewrapped)
        self.assertEqual(published_temperature(wrapped), NOMINAL_C)
        commented = '## Passive and <!-- draft --> multiplier checks ##'
        self.assertEqual(published_temperature(self.page_with(f'{LEAD} at 27 °C.', commented)),
                         NOMINAL_C)
        exponent = self.with_published_operand(number, rewrapped, '2.7e+1')
        self.assertEqual(published_temperature(self.replace_once(wrapped, rewrapped, exponent)), NOMINAL_C)
