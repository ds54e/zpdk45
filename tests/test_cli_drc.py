# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI contract tests with temporary fake application executables only."""
from itertools import product
import contextlib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tools import zpdk45_drc as cli

class CLITest(unittest.TestCase):
    def setUp(self):
        from klayout import db

        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layout = self.base / 'input.gds'
        layout = db.Layout()
        layout.dbu = 0.0005
        layout.create_cell('TOP')
        layout.write(str(self.layout))
        self.layout_bytes = self.layout.read_bytes()
        self.report = self.base / 'out.lyrdb'
        self.app = self.base / 'klayout'

    def stub(self, xml=None, version='KLayout 0.30.7', fail=False, select=True):
        self.app.write_text((f'''#!{sys.executable}\n'''
            f'''import pathlib, sys\n'''
            f'''if '-v' in sys.argv:\n'''
            f'''    print({version!r})\n    sys.exit(0)\n'''
            f'''values = dict(arg.split('=', 1) for arg in sys.argv if '=' in arg)\n'''
            f'''if 'selected' in values:\n'''
            f'''    if values.get('top') != 'TOP' or not {select!r}:\n'''
            f'''        sys.exit(1)\n'''
            f'''    script = pathlib.Path(sys.argv[sys.argv.index('-r') + 1]).read_text()\n'''
            f'''    if 'options.gds2_write_timestamps = false' not in script.splitlines():\n'''
            f'''        sys.exit(1)\n'''
            f'''    pathlib.Path(values['selected']).write_bytes(b'fake selected geometry')\n'''
            f'''    sys.exit(0)\n'''
            f'''if {fail!r}:\n'''
            f'''    print('secret /private/path host.example', file=sys.stderr)\n    sys.exit(4)\n'''
            f'''if {xml!r} is not None:\n'''
            f'''    pathlib.Path(values['report']).write_text({xml!r})\n'''))
        self.app.chmod(0o755)

    def xml(self, rule=None, count=0):
        rules = {r['id'] for r in cli.generate.output_rules(cli.generate.load_tech())}
        if rule:
            rules.add(rule)
        category = ''.join(f'<category><name>{name}</name></category>' for name in sorted(rules))
        items = ''.join(f"<item><category>'{rule}'</category></item>" for _ in range(count))
        return f'<report-database><categories>{category}</categories><items>{items}</items></report-database>'

    def fixture_report(self, name):
        rules = {'clean': None, 'metal-width': 'METAL1.1', 'via-enclosure': 'METAL1.4'}
        return self.xml(rules[name], int(name != 'clean')).encode()

    def misplaced_marker_reports(self, xml):
        for placement in ('root', 'second items list'):
            root = ET.fromstring(xml)
            items = root.find('items')
            marker = items.find('item')
            items.remove(marker)
            target = root if placement == 'root' else ET.SubElement(root, 'items')
            target.append(marker)
            yield placement, ET.tostring(root, encoding='unicode')

    def call(self, *extra, layout=None, report=None, application=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(['--layout', str(layout or self.layout), '--report', str(report or self.report),
                             '--klayout', str(application or self.app), *extra])
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(str(self.base), text)
        self.assertNotIn('host.example', text)
        return code, text

    def call_with_stub(self, xml=None, *args, **options):
        self.stub(xml)
        return self.call(*args, **options)

    def test_unreadable_top_names_only_an_active_drawing_rule(self):
        from generators.klayout import release
        self.stub()
        self.app.write_text(self.app.read_text().replace("if 'selected' in values:", "if 'selected' in values:\n"
            "    print('ZPDK45_UNREADABLE_STREAM', file=sys.stderr)\n    sys.exit(1)"))
        for selected, message in [((1, 1), 'unverifiable input stream'),
                                  ((1, 2), 'PRJ.THKOX.7: unverifiable input stream')]:
            doc = cli.generate.load_tech(projection=release.Projection(selected=selected))
            with self.subTest(selected=selected), patch.object(cli.generate, 'load_tech', return_value=doc):
                self.assertEqual(self.call('--top', 'TOP'), (2, 'Error: '+message+'\n'))

    def test_wrong_version(self):
        self.stub(version='KLayout 0.30.6')
        code, text = self.call()
        self.assertEqual(code, 2)
        self.assertIn('0.30.6', text)

    def test_missing_report_and_stale_deleted(self):
        self.stub()
        self.report.write_text(self.xml())
        code, text = self.call()
        self.assertEqual(code, 2)
        self.assertFalse(self.report.exists())
        self.assertIn('did not write', text)
        self.assertEqual(self.layout.read_bytes(), self.layout_bytes)

    def test_two_violations(self):
        code, text = self.call_with_stub(self.xml('METAL1.1', 2))
        self.assertEqual(code, 1)
        self.assertIn('METAL1.1: 2', text)

    def test_clean(self):
        xml = self.xml()
        self.assertEqual(self.call_with_stub(xml)[0], 0)
        self.assertEqual(self.report.read_text(), xml)
        self.assertEqual(self.layout.read_bytes(), self.layout_bytes)

    def test_density_warnings(self):
        rule = next(r['id'] for r in cli.generate.reached_rules(cli.generate.load_tech())
                    if r['kind'] == 'density_min')
        code, text = self.call_with_stub(self.xml(rule, 2))
        self.assertEqual(code, 0)
        self.assertIn(f'{rule}: 2 (warning)', text)

    def test_report_severity_follows_latest_entry(self):
        doc = cli.generate.load_tech()
        rule = dict(id='PRJ.TEST.SEVERITY', applies_from='v0.5', kind='width', layers=['pad'], value=40000, unit='nm',
                    severity={'v1.0': 'warning'})
        doc['rules.json']['rules'].append(rule)
        with patch.object(cli.generate, 'load_tech', return_value=doc):
            for identifier in ('PRJ.DENSITY.1', 'PRJ.DENSITY.2'):
                with self.subTest(rule=identifier):
                    code, output = self.call_with_stub(self.xml(identifier, 1))
                    self.assertEqual(code, 0)
                    self.assertIn(f'{identifier}: 1 (warning)', output)
                    self.assertIn('DRC: 0 violations, 1 warnings', output)
            code, output = self.call_with_stub(self.xml(rule['id'], 1))
            self.assertEqual(code, 0)
            self.assertIn('DRC: 0 violations, 1 warnings', output)
            rule['severity']['v1.1'] = 'error'
            code, output = self.call()
            self.assertEqual(code, 1)
            self.assertIn('DRC: 1 violations, 0 warnings', output)

    def test_missing_layout(self):
        self.assertEqual(self.call_with_stub(None, layout=self.base / 'absent')[0], 2)

    def test_malformed_reports(self):
        for xml in ('garbage', '<report-database/>', self.xml('UNKNOWN.1', 1),
                    '<report-database><categories/></report-database>',
                    '<report-database><categories/><items><unexpected/></items></report-database>',
                    '<report-database><categories/><items><item><category>METAL1.1</category></item></items></report-database>'):
            with self.subTest(xml=xml):
                self.assertEqual(self.call_with_stub(xml)[0], 2)

    def test_tool_error_private(self):
        self.stub(fail=True)
        self.assertEqual(self.call()[0], 2)

    def test_unknown_top(self):
        self.assertEqual(self.call_with_stub(self.xml(), '--top', 'UNKNOWN')[0], 2)

    def test_valid_top(self):
        self.assertEqual(self.call_with_stub(self.xml(), '--top', 'TOP')[0], 0)

    def test_unwritable_report(self):
        self.assertEqual(self.call_with_stub(self.xml(), report=self.base / 'missing' / 'out.lyrdb')[0], 2)

    def test_report_samefile_permission_error(self):
        self.stub(self.xml())
        self.report.touch()
        with patch.object(Path, 'samefile', side_effect=PermissionError):
            self.assertEqual(self.call(), (2, 'Error: Report is not writable\n'))

    def test_report_cannot_overwrite_layout(self):
        self.assertEqual(self.call_with_stub(self.xml(), report=self.layout)[0], 2)
        self.assertEqual(self.layout.read_bytes(), self.layout_bytes)

    def test_hard_link_report_cannot_overwrite_layout(self):
        self.stub(self.xml())
        original = self.layout.read_bytes()
        self.assertTrue(original)
        self.report.hardlink_to(self.layout)
        self.assertEqual(self.call(), (2, 'Error: Report must differ from layout\n'))
        self.assertEqual(self.layout.read_bytes(), original)
        self.assertEqual(self.report.read_bytes(), original)
        self.assertTrue(self.report.samefile(self.layout))

    def test_distinct_report_with_same_bytes_is_replaced(self):
        xml = self.xml()
        self.stub(xml)
        original = self.layout.read_bytes()
        self.report.write_bytes(original)
        self.assertFalse(self.report.samefile(self.layout))
        self.assertEqual(self.call()[0], 0)
        self.assertEqual(self.report.read_text(), xml)
        self.assertEqual(self.layout.read_bytes(), original)

    def test_no_implicit_search_or_wheel(self):
        self.assertEqual(self.call(application='wheel')[0], 2)
        self.assertEqual(self.call(application='nonexistent-klayout')[0], 2)

    def test_non_klayout_version(self):
        self.stub(version='unrelated /private/path host.example')
        self.assertEqual(self.call()[0], 2)

    def test_environment_route(self):
        self.stub(self.xml())
        (self.base/'bin').mkdir(exist_ok=True)
        (self.base/'bin/klayout').symlink_to(self.app)
        with patch.dict(os.environ, {'TOOLS_PREFIX': str(self.base)}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['--layout', str(self.layout), '--report', str(self.report)]), 0)

    def test_argument_error_private(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(['--bad', '/private/path']), 2)
        self.assertNotIn('/private/path', out.getvalue())

    def test_cache_reuse_mutation_and_tamper(self):
        tech = self.base / 'tech'
        shutil.copytree(cli.ROOT / 'tech', tech)
        cache = self.base / 'cache'
        path, _ = cli.deck(cache, tech)
        original = path.read_text()
        with patch.object(cli.generate, 'generate', wraps=cli.generate.generate) as generate:
            cli.deck(cache, tech)
            generate.assert_not_called()
            rules_path = tech / 'rules.json'
            rules = json.loads(rules_path.read_text())
            rule = next(r for r in rules['rules'] if r['id'] == 'METAL1.1')
            rule['value'] += 1
            rules_path.write_text(json.dumps(rules))
            cli.deck(cache, tech)
            self.assertEqual(generate.call_count, 1)
            self.assertNotEqual(original, path.read_text())
            path.write_text('tampered deck')
            cli.deck(cache, tech)
            self.assertEqual(generate.call_count, 2)
            self.assertNotEqual(path.read_text(), 'tampered deck')

    def test_system_temporary_directory_and_cleanup(self):
        self.stub(self.fixture_report('clean').decode())
        generated=[]
        original=cli.deck
        def record(directory,*args):
            directory=Path(directory)
            self.assertEqual(directory.parent,Path(tempfile.gettempdir()))
            self.assertNotEqual(directory.parent,self.report.parent)
            generated.append(directory)
            return original(directory,*args)
        with patch.object(cli,'deck',side_effect=record):
            self.assertEqual(self.call()[0],0)
        self.assertTrue(generated)
        self.assertTrue(all(not p.exists() for p in generated))

    def test_complete_fixture_reports(self):
        for name, code, summary in (('clean', 0, 'DRC: 0 violations, 0 warnings'),
                                    ('metal-width', 1, 'METAL1.1: 1\nDRC: 1 violations, 0 warnings'),
                                    ('via-enclosure', 1, 'METAL1.4: 1\nDRC: 1 violations, 0 warnings')):
            with self.subTest(report=name):
                raw = self.fixture_report(name)
                root = ET.fromstring(raw)
                categories = {node.findtext('name') for node in root.findall('./categories/category')}
                # In particular, the clean report must expose zero-item rules.
                self.assertGreater(len(categories), len(root.findall('./items/item')))
                actual_code, text = self.call_with_stub(raw.decode())
                self.assertEqual(actual_code, code)
                self.assertEqual(text.strip(), summary)

    def test_incomplete_fixture_reports_exit_two(self):
        for name, mutation in product(('clean', 'metal-width', 'via-enclosure'), ('removed', 'renamed', 'empty')):
            with self.subTest(report=name, mutation=mutation):
                root = ET.fromstring(self.fixture_report(name))
                categories = root.find('categories')
                # Remove a zero-item category so legacy reference validation
                # cannot mask the missing-output condition.
                used = {node.text.strip("'") for node in root.findall('./items/item/category')}
                category = next(node for node in categories if node.findtext('name') not in used)
                identifier = category.findtext('name')
                if mutation == 'removed':
                    categories.remove(category)
                elif mutation == 'renamed':
                    category.find('name').text = 'UNKNOWN.1'
                else:
                    categories.clear()
                code, text = self.call_with_stub(ET.tostring(root, encoding='unicode'))
                self.assertEqual(code, 2)
                self.assertNotIn('DRC:', text)
                if mutation == 'removed' or (mutation == 'empty' and name == 'clean'):
                    self.assertIn('Incomplete DRC report', text)
                    self.assertIn(identifier, text)

    def test_misplaced_markers_exit_two(self):
        for placement, xml in self.misplaced_marker_reports(self.fixture_report('metal-width')):
            with self.subTest(placement=placement):
                self.assertEqual(self.call_with_stub(xml), (2, 'Error: Invalid DRC report structure\n'))

    def test_report_counts_with_partial_inventory(self):
        doc = cli.generate.load_tech()
        self.report.write_text('<report-database><categories/><items/></report-database>')
        counts, warnings = cli.report_counts(self.report, doc)
        self.assertEqual(counts, {})
        self.assertTrue(warnings)
        root = ET.fromstring(self.xml('METAL1.1', 1))
        for node in list(root.find('categories')):
            if node.findtext('name') != 'METAL1.1':
                root.find('categories').remove(node)
        ET.SubElement(root, 'description').text = 'DRC report'
        xml = ET.tostring(root, encoding='unicode')
        self.report.write_text(xml)
        self.assertEqual(cli.report_counts(self.report, doc), ({'METAL1.1': 1}, warnings))
        for placement, malformed in self.misplaced_marker_reports(xml):
            with self.subTest(placement=placement):
                self.report.write_text(malformed)
                with self.assertRaisesRegex(cli.CLIError, '^Invalid DRC report structure$'):
                    cli.report_counts(self.report, doc)

    def test_duplicate_categories_and_invalid_references_still_rejected(self):
        for mutation in ('duplicate', 'reference', 'two-references', 'category-child'):
            with self.subTest(mutation=mutation):
                root = ET.fromstring(self.xml('METAL1.1', 1))
                if mutation == 'duplicate':
                    node = ET.SubElement(root.find('categories'), 'category')
                    ET.SubElement(node, 'name').text = 'METAL1.1'
                elif mutation == 'reference':
                    root.find('./items/item/category').text = "'UNKNOWN.1'"
                elif mutation == 'two-references':
                    ET.SubElement(root.find('./items/item'), 'category').text = 'METAL1.1'
                else:
                    ET.SubElement(root.find('categories'), 'unexpected')
                self.assertEqual(self.call_with_stub(ET.tostring(root, encoding='unicode'), )[0], 2)

    def test_expected_outputs_match_rules_minus_gaps(self):
        doc = cli.generate.load_tech()
        # Exercise the gap exclusion even though the current deck has no gaps.
        original = cli.generate.gap_reason
        for gap in (None, 'METAL1.1'):
            with self.subTest(gap=gap), patch.object(cli.generate, 'gap_reason',
                    side_effect=lambda rule: 'test gap' if rule['id'] == gap else original(rule)):
                generated = self.base / 'deck.drc'
                generated.write_text(cli.generate.render(doc)['drc/zpdk45.drc'])
                expected = {r['id'] for r in cli.generate.output_rules(doc)}
                root = ET.fromstring(self.fixture_report('clean'))
                for category in list(root.find('categories')):
                    if category.findtext('name') not in expected:
                        root.find('categories').remove(category)
                self.assertEqual({node.findtext('name') for node in root.findall('./categories/category')}, expected)
                self.report.write_text(ET.tostring(root, encoding='unicode'))
                cli.report_complete(self.report, generated, doc)

    def test_expected_output_disagreement_fails_closed(self):
        doc = cli.generate.load_tech()
        generated = self.base / 'deck.drc'
        original = cli.generate.render(doc)['drc/zpdk45.drc']
        self.report.write_bytes(self.fixture_report('clean'))
        output = '.output("METAL1.1"'
        for mutated in (original.replace(output, '.omitted("METAL1.1"'), original.replace(output,
                '.output("UNKNOWN.1"'), original + '\nerrors.output("METAL1.1", "duplicate")\n', ''):
            with self.subTest(deck=mutated[-60:]):
                generated.write_text(mutated)
                with self.assertRaisesRegex(cli.CLIError, '^Invalid DRC deck output categories$'):
                    cli.report_complete(self.report, generated, doc)



