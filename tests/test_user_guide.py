# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check guide commands, relative links, generated pages and public vocabulary."""
import ast
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from generators.klayout import netlist_ref, release
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from checks import common, run_all
from checks.guide import check, pages
from checks.guide.check import (
    COUNTER_OUT, PHASE_BUDGETS, converter_code_control, converter_done_edge_control,
    finish_phase, shell_blocks, start_phase, verify_converter, verify_counter,
)
from docs.guide import generate_reference
from docs.guide.links import FENCE, relative_links
from generators.digital.flow.choices import DIRECT_HOLD_MARGIN_NS, HOLD_MARGIN_NS
from generators.digital.library import read
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.generate import ALL_NAMES
from generators.io.cells import SPECS as IO_CELLS
from generators.io.frame import Frame
from generators.io.views import install as install_io
from generators.pcells.contracts import load_contracts
from models.fit import limits
from models.fit.limits import selected_loaded_range
from tests.text_privacy import DNS_LABEL, HOST_CONTEXT, INTERNAL_HOST, IPV4_ADDRESS, ipv6_addresses
from tests.hvt_fit_fixture import assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree
from tools.zpdk45_lvs import mixed_reference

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
    errors = []
    for url, target, fragment in relative_links(path, path.read_text(encoding='utf-8')):
        if not target.exists() or (
                fragment and target.suffix.lower() == '.md' and fragment not in anchors(target)):
            errors.append(url)
    return errors


def stale_pages(directory, expected):
    names = {path.name for path in directory.glob('*.md')}
    return sorted(names.symmetric_difference(expected) | {
        name for name in names & expected.keys()
        if (directory/name).read_bytes() != expected[name].encode('utf-8')
    })


class ThickOxideReleaseGuideTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('tech', 'devices', 'docs'):
            shutil.copytree(ROOT/name, self.root/name)
        for name in ('checks', 'models', 'generators', 'examples', 'liberty', 'sources', 'sram', 'env', 'NOTICE'):
            (self.root/name).symlink_to(ROOT/name)

    def select(self, version):
        path = self.root/'tech/kit.json'
        config = release.read(path)
        config['version'] = version
        if version in ('1.2', '1.3'):
            config['selectable_versions'] = ['1.2', '1.3']
        path.write_text(json.dumps(config), encoding='utf-8')

    def render(self):
        paths = {'docs/limits.md': limits.render(self.root)}
        references = generate_reference.render(self.root)
        paths.update({f'{generate_reference.DIRECTORY}/{name}': references[name]
                      for name in ('devices.md', 'models.md')})
        return paths

    def assert_ac_claims(self, pages, *, selected):
        page = pages['docs/limits.md']
        heading = '### Thick-oxide loaded AC in release 1.3\n'
        ac_links = (limits.THKOX_AC_ANCHOR, limits.THKOX_BANK_ANCHOR)
        if not selected:
            for path, text in pages.items():
                self.assertFalse(any(claim in text for claim in (
                    heading, *ac_links, '25 °C (loaded AC)', '7,680 installed loaded AC',
                    '+0.582 V', '−0.542 V',
                )), f'AC supplement is absent or deferred in {path}')
            self.assertIn('Small-signal (AC) behavior, capacitances, noise', page)
            return
        self.assertIn(heading, page, 'AC supplement is selected')
        section = page.split(heading, 1)[1].split('\n## ', 1)[0]
        prose = ' '.join(section.split())
        qualification = re.search(r'Qualification of .*? is at (.*?) only,', prose)
        self.assertIsNotNone(qualification, 'qualified temperatures must be explicit')
        self.assertEqual(qualification[1], '**25 °C (loaded AC)** and **27 °C (DC)**',
                         'qualified temperatures are 25 °C loaded AC and 27 °C DC')
        bank = re.search(r'conducted \*\*\+(\d+) µA for the bank\*\* and \*\*\+(\d+) µA per unit\*\*', prose)
        self.assertIsNotNone(bank, 'bank and per-unit drain current must be explicit')
        self.assertEqual(int(bank[1]), 3000, 'bank drain current must be +3000 µA')
        self.assertEqual(int(bank[2]), 250, 'per-unit drain current must be +250 µA')
        for path, text in pages.items():
            for anchor in ac_links:
                self.assertIn(anchor, text, path)

    def test_12_keeps_the_historical_render(self):
        self.select('1.2')
        pages = self.render()
        self.assertEqual(pages, self.render())
        self.assert_ac_claims(pages, selected=False)
        for path, text in pages.items():
            with self.subTest(path=path):
                self.assertIn('+0.509 V for nMOS and −0.501 V', text)
                if release.kit_version(ROOT/'tech') == (1, 2):
                    self.assertEqual(text.encode('utf-8'), (ROOT/path).read_bytes())

    def test_13_renders_checked_scope_and_resolving_links(self):
        self.select('1.3')
        pages = self.render()
        self.assertEqual(pages, self.render())
        self.assert_ac_claims(pages, selected=True)
        for path, text in pages.items():
            output = self.root/path
            output.write_text(text, encoding='utf-8')
            self.assertEqual(broken_links(output), [])
            self.assertIn('+0.582 V for nMOS and −0.542 V', text)
        section = pages['docs/limits.md'].split('### Thick-oxide loaded AC in release 1.3\n', 1)[1]
        prose = ' '.join(section.split())
        for phrase in (
            '`tt`', 'guarded units allow `W` from 1000 to 1250 nm on a 2.5 nm grid',
            '`L` of 180 nm or 1800 nm, `NF=1` and `M=1`', '1010 nm and 1107.5 nm',
            '500 Ω ∥ 1 pF', 'two 500 Ω arms and a 100 Ω differential termination',
            '`tied`, `separate` | 0 | +0.10, +0.90, +1.80',
            '`separate` | −0.75 | −0.10, −0.90', '100 kHz, 300 kHz and 1 MHz',
            '`V_GB = +1.75 V` for nMOS or `−1.75 V` for pMOS',
            '±40% | 20 nS', '±50% | 10 nS', '±35% | 0.02 fF', '±45% | 0.02 fF', '±40% | 0.02 fF',
            'The on-state body reading can include channel charge below saturation',
            '1,920 per polarity and temperature', '138 of 138 nominal DC evaluations passed',
            '`|residual| ≤ 1.05`', 'exactly 18 `gds` rows', '6 of 3,360', '12 of 3,360',
            '+1.030512', '+1.025716', '+1.003725', 'Every other observable and unlisted row',
            'no temperature sweep, process corners or mismatch',
            '85 °C gives 43% of its 27 °C current magnitude with no simulator warning',
            'zero near 98.5 °C', 'at 99 °C', 'N = 12',
            '| 25 °C loaded AC | +1.558 V | 0.192 V |',
            '| 27 °C separately re-biased holdout | +1.564 V | 0.186 V |',
            'negative `Cgs`', '`V_GS = V_SB = V_DS = 0 V`',
            '−0.71 fF for nMOS and −0.31 fF for pMOS',
            'At `V_DS = 0 V`, `Cgs` stays negative through weak inversion up to '
            '`|V_GS|` ≈ 0.48 V for nMOS and 0.31 V for pMOS',
            '−1.36 fF at `|V_GS| = 0.26 V` for nMOS and −0.50 fF at `|V_GS| = 0.16 V` for pMOS',
            'At `|V_DS| = 20 mV`, `Cgs` is positive for both devices from `|V_GS| = 0` to 0.48 V',
            "the bank's junction `Cdb` is 4.34 fF",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prose)
        self.assertNotRegex(prose, r'(?i)(?:85\s*°C.{0,20}\bceiling\b|\bceil(?:ing)?\b.{0,20}85\s*°C)')

    def test_wrong_current_and_temperature_claims_are_detected(self):
        self.select('1.3')
        pages = self.render()
        path = 'docs/limits.md'
        for old, new, message in (
            ('+250 µA per unit', '+3000 µA per unit', 'per-unit drain current'),
            ('25 °C (loaded AC)', '85 °C (loaded AC)', 'qualified temperatures'),
        ):
            with self.subTest(claim=message), self.assertRaisesRegex(AssertionError, message):
                self.assert_ac_claims(dict(pages, **{path: pages[path].replace(old, new)}), selected=True)
        self.assert_ac_claims(pages, selected=True)

    def test_absent_and_deferred_ac_use_historical_guidance(self):
        self.select('1.3')
        selected = self.render()
        path = self.root/release.AC_RANGE
        original = path.read_bytes()
        path.unlink()
        absent = self.render()
        self.assert_ac_claims(absent, selected=False)
        config_path = self.root/'tech/kit.json'
        config = release.read(config_path)
        group = next(group for group in config['components'] if group.get('range_data') == release.AC_RANGE)
        group['release'] = '1.4'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        path.write_text(json.dumps(dict(json.loads(original), release='1.4')), encoding='utf-8')
        deferred = self.render()
        self.assertEqual(absent, deferred)
        for pages in (absent, deferred):
            output = 'docs/guide/reference/models.md'
            with self.assertRaisesRegex(AssertionError, 'AC supplement is absent or deferred'):
                self.assert_ac_claims(dict(pages, **{output: selected[output]}), selected=False)
            self.assert_ac_claims(pages, selected=False)
        group['release'] = '1.3'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        path.write_bytes(original)
        self.assertEqual(self.render(), selected)


def python_tool_prefix(root):
    prefix = root/'tool-prefix'
    (prefix/'bin').mkdir(parents=True)
    (prefix/'bin/python').symlink_to(sys.executable)
    return prefix


def section_code_blocks(text, heading, language):
    # Keep offsets while hiding any heading-like lines inside code fences.
    prose = FENCE.sub(lambda fence: ' ' * len(fence[0]), text)
    sections = list(re.finditer(
        rf'^##[ \t]+{re.escape(heading)}[ \t]*\n(.*?)(?=^##[ \t]+|\Z)', prose, re.M | re.S))
    if len(sections) != 1:
        raise AssertionError(f'Expected one guide section headed {heading!r}')
    for fence in FENCE.finditer(text, *sections[0].span(1)):
        opener, *lines = fence[0].splitlines(keepends=True)
        if opener.strip().removeprefix(fence['fence']).strip() == language:
            closing = lines[-1].strip() if lines else ''
            if not closing.startswith(fence['fence']) or closing.strip(fence['marker']):
                raise AssertionError(f'Unclosed {language} block under {heading!r}')
            yield ''.join(lines[:-1])


