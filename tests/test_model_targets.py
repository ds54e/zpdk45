# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate the frozen normative targets and their admitted sources.

Only whitespace is normalized for text comparisons. Markdown emphasis and
escaped magnitude bars are retained. Parsed numbers keep their cell units;
no rounding, unit conversion, midpoint inference or tolerance expansion occurs.
This module reads repository data only and requires the Python standard library.
"""

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
TARGET_SHA256 = {
    'nmos': 'd48e664553431f7ff5b414bf10723d8a67c6c6323e55d092a206f2e9974fe94f',
    'pmos': '3743100a3f7c49c864eb8429163a5c486ed9326aefd66bd9d7849f4a9a9bf951',
}
MISMATCH_VALUES = {
    'n': {50: {'vt': 3.2, 'beta': 5.6}, 120: {'vt': 4.5, 'beta': 7.4},
          400: {'vt': 5.7, 'beta': 9.5}},
    'p': {50: {'vt': 3.2, 'beta': 5.3}, 120: {'vt': 3.4, 'beta': 6.3},
          400: {'vt': 3.9, 'beta': 6.0}},
}
SOURCE_REFERENCES = {
    'R'+str(1): 'itrs-2005-pids',
    'R'+str(2): 'itrs-2007-pids',
    'R'+str(7): 'arxiv-2405-17685',
    'R'+str(9): 'hu-msdic-ch6',
    'R'+str(10): 'hart-2020-cryo-mismatch',
    'R'+str(11): 'hart-2020-subthreshold-mismatch',
}
HEADERS = (
    'ID', 'Quantity', 'Value', 'Unit', 'Condition', 'Class',
    'Citation', 'Justification', 'Fit tolerance',
)
ENTRY_KEYS = {
    'id', 'quantity', 'value', 'unit', 'condition', 'class',
    'source_ids', 'tolerance', 'stage',
}
KINDS = {'abs', 'rel', 'asym', 'factor', 'decade', 'order',
         'bound', 'input', 'derived'}
NUMBER = r'[+−-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
UNSIGNED = r'(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
SUPERSCRIPTS = '⁰¹²³⁴⁵⁶⁷⁸⁹⁻'
SUPER_TRANSLATION = str.maketrans(SUPERSCRIPTS, '0123456789-')


def normalize(text):
    if not isinstance(text, str):
        raise AssertionError('Expected a text cell')
    return ' '.join(text.split())


def number(text):
    result = float(text.replace('−', '-'))
    if not math.isfinite(result):
        raise AssertionError('Non-finite number')
    return result


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AssertionError('Duplicate JSON key: ' + key)
        result[key] = value
    return result


def reject_constant(text):
    raise AssertionError('Non-standard JSON number: ' + text)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'),
                      object_pairs_hook=unique_object,
                      parse_constant=reject_constant)


def split_table_line(line):
    line = line.strip()
    if not line.startswith('|') or not line.endswith('|'):
        raise AssertionError('Expected a complete table line')
    # Escaped magnitude bars belong to the cell, not to the table syntax.
    return [normalize(cell) for cell in re.split(r'(?<!\\)\|', line[1:-1])]


def value_fields(cell):
    """Parse cell syntax, not an ID-indexed list of expected target values."""
    text = normalize(cell).replace('**', '')
    result = {}
    ceiling = re.fullmatch(r'(.*); ceiling (' + NUMBER + r')', text)
    if ceiling:
        text = ceiling.group(1)
        result['ceiling'] = number(ceiling.group(2))

    match = re.fullmatch(r'(' + NUMBER + r')', text)
    if match:
        result['centre'] = number(match.group(1))
        return result

    match = re.fullmatch(r'(' + NUMBER + r') \(range (' + NUMBER
                         + r')[–…](' + NUMBER + r')\)', text)
    if match:
        centre, endpoint_a, endpoint_b = map(number, match.groups())
        result.update(centre=centre, min=min(endpoint_a, endpoint_b),
                      max=max(endpoint_a, endpoint_b))
        return result

    match = re.fullmatch(r'(' + NUMBER + r')[–…](' + NUMBER
                         + r')(?: \(centre ≈ (' + NUMBER + r')\))?', text)
    if match:
        endpoint_a, endpoint_b = map(number, match.groups()[:2])
        result.update(min=min(endpoint_a, endpoint_b),
                      max=max(endpoint_a, endpoint_b))
        if match.group(3) is not None:
            result['centre'] = number(match.group(3))
        return result

    match = re.fullmatch(r'≤ (' + NUMBER + r')', text)
    if match:
        result.update(operator='≤', max=number(match.group(1)))
        return result

    match = re.fullmatch(r'≥ (.+?) − (' + UNSIGNED + r') (\S+)', text)
    if match:
        result.update(operator='≥', reference=match.group(1),
                      offset=-number(match.group(2)),
                      offset_unit=match.group(3))
        return result

    match = re.fullmatch(r'(' + NUMBER + r') \(Ω = (' + NUMBER
                         + r') (V⁻¹)\)', text)
    if match:
        result.update(centre=number(match.group(1)),
                      omega=number(match.group(2)), omega_unit=match.group(3))
        return result
    raise AssertionError('Unrecognized value cell: ' + cell)


def tolerance_fields(cell):
    text = normalize(cell)
    extra = {}
    delimiter = '. Fit velocity ceiling: '
    if delimiter in text:
        text, velocity = text.split(delimiter, 1)
        velocity_pattern = (
            r'thermal injection velocity \[(R\d+)\] §(\d+\.\d+), ('
            + UNSIGNED + r')×10([' + SUPERSCRIPTS + r']+) cm/s \(electrons\), ('
            + UNSIGNED + r')×10([' + SUPERSCRIPTS
            + r']+) cm/s \(holes\); the fit reports the implied effective velocity'
        )
        match = re.fullmatch(velocity_pattern, velocity)
        if not match:
            raise AssertionError('Unrecognized velocity ceiling: ' + velocity)
        ref, section, electrons, e_power, holes, h_power = match.groups()
        extra['velocity_ceiling'] = {
            'electrons': number(electrons) * 10 ** int(e_power.translate(SUPER_TRANSLATION)),
            'holes': number(holes) * 10 ** int(h_power.translate(SUPER_TRANSLATION)),
            'unit': 'cm/s',
            'source_reference': ref,
            'section': section,
            'report_implied_effective_velocity': True,
        }

    for suffix, key in (
            ('; sign mandatory', 'sign_mandatory'),
            ('; must not exceed the ceiling', 'ceiling_mandatory'),
            ('; ≤ ceiling', 'ceiling_mandatory'),
            (' (input)', 'input')):
        if text.endswith(suffix):
            text = text[:-len(suffix)]
            extra[key] = True
    if text.endswith(' (simulated C–V)'):
        text = text[:-len(' (simulated C–V)')]

    match = re.fullmatch(r'S_fb ×/÷ (' + UNSIGNED + r'); Ω ± ('
                         + UNSIGNED + r') %', text)
    if match:
        return dict(extra, kind='factor', components={
            'S_fb': {'kind': 'factor', 'factor': number(match.group(1))},
            'Ω': {'kind': 'rel', 'amount': number(match.group(2)), 'unit': '%'},
        })

    if text == 'Input (exact)':
        return dict(extra, kind='input', exact=True)
    if text == 'Derived (exact)':
        return dict(extra, kind='derived', exact=True)
    if text == 'Upper bound':
        return dict(extra, kind='bound', operator='≤')
    if text == 'Order check (inside range)':
        return dict(extra, kind='order')

    match = re.fullmatch(r'as ([NP]-[SLMP]-\d{2})', text)
    if match:
        return dict(extra, kind='derived', reference=match.group(1))

    match = re.fullmatch(r'−(' + UNSIGNED + r') % / \+(' + UNSIGNED
                         + r') %(?: \(B\d+\))?', text)
    if match:
        return dict(extra, kind='asym', minus=number(match.group(1)),
                    plus=number(match.group(2)), unit='%')

    match = re.fullmatch(r'×/÷ (' + UNSIGNED + r')', text)
    if match:
        return dict(extra, kind='factor', factor=number(match.group(1)))

    match = re.fullmatch(r'± (' + UNSIGNED + r')(?: (\S+))?', text)
    if match:
        unit = match.group(2)
        kind = {'%': 'rel', 'dec': 'decade'}.get(unit, 'abs')
        result = dict(extra, kind=kind, amount=number(match.group(1)))
        if unit is not None:
            result['unit'] = unit
        return result
    raise AssertionError('Unrecognized tolerance cell: ' + cell)


def admitted_citations(cell):
    # Only admitted records explicitly named in this citation cell. Neither
    # candidate references nor an "As <row>" shorthand invent a source ID.
    return {SOURCE_REFERENCES[reference]
            for reference in re.findall(r'\[(R\d+[a-z]?)\]', cell)
            if reference in SOURCE_REFERENCES}


def scope_ids():
    identifiers = {'G-{:02d}'.format(i) for i in range(1, 5)}
    for polarity in ('N', 'P'):
        for group, count in (('S', 9), ('L', 12), ('P', 5)):
            identifiers.update('{}-{}-{:02d}'.format(polarity, group, i)
                               for i in range(1, count + 1))
        identifiers.update(f'{polarity}-M-{i:02d}' for i in range(3, 9))
    return identifiers



class ModelTargetTests(unittest.TestCase):
    def validate(self, files):
        all_ids = set()
        for name, polarity in (("nmos", "N"), ("pmos", "P")):
            rows = files[name]
            self.assertEqual(len(rows), 36)
            ids = {r['id'] for r in rows}
            self.assertEqual(len(ids), len(rows))
            self.assertEqual(ids, {i for i in scope_ids() if i.startswith(('G-', polarity+'-'))})
            all_ids.update(ids)
            for row in rows:
                self.assertEqual(set(row), ENTRY_KEYS)
                self.assertEqual(row['stage'], 'B4' if '-M-' in row['id'] else 'B2')
                self.assertEqual({k:v for k,v in row['value'].items() if k != 'text'}, value_fields(row['value']['text']))
                self.assertEqual({k:v for k,v in row['tolerance'].items() if k != 'text'}, tolerance_fields(row['tolerance']['text']))
                self.assertIn(row['tolerance']['kind'], KINDS)
                for source in row['source_ids']:
                    self.assertIn(source, SOURCE_REFERENCES.values())
                    record = read_json(ROOT/'sources'/(source+'.json'))
                    self.assertEqual(record['status'], 'ADMITTED')
                if row['tolerance'].get('reference'):
                    self.assertIn(row['tolerance']['reference'], ids)
        self.assertEqual(all_ids, scope_ids())
        for identifier in ('G-01','G-02','G-03','G-04'):
            self.assertEqual(next(r for r in files['nmos'] if r['id']==identifier),
                             next(r for r in files['pmos'] if r['id']==identifier))

    def inputs(self):
        return {name:read_json(ROOT/'models/targets'/(name+'.json')) for name in ('nmos','pmos')}

    def test_all_targets_and_sources(self):
        self.validate(self.inputs())

    def assert_project_value_reasons(self, readme, expected_ids):
        row_id = r'(?:G|[NP]-[A-Z])-\d+'
        self.assertEqual(
            set(re.findall(rf'\b{row_id}\b', readme)), expected_ids,
            'project value IDs named in the README',
        )
        reasons = re.findall(
            rf'^\|[ \t]*({row_id})[ \t]*\|[ \t]*[^\s|][^|\n]*\|$', readme, re.M,
        )
        self.assertCountEqual(
            reasons, expected_ids,
            'each project value must have one nonempty reason cell',
        )

    def test_project_value_reasons_cover_exactly_the_unqualified_class(self):
        expected_ids = {
            row['id'] for rows in self.inputs().values() for row in rows
            if row['class'] == 'PROJECT_VALUE'
        }
        readme = (ROOT/'models/targets/README.md').read_text(encoding='utf-8')
        _, heading, reasons = readme.partition('## Reasons for project values\n')
        self.assertTrue(heading)
        self.assert_project_value_reasons(reasons, expected_ids)

    def test_project_value_reason_negative_controls(self):
        first = '| N-S-01 | A recorded reason. |\n'
        second = '| P-L-08 | no reason recorded |\n'
        expected_ids = {'N-S-01', 'P-L-08'}
        self.assert_project_value_reasons(first + second, expected_ids)
        for change, text in (
            ('missing row', first),
            ('foreign ID in prose', first + second + 'See G-01.'),
            ('empty reason', first + '| P-L-08 |   |\n'),
            ('duplicate reason', first + second + second),
        ):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.assert_project_value_reasons(text, expected_ids)

    SOURCE_COUNTS = (r'Of the (\d+) standard-threshold target rows, (\d+) list a source and '
                     r'(\d+) list no source')

    def assert_readme_source_counts(self, readme, rows):
        text = ' '.join(readme.replace('\n> ', '\n').split())
        uncited = [row for row in rows if not row['source_ids']]
        project = sum(row['class'] == 'PROJECT_VALUE' for row in uncited)
        counts = (len(rows), len(rows) - len(uncited), len(uncited))
        claims = re.findall(self.SOURCE_COUNTS, text)
        self.assertEqual(claims, [tuple(map(str, counts))])
        claims = re.findall(r'Of the (\d+) rows without a source, (\d+) are project values', text)
        self.assertEqual(claims, [(str(len(uncited)), str(project))], 'uncited project-value count')

    def assert_readme_classification_counts(self, readme, rows):
        text = ' '.join(readme.replace('\n> ', '\n').split())
        project_class_count = sum(row['class'].startswith('PROJECT_VALUE') for row in rows)
        claims = re.findall(
            r'Of the (\d+) standard-threshold target rows, (\d+) have a roadmap, textbook, preprint or '
            r'peer-reviewed paper classification\. The other (\d+) are project values',
            text,
        )
        self.assertEqual(
            claims, [(str(len(rows)), str(len(rows) - project_class_count), str(project_class_count))],
            'target classification counts',
        )

    def test_readmes_count_target_rows_where_the_counts_are_documented(self):
        rows = [row for path in (ROOT/'models/targets').glob('*.json') for row in read_json(path)]
        targets = ROOT/'models/targets/README.md'
        target_readme = targets.read_text()
        self.assert_readme_source_counts(target_readme, rows)
        hvt_counts = []
        for polarity in ('nmos', 'pmos'):
            document = read_json(targets.parent/'hvt'/f'{polarity}.json')
            counts = tuple(len(document[section]) for section in ('nominal', 'paired', 'deferred'))
            hvt_counts.append(counts)
            self.assertRegex(target_readme, rf'hvt/{polarity}\.json\) \| {counts[0]} \| {counts[1]} \| {counts[2]} \|')
        nominal, paired, deferred = map(sum, zip(*hvt_counts))
        self.assertIn(f'| Total | {nominal} | {paired} | {deferred} |', target_readme)
        for directory, link in ((ROOT, 'models/targets/README.md'),
                                (ROOT/'docs/guide', '../../models/targets/README.md')):
            with self.subTest(directory=directory.relative_to(ROOT)):
                readme = (directory/'README.md').read_text()
                self.assert_readme_classification_counts(readme, rows)
                text = ' '.join(readme.replace('\n> ', '\n').split())
                self.assertNotRegex(text, self.SOURCE_COUNTS)
                self.assertIn(f'{nominal} nominal project target rows, {paired} paired comparison rows '
                              f'and {deferred} deferred rows.', text)
                self.assertIn(f']({link})', readme)
                self.assertEqual((directory/link).resolve(), targets)

    def test_readme_count_check_detects_project_values_overcount(self):
        rows = [
            {'source_ids': ['example'], 'class': 'PROJECT_VALUE'},
            {'source_ids': [], 'class': 'PROJECT_VALUE'},
            {'source_ids': [], 'class': 'ROADMAP (derived)'},
        ]
        readme = ('Of the 3 standard-threshold target rows, 1 list a source and 2 list no source. '
                  'Of the 2 rows without a source, 2 are project values.')
        with self.assertRaisesRegex(AssertionError, 'uncited project-value count'):
            self.assert_readme_source_counts(readme, rows)

    def test_readme_count_check_includes_qualified_project_value_classes(self):
        rows = [
            {'source_ids': ['example'], 'class': 'PROJECT_VALUE (roadmap ceiling)'},
            {'source_ids': [], 'class': 'PROJECT_VALUE'},
            {'source_ids': [], 'class': 'PREPRINT (qualitative)'},
        ]
        readme = ('Of the 3 standard-threshold target rows, 2 have a roadmap, textbook, preprint or '
                  'peer-reviewed paper classification. The other 1 are project values.')
        with self.assertRaisesRegex(AssertionError, 'target classification counts'):
            self.assert_readme_classification_counts(readme, rows)

    def test_frozen_target_file_hashes(self):
        for name, digest in TARGET_SHA256.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT/'models/targets'/(name+'.json')).read_bytes()).hexdigest(), digest)

    def test_numeric_stage_source_and_missing_row_controls(self):
        for change in ('number','stage','source','missing','duplicate'):
            files=self.inputs()
            if change=='number': files['nmos'][0]['value']['centre'] += .1
            if change=='stage': files['nmos'][0]['stage']='B4'
            if change=='source': files['nmos'][0]['source_ids']=['unadmitted']
            if change=='missing': files['nmos'].pop()
            if change=='duplicate': files['nmos'][-1]=files['nmos'][0]
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.validate(files)

    def test_mismatch_values_match_admitted_source(self):
        from models.mc.targets import load
        values=load(ROOT)
        self.assertEqual(values, MISMATCH_VALUES)
