# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent inductance comparisons and an explicitly invoked domain sweep."""

import csv
from dataclasses import replace
from functools import lru_cache, partial
from itertools import pairwise, product
import json
import math
from pathlib import Path
import unittest

from examples.inductor.tank.design import COIL as TANK_COIL
from generators.inductor.filaments import filament_inductance_h
from generators.inductor.geometry import NM_TO_M
from generators.inductor.segments import inductance_h, square_spiral_segments
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs


UM = 1e-6
AGREEMENT_TOL = 0.005
MODEL_TOL = 0.01
REFINEMENT_TOL = 0.001
INVARIANCE_TOL = 1e-10
FAR_TOL = 1e-6
LONGITUDINAL_TOL = 1e-6

REFERENCE = partial(filament_inductance_h, n=32, m=32, order=24)
FINE_REFERENCE = partial(filament_inductance_h, n=64, m=64, order=48)
ESTIMATORS = (inductance_h, REFERENCE)


@lru_cache(maxsize=1)
def _rules_nm():
    tech = Path(__file__).resolve().parents[1] / "tech" / "rules.json"
    return {rule["id"]: rule for rule in json.loads(tech.read_text())["rules"]}


def _rule_um(rule_id):
    return _rules_nm()[rule_id]["value"] / 1000


def _spiral(span, width, gap, turns):
    return square_spiral_segments(span * UM, width * UM, gap * UM, turns)


def _pin_to_pin_reference(terminals, dimensions):
    dbu_m = float(Inputs().dbu_nm) * NM_TO_M

    def pin_centre(name):
        (pin,) = terminals[name]
        return ((pin.x1 + pin.x2) / 2 * dbu_m, (pin.y1 + pin.y2) / 2 * dbu_m)

    # The analytical bends and via lie on integer DBU for these coils.
    # Use the same conversion as for the pins to keep the runs exactly Manhattan.
    def on_dbu(point):
        return tuple(round(coordinate / dbu_m) * dbu_m for coordinate in point)

    span, width, gap = (dimensions[key] * NM_TO_M for key in ("DOUT", "W", "S"))
    analytical = square_spiral_segments(span, width, gap, dimensions["N"])
    path = [replace(segment, start_m=on_dbu(segment.start_m), end_m=on_dbu(segment.end_m))
            for segment in analytical]
    path[0] = replace(path[0], start_m=pin_centre("A"))
    path[-1] = replace(path[-1], end_m=pin_centre("B"))
    return path


def _loop():
    # Close all four sides at the same midplane. The one-turn spiral
    # geometry supplies the rectangular section and layer height.
    width, gap = map(_rule_um, ("METAL10.1", "METAL10.2"))
    first = _spiral(60, width, gap, 1)[0]
    lo, hi = first.start_m[0], first.end_m[0]
    corners = ((lo, lo), (hi, lo), (hi, hi), (lo, hi), (lo, lo))
    return tuple(replace(first, start_m=a, end_m=b) for a, b in pairwise(corners))


def _split(path, count):
    pieces = []
    for segment in path:
        start, end = segment.start_m, segment.end_m
        interior = (tuple(a + (b - a) * i / count for a, b in zip(start, end))
                    for i in range(1, count))
        pieces.extend(replace(segment, start_m=a, end_m=b)
                      for a, b in pairwise((start, *interior, end)))
    return pieces


def _translated(path, distance):
    return tuple(replace(segment,
                         start_m=tuple(x + distance for x in segment.start_m),
                         end_m=tuple(x + distance for x in segment.end_m))
                 for segment in path)


def _relative(value, reference):
    return abs(value / reference - 1)


def _subdivision_errors(path, count):
    pieces = _split(path, count)
    return tuple(_relative(estimate(pieces), estimate(path)) for estimate in ESTIMATORS)


