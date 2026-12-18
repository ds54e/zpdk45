# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Interpreter selection and early refusals, including deliberate old versions."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.hvt_fit_fixture import guarded_run

from checks.common import job_budget
from env.python_requirement import require_python
from tests.test_klayout_python import APPLICATION_SCRIPTS

# The longest path or module invocation took 0.389 s.
REFUSAL_SECONDS = 1.25

ROOT = Path(__file__).resolve().parents[1]
HVT_NMOS_REPLAY = ROOT / 'models/fit/log/hvt/n/replay.py'
SYS_BOOTSTRAP_SCRIPTS = {
    HVT_NMOS_REPLAY,
    ROOT / 'examples/repro_bundles/pex_coupling_drop/verify.py',
    ROOT / 'examples/repro_bundles/sta_false_optimism_guard/verify.py',
}
TARGETS = ('pdk', 'check', 'check-fast', 'check-full-tests')
BOOTSTRAP_TARGETS = ('fetch', 'tools', 'image', 'tools-check', 'check-in-container')
ENTRY_POINT_FOLDERS = ('checks', 'generators', 'models', 'examples', 'tools')
INLINE_REFUSAL = ast.unparse(ast.parse(r"""
found = '.'.join(str(part) for part in sys.version_info[:3])
sys.stderr.write(f'Python {found} was found; Python 3.12 or later is required; '
                 'select the pinned interpreter with TOOLS_PREFIX.\n')
raise SystemExit(2)
"""))


def run_old_entry_point(relative, launch):
    return guarded_run([sys.executable, '-c',
                        'import runpy, sys; sys.version_info = (3, 9, 25); ' + launch],
                       cwd=ROOT, text=True, capture_output=True, timeout=REFUSAL_SECONDS,
                       env=dict(os.environ, OMP_THREAD_LIMIT='1'),
                       operation=f'Python entry point refusal {relative}')


def entry_point_candidates(root=ROOT):
    return {path for folder in ENTRY_POINT_FOLDERS for path in (root/folder).rglob('*.py')}


def entry_points(root=ROOT):
    # tests/ is guarded on package import: modules are run with unittest,
    # not as scripts. tests/run_tests.py is the standalone test runner.
    paths = {root / name for name in (
        'checks/run_all.py', 'tests/run_tests.py', 'tests/__init__.py')}
    for path in entry_point_candidates(root):
        # KLayout owns the interpreter for these application scripts.
        if path.relative_to(root).as_posix() in APPLICATION_SCRIPTS:
            continue
        tree = ast.parse(path.read_text())
        if any(isinstance(node, ast.If) and '__name__' in ast.unparse(node.test)
               and '__main__' in ast.unparse(node.test) for node in tree.body):
            paths.add(path)
    return sorted(paths)


def has_main_block(source):
    return any(isinstance(node, ast.If)
               and any(isinstance(part, ast.Name) and part.id == '__name__'
                       for part in ast.walk(node.test))
               and any(isinstance(part, ast.Constant) and part.value == '__main__'
                       for part in ast.walk(node.test))
               for node in ast.walk(ast.parse(source)))


def guarded_before_kit(source, *, sys_bootstrap=False):
    """Require a top-level guard before any other project import or work."""
    imported = False
    for node in ast.parse(source).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # Module docstring.
        if (isinstance(node, ast.Assign) and len(node.targets)==1
                and ast.unparse(node.targets[0])=='sys.dont_write_bytecode'
                and isinstance(node.value, ast.Constant) and node.value.value is True):
            # Suppressing import caches is safe before the guard and keeps
            # commands from writing outside their selected output directory.
            continue
        if (isinstance(node, ast.If) and
                ast.unparse(node.test) == "__name__ == '__main__'" and not node.orelse):
            # Imported library code also runs inside the pinned application;
            # its standalone module entry point must still refuse early.
            body = '\n'.join(ast.unparse(child) for child in node.body)
            if imported:
                return body == 'require_python()'
            # A standalone script may check sys before loading any project code.
            if not sys_bootstrap or len(node.body) != 1 or not isinstance(node.body[0], ast.If):
                return False
            version = node.body[0]
            return (ast.unparse(version.test) == 'sys.version_info[:2] < (3, 12)'
                    and not version.orelse
                    and '\n'.join(ast.unparse(child) for child in version.body) == INLINE_REFUSAL)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = ([node.module] if isinstance(node, ast.ImportFrom)
                       else [alias.name for alias in node.names])
            if modules == ['env.python_requirement']:
                imported = any(alias.name == 'require_python' and alias.asname is None
                               for alias in node.names)
            elif any(module.split('.')[0] not in sys.stdlib_module_names
                     and module != '__future__' for module in modules):
                return False
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Name) and call.func.id == 'require_python':
                return imported and not call.args and not call.keywords
            if ast.unparse(call.func) != 'sys.path.insert':
                return False
        else:
            return False
    return False


