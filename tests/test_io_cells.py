# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the fixed IO frame, ring placement and deterministic installation."""
from dataclasses import replace
from fractions import Fraction
from math import inf, isfinite
from pathlib import Path
import re
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from checks.io.check import fixtures
from checks.io.fixtures import (drawn, oriented, pad_rules, ring, short_core_to_ground,
                                single_supply_core_cut, supply_measurements, supply_ring)
from checks.io.spice import PAD_SPICE_HANG_SECONDS, Spice, drivers, leakage_and_clamps, receivers
from checks.io.views import check_installed_gds, moved_pin
from generators.digital.stdcells import gds
from generators.digital.stdcells.lef import box, intersection
from generators.io import resistance
from generators.io.cells import SPECS, build
from generators.io.frame import CORE_METAL, PAD_METAL, RAIL_METAL, Frame
from generators.io.logic import LOGIC_PORTS, OUTPUT_FINGERS, Mos
from generators.io.resistance import SUPPLY_PATH_LIMIT_OHM, supply_resistances
from generators.io.views import LIBRARY, cdl, install, lef, write_gds
from generators.klayout.netlist_ref import parse, parse_hierarchical


class IOCells(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frame = Frame()
        cls.cells = {name: build(name) for name in SPECS}

    def test_frame_and_grid_in_all_ring_orientations(self):
        frame = self.frame
        for name, (sites, _, pad) in SPECS.items():
            source = self.cells[name]
            self.assertEqual((source.width, source.height), (sites*frame.pitch, frame.pitch))
            for turns in range(4):
                with self.subTest(name=name, turns=turns):
                    cell = oriented(source, turns)
                    drawing = [box(r) for r in cell.rectangles + cell.pins]
                    self.assertEqual(min(r[0] for r in drawing), 0)
                    self.assertEqual(min(r[1] for r in drawing), 0)
                    self.assertEqual(max(r[2] for r in drawing), cell.width)
                    self.assertEqual(max(r[3] for r in drawing), cell.height)
                    self.assertTrue(all(value % frame.inputs.grid == 0 for r in drawing for value in r))
                    self.assertEqual(len(drawn(cell, 'pad', frame)), int(pad is not None))
                    self.assertEqual(len(drawn(cell, PAD_METAL, frame)), int(pad is not None))
            for term in source.terminals:
                for port in term.ports:
                    candidates = drawn(source, port.layer, frame)
                    self.assertTrue(any(intersection(box(port.shape), box(r)) == box(port.shape)
                                        for r in candidates), (name, term.name))
                    if port.layer == CORE_METAL:
                        self.assertEqual(port.shape.y1, 0)
                    if port.layer == PAD_METAL:
                        self.assertEqual(term.name, pad)
        with self.assertRaises(KeyError):
            build('IO_FILL_2')

    def test_fixed_frame_rail_geometry(self):
        pitch, rail = (self.frame.dbu(nm) for nm in (60_000, 2_000))
        for name, cell in self.cells.items():
            with self.subTest(name=name):
                width = 5*pitch if name == 'IO_FILL_5' else pitch
                self.assertEqual((cell.width, cell.height), (width, pitch))
                expected = {'VSS': [(0, 0, width, rail)],
                            'VDD': [(0, pitch-rail, width, pitch)]}
                if name == 'IO_CORNER':
                    expected = {'VSS': [(pitch-rail, 0, pitch, rail)],
                                'VDD': [(0, pitch-rail, pitch, pitch),
                                        (0, 0, rail, pitch)]}
                metal = {box(r) for r in drawn(cell, 'metal3', self.frame)}
                for net, bounds in expected.items():
                    pin, = (pin for pin in cell.terminals if pin.name == net)
                    self.assertCountEqual(
                        [box(port.shape) for port in pin.ports if port.layer == 'metal3'], bounds)
                    self.assertTrue(set(bounds) <= metal, f'{net}: missing metal3 rail drawing')

    def test_pad_dimensions_and_one_step_faults(self):
        frame = self.frame
        ana = self.cells['IO_ANA']
        opening, = drawn(ana, 'pad', frame)
        plate, = drawn(ana, PAD_METAL, frame)
        self.assertEqual((opening.x2-opening.x1, opening.y2-opening.y1), (frame.opening,)*2)
        self.assertEqual((opening.x1-plate.x1, opening.y1-plate.y1,
                          plate.x2-opening.x2, plate.y2-opening.y2), (frame.enclosure,)*4)
        self.assertGreaterEqual(frame.pitch-frame.opening, frame.opening_space)
        cases = {name: cell for name, cell, _ in pad_rules(ana)}
        small, = drawn(cases['opening-short'], 'pad', frame)
        shallow, = drawn(cases['enclosure-short'], PAD_METAL, frame)
        self.assertEqual(opening.x2-small.x2, frame.inputs.grid)
        self.assertEqual(plate.x2-shallow.x2, frame.inputs.grid)
        for name, gap in (('spacing-exact', frame.opening_space),
                          ('spacing-short', frame.opening_space-frame.inputs.grid)):
            first, second = drawn(cases[name], 'pad', frame)
            self.assertEqual(second.x1-first.x2, gap)

    def test_supply_pad_resistance_and_single_cut_control(self):
        readme = Path(__file__).resolve().parents[1] / 'generators/io/README.md'
        text = readme.read_text(encoding='utf-8')
        for name in ('IO_VDD', 'IO_VSS', 'IO_CVDD', 'IO_CVSS'):
            with self.subTest(name=name):
                cell = self.cells[name]
                nominal = supply_measurements(cell)
                ring_pad = name in ('IO_VDD', 'IO_VSS')
                self.assertEqual(set(nominal), {'core', 'rail'} if ring_pad else {'core', 'VSS', 'VDD'})
                for port, resistance in nominal.items():
                    if port in ('VSS', 'VDD'):
                        self.assertEqual(resistance, inf)
                    else:
                        self.assertGreater(resistance, 0)
                        self.assertLessEqual(resistance, SUPPLY_PATH_LIMIT_OHM)
                rail = f"{nominal['rail']:.2f}" if ring_pad else 'Isolated'
                self.assertIn(f"| `{name}` | {nominal['core']:.2f} | {rail} |", text)
                control = supply_measurements(single_supply_core_cut(cell, self.frame))
                self.assertTrue(isfinite(control['core']))
                self.assertGreater(control['core'], SUPPLY_PATH_LIMIT_OHM)
                if ring_pad:
                    self.assertAlmostEqual(control['rail'], nominal['rail'])

    def test_supply_pad_resistance_mesh_converges(self):
        for name in ('IO_VDD', 'IO_VSS', 'IO_CVDD', 'IO_CVSS'):
            cell = self.cells[name]
            nominal = supply_measurements(cell)
            with patch.multiple(resistance, MAX_TILE_NM=resistance.MAX_TILE_NM // 2,
                                CORE_MAX_TILE_NM=resistance.CORE_MAX_TILE_NM // 2):
                finer = supply_measurements(cell)
            for port in nominal:
                with self.subTest(name=name, port=port):
                    self.assertAlmostEqual(nominal[port], finer[port], delta=.01)

    def test_supply_pad_resistance_is_stable_with_unconnected_metal(self):
        cell = self.cells['IO_VDD']
        frame = self.frame
        metal = drawn(cell, CORE_METAL, frame)[0]
        extra = replace(metal, x1=frame.dbu(5_000), x2=frame.dbu(5_500),
                        y1=frame.dbu(2_750), y2=frame.dbu(3_000))
        changed = replace(cell, rectangles=cell.rectangles + (extra,))
        self.assertAlmostEqual(supply_resistances(cell)['core'],
                               supply_resistances(changed)['core'], delta=.01)

    def test_supply_pad_rejects_overlapping_via_cuts(self):
        cell = self.cells['IO_VDD']
        cut = drawn(cell, 'via1', self.frame)[-1]
        grid = int(self.frame.inputs.grid)
        shifted = replace(cut, x1=cut.x1 + grid, x2=cut.x2 + grid)
        for overlap in (cut, shifted):
            with self.subTest(overlap=box(overlap)):
                changed = replace(cell, rectangles=cell.rectangles + (overlap,))
                with self.assertRaisesRegex(ValueError, 'Overlapping supply pad cuts on via1'):
                    supply_resistances(changed)

    def test_supply_pad_resistance_detects_metal1_neck(self):
        cell = self.cells['IO_VDD']
        frame = self.frame
        pin, = (p for p in cell.terminals if p.name == 'VDD')
        core, = (port.shape for port in pin.ports if port.layer == CORE_METAL)
        strip, = (r for r in drawn(cell, CORE_METAL, frame)
                  if (r.x1, r.y1, r.x2) == (core.x1, core.y1, core.x2))
        neck_end = frame.dbu(3_000)
        center = (core.x1 + core.x2) // 2
        bottom = replace(strip, y2=core.y2)
        top = replace(strip, y1=neck_end)
        neck = replace(strip, x1=center, x2=center + frame.rule_dbu('width', CORE_METAL),
                       y1=core.y2, y2=neck_end)
        fault = replace(cell, rectangles=tuple(r for r in cell.rectangles if r != strip)
                        + (bottom, neck, top))
        control = supply_resistances(fault)
        self.assertTrue(isfinite(control['core']))
        self.assertGreater(control['core'], SUPPLY_PATH_LIMIT_OHM)
        self.assertAlmostEqual(control['rail'], supply_resistances(cell)['rail'])

    def test_ring_size_placements_and_device_nets(self):
        layout, spice, placements = ring(self.cells)
        self.assertEqual((layout.width, layout.height), (self.frame.pitch*11,)*2)
        self.assertEqual(len(drawn(layout, 'pad', self.frame)), 12)
        plain = {'IO_VDD', 'IO_VSS', 'IO_ANA', 'IO_CORNER', 'IO_FILL_1', 'IO_FILL_5'}
        self.assertEqual(set(placements), {(turns, cell) for turns in range(4) for cell in plain})
        self.assertEqual(len(placements), 24)
        definitions = ''.join(cdl(cell) for cell in self.cells.values())
        spec, ignored = parse_hierarchical(definitions+spice, layout.name)
        self.assertEqual(ignored, [])
        self.assertEqual({tuple(net) for net in spec['expected_nets']},
                         {(label[2],) for label in layout.labels})
        clamps = {(d['device'], d['terminals']['A'], d['terminals']['K']) for d in spec['devices']}
        self.assertEqual(len(spec['devices']), 8)
        self.assertEqual(clamps, {(kind, a, k) for ana in ('ANA_0', 'ANA_90', 'ANA_180', 'ANA_270')
                                  for kind, a, k in (('dio_np', 'VSS', ana), ('dio_pn', ana, 'VDD'))})

    def test_core_supply_ports_and_ring(self):
        for net, use in (('CVDD', 'POWER'), ('CVSS', 'GROUND')):
            cell = self.cells[f'IO_{net}']
            self.assertEqual({pin.name: {p.layer for p in pin.ports} for pin in cell.terminals},
                             {'VSS': {RAIL_METAL}, 'VDD': {RAIL_METAL}, net: {CORE_METAL, PAD_METAL}})
            self.assertIn(f'  PIN {net}\n    DIRECTION INOUT ;\n    USE {use} ;', lef((cell,)))
            opening, = drawn(cell, 'pad', self.frame)
            plate, = drawn(cell, PAD_METAL, self.frame)
            self.assertEqual(box(opening), self.frame.opening_box)
            self.assertEqual(box(plate), self.frame.plate_box)
            self.assertEqual(cdl(cell).splitlines()[0], f'.subckt IO_{net} VSS VDD {net}')

        layout, circuit, placements = supply_ring(self.cells)
        self.assertCountEqual([name for _, name in placements], ['IO_CORNER']*4 +
                              ['IO_VSS', 'IO_VDD', 'IO_CVSS', 'IO_CVDD'])
        definitions = ''.join(cdl(cell) for cell in self.cells.values())
        spec, ignored = parse_hierarchical(definitions+circuit, layout.name)
        self.assertEqual(ignored, [])
        supplies = ('VSS', 'VDD', 'CVSS', 'CVDD')
        self.assertCountEqual(spec['expected_nets'], [[net] for net in supplies])
        plate_layer = self.frame.inputs.layers[PAD_METAL]['gds_layer']
        self.assertCountEqual([net for layer, _, net, _, _ in layout.labels if layer == plate_layer],
                              supplies)
        shorted = short_core_to_ground(self.cells['IO_CVSS'], self.frame)
        paths = supply_measurements(shorted)
        self.assertTrue(0 < paths['VSS'] < inf)
        self.assertEqual(paths['VDD'], inf)

    def test_netlist_matches_drawn_diode_dimensions(self):
        cell = self.cells['IO_ANA']
        spec, ignored = parse(cdl(cell), cell.name)
        self.assertFalse(ignored)
        active = drawn(cell, 'active', self.frame)
        for device in spec['devices']:
            low = device['device'] == 'dio_np'
            same_well = (r for r in active if (r.x1 < self.frame.core_x['ANA']) == low)
            junction = max(same_well, key=lambda r: (r.x2-r.x1)*(r.y2-r.y1))
            self.assertEqual(device['parameters'],
                             {'W': (junction.x2-junction.x1)*self.frame.inputs.dbu_nm,
                              'L': (junction.y2-junction.y1)*self.frame.inputs.dbu_nm})
            self.assertEqual(device['terminals'], {'A': 'VSS', 'K': 'ANA'} if low
                             else {'A': 'ANA', 'K': 'VDD'})

    def test_mixed_ring_cell_placement_and_flattened_labels(self):
        layout, spice, placements = ring(self.cells, logic=True)
        self.assertEqual((layout.width, layout.height), (self.frame.pitch*12,)*2)
        self.assertEqual(len(drawn(layout, 'pad', self.frame)), 16)
        for name in LOGIC_PORTS:
            self.assertEqual([turn for turn, cell in placements if cell == name], list(range(4)))
        self.assertTrue({'IO_ANA', 'IO_VSS', 'IO_VDD'} <= {cell for _, cell in placements})
        definitions = ''.join(cdl(cell) for cell in self.cells.values())
        spec, ignored = parse_hierarchical(definitions+spice, layout.name)
        self.assertEqual(ignored, [])
        self.assertCountEqual(spec['expected_nets'], [[label[2]] for label in layout.labels])

    def test_logic_port_and_driver_contracts(self):
        for name, pins in LOGIC_PORTS.items():
            cell = self.cells[name]
            self.assertEqual([pin.name for pin in cell.terminals], ['VSS', 'VDD', *pins])
            spec, ignored = parse(cdl(cell), name)
            self.assertEqual(ignored, [])
            self.assertCountEqual(spec['expected_nets'], [[label[2]] for label in cell.labels])
            self.assertEqual(len(spec['devices']), len(cell.devices))
            self.assertEqual({d['device'] for d in spec['devices']},
                             {'dio_np', 'dio_pn', 'nfet_core', 'pfet_core'})
            for d in spec['devices']:
                if d['device'] in ('nfet_core', 'pfet_core'):
                    self.assertEqual(d['terminals']['B'], 'VSS' if d['device'] == 'nfet_core' else 'VDD')
                    self.assertTrue(115 <= d['parameters']['W'] <= 250)
            outputs = [d for d in spec['devices'] if d['name'].upper().startswith('MDRIVER_')]
            self.assertEqual(len(outputs), 0 if name == 'IO_IN' else 2)
            for d in outputs:
                self.assertEqual(d['parameters']['NF'], OUTPUT_FINGERS)
                self.assertEqual(d['terminals']['D'], 'PAD')
                self.assertEqual(d['terminals']['S'], d['terminals']['B'])
        nominal = self.cells['IO_BIDIR']
        smaller = build('IO_BIDIR', _logic_fault='missing_output_finger')
        expected, = (d for d in nominal.devices if isinstance(d, Mos) and d.name == 'DRIVER_N')
        changed, = (d for d in smaller.devices if isinstance(d, Mos) and d.name == 'DRIVER_N')
        self.assertEqual(changed.fingers, expected.fingers - 1)
        self.assertEqual({d for d in smaller.devices} - {changed}, set(nominal.devices) - {expected})

    def test_receiver_dc_grid(self):
        pad = tuple(i/200 for i in range(201))
        time = (0, 1, 1.1, 4.1, 4.2, 7)
        edges = (0, 0, 1, 1, 0, 0)
        spice = Mock()
        spice.run.return_value = (pad, pad, pad)
        spice.transient.return_value = (time, edges, edges, edges)
        expected = dict(threshold_v=.5, delay_rise_ns=0, delay_fall_ns=0)
        self.assertEqual(receivers(spice), {'IO_IN': expected, 'IO_BIDIR': expected})

        for index, voltage in ((100, pad[99]), (0, .001)):
            with self.subTest(index=index, voltage=voltage):
                faulty_pad = list(pad)
                faulty_pad[index] = voltage
                spice.run.return_value = (faulty_pad, pad, pad)
                spice.transient.reset_mock()
                with self.assertRaisesRegex(AssertionError, rf'Receiver DC grid: sample {index}\b'):
                    receivers(spice)
                spice.transient.assert_not_called()

    def test_pad_transient_scale(self):
        def command_stub(argv, log, *, cwd, timeout, fresh):
            self.assertEqual(timeout, PAD_SPICE_HANG_SECONDS)
            self.assertEqual(fresh, (cwd/'pad-transient.dat',))
            (cwd/'pad-transient.dat').write_text(f'{scale} v(pad)\n0 0\n1e-11 1\n')
            return Mock(stdout='', stderr='')

        with (tempfile.TemporaryDirectory() as folder,
              patch('checks.io.spice.guarded_spice_command', side_effect=command_stub)):
            work = Path(folder)
            spice = Spice(work, work, 'tt', '')
            scale = 'time'
            self.assertEqual(spice.transient('pad-transient', '', .01, ('v(pad)',)),
                             ((0, .01), (0, 1)))
            scale = 'frequency'
            with self.assertRaisesRegex(AssertionError, r"^pad-transient: expected transient scale 'time'"):
                spice.transient('pad-transient', '', .01, ('v(pad)',))

    def test_pad_operating_point_rows(self):
        time = (0, 1, 1.1, 26.1, 26.2, 55)
        edges = (0, 0, 1, 1, 0, 0)

        def driver_levels(spice):
            return {pad: (levels['vol_v'], levels['voh_v']) for pad, levels in drivers(spice).items()}

        def command_stub(argv, log, *, cwd, timeout, fresh):
            self.assertEqual(timeout, PAD_SPICE_HANG_SECONDS)
            deck = (cwd/argv[-1]).read_text().splitlines()
            self.assertIn('op', deck)
            wrdata = next(line for line in deck if line.startswith('wrdata '))
            _, data, *signals = wrdata.split()
            self.assertEqual(data, f'{name}.dat')
            self.assertEqual(fresh, (cwd/data,))
            rows = [' '.join(('v(vdd)', *signals))]
            rows.extend(' '.join(map(str, row)) for row in table)
            (cwd/data).write_text('\n'.join(rows) + '\n')
            return Mock(stdout='', stderr='')

        expected_clamps = {
            'below': dict(pad_v=-.48, source_a=-2e-6, diode_a=2e-9),
            'above': dict(pad_v=1.47, source_a=3e-6, diode_a=3e-9),
        }
        cases = (
            ('driver-levels', driver_levels, (1, .01, .99, .02, .98),
             {'IO_OUT': (.01, .99), 'IO_BIDIR': (.02, .98)}),
            ('pad-currents', leakage_and_clamps,
             (1, 1e-9, -2e-9, 3e-9, -4e-9) + (-.48, 2e-6, 2e-9, 1.47, -3e-6, 3e-9)*3,
             (dict(a0_pad0_a=-1e-9, a0_pad1_a=2e-9, a1_pad0_a=-3e-9, a1_pad1_a=4e-9),
              dict.fromkeys(('IO_IN', 'IO_OUT', 'IO_BIDIR'), expected_clamps))),
        )
        with (tempfile.TemporaryDirectory() as folder,
              patch('checks.io.spice.guarded_spice_command', side_effect=command_stub)):
            work = Path(folder)
            spice = Spice(work, work, 'ss', '')
            with patch.object(spice, 'transient', return_value=(time, edges, edges, edges)):
                for name, measure, nominal, expected in cases:
                    conflicting = (nominal[0], *reversed(nominal[1:]))
                    for table in ((nominal,), (), (nominal, conflicting)):
                        with self.subTest(bench=name, rows=len(table)):
                            if len(table) == 1:
                                self.assertEqual(measure(spice), expected)
                            else:
                                diagnostic = f'{name}: expected one operating-point data row, got {len(table)}'
                                with self.assertRaisesRegex(AssertionError, f'^{diagnostic}$'):
                                    measure(spice)

    def test_stale_installed_gds_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            library = install(out)
            check_installed_gds(out, library, self.cells)
            write_gds(oriented(self.cells['IO_ANA'], 2), library/'gds/IO_ANA.gds')
            with self.assertRaisesRegex(AssertionError, 'IO_ANA: installed GDS differs'):
                fixtures(out, library, self.cells)

    def assert_gds_library_name(self, data):
        offset = struct.unpack_from('>H', data)[0]
        offset += struct.unpack_from('>H', data, offset)[0]
        length, tag, datatype = struct.unpack_from('>HBB', data, offset)
        self.assertEqual((tag, datatype), (2, 6))
        self.assertEqual(data[offset+4:offset+length], b'zpdk45_io\0', 'Wrong GDS library name')

    def test_deterministic_install_and_lef_control(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            first, second = install(base/'first'), install(base/'second')
            inventory = {f'{kind}/{name}.{kind}' for kind in ('gds','lef','cdl') for name in self.cells}
            inventory.update({'README.md', 'README.logic.md',
                              f'lef/{LIBRARY}.lef', f'cdl/{LIBRARY}.cdl',
                              f'verilog/{LIBRARY}.v'})
            inventory.update(f'verilog/{name}.v' for name in LOGIC_PORTS)
            self.assertEqual({p.relative_to(first).as_posix() for p in first.rglob('*') if p.is_file()},
                             inventory)
            for name in inventory:
                with self.subTest(view=name):
                    data = (first/name).read_bytes()
                    self.assertEqual(data, (second/name).read_bytes())
                    if name.startswith('gds/'):
                        self.assert_gds_library_name(data)
            with self.assertRaisesRegex(AssertionError, 'Wrong GDS library name'):
                self.assert_gds_library_name(gds.encode(self.cells['IO_ANA']))
            original = (first/f'lef/{LIBRARY}.lef').read_text()
            self.assertEqual(original, lef(self.cells.values()))
            broken = moved_pin(original, self.frame)
            old, new = original.splitlines(), broken.splitlines()
            self.assertEqual(len(old), len(new))
            (before, after), = ((a, b) for a, b in zip(old, new, strict=True) if a != b)
            def coords(rect):
                return list(map(Fraction, re.fullmatch(r'\s+RECT (.*?) ;', rect)[1].split()))
            delta = [x-y for x,y in zip(coords(after), coords(before), strict=True)]
            step = self.frame.inputs.grid*self.frame.inputs.dbu_nm/1000
            self.assertEqual(delta, [step, 0, step, 0])
