# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the finished 2.0 guide against captured release and replay evidence.

verify accepts a plain JSON-shaped dictionary, UTF-8 JSON bytes or JSON text.
The capture producer supplies installed file hashes, replay receipts, and
readbacks extracted from native tool output. Verification is offline and
does not run the guide's commands.
"""
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import hashlib
from itertools import takewhile
import json
import math
import posixpath
import re
import shlex
from urllib.parse import unquote, urlsplit


__all__ = ("GuideVerdict", "digest", "verify")

GUIDE = "docs/guide/"
INDEX = GUIDE + "README.md"
VERSIONS = GUIDE + "versions.md"
LIMITS = "docs/limits.md"
NOTES = "docs/release-notes.md"
STATUS = "docs/status.md"
SCOPE_PAGES = (INDEX, VERSIONS, NOTES, LIMITS)
REFERENCE_PAGES = {
    GUIDE + "reference/" + name + ".md"
    for name in ("devices", "models", "rules", "layers", "stack", "standard-cells", "io-cells")
}
MILESTONES = {
    "analog": ("1.4", "LDO"),
    "digital": ("1.5", "Digital and SRAM"),
    "ring": ("1.6–1.7", "Ring and converter"),
    "die": ("2.0", "Integrated die"),
}
DIAGNOSTICS = ("invalid-description", "physical-mismatch", "missing-or-stale-extraction")
DIAGNOSTIC_TOOLS = {
    "invalid-description": {"zpdk45_top", "zpdk45_flow", "zpdk45_drc", "zpdk45_pex"},
    "physical-mismatch": {"zpdk45_lvs", "zpdk45_drc", "zpdk45_top"},
    "missing-or-stale-extraction": {"zpdk45_pex"},
}
DIAGNOSTIC_INPUTS = {
    "zpdk45_drc": ({"--layout"},),
    "zpdk45_flow": ({"--verilog"}, {"--sdc"}),
    "zpdk45_lvs": ({"--layout"}, {"--reference", "--netlist", "--mixed-netlist", "--routed-netlist"}),
    "zpdk45_pex": ({"--layout"}, {"--design"}),
}
REQUIRED_ARTIFACTS = {
    "analog": {"drc", "lvs", "rc", "netlist", "waveform"},
    "digital": {"drc", "lvs", "rc", "timing", "waveform", "netlist", "report"},
    "ring": {"drc", "lvs", "rc", "waveform"},
    "die": {"drc", "lvs", "rc", "timing", "bench", "layout", "waveform"},
}
ARTIFACT_KINDS = set.union(*REQUIRED_ARTIFACTS.values()) | {"power", "report"}
MAX_BYTES = 16 * 1024 * 1024
MAX_PAGE = 1024 * 1024
MAX_SHELL_STATEMENT = 16 * 1024
MAX_NODES = 200_000
MAX_DEPTH = 48
MAX_INT_BITS = 256
SHA256 = re.compile(r"[0-9a-f]{64}")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,159}")
PORT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[0-9]+\])?")
LABEL = re.compile(r"[a-z][a-z0-9-]{0,79}")
VERSION = re.compile(r"1\.(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2}))?")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
INTEGER = re.compile(r"[0-9]{1,24}")
LOAD = re.compile(rf"{NUMBER.pattern}\s*(?:[fpnumµμ]?[FAV]|[kM]?(?:Ω|ohm))\b")
POWER_LABEL = re.compile(r"\bpower\b", re.I)
FENCE_OPEN = re.compile(r"(?P<fence>(?P<marker>[`~])(?P=marker){2,})(?!(?P=marker))(?P<info>[^\n]*)")
FENCE = re.compile(
    r"^ {0,3}" + FENCE_OPEN.pattern + r"\n(?P<body>.*?)(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*(?=\n|\Z)|\Z)",
    re.M | re.S,
)
MARKER = re.compile(r"^<!-- guide: ([a-z][a-z0-9-]*) -->$", re.M)
MARKDOWN_LINK = re.compile(
    r"(?<![!\\])(?P<image>!)?\[(?P<label>(?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]"
    r"""(?:(?P<inline>\(\s*(?:(?:<(?P<angle>[^<>\n]*)>|(?P<bare>(?:[^\s<>()]|\([^\s()]+\))+))"""
    r"""(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*)?\))|\[(?P<ref>[^\]\n]*)\])?"""
)
LINK_DEFINITION = re.compile(
    r"^ {0,3}\[(?P<label>[^\]\n]+)\]:[ \t]*(?:<(?P<angle>[^<>\n]*)>|(?P<bare>[^\s<>]+))"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*$""", re.M
)
LINK_BLOCK_END = re.compile(
    r" {0,3}(?:(?:#{1,6}(?:[ \t]+.*)?|=+)[ \t]*|(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})"
)
LIST_MARKER = re.compile(r"(?P<marker>[-+*]|[0-9]{1,9}[.)])(?: +|\Z)")
ANCHOR = re.compile(r"""(?<!\\)<(?:[a-z][\w-]*\b[^<>]*?\s+id|a\b[^<>]*?\s+name)\s*=\s*["']([^"']+)["']""", re.I)
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$|^([^\n]+)\n {0,3}(?:=+|-+)[ \t]*$", re.M)
HIDE = re.compile(r"<!--.*?-->|(?<![\\`])(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)", re.S)
PRIVATE = re.compile(
    r"(?<![\w/$.}])/[a-z0-9_.-]+(?:/|(?=[`'\"]))"
    r"|(?<![\w/])~/|\b[A-Z]:[\\/]|\btask\s+(?:(?:no\.|number)\s*)?(?:#\s*)?\d+\b|\bW-\d+\b"
    r"|\b(?:d[e]v|reviews?|logs)/|\bdocs/decisions\.md\b"
    r"|\b(?:internal|private)[ -](?:repo(?:sitory)?|review)\b"
    r"|\b(?:issue|pull request|pr)\s*#?\d+\b|/(?:issues|pull)/\d+\b",
    re.I,
)
HOST_PATTERN = re.compile(
    r"(?<![\w.-])(?:localhost|(?:[\w-]+\.)+(?:internal|local|localdomain|lan|corp|intranet|home\.arpa))\b"
    r"|\b(?:ssh|scp)\s+\S+|\bhost(?:name)?\s*[=:]\s*\S+|(?:https?|ssh|git|ftp)://[^/\s>]+"
    r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}\b"
    r"|(?<![\w.-])(?:[a-z0-9-]+\.)+(?:com|org|net|edu|gov|example|test|invalid)(?![\w.-])",
    re.I,
)
PUBLIC_COMMANDS = frozenset("""
    cat cd command cp cut diff echo env export find grep head iverilog klayout less ls make mkdir mv
    ngspice openroad podman printf pwd python python3 readlink realpath rm sed set shift sort source
    sta tail tee test touch tr unset verilator vvp wc xschem yosys zpdk45_drc zpdk45_fill zpdk45_flow
    zpdk45_lvs zpdk45_pex zpdk45_top
""".split())
PUBLIC_PYTHON = frozenset({
    "generators.digital.librelane.flow", "examples.analog.layout.build", "examples/mixed/converter/simulate.py",
    "generators.digital.librelane.install",
    *(f"tools/zpdk45_{name}.py" for name in ("drc", "fill", "flow", "lvs", "pex", "top")),
})
PYTHON_COMMANDS = {"python", "python3", "$TOOLS_PREFIX/bin/python", "build/librelane-venv/bin/python"}
SHELL_KEYWORDS = {"if", "elif", "then", "else", "fi", "while", "until", "do", "done", "{", "}", "!"}
SHELL_BREAKS = {";", "&&", "||", "|", "&", "("}
SHELL_SUBSTITUTION = re.compile(r"(?<!\\)\$\(([^()]*)\)|(?<!\\)`([^`\n]+)(?<!\\)`")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
TABLE_HEADER = "| Readback | Value | Unit | Conditions | Artifact |"
TABLE_DIVIDER = re.compile(r"\|(?:\s*:?-{3,}:?\s*\|){5}")
STATUS_HEADER = "| Covers | Result | Wall seconds | Key numbers |"
STATUS_DIVIDER = re.compile(r"\|(?:[ \t]*:?-{3,}:?[ \t]*\|){4}")
NON_PROMISES = {
    "PLL": "No validated PLL is provided.",
    "Vertical PNP": "No validated vertical PNP is provided.",
    "LibreLane hard macros": "No supported hard macro flow is provided.",
}
LIMIT_LINES = {
    "Predictive scope": r"Predictive[ -]only\b",
    "Warnings": r"(?=.*\bdensity\b)(?=.*\btclreadline\b)(?=.*\bOUTLINE\b)",
    "Extraction leaves out": (
        r"(?=.*\bfill capacitance\b)(?=.*\bsubstrate coupling\b)(?=.*\binductance\b)"
        r"(?=.*\bfrequency dependence\b)"
    ),
    "IO qualification": r"No qualification\b(?=.*\b(?:ESD|electrostatic discharge)\b)"
                        r"(?=.*\blatch-up\b)(?=.*\bbonding\b)(?=.*\bprobing\b)(?=.*\bbumps\b)",
    **{label: re.escape(statement) + r"\Z" for label, statement in NON_PROMISES.items()},
}


