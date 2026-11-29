# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the tank README's acceptance bands to the electrical comparisons."""

from collections import Counter, defaultdict
from decimal import Decimal
from math import cos, exp, pi
from pathlib import Path
import re
import tempfile
from textwrap import indent
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
README = ROOT/'examples/inductor/tank/README.md'
TITLE = 'Reading the measurements'
NOMINAL_LEAD = r'\bThe project acceptance band is\b'
LOW_LOSS_LEAD = r'\bIts peak must lie within\b'
LOW_LOSS = 'low-loss peak'
NOMINAL = {
    'nominal impedance': 'impedance magnitude throughout the sweep',
    'peak_hz': 'peak frequency',
    'peak_ohm': 'peak impedance',
    'period_s': 'ring-down period',
    'decay_s': 'decay time',
}
PERCENT = r'((?:0|[1-9][0-9]*)(?:\.[1-9])?)%'
CODE_SPAN = '\0'
NOMINAL_OPERANDS = re.compile(
    rf' {PERCENT} for impedance magnitude throughout the sweep, peak frequency, '
    r'peak impedance, ring-down period and decay time\.(?= |$)'
)
LOW_LOSS_OPERANDS = re.compile(rf' {PERCENT} of (?P<code>{CODE_SPAN})\.(?= |$)')
CONTROL_LEAD = 'A separate control uses ideal L and C with a small series resistance of'
CONTROL_RESISTANCE = '`0.01 √(L/C)`'
LOW_LOSS_CONTROL = re.compile(
    rf'(?<=[.!?] ){CONTROL_LEAD} (?P<code>{CODE_SPAN})\. $'
)


def inline_text(lines):
    """Return normalized prose and code spans keyed by their token offsets."""
    from tests.test_inductor_tank_equation_table import INLINE

    code_spans = []

    def inline_token(token):
        if token['code'] is None:
            return ''
        code_spans.append(token['code'])
        return CODE_SPAN

    # Reserve NUL for inserted tokens. Markdown renders source NUL as U+FFFD.
    source = '\n'.join(lines).replace(CODE_SPAN, '\ufffd')
    visible = ' '.join(INLINE.sub(inline_token, source).split())
    offsets = (match.start() for match in re.finditer(CODE_SPAN, visible))
    return visible, dict(zip(offsets, code_spans, strict=True))


def acceptance_paragraph(page):
    from tests.test_inductor_tank_equation_table import markdown_blocks, only

    sections = []
    in_section = False
    for heading, lines, source in markdown_blocks(page):
        visible, code_spans = inline_text(lines)
        if heading:
            in_section = visible == TITLE
            if in_section:
                sections.append([])
        elif in_section and re.search(NOMINAL_LEAD, visible):
            sections[-1].append((visible, code_spans, source))
    return only(only(sections, f'{TITLE} section'), 'acceptance-band paragraph')


def published_bands(page):
    from tests.test_inductor_tank_equation_table import only

    paragraph, code_spans, _ = acceptance_paragraph(page)
    nominal = only(list(re.finditer(NOMINAL_LEAD, paragraph)), 'nominal band clause')
    low_loss = only(list(re.finditer(LOW_LOSS_LEAD, paragraph)), 'low-loss band clause')
    nominal_operands = NOMINAL_OPERANDS.match(paragraph, nominal.end())
    if nominal_operands is None:
        raise ValueError('invalid nominal percentage or measurement list')
    low_loss_operands = LOW_LOSS_OPERANDS.match(paragraph, low_loss.end())
    if low_loss_operands is None or code_spans[low_loss_operands.start('code')] != '`f₀`':
        raise ValueError('invalid low-loss percentage or f₀ operand')
    control = LOW_LOSS_CONTROL.search(paragraph, nominal_operands.end(), low_loss.start())
    if control is None or code_spans[control.start('code')] != CONTROL_RESISTANCE:
        raise ValueError(f'low-loss peak must immediately follow the printed control sentence '
                         f'"{CONTROL_LEAD} {CONTROL_RESISTANCE}."')

    nominal_band = Decimal(nominal_operands[1]) / 100
    low_loss_band = Decimal(low_loss_operands[1]) / 100
    return {**dict.fromkeys(NOMINAL, nominal_band), LOW_LOSS: low_loss_band}


def percent(band):
    return f'{(band * 100).normalize():f}%'


def band_disagreements(page, observations):
    printed = published_bands(page)
    errors = []
    for label, quantity in {**NOMINAL, LOW_LOSS: LOW_LOSS}.items():
        effective = dict.fromkeys(Decimal(str(band)) for _, _, band in observations[label])
        for band in effective:
            if band != printed[label]:
                errors.append(f'{quantity}: README {percent(printed[label])}, comparator {percent(band)}')
    return errors