def separate_nmos_placement(text):
    placements = []
    for block in section_code_blocks(text, 'nfet_thkox', 'python'):
        for statement in ast.parse(block).body:
            match statement:
                case ast.Assign(
                    targets=[ast.Name(id='unit')],
                    value=ast.Call(
                        func=ast.Attribute(value=ast.Name(id='zpdk45_pcells'), attr='create'),
                        args=[ast.Name(id='layout'), ast.Constant(value='nfet_thkox'),
                              ast.Call(func=ast.Name(id='dict'), args=[], keywords=keywords)],
                        keywords=[],
                    ),
                ):
                    arguments = {keyword.arg: keyword.value for keyword in keywords}
                    body = arguments.pop('body', None)
                    if not isinstance(body, ast.Constant) or body.value != 'separate':
                        continue
                    if len(keywords) != 5 or arguments.keys() != {'W', 'L', 'NF', 'M'}:
                        raise AssertionError('The separate-body placement must give W, L, NF and M')
                    values = {name: ast.literal_eval(node) for name, node in arguments.items()}
                    if any(type(value) not in (int, float) for value in values.values()):
                        raise AssertionError('The placement dimensions and counts must be numeric literals')
                    placements.append(dict(device='nfet_thkox',
                                           **{name: Decimal(str(value)) for name, value in values.items()}))
    if len(placements) != 1:
        raise AssertionError('Expected one separate-body nMOS placement in reference/devices.md')
    return placements[0]


def io_placement_differences(placement, unit):
    resolved = dict(device=unit['device'], **unit['parameters'])
    return [
        f"{field}{' (nm)' if field in ('W', 'L') else ''}: "
        f"placement={placement[field]}, CDL={resolved[field]}"
        for field in ('device', 'W', 'L', 'NF', 'M')
        if placement[field] != resolved[field]
    ]


def replace_cdl_parameter(cdl, field, value):
    edited, count = re.subn(rf"(?<!\S){field}=(?:'[^']*'|\S+)", f'{field}={value}', cdl, flags=re.I)
    if count != 1:
        raise AssertionError(f'Expected one CDL assignment for {field}, found {count}')
    return edited


