# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the tank example's published equation column with the nominal circuit."""

from decimal import Decimal
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


README = Path(__file__).resolve().parents[1] / 'examples/inductor/tank/README.md'
TITLE = 'Nominal simulation'
HEADINGS = ('Quantity', 'Circuit equation', 'ngspice')
QUANTITIES = {
    'Impedance peak frequency': ('peak_hz', 1e-9, 'GHz', 5),
    'Peak impedance magnitude': ('peak_ohm', 1, 'Ω', 5),
    'Ring-down period': ('period_s', 1e12, 'ps', 2),
    'Amplitude decay time': ('decay_s', 1e12, 'ps', 2),
    'Low-loss peak frequency': ('ideal_hz', 1e-9, 'GHz', 5),
}
ATX = re.compile(r' {0,3}#{1,6}(?:[ \t]+([^\n]*)|$)')
SETEXT = re.compile(r' {0,3}(?:=+|-+)[ \t]*')
INDENTED = re.compile(r' {4}| {0,3}\t')
FENCE = re.compile(r' {0,3}(?:(`{3,})[^`]*|(~{3,}).*)')
COMMENT = re.compile(r' {0,3}<!--')
INLINE = re.compile(
    r'<!--.*?-->|(?P<code>(?<!`)(?P<quote>`+)(?!`).*?(?<!`)(?P=quote)(?!`))',
    re.S,
)
ROW_TOKEN = re.compile(INLINE.pattern + r'|(?P<pipe>\|)', INLINE.flags)


def markdown_blocks(page):
    """Yield headings and paragraphs, keeping the source range of each paragraph."""
    paragraph = []
    fence_close = None
    in_comment = False
    offset = 0
    for source_line in page.splitlines(keepends=True):
        line_start = offset
        offset += len(source_line)
        line = source_line.splitlines()[0]
        if fence_close is not None:
            if fence_close.fullmatch(line):
                fence_close = None
            continue
        if in_comment:
            in_comment = '-->' not in line
            continue

        if paragraph and SETEXT.fullmatch(line):
            yield True, paragraph, None
            paragraph = []
            continue

        heading = ATX.fullmatch(line)
        fence = FENCE.fullmatch(line)
        comment = COMMENT.match(line)
        if line.strip() and not (heading or fence or comment or INDENTED.match(line)):
            if not paragraph:
                paragraph_start = line_start
            paragraph.append(line)
            paragraph_end = line_start + len(line)
            continue

        if paragraph:
            yield False, paragraph, slice(paragraph_start, paragraph_end)
            paragraph = []
        if heading:
            title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', heading[1] or '')
            yield True, [title], None
        if fence:
            marker = fence[1] or fence[2]
            fence_close = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
        if comment:
            in_comment = '-->' not in line[comment.end():]

    if paragraph:
        yield False, paragraph, slice(paragraph_start, paragraph_end)


def row_parts(text):
    """Split the first line at visible pipes after matching inline markup in the text."""
    end = len(text.partition('\n')[0])
    parts = []
    cell = ''
    start = 0
    for token in ROW_TOKEN.finditer(text):
        if token.start() >= end:
            break
        cell += text[start:token.start()]
        if token['pipe']:
            parts.append(cell.strip(' \t'))
            cell = ''
        elif token['code']:
            cell += text[token.start():min(token.end(), end)]
        start = token.end()
    parts.append((cell + text[start:end]).strip(' \t'))
    return parts


def row_cells(parts):
    # Keep partial rows eligible for counting before checking their framing.
    start = 1 if parts[0] == '' else 0
    end = len(parts) - 1 if parts[-1] == '' else len(parts)
    return parts[start:end]


def claims(text, label):
    return re.match(rf'{re.escape(label)}\b', text) is not None


def row_claims(parts, label):
    cells = row_cells(parts)
    return len(parts) > 1 and bool(cells) and claims(cells[0], label)


def only(items, label):
    if len(items) != 1:
        raise ValueError(f'expected one {label}, found {len(items)}')
    return items[0]


