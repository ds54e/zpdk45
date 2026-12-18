# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the updated corner, compiled memory and substrate simulations."""
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from checks.common import single_thread_env
from checks.mixed import dnwell_sub_rspread as substrate, v45_dnwell_sub as sealed_substrate
from generators.klayout import release
from generators.klayout.manifest import executable
from generators.klayout.set_version import copy_checkout
from generators.sram import kib_replay as sram, v45_sram_kib as sealed_sram
from models.fit.measure import threshold
from tools import m2_liberty_reseal as corners
from tools.strict_io import canonical_json, parse_strict_json


class BenchEntryPointTests(unittest.TestCase):
    def test_release_benches_run_from_relocated_kit(self):
        build = sram.ROOT/'build'
        build.mkdir(exist_ok=True)
        paths = ('generators/sram/kib_replay.py', 'checks/mixed/dnwell_sub_rspread.py')
        with TemporaryDirectory(dir=build) as directory:
            work = Path(directory)
            source = copy_checkout(sram.ROOT, work/'source')
            marker = source/'tech/kit.json'
            config = release.read(marker)
            built = source/'build/pdk'
            for tag in ('4.0', '4.5', '5.0', '5.5', '6.0'):
                with self.subTest(release=tag):
                    pair = ['4.0', '4.5'] if tag == '4.0' else ['4.0', tag]
                    marker.write_bytes(canonical_json(dict(config, version=tag, selectable_versions=pair)))
                    projection = release.Projection(selected=release.version(tag))
                    result = subprocess.run([sys.executable, '-B', '-m', 'generators.klayout.pdk',
                                             '--out', str(built)], cwd=source, capture_output=True,
                                            text=True, timeout=180)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(release.read(built/'tech/kit.json')['version'], tag)
                    for path in paths:
                        self.assertEqual(release.later_file(path, projection.omitted), tag != '6.0')
                        if tag == '6.0':
                            self.assertEqual((built/path).read_bytes(), (source/path).read_bytes())
                        else:
                            self.assertFalse((built/path).exists(), path)
            kit = built.rename(work/'relocated kit')
            memory = [str(kit/paths[0])]
            coupling = ['-c', 'import sys; sys.path.insert(0, sys.argv.pop(1)); '
                        'from checks.mixed.dnwell_sub_rspread import main; raise SystemExit(main())', str(kit)]
            bundle, report = str(work/'memory'), str(work/'coupling.json')
            for command, publish, verify in (
                (memory, ['simulate', '--size', '64x16', '--out', bundle], ['verify', '--input', bundle]),
                (coupling, ['simulate', '--out', report], ['verify', '--report', report]),
            ):
                with self.subTest(command=command):
                    outputs = []
                    for args in (publish, verify):
                        result = subprocess.run([sys.executable, '-IB', *command, *args], cwd=work,
                                                capture_output=True, timeout=420)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        outputs.append(result.stdout)
                    self.assertEqual(outputs[0], outputs[1])

    def test_sram_entry_points_use_distinct_bundles(self):
        with TemporaryDirectory() as directory:
            bundle = Path(directory)/'compiled'
            command = [sys.executable, '-m', 'generators.sram.kib_replay']
            compiled = subprocess.check_output([*command, 'compile', '--size', '64x16', '--out', str(bundle)],
                                               cwd=sram.ROOT, timeout=30)
            verified = subprocess.check_output([*command, 'verify', '--input', str(bundle)],
                                               cwd=sram.ROOT, timeout=30)
            self.assertEqual(compiled, verified)
            self.assertIn('Bmux mux', (bundle/'array.spice').read_text())
            self.assertNotIn('Bmux mux', sealed_sram.array('64x16'))
            historical = Path(directory)/'sealed'
            sealed_sram.publish('compile', '64x16', 'none', historical)
            with self.assertRaisesRegex(ValueError, r'Input differs from compiler: array\.spice'):
                sram.verify(historical)

    def test_substrate_entry_points_use_distinct_digital_returns(self):
        self.assertIn('Vdigital digital 0', sealed_substrate.deck('none', 0, 1))
        self.assertIn('Vdigital digital ref', substrate.deck('none', 0, 1))
        with TemporaryDirectory() as directory:
            report = Path(directory)/'coupling.json'
            command = [sys.executable, '-c',
                       'from checks.mixed.dnwell_sub_rspread import main; raise SystemExit(main())']
            simulated = subprocess.check_output([*command, 'simulate', '--out', str(report)],
                                                cwd=substrate.ROOT, timeout=30)
            verified = subprocess.check_output([*command, 'verify', '--report', str(report)],
                                               cwd=substrate.ROOT, timeout=30)
            self.assertEqual(simulated, verified)


