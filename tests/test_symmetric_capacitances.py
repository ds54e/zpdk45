# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the shipped post-fit rule, both target edges and circuit-node symmetry."""
import copy
from itertools import product
import json
import math
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from models.fit import shipped
from models.fit.spice import Simulator
from models.fit.run import parse_library
from checks.models import tt_targets
from checks.models.grid import capacitance as cap

ROOT = Path(__file__).resolve().parents[1]


def assert_pairs(test, text):
    # MC name-resolution placeholders are uninstantiated default-only models.
    # Refuse any added parameter there rather than overlooking a hidden pair.
    for line in text.splitlines():
        if line.lower().startswith('.model ') and '(' not in line:
            test.assertRegex(line, r'^\.model zpdk45_[np]fet_core\.0 [np]mos level=54 version=4\.8$')
    blocks = re.findall(r'(?im)^\.model\s+(\S+)\s+[np]mos\s*\(([^)]*)\)', text)
    test.assertTrue(blocks)
    pair_names = tuple(name for pair in shipped.PAIRS for name in pair)
    for model, block in blocks:
        fields = {name: [] for name in pair_names}
        for name, value in re.findall(r'(\w+)\s*=\s*([^\s)]+)', block):
            name = name.lower()
            if name in fields:
                fields[name].append(value)
        for name, assignments in fields.items():
            test.assertTrue(assignments, f'{model}: missing assignment for {name}')
            test.assertEqual(len(assignments), 1, f'{model}: duplicate assignment for {name}')
        for source, drain in shipped.PAIRS:
            source_value = float(fields[source][0])
            drain_value = float(fields[drain][0])
            test.assertTrue(math.isfinite(source_value), f'{model}: nonfinite {source}')
            test.assertTrue(math.isfinite(drain_value), f'{model}: nonfinite {drain}')
            test.assertEqual(source_value, drain_value, f'{model}: unequal {source} and {drain}')


