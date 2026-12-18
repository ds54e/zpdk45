# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Power axes must survive the Liberty reader's binary32 conversions."""
from fractions import Fraction
import re
import unittest

from generators.digital.liberty.config import Grid
from tests.test_clkbuf_handoff import PowerFixture
from tools import clkbuf_handoff as handoff


DELAY = 'lu_table_template (sram_clock_driver_delay)'
TIMING_EDGES = tuple(f'{edge} (sram_clock_driver_delay)'
                     for edge in ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition'))
INPUT = 'power_lut_template (power_input)'
OUTPUT = 'power_lut_template (power_output)'
RISE = 'rise_power (power_output)'
FALL = 'fall_power (power_output)'


def replace_pair(text, group, index, pair):
    """Edit two adjacent samples in one named group without reformatting the decimals."""
    head, body = text.split(group + ' {')
    block, rest = body.split('}', 1)
    match = re.search(rf'index_{index} \("([^"]+)"\);', block)
    values = match[1].split(', ')
    start = 0 if index == 1 else 2
    values[start:start+2] = pair
    block = block[:match.start(1)] + ', '.join(values) + block[match.end(1):]
    return head + group + ' {' + block + '}' + rest


class ClockPowerAxisTests(PowerFixture, unittest.TestCase):
    def bind_pair(self, index, pair, *, alternate=None, group=None):
        axes = [list(self.grid.slews_ps), list(self.grid.loads_ff)]
        start = 0 if index == 1 else 2
        axes[index-1][start:start+2] = [float(token)*1000 for token in pair]
        grid = Grid(*map(tuple, axes))

        def timing(text):
            text = replace_pair(text, DELAY, index, alternate if group == DELAY else pair)
            if group in TIMING_EDGES:
                marker = group + ' {'
                axis = re.search(rf'index_{index} \("[^"]+"\);', text.split(DELAY)[1])[0]
                text = text.replace(marker, marker + '\n          ' + axis)
                text = replace_pair(text, group, index, alternate)
            return text

        parents = {name: timing(text) for name, text in self.parents.items()}
        views = {}
        for name, text in self.views.items():
            text = timing(text)
            for target in (OUTPUT, RISE, FALL) + ((INPUT,) if index == 1 else ()):
                text = replace_pair(text, target, index, alternate if group == target else pair)
            views[name] = text
        self.bind(parents=parents, views=views, grid=grid)

    def test_equal_record_coordinates_cannot_hide_different_native_axes(self):
        below, above = '0.0020000002114102244', '0.00200000021141022444'
        for index in (1, 2):
            first = '0.0020000000949949026'
            self.bind_pair(index, (first, above), alternate=(first, below), group=DELAY)
            self.check_both('binary32 raw')
            # Both vectors are ordered. Only the native coordinates distinguish them.
            groups = (DELAY, *TIMING_EDGES, OUTPUT, RISE, FALL) + ((INPUT,) if index == 1 else ())
            for group in groups:
                with self.subTest(index=index, group=group):
                    self.bind_pair(index, ('0.001', above), alternate=('0.001', below), group=group)
                    self.check_both('grid')

    def test_midpoint_raw_collisions_and_adjacent_ordered_controls(self):
        # These spellings straddle the midpoint but map to the same binary64.
        first = '0.0020000000949949026'
        below, above = '0.0020000002114102244', '0.00200000021141022444'
        self.assertEqual(float(below), float(above))
        for index in (1, 2):
            for second in ('0.0020000001', below, above):
                with self.subTest(index=index, second=second):
                    self.bind_pair(index, (first, second))
                    self.check_both(None if second == above else 'binary32 raw')

    def test_seconds_and_farads_collapse_under_each_scale(self):
        # Per axis, the first pair collides only with the decimal scale.
        # The second needs the rounded scale. The third also needs direct
        # decimal-to-binary32 rounding of the second operand near a midpoint.
        cases = {
            1: [('0.0038000009953975677', '0.0038000012282282114'),
                ('0.0038000058848410845', '0.003800006117671728'),
                ('0.003800008911639452', '0.003800009260885417460395263671875'),
                ('0.0038000328931957483', '0.003800033126026392')],
            2: [('0.0038000119384378195', '0.003800012171268463'),
                ('0.0038000070489943027', '0.0038000072818249464'),
                ('0.0038000070489943027', '0.003800007398240268229438232421875'),
                ('0.00380000495351851', '0.0038000051863491535')],
        }
        for index, pairs in cases.items():
            for pair in pairs:
                with self.subTest(index=index, pair=pair):
                    self.bind_pair(index, pair)
                    self.check_both(None if pair == pairs[-1] else 'binary32 SI')

    def test_template_and_local_indices_are_checked_independently(self):
        for index, groups in ((1, (INPUT, OUTPUT, RISE, FALL)), (2, (OUTPUT, RISE, FALL))):
            for group in groups:
                with self.subTest(index=index, group=group):
                    views = dict(self.views)
                    for name in self.pair:
                        views[name] = replace_pair(views[name], group, index,
                                                   ('0.0020000000949949026', '0.0020000002114102244'))
                    self.bind(views=views)
                    self.check_both('binary32 raw')

    def test_nonzero_underflow_overflow_and_nonfinite_coordinates(self):
        for token, error in (('1e-46', 'underflows'), ('1e-37', 'underflows'),
                             ('3.5e38', 'overflows'), ('1e-999999', 'binary32 range'),
                             ('NaN', 'power number'), ('Inf', 'power number')):
            with self.subTest(token=token):
                views = dict(self.views)
                for name in self.pair:
                    views[name] = replace_pair(views[name], FALL, 1, (token, '0.005'))
                self.bind(views=views)
                self.check_both(error)

    def test_binary32_ties_to_even_and_subnormal_boundary(self):
        step = Fraction(1, 2**23)
        self.assertEqual(handoff._binary32(1 + step/2), 1)
        self.assertEqual(handoff._binary32(1 + 3*step/2), 1 + 2*step)
        subnormal = Fraction(1, 2**149)
        self.assertEqual(handoff._binary32(subnormal), subnormal)
        with self.assertRaisesRegex(ValueError, 'underflows'):
            handoff._binary32(subnormal/2)
