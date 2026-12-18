# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.common import single_thread_env
from checks.liberty.check import ngspice_path
from checks.liberty.oracle import Oracle, checked_netlist
from checks.liberty.validation import CELL_BLOCK
from generators.digital import library
from generators.digital.liberty import bench, config, min_pulse_width as pulse, record, writer
from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.parse import parse
from generators.digital.liberty.run import Simulator
from generators.digital.stdcells.generate import build, cdl
from generators.klayout import pdk, release
from generators.pcells.passive import PassiveInputs
from generators.pcells.zpdk45_pcells import cap_mom_v40
from generators.pex.rules import EPSILON_0_F_PER_M, load_stack


ROOT = config.ROOT
CELL = 'DLH_X1'
GRID = config.GRIDS['pilot']


def pinned_ngspice():
    binary = ngspice_path()
    version = subprocess.check_output([binary, '--version'], text=True, timeout=30)
    if not re.search(r'\bngspice-44\.2(?![\w.])', version):
        raise ValueError('Expected pinned ngspice 44.2')
    return binary


def capture(sim, load, setup, hold, rising=True, slew=2, gate_slew=2, step=.1):
    deck = bench.sequential_deck(CELL, 'capture', rising, slew, load, clock_slew_ps=gate_slew,
                                 setup_ps=setup, hold_ps=hold, grid=GRID, corner=sim.corner, step_ps=step)
    deck = deck.replace('.end\n', '.meas tran q_peak max v(Q) from=1.5n to=4n\n'
                        '.meas tran q_late find v(Q) at=4.9n\n.end\n')
    log = sim.execute(deck)
    readings = {name: float(value) for name, value in
                re.findall(r'(?m)^\s*(y_before|y_after|q_peak|q_late)\s*=\s*(\S+)', log)}
    return log, readings