@dataclass(frozen=True)
class GuideVerdict:
    """Status 0 passes, 1 identifies a guide defect and 2 refuses evidence."""

    status: int
    findings: tuple[str, ...] = ()


class _Invalid(ValueError):
    """Evidence cannot support a content verdict."""


def digest(value):
    """Hash UTF-8 text verbatim, or canonical compact JSON for a record."""
    if type(value) is not str:
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require(ok, message):
    if not ok:
        raise _Invalid(message)


def _json_object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON key")
    return result


def _json_int(text):
    _require(len(text) <= 79, "oversized integer")
    return int(text)


def _reject_constant(_):
    raise _Invalid("non-finite JSON number")


def _decode(bundle):
    if type(bundle) in (str, bytes):
        _require(len(bundle) <= MAX_BYTES, "oversized JSON evidence")
        raw = bundle.encode("utf-8") if type(bundle) is str else bundle
        _require(len(raw) <= MAX_BYTES, "oversized JSON evidence")
        bundle = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object,
                            parse_int=_json_int, parse_constant=_reject_constant)
    # Bound traversal and accept only ordinary JSON values before schema code,
    # including for direct dictionary input with cycles or custom objects.
    pending = [(bundle, 0)]
    nodes = size = 0
    while pending:
        value, depth = pending.pop()
        nodes += 1
        _require(depth <= MAX_DEPTH and nodes <= MAX_NODES, "evidence nesting or size exceeds the limit")
        kind = type(value)
        if kind is str:
            _require(len(value) <= MAX_BYTES, "oversized evidence text")
            size += len(value.encode("utf-8"))
            _require(size <= MAX_BYTES, "oversized evidence text")
        elif kind is int:
            _require(value.bit_length() <= MAX_INT_BITS, "oversized integer")
        elif kind is float:
            _require(math.isfinite(value), "non-finite number")
        elif kind is dict:
            _require(len(value) * 2 + len(pending) + nodes <= MAX_NODES, "oversized evidence mapping")
            _require(all(type(key) is str for key in value), "evidence keys must be strings")
            for key, item in sorted(value.items(), reverse=True):
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif kind is list:
            _require(len(value) + len(pending) + nodes <= MAX_NODES, "oversized evidence list")
            pending.extend((item, depth + 1) for item in value)
        else:
            _require(value is None or kind is bool, "evidence contains an unsupported object")
    return bundle


def _record(value, keys, name):
    _require(type(value) is dict and value.keys() == set(keys.split()), f"{name}: invalid record")
    return value


def _map(value, name, *, required=False):
    _require(type(value) is dict and (value or not required), f"{name}: invalid mapping")
    return value


def _text(value):
    return type(value) is str and bool(value.strip())


def _cell(value):
    return _text(value) and len(value) <= 1024 and not any(c in value for c in "|\r\n`")


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _path(value):
    return (_matches(IDENTIFIER, value) and not value.endswith("/")
            and all(part not in ("", ".", "..") for part in value.split("/")))


def _guide_page(path):
    return path.startswith(GUIDE) and path.endswith(".md")


def _hashes(value, name, *, key=_path, required=True):
    for path, sha in sorted(_map(value, name, required=required).items()):
        _require(key(path) and _matches(SHA256, sha), f"{name}: invalid identity")


def _pages(value, name):
    for path, markdown in sorted(_map(value, name, required=True).items()):
        _require(_path(path) and path.endswith(".md") and type(markdown) is str and len(markdown) <= MAX_PAGE,
                 f"{name}: invalid page")


def _kit(kit):
    _record(kit, "name release views macros", "kit")
    _require(_matches(LABEL, kit["name"]) and kit["release"] == "2.0", "invalid kit selection")
    _hashes(kit["views"], "kit views")
    _require("tech/kit.json" in kit["views"], "missing installed kit identity")
    for name, macro in sorted(_map(kit["macros"], "macro inventory", required=True).items()):
        _require(_matches(IDENTIFIER, name) and "/" not in name, "invalid macro name")
        _record(macro, "ports views", "macro")
        ports = macro["ports"]
        _require(type(ports) is list and ports and all(_matches(PORT, p) for p in ports), "invalid macro port order")
        _require(len(set(ports)) == len(ports), "duplicate macro port")
        _hashes(macro["views"], "macro views")
        _require({".gds", ".lef", ".cdl"} <= {posixpath.splitext(path)[1] for path in macro["views"]},
                 "missing required macro view")
        _require(macro["views"].items() <= kit["views"].items(), "macro inventory disagrees with installed views")


