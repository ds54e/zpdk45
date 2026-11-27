# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the ramp guide's hold-protection command against synthetic logs."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from checks.guide.pages import SHELL


GUIDE = Path(__file__).resolve().parents[1] / "examples/digital/ramp_ctrl/README.md"
LOG = Path("build/ramp_ctrl/hold-repair.log")
RESET = "HOLD_PROTECTED_NET reset_sample\n"
COMPARATOR = "HOLD_PROTECTED_NET cmp_sample\n"


class RampHoldLogGuideTests(unittest.TestCase):
    def setUp(self):
        blocks = SHELL.findall(GUIDE.read_text(encoding="utf-8"))
        commands = [block for block in blocks if LOG.name in block]
        self.assertEqual(len(commands), 1, "Expected one hold-repair log command block")
        self.command, = commands
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.work / LOG
        self.log.parent.mkdir(parents=True)

    def write_log(self, reset, comparator):
        self.log.write_text(
            "OpenROAD\n" + reset + "[INFO RSZ-0058] Using max wire length\n"
            + comparator + "HOLD_BEFORE\nworst slack min 0.020\nHOLD_BUFFERS 0\n",
            encoding="utf-8",
        )

    def run_command(self):
        return subprocess.run(
            ["sh", "-c", self.command], cwd=self.work,
            capture_output=True, text=True, timeout=10,
        )

    def test_both_protections_succeed(self):
        self.write_log(RESET, COMPARATOR)
        result = self.run_command()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_damaged_logs_fail(self):
        for label, reset, comparator in (
            ("missing reset", "", COMPARATOR),
            ("missing comparator", RESET, ""),
            ("suffix on comparator", RESET, COMPARATOR.rstrip("\n") + "_extra\n"),
        ):
            with self.subTest(label=label):
                self.write_log(reset, comparator)
                result = self.run_command()
                self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_absent_log_fails(self):
        result = self.run_command()
        self.assertNotEqual(result.returncode, 0, result.stdout)
