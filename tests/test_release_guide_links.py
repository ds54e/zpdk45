# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that user links and instructions match the selected kit."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docs.guide import generate_reference
from docs.guide.links import unavailable_links
from generators.klayout import release
from generators.klayout.set_version import copy_checkout
from models.fit import limits
from tests.test_user_guide import anchors, broken_links

ROOT = Path(__file__).resolve().parents[1]
GUIDE = Path('docs/guide')
IO_SOURCE = 'generators/io/README.md'
IO_NOTES = '`libs.ref/zpdk45_io/README.md`'
MODEL_TABLE = '`docs/guide/reference/models.md`'
EXCLUSION_LINK = '](../limits.md#thick-oxide-transistors)'
THICK_OXIDE_TARGETS = 'The thick-oxide pair has 13 rows per polarity'


def guide_pages(root):
    return [root/'README.md', root/'docs/roadmap.md', root/'docs/release-notes.md', root/'docs/limits.md',
            *sorted((root/GUIDE).rglob('*.md'))]


def stale_pages(root, rendered):
    return [str(path) for path, text in rendered.items()
            if not (root/path).is_file() or (root/path).read_bytes() != text.encode('utf-8')]


def select_version(root, version):
    return subprocess.run(
        [sys.executable, '-m', 'generators.klayout.set_version', '--', version],
        cwd=root, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
        capture_output=True, text=True,
    )


