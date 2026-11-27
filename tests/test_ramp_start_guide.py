# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the ramp controller guide against the two Yosys SAT traces."""

from itertools import takewhile
from pathlib import Path
import re
import unittest


GUIDE = Path(__file__).resolve().parents[1] / "examples/digital/ramp_ctrl/README.md"
HEADER = ("Start request", "Clock edge", "`ramp_en`", "`done`", "`data`")
# Decimal (ramp_en, done, data) at step 22 and step 23 of each replay.
EXPECTED = {
    ("One-edge pulse", "Completion"): (0, 1, 15),
    ("One-edge pulse", "Next rising edge"): (0, 1, 15),
    ("Held high", "Completion"): (0, 1, 15),
    ("Held high", "Next rising edge"): (1, 0, 0),
}


class RampStartGuideTests(unittest.TestCase):
    def assert_result_rows(self, guide):
        rows = [
            tuple(cell.strip() for cell in line.split("|")[1:-1])
            for line in guide.splitlines()
        ]
        self.assertIn(HEADER, rows, "Missing ramp result table")
        table = list(takewhile(bool, rows[rows.index(HEADER) + 2:]))
        for (request, edge), expected in EXPECTED.items():
            observed = [row[2:] for row in table if row[:2] == (request, edge)]
            self.assertEqual(observed, [tuple(map(str, expected))], f"{request} at {edge}")

    def test_documented_results_match_both_traces(self):
        self.assert_result_rows(GUIDE.read_text(encoding="utf-8"))

    def test_held_high_next_edge_cannot_retain_the_pulse_result(self):
        guide = GUIDE.read_text(encoding="utf-8")
        pulse_values = " | ".join(map(str, EXPECTED["One-edge pulse", "Next rising edge"]))
        altered, count = re.subn(
            r"^(\| *Held high *\| *Next rising edge *\|).*$",
            rf"\g<1> {pulse_values} |",
            guide,
            flags=re.MULTILINE,
        )
        self.assertEqual(count, 1, "Expected one held-high next-edge row to alter")
        with self.assertRaisesRegex(AssertionError, "Held high at Next rising edge"):
            self.assert_result_rows(altered)
