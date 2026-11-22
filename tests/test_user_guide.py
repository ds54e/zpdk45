# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check guide commands, relative links, generated pages and public vocabulary."""
from decimal import Decimal
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from checks import common
from checks.guide import check, pages
from checks.guide.check import (
    COUNTER_OUT, PHASE_BUDGETS, converter_code_control, finish_phase, shell_blocks,
    start_phase, verify_converter, verify_counter,
)
from docs.guide import generate_reference
from generators.digital.flow.choices import DIRECT_HOLD_MARGIN_NS, HOLD_MARGIN_NS
from generators.digital.library import read
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.generate import ALL_NAMES
from generators.io.cells import SPECS as IO_CELLS
from generators.io.frame import Frame
from generators.io.views import install as install_io
from tests.text_privacy import DNS_LABEL, HOST_CONTEXT, INTERNAL_HOST, IPV4_ADDRESS, ipv6_addresses

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT/'docs/guide'
RELEASE_NOTES = ROOT/'docs/release-notes.md'
FENCE = re.compile(
    r'^ {0,3}(?P<fence>(?P<marker>[`~])(?P=marker){2,})(?!(?P=marker))[^\n]*\n'
    r'.*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*(?=\n|\Z)|\Z)', re.M | re.S)
LINK = re.compile(
    r'\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+(?:"[^"\n]*"|\'[^\'\n]*\'))?\s*\)'
    r'|^ {0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|(\S+))', re.M
)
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


def command_count(shell):
    return len(shell.splitlines())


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
    text = FENCE.sub('', path.read_text(encoding='utf-8'))
    errors = []
    for fields in LINK.findall(text):
        url = next(field for field in fields if field)
        parts = urlsplit(url)
        if parts.scheme or parts.netloc or parts.path.startswith('/'):
            continue
        target = (path.parent/unquote(parts.path)).resolve() if parts.path else path
        if not target.exists() or (
                parts.fragment and target.suffix.lower() == '.md'
                and unquote(parts.fragment) not in anchors(target)):
            errors.append(url)
    return errors


def stale_pages(directory, expected):
    names = {path.name for path in directory.glob('*.md')}
    return sorted(names.symmetric_difference(expected) | {
        name for name in names & expected.keys()
        if (directory/name).read_bytes() != expected[name].encode('utf-8')
    })