def _catalog(snapshot, release):
    _record(snapshot, "checkout release pages files references check_inputs status", "release snapshot")
    _require(_path(snapshot["checkout"]) and snapshot["release"] == release, "wrong release snapshot")
    _pages(snapshot["pages"], "checkout pages")
    _hashes(snapshot["files"], "checkout files", required=False)
    _require(not snapshot["files"].keys() & snapshot["pages"].keys(), "duplicate checkout file")
    _require(not any(path.endswith(".md") for path in snapshot["files"]), "Markdown target needs its page text")

    ref = _record(snapshot["references"], "inputs input_digest pages output_digest", "reference producer")
    _hashes(ref["inputs"], "reference producer inputs")
    _pages(ref["pages"], "reference producer pages")
    _require(ref["inputs"].items() <= snapshot["files"].items() and
             ref["input_digest"] == digest({"release": release, "files": ref["inputs"]}),
             "stale reference producer inputs")
    _require(REFERENCE_PAGES <= ref["pages"].keys() and
             all(path.startswith(GUIDE + "reference/") for path in ref["pages"]) and
             ref["output_digest"] == digest(ref["pages"]), "invalid reference producer output")

    checks = snapshot["check_inputs"]
    _hashes(checks, "selected check inputs", required=False)
    _require("guide" in checks, f"release {release} needs its own guide check input")
    status = _record(snapshot["status"], "release inputs page_digest results", "status publication")
    _hashes(status["inputs"], "published check inputs")
    _require(status["release"] == release and status["inputs"] == checks and
             _matches(SHA256, status["page_digest"]), "status publication belongs to different release or inputs")
    results = _map(status["results"], "registered status results")
    _require(results.keys() == checks.keys() and all(_status_row(row) for row in results.values()),
             f"release {release}: invalid registered status results")


def _artifact_hashes(refs, artifacts, name, *, required=True):
    _hashes(refs, name, required=required)
    for path, sha in sorted(refs.items()):
        _require(artifacts.get(path) == sha, f"{name}: missing or stale artifact {path}")


def _artifacts(records):
    hashes = {}
    for path, artifact in sorted(_map(records, "artifacts", required=True).items()):
        _record(artifact, "kind data readbacks", "artifact")
        _require(_path(path) and _text(artifact["data"]) and _text(artifact["kind"]) and
                 artifact["kind"] in ARTIFACT_KINDS, "invalid artifact")
        for label, reading in sorted(_map(artifact["readbacks"], "artifact readbacks").items()):
            _require(_cell(label), "invalid readback label")
            _record(reading, "value unit conditions", "readback")
            _require(_cell(reading["value"]) and _cell(reading["unit"]), "invalid readback value or unit")
            rule = _readback_rule(label, artifact["kind"])
            if rule and (pattern := rule[2]) is not None:
                _require(_matches(pattern, reading["value"]), f"{label}: malformed artifact value")
            for key, value in _map(reading["conditions"], "readback conditions", required=True).items():
                _require(_matches(LABEL, key) and _cell(value) and ";" not in value, "invalid sampling condition")
            if label in {"Netlist identity", "RC input", "Bench input"}:
                _require(reading["value"] == digest(artifact["data"]), f"{label}: stale artifact identity")
        hashes[path] = digest(artifact)
    return hashes


def _commands(records):
    _require(type(records) is list and records, "missing public replay commands")
    result = {}
    for record in records:
        _record(record, "label script_digest exit_code", "command replay")
        label = record["label"]
        _require(_matches(LABEL, label) and label not in result and label not in DIAGNOSTICS
                 and _matches(SHA256, record["script_digest"]), "invalid replay command")
        _require(type(record["exit_code"]) is int and record["exit_code"] == 0, f"unsuccessful replay: {label}")
        result[label] = record["script_digest"]
    return result


def _relocation(relocation, kit_digest, checkouts, commands):
    _record(relocation, "checkout intended_kit kit_digest probes", "relocation")
    relocated = relocation["checkout"]
    intended = relocation["intended_kit"]
    _require(_path(relocated) and _path(intended) and relocated not in checkouts and
             not intended.startswith(relocated + "/") and not relocated.startswith(intended + "/") and
             intended != relocated and relocation["kit_digest"] == kit_digest, "invalid relocated installation")
    _require(all(intended != checkout and not intended.startswith(checkout + "/") for checkout in checkouts),
             "intended relocated kit lies inside a release checkout")
    probes = _map(relocation["probes"], "relocation probes")
    _require(probes.keys() == commands.keys(), "missing relocation probe")
    for chapter, probe in sorted(probes.items()):
        _record(probe, "label present removed", "relocation probe")
        label = probe["label"]
        _require(_matches(LABEL, label) and label in commands[chapter], "relocation did not reuse a public command")
        for state in ("present", "removed"):
            result = _record(probe[state], "script_digest exit_code requested_kit kit_present resolved_kit reason",
                             "relocation result")
            _require(result["script_digest"] == commands[chapter][label] and type(result["exit_code"]) is int,
                     "relocation ran a different command")
            _require(result["requested_kit"] == intended and result["kit_present"] is (state == "present"),
                     "relocation did not probe the intended kit before and after removal")
        present, removed = probe["present"], probe["removed"]
        _require(present["exit_code"] == 0 and present["resolved_kit"] == intended and
                 present["reason"] == "ok", "relocated replay did not use the intended kit")
        _require(removed["exit_code"] == 2 and removed["resolved_kit"] is None and
                 removed["reason"] == "missing-kit", "removed kit did not produce a clean refusal")


