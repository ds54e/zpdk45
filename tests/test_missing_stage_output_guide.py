# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the guide's diagnosis of a missing synthesis output."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from generators.digital.flow.run import Runner, StageFailure

GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/own-digital-design.md'
NETLIST = 'synth.v'


class MissingStageOutputGuideTests(unittest.TestCase):
    def test_synthesis_succeeds_when_the_netlist_is_written(self):
        netlist = 'module top; endmodule\n'
        script = f'from pathlib import Path; Path({NETLIST!r}).write_text({netlist!r})'
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            runner = Runner(out, [], 1)
            runner.stage('synthesis', [sys.executable, '-c', script], outputs=[NETLIST])
            self.assertEqual((out / NETLIST).read_text(encoding='utf-8'), netlist)

    def assert_missing_output_guidance(self, section, stage, log_name):
        prose = ' '.join(section.split())
        self.assertIn(
            'In `flow.json`, `exit_status` records the tool\'s exit code. '
            'A missing required output stops the flow even when '
            f'`exit_status` is `{stage["exit_status"]}`.',
            prose,
        )
        self.assertIn(f'Read `{log_name}` before retrying in a fresh output directory.', prose)
        self.assertIn(
            f'If {stage["name"]} fails to write the mapped netlist, `error` reads `{stage["error"]}`.',
            prose,
            'Guide diagnostic must match the synthesis error',
        )

    def test_guide_explains_the_saved_synthesis_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            runner = Runner(out, [], 1)
            with self.assertRaises(StageFailure):
                runner.stage('synthesis', [sys.executable, '-c', 'pass'], outputs=[NETLIST])

            receipt = json.loads((out / 'flow.json').read_text(encoding='utf-8'))
            self.assertEqual(receipt['schema_version'], 1)
            stage = receipt['stages'][-1]
            self.assertEqual(stage['name'], 'synthesis')
            self.assertEqual(stage['exit_status'], 0)
            self.assertEqual(stage['outputs'], {})
            self.assertEqual(stage['error'], f'Missing stage outputs: {NETLIST}')
            log_name = f'{stage["name"]}.log'
            log = (out / log_name).read_text(encoding='utf-8')
            self.assertIn(stage['error'], log.splitlines())

        guide = GUIDE.read_text(encoding='utf-8')
        _, heading, following = guide.partition('\n## When the flow stops\n')
        self.assertTrue(heading, 'Missing When the flow stops section')
        section = following.split('\n## ', 1)[0]
        self.assert_missing_output_guidance(section, stage, log_name)

        diagnostic = stage['error']
        wrong_diagnostic = diagnostic.replace(NETLIST, 'synth.json')
        changed = section.replace(f'`{diagnostic}`', f'`{wrong_diagnostic}`', 1)
        with self.assertRaisesRegex(AssertionError, 'Guide diagnostic must match the synthesis error'):
            self.assert_missing_output_guidance(changed, stage, log_name)
