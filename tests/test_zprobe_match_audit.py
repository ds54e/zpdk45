# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable match-audit probe: synthetic layouts, ZPDK45 oracle calibration and refusals."""

import ast
import contextlib
from fractions import Fraction
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest import mock

from checks.evidence_schema import validate_receipt
from checks.probes import match_audit as audit
from tools.strict_io import parse_strict_json

HAS_KLAYOUT = importlib.util.find_spec("klayout") is not None
if HAS_KLAYOUT:
    import klayout.db as db

ROOT = Path(__file__).resolve().parents[1]
ACTIVE, GATE = (99, 0), (100, 0)  # arbitrary layers, 1 nm database unit
GRADIENT = ("75", "0")
FINGER = ((-200, -1000, 200, 1000), (-50, -1200, 50, 1200))  # active and gate boxes of one 0.1 x 2 um channel


def new_layout(*names, dbu=0.001):
    """Return a new layout followed by one new cell per name."""
    layout = db.Layout()
    layout.dbu = dbu
    return (layout, *(layout.create_cell(name) for name in names))


def draw_finger(layout, cell, boxes, x=0, y=0):
    for layer, box in boxes:
        cell.shapes(layout.layer(*layer)).insert(db.Box(*box).moved(x, y))


def finger(layout, cell, x=0, y=0):
    """Draw one channel centred on (x, y) nm."""
    draw_finger(layout, cell, zip((ACTIVE, GATE), FINGER), x, y)


def place(parent, cell, x=0, y=0):
    """Insert one instance of cell at (x, y) database units."""
    parent.insert(db.CellInstArray(cell.cell_index(), db.Trans(x, y)))


def place_row(parent, cell, xs):
    for x in xs:
        place(parent, cell, x)


def place_group(top, parent, leaf, xs):
    place_row(parent, leaf, xs)
    place(top, parent)


CHANNEL_DBU = Fraction(1, 1000)


def channel(x, dbu=CHANNEL_DBU):
    """The extracted record of a 100 x 200 nm channel centred on (x, 0) database units."""
    corners = ((-50, -100), (50, -100), (50, 100), (-50, 100))
    polygon = db.Polygon([db.Point(x + u, v) for u, v in corners])
    return audit._channel(polygon, dbu, ("gate", "active"), (0, 0))


def channel_groups(a=(0, 3000), b=(1000, 2000)):
    return {"A": [channel(x) for x in a], "B": [channel(x) for x in b]}


def boxes(xs, half=2):
    """Box selectors 1 um wide and 2*half um tall around the x positions (um)."""
    return [[x - 0.5, -half, x + 0.5, half] for x in xs]


NAMED = {"A": ["pa"], "B": ["pb"]}  # selection by parent cell; the other mode selects the same fingers by box
MODES = (dict(device_groups=NAMED), dict(device_groups={"A": boxes((0, 3)), "B": boxes((1, 2))}))


def synthetic(path, a_xs=(0, 3000), b_xs=(1000, 2000), *, rotate_first_a=False, shift_second_a=0, dbu=0.001):
    """Write one-finger units (0.1 x 2 um channels) in cells ua and ub; positions in nm."""
    layout, top = new_layout("top", dbu=dbu)
    for name in ("ua", "ub"):
        finger(layout, layout.create_cell(name))
    for name, xs in (("ua", a_xs), ("ub", b_xs)):
        for i, x in enumerate(xs):
            turn = int(rotate_first_a and name == "ua" and i == 0)
            x += shift_second_a * (name == "ua" and i == 1)
            top.insert(db.CellInstArray(layout.cell(name).cell_index(), db.Trans(turn, False, x, 0)))
    layout.write(str(path))


def move_array_end(path, x):
    """Rewrite the column endpoint of the only GDSII array in a file (KLayout cannot write off-grid pitches)."""
    data = bytearray(Path(path).read_bytes())
    at = bytes(data).index(b"\x00\x1c\x10\x03") + 4  # the 28-byte XY record of an AREF
    data[at + 8:at + 12] = x.to_bytes(4, "big", signed=True)
    Path(path).write_bytes(bytes(data))


def set_array_xy(path, xy):
    """Rewrite the three XY points (origin, column end, row end) of the only GDSII array in a file."""
    data = bytearray(Path(path).read_bytes())
    at = bytes(data).index(b"\x00\x1c\x10\x03") + 4
    data[at:at + 24] = struct.pack(">6i", *xy)
    Path(path).write_bytes(bytes(data))


def real8(value):
    """Encode a positive number as a GDSII 8-byte real (excess-64 base 16, 56-bit mantissa)."""
    exponent = 0
    while value >= 1:
        value, exponent = value / 16, exponent + 1
    while value < 1 / 16:
        value, exponent = value * 16, exponent - 1
    return bytes([0x40 + exponent]) + round(value * 2**56).to_bytes(7, "big")


def draw_scaled_finger(layout, cell, scale, layers=(ACTIVE, GATE)):
    boxes = ((-20, -50, 20, 50), (-10, -100, 10, 100))
    draw_finger(layout, cell, zip(layers, (tuple(v * scale for v in box) for box in boxes)))


def roles(path, **changes):
    value = {"active": list(ACTIVE), "gate": list(GATE), "dbu_um": 0.001,
             "device_groups": {"A": ["ua"], "B": ["ub"]}} | changes
    Path(path).write_text(json.dumps({k: v for k, v in value.items() if v is not None}))