def _evidence(bundle):
    _record(bundle, "previous_release selected installed tool_lock guide_since current previous "
                    "chapters artifacts exits relocation", "bundle")
    previous_release = bundle["previous_release"]
    _require(_matches(VERSION, previous_release) and _matches(SHA256, bundle["tool_lock"]),
             "invalid release or tool lock")
    selected = bundle["selected"]
    installed = bundle["installed"]
    _kit(selected)
    _kit(installed)
    _require(selected["name"] == installed["name"] and selected["views"].items() <= installed["views"].items() and
             selected["macros"].items() <= installed["macros"].items(), "selected kit or macro view is unavailable")
    kit_digest = digest(selected)

    current, previous = bundle["current"], bundle["previous"]
    _catalog(current, "2.0")
    _catalog(previous, previous_release)
    _require(current["files"].get("env/tools.lock.json") == bundle["tool_lock"], "stale guide tool lock")
    _require(current["checkout"] != previous["checkout"] and
             current["check_inputs"]["guide"] != previous["check_inputs"]["guide"],
             "previous release needs an independent checkout and guide status")
    _require(current["status"]["page_digest"] != previous["status"]["page_digest"],
             "previous release inherited the current status publication")
    for path, release in sorted(_map(bundle["guide_since"], "guide page inventory", required=True).items()):
        _require(_path(path) and _guide_page(path) and (release == "2.0" or _matches(VERSION, release)),
                 "invalid guide page inventory")

    hashes = _artifacts(bundle["artifacts"])
    exits = _map(bundle["exits"], "registered exits")
    for name, exit_record in sorted(exits.items()):
        _record(exit_record, "release input_digest tool_lock exit_code artifacts", "release exit")
        _require(_path(name) and name in current["check_inputs"] and exit_record["release"] == "2.0" and
                 exit_record["input_digest"] == current["check_inputs"][name] and
                 exit_record["tool_lock"] == bundle["tool_lock"], "unregistered or stale release exit")
        _require(type(exit_record["exit_code"]) is int and exit_record["exit_code"] == 0, "unsuccessful release exit")
        for path, receipt in sorted(_map(exit_record["artifacts"], "release exit artifacts", required=True).items()):
            _record(receipt, "digest command script_digest", "release exit artifact")
            _require(_path(path) and hashes.get(path) == receipt["digest"] and _matches(SHA256, receipt["digest"]),
                     f"release exit: missing or stale artifact {path}")
            _require(_matches(LABEL, receipt["command"]) and receipt["command"] not in DIAGNOSTICS and
                     _matches(SHA256, receipt["script_digest"]), "invalid release exit artifact invocation")

    chapters = _map(bundle["chapters"], "chapter runs")
    # A missing printed chapter is a content finding. Its run is still required.
    _require(chapters.keys() == MILESTONES.keys(), "incomplete chapter replay evidence")
    commands, paths = {}, set()
    bound = {}
    for chapter in MILESTONES:
        run = chapters[chapter]
        _record(run, "page inputs input_digest tool_lock commands artifacts shared macro", "chapter run")
        page = run["page"]
        _require(_path(page) and _guide_page(page) and page not in paths and page not in {INDEX, VERSIONS}
                 and not page.startswith(GUIDE + "reference/"), "invalid or duplicate chapter page")
        paths.add(page)
        _hashes(run["inputs"], "chapter inputs")
        if chapter in ("digital", "die"):
            _require(_matches(IDENTIFIER, run["macro"]) and run["macro"] in selected["macros"],
                     "missing selected macro before replay")
        else:
            _require(run["macro"] is None, "unexpected macro selection")
        expected = digest({"files": run["inputs"], "kit": kit_digest, "macro": run["macro"]})
        _require(run["input_digest"] == expected and run["tool_lock"] == bundle["tool_lock"],
                 "stale guide replay inputs or tools")
        commands[chapter] = _commands(run["commands"])
        _artifact_hashes(run["artifacts"], hashes, "guide replay", required=False)
        shared = _map(run["shared"], "shared measurements")
        _require(not run["artifacts"].keys() & shared.keys(), "ambiguous artifact source")
        for path, receipt in sorted(shared.items()):
            _record(receipt, "exit command script_digest", "shared measurement")
            name, label = receipt["exit"], receipt["command"]
            _require(_path(name) and name in exits and _path(path) and path in exits[name]["artifacts"],
                     "shared measurement has no registered artifact")
            registered = exits[name]
            _require(registered["input_digest"] == expected and registered["tool_lock"] == run["tool_lock"],
                     "shared measurement uses different inputs or tools")
            producer = registered["artifacts"][path]
            _require(label == producer["command"] and receipt["script_digest"] == producer["script_digest"],
                     "shared measurement differs from its producing invocation")
            _require(commands[chapter].get(label) == producer["script_digest"],
                     "shared measurement producing invocation was not replayed")
        bound[chapter] = run["artifacts"].keys() | shared.keys()
        chapter_artifacts = {path: bundle["artifacts"][path] for path in sorted(bound[chapter])}
        kinds = {artifact["kind"] for artifact in chapter_artifacts.values()}
        _require(REQUIRED_ARTIFACTS[chapter] <= kinds, f"{chapter}: required replay artifacts are missing")
        if chapter == "digital":
            missing = selected["macros"][run["macro"]]["views"].keys() - run["inputs"].keys()
            if missing:
                raise _Invalid(f"{chapter}: missing selected macro replay input {min(missing)}")
        for path, sha in sorted(run["inputs"].items()):
            if path in selected["views"] or path in installed["views"]:
                _require(selected["views"].get(path) == installed["views"].get(path) == sha,
                         f"{chapter}: replay input differs from selected or installed view {path}")
                continue
            if path in chapter_artifacts:
                captured = digest(chapter_artifacts[path]["data"])
            else:
                captured = current["files"].get(path)
            _require(sha == captured, f"{chapter}: missing or stale replay input {path}")
        for path, artifact in chapter_artifacts.items():
            for label in ("RC input", "Bench input"):
                if reading := artifact["readbacks"].get(label):
                    _require(reading["conditions"].get("file") == path and run["inputs"].get(path) == reading["value"],
                             f"{chapter}: {label} differs from replay input")
        _captured_readbacks(bundle, chapter, run, chapter_artifacts)
    _require(set(hashes) == set.union(*bound.values(), *(set(record["artifacts"]) for record in exits.values())),
             "artifact without a replay or exit binding")
    _relocation(bundle["relocation"], kit_digest, (current["checkout"], previous["checkout"]), commands)
    return commands, bound


