# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check signal-pad table headings, row labels and figures against the guide's IO record."""

from itertools import groupby, zip_longest
from math import floor
from pathlib import Path
import re
import unittest

from docs.guide.generate_reference import read_io_measurements


ROOT = Path(__file__).resolve().parents[1]
README = 'generators/io/README.logic.md'
LIMITS = 'docs/limits.md'
NUMBER = re.compile(
    r'(?<![\w.])(?P<bound><|below )?(?P<decimal>[+−-]?\d+(?:\.\d+)?)(?!\w|\.\d)'
    r'|\b(?P<count>four|five)(?= (?:other MOS process )?corners\b)'
)
CORNER_COUNTS = {'four': '4', 'five': '5'}
DELAY_FIELDS = ('delay_rise_ns', 'delay_fall_ns')
DRIVER_COLUMNS = (
    ('Low / high (V)', ('vol_v', 'voh_v')),
    ('Rising / falling delay from A (ns)', DELAY_FIELDS),
    ('Rising / falling edge (ns)', ('edge_rise_ns', 'edge_fall_ns')),
)
CLAMP_COLUMNS = (
    ('Pad voltage below / above (V)', 'pad_v', 1),
    ('Source current below / above (µA)', 'source_a', 1e6),
    ('Diode current below / above (nA)', 'diode_a', 1e9),
)
TABLE_HEADINGS = {
    'Driver': ('driver', tuple(heading for heading, _ in DRIVER_COLUMNS)),
    'Cell': ('clamp', tuple(heading for heading, _, _ in CLAMP_COLUMNS)),
}


def span(values):
    values = tuple(values)
    return min(values), max(values)


def measurement_label(table, column, heading, row):
    return f'{table} table, column {column} ({heading}), row {row}'


def table_cells(line):
    return tuple(cell.strip() for cell in line.strip().removeprefix('|').removesuffix('|').split('|'))


def expected_numbers(record):
    conditions = record['conditions']
    corners = record['corners']
    tt = corners['tt']
    supply = conditions['vdd_v']
    core_load = conditions['core_load_ff']
    pad_load = conditions['pad_load_pf']
    drive_current = conditions['drive_current_ua']
    input_edge = conditions['input_edge_ps']
    pull = conditions['enable_pull_ohm'] / 1_000
    clamp_resistance = conditions['clamp_source_resistance_ohm']

    def scaled_span_enable(key, scale=1):
        return span(corner['enable'][key] * scale for corner in corners.values())

    def clamp_field(cell, key, scale=1):
        return tuple(tt['clamps'][cell][side][key] * scale for side in ('below', 'above'))

    # Recover the source setpoints from the pad voltage and series resistor drop.
    source_v = tuple(v + clamp_resistance * i for v, i in zip(
        clamp_field('IO_IN', 'pad_v'), clamp_field('IO_IN', 'source_a'), strict=True))
    other = [corner for name, corner in corners.items() if name != 'tt']
    other_rx = [row for corner in other for row in corner['receivers'].values()]
    other_tx = [row for corner in other for row in corner['drivers'].values()]
    rx = [tt['receivers'][cell] for cell in ('IO_IN', 'IO_BIDIR')]
    oe = tt['enable']
    leakage = tt['leakage']

    # None marks geometry, ground and crossing conventions absent from the record.
    # A tuple in a single slot means all of its values support the same figure.
    paragraphs = {
        'These pads share': (None, supply, None, supply),
        'Each plate has': (None, None),
        'These are transistor-level observations': (
            supply, conditions['temp_c'], input_edge, conditions['max_step_ps'], core_load, pad_load),
        'Typical-corner driver timing': (
            pad_load, core_load, drive_current, drive_current, None, None, None, None, None, None),
        'both receivers switch': (
            tuple(row['threshold_v'] for row in rx), supply / 2, core_load,
            *(tuple(row[key] * 1_000 for row in rx) for key in DELAY_FIELDS)),
        'With `OE` low and either data value': (
            None, (-leakage['a0_pad0_a'] * 1e9, -leakage['a1_pad0_a'] * 1e9),
            supply, (leakage['a0_pad1_a'] * 1e9, leakage['a1_pad1_a'] * 1e9),
            pad_load, pull, oe['drive_high_ns'], oe['drive_low_ns'], None, len(corners),
            *scaled_span_enable('drive_high_ns'), *scaled_span_enable('drive_low_ns')),
        'To measure driver turn-off': (
            None, supply, core_load, input_edge, None, conditions['turn_off_current_fraction'] * 100,
            oe['turn_off_pull_up_ns'] * 1_000, oe['turn_off_pull_down_ns'] * 1_000, len(corners),
            *scaled_span_enable('turn_off_pull_up_ns', 1_000),
            *scaled_span_enable('turn_off_pull_down_ns', 1_000), pull, pad_load, None,
            *span(corner['enable'][key] for corner in corners.values()
                  for key in ('pull_high_to_low_ns', 'pull_low_to_high_ns'))),
        'With a source set to': (*source_v, clamp_resistance / 1_000),
        'the forward-biased clamp diode carries': (
            clamp_field('IO_IN', 'diode_a', 1e9), *conditions['io_in_clamp_tt_current_band_na'],
            *clamp_field('IO_BIDIR', 'diode_a', 1e9)),
        'the receiver switching voltages spanned': (
            len(other), *span(row['threshold_v'] for row in other_rx),
            *span(row[key] * 1_000 for row in other_rx for key in DELAY_FIELDS),
            *span(row[key] for row in other_tx for key in DELAY_FIELDS),
            max(abs(value) * 1e9 for corner in other for value in corner['leakage'].values())),
    }
    drivers = {
        label: tuple(tuple(tt['drivers'][cell][key] for key in keys) for _, keys in DRIVER_COLUMNS)
        for cell, label in (('IO_OUT', '`IO_OUT`'), ('IO_BIDIR', '`IO_BIDIR`, enabled'))
    }
    clamps = {
        f'`{cell}`': tuple(clamp_field(cell, key, scale) for _, key, scale in CLAMP_COLUMNS)
        for cell in ('IO_IN', 'IO_OUT', 'IO_BIDIR')
    }
    return paragraphs, {'driver': drivers, 'clamp': clamps}


