# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test inverter condition coverage and invocation readback without ngspice."""
from contextlib import redirect_stdout
from dataclasses import astuple
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 4), 'analog conditions require kit version 1.4')
class AnalogConditionMatrixTests(unittest.TestCase):
    def setUp(self):
        from checks.examples.conditions import circuit, probe, selection
        from examples.analog.sim import netlist

        self.circuit = circuit
        self.probe = probe
        self.selection = selection
        build = circuit.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        self.checkout = self.work / 'checkout copy'
        self.kit = self.checkout / 'build/pdk'
        libdir = self.kit / 'libs.tech/ngspice'
        libdir.mkdir(parents=True)
        for name in ('zpdk45_mc.lib', 'zpdk45_corner.lib', 'zpdk45_passive.lib'):
            shutil.copyfile(circuit.ROOT / 'models/lib' / name, libdir / name)
        installed = self.kit / circuit.NETLIST
        installed.parent.mkdir(parents=True)
        installed.write_text(netlist.render(netlist.load('inv')), encoding='utf-8')
        self.text = circuit.installed_netlist(self.kit)
        self.nominal = circuit.prepare(circuit.NOMINAL, self.kit, self.text)
        self.references = {27: {'tt': (-0.002, 0.002), 'ss': (-0.001, 0.001),
                                'ff': (-0.003, 0.003), 'fs': (-0.003, 0.001), 'sf': (-0.001, 0.003)}}
        self.resistances = {27: 55}

    def prepare(self, corner):
        return self.circuit.prepare(self.selection.Condition(corner, 27), self.kit, self.text)

    def read(self, run, invocation):
        return self.circuit.read(run, invocation, self.references, self.resistances)

    def readback(self, point):
        t = point.temperature_c
        values = (t, *self.references[t][point.corner], -1 / self.resistances[t])
        return ' '.join(self.probe.COLUMNS) + '\n' + ' '.join(map(str, values)) + '\n'

    def waveform(self, *, upturn=True, first_output=1):
        rows = ['v-sweep input_v output_v']
        for i in range(201):
            vin = i * .005
            vout = 1 - vin
            if i == 0:
                vout = first_output
            elif i == 1 and upturn:
                vout = first_output + 1e-12
            rows.append(f'{vin:.3f} {vin:.3f} {vout:.15g}')
        return '\n'.join(rows) + '\n'

    def simulate(self, run, *, reading=True, wave=True, status=0, deck=None):
        executable = Path('ngspice')

        def child(argv, *, cwd, **kwargs):
            self.assertEqual(argv, [executable, '-n', '-Dno_spinit', '-b', 'circuit.cir'])
            self.assertEqual(kwargs['timeout'], 300)
            self.assertEqual(list(cwd.iterdir()), [cwd / 'circuit.cir'])
            if reading is not None:
                text = self.readback(run.point) if reading is True else reading
                (cwd / self.probe.READBACK).write_text(text, encoding='ascii')
            if wave is not None:
                text = self.waveform() if wave is True else wave
                (cwd / run.metadata['waveform']).write_text(text, encoding='ascii')
            return subprocess.CompletedProcess(argv, status, stdout='')

        with patch.object(self.probe.subprocess, 'run', side_effect=child):
            return self.probe.simulate(executable, self.work, 'inverter', run.deck if deck is None else deck)

    def test_generated_deck_preserves_the_installed_inverter_and_bench(self):
        from examples.analog.sim import benches

        run = self.prepare('fs')
        self.assertEqual(run.deck.count(self.text), 1)
        self.assertIn('VDD vdd vss 1.0\n', run.deck)
        self.assertIn(f'X{self.probe.PROBE_PREFIX}n ', run.deck)
        self.assertIn(f'X{self.probe.PROBE_PREFIX}p ', run.deck)
        libdir = self.kit / 'libs.tech/ngspice'
        self.assertEqual([line for line in run.deck.splitlines() if line.startswith(('.lib', '.temp'))], [
            f'.lib "{libdir / "zpdk45_corner.lib"}" fs',
            f'.lib "{libdir / "zpdk45_passive.lib"}" typ', '.temp 27'])
        original, meta = benches.deck('inv_dc', self.text, 'fs', 27, libdir)
        _, controls = original.split('\n.control\n')
        commands, _, _ = controls.partition('\nquit 0\n')
        self.assertTrue(run.deck.endswith('\n'.join((
            '.control', *self.probe.readback_commands(), commands, 'quit', '.endc', '.end', ''))))
        self.assertEqual(run.metadata, meta)
        row = self.read(run, self.simulate(run))
        self.assertEqual(row['requested'], {'corner': 'fs', 'temperature_c': 27})
        self.assertEqual(row['libraries'], [{'library': 'zpdk45_corner.lib', 'section': 'fs'},
                                            {'library': 'zpdk45_passive.lib', 'section': 'typ'}])
        self.assertEqual(row['measured']['temperature_c'], 27)
        self.assertEqual(row['measured']['n_current_a'], self.references[27]['fs'][0])
        self.assertEqual(row['measured']['p_current_a'], self.references[27]['fs'][1])
        self.assertEqual(row['measured']['resistance_ohm'], self.resistances[27])
        self.assertEqual(row['circuit']['points'], 201)

    def test_device_form_and_shipped_inventory(self):
        from checks.examples.conditions import check

        card = next(line for line in self.text.splitlines() if line.startswith('XMN '))
        tabbed = self.text.replace(card, '\t'.join(card.split()), 1)
        fs, sf = (self.circuit.prepare(self.selection.Condition(corner, 27), self.kit, tabbed)
                  for corner in ('fs', 'sf'))
        completed = {run.point: (run, self.simulate(run)) for run in (fs, sf)}
        changed = self.simulate(fs, deck=fs.deck.replace(fs.cards[0], sf.cards[0], 1))
        with patch.object(self.probe, 'simulate', return_value=changed):
            controls = check.inverter_controls(Path('ngspice'), self.work, self.kit, tabbed, completed,
                                               self.references, self.resistances)
        self.assertIn(dict(control='direct-mos', diagnostic='DIRECT_TYPICAL_MOS: nfet_core', detected=True), controls)
        with self.assertRaisesRegex(ValueError, '^DIRECT_MOS_SUBSTITUTION_FAILED:'):
            check.direct_mos_fixture(self.text.replace('XMN ', 'XN ', 1))

        for text, diagnosis in (
            (self.text.replace('VDD VSS IN OUT', 'VDD VSS OUT IN'), 'INVERTER_PORT_INVENTORY'),
            (self.text.replace('w=0.000001 ', 'w=0.0000010025 '), 'INVERTER_DEVICE_INVENTORY'),
        ):
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(ValueError, f'^{diagnosis}$'):
                self.circuit.prepare(self.nominal.point, self.kit, text)

    def test_refused_installed_circuit_is_a_registered_failure(self):
        from checks import common
        from checks.examples.conditions import check

        (self.kit / self.circuit.NETLIST).write_text(check.direct_mos_fixture(self.text), encoding='utf-8')
        report = self.work / 'report.json'
        with (patch.object(check, 'ROOT', self.checkout),
              patch.object(common, 'BUILD', self.work / 'reports'),
              patch.object(sys, 'argv', ['check.py', '--out', str(report)]),
              patch.object(self.probe, 'pinned_ngspice', return_value=(Path('ngspice'), 'test')),
              patch.object(check, 'references_for', return_value={}),
              patch.object(self.probe, 'simulate') as simulate,
              patch.object(check, 'electrical_controls') as controls,
              redirect_stdout(StringIO())):
            self.assertEqual(common.main(check.NAME, check.run), 1)

        simulate.assert_not_called()
        controls.assert_not_called()
        result = json.loads(report.read_text())
        self.assertEqual(result['status'], 'fail')
        self.assertEqual(result['counts']['inverter_curves_verified'], 0)
        self.assertIn('DIRECT_TYPICAL_MOS: nfet_core', result['error'])
        refusals = result['measurements']['refusals']
        self.assertCountEqual([refusal for refusal in refusals if 'DIRECT_TYPICAL_MOS' in refusal], [
            f'{point.corner}/{point.temperature_c}: DIRECT_TYPICAL_MOS: nfet_core' for point in self.circuit.POINTS])

    def test_refused_measurement_keeps_verified_rows(self):
        from checks.common import CheckFailure
        from checks.examples.conditions import check

        row = self.read(self.nominal, self.simulate(self.nominal))
        refusal = 'fs/27: WAVEFORM_MISSING'
        with (patch.object(check, 'ROOT', self.checkout),
              patch.object(self.probe, 'pinned_ngspice', return_value=(Path('ngspice'), 'test')),
              patch.object(check, 'references_for', return_value={}),
              patch.object(check, 'measure_inverters', return_value=([row], {}, [refusal])),
              patch.object(check, 'electrical_controls') as controls,
              self.assertRaisesRegex(CheckFailure, 'WAVEFORM_MISSING') as failure):
            check.run(self.work)

        controls.assert_not_called()
        self.assertEqual(failure.exception.counts['inverter_curves_verified'], 1)
        self.assertEqual(failure.exception.measurements['clean'], [row])
        self.assertIn(refusal, failure.exception.measurements['refusals'])

    def test_wrong_section_and_extra_control_command(self):
        fs, sf = self.prepare('fs'), self.prepare('sf')
        invocation = self.simulate(fs, deck=fs.deck.replace(fs.cards[0], sf.cards[0], 1))
        with self.assertRaisesRegex(self.probe.ReadbackError, '^SECTION_MISMATCH:') as error:
            self.read(fs, invocation)
        self.assertIn('libs.tech/ngspice/zpdk45_corner.lib fs', str(error.exception))
        self.assertIn('libs.tech/ngspice/zpdk45_corner.lib sf', str(error.exception))
        self.assertNotIn(str(self.kit), str(error.exception))

        invocation = self.simulate(fs, deck=fs.deck.replace('\nop\n', '\nop\nreset\n', 1))
        with self.assertRaisesRegex(self.probe.ReadbackError, '^DECK_MISMATCH$'):
            self.read(fs, invocation)

    def test_swapped_skew_readbacks_under_original_keys(self):
        fs, sf = self.prepare('fs'), self.prepare('sf')
        for run, other in ((fs, sf), (sf, fs)):
            invocation = self.simulate(run, reading=self.readback(other.point))
            with self.subTest(point=run.point), self.assertRaises(self.probe.ReadbackError) as error:
                self.read(run, invocation)
            self.assertEqual(error.exception.code, 'MOS_CORNER_MISMATCH')
            self.assertIn(f'matched corners {(other.point.corner,)}', str(error.exception))
            self.assertIn("mismatched polarities ('n', 'p')", str(error.exception))

    def test_only_nominal_requires_the_existing_exact_outcome(self):
        run = self.nominal
        row = self.read(run, self.simulate(run))
        self.assertEqual(row['circuit']['failed_checks'], ['inv_not_nonincreasing'])
        for wave in (self.waveform(upturn=False), self.waveform(first_output=.8)):
            with self.subTest(first_rows=wave.splitlines()[:3]), self.assertRaisesRegex(
                    self.probe.ReadbackError, '^INVERTER_OUTCOME_MISMATCH:'):
                self.read(run, self.simulate(run, wave=wave))
        other = self.prepare('fs')
        row = self.read(other, self.simulate(other, wave=self.waveform(first_output=.8)))
        self.assertEqual(row['circuit']['low_input_output_v'], .8)
        self.assertNotIn('failed_checks', row['circuit'])

    def test_malformed_waveform_and_failed_child(self):
        run = self.nominal
        good = self.waveform()
        for wave, diagnosis in (
            (good.replace('0.000 0.000 1', '0.000 0.000 NaN'), 'nonfinite'),
            (good.replace('input_v', 'wrong_v'), 'waveform_header'),
            (good.replace('0.205 0.205 ', '0.206 0.206 '), 'dc_grid'),
            ('\n'.join(good.splitlines()[:-1]), 'point_count'),
        ):
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(
                    self.probe.ReadbackError, f'^WAVEFORM_INVALID: {diagnosis}$'):
                self.read(run, self.simulate(run, wave=wave))
        with self.assertRaisesRegex(self.probe.ReadbackError, '^SIMULATOR_EXIT: 1$'):
            self.read(run, self.simulate(run, status=1))

    def test_missing_new_output_cannot_reuse_an_earlier_run(self):
        run = self.nominal
        old = self.simulate(run)
        self.read(run, old)
        for omission, diagnosis in (({'wave': None}, 'WAVEFORM_MISSING'),
                                    ({'reading': None}, 'READBACK_MISSING')):
            new = self.simulate(run, **omission)
            self.assertNotEqual(new.directory, old.directory)
            self.assertEqual(new.directory.parent, old.directory.parent)
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(self.probe.ReadbackError, f'^{diagnosis}$'):
                self.read(run, new)
        self.read(run, old)

    def test_exact_pair_inventory_ignores_order(self):
        points = [(corner, t) for corner in ('tt', 'ss', 'ff', 'fs', 'sf') for t in (-40, 27, 125)]
        self.assertCountEqual([astuple(point) for point in self.circuit.POINTS], points)
        rows = [dict(requested=dict(corner=corner, temperature_c=t)) for corner, t in points]
        extra = dict(requested=dict(corner='tt', temperature_c=28))
        for changed, errors in (
            (rows, []),
            (reversed(rows), []),
            (rows[1:], ['MISSING_CONDITION: tt/-40']),
            (rows[1:]+[rows[1]], ['MISSING_CONDITION: tt/-40', 'DUPLICATE_CONDITION: tt/27']),
            (rows+[extra], ['UNEXPECTED_CONDITION: tt/28']),
        ):
            self.assertEqual(self.circuit.inventory_errors(changed), errors)
