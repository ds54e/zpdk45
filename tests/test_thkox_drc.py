# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent dimensions and rule-input checks for the hand-drawn IO coupons."""
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache
import json
from math import gcd, isqrt
from pathlib import Path
from random import Random
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.drc.fixtures import tile_size
from checks.drc.thkox import (BodyCoupon, BodyCouponLabel, check_body_marker, check_exact_array,
                              compare_body_coupon, compare_body_coupon_ids, expected_body_coupon,
                              public_cases, verify_body_coupon_export)
from checks.drc.verify import marker_center
from generators.klayout import generate, netlist_ref
from generators.klayout.pdk import install_inputs
from generators.pcells.hvt_rules import load_rules
from tools.zpdk45_drc import deck


class OxideRules(unittest.TestCase):
    def test_installed_rules_and_deck_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            install_inputs(root)
            tech = load_rules(root)
            oxide = json.loads((root/'tech/thkox.json').read_text())
            self.assertEqual(tech.drawings['thkox'], (8, 0))
            self.assertEqual(tech.rules['PRJ.VT.1']['io_policy'], oxide)
            self.assertEqual(tech.rules['PRJ.VT.1']['device_markers'], {'var_nmos': 'vtg'})
            path, doc = deck(root/'cache', root/'tech')
            self.assertIn('# INPUT_SHA256 thkox.json ' + generate.fingerprint(oxide), path.read_text())
            reached = {r['id']: r for r in generate.reached_rules(doc)}
            for n, spec in enumerate(oxide['rules'], 1):
                rid = 'PRJ.THKOX.' + str(n)
                self.assertEqual(tech.rules[rid], spec)
                self.assertEqual(reached[rid], dict(spec, applies_from='v1.2'))
                self.assertEqual(generate.rule_severity(spec), 'error')
            self.assertEqual([r['value'] for r in oxide['rules']], [200, 20, 10, None, None, None, None])
            self.assertEqual(set(tech.rules['PRJ.THKOX.2']['relative_to']), {'vtg', 'vth', 'thkox'})
            shape = tech.rules['PRJ.THKOX.6']
            self.assertEqual(shape['kind'], 'axis_aligned_rectangle')
            self.assertIn('axis-aligned rectangle', shape['message'])
            self.assertIn(f'errors.output("PRJ.THKOX.6", "error: {shape["message"]}")', path.read_text())

    def test_mos_geometry_without_oxide_rule_input(self):
        from generators.pcells.mos import MOS_DEVICES, mos
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            install_inputs(root)
            (root/'tech/thkox.json').unlink()
            for device in MOS_DEVICES:
                params = dict(W=90, L=50, NF=2, M=2, drawn_m='on')
                self.assertEqual(mos(device, root=root, **params), mos(device, **params))

    def test_invalid_marker_scope_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            install_inputs(root)
            path = root/'tech/thkox.json'
            original = path.read_text()
            for change in (
                    lambda d: d.update(marker='vtg'),
                    lambda d: d['rules'][1]['relative_to'].remove('vth'),
                    lambda d: d['rules'][2].update(id='PRJ.VTH.3'),
                    lambda d: d['rules'][3].update(value=2.5),
                    lambda d: d['rules'][-1]['drawing_forms']['layers'].remove('poly'),
                    lambda d: d['rules'][-1]['drawing_forms'].update(absolute_flags_allowed=True),
                    lambda d: d['rules'][-1]['drawing_forms'].update(absolute_path_width_allowed=True),
                    lambda d: d['rules'][-1]['drawing_forms']['plain_path'].update(extensions='signed'),
                    lambda d: d['rules'][-1]['drawing_forms']['plain_path'].update(repeated_points_allowed=True),
                    lambda d: d['rules'][-1]['drawing_forms']['plain_path'].update(turns_back_allowed=True),
                    lambda d: d['rules'][-1]['drawing_forms']['plain_path'].update(minimum_segment_length='zero'),
                    lambda d: d['rules'].pop()):
                data = json.loads(original)
                change(data)
                path.write_text(json.dumps(data))
                with self.subTest(data=data), self.assertRaises(ValueError):
                    load_rules(root)

    def test_cached_deck_tracks_oxide_input_and_refuses_invalid_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            install_inputs(root)
            extension = root/'tech/thkox.json'
            oxide = json.loads(extension.read_text())
            cache = root/'cache'
            path, doc = deck(cache, root/'tech')
            dbu_nm = doc['layers.json']['database_unit_nm']['value']
            original = path.read_text()
            for rule in oxide['rules'][:3]:
                rule['value'] += 2.5
                extension.write_text(json.dumps(oxide))
                path, _ = deck(cache, root/'tech')
                updated = path.read_text()
                line = next(s for s in updated.splitlines() if f'errors.output("{rule["id"]}"' in s)
                self.assertIn(generate.um(rule['value']), line)
                dimension = f"({generate.um(rule['value'])}r / {generate.um(dbu_nm)}r).numerator"
                self.assertIn(f"io_check.call(:{rule['kind']}, {dimension}", line)
                self.assertNotEqual(original, updated)
                original = updated
            oxide['note'] += ' Revised description.'
            extension.write_text(json.dumps(oxide))
            path, _ = deck(cache, root/'tech')
            changes = [b for a, b in zip(original.splitlines(), path.read_text().splitlines(), strict=True)
                       if a != b]
            self.assertEqual(changes, ['# INPUT_SHA256 thkox.json ' + generate.fingerprint(oxide)])
            shape = next(r for r in oxide['rules'] if r['id'] == 'PRJ.THKOX.6')
            shape['message'] += ' Drawing label "#{layer}".'
            extension.write_text(json.dumps(oxide))
            path, _ = deck(cache, root/'tech')
            self.assertIn(r'Drawing label \"\#{layer}\".', path.read_text())
            oxide['rules'][0]['value'] += 1
            extension.write_text(json.dumps(oxide))
            with self.assertRaises(ValueError):
                deck(cache, root/'tech')
            extension.unlink()
            with self.assertRaises(FileNotFoundError):
                deck(cache, root/'tech')


