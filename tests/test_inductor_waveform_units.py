# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the native column units printed in the spiral tank guide."""

from pathlib import Path
import re
import tempfile
import unittest
from unicodedata import normalize

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'docs/guide/spiral-inductor.md'
TITLE = 'Run the LC tank'
LEAD = 'Both data files are in `build/tank/`.'
# ngspice writes AC frequency and V/A magnitude, or time and signed port voltage.
RAW_UNITS = {
    'impedance.dat': {'frequency': 'Hz', 'impedance magnitude': 'Ω'},
    'ring.dat': {'time': 'seconds', 'voltage': 'volts'},
}
FILE_NAMES = '|'.join(map(re.escape, RAW_UNITS))
FILE_INTRO = re.compile(rf'\bIn (`(?:{FILE_NAMES})`|(?:{FILE_NAMES}))(?=[ ,.?!;:]|$)')
COLUMNS = '|'.join(column for units in RAW_UNITS.values() for column in units)
COLUMN_START = re.compile(rf'(?:^| and |, (?:and )?)(?P<column>{COLUMNS})\b', re.I)
UNIT_PREFIX = re.compile(r' (?:is )?in\b')
LITERAL_SPANS = {'`build/tank/`', *(f'`{name}`' for name in RAW_UNITS)}
MASK = '\0'


class GuideSource:
    """Give the shared block reader lines that retain their source offsets."""

    class Line(str):
        offset: int

    def __init__(self, page):
        self.page = page

    def splitlines(self):
        offset = 0
        for source in self.page.splitlines(keepends=True):
            line = self.Line(source.splitlines()[0])
            line.offset = offset
            yield line
            offset += len(source)


def prose_parts(block, inline):
    """Yield the prose used for claims and the source offset of each piece."""
    start = 0
    for span in inline.finditer(block):
        yield start, block[start:span.start()]
        if span['code']:
            yield span.start(), span[0] if span[0] in LITERAL_SPANS else MASK
        start = span.end()
    yield start, block[start:]


def prose_text(block, inline):
    return ' '.join(''.join(part for _, part in prose_parts(block, inline)).split())


def unit_paragraph(page):
    from tests.test_inductor_tank_drive import INLINE, only, readme_blocks

    blocks = list(readme_blocks(GuideSource(page)))
    sections = []
    in_section = False
    for heading, block in blocks:
        if heading:
            in_section = prose_text(block, INLINE) == TITLE
            if in_section:
                sections.append([])
        elif in_section:
            sections[-1].append(block)
    section = only(sections, f'{TITLE} section')
    paragraphs = []
    for block in section:
        first, last = block[0], block[-1]
        start = first.offset
        raw = page[start:last.offset + len(last)]
        prose = prose_text(raw, INLINE)
        if prose.startswith(LEAD):
            paragraphs.append((start, raw, prose))
    return only(paragraphs, 'local tank raw-unit paragraph')


def column_clauses(body, *, introduced):
    """Yield the column and its entire suffix before checking its unit."""
    for index, sentence in enumerate(re.split(r'\.(?: |$)', body)):
        starts = list(COLUMN_START.finditer(sentence))
        for start, end in zip(starts, [*starts[1:], None]):
            suffix = sentence[start.end():end.start() if end else len(sentence)]
            # The opening sentence describes the file. In other sentences,
            # count explicit raw-unit claims without reading display values.
            if (introduced and index == 0) or UNIT_PREFIX.match(suffix):
                yield start['column'].lower(), suffix


def unit_label(unit, with_code_points):
    if with_code_points:
        points = ' '.join(f'U+{ord(char):04X}' for char in unit)
        return f'{unit!r} ({points})'
    return repr(unit)


