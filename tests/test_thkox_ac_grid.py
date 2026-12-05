# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Freeze the loaded AC sample inventory and exercise the refusal rules."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
from itertools import product
import json
from math import tau
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unittest

from checks.kit.inventory.check import expected_files
from checks.models.thkox import ac_grid, loaded_bench
from generators.klayout import release

ROOT = Path(__file__).resolve().parents[1]
WIDTHS = tuple(map(Decimal, ("1000", "1010", "1107.5", "1250")))
LENGTHS = (180, 1800)
CURRENTS = (1, 3, 10, 30, 100, 300, 1000, 3000)
FREQUENCIES = (100_000, 300_000, 1_000_000)
TEMPERATURES = (25, 27)
DRAINS = tuple(map(Decimal, ("0.10", "0.90", "1.80")))
DEVICES = {"nfet_thkox": (1, Decimal(".325"), Decimal(".65")),
           "pfet_thkox": (-1, Decimal("-.375"), Decimal("-.75"))}
BUDGETS = {
    ("nfet_thkox", 180): ("60", "220", "250", "45", "145", "28", "75"),
    ("nfet_thkox", 1800): ("7", "38", "42", "5.4", "23", "3.2", "10"),
    ("pfet_thkox", 180): ("32", "110", "125", "22", "65", "11", "27"),
    ("pfet_thkox", 1800): ("3.8", "19", "21", "2.5", "10", "1.2", "3.1"),
}
MISSING = object()


def read(path):
    return json.loads((ROOT / path).read_text(encoding="utf-8"), parse_float=Decimal)


