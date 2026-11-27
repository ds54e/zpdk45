# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check time markers while sampling both clock levels in a Yosys VCD."""
from pathlib import Path
import tempfile
import unittest

from checks.digital.simulation import clock_samples, rising_samples


TOGGLE_VCD = """$scope module toggle $end
$var reg 1 n2 q $end
$var wire 1 n1 clk $end
$upscope $end
$enddefinitions $end
#0
bx n1
b0 n2
#5
b0 n1
#10
b1 n1
b1 n2
#15
b0 n1
#20
b1 n1
b0 n2
#25
b0 n1
#30
b1 n1
b1 n2
#35
b0 n1
#40
b1 n1
b0 n2
"""


class VcdTimeOrderTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'toggle.vcd'

    def assert_toggle_samples(self, vcd):
        self.path.write_text(vcd, encoding='ascii')
        self.assertEqual(rising_samples(self.path, 'clk', ('q',)),
                         [('1',), ('0',), ('1',), ('0',)])
        self.assertEqual(clock_samples(self.path, 'clk', ('q',), level='0'),
                         [('0',), ('1',), ('0',), ('1',)])

    def assert_refused(self, marker, diagnostic):
        self.path.write_text(TOGGLE_VCD.replace('\n#15\n', f'\n{marker}\n'), encoding='ascii')
        with self.assertRaisesRegex(AssertionError, diagnostic):
            rising_samples(self.path, 'clk', ('q',))
        with self.assertRaisesRegex(AssertionError, diagnostic):
            clock_samples(self.path, 'clk', ('q',), level='0')

    def test_samples_both_levels_including_final_tick_at_eof(self):
        self.assert_toggle_samples(TOGGLE_VCD)

    def test_equal_ticks_preserve_samples(self):
        self.assert_toggle_samples(TOGGLE_VCD.replace('\n#40\n', '\n#35\n'))

    def test_refuses_decreasing_time(self):
        self.assert_refused('#1', r'VCD time decreased from tick 10 to tick 1$')

    def test_refuses_malformed_time(self):
        for marker in ('#oops', '#', '#-15', '#+15', '#1_5'):
            with self.subTest(marker=marker):
                self.assert_refused(marker, 'Malformed VCD time marker')