class LiveDRCRegressionTest(unittest.TestCase):
    """Real KLayout runs for PRJ.POLYRES.1, PRJ.THKOX.7 and batch report preservation."""
    def setUp(self):
        from klayout import db
        from generators.klayout.manifest import executable

        self.db, self.klayout = db, executable('klayout')
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layers = {row['name']: row for row in cli.generate.load_tech()['layers.json']['layers']}

    def layout(self, name, shapes, cells=(), raw=False):
        """Write one TOP cell of (layer, points-in-nm) shapes; cells are extra (name, layer, box) siblings."""
        layout = self.db.Layout()
        layout.dbu = 0.0005
        top = layout.create_cell('TOP')
        for layer, points in shapes:
            row = self.layers[layer]
            top.shapes(layout.layer(row['gds_layer'], row['purposes']['drawing'])).insert(
                self.db.Polygon([self.db.Point(round(x * 2), round(y * 2)) for x, y in points], raw))
        path = self.base / name
        layout.write(str(path))
        return path

    def drc(self, path, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(['--klayout', self.klayout, '--layout', str(path),
                             '--report', str(self.base / 'out.lyrdb'), *extra])
        return code, out.getvalue()

    @staticmethod
    def box(x1, y1, x2, y2):
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]

    def markers(self, report):
        return {item.findtext('category', '').strip("'") for item in ET.parse(report).findall('./items/item')}

    def batch(self, name, layouts, application=None, *, change=None):
        """Run one batch; return (exit code, per-entry summary rows, per-entry report paths)."""
        reports = [self.base / f'{name}-{i}.lyrdb' for i in range(len(layouts))]
        manifest, summary = self.base / f'{name}.json', self.base / f'{name}-summary.json'
        manifest.write_text(json.dumps([dict(id=f'e{i}', layout=str(layout), report=str(report))
                                        for i, (layout, report) in enumerate(zip(layouts, reports))]))
        err = io.StringIO()
        with (change or contextlib.nullcontext()), contextlib.redirect_stdout(err), contextlib.redirect_stderr(err):
            code = cli.main(['--batch', str(manifest), '--summary', str(summary),
                             '--klayout', str(application or self.klayout)])
        return code, json.loads(summary.read_text()), reports

    def test_polyres_topology(self):
        box = self.box
        # Horizontal coordinates; the vertical twin swaps x and y. Each body is poly & polyres.
        straight, mask = ('poly', box(-500, -100, 1500, 100)), ('polyres', box(0, -175, 1000, 175))
        bent = [straight, ('poly', box(-500, 100, -300, 600)), ('poly', box(-500, 600, 700, 800)),
                ('poly', box(500, 500, 700, 600))]
        bridge = [straight, ('poly', box(-500, 100, -300, 600)), ('poly', box(-500, 600, 1500, 800)),
                  ('poly', box(1300, 100, 1500, 600))]
        def turned(left, right):
            # Short axial leads that turn away from the body: bottoms at y = left / right.
            return [('poly', box(0, -100, 1000, 100)), mask, ('poly', box(-100, left, 0, 100)),
                    ('poly', box(1000, right, 1137.5, 100))]
        cases = (
            ('valid', [straight, mask], False),
            ('valid short leads turning away past the mask clearance', turned(-500, -500), False),
            ('valid short leads, one with room for exactly a contact', turned(-500, -350), False),
            ('short lead whose contact fits at the round corner clearance', turned(-500, -300), False),
            ('short lead turning away with too little room', turned(-500, -250), True),
            ('short lead turning away inside the mask clearance', turned(-500, -200), True),
            ('both short leads turning away inside the clearance', turned(-200, -200), True),
            ('valid lead jogging away', [straight, ('poly', box(1300, 100, 1500, 700)), mask], False),
            ('valid lead folded back over the body, one end only', [*bent, mask], False),
            ('valid mask overhang far above the minimum', [straight, ('polyres', box(0, -505, 1000, 505))], False),
            ('valid two bodies on one shared lead bus',
             [straight, ('poly', box(-500, -100, -300, 1100)), ('poly', box(-500, 900, 1500, 1100)), mask,
              ('polyres', box(0, 825, 1000, 1175))], False),
            ('silicided strips beside the body', [('poly', box(0, -250, 1000, 250)),
                                                  ('polyres', box(-180, -150, 1180, 150))], True),
            ('lead bridge joins both ends', [*bridge, mask], True),
            ('one exit only', [('poly', box(0, -100, 1500, 100)), ('polyres', box(-180, -175, 1000, 175))], True),
            ('no exit', [('poly', box(0, -100, 1000, 100)), ('polyres', box(-180, -175, 1180, 175))], True),
            ('poly exits on all four sides', [('poly', box(-500, -300, 1500, 300)),
                                              ('polyres', box(0, -100, 1000, 100))], True),
            ('stepped body', [('poly', [(-500, -100), (500, -100), (500, 100), (700, 100), (700, 300), (1500, 300),
                                         (1500, 500), (-500, 500)]), ('polyres', box(0, -175, 1000, 400))], True),
            ('non-Manhattan poly', [('poly', [(-500, -100), (-500, 100), (500, 300), (1500, 100), (1500, -100)]),
                                    ('polyres', box(0, -200, 1000, 400))], True),
            ('non-Manhattan polyres', [straight, ('polyres', [(0, -300), (1000, -300), (1000, 175), (200, 175),
                                                              (0, -25)])], True),
        )
        files, expected = [], []
        for label, shapes, bad in cases:
            for turn, swap in (('h', False), ('v', True)):
                shaped = [(layer, [(y, x) if swap else (x, y) for x, y in points]) for layer, points in shapes]
                files.append(self.layout(f'{len(files)}.gds', shaped))
                expected.append((f'{label} {turn}', bad))
        code, rows, reports = self.batch('polyres', files)
        self.assertEqual(code, 1, rows)
        for (label, bad), row, report in zip(expected, rows, reports):
            with self.subTest(label):
                self.assertIsNone(row['error'], row)
                self.assertEqual(row['returncode'], int(bad), row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad)

    def test_polyres_contacted_jog_at_mask_corner(self):
        # Round-4 reproducer: the lead turns outside the body and its contact is 60 nm from the mask corner
        # on both axes (84.85 nm apart, legal). Only the lead's outer extent changes; the contact is fixed.
        box = self.box
        def jog(width, clearance, swap):
            x, y = -clearance, -75 - clearance
            shapes = [('polyres', box(0, -75, 1000, 275)), ('poly', box(0, 0, 1500, 200)),
                      ('poly', box(-width, -75 - width, 0, 200)), ('contact', box(x - 65, y - 65, x, y)),
                      ('metal1', box(-250, -325, -10, -85)), ('contact', box(1300, 50, 1365, 115)),
                      ('metal1', box(1250, 0, 1450, 200))]
            return [(layer, [(b, a) if swap else (a, b) for a, b in points]) for layer, points in shapes]
        cases = [(130, 60, set()), (140, 60, set()), (145, 60, set()), (145, 50, {'PRJ.POLYRES.2'})]
        files = [self.layout(f'cjog-{i}-{swap}.gds', jog(w, c, swap)) for swap in (False, True)
                 for i, (w, c, _) in enumerate(cases)]
        code, rows, reports = self.batch('cjog', files)
        for i, (row, report) in enumerate(zip(rows, reports)):
            width, clearance, expected = cases[i % len(cases)]
            with self.subTest((width, clearance, i // len(cases))):
                self.assertIsNone(row['error'], row)
                self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, expected, row)

    def test_polyres_cut_clearance_boundary(self):
        # Round-5 reproducer: an uncontacted lead turns around a mask corner. The outermost 65 nm cut it could hold
        # has its nearest corner (x, y) nm from the mask corner; the lead is legal only if hypot(x, y) >= 75 nm.
        box = self.box
        cases = [('below', 67.5, 32.5, False, {'PRJ.POLYRES.1'}), ('exact', 60, 45, False, set()),
                 ('below with cut', 67.5, 32.5, True, {'PRJ.POLYRES.2'}), ('exact with cut', 60, 45, True, set()),
                 ('far below', 70, 25, False, {'PRJ.POLYRES.1'}), ('axis exact', 75, 0, False, set())]
        files, labels = [], []
        for name, x, y, with_cut, expected in cases:
            enclosure = 5 if with_cut else 0
            shapes = [('polyres', box(0, -75, 1000, 275)), ('poly', box(0, 0, 1500, 200)),
                      ('poly', box(-x - 65 - enclosure, -75 - y - 65 - enclosure, 0, 200)),
                      ('contact', box(1300, 50, 1365, 115)), ('metal1', box(1250, 0, 1450, 200))]
            if with_cut:
                shapes += [('contact', box(-x - 65, -75 - y - 65, -x, -75 - y)), ('metal1', box(-250, -325, -10, -85))]
            for swap in (False, True):
                files.append(self.layout(f'clr-{len(files)}.gds',
                                         [(layer, [(b, a) if swap else (a, b) for a, b in pts]) for layer, pts in shapes]))
                labels.append((name, swap, expected))
        _, rows, reports = self.batch('clearance', files)
        for (name, swap, expected), row, report in zip(labels, rows, reports, strict=True):
            with self.subTest((name, swap)):
                self.assertIsNone(row['error'], row)
                self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, expected, row)
                self.assertEqual(row['returncode'], int(bool(expected)), row)

    def test_polyres_slanted_flank_clearance(self):
        # Two 4:3 mask flanks outside the body leave a 130 nm cut exactly 75 nm from each flank. Drawn cut or bare lead,
        # both orientations: legal. Moving one flank 2.5 nm closer leaves no legal site: PRJ.POLYRES.2 with a drawn cut.
        box = self.box
        def coupon(cut, shift, swap):
            d = lambda points: [(x / 2, y / 2) for x, y in points]
            shapes = [('poly', d(box(-3000, 0, 330, 220))),
                      ('polyres', d([(-2000, -800), (0, -800), (0, -555), (125, -555), (325, -405), (25, -5), (0, -20), (0, 370), (-2000, 370)])),
                      ('polyres', d([(200 + shift, 565), (500 + shift, 165), (700 + shift, 315), (400 + shift, 715)])),
                      ('contact', d(box(-2600, 45, -2470, 175))), ('metal1', d(box(-2700, -80, -2350, 300)))]
            if cut:
                shapes += [('contact', d(box(175, 45, 305, 175))), ('metal1', d(box(100, -60, 390, 300)))]
            return [(layer, [(b, a) if swap else (a, b) for a, b in points]) for layer, points in shapes]
        cases = [(cut, shift, swap) for swap in (False, True) for cut in (True, False) for shift in (0, -5)]
        _, rows, reports = self.batch('flank', [self.layout(f'flank-{i}.gds', coupon(*case)) for i, case in enumerate(cases)])
        for (cut, shift, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(cut=cut, shift=shift, swap=swap):
                self.assertIsNone(row['error'], row)
                found = self.markers(report) - {'PRJ.DENSITY.1'}
                self.assertEqual(found, ({'PRJ.POLYRES.1', 'PRJ.POLYRES.2'} if cut else {'PRJ.POLYRES.1'}) if shift else set(), row)

    def test_polyres_tapered_lead_needs_the_whole_cut(self):
        # Lead edge tapering from (225, 130) to (far, height) in 0.5 nm units: the cut ending at x=280 needs 130 units of
        # height there. A shallow taper offers 129.5 or 129.267 units (sub-unit slivers): PRJ.POLYRES.1. A flat 130 passes.
        box = self.box
        def coupon(far, height, swap):
            poly = [(-3000, 0), (far + 80, 0), (far + 80, height), (far, height), (225, 130), (200, 220), (-3000, 220)]
            shapes = [('poly', poly), ('polyres', box(-2000, -155, 0, 375))]
            return [(layer, [(b / 2, a / 2) if swap else (a / 2, b / 2) for a, b in points]) for layer, points in shapes]
        cases = [(far, height, swap) for swap in (False, True) for far, height in ((775, 130), (775, 125), (600, 125))]
        _, rows, reports = self.batch('taper', [self.layout(f'taper-{i}.gds', coupon(*case)) for i, case in enumerate(cases)])
        for (far, height, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(far=far, height=height, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, set() if height == 130 else {'PRJ.POLYRES.1'}, row)

    def test_polyres_crossing_slit_leaves_no_cut(self):
        # A narrow slanted hole crosses the only candidate cut [150, 280] x [0, 130] (0.5 nm units) while all four cut corners
        # stay inside the lead and no hole vertex is inside the cut: PRJ.POLYRES.1 for both holes, none for the solid lead.
        poly = [(-3000, 0), (0, 0), (5, -10), (175, -10), (180, 0), (280, 0), (280, 130), (150, 130), (100, 220), (-3000, 220)]
        mask = self.box(-2000, -155, 0, 375)
        holes = {'solid': None, 'narrow': [(5, 150), (5, 155), (155, -5)], 'wide': [(5, 155), (5, 185), (155, -5)]}
        cases = [(label, swap) for swap in (False, True) for label in holes]
        paths = []
        for i, (label, swap) in enumerate(cases):
            def polygon(points):
                return self.db.Polygon([self.db.Point(*(p[::-1] if swap else p)) for p in points])
            layout = self.db.Layout()
            layout.dbu = 0.0005
            top = layout.create_cell('TOP')
            shapes = {'poly': polygon(poly), 'polyres': polygon(mask)}
            if holes[label]:
                shapes['poly'].insert_hole(list(polygon(holes[label]).each_point_hull()))
            for layer, shape in shapes.items():
                row = self.layers[layer]
                top.shapes(layout.layer(row['gds_layer'], row['purposes']['drawing'])).insert(shape)
            paths.append(self.base / f'slit-{i}.gds')
            layout.write(str(paths[-1]))
        _, rows, reports = self.batch('slit', paths)
        for (label, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(label=label, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), label != 'solid', row)  # the slits also trip POLY.1 and POLY.6
                self.assertEqual(row['returncode'], int(label != 'solid'), row)

    def test_polyres_lateral_enclosure_of_notches(self):
        # A V-shaped notch in the mask edge outside a 1000 x 200 nm contacted body: only an exact 75 nm clearance passes.
        box = self.box
        def coupon(kind, gap, swap):
            mask = box(0, -gap, 1000, 300)
            if kind == 'v45':
                half = 250 - gap
                mask = [(0, -250), (500 - half, -250), (500, -gap), (500 + half, -250), (1000, -250), (1000, 300), (0, 300)]
            elif kind == 'v':
                mask = [(0, -250), (200, -250), (500, -gap), (800, -250), (1000, -250), (1000, 300), (0, 300)]
            shapes = [('poly', box(-500, 0, 1500, 200)), ('polyres', mask)]
            for x in (-350, 1350):
                shapes += [('contact', box(x - 32.5, 67.5, x + 32.5, 132.5)), ('metal1', box(x - 100, 0, x + 100, 200))]
            return [(layer, [(b, a) if swap else (a, b) for a, b in points]) for layer, points in shapes]
        cases = [(kind, gap, swap) for swap in (False, True)
                 for kind, gap in (('flat', 72.5), ('v', 72.5), ('v45', 60), ('v45', 72.5), ('v45', 75))]
        _, rows, reports = self.batch('notch', [self.layout(f'notch-{i}.gds', coupon(*case)) for i, case in enumerate(cases)])
        for (kind, gap, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(kind=kind, gap=gap, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, set() if gap == 75 else {'PRJ.POLYRES.1'}, row)

    def test_polyres_lateral_enclosure_near_the_exit_has_no_sliver(self):
        # The mask wall ends at the exit corner and a slanted edge starts there (0.5 nm units): the band corner it clips off
        # is a sub-unit triangle that integer region subtraction rounds to nothing. Only the exact 75 nm gap passes.
        box = self.box
        def coupon(top, swap):
            shapes = [('poly', box(-3000, 0, 1000, 220)),
                      ('polyres', [(-2000, -155), (0, -155), (0, 230), (5, 250), (-5, top), (-2000, top)])]
            for x in (-2500, 500):
                shapes += [('contact', box(x - 65, 45, x + 65, 175)), ('metal1', box(x - 150, -40, x + 150, 260))]
            return [(layer, [(y / 2, x / 2) if swap else (x / 2, y / 2) for x, y in points]) for layer, points in shapes]
        cases = [(top, swap) for swap in (False, True) for top in (490, 480, 470, 450)]
        _, rows, reports = self.batch('sliver', [self.layout(f'sliver-{i}.gds', coupon(*case)) for i, case in enumerate(cases)])
        for (top, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(top=top, swap=swap):
                self.assertIsNone(row['error'], row)  # gap at the exit: (top + 250) / 4 - 110 nm = 75, 72.5, 70, 65
                self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, set() if top == 490 else {'PRJ.POLYRES.1'}, row)
                self.assertEqual(row['returncode'], int(top != 490), row)

    def test_polyres_exits_must_cover_the_whole_body_side(self):
        # Round-5 reproducer: a 1000 x 800 nm body, a full right exit, and a left side whose lead covers only
        # part of the edge (middle), two separate parts (split), or two parts joined outside the mask (joined).
        box = self.box
        def coupon(heads, join=False):
            shapes = [('poly', box(0, 0, 1500, 800)), ('polyres', box(0, -100, 1000, 900)),
                      ('contact', box(1300, 350, 1365, 415)), ('metal1', box(1250, 300, 1450, 500))]
            prev = -100
            for low, high in heads:
                y = (low + high) // 2 - 35
                shapes += [('polyres', box(-150, prev, 0, low)), ('poly', box(-500, low, 0, high)),
                           ('contact', box(-400, y, -335, y + 65)), ('metal1', box(-450, y - 40, -280, y + 105))]
                prev = high
            shapes.append(('polyres', box(-150, prev, 0, 900)))
            return shapes + ([('poly', box(-500, 100, -300, 700))] if join else [])
        cases = [('full', coupon([(0, 800)]), False), ('middle', coupon([(300, 500)]), True),
                 ('split', coupon([(100, 300), (500, 700)]), True),
                 ('joined', coupon([(100, 300), (500, 700)], True), True)]
        files, labels = [], []
        for name, shapes, bad in cases:
            for swap in (False, True):
                files.append(self.layout(f'cov-{len(files)}.gds',
                                         [(layer, [(b, a) if swap else (a, b) for a, b in pts]) for layer, pts in shapes]))
                labels.append((name, swap, bad))
        _, rows, reports = self.batch('coverage', files)
        for (name, swap, bad), row, report in zip(labels, rows, reports, strict=True):
            with self.subTest((name, swap)):
                self.assertIsNone(row['error'], row)
                self.assertEqual(row['returncode'], int(bad), row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad)

    def test_polyres_full_width_exit_with_tapered_lead_passes(self):
        # A lead covering the whole 200 nm exit edge may taper outside the body at once, even at 45 degrees or steeper
        # right from the exit corner: its slanted edge clips a triangle out of any strip drawn beyond the body, which
        # must not make the exit look partly uncovered. Only a partial-width exit or a corner-only touch fails.
        box = self.box
        def coupon(taper, swap):
            left = {'partial': [(0, 100), (0, 0), (-500, 0)], None: [(-500, 100)]}.get(taper) or [(0, 100), taper] + [(-500, taper[1])] * (taper[0] != -500)
            shapes = [('poly', [(-500, -100), (1600, -100), (1600, 100)] + left), ('polyres', box(0, -175, 1000, 175))]
            if taper == 'corner':  # the second lead touches the body at its corner (0, 100) only
                shapes = [('poly', box(0, -100, 1600, 100)), ('poly', box(-500, 100, 0, 300)), ('polyres', box(0, -175, 1000, 175))]
            for x in (-350, 1350):
                shapes += [('contact', box(x - 32.5, -85, x + 32.5, -20)), ('metal1', box(x - 75, -100, x + 75, 55))]
            return [(layer, [(b, a) if swap else (a, b) for a, b in points]) for layer, points in shapes]
        tapers = (None, (-500, 60), (-100, 60), (-40, 60), (-20, 60), (-50, 0), (-100, 0), 'partial', 'corner')
        cases = [(taper, swap) for swap in (False, True) for taper in tapers]
        _, rows, reports = self.batch('fulltaper', [self.layout(f'fulltaper-{i}.gds', coupon(*case)) for i, case in enumerate(cases)])
        for (taper, swap), row, report in zip(cases, rows, reports, strict=True):
            bad = isinstance(taper, str)
            with self.subTest(taper=taper, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad, row)
                if not bad:
                    self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, set(), row)
                    self.assertEqual(row['returncode'], 0, row)

    def test_polyres_diagonal_corner_at_mask_edge_is_judged_exactly(self):
        # A poly edge that crosses the mask edge at a sub-DBU height must not be snapped to a straight body: a diagonal
        # running 2.5 nm inside the mask leaves the body corner outside poly (fail); one ending on the mask edge, as
        # any external taper does, passes. A diagonal protruding above the body side is probed in the same way.
        box = self.box
        def coupon(upper_left, swap):
            shapes = [('poly', [(-500, -100), (1600, -100), (1600, 100)] + upper_left), ('polyres', box(0, -175, 1000, 175))]
            for x in (-350, 1350):
                shapes += [('contact', box(x - 32.5, -85, x + 32.5, -20)), ('metal1', box(x - 75, -100, x + 75, 55))]
            return [(layer, [(y, x) if swap else (x, y) for x, y in points]) for layer, points in shapes]
        lefts = {'inside': ([(2.5, 100), (-25, 97.5), (-500, 97.5)], True),
                 'on-edge': ([(0, 100), (-27.5, 97.5), (-500, 97.5)], False),
                 'protruding': ([(2.5, 100), (-25, 102.5), (-500, 102.5)], True),
                 'protruding-on-edge': ([(0, 100), (-27.5, 102.5), (-500, 102.5)], False)}
        cases = [(name, swap) for swap in (False, True) for name in lefts]
        _, rows, reports = self.batch('diagcorner', [self.layout(f'diagcorner-{i}.gds', coupon(lefts[name][0], swap)) for i, (name, swap) in enumerate(cases)])
        for (name, swap), row, report in zip(cases, rows, reports, strict=True):
            bad = lefts[name][1]
            with self.subTest(name=name, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad, row)
                self.assertEqual(row['returncode'], int(bad), row)
                if not bad:
                    self.assertEqual(self.markers(report) - {'PRJ.DENSITY.1'}, set(), row)

    def test_polyres_overlapping_poly_polygons_are_judged_on_the_raw_union(self):
        # The 0.5 nm merge of two overlapping poly polygons snaps a sub-DBU outward sliver (the second outline meets the
        # base top at x = 5/22 nm) or a 5/44 nm deep inward notch to a straight edge. The body and guard checks therefore
        # read the original polygons: legal overlaps (second polygon ending on the mask edge, or covering the full top) pass.
        box = self.box
        def coupon(shapes, swap):
            shapes = shapes + [('polyres', box(0, -175, 1000, 175))]
            for x in (-350, 1350):
                shapes += [('contact', box(x - 32.5, -85, x + 32.5, -20)), ('metal1', box(x - 75, -100, x + 75, 55))]
            return [(layer, [(y, x) if swap else (x, y) for x, y in points]) for layer, points in shapes]
        cases = {}
        for name, end_y in (('external-only', 72.5), ('outward-sliver', 75), ('larger-outward', 82.5)):
            cases[name] = ([('poly', box(-500, -100, 1600, 100)),
                            ('poly', [(-475, 0), (27.5, 0), (27.5, end_y), (-2.5, 102.5), (-475, 102.5)])], name != 'external-only')
        for name, shoulder in (('covered-top', 0), ('inward-sliver', 2.5), ('larger-inward', 10)):
            cases[name] = ([('poly', [(-500, -100), (1600, -100), (1600, 97.5), (27.5, 97.5), (0, 100), (-500, 100)]),
                            ('poly', [(-475, -90), (1600, -90), (1600, 100), (shoulder, 100), (-25, 97.5), (-475, 97.5)])], name != 'covered-top')
        labels = [(name, swap) for swap in (False, True) for name in cases]
        _, rows, reports = self.batch('overlap', [self.layout(f'overlap-{i}.gds', coupon(cases[name][0], swap)) for i, (name, swap) in enumerate(labels)])
        for (name, swap), row, report in zip(labels, rows, reports, strict=True):
            bad = cases[name][1]
            with self.subTest(name=name, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad, row)
                self.assertEqual(row['returncode'], int(bad), row)

    def test_polyres_zero_area_retrace_is_not_an_intrusion_but_a_filled_tab_is(self):
        # A poly outline that runs out into the lateral guard band and straight back (zero area) is legal; any filled
        # area there, even a tab or a sub-DBU sliver, is not. Raw outlines are kept so the retrace reaches the deck.
        box = self.box
        base = [(-500, -100), (1600, -100), (1600, 100), (-500, 100)]
        cases = {
            'plain': (base, False),
            'repeated-vertex': ([(-500, -100), (1600, -100), (1600, 100), (1600, 100), (-500, 100)], False),
            'top-spike': ([(-500, -100), (1600, -100), (1600, 100), (500, 100), (500, 125), (500, 100), (-500, 100)], False),
            'both-spikes': ([(-500, -100), (400, -100), (400, -130), (400, -100), (1600, -100), (1600, 100), (500, 100), (500, 125), (500, 100), (-500, 100)], False),
            'filled-tab': ([(-500, -100), (1600, -100), (1600, 100), (520, 100), (520, 125), (480, 125), (480, 100), (-500, 100)], True),
            'filled-thin-tab': ([(-500, -100), (1600, -100), (1600, 100), (500.5, 100), (500.5, 125), (500, 125), (500, 100), (-500, 100)], True),
        }
        def coupon(points, swap):
            shapes = [('poly', points), ('polyres', box(0, -175, 1000, 175))]
            for x in (-350, 1350):
                shapes += [('contact', box(x - 32.5, -85, x + 32.5, -20)), ('metal1', box(x - 75, -100, x + 75, 55))]
            return [(layer, [(y, x) if swap else (x, y) for x, y in pts]) for layer, pts in shapes]
        labels = [(name, swap) for swap in (False, True) for name in cases]
        _, rows, reports = self.batch('retrace', [self.layout(f'retrace-{i}.gds', coupon(cases[name][0], swap), raw=True) for i, (name, swap) in enumerate(labels)])
        for (name, swap), row, report in zip(labels, rows, reports, strict=True):
            bad = cases[name][1]
            with self.subTest(name=name, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), bad, row)
                self.assertEqual(row['returncode'], int(bad), row)

    def test_polyres_overlapping_polygon_notches_in_mask_and_lead_are_exact(self):
        # Two overlapping polygons whose union has a 5/44 nm notch (the 0.5 nm merge rounds it away) in the mask side
        # (lateral enclosure, 75 nm less 5/44 nm), in the mask end at the body exit, and in the roof of the only
        # 65 nm square of lead that can hold a contact. Controls: the same pairs meeting without a notch pass.
        box = self.box
        def notch(length, thick, at, shoulder):
            """Two polygons in (along, depth) coordinates; shoulder 2.5 leaves the notch, 0 closes it."""
            return [[(0, 0), (at, 0), (at + 27.5, 2.5), (length, 2.5), (length, thick), (0, thick)],
                    [(at + shoulder, 0), (length, 0), (length, thick - 10), (1, thick - 10), (1, 2.5), (at - 27.5 + shoulder, 2.5)]]
        def coupon(kind, shoulder, swap):
            poly = [('poly', box(-500, -100, 1600, 100))]
            mask = [('polyres', box(0, -175, 1000, 175))]
            contacts = [('contact', box(x - 32.5, -85, x + 32.5, -20)) for x in (-350, 1350)]
            if kind == 'side':
                mask = [('polyres', [(s, 175 - d) for s, d in pts]) for pts in notch(1000, 350, 500, shoulder)]
            elif kind == 'exit':
                mask = [('polyres', [(d, s - 175) for s, d in pts]) for pts in notch(350, 1000, 175, shoulder)]
            elif kind == 'lead':
                # The left lead is a full-width stub next to the mask and a 65 nm tall neck beyond the clearance.
                poly = [('poly', box(-75, -100, 1600, 100))] + [('poly', [(x - 140, 32.5 - d) for x, d in pts]) for pts in notch(65, 65, 30, shoulder)]
                contacts = [('contact', box(-140, -32.5, -75, 32.5)), ('contact', box(1317.5, -85, 1382.5, -20))]
            shapes = poly + mask + contacts + [('metal1', box(x - 75, -100, x + 75, 55)) for x in (-350, 1350)]
            return [(layer, [(y, x) if swap else (x, y) for x, y in pts]) for layer, pts in shapes]
        cases = [(kind, shoulder, swap) for swap in (False, True) for kind in ('side', 'exit', 'lead') for shoulder in (2.5, 0)]
        _, rows, reports = self.batch('notch', [self.layout(f'notch-{i}.gds', coupon(*case), raw=True) for i, case in enumerate(cases)])
        for (kind, shoulder, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(kind=kind, shoulder=shoulder, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), shoulder > 0, row)

    def test_polyres_opposite_winding_lobes_of_one_outline_do_not_cancel(self):
        # The deck's guard-band occupancy test, run on its own: a bowtie in one outline leaves two filled lobes of equal
        # area and opposite winding (signed areas sum to zero), which must still count as filled. A retrace of the same
        # outline has no area and stays legal. The merge rounds sub-DBU lobes away, so they cannot be probed by layout.
        doc = cli.generate.load_tech()
        deck = cli.generate.render(doc)['drc/zpdk45.drc']
        lines = [next(line for line in deck.splitlines() if line.lstrip().startswith(name)) for name in ('polyres_cuts = ', 'polyres_d2 = ')]
        base = [(-1000, -200), (3200, -200), (3200, 200)]
        def outline(*detour):
            return [*base, *detour, (-1000, 200)]
        cases = {'plain': (outline(), False),
                 'retrace': (outline((1000, 200), (1000, 250), (1000, 200)), False),
                 'bowtie': (outline((1001, 200), (999, 201), (1001, 201), (999, 200)), True),
                 'tall-bowtie': (outline((1020, 200), (980, 250), (1020, 250), (980, 200)), True),
                 'filled-tab': (outline((1040, 200), (1040, 250), (960, 250), (960, 200)), True)}
        script = self.base / 'occupancy.rb'
        body = ['pts = {']
        for swap in (False, True):
            for name, (points, _) in cases.items():
                body.append(f'  "{name}-{swap}" => [{", ".join(f"[{y}, {x}]" if swap else f"[{x}, {y}]" for x, y in points)}],')
        body += ['}', 'pts.each { |k, v| p = RBA::Polygon.new(v.map { |x, y| RBA::Point.new(x, y) }, true)',
                 '  g = k.end_with?("True") ? RBA::Box.new(200, -1500, 400, 3000) : RBA::Box.new(-1500, 200, 3000, 400)',
                 '  puts "#{k} #{polyres_occ.call(p, g)}" }']
        script.write_text('\n'.join([lines[0], lines[1], *body]) + '\n')
        run = subprocess.run([self.klayout, '-b', '-r', str(script)], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        got = dict(line.rsplit(' ', 1) for line in run.stdout.splitlines() if line.startswith(tuple(f'{n}-' for n in cases)))
        for swap in (False, True):
            for name, (_, filled) in cases.items():
                with self.subTest(name=name, swap=swap):
                    self.assertEqual(got.get(f'{name}-{swap}'), str(filled).lower(), run.stdout)

    def test_polyres_every_contact_cut_site_is_checked_on_the_raw_poly_union(self):
        # The only lead beyond the mask clearance is a neck 67.5 nm tall (2.5 nm of play for a 65 nm cut). A void
        # of 5/44 nm, enclosed by three overlapping polygons (the merge rounds it away), lies inside every cut that
        # fits, so the lead has no room. A solid neck passes; a longer neck passes because a cut fits clear of the void.
        box = self.box
        def notch(length, thick, at, shoulder):
            return [[(0, 0), (at, 0), (at + 27.5, 2.5), (length, 2.5), (length, thick), (0, thick)],
                    [(at + shoulder, 0), (length, 0), (length, thick - 10), (1, thick - 10), (1, 2.5), (at - 27.5 + shoulder, 2.5)]]
        def coupon(length, shoulder, swap):
            # Neck coordinates (along, up): a lower polygon below the notch base at 30 nm, the notched pair above it.
            lower = box(0, 0, length, 30)
            pair = [[(a, 30 + u) for a, u in pts] for pts in notch(length, 37.5, 33, shoulder)]
            neck = [('poly', [(x - 75 - length, u - 33.75) for x, u in pts]) for pts in [lower, *pair]]
            shapes = [('poly', box(-75, -100, 1600, 100)), *neck, ('polyres', box(0, -175, 1000, 175)),
                      ('contact', box(-75 - length, -32.5, -10 - length, 32.5)), ('contact', box(1317.5, -85, 1382.5, -20)),
                      ('metal1', box(1275, -100, 1425, 55))]
            return [(layer, [(y, x) if swap else (x, y) for x, y in pts]) for layer, pts in shapes]
        cases = [(length, shoulder, swap) for swap in (False, True) for length, shoulder in ((67.5, 2.5), (67.5, 0), (140, 2.5))]
        _, rows, reports = self.batch('cutsites', [self.layout(f'cutsites-{i}.gds', coupon(*case), raw=True) for i, case in enumerate(cases)])
        for (length, shoulder, swap), row, report in zip(cases, rows, reports, strict=True):
            with self.subTest(length=length, shoulder=shoulder, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertEqual('PRJ.POLYRES.1' in self.markers(report), (length, shoulder) == (67.5, 2.5), row)

    def test_polyres_contacted_lead_with_a_twice_wound_outline_is_still_filled(self):
        # Coverage uses non-zero winding, like the rest of the block: a lead whose outline is drawn twice in the same
        # direction is filled, so a contact cut inside it is found. Two overlapping 45 and 35 nm wide rectangles form
        # the 75 nm neck: neither alone holds the 65 nm cut, so the cut is judged on the union. The layout is clean
        # otherwise (grid-aligned cut, metal1 landing), so the whole run must exit 0.
        box = self.box
        def coupon(winds, swap):
            shapes = [('poly', box(-75, -100, 1600, 100)), ('poly', box(-150, -37.5, -105, 37.5) * winds),
                      ('poly', box(-110, -37.5, -75, 37.5)), ('polyres', box(0, -175, 1000, 175)),
                      ('contact', box(-142.5, -32.5, -77.5, 32.5)), ('contact', box(1317.5, -85, 1382.5, -20)),
                      ('metal1', box(-185, -75, -35, 75)), ('metal1', box(1275, -100, 1425, 55))]
            return [(layer, [(y, x) if swap else (x, y) for x, y in pts]) for layer, pts in shapes]
        cases = [(winds, swap) for swap in (False, True) for winds in (1, 2)]
        files = [self.layout(f'twice-{i}.gds', coupon(*case), raw=True) for i, case in enumerate(cases)]
        code, rows, reports = self.batch('twice', files)
        self.assertEqual((code, [row['returncode'] for row in rows]), (0, [0, 0, 0, 0]), rows)
        poly = (self.layers['poly']['gds_layer'], self.layers['poly']['purposes']['drawing'])
        merged = {}
        for (winds, swap), row, report, path in zip(cases, rows, reports, files, strict=True):
            with self.subTest(winds=winds, swap=swap):
                self.assertIsNone(row['error'], row)
                self.assertNotIn('PRJ.POLYRES.1', self.markers(report), row)
                # PRJ.DENSITY.1 is the one warning a coupon this small always carries; it does not fail the run.
                self.assertLessEqual(self.markers(report), {'PRJ.DENSITY.1'}, row)
                layout = self.db.Layout()
                layout.read(str(path))
                shapes = layout.top_cell().shapes(layout.layer(*poly))
                counts = sorted(s.polygon.num_points() for s in shapes.each())
                self.assertEqual(counts, [4, 4, 4 * winds], counts)
                merged[winds, swap] = self.db.Region(shapes).merged()
        for swap in (False, True):
            self.assertTrue((merged[1, swap] ^ merged[2, swap]).is_empty())

    def test_polyres_pcell_with_short_jogged_lead_keeps_passing(self):
        from generators.pcells import res_poly

        pcell = res_poly(W=200, L=1000, kit_version=(6, 0))
        poly = (self.layers['poly']['gds_layer'], self.layers['poly']['purposes']['drawing'])
        files = []
        for depth in (100, 137.5, 140, 145):
            for turn in (0, 1):
                layout = self.db.Layout()
                layout.dbu = 0.0005
                top = layout.create_cell('TOP')
                swap = self.db.Trans(turn, False, 0, 0)
                for r in pcell.rectangles:
                    box = [int(v) for v in (r.x1, r.y1, r.x2, r.y2)]
                    if (r.layer, r.datatype) == poly:
                        box[0] = 0 if box[0] < 0 else box[0]
                        box[2] = 2000 if box[2] > 2000 else box[2]
                    top.shapes(layout.layer(r.layer, r.datatype)).insert(self.db.Box(*box).transformed(swap))
                for x1, x2 in ((-round(depth * 2), 0), (2000, 2000 + round(depth * 2))):
                    top.shapes(layout.layer(*poly)).insert(self.db.Box(x1, -1000, x2, 390).transformed(swap))
                files.append(self.base / f'jog-{depth}-{turn}.gds')
                layout.write(str(files[-1]))
        code, rows, reports = self.batch('jog', files)
        for row, report in zip(rows, reports):
            self.assertNotIn('PRJ.POLYRES.1', self.markers(report), row)

    def test_polyres_pcell_with_wider_mask_keeps_passing(self):
        from generators.pcells import res_poly

        pcell = res_poly(W=200, L=1000, kit_version=(6, 0))
        files = []
        for name, spread in (('standard', 0), ('wide', 840)):
            layout = self.db.Layout()
            layout.dbu = 0.0005
            top = layout.create_cell('TOP')
            for r in pcell.rectangles:
                box = self.db.Box(int(r.x1), int(r.y1), int(r.x2), int(r.y2))
                if (r.layer, r.datatype) == (self.layers['polyres']['gds_layer'], self.layers['polyres']['purposes']['drawing']):
                    box = box.enlarged(0, spread)
                top.shapes(layout.layer(r.layer, r.datatype)).insert(box)
            files.append(self.base / f'{name}.gds')
            layout.write(str(files[-1]))
        code, rows, reports = self.batch('pcell', files)
        self.assertEqual((code, [row['returncode'] for row in rows]), (0, [0, 0]), rows)
        self.assertTrue(all('PRJ.POLYRES.1' not in self.markers(report) for report in reports))

    def stream_layout(self, name, *, siblings=False, magnify=False):
        from tests.test_thkox_drc import nominal

        layout = self.db.Layout()
        layout.dbu = 0.0005
        top, leaf = layout.create_cell('IO'), layout.create_cell('IO_DEVICE')
        for layer, points in nominal()[0]:
            row = self.layers[layer]
            leaf.shapes(layout.layer(row['gds_layer'], row['purposes']['drawing'])).insert(
                self.db.Polygon([self.db.Point(x, y) for x, y in points]))
        top.insert(self.db.CellInstArray(leaf.cell_index(), self.db.Trans()))
        oxide = layout.layer(self.layers['thkox']['gds_layer'], self.layers['thkox']['purposes']['drawing'])
        if siblings or magnify:
            child = layout.create_cell('EXTRA_OXIDE')
            child.shapes(oxide).insert(self.db.Box(0, 0, 8000, 8000))
        if siblings:
            layout.create_cell('UNSELECTED').insert(
                self.db.CellInstArray(child.cell_index(), self.db.ICplxTrans(1.5, 0, False, 0, 0)))
            layout.create_cell('OPEN_SIBLING').shapes(oxide).insert(self.db.Box(0, 0, 8000, 8000))
        if magnify:
            top.insert(self.db.CellInstArray(child.cell_index(), self.db.ICplxTrans(1.5, 0, False, 20000, 0)))
        path = self.base / name
        layout.write(str(path))
        return path

    @staticmethod
    def edit_records(data, change):
        """Rewrite GDS records; change(kind, record bytes, cell) returns replacement bytes."""
        out, offset, cell = bytearray(), 0, None
        while offset < len(data):
            length, kind = int.from_bytes(data[offset:offset + 2], 'big'), data[offset + 2]
            record = data[offset:offset + length]
            if kind == 0x06:
                cell = record[4:].rstrip(b'\0').decode()
            out += change(kind, record, cell)
            offset += length
        return bytes(out)

    def test_thkox7_audits_original_stream_of_selected_hierarchy(self):
        clean, siblings = self.stream_layout('clean.gds'), self.stream_layout('siblings.gds', siblings=True)
        magnified = self.stream_layout('magnified.gds', magnify=True)
        converted = {}
        for name, path in (('clean', clean), ('siblings', siblings), ('magnified', magnified)):
            layout = self.db.Layout()
            layout.read(str(path))
            converted[name] = self.base / f'{name}.oas'
            layout.write(str(converted[name]))

        def absolute_rotation(kind, record, _cell):
            # Add STRANS with the forbidden absolute-rotation bit after each SNAME.
            return record + (b'\x00\x06\x1a\x01\x00\x02' if kind == 0x12 else b'')

        def open_boundary(kind, record, cell):
            # An unclosed oxide BOUNDARY inside one cell only.
            if kind == 0x10 and cell == 'OPEN_SIBLING':
                return record[:-4] + (int.from_bytes(record[-4:], 'big', signed=True) + 2000).to_bytes(4, 'big', signed=True)
            return record

        absolute = self.base / 'absolute.gds'
        absolute.write_bytes(self.edit_records(clean.read_bytes(), absolute_rotation))
        open_sibling = self.base / 'open-sibling.gds'
        open_sibling.write_bytes(self.edit_records(siblings.read_bytes(), open_boundary))
        # Whole-stream conversions in one batch; each must name the status and the marker.
        code, rows, reports = self.batch('stream', [clean, converted['clean'], absolute, magnified, converted['magnified']])
        self.assertEqual([row['returncode'] for row in rows], [0, 0, 1, 1, 1], rows)
        self.assertEqual(['PRJ.THKOX.7' in self.markers(report) for report in reports], [False, False, True, True, True])
        for name, path, top, expected in (
                ('siblings', siblings, 'IO', False), ('siblings oasis', converted['siblings'], 'IO', False),
                ('open sibling is not selected', open_sibling, 'IO', False),
                ('open boundary is selected', open_sibling, 'OPEN_SIBLING', True),
                ('magnified oasis', converted['magnified'], 'IO', True),
                ('absolute rotation survives selection', absolute, 'IO', True)):
            with self.subTest(name):
                code, log = self.drc(path, '--top', top)
                self.assertEqual(code, int(expected), log)
                self.assertEqual('PRJ.THKOX.7: 1' in log, expected, log)
                self.assertEqual('DRC: 0 violations' in log, not expected, log)

    def test_thkox7_accepts_gzip_oasis_and_isolates_malformed_arrays(self):
        clean = self.stream_layout('clean.gds')
        oasis = self.base / 'clean.oas'
        layout = self.db.Layout()
        layout.read(str(clean))
        layout.write(str(oasis))
        compressed = []
        for path in (clean, oasis):
            compressed.append(Path(str(path) + '.gz'))
            compressed[-1].write_bytes(gzip.compress(path.read_bytes()))
        code, rows, reports = self.batch('gzip', [clean, oasis, *compressed])
        self.assertEqual([row['returncode'] for row in rows], [0] * 4, rows)
        self.assertEqual(['PRJ.THKOX.7' in self.markers(report) for report in reports], [False] * 4)
        for path in compressed:
            for extra in ([], ['--top', 'IO']):
                with self.subTest((path.name, extra)):
                    code, log = self.drc(path, *extra)
                    self.assertEqual(code, 0, log)
                    self.assertNotIn('PRJ.THKOX.7', log)
        # A cell holding an invalid array taints only the hierarchies that reach it.
        layout = self.db.Layout()
        layout.read(str(clean))
        sibling, leaf = layout.create_cell('SIBLING'), layout.create_cell('SIBLING_OXIDE')
        oxide = layout.layer(self.layers['thkox']['gds_layer'], self.layers['thkox']['purposes']['drawing'])
        leaf.shapes(oxide).insert(self.db.Box(0, 0, 8000, 8000))
        sibling.insert(self.db.CellInstArray(leaf.cell_index(), self.db.Trans(), self.db.Vector(10000, 0),
                                             self.db.Vector(0, 10000), 2, 2))
        valid = self.base / 'array.gds'
        layout.write(str(valid))
        for label, start in (('zero columns', 4), ('zero rows', 6)):
            def zero(kind, record, cell, start=start):
                return record[:start] + bytes(2) + record[start + 2:] if kind == 0x13 and cell == 'SIBLING' else record

            broken = self.base / f'{label.replace(" ", "-")}.gds'
            broken.write_bytes(self.edit_records(valid.read_bytes(), zero))
            self.assertNotEqual(valid.read_bytes(), broken.read_bytes())
            for path, top, expected in ((valid, 'IO', False), (broken, 'IO', False), (broken, 'SIBLING', True)):
                with self.subTest((label, path.name, top)):
                    code, log = self.drc(path, '--top', top)
                    self.assertEqual(('PRJ.THKOX.7:' in log, code == 1), (expected, expected), log)

    def test_thkox7_gzip_oasis_member_boundaries_and_truncation(self):
        # The OASIS signature may straddle gzip members; a truncated trailer is never certified.
        oasis = self.base / 'io.oas'
        layout = self.db.Layout()
        layout.read(str(self.stream_layout('io.gds')))
        layout.write(str(oasis))
        data = oasis.read_bytes()
        self.assertTrue(data.startswith(b'%SEMI-OASIS'))
        cases = [('one-member', gzip.compress(data), False), ('truncated-trailer', gzip.compress(data)[:-4], True)]
        cases += [(f'split-{cut}', gzip.compress(data[:cut]) + gzip.compress(data[cut:]), False) for cut in (5, 7, 11, 12)]
        paths = []
        for name, archive, _ in cases:
            paths.append(self.base / f'{name}.oas.gz')
            paths[-1].write_bytes(archive)
        code, rows, reports = self.batch('gzip-members', paths)
        for (name, _, bad), row, report in zip(cases, rows, reports):
            with self.subTest(('batch', name)):
                self.assertEqual((row['returncode'], 'PRJ.THKOX.7' in self.markers(report)), (int(bad), bad), row)
        for (name, _, bad), path in zip(cases, paths):
            for extra in ([], ['--top', 'IO']):
                with self.subTest((name, extra)):
                    code, log = self.drc(path, *extra)
                    self.assertEqual((code, 'PRJ.THKOX.7:' in log), (int(bad), bad), log)

    def test_batch_keeps_prior_reports_until_the_run_is_certain(self):
        layout = self.layout('input.gds', [])
        second = self.base / 'second.gds'
        second.write_bytes(layout.read_bytes())
        plain = self.base / 'plain-file'
        plain.write_text('not an executable\n')
        wrong = cli.validate_manifest()
        wrong['tools']['klayout']['application']['version'] = '0.0.0'
        prior = b'prior evidence'

        def attempt(name, application=None, *, second_layout=second, change=None, expected=(2, 2)):
            reports = [self.base / f'{name}-{i}.lyrdb' for i in range(2)]
            for report in reports:
                report.write_bytes(prior)
            manifest, summary = self.base / f'{name}.json', self.base / f'{name}-summary.json'
            manifest.write_text(json.dumps([dict(id=f'e{i}', layout=str(path), report=str(report))
                                            for i, (path, report) in enumerate(zip((layout, second_layout), reports))]))
            err = io.StringIO()
            with (change or contextlib.nullcontext()), contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
                code = cli.main(['--batch', str(manifest), '--summary', str(summary),
                                 '--klayout', str(application or self.klayout)])
            rows = json.loads(summary.read_text())
            self.assertEqual((code, [row['returncode'] for row in rows]), (max(expected), list(expected)), rows)
            return reports, rows

        for label, application, change, message in (
                ('missing', self.base / 'missing-klayout', None, 'KLayout application is missing'),
                ('plain file', plain, None, 'KLayout application could not run'),
                ('version', None, patch.object(cli, 'validate_manifest', return_value=wrong), 'KLayout version mismatch')):
            with self.subTest(label):
                reports, rows = attempt(label.replace(' ', '-'), application, change=change)
                self.assertEqual([report.read_bytes() for report in reports], [prior, prior])
                self.assertTrue(all(row['error'].startswith(message) for row in rows), rows)
        with self.subTest('unreadable second layout'):
            unreadable = self.base / 'unreadable.gds'
            unreadable.write_bytes(b'not a layout')
            reports, rows = attempt('unreadable', second_layout=unreadable, expected=(0, 2))
            self.assertNotEqual(reports[0].read_bytes(), prior)
            self.assertEqual(reports[1].read_bytes(), prior)
        with self.subTest('single mode keeps the report for an unknown top and for a plain-file application'):
            report = self.base / 'single.lyrdb'
            for application, extra in ((self.klayout, ['--top', 'NO_SUCH_CELL']), (str(plain), [])):
                report.write_bytes(prior)
                with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(['--klayout', application, '--layout', str(layout), '--report', str(report), *extra])
                self.assertEqual((code, report.read_bytes()), (2, prior))