class SeparateBodyCoupons(unittest.TestCase):
    pairs = {
        'reach': ('reach_over', 'PRJ.WELL.TAP.1'),
        'island': ('other_island', 'PRJ.WELL.TAP.2'),
        'gate': ('second_gate', 'PRJ.VT.1'),
        'marker': ('marker_on_tap', 'PRJ.THKOX.4'),
    }
    polarities = {
        'body_n_': ('pwell', 'nimplant', 'pimplant', 'LO_MIRROR_IN', 'VSS', 'nfet_thkox'),
        'body_p_': ('nwell', 'pimplant', 'nimplant', 'HI_MIRROR_OUT', 'VDDIO', 'pfet_thkox'),
    }
    seams = ('seam_flat', 'seam_child', 'seam_open', 'seam_short')

    @classmethod
    def setUpClass(cls):
        doc = generate.load_tech()
        cls.tile = tile_size(doc)
        cls.center = cls.tile/2
        cls.dbu_nm = doc['layers.json']['database_unit_nm']['value']
        cases = [c for bad in (False, True) for c in public_cases(doc, bad)
                 if c['case_id'].startswith('body_')]
        cls.records = {c['case_id']: c for c in cases}
        if len(cls.records) != len(cases):
            raise AssertionError('Duplicate body coupon ID')

    def shapes(self, name, layer=None, *, child=False):
        case = self.records[name]
        return [(layer_name, *(v-self.center for v in rect))
                for i, (layer_name, *rect) in enumerate(case['shapes'])
                if i >= case['background_count'] and (layer is None or layer_name == layer)
                and (not child or i in case['child_indices'])]

    def boxes(self, name, layer):
        return [s[1:] for s in self.shapes(name, layer)]

    def assert_metal_partition(self, name, groups):
        """Find which front-side landing points share a connected metal1 area."""
        metal = self.boxes(name, 'metal1')
        remaining = set(range(len(metal)))
        components = []
        while remaining:
            component = [remaining.pop()]
            for index in component:
                x1, y1, x2, y2 = metal[index]
                joined = {j for j in remaining if (max(x1, metal[j][0]) <= min(x2, metal[j][2])
                                                  and max(y1, metal[j][1]) <= min(y2, metal[j][3]))}
                remaining -= joined
                component.extend(joined)
            components.append(component)
        points = {port: point for group in groups for port, point in group.items()}
        actual = {}
        for port, (x, y) in points.items():
            found, = [i for i, component in enumerate(components)
                      if any(a < x < c and b < y < d for a, b, c, d in (metal[j] for j in component))]
            actual.setdefault(found, set()).add(port)
            self.assertIn((x-32.5, y-32.5, x+32.5, y+32.5), self.boxes(name, 'contact'))
        self.assertCountEqual(list(actual.values()), [set(group) for group in groups])

    def test_registered_cases_and_single_fault_geometry(self):
        expected = {'body_p_'+mode: [] for mode in self.seams}
        for prefix, (well, _, tap_implant, _, _, _) in self.polarities.items():
            expected.update({prefix+mode: [] for mode in ('tied', 'same_rail', 'different_rail')})
            for good, (fault, rule) in self.pairs.items():
                base, edited = prefix+good, prefix+fault
                expected.update({base: [], edited: [rule]})
                with self.subTest(case=edited):
                    before, after = Counter(self.shapes(base)), Counter(self.shapes(edited))
                    removed, added = list((before-after).elements()), list((after-before).elements())
                    if good == 'reach':
                        self.assertCountEqual([s[0] for s in removed], ['active', tap_implant, 'contact', 'metal1'])
                        self.assertCountEqual(added, [(layer, x1-2.5, y1, x2-2.5, y2)
                                                      for layer, x1, y1, x2, y2 in removed])
                        for name, reach in ((base, 20000), (edited, 20002.5)):
                            diffusion, tap = self.boxes(name, 'active')
                            self.assertEqual(diffusion[2]-tap[2], reach)
                            self.assertEqual(diffusion[1::2], tap[1::2])
                        self.assertEqual(self.records[edited]['marker_box_nm'], (477.5, 0, 480, 1000))
                    if good == 'island':
                        self.assertEqual(removed, [(well, -1400, -1000, 1500, 2100)])
                        self.assertCountEqual(added, [(well, -1400, -1000, -750, 2100),
                                                      (well, -525, -1000, 1500, 2100)])
                        self.assertEqual(self.records[edited]['marker_box_nm'], added[-1][1:])
                    if good == 'gate':
                        self.assertFalse(removed)
                        self.assertEqual(len(added), 10)
                        self.assertEqual(self.boxes(edited, 'thkox')[-1], (-10, 2390, 190, 3410))
                    if good == 'marker':
                        self.assertEqual(removed, [('thkox', -897.5, -10, 190, 1010)])
                        self.assertEqual(added, [('thkox', -902.5, -10, 190, 1010)])
        self.assertEqual({name: case['expected'] for name, case in self.records.items()}, expected)
        self.assertTrue(all(case['bad'] == bool(case['expected']) for case in self.records.values()))

    def test_tap_markers_cover_the_full_rectangle(self):
        placement = SimpleNamespace(x=200_000, y=400_000)
        offsets = (placement.x, placement.y)*2
        for fault in ('reach_over', 'other_island'):
            name = 'body_n_'+fault
            specification = self.records[name]
            rule = specification['rule']
            translated_um = [Decimal(str(v+self.center+offset*self.dbu_nm))/1000
                             for v, offset in zip(specification['marker_box_nm'], offsets, strict=True)]
            perimeter = rectangle(*translated_um)

            def item(points):
                value = 'polygon: (' + ';'.join(f'{x},{y}' for x, y in points) + ')'
                return {'rule': rule, 'cell': 'RULE_CASES', 'values': [value]}

            def bounds(points):
                xs, ys = zip(*points, strict=True)
                return min(xs), min(ys), max(xs), max(ys)

            with self.subTest(case=name, rule=rule):
                intact, triangle = item(perimeter), item(perimeter[:3])
                self.assertEqual(bounds(perimeter[:3]), bounds(perimeter))
                self.assertEqual(marker_center(triangle), marker_center(intact))
                for marker in (intact, item(perimeter[::-1])):
                    check_body_marker(specification, [marker], placement, self.tile, self.dbu_nm)
                with self.assertRaisesRegex(AssertionError, '^'+re.escape(f'{name} {rule}: marker shape:')):
                    check_body_marker(specification, [triangle], placement, self.tile, self.dbu_nm)

    def test_source_side_tap_marker_and_routed_terminals(self):
        for prefix, (well, channel, body, source, rail, _) in self.polarities.items():
            for mode in (*self.pairs, 'tied'):
                name = prefix+mode
                with self.subTest(case=name):
                    diffusion, tap = self.boxes(name, 'active')
                    island, = self.boxes(name, well)
                    poly, = self.boxes(name, 'poly')
                    marker, = self.boxes(name, 'thkox')
                    self.assertLess(tap[2], poly[0])
                    for (inner, outer) in ((diffusion, self.boxes(name, channel)[0]),
                                           (tap, self.boxes(name, body)[0]),
                                           (diffusion, island), (tap, island), (marker, island)):
                        self.assertTrue(all(inner[i] > outer[i] and inner[i+2] < outer[i+2] for i in (0, 1)))
                    self.assertEqual((poly[2]-poly[0], diffusion[3]-diffusion[1]), (180, 1000))
                    self.assertEqual((marker[2]-poly[2], diffusion[1]-marker[1], marker[3]-diffusion[3]),
                                     (10, 10, 10))
                    gap = poly[0]-marker[0]
                    self.assertEqual(gap, 897.5 if mode == 'marker' else 10)
                    self.assertGreater(marker[0], tap[2])
                    ports = self.records[name]['ports']
                    self.assertEqual(ports['D'], (380, 500))
                    self.assertEqual(ports['G'], (90, 1175))
                    self.assertEqual(ports[rail], ((tap[0]+tap[2])/2, 500))
                    groups = [{port: point} for port, point in ports.items() if port != rail]
                    body_net = {rail: ports[rail]}
                    if mode == 'tied':
                        self.assertNotIn(source, ports)
                        body_net[source] = (-200, 500)
                    else:
                        self.assertEqual(ports[source], (-200, 500))
                    self.assert_metal_partition(name, groups+[body_net])

    def test_isolated_wells_at_each_potential_spacing_limit(self):
        for prefix, (well, _, _, source, rail, _) in self.polarities.items():
            for mode, gap, rule in (('same_rail', 135, 'WELL.3'), ('different_rail', 225, 'WELL.2')):
                name = prefix+mode
                with self.subTest(case=name):
                    first, second = self.boxes(name, well)
                    self.assertEqual(second[1]-first[3], gap)
                    self.assertEqual(self.records[name]['rule'], rule)
                    ports = self.records[name]['ports']
                    self.assertEqual(ports[source+'_2'], (-200, 500+3100+gap))
                    groups = [{port: point} for port, point in ports.items() if port != rail]
                    rail_group = {rail: ports[rail]}
                    if mode == 'same_rail':
                        rail_group['tap_2'] = (ports[rail][0], ports[rail][1]+3100+gap)
                        self.assertNotIn(rail+'_ALT', ports)
                    else:
                        self.assertEqual(ports[rail+'_ALT'], (ports[rail][0], ports[rail][1]+3100+gap))
                    self.assert_metal_partition(name, groups+[rail_group])

    def test_seam_on_same_and_distinct_intended_rails(self):
        flat, child, opened, joined = ('body_p_'+mode for mode in self.seams)
        self.assertEqual(self.shapes(flat), self.shapes(child))
        self.assertFalse(self.shapes(flat, child=True))
        for case, seam in ((flat, -600), (child, -600), (joined, 600)):
            left, right = self.boxes(case, 'nwell')
            self.assertEqual(left[2], right[0])
            self.assertEqual(left[2], seam)
            self.assertEqual(len(self.boxes(case, 'poly')), 1)
        self.assertEqual(len(self.boxes(joined, 'active')), 3)
        diffusion, tap = self.boxes(child, 'active')
        self.assertLess(tap[2], -600)
        self.assertGreater(diffusion[0], -600)
        self.assertIn(('nwell', -1400, -1000, -600, 2100), self.shapes(child, child=True))
        self.assertIn(('active', *tap), self.shapes(child, child=True))
        left, right = self.boxes(opened, 'nwell')
        self.assertEqual(right[0]-left[2], 225)
        self.assertEqual([s for s in self.shapes(opened) if s[0] != 'nwell'],
                         [s for s in self.shapes(joined) if s[0] != 'nwell'])
        for name in (opened, joined):
            ports = self.records[name]['ports']
            self.assertEqual((ports['VDDIO'], ports['VCORE']), ((-1000, 500), (1100, 500)))
            self.assertIn(('contact', 1067.5, 467.5, 1132.5, 532.5), self.shapes(name, child=True))
            self.assert_metal_partition(name, [{port: point} for port, point in ports.items()])

    def test_hierarchical_cdl_covers_every_case_with_intended_circuit(self):
        path = Path(__file__).resolve().parents[1]/'checks/drc/thkox_body.cdl'
        text = path.read_text()
        definitions, ignored = netlist_ref.subcircuits(text)
        self.assertFalse(ignored)
        self.assertEqual(set(definitions)-{'nfet_body_unit', 'pfet_body_unit'}, self.records.keys())
        for name, record in self.records.items():
            with self.subTest(case=name):
                prefix = name[:7]
                _, _, _, source, rail, model = self.polarities[prefix]
                mode = name.removeprefix(prefix)
                first_source = rail if mode == 'tied' else source
                devices = [('D', 'G', first_source, rail)]
                if mode in ('same_rail', 'different_rail'):
                    devices.append(('D2', 'G2', source+'_2', rail+'_ALT' if mode == 'different_rail' else rail))
                ports = list(dict.fromkeys(port for device in devices for port in device))
                if mode in ('seam_open', 'seam_short'):
                    ports.append('VCORE')
                self.assertEqual(definitions[name][1], ports)
                self.assertEqual(set(record['ports']), set(ports))
                flattened, ignored = netlist_ref.flatten(text, name)
                self.assertFalse(ignored)
                self.assertEqual([line.split()[1:] for line in flattened.splitlines()[1:-1]],
                                 [[*device, model, 'W=1000n', 'L=180n', 'NF=1', 'M=1'] for device in devices])


