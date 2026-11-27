# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the divider's waveform recipe and live setting example."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

from checks.digital.mapped import CYCLES, DIVIDER_BENCH
from checks.guide.pages import SHELL, one


README = Path(__file__).resolve().parents[1]/'examples/digital/divider/README.md'
DUT = 'examples/digital/divider/divider.v'
BENCH = 'build/divider-waveform/bench.v'
WAVEFORM = 'build/divider-waveform/divider.vcd'
LIVE_INPUTS = r'the count is (\d+) when you lower\s+`n` from 12 to (\d+)'
FIRST_INTERVAL = r'first toggle takes (\d+) rising\s+edges'
LATER_INTERVAL = r'Later toggles take\s+(\d+) rising\s+edges'


def simulation_block(readme):
    section = one(r'^## Simulate the divider\n([\s\S]*?)(?=^## |\Z)', readme)
    return one(SHELL, section)


class DividerWaveformTests(unittest.TestCase):
    def setUp(self):
        self.script = simulation_block(README.read_text(encoding='utf-8'))
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        yosys = self.work/'yosys'
        yosys.write_text('#!/bin/sh\nprintf \'%s\\0\' "$@"\n', encoding='utf-8')
        yosys.chmod(0o755)

    def check_recipe(self, script):
        result = subprocess.run(
            ['sh', '-c', script], cwd=self.work,
            env={'PATH': os.pathsep.join((str(self.work), os.defpath))},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        *args, trailing = result.stdout.split('\0')
        self.assertEqual(trailing, '', 'Unexpected output from the shell block')
        self.assertEqual(len(args), 2, 'Expected one Yosys script')
        self.assertEqual(args[0], '-p')
        commands = [shlex.split(command) for command in args[1].split(';')]
        self.assertEqual(len(commands), 3, 'Expected read, prep and sim commands')
        read, prep, sim = commands
        self.assertEqual(read, ['read_verilog', DUT, BENCH], 'Yosys DUT and bench sources')
        self.assertEqual((self.work/BENCH).read_text(encoding='utf-8'), DIVIDER_BENCH,
                         'Yosys testbench stimulus')
        self.assertEqual(prep, ['prep', '-top', 'bench', '-flatten'], 'Yosys testbench top')
        self.assertEqual(sim[:3], ['sim', '-clock', 'clk'], 'Yosys simulation clock')
        self.assertEqual(sim[3:5], ['-n', str(CYCLES)], 'Yosys simulation cycle count')
        self.assertEqual(sim[5:], ['-vcd', WAVEFORM], 'Yosys waveform destination')

    def test_simulation_recipe(self):
        self.check_recipe(self.script)

    def test_rejects_wrong_clock(self):
        self.assertEqual(self.script.count('-clock clk'), 1)
        wrong_clock = self.script.replace('-clock clk', '-clock clk_out', 1)
        with self.assertRaisesRegex(AssertionError, 'Yosys simulation clock'):
            self.check_recipe(wrong_clock)


class DividerLiveModulusTests(unittest.TestCase):
    def setUp(self):
        self.readme = README.read_text(encoding='utf-8')

    def check_intervals(self, readme):
        count, setting = map(int, one(LIVE_INPUTS, readme))
        first_interval = int(one(FIRST_INTERVAL, readme))
        later_interval = int(one(LATER_INTERVAL, readme))

        counter_states = 1 << 4
        self.assertIn(count, range(counter_states), 'Starting count')
        self.assertIn(setting, range(counter_states), 'New setting')
        toggles = []
        for edge in range(1, 2 * counter_states + 1):
            if count == setting:
                toggles.append(edge)
                count = 0
            else:
                count = (count + 1) % counter_states

        first_toggle, second_toggle, *_ = toggles
        self.assertEqual(first_interval, first_toggle, 'First toggle interval')
        self.assertEqual(later_interval, second_toggle - first_toggle, 'Later toggle interval')

    def test_documented_live_toggle_intervals(self):
        self.check_intervals(self.readme)

    def test_rejects_steady_interval_for_first_toggle(self):
        altered, replacements = re.subn(
            FIRST_INTERVAL, 'first toggle takes 3 rising edges', self.readme,
        )
        self.assertEqual(replacements, 1, 'Expected one first toggle interval to alter')
        with self.assertRaisesRegex(AssertionError, 'First toggle interval'):
            self.check_intervals(altered)
