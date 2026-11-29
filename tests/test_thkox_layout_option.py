# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The physical option has its own release and inherits two electrical bases."""
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from checks.kit.inventory.check import scan_contents
from docs.guide import generate_reference
from generators.klayout import lvs, netlist_ref, pdk, release
from generators.pcells import thkox
from generators.symbols.generate import all_contracts
from models.fit import limits
from tests.release_support import FUTURE, NEWER, NEWER_NUMBER
from tests.test_user_guide import FENCE
from tools.zpdk45_lvs import mixed_reference


class LayoutOptionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in ('devices', 'tech'):
            shutil.copytree(release.ROOT/folder, self.root/folder)
        self.option = self.root/release.LAYOUT_OPTION
        self.tech = self.root/'tech'
        self.kit = self.root/'kit'
        marker = self.tech/'kit.json'
        marker.write_text(json.dumps(dict(release.read(marker), version=NEWER)))
        self.document = dict(release.read(self.option), release='1.2')
        self.option.write_text(json.dumps(self.document))
        self.assertTrue(release.Projection(self.tech).includes(release.LAYOUT_OPTION),
                        'The newer kit must reach the thick-oxide bases and layout option')

    def install(self):
        pdk.install_inputs(self.kit, release.Projection(self.tech))

    def test_rejects_invalid_declarations_before_installation(self):
        for edit in (
            {'kind': 'layout'}, {'schema_version': True}, {'name': self.option.stem},
            {'release': None}, {'release': 'future'}, {'default': 'separate'},
            {'options': ['tied']}, {'options': ['separate', 'floating']},
            {'bases': ['nfet_thkox']}, {'bases': ['nfet_thkox', 'nfet_thkox']},
            {'unit': dict(self.document['unit'], contacted_taps=False)},
            {'source': dict(self.document['source'], separate='tap on either side')},
            {'mode': 'loaded settled DC'}, {'parameters': {}},
        ):
            with self.subTest(edit=edit):
                self.option.write_text(json.dumps(dict(self.document, **edit)))
                with self.assertRaisesRegex(ValueError, re.escape(release.LAYOUT_OPTION)):
                    self.install()
        for malformed in (None, [], 'layout_option'):
            self.option.write_text(json.dumps(malformed))
            with self.subTest(malformed=malformed), self.assertRaisesRegex(ValueError, re.escape(release.LAYOUT_OPTION)):
                self.install()
        for key in self.document:
            doc = self.document.copy()
            del doc[key]
            self.option.write_text(json.dumps(doc))
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, re.escape(release.LAYOUT_OPTION)):
                all_contracts(self.root)

    def test_invalid_range_kind_is_refused_with_an_independent_option_present(self):
        path = self.root/release.LOADED_RANGE
        original = release.read(path)
        for edit in ({'mode': 'unknown'}, {'kind': 'other'}, {'devices': {}}, {'name': path.stem}):
            path.write_text(json.dumps(dict(original, **edit)))
            with self.subTest(edit=edit), self.assertRaisesRegex(ValueError, re.escape(release.LOADED_RANGE)):
                self.install()

    def test_removing_the_option_clears_the_installed_selection(self):
        self.install()
        self.assertTrue((self.kit/release.LAYOUT_OPTION).is_file())
        self.assertEqual(release.selected_body_modes(self.tech), ['tied', 'separate'])
        self.assertEqual(thkox.body_modes(self.kit), ['tied', 'separate'])
        self.option.unlink()
        self.install()
        self.assertFalse((self.kit/release.LAYOUT_OPTION).exists())
        self.assertEqual(release.selected_body_modes(self.tech), ['tied'])
        self.assertEqual(thkox.body_modes(self.kit), ['tied'])
        self.assertEqual(lvs.load_tech(self.kit/'tech')['io_body_modes'], ['tied'])
        # Earlier kits carry neither the supplement nor a projected mode field.
        marker = self.kit/'tech/kit.json'
        old = release.read(marker)
        del old['thkox_body_modes']
        marker.write_text(json.dumps(old))
        self.assertEqual(thkox.body_modes(self.kit), ['tied'])

    def test_requires_both_eligible_bases(self):
        base = self.root/'devices/thkox/pfet_thkox.json'
        doc = release.read(base)
        self.assertEqual(release.selected_body_modes(self.tech), ['tied', 'separate'])
        base.unlink()
        with self.assertRaisesRegex(ValueError, 'layout_option.json.*missing base.*pfet_thkox'):
            self.install()
        base.write_text(json.dumps(dict(doc, release=FUTURE)))
        self.install()
        self.assertFalse((self.kit/release.LAYOUT_OPTION).exists())
        self.assertEqual(release.selected_body_modes(self.tech), ['tied'])
        self.assertEqual(thkox.body_modes(self.kit), ['tied'])

    def test_rejects_misplaced_and_conflicting_supplements_by_path(self):
        for original in (release.LAYOUT_OPTION, release.LOADED_RANGE):
            document = dict(release.read(self.root/original), release='1.2')
            self.assertIsNone(release.device_name(self.root/original, document))
            for folder in ('devices', 'devices/hvt', 'devices/thkox', 'devices/foreign'):
                relative = f'{folder}/other.json'
                path = self.root/relative
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(document))
                for reader in (self.install, lambda: lvs.load_tech(self.tech), lambda: all_contracts(self.root),
                               lambda: release.device_name(path, document)):
                    with self.subTest(original=original, relative=relative, reader=reader):
                        with self.assertRaisesRegex(ValueError, re.escape(relative)):
                            reader()
                path.unlink()

    def test_independent_supplements_never_add_classes_or_symbols(self):
        loaded = self.root/release.LOADED_RANGE
        ranges = dict(release.read(loaded), release='1.2')
        for layout, simulation in ((True, True), (False, True), (True, False), (False, False)):
            for path, declaration, selected in ((self.option, self.document, layout),
                                                (loaded, ranges, simulation)):
                if selected:
                    path.write_text(json.dumps(declaration))
                else:
                    path.unlink(missing_ok=True)
            with self.subTest(layout=layout, simulation=simulation):
                doc = lvs.load_tech(self.tech)
                self.assertEqual(set(doc['io_devices']), {'nfet_thkox', 'pfet_thkox'})
                classes = lvs.device_specification(doc)['devices']
                symbols = all_contracts(self.root)
                for extra in ('layout_option', 'loaded_range'):
                    self.assertNotIn(extra, classes)
                    self.assertNotIn(extra, symbols)
                modes = ['tied', 'separate'] if layout else ['tied']
                self.assertEqual(release.selected_body_modes(self.tech), modes)
                for device in doc['io_devices']:
                    self.assertEqual(classes[device]['body_modes'], modes)
                    self.assertIn(device, symbols)

    def test_deferring_only_layout_preserves_simulation_and_default_geometry(self):
        for name in ('checks', 'models', 'generators', 'examples', 'liberty', 'sources', 'docs', 'env', 'NOTICE'):
            (self.root/name).symlink_to(release.ROOT/name)
        values = dict(W=1000, L=180, NF=1, M=1)
        loaded = self.root/release.LOADED_RANGE
        loaded.write_text(json.dumps(dict(release.read(loaded), release='1.2')))
        for enabled in (True, False):
            if not enabled:
                self.option.write_text(json.dumps(dict(self.document, release=FUTURE)))
                self.assertEqual(release.Projection(self.tech, release.version(FUTURE)).body_modes,
                                 ['tied', 'separate'])
            self.install()
            installed = self.kit/release.LAYOUT_OPTION
            self.assertEqual(installed.exists(), enabled)
            if enabled:
                self.assertEqual(installed.read_bytes(), self.option.read_bytes())
            self.assertEqual((self.kit/release.LOADED_RANGE).read_bytes(), (self.root/release.LOADED_RANGE).read_bytes())
            for root in (self.root, self.kit):
                modes = release.selected_body_modes(root/'tech')
                self.assertEqual(modes, ['tied', 'separate'] if enabled else ['tied'])
                self.assertEqual(thkox.body_modes(root), modes)
                classes = lvs.device_specification(lvs.load_tech(root/'tech'))['devices']
                contracts = thkox.contracts(root)
                self.assertEqual(set(contracts), {'nfet_thkox', 'pfet_thkox'})
                for device, doc in contracts.items():
                    self.assertEqual(classes[device]['body_modes'], modes)
                    self.assertEqual(doc['parameters']['body']['values'], modes)
                    tied = thkox.thkox(device, root=root, body='tied', **values)
                    self.assertEqual(thkox.thkox(device, root=root, **values), tied)
                    if enabled:
                        separate = thkox.thkox(device, root=root, body='separate', **values)
                        self.assertEqual(separate.terminals, tied.terminals)
                        self.assertEqual(separate.rectangles, tied.rectangles[:-1])
                    else:
                        with self.assertRaisesRegex(ValueError, "^Invalid body: 'separate'$"):
                            thkox.thkox(device, root=root, body='separate', **values)
            pages = generate_reference.render(self.root)
            for page in (limits.render(self.root), pages['devices.md'], pages['models.md']):
                self.assertEqual('`body=separate`' in page, enabled)
                self.assertIn('loaded settled DC', page)
                self.assertIn('tap-side source is strapped to B' if enabled
                              else 'default layout straps S to B', page)
            self.assertFalse(scan_contents(self.kit, NEWER_NUMBER)[1])

        # In the inverse selection only the simulation extension is deferred.
        self.option.write_text(json.dumps(self.document))
        loaded.write_text(json.dumps(dict(release.read(loaded), release=FUTURE)))
        self.install()
        self.assertTrue((self.kit/release.LAYOUT_OPTION).exists())
        self.assertFalse((self.kit/release.LOADED_RANGE).exists())
        pages = generate_reference.render(self.root)
        for page in (limits.render(self.root), pages['devices.md'], pages['models.md']):
            self.assertIn('`body=separate`', page)
            self.assertNotIn('loaded settled DC', page)


