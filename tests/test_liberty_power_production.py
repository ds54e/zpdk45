# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Production power checks that need neither a staged candidate nor EDA tools."""
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict, replace
from io import StringIO
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.liberty.power import production, production_fixture as fixture
from checks.liberty.power.check import quarter_rate_leakage_note
from generators.digital.liberty.characterize.release import filename
from generators.digital.liberty.config import CORNERS, ROOT
from generators.digital.liberty.record import digest
from generators.digital.power import record
from generators.digital.power.inventory import GRID, plan, states
from generators.digital.power.liberty import tables


class ProductionRecord(unittest.TestCase):
    def test_receipt_binds_all_views_cells_and_pieces(self):
        timing_bytes = (ROOT/'liberty/record.json').read_bytes()
        timing = json.loads(timing_bytes)
        names = {filename(*view) for view in production.VIEWS}
        # The standalone checker is for the six-view release.
        timing['files'] = {name: {'sha256': '1'*64} for name in names}
        timing_bytes = json.dumps(timing).encode()
        specs = plan()
        receipt = dict(schema=1, scope='production', timing_record_sha256=digest(timing_bytes),
                       files=dict.fromkeys(names), cells=list(specs),
                       pieces={f'{name}/{corner}': '2'*64 for name, corner in product(specs, CORNERS)})
        self.assertEqual(production.check_record(receipt, timing_bytes, specs), dict.fromkeys(names, '1'*64))
        faults = (
            ({'timing_record_sha256': '0'*64}, 'Timing record digest'),
            ({'cells': [*specs, 'MUX2_X1']}, 'cell inventory'),
            ({'pieces': dict(receipt['pieces'], **{'SDFF_X1/ff': 'bad'})}, 'piece inventory or digest'),
            ({'files': {name: None for name in sorted(names)[1:]}}, 'view inventory'),
        )
        for changes, message in faults:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                production.check_record({**receipt, **changes}, timing_bytes, specs)
        with self.assertRaisesRegex(ValueError, 'Duplicate power record key'):
            json.loads('{"files": {}, "files": {}}', object_pairs_hook=production.unique_object)