class BodyCouponReadback(unittest.TestCase):
    def setUp(self):
        self.contact = ((10, 0), (-4, -2, 4, 2))
        self.metal = ((11, 0), (-6, -4, 6, 4))
        self.label = BodyCouponLabel('D', (11, 1), (2, -2), 0, False, 0)
        self.expected = BodyCoupon('sample', 0.0005, [self.contact, self.metal], [self.label],
                                   [('CHILD_sample', (-100, -100))], [self.contact])

    def test_expected_coordinates_and_child_subset(self):
        layers = {
            'contact': {'gds_layer': 10, 'purposes': {'drawing': 0}},
            'metal1': {'gds_layer': 11, 'purposes': {'drawing': 0, 'label': 1}},
        }
        specification = dict(case_id='sample', background_count=1, child_indices=[1],
                             shapes=[('metal1', 0, 0, 100, 25), ('contact', 48, 49, 52, 51),
                                     ('metal1', 47, 48, 53, 52)], ports={'D': (1, -1)})
        self.assertEqual(expected_body_coupon(specification, layers, 100, 0.5), self.expected)
        compare_body_coupon(self.expected, replace(self.expected, rectangles=[self.metal, self.contact]))

    def test_wrong_top_name_and_database_unit(self):
        for property_name, actual in (
                ('top name', replace(self.expected, top_name='other')),
                ('database unit', replace(self.expected, dbu_um=0.001))):
            with self.subTest(property_name=property_name):
                with self.assertRaisesRegex(AssertionError, f'sample: {property_name}:'):
                    compare_body_coupon(self.expected, actual)

    def test_rectangle_and_label_multiplicities(self):
        stripe = ((11, 0), (-100, -100, 100, -50))
        for rectangle in (stripe, self.contact):
            with self.subTest(rectangle=rectangle):
                actual = replace(self.expected, rectangles=[*self.expected.rectangles, rectangle])
                with self.assertRaisesRegex(AssertionError, 'sample: drawing rectangles: missing \\[\\], extra'):
                    compare_body_coupon(self.expected, actual)
        for labels in ([self.label, self.label], [replace(self.label, purpose=(11, 0))]):
            with self.subTest(labels=labels):
                with self.assertRaisesRegex(AssertionError, 'sample: label names and purposes: .*extra'):
                    compare_body_coupon(self.expected, replace(self.expected, labels=labels))

    def test_label_position_and_hierarchy(self):
        for property_name, actual in (
                ('label position for D', replace(self.expected, labels=[replace(self.label, position=(3, -2))])),
                ('child placement', replace(self.expected, children=[('CHILD_sample', (-99, -100))])),
                ('child placement', replace(self.expected, children=[], child_rectangles=[])),
                ('child rectangles', replace(self.expected, child_rectangles=[self.metal]))):
            with self.subTest(property_name=property_name, actual=actual):
                with self.assertRaisesRegex(AssertionError, f'sample: {property_name}:'):
                    compare_body_coupon(self.expected, actual)

    def test_label_rotation_mirror_and_size(self):
        for property_name, value in (('rotation', 90), ('mirror', True), ('size', 40)):
            with self.subTest(property_name=property_name):
                actual = replace(self.expected, labels=[replace(self.label, **{property_name: value})])
                with self.assertRaisesRegex(AssertionError, f'sample: label {property_name} for D:'):
                    compare_body_coupon(self.expected, actual)

    def test_two_cases_with_same_destination(self):
        same_rail = replace(self.expected, top_name='body_p_same_rail')
        different_rail = replace(self.expected, top_name='body_p_different_rail')
        path = Path('body-coupons/body_p_same_rail.gds')
        self.assertEqual(verify_body_coupon_export(path, same_rail, same_rail), same_rail.top_name)
        with self.assertRaisesRegex(AssertionError, 'body_p_different_rail: filename: '
                                    r'expected body_p_different_rail\.gds, read body_p_same_rail\.gds'):
            verify_body_coupon_export(path, different_rail, different_rail)

    def test_missing_repeated_and_unexpected_case_ids(self):
        self.assertEqual(compare_body_coupon_ids(['clean', 'another'], ['faulty'],
                                                 ['faulty', 'another', 'clean']), (2, 1))
        for actual, message in (
                (['clean'], "missing \\['faulty'\\]"),
                (['clean', 'faulty', 'clean'], "extra \\['clean'\\]"),
                (['clean', 'other'], "missing \\['faulty'\\], extra \\['other'\\]")):
            with self.subTest(actual=actual):
                with self.assertRaisesRegex(AssertionError, 'case IDs: .*'+message):
                    compare_body_coupon_ids(['clean'], ['faulty'], actual)

    def test_empty_specification_group(self):
        for group, clean, faulty in (('clean', [], ['faulty']), ('faulty', ['clean'], [])):
            with self.subTest(group=group):
                with self.assertRaisesRegex(AssertionError, f'no {group} cases in specification'):
                    compare_body_coupon_ids(clean, faulty, clean+faulty)

    def test_exact_array_reports_readback_counts(self):
        with (patch('checks.drc.thkox.export_body_coupons', return_value=(2, 1)),
              patch('checks.drc.thkox.exact_array'),
              patch('checks.drc.thkox.public_exact') as public_exact):
            result = check_exact_array(Path('unused'), {})
        self.assertEqual(result, {'reference masks': len(public_exact.call_args.args[0]),
                                  'clean body coupons': 2, 'faulty body coupons': 1})


