# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify normalized evidence for the routed eight-word SRAM controller.

A bundle contains "anchor", "receipts" and "reports". The recipient supplies
the trusted anchor from its own run and installed kit. It contains the run ID,
tool lock, artifact and kit identities, expected observations, and SHA-256
digests captured independently for each report. The report producer supplies
receipts and UTF-8 JSON report bytes keyed by stage. Each report carries the
SHA-256 of its receipt (excluding report_sha256), encoded as ASCII JSON with
sorted keys and separators (",", ":"). The receipt records the native tool's
exit code before a wrapper converts a completed comparison into a verdict.

Artifact identities refer to files measured by the recipient. The normalized
observations refer to those identities. The recipient supplies the trusted
anchor independently of the reports and receipts, including the intended CDL
file built from design intent and the expected scoreboard readback sequence.
Collecting and parsing native EDA artifacts is the responsibility of the
report producer and recipient. Logic graphs name scalar ports and instance
terminals, with Yosys vectors expanded in their declared bit order. The CDL
bindings use the same net names as detailed routing, in positional order.
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import chain
import json
from pathlib import Path
import re

from generators.digital.flow.choices import CLOCK_BUFFERS, WIRE_BUFFERS
from generators.digital.platform.choices import TAP_MASTER


MASTER = "ZPDK45_SRAM_8X2"
TERMINALS = (
    "CLK", "CS", "WE", "A[2]", "A[1]", "A[0]", "DIN[1]", "DIN[0]", "DOUT[1]", "DOUT[0]", "VDD", "VSS",
)
RAILS = frozenset(("VDD", "VSS"))
FIXED_NETS = RAILS | {"0"}
SIGNALS = frozenset(TERMINALS) - RAILS
MACRO_INPUTS = SIGNALS - {"DOUT[1]", "DOUT[0]"}
SIDES = frozenset(("left", "right", "bottom", "top"))
ORIENTATIONS = frozenset(("N", "S", "E", "W", "FN", "FS", "FE", "FW"))
BUFFER_MASTERS = frozenset((*CLOCK_BUFFERS, *WIRE_BUFFERS))
LOGIC_STAGES = ("synthesized", "post_cts", "routed")
LOCK_PATH = Path(__file__).resolve().parents[3] / "env/tools.lock.json"

# Paths are relative to the installed kit root. Additional installed inputs
# may be recorded under distinct roles, including the actual Liberty corners.
_MACRO_LIBRARY = "libs.ref/zpdk45_sram"
KIT_PATHS = {
    "macro_lef": f"{_MACRO_LIBRARY}/lef/{MASTER}.lef",
    "macro_gds": f"{_MACRO_LIBRARY}/gds/{MASTER}.gds",
    "macro_cdl": f"{_MACRO_LIBRARY}/cdl/{MASTER}.cdl",
    "macro_model": f"{_MACRO_LIBRARY}/verilog/{MASTER}.v",
    "macro_blackbox": f"{_MACRO_LIBRARY}/verilog/{MASTER}_blackbox.v",
    "macro_contract": f"{_MACRO_LIBRARY}/macro.json",
    "std_lef": "libs.ref/zpdk45_std/lef/zpdk45_std.lef",
    "std_cdl": "libs.ref/zpdk45_std/cdl/zpdk45_std.cdl",
    "std_model": "libs.ref/zpdk45_std/verilog/zpdk45_std.v",
    "tech_lef": "libs.tech/lef/zpdk45.tech.lef",
    "rc": "libs.tech/openroad/rc.tcl",
    "drc_deck": "libs.tech/klayout/drc/zpdk45.drc",
    "lvs_deck": "libs.tech/klayout/lvs/zpdk45_lvs.rb",
}
STAGE_INPUTS = {
    "route": frozenset((
        "rtl", "constraints", "synth_json", "cts_odb", "power_odb", "routed_odb",
        "routed_def", "merged_gds", "routed_verilog",
    )),
    "drc": frozenset(("merged_gds",)),
    "lvs": frozenset(("merged_gds", "intended_cdl")),
    "scoreboard": frozenset(("routed_verilog", "scoreboard_bench")),
}
ARTIFACTS = frozenset().union(*STAGE_INPUTS.values())

# Evidence format bounds, independent of physical and electrical limits.
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_INT_BITS = 256
MAX_DECIMAL_DIGITS = 100
MAX_DECIMAL_EXPONENT = 1000
JSON_SPECIAL = re.compile(r'["\\{}\[\]]')
TOKEN = re.compile(r"[A-Za-z0-9_$./:+<>-]+(?:\[[0-9]+\])?")
PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
DIGEST = re.compile(r"[0-9a-f]{64}")
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")


