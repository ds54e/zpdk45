# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen targets, unloaded slice documentation and synthetic acceptance controls."""

from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import unittest


from checks.models.thkox import bench, criteria


ROOT = Path(__file__).resolve().parents[1]
COMPARISON = Path("models/targets/thkox/comparison.json")
MANIFEST = COMPARISON.with_name("SHA256SUMS")
MANIFEST_SHA256 = "e101dab16b6a47f81fae42b07020683a8db5d24c2c91e97624886317d57aaf8a"
FROZEN_FILES = {
    str(COMPARISON), "checks/models/thkox/criteria.py",
    "models/targets/thkox/nmos.json", "models/targets/thkox/pmos.json",
    "devices/thkox/nfet_thkox.json", "devices/thkox/pfet_thkox.json",
}
SLICE_HEADING = "Thick-oxide transistors"
SLICE_LEAD_IN = "In voltage magnitudes relative to source"
MAGNITUDE = r"((?:0|[1-9][0-9]*)(?:\.[0-9]+)?)"
SWEEP = rf"sweep (gate|drain) from {MAGNITUDE} to {MAGNITUDE} V with (gate|drain) at {MAGNITUDE} V"
SLICE_CLAUSES = (
    ("transfer", r"\bsweep gate\b", SWEEP + ", or"),
    ("output", r"\bsweep drain\b", SWEEP + r"\."),
    ("extra points", r"\bTwo further points\b",
     rf"Two further points use {MAGNITUDE} V drain with gate at {MAGNITUDE} or {MAGNITUDE} V\."),
    ("sign convention", r"\bThe [np]MOS gate and drain voltages\b",
     r"The ([np]MOS) gate and drain voltages are (negative|positive) relative to its source\."),
)


def visible_lines(page):
    """Yield prose and headings from the generated Markdown, outside examples and comments."""
    fence = None
    in_comment = False
    for line in page.splitlines():
        if fence:
            if re.fullmatch(rf" {{0,3}}{fence[0]}{{{len(fence)},}}[ \t]*", line):
                fence = None
            continue
        if not in_comment and (opening := re.match(r" {0,3}(?:(`{3,})[^`]*$|(~{3,}))", line)):
            fence = opening[1] or opening[2]
            # A fenced block separates the surrounding paragraphs.
            yield ""
            continue

        had_comment = in_comment or "<!--" in line
        visible = ""
        while line:
            if in_comment:
                _, closing, line = line.partition("-->")
                in_comment = not closing
            else:
                prefix, opening, line = line.partition("<!--")
                visible += prefix
                in_comment = bool(opening)
        if visible.strip() or not had_comment:
            yield visible


def markdown_blocks(page):
    """Yield (is_heading, text) for the visible headings and paragraphs."""
    paragraph = []
    for line in visible_lines(page):
        atx = re.fullmatch(r" {0,3}#{1,6}(?=[ \t]|$)(.*)", line)
        if paragraph and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line):
            yield True, " ".join(paragraph)
            paragraph.clear()
        elif atx or not line.strip():
            if paragraph:
                yield False, " ".join(paragraph)
                paragraph.clear()
            if atx:
                yield True, re.sub(r"[ \t]+#+[ \t]*$", "", atx[1]).strip()
        else:
            paragraph.append(" ".join(line.split()))
    if paragraph:
        yield False, " ".join(paragraph)


def require_one(candidates, label):
    if len(candidates) != 1:
        raise ValueError(f"{label}: expected one, found {len(candidates)}")
    return candidates[0]


def unloaded_slice_paragraph(page):
    blocks = list(markdown_blocks(page))
    section = require_one([i for i, block in enumerate(blocks) if block == (True, SLICE_HEADING)],
                          f"{SLICE_HEADING} section")
    lead_ins = []
    for heading, paragraph in blocks[section + 1:]:
        if heading:
            break
        lead_ins.extend(paragraph for _ in re.finditer(rf"\b{SLICE_LEAD_IN}\b", paragraph, re.IGNORECASE))
    return require_one(lead_ins, "unloaded slice lead-in")