@unittest.skipUnless(HAS_KLAYOUT, "Requires the pinned klayout wheel")
class MatchAuditTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        self.dir = Path(self.enterContext(TemporaryDirectory(dir=ROOT / "build")))
        self.gds, self.roles, self.out = (self.dir / n for n in ("p.gds", "roles.json", "receipt.json"))
        roles(self.roles)
        synthetic(self.gds)

    def main(self, argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            return audit.main(argv), err.getvalue()

    def load(self):
        return parse_strict_json(self.out.read_bytes(), "receipt")

    def read_layout(self):
        layout = db.Layout()
        layout.read(str(self.gds))
        return layout

    def write_manifest(self, *cases):
        manifest = self.dir / "manifest.json"
        manifest.write_text(json.dumps({"cases": cases}))
        return ["--calibration-manifest", str(manifest)]

    def manifest_run(self, *cases):
        return self.main([*self.write_manifest(*cases), "--out", str(self.out)])[0]

    def manifest_case(self, **fields):
        return dict(name="good", gds="p.gds", roles="roles.json", gradient=[75, 0], expected="PASS") | fields

    @contextlib.contextmanager
    def layout(self, *cells, dbu=0.001):
        items = new_layout("top", *cells, dbu=dbu)
        yield items
        items[0].write(str(self.gds))

    def check_verdict(self, verdict, outcome, msg=None):
        record = outcome[1]
        self.assertEqual(record["verdict"], verdict, msg)
        return record

    def expect(self, verdict, outcome, *, label=None):
        code, r = outcome
        expected_code = {"PASS": 0, "FAIL": 1, "UNSUPPORTED": 2}[verdict]
        self.assertEqual((code, r["verdict"]), (expected_code, verdict), r if label is None else (label, r))
        return r

    def assert_refused(self, outcome, text, msg=None, *, case=()):
        code, r = outcome
        self.assertEqual((code, r["verdict"]), (2, "UNSUPPORTED"), (*case, r) if case else msg or r)
        self.assertIn(text, r["summary"])
        return r

    def assert_oriented(self, outcome, label=None):
        code, r = outcome
        self.assertEqual((code, r["verdict"], r["metrics"]["orientation_ok"]), (0, "PASS", 1), (label, r))
        return r

    def assert_misoriented(self, outcome, label=None):
        code, r = outcome
        self.assertEqual((code, r["verdict"], r["metrics"]["orientation_ok"]), (1, "FAIL", 0), (label, r))
        return r

    def graded(self, gradient_x="100", limit="10", **kwargs):
        """Run with an x gradient (mV/mm) and an offset limit (uV)."""
        return self.run_cli("--max-offset-uv", limit, gradient=(gradient_x, "0"), **kwargs)

    def assert_controls_pass(self, r):
        self.assertTrue(all(c["passed"] for c in r["negative_controls"]), r["negative_controls"])

    def oriented_with_controls(self, outcome, label=None):
        r = self.assert_oriented(outcome, label)
        self.assert_controls_pass(r)
        return r

    def run_cli(self, *extra, gds=None, gradient=GRADIENT, role=None):
        args = ["--gds", str(gds or self.gds), "--roles", str(role or self.roles), "--out", str(self.out)]
        code, err = self.main([*args, *(["--gradient", *gradient] if gradient else []), *extra])
        self.assertEqual(err, "")
        return code, validate_receipt(self.load())

    def test_symmetric_passes_with_all_controls_observed(self):
        r = self.expect("PASS", self.run_cli())
        self.assertEqual((r["metrics"]["dx_um"], r["metrics"]["dvt_uv"]), (0, 0))
        self.assertEqual({c["control_id"] for c in r["negative_controls"]},
                         {"empty_layer_refusal", "shifted_unit_offset", "rotated_orientation_defect"})
        self.assertTrue(all(c["passed"] for c in r["negative_controls"]))
        self.assertEqual((r["domain"], r["limit_ids"]), ("analog", audit.LIMIT_IDS))
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o600)

    def test_faults_fail_with_the_predicted_offset(self):
        synthetic(self.gds, shift_second_a=1000)
        code, r = self.run_cli()
        m = r["metrics"]
        self.assertEqual((code, r["verdict"], m["dx_um"], m["dvt_uv"]), (1, "FAIL", 0.5, 37.5))
        self.assertLess(abs(m["dvt_uv"] - 75 * m["dx_um"]), 1e-6)
        self.assertIn("Interleave", r["levers"][0])
        synthetic(self.gds, (0, 3000), (2000, 4000), rotate_first_a=True)  # the turned unit stays clear of B
        r = self.run_cli()[1]
        self.assertEqual((r["verdict"], r["metrics"]["orientation_ok"]), ("FAIL", 0))
        synthetic(self.gds, (0, 3000), (1500,))
        self.check_verdict("FAIL", self.run_cli())  # unequal finger counts

    def test_boxes_select_channels_by_centroid(self):
        groups = {"A": [[-1, -2, 0.5, 2], [2.5, -2, 3.5, 2]], "B": [[0.5, -2, 2.5, 2]]}
        for change, verdict in ((groups, "PASS"), ({"A": groups["A"], "B": [[0.5, -2, 1.5, 2]]}, "FAIL"),
                                ({"A": [[-1, -2, 4, 2]], "B": [[0.5, -2, 1.5, 2]]}, "UNSUPPORTED")):
            roles(self.roles, device_groups=change)
            self.assertEqual(self.run_cli()[1]["verdict"], verdict, change)

    def test_blind_probe_fails_instead_of_passing(self):
        for gradient, limit in ((("0", "0"), "10"), (GRADIENT, "1e9")):
            r = self.expect("FAIL", self.run_cli("--max-offset-uv", limit, gradient=gradient))
            self.assertIn("shifted_unit_offset", r["summary"])

    def test_exhausted_layer_pairs_return_a_receipt_not_an_exception(self):
        with mock.patch.object(audit, "_unused_layer", return_value=None):
            self.assert_refused(self.run_cli(), "empty-layer control")

    def test_empty_missing_or_invalid_roles_are_unsupported(self):
        for change in (dict(gate=[55, 0]), dict(active=[55, 0]), dict(device_groups={"A": ["nope"], "B": ["ub"]}),
                       dict(gate=[True, 0]), dict(dbu_um=0.5), dict(dbu_um=True), dict(gate=list(ACTIVE)),
                       dict(device_groups={"A": ["ua"]}), dict(device_groups={"A": ["ua"], "B": ["ua"]}),
                       dict(gate=None), dict(extra=1)):
            roles(self.roles, **change)
            self.expect("UNSUPPORTED", self.run_cli(), label=change)
        roles(self.roles, gate=[55, 0])
        control, = self.run_cli()[1]["negative_controls"]  # a refused layout still records the refusal control
        self.assertEqual((control["control_id"], control["passed"]), ("empty_layer_refusal", True))
        self.roles.write_text('{"active": [99, 0], "active": [1, 0]}')
        self.assertEqual(self.run_cli()[0], 2)
        roles(self.roles)
        self.gds.write_bytes(b"not a gds")
        self.check_verdict("UNSUPPORTED", self.run_cli())

    def test_non_finite_numbers_are_unsupported(self):
        for gradient, limit in ((("nan", "0"), "10"), (("0", "inf"), "10"), (GRADIENT, "nan"), (GRADIENT, "-1")):
            self.expect("UNSUPPORTED", self.run_cli("--max-offset-uv", limit, gradient=gradient),
                        label=(gradient, limit))

    def test_manifest_mode_refuses_an_explicit_threshold(self):
        args = self.write_manifest(self.manifest_case(), self.manifest_case(name="bad", expected="FAIL"))
        for limit in ("nan", "1000", "-1"):
            code, err = self.main([*args, "--max-offset-uv", limit])
            self.assertEqual(code, 2, limit)
            self.assertIn("match-audit", err)

    def test_symlinks_and_missing_inputs_are_refused(self):
        (self.dir / "link.gds").symlink_to(self.gds)
        (self.dir / "link.json").symlink_to(self.roles)
        (self.dir / "sub").symlink_to(self.dir)
        for kwargs in (dict(gds=self.dir / "link.gds"), dict(role=self.dir / "link.json"),
                       dict(gds=self.dir / "sub" / "p.gds"), dict(gds=self.dir / "missing.gds")):
            r = self.expect("UNSUPPORTED", self.run_cli(**kwargs), label=kwargs)
            self.assertNotIn(str(self.dir), r["summary"])

    def test_unlabelled_groups(self):
        roles(self.roles, device_groups=None)
        code, r = self.run_cli()
        self.assertEqual((code, r["verdict"], len(r["indistinguishable_candidates"])), (0, "INCONCLUSIVE", 3))
        self.assertEqual(r["next_best_probe"]["probe_id"], "device_groups_labels")
        synthetic(self.gds, (0,), (1000,))
        r = self.run_cli()[1]  # two channels pair uniquely; one finger per group can never cancel an offset
        self.assertEqual((r["verdict"], r["indistinguishable_candidates"], r["metrics"]["n_fingers_a"]), ("FAIL", [], 1))
        synthetic(self.gds, (0,), ())
        self.check_verdict("UNSUPPORTED", self.run_cli())

    def test_channel_ownership_is_exclusive(self):
        # ua holds two instances of ub, and only ub draws channels.
        with self.layout("ua", "ub") as (layout, top, ua, ub):
            finger(layout, ub)
            place_group(top, ua, ub, (0, 1000))
        refused = self.run_cli()[1]
        self.assertEqual(refused["verdict"], "UNSUPPORTED")
        self.assertIn("share channel area", refused["summary"])
        for b_x in (0, 40, -60):  # coincident and partially overlapping channels
            synthetic(self.gds, (0,), (b_x,))
            self.check_verdict("UNSUPPORTED", self.run_cli(gradient=("0", "75")), b_x)

    def write_cells(self, build, *, dbu=0.001):
        """Write top plus cells ua and ub; build(layout, top, ua, ub, db) draws them."""
        with self.layout("ua", "ub", dbu=dbu) as (layout, top, ua, ub):
            build(layout, top, ua, ub, db)

    def test_named_cells_must_own_whole_channels(self):
        def abutting(layout, top, ua, ub, db):  # one continuous channel split between two cells
            for cell, x in ((ua, 0), (ub, 100)):
                finger(layout, cell, x)
            for cell in (ua, ub):
                place(top, cell)

        def widened(layout, top, ua, ub, db):  # a top-level shape lengthens A's channel past its cell
            for cell, x in ((ua, 0), (ub, 3000)):
                finger(layout, cell, x)
                place(top, cell)
            top.shapes(layout.layer(*ACTIVE)).insert(db.Box(-200, -1200, 200, 1200))

        for build in (abutting, widened):
            self.write_cells(build)
            r = self.run_cli(gradient=("0", "75"))[1]
            self.assertEqual(r["verdict"], "UNSUPPORTED", build.__name__)
            self.assertRegex(r["summary"], "part of a continuous channel|touched by active or gate shapes of both|share channel area")
        synthetic(self.gds)  # spatially separated whole channels stay valid
        self.check_verdict("PASS", self.run_cli())

    def test_channels_formed_across_hierarchy_levels_are_refused(self):
        def fingers(layout, top, ua, ub, db, a_gates, b_gates, top_gates, a_xs=(-3000, 3000), b_xs=(-1000, 1000)):
            for cell, xs, gates in ((ua, a_xs, a_gates), (ub, b_xs, b_gates)):
                for x in xs:
                    cell.shapes(layout.layer(*ACTIVE)).insert(db.Box(-200, -1000, 200, 1000).moved(x, 0))
                for x in gates:
                    cell.shapes(layout.layer(*GATE)).insert(db.Box(-50, -1200, 50, 1200).moved(x, 0))
                place(top, cell)
            for x in top_gates:
                top.shapes(layout.layer(*GATE)).insert(db.Box(-50, -1200, 50, 1200).moved(x, 0))

        for label, args in (("top gates across A's active", ((-3000, 3000), (-1000, 1000), (-3150, 3150))),
            ("A's active and B's gate", ((0,), (500, 1000), (), (0, 500), (1000,)))):
            with self.subTest(layout=label):
                self.write_cells(lambda *cells: fingers(*cells, *args))
                code, r = self.run_cli(gradient=("0", "75"))
                self.assertEqual((code, r["verdict"]), (2, "UNSUPPORTED"), (label, r["summary"]))
        self.write_cells(lambda *a: fingers(*a, (-3000, 3000), (-1000, 1000), ()))  # no extra channel: still valid
        self.check_verdict("PASS", self.run_cli())
        # An unrelated dummy cell outside both groups stays eligible for exclusion.
        def dummy(layout, top, ua, ub, db):
            fingers(layout, top, ua, ub, db, (-3000, 3000), (-1000, 1000), ())
            cell = layout.create_cell("dummy")
            finger(layout, cell)
            place(top, cell, 20000, 0)

        self.write_cells(dummy)
        self.check_verdict("PASS", self.run_cli())

    def test_half_dbu_overlaps_are_not_rounded_away(self):
        # Coincident triangles have exact area 1/2 DBU^2 each. Region.area() returns zero.
        def triangles(layout, top, ua, ub, db):
            for cell in (ua, ub):
                for layer in (ACTIVE, GATE):
                    pts = [db.Point(x, y) for x, y in ((0, 0), (2, 1), (3, 2))]
                    cell.shapes(layout.layer(*layer)).insert(db.Polygon(pts))
                place(top, cell)
        self.write_cells(triangles)
        r = self.run_cli(gradient=("10000", "0"))[1]
        self.assertEqual(r["verdict"], "UNSUPPORTED", r)
        self.assertIn("share channel area", r["summary"])

    def test_shift_control_credits_only_the_added_offset(self):
        # An offset of -100 uV already exceeds 10 uV; one pitch moves it by only 0.5 uV, so the control is blind.
        self.shift_fixture([(0, 0), (1000, 0)], [(100000, 0), (101000, 0)])
        r = self.graded("1", "10")[1]
        self.assertEqual(r["verdict"], "FAIL", r)
        self.assertFalse(self.control(r)["passed"])
        self.assertAlmostEqual(r["metrics"]["shifted_unit_dvt_uv"], 0.5, places=9)

    def test_shift_control_at_the_limit_is_blind(self):
        # Equal centroids: one 0.1 um pitch shift adds exactly 5 uV at 100 mV/mm.
        self.shift_fixture([(0, 0), (100, 1000)], [(100, 0), (0, 1000)], box=((-20, -20, 20, 20), (-5, -30, 5, 30)))
        for limit, verdict in (("5", "FAIL"), ("4.999999", "PASS")):
            r = self.graded("100", limit)[1]
            self.assertEqual(r["verdict"], verdict, (limit, r["summary"]))
            self.assertEqual(r["metrics"]["shifted_unit_dvt_uv"], 5.0)

    def shift_fixture(self, a_pts, b_pts, box=FINGER, dbu=0.001):
        with self.layout("ua", "ub", dbu=dbu) as (layout, top, ua, ub):
            for cell, pts in ((ua, a_pts), (ub, b_pts)):
                for x, y in pts:
                    draw_finger(layout, cell, zip((ACTIVE, GATE), box), x, y)
                place(top, cell)

    def test_shift_control_needs_an_out_of_limit_shifted_offset(self):
        # A at 0 and 5.5 um, B at 2 and 4 um: offset -0.25 uV; one 1.5 um pitch adds +0.75 uV, which
        # lands at +0.5 uV, inside the 0.6 uV limit, so the control did not show detection.
        self.shift_fixture([(0, 0), (5500, 0)], [(2000, 0), (4000, 0)])
        r = self.graded("1", "0.6")[1]
        self.assertEqual(r["verdict"], "FAIL", r)
        self.assertFalse(self.control(r)["passed"])
        self.assertAlmostEqual(r["metrics"]["shifted_abs_dvt_uv"], 0.5, places=9)
        # Nominal -3 uV, +12 uV added, +9 uV shifted, limit 10 uV.
        self.shift_fixture([(0, 0), (2800, 0)], [(1000, 0), (2000, 0)])
        r = self.graded("30", "10")[1]
        self.assertEqual(r["verdict"], "FAIL", r)
        self.assertAlmostEqual(r["metrics"]["shifted_abs_dvt_uv"], 9, places=9)
        r = self.graded("30", "8.9")[1]  # the same shift is out of limit
        self.assertEqual((r["verdict"], r["metrics"]["shifted_unit_dvt_uv"]), ("PASS", 12.0), r)
        self.assert_controls_pass(r)

    def test_shift_control_is_exact_at_the_limit_for_diagonal_and_fractional_pitch(self):
        # Diagonal: A (0,0),(1.2,1.6) um, B (1.4,0.2),(-0.2,1.4) um share one centroid; gradient (3, 4) gives 2.5 uV.
        self.shift_fixture([(0, 0), (1200, 1600)], [(1400, 200), (-200, 1400)],
                           box=((-20, -20, 20, 20), (-5, -30, 5, 30)))
        self.check_shift_limit(("3", "4"), "2.5", "2.499999", 2.5)
        # Rectangles at 0, 1, 2, 3 um (ABBA) with gradient (30, 40): axis (3/5, 4/5), exactly 15 uV.
        self.shift_fixture([(0, 0), (3000, 0)], [(1000, 0), (2000, 0)])
        self.check_shift_limit(("30", "40"), "15", "14.999999", 15.0)
        # Fingers whose channel is a 6 x 12 nm gate crossing with a 4 x 6 nm triangle cut off its upper right
        # corner by a slanted active edge (mirrored for every other finger): the x centroids are 1/3, 100-1/3,
        # 200+1/3 and 300-1/3 DBU (1 nm) off the middle, so the true minimum pitch is 100-2/3 nm and the one-finger
        # shift adds exactly 14.9 uV at 300 mV/mm.
        def triangles(layout, top, ua, ub, db):
            # The active runs past the gate on both sides and the gate past it above and below: a vertical gate.
            for cell, xs in ((ua, (0, 300)), (ub, (100, 200))):
                for x in xs:
                    flip = (lambda u: u) if x in (0, 200) else (lambda u: 6 - u)
                    pts = ((-10, 0), (16, 0), (16, 6), (6, 6), (2, 12), (-10, 12))
                    cell.shapes(layout.layer(*ACTIVE)).insert(db.Polygon([db.Point(x + flip(u), v) for u, v in pts]))
                    cell.shapes(layout.layer(*GATE)).insert(db.Box(x, -3, x + 6, 15))
                place(top, cell)

        self.write_cells(triangles)
        self.check_shift_limit(("300", "0"), "14.9", "14.899999", 14.9)

    def check_shift_limit(self, gradient, limit, below_limit, shift_uv):
        for threshold, verdict in ((limit, "FAIL"), (below_limit, "PASS")):
            with self.subTest(threshold=threshold, gradient=gradient):
                r = self.run_cli("--max-offset-uv", threshold, gradient=gradient)[1]
                self.assertEqual((r["verdict"], r["metrics"]["shifted_unit_dvt_uv"]), (verdict, shift_uv), r)

    def test_perpendicular_gradient_has_no_gate_spacing_so_the_shift_control_is_blind(self):
        # ABBA row at 0, 1, 2, 3 um, all at y = 0: a (0, 15) mV/mm gradient has no spacing along it. The channel
        # height must never stand in for a pitch, whatever it is (2 um and 0.6 um here).
        for height in (2000, 600):
            box = ((-200, -height // 2, 200, height // 2), (-50, -height // 2 - 200, 50, height // 2 + 200))
            self.shift_fixture([(0, 0), (3000, 0)], [(1000, 0), (2000, 0)], box=box)
            code, r = self.run_cli("--max-offset-uv", "10", gradient=("0", "15"))
            self.assertEqual((code, r["verdict"]), (1, "FAIL"), (height, r))
            self.assertFalse(self.control(r)["passed"], height)
            self.assertEqual(self.control(r)["observed"], "NOT_RUN", height)
            self.assertIn("not run", r["summary"])
            self.assertEqual(r["metrics"]["shifted_unit_dvt_uv"], 0.0)
        # The same row with a gradient along it is still credited.
        self.expect("PASS", self.graded("30", "10"))

    def test_a_zero_gradient_does_not_record_an_unexecuted_shift_as_observed(self):
        r = self.expect("FAIL", self.graded("0", "10"))
        control = self.control(r)
        self.assertEqual((control["observed"], control["passed"]), ("NOT_RUN", False))
        self.assertIn("not run", r["summary"])
        self.assertEqual((r["metrics"]["gate_pitch_um"], r["metrics"]["shifted_unit_dvt_uv"]), (0.0, 0.0))
        self.assertTrue(self.control(r, "rotated_orientation_defect")["passed"])

    def test_off_grid_channel_intersection_is_never_snapped_into_a_pass(self):
        # B channels are 20 x 100 nm. An A active edge from (19, 100) to (24, 99) nm is clipped by the gate at
        # x = 20 nm, at y = 99.8 nm: each A channel is 0.1 nm^2 smaller. At 1 nm per DBU that point is off the grid.
        def write(k):  # k database units per nm
            with self.layout("ua", "ub", dbu=0.001 / k) as (layout, top, ua, ub):
                slanted = [(-10, 0), (24, 0), (24, 99), (19, 100), (-10, 100)]
                square = [(-10, 0), (24, 0), (24, 100), (-10, 100)]
                for cell, xs, pts in ((ua, (0, 300), slanted), (ub, (100, 200), square)):
                    for x in xs:
                        poly = db.Polygon([db.Point((px + x) * k, py * k) for px, py in pts])
                        cell.shapes(layout.layer(*ACTIVE)).insert(poly)
                        cell.shapes(layout.layer(*GATE)).insert(db.Box(x * k, -50 * k, (x + 20) * k, 150 * k))
                    place(top, cell)

        write(1)
        self.assert_refused(self.graded("1000", "10"), "between grid points")
        for k in (5, 10):  # the same physical layout on a grid that holds the crossing: the area gap is measured
            write(k)
            roles(self.roles, dbu_um=0.001 / k)
            r = self.expect("FAIL", self.graded("1000", "10"), label=k)
            self.assertLess(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])
            self.assert_controls_pass(r)

    def boxed_abba_roles(self, k):
        roles(self.roles, dbu_um=0.001 / k, device_groups={"A": boxes((0, 3), 1), "B": boxes((1, 2), 1)})

    def abba_row(self, k, draw):
        """Flat ABBA row at 1 um pitch, k database units per nm; draw(top, x, unit, layer, db) adds one unit's shapes
        for unit 'A' or 'B'. Groups are selected by boxes so that no named cell is involved."""
        with self.layout(dbu=0.001 / k) as (layout, top):
            for x, unit in ((0, "A"), (1000, "B"), (2000, "B"), (3000, "A")):
                draw(top, x * k, unit, layout.layer, db)
        self.boxed_abba_roles(k)
        return self.graded()

    def test_box_grouping_refuses_magnified_instances(self):
        # Channels 20 x 100 nm; A instances magnified by 1.001 (area +0.2 %), B at unity. Flattening into integer
        # coordinates would round the magnified shapes, so the audit refuses at every grid instead of passing.
        for k in (1, 1000):
            with self.layout("unit", dbu=0.001 / k) as (layout, top, cell):
                draw_scaled_finger(layout, cell, k)
                for x, mag in ((0, 1.001), (1000, 1), (2000, 1), (3000, 1.001)):
                    top.insert(db.CellInstArray(cell.cell_index(), db.ICplxTrans(mag, 0, False, x * k, 0)))
            self.boxed_abba_roles(k)
            self.assert_refused(self.graded(), "magnification", case=(k,))

    def array_row(self, k, a_end, b_xs, extra=None, layers=(ACTIVE, GATE)):
        """A: two units in one array (pitch 3000 nm rewritten to end at a_end DBU); B: single instances (nm)."""
        with self.layout("unit", dbu=0.001 / k) as (layout, top, cell):
            draw_scaled_finger(layout, cell, k, layers)
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans(), db.Vector(3000 * k, 0), db.Vector(0, 0), 2, 1))
            for x in b_xs:
                place(top, cell, x * k, 0)
            if extra:
                extra(layout, top, db)
        move_array_end(self.gds, a_end)
        roles(self.roles, dbu_um=0.001 / k, device_groups={"A": boxes((0, 3.0005), 1), "B": boxes((1, 2.001), 1)},
              active=list(layers[0]), gate=list(layers[1]))

    def check_off_grid_array(self, layers=(ACTIVE, GATE), *, label=None):
        self.array_row(1, 6001, (1000, 2001), layers=layers)
        self.assert_refused(self.graded("100", "0.01"), "Array pitch", case=() if label is None else (label,))
        self.array_row(2, 12002, (1000, 2001), layers=layers)  # 0.5 nm per DBU holds the pitch
        r = self.expect("FAIL", self.graded("100", "0.01"), label=label)
        self.assertAlmostEqual(r["metrics"]["dvt_uv"], -0.025, places=9)
        return r

    def test_off_grid_array_pitch_is_refused_not_rounded(self):
        # A sits at 0 and 3000.5 nm (centroid 1500.25), B at 1000 and 2001 nm (1500.5): -0.025 uV at 100 mV/mm.
        # A 1 nm grid cannot hold the array pitch and KLayout would move the second unit to 3001 nm (a false PASS).
        self.assert_controls_pass(self.check_off_grid_array())

    def test_off_grid_array_is_refused_on_layers_above_32767(self):
        # GDSII layer and datatype values are unsigned 16-bit integers.
        for layers in (((40000, 7), (40001, 13)), ((99, 40000), (100, 40001)), ((65535, 65535), (65534, 65534))):
            self.check_off_grid_array(layers, label=layers)

    def tag_first_sref(self, strans, mag=None, angle=None):
        """Append raw STRANS (and MAG, ANGLE as GDSII reals) records to the first SREF, which carries a B channel."""
        data, at = self.gds.read_bytes(), 0
        while True:  # walk the records to the first SNAME that follows an SREF
            size, kind = struct.unpack_from(">HB", data, at)
            if kind == 10:
                break
            at += size
        at += struct.unpack_from(">H", data, at)[0]  # past SREF
        at += struct.unpack_from(">H", data, at)[0]  # past SNAME
        extra = struct.pack(">HBBH", 6, 0x1A, 1, strans)
        if mag is not None:
            extra += struct.pack(">HBB", 12, 0x1B, 5) + bytes([0x41]) + round(mag * 2**52).to_bytes(7, "big")
        if angle is not None:
            extra += struct.pack(">HBB", 12, 0x1C, 5) + real8(angle)
        self.gds.write_bytes(data[:at] + extra + data[at:])

    def test_relative_angle_must_be_an_exact_multiple_of_90_degrees(self):
        # KLayout rounds ANGLE = 1e-8 to 0.0; a unit far from the origin turns that into an over-limit offset.
        for angle in (1e-8, 2.0**-30, 89.99999999, 90.00000001):
            self.array_row(1, 6000, (1000, 2000))
            self.tag_first_sref(0x0000, angle=angle)
            self.assert_refused(self.graded(), "ANGLE", case=(angle,))
        self.assertEqual(audit._unsafe_reference({"array": False, "angle": audit._real8(real8(90.0))}), None)
        self.assertEqual(audit._unsafe_reference({"array": False, "angle": audit._real8(real8(270.0))}), None)
        self.assertIn("ANGLE", audit._unsafe_reference({"array": False, "angle": None}))

    def test_perpendicular_gates_with_equal_intersections_fail_the_orientation_check(self):
        # The intersections measure 100 x 200 nm even when their gates are perpendicular.
        vertical = [(ACTIVE, (-200, -100, 200, 100)), (GATE, (-50, -150, 50, 150))]
        horizontal = [(ACTIVE, (-50, -200, 50, 200)), (GATE, (-150, -100, 150, 100))]
        self.assert_oriented(self.units(vertical, vertical))
        r = self.assert_misoriented(self.units(vertical, horizontal))
        self.assertEqual(r["metrics"]["dvt_uv"], 0)
        self.assertIn("orientation", r["summary"])
        # Straps and extensions beyond the active area do not change the orientation.
        strap = [(1100, -20, 1900, 20), (1100, 50, 1150, 600)]
        self.assert_misoriented(self.units(vertical, horizontal, routing=strap))
        self.oriented_with_controls(self.units(vertical, vertical, routing=[(850, 120, 2150, 160)]))

    @staticmethod
    def place_abba(layout, top):
        for name, x in (("ua", 0), ("ub", 1000), ("ub", 2000), ("ua", 3000)):
            place(top, layout.cell(name), x, 0)

    def units(self, a_shapes, b_shapes, *, routing=()):
        """Cells ua and ub drawn from (layer, box or point list) lists in nm, placed as A B B A at 1 um pitch."""
        with self.layout() as (layout, top):
            for name, shapes in (("ua", a_shapes), ("ub", b_shapes)):
                cell = layout.create_cell(name)
                for layer, box in shapes:
                    shape = (db.Box(*box) if len(box) == 4 and type(box[0]) is int
                             else db.Polygon([db.Point(*q) for q in box]))
                    cell.shapes(layout.layer(*layer)).insert(shape)
            self.place_abba(layout, top)
            draw_finger(layout, top, ((GATE, box) for box in routing))
        return self.graded()

    def test_a_gate_that_bends_inside_the_active_is_never_oriented(self):
        # B: a vertical poly bar with a horizontal arm, both crossing the active, so the channel is bent.
        straight = [(ACTIVE, (-200, -71, 200, 71)), (GATE, (-50, -100, 50, 100))]  # 100 x 142 nm channel
        bent = [(ACTIVE, (-100, -100, 80, 120)), (GATE, (-50, 0, 50, 160)), (GATE, (0, -20, 150, 20))]
        r = self.assert_misoriented(self.units(straight, bent))
        self.assertEqual(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])
        self.assertIn("orientation", r["summary"])
        self.assert_misoriented(self.units(bent, bent))  # bent: undetermined even with identical fingers
        # L: the gate enters the active at the bottom and leaves through a notch on the right.
        l_shape = [(ACTIVE, (-100, -100, 80, 100)), (ACTIVE, (80, -60, 160, -20)), (ACTIVE, (80, 20, 160, 60)),
                   (GATE, (-50, -160, 50, 0)), (GATE, (-50, -50, 150, 50))]
        # Z: two 90-degree bends inside a rectangular active.
        z_shape = [(ACTIVE, (-220, -100, 220, 100)), (GATE, (-100, -160, -60, 20)), (GATE, (-100, -20, 100, 20)),
                   (GATE, (60, -20, 100, 160))]
        for name, shape in (("L", l_shape), ("Z", z_shape)):
            for pair in ((shape, shape), (straight, shape)):
                self.assertIn("orientation", self.assert_misoriented(self.units(*pair), name)["summary"])

    def test_a_step_in_the_diffusion_does_not_bend_a_straight_gate(self):
        # Active top at +100 nm left of x = 0 and +90 nm right of it, under a straight vertical gate.
        stepped = [(ACTIVE, (-200, -100, 0, 100)), (ACTIVE, (0, -100, 200, 90)), (GATE, (-50, -150, 50, 150))]
        self.oriented_with_controls(self.units(stepped, stepped))
        turned = [(layer, (y1, x1, y2, x2)) for layer, (x1, y1, x2, y2) in stepped]  # the same unit with a horizontal gate
        r = self.assert_misoriented(self.units(stepped, turned))
        self.assertEqual(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])

    def test_poly_outside_the_active_never_decides_the_orientation(self):
        # Stepped diffusion with a poly narrowing 20 nm above its top, clear of the diffusion.
        stepped = [(ACTIVE, (-200, -100, 0, 100)), (ACTIVE, (0, -100, 200, 50)),
                   (GATE, (-50, -150, 30, 150)), (GATE, (30, -150, 50, 70))]
        self.oriented_with_controls(self.units(stepped, stepped))

    def test_a_sloped_diffusion_edge_is_never_clipped_by_the_query_window(self):
        # The sloped edge crosses the window box (the channel's box grown by 1 nm) at x = 100.5 nm; clipping rounded
        # that vertex and cut a sliver out of the channel's gate-only boundary. Both reflected rows are oriented.
        gate = [(GATE, (-100, -100, 100, 3000))]
        points = [(-200, 0), (200, 0), (200, 1400), (-200, 600)]
        active, bar = (db.Region(db.Polygon([db.Point(*q) for q in points])), db.Region(db.Box(-100, -100, 100, 3000)))
        near = audit._window(next((active & bar).each()), (audit._index(bar), audit._index(active)))
        self.assertEqual([r.area() for r in near], [bar.area(), active.area()])  # whole polygons, none clipped
        for top in ([(-200, 0), (200, 0), (200, 1400), (-200, 600)],  # y = 1000 + 2x
                    [(-200, 0), (200, 0), (200, 800), (-200, 1600)]):  # y = 1200 - 2x
            self.oriented_with_controls(self.units([(ACTIVE, top)] + gate, [(ACTIVE, top)] + gate), top)

    def test_poly_outside_the_active_touching_the_source_drain_side_keeps_the_orientation(self):
        # B: a poly extension (-80, 20)-(-50, 80) in a hole of the active touches the gate's exposed left side. The
        # side line x = -50 holds source/drain on both sides of it; only those segments are classified.
        straight = [(ACTIVE, (-200, -100, 200, 100)), (GATE, (-50, -150, 50, 150))]
        around = ((-200, -100, -80, 100), (-80, -100, -50, 20), (-80, 80, -50, 100), (-50, -100, 200, 100))
        holed = [(ACTIVE, box) for box in around] + [(GATE, (-50, -150, 50, 150)), (GATE, (-80, 20, -50, 80))]
        r = self.assert_oriented(self.units(straight, holed))
        self.assertEqual(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])
        self.assert_controls_pass(r)

    def test_the_shift_control_translates_the_channel_polygon_and_measures_it_again(self):
        dbu = CHANNEL_DBU
        # A at 0 and 3 um, B at 1 and 2 um: the outermost A moves out by a pitch and keeps clear of every box.
        groups = channel_groups()
        for shift in ((Fraction(1), Fraction(0)), (Fraction(1, 3), Fraction(0))):
            moved = audit._moved(groups, shift, dbu)
            old, new = groups["A"][1], moved["A"][1]
            self.assertEqual((moved["A"][0], moved["B"]), (groups["A"][0], groups["B"]))
            self.assertIsNone(new.shape)  # the integer polygon was not kept as a stale stand-in
            self.assertEqual((new.x - old.x, new.y - old.y, new.area), (shift[0], 0, old.area))
            points = audit._rings(old.shape[0], (shift[0] / dbu, 0))[0]  # the translated polygon itself
            self.assertEqual(sorted(p[0] for p in points), [3000 - 50 + shift[0] / dbu] * 2 + [3000 + 50 + shift[0] / dbu] * 2)
            self.assertEqual(sum(p[0] for p in points) * dbu / 4, new.x)  # centroid of the translated rectangle
        # A at 0 and 1 um, B at 2 and 3 um: no group-A channel has a free +1 pitch destination. The shift never
        # reverses direction and never moves a group-B channel, so nothing moves.
        groups = channel_groups((0, 1000), (2000, 3000))
        self.assertIsNone(audit._moved(groups, (Fraction(1), Fraction(0)), dbu))
        # With no group-A move that stays clear of the other channels the shift is not run, never recorded as seen.
        with mock.patch.object(audit, "_moved", return_value=None):
            r = self.run_cli()[1]
        control = self.control(r)
        self.assertEqual((control["observed"], control["passed"], r["verdict"]), ("NOT_RUN", False, "FAIL"))

    def test_the_translated_channel_keeps_its_measured_orientation(self):
        from dataclasses import replace
        dbu = CHANNEL_DBU
        for turn in (-1, 1):
            a0, a1, b0, b1 = (replace(channel(x, dbu), turn=turn) for x in (0, 3000, 1000, 2000))
            moved = audit._moved({"A": [a0, a1], "B": [b0, b1]}, (Fraction(1), Fraction(0)), dbu)
            self.assertEqual((moved["A"][1].x, moved["A"][1].turn), (Fraction(3, 1) + 1, turn))
            reasons, metrics, _ = audit._evaluate(moved, (75.0, 0.0), 10.0)
            self.assertEqual(metrics["orientation_ok"], 1)
            self.assertFalse(any("orientation" in r for r in reasons), reasons)

    def test_the_shift_only_moves_group_a_forward_and_checks_every_extracted_channel(self):
        dbu = CHANNEL_DBU
        groups = channel_groups()
        self.assertEqual(audit._moved(groups, (Fraction(1), Fraction(0)), dbu)["A"][1].x, 4)
        # An unselected fifth finger at 4 um sits in the destination: the move is refused, and so is the move of
        # the other A channel (it meets B). Another unselected channel clear of the destination changes nothing.
        shift, selected = (Fraction(1), Fraction(0)), [*groups["A"], *groups["B"]]
        self.assertIsNone(audit._moved(groups, shift, dbu, [*selected, channel(4000, dbu)]))
        far = channel(4500, dbu)
        self.assertEqual(audit._moved(groups, shift, dbu, [*selected, far])["A"][1].x, 4)

    def unselected_row(self, a_slots, b_slots, others):
        """Fingers at 1 um slots: A and B in cells ua and ub, the others (unselected) in a cell outside both groups."""
        def build(layout, top, ua, ub, db):
            spare = layout.create_cell("spare")
            for cell, slots in ((ua, a_slots), (ub, b_slots), (spare, others)):
                for slot in slots:
                    finger(layout, cell, 1000 * slot, 0)
                place(top, cell)
        self.write_cells(build)

    def control(self, r, name="shifted_unit_offset"):
        return next(c for c in r["negative_controls"] if c["control_id"] == name)

    def test_the_shift_does_not_land_on_an_unselected_finger(self):
        # ABBA at slots 0-3 with an unselected finger at 4 um (and one at -1 um): the only free-looking A move
        # (3 -> 4) lands on the unselected finger, the other meets B, so the control is not run.
        self.unselected_row((0, 3), (1, 2), (-1, 4))
        code, r = self.graded()
        self.assertEqual((code, r["verdict"], self.control(r)["observed"], self.control(r)["passed"]),
                         (1, "FAIL", "NOT_RUN", False), r)
        self.assertEqual((r["metrics"]["gate_pitch_um"], r["metrics"]["shifted_unit_dvt_uv"]), (1.0, 0.0))
        # Without the finger at 4 um the same A channel does shift into the free slot.
        self.unselected_row((0, 3), (1, 2), (-1,))
        code, r = self.graded()
        self.assertEqual((code, r["verdict"], r["metrics"]["shifted_unit_dvt_uv"]), (0, "PASS", 50.0), r)

    def abba_with_spare(self, shapes):
        """ABBA at x = 0..3 um (100 x 2000 nm channels centred on y = 0) plus an unselected cell drawing `shapes`.

        Each shape is a list of (x, y) nm vertices drawn on both layers, so it is its own channel polygon.
        """
        def build(layout, top, ua, ub, db):
            spare = layout.create_cell("spare")
            for cell, slots in ((ua, (0, 3)), (ub, (1, 2))):
                for slot in slots:
                    finger(layout, cell, 1000 * slot, 0)
                place(top, cell)
            for points in shapes:
                for layer in (ACTIVE, GATE):
                    spare.shapes(layout.layer(*layer)).insert(db.Polygon([db.Point(*p) for p in points]))
            place(top, spare)
        self.write_cells(build)

    def shifted(self):
        r = self.graded()[1]
        return self.control(r)["observed"], self.control(r)["passed"], r["metrics"]["shifted_unit_dvt_uv"]

    @staticmethod
    def box(x0, y0, x1, y1):
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    def test_a_destination_touching_an_unselected_channel_is_blocked_but_a_gap_is_not(self):
        # An edge shared with the translated channel blocks the shift. A 1 nm gap does not.
        for bottom, top, expected in ((1000, 3000, ("NOT_RUN", False, 0.0)), (1001, 3001, ("FAIL", True, 50.0))):
            with self.subTest(bottom=bottom):
                self.abba_with_spare([self.box(3950, bottom, 4050, top)])
                self.assertEqual(self.shifted(), expected)
        for bottom, top in ((1000, 3000), (-500, 500)):  # a shared corner or side also counts
            with self.subTest(bottom=bottom):
                self.abba_with_spare([self.box(4050, bottom, 4150, top)])
                self.assertEqual(self.shifted()[0], "NOT_RUN")

    def test_disjoint_slanted_and_stepped_neighbours_with_overlapping_boxes_do_not_block_the_shift(self):
        # The translated channel covers x = 3950..4050, y = -1000..1000. Both obstacles have bounding boxes that
        # overlap it but no point in common with it.
        self.abba_with_spare([[(4030, 1050), (4130, 850), (4130, 950), (4030, 1150)]])
        self.assertEqual(self.shifted(), ("FAIL", True, 50.0))
        self.abba_with_spare([self.box(4000, 1150, 4300, 1250), self.box(4190, 950, 4300, 1150)])
        self.assertEqual(self.shifted(), ("FAIL", True, 50.0))

    def test_exact_polygon_contact_handles_holes_containment_and_fractional_moves(self):
        def rings(points, move=(0, 0)):
            return audit._rings(db.Polygon([db.Point(*p) for p in points]), move)

        outer, square = self.box(0, 0, 1000, 1000), self.box(400, 400, 600, 600)
        self.assertTrue(audit._polygons_meet(rings(square), rings(outer)))  # one inside the other
        self.assertTrue(audit._polygons_meet(rings(outer), rings(square)))
        holed = db.Polygon([db.Point(*p) for p in outer])
        holed.insert_hole([db.Point(*p) for p in self.box(200, 200, 800, 800)])
        self.assertFalse(audit._polygons_meet(audit._rings(holed), rings(square)))  # inside the hole
        self.assertTrue(audit._polygons_meet(audit._rings(holed), rings(self.box(100, 100, 300, 300))))
        # The gap of one fractional DBU is not rounded away.
        self.assertFalse(audit._polygons_meet(rings(outer), rings(self.box(1000, 0, 1100, 1000), (Fraction(1, 3), 0))))
        self.assertTrue(audit._polygons_meet(rings(outer), rings(self.box(1000, 0, 1100, 1000), (Fraction(-1, 3), 0))))
        self.assertTrue(audit._polygons_meet(rings(self.box(0, 0, 100, 0 + 100)), rings(self.box(100, 100, 200, 200))))

    def test_blocked_shift_destinations_are_not_run(self):
        # BAAB blocks A with A and B. DABBAD blocks A with a dummy or B.
        for a, b, dummies in (((1, 2), (0, 3), ()), ((1, 4), (2, 3), (0, 5))):
            with self.subTest(dummies=dummies):
                self.unselected_row(a, b, dummies)
                code, r = self.graded()
                control = self.control(r)
                self.assertEqual((code, r["verdict"], control["observed"], control["passed"]),
                                 (1, "FAIL", "NOT_RUN", False), r)

    def test_blocked_shift_explains_the_occupied_destinations_not_the_gradient(self):
        self.unselected_row((1, 2), (0, 3), ())
        r = self.graded()[1]
        self.assertGreater(r["metrics"]["gate_pitch_um"], 0)
        self.assertIn("not run, all +1 pitch group-A shift destinations are occupied by existing channels",
                      r["summary"])
        self.assertNotIn("no gate spacing", r["summary"])
        self.assertTrue(any("Leave one gate pitch free" in lever for lever in r["levers"]), r["levers"])
        self.assertFalse(any("Declare a gradient" in lever for lever in r["levers"]), r["levers"])
        # A zero gradient has no spacing at all, and keeps the gradient advice.
        r = self.graded("0", "10")[1]
        self.assertIn("no gate spacing along the gradient to shift by", r["summary"])
        self.assertNotIn("occupied by existing channels", r["summary"])
        self.assertTrue(any("Declare a gradient" in lever for lever in r["levers"]), r["levers"])

    def test_an_interior_group_a_channel_shifts_when_the_outer_moves_are_blocked(self):
        # A at slots 1, 3, 7, 10 and B at 0, 4, 6, 11: A at 10 meets B at 11; the next A (7) has a free slot at 8.
        # Moving one A channel by 1 um moves the A centroid by 0.25 um: 25 uV at 100 mV/mm.
        self.unselected_row((1, 3, 7, 10), (0, 4, 6, 11), ())
        r = self.expect("PASS", self.graded())
        self.assertEqual((self.control(r)["observed"], self.control(r)["passed"]), ("FAIL", True))
        self.assertEqual(r["metrics"]["shifted_unit_dvt_uv"], 25.0)
        groups = {"A": [channel(1000 * s, Fraction(1, 1000)) for s in (1, 3, 7, 10)],
                  "B": [channel(1000 * s, Fraction(1, 1000)) for s in (0, 4, 6, 11)]}
        moved = audit._moved(groups, (Fraction(1), Fraction(0)), Fraction(1, 1000))
        self.assertEqual([c.x for c in moved["A"]], [1, 3, 8, 10])
        self.assertEqual(moved["B"], groups["B"])

    def test_partitions_name_the_same_candidates_with_one_set_per_assignment(self):
        self.assertEqual(audit._partitions(6), ["A=[0-2] B=[3-5]", "A=[0-1,3] B=[2,4-5]", "A=[0-1,4] B=[2-3,5]",
                                                "A=[0-1,5] B=[2-4]", "A=[0,2-3] B=[1,4-5]", "A=[0,2,4] B=[1,3,5]"])
        self.assertEqual(audit._partitions(2), ["A=[0] B=[1]"])
        self.assertEqual(len(audit._partitions(2000)), audit.MAX_CANDIDATES)

    def flush_row(self, low, high, by_boxes):
        """Flush ABBA channels (the gate ends with the active) spanning y = low..high nm in cells ua and ub."""
        with self.layout() as (layout, top):
            for name in ("ua", "ub"):
                cell = layout.create_cell(name)
                cell.shapes(layout.layer(*ACTIVE)).insert(db.Box(-200, low, 200, high))
                cell.shapes(layout.layer(*GATE)).insert(db.Box(-50, low, 50, high))
            self.place_abba(layout, top)
        lo, hi = low / 1000 - 1, high / 1000 + 1
        if by_boxes:
            roles(self.roles, device_groups={"A": [[-1, lo, 0.5, hi], [2.5, lo, 3.5, hi]], "B": [[0.5, lo, 2.5, hi]]})

    def test_channels_at_the_signed_32_bit_limits_are_measured_exactly(self):
        for low, high in ((-(1 << 31), -(1 << 31) + 200), ((1 << 31) - 201, (1 << 31) - 1)):
            for by_boxes in (False, True):
                if not by_boxes:
                    roles(self.roles)
                self.flush_row(low, high, by_boxes)
                code, r = self.run_cli()
                m = r["metrics"]
                self.assertEqual((code, r["verdict"], m["orientation_ok"]), (0, "PASS", 1), (low, by_boxes, r))
                self.assertEqual((m["dx_um"], m["dy_um"], m["dvt_uv"]), (0, 0, 0))
                self.assertEqual(m["cy_a_um"], (low + high) / 2000)  # exact: far above the float resolution of 1 nm
                self.assert_controls_pass(r)

    def test_a_layout_without_an_interior_frame_is_refused(self):
        self.flush_row(-(1 << 31), -(1 << 31) + 200, False)
        layout = self.read_layout()
        layout.cell("ua").shapes(layout.layer(*ACTIVE)).insert(db.Box(-200, (1 << 31) - 201, 200, (1 << 31) - 1))
        layout.write(str(self.gds))
        self.assert_refused(self.run_cli(), "2**31")

    def test_unselected_channels_cost_nothing_per_selected_pair(self):
        import time
        for by_boxes in (False, True):
            self.flush_row(-1000, 1000, False)
            layout = self.read_layout()
            top, leaf = layout.cell("top"), layout.create_cell("f")  # 51 x 60 disjoint channels away from the pair
            finger(layout, leaf)
            top.insert(db.CellInstArray(leaf.cell_index(), db.Trans(0, 20000), db.Vector(1000, 0), db.Vector(0, 5000), 51, 60))
            layout.write(str(self.gds))
            if by_boxes:
                roles(self.roles, device_groups={"A": [[-1, -2, 0.5, 2], [2.5, -2, 3.5, 2]], "B": [[0.5, -2, 2.5, 2]]})
            start = time.monotonic()
            self.expect("PASS", self.run_cli())
            self.assertLess(time.monotonic() - start, 5, by_boxes)

    def test_flush_gates_are_oriented_by_their_source_drain_sides(self):
        def flush(vertical, gate_end=50):  # 400 x 200 active; 100 x 200 gate with no overhang past the active
            if vertical:
                return [(ACTIVE, (-200, -100, 200, 100)), (GATE, (-50, -100, gate_end, 100))]
            return [(ACTIVE, (-100, -200, 100, 200)), (GATE, (-100, -50, 100, 50))]

        self.oriented_with_controls(self.units(flush(True), flush(True)))
        r = self.assert_misoriented(self.units(flush(True), flush(False)))  # equal channel size, crossed gates
        self.assertEqual(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])
        # Source and drain on one side only (the gate ends at the right edge of the active): no determinable axis.
        one_sided = [(ACTIVE, (-200, -100, 50, 100)), (GATE, (-50, -100, 50, 100))]
        self.assertIn("cannot be determined", self.assert_misoriented(self.units(one_sided, one_sided))["summary"])
        # The same with the poly running past the active at both ends (overhang): still one-sided.
        lopsided = [(ACTIVE, (-200, -100, 50, 100)), (GATE, (-50, -160, 50, 160))]
        both = [(ACTIVE, (-200, -100, 200, 100)), (GATE, (-50, -160, 50, 160))]
        self.assertIn("cannot be determined", self.assert_misoriented(self.units(both, lopsided))["summary"])
        self.assert_oriented(self.units(both, both))  # diffusion on both sides: oriented with the same overhang

    def test_composed_placements_outside_the_32_bit_range_are_refused(self):
        def write(hop, edge=None):  # A holds 0, 3000 and a fifth finger through two nested hops of `hop` DBU each
            with self.layout("leaf", "pa", "pb", "h1", "h2") as (layout, top, leaf, pa, pb, h1, h2):
                finger(layout, leaf)
                for parent, xs in ((pa, (0, 3000)), (pb, (1000, 2000))):
                    place_group(top, parent, leaf, xs)
                place(h2, leaf)
                place(h1, h2, hop, 0)
                place(pa, h1, hop, 0)
                if edge:  # a single placement whose shape corner lies beyond the range
                    place(pa, leaf, edge, 0)

        roles(self.roles, device_groups=NAMED)
        write(2147482148)  # 2 * 2147482148 = 2**32 - 3000: a 32-bit flatten would wrap it to a fifth finger at -3000
        self.assert_refused(self.run_cli(), "32-bit")
        write(2250)  # the same hierarchy in range: the fifth finger at 4500 nm is counted, and A is unequal to B
        code, r = self.run_cli()
        self.assertEqual((code, r["verdict"], r["metrics"]["n_fingers_a"]), (1, "FAIL", 3), r)
        write(0, edge=2147483600)  # placement in range, bounding-box corner at 2147483800 > 2**31 - 1
        self.assert_refused(self.run_cli(), "32-bit")

    def leaf_row(self, hops=(), pitch=None, grid=(3, 3)):
        """Groups pa and pb. Row: A at local x -4000, -1000 and B at -3000, -2000 below nested placements `hops`.
        With `pitch`: A is one array of `grid` columns and rows, B repeats its nine origins (5 um higher) as plain references."""
        with self.layout("leaf", "pa", "pb") as (layout, top, leaf, pa, pb):
            row = top if pitch else layout.create_cell("row")
            finger(layout, leaf)
            if pitch:
                pa.insert(db.CellInstArray(leaf.cell_index(), db.Trans(), db.Vector(pitch, 0),
                                           db.Vector(pitch, 100000), *grid))
                for i, j in ((i, j) for i in range(grid[0]) for j in range(grid[1])):
                    place(pb, leaf, pitch * (i + j), 100000 * j + 5000)
            else:
                for parent, xs in ((pa, (-4000, -1000)), (pb, (-3000, -2000))):
                    place_row(parent, leaf, xs)
                parent = top
                for k, hop in enumerate(hops[:-1]):  # wrappers placed one inside the other, then the row
                    wrapper = layout.create_cell(f"w{k}")
                    place(parent, wrapper, hop, 0)
                    parent = wrapper
                place(parent, row, hops[-1], 0)
            for cell in (pa, pb):
                place(row, cell, 0, 0)

    def test_array_endpoints_and_element_origins_outside_32_bits_are_refused(self):
        roles(self.roles, device_groups=NAMED)
        low = -2147463648  # a column endpoint 4294946296 DBU away: the importer subtracts it in 32 bits
        self.leaf_row(pitch=3000, grid=(2, 1))
        set_array_xy(self.gds, (low, 0, 2147482648, 0, low, 0))
        self.assert_refused(self.run_cli(), "32-bit")
        for pitch, verdict in ((600_000_000, "UNSUPPORTED"), (500_000_000, "PASS")):
            self.leaf_row(pitch=pitch)  # the endpoints fit; the last element origin is 4 * pitch in x
            code, r = self.run_cli()
            self.assertEqual((code, r["verdict"]), (2 if verdict == "UNSUPPORTED" else 0, verdict), (pitch, r))
            if verdict == "PASS":
                self.assertEqual((r["metrics"]["n_fingers_a"], r["metrics"]["dvt_uv"]), (9, 0), r)
            else:
                self.assertIn("32-bit", r["summary"])

    def test_a_translation_at_the_signed_upper_limit_is_not_refused(self):
        h = 2147483647
        roles(self.roles, device_groups=NAMED)
        for hops in ((h,), (h, 7 - h)):  # single placement at the limit; nested hops that compose to 7
            self.leaf_row(hops)
            code, r = self.run_cli()
            self.assertEqual((code, r["verdict"], r["metrics"]["dx_um"], r["metrics"]["dvt_uv"]), (0, "PASS", 0, 0), (hops, r))
        self.leaf_row((h, 7))  # composes to 2**31 + 6: out of range
        self.assert_refused(self.run_cli(), "32-bit")

    def check_duplicate_finger(self, write, *args):
        for mode in MODES:
            roles(self.roles, **mode)
            label = (*args, mode) if args else mode
            write(*args, (0, 3000))
            self.check_verdict("PASS", self.run_cli(), label)
            write(*args, (0, 0, 3000))
            self.assert_refused(self.run_cli(), "share channel area", case=(*args, mode))

    def test_duplicate_placements_are_found_when_the_gate_is_in_a_child_cell(self):
        def write(a_xs):  # finger cell fa holds the active; its identity-placed child fg holds the poly
            with self.layout("fa", "fg", "pa", "pb") as (layout, top, fa, fg, pa, pb):
                fa.shapes(layout.layer(*ACTIVE)).insert(db.Box(-200, -1000, 200, 1000))
                fg.shapes(layout.layer(*GATE)).insert(db.Box(-50, -1200, 50, 1200))
                place(fa, fg)
                for parent, xs in ((pa, a_xs), (pb, (1000, 2000))):
                    place_group(top, parent, fa, xs)

        self.check_duplicate_finger(write)

    def test_coincident_placements_over_a_parent_drawn_layer_are_refused(self):
        shape = {ACTIVE: (-200, -1000, 200, 1000), GATE: (-50, -1200, 50, 1200)}
        def write(drawn, a_xs):  # each group parent draws `drawn` once per finger; its child kid draws the other layer
            other = ACTIVE if drawn == GATE else GATE
            with self.layout("kid", "pa", "pb") as (layout, top, kid, pa, pb):
                kid.shapes(layout.layer(*other)).insert(db.Box(*shape[other]))
                for parent, drawn_xs, kid_xs in ((pa, (0, 3000), a_xs), (pb, (1000, 2000), (1000, 2000))):
                    for x in drawn_xs:
                        parent.shapes(layout.layer(*drawn)).insert(db.Box(*shape[drawn]).moved(x, 0))
                    place_group(top, parent, kid, kid_xs)

        for drawn in (ACTIVE, GATE):  # the parent draws the active (child poly) or the poly (child active)
            self.check_duplicate_finger(write, drawn)

    def test_placement_multiplicity_survives_nesting_and_direct_shapes(self):
        box = {ACTIVE: (-200, -1000, 200, 1000), GATE: (-50, -1200, 50, 1200)}
        def put(cell, layout, layer, xs):
            for x in xs:
                cell.shapes(layout.layer(*layer)).insert(db.Box(*box[layer]).moved(x, 0))

        def nested(layout, top, parents, a_gates):  # parents draw the active; their gates sit two cells down
            gate = layout.create_cell("g")
            put(gate, layout, GATE, (0,))
            for parent, drawn, gates in ((parents[0], (0, 3000), a_gates), (parents[1], (1000, 2000), (1000, 2000))):
                holder = layout.create_cell(f"holder_{parent.name}")  # gate-only child holding the gate references
                put(parent, layout, ACTIVE, drawn)
                place_group(parent, holder, gate, gates)

        def direct(layout, top, parents, a_extra):  # parents draw both masks; a child adds a second poly (clean: far away)
            kid = layout.create_cell("kid")
            put(kid, layout, GATE, (0,))
            for parent, drawn in ((parents[0], (0, 3000)), (parents[1], (1000, 2000))):
                put(parent, layout, ACTIVE, drawn)
                put(parent, layout, GATE, drawn)
            for x in a_extra:
                parents[0].insert(db.CellInstArray(kid.cell_index(), db.Trans(x, 0)))

        for build, clean, duplicate in ((nested, (0, 3000), (0, 0, 3000)), (direct, (20000,), (0,))):
            for mode in MODES:
                for extra, verdict in ((clean, "PASS"), (duplicate, "UNSUPPORTED")):
                    with self.layout("pa", "pb") as (layout, top, pa, pb):
                        build(layout, top, (pa, pb), extra)
                        for parent in (pa, pb):
                            place(top, parent)
                    roles(self.roles, **mode)
                    code, r = self.run_cli()
                    self.assertEqual(r["verdict"], verdict, (build.__name__, mode, extra, r["summary"]))
                    if verdict == "UNSUPPORTED":
                        self.assertEqual(code, 2)
                        self.assertIn("share channel area", r["summary"])

    def test_shift_control_is_credited_only_when_the_evaluator_flags_the_offset(self):
        self.expect("PASS", self.run_cli())
        real = audit._evaluate
        def blind(*args):  # the production evaluator with its offset failure suppressed
            reasons, metrics, dvt = real(*args)
            return [reason for reason in reasons if "dVt" not in reason], metrics, dvt

        with mock.patch.object(audit, "_evaluate", blind):
            code, r = self.run_cli()
        shifted = self.control(r)
        self.assertEqual((code, r["verdict"], shifted["observed"], shifted["passed"]), (1, "FAIL", "PASS", False), r)
        self.assertIn("shifted_unit_offset", r["summary"])

    def test_a_selected_cell_without_a_definition_is_refused(self):
        synthetic(self.gds)
        data, out, name = self.gds.read_bytes(), bytearray(), None
        for at, size, kind in self.records(data):  # add an SREF to a structure the file never defines
            if kind == 7 and name == b"top\0":
                out += struct.pack(">HBB", 4, 0x0A, 0) + struct.pack(">HBB", 12, 0x12, 6) + b"extra\0\0\0"
                out += struct.pack(">HBBii", 12, 0x10, 3, 6000, 0) + struct.pack(">HBB", 4, 0x11, 0)
            if kind == 6:
                name = data[at + 4:at + size]
            out += data[at:at + size]
        self.gds.write_bytes(bytes(out))
        roles(self.roles, device_groups={"A": ["ua", "extra"], "B": ["ub"]})
        r = self.assert_refused(self.graded(), "no definition")
        control, = r["negative_controls"]  # the refusal came before an empty gate layer could be evaluated
        self.assertEqual((control["control_id"], control["passed"]), ("empty_layer_refusal", False))

    def test_coinciding_instances_never_merge_inside_a_group(self):
        def write(a_xs, b_xs):  # parents pa and pb each place the same leaf finger; the top places the parents
            with self.layout("leaf") as (layout, top, leaf):
                finger(layout, leaf)
                for name, xs in (("pa", a_xs), ("pb", b_xs)):
                    place_group(top, layout.create_cell(name), leaf, xs)

        roles(self.roles, device_groups=NAMED)
        write((0, 3000), (1000, 2000))
        self.check_verdict("PASS", self.run_cli())
        for a_xs, b_xs in (((0, 0, 3000), (1000, 2000)), ((0, 3000), (1000, 1000, 2000)), ((0, 3000), (1000, 1050))):
            write(a_xs, b_xs)  # parent-cell selection: the instances sit under one parent each
            r = self.run_cli()[1]
            self.assertEqual(r["verdict"], "UNSUPPORTED", (a_xs, b_xs))
            self.assertIn("share channel area", r["summary"])
        # Flat hierarchy with box selectors: a coinciding placement must not merge into one channel either.
        roles(self.roles, device_groups={"A": boxes((0, 3)), "B": boxes((1, 2))})
        for a_xs in ((0, 3000), (0, 0, 3000)):
            with self.layout("leaf") as (layout, top, leaf):
                finger(layout, leaf)
                place_row(top, leaf, (*a_xs, 1000, 2000))
            r = self.run_cli()[1]
            self.assertEqual(r["verdict"], "PASS" if len(a_xs) == 2 else "UNSUPPORTED", (a_xs, r))

    def test_only_a_complete_gdsii_snapshot_is_read(self):
        data = self.gds.read_bytes()
        options = db.SaveLayoutOptions()
        options.format = "OASIS"
        self.read_layout().write(str(self.gds), options)  # OASIS content under a .gds name
        self.assertTrue(self.gds.read_bytes().startswith(b"%SEMI-OASIS"))
        self.assert_refused(self.run_cli(), "GDSII")
        padded = data + bytes(-len(data) % 2048)  # GDSII block padding: zero bytes after ENDLIB are allowed
        self.assertEqual((len(padded) % 2048, padded != data), (0, True))
        self.gds.write_bytes(padded)
        self.check_verdict("PASS", self.run_cli())
        for broken in (data[:-4], data + b"\1", padded[:-1] + b"\1", data + b"\0\0\0\0" + data, data + data,
                       data[:6] + data[6:10] + data[12:], b"", data[4:]):
            self.gds.write_bytes(broken)  # truncated, nonzero trailing, repeated or headerless streams
            self.check_verdict("UNSUPPORTED", self.run_cli(), len(broken))
        # KLayout reads the validated bytes, never the caller's pathname again.
        self.gds.write_bytes(data)
        with mock.patch.object(db.Layout, "read", side_effect=AssertionError("path reopened")):
            self.check_verdict("PASS", self.run_cli())

    @staticmethod
    def records(data):
        at = 0
        while at < len(data):
            size, kind = struct.unpack_from(">HB", data, at)
            yield at, size, kind
            at += size

    def test_absolute_transform_and_exact_magnification_are_refused(self):
        # KLayout ignores the absolute-angle/magnification bits and rounds MAG = 1.00000000001 to 1.0 on import.
        for strans, mag, word in ((0x0002, None, "Absolute"), (0x0004, None, "Absolute"), (0x8002, 1.0, "Absolute"),
                                  (0x0000, 1.00000000001, "magnification"), (0x8000, 1.00000000001, "magnification")):
            self.array_row(1, 6000, (1000, 2000))
            self.tag_first_sref(strans, mag)
            self.assert_refused(self.graded(), word, case=(strans, mag,))
        for strans, mag in ((0x0000, 1.0), (0x8000, 1.0)):  # reflection and an exact unit MAG are allowed
            self.array_row(1, 6000, (1000, 2000))
            self.tag_first_sref(strans, mag)
            code, r = self.graded()
            self.assertNotEqual(r["verdict"], "UNSUPPORTED", (strans, mag, r))

    def test_compressed_gds_is_refused_by_content(self):
        import gzip
        self.array_row(1, 6001, (1000, 2001))
        plain = self.gds.read_bytes()
        packed = self.dir / "p.gds.gz"
        for path in (packed, self.gds):  # also gzip content under a plain .gds name
            path.write_bytes(gzip.compress(plain))
            self.assert_refused(self.graded("100", "0.01", gds=path), "gzip", case=(path.name,))

    def test_unrelated_layers_do_not_disable_the_audit(self):
        # A turned, magnified marker instance and an off-grid marker array on layer 77 touch neither role layer.
        def marker(layout, top, db):
            cell = layout.create_cell("marker")
            cell.shapes(layout.layer(77, 0)).insert(db.Box(0, 0, 100, 100))
            top.insert(db.CellInstArray(cell.cell_index(), db.ICplxTrans(1.001, 45, False, 0, 5000)))
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans(0, 9000), db.Vector(3000, 0), db.Vector(0, 0), 2, 1))

        self.array_row(1, 6000, (1000, 2000), marker)
        data = bytearray(self.gds.read_bytes())
        at = bytes(data).rindex(b"\x00\x1c\x10\x03") + 4  # the marker array is the second AREF in the file
        data[at + 8:at + 12] = (6001).to_bytes(4, "big")
        self.gds.write_bytes(bytes(data))
        argv = ["--gds", str(self.gds), "--roles", str(self.roles), "--gradient", "100", "0"]
        run = subprocess.run([sys.executable, "-c", "import sys; from checks.probes.match_audit import main; sys.exit(main())",
                              *argv], cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        receipt = validate_receipt(parse_strict_json(run.stdout.encode(), "receipt"))  # stdout is the receipt alone
        self.assertEqual((run.returncode, receipt["verdict"]), (0, "PASS"), receipt)
        self.assertIn("Off-grid AREF", run.stderr)
        # The same turned instance wrapped around channel geometry is still refused.
        def wrapped(layout, top, db):
            wrapper = layout.create_cell("wrapper")
            wrapper.insert(db.CellInstArray(layout.cell("unit").cell_index(), db.Trans()))
            top.insert(db.CellInstArray(wrapper.cell_index(), db.ICplxTrans(1.001, 0, False, 0, 5000)))

        self.array_row(1, 6000, (1000, 2000), wrapped)
        self.assert_refused(self.graded(), "magnification")

    def test_role_dbu_must_match_the_gds_unit(self):
        # The file holds 0.0010000000005 um per DBU. Two A units at 0 and 3000, B at 1050 and 2050 DBU, 200 mV/mm:
        # exactly 10 uV at 0.001 um per DBU, 10.00000005 uV at the file's unit (over the 10 uV limit).
        synthetic(self.gds, (0, 3000), (1050, 2050), dbu=0.0010000000005)
        unit = self.read_layout()
        roles(self.roles, dbu_um=unit.dbu)
        self.assertGreater(self.expect("FAIL", self.graded("200", "10"))["metrics"]["abs_dvt_uv"], 10)
        roles(self.roles, dbu_um=0.001)  # a declaration 5e-10 away from the file is refused, not trusted
        self.assert_refused(self.graded("200", "10"), "differs from the GDS database unit")

    def test_measurement_uses_the_gds_unit_inside_the_dbu_tolerance(self):
        # File unit 0.0010000000000005 um (5e-13 relative, inside the tolerance). A at 0 and 3100, B at 1000 and 2000 DBU,
        # 100 mV/mm: 5 uV at 0.001 um, 5.0000000000025 uV at the file's unit, over a 5 uV limit. Either declaration must
        # give the file's answer.
        synthetic(self.gds, (0, 3100), (1000, 2000), dbu=0.0010000000000005)
        unit = self.read_layout()
        seen = set()
        for declared in (unit.dbu, 0.001):
            roles(self.roles, dbu_um=declared)
            r = self.expect("FAIL", self.graded("100", "5"), label=declared)
            self.assertTrue(all(c["passed"] for c in r["negative_controls"]))
            seen.add(r["metrics"]["abs_dvt_uv"])
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen.pop(), 5)

    def test_paths_the_grid_cannot_hold_are_refused_not_widened(self):
        # A gates are 19 nm PATHs, B gates are 20 nm polygons, all crossing 40 nm of active. At 1 nm per DBU the odd
        # path width would be rounded up to 20 nm and the areas would look equal; on a 0.5 nm grid it is measured.
        def draw(top, x, unit, layer, db):
            top.shapes(layer(*ACTIVE)).insert(db.Box(x - 20 * k, -50 * k, x + 20 * k, 50 * k))
            if unit == "A":
                top.shapes(layer(*GATE)).insert(db.Path([db.Point(x, -100 * k), db.Point(x, 100 * k)], 19 * k))
            else:
                top.shapes(layer(*GATE)).insert(db.Box(x - 10 * k, -100 * k, x + 10 * k, 100 * k))

        k = 1
        self.assert_refused(self.abba_row(1, draw), "path")
        k = 2
        r = self.expect("FAIL", self.abba_row(2, draw))
        self.assertLess(r["metrics"]["area_a_um2"], r["metrics"]["area_b_um2"])

    def test_same_layer_crossings_are_checked_before_merging(self):
        # Each A channel is the union of a 20 x 100 nm rectangle and a triangle (18,99) (24,100) (24,101) nm that adds
        # 8/3 nm^2; each B channel is one polygon that adds 4 nm^2. The triangle edge crosses the rectangle edge at
        # y = 99.33 nm, which the merge would round to the grid. On a 1 nm grid the audit refuses; on 1/3 and
        # 1/6 nm grids the crossing is on the grid and the 0.0013 nm^2 area gap is measured.
        def draw(top, x, unit, layer, db):
            def poly(points):
                return db.Polygon([db.Point(x + px * k, py * k) for px, py in points])

            if unit == "A":
                top.shapes(layer(*ACTIVE)).insert(poly([(0, 0), (0, 100), (20, 100), (20, 0)]))
                top.shapes(layer(*ACTIVE)).insert(poly([(18, 99), (24, 100), (24, 101)]))
            else:
                top.shapes(layer(*ACTIVE)).insert(poly([(0, 0), (0, 100), (20, 100), (24, 101), (24, 100), (20, 99),
                                                        (20, 0)]))
            top.shapes(layer(*GATE)).insert(poly([(-10, -10), (-10, 200), (50, 200), (50, -10)]))

        k = 1
        self.assert_refused(self.abba_row(1, draw), "between grid points")
        for k in (3, 6):
            r = self.expect("FAIL", self.abba_row(k, draw), label=k)
            self.assertAlmostEqual(r["metrics"]["area_a_um2"], 0.0040053333333, places=12)
            self.assertAlmostEqual(r["metrics"]["area_b_um2"], 0.004008, places=12)

    def test_huge_gradients_never_crash(self):
        synthetic(self.gds, (0,), (5000,))
        self.expect("UNSUPPORTED", self.run_cli(gradient=("1e308", "0")))
        synthetic(self.gds)
        # The norm must not overflow to a zero axis.
        r = self.expect("PASS", self.run_cli(gradient=("1.7e308", "1.7e308")))
        self.assertTrue(all(c["passed"] for c in r["negative_controls"]))

    def test_threshold_is_inclusive_in_decimal(self):
        synthetic(self.gds, (10000,), (0,))  # dx = 10 um, so 0.1 mV/mm * 10 um is exactly 1 uV
        # The one-pitch shift control also adds exactly 1 uV, so it is blind here and the audit fails;
        # only the layout's own offset decides whether the summary reports an excess.
        for limit, excess in (("1", False), ("0.9999", True), ("1.0000001", False)):
            r = self.graded("0.1", limit)[1]
            self.assertEqual("exceeds" in r["summary"], excess, (limit, r["summary"]))
            self.assertEqual(r["verdict"], "FAIL", (limit, r["summary"]))

    def test_rotation_control_needs_its_own_defect(self):
        # The first unit has coincident active and gate, so its orientation is undetermined.
        with self.layout("us", "ua", "ub", "uc") as (layout, top, special, *normal):
            draw_finger(layout, special, zip((ACTIVE, GATE), [(-50, -50, 50, 50)] * 2))
            place(top, special)
            for i, cell in enumerate(normal, 1):
                finger(layout, cell)
                place(top, cell, i * 1000)
        roles(self.roles, device_groups={"A": ["us", "ua"], "B": ["ub", "uc"]})
        r = self.expect("FAIL", self.run_cli())
        self.assertFalse(self.control(r, "rotated_orientation_defect")["passed"])
        self.assertIn("orientation differs", r["summary"])

    def test_rotation_control_runs_the_production_classifier(self):
        self.expect("PASS", self.run_cli())
        real, seen = audit._turn, []
        def recording(polygon, layers):
            seen.append(real(polygon, layers))
            return seen[-1]

        with mock.patch.object(audit, "_turn", recording):
            self.run_cli()
        self.assertEqual(seen[-1], -seen[0])  # the control's last call classified a 90-degree rotated channel
        for constant in (-1, 1):  # a classifier that ignores the geometry cannot notice the rotation
            with mock.patch.object(audit, "_turn", lambda polygon, layers: constant):
                code, r = self.run_cli()
            turned = next(c for c in r["negative_controls"] if c["control_id"] == "rotated_orientation_defect")
            self.assertEqual((code, r["verdict"], turned["observed"], turned["passed"]), (1, "FAIL", "PASS", False), r)
            self.assertIn("rotated_orientation_defect", r["summary"])

    def test_ambiguous_pairing_lists_candidates_and_runs_what_it_can(self):
        roles(self.roles, device_groups=None)
        for a_xs, b_xs in (((0, 3000), (1500,)), ((0, 3000), (1000, 2000)), (range(0, 6000, 1000), range(500, 6500, 1000))):
            synthetic(self.gds, a_xs, b_xs)
            code, r = self.run_cli()
            candidates = r["indistinguishable_candidates"]
            self.assertEqual((code, r["verdict"]), (0, "INCONCLUSIVE"))
            self.assertGreaterEqual(len(candidates), 2, r)
            self.assertTrue(all(c.startswith("A=[") for c in candidates), candidates)
            self.assertEqual([c["control_id"] for c in r["negative_controls"]], ["empty_layer_refusal"])
            self.assertTrue(r["negative_controls"][0]["passed"])
            self.assertEqual(r["metrics"]["controls_needing_pairing_not_run"], 2)

    def test_parent_directory_components_are_refused(self):
        sneaky = self.dir / ".." / self.dir.name
        for kwargs in (dict(gds=sneaky / "p.gds"), dict(role=sneaky / "roles.json")):
            self.expect("UNSUPPORTED", self.run_cli(**kwargs), label=kwargs)

    def test_usage_errors_exit_2_and_leave_no_files(self):
        for argv in ([], ["--gds", "x"], ["--calibrate-zpdk45", "--gds", "x"], ["--bogus"], ["--gradient", "1"],
                     ["--calibrate-zpdk45", "--calibration-manifest", "m"]):
            code, err = self.main(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("match-audit", err)
        with TemporaryDirectory(dir=ROOT / "build") as scratch:
            os.chmod(scratch, 0o777)  # a publication parent others can write to is refused
            argv = ["--gds", str(self.gds), "--roles", str(self.roles), "--gradient", *GRADIENT]
            self.assertEqual(self.main([*argv, "--out", str(Path(scratch) / "r.json")])[0], 2)
            self.assertEqual(os.listdir(scratch), [])

    def test_module_entry_leaves_no_artifacts(self):
        with TemporaryDirectory(dir=ROOT / "build") as scratch:
            env = {**os.environ, "TMPDIR": scratch, "PYTHONDONTWRITEBYTECODE": "1"}
            code = "import sys; from checks.probes.match_audit import main; sys.exit(main())"
            for args, rc in ((["--calibrate-zpdk45"], 0), (["--bogus"], 2)):
                run = subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT, env=env,
                                     capture_output=True, text=True, timeout=60, check=False)
                if run.returncode != rc:
                    self.fail(run.stderr)
                self.assertEqual(run.stderr == "", rc == 0, run.stderr)
                self.assertEqual(os.listdir(scratch), [])

    def test_zpdk45_oracle_pairs(self):
        with TemporaryDirectory(dir=ROOT / "build") as scratch:
            cases = {c.name: c for c in audit.zpdk45_cases(scratch)}
            runs = {n: audit.audit_layout(cases[n].path, cases[n].roles, (0.75, 0.0), 0.1)
                    for n in ("ABBA_nfet", "AABB_nfet")}
        abba, aabb = runs["ABBA_nfet"], runs["AABB_nfet"]
        self.assertEqual(abba["verdict"], "PASS", abba)
        self.assertEqual((abba["metrics"]["dx_um"], abba["metrics"]["dy_um"]), (0, 0))
        self.assertLessEqual(abs(abba["metrics"]["dvt_uv"]), 1e-3)
        m = aabb["metrics"]
        self.assertEqual(aabb["verdict"], "FAIL")
        self.assertAlmostEqual(m["dx_um"], -0.93, places=9)
        self.assertLess(abs(m["dvt_uv"] - 0.75 * m["dx_um"]), 1e-6)
        self.assertLess(abs(m["dvt_uv"] + 0.6975), 1e-9)  # the ngspice-checked matching card reports -6.975e-7 V
        # AABB leaves every group-A +1 pitch slot occupied (the other A, then B): the shift control is not run, and
        # the layout's own measured offset is what fails the audit. The other controls still pass.
        by_id = {c["control_id"]: c for c in aabb["negative_controls"]}
        self.assertEqual({k: c["observed"] for k, c in by_id.items() if not c["passed"]},
                         {"shifted_unit_offset": "NOT_RUN"})
        self.assertIn("all +1 pitch group-A shift destinations are occupied by existing channels", aabb["summary"])
        self.assertTrue(all(abba_control["passed"] for abba_control in abba["negative_controls"]))

    def test_calibration_proof_receipt(self):
        self.assertEqual(self.main(["--calibrate-zpdk45", "--out", str(self.out)])[0], 0)
        r = validate_receipt(self.load())
        m = r["metrics"]
        self.assertEqual((r["verdict"], r["case_id"]), ("PASS", "match-audit-calibration"))
        self.assertEqual((m["detection_rate"], m["false_alarm_rate"], m["n_fail_cases"], m["n_pass_cases"]), (1, 0, 3, 2))
        self.assertEqual({c["control_id"] for c in r["negative_controls"]},
                         {"ABBA_nfet", "ABBA_pfet", "AABB_nfet", "ABAB_nfet", "shifted_unit_cell"})
        self.assertEqual(m["n_incomplete_cases"], 0)

    def test_shifted_calibration_case_is_a_connected_pair_the_oracle_reads(self):
        from checks.analog import matching_card
        with TemporaryDirectory(dir=ROOT / "build") as scratch:
            shifted = next(c for c in audit.zpdk45_cases(scratch) if c.name == "shifted_unit_cell")
            gates, _ = matching_card.read_gds(shifted.path, W=800, L=50, device="nfet_core")
            run = audit.audit_layout(shifted.path, shifted.roles, (100.0, 0.0), 10.0)
        center = {side: matching_card.centroid([c for k, group in gates.items() if k[0] == side for c in group])
                  for side in "AB"}
        dx_um = float(center["A"][0] - center["B"][0]) * 1e6
        self.assertEqual((run["verdict"], len(gates)), ("FAIL", 4), run)
        self.assertAlmostEqual(run["metrics"]["dx_um"], dx_um, places=9)
        self.assertAlmostEqual(run["metrics"]["abs_dvt_uv"], 23.25, places=9)

    def shifted_manifest_case(self):
        synthetic(self.dir / "bad.gds", shift_second_a=1000)
        return self.manifest_case(name="bad", gds="bad.gds", expected="FAIL")

    def test_matching_card_y_gradient_and_refusals(self):
        from checks.analog import matching_card as card
        card.write_gds(self.gds, W=800, L=50)
        for gx, gy in ((0, 1e9), (float("nan"), 0), (0, float("inf")), (True, 0), (0, 5e-324), (5e-324, .75)):
            self.assertEqual(card.matching_card(self.gds, W=800, L=50, gx=gx, gy=gy)["verdict"], "UNSUPPORTED")
        with mock.patch.object(card, "ROOT", self.gds):  # No directory can be created under the GDS file.
            receipt = card.matching_card(self.gds, W=800, L=50, gx=0, gy=.75)
        self.assertEqual(receipt["verdict"], "PASS", receipt)
        self.assertTrue(any(c["control_id"] == "AABB_1000x" and c["passed"] for c in receipt["negative_controls"]))

    def test_pair_dimension_parity_without_declared_dimensions(self):
        from generators.analog import diff_pair_cc as pair
        for layer, growth in (("active", (0, -10)), ("poly", (10, 0)), ("contact", None)):
            pair.write_gds(self.gds, W=800, L=50, NF=2)
            layout, inputs = self.read_layout(), pair.Inputs()
            unit = layout.cell(f"{pair.TOP}_B0")
            shapes = {n: unit.shapes(layout.layer(*pair._layer(inputs, n))) for n in ("active", "poly", "contact")}
            if growth is None:  # Remove the rightmost source diffusion and the channel beside it.
                active, poly, cuts = (shapes[n] for n in ("active", "poly", "contact"))
                area, crop = db.Region(active), db.Region(active).bbox()
                crop.right = max(s.box.left for s in poly.each())
                max(cuts.each(), key=lambda s: s.box.left).delete()
                active.clear()
                active.insert(area & db.Region(crop))
            else:
                for shape in shapes[layer].each():
                    shape.box = shape.box.enlarged(*growth)
            layout.write(str(self.gds))
            self.assertRaisesRegex(ValueError, "active units differ", pair.read_gds, self.gds, W=None, L=None)

    def test_manifest_calibration_detects_a_blind_probe(self):
        good, bad = self.manifest_case(), self.shifted_manifest_case()
        for cases, code in (([good, bad], 0), ([good, bad | dict(max_offset_uv=1e6)], 1), ([good], 2)):
            self.assertEqual(self.manifest_run(*cases), code, cases)
            if code == 1:  # a verdict reached by a blind control is not a detection
                self.assertEqual(self.load()["metrics"]["detection_rate"], 0)
        self.assertEqual(self.main(["--calibration-manifest", str(self.dir / "absent.json")])[0], 2)

    def test_malformed_manifest_paths_are_refused_with_a_receipt(self):
        bad = self.manifest_case(name="bad", expected="FAIL")
        for change in (dict(gds=True), dict(roles=5), dict(gds=""), dict(gds=str(self.gds)),
                       dict(roles="../roles.json"), dict(name=""), dict(gradient=[1e999, 0])):
            self.assertEqual(self.manifest_run(self.manifest_case(**change), bad), 2, change)
            self.assertEqual(self.load()["verdict"], "UNSUPPORTED", change)
            validate_receipt(self.load())

    def test_calibration_keeps_refusals_apart_from_false_alarms(self):
        roles(self.dir / "open.json", device_groups=None)  # unlabelled four channels: INCONCLUSIVE
        cases = (self.manifest_case(), self.manifest_case(name="missing", gds="absent.gds"),
                 self.manifest_case(name="open", roles="open.json"), self.shifted_manifest_case())
        self.assertEqual(self.manifest_run(*cases), 1)
        m = validate_receipt(self.load())["metrics"]
        self.assertEqual((m["false_alarm_rate"], m["detection_rate"], m["n_incomplete_cases"], m["n_refused_cases"]),
                         (0, 1, 2, 1))
        self.assertEqual({k for k in m if k.startswith("abs_dvt_uv_")}, {"abs_dvt_uv_good", "abs_dvt_uv_bad"})