class UserGuideTests(unittest.TestCase):
    def test_generated_reference_pages(self):
        self.assertEqual(stale_pages(ROOT/generate_reference.DIRECTORY, generate_reference.render()), [])

    def test_cell_catalog_covers_the_published_views(self):
        text = (GUIDE/'reference/standard-cells.md').read_text(encoding='utf-8')
        catalog, paths = text.split('\n## View files\n')
        rows = re.findall(r'^\| `(\w+)` \| .* \| ([^|]+) \|$', catalog, re.M)
        self.assertEqual(tuple(name for name, _ in rows), ALL_NAMES)
        mapping = dict(rows)
        for cell, behavior in (('TAPCELL_X1', 'Physical only'), ('FILL_X4', 'Physical only'),
                               ('TIELO', 'Explicit instance'), ('DLH_X1', 'Explicit instance'),
                               ('SDFF_X1', 'Explicit instance'), ('DFF_X1', 'Flip-flop mapping'),
                               ('DFFR_X2', 'Explicit instance'), ('MUX2_X1', 'Combinational mapping')):
            with self.subTest(cell=cell):
                self.assertEqual(mapping[cell], behavior)
        file = r'`([^`\n]+)`'
        files = re.findall(rf'^\| `(\w+)` \| {file} \| {file} \| {file} \|$', paths, re.M)
        self.assertEqual(files, [(name, f'gds/{name}.gds', f'lef/{name}.lef', f'cdl/{name}.cdl')
                                 for name in ALL_NAMES])
        self.assertEqual(set(re.findall(r'`liberty/([^`\n]+)`', paths)),
                         set(read(ROOT/'liberty').files.values()))

    def test_io_catalog_covers_the_installed_views_and_pins(self):
        text = (GUIDE/'reference/io-cells.md').read_text(encoding='utf-8')
        catalog, views = text.split('\n## View files\n')
        views = views.split('\n## Signal-pad simulations\n', 1)[0]
        rows = dict(re.findall(r'^\| `(IO_\w+)` \| (.+) \|$', catalog, re.M))
        self.assertEqual(rows.keys(), IO_CELLS.keys())
        self.assertIn('`VSS`, `VDD`, `ANA` | `ANA`', rows['IO_ANA'])
        self.assertIn('`dio_np` (`VSS` → `PAD`), `dio_pn` (`PAD` → `VDD`)', rows['IO_BIDIR'])
        self.assertIn('right and bottom joins', rows['IO_CORNER'])
        stated = set(re.findall(r'`((?:gds|lef|cdl|verilog)/[^`]+)`', views))
        with tempfile.TemporaryDirectory() as temporary:
            library = install_io(temporary)
            installed = {path.relative_to(library).as_posix() for path in library.glob('*/*')}
        self.assertEqual(stated, installed)

    def test_io_measurement_changes_make_the_catalog_stale(self):
        data = generate_reference.read_io_measurements(ROOT)
        name = 'io-cells.md'
        data['corners']['tt']['drivers']['IO_OUT']['delay_rise_ns'] += 0.1
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory/name).write_bytes((GUIDE/'reference'/name).read_bytes())
            self.assertEqual(stale_pages(directory, {name: generate_reference.io_page(ROOT, data)}), [name])

    def test_io_catalog_tracks_the_corner_rail_edges(self):
        rail_boxes = Frame.rail_boxes

        def mirrored_corner(frame, net, width, *, corner=False):
            boxes = rail_boxes(frame, net, width, corner=corner)
            if corner:
                return tuple((width-x2, y1, width-x1, y2) for x1, y1, x2, y2 in boxes)
            return boxes

        data = generate_reference.read_io_measurements(ROOT)
        with patch.object(Frame, 'rail_boxes', mirrored_corner):
            catalog = generate_reference.io_page(ROOT, data).split('\n## View files\n')[0]
        rows = dict(re.findall(r'^\| `(IO_\w+)` \| (.+) \|$', catalog, re.M))
        self.assertIn('`VSS`, `VDD` (left and bottom joins)', rows['IO_CORNER'])
        self.assertIn('`VSS`, `VDD` (left and right joins)', rows['IO_FILL_5'])

    def test_io_catalog_names_the_cell_with_no_clamp_precision(self):
        data = generate_reference.read_io_measurements(ROOT)
        clamps = data['corners']['tt']['clamps']
        clamps['IO_NEW'] = clamps['IO_IN']
        with self.assertRaisesRegex(ValueError, r'No clamp current precision for IO_NEW$'):
            generate_reference.io_measurement_lines(data)

    def test_layer_and_stack_references_link_to_notice(self):
        rendered = generate_reference.render()
        for name in ('layers.md', 'stack.md'):
            with self.subTest(page=name):
                self.assertIn('Source attribution is in [NOTICE](../../../NOTICE).',
                              rendered[name].split('\n|', 1)[0])

    def test_rule_reference_names_origins_without_line_numbers(self):
        rules = generate_reference.render()['rules.md']
        rule_data = json.loads((ROOT/'tech/rules.json').read_text(encoding='utf-8'))
        titles = {'ncsu-freepdk45-page': 'FreePDK45'}
        main_table = rules.split('\n## Missing rules', 1)[0]
        rows = [line[2:-2].split(' | ') for line in main_table.splitlines() if line.startswith('| `')]
        self.assertEqual(len(rows), len(rule_data['rules']))
        for row, rule in zip(rows, rule_data['rules']):
            with self.subTest(rule=rule['id']):
                self.assertEqual(row[0], f"`{rule['id']}`")
                provenance = rule['provenance']
                origin = titles[provenance['source']] if provenance['class'] == 'SOURCE' else 'project value'
                self.assertEqual(row[-1], origin)
        self.assertNotRegex(rules, r'\b(?:tech\.py|lydrc):\d+')
        self.assertIn('CONTACT.6 = 37.5 nm (OpenRAM technology file)', rules)
        self.assertIn('VIA2.1 = 65 nm (OpenRAM DRC deck, OpenRAM technology file)', rules)
        self.assertIn('METAL9.7 and METAL10.7 (500 nm tier, OpenRAM DRC deck)', rules)
        self.assertNotIn(') (OpenRAM DRC deck)', rules)
        self.assertIn('in the User Guide MetalTNG table', rules)

    def test_rule_reference_explains_untitled_sources(self):
        rule_data = json.loads((ROOT/'tech/rules.json').read_text(encoding='utf-8'))
        rule = rule_data['rules'][0]
        source = rule['provenance']['source']
        rules = generate_reference.rule_page({**rule_data, 'rules': [rule]}, {})
        self.assertIn(f' | {source} |\n', rules)
        self.assertIn('source identifiers', rules.split('| Rule |', 1)[0])
        self.assertIn('[NOTICE](../../../NOTICE)', rules.split('| Rule |', 1)[0])

    def test_stale_reference_control(self):
        expected = generate_reference.render()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name, text in expected.items():
                (directory/name).write_text(text, encoding='utf-8')
            self.assertEqual(stale_pages(directory, expected), [])
            (directory/'devices.md').write_text('# Stale table\n', encoding='utf-8')
            cells = directory/'standard-cells.md'
            cells.write_text('# Stale catalog\n', encoding='utf-8')
            self.assertEqual(stale_pages(directory, expected), ['devices.md', cells.name])

    def test_relative_links(self):
        for path in sorted(markdown_files(ROOT)):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertEqual(broken_links(path), [])

    def test_release_notes_counts_match_status_and_published_liberty(self):
        notes = ' '.join(RELEASE_NOTES.read_text(encoding='utf-8').split())
        status = (ROOT/'docs/status.md').read_text(encoding='utf-8')
        table = next(block for block in status.split('\n\n') if block.startswith('| Covers |'))
        rows = [line.split('|', 4) for line in table.splitlines()[2:]]
        counts = {row[1].strip(): row[4] for row in rows}
        target_counts = counts['Reproduction of shipped transistor target measurements']
        extraction_counts = counts['Parasitic extraction coupons and analog SPICE netlists']
        liberty = json.loads((ROOT/'liberty/record.json').read_text(encoding='utf-8'))

        self.assertEqual(re.findall(r'\blists (\d+) checks\b', notes), [str(len(rows))])
        self.assertEqual(re.findall(r'\bhas (\d+) standard cells\b', notes),
                         [str(len(liberty['cell_set']['cells']))])
        self.assertEqual(re.findall(r'\btargets ([\d.]+) ps of estimated hold slack\. '
                                    r'The target is ([\d.]+) ps for direct\b', notes),
                         [(f'{HOLD_MARGIN_NS * 1000:g}', f'{DIRECT_HOLD_MARGIN_NS * 1000:g}')])
        measured, met, missed = re.search(
            r'\bmeasurements: (\d+); targets met: (\d+); known target misses: (\d+);',
            target_counts).groups()
        self.assertEqual(re.findall(r'\bmeet (\d+) of the (\d+) transistor target '
                                   r'measurements checked and miss (\d+)\b', notes),
                         [(met, measured, missed)])
        limits = (ROOT/'docs/limits.md').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'\bmeet (\d+) of (\d+) target rows\b', limits),
                         [(met, measured)])

        structures, failures = re.search(r'\bcoupons run: (\d+); passing: \d+; known failures: (\d+);',
                                         extraction_counts).groups()
        self.assertEqual(re.findall(r'\b(\d+) known failures among (\d+) extraction test structures\b',
                                    notes), [(failures, structures)])
        squares, excess, tolerance = re.search(
            r'\b(\d+)-square test wires the recorded excess is (\d+)%,\s+against the unchanged (\d+)%',
            limits).groups()
        self.assertEqual(re.findall(r'\bexcess on the (\d+)-square test wires is (\d+)% against a (\d+)%',
                                    notes), [(squares, excess, tolerance)])
        worst_wire_total = re.search(
            r'In the three-layer layouts, the corresponding worst errors\s+were \+(\d+)%', limits)[1]
        self.assertEqual(re.findall(r'\bwire capacitance totals up to (\d+)% too high\b', notes),
                         [worst_wire_total])

        comparisons = re.search(r'\b(\d+) seeded\s+delay and transition comparisons\b', limits)[1]
        largest, median = re.search(
            r'The largest relative difference is ([\d.]+)%\. The median is ([\d.]+)%', limits).groups()
        self.assertEqual(re.findall(r'\bIn (\d+) sampled comparisons between grid indices, '
                                    r'interpolated delay and transition values from the DC-start tables '
                                    r'differed from independent simulations by up to ([\d.]+)% '
                                    r'\(median ([\d.]+)%\)', notes),
                         [(comparisons, f'{float(largest):.1f}', f'{float(median):.2f}')])

        klayout_readme = (ROOT/'generators/klayout/README.md').read_text(encoding='utf-8')
        preview_cells = re.findall(
            r'\bThe v0\.5 preview fractional-N controller matched its CDL with '
            r'(\d{1,3}(?:,\d{3})*) synthesized cells\b', ' '.join(klayout_readme.split()))
        self.assertEqual(len(preview_cells), 1, 'Expected one v0.5 controller count in the KLayout README')
        self.assertEqual(re.findall(
            r'\b([\d,]+)-cell fractional-N controller layout from the v0\.5 preview\b', notes),
                         preview_cells)

        readme = (ROOT/'README.md').read_text(encoding='utf-8')
        all_targets = re.search(r'\b(\d+) target rows,', readme)[1]
        project_values = re.search(r'\bThe other (\d+) are project values\b', readme)[1]
        self.assertEqual(re.findall(r'\bmore than half of the (\d+) target rows are project values\b',
                                    notes), [all_targets])
        self.assertGreater(2 * int(project_values), int(all_targets))

    def test_transistor_limits_link_to_varactor_comparison(self):
        path = ROOT/'docs/limits.md'
        text = path.read_text(encoding='utf-8')
        transistor = text.split('## Checked transistor instances', 1)[1].split('## Library section selection', 1)[0]
        varactor = text.split('## MOS varactor', 1)[1]
        self.assertIn('[varactor comparison table](#comparison-with-pmos-gate-capacitance)', transistor)
        self.assertIn('### Comparison with pMOS gate capacitance', varactor)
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

    def test_shell_blocks_and_first_exercise_length(self):
        for filename in pages.PAGES:
            page = (GUIDE/filename).read_text(encoding='utf-8')
            found = pages.blocks(page, filename)
            if filename == 'first-exercise.md':
                self.assertLessEqual(sum(command_count(shell) for _, shell in found), 10)

    def test_counter_rejects_missing_limit_rows(self):
        page = (GUIDE/'digital-flow.md').read_text(encoding='utf-8')
        vcd = [
            '$scope module counter4 $end', '$var wire 1 ! clk $end',
            '$var wire 4 " q [3:0] $end', '$upscope $end', '$enddefinitions $end',
            '#0', '0!', 'b0000 "',
        ]
        for cycle in range(1, 21):
            vcd.extend((f'#{2*cycle-1}', '1!', f'b{cycle % 16:04b} "', f'#{2*cycle}', '0!'))
        rows = {
            'slew': 'q[0] 0.160 0.120 0.040 (MET)\n',
            'capacitance': 'q[0] 0.020 0.004 0.016 (MET)\n',
        }
        timing = ('SUMMARY max\nworst slack max 1.0\ntns max 0\n'
                  'SUMMARY min\nworst slack min 0.2\ntns min 0\n'
                  f'LIMIT_SLEW_BEGIN\n{rows["slew"]}LIMIT_SLEW_END\n'
                  f'LIMIT_CAPACITANCE_BEGIN\n{rows["capacitance"]}LIMIT_CAPACITANCE_END\n'
                  'TIMING_COMPLETE\n')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root/COUNTER_OUT
            output.mkdir(parents=True)
            (output/'count.vcd').write_text('\n'.join(vcd) + '\n', encoding='utf-8')
            (output/'merged.gds').write_bytes(b'fixture')
            (output/'flow.json').write_text('{}\n', encoding='utf-8')
            for corner in CORNERS:
                (output/f'timing-{corner}.log').write_text(timing, encoding='utf-8')
            self.assertEqual(verify_counter(root, page)['clock_edges'], 20)
            report = output/'timing-tt.log'
            for kind, row in rows.items():
                with self.subTest(kind=kind):
                    report.write_text(timing.replace(row, '', 1), encoding='utf-8')
                    with self.assertRaisesRegex(
                            AssertionError, r'^timing-tt\.log: missing measured slew or capacitance$'):
                        verify_counter(root, page)

    def test_own_design_uses_the_published_commands(self):
        index = (GUIDE/'README.md').read_text(encoding='utf-8')
        self.assertRegex(index, rf'\]\(digital-flow\.md\)\n- \[[^\]]+\]\({re.escape(pages.OWN_DESIGN)}\)')
        text = (GUIDE/pages.OWN_DESIGN).read_text(encoding='utf-8')
        commands = dict(pages.blocks(text, pages.OWN_DESIGN))
        for block, command in (('route', 'flow'), ('drc', 'drc'), ('lvs', 'lvs'), ('refusal', 'flow')):
            with self.subTest(block=block):
                self.assertIn(f'python tools/zpdk45_{command}.py ', commands[f'shift-register-{block}'])
        self.assertIn('module shift_register(', commands['shift-register-rtl'])
        self.assertIn('missing_register u_register', commands['shift-register-refusal'])

    def test_own_layout_is_linked_and_uses_the_public_commands(self):
        index = (GUIDE/'README.md').read_text(encoding='utf-8')
        self.assertRegex(' '.join(index.split()),
                         r'ngspice, Xschem and KLayout.*Yosys, OpenROAD and OpenSTA')
        for filename in ('README.md', 'analog-flow.md'):
            with self.subTest(page=filename):
                self.assertIn(f']({pages.OWN_LAYOUT})', (GUIDE/filename).read_text(encoding='utf-8'))
        text = (GUIDE/pages.OWN_LAYOUT).read_text(encoding='utf-8')
        commands = dict(pages.blocks(text, pages.OWN_LAYOUT))
        for label, tool in (('drc', 'drc'), ('lvs', 'lvs'), ('fill', 'fill'), ('extraction', 'pex')):
            self.assertIn(f'python tools/zpdk45_{tool}.py ', commands[f'own-layout-{label}'])
        self.assertIn('zpdk45_pcells.create(', commands['own-layout-draw'])
        self.assertIn('](../limits.md#parasitic-extraction)', text)

    def test_converter_guide_checks_the_printed_code(self):
        for filename in ('README.md', pages.PAD_RING):
            with self.subTest(page=filename):
                self.assertIn(f']({pages.CONVERTER})', (GUIDE/filename).read_text(encoding='utf-8'))
        text = (GUIDE/pages.CONVERTER).read_text(encoding='utf-8')
        [(label, command)] = pages.blocks(text, pages.CONVERTER)
        self.assertEqual(label, 'converter')
        self.assertIn('python examples/mixed/converter/simulate.py --vin 0.625', command)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            waveform = root/'build/converter/run-example/spice/converter.dat'
            waveform.parent.mkdir(parents=True)
            waveform.write_text('0 0.625 0.53\n', encoding='utf-8')
            log = f'synthesis: complete\nCode: 5\nDone edge: 6\nWaveform: {waveform}\n'
            sample = pages.one(re.compile(r'^```text\n(.*?)^```$', re.M | re.S), text)
            self.assertEqual(sample, log.replace(str(root), '/path/to/zpdk45'))
            self.assertEqual(verify_converter(root, text, log)['code'], 5)
            self.assertEqual(converter_code_control(root, text, log, root, 5),
                             'Converter printed code 5, guide states 6')

    def assert_example_sdc(self, text, path):
        number = rf'({pages.NUMBER})'
        prose = ' '.join(text.split())
        transition, load, output_delay = pages.one(
            rf'All three examples use a {number} ns clock transition, {number} pF on each output '
            rf'and {number} ns output delay\.', prose)
        period_claims = {
            'counter4': rf'The counter uses a {number} ns period and has no data inputs\.',
            'divider': rf'The divider also uses {number} ns,',
            'fracn': rf'The fractional-N controller uses {number} ns\.',
        }
        period = pages.one(period_claims[path.stem], prose)
        claims = {
            'create_clock': (period, rf'-name clk -period {number} \[get_ports clk\]'),
            'set_clock_transition': (transition, rf'{number} \[get_clocks clk\]'),
            'set_load': (load, rf'{number} \[all_outputs\]'),
            'set_output_delay': (output_delay, rf'{number} -clock clk \[all_outputs\]'),
        }
        # The shipped examples use one SDC command per line.
        commands = {}
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                name, *arguments = line.split()
                commands.setdefault(name, []).append(' '.join(arguments))
        if path.stem == 'divider':
            input_delay = pages.one(rf'with {number} ns input delay on its modulus bits and reset\.', prose)
            claims['set_input_delay'] = (input_delay, rf'{number} -clock clk \[get_ports {{n\[\*\] rst_n}}\]')
            self.assertIn('The divider times `clk_out` as data.', prose)
        elif path.stem == 'counter4':
            self.assertNotIn('set_input_delay', commands, path.name)
        if path.stem == 'fracn':
            self.assertIn('excludes paths from asynchronous pins to the first synchronizer stages with '
                          '`set_false_path`', prose)
            self.assertEqual(commands.get('set_false_path'),
                             ['-from [get_ports {rst_n serial_clk serial_in serial_cs_n}]'], path.name)
        for name, (expected, pattern) in claims.items():
            label = f'{path.name} {name}'
            arguments = commands.get(name, [])
            self.assertEqual(len(arguments), 1, label)
            match = re.fullmatch(pattern, arguments[0])
            self.assertIsNotNone(match, f'{label}: unexpected arguments {arguments[0]}')
            self.assertEqual(Decimal(match[1]), Decimal(expected), label)

    def test_own_design_sdc_values_match_the_examples(self):
        text = (GUIDE/pages.OWN_DESIGN).read_text(encoding='utf-8')
        for example in ('counter4', 'divider', 'fracn'):
            with self.subTest(example=example):
                self.assert_example_sdc(text, ROOT/f'examples/digital/{example}/{example}.sdc')

    def test_own_design_sdc_values_reject_wrong_input_delay(self):
        text = (GUIDE/pages.OWN_DESIGN).read_text(encoding='utf-8')
        wrong, changed = re.subn(rf'{pages.NUMBER}(?=\s+ns input delay on its modulus)',
                                 lambda match: str(Decimal(match[0]) + Decimal('0.1')), text)
        self.assertEqual(changed, 1)
        with self.assertRaisesRegex(AssertionError, r'divider\.sdc set_input_delay'):
            self.assert_example_sdc(wrong, ROOT/'examples/digital/divider/divider.sdc')

    def test_pad_ring_uses_the_installed_views_and_public_commands(self):
        index = (GUIDE/'README.md').read_text(encoding='utf-8')
        self.assertIn(f']({pages.PAD_RING})', index)
        self.assertIn('](reference/io-cells.md)', index)
        text = (GUIDE/pages.PAD_RING).read_text(encoding='utf-8')
        commands = dict(pages.blocks(text, pages.PAD_RING))
        self.assertIn('read_lef -library build/pdk/libs.ref/zpdk45_io/lef/zpdk45_io.lef',
                      commands['pad-ring-lef'])
        self.assertIn('from klayout import db', commands['pad-ring-build'])
        self.assertIn('python tools/zpdk45_drc.py ', commands['pad-ring-drc'])
        self.assertIn('python tools/zpdk45_lvs.py ', commands['pad-ring-lvs'])
        self.assertIn('--mixed-netlist build/pad-ring/ring.cdl', commands['pad-ring-lvs'])

    def test_install_checks_pinned_tools_before_building(self):
        page = (GUIDE/'install.md').read_text(encoding='utf-8')
        commands = dict(pages.blocks(page, 'install.md'))['install'].splitlines()
        self.assertIn('make tools-check', commands)
        self.assertIn('make pdk', commands)
        self.assertLess(commands.index('make tools-check'), commands.index('make pdk'))

    def test_each_guide_phase_rejects_a_block_over_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for phase in PHASE_BUDGETS:
                with self.subTest(phase=phase), patch.dict(PHASE_BUDGETS, {phase: 0.05}):
                    deadline = start_phase(phase)
                    message = rf'^Guide phase {phase} exceeded 0\.05 seconds\b'
                    with self.assertRaisesRegex(AssertionError, message):
                        shell_blocks([('slow-block', 'sleep 1\n')], root, root/f'{phase}-logs',
                                     root, deadline, phase=phase)
                    with self.assertRaisesRegex(AssertionError, message):
                        finish_phase(deadline, phase, {})

    def test_guide_run_assigns_each_page_its_phase_deadline(self):
        budgets = {'main': 0.01, 'own_design': 0.02, 'pad_ring': 0.03, 'converter': 0.04,
                   'own_layout': 0.05}
        calls = []

        def record_shell(blocks, source, logs, prefix, deadline, section_store=None, *, phase='main'):
            labels = tuple(label for label, _ in blocks)
            calls.append((labels, phase, deadline))
            logs.mkdir()
            outputs = {}
            if 'extraction' in labels:
                netlist = source/'build/ota-flow/ota5t-extracted.spice'
                netlist.parent.mkdir(parents=True, exist_ok=True)
                netlist.write_text('extracted netlist\n', encoding='utf-8')
                outputs['extraction'] = json.dumps(dict(
                    refusals=0, distinct_sections=1, net_totals_F={}, section_solves=1))
            for label in labels:
                (logs/(label+'.log')).write_text(outputs.get(label, ''), encoding='utf-8')

        verifier_results = {
            'verify_install': None,
            'verify_counter': None,
            'measure_id_vg': None,
            'verify_flow': None,
            'id_vg_controls': {},
            'extracted_frequency_control': None,
            'counter_slew_control': None,
            'verify_own_design': {'refusal': 'missing module'},
            'verify_pad_ring': None,
            'pad_ring_control': None,
            'verify_converter': {'code': 5},
            'converter_code_control': None,
            'verify_own_layout': None,
            'own_layout_label_control': None,
        }
        main_pages = ('install.md', 'first-exercise.md', 'analog-flow.md', 'digital-flow.md')
        expected_calls = [
            (tuple(label for page in main_pages for label in pages.PAGES[page]), 'main', 10.01),
            (('extraction',), 'main', 10.01),
            (pages.PAGES[pages.OWN_DESIGN], 'own_design', 20.02),
            (pages.PAGES[pages.PAD_RING], 'pad_ring', 30.03),
            (pages.PAGES[pages.CONVERTER], 'converter', 40.04),
            (pages.PAGES[pages.OWN_LAYOUT], 'own_layout', 50.05),
        ]
        failures = {
            None: None,
            'assertion': AssertionError('Converter check failed'),
            'key_error': KeyError('code'),
            'overrun': None,
        }
        for failure, error in failures.items():
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                calls.clear()
                work = Path(temporary)
                root = work/'checkout'
                guide = root/'docs/guide'
                shutil.copytree(GUIDE, guide)
                verifiers = {name: Mock(return_value=result.copy() if isinstance(result, dict) else result)
                             for name, result in verifier_results.items()}
                if error is not None:
                    verifiers['verify_converter'].side_effect = error
                converter_seconds = 0.045 if failure == 'overrun' else 0.02
                phase_seconds = {'main': 0.005, 'own_design': 0.01, 'pad_ring': 0.015,
                                 'converter': converter_seconds}
                times = [10, 10.005, 20, 20.01, 30, 30.015, 40, 40+converter_seconds]
                if failure is None:
                    phase_seconds['own_layout'] = 0.025
                    times.extend((50, 50.025))
                with (patch.multiple(check, ROOT=root, GUIDE=guide, **verifiers),
                      patch.object(check, 'shell_blocks', autospec=True, side_effect=record_shell),
                      patch.object(check, 'time') as clock,
                      patch.dict(PHASE_BUDGETS, budgets, clear=True)):
                    clock.monotonic.side_effect = times
                    if failure is None:
                        result = check.run(work)
                    else:
                        out = work/'result.json'
                        crashed = failure == 'key_error'
                        with (patch.object(common, 'BUILD', work/'checks'),
                              patch.object(sys, 'argv', ['guide', '--out', str(out)]),
                              patch('builtins.print')):
                            self.assertEqual(common.main('guide', check.run), 2 if crashed else 1)
                        work = work/'checks/guide'
                        result = json.loads(out.read_text())
                        self.assertEqual(result['status'], 'could not run' if crashed else 'fail')
                        reason = str(error) if error is not None else 'Guide phase converter exceeded 0.04 seconds'
                        self.assertEqual(result['error'].split(';', 1)[0], reason)

                expected_phases = {
                    phase: {'wall_seconds': seconds, 'budget_seconds': budgets[phase]}
                    for phase, seconds in phase_seconds.items()
                }
                if failure is not None:
                    expected_phases['converter']['failed'] = True
                if failure != 'key_error':
                    self.assertEqual(result['measurements']['phases'], expected_phases)
                measurements = json.loads((work/'measurements.json').read_text())
                self.assertEqual(measurements['phases'], expected_phases)
                self.assertEqual(calls, expected_calls if failure is None else expected_calls[:-1])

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