def unloaded_slice_claims(page):
    paragraph = unloaded_slice_paragraph(page)
    # Count clause starts without requiring valid operands, so a malformed repeat counts too.
    starts = [require_one(list(re.finditer(candidate, paragraph, re.IGNORECASE)), f"{name} claim").start()
              for name, candidate, _ in SLICE_CLAUSES]
    if (starts != sorted(starts) or paragraph[:starts[0]] != SLICE_LEAD_IN + ", "
            or any(paragraph[start - 1] != " " for start in starts)):
        raise ValueError("unsupported unloaded slice paragraph syntax")
    claims = {}
    for (name, _, syntax), start, stop in zip(SLICE_CLAUSES, starts, starts[1:] + [len(paragraph)], strict=True):
        match = re.fullmatch(syntax, paragraph[start:stop].strip())
        if match is None:
            raise ValueError(f"unsupported {name} claim syntax")
        claims[name] = match.groups()
    return claims


def voltage_text(value):
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def voltage_pairs(points):
    return ", ".join(f"({voltage_text(g)}, {voltage_text(d)})" for g, d in points) or "none"


def unloaded_slice_mismatches(page):
    """Compare the printed magnitudes and polarity with the bench's signed (VGS, VDS)."""
    claims = unloaded_slice_claims(page)
    polarity, sign_word = claims["sign convention"]
    drain, *gates = map(Decimal, claims["extra points"])
    mismatches = []
    for name in ("nfet_thkox", "pfet_thkox"):
        contract = json.loads((ROOT / f"devices/thkox/{name}.json").read_bytes())
        sign = -1 if contract["polarity"] == polarity.lower() and sign_word == "negative" else 1
        requests = {label: points for label, _, points in bench.sweeps(contract)}
        for clause in ("transfer", "output"):
            swept, start, stop, held, magnitude = claims[clause]
            if swept == held:
                raise ValueError(f"{clause} claim sweeps and holds {held}")
            fixed = Decimal(magnitude).copy_sign(sign)
            endpoints = [tuple(fixed if terminal == held else Decimal(value).copy_sign(sign)
                               for terminal in ("gate", "drain")) for value in (start, stop)]
            points = requests[clause]
            requested = points[:1] + points[-1:]
            held_axis = ("gate", "drain").index(held)
            wrong_hold = next(((i, point) for i, point in enumerate(points) if point[held_axis] != fixed), None)
            if endpoints != requested:
                mismatches.append(f"{name} {clause} (VGS, VDS) endpoints: advertised {voltage_pairs(endpoints)} V, "
                                  f"requested {voltage_pairs(requested)} V")
            elif wrong_hold is not None:
                index, point = wrong_hold
                mismatches.append(f"{name} {clause} held {held}: advertised {fixed} V, "
                                  f"requested {point[held_axis]} V at point {index}")

        advertised = sorted((gate.copy_sign(sign), drain.copy_sign(sign)) for gate in gates)
        core, off = requests["core"], requests["off"]
        requested = sorted(core + off)
        if advertised != requested or len(core) != 1 or len(off) != 1 or advertised[0] == advertised[1]:
            mismatches.append(f"{name} extra points (VGS, VDS): advertised {voltage_pairs(advertised)} V, "
                              f"requested {voltage_pairs(requested)} V")
    return mismatches


