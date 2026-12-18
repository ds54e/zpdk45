# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live cell characterization probes and SRAM waveform negative controls."""
from copy import deepcopy
from dataclasses import asdict
from math import ulp
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import numpy as np

from checks.examples.conditions.probe import pinned_ngspice
from generators.digital.liberty import bench, config, record, run
from generators.digital.liberty.characterize import independent, release
from generators.digital.liberty.characterize.shipped_inputs import (
    SHIPPED_POWER_SOURCES, TIMING_BENCH, TIMING_BENCH_BEFORE_GUARDS,
)
from generators.digital.liberty.parse import parse
from generators.digital.power import bench as power_bench, inventory, record as power_record
from generators.digital.power.liberty import tables
from generators.sram.contract import resolve_member
from generators.sram.timing import power
from generators.sram.timing.standby_convergence import standby_drift
from generators.sram.timing.stimulus import _spice_nodes
from generators.sram.timing.sweep import port_waves
from tools import m2_liberty_reseal as reseal
from tools import multicell_fast_harness as fast


class CellProbes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary, version = pinned_ngspice()
        if version != '44.2':
            raise AssertionError('These observations require ngspice 44.2')
        build = config.ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=build)))
        names = ('DFF_X1', 'DFFR_X1', 'SDFF_X1', 'BUF_X1', 'BUF_X4')
        cls.specs = config.contracts(names)
        cls.ss = run.Simulator(cls.work / 'ss', cls.specs, 'ss', cls.binary, config.GRIDS['pilot'])
        cls.tt = run.Simulator(cls.work / 'tt', cls.specs, 'tt', cls.binary)

    def measure(self, log, name):
        values = re.findall(rf'(?m)^\s*{name}\s*=\s*(\S+)', log)
        self.assertEqual(len(values), 1, log)
        return float(values[0])

    def test_scan_enable_static_pin_driver(self):
        spec = self.specs['SDFF_X1']
        fixed = {'D': 1, 'SI': 0}
        for missing in fixed:
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, 'static buffer driver'):
                bench.dff_deck(False, 65, 512, 4, slew_ps=80, clock_slew_ps=2,
                               corner='ss', grid=self.ss.grid, cell='SDFF_X1', step_ps=.25,
                               pins=spec['inputs'], pulse_pin='SE', output_rising=True,
                               fixed={pin: bit for pin, bit in fixed.items() if pin != missing},
                               static_driver='BUF_X1')
        for driver, setup, captured in ((None, 56, True), ('BUF_X1', 56, False),
                                        ('BUF_X1', 65, True), ('BUF_X4', 56, True)):
            with self.subTest(driver=driver, setup=setup):
                deck = bench.dff_deck(False, setup, 512, 4, slew_ps=80, clock_slew_ps=2,
                                      corner='ss', grid=self.ss.grid, cell='SDFF_X1', step_ps=.25,
                                      pins=spec['inputs'], pulse_pin='SE', fixed=fixed,
                                      output_rising=True, static_driver=driver)
                label = f'scan-{driver}-{setup}'
                result = self.ss.timing(deck, True, sequential=True, probe=True, label=label)
                self.assertEqual(result is not None, captured)
                log = (self.ss.directory / f'{label}.log').read_text()
                self.assertLess(self.measure(log, 'y_before'), .1 * self.ss.voltage)
                self.assertAlmostEqual(self.measure(log, 'y_after'), captured * self.ss.voltage,
                                       delta=.1 * self.ss.voltage)
        with self.assertRaisesRegex(ValueError, 'static buffer driver'):
            bench.dff_deck(True, 40, 512, 4, cell='DFFR_X1', pins=('D', 'CLK', 'RN'),
                           static_driver='INV_X1', fixed={'RN': 1})

    def test_joint_setup_hold(self):
        def capture(rising, setup, hold, load):
            values = self.ss.sequential('DFF_X1', 'capture', rising, 2, 80, load, setup, hold, probe=True)
            return values['delay'] if values is not None else None

        for setup, hold, expected in ((22, 3, False), (22, 512, True),
                                       (512, 3, True), (35, 3, True)):
            with self.subTest(setup=setup, hold=hold):
                self.assertEqual(bench.joint_capture(capture, True, setup, hold), expected)

    def test_shared_data_kickback(self):
        for driver, captured in (('BUF_X1', 1), ('BUF_X4', 0)):
            with self.subTest(driver=driver):
                bank = [f'Xbank{i} D CLK Q{i} VDD VSS DFF_X1\nCbank{i} Q{i} 0 4f'
                        for i in range(10)]
                stimulus = bench.at_corner('\n'.join([
                    'Shared data input and opposite-phase sampler', '.include DFF_X1.cdl',
                    f'.include {driver}.cdl', '.lib zpdk45.lib tt', '.temp 27', '.options tnom=27 method=gear',
                    'VDD VDD 0 1', 'VSS VSS 0 0',
                    'VA A 0 PWL(0 1 600p 1 602p 0)',
                    'VCLK CLK 0 PWL(0 0 299p 0 301p 1 990p 1 1010p 0)',
                    'Vsample SAMPLE 0 PWL(0 0 1021p 0 1025p 1)',
                    f'Xdriver A D VDD VSS {driver}', *bank,
                    'Xsample D SAMPLE Q VDD VSS DFF_X1', 'Csample Q 0 4f',
                    '.tran 0.25p 1.6n 0 0.25p', '.meas tran d_before find v(D) at=850p',
                    '.meas tran d_peak max v(D) from=850p to=1250p',
                    '.meas tran q_after find v(Q) at=1490p', '.end', '',
                ]), 'tt')
                log = self.tt.execute(stimulus)
                self.assertLess(self.measure(log, 'd_before'), .1)
                peak = self.measure(log, 'd_peak')
                self.assertAlmostEqual(self.measure(log, 'q_after'), captured, delta=.1)
                if captured:
                    self.assertGreater(peak, .5)
                else:
                    self.assertLess(peak, .40)

    def test_reset_assertion_capacitance_switches_q(self):
        case = next(case for case in bench.cap_leak_plan(self.specs)
                    if case['cell'] == 'DFFR_X1' and case['source'] == 'RN')
        observed = []
        for selected, label in (((4, 5), 'old'), ((6, 0), 'switching')):
            with self.subTest(selected=selected):
                self.tt.execute(bench.power_deck(case, 'fall', self.specs, label, selected=selected), label)
                wave = bench.read_wave((self.tt.directory / f'{label}.wave').read_text())
                before = next(row[4] for row in wave if row[0] >= 1.9e-9)
                after = next(row[4] for row in wave if row[0] >= 2.4e-9)
                if label == 'switching':
                    self.assertGreater(before, .9)
                else:
                    self.assertLess(before, .1)
                self.assertLess(after, .1)
                observed.append(bench.charge_capacitance(wave, False) * 1000)
        self.assertAlmostEqual(observed[0], .437, delta=.025)
        self.assertGreater(observed[1], .55)
        self.assertAlmostEqual(observed[1], .590, delta=.025)
        for case in bench.cap_leak_plan({'DFFR_X1': self.specs['DFFR_X1']}):
            for edge in case['edges']:
                if (case['source'], edge) != ('RN', 'fall'):
                    self.assertEqual(bench.power_deck(case, edge, self.specs, 'same', selected=(6, 0)),
                                     bench.power_deck(case, edge, self.specs, 'same', selected=(4, 5)))

    def test_reset_leakage_converges_to_independent_dc(self):
        cell = 'DFFR_X1'
        spec = self.specs[cell]
        state = {'D': 0, 'CLK': 1, 'RN': 0}
        folder = self.work / 'leakage'
        # Replay the frozen power producer's Euler CDL and model corner.
        _, corners, _ = reseal.verified_inputs(None)
        sim = run.Simulator(folder, {cell: spec}, 'ff', self.binary)
        (folder / power_bench.power_model('ff')).write_bytes(corners)
        (folder / 'dut.cdl').write_bytes(reseal.cell_view(cell)[0])
        historical, _ = power_bench.static(folder, self.binary, cell, spec, 'ff', state, 0,
                                          selected=(4, 0))
        result, _ = power_bench.static(folder, self.binary, cell, spec, 'ff', state, 0,
                                      selected=(6, 0))
        initial = self.measure((folder / 'event.log').read_text(), 'initial_bias')
        self.assertAlmostEqual(initial * 1e9, 3.720, delta=.01)
        self.assertAlmostEqual(historical['leakage_w'] * 1e9, 3.720, delta=.01)
        header = power_bench.static_deck(cell, spec, 'ff', state, 0, selected=(4, 0)).split('.control\n')[0]
        for pin, bit in state.items():
            header = re.sub(rf'(?m)^VIN_{pin} .*$', f'VIN_{pin} {pin} 0 {bit * 1.1:g}', header)
        dc = header + '.control\nop\nlet dc_bias = -1.1 * i(VDD)\nprint dc_bias\nquit\n.endc\n.end\n'
        reference = self.measure(sim.execute(dc, 'dc'), 'dc_bias')
        self.assertAlmostEqual(reference * 1e9, 2.422, delta=.01)
        self.assertAlmostEqual(result['leakage_w'], reference, delta=.02 * reference)