# Each rule names the source kind, allowed display units, value format and
# required sampling fields. An em dash marks a categorical readback.
FIELDS = {
    "Netlist identity": ("netlist", "—", SHA256, "design"),
    "Local output voltage": ("waveform", "V mV", NUMBER, "node load sample"),
    "Settling time": ("waveform", "s ms µs ns ps", NUMBER, "load step band"),
    "Preserved macro": ("netlist", "—", None, "instance"),
    "Macro port order": ("netlist", "—", None, "instance"),
    "Clock slew": ("timing", "ns ps", NUMBER, "clock corner"),
    "Clock load": ("timing", "pF fF", NUMBER, "clock corner"),
    "Timing path": ("timing", "—", None, "corner analysis"),
    "Stored word": ("waveform", "word", None, "address sample"),
    "Scan flow": ("report", "—", None, "cell"),
    "Power": ("power", "W mW µW nW pW", NUMBER, "activity sample"),
    "Named plate": ("waveform", "—", None, "domain"),
    "Plate voltage": ("waveform", "V mV", NUMBER, "plate load sample"),
    "Crossing direction": ("waveform", "—", re.compile(r"rising|falling"), "plate threshold"),
    "Converter code": ("waveform", "code", INTEGER, "pad load sample"),
    "Converter completion edge": ("waveform", "edge", INTEGER, "pad load clock"),
    "Die width": ("layout", "µm mm", NUMBER, "boundary"),
    "Die height": ("layout", "µm mm", NUMBER, "boundary"),
    "Kit identity": ("layout", "—", None, "selection"),
    "Independent LVS": ("lvs", "—", re.compile(r"match|mismatch"), "reference"),
    "Density warnings": ("drc", "warnings", INTEGER, "rules"),
    "RC input": ("rc", "—", SHA256, "file"),
    "Bench input": ("bench", "—", SHA256, "file"),
    "Regulated voltage": ("waveform", "V mV", NUMBER, "pad load sample"),
    "SRAM pad readback": ("waveform", "word", None, "pads address sample"),
    "IO ring voltage": ("waveform", "V mV", NUMBER, "pad nominal sample"),
    "Level shifter output": ("waveform", "V mV", NUMBER, "pad direction load sample"),
}
REQUIRED_FIELDS = {
    "analog": ("Netlist identity", "Local output voltage", "Settling time"),
    "digital": ("Preserved macro", "Macro port order", "Clock slew", "Clock load",
                "Timing path", "Stored word", "Scan flow"),
    "ring": ("Named plate", "Plate voltage", "Crossing direction", "Converter code", "Converter completion edge"),
    "die": ("Die width", "Die height", "Kit identity", "Independent LVS", "Density warnings",
            "RC input", "Bench input", "Regulated voltage", "Converter code",
            "Converter completion edge", "SRAM pad readback", "IO ring voltage", "Level shifter output"),
}
SHELL_LANGUAGES = {"sh", "bash", "shell", "console"}
HEREDOC_TOKEN = re.compile(
    r"""(?<!<)<<(?P<strip>-?)(?!<)[ \t]*(?:'(?P<single>[^'\n]+)'|"(?P<double>[^"\n]+)"|"""
    r"""\\?(?P<bare>[A-Za-z_][\w-]*))(?=$|[\s;&|()<>])"""
    r"""|'[^']*'|"(?:[^"\\]|\\.)*"|`[^`]*`|\\.|(?<![^\s;&|()<>])\#[^\n]*""", re.S
)
FUNCTION = re.compile(r"([a-zA-Z_]\w*)\s*\(\)\s*[{(]")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
INLINE_COMMAND = re.compile(r"`((?:python3?|bash|source)\s+[^\n`]+)`")


def _readback_rule(label, kind):
    if label in FIELDS:
        return FIELDS[label]
    if kind == "power" or POWER_LABEL.search(label):
        return FIELDS["Power"]


def _without_code_blocks(markdown):
    lines = markdown.split("\n")
    list_indents = []
    fence = ""
    in_comment = False
    # Indented code can start at a block boundary or continue another code line.
    can_start_code = True
    for index, original in enumerate(lines):
        line = original.expandtabs(4)
        if not line.strip():
            can_start_code = True
            continue
        indent = len(line) - len(line.lstrip(" "))
        while list_indents and indent < list_indents[-1]:
            list_indents.pop()
            fence = ""
            in_comment = False
            can_start_code = True
        content_indent = list_indents[-1] if list_indents else 0
        if in_comment:
            in_comment = "-->" not in line
            continue
        if fence:
            if indent < content_indent + 4 and line.startswith(fence, indent):
                if not line[indent:].rstrip(" ").strip(fence[0]):
                    fence = ""
            lines[index] = ""
            continue
        if indent >= content_indent + 4:
            if can_start_code:
                lines[index] = ""
            continue
        if LINK_BLOCK_END.fullmatch(line, content_indent):
            can_start_code = True
            continue
        if marker := LIST_MARKER.match(line, indent):
            padding = marker.end() - marker.end("marker")
            # Excess padding leaves one space for the marker and the rest for code.
            content_indent = marker.end("marker") + (padding if 1 <= padding <= 4 else 1)
            list_indents.append(content_indent)
            indent = marker.end()
            can_start_code = True
            if indent >= content_indent + 4:
                lines[index] = ""
                continue
            if indent == len(line):
                continue
        if line.startswith("<!--", indent):
            in_comment = "-->" not in line[indent + 4:]
            can_start_code = True
            continue
        if opener := FENCE_OPEN.match(line, indent):
            fence = opener["fence"]
            lines[index] = ""
        can_start_code = bool(fence)
    return "\n".join(lines)


def _without_code(markdown):
    return HIDE.sub(lambda match: " " + "\n" * match[0].count("\n"), _without_code_blocks(markdown))


def _reference_label(label):
    return " ".join(label.split()).casefold()


def _markdown_destinations(text, *, include_images=False):
    definitions = {}
    body, start = [], 0
    for match in LINK_DEFINITION.finditer(text):
        previous_end = match.start() - 1
        previous_line = text[text.rfind("\n", 0, previous_end) + 1:previous_end] if previous_end >= 0 else ""
        if previous_end != start and previous_line.strip() and not LINK_BLOCK_END.fullmatch(previous_line):
            continue
        definitions.setdefault(_reference_label(match["label"]), match["angle"] or match["bare"] or "")
        body.append(text[start:match.start()])
        start = match.end()
    body.append(text[start:])
    for match in MARKDOWN_LINK.finditer("".join(body)):
        if match["image"] and not include_images:
            continue
        if match["inline"] is not None:
            yield match["angle"] or match["bare"] or ""
        elif (destination := definitions.get(_reference_label(match["ref"] or match["label"]))) is not None:
            yield destination


def _destinations(markdown):
    text = _without_code(markdown)
    yield from _markdown_destinations(text, include_images=True)
    yield from re.findall(r"""<a\b[^<>]*?\shref\s*=\s*["']([^"']+)["']""", text, re.I)


def _anchors(markdown):
    text = HTML_COMMENT.sub("", _without_code_blocks(markdown))
    found, suffixes = set(), {}
    for fields in HEADING.findall(text):
        heading = MARKDOWN_LINK.sub(lambda match: match["label"], next(field for field in fields if field))
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        candidate, suffix = slug, suffixes.get(slug, 1)
        while candidate in found:
            candidate = f"{slug}-{suffix}"
            suffix += 1
        suffixes[slug] = suffix
        found.add(candidate)
    return found | set(ANCHOR.findall(_without_code(markdown)))


def _local_link(source, destination):
    try:
        parts = urlsplit(destination)
    except ValueError:
        return "", ""
    if parts.scheme or parts.netloc:
        return None
    path = unquote(parts.path)
    if not path:
        target = source
    elif path.startswith("/") or "\\" in path:
        return "", ""
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    return target, unquote(parts.fragment)


def _broken_links(snapshot):
    pages = snapshot["pages"]
    files = pages.keys() | snapshot["files"].keys()
    directories = {"."}
    for path in files:
        parts = path.split("/")
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
    anchors = {path: _anchors(page) for path, page in pages.items()}
    for source, markdown in sorted(pages.items()):
        if not (_guide_page(source) or source in (*SCOPE_PAGES, STATUS)):
            continue
        for destination in _destinations(markdown):
            local = _local_link(source, destination)
            if local is None:
                continue
            target, anchor = local
            if target in directories and not anchor:
                continue
            if target not in files and target in directories:
                target = posixpath.join(target, "README.md").removeprefix("./")
            if target not in files or (anchor and anchor not in anchors.get(target, ())):
                yield f"{source}: broken link {destination}"


