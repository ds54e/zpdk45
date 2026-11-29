# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Require one fractional-N VCD sample for each stimulus cycle."""
from pathlib import Path
import tempfile
import unittest

from checks.digital.fracn import functional


VCD_HEADER = """$scope module bench $end
$var wire 1 c clk $end
$var reg 32 i cycle [31:0] $end
$var wire 1 s serial_out $end
$var wire 1 t tick $end
$var wire 19 m modulus_used [18:0] $end
$upscope $end
$enddefinitions $end
"""
RESET_OUTPUTS = ('0', '0', '1000')
RESET_SAMPLES = tuple((cycle, *RESET_OUTPUTS) for cycle in range(4))


class FracnCycleInventoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'fracn.vcd'
        self.wave = functional.Stimulus()
        self.wave.pins = self.wave.pins[:4]  # Keep four of the initial reset cycles.

    def write_trace(self, observations):
        events = [VCD_HEADER]
        for sample, (cycle, serial, tick, modulus) in enumerate(observations):
            events.append(f'#{2 * sample}\n0c\n#{2 * sample + 1}\n1c\n'
                          f'b{cycle:b} i\n{serial}s\n{tick}t\nb{modulus} m\n')
        self.path.write_text(''.join(events), encoding='ascii')

    def assert_reader_refuses(self, observations, diagnostic):
        self.write_trace(observations)
        with self.assertRaisesRegex(AssertionError, diagnostic):
            functional.samples(self.path, len(self.wave.pins))

    def test_accepts_four_cycles_with_unknown_outputs_during_reset(self):
        self.write_trace(((0, 'x', 'x', 'x'), (1, 'z', 'z', 'z'), *RESET_SAMPLES[2:]))
        trace = functional.samples(self.path, len(self.wave.pins))
        self.assertEqual(list(trace), [0, 1, 2, 3])
        self.assertEqual((trace[0], trace[1]), ((None, None, None), (None, None, None)))
        self.assertEqual(functional.compare(self.wave, trace)['cycles'], 4)

    def test_reader_refuses_swapped_cycles(self):
        observations = tuple((cycle, *RESET_OUTPUTS) for cycle in (0, 2, 1, 3))
        self.assert_reader_refuses(observations, r'Expected simulation cycle 1, got 2$')

    def test_reader_refuses_a_missing_cycle(self):
        self.assert_reader_refuses(RESET_SAMPLES[:-1], r'Expected 4 simulation cycles, got 3$')

    def test_reader_refuses_an_extra_wide_tick(self):
        extra = (4, '0', '1', f'{functional.WIDE_MODULUS + 1:b}')
        self.assert_reader_refuses((*RESET_SAMPLES, extra), r'Expected 4 simulation cycles, got 5$')

    def test_comparison_requires_exact_stimulus_inventory(self):
        self.write_trace(RESET_SAMPLES)
        trace = functional.samples(self.path, len(self.wave.pins))
        trace[4] = (0, 1, functional.WIDE_MODULUS + 1)
        with self.assertRaisesRegex(AssertionError, 'Simulation cycle inventory differs from stimulus'):
            functional.compare(self.wave, trace)
        del trace[3]
        with self.assertRaisesRegex(AssertionError, 'Simulation cycle inventory differs from stimulus'):
            functional.compare(self.wave, trace)
