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
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tools import zpdk45_drc as cli

class CLITest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layout = self.base / 'input.gds'
        self.layout.write_bytes(b'fake geometry')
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
        self.assertEqual(self.layout.read_bytes(), b'fake geometry')

    def test_two_violations(self):
        code, text = self.call_with_stub(self.xml('METAL1.1', 2))
        self.assertEqual(code, 1)
        self.assertIn('METAL1.1: 2', text)

    def test_clean(self):
        xml = self.xml()
        self.assertEqual(self.call_with_stub(xml)[0], 0)
        self.assertEqual(self.report.read_text(), xml)
        self.assertEqual(self.layout.read_bytes(), b'fake geometry')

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
        self.assertEqual(self.layout.read_bytes(), b'fake geometry')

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

