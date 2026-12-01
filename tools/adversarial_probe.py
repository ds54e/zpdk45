#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pre-review contract checks with deterministic mutation and an isolated input set.

A target exports probe_spec(), or names an alternate factory with MODULE:SYMBOL.
ProbeSpec.nominal_fn builds a nominal fixture whose verification must return 0.
Mutants are ordered mappings from names to functions. Each function edits a copy
of the fixture in place or returns a replacement. verify_fn returns an exact
integer status or a ContractResult. Declare external inputs with --fixture,
in factory fixture_paths (before it runs), or in returned spec fixture_paths
(before fixtures run). Declared fixture paths must stay within --root and
avoid symlinks.
A spec may supply json_loader for the hostile JSON corpus.
Targets run from a filtered source tree under a Python audit guard that
refuses process launches.
"""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import chdir, contextmanager, nullcontext, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass
from errno import EINVAL, ENOENT, ENOTDIR
from fnmatch import fnmatchcase
from hashlib import sha256
import importlib
import importlib.util
from itertools import islice, product
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
import tomllib
import unittest
from unittest.mock import patch


from checks import contract_core as core
from checks.common import job_budget


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_HOLDOUT_PATHS = (
    "models/fit", "models/targets", "holdout", "unseen", "thkox-ac-holdout", "private-fit",
)
HOLDOUT_TRIGGER = "holdout_guard_triggered"
AUDIT_PATHS = {
    "open", "os.chdir", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rmdir",
    "os.chmod", "os.truncate", "os.utime",
}
PROCESS_LAUNCHES = {
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "pty.spawn",
}
_AUDIT_STATE = None
_AUDIT_INSTALLED = False
_IMPORT_MODULE = importlib.import_module
_LOCAL_HYGIENE_DIRS = frozenset({"build", "logs", "reviews"})
_VOCABULARY_SUITE = "de" "v.tests.test_release_vocabulary"
_VOCABULARY_PATH = Path(*_VOCABULARY_SUITE.split(".")).with_suffix(".py")
_VOCABULARY_EXCLUDED = _VOCABULARY_SUITE + ".ReleaseVocabularyTests.test_generated_symbols_use_plain_labels"


class HoldoutGuardError(RuntimeError):
    """A probe attempted to use an input outside the Rule 5 boundary."""


def _forbidden(value):
    text = os.fsdecode(value).casefold().replace("\\", "/")
    text = re.sub(r"/+", "/", text)
    text = re.sub(r"/(?:\./)+", "/", text)
    text = re.sub(r"\bmodels\.(fit|targets)(?=\.|/|:|$)", r"models/\1", text)
    return any(fragment in text for fragment in FORBIDDEN_HOLDOUT_PATHS)


def _check_name(value):
    if _forbidden(value):
        _reject_holdout()


def _reject_holdout():
    if _AUDIT_STATE is not None:
        _AUDIT_STATE["triggered"] = True
    raise HoldoutGuardError(HOLDOUT_TRIGGER)


def assert_no_holdout_access(value, *, root=None):
    """Check a raw name without lookup, or resolve a path one guarded component at a time."""
    value = os.fsdecode(value)
    _check_name(value)
    if root is None:
        return None
    path = Path(root).absolute() / value
    _check_name(path)
    resolved = Path(path.anchor)
    pending = list(reversed(path.parts[1:]))
    links = 0
    while pending:
        part = pending.pop()
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        _check_name(candidate)
        try:
            target = Path(os.readlink(candidate))
        except OSError as error:
            if error.errno not in (EINVAL, ENOENT, ENOTDIR):
                raise
            resolved = candidate
            continue
        _check_name(target)
        links += 1
        if links > 40:
            raise ValueError("too many symbolic links in input path")
        if target.is_absolute():
            resolved = Path(target.anchor)
            pending.extend(reversed(target.parts[1:]))
        else:
            pending.extend(reversed(target.parts))
    return resolved


def _check_popen_paths(executable, arguments, cwd, _env):
    root = Path.cwd()
    if cwd is not None:
        root = assert_no_holdout_access(cwd, root=root)
    if isinstance(arguments, (str, bytes, os.PathLike)):
        arguments = (arguments,)
    for path in (executable, *arguments):
        if isinstance(path, (str, bytes, os.PathLike)):
            assert_no_holdout_access(path, root=root)


def _audit(event, args):
    if _AUDIT_STATE is None:
        return
    if event == "import":
        _check_name(args[0])
        return
    if event in PROCESS_LAUNCHES:
        try:
            if event == "subprocess.Popen":
                _check_popen_paths(*args)
        finally:
            _reject_holdout()
    if event in AUDIT_PATHS:
        paths = args[:1]
    elif event in {"os.rename", "os.link", "os.symlink"}:
        paths = args[:2]
    else:
        return
    for path in paths:
        if isinstance(path, (str, bytes, os.PathLike)):
            assert_no_holdout_access(path, root=Path.cwd())


class _GuardedImports:
    def find_spec(self, fullname, path=None, target=None):
        _check_name(fullname)
        return None


def _guarded_import_module(name, package=None):
    if _AUDIT_STATE is not None:
        # Check the full request even when a missing parent stops resolution.
        _check_name(importlib.util.resolve_name(name, package))
    return _IMPORT_MODULE(name, package)


@contextmanager
def _holdout_scope():
    global _AUDIT_STATE, _AUDIT_INSTALLED
    if not _AUDIT_INSTALLED:
        sys.addaudithook(_audit)
        _AUDIT_INSTALLED = True
    previous = _AUDIT_STATE
    _AUDIT_STATE = state = {"triggered": False}
    try:
        with (patch.object(sys, "meta_path", [_GuardedImports(), *sys.meta_path]),
              patch.object(importlib, "import_module", _guarded_import_module)):
            yield state
    finally:
        _AUDIT_STATE = previous


@dataclass
class ProbeSpec:
    nominal_fn: object
    status2_mutants: Mapping
    status1_mutants: Mapping
    verify_fn: object
    fixture_paths: tuple = ()
    json_loader: object = None


@dataclass
class Case:
    target: str
    name: str
    expected: int
    run: object
    mutants: tuple = ()
    deadline: float | None = None


def _status(result):
    imported_core = sys.modules.get("checks.contract_core")
    target_result = getattr(imported_core, "ContractResult", core.ContractResult)
    if isinstance(result, (core.ContractResult, target_result)):
        result = result.status
    if not core.is_strict_int(result) or result not in (0, 1, 2):
        raise ValueError("verifier must return an integer status in 0, 1, 2")
    return result


def _plan_target(root, name):
    module, separator, symbol = name.partition(":")
    names = module.split(".")
    if (separator and not symbol.isidentifier()) or not module:
        raise ValueError("target must be MODULE[:SYMBOL] or a Python file")
    if module.endswith(".py") or "/" in module or "\\" in module:
        candidates = [assert_no_holdout_access(module, root=root)]
        module = None
    else:
        if not all(part.isidentifier() for part in names):
            raise ValueError("invalid dotted target module name")
        base = root.joinpath(*names)
        candidates = [assert_no_holdout_access(base.with_suffix(".py"), root=root),
                      assert_no_holdout_access(base / "__init__.py", root=root)]
        for end in range(1, len(names)):
            package = assert_no_holdout_access(root.joinpath(*names[:end], "__init__.py"), root=root)
            if not package.is_relative_to(root):
                raise ValueError("target package must resolve within --root")
    for candidate in candidates:
        if not candidate.is_relative_to(root):
            raise ValueError("target source must resolve within --root")
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise FileNotFoundError("target source does not exist")
    return path, module, symbol or "probe_spec"


def _fixture_path(value, root, *, traversed=None):
    value = os.fsdecode(value)
    assert_no_holdout_access(value, root=root)
    parts = (root / value).relative_to(root).parts
    path = root
    for part in parts:
        if part == "..":
            if path == root:
                raise ValueError("fixture traversal escapes --root")
            if not path.is_dir():
                raise ValueError("fixture traversal requires an existing directory before '..'")
            if traversed is not None:
                traversed.append(path.relative_to(root))
            path = path.parent
            continue
        path /= part
        _check_name(path)
        if path.is_symlink():
            raise ValueError("fixture traversal through a symlink")
    return path


def _materialize_fixtures(fixtures, root, view):
    paths = []
    directories = set()
    for fixture in fixtures:
        path = Path(os.fsdecode(fixture))
        original = path.relative_to(view) if path.is_relative_to(view) else path
        traversed = []
        source = _fixture_path(original, root, traversed=traversed)
        paths.append((source, _fixture_path(source.relative_to(root), view)))
        directories.update(_fixture_path(directory, view) for directory in traversed)
    # Opening the supplied spelling also needs directories canceled by '..'.
    for directory in sorted(directories):
        directory.mkdir(parents=True, exist_ok=True)
    for source, target in paths:
        _copy_selected_file(source, target)


def _load_spec(root, view, plan):
    path, module, symbol = plan
    path = view / path.relative_to(root)
    if module:
        loaded = importlib.import_module(module)
        if assert_no_holdout_access(loaded.__file__, root=view) != path:
            raise ValueError("target import resolved to a different source")
    else:
        module = "_contract_probe_" + sha256(os.fsencode(path)).hexdigest()
        description = importlib.util.spec_from_file_location(module, path)
        loaded = importlib.util.module_from_spec(description)
        sys.modules[module] = loaded
        description.loader.exec_module(loaded)
    factory = getattr(loaded, symbol)
    _materialize_fixtures(getattr(factory, "fixture_paths", ()), root, view)
    spec = factory()
    # A script entry point and an imported copy can define the same spec class.
    spec = ProbeSpec(spec.nominal_fn, spec.status2_mutants, spec.status1_mutants, spec.verify_fn,
                     getattr(spec, "fixture_paths", ()), getattr(spec, "json_loader", None))
    _materialize_fixtures(spec.fixture_paths, root, view)
    if spec.json_loader is None:
        spec.json_loader = getattr(loaded, "load_json_bounded", None)
    return spec


def _mutants(mapping):
    items = tuple(mapping.items()) if isinstance(mapping, Mapping) else tuple(mapping)
    names = set()
    for name, mutate in items:
        if not isinstance(name, str) or not name or name in names or not callable(mutate):
            raise ValueError("mutants must have unique nonempty names and callable mutations")
        names.add(name)
    return items


def _mutation_case(target, verify, fixture, mutations=(), *, expected=0):
    names = tuple(name for name, _ in mutations)

    def run():
        local = deepcopy(fixture)
        for _, mutate in mutations:
            replacement = mutate(local)
            if replacement is not None:
                local = replacement
        return verify(local)

    return Case(target, " + ".join(names) or "nominal", expected, run, names)


def _target_cases(target, spec, max_pairs):
    evidence = _mutants(spec.status2_mutants)
    semantic = _mutants(spec.status1_mutants)
    fixture = spec.nominal_fn()
    yield _mutation_case(target, spec.verify_fn, fixture)
    for expected, mutants in ((1, semantic), (2, evidence)):
        for mutant in mutants:
            yield _mutation_case(target, spec.verify_fn, fixture, (mutant,), expected=expected)
    for pair in islice(product(evidence, semantic), max_pairs):
        yield _mutation_case(target, spec.verify_fn, fixture, pair, expected=2)


HOSTILE_STRING = b'"' + b'\\"' * 34_003 + b"x"
JSON_MUTANTS = (
    ("unterminated-escaped-string", HOSTILE_STRING),
    ("oversize-json", b" " * core.MAX_JSON_BYTES + b"0"),
    ("depth-65", b"[" * 65 + b"0" + b"]" * 65),
    ("depth-12000", b"[" * 12_000 + b"0" + b"]" * 12_000),
    ("duplicate-key", b'{"a":1,"a":2}'),
    ("nested-duplicate-key", b'{"b":[{"a":1,"\\u0061":2}]}'),
    ("nan", b"NaN"),
    ("positive-infinity", b"Infinity"),
    ("negative-infinity", b"-Infinity"),
    ("integer-4401-digits", b"1" + b"0" * 4400),
    ("bool-true", b'{"integer":true}'),
    ("bool-false", b'{"integer":false}'),
    ("invalid-utf8", b'\xff\xfe'),
    ("nul-in-json", b'"\0"'),
    ("corrupted-input", object.__new__(object)),
)


def _json_cases(name, loader, contract=core):
    def verify(raw, integer):
        def check():
            value = loader(raw)
            if integer and not contract.is_strict_int(value["integer"]):
                raise contract.EvidenceError("integer field has the wrong type")

        return contract.run_two_stage([check], []).status

    yield Case(name, "nominal-json", 0, lambda: verify(b'{"integer":0}', True))
    for mutation, raw in JSON_MUTANTS:
        def run(raw=raw, integer=mutation.startswith("bool-")):
            return verify(raw, integer)

        deadline = 0.25 if mutation == "unterminated-escaped-string" else None
        yield Case(name, mutation, 2, run, (mutation,), deadline)


def _boundary_cases():
    low, high = "0.125", "0.875"
    values = (
        ("lower-bound", low, True), ("upper-bound", high, True),
        ("lower-minus-1e-9", "0.124999999", False), ("upper-plus-1e-9", "0.875000001", False),
    )
    for name, value, accepted in values:
        yield Case("core:numeric", name, int(not accepted),
                   lambda value=value: int(not core.in_inclusive_bounds(value, low, high)), (name,))


_FIRST = "a" * 64
_SECOND = "b" * 64
_ANCHORS = {"kit_sha256": _FIRST, "tool_lock_sha256": _SECOND, "input_sha256": _FIRST}
_REPORT = json.dumps({**_ANCHORS, "result": "original"}).encode()
_DONOR = json.dumps({**_ANCHORS, "result": "donor"}).encode()
_RELOCATED = "other/renamed.lib"


def _core_verify(fixture):
    registry = core.NamespaceRegistry()
    views = core.ContentIdentityIndex()
    ownership = None

    def releases():
        nonlocal ownership
        ownership = core.ReleaseOwnershipGuard(
            fixture["current"], fixture["earlier"], owned_dirs=("libs",), legacy_allowlist=fixture["allowlist"],
        )

    def physical():
        if fixture["physical_fault"]:
            raise core.SemanticError("physical fault")

    return core.run_two_stage(
        (
            lambda: [registry.register("rail", name) for name in fixture["rails"]],
            lambda: registry.register("pin", "0", role=fixture["ground_role"]),
            lambda: core.validate_cdl_calls(("IO_DOWN",), (fixture["call"],)),
            lambda: [views.register(*entry) for entry in fixture["views"]],
            releases,
            lambda: core.verify_pinned_report(fixture["report"], sha256(_REPORT).hexdigest(), _ANCHORS),
        ),
        (lambda: ownership.check(), physical),
    )


def _set_field(field, value):
    def mutate(fixture):
        fixture[field] = deepcopy(value)

    return mutate


def core_probe_spec():
    """Return the built-in fixture and its isolated evidence and semantic faults."""

    def nominal():
        return dict(rails=("VDDA", "VDDA"), ground_role="ground", call="IO_DOWN", report=_REPORT,
                    views=(("gds", "views/io.gds", _FIRST), ("sym", "views/io.sym", _SECOND)),
                    current={"libs/a": _FIRST}, earlier={}, allowlist=(), physical_fault=False)

    return ProbeSpec(
        nominal,
        {
            "rail-case-collision": _set_field("rails", ("VDDA", "vdda")),
            "cdl-case-mismatch": _set_field("call", "io_down"),
            "spice-ground-as-signal": _set_field("ground_role", "signal"),
            "cross-format-alias": _set_field("views", (("gds", "views/io.gds", _FIRST),
                                                      ("sym", "views/io.sym", _FIRST))),
            "ancestor-path-collision": _set_field("current", {"libs/a": _FIRST, "libs/a/b": _SECOND}),
            "donor-report-swap": _set_field("report", _DONOR),
        },
        {
            "physical-fault": _set_field("physical_fault", True),
            "relocated-owned-copy": _set_field("earlier", {_RELOCATED: _FIRST}),
        },
        _core_verify,
    )


self_probe_spec = core_probe_spec


def _identity_cases():
    spec = core_probe_spec()
    fixture = spec.nominal_fn()
    yield _mutation_case("core:identity", spec.verify_fn, fixture)
    physical = ("physical-fault", spec.status1_mutants["physical-fault"])
    relocated = ("relocated-owned-copy", spec.status1_mutants["relocated-owned-copy"])
    for mutant in (*spec.status2_mutants.items(), relocated):
        expected = 1 if mutant is relocated else 2
        yield _mutation_case("core:identity", spec.verify_fn, fixture, (mutant,), expected=expected)
        yield _mutation_case("core:identity", spec.verify_fn, fixture, (mutant, physical), expected=expected)
    allowlist = ("exact-legacy-allowlist", _set_field("allowlist", ((_RELOCATED, _FIRST),)))
    yield _mutation_case("core:identity", spec.verify_fn, fixture, (relocated, allowlist))


_CASES = ()
_CASE_IMPORTS = nullcontext


class _CaseDeadline(BaseException):
    pass


def _expire_case(_signal, _frame):
    raise _CaseDeadline()


@contextmanager
def _case_deadline(seconds):
    if seconds is None:
        yield
        return
    previous = signal.signal(signal.SIGALRM, _expire_case)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _run_case(index):
    case = _CASES[index]
    actual = None
    error = None
    timed_out = False
    with _CASE_IMPORTS(), _holdout_scope() as guard:
        start = time.monotonic()
        try:
            with _case_deadline(case.deadline):
                actual = _status(case.run())
        except _CaseDeadline:
            timed_out = True
        except HoldoutGuardError:
            pass
        except BaseException as exc:
            # A callback can raise outside Exception (for example, GeneratorExit).
            # Keep the case identity here instead of propagating through the pool.
            error = type(exc).__name__
        if guard["triggered"]:
            return "holdout", None
    if case.deadline is not None:
        timed_out |= time.monotonic() - start >= case.deadline
    if actual == case.expected and error is None and not timed_out:
        return "pass", None
    result = dict(target=case.target, name=case.name, expected=case.expected, actual=actual, mutants=case.mutants)
    if error is not None:
        result["error"] = error
    if timed_out:
        result["error"] = "elapsed time exceeded case budget"
    pair = case.expected == 2 and len(case.mutants) == 2
    return ("crash" if error is not None and not pair else "survived"), result


def _ignore_rules(root):
    path = assert_no_holdout_access(".gitignore", root=root)
    if not path.is_file():
        return ()
    # The source tree uses root ignore rules. Directory rules cover their
    # descendants, and later rules can override earlier ones.
    return tuple(line for line in path.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#"))


def _ignored(path, rules, *, directory):
    ignored = False
    for rule in rules:
        negate = rule.startswith("!")
        pattern = rule.removeprefix("!")
        anchored = pattern.startswith("/")
        directory_only = pattern.endswith("/")
        pattern = pattern.strip("/")
        for index, part in enumerate(path.parts):
            if directory_only and index == len(path.parts) - 1 and not directory:
                continue
            if anchored or "/" in pattern:
                candidate = "/".join(path.parts[:index + 1])
            else:
                candidate = part
            if fnmatchcase(candidate, pattern):
                ignored = not negate
    return ignored


def _copy_selected_file(source, target):
    if not target.exists() and source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _copy_source_tree(root, view, included):
    """Materialize permitted inputs so even direct metadata lookups see the filtered tree."""
    rules = _ignore_rules(root)
    findings = []

    def ignore(directory, names):
        folder = Path(directory)
        excluded = []
        for name in names:
            source = folder / name
            # copytree lists entry names before applying this filter. Check the
            # name before asking about file type, symlink targets or contents.
            if _forbidden(source) or source == view.parent or (folder == root and name == ".git"):
                excluded.append(name)
                continue
            target = source
            if source.is_symlink():
                try:
                    target = assert_no_holdout_access(source, root=root)
                except HoldoutGuardError:
                    excluded.append(name)
                    continue
                link = Path(os.readlink(source))
                if (link.is_absolute() or not target.is_relative_to(root)
                        or not Path(os.path.abspath(folder / link)).is_relative_to(root)):
                    findings.append(f"{source.relative_to(root)}: symlink escapes the hygiene view")
                    excluded.append(name)
                    continue
            if folder == root and (name.startswith(".") or (
                name in _LOCAL_HYGIENE_DIRS and _ignored(Path(name), rules, directory=True)
            )) and target.is_dir():
                excluded.append(name)
        return excluded

    shutil.copytree(root, view, symlinks=True, ignore=ignore)
    for path in included:
        _copy_selected_file(path, view / path.relative_to(root))
    return findings


@contextmanager
def _source_view(root, included):
    """Provide a temporary source tree containing the permitted inputs."""
    root = Path(root).absolute()
    with TemporaryDirectory(prefix="zpdk45-source-") as scratch:
        view = Path(scratch).resolve() / "source"
        findings = _copy_source_tree(root, view, included)
        yield view, findings


def hygiene_scope(root, changed=()):
    return _source_view(root, changed)


def _local_modules(*roots):
    modules = {}
    for name, module in sys.modules.copy().items():
        if module is None or name == "__main__":
            continue
        source = getattr(module, "__file__", None)
        locations = (source,) if source else getattr(module, "__path__", ())
        if any(Path(location).is_relative_to(root) for location in locations for root in roots):
            modules[name] = module
    return modules


@contextmanager
def _target_scope(root, inputs, fixtures):
    with _source_view(root, inputs) as (view, _):
        if root != ROOT:
            # Minimal target trees can use the probe helpers. Load even
            # these helpers from the view so their project roots agree.
            for name in ("checks/common.py", "checks/contract_core.py", "env/python_requirement.py",
                         "tools/adversarial_probe.py"):
                _copy_selected_file(ROOT / name, _fixture_path(name, view))
        _materialize_fixtures(fixtures, root, view)
        target_modules = {}

        @contextmanager
        def imports():
            # Keep the runner's modules installed between callbacks so
            # multiprocessing can resolve the callable submitted to the pool.
            previous = _local_modules(ROOT, root, view)
            for name in previous:
                del sys.modules[name]
            sys.modules.update(target_modules)
            try:
                yield
            finally:
                target_modules.clear()
                target_modules.update(_local_modules(view))
                for name in target_modules:
                    del sys.modules[name]
                sys.modules.update(previous)

        search_path = [entry for entry in sys.path if not (
            Path(entry).absolute().is_relative_to(root) or Path(entry).absolute().is_relative_to(ROOT)
        )]
        with chdir(view), patch.object(sys, "path", [str(view), *search_path]):
            yield view, imports


@contextmanager
def _hygiene_guard(root):
    """Apply the Rule 5 guard and licence exclusions inside the copied tree."""
    real_loads = tomllib.loads
    reuse_path = assert_no_holdout_access("REUSE.toml", root=root)
    reuse = reuse_path.read_text(encoding="utf-8") if reuse_path.is_file() else None

    def loads(text, *args, **kwargs):
        document = real_loads(text, *args, **kwargs)
        if text == reuse:
            # SPDX annotations for excluded inputs must not cause globbing
            # under those inputs, or be considered unmatched in this view.
            annotations = []
            for entry in document["annotations"]:
                paths = entry["path"]
                if isinstance(paths, str):
                    paths = (paths,)
                paths = [pattern for pattern in paths if not _forbidden(pattern)]
                if paths:
                    annotations.append({**entry, "path": paths})
            document["annotations"] = annotations
        return document

    with _holdout_scope() as guard, patch.object(tomllib, "loads", loads):
        try:
            yield guard
        finally:
            if guard["triggered"]:
                raise HoldoutGuardError(HOLDOUT_TRIGGER)


def _style_findings(path, relative, licence):
    contents = path.read_text(encoding="utf-8")
    findings = []
    lines = contents.splitlines()
    for number, line in enumerate(lines, 1):
        if len(line) > 120:
            findings.append(f"{relative}:{number}: exceeds 120 columns")
        if line != line.rstrip():
            findings.append(f"{relative}:{number}: trailing whitespace")
    try:
        holders, expressions = licence.file_statements(relative, contents)
    except ValueError as error:
        findings.append(str(error))
    else:
        tags = (licence.COPYRIGHT_TAG, licence.LICENCE_TAG)
        if licence.comment_delimiters(relative)[0] and not (holders and expressions):
            findings.append(f"{relative}: missing SPDX header")
        for number, line in enumerate(lines[4:licence.HEADER_LINES], 5):
            if any(tag + ":" in line for tag in tags):
                findings.append(f"{relative}:{number}: SPDX header must be within the first four lines")
    return findings


class _HygieneResult(unittest.TestResult):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def addError(self, test, error):
        super().addError(test, error)
        if self.guard["triggered"]:
            self.stop()


def _run_hygiene(root, changed, report, *, checkout):
    findings = []
    checks = {}
    skipped = []
    report.update(checked=True, passed=False, findings=findings, suites=checks, skipped=skipped)
    with _hygiene_guard(root) as guard:
        rules = _ignore_rules(root)
        privacy = importlib.import_module("tests.test_tree_privacy")
        licence = importlib.import_module("tests.test_licence_headers")
        for path in changed:
            relative = path.relative_to(root)
            if not path.is_file():
                findings.append(f"{relative}: changed file missing or not regular")
                continue
            try:
                findings.extend(_style_findings(path, relative, licence))
            except UnicodeDecodeError:
                findings.append(f"{relative}: changed file is not UTF-8 text")

        for directory, names, files in os.walk(root):
            folder = Path(directory)
            if folder == root:
                names[:] = [name for name in names if not name.startswith(".") and not (
                    name in licence.LOCAL_DIRS and _ignored(Path(name), rules, directory=True)
                )]
            for name in files:
                path = folder / name
                relative = path.relative_to(root)
                if "review" in relative.parts[:-1] and path.suffix.casefold() == ".md":
                    try:
                        licence.file_statements(relative, path.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeError) as error:
                        findings.append(str(error))
                    else:
                        findings.append(f"{relative}: stray review document")
                elif (path.suffix in {".pyc", ".pyo", ".log", ".tmp", ".swp", ".rej", ".orig", ".rejected"}
                      or name == "core" or name.endswith("~")) and not _ignored(relative, rules, directory=False):
                    findings.append(f"{relative}: unignored local artifact")

        names = [privacy.__name__, licence.__name__]
        if (root / _VOCABULARY_PATH).is_file():
            names.append(_VOCABULARY_SUITE)
        elif checkout:
            checks[_VOCABULARY_SUITE] = {"tests": 0, "passed": False}
            findings.append(f"{_VOCABULARY_PATH}: missing required vocabulary suite")
        else:
            checks[_VOCABULARY_SUITE] = {"status": "skipped_exported"}
        for name in names:
            source = assert_no_holdout_access(name.replace(".", "/") + ".py", root=root)
            if not source.is_file():
                # A minimal fixture tree may carry no test code of its own.
                if name == privacy.__name__:
                    problems, _ = privacy.privacy_scan(root)
                    findings.extend(problems)
                elif name == licence.__name__ and (root / "REUSE.toml").is_file():
                    try:
                        licence.validate(root)
                    except ValueError as error:
                        findings.append(str(error))
                continue
            suite = unittest.defaultTestLoader.loadTestsFromName(name)
            if name == _VOCABULARY_SUITE:
                from tests.run_tests import flatten

                selected = []
                for test in flatten(suite):
                    if test.id() == _VOCABULARY_EXCLUDED:
                        skipped.append({
                            "test": test.id(),
                            "reason": "Imports an excluded fit-tree geometry helper. "
                                      "Covered by make check-fast outside this probe.",
                        })
                    else:
                        selected.append(test)
                suite = unittest.TestSuite(selected)
            result = _HygieneResult(guard)
            suite.run(result)
            checks[name] = {"tests": result.testsRun, "passed": result.wasSuccessful() and not result.skipped}
            for test, trace in result.failures + result.errors:
                findings.append(f"{test.id()}: {trace.strip().splitlines()[-1]}")
            for test, reason in result.skipped:
                findings.append(f"{test.id()}: required hygiene test skipped ({reason})")
            for test in result.unexpectedSuccesses:
                findings.append(f"{test.id()}: expected failure unexpectedly passed")

    report.update(passed=not findings and all(suite.get("passed", True) for suite in checks.values()),
                  findings=sorted(set(findings)))


def _hygiene_child(arguments, *, checkout):
    root = Path.cwd()
    if (root / "tests/__init__.py").is_file():
        # A full checkout supplies its own suites and their imports. Only
        # minimal fixture trees need the bootstrap checkout's helpers.
        sys.path[:] = [entry for entry in sys.path if entry != str(ROOT)]
    sys.path.insert(0, str(root))
    report = {}
    try:
        changed = tuple(assert_no_holdout_access(path, root=root) for path in arguments)
        with redirect_stdout(sys.stderr):
            _run_hygiene(root, changed, report, checkout=checkout)
    except HoldoutGuardError:
        print(json.dumps({"status": HOLDOUT_TRIGGER, "hygiene": report}))
        return 2
    print(json.dumps(report))
    return 0


def _hygiene(root, changed, report):
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from tools.adversarial_probe import _hygiene_child; "
        "raise SystemExit(_hygiene_child(sys.argv[3:], checkout=sys.argv[2] == 'checkout'))"
    )
    # Check for the directory entry before filtering. A pruned symlink
    # in its place must still report an incomplete checkout.
    kind = "checkout" if os.path.lexists(root / _VOCABULARY_PATH.parents[1]) else "export"
    with hygiene_scope(root, changed) as (view, findings):
        relative = [str(path.relative_to(root)) for path in changed]
        result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, str(ROOT), kind, *relative],
                                cwd=view, stdout=subprocess.PIPE, text=True)
    if result.returncode == 2 and result.stdout:
        refusal = json.loads(result.stdout)
        if refusal.get("status") == HOLDOUT_TRIGGER:
            report.update(refusal["hygiene"])
            _reject_holdout()
    result.check_returncode()
    report.update(json.loads(result.stdout))
    if findings:
        report["findings"] = sorted(set(report["findings"] + findings))
        report["passed"] = False


def _run_cases(cases, jobs, report, imports):
    global _CASES, _CASE_IMPORTS
    _CASES, _CASE_IMPORTS = tuple(cases), imports
    status = 0
    try:
        with ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context("fork")) as pool:
            for case, (outcome, reproducer) in zip(_CASES, pool.map(_run_case, range(len(_CASES)))):
                if outcome == "holdout":
                    raise HoldoutGuardError(HOLDOUT_TRIGGER)
                if case.mutants:
                    report["mutations_run"] += 1
                    report["killed" if outcome == "pass" else "survived"] += 1
                if reproducer is not None:
                    report["reproducers"].append(reproducer)
                    status = max(status, 2 if outcome == "crash" else 1)
    finally:
        _CASES, _CASE_IMPORTS = (), nullcontext
    return status


def _write_report(path, report):
    data = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if path is None:
        print(data, end="")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _output_from_invalid_args(argv):
    output_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    output_parser.add_argument("--out", type=Path)
    try:
        args, _ = output_parser.parse_known_args(argv)
    except argparse.ArgumentError:
        return None
    return args.out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--targets", nargs="+", default=())
    parser.add_argument("--fixture", nargs="+", action="extend", default=[],
                        help="declare input paths for the holdout guard")
    parser.add_argument("--max-pairs", type=int, default=120)
    parser.add_argument("--changed-files", nargs="+", default=())
    parser.add_argument("--check-hygiene", action="store_true")
    argv = list(sys.argv[1:] if argv is None else argv)
    start = time.monotonic()
    report = dict(schema_version=1, mutations_run=0, killed=0, survived=0, reproducers=[],
                  hygiene={"checked": False}, holdout_guard={"status": "clean", "triggered": False})
    out = None
    exit_status = 2
    cwd = Path.cwd()
    original_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try:
            args = parser.parse_args(argv)
        except SystemExit as error:
            if error.code != 2:
                return error.code
            requested_out = _output_from_invalid_args(argv)
            if requested_out is not None:
                out = assert_no_holdout_access(requested_out, root=cwd)
            raise argparse.ArgumentError(None, "invalid command line") from error
        if args.out is not None:
            out = assert_no_holdout_access(args.out, root=cwd)
        for value in (args.root, *args.targets, *args.fixture, *args.changed_files):
            assert_no_holdout_access(value)
        root = assert_no_holdout_access(args.root, root=cwd)
        for name in args.fixture:
            _fixture_path(name, root)
        changed = tuple(assert_no_holdout_access(name, root=root) for name in args.changed_files)
        if any(not path.is_relative_to(root) for path in changed):
            raise ValueError("changed files must resolve within --root")
        if not root.is_dir() or not 1 <= args.jobs <= 64 or not 0 <= args.max_pairs <= sys.maxsize:
            raise ValueError("invalid root, job count, or pair limit")
        plans = [_plan_target(root, name) for name in args.targets]
        cases = [*_json_cases("core:json", core.load_json_bounded), *_boundary_cases(), *_identity_cases()]
        jobs = min(args.jobs, job_budget()) if "ZPDK45_JOBS" in os.environ else args.jobs
        scope = nullcontext((root, nullcontext))
        if plans:
            scope = _target_scope(root, [plan[0] for plan in plans], args.fixture)
        with scope as (view, imports):
            with imports(), _holdout_scope() as guard:
                try:
                    if plans:
                        specs = [_load_spec(root, view, plan) for plan in plans]
                        for name, spec in zip(args.targets, specs):
                            cases.extend(_target_cases(name, spec, args.max_pairs))
                            if spec.json_loader is not None:
                                contract = importlib.import_module("checks.contract_core")
                                cases.extend(_json_cases(name + ":json", spec.json_loader, contract))
                    else:
                        cases.extend(_target_cases("core", core_probe_spec(), args.max_pairs))
                finally:
                    if guard["triggered"]:
                        raise HoldoutGuardError(HOLDOUT_TRIGGER)
            exit_status = _run_cases(cases, min(jobs, len(cases)), report, imports)
        if args.check_hygiene:
            _hygiene(root, changed, report["hygiene"])
            if not report["hygiene"]["passed"]:
                exit_status = max(exit_status, 1)
    except HoldoutGuardError:
        report["holdout_guard"] = {"status": HOLDOUT_TRIGGER, "triggered": True}
        exit_status = 2
    except KeyboardInterrupt:
        raise
    except BaseException as error:
        report["error"] = type(error).__name__
        exit_status = 2
    finally:
        sys.dont_write_bytecode = original_bytecode

    report["wall_seconds"] = round(time.monotonic() - start, 6)
    try:
        _write_report(out, report)
    except OSError as error:
        print(f"could not write probe report ({type(error).__name__})", file=sys.stderr)
        return 2
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
