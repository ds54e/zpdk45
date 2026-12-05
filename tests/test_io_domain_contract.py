# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate proposed bank assemblies and the released IO contract."""
from dataclasses import replace
import unittest
from unittest.mock import Mock

from generators.io.catalog import BANKS, CELLS, LEGACY_CELLS, Bank, DiodeClamp, Direction, RailClampSite
from generators.io.cells import build
from generators.io.ring import Placement, RingPlan, Shifter, SignalPin, Slot, emit_ring, validate_ring
from generators.io.views import cdl


def two_bank_plan():
    slots = tuple(Slot(bank, i in (0, 9, 14, 23)) for i, bank in enumerate(
        (Bank.CORE,) * 8 + (None,) + (Bank.IO,) * 18 + (None,)))
    places = (
        Placement(0, 'NorthHeel', 'IO_CORNER_C', 0),
        Placement(1, 'CobaltCell', 'IO_VDDC', 0),
        Placement(2, 'EmberReturn', 'IO_VSSC', 0),
        Placement(3, 'PebbleInput', 'IO_IN_C', 0, {'PAD': 'board_sense', 'Y': 'sample_c'}),
        Placement(4, 'ReedDriver', 'IO_OUT_C', 0, {'PAD': 'board_ack', 'A': 'capture_c'}),
        Placement(5, 'DriftNeedle', 'IO_FILL_1_C', 0),
        Placement(6, 'ReserveNorth', 'IO_RAIL_CLAMP_C', 0),
        Placement(7, 'CopperProbe', 'IO_ANA_C', 0, {'ANA': 'board_trim'}),
        Placement(8, 'DivideNorth', 'IO_BREAK_C_IO', 0),
        Placement(9, 'BendEast', 'IO_CORNER_IO', 3),
        Placement(10, 'AurumSupply', 'IO_VDDIO', 3),
        Placement(11, 'AurumGround', 'IO_VSSIO', 3),
        Placement(12, 'QuartzIO', 'IO_BIDIR_IO', 3, {
            'PAD': 'board_bus', 'A': 'payload_io', 'OE': 'enable_io', 'Y': 'echo_io',
        }),
        Placement(13, 'ReserveEast', 'IO_RAIL_CLAMP_IO', 3),
        Placement(14, 'BendSouth', 'IO_CORNER_IO', 2),
        Placement(15, 'LongFlint', 'IO_FILL_5_IO', 2),
        Placement(20, 'LarkIO', 'IO_IN_IO', 2, {'PAD': 'board_flag', 'Y': 'feather_io'}),
        Placement(21, 'TealIO', 'IO_OUT_IO', 2, {'PAD': 'board_pulse', 'A': 'feather_io'}),
        Placement(22, 'SaffronProbe', 'IO_ANA_IO', 2, {'ANA': 'board_bias'}),
        Placement(23, 'BendWest', 'IO_CORNER_IO', 1),
        Placement(24, 'KnotWest', 'IO_FILL_1_IO', 1),
        Placement(25, 'SpliceWest', 'IO_FILL_1_IO', 1),
        Placement(26, 'SleeveWest', 'IO_FILL_1_IO', 1),
        Placement(27, 'DivideWrap', 'IO_BREAK_IO_C', 1),
    )
    shifters = (
        Shifter('LiftData', 'IO_UP', {'A': 'sample_c', 'Y': 'payload_io'}),
        Shifter('LiftEnable', 'IO_UP', {'A': 'enable_c', 'Y': 'enable_io'}),
        Shifter('LowerEcho', 'IO_DOWN', {'A': 'echo_io', 'Y': 'capture_c'}),
    )
    return RingPlan(slots, places, frozenset({Bank.CORE, Bank.IO}), shifters,
                    (SignalPin('Engine.OE', Bank.CORE, Direction.OUTPUT, 'enable_c'),
                     SignalPin('TrimReceiver.A', Bank.CORE, Direction.INPUT, 'board_trim'),
                     SignalPin('BiasReceiver.A', Bank.IO, Direction.INPUT, 'board_bias')),
                    (('VSSC', 'VSSIO'),))


