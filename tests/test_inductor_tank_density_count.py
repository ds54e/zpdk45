# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the tank README's density warnings with the installed rectangular GDS."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'examples/inductor/tank/README.md'
SPIRAL_SELECTED = kit_version() >= (1, 2)

if SPIRAL_SELECTED:
    from checks.drc import density_oracle
    from examples.analog.layout.build import Layout
    from examples.inductor.tank.generate import install
    from generators.digital.stdcells.gds import encode
    from generators.klayout.generate import load_tech, rule_severity
    from generators.pcells.tapvia import Rectangle
    from generators.symbols.generate import generate as generate_symbols
    from tests.test_stdcell_gds import geometry, library_units, records


TITLE = 'Current-driven LC tank'
NOMINAL = 'Nominal simulation'
LEAD = 'The open gives a decreasing capacitive impedance'
ATX = re.compile(r' {0,3}(#{1,6})(?:[ \t]+(.*)|$)')
SETEXT = re.compile(r' {0,3}(=+|-+)[ \t]*')
FENCE = re.compile(r' {0,3}(?:(`{3,})[^`]*|(~{3,}).*)')
INDENTED = re.compile(r' {4}| {0,3}\t')
COMMENT = re.compile(r' {0,3}<!--')
INLINE = re.compile(
    r'<!--.*?-->|(?P<code>(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))',
    re.S,
)
LEAD_IN = re.compile(rf'\b{LEAD}\b')
WARNING_CLAIM = re.compile(r'\bmetal density warnings?\b', re.I)
COUNT_FORM = re.compile(r'\band (0|[1-9][0-9]*) metal density warnings\.(?= |$)')


def normalize(text):
    return re.sub(r'[ \t\r\n]+', ' ', text).strip(' ')


def readme_blocks(page):
    """Yield (heading level, text), with level zero for paragraphs."""
    paragraph = []
    fence_end = None
    in_comment = False
    for line in page.split('\n'):
        line = line.removesuffix('\r')
        if fence_end is not None:
            if fence_end.fullmatch(line):
                fence_end = None
            continue
        if in_comment:
            in_comment = '-->' not in line
            continue
        if not paragraph and INDENTED.match(line):
            continue

        atx = ATX.fullmatch(line)
        setext = SETEXT.fullmatch(line) if paragraph else None
        fence = FENCE.fullmatch(line)
        comment = COMMENT.match(line)
        if setext:
            level = 1 if setext[1][0] == '=' else 2
            yield level, normalize('\n'.join(paragraph))
            paragraph = []
        elif atx or fence or comment or not line.strip(' \t'):
            if paragraph:
                yield 0, '\n'.join(paragraph)
                paragraph = []
            if atx:
                title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', atx[2] or '')
                yield len(atx[1]), normalize(title)
            elif fence:
                marker = fence[1] or fence[2]
                fence_end = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
            elif comment:
                in_comment = '-->' not in line[comment.end():]
        else:
            paragraph.append(line)
    if paragraph:
        yield 0, '\n'.join(paragraph)


def only(items, label):
    if len(items) != 1:
        raise ValueError(f'expected one {label}, found {len(items)}')
    return items[0]


def printed_count(page):
    headings = []
    titles = []
    nominal_sections = []
    nominal_path = [(1, TITLE), (2, NOMINAL)]
    for level, block in readme_blocks(page):
        if level:
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, block))
            if headings == nominal_path[:1]:
                titles.append(block)
            if headings == nominal_path:
                nominal_sections.append([])
        elif headings == nominal_path:
            # Keep a boundary where code appeared, so prose cannot join across it.
            prose = INLINE.sub(lambda span: '\0' if span['code'] else '', block)
            nominal_sections[-1].append(normalize(prose))

    only(titles, f'{TITLE} section')
    paragraphs = only(nominal_sections, f'{NOMINAL} section')
    paragraph, start = only([(text, lead.start()) for text in paragraphs
                             for lead in LEAD_IN.finditer(text)], 'nominal simulation lead-in')
    if start:
        raise ValueError('expected the nominal simulation lead-in at the start of its paragraph')
    only(list(WARNING_CLAIM.finditer(paragraph)), 'metal density warning claim')
    count = COUNT_FORM.search(paragraph)
    if count is None:
        raise ValueError('expected the printed metal density warning count as a plain unsigned integer')
    return int(count[1])


