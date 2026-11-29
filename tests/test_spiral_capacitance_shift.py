# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the published MOM value and the finite-loss effect of a parallel shunt."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
LIMITS = 'docs/limits.md'
EXAMPLE = 'examples/inductor/tank/README.md'
PASSIVE = 'Passive and multiplier checks'
FREQUENCY = 'Frequency limits'
TANK_LEAD = 'In the [LC tank]'
PEAK_LEAD = 'At the predicted peak'
NOMINAL_START = re.compile(r'\bthe circuit model of a\b')
ADDITION_START = re.compile(r'\bAdding\b')

INTEGER = r'(?:0|[1-9][0-9]*)'
NOMINAL = re.compile(NOMINAL_START.pattern + rf' ({INTEGER}\.[0-9]{{3}}) pF MOM capacitor\b')
ADDITION = re.compile(
    ADDITION_START.pattern + rf' ([1-9][0-9]*) fF across the tank \(({INTEGER})% of the MOM value\) '
    rf'would already lower the calculated finite-loss peak by about ({INTEGER}\.[0-9]{{2}})%\.'
)

ATX = re.compile(r' {0,3}#{1,6}(?: +(.*))?')
SETEXT = re.compile(r' {0,3}(?:=+|-+) *')
FENCE = re.compile(r' {0,3}(`{3,}|~{3,})(.*)')
INLINE = re.compile(r'<!--.*?-->|(`+)', re.DOTALL)
TICKS = re.compile(r'`+')


def markdown_blocks(text):
    """Yield (is_heading, text) for headings and prose blocks in the kit pages."""
    paragraph = []
    fence = None
    in_comment = False
    for line in text.expandtabs(4).splitlines():
        if in_comment:
            in_comment = '-->' not in line
            continue
        marker = FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker and marker[1][0] == '`' and '`' in marker[2]:
            marker = None

        atx = ATX.fullmatch(line)
        if paragraph and SETEXT.fullmatch(line):
            yield True, ' '.join(paragraph)
            paragraph.clear()
            continue
        indented = line.startswith('    ')
        comment = not indented and line.lstrip(' ').startswith('<!--')
        if line.strip() and not (atx or marker or indented or comment):
            paragraph.append(line)
            continue

        if paragraph:
            yield False, '\n'.join(paragraph)
            paragraph.clear()
        if atx:
            yield True, re.sub(r'(?:^| +)#+ *$', '', atx[1] or '')
        elif marker:
            fence = marker[1]
        elif comment:
            in_comment = '-->' not in line

    if paragraph:
        yield False, '\n'.join(paragraph)


def inline_prose(block):
    """Remove comments and keep code spans opaque within a single block."""
    pieces = []
    cursor = 0
    while token := INLINE.search(block, cursor):
        pieces.append(block[cursor:token.start()])
        cursor = token.end()
        if token[1] is None:
            continue
        closing = next((run for run in TICKS.finditer(block, cursor) if run[0] == token[0]), None)
        if closing is None:
            pieces.append(token[0])
        else:
            pieces.append('\0')
            cursor = closing.end()
    pieces.append(block[cursor:])
    return ' '.join(''.join(pieces).split())


def exactly_one(candidates, label):
    if len(candidates) != 1:
        raise ValueError(f'{label}: expected 1, found {len(candidates)}')
    return candidates[0]


def owned_paragraph(text, title, lead, path):
    blocks = list(markdown_blocks(text))
    start = exactly_one([index for index, (heading, body) in enumerate(blocks)
                         if heading and inline_prose(body) == title], f'{path}: {title} heading')
    lead_start = re.compile(re.escape(lead) + r'(?!\w)')
    matches = []
    for heading, body in blocks[start+1:]:
        if heading:
            break
        prose = inline_prose(body)
        if lead_start.match(prose):
            matches.append(prose)
    return exactly_one(matches, f'{path}: {title} paragraph lead-in')


def printed_values(limits, example):
    tank = owned_paragraph(limits, PASSIVE, TANK_LEAD, LIMITS)
    peak = owned_paragraph(example, FREQUENCY, PEAK_LEAD, EXAMPLE)
    nominal_start = exactly_one(list(NOMINAL_START.finditer(tank)), f'{LIMITS}: nominal-C claim')
    addition_start = exactly_one(list(ADDITION_START.finditer(peak)), f'{EXAMPLE}: added-capacitance claim')
    nominal = NOMINAL.match(tank, nominal_start.start())
    addition = ADDITION.match(peak, addition_start.start())
    if nominal is None:
        raise ValueError(f'{LIMITS}: malformed nominal-C claim')
    if addition is None:
        raise ValueError(f'{EXAMPLE}: malformed added-capacitance claim')
    return nominal[1], *addition.groups()


