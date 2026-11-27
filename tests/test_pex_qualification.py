# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualification staleness and corruption controls; no long sweep in tests."""
from contextlib import redirect_stdout
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from checks.pex import qualification
from checks.pex.qualification import canonical, load_record
from examples.analog.layout import build as layouts
from examples.analog.sim.netlist import NAMES
from generators.pcells.tapvia import Inputs
from generators.pex.coefficients import Coefficients, identities, inventory
from generators.pex.rules import ROOT
from generators.pex.spice_writer import layer_mapping


def write_record(path, document):
    digest = hashlib.sha256(canonical(document)).hexdigest()
    path.write_bytes(gzip.compress(canonical(dict(document, content_sha256=digest))))


class WireTechnologyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.baseline = identities()
        for name in self.baseline:
            destination = self.root/name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT/name, destination)
        shutil.copytree(ROOT/'devices', self.root/'devices')

    def edit(self, name, change):
        path = self.root/name
        document = json.loads(path.read_bytes())
        change(document)
        path.write_bytes(canonical(document))

    @staticmethod
    def rule(document, rule_id):
        return next(row for row in document['rules'] if row['id'] == rule_id)

    @staticmethod
    def layer(document, name):
        return next(row for row in document['layers'] if row['name'] == name)

    def add_marker(self, document):
        # Use a GDS layer number no layer of the table uses, so the marker never collides.
        free = max(layer['gds_layer'] for layer in document['layers']) + 1
        document['layers'].append(dict(self.layer(document, 'momcap'),
                                       name='wire-test-marker', gds_layer=free))

    def change_density_metadata(self, document):
        row = self.rule(document, 'PRJ.DENSITY.1')
        row['severity']['v0.8'] = 'error'
        row['provenance'] = {'class': 'PROJECT_VALUE', 'justification': 'test perturbation'}

    def assert_only_identity_changes(self, name):
        current = identities(self.root)
        self.assertEqual({key for key in current if current[key] != self.baseline[key]}, {name})

    def assert_edit_changes_identity(self, name, change):
        try:
            self.edit(name, change)
            self.assert_only_identity_changes(name)
        finally:
            shutil.copyfile(ROOT/name, self.root/name)

    def fixture_layouts(self, root):
        return [layouts.build(layouts.load(name), root).canonical_bytes() for name in NAMES]

    def assert_stale_after_ambiguous_input(self, file, change, message):
        record = self.root/'wire.json.gz'
        write_record(record, dict(input_sha256=self.baseline, schema_version=1, passed=True))
        self.assertTrue(load_record(record, self.root)['passed'])
        self.edit(file, change)
        with self.assertRaisesRegex(ValueError, message):
            identities(self.root)
        with self.assertRaisesRegex(ValueError, 'Wire qualification record unavailable or stale') as raised:
            load_record(record, self.root)
        self.assertRegex(str(raised.exception.__cause__), message)

    def test_duplicate_rule_id_refuses_wire_record(self):
        self.assert_stale_after_ambiguous_input(
            'tech/rules.json',
            lambda d: d['rules'].insert(0, dict(id='CONTACT.2', kind='inside', layers=['pad'],
                                               unit='nm', value=150)),
            'Duplicate rule ID')
        for baseline, changed in zip(self.fixture_layouts(ROOT), self.fixture_layouts(self.root)):
            self.assertNotEqual(baseline, changed)

    def test_duplicate_gds_pair_refuses_wire_record(self):
        def shadow_metal_drawing(document):
            metal = self.layer(document, 'metal2')
            metal['purposes']['fill'] = metal['purposes']['drawing']

        self.assert_stale_after_ambiguous_input(
            'tech/layers.json', shadow_metal_drawing, 'Duplicate GDS layer/datatype pair')
        drawing = next(pair for pair, layer in layer_mapping(ROOT).items()
                       if layer == ('metal2', 'drawing'))
        self.assertEqual(layer_mapping(self.root)[drawing], ('metal2', 'fill'))

    def test_unrelated_marker_leaves_wire_identity_equal(self):
        name = 'tech/layers.json'
        self.edit(name, self.add_marker)
        self.assertNotEqual((self.root/name).read_bytes(), (ROOT/name).read_bytes())
        self.assertEqual(identities(self.root), self.baseline)
        self.edit(name, lambda d: self.layer(d, 'metal1').update(gds_layer=58))
        self.assert_only_identity_changes(name)

    def test_density_metadata_leaves_wire_identity_equal(self):
        name = 'tech/rules.json'
        self.edit(name, self.change_density_metadata)
        self.assertNotEqual((self.root/name).read_bytes(), (ROOT/name).read_bytes())
        self.assertEqual(identities(self.root), self.baseline)
        self.edit(name, lambda d: self.rule(d, 'METAL1.2').update(value=70))
        self.assert_only_identity_changes(name)

    def test_selected_technology_changes_wire_identity(self):
        def swap_active_and_marker_names(document):
            active, marker = (self.layer(document, name) for name in ('active', 'vtg'))
            active['name'], marker['name'] = marker['name'], active['name']

        stack, layers, rules = 'tech/stack.json', 'tech/layers.json', 'tech/rules.json'
        controls = (
            (stack, 'thickness', lambda d: d['rows'][0]['thickness_nm'].update(value=86)),
            (stack, 'bottom', lambda d: d['rows'][2]['bottom_nm'].update(value=175)),
            (stack, 'top', lambda d: d['rows'][2]['top_nm'].update(value=305)),
            (stack, 'permittivity', lambda d: d['rows'][1]['eps_r'].update(value=3.25)),
            (stack, 'field oxide depth',
             lambda d: d['field_oxide_reference']['depth_nm'].update(value=305)),
            (stack, 'field oxide permittivity',
             lambda d: d['field_oxide_reference']['eps_r'].update(value=1.95)),
            (layers, 'physical layer name', swap_active_and_marker_names),
            (layers, 'stack gds number', lambda d: self.layer(d, 'metal8').update(gds_layer=58)),
            (layers, 'drawing datatype', lambda d: self.layer(d, 'metal8')['purposes'].update(drawing=9)),
            (layers, 'analog pin datatype', lambda d: self.layer(d, 'metal2')['purposes'].update(pin=8)),
            (layers, 'analog label datatype', lambda d: self.layer(d, 'metal2')['purposes'].update(label=8)),
            (layers, 'database unit', lambda d: d['database_unit_nm'].update(value=1)),
            (rules, 'stack width', lambda d: self.rule(d, 'METAL7.1').update(value=410)),
            (rules, 'stack width layer',
             lambda d: self.rule(d, 'METAL7.1').update(layers=['metal7', 'pad'])),
            (rules, 'stack space', lambda d: self.rule(d, 'METAL7.2').update(value=410)),
            (rules, 'grid', lambda d: self.rule(d, 'GRID.1').update(value=5_000)),
            (rules, 'wide-space threshold',
             lambda d: self.rule(d, 'METAL1.5')['conditions'].update(width_gt_nm=200)),
            (rules, 'analog cut size', lambda d: self.rule(d, 'VIA1.1').update(value=80)),
            (rules, 'analog cut spacing', lambda d: self.rule(d, 'VIA1.2').update(value=80)),
            (rules, 'active enclosure layer',
             lambda d: self.rule(d, 'CONTACT.4').update(layers=['active', 'pad'])),
            (rules, 'well enclosure layer',
             lambda d: self.rule(d, 'ACTIVE.3').update(layers=['well', 'pad'])),
            (rules, 'well width layer',
             lambda d: self.rule(d, 'WELL.4').update(layers=['nwell', 'pwell', 'pad'])),
            (rules, 'analog landing identity',
             lambda d: self.rule(d, 'METAL1.4').update(id='METAL1.TEST')),
            (rules, 'analog landing kind',
             lambda d: self.rule(d, 'METAL1.4').update(kind='enclosure')),
            (rules, 'analog landing layers',
             lambda d: self.rule(d, 'METAL1.4').update(layers=['metal1', 'metal2'])),
            (rules, 'analog landing relative layer',
             lambda d: self.rule(d, 'METAL1.4').update(relative_to=['via1', 'via2'])),
            (rules, 'absent relative layer',
             lambda d: self.rule(d, 'METAL1.1').update(relative_to=[])),
        )
        for name, field, change in controls:
            with self.subTest(field=field):
                self.assert_edit_changes_identity(name, change)

    def test_stack_identity_pins_extraction_table_and_oxide_fields(self):
        def leaves(value, path):
            if isinstance(value, dict) and value:
                for key, child in value.items():
                    yield from leaves(child, (*path, key))
            elif isinstance(value, list) and value:
                for index, child in enumerate(value):
                    yield from leaves(child, (*path, index))
            else:
                yield path, value

        name = 'tech/stack.json'
        stack = json.loads((ROOT/name).read_bytes())
        # Native extraction validates the table from these stack inputs.
        paths = [(key,) for key in ('schema_version', 'z_reference', 'via_resistivity_ohm_nm',
                                    'via_resistance_formula', 'via_resistance_exceptions', 'missing')]
        for index, row in enumerate(stack['rows']):
            keys = ('name', 'type', 'thickness_nm', 'bottom_nm', 'top_nm', 'eps_r')
            if row['type'] == 'conductor':
                keys += ('layer', 'sheet_res_ohm_sq')
            else:
                keys += ('via_layer', 'via_size_nm', 'via_length_nm', 'via_res_ohm')
            # Keep both routing anchors available to rule selection.
            if row.get('layer') in ('metal1', 'metal2'):
                keys = tuple(key for key in keys if key not in ('type', 'layer'))
            paths.extend(('rows', index, key) for key in keys)
        for key in ('eps_r', 'depth_nm'):
            path = ('field_oxide_reference', key)
            paths.append((*path, 'value'))
            paths.extend((*path, 'provenance', attribute)
                         for attribute in ('class', 'justification', 'decision'))

        stack_path = self.root/name
        for path in paths:
            value = stack
            for part in path:
                value = value[part]
            for leaf, original in leaves(value, path):
                with self.subTest(field=leaf):
                    parent = stack
                    for part in leaf[:-1]:
                        parent = parent[part]
                    key = leaf[-1]
                    parent[key] = 'test perturbation'
                    try:
                        stack_path.write_bytes(canonical(stack))
                        self.assertNotEqual(identities(self.root)[name], self.baseline[name])
                    finally:
                        parent[key] = original

    def test_tap_expression_changes_wire_identity(self):
        name = 'tech/layers.json'
        for derived in ('well', 'implant', 'ptap', 'ntap'):
            with self.subTest(layer=derived):
                def reorder(document):
                    row = next(row for row in document['derived'] if row['name'] == derived)
                    row['expression'] = ' '.join(reversed(row['expression'].split()))

                self.assert_edit_changes_identity(name, reorder)

    def test_analog_fixture_rule_reads_change_wire_identity(self):
        rule_ids = set()
        lookup = Inputs.rule

        def track_rule(inputs, rule_id):
            rule_ids.add(rule_id)
            return lookup(inputs, rule_id)

        with patch.object(Inputs, 'rule', track_rule):
            baseline = self.fixture_layouts(self.root)
        name = 'tech/rules.json'
        for rule_id in sorted(rule_ids):
            for key in ('unit', 'value'):
                with self.subTest(rule=rule_id, field=key):
                    self.assert_edit_changes_identity(
                        name, lambda d: self.rule(d, rule_id).update({key: 'test perturbation'}))

        # An enclosure used by the tap PCell, independent of the field sweep.
        self.edit(name, lambda d: self.rule(d, 'CONTACT.4').update(value=55))
        self.assert_only_identity_changes(name)
        for original, changed in zip(baseline, self.fixture_layouts(self.root)):
            self.assertNotEqual(original, changed)

    def test_unselected_fields_preserve_coefficient_bytes(self):
        def solve(root):
            provider = Coefficients(root)
            item, _, _ = provider.environment('metal1')
            width, gap = item['minimum_width'], item['minimum_spacing']
            return canonical(provider.wire('metal1', width, [(width, gap)]))

        self.edit('tech/layers.json', self.add_marker)
        self.edit('tech/rules.json', self.change_density_metadata)
        self.edit('tech/stack.json', lambda d: d.update(description='test perturbation'))
        self.assertEqual(identities(self.root), self.baseline)
        self.assertEqual(canonical(inventory(self.root)), canonical(inventory()))
        self.assertEqual(self.fixture_layouts(self.root), self.fixture_layouts(ROOT))
        original = solve(ROOT)
        self.assertEqual(solve(self.root), original)
        self.edit('tech/stack.json', lambda d: d['field_oxide_reference']['eps_r'].update(value=1.95))
        self.assert_only_identity_changes('tech/stack.json')
        self.assertNotEqual(canonical(inventory(self.root)), canonical(inventory()))
        self.assertNotEqual(solve(self.root), original)

    def test_technology_json_presentation_is_canonical_and_code_pins_are_raw(self):
        for name, digest in self.baseline.items():
            with self.subTest(input=name):
                if name.startswith('tech/'):
                    self.edit(name, lambda _: None)
                    self.assertNotEqual((self.root/name).read_bytes(), (ROOT/name).read_bytes())
                else:
                    self.assertEqual(digest, hashlib.sha256((ROOT/name).read_bytes()).hexdigest())
        self.assertEqual(identities(self.root), self.baseline)
        name = 'generators/pex/field_solver.py'
        with (self.root/name).open('ab') as source:
            source.write(b'\n')
        self.assert_only_identity_changes(name)

    def test_generated_solver_verification_uses_wire_technology_hashes(self):
        from checks.pex import field

        def coupon_result(coupon, tolerance):
            return dict(id=coupon['id'], expected=coupon['expected'], ratios={}, **{'pass': True})

        record = self.root/'wire.json.gz'
        tail = dict(environment='metal1/substrate/open', widths_nm=[65, 65], spacing_nm=100)
        summary = dict(tail=tail, flanked_total_failures=0)
        wide = dict(passed=True, extrapolation=[], substrate_sensitivity={})
        solved = dict(mutual=[[0, 1], [1, 0]], total=[2])
        exact = [dict(id=name, actual_F_per_m=1, expected_F_per_m=1, **{'pass': True})
                 for name in ('coax_256', 'coax_512')]
        with (patch.object(qualification, 'RECORD', record),
              patch.object(qualification, 'inventory', return_value=({}, {})),
              patch.object(qualification, 'uniform_arrays', return_value=[]),
              patch.object(qualification, 'wide_and_substrate', return_value=wide),
              patch.object(qualification, 'summary', return_value=summary),
              patch.object(qualification, 'solved', return_value=solved),
              patch.object(qualification, 'analog_observations', return_value={}),
              patch.object(field, 'verify_coupon', side_effect=coupon_result),
              patch.object(field, 'exact_checks', return_value=exact),
              patch.object(field, 'wire_section'),
              patch.object(field, 'metrics', return_value={'total_F_per_m': 1}),
              redirect_stdout(io.StringIO())):
            qualification.generate(self.root/'work', jobs=1)
            raw_verification = field.verify()

        generated = load_record(record)
        nested = generated['solver_verification']['input_sha256']
        raw = raw_verification['input_sha256']
        for name in ('tech/stack.json', 'tech/rules.json'):
            with self.subTest(input=name):
                self.assertEqual(nested[name], generated['input_sha256'][name])
                self.assertEqual(raw[name], hashlib.sha256((ROOT/name).read_bytes()).hexdigest())
                self.assertNotEqual(nested[name], raw[name])
        coupon = 'generators/pex/cap_coupons.json'
        self.assertEqual(nested[coupon], hashlib.sha256((ROOT/coupon).read_bytes()).hexdigest())