class OxideCoupons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        doc = generate.load_tech()
        cls.cases = {bad: {c['case_id']: c for c in public_cases(doc, bad)} for bad in (False, True)}

    def boxes(self, bad, case, layer):
        return [s[1:] for s in self.cases[bad][case]['shapes'] if s[0] == layer]

    def test_boundary_dimensions_and_whole_gate_margins(self):
        for bad, step in ((False, 0), (True, 2.5)):
            for case, length, width, left, right in (
                    ('PRJ.THKOX.1', 175, 200, 12.5, 12.5), ('PRJ.THKOX.3', 180, 205, 10, 15)):
                with self.subTest(bad=bad, rule=case):
                    poly, = self.boxes(bad, case, 'poly')
                    active = self.boxes(bad, case, 'active')[0]
                    marker, = self.boxes(bad, case, 'thkox')
                    self.assertEqual((poly[2]-poly[0], active[3]-active[1]), (length, 1000))
                    self.assertEqual((marker[2]-marker[0], marker[3]-marker[1]), (width-step, 1020))
                    self.assertEqual((poly[0]-marker[0], marker[2]-poly[2]), (left-step, right))
                    self.assertEqual((active[1]-marker[1], marker[3]-active[3]), (10, 10))

    def test_spacing_to_each_class_moves_only_one_edge(self):
        for peer in ('thkox', 'vtg', 'vth'):
            case = 'PRJ.THKOX.2.' + peer
            for bad, gap in ((False, 20), (True, 17.5)):
                first = self.boxes(bad, case, 'thkox')[0]
                second = self.boxes(bad, case, peer)[-1]
                self.assertEqual(second[0]-first[2], gap)
                for marker, poly, active in zip((first, second), self.boxes(bad, case, 'poly'),
                                                self.boxes(bad, case, 'active')[::2], strict=True):
                    self.assertGreater(marker[2]-marker[0], 200)
                    self.assertGreater(min(poly[0]-marker[0], marker[2]-poly[2],
                                           active[1]-marker[1], marker[3]-active[3]), 10)
            changed = [(a, b) for a, b in zip(self.cases[False][case]['shapes'],
                                               self.cases[True][case]['shapes'], strict=True) if a != b]
            (before, after), = changed
            self.assertEqual(after, (*before[:3], before[3]+2.5, before[4]))

    def test_exact_categories_and_nominal_controls(self):
        combined = {
            'PRJ.THKOX.6.nonrectangular': ['PRJ.THKOX.6', 'PRJ.VT.1'],
            'PRJ.THKOX.6.rotated': ['PRJ.THKOX.6', 'PRJ.VT.1'],
            'PRJ.VT.1.io-mixed-svt': ['PRJ.THKOX.6', 'PRJ.VT.1', 'PRJ.VTH.1', 'PRJ.VTH.2'],
            'PRJ.VT.1.io-mixed-hvt': ['PRJ.THKOX.6', 'PRJ.VT.1', 'PRJ.VTH.2'],
            'PRJ.VT.1.io-mixed-io': ['PRJ.VT.1', 'PRJ.VTH.1', 'PRJ.VTH.2'],
            'PRJ.VT.1.io-near-orphan': ['PRJ.THKOX.2', 'PRJ.VT.1'],
        }
        self.assertTrue(combined.keys() <= self.cases[True].keys())
        for bad, cases in self.cases.items():
            for c in cases.values():
                expected = combined.get(c['case_id'], [c['rule']]) if bad else []
                self.assertEqual(c['expected'], expected, c['case_id'])
        for suffix, well in (('', 'pwell'), ('-p', 'nwell')):
            case = 'PRJ.VT.1.io-controls'+suffix
            marker, = self.boxes(False, case, 'thkox')
            self.assertEqual((marker[2]-marker[0], marker[3]-marker[1]), (200, 1020))
            self.assertEqual(len(self.boxes(False, case, 'vtg')), 2)
            self.assertEqual(len(self.boxes(False, case, 'vth')), 1)
            devices = self.boxes(False, case, well)
            self.assertGreaterEqual(len(devices), 3)
            for first, second in zip(devices, devices[1:]):
                self.assertLess(first[2], second[0])

    def test_orphan_gap_and_drain_polarity(self):
        for label, expected in (('orphan-at-limit', 20), ('near-orphan', 17.5)):
            case = 'PRJ.VT.1.io-' + label
            selected, orphan = self.boxes(True, case, 'thkox')
            gate, = self.boxes(True, case, 'poly')
            self.assertEqual(orphan[0] - selected[2], expected)
            self.assertGreater(orphan[0], gate[2])
        for suffix, correct, wrong in (('', 'nimplant', 'pimplant'), ('-p', 'pimplant', 'nimplant')):
            case = 'PRJ.VT.1.io-split-implant' + suffix
            poly, = self.boxes(True, case, 'poly')
            implant, = self.boxes(True, case, correct)
            drain, tap = self.boxes(True, case, wrong)
            active, _ = self.boxes(True, case, 'active')
            self.assertEqual(implant[2], poly[2] + 95)
            self.assertEqual(drain[0], implant[2])
            self.assertLess(drain[0], active[2])
            self.assertGreaterEqual(drain[2], active[2])
            self.assertGreater(tap[1], active[3])

    def test_rotated_rectangle_encloses_the_gate(self):
        case = 'PRJ.THKOX.6.rotated'
        (layer, vertices), = self.cases[True][case]['polygons']
        self.assertEqual(layer, 'thkox')
        self.assertEqual(len(vertices), 4)
        edges = [(b[0]-a[0], b[1]-a[1]) for a, b in zip(vertices, vertices[1:] + vertices[:1])]
        for (dx, dy), (nx, ny) in zip(edges, edges[1:] + edges[:1]):
            self.assertNotEqual(dx * dy, 0)
            self.assertEqual(dx*nx + dy*ny, 0)
        poly, = self.boxes(True, case, 'poly')
        active, _ = self.boxes(True, case, 'active')
        # Each gate corner is strictly inside all four counterclockwise edges.
        for (px, py), (dx, dy) in zip(vertices, edges):
            for x in (poly[0], poly[2]):
                for y in (active[1], active[3]):
                    self.assertGreater(dx*(y-py) - dy*(x-px), 0)