# Each column after the instance is pin/bank/net, in positional CDL order.
TWO_BANK_PINS = """
NorthHeel VSSC/core/VSSC VDDC/core/VDDC
CobaltCell VSSC/core/VSSC VDDC/core/VDDC
EmberReturn VSSC/core/VSSC VDDC/core/VDDC
PebbleInput VSSC/core/VSSC VDDC/core/VDDC PAD/core/board_sense Y/core/sample_c
ReedDriver VSSC/core/VSSC VDDC/core/VDDC PAD/core/board_ack A/core/capture_c
DriftNeedle VSSC/core/VSSC VDDC/core/VDDC
ReserveNorth VSSC/core/VSSC VDDC/core/VDDC
CopperProbe VSSC/core/VSSC VDDC/core/VDDC ANA/core/board_trim
DivideNorth VSSC_L/core/VSSC VDDC_L/core/VDDC VSSIO_R/io/VSSIO VDDIO_R/io/VDDIO
BendEast VSSIO/io/VSSIO VDDIO/io/VDDIO
AurumSupply VSSIO/io/VSSIO VDDIO/io/VDDIO
AurumGround VSSIO/io/VSSIO VDDIO/io/VDDIO
QuartzIO VSSIO/io/VSSIO VDDIO/io/VDDIO PAD/io/board_bus A/io/payload_io OE/io/enable_io Y/io/echo_io
ReserveEast VSSIO/io/VSSIO VDDIO/io/VDDIO
BendSouth VSSIO/io/VSSIO VDDIO/io/VDDIO
LongFlint VSSIO/io/VSSIO VDDIO/io/VDDIO
LarkIO VSSIO/io/VSSIO VDDIO/io/VDDIO PAD/io/board_flag Y/io/feather_io
TealIO VSSIO/io/VSSIO VDDIO/io/VDDIO PAD/io/board_pulse A/io/feather_io
SaffronProbe VSSIO/io/VSSIO VDDIO/io/VDDIO ANA/io/board_bias
BendWest VSSIO/io/VSSIO VDDIO/io/VDDIO
KnotWest VSSIO/io/VSSIO VDDIO/io/VDDIO
SpliceWest VSSIO/io/VSSIO VDDIO/io/VDDIO
SleeveWest VSSIO/io/VSSIO VDDIO/io/VDDIO
DivideWrap VSSIO_L/io/VSSIO VDDIO_L/io/VDDIO VSSC_R/core/VSSC VDDC_R/core/VDDC
LiftData VSSC/core/VSSC VDDC/core/VDDC VSSIO/io/VSSIO VDDIO/io/VDDIO A/core/sample_c Y/io/payload_io
LiftEnable VSSC/core/VSSC VDDC/core/VDDC VSSIO/io/VSSIO VDDIO/io/VDDIO A/core/enable_c Y/io/enable_io
LowerEcho VSSC/core/VSSC VDDC/core/VDDC VSSIO/io/VSSIO VDDIO/io/VDDIO A/io/echo_io Y/core/capture_c
"""


def pin_table(ring):
    return '\n'.join(' '.join([cell.instance] + [
        f'{pin.terminal.name}/{pin.terminal.bank.value}/{pin.net}' for pin in cell.pins
    ]) for cell in ring.cells)


def change_placement(plan, instance, **fields):
    return replace(plan, placements=tuple(replace(p, **fields) if p.instance == instance else p
                                          for p in plan.placements))


