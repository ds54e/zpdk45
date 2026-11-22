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
NOTICE_SEPARATOR = '-' * 79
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


def validate(root):
    notice=(root/'NOTICE').read_text()
    records=[json.loads(p.read_text()) for p in (root/'sources').glob('*.json')]
    for record in records:
        if not record.get('license') or not record.get('attribution'):
            raise ValueError('missing source licence or attribution')
        if 'sources/'+record['id']+'.json' not in notice:
            raise ValueError('missing NOTICE attribution: '+record['id'])
    notice_words = ' '.join(notice.split())
    for detail, wording in NOTICE_DETAILS.items():
        if wording not in notice_words:
            raise ValueError('missing NOTICE detail: '+detail)
    if f'\n{NOTICE_SEPARATOR}\nOpenRAM (sources/openram-b2b069ce.json)\n' not in notice:
        raise ValueError('missing OpenRAM heading separator')
    bsd=next(r for r in records if r['id']=='bsd-3-clause-license')
    oxide=next(r for r in records if r['id']=='ngspice-44.2-bsim4-oxide')
    expected={bsd['path']:bsd['sha256'],oxide['license_file']:oxide['license_text_sha256']}
    actual={str(p.relative_to(root)) for p in (root/'LICENSES').iterdir() if p.is_file()}
    apache = 'LICENSES/Apache-2.0.txt'
    if actual != set(expected) | {apache}:
        raise ValueError('licence inventory differs')
    for path,digest in expected.items():
        if hashlib.sha256((root/path).read_bytes()).hexdigest()!=digest:
            raise ValueError('licence text differs')
    if 'Apache License' not in (root/'LICENSE').read_text():
        raise ValueError('missing project licence')
    if (root/apache).read_bytes() != (root/'LICENSE').read_bytes():
        raise ValueError('Apache licence text differs from LICENSE')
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

    def test_complete_inventory(self):
        validate(ROOT)

    def test_each_missing_notice_attribution_is_detected(self):
        root = self.inventory_copy()
        notice = (root/'NOTICE').read_text()
        for path in sorted((root/'sources').glob('*.json')):
            reference = 'sources/'+path.name
            with self.subTest(record=path.stem):
                self.assertIn(reference, notice)
                (root/'NOTICE').write_text(notice.replace(reference, '[removed reference]'))
                with self.assertRaisesRegex(ValueError, '^missing NOTICE attribution: '
                                            + path.stem + '$'):
                    validate(root)

    def test_each_missing_notice_detail_is_detected(self):
        root = self.inventory_copy()
        path = root/'NOTICE'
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
                with self.assertRaisesRegex(ValueError, f'^missing NOTICE detail: {detail}$'):
                    validate(root)

    def test_missing_openram_heading_separator_is_detected(self):
        root = self.inventory_copy()
        path = root/'NOTICE'
        notice = path.read_text()
        path.write_text(notice.replace(NOTICE_SEPARATOR + '\nOpenRAM', 'OpenRAM'))
        with self.assertRaisesRegex(ValueError, '^missing OpenRAM heading separator$'):
            validate(root)

    def test_missing_notice_altered_licence_and_extra_file_detected(self):
        for mutation in ('notice','licence','extra','apache missing','apache altered'):
            root = self.inventory_copy()
            if mutation=='notice':(root/'NOTICE').write_text('')
            if mutation=='licence':(root/'LICENSES/ECL-2.0.txt').write_text('changed')
            if mutation=='extra':(root/'LICENSES/unrecorded.txt').write_text('unrecorded')
            if mutation=='apache missing':(root/'LICENSES/Apache-2.0.txt').unlink()
            if mutation=='apache altered':(root/'LICENSES/Apache-2.0.txt').write_text('changed')
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):validate(root)
