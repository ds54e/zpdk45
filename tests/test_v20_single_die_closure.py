# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test the single-die handoff contracts and the explicit native closure proof."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from generators.top.description import ROTATIONS
from tools import v20_single_die_closure as closure


def load_tests(loader, tests, pattern):
    # The native proof is opt-in by class name, including for a module-level invocation.
    return loader.loadTestsFromTestCase(ClosureTests)


class ClosureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        root = patch.object(closure, 'ROOT', self.root)
        root.start()
        self.addCleanup(root.stop)
        self.pdk = self.root/'build/pdk'
        self.pdk.mkdir(parents=True)
        (self.pdk/'kit').write_bytes(b'test kit')
        (self.root/'env').mkdir()
        (self.root/'env/tools.lock.json').write_bytes(b'{}\n')
        self.inputs = closure.input_digests(self.pdk)
        self.handoff = self.root/'handoff'
        for stage in ('floorplan', 'die_lvs', 'power_ir', 'ldo_coupled'):
            (self.handoff/stage).mkdir(parents=True)

        # These small synthetic receipts exercise sealing and verification in isolation.
        for name in ('floorplan/floorplan.gds', 'die_lvs/top.gds', 'die_lvs/top.cdl'):
            (self.handoff/name).write_bytes(name.encode('ascii'))
        (self.handoff/'die_lvs/reference.cdl').write_bytes(b'.SUBCKT top VDDC VSSC\nR1 VDDC VSSC 1000\n.ENDS top\n')

        floor_controls = dict(macro_halo_overlap='sram and controller: placement halo overlap',
                              power_domain_short='Power domain short: VDDIO and VDD_ANALOG',
                              insufficient_decoupling='LDO decoupling requires Cout >= 200 pF',
                              metal6_spacing={'METAL6.2': 1},
                              open_address_via=['sram_address_0', 'controller.SRAM_A[0]', 'sram.A[0]'])
        self.write_json('floorplan/result.json', dict(counts=dict(non_density_drc_violations=0, matched_bus_pairs=12,
                                                            bus_pairs=12, controls_detected=5),
                                                drc=dict(non_density={}, density={'PRJ.DENSITY.1': 2}),
                                                controls=floor_controls,
                                                connectivity=dict(expected_pairs=12, matched_pairs=12, opens=[],
                                                                  shorts=[], missing_pins=[], unclaimed_components=0),
                                                gds_sha256=closure.sha256_file(self.handoff/'floorplan/floorplan.gds')))
        digests = {name: closure.sha256_file(self.handoff/'die_lvs'/name) for name in ('top.gds', 'top.cdl')}
        dimensions = [1200, 600]
        instances = dict(ldo=dict(cell='LDO', orientation=ROTATIONS[0], origin=[0, 0], bounds=[0, 0, 100, 100]))
        routes = {'VDDC': [['metal3', [10, 10, 20, 200]]]}
        self.write_json('die_lvs/placement.json', dict(sha256=digests, die_um=dimensions,
                                                   instances=instances, routes=routes, controller_wait4=dict(exit=0)))
        digests.update(reference_cdl=closure.sha256_file(self.handoff/'die_lvs/reference.cdl'),
                       placement_json=closure.sha256_file(self.handoff/'die_lvs/placement.json'))
        classes = dict(nfet_core=1245, pfet_core=1, nfet_thkox=1, pfet_thkox=1, res_poly=1, cap_mom=1, dio_np=1,
                       dio_pn=1)
        lvs = dict(klayout=dict(verdict='match', exit=0, mask_devices=classes, schematic_devices=classes),
                   netgen=dict(verdict='match', exit=0, mask_devices=1252, schematic_devices=1252))
        mismatch = dict(klayout={**lvs['klayout'], 'verdict': 'mismatch', 'exit': 1},
                        netgen={**lvs['netgen'], 'verdict': 'mismatch'})
        pad_counts = ("Banked supply pad count mismatch {'IO_VSSC': {'plan': 2, 'reference': 2, 'layout': 3}, "
                      "'IO_VDDC': {'plan': 2, 'reference': 2, 'layout': 1}}")
        physical_controls = dict(
            boundary_spacing=dict(non_density=1, exit=1, violations={'METAL3.2': 1}),
            cut_supply_via=dict(**mismatch, vddc_terminal_counts=[6, 912], reference_vddc_terminal_count=918),
            exchanged_converter_routes=dict(self_lvs=lvs, reference_lvs=mismatch,
                                            swapped_nets={'conv_vin': 'conv_vramp', 'conv_vramp': 'conv_vin'}),
            supply_and_ldo_guards=dict(pad_counts=pad_counts, unchanged_device_lvs=lvs,
                                       external_tie='VDD_ANALOG is LDO-only', cout='Cout must be at least 200 pF'))
        self.write_json('die_lvs/result.json', dict(counts=dict(non_density_drc=0, extracted_devices=1252, controls=4),
                                                drc=dict(non_density=0, violations={}, exit=0), die_um=dimensions,
                                                controls=physical_controls,
                                                sha256=digests, self_lvs=lvs, reference_lvs=lvs,
                                                controller_wait4=dict(exit=0)))

        def resistances(value):
            return dict(R_metal_ohm=value/4, R_via_ohm=value/4, R_total_ohm=value/2, R_pad_ohm=value/2,
                        R_plate_to_load_ohm=value)

        domains, loads, trunks = {}, {}, {}
        values = dict(VDDC=3.4966, VSSC=2.75, VDDIO=2.25, VSSIO=2.5, VDD_ANALOG=.75)
        scales = {'low': .5, 'typ': .75, 'high': 1}
        pads = {pad: {corner: dict(plate_to_core_ohm=4*scale, plate_to_rail_ohm=3*scale,
                                  plate_to_landing_ohm=dict(north=5*scale, south=4.5*scale))
                      for corner, scale in scales.items()}
                for pad in ('IO_VDDC', 'IO_VSSC', 'IO_VDDIO', 'IO_VSSIO')}
        for name, rails, voltage, peak, limit in (('core', ['VDDC', 'VSSC'], 1.0, 5, 50),
                                                  ('io', ['VDDIO', 'VSSIO'], 1.8, 10, 90),
                                                  ('analog', ['VDD_ANALOG'], .75, .5, 10)):
            load = f'{name}_load'
            total = sum(values[net] for net in rails)
            for net in rails:
                loads[net] = load
                trunks[net] = dict(loads={load: {corner: resistances(values[net]*scale)
                                               for corner, scale in scales.items()}})
            corners = {corner: dict(load=load, ir_drop_mv=total*scale*peak, **resistances(total*scale))
                       for corner, scale in scales.items()}
            domains[name] = dict(rails=rails, nominal_voltage_v=voltage, peak_current_ma=peak, limit_mv=limit,
                                 worst_case_ir_drop_mv=total*peak, corners=corners)
        controls = {name: dict(status='caught', guard=guard) for name, guard in {
            'narrow_trunk': 'ir_drop', 'starved_via': 'via_count', 'missed_contact': 'pad_contact',
            'cross_domain_short': 'domain_isolation'}.items()}
        self.write_json('power_ir/result.json', dict(status='pass', corner_monotonic=True, domain_isolation=True,
                                                domains=domains, pads=pads, trunks=trunks, negative_controls=controls))
        ac = [dict(low_frequency_gain_v_v=300, low_frequency_phase_deg=-.006, unity_gain_hz=2.6e6,
                   phase_margin_deg=80, operating_point=dict(load_a=load, load_v=.756, vout_v=.75603,
                                                            headroom_v=.965))
              for load in (5e-6, 50e-6)]
        measurements = dict(ac=ac, transient=dict(maximum_excursion_v=.006948, recovery_s=[0.0, 0.0]),
                            maximum_dc_error_v=.756-.75, maximum_analog_drop_v=.00004,
                            maximum_core_drop_v=1-.96, minimum_headroom_v=.96)
        cases = [dict(corner=corner, temperature_c=temp, esr_ohm=esr, cout_f=200e-12, status='pass',
                      failed_checks=[], **measurements)
                 for corner, temp in (('tt', 27), ('ss', 125), ('ff', -40)) for esr in (.25, 1, 5)]
        self.write_json('ldo_coupled/result.json', dict(status='pass', cases=cases, ngspice='44.2',
                                                extraction=dict(rc_corner='high', netlist_sha256='1'*64),
                                                power_grid=dict(domains=domains, path_loads=loads, rc_corner='high',
                                                                corner_monotonic=True, domain_isolation=True,
                                                                resistance_ohm=values)))
        with closure.open_directory(self.handoff) as fd:
            files = closure.read_handoff(fd)
        self.summary = closure.summarize(files, {name: closure.sha256_file(self.handoff/name) for name in files})
        self.write_json(closure.SUMMARY, self.summary)
        self.refresh_manifest()

    def write_json(self, relative, document):
        (self.handoff/relative).write_bytes(closure.canonical_json(document))

    def refresh_manifest(self):
        closure.write_manifest(self.handoff, self.inputs)

    def verify(self):
        return closure.verify(self.pdk, self.handoff)

    def reject_edit(self, relative, diagnostic, fields, value):
        target = self.handoff/relative
        original = target.read_bytes()
        manifest = (self.handoff/closure.MANIFEST).read_bytes()
        document = closure.parse_json(target)
        parent = document
        for field in fields[:-1]:
            parent = parent[field]
        parent[fields[-1]] = value
        try:
            self.write_json(relative, document)
            self.refresh_manifest()
            with self.assertRaisesRegex(closure.ClosureError, diagnostic):
                self.verify()
        finally:
            target.write_bytes(original)
            (self.handoff/closure.MANIFEST).write_bytes(manifest)

    def test_exact_inventory_and_summary(self):
        expected = {'floorplan/floorplan.gds', 'floorplan/result.json', 'die_lvs/result.json', 'die_lvs/top.gds',
                    'die_lvs/top.cdl', 'die_lvs/placement.json', 'die_lvs/reference.cdl',
                    'power_ir/result.json', 'ldo_coupled/result.json', 'closure-summary.json', 'closure-manifest.json'}
        with closure.open_directory(self.handoff) as fd:
            self.assertEqual(closure.read_handoff(fd).keys(), expected)
        manifest = closure.parse_json(self.handoff/closure.MANIFEST)
        self.assertEqual(manifest['files'].keys(), expected - {'closure-manifest.json'})
        self.assertEqual(self.verify(), self.summary)
        self.assertEqual(self.summary['stages'].keys(), {'floorplan', 'die_lvs', 'power_ir', 'ldo_coupled'})
        self.assertEqual(self.summary['stages']['floorplan']['matched_bus_pairs'], 12)
        self.assertEqual(self.summary['stages']['ldo_coupled']['cases_passed'], 9)
        self.reject_edit(closure.SUMMARY, 'summary disagrees', ('status',), 'fail')

    def test_artifact_tampering_with_refreshed_manifest(self):
        for relative, diagnostic in (('floorplan/floorplan.gds', 'gds_sha256 mismatch'),
                                     ('die_lvs/top.cdl', 'top.cdl receipt mismatch'),
                                     ('die_lvs/top.gds', 'top.gds receipt mismatch'),
                                     ('die_lvs/reference.cdl', 'reference.cdl receipt mismatch')):
            with self.subTest(relative=relative):
                target = self.handoff/relative
                original = target.read_bytes()
                target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                with self.assertRaisesRegex(closure.ClosureError, 'manifest digest mismatch'):
                    self.verify()
                self.refresh_manifest()
                with self.assertRaisesRegex(closure.ClosureError, diagnostic):
                    self.verify()
                target.write_bytes(original)
                self.refresh_manifest()

    def test_cross_stage_binding_with_refreshed_manifest(self):
        report = closure.parse_json(self.handoff/'ldo_coupled/result.json')
        power = report['power_grid']
        for net, resistance in power['resistance_ohm'].items():
            with self.subTest(net=net):
                self.reject_edit('ldo_coupled/result.json', f'{net} resistance mismatch',
                                 ('power_grid', 'resistance_ohm', net), resistance + 1)
        self.reject_edit('ldo_coupled/result.json', 'resistance nets disagree', ('power_grid', 'resistance_ohm'), {})
        self.reject_edit('ldo_coupled/result.json', 'loads disagree', ('power_grid', 'path_loads', 'VDDC'), 'other_load')
        self.reject_edit('ldo_coupled/result.json', 'domains disagree', ('power_grid', 'domains', 'core', 'rails'), ['VDDC'])
        for flag in ('corner_monotonic', 'domain_isolation'):
            with self.subTest(flag=flag):
                self.reject_edit('ldo_coupled/result.json', 'did not establish', ('power_grid', flag), 1)
                self.reject_edit('power_ir/result.json', 'power_ir:', (flag,), 1)
        self.reject_edit('power_ir/result.json', 'all 4 IR controls', ('negative_controls', 'cross_domain_short',
                                                                 'status'), 'fail')

    def test_grid_receipt_requires_measured_corners_and_native_budgets(self):
        relative = 'power_ir/result.json'
        grid = closure.parse_json(self.handoff/relative)
        domain = grid['domains']['core']['corners']
        path = grid['trunks']['VDDC']['loads']['core_load']
        self.reject_edit(relative, 'low, typ and high domain corners', ('domains', 'core', 'corners'),
                         {corner: row for corner, row in domain.items() if corner != 'low'})
        self.reject_edit(relative, 'low, typ and high measured corners', ('trunks', 'VDDC', 'loads', 'core_load'),
                         {corner: row for corner, row in path.items() if corner != 'typ'})
        self.reject_edit(relative, 'non-monotonic R_plate_to_load_ohm',
                         ('trunks', 'VDDC', 'loads', 'core_load', 'low', 'R_plate_to_load_ohm'), 5)
        self.reject_edit(relative, 'exceeds 50 mV',
                         ('trunks', 'VDDC', 'loads', 'core_load', 'high', 'R_plate_to_load_ohm'), 20)
        self.reject_edit(relative, 'disagree with measured trunks', ('domains', 'core', 'limit_mv'), 500)
        self.reject_edit(relative, 'disagree with measured trunks', ('domains', 'core', 'corners', 'low', 'ir_drop_mv'),
                         .1)

    def test_grid_requires_all_pad_paths_within_native_bounds(self):
        relative = 'power_ir/result.json'
        report = closure.parse_json(self.handoff/relative)
        pad = report['pads']['IO_VDDC']
        self.reject_edit(relative, 'expected low, typ and high pad corners', ('pads', 'IO_VDDC'),
                         {corner: row for corner, row in pad.items() if corner != 'typ'})
        for path, invalid in ((('plate_to_core_ohm',), 6.0), (('plate_to_rail_ohm',), 6.0),
                              (('plate_to_landing_ohm', 'north'), 6.0),
                              (('plate_to_landing_ohm', 'south'), pad['typ']['plate_to_landing_ohm']['south'])):
            with self.subTest(path=path):
                self.reject_edit(relative, '0 < low < typ < high <= 5', ('pads', 'IO_VDDC', 'high', *path), invalid)

    def test_grid_trunk_total_matches_metal_and_via(self):
        relative = 'power_ir/result.json'
        report = closure.parse_json(self.handoff/relative)
        self.assertEqual(report['trunks']['VDDC']['loads']['core_load']['high']['R_total_ohm'], 1.7483)
        self.reject_edit(relative, r'R_total_ohm disagrees with R_metal_ohm \+ R_via_ohm',
                         ('trunks', 'VDDC', 'loads', 'core_load', 'high', 'R_metal_ohm'), 200.0)

    def test_grid_trunk_total_rejects_nanohm_mismatch(self):
        relative = 'power_ir/result.json'
        report = closure.parse_json(self.handoff/relative)
        # A lower-drop load leaves the worst-case domain measurements unchanged.
        for rail in ('VDDC', 'VSSC'):
            loads = report['trunks'][rail]['loads']
            loads['lower_drop_load'] = {
                corner: {key: value*0.75 for key, value in row.items()} for corner, row in loads['core_load'].items()
            }
        self.write_json(relative, report)
        self.refresh_manifest()
        row = report['trunks']['VDDC']['loads']['lower_drop_load']['high']
        self.reject_edit(relative, r'R_total_ohm disagrees with R_metal_ohm \+ R_via_ohm',
                         ('trunks', 'VDDC', 'loads', 'lower_drop_load', 'high', 'R_metal_ohm'),
                         row['R_metal_ohm'] + 1e-9)

    def test_truncated_failed_and_duplicate_ldo_cases(self):
        report = closure.parse_json(self.handoff/'ldo_coupled/result.json')
        cases = report['cases']
        self.reject_edit('ldo_coupled/result.json', 'expected 9 PVT/ESR cases', ('cases',), cases[:-1])
        self.reject_edit('ldo_coupled/result.json', 'a PVT/ESR case failed', ('cases', 0, 'status'), 'fail')
        self.reject_edit('ldo_coupled/result.json', 'a PVT/ESR case failed', ('cases', 0, 'failed_checks'), ['headroom'])
        self.reject_edit('ldo_coupled/result.json', 'unexpected PVT/ESR matrix', ('cases', 1), cases[0])
        one_ohm = next(i for i, case in enumerate(cases) if case['esr_ohm'] == 1)
        self.reject_edit('ldo_coupled/result.json', 'unexpected PVT/ESR matrix', ('cases', one_ohm, 'esr_ohm'), True)
        self.reject_edit('ldo_coupled/result.json', 'unexpected PVT/ESR matrix', ('cases', 0, 'cout_f'), 50e-12)
        self.reject_edit('ldo_coupled/result.json', 'invalid netlist_sha256', ('extraction', 'netlist_sha256'), 'z'*64)
        self.reject_edit('ldo_coupled/result.json', 'high RC corner', ('extraction', 'rc_corner'), 'typ')

    def test_ldo_measured_failures_with_passing_case_flags(self):
        for fields, value, diagnostic in (
                (('ac',), [], 'incomplete AC measurements'),
                (('ac', 1, 'phase_margin_deg'), 44.9, 'phase margin'),
                (('ac', 0, 'low_frequency_gain_v_v'), 1, 'AC gain'),
                (('ac', 0, 'low_frequency_phase_deg'), 100, 'feedback sign'),
                (('transient',), {}, 'missing or invalid maximum_excursion_v'),
                (('transient', 'maximum_excursion_v'), .08, 'transient excursion'),
                (('transient', 'recovery_s'), [None, 0], 'transient excursion or recovery'),
                (('maximum_dc_error_v',), .021, 'DC error'),
                (('maximum_analog_drop_v',), .011, 'analog droop'),
                (('maximum_core_drop_v',), .055, 'core droop or headroom'),
                (('minimum_headroom_v',), .89, 'core droop or headroom')):
            with self.subTest(fields=fields):
                self.reject_edit('ldo_coupled/result.json', diagnostic, ('cases', 8, *fields), value)

    def test_ldo_inside_recovery_band_requires_two_zero_delays(self):
        for delay in (0, 1):
            with self.subTest(delay=delay):
                self.reject_edit('ldo_coupled/result.json', 'recovery times must be zero',
                                 ('cases', 0, 'transient', 'recovery_s', delay), 1e-6)

    def test_physical_gates_with_refreshed_manifest(self):
        self.reject_edit('die_lvs/result.json', 'non-density DRC', ('counts', 'non_density_drc'), 1)
        self.reject_edit('die_lvs/result.json', '1252 extracted devices', ('counts', 'extracted_devices'), 1250)
        self.reject_edit('die_lvs/result.json', 'expected 4 controls', ('counts', 'controls'), 3)
        for comparison in ('self_lvs', 'reference_lvs'):
            for engine in ('klayout', 'netgen'):
                with self.subTest(comparison=comparison, engine=engine):
                    self.reject_edit('die_lvs/result.json', 'LVS mismatch', (comparison, engine, 'verdict'), 'mismatch')
        self.reject_edit('die_lvs/result.json', 'non-density DRC', ('drc', 'non_density'), 1)
        self.reject_edit('die_lvs/result.json', 'non-density DRC', ('drc',),
                         dict(non_density=1, exit=1, violations={'METAL3.2': 1}))
        self.reject_edit('die_lvs/result.json', 'detailed control', ('controls', 'cut_supply_via', 'netgen', 'verdict'),
                         'match')
        self.reject_edit('die_lvs/placement.json', 'placement.json receipt mismatch',
                         ('instances', 'ldo', 'origin', 0), 1)

    def test_verify_cli_rejects_invalid_nominal_lvs_exits_with_refreshed_manifest(self):
        relative = 'die_lvs/result.json'
        original = (self.handoff/relative).read_bytes()
        for comparison in ('self_lvs', 'reference_lvs'):
            for engine in ('klayout', 'netgen'):
                for exit_fields in ({'exit': 1}, {'exit': False}, {'exit': None}, {'exit': '0'}, {'exit': 0.0}, {}):
                    with self.subTest(comparison=comparison, engine=engine, exit_fields=exit_fields):
                        report = closure.parse_json_bytes(original, relative)
                        lvs = report[comparison][engine]
                        del lvs['exit']
                        lvs.update(exit_fields)
                        self.write_json(relative, report)
                        self.refresh_manifest()
                        with redirect_stderr(StringIO()) as errors:
                            self.assertEqual(closure.main(['verify', '--closure', str(self.handoff)]), 1)
                        self.assertIn(f'{comparison} {engine} LVS exit must be integer 0', errors.getvalue())

    def test_physical_receipt_requires_strict_drc_and_controller_exits(self):
        relative = 'die_lvs/result.json'
        self.reject_edit(relative, 'non-density DRC', ('drc', 'exit'), False)
        for invalid in (1, False):
            with self.subTest(exit=invalid):
                self.reject_edit(relative, 'receipt controller routing exit', ('controller_wait4', 'exit'), invalid)
        self.reject_edit(relative, 'receipt controller routing exit', ('controller_wait4',), {})

    def test_physical_controls_require_native_exit_statuses_and_pad_count_details(self):
        relative = 'die_lvs/result.json'
        for control, mismatch in ((('cut_supply_via',), True),
                                  (('exchanged_converter_routes', 'reference_lvs'), True),
                                  (('exchanged_converter_routes', 'self_lvs'), False),
                                  (('supply_and_ldo_guards', 'unchanged_device_lvs'), False)):
            for engine, invalid in (('klayout', int(not mismatch)), ('netgen', 2)):
                with self.subTest(control=control, engine=engine):
                    self.reject_edit(relative, f'{engine} LVS verdict or exit', ('controls', *control, engine, 'exit'),
                                     invalid)
        self.reject_edit(relative, 'pad count mismatch details', ('controls', 'supply_and_ldo_guards', 'pad_counts'),
                         'Banked supply pad count mismatch {}')

    def test_physical_placement_content_checked_even_with_matching_digests(self):
        target = self.handoff/'die_lvs/placement.json'
        original = closure.parse_json(target)
        report = closure.parse_json(self.handoff/'die_lvs/result.json')
        for field, value, diagnostic in (
                ('instances', {}, 'placement instances'),
                ('routes', {}, 'placement routes'),
                ('die_um', [1200, 0], 'placement die dimensions'),
                ('controller_wait4', {'exit': False}, 'placement controller routing exit'),
                ('sha256', {'top.cdl': '1'*64}, 'placement artifact digests disagree')):
            with self.subTest(field=field):
                self.write_json('die_lvs/placement.json', {**original, field: value})
                report['sha256']['placement_json'] = closure.sha256_file(target)
                self.write_json('die_lvs/result.json', report)
                self.refresh_manifest()
                with self.assertRaisesRegex(closure.ClosureError, diagnostic):
                    self.verify()

    def test_floorplan_gates_with_refreshed_manifest(self):
        self.reject_edit('floorplan/result.json', 'non-density DRC', ('counts', 'non_density_drc_violations'), 1)
        self.reject_edit('floorplan/result.json', 'incomplete bus connectivity', ('counts', 'matched_bus_pairs'), 11)
        self.reject_edit('floorplan/result.json', 'expected 5 controls', ('counts', 'controls_detected'), 4)
        self.reject_edit('floorplan/result.json', 'non-density DRC', ('drc', 'non_density'), {'METAL6.2': 1})
        self.reject_edit('floorplan/result.json', 'unexpected rule in density DRC', ('drc', 'density', 'METAL6.2'), 1)
        self.reject_edit('floorplan/result.json', 'unexpected rule in non-density DRC', ('drc', 'non_density'),
                         {'PRJ.DENSITY.1': 1})
        for key in ('opens', 'shorts'):
            self.reject_edit('floorplan/result.json', 'incomplete bus connectivity', ('connectivity', key),
                             [['sram_address_0', 'sram.A[0]']])
        self.reject_edit('floorplan/result.json', 'detailed control', ('controls', 'metal6_spacing'), {})

    def test_verification_gates_the_same_bytes_used_for_hashing(self):
        relative = 'die_lvs/result.json'
        target = self.handoff/relative
        clean = target.read_bytes()
        report = closure.parse_json(target)
        report['drc']['non_density'] = 1
        self.write_json(relative, report)
        questioned = target.read_bytes()
        self.refresh_manifest()
        payload_hashes = closure.payload_hashes

        def swap_after_capture(files):
            self.assertEqual(files[relative], questioned)
            replacement = self.root/'clean.json'
            replacement.write_bytes(clean)
            replacement.replace(target)
            return payload_hashes(files)

        with patch.object(closure, 'payload_hashes', side_effect=swap_after_capture) as hashes:
            with self.assertRaisesRegex(closure.ClosureError, 'non-density DRC'):
                self.verify()
            hashes.assert_called_once()
        self.assertEqual(target.read_bytes(), clean)

    def test_rejects_regular_file_and_symlink_swaps_before_open(self):
        target = self.handoff/'die_lvs/result.json'
        alternate = self.root/'replacement'
        original = target.read_bytes()
        directory_identity = closure.identity(target.parent.stat())
        real_open = os.open
        for symlink, diagnostic in ((False, 'path changed before it was opened'), (True, 'became a symlink')):
            with self.subTest(symlink=symlink):
                alternate.write_bytes(original)
                swapped = False

                def swap_after_stat(name, flags, *args, dir_fd=None):
                    nonlocal swapped
                    if name == target.name and dir_fd is not None and not swapped and (
                            closure.identity(os.fstat(dir_fd)) == directory_identity):
                        swapped = True
                        if symlink:
                            target.unlink()
                            target.symlink_to(alternate)
                        else:
                            alternate.replace(target)
                    return real_open(name, flags, *args, dir_fd=dir_fd)

                with patch.object(closure.os, 'open', side_effect=swap_after_stat):
                    with self.assertRaisesRegex(closure.PathError, diagnostic):
                        self.verify()
                self.assertTrue(swapped)

    def test_inventory_refuses_extras_even_when_manifest_lists_them(self):
        extra = self.handoff/'extra'
        extra.write_bytes(b'rogue file')
        manifest = closure.parse_json(self.handoff/closure.MANIFEST)
        manifest['files']['extra'] = closure.sha256_file(extra)
        self.write_json(closure.MANIFEST, manifest)
        with self.assertRaisesRegex(closure.ClosureError, 'sealed file inventory'):
            self.verify()
        extra.unlink()
        self.refresh_manifest()
        extra.mkdir()
        with self.assertRaisesRegex(closure.ClosureError, 'unexpected directory in sealed inventory'):
            self.verify()
        extra.rmdir()
        (self.handoff/'die_lvs/reference.cdl').unlink()
        with self.assertRaisesRegex(closure.ClosureError, 'sealed file inventory'):
            self.verify()

    def test_tree_walk_refuses_symlinks_and_fifos(self):
        target = self.handoff/'die_lvs/reference.cdl'
        target.unlink()
        target.symlink_to(self.handoff/'die_lvs/top.cdl')
        with self.assertRaisesRegex(closure.PathError, 'symlink or special file'):
            self.verify()
        target.unlink()
        os.mkfifo(target)
        with self.assertRaisesRegex(closure.PathError, 'symlink or special file'):
            self.verify()

    def test_strict_json_with_refreshed_manifest(self):
        target = self.handoff/'power_ir/result.json'
        for data, diagnostic in ((b'{"nested":{"key":0,"key":1}}', 'duplicate JSON key'),
                                 (b'{"value":NaN}', 'non-finite JSON number'),
                                 (b'{"value":Infinity}', 'non-finite JSON number'),
                                 (b'{"value":-Infinity}', 'non-finite JSON number'),
                                 (b'{"value":1e999}', 'non-finite JSON number'),
                                 (b'\xff', 'utf-8')):
            with self.subTest(data=data):
                target.write_bytes(data)
                self.refresh_manifest()
                with self.assertRaisesRegex(closure.ClosureError, diagnostic):
                    self.verify()

    def test_cli_verifies_with_documented_or_existing_flags(self):
        for flags in (('--closure',), ('--pdk', str(self.pdk), '--handoff-dir')):
            with self.subTest(flags=flags), redirect_stdout(StringIO()) as output:
                self.assertEqual(closure.main(['verify', *flags, str(self.handoff)]), 0)
                self.assertEqual(closure.parse_json_bytes(output.getvalue().encode(), 'verify output'), self.summary)

    def test_cli_path_guards_refuse_before_native_stages(self):
        link = self.root/'link'
        link.symlink_to(self.handoff, target_is_directory=True)
        out = self.root/'unused'
        for path in (link, link/'child', link/'..'/'child', out/'..'/link.name):
            with self.subTest(path=path):
                with patch.object(Path, 'resolve', side_effect=AssertionError('resolve called')):
                    with self.assertRaisesRegex(closure.PathError, 'symlink'):
                        closure.safe_path(path)
                self.reject_cli('symlink', 'run', '--pdk', self.pdk, '--out', path)
                self.reject_cli('symlink', 'run', '--pdk', path, '--out', out)
                self.reject_cli('symlink', 'verify', '--pdk', self.pdk, '--handoff-dir', path)
                self.reject_cli('symlink', 'verify', '--pdk', path, '--handoff-dir', self.handoff)
        self.reject_cli('output already exists', 'run', '--pdk', self.pdk, '--out', self.handoff)
        self.assertEqual(self.verify(), self.summary)
        self.reject_cli('require --pdk', 'run', '--pdk', self.root, '--out', out)
        self.assertFalse(out.exists())

    def reject_cli(self, diagnostic, *arguments):
        with patch.object(closure, 'run_stages') as stages, redirect_stderr(StringIO()) as errors:
            self.assertEqual(closure.main(list(map(str, arguments))), 2)
        stages.assert_not_called()
        self.assertIn(diagnostic, errors.getvalue())

    def test_normalizes_nested_telemetry_at_seal_time(self):
        evidence = {'controls': [{'netgen': {'peak_rss_kib': 3, 'exit': 0, 'wall_seconds': 2}}],
                    'work': 'scratch', 'assembly_wall_seconds': 2, 'assembly_peak_rss_kib': 3}
        target = self.root/'normalized.json'
        closure.keep_json(target, evidence)
        self.assertEqual(closure.parse_json(target), {'controls': [{'netgen': {'exit': 0}}]})
        self.reject_edit('die_lvs/result.json', 'unexpected runtime telemetry', ('work',), 'scratch')

    def test_control_runner_uses_production_verifier(self):
        with closure.open_directory(self.handoff) as fd:
            files = closure.read_handoff(fd)
        with redirect_stdout(StringIO()) as log:
            closure.exercise_controls(files, self.root, self.inputs)
        self.assertEqual([line.split(':')[0] for line in log.getvalue().splitlines()],
                         [f'control {number}' for number in range(1, 7)])
        self.assertEqual(self.verify(), self.summary)

    def staged_fixture(self, pdk, directory_fd, scratch):
        self.assertEqual(pdk, self.pdk)
        self.assertTrue(scratch.is_relative_to(self.pdk.parent))
        self.assertNotIn('OMP_THREAD_LIMIT', os.environ)
        self.assertNotIn('OMP_NUM_THREADS', os.environ)
        with closure.open_directory(self.handoff) as fd:
            files = closure.read_handoff(fd)
        closure.write_payload(directory_fd, files)
        return self.summary

    def assert_clean_scratch(self):
        self.assertEqual(list(self.root.glob('.v20-closure-*')), [])
        self.assertEqual(list(self.pdk.parent.glob('v20-closure-work-*')), [])

    def test_publish_and_restore_environment(self):
        out = self.root/'published'
        with patch.object(closure, 'run_stages', side_effect=self.staged_fixture), patch.dict(
                os.environ, {'OMP_THREAD_LIMIT': '4', 'OMP_NUM_THREADS': '4'}):
            self.assertEqual(closure.run(self.pdk, out), self.summary)
            self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '4')
            self.assertEqual(os.environ['OMP_NUM_THREADS'], '4')
        self.assertEqual(closure.verify(self.pdk, out), self.summary)
        self.assert_clean_scratch()

    def test_rehash_under_lock_before_publication(self):
        out = self.root/'published'
        lock = closure.output_lock

        @contextmanager
        def tampering_lock(parent):
            with lock(parent):
                stage, = self.root.glob('.v20-closure-*')
                (stage/'die_lvs/top.cdl').write_bytes(b'changed after manifest')
                yield

        with patch.object(closure, 'run_stages', side_effect=self.staged_fixture), patch.object(
                closure, 'output_lock', tampering_lock):
            with self.assertRaisesRegex(closure.ClosureError, 'manifest digest mismatch'):
                closure.run(self.pdk, out)
        self.assertFalse(out.exists())
        self.assert_clean_scratch()

    def test_pdk_and_tool_lock_drift_prevent_publication(self):
        for input_file in (self.pdk/'kit', self.root/'env/tools.lock.json'):
            with self.subTest(input_file=input_file):
                out = self.root/'published'
                original = input_file.read_bytes()

                def drift(pdk, directory, scratch):
                    summary = self.staged_fixture(pdk, directory, scratch)
                    input_file.write_bytes(b'changed during the run')
                    return summary

                with patch.object(closure, 'run_stages', side_effect=drift):
                    with self.assertRaisesRegex(closure.ClosureError, 'changed during closure'):
                        closure.run(self.pdk, out)
                self.assertFalse(out.exists())
                self.assert_clean_scratch()
                input_file.write_bytes(original)

    def test_existing_out_refused_again_under_lock(self):
        out = self.root/'published'
        lock = closure.output_lock

        @contextmanager
        def contested_lock(parent):
            with lock(parent):
                out.mkdir()
                (out/'sentinel').write_bytes(b'concurrent publisher')
                yield

        with patch.object(closure, 'run_stages', side_effect=self.staged_fixture), patch.object(
                closure, 'output_lock', contested_lock):
            with self.assertRaisesRegex(closure.PathError, 'output already exists'):
                closure.run(self.pdk, out)
        self.assertEqual((out/'sentinel').read_bytes(), b'concurrent publisher')
        self.assert_clean_scratch()

    def test_final_publication_never_replaces_concurrent_empty_directory(self):
        out = self.root/'published'
        publish = closure.publish
        competing = None

        def collide(parent_fd, staged_name, out_name):
            nonlocal competing
            os.mkdir(out_name, dir_fd=parent_fd)
            competing = closure.entry_stat(parent_fd, out_name)
            publish(parent_fd, staged_name, out_name)

        with patch.object(closure, 'run_stages', side_effect=self.staged_fixture), patch.object(
                closure, 'publish', side_effect=collide):
            with self.assertRaisesRegex(closure.PathError, 'output already exists'):
                closure.run(self.pdk, out)
        self.assertIsNotNone(competing)
        self.assertEqual(out.stat().st_ino, competing.st_ino)
        self.assertEqual(list(out.iterdir()), [])
        self.assert_clean_scratch()

    def test_publication_stays_in_pinned_parent_after_path_becomes_symlink(self):
        parent = self.root/'output'
        parent.mkdir()
        moved = self.root/'moved'
        alternate = self.root/'alternate'
        alternate.mkdir()
        publish = closure.publish

        def replace_parent(parent_fd, staged_name, out_name):
            parent.rename(moved)
            parent.symlink_to(alternate, target_is_directory=True)
            publish(parent_fd, staged_name, out_name)

        with patch.object(closure, 'run_stages', side_effect=self.staged_fixture), patch.object(
                closure, 'publish', side_effect=replace_parent):
            self.assertEqual(closure.run(self.pdk, parent/'published'), self.summary)
        self.assertEqual(closure.verify(self.pdk, moved/'published'), self.summary)
        self.assertEqual(list(alternate.iterdir()), [])
        self.assertEqual(list(moved.glob('.v20-closure-*')), [])


