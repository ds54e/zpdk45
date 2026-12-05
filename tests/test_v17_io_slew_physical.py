# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Converter-private IO layout, exact device inventory, and fault controls."""

from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
from tempfile import mkdtemp
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.mixed import dual_domain_die_lvs as native
from examples.mixed.converter import dual_domain_die as die
from examples.mixed.converter import dual_domain_pex as pex
from examples.mixed.converter import io_slew_cells as io
from generators.io import active
from generators.io.active_layout import Routing
from generators.io.frame import CORE_METAL, PAD_METAL, PITCH_NM, RAIL_METAL, Frame
from generators.klayout.netlist_ref import parse
from tools import v17_converter_closure as closure
from tools import zpdk45_drc


INVENTORIES = {
    'IO_UP': dict(nfet_core=2, pfet_core=2, nfet_thkox=5, pfet_thkox=3, res_poly=178),
    'IO_OUT_IO': dict(nfet_thkox=3, pfet_thkox=3, res_poly=78, dio_np=1, dio_pn=1),
    'IO_IN_IO': dict(nfet_thkox=2, pfet_thkox=2, res_poly=66, dio_np=1, dio_pn=1),
}


class SlewContract(unittest.TestCase):
    def test_inventory_and_pin_compatibility(self):
        for name, inventory in INVENTORIES.items():
            with self.subTest(cell=name):
                spec, _ = parse(io.cards(name), name)
                self.assertEqual(Counter(d['device'] for d in spec['devices']), inventory)
                self.assertEqual(io.inventory(name), inventory)
                stock = active.master(name)
                cell = io.master(name)
                self.assertEqual(cell.terminals, stock.terminals)
                if name != 'IO_UP':
                    self.assertEqual((cell.width, cell.height), (Frame().dbu(PITCH_NM),) * 2)
                    clamps = {d['device']: d['terminals'] for d in spec['devices'] if d['device'].startswith('dio_')}
                    self.assertEqual(clamps, dict(dio_np={'A': 'VSSIO', 'K': 'PAD'},
                                                  dio_pn={'A': 'PAD', 'K': 'VDDIO'}))
                    frame = Frame()
                    polyres = frame.inputs.layers['polyres']['gds_layer']
                    bodies = [r for r in cell.rectangles if r.layer == polyres]
                    self.assertEqual(len(bodies), inventory['res_poly'])
                    self.assertTrue(all(0 < r.x1 < r.x2 < cell.width and 0 < r.y1 < r.y2 < cell.height
                                        for r in bodies))
                    plate = frame.inputs.rectangle(PAD_METAL, frame.plate_box)
                    self.assertIn(plate, cell.rectangles)
                    for rail in ('VSS', 'VDD'):
                        for box in frame.rail_boxes(rail, frame.pitch):
                            self.assertIn(frame.inputs.rectangle(RAIL_METAL, box), cell.rectangles)

    def test_series_chains_preserve_topology_and_total_length(self):
        for name in io.NAMES:
            _, targets, _ = io.topology(name)
            _, chains = io.circuit(name)
            self.assertEqual(len(targets), len(chains))
            for target, chain in zip(targets, chains, strict=True):
                self.assertEqual((chain[0].nets[0], chain[-1].nets[1]), (target[0].nets[0], target[-1].nets[1]))
                self.assertEqual(sum(d.length for d in chain), sum(r.length for r in target))
                self.assertTrue(all(d.width >= 100 and 0 < d.length <= 44_000 for d in chain))
                self.assertEqual([d.nets[0] for d in chain[1:]], [d.nets[1] for d in chain[:-1]])

    def test_segment_requires_positive_inputs_and_legal_body_lengths(self):
        for length, grid in ((-200_000, 5), (500, 0), (500, -5), (500, 500), (500, 5), (995, 5)):
            with self.subTest(length=length, grid=grid), self.assertRaises(ValueError):
                io.segment(io.poly('Boundary', 'A', 'B', length), io.MAX_SEGMENT_NM, grid)
        segments = io.segment(io.poly('Boundary', 'A', 'B', 1000), io.MAX_SEGMENT_NM, 5)
        self.assertEqual([segment.length for segment in segments], [500, 500])

    def test_conditioned_leaf_rejects_junction_overrides(self):
        name = 'IO_UP'
        cdl = io.cards(name)
        _, pins, reference = pex.definitions(cdl)[name.lower()]
        body = []
        for instance, *words in reference:
            if instance.startswith('M'):
                words[4] += '_x'
            else:
                instance = instance[1:]
            body.append(['X_' + instance, *words])
        body += [['Rinput', 'A', 'input_wire', '1'], ['Cinput', 'A', 'VSSC', '1e-15']]
        target = next(row for row in body if row[0] == 'X_MInputBarN')
        target[2] = 'input_wire'
        pex.audit_io_leaf((name, pins, body), name, cdl)
        overrides = ('AS=1e-12', 'AD=1e-12', 'PS=4e-6', 'PD=4e-6')
        for added in (*((token,) for token in overrides), overrides):
            with self.subTest(added=added), self.assertRaisesRegex(pex.PhysicalError, 'parameters differ'):
                altered = [row + list(added) if row is target else row for row in body]
                pex.audit_io_leaf((name, pins, altered), name, cdl)

    def test_driver_slew_and_supply_ballast(self):
        driver, chains = io.circuit('IO_OUT_IO')
        legs = {(chain[0].nets[0], chain[-1].nets[-1]): sum(d.length for d in chain) for chain in chains}
        self.assertEqual(legs['PAD_INT', 'PAD'], 46_000)
        self.assertEqual(legs['VDDIO', 'DRIVE_VDD'], 1000)
        for device in driver.devices:
            if device.model == 'pfet_thkox':
                self.assertEqual(device.nets[2:], ('DRIVE_VDD', 'DRIVE_VDD'))

    def test_receiver_supply_ballast_and_output_bias(self):
        receiver, chains = io.circuit('IO_IN_IO')
        legs = {(chain[0].nets[0], chain[-1].nets[-1]): sum(d.length for d in chain) for chain in chains}
        self.assertEqual(legs['VDDIO', 'RECEIVE_VDD'], 1000)
        self.assertEqual(legs['Y', 'VSSIO'], 800_000)
        self.assertEqual(legs['Y', 'RECEIVE_VDD'], 320_000)
        for device in receiver.devices:
            if device.model == 'pfet_thkox':
                self.assertEqual(device.nets[2:], ('RECEIVE_VDD', 'RECEIVE_VDD'))

    def test_up_shifter_output_has_no_bias_leg(self):
        _, chains = io.circuit('IO_UP')
        self.assertFalse(any('Y' in device.nets for chain in chains for device in chain))

    def test_out_of_contract_geometry_fails_before_tools(self):
        frame = Frame()
        route = Routing(frame, [])
        schematic, _ = io.circuit('IO_OUT_IO')
        mos = next(d for d in schematic.devices if d.model == 'nfet_thkox')
        for bad in (replace(mos, width=0), io.poly('TooLong', 'A', 'B', 200_005)):
            with self.subTest(device=bad.name), self.assertRaises(ValueError):
                io._device_geometry(bad, frame)
        self.assertEqual(route.shapes, [])

    def test_unsegmented_pad_resistor_is_rejected(self):
        frame = Frame()
        route = Routing(frame, [])
        with self.assertRaisesRegex(ValueError, 'cell-width allocation'):
            io.poly_stacks(route, ((io.poly('Straight', 'A', 'PAD', 200_000),),), x=frame.dbu(5000),
                           y=frame.dbu(30_000), edge=frame.dbu(io.PAD_ACTIVE_EDGE_NM),
                           lanes=(frame.dbu(16_000), frame.dbu(21_000)), separation=frame.dbu(440))
        self.assertEqual(route.shapes, [])

    def test_frozen_envelope_refuses_all_three_changes(self):
        conditions = closure.bench.Conditions()
        thick = (die.DEFAULT_PDK/closure.THICK_MODEL).read_bytes()
        files = {closure.THICK_MODEL: closure.Capture.from_bytes(thick)}
        with patch.object(closure.bench, 'pinned_ngspice') as simulator:
            changes = (
                ('temperature', replace(conditions, temp=85), thick),
                ('supply', replace(conditions, v_io=1.80005), thick),
                ('model_digest', conditions, files[closure.THICK_MODEL].data + b' '),
            )
            for probe, config, model in changes:
                with self.subTest(probe=probe):
                    result = closure.reject('invalid_envelope', probe, lambda: closure.envelope(config, model))
                    self.assertEqual(result['status'], 2)
            simulator.assert_not_called()


