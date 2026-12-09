# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Evidence and semantic checks shared by installed-kit contract verifiers."""

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess


class ContractSchema:
    """Build field readers with a contract's evidence exception and diagnostics."""

    def __init__(self, error):
        self.error = error

    def require(self, condition, label, message=None):
        if not condition:
            raise self.error(label if message is None else f"{label}: {message}")

    def scalar(self, kinds, diagnostic, predicate=None):
        """Read a scalar or container with an exact type and optional value constraint."""
        def read(value, label):
            matches = type(value) in kinds if type(kinds) is tuple else type(value) is kinds
            if not matches or (predicate is not None and not predicate(value)):
                raise self.error(f"{label}: {diagnostic}")
            return value
        return read

    def fields(self, diagnostic, *, words=False, string_keys=False):
        def read(value, keys, label):
            names = keys.split() if words else keys
            if (type(value) is not dict or (string_keys and any(type(k) is not str for k in value))
                    or value.keys() != set(names)):
                raise self.error(f"{label}: {diagnostic.format(fields=keys)}")
            return value
        return read


class ContractDecoder(json.JSONDecoder):
    def decode(self, text):
        if text.startswith("\ufeff"):
            raise json.JSONDecodeError("Unexpected UTF-8 BOM (decode using utf-8-sig)", text, 0)
        return super().decode(text)


@dataclass(frozen=True)
class JsonFormat:
    """Wire rules for a contract's JSON objects and numeric literals."""

    duplicate: str = "duplicate JSON key"
    constant: str | None = "non-finite JSON number"
    max_integer_chars: int | None = None
    integer_error: str = "oversized JSON integer"
    count_sign: bool = True
    casefold_keys: bool = False
    max_fields: int | None = None

    def decoder(self, error, label=None, *, integer=int, real=float):
        def fail(message):
            raise error(message if label is None else f"{label}: {message}")

        def object_pairs(pairs):
            if self.max_fields is not None and len(pairs) > self.max_fields:
                fail("oversized JSON object")
            result = {}
            seen = set() if self.casefold_keys else result
            for key, value in pairs:
                spelling = key.casefold() if self.casefold_keys else key
                if spelling in seen:
                    fail(self.duplicate.format(key=key))
                if self.casefold_keys:
                    seen.add(spelling)
                result[key] = value
            return result

        def parse_int(token):
            size = len(token) if self.count_sign else len(token.removeprefix("-"))
            if size > self.max_integer_chars:
                fail(self.integer_error)
            return integer(token)

        def reject_constant(token):
            fail(self.constant.format(token=token))

        return ContractDecoder(object_pairs_hook=object_pairs,
                                parse_int=parse_int if self.max_integer_chars is not None else integer,
                                parse_float=real, parse_constant=reject_constant if self.constant else None)

    def decode(self, text, error, label=None, *, integer=int, real=float):
        return self.decoder(error, label, integer=integer, real=real).decode(text)


# Object-key and integer-token policies for the published evidence formats.
JSON_FORMATS = {
    'core': JsonFormat(duplicate='duplicate JSON key {key!r}', constant='nonfinite JSON constant {token}'),
    'routed_layout_rc': JsonFormat(max_integer_chars=20),
    'sram_ctrl_exit': JsonFormat(duplicate='Duplicate JSON field {key}', constant='Invalid JSON number {token}'),
    'route_physical': JsonFormat(max_integer_chars=79),
    'inventory_publish': JsonFormat(constant='non-finite number', max_integer_chars=309,
                                    integer_error='oversized integer', count_sign=False),
    'guide': JsonFormat(max_integer_chars=79, integer_error='oversized integer'),
    'liberty_release': JsonFormat(max_integer_chars=128),
    'routed_lvs_pex': JsonFormat(max_integer_chars=18, count_sign=False),
    'comparator_package': JsonFormat(max_integer_chars=11),
    'single_die_exit': JsonFormat(duplicate='JSON: duplicate object key', constant=None, max_integer_chars=21,
                                  integer_error='JSON: integer exceeds 64 bits'),
    'staged_converter_replay': JsonFormat(duplicate='duplicate or case-colliding JSON key', casefold_keys=True,
                                          max_integer_chars=10, integer_error='JSON integer out of bounds'),
    'family_install': JsonFormat(max_integer_chars=256, count_sign=False),
    'family_replay': JsonFormat(max_integer_chars=18, count_sign=False, max_fields=1024),
    'ring_handoff': JsonFormat(constant='non-finite number', max_integer_chars=17, integer_error='oversized integer'),
    'die_handoff': JsonFormat(duplicate='duplicate JSON key {key!r}', constant='non-finite number {token}',
                              max_integer_chars=64, integer_error='integer is out of range', count_sign=False),
}