class QualificationTests(unittest.TestCase):
    def test_committed_record_matches_every_input_and_full_inventory(self):
        document=load_record()
        self.assertEqual(document['summary']['flanked_cases'],10152)
        self.assertEqual(len(document['arrays']),20)
        self.assertEqual(len(document['extrapolation']),24)
        self.assertTrue(document['passed'])
        self.assertEqual(document['input_sha256'],identities())
        analog=document['analog']
        self.assertIn(analog['jobs'], range(1,7))
        self.assertEqual([row['name'] for row in analog['cli']], list(NAMES))
        for row in analog['cli']:
            self.assertGreater(row['section_solves'],0)
            self.assertGreater(row['solve_seconds'],0)
            self.assertGreater(row['wall_seconds'],row['solve_seconds'])

    def test_stale_solver_coefficient_and_technology_each_refuse(self):
        for name in identities():
            changed={**identities(),name:'changed'}
            with self.subTest(input=name),patch('checks.pex.qualification.identities',return_value=changed):
                with self.assertRaisesRegex(ValueError,'regenerate with'):
                    load_record()

    def test_corrupt_and_failed_records_refuse(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'record.json.gz'
            for contents in (b'bad gzip',gzip.compress(b'{}')):
                path.write_bytes(contents)
                with self.assertRaises(ValueError):load_record(path)
            document=load_record()
            document['passed']=False
            document['content_sha256']=hashlib.sha256(canonical(document)).hexdigest()
            path.write_bytes(gzip.compress(canonical(document)))
            with self.assertRaises(ValueError):load_record(path)
            document['passed']=True  # A mutation without updating its digest.
            path.write_bytes(gzip.compress(canonical(document)))
            with self.assertRaises(ValueError):load_record(path)
