# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test the operating-point probe without calling ngspice."""
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 4), 'analog conditions require kit version 1.4')
class AnalogConditionProbeTests(unittest.TestCase):
    def setUp(self):
        from checks.examples.conditions import probe, selection

        self.probe = probe
        self.temperature = selection.TEMPERATURES_C[1]
        self.point = selection.Condition('fs', self.temperature)
        self.resistance = 800.0
        self.references = {'tt': (-0.002, 0.002), 'ss': (-0.001, 0.001),
                           'ff': (-0.003, 0.003), 'fs': (-0.003, 0.001), 'sf': (-0.001, 0.003)}
        self.reading = probe.Reading(self.temperature, *self.references['fs'],
                                     -probe.SUPPLY_V / self.resistance)

    def readback(self, columns=None, row=None):
        if columns is None:
            columns = self.probe.COLUMNS
        if row is None:
            row = (self.reading.temperature_c, *self.reading.currents, self.reading.resistor_current_a)
        return ' '.join(columns) + '\n' + ' '.join(map(str, row)) + '\n'

    def test_insertion_preserves_circuit_and_analysis(self):
        deck = 'Core deck\nVother input 0 1\nRother input 0 500\n.control\ntran 1n 3n\n.endc\n.end\n'
        inserted = self.probe.insert_probes(deck).splitlines()
        original = deck.splitlines()
        self.assertEqual(inserted[0], original[0])
        self.assertEqual(inserted[-len(original[1:]):], original[1:])
        private = self.probe.PROBE_PREFIX
        self.assertIn(f'B{private}thermometer {private}temp 0 V=temper', inserted)
        self.assertIn(f'X{private}resistor {private}res 0 res_poly W=100 L=500', inserted)
        for p, sign in (('n', 1), ('p', -1)):
            node = private + p
            self.assertIn(f'V{node}_d {node}_d 0 {sign * self.probe.SUPPLY_V / 2:g}', inserted)
            self.assertIn(f'V{node}_g {node}_g 0 {sign * self.probe.SUPPLY_V:g}', inserted)
            mos, = (line for line in inserted if line.startswith('X'+node+' '))
            self.assertEqual(mos.split()[1:6], [node+'_d', node+'_g', '0', '0', p+'fet_core_x'])
            self.assertEqual(dict(token.split('=') for token in mos.split()[6:]),
                             {'w': '1e-06', 'l': '2e-07', 'nf': '1', 'm': '1',
                              'as': '0', 'ad': '0', 'ps': '0', 'pd': '0'})
        commands = self.probe.readback_commands()
        self.assertEqual(commands.count('op'), 1)
        self.assertEqual(commands[-1].split(), ['wrdata', self.probe.READBACK, *self.probe.COLUMNS[1:]])

    def test_refuses_case_insensitive_node_element_and_vector_collisions(self):
        name = self.probe.PROBE_PREFIX
        for card in (f'Rother {name.upper()}N_D 0 1k', f'V{name}N_D arbitrary 0 0',
                     f'.subckt circuit a\n+ {name}temp', f'.control\nlet {name}n_current_a = 1'):
            with self.subTest(card=card), self.assertRaisesRegex(ValueError, '^RESERVED_PROBE_NAME:'):
                self.probe.insert_probes(f'Title\n{card}\n.end\n')

    def test_requires_one_finite_operating_point_with_exact_named_columns(self):
        columns = self.probe.COLUMNS
        text = self.readback()
        header, row = text.splitlines()
        self.assertEqual(self.probe.read_operating_point(text),
                         (self.temperature, *self.reading.currents, self.reading.resistor_current_a))
        for bad, code in (
            (header+'\n', 'READBACK_ROW_COUNT'),
            (text+row+'\n', 'READBACK_ROW_COUNT'),
            (self.readback((*columns[:-1], columns[0])), 'READBACK_COLUMNS'),
            (self.readback((*columns, 'extra')), 'READBACK_COLUMNS'),
            (self.readback(columns[::-1]), 'READBACK_COLUMNS'),
            (self.readback(row=(27, -0.003, 0.001)), 'READBACK_COLUMN_COUNT'),
            (self.readback(row=(27, -0.003, 0.001, -0.02, 0)), 'READBACK_COLUMN_COUNT'),
            (self.readback(row=('NaN', -0.003, 0.001, -0.02)), 'READBACK_NONFINITE'),
            (self.readback(row=('1e999', -0.003, 0.001, -0.02)), 'READBACK_NONFINITE'),
            (self.readback(row=('2_7', -0.003, 0.001, -0.02)), 'READBACK_NUMBER'),
        ):
            with self.subTest(code=code, text=bad), self.assertRaisesRegex(self.probe.ReadbackError, '^'+code+'$'):
                self.probe.read_operating_point(bad)

    def test_rejects_exit_zero_with_simulator_diagnostics(self):
        self.probe.require_success(0, 'Circuit: error amplifier\nNo. of Data Rows : 1')
        for log, status, code in (
            ('Warning: redefinition of .subckt nfet_core_x, ignored', 0, 'SIMULATOR_REDEFINITION'),
            ('Unable to find definition of model nfet_core', 0, 'SIMULATOR_ERROR'),
            ('could not find a valid modelname', 0, 'SIMULATOR_ERROR'),
            ('Simulation interrupted due to error!', 0, 'SIMULATOR_ERROR'),
            ('tran simulation(s) aborted\nNo. of Data Rows : 1', 0, 'SIMULATOR_ERROR'),
            ('Note: No ".plot", ".print", or ".fourier" lines; no simulations run', 0, 'SIMULATOR_ERROR'),
            ('DC solution failed -', 0, 'SIMULATOR_ERROR'),
            ('Warning: singular matrix: check node vdd', 0, 'SIMULATOR_ERROR'),
            ('Warning: Dynamic gmin stepping failed', 0, 'SIMULATOR_ERROR'),
            ('doAnalyses: OP: Timestep too small', 0, 'SIMULATOR_ERROR'),
            ('Fatal error in ngspice', 0, 'SIMULATOR_ERROR'),
            ('No. of Data Rows : 1', 1, 'SIMULATOR_EXIT'),
        ):
            with self.subTest(log=log), self.assertRaisesRegex(self.probe.ReadbackError, '^'+code+':'):
                self.probe.require_success(status, log)

    def test_batch_invocation_refuses_timeout(self):
        executable = Path('ngspice')
        deck = 'Timeout fixture\n.end\n'
        expected_command = [executable, '-n', '-Dno_spinit', '-b', 'circuit.cir']
        partial_log = b'Circuit: timeout fixture\n'
        failure = subprocess.TimeoutExpired(expected_command, 300, output=partial_log)
        with TemporaryDirectory() as directory, patch.object(self.probe.subprocess, 'run', side_effect=failure) as run:
            with self.assertRaisesRegex(self.probe.ReadbackError, '^SIMULATOR_TIMEOUT: timeout$'):
                self.probe.simulate(executable, directory, 'timeout', deck)
            run.assert_called_once()
            self.assertEqual(run.call_args.args, (expected_command,))
            self.assertEqual(run.call_args.kwargs['timeout'], 300)
            self.assertEqual(run.call_args.kwargs['stderr'], subprocess.STDOUT)
            cwd = run.call_args.kwargs['cwd']
            self.assertEqual(cwd.parent, Path(directory).resolve())
            self.assertEqual((cwd / 'circuit.cir').read_text(), deck)
            self.assertEqual((cwd / 'ngspice.log').read_bytes(), partial_log)

    def test_duplicate_load_requires_two_warnings_clean_exit_and_finite_readback(self):
        from checks.examples.conditions import check

        n = 'Warning: redefinition of .subckt nfet_core_x, ignored'
        p = 'Warning: redefinition of .subckt pfet_core_x, ignored'
        abort = 'Error: unknown subckt: xcircuit missing\nsimulation(s) aborted'
        clean = 'No. of Data Rows : 1'
        valid = self.readback()
        with TemporaryDirectory() as directory:
            path = Path(directory)
            for status, lines, text, detected, diagnostic in (
                (0, (n, p, clean), valid, True, 'SIMULATOR_REDEFINITION'),
                (1, (n, abort), valid, False, 'SIMULATOR_ERROR'),
                (0, (n, p, abort), valid, False, 'SIMULATOR_ERROR'),
                (1, (n, p, clean), valid, False, 'SIMULATOR_EXIT'),
                (0, (n, clean), valid, False, 'DUPLICATE_LOAD_WARNINGS'),
                (0, (n, p, p, clean), valid, False, 'DUPLICATE_LOAD_WARNINGS'),
                (0, (n, p, 'Warning: redefinition of .subckt res_poly, ignored', clean),
                 valid, False, 'SIMULATOR_REDEFINITION'),
                (0, (n, p, clean), self.readback(row=('NaN', 0, 0, 0)), False, 'READBACK_NONFINITE'),
            ):
                with self.subTest(status=status, lines=lines, text=text):
                    (path / self.probe.READBACK).write_text(text)
                    row = check.duplicate_result(self.probe.Invocation(status, '\n'.join(lines), path))
                    self.assertEqual(row['detected'], detected)
                    self.assertEqual(row['diagnostic'].split(':', 1)[0], diagnostic)

    def test_requires_disjoint_closed_intervals_for_every_pair(self):
        # The requested corner is well separated even when two other corners
        # overlap. Their intervals overlap before either centre enters the other.
        refs = dict(self.references, tt=(0, 0), ss=(2*self.probe.CURRENT_ABS_A, 0))
        with self.assertRaisesRegex(ValueError, '^AMBIGUOUS_CORNER_REFERENCES: tt, ss$'):
            self.probe.evaluate(self.point, self.reading, refs, self.resistance)
        refs = dict(self.references, tt=(1, 1), ss=(1+1.5*self.probe.CURRENT_REL, 1))
        with self.assertRaisesRegex(ValueError, '^AMBIGUOUS_CORNER_REFERENCES: tt, ss$'):
            self.probe.reference_intervals(refs)
        refs['ss'] = (refs['ss'][0], 2)
        self.probe.reference_intervals(refs)
        del refs['ff']
        with self.assertRaisesRegex(ValueError, '^INCOMPLETE_CORNER_REFERENCES$'):
            self.probe.reference_intervals(refs)

    def test_matches_signed_currents_and_reports_polarity(self):
        def evaluate(reading):
            return self.probe.evaluate(self.point, reading, self.references, self.resistance)

        self.assertEqual(evaluate(self.reading), self.probe.Evaluation(('fs',), (), ()))
        sf = replace(self.reading, n_current_a=self.references['sf'][0], p_current_a=self.references['sf'][1])
        self.assertEqual(evaluate(sf), self.probe.Evaluation(('sf',), ('n', 'p'), ('MOS_CORNER_MISMATCH',)))
        wrong_n = replace(self.reading, n_current_a=-self.reading.n_current_a)
        self.assertEqual(evaluate(wrong_n), self.probe.Evaluation((), ('n',), ('MOS_CORNER_MISMATCH',)))
        wrong_p = replace(self.reading, p_current_a=-self.reading.p_current_a)
        self.assertEqual(evaluate(wrong_p), self.probe.Evaluation((), ('p',), ('MOS_CORNER_MISMATCH',)))

    def test_applies_temperature_and_resistance_bands_independently(self):
        band = self.probe.TEMPERATURE_ABS_C
        resistor_band = self.probe.libraries.R_TOL
        close_current = self.reading.resistor_current_a / (1 + resistor_band/2)
        far_current = self.reading.resistor_current_a / (1 + 2*resistor_band)
        wrong_temp = replace(self.reading, temperature_c=self.temperature + 2*band)
        wrong_res = replace(self.reading, resistor_current_a=-self.reading.resistor_current_a)
        for reading, expected in (
            (replace(self.reading, temperature_c=self.temperature + band/2), ()),
            (replace(self.reading, resistor_current_a=close_current), ()),
            (replace(self.reading, resistor_current_a=far_current), ('RESISTOR_MISMATCH',)),
            (wrong_temp, ('TEMPERATURE_MISMATCH',)),
            (wrong_res, ('RESISTOR_MISMATCH',)),
            (replace(wrong_temp, resistor_current_a=0), ('TEMPERATURE_MISMATCH', 'RESISTOR_MISMATCH')),
        ):
            with self.subTest(reading=reading):
                self.assertEqual(self.probe.evaluate(self.point, reading, self.references,
                                                     self.resistance).diagnostics, expected)

    def test_derives_reference_signs_independently(self):
        from models.corner.loader import amplitudes, offsets

        magnitude = offsets(amplitudes(self.probe.ROOT))
        n, p = float(magnitude['n']), float(magnitude['p'])
        self.assertEqual(self.probe.reference_shifts(),
                         {'tt': (0, 0), 'ss': (n, -p), 'ff': (-n, p), 'fs': (-n, -p), 'sf': (n, p)})

    def test_reference_shifts_follow_changed_tolerances_without_a_built_kit(self):
        from models.corner.loader import offsets

        with TemporaryDirectory() as directory:
            root = Path(directory)
            targets = root / 'models/targets'
            targets.mkdir(parents=True)
            for filename, row_id, amount in (('nmos.json', 'N-S-02', 19), ('pmos.json', 'P-S-02', 43)):
                rows = json.loads((self.probe.ROOT / 'models/targets' / filename).read_text())
                target, = (row for row in rows if row['id'] == row_id)
                target['tolerance'].update(amount=amount, text=f'± {amount} mV')
                (targets / filename).write_text(json.dumps(rows))
            shifts = self.probe.reference_shifts(root)
        magnitudes = offsets({'n': Decimal('0.019'), 'p': Decimal('0.043')})
        n, p = float(magnitudes['n']), float(magnitudes['p'])
        self.assertEqual(shifts, {'tt': (0, 0), 'ss': (n, -p), 'ff': (-n, p), 'fs': (-n, -p), 'sf': (n, p)})

    def test_temperature_control_requires_all_three_measurement_mismatches(self):
        from checks.examples.conditions import check, selection

        hot = selection.TEMPERATURES_C[-1]
        point = replace(self.point, temperature_c=hot)
        hot_refs = {corner: (n/2, p/2) for corner, (n, p) in self.references.items()}
        build = self.probe.ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as directory:
            path = Path(directory)
            (path / self.probe.READBACK).write_text(self.readback())
            invocation = self.probe.Invocation(0, 'No. of Data Rows : 1', path)
            for refs, resistance, diagnostics, detected in (
                (hot_refs, 2*self.resistance,
                 ('MOS_CORNER_MISMATCH', 'TEMPERATURE_MISMATCH', 'RESISTOR_MISMATCH'), True),
                (self.references, 2*self.resistance, ('TEMPERATURE_MISMATCH', 'RESISTOR_MISMATCH'), False),
                (hot_refs, self.resistance, ('MOS_CORNER_MISMATCH', 'TEMPERATURE_MISMATCH'), False),
                (self.references, self.resistance, ('TEMPERATURE_MISMATCH',), False),
            ):
                with self.subTest(diagnostics=diagnostics):
                    references = {self.temperature: self.references, hot: refs}
                    resistances = {self.temperature: self.resistance, hot: resistance}
                    row = check.temperature_control_result(point, invocation, references, resistances, self.temperature)
                    self.assertEqual(row['diagnostics'], diagnostics)
                    self.assertEqual(row['matched_at_simulated_temperature'], (point.corner,))
                    self.assertEqual(row['detected'], detected)
