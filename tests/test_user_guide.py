# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check relative links and public vocabulary in the guide."""
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from docs.guide.generate_reference import user_pages
from docs.guide.links import FENCE, relative_links, unavailable_links
from generators.klayout.release import Projection
from sources import fetch_sources
from tests.text_privacy import DNS_LABEL, HOST_CONTEXT, INTERNAL_HOST, IPV4_ADDRESS, ipv6_addresses

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT/'docs/guide'
RELEASE_NOTES = ROOT/'docs/release-notes.md'
HTML_ANCHOR = re.compile(
    r'<(?:[a-z][\w-]*\b[^<>]*?\s+id|a\b[^<>]*?\s+name)\s*=\s*'
    r'(?:"([^"]+)"|\'([^\']+)\'|([^\s"\'=<>\x60]+))', re.I
)
PUBLIC_ORIGIN_HOSTS = {
    # Public addresses already cited in NOTICE, LICENSE or sources/*.json.
    'api.crossref.org', 'arxiv.org', 'codeload.github.com', 'creativecommons.org',
    'docker.io', 'doi.org', 'eda.ncsu.edu', 'files.pythonhosted.org', 'github.com',
    'hub.docker.com', 'lowpower.sakura.ne.jp', 'ngspice.sourceforge.io',
    'numpy.org', 'opensource.org', 'pypi.org', 'raw.githubusercontent.com',
    'scipy.org', 'sourceforge.net', 'www.apache.org', 'www.chu.berkeley.edu',
    'www.klayout.org', 'www.semiconductors.org',
}

# Workflow terms are detected in their process sense. A round corner, a stop
# command and ordinary descriptions of check results are valid user text.
VOCABULARY = {
    'task identifiers': r'\btask\s+(?:no\.\s*|number\s+)?#?\s*\d+\b|\b(?:dev[/])?tasks/\d{3}\b',
    'numbered rounds': r'\bround\s+(?:#?\d+\b(?!\.\d)|one\b|two\b|three\b)',
    'stop instructions': r'\bstop\s+and\s+(?:report|escalate)\b|\bstop\s+condition\b',
    'task outcome heading': (
        r'^\s*(?:#{1,6}\s+Result\s*#*\s*$|'
        r'(?:#{1,6}\s+|[-*]\s+)?(?:\*\*|__)?Result(?:\*\*|__)?\s*:)'
    ),
    'issue and pull request identifiers': r'\b(?:issue|pr|pull request)\s*[-#]?\s*\d+\b|/(?:issues|pull)/\d+\b',
    'decision records': r'\badr[- ]?\d+\b|\bdecision(?: record)?\s+[a-z]?\d+\b|\bdocs/decisions\.md\b',
    'local paths': (
        r'(?<![\w/])/(?:home|users|root|tmp|var/tmp|mnt|private)/'
        r'|\b[a-z]:\\(?:users|documents and settings)\\|(?<![\w/])~/'
    ),
    'IPv4 addresses': IPV4_ADDRESS,
    'email addresses': rf"[a-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@(?:{DNS_LABEL}\.)+[a-z]{{2,}}\b",
    'host names': (
        rf'\blocalhost\b(?![.-][\w-])|{INTERNAL_HOST}'
        rf'|{HOST_CONTEXT}(?P<host>[\w.-]+)'
    ),
}
PATTERNS = {name: re.compile(rule, re.M | re.I) for name, rule in VOCABULARY.items()}


def public_vocabulary(text):
    findings = [f'{name}: {match[0]}' for name, pattern in PATTERNS.items()
                for match in pattern.finditer(text)
                if (match.groupdict().get('host') or '').lower().rstrip('.') not in PUBLIC_ORIGIN_HOSTS]
    findings.extend(f'IPv6 addresses: {address}' for address in ipv6_addresses(text))
    return findings


def anchors(path):
    text = FENCE.sub('', path.read_text(encoding='utf-8'))
    seen = set()
    for label in re.findall(r'^ {0,3}#{1,6} +(.+?)\s*#*$', text, re.M):
        slug = re.sub(r'[^\w\- ]', '', label.lower()).replace(' ', '-')
        unique = slug
        suffix = 1
        while unique in seen:
            unique = f'{slug}-{suffix}'
            suffix += 1
        seen.add(unique)
    seen.update(next(field for field in fields if field) for fields in HTML_ANCHOR.findall(text))
    return seen


def markdown_files(root):
    for folder, directories, files in root.walk():
        if folder == root:
            directories[:] = [name for name in directories if not name.startswith('.')
                              and name not in {'build', 'logs', 'reviews'}]
        yield from (folder/name for name in files if name.endswith('.md') and (folder/name).is_file())