class ProductionPayload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = 'MUX2_X1'
        cls.specs = plan((cls.name,))
        spec = cls.specs[cls.name]
        rows = [dict(event=asdict(event), slew_ps=slew, load_ff=load,
                     internal_j=(1e-15+slew*1e-17)*(1 if event.edge == 'rise' else 2))
                for event, slew, load in record.measurements(cls.name, spec, True)]
        leakage_rows = [dict(state=list(inputs.items()), q=q, leakage_w=1e-9)
                        for inputs, q in states(cls.name, spec)]
        cls.groups, cls.leakage = tables.payload(
            dict(header={'mode': 'production'}, events=rows, leakage=leakage_rows), spec)
        cls.base = 'library (mux_only) {\n  time_unit : "1ns";\n  voltage_unit : "1V";\n'
        cls.base += '  capacitive_load_unit (1, pf);\n  leakage_power_unit : "1nW";\n'
        cls.base += '  cell (MUX2_X1) {\n'
        for pin in [*spec['inputs'], spec['output']]:
            direction = 'output' if pin == spec['output'] else 'input'
            cls.base += f'    pin ({pin}) {{\n      direction : {direction};\n    }}\n'
        cls.base += '  }\n}\n'

    def candidate(self, groups, leakage):
        return tables.overlay(self.base, {self.name: (groups, leakage)})

    def test_audits_production_grids_and_exact_cell_and_group_inventory(self):
        correct = self.candidate(self.groups, self.leakage)
        payload = production.audit_view(correct, self.base, self.specs)
        self.assertIn(production.SELECT, payload[self.name][0])
        with self.assertRaisesRegex(ValueError, 'Liberty cell inventory'):
            production.audit_view(production.replace_cell(correct, self.name, lambda _: ''),
                                  self.base, self.specs)

        input_group = next(group for group in self.groups if not group.related)
        bad_grid = replace(input_group, slews_ps=GRID.slews_ps[:-1],
                           values_j={edge: rows[:-1] for edge, rows in input_group.values_j.items()})
        output_group = next(group for group in self.groups if group.related)
        bad_output_grid = replace(output_group, loads_ff=GRID.loads_ff[:-1],
                                  values_j={edge: tuple(row[:-1] for row in rows)
                                            for edge, rows in output_group.values_j.items()})
        invalid = (
            (self.groups[:-1], self.leakage, 'group inventory'),
            ((*self.groups, self.groups[0]), self.leakage, 'group inventory'),
            (tuple(bad_grid if g == input_group else g for g in self.groups),
             self.leakage, 'incomplete production power grid'),
            (tuple(bad_output_grid if g == output_group else g for g in self.groups),
             self.leakage, 'incomplete production power grid'),
            (self.groups, self.leakage[:-1], 'leakage condition inventory'),
            (self.groups, tuple((when, -value) for when, value in self.leakage), 'negative leakage'),
        )
        for groups, leakage, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                production.audit_view(self.candidate(groups, leakage), self.base, self.specs)
        for value in ('NaN', 'Inf'):
            broken = correct.replace('value : 1;', f'value : {value};', 1)
            with self.assertRaisesRegex(ValueError, 'Nonfinite'):
                production.audit_view(broken, self.base, self.specs)
        with self.assertRaisesRegex(ValueError, 'power library units'):
            production.audit_view(correct.replace('"1nW"', '"1uW"'), self.base, self.specs)

    def test_audits_sequential_leakage_with_input_fixed_outputs(self):
        for name, fixed, held in (
            ('DLH_X1', '!D & G', '!D & !G'),
            ('DFFR_X1', '!D & !CLK & !RN', '!D & !CLK & RN'),
            ('DFFR_X2', '!D & !CLK & !RN', '!D & !CLK & RN'),
        ):
            with self.subTest(name=name):
                specs = plan((name,))
                spec = specs[name]
                event_rows = [dict(event=asdict(event), slew_ps=slew, load_ff=load, internal_j=1e-15)
                              for event, slew, load in record.measurements(name, spec, True)]
                leakage_rows = [dict(state=list(inputs.items()), q=q, leakage_w=1e-9)
                                for inputs, q in states(name, spec)]
                piece = dict(header={'mode': 'production'}, events=event_rows, leakage=leakage_rows)
                groups, leakage = tables.payload(piece, spec)
                production.audit_payload({name: (groups, leakage)}, specs)
                for original, wrong in ((fixed, fixed + ' & !Q'), (held + ' & !Q', held)):
                    self.assertIn(original, dict(leakage))
                    changed = tuple((wrong if when == original else when, value) for when, value in leakage)
                    with self.subTest(condition=wrong):
                        with self.assertRaisesRegex(ValueError, 'leakage condition inventory'):
                            production.audit_payload({name: (groups, changed)}, specs)

    def test_select_mutation_keeps_the_group_and_swaps_its_edges(self):
        source = self.candidate(self.groups, self.leakage)
        original = production.audit_view(source, self.base, self.specs)
        group = original[self.name][0][production.SELECT]
        swapped = replace(group, values_j={edge: group.values_j[other]
                                           for edge, other in (('rise', 'fall'), ('fall', 'rise'))})
        changed = production.replace_select_group(source, swapped)
        mutated = production.audit_view(changed, self.base, self.specs)
        untouched = deepcopy(original)
        untouched[self.name][0][production.SELECT] = mutated[self.name][0][production.SELECT]
        self.assertEqual(mutated, untouched)
        self.assertAlmostEqual(mutated[self.name][0][production.SELECT].values_j['rise'][0][0],
                               group.values_j['fall'][0][0], places=28)

    def test_replay_compares_select_output_edges_separately(self):
        group = next(group for group in self.groups if production.table_key(group) == production.SELECT)
        samples = {'rise': 3.6e-15, 'fall': 1.8e-15}
        comparisons = production.select_comparisons(group, samples)
        self.assertTrue(all(row['passed'] for row in comparisons.values()))
        comparisons = production.select_comparisons(group, dict(rise=samples['fall'], fall=samples['rise']))
        self.assertTrue(all(not row['passed'] for row in comparisons.values()))
        for incomplete in ({}, {'rise': 3.6e-15}, {**samples, 'other': 0.}):
            with self.subTest(samples=incomplete), self.assertRaisesRegex(ValueError, 'both rise and fall'):
                production.select_comparisons(group, incomplete)

    def select_averaging_inputs(self):
        groups = {production.table_key(group): group for group in self.groups}
        activity = {'rises': 2, 'falls': 2}
        meter = dict(traces={'a': [(0, 0)], 'b': [(0, 1)]},
                     transitions={'mux_y': activity, 'sel': activity},
                     window_ps=[42000, 82000], total_load_ff=4,
                     slew_ps={'sel': {'rise': 20, 'fall': 80}})
        samples = {}
        load = GRID.loads_ff.index(4)
        for key in (production.SELECT_AB01, production.SELECT):
            samples[key[2]] = {
                edge: dict(meter_j=groups[key].values_j[edge][GRID.slews_ps.index(slew)][load])
                for edge, slew in (('rise', 20), ('fall', 80))
            }
        mean = sum(row['meter_j'] for edges in samples.values() for row in edges.values())*25e6
        return groups, meter, samples, mean

    def test_reader_limit_requires_all_three_proofs(self):
        groups, meter, samples, expected = self.select_averaging_inputs()
        spec = self.specs[self.name]
        point = fixture.mux_select_point(meter)
        self.assertIsNotNone(point)
        internal = expected*1.2
        absent = {key: group for key, group in groups.items() if key != production.SELECT}
        self.assertIsNone(production.select_averaging_guard(absent, spec, point, samples, expected, internal))
        self.assertIsNone(production.select_averaging_guard(
            groups, {**spec, 'sequential': 'ff'}, point, samples, expected, internal))

        missing_state = {production.SELECT_AB01[2]: samples[production.SELECT_AB01[2]]}
        missing_edge = deepcopy(samples)
        del missing_edge[production.SELECT[2]]['fall']
        wrong_edge = deepcopy(samples)
        wrong_edge[production.SELECT_AB01[2]]['rise']['meter_j'] *= 1.2
        cases = (
            ('complete proof', samples, expected, internal, (True, True, True)),
            ('missing state', missing_state, expected, internal, (False, True, True)),
            ('missing edge', missing_edge, expected, internal, (False, True, True)),
            ('wrong edge energy', wrong_edge, expected, internal, (False, True, True)),
            ('wrong reader mean', samples, expected*1.005, internal, (True, False, True)),
            ('wrong metered power', samples, expected, expected*1.4, (True, True, False)),
        )
        for label, replay, actual, metered_internal, passes in cases:
            with self.subTest(label=label):
                metered = dict(internal=metered_internal, switching=3e-7, leakage=1e-9)
                metered['total'] = sum(metered.values())
                meter['gross_supply_w'] = {'mux': metered['total']}
                observed = {'mux': {**metered, 'internal': actual,
                                    'total': metered['total']+actual-metered_internal}}
                with patch.object(fixture, 'power_breakdown', return_value={'mux': metered}):
                    row, errors = production.evaluate_report(
                        'tt', 'max', 'select_ab01', observed, meter, {}, {self.name: (groups, {})}, replay)
                proof = row['reader_limit']
                self.assertEqual(tuple(proof[key]['passed'] for key in
                                       ('per_table_replay', 'unweighted_mean', 'exercised_state')), passes)
                self.assertEqual(proof['exercised_state']['when'], production.SELECT_AB01[2])
                self.assertEqual(proof['exercised_state']['table_w'],
                                 proof['unweighted_mean']['table_power_w'][production.SELECT_AB01[2]])
                self.assertEqual(proof['exercised_state']['metered_w'], metered_internal)
                self.assertFalse(row['comparisons']['mux']['internal']['passed'])
                self.assertEqual(proof['passed'], all(passes))
                self.assertEqual(proof['separated'], all(passes))
                self.assertEqual(bool(errors), not proof['separated'])
                if errors:
                    self.assertEqual(len(errors), 1)
                    self.assertIn('/select_ab01/mux: internal differs', errors[0])

    def test_reader_limit_does_not_exempt_other_power_comparisons(self):
        groups, meter, samples, expected = self.select_averaging_inputs()
        terms = dict(internal=expected*1.2, switching=3e-7, leakage=1e-9)
        terms['total'] = sum(terms.values())
        metered = {instance: terms for instance in ('mux', 'buf1')}
        meter['gross_supply_w'] = dict.fromkeys(metered, terms['total'])
        for instance, term in (('mux', 'switching'), ('buf1', 'internal')):
            with self.subTest(instance=instance, term=term):
                observed = {name: dict(power) for name, power in metered.items()}
                observed['mux']['internal'] = expected
                observed['mux']['total'] += expected-terms['internal']
                observed[instance][term] += terms[term]*.2
                observed[instance]['total'] += terms[term]*.2
                with patch.object(fixture, 'power_breakdown', return_value=metered):
                    row, errors = production.evaluate_report(
                        'tt', 'max', 'select_ab01', observed, meter, {}, {self.name: (groups, {})}, samples)
                self.assertTrue(row['reader_limit']['passed'])
                self.assertTrue(row['reader_limit']['separated'])
                comparison = row['comparisons'][instance][term]
                self.assertFalse(comparison['passed'])
                self.assertNotIn('disposition', comparison)
                self.assertEqual(len(errors), 1)
                self.assertIn(f'/select_ab01/{instance}: {term} differs', errors[0])

    def test_magnitude_mutation_changes_only_internal_power_values(self):
        source = self.candidate(self.groups, self.leakage)
        original, original_leakage = production.audit_view(source, self.base, self.specs)[self.name]
        changed = production.scale_internal_power(source, self.name)
        mutated, mutated_leakage = production.audit_view(changed, self.base, self.specs)[self.name]
        self.assertEqual(production.replace_cell(changed, self.name, lambda _: ''),
                         production.replace_cell(source, self.name, lambda _: ''))
        self.assertEqual(mutated_leakage, original_leakage)
        for key, group in original.items():
            scaled = mutated[key]
            self.assertEqual(replace(scaled, values_j=group.values_j), group)
            for edge, rows in group.values_j.items():
                for before, after in zip(rows, scaled.values_j[edge], strict=True):
                    for value, measurement in zip(before, after, strict=True):
                        self.assertAlmostEqual(measurement, 1000*value, places=24)

    def test_scan_clock_groups_retain_scan_mode_and_stored_state(self):
        spec = plan(('SDFF_X1',))['SDFF_X1']
        keys = production.expected_groups('SDFF_X1', spec)
        self.assertEqual({when for pin, _, when in keys if pin == 'CLK'},
                         {'!SE & !Q', '!SE & Q', 'SE & !Q', 'SE & Q'})
        self.assertEqual({when for pin, related, when in keys if (pin, related) == ('Q', 'CLK')},
                         {'!SE', 'SE'})


