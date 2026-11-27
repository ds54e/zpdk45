# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Admission records in sources/ must be complete before any value is used."""

import json
import copy
import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = ("id", "status", "decision", "license", "attribution", "provides")
TOOL_KINDS = ("TOOL_DISTRIBUTION", "DISTRIBUTION_PACKAGE")
LIBRELANE = "librelane-3.0.17"
WHEEL_IDENTITY = ("filename", "url", "bytes", "sha256")
# SHA-256 of the compact JSON array of sorted WHEEL_IDENTITY tuples from the
# PyPI file capture, cross-checked against the downloaded wheels and manifest.
LIBRELANE_WHEEL_IDENTITIES = "c05aeeb8826b08f495c8fd022f0d6e3042cdb9e927cb427c2b1e8e2d2a74e013"


def validate_librelane_wheels(check, record, records):
    check.assertEqual(record.get("kind"), "TOOL_DISTRIBUTION")
    check.assertEqual(record["status"], "ADMITTED")
    packages = record.get("packages")
    check.assertIsInstance(packages, list)
    check.assertEqual(len(packages), 29)
    identities = []
    by_name = {}
    for package in packages:
        for field in ("name", "version", "filename", "url", "sha256", "license", "attribution"):
            value = package.get(field)
            check.assertIsInstance(value, str, field)
            check.assertTrue(value.strip(), field)
        name, version = package["name"], package["version"]
        normalized = re.sub(r"[-_.]+", "_", name).lower()
        check.assertNotIn(normalized, by_name)
        by_name[normalized] = package
        stem = f"{normalized}-{version}"
        filename = package["filename"]
        check.assertTrue(filename.startswith(stem + "-") and filename.endswith(".whl"), filename)
        check.assertTrue(package["url"].startswith("https://files.pythonhosted.org/packages/"), filename)
        check.assertTrue(package["url"].endswith("/" + filename), filename)
        check.assertIs(type(package.get("bytes")), int, filename)
        check.assertGreater(package["bytes"], 0, filename)
        check.assertRegex(package["sha256"], r"^[0-9a-f]{64}$", filename)
        evidence = package.get("wheel_license_evidence")
        check.assertIsInstance(evidence, dict, filename)
        check.assertEqual(evidence.get("metadata_path"), stem + ".dist-info/METADATA")
        check.assertIn(evidence.get("field"), ("License-Expression", "License", "Classifier", "Description"))
        declaration = evidence.get("declaration")
        check.assertIsInstance(declaration, str, filename)
        check.assertTrue(declaration.strip(), filename)
        if evidence["field"] == "License-Expression":
            check.assertEqual(package["license"], declaration, filename)
        identities.append(tuple(package[field] for field in WHEEL_IDENTITY))
    payload = json.dumps(sorted(identities), separators=(",", ":")).encode()
    check.assertEqual(hashlib.sha256(payload).hexdigest(), LIBRELANE_WHEEL_IDENTITIES,
                      "wheel file identities differ from the verified PyPI capture")

    primary, klayout = by_name["librelane"], by_name["klayout"]
    check.assertEqual(primary["version"], "3.0.17")
    check.assertEqual(klayout["version"], "0.30.7")
    check.assertEqual(record.get("klayout_record"), "sources/klayout-0.30.7.json")
    for field in (*WHEEL_IDENTITY, "license"):
        check.assertEqual(record.get(field), primary[field], field)
        check.assertEqual(records["klayout-0.30.7"][field], klayout[field], field)