class MatchAuditPureTests(unittest.TestCase):
    def test_role_parser_and_finite_guard(self):
        good = {"active": [1, 0], "gate": [2, 0], "dbu_um": 0.001}
        self.assertEqual(audit.parse_roles(good)["dbu"].denominator, 1000)
        box = [0, 0, 1, 1]
        for bad in ({**good, "dbu_um": float("nan")}, {**good, "dbu_um": 0}, {**good, "gate": [2]},
                    {**good, "gate": [2.0, 0]}, {**good, "device_groups": {"A": [], "B": ["x"]}},
                    {**good, "device_groups": {"A": [[0, 0, 1, float("inf")]], "B": [box]}},
                    {**good, "device_groups": {"A": ["x"], "B": [box]}}, [], None):
            with self.subTest(bad=bad):
                self.assertRaises(audit._Refusal, audit.parse_roles, bad)
        self.assertEqual([audit._finite(v) for v in (1, 1.5, True, float("nan"), float("inf"), 10**400, "1")],
                         [True, True, False, False, False, False, False])

    def test_unused_layer_search_covers_every_datatype(self):
        self.assertEqual(audit._unused_layer(set()), (65535, 0))
        self.assertEqual(audit._unused_layer({(n, 0) for n in range(65536)}), (65535, 1))
        self.assertEqual(audit._unused_layer({(n, d) for n in range(65536) for d in range(3)}), (65535, 3))
        self.assertIsNone(audit._unused_layer({(n, d) for n in range(2) for d in range(2)}, span=2))

    def test_shifted_fixture_never_changes_the_public_generator(self):
        from generators.analog import diff_pair_cc
        original, started, resume = diff_pair_cc.PATTERNS, threading.Event(), threading.Event()
        failures = []
        def build(directory):
            try:
                audit._write_shifted_pair(Path(directory) / "s.gds")
            except Exception as error:  # noqa: BLE001 - the thread reports it to the test
                failures.append(error)

        def ordinary():
            self.assertRaises(ValueError, diff_pair_cc.diff_pair_cc, W=800, L=50, pattern="XABBXA", dummies=False)

        with TemporaryDirectory() as one:
            import klayout.db as db
            real = db.Layout.write

            def paused(layout, *args):  # the fixture is built and about to be written
                started.set()
                resume.wait(30)
                return real(layout, *args)

            with mock.patch.object(db.Layout, "write", paused):
                thread = threading.Thread(target=build, args=(one,))
                thread.start()
                self.assertTrue(started.wait(30))
                ordinary()  # the generator still rejects the fixture-only pattern mid-calibration
                self.assertEqual(diff_pair_cc.PATTERNS, original)
                resume.set()
                thread.join(60)
            ordinary()
            self.assertEqual((failures, diff_pair_cc.PATTERNS), ([], original))

    def test_stage_a_has_no_entry_guard_yet(self):
        # checks.run_all registers any module with a top-level __main__ guard; Stage A defers it.
        self.assertNotIn("__main__", Path(audit.__file__).read_text())
        self.assertEqual(audit.PROBE_SPEC, {"name": "match-audit", "domain": "analog", "schema_version": 1})
        self.assertEqual(audit.EXIT_CODES, {"PASS": 0, "INCONCLUSIVE": 0, "FAIL": 1, "UNSUPPORTED": 2})

    @unittest.skipIf(os.environ.get("ZPDK45_TEST_MODE") == "fast", "The tree scan takes about 7 s")
    def test_no_unregistered_check_entry(self):
        import checks.run_all as run_all
        self.assertEqual(run_all.unregistered(), [])



