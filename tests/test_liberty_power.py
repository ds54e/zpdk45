# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python checks for power inventory, measured units and report inputs."""
from collections import Counter
from dataclasses import asdict, replace
from itertools import product
import unittest

from checks.digital.power import fixture
from generators.digital.power import bench, record
from generators.digital.power.inventory import CORNERS, GRID, classification, events, plan, states
from generators.digital.power.liberty import tables

BASE = ('library (test) {\n' '  time_unit : "1ns";\n  voltage_unit : "1V";\n'
    '  capacitive_load_unit (1, pf);\n  leakage_power_unit : "1nW";\n' '  cell (BUF_X1) {\n'
    '    pin (A) {\n' '      direction : input;\n      capacitance : 0.0003;\n'
    '    }\n    pin (Y) {\n' '      direction : output;\n' '    }\n' '  }\n' '}\n')

class PowerInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = plan()

    def test_each_reachable_input_and_storage_state_has_one_event_per_pin(self):
        self.assertEqual(Counter(classification(name, spec) for name, spec in self.specs.items()),
                         {'active': 47, 'physical_only': 4, 'static_tie': 2})
        total = 0
        for name, spec in self.specs.items():
            with self.subTest(name=name):
                status = classification(name, spec)
                reachable = {(tuple(v.items()), q) for v, q in states(name, spec)}
                actual = tuple(events(name, spec))
                total += len(actual)
                self.assertEqual(len(actual), len(reachable)*len(spec['inputs']))
                self.assertEqual({(e.before, e.q0, e.pin) for e in actual},
                                 {(v,q,p) for (v,q),p in product(reachable, spec['inputs'])})
                self.assertTrue(all((tuple(e.after().items()), e.q1) in reachable for e in actual))
                self.assertEqual({(e.pin, e.edge) for e in actual}, set(product(spec['inputs'], ('rise', 'fall'))))
                if status != 'active':
                    self.assertFalse(actual)
                    self.assertEqual(len(reachable), int(status == 'static_tie'))
        self.assertEqual(total, 1440)
        production = sum(len(list(record.measurements(name,spec,True))) + len(list(states(name,spec)))
                         for name,spec in self.specs.items())
        self.assertEqual(production*len(CORNERS), 80640)

    def test_storage_roles_and_modes(self):
        for name, expected in {'DFF_X1': {'clock_input','clock_output','data_input'},
            'DFFR_X1': {'clock_input','clock_output','data_input','reset_assertion_output',
                'reset_assertion_input','reset_release_input'}, 'DLH_X1': {'data_input','data_output',
                'gate_input','gate_output'}, 'SDFF_X1': {'clock_input','clock_output','data_input'}}.items():
            found = tuple(events(name, self.specs[name]))
            self.assertEqual({e.kind for e in found}, expected)
            for e in found:
                launch = bench.stages(self.specs[name], dict(e.before), e.q0)
                self.assertEqual(launch[-1][1], dict(e.before))
            if name == 'SDFF_X1':
                self.assertEqual({(dict(e.before)['SE'], e.q1) for e in found
                                  if e.kind == 'clock_output'}, set(product((0,1),repeat=2)))

    def test_mux_selects_a_low_and_b_high_without_source_collisions(self):
        name = 'MUX2_X1'
        spec = self.specs[name]
        mux_events = tuple(events(name, spec))
        self.assertEqual(len(mux_events), 24)
        for event in mux_events:
            with self.subTest(event=event):
                before, after = dict(event.before), event.after()
                self.assertEqual(event.q0, before['B' if before['S'] else 'A'])
                self.assertEqual(event.q1, after['B' if after['S'] else 'A'])
                dynamic = bench.deck(name, spec, 'tt', event, 2, .25)
                for deck in (dynamic, bench.static_deck(name, spec, 'tt', before, event.q0)):
                    sources = [line.split()[:2] for line in deck.splitlines() if line.startswith('V')]
                    self.assertEqual({node for _, node in sources}, {'A', 'B', 'S', 'VDD', 'VSS'})
                    self.assertEqual(len({source.lower() for source, _ in sources}), len(sources))
                if event.pin == 'S':
                    self.assertIn('VIN_S S 0 PWL(', dynamic)

    def test_signed_accounting_and_charge_cycle(self):
        spec = self.specs['BUF_X1']
        energies = []
        for event in events('BUF_X1', spec):
            raw = dict(gross=-1e-15, idle0=2e-9, idle1=1e-9, q_start=event.q0,
                       q_before=event.q0, q_after=event.q1, q_end=event.q1, in_before=int(event.edge=='fall'),
                       in_after=int(event.edge=='rise'), output_min=0., output_max=1.)
            row = bench.account(raw, 1., event, 20, 4)
            self.assertLess(row['internal_j'], 0)
            self.assertAlmostEqual(row['leakage_j']*1e15, .0045)
            energies.append(row['external_j'])
            raw['q_after'] = 1-event.q1
            self.assertRaisesRegex(ValueError, 'endpoint', bench.account, raw, 1., event, 20, 4)
        self.assertAlmostEqual(sum(energies)*1e15, 4.)

    def test_static_leakage_and_extended_window_keep_signed_energy(self):
        event = next(e for e in events('BUF_X1', self.specs['BUF_X1']) if e.edge == 'fall')
        extra, idle0, idle1 = 12000, 2e-9, 55e-9
        expected = 1e-12 * ((bench.CENTER_PS - bench.START_PS) * idle0
                            + (bench.END_PS + extra - bench.CENTER_PS) * idle1)
        raw = dict(gross=expected - 1e-18, idle0=4e-9, idle1=431e-9, q_start=1., q_before=1.,
                   q_after=0., q_end=0., in_before=1., in_after=0., output_min=0., output_max=1.)
        args = (raw, 1., event, 2., 4.)
        legacy = bench.account(*args)
        self.assertAlmostEqual(legacy['leakage_j'] * 1e15, 1.5105)
        self.assertEqual(legacy['observations'], raw)
        options = dict(extra_ps=extra, idle0_w=idle0, idle1_w=idle1, max_idle_excess_w=11e-9)
        with self.assertRaisesRegex(ValueError, 'After-edge supply draw did not settle to static leakage'):
            bench.account(*args, **options)
        raw['idle1'] = 55.1e-9
        row = bench.account(*args, **options)
        self.assertEqual(row['leakage_j'], expected)
        self.assertEqual(row['external_j'], 0.)
        self.assertAlmostEqual(row['internal_j'] * 1e18, -1.)
        for invalid in (-1e-9, float('inf'), float('nan')):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'Static leakage'):
                bench.account(*args, idle0_w=invalid)