def validate_record(check, path, record, records):
    """One admission schema; distribution packages inherit a base-image identity."""
    for key in REQUIRED:
        check.assertTrue(record.get(key), f"{path.name}: {key}")
    provides = record["provides"]
    check.assertIsInstance(provides, list, f"{path.name}: provides must be a list")
    for index, description in enumerate(provides):
        check.assertTrue(isinstance(description, str) and description.strip(),
                         f"{path.name}: provides[{index}] must be a nonblank string")
    check.assertEqual(record["id"], path.stem)
    check.assertIn(record["status"], ("ADMITTED", "PROPOSED", "REJECTED", "RECORDED"))
    date = "recorded" if record["status"] == "RECORDED" else "admitted"
    check.assertTrue(record.get(date), f"{path.name}: {date}")
    check.assertTrue(record.get("url"), f"{path.name}: url")
    check.assertIs(type(record.get("redistributed")), bool, f"{path.name}: redistributed")
    kind = record.get("kind")
    check.assertIn(kind, (None, "TOOL_IMPLEMENTATION_REFERENCE", *TOOL_KINDS))
    if record["status"] == "RECORDED":
        check.assertIsNone(kind)
        check.assertRegex(record["recorded"], r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        check.assertIs(record["redistributed"], False)
        commit = record.get("commit", "")
        check.assertTrue(commit, f"{path.name}: needs sha256 or commit")
        check.assertIn(commit, record["url"])
    if kind in TOOL_KINDS:
        check.assertEqual(record.get("schema_version"), 1)
        check.assertIs(record["redistributed"], False)
    if kind == "DISTRIBUTION_PACKAGE":
        # A base-image digest is not a digest of an installed Python executable.
        for key in ("origin_record", "base_image", "package", "version", "version_match",
                    "identity_note"):
            check.assertTrue(record.get(key), f"{path.name}: {key}")
        check.assertEqual(record["version_match"], "major_minor")
        check.assertRegex(record["version"], r"^[0-9]+\.[0-9]+$")
        check.assertRegex(record["origin_record"], r"^sources/[a-z0-9][a-z0-9.-]*\.json$")
        origin_id = Path(record["origin_record"]).stem
        check.assertIn(origin_id, records, f"{path.name}: missing origin record")
        origin = records[origin_id]
        check.assertEqual(origin.get("kind"), "TOOL_DISTRIBUTION")
        check.assertEqual(origin.get("status"), "ADMITTED")
        validate_record(check, Path(record["origin_record"]), origin, records)
        check.assertRegex(origin.get("sha256", ""), r"^[0-9a-f]{64}$")
        check.assertEqual(record["base_image"], origin.get("image"))
        check.assertTrue(record["base_image"].endswith("@sha256:" + origin["sha256"]))
    else:
        identity = record.get("sha256") or record.get("commit")
        check.assertTrue(identity, f"{path.name}: needs sha256 or commit")
    if "sha256" in record:
        check.assertRegex(record["sha256"], r"^[0-9a-f]{64}$")
    if "commit" in record:
        check.assertRegex(record["commit"], r"^[0-9a-f]{40}$")
    if path.stem == LIBRELANE:
        validate_librelane_wheels(check, record, records)

# The admission records supply these pins for the measurements and PDF identity.
HART = {
    "hart-2020-cryo-mismatch": (
        "10.1109/JEDS.2020.2976546",
        "2f0f8d710e43cfc473a6c3771bce08b3b789ce9e389c1351dcdf219d33a99405",
        "Characterization and Modeling of Mismatch in Cryo-CMOS", "263-273", "PRIMARY"),
    "hart-2020-subthreshold-mismatch": (
        "10.1109/JEDS.2020.2988730",
        "0f1a691225d51db40440d5e71081bda819a34fda8bda4b08099f5830418e7f5a",
        "Subthreshold Mismatch in Nanometer CMOS at Cryogenic Temperatures", "797-806", "NONE"),
}
PRIMARY, SECONDARY = HART
PROVENANCE = (
    "Independently verified on 2026-11-04. "
    "The record was prepared without reading the PDF or recomputing its hash."
)
COEFFICIENTS = (
    (40, "nMOS", "A_VT", 3.2, "mV·µm"),
    (40, "nMOS", "A_beta", 5.6, "%·µm"),
    (40, "pMOS", "A_VT", 3.2, "mV·µm"),
    (40, "pMOS", "A_beta", 5.3, "%·µm"),
    (120, "nMOS", "A_VT", 4.5, "mV·µm"),
    (120, "nMOS", "A_beta", 7.4, "%·µm"),
    (120, "pMOS", "A_VT", 3.4, "mV·µm"),
    (120, "pMOS", "A_beta", 6.3, "%·µm"),
    (400, "nMOS", "A_VT", 5.7, "mV·µm"),
    (400, "nMOS", "A_beta", 9.5, "%·µm"),
    (400, "pMOS", "A_VT", 3.9, "mV·µm"),
    (400, "pMOS", "A_beta", 6.0, "%·µm"),
)


def validate_hart_records(check, records):
    """Check the admitted facts independently; also accepts in-memory controls."""
    check.assertEqual(set(records), set(HART))
    for source_id, (doi, sha, title, pages, numeric_use) in HART.items():
        record = records[source_id]
        for key, expected in {
            "id": source_id, "status": "ADMITTED", "class": "PEER_REVIEWED",
            "admitted": "2026-11-04", "doi": doi, "sha256": sha,
            "url": "https://doi.org/" + doi, "numeric_use": numeric_use,
            "license": "CC-BY-4.0",
            "license_url": "https://creativecommons.org/licenses/by/4.0/legalcode",
            "verification": PROVENANCE,
        }.items():
            check.assertEqual(record[key], expected, (source_id, key))
        check.assertIs(record["pdf_in_git"], False)
        check.assertIs(record["redistributed"], False)
        check.assertEqual(record["bibliography"], {
            "title": title,
            "authors": ["P. A. 't Hart", "M. Babaie", "Edoardo Charbon",
                        "Andrei Vladimirescu", "Fabio Sebastiano"],
            "journal": "IEEE Journal of the Electron Devices Society",
            "volume": "8", "pages": pages, "year": 2020,
        })
        for author in record["bibliography"]["authors"]:
            check.assertIn(author, record["attribution"])
        check.assertIn(title, record["attribution"])
        check.assertIn(doi, record["attribution"])
        metadata = record["bibliographic_verification"]
        check.assertEqual(metadata["verified_by"], "independent check")
        check.assertEqual(metadata["checked_UTC_date"], "2026-11-04")
        check.assertEqual(metadata["license_content_version"], "vor")
        check.assertEqual(metadata["metadata_url"], "https://api.crossref.org/works/" + doi)
        check.assertIn("Publisher-deposited Crossref", metadata["method"])
        check.assertNotIn("issue", record["bibliography"])
        for field in ("bytes", "retrieved_utc", "download_url"):
            check.assertNotIn(field, record)
        check.assertEqual(len(record["metadata_gaps"]), 5)
        check.assertEqual(record["temperature_policy"]["PDK_temperature_range_C"], [-40, 125])
        check.assertEqual(record["temperature_policy"]["A_temperature_dependence_evaluation"],
                          "EXCLUDED_UNTIL_SOURCE_ADMITTED")
        check.assertEqual(record["temperature_policy"]["MOD_MC_verdict_reason"], "INCONCLUSIVE")
        check.assertEqual(record["temperature_policy"]["above_room_temperature_source_support"], "NONE")
        check.assertIn("above room temperature", record["temperature_policy"]["reason"])
        check.assertIs(record["process_policy"]["cross_paper_process_threshold_difference"], True)
        check.assertIs(record["process_policy"]["numeric_pooling_permitted"], False)

    primary, secondary = records[PRIMARY], records[SECONDARY]
    check.assertEqual(primary["measurement_location"],
                      {"table": 1, "PDF_page": 5, "printed_page": 267})
    check.assertEqual(len(primary["measured_coefficients"]), 12)
    actual = []
    for row in primary["measured_coefficients"]:
        check.assertEqual(set(row), {"source_L_nm", "polarity", "quantity", "value",
                                     "unit", "temperature_K", "type"})
        check.assertIn(type(row["value"]), (int, float))
        check.assertIs(type(row["source_L_nm"]), int)
        check.assertIs(type(row["temperature_K"]), int)
        check.assertEqual(row["temperature_K"], 300)
        check.assertEqual(row["type"], "MEASURED")
        actual.append(tuple(row[k] for k in ("source_L_nm", "polarity", "quantity", "value", "unit")))
    check.assertEqual(tuple(actual), COEFFICIENTS)
    check.assertEqual(primary["owner_tolerance"]["relative"], 0.2)
    check.assertEqual(primary["owner_tolerance"]["origin"], "OWNER_PROJECT_TOLERANCE")
    check.assertIn("not a paper confidence interval", primary["owner_tolerance"]["reason"])
    geometry = primary["geometry_policy"]
    check.assertEqual(geometry["PDK_length_mapping"], "OWNER_APPROVED_THREE_POINTS")
    check.assertEqual(geometry["points"], [
        {"drawn_L_nm": 50, "source_L_nm": 40},
        {"drawn_L_nm": 120, "source_L_nm": 120},
        {"drawn_L_nm": 400, "source_L_nm": 400}])
    check.assertIn("not a measured 50 nm source coefficient", geometry["mapping_note"])
    check.assertIs(geometry["interpolation_permitted"], False)
    check.assertIs(geometry["L_ge_1um_extrapolation_permitted"], False)
    check.assertEqual(geometry["L_bin_boundary"], "UNSPECIFIED; discrete points only.")
    check.assertIn("UNEVALUATED", geometry["other_lengths"])
    check.assertIn("L >= 1 µm", geometry["other_lengths"])
    confidence = primary["confidence_intervals_95"]
    check.assertEqual(confidence["status"], "VERIFIED_BY_SECOND_REVIEWER")
    check.assertEqual(confidence["confidence_percent"], 95)
    check.assertEqual(confidence["missing_source_L_nm"], [])
    check.assertEqual(confidence["verification"], PROVENANCE)
    # Paper CI95 half-widths are independent pins, not derived from the owner allowance.
    half_widths = (0.2, 0.2, 0.1, 0.3, 0.2, 0.4, 0.2, 0.3, 0.3, 0.5, 0.3, 0.4)
    check.assertEqual(confidence["intervals"], [
        {"source_L_nm": length, "polarity": polarity, "quantity": quantity,
         "centre": centre, "half_width": width, "unit": unit}
        for (length, polarity, quantity, centre, unit), width in zip(COEFFICIENTS, half_widths)])
    check.assertNotIn("measured_coefficients", secondary)
    check.assertEqual(secondary["provides"],
                      ["Qualitative temperature limits at or below 300 K only; no numeric calibration."])
    temperature = secondary["temperature_evidence"]
    check.assertEqual(temperature["measured_temperature_max_K"], 300)
    check.assertEqual(temperature["short_L_nm"], 40)
    check.assertEqual(temperature["short_A_VT_temperature_change"],
                      "NO_SIGNIFICANT_CHANGE_IN_MEASURED_DATASET")
    check.assertIs(temperature["blanket_temperature_invariance"], False)
    long = temperature["long_device"]
    for key, expected in {
        "body_printed_page": 802, "body_L_nm": 400,
        "corresponding_figure_legend_L_nm": 1200,
        "actual_long_length": "UNRESOLVED", "A_VT_ratio_4_2K_to_300K_approx": 1.5,
    }.items():
        check.assertEqual(long[key], expected)
    check.assertIs(long["internal_length_inconsistency"], True)


def validate_no_pdfs(check, paths):
    """Suffix check is case insensitive and never opens a candidate PDF."""
    check.assertFalse([str(path) for path in paths if Path(path).suffix.lower() == ".pdf"])


def hart_records():
    return {source_id: json.loads((ROOT / "sources" / (source_id + ".json")).read_text())
            for source_id in HART}


def validate_c08_record(check, record):
    """Pin the admitted capture and the continuing page/use restrictions."""
    check.assertEqual(record["id"], "sakurai-spn-20000471-capacitance")
    check.assertEqual(record["status"], "ADMITTED")
    check.assertEqual(record["sha256"],
                      "7850e5f03a3be10cb86d3740f7724ca442fe05facf202a7b3482e76fdc5e5b1f")
    check.assertEqual(record["bytes"], 3441874)
    check.assertEqual(record["url"],
                      "https://lowpower.sakura.ne.jp/sakurai-lab/SPN/2000/20000471.pdf")
    check.assertIs(record["redistributed"], False)
    check.assertIs(record["pdf_in_git"], False)
    use = record["use_restriction"]
    check.assertEqual(use["allowed_pdf_pages"], [44, 45])
    check.assertEqual(use["excluded_pages"], "ALL_OTHER_PAGES")
    check.assertEqual(use["allowed_expressions"], ["C1", "C2", "C12"])
    for expression in record["expressions"].values():
        check.assertIn(expression["pdf_page"], use["allowed_pdf_pages"])


class SourcesTest(unittest.TestCase):
    def assert_admitted_source_decision(self, decisions, record):
        _, heading, rest = decisions.partition('## Source admissions\n')
        self.assertTrue(heading, 'missing Source admissions section')
        section = rest.split('\n## ', 1)[0]
        entries = re.split(r'^- \*\*', section, flags=re.M)[1:]
        source = record['id']
        matches = [entry for entry in entries if f'(../sources/{source}.json)' in entry]
        self.assertEqual(len(matches), 1, f'expected one decision for {source}')
        title = matches[0].partition('.**')[0]
        self.assertTrue(title.endswith(f"({record['admitted']})"), f'wrong date for {source}')

    def test_admitted_sources_have_dated_decisions(self):
        decisions = (ROOT/'docs/decisions.md').read_text()
        for path in sorted((ROOT/'sources').glob('*.json')):
            record = json.loads(path.read_text())
            if record['status'] == 'ADMITTED':
                with self.subTest(source=path.stem):
                    if path.stem == LIBRELANE:
                        # The trial admission is published beside its wheel credits.
                        self.assert_librelane_trial_admission((ROOT/'NOTICE').read_text(), record)
                    else:
                        self.assert_admitted_source_decision(decisions, record)

    def assert_librelane_trial_admission(self, notice, record):
        separator = '-' * 79
        heading = f'LibreLane 3.0.17 (sources/{LIBRELANE}.json)\n{separator}\n'
        self.assertEqual(notice.count(heading), 1)
        section = notice.split(heading, 1)[1].split('\n' + separator + '\n', 1)[0]
        decision = (f"Admitted on {record['admitted']} for the counter example's "
                    "interface trial in a separate Python environment.")
        self.assertIn(decision, ' '.join(section.split()))

    def test_librelane_trial_admission_rejects_wrong_date(self):
        record = json.loads((ROOT/'sources'/f'{LIBRELANE}.json').read_text())
        notice = (ROOT/'NOTICE').read_text()
        with self.assertRaises(AssertionError):
            self.assert_librelane_trial_admission(notice.replace(record['admitted'], '2026-11-23'), record)

    def test_librelane_wheel_identity_negative_controls(self):
        paths = [ROOT/'sources'/f'{source}.json' for source in (LIBRELANE, 'klayout-0.30.7')]
        records = {path.stem: json.loads(path.read_text()) for path in paths}
        record = records[LIBRELANE]
        for field, replacement in (("sha256", "0" * 64), ("bytes", 1)):
            with self.subTest(field=field):
                changed = copy.deepcopy(record)
                changed["packages"][0][field] = replacement
                with self.assertRaisesRegex(AssertionError, "wheel file identities differ"):
                    validate_record(self, paths[0], changed, records)
        changed = copy.deepcopy(record)
        del changed["packages"][0]["wheel_license_evidence"]
        with self.assertRaises(AssertionError):
            validate_record(self, paths[0], changed, records)

    def test_source_decision_check_detects_missing_duplicate_and_misdated_entries(self):
        record = {'id': 'example', 'admitted': '2026-10-30'}
        heading = '## Source admissions\n\n'
        entry = '- **Example (2026-10-30).** [Source record](../sources/example.json)\n'
        self.assert_admitted_source_decision(heading + entry, record)
        for text, message in (
            ('', 'expected one decision'),
            (entry + entry, 'expected one decision'),
            (entry.replace('2026-10-30', '2026-10-31'), 'wrong date'),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(AssertionError, message):
                self.assert_admitted_source_decision(heading + text, record)

    def test_preprint_licence_evidence_for_pinned_version(self):
        record = json.loads((ROOT/'sources/arxiv-2405-17685.json').read_text())
        evidence = record['bibliographic_verification']
        version = '2405.17685v1'
        self.assertEqual(record['url'], f'https://arxiv.org/pdf/{version}')
        self.assertEqual(evidence['metadata_url'], f'https://arxiv.org/abs/{version}')
        self.assertEqual(evidence['license_content_version'], 'v1')
        self.assertEqual(evidence['verified_by'], 'the project')
        self.assertEqual(evidence['checked_UTC_date'], '2026-11-18')
        self.assertEqual(evidence['method'],
                         'Licence link of the version 1 listing, read by the project on 2026-11-18 (UTC).')
        self.assertEqual(record['license'], 'CC BY 4.0')
        self.assertEqual(record['license_url'], 'http://creativecommons.org/licenses/by/4.0/')
        self.assertIs(record['redistributed'], False)

    def test_c08_admission_and_scope_negative_controls(self):
        record = json.loads((ROOT / "sources/sakurai-spn-20000471-capacitance.json").read_text())
        validate_c08_record(self, record)
        notice = (ROOT / 'NOTICE').read_text()
        self.assertIn('inspection and use are restricted to PDF pages 44-45.', notice)
        self.assertIn('lines of a teaching compact-model example', notice)
        self.assertIn('excluded from use and the full-text extraction was removed.', notice)
        self.assertIn('Only the single-wire and two-wire capacitance formula facts are used.', notice)
        for field, value in (("sha256", "0" * 64), ("redistributed", True),
                             ("pdf_in_git", True), ("status", "PROPOSED")):
            with self.subTest(field=field):
                changed = copy.deepcopy(record)
                changed[field] = value
                with self.assertRaises(AssertionError):
                    validate_c08_record(self, changed)
        for field, value in (("allowed_pdf_pages", [44, 45, 46]),
                             ("excluded_pages", "NONE"),
                             ("allowed_expressions", ["C1", "C2", "C12", "model"])):
            with self.subTest(field=field):
                changed = copy.deepcopy(record)
                changed["use_restriction"][field] = value
                with self.assertRaises(AssertionError):
                    validate_c08_record(self, changed)

    def test_c08_hash_verifier_negative_control_without_opening_pdf(self):
        from sources.fetch_sources import verify
        import hashlib
        record = json.loads((ROOT / "sources/sakurai-spn-20000471-capacitance.json").read_text())
        # Synthetic bytes exercise the existing byte verifier, never the PDF.
        data = b"project-authored synthetic capture identity control"
        record["sha256"] = hashlib.sha256(data).hexdigest()
        self.assertEqual(verify(record, data), [("sha256", True)])
        record["sha256"] = "0" * 64
        self.assertEqual(verify(record, data), [("sha256", False)])


    def test_records_are_complete(self):
        paths = sorted((ROOT / "sources").glob("*.json"))
        self.assertTrue(paths)
        records = {path.stem: json.loads(path.read_text()) for path in paths}
        for path in paths:
            with self.subTest(record=path.stem):
                validate_record(self, path, records[path.stem], records)

    def test_provides_requires_a_nonempty_list_of_nonblank_strings(self):
        path = ROOT / "sources/open-pdks-packaging.json"
        record = json.loads(path.read_text())
        validate_record(self, path, record, {})

        descriptions = record["provides"]
        padded = f" \t{descriptions[0]}\n "
        changed = dict(record, provides=[padded, *descriptions[1:]])
        validate_record(self, path, changed, {})
        self.assertEqual(changed["provides"], [padded, *descriptions[1:]])

        for replacement, field in (
            ([], "provides"),
            (descriptions[0], "provides"),
            (["   "], "provides[0]"),
            ([False], "provides[0]"),
            ([*descriptions, ""], f"provides[{len(descriptions)}]"),
        ):
            with self.subTest(provides=replacement):
                changed = dict(record, provides=replacement)
                with self.assertRaisesRegex(AssertionError, re.escape(f"{path.name}: {field}")):
                    validate_record(self, path, changed, {})

    def test_missing_required_field_is_detected_for_every_record(self):
        records = {path.stem: json.loads(path.read_text())
                   for path in (ROOT / "sources").glob("*.json")}
        for source_id, baseline in records.items():
            date = "recorded" if baseline["status"] == "RECORDED" else "admitted"
            for field in (*REQUIRED, date, "url", "redistributed"):
                with self.subTest(record=source_id, missing=field):
                    changed = copy.deepcopy(baseline)
                    del changed[field]
                    with self.assertRaisesRegex(AssertionError, field):
                        validate_record(self, Path(source_id + ".json"), changed, records)

    def test_historical_references_pin_the_cited_locations(self):
        locations = {
            "orfs-nangate45-platform": "flow/platforms/nangate45",
            "open-pdks-packaging": "sky130/README",
            "ihp-sg13g2-packaging": "ihp-sg13g2",
        }
        for source_id, location in locations.items():
            path = ROOT / "sources" / f"{source_id}.json"
            record = json.loads(path.read_text())
            with self.subTest(source=source_id):
                validate_record(self, path, record, {})
                self.assertEqual(record["status"], "RECORDED")
                self.assertTrue(record["url"].endswith(f"/{record['commit']}/{location}"))
                for field, replacement in (("url", "https://example.org/unpinned"),
                                           ("redistributed", True),
                                           ("recorded", "unknown")):
                    with self.subTest(field=field), self.assertRaises(AssertionError):
                        validate_record(self, path, dict(record, **{field: replacement}), {})

    def test_direct_identity_is_required_for_facts_and_tool_distributions(self):
        for path in (ROOT / "sources").glob("*.json"):
            baseline = json.loads(path.read_text())
            if baseline.get("kind") == "DISTRIBUTION_PACKAGE":
                continue
            with self.subTest(record=path.stem, mutation="missing identity"):
                changed = copy.deepcopy(baseline)
                changed.pop("sha256", None)
                changed.pop("commit", None)
                with self.assertRaisesRegex(AssertionError, "needs sha256 or commit"):
                    validate_record(self, path, changed, {})
            for field in ("sha256", "commit"):
                if field in baseline:
                    with self.subTest(record=path.stem, malformed=field):
                        changed = copy.deepcopy(baseline)
                        changed[field] = "invalid digest"
                        with self.assertRaises(AssertionError):
                            validate_record(self, path, changed, {})

    def test_distribution_package_identity_negative_controls(self):
        records = {path.stem: json.loads(path.read_text())
                   for path in (ROOT / "sources").glob("*.json")}
        path = ROOT / "sources/python-3.12-distribution.json"
        baseline = records[path.stem]
        for field in ("origin_record", "base_image", "package", "version", "version_match",
                      "identity_note"):
            with self.subTest(missing=field):
                changed = copy.deepcopy(baseline)
                del changed[field]
                with self.assertRaisesRegex(AssertionError, field):
                    validate_record(self, path, changed, records)
        for field, replacement in (
            ("origin_record", "sources/unrecorded.json"),
            ("origin_record", "sources/ngspice-44.2.json"),
            ("origin_record", "../sources/almalinux-9-container.json"),
            ("base_image", "docker.io/library/almalinux@sha256:" + "0" * 64),
            ("version", "3.12.15"), ("version_match", "unrestricted"),
            ("kind", "TOOL_DISTRIBUTION"), ("kind", "UNKNOWN"),
        ):
            with self.subTest(field=field, replacement=replacement):
                changed = copy.deepcopy(baseline)
                changed[field] = replacement
                with self.assertRaises(AssertionError):
                    validate_record(self, path, changed, records)
        for field, replacement in (("status", "PROPOSED"), ("sha256", "0" * 64),
                                   ("redistributed", True)):
            with self.subTest(origin_field=field):
                changed = copy.deepcopy(records)
                changed["almalinux-9-container"][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_record(self, path, baseline, changed)

    def test_tool_redistribution_is_rejected_for_each_tool_kind(self):
        for path in (ROOT / "sources").glob("*.json"):
            record = json.loads(path.read_text())
            if record.get("kind") in TOOL_KINDS:
                with self.subTest(record=path.stem, kind=record["kind"]):
                    record["redistributed"] = True
                    with self.assertRaises(AssertionError):
                        validate_record(self, path, record, {})

    def test_hart_admission_and_measurement_limits(self):
        validate_hart_records(self, hart_records())


    def test_no_pdf_under_sources_or_issue_evidence(self):
        paths = list((ROOT / "sources").rglob("*"))
        paths += list((ROOT / "build/model-fit").rglob("*"))
        validate_no_pdfs(self, paths)

    def test_wrong_coefficient_units_type_or_temperature_is_detected(self):
        baseline = hart_records()
        for index in range(12):
            for field, replacement in (
                ("value", baseline[PRIMARY]["measured_coefficients"][index]["value"] + 0.1),
                ("value", "3.2"), ("unit", "mV"), ("type", "PROJECT_VALUE"),
                ("temperature_K", 301),
            ):
                with self.subTest(index=index, field=field, replacement=replacement):
                    mutated = copy.deepcopy(baseline)
                    mutated[PRIMARY]["measured_coefficients"][index][field] = replacement
                    with self.assertRaises(AssertionError):
                        validate_hart_records(self, mutated)

        for left, right in ((0, 4), (1, 3)):
            with self.subTest(swapped_indices=(left, right)):
                mutated = copy.deepcopy(baseline)
                rows = mutated[PRIMARY]["measured_coefficients"]
                rows[left]["value"], rows[right]["value"] = rows[right]["value"], rows[left]["value"]
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)

    def test_source_identity_and_redistribution_negative_controls(self):
        baseline = hart_records()
        for source_id in HART:
            for field, replacement in (
                ("sha256", "a" + baseline[source_id]["sha256"][1:]),
                ("doi", baseline[SECONDARY if source_id == PRIMARY else PRIMARY]["doi"]),
                ("pdf_in_git", True), ("redistributed", True),
                ("class", "UNVERIFIED"), ("status", "PROPOSED"),
            ):
                with self.subTest(source_id=source_id, field=field):
                    mutated = copy.deepcopy(baseline)
                    mutated[source_id][field] = replacement
                    with self.assertRaises(AssertionError):
                        validate_hart_records(self, mutated)

    def test_secondary_numeric_or_temperature_overclaim_is_detected(self):
        baseline = hart_records()
        controls = (
            ("numeric_use", "PRIMARY"),
            ("measured_coefficients", baseline[PRIMARY]["measured_coefficients"]),
            ("provides", ["A_VT is temperature invariant for every device."]),
        )
        for field, replacement in controls:
            with self.subTest(field=field):
                mutated = copy.deepcopy(baseline)
                mutated[SECONDARY][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)
        for field, replacement in (
            ("blanket_temperature_invariance", True),
            ("measured_temperature_max_K", 398.15),
            ("short_A_VT_temperature_change", "INVARIANT_AT_ALL_TEMPERATURES"),
        ):
            with self.subTest(field=field):
                mutated = copy.deepcopy(baseline)
                mutated[SECONDARY]["temperature_evidence"][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)

    def test_length_conflict_temperature_gap_and_project_tolerance_are_required(self):
        baseline = hart_records()
        for section, field, replacement in (
            ("temperature_evidence", "long_device", {}),
            ("temperature_policy", "above_room_temperature_source_support", "SUPPORTED"),
            ("temperature_policy", "A_temperature_dependence_evaluation", "IN_SCOPE"),
            ("temperature_policy", "MOD_MC_verdict_reason", "PASS"),
            ("temperature_policy", "reason", "No gap."),
        ):
            with self.subTest(section=section, field=field):
                mutated = copy.deepcopy(baseline)
                mutated[SECONDARY][section][field] = replacement
                with self.assertRaises((AssertionError, KeyError)):
                    validate_hart_records(self, mutated)
        for field, replacement in (("internal_length_inconsistency", False),
                                   ("actual_long_length", "400 nm"),
                                   ("corresponding_figure_legend_L_nm", 400)):
            with self.subTest(field=field):
                mutated = copy.deepcopy(baseline)
                mutated[SECONDARY]["temperature_evidence"]["long_device"][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)
        for section, field, replacement in (
            ("owner_tolerance", "relative", 0.25),
            ("owner_tolerance", "origin", "PAPER_CONFIDENCE_INTERVAL"),
            ("geometry_policy", "L_ge_1um_extrapolation_permitted", True),
            ("geometry_policy", "L_bin_boundary", 400),
            ("process_policy", "numeric_pooling_permitted", True),
        ):
            with self.subTest(section=section, field=field):
                mutated = copy.deepcopy(baseline)
                mutated[PRIMARY][section][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)

    def test_paper_confidence_intervals_are_not_project_tolerances(self):
        baseline = hart_records()
        for index in range(12):
            for mode in ("owner allowance", "wrong digit"):
                with self.subTest(interval=index, mode=mode):
                    mutated = copy.deepcopy(baseline)
                    interval = mutated[PRIMARY]["confidence_intervals_95"]["intervals"][index]
                    interval["half_width"] = (interval["centre"] * 0.2 if mode == "owner allowance"
                                              else interval["half_width"] + 0.01)
                    with self.assertRaises(AssertionError):
                        validate_hart_records(self, mutated)
        for field, replacement in (("missing_source_L_nm", [40]),
                                   ("confidence_percent", 90),
                                   ("intervals", baseline[PRIMARY]["confidence_intervals_95"]["intervals"][:-1])):
            with self.subTest(field=field):
                mutated = copy.deepcopy(baseline)
                mutated[PRIMARY]["confidence_intervals_95"][field] = replacement
                with self.assertRaises(AssertionError):
                    validate_hart_records(self, mutated)

    def test_pdf_suffix_negative_controls_use_declared_paths_only(self):
        # Declared path fixtures only: no fake paper or PDF bytes enter the tree.
        for path in ("sources/nested/paper.pdf", "build/model-fit/paper.PDF"):
            with self.subTest(path=path):
                with self.assertRaises(AssertionError):
                    validate_no_pdfs(self, [Path(path)])
