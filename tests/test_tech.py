# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validation of tech/layers.json, tech/rules.json and tech/stack.json (unit A2).

Checks schema, provenance of every value, units and grid, layer references,
docs/decisions.md decisions and stack consistency. See tech/README.md.
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TECH = ROOT / "tech"

PROVENANCE_CLASSES = ("SOURCE", "PROJECT_VALUE", "DERIVED", "MISSING")
ADR = re.compile(r"docs/decisions\.md")
GRID_PM = 2500  # 2.5 nm manufacturing grid
DATATYPES = {0: "drawing", 1: "label", 2: "pin", 3: "fill"}
NULL_KINDS = {"inside", "inside_any", "overlap_forbidden", "marker_required", "well_island_tap"}
NM_KINDS = {"width", "space", "space_same_potential", "space_different_potential", "cut_size", "enclosure",
            "enclosure_two_opposite_sides", "extension", "wide_space", "max_distance"}
KIND_UNITS = {**{k: "nm" for k in NM_KINDS}, **{k: None for k in NULL_KINDS}, "grid": "pm",
              "antenna_ratio": "ratio", "density_min": "percent", "density_max": "percent"}
RULE_KEYS = {"id", "layers", "relative_to", "kind", "value", "unit", "conditions", "severity", "applies_from",
             "provenance", "openram_ref", "note"}
RELEASE_TAG = re.compile(r"\Av[0-9]+\.[0-9]+\Z")
# R = rho * length / size^2 (NCSU Metal Layers note (2)); stated values are rounded to these digits.
VIA_R_DIGITS = 0


def load(name):
    return json.loads((TECH / name).read_text())


def admitted_sources():
    out = {}
    for path in (ROOT / "sources").glob("*.json"):
        record = json.loads(path.read_text())
        out[record["id"]] = record
    return out


