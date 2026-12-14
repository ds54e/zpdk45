# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Code-density, spectral, physical-fault and publication controls for the SAR bench."""
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from generators.mixed import v45_sar10b as sar
from tools.strict_io import Spice, canonical_json, parse_strict_json


class SarTests(unittest.TestCase):
    def setUp(self):
        build = sar.ROOT / 'build'
        build.mkdir(exist_ok=True, mode=0o700)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=build)))

    def test_selected_models_and_single_physical_fault(self):
        for corner in sar.CORNERS:
            name, _ = sar.selectors(corner)[0]
            good = sar.deck(corner, kit_version=(5, 5)).splitlines()
            bad = sar.deck(corner, fault=sar.FAULT, kit_version=(5, 5)).splitlines()
            self.assertIn(f'* {name} [{corner}]', good)
            self.assertEqual(len([s for s in good if s.startswith('Xcap')]), 10)
            self.assertIn('Xbridge dac fine cap_mom bottom=1 top=2 fingers=33 L=10090', good)
            self.assertIn('Vconvert convert 0 PULSE(0 1 10n .02n .02n 44n 56n)', good)
            self.assertIn('Veval_en eval_en 0 PULSE(0 1 11.5n .02n .02n 40.5n 56n)', good)
            self.assertIn('Breset reset 0 v=1-v(convert)', good)
            self.assertIn(f'Beval eval 0 v={sar.corner_conditions(corner)[0]}*v(clock)*v(convert)*v(eval_en)', good)
            self.assertEqual([(a, b) for a, b in zip(good, bad, strict=True) if a != b],
                             [('Bhi9 hi9 0 v=v(bit9)', 'Bhi9 hi9 0 v=v(convert)*(1-v(bit9))')])

    def test_spectral_power_and_missing_code_width(self):
        n = np.arange(sar.TONE)
        phase = n * (2*np.pi*sar.BIN/sar.TONE)
        codes = np.rint(512 + 400*np.sin(phase) + 40*np.sin(2*phase)).astype(int)
        enob, sfdr = sar.spectrum(codes)
        self.assertAlmostEqual(sfdr, 20, delta=.06)
        self.assertAlmostEqual(enob, (20-1.76)/6.02, delta=.02)
        hits = [sar.RAMP//1024]*1024
        hits[0] += sar.GUARD + 1
        hits[-1] += sar.GUARD - 1
        self.assertEqual(sar.linearity(hits), (0, 0))
        hits[15], hits[16] = 0, hits[16]*2
        self.assertEqual(sar.linearity(hits), (1, 1))
        self.assertRaises(ValueError, sar.linearity, hits[:-1])
        self.assertRaises(ValueError, sar.spectrum, [42]*sar.TONE)

    def test_output_boundaries_and_publication_race(self):
        out = self.work/'existing'
        self.assertEqual(sar.main(['emit', '--out', str(out)]), 0)
        contents = out.read_bytes()
        (self.work/'link').symlink_to(out)
        (self.work/'dangling').symlink_to(self.work/'absent')
        (self.work/'dirlink').symlink_to(self.work)
        with redirect_stderr(StringIO()), patch.object(sar, 'simulate', side_effect=AssertionError):
            for target in ('existing', 'link', 'dangling', 'dirlink/new', 'dirlink/../new'):
                self.assertEqual(sar.main(['simulate', '--out', str(self.work/target)]), 1)
        with sar.output_parent(self.work/'new') as destination:
            (self.work/'new').write_bytes(b'race winner')
            self.assertRaises(FileExistsError, sar.publish, *destination, b'late')
        self.assertEqual(out.read_bytes(), contents)
        self.assertEqual((self.work/'new').read_bytes(), b'race winner')

    def test_complete_receipt_and_resealed_negative_controls(self):
        self.enterContext(patch.object(sar, 'selected_kit_version', return_value=(5, 5)))
        phase = np.arange(sar.TONE) * (2*np.pi*sar.BIN/sar.TONE)
        good = np.rint(511 + 505*np.sin(phase)).astype(int)
        bad = np.minimum(good, 512)
        indices = np.arange(-sar.GUARD, sar.RAMP + sar.GUARD)
        ramp = np.clip(indices*1024//sar.RAMP, 0, 1023)

        def block(row, corner, work):
            stimulus, fault, start, count, _ = row
            if stimulus == 'ramp':
                offset = start + sar.GUARD
                return ramp[offset:offset+count].tolist(), .2, 1.1
            return (bad if fault else good)[start:start+count].tolist(), .1, 1.

        out = self.work/'metrics'
        with patch.object(sar, 'measure_block', side_effect=block):
            self.assertEqual(sar.main(['simulate', '--out', str(out)]), 0)
        self.assertEqual(sar.main(['verify', '--input', str(out)]), 0)
        alias = self.work/'alias'
        alias.symlink_to(out)
        with redirect_stderr(StringIO()):
            self.assertEqual(sar.main(['verify', '--input', str(alias)]), 1)
        report = parse_strict_json(out.read_bytes(), 'test')
        self.assertEqual((report['inl_max_lsb'], report['dnl_max_lsb'], report['kickback_mv']), (0., 0., .2))
        self.assertRaisesRegex(ValueError, 'SHA-256', sar.verify, dict(report, temp_c=-40))
        evidence = dict(report['evidence'], fault_codes=good.tolist())
        mutations = [dict(evidence=evidence), dict(input_digest='0'*64), dict(sfdr_db=1),
                     dict(evidence=dict(report['evidence'], ramp_histogram=[0]*1024)),
                     dict(kickback_mv=False), dict(corner='ss')]
        for a, b in [(ramp == 256, ramp == 768), (sar.GUARD + 63, sar.GUARD + 64)]:
            ramp[a], ramp[b] = ramp[b].copy(), ramp[a].copy()
            with patch.object(sar, 'measure_block', side_effect=block):
                self.assertRaisesRegex(ValueError, 'nonmonotonic', sar.simulate, 'tt', 1)
            mutations.append(dict(evidence=dict(report['evidence'], ramp_codes=ramp.tolist())))
            ramp[a], ramp[b] = ramp[b].copy(), ramp[a].copy()
        for edits in mutations:
            forged = {k: v for k, v in (report | edits).items() if k != 'sha256'}
            forged['sha256'] = sha256(canonical_json(forged)).hexdigest()
            with self.assertRaises(ValueError):
                sar.verify(forged)
        with patch.object(sar, 'library_sections', return_value='* modified model'):
            self.assertRaisesRegex(ValueError, 'inputs differ', sar.verify, report)
        refused = self.work/'undetected'

        def ineffective(row, corner, work):
            return block((row[0], None, *row[2:]), corner, work)

        with patch.object(sar, 'measure_block', side_effect=ineffective), redirect_stderr(StringIO()):
            self.assertEqual(sar.main(['simulate', '--out', str(refused)]), 1)
        self.assertFalse(refused.exists())
        out.write_bytes(b'{"corner":"tt","corner":"ss"}')
        with redirect_stderr(StringIO()):
            self.assertEqual(sar.main(['verify', '--input', str(out)]), 1)

    def test_transient_guard_and_unresolved_register(self):
        time = np.linspace(0, 2*sar.FRAME, 2241)
        wave = {'time': time*1e-9, 'v(held)': np.full_like(time, .7),
                'v(ref)': np.full_like(time, .44)}
        for bit in range(10):
            wave[f'v(h{bit})'] = np.full_like(time, bit % 2)
        self.assertEqual(sar.observe(wave, 1, 1.), ([682], 0., 0.))
        wave['v(h6)'][time > 100] = .5
        with self.assertRaisesRegex(ValueError, 'unresolved SAR decision'):
            sar.observe(wave, 1, 1.)
        with self.assertRaisesRegex(ValueError, 'incomplete transient'):
            sar.observe(dict(wave, time=wave['time'][:-2]), 1, 1.)

    def test_nonzero_exit_and_wrong_version(self):
        binary = self.work/'bin/ngspice'
        binary.parent.mkdir()
        script = ('#!/bin/sh\n[ "$OMP_THREAD_LIMIT" = 1 ] || exit 99\n'
                  'if [ "$1" = --version ]; then echo "** ngspice-44.2 : stub"; exit 0; fi\n'
                  'touch sar.raw\nexit 17\n')
        binary.write_text(script)
        binary.chmod(0o700)
        row = next(sar.blocks('tt'))
        with patch.dict(os.environ, TOOLS_PREFIX=str(self.work), OMP_THREAD_LIMIT='9'):
            with self.assertRaisesRegex(ValueError, r'ngspice simulation failed \(17\)'):
                sar.measure_block(row, 'tt', self.work)
            binary.write_text(script.replace('44.2', '44.20'))
            with self.assertRaisesRegex(ValueError, 'locked ngspice'):
                sar.measure_block(row, 'tt', self.work)

    def test_live_evaluation_edges(self):
        sim = Spice(self.work)
        for version, count in (((4, 5), 12), ((5, 0), 12), ((5, 5), 10), ((6, 0), 10)):
            sim.run(sar.deck('tt', count=1, kit_version=version).replace('.save ', '.save v(eval) '))
            wave = sim.raw('sar.raw')
            time = wave['time'][1:] * 1e9 - sar.FRAME
            high = wave['v(eval)'] >= .5 * sar.corner_conditions('tt')[0]
            edges = time[(0 <= time) & (time < sar.FRAME) & ~high[:-1] & high[1:]]
            self.assertEqual((len(edges), np.count_nonzero((12.5 <= edges) & (edges <= 50.5))), (count, 10), edges)

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'native ngspice transient')
    def test_live_sine_and_inverted_bottom_plate(self):
        with patch.multiple(sar, TONE=32, BIN=3):
            values = []
            for fault in (None, sar.FAULT):
                row = ('sine', fault, 0, 32, sar.deck('tt', fault=fault, count=32))
                codes, kick, droop = sar.measure_block(row, 'tt', self.work)
                self.assertTrue(kick > 0 and droop > 0)
                values.append(sar.spectrum(codes)[0])
            self.assertGreaterEqual(values[0]-values[1], 2.)
