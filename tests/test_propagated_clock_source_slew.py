# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the example clock constraints and the propagated slew in OpenSTA."""
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.common import ROOT, command
from checks.digital.sram_ctrl.routed_spef import sta_version
from checks.digital.tools.check import clean
from generators.klayout.manifest import executable

EXAMPLES = ROOT / 'examples/digital'
LIBERTY = ROOT / 'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
IDEAL_SLEW = 'set_clock_transition 0.04 [get_clocks clk]'
PORT_SLEW = 'set_input_transition 0.04 [get_ports clk]'
CLOCK_TREE = """module clock_tree(input clk, output q);
  wire ck;
  CLKBUF_X2 root(.A(clk), .Y(ck));
  DFF_X1 ff(.CLK(ck), .D(q), .Q(q));
endmodule
"""
STA_SCRIPT = """read_liberty cells.lib
read_verilog clock_tree.v
link_design clock_tree
read_sdc {sdc}
set_propagated_clock [all_clocks]
report_checks -to [get_ports q] -format full_clock_expanded -fields {{slew input_pin}} -digits 6
"""
ROOT_ROWS = re.compile(
    r'^[ \t]*(\d+\.\d+)[ \t]+(\d+\.\d+)[ \t]+\d+\.\d+[ \t]+\^ root/([AY]) \(CLKBUF_X2\)$', re.M
)


class PropagatedClockSourceSlewTests(unittest.TestCase):
    def test_examples_constrain_ideal_and_propagated_slew(self):
        examples = ('counter4', 'divider', 'fracn', 'ramp_ctrl', 'sram_ctrl')
        files = [EXAMPLES / name / (name + '.sdc') for name in examples]
        logic = EXAMPLES / 'sram_ctrl/sram_ctrl_logic.sdc'
        if logic.is_file():
            files.append(logic)
        for sdc in files:
            with self.subTest(sdc=sdc.relative_to(EXAMPLES)):
                lines = [line.strip() for line in sdc.read_text().splitlines()]
                self.assertEqual(lines.count(IDEAL_SLEW), 1)
                self.assertEqual(lines.count(PORT_SLEW), 1)

    def measure_root(self, sta, work, sdc):
        script = work / sdc.with_suffix('.tcl').name
        script.write_text(STA_SCRIPT.format(sdc=sdc.name))
        result = command([sta, '-threads', '1', '-exit', script.name], script.with_suffix('.log'),
                         cwd=work, stdin=subprocess.DEVNULL, timeout=30)
        self.assertTrue(clean(result, allow_readline=True), result.stdout + result.stderr)
        rows = ROOT_ROWS.findall(result.stdout)
        self.assertEqual([row[2] for row in rows], ['A', 'Y'], result.stdout)
        (input_slew, _, _), (_, root_delay, _) = rows
        return input_slew, float(root_delay)

    def test_opensta_propagates_clock_port_slew_through_root_buffer(self):
        sta = executable('sta')
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast' and not os.access(sta, os.X_OK):
            self.skipTest('The fast suite can run without OpenSTA')
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='clock-source-slew-', dir=build) as folder:
            work = Path(folder)
            version = sta_version(sta, work)
            (work / 'cells.lib').symlink_to(LIBERTY)
            (work / 'clock_tree.v').write_text(CLOCK_TREE)
            sdc = work / 'counter4.sdc'
            sdc.symlink_to(EXAMPLES / 'counter4/counter4.sdc')
            slew, delay = self.measure_root(sta, work, sdc)
            self.assertEqual(slew, '0.040000')
            self.assertAlmostEqual(delay, 0.0187, delta=0.0001)

            control = work / 'ideal-only.sdc'
            control.write_text(sdc.read_text().replace(PORT_SLEW + '\n', '', 1))
            zero_slew, zero_delay = self.measure_root(sta, work, control)
            self.assertEqual(zero_slew, '0.000000')
            self.assertAlmostEqual(zero_delay, 0.0107, delta=0.0001)

        print(f'OpenSTA {version} measured root/A slew {slew} ns and root/Y delay {delay:.6f} ns. '
              f'The ideal-only control measured {zero_slew} ns and {zero_delay:.6f} ns.', flush=True)