def unit_errors(guide):
    try:
        _, _, paragraph = unit_paragraph(guide.read_text(encoding='utf-8'))
    except ValueError as error:
        return [f'{guide.name}: {error}']

    prefix, *parts = FILE_INTRO.split(paragraph)
    introductions = list(zip(parts[::2], parts[1::2]))
    errors = []
    for name in RAW_UNITS:
        count = sum(operand.strip('`') == name for operand, _ in introductions)
        if count != 1:
            errors.append(f'{name}: expected one file introduction, found {count}')
    if errors:
        return errors
    for operand, body in introductions:
        if not operand.startswith('`') or not body.startswith(', '):
            name = operand.strip('`')
            return [f'{name}: expected the literal introduction "In `{name}`,"']

    claims = {column: [] for units in RAW_UNITS.values() for column in units}
    for column, suffix in column_clauses(prefix, introduced=False):
        claims[column].append((None, suffix))
    for operand, body in introductions:
        for column, suffix in column_clauses(body[2:], introduced=True):
            claims[column].append((operand.strip('`'), suffix))

    for name, units in RAW_UNITS.items():
        for column, expected in units.items():
            location = f'{name} {column}'
            candidates = claims[column]
            if len(candidates) != 1:
                errors.append(f'{location}: expected one raw-unit claim, found {len(candidates)}')
                continue
            (source, suffix), = candidates
            if source != name:
                errors.append(f'{location}: raw-unit claim found in {source or "no file discussion"}')
                continue
            marker = UNIT_PREFIX.match(suffix)
            observed = suffix[marker.end():].strip() if marker else suffix.strip()
            if not marker or observed != expected:
                observed = observed.replace(MASK, '<code span>')
                same_glyph = observed != expected and normalize('NFC', observed) == expected
                errors.append(f'{location}: expected {unit_label(expected, same_glyph)}, '
                              f'found {unit_label(observed, same_glyph)}')
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class SpiralWaveformUnitsTest(unittest.TestCase):
    def test_published_raw_units(self):
        self.assertEqual(unit_errors(GUIDE), [])

    def edited_page(self, page, *replacements):
        from tests.test_inductor_tank_drive import INLINE

        start, raw, _ = unit_paragraph(page)
        parts = list(prose_parts(raw, INLINE))
        prose = ''.join(part for _, part in parts)
        offsets = [start + offset
                   for position, part in parts
                   for offset in range(position, position + len(part))]
        edits = []
        for old, new in replacements:
            pattern = r'\s+'.join(map(re.escape, old.split(' ')))
            matches = list(re.finditer(pattern, prose))
            self.assertEqual(len(matches), 1, old)
            match, = matches
            edits.append((offsets[match.start()], offsets[match.end() - 1] + 1, new))
        for begin, end, new in sorted(edits, reverse=True):
            page = page[:begin] + new + page[end:]
        return page

    def check_edit(self, old, new, errors):
        original = GUIDE.read_bytes()
        page = self.edited_page(original.decode('utf-8'), (old, new))
        self.check_copy(original, page, errors)

    def check_copy(self, original, page, errors):
        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            guide = Path(directory) / GUIDE.name
            guide.write_text(page, encoding='utf-8')
            try:
                self.assertEqual(unit_errors(guide), errors)
            finally:
                guide.write_bytes(original)
                self.assertEqual(unit_errors(guide), [])

    def test_each_raw_unit_is_checked_independently(self):
        for name, column, before, after, unit, wrong in (
            ('impedance.dat', 'frequency', 'frequency is in Hz', 'frequency is in MHz', 'Hz', 'MHz'),
            ('impedance.dat', 'impedance magnitude', 'is in Ω.', 'is in kΩ.', 'Ω', 'kΩ'),
            ('ring.dat', 'time', 'time is in seconds', 'time is in picoseconds', 'seconds', 'picoseconds'),
            ('ring.dat', 'voltage', 'voltage in volts.', 'voltage in millivolts.', 'volts', 'millivolts'),
        ):
            with self.subTest(file=name, column=column):
                self.check_edit(before, after, [f'{name} {column}: expected {unit!r}, found {wrong!r}'])

    def test_swapped_filenames_change_the_claim_associations(self):
        original = GUIDE.read_bytes()
        swapped = self.edited_page(
            original.decode('utf-8'),
            ('In `impedance.dat`,', 'In `ring.dat`,'),
            ('In `ring.dat`,', 'In `impedance.dat`,'),
        )
        self.check_copy(original, swapped, [
            'impedance.dat frequency: raw-unit claim found in ring.dat',
            'impedance.dat impedance magnitude: raw-unit claim found in ring.dat',
            'ring.dat time: raw-unit claim found in impedance.dat',
            'ring.dat voltage: raw-unit claim found in impedance.dat',
        ])

    def test_malformed_duplicates_are_counted_before_validation(self):
        for appended, error in (
            (' Time is in ???.', 'ring.dat time: expected one raw-unit claim, found 2'),
            (' In `ring.dat` ???.', 'ring.dat: expected one file introduction, found 2'),
            (f'\n\n{LEAD} ???.', f'{GUIDE.name}: expected one local tank raw-unit paragraph, found 2'),
            (f'\n\n{TITLE}\n===============\n', f'{GUIDE.name}: expected one {TITLE} section, found 2'),
        ):
            with self.subTest(appended=appended):
                self.check_edit('voltage in volts.', 'voltage in volts.' + appended, [error])
        self.check_edit('time is in seconds', 'time is in seconds and time in ???', [
            'ring.dat time: expected one raw-unit claim, found 2',
        ])

    def test_units_include_the_entire_clause_and_use_the_printed_spelling(self):
        for wrong, observed in (
            ('seconds or picoseconds', 'seconds or picoseconds'),
            ('`seconds`', '<code span>'),
            ('s', 's'),
        ):
            with self.subTest(unit=wrong):
                self.check_edit('time is in seconds', f'time is in {wrong}', [
                    f"ring.dat time: expected 'seconds', found {observed!r}",
                ])
        self.check_edit('voltage in volts.', 'voltage in volts or millivolts.', [
            "ring.dat voltage: expected 'volts', found 'volts or millivolts'",
        ])
        self.check_edit('In `ring.dat`,', 'In ring.dat,', [
            'ring.dat: expected the literal introduction "In `ring.dat`,"',
        ])
        self.check_edit('is in Ω.', 'is in \u2126.', [
            "impedance.dat impedance magnitude: expected 'Ω' (U+03A9), found '\u2126' (U+2126)",
        ])

    def test_next_heading_ends_the_section(self):
        for heading in ('### Child heading', 'Next section\n------------'):
            with self.subTest(heading=heading):
                self.check_edit(LEAD, f'{heading}\n\n{LEAD}', [
                    f'{GUIDE.name}: expected one local tank raw-unit paragraph, found 0',
                ])
        original = GUIDE.read_bytes()
        outside = original.decode('utf-8') + f'\n### Other traces\n\n{LEAD} Other data.\n'
        self.check_copy(original, outside, [])

    def test_comment_and_code_decoys_are_ignored(self):
        decoy = f'{LEAD} In `ring.dat`, time is in ???.'
        intro = 'In `ring.dat`, time is in seconds'
        self.check_edit(intro, f'{intro}\n<!--\n\n# {TITLE}\n\n{decoy}\n-->', [
            'ring.dat voltage: expected one raw-unit claim, found 0',
        ])
        self.check_edit(LEAD, f'<!--\n# {TITLE}\n\n{decoy}\n-->\n\n{LEAD}', [])
        original = GUIDE.read_bytes()
        _, raw, _ = unit_paragraph(original.decode('utf-8'))
        self.check_copy(original, f'## Run the LC <!-- notes -->tank\n\n{raw}\n', [])
        self.check_edit(intro, f'In <!-- {decoy} -->\n`ring.dat`, time is in seconds', [])
        self.check_edit('voltage in volts.', f'voltage in volts. <!-- {decoy} --> ``{decoy}``', [])
        self.check_edit('voltage in volts.',
                        'voltage in volts. A literal `<!--`. Time is in ???. <!-- draft -->', [
                            'ring.dat time: expected one raw-unit claim, found 2',
                        ])

    def test_control_edits_ignore_identical_hidden_claims(self):
        original = GUIDE.read_bytes()
        page = original.decode('utf-8')
        _, raw, _ = unit_paragraph(page)
        intro = 'In `ring.dat`, time is in seconds'
        tail = 'voltage in volts.'
        hidden = f'<!-- Draft time claim\n{intro} --> ``{intro}``'
        fence = f'```markdown\n{raw}\n```\n\n'
        outside = f'\n\n## Other traces\n\n{raw}\n'
        decorated = fence + self.edited_page(page, (tail, f'{tail} {hidden}')) + outside
        self.check_copy(original, decorated, [])
        fault = self.edited_page(decorated, (intro, intro.replace('seconds', 'picoseconds')))
        self.assertIn(hidden, fault)
        self.assertTrue(fault.startswith(fence))
        self.assertTrue(fault.endswith(outside))
        self.check_copy(decorated.encode('utf-8'), fault, [
            "ring.dat time: expected 'seconds', found 'picoseconds'",
        ])

    def test_fenced_and_indented_examples_are_ignored(self):
        decoy = f'{LEAD} In `ring.dat`, time is in ???.'
        for example in (f'```text\n# {TITLE}\n\n{decoy}\n```',
                        f'~~~text `example`\n# {TITLE}\n\n{decoy}\n~~~',
                        f'    # {TITLE}\n\n    {decoy}'):
            with self.subTest(example=example):
                self.check_edit(LEAD, f'{example}\n\n{LEAD}', [])
        self.check_edit(LEAD, f'```draft `example`\n\n{LEAD}', [])

    def test_code_span_cannot_cross_a_block_boundary(self):
        self.check_edit(LEAD, f'An opening ``\n\n{LEAD} A closing ``.', [])
        self.check_edit('In `ring.dat`,', 'An opening ``\n\n`` In `ring.dat`,', [
            'ring.dat: expected one file introduction, found 0',
        ])

    def test_line_wrapping_and_display_units_are_independent(self):
        self.check_edit(LEAD, LEAD.replace('are in', 'are\n  in'), [])
        self.check_edit('In `ring.dat`, time is in seconds and voltage in volts.',
                        'In\n`ring.dat`, time is in\n    seconds and voltage\nin volts.', [])
        self.check_edit('is in Ω.', 'is in Ω. The peak is near 2880 MHz and 0.0797 kΩ.', [])
        self.check_edit('voltage in volts.', 'voltage in volts. The decay is about 0.195 ns.', [])