class PowerTables(unittest.TestCase):
    def test_mux_power_tables_follow_output_direction(self):
        name = 'MUX2_X1'
        spec = plan((name,))[name]
        rows = [dict(event=asdict(event), slew_ps=2, load_ff=.25 if event.switching else 4,
                     internal_j=1e-15 if event.edge == 'rise' else 2e-15) for event in events(name, spec)]
        groups, leakage = tables.payload(dict(header={'mode': 'production'}, events=rows, leakage=[]), spec)
        output = {(g.related, g.when): g.values_j for g in groups if g.owner == 'Y'}
        forward = {'rise': ((1e-15,),), 'fall': ((2e-15,),)}
        reverse = {'rise': ((2e-15,),), 'fall': ((1e-15,),)}
        self.assertEqual(output, {('A', '!B & !S'): forward, ('A', 'B & !S'): forward, ('B', '!A & S'): forward,
                                  ('B', 'A & S'): forward, ('S', '!A & B'): forward, ('S', 'A & !B'): reverse})
        blocked = {(g.owner, g.when) for g in groups if not g.related}
        self.assertEqual(blocked, {('A', '!B & S'), ('A', 'B & S'), ('B', '!A & !S'),
                                   ('B', 'A & !S'), ('S', '!A & !B'), ('S', 'A & B')})
        side_pins = ''.join(f'    pin ({pin}) {{\n      direction : input;\n    }}\n' for pin in ('B', 'S'))
        base = BASE.replace('BUF_X1', name).replace('    pin (Y)', side_pins+'    pin (Y)')
        expected = {name: (groups, leakage)}
        tables.verify(tables.overlay(base, expected), expected)
        swapped = tuple(replace(g, values_j=forward) if (g.related, g.when) == ('S', 'A & !B') else g for g in groups)
        with self.assertRaisesRegex(ValueError, 'lookup mismatch'):
            tables.verify(tables.overlay(base, {name: (swapped, leakage)}), expected)

    def test_production_groups_cover_all_active_masters_without_collisions(self):
        counts = Counter()
        for name, spec in plan().items():
            if classification(name, spec) != 'active':
                continue
            with self.subTest(name=name):
                rows = [dict(event=asdict(evt), slew_ps=slew, load_ff=load, internal_j=1e-15)
                        for evt, slew, load in record.measurements(name, spec, True)]
                groups, _ = tables.payload(dict(header={'mode': 'production'}, events=rows, leakage=[]), spec)
                self.assertEqual({(g.owner, g.related) for g in groups},
                    {(spec['output'], evt.pin) if evt.switching else (evt.pin, '') for evt in events(name, spec)})
                self.assertEqual(len({(g.owner, g.related, g.when) for g in groups}), len(groups))
                for group in groups:
                    self.assertEqual(group.slews_ps, GRID.slews_ps)
                    self.assertEqual(group.loads_ff, GRID.loads_ff if group.related else ())
                counts['active'] += 1
        self.assertEqual(counts['active'], 47)

    def test_leakage_conditions_partition_all_active_pin_spaces(self):
        active = 0
        for name, spec in plan().items():
            if classification(name, spec) != 'active':
                continue
            active += 1
            with self.subTest(name=name):
                sequential = 'sequential' in spec
                measured = {(tuple(before.items()), q if sequential else None): i * 1e-9
                            for i, (before, q) in enumerate(states(name, spec), 1)}
                rows = [dict(state=list(before), q=q, leakage_w=value) for (before, q), value in measured.items()]
                _, leakage = tables.payload(dict(events=[], leakage=rows), spec)
                groups = [(tuple((term.lstrip('!'), int(not term.startswith('!')))
                                 for term in when.split(' & ') if term), value) for when, value in leakage]
                self.assertEqual(sum(2. ** -len(terms) for terms, _ in groups), 1.)
                pins = list(spec['inputs'])
                if sequential:
                    pins.append(spec['output'])
                for bits in product((0, 1), repeat=len(pins)):
                    assignment = dict(zip(pins, bits, strict=True))
                    before = tuple((pin, assignment[pin]) for pin in spec['inputs'])
                    matches = [value for terms, value in groups if all(assignment[pin] == bit for pin, bit in terms)]
                    q = assignment.get(spec['output'])
                    if name == 'DLH_X1' and assignment['G']:
                        q = assignment['D']
                    elif name in ('DFFR_X1', 'DFFR_X2') and not assignment['RN']:
                        q = 0
                    self.assertEqual(matches, [measured[before, q]], assignment)
        self.assertEqual(active, 47)

    def test_sequential_groups_pair_capture_directions_and_keep_modes(self):
        reset = {'CLK': {'RN'}, 'RN': {'!D & !CLK', '!D & CLK', 'D & !CLK', 'D & CLK'}}
        for name, conditions in {'DFF_X1': {'CLK': {''}}, 'DFFR_X1': reset, 'DFFR_X2': reset,
                                 'DLH_X1': {'G': {''}, 'D': {'G'}}, 'SDFF_X1': {'CLK': {'!SE', 'SE'}}}.items():
            with self.subTest(name=name):
                spec = plan((name,))[name]
                rows = [dict(event=asdict(evt),
                             slew_ps=20, load_ff=4, internal_j=(3. if evt.table_edge == 'rise' else 7.)+evt.q0
                             + 2*(evt.kind == 'gate_output')) for evt in events(name, spec)]
                groups, _ = tables.payload(dict(header={'mode': 'production'}, events=rows, leakage=[]), spec,
                                           selected=(5, 5))
                outputs = {(g.related, g.when): g.values_j for g in groups if g.owner == 'Q'}
                self.assertEqual(set(outputs), {(pin, when) for pin, conds in conditions.items() for when in conds})
                for (pin, when), values in outputs.items():
                    with self.subTest(pin=pin, when=when):
                        rise, fall = {'CLK': (0., 4.), 'RN': (0., 8.), 'G': (2., 6.), 'D': (3., 8.)}[pin]
                        self.assertEqual(values, {'rise': ((rise,),), 'fall': ((fall,),)})
                control = {g.when: g.values_j for g in groups if g.owner in ('CLK', 'G')}
                reset_conditions = {'!RN', 'RN & !Q', 'RN & Q'}
                self.assertEqual(set(control),
                    {'DFF_X1': {'!Q', 'Q'}, 'DFFR_X1': reset_conditions, 'DFFR_X2': reset_conditions,
                        'SDFF_X1': {'!SE & !Q', '!SE & Q', 'SE & !Q', 'SE & Q'}, 'DLH_X1': {'!Q', 'Q'}}[name])
                for when, values in control.items():
                    q = int(when.split(' & ')[-1] == 'Q')
                    self.assertEqual(values, {'rise': ((3.+q,),), 'fall': ((7.+q,),)})

    def test_clock_fall_excess_moves_to_active_high_phase_data_edge(self):
        def edges(rise, fall):
            return {'rise': ((rise,),), 'fall': ((fall,),)}
        for name in ('DFF_X1', 'DFFR_X1', 'SDFF_X1'):
            with self.subTest(name=name):
                spec = plan((name,))[name]
                rows = []
                for evt in events(name, spec):
                    energy = (3. if evt.table_edge == 'rise' else 7.)+evt.q0
                    before = dict(evt.before)
                    selected = 'SI' if before.get('SE') else 'D'
                    if evt.kind == 'clock_input' and evt.edge == 'fall' and before[selected] != evt.q0:
                        energy += 2+evt.q0
                    rows.append(dict(event=asdict(evt), slew_ps=20, load_ff=4, internal_j=energy))
                groups, _ = tables.payload(dict(header={'mode': 'production'}, events=rows, leakage=[]), spec,
                                           selected=(5, 5))
                data = {(g.owner, g.when): g.values_j for g in groups if g.owner in ('D', 'SI')}
                if name == 'DFF_X1':
                    self.assertEqual(data, {('D', '!CLK'): edges(3.5, 7.5), ('D', 'CLK'): edges(5.5, 10.5)})
                elif name == 'DFFR_X1':
                    self.assertEqual(data[('D', 'CLK & RN')], edges(5.5, 10.5))
                    self.assertEqual(data[('D', 'CLK & !RN')], edges(3., 7.))
                else:
                    for pin, inactive, mode in (('D', 'SI', '!SE'), ('SI', 'D', 'SE')):
                        for side in ('!' + inactive, inactive):
                            self.assertEqual(data[pin, f'{side} & {mode} & CLK'], edges(5.5, 10.5))
                            other_mode = 'SE' if mode == '!SE' else '!SE'
                            self.assertEqual(data[pin, f'{side} & {other_mode} & CLK'], edges(3.5, 7.5))
                for group in groups:
                    if group.owner == 'CLK':
                        self.assertEqual(group.values_j, edges(4., 8.) if group.when.split(' & ')[-1] == 'Q'
                                         else edges(3., 7.))

    def test_overlay_round_trip_and_corruptions(self):
        rows = ((1e-15, 2e-15, 3e-15), (7e-15, 11e-15, 13e-15))
        group = tables.Table('Y', 'A', '', (2, 20), (.25, 4, 16),
                             {'rise': rows, 'fall': ((-1e-15, 0., 8e-15), (2e-15, 3e-15, 5e-15))})
        expected = {'BUF_X1': ((group,), (('!A', 1e-9), ('A', 2e-9)))}
        result = tables.overlay(BASE, expected)
        self.assertIn('capacitance : 0.0003;', result)
        self.assertIn('values ("0.001, 0.002, 0.003"', result)
        self.assertIn('values ("-0.001, 0, 0.008"', result)
        tables.verify(result, expected)
        self.assertRaisesRegex(ValueError, 'units', lambda: tables.verify(result.replace('1nW', '1uW'), expected))
        with self.assertRaisesRegex(ValueError, 'Wrong power template axis variables'):
            tables.verify(result.replace('total_output_net_capacitance', 'input_transition_time'), expected)
        swapped = replace(group, values_j={edge:group.values_j[other]
                                          for edge,other in (('rise','fall'),('fall','rise'))})
        with self.assertRaisesRegex(ValueError, 'lookup mismatch'):
            tables.verify(tables.overlay(BASE, {'BUF_X1': ((swapped,), expected['BUF_X1'][1])}), expected)
        with self.assertRaisesRegex(ValueError, 'Nonfinite'):
            tables.verify(result.replace('0.008', '1e999'), expected)
        self.assertEqual(len(GRID.slews_ps), 7)

    def test_group_order_is_irrelevant_and_duplicate_groups_are_rejected(self):
        def table(related, when, scale):
            rows = ((scale*1e-15, 2e-15, 3e-15), (7e-15, 11e-15, 13e-15))
            return tables.Table('Y', related, when, (2, 20), (.25, 4, 16), {'rise': rows, 'fall': rows})
        a, b = table('A', '', 1), table('A', '!B', 2)
        leak = (('!A', 1e-9), ('A', 2e-9))
        forward = {'BUF_X1': ((a, b), leak)}
        backward = {'BUF_X1': ((b, a), leak[::-1])}
        self.assertEqual(tables.canonical(forward), tables.canonical(backward))
        for cells in (forward, backward):
            text = tables.overlay(BASE, cells, selected=(5, 5))
            tables.verify(text, forward, selected=(5, 5))
            tables.verify(text, backward, selected=(5, 5))
        # Only the order is ignored; changed values or conditions still fail.
        text = tables.overlay(BASE, backward, selected=(5, 5))
        for changed in ({'BUF_X1': ((a, b), (('!A', 1e-9), ('A', 3e-9)))},
                        {'BUF_X1': ((a, replace(b, when='B')), leak)}):
            with self.assertRaises(ValueError):
                tables.verify(text, changed, selected=(5, 5))
        # Same owner, same related and condition, or the same leakage condition: reject.
        with self.assertRaisesRegex(ValueError, 'Duplicate internal-power group'):
            tables.read(tables.overlay(BASE, {'BUF_X1': ((a, a), leak)}, selected=(5, 5)),
                        ('BUF_X1',), selected=(5, 5))
        with self.assertRaisesRegex(ValueError, 'Duplicate state leakage group'):
            tables.read(tables.overlay(BASE, {'BUF_X1': ((a, b), leak+leak[:1])}, selected=(5, 5)),
                        ('BUF_X1',), selected=(5, 5))
        with self.assertRaisesRegex(ValueError, 'duplicate expected'):
            tables.verify(tables.overlay(BASE, forward, selected=(5, 5)),
                          {'BUF_X1': ((a, a), leak)}, selected=(5, 5))