def _shell_blocks(markdown):
    for match in FENCE.finditer(markdown):
        if match["info"].strip() in SHELL_LANGUAGES:
            yield match


def _marked_blocks(page):
    for fence in _shell_blocks(page):
        end = fence.start() - 1
        start = page.rfind("\n", 0, end) + 1
        marker = MARKER.fullmatch(page, start, end)
        yield marker[1] if marker else "", fence["body"]


def _shell_statements(script):
    partial = ""
    pending = []
    for line in script.splitlines():
        if pending:
            delimiter, strip_tabs = pending[0]
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                pending.pop(0)
            continue
        line = line.lstrip()
        partial += line.removeprefix("$ ") + "\n"
        if len(partial) > MAX_SHELL_STATEMENT:
            yield None
            return
        if re.search(r"(?<!\\)(?:\\\\)*\\\n\Z", partial):
            partial = partial[:-2] + " "
            continue
        try:
            _shell_words(partial)
        except ValueError:
            continue
        yield partial
        for match in HEREDOC_TOKEN.finditer(partial):
            if delimiter := match["single"] or match["double"] or match["bare"]:
                pending.append((delimiter, bool(match["strip"])))
        partial = ""
    if pending:
        yield None
    if partial:
        yield partial


def _shell_words(line):
    parser = shlex.shlex(line, posix=True, punctuation_chars=";&|()<>")
    parser.whitespace_split = True
    return list(parser)


def _command_names(words):
    start = True
    for index, word in enumerate(words):
        if word in SHELL_BREAKS:
            start = True
        elif word in {")", "(("} or (start and word == "for"):
            start = False
        elif start and word in SHELL_KEYWORDS:
            continue
        elif start and not ASSIGNMENT.match(word):
            if word in {"command", "env"} and words[index + 1:index + 2] not in (["-v"], ["-V"]):
                continue
            start = False
            yield word, words[index + 1:]


def _public_script(script, local):
    public = PUBLIC_COMMANDS | PYTHON_COMMANDS | local | {"[", "[[", "awk", "exit", "return", "bash", "mktemp", "trap"}
    for line in _shell_statements(script):
        if line is None:
            return False
        if line.startswith("#"):
            continue
        line = FUNCTION.sub("", line, count=1) if FUNCTION.match(line) else line
        line = re.sub(r"\$\(\([^()]*\)\)", "arithmetic", line)
        substitutions = [first or second for first, second in SHELL_SUBSTITUTION.findall(line)]
        cleaned = SHELL_SUBSTITUTION.sub("substitution", line)
        cleaned = re.sub(r"\$\{[^{}]*\}", "expansion", cleaned)
        try:
            for part in [cleaned, *substitutions]:
                for command, args in _command_names(_shell_words(part)):
                    if command not in public:
                        return False
                    if command in PYTHON_COMMANDS:
                        target = next((arg for arg in args if arg == "-" or not arg.startswith("-")), "")
                        if target not in PUBLIC_PYTHON | {"-"}:
                            return False
                    if command == "bash" and args[:1] != ["$out/measure.sh"]:
                        return False
                    if command == "source" and args[:1] != ["build/librelane-venv/bin/activate"]:
                        return False
                    if (command == "trap" and args and not args[0].startswith("-")
                            and not _public_script(args[0], local)):
                        return False
        except ValueError:
            return False
    return True


def _diagnostic_script(label, script):
    for line in _shell_statements(script):
        if line is None:
            return False
        try:
            words = _shell_words(line)
        except ValueError:
            return False
        for command, args in _command_names(words):
            args = list(takewhile(lambda arg: arg not in SHELL_BREAKS | {")", ";;"}, args))
            target = command
            if command in PYTHON_COMMANDS and args:
                target, *args = args
            name = posixpath.basename(target).removesuffix(".py")
            if name in DIAGNOSTIC_TOOLS[label] and _diagnostic_inputs(name, args):
                return True
    return False


def _diagnostic_inputs(name, args):
    if {"-h", "--help", "--version"}.intersection(args):
        return False
    inputs, positional = {}, []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if not arg.startswith("-"):
            positional.append(arg)
        elif "=" in arg:
            flag, value = arg.split("=", 1)
            inputs[flag] = value
        elif index < len(args) and not args[index].startswith("-"):
            inputs[arg] = args[index]
            index += 1
    if name == "zpdk45_top":
        return any(posixpath.splitext(arg)[1] == ".json" for arg in positional)
    return all(any(inputs.get(flag) for flag in choices) for choices in DIAGNOSTIC_INPUTS[name])


def _hygiene(snapshot):
    for path, markdown in sorted(snapshot["pages"].items()):
        if not (_guide_page(path) or path in (*SCOPE_PAGES, STATUS)):
            continue
        decoded = unquote(markdown)
        if PRIVATE.search(decoded) or HOST_PATTERN.search(decoded):
            yield f"{path}: private path, host or internal reference"
        scripts = [match["body"] for match in _shell_blocks(markdown)]
        prose = HTML_COMMENT.sub("", FENCE.sub("\n", markdown))
        scripts.extend(INLINE_COMMAND.findall(prose))
        local = {match[1] for script in scripts for line in _shell_statements(script)
                 if line and (match := FUNCTION.match(line))}
        if any(not _public_script(script, local) for script in scripts):
            yield f"{path}: shell block contains a non-public command"


def _version_key(version):
    return tuple(int(part) for part in version.split("."))


def _status_row(line, *, published=False):
    if not _text(line) or "\n" in line or "\r" in line:
        return None
    cells = tuple(cell.strip() for cell in re.split(r"(?<!\\)\|", line))
    if published:
        if not cells[0]:
            cells = cells[1:]
        if cells and not cells[-1]:
            cells = cells[:-1]
        # A rendered row may leave the final cell empty by omitting it.
        if len(cells) == 3:
            cells += ("",)
    else:
        if len(cells) != 6 or cells[0] or cells[-1]:
            return None
        cells = cells[1:-1]
    if len(cells) == 4 and all(cells[:3]):
        return cells


def _published_status_results(markdown):
    lines = HTML_COMMENT.sub("", _without_code_blocks(markdown)).splitlines()
    if lines.count(STATUS_HEADER) != 1:
        return None
    body = lines[lines.index(STATUS_HEADER) + 1:]
    if not body or not STATUS_DIVIDER.fullmatch(body[0]):
        return None
    rows, in_table = Counter(), True
    for line in body[1:]:
        if not re.search(r"(?<!\\)\|", line):
            in_table = False
            continue
        row = _status_row(line, published=True)
        if in_table or row is not None or line.lstrip().startswith("|"):
            rows[row] += 1
    return rows


def _chapter_has_content(markdown):
    prose = HTML_COMMENT.sub("", FENCE.sub(lambda block: "\n" + block["body"], markdown))
    prose = re.sub(r"^Milestone:[^\n]*$", "", prose, flags=re.M)
    return bool(HEADING.sub("", prose).strip())