def broken_links(path):
    errors = []
    for url, target, fragment in relative_links(path, path.read_text(encoding='utf-8')):
        if not target.exists() or (
                fragment and target.suffix.lower() == '.md' and fragment not in anchors(target)):
            errors.append(url)
    return errors


class UserGuideTests(unittest.TestCase):
    def test_relative_links(self):
        for path in sorted(markdown_files(ROOT)):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertEqual(broken_links(path), [])

    def test_broken_link_controls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            page = root/'page.md'
            (root/'other page.md').write_text(
                '> <a name="named"></a>\n<span id="tag-id"></span>\n', encoding='utf-8')
            page.write_text('# Design rules\n[ok](#design-rules)\n[missing](no-file.md)\n'
                            '[typo](#design-rule)\n[more][more]\n\n[more]: also-missing.md\n'
                            '[named](<other page.md#named>)\n[tag](other%20page.md#tag-id)\n'
                            '[missing anchor](other%20page.md#missing)\n'
                            '```md\n[example](ignored.md)\n```\n',
                            encoding='utf-8')
            self.assertEqual(broken_links(page), [
                'no-file.md', '#design-rule', 'also-missing.md', 'other%20page.md#missing'])

    def test_markdown_walk_skips_top_level_local_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('.local-tool/hidden.md', 'build/generated.md', 'docs/.nested/page.md'):
                path = root/name
                path.parent.mkdir(parents=True)
                path.touch()
            self.assertEqual(list(markdown_files(root)), [root/'docs/.nested/page.md'])

    def test_public_vocabulary(self):
        readmes = [ROOT/'README.md', ROOT/'CONTRIBUTING.md', RELEASE_NOTES, *GUIDE.rglob('*.md')]
        for folder in ('examples', 'generators', 'tools', 'env'):
            readmes.extend((ROOT/folder).rglob('README.md'))
        for path in sorted(set(readmes)):
            with self.subTest(path=path.relative_to(ROOT)):
                text = path.read_text(encoding='utf-8')
                if path == ROOT/'CONTRIBUTING.md':
                    text = text.replace('](docs/decisions.md)', ']', 1)
                self.assertEqual(public_vocabulary(text), [])

    def test_public_vocabulary_controls(self):
        controls = {
            'task identifiers': 'task #033',
            'numbered rounds': 'Round 2',
            'stop instructions': 'Stop and report the issue',
            'task outcome heading': '## Result',
            'issue and pull request identifiers': 'PR #23',
            'decision records': 'decision record D12',
            'local paths': '/'+ 'home/example/zpdk45',
            'IPv4 addresses': '<http://192.0.2.15:80/>',
            'email addresses': '<mailto:lab+build@example.test>',
            'host names': 'labbuild.internal',
        }
        self.assertEqual(controls.keys(), PATTERNS.keys())
        for name, bad in controls.items():
            with self.subTest(name=name):
                self.assertIsNotNone(PATTERNS[name].search(bad))
                self.assertTrue(public_vocabulary(bad))
        for suffix in ('local', 'internal', 'lan', 'corp', 'home', 'home.arpa',
                       'localdomain', 'intranet', 'private'):
            with self.subTest(suffix=suffix):
                self.assertEqual(public_vocabulary(f'Use build.site.{suffix}. next.'),
                                 [f'host names: build.site.{suffix}'])
        self.assertEqual(public_vocabulary('Round corners. Use the stop command. '
                                           'The result table describes ngspice runs. '
                                           'Rules PRJ.PAD.1 and METAL1.1. BSIM4 devices.'), [])

    def test_public_addresses_and_version_exemptions(self):
        # Three-part release versions and public attribution addresses are valid.
        for version in ('0.30.7', 'v3.4.7', '1.5.328'):
            self.assertEqual(public_vocabulary(f'Tool version {version}.'), [])
        for host in sorted(PUBLIC_ORIGIN_HOSTS):
            with self.subTest(host=host):
                self.assertEqual(public_vocabulary(f'https://{host}/'), [])
                self.assertEqual(public_vocabulary(f'Host: {host}'), [])
        self.assertTrue(public_vocabulary('Host: github.com.example'))
        for path in (ROOT/'NOTICE', ROOT/'LICENSE', *sorted((ROOT/'sources').glob('*.json'))):
            with self.subTest(path=path.relative_to(ROOT)):
                findings = public_vocabulary(path.read_text(encoding='utf-8'))
                self.assertFalse([item for item in findings if item.startswith(
                    ('IPv4 addresses: ', 'IPv6 addresses: ', 'email addresses: ', 'host names: '))])

    def test_host_names_require_dns_labels_outside_identifier_context(self):
        for word in ('.private', '.home', 'Path.home', 'Path.private',
                     'pathlib.Path.home', 'config_obj.private', 'path.home()'):
            with self.subTest(word=word):
                self.assertEqual(public_vocabulary(f'Use {word} here.'), [])
                self.assertEqual(public_vocabulary(f'Use `{word}` here.'), [])
        for host in ('LabBuild.' + 'internal', 'LabBuild.' + 'private'):
            with self.subTest(host=host):
                self.assertEqual(public_vocabulary(f'https://{host}/'), [f'host names: {host}'])
        host = 'Lab-Build.' + 'private'
        self.assertEqual(public_vocabulary(f'Use {host} here.'), [f'host names: {host}'])

    def test_hosts_in_prose_and_code(self):
        for host in ('self.' + 'home', 'obj.' + 'local', 'lab.site.' + 'local'):
            cases = {
                'prose': f'Use {host} here.',
                'code span': f'Use `{host}` here.',
                'shell command': f'```sh\nping {host}\n```\n',
                'YAML value': f'```yaml\nserver: {host}\n```\n',
                'URL in code': f'Use `https://{host}/` here.',
                'unpaired backticks': f'An open ` span.\n\nUse {host} here.\n\nAn open ` span.\n',
            }
            for label, content in cases.items():
                with self.subTest(host=host, case=label):
                    self.assertEqual(public_vocabulary(content), [f'host names: {host}'])

    def test_address_spelling_controls(self):
        for address in ('192.000.002.015', '001.02.003.004'):
            with self.subTest(address=address):
                self.assertEqual(public_vocabulary(f'Use {address}.'), [f'IPv4 addresses: {address}'])
        for address in ('2001:db8:0:1:2:3:4:5', '2001:db8::1', '::1', '::', 'fe80::a'):
            with self.subTest(address=address):
                expected = [f'IPv6 addresses: {address}']
                self.assertEqual(public_vocabulary(f'Use {address}.'), expected)
                self.assertEqual(public_vocabulary(f'https://[{address}]:443/'), expected)
        self.assertIn('IPv6 addresses: ::ffff:192.0.2.15', public_vocabulary('Use ::ffff:192.0.2.15.'))

    def test_own_design_placement_signs_of_both_floorplans(self):
        from checks.guide.check import verify_own_placement
        saved = patch('checks.guide.check.saved_placement_legal', return_value=True).start()
        self.addCleanup(patch.stopall)
        page = (Path(__file__).resolve().parents[1]/'docs/guide/own-digital-design.md').read_text()
        pins = '[INFO PPL-0008] Successfully assigned pins to sections.\n'
        summary = 'Total Placement Failures:    {}\n'
        fixed = {'placement.tcl': 'place_pins\ncheck_placement -verbose\nwrite_db placed.odb\n',
                 'placement.log': pins, 'placed.odb': 'database', 'clock-tree.log': '', 'hold-check.log': ''}
        scaled = {**fixed, 'scaled-floorplan.tsv': 'size', 'placement.log': pins + summary.format(0)}
        failed = pins + '[ERROR DPL-0033] detailed placement checks failed.\n'
        faults = [(fixed, {name: value}) for name, value in (
            ('placement.tcl', '# check_placement -verbose\n'), ('placement.log', ''),
            ('placement.log', failed), ('placement.log', pins + 'Check placement failed\n'),
            ('placement.log', pins + 'DPL-0036\n'), ('placement.log', pins + summary.format(2)),
            ('placed.odb', ''), ('placed.odb', None),
            ('clock-tree.log', summary.format(1)), ('hold-check.log', summary.format(1)))]
        faults += [(scaled, {'placement.log': value}) for value in (
            pins, summary.format(3), summary.format(0) + summary.format(1))]

        def verify(files, text=page):
            with tempfile.TemporaryDirectory() as directory:
                for name, value in files.items():
                    if value is not None:
                        (Path(directory)/name).write_text(value)
                verify_own_placement(Path(directory), text)

        for files in (fixed, scaled):
            verify(files)
            for sign in ('`Total Placement Failures: 0`', '`check_placement -verbose`'):
                with self.assertRaisesRegex(AssertionError, 'placement failures'):
                    verify(files, page.replace(sign, ''))
        for files, change in faults:
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, 'placement failures'):
                verify({**files, **change})
        saved.return_value = False
        for files in (fixed, scaled):
            with self.assertRaisesRegex(AssertionError, 'placement failures'):
                verify(files)

    @unittest.skipIf(shutil.which('openroad') is None, 'openroad is not on PATH')
    def test_saved_placement_with_an_overlap_is_refused(self):
        from checks.guide.check import saved_placement_legal
        lef = ('VERSION 5.8 ;\nUNITS\n DATABASE MICRONS 1000 ;\nEND UNITS\nSITE s\n CLASS CORE ;\n SIZE 1 BY 1 ;\nEND s\n'
               'MACRO c\n CLASS CORE ;\n SIZE 1 BY 1 ;\n SITE s ;\nEND c\nEND LIBRARY\n')
        design = ('VERSION 5.8 ;\nDESIGN top ;\nUNITS DISTANCE MICRONS 1000 ;\nDIEAREA ( 0 0 ) ( 4000 1000 ) ;\n'
                  'ROW r s 0 0 N DO 4 BY 1 STEP 1000 0 ;\nCOMPONENTS 2 ;\n- a c + PLACED ( 0 0 ) N ;\n'
                  '- b c + PLACED ( {} 0 ) N ;\nEND COMPONENTS\nEND DESIGN\n')
        tools = Path(shutil.which('openroad')).parents[1]
        for position, legal in ((1000, True), (0, False)):
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, TOOLS_PREFIX=str(tools)):
                out = Path(directory)
                (out/'c.lef').write_text(lef)
                (out/'top.def').write_text(design.format(position))
                (out/'make.tcl').write_text('read_lef c.lef\nread_def top.def\nwrite_db placed.odb\n')
                subprocess.run(['openroad', '-no_splash', '-exit', 'make.tcl'], cwd=out, check=True,
                               capture_output=True, timeout=120)
                self.assertIs(saved_placement_legal(out), legal, (out/'saved-placement.log').read_text())


