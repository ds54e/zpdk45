# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Named plates, measurement completeness and the converter's published budgets."""
from copy import deepcopy
import math
from unittest import TestCase

from checks.common import ROOT
from checks.mixed import converter
from checks.mixed.layout_check import require_layout
from checks.mixed.layout_controls import (WRONG_SUPPLY_PAD_COUNTS, exchanged_pad_routes,
                                          replaced_ground_pad, supply_pad_count_evidence)
from examples.mixed.converter.measure_currents import record_text
from examples.mixed.converter.supply_budget import (RECORD, current_bounds, read_record, readme_table, recorded_drops,
                                        supply_drops, supply_lines)
from checks.mixed.wire_loads import independent_branches
from examples.mixed.converter.layout import SLOTS, description
from generators.io.frame import Frame
from generators.klayout.netlist_ref import subcircuits
from generators.top.description import pad_ports


class ConverterPorts(TestCase):
    def test_external_names_and_exchanged_pad_ends(self):
        design = converter.connections()
        spec = description(design)
        ports = pad_ports(spec['pads'])
        for pin, pad in design['pins'].items():
            name = ports[pad['instance']+'.'+pad['plate']]
            self.assertEqual(name, pin.upper() if pad['plate'] in ('VDD', 'VSS') else pin)
        schematic, _ = subcircuits(RECORD.with_name('schematic.cdl').read_text())
        self.assertCountEqual(schematic['converter'][1], ports.values())
        changed = exchanged_pad_routes(spec)
        self.assertEqual(spec['pads'], changed['pads'])
        for original, swapped in zip(spec['nets'], changed['nets'], strict=True):
            if original['name'] not in ('vin', 'vramp'):
                self.assertEqual(original, swapped)
                continue
            start, end = swapped['pins']
            self.assertEqual(ports[start], swapped['name'])
            self.assertNotEqual(start, original['pins'][0])
            self.assertEqual(end, original['pins'][1])
            self.assertEqual(swapped['paths'][0]['points'][-2:], original['paths'][0]['points'][-2:])

    def test_readme_slot_order(self):
        readme = RECORD.with_name('README.md').read_text()
        table = readme.split('| Pins in slot order |\n')[1].split('\n\n')[0].splitlines()[1:]
        rows = {}
        for line in table:
            side, direction, sequence = (value.strip() for value in line.strip('|').split('|'))
            rows[side.lower()] = (direction, tuple(None if pin == 'filler' else pin for pin in sequence.split(', ')))
        directions = dict(west='Bottom to top', north='Left to right', south='Right to left', east='Top to bottom')
        self.assertEqual(rows, {side: (directions[side], pins) for side, pins in SLOTS.items()})

    def test_wrong_supply_pad_fault_needs_count_diagnostics(self):
        spec = description(converter.connections())
        faulty = replaced_ground_pad(spec)
        ground, = (p for p in spec['pads'] if p['cell'] == 'IO_VSS')
        original = deepcopy(faulty)
        replacement, = (p for p in original['pads'] if p['instance'] == ground['instance'])
        self.assertEqual(replacement['cell'], 'IO_VDD')
        replacement['cell'] = 'IO_VSS'
        self.assertEqual(original, spec)

        log = ('LVS: match (connectivity and drawn device parameters)\n'
               'Supply pad count mismatch for IO_VDD: reference 1, placement 2\n'
               'Supply pad count mismatch for IO_VSS: reference 1, placement 0\n')
        self.assertEqual(supply_pad_count_evidence(spec, faulty, log), WRONG_SUPPLY_PAD_COUNTS)
        with self.assertRaisesRegex(AssertionError, 'Expected both supply pad count diagnostics'):
            supply_pad_count_evidence(spec, faulty, log.splitlines()[1])
        with self.assertRaisesRegex(AssertionError, 'Unexpected supply pad lists'):
            supply_pad_count_evidence(spec, spec, log)

    def test_orphan_net_has_no_destination(self):
        design = converter.connections()
        del design['blocks']['comparator']['nets']['VIN']
        with self.assertRaisesRegex(ValueError, 'No destination for input at pad_vin.ANA'):
            description(design)

    def test_independent_launches_rejoin_away_from_contact(self):
        common = (20000, 20000)
        paths = [[common, (20000, 40000), (40000, 40000)], [common, (40000, 20000), (40000, 50000)]]
        net = dict(name='VDD', width_multiple=4, via_cuts=4,
                   paths=[{'from': 'pad.VDD', 'points': points} for points in paths])
        layers = ['metal1', 'metal1']
        routes = [(points, layers, layers) for points in paths]
        with self.assertRaisesRegex(AssertionError, 'branches touch on metal1 away from the pad contact'):
            independent_branches(net, routes, Frame().inputs, (60000, 60000))


