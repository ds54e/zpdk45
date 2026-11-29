# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check SPDX coverage without Git or a REUSE installation."""
from collections import defaultdict
from io import StringIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import tokenize
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
LOCAL_DIRS = {'build', 'logs', 'reviews'}
LICENCE_TEXTS = {'LICENSE', 'LICENSES'}
COPYRIGHT_TAG = 'SPDX-FileCopyrightText'
LICENCE_TAG = 'SPDX-License-Identifier'
IGNORE_START = 'REUSE-Ignore' + 'Start'
IGNORE_END = 'REUSE-Ignore' + 'End'
PROJECT = '2026 The ZPDK45 contributors'
APACHE = 'Apache-2.0'
FREEPDK45 = (
    'Copyright 2007 - W. Rhett Davis, Paul Franzon, Michael Bucher, and Sunil '
    'Basavarajaiah, North Carolina State University',
    'Copyright 2008 - W. Rhett Davis, Michael Bucher, and Sunil Basavarajaiah, '
    'North Carolina State University; James Stine and Ivan Castellanos, '
    'Oklahoma State University',
    'Copyright 2011 - W. Rhett Davis and Harun Demircioglu, North Carolina State University',
)
NGSPICE = (
    'Copyright 1985-1994, Regents of the University of California.',
    'Copyright 2001-2024, The ngspice team.',
)
OPENRAM = (
    'Copyright (c) 2019, Regents of the University of California and The Board of Regents '
    'for the Oklahoma Agricultural and Mechanical College (acting for and on behalf of '
    'Oklahoma State University)',
)
# The source records and NOTICE identify the text and its copyright holders.
THIRD_PARTY = {
    'sources/ngspice-44.2-bsim4-oxide.json': (
        'ECL-2.0', ('Copyright (c) 2020 University of California',)),
    'NOTICE': ('BSD-3-Clause', FREEPDK45 + OPENRAM + NGSPICE),
    **{f'models/fit/log/shipped/{name}.json': ('BSD-3-Clause', NGSPICE)
       for name in ('n-S2', 'p-S2', 'starts')},
}
HASH_SUFFIXES = {'.py', '.sh', '.tcl', '.rb', '.sdc', '.toml', '.yaml'}
HASH_NAMES = {'Containerfile', 'Makefile', '.gitattributes', '.gitignore'}
BLOCK_COMMENTS = {'.md': ('<!--', '-->'), '.lib': ('/*', '*/')}
HEADER_LINES = 5


def source_files(root):
    paths = set()
    for directory, folders, files in os.walk(root):
        parent = Path(directory)
        ignored = LOCAL_DIRS | LICENCE_TEXTS if parent == root else set()
        if parent == root:
            folders[:] = [name for name in folders if not name.startswith('.')]
            files = [name for name in files if name != '.git']
        links = [name for name in folders if (parent/name).is_symlink()]
        folders[:] = [name for name in folders
                      if name not in ignored and name != '__pycache__' and name not in links]
        paths.update((parent/name).relative_to(root) for name in files + links
                     if name not in ignored and not name.endswith('.pyc'))
    return paths


def comment_delimiters(path):
    if path.suffix in BLOCK_COMMENTS:
        return BLOCK_COMMENTS[path.suffix]
    if path.suffix == '.cdl':
        return '*', ''
    if path.suffix == '.v':
        return '//', ''
    if path.suffix in HASH_SUFFIXES or path.name in HASH_NAMES:
        return '#', ''
    return '', ''


def header_comments(lines, opening, closing):
    if closing:
        header = '\n'.join(lines)
        pattern = re.escape(opening) + r'(.*?)' + re.escape(closing)
        for comment in re.finditer(pattern, header, re.DOTALL):
            start = header.count('\n', 0, comment.start(1)) + 1
            yield from enumerate(comment[1].split('\n'), start)
    elif opening:
        for number, line in enumerate(map(str.lstrip, lines), 1):
            if line.startswith(opening):
                yield number, line.removeprefix(opening)


