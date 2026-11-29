# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the tank README's nominal coil values and peak reactance."""

from math import pi, sqrt
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


README = Path(__file__).resolve().parents[1] / 'examples/inductor/tank/README.md'
COIL_TITLE = 'Current-driven LC tank'
COIL_LEAD = 'The four-turn coil'
NOMINAL = 'nominal component values'
PEAK_TITLE = 'Frequency limits'
PEAK_LEAD = 'At the predicted peak'
REACTANCE = 'inductive reactance'
DC_RESISTANCE = 'DC series resistance'
DIRECTION = 'exceeds'


def section_paragraph(blocks, title, lead):
    from tests.test_inductor_tank_drive import INLINE, only

    start = only([i for i, block in enumerate(blocks) if block == (True, title)], f'{title} section')
    paragraphs = []
    for heading, lines in blocks[start + 1:]:
        if heading:
            break
        # Keep a marker for code so it cannot join separate pieces of a printed operand.
        prose = INLINE.sub(lambda span: '\0' if span['code'] else '', '\n'.join(lines))
        prose = ' '.join(prose.split())
        if re.match(rf'{re.escape(lead)}\b', prose):
            paragraphs.append(prose)
    return only(paragraphs, f'paragraph beginning {lead!r} in {title}')


def printed_values(page):
    from tests.test_inductor_tank_drive import only, readme_blocks

    blocks = list(readme_blocks(page))
    coil = section_paragraph(blocks, COIL_TITLE, COIL_LEAD)
    peak = section_paragraph(blocks, PEAK_TITLE, PEAK_LEAD)
    # Count the claims by their wording before checking their operands.
    nominal, reactance, dc = (
        only(list(re.finditer(rf'\b{wording}\b', paragraph, re.IGNORECASE)), f'{wording} claim')
        for paragraph, wording in ((coil, NOMINAL), (peak, REACTANCE), (peak, DC_RESISTANCE))
    )

    nominal_clause = coil[nominal.end():]
    components = re.match(r' are ([^,]*), (.*?) and ', nominal_clause)
    if not components:
        raise ValueError('nominal coil resistance and inductance: '
                         "expected 'are <resistance in Ω>, <inductance in nH> and ...', "
                         f'found {nominal_clause.partition(". ")[0].strip()!r}')

    peak_clause = peak[reactance.end():dc.start()]
    peak_reading = re.match(r' \(([^()]*)\) ', peak_clause)
    if not peak_reading:
        raise ValueError("peak reactance: expected '(about <whole-ohm value> Ω)', "
                         f'found {peak_clause.strip()!r}')
    direction_text = peak_clause[peak_reading.end():].strip()
    direction = re.fullmatch(r'(?:(.+?) )?its', direction_text)
    if not direction:
        raise ValueError(f"peak comparison: expected '{DIRECTION} its', found {direction_text!r}")
    if direction[1] is None:
        raise ValueError(f'peak comparison: expected {DIRECTION!r}, found <missing>')

    dc_clause = peak[dc.end():]
    resistance = re.match(r' \(([^()]*)\)', dc_clause)
    if not resistance:
        raise ValueError("DC series resistance: expected '(<resistance in Ω>)', "
                         f'found {dc_clause.partition(", ")[0].strip()!r}')

    return {
        'nominal coil resistance': components[1],
        'nominal coil inductance': components[2],
        'peak reactance': peak_reading[1],
        'DC series resistance': resistance[1],
        'peak comparison': direction[1],
    }


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral tank requires kit 1.2')
class TankReactanceReadmeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import bench

        cls.rlc = bench.components()
        r, l, c = cls.rlc.r, cls.rlc.l, cls.rlc.c
        loss = r**2 * c / l
        cls.peak_hz = sqrt((sqrt(1 + 2 * loss) - loss) / (l * c)) / (2 * pi)
        cls.reactance = 2 * pi * cls.peak_hz * l
        cls.expected = {
            'nominal coil resistance': f'{r:.2f} Ω',
            'nominal coil inductance': f'{l * 1e9:.3f} nH',
            'peak reactance': f'about {cls.reactance:.0f} Ω',
            'DC series resistance': f'{r:.2f} Ω',
            'peak comparison': DIRECTION,
        }

    def assert_values(self, page):
        for quantity, observed in printed_values(page).items():
            expected = self.expected[quantity]
            if observed != expected:
                self.fail(f'{quantity}: README gives {observed!r}, expected {expected!r}')
        self.assertGreater(self.reactance, self.rlc.r,
                           'peak comparison requires winding reactance to exceed DC series resistance')

    def test_published_values_match(self):
        self.assert_values(README.read_text(encoding='utf-8'))

    def control_page(self, *, coil_suffix='', peak_suffix=''):
        from tests.test_inductor_tank_drive import readme_blocks

        blocks = list(readme_blocks(README.read_text(encoding='utf-8')))
        coil = section_paragraph(blocks, COIL_TITLE, COIL_LEAD)
        peak = section_paragraph(blocks, PEAK_TITLE, PEAK_LEAD)
        return f'# {COIL_TITLE}\n\n{coil}{coil_suffix}\n\n## {PEAK_TITLE}\n\n{peak}{peak_suffix}\n'

    def with_change(self, original, replacement):
        page = self.control_page()
        self.assertEqual(page.count(original), 1)
        return page.replace(original, replacement)

    def assert_wrong_value(self, page, quantity, observed):
        diagnostic = f'{quantity}: README gives {observed!r}, expected {self.expected[quantity]!r}'
        with self.assertRaisesRegex(AssertionError, re.escape(diagnostic)):
            self.assert_values(page)

    def test_port_impedance_and_ideal_frequency_are_refused(self):
        correct = f'{REACTANCE} ({self.expected["peak reactance"]})'
        for wrong in (abs(self.rlc.impedance(self.peak_hz)), 2 * pi * self.rlc.f0 * self.rlc.l):
            observed = f'about {wrong:.0f} Ω'
            with self.subTest(observed=observed):
                page = self.with_change(correct, f'{REACTANCE} ({observed})')
                self.assert_wrong_value(page, 'peak reactance', observed)

    def test_coil_values_and_comparison_are_checked_independently(self):
        resistance = self.expected['nominal coil resistance']
        inductance = self.expected['nominal coil inductance']
        for quantity, original, replacement, observed in (
            ('nominal coil resistance', f'{NOMINAL} are {resistance},', f'{NOMINAL} are 25.15 Ω,', '25.15 Ω'),
            (DC_RESISTANCE, f'{DC_RESISTANCE} ({resistance})', f'{DC_RESISTANCE} (25.15 Ω)', '25.15 Ω'),
            ('nominal coil inductance', f', {inductance} and ', ', 2.970 nH and ', '2.970 nH'),
            ('peak comparison', f'exceeds its {DC_RESISTANCE}', f'is below its {DC_RESISTANCE}', 'is below'),
        ):
            with self.subTest(quantity=quantity):
                self.assert_wrong_value(self.with_change(original, replacement), quantity, observed)

    def test_malformed_clauses_report_expected_and_observed_text(self):
        resistance = self.expected[DC_RESISTANCE]
        inductance = self.expected['nominal coil inductance']
        reactance = self.expected['peak reactance']
        for original, replacement, diagnostic in (
            (f'{NOMINAL} are {resistance}', f'{NOMINAL} total {resistance}',
             "nominal coil resistance and inductance: "
             "expected 'are <resistance in Ω>, <inductance in nH> and ...', "
             f"found 'total {resistance}, {inductance} and "),
            (f'{REACTANCE} ({reactance})', f'{REACTANCE} {reactance}',
             "peak reactance: expected '(about <whole-ohm value> Ω)', "
             f"found '{reactance} exceeds its'"),
            (f'exceeds its {DC_RESISTANCE}', f'exceeds the {DC_RESISTANCE}',
             "peak comparison: expected 'exceeds its', found 'exceeds the'"),
            (f'exceeds its {DC_RESISTANCE}', f'its {DC_RESISTANCE}',
             "peak comparison: expected 'exceeds', found <missing>"),
            (f'{DC_RESISTANCE} ({resistance})', f'{DC_RESISTANCE} {resistance}',
             f"DC series resistance: expected '(<resistance in Ω>)', found '{resistance}'"),
        ):
            with self.subTest(replacement=replacement):
                with self.assertRaisesRegex(ValueError, re.escape(diagnostic)):
                    self.assert_values(self.with_change(original, replacement))

    def test_noncanonical_operands_are_refused(self):
        resistance = self.expected['nominal coil resistance']
        inductance = self.expected['nominal coil inductance']
        reactance = self.expected['peak reactance']
        for quantity, original, replacement, observed in (
            ('nominal coil resistance',
             f'{NOMINAL} are {resistance},', f'{NOMINAL} are +{resistance},', f'+{resistance}'),
            ('nominal coil inductance', f', {inductance} and ', ', 2097 pH and ', '2097 pH'),
            ('peak reactance', f'{REACTANCE} ({reactance})', f'{REACTANCE} (about 38.0 Ω)', 'about 38.0 Ω'),
            (DC_RESISTANCE, f'{DC_RESISTANCE} ({resistance})', f'{DC_RESISTANCE} (21.55 Ohm)', '21.55 Ohm'),
        ):
            with self.subTest(quantity=quantity):
                self.assert_wrong_value(self.with_change(original, replacement), quantity, observed)

    def test_rewrapped_operands_and_inline_comments(self):
        page = self.control_page().replace('component values are', 'component\nvalues are')
        page = page.replace('inductive reactance (about', 'inductive\nreactance <!-- draft --> (about')
        page = page.replace(' Ω', '\nΩ').replace(' nH', '\nnH')
        self.assert_values(page)

    def test_duplicate_sections_and_paragraphs_are_counted(self):
        page = self.control_page()
        for title, lead in ((COIL_TITLE, COIL_LEAD), (PEAK_TITLE, PEAK_LEAD)):
            with self.subTest(title=title):
                duplicate = f'{lead} has malformed values.'
                setext = f'{title}\n{"=" * len(title)}'
                with self.assertRaisesRegex(ValueError, f'expected one {title} section, found 2'):
                    printed_values(f'{page}\n{setext}\n\n{duplicate}\n')
                marker = f'\n\n{lead}'
                with self.assertRaisesRegex(ValueError, 'expected one paragraph beginning .* found 2'):
                    printed_values(page.replace(marker, f'\n\n{duplicate}{marker}'))

    def test_malformed_duplicate_claims_are_counted(self):
        for claim, suffix in (
            (NOMINAL, {'coil_suffix': f' The {NOMINAL} are broken.'}),
            (REACTANCE, {'peak_suffix': f' The {REACTANCE} is malformed.'}),
            (DC_RESISTANCE, {'peak_suffix': f' The {DC_RESISTANCE} is malformed.'}),
        ):
            with self.subTest(claim=claim):
                with self.assertRaisesRegex(ValueError, f'expected one {claim} claim, found 2'):
                    printed_values(self.control_page(**suffix))

    def test_hidden_and_child_section_claims_do_not_rescue_wrong_reactance(self):
        correct = f'{REACTANCE} ({self.expected["peak reactance"]})'
        wrong = self.with_change(correct, f'{REACTANCE} (about 80 Ω)').rstrip('\n')
        decoy = f'{PEAK_LEAD} the {correct} exceeds its {DC_RESISTANCE} ({self.expected[DC_RESISTANCE]}).'
        for hidden in (
            f'\n### Notes\n\n{decoy}', f'\n\nNotes\n-----\n\n{decoy}',
            f'\n```text\n{decoy}\n```', f'\n~~~text\n{decoy}\n~~~', f'\n\n    {decoy}',
            f' `{decoy}`', f' <!-- {decoy} -->', f'\n<!--\n{decoy}\n-->',
        ):
            with self.subTest(hidden=hidden):
                self.assert_wrong_value(wrong + hidden, 'peak reactance', 'about 80 Ω')

    def test_inline_code_comment_opener_keeps_duplicate_visible(self):
        page = self.control_page().rstrip('\n')
        page += ' A literal `<!--`. The inductive reactance is malformed. <!-- draft -->'
        with self.assertRaisesRegex(ValueError, 'expected one inductive reactance claim, found 2'):
            printed_values(page)

    def test_unmatched_backticks_cannot_hide_a_paragraph(self):
        page = self.control_page().rstrip('\n')
        page += f' An unmatched `\n\n{PEAK_LEAD} the inductive reactance is malformed. `'
        with self.assertRaisesRegex(ValueError, 'expected one paragraph beginning .* found 2'):
            printed_values(page)

    def test_backticks_in_backtick_fence_info_leave_duplicate_visible(self):
        page = self.control_page().rstrip('\n')
        page += f'\n\n```bad`info\n\n{PEAK_LEAD} the inductive reactance is malformed.'
        with self.assertRaisesRegex(ValueError, 'expected one paragraph beginning .* found 2'):
            printed_values(page)