class ConverterBudget(TestCase):
    def test_record_supplies_table_and_limits(self):
        record = read_record()
        self.assertEqual(record_text(record), RECORD.read_text())
        rows = recorded_drops()
        for pin, measured in rows.items():
            block, rail = pin.split('.')
            for stat in ('average', 'peak'):
                key = stat+'_ua'
                maxima = {b: math.ceil(max(r['currents'][b+'.'+rail][key] for r in record['runs']))
                          for b in converter.connections()['blocks']}
                path = record['top_paths'][pin]
                expected = maxima[block] * (path['wire_ohm'] + path['via_ohm']) / 1000
                self.assertEqual(measured[key], maxima[block])
                self.assertAlmostEqual(measured[stat+'_mv'], expected)
                pad = record['pad_paths'][rail]
                self.assertAlmostEqual(measured['plate_'+stat+'_mv'],
                                       expected + sum(maxima.values()) * max(pad['landing_ohm'].values()) / 1000)
                self.assertGreater(pad['landing_ohm'][block], pad['core_ohm'])
        table = RECORD.with_name('README.md').read_text().split('<!-- supply table -->\n')[1]
        self.assertEqual(table.split('\n<!-- end supply table -->')[0], readme_table(rows))
        self.assertIn('\n'.join(supply_lines(rows)), (ROOT/'docs/limits.md').read_text())

    def test_changed_peak_reaches_both_publications(self):
        record = read_record()
        bounds = current_bounds(record)
        pin = 'controller.VSS'
        average, peak = bounds[pin]
        bounds[pin] = average, peak + 20
        rows = supply_drops(bounds, record['top_paths'], record['pad_paths'])
        updated = f"{rows[pin]['peak_mv']:.3f}"
        self.assertIn(updated, readme_table(rows))
        self.assertIn(updated, ' '.join(supply_lines(rows)))
        self.assertNotIn(updated, readme_table(recorded_drops()))

    def test_incomplete_sweep_and_missing_probe(self):
        record = read_record()
        row = record['runs'].pop()
        with self.assertRaisesRegex(AssertionError, 'Incomplete current sweep'):
            current_bounds(record)
        del row['currents']['controller.VSS']
        record['runs'].append(row)
        with self.assertRaisesRegex(AssertionError, 'Missing supply probe'):
            current_bounds(record)

    def test_plate_budget_includes_restricted_landing_and_both_block_currents(self):
        record = read_record()
        bounds = current_bounds(record)
        pads = record['pad_paths']
        pads['VDD']['landing_ohm']['controller'] = 5
        with self.assertRaisesRegex(AssertionError, 'comparator.VDD plate-to-block peak drop'):
            supply_drops(bounds, record['top_paths'], pads)


class ConverterEvidence(TestCase):
    def test_missing_step_or_measurement(self):
        usage = dict(wall_seconds=1, peak_rss_kib=1024)
        devices = {'nfet_core': 1}
        match = dict(**usage, devices=devices, verdict='match')
        controls = {'open-vdd': {'vdd_terminal_counts': [8, 581]},
                    'rotated-controller': {'physical_and_reference_terminals': {'core_clk': [2, 4]}},
                    'exchanged-inputs': {'reference_to_physical': {'vin': 'vramp'}, 'generated_lvs': match},
                    'exchanged-pad-routes': {'crossed_ports': {'vin': 'vramp'}, 'generated_lvs': match},
                    'wrong-supply-pad': {'pad_counts': WRONG_SUPPLY_PAD_COUNTS, 'verdict': 'match'}}
        result = dict(resources=dict(drc=dict(**usage, violations_by_rule={}, density_by_rule={'density': 1}),
                                     generated_lvs=match, assembly_and_reference_lvs=match),
                      drc_violations=0, density_warnings=1, controls=controls, checked_pins=['vin'],
                      pad_plan=[{'port': 'vin'}],
                      devices=devices, layout_devices=1, pad_slots=1, layout_controls=len(controls),
                      analog=dict(vin={}, vramp={}), supplies=recorded_drops(),
                      output_wires=read_record()['output_wires'])
        require_layout(result, ['vin'])
        missing = [('resources', k) for k in result['resources']] + [('controls', k) for k in controls]
        missing += [('resources', 'drc', 'wall_seconds'), ('resources', 'drc', 'density_by_rule'), ('resources', 'generated_lvs', 'devices'),
                    ('controls', 'exchanged-pad-routes', 'crossed_ports'), ('drc_violations',),
                    ('controls', 'wrong-supply-pad', 'pad_counts'), ('pad_plan',), ('output_wires',)]
        for path in missing:
            partial = deepcopy(result)
            parent = partial
            for key in path[:-1]:
                parent = parent[key]
            del parent[path[-1]]
            with self.subTest(path=path), self.assertRaises(AssertionError):
                require_layout(partial, ['vin'])
        for field, bad in [('density_warnings', 0), ('drc_violations', 1), ('checked_pins', [])]:
            with self.subTest(field=field), self.assertRaises(AssertionError):
                require_layout(dict(result, **{field: bad}), ['vin'])
