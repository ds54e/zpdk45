# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Import selection for standalone modules in the installed kit."""
import ast
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout import pdk


class ReducedModuleImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(pdk, 'ROOT', root))
        (root/'generators').mkdir()
        (root/'tools').mkdir()
        (root/'localmod.py').touch()
        self.preamble = self.reduce('')

    def reduce(self, source, names=()):
        (pdk.ROOT/'sample.py').write_text(source)
        return pdk.reduced_module('sample.py', names)

    def test_relative_imports(self):
        for statement in ('from . import helper', 'from . import a, b',
                          'from .internal_sub import secret', 'from ..pkg import secret',
                          'from ..sub import c'):
            with self.subTest(statement=statement):
                self.assertEqual(self.reduce(statement), self.preamble)

    def test_mixed_imports(self):
        for statement, expected in (
            ('import generators.klayout.lvs, os', 'import os'),
            ('import os, tools.strict_io, sys', 'import os, sys'),
            ('import os, generators.klayout.lvs', 'import os'),
            ('import generators.klayout.lvs, pathlib as P, tools.strict_io', 'import pathlib as P'),
            ('import os as _os, tools.strict_io as _io', 'import os as _os'),
            ('import localmod, json', 'import json'),
        ):
            with self.subTest(statement=statement):
                self.assertEqual(self.reduce(statement), self.preamble + expected + '\n')

    def test_only_internal_imports(self):
        source = ('import generators.klayout.lvs, tools.strict_io\n'
                  'from tools.strict_io import canonical_json\n'
                  'from localmod import helper\n')
        self.assertEqual(self.reduce(source), self.preamble)

    def test_library_imports(self):
        source = 'from pathlib import Path\nimport sys\n'
        self.assertEqual(self.reduce(source), self.preamble + source)

    def test_header_and_requested_definition(self):
        header = '# Copyright\n# License\n'
        source = header + 'from . import helper\nimport sys, localmod\nVALUE = 1\n'
        self.assertEqual(self.reduce(source, ('VALUE',)),
                         header + self.preamble + 'import sys\n\n\nVALUE = 1\n')

    def test_imports_sharing_assignment_lines(self):
        for source, expected in (
            ('from . import helper; VALUE = 1', ['VALUE = 1']),
            ('VALUE = 1; import os, generators.klayout.lvs as lvs', ['VALUE = 1', 'import os']),
            ('from tools.strict_io import (\n    canonical_json,\n); VALUE = 1', ['VALUE = 1']),
            ('import sys as s, localmod; VALUE = 1; from pathlib import Path',
             ['import sys as s', 'VALUE = 1', 'from pathlib import Path']),
            ('other = "é; #"; VALUE = (\n    1  # ;\n); import localmod', ['VALUE = 1']),
        ):
            with self.subTest(source=source):
                tree = ast.parse(self.reduce(source + '\n', ('VALUE',)))
                self.assertEqual([ast.unparse(node) for node in tree.body[1:]], expected)
                namespace = {}
                exec(compile(tree, '<reduced>', 'exec'), namespace)
                self.assertEqual(namespace['VALUE'], 1)

    def test_decorator_after_form_feed_and_filtered_import(self):
        definition = '@property\ndef value(self): return 1\n'
        source = 'other = "\f"\nfrom . import helper\n' + definition
        self.assertEqual(self.reduce(source, ('value',)), self.preamble + '\n\n' + definition)

    def test_missing_definition(self):
        with self.assertRaisesRegex(ValueError, r"^sample\.py: missing definitions \['absent'\]$"):
            self.reduce('from . import helper\nVALUE = 1\n', ('VALUE', 'absent'))