# Reference geometry. Vertices are integer DBU. Split each original boundary
# at all crossings and classify each open interval by the winding number.
# Fraction is used only for points between grid vertices.
@lru_cache(maxsize=4096)
def filled_edges(loop):
    """Cancel retraced intervals, including a return split across several edges."""
    segments = [(a, b) for a, b in zip(loop, loop[1:] + loop[:1]) if a != b]
    counts = defaultdict(int)
    for a, b in segments:
        # Split only at collinear vertices, preserving integral endpoints.
        stops = sorted({p for p in loop if on_edge(p, a, b)})
        for lo, hi in zip(stops, stops[1:]):
            counts[lo, hi] += 1 if a < b else -1
    return tuple((lo, hi) if n > 0 else (hi, lo)
                 for (lo, hi), n in counts.items() for _ in range(abs(n)))


def edges(loop):
    return filled_edges(tuple(loop))


def area2(loop):
    return sum(p[0]*q[1]-p[1]*q[0] for p, q in edges(loop))


def orient(a, b, p):
    return (b[0]-a[0])*(p[1]-a[1]) - (b[1]-a[1])*(p[0]-a[0])


def on_edge(p, a, b):
    return (orient(a, b, p) == 0 and
            all(min(x, y) <= z <= max(x, y) for x, y, z in zip(a, b, p)))


def location(p, loop):
    winding = 0
    for a, b in edges(loop):
        if on_edge(p, a, b):
            return 0
        if a[1] <= p[1] < b[1] and orient(a, b, p) > 0:
            winding += 1
        if b[1] <= p[1] < a[1] and orient(a, b, p) < 0:
            winding -= 1
    return 1 if winding else -1


def cuts(a, b, other):
    """Parameters on AB where another boundary crosses or coincides."""
    axis = int(a[0] == b[0])
    for c, d in edges(other):
        s, t = orient(c, d, a), orient(c, d, b)
        if s != t:
            if s*t <= 0 and orient(a, b, c)*orient(a, b, d) <= 0:
                yield Fraction(s, s-t)
        elif s == 0:
            for p in (c, d):
                if on_edge(p, a, b):
                    yield Fraction(p[axis]-a[axis], b[axis]-a[axis])


def boundary_intervals(subject, other):
    for a, b in edges(subject):
        stops = sorted({0, 1, *cuts(a, b, subject), *cuts(a, b, other)})
        for lo, hi in zip(stops, stops[1:]):
            t = Fraction(lo+hi, 2)
            yield a, b, tuple(x+t*(y-x) for x, y in zip(a, b))


def boundary_locations(subject, other):
    return (location(mid, other) for _, _, mid in boundary_intervals(subject, other))


def adjacent_faces(a, b, mid, loops):
    # Step along either normal, stopping before the next boundary crossing.
    for sign in (-1, 1):
        dx, dy = sign*(a[1]-b[1]), sign*(b[0]-a[0])
        tip = mid[0]+dx, mid[1]+dy
        crossings = (c for loop in loops for c in cuts(mid, tip, loop) if c > 0)
        step = min(crossings, default=1) * Fraction(1, 2)
        yield mid[0]+step*dx, mid[1]+step*dy


def positive_overlap(a, b):
    # After cancelling retraced intervals, every remaining edge separates
    # faces with different winding counts. Their signed areas may sum to zero.
    if not edges(a) or not edges(b):
        return False
    for p, q, mid in boundary_intervals(a, b):
        where = location(mid, b)
        if where > 0:
            return True
        if where == 0 and any(location(face, a) > 0 and location(face, b) > 0
                              for face in adjacent_faces(p, q, mid, (a, b))):
            return True
    return 1 in boundary_locations(b, a)


def contact(a, b):
    if not edges(a) or not edges(b):
        return False
    return (any(next(cuts(p, q, b), None) is not None for p, q in edges(a))
            or any(location(p, other) >= 0 for one, other in ((a, b), (b, a)) for p, _ in edges(one)))


def contained(subject, container):
    if not edges(subject):
        return True
    if not edges(container) or -1 in boundary_locations(subject, container):
        return False
    # A hole can be entirely inside the subject. Probe the open faces on
    # both sides of each container edge, including a retraced GDS cut line.
    # The first crossing along the normal bounds a step within the same face.
    for a, b, mid in boundary_intervals(container, subject):
        if location(mid, subject) < 0:
            continue
        if any(location(face, subject) > 0 and location(face, container) < 0
               for face in adjacent_faces(a, b, mid, (subject, container))):
            return False
    return True


def short_gap(a, b, limit):
    if not edges(a) or not edges(b):
        return False
    if contact(a, b):
        return True

    def point_near_edge(p, u, v):
        dx, dy = v[0]-u[0], v[1]-u[1]
        norm = dx*dx + dy*dy
        t = min(1, max(0, Fraction((p[0]-u[0])*dx + (p[1]-u[1])*dy, norm)))
        return (p[0]-u[0]-t*dx)**2 + (p[1]-u[1]-t*dy)**2 < limit**2

    return any(point_near_edge(p, u, v) for one, other in ((a, b), (b, a))
               for p, _ in edges(one) for u, v in edges(other))


def rectangle(left, bottom, right, top):
    return [(left, bottom), (right, bottom), (right, top), (left, top)]


# Coupon coordinates below use 0.5 nm DBU. All drawn vertices are on the
# five-DBU manufacturing grid. The native adapter writes these very polygons.
def dbu_points(nm_points):
    points = [(2*x, 2*y) for x, y in nm_points]
    assert all(x % 5 == y % 5 == 0 for x, y in points)
    return [(int(x), int(y)) for x, y in points]


def nominal(well='pwell', extended=False):
    from checks.drc.thkox import device
    shapes = []
    device(lambda layer, *box: shapes.append((layer, dbu_points(rectangle(*box)))), well=well)
    marker = dbu_points(rectangle(-10, -10, 700 if extended else 190, 1010))
    shapes.append(('thkox', marker))
    return shapes, marker


def slanted_core_cases():
    """Oxide-free gate tips. The pinned thin-oxide deck accepts the small bevel."""
    random = Random(0x45C0)
    for i in range(33):
        well = 'nwell' if i % 2 else 'pwell'
        device, _ = nominal(well)
        shapes = [(layer, polygon) for layer, polygon in device if layer != 'thkox']
        reach, rise = (50, 5) if i == 0 else (random.randrange(16, 33)*2.5, random.choice((2.5, 5)))
        for shift in (0, -2.5, 2.5):
            top = 1000 + shift
            marker = dbu_points([(-20, -20), (300, -20), (300, top-rise),
                                 (180+reach-5, top-rise), (180-reach, top+rise), (-20, top+rise)])
            # At zero shift these five tips also produced coverage markers in
            # the frozen native deck. Keep its slanted-edge decisions.
            refused = shift < 0 or (shift == 0 and (reach, rise) in ((40, 5), (42.5, 5), (47.5, 5)))
            expected = {'PRJ.VT.1'} if refused else set()
            yield f'core-bevel-{i:02d}-{int(2*shift)}', shapes + [('vtg', marker)], expected


def bevel(left, right):
    # Retain the well and tap on the left, changing only the far upper edge.
    return (dbu_points([(-800, -1000), (1100, -1000)]) +
            [(2200, right[1]), right, left, (left[0], 4200), (-1600, 4200)])


