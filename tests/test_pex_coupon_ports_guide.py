# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the documented wire resistance macro without KLayout."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

from generators.pex import extract


ROOT = Path(__file__).resolve().parents[1]
PEX = ROOT / "generators/pex"


class CouponPortsGuideTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        guide = (PEX / "extract_USAGE.md").read_text()
        cls.macro, = re.findall(r"^```python\n(.*?)^```$", guide, re.MULTILINE | re.DOTALL)
        coupons = json.loads((PEX / "coupons.json").read_text())["coupons"]
        cls.coupon = next(coupon for coupon in coupons if coupon["id"] == "wire_metal1")

    def run_macro(self, source):
        tech = extract.technology()
        geometry = extract.coupon_geometry(self.coupon, tech)
        expected_ports = [(layer, tuple(rect)) for layer, rect in geometry["ports"]]
        reopened = {layer: object() for layer in geometry["layers"]}
        polygons = [object() for _ in expected_ports]
        conversions = iter(zip(expected_ports, polygons, strict=True))
        build = (ROOT / "build").resolve()
        written_path = None

        def write(_geometry, path, _mapping):
            nonlocal written_path
            resolved = Path(path).resolve()
            self.assertIn(build, resolved.parents, "GDS path must be inside build/")
            written_path = resolved

        def read(path, mapping):
            self.assertEqual(Path(path).resolve(), written_path,
                             "GDS must be written to the same path before reading")
            self.assertIs(mapping, tech)
            return reopened

        def convert(rect, mapping):
            (_, expected_rect), poly = next(conversions)
            self.assertEqual(tuple(rect), expected_rect,
                             "polygon input must match the coupon port rectangle")
            self.assertIs(mapping, tech)
            return poly

        def measure(regions, ports, mapping):
            if len(ports) != 2:
                raise ValueError("exactly two polygon ports required")
            if any(poly not in polygons for _, poly in ports):
                raise TypeError("ports must be converted polygons")
            self.assertIs(regions, reopened)
            self.assertIs(mapping, tech)
            self.assertEqual(ports, [(layer, poly) for (layer, _), poly
                                     in zip(expected_ports, polygons, strict=True)])
            return 12.5

        doubles = {
            "technology": Mock(return_value=tech),
            "coupon_geometry": Mock(return_value=geometry),
            "write_gds": Mock(side_effect=write),
            "read_gds": Mock(side_effect=read),
            "polygon": Mock(side_effect=convert),
            "net_resistance": Mock(side_effect=measure),
        }
        output = StringIO()
        with (
            chdir(ROOT),
            patch.object(sys, "path", sys.path.copy()),
            patch.multiple(extract, **doubles),
            redirect_stdout(output),
        ):
            exec(compile(source, "extract_USAGE.md", "exec"), {})

        doubles["coupon_geometry"].assert_called_once_with(self.coupon, tech)
        gds = doubles["write_gds"].call_args.args[1]
        doubles["write_gds"].assert_called_once_with(geometry, gds, tech)
        doubles["read_gds"].assert_called_once()
        self.assertEqual(doubles["polygon"].call_count, len(expected_ports))
        doubles["net_resistance"].assert_called_once()
        self.assertEqual(output.getvalue(), "12.5 ohms\n")

    def test_reopened_regions_and_both_converted_ports(self):
        self.run_macro(self.macro)

    def test_one_port_fails(self):
        changed = self.macro.replace("net_resistance(reopened, ports, tech)",
                                     "net_resistance(reopened, ports[:1], tech)")
        with self.assertRaisesRegex(ValueError, "exactly two polygon ports required"):
            self.run_macro(changed)

    def test_unconverted_rectangles_fail(self):
        changed = self.macro.replace("extract.polygon(rect, tech)", "rect")
        with self.assertRaisesRegex(TypeError, "ports must be converted polygons"):
            self.run_macro(changed)

    def test_moved_port_fails(self):
        changed = self.macro.replace("ports = [(layer, extract.polygon",
                                     "port_rectangles[1][1][:] = port_rectangles[0][1]\n"
                                     "ports = [(layer, extract.polygon")
        with self.assertRaisesRegex(AssertionError, "polygon input must match the coupon port rectangle"):
            self.run_macro(changed)

    def test_read_before_write_fails(self):
        write = "extract.write_gds(geometry, gds, tech)"
        read = "reopened = extract.read_gds(gds, tech)"
        changed = self.macro.replace(f"{write}\n{read}", f"{read}\n{write}")
        with self.assertRaisesRegex(AssertionError, "GDS must be written to the same path before reading"):
            self.run_macro(changed)

    def test_gds_path_outside_build_fails(self):
        changed = self.macro.replace('Path("build/wire_metal1.gds")',
                                     'Path("build/../wire_metal1.gds")')
        with self.assertRaisesRegex(AssertionError, "GDS path must be inside build/"):
            self.run_macro(changed)
