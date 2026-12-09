# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compatibility and negative controls for the v4.0 technology bundle."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from tech.schemas_v40 import bundle_digest, load_bundle, load_schema

ROOT = Path(__file__).resolve().parents[1]
FILENAMES = ("pvt.json", "package.json", "substrate.json", "variation.json")


class TechSchemas(unittest.TestCase):
    def setUp(self):
        self.tech = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tech"
        self.tech.mkdir()
        self.raw = {Path(filename).stem: (ROOT / "tech" / filename).read_bytes() for filename in FILENAMES}
        for name, raw in self.raw.items():
            self.file(name).write_bytes(raw)
        self.data = load_bundle(self.tech)

    def file(self, name):
        return self.tech / f"{name}.json"

    def test_pvt_matches_v3_operating_points(self):
        legacy = (("tt", 1.0, 27), ("ss", 0.9, 125), ("ff", 1.1, -40), ("sf", 1.0, 27), ("fs", 1.0, 27))
        corners = {name: dict(process=name, core_v=core_v, io_v=1.8, temperature_c=dict(min=-40, nom=nom, max=125))
                   for name, core_v, nom in legacy}
        corners["ff_125c"] = {"process": "ff", "core_v": 1.1, "io_v": 1.98, "provenance": "project_value",
                              "temperature_c": {"min": -40, "nom": 125, "max": 125}}
        expected = {"schema_version": 1, "provenance": "project_value", "corners": corners,
                    "legacy_io_characterization_v": 1.8, "legacy_io_characterization_temperature_c": 25}
        self.assertEqual(self.data["pvt"], expected)

    def test_hart_coefficients_match_admitted_rows(self):
        local = self.data["variation"]["local"]
        for family, polarity in (("nfet_core", "nMOS"), ("pfet_core", "pMOS")):
            mos = local["mos"][family]
            source = json.loads((ROOT / mos["provenance"]).read_text(encoding="utf-8"))
            self.assertEqual(source["id"], "hart-2020-cryo-mismatch")
            for point in source["geometry_policy"]["points"]:
                expected = {row["quantity"]: row["value"] for row in source["measured_coefficients"]
                            if row["source_L_nm"] == point["source_L_nm"] and row["polarity"] == polarity
                            and row["temperature_K"] == local["reference_temperature_k"]}
                actual = mos["by_drawn_length_nm"][str(point["drawn_L_nm"])]
                self.assertEqual(actual, {"A_VT_mv_um": expected["A_VT"], "A_beta_pct_um": expected["A_beta"]})
        for family in ("nfet_hvt", "pfet_hvt", "nfet_thkox", "pfet_thkox"):
            self.assertEqual(local["mos"][family]["provenance"], "project_value")

    def test_bundle_digest_matches_framed_bytes(self):
        whitespace = [(name, b" ", b"\t") for name in self.raw]
        temperatures = [("pvt", b": 25,", b": 25.0,"), ("variation", b": 300,", b": 300.0,")]
        for name, old, new in [("pvt", b"", b""), *whitespace, *temperatures]:
            with self.subTest(schema=name, old=old, new=new):
                self.assertIn(old, self.raw[name])
                edited = self.raw[name].replace(old, new, 1)
                self.file(name).write_bytes(edited)
                self.assertEqual(load_bundle(self.tech), self.data)
                frames = [b"%s.json\0%d\0%s" % (key.encode("ascii"), len(data), data)
                          for key, data in (self.raw | {name: edited}).items()]
                self.assertEqual(bundle_digest(self.tech), sha256(b"".join(frames)).hexdigest())
            self.file(name).write_bytes(self.raw[name])

    def test_strict_json_in_every_schema(self):
        controls = [
            (b'"schema_version": 1,', "duplicate key"),
            (b'"unknown": 1e999,', "finite number"),
            (b'"unknown": NaN,', "non-finite constant"),
            (b'"unknown": Infinity,', "non-finite constant"),
            (b'"unknown": -Infinity,', "non-finite constant"),
            (b'"unknown": 1,', "unknown keys"),
        ]
        for name in self.raw:
            for fragment, error in controls:
                self.file(name).write_bytes(b"{" + fragment + self.raw[name][1:])
                with self.subTest(schema=name, fragment=fragment), self.assertRaisesRegex(ValueError, error):
                    load_schema(name, self.tech)

    def assert_rejected(self, field, error, *, value=None, delete=False):
        name, *path = field.split(".")
        parent = data = json.loads(self.raw[name])
        for key in path[:-1]:
            parent = parent[int(key) if isinstance(parent, list) else key]
        if delete:
            del parent[path[-1]]
        else:
            parent[path[-1]] = value
        self.file(name).write_text(json.dumps(data), encoding="utf-8")
        with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, error):
            bundle_digest(self.tech)
        self.file(name).write_bytes(self.raw[name])

    def test_field_constraints_and_required_entries(self):
        corners = json.loads(self.raw["pvt"])["corners"]
        corners["ff"]["core_v"] = corners["ff_125c"]["core_v"] = 1.0
        controls = [
            ("pvt.schema_version", 2, "expected 1"),
            ("pvt.legacy_io_characterization_v", 1.98, "expected 1.8"),
            ("pvt.legacy_io_characterization_temperature_c", 26, "expected 25"),
            ("pvt.corners", corners, r"pvt\.corners\.ff\.core_v: expected 1\.1"),
            ("pvt.corners.tt.process", "ss", "expected 'tt'"),
            ("pvt.corners.tt.temperature_c.max", 100, "125 °C envelope"),
            ("pvt.corners.tt.temperature_c.min", 28, "min <= nom <= max"),
            ("pvt.corners.tt.temperature_c.max", 26, "min <= nom <= max"),
            ("pvt.corners.ff_125c.temperature_c.nom", 27, "expected the maximum temperature"),
            ("pvt.corners.ff_125c.core_v", 1.0, "expected the ff core supply"),
            ("pvt.corners.ff_125c.io_v", 1.8, "expected 1.98"),
            ("package.profiles.nominal.unexpected", 1, "unknown keys"),
            ("package.profiles.low_inductance.l_nh", 3, "expected increasing"),
            ("package.profiles.nominal.uncertainty.provenance", "measured", "expected 'project_value'"),
            ("package.provenance", "measured", "expected 'project_value'"),
            ("package.profiles.nominal.r_ohm", 0, "positive number"),
            ("package.profiles.nominal.r_ohm", True, "finite number"),
            ("package.profiles.nominal.l_nh", -1, "positive number"),
            ("package.profiles.nominal.c_pf", 0, "positive number"),
            ("substrate.layers.0.name", "bulk", "expected 'surface'"),
            ("substrate.layers.0.vertical_r_area_ohm_um2", 0, "positive number"),
            ("substrate.tap_coupling.pwell.layer", "deep", "expected a substrate layer name"),
            ("substrate.tap_coupling.nwell.r_ohm", -1, "positive number"),
            ("substrate.dnwell.uncertainty.max_mult", 11, "at or below 1"),
            ("substrate.provenance", "measured", "expected 'project_value'"),
            ("variation.global.n_p_correlation", 1.1, "correlation from -1 to 1"),
            ("variation.global.corner_shifts_sigma.ss.n", -1, "shift sign disagrees"),
            ("variation.local.reference_temperature_k", 301, "expected 300"),
            ("variation.local.mos.nfet_core.by_drawn_length_nm.50.A_VT_mv_um", 0, "positive number"),
            ("variation.local.mos.nfet_hvt.A_beta_pct_um", 0, "positive number"),
            ("variation.local.passives.res_poly.A_relative_pct_um", 0, "positive number"),
            ("variation.local.passives.res_poly.provenance", "measured", "expected 'project_value'"),
            ("variation.spatial.correlation_length_um", 0, "positive number"),
            ("variation.spatial.vt_magnitude_sigma_mv", 0, "positive number"),
            ("variation.spatial.wafer_gradient.vt_magnitude_x_mv_per_mm", "1", "finite number"),
        ]
        for field, value in (("min_mult", 1.1), ("max_mult", 0.9), ("min_mult", 1.0), ("max_mult", 1.0)):
            controls.append((f"package.profiles.nominal.uncertainty.{field}", value, "strictly enclose 1"))
        for field, value, error in controls:
            self.assert_rejected(field, error, value=value)
        for name in ("ff_125c", "tt"):
            self.assert_rejected(f"pvt.corners.{name}", "missing keys", delete=True)
        for name in self.data["variation"]["local"]["mos"]:
            self.assert_rejected(f"variation.local.mos.{name}", "missing keys", delete=True)

    def test_symlinked_files_and_directories_are_rejected(self):
        alias = self.tech.parent / "alias"
        alias.symlink_to(self.tech, target_is_directory=True)
        for path in (alias, alias / ".." / self.tech.name):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "technology directory"):
                bundle_digest(path)
        for name in self.raw:
            path, target = self.file(name), self.tech.parent / f"{name}.json"
            path.rename(target)
            path.symlink_to(target)
            with self.subTest(schema=name), self.assertRaisesRegex(ValueError, name):
                load_schema(name, self.tech)

    def test_non_regular_files_are_rejected(self):
        for name, create in (("pvt", Path.mkdir), ("package", os.mkfifo)):
            path = self.file(name)
            path.unlink()
            create(path)
            with self.subTest(schema=name), self.assertRaisesRegex(ValueError, "regular file"):
                load_schema(name, self.tech)

    def test_path_permissions(self):
        for path in (self.tech.parent, self.tech, self.file("pvt")):
            original = stat.S_IMODE(path.stat().st_mode)
            path.chmod(0o777)
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "world-writable"):
                bundle_digest(self.tech)
            path.chmod(original)
        self.addCleanup(self.tech.parent.chmod, 0o700)
        for mode in (0o1777, 0o711, 0o111):
            self.tech.parent.chmod(mode)
            with self.subTest(mode=oct(mode)):
                self.assertEqual(load_bundle(self.tech), self.data)
