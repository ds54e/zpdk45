# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the installed minimum routing layer used by OpenROAD setup."""
from pathlib import Path
import tempfile
import unittest

from generators.digital.flow.scripts import setup
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.platform.generate import config
from tests.library_fixture import file_inventory


ASSIGNMENT = 'export MIN_ROUTING_LAYER = '


class RoutingLayerAssignmentTests(unittest.TestCase):
    def setUp(self):
        self.pdk = Path(self.enterContext(tempfile.TemporaryDirectory()))
        platform = self.pdk / 'libs.tech/openroad'
        platform.mkdir(parents=True)
        self.config_path = platform / 'config.mk'
        library_path = self.pdk / LIBERTY_PATH
        file_inventory(library_path)
        libraries = read(library_path)
        self.liberty = libraries.path('tt')
        self.config = config(libraries=libraries)
        self.generated_assignment = next(line for line in self.config.splitlines(keepends=True)
                                         if line.startswith(ASSIGNMENT))

    def setup_with(self, *lines):
        assignments = ''.join(line + '\n' for line in lines)
        self.config_path.write_text(self.config.replace(self.generated_assignment, assignments, 1))
        return setup(self.pdk, self.liberty, None, database='placement.odb')

    def test_single_layer_sets_signal_and_clock_rc(self):
        for layer in ('metal2', 'metal4'):
            with self.subTest(layer=layer):
                script = self.setup_with(ASSIGNMENT + layer)
                self.assertEqual(
                    [line for line in script.splitlines() if line.startswith('set_wire_rc ')],
                    [f'set_wire_rc -signal -layer {layer}', f'set_wire_rc -clock -layer {layer}'],
                )

    def test_commented_assignment_and_blank_line_are_ignored(self):
        assignment = ASSIGNMENT + 'metal2'
        expected = self.setup_with(assignment)
        self.assertEqual(self.setup_with('  # ' + ASSIGNMENT + 'metal4', '', assignment), expected)

    def test_invalid_assignments_raise_field_error(self):
        metal2 = ASSIGNMENT + 'metal2'
        metal4 = ASSIGNMENT + 'metal4'
        empty = ASSIGNMENT.rstrip()
        for lines in ((metal2, metal4), (metal4, metal2), (metal2, metal2), (),
                      (metal2, empty), (empty, metal2), (empty,),
                      (ASSIGNMENT + 'metal2 metal4',), (ASSIGNMENT + 'metal2;',)):
            with self.subTest(lines=lines), self.assertRaisesRegex(ValueError, r'\bMIN_ROUTING_LAYER\b'):
                self.setup_with(*lines)
