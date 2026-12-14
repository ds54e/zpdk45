# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Licence inventory of facts and external tools; no third-party model is opened."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
APACHE_LICENCE_PATH = 'LICENSES/Apache-2.0.txt'
APACHE_LICENCE_SHA256 = 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'
NOTICE_SEPARATOR = '-' * 79
NUMERICAL_TOOL_IDS = (
    'numpy-2.5.4-cp312-manylinux-x86-64',
    'scipy-1.18.1-cp312-manylinux-x86-64',
)
NOTICE_DETAILS = {
    'Numparam author': 'Georg Post (Numparam, 2002, LGPL-2.0-or-later)',
    'random-source author': 'Holger Vogt (random source, 2008, modified BSD)',
    'textbook publisher and year': 'Pearson/Prentice Hall, 2010',
    'roadmap editions': '2005 Edition and 2007 Edition',
    'FreePDK45 copyright record': ('The copyright lines below come from the pinned '
        'technology/freepdk45/tf/README.txt listed in sources/openram-b2b069ce.json. '
        'Copyright 2007'),
    'ngspice source record copyright': ('The source record gives "Copyright 1985-2018 '
        'Regents of the University of California and others".'),
    'ngspice banner origin': ('The banner printed by the pinned binary and stored '
        'in the fit logs gives:'),
    'Berkeley copyright': 'Copyright 1985-1994, Regents of the University of California.',
    'ngspice team copyright': 'Copyright 2001-2024, The ngspice team.',
    'BSIM4 default values': ('The BSIM4 default values were obtained by running the '
        'pinned simulator, without reading its source files for those values. '
        'See the method field in models/fit/log/shipped/provenance.json '
        'and the showmod extraction in models/fit/spice.py.'),
    'open-access papers': ('The licences of both open-access mismatch papers come from '
        'publisher-deposited Crossref metadata checked on 2026-11-04, and the PDFs '
        'are not redistributed.'),
    'first journal version-of-record licence': (
        'Version-of-record licence supported by publisher-deposited Crossref metadata '
        'verified on 2026-11-04. Only selected measured coefficients'),
    'first journal PDF repository exclusion': ('No paper text, tables or figures '
        'are reproduced. No PDF is included in the repository.'),
    'tool usage and distribution': ('Tools are run as commands or imported at run time. '
        'The kit does not distribute them.'),
}


def validate(root, *, installed_notice=None):
    notice = (root/'NOTICE').read_text() if installed_notice is None else installed_notice
    notice_lines = set(notice.splitlines())
    section_header = rf'(?m)^{NOTICE_SEPARATOR}\n([^\n]+)\n{NOTICE_SEPARATOR}$'
    sections = re.split(section_header, notice)
    # After the preamble, each captured heading is followed by its body.
    notice_sections = list(zip(sections[1::2], sections[2::2]))
    records=[json.loads(p.read_text()) for p in (root/'sources').glob('*.json')]
    for record in records:
        if not record.get('license') or not record.get('attribution'):
            raise ValueError('missing source licence or attribution')
        record_id = record['id']
        reference = f'sources/{record_id}.json'
        if reference not in notice:
            raise ValueError(f'missing NOTICE attribution: {record_id}')
        if record_id in NUMERICAL_TOOL_IDS:
            section = next((body for heading, body in notice_sections
                            if f'({reference})' in heading), '')
            credit = ' '.join(record['attribution'].split())
            if not credit or credit not in ' '.join(section.split()):
                raise ValueError(f'missing NOTICE section attribution: {record_id}')
        for package in record.get('packages', []):
            identity = f"{package['name']} {package['version']}"
            license_ = package.get('license', '').strip()
            attribution = package.get('attribution', '').strip()
            if not license_ or not attribution:
                raise ValueError('missing wheel licence or attribution: '+identity)
            if f'{identity} ({license_}) — {attribution}' not in notice_lines:
                raise ValueError('missing NOTICE wheel attribution: '+identity)
    notice_words = ' '.join(notice.split())
    details = NOTICE_DETAILS
    if installed_notice is not None:
        details = dict(NOTICE_DETAILS)
        details['ngspice source record copyright'] = (
            'sources/ngspice-44.2.json gives "Copyright 1985-2018 '
            'Regents of the University of California and others".')
        details['BSIM4 default values'] = (
            'The BSIM4 default values were extracted at runtime using the pinned ngspice '
            'showmod command, without reading the simulator source for those values.')
    for detail, wording in details.items():
        if wording not in notice_words:
            raise ValueError('missing NOTICE detail: '+detail)
    if f'\n{NOTICE_SEPARATOR}\nOpenRAM (sources/openram-b2b069ce.json)\n' not in notice:
        raise ValueError('missing OpenRAM heading separator')
    bsd=next(r for r in records if r['id']=='bsd-3-clause-license')
    oxide=next(r for r in records if r['id']=='ngspice-44.2-bsim4-oxide')
    expected={bsd['path']:bsd['sha256'],oxide['license_file']:oxide['license_text_sha256']}
    actual={str(p.relative_to(root)) for p in (root/'LICENSES').iterdir() if p.is_file()}
    if actual != set(expected) | {APACHE_LICENCE_PATH}:
        raise ValueError('licence inventory differs')
    for path,digest in expected.items():
        if hashlib.sha256((root/path).read_bytes()).hexdigest()!=digest:
            raise ValueError('licence text differs')
    project_licence = (root/'LICENSE').read_bytes()
    if (root/APACHE_LICENCE_PATH).read_bytes() != project_licence:
        raise ValueError('Apache licence text differs from LICENSE')
    if hashlib.sha256(project_licence).hexdigest() != APACHE_LICENCE_SHA256:
        raise ValueError('project licence text differs')
    if any(p.suffix.lower()=='.pdf' for p in (root/'sources').rglob('*')):
        raise ValueError('paper redistribution is not admitted')


