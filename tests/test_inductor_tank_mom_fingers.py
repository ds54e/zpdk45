# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the tank README's MOM fingers with the installed nominal masks."""
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'examples/inductor/tank/README.md'
TITLE = 'Current-driven LC tank'
LEAD = re.compile(r'^The [^ \x00]+-turn coil has\b')
COUNT_CLAIM = re.compile(r'\bMOM fingers?\b(?! lengths?\b)', re.I)
LENGTH_CLAIM = re.compile(r'\b(?:MOM fingers? (?:are|is)|(?:MOM )?finger lengths?)\b', re.I)
COUNT_FORM = re.compile(r'The ([1-9][0-9]*) MOM fingers\b')
LENGTH_FORM = re.compile(r' are ((?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?) µm long\.')
PROSE_CHARACTERS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ,-._`°µΩ–')
PLAIN_LINK = re.compile(r'\[(?P<label>[^\[\]`\n]*)\]\((?!/)[A-Za-z0-9./_-]+\)')
INLINE_PROSE = re.compile(rf'`[^`\n]+`|{PLAIN_LINK.pattern}')


def compact(text):
    return re.sub(r'[ \t\n]+', ' ', text).strip(' ')


def section_bounds(lines):
    """Locate the heading, first body line and end of the raw tank section."""
    from tests.test_inductor_tank_equation_table import ATX, COMMENT, FENCE, INDENTED, INLINE, SETEXT, only

    sections = []
    section = None
    paragraph_start = 0
    fence_close = None
    in_comment = False
    for index, line in enumerate(lines):
        if fence_close is not None:
            if fence_close.fullmatch(line):
                fence_close = None
            paragraph_start = index + 1
            continue
        if in_comment:
            in_comment = '-->' not in line
            paragraph_start = index + 1
            continue

        heading = ATX.fullmatch(line)
        if heading:
            start = index
            title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', heading[1] or '')
        elif paragraph_start < index and SETEXT.fullmatch(line):
            start = paragraph_start
            title = '\n'.join(lines[start:index])
            # An underline attached to the winding prose remains subject to the raw line rules.
            if section is not None and LEAD.match(compact(title)):
                paragraph_start = index + 1
                continue
        else:
            fence = FENCE.fullmatch(line)
            comment = COMMENT.match(line)
            # Outside the target section, ignore apparent headings in code and comments.
            if section is None:
                if fence:
                    marker = fence[1] or fence[2]
                    fence_close = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
                if comment:
                    in_comment = '-->' not in line[comment.end():]
            # These lines cannot start a Setext heading. Keep them in the raw section.
            if fence or comment or INDENTED.match(line) or not line.strip():
                paragraph_start = index + 1
            continue

        if section is not None:
            sections.append((*section, start))
            section = None
        if compact(INLINE.sub(lambda span: '\0' if span['code'] else '', title)) == TITLE:
            section = (start, index + 1)
        paragraph_start = index + 1

    if section is not None:
        sections.append((*section, len(lines)))
    return only(sections, f'{TITLE} section')


def validate_line(line, number, *, heading, allow_link):
    location = f'in {TITLE} at line {number}'
    if line.startswith((' ', '\t')):
        raise ValueError(f'unsupported indentation {location}: {line!r}')
    if heading:
        # The section locator has already recognized the ATX or Setext delimiters.
        line = re.sub(r'^#+|(?<= )#+(?=[ \t]*$)|^=+', '', line)
    prose, links = PLAIN_LINK.subn(r'\g<label>', line, count=1) if allow_link else (line, 0)
    for character in prose:
        if character not in PROSE_CHARACTERS:
            kind = 'link markup' if character in '[]' else 'character'
            raise ValueError(f'unsupported {kind} {location}: {character!r} (U+{ord(character):04X})')
    if not heading and line and not re.match(r'[A-Za-z`]', line):
        raise ValueError(f'unsupported line start {location}: expected an ASCII letter or a code span, '
                         f'found {line[0]!r}')
    if '``' in line:
        raise ValueError(f'unsupported backtick run {location}: code spans require single backticks')
    if line.count('`') % 2:
        raise ValueError(f'unsupported unmatched backtick {location}: code spans must close on the same line')
    return bool(links)


