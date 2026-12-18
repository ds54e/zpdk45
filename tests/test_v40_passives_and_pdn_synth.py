# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from dataclasses import replace
from functools import reduce
from itertools import combinations
from operator import getitem
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import numpy as np

from checks.common import single_thread_env
from generators.klayout import pdk, release
from generators.klayout.manifest import executable
from generators.klayout.set_version import copy_checkout
from generators.pcells import zpdk45_pcells
from generators.pcells.passive import ROOT, PassiveInputs, _mom_plan
from generators.pex.capacitance import Shape, extract
from generators.pex.coefficients import Coefficients
from generators.pex.field_solver import Rectangle, graded_axis, solve
from generators.pex.generate import install_corners
from generators.pex.rules import load_stack
from generators.pcells.zpdk45_pcells import ParasiticOwnershipLedger, cap_mom_v40, res_poly_hr
from tools.zpdk45_pdn_synth import PORTS, _solve_kcl, synthesize, verify_zpdn
from generators.pcells.res_poly_hr_spec import load_res_poly_hr_spec, write_res_poly_hr_json


def pinned_ngspice():
    """Return the ngspice under TOOLS_PREFIX/bin, ignoring any copy on PATH."""
    path = executable('ngspice')
    return path if os.access(path, os.X_OK) and Path(path).is_file() else None