class _FaultAcquisition(Exception):
    """Stop after the low-loss and nominal acquisitions."""


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral tank requires release 1.2')
class TankAcceptanceBandsTest(unittest.TestCase):
    def setUp(self):
        self.page = README.read_text(encoding='utf-8')

    def acquire_comparisons(self, *, low_loss_band=None):
        from checks.examples.tank import check
        from examples.inductor.tank import bench, design

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        sim = work/'sim'
        sim.mkdir()
        native = SimpleNamespace(work=work, library_dir=work/'libs.tech/ngspice')
        rlc = bench.components()
        circuit = design.netlist()
        nominal = sim/'nominal.cir'
        nominal.write_text(bench.deck(circuit, rlc, native.library_dir))

        f0 = rlc.f0
        low_loss = [(0.9*f0, 1), (1.001*f0, 2), (1.1*f0, 1)]
        points, start, stop = bench.ac_sweep(f0)
        frequencies = [start + index*(stop - start)/(points - 1) for index in range(points)]
        magnitudes = [abs(rlc.impedance(hz)) for hz in frequencies]
        sweep = [(hz, 1.001*z) for hz, z in zip(frequencies, magnitudes)]
        reference = rlc.response()
        start_s, stop_s, _ = bench.transient_request(f0)
        times = [start_s + index*(stop_s - start_s)/4800 for index in range(4801)]
        ring = [(t, exp(-t/reference['decay_s'])*cos(2*pi*t/reference['period_s'])) for t in times]

        def simulate(context, path, nominal_f0, *, transient=False):
            self.assertIs(context, native)
            self.assertEqual(nominal_f0, f0)
            if path == sim/'low-loss.cir':
                self.assertFalse(transient)
                (sim/'impedance.dat').touch()  # Retained by electrical after acquisition.
                return low_loss, None
            if path == work/'open-underpass/fault.cir':
                raise _FaultAcquisition
            self.assertEqual(path, nominal)
            self.assertTrue(transient)
            return sweep, ring

        observations = defaultdict(list)
        refusals = []
        within = check.within

        def observe(label, value, expected, band):
            if label == LOW_LOSS and low_loss_band is not None:
                band = low_loss_band
            observations[label].append((value, expected, band))
            try:
                within(label, value, expected, band)
            except AssertionError as error:
                # Collect every call so a band mismatch can name both percentages.
                refusals.append(str(error))

        changed = dict(design.MOM, fingers=design.MOM['fingers']//2)
        with patch.object(check, 'simulation', new=simulate), patch.object(check, 'within', new=observe):
            with self.assertRaises(_FaultAcquisition):
                check.electrical(native, work, circuit, changed)

        peak_hz, peak_ohm = bench.peak(sweep)
        period, decay = bench.ringdown(ring, 0.5/f0)
        operands = {
            LOW_LOSS: [(bench.peak(low_loss)[0], f0)],
            'nominal impedance': [(z, expected) for (_, z), expected in zip(sweep, magnitudes)],
            'peak_hz': [(peak_hz, reference['peak_hz'])],
            'peak_ohm': [(peak_ohm, reference['peak_ohm'])],
            'period_s': [(period, reference['period_s'])],
            'decay_s': [(decay, reference['decay_s'])],
        }
        self.assertFalse(observations.keys() - operands.keys(), 'unexpected electrical comparison')
        for label, expected in operands.items():
            observed = observations.get(label, ())
            quantity = NOMINAL.get(label, label)
            self.assertEqual(len(observed), len(expected),
                             f'{quantity}: expected {len(expected)} comparisons, observed {len(observed)}')
            self.assertEqual(Counter((value, target) for value, target, _ in observed),
                             Counter(expected), f'{quantity}: measured and reference operands')
        return observations, refusals

    def test_published_bands_match_electrical_comparisons(self):
        from checks.examples.tank.check import within

        observations, refusals = self.acquire_comparisons()
        self.assertEqual(band_disagreements(self.page, observations), [])
        self.assertEqual(refusals, [])
        for label, readings in observations.items():
            _, expected, band = readings[0]
            with self.subTest(quantity=NOMINAL.get(label, label)):
                if label == LOW_LOSS:
                    with self.assertRaises(AssertionError):
                        within(label, expected * 1.0075, expected, band)
                else:
                    within(label, expected * 1.0075, expected, band)
                    with self.assertRaises(AssertionError):
                        within(label, expected * 1.0125, expected, band)

    def test_independent_page_controls(self):
        observations, refusals = self.acquire_comparisons()
        self.assertEqual(refusals, [])
        nominal = self.page.replace('band is 1% for', 'band is 2% for', 1)
        self.assertEqual(band_disagreements(nominal, observations), [
            f'{quantity}: README 2%, comparator 1%' for quantity in NOMINAL.values()
        ])
        low_loss = self.page.replace('0.5% of `f₀`', '0.8% of `f₀`', 1)
        self.assertEqual(band_disagreements(low_loss, observations),
                         ['low-loss peak: README 0.8%, comparator 0.5%'])
        self.assertEqual(band_disagreements(self.page, observations), [])

    def test_independent_comparator_control(self):
        changed, refusals = self.acquire_comparisons(low_loss_band=0.008)
        self.assertEqual(refusals, [])
        self.assertEqual(band_disagreements(self.page, changed),
                         ['low-loss peak: README 0.5%, comparator 0.8%'])
        restored, refusals = self.acquire_comparisons()
        self.assertEqual(band_disagreements(self.page, restored), [])
        self.assertEqual(refusals, [])

    def test_rejects_malformed_claims(self):
        control_diagnostic = 'low-loss peak must immediately follow the printed control sentence'
        for old, new, diagnostic in (
            (TITLE, f'{TITLE} `archive`', f'expected one {TITLE} section, found 0'),
            ('The project acceptance band is', 'The project `archive` acceptance band is',
             'expected one acceptance-band paragraph, found 0'),
            ('1% for', '1e0% for', 'invalid nominal'),
            ('1% for', '1.0% for', 'invalid nominal'),
            ('1% for', '01% for', 'invalid nominal'),
            ('1% for', '`1%` for', 'invalid nominal'),
            ('0.5% of', '0.50% of', 'invalid low-loss'),
            ('0.5% of', '.5% of', 'invalid low-loss'),
            ('0.5% of', '0.5 % of', 'invalid low-loss'),
            ('peak impedance, ring-down period', 'ring-down period', 'invalid nominal'),
            ('0.5% of `f₀`', '0.5% of f₀', 'invalid low-loss'),
            ('0.5% of `f₀`', '0.5% of `peak_hz`', 'invalid low-loss'),
            ('0.5% of `f₀`', '0.5% of `2 ×` `f₀`', 'invalid low-loss percentage or f₀ operand'),
            ('A separate control uses ideal L and C', 'The nominal tank uses ideal L and C',
             control_diagnostic),
            ('with a small series resistance of `0.01 √(L/C)`',
             'with a large series resistance for the high-loss peak', control_diagnostic),
            ('`0.01 √(L/C)`', '`0.1 √(L/C)`', control_diagnostic),
            ('Its peak must lie within', 'Another control follows. Its peak must lie within',
             control_diagnostic),
        ):
            with self.subTest(replacement=new):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    published_bands(self.page.replace(old, new, 1))

    def test_counts_candidates_before_checking_operands(self):
        _, _, source = acceptance_paragraph(self.page)
        for suffix, diagnostic in (
            (f'\n\n### {TITLE}', f'{TITLE} section'),
            ('\n\nThe project acceptance band is unknown.', 'acceptance-band paragraph'),
            (' The project acceptance band is unknown.', 'nominal band clause'),
            (' Its peak must lie within an unknown band.', 'low-loss band clause'),
        ):
            with self.subTest(duplicate=diagnostic):
                changed = self.page[:source.stop] + suffix + self.page[source.stop:]
                with self.assertRaisesRegex(ValueError, f'expected one {diagnostic}, found 2'):
                    published_bands(changed)

    def test_decoys_cannot_replace_a_visible_claim(self):
        _, _, source = acceptance_paragraph(self.page)
        claim = self.page[source]
        before, after = self.page[:source.start], self.page[source.stop:]
        for decoy in (
            f'### Draft\n\n{claim}',
            f'Draft\n-----\n\n{claim}',
            f'<!--\n{claim}\n-->',
            f'Notes <!-- {claim} -->.',
            f'```markdown\n{claim}\n```',
            f'~~~markdown\n{claim}\n~~~',
            indent(claim, '    '),
            f'Notes ``{claim}``.',
        ):
            with self.subTest(decoy=decoy.splitlines()[0]):
                with self.assertRaisesRegex(ValueError, 'expected one acceptance-band paragraph, found 0'):
                    published_bands(before + decoy + after)
                self.assertEqual(published_bands(before + claim + '\n\n' + decoy + after),
                                 published_bands(self.page))

        without_low_loss = claim.replace('Its peak must lie within\n0.5% of `f₀`.', '', 1)
        with self.assertRaisesRegex(ValueError, 'expected one low-loss band clause, found 0'):
            published_bands(before + without_low_loss + f' ``{claim}``' + after)
        inline_decoy = claim + ' `Its peak must lie within 99%.`'
        self.assertEqual(published_bands(before + inline_decoy + after), published_bands(self.page))

        # A backtick in the info string prevents this line from opening a fence.
        self.assertEqual(published_bands(before + '```draft`info\n\n' + claim + after),
                         published_bands(self.page))