def equation_table(page):
    """Return the selected table's lines and its source range."""
    sections = []
    in_section = False
    for heading, lines, source in markdown_blocks(page):
        if heading:
            visible = INLINE.sub(lambda token: token[0] if token['code'] else '', '\n'.join(lines))
            in_section = ' '.join(visible.split()) == TITLE
            if in_section:
                sections.append([])
        elif in_section:
            sections[-1].append((lines, source))

    section = only(sections, f'{TITLE} section')
    table = only([block for block in section if row_claims(row_parts('\n'.join(block[0])), HEADINGS[0])],
                 'Quantity table lead-in')
    if table is not section[0]:
        raise ValueError(f'Quantity table must be the first block under {TITLE}')
    return table


def printed_equations(page):
    lines, _ = equation_table(page)
    parts = [row_parts(line) for line in lines]
    header = only([row for row in parts if row_claims(row, HEADINGS[0])], 'Quantity header')
    headings = row_cells(header)
    columns = {label: only([index for index, cell in enumerate(headings) if claims(cell, label)],
                           f'{label} column') for label in HEADINGS}
    rows = {quantity: only([row for row in parts[1:] if row_claims(row, quantity)], f'{quantity} row')
            for quantity in QUANTITIES}

    if len(parts) != len(QUANTITIES) + 2:
        raise ValueError('unexpected rows in the Quantity table')
    if any(len(row) != len(HEADINGS) + 2 or row[0] or row[-1] for row in parts):
        raise ValueError('expected three pipe-delimited columns in every Quantity table row')
    if set(headings) != set(HEADINGS) or row_cells(parts[1]) != ['---', '---:', '---:']:
        raise ValueError('invalid Quantity table headings or divider')

    readings = {}
    for quantity, (_, _, unit, places) in QUANTITIES.items():
        cells = row_cells(rows[quantity])
        if cells[0] != quantity:
            raise ValueError(f'invalid quantity label {cells[0]!r}')
        reading = cells[columns['Circuit equation']]
        if not re.fullmatch(rf'(?:0|[1-9][0-9]*)\.[0-9]{{{places}}} {unit}', reading):
            raise ValueError(f'invalid Circuit equation reading for {quantity}: {reading!r}; '
                             f'expected {unit} to {places} decimal places')
        readings[quantity] = reading
    return readings