class NativeSlewCells(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'build').mkdir(exist_ok=True)
        cls.work = Path(mkdtemp(dir=ROOT/'build', prefix='test-io-slew-'))
        active.install(cls.work)
        io.install(cls.work)
        cls.library = cls.work/'libs.ref'/active.LIBRARY

    def files(self, name):
        return tuple(self.library/view/f'{name}.{view}' for view in ('gds', 'cdl'))

    def lvs(self, name, gds, cdl, label, expected):
        report = self.work/f'{label}.lvsdb'
        result = native.native('lvs', self.work, label, [
            '--layout', gds, '--mixed-netlist', cdl, '--cell', name, '--report', report,
        ])
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        verdict = 'mismatch' if expected else 'match'
        self.assertTrue(result.stdout.startswith(f'LVS: {verdict} '), result.stdout)
        return report

    def test_standalone_drc_lvs(self):
        import klayout.db as db

        for name, inventory in INVENTORIES.items():
            with self.subTest(cell=name):
                gds, cdl = self.files(name)
                self.assertEqual(native.run_drc(self.work, name, gds, *zpdk45_drc.deck(self.work))['non_density'], 0)
                database = db.LayoutVsSchematic()
                database.read(str(self.lvs(name, gds, cdl, f'{name}-lvs', 0)))
                cell = database.netlist().top_circuit()
                self.assertEqual(Counter(d.device_class().name for d in cell.each_device()), inventory)
                xref = database.xref()
                self.assertTrue(all(pair.status() == xref.Match for pair in xref.each_net_pair(cell)))

    def test_short_across_physical_poly_is_rejected(self):
        import klayout.db as db

        name = 'IO_UP'
        gds, cdl = self.files(name)
        frame = Frame()
        layout, cell = native.read_layout(gds)
        layer = frame.inputs.layers['polyres']
        index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
        first = min((shape.box for shape in cell.shapes(index).each()), key=lambda rect: rect.bottom)
        _, stacks = io.circuit(name)
        resistor = stacks[0][0]
        geometry, _ = io._device_geometry(resistor, frame)
        marker, = [r for r in geometry.rectangles if r.layer == layer['gds_layer']]
        self.assertEqual((first.width(), first.height()), (marker.x2 - marker.x1, marker.y2 - marker.y1))
        dx, dy = first.left - marker.x1, first.bottom - marker.y1
        left, right = (geometry.terminals[end][0] for end in ('A', 'B'))
        # Span only the contacted metal1 landings on this resistor row.
        bar = db.Box(left.x1 + dx, left.y1 + dy, right.x2 + dx, right.y2 + dy)
        shorted = self.work/'shorted.gds'
        native.insert_bar(gds, shorted, CORE_METAL, bar)
        drc = native.run_drc(self.work, 'shorted-drc', shorted, *zpdk45_drc.deck(self.work))
        self.assertEqual(drc['non_density'], 0, drc)

        database = db.LayoutVsSchematic()
        database.read(str(self.lvs(name, shorted, cdl, 'shorted', 1)))
        extracted = database.netlist().top_circuit()
        reference = database.reference.top_circuit()
        self.assertEqual((extracted.name, reference.name), (name, name))
        self.assertEqual(sum(1 for _ in extracted.each_net()) + 1, sum(1 for _ in reference.each_net()))
        shorted_nets = []
        for device in extracted.each_device():
            if device.device_class().name == 'res_poly':
                a, b = (device.net_for_terminal(i) for i in (0, 1))
                if a.cluster_id == b.cluster_id:
                    shorted_nets.append(set(a.name.upper().split(',')))
        self.assertEqual(shorted_nets, [{net.upper() for net in resistor.nets}])

    def test_stock_io_still_fails_live_overdrive(self):
        output = self.work/'stock-closure'
        # Restore the original leaves and check their exact LVS inventory.
        inventory = sum(count * sum(native.DEVICE_COUNTS.get(cell, {}).values())
                        for cell, count in (native.MACRO_COUNTS | native.SHIFTER_COUNTS | native.PAD_COUNTS).items())
        with (patch.object(io, 'install'), patch.object(closure.physical, 'DEVICE_COUNTS', native.DEVICE_COUNTS),
              patch.object(closure.physical, 'DEVICE_COUNT', inventory)):
            status = closure.main([
                'run', '--pdk', str(die.DEFAULT_PDK), '--out', str(output),
                '--pex-corners', 'typ', '--vin-slice', '0/10', '--stage5-timeout', '1800',
            ])
        self.assertEqual(status, 1)
        result = json.loads((output/'closure-result.json').read_text())
        self.assertTrue(result['stage5_conversion_replay_pass'])
        self.assertFalse(result['stage5_overdrive_pass'])
        self.assertGreater(max(row['terminal_maxima']['thick']['voltage_V'] for row in result['stage5']['points']), 1.9)


def load_tests(loader, tests, pattern):
    # Explicit module invocation runs EDA; repository discovery stays tool-free.
    if pattern is None:
        return tests
    return loader.suiteClass(loader.loadTestsFromTestCase(SlewContract))
