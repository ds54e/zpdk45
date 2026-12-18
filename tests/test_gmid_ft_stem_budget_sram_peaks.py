# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test MOS gain, mirrored rail taps, converter current provenance and SRAM read stress."""
from hashlib import sha256
import json
from math import pi
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.mixed.converter import supply_budget as budget
from examples.sram.bit import bench, terminal_peaks
from generators.sram import v45_sram_kib
from models.fit import gm_id_lut as lut
from tests.test_kit_release import assert_sram_receipt
from tools import mirrored_flow_ir_em as flow


class LiveMeasurements(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_short_circuit_gain_crossing(self):
        card = lut.SealedCard('nfet_core')
        point = lut.Bias(20e-6, 1.5e-6, .60, .01)
        path = self.work / 'table.npz'
        lut.generate_lut(path, card, [point.w], [point.l], [point.vgs], [point.vds])
        table = lut.Table(path)
        self.assertEqual(table.metadata['schema_version'], 1)
        self.assertEqual(table.metadata['ft_definition'], 'gm / (2*pi*Cgg) quasi-static approximation')
        op = lut.measure_points(lut.BatchEvaluator(), card, (point,))
        approximation = table.arrays['ft'].item()
        self.assertEqual(approximation, (op['gm'] / (2 * pi * op['cgg_terminal'])).item())
        crossing = lut.measure_short_circuit_ft(card, point)
        self.assertAlmostEqual(approximation / 1e6, 25.45, delta=.25)
        self.assertAlmostEqual(crossing / 1e6, 29.31, delta=.25)
        self.assertGreaterEqual(crossing / approximation, 1.12)
        self.assertLessEqual(crossing / approximation, 1.15)
        with self.assertRaisesRegex(ValueError, 'No falling unity'):
            lut.measure_short_circuit_ft(card, point, frequency_hz=(1., 1e6))
        card_path, grid, replay = (self.work / name for name in ('card.json', 'grid.json', 'replay.npz'))
        card_path.write_text(json.dumps({'family': card.family}))
        grid.write_text(json.dumps({
            'grids': {'core': dict(W=[point.w], L=[point.l], Vgs=[point.vgs], Vds=[point.vds])},
            'tables': {'nfet_core.tt': table.metadata['sha256']},
        }))
        subprocess.run([sys.executable, lut.__file__, card_path, grid, replay, '--check-manifest'],
                       check=True, timeout=30)
        self.assertEqual(replay.read_bytes(), path.read_bytes())

    def test_short_circuit_gain_respects_sweep_endpoints(self):
        card = lut.SealedCard('nfet_core')
        point = lut.Bias(20e-6, 1.5e-6, .60, .01)
        with self.assertRaisesRegex(ValueError, 'No falling unity'):
            lut.measure_short_circuit_ft(card, point, frequency_hz=(28.73e6, 29.39e6))
        for lower in (29.39e6, 20e6):
            with self.subTest(lower=lower):
                crossing = lut.measure_short_circuit_ft(card, point, frequency_hz=(lower, 29.40e6))
                self.assertGreaterEqual(crossing, lower)
                self.assertLessEqual(crossing, 29.40e6)
                self.assertAlmostEqual(crossing / 1e6, 29.397849, delta=.0001)
        for limits in ((float('nan'), 29.4e6), (29.39e6, float('inf'))):
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, 'finite'):
                lut.measure_short_circuit_ft(card, point, frequency_hz=limits)

    def test_short_circuit_gain_accepts_rounded_sweep_endpoints(self):
        card = lut.SealedCard('nfet_core')
        point = lut.Bias(20e-6, 1.5e-6, .60, .01)
        estimate = lut.measure_short_circuit_ft(card, point)
        for lower, upper in ((.9 * estimate, 1.1 * estimate), (1e6, estimate)):
            with self.subTest(lower=lower, upper=upper):
                crossing = lut.measure_short_circuit_ft(card, point, frequency_hz=(lower, upper))
                self.assertGreaterEqual(crossing, lower)
                self.assertLessEqual(crossing, upper)

    def test_mirrored_loads_at_drawn_stem(self):
        # These stem measurements use the one-cut grid and the earlier metal1 gate.
        self.enterContext(patch.object(flow, 'kit_version', return_value=(5, 5)))
        inputs = flow.Inputs()
        plan = flow.layout_plan(inputs)
        for pitch, current, expected in ((12, 12, .8914), (15, 11.9, .9965), (15, 12, 1.0049)):
            with self.subTest(pitch_um=pitch, cell_ua=current):
                work = self.work / f'{pitch}-{current}'
                work.mkdir()
                grid = flow.power_grid(plan, inputs, strap_pitch_um=pitch)
                result = flow.check_ir_em_grid(work, plan, grid, cell_ua=current)
                self.assertEqual(result['stem_x_nm'], 310)
                key = 'max_m1_current_density_ma_per_um'
                self.assertAlmostEqual(result[key], expected, delta=.0003)
                self.assertEqual(result['passed'], expected < 1)
                self.assertEqual(result['violations'], [key] if expected > 1 else [])
                self.assertFalse((work / 'mesh/voltages.dat').exists())

    def test_mirrored_grid_rejects_empty_data_and_cleans_scratch(self):
        inputs = flow.Inputs()
        plan = flow.layout_plan(inputs)
        grid = flow.power_grid(plan, inputs)
        read = flow.read_voltages
        with patch.object(flow, 'read_voltages', side_effect=lambda _, nodes: read('', nodes)):
            with self.assertRaisesRegex(ValueError, 'exactly one ngspice operating point'):
                flow.check_ir_em_grid(self.work, plan, grid)
        self.assertFalse((self.work / 'mesh/voltages.dat').exists())
        self.assertFalse((self.work / 'ir-em-receipt.json').exists())

    def test_constant_supply_read_terminal_peaks(self):
        result = terminal_peaks.run(self.work, bench.spice_command())
        self.assertEqual(result['tool_versions']['ngspice'], '44.2')
        for corner, expected in (('tt', 1.027), ('ss', .928), ('ff', 1.123)):
            with self.subTest(corner=corner):
                row = result['measurements']['corners'][corner]
                self.assertEqual([row['readbacks'][bit]['sensed_bit'] for bit in ('0', '1')], [0, 1])
                peaks = row['terminal_peaks']
                for key in ('max_q_v', 'max_qb_v', 'max_vgs_v'):
                    self.assertAlmostEqual(peaks[key], expected, delta=.001)
                self.assertEqual(peaks['limit_v'], 1.1)
                self.assertIs(peaks['within_core_envelope'], expected < 1.1)
        self.assertGreater(result['measurements']['corners']['ff']['terminal_peaks']['max_vgs_v'], 1.1)
        controls = result['measurements']['controls']
        self.assertEqual({name: row['detected'] for name, row in controls.items()},
                         {'missed_write': True, 'weak_pull_down': True})

    def test_sram_terminal_peaks_preserve_sealed_compile_receipts(self):
        self.assertEqual(sha256(Path(bench.__file__).read_bytes()).hexdigest(),
                         '0fa2834a095e2a5082ac5c3cb069be664fa694bfebb33082840e1da34cfbe2da')
        summary = v45_sram_kib.ROOT / 'models/lib/v45_receipts/sram_kib_summary.json'
        records = {record['size']: record for record in json.loads(summary.read_text())['compile']}
        for size in ('64x16', '128x64'):
            with self.subTest(size=size):
                bundle = self.work/size
                v45_sram_kib.publish('compile', size, 'none', bundle)
                assert_sram_receipt(self, v45_sram_kib.ROOT, bundle, records[size])

    def test_converter_current_record_binds_bias_and_models(self):
        record = budget.read_record()
        pdk = self.work / 'pdk'
        models = pdk / 'libs.tech/ngspice'
        models.mkdir(parents=True)
        netlists = budget.measurement_netlists(self.work, pdk)
        for path in netlists.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        model_names = [name for name, _ in budget.converter.selectors(budget.converter.CORNER)]
        for name in model_names:
            copyfile(budget.converter.ROOT / 'models/lib' / name, models / name)

        def verify():
            # The three generated CDL digests come from the sealed sweep.
            hashes = budget.measurement_hashes(netlists)
            hashes.update({key: record['input_hashes'][key] for key in netlists})
            budget.verify_current_record(record, hashes, '44.2')

        verify()
        benches = budget.converter.benches
        self.assertEqual(benches.BENCH_SAMPLING['bias_a'], 10e-6)
        with patch.dict(benches.BENCH_SAMPLING, bias_a=20e-6):
            with self.assertRaisesRegex(AssertionError, 'Stale current record for comparator_bias'):
                verify()
        bench_source = self.work / 'benches.py'
        stock = Path(benches.__file__).read_text()
        changed = stock.replace('"bias_a": 10e-6', '"bias_a": 20e-6', 1)
        self.assertNotEqual(stock, changed)
        bench_source.write_text(changed)
        with patch.object(benches, '__file__', str(bench_source)):
            with self.assertRaisesRegex(AssertionError, 'Stale current record for analog_benches'):
                verify()
        for name in model_names:
            with self.subTest(model=name):
                with (models / name).open('ab') as stream:
                    stream.write(b'\n* changed library\n')
                with self.assertRaisesRegex(AssertionError, 'Stale current record for model_'):
                    verify()
                copyfile(budget.converter.ROOT / 'models/lib' / name, models / name)