class FilamentInductanceTests(unittest.TestCase):
    def test_offset_filament_pair_against_direct_line_quadrature(self):
        first = _loop()[0]
        first = replace(first, start_m=(0, 0), end_m=(31 * UM, 0))
        second = replace(first, start_m=(7 * UM, 11 * UM), end_m=(26 * UM, 11 * UM))
        estimate = partial(filament_inductance_h, n=1, m=1, order=16)
        own = estimate((first,)) + estimate((second,))
        count = 512
        dx, dy = 31 / count, 19 / count
        # Direct product midpoint quadrature of both axial coordinates in µm.
        direct_h = 1e-7 * UM * dx * dy * math.fsum(
            1 / math.hypot((i + 0.5) * dx - 7 - (j + 0.5) * dy, 11)
            for i, j in product(range(count), repeat=2)
        )
        opposite = replace(second, start_m=second.end_m, end_m=second.start_m)
        for segment, sign in ((second, 1), (opposite, -1)):
            mutual_h = (estimate((first, segment)) - own) / 2
            self.assertLessEqual(_relative(mutual_h, sign * direct_h), LONGITUDINAL_TOL)

    def test_square_loop_and_spiral_classification(self):
        min_width, min_gap = map(_rule_um, ("METAL10.1", "METAL10.2"))
        coupons = (
            ("closed loop", _loop()),
            ("base-rule", _spiral(30, min_width, min_gap, 2)),
            ("wide gap", _spiral(120, 3, 12, 3)),
            ("several turns", _spiral(120, 3, 3, 6)),
            ("wide tightly packed", _spiral(240, 24, 1.5, 4)),
        )
        for name, path in coupons:
            with self.subTest(coupon=name):
                reference_h = FINE_REFERENCE(path)
                segment_h = inductance_h(path)
                self.assertTrue(0 < reference_h < math.inf)
                self.assertTrue(0 < segment_h < math.inf)
                error = _relative(segment_h, reference_h)
                self.assertLessEqual(error, AGREEMENT_TOL)

    def _assert_pin_to_pin_comparison(self, segments, reference_h, dimensions, *, expect_agreement=True):
        segment_h = inductance_h(segments)
        readings = (f"{dimensions} (DOUT/W/S in nm), "
                    f"PCell {segment_h * 1e12:.8f} pH, filament {reference_h * 1e12:.8f} pH")
        self.assertTrue(0 < segment_h < math.inf and 0 < reference_h < math.inf,
                        f"Expected positive finite readings. {readings}")
        error = _relative(segment_h, reference_h)
        assert_error = self.assertLessEqual if expect_agreement else self.assertGreater
        assert_error(error, AGREEMENT_TOL, f"Relative error {error:.4%}. {readings}")

    def test_pcell_pin_to_pin_agreement(self):
        wide_coil = dict(DOUT=120000, W=23000, S=1500, N=2)
        for dimensions in (wide_coil, TANK_COIL):
            with self.subTest(dimensions=dimensions):
                geometry = ind_spiral(**dimensions)
                reference_h = FINE_REFERENCE(_pin_to_pin_reference(geometry.terminals, dimensions))
                segments = geometry.segments
                self._assert_pin_to_pin_comparison(segments, reference_h, dimensions)

                if dimensions == wide_coil:
                    shortened = list(segments)
                    first = shortened[0]
                    half_width_m = dimensions["W"] * NM_TO_M / 2
                    shortened[0] = replace(first, start_m=(half_width_m, first.start_m[1]))
                    self._assert_pin_to_pin_comparison(shortened, reference_h, dimensions,
                                                       expect_agreement=False)
                    self._assert_pin_to_pin_comparison(segments, reference_h, dimensions)

    def test_filament_and_quadrature_convergence(self):
        min_width, min_gap = map(_rule_um, ("METAL10.1", "METAL10.2"))
        coupons = (_loop(), _spiral(30, min_width, min_gap, 2),
                   _spiral(120, 24, _rule_um("METAL10.9"), 2),
                   _spiral(240, 24, _rule_um("METAL10.9"), 4))
        for coupon, path in enumerate(coupons):
            original_h = previous_h = filament_inductance_h(path, n=64, m=64, order=8)
            for mesh in ((128, 64, 8), (128, 128, 8), (128, 128, 24), (128, 128, 48)):
                with self.subTest(coupon=coupon, mesh=mesh):
                    n, m, order = mesh
                    refined_h = filament_inductance_h(path, n=n, m=m, order=order)
                    self.assertLessEqual(_relative(previous_h, refined_h), REFINEMENT_TOL)
                previous_h = refined_h
            self.assertLessEqual(_relative(original_h, previous_h), REFINEMENT_TOL)

    def test_collinear_subdivision(self):
        for path in (_loop(), _spiral(60, 3, 3, 2), _spiral(60, 12, 1.5, 2)):
            for count in (2, 4):
                with self.subTest(segments=len(path), width_m=path[0].width_m, count=count):
                    segment_error, filament_error = _subdivision_errors(path, count)
                    self.assertLessEqual(filament_error, INVARIANCE_TOL)
                    self.assertLessEqual(segment_error, INVARIANCE_TOL)
            self.assertLessEqual(_relative(inductance_h(_split(path, 8)), inductance_h(path)), 1e-9)

    def test_far_apart_mutual_tends_to_zero(self):
        span = 60 * UM
        path = _spiral(60, 3, 3, 2)
        for estimate in ESTIMATORS:
            with self.subTest(estimate=estimate):
                own_h = estimate(path)
                magnitudes = []
                for spans in (2, 10, 100, 1000):
                    together_h = estimate(path + _translated(path, spans * span))
                    magnitudes.append(abs(together_h - 2 * own_h) / (2 * own_h))
                self.assertTrue(all(a > b for a, b in pairwise(magnitudes)), magnitudes)
                self.assertLessEqual(magnitudes[-1], FAR_TOL)

    def test_doubling_all_lengths(self):
        path = _spiral(60, 3, 3, 2)
        doubled = tuple(replace(segment, start_m=tuple(2 * x for x in segment.start_m),
                                end_m=tuple(2 * x for x in segment.end_m), z_m=2 * segment.z_m,
                                width_m=2 * segment.width_m, thickness_m=2 * segment.thickness_m)
                        for segment in path)
        for estimate in ESTIMATORS:
            with self.subTest(estimate=estimate):
                self.assertLessEqual(_relative(estimate(doubled), 2 * estimate(path)),
                                     INVARIANCE_TOL)

    def test_independent_comparison_rejects_each_fault(self):
        path = _spiral(30, 6, _rule_um("METAL10.9"), 2)
        reference_h = FINE_REFERENCE(path)
        correct_h = inductance_h(path)
        self.assertLessEqual(_relative(correct_h, reference_h), MODEL_TOL)
        bottom, top = (path[i] for i in (0, 2))
        bottom_self_h = inductance_h((bottom,))
        twice_mutual_h = inductance_h((bottom, top)) - bottom_self_h - inductance_h((top,))
        faults = {
            "reversed mutual sign": correct_h - 2 * twice_mutual_h,
            "dropped underpass": inductance_h(path[:-1]),
            "wrong unit scale": correct_h * 1e6,
            "missing bottom self term": correct_h - bottom_self_h,
        }
        for name, value in faults.items():
            with self.subTest(fault=name):
                self.assertGreater(_relative(value, reference_h), MODEL_TOL)