class CornerTests(unittest.TestCase):
    def thresholds(self, work, corner):
        lines = ['Saturation threshold', '.temp 27', '.options tnom=27',
                 f'.lib corners.lib {corner}', 'Vgate gate 0 0', 'Egate_p gp 0 gate 0 -1',
                 'Vdn dn 0 1', 'Vdp dp 0 -1']
        devices = {}
        for polarity, gate in (('n', 'gate'), ('p', 'gp')):
            for name in ('core', 'hvt', 'thkox'):
                label = f'{polarity}fet_{name}'
                source = f's_{label}'
                pins = f'd{polarity} {gate} {source} {source} {label}'
                devices[f'i(v{source})'] = (label, 180 if name == 'thkox' else 50)
                lines.extend([f'V{source} {source} 0 0', f'X{label} {pins}_x' if name == 'thkox'
                              else f'M{label} {pins} w=1u l=50n'])
        lines.extend(['.control', 'set wr_singlescale', 'set numdgt=17', 'dc Vgate 0 1 0.0001',
                      'wrdata ids.dat ' + ' '.join(devices), 'quit', '.endc', '.end', ''])
        deck = work/'threshold.cir'
        deck.write_text('\n'.join(lines))
        run = subprocess.run([executable('ngspice'), '-n', '-Dno_spinit', '-b', deck.name],
                             cwd=work, env=single_thread_env(), capture_output=True,
                             text=True, timeout=30, check=True)
        self.assertNotRegex(run.stdout + run.stderr, r'(?im)^\s*(error|fatal|doanalyses)\b')
        samples = np.loadtxt(work/'ids.dat')
        return {name: threshold(samples[:, 0], np.abs(samples[:, i]), 1e-7*1000/length)
                for i, (name, length) in enumerate(devices.values(), 1)}

    def test_corner_thresholds_and_frozen_bytes(self):
        banner = subprocess.check_output([executable('ngspice'), '--version'], text=True, timeout=10)
        self.assertRegex(banner, r'\bngspice-44\.2\s')
        nominal, variation = corners.LIB.read_bytes(), corners.VARIATION.read_bytes()
        frozen = corners.CORNER_LIB.read_bytes()
        shifts = parse_strict_json(variation, 'variation')['global']['corner_shifts_sigma']
        with TemporaryDirectory() as directory:
            work = Path(directory)
            library = work/'corners.lib'
            legacy = corners.render_corners(nominal, variation, selected=(5, 5))
            self.assertEqual(legacy, frozen)
            library.write_bytes(legacy)
            typical = self.thresholds(work, 'tt')
            slow = self.thresholds(work, 'ss')
            self.assertGreater(slow['pfet_core'] - typical['pfet_core'], .031)
            self.assertGreater(slow['nfet_thkox'] - typical['nfet_thkox'], .00005)
            with patch.object(corners, 'kit_version', return_value=(6, 0)):
                corners.generate_corners(corners.LIB, corners.VARIATION, library, overwrite=True)
                with self.assertRaisesRegex(ValueError, 'frozen model libraries'):
                    corners.generate_corners(corners.LIB, corners.VARIATION, corners.CORNER_LIB, overwrite=True)
            self.assertEqual(library.read_bytes(), corners.render_corners(nominal, variation, selected=(6, 1)))
            for name, value in self.thresholds(work, 'tt').items():
                self.assertAlmostEqual(value, typical[name], places=12)
            for corner in ('ss', 'ff', 'sf', 'fs'):
                for name, realized in self.thresholds(work, corner).items():
                    with self.subTest(corner=corner, device=name):
                        delta = realized - typical[name]
                        if name.endswith('_thkox'):
                            self.assertLess(abs(delta), .00005)
                        else:
                            self.assertAlmostEqual(delta, .030 * shifts[corner][name[0]], delta=.001)
        self.assertEqual(corners.CORNER_LIB.read_bytes(), frozen)


