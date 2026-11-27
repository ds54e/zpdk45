# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Electrical target arithmetic, matched comparisons and the clean-room input boundary."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.models.hvt import criteria

ROOT = Path(__file__).resolve().parents[1]
TARGETS = Path("models/targets")
FROZEN = TARGETS / "hvt"
MANIFEST_SHA256 = "66e908549b4901a5fc1104f1d9f81b6d3092acde6c12aefaf07c913e0f8f1c99"


def document(polarity):
    return criteria.load_fit_target(polarity, FROZEN / f"{polarity}.json")


def parents(polarity):
    return json.loads((ROOT / TARGETS / f"{polarity}.json").read_text())


def row(doc, key):
    return next(r for section in ("nominal", "paired") for r in doc[section] if r["id"] == key)


def off(current_nA):
    return dict(Is_A=-current_nA * 1e-9, Id_A=3e-10, Ig_A=2e-10, floor_A=1e-15)


def nominal_fixture(doc):
    values = {}
    for r in doc["nominal"]:
        key, interval = r["id"], r["acceptance"]
        if key.endswith("-L-02"):
            value = .435
        elif key.endswith("-S-04"):
            value = off(2)
        elif key.endswith("-L-04"):
            value = off(.002)
        elif key.endswith("-L-05"):
            value = 10 / .95
        elif key.endswith("-S-05"):
            value = (values[key[:-2] + "01"] - values[key[:-2] + "02"]) * 1000 / .95
        elif key.endswith(("-P-02", "-P-03", "-P-04", "-P-05")):
            value = dict(source=interval["centre"], drain=interval["centre"])
        elif interval["kind"] == "exact":
            value = interval["value"]
        else:
            value = interval["centre"]
        values[key] = value
    return values