class BenchOutputTests(unittest.TestCase):
    """Keep documented 4.5 bench outputs outside the installed kit."""

    outputs = {
        'v45_sar10b.py': 'sar10b-tt.json',
        'v45_sram_kib.py': 'sram-kib',
        'v45_dnwell_sub': 'dnwell.json',
    }

    def assert_external_outputs(self, page):
        blocks = re.findall(r'^```sh\n(.*?)^```$', page, re.MULTILINE | re.DOTALL)
        benches = [block for block in blocks if any(name in block for name in self.outputs)]
        self.assertEqual(len(benches), 1)
        lines = benches[0].splitlines()
        self.assertEqual(lines[:2], ['OUT=$(mktemp -d)', 'chmod 700 "$OUT"'])
        self.assertEqual(len(lines[2:]), len(self.outputs))
        for name, target in self.outputs.items():
            commands = [line for line in lines[2:] if name in line]
            self.assertEqual(len(commands), 1, name)
            self.assertEqual(commands[0].count('--out'), 1)
            self.assertTrue(commands[0].endswith(f' --out "$OUT/{target}"'), commands[0])

    def test_release_notes_match_template(self):
        rendered = user_pages(ROOT, Projection(ROOT/'tech'))[RELEASE_NOTES.relative_to(ROOT)]
        self.assertEqual(RELEASE_NOTES.read_bytes(), rendered.encode('utf-8'))

    def test_bench_outputs_in_markdown_and_template(self):
        self.assert_external_outputs(RELEASE_NOTES.read_text(encoding='utf-8'))
        for version in ((4, 5), (5, 0), (5, 5), (6, 0)):
            with self.subTest(version=version):
                selection = Projection(ROOT/'tech', selected=version)
                self.assert_external_outputs(user_pages(ROOT, selection)[RELEASE_NOTES.relative_to(ROOT)])

    def test_relative_outputs_are_rejected(self):
        page = RELEASE_NOTES.read_text(encoding='utf-8')
        for target in self.outputs.values():
            with self.subTest(target=target):
                stale = page.replace(f'--out "$OUT/{target}"', f'--out build/{target}')
                self.assertNotEqual(stale, page)
                with self.assertRaises(AssertionError):
                    self.assert_external_outputs(stale)


