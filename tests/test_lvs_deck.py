# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent text inspection; no KLayout in the light suite."""
import copy
import re
import tempfile
import json
import runpy
from types import SimpleNamespace
import unittest
from pathlib import Path
from generators.klayout import lvs


def check_deck(text, doc, api=False):
    intra = re.findall(r'^owner.connect\((\w+)\) # intra$', text, re.M) if api else None
    if api:
        # Parse actual executable API statements into the independent DSL oracle.
        text = re.sub(r'^(\w+) = owner.make_polygon_layer\(layout.layer\((\d+), (\d+)\), "\1"\)$',
                      r'\1 = input(\2, \3)', text, flags=re.M)
        text = re.sub(r'^(\w+) = owner.make_text_layer\(layout.layer\((\d+), (\d+)\), "\1"\)$',
                      r'\1 = labels(\2, \3)', text, flags=re.M)
        text = text.replace('owner.connect(', 'connect(')
        first = dict(re.findall(r'^(\w+)_first = (.+)$', text, re.M))
        for tap, expression in first.items():
            text = re.sub(r'^'+tap+r' = '+tap+r'_first & (\w+)$',
                          lambda m: tap+' = ('+expression+' & '+m[1]+')', text, flags=re.M)
    physical = {v['name']: v for v in doc['layers.json']['layers']}
    definitions = re.findall(r'^(\w+) = input\((\d+), (\d+)\)$', text, re.M)
    names = [v[0] for v in definitions]
    if len(names) != len(set(names)):
        raise AssertionError('Duplicate layer definitions')
    actual = {name: (int(layer), int(purpose)) for name, layer, purpose in definitions}
    rows = doc['stack.json']['rows']
    expected = set()
    for i, row in enumerate(rows):
        key = 'layer' if row['type'] == 'conductor' else 'via_layer'
        name = row[key]
        entry = physical[name]
        if actual.get(name) != (entry['gds_layer'], entry['purposes']['drawing']):
            raise AssertionError('Wrong or missing GDS definition: ' + name)
        if row['type'] == 'dielectric':
            expected.update(((rows[i-1]['layer'], name), (name, rows[i+1]['layer'])))
    derived = {v['name']: v['expression'] for v in doc['layers.json']['derived']}
    wells = set(derived['well'].split(' OR '))
    implants = set(derived['implant'].split(' OR '))
    tap_edges = set()
    for tap in ('ntap', 'ptap'):
        parts = derived[tap].split(' AND ')
        expression = '(' + ' & '.join(parts) + ')'
        if f'{tap} = {expression}\n' not in text:
            raise AssertionError('Wrong derived expression: ' + tap)
        active = set(parts) - wells - implants
        expected.add((next(iter(active)), rows[1]['via_layer']))
        body = next(iter(set(parts) & wells))
        tap_edges.update(((tap, rows[1]['via_layer']), (tap, body)))
    actual_edges = re.findall(r'^connect\((\w+), (\w+)\) # stack$', text, re.M)
    if len(actual_edges) != len(set(actual_edges)) or set(actual_edges) != expected:
        raise AssertionError('Wrong stack adjacency: ' + repr(expected ^ set(actual_edges)))
    body_edges = re.findall(r'^connect\((\w+), (\w+)\) # body$', text, re.M)
    if len(body_edges) != len(set(body_edges)) or set(body_edges) != tap_edges:
        raise AssertionError('Wrong tap connectivity')
    if api:
        connected = {name for edge in expected | tap_edges for name in edge}
        if len(intra) != len(connected) or set(intra) != connected:
            raise AssertionError('Wrong intra-layer connectivity')
    required = {r.get('layer', r.get('via_layer')) for r in rows}
    for tap in ('ntap', 'ptap'):
        required.update(derived[tap].split(' AND '))
    if set(actual) != required:
        raise AssertionError('Unexpected or missing physical definitions')
    for name in required:
        entry = physical[name]
        if actual[name] != (entry['gds_layer'], entry['purposes']['drawing']):
            raise AssertionError('Wrong GDS definition: '+name)
    texts = re.findall(r'^(\w+) = labels\((\d+), (\d+)\)$', text, re.M)
    expected_texts = {'pin_text': (physical['text']['gds_layer'], physical['text']['purposes']['drawing'])}
    label_edges = set()
    active = set(derived['ntap'].split(' AND ')) - wells - implants
    conductors = {r['layer'] for r in rows if r['type'] == 'conductor'} | active
    for name in conductors:
        label_edges.add((name, 'pin_text'))
        entry = physical[name]
        if 'label' in entry['purposes']:
            expected_texts[name+'_labels'] = (entry['gds_layer'], entry['purposes']['label'])
            label_edges.add((name, name+'_labels'))
    if (len(texts) != len(expected_texts)
            or {n:(int(a),int(b)) for n,a,b in texts} != expected_texts):
        raise AssertionError('Wrong text layer definitions')
    actual_labels = re.findall(r'^connect\((\w+), (\w+)\) # labels$', text, re.M)
    if len(actual_labels) != len(label_edges) or set(actual_labels) != label_edges:
        raise AssertionError('Wrong label edges')
    # Shared generic text is safe only after a physical-net ambiguity preflight.
    cut_guard = api and 'ind_spiral' in doc
    call = 'zpdk45_guard_generic_text($input, ind_cuts)' if cut_guard else 'zpdk45_guard_generic_text($input)'
    signature = 'input, cuts' if cut_guard else 'input'
    first_shared = text.find('connect(' + sorted(conductors)[0] + ', pin_text)')
    if (text.count(call) != 1 or f'def zpdk45_guard_generic_text({signature})' not in text
            or first_shared < 0 or text.index(call) > first_shared):
        raise AssertionError('Missing pre-connect generic text guard')
    if api:
        early_call = 'zpdk45_guard_generic_text($input, nil)' if cut_guard else call
        allocate = 'owner = RBA::LayoutVsSchematic.new(iterator)'
        if text.count(early_call) != 1 or text.index(early_call) > text.index(allocate):
            raise AssertionError('Unmarked layout must release preflight geometry before main extraction')
        if cut_guard and text.index(call) < text.index('metal10, metal9, via9 = zpdk45_ind_conducting(owner'):
            raise AssertionError('Marked layout must preflight its cut conductors')
    guard_edges = re.findall(r'^    guard.connect\(guard_(\w+), guard_(\w+)\) # guard stack$', text, re.M)
    guard_body = re.findall(r'^    guard.connect\(guard_(\w+), guard_(\w+)\) # guard body$', text, re.M)
    guard_intra = re.findall(r'^    guard.connect\(guard_(\w+)\) # guard intra$', text, re.M)
    guard_layers = re.findall(r'^    guard_(\w+)_iterator = RBA::RecursiveShapeIterator.new\(guard_layout, guard_top, guard_layout.layer\((\d+), (\d+)\)\)$', text, re.M)
    expected_guard_layers = dict(actual)
    expected_guard_layers['text'] = expected_texts['pin_text']
    if ({n:(int(a),int(b)) for n,a,b in guard_layers} != expected_guard_layers
            or len(guard_layers) != len(expected_guard_layers)
            or len(guard_edges) != len(expected) or set(guard_edges) != expected
            or len(guard_body) != len(tap_edges) or set(guard_body) != tap_edges
            or len(guard_intra) != len(set(guard_intra))
            or set(guard_intra) != {n for edge in expected | tap_edges for n in edge}):
        raise AssertionError('Guard physical graph differs from tech')
    for statement in ('RBA::LayoutToNetlist.new(guard_top.name, guard_layout.dbu)',
                      'guard.extract_netlist', 'singleton = RBA::Texts.new(generic_text)',
                      'guard.shapes_of_net(physical_net, material)',
                      'selected_texts = singleton.interacting(net_shapes)',
                      'touched_nets += 1 if touches',
                      'if touched_nets > 1'):
        if statement not in text:
            raise AssertionError('Incomplete physical-net generic guard')