def io_section(path):
    text = (ROOT / path).read_text(encoding='utf-8')
    heading = '#' if path == README else '##'
    _, found, body = text.partition(f'\n{heading} IO signal pads\n')
    if not found:
        raise AssertionError(f'{path}: missing IO signal pads section')
    return body.split(f'\n{heading} ', 1)[0]


def measured_row_indices(lines):
    headings = {(first, *columns): table for first, (table, columns) in TABLE_HEADINGS.items()}
    for blank, block in groupby(enumerate(lines), key=lambda item: not item[1].strip()):
        if blank:
            continue
        _, header = next(block)
        table = headings.get(table_cells(header))
        if table is not None:
            next(block, None)  # Skip the Markdown separator.
            for index, _ in block:
                yield table, index


def measurement_sections():
    for path in (README, LIMITS):
        body = io_section(path)
        yield path, False, body
        lines = body.splitlines(keepends=True)
        for _, index in measured_row_indices(lines):
            lines[index] = lines[index].replace('|', '| ', 1)
        yield path, True, ''.join(lines)


class IODocumentedNumbers(unittest.TestCase):
    def passages(self, body, record):
        paragraphs, tables = expected_numbers(record)
        for block in re.split(r'\n\s*\n', body.strip()):
            if block.startswith('|'):
                header, _, *lines = block.splitlines()
                rows = [table_cells(line) for line in lines]
                # The connections table has no measured figures.
                if not any(NUMBER.search(cell) for row in rows for cell in row):
                    continue
                row_heading, *headings = table_cells(header)
                self.assertIn(row_heading, TABLE_HEADINGS, 'IO table, column 1 (row heading)')
                table, expected_headings = TABLE_HEADINGS[row_heading]
                for position, (actual, expected) in enumerate(zip_longest(headings, expected_headings), 2):
                    self.assertEqual(actual, expected, f'{table} table, column {position} ({expected or actual})')
                self.assertIn(table, tables, f'Duplicate {table} table')
                expected_rows = tables.pop(table)
                remaining_rows = expected_rows.copy()
                for cell, *measurements in rows:
                    self.assertIn(cell, expected_rows, f'{table} table, unexpected row {cell}')
                    self.assertIn(cell, remaining_rows, f'{table} table, duplicate row {cell}')
                    self.assertEqual(len(measurements), len(expected_headings),
                                     f'{table} table, row {cell}: number of measurement cells')
                    row_values = remaining_rows.pop(cell)
                    for column, (heading, measurement, values) in enumerate(
                            zip(expected_headings, measurements, row_values, strict=True), 2):
                        yield measurement_label(table, column, heading, cell), measurement, values
                self.assertFalse(remaining_rows, f'{table} table, missing rows: {", ".join(remaining_rows)}')
            else:
                paragraph = ' '.join(block.split())
                anchor = next((key for key in paragraphs if key in paragraph), None)
                if anchor is None:
                    self.assertIsNone(NUMBER.search(paragraph), f'Unmapped figures in {paragraph}')
                else:
                    yield anchor, paragraph, paragraphs.pop(anchor)
        self.assertFalse(paragraphs, f'Missing IO passages: {", ".join(paragraphs)}')
        for table, rows in tables.items():
            self.fail(f'{table} table, missing rows: {", ".join(rows)}')

    def assert_numbers_match(self, body, record):
        for anchor, passage, expected in self.passages(body, record):
            numbers = list(NUMBER.finditer(passage))
            self.assertEqual(len(numbers), len(expected), f'{anchor}: number of figures')
            for position, (match, values) in enumerate(zip(numbers, expected, strict=True), 1):
                if values is None:
                    continue
                number = match['decimal'] or CORNER_COUNTS[match['count']]
                number = number.replace('−', '-').lstrip('+')
                digits = len(number.partition('.')[2])
                for value in values if isinstance(values, tuple) else (values,):
                    if match['bound']:
                        # Use the next display step for a strict upper bound.
                        scale = 10 ** digits
                        value = (floor(value * scale) + 1) / scale
                    self.assertEqual(number, f'{value:.{digits}f}',
                                     f'{anchor}, figure {position}: {match[0]} differs from record')

    def test_hand_written_figures_match_record(self):
        record = read_io_measurements(ROOT)
        for path, padded, body in measurement_sections():
            with self.subTest(page=path, padded=padded):
                self.assert_numbers_match(body, record)

    def measurement_row_index(self, lines, table, label):
        matches = [index for name, index in measured_row_indices(lines)
                   if name == table and table_cells(lines[index])[0] == label]
        self.assertEqual(len(matches), 1, f'{table} table, row {label}: expected exactly one control row')
        return matches[0]

    def test_changed_measurement_row_labels_are_rejected(self):
        record = read_io_measurements(ROOT)
        controls = (
            ('driver', '`IO_BIDIR`, enabled', '`IO_BIDIR`, enabled and disabled'),
            ('clamp', '`IO_IN`', '`IO_IN` and `IO_OUT`'),
        )
        for path, padded, body in measurement_sections():
            for table, label, changed in controls:
                with self.subTest(page=path, padded=padded, table=table, label=changed):
                    lines = body.splitlines(keepends=True)
                    index = self.measurement_row_index(lines, table, label)
                    prefix, cell, rest = lines[index].split('|', 2)
                    lines[index] = '|'.join((prefix, cell.replace(label, changed, 1), rest))
                    diagnostic = rf'{table} table, unexpected row {re.escape(changed)}'
                    with self.assertRaisesRegex(AssertionError, diagnostic):
                        self.assert_numbers_match(''.join(lines), record)

    def test_duplicate_and_missing_measurement_rows_are_rejected(self):
        record = read_io_measurements(ROOT)
        controls = (
            (2, r'driver table, duplicate row `IO_OUT`'),
            (0, r'driver table, missing rows: `IO_OUT`'),
        )
        for path, padded, body in measurement_sections():
            for copies, diagnostic in controls:
                with self.subTest(page=path, padded=padded, diagnostic=diagnostic):
                    lines = body.splitlines(keepends=True)
                    index = self.measurement_row_index(lines, 'driver', '`IO_OUT`')
                    lines[index:index + 1] = [lines[index]] * copies
                    with self.assertRaisesRegex(AssertionError, diagnostic):
                        self.assert_numbers_match(''.join(lines), record)

    def test_reordered_measurement_rows_match_record(self):
        record = read_io_measurements(ROOT)
        for path in (README, LIMITS):
            with self.subTest(page=path):
                blocks = io_section(path).split('\n\n')
                reordered = 0
                for index, block in enumerate(blocks):
                    if block.startswith(('| Driver |', '| Cell | Pad voltage')):
                        header, separator, *rows = block.splitlines()
                        blocks[index] = '\n'.join((header, separator, *reversed(rows)))
                        reordered += 1
                self.assertEqual(reordered, 2)
                self.assert_numbers_match('\n\n'.join(blocks), record)

    def test_changed_table_headings_are_rejected(self):
        record = read_io_measurements(ROOT)
        body = io_section(README)
        delay = 'Rising / falling delay from A (ns)'
        edge = 'Rising / falling edge (ns)'
        controls = (
            (delay, 'Rising / falling delay from A (ps)', r'driver table, column 3\b'),
            ('Diode current below / above (nA)', 'Diode current below / above (µA)',
             r'clamp table, column 4\b'),
            (f'{delay} | {edge}', f'{edge} | {delay}', r'driver table, column 3\b'),
        )
        for original, changed, diagnostic in controls:
            with self.subTest(heading=changed):
                self.assertEqual(body.count(original), 1)
                with self.assertRaisesRegex(AssertionError, diagnostic):
                    self.assert_numbers_match(body.replace(original, changed), record)

    def test_moved_clamp_cell_separator_is_rejected(self):
        record = read_io_measurements(ROOT)
        original = '−0.0493 / +0.0524 | '
        changed = '−0.0493 / | +0.0524 '
        for path in (README, LIMITS):
            with self.subTest(page=path):
                body = io_section(path)
                self.assertEqual(body.count(original), 1)
                with self.assertRaisesRegex(AssertionError, r'clamp table, column 3\b.*IO_IN'):
                    self.assert_numbers_match(body.replace(original, changed), record)

    def test_changed_record_is_rejected(self):
        record = read_io_measurements(ROOT)
        record['corners']['tt']['drivers']['IO_OUT']['delay_rise_ns'] += 1
        with self.assertRaisesRegex(AssertionError,
                                    r'driver table, column 3\b.*IO_OUT.*, figure 1: .* differs from record'):
            self.assert_numbers_match(io_section(README), record)

    def test_changed_upper_bound_is_rejected(self):
        record = read_io_measurements(ROOT)
        body, replacements = re.subn(r'below \d+(?:\.\d+)? nA in these runs',
                                     'below 0 nA in these runs', io_section(LIMITS))
        self.assertEqual(replacements, 1)
        with self.assertRaisesRegex(AssertionError, 'below 0 differs from record'):
            self.assert_numbers_match(body, record)
