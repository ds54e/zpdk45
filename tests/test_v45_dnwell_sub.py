# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the substrate coupon through measured transfer functions and live replay."""
from hashlib import sha256
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.mixed import v45_dnwell_sub as sub
from tools.strict_io import canonical_json, parse_strict_json


class UnitTests(unittest.TestCase):
    def test_bias_erc_before_simulator(self):
        with patch.object(sub.subprocess, 'run') as run:
            for bias in (0.25, 0.5, True, float('nan'), float('inf'), '1'):
                with self.subTest(bias=bias), self.assertRaises(ValueError):
                    sub.simulate(psub_v=0.5, dnwell_v=bias)
            run.assert_not_called()

    def test_wrong_version_and_thread_limit(self):
        banner = subprocess.CompletedProcess([], 0, stdout='** ngspice-44.20 :')
        with patch.object(sub.subprocess, 'run', return_value=banner) as run:
            with self.assertRaisesRegex(ValueError, '44.2'):
                sub.simulate()
            self.assertEqual(run.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '1')

    def test_worst_gain_compares_matching_frequencies(self):
        # The interior sample is below 12 dB even though subtracting minima gives 20.
        with TemporaryDirectory() as directory:
            work = Path(directory)
            ac = work / 'ac.dat'
            header = 'frequency psub guard dnwell'
            rows = [f'{1e7 * 10**(i / 20)} 10 20 30' for i in range(41)]
            rows[20] = '1e8 40 49 51'
            ac.write_text('\n'.join([header, *rows]))
            (work / 'tran.dat').write_text('time psub guard dnwell v(digital) outer_bias inner_bias\n'
                                           '0 0 0 0 0 1 1\n2e-8 .1 .02 -.01 1 1 1\n')
            metrics = sub.summarize(work)
            self.assertEqual(metrics['dnwell_gain_db'], 11)
            self.assertEqual(metrics['victim_peak_mv'], 10)
            for broken in (rows[:20] + rows[21:], [*rows[:20], '9e7 40 49 51', *rows[21:]]):
                ac.write_text('\n'.join([header, *broken]))
                with self.assertRaisesRegex(ValueError, 'grid'):
                    sub.summarize(work)

    def test_invalid_reports_refused_before_replay(self):
        with TemporaryDirectory() as directory, patch.object(sub, 'simulate') as run:
            path = Path(directory) / 'report.json'
            for raw in (b'{}', b'[]', b'{"a":1,"a":2}', b'{"gain":1e999}'):
                path.write_bytes(raw)
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    sub.verify(path)
            link = path.with_suffix('.link')
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                sub.verify(link)
            run.assert_not_called()

    def test_changed_ancestor_refused_before_creating_directories(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            parent, target = root / 'parent', root / 'target'
            parent.mkdir()
            target.mkdir()

            def finish_measurement(*args):
                parent.rename(root / 'original')
                parent.symlink_to(target, target_is_directory=True)
                return {'status': 'pass'}

            out = parent / 'missing' / 'nested' / 'report.json'
            with patch.object(sub, 'simulate', finish_measurement), patch('sys.stderr'):
                self.assertEqual(sub.main(['simulate', '--out', str(out)]), 1)
            self.assertTrue(parent.is_symlink())
            self.assertEqual(list(target.iterdir()), [])


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
class LiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.report = self.root / 'result.json'

    def cli(self, command, *args, status):
        entry = 'import sys; from checks.mixed.v45_dnwell_sub import main; raise SystemExit(main(sys.argv[1:]))'
        result = subprocess.run([sys.executable, '-B', '-c', entry, command, '--out', self.report, *args],
                                text=True, capture_output=True, timeout=60)
        return result if result.returncode == status else self.fail(
            f'{command} exited {result.returncode}, not {status}: {result.stdout}{result.stderr}')

    def measured(self, fault, status):
        self.report = self.root / 'reports' / f'{fault}.json'
        receipt = self.cli('simulate', '--fault', fault, status=status).stdout.encode()
        self.assertEqual(receipt, self.report.read_bytes())
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli('verify', status=status).stdout.encode(), receipt)
        result = parse_strict_json(receipt, 'result')
        self.assertEqual(result.pop('sha256'), sha256(canonical_json(result)).hexdigest())
        self.assertRegex(result['input_digest'], r'^[0-9a-f]{64}$')
        self.assertEqual(result['ngspice_version'], '44.2')
        self.assertEqual(result['status'], 'fail' if status else 'pass')
        return result

    def test_nominal_and_resealed_false_metrics(self):
        result = self.measured('none', 0)
        # Independent 1 GHz transfer of the project-value common-bulk RC ladder.
        jw = 2j * math.pi * 1e9
        body = 1 / (1 / 1000 + jw * 100e-15)
        bulk = 1 / (1 / 10 + 1 / (500 + body))
        transfer = bulk / (1 / (jw * 2e-12) + bulk) * body / (500 + body)
        self.assertAlmostEqual(result['isolation_psub_db'], -20 * math.log10(abs(transfer)), places=6)
        self.assertGreaterEqual(result['dnwell_gain_db'], 12)
        self.assertGreater(result['isolation_guard_db'], result['isolation_psub_db'])
        self.assertGreater(result['isolation_dnwell_db'], result['isolation_guard_db'])
        peaks = result['path_peak_mv']
        self.assertEqual(result['victim_peak_mv'], peaks['dnwell'])
        for name in ('guard', 'dnwell'):
            self.assertTrue(0 < peaks[name] < peaks['psub'])
        for key in ('dnwell_gain_db', 'input_digest'):
            forged = dict(result, **{key: 99 if key.endswith('_db') else '0' * 64})
            forged['sha256'] = sha256(canonical_json(forged)).hexdigest()
            self.report.write_bytes(canonical_json(forged))
            self.assertIn('live replay', self.cli('verify', status=1).stderr)

    def test_physical_shorts_collapse_only_the_affected_gain(self):
        nominal = self.measured('none', 0)
        for fault, path, other in [('dnwell_removed', 'dnwell', 'guard'),
                                   ('kelvin_return_shorted', 'guard', 'dnwell')]:
            with self.subTest(fault=fault):
                failed = self.measured(fault, 1)
                self.assertNotEqual(failed['input_digest'], nominal['input_digest'])
                self.assertLess(failed[f'{path}_gain_db'], 1)
                self.assertGreater(nominal[f'{path}_gain_db'] - failed[f'{path}_gain_db'], 12)
                self.assertAlmostEqual(failed[f'{other}_gain_db'], nominal[f'{other}_gain_db'])
                self.assertGreater(failed['path_peak_mv'][path], nominal['path_peak_mv'][path])

    def test_forward_bias_and_unsafe_output(self):
        error = self.cli('simulate', '--psub-v', '0.5', '--dnwell-v', '0.25', status=1)
        self.assertIn('ERC', error.stderr)
        self.assertFalse(self.report.exists())
        # DC passes, but the switching edge drives the substrate above the well.
        error = self.cli('simulate', '--dnwell-v', '0.01', status=1)
        self.assertIn('ERC lost reverse', error.stderr)
        self.assertFalse(self.report.exists())
        target = self.report.with_suffix('.target')
        self.report.symlink_to(target)
        self.assertIn('Unsafe path', self.cli('simulate', status=1).stderr)
        self.assertFalse(target.exists())

    def test_existing_output_preserved(self):
        self.report.write_bytes(b'unrelated notes\n')
        self.assertEqual(self.cli('simulate', status=1).stdout, '')
        self.assertEqual(self.report.read_bytes(), b'unrelated notes\n')
        self.assertEqual(list(self.report.parent.iterdir()), [self.report])
