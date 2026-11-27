# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the fractional-N controller's serial return wiring instructions."""

from pathlib import Path
import re
import unittest


GUIDE = Path(__file__).resolve().parents[1] / "examples/digital/fracn/README.md"
IDLE_DRIVE = "Once the synchronized chip select is high, `serial_out` drives logic zero."
IDLE_TIMING = "This happens on the second rising edge of `clk` after `serial_cs_n` goes high."
HIGH_IMPEDANCE = re.compile(
    r"\b(?:high[-\s]*impedance|(?:hi|high)[-\s]*z|tri[-\s]*stat(?:e[ds]?|ing))\b",
    re.IGNORECASE,
)
SHARING_ADVICE = (
    "For several peripherals sharing one receiver, connect each return wire to a "
    "separate multiplexer input and select the active peripheral's return."
)


class FracnSerialIdleGuideTests(unittest.TestCase):
    def setUp(self):
        guide = GUIDE.read_text(encoding="utf-8")
        section = re.search(
            r"^## Serial registers[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)",
            guide,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(section, "Missing Serial registers section")
        self.section = " ".join(section[1].split())

    def assert_serial_return_guidance(self, section):
        self.assertIn(IDLE_DRIVE, section, "Missing driven zero on synchronized deselection")
        self.assertNotRegex(section, HIGH_IMPEDANCE, "Conflicting high-impedance return claim")
        self.assertIn(IDLE_TIMING, section, "Missing second-edge timing after chip select rises")
        self.assertIn(SHARING_ADVICE, section, "Missing separate multiplexer inputs for sharing")
        self.assertIn(
            "If you tie the outputs together, the deselected controller drives low "
            "while another peripheral may drive high, causing contention.",
            section,
            "Missing explanation of contention when outputs are tied together",
        )

    def test_serial_registers_explain_idle_drive_and_sharing(self):
        self.assert_serial_return_guidance(self.section)

    def test_high_impedance_claim_is_rejected(self):
        self.assertIn(IDLE_DRIVE, self.section)
        changed = self.section.replace(
            IDLE_DRIVE,
            "Once the synchronized chip select is high, `serial_out` is high impedance.",
        )
        with self.assertRaisesRegex(AssertionError, "Missing driven zero on synchronized deselection"):
            self.assert_serial_return_guidance(changed)

    def test_added_high_impedance_claim_is_rejected(self):
        for state in ("high-impedance", "tri-stated"):
            with self.subTest(state=state):
                changed = f"{self.section} Between frames, `serial_out` is {state}."
                with self.assertRaisesRegex(AssertionError, "Conflicting high-impedance return claim"):
                    self.assert_serial_return_guidance(changed)

    def test_missing_idle_timing_is_rejected(self):
        self.assertIn(IDLE_TIMING, self.section)
        changed = self.section.replace(IDLE_TIMING, "")
        with self.assertRaisesRegex(AssertionError, "Missing second-edge timing after chip select rises"):
            self.assert_serial_return_guidance(changed)

    def test_missing_sharing_advice_is_rejected(self):
        self.assertIn(SHARING_ADVICE, self.section)
        changed = self.section.replace(SHARING_ADVICE, "")
        with self.assertRaisesRegex(AssertionError, "Missing separate multiplexer inputs for sharing"):
            self.assert_serial_return_guidance(changed)