class MarkdownLinkTests(unittest.TestCase):
    def test_code_and_unmatched_labels_are_ignored(self):
        page = ROOT/'docs/guide/example.md'
        text = (
            " \n    [x](indented-after-first-line.md)\n\n"
            "Use `](missing.md)` or ``[x](missing.md)`` here.\n"
            "Use ``code ``` [x](missing.md)`` across\n"
            "lines and `multiline\n[x](missing.md)` too.\n\n"
            "    [x](indented.md)\n    [def]: indented.md\n\n"
            "\t[x](tabbed.md)\n\n"
            "````md\n[x](fenced.md)\n```\n[x](fenced.md)\n````\n\n"
            "](stray.md) \\[not a label](escaped.md)\n\n"
            "```[x](inline.md)``` [prose](actual.md)\n"
            "` Unclosed code span\n\n"
            "[visible](next.md) `\n"
            "    [continuation](continued.md)\n"
        )
        self.assertEqual([url for url, _, _ in relative_links(page, text)],
                         ['actual.md', 'next.md', 'continued.md'])

    def test_balanced_destinations_titles_and_reference_definitions(self):
        page = ROOT/'docs/guide/example.md'
        text = (
            '[ref](dir/file(1).md) [ref](a(b(c)).md#sec)\n'
            "[outer [nested] label](quoted(1).md 'a title (with parentheses)')\n"
            '[use `[x]`](<other page.md#named> "a title")\n'
            '[ref]: reference(b(c)).md "a title"\n'
            "[angle]: <other reference.md> 'another title'\n"
            '[bad](unbalanced(x.md) [bad](file.md "unclosed title)\n'
            '[external](https://example.org/a(b))\n'
        )
        expected = (
            ('dir/file(1).md', 'dir/file(1).md', ''),
            ('a(b(c)).md#sec', 'a(b(c)).md', 'sec'),
            ('quoted(1).md', 'quoted(1).md', ''),
            ('other page.md#named', 'other page.md', 'named'),
            ('reference(b(c)).md', 'reference(b(c)).md', ''),
            ('other reference.md', 'other reference.md', ''),
        )
        self.assertEqual(list(relative_links(page, text)),
                         [(url, page.parent/path, fragment) for url, path, fragment in expected])

    def test_linked_images_keep_enclosing_destination(self):
        page = ROOT/'docs/guide/example.md'
        for text, expected in (
            ('[![alt](img.png)](target(1).md)', ['img.png', 'target(1).md']),
            ('[![alt](https://example.org/i.png)](missing.md)', ['missing.md']),
            ('[![alt][image]](target.md)\n[image]: img.png', ['target.md', 'img.png']),
            ('[![first](one.png) ![second](two.png)](target.md)', ['one.png', 'two.png', 'target.md']),
            ('![[description](label.md)](img.png)', ['label.md', 'img.png']),
            ('[outer [inner](inner.md)](stray.md)', ['inner.md']),
            ('[outer [inner]()](stray.md)', []),
            (r'[\![inner](inner.md)](stray.md)', ['inner.md']),
        ):
            with self.subTest(text=text):
                self.assertEqual([url for url, _, _ in relative_links(page, text)], expected)

    def test_quoted_titles_do_not_open_code_spans(self):
        page = ROOT/'docs/guide/example.md'
        for text, expected in (
            ('[a](a.md "Type `") [b](broken.md) [c](c.md "Type `")', ['a.md', 'broken.md', 'c.md']),
            ('[a](a.md "Type `") [b](broken.md) then `code`', ['a.md', 'broken.md']),
            ('[ref]: broken.md "line one\nline two"', ['broken.md']),
            ("[ref]: a.md 'literal `\n[inside](hidden.md)'\n[b](b.md) `[code](hidden.md)`",
             ['a.md', 'b.md']),
            ("[a](a.md 'literal `\n[inside](hidden.md)') [b](b.md) `[code](hidden.md)`",
             ['a.md', 'b.md']),
            ('[a](<> "Type `") [b](b.md) `[code](hidden.md)`', ['b.md']),
            ('[a]: <> "Type `"\n[b](b.md) `[code](hidden.md)`', ['b.md']),
            ('`[ignored](ignored.md "a title")` [visible](visible.md)', ['visible.md']),
            ('[ref]: a.md "line one\n\n[b](b.md)', ['b.md']),
        ):
            with self.subTest(text=text):
                self.assertEqual([url for url, _, _ in relative_links(page, text)], expected)

    def test_unbalanced_destinations_do_not_consume_later_links(self):
        page = ROOT/'docs/guide/example.md'
        for count in (1000, 2000, 4000):
            with self.subTest(count=count):
                text = '[a](x(1)' * count
                self.assertEqual(list(relative_links(page, text)), [])
                self.assertEqual([url for url, _, _ in relative_links(page, text + '[b](ok(1).md)')],
                                 ['ok(1).md'])

    def test_stray_backticks_do_not_hide_broken_links_after_headings(self):
        with tempfile.TemporaryDirectory() as temporary:
            page = Path(temporary)/'guide.md'
            for code in ('code', '[x](example.md)'):
                with self.subTest(code=code):
                    page.write_text(f'Stray `\n## Installation\n[x](broken.md) then `{code}`')
                    self.assertEqual(broken_links(page), ['broken.md'])

    def test_stray_backticks_do_not_hide_unavailable_links_in_later_items(self):
        selection = SimpleNamespace(omitted=(), oxide=True, includes=lambda path: path != 'broken.md')
        page = ROOT/'guide.md'
        for first, second, third in (('-', '-', '-'), ('1.', '2.', '3.'), ('> -', '> -', '> -'),
                                     ('- -', '  -', '  -')):
            with self.subTest(markers=(first, second, third)):
                text = f'{first} Stray `\n{second} Next item\n{third} [x](broken.md) then `code`'
                self.assertEqual(unavailable_links(ROOT, page, text, selection), ['broken.md'])

    def test_backticks_stay_within_inline_blocks(self):
        page = ROOT/'guide.md'
        for text, expected in (
            ('Stray `\n\n[x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n---\n[x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n* * *\n[x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n> [x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n<!-- separator -->\n[x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n<pre>literal text</pre>\n[x](broken.md) then `code`', ['broken.md']),
            ('Stray `\n[x](broken.md)\n<div>\n`\n</div>', ['broken.md']),
            ('## Stray `\n[x](broken.md) then `code`', ['broken.md']),
            ('See `code\n[x](example.md)` and [x](actual.md)', ['actual.md']),
            ('- See `code\n  [x](example.md)` and [x](actual.md)', ['actual.md']),
            ('> See `code\n> [x](example.md)` and [x](actual.md)', ['actual.md']),
            ('See `code\n2. [x](example.md)` and [x](actual.md)', ['actual.md']),
            ('1. Stray `\nwrapped text\n2. [x](broken.md) then `code`', ['broken.md']),
        ):
            with self.subTest(text=text):
                self.assertEqual([url for url, _, _ in relative_links(page, text)], expected)

    def test_reference_definition_labels_treat_backticks_as_literal(self):
        page = ROOT/'guide.md'
        text = '[a`]: a.md\n[b`]: b.md'
        self.assertEqual([url for url, _, _ in relative_links(page, text)], ['a.md', 'b.md'])

    def check_container_links(self, texts):
        selection = SimpleNamespace(omitted=(), oxide=True, includes=lambda path: path == 'guide.md')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            page = root/'guide.md'
            for text in texts:
                with self.subTest(text=text):
                    page.write_text(text, encoding='utf-8')
                    self.assertEqual([url for url, _, _ in relative_links(page, text)], ['broken.md'])
                    self.assertEqual(broken_links(page), ['broken.md'])
                    self.assertEqual(unavailable_links(root, page, text, selection), ['broken.md'])

    def test_html_blocks_end_at_container_boundaries(self):
        self.check_container_links((
            '- Item\n  <div>Notes</div>\n- [x](broken.md)',
            '1. Data\n   <table><tr><td>42</td></tr></table>\n2. [x](broken.md)',
            '- Item\n  <div>Notes</div>\n\n- [x](broken.md)',
            '> <div>\n> [x](example.md)\n[x](broken.md)',
            '- > <div>\n  > [x](example.md)\n  [x](broken.md)',
            '> - <div>\n>   [x](example.md)\n> - [x](broken.md)',
            '- <div>\n  [x](example.md)\n\n  [x](broken.md)',
            '-\n  <div>\n  [x](example.md)\n- [x](broken.md)',
            *(f'- {opener}\n  [x](example.md)\n- [x](broken.md)'
              for opener in ('<!--', '<?note', '<![CDATA[', '<!DOCTYPE', '<PRE>', '<script>', '<style>', '<textarea>')),
            '> <!--\n> [x](example.md) -->\n> [x](broken.md)',
            '- <PRE>[x](example.md)</pre>\n  [x](broken.md)',
        ))

    def test_fenced_code_stays_within_its_container(self):
        self.check_container_links((
            '> ```md\n> # Title\n> [x](example.md)\n> ```\n\n[x](broken.md)',
            '- ```md\n  [x](example.md)\n  ```\n\n[x](broken.md)',
            '> ~~~md\n> [x](example.md)\n> ~~~\n\n[x](broken.md)',
            '- Item\n  Notes\n- [x](broken.md)',
            '```md\n# Title\n[x](example.md)\n```\n\n[x](broken.md)',
            '> > ```\n> > [x](example.md)\n> [x](broken.md)',
            '- > ~~~\n  > [x](example.md)\n  [x](broken.md)',
            '> - ```\n>   [x](example.md)\n> - [x](broken.md)',
            '- - ```\n    [x](example.md)\n  - [x](broken.md)',
            '1) List\n   ~~~\n   [x](example.md)\n2) [x](broken.md)',
            '-\n  ```\n  [x](example.md)\n- [x](broken.md)',
            '-\t```\n\n\t> - # [x](example.md)\n\t```\n- [x](broken.md)',
            '> - ````\n>   ```\n>   ~~~~\n>   [x](example.md)\n>   `````\n>   [x](broken.md)',
            '> ```\n> [x](example.md)\n[x](broken.md)',
        ))

    def test_blank_line_ends_an_empty_list_item_before_a_fence(self):
        self.check_container_links(
            f'{marker}\n\n{indent}{fence}md\n[x](example.md)\n{indent}{fence}\n\n[x](broken.md)'
            for marker, indent in (('-', '  '), ('1.', '   '))
            for fence in ('```', '~~~')
        )
        self.check_container_links((
            '- First\n-\n\n  ```md\n[x](example.md)\n  ```\n\n[x](broken.md)',
            '> -\n>\n>   ```md\n> [x](example.md)\n>   ```\n>\n> [x](broken.md)',
            '1.  -\n\n      ~~~md\n    [x](example.md)\n      ~~~\n\n    [x](broken.md)',
        ))

    def test_fence_continues_a_list_item_with_content(self):
        self.check_container_links(
            f'-{before}  ```md\n\n  [x](example.md)\n[x](broken.md)'
            for before in ('\n', ' First\n\n')
        )


class SourceDownloadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repository = root/'repository'
        self.sources = repository/'sources'
        self.sources.mkdir(parents=True)
        self.dest = root/'downloads'
        self.enterContext(patch.object(fetch_sources, 'ROOT', repository))
        self.enterContext(patch('sys.stdout', new_callable=StringIO))

    def fetch(self, data, **record):
        (self.sources/'sample.json').write_text(json.dumps({'id': 'sample', **record}))
        with patch.object(fetch_sources.urllib.request, 'urlopen', return_value=BytesIO(data)):
            return fetch_sources.main([str(self.dest)])

    def test_failed_digest_writes_nothing_and_preserves_existing_file(self):
        original = b'<table><tr><td>original</td></tr></table>'
        data = b'<table><tr><td>changed</td></tr></table>'
        byte_match = dict(sha256=sha256(data).hexdigest())
        byte_mismatch = dict(sha256=sha256(original).hexdigest())
        content_mismatch = dict(content_sha256=fetch_sources.content_sha256(original.decode()))
        existing = self.dest/'sample.html'
        for digests in (byte_mismatch, content_mismatch, {**byte_mismatch, **content_mismatch},
                        {**byte_match, **content_mismatch}):
            with self.subTest(digests=digests):
                record = dict(url='https://example.org/source.html', **digests)
                self.assertEqual(self.fetch(data, **record), 1)
                self.assertEqual(list(self.dest.iterdir()), [])
                existing.write_bytes(original)
                self.assertEqual(self.fetch(data, **record), 1)
                self.assertEqual(existing.read_bytes(), original)
                existing.unlink()

    def test_matching_content_digest_allows_volatile_page_bytes(self):
        html = b'<table><tr><td>a</td><td>b</td></tr></table>'
        record = dict(url='https://example.org/source/',
                      sha256=sha256(html).hexdigest(),
                      content_sha256=fetch_sources.content_sha256(html.decode()))
        for data in (html, html + b'<!--cms nonce-->'):
            with self.subTest(data=data):
                self.assertEqual(self.fetch(data, **record), 0)
                self.assertEqual((self.dest/'sample').read_bytes(), data)

    def test_content_only_refetch_rejects_changed_outer_row(self):
        html = ('<table><tr><td>L</td><td>start<table><tr><td>I</td></tr></table>end</td>'
                '<td>R</td></tr><tr><td>42</td></table>')
        self.dest.mkdir()
        target = self.dest/'sample.html'
        target.write_bytes(html.encode())
        self.assertEqual(self.fetch(html.replace('42', '43').encode(),
                                    url='https://example.org/sample.html',
                                    content_sha256=fetch_sources.content_sha256(html)), 1)
        self.assertEqual(target.read_bytes(), html.encode())

    def test_empty_verification_results_write_nothing(self):
        with patch.object(fetch_sources, 'verify', return_value=[]):
            self.assertEqual(self.fetch(b'bytes', url='https://example.org/source.pdf',
                                        sha256=sha256(b'bytes').hexdigest()), 1)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_verified_download_uses_path_suffix(self):
        for suffix, data in (('.html', b'<p>sample</p>'), ('.pdf', b'%PDF sample')):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.fetch(data, url=f'https://example.org/source{suffix}?v=1#frag',
                                            sha256=sha256(data).hexdigest()), 0)
                self.assertEqual((self.dest/f'sample{suffix}').read_bytes(), data)
        self.assertEqual(sorted(path.name for path in self.dest.iterdir()),
                         ['sample.html', 'sample.pdf'])


