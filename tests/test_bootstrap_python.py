# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep tool bootstrap scripts usable before the kit's Python is installed."""
import ast
import os
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

# These APIs occur in kit code, but are absent from the host's Python 3.9.
NEWER_NAMES = {'contextlib.chdir', 'sys.stdlib_module_names'}


def incompatible_names(tree):
    """Resolve imports and aliases when checking names unavailable on the host."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = (node.module or '') + '.' + alias.name

    def qualified(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return qualified(node.value) + '.' + node.attr
        return ''

    names = {qualified(node) for node in ast.walk(tree)
             if isinstance(node, (ast.Name, ast.Attribute))}
    return (names | set(aliases.values())) & NEWER_NAMES


class BootstrapPythonTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('python3.9'), 'python3.9 is not available on PATH')
    def test_every_env_script_starts_with_python39(self):
        # check_in_container has no argument parser; import it without running
        # a container. The requirement helper must also be imported, not run.
        import_only = {'check_in_container.py', 'python_requirement.py'}
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        for path in sorted((ROOT / 'env').glob('*.py')):
            with self.subTest(script=path.name):
                if path.name in import_only or path.name == '__init__.py':
                    argv = ['python3.9', '-c',
                            'from pathlib import Path; '
                            'p = Path(' + repr(str(path)) + '); '
                            'exec(compile(p.read_text(), str(p), "exec"), '
                            '{"__file__": str(p), "__name__": "bootstrap_probe"})']
                else:
                    argv = ['python3.9', str(path), '--help']
                result = subprocess.run(argv, cwd=ROOT / 'env', env=environment,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if path.name not in import_only and path.name != '__init__.py':
                    self.assertIn('usage:', result.stdout)

    def test_env_scripts_use_python39_grammar_and_apis(self):
        for path in sorted((ROOT / 'env').glob('*.py')):
            with self.subTest(script=path.name):
                source = path.read_text()
                tree = ast.parse(source, feature_version=(3, 9))
                self.assertFalse(incompatible_names(tree))
                if path.name != 'python_requirement.py':
                    self.assertNotIn('python_requirement', source)
                    self.assertNotIn('require_python', source)

    def test_api_control_rejects_contextlib_chdir_but_allows_removeprefix(self):
        for source, expected in (
            ('import contextlib; contextlib.chdir("build")', {'contextlib.chdir'}),
            ('import contextlib as ctx; ctx.chdir("build")', {'contextlib.chdir'}),
            ('from contextlib import chdir as cd; cd("build")', {'contextlib.chdir'}),
            ('import sys; sys.stdlib_module_names', {'sys.stdlib_module_names'}),
            ('import os; os.chdir("build")', set()),
            ('str.removeprefix("sha256:abc", "sha256:")', set()),
            ('"sha256:abc".removeprefix("sha256:")', set()),
        ):
            with self.subTest(source=source):
                self.assertEqual(incompatible_names(ast.parse(source)), expected)

    def test_grammar_control_rejects_newer_syntax(self):
        with self.assertRaises(SyntaxError):
            ast.parse('match value:\n    case 1: pass\n', feature_version=(3, 9))