# Recognize comments and fences together so a fence inside a comment is hidden,
# while everything inside a visible fence remains literal CDL.
MARKDOWN_CODE = re.compile(r'<!--.*?(?:-->|\Z)|' + FENCE.pattern, FENCE.flags)
MARKDOWN_HEADING = re.compile(
    r'^ {0,3}(?P<atx>#{1,6})(?=[ \t]|$)[ \t]*(?P<atx_title>[^\n]*)'
    r'|^ {0,3}(?P<setext_title>\S[^\n]*)\n {0,3}(?P<setext>=+|-+)[ \t]*$', re.M)
MARKDOWN_PARAGRAPH = re.compile(r'^(?:[^\n]*\S[^\n]*(?:\n|$))+', re.M)
STRAP_SECTION = 'Compare the saved masks with CDL'
STRAP_LEAD = 'For the default nMOS strap'
# These instructions use the kit's printed scalar names and bare pin letters.
STRAP_NAME = r'`([A-Z][A-Z0-9_]*)`'
STRAP_CLAUSES = {
    'use': rf'use {STRAP_NAME} in both the ([A-Z]) and ([A-Z]) positions of {STRAP_NAME}\.',
    'remove': rf'Remove {STRAP_NAME} from the {STRAP_NAME} pin list and',
    'label': rf'label the joined metal {STRAP_NAME}\.',
    'keep': r'Keep ([A-Z]) and ([A-Z]) on distinct nets in either case\.',
}
STRAP_VERB = re.compile(r'`[^`]*`|\b(?P<verb>use|remove|label|keep)\b', re.I)


