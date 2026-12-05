# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Discovery sets the mode before evaluating unittest's import-time skips."""
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from generators.klayout import release
from tests import run_tests

MODE = 'ZPDK45_TEST_MODE'
FAST_CONDITION = "os.environ.get('ZPDK45_TEST_MODE') == 'fast'"
CONTROL = """\
import os
from pathlib import Path
import unittest

MODE_AT_IMPORT = os.environ.get('ZPDK45_TEST_MODE')

@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'fast negative control')
class Control(unittest.TestCase):
    def test_runs(self):
        self.assertEqual(MODE_AT_IMPORT, 'full')
        self.assertEqual(os.environ['ZPDK45_TEST_MODE'], 'full')
        Path(__file__).with_suffix('.ran').touch()
"""


def fast_gates():
    """Find both class and method decorators and the runtime skip checks."""
    decorated, runtime = {}, set()
    for path in (run_tests.ROOT/'tests').rglob('test_*.py'):
        source = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        module = '.'.join(path.relative_to(run_tests.ROOT/'tests').with_suffix('').parts)
        for cls in (node for node in source.body if isinstance(node, ast.ClassDef)):
            setup = next((node.body for node in cls.body if isinstance(node, ast.FunctionDef)
                          and node.name == 'setUp'), [])
            for method in (node for node in cls.body if isinstance(node, ast.FunctionDef)
                           and node.name.startswith('test_')):
                name = f'{module}.{cls.name}.{method.name}'
                for decorator in cls.decorator_list + method.decorator_list:
                    if (isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == 'unittest.skipIf'
                            and decorator.args and ast.unparse(decorator.args[0]) == FAST_CONDITION):
                        decorated.setdefault(name, set()).add(ast.literal_eval(decorator.args[1]))
                for node in setup + method.body:
                    if (isinstance(node, ast.If) and ast.unparse(node.test) == FAST_CONDITION
                            and any(ast.unparse(stmt).startswith('self.skipTest(') for stmt in node.body)):
                        runtime.add(name)
    return decorated, runtime


def check_live(mode):
    check = unittest.TestCase()
    check.assertNotIn(MODE, os.environ)
    launches = []

    def forbid_launch(event, args):
        if event in {'subprocess.Popen', 'os.exec', 'os.posix_spawn', 'os.spawn', 'os.system'}:
            launches.append((event, args[0]))
            raise AssertionError(f'Unexpected process launch: {launches[-1]}')

    sys.addaudithook(forbid_launch)
    decorated, runtime = fast_gates()
    check.assertTrue(decorated)
    check.assertTrue(runtime)
    jobs = {job[0]: job for job in run_tests.plan(mode)}
    check.assertNotIn(MODE, os.environ)
    gated = decorated.keys() | runtime
    check.assertEqual(gated - jobs.keys(), set())
    for name in sorted(gated):
        test, = unittest.defaultTestLoader.loadTestsFromName(name)
        method = getattr(test, test._testMethodName)
        skip_reasons = {item.__unittest_skip_why__ for item in (type(test), method)
                        if getattr(item, '__unittest_skip__', False)}
        mode_reasons = decorated.get(name, set())
        check.assertEqual(skip_reasons & mode_reasons, mode_reasons if mode == 'fast' else set(), name)
        if mode == 'fast':
            row = run_tests.execute(jobs[name], mode)
            check.assertEqual(row['status'], 'pass', row['output'])
            check.assertIn('OK (skipped=1)', row['output'], name)
    check.assertEqual(launches, [])


def check_kit_13(mode):
    with (patch.object(release, 'kit_version', return_value=(1, 3)),
          patch.object(run_tests, 'kit_version', return_value=(1, 3))):
        check_live(mode)
    kelvin = sys.modules['test_pex_kelvin'].KelvinLive
    unittest.TestCase().assertEqual(kelvin.__unittest_skip_why__, 'requires installed wire corners')


def check_control(mode, directory):
    check = unittest.TestCase()
    check.assertNotIn(MODE, os.environ)
    root = Path(directory)
    marker = root/'tests/test_discovery_control.ran'
    other = 'full' if mode == 'fast' else 'fast'
    with (patch.object(run_tests, 'ROOT', root), patch.object(run_tests, 'EXTRA_TESTS', root/'extras'),
          patch.object(run_tests, 'FULL_ONLY', set()), patch.object(run_tests, 'SHARDED', set())):
        job, = run_tests.plan(mode)
        check.assertNotIn(MODE, os.environ)
        name = job[0].rsplit('.', 2)[0]
        module = sys.modules[name]
        rows, error = run_tests.collect_jobs(mode, [job], processes=1, timeout=30)
        check.assertFalse(error)
        for requested, row in ((mode, rows[0]), (other, None), (mode, None)):
            if row is None:
                marker.unlink(missing_ok=True)
                row = run_tests.execute(job, requested)
            check.assertEqual(row['status'], 'pass', row['output'])
            check.assertEqual('skipped=1' in row['output'], requested == 'fast')
            check.assertEqual(marker.exists(), requested == 'full')

        # Discovery refreshes cached decorators when the mode changes.
        original_class = module.Control
        for requested in (other, mode):
            check.assertEqual(run_tests.plan(requested), [job])
            check.assertEqual(os.environ[MODE], mode)
            check.assertIs(sys.modules[name], module)
            check.assertEqual(getattr(module.Control, '__unittest_skip__', False), requested == 'fast')
        check.assertIsNot(module.Control, original_class)
        refreshed_class = module.Control
        check.assertEqual(run_tests.plan(mode), [job])
        check.assertIs(module.Control, refreshed_class)


class FastModeDiscoveryTests(unittest.TestCase):
    def probe(self, function, *args):
        env = os.environ.copy()
        env.pop(MODE, None)
        code = (f'from tests.test_fast_mode_discovery import {function}\n'
                f'{function}(*{args!r})')
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=run_tests.ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_live_gates_skip_in_fast_mode(self):
        self.probe('check_live', 'fast')

    def test_live_gates_are_available_in_full_mode(self):
        self.probe('check_live', 'full')

    def test_live_gates_allow_kit_version_skips(self):
        for mode in ('fast', 'full'):
            with self.subTest(mode=mode):
                self.probe('check_kit_13', mode)

    def test_plan_restores_caller_mode_after_discovery_error(self):
        def discovery_error(_):
            self.assertEqual(os.environ.get(MODE), 'full')
            raise RuntimeError('discovery error control')

        for previous in (None, 'fast'):
            with (self.subTest(previous=previous), patch.dict(os.environ),
                  patch.object(run_tests, 'discovered_modules', return_value=set()),
                  patch.object(unittest.defaultTestLoader, 'discover', side_effect=discovery_error)):
                if previous is None:
                    os.environ.pop(MODE, None)
                else:
                    os.environ[MODE] = previous
                with self.assertRaisesRegex(RuntimeError, 'discovery error control'):
                    run_tests.plan('full')
                self.assertEqual(os.environ.get(MODE), previous)

    def test_temporary_module_in_both_modes_and_after_switching(self):
        helper_control = 'from sampling_support import fast\n' + CONTROL.replace(FAST_CONDITION, 'fast()')
        for decorator, source in (('literal', CONTROL), ('helper', helper_control)):
            root = Path(subprocess.check_output(['mktemp', '-d'], text=True).strip())
            self.addCleanup(shutil.rmtree, root)
            (root/'tests').mkdir()
            (root/'tests/test_discovery_control.py').write_text(source, encoding='utf-8')
            for mode in ('fast', 'full'):
                with self.subTest(decorator=decorator, mode=mode):
                    self.probe('check_control', mode, str(root))
