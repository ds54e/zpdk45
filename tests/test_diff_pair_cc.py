# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live matching controls, geometry contracts and private receipt publication."""

from fractions import Fraction
import importlib.util
import itertools
import os
from pathlib import Path
import random
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from checks.analog.matching_card import (CORNERS, MODEL, TEMP_RANGE_C, ForwardBiasError, _gradient_geometry,
                                         _in_envelope, _spice_offsets, matching_card, publish, write_receipt)
from generators.analog.diff_pair_cc import (Channel, GdsStructureError, NM, PORTS, ROOT, TOP, UNITS, _box, _layer,
                                            centroid, diff_pair_cc, read_gds, write_gds)
from generators.klayout.manifest import executable
from generators.pcells.mos import mos
from generators.pcells.tapvia import Inputs
from tools.strict_io import canonical_json, parse_strict_json

NATIVE = os.environ.get("ZPDK45_TEST_MODE") != "fast" and importlib.util.find_spec("klayout") is not None
NGSPICE = shutil.which(executable("ngspice")) or shutil.which("ngspice")
DRC_APP = shutil.which(executable("klayout")) or shutil.which("klayout")

class DiffPairTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=ROOT / "build")))
        self.path = self.directory / "pair.gds"
        self.params = dict(W=800, L=50)

    def layout(self):
        from klayout import db
        layout = db.Layout()
        layout.read(str(self.path))
        return layout

    def test_closed_form_and_envelope(self):
        for xs, closed in (([0, 1200, 400, 800], 0), ([0, 400, 800, 1200], -6e-7)):
            gates = dict(zip(UNITS, ((Channel(NM**2, x * NM, 0),) for x in xs)))
            metrics, _ = _gradient_geometry(gates, (Fraction(3, 4), 0))
            self.assertEqual((metrics["dvt_closed_v"], metrics["max_unit_dvt_v"]), (closed, 4.5e-7))
        for shift, reference_ok, expected in ((2e-6, True, True), (2e-6, False, False), (2.001e-6, True, False)):
            self.assertEqual(_in_envelope(shift, reference_ok), expected)

    @unittest.skipUnless(NATIVE, "Requires KLayout outside fast mode")
    def test_geometry_range_and_deterministic_gds(self):
        rng = random.Random(421)
        corners = list(itertools.product((90, 20000), (50, 20000), (1, 64)))
        points = corners + [(rng.randrange(36, 8001)*2.5, rng.randrange(20, 8001)*2.5,
                             rng.randint(1, 64)) for _ in range(3)]
        for device, dummies, (W, L, NF) in itertools.product(("nfet_core", "pfet_core"), (False, True), points):
            with self.subTest(device=device, dummies=dummies, W=W, L=L, NF=NF):
                args = dict(W=W, L=L, NF=NF, device=device, dummies=dummies)
                self.assertEqual(set(diff_pair_cc(**args).terminals), {"S", "B", "GA", "GB", "DA", "DB"})
                write_gds(self.path, **args)
                groups, _ = read_gds(self.path, W=W, L=L, NF=NF, device=device)
                self.assertEqual([len(g) for g in groups.values()], [NF]*4)
                self.assertEqual(centroid(groups["A0"] + groups["A1"]), centroid(groups["B0"] + groups["B1"]))
        gds = self.path.read_bytes()
        write_gds(self.path, **args)
        self.assertEqual(self.path.read_bytes(), gds)

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_q6_live_displacement_and_repair(self):
        from klayout import db
        for device in ("nfet_core", "pfet_core"):
            args = self.params | {"device": device}
            write_gds(self.path, **args)
            abba = matching_card(self.path, **args, ngspice=NGSPICE)
            self.assertEqual(abba["verdict"], "PASS", abba)
            zero = abba["metrics"]
            self.assertEqual((zero["x_a_m"], zero["y_a_m"]), (1.3525e-6, 4e-7))
            self.assertLessEqual(abs(zero["dvt_closed_v"] - zero["dvt_injected_v"]), 1e-9)
            self.assertTrue(all(abs(zero[key]) <= 1e-9 for key in ("dvt_injected_v", "vos_spice_1x_v")), zero)
            control, = abba["negative_controls"]
            self.assertEqual((control["control_id"], control["passed"]), ("AABB_1000x", True))
            self.assertLessEqual(abs(zero["vos_spice_1000x_v"] / control["observed"]), .005)
            self.assertLessEqual(abs(control["observed"] / (-6.975e-4) - 1), .02)
            self.assertGreater(zero["d_bus_a_minus_b_ohm"], 0)
            for pattern, expected in (("ABAB", -3.4875e-7), ("ABBA", 3.75e-8)):
                write_gds(self.path, **args, pattern=pattern)
                if pattern == "ABBA":
                    layout, inputs = self.layout(), Inputs()
                    cell = layout.cell(TOP + "_A1")
                    poly, cut = (cell.shapes(layout.layer(*_layer(inputs, name))) for name in ("poly", "contact"))
                    finger = min(poly.each(), key=lambda s: s.box.bottom)
                    box, dx = finger.box, int(100 / inputs.dbu_nm)
                    finger.box = box.moved(dx, 0)
                    # Preserve the gate contact above active and clear the drain cut.
                    poly.insert(db.Box(box.left, box.top - box.width(), box.right + dx, box.top))
                    drain = max(cut.each(), key=lambda s: s.box.left)
                    drain.box = drain.box.moved(finger.box.right - drain.box.left, 0)
                    layout.write(str(self.path))
                fault = matching_card(self.path, **args, ngspice=NGSPICE)
                self.assertEqual(fault["verdict"], "FAIL", fault)
                m = fault["metrics"]
                self.assertTrue(m["controls_pass"] and m["parity_pass"])
                self.assertEqual(m["dvt_closed_v"], expected)
                self.assertLessEqual(abs(m["vos_spice_1x_v"] / expected - 1), .02)
                differential = m["vos_spice_1000x_v"] - zero["vos_spice_1000x_v"]
                self.assertLessEqual(abs(differential / (1000 * expected) - 1), .025)
                self.assertIn(f"with ABBA to reduce the closed-form offset from {expected:+.6g} V to 0 V",
                              fault["levers"][0])
                write_gds(self.path, **args, pattern="ABBA")
                self.assertEqual(matching_card(self.path, **args, ngspice=NGSPICE), abba)

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_corner_and_temperature_reach_every_dc_probe(self):
        keys = ("abba_vos_spice_1000x_v", "aabb_vos_spice_1000x_v", "vos_spice_1000x_v")
        for device in ("nfet_core", "pfet_core"):
            args = self.params | {"device": device}
            write_gds(self.path, **args)
            default = matching_card(self.path, **args, ngspice=NGSPICE)
            readbacks = {}
            for corner, temp_c in (("tt", 27.0), ("ss", 125.0), ("ff", -40.0), ("ff", 27.0)):
                with self.subTest(device=device, corner=corner, temp_c=temp_c):
                    with mock.patch("subprocess.run", wraps=subprocess.run) as run:
                        receipt = matching_card(self.path, **args, ngspice=NGSPICE, corner=corner, temp_c=temp_c)
                    decks = [call.kwargs["input"].splitlines() for call in run.call_args_list if "input" in call.kwargs]
                    # Two reference patterns and the assessed layout.
                    self.assertEqual(len(decks), 3)
                    for deck in decks:
                        self.assertEqual(deck[1:3], [f'.lib "{MODEL}" {corner}', f".temp {temp_c:.17g}"])
                    self.assertEqual(receipt["verdict"], "PASS", receipt)
                    metrics = receipt["metrics"]
                    self.assertEqual((metrics["controls_pass"], metrics["temp_c"]), (1, temp_c))
                    self.assertTrue(receipt["summary"].endswith(f"(corner {corner}, {temp_c:g} C)"), receipt)
                    readbacks[corner, temp_c] = [metrics[key] for key in keys]
                    if (corner, temp_c) == ("tt", 27.0):
                        self.assertEqual(receipt, default)
            nominal = readbacks["tt", 27.0]
            # The reference residue is curvature, which follows the thermal voltage: over 10 % from nominal.
            self.assertGreater(abs(readbacks["ff", -40.0][0] / nominal[0] - 1), .1)
            self.assertGreater(abs(readbacks["ss", 125.0][0] / nominal[0] - 1), .1)
            # At one temperature the corner alone changes the readback.
            self.assertNotEqual(readbacks["ff", 27.0][0], nominal[0])
            # The AABB offset is the injected threshold translation, which no corner or temperature moves.
            for values in readbacks.values():
                self.assertLessEqual(abs(values[1] - nominal[1]), 1e-9)

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_faults_and_cold_envelope_at_other_conditions(self):
        write_gds(self.path, **self.params, pattern="AABB")
        for corner, temp_c in (("ss", 125.0), ("ff", -40.0)):
            fault = matching_card(self.path, **self.params, ngspice=NGSPICE, corner=corner, temp_c=temp_c)
            self.assertEqual(fault["verdict"], "FAIL", fault)
            self.assertTrue(fault["metrics"]["controls_pass"] and fault["metrics"]["parity_pass"], fault)
        # Two fingers pass at 27 C; at -40 C the ABBA residue exceeds its unchanged 0.5 % bound.
        write_gds(self.path, **self.params, NF=2)
        for temp_c, verdict in ((27.0, "PASS"), (-40.0, "UNSUPPORTED")):
            receipt = matching_card(self.path, **self.params, NF=2, ngspice=NGSPICE, temp_c=temp_c)
            self.assertEqual(receipt["verdict"], verdict, receipt)
            self.assertEqual(receipt["metrics"]["ref_ratio_1000x"] > .005, temp_c < 0)
        self.assertEqual((receipt["limit_ids"], receipt["metrics"]["controls_pass"]), (["limit.analog-examples"], 0))

    def test_unsupported_corner_and_temperature_run_no_simulator(self):
        class Disguised(str):
            def __format__(self, spec):
                return "tt\n.end"
        refused = [{"corner": value} for value in ("bad", "TT", "tt ", "tt\n.end", "", None, ["tt"], Disguised("tt"))]
        class Converts(float):
            def __new__(cls, converted):
                self = super().__new__(cls, 27.0)
                self.converted = converted
                return self

            def __float__(self):
                return self.converted
        edge = Fraction(1, 10**17)
        refused += [{"temp_c": value} for value in (-41.0, 126.0, -40.000001, 125.000001, float("nan"),
            float("inf"), float("-inf"), True, False, "27", None, 27 + 0j, 10**400, -40 - edge, 125 + edge,
            Converts(126.0), Converts(float("nan")), Converts(float("inf")))]
        for override in refused:
            self.assert_refused(override)
        # The built-in field check, used without the shared validator, accepts the same receipts.
        with mock.patch("checks.analog.matching_card._shared_validate", None):
            for override in ({}, {"corner": "bad"}):
                self.assertNotIn("conditions", matching_card(self.path, **(self.params | {"W": 89}), **override))
        self.assertEqual((CORNERS, TEMP_RANGE_C), (("tt", "ss", "ff", "sf", "fs"), (-40.0, 125.0)))
        for temp_c in (*TEMP_RANGE_C, -40, 125):
            record = matching_card(self.path, **(self.params | {"W": 89}), temp_c=temp_c)
            self.assertEqual((record["limit_ids"], record["metrics"]),
                             (["limit.checked-transistor-instances"], {"temp_c": float(temp_c)}), record)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "Requires numpy")
    def test_unconvertible_real_temperature_runs_no_simulator(self):
        import numpy
        for unit in ("s", "D"):
            self.assert_refused({"temp_c": numpy.timedelta64(27, unit)})

    def assert_refused(self, override):
        with self.subTest(override=override), mock.patch("subprocess.run") as run:
            record = matching_card(self.path, **self.params, ngspice="unused", **override)
            self.assertEqual((record["verdict"], record["limit_ids"]), ("UNSUPPORTED", ["limit.analog-examples"]),
                             record)
            self.assertNotIn("temp_c", record["metrics"])
            self.assertNotIn(".end", record["summary"])
            with self.assertRaises(ValueError):
                _spice_offsets({}, **self.params, NF=1, device="nfet_core", ngspice="unused", **override)
            run.assert_not_called()

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_envelope_and_faults_across_sizes(self):
        for (W, L, NF), (pattern, verdict) in itertools.product(((800, 50, 2), (1000, 200, 1)), (("ABBA", "PASS"), ("ABAB", "FAIL"))):
            write_gds(self.path, W=W, L=L, NF=NF, pattern=pattern)
            receipt = matching_card(self.path, W=W, L=L, NF=NF, ngspice=NGSPICE)
            self.assertEqual(receipt["verdict"], verdict, receipt)
        for NF, gx in ((1, 75), (4, .75), (64, .75)):
            write_gds(self.path, **self.params, NF=NF)
            receipt = matching_card(self.path, **self.params, NF=NF, gx=gx, ngspice=NGSPICE)
            self.assertEqual(receipt["verdict"], "UNSUPPORTED", receipt)
            self.assertEqual(receipt["limit_ids"], ["limit.analog-examples"])
            self.assertEqual(receipt["metrics"]["max_unit_dvt_v"] <= 2e-6, NF == 4)
            self.assertGreater(receipt["metrics"]["ref_ratio_1000x"], .005)
            self.assertIn("2.0 uV", receipt["levers"][0])

    @unittest.skipUnless(NATIVE, "Requires KLayout outside fast mode")
    def test_layout_evidence_rejects_opens_swapped_ports_and_wrong_device(self):
        from klayout import db
        inputs = Inputs()
        marker, = (r for r in mos("nfet_hvt", NF=1, M=1, **self.params).rectangles if (r.layer, r.datatype) == _layer(inputs, "vth"))
        cells = {"via1": ("net_GA",), "via2": ("net_DB",), "contact": ("A0",), "vtg": ("A0", "A1")}
        for layer in (*cells, "DA/DB"):
            with self.subTest(layer=layer):
                write_gds(self.path, **self.params)
                layout = self.layout()
                if layer == "DA/DB":
                    a, b = (layout.cell(f"{TOP}_net_D{side}") for side in "AB")
                    a.name = "temporary"
                    b.name, a.name = f"{TOP}_net_DA", b.name
                else:
                    for unit in cells[layer]:
                        cell = layout.cell(f"{TOP}_{unit}")
                        next(cell.shapes(layout.layer(*_layer(inputs, layer))).each()).delete()
                        if layer == "vtg":
                            cell.shapes(layout.layer(marker.layer, marker.datatype)).insert(db.Box(*_box(marker)))
                layout.write(str(self.path))
                reason = {"DA/DB": "gate, drain and source", "vtg": "standard-threshold"}.get(layer, "open conductors")
                self.assertRaisesRegex(ValueError, reason, lambda: read_gds(self.path, **self.params))
                # Every reader rejection is a layout defect, hence FAIL (only a missing file is INCONCLUSIVE).
                self.assertEqual(matching_card(self.path, **self.params)["verdict"], "FAIL")
        for drawn, declared, reason in (({"device": "pfet_core"}, {}, "polarity"),
                                        ({}, {"W": 400, "L": 100}, "width or length")):
            write_gds(self.path, **(self.params | drawn))
            with self.assertRaisesRegex(ValueError, reason):
                read_gds(self.path, **(self.params | declared), device="nfet_core")

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_unit_cell_renames_do_not_change_electrical_pattern(self):
        for pattern, verdict in (("ABBA", "PASS"), ("AABB", "FAIL")):
            write_gds(self.path, **self.params, pattern=pattern)
            layout = self.layout()
            a = layout.cell(f"{TOP}_A1")
            a.name = "renamed_A1"
            if pattern == "AABB":
                layout.cell(f"{TOP}_B1").name, a.name = f"{TOP}_A1", f"{TOP}_B1"
            layout.write(str(self.path))
            receipt = matching_card(self.path, **self.params, ngspice=NGSPICE)
            self.assertEqual(receipt["verdict"], verdict, receipt)
            self.assertEqual(receipt["metrics"]["dvt_closed_v"], 0 if pattern == "ABBA" else -6.975e-7)

    @unittest.skipUnless(NATIVE and DRC_APP, "Requires KLayout and the DRC application outside fast mode")
    def test_pair_drc_and_width_control(self):
        from klayout import db
        from tools.zpdk45_drc import generate, report_counts, run
        rules = generate.load_tech(ROOT / "tech")
        def markers():
            report = self.directory / "pair.lyrdb"
            run(self.path, report, DRC_APP, timeout=60)
            return report_counts(report, rules)[0].keys() - {"PRJ.DENSITY.1"}
        sizes = [(800, 50, nf) for nf in (1, 2, 4)] + [(800, 500, 2), (2000, 100, 3)]
        layout, inputs = db.Layout(), Inputs()
        layout.dbu = float(inputs.dbu_nm / 1000)
        top = layout.create_cell("pair_drc")
        step = int(20000 / inputs.dbu_nm)
        for i, ((W, L, NF), dummies, device) in enumerate(itertools.product(sizes, (False, True), ("nfet_core", "pfet_core"))):
            write_gds(self.path, W=W, L=L, NF=NF, dummies=dummies, device=device)
            source, cell = self.layout(), layout.create_cell(f"pair_{i}")
            cell.copy_tree(source.top_cell())
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans(i % 4 * step, i // 4 * step)))
        layout.write(str(self.path))
        self.assertEqual(markers(), set())
        top.shapes(layout.layer(*_layer(inputs, "metal3"))).insert(db.Box(-500, -5000, -490, -4800))
        layout.write(str(self.path))
        self.assertIn("METAL3.1", markers())

    def test_unsupported_parameters_and_failed_evidence(self):
        for override in (dict(W=89), dict(L=20002.5), dict(W=801), dict(L=51), dict(NF=65), dict(NF=1.5)):
            self.assertRaises(ValueError, lambda: diff_pair_cc(**(self.params | override)))
            record = matching_card(self.path, **(self.params | override))
            self.assertEqual(record["verdict"], "UNSUPPORTED", record)
            self.assertEqual(record["limit_ids"], ["limit.checked-transistor-instances"])
        self.assertEqual(matching_card(self.path, **self.params)["verdict"], "INCONCLUSIVE")

    def test_private_receipt_is_canonical_and_refuses_existing_entries(self):
        out = self.directory / "result.json"
        record = write_receipt(out, self.path, W=89, L=50)
        raw = out.read_bytes()
        stored = parse_strict_json(raw, "receipt")
        self.assertEqual((raw.count(b"\n"), raw, stored), (1, canonical_json(stored), record))
        self.assertEqual((out.stat().st_mode & 0o777, self.directory.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertRaises(FileExistsError, publish, out, record)
        (self.directory / "link").symlink_to(out)
        self.assertRaises(ValueError, lambda: publish(self.directory / "link", record))
        self.directory.chmod(0o755)
        self.assertRaisesRegex(ValueError, "mode 0700", lambda: publish(self.directory / "public.json", record))
        self.assertFalse((self.directory / "public.json").exists())
        self.assertEqual(out.read_bytes(), raw)

    def edited(self, edit, **args):
        """Write a pair, apply edit(layout, top, inputs) to its GDS and return the matching_card verdict."""
        from klayout import db
        write_gds(self.path, **args)
        layout, inputs = db.Layout(), Inputs()
        layout.read(str(self.path))
        edit(layout, layout.top_cell(), inputs)
        layout.write(str(self.path))
        return matching_card(self.path, **args, ngspice=NGSPICE)["verdict"]

    @unittest.skipUnless(NATIVE and DRC_APP, "Requires KLayout and the DRC application outside fast mode")
    def test_labels_connected_body_tap_and_tap_rules(self):
        from klayout import db
        from tools.zpdk45_drc import generate, report_counts, run
        rules, inputs = generate.load_tech(ROOT / "tech"), Inputs()

        def violations():
            run(self.path, self.directory / "pair.lyrdb", DRC_APP, timeout=60)
            return report_counts(self.directory / "pair.lyrdb", rules)[0].keys() - {"PRJ.DENSITY.1"}
        # The tall pair needs a second tap row; the long pair needs taps along the row.
        for device, (W, L, NF) in itertools.product(("nfet_core", "pfet_core"), ((800, 50, 1), (20000, 50, 1), (90, 20000, 2))):
            with self.subTest(device=device, W=W, L=L, NF=NF):
                args = dict(W=W, L=L, NF=NF, device=device)
                write_gds(self.path, **args)
                self.assertEqual(violations(), set())
                layout = self.layout()
                well = db.Region(layout.top_cell().begin_shapes_rec(layout.layer(
                    *_layer(inputs, "pwell" if device == "nfet_core" else "nwell")))).merged(True)
                self.assertEqual(well.count(), 1)
                texts = {}
                for name in ("metal1", "metal3"):
                    for shape in layout.top_cell().shapes(layout.layer(*_layer(inputs, name, "label"))).each():
                        texts[shape.text_string] = name
                self.assertEqual(texts, {pin: "metal1" if pin in ("S", "B") else "metal3" for pin in PORTS})
                self.assertEqual(read_gds(self.path, **args)[0].keys(), {"A0", "A1", "B0", "B1"})
        # Negative control: without the body implant the tap is ineffective, and both the DRC and the reader refuse.
        write_gds(self.path, W=800, L=50)
        layout = self.layout()
        layout.top_cell().shapes(layout.layer(*_layer(inputs, "pimplant"))).clear()
        layout.write(str(self.path))
        self.assertIn("PRJ.WELL.TAP.2", violations())
        self.assertRaisesRegex(GdsStructureError, "body implant", lambda: read_gds(self.path, W=800, L=50))

    @unittest.skipUnless(NATIVE, "Requires KLayout outside fast mode")
    def test_split_well_multiple_tops_and_misplaced_labels_fail(self):
        from klayout import db

        def split(layout, top, inputs, device):
            well = layout.layer(*_layer(inputs, "pwell" if device == "nfet_core" else "nwell"))
            box = db.Region(top.begin_shapes_rec(well)).bbox()
            top.shapes(well).clear()
            width = box.width() // 6
            for i in range(6):
                top.shapes(well).insert(db.Box(box.left + i * width + (40 if i else 0), box.bottom,
                                               box.right if i == 5 else box.left + (i + 1) * width, box.top))

        def move_label(layout, top, inputs):
            labels = top.shapes(layout.layer(*_layer(inputs, "metal1", "label")))
            shape = next(s for s in labels.each() if s.text_string == "B")
            shape.text = db.Text("S", shape.text.trans)

        for device in ("nfet_core", "pfet_core"):
            args = dict(self.params, device=device)
            with self.subTest(device=device):
                for edit, reason in ((lambda *a: split(*a, device), "disconnected"),
                                     (lambda l, t, i: l.create_cell("second_top"), "found 2"),
                                     (move_label, "labels")):
                    verdict = self.edited(edit, **args)
                    self.assertEqual(verdict, "FAIL", reason)
                    self.assertRaisesRegex(GdsStructureError, reason, lambda: read_gds(self.path, **args))

    @unittest.skipUnless(NATIVE, "Requires KLayout outside fast mode")
    def test_ineffective_taps_and_partial_well_defects_fail_for_both_polarities(self):
        """Reviewer counterexamples: each edit leaves a pair that must be a FAIL, never PASS or INCONCLUSIVE."""
        from klayout import db

        def flat(layout, top, inputs, name):
            return db.Region(top.begin_shapes_rec(layout.layer(*_layer(inputs, name)))).merged()

        def tap_names(device):
            return ("pwell", "pimplant", "nimplant") if device == "nfet_core" else ("nwell", "nimplant", "pimplant")

        def trim_implant(device):
            def edit(layout, top, inputs):
                implant = top.shapes(layout.layer(*_layer(inputs, tap_names(device)[1])))
                box, = (s.box for s in implant.each())
                cut = flat(layout, top, inputs, "contact") & db.Region(box)
                implant.clear()
                # Still overlaps the tap diffusion, but is clear of its contact cut.
                implant.insert(db.Box(box.left, box.bottom, cut.bbox().left - int(inputs.grid), box.top))
                tap = flat(layout, top, inputs, "active") & db.Region(box)
                self.assertFalse((tap & flat(layout, top, inputs, tap_names(device)[1])).is_empty())
                self.assertTrue((cut & flat(layout, top, inputs, tap_names(device)[1])).is_empty())
            return edit

        def shift_implant(device):
            def edit(layout, top, inputs):
                for shape in top.shapes(layout.layer(*_layer(inputs, tap_names(device)[1]))).each():
                    shape.box = shape.box.moved(shape.box.width(), 0)
                self.assertTrue((flat(layout, top, inputs, "active")
                                 & flat(layout, top, inputs, tap_names(device)[1])).is_empty())
            return edit

        def opposite_implant(device):
            return lambda layout, top, inputs: top.shapes(layout.layer(*_layer(inputs, tap_names(device)[2]))).insert(
                flat(layout, top, inputs, "active"))

        def drop_tap_cut(layout, top, inputs):
            top.shapes(layout.layer(*_layer(inputs, "contact"))).clear()

        def drop_well(device):
            return lambda layout, top, inputs: top.shapes(layout.layer(*_layer(inputs, tap_names(device)[0]))).clear()

        def split_through_active(device):
            def edit(layout, top, inputs):
                well = layout.layer(*_layer(inputs, tap_names(device)[0]))
                region = db.Region(top.begin_shapes_rec(well)).merged()
                box = region.bbox()
                active = flat(layout, top, inputs, "active")
                gated = active.interacting(active & flat(layout, top, inputs, "poly"))
                island = sorted(gated.each(), key=lambda p: p.bbox().left)[1].bbox()
                # A full-height strip through a diffusion island: two well islands, one active edge crossed.
                x = (island.left + island.right) // 2 // int(inputs.grid) * int(inputs.grid)
                region -= db.Region(db.Box(x, box.bottom, x + 30, box.top))
                top.shapes(well).clear()
                top.shapes(well).insert(region)
                self.assertEqual(db.Region(top.begin_shapes_rec(well)).merged(True).count(), 2)
                self.assertFalse((active - region).is_empty())
            return edit

        for device in ("nfet_core", "pfet_core"):
            args = dict(self.params, device=device)
            cases = {"partial-implant-clear-of-cut": trim_implant(device), "implant-edge-only": shift_implant(device),
                     "opposite-implant-over-tap": opposite_implant(device), "missing-tap-cut": drop_tap_cut,
                     "missing-well": drop_well(device), "split-through-active": split_through_active(device)}
            write_gds(self.path, **args)
            self.assertEqual(read_gds(self.path, **args)[0].keys(), {"A0", "A1", "B0", "B1"})
            for name, edit in cases.items():
                with self.subTest(device=device, case=name):
                    self.assertEqual(self.edited(edit, **args), "FAIL")
                    self.assertRaises(ValueError, lambda: read_gds(self.path, **args))

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_well_joined_only_at_a_corner_fails_but_shared_edge_passes(self):
        """Reviewer counterexample: two well halves meeting at one point carry no body tie across the joint."""
        from klayout import db

        def join(device, case):
            def edit(layout, top, inputs):
                name = "pwell" if device == "nfet_core" else "nwell"
                lay = layout.layer(*_layer(inputs, name))

                def flat(layer):
                    return db.Region(top.begin_shapes_rec(layout.layer(*_layer(inputs, layer)))).merged()
                active = flat("active")
                gated = active.interacting(active & flat("poly"))
                taps = active - gated
                bounds = db.Region(top.begin_shapes_rec(lay)).bbox()
                units = sorted((p.bbox() for p in gated.each()), key=lambda box: box.left)
                x = next((a + b) // 2 // 5 * 5 for a, b in zip((u.right for u in units), (u.left for u in units[1:]))
                         if b - a >= 50 and b < taps.bbox().left)
                y = gated.bbox().bottom
                right_y = y if case == "shared-edge" else y + 10
                shapes = top.shapes(lay)
                shapes.clear()
                for box in (db.Box(bounds.left, bounds.bottom, x - 10, bounds.top),
                            db.Box(x + 10, bounds.bottom, bounds.right, bounds.top),
                            db.Box(x - 10, y, x, y + 10), db.Box(x, right_y, x + 10, right_y + 10)):
                    shapes.insert(box)
                if case == "premerged-corner":
                    merged = db.Region(shapes).merged()
                    shapes.clear()
                    shapes.insert(merged)
            return edit

        for device in ("nfet_core", "pfet_core"):
            args = dict(W=800, L=50, NF=1, device=device)
            for case, verdict in (("shared-edge", "PASS"), ("corner-only", "FAIL"), ("premerged-corner", "FAIL")):
                with self.subTest(device=device, case=case):
                    self.assertEqual(self.edited(join(device, case), **args), verdict)
                    if verdict == "FAIL":
                        self.assertRaisesRegex(GdsStructureError, "disconnected", lambda: read_gds(self.path, **args))
                    else:
                        read_gds(self.path, **args)

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_body_strap_joined_only_at_a_corner_fails_but_shared_edge_passes(self):
        """Reviewer counterexample: a metal1 body strap in two pieces meeting at one point leaves the tap open."""
        from klayout import db

        def split(case):
            def edit(layout, top, inputs):
                cell = next(c for c in layout.each_cell() if c.name.endswith("_net_B"))
                shapes = cell.shapes(layout.layer(*_layer(inputs, "metal1")))
                strips = [s.box for s in shapes.each() if s.box.width() > 3 * s.box.height()]
                self.assertEqual(len(strips), 1)
                box, = strips
                grid = int(inputs.grid)
                x = (box.left + box.right) // 2 // grid * grid
                y = (box.bottom + box.top) // 2 // grid * grid
                self.assertTrue(box.bottom < y < box.top and box.left < x < box.right)
                shapes.erase(next(s for s in shapes.each() if s.box == box))
                low = db.Box(box.left, box.bottom, x, box.top if case == "shared-edge" else y)
                high = db.Box(x, box.bottom if case == "shared-edge" else y, box.right, box.top)
                shapes.insert(low)
                shapes.insert(high)
                if case == "premerged-corner":
                    merged = db.Region(shapes).merged()
                    shapes.clear()
                    shapes.insert(merged)
            return edit

        for device in ("nfet_core", "pfet_core"):
            args = dict(W=800, L=50, NF=1, device=device)
            for case, verdict in (("shared-edge", "PASS"), ("corner-only", "FAIL"), ("premerged-corner", "FAIL")):
                with self.subTest(device=device, case=case):
                    self.assertEqual(self.edited(split(case), **args), verdict)
                    if verdict == "FAIL":
                        self.assertRaisesRegex(GdsStructureError, "corner", lambda: read_gds(self.path, **args))
                    else:
                        read_gds(self.path, **args)

    @unittest.skipUnless(NATIVE and NGSPICE, "Requires KLayout and ngspice outside fast mode")
    def test_long_channel_tail_scales_with_one_over_l_and_never_forward_biases(self):
        W, L, NF = 90, 20000, 2
        zero = {f"m{unit.lower()}_{i}": 0.0 for unit in UNITS for i in range(NF)}
        for device in ("nfet_core", "pfet_core"):
            args = dict(W=W, L=L, NF=NF, device=device)
            with self.subTest(device=device):
                self.assertLessEqual(_spice_offsets(zero, **args, ngspice=NGSPICE)["forward_bias_v"], 0)
                # Negative control: the unscaled tail forward-biases the junction by 0.289 V (nMOS) at this size.
                with mock.patch("checks.analog.matching_card.L_REF_NM", 1e12):
                    if device == "nfet_core":
                        self.assertRaisesRegex(ForwardBiasError, r"forward-biased by 0\.2888",
                                               lambda: _spice_offsets(zero, **args, ngspice=NGSPICE))
                write_gds(self.path, **args)
                # Only a negligible gradient fits the 2 uV envelope of a 20 um channel pair.
                receipt = matching_card(self.path, **args, gx=0, ngspice=NGSPICE)
                self.assertEqual(receipt["verdict"], "PASS", receipt)
                self.assertLessEqual(receipt["metrics"]["forward_bias_v"], 0)
