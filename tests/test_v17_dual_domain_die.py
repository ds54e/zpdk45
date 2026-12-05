# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the converter topology and explicitly exercise the native fault controls."""
from collections import Counter
from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import mkdtemp, TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import BUILD
from checks.mixed import dual_domain_die_lvs as check
from checks.mixed import ramp_ctrl_sta
from examples.mixed.converter import dual_domain_die as die
from generators.io.frame import Frame, RAIL_METAL
from generators.klayout.netlist_ref import flatten, subcircuits
from generators.top.banked_assemble import ring


def load_tests(loader, tests, pattern):
    # Discovery is the pure Python suite. Run this module explicitly to use
    # the pinned EDA tools and the installed PDK.
    return loader.loadTestsFromTestCase(ConverterTopology) if pattern is not None else tests


class ConverterTopology(unittest.TestCase):
    def test_controller_routes_with_converter_boundary(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(dir=BUILD)))
        with (patch.dict(os.environ, OMP_THREAD_LIMIT='1'),
              patch.object(die, 'analog'), patch.object(die, 'render', return_value=''),
              patch.object(die.segmented, 'emit'), patch.object(die.active, 'install'),
              patch.object(die, 'command') as route):
            die.build_leaves(work, die.DEFAULT_PDK)
            self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '1')

        sdc = work/'route.sdc'
        constraints = sdc.read_text()
        self.assertEqual(constraints, ramp_ctrl_sta.boundary_sdc(ramp_ctrl_sta.Boundary()))
        for line in ('create_clock -name clk -period 2.5 [get_ports clk]',
                     'set_input_transition 0.08 [get_ports {clk rst_n start}]',
                     'set_input_transition 0.15 [get_ports cmp]', 'set_load 0.008 '):
            self.assertIn(line, constraints)
        route.assert_called_once()
        argv = route.call_args.args[0]
        self.assertEqual(argv[:4], ['env', 'OMP_THREAD_LIMIT=2', sys.executable, die.ROOT/'tools/zpdk45_flow.py'])
        self.assertEqual(argv[argv.index('--sdc') + 1], sdc)
        self.assertEqual([value for flag, value in zip(argv, argv[1:]) if flag == '--hold-dont-touch'],
                         ['reset_sample', 'cmp_sample'])

    def test_perimeter_plan(self):
        pitch = Frame().pitch
        dimensions, pads = die.perimeter(pitch)
        placed = list(ring(dimensions, pads, pitch))
        self.assertEqual(dimensions, [12*pitch, 10*pitch])
        self.assertEqual(Counter(p.cell for p, _, plate, _ in placed if plate), {
            'IO_VDDC': 1, 'IO_VSSC': 1, 'IO_VDDIO': 1, 'IO_VSSIO': 1,
            'IO_ANA_IO': 3, 'IO_IN_IO': 3, 'IO_OUT_IO': 6,
        })
        self.assertEqual({p.cell for p, *_ in placed if p.cell.startswith('IO_BREAK')},
                         {'IO_BREAK_CORE_IO', 'IO_BREAK_IO_CORE'})
        self.assertEqual(Counter(p.cell for p, *_ in placed if p.cell.startswith('IO_CORNER')),
                         {'IO_CORNER_CORE': 1, 'IO_CORNER_IO': 3})
        self.assertEqual({entry['port'] for entry in pads if 'port' in entry},
                         {'vin', 'vramp', 'ibias', 'clk', 'rst_n', 'start',
                          'ramp_en', 'done', 'data0', 'data1', 'data2', 'data3'})

    def test_direction_and_rail_contract(self):
        shifters, blocks = die.interior()
        self.assertEqual(Counter(s['cell'] for s in shifters), {'IO_DOWN': 3, 'IO_UP': 6})
        self.assertEqual({b['cell'] for b in blocks}, {'COMPARATOR', 'ramp_ctrl'})
        nets = die.connections()
        for port in ('clk', 'rst_n', 'start'):
            self.assertEqual(nets[f'io_{port}'], [f'pad_{port}.Y', f'down_{port}.A'])
            self.assertEqual(nets[f'core_{port}'], [f'down_{port}.Y', f'controller.{port}'])
        for port, terminal in (('ramp_en', 'ramp_en'), ('done', 'done'), ('data0', 'data[0]'),
                               ('data1', 'data[1]'), ('data2', 'data[2]'), ('data3', 'data[3]')):
            self.assertEqual(nets[f'core_{port}'], [f'controller.{terminal}', f'up_{port}.A'])
            self.assertEqual(nets[f'io_{port}'], [f'up_{port}.Y', f'pad_{port}.A'])
        self.assertEqual(nets['cmp'], ['comparator.CMP', 'controller.cmp'])
        for port, comparator in (('vin', 'VIN'), ('vramp', 'VRAMP'), ('ibias', 'IBIAS')):
            self.assertEqual(nets[port], [f'pad_{port}.ANA', f'comparator.{comparator}'])
        for rail, pad in (('VDDC', 'pad_vddc'), ('VSSC', 'pad_vssc'),
                          ('VDDIO', 'pad_vddio'), ('VSSIO', 'pad_vssio')):
            pins = {f'{pad}.{rail}', *(f"{s['instance']}.{rail}" for s in shifters)}
            if rail in ('VDDC', 'VSSC'):
                pins.update({f'comparator.{rail[:-1]}', f'controller.{rail[:-1]}'})
            self.assertCountEqual(nets[rail], pins)


