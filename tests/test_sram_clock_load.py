# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build synthetic clock views and check the receiver load and timing units."""
from itertools import product
from pathlib import Path
import unittest
from unittest.mock import patch

from checks.liberty.sram_clock_grid import REPLAY_QUANTITIES, compare_replay, replay_controls, replay_points
from checks.liberty.sram_clock_load import EDGES, design_load_ff, read_clock_pins
from generators.digital.liberty import writer
from generators.digital.liberty.config import CORNERS, ROOT, contracts
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE

NAME = SRAM_CLOCK_PROTOTYPE


def clock_piece(corner, grid):
    spec = contracts(('BUF_X4',))['BUF_X4']
    values = dict.fromkeys(writer.expected_keys({NAME: spec}, grid.slews_ps, grid.loads_ff), .05)
    replay = []
    for i, (slew, load, interior) in enumerate(replay_points(grid)):
        for edge, kind in product(EDGES, REPLAY_QUANTITIES):
            row = dict(edge=edge, slew_ps=slew, load_ff=load, measurement=kind,
                       interpolated=interior, deck=f'replay-{i}-{edge}.cir', observed_ns=.05)
            replay.append(dict(row, **compare_replay(values, row, grid)))
    voltage, temperature, _ = CORNERS[corner]
    return dict(master=NAME, spec=spec, corner=corner, start='DC for both edges',
                voltage_v=voltage, temperature_c=temperature,
                slews_ps=grid.slews_ps, loads_ff=grid.loads_ff, replay=replay,
                replay_controls=replay_controls(values, replay, grid),
                values=[dict(zip(writer.FIELDS, key, strict=True), value=value)
                        for key, value in sorted(values.items())])


class SramClockLoad(unittest.TestCase):
    directory = ROOT/'sram/liberty'

    def test_paired_liberty_load_and_clock_limits(self):
        pins = read_clock_pins(self.directory)
        self.assertEqual(set(pins), {'tt', 'ss', 'ff'})
        self.assertAlmostEqual(design_load_ff(pins, 0), 22.01640532966317)
        self.assertAlmostEqual(design_load_ff(pins, 4), 26.01640532966317)
        for corner, pin in pins.items():
            with self.subTest(corner=corner):
                self.assertGreater(pin.fall_ff, 16)
                self.assertEqual(pin.capacitance_ff, max(pin.rise_ff, pin.fall_ff))
                self.assertEqual(pin.slew_limits_ps, (2, 160))
                self.assertLess(pin.high_ps + pin.low_ps, 1200)
                self.assertLess(pin.period_ps, 1200)
        for invalid in (-1, float('inf'), float('nan')):
            with self.assertRaisesRegex(ValueError, 'Wire capacitance'):
                design_load_ff(pins, invalid)

    def test_receiver_capacitance_and_units_mutations(self):
        original = Path.read_bytes

        for before, after, diagnostic in (
            (b'capacitive_load_unit (1, pf);', b'capacitive_load_unit (1, ff);', 'unexpected units'),
            (b'rise_capacitance : 0.02178893908755814;',
             b'rise_capacitance : 0.02078893908755814;', 'CLK rise: capacitance differs'),
        ):
            def read(path):
                raw = original(path)
                if path.name.endswith('27C__max.lib'):
                    self.assertIn(before, raw)
                    return raw.replace(before, after, 1)
                return raw

            with self.subTest(diagnostic=diagnostic), patch.object(Path, 'read_bytes', read):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    read_clock_pins(self.directory)