class LVSDeckTest(unittest.TestCase):
    def setUp(self):
        self.doc = lvs.load_tech()
        self.deck = lvs.render(self.doc)

    def test_structure(self):
        check_deck(self.deck, self.doc)
        self.assertIn(lvs.fingerprint(self.doc), self.deck)
        for gap in lvs.GAPS:
            self.assertIn(gap, self.deck)
        physical = {v['name']: v for v in self.doc['layers.json']['layers']}
        for name, layer in physical.items():
            if 'label' in layer['purposes']:
                self.assertIn(f"{name}_labels = labels({layer['gds_layer']}, {layer['purposes']['label']})", self.deck)
        self.assertIn('pin_text = labels(', self.deck)
        self.assertNotIn('connect_implicit', self.deck)
        self.assertNotIn('connect_global', self.deck)

    def test_removed_via_detected(self):
        doc = copy.deepcopy(self.doc)
        del doc['stack.json']['rows'][5]['via_layer']
        with self.assertRaisesRegex(ValueError, 'via_layer.*ild2'):
            lvs.render(doc)
        # A complete row removal must also be rejected rather than bridging it.
        doc = copy.deepcopy(self.doc)
        del doc['stack.json']['rows'][5]
        with self.assertRaises(ValueError):
            lvs.render(doc)

    def test_changed_gds_detected(self):
        doc = copy.deepcopy(self.doc)
        layer = next(v for v in doc['layers.json']['layers'] if v['name'] == 'via2')
        layer['gds_layer'] += 100
        with self.assertRaisesRegex(AssertionError, 'via2'):
            check_deck(lvs.render(doc), self.doc)

    def test_missing_ptap(self):
        doc = copy.deepcopy(self.doc)
        doc['layers.json']['derived'] = [v for v in doc['layers.json']['derived'] if v['name'] != 'ptap']
        with self.assertRaisesRegex(ValueError, 'ptap'):
            lvs.render(doc)

    def test_fixture_controls(self):
        from checks.lvs.fixtures import cases
        fixtures = {c['name']: c for c in cases()}
        self.assertEqual(set(fixtures), {'P1','P2','P3','N1','N2','N3','N4'})
        self.assertEqual(fixtures['N3']['shapes'], fixtures['P3']['shapes'])
        self.assertEqual(fixtures['N3']['labels'], fixtures['P3']['labels'])
        self.assertEqual(fixtures['N3']['pins'], fixtures['P3']['pins'])
        self.assertEqual(fixtures['P3']['intended_groups'], [['A1','B1'],['A2','B2']])
        self.assertEqual(fixtures['N3']['intended_groups'], [['A1'],['B1','A2','B2']])
        self.assertEqual(fixtures['N1']['labels'], fixtures['P1']['labels'])
        self.assertLess(len(fixtures['N1']['shapes']), len(fixtures['P1']['shapes']))
        self.assertEqual(len(fixtures['N2']['shapes']), len(fixtures['P3']['shapes'])+1)
        self.assertEqual(fixtures['N4']['shapes'], fixtures['P2']['shapes'])
        self.assertNotEqual(fixtures['N4']['labels'], fixtures['P2']['labels'])

    def test_api_reference_partition(self):
        from checks.lvs.fixtures import cases, reference_spec, write_reference
        import json
        fixtures = {c['name']: c for c in cases()}
        for case in fixtures.values():
            spec = reference_spec(case)
            self.assertEqual(spec['expected_nets'], case['intended_groups'])
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'reference.json'
                write_reference(case, path)
                self.assertEqual(json.loads(path.read_text()), spec)
        self.assertEqual(reference_spec(fixtures['P1'])['expected_nets'], [['A','B']])
        for groups in ([['A'], ['A','B']], [['A']], [[], ['A','B']]):
            broken = {**fixtures['P1'], 'intended_groups': groups}
            with self.assertRaisesRegex(ValueError, 'partition'):
                reference_spec(broken)
        self.assertIn('reference.from_s(serialized_reference)', self.deck)
        self.assertIn('IO.popen([reference_python, reference_helper, $schematic]', self.deck)
        self.assertIn('unless $?.success?', self.deck)
        self.assertIn('circuit.connect_pin(circuit.create_pin(label), physical_net)', self.deck)
        self.assertIn('schematic(reference)', self.deck)
        self.assertNotIn('same_nets', self.deck)
        self.assertNotIn('schematic($schematic)', self.deck)


    def test_all_rendered_application_ruby_has_no_json_dependency(self):
        from generators.klayout import generate
        scripts = [lvs.render(self.doc), lvs.render_api(self.doc),
                   generate.render(generate.load_tech())['drc/zpdk45.drc']]
        pattern = r"""\brequire\s*(?:\(\s*)?['"]json['"]"""
        for text in scripts:self.assertNotRegex(text, pattern)
        for bad in ("require 'json'", 'require "json"'):
            with self.assertRaises(AssertionError):self.assertNotRegex(bad, pattern)

    def test_reference_json_and_api_boundary(self):
        # Execute only our generated module definitions. Its native import is
        # guarded by main(), which is never called in the light suite.
        with tempfile.TemporaryDirectory() as directory:
            helper = lvs.generate(directory).with_name('zpdk45_reference.py')
            api = runpy.run_path(str(helper))
            expected = api['EXPECTED_TOOLS']
            expected_python = expected['python']['version']
            expected_version = expected['klayout_version']
            identity = api['check_identity'](expected_python, expected_version)
            self.assertEqual(identity['distribution_version'], expected_version)
            self.assertEqual(identity['admitted_wheel'], expected['wheel'])
            self.assertFalse(identity['archive_rehashed'])
            with self.assertRaisesRegex(ValueError, 'Python'):
                api['check_identity']('0.0.0', expected_version)
            with self.assertRaisesRegex(ValueError, 'KLayout'):
                api['check_identity'](expected_python, '0.0.0')
            path = Path(directory) / 'input.json'
            valid = dict(schema_version=1, circuit='P1', expected_nets=[['A','B']])
            path.write_text(json.dumps(valid))
            self.assertEqual(api['load_reference'](path), valid)
            bad_specs = [None, [], {**valid, 'extra': 1}, {**valid, 'schema_version': True},
                         {**valid, 'schema_version': 2}, {**valid, 'circuit': 'P1; system(1)'},
                         {**valid, 'circuit': '#{anything}'}, {**valid, 'expected_nets': []},
                         {**valid, 'expected_nets': [[]]}, {**valid, 'expected_nets': [['A'], ['A']]},
                         {**valid, 'expected_nets': [['A,B']]}, {**valid, 'expected_nets': [[5]]},
                         {**valid, 'expected_nets': ['AB']}, {**valid, 'expected_nets': [['A\nB']]}]
            for bad in bad_specs:
                path.write_text(json.dumps(bad))
                with self.subTest(spec=bad), self.assertRaises(ValueError):
                    api['load_reference'](path)
            for bad_json in ('{', '{"schema_version":1,"schema_version":1,"circuit":"P1","expected_nets":[["A"]]}'):
                path.write_text(bad_json)
                with self.assertRaises(ValueError):
                    api['load_reference'](path)

            class Circuit:
                def __init__(self):
                    self.nets, self.pins = [], {}
                def create_net(self, name):
                    net = SimpleNamespace(name=name)
                    self.nets.append(net)
                    return net
                def create_pin(self, label):
                    self.assert_unique(label)
                    return label
                def assert_unique(self, label):
                    if label in self.pins:
                        raise AssertionError('Duplicate API pin')
                def connect_pin(self, pin, net):
                    self.pins[pin] = net
            class Netlist:
                def __init__(self):
                    self.circuits = []
                def add(self, circuit):
                    self.circuits.append(circuit)
            fake_db = SimpleNamespace(Circuit=Circuit, Netlist=Netlist)
            reference = api['build_reference'](valid, fake_db)
            circuit = reference.circuits[0]
            self.assertEqual(circuit.name, 'P1')
            self.assertEqual(len(circuit.nets), 1)
            self.assertIs(circuit.pins['A'], circuit.pins['B'])
            from checks.lvs.fixtures import cases, reference_spec
            for case in cases():
                circuit = api['build_reference'](reference_spec(case), fake_db).circuits[0]
                actual = sorted(sorted(label for label, net in circuit.pins.items() if net is group)
                                for group in circuit.nets)
                self.assertEqual(actual, sorted(sorted(group) for group in case['intended_groups']))


    def test_api_structure_and_controls(self):
        api = lvs.render_api(self.doc)
        check_deck(api, self.doc, api=True)
        for old, new in [('owner.connect(metal1, via1) # stack', ''),
                         ('owner.connect(metal1) # intra', ''),
                         ('owner.connect(metal1, metal1_labels) # labels', ''),
                         ('owner.connect(ptap, pwell) # body', ''),
                         ('ptap = ptap_first & pimplant', 'ptap = ptap_first & nimplant')]:
            self.assertIn(old, api)
            with self.subTest(old=old), self.assertRaises(AssertionError):
                check_deck(api.replace(old, new), self.doc, api=True)
        changed = copy.deepcopy(self.doc)
        next(v for v in changed['layers.json']['layers'] if v['name']=='via2')['gds_layer'] += 100
        with self.assertRaisesRegex(AssertionError, 'via2'):
            check_deck(lvs.render_api(changed), self.doc, api=True)
        for mutation in ('via', 'row', 'ptap'):
            changed = copy.deepcopy(self.doc)
            if mutation == 'via':
                del changed['stack.json']['rows'][5]['via_layer']
            elif mutation == 'row':
                del changed['stack.json']['rows'][5]
            else:
                changed['layers.json']['derived'] = [v for v in changed['layers.json']['derived'] if v['name']!='ptap']
            with self.assertRaises(ValueError):
                lvs.render_api(changed)
        self.assertIn('owner.extract_netlist', api)
        self.assertIn('matched = owner.compare(comparer)', api)
        self.assertIn('required = reference_top.each_pin.map', api)
        self.assertIn('actual.count(name) != 1', api)
        self.assertIn('tops.size == 1', api)
        self.assertIn('top.name == reference_top.name', api)
        self.assertIn('known KLayout 0.30.7 application cleanup SIGSEGV', self.deck)
        self.assertLess(api.index('owner._destroy if owner'), api.index('ZPDK45_LVS_COMPARE'))
        for prohibited in ('_unmanage', 'same_nets', 'same_circuits', 'join_nets',
                           'connect_global', 'connect_implicit', 'make_top_level_pins', '.purge', '.simplify'):
            self.assertNotIn(prohibited, api)

    def test_planned_fault_matrix(self):
        from checks.lvs.fixtures import cases
        fixtures = {c['name']: c for c in cases()}
        matrix = {'open':'N1', 'short':'N2', 'misconnection':'N3', 'wrongwell/substrate':'N4'}
        self.assertEqual(len(set(matrix.values())), 4)
        for case in matrix.values():
            self.assertFalse(fixtures[case]['positive'])
        self.assertEqual(sorted(map(len, fixtures['P3']['intended_groups'])), [2,2])
        self.assertEqual(sorted(map(len, fixtures['N3']['intended_groups'])), [1,3])

    def test_generic_text_guard_controls(self):
        from checks.lvs.fixtures import cases, generic_label_cases
        original = {case['name']: case for case in cases()}
        generic = {case['name']: case for case in generic_label_cases()}
        self.assertEqual(set(generic), {'G1','G2'})
        self.assertTrue(generic['G1']['positive'])
        self.assertFalse(generic['G2']['positive'])
        self.assertEqual(generic['G1']['shapes'], original['P1']['shapes'])
        self.assertEqual(generic['G2']['shapes'], original['N1']['shapes'])
        self.assertEqual(generic['G1']['labels'], generic['G2']['labels'])
        self.assertEqual({label[0] for label in generic['G1']['labels']}, {'text'})
        for api, product in ((False, self.deck), (True, lvs.render_api(self.doc))):
            check_deck(product, self.doc, api=api)
            cut_guard = api and 'ind_spiral' in self.doc
            call = 'zpdk45_guard_generic_text($input, ind_cuts)' if cut_guard else 'zpdk45_guard_generic_text($input)'
            for old, new in [(call, ''),
                             ('touched_nets += 1 if touches', 'touched_nets += 1'),
                             ('if touched_nets > 1', 'if touched_nets > 2'),
                             ('guard.connect(guard_metal1, guard_via1) # guard stack', '')]:
                with self.subTest(api=api, mutation=old), self.assertRaises(AssertionError):
                    check_deck(product.replace(old, new), self.doc, api=api)

    def test_deterministic(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            deck_a, deck_b = lvs.generate(a), lvs.generate(b)
            self.assertEqual(deck_a.name, 'zpdk45_lvs.rb')
            for name in ('zpdk45.lvs', 'zpdk45_lvs.rb'):
                self.assertEqual(deck_a.with_name(name).read_bytes(), deck_b.with_name(name).read_bytes())
            self.assertEqual(deck_a.with_name('zpdk45_reference.py').read_bytes(),
                             deck_b.with_name('zpdk45_reference.py').read_bytes())

    def test_same_net_swap_is_invariant(self):
        original = {frozenset(('A', 'B'))}
        swapped = {frozenset({'A': 'B', 'B': 'A'}[p] for p in net) for net in original}
        self.assertEqual(original, swapped)  # Documents detection limit; never credits original symmetric N3.