class LatchLoadBound(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(TemporaryDirectory()))
        kit = cls.work/'kit'
        pdk.install_timing(kit, root=ROOT, selected=(6, 0))
        cls.installed = kit/pdk.TIMING_QUALIFICATION
        cls.libraries = library.read(cls.installed)

    def test_release_projection_and_downgrade(self):
        source = ROOT/'liberty'
        baseline = json.loads((source/'record.json').read_bytes())
        projected = record.verify(self.installed)
        limits = projected['dlh_x1_capture_limits']
        self.assertEqual((limits['setup_ps'], limits['hold_ps']), (256, 256))
        self.assertEqual(limits['base_files_sha256'],
                         {name: row['sha256'] for name, row in baseline['files'].items()})
        pulse_views, _ = pulse.project_pulse_widths(source, baseline)
        for name, entry in projected['files'].items():
            with self.subTest(view=name):
                original = pulse_views[name].decode()
                bounded = (self.installed/name).read_text()
                self.assertEqual(sha256(bounded.encode()).hexdigest(), entry['sha256'])
                def without_latch(text):
                    return CELL_BLOCK.sub(lambda m: '' if m[1] == CELL else m[0], text)
                self.assertEqual(without_latch(original), without_latch(bounded))
                latch, = [c for c in parse(bounded).children('cell') if c.args == (CELL,)]
                output, = [p for p in latch.children('pin') if p.args == ('Q',)]
                self.assertEqual(float(output.attrs['max_capacitance'])*1000, 16)
                old_values, new_values = map(writer.read_values, (original, bounded))
                self.assertEqual(old_values.keys(), new_values.keys())
                for key, old in old_values.items():
                    if key[0] == CELL and key[3] in ('setup_falling', 'hold_falling'):
                        self.assertEqual(new_values[key], limits[key[3].split('_')[0] + '_ps']/1000)
                        self.assertGreater(new_values[key], old)
                    else:
                        self.assertEqual(new_values[key], old)

        downgraded = self.work/'downgrade'
        for selected in ((6, 1), (5, 5), (5, 0), (4, 5), (4, 0)):
            with self.subTest(release=selected):
                folder = pdk.install_timing(downgraded, root=ROOT, selected=selected)
                expected = source/'v50' if selected >= (5, 0) else source
                self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()},
                                 {p.name: p.read_bytes() for p in expected.iterdir()
                                  if p.name == 'record.json' or p.suffix == '.lib'})
                qualification = downgraded/pdk.TIMING_QUALIFICATION
                if selected >= (6, 0):
                    for name in ('record.json', *baseline['files']):
                        self.assertEqual((qualification/name).read_bytes(), (self.installed/name).read_bytes())
                else:
                    self.assertFalse(qualification.exists())

    def test_changed_qualification_inputs_and_tables_are_refused(self):
        receipt = deepcopy(self.libraries.record)
        receipt['inputs']['cells'][CELL]['netlist'] = '0'*64
        self.assertRaisesRegex(ValueError, 'qualification inputs changed', pulse.dlh_capture_limits, receipt)
        text = self.libraries.path('ss').read_text()
        with self.assertRaisesRegex(ValueError, 'DLH_X1 constraint table exceeds'):
            pulse.bound_dlh_capture(text.replace('values ("0.256, ', 'values ("0.300, ', 1), GRID.slews_ps)

    def test_verifier_refuses_rehashed_changes_to_either_projection(self):
        target = self.work/'changed'
        target.mkdir()
        receipt = self.libraries.record
        liberty = self.libraries.path('ss')
        for name in receipt['files']:
            (target/name).write_bytes((self.installed/name).read_bytes())
        text = liberty.read_text()
        for projected, changed in (('values ("0.256, ', 'values ("0.255, '),
                                   ('min_pulse_width_high : ', 'unused_pulse_width_high : ')):
            with self.subTest(projected=projected):
                self.assertIn(projected, text)
                payload = text.replace(projected, changed, 1).encode()
                (target/liberty.name).write_bytes(payload)
                altered = deepcopy(receipt)
                altered['files'][liberty.name]['sha256'] = sha256(payload).hexdigest()
                (target/'record.json').write_bytes(json_bytes(altered))
                with self.assertRaisesRegex(ValueError, 'Liberty files are stale or incomplete') as caught:
                    record.verify(target)
                self.assertEqual(str(caught.exception.__cause__), f'Changed projected Liberty file {liberty.name}')

    def test_live_slow_latch_capture(self):
        lib = self.libraries.path('ss')
        setup_key = (CELL, 'G', 'D', 'setup_falling', 'rise_constraint', 2, 2, '')
        setup = writer.read_values(lib.read_text())[setup_key]*1000
        loads = (4, 8)
        binary = pinned_ngspice()
        specs = config.contracts((CELL,))
        sim = Simulator(self.work/'ss', specs, 'ss', binary, GRID)
        work = self.work/'independent-ss'
        work.mkdir()
        model = 'zpdk45_corner.lib'
        (work/model).write_bytes((ROOT/'models/lib'/model).read_bytes())
        (work/(CELL+'.cdl')).write_text(checked_netlist(cdl(build(CELL))))
        voltage, temperature, _ = config.corner_conditions('ss')
        oracle = Oracle(work, binary, voltage, temperature, model, 'ss')
        self.assertGreater(setup, 50)
        for load in loads:
            with self.subTest(load=load):
                log, result = capture(sim, load, setup, 512)
                self.assertGreaterEqual(bench.measurements(log)['y_after'], .85)
                self.assertAlmostEqual(result['y_after'], result['q_late'], places=3)
                _, legacy = capture(sim, load, 50, 512)
                for margin, readings in ((setup, result), (50, legacy)):
                    independent = oracle.latch_capture(CELL, specs[CELL], True, margin, 512,
                                                       2, 2, load, f'latch-{load}-{margin:g}')
                    for quantity, measured in independent.items():
                        self.assertAlmostEqual(measured, readings[quantity], delta=.001)
                if load == 8:
                    self.assertLess(legacy['q_peak'], .45)
                    self.assertLess(legacy['y_after'], .05)
                else:
                    self.assertGreaterEqual(legacy['y_after'], .85)

    def test_live_paired_limits_at_grid_boundaries(self):
        binary = pinned_ngspice()
        limits = self.libraries.record['dlh_x1_capture_limits']
        for corner in config.CORNERS:
            sim = Simulator(self.work/('paired-' + corner), config.contracts((CELL,)), corner, binary, GRID)
            endpoint = limits['max_capacitance_ff']
            for rising, slew, gate_slew, load in ((True, 160, 2, endpoint), (False, 2, 160, endpoint),
                                                 (True, 160, 160, .25), (False, 160, 160, .25)):
                with self.subTest(corner=corner, load=load, rising=rising):
                    _, result = capture(sim, load, limits['setup_ps'], limits['hold_ps'],
                                        rising, slew, gate_slew, step=1)
                    self.assertAlmostEqual(result['y_after'], sim.voltage if rising else 0, delta=.05)
                    self.assertAlmostEqual(result['y_after'], result['q_late'], places=3)


