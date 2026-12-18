# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify sampling-switch peaks and nominal-span coverage of the SAR bench."""

import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from generators.mixed import sar10b_envelope as envelope
from generators.mixed import v45_sar10b as sar
from tools.strict_io import parse_strict_json


class SarTerminalEnvelopeTests(unittest.TestCase):
    def test_deck_changes_only_the_save_directive(self):
        for corner in sar.CORNERS:
            for args, kwargs in (
                (('sine', None, 0, 1), {}),
                (('ramp', sar.FAULT, -sar.GUARD, 2),
                 dict(kit_version=(4, 5), historical_models=True)),
            ):
                with self.subTest(corner=corner, stimulus=args[0]):
                    original = sar.deck(corner, *args, **kwargs)
                    observed = envelope.observation_deck(corner, *args, **kwargs)
                    added = ' v(gate) v(vin)'
                    self.assertEqual(observed.count(added), 1)
                    save, = [line for line in observed.splitlines() if line.startswith('.save ')]
                    self.assertTrue(save.endswith(added))
                    self.assertEqual(observed.replace(added, '').encode('ascii'),
                                     original.encode('ascii'))

    def test_deck_requires_exactly_one_save_directive(self):
        for deck in ('* no saved vectors\n.end\n', '.save v(held)\n.save v(ref)\n'):
            with self.subTest(deck=deck), patch.object(sar, 'deck', return_value=deck):
                with self.assertRaisesRegex(ValueError, r'exactly one \.save'):
                    envelope.observation_deck('tt')

    def test_live_three_corner_envelope(self):
        build = sar.ROOT / 'build'
        build.mkdir(exist_ok=True, mode=0o700)
        work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        for corner in sar.CORNERS:
            with self.subTest(corner=corner):
                result = envelope.measure_terminal_envelope(corner, count=1, work_dir=work)
                self.assertEqual(list(work.iterdir()), [])
                self.assertEqual((result['corner'], result['stimulus'], result['start'],
                                  result['count']), (corner, 'sine', 0, 1))
                vdd, temp, _ = sar.corner_conditions(corner)
                self.assertEqual((result['vdd_v'], result['temp_c']), (vdd, temp))
                self.assertEqual(result['codes'], [509])
                self.assertGreater(result['kickback_mv'], 0)
                self.assertGreater(result['vref_droop_mv'], 0)
                peaks = result['sample_switch_peaks_v']
                for pair in ('vgs', 'vgd', 'vds', 'vgb', 'vdb', 'vsb'):
                    self.assertIs(type(peaks[pair]), float)
                    self.assertTrue(math.isfinite(peaks[pair]))
                    self.assertGreater(peaks[pair], 0)
                self.assertEqual(peaks['limit_v'], 1.1)
                self.assertEqual(peaks['max_channel_pair_v'],
                                 max(peaks[pair] for pair in ('vgs', 'vgd', 'vds')))
                if corner == 'ff':
                    self.assertGreater(peaks['vgd'], 1.15)
                    self.assertAlmostEqual(peaks['vgd'], 1.178, delta=0.005)
                    self.assertIs(peaks['within_core_envelope'], False)
                else:
                    self.assertLess(peaks['vgd'], 1.1)
                    self.assertLess(peaks['max_channel_pair_v'], 1.1)
                    self.assertIs(peaks['within_core_envelope'], True)

    def test_peak_includes_bootstrap_transient_and_ignores_outside_samples(self):
        wave = {
            'time': np.array([0, 56, 58.05, 112, 113]) * 1e-9,
            'v(gate)': [20, 1.375, 1.75, 1, 20],
            'v(vin)': [20, .75, .875, .875, 20],
            'v(held)': [0, .5, .5, .25, 0],
        }
        peaks = envelope.terminal_pair_peaks(wave, 1)
        self.assertEqual(peaks, dict(vgs=.875, vgd=1.25, vds=.625, vgb=1.75, vdb=.5,
                                     vsb=.875, max_channel_pair_v=1.25, limit_v=1.1,
                                     within_core_envelope=False))
        within_limit = envelope.terminal_pair_peaks(wave, 1, limit_v=1.25)
        self.assertIs(within_limit['within_core_envelope'], True)

    def test_peaks_include_both_window_boundaries_over_multiple_frames(self):
        for count, stop_s in ((2, 168 * 1e-9), (8, 504e-9)):
            with self.subTest(count=count):
                wave = {'time': [0, 56e-9, 112e-9, stop_s],
                        'v(gate)': [10, 0, 0, 2],
                        'v(vin)': [0] * 4, 'v(held)': [0, 3, 0, 0]}
                peaks = envelope.terminal_pair_peaks(wave, count)
                self.assertEqual((peaks['vdb'], peaks['vgb']), (3., 2.))

    def test_rejects_incomplete_or_invalid_waveforms(self):
        wave = {'time': np.array([0, 56, 58.05, 112]) * 1e-9,
                'v(gate)': [1.] * 4, 'v(vin)': [.7] * 4, 'v(held)': [.7] * 4}
        for time_ns in ([57, 58, 60, 112], [0, 56, 58.05, 111],
                        [0, 58.05, 56, 112], [0, 56, 56, 112], [0, 56, 58.05, np.inf],
                        [0, 113, 114, 115]):
            with self.subTest(time_ns=time_ns), self.assertRaises(ValueError):
                envelope.terminal_pair_peaks(dict(wave, time=np.array(time_ns) * 1e-9), 1)
        for node in ('v(gate)', 'v(vin)', 'v(held)'):
            missing = wave.copy()
            del missing[node]
            for bad in (missing, wave | {node: [0., 0., 0., np.nan]},
                        wave | {node: [0., 0., 0.]}):
                with self.subTest(node=node, waveform=bad), self.assertRaises(ValueError):
                    envelope.terminal_pair_peaks(bad, 1)

    def test_sealed_ramp_coverage_and_linearity(self):
        path = sar.ROOT / 'models/lib/v45_receipts/sar10b_summary.json'
        reports = parse_strict_json(path.read_bytes(), str(path))['reports']
        self.assertEqual([report['corner'] for report in reports], list(sar.CORNERS))
        expected = {'tt': (4130, .625), 'ss': (4130, .625), 'ff': (4131, .875)}
        for report in reports:
            corner = report['corner']
            with self.subTest(corner=corner):
                codes = report['evidence']['ramp_codes']
                coverage = envelope.nominal_span_coverage(codes)
                self.assertEqual(coverage['nominal_span_distinct_codes'], 1023)
                self.assertEqual(coverage['nominal_span_missing_codes'], [1023])
                self.assertEqual((coverage['top_code_first_index'],
                                  coverage['top_code_overdrive_lsb']), expected[corner])
                self.assertEqual((coverage['inl_lsb'], coverage['dnl_lsb']),
                                 sar.linearity(sar.ramp_histogram(codes)))

    def test_ramp_with_full_nominal_span_and_missing_top_code(self):
        codes = np.repeat(np.arange(1024), sar.RAMP // 1024)
        codes = np.pad(codes, sar.GUARD, mode='edge')
        coverage = envelope.nominal_span_coverage(codes)
        self.assertEqual(coverage['nominal_span_distinct_codes'], 1024)
        self.assertEqual(coverage['nominal_span_missing_codes'], [])
        self.assertEqual(coverage['top_code_first_index'], sar.GUARD + sar.RAMP - 4)
        self.assertEqual(coverage['top_code_overdrive_lsb'], -.875)
        self.assertEqual((coverage['inl_lsb'], coverage['dnl_lsb']), (0., 0.))

        missing_top = envelope.nominal_span_coverage(np.minimum(codes, 1022))
        self.assertEqual(missing_top['nominal_span_missing_codes'], [1023])
        for key in ('top_code_first_index', 'top_code_overdrive_lsb', 'inl_lsb', 'dnl_lsb'):
            self.assertIsNone(missing_top[key])

    def test_ramp_rejects_invalid_records(self):
        codes = np.pad(np.repeat(np.arange(1024), sar.RAMP // 1024), sar.GUARD, mode='edge')
        with self.assertRaisesRegex(ValueError, 'complete ten-bit ramp'):
            envelope.nominal_span_coverage(codes[:-1])
        with self.assertRaisesRegex(ValueError, 'nonmonotonic'):
            envelope.nominal_span_coverage(codes[::-1])
