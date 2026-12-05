# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Routed comparator campaign, receipt, and pinned native-tool checks."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.common import ROOT, write_json
from checks.contract_core import EvidenceError
from checks.mixed import comparator_pex_check as check
from examples.analog import comparator_pex as pex
from examples.analog.sim import benches


class ComparatorCampaignTest(unittest.TestCase):
    def test_campaign_grid_and_disjoint_shards(self):
        smoke = pex.campaign(True, check.supplies_for(True, None))
        self.assertEqual(len(smoke), 9)
        self.assertEqual({(p.corner, p.temperature_c) for p in smoke}, set(pex.SMOKE_PVT))
        self.assertEqual({p.vin_v for p in smoke}, set(benches.COMPARATOR_INPUTS_V.values()))
        self.assertEqual(check.rc_corners(True), ('typ', 'high'))
        full = pex.campaign(False, check.supplies_for(False, None))
        self.assertEqual(len(full), 5 * 3 * 41 * 3 * 3)
        self.assertEqual(len(set(full)), len(full))
        self.assertEqual({p.vin_v for p in full}, set(benches.comparator_range_points()))
        self.assertEqual({p.vdd_v for p in full}, set(pex.SUPPLIES))
        self.assertEqual({p.ibias_ua for p in full}, set(pex.BIASES_UA))
        self.assertEqual(check.rc_corners(False), ('low', 'typ', 'high'))
        shards = [check.partition(full, i, 13) for i in range(13)]
        self.assertEqual(sorted(index for shard in shards for index in shard), list(range(len(full))))
        with self.assertRaisesRegex(EvidenceError, 'shard index'):
            check.partition(full, 13, 13)

    def test_full_drive_reaches_input_above_lowest_supply(self):
        point = pex.Point('sf', -40, Decimal('0.95'), Decimal('0.90'), 8)
        dut, libraries = Path('typ.spice'), Path('libraries')
        text = pex.render_bench(dut, libraries, point)
        for card in ('VDD vdd 0 0.90', 'VIN vin 0 0.95', 'VRAMP vramp 0 PWL(', '88n 1.0', 'IBIAS vdd ibias 8u',
                     'CLOAD cmp 0 6.2f', 'tran 5p 184n 0 5p', '.temp -40', 'zpdk45_corner.lib" sf'):
            with self.subTest(card=card):
                self.assertIn(card, text)
        self.assertNotIn('RVIN', text)
        self.assertNotIn('RVRAMP', text)

        probe = pex.render_bench(dut, libraries, point, kickback=True)
        for card in ('VIN vin_src 0 0.95', 'VRAMP ramp_src 0 PWL(',
                     'RVIN vin_src vin 1000', 'RVRAMP ramp_src vramp 1000'):
            with self.subTest(card=card):
                self.assertIn(card, probe)

    def test_nominal_crossing_and_rising_ramp_end(self):
        point = pex.Point('tt', 27, Decimal('0.55'), Decimal('1'), 10)
        for trip in (88000, 88001):
            with self.subTest(trip=trip):
                rows = [(0, 0, 0.55, 0), (8000, 0, 0.55, 0), (87000, 0.9875, 0.55, 0),
                        (88000, 1, 0.55, 0.5 if trip == 88000 else 0.49),
                        (88001, 1, 0.55, 0.5), (96000, 1, 0.55, 1), (136000, 0.5, 0.55, 0.5),
                        (176000, 0, 0.55, 0), (184000, 0, 0.55, 0)]
                metrics = pex.measure(rows, point)
                if trip == 88001:
                    self.assertEqual(metrics, dict(failure='missing_or_nonmonotonic_trip'))
                else:
                    self.assertEqual(metrics['t_eq_ps'], 52000)
                    self.assertEqual(metrics['delay_ps'], 36000)
                    self.assertAlmostEqual(metrics['offset_mV'], 450)
                    self.assertEqual(metrics['t_eq_fall_ps'], 132000)
                    self.assertAlmostEqual(metrics['fall_offset_mV'], -50)

    def test_kickback_subtracts_ramp_drop_and_captures_late_vin_peak(self):
        samples = [(85000, 0.9625, -0.0006, 0), (85500, 0.96875, -0.0006, 0),
                   (86000, 0.975, -0.0006, 0), (87000, 0.9875, -0.0005, 0.0001),
                   (87500, 0.99375, -0.0003, 0.0002), (88000, 1, -0.0006, 0.0002),
                   (89000, 1, 0, -0.0004), (90000, 1, 0, 0)]
        rows = [(time, ramp, 0.95, ramp + ramp_drop, 0.95 + vin_drop, 0)
                for time, ramp, ramp_drop, vin_drop in samples]
        metrics = pex.measure_kickback(rows, 87000)
        self.assertAlmostEqual(metrics['vramp_kickback_mV'], 0.3)
        self.assertAlmostEqual(metrics['vin_kickback_mV'], 0.4)

    def test_waveform_is_removed_even_when_native_tool_fails(self):
        for kickback in (False, True):
            with self.subTest(kickback=kickback), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)/'point'

                def failed_native(*args, **kwargs):
                    self.assertEqual(kwargs['timeout'], 300)
                    self.assertEqual(kwargs['env']['OMP_NUM_THREADS'], '1')
                    (work/'wave.dat').write_text('incomplete waveform')
                    raise EvidenceError('native failure')

                point = pex.campaign(True, check.supplies_for(True, None))[0]
                with patch.object(pex, 'native', side_effect=failed_native):
                    with self.assertRaisesRegex(EvidenceError, 'native failure'):
                        pex.simulate_waveform(work, ROOT/'build/pdk', ROOT/'unused.spice', point, kickback=kickback)
                self.assertFalse((work/'wave.dat').exists())


