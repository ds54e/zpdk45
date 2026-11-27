# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Spiral model, geometry and mixed-threshold netlisting checks."""
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from textwrap import fill
import unittest
from unittest.mock import Mock, patch

from checks.common import ROOT
from checks.models.inductor.check import GUIDE, GUIDE_LEAD_IN, guide_cards, guide_operating_point
from checks.pcells.inductor import samples
from checks.schematic import hvt
from checks.schematic.oracle import check_netlist, device_expected
from generators.pcells.inductor import ind_spiral
from generators.symbols import generate, schematic
from models.passive.generate import Inputs
from models.passive.inductor import ELBOW_EXCESS, pcell_runs, resistance


class SpiralGuideTests(unittest.TestCase):
    def setUp(self):
        self.page = (ROOT / GUIDE).read_text(encoding='utf-8')
        lead_in = r'\s+'.join(map(re.escape, GUIDE_LEAD_IN.split()))
        connection = re.search(
            rf'^{lead_in}[^\n]*(?:\n(?![ \t]*$| {{0,3}}#|```)[^\n]+)*\n(?:[ \t]*\n)*'
            r'(?P<fence>```spice[ \t]*\n(?P<include>[^\n]*)\n(?P<coil>[^\n]*)\n```[ \t]*$)',
            self.page, re.M)
        self.assertIsNotNone(connection, 'Expected the printed two-card connection after the lead-in')
        start, end = connection.span('fence')
        self.intro = self.page[:connection.start()]
        self.instructions = self.page[connection.start():start]
        self.fence = connection['fence']
        self.remainder = self.page[end:]
        self.cards = connection['include'], connection['coil']

    def assert_guide_refused(self, page, problem):
        diagnostic = rf'{re.escape(GUIDE)}: {problem} "{re.escape(GUIDE_LEAD_IN)}"'
        with self.assertRaisesRegex(AssertionError, diagnostic):
            guide_cards(page)

    def test_printed_and_edited_cards_reach_the_operating_point_deck(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        native = Mock(work=folder, pdk=folder / 'kit')
        native.pdk.mkdir()
        include, coil = self.cards
        passive = include.replace('zpdk45_inductor.lib', 'zpdk45_passive.lib')
        self.assertNotEqual(passive, include)
        width = re.search(r'(?i)\bW=(\S+)', coil)
        self.assertIsNotNone(width, 'Expected a printed trace width')
        edited_width = '1600' if Fraction(width[1]) == 1590 else '1590'
        edited_coil = coil[:width.start(1)] + edited_width + coil[width.end(1):]
        for label, fence, expected in (
                ('printed', self.fence, self.cards),
                ('passive', self.fence.replace(include, passive), (passive, coil)),
                ('width', self.fence.replace(coil, edited_coil), (include, edited_coil))):
            with self.subTest(label=label):
                page = self.intro + self.instructions + fence + self.remainder
                guide_operating_point(native, label, guide_cards(page))
                tool, args, work, _ = native.invoke.call_args.args
                self.assertEqual(tool, 'ngspice')
                self.assertEqual((work / 'build/pdk').resolve(), native.pdk)
                deck = '\n'.join(('Spiral guide operating point', *expected, 'Iguide 0 P 1',
                                  '.control', 'set numdgt=17', 'op', 'print v(p)',
                                  'quit', '.endc', '.end', ''))
                self.assertEqual((work / args[-1]).read_bytes(), deck.encode('utf-8'))

    def test_moved_fence_is_refused(self):
        page = self.intro + self.fence + '\n\n' + self.instructions + self.remainder
        self.assert_guide_refused(page, 'expected a SPICE fence immediately after')

    def test_intervening_paragraph_is_refused(self):
        page = self.intro + self.instructions + 'Here is a separate paragraph.\n\n' + self.fence + self.remainder
        self.assert_guide_refused(page, 'expected a SPICE fence immediately after')

    def test_intervening_heading_is_refused(self):
        page = self.intro + self.instructions + '### Other connection\n' + self.fence + self.remainder
        self.assert_guide_refused(page, 'expected a SPICE fence immediately after')

    def test_missing_fence_is_refused(self):
        lead = self.intro + self.instructions
        hidden = '<!--\n' + self.fence + '\n-->'
        for page in (lead, lead + hidden + self.remainder + '\n' + self.fence + '\n'):
            self.assert_guide_refused(page, 'expected a SPICE fence immediately after')

    def test_repeated_lead_in_is_refused(self):
        page = self.page + '\n' + self.instructions
        self.assert_guide_refused(page, 'expected one paragraph beginning')

    def test_unrelated_fence_before_lead_in_is_ignored(self):
        example = '```spice\nVsource 1 0 1\nRload 1 0 10\n```\n\n'
        self.assertEqual(guide_cards(self.intro + example + self.page[len(self.intro):]), self.cards)

    def test_commented_lead_in_and_fence_are_ignored(self):
        hidden = '<!--\n' + self.instructions + self.fence + '\n-->\n\n'
        page = self.intro + self.instructions + hidden + self.fence + self.remainder
        self.assertEqual(guide_cards(page), self.cards)


class SpiralModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = Inputs()
        cls.contract = cls.data.contracts['ind_spiral']

    def test_identical_nominal_subcircuit_and_private_body(self):
        lib = Path(self.data.root) / 'models/lib/zpdk45_inductor.lib'
        sections = generate.library_interfaces(lib)
        self.assertEqual(set(sections), {'typ', 'high', 'low'})
        start = '.subckt ind_spiral '
        blocks = [block.partition('.ends ind_spiral')[0]
                  for block in lib.read_text().split(start)[1:]]
        self.assertEqual(len(blocks), 3)
        self.assertEqual(len(set(blocks)), 1)
        for info in sections.values():
            self.assertNotIn('spiral_body', info['subckts'])
            self.assertEqual(info['subckts']['ind_spiral'], {
                'pins': ['a', 'b'], 'parameters': ['dout', 'w', 's', 'n']})

    def test_model_and_schematic_share_pcell_refusals(self):
        for row in samples():
            for validate in (lambda p: self.data.validate('ind_spiral', p),
                             lambda p: schematic.validated_values(self.contract, p)):
                with self.subTest(sample=row.name):
                    if row.reason:
                        with self.assertRaises(ValueError):
                            validate(row.parameters)
                    else:
                        validate(row.parameters)

    def test_affine_lift_recovers_pcell_endpoints_and_stack(self):
        from generators.pcells.tapvia import Inputs as LayoutInputs
        via = LayoutInputs().layers['via9']
        cache = {}
        for row in samples():
            if row.reason:
                continue
            p = row.parameters
            turns = p['N']
            if turns not in cache:
                cache[turns], cuts = pcell_runs(self.data.root, turns, (via['gds_layer'], via['purposes']['drawing']))
                self.assertEqual(cuts, 1)
            for run, segment in zip(cache[turns], ind_spiral(**p).segments, strict=True):
                start, end, axis, direction, z, thickness = run
                for forms, point in ((start, segment.start_m), (end, segment.end_m)):
                    for form, value in zip(forms, point):
                        nm = sum(c * p[key] / 2 for c, key in zip(form, ('DOUT', 'W', 'S')))
                        self.assertAlmostEqual(nm * 1e-9, value, delta=1e-17)
                self.assertEqual(axis, segment.axis)
                self.assertGreater(direction * (segment.end_m[axis] - segment.start_m[axis]), 0)
                self.assertAlmostEqual(float(z)*1e-6, segment.z_m, delta=1e-17)
                self.assertAlmostEqual(float(thickness)*1e-6, segment.thickness_m, delta=1e-17)

    def test_limits_spiral_resistance_percentages(self):
        limits = (self.data.root / 'docs/limits.md').read_text(encoding='utf-8')
        paragraphs = (' '.join(part.split()) for part in re.split(r'\n[ \t]*\n', limits))
        paragraph = next((part for part in paragraphs if part.startswith('The square spiral ')), '')
        number = r'\d+(?:\.\d+)?'
        pattern = re.compile(
            rf'A field solution for a uniform-sheet right-angle bend gives about (?P<correction>[−-]?{number}) '
            r'squares relative to the same centreline count\. The elbow term accounts '
            r"for up to about (?P<addition>\d+)% of the model's DC resistance\. Using the field correction "
            r'would lower the modeled DC resistance by up to about (?P<reduction>\d+)% of the model '
            rf'value, as for a (?P<turns>[a-z]+)-turn coil with (?P<span>{number}) µm span, '
            rf'(?P<width>{number}) µm width and (?P<spacing>{number}) µm spacing\.'
        )

        def read_claims(text):
            match = pattern.search(' '.join(text.split()))
            self.assertIsNotNone(match, 'Could not read the spiral resistance claims in docs/limits.md')
            return match

        published = read_claims(paragraph)

        def substitute(field, value):
            start, end = published.span(field)
            return paragraph[:start] + value + paragraph[end:]

        cases = (
            ('published', paragraph, {}),
            ('reduction changed to 15%', substitute('reduction', '15'),
             {'resistance reduction': int(published['reduction'])}),
            ('width changed to 2.3 µm', substitute('width', '2.3'),
             {'elbow addition': 1, 'resistance reduction': 1}),
            ('rewrapped', fill(paragraph, width=55, break_on_hyphens=False), {}),
        )
        turn_words = 'one two three four five six seven eight'.split()
        for case, text, expected_disagreements in cases:
            with self.subTest(case=case):
                claim = read_claims(text)
                turns = turn_words.index(claim['turns']) + 1
                geometry = ind_spiral(DOUT=1000 * Fraction(claim['span']),
                                      W=1000 * Fraction(claim['width']),
                                      S=1000 * Fraction(claim['spacing']),
                                      N=turns, root=self.data.root)
                # The final segment is the metal9 underpass.
                elbows = sum(before.axis != after.axis
                             for before, after in pairwise(geometry.segments[:-1]))
                bend_scale = elbows * self.data.quantity('metal10', 'sheet_res_ohm_sq')
                model = resistance(self.data, geometry)
                elbow_addition = bend_scale * ELBOW_EXCESS
                correction = float(claim['correction'].replace('−', '-'))
                substituted = model - elbow_addition + bend_scale * correction
                percentages = (
                    ('elbow addition', int(claim['addition']), round(100 * elbow_addition / model)),
                    ('resistance reduction', int(claim['reduction']), round(100 * (model - substituted) / model)),
                )
                disagreements = {quantity: calculated for quantity, stated, calculated in percentages
                                 if stated != calculated}
                dimensions = (f"{turns}-turn coil with {claim['span']} µm span, "
                              f"{claim['width']} µm width and {claim['spacing']} µm spacing")
                detail = ', '.join(f'{quantity} stated {stated}%, calculated {calculated}%'
                                   for quantity, stated, calculated in percentages)
                self.assertEqual(disagreements, expected_disagreements, f'For the {dimensions}, {detail}')


class MixedSpiralNetlistTests(unittest.TestCase):
    library = 'zpdk45_inductor.lib'

    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        root = Path(scratch)
        symbols = generate.generate(root)
        self.native = Mock(generated=root, symbol_dir=symbols, library_dir=root/'spice')
        self.mixed = hvt.mixed_case()
        self.cases = schematic.cases()
        self.sections = generate.discover()[self.library]
        self.section, self.other, *_ = self.sections
        self.conflict_selectors = {
            'mixed-spiral-conflict-inductor': (self.library, self.other),
            'mixed-spiral-conflict-transistor': (self.mixed['library'], self.mixed['section']),
        }
        self.schematics = {}
        self.decks = {}
        mos = [device_expected(record) for record in self.mixed['instances']]
        includes = [self.library_line(lib, 'tt') for lib in generate.MIXED_LIBRARIES]
        self.native.netlist.return_value = '\n'.join([*mos, *includes, *hvt.stimulus(self.mixed), '.end', ''])
        for case in self.cases:
            if case['library'] != self.library:
                continue
            section = case['section']
            records = [*self.mixed['instances'], case['instances'][0]]
            source = schematic.schematic(dict(self.mixed, instances=records), symbols,
                                         extra_selectors=[(self.library, section)])
            self.schematics[section] = source
            self.decks[source] = '\n'.join([
                '* synthetic Xschem output',
                *mos,
                device_expected(records[-1]),
                *includes,
                self.library_line(self.library, section),
                '.end',
                '',
            ])
        self.native.netlist_file.side_effect = self.netlist_file

    def library_line(self, library, section):
        return f'.lib {self.native.library_dir/library} {section}'

    def netlist_file(self, path, label):
        source = path.read_text()
        if source in self.decks:
            return self.decks[source]

        self.assertIn(label, self.conflict_selectors, f'unrecognized schematic: {label}')
        library, section = self.conflict_selectors[label]
        selector = f'model_selector_{Path(library).stem}_{section}.sym'
        lines = source.splitlines()
        self.assertEqual(lines[:-1], self.schematics[self.section].splitlines(), label)
        fields = lines[-1].split()
        self.assertEqual(fields[:2], ['C', f'{{{selector}}}'], label)
        self.assertEqual(fields[6:], ['{name=SECOND_SELECTOR}'], label)
        return '.end\n'

    def test_netlists_all_spiral_sections_and_checks_both_conflicts(self):
        result = hvt.mixed_spiral(self.native, self.mixed)
        self.assertCountEqual(result['sections'], self.sections)
        self.assertEqual(result['wrong_section'], dict(expected=self.section, substituted=self.other))
        self.assertEqual(self.native.netlist_file.call_count, len(self.sections) + 2)
        labels = [call.args[1] for call in self.native.netlist_file.call_args_list
                  if call.args[1] in self.conflict_selectors]
        self.assertCountEqual(labels, self.conflict_selectors.keys())
        groups = [call.args[2] for call in self.native.selector_conflict.call_args_list]
        self.assertCountEqual(groups, ['inductor', 'transistor'])
        self.assertEqual(result['selector_refusals'], groups)

    def test_wrong_section_control_fails_when_substituted_deck_passes(self):
        original = self.decks[self.schematics[self.section]]
        selected = self.library_line(self.library, self.section) + '\n'
        replacement = self.library_line(self.library, self.other) + '\n'
        self.assertEqual(original.count(selected), 1)
        substituted = original.replace(selected, replacement)

        def compare(text, case, library_dir, *, commands):
            # The same deck is valid when the alternate section is expected.
            if text == substituted and case['section'] == self.section:
                self.assertFalse(check_netlist(text, case, library_dir, commands=commands))
                text = original
            return check_netlist(text, case, library_dir, commands=commands)

        with patch.object(hvt, 'check_netlist', side_effect=compare) as comparison:
            with self.assertRaisesRegex(ValueError, 'wrong spiral section passed mixed TT comparison'):
                hvt.mixed_spiral(self.native, self.mixed)
        passing = comparison.call_args_list[0]
        self.assertEqual(passing.args[0], original)
        comparison.assert_any_call(substituted, *passing.args[1:], **passing.kwargs)

    def test_missing_spiral_case_fails_coverage(self):
        cases = [case for case in self.cases
                 if (case['library'], case['section']) != (self.library, self.section)]
        with patch.object(schematic, 'cases', return_value=cases):
            with self.assertRaisesRegex(ValueError, 'mixed TT spiral coverage'):
                hvt.mixed_spiral(self.native, self.mixed)

    def test_rejects_wrong_spiral_section_and_missing_hvt_library(self):
        section, other = self.section, self.other
        source = self.schematics[section]
        original = self.decks[source]
        for old, new in (
                (self.library_line(self.library, section)+'\n', self.library_line(self.library, other)+'\n'),
                (self.library_line('zpdk45_hvt_x.lib', 'tt')+'\n', '')):
            with self.subTest(card=old.strip()):
                self.assertEqual(original.count(old), 1)
                self.decks[source] = original.replace(old, new)
                with patch.object(hvt, 'LibrarySimulator', side_effect=ValueError('reached MOS simulation')):
                    with self.assertRaisesRegex(ValueError, f'mixed TT with spiral {section}: device or selector mismatch'):
                        hvt.run(self.native)
