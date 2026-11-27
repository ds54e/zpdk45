# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check guide links and directions for readers using a moved kit."""
from pathlib import Path
import re
import unittest

GUIDE = Path(__file__).resolve().parents[1]/'docs/guide'
MODELS_PATH = 'SPICE libraries are in `$PDK_ROOT/$PDK/libs.tech/ngspice/`.'
RECORD_LINK = '[Measurement record](../../sram/liberty/record.json)'
RECORD_PATH = '`libs.ref/zpdk45_sram/liberty/record.json`'
EXIT_CODE_GUIDANCE = ('OpenSTA and OpenROAD exit with code 0 even when a report shows a violation. '
                      'Read the `VIOLATED` and slack lines to see which limits were missed.')


class GuideKitPathsTests(unittest.TestCase):
    def test_corners_exercise_is_in_the_index_and_linked_pages_exist(self):
        guide = (GUIDE/'README.md').read_text(encoding='utf-8')
        index = next(block for block in guide.split('\n\n') if block.startswith('- [Install ZPDK45]'))
        exercise = 'corners-and-monte-carlo.md'
        title = next(line[2:] for line in (GUIDE/exercise).read_text(encoding='utf-8').splitlines()
                     if line.startswith('# '))
        entry = f'- [{title}]({exercise})'
        self.assertIn(entry, index.splitlines())
        for link in re.findall(r'\]\(([^)\n]+)\)', index):
            with self.subTest(link=link):
                self.assertTrue((GUIDE/link.partition('#')[0]).is_file())

        with self.assertRaises(AssertionError):
            self.assertIn(entry, index.replace(entry + '\n', '', 1).splitlines())

    def assert_model_paths(self, intro):
        self.assertIn('The kit is built in `build/pdk` by default.', intro)
        self.assertIn(MODELS_PATH, intro, 'Missing the installed SPICE library path')
        self.assertIn('The selector symbols are in `$PDK_ROOT/$PDK/libs.tech/xschem/zpdk45/`.', intro)

    def test_model_paths_describe_the_default_and_moved_kit(self):
        models = (GUIDE/'reference/models.md').read_text(encoding='utf-8')
        intro = ' '.join(models.split('\n|', 1)[0].split())
        self.assert_model_paths(intro)
        old_sentence = 'SPICE libraries are in `build/pdk/libs.tech/ngspice/`.'
        with self.assertRaisesRegex(AssertionError, 'Missing the installed SPICE library path'):
            self.assert_model_paths(intro.replace(MODELS_PATH, old_sentence, 1))

    def assert_record_path(self, digital):
        paragraph = next((block for block in digital.split('\n\n') if RECORD_LINK in block), '')
        self.assertIn(RECORD_LINK, paragraph)
        self.assertIn(f'In the kit, the measurement record is at {RECORD_PATH}.',
                      ' '.join(paragraph.split()), 'Missing the installed measurement record path')

    def test_sram_measurement_record_path_is_next_to_the_checkout_link(self):
        digital = (GUIDE/'digital-flow.md').read_text(encoding='utf-8')
        self.assert_record_path(digital)
        with self.assertRaisesRegex(AssertionError, 'Missing the installed measurement record path'):
            self.assert_record_path(digital.replace(RECORD_PATH, '', 1))

    def assert_limit_report_guidance(self, digital):
        sections = re.split(r'^#{1,6} ', digital, flags=re.MULTILINE)
        sram = next((section for section in sections
                     if section.startswith('Use an explicit SRAM instance\n')), '')
        self.assertTrue(sram, 'Missing the SRAM section')
        lead_in = re.search(r'^In the read path report,', sram, flags=re.MULTILINE)
        self.assertIsNotNone(lead_in, 'Missing the SRAM limit-report lead-in')
        paragraphs = [' '.join(block.split()) for block in sram[lead_in.start():].split('\n\n')]
        self.assertIn(EXIT_CODE_GUIDANCE, paragraphs,
                      'Missing exit-code guidance in the SRAM limit reports')

    def test_sram_limit_reports_explain_the_exit_code_and_what_to_read(self):
        digital = (GUIDE/'digital-flow.md').read_text(encoding='utf-8')
        self.assert_limit_report_guidance(digital)

        guidance = next(block for block in digital.split('\n\n')
                        if ' '.join(block.split()) == EXIT_CODE_GUIDANCE)
        scan_heading = '## Use the scan flip-flop\n\n'
        destination = scan_heading + guidance + '\n\n'
        moved = digital.replace(guidance + '\n\n', '', 1).replace(scan_heading, destination, 1)
        self.assertIn(destination, moved)
        with self.assertRaisesRegex(AssertionError, 'Missing exit-code guidance in the SRAM limit reports'):
            self.assert_limit_report_guidance(moved)