class ReleaseGuideLinks(unittest.TestCase):
    def assert_routes(self, root):
        selection = release.Projection(root/'tech')
        for page in guide_pages(root):
            if not selection.includes(page.relative_to(root)):
                continue
            with self.subTest(page=page.relative_to(root)):
                self.assertEqual(broken_links(page), [])
                self.assertEqual(unavailable_links(root, page, page.read_text(encoding='utf-8'), selection), [])

    def test_user_routes_match_selection(self):
        self.assert_routes(ROOT)

    def test_unavailable_link_controls(self):
        older = release.Projection(ROOT/'tech', selected=(1, 1))
        newer = release.Projection(ROOT/'tech', selected=(1, 2))
        page = ROOT/GUIDE/'README.md'
        good = '[Limits](../limits.md#thick-oxide-transistors) · [Compare the inverters](hvt-inverter.md)'
        self.assertIn('thick-oxide-transistors', anchors(ROOT/'docs/limits.md'))
        self.assertEqual(unavailable_links(ROOT, page, good, older), [])
        for url in ('../../examples/inductor/tank/README.md', 'thick-oxide.md', '../../devices/',
                    '../../generators/io/README.md#supply-path-resistance'):
            with self.subTest(url=url):
                self.assertTrue((page.parent/url.split('#')[0]).exists())
                planted = good + f' · [Exercise or notes]({url})'
                self.assertEqual(unavailable_links(ROOT, page, planted, older), [url])
                self.assertEqual(unavailable_links(ROOT, page, planted, newer), [])

    def test_installed_io_notes_follow_spiral_selection(self):
        source = (ROOT/IO_SOURCE).read_text(encoding='utf-8')
        newer = release.Projection(ROOT/'tech', selected=(1, 2))
        older = release.Projection(ROOT/'tech', selected=(1, 1))
        self.assertEqual(release.installed_text(IO_SOURCE, omitted=newer.omitted), source)
        projected = release.installed_text(IO_SOURCE, omitted=older.omitted)
        self.assertIn(MODEL_TABLE, projected)
        self.assertNotIn('zpdk45_inductor.lib', projected)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            notes = root/IO_SOURCE
            notes.parent.mkdir(parents=True)
            notes.write_text(source.replace('If the attached circuit includes', 'If you use'), encoding='utf-8')
            with patch.object(release, 'ROOT', root), self.assertRaises(ValueError):
                release.installed_text(IO_SOURCE, omitted=older.omitted)

    def test_generated_pages_are_current(self):
        rendered = generate_reference.render(include_user_pages=True)
        self.assertEqual(stale_pages(ROOT, rendered), [])
        path = GUIDE/'io-ring.md'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            copy = root/path
            copy.parent.mkdir(parents=True)
            copy.write_bytes((ROOT/path).read_bytes() + b'Hand-edited paragraph.\n')
            self.assertEqual(stale_pages(root, {path: rendered[path]}), [str(path)])

    def test_release_12_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 2))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = pages[Path('README.md')]
        self.assertIn('Release 1.2, predictive only', readme)
        self.assertNotIn('Release 1.0', readme)

        notes = pages[Path('docs/release-notes.md')]
        self.assertIn('## 1.1\n', notes)
        self.assertIn('## 1.2\n', notes)
        self.assertNotIn('(in preparation)', notes)
        self.assertNotRegex(' '.join(notes.split()), r'\]\(status\.md\) lists 49 checks')
        self.assertIn('The published 1.0 check inventory lists 49 checks', notes)
        closing = notes.split('### Roadmap\n', 1)[1]
        self.assertNotRegex(closing, r'planned for (?:a )?later')

        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.1 |', roadmap)
        self.assertIn('| 1.2 |', roadmap)
        later, = (line for line in roadmap.splitlines() if line.startswith('| Later |'))
        self.assertNotRegex(later.lower(), r'high-threshold|librelane|four-word|spiral inductor|'
                                         r'thick-oxide (?:io )?transistors|unlimited|no time limit')

        versions = pages[GUIDE/'versions.md']
        self.assertIn('## Which release am I using?\n', versions)
        self.assertIn('cat "$PDK_ROOT/$PDK/tech/kit.json"', versions)
        self.assertIn('Release 1.2', versions)

    def test_release_13_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 3))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = pages[Path('README.md')]
        self.assertIn('**Release 1.3, predictive only.**', readme)
        self.assertNotIn('**Release 1.2, predictive only.**', readme)
        self.assertIn('[Release notes](docs/release-notes.md#13)', readme)

        notes = pages[Path('docs/release-notes.md')]
        summary = notes.split('## 1.3\n', 1)[1].split('## 1.2\n', 1)[0]
        self.assertIn('pinned tools covers 51 checks', summary)
        self.assertIn('limits.md#thick-oxide-loaded-ac-in-release-13', summary)

        roadmap = pages[Path('docs/roadmap.md')]
        row, = (line for line in roadmap.splitlines() if line.startswith('| 1.3 |'))
        self.assertIn('[checked thick-oxide limits][thick-oxide-ac]', row)
        self.assertIn('[1.3 release notes](release-notes.md#13)', row)

        index = pages[GUIDE/'README.md']
        versions = pages[GUIDE/'versions.md']
        self.assertIn('[release 1.3](../release-notes.md#13)', index)
        self.assertIn('If the version field reads `1.3`, you are using Release 1.3.', versions)
        for page in (readme, summary, roadmap, index, versions):
            self.assertNotIn('in development', page)

    def test_release_14_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 4))
        pages = generate_reference.user_pages(ROOT, selection)
        self.assertIn('**Release 1.4, predictive only.**', pages[Path('README.md')])
        notes = pages[Path('docs/release-notes.md')]
        summary = notes.split('## 1.4\n', 1)[1].split('## 1.3\n', 1)[0]
        self.assertIn('The 1.4 suite with the pinned tools covers 60 checks.', summary)
        self.assertIn('57 passed and three passed with known failures', summary)
        self.assertIn('| 1.4 |', pages[Path('docs/roadmap.md')])
        self.assertIn('[release 1.4](../release-notes.md#14)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.4`, you are using Release 1.4.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_15_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 5))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 1.5, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base kit as in 1.4', readme)
        summary = pages[Path('docs/release-notes.md')].split('## 1.5\n', 1)[1].split('## 1.4\n', 1)[0]
        self.assertIn('same base 650-file kit', summary)
        self.assertIn('timing libraries omit internal power', summary)
        self.assertIn('standalone verification scripts outside `make check`', summary)
        self.assertIn('separate copies of the timing libraries with power data added', summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.5 |', roadmap)
        self.assertIn('[1.5 release notes](release-notes.md#15)', roadmap)
        self.assertIn('[release 1.5](../release-notes.md#15)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.5`, you are using Release 1.5.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_invalid_template_blocks_refuse_the_switch_and_restore_the_pages(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            config = release.read(marker)
            other, = (version for version in release.selectable_versions(config) if version != config['version'])
            paths = [marker, root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root)]
            originals = {path: path.read_bytes() for path in paths}
            template = generate_reference.TEMPLATE_DIRECTORY/'README.toml'
            archive = root/'build/release-status'
            # On 1.2 the invalid otherwise and the non-string text are inactive.
            selection = release.Projection(root/'tech', selected=(1, 2))
            cases = (
                ('blocks = "abc"', 'blocks must be a list'),
                ('', 'blocks must be a list'),
                ('blocks = [{text = "x"}, 5]', 'block 2: expected a table'),
                ('[[blocks]]\ntext = "x"\nwhn = "spiral"', "block 1: unknown key(s) 'whn'"),
                ('[[blocks]]\ntext = "x"\nwhen = "missing"', "block 1: unknown when condition 'missing'"),
                ('[[blocks]]\ntext = "x"\nwhen = ["spiral"]', "block 1: unknown when condition ['spiral']"),
                ('[[blocks]]\ntext = "x"\notherwise = "y"', 'block 1: otherwise requires when'),
                ('[[blocks]]\ntext = "x"\nwhen = "release_12"\notherwise = 5',
                 'block 1: otherwise must be a string'),
                ('[[blocks]]\nwhen = "release_12"', 'block 1: text must be a string'),
                ('[[blocks]]\nwhen = "release_11"\ntext = 5', 'block 1: text must be a string'),
            )
            for source, error in cases:
                with self.subTest(source=source):
                    (root/template).write_text(source + '\n', encoding='utf-8')
                    message = f'{template}: {error}'
                    with self.assertRaises(ValueError) as failure:
                        generate_reference.user_pages(root, selection)
                    self.assertEqual(str(failure.exception), message)
                    result = select_version(root, other)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(f'error: {message}\n', result.stderr)
                    self.assertNotIn('Traceback', result.stderr)
                    for path, original in originals.items():
                        self.assertEqual(path.read_bytes(), original, str(path.relative_to(root)))
                    self.assertEqual(set(archive.glob('*')) - {archive/'lock'}, set())

    def test_leaked_development_terms_and_links_refuse_the_published_selection(self):
        for older, newer, leaks in (
                ('1.3', '1.4', (
                    ('1.4', 'Release 1.4 appears outside its block.'),
                    ('spiral-rc.lib', 'See spiral-rc.lib for wire corners.'),
                    ('extraction_corners.json', 'See extraction_corners.json for the wire factors.'),
                    ('ldo.md', '[Regulator](docs/guide/ldo.md)'),
                )),
                ('1.4', '1.5', (
                    ('1.5', 'Release 1.5 appears outside its block.'),
                    ('release-notes.md#15', '[New features](docs/release-notes.md#15)'),
                ))):
            with self.subTest(older=older, newer=newer), TemporaryDirectory() as directory:
                root = copy_checkout(ROOT, Path(directory))
                marker = root/'tech/kit.json'
                marker.write_text(json.dumps(dict(release.read(marker), version=newer,
                                                  selectable_versions=[older, newer])))
                first = select_version(root, newer)
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                archive = root/'build/release-status'
                paths = [marker, root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root),
                         *archive.glob('*.md'), *archive.glob('*.toml')]
                originals = {path: path.read_bytes() for path in paths}
                template = root/generate_reference.TEMPLATE_DIRECTORY/'README.toml'
                original = template.read_text()
                for token, line in leaks:
                    with self.subTest(line=line):
                        template.write_text(original + '\n[[blocks]]\ntext = ' + repr(line) + '\n')
                        result = select_version(root, older)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn(f"README.md: later release reference {token!r}", result.stderr)
                        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
                template.write_text(original)
                restored = select_version(root, older)
                self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)

    def test_make_kit_version_rejects_routed_io_link_in_13(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(dict(release.read(marker), version='1.4',
                                              selectable_versions=['1.3', '1.4'])))
            link = '[Run the routed IO comparison](checks/lvs/io_routed/check.py)'
            template = root/generate_reference.TEMPLATE_DIRECTORY/'README.toml'
            template.write_text(template.read_text() + '\n[[blocks]]\ntext = ' + repr(link) + '\n')

            def switch(version):
                return subprocess.run(['make', 'kit-version', f'VERSION={version}', f'PYTHON={sys.executable}'],
                                      cwd=root, capture_output=True, text=True)

            newer = switch('1.4')
            self.assertEqual(newer.returncode, 0, newer.stdout + newer.stderr)
            self.assertIn(link, (root/'README.md').read_text())
            pages = [root/'tech/kit.json', root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root)]
            archive = root/'build/release-status'
            entries = set(archive.iterdir())
            pages.extend(entries - {archive/'lock'})
            before = {path: path.read_bytes() for path in pages if path.is_file()}
            older = switch('1.3')
            self.assertEqual(older.returncode, 2, older.stdout + older.stderr)
            self.assertIn("README.md: unavailable release link 'checks/lvs/io_routed/check.py'", older.stderr)
            self.assertEqual({path: path.read_bytes() for path in before}, before)
            self.assertEqual(set(archive.iterdir()), entries)

    def test_liberty_lines_use_selected_release_unless_overridden(self):
        heading = '### State-dependent digital power'
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            config = release.read(marker)
            for version, include_power in (('1.4', False), ('1.5', True)):
                marker.write_text(json.dumps(dict(config, version=version)), encoding='utf-8')
                for checkout in (root, None):
                    root_context = patch.object(limits, 'ROOT', root) if checkout is None else nullcontext()
                    with self.subTest(version=version, checkout=checkout), root_context:
                        self.assertEqual(limits.liberty_lines(checkout).count(heading), int(include_power))
                        override = not include_power
                        lines = limits.liberty_lines(checkout, release_15=override)
                        self.assertEqual(lines.count(heading), int(override))

    def test_switching_releases_projects_and_restores_the_pages(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            first = select_version(root, '1.5')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            originals = {page: page.read_bytes() for page in guide_pages(root)}
            limits = root/'docs/limits.md'
            heading = '### State-dependent digital power\n'
            self.assertEqual(originals[limits].decode('utf-8').count(heading), 1)
            for version in ('1.4', '1.5'):
                result = select_version(root, version)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_projected_pages(root, version)
                self.assertEqual(broken_links(root/'docs/decisions.md'), [])
                if version == '1.4':
                    text = limits.read_text(encoding='utf-8')
                    self.assertEqual(text.count('State-dependent digital power'), 0)
                    # The limits also contain measurements with the value 1.5.
                    self.assertNotRegex(text, r'(?i)(?<![\w.])v1\.5\b|(?<![\w.^])1\.5'
                                              r'(?!\w|\.\d| (?:(?:and|to) \d+(?:\.\d+)? )?'
                                              r'(?:µm|nm|ns|ps|V)\b)')

            for page, original in originals.items():
                with self.subTest(page=page.relative_to(root)):
                    self.assertTrue(page.read_bytes() == original)

            # The templates also serve previously published source snapshots.
            marker = root/'tech/kit.json'
            for version in ('1.1', '1.2', '1.3'):
                marker.write_text(json.dumps(dict(release.read(marker), version='1.4',
                                                  selectable_versions=[version, '1.4'])))
                result = select_version(root, version)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_projected_pages(root, version)
                if version == '1.1':
                    self.assert_11_paths(root)

    def assert_projected_pages(self, root, version):
        selection = release.Projection(root/'tech')
        self.assertEqual(selection.version, release.version(version))
        self.assert_routes(root)
        guide = root/GUIDE
        index = (guide/'README.md').read_text(encoding='utf-8')
        notes = (root/'docs/release-notes.md').read_text(encoding='utf-8')
        models = (guide/'reference/models.md').read_text(encoding='utf-8')
        release_14 = selection.version >= (1, 4)
        release_15 = selection.version >= (1, 5)
        self.assertEqual('## 1.5\n' in notes, release_15)
        self.assertEqual('](../release-notes.md#15)' in index, version == '1.5')
        self.assertEqual('## 1.4\n' in notes, release_14)
        self.assertEqual('](../release-notes.md#14)' in index, version == '1.4')
        self.assertEqual('](ldo.md)' in index, release_14)
        self.assertEqual('## 1.3\n' in notes, selection.version >= (1, 3))
        self.assertEqual('](../release-notes.md#13)' in index, version == '1.3')
        for path, text in generate_reference.render(root, include_user_pages=True).items():
            if not release_15:
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.5(?![\w]|\.\d| V\b)|release-notes\.md#15',
                                    str(path))
            if not release_14:
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.4(?![\w]|\.\d| µm)|ldo\.md|spiral-rc\.lib',
                                    str(path))
        if selection.version < (1, 3):
            for page in guide_pages(root):
                with self.subTest(published_page=page.relative_to(root)):
                    self.assertNotRegex(page.read_text(), r'(?i)(?<![\w.])v?1\.3(?![\w]|\.\d)'
                                        r'|release-notes\.md#13|thkox_ac13|ac_range\.json')
        spiral = selection.includes('devices/ind_spiral.json')
        release_12 = selection.version >= (1, 2)
        self.assertEqual('## 1.2\n' in notes, release_12)
        for text in (index, (root/'README.md').read_text(encoding='utf-8')):
            self.assertEqual(THICK_OXIDE_TARGETS in text, release_12)
        self.assertEqual('zpdk45_inductor.lib' in models, spiral)
        self.assertEqual('zpdk45_thkox.lib' in models, selection.oxide)
        for exercise, included in (('spiral-inductor.md', spiral), ('thick-oxide.md', selection.oxide)):
            self.assertEqual(f']({exercise})' in index, included)
            text = (guide/exercise).read_text(encoding='utf-8')
            if included:
                self.assertIn('```spice', text)
            else:
                self.assertIn(EXCLUSION_LINK, text)
                self.assertNotIn('```', text)
        for available in ('hvt-inverter.md', 'librelane.md', 'sram-views.md'):
            self.assertIn(f']({available})', index)
        if release_12:
            layers = (guide/'reference/layers.md').read_text(encoding='utf-8')
            for marker, tag in (('vth', 'v1.1'), ('thkox', 'v1.2')):
                row, = (line for line in layers.splitlines() if line.startswith(f'| `{marker}` |'))
                self.assertEqual(row.split('|')[-3].strip(), tag)
                self.assertNotIn('v1.x', row)

    def assert_11_paths(self, root):
        guide = root/GUIDE
        for page in (root/'README.md', guide/'io-ring.md', guide/'reference/io-cells.md',
                     root/'docs/release-notes.md', root/'docs/limits.md'):
            with self.subTest(page=page.relative_to(root)):
                self.assertIn(IO_NOTES, page.read_text(encoding='utf-8'))
        self.assertIn('cat "$PDK_ROOT/$PDK/tech/kit.json"', (guide/'versions.md').read_text(encoding='utf-8'))
        notes = (root/'docs/release-notes.md').read_text(encoding='utf-8')
        for manifest in ('macro.json', 'views.json', 'liberty/record.json'):
            self.assertIn(f'`libs.ref/zpdk45_sram/{manifest}`', notes)

        reference = guide/'reference'
        policy = release.read(root/'tech/hvt.json')
        marker = policy['markers']['hvt']
        row, = (line for line in (reference/'layers.md').read_text(encoding='utf-8').splitlines()
                if line.startswith(f'| `{marker}` |'))
        self.assertEqual(row.split('|')[-3].strip(), policy['release'])
        self.assertNotIn('v1.x', row)
        for table, paths in {
            'layers': ['tech/layers.json'],
            'rules': ['tech/rules.json', 'tech/hvt.json'],
            'devices': ['devices/'],
            'models': ['libs.tech/ngspice/zpdk45_hvt_x.lib',
                       'libs.tech/xschem/zpdk45/model_selector_mixed_tt.sym'],
        }.items():
            text = (reference/f'{table}.md').read_text(encoding='utf-8')
            for path in paths:
                with self.subTest(table=table, path=path):
                    self.assertIn(f'`{path}`', text)
