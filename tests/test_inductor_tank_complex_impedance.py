# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the nominal tank's signed impedance and the circuit published for it."""

from io import StringIO
from itertools import islice, zip_longest
from math import isclose, pi, ulp
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


README = Path(__file__).resolve().parents[1] / 'examples/inductor/tank/README.md'
TITLE = 'Reading the measurements'
LEAD = 'For series resistance'
FORMULA = 'Z(s) = (R + sL)/(1 + sRC + s²LC)'
# README lines 5–40, including both measurement headings.
PINNED_LINES = (
    '',
    '# Current-driven LC tank',
    '',
    'The metal10 spiral and a metal1–metal5 MOM capacitor connect in parallel',
    'between `P` and `RET`. In the bench, `RET` and coil pin `B` are at ground.',
    'The coil uses `typ` from `zpdk45_inductor.lib` and the capacitor uses `typ`',
    'from `zpdk45_passive.lib`, both at 27 °C. A 1 µA AC current',
    'enters `P`. A separate transient analysis uses a single 1 µA pulse and',
    'then measures the free voltage oscillation. The layout places the capacitor',
    'and both via stacks beside the winding.',
    '',
    'The four-turn coil has an 80 µm outside span, 1.6 µm traces and 1.5 µm',
    'gaps. The 128 MOM fingers are 50 µm long. The nominal component values',
    'are 21.55 Ω, 2.097 nH and 1.402 pF. These dimensions and bench settings',
    'are project choices. [Build and run the example](../../../docs/guide/spiral-inductor.md)',
    '',
    '## Reading the measurements',
    '',
    'For series resistance `R` and inductance `L` in parallel with capacitance',
    '`C`, the port impedance is `Z(s) = (R + sL)/(1 + sRC + s²LC)`.',
    'Let `f₀ = 1/(2π√(LC))` and `a = R²C/L`. The peak of the impedance magnitude',
    'is at `f₀ √(√(1 + 2a) − a)`. The damped oscillation period is',
    '`1/(f₀ √(1 − a/4))`, and the amplitude decay time is `2L/R`.',
    'The bench reads the peak inside the sweep. For successive positive voltage',
    'crests after release it divides their time separation by the natural',
    'logarithm of their amplitude ratio to recover the decay time.',
    '',
    'The project acceptance band is 1% for impedance magnitude throughout the',
    'sweep, peak frequency, peak impedance, ring-down period and decay time. A separate control uses ideal L and C',
    'with a small series resistance of `0.01 √(L/C)`. Its peak must lie within',
    '0.5% of `f₀`. Opening the underpass leaves a capacitive response. In that',
    'simulation a separate 1 TΩ resistor across the port supplies the DC return. Halving',
    'the MOM finger count moves the peak outside the nominal band. Flat LVS',
    'also detects both changes and a bridge between adjacent turns.',
    '',
    '## Nominal simulation',
)
LICENCE_COMMENT = (
    '<!--',
    'SPDX-FileCopyrightText' ': 2026 The ZPDK45 contributors',
    'SPDX-License-Identifier' ': Apache-2.0',
    '-->',
)
CODE_SPAN = r'`([^`]*)`'
CIRCUIT_SENTENCE = re.compile(
    rf'{LEAD} {CODE_SPAN} and inductance {CODE_SPAN} in parallel with capacitance '
    rf'{CODE_SPAN}, the port impedance is {CODE_SPAN}\.'
)
ROUNDING = 8 * ulp(1.0)


def check_publication(page):
    lines = [line.removesuffix('\n') for line in islice(StringIO(page), 40)]
    expected_lines = (*LICENCE_COMMENT, *PINNED_LINES)
    for number, (expected, found) in enumerate(zip_longest(expected_lines, lines), 1):
        if found is not None and '\r' in found:
            raise ValueError(f'{TITLE}, line {number}: carriage return (U+000D)')
        if expected != found:
            rule = 'expected licence comment line' if number <= 4 else 'pinned page text expected'
            raise ValueError(f'{TITLE}, line {number}: {rule} {expected!r}, found {found!r}')

    sentence = ' '.join(lines[22:24])
    claim = CIRCUIT_SENTENCE.fullmatch(sentence)
    if claim is None:
        raise ValueError(f'{TITLE}: invalid port impedance claim {sentence!r}')
    if claim.groups()[:3] != ('R', 'L', 'C'):
        raise ValueError(f'{TITLE}: expected series R and L in parallel with C, found {sentence!r}')
    if claim[4] != FORMULA:
        raise ValueError(f'{TITLE}: port impedance formula {claim[4]!r}, expected {FORMULA!r}')