class BankedRingTests(unittest.TestCase):
    def test_two_banks_resolve_through_view_entry(self):
        plan = two_bank_plan()
        writer = Mock(side_effect=pin_table)
        self.assertEqual(emit_ring(plan, writer), TWO_BANK_PINS.strip())
        writer.assert_called_once()
        ring = writer.call_args.args[0]
        self.assertEqual(ring.fixture_ties, (('VSSC', 'VSSIO'),))
        self.assertEqual(ring.attached_pins, (
            SignalPin('Engine.OE', Bank.CORE, Direction.OUTPUT, 'enable_c'),
            SignalPin('TrimReceiver.A', Bank.CORE, Direction.INPUT, 'board_trim'),
            SignalPin('BiasReceiver.A', Bank.IO, Direction.INPUT, 'board_bias'),
        ))
        cells = {cell.instance: cell for cell in ring.cells}
        self.assertEqual((cells['DivideWrap'].turn, cells['NorthHeel'].turn), (1, 0))
        self.assertEqual([(end.pin, end.edge, end.layer) for end in cells['DivideWrap'].rails], [
            ('VSSIO_L', 'S', 'metal3'), ('VDDIO_L', 'S', 'metal3'),
            ('VSSC_R', 'N', 'metal3'), ('VDDC_R', 'N', 'metal3'),
        ])

    def test_analog_plate_refuses_other_bank_or_output_before_writing(self):
        plan = two_bank_plan()
        for bank, direction in ((Bank.IO, Direction.INPUT), (Bank.CORE, Direction.OUTPUT)):
            with self.subTest(bank=bank, direction=direction):
                pin = SignalPin('Extra.Tap', bank, direction, 'board_trim')
                fault = replace(plan, attached_pins=plan.attached_pins + (pin,))
                writer = Mock()
                diagnostic = (r'Extra\.Tap.*analog plate CopperProbe\.ANA on net board_trim '
                              r'requires a core bank input')
                with self.assertRaisesRegex(ValueError, diagnostic):
                    emit_ring(fault, writer)
                writer.assert_not_called()

    def test_buffered_pad_plate_has_no_core_attachment(self):
        plan = two_bank_plan()
        pin = SignalPin('Extra.Tap', Bank.IO, Direction.INPUT, 'board_bus')
        fault = replace(plan, attached_pins=plan.attached_pins + (pin,))
        with self.assertRaisesRegex(ValueError, r'Extra\.Tap: net board_bus already serves plate QuartzIO\.PAD'):
            validate_ring(fault)

    def test_indexed_block_pin_spelling_survives_resolution(self):
        plan = two_bank_plan()
        source = replace(plan.attached_pins[0], pin='counter.q[0]')
        ring = emit_ring(replace(plan, attached_pins=(source,) + plan.attached_pins[1:]),
                         lambda ring: ring)
        self.assertEqual(ring.attached_pins[0].pin, 'counter.q[0]')
        self.assertEqual(ring.attached_pins[0].net, 'enable_c')

    def test_iterators_deliver_all_validated_fields_to_writer(self):
        plan = two_bank_plan()
        writer = Mock()
        emit_ring(replace(plan, slots=iter(plan.slots), placements=iter(plan.placements),
                          shifters=iter(plan.shifters), attached_pins=iter(plan.attached_pins),
                          fixture_ties=iter(plan.fixture_ties)), writer)
        writer.assert_called_once_with(validate_ring(plan))

    def test_slot_origin_can_fall_inside_a_wide_filler(self):
        plan = two_bank_plan()
        count, origin = len(plan.slots), 17
        shifted = replace(plan, slots=plan.slots[origin:] + plan.slots[:origin],
                          placements=tuple(replace(p, slot=(p.slot - origin) % count)
                                           for p in reversed(plan.placements)))
        ring = validate_ring(shifted)
        self.assertEqual(sorted(pin_table(ring).splitlines()), sorted(TWO_BANK_PINS.strip().splitlines()))

    def test_swapped_supplies_are_refused_at_the_pads(self):
        plan = two_bank_plan()
        for instance, expected, wrong in (('PebbleInput', 'VDDC', 'VDDIO'),
                                          ('QuartzIO', 'VDDIO', 'VDDC')):
            with self.subTest(instance=instance):
                pad = next(p for p in plan.placements if p.instance == instance)
                fault = change_placement(plan, instance, pin_nets={**pad.pin_nets, expected: wrong})
                with self.assertRaisesRegex(ValueError, rf'{instance}\.{expected}: expected {expected}, got.*{wrong}'):
                    validate_ring(fault)

    def test_deleted_wrap_boundary_refuses_before_writing(self):
        plan = two_bank_plan()
        writer = Mock(side_effect=pin_table)
        fault = replace(plan, slots=plan.slots[:-1] + (Slot(Bank.IO),))
        fault = change_placement(fault, 'DivideWrap', master='IO_FILL_1_IO')
        with self.assertRaisesRegex(ValueError, 'Missing breaker between slots 27 and 0'):
            emit_ring(fault, writer)
        writer.assert_not_called()

        fault = replace(plan, placements=plan.placements[:-1])
        with self.assertRaisesRegex(ValueError, 'Missing breaker at slot 27 between slots 26 and 0'):
            validate_ring(fault)

    def test_wide_filler_crossing_stops_at_the_boundary(self):
        plan = change_placement(two_bank_plan(), 'DriftNeedle', master='IO_FILL_5_C')
        with self.assertRaisesRegex(ValueError, 'DriftNeedle at slot 5: spans slot 8, which requires a breaker'):
            validate_ring(plan)

    def test_return_feed_is_required_in_the_high_segment(self):
        plan = change_placement(two_bank_plan(), 'AurumGround', master='IO_RAIL_CLAMP_IO')
        with self.assertRaisesRegex(ValueError, r'Missing VSSIO feed for io bank at slots \[9,.*26\]'):
            validate_ring(plan)

    def test_core_oe_requires_the_up_shifter(self):
        plan = two_bank_plan()
        pad = next(p for p in plan.placements if p.instance == 'QuartzIO')
        fault = change_placement(plan, pad.instance, pin_nets={**pad.pin_nets, 'OE': 'enable_c'})
        fault = replace(fault, shifters=tuple(s for s in fault.shifters if s.instance != 'LiftEnable'))
        with self.assertRaisesRegex(ValueError, r'Engine\.OE.*QuartzIO\.OE.*requires an explicit UP shifter'):
            validate_ring(fault)

    def test_reversed_down_shifter_is_refused(self):
        plan = two_bank_plan()
        fault = replace(plan, shifters=plan.shifters[:-1] + (replace(plan.shifters[-1], master='IO_UP'),))
        with self.assertRaisesRegex(ValueError, r'LowerEcho\.Y.*ReedDriver\.A.*requires an explicit DOWN shifter'):
            validate_ring(fault)

    def test_bank_and_orientation_must_match_at_joins(self):
        plan = two_bank_plan()
        for instance, fields, diagnostic in (
            ('DivideWrap', {'master': 'IO_BREAK_C_IO'}, 'wrong breaker for banks at slots 26 and 0'),
            ('NorthHeel', {'master': 'IO_CORNER_IO'}, 'NorthHeel at slot 0.*core bank'),
            ('SpliceWest', {'turn': 2}, 'Rail mismatch between slots 24 and 25'),
        ):
            with self.subTest(instance=instance):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    validate_ring(change_placement(plan, instance, **fields))

    def test_returns_can_join_only_through_the_fixture(self):
        plan = two_bank_plan()
        fault = change_placement(plan, 'DivideNorth', pin_nets={'VSSIO_R': 'VSSC'})
        with self.assertRaisesRegex(ValueError, r'DivideNorth\.VSSIO_R: expected VSSIO, got.*VSSC'):
            validate_ring(fault)
        with self.assertRaisesRegex(ValueError, 'Missing external fixture tie.*VSSC.*VSSIO'):
            validate_ring(replace(plan, fixture_ties=()))
        with self.assertRaisesRegex(ValueError, 'Unexpected external fixture tie.*VDDC.*VDDIO'):
            validate_ring(replace(plan, fixture_ties=plan.fixture_ties + (('VDDC', 'VDDIO'),)))

    def test_only_the_fully_powered_state_is_supported(self):
        plan = two_bank_plan()
        for powered in (frozenset(), frozenset({Bank.CORE}), frozenset({Bank.IO})):
            with self.subTest(powered=powered):
                with self.assertRaisesRegex(ValueError, 'Unsupported powered banks.*enable core, io'):
                    validate_ring(replace(plan, powered_banks=powered))


