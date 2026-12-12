# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check relative links and public vocabulary in the guide."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from docs.guide.links import FENCE, relative_links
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
