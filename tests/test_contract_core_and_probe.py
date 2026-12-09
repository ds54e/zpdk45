# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Planted contract and pre-review gate faults using only synthetic fixtures."""

from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks import contract_core as core
from tools import adversarial_probe as probe


DIGEST = "a" * 64
OTHER = "b" * 64
VOCABULARY_SUITE = "de" "v.tests.test_release_vocabulary"


class ContractCoreTests(unittest.TestCase):
    def test_every_evidence_check_precedes_semantics(self):
        events = []
        result = core.run_two_stage(
            [lambda: events.append("evidence-a"), lambda: events.append("evidence-b")],
            [lambda: events.append("semantic")],
        )
        self.assertEqual(events, ["evidence-a", "evidence-b", "semantic"])
        self.assertEqual(result, core.ContractResult(0, "pass", (), {}))

    def test_evidence_preempts_semantics_and_normalizes_expected_exceptions(self):
        def semantic():
            raise core.SemanticError("semantic defect")

        self.assertEqual(core.run_two_stage([], [semantic]).status, 1)
        for error_class in (core.EvidenceError, core.SemanticError, TypeError, ValueError, KeyError, OverflowError):
            with self.subTest(error=error_class):
                def bad_evidence():
                    raise error_class("evidence defect")

                result = core.run_two_stage([lambda: None, bad_evidence], [lambda: self.fail("semantics ran")])
                self.assertEqual(result.status, 2)
                self.assertIn("evidence defect", result.diagnostics[0])

    def test_unprintable_key_error_still_preempts_semantics(self):
        def bad_evidence():
            raise KeyError(10**4400)

        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        result = core.run_two_stage([bad_evidence], [lambda: self.fail("semantics ran")])
        self.assertEqual(result, core.ContractResult(2, "invalid_evidence", ("KeyError",), {}))

    def test_hostile_json_corpus_returns_evidence_error(self):
        for name, raw in probe.JSON_MUTANTS:
            if name.startswith("bool-"):
                self.assertFalse(core.is_strict_int(core.load_json_bounded(raw)["integer"]))
            else:
                with self.subTest(case=name), self.assertRaises(core.EvidenceError):
                    core.load_json_bounded(raw)

    def test_unterminated_escaped_string_time_limit(self):
        self.assertEqual(len(probe.HOSTILE_STRING), 68_008)
        started = time.monotonic()
        with self.assertRaises(core.EvidenceError):
            core.load_json_bounded(probe.HOSTILE_STRING)
        self.assertLess(time.monotonic() - started, 0.05)

    def test_json_scan_bounds_before_deserialization(self):
        fixtures = (
            ("deep nesting", b"[" * 12_000 + b"]" * 12_000),
            ("oversized integer", b"-1" + b"0" * 4400),
            ("unterminated escaped string", probe.HOSTILE_STRING),
        )
        with patch.object(core.ContractDecoder, "decode", side_effect=AssertionError("decoder was called")):
            with self.assertRaisesRegex(AssertionError, "^decoder was called$"):
                core.load_json_bounded(b"{}")
            for name, raw in fixtures:
                with self.subTest(case=name), self.assertRaises(core.EvidenceError):
                    core.load_json_bounded(raw)

    def test_json_accepts_exact_limits_and_ignores_tokens_in_strings(self):
        raw = b'["[\\\"{}",' + b"1" * core.MAX_INT_DIGITS + b",-1.000000001,1e10000]"
        document = core.load_json_bounded(bytearray(raw), max_bytes=len(raw), max_depth=1)
        self.assertEqual(document, ['["{}', int("1" * core.MAX_INT_DIGITS), Decimal("-1.000000001"),
                                    Decimal("1e10000")])
        for limits in ({"max_bytes": len(raw) - 1}, {"max_depth": 0}, {"max_depth": True}):
            with self.subTest(limits=limits), self.assertRaises(core.EvidenceError):
                core.load_json_bounded(raw, **limits)
        nested = b"[" * 64 + b"0" + b"]" * 64
        self.assertIsInstance(core.load_json_bounded(nested), list)

    def test_json_overflowing_exponent_is_invalid_with_the_decimal_trap_disabled(self):
        with localcontext() as context:
            context.traps[InvalidOperation] = False
            with self.assertRaises(core.EvidenceError):
                core.load_json_bounded(b"1e1000000000000000000")
            result = core.run_two_stage([lambda: core.load_json_bounded(b"1e1000000000000000000")],
                                        [lambda: self.fail("semantics ran")])
            self.assertEqual(result.status, 2)
            self.assertEqual(core.load_json_bounded(b"[1e4400, 0e4400]"),
                             [Decimal("1e4400"), Decimal("0e4400")])

    def test_exact_numbers_and_invalid_spellings(self):
        class IntLike(int):
            pass

        self.assertTrue(core.is_strict_int(0))
        for invalid in (True, False, IntLike(1), 0.5, float("inf"), float("nan"), Decimal("sNaN"),
                        "\u00a01", "1\u2003", "1_000", " 1", "00", "1.", "\u0661", Fraction(1, 3)):
            self.assertFalse(core.is_strict_int(invalid))
            with self.subTest(value=repr(invalid)), self.assertRaises(core.EvidenceError):
                core.exact_decimal(invalid)
        with localcontext() as context:
            context.prec = 1
            self.assertEqual(core.exact_decimal(Fraction(-123, 40)), Decimal("-3.075"))
            self.assertEqual(core.exact_decimal("1.234e-6"), Decimal("0.000001234"))
            self.assertEqual(core.exact_decimal(25), Decimal(25))

    def test_exact_bounds(self):
        self.assertTrue(core.in_inclusive_bounds(Fraction(1, 3), "0.333333333", "0.333333334"))
        self.assertFalse(core.in_inclusive_bounds(Fraction(1, 3), "0", "0.333333333"))
        self.assertTrue(core.in_inclusive_bounds(Fraction(7, 8), "0.125", "0.875"))
        self.assertTrue(core.in_inclusive_bounds(Decimal("0.125"), Fraction(1, 8), "0.875"))
        self.assertFalse(core.in_inclusive_bounds("0.124999999", "0.125", "0.875"))
        self.assertFalse(core.in_inclusive_bounds("0.875000001", "0.125", "0.875"))
        with self.assertRaises(core.EvidenceError):
            core.in_inclusive_bounds(1, 2, 0)

    def test_uninitialized_fraction_is_invalid_in_conversion_and_bounds(self):
        invalid = object.__new__(Fraction)
        with self.assertRaises(core.EvidenceError):
            core.exact_decimal(invalid)
        for args in ((invalid, 0, 1), (0, invalid, 1), (0, 0, invalid)):
            with self.assertRaises(core.EvidenceError):
                core.in_inclusive_bounds(*args)
            result = core.run_two_stage([lambda: core.in_inclusive_bounds(*args)],
                                        [lambda: self.fail("semantics ran")])
            self.assertEqual(result.status, 2)

    def test_shared_namespace_and_ground(self):
        registry = core.NamespaceRegistry()
        self.assertEqual(registry.register("rail", " VDDA\t"), "VDDA")
        self.assertEqual(registry.register("rail", "VDDA"), "VDDA")
        self.assertEqual(registry.register("pin", "vdda"), "vdda")
        self.assertEqual(registry.register("pin", core.SPICE_GROUND, role="ground"), "0")
        for domain, token in (("rail", "vdda"), ("pin", "0"), ("pin", "x\u00a0y"), ("pin", " \t")):
            with self.subTest(domain=domain, token=token), self.assertRaises(core.EvidenceError):
                registry.register(domain, token)

    def test_cdl_exact_match_and_pair_preemption(self):
        def fail_physical():
            raise core.SemanticError("physical")

        for definitions, calls in ((["IO_DOWN"], ["io_down"]), (["IO_DOWN"], ["MISSING"]),
                                   (["IO_DOWN", "io_down"], []), (["IO_DOWN"], [" IO_DOWN "])):
            evidence = [lambda: core.validate_cdl_calls(definitions, calls)]
            self.assertEqual(core.run_two_stage(evidence, []).status, 2)
            self.assertEqual(core.run_two_stage(evidence, [fail_physical]).status, 2)
        core.validate_cdl_calls(["IO_DOWN"], ["IO_DOWN", "IO_DOWN"])

    def test_content_identity_recovers_after_a_rejected_claim(self):
        index = core.ContentIdentityIndex()
        index.register("gds", "a.gds", DIGEST)
        index.register("gds", "b.gds", DIGEST)
        with self.assertRaises(core.EvidenceError):
            index.register("sym", "a.sym", DIGEST)
        index.register("sym", "a.sym", OTHER)
        with self.assertRaises(core.EvidenceError):
            index.register("gds", "./a.gds", OTHER)
        for invalid in (DIGEST.upper(), DIGEST + "\n", DIGEST[:-1], None):
            self.assertFalse(core.is_sha256(invalid))
            with self.assertRaises(core.EvidenceError):
                index.register("lib", "a.lib", invalid)

    def test_release_evidence_rejects_bad_paths_and_collisions_in_both_orders(self):
        for invalid in ("/a", "a/../b", "a//b", "a/", "a\0b", "", ".", "a\\b"):
            with self.subTest(path=invalid), self.assertRaises(core.EvidenceError):
                core.ReleaseOwnershipGuard({}, {invalid: DIGEST})
        for pairs in ((("libs/a", DIGEST), ("libs/a/b", OTHER)),
                      (("libs/a/b", OTHER), ("libs/a", DIGEST)),
                      (("libs/a", DIGEST), ("./libs/a", DIGEST))):
            with self.subTest(pairs=pairs), self.assertRaises(core.EvidenceError):
                core.ReleaseOwnershipGuard({}, dict(pairs))

    def test_release_ownership_includes_planned_and_directory_digests(self):
        current = {"libs/a": DIGEST, "explicit.lib": OTHER}
        settings = dict(planned_paths=("explicit.lib",), owned_dirs=("libs",))
        for path, digest in (("other/renamed.lib", DIGEST), ("other/planned.lib", OTHER), ("libs/fresh", OTHER)):
            with self.subTest(path=path):
                earlier = {path: digest}
                with self.assertRaises(core.SemanticError):
                    core.ReleaseOwnershipGuard(current, earlier, **settings).check()
                with self.assertRaises(core.SemanticError):
                    core.ReleaseOwnershipGuard(
                        current, earlier, legacy_allowlist=[(path, "c" * 64)], **settings,
                    ).check()
                core.ReleaseOwnershipGuard(current, earlier, legacy_allowlist=[(path, digest)], **settings).check()
        core.ReleaseOwnershipGuard(current, {"libs-similar/a": "c" * 64}, **settings).check()

    def test_scalar_ownership_paths_do_not_silently_disable_ownership(self):
        current = {"libs/a": DIGEST, "top": OTHER}
        for option, path, digest in (("owned_dirs", "libs", DIGEST), ("planned_paths", "top", OTHER)):
            earlier = {"other/renamed.lib": digest}
            with self.subTest(option=option):
                with self.assertRaises(core.SemanticError):
                    core.ReleaseOwnershipGuard(current, earlier, **{option: (path,)}).check()
                with self.assertRaises(core.EvidenceError):
                    core.ReleaseOwnershipGuard(current, earlier, **{option: path})

    def test_independent_report_and_anchor_pins(self):
        anchors = {"kit_sha256": DIGEST, "tool_lock_sha256": OTHER, "input_sha256": OTHER}
        report = json.dumps({**anchors, "result": 7}).encode()
        donor = json.dumps({**anchors, "result": 8}).encode()
        pin = sha256(report).hexdigest()
        self.assertEqual(core.verify_pinned_report(report, pin, anchors)["result"], 7)
        with self.assertRaises(core.EvidenceError):
            core.verify_pinned_report(donor, pin, anchors)
        with self.assertRaises(core.EvidenceError):
            core.verify_pinned_report(report, pin, {**anchors, "input_sha256": DIGEST})
        with self.assertRaises(core.EvidenceError):
            core.verify_pinned_report(report, pin, {**anchors, "required_extra_pin": DIGEST})

    def test_pinned_native_exit_and_fresh_output(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            sta = root / "bin/sta"
            sta.touch(mode=0o700)
            report = root / "output"
            report.write_text("previous")
            run = dict(log="tool.log", timeout=5, cwd=root, fresh_outputs=["output"])
            with patch.dict(os.environ, {"TOOLS_PREFIX": str(root)}):
                for script in ('printf broken > output\nexit 7', 'exit 0', 'ln -s tool.log output'):
                    sta.write_text("#!/bin/sh\n" + script + "\n")
                    result = core.run_two_stage([lambda: core.run_pinned_eda("sta", [], **run)], [])
                    self.assertEqual(result.status, 2, result)
                    self.assertEqual(report.read_text(), "previous")
                sta.write_text("#!/bin/sh\nprintf '%s' \"$1\" > output\n")
                argument = "arg; exit 7"
                self.assertEqual(core.run_pinned_eda("sta", [argument], **run).returncode, 0)
                self.assertEqual(report.read_text(), argument)
                with self.assertRaises(core.EvidenceError):
                    core.run_pinned_eda("/bin/sh", [], **run)


TARGET_HEADER = """
from pathlib import Path
from checks import contract_core as core
from tools.adversarial_probe import ProbeSpec, core_probe_spec
"""

BAD_ORDER = """
def probe_spec():
    spec = core_probe_spec()
    evidence = spec.status2_mutants["rail-case-collision"]
    semantic = spec.status1_mutants["physical-fault"]

    def verify(fixture):
        if fixture["physical_fault"]:
            return 1
        return spec.verify_fn(fixture)

    return ProbeSpec(spec.nominal_fn, {"colliding-rail": evidence}, {"bad-timing": semantic}, verify)
"""

HOLES = """
def format_hole():
    spec = core_probe_spec()
    mutate = spec.status2_mutants["cross-format-alias"]

    def verify(fixture):
        fixture["views"] = tuple(view for view in fixture["views"] if view[0] != "sym")
        return spec.verify_fn(fixture)

    return ProbeSpec(spec.nominal_fn, {"aliased-views": mutate},
                     {"bad-timing": spec.status1_mutants["physical-fault"]}, verify)

def release_hole():
    spec = core_probe_spec()
    mutate = spec.status1_mutants["relocated-owned-copy"]

    def verify(fixture):
        planned = {"libs/a"}
        fixture["earlier"] = {path: digest for path, digest in fixture["earlier"].items() if path in planned}
        return spec.verify_fn(fixture)

    return ProbeSpec(spec.nominal_fn, {"stale-report": spec.status2_mutants["donor-report-swap"]},
                     {"relocated-copy": mutate}, verify)

def legacy_control():
    spec = core_probe_spec()
    mutate = spec.status1_mutants["relocated-owned-copy"]

    def nominal():
        fixture = spec.nominal_fn()
        mutate(fixture)
        fixture["allowlist"] = tuple(fixture["earlier"].items())
        return fixture

    return ProbeSpec(nominal, {}, {}, spec.verify_fn)
"""


class ProbeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "build/probe.json"

    def cli(self, *arguments, expected=0):
        command = [sys.executable, "-I", "-S", "-B", str(ROOT / "tools/adversarial_probe.py"),
                   "--root", str(self.root), "--out", str(self.out), "--jobs", "2", *arguments]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr +
                         (self.out.read_text() if self.out.is_file() else ""))
        report = json.loads(self.out.read_text())
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["mutations_run"], report["killed"] + report["survived"])
        return report

    def write_target(self, source, name="synthetic.py"):
        path = self.root / name
        path.write_text(textwrap.dedent(TARGET_HEADER) + textwrap.dedent(source))
        return path

    def test_self_probe_order_is_independent_of_jobs(self):
        serial = self.cli("--jobs", "1")
        parallel = self.cli("--jobs", "4")
        for report in (serial, parallel):
            report.pop("wall_seconds")
        self.assertEqual(serial, parallel)
        self.assertGreater(serial["killed"], 0)
        self.assertEqual(serial["survived"], 0)
        self.assertEqual(serial["holdout_guard"]["status"], "clean")
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])

    def test_buggy_order_reports_the_exact_surviving_pair(self):
        self.write_target(BAD_ORDER)
        report = self.cli("--targets", "synthetic", expected=1)
        self.assertEqual(report["reproducers"], [
            dict(target="synthetic", name="colliding-rail + bad-timing", actual=1,
                 expected=2, mutants=["colliding-rail", "bad-timing"]),
        ])
        self.assertEqual(report["survived"], 1)
        self.assertEqual(self.cli("--targets", "synthetic", "--max-pairs", "0")["survived"], 0)

    def test_missing_format_index_survives_alone_and_paired(self):
        path = self.write_target(HOLES)
        report = self.cli("--targets", str(path) + ":format_hole", expected=1)
        self.assertEqual([(item["mutants"], item["actual"]) for item in report["reproducers"]],
                         [(["aliased-views"], 0), (["aliased-views", "bad-timing"], 1)])

    def test_planned_only_release_verifier_misses_relocated_copy(self):
        self.write_target(HOLES)
        report = self.cli("--targets", "synthetic:release_hole", "synthetic:legacy_control", expected=1)
        self.assertEqual([(item["target"], item["mutants"]) for item in report["reproducers"]],
                         [("synthetic:release_hole", ["relocated-copy"])])

    def test_pair_exception_is_a_survivor_and_single_case_crash_is_status_two(self):
        self.write_target("""
            def probe_spec():
                spec = core_probe_spec()
                def verify(fixture):
                    if fixture["physical_fault"] and fixture["call"] == "io_down":
                        raise RuntimeError("paired problem")
                    return spec.verify_fn(fixture)
                return ProbeSpec(spec.nominal_fn, {"cdl": spec.status2_mutants["cdl-case-mismatch"]},
                                 {"other": spec.status1_mutants["physical-fault"]}, verify)
            def crash():
                def verify(fixture):
                    raise RuntimeError("unexpected error")
                return ProbeSpec(dict, {}, {}, verify)
        """)
        pair = self.cli("--targets", "synthetic", expected=1)["reproducers"]
        self.assertEqual([(item["mutants"], item["error"]) for item in pair], [(["cdl", "other"], "RuntimeError")])
        crash = self.cli("--targets", "synthetic:crash", expected=2)["reproducers"]
        self.assertEqual([(item["name"], item["error"]) for item in crash], [("nominal", "RuntimeError")])

    def test_pair_generator_exit_replaces_previous_success_report(self):
        before = self.cli()
        self.assertEqual(before["reproducers"], [])
        self.write_target("""
            def probe_spec():
                def verify(fixture):
                    if len(fixture) == 2:
                        raise GeneratorExit()
                    if fixture.get("schema"):
                        return 2
                    return 1 if fixture.get("timing") else 0
                return ProbeSpec(dict, {"schema": lambda f: f.update(schema=True)},
                                 {"timing": lambda f: f.update(timing=True)}, verify)
        """)
        after = self.cli("--targets", "synthetic", expected=1)
        self.assertEqual(after["survived"], 1)
        self.assertEqual(after["reproducers"], [
            dict(target="synthetic", name="schema + timing", expected=2, actual=None,
                 mutants=["schema", "timing"], error="GeneratorExit"),
        ])

    def test_target_loader_runs_hostile_corpus(self):
        self.write_target("""
            def load_json_bounded(raw):
                if raw == b'{"a":1,"a":2}':
                    return {"a": 2}
                return core.load_json_bounded(raw)
            def probe_spec():
                return ProbeSpec(dict, {}, {}, lambda fixture: 0)
        """)
        report = self.cli("--targets", "synthetic", expected=1)
        self.assertEqual([(item["target"], item["name"]) for item in report["reproducers"]],
                         [("synthetic:json", "duplicate-key")])

    def test_target_parser_budget_is_enforced(self):
        self.write_target("""
            import time
            def load_json_bounded(raw):
                if isinstance(raw, bytes) and len(raw) == 68008:
                    time.sleep(10)
                return core.load_json_bounded(raw)
            def probe_spec():
                return ProbeSpec(dict, {}, {}, lambda fixture: 0)
        """)
        report = self.cli("--targets", "synthetic", expected=1)
        self.assertEqual([(item["name"], item["error"]) for item in report["reproducers"]],
                         [("unterminated-escaped-string", "elapsed time exceeded case budget")])

    def test_denied_names_preempt_target_import_and_changed_file_reads(self):
        self.write_target("""
            Path("imported-marker").touch()
            def probe_spec():
                return core_probe_spec()
        """)
        attempts = (("--targets", "synthetic", "models.fit.run"),
                    ("--targets", "models/fit/run.py"), ("--targets", "models.targets.fake"),
                    ("--targets", "models.fit.junction_geometry"),
                    ("--fixture", "models/fit/junction_geometry"), ("--fixture", "models.fit.junction_geometry"),
                    ("--fixture", "models.targets.fake"), ("--fixture", "fake-HOLDOUT.json"),
                    ("--changed-files", "models/fit/junction_geometry"),
                    ("--changed-files", "models/targets/no.json"), ("--changed-files", "fake-HOLDOUT.json"),
                    ("--changed-files", "other/unseen/value.json"), ("--changed-files", "private-fit.json"))
        for arguments in attempts:
            with self.subTest(arguments=arguments):
                report = self.cli("--check-hygiene", *arguments, expected=2)
                self.assertEqual(report["holdout_guard"], dict(status="holdout_guard_triggered", triggered=True))
                self.assertEqual(report["mutations_run"], 0)
                self.assertFalse(report["hygiene"]["checked"])
        self.assertFalse((self.root / "imported-marker").exists())
        with patch.object(probe.os, "readlink", side_effect=AssertionError("disk lookup")):
            for path in ("models/fit/no.json", "models//fit/no.json", "models/./fit/no.json",
                         "models//.//./targets/no.json"):
                with self.subTest(path=path):
                    for root in (None, self.root):
                        with self.assertRaises(probe.HoldoutGuardError):
                            probe.assert_no_holdout_access(path, root=root)

    def test_target_and_fixture_symlinks_cannot_cross_the_boundary(self):
        (self.root / "alias.py").symlink_to("models/fit/never-open.py")
        self.assertTrue(self.cli("--targets", "alias", expected=2)["holdout_guard"]["triggered"])
        (self.root / "mask.json").symlink_to("models/targets/never-open.json")
        self.write_target("""
            def probe_spec():
                return core_probe_spec()
            probe_spec.fixture_paths = ("mask.json",)
        """)
        self.assertTrue(self.cli("--targets", "synthetic", expected=2)["holdout_guard"]["triggered"])

    def test_geometry_is_denied_in_mutation_execution(self):
        self.write_target("""
            from importlib import import_module

            def probe_spec():
                def mutate(fixture):
                    import_module("models.fit.junction_geometry")
                return ProbeSpec(dict, {"geometry-import": mutate}, {}, lambda fixture: 0)
        """)
        report = self.cli("--check-hygiene", "--targets", "synthetic", expected=2)
        self.assertTrue(report["holdout_guard"]["triggered"])
        self.assertFalse(report["hygiene"]["checked"])

    def test_hygiene_subprocess_propagates_a_caught_holdout_attempt(self):
        vocabulary = self.root / Path("de" + "v", "tests", "test_release_vocabulary.py")
        vocabulary.parent.mkdir(parents=True)
        vocabulary.write_text(textwrap.dedent("""
            import unittest
            from importlib import import_module

            class VocabularyTest(unittest.TestCase):
                def test_boundary(self):
                    with self.assertRaisesRegex(RuntimeError, "holdout_guard_triggered"):
                        import_module("models.fit.junction_geometry")
        """))
        report = self.cli("--check-hygiene", expected=2)
        self.assertTrue(report["holdout_guard"]["triggered"])
        self.assertTrue(report["hygiene"]["checked"])
        self.assertFalse(report["hygiene"]["passed"])

    def test_hygiene_source_view_excludes_inert_metadata_sentinels(self):
        sentinel = self.root / "models/fit/inert.txt"
        sentinel.parent.mkdir(parents=True)
        sentinel.touch()
        (self.root / "alias.txt").symlink_to(sentinel.relative_to(self.root))
        (self.root / "allowed.txt").touch()
        vocabulary = self.root / Path("de" + "v", "tests", "test_release_vocabulary.py")
        vocabulary.parent.mkdir(parents=True)
        vocabulary.write_text(textwrap.dedent("""
            import os
            from pathlib import Path
            from posix import stat, lstat
            import unittest

            class VocabularyTest(unittest.TestCase):
                def test_metadata(self):
                    root = Path(__file__).parents[2]
                    self.assertEqual(root, Path.cwd())
                    stat(root / "allowed.txt")
                    for path in ("models/fit", "models/fit/inert.txt", "alias.txt"):
                        with self.subTest(path=path):
                            with self.assertRaises(FileNotFoundError):
                                stat(root / path)
                            with self.assertRaises(FileNotFoundError):
                                lstat(root / path)
                    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        with self.assertRaises(FileNotFoundError):
                            stat("models/fit/inert.txt", dir_fd=fd)
                    finally:
                        os.close(fd)
        """))
        hygiene = self.cli("--check-hygiene")["hygiene"]
        self.assertTrue(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": 1, "passed": True})

    def test_target_lifecycle_uses_the_same_filtered_source_view(self):
        for name in ("models/fit/inert.txt", "models/targets/inert.txt", "unseen/inert.txt"):
            sentinel = self.root / name
            sentinel.parent.mkdir(parents=True)
            sentinel.touch()
        (self.root / "alias.txt").symlink_to("models/fit/inert.txt")
        (self.root / "allowed.txt").write_text("allowed")
        self.write_target(f"""
            import os
            from posix import stat, lstat

            source = Path(__file__).parent
            original_roots = (Path({str(ROOT)!r}), Path({str(self.root)!r}))

            def check_view():
                from checks import common
                from env import python_requirement

                assert common.ROOT == Path.cwd().resolve() == source
                assert common.ROOT not in original_roots
                assert Path(core.__file__).parent == source / "checks"
                assert Path(python_requirement.__file__).parent == source / "env"
                stat(source / "allowed.txt")
                for name in ("models/fit", "models/fit/inert.txt", "models/targets/inert.txt",
                             "unseen/inert.txt", "alias.txt"):
                    for lookup in (stat, lstat):
                        try:
                            lookup(source / name)
                        except FileNotFoundError:
                            continue
                        raise AssertionError(name)
                fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    try:
                        stat("models/fit/inert.txt", dir_fd=fd)
                    except FileNotFoundError:
                        pass
                    else:
                        raise AssertionError("inert file visible through directory descriptor")
                finally:
                    os.close(fd)

            check_view()

            def probe_spec():
                check_view()
                def nominal():
                    check_view()
                    return Path("allowed.txt").read_text()
                def verify(fixture):
                    check_view()
                    assert fixture == "allowed"
                    return core.run_two_stage([], [])
                return ProbeSpec(nominal, {{}}, {{}}, verify)
        """)
        report = self.cli("--targets", "synthetic")
        self.assertEqual(report["holdout_guard"], {"status": "clean", "triggered": False})

    def test_target_imports_restore_the_calling_process(self):
        from checks import common

        self.write_target("""
            import tools.adversarial_probe as probe

            def verify(fixture):
                from checks import common

                assert common.ROOT == probe.ROOT == Path.cwd().resolve()
                return core.run_two_stage([], [])

            def probe_spec():
                return ProbeSpec(dict, {}, {}, verify)
        """)
        cwd = Path.cwd()
        search_path = sys.path
        self.assertEqual(probe.main(["--root", str(self.root), "--out", str(self.out), "--targets", "synthetic",
                                     "--jobs", "2"]), 0, self.out.read_text())
        self.assertIs(sys.modules["checks.common"], common)
        self.assertIs(sys.modules["tools.adversarial_probe"], probe)
        self.assertNotIn("synthetic", sys.modules)
        self.assertIs(sys.path, search_path)
        self.assertEqual(Path.cwd(), cwd)

    def test_factory_can_read_an_ignored_fixture_declared_on_the_factory(self):
        (self.root / ".gitignore").write_text("build/\n")
        self.out.parent.mkdir()
        (self.out.parent / "factory.txt").write_text("factory data")
        self.write_target("""
            fixture = Path("build/factory.txt")

            def probe_spec():
                from checks.common import ROOT

                text = (ROOT / fixture).read_text()
                return ProbeSpec(lambda: text, {}, {}, lambda value: int(value != "factory data"))

            probe_spec.fixture_paths = (fixture,)
        """)
        self.cli("--targets", "synthetic")

    def test_nominal_callback_can_read_an_ignored_fixture_declared_on_the_spec(self):
        (self.root / ".gitignore").write_text("build/\n")
        self.out.parent.mkdir()
        (self.out.parent / "nominal.txt").write_text("nominal data")
        self.write_target("""
            from checks.common import ROOT

            def probe_spec():
                fixture = ROOT / "build/nominal.txt"
                assert not fixture.exists()
                return ProbeSpec(fixture.read_text, {}, {}, lambda value: int(value != "nominal data"),
                                 fixture_paths=(fixture,))
        """)
        self.cli("--targets", "synthetic")

    def test_factory_fixture_preserves_a_directory_traversed_before_parent(self):
        (self.root / ".gitignore").write_text("build/\n")
        stage = self.out.parent / "stage"
        stage.mkdir(parents=True)
        (stage / "undeclared.txt").write_text("ignored data")
        (self.out.parent / "ordinary.txt").write_text("ordinary data")
        self.write_target("""
            fixture = Path("build/stage/../ordinary.txt")

            def probe_spec():
                assert not Path("build/stage/undeclared.txt").exists()
                text = fixture.read_text()
                return ProbeSpec(lambda: text, {}, {}, lambda value: int(value != "ordinary data"))

            probe_spec.fixture_paths = (fixture,)
        """)
        self.cli("--targets", "synthetic")

    def test_spec_fixture_preserves_a_directory_traversed_before_parent(self):
        (self.root / ".gitignore").write_text("build/\n")
        stage = self.out.parent / "stage"
        stage.mkdir(parents=True)
        (stage / "undeclared.txt").write_text("ignored data")
        (self.out.parent / "ordinary.txt").write_text("ordinary data")
        self.write_target("""
            from checks.common import ROOT

            def probe_spec():
                fixture = ROOT / "build/stage/../ordinary.txt"
                assert not fixture.exists()

                def nominal():
                    assert not (ROOT / "build/stage/undeclared.txt").exists()
                    return fixture.read_text()

                return ProbeSpec(nominal, {}, {}, lambda value: int(value != "ordinary data"),
                                 fixture_paths=(fixture,))
        """)
        self.cli("--targets", "synthetic")

    def test_cli_fixture_preserves_a_directory_traversed_before_parent(self):
        (self.root / ".gitignore").write_text("build/\n")
        stage = self.out.parent / "stage"
        stage.mkdir(parents=True)
        (stage / "undeclared.txt").write_text("ignored data")
        (self.out.parent / "ordinary.txt").write_text("ordinary data")
        self.write_target("""
            def probe_spec():
                assert not Path("build/stage/undeclared.txt").exists()
                text = Path("build/stage/../ordinary.txt").read_text()
                return ProbeSpec(lambda: text, {}, {}, lambda value: int(value != "ordinary data"))
        """)
        self.cli("--targets", "synthetic", "--fixture", "build/stage/../ordinary.txt")

    def test_fixture_declarations_reject_denied_symlink_and_escaping_paths(self):
        (self.root / ".gitignore").write_text("build/\n")
        (self.out.parent / "stage").mkdir(parents=True)
        (self.out.parent / "ordinary.txt").write_text("ordinary data")
        (self.out.parent / "denied.txt").symlink_to("../models/fit/never-open.txt")
        (self.out.parent / "hop.txt").symlink_to("denied.txt")
        (self.out.parent / "noncanon_denied.txt").symlink_to("../models/stage/../fit/never-open.txt")
        (self.out.parent / "outside.txt").symlink_to("../../outside.txt")
        (self.out.parent / "alias").symlink_to("stage", target_is_directory=True)
        models = self.root / "models"
        (models / "stage").mkdir(parents=True)
        (models / "alias").symlink_to("stage", target_is_directory=True)
        attempts = {"build/denied.txt": True, "build/outside.txt": False,
                    "build/hop.txt": True, "build/noncanon_denied.txt": True,
                    "models/fit/../../build/ordinary.txt": True,
                    "models/stage/../fit/../../build/ordinary.txt": True,
                    "models/alias/../fit/never-open.txt": True,
                    f"../{self.root.name}/models/stage/../fit/never-open.txt": True,
                    "build/alias/../ordinary.txt": False,
                    f"../{self.root.name}/build/ordinary.txt": False}
        for name, denied in attempts.items():
            self.write_target(f"""
                fixture = Path({name!r})

                def factory():
                    raise AssertionError("fixture was accepted")
                factory.fixture_paths = (fixture,)

                def spec():
                    return ProbeSpec(factory, {{}}, {{}}, lambda value: 0, fixture_paths=(fixture,))
            """)
            for declaration in ("factory", "spec", "cli"):
                with self.subTest(declaration=declaration, name=name):
                    arguments = ["--targets", f"synthetic:{declaration}"]
                    if declaration == "cli":
                        arguments = ["--targets", "synthetic:core_probe_spec", "--fixture", name]
                    report = self.cli(*arguments, expected=2)
                    self.assertEqual(report["mutations_run"], 0)
                    if denied:
                        self.assertEqual(report["holdout_guard"], {"status": "holdout_guard_triggered",
                                                                   "triggered": True})
                    else:
                        self.assertEqual(report["holdout_guard"], {"status": "clean", "triggered": False})
                        self.assertEqual(report["error"], "ValueError")

    def test_alternate_checkout_runs_vocabulary_except_generated_symbols(self):
        vocabulary = self.root / Path("de" + "v", "tests", "test_release_vocabulary.py")
        vocabulary.parent.mkdir(parents=True)
        vocabulary.write_text(textwrap.dedent("""
            from pathlib import Path
            import unittest

            class ReleaseVocabularyTests(unittest.TestCase):
                def test_checkout_root(self):
                    self.assertEqual(Path.cwd(), Path(__file__).parents[2])

                def test_generated_symbols_use_plain_labels(self):
                    from models.fit import junction_geometry

            class OtherVocabularyTests(unittest.TestCase):
                def test_other_class(self):
                    pass
        """))
        hygiene = self.cli("--check-hygiene")["hygiene"]
        self.assertTrue(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": 2, "passed": True})
        skipped, = hygiene["skipped"]
        self.assertEqual(skipped["test"],
                         VOCABULARY_SUITE + ".ReleaseVocabularyTests.test_generated_symbols_use_plain_labels")
        self.assertIn("excluded fit-tree geometry helper", skipped["reason"])
        self.assertIn("make check-fast", skipped["reason"])

    def test_exported_root_reports_skipped_vocabulary_suite(self):
        self.assertFalse((self.root / probe._VOCABULARY_SUITE.split(".", 1)[0]).exists())
        hygiene = self.cli("--check-hygiene")["hygiene"]
        self.assertTrue(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"status": "skipped_exported"})
        self.assertEqual(hygiene["skipped"], [])

    def test_incomplete_checkout_fails_hygiene(self):
        vocabulary = Path("de" + "v", "tests", "test_release_vocabulary.py")
        (self.root / vocabulary.parent).mkdir(parents=True)
        hygiene = self.cli("--check-hygiene", expected=1)["hygiene"]
        self.assertFalse(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": 0, "passed": False})
        self.assertIn(f"{vocabulary}: missing required vocabulary suite", hygiene["findings"])
        (self.root / vocabulary.parent).rmdir()
        dev = self.root / vocabulary.parents[1]
        dev.rmdir()
        dev.symlink_to("models/fit", target_is_directory=True)
        self.assertEqual(self.cli("--check-hygiene", expected=1)["hygiene"], hygiene)

    def test_required_vocabulary_skip_and_unexpected_success_fail_hygiene(self):
        vocabulary = self.root / Path("de" + "v", "tests", "test_release_vocabulary.py")
        vocabulary.parent.mkdir(parents=True)
        vocabulary.write_text(textwrap.dedent("""
            import unittest

            class ReleaseVocabularyTests(unittest.TestCase):
                def test_generated_symbols_use_plain_labels(self):
                    self.fail("the approved exclusion ran")

                def test_required(self):
                    self.skipTest("planted skip")
        """))
        hygiene = self.cli("--check-hygiene", expected=1)["hygiene"]
        self.assertFalse(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": 1, "passed": False})
        skipped, = hygiene["skipped"]
        self.assertEqual(skipped["test"], probe._VOCABULARY_EXCLUDED)
        self.assertEqual(hygiene["findings"], [
            f"{VOCABULARY_SUITE}.ReleaseVocabularyTests.test_required: "
            "required hygiene test skipped (planted skip)",
        ])
        vocabulary.write_text(textwrap.dedent("""
            import unittest

            class ReleaseVocabularyTests(unittest.TestCase):
                @unittest.expectedFailure
                def test_required(self):
                    self.assertTrue(True)

                @unittest.expectedFailure
                def test_also_required(self):
                    self.assertTrue(True)
        """))
        hygiene = self.cli("--check-hygiene", expected=1)["hygiene"]
        self.assertFalse(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": 2, "passed": False})
        self.assertEqual(hygiene["findings"], [
            f"{VOCABULARY_SUITE}.ReleaseVocabularyTests.{name}: expected failure unexpectedly passed"
            for name in ("test_also_required", "test_required")
        ])

    def test_target_process_launches_are_refused_before_child_execution(self):
        self.write_target("""
            import os
            import subprocess
            import sys

            argv = [sys.executable, "-c", "from pathlib import Path; Path('child-marker').touch()"]

            def subprocess_at_factory():
                subprocess.run(argv, check=True)
                return core_probe_spec()

            def shell_at_import():
                os.system("touch child-marker")

            def spawn_at_verification():
                def verify(fixture):
                    try:
                        os.posix_spawn(argv[0], argv, os.environ)
                    except RuntimeError:
                        return 0
                    raise AssertionError("process launched")
                return ProbeSpec(dict, {}, {}, verify)
        """)
        for factory in ("subprocess_at_factory", "spawn_at_verification"):
            with self.subTest(factory=factory):
                report = self.cli("--targets", "synthetic:" + factory, expected=2)
                self.assertTrue(report["holdout_guard"]["triggered"])
        with (self.root / "synthetic.py").open("a") as target:
            target.write("\nshell_at_import()\n")
        self.assertTrue(self.cli("--targets", "synthetic", expected=2)["holdout_guard"]["triggered"])
        self.assertFalse((self.root / "child-marker").exists())

    def test_dynamic_fixture_access_is_refused_even_if_target_catches_it(self):
        self.write_target("""
            def probe_spec():
                def verify(fixture):
                    try:
                        Path("models", "targets", "never-open.json").read_text()
                    except RuntimeError:
                        return 0
                return ProbeSpec(dict, {}, {}, verify)
        """)
        self.assertTrue(self.cli("--targets", "synthetic", expected=2)["holdout_guard"]["triggered"])

    def test_popen_checks_denied_arguments_relative_to_child_directory(self):
        child_root = self.root / "child"
        child_root.mkdir()
        validate_path = probe.assert_no_holdout_access
        for path in ("models//fit/fake.txt", b"models/./fit/fake.txt", Path("models", "fit", "fake.txt")):
            with self.subTest(path=path), patch.object(probe, "assert_no_holdout_access", wraps=validate_path) as check:
                with probe._holdout_scope() as guard, self.assertRaises(probe.HoldoutGuardError):
                    subprocess.run([sys.executable, path], cwd=child_root, check=True)
                self.assertTrue(guard["triggered"])
                check.assert_any_call(path, root=child_root)

    def test_cli_child_launch_refusal_preempts_paired_semantic_failure(self):
        (self.root / "child").mkdir()
        self.write_target("""
            import subprocess
            import sys

            def probe_spec():
                def verify(fixture):
                    if fixture.get("schema") and fixture.get("timing"):
                        try:
                            subprocess.run([sys.executable, "-V", "models//./fit/inert.txt"],
                                           cwd=Path.cwd() / "child", check=True)
                        except RuntimeError as error:
                            assert str(error) == "holdout_guard_triggered"
                        return 1
                    if fixture.get("schema"):
                        return 2
                    return 1 if fixture.get("timing") else 0
                return ProbeSpec(dict, {"schema": lambda f: f.update(schema=True)},
                                 {"timing": lambda f: f.update(timing=True)}, verify)
        """)
        report = self.cli("--targets", "synthetic", expected=2)
        self.assertEqual(report["holdout_guard"], {"status": "holdout_guard_triggered", "triggered": True})
        self.assertEqual(report["reproducers"], [])

    def test_stray_review_spdx_and_clean_restoration(self):
        (self.root / ".gitignore").write_text("review/\n")
        review = self.root / "review"
        review.mkdir()
        note = review / "astra-r1.md"
        note.write_text("# Review\n\nParagraph\n" + "SPDX-" + "License-Identifier: Apache-2.0\n")
        report = self.cli("--check-hygiene", expected=1)
        self.assertTrue(any("review/astra-r1.md:4" in message for message in report["hygiene"]["findings"]))
        note.unlink()
        self.assertTrue(self.cli("--check-hygiene")["hygiene"]["passed"])

    def test_changed_files_style_and_unignored_artifacts(self):
        file = self.root / "notes.md"
        file.write_text("x" * 121 + " \n")
        (self.root / ".gitignore").write_text("build/\n")
        changed_output = self.out.parent / "notes.md"
        changed_output.parent.mkdir()
        changed_output.write_text("no header\n")
        log = self.root / "local.log"
        log.touch()
        report = self.cli("--check-hygiene", "--changed-files", "notes.md", "build/notes.md", expected=1)
        findings = report["hygiene"]["findings"]
        self.assertIn("notes.md:1: exceeds 120 columns", findings)
        self.assertIn("notes.md:1: trailing whitespace", findings)
        self.assertIn("notes.md: missing SPDX header", findings)
        self.assertIn("build/notes.md: missing SPDX header", findings)
        self.assertIn("local.log: unignored local artifact", findings)

    def test_ignored_local_files_are_pruned(self):
        (self.root / ".gitignore").write_text("reviews/\n*.log\n")
        (self.root / "reviews").mkdir()
        (self.root / "reviews/astra-r1.md").write_text("# Local review\n")
        (self.root / "local.log").touch()
        self.assertTrue(self.cli("--check-hygiene")["hygiene"]["passed"])

    def test_invalid_cli_limits_report_status_two(self):
        report = self.cli("--jobs", "0", expected=2)
        self.assertEqual(report["error"], "ValueError")
        self.assertEqual(report["mutations_run"], 0)

    def test_invalid_cli_syntax_writes_a_fresh_error_report(self):
        fresh = self.cli("--jobs", "two", expected=2)
        self.assertEqual(fresh["error"], "ArgumentError")
        self.assertEqual(fresh["mutations_run"], 0)
        self.assertGreater(self.cli()["mutations_run"], 0)
        replaced = self.cli("--unknown", f"--out={self.out}", expected=2)
        self.assertEqual(replaced["error"], "ArgumentError")
        self.assertEqual(replaced["mutations_run"], 0)
