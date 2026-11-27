# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent rectangle legality, exact density and parameter-range checks."""

from copy import deepcopy
from decimal import Decimal
import itertools
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.fill import FillEngine, density, fill  # noqa: E402

RULES = json.loads((ROOT / "tech/rules.json").read_text())
STATS = {"layers": 0, "parameter_points": 0, "signal_layouts": 0,
         "range_windows": 0, "checked_fill_tiles": 0, "density_cases": 0,
         "density_windows": 0, "negative_controls": 0}


def legality(layer, signals, tiles, die, data=RULES):
    """Test-side checker: direct rule conditions, Euclidean corner spacing.

    Uses exact picometres, separate from the engine's grid units and square
    keepouts. For facing vertical/horizontal edges width is the rectangle
    extent normal to that edge; parallel run is the positive edge overlap.
    Deliberate controls below exercise each strict width and run condition.
    Original-to-original DRC is outside the fill contract.
    """
    rules = [r for r in data["rules"] if layer in r["layers"]]
    grid = next(r["value"] for r in data["rules"] if r["id"] == "GRID.1")
    minimum = next(r["value"] * 1000 for r in rules if r["id"] == layer.upper() + ".1")
    spacings = [r for r in rules if r["kind"] in ("space", "wide_space")]
    errors = []

    def pm(rect):
        return tuple(Decimal(str(v)) * 1000 for v in rect)

    originals = [pm(r) for r in signals]
    added = [pm(r) for r in tiles]
    boundary = pm(die)
    for i, a in enumerate(added):
        if any(v % grid for v in a):
            errors.append((i, "GRID.1"))
        if min(a[2] - a[0], a[3] - a[1]) < minimum:
            errors.append((i, layer.upper() + ".1"))
        if not (boundary[0] <= a[0] < a[2] <= boundary[2]
                and boundary[1] <= a[1] < a[3] <= boundary[3]):
            errors.append((i, "die bounds"))
        for b in originals + added[:i]:
            dx = max(b[0] - a[2], a[0] - b[2], 0)
            dy = max(b[1] - a[3], a[1] - b[3], 0)
            xrun = min(a[2], b[2]) - max(a[0], b[0])
            yrun = min(a[3], b[3]) - max(a[1], b[1])
            if xrun > 0 and yrun > 0:
                errors.append((i, "overlap"))
            for rule in spacings:
                spacing = rule["value"] * 1000
                if rule["kind"] == "space":
                    violates = dx * dx + dy * dy < spacing * spacing
                else:
                    conditions = rule["conditions"]
                    width = conditions["width_gt_nm"] * 1000
                    run = conditions["length_gt_nm"] * 1000
                    vertical = (yrun > run and max(a[2] - a[0], b[2] - b[0]) > width
                                and dx < spacing)
                    horizontal = (xrun > run and max(a[3] - a[1], b[3] - b[1]) > width
                                  and dy < spacing)
                    violates = vertical or horizontal
                if violates:
                    errors.append((i, rule["id"]))
    return errors


def independent_grid_fraction(rects, window, cell_nm=2500):
    """Exact cell occupancy count for fixtures whose edges align to cell_nm.

    This deliberately does not sweep or merge rectangle intervals.
    """
    x0, y0, x1, y1 = window
    occupied = 0
    for x in range(x0, x1, cell_nm):
        for y in range(y0, y1, cell_nm):
            if any(a <= x < c and b <= y < d for a, b, c, d in rects):
                occupied += min(cell_nm, x1 - x) * min(cell_nm, y1 - y)
    return occupied / ((x1 - x0) * (y1 - y0))


def disjoint_fraction(rects, window):
    """Analytic sum for independently checked disjoint signal/fill fixtures."""
    x0, y0, x1, y1 = window
    return sum(max(0, min(c, x1) - max(a, x0)) * max(0, min(d, y1) - max(b, y0))
               for a, b, c, d in rects) / ((x1 - x0) * (y1 - y0))


class FillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = FillEngine()
        cls.raw = {r["id"]: r for r in RULES["rules"]}

    def test_density_independent_cell_count(self):
        die = [0, 0, 200000, 150000]
        stripes = [[x, 0, x + 5000, die[3]] for x in range(0, die[2], 10000)]
        cases = [
            ("empty", [], die),
            ("full", [die], die),
            ("half stripes", stripes, die),
            ("overlaps", [[0, 0, 75000, 125000], [25000, 25000, 100000, 150000],
                          [25000, 25000, 100000, 150000]], die),
            ("nonmultiple", [[-5000, 10000, 80000, 175000], [50000, 35000, 170000, 90000]],
             [-5000, 10000, 220000, 175000]),
            ("small", [[-2500, -2500, 7500, 5000], [5000, 0, 10000, 7500]],
             [0, 0, 12500, 7500]),
        ]
        for layer in (f"metal{i}" for i in range(1, 11)):
            for label, rects, boundary in cases:
                with self.subTest(layer=layer, case=label):
                    report = density(layer, rects, boundary)
                    STATS["density_cases"] += 1
                    STATS["density_windows"] += len(report)
                    for entry in report:
                        actual = independent_grid_fraction(rects, entry["window_nm"])
                        self.assertAlmostEqual(actual, entry["fraction"], delta=1e-12)
                        if label == "half stripes":
                            self.assertEqual(entry["fraction"], 0.5)
                        self.assertEqual([r["id"] for r in entry["rules"]],
                                         ["PRJ.DENSITY.1", "PRJ.DENSITY.2"])
                        for resolved in entry["rules"]:
                            self.assertEqual(resolved["severity"], self.raw[resolved["id"]]["severity"])
                    if label == "nonmultiple":
                        self.assertEqual([r["window_nm"] for r in report],
                                         [[x, y, x + 100000, y + 100000]
                                          for y in [10000, 60000, 75000]
                                          for x in [-5000, 45000, 95000, 120000]])
                    if label == "small":
                        self.assertEqual([r["window_nm"] for r in report], [boundary])

    def test_window_edges_and_fractional_grid(self):
        # One axis short; exact-step far edge must not be duplicated.
        self.assertEqual([r["window_nm"] for r in density("metal1", [], [-5000, 2500, 145000, 12500])],
                         [[-5000, 2500, 95000, 12500], [45000, 2500, 145000, 12500]])
        fractional = density("metal1", [[-2.5, -2.5, 2.5, 2.5], [0, 0, 5, 5]], [-2.5, -2.5, 7.5, 7.5])[0]
        self.assertEqual(fractional["metal_area_nm2"], 43.75)
        self.assertEqual(fractional["fraction"], 0.4375)
        # Shapes outside the die clip, rather than enlarging the denominator.
        self.assertEqual(density("metal10", [[-100, -100, 100, 100]], [0, 0, 50, 50])[0]["fraction"], 1)

    def test_declared_range_legality(self):
        for n in range(1, 11):
            layer = f"metal{n}"
            ranges = self.engine.parameter_ranges(layer)
            grid = ranges["grid_nm"]
            tile_lo, tile_hi = ranges["tile_nm"]
            gap_lo, gap_hi = ranges["gap_nm"]
            # Confirm the declared envelope independently from raw tech data.
            self.assertEqual(tile_lo, self.raw[f"METAL{n}.1"]["value"])
            wide = [r for r in RULES["rules"] if layer in r["layers"] and r["kind"] == "wide_space"]
            self.assertEqual(tile_hi, min(r["conditions"]["width_gt_nm"] for r in wide))
            self.assertEqual(gap_lo, self.raw[f"METAL{n}.2"]["value"])
            self.assertEqual(grid * 1000, self.raw["GRID.1"]["value"])
            rng = random.Random(9000 + n)
            integer_bounds = [(round(a / grid), round(b / grid)) for a, b in
                              [(tile_lo, tile_hi), (gap_lo, gap_hi)]]
            corners = list(itertools.product((tile_lo, tile_hi), (gap_lo, gap_hi)))
            interior = [[(a + (b - a) * k // 4) * grid for k in [1, 2, 3]]
                        for a, b in integer_bounds]
            points = corners + list(itertools.product(*interior)) + [
                tuple(rng.randint(a, b) * grid for a, b in integer_bounds) for _ in range(30)]
            self.assertEqual(len(points), 43)
            STATS["layers"] += 1
            for point, (tile, gap) in enumerate(points):
                STATS["parameter_points"] += 1
                # Eight pitches per axis keeps the light suite small while
                # leaving room for real tiles at *every* sampled parameter.
                side = 8 * (tile + gap)
                die = [0, 0, side, side]
                for seed in range(3):
                    signal_rng = random.Random(100000 * n + 100 * point + seed)
                    unit = round(side / grid)
                    rects = []
                    for _ in range(256):
                        w = tile_lo * signal_rng.randint(1, 2)
                        h = tile_lo * signal_rng.randint(1, 2)
                        x = signal_rng.randint(unit // 2, unit - round(w / grid)) * grid
                        y = signal_rng.randint(unit // 2, unit - round(h / grid)) * grid
                        candidate = [x, y, x + w, y + h]
                        if not legality(layer, rects, [candidate], die):
                            rects.append(candidate)
                        if len(rects) == 3:
                            break
                    self.assertEqual(len(rects), 3)
                    self.assertFalse(legality(layer, [], rects, die))
                    tiles, report = fill(layer, rects, die, tile, gap)
                    self.assertTrue(tiles, (layer, tile, gap, seed))
                    self.assertFalse(legality(layer, rects, tiles, die), (layer, tile, gap, seed))
                    self.assertTrue(all(not r["above_maximum"] for r in report))
                    # A second full area calculation confirms the incremental
                    # fill report even where signal rectangles overlap.
                    self.assertEqual(report[0]["fraction"],
                                     self.engine.density(layer, rects + tiles, die)[0]["fraction"])
                    STATS["signal_layouts"] += 1
                    STATS["range_windows"] += len(report)
                    STATS["checked_fill_tiles"] += len(tiles)

    def test_checker_deliberate_negative_controls(self):
        for n in range(1, 11):
            layer = f"metal{n}"
            grid = self.raw["GRID.1"]["value"] / 1000
            minimum = self.raw[f"METAL{n}.1"]["value"]
            space = self.raw[f"METAL{n}.2"]["value"]
            extent = 30000
            die = [0, 0, extent, extent]
            signal = [0, 0, minimum, minimum]
            legal = [minimum + space, 0, 2 * minimum + space, minimum]
            self.assertFalse(legality(layer, [signal], [legal], die))
            close = [v - grid if i in (0, 2) else v for i, v in enumerate(legal)]
            self.assertIn((0, f"METAL{n}.2"), legality(layer, [signal], [close], die))
            narrow = [0, 0, minimum - grid, minimum]
            self.assertIn((0, f"METAL{n}.1"), legality(layer, [], [narrow], die))
            off_grid = [grid / 2, 0, minimum + grid / 2, minimum]
            self.assertIn((0, "GRID.1"), legality(layer, [], [off_grid], die))
            STATS["negative_controls"] += 3
            for rule in RULES["rules"]:
                if layer not in rule["layers"] or rule["kind"] != "wide_space":
                    continue
                width = rule["conditions"]["width_gt_nm"]
                run = rule["conditions"]["length_gt_nm"]
                spacing = rule["value"]
                # Strict boundaries independently catch a checker that ignores
                # width, PRL, either orientation, or uses >= instead of >.
                for transpose in [False, True]:
                    def shape(w, length, gap):
                        a = [0, 0, w, length]
                        b = [w + gap, 0, w + gap + minimum, length]
                        if transpose:
                            a = [a[1], a[0], a[3], a[2]]
                            b = [b[1], b[0], b[3], b[2]]
                        return a, b
                    a, b = shape(width + grid, run + grid, spacing - grid)
                    self.assertIn((0, rule["id"]), legality(layer, [a], [b], die))
                    for w, length, gap in [(width, run + grid, spacing - grid),
                                           (width + grid, run, spacing - grid),
                                           (width + grid, run + grid, spacing)]:
                        a, b = shape(w, length, gap)
                        self.assertNotIn((0, rule["id"]), legality(layer, [a], [b], die))
                    STATS["negative_controls"] += 1
            # Diagonal clearance: square keepout is deliberately stricter
            # than this independently evaluated Euclidean distance.
            diagonal = [minimum + space, minimum + space,
                        2 * minimum + space, 2 * minimum + space]
            self.assertFalse(legality(layer, [signal], [diagonal], die))

    def test_sparse_effect_and_all_window_maximum(self):
        layer = "metal9"
        die = [0, 0, 150000, 100000]
        signals = [[25000, 50000, 27500, 52500]]
        tile = self.engine.parameter_ranges(layer)["tile_nm"][1]
        gap = self.engine.parameter_ranges(layer)["gap_nm"][0]
        tiles, report = fill(layer, signals, die, tile, gap)
        # Avoid a quadratic all-tile checker on this effect-only fixture;
        # all-pair legality is checked at every range point above.
        self.assertTrue(tiles)
        for entry in report:
            self.assertFalse(entry["below_minimum"])
            self.assertFalse(entry["above_maximum"])
            self.assertAlmostEqual(entry["fraction"],
                                   disjoint_fraction(signals + tiles, entry["window_nm"]), delta=1e-12)
        # Overfull windows forbid fill, but independent windows can improve.
        die = [0, 0, 250000, 100000]
        signals = [[0, 0, 100000, 100000]]
        tiles, report = fill(layer, signals, die, tile, gap)
        self.assertTrue(tiles)
        self.assertTrue(report[0]["unfixable_by_fill"])
        self.assertTrue(report[0]["above_maximum"])
        self.assertEqual(report[0]["fraction"], 1)
        self.assertTrue(all(t[0] >= 100000 for t in tiles))
        self.assertTrue(all(not r["above_maximum"] for r in report[1:]))
        # Tight maxima, overlapping far-edge windows and partial tiles.
        data = deepcopy(RULES)
        for rule in data["rules"]:
            if rule["id"].startswith("PRJ.DENSITY"):
                rule["conditions"] = {"window_nm": 600, "step_nm": 300}
            if rule["id"] == "PRJ.DENSITY.2":
                rule["value"] = 21
        tiles, report = FillEngine(data).fill("metal1", [], [0, 0, 1000, 600], 65, 65)
        self.assertEqual(len(report), 3)
        self.assertTrue(any(r["below_minimum"] for r in report))
        for entry in report:
            self.assertLessEqual(entry["fraction"], 0.21)
            self.assertAlmostEqual(entry["fraction"], disjoint_fraction(tiles, entry["window_nm"]), delta=1e-12)

    def test_blocked_and_unattainable_windows_are_reported(self):
        for layer in ["metal1", "metal10"]:
            ranges = self.engine.parameter_ranges(layer)
            width, space = ranges["tile_nm"][0], ranges["gap_nm"][0]
            die = [0, 0, width * 8, width * 8]
            tiles, report = fill(layer, [], die, width, ranges["gap_nm"][1])
            self.assertTrue(report[0]["below_minimum"])
            self.assertEqual(report[0]["fill_status"], "below_minimum_no_admissible_grid_tile")
            # Physically too small for one full tile; never return a fragment.
            tiles, report = fill(layer, [], [0, 0, width - ranges["grid_nm"], width], width, space)
            self.assertEqual(tiles, [])
            self.assertTrue(report[0]["below_minimum"])
        # Low area but all candidate positions obstructed conservatively.
        signals = [[0, y, 1000, y + 2.5] for y in range(0, 1000, 130)]
        tiles, report = fill("metal1", signals, [0, 0, 1000, 1000], 65, 65)
        self.assertEqual(tiles, [])
        self.assertTrue(report[0]["below_minimum"])
        self.assertEqual(report[0]["fill_status"], "below_minimum_no_admissible_grid_tile")

    def test_short_tile_cannot_trigger_long_parallel_run_rule(self):
        layer = 'metal1'
        bounds = self.engine.parameter_ranges(layer)
        tile, gap = bounds['tile_nm'][0], bounds['gap_nm'][0]
        die = [0, 0, 1000, 1000]
        signals = [[0, 0, 1000, tile]]
        tiles, report = self.engine.fill(layer, signals, die, tile, gap)
        self.assertTrue(tiles)
        self.assertFalse(legality(layer, signals, tiles, die))
        self.assertFalse(report[0]['below_minimum'])

    def test_parameters_and_geometry_fail_closed(self):
        for n in range(1, 11):
            layer = f"metal{n}"
            r = self.engine.parameter_ranges(layer)
            grid = r["grid_nm"]
            tile, gap = r["tile_nm"][0], r["gap_nm"][0]
            for key in ("tile_nm", "gap_nm"):
                lo, hi = r[key]
                for bad in [lo - grid, hi + grid, lo + grid / 2]:
                    args = {"tile_nm": tile, "gap_nm": gap, key: bad}
                    with self.assertRaisesRegex(ValueError, key):
                        self.engine.fill(layer, [], [0, 0, 10000, 10000], **args)
        for bad in [True, float("nan"), float("inf"), "65", None]:
            with self.assertRaises(ValueError):
                fill("metal1", [], [0, 0, 1000, 1000], bad, 65)
        for rect in [[0, 0, 65, 66], [0, 0, 0, 100], [100, 0, 0, 100],
                     [[0, 0], [0, 65], [65, 65]], [0, 0, True, 65]]:
            with self.assertRaises(ValueError):
                density("metal1", [rect], [0, 0, 1000, 1000])
        with self.assertRaisesRegex(ValueError, "die"):
            density("metal1", [], [0, 0, 1000, 1001])
        with self.assertRaisesRegex(ValueError, "unsupported fill layer"):
            density("poly", [], [0, 0, 1000, 1000])

    def test_missing_and_malformed_tech_fail_closed(self):
        ids = ["PRJ.DENSITY.1", "PRJ.DENSITY.2", "GRID.1"] + [
            f"METAL{n}.{suffix}" for n in range(1, 11) for suffix in [1, 2]]
        for rid in ids:
            data = deepcopy(RULES)
            data["rules"] = [r for r in data["rules"] if r["id"] != rid]
            # Exercise an actual alternate JSON file, not a monkeypatch/cache.
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "rules.json"
                path.write_text(json.dumps(data))
                layer = rid.split(".")[0].lower() if rid.startswith("METAL") else "metal1"
                with self.assertRaisesRegex(ValueError, rid.replace(".", r"\.")):
                    FillEngine(path).fill(layer, [], [0, 0, 10000, 10000], 65, 65)
        for rid, field, value in [("METAL1.5", "conditions", {"width_gt_nm": 90}),
                                  ("METAL1.2", "value", None),
                                  ("PRJ.DENSITY.1", "severity", {}),
                                  ("PRJ.DENSITY.2", "conditions", {"window_nm": 100000, "step_nm": 1}),
                                  ("GRID.1", "value", 0)]:
            data = deepcopy(RULES)
            next(r for r in data["rules"] if r["id"] == rid)[field] = value
            with self.assertRaisesRegex(ValueError, rid.replace(".", r"\.")):
                FillEngine(data).density("metal1", [], [0, 0, 1000, 1000])

    def test_density_rule_mutation_changes_below_set(self):
        die = [0, 0, 200000, 100000]
        signals = [[0, 0, 25000, 100000], [100000, 0, 125000, 100000]]
        before = density("metal1", signals, die)
        data = deepcopy(RULES)
        next(r for r in data["rules"] if r["id"] == "PRJ.DENSITY.1")["value"] = 30
        after = FillEngine(data).density("metal1", signals, die)
        low = lambda report: {tuple(r["window_nm"]) for r in report if r["below_minimum"]}
        self.assertEqual(low(before), set())
        self.assertEqual(low(after), {tuple(r["window_nm"]) for r in after})
        self.assertNotEqual(low(before), low(after))
        STATS["negative_controls"] += 1

    def test_alternate_rule_values_and_no_wide_fallback(self):
        # Rule-driven behaviour must survive a real technology mutation.
        data = deepcopy(RULES)
        for rule in data["rules"]:
            if rule["id"] == "METAL1.1":
                rule["value"] = 75
            if rule["id"] == "METAL1.2":
                rule["value"] = 80
        engine = FillEngine(data)
        self.assertEqual(engine.parameter_ranges("metal1")["tile_nm"][0], 75)
        self.assertEqual(engine.parameter_ranges("metal1")["gap_nm"][0], 80)
        tiles, _ = engine.fill("metal1", [], [0, 0, 1000, 1000], 75, 80)
        self.assertFalse(legality("metal1", [], tiles, [0, 0, 1000, 1000], data))
        data["rules"] = [r for r in data["rules"] if not (r["kind"] == "wide_space" and "metal1" in r["layers"])]
        engine = FillEngine(data)
        self.assertEqual(engine.parameter_ranges("metal1")["tile_nm"][1], 2000)
        tiles, _ = engine.fill("metal1", [], [0, 0, 5000, 5000], 2000, 80)
        self.assertTrue(tiles)
        self.assertFalse(legality("metal1", [], tiles, [0, 0, 5000, 5000], data))

    def test_resource_limits_raise_without_partial_results(self):
        with self.assertRaisesRegex(ValueError, "candidate grid.*resource limit"):
            fill("metal1", [], [0, 0, 1000000, 1000000], 65, 65)
        with self.assertRaisesRegex(ValueError, "windows exceed resource limit"):
            density("metal1", [], [0, 0, 1000000000, 1000000000])

    def test_cli_rejects_repeated_layout_fields(self):
        cases = [
            ("full then empty", b"rects",
             '{"layer":"metal1","rects":[[0,0,1000,1000]],"rects":[],"die":[0,0,1000,1000]}'),
            ("empty then full", b"rects",
             '{"layer":"metal1","rects":[],"rects":[[0,0,1000,1000]],"die":[0,0,1000,1000]}'),
            ("identical fill tiles", b"tile_nm",
             '{"layer":"metal1","rects":[],"die":[0,0,1000,1000],'
             '"tile_nm":65,"tile_nm":65,"gap_nm":65}'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layout.json"
            command = [sys.executable, str(ROOT / "generators/fill/report.py"), str(path)]
            for label, field, layout in cases:
                with self.subTest(case=label):
                    path.write_text(layout)
                    result = subprocess.run(command, capture_output=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(field, result.stderr)
                    self.assertEqual(result.stdout, b"")

    def test_cli_nested_object_layer_diagnostic(self):
        layout = '{"layer":{"x":1,"x":2},"rects":[],"die":[0,0,1000,1000]}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layout.json"
            path.write_text(layout)
            command = [sys.executable, str(ROOT / "generators/fill/report.py"), str(path)]
            result = subprocess.run(command, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr.decode("utf-8"),
                             "report: unsupported fill layer {'x': 2}; expected metal1–metal10\n")

    def test_cli_density_with_unique_layout_fields(self):
        die = [0, 0, 1000, 1000]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layout.json"
            command = [sys.executable, str(ROOT / "generators/fill/report.py"), str(path)]
            for rects, area in [([die], 1_000_000), ([], 0)]:
                with self.subTest(rects=rects):
                    path.write_text(json.dumps({"layer": "metal1", "rects": rects, "die": die}))
                    result = subprocess.run(command, capture_output=True, check=True)
                    report = json.loads(result.stdout)
                    self.assertEqual([row["metal_area_nm2"] for row in report["before"]], [area])

    def test_readme_rectangle_density_example(self):
        readme = (ROOT / "generators/fill/README.md").read_text(encoding="utf-8")
        _, heading, section = readme.partition("\n## Rectangle command\n")
        self.assertTrue(heading, "Missing rectangle command section")
        example = re.search(r"(?ms)^```sh\n(.*?)^```$", section.split("\n## ", 1)[0])
        self.assertIsNotNone(example, "Missing rectangle command shell block")
        commands = example.group(1)
        empty_geometry = '"rects": []'
        self.assertEqual(commands.count(empty_geometry), 1)

        env = dict(os.environ, RECTANGLE_PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")
        python_function = 'python() { "$RECTANGLE_PYTHON" "$@"; }\n'
        die = [0, 0, 1000, 1000]
        cases = [
            ("empty", [], True, False),
            ("full", [die], False, True),
            ("half full", [[0, 0, 500, 1000]], False, False),
        ]
        for name, rects, below, above in cases:
            with self.subTest(layout=name), tempfile.TemporaryDirectory() as directory:
                checkout = Path(directory)
                (checkout / "generators").symlink_to(ROOT / "generators", target_is_directory=True)
                recipe = commands.replace(empty_geometry, f'"rects": {json.dumps(rects)}')
                result = subprocess.run(["sh", "-c", python_function + recipe], cwd=checkout,
                                        env=env, capture_output=True, text=True, timeout=10)
                # The recipe stops if the reporter exits with a nonzero status.
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                work, = (checkout / "build").iterdir()
                layout = json.loads((work / "layout.json").read_text(encoding="utf-8"))
                self.assertEqual(layout, {"layer": "metal1", "rects": rects, "die": die})
                report_path = work / "density.json"
                report = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertEqual(report["fill_rects_nm"], [])
                self.assertEqual(report["before"], report["after"])
                window, = report["after"]
                self.assertIs(window["below_minimum"], below)
                self.assertIs(window["above_maximum"], above)
                self.assertEqual(result.stdout.splitlines(), [
                    f"{int(below)} below the minimum, {int(above)} above the maximum",
                    f"Report saved to {report_path.relative_to(checkout)}",
                ])

    def test_cli_byte_identical_and_errors(self):
        layout = {"layer": "metal9", "rects": [[5100, 5100, 5900, 5900]],
                  "die": [0, 0, 7000, 7000], "tile_nm": 900, "gap_nm": 800}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layout.json"
            path.write_text(json.dumps(layout))
            command = [sys.executable, str(ROOT / "generators/fill/report.py"), str(path)]
            a = subprocess.run(command, capture_output=True, check=True)
            b = subprocess.run(command, capture_output=True, check=True)
            self.assertEqual(a.stdout, b.stdout)
            report = json.loads(a.stdout)
            self.assertEqual(report["scope"], "geometry_only")
            self.assertTrue(report["fill_rects_nm"])
            self.assertFalse(report["after"][0]["below_minimum"])
            del layout["gap_nm"]
            path.write_text(json.dumps(layout))
            bad = subprocess.run(command, capture_output=True)
            self.assertEqual(bad.returncode, 2)
            self.assertIn(b"supplied together", bad.stderr)

