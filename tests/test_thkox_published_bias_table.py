# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the published loaded DC voltage intervals to their devices and terminals."""

from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from generators.klayout.release import kit_version
from tests.test_inductor_tank_drive import ATX, COMMENT_OPEN, FENCE_OPEN, INDENTED, INLINE, SETEXT, only


ROOT = Path(__file__).resolve().parents[1]
LIMITS_PAGE = ROOT / 'docs/limits.md'
LOADED_RANGE = Path('devices/thkox/loaded_range.json')
OXIDE_TITLE = 'Thick-oxide transistors'
LOADED_TITLE = 'Loaded DC and reverse body bias'
LEAD = 'The predictive models cover loaded settled DC'
TERMINALS = {
    'Source to body': ('V_SB', 'VSB_V'),
    'Gate to body': ('V_GB', 'VGB_V'),
    'Drain to body': ('V_DB', 'VDB_V'),
}
DEVICE_LABELS = {'nmos': 'nMOS', 'pmos': 'pMOS'}
VOLTAGE_SYMBOL = re.compile(r'\bV_[A-Z]+\b')
ENDPOINT = r'(?:0|[+−](?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9]))'
INTERVAL = re.compile(rf'`(V_[A-Z]+)` \[({ENDPOINT}), ({ENDPOINT})\] (\S+)')


@dataclass(frozen=True)
class MarkdownBlock:
    start: int
    text: str
    level: int = 0


def markdown_blocks(page):
    """Yield headings and source-positioned text blocks before reading inline markup."""
    paragraph_start = None
    fence_close = None
    in_comment = False
    next_offset = 0
    for source_line in page.splitlines(keepends=True):
        offset = next_offset
        next_offset += len(source_line)
        line = source_line.rstrip('\r\n')
        if fence_close is not None:
            if fence_close.fullmatch(line):
                fence_close = None
            continue
        if in_comment:
            in_comment = '-->' not in line
            continue
        heading = ATX.fullmatch(line)
        fence = FENCE_OPEN.fullmatch(line)
        comment = COMMENT_OPEN.match(line)
        if paragraph_start is not None and SETEXT.fullmatch(line):
            title = ' '.join(page[paragraph_start:paragraph_end].split())
            yield MarkdownBlock(paragraph_start, title, 1 if line.lstrip().startswith('=') else 2)
            paragraph_start = None
            continue
        if not (heading or fence or comment or INDENTED.match(line) or not line.strip()):
            if paragraph_start is None:
                paragraph_start = offset
            paragraph_end = offset + len(line)
            continue
        if paragraph_start is not None:
            yield MarkdownBlock(paragraph_start, page[paragraph_start:paragraph_end])
            paragraph_start = None
        if heading:
            title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', heading[1] or '')
            level = len(line.lstrip().split(maxsplit=1)[0])
            yield MarkdownBlock(offset, ' '.join(title.split()), level)
        elif fence:
            marker = fence[1] or fence[2]
            fence_close = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
        elif comment:
            in_comment = '-->' not in line[comment.end():]
    if paragraph_start is not None:
        yield MarkdownBlock(paragraph_start, page[paragraph_start:paragraph_end])


def separator_text(text):
    """Hide comments and pipes inside code spans, preserving source offsets."""
    def mask(token):
        if token['code']:
            return token[0].replace('|', '\0')
        return re.sub(r'[^\r\n]', ' ', token[0])

    return INLINE.sub(mask, text)


def inline_text(text):
    """Read visible text and claim markers from the same inline tokens."""
    visible = []
    claims = []
    start = 0
    for span in INLINE.finditer(text):
        prose = text[start:span.start()]
        visible.append(prose)
        claims.append(prose)
        if span['code']:
            visible.append(span[0])
            symbol = span[0].strip('`')
            claims.append(span[0] if VOLTAGE_SYMBOL.fullmatch(symbol) else '\0')
        start = span.end()
    visible.append(text[start:])
    claims.append(text[start:])
    return ''.join(visible).strip(), ''.join(claims)