class ProductionConsumer(unittest.TestCase):
    def test_mux_paths_reach_scan_capture_with_closed_activity_windows(self):
        modes = {'select': ('sel', 0), 'data_a': ('a', 0), 'data_b': ('b', 0), 'select_ab01': ('sel', 1)}
        self.assertEqual(set(fixture.MODES), set(modes))
        for mode, (active_pin, initial_q) in modes.items():
            with self.subTest(mode=mode):
                inputs = fixture.stimulus(mode)
                self.assertEqual({pin for pin, points in inputs.items() if len(points) > 1},
                                 {active_pin, 'ck'})
                traces = fixture.expected_logic(inputs)
                self.assertEqual(traces['q'][0], (0, initial_q))
                self.assertEqual(Counter(bit for _, bit in traces['q'][1:]), {1: 2, 0: 2})
                for net in fixture.OUTPUTS.values():
                    self.assertEqual(len(traces[net]), 5)
                    self.assertEqual(traces[net][0][1], traces[net][-1][1])
                self.assertEqual(fixture.vcd(traces).count('$var wire'), len(fixture.TRACE))
                occupants = fixture.state_times(traces, plan())
                for inst in fixture.INSTANCES:
                    self.assertEqual(sum(time for (name, _, _), time in occupants.items() if name == inst),
                                     fixture.WINDOW_PS)
                self.assertEqual({q for inst, _, q in occupants if inst == 'scan'}, {0, 1})

    def test_second_select_mode_holds_complementary_data(self):
        inputs = fixture.stimulus('select_ab01')
        self.assertEqual((inputs['a'], inputs['b']), ([(0, 0)], [(0, 1)]))

    def test_unexpected_exception_replaces_stale_passing_result(self):
        with TemporaryDirectory() as directory:
            result = Path(directory)/'result.json'
            result.write_text('{"status": "pass"}')

            def fail(*_):
                self.assertFalse(result.exists())
                raise RuntimeError('Unexpected failure during verification')

            stderr = StringIO()
            with (patch('sys.argv', ['production.py', '--out', directory]),
                  patch.object(production, 'verify', side_effect=fail),
                  redirect_stdout(StringIO()), redirect_stderr(stderr)):
                self.assertEqual(production.main(), 1)
            self.assertEqual(json.loads(result.read_text())['status'], 'fail')
            self.assertEqual(stderr.getvalue().strip(), 'Unexpected failure during verification')

    def test_dc_receiver_bias_is_measured_outside_the_driving_cell(self):
        traces = {net: [(0, 1)] for net in fixture.NETS}
        transitions = {net: {'rises': 0} for net in fixture.NETS}
        supplies = [-4e-9 if inst == 'inv1' else -1e-9 for inst in fixture.INSTANCES]
        receivers = [2e-9 if net == 'scan_data' else 0. for net in fixture.LINKS]
        wave = [(time*1e-12, *([1.]*len(fixture.NETS)), *supplies, *receivers)
                for time in (0, 19900, 20000, 20100, 40000, 40100)]
        gross, bias = fixture.metered_supply(wave, 1., 0, traces)
        meter = dict(gross_supply_w=gross, receiver_bias_w=bias, transitions=transitions)
        leakage = {inst: 2e-9 if inst == 'inv1' else 1e-9 for inst in fixture.INSTANCES}
        terms = fixture.power_breakdown(meter, 1., leakage)
        self.assertAlmostEqual(gross['inv1'], 4e-9, places=20)
        self.assertAlmostEqual(bias['inv1'], 2e-9, places=20)
        self.assertAlmostEqual(terms['inv1']['leakage'], 2e-9, places=20)
        self.assertAlmostEqual(terms['inv1']['internal'], 0., places=20)

    def test_quarter_rate_note_uses_measured_deltas_at_every_corner(self):
        rows = [dict(corner=corner, mode='quarter_rate', timing_view='max',
                     leakage_independence={'ff1': {'relative_error': delta}})
                for corner, delta in zip(CORNERS, (.0135, -.028, .0067), strict=True)]
        note = quarter_rate_leakage_note(rows)
        for text in ('+1.35% at TT', '-2.80% at SS', '+0.67% at FF',
                     '1 nW or 10%, whichever is larger'):
            self.assertIn(text, note)