class SourceTableTextTests(unittest.TestCase):
    def test_flat_table_text_and_digest(self):
        html = ('<p>Outside</p><table>'
                '<tr><th> Header &amp; text </th><th><b>Second</b></th></tr>'
                '<tr><td></td><td> cell&nbsp;  text\n here </td><td></td></tr>'
                '<tr><td> </td><td></td></tr>'
                '<tr><td>Implicit end</tr></table>'
                '<table><tr><td>Next table</td></tr>'
                '<tr><td>Overwritten<td>Kept</tr><tr><td>Unemitted</table>')
        expected = b'Header & text\tSecond\n\tcell text here\t\nImplicit end\nNext table\nKept\n'
        self.assertEqual(fetch_sources.table_text(html).encode(), expected)
        self.assertEqual(fetch_sources.content_sha256(html), sha256(expected).hexdigest())

    def test_nested_tables_preserve_rows_and_columns(self):
        html = ('<table><tr><td>before</td><td>start'
                '<table><tr><td>inner</td><td>column</td></tr></table>'
                'end</td><td>after</td></tr></table>')
        self.assertEqual(fetch_sources.table_text(html), 'inner\tcolumn\nbefore\tstart end\tafter\n')

        deep = ('<table><tr><th>outer'
                '<table><tr><td>inner<table><tr><td>deep</td></tr></table> text</td></tr></table>'
                '</th><th>last</th></tr></table>')
        self.assertEqual(fetch_sources.table_text(deep), 'deep\ninner text\nouter\tlast\n')

    def test_nested_tables_honor_optional_cell_and_row_end_tags(self):
        start = '<table><tr><td>before</td><td>start<table><tr><td>inner</td>'
        for html in (
            start + '</table>end</td><td>after</td></tr></table>',
            start + '</tr></table>end<td>after</td></tr></table>',
            '<table><tr><td>before<td>start<table><tr><td>inner</table>end<td>after</table>',
        ):
            with self.subTest(html=html):
                self.assertEqual(fetch_sources.table_text(html), 'inner\nbefore\tstart end\tafter\n')
                self.assertNotEqual(fetch_sources.content_sha256(html),
                                    fetch_sources.content_sha256(html.replace('inner', 'changed')))

        html = ('<table><tr><th>before<th>start'
                '<table><thead><tr><th>first<th>second</thead>'
                '<tbody><tr><td>third<tr><td>fourth<tfoot><tr><td>fifth</table>'
                'end<td>after<tr><td>next</td></tr></table>')
        self.assertEqual(fetch_sources.table_text(html),
                         'first\tsecond\nthird\nfourth\nfifth\nbefore\tstart end\tafter\nnext\n')

    def test_implicit_outer_rows_before_and_after_nested_table(self):
        middle = '<tr><td>L</td><td>start<table><tr><td>I</td></tr></table>end</td><td>R</td></tr>'
        center = 'I\nL\tstart end\tR\n'
        for before, after, first, last in (
            ('<tr><td>P', '', 'P\n', ''),
            ('<tr><td>P</td>', '<tr><td>Q</td>', 'P\n', 'Q\n'),
            ('<tr><td>P</td></tr>', '<tr><td>Q</td></tr>', 'P\n', 'Q\n'),
            ('<thead><tr><th>P</thead><tbody>', '<tr><td>Q</tbody>', 'P\n', 'Q\n'),
            ('<thead><tr><th>P<tbody>', '<tr><td>Q<tfoot><tr><td>last</tfoot>', 'P\n', 'Q\nlast\n'),
            ('<tr><td>P<td>previous', '<tr><td>Q<td>last', 'P\tprevious\n', 'Q\tlast\n'),
        ):
            with self.subTest(before=before, after=after):
                html = '<table>' + before + middle + after + '</table>'
                self.assertEqual(fetch_sources.table_text(html), first + center + last)
                self.assertNotEqual(fetch_sources.content_sha256(html),
                                    fetch_sources.content_sha256(html.replace('>P', '>changed')))

        html = '<table>' + middle + '<tr><td>42</td></table>'
        self.assertNotEqual(fetch_sources.content_sha256(html),
                            fetch_sources.content_sha256(html.replace('42', '43')))
        flat = '<table><tr><td>Discarded<td>Kept</tr><tr><td>Unemitted</table>'
        nested = '<table><tr><td>P' + middle + '<tr><td>Q</table>'
        self.assertEqual(fetch_sources.table_text(flat + nested + flat),
                         'Kept\nP\n' + center + 'Q\nKept\n')