def winding_paragraph(page):
    from tests.test_inductor_tank_equation_table import only

    lines = page.split('\n')
    start, body, end = section_bounds(lines)
    allow_link = True
    for index in range(start, end):
        if validate_line(lines[index], index + 1, heading=index < body, allow_link=allow_link):
            allow_link = False

    def visible_text(span):
        # Keep a boundary where a code span occurred.
        return span['label'] if span['label'] is not None else '\0'

    prose = '\n'.join(lines[body:end])
    candidates = []
    for paragraph in re.finditer(r'[^\n]+(?:\n[^\n]+)*', prose):
        visible = INLINE_PROSE.sub(visible_text, paragraph[0])
        if LEAD.match(compact(visible)):
            first_line = body + prose.count('\n', 0, paragraph.start())
            candidates.append((visible, slice(first_line, first_line + paragraph[0].count('\n') + 1)))
    return only(candidates, 'nominal winding paragraph')


def printed_fingers(page):
    from tests.test_inductor_tank_equation_table import only

    paragraph, source = winding_paragraph(page)
    sentences = [(compact(sentence[0]), source.start + paragraph.count('\n', 0, sentence.start()) + 1)
                 for sentence in re.finditer(r'[^ \t\n].*?(?:(?<=[.!?])(?=[ \t\n])|\Z)', paragraph, re.S)]
    count_sentence, count_line = only(
        [(text, line) for text, line in sentences for _ in COUNT_CLAIM.finditer(text)],
        'MOM finger count claim')
    length_sentence, length_line = only(
        [(text, line) for text, line in sentences for _ in LENGTH_CLAIM.finditer(text)],
        'MOM finger length claim')
    count = COUNT_FORM.match(count_sentence)
    if count is None:
        raise ValueError('MOM finger count requires a plain positive integer, '
                         f'found {count_sentence!r} at line {count_line}')
    length = LENGTH_FORM.fullmatch(count_sentence[count.end():]) if length_sentence == count_sentence else None
    if length is None or Decimal(length[1]) <= 0:
        raise ValueError('MOM finger length requires a plain positive decimal in µm without trailing '
                         f'fractional zeros, found {length_sentence!r} at line {length_line}')
    return int(count[1]), Decimal(length[1])