class ThickOxideUnloadedSliceTests(unittest.TestCase):
    def setUp(self):
        self.page = (ROOT / "docs/limits.md").read_text()
        self.paragraph = unloaded_slice_paragraph(self.page)
        self.before = f"## {SLICE_HEADING}\n\n"
        self.after = "\n\n### Loaded DC and reverse body bias\n\n"

    def assert_slice_matches(self, page):
        self.assertEqual(unloaded_slice_mismatches(page), [])

    def test_printed_unloaded_slices_match_the_signed_requests(self):
        self.assert_slice_matches(self.page)

    def test_independent_voltage_faults(self):
        cases = (
            ("drain at 0.10 V", "drain at 0.20 V", [
                ("nfet", "transfer", "(0, 0.2), (1.8, 0.2)", "(0, 0.1), (1.8, 0.1)"),
                ("pfet", "transfer", "(0, -0.2), (-1.8, -0.2)", "(0, -0.1), (-1.8, -0.1)"),
            ]),
            ("gate at 1.8 V", "gate at 1.7 V", [
                ("nfet", "output", "(1.7, 0), (1.7, 1.8)", "(1.8, 0), (1.8, 1.8)"),
                ("pfet", "output", "(-1.7, 0), (-1.7, -1.8)", "(-1.8, 0), (-1.8, -1.8)"),
            ]),
            ("0 or 1.0 V", "0 or 0.9 V", [
                ("nfet", "extra points", "(0, 1.8), (0.9, 1.8)", "(0, 1.8), (1, 1.8)"),
                ("pfet", "extra points", "(-0.9, -1.8), (0, -1.8)", "(-1, -1.8), (0, -1.8)"),
            ]),
            ("are negative", "are positive", [
                ("pfet", "transfer", "(0, 0.1), (1.8, 0.1)", "(0, -0.1), (-1.8, -0.1)"),
                ("pfet", "output", "(1.8, 0), (1.8, 1.8)", "(-1.8, 0), (-1.8, -1.8)"),
                ("pfet", "extra points", "(0, 1.8), (1, 1.8)", "(-1, -1.8), (0, -1.8)"),
            ]),
        )
        for original, changed, diagnoses in cases:
            with self.subTest(edit=changed):
                self.assertIn(original, self.paragraph)
                altered = self.before + self.paragraph.replace(original, changed) + self.after
                expected = []
                for device, clause, advertised, requested in diagnoses:
                    quantity = "(VGS, VDS)" if clause == "extra points" else "(VGS, VDS) endpoints"
                    expected.append(f"{device}_thkox {clause} {quantity}: advertised {advertised} V, "
                                    f"requested {requested} V")
                self.assertEqual(unloaded_slice_mismatches(altered), expected)
        self.assert_slice_matches(self.page)

    def test_wrapping_comments_and_fenced_examples(self):
        decoy = f"## {SLICE_HEADING}\n\n{SLICE_LEAD_IN}, sweep gate from invalid\n"
        hidden = f"<!--\n{decoy}```\n-->\n\n  ````markdown\n{decoy}```\n<!--\n  ````\n\n"
        wrapped = "\n".join(self.paragraph.split())
        wrapped = wrapped.replace("sweep\ngate", f"sweep\n<!--\n{decoy}-->\ngate", 1)
        self.assert_slice_matches(self.before + hidden + wrapped + self.after)
        # The last paragraph can end at EOF.
        self.assert_slice_matches(self.before + wrapped)

    def test_malformed_duplicates_are_counted(self):
        duplicates = (
            ("transfer claim", " sweep gate from invalid"),
            ("output claim", " sweep drain from invalid"),
            ("extra points claim", " Two further points use invalid"),
            ("sign convention claim", " The pMOS gate and drain voltages are invalid"),
            ("unloaded slice lead-in", f"\n\n{SLICE_LEAD_IN}, invalid"),
            (f"{SLICE_HEADING} section", f"\n\n## {SLICE_HEADING}\n\nInvalid slices."),
        )
        for label, duplicate in duplicates:
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, f"{label}: expected one, found 2"):
                unloaded_slice_mismatches(self.before + self.paragraph + duplicate + self.after)

    def test_clause_must_be_in_the_selected_paragraph(self):
        incomplete, sign = self.paragraph.rsplit(" The ", 1)
        for boundary in ("\n\n", "\n### Another topic\n", "\n\nAnother topic\n-------------\n"):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(ValueError, "sign convention claim:.*found 0"):
                unloaded_slice_mismatches(self.before + incomplete + boundary + "The " + sign + self.after)

    def test_unloaded_paragraph_must_be_owned_by_the_section(self):
        with self.assertRaisesRegex(ValueError, "unloaded slice lead-in:.*found 0"):
            unloaded_slice_mismatches(self.before + self.after + self.paragraph)
        self.assert_slice_matches(self.before + self.paragraph + self.after + self.paragraph)

    def test_unsupported_voltage_notation_is_refused(self):
        for value in (".10", "+0.10", "1e-1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unsupported transfer claim syntax"):
                unloaded_slice_mismatches(self.before + self.paragraph.replace("0.10", value) + self.after)