def drawing_verdicts():
    return {
        'absolute-mag-case': {'PRJ.THKOX.7'}, 'absolute-angle-case': {'PRJ.THKOX.7'},
        'raw-near-case': {'PRJ.THKOX.7'}, 'import-near-case': {'PRJ.THKOX.7'},
        'offgrid-array': {'PRJ.THKOX.7'}, 'inexact-path': {'PRJ.THKOX.7'},
        'mirrored': set(), 'quarter-turn': set(), 'on-grid-array': set(),
        'exact-path': set(), 'exact-path-short': {'PRJ.THKOX.2'}, 'diagonal-exact': set(),
        'distant-peer': set(), 'unrelated-purpose': set(), 'drawing-text': {'PRJ.THKOX.7'},
        'round-end': {'PRJ.THKOX.7', 'GRID.1'}, 'absolute-width': {'PRJ.THKOX.7'},
        'absolute-width-scaled': {'PRJ.THKOX.7'}, 'relative-width-scaled': set(),
        'abs-point-touch': {'PRJ.THKOX.7', 'GRID.1'}, 'abs-point-clear': {'GRID.1'},
        'flush-scaled-path': set(), 'flush-scaled-box': set(),
        'point-square-path': {'PRJ.THKOX.7'}, 'point-square-box': set(),
        'point-square-path-short': {'PRJ.THKOX.7'}, 'point-square-box-short': {'PRJ.THKOX.2'},
        'nested-array-touch': {'PRJ.THKOX.7'}, 'nested-array-clear': set(),
        'composed-angle': {'PRJ.THKOX.7'}, 'mirror-raw': {'PRJ.THKOX.7'},
        'well-chain': {'PRJ.THKOX.7'}, 'active-chain': {'PRJ.THKOX.7'}, 'margin-touch': {'PRJ.THKOX.7'},
        'margin-clear': {'PRJ.THKOX.5'}, 'refused-shape': {'PRJ.THKOX.7'},
        **{'scaled-'+layer: {'PRJ.THKOX.7'} for layer in
           ('thkox', 'vtg', 'vth', 'poly', 'active', 'nwell', 'pwell', 'nimplant', 'pimplant')},
    }


def review_cases():
    from checks.lvs.devices.slanted_fixtures import LOST_OVERLAP

    nominal_gate = dbu_points(rectangle(0, 0, 180, 1000))
    shapes, marker = nominal()
    intruder = dbu_points([(180+x, 1000+y) for x, y in
                           [(-50, 5), (45, -5), (145, 95), (50, 105)]])
    assert positive_overlap(nominal_gate, intruder)
    yield 'clip-gate', shapes + [('vtg', intruder)], {'PRJ.VT.1'}
    notch = dbu_points([(430, 1005), (525, 995), (580, 995), (580, 1100), (430, 1100)])
    for well, channel, body in [('pwell', 'nimplant', 'pimplant'), ('nwell', 'pimplant', 'nimplant')]:
        shapes, _ = nominal(well)
        active = next(p for layer, p in shapes if layer == 'active')
        assert positive_overlap(active, notch)
        shapes = [(layer, p) for layer, p in shapes if layer != channel]
        remainder = dbu_points([(-400, -100), (580, -100), (580, 995),
                                (525, 995), (430, 1005), (430, 1100), (-400, 1100)])
        yield 'notch-'+well, shapes+[(channel, remainder), (body, notch)], {'PRJ.VT.1'}
        shapes, marker = nominal(well, extended=True)
        boundary = bevel(*dbu_points([(650, 1015), (745, 1005)]))
        assert not contained(marker, boundary)
        yield 'bevel-'+well, [(l, boundary if l == well else p) for l, p in shapes], {'PRJ.THKOX.5'}

    shapes, marker = nominal(extended=True)
    island = dbu_points([(775, 935), (625, 1085), (775, 1235), (925, 1085)])
    assert contact(marker, island) and not positive_overlap(marker, island)
    yield 'touch-tap', shapes + [('active', island), ('pimplant', dbu_points(rectangle(600, 900, 975, 1300)))], {'PRJ.THKOX.4'}

    shapes, marker = nominal()
    pair = [(layer, [(385+x, 2045+y) for x, y in loop])
            for layer, loop in zip(('vth', 'vtg'), LOST_OVERLAP)]
    assert short_gap(marker, pair[1][1], 40)
    yield 'peer-pair', shapes+pair, {'PRJ.THKOX.2', 'PRJ.VTH.1', 'PRJ.VTH.2'}
    for shift in (0, 2.5):
        tip = dbu_points([(x+shift, y+shift) for x, y in
                          [(202.5, 1022.5), (277.5, 1102.5), (352.5, 1162.5)]])
        close = short_gap(marker, tip, 40)
        assert close == (shift == 0)
        yield 'tip-'+('near' if close else 'far'), shapes+[('vtg', tip)], {'PRJ.THKOX.2'} if close else set()


def raw_gate_cases():
    # Both rectangles use perpendicular directions (20,-1) and (1,20),
    # in manufacturing-grid units. A horizontal one-step shift of active
    # changes the rightmost gate vertex by just 1/401 of a grid step.
    def rotated(x, y, width, height):
        return [(5*(x+20*u+v), 5*(y-u+20*v)) for u, v in rectangle(0, 0, width, height)]

    poly = rotated(0, -40, 3, 27)
    marker = dbu_points(rectangle(-10, -25, 215, 1025))
    peer = dbu_points(rectangle(205, 940, 315, 1040))
    for index, shift in enumerate((-1, 0, 1)):
        shapes, _ = nominal()
        active = rotated(-118+shift, 6, 16, 20)
        original_active = next(p for l, p in shapes if l == 'active')
        modified = []
        for layer, polygon in shapes:
            if layer == 'poly':
                polygon = poly
            elif layer == 'thkox':
                polygon = marker
            elif layer == 'active' and polygon == original_active:
                polygon = active
            elif layer in ('contact', 'metal1') and 2200 <= polygon[0][1] <= 2400:
                polygon = [(x+100, y) for x, y in polygon]
            modified.append((layer, polygon))
        # Intersect the two parallel pairs of boundary lines exactly.
        gate = []
        for corner, top in ((0, False), (1, False), (1, True), (0, True)):
            x, y = poly[corner]
            ax, ay = active[3 if top else 0]
            t = Fraction((ax-x)+20*(ay-y), 401)
            gate.append((x+t, y+20*t))
        right = max(x for x, y in gate)
        assert right == 410+Fraction(5*shift, 401)
        margin = marker[1][0] - right
        # The existing field-poly rule uses a snapped difference. At these
        # off-grid crossings it leaves a sub-DBU gap at one end of the gate.
        # Include its spacing category in both arrays, as on the original deck.
        base = {'POLY.5'} if right.denominator != 1 else set()
        yield f'raw-enclosure-{index}', modified, base | ({'PRJ.THKOX.3'} if margin < 20 else set())
        rules = {'PRJ.VT.1'} if positive_overlap(gate, peer) else {'PRJ.THKOX.2'}
        yield f'raw-exclusion-{index}', modified+[('vtg', peer)], base | rules

    # One connected gate and one fully covered source/drain island can each
    # be assembled from two drawings meeting along a slanted internal seam.
    shapes, _ = nominal()
    for layer in ('active', 'nimplant'):
        idx = next(i for i, (name, _) in enumerate(shapes) if name == layer)
        a, b, c, d = shapes.pop(idx)[1]
        shapes.extend([(layer, [a, b, c]), (layer, [c, d, a])])
    yield 'joined-active-and-implant', shapes, set()