class NativeConverterDie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BUILD.mkdir(parents=True, exist_ok=True)
        cls.work = Path(mkdtemp(dir=BUILD, prefix='dual-domain-test-'))
        cls.library, cls.output, cls.record, cls.reference = check.prepare(cls.work, die.DEFAULT_PDK)

    def test_native_baseline(self):
        evidence = check.verify(self.work, self.output, self.record, self.reference)
        self.assertEqual(evidence['drc']['non_density'], 0)
        for kind in ('self_lvs', 'reference_lvs'):
            self.assertEqual(evidence[kind]['verdict'], 'match')
            devices = evidence[kind]['devices_by_class']
            self.assertGreater(devices['nfet_core'], 0)
            self.assertGreater(devices['pfet_thkox'], 0)
            self.assertGreater(devices['res_poly'], 0)
            self.assertGreaterEqual(devices['dio_np'], 3)
            self.assertGreaterEqual(devices['dio_pn'], 3)
        self.assertEqual(evidence['rail_access_points'],
                         {'VDDC': 27, 'VSSC': 27, 'VDDIO': 39, 'VSSIO': 39})
        instances = evidence['devices_by_instance']
        self.assertEqual(instances['controller'], {'nfet_core': 337, 'pfet_core': 337})
        self.assertEqual(instances['comparator'], {'nfet_core': 6, 'pfet_core': 4})
        self.assertEqual(len(instances), 23)

    def test_empty_comparator(self):
        out = self.work/'empty-comparator'
        out.mkdir()
        layout, _ = check.read_layout(self.output/die.GDS)
        comparator = layout.cell('COMPARATOR')
        wiring = {spec['gds_layer'] for name, spec in Frame().inputs.layers.items()
                  if name.startswith(('metal', 'via'))}
        for index in layout.layer_indexes():
            if layout.get_info(index).layer not in wiring:
                comparator.clear(index)
        layout.write(str(out/die.GDS))
        for source, target in ((self.output/die.CDL, out/die.CDL),
                               (self.reference, out/'reference.cdl')):
            cdl = source.read_text()
            start = cdl.index('\n', cdl.index('.subckt COMPARATOR '))+1
            end = cdl.index('.ends COMPARATOR', start)
            target.write_text(cdl[:start]+cdl[end:])
        with self.assertRaisesRegex(AssertionError, r'comparator \(COMPARATOR\): extracted devices \{\}'):
            check.verify(out, out, self.record, out/'reference.cdl')

    def test_disconnected_rail_seam(self):
        import klayout.db as db

        out = self.work/'disconnected-rail-seam'
        out.mkdir()
        layout, _ = check.read_layout(self.output/die.GDS)
        frame = Frame()
        metal = frame.inputs.layers[RAIL_METAL]
        layer = layout.layer(metal['gds_layer'], metal['purposes']['drawing'])
        shapes = layout.cell('IO_CORNER_CORE').shapes(layer)
        cut = db.Box(frame.pitch-frame.dbu(5_000), frame.rail_y['VDD'],
                     frame.pitch, frame.pitch)
        shortened = db.Region(shapes) - db.Region(cut)
        shapes.clear()
        shapes.insert(shortened)
        layout.write(str(out/die.GDS))
        (out/die.CDL).write_bytes((self.output/die.CDL).read_bytes())
        with self.assertRaisesRegex(AssertionError, r'nw\.VDDC: .*disconnected from the VDDC supply pad'):
            check.verify(out, out, self.record, self.reference)

    def test_positional_caller(self):
        definitions, _ = subcircuits(check.REFERENCE.read_text())
        _, expected, _ = definitions[die.TOP.lower()]
        self.assertEqual(len(expected), 16)
        nodes = ' '.join(f'caller_{pin}' for pin in expected)
        caller = f'\n.subckt CALLER {nodes}\nXdie {nodes} {die.TOP}\n.ends CALLER\n'
        for cdl in (self.output/die.CDL, self.reference):
            with self.subTest(cdl=cdl.name):
                text = cdl.read_text()
                definitions, _ = subcircuits(text)
                self.assertEqual(definitions[die.TOP.lower()][1], expected)
                expanded, _ = flatten(text+caller, 'CALLER')
                definitions, _ = subcircuits(expanded)
                self.assertTrue(definitions['caller'][2])

    def test_cross_rail_bridge(self):
        evidence = check.cross_rail_bridge(self.work, self.output, self.record)
        self.assertEqual(evidence, {'lvs': 'mismatch', 'shorted_ports': ['VDDC', 'VDDIO']})

    def test_unshifted_done(self):
        evidence = check.unshifted_done(self.work, self.library)
        self.assertEqual(evidence['diagnostic'], 'core_done: unshifted CORE to IO signal tie')
        self.assertFalse((self.work/'unshifted-done').exists())

    def test_swapped_data_outputs(self):
        evidence = check.swapped_outputs(self.work, self.library, self.reference)
        self.assertEqual(evidence, {'self_lvs': 'match', 'reference_lvs': 'mismatch'})

    def test_top_route_spacing(self):
        evidence = check.top_route_spacing(self.work, self.output, self.record)
        self.assertGreater(evidence['non_density'], 0)
        self.assertIn('METAL6.2', evidence['violations_by_rule'])

    def test_deterministic_assembly(self):
        repeat = self.work/'repeat'
        build = die.ROOT/'build'
        scratch = set(build.glob('dual-domain-leaves-*'))
        with patch.object(sys, 'argv', [die.__file__, '--out', str(repeat)]):
            die.main()
        self.assertEqual(set(build.glob('dual-domain-leaves-*')), scratch)
        filenames = (die.GDS, die.CDL, 'placement.json')
        self.assertCountEqual((path.name for path in repeat.iterdir()), filenames)
        for filename in filenames:
            with self.subTest(filename=filename):
                self.assertEqual((self.output/filename).read_bytes(), (repeat/filename).read_bytes())
        for kind, filename in (('gds', die.GDS), ('cdl', die.CDL)):
            self.assertEqual(self.record['sha256'][kind],
                             sha256((self.output/filename).read_bytes()).hexdigest())