def checks_imports(source):
    """Name each checks module that the source loads by statement or by a literal import call."""
    names = []
    for node in ast.walk(ast.parse(source, feature_version=(3, 9))):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.append(node.module)
        elif (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None))
              in ("import_module", "__import__", "run_module")):
            values = node.args[:1] + [word.value for word in node.keywords if word.arg in ("name", "mod_name")]
            names += [str(value.value) for value in values if isinstance(value, ast.Constant)]
    return [name for name in names if name.split(".")[0] == "checks"]


def package_checks_imports(root):
    """Map each Python file below root, by its relative path, to the checks modules it loads."""
    return {path.relative_to(root).as_posix(): checks_imports(path.read_text()) for path in sorted(root.rglob("*.py"))}


class PackageTest(unittest.TestCase):
    def test_zprobe_never_imports_checks(self):
        for source in ("import checks.foo", "from checks import foo", "def f():\n from checks.foo import bar",
                       "importlib.import_module('checks.foo')", "__import__('checks')",
                       "importlib.import_module(name='checks.foo')", "__import__(name='checks')",
                       "runpy.run_module('checks.foo')", "runpy.run_module(mod_name='checks.foo')"):
            with self.subTest(source=source):
                self.assertTrue(checks_imports(source))
        with TemporaryDirectory() as temp:  # a clean nested file of the same name must not hide the outer one
            (Path(temp) / "sub").mkdir()
            (Path(temp) / "__init__.py").write_text("import checks.foo")
            (Path(temp) / "sub/__init__.py").write_text("")
            self.assertEqual(package_checks_imports(Path(temp)), {"__init__.py": ["checks.foo"], "sub/__init__.py": []})
        found = package_checks_imports(ROOT / "generators/zprobe")
        self.assertLessEqual({"__init__.py", "_runtime.py", "match_audit.py", "schema.py"}, set(found))
        self.assertEqual(found, dict.fromkeys(found, []))

    def test_thread_environment_matches_checks_common(self):
        from checks import common
        from generators.zprobe import _runtime
        for limit in (None, 1, 4):
            args = dict(base={"NUMEXPR_NUM_THREADS": "7"}, extra={"VECLIB_MAXIMUM_THREADS": "9"}, omp_thread_limit=limit)
            self.assertEqual(_runtime.single_thread_env(**args), common.single_thread_env(**args))

    def test_old_import_paths_are_the_package_modules(self):
        from checks import evidence_schema
        from generators.zprobe import _runtime, match_audit, schema
        self.assertIs(audit, match_audit)
        self.assertIs(evidence_schema, schema)
        self.assertNotIn("__main__", (ROOT / "checks/probes/match_audit.py").read_text())
        registry = (ROOT / "models/capabilities.json").resolve()
        self.assertEqual((schema.CAPABILITIES, _runtime.default_capabilities_path()), (registry, registry))