def well_and_contour_cases():
    for well in ('pwell', 'nwell'):
        shapes, marker = nominal(well, extended=True)
        outer = next(p for layer, p in shapes if layer == well)
        other = [(layer, p) for layer, p in shapes if layer != well]
        a, b, c, d = outer
        # The first diagonal crosses diffusion and gate. The second clips
        # only the extended marker; no individual drawing contains it.
        lo, hi = (b[0], 600), (0, c[1])
        gate = dbu_points(rectangle(0, 0, 180, 1000))
        for label, halves in [('gate', ([a, b, c], [c, d, a])),
                              ('overhang', ([a, b, lo, hi, d], [lo, c, hi]))]:
            assert sum(abs(area2(h)) for h in halves) == abs(area2(outer))
            assert not positive_overlap(*halves)
            assert not any(contained(marker, h) for h in halves)
            assert any(contained(gate, h) for h in halves) == (label == 'overhang')
            yield f'well-seam-{label}-{well}', other+[(well, p) for p in halves], set()
        cut = dbu_points([(1100, 800), (630, 800), (580, 750), (550, 820),
                          (630, 800), (1100, 800)])
        hole = [a, b, *cut, c, d]
        assert all(side >= 0 for side in boundary_locations(marker, hole))
        assert not contained(marker, hole)
        yield 'well-hole-'+well, other+[(well, hole)], {'PRJ.THKOX.5', 'WELL.3'}

    shapes, marker = nominal()
    spur = dbu_points([(300, 400), (500, 400), (500, 600), (300, 600),
                       (300, 500), (100, 500), (300, 500)])
    gate = dbu_points(rectangle(0, 0, 180, 1000))
    assert not positive_overlap(gate, spur) and not short_gap(marker, spur, 40)
    yield 'retraced-peer', shapes+[('vtg', spur)], set()
    repeated = marker + marker[:1]
    yield 'repeated-vertex', [(l, repeated if l == 'thkox' else p) for l, p in shapes], set()
    collapsed = dbu_points([(5, 5), (20, 20), (35, 35)])
    assert not positive_overlap(marker, collapsed) and not short_gap(marker, collapsed, 40)
    yield 'collapsed-exclusion', shapes+[('vtg', collapsed)], set()


def implant_cases():
    rng = Random(31906)
    for i, (dx, dy) in enumerate(rng.sample([(5*x, 5*y) for x in range(14, 23)
                                              for y in range(12, 21)], 72)):
        well = 'nwell' if i % 2 else 'pwell'
        channel, wrong = ('pimplant', 'nimplant') if well == 'nwell' else ('nimplant', 'pimplant')
        for step in (-1, 0, 1):
            shapes, _ = nominal(well)
            active = next(p for layer, p in shapes if layer == 'active')
            x, y = active[2]
            u, v = (x-dx, y+dy+5*step), (x+dx, y-dy+5*step)
            # The original channel implant remains intact. The control
            # still has an implant/implant overlap outside the active island.
            triangle = [u, v, (x+dy, y+dx+5*step)]
            # The triangle's acute tips also violate implant width.
            rules = {'IMPLANT.3', 'IMPLANT.5'}
            if positive_overlap(active, triangle):
                rules.add('PRJ.VT.1')
            yield f'overlay-{i:02d}-{step+1}', shapes+[(wrong, triangle)], rules
            opposite = 'pwell' if well == 'nwell' else 'nwell'
            # The owning well and both implants are unchanged. The opposite
            # well necessarily overlaps the owning well and is undersized.
            well_rules = {'WELL.1', 'WELL.4'}
            if positive_overlap(active, triangle):
                well_rules.add('PRJ.VT.1')
            yield f'oppositewell-{i:02d}-{step+1}', shapes+[(opposite, triangle)], well_rules
            # No opposite implant near the drain. Truncate the channel at a
            # slanted line through the same corner, leaving its contact clear.
            base = next(p for layer, p in shapes if layer == channel)
            a, b, c, d = base
            coverage = [a, b, (b[0], v[1]), v, u, (u[0], d[1]), d]
            rules = set() if contained(active, coverage) else {'PRJ.VT.1', 'PRJ.IMPLANT.1'}
            yield f'coverage-{i:02d}-{step+1}', [(l, coverage if l == channel else p)
                                                  for l, p in shapes], rules


def seeded_cases():
    rng = Random(450319)
    gate = dbu_points(rectangle(0, 0, 180, 1000))
    slopes = rng.sample([(5*x, 5*y) for x in range(9, 17) for y in range(8, 20)], 72)
    shallow = rng.sample([(5*x, 5*y) for x in range(18, 33) for y in range(1, 6)], 72)
    for sample, ((dx, dy), (other_dx, other_dy)) in enumerate(zip(slopes, shallow, strict=True)):
        # Translating an endpoint by one grid step changes the intersection
        # at the corner by a fraction of that step.
        a, b = rng.choice([(3, 4), (5, 12), (7, 24), (8, 15)]) if sample % 2 == 0 else (
            rng.randint(2, 16), rng.randint(2, 18))
        divisor = gcd(a, b)
        a, b = a//divisor, b//divisor
        well = 'pwell' if sample % 2 == 0 else 'nwell'
        body = 'pimplant' if well == 'pwell' else 'nimplant'
        # Independent dimensions also vary the length and angle of the
        # off-corner edges independently of the boundary perturbations.
        extension = 5*rng.randint(20, 52)
        lateral = 5*rng.randint(8, 28)
        ray = rng.choice([(5, 5), (3, 7), (7, 3), (6, 4), (4, 6)])
        reach = rng.randint(5, 12)
        for step in (-1, 0, 1):
            label = f'{sample:02d}-{step+1}'
            shapes, _ = nominal(well)
            if sample % 4 >= 2:
                # Fill the drain implant notch with the opposite polarity.
                channel = 'nimplant' if well == 'pwell' else 'pimplant'
                idx = next(i for i, (layer, _) in enumerate(shapes) if layer == channel)
                lower_left, lower_right, upper_right, upper_left = shapes.pop(idx)[1]
                # Leave a full-width horizontal ledge beyond the slanted end.
                lower_right = (1350, lower_right[1])
                upper_right = (1350, upper_right[1])
                left = (960-other_dx, 2000+other_dy)
                right = (960+other_dx+5*step, 2000-other_dy)
                end = (upper_right[0], right[1])
                top = (left[0], upper_right[1])
                notch = [left, right, end, upper_right, top]
                shapes.extend([(channel, [lower_left, lower_right, end, right, left, top, upper_left]),
                               (body, notch)])
                active = next(p for layer, p in shapes if layer == 'active')
                rules = {'PRJ.VT.1'} if positive_overlap(active, notch) else set()
            else:
                if sample % 3:
                    # An X perturbation on a shallow slope moves the crossing
                    # by less than one DBU.
                    u, v = (360+other_dx+5*step, 2000-other_dy), (360-other_dx, 2000+other_dy)
                else:
                    u, v = (360+dx, 2000-dy), (360-dx, 2000+dy+5*step)
                peer = [u, v, (v[0]+extension, v[1]+lateral), (u[0]+extension, u[1]+lateral)]
                shapes.append(('vtg', peer))
                rules = {'PRJ.VT.1'} if positive_overlap(gate, peer) else {'PRJ.THKOX.2'}
            yield 'overlap-'+label, shapes, rules

            shapes, marker = nominal(well, extended=True)
            sx, sy = dx+85, dy+85
            u, v = (1400+sx, 2020-sy), (1400-sx, 2020+sy+5*step)
            # A perpendicular pair of sides keeps the foreign active legal.
            ex, ey = v[1]-u[1], u[0]-v[0]
            island = [u, v, (v[0]+ex, v[1]+ey), (u[0]+ex, u[1]+ey)]
            shapes += [('active', island), (body, dbu_points(rectangle(600, 900, 1000, 1320)))]
            yield 'contact-'+label, shapes, {'PRJ.THKOX.4'} if contact(marker, island) else set()

            shapes, marker = nominal(well, extended=True)
            if sample % 2 == 0:
                boundary = bevel((1400-other_dx, 2020+other_dy),
                                 (1400+other_dx+5*step, 2020-other_dy))
                boundary[2] = (2200, 1900-lateral)
            else:
                # All four marker corners are in the well. A concave notch
                # can nevertheless cross the middle of the top marker edge.
                boundary = dbu_points(rectangle(-800, -1000, 1100, 2100))
                boundary[3:3] = [(1540+other_dx, 4200), (1380, 2020+5*step),
                                 (1100, 2020+5*step), (1080, 2300+other_dy+extension),
                                 (1080, 4200)]
            rules = set() if contained(marker, boundary) else {'PRJ.THKOX.5'}
            yield 'containment-'+label, [(l, boundary if l == well else p) for l, p in shapes], rules

            shapes, marker = nominal(well)
            if sample % 3 == 1:
                # The closest point is a sharp tip. Vary diagonal approaches
                # to the corner and vertical approaches to the marker edge.
                rx, ry = ray
                if step < 0:
                    tx, ty = 380+5*rx, 2020+5*ry
                elif step > 0:
                    tx, ty = 380+5*(rx+1), 2020+5*(ry+1)
                else:
                    tx, ty = 380-lateral, 2060
                tip = [(tx, ty), (tx+5*(reach*rx-1), ty+5*(reach*ry+1)),
                       (tx+5*(2*reach*rx+1), ty+5*(2*reach*ry-2))]
            else:
                # In manufacturing-grid units the supporting line has equation
                # b*x + a*y = c, relative to the upper-right oxide corner.
                # Coprime normals give on-grid endpoints on either side of the
                # perpendicular foot. Pythagorean normals also test exact equality.
                c = isqrt(64*(a*a+b*b)) + step
                x = next(i for i in range(a) if (c-b*i) % a == 0)
                y = (c-b*x)//a
                arm = 2 + abs(y)//b
                tip = [(380+5*px, 2020+5*py) for px, py in
                       [(x+a*arm, y-b*arm), (x-a*arm, y+b*arm), (x+20, y+20)]]
                tip[-1] = (tip[-1][0]+extension, tip[-1][1]+lateral)
            rules = {'PRJ.THKOX.2'} if short_gap(marker, tip, 40) else set()
            yield 'distance-'+label, shapes+[('vtg', tip)], rules