@dataclass(frozen=True)
class Comparison:
    nominal_pf: float
    before_hz: float
    after_hz: float
    mom_percent: float
    peak_decrease: float
    disagreements: dict[str, str]


def compare(rlc, limits, example):
    printed_pf, added_ff, printed_mom, printed_peak = printed_values(limits, example)
    added_f = int(added_ff) * 1e-15
    # Only the parallel capacitance changes in the hypothetical circuit.
    shunted = replace(rlc, c=rlc.c + added_f)
    before_hz = rlc.response()['peak_hz']
    after_hz = shunted.response()['peak_hz']
    nominal_pf = rlc.c * 1e12
    mom_percent = 100 * added_f / rlc.c
    peak_decrease = 100 * (before_hz - after_hz) / before_hz
    readings = (
        ('nominal-C', LIMITS, printed_pf, f'{nominal_pf:.3f}', ' pF'),
        ('MOM-fraction', EXAMPLE, printed_mom, f'{mom_percent:.0f}', '%'),
        ('peak-shift', EXAMPLE, printed_peak, f'{peak_decrease:.2f}', '%'),
    )
    disagreements = {label: f'{path} prints {printed}{unit}, calculated {expected}{unit}'
                     for label, path, printed, expected, unit in readings if printed != expected}
    return Comparison(nominal_pf, before_hz, after_hz, mom_percent, peak_decrease, disagreements)


LIMITS_PARAGRAPH = (
    'In the [LC tank](guide/spiral-inductor.md), the circuit model of a 1.402 pF\n'
    'MOM capacitor across a grounded four-turn coil gives a 2.88 GHz impedance peak.'
)
EXAMPLE_PARAGRAPH = (
    "At the predicted peak the model's inductive reactance (about 38 Ω) exceeds\n"
    'its DC series resistance (21.55 Ω), so the circuit has a clear peak.\n'
    'Adding 28 fF across the tank (2% of the MOM value) would\n'
    'already lower the calculated finite-loss peak by about 1.05%.'
)


def section(title, body):
    return f'## {title}\n\n{body}\n'