def verify_frozen_files(read_bytes):
    """Verify the exact frozen inventory and its pinned contents."""
    manifest = read_bytes(str(MANIFEST))
    pins = {path: digest for digest, path in (line.split() for line in manifest.decode().splitlines())}
    missing = FROZEN_FILES - pins.keys()
    if missing:
        raise ValueError(f"missing manifest entry for {', '.join(sorted(missing))}")
    unlisted = pins.keys() - FROZEN_FILES
    if unlisted:
        raise ValueError(f"unlisted frozen file {', '.join(sorted(unlisted))}")
    if hashlib.sha256(manifest).hexdigest() != MANIFEST_SHA256:
        raise ValueError(f"stale frozen manifest {MANIFEST}")
    for path, digest in pins.items():
        try:
            contents = read_bytes(path)
        except FileNotFoundError as exc:
            raise ValueError(f"missing frozen file {path}") from exc
        if hashlib.sha256(contents).hexdigest() != digest:
            raise ValueError(f"stale frozen file {path}")


class ThickOxideFreezeTests(unittest.TestCase):
    def assert_frozen_change_rejected(self, changes, reason):
        def read_bytes(path):
            if path in changes:
                if changes[path] is None:
                    raise FileNotFoundError(path)
                return changes[path]
            return (ROOT / path).read_bytes()

        with self.assertRaises(ValueError) as caught:
            verify_frozen_files(read_bytes)
        self.assertEqual(str(caught.exception), reason)

    def test_frozen_files(self):
        verify_frozen_files(lambda path: (ROOT / path).read_bytes())

    def test_appended_byte_rejects_stale_file(self):
        changed = (ROOT / COMPARISON).read_bytes() + b" "
        self.assert_frozen_change_rejected({str(COMPARISON): changed}, f"stale frozen file {COMPARISON}")

    def test_dropped_line_rejects_missing_manifest_entry(self):
        lines = (ROOT / MANIFEST).read_bytes().splitlines(keepends=True)
        changed = b"".join(line for line in lines if line.split()[1].decode() != str(COMPARISON))
        self.assert_frozen_change_rejected({str(MANIFEST): changed}, f"missing manifest entry for {COMPARISON}")

    def test_added_line_rejects_unlisted_file(self):
        path = "models/targets/thkox/extra.json"
        contents = b"{}\n"
        digest = hashlib.sha256(contents).hexdigest()
        changed = (ROOT / MANIFEST).read_bytes() + f"{digest}  {path}\n".encode()
        self.assert_frozen_change_rejected({str(MANIFEST): changed, path: contents}, f"unlisted frozen file {path}")

    def test_missing_frozen_file(self):
        self.assert_frozen_change_rejected({str(COMPARISON): None}, f"missing frozen file {COMPARISON}")

    def test_updated_file_and_line_reject_stale_manifest(self):
        original = (ROOT / COMPARISON).read_bytes()
        changed = original + b" "
        old_digest = hashlib.sha256(original).hexdigest()
        new_digest = hashlib.sha256(changed).hexdigest()
        old_line = f"{old_digest}  {COMPARISON}\n".encode()
        new_line = f"{new_digest}  {COMPARISON}\n".encode()
        manifest = (ROOT / MANIFEST).read_bytes().replace(old_line, new_line)
        self.assert_frozen_change_rejected({str(MANIFEST): manifest, str(COMPARISON): changed},
                                           f"stale frozen manifest {MANIFEST}")