def python_header_comments(path, source):
    try:
        for token in tokenize.generate_tokens(source.readline):
            number, column = token.start
            if (number <= HEADER_LINES and token.type == tokenize.COMMENT
                    and not token.line[:column].strip()):
                yield number, token.string.removeprefix('#')
    except (tokenize.TokenError, SyntaxError) as error:
        raise ValueError(f'{path}: cannot tokenize Python source: {error}') from error


def visible_lines(path, lines, opening, closing):
    ignoring = False
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if opening and text.startswith(opening) and text.endswith(closing):
            marker = text.removeprefix(opening).removesuffix(closing).strip()
            if marker in (IGNORE_START, IGNORE_END):
                if ignoring == (marker == IGNORE_START):
                    raise ValueError(f'{path}:{number}: unexpected {marker}')
                ignoring = marker == IGNORE_START
                yield ''
                continue
        yield '' if ignoring else line
    if ignoring:
        raise ValueError(f'{path}: missing {IGNORE_END}')


def file_statements(path, contents):
    opening, closing = comment_delimiters(path)
    if path.suffix == '.py':
        source = StringIO(contents, newline=None)
        lines = list(visible_lines(path, source, opening, closing))
        source.seek(0)
        comments = ((number, line) for number, line in python_header_comments(path, source)
                    if lines[number - 1])
    else:
        lines = list(visible_lines(path, contents.splitlines(), opening, closing))
        comments = header_comments(lines[:HEADER_LINES], opening, closing)
    tags = (COPYRIGHT_TAG, LICENCE_TAG)
    statements = defaultdict(list)
    header_tags = defaultdict(set)
    for number, line in comments:
        key, separator, value = line.strip().partition(':')
        if separator and key in tags:
            statements[key].append(value.strip())
            header_tags[number].add(key)
    for number, line in enumerate(lines, 1):
        for tag in tags:
            allowed = 1 if tag in header_tags.get(number, ()) else 0
            if line.count(tag + ':') > allowed:
                raise ValueError(f'{path}:{number}: {tag} outside the SPDX header or ignore markers')
    return tuple(statements[COPYRIGHT_TAG]), tuple(statements[LICENCE_TAG])


def as_tuple(value):
    return (value,) if isinstance(value, str) else tuple(value)


def annotations(root, files):
    document = tomllib.loads((root/'REUSE.toml').read_text(encoding='utf-8'))
    if type(document.get('version')) is not int or document['version'] != 1:
        raise ValueError('REUSE.toml must have version = 1')
    matches = defaultdict(list)
    for entry in document['annotations']:
        if entry.get('precedence') != 'override':
            raise ValueError('Annotation must have precedence = "override"')
        copyright_lines = as_tuple(entry[COPYRIGHT_TAG])
        expression = entry[LICENCE_TAG]
        found = set()
        for pattern in as_tuple(entry['path']):
            path = PurePosixPath(pattern)
            if not path.parts or path.is_absolute() or '..' in path.parts:
                raise ValueError(f'Invalid annotation pattern: {pattern}')
            selected = {match.relative_to(root) for match in root.glob(pattern)} & files
            if not selected:
                raise ValueError(f'Unmatched annotation pattern: {pattern}')
            found.update(selected)
        if not found:
            raise ValueError('Annotation has no paths')
        for path in found:
            matches[path].append((copyright_lines, (expression,)))
    return matches