class CompiledMemoryTests(unittest.TestCase):
    def check_single_sample_tamper(self, bundle, receipt):
        files = {name: (bundle/name).read_bytes() for name in receipt['files']}
        traces = {name: (bundle/name).read_bytes() for name in receipt['traces']}
        name = 'bit0.dat'
        original = traces[name]
        header, initial, rest = original.split(b'\n', 2)
        self.assertEqual(header.split()[-1], b'v(wfar)')
        self.assertLess(float(initial.split()[0]) * 1e12, sealed_sram.READ[0])
        self.assertNotEqual(float(initial.split()[-1]), .25)
        changed = re.sub(rb'\S+(?=[ \t]*$)', b'0.25', initial, count=1)
        traces[name] = b'\n'.join((header, changed, rest))
        forged = sram.receipt('simulate', '64x16', 'none', files, traces)
        self.assertEqual(forged['metrics'], receipt['metrics'])
        self.assertNotEqual(forged['traces'][name], receipt['traces'][name])
        self.assertNotEqual(forged['receipt_sha256'], receipt['receipt_sha256'])
        (bundle/name).write_bytes(traces[name])
        (bundle/'receipt.json').write_bytes(canonical_json(forged))
        with self.assertRaisesRegex(ValueError, 'differ from live replay'):
            sram.verify(bundle)
        (bundle/name).write_bytes(original)
        (bundle/'receipt.json').write_bytes(canonical_json(receipt))

    def forge_early_wordline(self, bundle, receipt):
        files = {name: (bundle/name).read_bytes() for name in receipt['files']}
        traces = {name: (bundle/name).read_bytes() for name in receipt['traces']}
        for bit in (0, 1):
            name = f'bit{bit}.dat'
            header, *samples = traces[name].decode('ascii').splitlines()
            forged = [header]
            for sample in samples:
                columns = sample.split()
                time_ps = float(columns[0]) * 1e12
                if sealed_sram.READ[0] - 1 < time_ps < sealed_sram.READ[1]:
                    columns[-1] = str(min(1, max(0, .5 + .25*(time_ps - sealed_sram.READ[0] - .5))))
                forged.append(' '.join(columns))
            traces[name] = ('\n'.join(forged) + '\n').encode('ascii')
            (bundle/name).write_bytes(traces[name])
        false_receipt = sram.receipt('simulate', '64x16', 'none', files, traces)
        self.assertAlmostEqual(false_receipt['metrics']['t_wl_ps'], .5)
        (bundle/'receipt.json').write_bytes(canonical_json(false_receipt))

    def test_compiled_macros_and_replay_rejects_resealed_traces(self):
        with TemporaryDirectory() as directory:
            for size in ('64x16', '128x64'):
                with self.subTest(size=size):
                    bundle = Path(directory)/size
                    sealed = sram.publish('simulate', size, 'none', bundle)
                    self.assertIn('array.dat', sealed['traces'])
                    samples = np.loadtxt(bundle/'array.dat', skiprows=1)
                    if size == '64x16':
                        np.testing.assert_allclose(samples[:, 3], (0, 0, 0, .45), atol=1e-6)
                        np.testing.assert_allclose(samples[:, 4], (.55, .4, .225, .45), atol=.001)
                        self.assertLess(float(np.max(np.abs(samples[:, 1]))), .005)
                    else:
                        np.testing.assert_allclose(samples[:, (2, 5)], ((0, 0), (0, .45), (.45, 0)), atol=1e-6)
                    self.assertEqual(sram.verify(bundle), sealed)
                    if size == '64x16':
                        self.check_single_sample_tamper(bundle, sealed)
                        self.forge_early_wordline(bundle, sealed)
                        with self.assertRaisesRegex(ValueError, 'differ from live replay'):
                            sram.verify(bundle)


class SubstrateReplayTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))/'report.json'

    def cli(self, command, *args, status=0):
        entry = 'from checks.mixed.dnwell_sub_rspread import main; raise SystemExit(main())'
        option = '--out' if command == 'simulate' else '--report'
        result = subprocess.run([sys.executable, '-B', '-c', entry, command, option, self.path, *args],
                                cwd=substrate.ROOT, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def reseal(self, report, **changes):
        changed = dict(report, **changes)
        changed.pop('sha256')
        changed['sha256'] = sha256(canonical_json(changed)).hexdigest()
        self.path.write_bytes(canonical_json(changed))
        return changed

    def test_same_binary_round_trip_and_measurement_inputs(self):
        simulated = self.cli('simulate').stdout
        self.assertEqual(simulated, self.path.read_bytes())
        report = parse_strict_json(simulated, 'substrate report')
        binary = sha256(Path(executable('ngspice')).read_bytes()).hexdigest()
        self.assertEqual(report['ngspice_sha256'], binary)
        inputs = dict(deck=substrate.deck('none', 0.0, 1.0), ngspice_version='44.2', omp_thread_limit=1,
                      harness_sha256=sha256(Path(substrate.__file__).read_bytes()).hexdigest())
        self.assertEqual(report['input_digest'], sha256(canonical_json(inputs)).hexdigest())
        self.assertEqual(self.cli('verify').stdout, simulated)
        self.assertEqual(self.cli('verify', '--require-same-binary').stdout, simulated)

    def test_different_binary_replays_unless_identity_required(self):
        report = substrate.simulate()
        stored = self.reseal(report, ngspice_sha256='1' * 64)
        self.assertEqual(substrate.verify(self.path), stored)
        self.assertEqual(self.cli('verify').stdout, canonical_json(stored))
        diagnostic = 'ngspice executable SHA-256 mismatch (measurements reproduced under pinned ngspice 44.2)'
        with self.assertRaises(ValueError) as error:
            substrate.verify(self.path, require_same_binary=True)
        self.assertEqual(str(error.exception), diagnostic)
        self.assertIn(diagnostic.encode(), self.cli('verify', '--require-same-binary', status=1).stderr)

    def test_resealed_changes_fail_before_binary_comparison(self):
        report = substrate.simulate()
        for changes in (dict(dnwell_gain_db=report['dnwell_gain_db'] + 1), dict(input_digest='0' * 64),
                        dict(path_peak_mv=dict(report['path_peak_mv'], guard=0)), dict(status='fail'),
                        dict(status='fail', ngspice_sha256='1' * 64)):
            self.reseal(report, **changes)
            for options in ({}, {'require_same_binary': True}):
                with self.subTest(changes=changes, options=options):
                    with self.assertRaisesRegex(ValueError, 'report differs from live replay'):
                        substrate.verify(self.path, **options)

    def test_invalid_report_rejected_before_ngspice(self):
        report = substrate.simulate()
        malformed = [dict(ngspice_sha256=value) for value in ('', 'xyz', None, 123, '0' * 63, 'A' * 64)]
        malformed.extend([dict(ngspice_version='43.0'), dict(fault='unknown'),
                          dict(psub_v=False), dict(dnwell_v=True)])
        with patch.object(subprocess, 'run') as run:
            for changes in malformed:
                self.reseal(report, **changes)
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    substrate.verify(self.path)
            self.reseal({k: v for k, v in report.items() if k != 'ngspice_sha256'})
            with self.assertRaises(ValueError):
                substrate.verify(self.path)
            self.path.write_bytes(canonical_json(dict(report, ngspice_sha256='1' * 64)))
            with self.assertRaisesRegex(ValueError, 'report SHA-256 mismatch'):
                substrate.verify(self.path)
            run.assert_not_called()


class SubstrateTests(unittest.TestCase):
    def test_guard_short_bias_translation_and_dynamic_headroom(self):
        nominal = substrate.simulate()
        shorted = substrate.simulate('kelvin_return_shorted')
        edge = substrate.simulate(dnwell_v=substrate.MIN_HEADROOM_V)
        self.assertEqual(edge['status'], 'pass')
        for psub_v, dnwell_v in ((0, .12), (.9, 1.), (0, .1499)):
            with self.subTest(psub_v=psub_v, dnwell_v=dnwell_v), patch.object(substrate, 'executable') as tool:
                with self.assertRaisesRegex(ValueError, r'ERC.*0\.15 V.*headroom.*100 ps'):
                    substrate.simulate(psub_v=psub_v, dnwell_v=dnwell_v)
                tool.assert_not_called()
        peaks = nominal['path_peak_mv']
        self.assertEqual(nominal['status'], 'pass')
        self.assertLess(peaks['dnwell'], peaks['guard'])
        self.assertLess(peaks['guard'], peaks['psub'])
        self.assertLess(nominal['isolation_psub_db'], nominal['isolation_guard_db'])
        self.assertLess(nominal['isolation_guard_db'], nominal['isolation_dnwell_db'])
        self.assertGreater(shorted['path_peak_mv']['guard'], peaks['guard'])
        self.assertLessEqual(shorted['path_peak_mv']['guard'], peaks['psub'])
        self.assertLess(shorted['guard_gain_db'], nominal['guard_gain_db'])
        self.assertAlmostEqual(shorted['dnwell_gain_db'], nominal['dnwell_gain_db'])
        for psub_v, dnwell_v in ((.9, 1.9), (-.5, .5)):
            with self.subTest(psub_v=psub_v, dnwell_v=dnwell_v):
                shifted = substrate.simulate(psub_v=psub_v, dnwell_v=dnwell_v)
                self.assertEqual(shifted['status'], 'pass')
                for name in substrate.PATHS:
                    self.assertAlmostEqual(shifted['path_peak_mv'][name], peaks[name], places=7)
                    metric = f'isolation_{name}_db'
                    self.assertAlmostEqual(shifted[metric], nominal[metric], places=7)
