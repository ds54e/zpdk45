# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live release 6.0 LVS controls for diffusion, MOM pitch and named nets."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks.lvs import fixtures as wiring
from checks.lvs.devices import fixtures as mos
from checks.lvs.devices import mom_fixtures as mom
from examples.sram.tile.layout import Drawing
from generators.digital.stdcells import euler_v2 as euler
from generators.digital.stdcells import hvt_catalog, icg_antenna as icg
from generators.digital.stdcells.gds import write_gds
from generators.digital.stdcells.generate import build
from generators.klayout import lvs, netlist_ref, pdk, release
from generators.klayout.manifest import executable, validate_manifest
from generators.pcells import passive
from generators.pcells.tapvia import Inputs
from tools.zpdk45_lvs import prepare_reference


SELECTED = (6, 0)


def tapped_euler(placed):
    cell = placed.cell
    tap = build('TAPCELL_X1', rail_profile=euler.RAIL_PROFILE)
    x = cell.width
    return replace(cell, width=x + tap.width,
                   rectangles=cell.rectangles + tuple(mos.shifted(tap.rectangles, dx=x)),
                   labels=cell.labels + tuple((la, dt, text, px+x, y) for la, dt, text, px, y in tap.labels))


def euler_pdn(path):
    """Draw VSS-[A]-N1-[B]-Y-[C]-N1-[A]-VSS on one strip with real S/D joins."""
    drawing = Drawing(Inputs())
    drawing.box('active', 0, 0, 2000, 200)
    for layer in ('nimplant', 'vtg'):
        drawing.box(layer, -100, -100, 2100, 300)
    drawing.box('pwell', -200, -200, 2200, 1200)
    for index, x in enumerate((400, 800, 1200, 1600)):
        drawing.box('poly', x, -400 if index in (0, 3) else -100, x+100, 300)
    drawing.box('poly', 400, -400, 1700, -300)
    drawing.box('active', 100, 750, 300, 950)
    drawing.box('pimplant', 0, 650, 400, 1050)
    for x, y in ((200, 100), (650, 100), (1450, 100), (1800, 100), (200, 850)):
        drawing.box('contact', x-60, y-60, x+60, y+60)
    for a, b in (((200,100), (200,850)), ((200,850), (1800,850)), ((1800,850), (1800,100)),
                 ((650,100), (650,500)), ((650,500), (1450,500)), ((1450,500), (1450,100))):
        drawing.wire('metal1', a, b)
    wiring.write_layout(dict(name='euler_pdn', shapes=drawing.rectangles, generic_labels=True,
                             labels=[('text', name, x, y) for name, x, y in (
                                 ('A',450,-350), ('B',850,-50), ('C',1250,-50), ('Y',1050,100),
                                 ('N1',650,500), ('VSS',200,850))]), path)


def replace_material(layout, layer, area, *, insert):
    info = Inputs().layers[layer]
    shapes = layout.top_cell().shapes(layout.layer(info['gds_layer'], info['purposes']['drawing']))
    region = db.Region(shapes)
    result = region + db.Region(area) if insert else region - db.Region(area)
    shapes.clear()
    shapes.insert(result)


class LVSLayoutHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.work = Path(directory.name)
        cls.kit = cls.work/'kit'
        pdk.install_inputs(cls.kit, release.Projection(selected=SELECTED))
        cls.deck = lvs.generate(cls.work, cls.kit/'tech')
        cls.tools = validate_manifest()['tools']
        cls.app = executable('klayout')

    def native(self, layout, source, expected, *, diagnostic=None):
        spec = self.work/'reference.json'
        spec.write_text(netlist_ref.dumps(source))
        native = self.work/'reference.native'
        prepare_reference(self.deck.with_name('zpdk45_reference.py'), spec, native, self.tools)
        report = self.work/'result.lvsdb'
        report.unlink(missing_ok=True)
        result = subprocess.run([self.app, '-b', '-r', str(self.deck), '-rd', f'input={layout}',
                                 '-rd', f'reference_native={native}', '-rd', f'report={report}'],
                                capture_output=True, text=True, timeout=60)
        output = result.stdout + result.stderr
        if diagnostic:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(diagnostic, result.stderr)
            self.assertFalse(report.exists())
        else:
            self.assertEqual(result.returncode, 0, output)
            self.assertEqual(result.stdout.splitlines()[-1], f'ZPDK45_LVS_{expected}', output)
            self.assertTrue(report.is_file())

    def test_diffusion_material(self):
        path = self.work/'inv.gds'
        placed = euler.place('INV_X1')
        write_gds(tapped_euler(placed), path)
        cdl = euler.cdl_text('INV_X1', placed.columns, placed.centers, kit_version=SELECTED)
        spec, _ = netlist_ref.parse(cdl, 'INV_X1', self.kit)
        self.native(path, spec, 'MATCH')
        original = db.Layout()
        original.read(str(path))
        inputs = Inputs()

        def region(layer):
            info = inputs.layers[layer]
            index = original.layer(info['gds_layer'], info['purposes']['drawing'])
            return db.Region(original.top_cell().shapes(index))

        active = region('active') & region('pwell')
        poly = region('poly')
        gate = (active & poly).bbox()
        diffusions = [piece.bbox() for piece in (active - poly).each_merged()]
        # The inverter's left nMOS diffusion is VSS and its right diffusion is Y.
        source = next(box for box in diffusions if box.right == gate.left)
        drain = next(box for box in diffusions if box.left == gate.right)
        seam = db.Box(drain.right-int(inputs.grid), drain.bottom-20, drain.right+20, drain.top+20)
        for name, old, new, area, diagnostic in (
                ('inv_straddle', 'pwell', 'nwell', seam, 'MOS_CAUSE MOS_ACTIVE_WELL'),
                ('pplus_source_nmos', 'nimplant', 'pimplant', source, 'MOS_CAUSE MOS_SD_IMPLANT')):
            with self.subTest(layout=name):
                layout = original.dup()
                replace_material(layout, old, area, insert=False)
                replace_material(layout, new, area, insert=True)
                changed = self.work/f'{name}.gds'
                layout.write(str(changed))
                self.native(changed, spec, None, diagnostic=diagnostic)

    def test_nonadjacent_fingers_and_contiguous_fold(self):
        layout = self.work/'euler_pdn.gds'
        euler_pdn(layout)
        lines = ('.subckt euler_pdn A B C Y VSS N1',
                 'MB Y B N1 VSS nfet_core W=100n L=50n NF=1 M=1',
                 'MC Y C N1 VSS nfet_core W=100n L=50n NF=1 M=1', '.ends euler_pdn')
        for width, nf, m, expected in ((100, 1, 2, 'MATCH'), (200, 2, 1, 'MISMATCH')):
            device = f'MA N1 A VSS VSS nfet_core W={width}n L=50n NF={nf} M={m}'
            spec, _ = netlist_ref.parse('\n'.join([lines[0], device, *lines[1:]]), 'euler_pdn', self.kit)
            self.native(layout, spec, expected)
        folded = mos.single(NF=2)
        mos.write_layout(folded, layout)
        self.native(layout, folded['reference'], 'MATCH')

    def test_euler_stdcell_cdl_release_boundary(self):
        for name in ('NAND2_X2', 'NOR2_X2'):
            placed = euler.place(name)
            path = self.work/f'{name}.gds'
            write_gds(tapped_euler(placed), path)
            args = name, placed.columns, placed.centers
            for version, a, expected in (((5, 5), (2, 1), 'MISMATCH'), (SELECTED, (1, 2), 'MATCH')):
                with self.subTest(cell=name, version=version):
                    cdl = euler.cdl_text(*args, kit_version=version)
                    euler.audit_cdl(name, cdl, placed.columns, placed.centers, kit_version=version)
                    spec, _ = netlist_ref.parse(cdl, name, self.kit)
                    observed = [(d['terminals']['G'], d['parameters']['NF'], d['parameters']['M'])
                                for d in spec['devices']]
                    self.assertCountEqual(observed, [('A', *a)] * 2 + [('B', 2, 1)] * 2)
                    with (patch.object(hvt_catalog, 'kit_version', return_value=version),
                          patch.object(euler, 'selected_kit_version', return_value=version)):
                        self.assertEqual(hvt_catalog.layout_problems(name, cdl, placed), [])
                        hvt = hvt_catalog.hvt_cdl(name, cdl)
                        self.assertEqual(hvt_catalog.audit_pair(name, cdl, hvt)['fingers'], 8)
                        if version == SELECTED:
                            hvt_name = f'{name}_HVT'
                            hvt_catalog.read_cdl(hvt_name, hvt_name, hvt)
                            wrong = cdl.replace(' M=2', ' M=3', 1)
                            with self.assertRaisesRegex(ValueError, 'differs from the drawn Euler chains'):
                                hvt_catalog.audit_pair(name, wrong, hvt_catalog.hvt_cdl(name, wrong))
                    self.native(path, spec, expected)

    def test_native_deck_release_boundary(self):
        guards = ('MOS_ACTIVE_WELL', 'MOS_SD_IMPLANT', 'zpdk45_mos_chains',
                  'MOM_FINGER_WIDTH', 'MOM_FINGER_PITCH', 'partition.call(extracted)')
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5), SELECTED, (6, 1)):
            with self.subTest(version=selected):
                deck = lvs.render_api(lvs.load_tech(selected=selected))
                self.assertEqual([guard for guard in guards if guard in deck],
                                 list(guards) if selected >= SELECTED else [])

    def test_mom_orientations_width_and_pitch(self):
        path = self.work/'mom.gds'
        original = self.work/'mom-original.gds'
        case = mom.single()
        mom.write_layout(case, original)
        for mirror in (False, True):
            for quarter in range(4):
                with self.subTest(quarter_turns=quarter, mirror=mirror):
                    layout = db.Layout()
                    layout.read(str(original))
                    layout.top_cell().transform(db.Trans(quarter, mirror, 0, 0))
                    layout.write(str(path))
                    self.native(path, case['reference'], 'MATCH')
        for quarter in (0, 1):
            with self.subTest(quarter_turns=quarter, adjacent_metal5=True):
                layout = db.Layout()
                layout.read(str(original))
                for wire in (db.Box(-400, -1000, 0, 3180), db.Box(2100, -1000, 2500, 3180)):
                    replace_material(layout, 'metal5', wire, insert=True)
                layout.top_cell().transform(db.Trans(quarter, False, 0, 0))
                layout.write(str(path))
                self.native(path, case['reference'], 'MATCH')
        missing_finger = next(row for row in mom.fault_cases() if row['id'] == 'R-COUNT')['fault']
        mom.write_layout(missing_finger, path)
        self.native(path, missing_finger['reference'], None, diagnostic='MOM_CAUSE UNEQUAL_COUNTS')
        original_plan = passive._mom_plan
        for key, amount, diagnostic in ((1, 70, 'MOM_CAUSE FINGER_WIDTH'),
                                        (2, 5000, 'MOM_CAUSE FINGER_PITCH')):
            def wrong_plan(inputs, metals):
                plan = original_plan(inputs, metals)
                plan[key]['metal1'] = amount / inputs.dbu_nm
                return plan
            with self.subTest(diagnostic=diagnostic), patch.object(passive, '_mom_plan', wrong_plan):
                wrong = mom.single()
                mom.write_layout(wrong, path)
                self.native(path, wrong['reference'], None, diagnostic=diagnostic)

    def test_labeled_partition_in_reference_command(self):
        case = next(case for case in wiring.cases() if case['name'] == 'P3')
        source = self.work/'partition.json'
        source.write_text(json.dumps(wiring.reference_spec(case)))
        path, report = self.work/'p3.gds', self.work/'p3.lvsdb'
        for mapping, status, message in (({'B1': 'B2', 'B2': 'B1'}, 1, 'LVS: mismatch'),
                                         ({'A1': 'B1', 'B1': 'A1'}, 0, 'LVS: match')):
            with self.subTest(mapping=mapping):
                layout = dict(case, labels=[(layer, mapping.get(label, label), x, y)
                                            for layer, label, x, y in case['labels']])
                wiring.write_layout(layout, path)
                result = subprocess.run([sys.executable, str(lvs.ROOT/'tools/zpdk45_lvs.py'), '--layout', str(path),
                                         '--reference', str(source), '--report', str(report)],
                                        env=dict(os.environ, PDK_ROOT=str(self.work), PDK=self.kit.name),
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)


class FixedArtifactMultiplicity(unittest.TestCase):
    def test_fixed_hvt_artifacts_require_one_copy(self):
        for version in ((5, 5), SELECTED):
            with patch.object(hvt_catalog, 'kit_version', return_value=version):
                for name, cdl in (('ANTENNA_X1', icg.antenna_cdl),
                                  ('ICG_X1', lambda flavor: icg.icg_cdl('ICG_X1', flavor)),
                                  ('ICG_X2', lambda flavor: icg.icg_cdl('ICG_X2', flavor))):
                    with self.subTest(name=name, version=version):
                        svt, hvt = cdl('svt'), cdl('hvt')
                        hvt_catalog.audit_pair(name, svt, hvt)
                        with self.assertRaisesRegex(ValueError, 'M=2 is not 1'):
                            hvt_catalog.audit_pair(name, svt.replace('M=1', 'M=2', 1),
                                                   hvt.replace('M=1', 'M=2', 1))