def validate(root):
    files = source_files(root)
    covered = annotations(root, files)
    for path in sorted(files):
        statements = covered[path]
        source = root/path
        if not source.is_symlink():
            if path.suffix == '.py':
                try:
                    with tokenize.open(source) as stream:
                        contents = stream.read()
                except (SyntaxError, UnicodeError, LookupError) as error:
                    raise ValueError(f'{path}: cannot decode Python source: {error}') from error
            else:
                contents = source.read_text(encoding='utf-8', errors='replace')
            header = file_statements(path, contents)
            if any(header):
                statements.append(header)
        if len(statements) != 1:
            raise ValueError(f'{path}: expected exactly one SPDX statement')
        holders, expressions = statements[0]
        if any('@' in statement for statement in (*holders, *expressions)):
            raise ValueError(f'{path}: email address in SPDX statement')

        third_party = THIRD_PARTY.get(path.as_posix())
        identifiers = (APACHE, third_party[0]) if third_party else (APACHE,)
        expected_holders = (PROJECT, *third_party[1]) if third_party else (PROJECT,)
        if holders != expected_holders:
            raise ValueError(f'{path}: incorrect SPDX copyright holders')
        if expressions != (' AND '.join(identifiers),):
            raise ValueError(f'{path}: incorrect SPDX licence expression')
        for identifier in identifiers:
            if not (root/'LICENSES'/f'{identifier}.txt').is_file():
                raise ValueError(f'{path}: missing licence text for {identifier}')


def fixture_annotation(paths, holders=PROJECT, licence=APACHE):
    return (f'\n[[annotations]]\npath = {json.dumps(paths)}\n'
            'precedence = "override"\n'
            f'{COPYRIGHT_TAG} = {json.dumps(holders)}\n'
            f'{LICENCE_TAG} = {json.dumps(licence)}\n')