@dataclass(frozen=True)
class SramCtrlRoutePhysicalVerdict:
    """Status 0, 1 or 2, findings, and the measured density count if validated."""

    status: int
    diagnostics: tuple[str, ...]
    density_markers: int | None = None


class _Invalid(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise _Invalid(message)


def _mapping(value, label):
    _require(type(value) is dict, f"{label}: expected an object")
    _require(all(type(key) is str for key in value), f"{label}: expected string keys")
    return value


def _fields(value, label, names):
    value = _mapping(value, label)
    _require(value.keys() == set(names.split()), f"{label}: unexpected or missing fields")
    return value


def _list(value, label, size=None):
    _require(type(value) is list, f"{label}: expected an array")
    _require(size is None or len(value) == size, f"{label}: wrong array length")
    return value


def _text(value, label, pattern=TOKEN, max_length=256):
    _require(type(value) is str and 0 < len(value) <= max_length and pattern.fullmatch(value),
             f"{label}: invalid token")
    return value


def _digest(value, label):
    return _text(value, label, DIGEST, 64)


def _int(value, label):
    _require(type(value) is int, f"{label}: expected an integer")
    _require(value.bit_length() <= MAX_INT_BITS, f"{label}: oversized integer")
    return value


def _count(value, label):
    value = _int(value, label)
    _require(value >= 0, f"{label}: negative count")
    return value


def _bool(value, label):
    _require(type(value) is bool, f"{label}: expected a boolean")
    return value


def _choice(value, choices, label):
    value = _text(value, label)
    _require(value in choices, f"{label}: unsupported value")
    return value


def _revision(value, label):
    _require(_int(value, label) == 1, f"{label}: unsupported schema")


def _number(value, label):
    if type(value) is int:
        return Fraction(_int(value, label))
    if type(value) is str:
        value = Decimal(_text(value, label, DECIMAL))
    _require(type(value) is Decimal and value.is_finite(), f"{label}: expected a finite exact decimal")
    _, digits, exponent = value.as_tuple()
    _require(len(digits) <= MAX_DECIMAL_DIGITS and abs(exponent) <= MAX_DECIMAL_EXPONENT,
             f"{label}: decimal out of range")
    return Fraction(value)


def _point(value, label):
    return tuple(_number(item, label) for item in _list(value, label, 2))


def _check_spelling(names, label, seed=()):
    seen = {name.lower(): name for name in seed}
    for name in names:
        previous = seen.setdefault(name.lower(), name)
        _require(previous == name, f"{label}: case-colliding tokens")


def _tokens(value, label, *, unique=True, seed=()):
    """Validate a case-insensitive CDL namespace, allowing exact net reuse."""
    _check_spelling((_text(item, label) for item in _list(value, label)), label, seed)
    if unique:
        _require(len(value) == len(set(value)), f"{label}: duplicate token")
    return tuple(value)


def _json_depth(text):
    """Scan each structural character once, ignoring punctuation inside strings."""
    depth, quoted, escaped_at = 0, False, -1
    for match in JSON_SPECIAL.finditer(text):
        char = match[0]
        if match.start() == escaped_at:
            continue
        if quoted:
            if char == "\\":
                escaped_at = match.start() + 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            _require(depth <= MAX_JSON_DEPTH, "JSON nesting limit exceeded")
        elif char in "]}":
            depth -= 1
            _require(depth >= 0, "malformed JSON")
    _require(not quoted, "unterminated JSON string")
    _require(depth == 0, "malformed JSON")


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _json_int(token):
    _require(len(token) <= 79, "oversized JSON integer")
    return _int(int(token), "JSON number")


def _json_decimal(token):
    _require(len(token) <= 256 and DECIMAL.fullmatch(token), "JSON decimal out of range")
    value = Decimal(token)
    _number(value, "JSON number")
    return value


def _json_constant(_token):
    raise _Invalid("non-finite JSON number")


def _report(raw, stage, receipt, anchor):
    _require(type(raw) is bytes and len(raw) <= MAX_REPORT_BYTES, f"{stage}: invalid report bytes")
    _require(raw.strip(), f"{stage}: empty report")
    actual = sha256(raw).hexdigest()
    _require(actual == receipt["report_sha256"], f"{stage}: report receipt digest mismatch")
    _require(actual == anchor["report_sha256"][stage], f"{stage}: independent report anchor mismatch")
    try:
        text = raw.decode("utf-8")
        _json_depth(text)
        decoded = json.loads(text, object_pairs_hook=_json_object, parse_int=_json_int,
                             parse_float=_json_decimal, parse_constant=_json_constant)
    except UnicodeDecodeError:
        raise _Invalid(f"{stage}: non-UTF-8 report") from None
    except json.JSONDecodeError:
        raise _Invalid(f"{stage}: malformed JSON") from None
    except _Invalid as error:
        raise _Invalid(f"{stage}: {error}") from None
    doc = _fields(decoded, stage, "schema stage run_id receipt_context_sha256 observations")
    _revision(doc["schema"], f"{stage} report schema")
    _require(_text(doc["stage"], f"{stage} report stage") == stage, f"{stage}: report stage mismatch")
    _require(_text(doc["run_id"], f"{stage} report run ID") == anchor["run_id"], f"{stage}: foreign run ID")
    binding = {key: item for key, item in receipt.items() if key != "report_sha256"}
    canonical = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("ascii")
    _require(_digest(doc["receipt_context_sha256"], f"{stage} receipt context") == sha256(canonical).hexdigest(),
             f"{stage}: report receipt context mismatch")
    return doc["observations"]


def _digest_map(value, label, keys):
    value = _mapping(value, label)
    _require(value.keys() == keys, f"{label}: unexpected or missing roles")
    for item in value.values():
        _digest(item, label)
    return value


def _installed(value, all_paths):
    paths = _mapping(value, "installed kit")
    _require(KIT_PATHS.keys() <= paths.keys(), "installed kit: missing roles")
    for role, item in paths.items():
        _text(role, "installed role")
        item = _fields(item, "installed file", "path sha256")
        path = _text(item["path"], "installed path", PATH, 512)
        _require(not {".", ".."}.intersection(path.split("/")), "unsafe installed path")
        digest = _digest(item["sha256"], "installed file digest")
        previous = all_paths.setdefault(path, digest)
        _require(previous == digest, "conflicting installed-path digests")
    return paths


def _check_installations(installations, all_paths):
    for path in all_paths:
        parent, _, _ = path.rpartition("/")
        while parent:
            _require(parent not in all_paths, "installed path ancestor/descendant collision")
            parent, _, _ = parent.rpartition("/")
    installed, *receipts = installations
    _require(all(installed[role]["path"] == path for role, path in KIT_PATHS.items()),
             "installed kit: unexpected path for required role")
    for stage, candidate in zip(STAGE_INPUTS, receipts, strict=True):
        _require(candidate == installed, f"{stage}: installed kit identity mismatch")


def _policy(raw):
    policy = _fields(raw, "expected observations",
                     "macro_instance outline_um origin_um grid_um orientations access_sides "
                     "abstract_geometry_sha256 abstract_terminals_sha256 gds_geometry_sha256 gds_terminals_sha256 "
                     "clock_source clock_drivers drc_rules scoreboard_words")
    _text(policy["macro_instance"], "expected macro instance")
    outline = _point(policy["outline_um"], "expected outline")
    origin = _point(policy["origin_um"], "expected origin")
    grid = _number(policy["grid_um"], "placement grid")
    _require(grid > 0 and all(size > 0 for size in outline), "invalid expected grid or outline")
    _require(all((coordinate / grid).denominator == 1 for coordinate in (*origin, *outline)),
             "expected macro placement is off grid")
    orientations = _tokens(policy["orientations"], "expected orientations")
    _require(orientations and set(orientations) <= ORIENTATIONS, "invalid expected orientations")
    sides = _fields(policy["access_sides"], "expected access sides", " ".join(SIGNALS))
    for side in sides.values():
        _choice(side, SIDES, "expected access side")
    for key in ("abstract_geometry_sha256", "abstract_terminals_sha256", "gds_geometry_sha256", "gds_terminals_sha256"):
        _digest(policy[key], key)
    _text(policy["clock_source"], "expected clock source")
    drivers = _mapping(policy["clock_drivers"], "qualified clock drivers")
    _require(drivers and drivers.keys() <= BUFFER_MASTERS, "invalid qualified clock drivers")
    limits = {}
    for master, bound in drivers.items():
        limits[master] = _wire_rc(bound, "clock allocation")
        _require(all(item > 0 for item in limits[master]), "invalid clock allocation")
    rules = _mapping(policy["drc_rules"], "full DRC deck categories")
    for rule, category in rules.items():
        _text(rule, "DRC rule")
        _choice(category, {"density", "error"}, "DRC category")
    _require(set(rules.values()) == {"density", "error"}, "incomplete expected DRC deck categories")
    words = _words(policy["scoreboard_words"], "expected scoreboard")
    _require(words, "empty expected scoreboard")
    return {**policy, "outline_um": outline, "origin_um": origin, "grid_um": grid, "clock_drivers": limits}


def _words(value, label):
    words = _list(value, label)
    for word in words:
        _require(0 <= _int(word, label) < 4, f"{label}: word outside two-bit range")
    return words


def _wire_rc(value, label):
    row = _fields(value, label, "resistance_ohm capacitance_ff")
    rc = tuple(_number(row[key], label) for key in ("resistance_ohm", "capacitance_ff"))
    _require(all(item >= 0 for item in rc), f"{label}: negative wire RC")
    return rc


def _placement(value, view):
    # An absent macro is a valid observation from a completed inspection.
    if value is None:
        return None
    label = f"{view} macro"
    extra = "" if view == "GDS" else "fixed legal"
    row = _fields(value, label,
                  f"instance master shapes outline_um origin_um orientation geometry_sha256 terminals_sha256 {extra}")
    _text(row["instance"], label)
    _text(row["master"], label)
    _count(row["shapes"], label)
    _choice(row["orientation"], ORIENTATIONS, label)
    _digest(row["geometry_sha256"], label)
    _digest(row["terminals_sha256"], label)
    if view != "GDS":
        _bool(row["fixed"], label)
        _bool(row["legal"], label)
    return {**row, "outline_um": _point(row["outline_um"], label), "origin_um": _point(row["origin_um"], label)}


def _logic(value, label):
    graph = _fields(value, label, "ports cells")
    for net, direction in _mapping(graph["ports"], label).items():
        _text(net, label)
        _choice(direction, {"input", "output"}, label)
    cells = _mapping(graph["cells"], label)
    _check_spelling((_text(name, label) for name in cells), f"{label} instances")
    for name, cell in cells.items():
        cell = _fields(cell, label, "master pins inputs")
        _text(cell["master"], label)
        pins = _mapping(cell["pins"], label)
        _check_spelling((_text(pin, label) for pin in pins), f"{label} cell {name} pins")
        for net in pins.values():
            _text(net, label)
        inputs = _tokens(cell["inputs"], f"{label} input terminals")
        _require(set(inputs) <= pins.keys() - RAILS, f"{label}: undeclared signal input")
    return graph


def _graph_nets(graph):
    yield from graph["ports"]
    for cell in graph["cells"].values():
        yield from cell["pins"].values()


def _check_electrical_namespaces(route, lvs):
    graph_masters = (cell["master"] for stage in LOGIC_STAGES for cell in route[stage]["cells"].values())
    placed_masters = (route[view]["master"] for view in ("odb", "def", "gds") if route[view] is not None)
    leaf_masters = () if lvs["leaf"] is None else (lvs["leaf"]["master"],)
    _check_spelling(chain(graph_masters, placed_masters, lvs["black_boxes"], leaf_masters), "cell masters")

    for stage in ("synthesized", "post_cts"):
        _check_spelling(_graph_nets(route[stage]), f"{stage} nets", RAILS)
    # The intended CDL and the clock measurement use the detailed-routing net names.
    clock_net = route["clock"]["net"]
    clock_nets = () if clock_net is None else (clock_net,)
    routed_nets = chain(_graph_nets(route["routed"]), route["pg"], clock_nets, lvs["reference_nodes"])
    _check_spelling(routed_nets, "routed nets", RAILS)


def _route(raw):
    route = _fields(raw, "route observations",
                    "odb def gds access channel_obstructions pg synthesized post_cts routed clock "
                    "unwired_nets router_violations antenna_violations")
    for key in ("unwired_nets", "router_violations", "antenna_violations"):
        _count(route[key], key)
    obs = _mapping(route["channel_obstructions"], "routing channels")
    for side, count in obs.items():
        _choice(side, SIDES, "routing channel")
        _count(count, "channel obstructions")
    for pin, access in _mapping(route["access"], "macro access").items():
        _text(pin, "macro access terminal")
        _fields(access, "macro access", "side connected")
        _choice(access["side"], SIDES, "macro access side")
        _bool(access["connected"], "macro access connectivity")
    pg = _mapping(route["pg"], "power grid")
    _tokens(list(pg), "power grid rails", seed=RAILS)
    for supply in pg.values():
        row = _fields(supply, "power grid feed", "row_rails connected_row_rails macro_rails connected_macro_rails "
                      "straps vias")
        for key, count in row.items():
            _count(count, f"power grid {key}")
    for key in LOGIC_STAGES:
        _logic(route[key], key)
    clock = _fields(route["clock"], "SRAM clock", "driver net propagated rc_model wire_rc")
    if clock["driver"] is not None:
        _text(clock["driver"], "SRAM clock driver")
    if clock["net"] is not None:
        _text(clock["net"], "SRAM clock net")
    _bool(clock["propagated"], "SRAM clock propagated")
    _choice(clock["rc_model"], {"high_rc", "nominal", "ideal"}, "SRAM clock RC model")
    return {
        **route, "odb": _placement(route["odb"], "ODB"), "def": _placement(route["def"], "DEF"),
        "gds": _placement(route["gds"], "GDS"),
        "clock": {**clock, "wire_rc": _wire_rc(clock["wire_rc"], "SRAM clock wire RC")},
    }


def _drc(raw):
    report = _fields(raw, "DRC observations", "markers")
    counts = _mapping(report["markers"], "DRC markers")
    for rule, count in counts.items():
        _text(rule, "DRC category")
        _count(count, "DRC marker count")
    return counts


def _comparison(report, label):
    _bool(report["matched"], f"{label} match")
    _count(report["layout_mos"], f"{label} layout MOS count")
    _count(report["reference_mos"], f"{label} reference MOS count")


def _lvs(raw):
    report = _fields(raw, "LVS observations",
                     "mode matched layout_mos reference_mos black_boxes reference_terminals "
                     "reference_nodes reference_macro_nets reference_leaf_sha256 leaf")
    _choice(report["mode"], {"expanded", "hierarchical", "blackbox"}, "LVS mode")
    _comparison(report, "LVS")
    _tokens(report["black_boxes"], "LVS opaque cells")
    terminals = _tokens(report["reference_terminals"], "CDL macro terminals", seed=RAILS)
    nodes = _tokens(report["reference_nodes"], "CDL nodes", seed=RAILS)
    pins = _tokens(report["reference_macro_nets"], "CDL macro bindings", unique=False, seed=(*RAILS, *nodes))
    _require(len(pins) == len(terminals), "CDL macro bindings: wrong array length")
    _require(set(pins) <= set(nodes), "CDL macro binding outside reference namespace")
    _digest(report["reference_leaf_sha256"], "CDL reference leaf digest")
    if report["leaf"] is not None:
        leaf = _fields(report["leaf"], "LVS leaf",
                       "master gds_sha256 cdl_sha256 expanded matched layout_mos reference_mos")
        _text(leaf["master"], "LVS leaf master")
        _digest(leaf["gds_sha256"], "LVS leaf GDS digest")
        _digest(leaf["cdl_sha256"], "LVS leaf CDL digest")
        _bool(leaf["expanded"], "LVS leaf expanded")
        _comparison(leaf, "LVS leaf")
    return report


def _validate(bundle):
    bundle = _fields(bundle, "bundle", "anchor receipts reports")
    anchor = _fields(bundle["anchor"], "recipient anchor",
                     "schema run_id kit_release tool_lock_sha256 installed artifacts report_sha256 expected")
    _revision(anchor["schema"], "recipient schema")
    _text(anchor["run_id"], "recipient run ID")
    _require(_text(anchor["kit_release"], "installed kit release") == "1.5", "wrong installed kit release")
    lock_digest = sha256(LOCK_PATH.read_bytes()).hexdigest()
    _require(_digest(anchor["tool_lock_sha256"], "recipient tool lock") == lock_digest, "wrong recipient tool lock")
    artifacts = _digest_map(anchor["artifacts"], "recipient artifacts", ARTIFACTS)
    _digest_map(anchor["report_sha256"], "recipient reports", STAGE_INPUTS.keys())
    policy = _policy(anchor["expected"])
    receipts = _fields(bundle["receipts"], "receipts", " ".join(STAGE_INPUTS))
    reports = _fields(bundle["reports"], "reports", " ".join(STAGE_INPUTS))
    all_paths = {}
    installed = _installed(anchor["installed"], all_paths)
    installations = [installed]
    for stage, required in STAGE_INPUTS.items():
        receipt = _fields(receipts[stage], f"{stage} receipt",
                          "run_id exit_code tool_lock_sha256 installed inputs report_sha256")
        _require(_int(receipt["exit_code"], f"{stage} exit code") == 0, f"{stage}: nonzero tool exit code")
        _require(_text(receipt["run_id"], f"{stage} receipt run ID") == anchor["run_id"],
                 f"{stage}: foreign receipt run ID")
        _require(_digest(receipt["tool_lock_sha256"], f"{stage} tool lock") == lock_digest,
                 f"{stage}: wrong tool lock")
        _digest(receipt["report_sha256"], f"{stage} receipt report digest")
        measured = _digest_map(receipt["inputs"], f"{stage} artifact bindings", required)
        _require(all(digest == artifacts[role] for role, digest in measured.items()),
                 f"{stage}: artifact identity mismatch")
        installations.append(_installed(receipt["installed"], all_paths))
    _check_installations(installations, all_paths)
    observations = {stage: _report(reports[stage], stage, receipts[stage], anchor) for stage in STAGE_INPUTS}
    route, lvs = _route(observations["route"]), _lvs(observations["lvs"])
    _check_electrical_namespaces(route, lvs)
    scoreboard = _fields(observations["scoreboard"], "scoreboard observations", "words")
    return (policy, installed, route, _drc(observations["drc"]), lvs,
            _words(scoreboard["words"], "routed scoreboard"))


def _placement_findings(route, expected):
    views = (route["odb"], route["def"], route["gds"])
    if any(view is None for view in views):
        yield "absent macro master or instance in ODB, DEF or GDS"
        return
    odb, def_, gds = views
    if any(view["master"] != MASTER or view["instance"] != expected["macro_instance"] for view in views):
        yield "substituted macro master or instance"
    if any(view["shapes"] == 0 for view in views):
        yield "empty macro master"
    if any(view["outline_um"] != expected["outline_um"] for view in views):
        yield "macro outline differs from installed master"
    if not odb["fixed"] or not def_["fixed"]:
        yield "macro placement is not fixed"
    if not odb["legal"] or not def_["legal"]:
        yield "illegal fixed macro placement"
    if any(view["orientation"] not in expected["orientations"] for view in views):
        yield "illegal fixed macro orientation"
    if any((coordinate / expected["grid_um"]).denominator != 1
           for view in views for coordinate in view["origin_um"]):
        yield "fixed macro origin is off grid"
    if any(view["origin_um"] != expected["origin_um"] or view["orientation"] != odb["orientation"]
           for view in views):
        yield "macro transform differs across fixed binding, ODB, DEF or GDS"
    if any(view["terminals_sha256"] != expected["abstract_terminals_sha256"] for view in (odb, def_)):
        yield "ODB or DEF macro terminal geometry differs from installed LEF"
    if any(view["geometry_sha256"] != expected["abstract_geometry_sha256"] for view in (odb, def_)):
        yield "ODB or DEF macro geometry differs from installed LEF"
    if (gds["terminals_sha256"] != expected["gds_terminals_sha256"]
            or gds["geometry_sha256"] != expected["gds_geometry_sha256"]):
        yield "merged GDS macro geometry or terminals differ from installed GDS"


def _access_findings(route, expected):
    access = route["access"]
    if access.keys() != SIGNALS or any(row["side"] != expected["access_sides"][pin] for pin, row in access.items()):
        yield "macro terminal access sides differ from installed binding"
    channels = route["channel_obstructions"]
    if channels.keys() != set(expected["access_sides"].values()) or any(channels.values()):
        yield "macro routing channel is obstructed or unmeasured"
    if any(not row["connected"] for row in access.values()):
        yield "physical open at macro signal terminal"


def _power_findings(route, macro_pins):
    pg = route["pg"]
    for rail in sorted(RAILS):
        data = pg.get(rail)
        if (data is None or macro_pins.get(rail) != rail or data["macro_rails"] == 0
                or data["connected_macro_rails"] != data["macro_rails"]):
            yield f"disconnected {rail} macro PG feed"
        if data is None or data["row_rails"] == 0 or data["connected_row_rails"] != data["row_rails"]:
            yield f"disconnected {rail} row rails"
        if data is None or data["straps"] == 0 or data["vias"] == 0:
            yield f"missing physical {rail} straps or vias"
    if pg.keys() - RAILS:
        yield "unexpected power grid rail"


def _signal_outputs(cell):
    non_outputs = RAILS.union(cell["inputs"])
    return ((pin, net) for pin, net in cell["pins"].items() if pin not in non_outputs)


def _signal_short_findings(route):
    for stage in LOGIC_STAGES:
        for name, cell in route[stage]["cells"].items():
            for pin, net in _signal_outputs(cell):
                if net in FIXED_NETS:
                    yield f"{stage}: active signal output {name}.{pin} is shorted to fixed net {net}"


def _is_signal_buffer(cell):
    return (cell["master"] in BUFFER_MASTERS and cell["pins"].keys() - RAILS == {"A", "Y"}
            and cell["inputs"] == ["A"])


def _buffer_drivers(before, after):
    """Map each inserted buffer's output net to its input net."""
    drivers = {}
    for name in after.keys() - before.keys():
        cell = after[name]
        pins = cell["pins"]
        if any(pins.get(rail, rail) != rail for rail in RAILS):
            return None
        if cell["master"] == TAP_MASTER and not pins.keys() - RAILS:
            continue
        if not _is_signal_buffer(cell) or pins["Y"] in FIXED_NETS or pins["Y"] in drivers:
            return None
        drivers[pins["Y"]] = pins["A"]
    return drivers


def _logic_matches(synthesized, buffered):
    """Collapse inserted buffers and compare the complete scalar endpoint partition."""
    before, after = synthesized["cells"], buffered["cells"]
    ports = synthesized["ports"]
    if ports != buffered["ports"] or not before or not before.keys() <= after.keys():
        return False
    drivers = _buffer_drivers(before, after)
    if drivers is None:
        return False
    roots = {}
    logical = {net: net for net in FIXED_NETS}
    physical = logical.copy()

    def same_net(synth_net, routed_net, can_be_buffered):
        net = routed_net
        path = set()
        while net in drivers and net not in roots:
            if net in path:
                return False
            path.add(net)
            net = drivers[net]
        if routed_net in drivers and not can_be_buffered:
            return False
        root = roots.get(net, net)
        roots.update(dict.fromkeys(path, root))
        return logical.setdefault(synth_net, root) == root and physical.setdefault(root, synth_net) == synth_net

    for name, direction in ports.items():
        if not same_net(name, name, direction == "output"):
            return False
    for name, cell in before.items():
        pins = cell["pins"]
        routed = after[name]
        actual = routed["pins"]
        inputs = set(cell["inputs"])
        if cell["master"] != routed["master"] or pins.keys() - RAILS != actual.keys() - RAILS:
            return False
        if inputs != set(routed["inputs"]):
            return False
        if any(not same_net(net, actual[pin], pin in inputs) for pin, net in pins.items() if pin not in RAILS):
            return False
        if any(actual.get(rail, rail) != rail for rail in RAILS):
            return False
    return roots.keys() == drivers.keys()


def _macro_pins(graph, instance):
    return graph["cells"].get(instance, {}).get("pins", {})


def _binding_matches(route, lvs, instance):
    for key in LOGIC_STAGES:
        cells = route[key]["cells"]
        macro = cells.get(instance)
        if macro is None or macro["master"] != MASTER or set(macro["inputs"]) != MACRO_INPUTS:
            return False
        if sum(cell["master"] == MASTER for cell in cells.values()) != 1:
            return False
        pins = macro["pins"]
        if pins.keys() != set(TERMINALS) or any(pins[rail] != rail for rail in RAILS):
            return False
        for bus in (("A[2]", "A[1]", "A[0]"), ("DIN[1]", "DIN[0]"), ("DOUT[1]", "DOUT[0]")):
            if len({pins[pin] for pin in bus}) != len(bus):
                return False
    if lvs["reference_terminals"] != list(TERMINALS):
        return False
    pins = _macro_pins(route["routed"], instance)
    return lvs["reference_macro_nets"] == [pins[pin] for pin in TERMINALS]


def _clock_reaches_source(graph, net, source):
    drivers = {}
    for cell in graph["cells"].values():
        for pin, output_net in _signal_outputs(cell):
            drivers.setdefault(output_net, []).append((cell, pin))
    seen = set()
    while net not in seen and net not in FIXED_NETS:
        candidates = drivers.get(net, ())
        if graph["ports"].get(net) == "input":
            return net == source and not candidates
        if len(candidates) != 1:
            return False
        cell, pin = candidates[0]
        if pin != "Y" or not _is_signal_buffer(cell):
            return False
        seen.add(net)
        net = cell["pins"]["A"]
    return False


def _clock_findings(route, expected, macro_pins):
    clock = route["clock"]
    graph = route["routed"]
    name = clock["driver"]
    instance = expected["macro_instance"]
    driver = graph["cells"].get(name)
    net = clock["net"]
    if driver is None or net is None or driver["pins"].get("Y") != net or macro_pins.get("CLK") != net:
        yield "SRAM CLK branch bypasses its physical clock driver"
        return
    limits = expected["clock_drivers"].get(driver["master"])
    if limits is None:
        yield "unqualified driver on SRAM CLK branch"
    endpoints = {(cell, pin) for cell, row in graph["cells"].items()
                 for pin, connected in row["pins"].items() if connected == net}
    if endpoints != {(name, "Y"), (instance, "CLK")} or net in graph["ports"]:
        yield "SRAM CLK wire is not a single-sink branch"
    if not _clock_reaches_source(graph, net, expected["clock_source"]):
        yield "SRAM CLK branch has no valid clock source"
    rc = clock["wire_rc"]
    if not clock["propagated"] or clock["rc_model"] != "high_rc" or any(value == 0 for value in rc):
        yield "SRAM CLK branch has no propagated high-RC wire measurement"
    if limits is not None and any(actual > limit for actual, limit in zip(rc, limits, strict=True)):
        yield "SRAM CLK wire RC exceeds single-sink allocation"


def _mos_match(comparison):
    return comparison["matched"] and 0 < comparison["layout_mos"] == comparison["reference_mos"]


def _lvs_findings(report, installed):
    macro_gds = installed["macro_gds"]["sha256"]
    macro_cdl = installed["macro_cdl"]["sha256"]
    if report["reference_leaf_sha256"] != macro_cdl:
        yield "intended CDL reference uses a different macro leaf"
    if not report["matched"]:
        yield "mixed LVS mismatch"
    if report["mode"] == "expanded":
        if report["black_boxes"]:
            yield "black-box-only LVS evidence for expanded comparison"
        elif not _mos_match(report):
            yield "expanded LVS MOS counts do not match"
    elif report["mode"] == "hierarchical":
        if not _mos_match(report):
            yield "hierarchical LVS MOS counts do not match"
        if set(report["black_boxes"]) - {MASTER} or report["leaf"] is None:
            yield "hierarchical LVS lacks a matched expanded SRAM leaf"
    else:
        yield "black-box-only LVS evidence"
    leaf = report["leaf"]
    if leaf is not None:
        if not leaf["expanded"] or leaf["master"] != MASTER or not _mos_match(leaf):
            yield "LVS lacks a matched expanded SRAM leaf"
        elif leaf["gds_sha256"] != macro_gds or leaf["cdl_sha256"] != macro_cdl:
            yield "expanded SRAM leaf GDS/CDL identity mismatch"


def _physical_findings(expected, installed, route, drc, lvs, scoreboard):
    yield from _placement_findings(route, expected)
    yield from _access_findings(route, expected)
    pins = _macro_pins(route["routed"], expected["macro_instance"])
    yield from _power_findings(route, pins)
    if not _binding_matches(route, lvs, expected["macro_instance"]):
        yield "ordered Yosys/OpenROAD/CDL macro terminal binding mismatch"
    yield from _signal_short_findings(route)
    if not _logic_matches(route["synthesized"], route["post_cts"]):
        yield "post-CTS buffer connectivity differs from synthesized logic"
    if not _logic_matches(route["synthesized"], route["routed"]):
        yield "routed buffer connectivity differs from synthesized logic"
    yield from _clock_findings(route, expected, pins)
    for key, diagnostic in (
        ("unwired_nets", "unwired required nets"),
        ("router_violations", "detailed-router violations"),
        ("antenna_violations", "antenna violations"),
    ):
        if route[key]:
            yield diagnostic
    if drc.keys() != expected["drc_rules"].keys():
        yield "incomplete DRC deck coverage"
    for rule, count in drc.items():
        if count and expected["drc_rules"].get(rule) != "density":
            yield f"non-density DRC markers for {rule}"
    yield from _lvs_findings(lvs, installed)
    if scoreboard != expected["scoreboard_words"]:
        yield "routed-Verilog scoreboard mismatch"


def verify(bundle) -> SramCtrlRoutePhysicalVerdict:
    """Refuse invalid evidence first, then assess every physical observation."""
    try:
        expected, installed, route, drc, lvs, scoreboard = _validate(bundle)
        findings = tuple(_physical_findings(expected, installed, route, drc, lvs, scoreboard))
        density = {rule for rule, category in expected["drc_rules"].items() if category == "density"}
        density_markers = sum(drc[rule] for rule in density) if density <= drc.keys() else None
        return SramCtrlRoutePhysicalVerdict(1 if findings else 0, findings, density_markers)
    except _Invalid as error:
        return SramCtrlRoutePhysicalVerdict(2, (str(error),))
    except Exception:
        # The public boundary must refuse unreadable or malformed objects even
        # when an object bypasses normal Python or JSON construction.
        return SramCtrlRoutePhysicalVerdict(2, ("unreadable or malformed evidence",))
