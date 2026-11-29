# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay native delay and constraint reports through both routed readers."""

from pathlib import Path
import unittest
from unittest.mock import patch

from checks.digital.paths import compare, hold
from checks.digital.paths.physical import Liberty
from checks.digital.paths.timing import Point, TimingPath


LIBERTY = '''library (tiny) {
  time_unit : "1ns";
  capacitive_load_unit (1,pf);
  input_threshold_pct_rise : 50;
  input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50;
  output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20;
  slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_rise : 80;
  slew_upper_threshold_pct_fall : 80;
  cell (NAND2_X1) {
    pin (Y) {
      timing () {
        related_pin : "A";
        timing_type : combinational;
        cell_fall (delay) {
          index_1 ("0.01,0.16"); index_2 ("0.001,0.004");
          values ("0.095,0.095", "0.095,0.095");
        }
        fall_transition (delay) {
          index_1 ("0.01,0.16"); index_2 ("0.001,0.004");
          values ("0.04,0.04", "0.04,0.04");
        }
      }
    }
  }
  cell (DFF_X1) {
    pin (D) {
      timing () {
        related_pin : "CLK";
        timing_type : KIND;
        fall_constraint (constraint) {
          index_1 ("0.01,0.16"); index_2 ("0.01,0.16");
          values ("CHECK,CHECK", "CHECK,CHECK");
        }
      }
    }
  }
}
'''

DELAY = '''
Library: tiny
Cell: NAND2_X1
A ^ -> Y v
------- input_net_transition = 0.040
|       total_output_net_capacitance = 0.002
Delay = 0.095
Slew = 0.040
'''

CONSTRAINT = '''
Library: tiny
Cell: DFF_X1
CLK ^ -> D v
------- constrained_pin_transition = 0.040
|       related_pin_transition = 0.010
Check = CHECK
'''

MODES = ((compare, 'PATH_ARC_', 'setup', '0.025', 25.),
         (hold, 'HOLD_ARC_', 'hold', '-0.025', -25.))


def report_log(prefix, check, first=0, last=1):
    log = (f'OpenROAD preamble mentions {prefix}7\n'
           f'{prefix}{first}\n{DELAY}{prefix}8 is not a delimiter\n')
    if last is not None:
        log += f'{prefix}{last}\n' + CONSTRAINT.replace('CHECK', check)
    return log


def lookup(kind, check, log):
    data = (Point('g/A', 'NAND2_X1', True, 0., 0., 40., None),
            Point('g/Y', 'NAND2_X1', False, 95., 95., 40., 2.),
            Point('c/D', 'DFF_X1', False, 95., 0., 40., None))
    clock = Point('c/CLK', 'DFF_X1', True, 0., 0., 10., None)
    path = TimingPath('clk', (), data, (clock,), 0., 0., 25., 0., 0.,
                      mode='min' if kind == 'hold' else 'max', hold_ps=-25.)
    lib = Liberty(LIBERTY.replace('KIND', kind+'_rising').replace('CHECK', check))
    with patch.object(compare, 'openroad', return_value=log):
        if kind == 'hold':
            return hold.lookup_min(None, Path('unused'), '', 'tiny', path, lib)
        return compare.lookup_arcs(None, Path('unused'), '', path, lib)


class ArcReportOrderTests(unittest.TestCase):
    def test_intact_reports(self):
        for _, prefix, kind, check, constraint in MODES:
            with self.subTest(kind=kind):
                result = lookup(kind, check, report_log(prefix, check))
                self.assertEqual({key: row.value_ps for key, row in result.items()},
                                 {('g/A', 'g/Y'): 95., ('c/CLK', 'c/D'): constraint})

    def test_damaged_markers_are_rejected_before_reading_bodies(self):
        for reader, prefix, kind, check, _ in MODES:
            intact = report_log(prefix, check)
            cases = (
                ('duplicate', report_log(prefix, check, last=0),
                 f'Expected arc report marker {prefix}1, found {prefix}0'),
                ('swapped', report_log(prefix, check, first=1, last=0),
                 f'Expected arc report marker {prefix}0, found {prefix}1'),
                ('missing', report_log(prefix, check, last=None),
                 f'Missing arc report marker {prefix}1'),
                ('leading zero', report_log(prefix, check, last='01'),
                 f'Expected arc report marker {prefix}1, found {prefix}01'),
                ('extra', intact + f'{prefix}2\n' + DELAY,
                 f'Unexpected arc report marker {prefix}2 after 2 requested reports'),
            )
            for damage, log, diagnostic in cases:
                with self.subTest(kind=kind, damage=damage):
                    with patch.object(reader, 'read_lookup', wraps=reader.read_lookup) as numeric:
                        with self.assertRaisesRegex(ValueError, f'^{diagnostic}$'):
                            lookup(kind, check, log)
                    numeric.assert_not_called()