class PinnedNgspiceSelection(unittest.TestCase):
    TEST = 'tests.test_v40_passives_and_pdn_synth.Contracts.test_resistor_local_nominal_temperature'

    def prefix(self, with_ngspice):
        prefix = Path(self.enterContext(tempfile.TemporaryDirectory()))/'tools with space'
        (prefix/'bin').mkdir(parents=True)
        if with_ngspice:
            tool = prefix/'bin/ngspice'
            tool.write_text('#!/bin/sh\nexit 0\n')
            tool.chmod(0o755)
        return prefix

    def test_resolves_from_prefix_and_ignores_path(self):
        prefix = self.prefix(True)
        decoy = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (decoy/'ngspice').write_text('#!/bin/sh\nexit 0\n')
        (decoy/'ngspice').chmod(0o755)
        with patch.dict(os.environ, TOOLS_PREFIX=str(prefix), PATH=str(decoy)):
            self.assertEqual(pinned_ngspice(), str(prefix/'bin/ngspice'))
        empty = self.prefix(False)
        with patch.dict(os.environ, TOOLS_PREFIX=str(empty), PATH=str(decoy)):
            self.assertIsNone(pinned_ngspice())

    def probe(self, mode, prefix):
        env = dict(os.environ, TOOLS_PREFIX=str(prefix), PYTHONDONTWRITEBYTECODE='1')
        env.pop('ZPDK45_TEST_MODE', None)
        if mode:
            env['ZPDK45_TEST_MODE'] = mode
        return subprocess.run([sys.executable, '-B', '-m', 'unittest', '-v', self.TEST], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_mode_selection(self):
        empty = self.prefix(False)
        fast = self.probe('fast', empty)
        self.assertEqual(fast.returncode, 0, fast.stderr)
        self.assertIn('skipped', fast.stderr)
        self.assertIn('requires pinned ngspice', fast.stderr)
        full = self.probe('full', empty)
        self.assertNotEqual(full.returncode, 0)
        self.assertIn('Pinned ngspice is missing', full.stderr)
        loose = self.probe(None, empty)
        self.assertEqual(loose.returncode, 0, loose.stderr)
        self.assertIn('Pinned ngspice is missing', loose.stderr)


class PassivePCellLibrary(unittest.TestCase):
    def project(self, selected=(6, 0)):
        kit = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pdk.install_inputs(kit, release.Projection(selected=selected))
        return kit

    def check_registered_variants(self, kit, *, kit_version=None):
        import klayout.db as db

        library = zpdk45_pcells.register(db, kit, kit_version=kit_version)
        contracts = zpdk45_pcells.contracts(kit, kit_version=kit_version)
        devices = ('res_poly_hr', 'cap_mom_v40')
        self.assertTrue(set(devices) <= set(library.layout().pcell_names()))
        self.assertTrue(set(devices).isdisjoint(library.declarations))
        for device in devices:
            corner = contracts[device]['parameters']['corner']
            self.assertEqual(tuple(corner['values']), ('low', 'typ', 'high'))
            self.assertEqual(corner['default'], 'typ')
        self.assertEqual(contracts['cap_mom_v40']['connections'], contracts['cap_mom']['connections'])
        self.assertEqual({key: value for key, value in contracts['cap_mom_v40']['parameters'].items()
                          if key != 'corner'}, contracts['cap_mom']['parameters'])

        initial_res = dict(W=100, L=500, corner='typ')
        explicit_res = dict(W=250, L=1200, corner='high')

        def minimum(bottom, top):
            return int(PassiveInputs(kit, bottom, top).resolve({'mom_minimum': True}))

        initial_mom = dict(bottom='metal1', top=2, fingers=2, L=minimum('metal1', 2), corner='typ')
        explicit_mom = dict(bottom='metal2', top=4, fingers=4, L=8000, corner='low')
        variants = []
        for generate, params, expected in (
                (res_poly_hr, {}, initial_res), (res_poly_hr, explicit_res, explicit_res),
                (cap_mom_v40, {}, initial_mom), (cap_mom_v40, explicit_mom, explicit_mom),
                (cap_mom_v40, dict(bottom='metal4'),
                 dict(bottom='metal4', top=5, fingers=2, L=minimum('metal4', 5), corner='typ'))):
            with self.subTest(device=generate.__name__, parameters=params):
                layout = db.Layout()
                layout.dbu = library.layout().dbu
                cell = zpdk45_pcells.create(layout, generate.__name__, params)
                self.assertEqual(cell.pcell_parameters_by_name(), expected)
                rectangles = generate(root=kit, kit_version=kit_version, **expected).geometry.rectangles
                bounds = db.Box()
                expected_shapes = []
                for r in rectangles:
                    coords = (r.x1, r.y1, r.x2, r.y2)
                    self.assertTrue(all(type(value) is int for value in coords))
                    bounds += db.Box(*coords)
                    expected_shapes.append((r.layer, r.datatype, *coords))
                drawn = []
                for index in layout.layer_indexes():
                    info = layout.get_info(index)
                    for shape in cell.shapes(index).each():
                        self.assertTrue(shape.is_box())
                        box = shape.box
                        drawn.append((info.layer, info.datatype, box.left, box.bottom, box.right, box.top))
                self.assertTrue(drawn)
                self.assertCountEqual(drawn, expected_shapes)
                self.assertEqual(cell.bbox(), bounds)
                variants.append((generate.__name__, params, expected, sorted(expected_shapes)))
        return variants

    def test_checkout_variants_match_python_geometry(self):
        import klayout.db as db

        config = json.loads((ROOT/'tech/kit.json').read_text())
        self.assertIn('components', config)
        self.check_registered_variants(ROOT, kit_version=(6, 0))

        def check_disabled(kit, *, kit_version=None):
            library = zpdk45_pcells.register(db, kit, kit_version=kit_version)
            layout = db.Layout()
            layout.dbu = library.layout().dbu
            for device in ('res_poly_hr', 'cap_mom_v40'):
                self.assertNotIn(device, zpdk45_pcells.contracts(kit, kit_version=kit_version))
                self.assertNotIn(device, library.layout().pcell_names())
                self.assertRaisesRegex(ValueError, 'Unknown device', zpdk45_pcells.create, layout, device, {})
            self.assertEqual(layout.cells(), 0)

        if release.kit_version() < (6, 0):
            check_disabled(ROOT)
        source = copy_checkout(ROOT, Path(self.enterContext(tempfile.TemporaryDirectory()))/'source')
        marker = source/'tech/kit.json'
        config['selectable_versions'] = ['5.5', '6.0']
        marker.write_text(json.dumps(dict(config, version='6.0')))
        check_disabled(source, kit_version=(5, 5))
        self.check_registered_variants(source)
        marker.write_text(json.dumps(dict(config, version='5.5')))
        check_disabled(source)

    def test_registered_variants_match_python_geometry(self):
        kit = self.project()
        install_corners(kit, selected=(6, 0), owner=release.checkout_ownership().files['tech/extraction_corners.json'])
        variants = self.check_registered_variants(kit)
        (kit/'variants.json').write_text(json.dumps(variants))
        macro = kit/'passive_pcells.py'
        macro.write_text("""import json
from pathlib import Path
import sys
import pya as db
root = Path.cwd()
sys.path.insert(0, str(root))
from generators.pcells import zpdk45_pcells as api
assert Path(api.__file__).is_relative_to(root)
library = api.register(db, root)
for name, params, resolved, boxes in json.loads((root/'variants.json').read_text()):
    for raw in (False, True):
        layout = db.Layout()
        layout.dbu = library.layout().dbu
        cell = (layout.create_cell(name, 'ZPDK45', resolved if params else {}) if raw
                else api.create(layout, name, params))
        drawn = []
        for index in layout.layer_indexes():
            info = layout.get_info(index)
            for shape in cell.shapes(index).each():
                assert shape.is_box(), (name, params, raw)
                box = shape.box
                drawn.append([info.layer, info.datatype, box.left, box.bottom, box.right, box.top])
        assert drawn and sorted(drawn) == boxes, (name, params, raw)
print('Passive PCell boxes match')
""")
        completed = subprocess.run([executable('klayout'), '-b', '-r', str(macro)], cwd=kit,
                                   env=single_thread_env(extra={'QT_QPA_PLATFORM': 'offscreen',
                                       'KLAYOUT_HOME': str(kit/'settings'), 'PYTHONDONTWRITEBYTECODE': '1'}),
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn('Passive PCell boxes match', completed.stdout, completed.stderr)

    def test_invalid_parameters_leave_layout_empty(self):
        import klayout.db as db

        kit = self.project()
        library = zpdk45_pcells.register(db, kit)
        contracts = zpdk45_pcells.contracts(kit)
        for device, cases in (
                ('res_poly_hr', dict(unknown=1, W=95, L=200005, corner='slow')),
                ('cap_mom_v40', dict(unknown=1, W=100, L=50005, corner='slow', bottom='metal9', top=1, fingers=1))):
            for name, value in cases.items():
                with self.subTest(device=device, parameter=name):
                    layout = db.Layout()
                    layout.dbu = library.layout().dbu
                    message = name if name in contracts[device]['parameters'] else 'Unknown parameter'
                    with self.assertRaisesRegex(ValueError, f'(?i){message}'):
                        zpdk45_pcells.create(layout, device, {name: value})
                    self.assertEqual(layout.cells(), 0)

    def test_projected_kits_register_passive_variants_starting_at_60(self):
        import klayout.db as db

        script = """from pathlib import Path
import sys
from unittest import TestCase
import klayout.db as db
root = Path.cwd()
sys.path.insert(0, str(root))
from generators.pcells import zpdk45_pcells
assert Path(zpdk45_pcells.__file__).is_relative_to(root)
library = zpdk45_pcells.register(db, root)
names = set(library.layout().pcell_names())
assert 'cap_mom' in names
layout = db.Layout()
layout.dbu = library.layout().dbu
contracts = zpdk45_pcells.contracts(root)
enabled = sys.argv[1] == 'enabled'
for device in ('res_poly_hr', 'cap_mom_v40'):
    assert (device in names) == (device in contracts) == enabled
    assert device not in library.declarations
    if not enabled:
        with TestCase().assertRaisesRegex(ValueError, 'Unknown device'):
            zpdk45_pcells.create(layout, device, {})
assert layout.cells() == 0
"""
        for selected in ((3, 0), (4, 0), (4, 5), (5, 0), (5, 5), (6, 0), (6, 1)):
            with self.subTest(selected=selected):
                kit = self.project(selected)
                enabled = selected >= (6, 0)
                flag = 'enabled' if enabled else 'disabled'
                subprocess.run([sys.executable, '-I', '-B', '-c', script, flag], cwd=kit, check=True)
                library = zpdk45_pcells.register(db, kit)
                names = set(library.layout().pcell_names())
                self.assertEqual(names & {'res_poly_hr', 'cap_mom_v40'},
                                 {'res_poly_hr', 'cap_mom_v40'} if enabled else set())
                if selected == (6, 0):
                    spec = kit/'generators/pcells/res_poly_hr_spec.py'
                    original = spec.read_text()
                    changed = original.replace("'min': 100, 'max': 5000", "'min': 200, 'max': 5000", 1)
                    self.assertNotEqual(original, changed)
                    spec.write_text(changed)
                    with self.assertRaisesRegex(ValueError, 'incompatible res_poly_hr specification'):
                        zpdk45_pcells.register(db, kit)


def budget(currents=(10, 6, 3), limits=(7, 6, 5), *, width=100, height=100):
    return dict(die=dict(width_um=width, height_um=height),
                domains={p: dict(I_max_ma=i, ir_max_mv=v) for p, i, v in zip(PORTS, currents, limits)})

def nodal_esr(inputs, rows):
    """Solve the high-corner bus ladder. Finger pairs share the shorter bus path."""
    metals, widths, spaces, _, cuts, _, low, high, _ = _mom_plan(inputs, inputs.metals)
    feed = np.pad([float(box[2])/2 for _, box in cuts], (0, 1), mode='edge')
    sheet = np.array([rows[m]['sheet_res_ohm_sq']['value']*1.1 for m in metals])
    via = [rows[name]['via_res_ohm']['value']*1.15 for name, _ in cuts]
    bus_height = float(high-low)
    branch_r = via + sheet[1:]*np.diff(feed)/bus_height
    incidence = np.diff(np.eye(5), axis=0)[:, 1:]
    voltage = np.linalg.solve(incidence.T @ (incidence/branch_r[:, None]), np.full(4, 4))
    loss = 4*voltage.sum()
    for i, layer in enumerate(metals):
        w = float(widths[layer])
        distance = np.arange(1, 8, 2)*(w+float(spaces[layer]))+w/2-feed[i]
        loss += sheet[i]*(np.minimum.outer(distance, distance).sum()/bus_height
                          + 4*8000/(3*w*float(inputs.dbu_nm)))
    return loss/20**2

def bottom_caps(device, rows, provider):
    depth = load_stack()['field_oxide_reference']['depth_nm']['value']
    fingers = [Rectangle(t, x0, depth+rows[layer]['bottom_nm']['value'], x1, depth+rows[layer]['top_nm']['value'])
               for t, layer, (x0, y0, x1, y1) in device.owned_regions if y1-y0 == 8000]
    bands = provider.environment('metal5')[2].bands
    roof = 16*bands[-1][1]
    bands = (*bands[:-1], (bands[-1][0], roof, bands[-1][2]))
    x = graded_axis([-roof, roof, *(v for r in fingers for v in (r.left, r.right))], 4)
    y = graded_axis([0, *(b for _, b, _ in bands), *(v for r in fingers for v in (r.bottom, r.top))], 4)
    field = solve(x, y, fingers, bands, {'bottom': 'sub'})
    for t in ('p', 'n'):
        x0, y0, x1, y1 = next(r for pin, layer, r in device.owned_regions if (pin, layer) == (t, 'metal1'))
        plate = provider.environment('metal1')[2].plates(x1-x0)[0]*(y1-y0)*1e-9
        yield plate-field.matrix_F_per_m[field.terminals.index('sub'), field.terminals.index(t)]*8e-6

class Contracts(unittest.TestCase):
    def exclusive(self, write, out, error=FileExistsError):
        write(out)
        initial = out.read_bytes()
        for suffix in ('.link', '.dangling'):
            target = out.with_suffix(suffix)
            target.symlink_to(out if suffix == '.link' else out.with_suffix('.missing'))
            self.assertRaises(error, write, target)
            self.assertTrue(target.is_symlink())
        self.assertRaises(error, write, out)
        self.assertEqual(out.read_bytes(), initial)
        self.assertFalse(out.with_suffix('.missing').exists())
        return initial

    def test_installed_passives(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = copy_checkout(ROOT, work/'source')
        marker = source/'tech/kit.json'
        marker.write_text(json.dumps(json.loads(marker.read_bytes()) |
                                     dict(version='4.0', selectable_versions=['3.0', '4.0'])))
        installed = work/'kit'
        subprocess.run([sys.executable, '-B', '-m', 'generators.klayout.pdk', '--out', installed],
                       cwd=source, check=True, stdout=subprocess.DEVNULL)
        script = """from pathlib import Path
import sys
root = Path.cwd()
sys.path.insert(0, str(root))
from generators.pcells.zpdk45_pcells import cap_mom_v40, res_poly_hr
from generators.pex import section_store
for device in (res_poly_hr(W=100, L=500, root=root), cap_mom_v40(fingers=2, L=8000, root=root)):
    assert device.owned_regions and f'.subckt {device.name} ' in device.spice()
assert Path(section_store.__file__).is_relative_to(root)
from generators.pex.corners import INSTALLED
from unittest import TestCase
(root/INSTALLED).write_text('{}')
with TestCase().assertRaises(ValueError):
    res_poly_hr(W=100, L=500, root=root)
"""
        subprocess.run([sys.executable, '-I', '-B', '-c', script], cwd=installed, check=True)

    def test_resistor_ranges_and_extraction(self):
        rng, provider = random.Random(45), Coefficients()
        for w, length in [(100, 500), (100, 200000), (5000, 500), (5000, 200000),
                          *[(5*rng.randint(20, 1000), 5*rng.randint(100, 40000)) for _ in range(3)]]:
            low, typ, high = (res_poly_hr(W=w, L=length, corner=c).model for c in ('low', 'typ', 'high'))
            self.assertTrue(low.resistance_ohm < typ.resistance_ohm == 1500*(length/w) < high.resistance_ohm)
            caps, _ = extract([Shape('r', 'poly', (0, 0, length, w))], provider, 'sub', ['poly'])
            self.assertAlmostEqual(typ.bottom_cap_f/caps[0]['farads'], 1, places=12)

    def test_resistor_rejections_and_export(self):
        self.assertRaisesRegex(ValueError, 'W', res_poly_hr, W=95, L=500)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = Path(shutil.copytree(ROOT/'tech', root/'tech'))/'layers.json'
        layers = json.loads(path.read_text())
        layers['layers'] = [r for r in layers['layers'] if r['name'] != 'polyres']
        path.write_text(json.dumps(layers))
        self.assertRaisesRegex(ValueError, 'sblk', res_poly_hr, W=100, L=500, root=root)
        self.assertEqual(json.loads(self.exclusive(write_res_poly_hr_json, root/'spec.json')), load_res_poly_hr_spec())

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
    def test_resistor_local_nominal_temperature(self):
        ngspice = pinned_ngspice()
        if ngspice is None and os.environ.get('ZPDK45_TEST_MODE') != 'full':
            self.skipTest('Pinned ngspice is missing from TOOLS_PREFIX/bin')
        self.assertIsNotNone(ngspice, 'Pinned ngspice is missing from TOOLS_PREFIX/bin')
        device = res_poly_hr(W=1000, L=100000)
        deck = ('Resistor temperature regression\n'+device.spice()+
                'X1 a 0 0 res_poly_hr\nV1 a 0 1\n.option tnom=50\n.temp 85\n.control\nop\nprint -i(V1)\nquit\n.endc\n.end\n')
        run = subprocess.run([ngspice, '-b'], input=deck, cwd=self.enterContext(tempfile.TemporaryDirectory()),
                             env=single_thread_env(), check=True, stdout=subprocess.PIPE, text=True)
        measured = float(run.stdout.split('-i(v1) =')[1].split()[0])
        self.assertAlmostEqual(measured*device.model.resistance_at(85), 1, places=6)

    def test_mom_fields_and_esr(self):
        low, typ, high = (cap_mom_v40(fingers=8, L=8000, corner=c, kit_version=(4, 0))
                          for c in ('low', 'typ', 'high'))
        rows = {r.get('layer', r.get('via_layer')): r for r in load_stack()['rows']}
        self.assertAlmostEqual(high.model.esr_n_ohm/nodal_esr(PassiveInputs(ROOT, 'metal1', 5), rows), 1, places=12)
        model_caps = [typ.model.bottom_p_f, typ.model.bottom_n_f]
        np.testing.assert_allclose(model_caps, list(bottom_caps(typ, rows, Coefficients())), rtol=0.02)
        for key in ('main_cap_f', 'bottom_p_f', 'bottom_n_f', 'esr_ohm'):
            a, b, c = (getattr(d.model, key) for d in (low, typ, high))
            self.assertTrue(0 < a < b < c)
        self.assertAlmostEqual(typ.model.quality_factor(1e6)/typ.model.quality_factor(1e9), 1000)
        for key in ('main_cap_f', 'bottom_p_f', 'bottom_n_f', 'esr_p_ohm', 'esr_n_ohm'):
            self.assertRaises(ValueError, replace(typ.model, **{key: 0}).check)

    def test_mom_ranges_and_passivity(self):
        rng = random.Random(45)
        for first, top in combinations(range(1, 6), 2):
            args = dict(bottom=f'metal{first}', top=top)
            minimum = int(PassiveInputs(ROOT, **args).resolve({'mom_minimum': True}))
            for count, length in ((2, minimum), (128, 50000), (rng.randint(2, 128), 5*rng.randint(minimum//5, 10000))):
                cap_mom_v40(**args, fingers=count, L=length).model.check()
            self.assertRaisesRegex(ValueError, 'L', cap_mom_v40, **args, fingers=2, L=minimum-5)

    def test_mom_ownership_and_external_conductors(self):
        args = Coefficients(), 'sub', [f'metal{i}' for i in range(1, 6)]
        nm = float(PassiveInputs(ROOT, 'metal1', 5).dbu_nm)
        for cap in (cap_mom_v40(fingers=8, L=8000), cap_mom_v40(bottom='metal2', top=3, fingers=2, L=8000)):
            ledger, (tap,) = ParasiticOwnershipLedger(), cap.geometry.terminals['sub']
            ledger.add(cap, {pin: pin for pin in cap.terminals})
            shapes = [Shape(*r) for r in cap.owned_regions if r[0] != 'sub']
            shapes.append(Shape('sub', 'metal1', tuple(nm*v for v in (tap.x1, tap.y1, tap.x2, tap.y2))))
            self.assertEqual(extract(shapes, *args, ownership=ledger)[0], [])
        wire = Shape('p', 'metal2', (280, -400, 350, -200))
        self.assertEqual(extract([*shapes, wire], *args, ownership=ledger)[0], extract([wire], *args)[0])
        for wire, message in ((Shape('shield', 'metal1', (0, 100, 250, 7900)), 'overlaps'),
                              *((Shape(net, 'metal2', (280, 100, 350, 7900)), 'lateral') for net in ('w', 'p'))):
            self.assertRaisesRegex(ValueError, f'External conductor {wire.net}.*{message}',
                                   extract, [*shapes, wire], *args, ownership=ledger)

    def test_pdn_kcl_transfer_and_current_sharing(self):
        for spec in (budget(), budget((60, 36, 18), (100,)*3),
                     *(budget(width=size, height=size) for size in (1000, 2000, 3000, 8000, 10000))):
            report = synthesize(spec)
            high = report['corners']['high']
            high.update(kcl_residual_a=7.5e-12, max_rel_err=7.5e-12, peak_em_fraction=high['peak_em_fraction']*(1-5e-11))
            high['ir_drop_mv'] = {port: drop*(1-5e-11) for port, drop in high['ir_drop_mv'].items()}
            for row in verify_zpdn(report)['corners'].values():
                z = np.asarray(row['Z_pdn_ohm'])
                self.assertLessEqual(np.max(abs(z-z.T)), 1e-12)
                self.assertGreater(min(np.linalg.eigvalsh(z)[0], z[0, 1]), 0)
                self.assertTrue(row['max_rel_err'] <= 1e-9 and row['peak_em_fraction'] <= 1)
                np.testing.assert_array_equal(z, np.add(row['R_metal_ohm'], row['R_via_ohm']))
                self.assertTrue(all(v <= spec['domains'][p]['ir_max_mv'] for p, v in row['ir_drop_mv'].items()))

    def test_pdn_tall_dies_keep_supply_and_return_compact(self):
        for height, max_vss in ((400, 3500), (1000, 15000)):
            with self.subTest(height_um=height):
                report = synthesize(budget((25, 0.5, 0.5), (80,)*3, width=200, height=height))
                verify_zpdn(report)
                widths = {name: rail['widths_nm']['metal10'] for name, rail in report['rails'].items()}
                self.assertLessEqual(sum(widths.values()), 6500)
                self.assertLessEqual(widths['VSS'], max_vss)

    def test_pdn_compact_die_accepts_single_cut_end_arrays(self):
        report = synthesize(budget((1,)*3, (50,)*3, width=4.5, height=15))
        verify_zpdn(report)
        single_cut = {'rows': 1, 'columns': 1}
        for name, rail in report['rails'].items():
            with self.subTest(rail=name):
                self.assertEqual(rail['via_arrays']['via9'], {'pad': single_cut, 'load': single_cut})

    def test_pdn_layer_specific_widths(self):
        spec = budget((0.1,)*3, (0.33,)*3, width=80, height=10)
        report = synthesize(spec)
        high = verify_zpdn(report)['corners']['high']
        for port in PORTS:
            self.assertLessEqual(high['ir_drop_mv'][port], 0.33)
        widths = report['rails']['VSS']['widths_nm']
        self.assertGreater(widths['metal6'], widths['metal7'])
        arrays = report['rails']['VSS']['via_arrays']
        self.assertGreater(arrays['via5']['pad']['rows'], arrays['via6']['pad']['rows'])

    def test_pdn_nonmonotone_via_columns(self):
        spec = budget((16.36,)*3, (150,)*3, width=200, height=10)
        report = synthesize(spec)
        for row in verify_zpdn(report)['corners'].values():
            self.assertLessEqual(row['peak_em_fraction'], 1.0)
            for port in PORTS:
                self.assertLessEqual(row['ir_drop_mv'][port], 150)
        return_rail = report['rails']['VSS']
        self.assertEqual(set(return_rail['widths_nm'].values()), {1000})
        # Both endpoints (2 and 333) fail at this width. Column 45 fits first.
        self.assertEqual(return_rail['via_arrays']['via4']['pad']['columns'], 45)

    def test_pdn_large_die_bounds_nodal_solves(self):
        for width, current, limit in ((80, 0.1, 0.01), (5000, 0.1, 0.01), (5000, 0.1, 20),
                                      (5000, 16.5, 5000), (5000, 16.225795, 3316.9897)):
            spec = budget((current,)*3, (limit,)*3, width=width, height=10)
            with patch('tools.zpdk45_pdn_synth._solve_kcl', wraps=_solve_kcl) as solve, self.subTest(spec=spec):
                if limit == 0.01:
                    self.assertRaisesRegex(ValueError, 'cannot satisfy.*IR/EM budgets', synthesize, spec)
                else:
                    verify_zpdn(synthesize(spec))
                self.assertLessEqual(solve.call_count, 6 if limit == 0.01 else 160)

    def test_pdn_negative_controls(self):
        with self.assertRaisesRegex(ValueError, 'IR/EM budgets'):
            synthesize(budget((1000,)*3, (50,)*3, width=4.5, height=15))
        with self.assertRaisesRegex(ValueError, 'metal area'):
            synthesize(budget((1,)*3, (50,)*3, width=4.5, height=8))
        narrow = synthesize(budget(limits=(25,)*3, height=14))
        self.assertEqual(narrow['rails']['VDDC']['via_arrays']['via9']['pad'], dict(rows=1, columns=2))
        short = synthesize(budget(width=5, height=16, limits=(1.7,)*3))
        ends = short['rails']['VDDC']['via_arrays']['via9']
        self.assertEqual(ends, {'pad': dict(rows=2, columns=1), 'load': dict(rows=2, columns=2)})
        ends['pad']['columns'] = ends['load']['columns'] = 2
        self.assertRaisesRegex(ValueError, 'via9: insufficient inter-array clearance', verify_zpdn, short)
        base = synthesize(budget())
        high = ('corners', 'high')
        for path, value, message in (
            (('rails', 'VDDC', 'via_arrays', 'via9', 'pad'), dict(rows=1, columns=1), 'VDDC: independent KCL IR drop'),
            (('rails', 'VDDC', 'via_arrays', 'via4', 'pad', 'rows'), 1000000, 'array does not fit'),
            (('budget',), budget((1000,)*3, (100000,)*3), 'current-density bound'),
            *((path, 5e-10, 'reported|Reported') for path in (
                ('metal_em_limit_ma_um2',), ('via_em_limit_ma_um2',), (*high, 'max_rel_err'), (*high, 'kcl_residual_a'),
                (*high, 'peak_em_fraction'), (*high, 'ir_drop_mv', 'VDDA'), (*high, 'Z_pdn_ohm', 0, 1))),
        ):
            report = deepcopy(base)
            reduce(getitem, path[:-1], report)[path[-1]] = value
            with self.subTest(path=path):
                self.assertRaisesRegex(ValueError, message, verify_zpdn, report)

    def test_pdn_cli_cross_kernel_output_and_impossible_budget(self):
        def run(*args, check=True, core='Haswell'):
            return subprocess.run([sys.executable, '-B', ROOT/'tools/zpdk45_pdn_synth.py', *args],
                                  env=single_thread_env(extra={'OPENBLAS_CORETYPE': core}), capture_output=True, check=check)
        root, spec = Path(self.enterContext(tempfile.TemporaryDirectory())), budget(width=6000, height=6000)
        chip, report = root/'chip.toml', root/'report.json'
        chip.write_text('[die]\n' + ''.join(f'{k}={v}\n' for k, v in spec['die'].items()) + ''.join(
            "[domains.{}]\nI_max_ma={I_max_ma}\nir_max_mv={ir_max_mv}\n".format(p, **v) for p, v in spec['domains'].items()))
        for command, path, out in [('synthesize', chip, report), ('verify-zpdn', report, root/'verified.json')]:
            write = lambda p: run(command, path, '--out', p)
            self.assertEqual(self.exclusive(write, out, subprocess.CalledProcessError), run(command, path, core='Sandybridge').stdout)
        self.assertEqual(json.loads(report.read_bytes())['budget'], spec)
        impossible, out = root/'impossible.json', root/'failed.json'
        impossible.write_text(json.dumps(budget((100000, 6, 3), (1, 6, 5))))
        refusal = run('synthesize', impossible, '--out', out, check=False)
        self.assertTrue(refusal.returncode and not refusal.stdout and not out.exists())
