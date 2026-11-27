# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the symbols guide against the core TT selector in a moved kit."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from generators.symbols.generate import generate


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'generators/symbols/README.md'
LIBRARY = 'libs.tech/ngspice/zpdk45_mc.lib'
GUIDE_PROBE = re.compile(
    r'^\*\*Missing model library\.\*\* [^`\n]*`(\w+)`.*?\n\n```sh\n(.+?)\n```$',
    re.M | re.S,
)
EVALUATE_SELECTOR = '''\
proc xschem {args} {
    switch -- $args {
        {get instances} {return 1}
        {getprop instance 0 cell::threshold_family} {return {}}
        {getprop instance 0 cell::zpdk45_selector} {return transistor}
        {getprop instance 0 cell::selector_library} {return zpdk45_mc.lib}
        default {error "unexpected Xschem call: $args"}
    }
}
puts [subst [lindex $argv 0]]
'''


class SelectorLibraryGuideTests(unittest.TestCase):
    def read_probe(self, page):
        match = GUIDE_PROBE.search(page)
        self.assertIsNotNone(match, 'Missing library guidance or shell probe')
        marker, probe = match.groups()
        self.assertIn(f'"$PDK_ROOT/$PDK/{LIBRARY}"', probe,
                      'The shell probe must double-quote the library path')
        return marker, probe

    def assert_whitespace_guidance(self, page):
        self.assertRegex(page, r'\binstallation\s+path\s+without\s+whitespace\b',
                         'Installation path guidance must rule out whitespace')

    def assert_passive_library_guidance(self, page):
        match = re.search(r'^If the command returns `0`.*?(?=\n\n|\Z)', page, re.M | re.S)
        self.assertIsNotNone(match, 'Missing guidance for other selector libraries')
        guidance = ' '.join(match[0].split())
        self.assertIn('`zpdk45_passive.lib` for the resistor, MOM capacitor and diodes', guidance)
        self.assertIn('`zpdk45_varactor.lib` for the varactor', guidance,
                      'Varactor guidance must name its own library')

    def assert_missing_diagnostic(self, page, line):
        marker, _ = self.read_probe(page)
        self.assertEqual(line, f'Xzpdk45_selector_error 0 {marker}\n',
                         'Documented missing-library marker does not match selector output')

    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = work / 'checkout'
        self.checkout.mkdir()
        self.kit = work / 'installed' / 'renamed-kit'
        self.env = {**os.environ, 'PDK_ROOT': str(self.kit.parent), 'PDK': self.kit.name}
        self.library = self.kit / LIBRARY
        symbols = generate(self.kit)
        selector = (symbols / 'model_selector_zpdk45_mc_tt.sym').read_text(encoding='utf-8')
        expression = re.search(r'^format="tcleval\((.+)\)"$', selector, re.M)
        self.assertIsNotNone(expression, 'Missing Tcl expression in the core TT selector')
        script = work / 'evaluate-selector.tcl'
        script.write_text(EVALUATE_SELECTOR, encoding='utf-8')
        self.selector_command = ['tclsh', str(script), expression[1]]

    def run_command(self, command):
        return subprocess.run(command, cwd=self.checkout, env=self.env, text=True,
                              capture_output=True, timeout=10)

    def assert_probe_status(self, probe, status):
        result = self.run_command(['sh', '-c', probe])
        self.assertEqual(result.returncode, status, result.stderr)

    def selector_line(self):
        result = self.run_command(self.selector_command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        return result.stdout

    def test_probe_and_diagnostic_follow_the_selected_kit(self):
        page = GUIDE.read_text(encoding='utf-8')
        marker, probe = self.read_probe(page)
        with self.subTest('missing library'):
            self.assert_probe_status(probe, 1)
            missing_line = self.selector_line()
            self.assert_missing_diagnostic(page, missing_line)
            changed = page.replace(f'`{marker}`', '`zpdk45_other_library_error`', 1)
            with self.assertRaisesRegex(AssertionError, 'Documented missing-library marker'):
                self.assert_missing_diagnostic(changed, missing_line)

        with self.subTest('default kit decoy'):
            decoy = self.checkout / 'build/pdk' / LIBRARY
            decoy.parent.mkdir(parents=True)
            decoy.touch()
            self.assert_probe_status(probe, 1)
            self.assert_missing_diagnostic(page, self.selector_line())

        with self.subTest('restored selected kit'):
            self.library.parent.mkdir(parents=True)
            self.library.touch()
            self.assert_probe_status(probe, 0)
            self.assertEqual(self.selector_line(), f'.lib {self.library} tt\n')

        with self.subTest('tab in selected kit name'):
            tabbed_kit = self.kit.with_name('renamed\tkit')
            self.kit.rename(tabbed_kit)
            self.env['PDK'] = tabbed_kit.name
            self.assert_probe_status(probe, 0)
            self.assertEqual(self.selector_line(),
                             'Xzpdk45_selector_error 0 zpdk45_invalid_installation_path\n')
            self.assert_whitespace_guidance(page)
            changed = page.replace('without whitespace', 'without spaces', 1)
            with self.assertRaisesRegex(AssertionError, 'Installation path guidance'):
                self.assert_whitespace_guidance(changed)

    def test_missing_library_guidance_distinguishes_passive_libraries(self):
        page = GUIDE.read_text(encoding='utf-8')
        self.assert_passive_library_guidance(page)
        changed = page.replace('`zpdk45_varactor.lib` for the varactor',
                               '`zpdk45_passive.lib` for the varactor', 1)
        with self.assertRaisesRegex(AssertionError, 'Varactor guidance must name its own library'):
            self.assert_passive_library_guidance(changed)