def _snapshot_findings(bundle, snapshot):
    release = snapshot["release"]
    pages = snapshot["pages"]
    published = {path for path in pages if _guide_page(path)}
    expected = {path for path, since in bundle["guide_since"].items() if _version_key(since) <= _version_key(release)}
    for path in sorted(expected ^ published):
        yield f"{path}: guide page inventory disagrees with release {release}"
    for path in (*SCOPE_PAGES, STATUS):
        if not pages.get(path):
            yield f"{path}: missing page for release {release}"
    references = snapshot["references"]["pages"]
    for path in sorted(references.keys() | {path for path in published if path.startswith(GUIDE + "reference/")}):
        if path not in references:
            yield f"{path}: reference page has no generated output for release {release}"
        elif pages.get(path) != references[path]:
            yield f"{path}: generated reference differs from producer for release {release}"
    if STATUS in pages:
        status = snapshot["status"]
        if digest(pages[STATUS]) != status["page_digest"]:
            yield f"{STATUS}: published page differs from status record for release {release}"
        if _published_status_results(pages[STATUS]) != Counter(map(_status_row, status["results"].values())):
            yield f"{STATUS}: published rows differ from registered results for release {release}"
    chapters = {run["page"] for run in bundle["chapters"].values()}
    release_chapters = chapters if release == "2.0" else chapters & expected
    for path in sorted(release_chapters):
        if not _chapter_has_content(pages.get(path, "")):
            yield f"{path}: missing milestone chapter content for release {release}"
    if INDEX in pages:
        linked = {link[0] for destination in _markdown_destinations(_without_code(pages[INDEX]))
                  if (link := _local_link(INDEX, destination)) is not None}
        required = references.keys() | {VERSIONS, LIMITS} | release_chapters
        for path in sorted(required - linked):
            yield f"{INDEX}: release {release} does not link to {path}"
    yield from _broken_links(snapshot)
    yield from _hygiene(snapshot)


def _line_values(text, label):
    return re.findall(rf"^{re.escape(label)}: ([^\n]+)$", text, re.M)


def _scope_findings(bundle, snapshot):
    release = snapshot["release"]
    pages = snapshot["pages"]
    inventory = bundle["guide_since"]
    measured = [
        name for chapter, (_, name) in MILESTONES.items()
        if _version_key(inventory.get(bundle["chapters"][chapter]["page"], "2.0")) <= _version_key(release)
    ]
    if release == "2.0":
        measured = [name for _, name in MILESTONES.values()]
    agreed = {"Selected release": [release], "Selectable releases": ["2.0", bundle["previous_release"]],
              "Measured scope": measured or ["None"]}
    for path in SCOPE_PAGES:
        text = _without_code(pages.get(path, ""))
        for label, values in agreed.items():
            lines = _line_values(text, label)
            if len(lines) != 1 or sorted(part.strip() for part in lines[0].split(",")) != sorted(values):
                yield f"{path}: {label.lower()} disagrees with release {release} guide scope"
    limits = _without_code(pages.get(LIMITS, ""))
    for label, pattern in LIMIT_LINES.items():
        lines = _line_values(limits, label)
        if len(lines) != 1 or not re.match(pattern, lines[0], re.I):
            yield f"{LIMITS}: missing or incomplete {label.lower()} statement"


def _readback_table(page):
    lines = HTML_COMMENT.sub("", FENCE.sub("\n", page)).splitlines()
    headers = [index for index, line in enumerate(lines) if line == TABLE_HEADER]
    if len(headers) != 1:
        return None
    index = headers[0] + 1
    if index >= len(lines) or not TABLE_DIVIDER.fullmatch(lines[index]):
        return None
    rows = {}
    for line in lines[index + 1:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) != 7 or cells[0] or cells[-1]:
            return None
        label, value, unit, sampling, artifact = cells[1:-1]
        conditions = {}
        for condition in sampling.split(";"):
            key, separator, condition_value = condition.strip().partition("=")
            if not separator or not _matches(LABEL, key) or not _cell(condition_value) or key in conditions:
                return None
            conditions[key] = condition_value
        if (not all(_cell(cell) for cell in (label, value, unit)) or label in rows or
                not (artifact.startswith("`") and artifact.endswith("`") and _path(artifact[1:-1]))):
            return None
        rows[label] = (artifact[1:-1], {"value": value, "unit": unit, "conditions": conditions})
    return rows


def _reading_problem(bundle, run, label, reading, artifact):
    conditions = reading["conditions"]
    if rule := _readback_rule(label, artifact["kind"]):
        kind, units, _, required = rule
        if kind != artifact["kind"] or reading["unit"] not in units.split():
            return "wrong artifact kind or units"
        if not set(required.split()) <= conditions.keys():
            return "missing sampling conditions"
    if "load" in conditions and not LOAD.search(conditions["load"]):
        return "load needs an explicit unit"

    value = reading["value"]
    if label == "Independent LVS":
        reference = conditions["reference"]
        source = bundle["current"]["files"].get(reference)
        if (value != "match" or source is None or run["inputs"].get(reference) != source or
                reference in run["artifacts"] or reference in run["shared"]):
            return "independent reference match is missing"
    if label == "Kit identity" and value != bundle["selected"]["name"] + " 2.0":
        return "kit identity differs from selected kit"
    if label == "Preserved macro" and value != run["macro"]:
        return "macro identity differs from selected view"
    if label == "Macro port order":
        ports = bundle["selected"]["macros"].get(run["macro"], {}).get("ports")
        if ports is None or value != ", ".join(ports):
            return "port order differs from selected view"
    if label == "Scan flow" and (value != "Explicit instances only" or conditions["cell"] != "SDFF_X1"):
        return "scan support differs from the installed flow"
    if label == "IO ring voltage" and conditions["nominal"] != "1.8 V":
        return "IO ring readback needs the nominal 1.8 V condition"
    return None


def _captured_readbacks(bundle, chapter, run, artifacts):
    captured = {}
    for artifact in artifacts.values():
        for label, reading in sorted(artifact["readbacks"].items()):
            _require(label not in captured, f"{chapter}: duplicate captured readback {label}")
            problem = _reading_problem(bundle, run, label, reading, artifact)
            _require(problem is None, f"{chapter}: captured {label}: {problem}")
            captured[label] = reading
    for label in REQUIRED_FIELDS[chapter]:
        _require(label in captured, f"{chapter}: missing captured readback {label}")
    if chapter == "ring":
        plate = captured["Named plate"]["value"]
        for label in ("Plate voltage", "Crossing direction"):
            _require(captured[label]["conditions"]["plate"] == plate,
                     f"{chapter}: captured {label} refers to a different plate")


