# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The bundle verifier uses the selected scratch directory for temporary files."""
import ast
from contextlib import redirect_stdout
import io
from itertools import product
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import zpdk45_cli


class VerifyTmpdirConfinement(unittest.TestCase):
    def test_child_uses_selected_scratch_parent_and_sanitized_environment(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        parent = root / 'scratch'
        snapshot = parent / 'snapshot'
        snapshot.mkdir(parents=True)
        bundle_dir = root / 'bundle'
        bundle_dir.mkdir()
        bundle_link = root / 'bundle-link'
        bundle_link.symlink_to(bundle_dir, target_is_directory=True)
        report = snapshot / 'report.txt'
        verifier = snapshot / 'verify.py'
        verifier.write_text(
            "import os\n"
            "import tempfile\n"
            "with open('report.txt', 'w', encoding='utf-8') as report:\n"
            "    print(repr((os.environ.get('TMPDIR'), tempfile.gettempdir(),\n"
            "                dict(os.environ))), file=report)\n",
            encoding='utf-8',
        )

        tmpdirs = {
            'unset': {},
            'empty': {'TMPDIR': ''},
            'system': {'TMPDIR': '/tmp'},
            'bundle link': {'TMPDIR': str(bundle_link)},
            'already selected': {'TMPDIR': str(parent)},
        }
        paths = ({}, {'PATH': str(root)})
        for state, make_parent, path_env in product(tmpdirs, (str, Path), paths):
            with self.subTest(tmpdir=state, parent_type=make_parent.__name__, path=path_env):
                inherited = dict(path_env, **tmpdirs[state], ZPDK45_SECRET_TEST='1',
                                 PYTHONPATH='ignored', PYTHONDONTWRITEBYTECODE='0', LC_ALL='C')
                expected = dict(path_env, TMPDIR=str(parent), PYTHONPATH='',
                                PYTHONDONTWRITEBYTECODE='1', LC_ALL='C.UTF-8')
                report.unlink(missing_ok=True)
                with patch.dict(os.environ, inherited, clear=True), redirect_stdout(io.StringIO()):
                    status = zpdk45_cli._verify(SimpleNamespace(timeout=5), snapshot,
                                                verifier.stat().st_size, make_parent(parent))
                self.assertEqual(status, zpdk45_cli.PASSED)
                self.assertEqual(ast.literal_eval(report.read_text(encoding='utf-8')),
                                 (str(parent), str(parent), expected))
