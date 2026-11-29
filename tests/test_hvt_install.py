# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the high-threshold views from a relocated make pdk installation."""
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from importlib import import_module, util
import re
import shlex
import shutil
import struct
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tests.hvt_fit_fixture import guarded_run

from checks.guide.pages import HVT_INVERTER, NUMBER as DECIMAL_NUMBER
from checks.pex import complete_record, qualification
from examples.analog.sim.benches import _physical_cards, _strip_inline_comment
from generators.klayout import generate, lvs, netlist_ref, pdk
from generators.pcells.contracts import load_contracts
from generators.klayout import release
from tests.test_stdcell_gds import geometry
from tools import zpdk45_drc, zpdk45_lvs

# The selector subprocess took 0.852 s under load. Allow about three times that.
SELECTOR_SECONDS = 2.6

EXAMPLE = Path('examples/analog/hvt_inverter')
LIBRARIES = Path('libs.tech/ngspice')
INVENTORY = Path('libs.tech/klayout/lvs/library_selectors.json')
BENCHES = ('leakage_in_0.cir', 'leakage_in_1.cir', 'delay.cir')
INVERTERS = {'svt': 'inv_svt', 'hvt': 'inv_hvt'}
CONDITION_UNITS = {'temperature': '°C', 'supply': 'V', 'load': 'fF'}


@contextmanager
def changed_file(path, mutate):
    original = path.read_bytes()
    try:
        if mutate is None:
            path.unlink()
        else:
            path.write_bytes(mutate(original))
        yield
    finally:
        path.write_bytes(original)


def gds_layer(layer):
    return struct.pack('>HBBh', 6, 13, 2, layer)


def gds_box(x1, y1, x2, y2):
    return struct.pack('>HBB10i', 44, 16, 3, x1, y1, x1, y2, x2, y2, x2, y1, x1, y1)


def bench_cards(filename, text):
    """Read top-level cards by source line number and collect subcircuit headers."""
    cards = []
    # SPICE reserves the first line for the title.
    for number, raw in enumerate(text.splitlines()[1:], 2):
        physical = _physical_cards(raw)
        if not physical:
            continue
        line, = physical
        if line.endswith('\\'):
            raise ValueError(f'{filename}:{number}: unsupported trailing backslash')
        line = _strip_inline_comment(line)
        if any(token[0] == '//' for token in re.finditer(r"""'[^']*(?:'|$)|"[^"]*(?:"|$)|//""", line)):
            raise ValueError(f'{filename}:{number}: unsupported inline // comment')
        if line.startswith('+') and cards:
            first, previous = cards[-1]
            cards[-1] = first, previous + ' ' + line[1:].lstrip()
        elif line:
            cards.append((number, line))

    top, headers = {}, []
    depth = 0
    control = ended = False
    for number, line in cards:
        line = line.lower()
        conditional = re.match(r'^\.(?:if|elseif|else|endif)\b', line)
        if conditional:
            raise ValueError(f'{filename}:{number}: unsupported {conditional[0]} directive')
        if (options := re.match(r'^\.options?\b', line)) and re.search(
                r'(?:^|[\s,])temp(?=[\s,=]|$)', line[options.end():]):
            raise ValueError(f'{filename}:{number}: unsupported {options[0]} temp setting')
        if control and re.match(r'^set\s+temp(?=[\s=]|$)', line):
            raise ValueError(f'{filename}:{number}: unsupported set temp in .control')
        card = re.sub(r'^\.temp\s*=\s*', '.temp ', line).split()
        tag = card[0]
        if tag == '.control':
            control = True
        elif tag == '.endc':
            control = False
        elif not control and not ended:
            if tag == '.subckt':
                if depth == 0:
                    headers.append(card)
                depth += 1
            elif tag == '.ends':
                depth -= 1
            elif depth == 0:
                if tag == '.end':
                    ended = True
                else:
                    top[number] = card
    return top, headers


def one_card(errors, label, cards, description, *, alternatives=()):
    if len(cards) == 1:
        return cards[0]
    found = '; '.join(' '.join(card) for card in (cards or alternatives)) or 'none'
    errors.append(f'{label}: expected {description}, observed {found}')


def inverter_pins(filename, top, headers, errors):
    dut_pins = {}
    instances = [card for card in top if card[0].startswith('x')]
    for family, cell in INVERTERS.items():
        label = f'{filename} {family.upper()} DUT'
        header = one_card(errors, label, [card for card in headers if card[1:2] == [cell]],
                          f'one .subckt header for {cell}')
        instance = one_card(errors, label, [card for card in instances if card[-1] == cell],
                            f'one top-level instance of {cell}', alternatives=instances)
        if header and instance:
            pins, nets = header[2:], instance[1:-1]
            if len(pins) != 4 or set(pins) != {'vdd', 'vss', 'in', 'out'} or len(nets) != len(pins):
                errors.append(f'{label}: expected nets for VDD, VSS, IN and OUT, '
                              f'observed ports {pins} and nets {nets}')
            else:
                dut_pins[family] = dict(zip(pins, nets))
    return dut_pins


