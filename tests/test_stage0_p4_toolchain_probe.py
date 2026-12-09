# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise P4 verdicts, numeric checks and publication without EDA tools."""

from contextlib import nullcontext, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import stat
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from tools import stage0_p4_toolchain_probe as p4

def timing_report(*times):
    return ''.join(f'Path Type: {side}\n  {t} data arrival time\n  -{t} data arrival time\n'
                   for side, t in zip(('min', 'max') * 2, times, strict=True))

class ToolchainProbe(unittest.TestCase):
    def setUp(self):
        p4.BUILD.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=p4.BUILD)))
        self.enterContext(patch.object(p4, 'BUILD', self.root))
        self.enterContext(patch.dict(os.environ, {'TOOLS_PREFIX': str(self.root / 'tools')}))
        self.cm, self.out = self.root / 'cm', self.root / 'report.json'
        self.cm.mkdir()
        self.enterContext(redirect_stderr(StringIO()))
        self.version = self.enterContext(patch.object(p4, 'verify_version', return_value='pinned'))
        self.benchmark = self.enterContext(patch.object(p4, 'latch_benchmark', return_value={'passed': True}))

    def invoke(self, probe, *options):
        return p4.main([probe, '--out', str(self.out), *map(str, options)])

    def test_missing_codemodels_runs_benchmark_and_publishes_private_sorted_json(self):
        self.assertEqual(self.invoke('xspice', '--cm-dir', self.cm), 0)
        self.benchmark.assert_called_once()
        raw = self.out.read_bytes()
        receipt = json.loads(raw)
        self.assertFalse(receipt['xspice_cm_present'])
        self.assertTrue(receipt['ks1_xspice_triggered'] and receipt['b_source_benchmark']['passed'])
        self.assertEqual(raw, p4.canonical(receipt))
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        with self.assertRaises(ValueError):
            p4.canonical({'invalid': float('nan')})

    def test_gpl_file_and_startup_directive_refuse_before_launch(self):
        for name, content in (('table.cm', b''), ('spinit', b'codemodel "./table.cm"\n')):
            with self.subTest(name=name):
                forbidden = self.cm / name
                forbidden.write_bytes(content)
                self.assertEqual(self.invoke('xspice', '--cm-dir', self.cm), 2)
                receipt = json.loads(self.out.read_bytes())
                self.assertIn('GPL table.cm forbidden', receipt['errors'][0])
                self.assertTrue(receipt['ks1_xspice_triggered'])
                self.assertTrue((p4.ROOT / receipt['repro_bundle'] / 'failure.json').is_file())
                forbidden.unlink()
        self.version.assert_not_called()
        self.benchmark.assert_not_called()

    def test_distinct_hashseeds_require_identical_native_bridge_bytes(self):
        for name in p4.CM_NAMES:
            (self.cm / name).touch()
        seen, change_payload = [], False
        def launch(prefix, name, args, folder, log, seed):
            seen.append(seed)
            payload = seed if change_payload else 'same simulation data'
            (folder / 'feedback.raw').write_text(f'Title: feedback\nDate: fixed\n{payload}\n')
            (folder / 'bridge.dat').write_text('0 1 0\n5e-10 1 0\n2e-9 0 1\n4e-9 1 0\n7e-9 0 1\n12e-9 1 0\n')
            return 'No. of Data Rows : 6\n', 1
        with patch.object(p4, 'run_tool', side_effect=launch):
            files = p4.find_codemodels(self.root, self.cm)
            self.assertTrue(p4.bridge_probe(self.root, self.root, files)['bit_identical_raw'])
            self.assertEqual(seen, ['1', '42'])
            change_payload = True
            with self.assertRaisesRegex(p4.ProbeError, 'raw outputs differ'):
                p4.bridge_probe(self.root, self.root, files)

    def test_child_environment_enforces_pinned_directory_and_single_thread(self):
        prefix = self.root / 'tools'
        with patch.dict(os.environ, {'OMP_THREAD_LIMIT': '32', 'SPICE_LIB_DIR': '/elsewhere'}):
            with patch.object(p4.subprocess, 'run', return_value=CompletedProcess([], 0, '')) as launch:
                p4.run_tool(prefix, 'ngspice', ('--version',), self.root, 'version.log', seed='42')
        self.assertEqual(launch.call_args.args[0], [prefix / 'bin/ngspice', '--version'])
        env = launch.call_args.kwargs['env']
        self.assertEqual(env['SPICE_LIB_DIR'], str(prefix / 'share/ngspice'))
        self.assertEqual(env['PYTHONHASHSEED'], '42')
        self.assertEqual(env['OMP_THREAD_LIMIT'], '1')

    def test_invalid_lib_and_spef_both_report_and_still_run_derates(self):
        broken = self.root / 'broken'
        broken.write_text('invalid fixture')
        def launch(prefix, name, args, work, log):
            if work.name != 'timing_derate':
                is_liberty = work.name == 'lvf'
                self.assertEqual((work / ('probe.lib' if is_liberty else 'probe.spef')).read_text(), 'invalid fixture')
                return ('Error: invalid liberty\n' if is_liberty else 'Warning: invalid spef\nP4_DONE\n'), 1
            self.assertIn('set_timing_derate -late -cell_delay 1.2 [get_cells u2]',
                          (work / 'probe.tcl').read_text())
            return timing_report(0.3, 0.3, 0.25, 0.35) + 'P4_DONE\n', 1
        with patch.object(p4, 'run_tool', side_effect=launch):
            self.assertEqual(self.invoke('opensta', '--lib', broken, '--spef', broken), 2)
        receipt = json.loads(self.out.read_bytes())
        self.assertTrue(receipt['ks1_opensta_triggered'])
        self.assertFalse(receipt['lvf']['passed'] or receipt['coupled_spef']['passed'])
        self.assertTrue(receipt['timing_derate']['passed'])

    def test_unsafe_parent_and_destination_are_refused(self):
        link = self.root / 'link'
        link.symlink_to(self.cm, target_is_directory=True)
        for parent, mode in ((link, 0o700), (self.cm, 0o777)):
            self.cm.chmod(mode)
            self.out = parent / 'report.json'
            self.assertEqual(self.invoke('xspice'), 2)
            self.assertFalse((self.cm / self.out.name).exists())
        self.out = self.root / 'output-link'
        self.out.symlink_to(self.cm / 'report.json')
        self.assertEqual(self.invoke('xspice'), 2)
        self.assertTrue(self.out.is_symlink())
        self.version.assert_not_called()

    def test_waveform_checks_toggling_and_voltage_error_between_traces(self):
        rail = (1.0, 1.0, 1.0, 0.9, 1.0, 1.0)
        signal = (0, 0.5, 1.0, 0.9, 0.5, 0)
        tail = (1e-9, 1.5e-9, 1.7e-9, 2e-9)
        flat = ((0, 0.7e-9, *tail), signal, rail)
        modeled = ((0, 0.72e-9, *tail), signal, rail)
        with patch.object(p4, 'CYCLES', 2):
            observed = p4.compare_latches(flat, modeled)
            self.assertAlmostEqual(observed['max_timing_error_s'] * 1e12, 20)
            self.assertGreater(observed['max_voltage_error_v'], 0)
            with self.assertRaisesRegex(p4.ProbeError, 'toggle'):
                p4.compare_latches(flat, (modeled[0], (0,) * len(rail), rail))
            with self.assertRaisesRegex(p4.ProbeError, 'Held-high latch output'):
                p4.compare_latches(flat, (modeled[0], (0, 0.5, 1.0, 1.0, 0.5, 0), rail))

    def test_spef_requires_timed_inter_net_coupling_across_whitespace(self):
        within_net = p4.SPEF.replace('3 u2:A y', '3 u2:A u1:Y').replace('2 y u2:A', '2 y u2:Y')
        disconnected = within_net.replace('0.102', '0.202').replace('0.101', '0.201').replace(
            'u1:Y 0.100\n', 'u1:Y 0.100\n4 n:13 y:17 0.100\n').replace(
            'u2:Y 0.100\n', 'u2:Y 0.100\n3 y:17 n:13 0.100\n')
        nominal = 0.301596165
        for label, spef, error in (
                ('default', p4.SPEF, None), ('wrapped', p4.SPEF.replace(' 0.100', '\n0.100'), None),
                ('same-net', within_net, 'No positive SPEF coupling'),
                ('disconnected', disconnected, 'No arrival shift from the SPEF coupling')):
            with self.subTest(fixture=label):
                self.out.write_text(spef)
                work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
                full, control = (0.481761366, 0.481761366) if error else (0.385859162, nominal)
                logs = [timing_report(nominal, nominal, t, t) +
                        'Found 1 unannotated drivers.\nFound 0 partially unannotated drivers.\n' for t in (full, control)]
                verdict = self.assertRaisesRegex(p4.ProbeError, error) if error else nullcontext()
                with patch.object(p4, 'sta_run', side_effect=logs), verdict:
                    self.assertTrue(p4.si_probe(self.root, work, self.out)['passed'])
                if label == 'disconnected':
                    expected = disconnected.replace('n:13 y:17 0.100', 'n:13 y:17 0').replace('y:17 n:13 0.100', 'y:17 n:13 0')
                    self.assertEqual((work / 'without-coupling/probe.spef').read_bytes(), expected.encode('ascii'))