class ThickOxideEvidenceTests(unittest.TestCase):
    def test_all_five_sources_admitted_and_credited(self):
        notice = (ROOT / "NOTICE").read_text()
        expected = {"itrs-2005-wireless", "itrs-2007-wireless", "itrs-2009-wireless",
                    "arxiv-1811-09987", "arxiv-1811-11497"}
        for polarity in ("nmos", "pmos"):
            table = json.loads((ROOT / COMPARISON.with_name(polarity + ".json")).read_bytes())
            source_ids = set(table["context"]["source_ids"])
            for row in table["rows"]:
                source_ids.update(row["source_ids"])
            self.assertEqual(source_ids, expected)
        for source in expected:
            path = f"sources/{source}.json"
            record = json.loads((ROOT / path).read_bytes())
            self.assertEqual((record["id"], record["status"]), (source, "ADMITTED"))
            self.assertTrue(record["license"] and record["provides"])
            self.assertIn(path, notice)

    def test_panel_dispositions(self):
        data = json.loads((ROOT / COMPARISON).read_bytes())
        self.assertEqual(data["source_ids"], ["arxiv-1811-09987"])
        self.assertEqual(data["use"], "held-out comparison")
        rows = data["rows"]
        self.assertEqual(
            {key: (row["panel"], row["status"]) for key, row in rows.items()},
            {"N-TO-12": ("4(b)", "observed"), "P-TO-12": ("5(b)", "observed"),
             "N-TO-13": ("4(d)", "observed"), "P-TO-13": ("5(a)", "observed")},
        )
        output = rows["N-TO-12"]
        self.assertEqual(output["mappings"], {"rail_fraction": "observed",
                                              "absolute_overdrive": "indeterminate"})
        self.assertTrue(output["missing"])
        self.assertEqual(data["registration"]["approximate_Vth_V"], {"nmos": 0.80, "pmos": -0.97})
        self.assertEqual(output["project"], {"VGS_V": 1.8, "VDS_V": [0.45, 0.9, 1.35],
                                            "anchor_VDS_V": 1.8})
        trace, = output["traces"]
        self.assertEqual((trace["VGS_V"], trace["VBS_V"]), (5, 0))
        self.assertEqual([(p["VDS_V"], p["ID_mA"]) for p in trace["readings"]],
                         [(1.25, .40), (1.8, .53), (2.5, .63), (3.75, .67), (5, .67)])
        for key, sign in (("N-TO-13", 1), ("P-TO-13", -1)):
            with self.subTest(row=key):
                row = rows[key]
                self.assertEqual(row["orders"], ["strictly increasing abs(ID)"])
                self.assertEqual(row["reference"]["VDS_V"], sign * 0.1)
                self.assertEqual(row["project"]["VGS_V"], [sign * g for g in (0.2, 1, 1.8)])

    def test_pmos_fractional_slope_intervals(self):
        row = json.loads((ROOT / COMPARISON).read_bytes())["rows"]["P-TO-12"]
        self.assertEqual(row["orders"], ["strictly increasing abs(ID)",
                                         "second mean slope smaller than first"])
        for side, gate in (("reference", -5), ("project", -1.8)):
            with self.subTest(side=side):
                self.assertEqual(row[side]["VGS_V"], gate)
                self.assertEqual(row[side]["VDS_V"], [gate / 4, gate / 2, gate])