class FixtureActivity(unittest.TestCase):
    def test_vcd_scope_window_clock_and_pin_inventory(self):
        for mode in fixture.MODES:
            with self.subTest(mode=mode):
                values = fixture.count_vcd(fixture.vcd(mode), mode)
                self.assertEqual(set(values), set(fixture.TRACE))
                clocks = 8 if mode == 'quarter_rate' else 4
                self.assertEqual(values['ck'], fixture.Activity(0, 0, 0.) if mode == 'idle'
                                 else fixture.Activity(clocks, clocks, .5))
                self.assertEqual(values['gate1/Y'].rises, 4 if mode == 'data_toggling' else 0)
                for pin in ('d', 'q', 'ff1/D', 'ff1/Q'):
                    edges = {'q_toggling': 2, 'quarter_rate': 1}.get(mode, 0)
                    self.assertEqual(values[pin], fixture.Activity(edges, edges, .5 if edges else 0.))
        for wave, scope, error in ((fixture.vcd('clock_only', drop='ck'), fixture.SCOPE, 'coverage'),
                                   (fixture.vcd('clock_only'), 'tb/elsewhere', 'hierarchy'),
                                   (fixture.vcd('clock_only', shift_end=50), fixture.SCOPE, 'window')):
            self.assertRaisesRegex(ValueError, error, fixture.count_vcd, wave, 'clock_only', scope)

    def test_quarter_rate_captures_every_fourth_rise_and_changes_data_while_low(self):
        changes = fixture.timeline('quarter_rate')
        rises = [time for time, bit in changes['ck'][1:] if bit]
        self.assertEqual([time for time, _ in changes['q'][1:]], [rises[3]+40, rises[7]+40])
        flows = fixture.event_occurrences(changes, plan(('DFF_X1',))['DFF_X1'], fixture.INSTANCES['ff1'][1])
        for (pin, before, q0, _, edge), count in flows.items():
            self.assertGreater(count, 0)
            if pin == 'D':
                self.assertEqual(dict(before)['CLK'], 0)
            elif edge == 'fall':
                self.assertEqual(dict(before)['D'], q0)
