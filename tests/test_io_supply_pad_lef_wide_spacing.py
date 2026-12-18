# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the supply-pad metal read by KLayout and OpenROAD."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout
import klayout.db as db

from checks.io.views import read_gds, shapes
from checks.top.banked_ring_check import fixture
from env.lock import load_lock
from generators.digital.techlef.generate import generate
from generators.io import active, segmented, views
from generators.io.cells import SPECS, build
from generators.io.frame import CORE_METAL, PAD_METAL, Frame
from generators.klayout.manifest import check_version, executable
from generators.pcells.tapvia import ROOT
from generators.top.banked_assemble import BankedAssembly

PADS = ('IO_VDD', 'IO_CVDD', 'IO_CVSS', 'IO_VSS')
GAPS_NM = (900, 1000, '1497.5', 1500)
# Digest of the sorted individual and combined legacy IO LEFs before the change.
LEGACY_DIGEST = '3b15316277d0a3d296d5da8a16fa37ee7cd97988bb59af7916dbfdf2d1659d34'


def rendered(cells, selected):
    with patch.object(views, 'kit_version', return_value=selected):
        return views.lef(cells)


def lef_layout(tech, abstract, dbu):
    options = db.LoadLayoutOptions()
    options.lefdef_config.dbu = dbu
    layout = db.Layout()
    layout.read(str(tech), options)
    layout.read(str(abstract), options)
    return layout


def layer_region(layout, cell, name):
    layer = layout.find_layer(name)
    return db.Region() if layer is None else db.Region(cell.shapes(layer))


def routed_def(frame, accesses):
    """One minimum-width wire and pad per spacing case, plus same-net taps."""
    units = int(1000 / frame.inputs.dbu_nm)
    width = frame.rule_dbu('width', CORE_METAL)
    half = width // 2
    pitch = frame.pitch + 10 * units
    pad_y = 10 * units
    components, pins, nets, supplies = [], [], [], []
    for i, (name, access) in enumerate(accesses.items()):
        for j, gap in enumerate((*GAPS_NM, None)):
            pad_x = pitch * len(components)
            center = pad_x + access.center().x
            inst = f'pad_{i}_{j}'
            net = f'probe_{i}_{j}'
            components.append(f'- {inst} {name} + FIXED ( {pad_x} {pad_y} ) N ;')
            use = 'SIGNAL'
            if gap is None:
                use = views.USES[name[3:]]
                points = ((center, pad_y - 2 * units),)
            else:
                y = pad_y - frame.dbu(gap) - half
                points = ((center - 3 * units, y), (center + 3 * units, y))
            terms = []
            for k, (x, y) in enumerate(points):
                pin = f'term_{i}_{j}_{k}'
                pins.append(f'- {pin} + NET {net} + DIRECTION INPUT + USE {use} + LAYER {CORE_METAL} '
                            f'( {-half} {-half} ) ( {half} {half} ) + FIXED ( {x} {y} ) N ;')
                terms.append(f'( PIN {pin} )')
            if gap is None:
                terms.append(f'( {inst} {name[3:]} )')
                points += ((center, pad_y + half),)
            route = ' '.join(f'( {x} {y} )' for x, y in points)
            entry = f'- {net} {" ".join(terms)}'
            if gap is None:
                supplies.append(f'{entry} + USE {use} + ROUTED {CORE_METAL} {width} {route} ;')
            else:
                nets.append(f'{entry} + ROUTED {CORE_METAL} {route} ;')
    step = 5 * units
    die_x, die_y = len(components) * pitch, 100 * units
    track_rows = sorted(pad_y - frame.dbu(gap) - half for gap in GAPS_NM)
    return '\n'.join((
        'VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN pad_spacing ;',
        f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {die_x} {die_y} ) ;',
        *(f'TRACKS Y {y} DO 1 STEP {step} LAYER {CORE_METAL} ;' for y in track_rows),
        f'GCELLGRID X 0 DO {die_x // step + 1} STEP {step} ;',
        f'GCELLGRID Y 0 DO {die_y // step + 1} STEP {step} ;',
        f'COMPONENTS {len(components)} ;', *components, 'END COMPONENTS',
        f'PINS {len(pins)} ;', *pins, 'END PINS',
        f'SPECIALNETS {len(supplies)} ;', *supplies, 'END SPECIALNETS',
        f'NETS {len(nets)} ;', *nets, 'END NETS', 'END DESIGN', '',
    ))