def fixture_metrics(index, shift=0):
    t_eq = 52000 + 16000 * (index % 3)
    t_eq_fall = 132000 - 16000 * (index % 3)
    delay = 200 + shift
    return dict(t_eq_ps=t_eq, t_trip_ps=t_eq + delay, delay_ps=delay, offset_mV=delay * 0.0125,
                rise_ps=100, fall_ps=120, vol_v=0.01, voh_v=0.99,
                t_eq_fall_ps=t_eq_fall, t_trip_fall_ps=t_eq_fall + delay, fall_delay_ps=delay,
                fall_offset_mV=-delay * 0.0125, vin_kickback_mV=0.1, vramp_kickback_mV=0.2)


class ComparatorReceiptTest(unittest.TestCase):
    def setUp(self):
        supplies = check.supplies_for(True, None)
        points = pex.campaign(True, supplies)
        corners = check.rc_corners(True)
        native = dict(layout_sha256='1'*64, lvs_layout_sha256='2'*64, lvs_report_sha256='3'*64,
                      schematic_sha256='4'*64, cdl_sha256='5'*64, placement_sha256='6'*64,
                      model_sha256=dict.fromkeys(check.CORE_LIBRARIES, '7'*64),
                      lvs=dict(matches=True, layout_mos=10, reference_mos=10, pins=list(pex.PINS)),
                      extraction={corner: dict(layout_sha256='1'*64, spice_sha256=key*64, core_mos=10,
                                               thick_oxide_mos=0, resistors=1, capacitors=1,
                                               wire_r_ohm=100, wire_c_f=1e-15)
                                  for corner, key in zip(corners, '89', strict=True)})
        controls = {name: dict(caught=True, status=status, diagnostics=['fixture verdict'])
                    for name, status in check.CONTROL_STATUS.items()}
        controls['excessive_capacitance'].update(delta_delay_ps=3000, delta_offset_mV=40, added_delay_ps=2800)
        self.shards = []
        for shard in range(2):
            receipt = check.result_stub(True, supplies, shard, 2)
            rows = []
            for index in check.partition(points, shard, 2):
                schematic = fixture_metrics(index)
                extracted = fixture_metrics(index, 50)
                rows.append(dict(index=index, point=points[index].record(), schematic=schematic,
                                 pex={corner: dict(metrics=extracted.copy(), delta=pex.compare(schematic, extracted))
                                      for corner in corners}))
            receipt.update(ngspice_version=pex.NGSPICE, native=deepcopy(native), controls=deepcopy(controls),
                           status=0, measurements=deepcopy(rows))
            self.shards.append(receipt)

    def test_merge_requires_complete_unique_coverage(self):
        self.assertEqual(check.merge(self.shards), check.merge(self.shards[::-1]))
        combined = check.merge(self.shards)
        self.assertEqual(combined['status'], 0)
        self.assertEqual([row['index'] for row in combined['measurements']], list(range(9)))
        for incomplete in (self.shards[:-1], [self.shards[0], self.shards[0]]):
            with self.assertRaisesRegex(EvidenceError, 'shard coverage'):
                check.merge(incomplete)

    def test_merge_separates_physics_failure_from_invalid_evidence(self):
        first = self.shards[0]['measurements'][0]
        extracted = first['pex']['typ']['metrics']
        extracted['offset_mV'] = 25.001
        first['pex']['typ']['delta'] = pex.compare(first['schematic'], extracted)
        self.assertEqual(check.merge(self.shards)['status'], 1)
        first['pex']['typ']['delta']['delta_offset_mV'] = 0
        with self.assertRaisesRegex(EvidenceError, 'delta disagrees'):
            check.merge(self.shards)

    def test_merge_checks_trip_order_across_shards(self):
        first = self.shards[0]['measurements'][0]
        extracted = deepcopy(first['pex']['typ']['metrics'])
        extracted['t_trip_ps'] += 17000
        extracted['delay_ps'] += 17000
        first['pex']['typ'] = dict(metrics=extracted, delta=pex.compare(first['schematic'], extracted))
        receipt = check.merge(self.shards)
        self.assertEqual(receipt['status'], 1)
        self.assertIn(dict(index=1, rc_corner='typ', failure='nonmonotonic_trip_order'), receipt['failures'])