# Skip whole strings, including escaped quotes. The final group distinguishes
# an unterminated string without counting brackets in it toward nesting depth.
_JSON_MARK = re.compile(r'"(?:[^"\\]++|\\.)*+(?P<end>")?|[{}\[\]]', re.S)


def check_json_depth(text, maximum, error, overflow, *, underflow=None, unclosed=None, unbalanced=None):
    if isinstance(text, (bytes, bytearray)):
        # Only ASCII delimiters matter. Preserve the order of depth and UTF-8 checks.
        text = text.decode("latin-1")
    depth = 0
    for match in _JSON_MARK.finditer(text):
        char = text[match.start()]
        if char in "[{":
            depth += 1
            if depth > maximum:
                raise error(overflow)
        elif char in "]}":
            depth -= 1
            if depth < 0 and underflow:
                raise error(underflow)
        elif unclosed and match["end"] is None:
            raise error(unclosed)
    if depth and unbalanced:
        raise error(unbalanced)


def receipt_digest(value, *, ascii_only=False, allow_nan=False):
    """Hash the compact JSON payload, without a document's trailing newline."""
    if ascii_only and not allow_nan:
        from tools.strict_io import canonical_json
        data = canonical_json(value).removesuffix(b"\n")
    else:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                          allow_nan=allow_nan).encode("utf-8")
    return sha256(data).hexdigest()


def path_collisions(paths):
    """Yield the first file ancestor of each conflicting POSIX path."""
    for path in paths:
        parent = path.rpartition("/")[0]
        while parent:
            if parent in paths:
                yield parent, path
                break
            parent = parent.rpartition("/")[0]


