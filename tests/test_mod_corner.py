# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Light checks for recorded method; no native tool is required."""
import copy
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from models.corner.generate import render, wrapper
from models.corner.loader import (CARD_SHA256, CORNERS, amplitudes, contracts,
                                  calibration, offsets, sha256, tt_section, verify_base, wrapper_grid)


ROOT = Path(__file__).resolve().parents[1]




class CornerTests(unittest.TestCase):
    def test_pinned_tt_hash(self):
        self.assertEqual(sha256(ROOT / "models/lib/zpdk45.lib"), CARD_SHA256)
        self.assertEqual(verify_base(ROOT / "models/lib/zpdk45_corner.lib"), CARD_SHA256)

    def test_target_tolerances_not_centres(self):
        expected = {}
        for p, name, row_id in (("n", "nmos", "N-S-02"), ("p", "pmos", "P-S-02")):
            row = next(r for r in json.loads((ROOT / f"models/targets/{name}.json").read_text()) if r["id"] == row_id)
            expected[p] = Decimal(str(row["tolerance"]["amount"])) / 1000
        self.assertEqual(amplitudes(ROOT), expected)

    def test_generation_deterministic_and_current(self):
        first, second = render(ROOT), render(ROOT)
        self.assertEqual(first, second)
        self.assertEqual(first, (ROOT / "models/lib/zpdk45_corner.lib").read_text())
        self.assertEqual(first.count(".lib zpdk45.lib tt"), 0)
        self.assertEqual(first.count(".model zpdk45_"), 8)
        self.assertNotIn("mulu0", first)
        self.assertNotIn("agauss", first)

    def test_signs_and_zero_identity(self):
        values = offsets(amplitudes(ROOT))
        for c, signs in CORNERS.items():
            text = render(ROOT, sections={c: signs})
            self.assertIn(f".lib {c}\n", text)
            for p, sign in zip(("n", "p"), signs):
                line = next(line for line in text.splitlines() if line.startswith(f"M1 d g s b zpdk45_{p}fet_core "))
                actual = Decimal(line.split("delvto=")[1])
                self.assertEqual(actual, values[p] * sign * (1 if p == "n" else -1))
        zero = render(ROOT, {"n": 0, "p": 0}, {"identity": (0, 0)})
        self.assertEqual(zero.count("delvto=0"), 2)


    def test_31mv_render_uses_module_local_record(self):
        _, gains = calibration()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Match the harness's mutated root: no models/corner directory.
            for directory in ("models/targets", "models/lib", "devices", "tech"):
                (root / directory).mkdir(parents=True)
            for name in ("tech/rules.json", "tech/layers.json", "tech/stack.json", "models/lib/zpdk45.lib", "models/lib/zpdk45_mc.lib",
                         "devices/nfet_core.json", "devices/pfet_core.json"):
                (root / name).symlink_to(ROOT / name)
            for name, p in (("nmos", "N"), ("pmos", "P")):
                row = next(r for r in json.loads((ROOT / f"models/targets/{name}.json").read_text())
                           if r["id"] == f"{p}-S-02")
                row["tolerance"]["amount"] = 31
                (root / f"models/targets/{name}.json").write_text(json.dumps([row]))
            original, changed = render(ROOT), render(root)
            for p in ("n", "p"):
                def magnitude(text):
                    line = next(s for s in text.splitlines() if s.startswith(f"M1 d g s b zpdk45_{p}fet_core "))
                    return abs(Decimal(line.split("delvto=")[1]))
                # Each render rounds to 0.1 mV; delta has at most 0.1 mV error.
                delta = magnitude(changed) - magnitude(original)
                self.assertLessEqual(abs(delta - Decimal(".001") / gains[p]), Decimal(".0001"))
                self.assertGreater(delta, 0)

    def test_render_refuses_wrong_calibration_sha(self):
        record, _ = calibration()
        wrong = dict(record, card_sha256="0" * 64)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "wrong.json"
            path.write_text(json.dumps(wrong))
            with patch("models.corner.loader.CALIBRATION", path):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    render(ROOT)

    def test_render_refuses_failed_calibration_run(self):
        record, _ = calibration()
        row = next(row for row in record["receipt"]["native_decks"] if row["label"] == "n_0_0.05")
        row.update(exit_status=1, passed=False)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "failed.json"
            path.write_text(json.dumps(record))
            with patch("models.corner.loader.CALIBRATION", path):
                with self.assertRaisesRegex(ValueError, r"calibration run n_0_0\.05"):
                    render(ROOT)

    def test_calibration_requires_successful_native_runs(self):
        original, _ = calibration()
        with tempfile.TemporaryDirectory() as temp:
            for field, value in (("exit_status", 1), ("exit_status", False), ("exit_status", 0.0),
                                 ("passed", False), ("passed", 1)):
                with self.subTest(field=field, value=value):
                    record = copy.deepcopy(original)
                    row = next(row for row in record["receipt"]["native_decks"]
                               if row["label"] == "n_0_0.05")
                    row[field] = value
                    path = Path(temp) / f"{field}-{value}.json"
                    path.write_text(json.dumps(record))
                    with self.assertRaisesRegex(ValueError, rf"calibration run n_0_0\.05.*{field}"):
                        calibration(path)

    def test_calibration_requires_each_native_run_exactly_once(self):
        original, _ = calibration()
        decks = original["receipt"]["native_decks"]
        case = next(row for row in decks if row["label"] == "n_0_0.05")
        remaining = [row for row in decks if row["label"] != case["label"]]
        with tempfile.TemporaryDirectory() as temp:
            for fault, rows, diagnostic in (
                    ("missing", remaining, r"missing calibration runs for n_0_0\.05"),
                    ("duplicate", [dict(case, label="n_0_1"), *remaining], "duplicate calibration run n_0_1"),
                    ("unexpected", [dict(case, label="n_0_0.5"), *remaining], r"unexpected.*n_0_0\.5")):
                with self.subTest(fault=fault):
                    record = copy.deepcopy(original)
                    record["receipt"]["native_decks"] = rows
                    path = Path(temp) / f"{fault}.json"
                    path.write_text(json.dumps(record))
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        calibration(path)

    def test_calibration_accepts_reordered_native_runs(self):
        record, gains = calibration()
        record["receipt"]["native_decks"].reverse()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reordered.json"
            path.write_text(json.dumps(record))
            self.assertEqual(calibration(path), (record, gains))

    def test_calibration_refuses_mutated_records_and_missing_file(self):
        original = json.loads((ROOT / 'models/corner/calibration.json').read_text())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'calibration.json'
            path.write_text(json.dumps(original))
            self.assertEqual(calibration(path), calibration())
            for field, value in [('card_sha256', '0' * 64),
                                 ('geometry', dict(original['geometry'], l_nm=201))]:
                with self.subTest(field=field):
                    bad = copy.deepcopy(original)
                    bad[field] = value
                    path.write_text(json.dumps(bad))
                    with self.assertRaises(ValueError):
                        calibration(path)
            for polarity in ('n', 'p'):
                for value in (0, -1, 'NaN', 'Infinity', str(Decimal(original['k'][polarity]) + 1)):
                    with self.subTest(polarity=polarity, k=value):
                        bad = copy.deepcopy(original)
                        bad['k'][polarity] = value
                        path.write_text(json.dumps(bad))
                        with self.assertRaises(ValueError):
                            calibration(path)
            path.unlink()
            with self.assertRaises(ValueError):
                calibration(path)

    def test_tt_read_stops_before_other_sections(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "allowed.lib"
            source.write_text("* header\n.lib tt\n* pattern\n.endl tt\n.lib other\nDO NOT READ\n")
            self.assertEqual(tt_section(source), ".lib tt\n* pattern\n.endl tt\n")
            source.write_text(".lib tt\n")
            with self.assertRaisesRegex(ValueError, "complete tt"):
                tt_section(source)

    def test_grid_from_allowed_tt(self):
        self.assertGreater(wrapper_grid(tt_section(ROOT / "models/lib/zpdk45_mc.lib")), 0)
        with self.assertRaisesRegex(ValueError, "grid"):
            wrapper_grid(".lib tt\n.endl tt\n")

    def test_contract_ranges_generate_guards(self):
        contract = contracts(ROOT)["n"]
        altered = copy.deepcopy(contract)
        altered["parameters"]["NF"]["max"] = 32
        altered["parameters"]["M"]["max"] = 50
        text = wrapper(altered, Decimal("2.5e-9"), Decimal(0))
        self.assertIn("nf_count > (32)", text)
        self.assertIn("m_count > (50)", text)
        self.assertIn("w < (9.0E-8*max(nf_count,1))", text)
        for label in ("wf_below_min", "wf_above_max", "l_below_min", "l_above_max",
                      "nf_not_integer", "m_not_integer", "wf_off_grid", "l_off_grid"):
            self.assertIn("zpdk45_refuse_" + label, text)

    def test_bad_amplitude_refused(self):
        for value in ("-0.001", "NaN", "Infinity"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                render(ROOT, {"n": value, "p": 0})

    def test_mutated_target_is_read(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "models/targets"
            dest.mkdir(parents=True)
            for name, p in (("nmos", "N"), ("pmos", "P")):
                row = next(r for r in json.loads((ROOT / f"models/targets/{name}.json").read_text()) if r["id"] == f"{p}-S-02")
                row["tolerance"]["amount"] = 31
                (dest / f"{name}.json").write_text(json.dumps([row]))
            self.assertEqual(amplitudes(temp), {"n": Decimal("0.031"), "p": Decimal("0.031")})
            row["tolerance"]["kind"] = "rel"
            (dest / "pmos.json").write_text(json.dumps([row]))
            with self.assertRaises(ValueError):
                amplitudes(temp)

    def test_wrong_tt_include_and_shadow_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp)
            (dest / "wrong.lib").write_text("* negative control\n")
            (dest / "corner.lib").write_text(".lib ff\n.lib wrong.lib tt\n.endl ff\n")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_base(dest / "corner.lib")
            (dest / "zpdk45.lib").write_text("* cwd shadow negative control\n")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_base(ROOT / "models/lib/zpdk45_corner.lib", dest)