class SupplyPadSpacing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='io-pad-spacing-', dir=build_dir)))
        cls.cells = {name: build(name) for name in SPECS}
        cls.frame = Frame()
        cls.tech = cls.work / 'tech.lef'
        cls.tech.write_text(generate())
        cls.access = {}
        for name in PADS:
            cls.access[name], = (
                db.Box(port.shape.x1, port.shape.y1, port.shape.x2, port.shape.y2)
                for pin in cls.cells[name].terminals if pin.name == name[3:]
                for port in pin.ports if port.layer == CORE_METAL
            )
            views.write_gds(cls.cells[name], cls.work / f'{name}.gds')

    def test_legacy_lef_bytes(self):
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5), (5, 99)):
            with self.subTest(selected=selected):
                files = {f'{name}.lef': rendered((cell,), selected) for name, cell in self.cells.items()}
                files[f'{views.LIBRARY}.lef'] = rendered(self.cells.values(), selected)
                contents = b''.join(name.encode() + b'\0' + text.encode() for name, text in sorted(files.items()))
                self.assertEqual(sha256(contents).hexdigest(), LEGACY_DIGEST)

    def test_banked_supply_pin_preserves_drawn_width(self):
        abstract = self.work / 'banked.lef'
        cell = active.master('IO_VDDC')
        with patch.object(views, 'kit_version', return_value=(6, 0)):
            abstract.write_text(views.lef((cell,), specs=active.DIMENSIONS, uses=active.USES))
        layout = lef_layout(self.tech, abstract, float(self.frame.inputs.dbu_nm / 1000))
        pins = layer_region(layout, layout.cell(cell.name), f'{CORE_METAL}.PIN')
        self.assertEqual(max(pin.bbox().height() for pin in pins.each()), self.frame.dbu('4067.5'))

    def test_klayout_projection_and_spacing(self):
        release = next(pin for pin in load_lock() if pin['name'] == 'klayout-python')
        check_version(klayout.__version__, release['version'])
        inputs = self.frame.inputs
        wide = next(rule for rule in inputs.rules if rule['id'] == 'METAL1.9')
        width = self.frame.dbu(wide['conditions']['width_gt_nm'])
        run = self.frame.dbu(wide['conditions']['length_gt_nm'])
        spacing = int(inputs.rule_dbu(wide))
        wire_width = self.frame.rule_dbu('width', CORE_METAL)
        abstract = self.work / 'io.lef'
        for selected in ((5, 5), (6, 0), (6, 1)):
            abstract.write_text(rendered(self.cells.values(), selected))
            layout = lef_layout(self.tech, abstract, float(inputs.dbu_nm / 1000))
            for name in PADS:
                with self.subTest(selected=selected, name=name):
                    gds_layout, gds_cell = read_gds(self.work / f'{name}.gds', name, self.frame)
                    drawing = db.Region([shape.box for shape in shapes(gds_layout, gds_cell, self.frame, CORE_METAL)])
                    cell = layout.cell(name)
                    pins = layer_region(layout, cell, f'{CORE_METAL}.PIN')
                    blocked = layer_region(layout, cell, f'{CORE_METAL}.OBS')
                    access = self.access[name]
                    is_wide = selected >= (6, 0) and name != 'IO_VSS'
                    tip = next(part.bbox() for part in pins.each() if part.inside(access.center()))
                    want_height = self.frame.dbu('4067.5') if is_wide else access.height()
                    self.assertEqual(tip, db.Box(access.left, access.bottom, access.right, want_height))
                    self.assertTrue(((pins | blocked) ^ drawing).is_empty())
                    self.assertTrue((pins & blocked).is_empty())
                    connected = db.Region(db.Box(access.center().x, -wire_width,
                                                 access.center().x + wire_width, wire_width))
                    self.assertFalse((connected & pins).is_empty())
                    self.assertTrue((connected & blocked).is_empty())
                    for gap in GAPS_NM:
                        with self.subTest(gap=gap):
                            edge = access.bottom - self.frame.dbu(gap)
                            x = access.center().x
                            wire = db.Region(db.Box(x - run, edge - wire_width, x + run, edge))
                            violations = [
                                db.Region(piece).separation_check(wire, spacing, metrics=db.Metrics.Projection,
                                                                 min_projection=run + 1)
                                for region in (pins, blocked) for piece in region.each()
                                if min(piece.bbox().width(), piece.bbox().height()) > width
                            ]
                            self.assertEqual(any(not markers.is_empty() for markers in violations),
                                             is_wide and self.frame.dbu(gap) < spacing)

    def test_openroad_spacing_and_pin_access(self):
        openroad = shutil.which(executable('openroad'))
        if openroad is None:
            self.skipTest('OpenROAD is unavailable')
        release = next(pin for pin in load_lock() if pin['name'] == 'openroad')
        version = subprocess.check_output([openroad, '-version'], text=True, timeout=30)
        check_version(version.strip(), release['components']['openroad']['version'])
        (self.work / 'pads.def').write_text(routed_def(self.frame, self.access))
        script = self.work / 'spacing.tcl'
        for selected in ((5, 5), (6, 0)):
            with self.subTest(selected=selected):
                (self.work / 'io.lef').write_text(rendered(self.cells.values(), selected))
                report = self.work / 'violations.rpt'
                report.unlink(missing_ok=True)
                script.write_text('read_lef -tech tech.lef\nread_lef -library io.lef\n'
                                  'puts IO_LEF_COMPLETE\nread_def pads.def\n'
                                  'drt::check_drc -output_file violations.rpt\nputs SPACING_COMPLETE\n')
                result = subprocess.run([openroad, '-threads', '1', '-exit', script.name], cwd=self.work,
                                        capture_output=True, text=True, timeout=60)
                log = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, log)
                self.assertNotRegex(log, r'(?im)^\s*\[?(?:warning|error)\b')
                self.assertIn('IO_LEF_COMPLETE', log.splitlines(), log)
                self.assertIn('SPACING_COMPLETE', log.splitlines(), log)
                markers = report.read_text()
                expected = {f'probe_{i}_{j}' for i in range(3) for j in range(3)} if selected >= (6, 0) else set()
                self.assertEqual(set(re.findall(r'(?m)^\s*srcs:.*\bnet:(probe_\w+)', markers)), expected, markers)
                self.assertEqual(re.findall(r'(?m)^violation type: (.+)', markers),
                                 ['Metal Spacing'] * len(expected), markers)


class BankedAssemblyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='banked-assembly-', dir=build_dir)))
        cls.pdk, cls.description = fixture(cls.work)

    def write_labels(self, assembly, output):
        assembly.write(self.work / output)
        layout = db.Layout()
        layout.read(str(self.work / output / 'top.gds'))
        top = layout.cell(assembly.top.name)
        return [(shape.text.string, layer, shape.text.x, shape.text.y)
                for layer in assembly.metals
                for shape in shapes(layout, top, assembly.frame, layer, 'label')]

    def test_reversed_supply_rails_are_rejected(self):
        assembly = BankedAssembly(self.description, self.work, self.pdk)
        swapped = {'inv.VDD': 'inv.VSS', 'inv.VSS': 'inv.VDD'}
        nets = [assembly.canonical_net(net) for net in self.description['nets']]
        for net in nets:
            net['pins'] = [swapped.get(pin, pin) for pin in net['pins']]
        for wire, opposite in (('VDDC', 'inv.VSS'), ('VSSC', 'inv.VDD')):
            with self.subTest(wire=wire):
                # Exercise each polarity as the first supply being bound.
                ordered = sorted(nets, key=lambda net: net['name'] != wire)
                diagnostic = rf'{wire}: supply pin {re.escape(opposite)} has opposite polarity'
                with self.assertRaisesRegex(ValueError, diagnostic):
                    assembly.bind_nets(ordered, self.description['open_pins'])

    def test_each_supply_plate_gets_a_top_label(self):
        desc = deepcopy(self.description)
        filler = next(pad for pad in desc['pads'] if pad['instance'] == 'n1')
        filler.update(instance='second_core_supply', cell='IO_VDDC')
        assembly = BankedAssembly(desc, self.work, self.pdk)
        labels = self.write_labels(assembly, 'multiple-supply-pads')
        expected = [('VDDC', *assembly.plates[f'{instance}.VDDC'])
                    for instance in ('core_supply', 'second_core_supply')]
        self.assertEqual(len(set(expected)), 2)
        self.assertCountEqual([label for label in labels if label[0] == 'VDDC'], expected)
        self.assertTrue(all(label[1] == PAD_METAL for label in expected))
        self.assertEqual([label for label in labels if label[0] == 'OUT_CORE'],
                         [('OUT_CORE', *assembly.access['inv.Y'][0])])

    def test_top_name_cannot_match_port_or_routed_net(self):
        for name in ('IN_PAD', 'in_pad', 'OUT_CORE', 'out_core', 'VDDC'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'top cell name'):
                BankedAssembly({**self.description, 'name': name}, self.work, self.pdk)

    def test_open_bus_bit_uses_a_scalar_net_name(self):
        desc = deepcopy(self.description)
        block, = desc['blocks']
        layout = db.Layout()
        layout.read(str(self.work / block['gds']))
        top = layout.cell(block['cell'])
        for shape in shapes(layout, top, Frame(), CORE_METAL, 'label'):
            if shape.text.string == 'Y':
                shape.text = db.Text('q[0]', shape.text.trans)
        layout.write(str(self.work / 'inv-bus.gds'))
        cdl = (self.work / block['netlist']).read_text()
        (self.work / 'inv-bus.cdl').write_text(re.sub(r'\bY\b', 'q[0]', cdl))
        block.update(gds='inv-bus.gds', netlist='inv-bus.cdl')
        desc['nets'] = [net for net in desc['nets'] if net['name'] != 'OUT_CORE']
        desc['open_pins'].update({'inv.q[0]': 'Unused bus bit.', 'up.A': 'Unused shifter input.'})

        assembly = BankedAssembly(desc, self.work, self.pdk)
        labels = self.write_labels(assembly, 'open-bus')
        cdl = (self.work / 'open-bus' / 'top.cdl').read_text()
        top_cdl = cdl.split(f'.subckt {desc["name"]} ', 1)[1]
        self.assertRegex(top_cdl, r'(?m)^Xinv IN_CORE OPEN_inv_q_0 VDDC VSSC INV_X1$')
        self.assertNotRegex(top_cdl, r'[\[\]]')
        self.assertEqual([label for label in labels if label[0].startswith('OPEN_inv')],
                         [('OPEN_inv_q_0', *assembly.access['inv.q[0]'][0])])
        self.assertNotRegex(' '.join(label[0] for label in labels), r'[\[\]]')

        for name in ('OPEN_inv_q_0', 'open_INV_Q_0'):
            with self.subTest(top=name), self.assertRaisesRegex(ValueError, 'open net name collision'):
                BankedAssembly({**desc, 'name': name}, self.work, self.pdk)
            route = next(net for net in desc['nets'] if net['name'] == 'OUT_IO')
            colliding = {**desc, 'nets': [{**net, 'name': name} if net is route else net for net in desc['nets']]}
            with self.subTest(route=name), self.assertRaisesRegex(ValueError, 'open net name collision'):
                BankedAssembly(colliding, self.work, self.pdk)

    def test_aux_pad_declares_power_in_lef(self):
        library = self.pdk / 'libs.ref' / segmented.LIBRARY
        lef = (library / 'lef' / 'IO_AUX_CORE.lef').read_text()
        self.assertIn('  CLASS PAD POWER ;', lef)
        self.assertRegex(lef, r'(?m)^  PIN AUX\n    DIRECTION INOUT ;\n    USE POWER ;$')
        self.assertEqual(segmented.pin_uses()['AUX'], 'POWER')