def heading_level(heading):
    if heading['atx']:
        return len(heading['atx'])
    return 1 if heading['setext'].startswith('=') else 2


class DefaultStrapGuideTests(unittest.TestCase):
    def strap_example(self, page):
        def hide(match):
            return ' ' * len(match[0])

        prose = MARKDOWN_CODE.sub(hide, page)
        headings = list(MARKDOWN_HEADING.finditer(prose))
        sections = []
        for heading in headings:
            title = heading['setext_title'] or re.sub(r'[ \t]+#+[ \t]*$', '', heading['atx_title'] or '')
            if ' '.join(title.split()) == STRAP_SECTION:
                sections.append(heading)
        self.assertEqual(len(sections), 1, f'Expected one section headed {STRAP_SECTION!r}')
        section, = sections
        level = heading_level(section)
        end = next((heading.start() for heading in headings
                    if heading.start() > section.start() and heading_level(heading) <= level),
                   len(page))
        blocks = []
        for match in MARKDOWN_CODE.finditer(page, section.end(), end):
            if match['fence']:
                opener, *lines = match[0].splitlines(keepends=True)
                info = opener.strip().removeprefix(match['fence']).split()
                if info and info[0] == 'spice':
                    blocks.append((match, lines))
        self.assertEqual(len(blocks), 1, 'Expected one visible SPICE fence for the four-net CDL example')

        prose = MARKDOWN_HEADING.sub(hide, prose)
        paragraphs = [paragraph for paragraph in MARKDOWN_PARAGRAPH.finditer(prose, section.end(), end)
                      if re.match(re.escape(STRAP_LEAD) + r'\b', ' '.join(paragraph[0].split()))]
        self.assertEqual(len(paragraphs), 1,
                         f'Expected one visible paragraph beginning {STRAP_LEAD!r} in {STRAP_SECTION!r}')

        (block, lines), = blocks
        closing = lines[-1].strip() if lines else ''
        self.assertTrue(closing.startswith(block['fence']) and not closing.strip(block['marker']),
                        'Expected a closed SPICE fence for the four-net CDL example')
        return ''.join(lines[:-1]), block, paragraphs[0]

    def strap_instructions(self, paragraph):
        prose = ' '.join(paragraph.split())
        candidates = [match for match in STRAP_VERB.finditer(prose) if match['verb']]
        verbs = [match['verb'].lower() for match in candidates]
        for verb in STRAP_CLAUSES:
            self.assertEqual(verbs.count(verb), 1,
                             f'Expected one {verb} instruction in the default nMOS strap paragraph')
        self.assertEqual(prose[:candidates[0].start()], STRAP_LEAD + ', ', 'Invalid default strap lead-in')

        operands = {}
        ends = [match.start() for match in candidates[1:]] + [len(prose)]
        for verb, candidate, end in zip(verbs, candidates, ends):
            clause = re.fullmatch(STRAP_CLAUSES[verb], prose[candidate.start():end].strip())
            self.assertIsNotNone(clause, f'Malformed {verb} instruction in the default nMOS strap paragraph')
            operands[verb] = clause.groups()
        return operands

    def resolve_one(self, cdl, top):
        spec, public, ignored = mixed_reference(cdl, top)
        self.assertEqual(ignored, [], f'Unexpected external CDL in {top}')
        self.assertEqual(len(spec['devices']), 1, f'Expected one resolved device in {top}')
        return spec['devices'][0], public

    def compare_default_strap(self, page, reference):
        cdl, _, paragraph = self.strap_example(page)
        instructions = self.strap_instructions(paragraph[0])
        net, *tied_pins, named_instance = instructions['use']
        remove, named_top = instructions['remove']
        label, = instructions['label']
        distinct = instructions['keep']

        definitions, ignored = netlist_ref.subcircuits(cdl)
        self.assertEqual(ignored, [], 'Unexpected external CDL in the guide example')
        self.assertIn('top', definitions, 'Expected a TOP declaration in the guide example')
        top, ports, body = definitions['top']
        self.assertEqual(len(body), 1, 'Expected one instance in the guide example')
        instance, *nodes, target = body[0]
        self.assertEqual((top, instance), (named_top, named_instance),
                         'Default strap instructions must name the printed top and instance')
        self.assertTrue(instance.startswith('X') and target.lower() in definitions,
                        'Expected the guide instance to call a printed unit')
        _, pins, _ = definitions[target.lower()]
        self.assertEqual(len(nodes), len(pins), 'Guide instance must wire each printed pin')
        self.assertIn(remove, ports, 'Default strap removal must name a printed public port')
        self.assertTrue(len(set(tied_pins)) == 2 and set(tied_pins) <= set(pins),
                        'Default strap tie must name two different printed pins')

        ports.remove(remove)
        for pin in tied_pins:
            nodes[pins.index(pin)] = net
        body[0] = [instance, *nodes, target]
        edited = '\n'.join(line for name, formal, cards in definitions.values()
                           for line in (' '.join(('.subckt', name, *formal)),
                                        *map(' '.join, cards), '.ends ' + name))
        device, public = self.resolve_one(edited, top)

        expected_ports, expected_device, expected_public = reference
        self.assertEqual(ports, expected_ports,
                         f"Default strap public ports expected {' '.join(expected_ports)}, got {' '.join(ports)}")
        self.assertEqual((device['device'], device['parameters']),
                         (expected_device['device'], expected_device['parameters']))
        actual_pins = device['terminals']
        expected_pins = expected_device['terminals']
        self.assertCountEqual(distinct, ('D', 'G'), 'Default strap must name D and G as distinct pins')
        drain, gate = distinct
        self.assertNotEqual(actual_pins[drain], actual_pins[gate], f'{drain} and {gate} must be on distinct nets')

        display = {resolved: name if name in ports else f'private {name}' for name, resolved in public.items()}
        differences = [f'{pin} expected {want}, got {display.get(actual_pins[pin], actual_pins[pin])}'
                       for pin, want in sorted(expected_pins.items()) if actual_pins[pin] != want]
        self.assertEqual(actual_pins, expected_pins, 'Default strap pin wiring: ' + ', '.join(differences))
        self.assertEqual(public, expected_public, 'Default strap public net names differ')
        joined, other = (actual_pins[pin] for pin in tied_pins)
        self.assertEqual(other, joined, 'Default strap pins must resolve to one joined net')
        self.assertEqual(label, joined, f'Default strap joined-metal label expected {joined}, got {label}')
        return ports, actual_pins

    def test_default_strap_guide_resolves_to_the_tied_fixture(self):
        root = release.ROOT
        selection = release.Projection(root/'tech')
        contracts = release.device_contracts(root)
        if 'separate' not in selection.body_modes or limits.selected_loaded_range(selection, contracts) is None:
            self.skipTest('The four-net CDL example requires loaded DC and independent body placement')

        fixture = (root/'checks/drc/thkox_body.cdl').read_text(encoding='utf-8')
        top = 'body_n_tied'
        expected, public = self.resolve_one(fixture, top)
        _, ports, _ = netlist_ref.subcircuits(fixture)[0][top]
        aliases = {'D': 'DN', 'G': 'GN'}
        reference = ([aliases.get(port, port) for port in ports],
                     dict(expected, terminals={pin: aliases.get(net, net)
                                               for pin, net in expected['terminals'].items()}),
                     {aliases.get(name, name): aliases.get(net, net) for name, net in public.items()})

        page = (root/'docs/guide/thick-oxide.md').read_text(encoding='utf-8')
        original = self.compare_default_strap(page, reference)
        _, block, paragraph = self.strap_example(page)
        end = paragraph.start() + len(paragraph[0].rstrip())

        def edit(pattern, replacement):
            matches = list(re.finditer(pattern, paragraph[0]))
            self.assertEqual(len(matches), 1, f'Expected one control operand matching {pattern!r}')
            match, = matches
            start, end = (paragraph.start() + index for index in match.span())
            return page[:start] + replacement + page[end:]

        for pattern, replacement, diagnosis in (
            (r'\bS(?=\s+and\s+B\s+positions\b)', 'D',
             'pin wiring: D expected DN, got VSS, S expected VSS, got private LO_MIRROR_IN'),
            (r'`LO_MIRROR_IN`(?=\s+from\s+the\s+`TOP`)', '`GN`',
             'public ports expected DN GN VSS, got DN LO_MIRROR_IN VSS'),
            (r'`VSS`(?=\s*\.\s+Keep\b)', '`VCORE`',
             'joined-metal label expected VSS, got VCORE'),
            (r'`VSS`(?=\s+in\s+both\b)', '`vss`',
             'Malformed use instruction'),
        ):
            with self.subTest(replacement=replacement):
                with self.assertRaisesRegex(AssertionError, re.escape(diagnosis)):
                    self.compare_default_strap(edit(pattern, replacement), reference)

        for verb, extra in (
            ('use', 'use `V-SS` in both the S and B positions of `XN`.'),
            ('remove', 'Remove `GN!` from the `TOP` pin list.'),
            ('label', 'label the joined metal `V-CORE`.'),
            ('keep', 'Keep drain and gate on distinct nets in either case.'),
        ):
            with self.subTest(duplicate=verb):
                with self.assertRaisesRegex(AssertionError, f'Expected one {verb} instruction'):
                    self.compare_default_strap(page[:end] + ' ' + extra + page[end:], reference)

        decoy = (f'<!--\n## {STRAP_SECTION}\n\n```spice\ninvalid CDL\n```\n\n'
                 f'{STRAP_LEAD}, use the wrong net.\n-->\n\n')
        inline_decoy = '<!--\nlabel the joined metal `VCORE`.\n-->'
        self.assertEqual(self.compare_default_strap(
            decoy + page[:end] + ' ' + inline_decoy + page[end:], reference), original)
        duplicate_fence = page[:block.end()] + '\n\n```spice\ninvalid CDL\n```' + page[block.end():]
        with self.subTest(control='duplicate SPICE fence'):
            with self.assertRaisesRegex(AssertionError, 'Expected one visible SPICE fence'):
                self.compare_default_strap(duplicate_fence, reference)

        paragraph_diagnosis = re.escape(
            f'Expected one visible paragraph beginning {STRAP_LEAD!r} in {STRAP_SECTION!r}')
        start, stop = paragraph.span()
        duplicate_paragraph = page[:start] + f'{STRAP_LEAD}, use the wrong net.\n\n' + page[start:]
        with self.subTest(control='duplicate paragraph within section'):
            with self.assertRaisesRegex(AssertionError, paragraph_diagnosis):
                self.compare_default_strap(duplicate_paragraph, reference)

        next_heading = '\n## Routed LVS and parasitic extraction\n'
        after_heading = page.index(next_heading, stop) + len(next_heading)
        moved_paragraph = page[:start] + page[stop:after_heading] + '\n' + page[start:stop] + page[after_heading:]
        with self.subTest(control='paragraph moved after next heading'):
            with self.assertRaisesRegex(AssertionError, paragraph_diagnosis):
                self.compare_default_strap(moved_paragraph, reference)

        distinct = 'Keep D and G on distinct nets in either case.'
        for boundary in ('\n\n', '\n### Other wiring\n', '\nOther wiring\n------------\n',
                         '\nOther wiring\n============\n'):
            with self.subTest(boundary=boundary):
                separated = edit(r'Keep\s+D\s+and\s+G\s+on\s+distinct\s+nets\s+in\s+either\s+case\.',
                                 boundary + distinct)
                with self.assertRaisesRegex(AssertionError, 'Expected one keep instruction'):
                    self.compare_default_strap(separated, reference)

        rewrapped = '\n'.join(paragraph[0].split())
        self.assertEqual(self.compare_default_strap(page[:paragraph.start()] + rewrapped + page[end:],
                                                    reference), original)
        self.assertEqual(self.compare_default_strap(page, reference), original)
