# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the printed inverter example without native KLayout."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

from generators.pex import spice_writer


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "generators/pex/spice_writer_USAGE.md"
DESIGN = Path("examples/analog/design/inv.json")
GDS = Path("build/pex/inv.gds")
NETLIST = Path("build/pex/inv.spice")


class SpiceWriterApiGuideTests(unittest.TestCase):
    def setUp(self):
        guide = GUIDE.read_text(encoding="utf-8")
        section = guide.split("\n## Inverter example\n", 1)[1].split("\n## ", 1)[0]
        blocks = re.findall(r"^```python\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
        self.assertEqual(len(blocks), 1, "Expected one Python block in the inverter example")
        self.script, = blocks
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        design_file = self.checkout / DESIGN
        design_file.parent.mkdir(parents=True)
        design_file.write_bytes((ROOT / DESIGN).read_bytes())
        self.design = json.loads(design_file.read_text(encoding="utf-8"))
        gds_file = self.checkout / GDS
        gds_file.parent.mkdir(parents=True)
        gds_file.write_bytes(b"Inverter GDS fixture")

    def assert_example(self, script):
        report = {"solves": 1}
        result = MagicMock(spec=dict)
        result.__getitem__.side_effect = {"capacitance_report": report}.__getitem__

        def write(design, gds, destination):
            self.assertEqual(design, self.design, "Pass the decoded inverter design")
            self.assertEqual((Path(gds), Path(destination)), (GDS, NETLIST),
                             "Pass the inverter GDS path before the output netlist path")
            self.assertTrue(Path(gds).is_file(), "The inverter GDS must already exist")
            return result

        with (
            chdir(self.checkout),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(spice_writer, "write", side_effect=write) as writer,
            redirect_stdout(StringIO()) as stdout,
        ):
            exec(compile(script, str(GUIDE), "exec"), {"__name__": "__main__"})

        writer.assert_called_once()
        self.assertEqual(result.__getitem__.call_args_list, [call("capacitance_report")],
                         "Read the returned capacitance report")
        self.assertEqual(stdout.getvalue().strip(), str(report))

    def assert_control_fails(self, original, replacement, message):
        self.assertEqual(self.script.count(original), 1)
        control = self.script.replace(original, replacement, 1)
        with self.assertRaisesRegex(AssertionError, message):
            self.assert_example(control)

    def test_inverter_example(self):
        self.assert_example(self.script)

    def test_design_filename_control(self):
        self.assert_control_fails(
            "write(design, gds, destination)", "write(design_path, gds, destination)",
            "Pass the decoded inverter design",
        )

    def test_swapped_paths_control(self):
        self.assert_control_fails(
            "write(design, gds, destination)", "write(design, destination, gds)",
            "Pass the inverter GDS path before the output netlist path",
        )

    def test_missing_report_lookup_control(self):
        self.assert_control_fails(
            'print(result["capacitance_report"])', "print(result)",
            "Read the returned capacitance report",
        )