def fixture(polarity):
    """Synthetic signed terminal observations. Nothing here is a fitted current."""
    table = json.loads((ROOT / COMPARISON.with_name(polarity + ".json")).read_bytes())
    comparison = json.loads((ROOT / COMPARISON).read_bytes())
    settings = dict(supply_V=1.8, reported_Tox_nm=3, nominal_gate_nm=180,
                    drawn_nominal_L_nm=180, TOXE_nm=3, EPSROX=3.9)
    nmos = polarity == "nmos"
    s = 1 if nmos else -1
    threshold_step = 50 if nmos else 55
    coupons = {}
    for width in (1000, 1250):
        for length in (180, 1800):
            threshold_current = Decimal("1e-7") * width / length
            current = {(s * k / 100, s * .1): s * threshold_current * Decimal(k + 1)
                       / (threshold_step + 1) for k in range(181)}
            drive = {(True, 180): 300, (True, 1800): 50,
                     (False, 180): -150, (False, 1800): -25}[nmos, length]
            full = Decimal(drive * width) / 10**9
            current[s * 1.8, s * 1.8] = full
            current[s * 1.8, s * 1.35] = Decimal("0.9") * full
            current[s, s * 1.8] = full / 3
            current[0, s * 1.8] = current[s, s * 1.8] / 10
            for drain, fraction in [(.45, ".60" if nmos else ".40"),
                                    (.90, ".94" if nmos else ".65")]:
                current[s * 1.8, s * drain] = full * Decimal(fraction)
            coupons[width, length] = current
    return table, comparison, settings, coupons