def repository_paths(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from repository_paths(child)
    elif isinstance(value, list):
        for child in value:
            yield from repository_paths(child)
    elif isinstance(value, str) and re.fullmatch(r"/?(?:[\w.-]+/)*[\w.-]+/?", value):
        if "/" in value or (ROOT / value).is_file():
            yield value


def sites(name):
    sign, interior, limit = DEVICES[name]
    for i, (source, drain) in enumerate(
            [(0, d) for d in DRAINS] + list(product((interior, limit), DRAINS[:2]))):
        if source == 0:
            yield i, "tied", sign * drain, source
        yield i, "separate", sign * drain, source


class ThickOxideACGridTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.declaration = read(ac_grid.DECLARATION)
        cls.contracts = {name: read(f"devices/thkox/{name}.json") for name in DEVICES}
        cls.layout = read("devices/thkox/layout_option.json")
        cls.loaded = read("devices/thkox/loaded_range.json")
        cls.rules = read("tech/rules.json")
        cls.points = ac_grid.read_grid()

    def expand(self, declaration):
        return ac_grid.expand_grid(declaration, self.contracts, self.layout, self.loaded, self.rules)

    def assert_refusal_and_restore(self, path, bad, expected):
        copy = deepcopy(self.declaration)
        parent = copy
        for part in path[:-1]:
            parent = parent[part]
        key = path[-1]
        original = parent.get(key, MISSING) if isinstance(parent, dict) else parent[key]
        if bad is MISSING:
            del parent[key]
        else:
            parent[key] = bad
        with self.assertRaises(ac_grid.Refusal) as caught:
            self.expand(copy)
        self.assertEqual(str(caught.exception), expected)
        if original is MISSING:
            del parent[key]
        else:
            parent[key] = original
        self.assertEqual(self.expand(copy), self.points)

    def test_exact_key_inventory_and_order(self):
        expected = {(t, (name + "_x", w, length, 1, 1, body, vds, vsb, total, f))
                    for name in DEVICES for _, body, vds, vsb in sites(name)
                    for w, length, total, f, t in product(WIDTHS, LENGTHS, CURRENTS, FREQUENCIES, TEMPERATURES)}
        self.assertEqual({p.key for p in self.points}, expected)
        self.assertEqual(len(expected), 7680)
        self.assertEqual(len(self.points), len(expected))
        self.assertEqual(self.points, self.expand(self.declaration))

    def test_temperature_pairs_and_endpoint_totals(self):
        by_temperature = {t: {p.comparison_key: p for p in self.points if p.temperature_C == t}
                          for t in TEMPERATURES}
        low, nominal = (by_temperature[t] for t in TEMPERATURES)
        self.assertEqual(low.keys(), nominal.keys())
        self.assertEqual(len(low), 3840)
        for key in low:
            self.assertEqual((low[key].N, low[key].unit_uA), (nominal[key].N, nominal[key].unit_uA))
        self.assertEqual(Counter((p.temperature_C, p.use) for p in self.points), {
            (25, "fit"): 960, (25, "holdout"): 960, (25, "check"): 1920,
            (27, "nominal"): 960, (27, "holdout"): 960, (27, "check"): 1920,
        })
        self.assertEqual(Counter((p.temperature_C, p.comparison_key.W_nm,
                                  p.comparison_key.total_uA) for p in self.points),
                         {key: 120 for key in product(TEMPERATURES, WIDTHS, CURRENTS)})
        for p in self.points:
            expected_use = {WIDTHS[0]: "fit" if p.temperature_C == 25 else "nominal",
                            WIDTHS[-1]: "holdout"}.get(p.comparison_key.W_nm, "check")
            self.assertEqual(p.use, expected_use)

    def test_exact_banks_and_signed_currents(self):
        budgets = {}
        for (name, length), values in BUDGETS.items():
            for i, body, vds, vsb in sites(name):
                budgets[name + "_x", length, body, vds, vsb] = Decimal(values[i])
        for p in self.points:
            k = p.comparison_key
            budget = budgets[k.wrapper, k.L_nm, k.body, k.VDS_V, k.VSB_V]
            self.assertEqual(p.drive_budget_uA, budget)
            num, denom = budget.as_integer_ratio()
            self.assertEqual(p.N, (k.total_uA * denom + num - 1) // num)
            self.assertEqual(p.unit_uA, Fraction(k.total_uA, p.N))
            sign = 1 if k.wrapper.startswith("n") else -1
            self.assertEqual(p.signed_total_uA, sign * k.total_uA)
            self.assertEqual(p.signed_unit_uA * p.N, p.signed_total_uA)

    def test_signed_terminal_biases_and_rails_for_every_site(self):
        sites_seen = set()
        for p in self.points:
            k = p.comparison_key
            site = k.wrapper, k.body, k.VDS_V, k.VSB_V
            if site in sites_seen:
                continue
            sites_seen.add(site)
            name = k.wrapper.removesuffix("_x")
            sign, _, _ = DEVICES[name]
            body_V = Decimal(0) if sign == 1 else Decimal("1.8")
            rail = "ground" if sign == 1 else "VDDIO"
            self.assertEqual(p.nets["B"], rail)
            self.assertEqual(p.nets["S"] == rail, k.body == "tied")
            self.assertEqual(p.body_V, body_V)
            self.assertEqual(p.gate_end_VGS_V, sign * Decimal("1.75") - k.VSB_V)
            for gate in (0, p.gate_end_VGS_V / 2, p.gate_end_VGS_V):
                volts = p.terminal_volts(gate)
                self.assertEqual(volts["S"], body_V + k.VSB_V)
                self.assertEqual(p.validate_settled_bias(self.contracts[name], self.loaded["devices"][name],
                                                         p.nets, volts),
                                 dict(VGS_V=gate, VGD_V=gate-k.VDS_V, VGB_V=gate+k.VSB_V,
                                      VDS_V=k.VDS_V, VDB_V=k.VDS_V+k.VSB_V, VSB_V=k.VSB_V))

    def test_legal_but_different_settled_bias_is_refused(self):
        p = self.points[0]
        contract = self.contracts["nfet_thkox"]
        bounds = self.loaded["devices"]["nfet_thkox"]
        volts = p.terminal_volts(1)
        volts["D"] = Decimal(".9")
        with self.assertRaisesRegex(ac_grid.Refusal, r"BIAS\.sample:"):
            p.validate_settled_bias(contract, bounds, p.nets, volts)
        with self.assertRaisesRegex(ac_grid.Refusal, r"BIAS\.rails:"):
            p.validate_settled_bias(contract, bounds, dict(p.nets, B="floating"), p.terminal_volts(1))
        with self.assertRaisesRegex(ac_grid.Refusal, r"BIAS\.window:"):
            p.validate_settled_bias(contract, bounds, p.nets, p.terminal_volts(1.8))

    def test_signed_bracket_required_at_each_temperature(self):
        for name, (sign, _, _) in DEVICES.items():
            for t in TEMPERATURES:
                with self.subTest(name=name, temperature=t):
                    p = next(p for p in self.points if p.temperature_C == t
                             and p.comparison_key.wrapper == name + "_x" and p.comparison_key.total_uA == 3000)
                    p.require_current_bracket(0, sign * p.drive_budget_uA * 2)
                    for low, high in ((0, 0), (0, -sign * p.drive_budget_uA * 2),
                                      (sign * p.drive_budget_uA * 2, sign * p.drive_budget_uA * 3)):
                        with self.assertRaisesRegex(ac_grid.Refusal, r"BANK\.reach:"):
                            p.require_current_bracket(low, high)

    def test_parallel_load_at_dut_port(self):
        load = self.points[0].drain_load
        self.assertEqual(load.resistance_ohm, loaded_bench.ARM_OHM)
        self.assertEqual(load.return_DC_V, Decimal(str(loaded_bench.ARM_V)))
        expected = 0.0013 + 2e-7j
        for frequency in FREQUENCIES:
            load_y = 0.002 + (tau * frequency * 1e-12) * 1j
            self.assertAlmostEqual(load.admittance(frequency), load_y)
            self.assertAlmostEqual(load.deembed_YDD(expected + load_y, frequency), expected)

    def test_release_reader_round_trip(self):
        self.assertEqual(ac_grid.DECLARATION, release.AC_RANGE)
        root = Path(self.enterContext(TemporaryDirectory()))
        for directory in ("tech", "devices"):
            shutil.copytree(ROOT / directory, root / directory)
        tech = root / "tech"
        path = root / ac_grid.DECLARATION
        original = path.read_bytes()
        declaration = release.read(path)
        self.assertIsNone(release.device_name(path, declaration))
        self.assertFalse(release.Projection(tech, selected=(1, 2)).includes(release.AC_RANGE, declaration))

        marker = tech / "kit.json"
        marker.write_text(json.dumps(release.read(marker) | {
            "version": "1.3", "selectable_versions": ["1.3", "1.4"]}), encoding="utf-8")
        self.assertTrue(release.Projection(tech).includes(release.AC_RANGE, declaration))
        self.assertNotIn("ac_range", release.device_contracts(root))
        for edit, message in (
            ({"schema_version": True}, "not an AC range declaration with supported schema"),
            ({"release": "1.2"}, "release must match its range data owner"),
            ({"name": "ac_range"}, "expected AC range data"),
        ):
            with self.subTest(edit=edit):
                path.write_text(json.dumps(declaration | edit), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    release.Projection(tech)

        frequency = declaration["frequency"] | {"interpolation": True}
        path.write_text(json.dumps(declaration | {"frequency": frequency}), encoding="utf-8")
        with self.assertRaisesRegex(ac_grid.Refusal, "continuous interpolation is unsupported"):
            ac_grid.read_grid(root)

        path.write_bytes(original)
        self.assertTrue(release.Projection(tech).includes(release.AC_RANGE, release.read(path)))
        self.assertNotIn("ac_range", release.device_contracts(root))
        self.assertEqual(ac_grid.read_grid(root), self.points)

    def test_path_references_are_installed_in_1_3(self):
        installed = expected_files(release.version("1.3"))
        self.assertIn(ac_grid.DECLARATION, installed)

        def assert_installed_paths(declaration):
            unavailable = {path for path in repository_paths(declaration)
                           if path not in installed}
            self.assertFalse(unavailable, f"AC range paths unavailable in the installed 1.3 kit: {sorted(unavailable)}")

        declaration = deepcopy(self.declaration)
        assert_installed_paths(declaration)
        for parent, field, path in (
            (declaration, "basis", "tests/test_thkox_ac_grid.py"),
            (declaration["drain_load"], "reference", "checks/models/thkox/loaded_bench.py"),
        ):
            with self.subTest(path=path):
                parent[field] = path
                try:
                    with self.assertRaisesRegex(AssertionError, re.escape(path)):
                        assert_installed_paths(declaration)
                finally:
                    del parent[field]
                assert_installed_paths(declaration)

    def test_off_grid_width(self):
        self.assert_refusal_and_restore(("geometry", "interior", "widths_nm", 0), 1011,
                                        "GEOMETRY.W: outside supported range or grid")

    def test_intermediate_length(self):
        self.assert_refusal_and_restore(("geometry", "lengths_nm", 0), 900,
                                        "GEOMETRY.L: outside supported range or grid")

    def test_non_unit_counts(self):
        for count in ("NF", "M"):
            with self.subTest(count=count):
                self.assert_refusal_and_restore(("geometry", count), 2,
                                                f"GEOMETRY.{count}: each guarded X instance requires {count}=1")

    def test_wrong_sign_source_bias(self):
        for name, (_, body_bias, _) in DEVICES.items():
            with self.subTest(name=name):
                wrong = -body_bias
                self.assert_refusal_and_restore(("devices", name, "biases", 3, "VSB_V"), wrong,
                                                f"BIAS.VSB: VSB={wrong} V outside the signed loaded bounds")

    def test_joint_drain_body_bound(self):
        for name, (sign, body_bias, _) in DEVICES.items():
            with self.subTest(name=name):
                drain = sign * Decimal("1.8")
                vdb = drain + body_bias
                self.assert_refusal_and_restore(("devices", name, "biases", 3, "VDS_V"), drain,
                                                f"BIAS.VDB: VDB={vdb} V outside the signed loaded bounds")

    def test_missing_temperature(self):
        for role in ("fit", "nominal"):
            with self.subTest(role=role):
                self.assert_refusal_and_restore(("temperatures_C", role), MISSING,
                                                "TEMPERATURE.pair: require both 25 C fit and 27 C nominal samples")

    def test_missing_or_downscaled_high_current_bank(self):
        for current, bad in product(("1000", "3000"), (MISSING, 1)):
            with self.subTest(current=current, missing=bad is MISSING):
                self.assert_refusal_and_restore(("devices", "pfet_thkox", "biases", 0, "banks", "1800", "N",
                                                 current), bad,
                                                f"BANK.count: {current} uA requires the frozen N from its per-unit drive budget")

    def test_duplicate_key(self):
        path = ("devices", "nfet_thkox", "biases")
        biases = self.declaration["devices"]["nfet_thkox"]["biases"]
        self.assert_refusal_and_restore(path, [*biases, deepcopy(biases[0])],
                                        "KEY.duplicate: repeated body and bias tuple in the operating grid")

    def test_reversed_cdb(self):
        cdb = deepcopy(self.declaration["observables"]["Cdb"])
        cdb.update(drive="B", sense="D", ac_clamps=["D", "G", "S"], extract="-Im(YDB)/omega")
        self.assert_refusal_and_restore(("observables", "Cdb"), cdb,
                                        "OBSERVABLE.Cdb: require B<-D using -Im(YBD)/omega")

    def test_cdb_notes_require_non_empty_text(self):
        for field, bad in product(("intrinsic_body_charge", "reverse_direction"), (MISSING, "", " ", 1)):
            with self.subTest(field=field, value="missing" if bad is MISSING else bad):
                self.assert_refusal_and_restore(("observables", "Cdb", field), bad,
                                                f"OBSERVABLE.Cdb: require non-empty {field} text")

    def test_continuous_frequency_claim(self):
        message = "FREQUENCY.discrete: continuous interpolation is unsupported"
        self.assert_refusal_and_restore(("frequency", "mode"), "continuous", message)
        self.assert_refusal_and_restore(("frequency", "interpolation"), True, message)
