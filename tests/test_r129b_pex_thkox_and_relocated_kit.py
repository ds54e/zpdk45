# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Saved IO geometry, explicit CDL tops and installed field extraction."""
from dataclasses import asdict
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from klayout import db

from checks.pex import complete_record
from checks.pex.io import fixtures
from checks.status_inputs import installed_digest
from generators.klayout import pdk
from generators.pcells.tapvia import Inputs
from generators.pcells.thkox import thkox as transistor
from generators.pex import coefficients, extract, layout_ports_multi, layout_rc, routed_io, spice_writer, thkox


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT/'build'
REFERENCE = """.SUBCKT TOP D G VSS
XN D G VSS VSS nfet_thkox_x w=1000n l=180n nf=1 m=1
.ENDS TOP
"""
LIBRARY = """.subckt UNIT a b
XC a b cap_mom bottom=1 top=2 fingers=4 L=2000
.ends
.subckt CELL_A p n
X1 p n UNIT
.ends
.subckt CELL_B i o
X2 i o UNIT
.ends
"""


class SavedLayouts(unittest.TestCase):
    def setUp(self):
        BUILD.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=BUILD)))
        self.inputs = Inputs(ROOT)

    def test_keywords_only_are_case_insensitive(self):
        for text in (REFERENCE, REFERENCE.replace('.SUBCKT', '.SuBcKt').replace('.ENDS TOP', '.eNdS')):
            schematic = thkox.read_reference(text, 'TOP', ROOT)
            self.assertEqual(schematic.pins, ('D', 'G', 'VSS'))
            self.assertEqual(schematic.reference['devices'][0]['name'], 'XN')
        for old, new in (('.SUBCKT', '.SUBCK'), ('.ENDS', '.END'), ('TOP D', 'top D'),
                         ('TOP D G VSS', 'TOP'), ('.ENDS TOP', '.ENDS top'), ('.ENDS TOP', '.ENDS TOP extra')):
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, 'IO_PEX_REFERENCE'):
                thkox.read_reference(REFERENCE.replace(old, new), 'TOP', ROOT)

    def test_extraction_paths_protect_saved_inputs(self):
        layout, netlist = self.work/'saved.gds', self.work/'saved.spice'
        layout.touch()
        netlist.touch()
        output = self.work/'new'/'rc.spice'
        inputs = dict(layout=layout, netlist=netlist)
        self.assertEqual(layout_rc.extraction_paths(output, layout, **inputs), (inputs, output, layout, self.work))
        alias = self.work/'alias'
        alias.hardlink_to(netlist)
        for path in (layout, alias):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'output must differ'):
                layout_rc.extraction_paths(path, layout, **inputs)
        with self.assertRaisesRegex(ValueError, 'output parent must be a directory'):
            layout_rc.extraction_paths(netlist/'rc.spice', layout, **inputs)
        netlist.unlink()
        with self.assertRaisesRegex(ValueError, 'netlist input must be a regular file'):
            layout_rc.extraction_paths(output, layout, **inputs)

    def test_child_label_coordinates_and_grid(self):
        path = self.work/'child.gds'
        for fault in (None, 'grid', 'box'):
            layout = db.Layout()
            layout.dbu = float(self.inputs.dbu_nm)/1000
            top, child = (layout.create_cell(name) for name in ('TOP', 'CHILD'))
            top.shapes(fixtures.layer(layout, self.inputs, 'thkox')).insert(db.Box(0, 0, 100, 100))
            top.insert(db.CellInstArray(child.cell_index(), db.Trans(1, False, 500 + (fault == 'grid'), 200)))
            for layer in thkox.METALS:
                labels = child.shapes(fixtures.layer(layout, self.inputs, layer, 'label'))
                labels.insert(db.Box(0, 0, 20, 20) if fault == 'box' else db.Text(layer, 10, 30))
            fixtures.save(db, layout, path)
            if fault:
                with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, 'on-grid'):
                    thkox.read_masks(db, path, 'TOP', self.inputs)
            else:
                _, labels, _ = thkox.read_masks(db, path, 'TOP', self.inputs)
                self.assertCountEqual(labels, [(layer, layer, 470, 210) for layer in thkox.METALS])

    def bind_pair(self, kind, fault=None):
        """Isolate post-LVS binding. The independent routed LVS policy forbids shared wells."""
        layout = db.Layout()
        layout.dbu = float(self.inputs.dbu_nm)/1000
        top = layout.create_cell('TOP')
        unit = transistor(kind, W=1000, L=180, NF=1, M=1, body='separate')
        spec = thkox.io_contracts(ROOT)[kind]['layout']
        implant = self.inputs.layers[spec['tap_implant']]['gds_layer']
        active = self.inputs.layers['active']['gds_layer']
        well = fixtures.layer(layout, self.inputs, spec['well'])
        cards = ['.SUBCKT TOP D1 G1 S1 D2 G2 S2 VSS']
        for index, dx in enumerate((0, 2500), 1):
            for rect in unit.rectangles:
                box = fixtures.box(db, rect)
                # The PCell's separate body stack lies entirely to the left of source.
                if rect.x2 < 0:
                    if index == 2 and (fault != 'two' or rect.layer not in (active, implant)):
                        continue
                    if rect.layer == active and fault == 'missing':
                        continue
                    if rect.layer == implant and fault == 'implant':
                        continue
                    if rect.layer == implant and fault == 'partial':
                        box.left += int(self.inputs.grid)
                top.shapes(layout.layer(rect.layer, rect.datatype)).insert(box.moved(dx, 0))
            pins = [f'{term}{index}' for term in 'DGS'] + ['VSS']
            for term, name in zip('DGSB', pins, strict=True):
                if term == 'B' and index == 2:
                    continue
                pad, = unit.terminals[term]
                point = fixtures.box(db, pad).moved(dx, 0).center()
                fixtures.label(db, layout, top, self.inputs, 'metal1', name, point)
            cards.append(f"X{index} {' '.join(pins)} {kind}_x w=1000n l=180n nf=1 m=1")
        top.shapes(well).insert(top.bbox(well))
        path = self.work/'pair.gds'
        fixtures.save(db, layout, path)
        reference = thkox.read_reference('\n'.join([*cards, '.ENDS TOP']), 'TOP', ROOT)
        proof = Mock(spec=thkox.LvsEvidence)
        ports = thkox.bind_layout(path, None, None, proof, reference, self.inputs, extract.technology())
        proof.require_match.assert_called_once_with(path, None, None, 'TOP', 2)
        return ports.instances

    def test_one_contacted_tap_per_shared_well(self):
        for kind in thkox.DEVICES:
            with self.subTest(kind=kind):
                devices = self.bind_pair(kind)
                self.assertEqual(set(devices), {'X1', 'X2'})
                first, second = (devices[name].terminals for name in ('X1', 'X2'))
                self.assertEqual(first['B'].net, 'VSS')
                self.assertEqual(first['B'], second['B'])
                self.assertNotEqual(first['S'].rect, second['S'].rect)
            for fault in ('missing', 'two', 'implant', 'partial'):
                with self.subTest(kind=kind, fault=fault), self.assertRaisesRegex(ValueError, 'local body tap'):
                    self.bind_pair(kind, fault)

    def test_explicit_top_selects_one_hierarchy(self):
        parse = layout_ports_multi.parse_schematic
        schematic = parse(LIBRARY, top='CELL_A')
        self.assertEqual(schematic.pins, ('p', 'n'))
        self.assertEqual([d['name'] for d in schematic.reference['devices']], ['X1__XC'])
        for text, top, reason in (
                (LIBRARY, None, 'exactly one top'),
                (LIBRARY.replace('X2 i o UNIT', 'X2 i o CELL_B'), None, 'unused subcircuit'),
                (LIBRARY, 'ABSENT', 'missing top'),
                (LIBRARY.replace('X1 p n UNIT', 'X1 p n OTHER'), 'CELL_A', 'missing subcircuit'),
                (LIBRARY.replace('X1 p n UNIT', 'X1 p n CELL_A'), 'CELL_A', 'recursive'),
                (LIBRARY.replace('CELL_A p n', 'CELL_A p n z'), 'CELL_A', 'every top pin')):
            with self.subTest(reason=reason), self.assertRaisesRegex(layout_ports_multi.LayoutPortError, reason):
                parse(text, top=top)


class InstalledExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BUILD.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=BUILD)))
        cls.kit = pdk.build(cls.work/'original', selected=(6, 0)).rename(cls.work/'relocated kit')

    def saved_job(self):
        kit = self.kit
        inputs = Inputs(kit)
        unit = fixtures.Unit('XN', 'nfet_thkox', 1000, 180, 'tied', ('D', 'G', 'VSS', 'VSS'))
        case = fixtures.draw(db, self.work, 'unit', inputs, [unit], squares=0, flat=True)
        schematic = thkox.read_reference(case.schematic.read_text(), 'TOP', kit)
        ports = thkox.bind_layout(case.gds, case.schematic, None, Mock(spec=thkox.LvsEvidence),
                                   schematic, inputs, extract.technology())
        job = dict(kit=str(kit), cell='TOP', layout=str(case.gds), netlist=str(case.schematic),
                   corner='typ', requested_corner='typ', ports=asdict(ports), output=str(self.work/'rc.spice'),
                   section_limit=100, section_store=None, library=thkox.digest(kit/thkox.LIBRARY),
                   field_references=dict.fromkeys(schematic.pins, 'VSS'))

        # The wheel has no RNetExtractor. Keep the actual geometry and field request construction.
        def network(geo, ports, tech, **kwargs):
            return [(0, 1, 1.)], {port.key: int(i > 0) for i, port in enumerate(ports)}

        self.enterContext(patch.object(extract, '_pya', return_value=db))
        self.enterContext(patch.object(spice_writer, 'native_network', network))
        return job

    def test_saved_readers_use_installed_inputs(self):
        kit = self.kit
        job = self.saved_job()

        def solve(requests, root, store, **kwargs):
            self.assertEqual(root, kit)
            self.assertEqual(requests[0]['kit_version'], (6, 0))
            self.assertTrue(requests[0]['shapes'])
            return [dict(caps=[dict(a='D', b='VSS', farads=1e-15)],
                         report=dict(notices=[], components=[], distinct_sections=1))]

        with patch.object(extract, 'ROOT', self.work/'absent'), \
                patch.object(spice_writer, 'solve_field_requests', side_effect=solve) as solves, \
                patch.object(spice_writer, 'region_request', wraps=spice_writer.region_request) as requests, \
                patch.object(coefficients, 'Coefficients', wraps=coefficients.Coefficients) as providers:
            thkox.write_rc(job)
            layout_rc.write_layout_rc(job)
            routed_io.extract_rc(job, db)
            self.assertEqual(solves.call_count, 3)
            self.assertEqual([call.args[5] for call in requests.call_args_list], [kit]*3)
            self.assertEqual([call.kwargs['root'] for call in providers.call_args_list], [kit]*2)

    def test_stale_solver_inputs_refused_before_extraction(self):
        job = self.saved_job()
        self.assertEqual(layout_rc.selected_corner(self.kit, 'typ').selector, 'typ')
        for name in (
                'generators/pex/solve_layout.py', 'generators/pex/__init__.py', 'generators/pex/complete_memory.py',
                'generators/pex/complete_order.py', 'generators/pex/capacitance.py', 'generators/pex/coefficients.py',
                'generators/pex/field_solver.py', 'generators/pex/rules.py', 'generators/pex/section_store.py',
                'checks/pex/qualification.py', 'checks/pex/coupling.py', 'checks/pex/stack_reference.py',
                'checks/common.py', 'env/python_requirement.py', 'models/fit/__init__.py',
                'generators/pex/qualification.json.gz'):
            path = self.kit/name
            original = path.read_bytes()
            try:
                path.write_bytes(original + b'\n')
                with self.subTest(name=name):
                    with self.assertRaises(ValueError) as raised:
                        layout_rc.selected_corner(self.kit, 'typ')
                    self.assertEqual(str(raised.exception), f'stale installed solver: {name}')
                if path.name in ('rules.py', 'qualification.json.gz'):
                    for reader, args in ((layout_rc.write_layout_rc, ()), (thkox.write_rc, ()),
                                         (routed_io.extract_rc, (db,))):
                        with self.subTest(name=name, reader=reader.__name__):
                            with self.assertRaises(ValueError) as raised:
                                reader(job, *args)
                            self.assertEqual(str(raised.exception), f'stale installed solver: {name}')
            finally:
                path.write_bytes(original)

    def test_missing_solver_dependency_requires_rebuild(self):
        name = 'generators/pex/qualification.json.gz'
        path = self.kit/name
        saved = path.rename(self.work/path.name)
        self.addCleanup(saved.rename, path)
        with self.assertRaises(ValueError) as raised:
            layout_rc.selected_corner(self.kit, 'typ')
        self.assertEqual(str(raised.exception),
                         f'missing extraction input {name}. Build the selected kit with make pdk.')

    def test_partial_kit_runs_all_field_readers_without_pythonpath(self):
        job = self.saved_job()
        # A reader-only install has a regular pex package that shadows the checkout.
        for name in ('solve_layout.py', 'qualification.json.gz'):
            module = self.kit/'generators/pex'/name
            saved = module.rename(self.work/name)
            self.addCleanup(saved.rename, module)
        with patch.dict(os.environ):
            os.environ.pop('PYTHONPATH', None)
            os.environ.pop('PYTHONSAFEPATH', None)
            self.assertEqual(layout_rc.selected_corner(self.kit, 'typ').selector, 'typ')
            for reader, args, key in ((layout_rc.write_layout_rc, (), 'distinct_sections'),
                                      (thkox.write_rc, (), 'distinct_sections'),
                                      (routed_io.extract_rc, (db,), 'sections')):
                with self.subTest(reader=reader.__name__):
                    report = reader(job, *args)
                    self.assertGreater(report[key], 0)
                    self.assertNotIn('PYTHONPATH', os.environ)
                    self.assertNotIn('PYTHONSAFEPATH', os.environ)

    def test_solver_failure_restores_search_path(self):
        def fail():
            self.assertEqual(os.environ['PYTHONPATH'], str(ROOT) + os.pathsep + original)
            self.assertEqual(os.environ['PYTHONSAFEPATH'], '1')
            raise ValueError('solver failed')

        original = os.pathsep.join(('first', 'second'))
        with patch.dict(os.environ, PYTHONPATH=original, PYTHONSAFEPATH=''):
            with self.assertRaisesRegex(ValueError, 'solver failed'):
                layout_rc.solve_field(self.work, fail)
            self.assertEqual(os.environ['PYTHONPATH'], original)
            self.assertEqual(os.environ['PYTHONSAFEPATH'], '')

    def test_solver_runs_from_moved_kit_without_checkout_imports(self):
        kit = self.kit
        corner = layout_rc.selected_corner(kit, 'typ')
        expected = routed_io.technology(corner)
        with patch.object(extract, 'ROOT', self.work/'absent'), patch.dict(os.environ, PYTHONPATH=''):
            tech = routed_io.technology(corner, kit)
            self.assertEqual(tech, expected)
            nets = {'PAD': {'metal1': db.Region(db.Box(0, 0, 2000, 2000))}}
            masks = {name: db.Region() for name in ('active', 'poly', 'polyres')}
            caps, terms, report = routed_io.wire_capacitances(
                db, nets, masks, tech, {'PAD': 'VSSIO'}, corner, 100, self.work/'sections', kit)
            self.assertGreater(terms['PAD'], 0)
            self.assertEqual(caps, [dict(a='PAD', b='VSSIO', farads=terms['PAD'])])
            self.assertEqual(report['section_store']['status'], 'used')
        rules = kit/'libs.tech/pex/rules.json'
        saved = rules.rename(self.work/'saved.json')
        try:
            with self.assertRaises(FileNotFoundError) as raised:
                routed_io.technology(corner, kit)
            self.assertEqual(Path(raised.exception.filename), rules)
        finally:
            saved.rename(rules)


class PublishedInputs(unittest.TestCase):
    def test_pinned_sources(self):
        complete_record.load_record(kit_version=(6, 0))

    def test_frozen_installations(self):
        BUILD.mkdir(exist_ok=True)
        for version, expected in (
                ((4, 5), 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20'),
                ((5, 0), 'bcba925f824c351981d0d896b733d5045dbce717d12fd124b9783b653c9164a1'),
                ((5, 5), 'f3332dc43b71cbade44d756f3f1617df224464a7cf038016ccfd8bd3bb7223cb')):
            with self.subTest(version=version), TemporaryDirectory(dir=BUILD) as folder:
                kit = pdk.build(Path(folder)/'kit', selected=version)
                self.assertEqual(installed_digest(kit), expected)
