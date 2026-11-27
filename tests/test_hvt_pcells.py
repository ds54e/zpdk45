# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python HVT geometry, rule propagation and registration tests."""
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
from random import Random
import shutil
import tempfile
import unittest

from checks.pcells.sampling import SEED, number
from generators.pcells import zpdk45_pcells as api
from generators.pcells.contracts import load_contracts
from generators.pcells.hvt_rules import threshold_rules
from generators.pcells.mos import LAYOUT_OPTIONS, MOS_DEVICES, mos
from generators.pcells.tapvia import Inputs, ROOT
from tests.test_pcell_library import Cell, DB, Helper, Layout


def copy_inputs(root):
    for name in ("tech", "devices"):
        shutil.copytree(ROOT / name, root / name)


def geometry_samples(parameters, inputs):
    low = {key: spec["min"] for key, spec in parameters.items()}
    high = {key: spec["max"] for key, spec in parameters.items()}
    interior = dict(low, NF=low["NF"] + parameters["NF"]["grid"],
                    M=low["M"] + parameters["M"]["grid"])
    seeded = interior.copy()
    rng = Random(SEED)
    for key in ("W", "L"):
        step = parameters[key]["grid"]
        first, last = (inputs.resolve(point[key]) // step for point in (low, high))
        interior[key] = number((first + last) // 2 * step)
        seeded[key] = number(rng.randint(first + 1, last - 1) * step)
    # Exercise each maximum without drawing the largest NF-by-M array.
    return (low, dict(low, W=high["W"], L=high["L"]), dict(low, NF=high["NF"]),
            dict(low, M=high["M"]), interior, seeded)


class HVTCellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = Inputs()
        cls.rules = threshold_rules(cls.inputs)
        cls.contracts = {name: doc for name, doc in load_contracts().items() if doc["threshold"] == "hvt"}

    def test_library_registers_both_contracts_and_layout_options(self):
        library = api.register(DB, ROOT)
        declarations = library.layout().declarations
        self.assertEqual(set(self.contracts), {"nfet_hvt", "pfet_hvt"})
        for name in self.contracts:
            params = declarations[name].params
            self.assertEqual([p.name for p in params], ["W", "L", "NF", "M", "drawn_m", "dummies"])
            self.assertEqual([p.type for p in params], [Helper.TypeDouble] * 2 + [Helper.TypeInt] * 2
                             + [Helper.TypeString] * 2)
            defaults = api.defaults(ROOT, name, self.contracts[name])
            self.assertEqual({p.name: p.default for p in params}, defaults)
            for p in params[-2:]:
                self.assertEqual(p.choices, [("off", "off"), ("on", "on")])
            self.assertTrue(api.create(Layout(), name, {}).rectangles)

    def test_nonmarker_geometry_and_body_access_match_core(self):
        for (name, contract), (drawn, dummies) in product(self.contracts.items(), product(("off", "on"), repeat=2)):
            p = dict(W=92.5, L=52.5, NF=3, M=4, drawn_m=drawn, dummies=dummies)
            with self.subTest(name=name, drawn=drawn, dummies=dummies):
                hvt, core = (mos(device, **p) for device in (name, contract["core"]))
                hvt_mark, svt_mark = (self.rules.drawings[self.rules.markers[k]] for k in ("hvt", "svt"))
                marks = [r for r in hvt.rectangles if (r.layer, r.datatype) == hvt_mark]
                self.assertEqual(len(marks), p["NF"] * (p["M"] if drawn == "on" else 1))
                self.assertTrue(all((r.layer, r.datatype) != svt_mark for r in hvt.rectangles))
                self.assertEqual(tuple(r for r in hvt.rectangles if (r.layer, r.datatype) != hvt_mark),
                                 tuple(r for r in core.rectangles if (r.layer, r.datatype) != svt_mark))
                self.assertEqual(hvt.terminals, core.terminals)
                (body,) = hvt.terminals["B"]
                self.assertEqual((body.layer, body.datatype), self.rules.drawings[contract["well"]])
                self.assertEqual(self.inputs.tap_layers(contract["body_tap"])["well"], contract["well"])

    def draw_mos(self, device, root, parameters):
        geometry = mos(device, root=root, **parameters)
        self.assertTrue(geometry.rectangles, "Missing drawing rectangles")
        self.assertEqual(set(geometry.terminals), {"D", "G", "S", "B"})
        for terminal, rectangles in geometry.terminals.items():
            self.assertTrue(rectangles, f"Missing {terminal} access rectangles")
        return geometry

    def assert_geometry_equal(self, actual, expected):
        self.assertEqual(actual.rectangles, expected.rectangles, "Drawing rectangles differ")
        self.assertEqual(actual.terminals, expected.terminals, "Terminal access differs")

    def test_geometry_without_io_rules_across_layout_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            absent, invalid = (Path(tmp) / name for name in ("absent", "invalid"))
            for root in (absent, invalid):
                copy_inputs(root)
                (root / "tech/thkox.json").unlink(missing_ok=True)
            self.assertFalse((absent / "tech/thkox.json").exists())
            invalid_file = invalid / "tech/thkox.json"
            invalid_file.write_text("{\n")
            with self.assertRaises(json.JSONDecodeError):
                json.loads(invalid_file.read_text())

            contracts = load_contracts(ROOT)
            options = tuple(product(LAYOUT_OPTIONS["drawn_m"], LAYOUT_OPTIONS["dummies"]))
            for device in MOS_DEVICES:
                cases = geometry_samples(contracts[device]["parameters"], self.inputs)
                for case, (drawn_m, dummies) in product(cases, options):
                    params = dict(case, drawn_m=drawn_m, dummies=dummies)
                    with self.subTest(device=device, **params):
                        reference = self.draw_mos(device, ROOT, params)
                        for root in (absent, invalid):
                            with self.subTest(io_rules=root.name):
                                geometry = self.draw_mos(device, root, params)
                                self.assert_geometry_equal(geometry, reference)

    def test_geometry_comparison_uses_the_supplied_root(self):
        hvt = "nfet_hvt"
        contract = self.contracts[hvt]
        core = contract["core"]
        params = {key: spec["min"] for key, spec in contract["parameters"].items()}
        params.update(drawn_m="off", dummies="on")
        reference = {device: self.draw_mos(device, ROOT, params) for device in (hvt, core)}
        marker = self.rules.drawings[self.rules.markers["hvt"]]
        dbu = self.inputs.dbu_nm

        def marker_top(geometry):
            (mark,) = (r for r in geometry.rectangles if (r.layer, r.datatype) == marker)
            return mark.y2 * dbu

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_inputs(root)
            for device, geometry in reference.items():
                with self.subTest(device=device, enclosure="intact", **params):
                    self.assert_geometry_equal(self.draw_mos(device, root, params), geometry)

            path = root / "tech/hvt.json"
            original = path.read_bytes()
            extension = json.loads(original)
            enclosure = next(rule for rule in extension["rules"] if rule["id"] == "PRJ.VTH.3")
            original_enclosure = enclosure["value"]
            with self.subTest(device=hvt, control="reference marker top", **params):
                self.assertEqual(marker_top(reference[hvt]), params["W"] + original_enclosure)
            large_enclosure = float((self.inputs.rule("ACTIVE.3") + self.inputs.grid) * dbu)
            one_step_enclosure = original_enclosure + float(self.rules.grid_nm)

            for margin in (large_enclosure, one_step_enclosure):
                enclosure["value"] = margin
                path.write_text(json.dumps(extension))
                with self.subTest(device=hvt, enclosure_nm=margin, **params):
                    changed = self.draw_mos(hvt, root, params)
                    self.assertEqual(marker_top(changed), params["W"] + margin)
                    if margin == one_step_enclosure:
                        self.assertEqual(changed.terminals, reference[hvt].terminals)
                        mismatch = "Drawing rectangles differ"
                    else:
                        self.assertNotEqual(changed.terminals["B"], reference[hvt].terminals["B"])
                        mismatch = "Drawing rectangles differ|Terminal access differs"
                    with self.assertRaisesRegex(AssertionError, mismatch):
                        self.assert_geometry_equal(changed, reference[hvt])
                with self.subTest(device=core, enclosure_nm=margin, **params):
                    self.assert_geometry_equal(self.draw_mos(core, root, params), reference[core])

            path.write_bytes(original)
            for device, geometry in reference.items():
                with self.subTest(device=device, enclosure="restored", **params):
                    self.assert_geometry_equal(self.draw_mos(device, root, params), geometry)

        with self.subTest(device=hvt, control="swapped D and S access", **params):
            good = reference[hvt]
            access = dict(good.terminals)
            self.assertNotEqual(access["D"], access["S"])
            access["D"], access["S"] = access["S"], access["D"]
            swapped = replace(good, terminals=access)
            self.assertIs(swapped.rectangles, good.rectangles)
            with self.assertRaisesRegex(AssertionError, "Terminal access differs"):
                self.assert_geometry_equal(swapped, good)

    def test_invalid_values_are_refused_before_insertion(self):
        library = api.register(DB, ROOT)
        for name, contract in self.contracts.items():
            defaults = api.defaults(ROOT, name, contract)
            cases = [("dummies", True), ("drawn_m", "ON")]
            for key, spec in contract["parameters"].items():
                lo, hi, grid = (spec[k] for k in ("min", "max", "grid"))
                cases.extend((key, float(value)) for value in (lo - grid, hi + grid, lo + grid / 2))
            for key, value in cases:
                with self.subTest(name=name, key=key, value=value):
                    p = dict(defaults, **{key: value})
                    with self.assertRaisesRegex(ValueError, key):
                        api.create(Layout(), name, p)
                    declaration = library.layout().declarations[name]
                    declaration.layout, declaration.cell = Layout(), Cell()
                    for param, val in p.items():
                        setattr(declaration, param, val)
                    with self.assertRaisesRegex(ValueError, key):
                        declaration.produce_impl()
                    self.assertEqual(declaration.cell.rectangles, [])

    def test_reads_updated_marker_dimensions_and_inherited_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_inputs(root)
            path = root / "tech/hvt.json"
            extension = json.loads(path.read_text())
            updates = {"PRJ.VTH.1": 85, "PRJ.VTH.2": 500, "PRJ.VTH.3": 12.5}
            for rule in extension["rules"]:
                if rule["id"] in updates:
                    rule["value"] = updates[rule["id"]]
            path.write_text(json.dumps(extension))
            contract_path = root / "devices/nfet_core.json"
            core = json.loads(contract_path.read_text())
            p = dict(W=core["parameters"]["W"]["min"], L=core["parameters"]["L"]["min"],
                     NF=2, M=2, drawn_m="on")
            original_min = p["W"]
            changed_min = original_min + float(self.rules.grid_nm)
            core["parameters"]["W"]["min"] = changed_min
            contract_path.write_text(json.dumps(core))
            with self.assertRaisesRegex(ValueError, "W is outside its range or grid"):
                mos("nfet_hvt", root=root, **p)
            p["W"] = changed_min
            self.assertEqual(api.defaults(root, "nfet_hvt", api.contracts(root)["nfet_hvt"])["W"], changed_min)
            geometry = mos("nfet_hvt", root=root, **p)
            marker = self.rules.drawings[self.rules.markers["hvt"]]
            rectangles = sorted((r for r in geometry.rectangles if (r.layer, r.datatype) == marker),
                                key=lambda r: r.x1)
            self.assertEqual(len(rectangles), p["NF"] * p["M"])
            dbu = self.inputs.dbu_nm
            for r in rectangles:
                self.assertEqual((r.x2 - r.x1) * dbu, updates["PRJ.VTH.1"])
                self.assertEqual(-r.y1 * dbu, updates["PRJ.VTH.3"])
                self.assertEqual(r.y2 * dbu, changed_min + updates["PRJ.VTH.3"])
            for a, b in zip(rectangles, rectangles[1:]):
                self.assertGreaterEqual((b.x1 - a.x2) * dbu, updates["PRJ.VTH.2"])

            enclosure = next(rule for rule in extension["rules"] if rule["id"] == "PRJ.VTH.3")
            enclosure["value"] = float((self.inputs.rule("ACTIVE.3") + self.inputs.grid) * dbu)
            path.write_text(json.dumps(extension))
            for name, drawn in product(self.contracts, ("off", "on")):
                with self.subTest(name=name, drawn_m=drawn):
                    expanded = mos(name, root=root, **dict(p, drawn_m=drawn))
                    (body,) = expanded.terminals["B"]
                    marks = [r for r in expanded.rectangles if (r.layer, r.datatype) == marker]
                    self.assertEqual(len(marks), p["NF"] * (p["M"] if drawn == "on" else 1))
                    self.assertEqual(max(r.y2 for r in marks) * dbu, changed_min + enclosure["value"])
                    for r in marks:
                        self.assertLessEqual(body.x1, r.x1)
                        self.assertLessEqual(body.y1, r.y1)
                        self.assertGreaterEqual(body.x2, r.x2)
                        self.assertGreaterEqual(body.y2, r.y2)
