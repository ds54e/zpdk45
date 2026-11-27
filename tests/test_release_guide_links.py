# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that user links lead to instructions for the selected kit."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import unquote, urlsplit

from docs.guide import generate_reference
from generators.klayout.release import Projection, installed_text
from tests.test_user_guide import FENCE, LINK, anchors

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT/'docs/guide'


def unavailable_links(page, text, selection):
    """Check component ownership as well as aggregate pages with unfiltered examples."""
    excluded = {fragment['path'] for group in selection.omitted for fragment in group.get('fragments', [])}
    if selection.omitted:
        excluded.update({'devices/README.md', 'generators/symbols/README.md', 'models/passive/README.md',
                         'tech/layers.json', 'tech/rules.json', 'tech/hvt.json', 'tech/README.md'})
    if not selection.oxide:
        excluded.add('docs/guide/thick-oxide.md')

    errors = []
    for fields in LINK.findall(FENCE.sub('', text)):
        url = next(value for value in fields if value)
        parts = urlsplit(url)
        if parts.scheme or parts.netloc or parts.path.startswith('/'):
            continue
        target = (page.parent/unquote(parts.path)).resolve() if parts.path else page
        if target.is_dir():
            target /= 'README.md'
        relative = target.relative_to(ROOT).as_posix()
        if relative in excluded or not selection.includes(relative):
            errors.append(url)
    return errors


class ReleaseGuideLinks(unittest.TestCase):
    def test_user_routes_match_selection(self):
        selection = Projection(ROOT/'tech')
        pages = [ROOT/'README.md', ROOT/'docs/roadmap.md', ROOT/'docs/release-notes.md', ROOT/'docs/limits.md',
                 ROOT/'generators/io/README.md', *GUIDE.glob('*.md'), *(GUIDE/'reference').glob('*.md')]
        for page in pages:
            with self.subTest(page=page.relative_to(ROOT)):
                self.assertEqual(unavailable_links(page, page.read_text(encoding='utf-8'), selection), [])

    def test_unavailable_link_controls(self):
        selection = Projection(ROOT/'tech', selected=(1, 1))
        page = GUIDE/'README.md'
        tank = '../../examples/inductor/tank/README.md'
        self.assertTrue((page.parent/tank).is_file())
        self.assertIn('thick-oxide-transistors', anchors(ROOT/'docs/limits.md'))
        good = '[Limits](../limits.md#thick-oxide-transistors) · [Compare the inverters](hvt-inverter.md)'
        self.assertTrue((GUIDE/'hvt-inverter.md').is_file())
        self.assertEqual(unavailable_links(page, good, selection), [])
        self.assertEqual(unavailable_links(page, good + f' · [Run the tank]({tank})', selection), [tank])
        devices = '../../devices/README.md'
        self.assertTrue((page.parent/devices).is_file())
        self.assertEqual(unavailable_links(page, good + f' · [Devices]({devices})', selection), [devices])

        io_notes = '../../generators/io/README.md#supply-path-resistance'
        planted = good + f' · [Supply pad resistance]({io_notes})'
        self.assertIn('supply-path-resistance', anchors(ROOT/'generators/io/README.md'))
        self.assertTrue(selection.includes('generators/io/README.md'))
        self.assertEqual(unavailable_links(page, planted, selection), [io_notes])
        self.assertEqual(unavailable_links(page, planted, Projection(ROOT/'tech', selected=(1, 2))), [])

    def test_narrative_pages_match_the_renderer(self):
        rendered = generate_reference.render(include_user_pages=True)

        def check_page(directory, name):
            self.assertTrue((directory/name).read_bytes() == rendered[Path(name)].encode('utf-8'),
                            f'Stale page: {name}')

        for name in generate_reference.USER_PAGES:
            with self.subTest(page=name):
                check_page(ROOT, name)
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            name = 'docs/guide/io-ring.md'
            copy = directory/name
            copy.parent.mkdir(parents=True)
            copy.write_bytes((ROOT/name).read_bytes() + b'Hand-edited paragraph.\n')
            with self.assertRaisesRegex(AssertionError, r'Stale page: docs/guide/io-ring\.md'):
                check_page(directory, name)

    def test_selected_reference_paths(self):
        selection = Projection(ROOT/'tech')
        if selection.version == (1, 1):
            layers = (GUIDE/'reference/layers.md').read_text()
            policy = selection.data['hvt.json']
            marker = policy['markers']['hvt']
            row, = [line for line in layers.splitlines() if line.startswith(f'| `{marker}` |')]
            self.assertEqual(row.split('|')[-3].strip(), policy['release'])
            self.assertNotIn('v1.x', row)
            for table, paths in {
                'layers': ['tech/layers.json'],
                'rules': ['tech/rules.json', 'tech/hvt.json'],
                'devices': ['devices/'],
                'models': ['libs.tech/ngspice/zpdk45_hvt_x.lib',
                           'libs.tech/xschem/zpdk45/model_selector_mixed_tt.sym'],
            }.items():
                text = (GUIDE/f'reference/{table}.md').read_text()
                for path in paths:
                    with self.subTest(table=table, path=path):
                        self.assertIn(f'`{path}`', text)

    def test_direct_exercises_and_models(self):
        selection = Projection(ROOT/'tech')
        spiral = selection.includes('devices/ind_spiral.json')
        index = (GUIDE/'README.md').read_text()
        models = (GUIDE/'reference/models.md').read_text()
        notes = installed_text('generators/io/README.md', omitted=selection.omitted)
        self.assertEqual('zpdk45_inductor.lib' in models, spiral)
        self.assertEqual('zpdk45_inductor.lib' in notes, spiral)
        self.assertIn('](reference/models.md)', (GUIDE/'corners-and-monte-carlo.md').read_text())
        self.assertIn('](hvt-inverter.md)', index)
        for exercise, active in [('spiral-inductor.md', spiral), ('thick-oxide.md', selection.oxide)]:
            with self.subTest(exercise=exercise):
                self.assertEqual(f']({exercise})' in index, active)
                text = (GUIDE/exercise).read_text()
                if active:
                    self.assertIn('```spice', text)
                else:
                    self.assertIn('](../limits.md#thick-oxide-transistors)', text)
                    self.assertNotIn('```', text)
        if selection.version == (1, 1):
            versions = (GUIDE/'versions.md').read_text()
            self.assertIn('docs/guide/versions.md#which-release-am-i-using', (ROOT/'README.md').read_text())
            self.assertIn('cat "$PDK_ROOT/$PDK/tech/kit.json"', versions)
            self.assertIn('`docs/guide/reference/models.md`', notes)
            for page in ('README.md', 'docs/guide/io-ring.md', 'docs/guide/reference/io-cells.md',
                         'docs/release-notes.md', 'docs/limits.md'):
                with self.subTest(page=page):
                    self.assertIn('`libs.ref/zpdk45_io/README.md`', (ROOT/page).read_text())
            release_notes = (ROOT/'docs/release-notes.md').read_text()
            self.assertIn('\n## 1.1\n\nThis is release 1.1.', release_notes)
            self.assertIn('The [check results page](status.md) shows which measurements are available. '
                          'A row marked “not run” has no result for this kit.', ' '.join(release_notes.split()))
            for manifest in ('macro.json', 'views.json', 'liberty/record.json'):
                self.assertIn(f'`libs.ref/zpdk45_sram/{manifest}`', release_notes)