class PythonRequirementTests(unittest.TestCase):
    def test_version_boundaries_and_diagnostic(self):
        for version in ((3, 9, 25), (3, 11, 0), (3, 12, 0), (3, 14, 1)):
            with self.subTest(version=version), redirect_stderr(io.StringIO()) as error:
                if version[:2] < (3, 12):
                    with self.assertRaises(SystemExit) as caught:
                        require_python(version)
                    self.assertEqual(caught.exception.code, 2)
                    message = error.getvalue()
                    self.assertEqual(len(message.splitlines()), 1)
                    for text in ('.'.join(map(str, version)), '3.12 or later',
                                 'TOOLS_PREFIX', 'PYTHON', 'container'):
                        self.assertIn(text, message)
                else:
                    require_python(version)
                    self.assertEqual(error.getvalue(), '')

    def test_helper_uses_only_old_python_syntax_and_sys(self):
        tree = ast.parse((ROOT / 'env/python_requirement.py').read_text(),
                         feature_version=(3, 6))
        imports = [ast.unparse(node) for node in ast.walk(tree)
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(imports, ['import sys'])

    def test_every_entry_point_guards_before_kit_imports(self):
        for path in entry_points():
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertTrue(guarded_before_kit(path.read_text(), sys_bootstrap=path in SYS_BOOTSTRAP_SCRIPTS))

    def test_unguarded_entry_point_directly_under_examples(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root/'examples/unguarded.py'
            script.parent.mkdir()
            script.write_text("if __name__ == '__main__':\n    print('example')\n")
            self.assertIn(script, entry_points(root))
            self.assertFalse(guarded_before_kit(script.read_text()))

    def test_test_modules_are_not_script_entry_points(self):
        for path in sorted((ROOT / 'tests').rglob('test_*.py')):
            with self.subTest(module=path.relative_to(ROOT)):
                self.assertFalse(has_main_block(path.read_text()))

    def test_main_block_control_detects_both_comparison_orders(self):
        for source in ("if __name__ == '__main__': unittest.main()",
                       'if "__main__" == __name__:\n    unittest.main()'):
            with self.subTest(source=source):
                self.assertTrue(has_main_block(source))
        self.assertFalse(has_main_block('class Tests: pass'))

    def test_unittest_module_refuses_old_python_before_importing_tests(self):
        result = subprocess.run([sys.executable, '-c',
            'import runpy, sys; sys.version_info = (3, 9, 25); '
            "sys.argv = ['unittest', 'tests.test_pex_rules']; "
            "runpy.run_module('unittest', run_name='__main__')"],
            cwd=ROOT, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertTrue(result.stderr.startswith('Python 3.9.25 was found;'))
        self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_source_control_detects_missing_late_and_conditional_guards(self):
        good = ('from env.python_requirement import require_python\n'
                'require_python()\nfrom checks import common\n')
        self.assertTrue(guarded_before_kit(good))
        self.assertTrue(guarded_before_kit('import sys\nsys.dont_write_bytecode = True\n'+good))
        for setting in ('False', '1', 'open("cache", "w")'):
            self.assertFalse(guarded_before_kit('import sys\nsys.dont_write_bytecode = '+setting+'\n'+good))
        self.assertFalse(guarded_before_kit('import sys\nsys.dont_write_bytecode = True\n'))
        for bad in (good.replace('require_python()\n', ''),
                    'from checks import common\n' + good,
                    good.replace('require_python()\n', 'if False:\n    require_python()\n'),
                    good.replace('require_python()\n', 'def later():\n    require_python()\n')):
            with self.subTest(source=bad):
                self.assertFalse(guarded_before_kit(bad))

    def test_inline_guard_rejects_project_import_before_diagnostic(self):
        source = HVT_NMOS_REPLAY.read_text()
        self.assertTrue(guarded_before_kit(source, sys_bootstrap=True))
        bad = source.replace('        sys.stderr.write(',
                             '        from checks import common\n        sys.stderr.write(', 1)
        self.assertFalse(guarded_before_kit(bad, sys_bootstrap=True))

    def test_entry_points_actually_refuse_before_work(self):
        tasks = []
        for path in entry_points():
            relative = path.relative_to(ROOT)
            launches = ['runpy.run_path(' + repr(str(path)) + ", run_name='__main__')"]
            if relative.parts[0] in ('generators', 'models', 'examples'):
                launches.append('runpy.run_module(' + repr('.'.join(relative.with_suffix('').parts)) +
                                ", run_name='__main__')")
            tasks.extend((relative, launch) for launch in launches)
        # The fast runner counts this class as one slot: at most four launches, each with three processes.
        with ThreadPoolExecutor(max_workers=min(4, max(1, job_budget() // 4))) as pool:
            # Assert on this thread, in task order. A hang fails only its own subtest.
            for (relative, launch), future in zip(tasks, [pool.submit(run_old_entry_point, *t) for t in tasks]):
                with self.subTest(path=relative, launch=launch):
                    result = future.result()
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, '')
                    self.assertTrue(result.stderr.startswith('Python 3.9.25 was found;'))
                    self.assertEqual(len(result.stderr.splitlines()), 1)


class MakePythonTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(subprocess.check_output(['mktemp', '-d'], text=True).strip())
        self.addCleanup(shutil.rmtree, self.scratch)
        (self.scratch / 'env').mkdir()
        shutil.copyfile(ROOT / 'Makefile', self.scratch / 'Makefile')
        shutil.copyfile(ROOT / 'env/python_requirement.py',
                        self.scratch / 'env/python_requirement.py')
        self.environment = dict(os.environ)
        for name in ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'PYTHON', 'TOOLS_PREFIX'):
            self.environment.pop(name, None)

    def make(self, *args):
        return subprocess.run(['make', '--no-print-directory', *args], cwd=self.scratch,
                              env=self.environment, text=True, capture_output=True, timeout=10)

    def test_every_target_selects_prefix_fallback_and_override(self):
        prefix = self.scratch / 'prefix'
        (prefix / 'bin').mkdir(parents=True)
        for selection, interpreter in (('fallback', 'python3'),
                                       ('prefix', str(prefix / 'bin/python')),
                                       ('override', sys.executable)):
            if selection == 'prefix':
                (prefix / 'bin/python').symlink_to(sys.executable)
            for target in TARGETS:
                with self.subTest(selection=selection, target=target):
                    args = ['-n', target, 'TOOLS_PREFIX=' + str(prefix)]
                    if selection == 'override':
                        args.append('PYTHON=' + sys.executable)
                    result = self.make(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    commands = result.stdout.splitlines()
                    self.assertEqual(commands[0], '"' + interpreter + '" env/python_requirement.py')
                    for command in commands[1:]:
                        self.assertIn('"' + interpreter + '"', command)

    def test_every_target_refuses_old_python_before_any_work(self):
        old = self.scratch / 'old-python'
        old.write_text('#!' + sys.executable + '\nimport runpy, sys\n'
                       'sys.version_info = (3, 11, 0)\n'
                       "runpy.run_path(sys.argv[1], run_name='__main__')\n")
        old.chmod(0o700)
        for target in TARGETS:
            with self.subTest(target=target):
                result = self.make(target, 'PYTHON=' + str(old))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn('Python 3.11.0 was found; Python 3.12 or later', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertFalse((self.scratch / 'build').exists())

    def test_bootstrap_targets_use_host_python_regardless_of_selection(self):
        prefix = self.scratch / 'prefix'
        (prefix / 'bin').mkdir(parents=True)
        (prefix / 'bin/python').symlink_to(sys.executable)
        for selection in ([], ['TOOLS_PREFIX=' + str(prefix)],
                          ['TOOLS_PREFIX=' + str(prefix), 'PYTHON=must-not-run']):
            for target in BOOTSTRAP_TARGETS:
                with self.subTest(selection=selection, target=target):
                    result = self.make('-n', target, *selection)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    commands = result.stdout.splitlines()
                    self.assertEqual(len(commands), 1, result.stdout)
                    self.assertNotIn('python_requirement', result.stdout)
                    self.assertNotIn('must-not-run', result.stdout)
                    if target in ('fetch', 'tools'):
                        script = 'fetch.sh' if target == 'fetch' else 'install-tools.sh'
                        self.assertTrue(commands[0].startswith('./env/' + script + ' '))
                        source = (ROOT / 'env' / script).read_text()
                        self.assertIn('python3 ', source)
                        self.assertNotIn('PYTHON', source.replace('PYTHONDONTWRITEBYTECODE', ''))
                    else:
                        self.assertTrue(commands[0].startswith('python3 env/'), result.stdout)
