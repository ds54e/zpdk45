# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the first exercise's published command, warning and output names."""
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

from checks.guide.pages import blocks, one
from examples.first_exercise import install


PAGE = Path(__file__).resolve().parents[1] / 'docs/guide/first-exercise.md'
# stderr from the published command with the pinned ngspice 44.2 and a moved kit.
CAPTURED_WARNING = "Warning: can't find the initialization file spinit."


class FirstExerciseWarning(TestCase):
    def setUp(self):
        self.page = PAGE.read_text(encoding='utf-8')

    def assert_warning_matches(self, page):
        quoted = one(r'^```text\n([^\n]+)\n```$', page)
        self.assertEqual(quoted, CAPTURED_WARNING, 'ngspice startup warning')

    def assert_outputs_match(self, page):
        with TemporaryDirectory() as kit:
            install(kit)
            deck, = Path(kit).rglob('*.cir')
            deck_text = deck.read_text(encoding='utf-8')
        outputs = re.findall(r'^(?:wrdata|hardcopy) (\S+)', deck_text, re.MULTILINE)
        documented = re.findall(r'`build/first-exercise/([^`\n]+)`', page)
        self.assertCountEqual(documented, outputs, 'first exercise output filenames')

    def test_published_warning_and_outputs_match(self):
        self.assert_warning_matches(self.page)
        self.assert_outputs_match(self.page)

    def test_published_block_returns_ngspice_status_and_preserves_directory(self):
        block = dict(blocks(self.page, PAGE.name))['id-vg']
        setup = r'''
set +e
checkout=$PWD
PDK_ROOT="$checkout/installed kits"
PDK=renamed-kit
deck="$PDK_ROOT/$PDK/examples/first-exercise/id-vg.cir"
simulator_status=$1
ngspice() {
    if [[ "$#" != 3 || "$1" != -n || "$2" != -b || "$3" != "$deck" ||
          "$PWD" != "$checkout/build/first-exercise" ]]; then
        printf 'Unexpected ngspice call in %s: %s\n' "$PWD" "$*" >&2
        return 99
    fi
    printf 'ngspice stub ran\n'
    return "$simulator_status"
}
'''
        after = r'''status=$?
printf '%s\n' "$PWD"
exit "$status"
'''
        for status in (0, 17):
            with self.subTest(status=status), TemporaryDirectory() as temporary:
                checkout = Path(temporary).resolve()
                result = subprocess.run(
                    ['bash', '--noprofile', '--norc', '-c', setup + block + after,
                     'first-exercise', str(status)],
                    cwd=checkout, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.stdout.splitlines(), ['ngspice stub ran', str(checkout)],
                                 result.stderr)
                self.assertEqual(result.returncode, status, result.stderr)

    def test_changed_warning_filename_is_rejected(self):
        changed = self.page.replace(CAPTURED_WARNING,
                                    CAPTURED_WARNING.replace('spinit', 'spiceinit'))
        with self.assertRaisesRegex(AssertionError, 'ngspice startup warning'):
            self.assert_warning_matches(changed)

    def test_changed_data_filename_is_rejected(self):
        changed = self.page.replace('build/first-exercise/id-vg.dat',
                                    'build/first-exercise/id-vg.csv')
        with self.assertRaisesRegex(AssertionError, 'first exercise output filenames'):
            self.assert_outputs_match(changed)