class LicenceHeaderTests(unittest.TestCase):
    def test_repository_coverage(self):
        validate(ROOT)

    def test_status_renderer_uses_tracked_header(self):
        from checks.run_all import render

        path = ROOT/'docs/status.md'
        rendered = render([], 0, 1)
        self.assertEqual(file_statements(path, rendered), ((PROJECT,), (APACHE,)))
        self.assertEqual(rendered.splitlines()[:5], path.read_text().splitlines()[:5])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root/'LICENSES').mkdir()
        (self.root/'LICENSE').write_text('Licence text\n')
        (self.root/'LICENSES'/f'{APACHE}.txt').write_text('Licence text\n')
        self.source = self.root/'source.py'
        self.header = f'# {COPYRIGHT_TAG}: {PROJECT}\n# {LICENCE_TAG}: {APACHE}\n'
        self.source.write_text('#!/usr/bin/env python3\n' + self.header + 'print(1)\n')
        self.reuse = self.root/'REUSE.toml'
        self.document = self.header + 'version = 1\n'
        self.annotated = self.root/'data.json'
        self.annotated.write_text('{}\n')
        self.reuse.write_text(self.document + fixture_annotation('*.json'))

    def test_valid_header_and_annotation(self):
        validate(self.root)

    def test_python_multiline_spdx_examples_inside_ignore_markers(self):
        self.source.write_text(self.header + f'# {IGNORE_START}\nsample = """\n'
                               + self.header + f'"""\n# {IGNORE_END}\n')
        validate(self.root)

    def test_python_strings_cannot_supply_header(self):
        for opening, number in (('"""\n', 2),
                                ('#!/usr/bin/env python3\n\nsample = """\n', 4)):
            with self.subTest(opening=opening):
                self.source.write_text(opening + self.header + '"""\nprint(1)\n')
                message = rf'source\.py:{number}: {COPYRIGHT_TAG} outside the SPDX header'
                with self.assertRaisesRegex(ValueError, message):
                    validate(self.root)

    def test_python_tokenizer_errors_are_rejected(self):
        unterminated = 'sample = """\n'
        for code in (unterminated, '\n'*5 + unterminated,
                     'if True:\n    pass\n  pass\n', '# comment with a NUL\x00\n',
                     '\n'*5 + 'x = (\n'):
            with self.subTest(code=code):
                self.source.write_text(self.header + code)
                with self.assertRaisesRegex(ValueError, r'source\.py: cannot tokenize Python source'):
                    validate(self.root)

    def test_python_source_encodings_are_supported(self):
        latin1_header = '# coding: latin-1\n' + self.header.replace('# ', '#\xa0', 1)
        for header, encoding in ((self.header, 'utf-8-sig'), (latin1_header, 'latin-1')):
            with self.subTest(encoding=encoding):
                self.source.write_text(header + 'sample = "café"\n', encoding=encoding)
                validate(self.root)

    def test_python_invalid_source_encodings_are_rejected(self):
        for prefix, code in ((b'# coding: unknown-encoding\n', b'print(1)\n'),
                             (b'# coding: ascii\n', b'sample = "\xc3\xa9"\n'),
                             (b'', b'sample = "\xff"\n')):
            with self.subTest(prefix=prefix, code=code):
                self.source.write_bytes(prefix + self.header.encode('ascii') + code)
                with self.assertRaisesRegex(ValueError, r'source\.py: cannot decode Python source'):
                    validate(self.root)

    def test_yaml_requires_a_commented_spdx_header(self):
        config = self.root/'librelane.yaml'
        config.write_text(self.header + 'DESIGN_NAME: my_core\n')
        validate(self.root)

        config.write_text('DESIGN_NAME: my_core\n')
        with self.assertRaisesRegex(ValueError, r'librelane\.yaml: expected exactly one SPDX statement'):
            validate(self.root)

        config.write_text(f'DESIGN_NAME: "{LICENCE_TAG}: {APACHE}"\n')
        with self.assertRaisesRegex(ValueError, r'librelane\.yaml:1: .*outside the SPDX header'):
            validate(self.root)

    def test_only_top_level_hidden_directories_are_exempt(self):
        local = self.root/'.local-tool'
        local.mkdir()
        (local/'cache.py').write_text('No licence needed for local tool files.\n')
        validate(self.root)
        docs = self.root/'docs'/'.nested'
        docs.mkdir(parents=True)
        (docs/'page.md').write_text('A repository file needs a licence.\n')
        with self.assertRaisesRegex(ValueError, r'docs/\.nested/page\.md'):
            validate(self.root)

    def test_missing_partial_or_late_header_is_rejected(self):
        for text, message in (('print(1)\n', 'exactly one SPDX statement'),
                              (self.header.splitlines()[0] + '\n', 'incorrect SPDX licence'),
                              ('\n'*5 + self.header, 'outside the SPDX header'),
                              ('print(1) ' + self.header, 'outside the SPDX header'),
                              (self.header.replace('# ', ''), 'outside the SPDX header')):
            with self.subTest(text=text):
                self.source.write_text(text)
                with self.assertRaisesRegex(ValueError, message):
                    validate(self.root)

    def test_spdx_literals_require_ignore_markers(self):
        literal = f'text = "{LICENCE_TAG}: {APACHE}"\n'
        ignored = f'# {IGNORE_START}\n{literal}# {IGNORE_END}\n'
        self.source.write_text(self.header + ignored)
        validate(self.root)

        for contents, number in ((self.header + literal, 3),
                                 (self.header + ignored + literal, 6)):
            with self.subTest(line=number):
                self.source.write_text(contents)
                with self.assertRaisesRegex(ValueError, f'source.py:{number}: .*outside the SPDX header'):
                    validate(self.root)

        self.source.write_text(self.header + f'# {IGNORE_START}\n' + literal)
        with self.assertRaisesRegex(ValueError, f'missing {IGNORE_END}'):
            validate(self.root)

        self.source.write_text(self.header)
        self.annotated.write_text(json.dumps({'example': f'{LICENCE_TAG}: {APACHE}'}))
        with self.assertRaisesRegex(ValueError, r'data\.json:1: .*outside the SPDX header'):
            validate(self.root)

    def test_uncovered_file_is_rejected(self):
        (self.root/'unexpected.bin').write_bytes(b'\x00')
        with self.assertRaisesRegex(ValueError, 'unexpected.bin: expected exactly one'):
            validate(self.root)

    def test_overlapping_statements_are_rejected(self):
        for path in ('data.json', 'source.py'):
            with self.subTest(path=path):
                self.reuse.write_text(self.document + fixture_annotation('*.json')
                                      + fixture_annotation(path))
                with self.assertRaisesRegex(ValueError, f'{re.escape(path)}: expected exactly one'):
                    validate(self.root)

    def test_unmatched_annotation_is_rejected(self):
        self.reuse.write_text(self.document + fixture_annotation('*.json')
                              + fixture_annotation(['source.py', 'absent.json']))
        with self.assertRaisesRegex(ValueError, 'Unmatched annotation pattern: absent.json'):
            validate(self.root)

    def test_licence_text_is_exempt_from_annotations(self):
        self.reuse.write_text(self.document + fixture_annotation('*.json')
                              + fixture_annotation('LICENSE'))
        with self.assertRaisesRegex(ValueError, 'Unmatched annotation pattern: LICENSE'):
            validate(self.root)

    def test_annotation_requires_override_precedence(self):
        annotation = fixture_annotation('*.json')
        for replacement in ('', 'precedence = "aggregate"\n'):
            with self.subTest(replacement=replacement):
                self.reuse.write_text(self.document + annotation.replace(
                    'precedence = "override"\n', replacement))
                with self.assertRaisesRegex(ValueError, 'Annotation must have precedence = "override"'):
                    validate(self.root)

    def test_missing_licence_text_is_rejected(self):
        (self.root/'LICENSES'/f'{APACHE}.txt').unlink()
        with self.assertRaisesRegex(ValueError, 'missing licence text for Apache-2.0'):
            validate(self.root)

    def test_changed_holder_personal_name_and_email_are_rejected(self):
        email = 'example' + '@' + 'example' + '.org'
        for holder, message in (('2025 The ZPDK45 contributors', 'incorrect SPDX copyright'),
                                ('2026 Example Person', 'incorrect SPDX copyright'),
                                (f'{PROJECT} <{email}>', 'email address in SPDX statement')):
            with self.subTest(holder=holder):
                self.reuse.write_text(self.document + fixture_annotation('*.json'))
                self.source.write_text(self.header.replace(PROJECT, holder))
                with self.assertRaisesRegex(ValueError, message):
                    validate(self.root)
                self.source.write_text(self.header)
                self.reuse.write_text(self.document + fixture_annotation('*.json', holder))
                with self.assertRaisesRegex(ValueError, message):
                    validate(self.root)

    def test_third_party_text_requires_both_licences_and_holders(self):
        path = 'sources/ngspice-44.2-bsim4-oxide.json'
        (self.root/path).parent.mkdir()
        (self.root/path).write_text('{}\n')
        licence, holders = THIRD_PARTY[path]
        licence_file = self.root/'LICENSES'/f'{licence}.txt'
        licence_file.write_text('Third-party licence text\n')
        prefix = self.document + fixture_annotation('*.json')
        self.reuse.write_text(prefix + fixture_annotation(path, (PROJECT, *holders),
                                                          f'{APACHE} AND {licence}'))
        validate(self.root)
        licence_file.unlink()
        with self.assertRaisesRegex(ValueError, 'missing licence text for ECL-2.0'):
            validate(self.root)
        self.reuse.write_text(prefix + fixture_annotation(path, (PROJECT, *holders), APACHE))
        with self.assertRaisesRegex(ValueError, 'incorrect SPDX licence expression'):
            validate(self.root)
        self.reuse.write_text(prefix + fixture_annotation(path, PROJECT, f'{APACHE} AND {licence}'))
        with self.assertRaisesRegex(ValueError, 'incorrect SPDX copyright holders'):
            validate(self.root)