def disagreements(page, mom, dbu_um):
    printed_count, printed_um = printed_fingers(page)
    stored_count, stored_dbu = mom['fingers'], mom['L_dbu']
    errors = {}
    if printed_count != stored_count:
        errors['count'] = (f'MOM finger count: README prints {printed_count} fingers, '
                           f'TANK.gds stores {stored_count} fingers')
    if Fraction(printed_um) / Fraction(dbu_um) != stored_dbu:
        stored_um = (stored_dbu * dbu_um).normalize()
        errors['length'] = (f'MOM finger length: README prints {printed_um:f} µm, '
                            f'TANK.gds stores {stored_um:f} µm ({stored_dbu} DBU)')
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral tank requires kit 1.2')
class TankMOMFingersTest(unittest.TestCase):
    def assert_character_refused(self, page, number, character):
        diagnostic = f'unsupported character in {TITLE} at line {number}: {character!r} (U+{ord(character):04X})'
        with self.assertRaisesRegex(ValueError, f'^{re.escape(diagnostic)}$'):
            printed_fingers(page)

    def install_tank(self):
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate as generate_symbols

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        kit = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build))) / 'kit'
        generate_symbols(kit)
        return install(kit) / 'layout/TANK.gds'

    def read_mom(self, path):
        from checks.lvs.devices.mom_oracle import extracted
        from generators.klayout.release import Projection
        from generators.pcells.tapvia import Rectangle
        from tests.test_stdcell_gds import geometry, library_units, records

        data = path.read_bytes()
        stream = list(records(data))
        kinds = [kind for _, kind, _, _ in stream]
        self.assertEqual(kinds[:6], [0, 1, 2, 3, 5, 6], 'Expected one GDS library and structure')
        self.assertEqual(stream[5][2:], (6, b'TANK'), 'Expected the TANK structure')
        self.assertEqual(kinds[-2:], [7, 4], 'Expected ENDSTR and ENDLIB')
        self.assertLessEqual(set(kinds[6:-2]), {8, 12, 13, 14, 16, 17, 22, 25},
                             'Expected a single flat rectangle and text structure')

        layers = Projection().data['layers.json']
        dbu_nm = Decimal(str(layers['database_unit_nm']['value']))
        # Decode the decimal scale at the writer's binary64 precision before exact DBU arithmetic.
        dbu_um, dbu_m = (Decimal(str(unit)) for unit in library_units(data))
        self.assertEqual((dbu_um, dbu_m), (dbu_nm / 1000, dbu_nm / 10**9),
                         'GDS UNITS must match the selected database unit')
        drawings = {row['name']: (row['gds_layer'], row['purposes']['drawing'])
                    for row in layers['layers']}
        boxes, _ = geometry(data)
        marker = drawings['momcap']
        self.assertEqual(sum(copies for box, copies in boxes.items() if box[:2] == marker),
                         1, 'Expected one momcap/drawing marker')
        purposes = set(drawings.values())
        moms = extracted([Rectangle(*box) for box in boxes.elements() if box[:2] in purposes])
        self.assertEqual(len(moms), 1, 'Expected one measured MOM in TANK.gds')
        mom = moms[0]
        self.assertEqual((mom['bottom'], mom['top']), (1, 5),
                         'Expected the MOM stack to span metal1 through metal5')
        return mom, dbu_um

    def test_published_fingers_match_installed_masks(self):
        page = README.read_text(encoding='utf-8')
        errors = disagreements(page, *self.read_mom(self.install_tank()))
        if errors:
            self.fail('\n'.join(errors.values()))

    def test_page_edits_change_only_one_quantity(self):
        page = README.read_text(encoding='utf-8')
        _, source = winding_paragraph(page)
        lines = page.splitlines(keepends=True)
        paragraph = ''.join(lines[source])
        mom, dbu_um = self.read_mom(self.install_tank())
        for quantity, operand, replacement, diagnostic in (
            ('count', r'[0-9]+(?=\s+MOM\s+fingers\b)', '127',
             'MOM finger count: README prints 127 fingers, TANK.gds stores 128 fingers'),
            ('length', r'[0-9]+(?:\.[0-9]+)?(?=\s+µm\s+long\.)', '49',
             'MOM finger length: README prints 49 µm, TANK.gds stores 50 µm (100000 DBU)'),
        ):
            with self.subTest(quantity=quantity):
                edited, edits = re.subn(operand, replacement, paragraph)
                self.assertEqual(edits, 1)
                changed = ''.join(lines[:source.start]) + edited + ''.join(lines[source.stop:])
                self.assertEqual(disagreements(changed, mom, dbu_um), {quantity: diagnostic})

    def test_mask_edits_change_only_one_quantity(self):
        from examples.inductor.tank import design

        page = README.read_text(encoding='utf-8')
        for quantity, change, pair, diagnostic in (
            ('count', {'fingers': 127}, (127, 100000),
             'MOM finger count: README prints 128 fingers, TANK.gds stores 127 fingers'),
            ('length', {'L': 49000}, (128, 98000),
             'MOM finger length: README prints 50 µm, TANK.gds stores 49 µm (98000 DBU)'),
        ):
            with self.subTest(quantity=quantity):
                with patch.object(design, 'MOM', design.MOM | change):
                    path = self.install_tank()
                mom, dbu_um = self.read_mom(path)
                self.assertEqual((mom['fingers'], mom['L_dbu']), pair)
                self.assertEqual(disagreements(page, mom, dbu_um), {quantity: diagnostic})

    def test_only_the_selected_visible_paragraph_supplies_fingers(self):
        lead = 'The four-turn coil has an 80 µm outside span.'
        claim = 'The 128 MOM fingers are 50 µm long.'
        wrong = 'The 127 MOM fingers are invalid µm long.'
        paragraph = f'{lead} The 128 MOM\nfingers are 50 µm long.\n`{wrong}`'
        decoys = (f'~~~markdown\n# {TITLE}\n{lead} {wrong}\n~~~\n\n'
                  f'```markdown\n# {TITLE}\n{lead} {wrong}\n```\n\n'
                  f'    # {TITLE}\n    {lead} {wrong}\n\n'
                  f'<!--\n# {TITLE}\n{lead} {wrong}\n-->\n\n')
        child = f'### Child\n\n{lead} {claim}\n    [reference] <!-- draft -->'
        self.assertEqual(printed_fingers(
            f'{decoys}{TITLE}\n===\n\n{paragraph}\n\n{child}'), (128, Decimal('50')))
        for boundary in ('\n\n', '\n### Child\n\n', '\n\nChild\n-----\n\n'):
            with self.subTest(boundary=boundary):
                with self.assertRaisesRegex(ValueError, 'one MOM finger count claim, found 0'):
                    printed_fingers(f'# {TITLE}\n\n{lead}{boundary}{claim}')

    def test_malformed_duplicates_are_counted(self):
        heading = f'# {TITLE}\n\n'
        lead = 'The four-turn coil has an 80 µm outside span.'
        claim = 'The 128 MOM fingers are 50 µm long.'
        paragraph = f'{lead} {claim}'
        for extra, diagnostic in (
            (f'\n\n{TITLE}\n===\n\n{paragraph}', f'{TITLE} section'),
            (f'\n\nThe three-turn coil has no published dimensions.', 'nominal winding paragraph'),
            (' The 128 MOM fingers are invalid µm long.', 'MOM finger count claim'),
            (' The MOM finger length is invalid.', 'MOM finger length claim'),
        ):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, f'one {diagnostic}, found 2'):
                    printed_fingers(heading + paragraph + extra)

    def test_only_plain_inline_links_are_read(self):
        page = README.read_text(encoding='utf-8')
        claim = 'The 128 MOM fingers are 50 µm long.'
        hidden = f'Read more. {claim} Build instructions.'
        label = 'Build and run the example'
        target = '../../../docs/guide/spiral-inductor.md'
        link = f'[{label}]({target})'
        without_claim = page.replace(f' {claim}', '', 1)
        link_line = page[:page.index(link)].count('\n') + 1
        for kind, markup in (
            ('nested label', f'[Build [and run] the example]({target} "{hidden}")'),
            ('hidden reference identifier', f'[{label}][{hidden}]'),
            ('balanced destination', f'[{label}](#f((x)) "{hidden}")'),
            ('inline title', f'[{label}]({target} "{hidden}")'),
            ('angle destination', f'[{label}](<./guide.md>)'),
            ('angle destination containing a claim', f'[{label}](<{hidden}>)'),
            ('reference title', f'[{label}][guide]\n\n[Guide]: {target}\n "{hidden}"'),
            ('reference label', f'[{label}][{hidden}]\n\n[{hidden}]: {target}'),
            ('collapsed reference', f"[{label}][]\n\n[{label}]: {target} '{hidden}'"),
            ('shortcut reference', f'[{label}]\n\n[{label}]: {target} ({hidden})'),
            ('definition without a link', f'[guide]: {target} "{hidden}"'),
            ('unmatched closing bracket', ']'),
            ('code in label', f'[`{label}`]({target})'),
            ('brackets in code', '`[example]`'),
            ('absolute destination', f'[{label}](/docs/guide/spiral-inductor.md)'),
            ('fragment in destination', f'[{label}]({target}#build)'),
            ('non-ASCII destination', f'[{label}](./guíde.md)'),
            ('two links on one line', f'{link} {link}'),
        ):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, f'unsupported link markup in {TITLE} at line {link_line}:'):
                    printed_fingers(without_claim.replace(link, markup, 1))

        with self.assertRaisesRegex(ValueError, f'unsupported link markup in {TITLE} at line {link_line + 1}:'):
            printed_fingers(without_claim.replace(link, f'{link}\n{link}', 1))
        self.assertEqual(printed_fingers(page), (128, Decimal('50')))
        self.assertEqual(printed_fingers(without_claim.replace(link, f'[{claim}]({target})', 1)),
                         (128, Decimal('50')))
        with self.assertRaisesRegex(ValueError, 'one MOM finger count claim, found 0'):
            printed_fingers(without_claim.replace(link, f'`[{claim}]({target})`', 1))

    def test_refuses_unsupported_characters_in_and_around_links(self):
        page = README.read_text(encoding='utf-8')
        claim = 'The 128 MOM fingers are 50 µm long.'
        label = 'Build and run the example'
        target = '../../../docs/guide/spiral-inductor.md'
        link = f'[{label}]({target})'
        link_line = page[:page.index(link)].count('\n') + 1
        without_claim = page.replace(f' {claim}', '', 1)
        hidden = f'Read more. {claim} Build instructions.'
        for markup, character in (
            (f'\\`[{label}]({target} "`{hidden}")', '\\'),
            (f'[<span title="{hidden}">{label}</span>]({target})', '<'),
            (rf'[{label}\]({target})', '\\'),
            (f'![{claim}]({target})', '!'),
            (f'<a href="{target}" title="{hidden}">{label}</a>', '<'),
            ('<https://example.invalid/guide>', '<'),
            ('<guide@example.invalid>', '<'),
            ('<_guide@example.invalid>', '<'),
            (f'[<_guide@example.invalid>]({target})', '<'),
            (f'[Build &amp; run the example]({target})', '&'),
            (r'`\`', '\\'),
            ('`<span>`', '<'),
            ('`<!--` <span> -->', '<'),
            (f'[{label} <!--]({target}) {hidden} -->', '<'),
            ('</span>', '<'),
            ('<?instruction?>', '<'),
            ('<!DOCTYPE html>', '<'),
        ):
            with self.subTest(markup=markup):
                self.assert_character_refused(without_claim.replace(link, markup, 1), link_line, character)

    def test_refuses_unsupported_structure_on_raw_lines(self):
        heading = f'# {TITLE}\n\n'
        lead = 'The four-turn coil has an 80 µm outside span.'
        claim = 'The 128 MOM fingers are 50 µm long.'
        paragraph = f'{lead} {claim}'
        for placement, body, number, diagnostic in (
            ('indented link title', f'Build instructions follow.\n    [Guide](./guide.md "\n{paragraph}\n    ")',
             4, 'indentation'),
            ('indented winding continuation', f'{lead}\n {claim}', 4, 'indentation'),
            ('tab-indented winding continuation', f'{lead}\n\t{claim}', 4, 'indentation'),
            ('indented line before a thematic break', f'{paragraph}\n\n    guide\n---', 5, 'indentation'),
            ('link across lines', f'{lead} [Read more.\n{claim}](./guide.md)', 3, 'link markup'),
            ('list-item fence', f'{lead}\n- ```Dimensions. {claim}', 4, 'line start'),
            ('bare fence', f'{lead}\n```\n{claim}\n```', 4, 'backtick run'),
            ('fence with info string', f'```text\n\n{paragraph}\n\n```', 3, 'backtick run'),
            ('backtick in fence info string', f'```bad`info\n\n{paragraph}', 3, 'backtick run'),
            ('ordered list', f'{lead}\n1. {claim}', 4, 'line start'),
            ('leading hyphen', f'{lead}\n-Dimensions. {claim}', 4, 'line start'),
            ('leading underscore', f'{lead}\n_Dimensions. {claim}', 4, 'line start'),
            ('leading link', f'{lead}\n[{claim}](./guide.md)', 4, 'line start'),
            ('thematic break', f'{paragraph}\n\n---', 5, 'line start'),
            ('Setext underline', f'{lead}\n---\n{claim}', 4, 'line start'),
            ('Setext underline after rewrapped lead', f'The four-turn\ncoil has an 80 µm outside span.\n---',
             5, 'line start'),
            ('double-backtick span', f'{paragraph} ``Code``', 3, 'backtick run'),
            ('unmatched backtick', f'{paragraph} `Code', 3, 'unmatched backtick'),
            ('code span across lines', f'{lead}\n`Code\nCode` {claim}', 4, 'unmatched backtick'),
        ):
            with self.subTest(placement=placement):
                with self.assertRaisesRegex(ValueError, f'unsupported {diagnostic} in {TITLE} at line {number}:'):
                    printed_fingers(heading + body)

    def test_refuses_unsupported_characters_on_raw_lines(self):
        heading = f'# {TITLE}\n\n'
        lead = 'The four-turn coil has an 80 µm outside span.'
        claim = 'The 128 MOM fingers are 50 µm long.'
        paragraph = f'{lead} {claim}'
        for placement, body, number, character in (
            ('table with claim in third cell',
             f'{lead} | Notes\n--- | ---\nNominal | Values | Notes. {claim}', 3, '|'),
            ('pipe in prose', f'{paragraph}\nA | B', 4, '|'),
            ('entity', f'{paragraph}\nA &amp; B', 4, '&'),
            ('strikethrough', f'{lead} ~~{claim}~~', 3, '~'),
            ('emphasis', f'{lead} *{claim}*', 3, '*'),
            ('angle bracket', f'{lead} < {claim}', 3, '<'),
            ('backslash', f'{lead} \\{claim}', 3, '\\'),
            ('look-alike letter', paragraph.replace('MOM', 'MΟM'), 3, 'Ο'),
            ('Unicode line separator', f'{paragraph}\u2028Notes', 3, '\u2028'),
            ('indented comment end', f'{lead} <!-- Hidden claim follows.\n{claim}\n    -->', 3, '<'),
            ('inline comment', f'{lead} <!-- draft --> {claim}', 3, '<'),
            ('line-start comment', f'<!-- draft -->\n\n{paragraph}', 3, '<'),
            ('stray comment end', f'{paragraph}\n-->', 4, '>'),
            ('tilde fence', f'~~~text\n\n{paragraph}\n\n~~~', 3, '~'),
            ('non-ASCII count', claim.replace('128', '١٢٨'), 3, '١'),
            ('look-alike unit', paragraph.replace('50 µm', '50 μm'), 3, 'μ'),
        ):
            with self.subTest(placement=placement):
                self.assert_character_refused(heading + body, number, character)

    def test_refuses_other_number_and_unit_spellings(self):
        paragraph = f'# {TITLE}\n\nThe four-turn coil has an 80 µm outside span.'
        for count, length, quantity in (
            ('1_28', '50 µm', 'count'),
            ('128.0', '50 µm', 'count'),
            ('128', '5e1 µm', 'length'),
            ('128', '50000 nm', 'length'),
            ('128', '`50` µm', 'length'),
            ('128', '50.0 µm', 'length'),
            ('128', '50.00 µm', 'length'),
            ('128', '49.50 µm', 'length'),
        ):
            with self.subTest(count=count, length=length):
                with self.assertRaisesRegex(ValueError, f'MOM finger {quantity} requires .* at line 4$'):
                    printed_fingers(f'{paragraph}\nThe {count} MOM fingers are {length} long.')
        self.assertEqual(printed_fingers(f'{paragraph} The 128 MOM fingers are 49.5 µm long.'),
                         (128, Decimal('49.5')))
