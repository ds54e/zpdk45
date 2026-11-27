# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The 1.1 MOS interface, its physical limits and its installed inputs."""

import json
from fractions import Fraction
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from generators.klayout.pdk import install_inputs
from generators.pcells.contracts import load_contracts
from generators.pcells.hvt_rules import load_rules
from generators.pcells.mos import mos
from tests.test_stdcell_gds import geometry


ROOT = Path(__file__).resolve().parents[1]
N_CORE = "devices/nfet_core.json"
P_CORE = "devices/pfet_core.json"
N_HVT = "devices/hvt/nfet_hvt.json"
P_HVT = "devices/hvt/pfet_hvt.json"
BASE_RULES = "tech/rules.json"
HVT_RULES = "tech/hvt.json"
THKOX_RULES = "tech/thkox.json"
LAYERS = "tech/layers.json"


def read(path):
    return json.loads(path.read_text())


def by_key(rows, key, value):
    return next(row for row in rows if row[key] == value)


def coupon_cells(path):
    """Find each flat structure and its rectangle records in the coupon GDS."""
    data = path.read_bytes()
    cells = {}
    pos = 0
    while pos < len(data):
        size, kind, _ = struct.unpack_from(">HBB", data, pos)
        if size < 4 or size % 2 or pos + size > len(data):
            raise ValueError("Invalid coupon GDS record")
        end = pos + size
        if kind == 3:  # UNITS: the second GDS real gives metres per database unit.
            real = data[pos + 12:end]
            mantissa = int.from_bytes(real[1:], "big") / 2**56
            dbu_nm = mantissa * 16**(real[0] - 64) * 1e9
        elif kind == 6:  # STRNAME
            name = data[pos + 4:end].rstrip(b"\0").decode("ascii")
            start = end
        elif kind == 7:  # ENDSTR
            cells[name], _ = geometry(data[start:pos])
        pos = end
    return dbu_nm, cells


