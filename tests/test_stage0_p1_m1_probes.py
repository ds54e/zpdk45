# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast controls for the probe ledgers, contours, parsers and output boundary."""
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import stat
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import numpy as np
from generators.klayout import release
from generators.symbols import schematic
from tools import stage0_p1_m1_probes as probe

AC13_LIBRARY = Path("models/fit/thkox/ac13/zpdk45_thkox.lib")
DC_LIBRARY = Path("models/lib/zpdk45_thkox.lib")
RAW_HEADER = (b"Title: probe\nPlotname: Operating Point\nFlags: real\nNo. Variables: 2\n"
              b"No. Points: 2\nVariables:\n\t0\tv-sweep\tvoltage\n\t1\ti(vd)\tcurrent\nBinary:\n")

class Stage0ProbeTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_thkox_uses_installer_card(self):
        source = probe.ROOT / AC13_LIBRARY
        self.assertEqual(source, schematic.thkox_library_source(probe.ROOT))
        for family in ("nfet_thkox", "pfet_thkox"):
            self.assertEqual(probe.library_path(family), source)
            self.assertEqual(probe.LIBRARIES[family], source)
            self.assertNotEqual(probe.library_path(family), probe.ROOT / DC_LIBRARY)
        default = probe.load_card("pfet_thkox").parameters
        self.assertEqual(default, probe.load_card("pfet_thkox", path=source).parameters)
        self.assertNotEqual(default, probe.load_card("pfet_thkox", path=probe.ROOT / DC_LIBRARY).parameters)

    def test_alternate_root_selects_version_and_refuses_missing_ac_range(self):
        marker = self.work / "tech/kit.json"
        marker.parent.mkdir()
        declaration = self.work / release.AC_RANGE
        declaration.parent.mkdir(parents=True)
        dc, ac = self.work / DC_LIBRARY, self.work / AC13_LIBRARY
        for path, relative in ((dc, DC_LIBRARY), (ac, AC13_LIBRARY)):
            path.parent.mkdir(parents=True)
            path.write_bytes((probe.ROOT / relative).read_bytes())
        marker.write_text(json.dumps({"version": "1.2"}))
        self.assertFalse(release.ownership(marker.parent).includes(release.AC_RANGE, (1, 2)))
        self.assertEqual(probe.library_path("nfet_thkox", root=self.work), dc)
        old_card = probe.load_card("nfet_thkox", root=self.work)
        self.assertEqual(old_card, probe.load_card("nfet_thkox", path=dc))
        resolved = dc.resolve()
        expected = resolved.relative_to(probe.ROOT).as_posix() if resolved.is_relative_to(probe.ROOT) else str(resolved)
        self.assertEqual(old_card.provenance["card_source"], expected)
        with patch.object(probe, "ROOT", self.work / "other"):
            external = probe.load_card("nfet_thkox", path=dc)
            self.assertEqual(external.provenance["card_source"], str(resolved))

        marker.write_text(json.dumps({"version": "6.0"}))
        declaration.write_bytes((probe.ROOT / release.AC_RANGE).read_bytes())
        self.assertEqual(probe.library_path("nfet_thkox", root=self.work), ac)
        self.assertEqual(probe.load_card("nfet_thkox", root=self.work), probe.load_card("nfet_thkox", path=ac))
        declaration.unlink()
        with self.assertRaises(FileNotFoundError):
            probe.library_path("nfet_thkox", root=self.work)
        with self.assertRaises(FileNotFoundError):
            probe.load_card("nfet_thkox", root=self.work)
        self.assertEqual(probe.load_card("nfet_thkox", path=dc, root=self.work), old_card)

    def test_unknown_family_is_refused(self):
        with self.assertRaises(KeyError):
            probe.library_path("nfet_unknown")
        with self.assertRaises(KeyError):
            probe.load_card("nfet_unknown")

    def test_showmod_and_seam_receipts_bind_shipped_card(self):
        spice = Mock(run=Mock(return_value=("", 0)))
        reference = probe.SensitivitySample({"Ion": 1.0}, None, None, ())
        with patch.object(probe, "model_table", return_value={"version": 4.8}), \
                patch.object(probe, "measure_sensitivity", return_value=[reference]):
            ledger = probe.showmod(spice, "pfet_thkox")
        spice.run.return_value = (" device m57 m58 m59\n model split.1 split.1 split.2\n", 0)
        with patch.object(probe, "mos_value", return_value=0.0):
            seam = probe.ks3_seam(spice)
        self.assertTrue(seam["pass"])
        expected = sha256((probe.ROOT / AC13_LIBRARY).read_bytes()).hexdigest()
        for receipt in (ledger, *seam["families"].values()):
            self.assertEqual(receipt["card_source"], AC13_LIBRARY.as_posix())
            self.assertEqual(receipt["card_sha256"], expected)

    def test_cli_refusals(self):
        existing, link, dangling, directory_link, unsafe = map(
            self.work.joinpath, ("existing", "link", "dangling", "dirlink", "public"))
        existing.write_bytes(b"untouched")
        link.symlink_to(existing)
        dangling.symlink_to(self.work / "missing")
        directory_link.symlink_to(self.work, target_is_directory=True)
        unsafe.mkdir()
        unsafe.chmod(0o777)
        stderr = StringIO()
        commands = [["batch600", "--out", str(target)] for target in
                    (existing, link, dangling, directory_link / "out.json", unsafe / "out.json")]
        for args in commands + [["vds0", "--capmod", "3", "--out", str(self.work / "out.json")]]:
            with self.subTest(args=args), redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
                probe.main(args)
            self.assertEqual(failure.exception.code, 2)
        self.assertIn("CAPMOD=3 unsupported in ngspice-44.2 (clamped to 2)", stderr.getvalue())
        self.assertEqual(existing.read_bytes(), b"untouched")
        self.assertFalse(any(path.exists() for path in (dangling, self.work / "out.json")))
        self.assertEqual(list(unsafe.iterdir()), [])

    def test_private_atomic_receipt_and_failed_writes(self):
        path = self.work / "out.json"
        with probe.output_parent(path) as destination:
            with self.assertRaises(ValueError):
                probe.atomic_json(*destination, {"bad": float("nan")})
            self.assertEqual(list(self.work.iterdir()), [])
            probe.atomic_json(*destination, {"z": 12, "a": True})
            with self.assertRaises(FileExistsError):
                probe.atomic_json(*destination, {"ok": True})
        self.assertEqual(path.read_bytes(), b'{\n  "a": true,\n  "z": 12\n}\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(self.work.iterdir()), [path])

    def test_binary_raw(self):
        path = self.work / "output.raw"
        fixture = RAW_HEADER + struct.pack("=4d", 0.1, -3.2e-6, 0.5, 1.4e-5)
        path.write_bytes(fixture)
        self.assertEqual(probe.parse_raw(path)["i(vd)"].tolist(), [-3.2e-6, 1.4e-5])
        path.write_bytes(fixture + fixture)
        self.assertEqual(len(probe.raw_plots(path)), 2)
        for issue, data in (
            ("multiple plots", fixture + fixture), ("invalid title", b"Title\n" + fixture),
            ("invalid header", fixture.replace(b"No. Points: 2", b"No. Points: -2")),
            ("truncated header", RAW_HEADER[:-1]), ("truncated body", fixture[:-1]),
            ("nonfinite", RAW_HEADER + struct.pack("=4d", 0.1, 0.2, float("nan"), 0.4)),
            ("trailing bytes", fixture + b"\n"), ("duplicate vector", fixture.replace(b"i(vd)", b"v-sweep")),
        ):
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                path.write_bytes(data)
                probe.parse_raw(path)

    def test_ledger_discloses_unscored_defaults_and_injection_status(self):
        defaults = dict(version=4.8, vfb=-1, a1=1, a2=1, k1=0, k2=0, dsub=0.5, voff=0)
        family = "nfet_core"
        log = "\n".join(f"@{family}[{key}] = {value}" for key, value in defaults.items())
        spice = Mock(run=Mock(return_value=(log, 0)))
        caps = {"a1": 1}
        warning = "Warning: A2 = 1.01 is larger than 1. A2 is set to 1 and A1 is set to 0."
        limits = probe.model_limits(f"Checking parameters for BSIM 4.8 model probe000\n{warning}\n")
        def measure(_spice, _card, _family, variants):
            samples = []
            for key, step in variants:
                readback = min(step, caps[key]) if key in caps else step
                ion = 1 + (readback - defaults[key] if key else 0)
                ion -= 0.145 if key == "vfb" else 0
                warnings = limits.get("probe000", ()) if (key, readback) == ("a2", 1.01) else ()
                samples.append(probe.SensitivitySample({"Ion": ion}, step, readback, warnings))
            return samples
        with patch.multiple(probe, model_table=Mock(return_value=defaults), measure_sensitivity=measure,
                            load_card=Mock(return_value=probe.Card(family, "nmos", {}))):
            ledger = probe.showmod(spice, family)
            for diagnosis in ("applied injection.*changed measured metrics", "ignored injection"):
                with self.assertRaisesRegex(ValueError, diagnosis):
                    probe.showmod(spice, family, "dsub")
                caps["dsub"] = defaults["dsub"]
        for key in ("k1", "k2"):
            steps = ledger["zero_default_probes"][key]
            deltas = [steps[f"{side}_step_delta"]["Ion"] for side in ("zero", "minus", "plus")]
            np.testing.assert_allclose([steps["absolute_step"], *deltas], [0.01, 0, -0.01, 0.01], atol=1e-15)
        skipped = ledger["non_perturbed"]
        self.assertAlmostEqual(skipped["derived_override_shift"]["vfb"]["Ion"], -0.145)
        self.assertIn("voff", skipped["zero_relative_step"])
        self.assertEqual(skipped["bounded_at_limit"], {
            "a1": {"plus": {"requested": 1.01, "readback": 1, "limit_warnings": []}},
            "a2": {"plus": {"requested": 1.01, "readback": 1.01, "limit_warnings": [warning]}}})
        for key in ("vfb", "a1", "a2", "voff"):
            self.assertIsNone(ledger["parameters"][key]["normalized_sensitivity"])
        self.assertAlmostEqual(ledger["parameters"]["dsub"]["normalized_sensitivity"]["Ion"], 0.5)
        self.assertEqual(ledger["undeclared_dominant_params"], ["dsub"])
        self.assertEqual(ledger["unassessed_zero_default_count"], 1)
        self.assertFalse(ledger["undeclared_dominant_complete"])
        self.assertIsNone(probe.zero_step_shift({"Ion": 1, "Cgg": 0}, {"Ion": 1 + 1e-10, "Cgg": 1e-31}))

    def test_closed_loop_rejects_nonconservative_capacitance(self):
        directions = np.array([[0, 1], [1, 0], [0, -1], [-1, 0]])
        matrices = np.repeat([np.eye(2)], 4, axis=0)
        matrices[2, 0, 1] = 0.01
        result = probe.closed_loop_residual([1] * 4, (matrices @ directions[..., None])[:, :, 0], np.ones((4, 2)))
        self.assertFalse(result["pass"])
        self.assertAlmostEqual(result["relative_residual"], 0.01)

    def test_closed_loop_drives_a_closed_vgs_vds_rectangle(self):
        def bench(_spice, _card, _fingers, points):
            voltage, direction = map(np.array, zip(*points, strict=True))
            edges = (voltage[:, :2] - voltage[:, 2, None]).reshape(6, -1, 2)
            starts = edges[:, 0] - (edges[:, 1] - edges[:, 0]) / 2
            ends = edges[:, -1] + (edges[:, -1] - edges[:, -2]) / 2
            np.testing.assert_allclose(ends, np.roll(starts, -1, axis=0), atol=1e-14, rtol=0)
            np.testing.assert_allclose(np.ptp(edges, axis=1)[range(6), [0, 0, 1, 0, 0, 1]], 0, atol=1e-14)
            self.assertTrue(starts[:, 1].min() < 0 < starts[:, 1].max())
            self.assertAlmostEqual(abs(np.linalg.det(np.stack([starts, ends], axis=1)).sum()) / 2, 0.054)
            return direction, None, np.ones_like(voltage), voltage
        with patch.object(probe, "ac_bench", side_effect=bench):
            self.assertTrue(probe.closed_loop(None, None, 2)["pass"])

    def test_batch_ascii_control_tolerances(self):
        metrics = ("id", "gm", "gds", "cgg", "cgd")
        names = [f"i({name})" if name.endswith("[id]") else name for name in probe.op_save(range(120), metrics)]
        binary = np.tile([1.0, 0, 0, 0, 0], (1, 120))
        (self.work / "peak-rss.txt").write_text("VmHWM: 1 kB\n", encoding="ascii")
        spice = Mock(work=self.work)
        with patch.object(probe, "raw_plots", return_value=[(names, binary)] * 5):
            for current, zero in ((1 + 5e-13, 1e-30), (1 + 5e-7, 0), (1, 1.01e-30)):
                log = "\n".join(f"@m0[{key}] = {value}" for key, value in zip(metrics, (current, zero, 0, 0, 0)))
                spice.run.side_effect = [("", 0)] + [(log, 0)] * 5
                if zero == 1e-30:
                    self.assertTrue(probe.batch600(spice)["ascii_control_pass"])
                else:
                    with self.assertRaisesRegex(ValueError, "binary and ASCII outputs disagree"):
                        probe.batch600(spice)

    def test_historical_thick_oxide_card_anomalies_are_flagged(self):
        audit = probe.legacy_thkox()
        self.assertEqual(audit["source"], "models/fit/v21_temp/zpdk45_thkox.lib")
        self.assertIs(audit["historical_diagnostic"], True)
        self.assertAlmostEqual(audit["nfet_thkox_vsat_m_per_s"], 709152.5083741215)
        self.assertEqual(audit["nfet_thkox_vsat_ceiling_m_per_s"], 160000.0)
        self.assertEqual((audit["nfet_thkox_capmod"], audit["pfet_thkox_capmod"]), (1, 2))
        self.assertEqual((audit["nfet_thkox_vsat_over_ceiling"], audit["capmod_mismatch"]), (True, True))
