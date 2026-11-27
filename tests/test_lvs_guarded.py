# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Guarded MOS expectations written independently of the reference reader."""
import contextlib
from decimal import Decimal
import io
import itertools
import json
from pathlib import Path
import random
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout import netlist_ref as n
from tools import zpdk45_lvs as cli


BASE = '.subckt TOP D G S B\nX0 D G S B nfet_core_x w=370n l=52.5n nf=4 m=3\n.ends TOP\n'


def nested(text):
    return (text.replace('TOP', 'LEAF') +
            '.subckt TOP D G S B\nXcell D G S B LEAF\n.ends TOP\n')


def refusals():
    cases = [(BASE.replace('nfet_core_x', 'absent'), 'NOT_SUPPORTED_ELEMENT_OR_HIERARCHY'),
             (BASE.replace('X0 D G S B', 'X0 D G S'), 'WRONG_NODE_COUNT: nfet_core'),
             (BASE.replace('X0 D G S B', 'X0 D G S B D'), 'WRONG_NODE_COUNT: nfet_core'),
             (BASE.replace('X0 ', 'X '), 'MISSING_INSTANCE_NAME'),
             (BASE.replace('w=370n', 'w=370n unknown=1'), 'UNSUPPORTED_PARAMETER'),
             (BASE.replace('w=370n', 'w=370n W=370n'), 'DUPLICATE_PARAMETER'),
             (BASE.replace('w=370n', 'w=bad'), 'MALFORMED_NUMBER'),
             (BASE.replace('w=370n', 'w=361n'), 'NOT_DBU: W'),
             (BASE.replace('w=370n', 'w=364n'), 'OFF_GRID: W'),
             (BASE.replace('l=52.5n', 'l=51n'), 'OFF_GRID: L'),
             (BASE.replace('l=52.5n', 'l=50.01n'), 'NOT_DBU: L')]
    for key in ('w', 'l', 'nf', 'm'):
        cases.append((re.sub(r' '+key+r'=\S+', '', BASE), 'MISSING_PARAMETER: '+key.upper()))
    for key, values in {'w': ('350n', '80010n'), 'l': ('47.5n', '20002.5n'),
                        'nf': ('0', '-1', '65'), 'm': ('0', '-1', '101')}.items():
        for value in values:
            cases.append((re.sub(key+r'=\S+', key+'='+value, BASE), 'OUT_OF_RANGE: '+key.upper()))
    for key in ('nf', 'm'):
        cases.append((re.sub(key+r'=\S+', key+'=1.5', BASE), 'NOT_INTEGER: '+key.upper()))
    for key in ('as', 'ad', 'ps', 'pd'):
        for value, cause in (('bad', 'MALFORMED_NUMBER'), ('-1p', 'NEGATIVE_JUNCTION_PARAMETER'),
                             ('0 '+key.upper()+'=1p', 'DUPLICATE_PARAMETER')):
            cases.append((BASE.replace('w=370n', 'w=370n '+key+'='+value), cause))
    return cases