class UserGuideTests(unittest.TestCase):
    def test_named_register_output_alias_diagnostic(self):
        own_design = (GUIDE/'own-digital-design.md').read_text(encoding='utf-8')
        libre_lane = (GUIDE/'librelane.md').read_text(encoding='utf-8')
        duplicate_outputs, = (line for line in own_design.splitlines()
                              if line.startswith('| Two top-level outputs wired to the same bit |'))
        native_alias, = (line for line in own_design.splitlines()
                         if line.startswith('| One top-level output aliases a named register |'))
        lane_alias, = (paragraph for paragraph in libre_lane.split('\n\n')
                       if paragraph.startswith('One top-level output can trigger'))
        assignment = '`assign carry = carry_q;`'
        diagnostic = '`Synthesized connectivity changed`'
        for example in (native_alias, lane_alias):
            self.assertIn(assignment, example)
            self.assertIn(diagnostic, example)
        self.assertIn('`merge.log`', native_alias)
        self.assertIn(diagnostic, duplicate_outputs)
        self.assertNotIn(assignment, duplicate_outputs)

    def test_generated_reference_pages(self):
        self.assertEqual(stale_pages(ROOT/generate_reference.DIRECTORY, generate_reference.render()), [])

    def test_mos_reference_descriptions_name_their_threshold_family(self):
        devices = generate_reference.render()['devices.md']
        labels = {'svt': 'standard-vt', 'hvt': 'high-threshold'}
        for name, contract in load_contracts(ROOT).items():
            with self.subTest(device=name):
                section = devices.split(f'\n## {name}\n\n', 1)[1]
                description = section.split('\n\n', 1)[0].casefold()
                family = contract['threshold']
                for other_family in labels.keys() - {family}:
                    self.assertNotIn(labels[other_family], description)
                self.assertIn(labels[family], description)
                if family == 'hvt':
                    self.assertIn(f"`{contract['core']}`", description)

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

    def test_rule_reference_distinguishes_marker_coverage(self):
        rules = generate_reference.render()['rules.md']
        coverage, omitted = rules.split('\n## Rules ZPDK45 leaves out\n', 1)
        if release.kit_version(ROOT/'tech') == (1, 1):
            self.assertIn('high-threshold marker rules (`PRJ.VTH.*`) in `tech/hvt.json`', coverage)
        else:
            self.assertIn('[high-threshold marker rules](../../../tech/hvt.json)\n(`PRJ.VTH.*`)', coverage)
        self.assertEqual('[thick-oxide marker rules](../../../tech/thkox.json) (`PRJ.THKOX.*`)' in coverage,
                         release.includes('devices/thkox'))
        self.assertNotRegex(omitted, r'(?i)\b(?:vth|thkox)\b|high-threshold|thick-oxide')

    def test_rule_reference_marks_superseded_threshold_rule(self):
        def check_row(rules):
            row = next(line for line in rules.splitlines() if line.startswith('| `PRJ.VTG.1` |'))
            self.assertEqual(row.split('|')[4].strip(), 'Superseded by `PRJ.VT.1`')

        check_row(generate_reference.render()['rules.md'])
        base = json.loads((ROOT/'tech/rules.json').read_text(encoding='utf-8'))
        extensions = json.loads((ROOT/'tech/hvt.json').read_text(encoding='utf-8'))['rules']
        next(rule for rule in extensions if rule['id'] == 'PRJ.VT.1').pop('supersedes')
        with self.assertRaisesRegex(AssertionError, 'Superseded by'):
            check_row(generate_reference.rule_page(base, {}, extensions=extensions))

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

    def test_thick_oxide_overviews_follow_the_selected_device_reference(self):
        overview = ROOT/'devices/README.md'
        pages = [(overview, overview.read_text(encoding='utf-8'),
                  ('The thick-oxide pair has', 'The KLayout layout cells'))]
        notes = RELEASE_NOTES.read_text(encoding='utf-8')
        release_12 = re.search(
            r'^##[ \t]+1\.2(?=[ \t]|$)[^\n]*\n(.*?)(?=^##[ \t]+|\Z)',
            notes, re.M | re.S)
        if release.kit_version(ROOT/'tech') == (1, 1):
            self.assertIsNone(release_12)
            for target in ('guide/thick-oxide.md', '../devices/thkox/loaded_range.json',
                           'guide/reference/devices.md#nfet_thkox', 'guide/reference/devices.md#pfet_thkox'):
                self.assertNotIn(f']({target})', notes)
        else:
            self.assertIsNotNone(release_12, 'Missing 1.2 release notes')
            pages.append((RELEASE_NOTES, release_12[1], ('The kit adds two guarded thick-oxide transistor models',)))
        conditional = ('If the device reference lists separate-body placement, '
                       'you can wire the source and body independently.')
        allowed_sentences = {
            conditional,
            'The KLayout layout cells strap the source to the local body tap in the default tied placement.',
            'Tie S and B to the same rail for the unloaded checks.',
            'The loaded DC declaration gives the limits for simulating a source away from its rail '
            'with the body still on its rail.',
            'Within the stated reverse source-to-body voltage ranges, the sweeps checked only the '
            'direction and monotonicity of the threshold shift, the sign of the body current and '
            'an upper bound on its magnitude.',
            "The simulator's minimum conductance sets the body current seen in these sweeps.",
            'Body-effect values are unfitted BSIM4 defaults.',
            'Mixed layout-versus-schematic comparison (LVS) compares saved masks with four-pin CDL '
            'in drain, gate, source and body order.',
            'Routed LVS and parasitic extraction (PEX) refuse thick-oxide layouts whatever the body placement.',
        }
        wiring_terms = re.compile(
            r'\b(?:S|B|(?i:sources?|bod(?:y|ies)|nets?|rails?|strap(?:s|ped|ping)?|tie[sd]?|tying|'
            r'wire[sd]?|wiring|taps?|separat\w*|independen\w*|untied|unstrapped))\b')

        def sentences(paragraph):
            return re.split(r'(?<=[.!?]) ', ' '.join(paragraph.split()))

        def unapproved_wiring(paragraph):
            return [sentence for sentence in sentences(paragraph)
                    if wiring_terms.search(sentence) and sentence not in allowed_sentences]

        for path, text, starts in pages:
            with self.subTest(page=path.relative_to(ROOT)):
                links = set()
                for url in re.findall(r'(?<![\\!])\[[^\[\]\n]+\]\(([^\s()]+)\)', text):
                    parts = urlsplit(url)
                    if not parts.scheme and not parts.netloc:
                        target = (path.parent/unquote(parts.path)).resolve()
                        links.add((target, parts.fragment))
                self.assertEqual({
                    (GUIDE/'reference/devices.md', 'nfet_thkox'),
                    (GUIDE/'reference/devices.md', 'pfet_thkox'),
                    (GUIDE/'thick-oxide.md', ''),
                    (ROOT/'docs/limits.md', 'thick-oxide-transistors'),
                    (ROOT/'devices/thkox/loaded_range.json', ''),
                } - links, set())
                paragraphs = [' '.join(paragraph.split())
                              for paragraph in re.split(r'\n[ \t]*\n', text)]
                thick_oxide = []
                for start in starts:
                    matching = [paragraph for paragraph in paragraphs if paragraph.startswith(start)]
                    self.assertEqual(len(matching), 1, f'Expected one paragraph starting with {start!r}')
                    thick_oxide.extend(matching)

                prose = ' '.join(thick_oxide)
                self.assertIn('default tied placement', prose)
                self.assertEqual(sum(sentences(paragraph).count(conditional) for paragraph in thick_oxide), 1)
                for paragraph in thick_oxide:
                    self.assertEqual(unapproved_wiring(paragraph), [])
                control = 'Wire S to one net and B to another.'
                self.assertEqual(unapproved_wiring(thick_oxide[-1] + '\n' + control), [control])
                self.assertIn('saved masks with four-pin CDL', prose)
                self.assertIn('Routed LVS and parasitic extraction (PEX) refuse thick-oxide layouts '
                              'whatever the body placement.', prose)
                self.assertIn('a resistive load with a 0 V or 1 V latch input', prose)

    def test_release_notes_counts_match_status_and_published_liberty(self):
        notes = ' '.join(RELEASE_NOTES.read_text(encoding='utf-8').split())
        historical = (ROOT/'tests/fixtures/release-notes-checks.md').read_text()
        rows = [line for line in historical.splitlines() if line.startswith('- ')]
        self.assertEqual(len(set(rows)), len(rows))
        targets = json.loads((ROOT/'checks/models/tt_targets.expected.json').read_bytes())
        extraction = json.loads((ROOT/'checks/pex/expected.json').read_bytes())['coupons']
        liberty = json.loads((ROOT/'liberty/record.json').read_text(encoding='utf-8'))

        self.assertEqual(re.findall(r'\blists (\d+) checks\b', notes), [str(len(rows))])
        self.assertEqual(re.findall(r'\bhas (\d+) standard cells\b', notes),
                         [str(len(liberty['cell_set']['cells']))])
        self.assertEqual(re.findall(r'\btargets ([\d.]+) ps of estimated hold slack\. '
                                    r'The target is ([\d.]+) ps for direct\b', notes),
                         [(f'{HOLD_MARGIN_NS * 1000:g}', f'{DIRECT_HOLD_MARGIN_NS * 1000:g}')])
        measured = str(len(targets['rows']))
        met, missed = str(targets['pass_count']), str(targets['fail_count'])
        self.assertEqual(re.findall(r'\bmeet (\d+) of the (\d+) transistor target '
                                   r'measurements checked and miss (\d+)\b', notes),
                         [(met, measured, missed)])
        limits = (ROOT/'docs/limits.md').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'\bmeet (\d+) of (\d+) target rows\b', limits),
                         [(met, measured)])

        structures = str(sum(row['verdict'] in ('PASS', 'FAIL') for row in extraction))
        failures = str(sum(row['verdict'] == 'FAIL' for row in extraction))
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
        all_targets = re.search(r'\b(\d+) standard-threshold target rows,', readme)[1]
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

    def test_spice_commands_use_the_selected_kit_before_simulation(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            kit = source/'installed/renamed-kit'
            deck = kit/check.ID_VG_DECK
            deck.parent.mkdir(parents=True)
            deck.touch()
            prefix = source/'tools'
            (prefix/'bin').mkdir(parents=True)
            stub = prefix/'bin/ngspice'
            stub.write_text('#!/bin/bash\ndeck=${!#}\ntest -f "$deck" || exit 1\n'
                            'case "$deck" in\n'
                            '  build/own-layout/*.cir)\n'
                            '    printf "v-sweep v(out)\\n0 1\\n" > "${deck%.cir}.dat" || exit 1 ;;\n'
                            'esac\n'
                            'printf "%s\\n" "$deck"\nprintf "trip_v = 0.5\\n"\n')
            stub.chmod(0o755)
            commands = {}
            for file in ('first-exercise.md', pages.OWN_LAYOUT, pages.INVERTER_VARIATION):
                commands.update(pages.blocks((GUIDE/file).read_text(), file))
            layout = source/check.OWN_LAYOUT_OUT
            layout.mkdir(parents=True)
            logs = source/'logs'
            check.shell_blocks(
                [(label, commands[label]) for label in ('id-vg', 'own-layout-corners',
                                                       'inverter-corners')],
                source, logs, prefix, start_phase('main'), kit=kit)
            self.assertEqual((logs/'id-vg.log').read_text().splitlines()[0], str(deck))
            for corner in ('ss', 'ff'):
                for temp in check.INVERTER_TEMPERATURES:
                    check.verify_model_paths(layout/f'{corner}-{temp}.cir', kit,
                                             [('zpdk45_corner.lib', corner)])
            for corner in check.ANALOG_CORNERS:
                transistor = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
                for temp in check.INVERTER_TEMPERATURES:
                    deck = source/check.INVERTER_OUT/f'{corner}-{temp}.cir'
                    check.verify_model_paths(deck, kit,
                                             [(transistor, corner), ('zpdk45_passive.lib', 'typ')])
            self.assertFalse((source/'build/pdk').exists())

    def test_own_layout_corner_sweep_stops_and_retries_without_errexit(self):
        page = (GUIDE/pages.OWN_LAYOUT).read_text()
        command = dict(pages.blocks(page, pages.OWN_LAYOUT))['own-layout-corners']
        cases = ['ss--40', 'ss-27', 'ss-125', 'ff--40', 'ff-27', 'ff-125']
        setup = r'''
set +e
export PDK_ROOT="$PWD/installed" PDK=renamed-kit
export HOME="$PWD/home"
mode=$1
ngspice() {
  if [ "$1" = -n ]; then
    shift
  elif [ -f "$HOME/.spiceinit" ] && grep -qx quit "$HOME/.spiceinit"; then
    return 0
  fi
  [ "$#" -eq 2 ] && [ "$1" = -b ] || return 2
  deck=${!#}
  run=${deck%.cir}
  name=${run##*/}
  printf '%s\n' "$name"
  if [ "$name" = ss-27 ]; then
    case "$mode" in
      nonzero) return 7 ;;
      missing) return 0 ;;
      empty) : > "$run.dat"; return 0 ;;
    esac
  fi
  printf '%s %s\n' "$mode" "$name" > "$run.dat"
}
'''
        after = '\nstatus=$?\nprintf "shell still open\\n"\nexit "$status"\n'

        def prepare(root):
            home = root/'home'
            home.mkdir()
            (home/'.spiceinit').write_text('quit\n', encoding='utf-8')
            layout = root/check.OWN_LAYOUT_OUT
            layout.mkdir(parents=True)
            return layout

        def sweep(root, mode, script=command):
            return subprocess.run(['bash', '--noprofile', '--norc', '-c', setup + script + after,
                                   'sweep', mode], cwd=root, capture_output=True, text=True)

        def assert_curves(layout):
            self.assertEqual({path.name: path.read_text() for path in layout.glob('*.dat')},
                             {f'{case}.dat': f'retry {case}\n' for case in cases},
                             'missing or incorrect corner curves')

        for failure in ('deck', 'nonzero', 'missing', 'empty'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                layout = prepare(root)
                deck = layout/'ss-27.cir'
                curve = layout/'ss-27.dat'
                curve.write_text('old data\n')
                if failure == 'deck':
                    deck.mkdir()

                failed = sweep(root, failure)
                self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
                self.assertIn('ss-27', failed.stderr)
                calls = cases[:1] if failure == 'deck' else cases[:2]
                self.assertEqual(failed.stdout.splitlines(), [*calls, 'shell still open'])
                self.assertFalse(curve.exists() and curve.stat().st_size)

                if failure == 'deck':
                    deck.rmdir()
                retry = sweep(root, 'retry')
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(retry.stdout.splitlines(), [*cases, 'shell still open'])
                assert_curves(layout)

        with self.subTest(failure='startup'), tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout = prepare(root)
            (layout/'ss--40.dat').write_text('old data\n', encoding='utf-8')
            control, count = re.subn(r'(?<=ngspice )-n (?=-b "\$run\.cir")', '', command)
            self.assertEqual(count, 1)

            failed = sweep(root, 'retry', control)

            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertEqual(failed.stderr, 'Sweep stopped at ss--40: curve file is missing or empty\n')
            self.assertEqual(failed.stdout.splitlines(), ['shell still open'])
            self.assertEqual(list(layout.glob('*.dat')), [])
            with self.assertRaisesRegex(AssertionError, 'missing or incorrect corner curves'):
                assert_curves(layout)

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
            'slew': ('q[0] 0.160 0.120 0.040 (MET)\n'
                     'q[1] 0.160 0.130 0.030 (MET)\n'),
            'capacitance': ('q[0] 0.020 0.004 0.016 (MET)\n'
                            'q[1] 0.020 0.005 0.015 (MET)\n'),
        }
        timing = ('SUMMARY max\nworst slack max 1.0\ntns max 0\n'
                  'SUMMARY min\nworst slack min 0.2\ntns min 0\n'
                  f'LIMIT_SLEW_BEGIN\nmax slew\n{rows["slew"]}\nLIMIT_SLEW_END\n'
                  f'LIMIT_CAPACITANCE_BEGIN\nmax capacitance\n{rows["capacitance"]}\n'
                  'LIMIT_CAPACITANCE_END\n'
                  'TIMING_COMPLETE\n')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root/COUNTER_OUT
            output.mkdir(parents=True)
            (output/'count.vcd').write_text('\n'.join(vcd) + '\n', encoding='utf-8')
            (output/'synth.v').write_bytes(b'fixture')
            (output/'merged.gds').write_bytes(b'fixture')
            (output/'flow.json').write_text('{}\n', encoding='utf-8')
            for corner in CORNERS:
                (output/f'timing-{corner}.log').write_text(timing, encoding='utf-8')
            self.assertEqual(verify_counter(root, page)['clock_edges'], 20)
            synth = output/'synth.v'
            synth.write_bytes(b'')
            with self.assertRaisesRegex(AssertionError, r'^Missing or empty output build/counter-sim/synth\.v$'):
                verify_counter(root, page)
            synth.write_bytes(b'fixture')
            report = output/'timing-tt.log'
            for kind, row in rows.items():
                with self.subTest(control=kind):
                    work = root/f'counter-missing-{kind}'
                    self.assertEqual(check.counter_limit_control(root, page, work, kind),
                                     'timing-tt.log: missing measured slew or capacitance')
                    damaged = work/COUNTER_OUT/report.name
                    self.assertEqual(damaged.read_bytes(), timing.replace(row, '', 1).encode())
                    self.assertEqual(report.read_bytes(), timing.encode())
                    self.assertTrue((work/COUNTER_OUT/'synth.v').samefile(output/'synth.v'))
                    for corner in CORNERS:
                        if corner != 'tt':
                            name = f'timing-{corner}.log'
                            self.assertTrue((work/COUNTER_OUT/name).samefile(output/name))
            for kind, row in rows.items():
                with self.subTest(kind=kind):
                    report.write_text(timing.replace(row, '', 1), encoding='utf-8')
                    with self.assertRaisesRegex(
                            AssertionError, r'^timing-tt\.log: missing measured slew or capacitance$'):
                        verify_counter(root, page)

    def test_counter_control_requires_one_populated_limit_section(self):
        begin, end = 'LIMIT_CAPACITANCE_BEGIN\n', 'LIMIT_CAPACITANCE_END\n'
        section = begin + 'q[0] 0.020 0.004 0.016 (MET)\n' + end
        reports = {
            'missing': ('TIMING_COMPLETE\n', 'Expected one capacitance section'),
            'duplicate': (section + section, 'Expected one capacitance section'),
            'empty': (begin + 'max capacitance\n' + end, 'Expected measured capacitance rows'),
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root/COUNTER_OUT
            output.mkdir(parents=True)
            for fault, (report, message) in reports.items():
                with self.subTest(fault=fault), patch.object(check, 'verify_counter') as verify:
                    (output/'timing-tt.log').write_text(report, encoding='utf-8')
                    with self.assertRaisesRegex(AssertionError, message):
                        check.counter_limit_control(root, '', root/fault, 'capacitance')
                    verify.assert_not_called()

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
        for label in ('shift-register-route', 'shift-register-refusal'):
            self.assertIn('--pdk "$PDK_ROOT/$PDK"', commands[label])
        self.assertIn('--netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl"',
                      commands['shift-register-lvs'])

    def test_routed_examples_use_the_selected_kit(self):
        for example in ('counter4', 'divider', 'ramp_ctrl', 'fracn'):
            with self.subTest(example=example):
                page = (ROOT/f'examples/digital/{example}/README.md').read_text()
                route = pages.SHELL.findall(page)[0]
                self.assertNotIn('make pdk', route)
                self.assertIn('--pdk "$PDK_ROOT/$PDK"', route)
                self.assertIn('--netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl"',
                              route)
        page = (ROOT/check.LIBRELANE_GUIDE).read_text()
        label, command = pages.BLOCK.findall(page)[0]
        self.assertEqual(label, 'librelane-divider')
        self.assertIn('--pdk "$PDK_ROOT/$PDK"', command)
        self.assertNotIn('make pdk', command)

    def test_relocated_routing_rejects_reset_exports_in_the_readme(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'installed kits/renamed kit'
            setup = kit/check.NETGEN_SETUP
            setup.parent.mkdir(parents=True)
            setup.touch()
            source = root/'source'
            for example in ('divider', 'ramp_ctrl', 'fracn'):
                readme = Path(f'examples/digital/{example}/README.md')
                (source/readme).parent.mkdir(parents=True)
                shutil.copyfile(ROOT/readme, source/readme)
            prefix = python_tool_prefix(root)
            deadline = start_phase('relocated')
            self.assertEqual(check.replay_example_routes(source, root/'valid', prefix, deadline, kit),
                             ['divider-route', 'ramp_ctrl-route', 'fracn-route'])

            divider = source/'examples/digital/divider/README.md'
            original = divider.read_text()
            route = pages.SHELL.findall(original)[0]
            divider.write_text(original.replace(route, 'export PDK_ROOT="$PWD/build" PDK=pdk\n' + route, 1))
            with self.assertRaisesRegex(AssertionError, r'^divider-route: --pdk must select') as exc:
                check.replay_example_routes(source, root/'reset', prefix, deadline, kit)
            self.assertIn(str(root/'reset/source/build/pdk'), str(exc.exception))

    def test_relocated_routing_rejects_duplicate_options_with_equals(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'installed kits/renamed kit'
            setup = kit/check.NETGEN_SETUP
            setup.parent.mkdir(parents=True)
            setup.touch()
            source = root/'source'
            shutil.copytree(ROOT/'examples/digital', source/'examples/digital')
            prefix = python_tool_prefix(root)
            deadline = start_phase('relocated')
            divider = source/'examples/digital/divider/README.md'
            original = divider.read_text()
            for command_end, option, wrong_path in (
                ('--out build/divider\n', '--pdk', 'build/pdk'),
                ('--report build/divider/lvs.rpt\n', '--netgen-setup', f'build/pdk/{check.NETGEN_SETUP}'),
            ):
                with self.subTest(option=option):
                    changed = original.replace(command_end, f'{command_end.rstrip()} {option}={wrong_path}\n', 1)
                    self.assertNotEqual(changed, original)
                    divider.write_text(changed)
                    with self.assertRaisesRegex(AssertionError, rf'^divider-route: {option} must select') as exc:
                        check.replay_example_routes(source, root/option, prefix, deadline, kit)
                    self.assertIn(wrong_path, str(exc.exception))

            divider.write_text(original.replace('--pdk "', '--pdk="', 1)
                               .replace('--netgen-setup "', '--netgen-setup="', 1))
            self.assertEqual(check.replay_example_routes(source, root/'equals', prefix, deadline, kit),
                             ['divider-route', 'ramp_ctrl-route', 'fracn-route'])
            self.assertIn(str([str(kit), 'build/pdk']),
                          check.duplicate_divider_pdk_control(source, root/'control', prefix, deadline, kit))

    def test_digital_timing_replays_require_the_printed_pairs(self):
        page = (GUIDE/pages.DIGITAL_FLOW).read_text()
        with tempfile.TemporaryDirectory() as temporary:
            kit = Path(temporary)/'renamed-kit'
            libdir = kit/check.LIBERTY_PATH
            libdir.parent.mkdir(parents=True)
            libdir.symlink_to(ROOT/'liberty', target_is_directory=True)
            wrapper = kit/'trace-liberty.tcl'

            def replay(text):
                commands = pages.blocks(text, pages.DIGITAL_FLOW)
                return dict(check.timing_replays(commands, wrapper, text, libdir))

            scripts = replay(page)
            for corner, conditions in (('tt', '1p00V_27C'), ('ss', '0p90V_125C'), ('ff', '1p10V_m40C')):
                self.assertIn(f'set corner {corner}\nset conditions {conditions}\n',
                              scripts[f'{pages.DIGITAL_TIMING}-{corner}'])
            changed_sram = page.replace('For SS or FF', 'For SS or FF with `0p90V_125C`')
            self.assertEqual(replay(changed_sram), scripts)

            faults = (
                ('`0p90V_125C`', '`0p90V_125X`', 'Liberty pair ss_0p90V_125X is not installed'),
                ('`1p10V_m40C`', '`1p10V_m40X`', 'Liberty pair ff_1p10V_m40X is not installed'),
                ('to `ss`', 'to `sx`', 'Liberty pair sx_0p90V_125C is not installed'),
                ('and `conditions` to', 'and select', 'cannot read the slow and fast Liberty pair substitutions'),
                ('pair.\n\nRun both batch commands', 'pair. Use another pair.\n\nRun both batch commands',
                 'cannot read the slow and fast Liberty pair substitutions'),
                ('`ss_0p90V_125C` pair', '`ss_0p90V_125X` pair',
                 'stated Liberty pair ss_0p90V_125X differs from ss_0p90V_125C'),
            )
            for original, replacement, diagnostic in faults:
                with self.subTest(replacement=replacement):
                    with self.assertRaises(AssertionError) as exc:
                        replay(page.replace(original, replacement, 1))
                    self.assertEqual(str(exc.exception), f'{pages.DIGITAL_FLOW}: {diagnostic}')
            self.assertEqual(check.digital_timing_conditions_control(changed_sram, wrapper, kit),
                             f'{pages.DIGITAL_FLOW}: Liberty pair ss_0p90V_125X is not installed')

    def test_digital_timing_substitutions_reject_duplicate_sentences(self):
        page = (GUIDE/pages.DIGITAL_FLOW).read_text()
        for kind, sentence, temperature in (
            ('slow', 'For the slow corner, change `corner` to `ss` and `conditions` to\n'
             '`0p90V_125C` to select the `ss_0p90V_125C` pair.', '125C'),
            ('fast', 'For the fast corner, use\n'
             '`ff` and `1p10V_m40C` for the `ff_1p10V_m40C` pair.', 'm40C'),
        ):
            for duplicate in (sentence, sentence.replace(temperature, temperature[:-1] + 'X')):
                with self.subTest(kind=kind, duplicate=duplicate):
                    changed = page.replace('\n\nRun both batch commands',
                                           f' {duplicate}\n\nRun both batch commands', 1)
                    with self.assertRaises(AssertionError) as exc:
                        pages.digital_timing_substitutions(changed)
                    self.assertEqual(str(exc.exception),
                                     f'{pages.DIGITAL_FLOW}: duplicate {kind} Liberty pair substitution')

    def test_counter_timing_rejects_invalid_reads_and_diagnostics_in_each_tool(self):
        with tempfile.TemporaryDirectory() as temporary:
            kit = Path(temporary)/'renamed kit with warning'
            libdir = kit/check.LIBERTY_PATH
            libdir.parent.mkdir(parents=True)
            libdir.symlink_to(ROOT/'liberty', target_is_directory=True)
            libraries = read(libdir)
            paths = [(corner, mode, libraries.path(corner, mode))
                     for corner in CORNERS for mode in ('min', 'max')]
            reads = [('-corner', corner, f'-{mode}', str(path)) for corner, mode, path in paths]
            names = sorted(path.stem for _, _, path in paths)
            tools = ('sta', 'openroad')
            notice = 'Failed to load tclreadline.tcl'

            def timing_log(changed_tool=None, changed_reads=(), *, readline=False, extra_line=None,
                           corner=None):
                active_reads = reads if corner is None else [args for args in reads if args[1] == corner]
                active_names = sorted(Path(args[-1]).stem for args in active_reads)
                lines = []
                for tool in tools:
                    lines.append(f'Guide timing tool {tool}')
                    if tool == 'sta' and readline:
                        lines.append(notice)
                    lines.extend('Guide read_liberty\t' + '\t'.join(args)
                                 for args in (changed_reads if tool == changed_tool else active_reads))
                    lines.extend(f'Liberty library {name}' for name in active_names)
                    if extra_line is not None and extra_line[0] == tool:
                        lines.append(extra_line[1])
                return '\n'.join(lines) + '\n'

            self.assertEqual(check.verify_counter_timing(timing_log(), kit), names)
            self.assertEqual(check.verify_counter_timing(timing_log(readline=True), kit), names)
            faults = {
                'all-tt': ('corner', [(flag, 'tt', mode, path) for flag, _, mode, path in reads]),
                'wrong-mode': ('min/max role', [(*reads[0][:2], '-max', reads[0][3]), *reads[1:]]),
                'wrong-path': ('corner', [(*reads[0][:3], str(Path(temporary)/paths[0][2].name)), *reads[1:]]),
            }
            for tool in tools:
                with self.subTest(tool=tool, cell='status-error'):
                    self.assertEqual(check.verify_counter_timing(
                        timing_log(readline=True, extra_line=(tool, 'status-error')), kit), names)
                for fault, (reason, changed_reads) in faults.items():
                    with (self.subTest(tool=tool, fault=fault),
                          self.assertRaisesRegex(AssertionError, rf'^{tool}: wrong Liberty {reason}')):
                        check.verify_counter_timing(timing_log(tool, changed_reads), kit)

            logs = kit.parent/'timing-logs'
            logs.mkdir()
            expected = {}
            for corner in CORNERS:
                pair = [args for args in reads if args[1] == corner]
                expected[corner] = sorted(Path(args[-1]).stem for args in pair)
                (logs/f'{pages.DIGITAL_TIMING}-{corner}.log').write_text(timing_log(readline=True, corner=corner))
                early, late = pair
                swapped = [(*early[:2], '-max', early[3]), (*late[:2], '-min', late[3])]
                for tool in tools:
                    with (self.subTest(tool=tool, corner=corner),
                          self.assertRaisesRegex(AssertionError, rf'^{tool}: wrong Liberty min/max role')):
                        check.verify_counter_timing(timing_log(tool, swapped, corner=corner), kit, corner=corner)
            self.assertEqual(check.verify_digital_timing(logs, kit), expected)
            with self.assertRaisesRegex(AssertionError, r'^sta must load the two ss Liberty views'):
                check.verify_counter_timing(timing_log(corner='tt'), kit, corner='ss')
            with self.assertRaisesRegex(AssertionError, r'^sta must load the two tt Liberty views'):
                check.verify_counter_timing(timing_log(), kit, corner='tt')

            openroad_warning = "[WARNING STA-0354] cell 'NO_SUCH_CELL' not found."
            for tool, line in (
                ('sta', "Warning 354: read-liberty.tcl line 12, cell 'NO_SUCH_CELL' not found."),
                ('openroad', openroad_warning),
                ('sta', notice),
                ('openroad', notice),
                ('sta', f'OpenSTA: {notice}'),
                ('openroad', f'OpenROAD: {notice}'),
                ('sta', 'Error: cannot read Liberty file'),
                ('openroad', '[ERROR STA-0164] Liberty syntax error'),
                ('sta', 'OpenSTA: Error: cannot read Liberty file'),
                ('openroad', 'OpenROAD: [ERROR STA-0164] Liberty syntax error'),
                ('openroad', 'Failed to read Liberty file'),
            ):
                with self.subTest(tool=tool, line=line):
                    with self.assertRaises(AssertionError) as exc:
                        check.verify_counter_timing(timing_log(readline=True, extra_line=(tool, line)), kit)
                    self.assertEqual(str(exc.exception), f'{tool}: {line}')

            altered_notice = notice + ' '
            with self.assertRaises(AssertionError) as exc:
                check.verify_counter_timing(timing_log(extra_line=('sta', altered_notice)), kit)
            self.assertEqual(str(exc.exception), f'sta: {altered_notice}')
            self.assertEqual(check.counter_timing_warning_control(timing_log(readline=True), kit),
                             f'openroad: {openroad_warning}')

    def test_missing_io_cdl_requires_the_printed_shell_guard(self):
        page = (GUIDE/pages.PAD_RING).read_text()
        script = dict(pages.blocks(page, pages.PAD_RING))['pad-ring-lvs']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'installed/renamed-kit'
            cdl = kit/check.IO_CDL
            cdl.parent.mkdir(parents=True)
            cdl.touch()
            prefix = python_tool_prefix(root)
            deadline = start_phase('relocated')
            self.assertEqual(check.missing_io_cdl_control(kit, root/'valid', prefix, deadline, script),
                             'Missing IO CDL stopped the pad-ring commands before LVS')

            changed = script.replace(' > build/pad-ring/ring.cdl &&\n',
                                     ' > build/pad-ring/ring.cdl\n', 1)
            self.assertNotEqual(changed, script)
            with self.assertRaisesRegex(
                    AssertionError, r'Got exit 0, [1-9]\d* CDL bytes and LVS called: True$'):
                check.missing_io_cdl_control(kit, root/'unguarded', prefix, deadline, changed)
            output = root/'unguarded/source/build/pad-ring'
            self.assertIn('.subckt PAD_RING', (output/'ring.cdl').read_text())
            self.assertTrue((output/'lvs-called').is_file())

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

    def test_thick_oxide_guide_links_to_selected_placements_and_explains_lvs(self):
        guide = GUIDE/'thick-oxide.md'
        text = guide.read_text(encoding='utf-8')
        index = (GUIDE/'README.md').read_text(encoding='utf-8')
        if release.kit_version(ROOT/'tech') == (1, 1):
            self.assertNotIn('](thick-oxide.md)', index)
            self.assertIn('](../limits.md#thick-oxide-transistors)', text)
            self.assertEqual(broken_links(guide), [])
            for instruction in ('```', 'reference/devices.md#', 'zpdk45_pcells', 'klayout -e',
                                '.subckt', '--mixed-netlist', 'model_selector_'):
                self.assertNotIn(instruction, text)
            return
        self.assertRegex(index, r'\]\(own-layout\.md\)\n- \[.*\]\(thick-oxide\.md\)')
        self.assertEqual(broken_links(guide), [])
        for device in ('nfet_thkox', 'pfet_thkox'):
            self.assertIn(f'](reference/devices.md#{device})', text)
        self.assertNotIn("body='separate'", text)
        self.assertIn('klayout -e -j "$PDK_ROOT/$PDK/libs.tech/klayout"', text)
        self.assertIn('zpdk45_pcells.register(db, kit)', text)
        self.assertIn('layout.write(str(out / "unit.gds"))', text)
        self.assertIn('.subckt IO_N_UNIT D G S B\nM1 D G S B nfet_thkox', text)
        self.assertIn('XN DN GN LO_MIRROR_IN VSS IO_N_UNIT', text)
        self.assertIn('--mixed-netlist build/thick-oxide/unit.cdl --cell TOP', text)
        if release.kit_version(ROOT/'tech') >= (1, 4):
            self.assertIn('--routed-netlist build/thick-oxide/unit.cdl --cell TOP', text)
            self.assertIn('--report build/thick-oxide/unit.rpt', text)
            self.assertIn('--netlist build/thick-oxide/unit.spice --rc-corner typ', text)
            self.assertIn('--output build/thick-oxide/unit-rc.spice', text)
            self.assertIn('XN DN GN LO_MIRROR_IN VSS nfet_thkox_x w=1000n l=180n nf=1 m=1', text)
            self.assertIn('with tied or separate body contacts.', ' '.join(text.split()))
            self.assertIn('use metal1, metal2 and via1 for routing.', ' '.join(text.split()))
        else:
            self.assertIn('Routed Netgen LVS (`--routed-netlist`) refuses thick-oxide IO', text)
            self.assertNotIn('thick-oxide/unit-rc.spice', text)
        prose = ' '.join(text.split())
        self.assertIn('lists “Loaded DC and reverse body bias” and your device reference offers '
                      'independent source and body wiring. A tied-only kit cannot place the loaded pair.', prose)
        self.assertIn('the four-net CDL example below only if your', prose)
        self.assertIn('For these masks the command prints the generic message '
                      '`Error: KLayout application failed` and writes no report.', prose)
        self.assertNotIn('IO_STRAP_OPPOSITE_TAP', text)
        self.assertIn('pMOS B to `VCORE`', text)

    def test_thick_oxide_cdl_matches_the_separate_body_placement(self):
        selection = release.Projection(ROOT/'tech')
        contracts = release.device_contracts(ROOT)
        if 'separate' not in selection.body_modes or selected_loaded_range(selection, contracts) is None:
            self.skipTest('The four-net CDL example requires loaded DC and independent body placement')

        placement_text = (GUIDE/'reference/devices.md').read_text(encoding='utf-8')
        placement = separate_nmos_placement(placement_text)
        guide = (GUIDE/'thick-oxide.md').read_text(encoding='utf-8')
        blocks = list(section_code_blocks(guide, 'Compare the saved masks with CDL', 'spice'))
        self.assertEqual(len(blocks), 1, 'Expected one SPICE fence for the four-net CDL example')
        cdl, = blocks

        def resolve(text):
            spec, _, _ = mixed_reference(text, 'TOP')
            self.assertEqual(len(spec['devices']), 1, 'Expected one resolved IO unit in TOP')
            unit, = spec['devices']
            self.assertEqual(len(set(unit['terminals'].values())), 4, 'Expected four distinct CDL terminal nets')
            return unit

        original = resolve(cdl)
        self.assertEqual(io_placement_differences(placement, original), [])

        specs = generate_reference.device_specs(contracts[placement['device']], ROOT)
        length, = (value for value in specs['L']['values'] if value != placement['L'])
        width = placement['W'] + specs['W']['grid']
        if width > specs['W']['max']:
            width = placement['W'] - specs['W']['grid']
        for field, value in (('L', length), ('W', width)):
            with self.subTest(field=field):
                nm = f'{Decimal(str(value)).normalize():f}'
                edited = resolve(replace_cdl_parameter(cdl, field, f'{nm}n'))
                self.assertEqual(edited['terminals'], original['terminals'])
                self.assertEqual(io_placement_differences(placement, edited),
                                 [f'{field} (nm): placement={placement[field]}, CDL={nm}'])

        separate_block, = (block for block in section_code_blocks(placement_text, 'nfet_thkox', 'python')
                           if "body='separate'" in block)
        self.assertEqual(placement_text.count(separate_block), 1)
        for field in ('NF', 'M'):
            with self.subTest(field=field):
                assignment = rf'(\b{field}\s*=\s*)1(?=\s*[,)])'
                edited_block, count = re.subn(assignment, r'\g<1>2', separate_block)
                self.assertEqual(count, 1, f'Expected one {field}=1 in the separate-body nMOS placement')
                edited_text = placement_text.replace(separate_block, edited_block, 1)
                edited_placement = separate_nmos_placement(edited_text)
                self.assertEqual(io_placement_differences(edited_placement, original),
                                 [f'{field}: placement=2, CDL=1'])
        self.assertEqual(io_placement_differences(placement, original), [])

        same_length = replace_cdl_parameter(cdl, 'L', f"{placement['L'] / 1000:f}u")
        if same_length == cdl:
            same_length = replace_cdl_parameter(cdl, 'L', f"{placement['L']:f}n")
        self.assertEqual(resolve(same_length), original)

    def test_converter_guide_checks_the_printed_code_and_done_edge(self):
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
            result = verify_converter(root, text, log)
            self.assertEqual(result['code'], 5)
            self.assertEqual(result['done_edge'], 6)
            self.assertEqual(converter_code_control(root, text, log, root, 5),
                             'Converter printed code 5, guide states 6')
            self.assertEqual(converter_done_edge_control(root, text, log, root, 6),
                             'Converter printed done edge 6, guide states 7')
            self.assertEqual((root/'wrong-converter-done-edge.md').read_text(encoding='utf-8'),
                             text.replace('\nDone edge: 6\n', '\nDone edge: 7\n'))

    def test_inverter_variation_rejects_wrong_measurements(self):
        corner_table = '\n'.join(f'| `{corner}` | 400 | 450 | 500 |' for corner in check.ANALOG_CORNERS)
        corner_log = 'corner\ttemperature_c\ttrip_v\n' + ''.join(
            f'{corner}\t{temp}\t{trip}\n' for corner in check.ANALOG_CORNERS
            for temp, trip in zip((-40, 27, 125), (0.4, 0.45, 0.5)))
        data = f'{check.INVERTER_OUT}/mismatch.tsv'
        mismatch_table = f'`{data}`\n| 16 | 450.0 | 51.6 | 400.0 | 500.0 |'
        mismatch_log = ('Switching point (mV): mean 450.0, sample standard deviation 51.6\n'
                        'Sample range (mV): 400.0 to 500.0\n')
        with tempfile.TemporaryDirectory() as temporary, patch.object(check, 'verify_inverter_run'):
            root = Path(temporary)
            samples = root/data
            samples.parent.mkdir(parents=True)
            samples.write_text('seed\ttrip_v\n' + ''.join(
                f'{seed}\t{0.4 if seed <= 8 else 0.5}\n' for seed in range(1, 17)))
            self.assertEqual(check.verify_inverter_corners(root, corner_table, corner_log)['tt']['27'], 450)
            self.assertEqual(check.verify_inverter_mismatch(root, mismatch_table, mismatch_log)['mean_mv'], 450)
            for verify, table, log, row, label in (
                    (check.verify_inverter_corners, corner_table, corner_log,
                     pages.inverter_corner_row('tt'), 'Inverter tt at -40 °C (mV):'),
                    (check.verify_inverter_mismatch, mismatch_table, mismatch_log,
                     pages.INVERTER_MISMATCH_ROW, 'Inverter mismatch mean (mV):')):
                with self.subTest(verify=verify.__name__):
                    error = check.inverter_claim_control(verify, root, table, log, row, label)
                    self.assertTrue(error.startswith(label))

    def test_hvt_inverter_phase_checks_selectors_in_every_deck(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            kit = source/'build/pdk'
            sim = kit/check.HVT_EXAMPLE/'sim'
            sim.mkdir(parents=True)
            libraries = kit/check.HVT_LIBRARIES
            libraries.mkdir(parents=True)
            for name in check.MIXED_LIBRARIES:
                (libraries/name).touch()
            inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
            inventory.parent.mkdir(parents=True)
            inventory.write_text(json.dumps({name: ['tt'] for name in check.MIXED_LIBRARIES}))
            out = source/check.HVT_OUTPUT
            out.mkdir()
            references = kit/check.HVT_EXAMPLE/'netlist'
            references.mkdir()

            def selector_cards(directory):
                return ''.join(f'  .LiB\t"{directory/name}" tt\n' for name in check.MIXED_LIBRARIES)

            netlists = []
            for family, model in (('svt', 'core'), ('hvt', 'hvt')):
                for suffix in ('lyrdb', 'lvsdb'):
                    (out/f'inv_{family}.{suffix}').write_text('report')
                cdl = f'inv_{family}.cdl'
                shutil.copyfile(ROOT/check.HVT_EXAMPLE/cdl, references/cdl)
                cell = f'INV_{family.upper()}'
                deck = out/f'{cell}.spice'
                deck.write_text(
                    f'* Test deck\n.subckt {cell} vdd VSS in OUT\n'
                    f'  Xp OUT\tIN VDD VDD pfet_{model}_x W = 2000n\tL=5e-8\n'
                    '  + NF=1 M=1\n'
                    f'Xn OUT IN VSS VSS nfet_{model}_x W=1e-6 L=0.05u NF=1 M=1\n'
                    + selector_cards(libraries) + '.ends\n')
                netlists.append(deck)
            benches = [sim/f'{analysis}.cir' for analysis in check.hvt_bench.ANALYSES]
            bench_libraries = Path('../../../../')/check.HVT_LIBRARIES
            for deck in benches:
                deck.write_text('* Test deck\n' + selector_cards(bench_libraries))

            def guide_shell(commands, source, logs, prefix, deadline, *, phase):
                logs.mkdir(exist_ok=True)
                (logs/'hvt-inverter-layout.log').write_text(
                    ('DRC: 0 violations, 1 warnings\nPRJ.DENSITY.test (warning)\n'
                     'LVS: match (connectivity and drawn device parameters)\n') * 2)

            text = (GUIDE/pages.HVT_INVERTER).read_text()
            work = source/'checks'
            work.mkdir()
            args = (source, text, work, source, 0)
            with (patch.object(check, 'shell_blocks', side_effect=guide_shell),
                  patch.object(check, 'hvt_body_control', return_value='changed body refused') as body_control,
                  patch.object(check, 'hvt_model_control'),
                  patch.object(check, 'missing_hvt_library_control'),
                  patch.object(check, 'verify_hvt_measurements') as verify):
                _, controls = check.run_hvt_inverter_page(*args)
                verify.assert_called_once_with(out)
                self.assertEqual(controls['changed-hvt-body'], 'changed body refused')
                body_control.assert_called_once_with(
                    netlists[1].read_text(), (references/'inv_hvt.cdl').read_text(), kit)
                for deck, model in zip(netlists, ('core', 'hvt')):
                    with self.subTest(wiring=deck.name):
                        valid = deck.read_text()
                        changed = valid.replace('IN VDD VDD ', 'IN VDD VSS ', 1)
                        self.assertNotEqual(changed, valid)
                        deck.write_text(changed)
                        try:
                            with self.assertRaisesRegex(
                                    AssertionError, rf'^{deck.stem} pfet_{model} B: Xschem VSS, CDL VDD$'):
                                check.run_hvt_inverter_page(*args)
                        finally:
                            deck.write_text(valid)

                for deck in netlists:
                    with self.subTest(pin_order=deck.name):
                        valid = deck.read_text()
                        header = f'.subckt {deck.stem}'
                        changed = valid.replace(f'{header} vdd VSS in OUT\n',
                                                f'{header} VSS vdd in OUT\n', 1)
                        self.assertNotEqual(changed, valid)
                        deck.write_text(changed)
                        try:
                            with self.assertRaisesRegex(
                                    AssertionError, rf'^{deck.stem} public pin order differs at position 1: '
                                    r'Xschem VSS VDD IN OUT, CDL VDD VSS IN OUT$'):
                                check.run_hvt_inverter_page(*args)
                        finally:
                            deck.write_text(valid)

                with self.subTest(continuation='width on the next line'):
                    valid_decks = {deck: deck.read_text() for deck in netlists}
                    try:
                        for deck, valid in valid_decks.items():
                            changed = valid.replace('W = 2000n', 'w=\n  + 2000n', 1)
                            self.assertNotEqual(changed, valid)
                            deck.write_text(changed)
                        check.run_hvt_inverter_page(*args)
                    finally:
                        for deck, valid in valid_decks.items():
                            deck.write_text(valid)
                check.run_hvt_inverter_page(*args)

                library = libraries/'zpdk45_hvt_x.lib'
                for deck in netlists + benches:
                    valid = deck.read_text()
                    for changed in (
                            valid + '.LIB zpdk45_hvt_x.lib ss\n',
                            valid + f'  .LIBSAVE "{library}" ss\n',
                            valid + f'.include "{library}"\n',
                            valid + f'\t.INC "{library}"\n',
                            valid + f'.include_extra "{library}"\n',
                            valid.replace('zpdk45_mc.lib" tt', 'zpdk45_mc.lib" tt_mc'),
                            ''.join(line for line in valid.splitlines(keepends=True)
                                    if 'zpdk45_hvt_x.lib" tt' not in line),
                            valid + '.INCLUDE other-models.spice\n'):
                        with self.subTest(deck=deck.name, change=changed):
                            deck.write_text(changed)
                            try:
                                with self.assertRaisesRegex(AssertionError, rf'^{deck.name}: expected .*installed TT librar'):
                                    check.run_hvt_inverter_page(*args)
                            finally:
                                deck.write_text(valid)

                checkout_library = source/'models/lib'/library.name
                checkout_library.parent.mkdir(parents=True)
                checkout_library.touch()
                delay = sim/'delay.cir'
                valid = delay.read_text()
                alternate = sim/library.name
                alternate.touch()
                for selected, reason in (
                        (checkout_library, 'selected library is outside the installed kit'),
                        (alternate.name, 'expected the installed library'),
                        (bench_libraries/'missing/..'/library.name, 'expected the installed library')):
                    with self.subTest(selected=selected):
                        delay.write_text(valid.replace(str(bench_libraries/library.name), str(selected)))
                        try:
                            with self.assertRaisesRegex(AssertionError, f'^delay.cir: {reason}'):
                                check.run_hvt_inverter_page(*args)
                        finally:
                            delay.write_text(valid)

                for name in check.MIXED_LIBRARIES:
                    with self.subTest(symlink=name):
                        installed = libraries/name
                        external = checkout_library.with_name(name)
                        external.touch()
                        installed.unlink()
                        installed.symlink_to(external)
                        try:
                            with self.assertRaisesRegex(AssertionError, 'selected library is outside the installed kit'):
                                check.run_hvt_inverter_page(*args)
                        finally:
                            installed.unlink()
                            installed.touch()

    def test_hvt_inverter_checks_both_currents_and_both_crossing_delays(self):
        bench = check.hvt_bench

        def leakage(index, rail, current):
            return (f'op_index input_v output{index}_v supply{index}_a\n'
                    f'0 {rail} {1 - rail} {current}\n')

        def delay(index, fall_ps, rise_ps):
            def ramp(time):
                return min(1, max(0, time/bench.RAMP_S))

            lines = [f'time input_v output{index}_v\n']
            for sample in range(round(bench.STOP_S/bench.MAX_STEP_S) + 1):
                time = sample*bench.MAX_STEP_S
                rise = time - bench.START_S
                fall = time - bench.FALL_START_S
                vin = ramp(rise) - ramp(fall)
                vout = 1 - ramp(rise - fall_ps*1e-12) + ramp(fall - rise_ps*1e-12)
                lines.append(f'{time} {vin} {vout}\n')
            return ''.join(lines)

        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            for index, family, current, fall, rise in (
                    (1, 'svt', 2e-9, 10, 15), (2, 'hvt', 1e-9, 20, 30)):
                for analysis, rail in bench.LEAKAGE.items():
                    (out/f'{analysis}-{family}.dat').write_text(leakage(index, rail, current))
                (out/f'delay-{family}.dat').write_text(delay(index, fall, rise))
            results = check.verify_hvt_measurements(out)
            self.assertEqual(results['leakage_in_0']['svt'], 2e-9)
            self.assertEqual(results['leakage_in_1']['hvt'], 1e-9)
            self.assertAlmostEqual(results['tPHL']['svt']*1e12, 10)
            self.assertAlmostEqual(results['tPLH']['hvt']*1e12, 30)
            for quantity, analysis, invalid in (
                    ('leakage_in_0', 'leakage_in_0', leakage(2, 0, 2e-9)),
                    ('leakage_in_1', 'leakage_in_1', leakage(2, 1, 3e-9)),
                    ('tPHL', 'delay', delay(2, 5, 30)),
                    ('tPLH', 'delay', delay(2, 20, 10))):
                with self.subTest(quantity=quantity):
                    path = out/f'{analysis}-hvt.dat'
                    valid = path.read_text()
                    path.write_text(invalid)
                    try:
                        with self.assertRaisesRegex(check.ClaimMismatch, rf'{quantity}: HVT .* expected'):
                            check.verify_hvt_measurements(out)
                    finally:
                        path.write_text(valid)

    def test_hvt_inverter_requires_each_bench_to_fail_without_its_library(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            kit = source/'build/pdk'
            library = kit/check.HVT_LIBRARIES/'zpdk45_hvt_x.lib'
            library.parent.mkdir(parents=True)
            library.write_text('installed')
            checkout_library = source/'models/lib'/library.name
            checkout_library.parent.mkdir(parents=True)
            checkout_library.write_text('checkout')
            simulation = dict(pages.blocks((GUIDE/pages.HVT_INVERTER).read_text(), pages.HVT_INVERTER))
            script = simulation[check.HVT_SIMULATE]
            expected = (check.HVT_SIMULATE, *check.hvt_bench.ANALYSES)
            for passing in (None, *expected):
                with self.subTest(passing=passing):
                    attempted = []

                    def shell(blocks, *args, **kwargs):
                        (label, command), = blocks
                        attempted.append(label)
                        self.assertFalse(library.exists())
                        self.assertTrue(checkout_library.is_file())
                        if label in check.hvt_bench.ANALYSES:
                            self.assertIn(f'ngspice -n -b {label}.cir\n', command)
                        if label != passing:
                            raise check.CommandFailed(label, 1, f'Error: Could not find library file {library.name}\n')

                    with patch.object(check, 'shell_blocks', side_effect=shell):
                        args = (source, kit, source/f'missing-{passing}', source, 0, script)
                        if passing is None:
                            self.assertEqual(tuple(check.missing_hvt_library_control(*args)), expected)
                            self.assertEqual(tuple(attempted), expected)
                        else:
                            with self.assertRaisesRegex(AssertionError, f'^{passing}: simulation passed without'):
                                check.missing_hvt_library_control(*args)
                    self.assertEqual(library.read_text(), 'installed')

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
        self.assertIn('from klayout import db', commands['pad-ring-build'])
        self.assertIn('python tools/zpdk45_drc.py ', commands['pad-ring-drc'])
        self.assertIn('python tools/zpdk45_lvs.py ', commands['pad-ring-lvs'])
        self.assertIn('--mixed-netlist build/pad-ring/ring.cdl', commands['pad-ring-lvs'])

    def test_pad_ring_lef_runs_openroad_only_after_preparation(self):
        text = (GUIDE/pages.PAD_RING).read_text(encoding='utf-8')
        command = dict(pages.blocks(text, pages.PAD_RING))['pad-ring-lef']
        setup = r'''
export PDK_ROOT="$PWD/installed kits" PDK=renamed-kit
openroad_status=$1
openroad() {
    printf 'OpenROAD %s\n' "$*"
    command cat "$4" || return
    return "$openroad_status"
}
'''

        def replay(root, *, preparation='', openroad_status=0):
            return subprocess.run(
                ['/bin/sh', '+e', '-c', setup + preparation + command,
                 'pad-ring-lef', str(openroad_status)],
                cwd=root, capture_output=True, text=True, timeout=10)

        for tool, status in (('mkdir', 19), ('cat', 23)):
            for stale_script in (False, True):
                with self.subTest(tool=tool, stale_script=stale_script), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    if stale_script:
                        script = root/'build/pad-ring/read-io.tcl'
                        script.parent.mkdir(parents=True)
                        script.write_text('puts "old script"\n', encoding='utf-8')
                    result = replay(root, preparation=f'{tool}() {{ return {status}; }}\n')
                    self.assertEqual(result.stdout, '', result.stderr)
                    self.assertEqual(result.returncode, status, result.stderr)

        for status in (0, 47):
            with self.subTest(openroad_status=status), tempfile.TemporaryDirectory() as tmp:
                result = replay(tmp, openroad_status=status)
                self.assertEqual(result.returncode, status, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual([line for line in lines if line.startswith('OpenROAD ')],
                                 ['OpenROAD -threads 1 -exit build/pad-ring/read-io.tcl'])
                self.assertIn('set kit [file join $::env(PDK_ROOT) $::env(PDK)]', lines)
                self.assertEqual([line for line in lines if line.startswith('read_lef ')], [
                    'read_lef -tech [file join $kit libs.tech lef zpdk45.tech.lef]',
                    'read_lef -library [file join $kit libs.ref zpdk45_io lef zpdk45_io.lef]',
                ])

    def test_pad_ring_stops_before_lvs_without_errexit(self):
        text = (GUIDE/pages.PAD_RING).read_text()
        command = dict(pages.blocks(text, pages.PAD_RING))['pad-ring-lvs']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'build/pad-ring').mkdir(parents=True)
            kit = root/'installed/renamed-kit'
            cell_cdl = kit/check.IO_CDL
            cell_cdl.parent.mkdir(parents=True)
            ring = root/'build/pad-ring/ring.cdl'
            # Stand in for the public LVS command to record whether it was called.
            script = ('export PDK_ROOT="$PWD/installed" PDK=renamed-kit\n'
                      'python() { touch lvs-called; }\n' + command)
            for available in (False, True):
                if available:
                    cell_cdl.write_text('* IO library\n')
                result = subprocess.run(['bash', '--noprofile', '--norc', '-c', script], cwd=root,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0 if available else 1)
                self.assertEqual((root/'lvs-called').exists(), available)
                if available:
                    self.assertTrue(ring.read_text().startswith('* IO library\n.subckt PAD_RING '))
                else:
                    self.assertIn(str(cell_cdl), result.stderr)
                    self.assertEqual(ring.read_bytes(), b'')

    def test_install_checks_pinned_tools_before_building(self):
        page = (GUIDE/'install.md').read_text(encoding='utf-8')
        commands = dict(pages.blocks(page, 'install.md'))['install'].splitlines()
        self.assertIn('make tools-check', commands)
        self.assertIn('make pdk', commands)
        self.assertLess(commands.index('make tools-check'), commands.index('make pdk'))

    def test_each_guide_phase_rejects_a_block_over_budget(self):
        handoffs = (len(PHASE_BUDGETS) + 1) * check.HANDOFF_SECONDS
        self.assertGreater(run_all.section_timeout('guide', 2), sum(PHASE_BUDGETS.values()) + handoffs)
        self.assertEqual(run_all.SECTION_SECONDS['guide'], 1200)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for phase in PHASE_BUDGETS:
                with self.subTest(phase=phase), patch.dict(PHASE_BUDGETS, {phase: 0.05}):
                    deadline = start_phase(phase)
                    message = rf'^Guide phase {phase} hung after 0\.05 seconds in slow-block'
                    with self.assertRaisesRegex(AssertionError, message):
                        shell_blocks([('slow-block', 'sleep 1\n')], root, root/f'{phase}-logs',
                                     root, deadline, phase=phase)
                    phases = {}
                    finish_phase(deadline, phase, phases)
                    self.assertGreaterEqual(phases[phase]['wall_seconds'], 0.05)
                    self.assertNotIn('failed', phases[phase])

    def test_resolved_guide_limits_are_sent_to_the_live_supervisor(self):
        updates = Mock()
        expected = {'main': 730, 'own_design': 240, 'pad_ring': 120, 'converter': 300,
                    'own_layout': 180, 'inverter-corners': 30, 'inverter-mismatch': 40,
                    'hvt-inverter': 100, 'relocated': 960}
        self.assertEqual(PHASE_BUDGETS, expected)
        for phase, seconds in expected.items():
            with (self.subTest(phase=phase), patch.object(check, 'phase_updates', updates),
                  patch.object(check, 'time') as clock):
                clock.monotonic.side_effect = [10, 11]
                with check.timed_phase(phase, {}) as deadline:
                    self.assertEqual(deadline, 10 + seconds)
                updates.send.assert_any_call(('start', phase, 10 + seconds, seconds))

    def test_live_guide_watchdog_stops_shell_and_python_work(self):
        import shlex

        for hang in ('shell', 'python'):
            with self.subTest(hang=hang), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                marker = root/'tree'
                command = detached_sleeping_tree(marker)

                def replay(work, phases):
                    (work/'child-pid').write_text(str(os.getpid()))
                    with check.timed_phase('main', phases):
                        pass
                    with check.timed_phase('converter', phases) as deadline:
                        commands = [('before-hang', 'echo early output\n')]
                        if hang == 'shell':
                            commands.append(('waiting-block', 'echo partial output\n' + shlex.join(command)))
                        shell_blocks(commands, work, work/'logs', work, deadline, phase='converter')
                        with subprocess.Popen(command):
                            time.sleep(60)

                with (patch.object(check, 'run_pages', replay),
                      patch.dict(PHASE_BUDGETS, converter=1),
                      self.assertRaisesRegex(common.CheckFailure, 'Guide phase converter hung after 1 seconds')
                      as caught):
                    check.run(root)
                phases = caught.exception.measurements['phases']
                self.assertEqual(tuple(phases), ('main', 'converter'))
                record = phases['converter']
                self.assertTrue(record['failed'])
                self.assertGreaterEqual(record['wall_seconds'], 1)
                action = 'waiting-block' if hang == 'shell' else 'Python verification after before-hang'
                self.assertEqual(record['current_block'], action)
                self.assertIn(action, str(caught.exception))
                self.assertEqual(json.loads((root/'measurements.json').read_text())['phases'], phases)
                self.assertIn('early output', (root/'logs/before-hang.log').read_text())
                if hang == 'shell':
                    self.assertIn('partial output', (root/'logs/waiting-block.log').read_text())
                assert_reaped(self, int((root/'child-pid').read_text()))
                assert_detached_tree_reaped(self, marker)

    def test_guide_run_assigns_each_page_its_phase_deadline(self):
        budgets = {'main': 0.01, 'own_design': 0.02, 'pad_ring': 0.03, 'converter': 0.04,
                   'own_layout': 0.05, 'inverter-corners': 0.06, 'inverter-mismatch': 0.07,
                   'hvt-inverter': 0.08, 'relocated': 0.09}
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
            'verify_digital_timing': {'tt': ['tt-max', 'tt-min']},
            'measure_id_vg': None,
            'verify_flow': None,
            'id_vg_controls': {},
            'extracted_frequency_control': None,
            'counter_limit_control': 'timing-tt.log: missing measured slew or capacitance',
            'verify_own_design': {'refusal': 'missing module'},
            'verify_pad_ring': None,
            'pad_ring_control': None,
            'verify_converter': {'code': 5, 'done_edge': 6},
            'converter_code_control': None,
            'converter_done_edge_control': 'Converter printed done edge 6, guide states 7',
            'verify_own_layout': None,
            'own_layout_label_control': None,
            'verify_inverter_corners': None,
            'verify_inverter_mismatch': None,
            'inverter_claim_control': None,
            'run_hvt_inverter_page': ({'leakage_in_0': {'hvt': 1e-9, 'svt': 2e-9}},
                                      {'missing-hvt-library': {'delay': 'missing installed library'}}),
            'run_relocated_pages': ({'blocks': ['id-vg']},
                                    {'duplicate-divider-pdk': 'second --pdk option',
                                     'missing-io-cdl': 'missing IO CDL',
                                     'digital-mistyped-liberty-conditions':
                                         'digital-flow.md: Liberty pair ss_0p90V_125X is not installed'}),
        }
        main_pages = ('install.md', 'first-exercise.md', 'analog-flow.md')
        main_labels = (*[label for page in main_pages for label in pages.PAGES[page]],
                       *(f'{pages.DIGITAL_TIMING}-{corner}' for corner in CORNERS),
                       'digital-route', 'digital-simulation')
        expected_calls = [
            (main_labels, 'main', 10.01),
            (('extraction',), 'main', 10.01),
            (pages.PAGES[pages.OWN_DESIGN], 'own_design', 20.02),
            (pages.PAGES[pages.PAD_RING], 'pad_ring', 30.03),
            (pages.PAGES[pages.CONVERTER], 'converter', 40.04),
            (pages.PAGES[pages.OWN_LAYOUT], 'own_layout', 50.05),
            (('inverter-corners',), 'inverter-corners', 60.06),
            (('inverter-mismatch',), 'inverter-mismatch', 70.07),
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
                (root/'liberty').symlink_to(ROOT/'liberty', target_is_directory=True)
                verifiers = {name: Mock(return_value=result.copy() if isinstance(result, dict) else result)
                             for name, result in verifier_results.items()}
                if error is not None:
                    verifiers['verify_converter'].side_effect = error
                converter_seconds = 0.045 if failure == 'overrun' else 0.02
                phase_seconds = {'main': 0.005, 'own_design': 0.01, 'pad_ring': 0.015,
                                 'converter': converter_seconds}
                times = [10, 10.005, 20, 20.01, 30, 30.015, 40, 40+converter_seconds]
                completed = failure in (None, 'overrun')
                if completed:
                    phase_seconds.update({
                        'own_layout': 0.025, 'inverter-corners': 0.03, 'inverter-mismatch': 0.035,
                        'hvt-inverter': 0.04, 'relocated': 0.045})
                    times.extend((50, 50.025, 60, 60.03, 70, 70.035, 80, 80.04, 90, 90.045))
                with (patch.multiple(check, ROOT=root, GUIDE=guide, **verifiers),
                      patch.object(check, 'shell_blocks', autospec=True, side_effect=record_shell),
                      patch.object(check, 'time') as clock,
                      patch.dict(PHASE_BUDGETS, budgets, clear=True)):
                    clock.monotonic.side_effect = times
                    if completed:
                        result = check.run_pages(work, {})
                    else:
                        out = work/'result.json'
                        crashed = failure == 'key_error'
                        with (patch.object(common, 'BUILD', work/'checks'),
                              patch.object(sys, 'argv', ['guide', '--out', str(out)]),
                              patch('builtins.print')):
                            def run_pages(work):
                                phases = {}
                                try:
                                    return check.run_pages(work, phases)
                                except Exception as exc:
                                    check.guide_failure(work, phases, str(exc),
                                                        assertion=isinstance(exc, AssertionError))

                            self.assertEqual(common.main('guide', run_pages), 2 if crashed else 1)
                        work = work/'checks/guide'
                        result = json.loads(out.read_text())
                        self.assertEqual(result['status'], 'could not run' if crashed else 'fail')
                        self.assertEqual(result['error'].split(';', 1)[0], str(error))

                expected_phases = {
                    phase: {'wall_seconds': seconds, 'budget_seconds': budgets[phase]}
                    for phase, seconds in phase_seconds.items()
                }
                if not completed:
                    expected_phases['converter']['failed'] = True
                if failure != 'key_error':
                    self.assertEqual(result['measurements']['phases'], expected_phases)
                measurements = json.loads((work/'measurements.json').read_text())
                self.assertEqual(measurements['phases'], expected_phases)
                if completed:
                    run_dir, = work.glob('run-*')
                    digital_flow = (guide/pages.DIGITAL_FLOW).read_text(encoding='utf-8')
                    verifiers['verify_digital_timing'].assert_called_once_with(
                        run_dir/'logs', run_dir/'source/build/pdk')
                    self.assertEqual(measurements['digital_timing'], verifier_results['verify_digital_timing'])
                    for kind in ('slew', 'capacitance'):
                        control = f'counter-missing-{kind}'
                        verifiers['counter_limit_control'].assert_any_call(
                            run_dir/'source', digital_flow, run_dir/control, kind)
                        self.assertEqual(measurements['controls'][control],
                                         verifier_results['counter_limit_control'])
                    self.assertEqual(measurements['controls']['wrong-converter-done-edge'],
                                     verifier_results['converter_done_edge_control'])
                    self.assertEqual(measurements['controls']['missing-hvt-library'],
                                     verifier_results['run_hvt_inverter_page'][1]['missing-hvt-library'])
                    self.assertEqual(measurements[check.HVT_PHASE], verifier_results['run_hvt_inverter_page'][0])
                    self.assertEqual(measurements['blocks'][-3:], list(pages.PAGES[pages.HVT_INVERTER]))
                    self.assertEqual(measurements['relocated'], verifier_results['run_relocated_pages'][0])
                    for control, reason in verifier_results['run_relocated_pages'][1].items():
                        self.assertEqual(measurements['controls'][control], reason)
                self.assertEqual(calls, expected_calls if completed else expected_calls[:5])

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