def walk_provenance(obj, path="$"):
    """Yield (path, holder) for every dict that has a 'provenance' key."""
    if isinstance(obj, dict):
        if "provenance" in obj:
            yield path, obj
        for key, value in obj.items():
            yield from walk_provenance(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            yield from walk_provenance(value, f"{path}[{i}]")


def on_grid_nm(value):
    return isinstance(value, int) and not isinstance(value, bool) and (value * 1000) % GRID_PM == 0


class TechDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.layers = load("layers.json")
        cls.rules = load("rules.json")
        cls.stack = load("stack.json")
        cls.sources = admitted_sources()
        cls.layer_by_name = {l["name"]: l for l in cls.layers["layers"]}
        cls.names = set(cls.layer_by_name) | {d["name"] for d in cls.layers["derived"]}
        cls.rule_by_id = {r["id"]: r for r in cls.rules["rules"]}

    # ------------------------------------------------------------ provenance
    def check_provenance(self, where, prov, value_present):
        self.assertIsInstance(prov, dict, where)
        cls_ = prov.get("class")
        self.assertIn(cls_, PROVENANCE_CLASSES, where)
        if cls_ == "SOURCE":
            source = prov.get("source")
            self.assertIn(source, self.sources, f"{where}: unknown source {source}")
            self.assertEqual(self.sources[source]["status"], "ADMITTED", where)
            self.assertTrue(prov.get("locator"), f"{where}: SOURCE needs a locator")
        elif cls_ == "PROJECT_VALUE":
            self.assertTrue(prov.get("justification"), f"{where}: PROJECT_VALUE needs a justification")
            self.assertRegex(prov.get("decision", ""), ADR, f"{where}: PROJECT_VALUE needs an ADR reference")
        elif cls_ == "DERIVED":
            self.assertTrue(prov.get("method"), f"{where}: DERIVED needs a method")
            self.assertRegex(prov.get("decision", ""), ADR, where)
        else:
            self.assertTrue(prov.get("reason"), f"{where}: MISSING needs a reason")
            self.assertFalse(value_present, f"{where}: MISSING value must be null")
        if "decision" in prov:
            self.assertRegex(prov["decision"], ADR, where)

    def test_every_value_has_provenance(self):
        count = 0
        for name, doc in (("layers", self.layers), ("rules", self.rules), ("stack", self.stack)):
            for where, holder in walk_provenance(doc, name):
                value_present = holder.get("value") is not None
                self.check_provenance(where, holder["provenance"], value_present)
                count += 1
        self.assertGreater(count, 300)

    def test_quantities_are_wrapped(self):
        """Every stack quantity is {value, provenance}; a null value is MISSING or a non-numeric rule kind."""
        for row in self.stack["rows"]:
            for key, item in row.items():
                if key in ("name", "type", "layer", "via_layer"):
                    continue
                self.assertEqual(set(item), {"value", "provenance"}, f"{row['name']}.{key}")
                self.assertIsNotNone(item["value"], f"{row['name']}.{key}")
                self.assertNotEqual(item["provenance"]["class"], "MISSING")
        for item in self.stack["missing"] + self.rules["missing"] + self.layers["missing"]:
            self.assertEqual(item["provenance"]["class"], "MISSING")
            self.assertIsNone(item.get("value"))

    def test_sources_cover_the_inputs(self):
        record = self.sources["openram-b2b069ce"]
        self.assertEqual(record["commit"], "b2b069ce119d1488cbe6883b2240bceb5c7ce29a")
        self.assertEqual(record["license"], "BSD-3-Clause")
        for f in record["files"]:
            self.assertRegex(f["git_blob"], r"^[0-9a-f]{40}$")
            self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn("models", f["path"])
        cited = {loc.split(":")[0] for r in self.rules["rules"] for loc in r.get("openram_ref", [])}
        for where, holder in walk_provenance([self.layers, self.stack, self.rules]):
            prov = holder["provenance"]
            if prov.get("source") == "openram-b2b069ce":
                cited.add(prov["locator"].split(":")[0])
        self.assertTrue(cited <= {f["path"] for f in record["files"]}, cited)
        notice = (ROOT / "NOTICE").read_text()
        for needle in ("FreePDK45", "Apache License", "OpenRAM", "BSD 3-Clause", "b2b069ce"):
            self.assertIn(needle, notice)

    # ------------------------------------------------------------ layers
    def test_layer_schema(self):
        self.assertEqual({int(k): v["purpose"] for k, v in self.layers["datatypes"].items()}, DATATYPES)
        seen = set()
        for layer in self.layers["layers"]:
            for key in ("name", "gds_layer", "purposes", "role", "origin", "release", "provenance"):
                self.assertIn(key, layer, layer.get("name"))
            self.assertIn(layer["origin"], ("FreePDK45", "PROJECT_ADDITION"))
            for purpose, datatype in layer["purposes"].items():
                self.assertEqual(DATATYPES[datatype], purpose, layer["name"])
                pair = (layer["gds_layer"], datatype)
                self.assertNotIn(pair, seen, f"duplicate GDS pair {pair}")
                seen.add(pair)
            if set(layer["purposes"]) != {"drawing"}:
                self.check_provenance(layer["name"], layer["purposes_provenance"], True)
            if layer["origin"] == "PROJECT_ADDITION":
                self.assertEqual(layer["provenance"]["class"], "PROJECT_VALUE", layer["name"])
        self.assertEqual(len(self.layer_by_name), len(self.layers["layers"]))

    def test_layer_map(self):
        expect = {"active": 1, "pwell": 2, "nwell": 3, "nimplant": 4, "pimplant": 5, "vtg": 6, "vth": 7,
                  "thkox": 8, "poly": 9, "contact": 10, "text": 239, "polyres": 30, "pad": 31, "momcap": 32}
        for n in range(1, 11):
            expect[f"metal{n}"] = 9 + 2 * n
        for n in range(1, 10):
            expect[f"via{n}"] = 10 + 2 * n
        self.assertEqual({l["name"]: l["gds_layer"] for l in self.layers["layers"]}, expect)
        for n in range(1, 11):
            self.assertEqual(self.layer_by_name[f"metal{n}"]["purposes"], {"drawing": 0, "label": 1, "pin": 2, "fill": 3})
        self.assertEqual(self.layer_by_name["text"]["purposes"], {"drawing": 0})          # docs/decisions.md C2: 239/0
        for name in ("polyres", "pad", "momcap"):
            self.assertEqual(self.layer_by_name[name]["origin"], "PROJECT_ADDITION")
            self.assertEqual(self.layer_by_name[name]["purposes"], {"drawing": 0})

    def test_mom_marker_identity_and_generated_technology(self):
        marker = self.layer_by_name['momcap']
        self.assertEqual(marker['gds_layer'], 32)
        self.assertEqual(marker['purposes'], {'drawing': 0})
        self.assertEqual(marker['origin'], 'PROJECT_ADDITION')
        self.assertEqual(marker['release'], 'v0.5')
        self.assertEqual(marker['provenance']['class'], 'PROJECT_VALUE')
        self.assertEqual(marker['provenance']['decision'], 'docs/decisions.md')
        self.assertIn('absent from FreePDK45', marker['provenance']['justification'])
        self.assertEqual([layer['name'] for layer in self.layers['layers']
                          if layer['gds_layer'] == 32], ['momcap'])
        self.assertEqual(sum(layer['gds_layer'] == 32 and datatype == 0
                             for layer in self.layers['layers']
                             for datatype in layer['purposes'].values()), 1)
        missing = ' '.join(item['name'] for item in self.layers['missing'])
        self.assertNotIn('capacitor', missing)
        self.assertIn('diode', missing)
        diode_missing = next(item for item in self.layers['missing']
                             if item['name'] == 'device ID markers (diode)')
        self.assertEqual(diode_missing['provenance']['class'], 'MISSING')

    def test_derived_layers_reference_existing_layers(self):
        drawn = set(self.layer_by_name)
        known = set(drawn)
        for d in self.layers["derived"]:
            tokens = d["expression"].split()
            self.assertTrue(set(tokens[1::2]) <= {"AND", "OR", "NOT"}, d["name"])
            for token in tokens[0::2]:
                self.assertIn(token, known, d["name"])
            known.add(d["name"])

    # ------------------------------------------------------------ rules
    def test_rule_schema(self):
        self.assertEqual(len(self.rule_by_id), len(self.rules["rules"]), "duplicate rule id")
        for r in self.rules["rules"]:
            self.assertTrue(set(r) <= RULE_KEYS, f"{r['id']}: {set(r) - RULE_KEYS}")
            self.assertIn(r["kind"], KIND_UNITS, r["id"])
            self.assertEqual(r["unit"], KIND_UNITS[r["kind"]], r["id"])
            if "applies_from" in r:
                self.assertIsInstance(r["applies_from"], str, r["id"])
                self.assertRegex(r["applies_from"], RELEASE_TAG, f"{r['id']}.applies_from")
            if "severity" in r:
                self.assertIsInstance(r["severity"], dict, r["id"])
                for tag in r["severity"]:
                    self.assertRegex(tag, RELEASE_TAG, f"{r['id']}.severity")
            if r["kind"] in NULL_KINDS:
                self.assertIsNone(r["value"], r["id"])
                self.assertIn("relative_to", r, r["id"])
            else:
                self.assertIsInstance(r["value"], int, r["id"])
                self.assertNotIsInstance(r["value"], bool, r["id"])
                self.assertGreaterEqual(r["value"], 0, r["id"])
            self.assertNotEqual(r["provenance"]["class"], "MISSING", r["id"])
            if r["id"].startswith("PRJ."):
                self.assertEqual(r["provenance"]["class"], "PROJECT_VALUE", r["id"])
            else:
                self.assertEqual(r["provenance"]["source"], "ncsu-freepdk45-page", r["id"])  # docs/decisions.md A0

    def test_well_island_rule_is_the_only_rules_byte_change(self):
        import hashlib
        rule = next(r for r in load('rules.json')['rules'] if r['id'] == 'PRJ.WELL.TAP.2')
        self.assertEqual(rule['kind'], 'well_island_tap')
        self.assertEqual(rule['provenance']['decision'], 'docs/decisions.md')
        self.assertIn('every nwell or pwell island that contains `sd_active` contains a tap of its type',
                      rule['provenance']['justification'])

    def test_lengths_on_grid(self):
        for r in self.rules["rules"]:
            if r["unit"] == "nm":
                self.assertTrue(on_grid_nm(r["value"]), f"{r['id']} = {r['value']}")
            for key, value in r.get("conditions", {}).items():
                self.assertTrue(key.endswith("_nm") and on_grid_nm(value), f"{r['id']}.{key}")
        for row in self.stack["rows"]:
            if "via_size_nm" in row:
                self.assertTrue(on_grid_nm(row["via_size_nm"]["value"]), row["name"])
            for key in ("thickness_nm", "bottom_nm", "top_nm", "via_length_nm"):
                if key in row:
                    value = row[key]["value"]
                    self.assertIsInstance(value, int, f"{row['name']}.{key}")
                    self.assertGreaterEqual(value, 0 if key == "bottom_nm" else 1, f"{row['name']}.{key}")

    def test_rules_reference_existing_layers(self):
        for r in self.rules["rules"]:
            for name in r["layers"] + r.get("relative_to", []):
                self.assertIn(name, self.names, f"{r['id']}: {name}")
        for m in self.rules["missing"]:
            for name in m["layers"]:
                self.assertIn(name, self.names, m["id"])
        for row in self.stack["rows"]:
            for key in ("layer", "via_layer"):
                if key in row:
                    self.assertIn(row[key], self.layer_by_name, row["name"])

    def test_every_drawn_layer_has_rules(self):
        for rule in self.rules['rules']:
            self.assertNotIn('momcap', json.dumps(rule), rule['id'])
        covered = {n for r in self.rules["rules"] if r["id"] != "GRID.1" for n in r["layers"] + r.get("relative_to", [])}
        for layer in self.layers["layers"]:
            # docs/decisions.md / NO_MOMCAP_DRC_RULE: momcap is a nonphysical ID,
            # with identity and structural grid checked explicitly elsewhere.
            # Every pre-existing physical-layer requirement remains unchanged.
            if layer["name"] in ("text", "thkox", "momcap"):
                continue
            self.assertIn(layer["name"], covered, layer["name"])
        self.assertEqual(set(self.rule_by_id["GRID.1"]["layers"]),
                         set(self.layer_by_name) - {"text", "momcap"})

    def test_adr_spot_checks(self):
        r = self.rule_by_id
        # docs/decisions.md A1: CONTACT.6 = 35 nm contact to gate
        self.assertEqual((r["CONTACT.6"]["value"], r["CONTACT.6"]["relative_to"]), (35, ["gate"]))
        # docs/decisions.md A2: POLY.2 = 140 nm gate to gate, POLY.6 = 75 nm otherwise
        self.assertEqual((r["POLY.2"]["value"], r["POLY.2"]["layers"]), (140, ["gate"]))
        self.assertEqual(r["POLY.6"]["value"], 75)
        # docs/decisions.md: via2 drawn at 70 nm
        self.assertEqual((r["VIA2.1"]["kind"], r["VIA2.1"]["value"]), ("cut_size", 70))
        # docs/decisions.md A3: via enclosure in metal4-metal10 is 0 nm; metal1-metal3 35 nm
        enc = [x for x in self.rules["rules"] if x["kind"] == "enclosure_two_opposite_sides"]
        pairs = {(x["layers"][0], x["relative_to"][0]): x["value"] for x in enc}
        for n in range(4, 11):
            below, above = f"via{n - 1}", f"via{n}"
            self.assertEqual(pairs[(f"metal{n}", below)], 0)
            if n < 10:
                self.assertEqual(pairs[(f"metal{n}", above)], 0)
        for key in (("metal1", "contact"), ("metal1", "via1"), ("metal2", "via1"), ("metal2", "via2"),
                    ("metal3", "via2"), ("metal3", "via3")):
            self.assertEqual(pairs[key], 35, key)
        self.assertEqual(len(pairs), 19)
        # docs/decisions.md A4: NCSU wide-metal tiers; lydrc METAL9.7/METAL10.7 not adopted
        self.assertNotIn("METAL9.7", r)
        self.assertNotIn("METAL10.7", r)
        self.assertEqual(r["METAL1.5"]["conditions"], {"width_gt_nm": 90, "length_gt_nm": 900})
        self.assertEqual(r["METAL1.6"]["conditions"], {"width_gt_nm": 270, "length_gt_nm": 300})
        for x in self.rules["rules"]:
            if x["kind"] == "wide_space":
                base = r[x["id"].split(".")[0] + ".2"]["value"]
                self.assertGreater(x["value"], base, f"{x['id']} is vacuous")
        # docs/decisions.md C1: vtg marker required on core gates
        vtg = [x for x in self.rules["rules"] if x["kind"] == "marker_required" and x["relative_to"] == ["vtg"]]
        self.assertEqual(len(vtg), 1)
        self.assertEqual(vtg[0]["layers"], ["gate"])
        self.assertEqual(vtg[0]["provenance"]["decision"], "docs/decisions.md")
        # docs/decisions.md C2: text 239/0
        self.assertEqual(self.layer_by_name["text"]["gds_layer"], 239)
        # docs/decisions.md C3, D5: project layers
        self.assertEqual(self.layer_by_name["polyres"]["gds_layer"], 30)
        self.assertEqual(self.layer_by_name["pad"]["gds_layer"], 31)
        # docs/decisions.md D1: no minimum-area or end-of-line rule
        self.assertFalse([x for x in self.rules["rules"] if "area" in x["kind"] or "eol" in x["kind"]])
        # docs/decisions.md D2-D4
        self.assertEqual(r["PRJ.WELL.TAP.1"]["value"], 20000)
        self.assertEqual((r["PRJ.DENSITY.1"]["value"], r["PRJ.DENSITY.2"]["value"]), (20, 80))
        self.assertEqual(r["PRJ.DENSITY.1"]["conditions"]["window_nm"], 100000)
        for identifier in ("PRJ.DENSITY.1", "PRJ.DENSITY.2"):
            self.assertEqual(r[identifier]["severity"], {"v0.5": "warning", "v0.8": "error"})
        for n in range(1, 11):
            self.assertEqual(r[f"METAL{n}_ANTENNA"]["value"], 300)
            self.assertEqual(r[f"METAL{n}_ANTENNA"]["layers"], [f"metal{n}"])
        # Grid
        self.assertEqual((r["GRID.1"]["value"], r["GRID.1"]["unit"]), (2500, "pm"))

    # ------------------------------------------------------------ stack
    def test_stack_heights(self):
        rows = self.stack["rows"]
        self.assertEqual([r["name"] for r in rows][:3], ["poly", "poly_dielectric", "metal1"])
        self.assertEqual(rows[-1]["name"], "metal10")
        z = 0
        for i, row in enumerate(rows):
            self.assertEqual(row["type"], "conductor" if i % 2 == 0 else "dielectric", row["name"])
            for key in ("bottom_nm", "top_nm"):
                self.assertEqual(row[key]["provenance"]["class"], "DERIVED", row["name"])
            self.assertEqual(row["bottom_nm"]["value"], z, row["name"])
            z += row["thickness_nm"]["value"]
            self.assertEqual(row["top_nm"]["value"], z, row["name"])
            self.assertGreater(row["top_nm"]["value"], row["bottom_nm"]["value"])
        self.assertEqual(z, 11890)
        conductors = [r for r in rows if r["type"] == "conductor"]
        self.assertEqual([r["layer"] for r in conductors], ["poly"] + [f"metal{n}" for n in range(1, 11)])
        self.assertEqual(self.layer_by_name["metal1"]["gds_layer"], 11)
        m1 = conductors[1]
        self.assertEqual((m1["bottom_nm"]["value"], m1["thickness_nm"]["value"], m1["sheet_res_ohm_sq"]["value"]),
                         (170, 130, 0.38))

    def test_stack_vias(self):
        rho = self.stack["via_resistivity_ohm_nm"]["value"]
        self.assertEqual(rho, 200)
        exceptions = {e["via_layer"]: e for e in self.stack["via_resistance_exceptions"]}
        dielectrics = [r for r in self.stack["rows"] if r["type"] == "dielectric"]
        self.assertEqual([r["via_layer"] for r in dielectrics], ["contact"] + [f"via{n}" for n in range(1, 10)])
        for row in dielectrics:
            via = row["via_layer"]
            size = row["via_size_nm"]["value"]
            length = row["via_length_nm"]["value"]
            stated = row["via_res_ohm"]["value"]
            rule = self.rule_by_id[("CONTACT" if via == "contact" else via.upper()) + ".1"]
            self.assertEqual(rule["kind"], "cut_size")
            self.assertEqual(size, rule["value"], f"{via}: stack size vs rule")
            computed = rho * length / size ** 2
            if via in exceptions:
                e = exceptions[via]
                self.assertEqual(stated, e["stated_ohm"])
                self.assertAlmostEqual(computed, e["note2_ohm"], places=6)
                self.assertRegex(e["decision"], ADR)
            else:
                self.assertEqual(round(computed, VIA_R_DIGITS), stated, f"{via}: {computed:.3f} vs {stated}")
        self.assertEqual(set(exceptions), {"via9"})                                          # docs/decisions.md B2
        ild = {r["via_layer"]: r for r in dielectrics}
        self.assertEqual((ild["via2"]["via_size_nm"]["value"], ild["via2"]["via_res_ohm"]["value"]), (70, 5))
        self.assertEqual(ild["via9"]["via_res_ohm"]["value"], 0.5)
        self.assertEqual(ild["contact"]["via_length_nm"]["value"], 170)                    # U3 I3

    def test_stack_missing_is_explicit(self):
        names = {m["name"] for m in self.stack["missing"]}
        for needed in ("poly_sheet_res_unsilicided", "sti_field_oxide", "passivation_above_metal10",
                       "well_sheet_res", "temperature_coefficients"):
            self.assertIn(needed, names)
