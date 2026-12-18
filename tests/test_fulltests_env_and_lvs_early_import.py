# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Runner environments and the model-free checkout used for routed LVS."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks import common, run_all
from tests import run_tests
from tools.sram_reduction_equivalence import nonoverlapping_output


class RunnerEnvironmentTests(unittest.TestCase):
    def test_netgen_setup_without_models(self):
        program = """
import sys
sys.modules['models'] = None
from generators.klayout import pdk
print(pdk.netgen_setup(pdk.lvs.load_tech(), selected=(1, 3)))
"""
        result = subprocess.run([sys.executable, '-B', '-c', program], cwd=run_all.ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('model "-circuit1 nfet_core" nmos', result.stdout)

    def test_check_scratch_is_outside_input_artifacts(self):
        with (patch.dict(os.environ), patch.object(run_all, 'enable_child_reaping'),
              patch.object(run_all, 'input_digests', side_effect=StopIteration)):
            with self.assertRaises(StopIteration):
                run_all.collect_report(None, None)
            scratch = Path(os.environ['TMPDIR'])
            self.assertEqual(scratch, (run_all.ROOT/'build/tmp').resolve())
            with tempfile.TemporaryDirectory(dir=scratch) as out:
                nonoverlapping_output(Path(out))
            with self.assertRaisesRegex(ValueError, 'Output overlaps an input artifact path'):
                nonoverlapping_output(run_all.BUILD/'tmp/result')

    def run_until_plan(self, root):
        with (patch.object(run_tests, 'ROOT', root), patch.object(tempfile, 'tempdir', None),
              patch.object(sys, 'argv', ['run_tests.py', '--mode', 'full']),
              patch.object(run_tests, 'plan', side_effect=StopIteration)):
            with self.assertRaises(StopIteration):
                run_tests.run()
            self.assertEqual(tempfile.gettempdir(), os.environ['TMPDIR'])

    def test_standalone_scratch_redirects_only_check_paths(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ):
            root = Path(work).resolve()
            checks = root/'build/checks'
            (checks/'tmp').mkdir(parents=True)
            (root/'alias').symlink_to(checks, target_is_directory=True)
            for path in (checks, checks/'tmp', root/'alias/tmp', root):
                with self.subTest(path=path):
                    os.environ['TMPDIR'] = os.path.relpath(path)
                    self.run_until_plan(root)
                    expected = root if path == root else root/'build/tmp'
                    self.assertEqual(os.environ['TMPDIR'], str(expected))

    def test_tools_path_at_check_launch_and_test_discovery(self):
        def launch(argv, *, name, env, **kwargs):
            self.assertEqual(env['PATH'], expected)
            common.write_json(argv[-1], dict(name=name, status='pass', counts={}, tool_versions={}, wall_seconds=0))
            return 0

        with tempfile.TemporaryDirectory() as work, redirect_stdout(StringIO()):
            root = Path(work).resolve()
            (root/'bin').mkdir()
            path = str(root/'other')
            pinned = str(root/'bin') + os.pathsep + path
            for prefix, initial, expected in ((None, path, path), (root/'missing', path, path),
                                              (root, path, pinned), (root, pinned, pinned)):
                with (self.subTest(prefix=prefix, initial=initial), patch.dict(os.environ, PATH=initial, TMPDIR=work),
                      patch.object(run_all, 'BUILD', root), patch.object(run_all, 'launch_check', launch)):
                    if prefix is None:
                        os.environ.pop('TOOLS_PREFIX', None)
                    else:
                        os.environ['TOOLS_PREFIX'] = os.path.relpath(prefix)
                    for name in ('full-tests', 'drc'):
                        self.assertEqual(run_all.run_one(name, 1)['status'], 'pass')
                    self.assertEqual(os.environ['PATH'], initial)
                    self.run_until_plan(root)
                    self.assertEqual(os.environ['PATH'], expected)