def selector_inventory(netlist, source):
    script = ('import sys; from generators.klayout.netlist_ref import load_hierarchical; '
              '_, ignored = load_hierarchical(sys.argv[1], "INV_HVT"); print(*ignored)')
    return guarded_run([sys.executable, '-B', '-c', script, netlist], cwd=source,
                       capture_output=True, text=True, timeout=SELECTOR_SECONDS,
                       operation='HVT selector inventory')


class HVTInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.kit = pdk.build(cls.work/'pdk').rename(cls.work/'relocated')
        cls.klayout = cls.kit/'libs.tech/klayout'
        # Load the relocated package with its own relative imports. The source
        # fit reader is frozen with the full technology used during the fit.
        package = '_relocated_pcells'
        spec = util.spec_from_file_location(package, cls.kit/'generators/pcells/__init__.py')
        module = util.module_from_spec(spec)
        sys.modules[package] = module
        def unload():
            for name in list(sys.modules):
                if name == package or name.startswith(package+'.'):
                    del sys.modules[name]
        cls.addClassCleanup(unload)
        spec.loader.exec_module(module)
        cls.reader = import_module(package+'.contracts')
        cls.pcells = import_module(package+'.zpdk45_pcells')
        cls.thresholds = import_module(package+'.hvt_rules')

    def test_relocated_kit(self):
        for check in (self.check_contracts_and_effective_technology,
                      self.check_hvt_change_invalidates_both_deck_caches,
                      self.check_installed_libraries_symbols_and_selector_inventory,
                      self.check_matched_inverter_views, self.check_bench_conditions):
            with self.subTest(check=check.__name__):
                check()

    def check_contracts_and_effective_technology(self):
        loaded = self.reader.load_contracts(self.kit)
        original = load_contracts()
        pcells = self.pcells.contracts(self.kit)
        extraction = lvs.mos_specification(lvs.load_tech(self.kit/'tech'))['devices']
        setup = (self.klayout/'lvs/zpdk45_setup.tcl').read_text()
        for name, polarity in [('nfet_hvt', 'nmos'), ('pfet_hvt', 'pmos')]:
            self.assertEqual(loaded[name], original[name], 'HVT contract differs from source')
            self.assertEqual(pcells[name], loaded[name], 'PCell contract differs from installed contract')
            self.assertEqual(extraction[name]['well'], loaded[name]['well'], 'LVS well differs from contract')
            for circuit in (1, 2):
                self.assertIn(f'model "-circuit{circuit} {name}" {polarity}\n', setup, 'Netgen alias missing')

        hvt_path = Path('tech/hvt.json')
        source = (pdk.ROOT/hvt_path).read_bytes()
        projection = release.Projection()
        if not projection.oxide:
            source = (json.dumps(projection.data['hvt.json'], indent=2, ensure_ascii=False)+'\n').encode()
        self.assertEqual((self.kit/hvt_path).read_bytes(), source,
                         'Installed PCell technology input differs from source')
        doc = generate.load_tech(self.kit/'tech')
        rules = doc['rules.json']['rules']
        ids = [rule['id'] for rule in rules]
        self.assertEqual(len(ids), len(set(ids)), 'Duplicate effective rule ID')
        self.assertNotIn('PRJ.VTG.1', ids, 'Superseded rule remains active')
        self.assertEqual(set(ids), self.thresholds.load_rules(self.kit).rules.keys(), 'DRC and PCell rule inventories differ')
        coverage, = (rule for rule in rules if rule['kind'] == 'whole_gate_single_marker')
        self.assertEqual(coverage.get('supersedes'), 'PRJ.VTG.1', 'Missing explicit threshold supersession')

        outputs = re.findall(r'\.output\("([^"]+)"', (self.klayout/'drc/zpdk45.drc').read_text())
        self.assertIn(coverage['id'], outputs, 'DRC deck omits threshold coverage')
        self.assertCountEqual(outputs, [rule['id'] for rule in generate.output_rules(doc)],
                              'DRC deck outputs differ from the active rules')

    def check_hvt_change_invalidates_both_deck_caches(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.work)))
        for relative in ('tech', 'devices', 'libs.tech/klayout'):
            shutil.copytree(self.kit/relative, root/relative)
        with (patch.object(generate, 'generate', wraps=generate.generate) as drc_generate,
              patch.object(lvs, 'generate', wraps=lvs.generate) as lvs_generate):
            drc, _ = zpdk45_drc.deck(root, root/'tech')
            extraction = zpdk45_lvs.deck(root, root/'tech')
            self.assertEqual(drc_generate.call_count, 0, 'DRC cache missed with installed inputs')
            self.assertEqual(lvs_generate.call_count, 0, 'LVS cache missed with installed inputs')
        drc_before = drc.read_text()
        lvs_before = extraction.read_text()
        tech = root/'tech/hvt.json'
        hvt = json.loads(tech.read_text())
        hvt['rules'][0]['provenance']['justification'] += ' Cache identity control.'
        tech.write_text(json.dumps(hvt))

        zpdk45_drc.deck(root, root/'tech')
        zpdk45_lvs.deck(root, root/'tech')
        for name, path, before, prefix in (
                ('DRC', drc, drc_before, '# INPUT_SHA256 hvt.json '),
                ('LVS', extraction, lvs_before, '# tech SHA-256 ')):
            fingerprint = re.compile(rf'^{re.escape(prefix)}[a-f0-9]{{64}}$', re.M)
            old, = fingerprint.findall(before)
            new, = fingerprint.findall(path.read_text())
            self.assertNotEqual(old, new, f'{name} cache retained the stale HVT identity')

    def check_installed_libraries_symbols_and_selector_inventory(self):
        library_dir = self.kit/LIBRARIES
        symbol_dir = self.kit/'libs.tech/xschem/zpdk45'
        inventory = self.kit/INVENTORY
        selectors = json.loads(inventory.read_text())
        for name in ('zpdk45_hvt.lib', 'zpdk45_hvt_x.lib'):
            self.assertEqual((library_dir/name).read_bytes(), (pdk.ROOT/'models/lib'/name).read_bytes(),
                             'Installed TT library differs from source')
            self.assertEqual(selectors.get(name), ['tt'], 'HVT inventory should advertise only TT')
            self.assertTrue((symbol_dir/f'model_selector_{Path(name).stem}_tt.sym').is_file(),
                            'HVT model selector symbol missing')
        for device in ('nfet_hvt', 'pfet_hvt'):
            for suffix in ('', '_x', '_unchecked'):
                self.assertTrue((symbol_dir/f'{device}{suffix}.sym').is_file(), 'HVT transistor symbol missing')
        selector = (symbol_dir/'model_selector_mixed_tt.sym').read_text()
        self.assertIn('[zpdk45_select zpdk45_mc.lib tt zpdk45_hvt_x.lib]', selector,
                      'Mixed Xschem selector differs from the installed TT pair')
        # The checkout inventory is exercised separately. Here the selector
        # parser must see the inventory in the isolated kit under test.
        with patch.object(netlist_ref, 'SELECTOR_INVENTORY', inventory):
            for name in ('zpdk45_mc.lib', 'zpdk45_hvt_x.lib'):
                netlist_ref.kit_selector(['.lib', str(library_dir/name), 'tt'])
            with self.assertRaisesRegex(ValueError, 'UNSUPPORTED_LIBRARY_SELECTOR'):
                netlist_ref.kit_selector(['.lib', 'zpdk45_hvt_x.lib', 'ss'])

    def check_bench_libraries(self, kit, filename):
        sim = kit/EXAMPLE/'sim'
        bench = (sim/filename).read_text()
        selectors = (shlex.split(line) for line in bench.splitlines() if line.startswith('.lib '))
        resolved = [((sim/path).resolve(), section) for _, path, section in selectors]
        self.assertEqual(resolved, [(kit/LIBRARIES/lib, 'tt') for lib in ('zpdk45_mc.lib', 'zpdk45_hvt_x.lib')],
                         f'{filename}: incorrect bench library selectors')
        for path, _ in resolved:
            self.assertTrue(path.is_file(), f'{filename}: missing installed library {path.name}')
        return bench

    def check_matched_inverter_views(self):
        example = self.kit/EXAMPLE
        tech = self.thresholds.load_rules(self.kit)
        shapes = {}
        references = {}
        for name, suffix in [('inv_svt', 'core'), ('inv_hvt', 'hvt')]:
            cdl = (example/'netlist'/f'{name}.cdl').read_text()
            self.assertEqual(cdl, (pdk.ROOT/EXAMPLE/f'{name}.cdl').read_text(), 'Installed CDL differs from source')
            cell = name.upper()
            references[cell], _ = netlist_ref.parse(cdl, cell, self.kit)
            schematic = (example/'schematic'/f'{cell}.sch').read_text()
            self.assertIn('C {model_selector_mixed_tt.sym}', schematic, 'Inverter mixed selector missing')
            for device in ('nfet', 'pfet'):
                self.assertIn(f'C {{{device}_{suffix}_x.sym}}', schematic, 'Inverter guarded symbol missing')

            rectangles, labels = geometry((example/'layout'/f'{name}.gds').read_bytes())
            self.assertTrue({'VDD', 'VSS', 'IN', 'OUT'} <= {pin[2] for pin in labels}, 'Inverter pin missing')
            family = name.removeprefix('inv_')
            marker = tech.drawings[tech.markers[family]]
            self.assertEqual(sum(box[:2] == marker for box in rectangles.elements()), 2,
                             'Inverter needs two markers of its threshold family')
            shapes[family] = (Counter((None if box[:2] == marker else box[:2], box[2:])
                                      for box in rectangles.elements()), labels)
        self.assertEqual(shapes['hvt'], shapes['svt'], 'Inverter geometry differs beyond threshold markers')

        for filename in BENCHES:
            bench = self.check_bench_libraries(self.kit, filename)
            for cell, reference in references.items():
                circuit = re.search(rf'^\.subckt {cell}\b.*?^\.ends {cell}$', bench, re.M | re.S)
                self.assertIsNotNone(circuit, 'Inverter subcircuit missing from bench')
                actual, _ = netlist_ref.parse(circuit.group(), cell, self.kit)
                self.assertEqual(actual, reference, 'Bench inverter differs from CDL')

    def simulation_paragraph(self):
        guide = pdk.ROOT/'docs/guide'/HVT_INVERTER
        _, heading, section = guide.read_text().partition('\n## Simulate both inverters\n')
        self.assertTrue(heading, f'{guide.name}: missing simulation section')
        return re.split(r'\n[ \t]*\n', section.lstrip(), maxsplit=1)[0]

    def guide_conditions(self, paragraph):
        conditions = {}
        for quantity, unit in CONDITION_UNITS.items():
            matches = re.findall(rf'(?<![\w.])({DECIMAL_NUMBER})\s+{unit}\b', paragraph)
            self.assertEqual(len(matches), 1,
                             f'{HVT_INVERTER} simulation {quantity}: expected one reading in {unit}, '
                             f'observed {matches}')
            conditions[quantity] = netlist_ref.number(matches[0])
        return conditions

    def bench_conditions(self, filename, expected):
        try:
            top_by_line, headers = bench_cards(filename, (self.kit/EXAMPLE/'sim'/filename).read_text())
        except ValueError as error:
            return {}, [str(error)]
        top = top_by_line.values()
        observed, errors = {}, []

        def compare(label, quantity, values):
            unit = CONDITION_UNITS[quantity]
            wanted = f'{expected[quantity]:f} {unit}'
            try:
                literal, = values
                if quantity == 'temperature' and not re.fullmatch(DECIMAL_NUMBER, literal):
                    raise ValueError('Expected a decimal temperature')
                if quantity == 'supply':
                    literal = literal.removesuffix('v')
                elif quantity == 'load' and not netlist_ref.NUMBER.fullmatch(literal):
                    # Keep a single f as the femto scale in a literal like 5f.
                    literal = literal.removesuffix('f')
                value = netlist_ref.number(literal)
            except ValueError:
                found = ' '.join(values) or 'none'
                errors.append(f'{label}: expected one value of {wanted}, observed {found}')
                return
            if quantity == 'load':
                value = value.scaleb(15)
            observed[label] = value
            if value != expected[quantity]:
                errors.append(f'{label}: expected {wanted}, observed {value.normalize():f} {unit}')

        label = f'{filename} temperature'
        temperature = one_card(errors, label, [card for card in top if card[0] == '.temp'],
                               f'one .temp card at {expected["temperature"]:f} °C')
        if temperature:
            compare(label, 'temperature', temperature[1:])

        dut_pins = inverter_pins(filename, top, headers, errors)
        for family, pins in dut_pins.items():
            ret = pins['vss']
            for quantity, pin, prefix, kind in (('supply', 'vdd', 'v', 'voltage source'),
                                                ('load', 'out', 'c', 'capacitor')):
                label = f'{filename} {family.upper()} {quantity}'
                node = pins[pin]
                if node == ret or any(other != family and nets[pin] == node for other, nets in dut_pins.items()):
                    errors.append(f'{label}: expected a dedicated {pin.upper()} net separate from VSS, '
                                  f'observed shared net {node}')
                    continue
                cards = [card for card in top if card[0].startswith(prefix)]
                endpoints = [node, ret]
                card = one_card(errors, label, [card for card in cards if node in card[1:3]],
                                f'one {kind} across {node} and {ret}', alternatives=cards)
                if card is None:
                    continue
                actual = card[1:3]
                if actual != endpoints and (quantity != 'load' or actual != endpoints[::-1]):
                    errors.append(f'{label}: expected connection {" ".join(endpoints)}, '
                                  f'observed {" ".join(card)}')
                    continue
                values = card[3:]
                if quantity == 'supply' and values[:1] == ['dc']:
                    values = values[1:]
                compare(label, quantity, values)
        return observed, errors

    def check_bench_conditions(self):
        expected = self.guide_conditions(self.simulation_paragraph())
        for filename in BENCHES:
            with self.subTest(bench=filename):
                _, errors = self.bench_conditions(filename, expected)
                self.assertFalse(errors, '\n'.join(errors))

    def test_relocated_kit_controls(self):
        for control in (self.control_contracts_and_technology, self.control_deck_caches,
                        self.control_libraries_and_symbols, self.control_inverter_views,
                        self.control_missing_hvt_library, self.control_bench_conditions,
                        self.control_unsupported_bench_cards):
            with self.subTest(control=control.__name__):
                control()

    def control_contracts_and_technology(self):
        setup = self.klayout/'lvs/zpdk45_setup.tcl'
        deck = self.klayout/'drc/zpdk45.drc'
        for path, mutate, error in (
                ('devices/hvt/nfet_hvt.json', lambda b: b.replace(b'nfet_hvt_x', b'nfet_hvt_y'),
                 'HVT contract differs from source'),
                (setup, lambda b: b.replace(b'model "-circuit1 nfet_hvt"', b'model "-circuit1 nfet_bad"'),
                 'Netgen alias missing'),
                ('tech/hvt.json', lambda b: b + b' ', 'Installed PCell technology input differs from source'),
                (deck, lambda b: b.replace(b'.output("PRJ.VT.1"', b'.output("PRJ.VTG.1"'),
                 'DRC deck omits threshold coverage'),
                (deck, lambda b: b.replace(b'.output("PRJ.VTH.1"', b'.output("PRJ.VTH.2"'),
                 'DRC deck outputs differ from the active rules')):
            with self.subTest(path=path, error=error), changed_file(self.kit/path, mutate):
                with self.assertRaisesRegex(AssertionError, error):
                    self.check_contracts_and_effective_technology()

        pcells = self.pcells.contracts(self.kit)
        pcells['nfet_hvt']['marker'] = 'vtg'
        with (patch.object(self.pcells, 'contracts', return_value=pcells),
              self.assertRaisesRegex(AssertionError, 'PCell contract differs from installed contract')):
            self.check_contracts_and_effective_technology()
        extracted = lvs.mos_specification(lvs.load_tech(self.kit/'tech'))
        extracted['devices']['pfet_hvt']['well'] = 'pwell'
        with (patch.object(lvs, 'mos_specification', return_value=extracted),
              self.assertRaisesRegex(AssertionError, 'LVS well differs from contract')):
            self.check_contracts_and_effective_technology()

        # Inject faults at the DRC reader output. Its input validator also
        # rejects malformed rule data before the install checks can see it.
        doc = generate.load_tech(self.kit/'tech')
        for mutate, error in (
                (lambda rules: rules.append(rules[0]), 'Duplicate effective rule ID'),
                (lambda rules: rules.append({'id': 'PRJ.VTG.1'}), 'Superseded rule remains active'),
                (lambda rules: rules.pop(0), 'DRC and PCell rule inventories differ'),
                (lambda rules: next(rule for rule in rules if rule['id'] == 'PRJ.VT.1').pop('supersedes'),
                 'Missing explicit threshold supersession')):
            changed = deepcopy(doc)
            mutate(changed['rules.json']['rules'])
            with (self.subTest(error=error),
                  patch.object(generate, 'load_tech', side_effect=[deepcopy(doc), changed]),
                  self.assertRaisesRegex(AssertionError, error)):
                self.check_contracts_and_effective_technology()

    def control_deck_caches(self):
        for name, cli, path, is_drc in (
                ('DRC', zpdk45_drc, self.klayout/'drc/zpdk45.drc', True),
                ('LVS', zpdk45_lvs, self.klayout/'lvs/zpdk45_lvs.rb', False)):
            with (self.subTest(deck=name), changed_file(path, lambda b: b + b'\n'),
                  self.assertRaisesRegex(AssertionError, f'{name} cache missed with installed inputs')):
                self.check_hvt_change_invalidates_both_deck_caches()

            original = cli.deck

            def retain_stale_deck(root, tech):
                if 'Cache identity control.' in (tech/'hvt.json').read_text():
                    cached = root/path.relative_to(self.kit)
                    return (cached, None) if is_drc else cached
                return original(root, tech)

            with (self.subTest(deck=name), patch.object(cli, 'deck', side_effect=retain_stale_deck),
                  self.assertRaisesRegex(AssertionError, f'{name} cache retained the stale HVT identity')):
                self.check_hvt_change_invalidates_both_deck_caches()

    def control_libraries_and_symbols(self):
        symbols = self.kit/'libs.tech/xschem/zpdk45'
        for path, mutate, error in (
                (self.kit/LIBRARIES/'zpdk45_hvt.lib', lambda b: b + b'\n', 'Installed TT library differs'),
                (self.kit/INVENTORY, lambda b: b.replace(b'"tt"', b'"ss"'), 'HVT inventory should advertise only TT'),
                (symbols/'model_selector_zpdk45_hvt_tt.sym', None, 'HVT model selector symbol missing'),
                (symbols/'pfet_hvt_unchecked.sym', None, 'HVT transistor symbol missing'),
                (symbols/'model_selector_mixed_tt.sym', lambda b: b.replace(b'zpdk45_hvt_x.lib', b'zpdk45_hvt.lib'),
                 'Mixed Xschem selector differs'),
                (self.kit/INVENTORY, lambda b: b.replace(b'"zpdk45_mc.lib"', b'"foreign.lib"'),
                 'UNSUPPORTED_LIBRARY_SELECTOR')):
            with self.subTest(path=path, error=error), changed_file(path, mutate):
                with self.assertRaisesRegex(ValueError if error == 'UNSUPPORTED_LIBRARY_SELECTOR'
                                            else AssertionError, error):
                    self.check_installed_libraries_symbols_and_selector_inventory()

        with (patch.object(netlist_ref, 'kit_selector', return_value=None),
              self.assertRaisesRegex(AssertionError, 'ValueError not raised')):
            self.check_installed_libraries_symbols_and_selector_inventory()

    def control_inverter_views(self):
        example = self.kit/EXAMPLE
        layout = example/'layout/inv_hvt.gds'
        bench = example/'sim/delay.cir'
        schematic = example/'schematic/INV_HVT.sch'
        tech = self.thresholds.load_rules(self.kit)
        hvt, svt = (tech.drawings[tech.markers[family]][0] for family in ('hvt', 'svt'))
        rectangles, _ = geometry(layout.read_bytes())
        _, _, x1, y1, x2, y2 = next(box for box in rectangles if box[0] != hvt)
        for path, mutate, error in (
                (example/'netlist/inv_hvt.cdl', lambda b: b + b'\n', 'Installed CDL differs'),
                (schematic, lambda b: b.replace(b'model_selector_mixed_tt.sym', b'foreign.sym'),
                 'Inverter mixed selector missing'),
                (schematic, lambda b: b.replace(b'pfet_hvt_x.sym', b'pfet_hvt.sym'), 'Inverter guarded symbol missing'),
                (layout, lambda b: b.replace(b'\x00\x06\x19\x06IN', b'\x00\x06\x19\x06XX'), 'Inverter pin missing'),
                (layout, lambda b: b.replace(gds_layer(hvt), gds_layer(svt)), 'Inverter needs two markers'),
                (layout, lambda b: b.replace(gds_box(x1, y1, x2, y2), gds_box(x1, y1, x2+1, y2), 1),
                 'Inverter geometry differs beyond threshold markers'),
                (bench, lambda b: re.sub(rb'(?m)^\.lib .*zpdk45_hvt_x\.lib tt\n', b'', b),
                 'incorrect bench library selectors'),
                (bench, lambda b: b.replace(b'.subckt INV_HVT ', b'.subckt INV_BAD '), 'Inverter subcircuit missing'),
                (bench, lambda b: b.replace(b'w=0.000001', b'w=0.0000011', 1), 'Bench inverter differs from CDL')):
            with (self.subTest(path=path, error=error), changed_file(path, mutate),
                  self.assertRaisesRegex(AssertionError, error)):
                self.check_matched_inverter_views()

    def control_missing_hvt_library(self):
        kit = self.work/'missing-library'
        shutil.copytree(self.kit, kit)
        name = 'zpdk45_hvt_x.lib'
        self.assertTrue((pdk.ROOT/'models/lib'/name).is_file())
        (kit/LIBRARIES/name).unlink()
        for filename in BENCHES:
            with self.subTest(bench=filename), self.assertRaisesRegex(
                    AssertionError, rf'{re.escape(filename)}: missing installed library {re.escape(name)}$'):
                self.check_bench_libraries(kit, filename)

    def edit_bench_load(self, filename, data, family, edit):
        text = data.decode()
        top, headers = bench_cards(filename, text)
        errors = []
        pins = inverter_pins(filename, top.values(), headers, errors)
        self.assertFalse(errors, '\n'.join(errors))
        endpoints = {pins[family]['out'], pins[family]['vss']}
        loads = [(number, card) for number, card in top.items()
                 if card[0].startswith('c') and set(card[1:3]) == endpoints]
        self.assertEqual(len(loads), 1, f'{filename} {family.upper()}: expected one load across {endpoints}')
        (number, card), = loads
        lines = text.splitlines(keepends=True)
        line = lines[number - 1]
        tokens = list(re.finditer(r'\S+', _strip_inline_comment(line)))
        self.assertEqual([token[0].lower() for token in tokens], card,
                         f'{filename}:{number}: expected load tokens on one physical line')
        self.assertEqual(len(tokens), 4, f'{filename}:{number}: expected a capacitor with one value')
        replacements = edit([token[0] for token in tokens], pins)
        for token, value in reversed(list(zip(tokens, replacements, strict=True))):
            line = line[:token.start()] + value + line[token.end():]
        lines[number - 1] = line
        return ''.join(lines).encode()

    def control_bench_conditions(self):
        paragraph = self.simulation_paragraph()
        expected = self.guide_conditions(paragraph)
        sim = self.kit/EXAMPLE/'sim'

        def check_edit(filename, mutate, fault):
            path = sim/filename
            original = path.read_bytes()
            with changed_file(path, mutate):
                for deck in BENCHES:
                    with self.subTest(checked_deck=deck):
                        _, errors = self.bench_conditions(deck, expected)
                        self.assertEqual(errors, fault if deck == filename else [])
            self.assertEqual(path.read_bytes(), original)

        for filename, old, new, fault in (
                ('leakage_in_1.cir', b'VDD1 VDD1 VSS 1', b'VDD1 VDD1 VSS 0.9',
                 ['leakage_in_1.cir SVT supply: expected 1.0 V, observed 0.9 V']),
                ('delay.cir', b'.temp 27', b'.temp 28',
                 ['delay.cir temperature: expected 27 °C, observed 28 °C']),
                ('delay.cir', b'.temp 27', b'.temp 27\n.temp=28',
                 ['delay.cir temperature: expected one .temp card at 27 °C, observed .temp 27; .temp 28'])):
            with self.subTest(edited_deck=filename, edit=new):
                self.assertEqual((sim/filename).read_bytes().count(old + b'\n'), 1)
                check_edit(filename, lambda data: data.replace(old + b'\n', new + b'\n'), fault)

        filename = 'leakage_in_0.cir'
        path = sim/filename
        load_fault = [f'{filename} HVT load: expected 5 fF, observed 50 fF']

        def load_value(data, value):
            return self.edit_bench_load(filename, data, 'hvt', lambda card, _: [*card[:3], value])

        with self.subTest(edited_deck=filename, edit='50 fF HVT load'):
            check_edit(filename, lambda data: load_value(data, '5e-14'), load_fault)
        with (self.subTest(edited_deck=filename, load_spelling='5fF'),
              changed_file(path, lambda data: load_value(data, '5fF'))):
            _, errors = self.bench_conditions(filename, expected)
            self.assertEqual(errors, [])
            check_edit(filename, lambda data: load_value(data, '5e-14'), load_fault)

        def move_load(card, pins):
            output = 1 if card[1].lower() == pins['hvt']['out'] else 2
            card[output] = pins['svt']['out']
            return card

        with (self.subTest(edited_deck=filename, edit='HVT load on SVT output'),
              changed_file(path, lambda data: self.edit_bench_load(filename, data, 'hvt', move_load))):
            _, errors = self.bench_conditions(filename, expected)
            self.assertEqual(len(errors), 2, errors)
            for error, (family, output) in zip(errors, (('SVT', 'out1'), ('HVT', 'out2'))):
                self.assertRegex(error, rf'^{re.escape(filename)} {family} load: '
                                 rf'expected one capacitor across {output} and vss, '
                                 r'observed c\S* out1 vss \S+; c\S* out1 vss \S+$')

        changed, edits = re.subn(r'\b5(?=\s+fF\b)', '50', paragraph)
        self.assertEqual(edits, 1)
        changed_expected = self.guide_conditions(changed)
        rewrapped = textwrap.fill(' '.join(paragraph.split()), width=21)
        self.assertEqual(self.guide_conditions(rewrapped), expected)

        def equivalent_cards(filename, data):
            data = self.edit_bench_load(filename, data, 'svt', lambda card, _: [*card[:3], '5fF'])
            data = self.edit_bench_load(filename, data, 'hvt',
                                        lambda card, _: ['CFEMTO', card[2], card[1], '.005p'])
            for old, new in (
                    (b'.temp 27\n', b'* .if (0) // comment\n* .temp 28\n.TeMp=2.7e1 ; temperature\n'),
                    (b'VDD1 VDD1 VSS 1\n', b'VRAIL VDD1 VSS DC 1000mV $ supply\n'),
                    (b'.subckt INV_HVT VDD VSS IN OUT\n', b'.subckt INV_HVT OUT VSS IN VDD\n'),
                    (b'XDUT2 VDD2 VSS IN OUT2 INV_HVT\n', b'XOTHER OUT2 VSS IN VDD2 INV_HVT\n'),
                    (b'.ends INV_HVT\n', b'.ends INV_HVT\n'
                     b'.subckt UNUSED VDD2 VSS OUT2\n'
                     b'VLOCAL VDD2 VSS 0.9\nCLOCAL OUT2 VSS 50f\n.ends UNUSED\n')):
                self.assertEqual(data.count(old), 1)
                data = data.replace(old, new)
            return data

        for filename in BENCHES:
            with self.subTest(guide='50 fF', checked_deck=filename):
                _, errors = self.bench_conditions(filename, changed_expected)
                self.assertEqual(errors, [f'{filename} {family.upper()} load: expected 50 fF, observed 5 fF'
                                          for family in INVERTERS])
            with (self.subTest(equivalent_cards=filename),
                  changed_file(sim/filename, lambda data: equivalent_cards(filename, data))):
                _, errors = self.bench_conditions(filename, self.guide_conditions(rewrapped))
                self.assertEqual(errors, [])

    def control_unsupported_bench_cards(self):
        expected = self.guide_conditions(self.simulation_paragraph())
        filename = 'leakage_in_0.cir'
        path = self.kit/EXAMPLE/'sim'/filename
        original = path.read_bytes()
        for after, inserted, construct in (
                (0, b'.if (0)', '.if directive'),
                (0, b'.ElseIf (1)', '.elseif directive'),
                (0, b'.else', '.else directive'),
                (0, b'.endif', '.endif directive'),
                (0, b'.options reltol=1e-3 \\', 'trailing backslash'),
                (0, b'.options reltol=1e-3 // tolerance', 'inline // comment'),
                (0, b'.options reltol=1e-3, TeMp = 28', '.options temp setting'),
                (original.splitlines().index(b'.control'), b'SeT TeMp=28', 'set temp in .control')):
            lines = original.splitlines(keepends=True)
            lines.insert(after + 1, inserted + b'\n')
            with self.subTest(deck=filename, card=inserted), changed_file(path, lambda _: b''.join(lines)):
                observed, errors = self.bench_conditions(filename, expected)
                self.assertEqual(errors, [f'{filename}:{after + 2}: unsupported {construct}'])
                self.assertEqual(observed, {})
            self.assertEqual(path.read_bytes(), original)
        _, errors = self.bench_conditions(filename, expected)
        self.assertEqual(errors, [])

    def test_selector_inventory_in_place_without_patch(self):
        # Import from a disposable checkout so build/pdk is the reader's
        # own unpatched path, even when the test runner has no installed kit.
        source = self.work/'source'
        shutil.copytree(pdk.ROOT, source, ignore=shutil.ignore_patterns(
            '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
        kit = source/'build/pdk'
        shutil.copytree(self.kit, kit)
        netlist = kit/EXAMPLE/'netlist/inv_hvt.cdl'
        cdl = netlist.read_text().replace(
            '.SUBCKT INV_HVT VDD VSS IN OUT\n', '.SUBCKT INV_HVT VDD VSS IN OUT\n'
            '.lib build/pdk/libs.tech/ngspice/zpdk45_hvt_x.lib tt\n')
        netlist.write_text(cdl)
        result = selector_inventory(netlist, source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '.lib build/pdk/libs.tech/ngspice/zpdk45_hvt_x.lib tt\n')


class PreservedQualificationTests(unittest.TestCase):
    def test_wire_records_refuse_a_changed_rule_input(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in ('checks', 'generators'):
            (root/path).symlink_to(pdk.ROOT/path, target_is_directory=True)
        shutil.copytree(pdk.ROOT/'tech', root/'tech')
        for reader in (qualification, complete_record):
            reader.load_record(root=root)
        rules = root/'tech/rules.json'
        rules.write_bytes(re.sub(rb'("id": "GRID\.1",.*?"value": )2500,', rb'\g<1>3500,',
                                 rules.read_bytes(), count=1, flags=re.S))
        with self.assertRaisesRegex(ValueError, 'Wire qualification record unavailable or stale') as refused:
            qualification.load_record(root=root)
        self.assertEqual(str(refused.exception.__cause__), 'input identity is stale')
        with self.assertRaisesRegex(ValueError, r'changed inputs: tech/rules\.json'):
            complete_record.load_record(root=root)