class ThickOxideTargetTests(unittest.TestCase):
    def test_baseline_both_polarities_and_holdouts(self):
        for polarity, prefix in (("nmos", "N-TO-"), ("pmos", "P-TO-")):
            table, evidence, settings, coupons = fixture(polarity)
            results = criteria.check_nominal(table, evidence, settings, coupons)
            self.assertEqual({k: v for k, v in results.items() if v["status"] != "pass"}, {})
            self.assertEqual({k[0] for k in results}, {prefix + f"{i:02}" for i in range(1, 14)})
            for i in (9, 10):
                self.assertEqual({(w, l) for row, w, l in results if row == prefix + str(i).zfill(2)},
                                 set(coupons))
            self.assertEqual(len(results), 24)
            rows = table["rows"]
            vt, short, long = (.5, 300, 50) if polarity == "nmos" else (-.55, -150, -25)
            self.assertEqual([row["value"] for row in rows[:8]], [1.8, 3, 180, 3, vt, vt, short, long])
            self.assertEqual(rows[3]["condition"]["EPSROX"], 3.9)
            for row in rows:
                self.assertTrue(all(row[field] for field in ("quantity", "method", "unit", "reason")))
            for row in rows[:3]:
                self.assertEqual(row["class"], "ROADMAP")
                self.assertEqual(set(row["source_ids"]), {"itrs-2007-wireless", "itrs-2005-wireless"})
                self.assertIn("2010", row["locator"])
            for row in rows[3:11]:
                self.assertEqual((row["class"], row["source_ids"]), ("PROJECT_VALUE", []))
            for row in rows[11:]:
                self.assertEqual((row["class"], row["source_ids"]), ("PREPRINT", ["arxiv-1811-09987"]))
            self.assertEqual([r["id"] for r in criteria.fit_rows(table)],
                             [prefix + f"{i:02}" for i in range(4, 9)])

    def test_missing_row_changed_fit_membership_and_holdout(self):
        for mutate in (lambda t: t["rows"].pop(5),
                       lambda t: t["rows"].append(t["rows"][0]),
                       lambda t: t["rows"][3].update(use="check"),
                       lambda t: t["rows"][11].update(use="fit"),
                       lambda t: t["rows"][4]["condition"].update(W_nm=1250),
                       lambda t: t["holdout"]["repeat_rows"].pop()):
            table, *_ = fixture("nmos")
            mutate(table)
            with self.assertRaises(ValueError):
                criteria.fit_rows(table)

    def test_required_settings_and_signed_drive_bands(self):
        table, evidence, settings, coupons = fixture("pmos")
        for field, row in (("drawn_nominal_L_nm", "03"), ("EPSROX", "04"), ("TOXE_nm", "04")):
            for bad in (None, 0):
                changed = dict(settings)
                if bad is None:
                    changed.pop(field)
                else:
                    changed[field] = bad
                verdict = criteria.check_nominal(table, evidence, changed, coupons)
                self.assertEqual(verdict["P-TO-" + row, None, None]["status"], "fail")
        for width in (1000, 1250):
            for drive, status in [(-187.5, "pass"), (-112.5, "pass"), (-112.49, "fail"),
                                  (-187.51, "fail"), (150, "fail")]:
                coupons[width, 180][-1.8, -1.8] = Decimal(str(drive)) * width / 10**9
                results = criteria.check_nominal(table, evidence, settings, coupons)
                self.assertEqual(results["P-TO-07", width, 180]["status"], status)

    def test_signed_threshold_interpolation_and_ambiguous_crossing(self):
        table, evidence, settings, coupons = fixture("pmos")
        cond = table["rows"][4]["condition"]
        currents = coupons[1000, 180]
        target = Decimal("1e-7") * 1000 / 180
        for k in range(181):
            currents[-k/100, -.1] = -target * (2 if k > 54 else Decimal(".5"))
        self.assertAlmostEqual(float(criteria.threshold(currents, cond, 1000, 180)), -.545)
        for first in (50, 60):
            for k in range(181):
                factor = 2 if k > first else Decimal(".5") if k < first else 1
                currents[-k/100, -.1] = -target * factor
            self.assertEqual(criteria.threshold(currents, cond, 1000, 180), Decimal(-first)/100)
            checked = criteria.check_nominal(table, evidence, settings, coupons)
            self.assertEqual(checked["P-TO-05", 1000, 180]["status"], "pass")
        for value in (-target / 2, -target):
            changed = dict(currents)
            changed[-.61, -.1] = value
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                criteria.threshold(changed, cond, 1000, 180)
        with self.assertRaisesRegex(ValueError, "missing"):
            criteria.threshold({k: -target / 2 for k in currents}, cond, 1000, 180)

    def test_probe_ratios_plateau_and_missing_observations(self):
        args = fixture("nmos")
        coupon = args[-1][1250, 1800]
        full = coupon[1.8, 1.8]
        def check(index):
            return criteria.check_nominal(*args)[f"N-TO-{index:02}", 1250, 1800]["status"]

        for core, status in ((full, "fail"), (-full, "fail"), (full/2, "pass")):
            coupon[1, 1.8] = core
            self.assertEqual(check(9), status)
        coupon[0, 1.8] = coupon[1, 1.8] / 10
        self.assertEqual(check(10), "pass")
        coupon[0, 1.8] += Decimal("1e-12")
        self.assertEqual(check(10), "fail")
        coupon[1, 1.8] = 0
        self.assertEqual([check(9), check(10)], ["fail", "fail"])
        for ratio, status in [(".8", "pass"), ("1", "pass"), (".799", "fail"), ("1.001", "fail")]:
            coupon[1.8, 1.35] = full * Decimal(ratio)
            self.assertEqual(check(11), status)
        del coupon[1.8, 1.8]
        self.assertEqual([check(9), check(11), check(12)], ["fail"] * 3)

    def test_measured_orders_indeterminate_and_reversed(self):
        for polarity, key, s in (("nmos", "N", 1), ("pmos", "P", -1)):
            args = fixture(polarity)
            evidence = args[1]["rows"]
            coupon = args[-1][1250, 1800]
            for index in (12, 13):
                row = f"{key}-TO-{index}"
                def status():
                    return criteria.check_nominal(*args)[row, 1250, 1800]["status"]
                evidence[row]["status"] = "indeterminate"
                self.assertEqual(status(), "indeterminate")
                evidence[row]["status"] = "observed"
                if index == 13:
                    coupon[s*.2, s*.1] = 0
                    self.assertEqual(status(), "pass")
                    coupon[s, s*.1] = coupon[s*.2, s*.1]
                    self.assertEqual(status(), "fail")
                elif polarity == "pmos":
                    coupon[-1.8, -.9] = coupon[-1.8, -1.8] * Decimal(".55")
                    self.assertEqual(status(), "fail")  # still rising, final slope steeper

    def test_frozen_fractional_mapping_in_context(self):
        args = fixture("nmos")
        result = criteria.check_nominal(*args)["N-TO-12", 1250, 1800]
        for p, d, ref in zip(result["points"], (1.25, 2.5, 3.75), (.40/.67, .63/.67, 1)):
            self.assertEqual(p["reference_VDS_V"], d)
            self.assertEqual(p["gate_bracket_V"], (5, 5))
            self.assertAlmostEqual(float(p["references"]["rail_fraction"]), ref)
            self.assertIsNone(p["reference_difference"])
        trace, = args[1]["rows"]["N-TO-12"]["traces"]
        anchor = trace["readings"][-1]
        interval = anchor.pop("interval_mA")
        self.assertEqual(criteria.check_nominal(*args)["N-TO-12", 1250, 1800]["status"], "indeterminate")
        anchor["interval_mA"] = interval
        del trace["VGS_V"]
        result = criteria.check_nominal(*args)
        self.assertEqual(result["N-TO-12", 1250, 1800]["status"], "indeterminate")
        self.assertEqual(result["N-TO-13", 1250, 1800]["status"], "pass")

    def test_interpolate_within_each_trace_before_interpolating_gate(self):
        def trace(gate, currents):
            return {"VGS_V": gate, "VBS_V": 0, "readings": [
                {"VDS_V": d, "ID_mA": i, "interval_mA": [i, i]} for d, i in zip((1, 3), currents)]}
        traces = [trace(2, (1, 2)), trace(4, (1, 4))]
        (lo, centre, hi), bracket = criteria.mapped_reference(traces, 3, 2, 3)
        self.assertEqual((lo, centre, hi), (Decimal(".6875"),) * 3)
        self.assertEqual(bracket, (2, 4))
        for gate, drain, anchor in [(1, 2, 3), (5, 2, 3), (3, .99, 3), (3, 2, 3.01)]:
            with self.assertRaises(criteria.Indeterminate):
                criteria.mapped_reference(traces, gate, drain, anchor)

    def test_residual_and_uncertainty_boundaries(self):
        allowances = fixture("nmos")[1]["mapping_rules"]["allowances"]
        self.assertEqual([allowances[k] for k in ("reading", "process_transfer", "max_abs_residual",
                                                   "max_reference_difference")], [.05, .15, .20, .15])
        # Test the two residuals separately, and the sensitivity with both residuals inside.
        for project, absolute, fractional, status in [
            (.7, .50, .65, "pass"), (.3, .5, .5, "pass"),
            (.7, .499, .6, "fail"), (.7, .6, .499, "fail"), (.6, .5, .651, "fail")]:
            refs = {"absolute_overdrive": [absolute]*3, "rail_fraction": [fractional]*3}
            self.assertEqual(criteria.residuals(project, refs, allowances)["status"], status)
        refs = {"rail_fraction": [.45, .5, .55]}
        with self.assertRaises(criteria.Indeterminate):
            criteria.residuals(.5, refs, allowances)
        self.assertEqual(criteria.residuals(.7, refs, allowances, fraction_only=True)["status"], "pass")
        self.assertEqual(criteria.residuals(.701, refs, allowances, fraction_only=True)["status"], "fail")
        refs["rail_fraction"][0] = .449
        with self.assertRaisesRegex(criteria.Indeterminate, "uncertainty"):
            criteria.residuals(.5, refs, allowances, fraction_only=True)
