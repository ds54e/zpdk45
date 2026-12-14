# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the passive section selection and tool runtime documentation."""

from pathlib import Path
import unittest
from unittest.mock import patch

from generators.klayout.release import Projection
from models.fit import limits


ROOT = Path(__file__).resolve().parents[1]
WARNING = 'Warning: redefinition of .subckt res_poly, ignored'


class PassiveSectionAndEnvDocsTests(unittest.TestCase):
    def test_passive_section_selection_matches_guide(self):
        guide = (ROOT / 'docs/guide/corners-and-monte-carlo.md').read_text()
        self.assertIn(WARNING, guide)
        self.assertIn("uses the first section's resistor definition", guide)
        self.assertIn('Use one passive section per run', ' '.join(guide.split()))

        with patch.object(limits, 'Projection', lambda directory: Projection(directory, selected=(5, 0))):
            published = limits.render()
        self.assertIn('Combining passive sections currently causes a parameter error', ' '.join(published.split()))

        for path in ('models/passive/README.md', 'docs/limits.md'):
            with self.subTest(path=path):
                if path == 'docs/limits.md':
                    selected = lambda directory: Projection(directory, selected=(5, 5))
                    with patch.object(limits, 'Projection', selected), patch.object(limits, 'v55_lines', return_value=[]):
                        text = limits.render()
                    text = text.split('## Library section selection\n', 1)[1].split('\n## ', 1)[0]
                else:
                    text = (ROOT / path).read_text()
                text = ' '.join(text.split())
                self.assertNotIn('Combining passive sections currently causes a parameter error', text)
                for phrase in (WARNING, '`zpdk45_mc.lib` or `zpdk45_corner.lib`',
                               'ngspice 44.2', "keep the first section's definition",
                               'exit with status 0', 'standalone passive run can give a parameter error',
                               'Check the log for redefinition warnings', 'one passive section per run'):
                    self.assertIn(phrase, text)

    def test_klayout_python_and_non_root_execution(self):
        text = ' '.join((ROOT / 'env/README.md').read_text().split())
        self.assertIn('KLayout compatible with its embedded Python 3.9 on AlmaLinux 9', text)
        self.assertIn('../tests/test_klayout_python.py', text)
        self.assertIn('`make pdk`, `make check`, `make check-fast` and `make check-full-tests` '
                      'as a non-root user', text)
        self.assertIn('root only for OS package installation via '
                      '`sudo ./env/install-tools.sh --system-packages`', text)

    def test_limits_render_without_tracker_numbers(self):
        rendered = limits.render()
        self.assertEqual(rendered.encode('utf-8'), (ROOT / 'docs/limits.md').read_bytes())
        self.assertNotRegex(rendered, r'(?i)\b(?:issue|ticket)\s*#?\s*\d+|/issues/\d+')
