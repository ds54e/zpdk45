# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Recompute the loaded AC freeze and exercise its acceptance and byte guards."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from math import inf, isclose, nan, nextafter
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from checks.models.junction.layout import measure
from checks.models.thkox import ac_criteria as ac, ac_grid


MANIFEST_SHA256 = "2bc32c4972af8429cde38ceb2b10eddd3f55060fcdb9b11019e750f760dc8695"


class ACTargetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.grid = ac_grid.read_grid()
        cls.documents = {
            (polarity, use): json.loads((ac.ROOT / ac.table_path(polarity, use)).read_bytes(),
                                        parse_float=Decimal)
            for polarity in ac.POLARITY_SIGN for use in ("fit", "holdout")
        }
        cls.dc = {polarity: ac.read_dc_rows(polarity) for polarity in ac.POLARITY_SIGN}
        cls.tables = {pair: cls.validate(table, *pair) for pair, table in cls.documents.items()}

    @classmethod
    def validate(cls, document, polarity, use):
        return ac.validate_table(document, polarity, use, cls.grid, dc_rows=cls.dc[polarity])

    def reject_table_change(self, polarity, use, change, diagnostic):
        original = self.documents[polarity, use]
        altered = deepcopy(original)
        change(altered)
        with self.assertRaisesRegex(ac.Refusal, "^" + re.escape(diagnostic) + "$"):
            self.validate(altered, polarity, use)
        self.assertEqual(self.validate(original, polarity, use), self.tables[polarity, use])

    def fixture(self, *, omit=()):
        build = ac.ROOT / "build"
        build.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="thkox-ac-targets-", dir=build)
        self.addCleanup(tmp.cleanup)
        root = build / tmp.name
        files = ac.FROZEN_FILES | {
            ac.MANIFEST, ac.TABLE_DIR.parent / "nmos.json", ac.TABLE_DIR.parent / "pmos.json",
            ac.TABLE_DIR.parent / "SHA256SUMS", "devices/thkox/layout_option.json", "tech/rules.json",
        }
        for name in files.difference(omit):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ac.ROOT / name).read_bytes())
        return root

    def test_manifest_external_pin_and_complete_inventory(self):
        root = Path(__file__).resolve().parents[1]
        manifest = (root / "models/targets/thkox/ac13/SHA256SUMS").read_bytes()
        self.assertEqual(sha256(manifest).hexdigest(), MANIFEST_SHA256)
        self.assertEqual(ac.MANIFEST_SHA256, MANIFEST_SHA256)
        paths = set()
        for line in manifest.decode("ascii").splitlines():
            digest, name = line.split("  ", 1)
            path = Path(name)
            with self.subTest(path=name):
                self.assertNotIn(path, paths)
                data = (root / path).read_bytes()
                if name == "checks/models/thkox/ac_criteria.py":
                    data, count = re.subn(rb'(?m)^MANIFEST_SHA256 = "[0-9a-f]{64}"$',
                                          b'MANIFEST_SHA256 = "' + b"0" * 64 + b'"', data)
                    self.assertEqual(count, 1)
                self.assertEqual(sha256(data).hexdigest(), digest)
            paths.add(path)
        self.assertEqual(paths, ac.FROZEN_FILES)

    def test_fit_opens_only_its_polarity_fit_and_dc_files(self):
        for polarity, other in (("nmos", "pmos"), ("pmos", "nmos")):
            with self.subTest(polarity=polarity):
                omitted = (ac.TABLE_FILES - {ac.table_path(polarity, "fit")}) | {
                    ac.TABLE_DIR.parent / f"{other}.json",
                }
                root = self.fixture(omit=omitted)
                for path in omitted:
                    self.assertFalse((root / path).exists(), path)
                fit, dc = ac.read_fit(polarity, root)
                self.assertEqual(fit, self.tables[polarity, "fit"])
                self.assertEqual(dc, self.dc[polarity])
                self.assertEqual(len(fit), 480)
                self.assertTrue(all(temp == 25 and key.W_nm == 1000 for temp, key in fit))

    def test_holdout_and_temperature_join(self):
        for polarity in ac.POLARITY_SIGN:
            with self.subTest(polarity=polarity):
                fit = self.tables[polarity, "fit"]
                holdout = ac.read_holdout(polarity)
                self.assertEqual(holdout, self.tables[polarity, "holdout"])
                self.assertTrue(fit.keys().isdisjoint(holdout))
                self.assertEqual(Counter((temp, key.W_nm) for temp, key in holdout), {
                    (27, 1000): 480,
                    (25, 1010): 480, (27, 1010): 480,
                    (25, Decimal("1107.5")): 480, (27, Decimal("1107.5")): 480,
                    (25, 1250): 480, (27, 1250): 480,
                })
                pairs = ac.temperature_pairs(fit, holdout)
                self.assertEqual(len(pairs), 1920)
                for (key, count), pair in pairs.items():
                    for temp, row in pair.items():
                        self.assertEqual(row["key"], [temp, *key])
                        self.assertEqual(row["N"], count)
                    self.assertNotEqual(pair[25]["VGS_reference_V"], pair[27]["VGS_reference_V"])
                    for name in ac.OBSERVABLES:
                        values = {temp: pair[temp]["targets"][name] for temp in ac.TEMPERATURES_C}
                        self.assertTrue(ac.temperature_consistent(name, values, values))

    def test_every_row_recomputes_from_anchors_and_grid(self):
        tables = self.tables.values()
        pinned = {key: row for table in tables for key, row in table.items()}
        self.assertEqual(pinned.keys(), {point.key for point in self.grid})
        capacitance_over_gm_s = []
        for point in self.grid:
            polarity = "nmos" if point.sign > 0 else "pmos"
            expected = ac.reference_row(point, polarity, self.dc[polarity])
            actual = pinned[point.key]
            self.assertEqual(actual["regime"], expected["regime"], point.key)
            for key in ("VGS_reference_V", "VDSAT_magnitude_V"):
                self.assertTrue(isclose(actual[key], expected[key], rel_tol=2e-13), (point.key, key))
            for name, target in expected["targets"].items():
                self.assertTrue(isclose(actual["targets"][name], target, rel_tol=2e-13), (point.key, name))
            cgate = expected["targets"]["Cgs"] + expected["targets"]["Cgd"]
            capacitance_over_gm_s.append(cgate / expected["targets"]["gm"])
        self.assertLess(max(capacitance_over_gm_s), 1e-8)

    def test_intrinsic_derivatives_agree_with_current_expression(self):
        for temperature in (298.15, 300.15):
            for g, d in ((0.25, 0.1), (1.0, 0.1), (1.0, 0.9)):
                with self.subTest(temperature=temperature, gate=g, drain=d):
                    def current(vg, vd):
                        return ac._channel(vg, vd, 0.55, 180e-9, temperature).profile_V2
                    profile = ac._channel(g, d, 0.55, 180e-9, temperature)
                    step = 1e-6
                    gm = (current(g + step, d) - current(g - step, d)) / (2 * step)
                    gds = (current(g, d + step) - current(g, d - step)) / (2 * step)
                    self.assertTrue(isclose(gm, profile.gate_derivative_V, rel_tol=1e-7))
                    self.assertTrue(isclose(gds, profile.drain_derivative_V, rel_tol=1e-7))

    def test_analytic_current_reproduces_both_dc_anchors(self):
        for polarity, (_, *anchors) in self.dc.items():
            for threshold, drive in zip(anchors[:2], anchors[2:], strict=True):
                tc, dc = threshold["condition"], drive["condition"]
                length_nm, = tc["L_nm"]
                self.assertEqual(dc["L_nm"], [length_nm])
                width_nm = tc["W_nm"]
                threshold_v = abs(float(threshold["value"]))
                threshold_d = abs(float(tc["VDS_V"]))
                drive_v = abs(float(dc["VGS_V"]))
                drive_d = abs(float(dc["VDS_V"]))
                criterion = float(tc["criterion_A_per_W_L"])
                drive_density = abs(float(drive["value"]))
                v0, beta = ac._calibrate(length_nm, width_nm, threshold_v, threshold_d, criterion,
                                          drive_v, drive_d, drive_density)
                with self.subTest(polarity=polarity, length=length_nm):
                    for g, d, current in ((threshold_v, threshold_d, criterion * width_nm / length_nm),
                                          (drive_v, drive_d, drive_density * width_nm * 1e-9)):
                        profile = ac._channel(g, d, v0, length_nm * 1e-9, 300.15)
                        self.assertTrue(isclose(beta * profile.profile_V2, current, rel_tol=2e-13))

    def test_junction_geometry_matches_drawn_drain(self):
        for device in ("nfet_core", "pfet_core"):
            for length in (180, 1800):
                for width in (1000, 1010, 1107.5, 1250):
                    with self.subTest(device=device, length=length, width=width):
                        drain = measure(device, width, 1, length=length)["totals"]["D"]
                        d = ac.DRAIN_EXTENSION_M * 1e6
                        w = width / 1000
                        self.assertAlmostEqual(drain["area_um2"], d * w)
                        self.assertAlmostEqual(drain["gate_um"], w)
                        self.assertAlmostEqual(drain["isolation_um"], w + 2 * d)

    def test_observable_conventions_agree_with_operating_grid(self):
        declaration = json.loads((ac.ROOT / ac_grid.DECLARATION).read_bytes())
        self.assertEqual(tuple(declaration["frequency"]["samples_Hz"]), ac.FREQUENCIES_HZ)
        for table in self.documents.values():
            for name, spec in table["observables"].items():
                grid = declaration["observables"][name]
                self.assertEqual({k: v for k, v in spec.items() if k != "ac_clamps"},
                                 {k: grid[k] for k in ("drive", "sense", "extract", "unit")})
                self.assertEqual(set(spec["ac_clamps"]), set(grid["ac_clamps"]))
            off = declaration["observables"]["Cdb"]["off_reference"]
            self.assertEqual(table["Cdb_reference"], {**off, "on_state_cross_check": "saturation"})

    def test_signed_inclusive_bands_and_absolute_floors(self):
        for name, spec in ac.OBSERVABLES.items():
            for target, half_width in ((100 * spec.floor, 100 * spec.floor * spec.relative),
                                       (-100 * spec.floor, 100 * spec.floor * spec.relative),
                                       (0.1 * spec.floor, spec.floor),
                                       (-0.1 * spec.floor, spec.floor), (0, spec.floor)):
                with self.subTest(observable=name, target=target):
                    lo, hi = ac.band(name, target)
                    self.assertEqual((lo, hi), (target - half_width, target + half_width))
                    self.assertTrue(ac.accepts(name, target, lo))
                    self.assertTrue(ac.accepts(name, target, hi))
                    self.assertFalse(ac.accepts(name, target, nextafter(lo, -inf)))
                    self.assertFalse(ac.accepts(name, target, nextafter(hi, inf)))

    def test_nonfinite_bands_refused(self):
        for name in ac.OBSERVABLES:
            for value in (nan, inf, -inf):
                with self.subTest(observable=name, value=value):
                    self.assertFalse(ac.accepts(name, 1.0, value))
                    with self.assertRaisesRegex(ac.Refusal, rf"^BAND\.{name}: nonfinite target$"):
                        ac.band(name, value)

    def test_separate_bench_allowances(self):
        point = next(point for point in self.grid if point.sign < 0)
        current = float(point.signed_unit_uA) * 1e-6
        zeros = dict.fromkeys("DGSB", 0)
        self.assertTrue(ac.bias_residual_ok(point, current, zeros))
        self.assertFalse(ac.bias_residual_ok(point, -current, zeros))
        self.assertFalse(ac.bias_residual_ok(point, current * 1.001, zeros))
        self.assertFalse(ac.bias_residual_ok(point, current, dict(zeros, G=2e-6)))
        self.assertFalse(ac.bias_residual_ok(point, current, dict(zeros, G=nan)))
        residuals = zeros.copy()
        body = residuals.pop("B")
        self.assertFalse(ac.bias_residual_ok(point, current, residuals))
        residuals["B"] = body
        self.assertTrue(ac.bias_residual_ok(point, current, residuals))
        load = point.drain_load.admittance(point.comparison_key.frequency_Hz)
        self.assertAlmostEqual(ac.deembed_gds(point, load + 3e-5 + 1e-8j, load), 3e-5, delta=1e-12)
        with self.assertRaisesRegex(ac.Refusal,
                                    r"^LOAD\.residual: metered drain load differs from 1/R \+ j\*omega\*C$"):
            ac.deembed_gds(point, load, load.conjugate())
        with self.assertRaisesRegex(ac.Refusal, r"^LOAD\.residual: nonfinite drain admittance$"):
            ac.deembed_gds(point, load, complex(nan))

    def test_frequency_consistency_and_temperature_differences(self):
        for name, spec in ac.OBSERVABLES.items():
            with self.subTest(observable=name):
                target = 100 * spec.floor
                frequencies = dict.fromkeys(ac.FREQUENCIES_HZ, target)
                self.assertTrue(ac.frequency_consistent(name, target, frequencies))
                self.assertFalse(ac.frequency_consistent(name, target, {100_000: target}))
                self.assertFalse(ac.frequency_consistent(name, target, {**frequencies, 400_000: target}))
                self.assertFalse(ac.frequency_consistent(name, target, {**frequencies, 100_000: 1.03 * target}))
                self.assertFalse(ac.frequency_consistent(name, target, {**frequencies, 100_000: nan}))
                references = {25: target, 27: target * 0.98}
                common_offset = {t: value + 0.08 * target for t, value in references.items()}
                self.assertTrue(ac.temperature_consistent(name, references, common_offset))
                self.assertFalse(ac.temperature_consistent(name, references, {25: target, 27: 1.08 * target}))
                self.assertFalse(ac.temperature_consistent(name, references, {25: target}))
                self.assertFalse(ac.temperature_consistent(name, references, {25: target, 27: inf}))

    def test_cdb_uses_off_state_and_saturation_cross_check(self):
        for regime in ("saturation", "below_vdsat"):
            row = next(r for r in self.tables["pmos", "fit"].values() if r["regime"] == regime)
            value = row["targets"]["Cdb"]
            with self.subTest(regime=regime):
                self.assertTrue(ac.cdb_accepted(row, off_B_from_D=value, on_B_from_D=value))
                self.assertFalse(ac.cdb_accepted(row, off_B_from_D=3 * value, on_B_from_D=value))
                self.assertFalse(ac.cdb_accepted(row, off_B_from_D=None, on_B_from_D=value))
                self.assertEqual(ac.cdb_accepted(row, off_B_from_D=value, on_B_from_D=3 * value),
                                 regime == "below_vdsat")
                self.assertEqual(ac.cdb_accepted(row, off_B_from_D=value), regime == "below_vdsat")

    def test_cdb_refuses_unknown_regime(self):
        original = next(row for row in self.tables["pmos", "fit"].values()
                        if row["regime"] == "below_vdsat")
        row = dict(original, regime="unknown")
        value = row["targets"]["Cdb"]
        self.assertFalse(ac.cdb_accepted(row, off_B_from_D=value, on_B_from_D=value))
        row["regime"] = original["regime"]
        self.assertTrue(ac.cdb_accepted(row, off_B_from_D=value, on_B_from_D=value))

    def test_missing_temperature_partner(self):
        original = self.tables["nmos", "holdout"]
        fit = self.tables["nmos", "fit"]
        for temperature in ac.TEMPERATURES_C:
            with self.subTest(temperature=temperature):
                key = next(k for k in original if k[0] == temperature and k[1].W_nm == 1250)
                copied = original.copy()
                removed = copied.pop(key)
                with self.assertRaisesRegex(ac.Refusal, rf"^TEMPERATURE\.pair: missing {temperature} C partner$"):
                    ac.temperature_pairs(fit, copied)
                copied[key] = removed
                self.assertEqual(ac.temperature_pairs(fit, copied), ac.temperature_pairs(fit, original))

    def test_duplicate_temperature_key_across_tables(self):
        fit = self.tables["nmos", "fit"]
        holdout = self.tables["nmos", "holdout"]
        key, row = next(iter(fit.items()))
        duplicate = {key: row}
        with self.assertRaisesRegex(ac.Refusal, r"^KEY\.duplicate: repeated temperature operating key$"):
            ac.temperature_pairs(fit, holdout, duplicate)
        duplicate.clear()
        self.assertEqual(ac.temperature_pairs(fit, holdout, duplicate), ac.temperature_pairs(fit, holdout))

    def test_row_regime_must_agree_with_valid_vdsat(self):
        for value in (0, -0.1, nan, inf, -inf):
            with self.subTest(vdsat=value):
                self.reject_table_change("nmos", "fit", lambda t: t["rows"][0].update(VDSAT_magnitude_V=value),
                                         "REGIME.VDSAT: saturation voltage magnitude must be positive and finite")

        def swap_regime(table):
            row = table["rows"][0]
            row["regime"] = "below_vdsat" if row["regime"] == "saturation" else "saturation"
        self.reject_table_change("nmos", "fit", swap_regime,
                                 "REGIME.VDSAT: regime disagrees with the drain and saturation voltages")

    def test_matched_off_state_reference_metadata_is_required(self):
        diagnostic = "OBSERVABLE.Cdb: require matched off-state B<-D and saturation cross-check"
        self.reject_table_change("nmos", "fit", lambda t: t["Cdb_reference"]["match"].remove("VDB"), diagnostic)
        self.reject_table_change("nmos", "fit", lambda t: t.pop("Cdb_reference"), diagnostic)

    def test_table_targets_must_be_finite(self):
        for name in ac.OBSERVABLES:
            with self.subTest(observable=name):
                self.reject_table_change("nmos", "fit", lambda t: t["rows"][0]["targets"].update({name: nan}),
                                         f"TARGET.{name}: reference must be finite")

    def test_wrong_bank_count(self):
        def increase_count(table):
            table["rows"][0]["N"] += 1
        self.reject_table_change("nmos", "fit", increase_count,
                                 "BANK.count: require the frozen grid count")

    def test_table_identity_and_operating_key_fields(self):
        for field, value in (("schema_version", 2), ("release", "1.2"),
                             ("polarity", "pmos"), ("use", "holdout")):
            with self.subTest(field=field):
                self.reject_table_change("nmos", "fit", lambda t: t.update({field: value}),
                                         "TABLE.identity: release, polarity or use differs")

        for change in (lambda t: t["key_fields"].reverse(),
                       lambda t: t["rows"][0].update(key={}),
                       lambda t: t["rows"][0]["key"].pop()):
            self.reject_table_change("nmos", "fit", change, "KEY.fields: operating key fields differ")

        def stringify_temperature(table):
            key = table["rows"][0]["key"]
            key[0] = str(key[0])
        self.reject_table_change("nmos", "fit", stringify_temperature,
                                 "KEY.fields: invalid operating key field type")

    def test_observable_inventory_is_required_in_header_and_row(self):
        diagnostic = "OBSERVABLE.inventory: expected gm, gds, Cgs, Cgd and Cdb"
        self.reject_table_change("nmos", "fit", lambda t: t["observables"].pop("gm"), diagnostic)
        self.reject_table_change("nmos", "fit", lambda t: t["rows"][0]["targets"].pop("gm"), diagnostic)

    def test_dc_objective_refused_in_holdout_table(self):
        objective = self.documents["nmos", "fit"]["dc_objective"]
        self.reject_table_change("nmos", "holdout", lambda t: t.update(dc_objective=deepcopy(objective)),
                                 "USE.objective: DC rows belong only to the fit table")

    def test_pmos_observables_and_bias_have_declared_signs(self):
        for name in ("gm", "gds"):
            with self.subTest(observable=name):
                def swap(table):
                    targets = table["rows"][0]["targets"]
                    targets[name] = -targets[name]
                self.reject_table_change("pmos", "fit", swap,
                                         f"SIGN.{name}: reference must be positive for either polarity")

        for field in ("VDS_V", "VSB_V"):
            with self.subTest(bias=field):
                index = ac.KEY_FIELDS.index(field)

                def swap(table):
                    key = next(row["key"] for row in table["rows"] if row["key"][index])
                    key[index] = -key[index]
                self.reject_table_change("pmos", "fit", swap,
                                         "SIGN.bias: VDS and VSB must have the declared polarity")

        def swap_vgs(table):
            row = table["rows"][0]
            row["VGS_reference_V"] = -row["VGS_reference_V"]
        self.reject_table_change("pmos", "fit", swap_vgs,
                                 "SIGN.bias: reference VGS must be inside the signed gate bracket")

    def test_wrong_capacitance_direction_and_units(self):
        def reverse(table):
            table["observables"]["Cdb"].update(drive="B", sense="D", extract="-Im(YDB)/omega")
        self.reject_table_change("nmos", "fit", reverse,
                                 "OBSERVABLE.Cdb: require B<-D using -Im(YBD)/omega in F with declared clamps")
        for name, spec in ac.OBSERVABLES.items():
            with self.subTest(observable=name):
                def wrong_unit(table):
                    table["observables"][name]["unit"] = "m" + spec.unit
                self.reject_table_change("nmos", "fit", wrong_unit,
                                         f"OBSERVABLE.{name}: require {spec.sense}<-{spec.drive}"
                                         f" using {spec.extract} in {spec.unit} with declared clamps")

    def test_duplicate_missing_and_unexpected_operating_keys(self):
        self.reject_table_change("nmos", "fit", lambda t: t["rows"].append(t["rows"][0]),
                                 "KEY.duplicate: repeated operating key")
        self.reject_table_change("nmos", "fit", lambda t: t["rows"].pop(),
                                 "KEY.missing: required operating key is absent")

        def shift_frequency(table):
            row = table["rows"][0]
            row["key"][ac.KEY_FIELDS.index("frequency_Hz")] = 100_001
        self.reject_table_change("nmos", "fit", shift_frequency,
                                 "KEY.unexpected: operating key is outside the declared table")

    def test_withheld_rows_refused_in_fit_objective(self):
        holdout = self.tables["nmos", "holdout"]
        for temperature, width in ((27, 1000), (25, 1250), (27, 1250), (25, 1010),
                                   (27, Decimal("1107.5"))):
            with self.subTest(temperature=temperature, width=width):
                row = next(r for (t, k), r in holdout.items() if t == temperature and k.W_nm == width)
                self.reject_table_change("nmos", "fit", lambda t: t["rows"].append(deepcopy(row)),
                                         "USE.holdout: withheld operating key in fit objective")

    def test_dc_projection_and_original_source_tampering(self):
        for polarity in ac.POLARITY_SIGN:
            for index in range(5):
                with self.subTest(polarity=polarity, row=index + 4):
                    def change(table):
                        table["dc_objective"]["rows"][index]["value"] += Decimal("0.01")
                    self.reject_table_change(polarity, "fit", change,
                                             "DC.projection: objective differs from frozen 1.2 oxide and DC rows")
        root = self.fixture()
        source = root / ac.TABLE_DIR.parent / "nmos.json"
        original = source.read_bytes()
        altered = json.loads(original)
        altered["rows"][4]["value"] += 0.01
        source.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ac.Refusal, r"^DC\.source: frozen 1\.2 target bytes differ$"):
            ac.read_fit("nmos", root)
        source.write_bytes(original)
        self.assertEqual(ac.read_fit("nmos", root), (self.tables["nmos", "fit"], self.dc["nmos"]))

    def test_manifest_regeneration_cannot_cover_a_changed_band_or_target(self):
        root = self.fixture()
        manifest = root / ac.MANIFEST
        frozen = manifest.read_bytes()
        fit = ac.table_path("nmos", "fit")
        for path in (ac.CRITERIA_FILE, fit):
            with self.subTest(path=path):
                local = root / path
                original = local.read_bytes()
                if path == ac.CRITERIA_FILE:
                    changed = original.replace(b'"S", 0.40, 2e-8)', b'"S", 0.60, 2e-8)', 1)
                else:
                    fit_table = json.loads(original)
                    fit_table["rows"][0]["targets"]["gm"] *= 1.05
                    changed = json.dumps(fit_table).encode()
                self.assertNotEqual(original, changed)
                local.write_bytes(changed)
                with self.assertRaisesRegex(ac.Refusal, r"^PIN\.file: digest differs for " + re.escape(str(path)) + "$"):
                    ac.read_fit("nmos", root)

                index = "".join(f"{ac.frozen_file_digest(name, (root / name).read_bytes())}  {name}\n"
                                for name in sorted(ac.FROZEN_FILES))
                manifest.write_text(index, encoding="ascii")
                self.assertNotEqual(manifest.read_bytes(), frozen)
                with self.assertRaisesRegex(ac.Refusal, r"^PIN\.manifest: frozen SHA256SUMS digest differs$"):
                    ac.read_fit("nmos", root)

                local.write_bytes(original)
                manifest.write_bytes(frozen)
                self.assertEqual(ac.read_fit("nmos", root), (self.tables["nmos", "fit"], self.dc["nmos"]))

    def test_embedded_pin_is_checked_separately(self):
        root = self.fixture()
        criteria = root / ac.CRITERIA_FILE
        frozen = criteria.read_bytes()
        criteria.write_bytes(frozen.replace(MANIFEST_SHA256.encode(), b"0" * 64))
        with self.assertRaisesRegex(ac.Refusal, r"^PIN\.criteria: embedded manifest digest differs$"):
            ac.verify_manifest(root)
        criteria.write_bytes(frozen)
        self.assertEqual(ac.verify_manifest(root).keys(), ac.FROZEN_FILES)

    def test_manifest_refuses_duplicate_and_unexpected_entries(self):
        root = self.fixture()
        manifest = root / ac.MANIFEST
        original = manifest.read_bytes()
        entry = original.splitlines()[0]
        digest = entry.split(b"  ", 1)[0]
        for addition, diagnostic in (
            (entry, r"^PIN\.inventory: malformed or duplicate manifest entry$"),
            (digest + b"  unexpected.json", r"^PIN\.inventory: unexpected pinned file set$"),
        ):
            with self.subTest(entry=addition):
                altered = original + addition + b"\n"
                manifest.write_bytes(altered)
                # Accept the fixture digest temporarily to exercise the inventory guard.
                with patch.object(ac, "MANIFEST_SHA256", sha256(altered).hexdigest()):
                    with self.assertRaisesRegex(ac.Refusal, diagnostic):
                        ac.verify_manifest(root)
                manifest.write_bytes(original)
                self.assertEqual(ac.verify_manifest(root).keys(), ac.FROZEN_FILES)