def loaded_table(page):
    blocks = list(markdown_blocks(page))
    oxide = only([i for i, block in enumerate(blocks) if block.level and block.text == OXIDE_TITLE],
                 f'{OXIDE_TITLE} section')
    oxide_level = blocks[oxide].level
    oxide_end = next((i for i in range(oxide + 1, len(blocks))
                      if 0 < blocks[i].level <= oxide_level), len(blocks))
    loaded = only([i for i in range(oxide + 1, oxide_end)
                   if blocks[i].level and blocks[i].text == LOADED_TITLE], f'{LOADED_TITLE} section')

    paragraphs = []
    tables = []
    for block in blocks[loaded + 1:oxide_end]:
        if block.level:
            break
        lines = separator_text(block.text).splitlines()
        has_divider = (len(lines) > 1 and '|' in lines[0] and '|' in lines[1]
                       and re.fullmatch(r'[ \t|:-]+', lines[1]))
        if has_divider or lines[0].lstrip().startswith('|'):
            tables.append(block)
        else:
            visible, _ = inline_text(block.text)
            prose = ' '.join(visible.split())
            if re.match(rf'{LEAD}\b', prose):
                paragraphs.append(block)
    paragraph = only(paragraphs, 'loaded DC lead paragraph')
    table = only(tables, 'loaded DC table')
    if table.start <= paragraph.start:
        raise ValueError('expected the loaded DC table after its lead paragraph')
    return table


def row_cells(line, separators):
    boundaries = [match.start() for match in re.finditer(r'\|', separators)]
    if not separators.lstrip().startswith('|'):
        boundaries.insert(0, -1)
    if not separators.rstrip().endswith('|'):
        boundaries.append(len(line))
    return [line[left + 1:right].strip() for left, right in zip(boundaries, boundaries[1:])]


def table_rows(table):
    return [row_cells(line, separator_text(line)) for line in table.text.splitlines()]


def headings(header):
    return [inline_text(cell)[0] for cell in header]


def format_row(cells):
    return '| ' + ' | '.join(cells) + ' |'


def bias_cells(page, devices):
    table = loaded_table(page)
    rows = [[inline_text(cell) for cell in row] for row in table_rows(table)]
    header = [visible for visible, _ in rows[0]]
    columns = {
        label: only([i for i, cell in enumerate(header) if cell == label], f'{label} column')
        for label in ('Device', *TERMINALS)
    }
    if len(header) != len(columns):
        raise ValueError(f'expected {len(columns)} loaded DC columns, found {len(header)}')
    data = rows[2:]
    device_column = columns['Device']
    by_device = {
        device: only([row for row in data if len(row) > device_column and row[device_column][0] == device],
                     f'{device} row')
        for device in devices
    }
    if len(data) != len(by_device):
        raise ValueError(f'expected {len(by_device)} device rows, found {len(data)}')
    for device, row in by_device.items():
        if len(row) != len(columns):
            raise ValueError(f'{device}: expected {len(columns)} row cells, found {len(row)}')
    for line in table.text.splitlines():
        separators = separator_text(line).strip()
        if not (separators.startswith('|') and separators.endswith('|')):
            raise ValueError(f'invalid loaded DC table row {line!r}')
    if [visible for visible, _ in rows[1]] != ['---'] * len(columns):
        raise ValueError('invalid loaded DC table divider')
    # Count claims before checking the symbol, unit or endpoints of any cell.
    cells = {}
    for device, row in by_device.items():
        for terminal in TERMINALS:
            visible, claims = row[columns[terminal]]
            count = max(len(VOLTAGE_SYMBOL.findall(claims)), claims.count('['))
            if count != 1:
                raise ValueError(f'{device} {terminal}: expected one interval claim, found {count}')
            cells[device, terminal] = visible
    return cells


def declared_intervals(root):
    path = root / LOADED_RANGE
    declaration = json.loads(path.read_bytes(), parse_float=Decimal)
    expected = {}
    for name, bounds in declaration['devices'].items():
        contract = json.loads(path.with_name(f'{name}.json').read_bytes())
        device = DEVICE_LABELS[contract['polarity']]
        for terminal, (_, key) in TERMINALS.items():
            expected[device, terminal] = tuple(map(Decimal, bounds[key]))
    if expected.keys() != {(device, terminal) for device in DEVICE_LABELS.values() for terminal in TERMINALS}:
        raise ValueError('loaded range declaration must supply six intervals for nMOS and pMOS')
    return expected