def branch_impedance(rlc, hz):
    if hz == 0:
        return complex(rlc.r)
    s = 1j * (2 * pi * hz)
    coil_admittance = 1 / (rlc.r + s * rlc.l)
    capacitor_admittance = s * rlc.c
    return 1 / (coil_admittance + capacitor_admittance)


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral tank requires kit 1.2')
class TankComplexImpedanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import bench

        cls.rlc = bench.components()
        cls.points, cls.first_hz, cls.last_hz = bench.ac_sweep(cls.rlc.f0)
        cls.source_page = README.read_bytes().decode('utf-8', errors='surrogateescape')
        # Use just the pinned prefix for page mutations so later edits leave the controls stable.
        cls.page = '\n'.join(cls.source_page.split('\n', 40)[:40]) + '\n'

    def disagreements(self, impedance):
        errors = {}
        for sample, hz, sign in (
            ('DC', 0, 0), ('first AC', self.first_hz, 1), ('last AC', self.last_hz, -1),
        ):
            expected = branch_impedance(self.rlc, hz)
            observed = impedance(hz)
            for part, actual, target in (
                ('real part', observed.real, expected.real),
                ('imaginary part', observed.imag, expected.imag),
            ):
                if not isclose(actual, target, rel_tol=ROUNDING):
                    errors[sample, part] = (
                        f'{sample} at {hz:.9g} Hz, {part}: observed {actual:+.12g} Ω, '
                        f'expected {target:+.12g} Ω'
                    )
            if sign and not observed.imag * sign > 0:
                direction = 'positive' if sign > 0 else 'negative'
                errors[sample, 'sign'] = (
                    f'{sample} at {hz:.9g} Hz: expected {direction} reactance, '
                    f'observed {observed.imag:+.12g} Ω'
                )
        return errors

    def assert_nominal_circuit(self):
        errors = self.disagreements(self.rlc.impedance)
        self.assertFalse(errors, '\n'.join(errors.values()))

    def assert_intact_inputs(self):
        self.assert_nominal_circuit()
        check_publication(README.read_bytes().decode('utf-8', errors='surrogateescape'))

    def changed_page(self, original, replacement):
        self.assertEqual(self.page.count(original), 1, original)
        return self.page.replace(original, replacement)

    def assert_pinned_line_rejected(self, page, line, found):
        expected = PINNED_LINES[line - 5]
        with self.assertRaises(ValueError) as caught:
            check_publication(page)
        self.assertEqual(str(caught.exception),
                         f'{TITLE}, line {line}: pinned page text expected {expected!r}, found {found!r}')

    def test_nominal_circuit(self):
        self.assert_nominal_circuit()

    def test_published_circuit(self):
        check_publication(self.source_page)

    def test_conjugation_changes_both_endpoint_reactances(self):
        def conjugated(hz):
            return self.rlc.impedance(hz).conjugate()

        check_publication(self.page)
        self.assertEqual(set(self.disagreements(conjugated)), {
            ('first AC', 'imaginary part'), ('first AC', 'sign'),
            ('last AC', 'imaginary part'), ('last AC', 'sign'),
        })
        for index in range(self.points):
            hz = self.first_hz + (self.last_hz - self.first_hz) * index / (self.points - 1)
            self.assertEqual(abs(conjugated(hz)), abs(self.rlc.impedance(hz)), f'{hz:.9g} Hz')
        self.assert_intact_inputs()

    def test_damping_sign_control_requires_an_independent_expected_value(self):
        def reversed_damping(rlc, hz):
            s = 2j * pi * hz
            return (rlc.r + s * rlc.l) / (1 - s * rlc.r * rlc.c + s * s * rlc.l * rlc.c)

        check_publication(self.page)
        with patch.object(type(self.rlc), 'impedance', reversed_damping):
            errors = self.disagreements(self.rlc.impedance)
        self.assertEqual(set(errors), {
            ('first AC', 'real part'), ('first AC', 'imaginary part'),
            ('last AC', 'real part'), ('last AC', 'imaginary part'),
        }, '\n'.join(errors.values()))
        self.assert_intact_inputs()

    def test_formula_signs_are_checked_independently(self):
        original_formula = FORMULA
        original_line = self.page.split('\n')[23]
        for old, new in (('R + sL', 'R - sL'), ('+ sRC', '- sRC')):
            changed = original_formula.replace(old, new)
            with self.subTest(formula=changed):
                page = self.changed_page(original_formula, changed)
                self.assert_pinned_line_rejected(page, 24, original_line.replace(old, new))

                revised = tuple(line.replace(original_formula, changed) for line in PINNED_LINES)
                with patch(f'{__name__}.PINNED_LINES', revised):
                    self.assert_pinned_line_rejected(self.page, 24, original_line)
                    with self.assertRaisesRegex(ValueError, re.escape(f'formula {changed!r}')):
                        check_publication(page)

                with patch(f'{__name__}.FORMULA', changed):
                    message = f'formula {original_formula!r}, expected {changed!r}'
                    with self.assertRaisesRegex(ValueError, re.escape(message)):
                        check_publication(self.page)
        self.assert_intact_inputs()

    def test_branch_operands_and_connection_are_checked(self):
        original_line = self.page.split('\n')[22]
        for old, new in (('resistance `R`', 'resistance `L`'), ('in parallel with', 'in series with')):
            with self.subTest(operand=new):
                page = self.changed_page(old, new)
                self.assert_pinned_line_rejected(page, 23, original_line.replace(old, new))
                revised = tuple(line.replace(old, new) for line in PINNED_LINES)
                with patch(f'{__name__}.PINNED_LINES', revised):
                    with self.assertRaisesRegex(ValueError, re.escape(new)):
                        check_publication(page)
        self.assert_intact_inputs()

    def test_page_edits_report_the_first_changed_line(self):
        original = self.page.split('\n')
        extra_claim = 'The port impedance is zero.'
        for label, first, remove, replacement in (
            ('false Setext bound', 40, 0, (extra_claim, '***', '---')),
            ('entity heading', 18, 2, ('## Reading the measurement&#115;',)),
            ('claim after title', 8, 0, (extra_claim, '')),
            ('claim appended to introduction', 9, 1, (f'{original[8]} {extra_claim}',)),
            ('claim in bounding heading', 40, 1, (f'## {extra_claim}',)),
            ('thematic break', 20, 1, ('---',)),
        ):
            with self.subTest(control=label):
                index = first - 1
                page = '\n'.join([*original[:index], *replacement, *original[index + remove:]])
                self.assert_pinned_line_rejected(page, first, replacement[0])

    def test_math_delimiters_cannot_wrap_the_measurements(self):
        page = self.changed_page('## Nominal simulation\n', '## Nominal simulation\n$$\n')
        lines = page.split('\n')
        lines.insert(7, '$$')
        self.assert_pinned_line_rejected('\n'.join(lines), 8, '$$')

    def test_pinned_text_reports_a_missing_line(self):
        page, _, _ = self.page.partition('## Nominal simulation\n')
        self.assert_pinned_line_rejected(page, 40, None)

    def test_page_must_open_with_the_licence_comment(self):
        for line, replacement in ((1, ''), (4, '--><details>')):
            with self.subTest(line=line):
                original = LICENCE_COMMENT[line - 1]
                page = self.changed_page(f'{original}\n', f'{replacement}\n')
                with self.assertRaises(ValueError) as caught:
                    check_publication(page)
                self.assertEqual(str(caught.exception),
                                 f'{TITLE}, line {line}: expected licence comment line {original!r}, '
                                 f'found {replacement!r}')

    def test_carriage_return_is_rejected_in_the_pinned_page_range(self):
        heading = f'## {TITLE}'
        page = self.changed_page(f'{heading}\n', f'{heading}\r\n')
        with self.assertRaisesRegex(ValueError, re.escape(f'{TITLE}, line 21: carriage return (U+000D)')):
            check_publication(page)

    def test_page_after_line_40_is_outside_the_check(self):
        check_publication(self.page + '\n| Quantity | Calculated | Measured |\r\n')
