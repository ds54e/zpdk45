# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the standalone die planning calculations and their fault diagnostics."""
from dataclasses import replace
from itertools import product
import json
import unittest

from checks.top import v20_preflight as preflight
from generators.io.cells import build as build_io
from generators.io.views import cdl as io_cdl
from generators.top.description import ROTATIONS
from tools.zpdk45_lvs import mixed_reference


class FloorplanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = preflight.reference_plan()

    def plan_with_pad(self, name, **changes):
        return replace(self.plan, pads=tuple(replace(pad, **changes) if pad.name == name else pad
                                             for pad in self.plan.pads))

    def test_reference_slot_counts_and_centers(self):
        result = preflight.floorplan(self.plan)
        self.assertEqual(result['die_dbu'], (1_200_000, 1_080_000))
        self.assertEqual(result['core_cavity_dbu'], [140_000, 140_000, 1_060_000, 940_000])
        self.assertEqual(result['capacity'], dict(north=8, south=8, west=7, east=7))
        self.assertEqual(len(result['corners']), 4)
        self.assertEqual(result['slots']['north'][0]['plate_center_dbu'], [180_000, 1_034_000])
        self.assertEqual(result['slots']['west'][0]['plate_center_dbu'], [46_000, 180_000])
        self.assertEqual(result['slots']['south'][0]['plate_center_dbu'], [1_020_000, 46_000])
        self.assertEqual(result['slots']['east'][0]['plate_center_dbu'], [1_154_000, 900_000])
        for side, slots in result['slots'].items():
            with self.subTest(side=side):
                used = [i for row in slots for i in range(row['slot'], row['slot'] + row['span'])]
                self.assertEqual(used, list(range(result['capacity'][side])))
        self.assertEqual(sum(row['kind'] == 'signal' for slots in result['slots'].values() for row in slots), 17)

    def test_fixed_slots_reserve_before_first_fit(self):
        first, second, *more = self.plan.pads
        pads = (first, replace(second, slot=0), *more)
        result = preflight.floorplan(replace(self.plan, pads=pads))
        self.assertEqual([row['name'] for row in result['slots']['north'][:2]], [second.name, first.name])
        pads = (replace(first, slot=0), *pads[1:])
        with self.assertRaisesRegex(preflight.PreflightError, 'PAD_COLLISION.*north'):
            preflight.floorplan(replace(self.plan, pads=pads))

    def test_requested_dimensions_enforce_pitch_and_corners(self):
        with self.assertRaisesRegex(preflight.PreflightError, 'DIE_PITCH'):
            preflight.floorplan(replace(self.plan, die_dbu=(1_200_001, 1_080_000)))
        with self.assertRaisesRegex(preflight.PreflightError, 'PAD_CAPACITY.*east requires 7 slots, has 6'):
            preflight.floorplan(replace(self.plan, die_dbu=(1_200_000, 960_000)))

    def test_sparse_slot_and_wide_filler(self):
        pad = replace(self.plan.pads[0], slot=5)
        plan = replace(self.plan, pads=(pad,), signals=self.plan.signals[:1], blocks=(), channels=())
        result = preflight.floorplan(plan)
        self.assertEqual(result['minimum_die_dbu'], [960_000, 360_000])
        self.assertEqual([(row['slot'], row['span']) for row in result['slots']['north']], [(0, 5), (5, 1)])
        self.assertEqual(result['slots']['north'][0]['cell'], 'IO_FILL_5')

    def test_explicit_cell_must_be_a_one_pitch_plate(self):
        pad, *other_pads = self.plan.pads
        for cell in ('IO_FILL_5', 'IO_CORNER', 'IO_UNKNOWN'):
            with self.subTest(cell=cell), self.assertRaisesRegex(
                    preflight.PreflightError, f'PAD_PLAN.*{pad.name}.*{cell}'):
                preflight.floorplan(replace(self.plan, pads=(replace(pad, cell=cell), *other_pads)))
        reserved = replace(self.plan, pads=(replace(pad, cell=None), *other_pads))
        slot = preflight.floorplan(reserved)['slots']['north'][0]
        self.assertEqual((slot['name'], slot['cell'], slot['span']), (pad.name, None, 1))

    def test_explicit_cell_must_match_pad_role(self):
        cases = (
            ('converter_vin', ('IO_VDD', 'IO_VSS', 'IO_CVDD', 'IO_CVSS'), 'IO_ANA'),
            ('io10_feed_a', ('IO_ANA', 'IO_IN', 'IO_VSS'), 'IO_VDD'),
            ('core_return_a', ('IO_VDD', 'IO_CVDD', 'IO_ANA'), 'IO_CVSS'),
        )
        for name, incompatible_cells, matching_cell in cases:
            pad = next(pad for pad in self.plan.pads if pad.name == name)
            for cell in incompatible_cells:
                pads = tuple(replace(item, cell=cell) if item == pad else item for item in self.plan.pads)
                with self.subTest(pad=name, cell=cell), self.assertRaisesRegex(
                        preflight.PreflightError, f'PAD_PLAN.*{name}.*{cell}.*{pad.kind}'):
                    preflight.floorplan(replace(self.plan, pads=pads))
            pads = tuple(replace(item, cell=matching_cell) if item == pad else item for item in self.plan.pads)
            with self.subTest(pad=name, cell=matching_cell):
                result = preflight.floorplan(replace(self.plan, pads=pads))
                slot, = (row for row in result['slots'][pad.side] if row.get('name') == name)
                self.assertEqual(slot['cell'], matching_cell)

    def test_supply_cells_match_1v_feeds_and_zero_volt_returns(self):
        cells = {
            'io10_feed_a': 'IO_VDD', 'io10_feed_b': 'IO_CVDD',
            'core_return_a': 'IO_VSS', 'core_return_b': 'IO_CVSS',
            'io18_return_a': 'IO_VSS', 'io18_return_b': 'IO_CVSS',
        }
        pads = tuple(replace(pad, cell=cells[pad.name]) if pad.name in cells else pad for pad in self.plan.pads)
        report = preflight.preflight(replace(self.plan, pads=pads))
        self.assertEqual({row['name']: row['cell'] for slots in report['floorplan']['slots'].values()
                          for row in slots if row.get('name') in cells}, cells)

    def test_1v_supply_cells_reject_1v8_feeds(self):
        for name in ('io18_feed', 'ldo_feed'):
            for cell in ('IO_VDD', 'IO_CVDD'):
                with self.subTest(pad=name, cell=cell):
                    with self.assertRaises(preflight.PreflightError) as caught:
                        preflight.preflight(self.plan_with_pad(name, cell=cell))
                    self.assertEqual(caught.exception.code, 'PAD_VOLTAGE')
                    self.assertIn(name, str(caught.exception))
                    self.assertIn(cell, str(caught.exception))
                    preflight.preflight(self.plan)

    def test_1v_supply_cells_reject_io18_domain_on_1v_rail(self):
        name = 'io10_feed_a'
        for cell in ('IO_VDD', 'IO_CVDD'):
            with self.subTest(cell=cell):
                with self.assertRaises(preflight.PreflightError) as caught:
                    preflight.preflight(self.plan_with_pad(name, cell=cell, domain='io18'))
                self.assertEqual(caught.exception.code, 'PAD_VOLTAGE')
                for detail in (name, cell, 'io18'):
                    self.assertIn(detail, str(caught.exception))
                preflight.preflight(self.plan_with_pad(name, cell=cell, domain='io10'))
                preflight.preflight(self.plan_with_pad(name, cell=cell, domain='core'))

    def test_feed_cell_requires_a_band_for_only_its_nominal_voltage(self):
        plan = self.plan_with_pad('io10_feed_a', cell='IO_VDD')
        rail = plan.rails['VDD_IO10']
        for band in ((0.5, 0.9), (1.0, 1.8)):
            with self.subTest(band=band):
                rails = plan.rails | {'VDD_IO10': replace(rail, voltage_v=band)}
                with self.assertRaises(preflight.PreflightError) as caught:
                    preflight.preflight(replace(plan, rails=rails))
                self.assertEqual(caught.exception.code, 'PAD_VOLTAGE')
                preflight.preflight(plan)

    def test_signal_cell_must_match_direction(self):
        cases = (
            ('controller_clk', ('input', 'in'), ('IO_IN', 'IO_BIDIR'), ('IO_OUT', 'IO_ANA')),
            ('controller_readback_0', ('output', 'out'), ('IO_OUT', 'IO_BIDIR'), ('IO_IN', 'IO_ANA')),
            ('controller_clk', ('inout', 'bidir'), ('IO_BIDIR',), ('IO_IN', 'IO_OUT', 'IO_ANA')),
            ('controller_clk', ('analog',), ('IO_ANA',), ('IO_IN', 'IO_OUT', 'IO_BIDIR')),
            ('converter_vin', ('input', 'analog'), ('IO_ANA',), ('IO_IN', 'IO_OUT', 'IO_BIDIR')),
        )
        for name, directions, good_cells, bad_cells in cases:
            for direction, cell in product(directions, bad_cells):
                with self.subTest(pad=name, direction=direction, cell=cell):
                    with self.assertRaises(preflight.PreflightError) as caught:
                        preflight.preflight(self.plan_with_pad(name, direction=direction, cell=cell))
                    self.assertEqual(caught.exception.code, 'PAD_DIRECTION')
                    self.assertIn(name, str(caught.exception))
                    self.assertIn(cell, str(caught.exception))
                    for good_cell in good_cells:
                        preflight.preflight(self.plan_with_pad(name, direction=direction, cell=good_cell))

    def test_analog_domain_preserves_bidirectional_direction(self):
        name = 'converter_vin'
        for direction in ('bidir', 'inout'):
            with self.subTest(direction=direction):
                with self.assertRaises(preflight.PreflightError) as caught:
                    preflight.preflight(self.plan_with_pad(name, direction=direction, cell='IO_ANA'))
                self.assertEqual(caught.exception.code, 'PAD_DIRECTION')
                for detail in (name, 'IO_ANA', direction):
                    self.assertIn(detail, str(caught.exception))
                preflight.preflight(self.plan_with_pad(name, direction=direction, cell='IO_BIDIR'))
                preflight.preflight(self.plan)

    def test_rotation_about_origin_includes_nonzero_local_bounds(self):
        block = preflight.Footprint('rotated', (-5, 4, 20, 9), (40, 30), ROTATIONS[1], 2)
        self.assertEqual(preflight.transformed(block), (29, 23, 38, 52))
        self.assertEqual(preflight.transformed(replace(block, orientation=ROTATIONS[2])), (18, 19, 47, 28))
        self.assertEqual(preflight.transformed(replace(block, orientation=ROTATIONS[3])), (42, 8, 51, 37))

    def test_channel_and_ring_clearance(self):
        block = self.plan.blocks[0]
        overlaps = preflight.Footprint('blocked_channel', block.bounds, block.origin)
        with self.assertRaisesRegex(preflight.PreflightError, 'CORE_CLEARANCE.*blocked_channel.*ldo'):
            preflight.floorplan(replace(self.plan, channels=(overlaps,)))
        too_close = replace(block, origin=(150_000, block.origin[1]))
        with self.assertRaisesRegex(preflight.PreflightError, 'CORE_CLEARANCE.*ldo.*ring'):
            preflight.floorplan(replace(self.plan, blocks=(too_close, *self.plan.blocks[1:])))

    def test_core_extent_can_set_pitch_count(self):
        block = preflight.Footprint('bound', (0, 0, 1, 1), (500_000, 220_000))
        plan = replace(self.plan, pads=(), signals=(), blocks=(block,), channels=())
        result = preflight.floorplan(plan)
        self.assertEqual(result['minimum_die_dbu'], [720_000, 480_000])

    def test_shared_compatible_signal_uses_one_plate(self):
        shared = preflight.shared_reset(self.plan)
        high = tuple(replace(pin, polarity='active-high') if pin.pin == 'converter.rst_n' else pin
                     for pin in shared.signals)
        result = preflight.floorplan(replace(shared, signals=high))
        reset, = [row for row in result['slots']['west'] if row.get('net') == 'controller_reset']
        self.assertCountEqual(reset['pins'], ['controller.reset', 'converter.rst_n'])
        self.assertTrue(all(row.get('net') != 'converter_rst_n' for row in result['slots']['north']))

    def test_mismatched_reset_needs_a_distinct_inverter_output(self):
        shared = preflight.shared_reset(self.plan)
        pins = tuple(replace(signal, net=signal.net.upper()) if signal.pin == 'converter.rst_n' else signal
                     for signal in shared.signals)
        with self.assertRaisesRegex(preflight.PreflightError, 'SIGNAL_POLARITY.*active-high and active-low'):
            preflight.floorplan(replace(shared, signals=pins))
        bridged = preflight.shared_reset(self.plan, bridge=True)
        north = preflight.floorplan(bridged)['slots']['north']
        self.assertEqual(sum(row['kind'] != 'filler' for row in north), 7)
        alias = tuple(replace(pad, direction='in') if pad.name == 'controller_reset' else pad
                      for pad in bridged.pads)
        self.assertEqual(preflight.floorplan(replace(bridged, pads=alias))['slots']['north'], north)
        with self.assertRaisesRegex(preflight.PreflightError, 'SIGNAL_POLARITY.*explicit inverter'):
            preflight.floorplan(replace(bridged, inverters=()))
        wrong = preflight.Inverter('wrong', 'converter_rst_n', 'controller_reset')
        with self.assertRaisesRegex(preflight.PreflightError, 'SIGNAL_POLARITY.*wrong'):
            preflight.floorplan(replace(bridged, inverters=(wrong,)))


class SupplyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = preflight.reference_plan()
        cls.result = preflight.supply_budget(cls.plan)

    def test_ldo_current_flows_once_through_inputs_and_returns(self):
        reg = self.result['regulator']
        self.assertEqual(reg['output_peak_a'], 0.0045)
        self.assertEqual(reg['input_peak_a'], 0.0051)
        self.assertEqual(reg['bias_peak_a'], 0.0006)
        segments = self.result['segments']
        self.assertEqual(segments['ldo.VIN']['peak_a'], 0.0051)
        self.assertEqual(segments['ldo.VSS']['peak_a'], 0.0006)
        self.assertEqual(segments['core_ground_trunk']['peak_a'], 0.0051)
        self.assertEqual(segments['core_trunk']['peak_a'], 0.0045)
        self.assertEqual(segments['core_trunk']['average_a'], 0.0018)

    def test_parallel_plates_are_owned_once_and_keep_branch_currents(self):
        feed = self.result['rails']['VDD_IO10']
        self.assertEqual(feed['peak_a'], 0.003)
        self.assertEqual(feed['terminals']['io10_feed_a']['peak_a'], 0.001)
        self.assertEqual(feed['terminals']['io10_feed_b']['peak_a'], 0.002)
        ret = self.result['rails']['VSS_CORE']
        self.assertEqual(ret['peak_a'], 0.0081)
        self.assertEqual(ret['terminals']['core_return_b']['peak_a'], 0.003)

    def test_local_drop_includes_vias_contacts_and_regulator_ground(self):
        macro = self.result['loads']['sram_macro']
        self.assertEqual(macro['feed_path'], ['ldo.VOUT', 'core_trunk', 'sram.VDD_via', 'sram.VDD'])
        self.assertEqual(macro['reference_return_path'], ['core_return_a', 'core_return_a_landing',
                                                         'core_ground_trunk', 'ldo.VSS_via', 'ldo.VSS'])
        self.assertEqual(macro['feed_peak_drop_v'], 0.013)
        self.assertEqual(macro['return_peak_rise_v'], 0.01267)
        self.assertEqual(macro['regulator_reference_peak_rise_v'], 0.00987)
        self.assertEqual(macro['all_peak_local_min_v'], 0.9742)
        self.assertEqual(macro['local_min_v'], 0.973)
        self.assertEqual(macro['local_max_v'], 1.0212)

    def test_regulated_rail_rejects_an_undeclared_external_feed_plate(self):
        rogue = preflight.Pad('rogue', 'south', 'feed', 'vreg1', 'core', 'feed')
        with self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_DRIVER.*back-drive VREG1'):
            preflight.supply_budget(replace(self.plan, pads=(*self.plan.pads, rogue)))

    def test_signal_plate_cannot_bind_to_a_physical_supply_pin(self):
        for pin in ('ldo.VOUT', 'LDO.vout', 'ldo.VIN', 'LDO.vss'):
            binding = preflight.SignalPin('converter_vin', pin, 'converter_vin')
            plan = replace(self.plan, signals=(*self.plan.signals, binding))
            with self.subTest(pin=pin):
                with self.assertRaisesRegex(
                        preflight.PreflightError, 'SUPPLY_DRIVER.*converter_vin.*supply terminal') as caught:
                    preflight.preflight(plan)
                self.assertIn(pin, str(caught.exception))

    def test_signal_plate_cannot_bind_to_an_internal_supply_route_node(self):
        spare = preflight.Segment('VDD_LDO_IN', 'ldo_feed_landing', 'spare_landing', 'wire', 1.0)
        plan = replace(self.plan, segments=(*self.plan.segments, spare))
        for node in ('CoRe_TrUnK', 'SrAm.VdD_ViA', 'CoRe_ReTuRn_A_LaNdInG', 'SpArE_LaNdInG'):
            binding = preflight.SignalPin('converter_vin', node, 'converter_vin')
            changed = replace(plan, signals=(*plan.signals, binding))
            with self.subTest(node=node):
                with self.assertRaisesRegex(
                        preflight.PreflightError, 'SUPPLY_DRIVER.*converter_vin') as caught:
                    preflight.preflight(changed)
                self.assertIn(node, str(caught.exception))
        self.assertEqual(preflight.preflight(plan)['supply']['segments'][spare.end]['peak_a'], 0)

    def test_supply_path_rejects_missing_return(self):
        segments = tuple(segment for segment in self.plan.segments if segment.end != 'sram.VSS')
        with self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_PATH.*sram.VSS'):
            preflight.supply_budget(replace(self.plan, segments=segments))

    def test_supply_path_rejects_cycle_and_cross_rail(self):
        for new in ('core_ground_trunk', 'io18_trunk'):
            segments = tuple(replace(segment, start=new) if segment.end == 'core_return_a_landing' else segment
                             for segment in self.plan.segments)
            with self.subTest(start=new), self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_PATH'):
                preflight.supply_budget(replace(self.plan, segments=segments))

    def test_current_faults_and_unloaded_overvoltage(self):
        reg = replace(self.plan.regulator, max_output_a=0.004)
        with self.assertRaisesRegex(preflight.PreflightError, 'LDO_LOAD_LIMIT.*0.0045'):
            preflight.supply_budget(replace(self.plan, regulator=reg))
        rails = self.plan.rails | {'VREG1': replace(self.plan.rails['VREG1'], voltage_v=(0.99, 1.06))}
        with self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_ENVELOPE.*1.0612'):
            preflight.supply_budget(replace(self.plan, rails=rails))
        loads = (replace(self.plan.loads[0], current_a=(0.1, float('nan'))), *self.plan.loads[1:])
        with self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_BUDGET.*finite'):
            preflight.supply_budget(replace(self.plan, loads=loads))

    def test_voltage_envelope_edges_are_inclusive(self):
        def at_minimum(minimum):
            return replace(self.plan, loads=tuple(
                replace(load, envelope_v=(minimum, 1.0212)) if load.name == 'sram_macro' else load
                for load in self.plan.loads))

        self.assertEqual(preflight.supply_budget(at_minimum(0.973))['loads']['sram_macro']['local_min_v'], 0.973)
        with self.assertRaisesRegex(preflight.PreflightError, 'SUPPLY_ENVELOPE.*sram_macro'):
            preflight.supply_budget(at_minimum(0.9730001))