class GuardedReference(unittest.TestCase):
    def test_explicit_junction_terms_are_validated_and_do_not_change_lvs(self):
        for model in ('nfet_core', 'pfet_core'):
            base = BASE.replace('nfet_core', model)
            for geometry in ('as=2p ad=3p ps=8u pd=10u', 'AS=0 AD=0 PS=0 PD=0',
                             "as='2 * 1p' ad=3p ps=8u pd=10u"):
                explicit = base.replace('w=370n', geometry+' w=370n')
                for plain, changed in ((base, explicit), (nested(base), nested(explicit))):
                    with self.subTest(model=model, geometry=geometry, nested=plain != base):
                        self.assertEqual(n.parse_hierarchical(changed, 'TOP'), n.parse_hierarchical(plain, 'TOP'))
                        self.assertEqual(cli.netgen_reference_spice(changed, 'TOP'),
                                         cli.netgen_reference_spice(plain, 'TOP'))

    def test_independent_mapping_and_forms(self):
        for model in ('nfet_core', 'pfet_core'):
            base = BASE.replace('nfet_core', model)
            forms = [base, base.replace('370n', '0.37u'),
                     base.replace('370n', "'92.5 * 4 * 1e-9'"),
                     base.replace(' l=', '\n+ l=').upper()]
            for text in forms:
                actual, ignored = n.parse_hierarchical(text, 'TOP')
                self.assertEqual(ignored, [])
                self.assertEqual(actual, dict(schema_version=2, circuit='TOP',
                    expected_nets=[['D'], ['G'], ['S'], ['B']], devices=[dict(
                        name='X0', device=model, terminals=dict(D='D', G='G', S='S', B='B'),
                        parameters=dict(W=Decimal('92.5'), L=Decimal('52.5'), NF=4, M=3))]))
                child = n.parse_hierarchical(nested(text), 'TOP')[0]['devices'][0]
                self.assertEqual({k: v for k, v in child.items() if k != 'name'},
                                 {k: v for k, v in actual['devices'][0].items() if k != 'name'})

    def test_contract_corners_counts_grid_and_seeded_samples(self):
        from generators.symbols.generate import resolved_specifications
        rng = random.Random(110045)
        for contract in n.contracts():
            axes = resolved_specifications(contract, n.ROOT)
            if 'values' in axes['L']:
                w = axes['W']
                points = itertools.product(
                    (w['min'], w['min'] + w['grid'], w['max']), axes['L']['values'],
                    (axes['NF']['min'],), (axes['M']['min'],))
            else:
                # Contract nm ranges; expected per-finger geometry is never obtained
                # from the parser, its helper, or the guarded call renderer.
                bounds = {k: tuple(Decimal(str(v[b])) for b in ('min', 'max', 'grid'))
                          for k, v in axes.items()}
                points = list(itertools.product(*[(a, b) for a, b, _ in bounds.values()]))
                points += [tuple(rng.randint(int(lo/step), int(hi/step))*step
                                 for lo, hi, step in bounds.values()) for _ in range(12)]
                for count in range(1, 101):
                    points.append((Decimal('92.5'), Decimal('52.5'), min(count, 64), count))
            for point in points:
                expected = dict(zip(axes, point))
                w, length, nf, m = (expected[k] for k in ('W', 'L', 'NF', 'M'))
                text = (f'.subckt TOP D G S B\nX0 D G S B {contract["spice_model"]}_x '
                        f'w={w*nf}n l={length}n nf={nf} m={m}\n.ends\n')
                with self.subTest(model=contract['name'], parameters=expected):
                    self.assertEqual(n.parse(text, 'TOP')[0]['devices'][0]['parameters'], expected)

    def test_refusals_flat_nested_and_cli_before_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'reference.spice'
            report = Path(directory)/'report'
            args = ['--layout', 'unused', '--netlist', str(path), '--cell', 'TOP', '--report', str(report)]
            with patch.object(cli, 'run', return_value=0) as run:
                path.write_text(BASE)
                self.assertEqual(cli.main(args), 0)
                run.assert_called_once()
                for base, cause in refusals():
                    for text in (base, nested(base)):
                        with self.subTest(cause=cause, text=text):
                            with self.assertRaisesRegex(ValueError, re.escape(cause)):
                                n.parse_hierarchical(text, 'TOP')
                            run.reset_mock(); path.write_text(text)
                            errors = io.StringIO()
                            with contextlib.redirect_stderr(errors):
                                self.assertEqual(cli.main(args), 2)
                            self.assertIn(cause, errors.getvalue())
                            run.assert_not_called()
                            self.assertFalse(report.exists())

    def test_library_contents_and_alias_shadowing_refused(self):
        libraries = ['.lib tt\n'+BASE+'\n.endl tt', '.model anything nmos\n'+BASE,
                     BASE+'.subckt nfet_core_x D G S B\n.ends\n',
                     BASE+'.subckt pfet_core_x D G S B w=1u\n.ends\n']
        for text in libraries:
            for reader in (n.parse, n.parse_hierarchical):
                with self.subTest(text=text, reader=reader.__name__):
                    with self.assertRaisesRegex(ValueError, '^LIBRARY_DEFINITION_NOT_SUPPORTED$'):
                        reader(text, 'TOP')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'library.spice'
            layout = Path(directory)/'layout.gds'; layout.touch()
            setup = Path(directory)/'setup.tcl'; setup.touch()
            for mode in ('netlist', 'routed-netlist'):
                for text in libraries:
                    path.write_text(text)
                    errors = io.StringIO()
                    with patch.object(cli, 'run') as run, patch.object(cli.subprocess, 'run') as native, \
                            contextlib.redirect_stderr(errors):
                        code = cli.main(['--layout', str(layout), '--'+mode, str(path), '--cell', 'TOP',
                                         '--report', str(Path(directory)/'report'), '--netgen-setup', str(setup)])
                    self.assertEqual(code, 2)
                    self.assertIn('LIBRARY_DEFINITION_NOT_SUPPORTED', errors.getvalue())
                    run.assert_not_called(); native.assert_not_called()

    def test_selectors_never_opened(self):
        original = Path.read_text
        reads = []
        def read(path, *args, **kwargs):
            reads.append(path)
            return original(path, *args, **kwargs)
        text = '.include missing.lib\n.lib other.lib tt\n'+BASE
        with patch.object(Path, 'read_text', read):
            spec, ignored = n.parse_hierarchical(text, 'TOP')
        self.assertEqual(ignored, ['.include missing.lib', '.lib other.lib tt'])
        self.assertEqual(spec['devices'][0]['parameters']['NF'], 4)
        self.assertFalse(any(p.suffix == '.lib' for p in reads))

    def test_contract_alias_not_a_hand_list(self):
        contracts = n.contracts()
        contracts[0] = dict(contracts[0], spice_model='renamed')
        with patch.object(n, 'contracts', return_value=contracts):
            actual = n.parse(BASE.replace('nfet_core_x', 'renamed_x'), 'TOP')[0]
        self.assertEqual(actual['devices'][0]['device'], 'nfet_core')

    def test_routed_mapping_and_refusals(self):
        for text in (BASE, nested(BASE)):
            spice, ports = cli.netgen_reference_spice(text, 'TOP')
            self.assertEqual(ports, ['D', 'G', 'S', 'B'])
            self.assertIn('M0 D G S B nfet_core W=370n L=52.5n NF=4 M=3', spice)
            for bad, cause in refusals():
                with self.assertRaisesRegex(ValueError, re.escape(cause)):
                    cli.netgen_reference_spice(nested(bad) if text != BASE else bad, 'TOP')
        with self.assertRaisesRegex(ValueError, 'EXTERNAL_ROUTED_REFERENCE_CARD'):
            cli.netgen_reference_spice('.include missing.lib\n'+BASE, 'TOP')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'reference.cdl'
            layout = Path(directory)/'layout.gds'; layout.touch()
            setup = Path(directory)/'setup.tcl'; setup.touch()
            for text, cause in refusals():
                path.write_text(nested(text))
                errors = io.StringIO()
                with patch.object(cli.subprocess, 'run') as native, contextlib.redirect_stderr(errors):
                    code = cli.main(['--layout', str(layout), '--routed-netlist', str(path), '--cell', 'TOP',
                                     '--report', str(Path(directory)/'report'), '--netgen-setup', str(setup)])
                self.assertEqual(code, 2)
                self.assertIn(cause, errors.getvalue())
                native.assert_not_called()

    def test_registered_circuits_and_controls(self):
        from checks.lvs.netlist.guarded_cases import registered_cases, mode_cases
        rows = registered_cases()
        self.assertEqual([r[3] for r in rows], [0]*6+[1]*6)
        parsed = {}
        for name, case, text, code, _ in rows:
            actual = n.parse_hierarchical(text, case['name'])[0]
            parsed[name] = actual
            if code == 0:
                self.assertEqual(actual, case['reference'])
            elif name != 'open':
                self.assertNotEqual(actual, case['reference'])
        inv = parsed['inverter_guarded']['devices']
        mirror = parsed['mirror_guarded']['devices']
        self.assertEqual([d['terminals'] for d in inv],
                         [dict(D='Y', G='A', S='VSS', B='VSS'), dict(D='Y', G='A', S='VDD', B='VDD')])
        self.assertEqual([d['terminals'] for d in mirror],
                         [dict(D='REF', G='REF', S='VSS', B='VSS'), dict(D='OUT', G='REF', S='VSS', B='VSS')])
        self.assertEqual(parsed['open'], parsed['inverter_guarded'])
        open_case = next(case for name, case, *_ in rows if name == 'open')
        inv_case = rows[0][1]
        self.assertEqual(set(inv_case['shapes'])-set(open_case['shapes']), {inv_case['escapes'][0]})
        self.assertEqual(parsed['drain_gate']['devices'][1]['terminals'], dict(D='REF', G='OUT', S='VSS', B='VSS'))
        self.assertEqual(parsed['width']['devices'][0]['parameters']['W']-inv[0]['parameters']['W'], Decimal('2.5'))
        self.assertEqual(parsed['nf']['devices'][0]['parameters'], dict(W=2000, L=100, NF=2, M=3))
        self.assertEqual(parsed['m']['devices'][0]['parameters'], dict(W=1000, L=100, NF=4, M=2))
        self.assertEqual(parsed['polarity']['devices'][1]['device'], 'nfet_core')
        modes = mode_cases()
        self.assertEqual(len(modes), 6)
        for _, case, text, code, _, mode in modes:
            actual = n.parse_hierarchical(text, case['name'])[0]
            self.assertEqual(len(actual['devices']), 2)
            if mode == 'routed-netlist':
                spice, _ = cli.netgen_reference_spice(text, case['name'])
                self.assertIn('nfet_core W=1000n L=50n NF=1 M=1', spice)