class LiveClosureTests(unittest.TestCase):
    """Run explicitly by class name in the pinned environment with build/pdk installed."""

    def test_out_of_tree_closure_verifies_and_matches_across_seeds(self):
        env = os.environ.copy()
        for name in ('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS'):
            env.pop(name, None)
        command = [sys.executable, '-B', '-m', 'tools.v20_single_die_closure']

        def invoke(*args):
            result = subprocess.run([*command, *args], cwd=closure.ROOT, env=env, timeout=1800,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        with tempfile.TemporaryDirectory() as work:
            scratch = Path(work)
            self.assertFalse(scratch.is_relative_to(closure.ROOT), 'the proof requires out-of-tree scratch space')
            handoffs = []
            for seed in ('1', '42'):
                env['PYTHONHASHSEED'] = seed
                out = scratch/f'seed{seed}'
                options = ('--run-controls',) if seed == '1' else ()
                log = invoke('run', '--pdk', 'build/pdk', '--out', str(out), *options)
                if seed == '1':
                    self.assertEqual(sum(line.startswith('control ') for line in log.splitlines()), 6)
                invoke('verify', '--pdk', 'build/pdk', '--handoff-dir', str(out))
                handoffs.append(out)
            for name in sorted(closure.PAYLOAD | {closure.MANIFEST}):
                with self.subTest(name=name):
                    self.assertEqual((handoffs[0]/name).read_bytes(), (handoffs[1]/name).read_bytes())