class ExactReferenceTests(unittest.TestCase):
    def test_boundary_topology(self):
        square = rectangle(0, 0, 40, 40)
        for peer, overlap, touches, inside, near in (
                (square[::-1], True, True, True, True),
                (rectangle(10, 10, 20, 20), True, True, True, True),
                ([(20, 60), (60, 20), (80, 70)], False, True, False, True),
                ([(20, 60), (60, 19), (80, 70)], True, True, False, True),
                (rectangle(80, 0, 90, 10), False, False, False, False),
                (rectangle(79, 0, 90, 10), False, False, False, True)):
            self.assertEqual((positive_overlap(peer, square), contact(peer, square),
                              contained(peer, square), short_gap(peer, square, 40)),
                             (overlap, touches, inside, near))
        notch = [(0, 0), (50, 0), (50, 50), (21, 50), (20, 39), (19, 50), (0, 50)]
        self.assertTrue(all(location(p, notch) >= 0 for p in square))
        self.assertFalse(contained(square, notch))

    def test_holes_and_degenerate_contours(self):
        square = rectangle(0, 0, 40, 40)
        repeated = square + square[:1]
        collapsed = [(1, 1), (4, 4), (7, 7)]
        for predicate in (positive_overlap, contact, lambda a, b: short_gap(a, b, 40)):
            self.assertTrue(predicate(square, repeated))
            self.assertFalse(predicate(square, collapsed))
            self.assertFalse(predicate(collapsed, square))
        self.assertTrue(contained(repeated, square))
        self.assertTrue(contained(square, repeated))
        self.assertTrue(contained(collapsed, square))
        self.assertFalse(contained(square, collapsed))
        self.assertEqual(len(list(well_and_contour_cases())), 9)

    def test_retraced_spur_has_no_filled_boundary(self):
        body = rectangle(300, 400, 500, 600)
        spur = body + [(300, 500), (100, 500), (190, 500), (300, 500)]
        marker = rectangle(-10, -10, 190, 1010)
        for loop in (spur, spur[::-1], spur[-3:]+spur[:-3]):
            self.assertEqual(location((180, 500), loop), -1)
            self.assertEqual(location((300, 500), loop), 0)
            self.assertFalse(positive_overlap(marker, loop))
            self.assertFalse(contact(loop, marker))
            self.assertFalse(short_gap(loop, marker, 20))
            self.assertTrue(contained(loop, body))

    def test_oppositely_wound_filled_squares(self):
        # The negative-extension path and its boundary have this same outline.
        outline = [(150, 600), (150, 650), (250, 650), (250, 700), (200, 700), (200, 600)]
        self.assertEqual(area2(outline), 0)
        squares = rectangle(150, 600, 200, 650), rectangle(200, 650, 250, 700)
        self.assertTrue(contact(*squares))
        self.assertFalse(positive_overlap(*squares))
        for square in squares:
            self.assertTrue(positive_overlap(outline, square))
            self.assertTrue(positive_overlap(square, outline))
            self.assertTrue(contact(outline, square))
            self.assertTrue(short_gap(outline, square, 40))
            self.assertTrue(contained(square, outline))
            self.assertFalse(contained(outline, square))
        self.assertFalse(positive_overlap(outline, rectangle(150, 650, 200, 700)))

    def test_implant_and_well_families_isolate_both_polarities(self):
        groups = defaultdict(list)
        for name, shapes, expected in implant_cases():
            family, _, step = name.split('-')
            well = shapes[0][0]
            groups[family, well, int(step)].append('PRJ.VT.1' in expected)
        self.assertEqual(set(key[0] for key in groups), {'overlay', 'coverage', 'oppositewell'})
        self.assertEqual(len(groups), 18)
        for (_, _, step), verdicts in groups.items():
            self.assertEqual(verdicts, [step == 0]*36)

    def test_seeded_reference_covers_both_verdicts(self):
        outcomes = defaultdict(dict)
        for name, shapes, expected in seeded_cases():
            predicate = name.split('-')[0]
            geometry = tuple((layer, tuple(polygon)) for layer, polygon in shapes)
            outcomes[predicate][geometry] = frozenset(expected)
            for _, polygon in shapes:
                self.assertNotEqual(sum(p[0]*q[1]-p[1]*q[0] for p, q in edges(polygon)), 0, name)
            self.assertTrue(all(x % 5 == y % 5 == 0 for _, loop in shapes for x, y in loop))
        self.assertEqual(set(outcomes), {'overlap', 'contact', 'containment', 'distance'})
        targets = dict(overlap='PRJ.VT.1', contact='PRJ.THKOX.4',
                       containment='PRJ.THKOX.5', distance='PRJ.THKOX.2')
        for predicate, masks in outcomes.items():
            self.assertGreaterEqual(len(masks), 200, predicate)
            self.assertEqual({targets[predicate] in ids for ids in masks.values()}, {False, True})
        self.assertEqual(len(list(review_cases())), 9)
