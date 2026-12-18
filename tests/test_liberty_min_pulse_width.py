# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the release clock pulse constraints and asynchronous clear bounds."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.digital.tools.check import clean
from checks.liberty import sta
from checks.liberty.oracle import Oracle, checked_netlist
from generators.digital.library import LIBERTY_PATH
from generators.digital.liberty import bench, min_pulse_width as pulse, record, writer
from generators.digital.liberty.config import FINAL_CELLS, ROOT, contracts
from generators.digital.liberty.parse import parse
from generators.digital.liberty.run import Simulator
from generators.digital.stdcells.generate import build, cdl
from generators.klayout import pdk

SOURCE = ROOT/'liberty'
NATIVE_STA = os.environ.get('ZPDK45_TEST_MODE') != 'fast' or shutil.which('sta') is not None


def file_map(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


class ClockPulseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'build').mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=ROOT/'build')))
        cls.base = json.loads((SOURCE/'record.json').read_bytes())
        cls.table = json.loads((SOURCE/pulse.TABLE).read_bytes())
        cls.kit = pdk.build(cls.work/'kit', selected=(6, 0))
        cls.directory = cls.kit/pdk.TIMING_QUALIFICATION
        cls.receipt = record.verify(cls.directory)

    def test_legacy_reemission_and_install_match_shipped_bytes(self):
        old = {name: (SOURCE/name).read_bytes() for name in ('record.json', *self.base['files'])}
        for name, entry in self.base['files'].items():
            text = old[name].decode()
            self.assertEqual(sha256(old[name]).hexdigest(), entry['sha256'])
            self.assertNotIn('min_pulse_width_', text)
            suffix = '__'+entry['view'] if entry['view'] != 'default' else ''
            data, averages = writer._read_library(text, entry['corner'], FINAL_CELLS, pulse.GRID)
            self.assertEqual(writer.emit(data, library_suffix=suffix, parsed_capacitances=averages), text)
            # Bare emission recomputes the rounded mean of independently rounded
            # edges. Its output must be identical with and without explicit opt-out.
            self.assertEqual(writer.emit(data), writer.emit(data, min_pulse_widths=None))
        # Exercise downgrade into an existing installation without altering the
        # class fixture used by the other tests.
        older = self.work/'older'
        shutil.copytree(self.directory, older/pdk.TIMING_QUALIFICATION)
        pdk.build(older, selected=(5, 5))
        self.assertFalse((older/pdk.TIMING_QUALIFICATION).exists())
        self.assertEqual(file_map(older/LIBERTY_PATH), file_map(SOURCE/'v50'))

    def test_projection_adds_clock_attributes_and_bounds_clear_and_latch_tables(self):
        specs = contracts(FINAL_CELLS)
        pins = pulse.clock_pins(specs)
        self.assertEqual(self.receipt['pulse_characterization_sha256'],
                         sha256((SOURCE/pulse.TABLE).read_bytes()).hexdigest())
        self.assertEqual(pins, {'DFF_X1': 'CLK', 'DFF_X2': 'CLK', 'DFF_X4': 'CLK', 'DFFR_X1': 'CLK',
                                'DFFR_X2': 'CLK', 'SDFF_X1': 'CLK', 'DLH_X1': 'G'})
        for name, entry in self.receipt['files'].items():
            corner = self.table['corners'][entry['corner']]
            content = (self.directory/name).read_bytes()
            self.assertEqual(sha256(content).hexdigest(), entry['sha256'])
            self.assertEqual(entry['base_sha256'], self.base['files'][name]['sha256'])
            lib = parse(content.decode())
            for cell in lib.children('cell'):
                cell_name, = cell.args
                for pin in cell.children('pin'):
                    widths = {k: float(v) for k, v in pin.attrs.items()
                              if k.startswith('min_pulse_width_')}
                    if pin.args == (pins.get(cell_name),):
                        self.assertEqual(pin.attrs['clock'], 'true')
                        limits = corner['pulses'][cell_name]
                        self.assertEqual(widths, {f'min_pulse_width_{p}': limits[p]['limit_ps']/1000
                                                  for p in pulse.PHASES})
                        for width in limits.values():
                            self.assertGreaterEqual(width['limit_ps'], self.table['guardband_ps']
                                                    + max(t['bracket_ps'][1] for t in width['trials']))
                    else:
                        self.assertEqual(widths, {})
            old = writer.read_values((SOURCE/name).read_text())
            new = writer.read_values(content.decode())
            self.assertEqual(old.keys(), new.keys())
            for key, value in new.items():
                cell, _, _, timing, kind, slew, load, _ = key
                if timing == 'clear':
                    index = pulse.GRID.slews_ps.index(slew) * len(pulse.GRID.loads_ff) + pulse.GRID.loads_ff.index(load)
                    phases = corner['clear'][cell][index]
                    bound = max(phase[pulse.QUANTITIES.index(kind)] for phase in phases) / 1000
                    self.assertAlmostEqual(value, max(old[key], bound), places=9)
                elif cell == 'DLH_X1' and timing in ('setup_falling', 'hold_falling'):
                    self.assertEqual(value, .256)
                else:
                    self.assertEqual(value, old[key])

    def test_writer_refuses_incomplete_or_nonpositive_pulse_limits(self):
        name = next(iter(self.base['files']))
        data, _ = writer._read_library((SOURCE/name).read_text(), 'tt', FINAL_CELLS, pulse.GRID)
        good = {name: {'high': 25, 'low': 30} for name in pulse.clock_pins(data['cells'])}
        for bad in ({}, dict(good, DFF_X1={'high': 20}), dict(good, DFF_X1={'high': 0, 'low': 30})):
            with self.assertRaisesRegex(ValueError, 'clock pulse width'):
                writer.emit(data, min_pulse_widths=bad)

    def test_projection_refuses_missing_scan_mode_and_reduced_guardband(self):
        name = 'SDFF_X1'
        phases = self.table['corners']['tt']['pulses'][name]
        spec = contracts((name,))[name]
        missing = deepcopy(phases)
        missing['low']['trials'].pop()
        with self.assertRaisesRegex(ValueError, 'scan modes'):
            pulse.pulse_limits(missing, spec)
        reduced = deepcopy(phases)
        reduced['high']['limit_ps'] -= 1
        with self.assertRaisesRegex(ValueError, 'guarded threshold'):
            pulse.pulse_limits(reduced, spec)

    def test_live_ngspice_short_and_published_high_pulse(self):
        binary = pulse.ngspice_program()
        limits = self.table['corners']['ss']['pulses']['DFF_X1']
        sim = Simulator(self.work/'spice', contracts(('DFF_X1',)), 'ss', binary, pulse.GRID)
        short = pulse.observe_pulse(sim, 'DFF_X1', 'high', True, 20, 2, 4)
        width = limits['high']['limit_ps']
        passing = pulse.observe_pulse(sim, 'DFF_X1', 'high', True, width, 2, 4)
        self.assertLess(short['q_peak'], .45)
        self.assertLess(short['q_held'], .45)
        self.assertGreater(passing['q_held'], .85)
        print(f'ngspice SS DFF_X1 20 ps Q peak {short["q_peak"]:.6g} V, '
              f'held {short["q_held"]:.6g} V. {width} ps Q held {passing["q_held"]:.6g} V', flush=True)
        for phase in pulse.PHASES:
            for trial in limits[phase]['trials']:
                rising = trial['edge'] == 'rise'
                lower, upper = trial['bracket_ps']
                args = (trial['slew_ps'], trial['load_ff'], trial['scan'])
                if lower is not None:
                    self.assertFalse(pulse.pulse_passes(sim, 'DFF_X1', phase, rising, lower, *args))
                self.assertTrue(pulse.pulse_passes(sim, 'DFF_X1', phase, rising, upper, *args))
                self.assertTrue(pulse.pulse_passes(sim, 'DFF_X1', phase, rising, limits[phase]['limit_ps'], *args))

    def test_live_clear_in_both_clock_phases_matches_independent_oracle(self):
        work = self.work/'clear'
        work.mkdir()
        model = 'zpdk45_corner.lib'
        shutil.copyfile(ROOT/'models/lib'/model, work/model)
        binary = pulse.ngspice_program()
        oracle = Oracle(work, binary, .9, 125, model, 'ss')
        points = list((slew, load) for slew in pulse.GRID.slews_ps for load in pulse.GRID.loads_ff)
        for name, spec in contracts(pulse.CLEAR_CELLS).items():
            (work/f'{name}.cdl').write_text(checked_netlist(cdl(build(name))))
            arc = next(a for a in spec['measurements'] if a['timing'] == 'clear')
            phases = self.table['corners']['ss']['clear'][name][points.index((20, 1))]
            sim = Simulator(work/f'{name}-bench', {name: spec}, 'ss', binary, pulse.GRID)
            self.assertEqual(pulse.measure_clear(sim, name, 20, 1), phases)
            for clk_low in (False, True):
                result = oracle.timing(name, spec, arc, 'fall', 20, 1, 20, f'{name}-{clk_low}', clk_low=clk_low)
                self.assertIsNotNone(result)
                for key, expected in zip(('delay', 'transition'), phases[clk_low]):
                    self.assertAlmostEqual(result[key]*1000, expected, delta=.06)
            self.assertGreater(phases[1][1], phases[0][1])
            print(f'ngspice SS {name} 20 ps / 1 fF clear delay, fall (ps) {phases}', flush=True)

    def test_clear_deck_clock_phase_controls(self):
        args = ('DFFR_X1', 'clear', False, 20, 1)
        kwargs = dict(corner='ss', grid=pulse.GRID)
        self.assertEqual(bench.sequential_deck(*args, **kwargs), bench.sequential_deck(*args, **kwargs, clk_low=False))
        for measurement, rising, phase in (('clear', False, 1), ('clock', True, True)):
            with self.subTest(measurement=measurement, phase=phase):
                with self.assertRaisesRegex(ValueError, 'Outside sequential bench'):
                    bench.sequential_deck('DFFR_X1', measurement, rising, 20, 1, **kwargs, clk_low=phase)

    def test_live_latch_gate_actually_closes_during_low_pulse(self):
        name = 'DLH_X1'
        sim = Simulator(self.work/'latch', contracts((name,)), 'ss', pulse.ngspice_program(), pulse.GRID)
        limit = self.table['corners']['ss']['pulses'][name]['low']
        trial = max(limit['trials'], key=lambda trial: trial['bracket_ps'][1])
        rising = trial['edge'] == 'rise'
        args = (trial['slew_ps'], trial['load_ff'], trial['scan'])
        self.assertFalse(pulse.pulse_passes(sim, name, 'low', rising, .25, *args))
        self.assertTrue(pulse.pulse_passes(sim, name, 'low', rising, limit['limit_ps'], *args))

    @unittest.skipUnless(NATIVE_STA, 'OpenSTA is optional in the fast suite')
    def test_live_opensta_rejects_short_high_and_low_pulses(self):
        work = self.work/'sta'
        work.mkdir()
        (work/'test.v').write_text('module top(input D, CLK, output Q);\n'
                                  'DFF_X1 u0 (.D(D), .CLK(CLK), .Q(Q));\nendmodule\n')
        name = next(name for name, entry in self.receipt['files'].items()
                    if entry['corner'] == 'ss' and entry['view'] in ('max', 'default'))
        limits = self.table['corners']['ss']['pulses']['DFF_X1']
        high, low = (limits[p]['limit_ps'] for p in pulse.PHASES)
        for phase, high_ps, low_ps, expected in (
                ('high', 20, 1000, 'VIOLATED'),
                ('high', max(40, high+10), 1000, 'MET'),
                ('low', high+1000, 20, 'VIOLATED'),
                ('low', high+1000, max(40, low+10), 'MET')):
            with self.subTest(phase=phase, high_ps=high_ps, low_ps=low_ps):
                (work/'test.tcl').write_text(f'read_liberty {{{self.directory/name}}}\n'
                    'read_verilog test.v\nlink_design top\n'
                    f'create_clock -name ck -period {(high_ps+low_ps)/1000} '
                    f'-waveform {{0 {high_ps/1000}}} [get_ports CLK]\n'
                    'report_check_types -min_pulse_width -verbose -digits 6\nexit\n')
                result = subprocess.run([sta.program(), '-exit', 'test.tcl'], cwd=work,
                                        capture_output=True, text=True, timeout=30)
                self.assertTrue(clean(result, allow_readline=True), result.stdout + result.stderr)
                self.assertIn('Pin: u0/CLK\nCheck: sequential_clock_pulse_width', result.stdout)
                required = re.findall(r'([.\d]+)\s+required pulse width \((high|low)\)', result.stdout)
                self.assertEqual(required, [(f'{limits[phase]["limit_ps"]/1000:.6f}', phase)], result.stdout)
                matches = re.findall(r'([-+.\d]+)\s+slack \((VIOLATED|MET)\)', result.stdout)
                self.assertEqual(len(matches), 1, result.stdout)
                slack, verdict = matches[0]
                self.assertEqual(verdict, expected)
                self.assertAlmostEqual(float(slack)*1000, (high_ps if phase == 'high' else low_ps)
                                       - limits[phase]['limit_ps'], places=3)
                print(f'OpenSTA SS DFF_X1 {phase} slack {float(slack)*1000:+.3f} ps ({verdict})', flush=True)
