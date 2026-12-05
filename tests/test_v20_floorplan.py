# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the floorplan contracts and the pinned KLayout routing harness."""
from dataclasses import replace
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
import tempfile
import unittest

from checks.common import BUILD
from checks.top.v20_floorplan_check import (CONTROLS, connectivity, native_drc, read_gds, require_clean_connectivity,
                                          run)
from generators.io.frame import Frame
from generators.top.routing import Routing
from generators.top.v20_floorplan import (ANALOG, CORE, IO, LDO_INPUT, METALS, Pad, Wire,
                                          audit, default_floorplan, emit, gds_layer, write_gds)


class FloorplanTests(unittest.TestCase):
    def setUp(self):
        self.plan = default_floorplan()
        self.frame = Frame()

    def test_geometry_requires_grid_and_strict_ring_clearance(self):
        ldo, *others = self.plan.macros
        x1, y1, x2, y2 = ldo.bbox_dbu
        for box, diagnostic in (
            ((x1+1, y1, x2, y2), 'manufacturing grid'),
            ((self.frame.pitch+ldo.halo_dbu, y1, x2, y2), 'strictly inside'),
        ):
            with self.subTest(box=box), self.assertRaisesRegex(ValueError, diagnostic):
                audit(replace(self.plan, macros=(replace(ldo, bbox_dbu=box), *others)))

    def test_ring_cannot_join_banks_without_a_break(self):
        ring = self.plan.pad_ring
        north, east, south, west = ring.sides
        east = tuple(replace(p, cell='IO_FILL_1_CORE') if p.instance == 'break_e' else p for p in east)
        with self.assertRaisesRegex(ValueError, 'one breaker in each bank direction'):
            audit(replace(self.plan, pad_ring=replace(ring, sides=(north, east, south, west))))

    def test_rejects_shifter_bypass(self):
        buses = self.plan.inter_macro_buses
        controls = next(bus for bus in buses if bus.name == 'io_controls')
        wires = (Wire('start_direct', 'pad_start.Y', ('controller.start',)), *controls.wires[2:])
        ring = self.plan.pad_ring
        bypassed = replace(self.plan, pad_ring=replace(
            ring, shifters=tuple(s for s in ring.shifters if s.instance != 'shift_start')),
            inter_macro_buses=tuple(replace(bus, wires=wires) if bus == controls else bus for bus in buses))
        with self.assertRaisesRegex(ValueError, 'require an explicit IO_UP/IO_DOWN'):
            audit(bypassed)

    def test_power_graph_supports_dedicated_ldo_input(self):
        ring = self.plan.pad_ring
        north, *sides = ring.sides
        north = (*north[:-1], Pad('vin_pad', 'IO_AUX_CORE', LDO_INPUT))
        power = self.plan.power_domains
        bindings = tuple((pin, LDO_INPUT if pin == 'ldo.VIN' else rail) for pin, rail in power.bindings)
        dedicated = replace(self.plan, pad_ring=replace(ring, sides=(north, *sides)),
                            power_domains=replace(power, rails=(*power.rails, (LDO_INPUT, 1.0)),
                                                  bindings=(*bindings, ('vin_pad.AUX', LDO_INPUT))))
        self.assertEqual(audit(dedicated)[LDO_INPUT], ['ldo.VIN', 'vin_pad.AUX'])
        bad = replace(dedicated, power_domains=replace(dedicated.power_domains, ties=(
            ('vin_pad.AUX', 'ldo.FB'), ('ldo.VIN', IO))))
        with self.assertRaisesRegex(ValueError, 'Power domain short'):
            audit(bad)
        self.assertIn('ldo.VIN', audit(self.plan)[CORE])

    def test_ldo_decoupling_limits(self):
        spec = self.plan.analog_decoupling_spec
        for esr in (0.25, 5.0):
            with self.subTest(esr=esr):
                valid = replace(self.plan, analog_decoupling_spec=replace(spec, esr_ohm=esr))
                self.assertIn('ldo.FB', audit(valid)[ANALOG])
        for esr in (0.249, 5.001, float('nan'), float('inf')):
            with self.subTest(esr=esr), self.assertRaisesRegex(ValueError, 'ESR'):
                audit(replace(self.plan, analog_decoupling_spec=replace(spec, esr_ohm=esr)))
        for cout in (199.999, float('nan'), float('inf')):
            with self.subTest(cout=cout), self.assertRaisesRegex(ValueError, 'Cout >= 200 pF'):
                audit(replace(self.plan, analog_decoupling_spec=replace(spec, cout_pf=cout)))

    def test_rejects_same_net_via_stacks_below_minimum_spacing(self):
        ldo, *others = self.plan.macros
        x, y = next(pin.offset_dbu for pin in ldo.access if pin.pin == 'VOUT')
        close_pins = tuple(replace(pin, offset_dbu=(x, y+int(self.frame.inputs.grid))) if pin.pin == 'FB' else pin
                           for pin in ldo.access)
        plan = replace(self.plan, macros=(replace(ldo, access=close_pins), *others))
        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            out = Path(directory)/'refused'
            with self.assertRaisesRegex(ValueError, r'VDD_ANALOG: no clear route from ldo\.VOUT to ldo\.FB'):
                emit(plan, out)
            self.assertFalse(out.exists())

    def test_emitted_manifest_is_deterministic(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            work = Path(directory)
            first = emit(self.plan, work/'first')
            second = emit(self.plan, work/'second')
            self.assertEqual(first, second)
            self.assertEqual((work/'first/floorplan.json').read_bytes(),
                             (work/'second/floorplan.json').read_bytes())
            gds = (work/'first/floorplan.gds').read_bytes()
            self.assertEqual(gds, (work/'second/floorplan.gds').read_bytes())
            self.assertEqual(first['gds_sha256'], sha256(gds).hexdigest())
            self.assertEqual(set(first['wire_length_dbu_by_layer']), set(METALS))
            self.assertTrue(all(length > 0 for length in first['wire_length_dbu_by_layer'].values()))
            self.assertEqual(set(first['via_counts']), {f'via{i}' for i in range(4, 10)})


class NativeFloorplanTests(unittest.TestCase):
    def test_routes_same_net_via_stacks_with_legal_diagonal_spacing(self):
        plan = default_floorplan()
        ldo, *others = plan.macros
        x, y = next(pin.offset_dbu for pin in ldo.access if pin.pin == 'VOUT')
        # The via9 gaps on both axes are 1755 DBU, but the corner distance exceeds 1760 DBU.
        offsets = {'VOUT': (x, y), 'FB': (x+3355, y+3355)}
        access = tuple(replace(pin, metal='metal10', offset_dbu=offsets[pin.pin]) if pin.pin in offsets else pin
                       for pin in ldo.access)
        buses = tuple(replace(bus, horizontal='metal7', vertical='metal8') if bus.name == 'regulated_supply'
                      else bus for bus in plan.inter_macro_buses)
        plan = replace(plan, macros=(replace(ldo, access=access), *others), inter_macro_buses=buses)

        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            work = Path(directory)
            record = emit(plan, work)
            gds = work/'floorplan.gds'
            self.assertEqual(native_drc(gds, work)['non_density'], {})
            result = connectivity(gds, record)
        self.assertEqual(result['expected_pairs'], 26)
        self.assertEqual(result['matched_pairs'], 26)
        require_clean_connectivity(result)

    def test_pinned_drc_connectivity_and_five_controls(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            result = run(Path(directory))
        self.assertEqual(result['die_um'], [480.0, 480.0])
        self.assertEqual(result['drc']['non_density'], {})
        self.assertEqual(tuple(result['controls']), CONTROLS)
        self.assertEqual(result['controls']['metal6_spacing'], {'METAL6.2': 1})
        self.assertEqual(result['controls']['open_address_via'][2], 'sram.A[0]')
        self.assertEqual(result['connectivity']['matched_pairs'], 26)
        require_clean_connectivity(result['connectivity'])

    def test_polygon_connectivity_detects_a_bridge(self):
        import klayout.db as db

        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            work = Path(directory)
            record = emit(default_floorplan(), work)
            frame = Frame()
            layout = read_gds(work/'floorplan.gds', frame.inputs)
            x = frame.dbu(255_000)
            addresses = ('sram_address_0', 'sram_address_1')
            ys = []
            for address in addresses:
                branch, = record['paths'][address]
                y, = (a[1] for (a, b), layer in zip(pairwise(branch['points_dbu']),
                                                   branch['layers'], strict=True)
                      if layer == 'metal6' and min(a[0], b[0]) < x < max(a[0], b[0]))
                ys.append(y)
            width = int(frame.inputs.value('width', 'metal6'))
            shapes = layout.top_cell().shapes(gds_layer(layout, frame.inputs, 'metal6'))
            shapes.insert(db.Box(x, min(ys), x+width, max(ys)))
            fault = work/'address_bridge.gds'
            write_gds(layout, fault)
            result = connectivity(fault, record)
        self.assertEqual(result['opens'], [])
        self.assertEqual(result['shorts'], [list(addresses)])
        with self.assertRaisesRegex(AssertionError, 'connectivity mismatch'):
            require_clean_connectivity(result)

    def test_polygon_connectivity_rejects_a_drc_clean_metal3_via3_bridge(self):
        import klayout.db as db

        BUILD.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            work = Path(directory)
            record = emit(default_floorplan(), work)
            tech = Frame().inputs
            layout = read_gds(work/'floorplan.gds', tech)
            pins = [record['pins'][f'sram.A[{bit}]'] for bit in range(2)]
            bridge = Routing(tech, record['die_dbu'])
            bridge.path('bridge', [pin['point_dbu'] for pin in pins], ('metal3',), [pin['layer'] for pin in pins])
            for layer, box in bridge.geometry['bridge']:
                layout.top_cell().shapes(gds_layer(layout, tech, layer)).insert(db.Box(*box))
            fault = work/'metal3_address_bridge.gds'
            write_gds(layout, fault)
            self.assertEqual(native_drc(fault, work)['non_density'], {})
            result = connectivity(fault, record)
        self.assertEqual(result['matched_pairs'], 26)
        self.assertEqual(result['opens'], [])
        self.assertEqual(result['shorts'], [['sram_address_0', 'sram_address_1']])
        with self.assertRaisesRegex(AssertionError, 'connectivity mismatch'):
            require_clean_connectivity(result)