class MomDirectGap(unittest.TestCase):
    def test_live_ac_short_and_long_mom(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        binary = pinned_ngspice()
        rows = {r['name']: r for r in load_stack()['rows']}
        args = dict(bottom='metal4', top=5, fingers=2)
        inputs = PassiveInputs(ROOT, args['bottom'], args['top'])
        nm = float(inputs.dbu_nm)
        gap = float(inputs.value('space', 'metal4'))*nm
        coefficient = sum(EPSILON_0_F_PER_M * rows[layer]['eps_r']['value']
                          * (rows[layer]['top_nm']['value'] - rows[layer]['bottom_nm']['value'])*1e-9
                          for layer in ('metal4', 'metal5'))
        for length in (280, 8000):
            floor = coefficient*((length-gap)/gap + 2)
            legacy = cap_mom_v40(**args, L=length, kit_version=(5, 5))
            fixed = cap_mom_v40(**args, L=length, kit_version=(6, 0))
            self.assertAlmostEqual((fixed.model.main_cap_f-legacy.model.main_cap_f)/coefficient, 2)
            for device in (legacy, fixed):
                for substrate in ('sub', '0'):
                    dc_path = 'R_sub sub 0 1e15\n' if substrate == 'sub' else ''
                    deck = ('MOM direct-gap check\n' + device.spice()
                            + f'Xcap p 0 {substrate} cap_mom_v40\n' + dc_path
                            + 'Vtest p 0 dc 0 ac 1\n.temp 27\n.control\nset numdgt=12\n'
                              'ac lin 1 1Meg 1Meg\nprint imag(i(Vtest))\nquit\n.endc\n.end\n')
                    path = root/'mom.cir'
                    path.write_text(deck)
                    log = subprocess.check_output([binary, '-n', '-b', path.name], cwd=root,
                                                  env=single_thread_env(), text=True, timeout=30)
                    cap = -float(re.search(r'imag\(i\(vtest\)\)\s*=\s*(\S+)', log)[1])/(2*math.pi*1e6)
                    with self.subTest(length=length, substrate=substrate, fixed=device is fixed):
                        if device is legacy and length == 280:
                            self.assertLess(cap, floor)
                        else:
                            self.assertGreater(cap, floor)

    def test_pcell_source_projection(self):
        path = 'generators/pcells/zpdk45_pcells.py'
        marker = 'facing_width_over_gap'
        for selected in ((3, 0), (4, 0), (4, 5), (5, 0), (5, 5)):
            with self.subTest(release=selected):
                self.assertNotIn(marker, release.installed_text(path, selected))
        self.assertIn(marker, release.installed_text(path, (6, 0)))