def write_domain_sweep(output):
    """Write the slow geometry sweep to a CSV stream when called explicitly."""
    base_width, base_gap = map(_rule_um, ("METAL10.1", "METAL10.2"))
    metal9_width = _rule_um("METAL9.1")
    wide_rules = [_rules_nm()[name] for name in ("METAL10.8", "METAL10.9")]
    grid = product((30, 60, 120, 240), (base_width, 1.5, 3, 6, 12, 24, 40),
                   (base_gap, 1.5, 3, 6, 12), range(2, 9))
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("span_um", "width_um", "gap_um", "turns", "width_over_gap", "fill",
                     "clears_width_and_gap_screen", "segment_h", "filament_h", "cells_per_axis",
                     "refinement_error", "comparison_error", "status"))
    for span, width, gap, turns in grid:
        inner = span - 2 * (turns * width + (turns - 1) * gap)
        if inner <= gap:
            continue  # The final inward step would have nonpositive length.
        minimum_gap = max([base_gap] + [
            rule["value"] / 1000 for rule in wide_rules
            if width > rule["conditions"]["width_gt_nm"] / 1000
        ])
        clears_screen = width >= metal9_width and gap >= minimum_gap
        path = _spiral(span, width, gap, turns)
        segment_h = inductance_h(path)
        coarse_h = REFERENCE(path)
        for cells in (64, 128, 256):
            filament_h = FINE_REFERENCE(path, n=cells, m=cells)
            refinement = _relative(coarse_h, filament_h)
            comparison = _relative(segment_h, filament_h)
            if refinement <= REFINEMENT_TOL and abs(comparison - MODEL_TOL) > refinement:
                status = "pass" if comparison <= MODEL_TOL else "fail"
                break
            coarse_h = filament_h
        else:
            status = "unresolved"
        fill = (span - inner) / (span + inner)
        writer.writerow((span, width, gap, turns, width / gap, fill, clears_screen,
                         segment_h, filament_h, cells, refinement, comparison, status))