def disagreements(page, predictions):
    readings = printed_equations(page)
    return [f'{quantity}: README gives {readings[quantity]}, calculated {expected}'
            for quantity, expected in predictions.items() if readings[quantity] != expected]


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class TankEquationTableTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank.bench import components

        nominal = components()
        values = dict(nominal.response(), ideal_hz=nominal.f0)
        cls.predictions = {quantity: f'{values[key] * scale:.{places}f} {unit}'
                           for quantity, (key, scale, unit, places) in QUANTITIES.items()}

    def setUp(self):
        self.page = README.read_text(encoding='utf-8')

    def table_fixture(self):
        lines, _ = equation_table(self.page)
        return '\n'.join(lines)

    def with_table(self, replacement):
        _, source = equation_table(self.page)
        return self.page[:source.start] + replacement + self.page[source.stop:]

    @staticmethod
    def data_columns(table):
        header = [cell.strip() for cell in table.splitlines()[0].split('|')]
        return header.index('Circuit equation'), header.index('ngspice')

    @staticmethod
    def change_cell(row, column, replacement):
        cells = row.split('|')
        cells[column] = cells[column].replace(cells[column].strip(), replacement, 1)
        return '|'.join(cells)

    def sample_table(self):
        sample_readings = {
            'Impedance peak frequency': '2.87954 GHz',
            'Peak impedance magnitude': '79.66449 Ω',
            'Ring-down period': '354.87 ps',
            'Amplitude decay time': '194.75 ps',
            'Low-loss peak frequency': '2.93531 GHz',
        }
        table = self.table_fixture()
        _, measured_col = self.data_columns(table)
        header, divider, *rows = table.splitlines()
        samples = [self.change_cell(row, measured_col, sample_readings[row.split('|')[1].strip()])
                   for row in rows]
        return '\n'.join([header, divider, *samples])

    def test_nominal_equations_match_readme(self):
        errors = disagreements(self.page, self.predictions)
        if errors:
            self.fail('\n'.join(errors))

    def test_each_equation_substitution_is_diagnosed(self):
        table = self.sample_table()
        equation_col, measured_col = self.data_columns(table)
        for line in table.splitlines()[2:]:
            cells = [cell.strip() for cell in line.split('|')]
            quantity, equation, measured = cells[1], cells[equation_col], cells[measured_col]
            with self.subTest(quantity=quantity):
                replacement = measured
                if quantity == 'Low-loss peak frequency':
                    self.assertEqual(equation, measured)
                    number, unit = equation.split()
                    replacement = f'{Decimal(number) + Decimal("0.00001")} {unit}'
                else:
                    self.assertNotEqual(equation, measured)
                changed = self.with_table(table.replace(line, self.change_cell(line, equation_col, replacement), 1))
                self.assertEqual(disagreements(changed, self.predictions), [
                    f'{quantity}: README gives {replacement}, calculated {self.predictions[quantity]}',
                ])
        self.assertEqual(disagreements(self.page, self.predictions), [])

    def test_equation_readings_follow_data_headings(self):
        table = self.sample_table()
        equation_col, measured_col = self.data_columns(table)
        header, divider, *rows = table.splitlines()

        def swap_data_cells(line):
            cells = line.split('|')
            cells[2], cells[3] = cells[3], cells[2]
            return '|'.join(cells)

        expected = []
        for row in rows:
            cells = [cell.strip() for cell in row.split('|')]
            key, equation, measured = cells[1], cells[equation_col], cells[measured_col]
            if equation != measured:
                expected.append(f'{key}: README gives {measured}, calculated {self.predictions[key]}')
        self.assertEqual(len(expected), 4)
        swapped_header = swap_data_cells(header)
        swapped = self.with_table('\n'.join([swapped_header, divider, *rows]))
        self.assertCountEqual(disagreements(swapped, self.predictions), expected)
        reordered = '\n'.join([swapped_header, divider, *(swap_data_cells(row) for row in reversed(rows))])
        self.assertEqual(printed_equations(self.with_table(reordered)), self.predictions)

    def test_measured_only_edit_keeps_equation_readings(self):
        table = self.table_fixture()
        _, measured_col = self.data_columns(table)
        row = table.splitlines()[2]
        changed = self.with_table(table.replace(row, self.change_cell(row, measured_col, 'draft'), 1))
        self.assertEqual(printed_equations(changed), self.predictions)

    def test_malformed_duplicates_count_before_values(self):
        table = self.table_fixture()
        header, _, row, *_ = table.splitlines()
        equation_col, _ = self.data_columns(table)
        quantity = row.split('|')[1].strip()
        invalid_row = self.change_cell(row, equation_col, 'invalid')
        invalid_table = table.replace(row, invalid_row, 1)
        cases = (
            (f'{invalid_table}\n\n## {TITLE}\n\nDraft.', f'{TITLE} section'),
            (f'{invalid_table}\n\n| Quantity | draft', 'Quantity table lead-in'),
            (f'{invalid_table}\n| Quantity | draft', 'Quantity header'),
            (invalid_table.replace(header, header[:-1] + '| Circuit equation draft |', 1), 'Circuit equation column'),
            (f'{invalid_table}\n| {quantity} | draft', f'{quantity} row'),
        )
        for replacement, label in cases:
            with self.subTest(label=label):
                # Even the original equation value is malformed by this point.
                with self.assertRaisesRegex(ValueError, f'expected one {label}, found 2'):
                    printed_equations(self.with_table(replacement))
        self.assertEqual(printed_equations(self.page), self.predictions)

    def test_hidden_tables_cannot_rescue_missing_target(self):
        table = self.table_fixture()
        for replacement in (f'```markdown\n{table}\n```',
                            f'~~~markdown\n{table}\n~~~',
                            f'An unmatched `\n~~~\n`\n\n{table}\n~~~',
                            '\n'.join(f'    {line}' for line in table.splitlines()),
                            f'<!--\n{table}\n-->',
                            f'An unmatched `\n<!--\n`\n\n{table}\n-->',
                            f'### Draft\n\n{table}',
                            f'Draft\n-----\n\n{table}'):
            with self.subTest(replacement=replacement.splitlines()[0]):
                with self.assertRaisesRegex(ValueError, 'expected one Quantity table lead-in, found 0'):
                    printed_equations(self.with_table(replacement))

    def test_code_span_comment_opener_keeps_duplicate_visible(self):
        table = self.table_fixture()
        row = table.splitlines()[2]
        _, measured_col = self.data_columns(table)
        quantity = row.split('|')[1].strip()
        literal = self.change_cell(row, measured_col, '`<!--`')
        duplicate = f'| {quantity} | draft <!-- revision -->'
        changed = table.replace(row, f'{literal}\n{duplicate}', 1)
        with self.assertRaisesRegex(ValueError, f'expected one {quantity} row, found 2'):
            printed_equations(self.with_table(changed))
        self.assertEqual(printed_equations(self.page), self.predictions)

    def test_inline_comments_are_ignored_in_headings_and_cells(self):
        table = self.table_fixture()
        header = table.splitlines()[0]
        commented = header.replace('Circuit equation', 'Circuit <!-- | Quantity | draft | -->equation')
        changed = table.replace(header, commented, 1)
        self.assertEqual(printed_equations(self.with_table(changed)), self.predictions)
        title = 'Nominal <!-- draft -->simulation'
        for heading in (f'## {title}', f'{title}\n-------'):
            with self.subTest(heading=heading):
                self.assertEqual(printed_equations(f'{heading}\n\n{changed}\n'), self.predictions)

    def test_multiline_inline_markup_hides_pipes_in_paragraph_lead_in(self):
        table = self.table_fixture()
        for paragraph in ('Quantity `` | draft\nquoted text``', 'Quantity <!-- | draft\nrevision -->'):
            with self.subTest(paragraph=paragraph):
                changed = self.with_table(f'{table}\n\n{paragraph}')
                self.assertEqual(printed_equations(changed), self.predictions)

    def test_backtick_in_fence_info_keeps_duplicate_visible(self):
        table = self.table_fixture()
        changed = self.with_table(f'{table}\n\n```invalid`info\n\n| Quantity | draft')
        with self.assertRaisesRegex(ValueError, 'expected one Quantity table lead-in, found 2'):
            printed_equations(changed)

    def test_blocks_cannot_join_into_a_table(self):
        table = self.table_fixture()
        header, body = table.split('\n', 1)
        for boundary in ('', '<!-- draft -->\n', '    example\n', '### Draft\n', '~~~\n~~~\n'):
            with self.subTest(boundary=boundary):
                changed = self.with_table(f'{header}\n{boundary}\n{body}')
                with self.assertRaisesRegex(ValueError, r'expected one .* row, found 0'):
                    printed_equations(changed)
        with self.assertRaisesRegex(ValueError, 'Quantity table must be the first block'):
            printed_equations(self.with_table(f'Notes on the table.\n\n{table}'))

    def test_equation_value_requires_published_spelling(self):
        table = self.table_fixture()
        equation_col, _ = self.data_columns(table)
        row = table.splitlines()[2]
        cells = [cell.strip() for cell in row.split('|')]
        quantity, equation = cells[1], cells[equation_col]
        number, unit = equation.split()
        for invalid in (f'+{equation}', f'0{equation}', f'{number}0 {unit}', f'{number}  {unit}',
                        f'`{equation}`', f'{number}e9 Hz', f'{number} ghz'):
            with self.subTest(reading=invalid):
                changed = self.with_table(table.replace(row, self.change_cell(row, equation_col, invalid), 1))
                with self.assertRaisesRegex(ValueError, f'invalid Circuit equation reading for {quantity}'):
                    printed_equations(changed)


class TankEquationTableWithQuotedCopyTest(TankEquationTableTest):
    def setUp(self):
        super().setUp()
        table = self.table_fixture()
        self.page = self.with_table(f'{table}\n\nQuoted table: ``\n{table}\n``')


class TankEquationTableWithUpdatedNgspiceTest(TankEquationTableTest):
    def setUp(self):
        super().setUp()
        table = self.table_fixture()
        _, measured_col = self.data_columns(table)
        lines = table.splitlines()
        index = next(index for index, row in enumerate(lines)
                     if row.split('|')[1].strip() == 'Low-loss peak frequency')
        lines[index] = self.change_cell(lines[index], measured_col, '2.93532 GHz')
        self.page = self.with_table('\n'.join(lines))