def _prose_claim_findings(path, prose, artifacts):
    specs, names = {}, []
    for artifact in artifacts:
        for label, reading in artifact["readbacks"].items():
            rule = _readback_rule(label, artifact["kind"])
            if not rule or rule[2] not in (NUMBER, INTEGER):
                continue
            quantity = re.escape(label)
            if label == "Local output voltage":
                quantity = (
                    r"(?:local\s+)?(?:measured\s+)?output\s+voltage|(?:local\s+)?measured\s+output|"
                    r"(?:output|VREG)(?=\s+(?:is|reaches|settles))"
                )
            group = f"quantity{len(specs)}"
            names.append(rf"(?P<{group}>\b(?:{quantity})\b)")
            unit = re.escape(reading["unit"])
            amount = re.compile(rf"(?<![\w.])({NUMBER.pattern})\s*{unit}(?![\w])")
            reversed_amount = re.compile(
                amount.pattern + r"(?i:(?:\s+(?:at|after|before|under|with|for)(?:\s++[^,\s;!?]++)+?)?"
                r"\s+(?:is|was)\s+(?:(?:measured|recorded|reported)\s+as\s+)?(?:the\s+)?)\Z"
            )
            specs[group] = (label, amount, reversed_amount, reading)
    if not specs:
        return
    named = re.compile("|".join(names), re.I)
    unit_counts = Counter(reading["unit"] for _, _, _, reading in specs.values())
    for paragraph in re.split(r"\n[ \t]*\n", prose):
        text = " ".join(line for line in paragraph.splitlines() if not line.lstrip().startswith("|"))
        text = text.replace("`", "").replace("*", "").strip()
        for sentence in re.split(r"[.!?;]\s+", text):
            mentions = list(named.finditer(sentence))
            if not mentions:
                for label, amount, _, reading in specs.values():
                    if (unit_counts[reading["unit"]] == 1 and (match := amount.fullmatch(sentence.rstrip("."))) and
                            Decimal(match[1]) != Decimal(reading["value"])):
                        yield f"{path}: prose {label} differs from captured readback"
            # A preceding value belongs to the quantity named by its linking phrase.
            # Keep it out of the following-value scan for any earlier quantity.
            end = len(sentence)
            for mention in reversed(mentions):
                label, amount, reversed_amount, reading = specs[mention.lastgroup]
                before = reversed_amount.search(sentence, max(0, mention.start() - 2048), mention.start())
                phrase = sentence[mention.end():end]
                values = [match[1] for match in amount.finditer(phrase)
                          if not _prose_sampling_value(phrase, match, reading["conditions"])]
                if before:
                    values.append(before[1])
                if any(Decimal(value) != Decimal(reading["value"]) for value in values):
                    yield f"{path}: prose {label} differs from captured readback"
                end = before.start() if before else mention.start()


def _prose_sampling_value(phrase, match, conditions):
    before = phrase[max(0, match.start() - 128):match.start()]
    after = phrase[match.end():match.end() + 128]
    names = "|".join(conditions) + r"|supply(?:[ -]voltage)?"
    return (re.search(rf"\b(?:{names})(?:\s+of)?[ \t=:]+(?:an?\s+)?$", before, re.I) or
            re.match(rf"\s+(?:{names})\b", after, re.I) or
            (match[0] == conditions.get("sample") and re.search(r"\bat\s+$", before, re.I)))


def _chapter_findings(bundle, chapter, commands, bound):
    run = bundle["chapters"][chapter]
    path = run["page"]
    page = bundle["current"]["pages"].get(path)
    if not page:
        yield f"{path}: missing milestone chapter"
        return
    version, _ = MILESTONES[chapter]
    if _line_values(_without_code(page), "Milestone") != [version]:
        yield f"{path}: missing or wrong milestone"
    if chapter == "die" and bundle["guide_since"].get(path) != "2.0":
        yield f"{path}: integrated die belongs to release 2.0"
    blocks = list(_marked_blocks(page))
    expected = (*commands, *DIAGNOSTICS)
    if tuple(label for label, _ in blocks) != expected or tuple(MARKER.findall(FENCE.sub("\n", page))) != expected:
        yield f"{path}: missing, unmarked or out-of-order command or diagnostic"
    if any(not script.strip() or (label in commands and digest(script) != commands[label])
           for label, script in blocks):
        yield f"{path}: printed command differs from replay or is empty"
    for label, script in blocks:
        if label in DIAGNOSTICS and not _diagnostic_script(label, script):
            yield f"{path}: diagnostic {label} lacks a relevant public invocation"
    # Count visible pointers in prose and tables, outside examples and comments.
    prose = HTML_COMMENT.sub("", FENCE.sub("\n", page))
    pointers = set(re.findall(r"`([^`\n]+)`", prose))
    for artifact_path in sorted(bound - pointers):
        yield f"{path}: missing artifact pointer {artifact_path}"
    yield from _prose_claim_findings(path, prose, (bundle["artifacts"][item] for item in sorted(bound)))

    rows = _readback_table(page)
    if rows is None:
        yield f"{path}: missing or malformed measured readback table"
        return
    for label in REQUIRED_FIELDS[chapter]:
        if label not in rows:
            yield f"{path}: missing readback {label}"
    for label, (artifact_path, printed) in rows.items():
        artifact = bundle["artifacts"].get(artifact_path)
        if artifact_path not in bound:
            yield f"{path}: {label} points outside this replay"
            continue
        actual = artifact["readbacks"].get(label)
        if actual != printed:
            yield f"{path}: {label} differs from artifact {artifact_path}"
    for artifact_path in sorted(bound):
        for label in sorted(bundle["artifacts"][artifact_path]["readbacks"]):
            if label not in rows or rows[label][0] != artifact_path:
                yield f"{path}: missing printed readback {label} for {artifact_path}"


def verify(bundle):
    """Return a deterministic verdict for a complete evidence bundle."""
    try:
        bundle = _decode(bundle)
        commands, bound = _evidence(bundle)
        for run in bundle["chapters"].values():
            page = bundle["current"]["pages"].get(run["page"])
            if run["shared"] and page and _chapter_has_content(page):
                scripts = {(label, digest(script)) for label, script in _marked_blocks(page)}
                _require(all((ref["command"], ref["script_digest"]) in scripts for ref in run["shared"].values()),
                         "shared measurement did not exercise the printed public command")
        findings = [
            *_snapshot_findings(bundle, bundle["current"]),
            *_snapshot_findings(bundle, bundle["previous"]),
            *_scope_findings(bundle, bundle["current"]),
            *_scope_findings(bundle, bundle["previous"]),
        ]
        for chapter in MILESTONES:
            findings.extend(_chapter_findings(bundle, chapter, commands[chapter], bound[chapter]))
        return GuideVerdict(1, tuple(sorted(set(findings)))) if findings else GuideVerdict(0)
    except _Invalid as error:
        return GuideVerdict(2, (str(error),))
    except Exception:
        # The public boundary also covers decoder recursion and invalid UTF-8.
        return GuideVerdict(2, ("malformed evidence",))