@contextmanager
def directory(path, parent=None):
    from tools.strict_io import DIRECTORY_FLAGS
    fd = os.open(path, DIRECTORY_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular_file_at(parent, name, invalid_mode):
    """Open one entry beneath a held directory without following a link or blocking on a FIFO."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise invalid_mode
        yield stream


class EvidenceError(Exception):
    """Invalid, stale, or out-of-contract evidence (status 2)."""


class SemanticError(Exception):
    """Valid evidence of a contract failure (status 1)."""


@dataclass
class ContractResult:
    status: int
    code: str
    diagnostics: tuple[str, ...]
    details: dict


def _diagnostic(error):
    try:
        return str(error)
    except Exception:
        return type(error).__name__


def run_two_stage(evidence_validators, semantic_checks) -> ContractResult:
    """Run zero-argument checks in order. Checks return normally or raise."""
    try:
        for validate in evidence_validators:
            validate()
    except (EvidenceError, SemanticError, TypeError, ValueError, KeyError, OverflowError) as error:
        return ContractResult(2, "invalid_evidence", (_diagnostic(error),), {})
    try:
        for check in semantic_checks:
            check()
    except EvidenceError as error:
        return ContractResult(2, "invalid_evidence", (_diagnostic(error),), {})
    except SemanticError as error:
        return ContractResult(1, "semantic_failure", (_diagnostic(error),), {})
    return ContractResult(0, "pass", (), {})


MAX_INT_DIGITS = 1000
MAX_JSON_BYTES = 1_048_576
MAX_JSON_DEPTH = 64
DECIMAL_TOKEN = r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
JSON_NUMBER = re.compile(DECIMAL_TOKEN.encode("ascii"))
DECIMAL_STRING = re.compile(DECIMAL_TOKEN)
SHA256 = re.compile(r"[0-9a-f]{64}")


def is_strict_int(value) -> bool:
    return type(value) is int


def _scan_json(raw, max_depth):
    # Syntax is checked by json.loads. This pass bounds depth and integer work
    # before the decoder allocates objects, and skips tokens inside strings.
    depth = index = 0
    string = False
    while index < len(raw):
        byte = raw[index]
        index += 1
        if string:
            if byte == 92:  # Backslash escapes the next byte.
                index += 1
            elif byte == 34:
                string = False
        elif byte == 34:
            string = True
        elif byte in b"[{":
            depth += 1
            if depth > max_depth:
                raise EvidenceError("JSON exceeds the nesting limit")
        elif byte in b"]}":
            depth -= 1
            if depth < 0:
                raise EvidenceError("unmatched JSON closing delimiter")
        elif byte == 45 or 48 <= byte <= 57:
            number = JSON_NUMBER.match(raw, index - 1)
            if number is not None:
                index = number.end()
                if index - number.start() > MAX_INT_DIGITS:
                    literal = number[0].removeprefix(b"-")
                    if len(literal) > MAX_INT_DIGITS and literal.isdigit():
                        raise EvidenceError("JSON integer exceeds the digit limit")
    if string or depth:
        raise EvidenceError("unclosed JSON string or container")


_JSON = JSON_FORMATS['core']


def _json_decimal(token):
    value = Decimal(token)
    if not value.is_finite():
        raise EvidenceError("nonfinite JSON number")
    return value


def load_json_bounded(raw: bytes, *, max_bytes: int = MAX_JSON_BYTES, max_depth: int = MAX_JSON_DEPTH) -> object:
    """Read bounded UTF-8 JSON with unique keys and exact decimal numbers."""
    if type(raw) not in (bytes, bytearray):
        raise EvidenceError("JSON input must be bytes or bytearray")
    if not is_strict_int(max_bytes) or not is_strict_int(max_depth) or min(max_bytes, max_depth) < 0:
        raise EvidenceError("invalid JSON limits")
    if len(raw) > max_bytes or b"\0" in raw:
        raise EvidenceError("JSON exceeds the byte limit or contains a NUL byte")
    raw = bytes(raw)
    _scan_json(raw, max_depth)
    try:
        return _JSON.decode(raw.decode("utf-8"), EvidenceError, real=_json_decimal)
    except (ValueError, DecimalException, RecursionError) as error:
        raise EvidenceError("invalid UTF-8 JSON or unsupported numeric magnitude") from error


def _fraction_parts(value):
    try:
        numerator, denominator = value.numerator, value.denominator
    except AttributeError as error:
        raise EvidenceError("uninitialized fraction") from error
    if (not is_strict_int(numerator) or not is_strict_int(denominator) or denominator <= 0
            or math.gcd(numerator, denominator) != 1):
        raise EvidenceError("invalid fraction")
    return numerator, denominator


def _terminating_decimal(value):
    numerator, denominator = _fraction_parts(value)
    twos = (denominator & -denominator).bit_length() - 1
    denominator >>= twos
    fives = 0
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        raise EvidenceError("fraction has no terminating decimal expansion")
    places = max(twos, fives)
    coefficient = Decimal(numerator * 2 ** (places - twos) * 5 ** (places - fives)).as_tuple()
    return Decimal((coefficient.sign, coefficient.digits, -places))


def exact_decimal(value) -> Decimal:
    """Convert finite exact numbers and strings in JSON decimal syntax."""
    if is_strict_int(value):
        return Decimal(value)
    if type(value) is Fraction:
        return _terminating_decimal(value)
    if type(value) is str and DECIMAL_STRING.fullmatch(value):
        try:
            value = Decimal(value)
        except DecimalException as error:
            raise EvidenceError("unsupported decimal magnitude") from error
    if type(value) is Decimal and value.is_finite():
        return value
    raise EvidenceError("expected a finite exact decimal")


def in_inclusive_bounds(value, low, high) -> bool:
    """Compare exact values, including fractions with repeating expansions."""
    exact = []
    for item in (value, low, high):
        if type(item) is Fraction:
            _fraction_parts(item)
            exact.append(item)
        else:
            exact.append(exact_decimal(item))
    value, low, high = exact
    if low > high:
        raise EvidenceError("lower bound exceeds upper bound")
    return low <= value <= high


SPICE_GROUND = "0"
NAMESPACE_DOMAINS = frozenset({"rail", "pin", "cell", "subckt", "instance", "path"})


class NamespaceRegistry:
    """Share one registry across all cells. Identical spellings may be reused."""

    def __init__(self):
        self._domains = {domain: {} for domain in NAMESPACE_DOMAINS}

    def register(self, domain: str, token: str, *, role: str | None = None) -> str:
        """Register a spelling and return its stripped form. Use role='ground' for a return."""
        if type(domain) is not str or domain not in self._domains:
            raise EvidenceError("unknown namespace domain")
        if type(token) is not str or "\0" in token or any(c.isspace() and not c.isascii() for c in token):
            raise EvidenceError(f"invalid {domain} identifier")
        spelling = token.strip()
        if not spelling:
            raise EvidenceError(f"empty {domain} identifier")
        if spelling == SPICE_GROUND and (role != "ground" or domain not in {"pin", "rail"}):
            raise EvidenceError("SPICE ground 0 is reserved for ground terminals")
        normal = spelling.casefold()
        previous = self._domains[domain].setdefault(normal, spelling)
        if previous != spelling:
            raise EvidenceError(f"{domain} case collision: {previous!r} and {spelling!r}")
        return spelling


def validate_cdl_calls(defined_subckts, x_calls):
    """Validate iterables of definition names and CDL X-instance target names."""
    registry = NamespaceRegistry()
    definitions = set()
    for name in defined_subckts:
        registry.register("subckt", name)
        definitions.add(name)
    for name in x_calls:
        registry.register("subckt", name)
        if name not in definitions:
            raise EvidenceError(f"CDL X-instance target lacks an exact definition: {name!r}")


def is_sha256(value) -> bool:
    return type(value) is str and SHA256.fullmatch(value) is not None


def _relative_path(path):
    if type(path) is not str or "\0" in path or "\\" in path:
        raise EvidenceError("expected a POSIX relative path")
    parts = path.split("/")
    if "" in parts or ".." in parts:
        raise EvidenceError(f"invalid POSIX relative path {path!r}")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise EvidenceError("empty POSIX relative path")
    return normalized


FORMAT_KINDS = frozenset({"gds", "lef", "cdl", "spice", "sym", "lib", "verilog", "json"})


class ContentIdentityIndex:
    """Index installed views by path and SHA-256 across all format kinds."""

    def __init__(self):
        self._paths = {}
        self._digests = {}

    def register(self, format_kind: str, path: str, digest: str):
        if type(format_kind) is not str or format_kind not in FORMAT_KINDS or not is_sha256(digest):
            raise EvidenceError("invalid view format or SHA-256")
        path = _relative_path(path)
        if self._paths.get(path, digest) != digest:
            raise EvidenceError(f"conflicting SHA-256 claims for {path!r}")
        kind, previous = self._digests.get(digest, (format_kind, path))
        if kind != format_kind:
            raise EvidenceError(f"cross-format SHA-256 reuse: {kind} {previous!r} and {format_kind} {path!r}")
        self._paths[path] = digest
        self._digests.setdefault(digest, (format_kind, path))


def _manifest(entries):
    if not isinstance(entries, Mapping):
        raise EvidenceError("manifest must map relative paths to SHA-256 digests")
    normalized = {}
    for path, digest in entries.items():
        path = _relative_path(path)
        if not is_sha256(digest) or path in normalized:
            raise EvidenceError(f"invalid or duplicate manifest entry for {path!r}")
        normalized[path] = digest
    for ancestor, path in path_collisions(normalized):
        raise EvidenceError(f"manifest path collision: {ancestor!r} and {path!r}")
    return normalized


def _path_set(paths):
    if isinstance(paths, (str, bytes, bytearray)):
        raise EvidenceError("expected a collection of POSIX relative paths")
    try:
        entries = iter(paths)
    except TypeError as error:
        raise EvidenceError("expected a collection of POSIX relative paths") from error
    return frozenset(map(_relative_path, entries))


class ReleaseOwnershipGuard:
    """Construct during evidence validation, then call check() during semantics.

    Manifests map paths to digests. The allowlist contains exact (path, digest)
    pairs. Pass collections of paths for planned paths and owned directories.
    Directory ownership applies to whole POSIX path components.
    """

    def __init__(self, current_manifest, earlier_manifest, *, planned_paths=(), owned_dirs=(), legacy_allowlist=()):
        current = _manifest(current_manifest)
        self._earlier = _manifest(earlier_manifest)
        planned = _path_set(planned_paths)
        self._dirs = _path_set(owned_dirs)
        self._allowlist = set()
        for path, digest in legacy_allowlist:
            if not is_sha256(digest):
                raise EvidenceError("invalid legacy allowlist SHA-256")
            self._allowlist.add((_relative_path(path), digest))
        self._owned_digests = frozenset(digest for path, digest in current.items()
                                        if path in planned or self._under_owned_dir(path))

    def _under_owned_dir(self, path):
        while path:
            if path in self._dirs:
                return True
            path = path.rpartition("/")[0]
        return False

    def check(self):
        for path, digest in sorted(self._earlier.items()):
            if (path, digest) not in self._allowlist and (
                self._under_owned_dir(path) or digest in self._owned_digests
            ):
                raise SemanticError(f"owned release content appears in an earlier release at {path!r}")


def verify_pinned_report(report_bytes: bytes, expected_report_sha256: str, expected_anchors: Mapping) -> dict:
    """Verify the independent byte pin and the receipt's top-level anchor digests."""
    if type(report_bytes) is not bytes or not is_sha256(expected_report_sha256):
        raise EvidenceError("invalid report bytes or pin")
    if sha256(report_bytes).hexdigest() != expected_report_sha256:
        raise EvidenceError("report SHA-256 does not match the independent receipt")
    report = load_json_bounded(report_bytes)
    if type(report) is not dict or not isinstance(expected_anchors, Mapping):
        raise EvidenceError("expected a report object and a mapping of receipt anchors")
    for key, digest in expected_anchors.items():
        if type(key) is not str or not is_sha256(digest) or report.get(key) != digest:
            raise EvidenceError(f"report anchor {key!r} does not match the independent receipt")
    return report


EDA_TOOLS = frozenset({"openroad", "sta", "netgen", "klayout", "iverilog", "ngspice", "yosys"})


def run_pinned_eda(tool: str, args, log, *, timeout, fresh_outputs, cwd=None) -> subprocess.CompletedProcess:
    """Run the pinned executable. Resolve relative log and output paths against cwd."""
    if type(tool) is not str or tool not in EDA_TOOLS:
        raise EvidenceError("unsupported pinned EDA tool")
    try:
        if type(timeout) not in (int, float) or timeout <= 0 or not math.isfinite(timeout):
            raise EvidenceError("native timeout must be positive and finite")
        if isinstance(args, (str, bytes)) or isinstance(fresh_outputs, (str, bytes)):
            raise EvidenceError("native arguments and fresh outputs must be sequences")
        from env.check_tools import guarded_command
        from generators.klayout.manifest import executable

        def output_path(name):
            path = directory / name
            return path.parent.resolve() / path.name

        directory = Path.cwd() if cwd is None else Path(cwd).resolve()
        outputs = tuple(map(output_path, fresh_outputs))
        log = output_path(log)
        reserved = {*outputs, *(path.with_name(path.name + ".rejected") for path in outputs), log}
        if len(reserved) != 2 * len(outputs) + 1:
            raise EvidenceError("native log, outputs and rollback paths must be distinct")
        for path in (*outputs, log):
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise EvidenceError(f"native output path is not a regular file: {path.name}")

        def require_regular_outputs(_result):
            for path in outputs:
                if path.is_symlink() or not path.is_file():
                    raise EvidenceError(f"{tool}: missing fresh regular output {path.name}")

        result = guarded_command([executable(tool), *map(str, args)], log, timeout=timeout, cwd=directory,
                                 fresh=outputs, shell=False, validate=require_regular_outputs)
        if result.returncode:
            raise EvidenceError(f"{tool}: native command exited {result.returncode}")
        return result
    except (ImportError, OSError, ValueError, TypeError, OverflowError, RuntimeError, AssertionError,
            subprocess.SubprocessError) as error:
        raise EvidenceError(f"{tool}: native readback failed ({error})") from error