class LicenceInventoryTests(unittest.TestCase):
    def inventory_copy(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix='licence-test-', dir=build)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for name in ('sources','LICENSES'):
            destination = root/name
            shutil.copytree(ROOT/name, destination, copy_function=shutil.copyfile)
            # Mutation fixtures must stay writable when the checkout is read-only.
            for path in (destination, *destination.rglob('*')):
                if path.is_dir(): path.chmod(0o700)
        for name in ('NOTICE','LICENSE'):shutil.copyfile(ROOT/name,root/name)
        return root

    def notice_copy(self):
        root = self.inventory_copy()
        return root, root/'NOTICE'

    def rejected(self, root, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            validate(root)

    def assert_licences_refused_after(self, change):
        """Apply `change` to the project licence and its copy alike; the digest must still refuse them."""
        root = self.inventory_copy()
        for name in ('LICENSE', APACHE_LICENCE_PATH):
            change(root/name)
        self.rejected(root, '^project licence text differs$')

    def test_complete_inventory(self):
        from generators.klayout.pdk import installed_notice
        validate(ROOT)
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5), (6, 0)):
            with self.subTest(selected=selected):
                data = installed_notice(ROOT, selected=selected)
                if selected < (5, 5):
                    self.assertEqual(data, (ROOT/'NOTICE').read_bytes())
                else:
                    notice = data.decode('utf-8')
                    validate(ROOT, installed_notice=notice)
                    with self.assertRaisesRegex(ValueError, 'missing NOTICE detail: BSIM4 default values'):
                        validate(ROOT, installed_notice=notice.replace('showmod', 'omitted', 1))

    def test_matching_truncated_apache_licences_are_detected(self):
        self.assert_licences_refused_after(lambda path: path.write_bytes(b'Apache License\n'))

    def test_matching_apache_licences_with_missing_line_are_detected(self):
        line = b'      Work and such Derivative Works in Source or Object form.\n'

        def drop_line(path):
            original = path.read_bytes()
            self.assertEqual(original.count(line), 1)
            path.write_bytes(original.replace(line, b'', 1))

        self.assert_licences_refused_after(drop_line)

    def test_each_missing_notice_attribution_is_detected(self):
        root = self.inventory_copy()
        notice = (root/'NOTICE').read_text()
        for path in sorted((root/'sources').glob('*.json')):
            reference = 'sources/'+path.name
            with self.subTest(record=path.stem):
                self.assertIn(reference, notice)
                (root/'NOTICE').write_text(notice.replace(reference, '[removed reference]'))
                self.rejected(root, '^missing NOTICE attribution: ' + path.stem + '$')

    def notice_credit(self, root, notice, record_id):
        reference = f'sources/{record_id}.json'
        headings = re.finditer(rf'(?m)^{NOTICE_SEPARATOR}\n([^\n]+)\n{NOTICE_SEPARATOR}$', notice)
        heading = next((match for match in headings if f'({reference})' in match[1]), None)
        self.assertIsNotNone(heading, record_id)
        next_heading = next(headings, None)
        section_end = next_heading.start() if next_heading else len(notice)
        record = json.loads((root/'sources'/f'{record_id}.json').read_text())
        pattern = re.compile(r'\s+'.join(map(re.escape, record['attribution'].split())))
        matches = list(pattern.finditer(notice, heading.end(), section_end))
        self.assertEqual(len(matches), 1, record_id)
        return matches[0]

    @staticmethod
    def replace_credit(notice, credit, replacement):
        return notice[:credit.start()] + replacement + notice[credit.end():]

    def numerical_tool_notices(self, root):
        notice = (root/'NOTICE').read_text()
        credit = self.notice_credit(root, notice, NUMERICAL_TOOL_IDS[0])
        name, url = ' '.join(credit[0].split()).rsplit(maxsplit=1)
        return {
            'shipped': notice,
            'wrapped URL': self.replace_credit(notice, credit, f'{name}\n    {url}'),
            'credit repeated in final section': f'{notice}\n{credit[0]}\n',
        }

    def test_each_missing_numerical_tool_notice_credit_is_detected(self):
        root, path = self.notice_copy()
        for layout, notice in self.numerical_tool_notices(root).items():
            for record_id in NUMERICAL_TOOL_IDS:
                with self.subTest(layout=layout, record=record_id):
                    credit = self.notice_credit(root, notice, record_id)
                    path.write_text(self.replace_credit(notice, credit, ''))
                    self.rejected(root, rf'^missing NOTICE section attribution: {re.escape(record_id)}$')

    def test_swapped_numerical_tool_notice_credits_are_detected(self):
        root, path = self.notice_copy()
        records = '|'.join(map(re.escape, NUMERICAL_TOOL_IDS))
        for layout, notice in self.numerical_tool_notices(root).items():
            with self.subTest(layout=layout):
                credits = [self.notice_credit(root, notice, record_id)
                           for record_id in NUMERICAL_TOOL_IDS]
                first, second = sorted(credits, key=lambda credit: credit.start())
                swapped = self.replace_credit(notice, second, first[0])
                path.write_text(self.replace_credit(swapped, first, second[0]))
                self.rejected(root, rf'^missing NOTICE section attribution: ({records})$')

    def test_reflowed_numerical_tool_notice_credit_is_accepted(self):
        root, path = self.notice_copy()
        for layout, notice in self.numerical_tool_notices(root).items():
            with self.subTest(layout=layout):
                credit = self.notice_credit(root, notice, NUMERICAL_TOOL_IDS[0])
                words = credit[0].split()
                reflowed = ' '.join(words[:-1]) + '\n    ' + words[-1]
                if reflowed == credit[0]:
                    reflowed = words[0] + '\n    ' + ' '.join(words[1:])
                self.assertNotEqual(credit[0], reflowed)
                path.write_text(self.replace_credit(notice, credit, reflowed))
                validate(root)

    def test_missing_wheel_licence_is_detected(self):
        root = self.inventory_copy()
        path = root/'sources'/'librelane-3.0.17.json'
        record = json.loads(path.read_text())
        del record['packages'][0]['license']
        path.write_text(json.dumps(record))
        self.rejected(root, '^missing wheel licence or attribution: anyio 4.16.0$')

    def test_missing_wheel_notice_attribution_is_detected(self):
        root, path = self.notice_copy()
        path.write_text('\n'.join(line for line in path.read_text().splitlines()
                                  if not line.startswith('anyio 4.16.0 (')))
        self.rejected(root, '^missing NOTICE wheel attribution: anyio 4.16.0$')

    def test_each_missing_notice_detail_is_detected(self):
        root, path = self.notice_copy()
        notice = path.read_text()
        # Keep the record references so each control reaches the detail check.
        for detail, wording in NOTICE_DETAILS.items():
            with self.subTest(detail=detail):
                pattern = r'\s+'.join(map(re.escape, wording.split()))
                replacement = ('Copyright source: sources/openram-b2b069ce.json.'
                               if detail == 'FreePDK45 copyright record' else '[omitted]')
                changed, count = re.subn(pattern, replacement, notice)
                self.assertEqual(count, 1)
                path.write_text(changed)
                self.rejected(root, f'^missing NOTICE detail: {detail}$')

    def test_missing_openram_heading_separator_is_detected(self):
        root, path = self.notice_copy()
        notice = path.read_text()
        path.write_text(notice.replace(NOTICE_SEPARATOR + '\nOpenRAM', 'OpenRAM'))
        self.rejected(root, '^missing OpenRAM heading separator$')

    def test_missing_notice_altered_licence_and_extra_file_detected(self):
        for mutation in ('notice','licence','extra','apache missing','apache altered'):
            root = self.inventory_copy()
            if mutation=='notice':(root/'NOTICE').write_text('')
            if mutation=='licence':(root/'LICENSES/ECL-2.0.txt').write_text('changed')
            if mutation=='extra':(root/'LICENSES/unrecorded.txt').write_text('unrecorded')
            if mutation=='apache missing':(root/APACHE_LICENCE_PATH).unlink()
            if mutation=='apache altered':(root/APACHE_LICENCE_PATH).write_text('changed')
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):validate(root)
