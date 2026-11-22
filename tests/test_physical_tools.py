# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tool entry points must retain the selected environment's symlink path."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from generators.klayout.manifest import executable


class ToolPathTests(unittest.TestCase):
    def test_python_symlink_keeps_environment_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'bin').mkdir()
            target=root/'base-python';target.write_text('fixture')
            entry=root/'bin/python';entry.symlink_to(target)
            with patch.dict(os.environ, {'TOOLS_PREFIX':str(root)}):
                self.assertEqual(executable('python'),str(entry))
                self.assertNotEqual(executable('python'),str(entry.resolve()))