class ComparatorNativeTest(unittest.TestCase):
    def test_full_campaign_shard_with_all_wire_corners_and_planted_faults(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix='comparator-native-test-', dir=build))
        supplies = check.supplies_for(False, None)
        points = pex.campaign(False, supplies)
        point = pex.Point('tt', 27, Decimal('0.75'), Decimal('1'), 10)
        index = points.index(point)
        receipt = check.run(work, build/'pdk', False, supplies, index, len(points))
        write_json(work/'result.json', receipt)
        # The legacy one-row layout exceeds the offset limit at all three wire corners.
        # tests/test_v17_comparator_compact_pex.py qualifies the compact two-row layout
        # for status 0 under the same 25 mV limit.
        self.assertEqual(receipt['status'], 1, f'{receipt["diagnostics"]}. See {work / "result.json"}')
        self.assertEqual(receipt['native']['lvs']['pins'], list(pex.PINS))
        for corner, row in receipt['native']['extraction'].items():
            with self.subTest(corner=corner):
                self.assertGreater(row['wire_r_ohm'], 0)
                self.assertGreater(row['wire_c_f'], 0)
                self.assertEqual(row['thick_oxide_mos'], 0)
                self.assertEqual(row['spice_sha256'], pex.digest(work/f'{corner}.spice'))
                self.assertEqual(row['layout_sha256'], pex.digest(work/'comparator.gds'))
                self.assertNotEqual(receipt['measurements'][0]['pex'][corner]['delta']['delta_delay_ps'], 0)
        for name, status in check.CONTROL_STATUS.items():
            with self.subTest(control=name):
                control = receipt['controls'][name]
                self.assertTrue(control['caught'], control)
                self.assertEqual(control['status'], status)
        self.assertEqual(list(work.rglob('*.dat')), [])

        corners = ('low', 'typ', 'high')
        self.assertCountEqual(receipt['failures'],
                              [dict(index=index, rc_corner=corner, failure='offset_limit') for corner in corners])
        extracted = receipt['measurements'][0]['pex']
        for corner in corners:
            with self.subTest(corner=corner):
                self.assertGreater(abs(extracted[corner]['metrics']['offset_mV']), 25.0)