class CharacterizationGuards(unittest.TestCase):
    @patch.object(independent, 'kit_version', return_value=(6, 0))
    def test_scan_si_capacitance_uses_selected_input(self, _version):
        self.assertEqual(independent.scan_cap_side(('SI', 'SE'), 'SI'), {'SE': 1})
        inputs = ''.join(f'pin ({pin}) {{ direction : input; capacitance : {cap}; }}'
                         for pin, cap in (('D', '0.002263'), ('SI', '0.002266'), ('SE', 0), ('CLK', 0), ('RN', 0)))
        text = 'library (fixture) { cell (SDFFR_X1) {' + inputs + 'pin (Q) { direction : output; } } }'
        independent.verify_scan_si_capacitance(parsed := parse(text))
        self.assertRaisesRegex(ValueError, 'SDFFR_X1: SI capacitance', independent.verify_scan_si_capacitance, parse(text.replace('0.002266', '0.000223')))
        with TemporaryDirectory() as work, patch.object(independent.ScanOracle, 'scalar') as scalar:
            for pin, side in dict(D={}, SE=dict(SI=1, RN=1), SI=dict(SE=1, RN=1), RN=dict(D=1, SE=0)).items():
                key = ('SDFFR_X1', pin, pin, 'capacitance', ('fall' if pin == 'RN' else 'rise') + '_capacitance', 40, 4, '')
                args = Path(work), 'tt', parsed, key, 'unused', 0
                independent.measure_key(*args)
                self.assertEqual(scalar.call_args.args[1]['arcs'], [dict(source=pin, side=side)])
            parsed.groups[0].groups[:3] = reversed(parsed.groups[0].groups[:3])
            self.assertRaisesRegex(ValueError, 'terminal order mismatch', independent.measure_key, *args)

    def test_v60_internal_power_floor(self):
        spec = {'output': 'Y'}
        event = inventory.Event('A', (('A', 0),), 0, 1, 'rise', 'logic_output')
        row = dict(event=asdict(event), slew_ps=20, load_ff=4, internal_j=-.58e-15)
        piece = dict(events=[row], header={'cell': 'CLKBUF_X4', 'mode': 'production'}, leakage=[])
        for value in (-.58e-15, -1e-15):
            row['internal_j'] = value
            groups, _ = tables.payload(piece, spec, selected=(6, 0))
            self.assertEqual(groups[0].values_j['rise'], ((value,),))
        for name, value in (('CLKBUF_X4', -3.959e-15), ('FA_X1', -23.181e-15),
                            ('CLKBUF_X4', float('nan')), ('FA_X1', float('inf'))):
            piece['header']['cell'], row['internal_j'] = name, value
            with self.subTest(name=name, value=value):
                with self.assertRaisesRegex(ValueError, rf'{name}.*pin=Y.*edge=rise.*slew_ps=20.*load_ff=4.*value_fj='):
                    tables.payload(piece, spec, selected=(6, 0))
                tables.payload(piece, spec, selected=(5, 5))

    def test_identical_netlist_power_parity(self):
        def grid(value):
            return (tables.Table('Y', 'A', '', (20,), (4,), {'rise': ((value,),), 'fall': ((0.,),)}),)

        pairs = dict(name_a='BUF_X4', name_b='CLKBUF_X4')
        tables.verify_identical_netlist_power_parity(grid(0.), grid(.02e-15), **pairs)
        for bad in (grid(.55e-15), grid(5.45e-15), ()):
            with self.assertRaisesRegex(ValueError, 'BUF_X4/CLKBUF_X4: internal_power parity'):
                tables.verify_identical_netlist_power_parity(grid(0.), bad, **pairs)
        with self.assertRaisesRegex(ValueError, 'BUF_X4/CLKBUF_X4: internal_power parity grid mismatch'):
            tables.overlay('', {'BUF_X4': (grid(0.), ()), 'CLKBUF_X4': ((), ())}, selected=(6, 0))

    def test_final_receipt_rejects_unknown_compatible_source_revisions(self):
        shipped = config.ROOT / 'liberty'
        receipt, common = release.published_final(shipped), release.common_inputs('final')
        for name in (TIMING_BENCH, *(f'generators/digital/liberty/characterize/{module}.py'
                                     for module in ('independent', 'release', 'shipped_inputs'))):
            with self.subTest(source=name):
                changed = deepcopy(common)
                changed['files'][name] = record.digest((config.ROOT / name).read_bytes() + b'\n')
                with patch.object(release, 'common_inputs', return_value=changed):
                    with self.assertRaisesRegex(ValueError, 'Final release inputs or selection changed'):
                        release.verify_final(shipped, receipt)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in SHIPPED_POWER_SOURCES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((config.ROOT / name).read_bytes())
            with patch.object(release, 'ROOT', root):
                self.assertEqual(release.verify_final(shipped, receipt), receipt)
                for name in SHIPPED_POWER_SOURCES:
                    with self.subTest(source=name):
                        path = root / name
                        raw = path.read_bytes()
                        try:
                            path.write_bytes(raw + b'\n')
                            with self.assertRaisesRegex(ValueError, 'Final release inputs or selection changed'):
                                release.verify_final(shipped, receipt)
                        finally:
                            path.write_bytes(raw)

    def test_power_binding_pins_only_known_legacy_sources(self):
        shipped = config.ROOT / 'liberty'
        binary = Mock(spec=Path)
        binary.read_bytes.return_value = b'ngspice fixture'
        read_bytes = Path.read_bytes
        names = ('generators/digital/power/bench.py', 'generators/digital/power/record.py')
        with patch.object(record, 'verify', return_value=release.published_final(shipped)):
            for name in names:
                path = config.ROOT / name
                historical, compatible = SHIPPED_POWER_SOURCES[name]

                def changed_bytes(candidate):
                    raw = read_bytes(candidate)
                    return raw + b'\n' if candidate == path else raw

                with self.subTest(source=name), patch.object(power_record, 'kit_version') as selected:
                    selected.return_value = (5, 5)
                    binding = power_record.binding(shipped, binary, {})
                    self.assertEqual(binding['common']['inputs'][name], historical)
                    with patch.object(Path, 'read_bytes', changed_bytes):
                        with self.assertRaisesRegex(ValueError, 'Unrecognized shipped power source'):
                            power_record.binding(shipped, binary, {})
                    selected.return_value = (6, 0)
                    binding = power_record.binding(shipped, binary, {})
                    self.assertEqual(binding['common']['inputs'][name], compatible)

    def test_fast_receipt_accepts_only_the_proven_bench_change(self):
        bench_path, fast_path = fast.SOURCE_PATHS
        hashes = fast._source_hashes(config.ROOT)
        receipt = {'source_hashes': {**hashes, bench_path: TIMING_BENCH_BEFORE_GUARDS}}
        self.assertTrue(fast.verify_sources(receipt))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (bench_path, fast_path):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((config.ROOT / name).read_bytes())
            self.assertTrue(fast.verify_sources(receipt, root))
            with (root / bench_path).open('ab') as stream:
                stream.write(b'\n')
            with self.assertRaisesRegex(fast.EquivalenceError, 'Source hash mismatch'):
                fast.verify_sources(receipt, root)

    def test_reset_clock_power_keeps_both_data_states(self):
        spec = inventory.plan(('DFFR_X1',))['DFFR_X1']
        rows = [dict(event=asdict(event), slew_ps=20, load_ff=4,
                     internal_j=5.86e-16 if dict(event.before)['D'] else 6.94e-16)
                for event in inventory.events('DFFR_X1', spec)
                if event.kind == 'clock_input' and not dict(event.before)['RN']]
        piece = dict(events=rows, header={'mode': 'production'}, leakage=[])
        for version, expected in (((5, 5), {'!RN': 6.94e-16}),
                                  ((6, 0), {'!D & !RN': 6.94e-16, 'D & !RN': 5.86e-16})):
            with self.subTest(version=version):
                groups, _ = tables.payload(piece, spec, selected=version)
                for edge in ('rise', 'fall'):
                    self.assertEqual({group.when: group.values_j[edge][0][0] for group in groups}, expected)

    def test_standby_window_drift(self):
        windows = {(5750., 6750.): .1382, (6750., 7750.): .1382 * .881,
                   (54750., 55750.): .0972, (55750., 56750.): .0972 * .99975}
        def average(a, b):
            return windows[a, b]

        with self.assertRaisesRegex(ValueError, r'drift -11\.900% exceeds 1\.000%'):
            standby_drift(average, 7750.)
        self.assertAlmostEqual(standby_drift(average, 56750.), -.00025)
        with self.assertRaisesRegex(ValueError, 'positive standby leakage'):
            standby_drift(lambda a, b: float('nan'), 7750.)

    def test_standby_window_drift_at_one_percent(self):
        for prior, latest, expected in ((100., 101., .01), (100e-9, 101e-9, .01),
                                        (100., 99., -.01), (100 * 1e-9, 99 * 1e-9, -.01)):
            with self.subTest(prior=prior, latest=latest):
                samples = iter((prior, latest))
                self.assertAlmostEqual(standby_drift(lambda *_: next(samples), 2000.), expected)
        for prior, latest in ((100e-9, 101.01e-9), (100e-9, 98.99e-9),
                              (ulp(0.), 2 * ulp(0.))):
            with self.subTest(prior=prior, latest=latest):
                samples = iter((prior, latest))
                with self.assertRaisesRegex(ValueError, 'drift .* exceeds'):
                    standby_drift(lambda *_: next(samples), 2000.)

    def test_nonread_waveforms_refuse_dout_pulse(self):
        contract = resolve_member('ZPDK45_SRAM_4X2')
        nodes = _spice_nodes(contract)
        cases = (power.PowerCase('training', 'tt', 'write', 'cycling', 20, 2.),
                 power.PowerCase('training', 'tt', 'idle', 'cycling', 20, 2.),
                 power.PowerCase('standby', 'tt', 'idle', 'stopped', 20., 2., 0))
        for case in cases:
            with self.subTest(mode=case.mode, kind=case.kind):
                plan = power.power_schedule(contract, case)
                self.assertTrue(all(count == power.Counts(0, 0) for count in plan.dout_activity))
                self.assertFalse(any(mode == 'read' and time < plan.window_ps[1]
                                     for time, (mode, _, _) in plan.commands[2 * len(plan.initial_words):]))
                _, signals = power.power_deck(contract, case)
                driven = port_waves(contract, plan.commands, plan.end_ps, clock_events=plan.clock)
                pulse = plan.window_ps[0] + 100
                times = set(range(0, int(plan.end_ps) + 1, int(plan.point.max_step_ps)))
                times.update(t for points in driven.values() for t, _ in points)
                times.update((pulse, pulse + 10, pulse + 100, pulse + 110))
                times = sorted(times)
                columns = {f'v({nodes[pin]})': points for pin, points in driven.items()}
                outputs = [f'v({nodes[pin]})' for pin in reversed(contract.port_bits['DOUT'])]
                for bit, signal in enumerate(outputs):
                    points = [(0., 0.), *((stop - plan.point.period_ps / 2, float((word >> bit) & 1))
                                          for stop, _, word in plan.readbacks)]
                    # Preserve the last read level after each transition until the next read.
                    holds = [point for (start, value), (stop, _) in zip(points, points[1:])
                             for point in ((start, value), (stop - 10, value))]
                    columns[signal] = [*holds, points[-1]]
                columns['i(vsupply)'] = [(0., -1e-7), (plan.end_ps, -1e-7)]
                header = 'time ' + ' '.join(signals) + '\n'
                values = [np.interp(times, *zip(*columns[signal])) for signal in signals]
                times = np.array(times)
                for fault in (False, True):
                    if fault:
                        lane = values[signals.index(outputs[-1])]
                        mask = (pulse + 10 <= times) & (times <= pulse + 100)
                        lane[mask] = 1 - lane[mask]
                    rows = [' '.join(map(str, row)) for row in zip(times * 1e-12, *values)]
                    raw = (header + '\n'.join(rows) + '\n').encode()
                    if fault:
                        with self.assertRaisesRegex(ValueError, 'DOUT.*transitions differ from the piece schedule'):
                            power._scheduled_power_waveform(contract, plan, signals, 1., raw)
                    else:
                        power._scheduled_power_waveform(contract, plan, signals, 1., raw)