class LVSMultiplicityTests(unittest.TestCase):
    def test_multifinger_width_matches_production(self):
        def block(card):
            return preflight.expected_mos('leaf', card, 'multifinger fixture', D='d', G='g', S='s', B='b')

        for card, width_dbu in (('Munit D G S B nfet_core W=20u L=50n NF=2', 20_000),
                                ('Xunit D G S B nfet_core_x W=30u L=50n NF=2 M=1', 30_000)):
            with self.subTest(card=card):
                legal = block(card)
                mixed_reference(legal.text, legal.cell)
                group = preflight.scan_lvs((legal,))['largest_group']
                self.assertEqual((group['nf'], group['width_dbu']), (2, width_dbu))

        illegal = block('Munit D G S B nfet_core W=90n L=50n NF=2')
        with self.assertRaisesRegex(ValueError, 'OUT_OF_RANGE: W'):
            mixed_reference(illegal.text, illegal.cell)
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_CDL.*OUT_OF_RANGE: W'):
            preflight.scan_lvs((illegal,))

    def test_multifinger_parallel_limit_matches_production(self):
        def block(copies):
            cards = ('Mfirst D G S B nfet_core W=30u L=50n NF=2 M=50\n'
                     f'Xsecond S G D B nfet_core_x W=30u L=50n NF=2 M={copies}')
            return preflight.expected_mos('leaf', cards, 'multifinger parallel fixture', D='d', G='g', S='s', B='b')

        legal = block(50)
        mixed_reference(legal.text, legal.cell)
        self.assertEqual(preflight.scan_lvs((legal,))['max_group'], 100)
        illegal = block(51)
        with self.assertRaisesRegex(ValueError, 'OUT_OF_RANGE: M'):
            mixed_reference(illegal.text, illegal.cell)
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_MULTIPLICITY.*M=101.*2 partitions'):
            preflight.scan_lvs((illegal,))

    def test_generated_io_cdl_matches_production(self):
        for name in ('IO_OUT', 'IO_BIDIR'):
            with self.subTest(cell=name):
                cell = build_io(name)
                text = io_cdl(cell)
                ports = {pin.name: pin.name for pin in cell.terminals}
                block = preflight.BlockCDL(name, name, text, ports, 'generated IO CDL')
                mixed_reference(text, name)
                result = preflight.scan_lvs((block,))
                self.assertGreater(result['groups'], 0)
                self.assertEqual(result['over_limit'], [])

    def test_thick_oxide_parallel_cards_remain_separate(self):
        def block(instances, copies=1):
            cards = '\n'.join(f'Munit{i} D G S B nfet_thkox W=1u L=180n M={copies}' for i in range(instances))
            return preflight.expected_mos('leaf', cards, 'thick-oxide fixture', D='d', G='g', S='s', B='b')

        for instances in (1, 2, 101):
            with self.subTest(instances=instances):
                legal = block(instances)
                mixed_reference(legal.text, legal.cell)
                result = preflight.scan_lvs((legal,))
                self.assertEqual(result['groups'], instances)
                self.assertEqual(result['max_group'], 1)
                self.assertEqual(result['largest_group']['limit'], 1)

        illegal = block(1, copies=2)
        with self.assertRaisesRegex(ValueError, 'OUT_OF_RANGE: M'):
            mixed_reference(illegal.text, illegal.cell)
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_CDL.*OUT_OF_RANGE: M'):
            preflight.scan_lvs((illegal,))

    def test_production_lvs_boundary_and_partition_report(self):
        card = 'Munit D G S B nfet_core W=90n L=50n M={}'
        def block(count):
            return preflight.expected_mos('leaf', card.format(count), 'expected components', D='d', G='g', S='s', B='b')

        legal = block(100)
        self.assertEqual(preflight.scan_lvs((legal,))['max_group'], 100)
        mixed_reference(legal.text, legal.cell)
        illegal = block(101)
        with self.assertRaisesRegex(ValueError, 'OUT_OF_RANGE: M'):
            mixed_reference(illegal.text, illegal.cell)
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_MULTIPLICITY.*M=101.*2 partitions') as caught:
            preflight.scan_lvs((illegal,))
        group, = caught.exception.report['over_limit']
        self.assertEqual(group['nets'], dict(D='d', G='g', S='s', B='b'))
        self.assertEqual(group['contributors'], [dict(block='leaf', instance='munit', count=101)])
        self.assertEqual(group['partition_multiplicities'],
                         dict(full_partitions=1, copies_per_full=100, remaining_copies=1))

    def test_hierarchy_crosses_assembled_ports_and_keeps_local_nets_private(self):
        def block(instance, last, body_net='B'):
            text = ('.subckt DEVICE D G S B\n'
                    f'Mdrawn D G S {body_net} nfet_core W=90n L=50n M={last}\n.ends DEVICE\n'
                    '.subckt BLOCK VDD CLK VSS BW\n'
                    'Xnested VSS CLK VDD BW DEVICE\n.ends BLOCK\n')
            return preflight.BlockCDL(instance, 'BLOCK', text,
                                      dict(VDD='A', CLK='clock', VSS='Z', BW='bulk'), 'hierarchical fixture')

        legal = (block('left', 60), block('right', 40))
        self.assertEqual(preflight.scan_lvs(legal)['max_group'], 100)
        with self.assertRaises(preflight.PreflightError) as caught:
            preflight.scan_lvs((legal[0], block('right', 41)))
        group, = caught.exception.report['over_limit']
        self.assertEqual([row['instance'] for row in group['contributors']], ['xnested/mdrawn', 'xnested/mdrawn'])
        self.assertEqual([row['block'] for row in group['contributors']], ['left', 'right'])
        self.assertEqual(preflight.scan_lvs((block('left', 60, 'PRIVATE'), block('right', 60, 'PRIVATE')))['max_group'], 60)

    def test_direct_and_guarded_mos_match_with_spice_units_and_reversed_ds(self):
        cells = ('M1 D G S B NFET_CORE W=90n L=50n M=50 AS=0\n'
                 'X2 s g d b nfet_core_x W=0.09u L=5e-8\n'
                 '+ NF=1 M=50\n'
                 'M3 D G S B nfet_core W=180n L=50n M=51 NF=2\n'
                 'M4 D G S B pfet_core W=90n L=50n M=51')
        block = preflight.expected_mos('leaf', cells, 'mixed MOS cards', D='d', G='g', S='s', B='b')
        result = preflight.scan_lvs((block,))
        self.assertEqual(result['groups'], 3)
        self.assertEqual(result['max_group'], 100)

    def test_port_aliases_can_create_a_parallel_group(self):
        cards = ('M1 D G S B nfet_core W=90n L=50n M=51\n'
                 'M2 D G T B nfet_core W=90n L=50n M=50')
        block = preflight.expected_mos('leaf', cards, 'aliased ports', D='d', G='g', S='s', T='s', B='b')
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_MULTIPLICITY.*M=101'):
            preflight.scan_lvs((block,))
        separated = replace(block, ports=block.ports | {'T': 'other'})
        self.assertEqual(preflight.scan_lvs((separated,))['max_group'], 51)

    def test_cdl_faults_name_the_block(self):
        malformed = preflight.expected_mos('leaf', 'M1 D G S B nfet_core W=90n L=50n M=0.5',
                                          'fractional copies', D='d', G='g', S='s', B='b')
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_CDL.*leaf.*INVALID_MULTIPLICITY'):
            preflight.scan_lvs((malformed,))
        with self.assertRaisesRegex(preflight.PreflightError, 'LVS_CDL.*leaf.*formal port'):
            preflight.scan_lvs((replace(malformed, ports={'D': 'd'}),))


class ReferenceTests(unittest.TestCase):
    def test_standalone_report_is_deterministic_and_detects_all_controls(self):
        report = preflight.run()
        self.assertEqual(json.dumps(report, sort_keys=True), json.dumps(preflight.run(), sort_keys=True))
        self.assertEqual(report['lvs']['max_group'], 64)
        self.assertEqual(report['lvs']['over_limit'], [])
        self.assertIn('fixed SRAM macro CDL', report['lvs']['sources']['sram'])
        self.assertEqual({name: result['code'] for name, result in report['negative_controls'].items()},
                         dict(pad_overflow='PAD_CAPACITY', block_overlap='CORE_CLEARANCE',
                              reset_polarity='SIGNAL_POLARITY', ldo_backdrive='SUPPLY_DRIVER',
                              excessive_drop='SUPPLY_ENVELOPE', parallel_101='LVS_MULTIPLICITY'))
        group, = report['negative_controls']['parallel_101']['report']['over_limit']
        self.assertEqual(len(group['contributors']), 101)
        self.assertEqual(group['count'], 101)