def signed_decimal(value):
    return format(value, '+f').replace('-', '−') if value else '0'


def format_bounds(bounds):
    lower, upper = map(signed_decimal, bounds)
    return f'[{lower}, {upper}]'


def cell_disagreements(cells, expected):
    errors = []
    for (device, terminal), cell in cells.items():
        label = f'{device} {terminal}'
        match = INTERVAL.fullmatch(cell)
        symbol = TERMINALS[terminal][0]
        wanted = expected[device, terminal]
        if not match:
            errors.append(f'{label}: expected `{symbol}` {format_bounds(wanted)} V, found invalid interval {cell!r}')
            continue
        printed_symbol, low, high, unit = match.groups()
        if printed_symbol != symbol:
            errors.append(f'{label}: expected {symbol}, found {printed_symbol}')
        if unit != 'V':
            errors.append(f'{label}: expected unit V, found {unit}')
        if tuple(Decimal(s.replace('−', '-')) for s in (low, high)) != wanted:
            errors.append(f'{label}: expected {format_bounds(wanted)} V, found [{low}, {high}] {unit}')
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the loaded DC table from kit 1.2')
class PublishedBiasTableTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = LIMITS_PAGE.read_text(encoding='utf-8')
        cls.expected = declared_intervals(ROOT)

    def assert_bias_table(self, page, expected):
        devices = tuple(dict.fromkeys(device for device, _ in expected))
        try:
            cells = bias_cells(page, devices)
        except ValueError as exc:
            self.fail(str(exc))
        errors = cell_disagreements(cells, expected)
        if errors:
            self.fail('\n'.join(errors))

    def test_published_limits(self):
        self.assert_bias_table(self.page, self.expected)

    def test_rendered_limits(self):
        from models.fit.limits import render

        self.assert_bias_table(render(ROOT), self.expected)

    def replace_table(self, replacement, page=None):
        if page is None:
            page = self.page
        table = loaded_table(page)
        return page[:table.start] + replacement + page[table.start + len(table.text):]

    def replace_cell(self, change, device='nMOS', terminal='Source to body', *, page=None):
        if page is None:
            page = self.page
        table = loaded_table(page)
        header, _, *rows = table_rows(table)
        labels = headings(header)
        identity, column = labels.index('Device'), labels.index(terminal)
        lines = table.text.splitlines()
        for i, cells in enumerate(rows, start=2):
            if inline_text(cells[identity])[0] == device:
                cells[column] = change(cells[column])
                lines[i] = format_row(cells)
                return self.replace_table('\n'.join(lines), page)
        self.fail(f'missing control row for {device}')

    def move_source_and_drain_columns(self, page):
        rows = table_rows(loaded_table(page))
        labels = headings(rows[0])
        source, drain = labels.index('Source to body'), labels.index('Drain to body')
        for cells in rows:
            cells[source], cells[drain] = cells[drain], cells[source]
        return self.replace_table('\n'.join(map(format_row, rows)), page)

    def assert_control(self, page, diagnosis):
        with self.assertRaisesRegex(AssertionError, diagnosis):
            self.assert_bias_table(page, self.expected)
        self.assert_bias_table(self.page, self.expected)

    def test_exchanged_device_labels(self):
        table = loaded_table(self.page).text
        swapped = re.sub(r'\| ([np])MOS \|', lambda m: '| pMOS |' if m[1] == 'n' else '| nMOS |', table)
        self.assert_control(self.replace_table(swapped), r'nMOS Source to body: expected \[.*\] V, found \[−')

    def test_exchanged_column_headings(self):
        table = loaded_table(self.page).text
        swapped = re.sub('Source to body|Drain to body',
                         lambda m: 'Drain to body' if m[0].startswith('Source') else 'Source to body', table)
        self.assert_control(self.replace_table(swapped), 'nMOS Source to body: expected V_SB, found V_DB')

    def test_wrong_unit(self):
        self.assert_control(self.replace_cell(lambda cell: cell.replace('] V', '] mV')),
                            'nMOS Source to body: expected unit V, found mV')

    def test_wrong_signed_endpoint(self):
        self.assert_control(self.replace_cell(lambda cell: cell.replace('[0, +', '[0, −')),
                            r'nMOS Source to body: expected \[.*\] V, found \[0, −')

    def test_exact_decimals_and_written_order(self):
        more_digits = self.replace_cell(lambda cell: cell.replace('] V', '000000000000000001] V'))
        self.assert_control(more_digits, r'nMOS Source to body: expected \[.*\] V, found')
        reversed_bounds = self.replace_cell(lambda cell: re.sub(r'\[0, (\+[^\]]+)\]', r'[\1, 0]', cell))
        self.assert_control(reversed_bounds, r'nMOS Source to body: expected \[0, \+.*\] V, found \[\+')

    def test_nonemitted_interval_spellings(self):
        terminal = 'Source to body'
        published = bias_cells(self.page, DEVICE_LABELS.values())
        for old, new in (('`V_SB`', 'V_SB'), ('`V_SB`', '``V_SB``'), ('[0, +', '(0, +'),
                         ('[0, +', '[+0, +'), ('[0, +', '[0, '), ('[−', '[-')):
            device = 'pMOS' if old == '[−' else 'nMOS'
            with self.subTest(old=old, new=new):
                page = self.replace_cell(lambda cell: cell.replace(old, new), device, terminal)
                expected = f'`V_SB` {format_bounds(self.expected[device, terminal])} V'
                observed = published[device, terminal].replace(old, new)
                self.assert_control(page, re.escape(
                    f'{device} {terminal}: expected {expected}, found invalid interval {observed!r}'))

    def test_rows_and_columns_can_move_with_their_labels(self):
        header, divider, first, second = loaded_table(self.page).text.splitlines()
        self.assert_bias_table(self.replace_table('\n'.join((header, divider, second, first))), self.expected)
        self.assert_bias_table(self.move_source_and_drain_columns(self.page), self.expected)

    def test_asymmetric_selected_range(self):
        from models.fit.limits import render

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch)))
        for name in ('checks', 'env', 'examples', 'generators', 'liberty', 'models', 'sources', 'sram', 'tech'):
            (root / name).symlink_to(ROOT / name)
        shutil.copytree(ROOT / 'devices', root / 'devices')
        path = root / LOADED_RANGE
        declaration = json.loads(path.read_bytes())
        for name, bounds in declaration['devices'].items():
            contract = json.loads(path.with_name(f'{name}.json').read_bytes())
            if contract['polarity'] == 'nmos':
                bounds.update(VGB_V=[0, 1.7999999], VDB_V=[0, 1.7])
            else:
                bounds.update(VGB_V=[-1.6999999, 0], VDB_V=[-1.6, 0])
        path.write_text(json.dumps(declaration), encoding='utf-8')

        expected = declared_intervals(root)
        page = render(root)
        for column_order, variant in (('rendered', page),
                                      ('source and drain moved', self.move_source_and_drain_columns(page))):
            with self.subTest(column_order=column_order):
                self.assert_exchanged_gate_and_drain_bounds(variant, expected)

    def assert_exchanged_gate_and_drain_bounds(self, page, expected):
        self.assert_bias_table(page, expected)
        table = loaded_table(page)
        header, _, *rows = table_rows(table)
        gate, drain = 'Gate to body', 'Drain to body'
        labels = headings(header)
        identity, gate_column, drain_column = (labels.index(label) for label in ('Device', gate, drain))
        for i, row in enumerate(rows, start=2):
            device = inline_text(row[identity])[0]
            gate_symbol, gate_bounds = row[gate_column].split(' ', 1)
            drain_symbol, drain_bounds = row[drain_column].split(' ', 1)
            changed = row.copy()
            changed[gate_column] = f'{gate_symbol} {drain_bounds}'
            changed[drain_column] = f'{drain_symbol} {gate_bounds}'
            lines = table.text.splitlines()
            lines[i] = format_row(changed)
            faulty = self.replace_table('\n'.join(lines), page)
            with self.subTest(device=device):
                with self.assertRaises(AssertionError) as failure:
                    self.assert_bias_table(faulty, expected)
                wanted_gate = format_bounds(expected[device, gate])
                wanted_drain = format_bounds(expected[device, drain])
                self.assertEqual(str(failure.exception).splitlines(), [
                    f'{device} {gate}: expected {wanted_gate} V, found {wanted_drain} V',
                    f'{device} {drain}: expected {wanted_drain} V, found {wanted_gate} V',
                ])
        self.assert_bias_table(page, expected)

    def test_malformed_duplicate_claims(self):
        for extra in ('`V_SB` broken', '`<!--` `V_SB` broken <!-- draft -->'):
            with self.subTest(extra=extra):
                broken = self.replace_cell(lambda cell: cell.replace('] V', f'] mV {extra}'))
                self.assert_control(broken,
                                    'nMOS Source to body: expected one interval claim, found 2')

    def test_malformed_duplicate_structures(self):
        table = loaded_table(self.page).text
        header, divider, *rows = table.splitlines()
        for replacement, diagnosis in (
                (f'{table}\n\n| Broken table |', 'loaded DC table'),
                (f'{table}\n\n{LEAD}. Broken paragraph.', 'loaded DC lead paragraph'),
                (f'{table}\n\n### {LOADED_TITLE}\n\nBroken section.', f'{LOADED_TITLE} section'),
                (f'{table}\n\n{OXIDE_TITLE}\n----------------------', f'{OXIDE_TITLE} section'),
                (f'{table}\n| nMOS | broken', 'nMOS row'),
                ('\n'.join((f'{header} Source to body |', divider, *rows)), 'Source to body column')):
            with self.subTest(duplicate=diagnosis):
                self.assert_control(self.replace_table(replacement), f'expected one {diagnosis}, found 2')

    def test_block_boundaries_precede_inline_markup(self):
        table = loaded_table(self.page).text
        hidden = '\n\n'.join((
            f'```text\n{table}\n```',
            f'~~~info`text\n{table}\n~~~~',
            f'<!--\n\n{table}\n\n-->',
            '\n'.join('    ' + row for row in table.splitlines()),
            'A paragraph with `literal\n| example |\ntext`.',
        ))
        commented = self.replace_cell(lambda cell: cell.replace('] V', '] <!-- `V_SB` | broken -->V'))
        self.assert_bias_table(self.replace_table(f'{table}\n\n{hidden}'), self.expected)
        self.assert_bias_table(commented, self.expected)

        for before, after in (('A literal `', '` stays in this paragraph.'),
                              ('A literal <!--', '--> stays in this paragraph.'),
                              ('```invalid`info', '')):
            with self.subTest(before=before):
                page = self.replace_table(f'{table}\n\n{before}\n\n{table}\n\n{after}')
                self.assert_control(page, 'expected one loaded DC table, found 2')

    def test_hidden_table_pipes_do_not_make_another_table(self):
        table = loaded_table(self.page).text
        for hidden in (f'A paragraph quoting ``{table}`` verbatim.',
                       f'A paragraph with a comment <!--{table}--> in it.'):
            with self.subTest(prefix=hidden.split('|', 1)[0]):
                page = self.replace_table(f'{table}\n\n{hidden}')
                self.assert_bias_table(page, self.expected)
                faulty = self.replace_cell(lambda cell: cell.replace('] V', '] mV'), page=page)
                self.assert_control(faulty, 'nMOS Source to body: expected unit V, found mV')

    def test_control_edits_selected_table_with_later_duplicate(self):
        table = loaded_table(self.page).text
        decoy = f'\n\n## Draft bounds\n\n{table}\n'
        page = self.page.rstrip('\n') + decoy
        self.assert_bias_table(page, self.expected)
        faulty = self.replace_cell(lambda cell: cell.replace('] V', '] mV'), page=page)
        self.assertTrue(faulty.endswith(decoy))
        self.assert_control(faulty, 'nMOS Source to body: expected unit V, found mV')

    def test_child_heading_does_not_supply_a_table(self):
        table = loaded_table(self.page).text
        broken = self.replace_cell(lambda cell: cell.replace('] V', '] mV'))
        broken_table = loaded_table(broken).text
        for heading in ('#### Draft', 'Draft\n====='):
            with self.subTest(heading=heading):
                self.assert_control(self.replace_table(f'{broken_table}\n\n{heading}\n\n{table}'),
                                    'nMOS Source to body: expected unit V, found mV')
                self.assert_control(self.replace_table(f'{heading}\n{table}'),
                                    'expected one loaded DC table, found 0')
