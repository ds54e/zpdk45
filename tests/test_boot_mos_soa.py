# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, private evidence, transient faults and native layout checks."""

from hashlib import sha256
from importlib.util import find_spec
from itertools import product
import math
import os
from pathlib import Path
import random
import shutil
import stat
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.analog import soa_card as card
from checks.evidence_schema import FIELDS, validate_receipt
from generators.analog import boot_mos as boot
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs, ROOT
from tools.strict_io import canonical_json, parse_strict_json

NATIVE = os.environ.get("ZPDK45_TEST_MODE") != "fast"
SPICE = shutil.which(executable("ngspice"))
LAYOUT = shutil.which(executable("klayout")) and find_spec("klayout") is not None
CORNERS = [(w, boot.CORE, 50, c) for w in (90, 20000) for c in (False, True)]
CORNERS += [(1000, boot.THKOX, 180, True), (1250, boot.THKOX, 1800, True)]


class BootMosSOATests(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=ROOT / "build")))

    def test_geometry_grid_corners_and_seeded_interior(self):
        rng, inputs = random.Random(421), Inputs()
        grid_nm = inputs.grid * inputs.dbu_nm
        points = CORNERS + [(rng.randint(37, 7999) * grid_nm, boot.CORE, 50, True)]
        points += [(rng.randint(401, 499) * grid_nm, boot.THKOX, l, True) for l in (180, 1800)]
        for w, device, l, cascode in points:
            args = dict(W=w, L=l, device=device, cascode=cascode)
            with self.subTest(**args):
                first, *stack = boot.switches(**args)
                geo = boot.boot_mos(**args)
                self.assertEqual((first.device, first.W, first.L), (boot.CORE, w, 50))
                self.assertEqual(set(geo.terminals), {"IN", "G", "OUT", "CAS"} if cascode else {"IN", "G", "OUT"})
                if stack:
                    self.assertEqual((first.nodes[0], stack[0].nodes[2], stack[0].device, stack[0].L),
                                     ("MID", "MID", device, l))
                for r in geo.rectangles:
                    self.assertTrue(r.x1 < r.x2 and r.y1 < r.y2 and all(v % inputs.grid == 0 for v in boot._box(r)))

    def test_refusals_do_not_launch_a_tool(self):
        invalid = (dict(L=200), dict(L=120), dict(W=89), dict(W=20002.5), dict(W=1001),
                   dict(W=True), dict(W=math.nan), dict(L=math.inf), dict(device=boot.THKOX, L=200),
                   dict(device=boot.THKOX, W=997.5), dict(device=boot.THKOX, W=1252.5), dict(device="pfet_core"))
        with patch.object(boot.subprocess, "run", side_effect=AssertionError("unexpected tool invocation")):
            for args in invalid:
                with self.subTest(**args):
                    with self.assertRaises(ValueError):
                        boot.boot_mos(cascode=True, **args)
                    receipt = validate_receipt(card.soa_card(**args))
                    self.assertEqual(receipt["verdict"], "UNSUPPORTED")
                    self.assertTrue(receipt["limit_ids"])

    def test_cascode_pin_labels_land_on_grid_inside_their_rectangles(self):
        from klayout import db
        inputs, writer_inputs, layout = Inputs(), Inputs(), db.Layout()
        inputs.grid = writer_inputs.grid = 10  # Make the pin pads an odd number of grid steps wide.
        gds = self.work / "switch.gds"
        with patch.object(boot, "Inputs", return_value=writer_inputs):
            boot.write_views(gds, self.work / "switch.cdl", cascode=True)
        _, pins = boot._layout(inputs, boot.switches(cascode=True))
        layout.read(str(gds))
        layer = layout.layer(*boot._layer(inputs, "metal1", "label"))
        labels = [(s.text.string, s.text.trans.disp) for s in layout.top_cell().shapes(layer).each()]
        self.assertCountEqual((pin for pin, _ in labels), tuple(pins))
        for pin, point in labels:
            self.assertTrue(point.x % 10 == point.y % 10 == 0 and db.Box(*boot._box(pins[pin][0])).contains(point), pin)

    def test_mismatch_factor_and_units(self):
        first, clamp = boot.switches(W=1000, device=boot.THKOX, cascode=True)
        self.assertAlmostEqual(boot.pelgrom_sigma(first), .0032 / math.sqrt(2 * 1.0 * .05), places=14)
        self.assertAlmostEqual(boot.pelgrom_sigma(clamp), .005 / math.sqrt(2 * 1.0 * .18), places=14)

    def test_receipt_digest_mode_and_path_refusals(self):
        out = self.work / "receipt.json"
        record = card.write_receipt(out, L=200)
        digest = record.pop("sha256")
        self.assertEqual((set(record), digest), (set(FIELDS), sha256(canonical_json(record)).hexdigest()))
        record["sha256"] = digest
        raw = out.read_bytes()
        self.assertEqual((raw.count(b"\n"), raw, stat.S_IMODE(out.stat().st_mode)), (1, canonical_json(record), 0o600))
        self.assertEqual(parse_strict_json(raw, "receipt"), validate_receipt(record))
        file_link, dir_link = self.work / "link.json", self.work / "alias"
        file_link.symlink_to(self.work / "missing.json")
        dir_link.symlink_to(self.work, target_is_directory=True)
        for link in (file_link, dir_link / "out.json"):
            with self.assertRaises(ValueError):
                card.write_receipt(link, L=200)
        with self.assertRaises(FileExistsError):
            card.write_receipt(out, L=200)
        self.work.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "0700"):
            card.write_receipt(self.work / "public.json", L=200)
        self.assertEqual((set(self.work.iterdir()), out.read_bytes()), ({out, file_link, dir_link}, raw))

    def test_trace_requires_complete_finite_samples(self):
        start, end = "No. of Data Rows : 2\nTRACE_START\nIndex time v(in)\n----\n", "TRACE_END\n"
        rows = "0 0 0.1\n1 5e-11 0.2\n"
        self.assertEqual(boot._samples(start + rows + end, ("v(in)",), .05), [(0, .1), (5e-11, .2)])
        broken_rows = ("", "0 0 0.1\n", rows.replace("0.2", "nan"), rows.replace("0.2", "1e999"),
                       rows.replace("1 5e-11", "1 0"), rows.replace("1 5e-11", "2 5e-11"))
        for data in ("", start + rows, start + rows + end + end, *(start + b + end for b in broken_rows)):
            with self.assertRaises(ValueError):
                boot._samples(data, ("v(in)",), .05)

    def test_unexpected_spice_warning_fails(self):
        version = CompletedProcess([], 0, stdout="ngspice-44.2 :", stderr="")
        warning = CompletedProcess([], 0, stdout="Warning: unexpected model diagnostic\n", stderr="")
        with patch.object(boot.subprocess, "run", side_effect=[version, warning]) as run:
            receipt = card.soa_card(ngspice="stub")
        self.assertEqual(receipt["verdict"], "FAIL")
        self.assertIn("unexpected model diagnostic", receipt["summary"])
        self.assertEqual(run.call_args.kwargs["timeout"], 600)

    @unittest.skipUnless(NATIVE and SPICE, "Requires pinned ngspice outside fast mode")
    def test_live_linearity_stress_fault_and_repair(self):
        for device, length in ((boot.CORE, 50), (boot.THKOX, 180), (boot.THKOX, 1800)):
            with self.subTest(device=device, length=length):
                args = dict(W=1000, L=length, device=device, ngspice=SPICE)
                nominal, fault, repaired = (card.soa_card(case=case, **args) for case in boot.CASES)
                self.assertEqual([r["verdict"] for r in (nominal, fault, repaired)], ["PASS", "FAIL", "PASS"], fault)
                m = nominal["metrics"]
                self.assertLess(m["flat_boot"], .35 * m["flat_unboot"])
                self.assertGreater(m["flat_boot_disabled"], m["flatness_limit"])
                self.assertEqual(m["Mcascode_limit_v"], 1.15 if device == boot.CORE else 2.05)
                self.assertTrue(0 < m["soa_margin_v"] <= m["linearity_soa_margin_v"])
                for i in range(1, 8):
                    self.assertAlmostEqual(m[f"vin_{i}_v"], i/10)
                    self.assertGreater(min(m[f"ron_{tag}_{i}_ohm"] for tag in ("boot", "unboot")), 0)
                for trace, part in product((*boot.CASES, "linearity"), ("Msample", "Mcascode")):
                    self.assertGreaterEqual(min(m[f"{trace}_{part}_{pair}_peak_v"] for pair in ("Vgs", "Vds", "Vgd", "Vgb")), 0)
                self.assertEqual(m["bypass_Mcascode_Vds_peak_v"], 0)
                worst = fault["violations"][0]
                self.assertEqual((worst["transistor"], worst["terminal_pair"]), ("Msample", "Vgd"))
                self.assertAlmostEqual(worst["peak_v"], 1.25, places=6)
                self.assertAlmostEqual(worst["excess_v"], .10, places=6)
                self.assertGreaterEqual(worst["peak_time_s"], 6e-9)
                self.assertEqual(m["bypass_input_peak_v"], repaired["metrics"]["repaired_input_peak_v"])
                margin = repaired["metrics"]["soa_margin_v"]
                self.assertGreater(margin, 0)
                self.assertIn(f"{margin:+.6g} V", " ".join(fault["levers"]))

    @unittest.skipUnless(NATIVE and LAYOUT, "Requires pinned KLayout outside fast mode")
    def test_saved_views_match_isolate_bodies_and_detect_spacing_fault(self):
        from klayout import db
        from checks.mixed.substrate_erc import analyze, load
        from tools.zpdk45_drc import generate, report_counts, run
        from tools.zpdk45_lvs import run_mixed

        inputs, doc, combined = Inputs(), generate.load_tech(), db.Layout()
        gds, cdl, report, lvs = (self.work / f"switch.{ext}" for ext in ("gds", "cdl", "lyrdb", "lvsdb"))
        combined.dbu = float(inputs.dbu_nm / 1000)
        top = combined.create_cell("switches")
        for i, (w, family, length, cascode) in enumerate(CORNERS):
            args = dict(W=w, device=family, L=length, cascode=cascode)
            boot.write_views(gds, cdl, **args)
            expected = gds.read_bytes(), cdl.read_bytes()
            boot.write_views(gds, cdl, **args)
            self.assertEqual((gds.read_bytes(), cdl.read_bytes()), expected)
            findings, metrics, *_ = analyze(*load(gds))
            self.assertEqual((findings, metrics["isolated_regions"], metrics["tap_nets"]), ([], 1 + cascode, 1 + cascode))
            layout = db.Layout()
            layout.read(str(gds))
            self.assertEqual(run_mixed(gds, cdl, lvs, executable("klayout"), layout.top_cell().name, timeout=60), 0)
            cell = combined.create_cell(f"switch_{i}")
            cell.copy_tree(layout.top_cell())
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans(int(i * 20000 / inputs.dbu_nm), 0)))

        def violations():
            combined.write(str(gds))
            run(gds, report, executable("klayout"), timeout=60)
            return set(report_counts(report, doc)[0]) - {"PRJ.DENSITY.1"}

        self.assertEqual(violations(), set())
        for i in (1, 2):
            metal = top.shapes(combined.layer(*boot._layer(inputs, f"metal{i}")))
            wide = next(rule for rule in inputs.rules if rule["id"] == f"METAL{i}.5")
            width, length = (int(inputs.resolve(wide["conditions"][key]) / inputs.dbu_nm + inputs.grid)
                             for key in ("width_gt_nm", "length_gt_nm"))
            pitch = width + inputs.rule(f"METAL{i}.2") + inputs.grid
            left = int(-10000 / inputs.dbu_nm)
            for x in (left, int(left + pitch)):
                metal.insert(db.Box(x, 0, x + width, length))
        self.assertEqual(violations(), {"METAL1.5", "METAL2.5"})