class HvtTargetTests(unittest.TestCase):
    def test_frozen_files(self):
        manifest = (ROOT / FROZEN / "SHA256SUMS").read_bytes()
        self.assertEqual(hashlib.sha256(manifest).hexdigest(), MANIFEST_SHA256)
        files = {}
        for line in manifest.decode().splitlines():
            digest, path = line.split()
            files[path] = digest
            self.assertEqual(hashlib.sha256((ROOT / path).read_bytes()).hexdigest(), digest)
        self.assertEqual(set(files), {str(FROZEN / "nmos.json"), str(FROZEN / "pmos.json"),
                                      "checks/models/hvt/criteria.py"})

    def test_recompute_every_interval_and_detect_a_change_to_each(self):
        for polarity in ("nmos", "pmos"):
            doc, svt = document(polarity), parents(polarity)
            criteria.verify_derivations(doc, polarity, svt)
            self.assertEqual([len(doc[k]) for k in ("nominal", "paired", "deferred")],
                             [23, 8, 13])
            for section in ("nominal", "paired"):
                for r in doc[section]:
                    with self.subTest(row=r["id"]):
                        interval = r["acceptance"].copy()
                        # Change an actual endpoint, including the dynamic and report-only rules.
                        k = next(k for k in ("min", "max", "value", "offset", "requires")
                                 if k in interval)
                        r["acceptance"][k] = interval[k] + .01 if k != "requires" else "any"
                        with self.assertRaisesRegex(ValueError, r["id"]):
                            criteria.verify_derivations(doc, polarity, svt)
                        r["acceptance"] = interval

    def test_reversed_threshold_target(self):
        for polarity, key, interval in (
            ("nmos", "N-S-01", dict(kind="band", centre=.225, min=.195, max=.255)),
            ("pmos", "P-S-01", dict(kind="band", centre=.215, min=.185, max=.245)),
        ):
            with self.subTest(polarity=polarity):
                doc = document(polarity)
                row(doc, key)["acceptance"] = interval
                with self.assertRaisesRegex(ValueError, rf"{key}: acceptance differs"):
                    criteria.verify_derivations(doc, polarity, parents(polarity))

    def test_ceiling_as_centre_and_missing_reason(self):
        for key, field, value in [
            ("P-L-04", "acceptance", dict(kind="band", centre=.00325, min=0, max=.0065)),
            ("P-L-02", "acceptance", dict(kind="max", max=.43)),
            ("P-P-03", "reason", "  "),
            ("P-S-03", "svt_parents", ["N-S-03", "N-S-02"]),
            ("P-L-07", "unit", "V"),
            ("P-P-01", "class", "ROADMAP"),
        ]:
            with self.subTest(key=key, field=field):
                doc = document("pmos")
                row(doc, key)[field] = value
                with self.assertRaisesRegex(ValueError, key):
                    criteria.verify_derivations(doc, "pmos", parents("pmos"))

    def test_derivation_and_quantity_are_required(self):
        for key in ("N-S-01", "N-S-01-shift"):
            for field in ("derivation", "quantity"):
                with self.subTest(key=key, field=field):
                    doc = document("nmos")
                    del row(doc, key)[field]
                    with self.assertRaisesRegex(ValueError, rf"{key}: missing {field}"):
                        criteria.verify_derivations(doc, "nmos", parents("nmos"))

    def test_max_interval_refuses_extra_centre(self):
        doc = document("pmos")
        key = "P-L-04"
        interval = row(doc, key)["acceptance"]
        self.assertEqual(interval["kind"], "max")
        interval["centre"] = interval["max"]
        with self.assertRaisesRegex(ValueError, rf"{key}: acceptance differs"):
            criteria.verify_derivations(doc, "pmos", parents("pmos"))

    def test_parent_drives_derived_target(self):
        # Widen just the *parent* relative allowance. Its nominal drive row must now disagree.
        svt = parents("pmos")
        next(r for r in svt if r["id"] == "P-S-03")["tolerance"]["amount"] = 15
        with self.assertRaisesRegex(ValueError, "P-S-03"):
            criteria.verify_derivations(document("pmos"), "pmos", svt)

    def test_dispositions_do_not_excuse_missing_rows(self):
        for change in ("missing", "duplicate", "defer_required", "wrong_disposition"):
            with self.subTest(change=change):
                doc = document("nmos")
                if change == "missing":
                    doc["paired"].pop()
                elif change == "duplicate":
                    doc["nominal"][-1] = doc["nominal"][0]
                elif change == "defer_required":
                    doc["deferred"]["N-S-03"] = "Deferred: temperature"
                else:
                    doc["deferred"]["N-L-11"] = "Deferred: temperature"
                with self.assertRaises(ValueError):
                    criteria.verify_derivations(doc, "nmos", parents("nmos"))

    def test_polarity_geometry_terminal_and_bias(self):
        for key, field, value in [(None, "bias_sign", 1), (None, "temperature_C", 25),
                                  ("P-S-02", "abs_Vds_V", .05), ("P-L-01-shift", "L_um", .05),
                                  ("P-L-03", "terminal", "source"), ("P-S-04-ratio", "terminal", "drain"),
                                  ("G-04", "abs_Vgs_V", 0), ("P-P-02", "dc_bias_V", 1)]:
            with self.subTest(key=key, field=field):
                doc = document("pmos")
                condition = doc["common_conditions"] if key is None else row(doc, key)["condition"]
                condition[field] = value
                with self.assertRaisesRegex(ValueError, "bias|condition"):
                    criteria.verify_derivations(doc, "pmos", parents("pmos"))

    def test_unlisted_or_stale_electrical_fit_input(self):
        allowed = FROZEN / "nmos.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / FROZEN).mkdir(parents=True)
            (root / allowed).write_bytes((ROOT / allowed).read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "stale"):
                criteria.load_fit_target("nmos", allowed, root=root)
            for other in [TARGETS / "nmos.json", FROZEN / "pmos.json",
                          FROZEN / "checkpoint.json", root / allowed,
                          FROZEN / ".." / "hvt" / "nmos.json"]:
                with self.subTest(path=other), patch.object(Path, "read_bytes") as read:
                    with self.assertRaisesRegex(ValueError, "unlisted"):
                        criteria.load_fit_target("nmos", other, root=root)
                    read.assert_not_called()
            (root / allowed).unlink()
            (root / allowed).symlink_to(ROOT / allowed)
            with self.assertRaisesRegex(ValueError, "unlisted"):
                criteria.load_fit_target("nmos", allowed, root=root)
        with self.assertRaisesRegex(ValueError, "unknown polarity"):
            criteria.load_fit_target("unknown", allowed)

    def test_every_nominal_measurement_required(self):
        for polarity in ("nmos", "pmos"):
            doc = document(polarity)
            values = nominal_fixture(doc)
            self.assertEqual(criteria.check_nominal(doc, values), [])
            for key in values:
                with self.subTest(polarity=polarity, missing=key):
                    incomplete = dict(values)
                    del incomplete[key]
                    with self.assertRaisesRegex(ValueError, key):
                        criteria.check_nominal(doc, incomplete)
            prefix = polarity[0].upper()
            for key, value in [("G-01", 1.500001), (f"{prefix}-L-02", .429),
                               (f"{prefix}-L-05", 15.1),
                               (f"{prefix}-P-05", dict(drain=.20, source=.27)),
                               (f"{prefix}-L-04", dict(off(0), floor_A=1e-11))]:
                with self.subTest(polarity=polarity, key=key):
                    self.assertIn(key, criteria.check_nominal(doc, dict(values, **{key: value})))
            boundary = dict(values, **{f"{prefix}-L-02": .430})
            self.assertEqual(criteria.check_nominal(doc, boundary), [f"{prefix}-L-05"])
            limited = dict(values, **{f"{prefix}-L-04": off(0)})
            self.assertEqual(criteria.check_nominal(doc, limited), [])
            for key, value in [(f"{prefix}-L-04", {}), (f"{prefix}-P-02", {"drain": .1}),
                               (f"{prefix}-L-07", float("nan"))]:
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                    criteria.check_nominal(doc, dict(values, **{key: value}))

    def test_nominal_short_leakage_must_exceed_its_floor(self):
        for polarity, key in (("nmos", "N-S-04"), ("pmos", "P-S-04")):
            doc = document(polarity)
            values = nominal_fixture(doc)
            # The floor is within the acceptance band. The current must exceed it.
            for current, failures in ((1, [key]), (2, [key]), (3, [])):
                with self.subTest(polarity=polarity, current=current):
                    values[key] = dict(off(current), floor_A=2e-9)
                    self.assertEqual(criteria.check_nominal(doc, values), failures)

    def test_nominal_leakage_requires_positive_floor(self):
        for polarity, key in (("nmos", "N-S-04"), ("pmos", "P-S-04")):
            doc = document(polarity)
            values = nominal_fixture(doc)
            for floor in (0, -1e-15):
                with self.subTest(polarity=polarity, floor=floor):
                    values[key] = dict(off(2), floor_A=floor)
                    with self.assertRaisesRegex(ValueError, rf"{key}: positive measurement floor"):
                        criteria.check_nominal(doc, values)

    def test_nominal_checker_includes_35_mV_band_minimum(self):
        key = "N-S-01-shift"
        # Feed the published shift band to the nominal scalar checker in mV.
        target = {"nominal": [row(document("nmos"), key)]}
        self.assertEqual(criteria.check_nominal(target, {key: 35}), [])
        self.assertEqual(criteria.check_nominal(target, {key: 34.999}), [key])

    def test_paired_threshold_shift_direction_and_lower_bound(self):
        for polarity, key in (("nmos", "N-S-01"), ("pmos", "P-S-01")):
            shift = key + "-shift"
            target = {"paired": [row(document(polarity), shift)]}
            for hvt, svt, value, status in (
                (.415, .320, 95, "pass"),
                (.320, .415, -95, "fail"),
                (.355, .320, 35, "pass"),
                (.354999, .320, 34.999, "fail"),
            ):
                with self.subTest(polarity=polarity, hvt=hvt, svt=svt):
                    results = criteria.compare_pair(target, {key: hvt}, {key: svt})
                    self.assertEqual(results[shift], dict(value=value, status=status))

    def test_paired_threshold_and_drive_require_magnitudes(self):
        for polarity, prefix in (("nmos", "N"), ("pmos", "P")):
            doc = document(polarity)
            for suffix, comparison, hvt, svt in (
                ("01", "shift", .415, .320), ("03", "difference", 600, 700),
            ):
                key = f"{prefix}-S-{suffix}"
                target = {"paired": [row(doc, f"{key}-{comparison}")]}
                for h, s in ((-hvt, svt), (hvt, -svt)):
                    with self.subTest(key=key, hvt=h, svt=s):
                        with self.assertRaisesRegex(ValueError, rf"{key}: .* require magnitudes"):
                            criteria.compare_pair(target, {key: h}, {key: s})

    def test_matched_measurements_and_resolution(self):
        for polarity in ("nmos", "pmos"):
            doc = document(polarity)
            p = polarity[0].upper()
            hvt = nominal_fixture(doc)
            svt = {}
            for length in ("S", "L"):
                base = f"{p}-{length}-"
                for bias in ("01", "02"):
                    svt[base + bias] = hvt[base + bias] - .095
                svt[base + "03"] = hvt[base + "03"] * 1.2
                svt[base + "04"] = off(20 if length == "S" else .01)
            results = criteria.compare_pair(doc, hvt, svt)
            long_ratio = f"{p}-L-04-ratio"
            self.assertEqual(len(results), 8)
            self.assertEqual(results[long_ratio]["status"], "reported")
            self.assertAlmostEqual(results[long_ratio]["value"], .2)
            self.assertTrue(all(r["status"] == "pass" for k, r in results.items() if k != long_ratio))
            # The same device under both labels must fail all shift and drive comparisons.
            same = criteria.compare_pair(doc, hvt, hvt)
            self.assertTrue(all(r["status"] == "fail" for k, r in same.items() if k != long_ratio))
            self.assertIsNone(same[long_ratio]["value"])
            for s in svt:
                with self.subTest(missing=s):
                    incomplete = dict(svt)
                    del incomplete[s]
                    with self.assertRaisesRegex(ValueError, s):
                        criteria.compare_pair(doc, hvt, incomplete)
            for ratio_key in (f"{p}-L-04", f"{p}-S-04"):
                limited = deepcopy(svt)
                limited[ratio_key] = off(0)
                r = criteria.compare_pair(doc, hvt, limited)[ratio_key + "-ratio"]
                self.assertEqual(r["status"], "resolution_limited" if "-L-" in ratio_key else "fail")
                self.assertIsNone(r["value"])
                self.assertEqual(r["svt"], limited[ratio_key])
                self.assertEqual(r["hvt"], hvt[ratio_key])