class CatalogTests(unittest.TestCase):
    def test_legacy_guide_ring_covers_all_eleven_masters(self):
        slots = tuple(Slot(Bank.LEGACY, i in (0, 6, 9, 15)) for i in range(18))
        places = (
            Placement(0, 'CapTop', 'IO_CORNER', 0),
            Placement(1, 'TopFill', 'IO_FILL_5', 0),
            Placement(6, 'CapRight', 'IO_CORNER', 3),
            Placement(7, 'Bidir', 'IO_BIDIR', 3,
                      {'PAD': 'board_bus', 'A': 'drive', 'OE': 'enable', 'Y': 'echo'}),
            Placement(8, 'CoreReturn', 'IO_CVSS', 3, {'CVSS': 'core_ground'}),
            Placement(9, 'CapBottom', 'IO_CORNER', 2),
            Placement(10, 'Analog', 'IO_ANA', 2, {'ANA': 'sense'}),
            Placement(11, 'RingReturn', 'IO_VSS', 2),
            Placement(12, 'Receiver', 'IO_IN', 2, {'PAD': 'board_data', 'Y': 'drive'}),
            Placement(13, 'BottomFill', 'IO_FILL_1', 2),
            Placement(14, 'Driver', 'IO_OUT', 2, {'PAD': 'board_echo', 'A': 'echo'}),
            Placement(15, 'CapLeft', 'IO_CORNER', 1),
            Placement(16, 'RingSupply', 'IO_VDD', 1),
            Placement(17, 'CoreSupply', 'IO_CVDD', 1, {'CVDD': 'core_supply'}),
        )
        plan = RingPlan(slots, places, frozenset({Bank.LEGACY}), attached_pins=(
            SignalPin('Core.Enable', Bank.LEGACY, Direction.OUTPUT, 'enable'),))

        # Pin-order oracle for all published masters, independent of the catalog.
        expected = {
            'IO_VDD': 'VSS VDD', 'IO_VSS': 'VSS VDD',
            'IO_CVSS': 'VSS VDD CVSS', 'IO_CVDD': 'VSS VDD CVDD', 'IO_ANA': 'VSS VDD ANA',
            'IO_CORNER': 'VSS VDD', 'IO_FILL_1': 'VSS VDD', 'IO_FILL_5': 'VSS VDD',
            'IO_IN': 'VSS VDD PAD Y', 'IO_OUT': 'VSS VDD PAD A', 'IO_BIDIR': 'VSS VDD PAD A OE Y',
        }
        ring = validate_ring(plan)
        self.assertEqual({c.master for c in ring.cells}, set(expected))
        self.assertEqual(list(LEGACY_CELLS), list(expected))
        for name, order in expected.items():
            with self.subTest(master=name):
                layout = build(name)
                spec = CELLS[name]
                self.assertEqual(cdl(layout).splitlines()[0], f'.subckt {name} {order}')
                self.assertEqual(spec.pin_order, tuple(order.split()))
                for pin, drawn in zip(spec.terminals, layout.terminals, strict=True):
                    self.assertEqual(set(pin.contacts), {port.layer for port in drawn.ports})
                bank, = spec.banks
                self.assertEqual((BANKS[bank].nominal_return_v, BANKS[bank].nominal_supply_v), (0.0, 1.0))

    def test_catalog_distinguishes_shifter_and_clamp_contracts(self):
        self.assertEqual((BANKS[Bank.CORE].nominal_supply_v, BANKS[Bank.IO].nominal_supply_v), (1.0, 1.8))
        for master in ('IO_UP', 'IO_DOWN'):
            with self.subTest(master=master):
                spec = CELLS[master]
                self.assertEqual(spec.pin_order, ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'A', 'Y'))
                self.assertTrue(spec.non_inverting)
        self.assertEqual(CELLS['IO_IN'].clamps, (
            DiodeClamp('dio_np', 'VSS', 'PAD', True), DiodeClamp('dio_pn', 'PAD', 'VDD', True),
        ))
        self.assertEqual(CELLS['IO_BIDIR_IO'].clamps, (
            DiodeClamp('dio_np', 'VSSIO', 'PAD', False), DiodeClamp('dio_pn', 'PAD', 'VDDIO', False),
        ))
        self.assertEqual(CELLS['IO_RAIL_CLAMP_IO'].clamps, (RailClampSite('VSSIO', 'VDDIO'),))

    def test_banked_analog_pads_share_plate_and_core_contact(self):
        for master, bank, ret, supply in (('IO_ANA_C', Bank.CORE, 'VSSC', 'VDDC'),
                                          ('IO_ANA_IO', Bank.IO, 'VSSIO', 'VDDIO')):
            with self.subTest(master=master):
                spec = CELLS[master]
                self.assertEqual(spec.banks, (bank,))
                self.assertEqual(spec.pin_order, (ret, supply, 'ANA'))
                self.assertEqual(spec.plate, 'ANA')
                self.assertEqual(spec.terminal('ANA').contacts, ('metal1', 'metal10'))
                self.assertEqual(spec.clamps, (DiodeClamp('dio_np', ret, 'ANA', False),
                                               DiodeClamp('dio_pn', 'ANA', supply, False)))

    def test_characterization_targets_have_no_measured_arcs(self):
        eligible = {master for master, spec in CELLS.items() if spec.timing_eligible}
        self.assertEqual(eligible, {'IO_UP', 'IO_DOWN', 'IO_IN_C', 'IO_OUT_C', 'IO_BIDIR_C',
                                    'IO_IN_IO', 'IO_OUT_IO', 'IO_BIDIR_IO'})
        self.assertFalse(any(spec.timing_measured for spec in CELLS.values()))