@unittest.skipUnless(kit_version() >= (1, 2), 'The spiral tank requires release 1.2')
class SpiralCapacitanceShiftTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import bench

        cls.rlc = bench.components()
        cls.limits = (ROOT/LIMITS).read_text(encoding='utf-8')
        cls.example = (ROOT/EXAMPLE).read_text(encoding='utf-8')

    def assert_checkout_claims(self):
        result = compare(self.rlc, self.limits, self.example)
        self.assertEqual(result.disagreements, {})

    @contextmanager
    def control(self, **details):
        with self.subTest(**details):
            yield
        with self.subTest(**details, pages='checkout'):
            self.assert_checkout_claims()

    def test_published_capacitance_and_peak_shift(self):
        self.assert_checkout_claims()

    def test_capacitance_and_shift_controls(self):
        rlc = self.rlc
        limits = section(PASSIVE, LIMITS_PARAGRAPH)
        example = section(FREQUENCY, EXAMPLE_PARAGRAPH)
        ideal_drop = 100 * (rlc.f0 - replace(rlc, c=rlc.c + 28e-15).f0) / rlc.f0
        halved = example.replace('28 fF', '14 fF')
        for name, limits_copy, example_copy, diagnoses in (
            ('nominal value', limits.replace('1.402', '1.420'), example, ['nominal-C']),
            ('ideal decrease', limits, example.replace('1.05%', f'{ideal_drop:.2f}%'), ['peak-shift']),
            ('halved shunt', limits, halved, ['MOM-fraction', 'peak-shift']),
            ('consistent halved shunt', limits, halved.replace('2%', '1%').replace('1.05%', '0.53%'), []),
        ):
            with self.control(name=name):
                self.assertEqual(list(compare(rlc, limits_copy, example_copy).disagreements), diagnoses)

    def test_heading_and_paragraph_ownership(self):
        for path, title, lead, body in (
            (LIMITS, PASSIVE, TANK_LEAD, LIMITS_PARAGRAPH),
            (EXAMPLE, FREQUENCY, PEAK_LEAD, EXAMPLE_PARAGRAPH),
        ):
            for edit, diagnosis in (
                ('### Child\n\n' + body, 'paragraph lead-in: expected 1, found 0'),
                ('Child\n-----\n\n' + body, 'paragraph lead-in: expected 1, found 0'),
                (body + '\n\n' + lead + ' malformed', 'paragraph lead-in: expected 1, found 2'),
                (body + f'\n\n{title}\n=====\n', 'heading: expected 1, found 2'),
            ):
                with self.control(path=path, edit=edit), self.assertRaisesRegex(ValueError, diagnosis):
                    owned_paragraph(section(title, edit), title, lead, path)

        example_copy = self.example + '\n\n' + section(FREQUENCY + ' <!-- note -->', EXAMPLE_PARAGRAPH)
        diagnosis = f'{EXAMPLE}: {FREQUENCY} heading: expected 1, found 2'
        with self.control(diagnosis=diagnosis), self.assertRaisesRegex(ValueError, re.escape(diagnosis)):
            printed_values(self.limits, example_copy)

    def test_counts_claims_before_checking_spelling(self):
        limits = section(PASSIVE, LIMITS_PARAGRAPH)
        example = section(FREQUENCY, EXAMPLE_PARAGRAPH)
        for limits_copy, example_copy, diagnosis in (
            (limits, example.replace('\nAdding', '\n\nAdding'), 'added-capacitance claim: expected 1, found 0'),
            (limits + 'The note repeats the circuit model of a ?\n', example,
             'nominal-C claim: expected 1, found 2'),
            (limits, example + 'Adding an unknown amount.\n', 'added-capacitance claim: expected 1, found 2'),
            (limits, example + '``<!-- a ` literal`` Adding an unknown amount. -->\n',
             'added-capacitance claim: expected 1, found 2'),
            (limits.replace('1.402 pF', '1.4020 pF'), example, 'malformed nominal-C claim'),
            (limits, example.replace('28 fF', '2.8e1 fF'), 'malformed added-capacitance claim'),
            (limits, example.replace('1.05%', '`1.05`%'), 'malformed added-capacitance claim'),
        ):
            with self.control(diagnosis=diagnosis), self.assertRaisesRegex(ValueError, diagnosis):
                printed_values(limits_copy, example_copy)

    def test_code_and_comments_hide_heading_and_claim_lookalikes(self):
        limits = f'{PASSIVE}\n-------\n\n' + LIMITS_PARAGRAPH.replace('1.402 pF', '1.402\npF')
        example = section(FREQUENCY + ' ##', EXAMPLE_PARAGRAPH.replace('Adding 28', 'Adding\n28'))
        claim = 'At the predicted peak. Adding a malformed amount.'
        decoy = section(FREQUENCY, claim)
        for hidden in (
            f'```md\n{decoy}````\n',
            f'~~~md containing a `\n{decoy}~~~\n',
            f'    {claim}\n',
            f'<!--\n\n{decoy}-->\n',
        ):
            with self.control(hidden=hidden):
                self.assertEqual(printed_values(limits, hidden + '\n' + example + '\n' + hidden),
                                 ('1.402', '28', '2', '1.05'))
        inline = example.replace('1.05%.', '1.05%<!-- Adding an unknown amount. -->.')
        inline += '`Adding again` is code.\n'
        with self.control(edit='inline comment and code'):
            self.assertEqual(printed_values(limits, inline), ('1.402', '28', '2', '1.05'))

    def test_invalid_fence_and_cross_block_span_leave_visible_duplicates(self):
        limits = section(PASSIVE, LIMITS_PARAGRAPH)
        example = section(FREQUENCY, EXAMPLE_PARAGRAPH)
        duplicate = 'At the predicted peak. Adding a malformed amount.'
        for text in (
            example + '\n```bad`info\n\n' + duplicate + '\n```\n',
            example.rstrip() + ' `\n\n' + duplicate + ' `\n',
        ):
            diagnosis = 'paragraph lead-in: expected 1, found 2'
            with self.control(text=text), self.assertRaisesRegex(ValueError, diagnosis):
                printed_values(limits, text)
