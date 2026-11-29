# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the independent spiral estimate with analytic and geometric controls."""

from dataclasses import replace
from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from generators.inductor import segments as model


ROOT = Path(__file__).resolve().parents[1]


class SegmentInductanceTests(unittest.TestCase):
    def test_rectangular_self_against_cube_closed_form(self):
        side = 50e-6
        wire = model.Segment((0, 0), (side, 0), 0, side, side)
        # With equal dimensions the three sectors are equal. The moments
        # I_jk integrate u**j * v**k / sqrt(1 + u**2 + v**2) over the unit square.
        # I00 follows by integration by parts with atan(1/sqrt(3)) = pi/6.
        # I10 and I11 follow by integrating u/sqrt(1 + u**2 + v**2) first.
        i00 = 2 * math.asinh(1 / math.sqrt(2)) - math.pi / 6
        i10 = (math.sqrt(3) + 2 * math.asinh(1 / math.sqrt(2))
               - math.sqrt(2) - math.asinh(1)) / 2
        i11 = (3 * math.sqrt(3) - 4 * math.sqrt(2) + 1) / 3
        expected_h = 24e-7 * side * (i00 / 6 - i10 / 6 + i11 / 20)
        self.assertAlmostEqual(model.inductance_h([wire]) / expected_h, 1.0, places=12)

    def test_rectangular_self_approaches_thin_strip_closed_form(self):
        length, width = 80e-6, 6e-6
        wire = model.Segment((0, 0), (length, 0), 0, width, width * 1e-7)
        distance = math.hypot(length, width)
        longitudinal = math.asinh(length / width)
        transverse = math.asinh(width / length)
        # At zero thickness, integrate F(y) and y*F(y) in the transverse
        # separation y, with F(y) = l*asinh(l/y) - hypot(l,y) + y.
        integral = (length * width * longitudinal + length**2 / 2 * transverse
                    - width * distance / 2 + width**2 / 2)
        moment = (length * width**2 / 2 * longitudinal
                  + length**2 / 2 * (distance - length)
                  - (distance**3 - length**3) / 3 + width**3 / 3)
        expected_h = 4e-7 * (width * integral - moment) / width**2
        self.assertAlmostEqual(model.self_inductance_h(wire) / expected_h, 1.0, places=7)

    def test_equal_parallel_wires_against_closed_form_in_henries(self):
        length = 75e-6
        # As both transverse dimensions shrink, the mean tends to the line value.
        first = model.Segment((0, 0), (length, 0), 0, 1e-11, 0.5e-11)
        second = replace(first, start_m=(0, 3e-6), end_m=(length, 3e-6), z_m=4e-6)
        # Lateral and vertical separation form a 3-4-5 triangle in micrometres.
        separation = 5e-6
        expected_h = 2e-7 * (length * math.asinh(length / separation)
                             - math.hypot(length, separation) + separation)
        errors = []
        for width in (1e-6, 1e-8, first.width_m):
            pair = [replace(bar, width_m=width, thickness_m=width / 2) for bar in (first, second)]
            errors.append(abs(model.mutual_inductance_h(*pair) / expected_h - 1))
        self.assertGreater(errors[0], errors[1])
        self.assertGreater(errors[1], errors[2])
        self.assertAlmostEqual(model.mutual_inductance_h(first, second) / expected_h,
                               1.0, places=13)
        self.assertAlmostEqual(model.mutual_inductance_h(second, first) / expected_h,
                               1.0, places=13)

        own = 2 * model.self_inductance_h(first)
        self.assertAlmostEqual(model.inductance_h([first, second]) / (own + 2 * expected_h),
                               1.0, places=13)
        reverse = replace(second, start_m=second.end_m, end_m=second.start_m)
        opposite_h = model.inductance_h([first, reverse])
        self.assertAlmostEqual(opposite_h / (own - 2 * expected_h), 1.0, places=13)
        # Deliberately count the opposing mutual term as positive.
        wrong_sign_h = own + 2 * expected_h
        self.assertGreater(abs(wrong_sign_h - opposite_h), 0.25 * wrong_sign_h)

    def test_offset_parallel_intervals_against_direct_neumann_integral(self):
        micrometre = 1e-6
        # The line quadrature is the limit for sections small against the separation.
        first = model.Segment((0, 0), (30 * micrometre, 0), 0, 1e-9, 1e-9)
        for start in (10, 40):
            with self.subTest(start=start):
                second = replace(first, start_m=(start * micrometre, 8 * micrometre),
                                 end_m=((start + 12) * micrometre, 8 * micrometre))
                # Direct midpoint integration in micrometres, then convert to SI.
                count = 300
                dx, dy = 30 / count, 12 / count
                integral = math.fsum(
                    1 / math.hypot((i + 0.5) * dx - start - (j + 0.5) * dy, 8)
                    for i in range(count) for j in range(count)
                )
                expected_h = 1e-7 * micrometre * dx * dy * integral
                actual_h = model.mutual_inductance_h(first, second)
                self.assertTrue(math.isclose(actual_h, expected_h, rel_tol=5e-6))

    def test_perpendicular_and_touching_collinear_pairs(self):
        length = 20e-6
        first = model.Segment((0, 0), (length, 0), 0, 1e-6, 1e-6)
        perpendicular = replace(first, start_m=(length, 0), end_m=(length, length))
        straight = replace(first, start_m=(length, 0), end_m=(2 * length, 0))
        self.assertEqual(model.mutual_inductance_h(first, perpendicular), 0.0)
        expected_h = 2e-7 * length * math.log(2)
        # The touching-end line integral is finite. Shrinking the section
        # removes the transverse separation and increases M to 2*c*l*log(2).
        errors = []
        for width in (1e-6, 1e-12, 1e-18):
            pair = [replace(bar, width_m=width, thickness_m=width) for bar in (first, straight)]
            errors.append(1 - model.mutual_inductance_h(*pair) / expected_h)
        self.assertGreater(errors[0], errors[1])
        self.assertGreater(errors[1], errors[2])
        self.assertAlmostEqual(errors[2], 0, places=13)

        # Overlapping lines diverge. Each interior point of the shared length
        # samples both sides of the integral of du/hypot(u,r). Halving both
        # section sizes adds 2*c*overlap_length*log(2) in the thin-wire limit.
        overlap = replace(straight, start_m=(length / 2, 0))
        values = []
        for width in (1e-16, 0.5e-16, 0.25e-16):
            pair = [replace(bar, width_m=width, thickness_m=width) for bar in (first, overlap)]
            values.append(model.mutual_inductance_h(*pair))
        for lower, upper in zip(values, values[1:]):
            self.assertAlmostEqual((upper - lower) / (1e-7 * length * math.log(2)),
                                   1, places=10)

    def test_spiral_order_dimensions_and_underpass(self):
        path = model.square_spiral_segments(100e-6, 6e-6, 4e-6, 3)
        points_um = ((3, 3), (97, 3), (97, 97), (3, 97), (3, 13),
                     (87, 13), (87, 87), (13, 87), (13, 23),
                     (77, 23), (77, 77), (23, 77), (23, 33), (0, 33))
        self.assertEqual(len(path), len(points_um) - 1)
        self.assertEqual([segment.end_m for segment in path[:-1]],
                         [segment.start_m for segment in path[1:]])
        for point, expected in zip((path[0].start_m,) + tuple(s.end_m for s in path), points_um):
            for coordinate, target_um in zip(point, expected):
                self.assertAlmostEqual(coordinate, target_um * 1e-6, places=17)

        stack = json.loads((ROOT / "tech/stack.json").read_text())
        rows = {row["name"]: row for row in stack["rows"]}
        for segment, layer in zip(path, ["metal10"] * 12 + ["metal9"]):
            row = rows[layer]
            midplane_nm = (row["bottom_nm"]["value"] + row["top_nm"]["value"]) / 2
            self.assertAlmostEqual(segment.z_m, midplane_nm * 1e-9, places=17)
            self.assertAlmostEqual(segment.thickness_m, row["thickness_nm"]["value"] * 1e-9,
                                   places=17)
            self.assertEqual(segment.width_m, 6e-6)

        # Thicken the intervening dielectric, moving only metal10's midplane.
        for face in ("bottom_nm", "top_nm"):
            rows["metal10"][face]["value"] += 2000
        for quantity in ("top_nm", "thickness_nm", "via_length_nm"):
            rows["ild9"][quantity]["value"] += 2000
        with patch.object(model, "load_stack", return_value=stack):
            moved = model.square_spiral_segments(100e-6, 6e-6, 4e-6, 3)
        self.assertAlmostEqual(moved[0].z_m - path[0].z_m, 2e-6, places=17)
        self.assertEqual(moved[-1], path[-1])
        self.assertAlmostEqual(model.inductance_h(moved[:-1]) / model.inductance_h(path[:-1]),
                               1.0, places=13)
        nominal_h = model.inductance_h(path)
        change_h = model.inductance_h(moved) - nominal_h
        self.assertGreater(abs(change_h), 1e-15)
        # Segment dimensions and separations within the winding stay fixed,
        # so self terms and winding-only mutual terms cancel in the difference.
        # Each directed winding-to-underpass pair contributes twice by reciprocity.
        expected_change_h = 2 * math.fsum(
            model.mutual_inductance_h(after, moved[-1])
            - model.mutual_inductance_h(before, path[-1])
            for before, after in zip(path[:-1], moved[:-1])
        )
        # The subtraction uses two rounded complete-path estimates.
        self.assertAlmostEqual(change_h / nominal_h, expected_change_h / nominal_h,
                               places=13)

        # Thin metal9 alone: the underpass, and only the underpass, follows its thickness.
        stack = json.loads((ROOT / "tech/stack.json").read_text())
        rows = {row["name"]: row for row in stack["rows"]}
        bottom_nm = rows["metal9"]["bottom_nm"]["value"]
        rows["metal9"]["thickness_nm"]["value"] = 1500
        rows["metal9"]["top_nm"]["value"] = bottom_nm + 1500
        with patch.object(model, "load_stack", return_value=stack):
            thinned = model.square_spiral_segments(100e-6, 6e-6, 4e-6, 3)
        self.assertEqual(thinned[:-1], path[:-1])
        self.assertAlmostEqual(thinned[-1].thickness_m, 1.5e-6, places=17)
        self.assertAlmostEqual(thinned[-1].z_m, (bottom_nm + 750) * 1e-9, places=17)
        self.assertNotEqual(thinned[-1].thickness_m, thinned[0].thickness_m)

    def test_spiral_isometry_and_current_reversal(self):
        path = model.square_spiral_segments(120e-6, 7e-6, 3e-6, 4)
        nominal_h = model.inductance_h(path)

        def transform(point):
            # Swap axes (a reflection) and translate the resulting path.
            x, y = point
            return y + 140e-6, x - 100e-6

        transformed = [replace(segment, start_m=transform(segment.start_m),
                               end_m=transform(segment.end_m), z_m=segment.z_m + 20e-6)
                       for segment in path]
        reversed_path = [replace(segment, start_m=segment.end_m, end_m=segment.start_m)
                         for segment in reversed(path)]
        for equivalent in (transformed, reversed_path):
            self.assertAlmostEqual(model.inductance_h(equivalent) / nominal_h,
                                   1.0, places=12)

    def test_doubling_all_lengths_doubles_inductance(self):
        path = model.square_spiral_segments(110e-6, 6e-6, 3e-6, 3)
        doubled = [replace(segment, start_m=tuple(2 * x for x in segment.start_m),
                           end_m=tuple(2 * x for x in segment.end_m), z_m=2 * segment.z_m,
                           width_m=2 * segment.width_m, thickness_m=2 * segment.thickness_m)
                   for segment in path]
        self.assertAlmostEqual(model.inductance_h(doubled) / model.inductance_h(path),
                               2.0, places=12)

    def test_inductance_grows_with_turns_for_fixed_outer_span(self):
        estimates = [model.inductance_h(model.square_spiral_segments(125e-6, 5e-6, 3e-6, turns))
                     for turns in range(1, 8)]
        self.assertGreater(estimates[0], 0)
        for lower, higher in zip(estimates, estimates[1:]):
            self.assertGreater(higher, lower)

    def test_last_inward_step_must_have_positive_clearance(self):
        unit_m = 2**-20
        path = model.square_spiral_segments(16 * unit_m, unit_m, unit_m, 4)
        last_run, underpass = path[-2:]
        self.assertEqual(last_run.start_m, (6.5 * unit_m, 9.5 * unit_m))
        self.assertEqual(last_run.end_m, (6.5 * unit_m, 8.5 * unit_m))
        self.assertEqual(underpass.start_m, last_run.end_m)
        self.assertEqual(underpass.end_m, (0, 8.5 * unit_m))
        self.assertLess(underpass.z_m, last_run.z_m)

        # At four turns, spans of 15 and 14 units leave zero and negative clearance.
        for span_units, turns in ((16, 5), (15, 4), (14, 4)):
            with self.subTest(span_units=span_units, turns=turns), self.assertRaisesRegex(
                ValueError, "^winding has no room for its final inward step$"
            ):
                model.square_spiral_segments(span_units * unit_m, unit_m, unit_m, turns)

    def test_last_inward_step_uses_exact_input_clearance(self):
        cases = (
            (38e-6, 5e-6, 6e-6, 2, Fraction(0)),
            (87e-6, 7e-6, 9e-6, 3, Fraction(0)),
            (74e-6, 2e-6, 6e-6, 5, Fraction(-5, 1180591620717411303424)),
        )
        for span, width, gap, turns, expected_clearance in cases:
            with self.subTest(turns=turns):
                # The span must cover 2N widths and 2N-1 gaps.
                occupied = 2 * turns * Fraction(width) + (2 * turns - 1) * Fraction(gap)
                self.assertEqual(Fraction(span) - occupied, expected_clearance)

                smaller = math.nextafter(span, -math.inf)
                for refused_span in (span, smaller):
                    with self.subTest(span=refused_span), self.assertRaisesRegex(
                        ValueError, "^winding has no room for its final inward step$"
                    ):
                        model.square_spiral_segments(refused_span, width, gap, turns)

                larger = math.nextafter(span, math.inf)
                self.assertGreater(Fraction(larger), occupied)
                path = model.square_spiral_segments(larger, width, gap, turns)
                self.assertEqual(len(path), 4 * turns + 1)
                last_run, underpass = path[-2:]
                self.assertEqual(last_run.z_m, path[0].z_m)
                self.assertEqual(last_run.start_m[0], last_run.end_m[0])
                self.assertGreater(last_run.start_m[1], last_run.end_m[1])
                self.assertEqual(underpass.start_m, last_run.end_m)
                self.assertEqual(underpass.end_m, (0, last_run.end_m[1]))
                self.assertLess(underpass.z_m, last_run.z_m)

    def test_invalid_geometry_is_refused(self):
        spiral = (100e-6, 6e-6, 4e-6, 3)
        for index, value in ((0, 0), (1, math.nan), (2, math.inf), (2, -4e-6),
                             (3, 0), (3, 3.5), (3, True), (3, 6)):
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                args = list(spiral)
                args[index] = value
                model.square_spiral_segments(*args)
        for endpoint in ((0, 0), (1e-6, 1e-6), (math.inf, 0)):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                model.Segment((0, 0), endpoint, 0, 1e-6, 1e-6)
        for width, thickness in ((0, 1e-6), (-1e-6, 1e-6), (1e-6, 0), (1e-6, -1e-6)):
            with self.subTest(width=width, thickness=thickness), self.assertRaises(ValueError):
                model.Segment((0, 0), (1e-6, 0), 0, width, thickness)
        with self.assertRaises(ValueError):
            model.inductance_h([])


class GeometryModuleTests(unittest.TestCase):
    """The segment geometry is shared with layout code that runs in KLayout's Python."""

    def test_geometry_module_imports_under_python_3_9(self):
        for name in ("python3.9", "python3"):
            python = shutil.which(name)
            if python is None:
                continue
            version = subprocess.run([python, "--version"], capture_output=True,
                                     text=True, timeout=10, check=True)
            if version.stdout.startswith("Python 3.9."):
                break
        else:
            self.skipTest("Python 3.9 is unavailable as python3.9 or python3 on PATH")

        result = subprocess.run(
            [python, "-E", "-S", "-B", "-c", "from generators.inductor.geometry import Segment"],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_geometry_module_uses_only_the_standard_library_and_python_3_9_syntax(self):
        import ast
        import sys

        path = ROOT / "generators/inductor/geometry.py"
        tree = ast.parse(path.read_text(), feature_version=(3, 9))
        modules = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                   for alias in node.names}
        modules |= {node.module.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) and node.module}
        self.assertTrue(modules)
        self.assertLessEqual(modules, set(sys.stdlib_module_names), modules)
        self.assertIs(model.Segment, __import__("generators.inductor.geometry", fromlist=["Segment"]).Segment)