def stale_count_page(page, published):
    """Change just the selected number, even if a decoy prints the same value."""
    candidates = []
    for token in re.finditer(rf'(?<![0-9]){published}(?![0-9])', page):
        changed = page[:token.start()] + str(published - 1) + page[token.end():]
        if printed_count(changed) == published - 1:
            candidates.append(changed)
    return only(candidates, 'printed integer to edit')


@unittest.skipUnless(SPIRAL_SELECTED, 'Spiral inductor is absent before kit 1.2')
class TankDensityCountTest(unittest.TestCase):
    def read_density(self, path, doc):
        data = path.read_bytes()
        stream = list(records(data))
        kinds = [kind for _, kind, _, _ in stream]
        self.assertEqual(kinds[:6], [0, 1, 2, 3, 5, 6], 'Expected a GDS library and structure')
        self.assertEqual(stream[5][2:], (6, b'TANK'), 'Expected the TANK structure')
        self.assertEqual(kinds[-2:], [7, 4], 'Expected ENDSTR and ENDLIB')
        self.assertLessEqual(set(kinds[6:-2]), {8, 12, 13, 14, 16, 17, 22, 25},
                             'Expected a flat rectangle and text structure')

        layers = doc['layers.json']
        dbu_nm = Decimal(str(layers['database_unit_nm']['value']))
        self.assertEqual(library_units(data), (float(dbu_nm / 1000), float(dbu_nm / 10**9)),
                         'GDS UNITS must match the selected database unit')
        drawings = {(row['gds_layer'], row['purposes']['drawing']): row['name']
                    for row in layers['layers']}
        boxes, _ = geometry(data)
        # The GDS coordinates are integer DBU. Use the verified exact scale for nm.
        shapes = [(drawings[layer, purpose], *(coordinate * dbu_nm for coordinate in bounds))
                  for layer, purpose, *bounds in boxes.elements() if (layer, purpose) in drawings]
        domain, _ = density_oracle.geometry(shapes, doc)
        self.assertIsNotNone(domain, 'Expected drawing rectangles in TANK.gds')

        warning_rules = [row for row in doc['rules.json']['rules']
                         if row['kind'] in ('density_min', 'density_max')
                         and rule_severity(row) == 'warning']
        counts = Counter({(row['id'], metal): 0 for row in warning_rules for metal in row['layers']})
        for marker in density_oracle.expected_density(shapes, doc):
            key = marker['rule'], marker['layer']
            if key in counts:
                counts[key] += 1
        return domain, counts

    def assert_count(self, page, counts):
        printed = printed_count(page.read_text(encoding='utf-8'))
        computed = counts.total()
        self.assertEqual(printed, computed,
                         f'README prints {printed} metal density warnings, TANK.gds computes {computed}.\n'
                         f'Failed windows by rule and metal {dict(counts)}')

    def add_metal1(self, data, doc, domain):
        row = next(row for row in doc['layers.json']['layers'] if row['name'] == 'metal1')
        x1, y1, x2, y2 = domain
        box = Rectangle(row['gds_layer'], row['purposes']['drawing'], x1, y1, x2, (y1 + y2) // 2)
        # Insert one writer-produced BOUNDARY into the original serialized structure.
        specimen = encode(Layout('TANK', (box,), (), (), (), ()))
        boundary = next(pos for pos, kind, _, _ in records(specimen) if kind == 8)
        specimen_end = next(pos for pos, kind, _, _ in records(specimen) if kind == 7)
        layout_end = next(pos for pos, kind, _, _ in records(data) if kind == 7)
        return data[:layout_end] + specimen[boundary:specimen_end] + data[layout_end:]

    def test_installed_density_matches_readme(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        kit = work / 'kit'
        generate_symbols(kit)
        installed = install(kit) / 'layout/TANK.gds'
        doc = load_tech()
        domain, clean_counts = self.read_density(installed, doc)
        self.assert_count(README, clean_counts)

        page = work / README.name
        layout = work / installed.name
        clean_page = README.read_bytes()
        clean_gds = installed.read_bytes()
        published = clean_counts.total()
        layout.write_bytes(clean_gds)
        try:
            page.write_bytes(stale_count_page(clean_page.decode('utf-8'), published).encode('utf-8'))
            _, unchanged_counts = self.read_density(layout, doc)
            with self.assertRaisesRegex(AssertionError, rf'README prints {published - 1} metal density warnings, '
                                        rf'TANK\.gds computes {published}\.'):
                self.assert_count(page, unchanged_counts)

            page.write_bytes(clean_page)
            layout.write_bytes(self.add_metal1(clean_gds, doc, domain))
            edited_domain, edited_counts = self.read_density(layout, doc)
            self.assertEqual(edited_domain, domain)
            self.assertEqual(edited_counts,
                             Counter({key: count for key, count in clean_counts.items() if key[1] != 'metal1'}))
            self.assertGreater(clean_counts.total(), edited_counts.total(), 'Expected metal1 warnings to clear')
            with self.assertRaisesRegex(AssertionError, rf'README prints {published} metal density warnings, '
                                        rf'TANK\.gds computes {edited_counts.total()}\.'):
                self.assert_count(page, edited_counts)
        finally:
            page.write_bytes(clean_page)
            layout.write_bytes(clean_gds)
        restored_domain, restored_counts = self.read_density(layout, doc)
        self.assertEqual((restored_domain, restored_counts), (domain, clean_counts))
        self.assert_count(page, restored_counts)

    def test_stale_count_wins_over_child_and_code_decoys(self):
        published = printed_count(README.read_text(encoding='utf-8'))
        correct = f'{LEAD} and {published} metal density warnings.'
        page = (f'{TITLE}\n======================\n\n{NOMINAL}\n------------------\n\n'
                f'```text\n{correct}\n```\n\n{correct} `{correct}`\n\n'
                f'~~~text\n## {NOMINAL}\n\n{correct}\n~~~\n\n    {correct}\n\n'
                f'<!--\n## {NOMINAL}\n\n{correct}\n-->\n\n### Child\n{correct}\n')
        self.assertEqual(printed_count(page), published)
        edited = stale_count_page(page, published)
        self.assertEqual(printed_count(edited), published - 1)
        self.assertEqual(edited.count(correct), page.count(correct) - 1)

    def test_counts_candidates_before_validating_integers(self):
        prefix = f'# {TITLE}\n\n## {NOMINAL}\n\n'
        paragraph = f'{LEAD} and 0 metal density warnings.'
        malformed = 'It has several metal density warnings.'
        duplicate_lead = f'{LEAD} and ??? metal density warnings.'
        controls = (
            (f'{paragraph} {malformed}', 'metal density warning claim'),
            (f'{paragraph}\n\nNotes show `<!--`.\n\n{duplicate_lead}\n\n<!-- draft -->',
             'nominal simulation lead-in'),
            (f'{paragraph}\n\n```bad`info\n\n{duplicate_lead}', 'nominal simulation lead-in'),
            (f'{paragraph}\n\n## {NOMINAL}\n{duplicate_lead}', f'{NOMINAL} section'),
            (f'{paragraph}\n\n# {TITLE}', f'{TITLE} section'),
        )
        for text, candidate in controls:
            with self.subTest(candidate=candidate, text=text):
                with self.assertRaisesRegex(ValueError, f'expected one {candidate}, found 2'):
                    printed_count(prefix + text)

    def test_claim_must_be_plain_prose_in_the_selected_paragraph(self):
        prefix = f'# {TITLE}\n\n## {NOMINAL}\n\n{LEAD}'
        claim = 'and 0 metal density warnings.'
        for boundary in ('\n\n', '\n### Child\n', '\n<!-- draft -->\n'):
            with self.subTest(boundary=boundary):
                with self.assertRaisesRegex(ValueError, 'expected one metal density warning claim, found 0'):
                    printed_count(prefix + boundary + claim)
        for spelling in ('+0', '00', '0.0', '0e0', '1,000', '1 000', '０', 'zero', '`0`', '**0**', '&#48;', '0\u00a0'):
            with self.subTest(spelling=spelling):
                with self.assertRaisesRegex(ValueError, 'as a plain unsigned integer'):
                    printed_count(f'{prefix} and {spelling} metal density warnings.')
        self.assertEqual(printed_count(f'{prefix}. A literal `<!--`. '
                                       f'<!-- {claim} --> Results {claim}'), 0)
        self.assertEqual(printed_count(f'# {TITLE}\n\n## {NOMINAL}\n\nUnmatched `\n\n'
                                       f'{LEAD} {claim}\n\n` also unmatched.'), 0)
