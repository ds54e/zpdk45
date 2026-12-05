# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify reports from a relocated ZPDK45 SRAM family qualification.

The caller supplies anchors from the recipient's trusted run record, collected
independently of the evidence being verified. The record fixes the run ID,
relocated-kit inventory digest, tool lock, report-byte digests, and comparison
plan (saved measurements, workloads, ratings, installed views and commands).
A receipt bundled with a report is a transport checksum. It cannot replace an
anchor. The caller is responsible for collecting the installed-file hashes and
attesting the run record and tool outputs across that trust boundary.

Version 1 documents are strict UTF-8 JSON. Field schemas below define the wire
format. Capacitances are in fF, times in ps, and readback bounds are fractions
of VDD. Signed offsets are input crossing time minus CLK crossing time.
"""
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import re


@dataclass(frozen=True, slots=True)
class SramFamilyReplayReport:
    """A producer receipt. Its exit code covers every tool invocation in the report."""

    exit_code: int
    sha256: str
    body: bytes


@dataclass(frozen=True, slots=True)
class SramFamilyReplayBundle:
    """Anchors, relocated-kit file inventory, and fresh report receipts."""

    anchors: bytes
    installed: bytes
    reports: dict[str, SramFamilyReplayReport]


@dataclass(frozen=True, slots=True)
class SramFamilyReplayVerdict:
    """Integer status and the first applicable diagnostic."""

    status: int
    diagnostic: str


_MASTERS = {"4x2": (4, 2), "8x2": (8, 2), "8x4": (8, 4)}
_CORNERS = ("TT", "SS", "FF")
_GRIDS = ("on-grid", "between-grid")
_EDGES = ("rise", "fall")
_CHECKS = ("setup", "hold")
_ENDPOINTS = ("fail", "pass")
_SIDES = ("early", "late")
_TOOLS = ("OpenSTA", "OpenROAD")
_MODES = {"idle": "!CS", "read": "CS & !WE", "write": "CS & WE"}
_POINTS = ("operating", "legal-max", "overload")
_HANDOFF_FILES = (
    "macro", "views", "gds", "lef", "cdl", "functional_verilog", "blackbox_verilog",
    "timing_record", "power_record", "driver_record", "controller_constraints", "loader",
    *(f"{corner}-{side}" for corner, side in product(_CORNERS, _SIDES)),
)
_MAX_JSON_BYTES = 1 << 20
_MAX_JSON_DEPTH = 24
_MAX_INTEGER = 10**18
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE]([+-]?\d+))?", re.ASCII)
_SHA = re.compile(r"[0-9a-f]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", re.ASCII)
_TOKEN = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_]*(?:\[[0-9]+\])?|0)", re.ASCII)
_TOOL_LOCK = Path(__file__).resolve().parents[2] / "env" / "tools.lock.json"
_TIMING_LIMIT = Fraction("0.5")
_OFFSET_LIMIT = Fraction("0.05")
_SETTLED_LOW = Fraction("0.1")
_SETTLED_HIGH = Fraction("0.9")


class _Invalid(ValueError):
    """Malformed or unauthenticated evidence."""


def _require(condition, label, message):
    if not condition:
        raise _Invalid(f"{label}: {message}")


def _digest(raw):
    return sha256(raw).hexdigest()


def _integer_literal(text):
    if len(text.lstrip("-")) > 18:
        raise _Invalid("oversized JSON integer")
    return int(text)


def _fraction_literal(text):
    match = _NUMBER.fullmatch(text) if len(text) <= 80 else None
    if match is None or abs(int(match[1] or "0")) > 100:
        raise _Invalid("oversized JSON number")
    return Fraction(text)


def _constant_literal(_text):
    raise _Invalid("non-finite JSON number")


def _unique_object(pairs):
    if len(pairs) > 1024:
        raise _Invalid("oversized JSON object")
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Invalid("duplicate JSON key")
        result[key] = value
    return result


def _check_json_depth(text):
    depth = 0
    quoted = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif quoted:
            if char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                raise _Invalid("JSON nesting limit exceeded")
        elif char in "}]":
            depth -= 1
            if depth < 0:
                raise _Invalid("unbalanced JSON")
    if quoted:
        raise _Invalid("unclosed JSON string")
    if depth:
        raise _Invalid("unbalanced JSON")


def _json_bytes(raw, label):
    _require(type(raw) is bytes, label, "expected report bytes")
    _require(0 < len(raw) <= _MAX_JSON_BYTES, label, "empty or oversized JSON bytes")
    try:
        text = raw.decode("utf-8")
        if not text.strip():
            raise _Invalid("empty JSON document")
        _check_json_depth(text)
        return json.loads(text, object_pairs_hook=_unique_object, parse_int=_integer_literal,
                          parse_float=_fraction_literal, parse_constant=_constant_literal)
    except UnicodeDecodeError as exc:
        raise _Invalid(f"{label}: invalid UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise _Invalid(f"{label}: malformed JSON") from exc
    except _Invalid as exc:
        raise _Invalid(f"{label}: {exc}") from exc


def _fields(value, label, names):
    _require(type(value) is dict and len(value) == len(names)
             and all(type(key) is str and len(key) <= 80 and key in names for key in value),
             label, "missing or unexpected fields")


def _record(*, optional=(), **fields):
    def validate(value, label):
        if optional:
            required = fields.keys() - set(optional)
            _require(type(value) is dict and required <= value.keys() <= fields.keys(),
                     label, "missing or unexpected fields")
        else:
            _fields(value, label, fields)
        for key, check in fields.items():
            if key in value:
                check(value[key], f"{label}.{key}")
    return validate


def _choice(options):
    def validate(value, label):
        _require(type(value) is str and len(value) <= 80 and value in options, label, "unexpected value")
    return validate


def _count(low, high):
    def validate(value, label):
        _require(type(value) is int and low <= value <= high, label, f"expected integer in [{low}, {high}]")
    return validate


def _flag(value, label):
    _require(type(value) is bool, label, "expected boolean")


def _numeric(value, label):
    _require(type(value) in (int, Fraction) and abs(value) <= _MAX_INTEGER, label, "expected bounded number")


def _nonnegative(value, label):
    _numeric(value, label)
    _require(value >= 0, label, "expected nonnegative number")


def _positive(value, label):
    _numeric(value, label)
    _require(value > 0, label, "expected positive number")


def _axis(value, label):
    _list(_nonnegative, 32, minimum=2)(value, label)
    _require(all(low < high for low, high in zip(value, value[1:])), label, "grid axis must increase")


def _range(check):
    def validate(value, label):
        _list(check, 2, minimum=2)(value, label)
        _require(value[0] <= value[1], label, "reversed bounds")
    return validate


def _list(check, maximum, *, minimum=0):
    def validate(value, label):
        _require(type(value) is list and minimum <= len(value) <= maximum, label, "invalid inventory size")
        for index, item in enumerate(value):
            check(item, f"{label}[{index}]")
    return validate


def _map(check, keys, *, complete=False):
    """Validate an inventory keyed by known names."""
    if complete:
        return _record(**dict.fromkeys(keys, check))

    def validate(value, label):
        _require(type(value) is dict and len(value) <= len(keys), label, "invalid inventory size")
        for key, item in value.items():
            _choice(keys)(key, label)
            check(item, f"{label}.{key}")
    return validate


def _sha(value, label):
    _require(type(value) is str and len(value) == 64 and _SHA.fullmatch(value), label, "invalid SHA-256")


def _token(value, label):
    _require(type(value) is str and 0 < len(value) <= 64 and _TOKEN.fullmatch(value),
             label, "invalid SPICE rail/CDL token")


def _path(value, label):
    _require(type(value) is str and 0 < len(value) <= 240, label, "invalid installed path")
    parts = value.split("/")
    _require(len(parts) <= 16 and all(_COMPONENT.fullmatch(part) for part in parts),
             label, "invalid installed path")


def _condition(value, label):
    _require(value is None or type(value) is str and len(value) <= 64 and value.isascii(),
             label, "invalid power condition")


class _Installed:
    def __init__(self):
        self.files = {}
        self.claims = {}

    def reference(self, value, label):
        _record(path=_path, sha256=_sha)(value, label)
        path, digest = value["path"], value["sha256"]
        _require(self.claims.setdefault(path, digest) == digest, label, f"conflicting installed digest for {path}")

    def inventory(self, value, label):
        self.reference(value, label)
        path = value["path"]
        _require(path not in self.files, label, f"duplicate installed path {path}")
        self.files[path] = value["sha256"]

    def check(self):
        for path in self.claims:
            parent = path
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                _require(parent not in self.claims, "installed kit", f"ancestor/descendant path collision at {parent}")
        for path in self.claims:
            _require(path in self.files, "installed kit", f"unbound installed path {path}")


def _douts(master):
    return tuple(f"DOUT[{bit}]" for bit in range(_MASTERS[master][1]))


def _bussed(name, width):
    return tuple(f"{name}[{bit}]" for bit in reversed(range(width)))


def _inputs(master):
    words, bits = _MASTERS[master]
    return ("CLK", "CS", "WE", *_bussed("A", words.bit_length() - 1), *_bussed("DIN", bits))


def _by_output(check):
    def validate(value, label):
        _map(check, _douts("8x4"), complete=False)(value, label)
    return validate


def _terminal_namespace(value, label):
    _record(rails=_list(_token, 2, minimum=2), cdl=_list(_token, 18, minimum=1))(value, label)
    rails, cdl = value["rails"], value["cdl"]
    for tokens in (rails, cdl):
        _require(len({token.lower() for token in tokens}) == len(tokens), label, "case-colliding SPICE rail/CDL tokens")
    spellings = {}
    for token in (*rails, *cdl):
        _require(spellings.setdefault(token.lower(), token) == token, label, "case-colliding SPICE rail/CDL tokens")


def _index(rows, fields, label):
    indexed = {}
    for row in rows:
        key = tuple(row[field] for field in fields)
        _require(key not in indexed, label, f"duplicate observation {' '.join(key)}")
        indexed[key] = row
    return indexed


def _legacy_queries():
    """Reproduce the 144 public 4x2 path queries for each tool and corner."""
    queries = {}
    for mode, side, edge in product(("read", "write", "idle-read", "idle-write"), ("min", "max"), _EDGES):
        for pin, launch in product(_douts("4x2"), _EDGES):
            queries[f"{mode} output {pin} {side}_{edge} {launch}"] = mode == "read" and launch == "rise"
        for pin in _inputs("4x2")[3:]:
            queries[f"{mode} input {pin} {side}_{edge}"] = mode == "write" or (mode == "read" and pin.startswith("A"))
    for (pin, select), level, side, edge in product((("CS", "WE"), ("WE", "CS")), (0, 1), ("min", "max"), _EDGES):
        queries[f"{pin} input with {select}={level} {side}_{edge}"] = pin == "CS" or level == 1
    return queries


_LEGACY_QUERIES = _legacy_queries()
_LEGACY_DECKS = ("read", *(f"{kind}-{edge}" for kind, edge in product(_CHECKS, _ENDPOINTS)))
_MC = ("master", "corner")
_MCG = (*_MC, "grid")
_CONSTRAINT_ID = (*_MCG, "check", "endpoint")
_POWER_ID = (*_MC, "mode")
_TOOL_CORNER = ("tool", "corner")
_KEYS = {
    "reads": _MCG, "constraints": _CONSTRAINT_ID, "power": _POWER_ID,
    "sta": _MC, "driver": _MC, "guide": _TOOL_CORNER,
    "queries": _TOOL_CORNER, "decks": ("corner", "grid", "trial"),
}
_EXPECTED = {
    "reads": tuple(product(_MASTERS, _CORNERS, _GRIDS)),
    "constraints": tuple(product(_MASTERS, _CORNERS, _GRIDS, _CHECKS, _ENDPOINTS)),
    "power": tuple(product(_MASTERS, _CORNERS, _MODES)),
    "sta": tuple(product(_MASTERS, _CORNERS)),
    "driver": tuple(product(_MASTERS, _CORNERS)),
    "queries": tuple(product(_TOOLS, _CORNERS)),
    "decks": tuple(product(_CORNERS, _GRIDS, _LEGACY_DECKS)),
    "guide": tuple(product(_TOOLS, _CORNERS)),
}


def _schemas(installed):
    file_ref = installed.reference
    mc = dict(master=_choice(_MASTERS), corner=_choice(_CORNERS))
    mcg = dict(**mc, grid=_choice(_GRIDS))
    trial = dict(**mcg, check=_choice(_CHECKS), endpoint=_choice(_ENDPOINTS))
    power = dict(**mc, mode=_choice(_MODES))
    command = dict(tool=_choice(_TOOLS), corner=_choice(_CORNERS), command_sha256=_sha,
                   files=_list(file_ref, 64))
    stimulus = _record(row=_count(0, 7), neighbor_row=_count(0, 7), history=_choice(("matching", "complementary")),
                       before=_count(0, 15), after=_count(0, 15), neighbor=_count(0, 15),
                       clock_ps=_positive, data_ps=_positive, load_ff=_nonnegative,
                       period_ps=_positive, step_ps=_positive)
    input_arc = dict(pin=_choice(_inputs("8x4")[1:]), direction=_choice(_EDGES),
                     mode=_choice(("read", "write", "selected")))
    timing = _by_output(_record(delay_ps=_numeric, transition_ps=_positive))
    word = _by_output(_range(_numeric))
    readback = dict(target=word, neighbor=word)
    workload = _record(trace_sha256=_sha, cycles=_count(1, 1_000_000), period_ps=_positive,
                       clock_ps=_positive, load_ff=_nonnegative)
    ranked = _range(_nonnegative)
    edge_loads = _map(_nonnegative, _EDGES, complete=True)
    driver_id = dict(**mc, cell=_token, liberty=file_ref)
    sta_views = dict(**mc, early=file_ref, late=file_ref)
    drive_point = _record(clock_wire_ff=_nonnegative, other_rx_ff=_nonnegative, clock_total_ff=edge_loads,
                          remaining_clock_wire_ff=_numeric, clock_slew_ps=edge_loads, propagated=_flag,
                          dout=_by_output(_record(wire_ff=_nonnegative, receiver_ff=_nonnegative,
                                                  total_ff=_nonnegative)), accepted=_flag, sta_path=_flag)
    plan = _record(
        grids=_map(_record(clock_ps=_axis, data_ps=_axis, load_ff=_axis), _MASTERS, complete=True),
        reads=_list(_record(**mcg, stimulus=stimulus, saved=timing), 18),
        constraints=_list(_record(**trial, stimulus=stimulus, **input_arc,
                                  applied_offset_ps=_numeric, saved_offset_ps=_numeric), 72),
        power=_list(_record(**power, workload=workload, band=ranked), 27),
        sta=_list(_record(**sta_views), 9),
        driver=_list(_record(**driver_id, clk_ff=edge_loads, rated_ff=ranked,
                             slew_ps=_range(_positive), dout_limit_ff=_by_output(_positive)), 9),
        handoff=_map(file_ref, _HANDOFF_FILES, complete=True),
        guide=_list(_record(**command), 6),
    )
    reports = {
        "timing": _record(
            reads=_list(_record(**mcg, stimulus=stimulus, saved=timing, fresh=timing, **readback), 24),
            constraints=_list(_record(**trial, stimulus=stimulus, **input_arc, **readback,
                                      applied_offset_ps=_numeric, saved_offset_ps=_numeric, fresh_offset_ps=_numeric,
                                      saved_passed=_flag, fresh_passed=_flag), 96),
        ),
        "power": _record(power=_list(_record(optional=("condition",), **power, condition=_condition, workload=workload,
                                            total_load_ff=_nonnegative, gross_supply=_flag,
                                            unit=_choice(("uW", "fJ/access")), measured=_nonnegative), 36)),
        "sta": _record(coexistence=_map(_list(_choice(_MASTERS), 3), _CORNERS),
                       sta=_list(_record(**sta_views, paths=_by_output(_map(_flag, _SIDES))), 12)),
        "driver": _record(driver=_list(_record(**driver_id, clk_ff=edge_loads, rated_ff=ranked,
                                              points=_map(drive_point, _POINTS)), 12)),
        "legacy": _record(
            queries=_list(_record(tool=_choice(_TOOLS), corner=_choice(_CORNERS),
                                  paths=_map(_flag, _LEGACY_QUERIES)), 6),
            decks=_list(_record(corner=_choice(_CORNERS), grid=_choice(_GRIDS),
                                trial=_choice(_LEGACY_DECKS), passed=_flag), 30),
        ),
        "handoff": _record(master=_choice(_MASTERS), files=_map(file_ref, _HANDOFF_FILES),
                           ports=_map(_terminal_namespace, _MASTERS),
                           clock_budget=_map(_record(cell=_token, wire_ff=_nonnegative, other_rx_ff=_nonnegative,
                                                     remaining_ff=_numeric), _CORNERS)),
        "guide": _record(guide=_list(_record(**command, early=_flag, late=_flag), 6)),
    }
    return plan, reports


def _point_in_grid(stimulus, axes, grid, dimensions):
    for name in dimensions:
        value, axis = stimulus[name], axes[name]
        if grid == "on-grid":
            if value not in axis:
                return False
        elif value in axis or not axis[0] < value < axis[-1]:
            return False
    return True


def _plan_stimulus(row, grids, label, *, constraint=False):
    master = row["master"]
    words, bits = _MASTERS[master]
    stimulus = row["stimulus"]
    mask = (1 << bits) - 1
    before, after, neighbor = (stimulus[key] for key in ("before", "after", "neighbor"))
    _require(stimulus["row"] < words and before <= mask and after <= mask and before != after,
             label, "invalid target row or words")
    _require(stimulus["neighbor_row"] == stimulus["row"] ^ 1, label, "invalid neighbor row")
    wanted = after if stimulus["history"] == "matching" else after ^ mask
    _require(neighbor == wanted, label, "invalid neighbor history")
    _require(stimulus["step_ps"] * 2 <= min(stimulus["clock_ps"], stimulus["data_ps"])
             and max(stimulus["clock_ps"], stimulus["data_ps"]) < stimulus["period_ps"],
             label, "invalid replay step or period")
    dims = ("clock_ps", "data_ps" if constraint else "load_ff")
    _require(_point_in_grid(stimulus, grids[master], row["grid"], dims), label, "stimulus does not match grid")
    if constraint:
        pin, mode = row["pin"], row["mode"]
        modes = ("selected",) if pin == "WE" else ("write",) if pin.startswith("DIN") else ("read", "write")
        _require(pin in _inputs(master)[1:] and mode in modes, label, "invalid constraint input arc")
        _require(abs(row["applied_offset_ps"] - row["saved_offset_ps"]) < _OFFSET_LIMIT,
                 label, "saved offset outside applied stimulus")


def _bracket_is_ordered(passing, failing, field):
    if passing["check"] == "setup":
        return passing[field] < failing[field]
    return passing[field] > failing[field]


def _validate_plan(plan, indexed):
    for name, rows in indexed.items():
        _require(rows.keys() == set(_EXPECTED[name]), f"anchors.plan.{name}", "incomplete comparison plan")

    grids = plan["grids"]
    for key, row in indexed["reads"].items():
        label = f"anchors.plan.reads {' '.join(key)}"
        _plan_stimulus(row, grids, label)
        _require(row["saved"].keys() == set(_douts(row["master"])), label, "missing or unexpected DOUT evidence")
    for key, row in indexed["constraints"].items():
        label = f"anchors.plan.constraints {' '.join(key)}"
        _plan_stimulus(row, grids, label, constraint=True)
        if row["endpoint"] == "pass":
            fail = indexed["constraints"][(*key[:-1], "fail")]
            _require(all(row[field] == fail[field] for field in ("pin", "direction", "mode", "stimulus")),
                     label, "bracket endpoints must share the same stimulus")
            _require(_bracket_is_ordered(row, fail, "applied_offset_ps"), label, "reversed signed bracket")
            _require(_bracket_is_ordered(row, fail, "saved_offset_ps"), label,
                     "collapsed or reversed saved signed bracket")

    for key, row in indexed["driver"].items():
        label = f"anchors.plan.driver {' '.join(key)} CLK"
        _require(row["dout_limit_ff"].keys() == set(_douts(row["master"])), label, "missing or unexpected DOUT limits")
        _require(min(row["clk_ff"].values()) > 0 and row["rated_ff"][1] > 0,
                 label, "invalid pinned CLK capacitance or driver rating")
    for key, row in indexed["sta"].items():
        _require(row["early"]["path"] != row["late"]["path"], f"anchors.plan.sta {' '.join(key)}",
                 "early and late must be distinct installed views")
        if row["master"] == "8x2":
            for side in _SIDES:
                role = f"{row['corner']}-{side}"
                _require(row[side] == plan["handoff"][role], f"anchors.plan.handoff.{role}",
                         "Liberty view differs from the 8x2 STA plan")

    paths = {file["path"] for file in plan["handoff"].values()}
    _require(len(paths) == len(_HANDOFF_FILES), "anchors.plan.handoff", "package roles must name distinct files")
    for key, row in indexed["guide"].items():
        corner = row["corner"]
        roles = ("loader", *(f"{corner}-{side}" for side in _SIDES))
        required = {plan["handoff"][role]["path"] for role in roles}
        paths = _file_paths(row["files"], f"anchors.plan.guide {' '.join(key)}")
        _require(required <= paths, f"anchors.plan.guide {' '.join(key)}",
                 "missing installed loader or 8x2 Liberty side")


def _file_paths(rows, label):
    paths = {row["path"] for row in rows}
    _require(len(paths) == len(rows), label, "duplicate installed file reference")
    return paths


def _validate_output_pins(outputs, master, label):
    pins = _douts(master)
    for pin in outputs:
        _require(pin in pins, f"{label} {pin}", "undeclared output pin")


def _validate(bundle):
    _require(type(bundle) is SramFamilyReplayBundle, "bundle", "expected SramFamilyReplayBundle")
    _require(all(hasattr(bundle, field) for field in ("anchors", "installed", "reports")),
             "bundle", "uninitialized bundle")
    installed = _Installed()
    plan_schema, report_schemas = _schemas(installed)
    anchors = _json_bytes(bundle.anchors, "anchors")
    _record(version=_count(1, 1), run_id=_sha, kit_sha256=_sha, tool_lock_sha256=_sha,
            reports=_map(_sha, report_schemas, complete=True), plan=plan_schema)(anchors, "anchors")

    with _TOOL_LOCK.open("rb") as lock:
        raw_lock = lock.read(_MAX_JSON_BYTES + 1)
    _require(0 < len(raw_lock) <= _MAX_JSON_BYTES and _digest(raw_lock) == anchors["tool_lock_sha256"],
             "anchors", "wrong tool lock")

    inventory = _json_bytes(bundle.installed, "installed kit")
    _require(_digest(bundle.installed) == anchors["kit_sha256"], "installed kit", "inventory anchor mismatch")
    _record(version=_count(1, 1), relocation_id=_sha,
            files=_list(installed.inventory, 4096, minimum=1))(inventory, "installed kit")

    receipts = bundle.reports
    _fields(receipts, "reports", report_schemas)
    data = {}
    for name, schema in report_schemas.items():
        receipt = receipts[name]
        label = f"{name} report"
        _require(type(receipt) is SramFamilyReplayReport, label, "invalid report receipt")
        _require(all(hasattr(receipt, field) for field in ("exit_code", "sha256", "body")),
                 label, "uninitialized report receipt")
        _count(0, 255)(receipt.exit_code, f"{label}.exit_code")
        _require(receipt.exit_code == 0, label, "nonzero tool exit code")
        _sha(receipt.sha256, f"{label}.receipt")
        report = _json_bytes(receipt.body, label)
        actual = _digest(receipt.body)
        _require(actual == receipt.sha256, label, "receipt SHA-256 mismatch")
        _require(actual == anchors["reports"][name], label, "recipient report anchor mismatch")
        _record(version=_count(1, 1), kind=_choice((name,)), run_id=_sha, kit_sha256=_sha,
                tool_lock_sha256=_sha, exit_code=_count(0, 255), data=schema)(report, label)
        _require(report["run_id"] == anchors["run_id"], label, "recipient run identity mismatch")
        _require(report["kit_sha256"] == anchors["kit_sha256"], label, "relocated kit identity mismatch")
        _require(report["tool_lock_sha256"] == anchors["tool_lock_sha256"], label, "wrong tool lock")
        _require(report["exit_code"] == 0, label, "nonzero tool exit code")
        data[name] = report["data"]

    installed.check()
    for row in data["timing"]["constraints"]:
        pin = row["pin"]
        label = " ".join(row[field] for field in _CONSTRAINT_ID)
        _require(pin in _inputs(row["master"])[1:], f"constraints {label} {pin}", "undeclared input pin")

    plan = anchors["plan"]
    pinned = {name: _index(plan[name], fields, f"anchors.plan.{name}")
              for name, fields in _KEYS.items() if name in plan}
    _validate_plan(plan, pinned)
    observed = {name: _index(rows, _KEYS[name], f"{report} report.{name}")
                for report in ("timing", "power", "sta", "driver", "legacy", "guide")
                for name, rows in data[report].items() if name in _KEYS}
    for name in ("reads", "constraints"):
        for key, row in observed[name].items():
            pins = set(_douts(row["master"]))
            fields = ("target", "neighbor", "saved", "fresh") if name == "reads" else ("target", "neighbor")
            _require(all(row[field].keys() == pins for field in fields), f"{name} {' '.join(key)}",
                     "missing or unexpected DOUT evidence")
    for corner, masters in data["sta"]["coexistence"].items():
        _require(len(masters) == len(set(masters)), f"sta report {corner}", "duplicate linked master")
    for key, row in observed["sta"].items():
        _validate_output_pins(row["paths"], row["master"], f"sta report {' '.join(key)}")
    for key, row in observed["driver"].items():
        for name, point in row["points"].items():
            _validate_output_pins(point["dout"], row["master"], f"driver report {' '.join(key)} {name}")
    for key, row in observed["guide"].items():
        _file_paths(row["files"], f"guide {' '.join(key)}")
    return plan, pinned, observed, data


def _readback_failure(row, label, field, expected):
    for bit, pin in enumerate(_douts(row["master"])):
        low, high = row[field][pin]
        if low < _SETTLED_HIGH and high > _SETTLED_LOW:
            return f"{label} {pin}: unsettled {field} readback"
        if (low >= _SETTLED_HIGH) != bool(expected & (1 << bit)):
            return f"{label} {pin}: wrong {field} readback"
    return None


def _replay_failure(observed, pinned):
    for key in _EXPECTED["reads"]:
        row, expected = observed["reads"][key], pinned["reads"][key]
        label = " ".join(key)
        pin = _douts(row["master"])[0]
        if row["stimulus"] != expected["stimulus"]:
            return f"{label} {pin}: read stimulus row/history or point differs"
        for field, word in (("target", "after"), ("neighbor", "neighbor")):
            if failure := _readback_failure(row, label, field, expected["stimulus"][word]):
                return failure
        for pin in _douts(row["master"]):
            if row["saved"][pin] != expected["saved"][pin]:
                return f"{label} {pin}: saved read timing differs"
            for quantity in ("delay_ps", "transition_ps"):
                if abs(row["fresh"][pin][quantity] - row["saved"][pin][quantity]) >= _TIMING_LIMIT:
                    return f"{label} {pin}: {quantity} replay error is at least 0.5 ps"

    for key in _EXPECTED["constraints"]:
        row, expected = observed["constraints"][key], pinned["constraints"][key]
        label = f"{' '.join(key)} {expected['pin']}"
        fields = ("stimulus", "pin", "mode", "direction", "applied_offset_ps")
        if any(row[field] != expected[field] for field in fields):
            return f"{label}: constraint stimulus or signed endpoint differs"
        passed = row["endpoint"] == "pass"
        if row["saved_passed"] != passed or row["fresh_passed"] != passed:
            return f"{label}: signed constraint verdict differs"
        if row["saved_offset_ps"] != expected["saved_offset_ps"]:
            return f"{label}: saved signed offset differs"
        fresh = row["fresh_offset_ps"]
        if abs(fresh - row["saved_offset_ps"]) >= _OFFSET_LIMIT:
            return f"{label}: signed offset replay error is at least 0.05 ps"
        if abs(fresh - row["applied_offset_ps"]) >= _OFFSET_LIMIT:
            return f"{label}: fresh signed offset differs from applied stimulus by at least 0.05 ps"
        if passed:
            fail = observed["constraints"][(*key[:-1], "fail")]
            if not _bracket_is_ordered(row, fail, "fresh_offset_ps"):
                return f"{label}: collapsed or reversed fresh signed bracket"
        for field, word in (("target", "after" if passed else "before"), ("neighbor", "neighbor")):
            if failure := _readback_failure(row, label, field, expected["stimulus"][word]):
                return failure
    return None


def _power_failure(observed, pinned):
    for key in _EXPECTED["power"]:
        row, expected = observed[key], pinned[key]
        label = " ".join(key)
        mode = row["mode"]
        if row.get("condition") != _MODES[mode]:
            return f"{label}: missing or wrong power condition"
        if row["workload"] != expected["workload"]:
            return f"{label}: power workload differs"
        expected_unit = "uW" if mode == "idle" else "fJ/access"
        if not row["gross_supply"] or row["unit"] != expected_unit:
            return f"{label}: power supply accounting or unit differs"
        if row["total_load_ff"] != expected["workload"]["load_ff"] * len(_douts(row["master"])):
            return f"{label}: power load accounting differs"
        low, high = expected["band"]
        if not low <= row["measured"] <= high:
            return f"{label}: power holdout outside the agreed band"
    return None


def _sta_failure(coexistence, observed, pinned):
    for key in _EXPECTED["sta"]:
        row, expected = observed[key], pinned[key]
        label = " ".join(key)
        pins = _douts(row["master"])
        if set(coexistence.get(row["corner"], ())) != _MASTERS.keys():
            return f"{label} {pins[0]}: OpenSTA multi-master coexistence missing"
        if any(row[side] != expected[side] for side in _SIDES):
            return f"{label} {pins[0]}: OpenSTA early/late Liberty sides differ"
        if row["paths"].keys() != set(pins):
            return f"{label} {pins[0]}: OpenSTA DOUT path coverage differs"
        for pin in pins:
            for side in _SIDES:
                if not row["paths"][pin].get(side):
                    return f"{label} {pin}: missing OpenSTA {side} path"
    return None


def _drive_point_failure(point, name, label, rating):
    low, high = rating["rated_ff"]
    slew_low, slew_high = rating["slew_ps"]
    common = point["clock_wire_ff"] + point["other_rx_ff"]
    caps = rating["clk_ff"]
    totals = {edge: caps[edge] + common for edge in _EDGES}
    if point["clock_total_ff"] != totals:
        return f"{label} CLK: driver load accounting differs"
    remaining = high - max(caps.values()) - point["other_rx_ff"]
    if point["remaining_clock_wire_ff"] != remaining:
        return f"{label} CLK: remaining clock-wire C allowance differs"

    overload = name == "overload"
    if not overload and any(not low <= total <= high for total in totals.values()):
        return f"{label} CLK: clock load outside the driver rating"
    if name == "legal-max" and max(totals.values()) != high:
        return f"{label} CLK: legal-max probe misses the rated load"
    if overload and max(totals.values()) <= high:
        return f"{label} CLK: overload probe does not exceed the driver rating"
    if not point["propagated"]:
        return f"{label} CLK: missing propagated pin slew"
    if not overload:
        for edge in _EDGES:
            if not slew_low <= point["clock_slew_ps"][edge] <= slew_high:
                return f"{label} CLK: {edge} pin slew outside the qualified range"

    limits = rating["dout_limit_ff"]
    if point["dout"].keys() != limits.keys():
        missing = sorted(limits.keys() - point["dout"].keys() or point["dout"].keys() - limits.keys())
        return f"{label} {missing[0]}: missing or unexpected DOUT load"
    for pin, limit in limits.items():
        load = point["dout"][pin]
        total = load["wire_ff"] + load["receiver_ff"]
        if load["total_ff"] != total:
            return f"{label} {pin}: DOUT load accounting differs"
        if not overload and total > limit:
            return f"{label} {pin}: load exceeds the rated output limit"
    if not overload and not point["sta_path"]:
        return f"{label} CLK: no OpenSTA path for the legal probe"
    if point["accepted"] == overload:
        return f"{label} CLK: expected probe {'refusal' if overload else 'acceptance'}"
    return None


def _driver_failure(observed, pinned):
    for key in _EXPECTED["driver"]:
        row, rating = observed[key], pinned[key]
        label = " ".join(key)
        if any(row[field] != rating[field] for field in ("cell", "liberty", "rated_ff")):
            return f"{label} CLK: driver source or rating differs from the qualified driver"
        if row["clk_ff"] != rating["clk_ff"]:
            return f"{label} CLK: rise/fall input capacitance differs"
        for name in _POINTS:
            point = row["points"].get(name)
            if point is None:
                return f"{label} {name} CLK: missing standalone probe point"
            if failure := _drive_point_failure(point, name, f"{label} {name}", rating):
                return failure
    return None


def _legacy_failure(observed):
    count = sum(len(row["paths"]) for row in observed["queries"].values())
    if count != 864:
        return f"4x2 legacy path queries: expected 864, got {count}"
    for key in _EXPECTED["queries"]:
        for query, expected in _LEGACY_QUERIES.items():
            if observed["queries"][key]["paths"][query] != expected:
                return f"4x2 {' '.join(key)}: legacy path verdict differs for {query}"
    for key in _EXPECTED["decks"]:
        if not observed["decks"][key]["passed"]:
            return f"4x2 {' '.join(key)}: legacy timing deck failed"
    return None


def _handoff_failure(handoff, expected, drivers):
    if handoff["master"] != "8x2":
        return "8x2 handoff: wrong controller macro"
    for role in _HANDOFF_FILES:
        if handoff["files"].get(role) != expected[role]:
            return f"8x2 handoff: missing or incorrect {role}"
    for master, (_, bits) in _MASTERS.items():
        expected_rails = ("vdd", "vss")
        terminals = (*_inputs(master), *_bussed("DOUT", bits), *expected_rails)
        ports = handoff["ports"].get(master)
        if (ports is None or tuple(token.lower() for token in ports["rails"]) != expected_rails
                or tuple(token.lower() for token in ports["cdl"]) != tuple(pin.lower() for pin in terminals)):
            return f"{master} handoff: inconsistent SPICE rails or CDL terminal order"
    for corner in _CORNERS:
        driver = drivers["8x2", corner]
        operating = driver["points"]["operating"]
        expected_budget = dict(cell=driver["cell"], wire_ff=operating["clock_wire_ff"],
                               other_rx_ff=operating["other_rx_ff"], remaining_ff=operating["remaining_clock_wire_ff"])
        if handoff["clock_budget"].get(corner) != expected_budget:
            return f"8x2 {corner} CLK: handoff clock budget differs from the qualified probe"
    return None


def _guide_failure(observed, pinned):
    for key in _EXPECTED["guide"]:
        row, expected = observed[key], pinned[key]
        if (row["command_sha256"] != expected["command_sha256"] or row["files"] != expected["files"]
                or not row["early"] or not row["late"]):
            return f"{' '.join(key)}: relocated-kit guide replay failed"
    return None


def _failure(plan, pinned, observed, data):
    coverage = {
        "reads": "family timing reads", "constraints": "family signed constraint endpoints",
        "power": "family power holdouts", "sta": "OpenSTA master/corner observations",
        "driver": "standalone driver probes", "decks": "4x2 legacy timing decks",
        "guide": "relocated-kit guide replays",
    }
    for name, label in coverage.items():
        count = len(_EXPECTED[name])
        if len(observed[name]) != count:
            return f"{label}: expected {count}, got {len(observed[name])}"

    return (_replay_failure(observed, pinned)
            or _power_failure(observed["power"], pinned["power"])
            or _sta_failure(data["sta"]["coexistence"], observed["sta"], pinned["sta"])
            or _driver_failure(observed["driver"], pinned["driver"])
            or _legacy_failure(observed)
            or _handoff_failure(data["handoff"], plan["handoff"], observed["driver"])
            or _guide_failure(observed["guide"], pinned["guide"]))


def verify(bundle) -> SramFamilyReplayVerdict:
    """Return 0 for a pass, 1 for a qualification failure, or 2 for refused evidence."""
    try:
        validated = _validate(bundle)
        if failure := _failure(*validated):
            return SramFamilyReplayVerdict(1, failure)
    except _Invalid as exc:
        return SramFamilyReplayVerdict(2, str(exc))
    except Exception:
        return SramFamilyReplayVerdict(2, "bundle: evidence could not be validated")
    return SramFamilyReplayVerdict(0, "SRAM family replay and 8x2 controller handoff passed")