def intersection(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def margins(outer, inner):
    return (inner[0] - outer[0], inner[1] - outer[1],
            outer[2] - inner[2], outer[3] - inner[3])


class PhysicalInterface(unittest.TestCase):
    def assert_effective_rule_count(self, rules):
        rows = [row for path in (BASE_RULES, HVT_RULES, THKOX_RULES)
                for row in read(ROOT / path)["rules"]]
        superseded = {row["supersedes"] for row in rows if "supersedes" in row}
        self.assertEqual(len(rules), len(rows) - len(superseded))

    def test_resolved_interfaces(self):
        devices = load_contracts()
        self.assertEqual(set(devices), {"nfet_core", "pfet_core", "nfet_hvt", "pfet_hvt"})
        class_keys = set()
        public = []
        for prefix, well, implant, tap in [("nfet", "pwell", "nimplant", "ptap"),
                                          ("pfet", "nwell", "pimplant", "ntap")]:
            core = read(ROOT / "devices" / (prefix + "_core.json"))
            for suffix, marker in [("core", "vtg"), ("hvt", "vth")]:
                name = prefix + "_" + suffix
                dev = devices[name]
                self.assertEqual(dev["core"], core["name"])
                self.assertEqual(dev["threshold"], "hvt" if suffix == "hvt" else "svt")
                self.assertEqual(dev["terminals"], core["terminals"])
                self.assertIn("external tap", dev["terminals"][3]["role"])
                self.assertEqual(dev["class_key"], (well, implant, marker))
                self.assertEqual(dev["body_tap"], tap)
                class_keys.add(dev["class_key"])
                self.assertEqual(set(dev["layers"]), (set(core["layers"]) - {"vtg"}) | {marker})
                self.assertEqual(dev["spice_model"], name)
                self.assertEqual(dev["spice_wrapper"], name + "_x")
                public.extend([dev["spice_model"], dev["spice_wrapper"]])
                self.assertEqual(dev["width_semantics"], "per_finger")
                for key, limits in {"W": (90, 20000, 2.5), "L": (50, 20000, 2.5),
                                    "NF": (1, 64, 1), "M": (1, 100, 1)}.items():
                    axis = dev["parameters"][key]
                    self.assertEqual(tuple(axis[k] for k in ("min", "max", "grid")), limits)
                    self.assertEqual(axis["unit"], core["parameters"][key]["unit"])
                self.assertEqual(dev["spice"], {
                    "length_unit": "m", "w_factors": ("W", "NF"), "l_parameter": "L",
                    "metres_per_nm": 1e-9, "multiplier": "M",
                    "optional_junction_totals": ("as", "ad", "ps", "pd"),
                })
        self.assertEqual(len(class_keys), 4)
        self.assertEqual(len(set(public)), len(public))

    def test_effective_rules(self):
        tech = load_rules()
        self.assertEqual(tech.grid_nm, Fraction(5, 2))
        self.assertEqual({k: tech.drawings[v] for k, v in tech.markers.items()},
                         {"hvt": (7, 0), "svt": (6, 0)})
        base = {r["id"]: r for r in read(ROOT / "tech/rules.json")["rules"]}
        del base["PRJ.VTG.1"]
        self.assertNotIn("PRJ.VTG.1", tech.rules)
        self.assertEqual({k: tech.rules[k] for k in base}, base)
        additions = {rid: rule for rid, rule in tech.rules.items() if rid not in base}
        self.assert_effective_rule_count(tech.rules)
        coverage = additions["PRJ.VT.1"]
        self.assertEqual(coverage["kind"], "whole_gate_single_marker")
        self.assertEqual(coverage["supersedes"], "PRJ.VTG.1")
        self.assertIs(coverage["other_marker_overlap_allowed"], False)
        self.assertEqual(coverage["layers"], ["gate"])
        self.assertEqual(set(coverage["relative_to"]), {"vth", "vtg"})
        self.assertEqual(coverage["device_markers"], {"var_nmos": "vtg"})
        self.assertEqual(coverage["excluded_layers"], ["thkox"])
        for rule in additions.values():
            self.assertEqual(rule["provenance"]["class"], "PROJECT_VALUE")
            self.assertTrue(rule["provenance"]["justification"].strip())
        spacing = additions["PRJ.VTH.2"]
        enclosure = additions["PRJ.VTH.3"]
        self.assertEqual(spacing["kind"], "space")
        self.assertEqual(spacing["layers"], ["vth"])
        self.assertEqual(set(spacing["relative_to"]), {"vtg", "vth"})
        self.assertEqual(enclosure["kind"], "enclosure")
        self.assertEqual(enclosure["relative_to"], ["gate"])

    def test_io_dimensions_do_not_change_thin_oxide_pcells(self):
        # Two short gates make a mistaken width, enclosure or large spacing
        # visible in the rectangles even when the nominal spacing values agree.
        params = dict(W=90, L=50, NF=2, M=2, drawn_m="on")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("tech", "devices"):
                shutil.copytree(ROOT / folder, root / folder)
            path = root / THKOX_RULES
            oxide = read(path)
            for rule in oxide["rules"]:
                if rule["unit"] == "nm":
                    rule["value"] += 1000
            path.write_text(json.dumps(oxide))
            for device in ("nfet_core", "pfet_core", "nfet_hvt", "pfet_hvt"):
                with self.subTest(device=device):
                    self.assertEqual(mos(device, root=root, **params), mos(device, **params))

    def test_effective_rule_count_rejects_dropped_rule(self):
        rules = load_rules().rules
        self.assert_effective_rule_count(rules)
        del rules["PRJ.THKOX.1"]
        with self.assertRaises(AssertionError):
            self.assert_effective_rule_count(rules)

    def test_hand_drawn_marker_dimensions(self):
        # The four flat cells use the same geometry for both well polarities.
        tech = load_rules()
        devices = load_contracts()
        hvt, svt = tech.markers["hvt"], tech.markers["svt"]
        dims = {r["kind"]: r["value"] for r in tech.rules.values() if r["layers"] == [hvt]}
        dbu_nm, cells = coupon_cells(ROOT / "tests/fixtures/threshold-coupons.gds")
        expected_dbu = Fraction(str(read(ROOT / LAYERS)["database_unit_nm"]["value"]))
        self.assertAlmostEqual(dbu_nm, expected_dbu, places=12)
        couples = [(devices[name], neighbor) for name in ("nfet_hvt", "pfet_hvt")
                   for neighbor in (hvt, svt)]
        self.assertEqual(set(cells), {f"{dev['well']}_{neighbor}" for dev, neighbor in couples})

        for dev, neighbor in couples:
            name = f"{dev['well']}_{neighbor}"
            with self.subTest(cell=name):
                shapes = cells[name]
                self.assertEqual(sum(shapes.values()), 7)

                def boxes(layer):
                    return sorted(tuple(edge * expected_dbu for edge in shape[2:])
                                  for shape in shapes.elements() if shape[:2] == tech.drawings[layer])

                self.assertTrue(all(edge * expected_dbu % tech.grid_nm == 0
                                    for shape in shapes for edge in shape[2:]))
                active, = boxes("active")
                well, = boxes(dev["well"])
                implant, = boxes(dev["implant"])
                self.assertEqual(intersection(implant, active), active)
                first_poly, second_poly = boxes("poly")
                first_gate, second_gate = (intersection(poly, active)
                                           for poly in (first_poly, second_poly))
                for gate in (first_gate, second_gate):
                    self.assertEqual(gate[2] - gate[0], dev["parameters"]["L"]["min"])
                    self.assertEqual(gate[3] - gate[1], dev["parameters"]["W"]["min"])

                markers = sorted((box, layer) for layer in (hvt, svt) for box in boxes(layer))
                (left, first_layer), (right, second_layer) = markers
                self.assertEqual((first_layer, second_layer), (hvt, neighbor))
                self.assertEqual(intersection(well, left), left)
                self.assertEqual(intersection(well, right), right)
                self.assertEqual(intersection(left, first_gate), first_gate)
                self.assertEqual(intersection(right, second_gate), second_gate)
                self.assertIsNone(intersection(right, first_gate))
                self.assertIsNone(intersection(left, second_gate))

                self.assertEqual(second_gate[0] - first_gate[2], tech.rules["POLY.2"]["value"])
                self.assertEqual(min(left[2] - left[0], left[3] - left[1]), dims["width"])
                self.assertEqual(margins(left, first_gate), (dims["enclosure"],) * 4)
                self.assertEqual(right[0] - left[2], dims["space"])
                self.assertGreaterEqual(min(margins(right, second_gate)), dims["enclosure"])

    def test_installed_readers_relocate(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit = Path(tmp) / "relocated-kit"
            install_inputs(kit)
            # Isolated import with only the moved kit added to the search path.
            code = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from generators.pcells import contracts, hvt_rules
for module in (contracts, hvt_rules):
    assert Path(module.__file__).is_relative_to(Path.cwd())
devices = contracts.load_contracts()
assert devices['nfet_hvt']['marker'] == devices['pfet_hvt']['marker'] == 'vth'
rules = hvt_rules.load_rules().rules
assert 'PRJ.VTG.1' not in rules and rules['PRJ.VT.1']['supersedes'] == 'PRJ.VTG.1'
"""
            subprocess.run([sys.executable, "-IB", "-c", code], cwd=kit, check=True)


class InvalidPhysicalInputs(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in ("tech", "devices"):
            shutil.copytree(ROOT / folder, self.root / folder)

    def edit(self, path, edit):
        path = self.root / path
        doc = read(path)
        edit(doc)
        path.write_text(json.dumps(doc))

    def reject_edits(self, path, load, message, cases):
        for label, edit in cases:
            with self.subTest(case=label):
                shutil.copyfile(ROOT / path, self.root / path)
                self.edit(path, edit)
                with self.assertRaisesRegex(ValueError, message):
                    load(self.root)

    def assert_cycle_rejected(self, message):
        # A regression in either visited-set check must fail within a bounded time.
        code = """
import sys
from generators.pcells.contracts import load_contracts
try:
    load_contracts(sys.argv[1])
except ValueError as error:
    print(error)
else:
    raise AssertionError("The cyclic input was accepted")
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)],
                                cwd=ROOT, check=True, capture_output=True, text=True, timeout=5)
        self.assertIn(message, result.stdout)

    def test_parent_range_is_live(self):
        self.edit(N_CORE, lambda d: d["parameters"]["W"].update(min=92.5))
        devices = load_contracts(self.root)
        self.assertEqual(devices["nfet_hvt"]["parameters"]["W"]["min"], 92.5)
        self.assertEqual(devices["pfet_hvt"]["parameters"]["W"]["min"], 90)

    def test_cycle_in_parameter_references(self):
        self.edit(N_CORE, lambda d: d["parameters"].update(
            W={"reference": {"device": "nfet_hvt", "parameter": "W"}}))
        self.assert_cycle_rejected("Cyclic parameter")

    def test_cycle_in_interface_references(self):
        self.edit(N_HVT, lambda d: d.update(interface_from="pfet_hvt"))
        self.edit(P_HVT, lambda d: d.update(interface_from="nfet_hvt"))
        self.assert_cycle_rejected("Cyclic interface")

    def test_duplicate_device_name(self):
        shutil.copyfile(self.root / N_HVT, self.root / "devices/nfet_hvt.json")
        with self.assertRaisesRegex(ValueError, "Duplicate device name or filename mismatch"):
            load_contracts(self.root)

    def test_device_filename_mismatch(self):
        (self.root / N_HVT).rename(self.root / "devices/hvt/wrong_filename.json")
        with self.assertRaisesRegex(ValueError, "Duplicate device name or filename mismatch"):
            load_contracts(self.root)

    def test_unknown_interface_reference(self):
        self.edit(N_HVT, lambda d: d.update(interface_from="missing_core"))
        with self.assertRaisesRegex(ValueError, "Unknown interface reference"):
            load_contracts(self.root)

    def test_invalid_hvt_interface_declaration(self):
        self.reject_edits(N_HVT, load_contracts, "Invalid HVT interface declaration", [
            ("extra field", lambda d: d.update(width_semantics="per_finger")),
            ("missing field", lambda d: d.pop("spice_wrapper")),
            ("schema version", lambda d: d.update(schema_version=2)),
            ("SVT declaration", lambda d: d.update(threshold="svt")),
        ])

    def test_invalid_parameter_type_unit_or_grid(self):
        self.reject_edits(N_CORE, load_contracts, "Invalid type, unit or grid", [
            ("type", lambda d: d["parameters"]["W"].update(type="integer")),
            ("unit", lambda d: d["parameters"]["W"].update(unit="um")),
            ("grid", lambda d: d["parameters"]["W"].update(grid=1)),
            ("boolean grid", lambda d: d["parameters"]["NF"].update(grid=True)),
        ])

    def test_invalid_parameter_range(self):
        self.reject_edits(P_CORE, load_contracts, "Invalid range", [
            ("string bound", lambda d: d["parameters"]["W"].update(min="90")),
            ("boolean bound", lambda d: d["parameters"]["NF"].update(min=True)),
            ("zero bound", lambda d: d["parameters"]["W"].update(min=0)),
            ("negative bound", lambda d: d["parameters"]["W"].update(min=-2.5)),
            ("reversed bounds", lambda d: d["parameters"]["W"].update(max=87.5)),
            ("off-grid bound", lambda d: d["parameters"]["L"].update(max=19999)),
        ])

    def test_invalid_parameter_reference(self):
        reference = {"device": "nfet_core", "parameter": "W"}
        specs = [
            ("extra spec field", {"reference": reference, "unit": "nm"}),
            ("extra reference field", {"reference": {**reference, "unit": "nm"}}),
            ("wrong axis", {"reference": {**reference, "parameter": "L"}}),
            ("unknown device", {"reference": {**reference, "device": "missing_core"}}),
        ]
        self.reject_edits(P_CORE, load_contracts, "Invalid parameter reference", [
            (label, lambda d, spec=spec: d["parameters"].update(W=spec))
            for label, spec in specs
        ])

    def test_invalid_core_interface(self):
        self.reject_edits(N_CORE, load_contracts, "Expected core MOS interface", [
            ("missing SPICE model", lambda d: d.pop("spice_model")),
            ("width semantics", lambda d: d.update(width_semantics="total")),
            ("parameter axes", lambda d: d["parameters"].pop("M")),
        ])

    def test_duplicate_class_key(self):
        self.edit(P_HVT, lambda d: d.update(interface_from="nfet_core"))
        with self.assertRaisesRegex(ValueError, "Duplicate MOS class key"):
            load_contracts(self.root)

    def test_invalid_public_names(self):
        self.reject_edits(P_HVT, load_contracts, "Invalid or duplicate public MOS name", [
            ("other device's wrapper", lambda d: d.update(spice_model="nfet_core_x")),
            ("wrapper equals model", lambda d: d.update(spice_wrapper="pfet_hvt")),
            ("wrapper equals device", lambda d: d.update(spice_wrapper="pfet_hvt",
                                                        spice_model="separate_model")),
            ("invalid name pattern", lambda d: d.update(spice_wrapper="9pfet_hvt_x")),
        ])

    def test_unknown_device_layer(self):
        self.reject_edits(N_CORE, load_contracts, "Unknown layer", [
            ("drawing layer", lambda d: d["layers"].append("nonexistent")),
            ("terminal layer", lambda d: d["terminals"][0].update(layer="nonexistent")),
        ])

    def test_terminal_order(self):
        self.edit(N_CORE, lambda d: d["terminals"].reverse())
        with self.assertRaisesRegex(ValueError, "Invalid MOS terminals"):
            load_contracts(self.root)

    def test_invalid_core_layers(self):
        self.reject_edits(N_CORE, load_contracts, "Ambiguous core MOS layers", [
            ("body on a non-well layer", lambda d: d["terminals"][-1].update(layer="metal1")),
            ("well missing", lambda d: d["layers"].remove("pwell")),
            ("implant missing", lambda d: d["layers"].remove("nimplant")),
            ("two implants", lambda d: d["layers"].append("pimplant")),
            ("SVT marker missing", lambda d: d["layers"].remove("vtg")),
            ("two markers", lambda d: d["layers"].append("vth")),
        ])

    def test_one_core_pair_is_incomplete(self):
        for path in (P_CORE, P_HVT):
            (self.root / path).unlink()
        with self.assertRaisesRegex(ValueError, "Expected one HVT variant of each core"):
            load_contracts(self.root)

    def test_core_without_a_variant(self):
        core = read(self.root / N_CORE)
        core.update(name="unpaired_core", spice_model="unpaired_core")
        core["layers"].remove("nimplant")
        core["layers"].append("pimplant")
        (self.root / "devices/unpaired_core.json").write_text(json.dumps(core))
        with self.assertRaisesRegex(ValueError, "Expected one HVT variant of each core"):
            load_contracts(self.root)

    def test_invalid_technology_schema(self):
        self.edit(HVT_RULES, lambda d: d.update(schema_version=2))
        with self.assertRaisesRegex(ValueError, "Unsupported threshold rule schema"):
            load_rules(self.root)

    def test_invalid_marker_layers(self):
        self.reject_edits(HVT_RULES, load_rules, "Unknown threshold marker layer or family", [
            ("unknown layer", lambda d: d["markers"].update(hvt="unknown")),
            ("extra family", lambda d: d["markers"].update(other="vtg")),
        ])

    def test_marker_drawings_share_a_layer(self):
        def share_drawing(doc):
            svt = by_key(doc["layers"], "name", "vtg")
            hvt = by_key(doc["layers"], "name", "vth")
            hvt.update(gds_layer=svt["gds_layer"])

        self.edit(LAYERS, share_drawing)
        with self.assertRaisesRegex(ValueError, "Threshold markers share a drawing layer"):
            load_rules(self.root)

    def test_invalid_manufacturing_grid(self):
        # A 1 nm database unit would make the 2.5 nm grid inexpressible.
        self.edit(LAYERS, lambda d: d["database_unit_nm"].update(value=1))
        with self.assertRaisesRegex(ValueError, "Invalid manufacturing grid"):
            load_rules(self.root)

    def test_non_positive_manufacturing_grid(self):
        self.reject_edits(BASE_RULES, load_rules, "Invalid manufacturing grid", [
            ("zero grid", lambda d: by_key(d["rules"], "id", "GRID.1").update(value=0)),
            ("negative grid", lambda d: by_key(d["rules"], "id", "GRID.1").update(value=-2500)),
        ])

    def test_duplicate_base_rule_id(self):
        self.edit(BASE_RULES, lambda d: d["rules"].append(d["rules"][0]))
        with self.assertRaisesRegex(ValueError, "Duplicate base rule ID"):
            load_rules(self.root)

    def reject_rule_edits(self, kind, message, cases):
        self.reject_edits(HVT_RULES, load_rules, message, [
            (label, lambda d, edit=edit: edit(by_key(d["rules"], "kind", kind)))
            for label, edit in cases
        ])

    def test_duplicate_extension_rule_id(self):
        self.reject_rule_edits("width", "Duplicate rule ID", [
            ("base ID", lambda r: r.update(id="VT.1")),
            ("extension ID", lambda r: r.update(id="PRJ.VTH.2")),
        ])

    def test_reintroducing_replaced_rule_id(self):
        def reuse_removed_id(doc):
            rules = doc["rules"]
            coverage = by_key(rules, "kind", "whole_gate_single_marker")
            rules.remove(coverage)
            rules.insert(0, coverage)
            by_key(rules, "kind", "width").update(id="PRJ.VTG.1")

        self.edit(HVT_RULES, reuse_removed_id)
        with self.assertRaisesRegex(ValueError, "Duplicate rule ID"):
            load_rules(self.root)

    def test_unknown_rule_kind(self):
        self.reject_rule_edits("whole_gate_single_marker", "Unexpected or repeated threshold rule kind", [
            ("unknown kind", lambda r: r.update(kind="marker_required")),
        ])

    def test_repeated_rule_kind(self):
        def repeat_width(doc):
            width = by_key(doc["rules"], "kind", "width")
            doc["rules"].append({**width, "id": "PRJ.VTH.EXTRA"})

        self.edit(HVT_RULES, repeat_width)
        with self.assertRaisesRegex(ValueError, "Unexpected or repeated threshold rule kind"):
            load_rules(self.root)

    def test_missing_rule_kind(self):
        self.edit(HVT_RULES, lambda d: d["rules"].remove(by_key(d["rules"], "kind", "width")))
        with self.assertRaisesRegex(ValueError, "Incomplete threshold rules"):
            load_rules(self.root)

    def test_invalid_rule_layers(self):
        self.reject_rule_edits("width", "Unknown layer", [
            ("unknown subject", lambda r: r.update(layers=["unknown"])),
            ("unknown comparison layer", lambda r: r.update(relative_to=["unknown"])),
        ])
        self.reject_rule_edits("space", "Invalid layer scope", [
            ("missing comparison layer", lambda r: r.update(relative_to=["vth"])),
            ("repeated comparison layer", lambda r: r["relative_to"].append("vtg")),
        ])

    def test_missing_project_reason(self):
        self.reject_rule_edits("enclosure", "Missing project reason", [
            ("non-project classification", lambda r: r["provenance"].update({"class": "SOURCE"})),
            ("blank justification", lambda r: r["provenance"].update(justification="  ")),
        ])

    def test_invalid_coverage_replacement_fields(self):
        self.reject_rule_edits("whole_gate_single_marker", "Invalid coverage replacement", [
            ("incorrect replaced ID", lambda r: r.update(supersedes="VT.1")),
            ("other marker overlap", lambda r: r.update(other_marker_overlap_allowed=True)),
            ("numeric value", lambda r: r.update(value=70)),
            ("dimension unit", lambda r: r.update(unit="nm")),
        ])

    def test_missing_coverage_rule_to_replace(self):
        self.edit(BASE_RULES, lambda d: d["rules"].remove(by_key(d["rules"], "id", "PRJ.VTG.1")))
        with self.assertRaisesRegex(ValueError, "Invalid coverage replacement"):
            load_rules(self.root)

    def test_invalid_coverage_exceptions(self):
        message = "Invalid varactor marker or thick-oxide exclusion"
        self.reject_rule_edits("whole_gate_single_marker", message, [
            ("varactor assigned to HVT", lambda r: r.update(device_markers={"var_nmos": "vth"})),
            ("thick oxide allowed", lambda r: r.update(excluded_layers=[])),
        ])

    def test_missing_thick_oxide_drawing(self):
        self.edit(LAYERS, lambda d: d["layers"].remove(by_key(d["layers"], "name", "thkox")))
        with self.assertRaisesRegex(ValueError, "Invalid varactor marker or thick-oxide exclusion"):
            load_rules(self.root)

    def test_invalid_marker_dimensions(self):
        self.reject_rule_edits("width", "Expected a positive on-grid dimension in nm", [
            ("incorrect unit", lambda r: r.update(unit="pm")),
            ("non-numeric", lambda r: r.update(value="70")),
            ("boolean", lambda r: r.update(value=True)),
            ("zero", lambda r: r.update(value=0)),
            ("negative", lambda r: r.update(value=-70)),
            ("off grid", lambda r: r.update(value=69)),
            ("supersedes a base rule", lambda r: r.update(supersedes="VT.1")),
        ])