class SymmetricCapacitanceTests(unittest.TestCase):
    def test_all_models_in_every_shipped_section_and_individual_faults(self):
        for name in ('zpdk45.lib', 'zpdk45_corner.lib', 'zpdk45_mc.lib'):
            text = (ROOT/'models/lib'/name).read_text()
            assert_pairs(self, text)
            for source, _ in shipped.PAIRS:
                for match in re.finditer(r'(?m)^\+ '+source+r'=(\S+)', text):
                    changed = text[:match.start(1)] + str(float(match[1])*1.01) + text[match.end(1):]
                    with self.subTest(library=name, parameter=source, position=match.start()), self.assertRaises(AssertionError):
                        assert_pairs(self, changed)
            if name == 'zpdk45_mc.lib':
                changed = text.replace('nmos level=54 version=4.8', 'nmos level=54 version=4.8 cgso=1e-9', 1)
                with self.assertRaises(AssertionError):
                    assert_pairs(self, changed)

    def test_duplicate_pair_assignments_in_one_model_are_rejected(self):
        text = (ROOT/'models/lib/zpdk45.lib').read_text()
        duplicate_source = text.replace('\n+ cgso=', '\n+ cgso=99\n+ cgso=', 1)
        drain = re.search(r'(?m)^\+ cgdo=(\S+)$', text)
        duplicate_drain = text.replace(drain[0], f'{drain[0]}\n+ CgDo={drain[1]}', 1)

        for parameter, changed in (('cgso', duplicate_source), ('cgdo', duplicate_drain)):
            with self.subTest(parameter=parameter), self.assertRaisesRegex(
                AssertionError, rf'nfet_core\.1: duplicate assignment for {parameter}$'
            ):
                assert_pairs(self, changed)

    def test_pair_assignments_are_case_insensitive_and_local_to_each_model(self):
        text = (ROOT/'models/lib/zpdk45.lib').read_text()
        assert_pairs(self, text)
        assert_pairs(self, text.replace('\n+ cgdo=', '\n+ CgDo=', 1))

    def test_rule_changes_exactly_four_fields_and_control_restores_checkpoint(self):
        for p, original in shipped.selected().items():
            saved = copy.deepcopy(original)
            changed, record = shipped.symmetric_channel_capacitances(original)
            self.assertEqual(original, saved)
            self.assertEqual({k for k in original if original[k] != changed[k]}, {s for s, _ in shipped.PAIRS})
            self.assertEqual(len(record), 4)
            self.assertEqual(shipped.symmetric_channel_capacitances(changed)[0], changed)
        text, _ = shipped.render()
        restored = parse_library(shipped.previous_source_values(text))
        for p, parameters in shipped.selected().items():
            self.assertEqual({k: restored[p][k] for k in parameters}, parameters)
        with self.assertRaises(ValueError):
            shipped.previous_source_values('* empty')

    def test_source_edge_exchanges_pins_and_geometry_not_parameters(self):
        sim = Simulator()
        device = {'w': 1e-6, 'l': .05e-6, 'ad': 2e-12, 'as': 1e-12, 'pd': 20e-6, 'ps': 10e-6}
        normal = sim.circuit('n', {}, [device], drain_ac=1)
        swapped = sim.circuit('n', {}, [device], drain_ac=1, exchanged=True)
        self.assertEqual([line for line in normal if not line.startswith('m0 ')],
                         [line for line in swapped if not line.startswith('m0 ')])
        line = next(line for line in swapped if line.startswith('m0 '))
        self.assertIn('m0 s0 g0 d0 0 nfet_core', line)
        self.assertIn('ad=1e-12 as=2e-12 pd=1e-05 ps=2e-05', line)

    def test_both_edge_values_are_required_and_checked(self):
        expected = json.loads(tt_targets.EXPECTED.read_text())
        rows = copy.deepcopy(expected['rows'])
        for row in rows:
            if row['id'] in tt_targets.EDGE_ROWS:
                self.assertEqual(set(row['value']), {'drain', 'source'})
                for edge in ('drain', 'source'):
                    changed = copy.deepcopy(rows)
                    next(r for r in changed if r['id'] == row['id'])['value'][edge] *= 1.000002
                    self.assertTrue(tt_targets.compare(changed, expected))
                    del next(r for r in changed if r['id'] == row['id'])['value'][edge]
                    self.assertTrue(tt_targets.compare(changed, expected))

    def observations(self):
        result = []
        for point in cap.symmetry_points():
            for gate, drain in [(0, 0), *product((0, 1), cap.DRAIN_BIASES)]:
                # At zero, unequal gate shares are intentionally permitted.
                values = dict(cgd_f=2e-15, cgs_f=3e-15, cdb_f=4e-15, csb_f=4e-15)
                result.append(dict(point=point, gate_magnitude_v=gate, drain_normalized_v=drain,
                    capacitances=dict(normal=values, swapped=copy.deepcopy(values))))
        return result

    def test_symmetry_coverage_each_component_and_missing_data(self):
        rows = self.observations()
        self.assertTrue(cap.symmetry(rows)['passed'])
        for index in (0, 1, -1):
            for component in ('cgd_f', 'cgs_f', 'cdb_f', 'csb_f'):
                changed = copy.deepcopy(rows)
                changed[index]['capacitances']['swapped'][component] *= 1.000002
                allowed = index == 0 and component.startswith('cg')
                self.assertEqual(cap.symmetry(changed)['passed'], allowed)
        for bad in (rows[:-1], rows+[rows[0]]):
            with self.assertRaises(ValueError):
                cap.symmetry(bad)
        for index in (0, 1):
            changed = copy.deepcopy(rows)
            del changed[index]['capacitances']['swapped']
            with self.assertRaises(ValueError):
                cap.symmetry(changed)
        changed = copy.deepcopy(rows)
        changed[1]['capacitances']['swapped']['cgd_f'] = math.nan
        with self.assertRaises(ValueError):
            cap.symmetry(changed)
        self.assertEqual(cap.relative_difference(0, 0), 0)
        self.assertEqual(cap.relative_difference(0, 1e-30), 1)

    def test_explicit_junction_geometry_and_area_only_control(self):
        direct = [p for p in cap.symmetry_points() if p.get('direct')]
        self.assertEqual({p['polarity'] for p in direct}, {'n', 'p'})
        for p in direct:
            payload = cap.deck(p, 0, 'b', 'lib')
            self.assertIn('.lib "lib/zpdk45.lib" tt', payload)
            self.assertIn('Mn dn gn sn bn '+p['polarity']+'fet_core ', payload)
            self.assertIn('Ms ss gs ds bs '+p['polarity']+'fet_core ', payload)
            self.assertEqual(payload.count('ad=1e-12 as=1e-12 pd=4e-06 ps=4e-06'), 2)
        rows = self.observations()
        for p in direct:
            changed = copy.deepcopy(rows)
            row = next(r for r in changed if r['point'] == p and r['drain_normalized_v'] == 0)
            row['capacitances']['normal']['csb_f'] *= 1.01
            self.assertFalse(cap.symmetry(changed)['passed'])
            missing = [r for r in rows if r['point'] != p]
            with self.assertRaises(ValueError):
                cap.symmetry(missing)

        # Inspect the build-only control and require detection in each polarity.
        import tempfile
        root = ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        def fake_sample(simulator, directory, library, point, gate, drain=0, **kwargs):
            before = parse_library((ROOT/'models/lib/zpdk45.lib').read_text())
            after = parse_library((library/'zpdk45.lib').read_text())
            for polarity in ('n', 'p'):
                self.assertEqual({k for k in before[polarity] if before[polarity][k] != after[polarity][k]}, {'cjs'})
                self.assertEqual(after[polarity]['cjs'], shipped.selected()[polarity]['cjs'])
            self.assertTrue(point['direct'])
            return dict(point=point, drain_normalized_v=drain, capacitances=dict(
                normal=dict(cgd_f=1, cgs_f=1, cdb_f=1, csb_f=2),
                swapped=dict(cgd_f=1, cgs_f=1, cdb_f=2, csb_f=1)))
        with tempfile.TemporaryDirectory(dir=root) as work, patch.object(cap, 'sample', side_effect=fake_sample):
            self.assertTrue(cap.previous_area_control(None, Path(work), ROOT/'models/lib'))
        def undetected_p(*args, **kwargs):
            row = fake_sample(*args, **kwargs)
            if args[3]['polarity'] == 'p':
                row['capacitances'] = {side: dict(cgd_f=1, cgs_f=1, cdb_f=1, csb_f=1)
                                       for side in ('normal', 'swapped')}
            return row
        with tempfile.TemporaryDirectory(dir=root) as work, patch.object(cap, 'sample', side_effect=undetected_p):
            self.assertFalse(cap.previous_area_control(None, Path(work), ROOT/'models/lib'))

    def test_bad_source_edge_fails_target_even_with_good_drain(self):
        from unittest.mock import patch
        from models.fit.scoring import targets
        spec = next(r for r in targets('n') if r['id'] == 'N-P-03')
        result = dict(rows=[dict(id=spec['id'], value=1.2, verdict='PASS')], execution_errors=[])
        with patch.object(tt_targets, 'measure', return_value=result), patch.object(tt_targets, 'Measurements') as probe:
            probe.return_value.values = {spec['id']: 2.635}
            probe.return_value.errors = {}
            probe.return_value.execution_errors = []
            measured = tt_targets.measure_both_edges(None, 'n', {})
            probe.return_value.parasitics.assert_called_once_with(exchanged=True)
        self.assertEqual(measured['rows'][0]['verdict'], 'FAIL')
        self.assertEqual(measured['rows'][0]['value'], dict(drain=1.2, source=2.635))

    def test_selector_copies_change_only_selectors_and_sweep_both_directions(self):
        from checks.models.grid import zero_bias
        text = (ROOT/'models/lib/zpdk45.lib').read_text()
        before = parse_library(text)
        for cm, xp in zero_bias.SELECTORS:
            after = parse_library(zero_bias.selector_copy(text, cm, xp))
            for p in 'np':
                self.assertEqual(after[p].pop('capmod'), cm)
                self.assertEqual(after[p].pop('xpart'), xp)
                self.assertEqual(after[p], before[p])
        with self.assertRaises(ValueError):
            zero_bias.selector_copy(text, 3, 0)
        for point in cap.points():
            payload = zero_bias.sweep_deck(point, 1, 'd', 'lib')
            self.assertEqual(payload.count('wrdata up-'), len(zero_bias.BIASES))
            self.assertEqual(payload.count('wrdata down-'), len(zero_bias.BIASES))
            self.assertEqual(zero_bias.BIASES, tuple(sorted(zero_bias.BIASES)))
            self.assertIn(-1e-12, zero_bias.BIASES)
            self.assertIn(1e-12, zero_bias.BIASES)