class XschemSelectors(unittest.TestCase):
    def setUp(self):
        import json
        from generators.klayout.pdk import library_selectors
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.inventory = Path(self.directory.name)/'selectors.json'
        self.selectors = library_selectors()
        self.inventory.write_text(json.dumps(self.selectors))
        patcher = patch.object(n, 'SELECTOR_INVENTORY', self.inventory)
        patcher.start()
        self.addCleanup(patcher.stop)

    def inside(self, card, hierarchy=False):
        text = nested(BASE) if hierarchy else BASE
        at = text.rindex('.ends')
        return text[:at]+card+'\n'+text[at:]

    def test_mixed_reference_refuses_unknown_library_in_subcircuit(self):
        with self.assertRaisesRegex(ValueError, 'UNSUPPORTED_LIBRARY_SELECTOR'):
            cli.mixed_reference(self.inside('.lib other.lib tt'), 'TOP')

    def test_all_library_sections_and_no_card_reads(self):
        original = Path.open
        opened = []
        def read(path, *args, **kwargs):
            opened.append(path)
            if path.suffix == '.lib':
                raise AssertionError('Reader opened a model library')
            return original(path, *args, **kwargs)
        for library, sections in self.selectors.items():
            for section, prefix, quote, hierarchy in itertools.product(
                    sections, ('', 'absent/'), ('', "'", '"'), (False, True)):
                card = '.lib '+quote+prefix+library+quote+' '+section
                with self.subTest(card=card, hierarchy=hierarchy), patch.object(Path, 'open', read):
                    text = self.inside(card, hierarchy)
                    actual, ignored = n.parse_hierarchical(text, 'TOP')
                    self.assertEqual(actual, n.parse_hierarchical(nested(BASE) if hierarchy else BASE, 'TOP')[0])
                    self.assertEqual(ignored, [card])
                    with self.assertRaisesRegex(ValueError, '^EXTERNAL_ROUTED_REFERENCE_CARD$'):
                        cli.netgen_reference_spice(text, 'TOP')
        self.assertIn(self.inventory, opened)

    def test_inside_refusals_before_native_commands(self):
        cards = [('.include zpdk45_mc.lib', 'UNSUPPORTED_DOT_CARD'),
                 ('.param W=1', 'UNSUPPORTED_DOT_CARD'),
                 ('.model example nmos', 'LIBRARY_DEFINITION_NOT_SUPPORTED'),
                 ('.lib tt', 'LIBRARY_DEFINITION_NOT_SUPPORTED'),
                 ('.lib other.lib tt', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib zpdk45_mc.lib unknown', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib zpdk45_mc.lib typ', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib zpdk45_passive.lib tt', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib zpdk45_mc.lib tt extra', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib "absent/zpdk45_mc.lib tt', 'UNSUPPORTED_LIBRARY_SELECTOR'),
                 ('.lib absent/zpdk45_mc.lib/ tt', 'UNSUPPORTED_LIBRARY_SELECTOR')]
        directory = Path(self.directory.name)
        source = directory/'reference.spice'
        layout = directory/'layout.gds'; layout.touch()
        setup = directory/'setup.tcl'; setup.touch()
        for (card, diagnostic), hierarchy, mode in itertools.product(cards, (False, True), ('netlist', 'routed-netlist')):
            source.write_text(self.inside(card, hierarchy))
            errors = io.StringIO()
            with self.subTest(card=card, hierarchy=hierarchy, mode=mode), \
                    patch.object(cli, 'run') as run, patch.object(cli.subprocess, 'run') as native, \
                    contextlib.redirect_stderr(errors):
                self.assertEqual(cli.main(['--layout', str(layout), '--'+mode, str(source),
                    '--cell', 'TOP', '--report', str(directory/'report'), '--netgen-setup', str(setup)]), 2)
                self.assertIn(diagnostic, errors.getvalue())
                run.assert_not_called(); native.assert_not_called()
                self.assertFalse((directory/'report').exists())

    def test_top_level_option_hint(self):
        text = BASE.replace('.subckt', '**.subckt').replace('.ends', '**.ends')
        for reader in (n.parse, n.parse_hierarchical, cli.netgen_reference_spice):
            with self.assertRaisesRegex(ValueError, 'EXPECTED_TOP_SUBCKT: set Xschem option top_is_subckt to true'):
                reader(text, 'TOP')

    def test_inventory_required_and_names_derived(self):
        import json
        card = '.lib renamed.lib renamed_section'
        self.inventory.write_text(json.dumps({'renamed.lib': ['renamed_section']}))
        self.assertEqual(n.parse(self.inside(card), 'TOP')[1], [card])
        self.inventory.unlink()
        with self.assertRaisesRegex(ValueError, 'MISSING_LIBRARY_SELECTOR_INVENTORY: run make pdk'):
            n.parse(self.inside(card), 'TOP')

    def test_quoted_selector_path_with_spaces(self):
        for quote in ('"', "'"):
            card = '.lib '+quote+'absent directory/zpdk45_mc.lib'+quote+' tt'
            for hierarchy in (False, True):
                self.assertEqual(n.parse_hierarchical(self.inside(card, hierarchy), 'TOP')[1], [card])

    def test_inventory_comes_from_library_section_headers(self):
        # Independent expectation: only section declarations, never selector calls.
        from generators.klayout.release import includes
        expected = {}
        for path in (n.ROOT/'models/lib').glob('*.lib'):
            if not includes(path.relative_to(n.ROOT).as_posix()):
                continue
            expected[path.name] = sorted(re.findall(r'^\.lib\s+(\w+)\s*$', path.read_text(), re.M | re.I))
        self.assertEqual(self.selectors, expected)

    def test_routed_grid_controls(self):
        from checks.lvs.netlist.guarded_cases import routed_dimension_cases
        rows = routed_dimension_cases()
        self.assertEqual([row[3] for row in rows], [0, 1, 1, 0, 1, 1])
        for identity, case, text, code, _, mode in rows:
            self.assertEqual(mode, 'routed-netlist')
            actual = n.parse(text, case['name'])[0]
            expected = dict(W=1000, L=1000, NF=1, M=1)
            if code:
                expected[identity[-1]] = Decimal('1002.5')
            self.assertEqual(actual['devices'][0]['parameters'], expected)
            self.assertEqual(actual['devices'][1]['parameters'], dict(W=1000, L=1000, NF=1, M=1))


class InstalledKitSelectors(unittest.TestCase):
    def test_flat_and_hierarchical_read_only_the_installed_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory)/'renamed-kit'
            inventory = kit/n.SELECTOR_INVENTORY_PATH
            inventory.parent.mkdir(parents=True)
            inventory.write_text(json.dumps({'installed.lib': ['nominal']}))
            library = kit/'absent directory/installed.lib'
            card = f'.lib "{library}" nominal'
            selected = BASE.replace('.ends', card+'\n.ends')
            original_open = Path.open

            def check_open(path, *args, **kwargs):
                self.assertNotEqual(path, library)
                self.assertNotEqual(path, n.SELECTOR_INVENTORY)
                return original_open(path, *args, **kwargs)

            for reader, text in ((n.parse, selected), (n.parse_hierarchical, nested(selected))):
                with self.subTest(reader=reader.__name__), patch.object(Path, 'open', check_open):
                    spec, ignored = reader(text, 'TOP', kit=kit)
                    self.assertEqual(spec['devices'][0]['device'], 'nfet_core')
                    self.assertEqual(ignored, [card])

            inventory.write_text(json.dumps({'installed.lib': 'nominal'}))
            with self.assertRaisesRegex(ValueError, 'MISSING_LIBRARY_SELECTOR_INVENTORY.*'+re.escape(str(kit))):
                n.parse(selected, 'TOP', kit=kit)
