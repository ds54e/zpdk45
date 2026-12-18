# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Planted contract and pre-review gate faults using only synthetic fixtures."""

from contextlib import chdir, contextmanager, suppress
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from hashlib import sha256
import _imp, _io, _pyio
import builtins
import importlib, importlib.machinery, importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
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

DIGEST, OTHER = "a" * 64, "b" * 64
VOCABULARY_SUITE = "de" "v.tests.test_release_vocabulary"
VOCABULARY_PATH = Path("de" + "v", "tests", "test_release_vocabulary.py")


class ContractCoreTests(unittest.TestCase):

    def test_every_evidence_check_precedes_semantics(self):
        events = []
        result = core.run_two_stage([lambda: events.append("evidence-a"), lambda: events.append("evidence-b")],
            [lambda: events.append("semantic")])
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
        self.assertRaises(core.EvidenceError, core.load_json_bounded, probe.HOSTILE_STRING)
        self.assertLess(time.monotonic() - started, 0.05)

    def test_json_scan_bounds_before_deserialization(self):
        fixtures = (("deep nesting", b"[" * 12_000 + b"]" * 12_000), ("oversized integer", b"-1" + b"0" * 4400),
            ("unterminated escaped string", probe.HOSTILE_STRING))
        with patch.object(core.ContractDecoder, "decode", side_effect=AssertionError("decoder was called")):
            self.assertRaisesRegex(AssertionError, "^decoder was called$", core.load_json_bounded, b"{}")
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
            self.assertRaises(core.EvidenceError, core.load_json_bounded, b"1e1000000000000000000")
            result = core.run_two_stage([lambda: core.load_json_bounded(b"1e1000000000000000000")],
                                        [lambda: self.fail("semantics ran")])
            self.assertEqual(result.status, 2)
            self.assertEqual(core.load_json_bounded(b"[1e4400, 0e4400]"), [Decimal("1e4400"), Decimal("0e4400")])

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
        self.assertRaises(core.EvidenceError, core.in_inclusive_bounds, 1, 2, 0)

    def test_uninitialized_fraction_is_invalid_in_conversion_and_bounds(self):
        invalid = object.__new__(Fraction)
        self.assertRaises(core.EvidenceError, core.exact_decimal, invalid)
        for args in ((invalid, 0, 1), (0, invalid, 1), (0, 0, invalid)):
            self.assertRaises(core.EvidenceError, core.in_inclusive_bounds, *args)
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
        self.assertRaises(core.EvidenceError, index.register, "sym", "a.sym", DIGEST)
        index.register("sym", "a.sym", OTHER)
        self.assertRaises(core.EvidenceError, index.register, "gds", "./a.gds", OTHER)
        for invalid in (DIGEST.upper(), DIGEST + "\n", DIGEST[:-1], None):
            self.assertFalse(core.is_sha256(invalid))
            self.assertRaises(core.EvidenceError, index.register, "lib", "a.lib", invalid)

    def test_release_evidence_rejects_bad_paths_and_collisions_in_both_orders(self):
        for invalid in ("/a", "a/../b", "a//b", "a/", "a\0b", "", ".", "a\\b"):
            with self.subTest(path=invalid), self.assertRaises(core.EvidenceError):
                core.ReleaseOwnershipGuard({}, {invalid: DIGEST})
        for pairs in ((("libs/a", DIGEST), ("libs/a/b", OTHER)), (("libs/a/b", OTHER), ("libs/a", DIGEST)),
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
                    core.ReleaseOwnershipGuard(current, earlier, legacy_allowlist=[(path, "c" * 64)],
                        **settings).check()
                core.ReleaseOwnershipGuard(current, earlier, legacy_allowlist=[(path, digest)], **settings).check()
        core.ReleaseOwnershipGuard(current, {"libs-similar/a": "c" * 64}, **settings).check()

    def test_scalar_ownership_paths_do_not_silently_disable_ownership(self):
        current = {"libs/a": DIGEST, "top": OTHER}
        for option, path, digest in (("owned_dirs", "libs", DIGEST), ("planned_paths", "top", OTHER)):
            earlier = {"other/renamed.lib": digest}
            with self.subTest(option=option):
                with self.assertRaises(core.SemanticError):
                    core.ReleaseOwnershipGuard(current, earlier, **{option: (path,)}).check()
                self.assertRaises(core.EvidenceError, core.ReleaseOwnershipGuard, current, earlier, **{option: path})

    def test_independent_report_and_anchor_pins(self):
        anchors = {"kit_sha256": DIGEST, "tool_lock_sha256": OTHER, "input_sha256": OTHER}
        report, donor = json.dumps({**anchors, "result": 7}).encode(), json.dumps({**anchors, "result": 8}).encode()
        pin = sha256(report).hexdigest()
        self.assertEqual(core.verify_pinned_report(report, pin, anchors)["result"], 7)
        self.assertRaises(core.EvidenceError, core.verify_pinned_report, donor, pin, anchors)
        for edit in ({"input_sha256": DIGEST}, {"required_extra_pin": DIGEST}):
            with self.assertRaises(core.EvidenceError):
                core.verify_pinned_report(report, pin, {**anchors, **edit})

    def test_pinned_native_exit_and_fresh_output(self):
        root = Path(self.enterContext(TemporaryDirectory()))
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
            self.assertRaises(core.EvidenceError, core.run_pinned_eda, "/bin/sh", [], **run)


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
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.root / "build/probe.json"
    def write_vocabulary(self, source=None):
        """Create the checkout's vocabulary suite directory and, when given, the suite itself."""
        vocabulary = self.root / VOCABULARY_PATH
        vocabulary.parent.mkdir(parents=True)
        if source is not None:
            vocabulary.write_text(textwrap.dedent(source))
        return vocabulary
    def vocabulary_source(self, tests, *, extra=''):
        return ('import unittest\n\nclass ReleaseVocabularyTests(unittest.TestCase):\n'
                + textwrap.indent(textwrap.dedent(tests), '    ') + textwrap.dedent(extra))
    def assert_vocabulary_failure(self, tests):
        hygiene = self.cli("--check-hygiene", expected=1)["hygiene"]
        self.assertFalse(hygiene["passed"])
        self.assertEqual(hygiene["suites"][VOCABULARY_SUITE], {"tests": tests, "passed": False})
        return hygiene
    def write_ignored(self, name=None, text=None):
        """Ignore build/ and place one file below it."""
        (self.root / ".gitignore").write_text("build/\n")
        self.out.parent.mkdir()
        if name is not None:
            (self.out.parent / name).write_text(text)
    def write_staged_inputs(self):
        """Ignored build inputs: an ordinary file beside a directory holding an undeclared one."""
        self.write_ignored("ordinary.txt", "ordinary data")
        (self.out.parent / "stage").mkdir()
        (self.out.parent / "stage/undeclared.txt").write_text("ignored data")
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
    def probe_synthetic(self, *args, expected=0):
        return self.cli("--targets", "synthetic", *args, expected=expected)
    def write_target(self, source, name="synthetic.py"):
        path = self.root / name
        path.write_text(textwrap.dedent(TARGET_HEADER) + textwrap.dedent(source))
        return path
    def write_core_target(self, *, preamble='', declarations=''):
        self.write_target(textwrap.dedent(preamble) +
                          "\ndef probe_spec():\n    return core_probe_spec()\n" + textwrap.dedent(declarations))
    def assert_probe_guard_refusal(self):
        self.assertTrue(self.probe_synthetic(expected=2)["holdout_guard"]["triggered"])
    def test_clean_target_can_log_and_import_tarfile(self):
        for prelude in ("", "import tarfile", 'import logging\nlogging.getLogger("probe").warning("hello")'):
            with self.subTest(prelude=prelude):
                self.write_target(prelude + "\ndef probe_spec(): return ProbeSpec(lambda: 0, {}, {}, lambda f: 0)")
                self.assertEqual(self.probe_synthetic()["holdout_guard"], {"status": "clean", "triggered": False})
    def test_self_probe_order_is_independent_of_jobs(self):
        serial, parallel = self.cli("--jobs", "1"), self.cli("--jobs", "4")
        for report in (serial, parallel):
            report.pop("wall_seconds")
        self.assertEqual(serial, parallel)
        self.assertGreater(serial["killed"], 0)
        self.assertEqual(serial["survived"], 0)
        self.assertEqual(serial["holdout_guard"]["status"], "clean")
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])
    def test_buggy_order_reports_the_exact_surviving_pair(self):
        self.write_target(BAD_ORDER)
        report = self.probe_synthetic(expected=1)
        self.assertEqual(report["reproducers"], [dict(target="synthetic", name="colliding-rail + bad-timing", actual=1,
            expected=2, mutants=["colliding-rail", "bad-timing"]),])
        self.assertEqual(report["survived"], 1)
        self.assertEqual(self.probe_synthetic("--max-pairs", "0")["survived"], 0)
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
        pair = self.probe_synthetic(expected=1)["reproducers"]
        self.assertEqual([(item["mutants"], item["error"]) for item in pair], [(["cdl", "other"], "RuntimeError")])
        crash = self.cli("--targets", "synthetic:crash", expected=2)["reproducers"]
        self.assertEqual([(item["name"], item["error"]) for item in crash], [("nominal", "RuntimeError")])
    def test_pair_generator_exit_replaces_previous_success_report(self):
        self.assertEqual(self.cli()["reproducers"], [])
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
        after = self.probe_synthetic(expected=1)
        self.assertEqual(after["survived"], 1)
        self.assertEqual(after["reproducers"], [dict(target="synthetic", name="schema + timing", expected=2,
            actual=None, mutants=["schema", "timing"], error="GeneratorExit"),])
    def write_json_probe(self, loader):
        self.write_target(loader + """
            def probe_spec():
                return ProbeSpec(dict, {}, {}, lambda fixture: 0)
        """)
    def test_target_loader_runs_hostile_corpus(self):
        self.write_json_probe("""
            def load_json_bounded(raw):
                if raw == b'{"a":1,"a":2}':
                    return {"a": 2}
                return core.load_json_bounded(raw)
        """)
        report = self.probe_synthetic(expected=1)
        self.assertEqual([(item["target"], item["name"]) for item in report["reproducers"]],
                         [("synthetic:json", "duplicate-key")])
    def test_target_parser_budget_is_enforced(self):
        self.write_json_probe("""
            import time
            def load_json_bounded(raw):
                if isinstance(raw, bytes) and len(raw) == 68008:
                    time.sleep(10)
                return core.load_json_bounded(raw)
        """)
        report = self.probe_synthetic(expected=1)
        self.assertEqual([(item["name"], item["error"]) for item in report["reproducers"]],
                         [("unterminated-escaped-string", "elapsed time exceeded case budget")])
    def test_denied_names_preempt_target_import_and_changed_file_reads(self):
        self.write_core_target(preamble='Path("imported-marker").touch()\n')
        attempts = (("--targets", "synthetic", "models.fit.run"), ("--targets", "models/fit/run.py"),
            ("--targets", "models.targets.fake"), ("--targets", "models.fit.junction_geometry"),
            ("--fixture", "models/fit/junction_geometry"), ("--fixture", "models.fit.junction_geometry"),
            ("--fixture", "models.targets.fake"), ("--fixture", "fake-HOLDOUT.json"),
            ("--changed-files", "models/fit/junction_geometry"), ("--changed-files", "models/targets/no.json"),
            ("--changed-files", "fake-HOLDOUT.json"), ("--changed-files", "other/unseen/value.json"),
            ("--changed-files", "private-fit.json"))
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
                        self.assertRaises(probe.HoldoutGuardError, probe.assert_no_holdout_access, path, root=root)
    def test_target_and_fixture_symlinks_cannot_cross_the_boundary(self):
        (self.root / "alias.py").symlink_to("models/fit/never-open.py")
        self.assertTrue(self.cli("--targets", "alias", expected=2)["holdout_guard"]["triggered"])
        (self.root / "mask.json").symlink_to("models/targets/never-open.json")
        self.write_core_target(declarations='probe_spec.fixture_paths = ("mask.json",)\n')
        self.assert_probe_guard_refusal()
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
        self.write_vocabulary("""
            import unittest
            from importlib import import_module

            class VocabularyTest(unittest.TestCase):
                def test_boundary(self):
                    with self.assertRaisesRegex(RuntimeError, "holdout_guard_triggered"):
                        import_module("models.fit.junction_geometry")
        """)
        report = self.cli("--check-hygiene", expected=2)
        self.assertTrue(report["holdout_guard"]["triggered"])
        self.assertTrue(report["hygiene"]["checked"])
        self.assertFalse(report["hygiene"]["passed"])
    def assert_filtered_metadata(self, view, *extra):
        # Inspect the copy before the guard starts. A denial inside it would
        # not prove that the excluded entries are physically absent.
        os.stat(view / "allowed.txt")
        for name in ("models/fit", "models/fit/inert.txt", "alias.txt", *extra):
            for lookup in (os.stat, os.lstat):
                with self.subTest(name=name, lookup=lookup):
                    self.assertRaises(FileNotFoundError, lookup, view / name)
        fd = os.open(view, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertRaises(FileNotFoundError, os.stat, "models/fit/inert.txt", dir_fd=fd)
        finally:
            os.close(fd)
    def test_hygiene_source_view_excludes_inert_metadata_sentinels(self):
        sentinel = self.root / "models/fit/inert.txt"
        sentinel.parent.mkdir(parents=True)
        sentinel.touch()
        (self.root / "alias.txt").symlink_to(sentinel.relative_to(self.root))
        (self.root / "allowed.txt").touch()
        self.write_vocabulary("""
            import os
            from pathlib import Path
            import unittest

            class VocabularyTest(unittest.TestCase):
                def test_metadata(self):
                    root = Path(__file__).parents[2]
                    self.assertEqual(root, Path.cwd())
                    os.stat(root / "allowed.txt")
                    self.assertNotIn("fit", os.listdir(root / "models"))
                    self.assertRaises(FileNotFoundError, os.lstat, root / "alias.txt")
        """)
        with probe.hygiene_scope(self.root) as (view, _):
            self.assert_filtered_metadata(view)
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
        target = self.write_target(f"""
            import os

            source = Path(__file__).parent
            original_roots = (Path({str(ROOT)!r}), Path({str(self.root)!r}))

            def check_view():
                from checks import common
                from env import python_requirement

                assert common.ROOT == Path.cwd().resolve() == source
                assert common.ROOT not in original_roots
                assert Path(core.__file__).parent == source / "checks"
                assert Path(python_requirement.__file__).parent == source / "env"
                os.stat(source / "allowed.txt")
                assert "unseen" not in os.listdir(source)
                fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    for lookup in (os.stat, os.lstat):
                        try:
                            lookup("alias.txt", dir_fd=fd)
                        except FileNotFoundError:
                            continue
                        raise AssertionError("alias visible through directory descriptor")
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
        with probe._target_scope(self.root, [target], ()) as (view, _):
            self.assert_filtered_metadata(view, "models/targets/inert.txt", "unseen/inert.txt")
        self.assertEqual(self.probe_synthetic()["holdout_guard"], {"status": "clean", "triggered": False})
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
        cwd, search_path = Path.cwd(), sys.path
        self.assertEqual(probe.main(["--root", str(self.root), "--out", str(self.out), "--targets", "synthetic",
                                     "--jobs", "2"]), 0, self.out.read_text())
        self.assertIs(sys.modules["checks.common"], common)
        self.assertIs(sys.modules["tools.adversarial_probe"], probe)
        self.assertNotIn("synthetic", sys.modules)
        self.assertIs(sys.path, search_path)
        self.assertEqual(Path.cwd(), cwd)
    def write_factory_fixture_probe(self, fixture, preflight, read, expected):
        self.write_target(f"""
            fixture = Path({fixture!r})

            def probe_spec():
                {preflight}
                text = {read}
                return ProbeSpec(lambda: text, {{}}, {{}}, lambda value: int(value != {expected!r}))

            probe_spec.fixture_paths = (fixture,)
        """)
        self.probe_synthetic()
    def test_factory_can_read_an_ignored_fixture_declared_on_the_factory(self):
        self.write_ignored("factory.txt", "factory data")
        self.write_factory_fixture_probe("build/factory.txt", "from checks.common import ROOT",
                                         "(ROOT / fixture).read_text()", "factory data")
    def test_nominal_callback_can_read_an_ignored_fixture_declared_on_the_spec(self):
        self.write_ignored("nominal.txt", "nominal data")
        self.write_target("""
            from checks.common import ROOT

            def probe_spec():
                fixture = ROOT / "build/nominal.txt"
                assert not fixture.exists()
                return ProbeSpec(fixture.read_text, {}, {}, lambda value: int(value != "nominal data"),
                                 fixture_paths=(fixture,))
        """)
        self.probe_synthetic()
    def test_factory_fixture_preserves_a_directory_traversed_before_parent(self):
        self.write_staged_inputs()
        self.write_factory_fixture_probe("build/stage/../ordinary.txt",
                                         'assert not Path("build/stage/undeclared.txt").exists()',
                                         "fixture.read_text()", "ordinary data")
    def test_spec_fixture_preserves_a_directory_traversed_before_parent(self):
        self.write_staged_inputs()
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
        self.probe_synthetic()
    def test_cli_fixture_preserves_a_directory_traversed_before_parent(self):
        self.write_staged_inputs()
        self.write_target("""
            def probe_spec():
                assert not Path("build/stage/undeclared.txt").exists()
                text = Path("build/stage/../ordinary.txt").read_text()
                return ProbeSpec(lambda: text, {}, {}, lambda value: int(value != "ordinary data"))
        """)
        self.probe_synthetic("--fixture", "build/stage/../ordinary.txt")
    def test_fixture_declarations_reject_denied_symlink_and_escaping_paths(self):
        self.write_ignored("ordinary.txt", "ordinary data")
        (self.out.parent / "stage").mkdir()
        (self.out.parent / "denied.txt").symlink_to("../models/fit/never-open.txt")
        (self.out.parent / "hop.txt").symlink_to("denied.txt")
        (self.out.parent / "noncanon_denied.txt").symlink_to("../models/stage/../fit/never-open.txt")
        (self.out.parent / "outside.txt").symlink_to("../../outside.txt")
        (self.out.parent / "alias").symlink_to("stage", target_is_directory=True)
        models = self.root / "models"
        (models / "stage").mkdir(parents=True)
        (models / "alias").symlink_to("stage", target_is_directory=True)
        attempts = {"build/denied.txt": True, "build/outside.txt": False, "build/hop.txt": True,
            "build/noncanon_denied.txt": True, "models/fit/../../build/ordinary.txt": True,
            "models/stage/../fit/../../build/ordinary.txt": True, "models/alias/../fit/never-open.txt": True,
            f"../{self.root.name}/models/stage/../fit/never-open.txt": True, "build/alias/../ordinary.txt": False,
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
        self.write_vocabulary("from pathlib import Path\n" + self.vocabulary_source("""
            def test_checkout_root(self):
                self.assertEqual(Path.cwd(), Path(__file__).parents[2])

            def test_generated_symbols_use_plain_labels(self):
                from models.fit import junction_geometry
        """, extra="""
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
        self.write_vocabulary()
        hygiene = self.assert_vocabulary_failure(0)
        self.assertIn(f"{VOCABULARY_PATH}: missing required vocabulary suite", hygiene["findings"])
        (self.root / VOCABULARY_PATH.parent).rmdir()
        dev = self.root / VOCABULARY_PATH.parents[1]
        dev.rmdir()
        dev.symlink_to("models/fit", target_is_directory=True)
        self.assertEqual(self.cli("--check-hygiene", expected=1)["hygiene"], hygiene)
    def test_required_vocabulary_skip_and_unexpected_success_fail_hygiene(self):
        vocabulary = self.write_vocabulary(self.vocabulary_source("""
            def test_generated_symbols_use_plain_labels(self):
                self.fail("the approved exclusion ran")

            def test_required(self):
                self.skipTest("planted skip")
        """))
        hygiene = self.assert_vocabulary_failure(1)
        skipped, = hygiene["skipped"]
        self.assertEqual(skipped["test"], probe._VOCABULARY_EXCLUDED)
        self.assertEqual(hygiene["findings"], [f"{VOCABULARY_SUITE}.ReleaseVocabularyTests.test_required: "
            "required hygiene test skipped (planted skip)",])
        vocabulary.write_text(self.vocabulary_source("""
            @unittest.expectedFailure
            def test_required(self):
                self.assertTrue(True)

            @unittest.expectedFailure
            def test_also_required(self):
                self.assertTrue(True)
        """))
        hygiene = self.assert_vocabulary_failure(2)
        self.assertEqual(hygiene["findings"], [
            f"{VOCABULARY_SUITE}.ReleaseVocabularyTests.{name}: expected failure unexpectedly passed"
            for name in ("test_also_required", "test_required")])
    def test_target_process_launches_are_refused_before_child_execution(self):
        self.write_target("""
            import os
            import subprocess
            import sys

            argv = [sys.executable, "-c", "from pathlib import Path\\nPath('child-marker').touch()"]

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
        self.assert_probe_guard_refusal()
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
        self.assert_probe_guard_refusal()
    def test_models_directory_paths_and_aliases_are_denied(self):
        models = self.root / "models"
        models.mkdir()
        (self.root / "alias").symlink_to(models)
        double = "/" + str(models)
        (self.root / "double").symlink_to(double)
        self.enterContext(chdir(self.root))
        self.enterContext(patch.object(probe, "ROOT", self.root))
        for path in ("models", "./models", b"models", models, Path("alias"), double, os.fsencode(double), "double"):
            for operation in (lambda p: os.close(os.open(p, os.O_RDONLY)), lambda p: os.stat(p),
                              lambda p: os.lstat(p), lambda p: os.access(p, os.F_OK), lambda p: os.readlink(p),
                              os.listdir, lambda p: os.scandir(p).close()):
                with self.subTest(path=path, operation=operation):
                    self.refused(lambda: operation(path))
    def test_registered_symlink_root_protects_models(self):
        (self.root / "models").mkdir()
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        self.refused(lambda: os.listdir(alias / "models"), roots=(alias,))
    def test_open_checks_actual_descriptor_and_closes_it_on_denial(self):
        models = self.root / "models"
        (models / "fit").mkdir(parents=True)
        sealed = models / "fit/README.md"
        sealed.write_text("sealed")
        self.enterContext(patch.object(probe, "ROOT", self.root))
        for actual in (models, models / "fit", sealed):
            with self.subTest(actual=actual):
                fd = os.open(actual, os.O_RDONLY)
                # Simulate a changed target. Only the inode identifies the directory.
                reported = sealed if actual == sealed else self.root / "ordinary"
                with (patch.object(probe, "_OS_OPEN", return_value=fd),
                      patch.object(probe, "_descriptor_path", return_value=reported)):
                    self.refused(lambda: os.close(os.open("ordinary", os.O_RDONLY)))
                self.assertRaises(OSError, os.fstat, fd)
    def test_listing_uses_the_checked_descriptor_once(self):
        import posix
        class Descriptor:
            calls = 0
            def __index__(self):
                self.calls += 1
                return fd
        class Dual(Descriptor):
            def __fspath__(self): return str(ordinary)
        def names(module, name, arg):
            if name == "listdir": return module.listdir(path=arg)
            with module.scandir(arg) as entries:
                return [entry.name for entry in entries]
        models, ordinary = self.root / "models", self.root / "ordinary"
        (models / "fit").mkdir(parents=True)
        ordinary.mkdir()
        (ordinary / "plain").touch()
        for directory in (models, models / "fit", ordinary):
            fd = os.open(directory, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            for module, name in ((os, "listdir"), (os, "scandir"), (posix, "listdir"), (posix, "scandir")):
                original = getattr(module, name)
                for arg in (fd, Descriptor(), Dual()):
                    with self.subTest(directory=directory, module=module, name=name, arg=arg):
                        with (patch.object(probe, "_descriptor_path", return_value=ordinary),
                              probe._holdout_scope((self.root,)) as state):
                            if directory == ordinary:
                                self.assertEqual(names(module, name, arg), ["plain"])
                            else:
                                self.assertRaises(PermissionError, names, module, name, arg)
                        self.assertEqual(state["triggered"], directory != ordinary)
                        if isinstance(arg, Descriptor): self.assertEqual(arg.calls, 1)
                        self.assertTrue(os.path.samestat(os.fstat(fd), directory.stat()))
                        self.assertIs(getattr(module, name), original)
    def test_protected_directory_identity_denies_borrowed_descriptors(self):
        import posix
        class Descriptor:
            def __index__(self): return fd
        class Dual(Descriptor):
            def __fspath__(self): return "."
        self.enterContext(chdir(self.root))
        models = self.root / "models"
        (models / "fit").mkdir(parents=True)
        for directory in (models, models / "fit"):
            (directory / "plain").touch()
            fd = os.open(directory, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            for attempt in (lambda: os.listdir(fd), lambda: posix.stat(Descriptor()),
                            lambda: os.stat(Dual()), lambda: os.chdir(Descriptor()),
                            lambda: os.chmod(Descriptor(), 0o700), lambda: posix.chown(Descriptor(), -1, -1),
                            lambda: os.utime(Descriptor()), lambda: os.truncate(Descriptor(), 0),
                            lambda: io.open(Descriptor(), "rb", closefd=False).close(),
                            lambda: _io.FileIO(Descriptor(), closefd=False).close(),
                            lambda: _pyio.FileIO(fd, closefd=False).close(), lambda: posix.stat("plain", dir_fd=fd),
                            lambda: os.close(os.open("plain", os.O_RDONLY, dir_fd=fd)),
                            lambda: sys.audit("os.mkdir", "plain", 0o700, fd)):
                with self.subTest(directory=directory, attempt=attempt):
                    with patch.object(probe, "_descriptor_path", return_value=self.root):
                        self.refused(attempt, roots=(self.root,))
                    self.assertTrue(os.path.samestat(os.fstat(fd), directory.stat()))
    def test_custom_openers_check_owned_descriptors_before_adoption(self):
        fit = self.root / "models/fit"
        fit.mkdir(parents=True)
        sealed = fit / "sealed"
        sealed.touch()
        for actual in (fit.parent, fit, sealed):
            source = os.open(actual, os.O_RDONLY)
            self.addCleanup(os.close, source)
            for module, name in ((builtins, "open"), (io, "open"), (_io, "open"),
                                 (io, "FileIO"), (_io, "FileIO"), (_pyio, "open"), (_pyio, "FileIO")):
                with self.subTest(actual=actual, module=module, name=name):
                    original = getattr(module, name)
                    fd = os.dup(source)
                    reported = sealed if actual == sealed else self.root / "ordinary"
                    def attempt():
                        if module is _io and name == "open":
                            _io.open("plain", "rb", -1, None, None, None, True, lambda path, flags: fd).close()
                        else:
                            getattr(module, name)("plain", "rb", opener=lambda path, flags: fd).close()
                    with patch.object(probe, "_descriptor_path", return_value=reported):
                        self.refused(attempt, roots=(self.root,))
                    self.assertIs(getattr(module, name), original)
                    self.assertRaises(OSError, os.fstat, fd)
                    self.assertTrue(os.path.samestat(os.fstat(source), actual.stat()))
    def test_cached_posix_import_and_target_models_directory_are_denied(self):
        (self.root / "models").mkdir()
        for preamble in ("import posix", "from posix import stat",
                         "import os\nos.close(os.open('models', os.O_RDONLY))"):
            with self.subTest(preamble=preamble):
                self.write_core_target(preamble=preamble)
                self.assert_probe_guard_refusal()
        self.refused(lambda: importlib.import_module("posix"))
    def refused(self, *attempts, roots=None):  # Each attempt raises PermissionError in a scope of its own.
        for index, attempt in enumerate(attempts):
            with self.subTest(attempt=index), self.assertRaises(PermissionError), probe._holdout_scope(roots) as state:
                attempt()
            self.assertTrue(state["triggered"])
    @contextmanager
    def own_calls_restored(self):  # Each ctypes function class keeps the __call__ and __new__ of its own namespace.
        import ctypes
        walk = lambda cls: {found: (found.__dict__.get("__call__"), found.__dict__.get("__new__"))
                            for sub in cls.__subclasses__() for found in (sub, *walk(sub))}
        before = walk(ctypes._CFuncPtr)
        yield
        after = walk(ctypes._CFuncPtr)
        self.assertEqual({cls: after[cls] for cls in before}, before)
        self.assertFalse([cls for cls, saved in after.items() if "_guard.<locals>" in str(saved)])
    def test_c_extension_holdout_reads_are_refused_end_to_end(self):
        (self.root / "models/fit").mkdir(parents=True)
        (self.root / "models/fit/history.txt").write_text("fit\n")
        for name, preamble in (("readline", "import readline\nreadline.read_history_file('models/fit/history.txt')"),
            ("readline-from-import", "from readline import read_history_file"),
            ("ctypes-open", "import ctypes\nctypes.CDLL(None).open(b'models/fit/history.txt', 0)"),
            ("ctypes-openat", "import ctypes\nctypes.CDLL(None)['openat']"),
            ("ctypes-fopen", "import ctypes\nctypes.CDLL(None).fopen(b'models/fit/history.txt', b'r')"),
            ("ctypes-read", "import ctypes\nctypes.CDLL(None).read"),
            ("ctypes-library", "import ctypes\nctypes.CDLL('libc.so.6')"),
            ("sqlite-uri", "import sqlite3\nsqlite3.connect('file:models/fit/history.txt?mode=ro', uri=True)"),
            ("sqlite-path", "import sqlite3\nsqlite3.connect('models/fit/history.txt')"),
            ("dbm", "import dbm\ndbm.open('models/fit/history.txt')"),
            ("underscore-dbm", "import _dbm\n_dbm.open('models/fit/history.txt')"),
            ("gdbm", "import _gdbm"), ("fork-exec-alias", "import subprocess\nsubprocess._fork_exec(1)"),
            ("ctypes-from-address", "import ctypes\nctypes.c_void_p.from_address(0)"),
            ("sqlite-literal-uri-alias", "import sqlite3\nsqlite3.connect('file:models/fit/history.txt')"),
            ("module-lookup", "import importlib\nimportlib.import_module('sqlite3')"),
            ("alias", "import importlib.util as u\nu.spec_from_file_location('z.rl', u.find_spec('readline').origin)"),
        ):
            with self.subTest(vector=name):
                self.write_core_target(preamble=preamble)
                self.assert_probe_guard_refusal()
    def test_ctypes_positive_control_still_resolves_product_symbols(self):
        self.write_core_target(preamble="""
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            assert libc.renameat2 is not None and libc['prctl'] is not None
            assert libc.prctl(3, 0, 0, 0, 0) >= 0  # PR_GET_DUMPABLE
            _Base = type("_Base", (), {"__init_subclass__": classmethod(lambda cls, name, function: None)})
            class _Named(_Base, name="fixture", function="f"): pass
        """)
        self.assertFalse(self.probe_synthetic()["holdout_guard"]["triggered"])
    def test_preimported_c_extension_handles_are_refused_and_restored(self):
        import _dbm, dbm, readline, sqlite3
        originals = {(module, name): getattr(module, name) for module, name in (
            (readline, "read_history_file"), (sqlite3, "connect"), (_dbm, "open"), (dbm, "open"))}
        self.refused(lambda: readline.read_history_file("models/fit/history.txt"),
                     lambda: sqlite3.connect("file:models/fit/history.txt?mode=ro", uri=True),
                     lambda: sqlite3.connect("plain.db"), lambda: _dbm.open("models/fit/history.txt"),
                     lambda: dbm.open("models/fit/history.txt"),
                     lambda: sys.modules["readline"].write_history_file("plain.txt"))
        for (module, name), original in originals.items():
            self.assertIs(getattr(module, name), original)
    def test_sqlite_connect_event_checks_normalized_uri_paths(self):
        import sqlite3
        denied = ("file:models/fit/x?mode=ro", "file:models%2Ffit/x", "file:%6Dodels/fit/x#frag",
                  "file:///srv/models/fit/x", "file://localhost/models/fit/x", b"file:holdout/x", "models/fit/x",
                  Path("models/fit/x"))
        self.enterContext(patch.object(probe, "_preimported_guards", lambda: probe.nullcontext()))  # Real connect.
        self.refused(*[lambda value=value: sqlite3.connect(value, uri=os.fsencode(value).startswith(b"file:"))
                       for value in denied])
        with probe._holdout_scope() as state:
            sqlite3.connect(str(self.root / "plain.db"), uri=False).close()
            sqlite3.connect(f"file:{self.root}/plain.db?mode=rwc", uri=True).close()
            sqlite3.connect(":memory:").close()
        self.assertFalse(state["triggered"])
    def test_ctypes_symbol_and_library_lookups_are_allowlisted(self):
        import _ctypes, ctypes
        preresolved = ctypes.CDLL(None)
        preresolved.open, preresolved.prctl  # Cached on the handle before the scope begins.
        handle = _ctypes.dlopen(None)
        denied = [lambda name=name: ctypes.CDLL(None)[name] for name in
                  ("open", "openat", "open64", "fopen", "read", "readv", "pread", "mmap")]
        denied += [lambda: preresolved.open, lambda: preresolved.__getattr__("read"),
                   lambda: ctypes.CDLL("libc.so.6"), lambda: ctypes.cdll.LoadLibrary("libm.so.6"),
                   lambda: ctypes.PyDLL(None).PyFile_FromFd,
                   *[lambda name=name: _ctypes.dlsym(handle, name) for name in ("open", "openat", "read")]]
        denied += [lambda event=event, name=name: sys.audit(event, handle, name)  # Byte-valued symbol names.
                   for event in ("ctypes.dlsym", "ctypes.dlsym/handle") for name in (b"open", b"prctl", b"renameat2")]
        self.refused(*denied)
        with probe._holdout_scope() as state:  # Never a dlsym in a scope: the handles are held, not looked up again.
            self.assertTrue(all((ctypes.CDLL(None).renameat2, ctypes.CDLL(None)["prctl"], preresolved.prctl)))
            self.assertGreaterEqual(preresolved.prctl(3, 0, 0, 0, 0), 0)
        self.assertFalse(state["triggered"])
        self.assertIsNotNone(preresolved.open)  # The guard is removed with the scope.
    def test_preresolved_native_functions_are_refused_when_called(self):
        import _ctypes, ctypes
        pre = ctypes.CDLL(None)
        opener, prctl, renameat2 = pre.open, pre.prctl, pre.renameat2  # Resolved before the scope begins.
        address, errcheck = ctypes.cast(opener, ctypes.c_void_p).value, lambda result, function, arguments: result
        opener.errcheck = errcheck
        self.enterContext(self.own_calls_restored())
        self.refused(lambda: opener(b"plain.txt", 0), lambda: pre.getpid,
                     lambda: _ctypes.CFuncPtr.__call__(opener, b"x", 0),
                     lambda: ctypes.CFUNCTYPE(ctypes.c_int)(address)(),  # Existing signature class.
                     lambda: ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int)(address)(b"x", 0),
                     lambda: ctypes.PYFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_long)(address)(b"x", 0),
                     lambda: ctypes.c_void_p.from_address(address), lambda: renameat2(-100, b"x", -100, b"y", 0),
                     lambda: ctypes.string_at(ctypes.create_string_buffer(b"ok"), 2),
                     lambda: ctypes.cast(ctypes.pointer(ctypes.c_int(7)), ctypes.POINTER(ctypes.c_int)))
        source, target = self.root / "renamed-source.txt", self.root / "renamed-target.txt"
        source.write_text("payload")  # The native rename touches only these two absolute names.
        with probe._holdout_scope() as state:  # The product symbols and ctypes' own helpers still run.
            self.assertGreaterEqual(prctl(3, 0, 0, 0, 0), 0)
            self.assertEqual(ctypes.CDLL(None).renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 0), 0)
            self.assertGreaterEqual(ctypes.CDLL(None, use_errno=True).prctl(3, 0, 0, 0, 0), 0)
        self.assertFalse(state["triggered"])
        self.assertEqual((target.read_text(), source.exists()), ("payload", False))
        with probe._holdout_scope() as state:
            del opener.errcheck  # Without the refusal hook, the swapped address still reaches only the stub.
            self.assertEqual(_ctypes.CFuncPtr.__call__(opener, b"/dev/null", 0), -1)
        self.assertTrue(state["triggered"])
        self.assertEqual((ctypes.cast(opener, ctypes.c_void_p).value, opener.errcheck), (address, errcheck))
        os.close(_ctypes.CFuncPtr.__call__(opener, b"/dev/null", 0))  # Restored: a real descriptor, not -1.
        self.assertEqual(ctypes.string_at(ctypes.create_string_buffer(b"ok"), 2), b"ok")  # Refused in the scope only.
        self.assertEqual(ctypes.cast(ctypes.pointer(ctypes.c_int(7)), ctypes.POINTER(ctypes.c_int)).contents.value, 7)
        self.assertEqual(renameat2(-100, os.fsencode(target), -100, os.fsencode(source), 0), 0)  # Cached handle too.
        self.assertEqual((source.read_text(), target.exists()), ("payload", False))
    def test_renameat2_is_checked_on_both_names_and_raw_memory_helpers_are_refused(self):
        import ctypes
        sealed, safe = self.root / "models/fit", self.root / "safe"
        sealed.mkdir(parents=True), safe.mkdir()
        (sealed / "x").write_text("seal"), (safe / "a").write_text("ok")
        fd = os.open(sealed, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        move = lambda *args: ctypes.CDLL(None, use_errno=True).renameat2(*args)
        old, new, out = (os.fsencode(sealed / "x"), os.fsencode(safe / "a"), os.fsencode(safe / "out"))
        self.refused(lambda: move(-100, old, -100, out, 0), lambda: move(fd, b"x", -100, out, 0),
                     lambda: move(-100, new, -100, os.fsencode(sealed / "y"), 0), lambda: move(-100, new, fd, b"y", 0),
                     lambda: move(-100, ctypes.c_char_p(old), -100, out, 0), lambda: move(-100, 4096, -100, out, 0),
                     lambda: move(-100, old, -100, out), lambda: move(-100, None, -100, out, 0),
                     lambda: ctypes.CDLL(None)["renameat2"](-100, old, -100, out, 0),
                     lambda: ctypes.memmove(ctypes.create_string_buffer(2), b"ab", 2),
                     lambda: ctypes.memset(ctypes.create_string_buffer(2), 0, 2), lambda: ctypes.wstring_at(0, 0),
                     lambda: ctypes.string_at(b"ab", 2), lambda: ctypes.cast(None, ctypes.c_void_p))
        self.assertEqual([(sealed / "x").read_text(), (safe / "a").read_text(), *os.listdir(safe)], ["seal", "ok", "a"])
        with probe._holdout_scope() as state:  # NOREPLACE onto an existing name: errno comes back through ctypes.
            self.assertEqual(move(-100, new, -100, os.fsencode(safe / "a"), 1), -1)
            self.assertEqual((ctypes.get_errno(), move(-100, new, -100, out, 0)), (17, 0))
            safe_fd = os.open(safe, os.O_RDONLY)
            self.addCleanup(os.close, safe_fd)
            self.assertEqual(move(safe_fd, b"out", -100, new, 0), 0)
        self.assertFalse(state["triggered"])
        self.assertEqual(sorted(os.listdir(safe)), ["a"])
    def test_function_pointer_allocation_overlays_and_ctypes_imports_are_refused(self):
        import ctypes
        S, U, call = ctypes.Structure, ctypes.Union, lambda: ctypes.CFUNCTYPE(ctypes.c_int)
        class Holder(S): _fields_ = [("call", ctypes.CFUNCTYPE(ctypes.c_int) * 2)]
        class Overlaid(U): _fields_ = [("a", ctypes.c_int)]
        empty = [type(S)("Empty%d" % n, (S,), {}) for n in range(2)]  # One per form: a late _fields_ stays assigned.
        def direct_union():
            class Overlay(U): _fields_ = [("raw", ctypes.c_char * 8), ("call", ctypes.c_void_p)]
        def direct_structure():
            class Direct(S): _fields_ = [("call", call())]
        def derived_structure():
            class Derived(Holder): _fields_ = [("rest", ctypes.c_int)]  # The function pointer is inherited.
        def derived_union():
            class Derived(Overlaid): pass
        def late_fields():
            class Late(S): pass
            Late._fields_ = [("call", call())]
        def late_fields_on_old_class():
            empty[1]._fields_ = [("call", call())]
        self.enterContext(self.own_calls_restored())
        # Each form is refused in its own scope and subtest (see refused), with no later library lookup: type(), a late
        # _fields_ and a Structure/Union base are unhooked in CPython, so those three are refused when the scope exits.
        self.refused(lambda: __import__("_ctypes"), lambda: importlib.import_module("_ctypes"), direct_union,
                     direct_structure, derived_structure, derived_union, late_fields, late_fields_on_old_class,
                     lambda: type("Dyn", (S,), {"_fields_": [("call", call())]}),
                     lambda: type("Dyn", (U,), {"_fields_": [("p", ctypes.c_void_p)]}),
                     lambda: type(U)("Dyn", (U,), {"_fields_": [("p", ctypes.POINTER(ctypes.c_int))]}),
                     lambda: memoryview(ctypes.c_int(1)), lambda: memoryview(ctypes.CFUNCTYPE(ctypes.c_int)()),
                     lambda: ctypes._CFuncPtr.__call__(ctypes.CFUNCTYPE(ctypes.c_int)()),  # Allocated in the scope.
                     lambda: ctypes.CFUNCTYPE(ctypes.c_int)(lambda: 1)())
        callback = ctypes.CFUNCTYPE(ctypes.c_int)
        kept = callback(lambda: 5)  # A callback is made before the scope: a scope makes none.
        with probe._holdout_scope() as state:  # Plain structures, buffers and views of bytes are not affected.
            class Plain(ctypes.Structure): _fields_ = [("a", ctypes.c_int), ("b", ctypes.c_char * 4)]
            self.assertEqual((bytes(memoryview(b"ab")[1:]), isinstance(memoryview(b""), memoryview), Plain().a),
                             (b"b", True, 0))
        self.assertFalse(state["triggered"])
        self.assertEqual((kept(), callback(lambda: 6)(), memoryview(ctypes.c_int(1)).nbytes), (5, 6, 4))
    def test_a_layout_made_before_another_exception_is_recorded_without_hiding_it(self):
        import ctypes
        union = ctypes.Union  # Captured before the scope: the scoped ctypes.Union refuses a subclass when it is made.
        self.enterContext(self.own_calls_restored())
        with self.assertRaises(KeyError), probe._holdout_scope() as state:
            type("Dyn", (union,), {"_fields_": [("p", ctypes.c_void_p)]})
            raise KeyError("original")
        self.assertTrue(state["triggered"])
        with self.assertRaises(KeyError), probe._holdout_scope() as state:  # A plain layout leaves the flag clear.
            type("Dyn", (ctypes.Structure,), {"_fields_": [("a", ctypes.c_int)]})
            raise KeyError("original")
        self.assertFalse(state["triggered"])
    def test_views_sharing_one_callback_field_are_restored_after_every_kind_of_scope(self):
        import ctypes
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int)
        class Record(ctypes.Structure): _fields_ = [("callback", callback_type)]
        for count, mode in [(count, mode) for count in (1, 2) for mode in ("empty", "nested", "error")]:
            record = Record(callback_type(lambda: 42))
            views = [record.callback for _ in range(count)]  # Distinct objects over one storage address.
            with self.subTest(views=count, mode=mode):
                with suppress(ValueError), probe._holdout_scope():
                    with probe._holdout_scope() if mode == "nested" else probe.nullcontext(): pass
                    if mode == "error": raise ValueError("fixture")
                self.assertEqual([record.callback(), *[view() for view in views]], [42] * (count + 1))
    def test_callback_subclass_with_read_only_errcheck_is_redirected_and_restored(self):
        import _ctypes, ctypes
        base, address = ctypes.CFUNCTYPE(ctypes.c_int), probe._native_address
        callbacks = (type("Locked", (base,), dict(_restype_=ctypes.c_int, _argtypes_=(), _flags_=base._flags_,
                                                  errcheck=property(id)))(lambda: 7), base(lambda: 8))
        before = [*map(address, callbacks)]
        self.enterContext(self.own_calls_restored())
        self.refused(*callbacks, *[lambda c=c: _ctypes.CFuncPtr.__call__(c) for c in callbacks])
        with probe._holdout_scope(): self.assertEqual([*map(address, callbacks)], [address(probe._NATIVE["stub"])] * 2)
        self.assertEqual(([*map(address, callbacks)], [c() for c in callbacks]), (before, [7, 8]))
    def test_aliases_of_blocked_native_functions_are_refused_and_restored(self):
        import datetime, sqlite3, types
        alias = types.ModuleType("probe_alias_module")
        alias.connect, alias.fork_exec, alias.date = sqlite3.connect, subprocess._fork_exec, datetime.date
        original = subprocess._fork_exec
        with patch.dict(sys.modules, {"probe_alias_module": alias}):
            self.refused(lambda: subprocess._fork_exec(1), lambda: alias.connect(":memory:"),
                         lambda: alias.fork_exec(1))
            with probe._holdout_scope() as state:
                self.assertEqual((alias.date, datetime.date(2000, 1, 2).day), (datetime.date, 2))  # Others untouched.
            self.assertFalse(state["triggered"])
            self.assertEqual((subprocess._fork_exec, alias.fork_exec, alias.connect),
                             (original, original, sqlite3.connect))
    def test_sqlite_connect_event_checks_every_filename_it_may_open(self):
        import sqlite3
        names = iter(["plain.db"])  # SQLite converts the argument again after the hook has seen it.
        class Unstable:
            def __fspath__(self): return next(names, "models/fit/x")
        class Override(Path(".").__class__):
            def __fspath__(self): return "elsewhere"
        (self.root / "models/fit").mkdir(parents=True)
        (self.root / "models/fit/x").write_text("fit\n")
        os.symlink(self.root / "models/fit", self.root / "file:alias")
        os.symlink(self.root / "models/fit", self.root / "FILE:alias")
        denied = [(Unstable(), False), (Override("plain.db"), False)]
        denied += [(value, uri) for value in ("file:alias/x", "FILE:alias/x", b"file:alias/x") for uri in (False, True)]
        self.enterContext(patch.object(probe, "_preimported_guards", lambda: probe.nullcontext()))  # Real connect.
        self.enterContext(chdir(self.root))
        self.refused(*[lambda value=value, uri=uri: sqlite3.connect(value, uri=uri) for value, uri in denied],
                     roots=[self.root])
        with probe._holdout_scope([self.root]) as state:  # Stable path objects remain usable.
            sqlite3.connect(self.root / "plain.db").close()
            sqlite3.connect(Path("plain2.db")).close()
        self.assertFalse(state["triggered"])
    def test_sqlite_connect_event_accepts_only_concrete_name_types_and_raw_bytes(self):
        import sqlite3
        class Lookup(type(Path())):  # Inherits __fspath__ and __str__ but customizes attribute lookup.
            def __getattribute__(self, name): return super().__getattribute__(name)
        plain, raw = self.root / "plain.db", os.fsencode(self.root) + b"/\xff.db"  # Raw is not UTF-8.
        kinds = (Lookup, type("Text", (str,), {}), type("Raw", (bytes,), {}), type("Pure", (PurePosixPath,), {}))
        uri = lambda value: os.fsencode(value).startswith(b"file:")
        self.enterContext(patch.object(probe, "_preimported_guards", lambda: probe.nullcontext()))  # Real connect.
        self.refused(*[lambda kind=kind: sqlite3.connect(kind(os.fsencode(plain) if issubclass(kind, bytes) else plain))
                       for kind in kinds])
        self.refused(*[lambda value=value: sqlite3.connect(value, uri=uri(value)) for value in (
            b"file:models%2Ffit/\xff", b"file:models/fit/%ff", b"models/fit/\xff")])
        with probe._holdout_scope() as state:  # Surrogate escapes must survive the percent decoding.
            for value in (str(plain), os.fsencode(plain), plain, PurePosixPath(plain), raw,
                          b"file:" + raw.replace(b"\xff", b"%ff") + b"?mode=rwc", os.fsdecode(b"file:" + raw)):
                sqlite3.connect(value, uri=uri(value)).close()
        self.assertFalse(state["triggered"])
        self.assertTrue((self.root / os.fsdecode(b"\xff.db")).is_file())
    def test_native_modules_loaded_under_an_alias_name_are_refused(self):
        names = ("readline", "_sqlite3", "_dbm", "_gdbm", "_posixsubprocess")
        for found in filter(None, map(importlib.machinery.PathFinder.find_spec, names)):
            alias = importlib.util.spec_from_file_location("zz." + found.name, found.origin)  # Built before the scope.
            other = importlib.machinery.ModuleSpec("zz.other", None, origin=found.origin)  # Only the file names it.
            self.refused(lambda: importlib.util.spec_from_file_location("zz." + found.name, found.origin),
                         lambda: importlib.util.module_from_spec(alias), lambda: _imp.create_dynamic(other),
                         lambda: importlib.machinery.ExtensionFileLoader("zz.x", found.origin).create_module(other))
        with probe._holdout_scope():  # Another extension module still loads under its own name.
            self.assertEqual(importlib.util.module_from_spec(importlib.util.find_spec("array")).__name__, "array")
    def test_nested_scopes_keep_native_guards_until_the_outermost_exit(self):
        import ctypes
        address = ctypes.cast(ctypes.CDLL(None).getpid, ctypes.c_void_p).value  # A function outside the allowlist.
        base, own = ctypes.CFUNCTYPE(None), lambda self, *args: "own"
        signature = ctypes.CFUNCTYPE(ctypes.c_int)
        class Declared(ctypes._CFuncPtr):
            _flags_, _restype_ = 1, ctypes.c_int
        class Inside(base):
            _flags_, __call__ = base._flags_, own
        self.enterContext(self.own_calls_restored())
        with probe._holdout_scope():
            with probe._holdout_scope():
                pass
            for attempt in (lambda: signature(address)(), lambda: Declared(address)(), lambda: Inside(address)()):
                with self.assertRaises(PermissionError):  # The inner exit removed nothing.
                    attempt()
            self.assertGreaterEqual(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0), 0)
        self.assertEqual((signature(address)(), Declared(address)()), (os.getpid(), os.getpid()))
        self.assertIs(Inside.__dict__["__call__"], own)
    def test_os_guard_without_posix_module(self):
        with patch.object(probe, "_IMPORT_MODULE", side_effect=ModuleNotFoundError):
            self.refused(lambda: os.stat(ROOT / "models"))
        self.assertIs(os.stat, probe._OS_STAT)
    def test_preimported_posix_and_node_creation_guard_and_restoration(self):
        import posix
        models = self.root / "models"
        (models / "fit").mkdir(parents=True)
        (models / "fit/README.md").write_text("sealed")
        mfd = os.open(models, os.O_RDONLY)
        self.addCleanup(os.close, mfd)
        self.enterContext(patch.object(probe, "ROOT", self.root))
        originals = {(module, name): getattr(module, name) for module in (os, posix)
                     for name in ("open", "stat", "lstat", "readlink", "access", "mkfifo", "mknod")}
        supports = {name: set(value) for name, value in vars(os).items()
                    if name.startswith("supports_") and isinstance(value, set)}
        in_supports = lambda: next(function for function in os.supports_dir_fd if function.__name__ == "open")
        native, spec = in_supports(), importlib.machinery.BuiltinImporter.find_spec("posix")
        fresh = importlib.util.module_from_spec(spec)  # A second posix module made before the scope.
        self.enterContext(chdir(self.root))  # A relative name no longer resolves against the descriptor.
        for name, attempt in (("open", lambda: os.close(posix.open("fit/README.md", os.O_RDONLY, dir_fd=mfd))),
            ("native open", lambda: native("fit/README.md", os.O_RDONLY, dir_fd=mfd)),
            ("supports open", lambda: in_supports()("fit/README.md", os.O_RDONLY, dir_fd=mfd)),
            ("fresh posix open", lambda: fresh.open("fit/README.md", os.O_RDONLY, dir_fd=mfd)),
            ("new posix", lambda: importlib.util.module_from_spec(spec)),
            ("create_builtin", lambda: _imp.create_builtin(spec)),
            ("stat", lambda: posix.stat("fit/README.md", dir_fd=mfd)),
            ("lstat", lambda: posix.lstat("fit/README.md", dir_fd=mfd)),
            ("readlink", lambda: posix.readlink("fit/README.md", dir_fd=mfd)),
            ("access", lambda: posix.access("fit/README.md", os.R_OK, dir_fd=mfd)),
            ("mkfifo", lambda: os.mkfifo("fit/pipe", dir_fd=mfd)), ("mknod", lambda: os.mknod("fit/node", dir_fd=mfd)),
            ("mkfifo event", lambda: sys.audit("os.mkfifo", "fit/pipe", 0o600, mfd)),
            ("mknod event", lambda: sys.audit("os.mknod", "fit/node", 0o600, 0, mfd)), ):
            with self.subTest(name=name):
                self.refused(attempt)
                for (module, attr), original in originals.items():
                    self.assertIs(getattr(module, attr), original)
        self.assertEqual({name: set(getattr(os, name)) for name in supports}, supports)
        with probe._holdout_scope():
            self.assertIs(in_supports(), os.open)  # The sets name the guarded functions meanwhile.
        self.assertEqual(os.listdir(models / "fit"), ["README.md"])
    def test_unrelated_models_directory_allows_ordinary_operations(self):
        import posix
        ordinary = self.root / "outside/models"
        ordinary.mkdir(parents=True)
        (ordinary / "plain").write_text("ordinary data")
        (ordinary / "link").symlink_to("plain")
        with probe._holdout_scope() as state:
            fd = posix.open(ordinary, os.O_RDONLY)
            try:
                with os.fdopen(posix.open("plain", os.O_RDONLY, dir_fd=fd)) as stream:
                    self.assertEqual(stream.read(), "ordinary data")
                with io.open("plain", "r", -1, None, None, None, True,
                             lambda path, flags: os.open(path, flags, dir_fd=fd)) as stream:
                    self.assertEqual(stream.read(), "ordinary data")
                with io.open(ordinary / "plain", "rb", buffering=0) as stream:
                    self.assertIsInstance(stream, io.FileIO)
                    self.assertIsInstance(stream, _io.FileIO)
                    self.assertTrue(issubclass(type(stream), io.FileIO))
                    self.assertEqual(stream.read(), b"ordinary data")
                self.assertEqual(posix.stat("plain", dir_fd=fd), posix.lstat("plain", dir_fd=fd))
                self.assertEqual(posix.readlink("link", dir_fd=fd), "plain")
                self.assertTrue(posix.access("plain", os.R_OK, dir_fd=fd))
                os.mkfifo("pipe", dir_fd=fd)
                os.mknod("node", dir_fd=fd)
            finally:
                os.close(fd)
        self.assertFalse(state["triggered"])
    def test_descriptor_operations_enforce_holdout_scope(self):
        self.enterContext(patch.object(probe, "ROOT", self.root))
        models = self.root / "models"
        sealed = models / "fit"
        sealed.mkdir(parents=True)
        (sealed / "fixture.txt").write_text("sealed fixture")
        (models / "ordinary.txt").write_text("ordinary data")
        models_fd = os.open(models, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, models_fd)
        sealed_fd = os.open(sealed, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, sealed_fd)
        file_fd = os.open(sealed / "fixture.txt", os.O_RDONLY)
        self.addCleanup(os.close, file_fd)
        for operation, attempt in (
            ("openat", lambda: os.close(os.open(b"fit", os.O_RDONLY | os.O_DIRECTORY, dir_fd=models_fd))),
            ("ordinary child", lambda: os.close(os.open("ordinary.txt", os.O_RDONLY, dir_fd=models_fd))),
            ("openat file", lambda: os.close(os.open("fixture.txt", os.O_RDONLY, dir_fd=sealed_fd))),
            ("listdir ancestor", lambda: os.listdir(models_fd)),
            ("listdir", lambda: os.listdir(sealed_fd)), ("scandir", lambda: os.scandir(sealed_fd).close()),
            ("fdopen", lambda: os.fdopen(file_fd, closefd=False).close()),
            ("stat", lambda: os.stat("fixture.txt", dir_fd=sealed_fd)), ):
            with self.subTest(operation=operation):
                with probe._holdout_scope() as state, self.assertRaises(probe.HoldoutGuardError) as error:
                    attempt()
                self.assertIsInstance(error.exception, PermissionError)
                self.assertTrue(state["triggered"])
        with probe._holdout_scope() as state:
            with os.fdopen(os.open(models / "ordinary.txt", os.O_RDONLY, dir_fd=models_fd)) as stream:
                self.assertEqual(stream.read(), "ordinary data")
        self.assertFalse(state["triggered"])
    def test_descriptor_relative_link_rename_symlink_readlink_access_enforce_holdout_scope(self):
        models = self.root / "models"
        (models / "fit").mkdir(parents=True)
        sealed = models / "fit" / "README.md"
        sealed.write_text("sealed")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "plain.txt").write_text("plain")
        (outside / "plain_link").symlink_to("plain.txt")
        models_fd = os.open(models, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, models_fd)
        outside_fd = os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, outside_fd)
        dst = str(outside / "stolen")
        for operation, attempt in (("link", lambda: os.link("fit/README.md", dst, src_dir_fd=models_fd)),
            ("rename", lambda: os.rename("fit/README.md", dst, src_dir_fd=models_fd)),
            ("replace", lambda: os.replace("fit/README.md", dst, src_dir_fd=models_fd)),
            ("link dst", lambda: os.link(outside / "plain.txt", "fit/inbound", dst_dir_fd=models_fd)),
            ("rename dst", lambda: os.rename(outside / "plain.txt", "fit/inbound", dst_dir_fd=models_fd)),
            ("symlink", lambda: os.symlink(dst, "fit/probe_link", dir_fd=models_fd)),
            ("symlink target", lambda: os.symlink("fit/README.md", "probe_link", dir_fd=models_fd)),
            ("remove", lambda: os.remove("fit/README.md", dir_fd=models_fd)),
            ("mkdir", lambda: os.mkdir("fit/new", dir_fd=models_fd)),
            ("chmod", lambda: os.chmod("fit/README.md", 0o600, dir_fd=models_fd)),
            ("chown", lambda: os.chown("fit/README.md", -1, -1, dir_fd=models_fd)),
            ("utime", lambda: os.utime("fit/README.md", None, dir_fd=models_fd)),
            ("readlink fd", lambda: os.readlink("fit/README.md", dir_fd=models_fd)),
            ("readlink path", lambda: os.readlink(sealed)),
            ("access fd", lambda: os.access("fit/README.md", os.R_OK, dir_fd=models_fd)),
            ("access path", lambda: os.access(sealed, os.R_OK)), ):
            with self.subTest(operation=operation):
                self.refused(attempt)
        self.assertEqual(sealed.read_text(), "sealed")
        self.assertFalse(Path(dst).exists())
        with probe._holdout_scope() as state:
            os.link("plain.txt", "hard", src_dir_fd=outside_fd, dst_dir_fd=outside_fd)
            os.rename("hard", "renamed", src_dir_fd=outside_fd, dst_dir_fd=outside_fd)
            os.symlink("plain.txt", "soft", dir_fd=outside_fd)
            self.assertEqual(os.readlink("plain_link", dir_fd=outside_fd), "plain.txt")
            self.assertEqual(os.readlink(outside / "plain_link"), "plain.txt")
            self.assertTrue(os.access("plain.txt", os.R_OK, dir_fd=outside_fd))
            self.assertTrue(os.access(outside / "plain.txt", os.R_OK))
            self.assertFalse(os.access(outside / "missing", os.F_OK))
            os.chown("plain.txt", -1, -1, dir_fd=outside_fd)
            os.remove("renamed", dir_fd=outside_fd)
            os.remove("soft", dir_fd=outside_fd)
        self.assertFalse(state["triggered"])
        self.assertIs(os.readlink, probe._OS_READLINK)
        self.assertIs(os.access, probe._OS_ACCESS)
    def test_symlink_target_is_judged_relative_to_the_link_parent(self):
        models = self.root / "models"
        (models / "child").mkdir(parents=True)
        (models / "sub").mkdir()
        models_fd = os.open(models, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, models_fd)
        with probe._holdout_scope() as state:
            # "child/fit/ordinary" is an ordinary name below models/child, not models/fit.
            os.symlink("fit/ordinary", "child/link", dir_fd=models_fd)
            self.assertEqual(os.readlink(models / "child" / "link"), "fit/ordinary")
        self.assertFalse(state["triggered"])
        for target in ("../fit/ordinary", "./../fit/ordinary", "../child/../fit/ordinary"):
            with self.subTest(target=target):
                self.refused(lambda: os.symlink(target, "sub/blocked", dir_fd=models_fd))
        with probe._holdout_scope() as state:
            os.symlink("../child/ordinary", "sub/allowed", dir_fd=models_fd)
        self.assertFalse(state["triggered"])
        self.assertFalse((models / "sub" / "blocked").is_symlink())
    def test_readlink_and_access_wrappers_convert_arguments_once(self):
        (self.root / "plain.txt").write_text("plain")
        (self.root / "plain_link").symlink_to("plain.txt")
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, root_fd)
        class Path_:
            calls = 0
            def __init__(self, value): self.value = value
            def __fspath__(self):
                Path_.calls += 1
                return self.value
        class Fd:
            calls = 0
            def __index__(self):
                Fd.calls += 1
                return root_fd
        for operation, attempt, expected in (("readlink", lambda p, fd: os.readlink(p, dir_fd=fd), "plain.txt"),
            ("readlink bytes", lambda p, fd: os.readlink(p, dir_fd=fd), b"plain.txt"),
            ("access", lambda p, fd: os.access(p, os.R_OK, dir_fd=fd,
                                               effective_ids=False, follow_symlinks=False), True), ):
            with self.subTest(operation=operation):
                name = "plain_link" if operation.startswith("readlink") else "plain.txt"
                Path_.calls = Fd.calls = 0
                value = os.fsencode(name) if operation.endswith("bytes") else name
                with probe._holdout_scope():
                    self.assertEqual(attempt(Path_(value), Fd()), expected)
                self.assertEqual((Path_.calls, Fd.calls), (1, 1))
        Path_.calls = Fd.calls = 0
        with probe._holdout_scope(), self.assertRaises(probe.HoldoutGuardError):
            os.readlink(Path_("models/fit/x"), dir_fd=Fd())
        self.assertEqual((Path_.calls, Fd.calls), (1, 1))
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
        report = self.probe_synthetic(expected=2)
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
        for item in ("notes.md:1: exceeds 120 columns", "notes.md:1: trailing whitespace",
                     "notes.md: missing SPDX header", "build/notes.md: missing SPDX header",
                     "local.log: unignored local artifact"):
            self.assertIn(item, findings)
    def test_ignored_local_files_are_pruned(self):
        (self.root / ".gitignore").write_text("reviews/\n*.log\n")
        (self.root / "reviews").mkdir()
        (self.root / "reviews/astra-r1.md").write_text("# Local review\n")
        (self.root / "local.log").touch()
        self.assertTrue(self.cli("--check-hygiene")["hygiene"]["passed"])
    def assert_cli_argument_error(self, expected, *args):
        report = self.cli(*args, expected=2)
        self.assertEqual(report["error"], expected)
        self.assertEqual(report["mutations_run"], 0)
    def test_invalid_cli_limits_report_status_two(self):
        self.assert_cli_argument_error("ValueError", "--jobs", "0")
    def test_invalid_cli_syntax_writes_a_fresh_error_report(self):
        self.assert_cli_argument_error("ArgumentError", "--jobs", "two")
        self.assertGreater(self.cli()["mutations_run"], 0)
        self.assert_cli_argument_error("ArgumentError", "--unknown", f"--out={self.out}")
