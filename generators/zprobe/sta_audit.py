# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Prove that an OpenSTA flow consumes wire R, coupling C and LVF sigma.

Run OpenSTA on the caller's inputs and on three perturbed copies: every SPEF
resistance times 1.3, every mutual capacitor dropped, every Liberty
ocv_sigma table zeroed. A flow that ignores the parasitics or the variation
data shows no arrival shift and fails. A control the input cannot exercise
(no coupling caps, no LVF tables) is UNSUPPORTED, never a vacuous PASS.
Harvested 7-lane crosstalk and LVF receipts are checked in closed form.
The module has no __main__ block; call main(argv) until Stage-B registration.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python

require_python()

import argparse
import fnmatch
import gzip
import hashlib
import zlib
import io
import json
import math
import os
import re
import shutil
import struct
from decimal import Decimal
from fractions import Fraction
import subprocess
import tempfile

from generators.klayout import manifest
from generators.zprobe._runtime import single_thread_env
from generators.zprobe.schema import CONTROL_FIELDS, VERDICTS, validate_receipt
from tools.strict_io import canonical_json, parse_strict_json, safe_path

PROBE_SPEC = {'name': 'sta-audit', 'domain': 'digital', 'schema_version': 1}
LIMIT_IDS = ['limit.release-40-routed-timing', 'limit.parasitic-extraction', 'limit.liberty-characterization']
CONSUMER_GATE = 'v5.5 zprobe sta-audit calibration proof'
CONTROLS = ('wire_r_1p3x', 'cc_zero', 'ocv_sigma_zero')
R_SCALE = 1.3
NOISE_FLOOR_PS = 1e-4
POCV_QUANTILE = 3
ZERO_VARIATION_PS = 1e-6
ZERO_CC_PS = 1e-3
SI_METRIC_TOL_PS = 1e-3
RSS_REL_TOL = 1e-3
SI_REL_TOL = 0.05
GZIP_MAGIC = b'\x1f\x8b'
MAX_GZIP_BYTES = 32 * 1024 * 1024
LANES = 7
WAVEFORMS = ('*.raw', '*.dat')
TIMEOUT_S = 60
PATH_COUNT = 1000  # paths per group in the report: every endpoint and edge, so one path can be matched across runs

NUMBER = r'[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?'
VALUE = re.compile(rf'{NUMBER}(?::{NUMBER}:{NUMBER})?')
TRIPLET = re.compile(rf'{NUMBER}:{NUMBER}:{NUMBER}')
PARTIAL = re.compile(rf'{NUMBER}(?::(?:{NUMBER}(?::(?:{NUMBER})?)?)?)?')  # a number or min:typ:max triplet, possibly unfinished
UNITS = {'*T_UNIT', '*C_UNIT', '*R_UNIT', '*L_UNIT'}
INT32_MAX = 2**31 - 1  # OpenSTA parses a SPEF number without a point or exponent as a signed 32-bit integer
F32_MAX = Decimal(3.4028234663852886e38)  # OpenSTA 3.1.0 stores SPEF parasitics as float32; larger values overflow
UNIT_SI = {'KOHM': Decimal('1e3'), 'MOHM': Decimal('1e6'), 'MF': Decimal('1e-3'), 'UF': Decimal('1e-6'),
           'NF': Decimal('1e-9'), 'PF': Decimal('1e-12'), 'FF': Decimal('1e-15'), 'MH': Decimal('1e-3'),
           'UH': Decimal('1e-6'), 'NH': Decimal('1e-9'), 'PH': Decimal('1e-12'), 'MS': Decimal('1e-3'),
           'US': Decimal('1e-6'), 'NS': Decimal('1e-9'), 'PS': Decimal('1e-12')}  # others (OHM, F, HENRY, S) are 1
CHARGE_REL_TOL = Decimal('1e-9')  # the routed-SPEF reader's *D_NET total tolerance
SPEF_TOKEN = re.compile(r'(?:"(?:\\.|[^"\\])*"|[^\s"/]|/(?![/*]))+', re.S)  # a token keeps a quoted string whole; `//` and `/*` outside quotes end it
SPEF_GAP = re.compile(r'(?:\s+|//[^\n]*|/\*.*?\*/)*', re.S)  # whitespace and comments between tokens
SPEF_LINE = re.compile(r'(?:[^\r\n"/]+|"(?:\\.|[^"\\])*"|/\*.*?\*/|//[^\n]*|/(?![*/]))*', re.S)  # one line; strings and /* */ may span newlines
SPEF_EOL = re.compile(r'\r\n|\n|\r')  # a line ends at CRLF, LF or a bare CR outside strings and comments
COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/', re.S)
TOP_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_$.]*')
SECTIONS = {'*PORTS', '*POWER_NETS', '*GROUND_NETS', '*DEFINE', '*PDEFINE', '*CONN', '*CAP', '*RES', '*INDUC', '*END', '*D_NET', '*R_NET', '*D_PNET', '*R_PNET'}
PAYLOAD_HEADS = ('*PORTS', '*CONN', '*CAP', '*RES', '*INDUC')  # OpenSTA reads a record on the header line itself
SPLIT = SECTIONS | UNITS | {'*P', '*I', '*NAME_MAP', '*DELIMITER'}  # a record never continues past one of these tokens
RECORD_INDEX = re.compile(r'\+?\d+')  # OpenSTA also reads a signed positive record index such as +1
DATA_SECTIONS = ('*RES', '*CAP', '*INDUC')
MAP_INDEX = re.compile(r'\*\d+')  # the index of a *NAME_MAP entry
FIXED_SIZE = {**dict.fromkeys(UNITS, 3), '*DELIMITER': 2, '*NAME_MAP': 1}  # records of exactly this many tokens
LEAST_SIZE = {**FIXED_SIZE, **dict.fromkeys(('*D_NET', '*R_NET', '*D_PNET', '*R_PNET', '*P', '*I'), 3)}  # more may follow
WARNING = re.compile(r'(?m)^\s*(?:Warning|Error)\b.*$')


class AuditError(ValueError):
    pass


class ZeroSamples(AuditError):
    """The input has nothing to test (0 rows or 0 coupling capacitors)."""


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def int32_overflow(token):
    """True if any part of a SPEF number is a bare integer outside OpenSTA's signed 32-bit range."""
    for part in token.split(':'):
        if re.fullmatch(r'[+-]?\d+', part):
            digits = part.lstrip('+-').lstrip('0')  # never int() a long digit string: Python caps it at 4300 digits
            if len(digits) > 10 or (digits and int(digits) > INT32_MAX):
                return True
    return False


def f32(x):
    """Round x to IEEE-754 float32 as OpenSTA stores it; an out-of-range value is inf."""
    try:
        return struct.unpack('<f', struct.pack('<f', float(x)))[0]
    except (OverflowError, ValueError):
        return math.inf


def f32_positive(x):
    return math.isfinite(f32(x)) and f32(x) > 0


def spef_value(token, peak=Decimal(1), unit=Decimal(1)):
    """Parse a scalar or min:typ:max SPEF value into exact non-negative decimals.

    Each part, and each part times `peak` (the largest unit scale or rewrite factor applied to it), must fit float32.
    A positive part must not underflow to 0.0 in float32 as written, once multiplied by `unit` (its own unit scale),
    nor as the product of the float32-rounded part and the float32-rounded `unit`.
    """
    if not VALUE.fullmatch(token):
        raise AuditError(f'Malformed SPEF value {token!r}')
    if int32_overflow(token):
        raise AuditError(f'Bare integer SPEF value {token!r} overflows the signed 32-bit integer OpenSTA reads; '
                         'write it with a decimal point')
    try:
        values = tuple(map(Decimal, token.split(':')))
        ok = all(math.isfinite(float(v)) and v >= 0 for v in values)
    except (ArithmeticError, ValueError) as error:  # decimal.InvalidOperation for an out-of-range exponent
        raise AuditError(f'Unreadable SPEF value {token!r}: {error.__class__.__name__}') from None
    if not ok:
        raise AuditError(f'Non-finite or negative SPEF value {token!r}')
    if any(v > F32_MAX or v * max(peak, 1) > F32_MAX for v in values):
        raise AuditError(f'SPEF value {token!r} overflows the float32 OpenSTA stores (max {float(F32_MAX):.7g}) '
                         'before or after unit scaling or the 1.3x rewrite')
    # OpenSTA multiplies the two float32 operands, so the product of the rounded values must survive as well.
    if any(v > 0 and not all(map(f32_positive, (v, v * unit, f32(v) * f32(unit)))) for v in values):
        raise AuditError(f'Positive SPEF value {token!r} underflows to 0.0 in the float32 OpenSTA stores')
    return values


def spef_text(values):
    """Format exact decimals; always keep a decimal point, since OpenSTA reads a bare integer as signed 32-bit."""
    def one(v):
        text = '0.0' if not v else format(v.normalize(), 'f')
        return text if '.' in text else text + '.0'
    return ':'.join(map(one, values))


def expand(values, width):
    """Return values as `width` components: a scalar repeats across min:typ:max, a triplet never shrinks."""
    return list(values) * (width // len(values))


def check_charge(net):
    """Check the declared *D_NET total against its ground and mutual entries; return (width, ground sums)."""
    entries = [v for _, _, _, v in net['caps']] + net['mutual']
    width = 3 if len(net['total']) == 3 or any(len(v) == 3 for v in entries) else 1

    def sums(rows):
        return [sum(parts, Decimal(0)) for parts in zip(*(expand(v, width) for v in rows))] or [Decimal(0)] * width

    ground = sums(v for _, _, _, v in net['caps'])
    for declared, summed in zip(expand(net['total'], width), map(sum, zip(ground, sums(net['mutual'])))):
        if abs(declared - summed) > summed * CHARGE_REL_TOL:
            raise AuditError(f'Charge total differs on {net["tokens"][1]}: declared {declared}, summed {summed}')
    return width, ground


def resolve(token, names, delimiter=':'):
    """Return the SPEF name behind a *NAME_MAP reference (`*1` or `*1<delimiter>Y`); other tokens are unchanged."""
    base, sep, rest = token.partition(delimiter)
    return names.get(base, base) + sep + rest


def check_reciprocal(ledger, owners):
    """A mutual capacitor is recorded on one net or on both; two records must be mirrored with identical values."""
    records = {}
    for net, a, b, value in ledger:
        if owners.get(b) == net and owners.get(a) not in (None, net):
            a, b = b, a  # a single record may name the remote endpoint first
        if owners.get(a) != net or owners.get(b) in (None, net):
            raise AuditError(f'Mutual endpoint ownership error on {net}: {a}, {b}')
        records.setdefault(frozenset((a, b)), []).append((a, b, value))
    for pair, found in records.items():
        if len(found) == 1:  # OpenSTA accepts a coupling capacitor recorded on one net only
            continue
        if len(found) != 2 or found[0][:2] != found[1][:2][::-1]:
            raise AuditError(f'Mutual capacitor {sorted(pair)} has duplicate or inconsistent records')
        width = 3 if any(len(f[2]) == 3 for f in found) else 1
        if expand(found[0][2], width) != expand(found[1][2], width):
            raise AuditError(f'Reciprocal mutual values disagree at {sorted(pair)}: {found[0][2]} vs {found[1][2]}')


class Tok(str):
    """A SPEF token that carries the whitespace and comments written before it, so rewrites keep them. A min:typ:max
    triplet written with spaces, newlines or comments around its `:` is one token whose text is the compact triplet and
    whose parts are the pieces as written."""
    def __new__(cls, text, gap=' ', parts=None):
        self = super().__new__(cls, text)
        self.gap, self.parts = gap, parts
        return self

    def regap(self, gap):
        parts = self.parts and [Tok(p, gap if i == 0 else p.gap) for i, p in enumerate(self.parts)]
        return Tok(self, gap, parts)

    def with_numbers(self, numbers):
        """The same token with its numbers replaced one by one; colons, comments and whitespace stay as written."""
        numbers = list(numbers)
        if len(self.split(':')) != len(numbers):
            return Tok(':'.join(numbers), self.gap)
        fresh = iter(numbers)
        parts = [Tok(re.sub(NUMBER, lambda _: next(fresh), p), p.gap) for p in self.parts or [self]]
        return Tok(''.join(parts), self.gap, parts)


def joins(left, right):
    """True if right continues the number or triplet left across whitespace or comments (`1 : 2 : 3`, `1: 2 :3`)."""
    return (left.endswith(':') or right.startswith(':')) and bool(PARTIAL.fullmatch(left + right))


def merge(left, right):
    return Tok(left + right, left.gap, [*(left.parts or [left]), *(right.parts or [right])])


def show(tokens):
    return ''.join(''.join(p.gap + p for p in t.parts) if t.parts else t.gap + t for t in tokens)


def lex(raw):
    """Split a record into (tokens, trail): quoted strings (a `\\"` escape does not close one, newlines are text) stay
    whole tokens, and `//` and `/* */` comments start only outside quotes. trail is all the text after the last token
    (comments, spaces and the line ending)."""
    tokens, pos = [], 0
    while True:
        start = SPEF_GAP.match(raw, pos).end()
        found = SPEF_TOKEN.match(raw, start)
        if not found:
            break
        token = Tok(found.group(), raw[pos:start])
        if tokens and joins(tokens[-1], token):
            tokens[-1] = merge(tokens[-1], token)
        else:
            tokens.append(token)
        pos = found.end()
    return tokens, raw[pos:]


def whole(section, chunk):
    """True if chunk is a complete record of fixed length: a *CAP, *RES or *INDUC row (4 tokens, or a 3-token ground
    *CAP), a *NAME_MAP entry, a unit, *DELIMITER or the *NAME_MAP header."""
    if section in DATA_SECTIONS and RECORD_INDEX.fullmatch(chunk[0]):
        return len(chunk) == 4 or len(chunk) == 3 and section == '*CAP' and bool(VALUE.fullmatch(chunk[2]))
    if section == '*NAME_MAP' and MAP_INDEX.fullmatch(chunk[0]):
        return len(chunk) == 2
    return len(chunk) == FIXED_SIZE.get(chunk[0])


def pending(section, chunk):
    """True if chunk still lacks a token its record requires, so it carries on into the following lines."""
    if chunk[-1] == '*L':  # the load value
        return True
    if section in DATA_SECTIONS and RECORD_INDEX.fullmatch(chunk[0]) \
            or section == '*NAME_MAP' and MAP_INDEX.fullmatch(chunk[0]):
        return not whole(section, chunk)
    return len(chunk) < LEAST_SIZE.get(chunk[0], 0)


def records(text):
    """Yield the logical records of text, each with its own line ending: a line is split at every structural
    keyword, wherever it stands in the line.

    A section header yields alone when payload follows it, so a record or section marker joined onto another line is
    parsed, validated and rewritten like one on its own line. A line ends at CRLF, LF or a bare CR outside quoted
    strings and comments, so a string or `/* */` comment spanning lines stays inside one record; an unclosed one is an
    error. To OpenSTA a newline is plain whitespace, so no record is bounded by it: a record that still lacks a
    required token (see pending) or a triplet component carries on into the following lines, with the text between
    kept in the gaps. A complete row ends before the next token, and a complete record of fixed length (see whole)
    before the next `*` keyword. A token that starts a new structure ends a short record, which then fails
    validation. Unsplit records are returned byte for byte.
    """
    pos, section, open_row, tail = 0, None, None, ''
    while pos < len(text):
        end = SPEF_LINE.match(text, pos).end()
        eol = SPEF_EOL.match(text, end)
        if end < len(text) and not eol:
            raise AuditError('Unterminated quoted string or /* comment in SPEF')
        raw, pos = text[pos:end], eol.end() if eol else end
        eol = eol.group() if eol else ''
        tokens, trail = lex(raw)
        if open_row and not tokens:
            tail += raw + eol
            continue
        if open_row:
            tokens[0] = tokens[0].regap(tail + tokens[0].gap)
        chunks, carried = [open_row] if open_row else [], bool(open_row)
        open_row, tail = None, ''
        for token in tokens:
            if chunks and chunks[-1] and joins(chunks[-1][-1], token):
                chunks[-1][-1] = merge(chunks[-1][-1], token)
            elif token in SPLIT or not chunks or chunks[-1][0] in PAYLOAD_HEADS or whole(section, chunks[-1]) and (
                    section in DATA_SECTIONS or token.startswith('*')):  # a stray word after a header record stays on it
                chunks.append([token])
                if section == '*NAME_MAP' and not MAP_INDEX.fullmatch(token):
                    section = None  # the name map ends at the first record that is not an entry
            else:
                chunks[-1].append(token)
            section = token if token in SECTIONS or token == '*NAME_MAP' else section
        last = chunks[-1][-1] if chunks else ''
        more = (PARTIAL.fullmatch(last) and not TRIPLET.fullmatch(last)  # a number may go on with `: typ : max` on a later line
                and (last.endswith(':') or text.startswith(':', SPEF_GAP.match(text, pos).end())))
        if chunks and (more or pending(section, chunks[-1])):
            open_row, tail = chunks.pop(), trail + eol  # an incomplete record waits for its remaining tokens
        if len(chunks) < 2 and not carried and open_row is None:
            yield raw + eol
            continue
        for number, chunk in enumerate(chunks, 1):
            chunk[0] = chunk[0].regap(chunk[0].gap if chunk[0].gap.strip() else '')  # plain indentation is dropped
            yield show(chunk) + (trail + eol if number == len(chunks) and open_row is None else eol or '\n')
    if open_row:
        yield show(open_row) + tail


def rewrite_spef(text, *, res_scale=1.0, drop_coupling=False):
    """Scale *RES values and/or drop mutual *CAP lines.

    Every *CAP and *RES value and every unit multiplier is validated: finite, and non-negative or positive. Each
    *D_NET total must equal its ground plus mutual entries (scalar or min:typ:max per component, the reader's
    relative tolerance). Dropping sets the total to the exact sum of the retained ground entries and renumbers the
    surviving *CAP rows 1..n. Rewritten numbers keep a decimal point. Lines of unaffected nets stay byte-identical.
    """
    scale = Decimal(repr(float(res_scale)))
    out, stats, live = [], dict(resistors=0, coupling_caps=0, nets=0), set()
    alias = {}  # union-find over nodes joined by 0 ohm resistors (ideal joins)
    section, net, owners, ledger, names, delimiter = None, None, {}, [], {}, ':'
    units, nets_seen = dict.fromkeys(UNITS, Decimal(1)), set()
    stored = dict.fromkeys(UNITS, Decimal(1))  # each unit scale as the float32 OpenSTA stores it
    rewrite = max(scale, Decimal(repr(R_SCALE)))  # base also proves the 1.3x run cannot overflow

    def root(node):
        while alias.get(node, node) != node:
            alias[node] = alias.get(alias[node], alias[node])
            node = alias[node]
        return node

    def finish():
        ground = check_charge(net)[1]
        name = resolve(net['tokens'][1], names, delimiter)
        for node in net['nodes']:
            if owners.setdefault(resolve(node, names, delimiter), name) != name:
                raise AuditError(f'SPEF node {node} belongs to two nets')
        if drop_coupling and net['mutual']:
            net['tokens'][2] = net['tokens'][2].with_numbers(spef_text(ground).split(':'))
            out[net['index']] = show(net['tokens']) + net['comment']
            for number, (index, tokens, comment, _) in enumerate(net['caps'], 1):
                if tokens[0] != str(number):
                    out[index] = show([Tok(str(number), tokens[0].gap)] + tokens[1:]) + comment

    for raw in records(text):
        tokens, comment = lex(raw)
        if not tokens:
            out.append(raw)
            continue
        head = tokens[0]
        for token in tokens:
            # Every numeric token anywhere, also in sections OpenSTA ignores, must be finite.
            if VALUE.fullmatch(token) and not all(math.isfinite(float(part)) for part in token.split(':')):
                raise AuditError(f'Non-finite SPEF value {token!r}')
        if section == '*NAME_MAP' and not re.fullmatch(r'\*\d+', head):
            section = None
        if head == '*NAME_MAP':
            section = head
        elif section == '*NAME_MAP' and len(tokens) == 2:
            names[head] = tokens[1]
        if head == '*DELIMITER':
            if len(tokens) != 2 or len(tokens[1]) != 1 or tokens[1] in '*"\\' or tokens[1].isalnum():
                raise AuditError(f'Malformed *DELIMITER: {raw.strip()!r}')
            delimiter = tokens[1]
        if head in UNITS:
            if len(tokens) < 3 or not VALUE.fullmatch(tokens[1]) or ':' in tokens[1] \
                    or not 0 < float(tokens[1]) < math.inf:
                raise AuditError(f'Malformed or non-finite unit multiplier: {raw.strip()!r}')
            if int32_overflow(tokens[1]):
                raise AuditError(f'Bare integer unit multiplier {raw.strip()!r} overflows the signed 32-bit integer '
                                 'OpenSTA reads; write it with a decimal point')
            units[head] = Decimal(tokens[1]) * UNIT_SI.get(tokens[2].upper(), 1)
            if len(tokens) != 3 or Decimal(tokens[1]) > F32_MAX:
                raise AuditError(f'Unit line {raw.strip()!r} has trailing tokens or overflows the float32 OpenSTA stores')
            base = UNIT_SI.get(tokens[2].upper(), 1)  # the stored scale is the float32 multiplier times the factor, rounded again
            scales = [f32(f32(tokens[1]) * f32(base)), f32(f32(tokens[1]) * float(base))]
            if not all(map(f32_positive, (tokens[1], units[head], *scales))):
                raise AuditError(f'Unit multiplier {raw.strip()!r} underflows to 0.0 (or overflows) in the float32 OpenSTA stores')
            stored[head] = Decimal(scales[0])
            out.append(raw)
            continue
        if head in SECTIONS:
            if head == '*D_NET' and net:
                raise AuditError('*D_NET without *END before the next *D_NET')
            if head == '*END':
                if net:
                    finish()
                net = None
            section = head
            if head == '*D_NET':
                if len(tokens) < 3:
                    raise AuditError('Malformed *D_NET record')
                stats['nets'] += 1
                resolved = resolve(tokens[1], names, delimiter)
                if resolved in nets_seen:
                    raise AuditError(f'Duplicate *D_NET for net {resolved}')
                nets_seen.add(resolved)
                total = spef_value(tokens[2], units['*C_UNIT'], stored['*C_UNIT'])
                net = dict(index=len(out), total=list(total), tokens=tokens, comment=comment,
                           mutual=[], caps=[], nodes=set())
            out.append(raw)
            continue
        if section in ('*CONN', '*PORTS'):
            for number, token in enumerate(tokens):
                if token == '*L':  # load attribute, on any line of *PORTS or *CONN: a capacitance like a *CAP value
                    if number + 1 >= len(tokens):
                        raise AuditError(f'Malformed *L load in {section}: {raw.strip()!r}')
                    spef_value(tokens[number + 1], units['*C_UNIT'], stored['*C_UNIT'])
        if head in ('*I', '*P') and section != '*CONN':
            raise AuditError(f'Pin record outside *CONN: {raw.strip()!r}')
        if section == '*CONN' and net and head in ('*I', '*P') and len(tokens) > 1:
            net['nodes'].add(tokens[1])
        if section not in DATA_SECTIONS:
            out.append(raw)
        elif not RECORD_INDEX.fullmatch(head):
            raise AuditError(f'Unhandled data row in {section}: {raw.strip()!r}')
        elif section == '*INDUC':
            if len(tokens) != 4:
                raise AuditError('Malformed *INDUC row')
            spef_value(tokens[3], units['*L_UNIT'], stored['*L_UNIT'])
            out.append(raw)
        elif section == '*RES':
            if len(tokens) != 4 or net is None:
                raise AuditError('Malformed *RES row')
            net['nodes'].update(tokens[1:3])
            ohms = spef_value(tokens[3], max(units['*R_UNIT'], rewrite, units['*R_UNIT'] * rewrite), stored['*R_UNIT'])
            if not ohms[0]:  # the active component OpenSTA reads; the others are validated and scaled but never timed
                alias[root(resolve(tokens[1], names, delimiter))] = root(resolve(tokens[2], names, delimiter))
            stats['resistors'] += bool(ohms[0])
            if scale != 1:
                tokens[3] = tokens[3].with_numbers(spef_text(tuple(v * scale for v in ohms)).split(':'))
                out.append(show(tokens) + comment)
            else:
                out.append(raw)
        else:
            if net is None or len(tokens) not in (3, 4):
                raise AuditError('Malformed *CAP row')
            farads = spef_value(tokens[-1], units['*C_UNIT'], stored['*C_UNIT'])
            if len(tokens) == 3:
                net['nodes'].add(tokens[1])
                net['caps'].append((len(out), tokens, comment, farads))
                out.append(raw)
                continue
            if farads[0]:  # the component OpenSTA reads; the others are validated but never timed
                live.add(frozenset(resolve(t, names, delimiter) for t in tokens[1:3]))
            net['mutual'].append(farads)
            ledger.append((resolve(net['tokens'][1], names, delimiter),
                           *(resolve(t, names, delimiter) for t in tokens[1:3]), farads))
            if not drop_coupling:
                out.append(raw)
            elif kept := [c for text in (*(p.gap for t in tokens for p in t.parts or [t]), comment) for c in COMMENT.findall(text)]:
                eol = (SPEF_EOL.findall(comment[-2:]) or ['\n'])[-1]  # the dropped row's comments stay, byte for byte
                out.append(''.join(c + ('\n' if c.endswith('\r') else eol) for c in kept))
    if net or not stats['nets']:
        raise AuditError('SPEF has no complete *D_NET ... *END section')
    check_reciprocal(ledger, owners)
    # One physical capacitor per pair of nodes once ideal joins are contracted: two raw records across 0 ohm aliases
    # of the same node pair are one capacitor of their summed value, so they count once.
    stats['coupling_caps'] = len({frozenset(map(root, pair)) for pair in live})
    return ''.join(out), stats


def blank(text, *, strings):
    """Return text with every /* comment */ (and, if strings, every quoted string) replaced by spaces.

    A /* inside a quoted string is text, not a comment; only a /* outside strings that never closes is an error.
    A backslash-newline continuation outside strings is whitespace to OpenSTA; with strings=True it becomes spaces
    too (offsets are kept), so a group header split by a continuation still matches.
    """
    def hide(match):
        token = match.group(0)
        if token == '/*':
            raise AuditError('Unterminated Liberty comment')
        if not strings and token[0] in '"\\':
            return token
        return re.sub(r'[^\n]', ' ', token)
    return re.sub(r'/\*.*?\*/|"(?:\\.|[^"\\])*"|/\*|\\\r?\n', hide, text, flags=re.S)


VALUES = re.compile(r'\bvalues\s*\(([^)]*)\)')  # run on the string-masked copy: quoted text cannot match
TOKEN = re.compile(r'"((?:\\.|[^"\\])*)"|[^\s,\\"]+', re.S)
CONTINUATION = r'\\\r?\n'  # a backslash-newline is no separator: it joins the text around it
ENTRY = re.compile(rf'(?:[^\s,\\]|{CONTINUATION})+')


def sigma_entries(content):
    """Yield (start, stop, value) of every entry of a values(...) body; entries are quoted lists or bare scalars.

    Each entry must be a finite number >= 0, else AuditError.
    """
    if re.sub(r'[\s,\\]', '', TOKEN.sub('', content)):
        raise AuditError('Malformed ocv_sigma values list')
    found = 0
    for token in TOKEN.finditer(content):
        quoted = token.group(1) is not None
        body, origin = (token.group(1), token.start(1)) if quoted else (token.group(0), token.start())
        for entry in ENTRY.finditer(body):
            text = re.sub(CONTINUATION, '', entry.group(0))
            if not text:
                continue
            if not re.fullmatch(NUMBER, text) or not math.isfinite(float(text)):
                raise AuditError(f'Non-finite or malformed ocv_sigma value {text!r}')
            if float(text) < 0.0:
                raise AuditError(f'Negative ocv_sigma value {text!r}')
            found += 1
            yield origin + entry.start(), origin + entry.end(), float(text)
    if not found:
        raise AuditError('ocv_sigma values list is empty')


def liberty_sigma(text, *, zero=False):
    """Return (text, nonzero count, value count) of the ocv_sigma_* groups; zero=True replaces every value by 0.

    Only real groups count: names inside comments or quoted strings, and attributes that are not followed by a
    brace, are ignored. Every group must hold at least one values(...) list whose entries are all finite numbers >= 0
    (the closing semicolon is optional, as in OpenSTA); a group that cannot be parsed completely is an AuditError,
    so a partly zeroed copy can never pass as zeroed. Everything outside the sigma numbers is returned byte for byte.
    """
    code, plain = blank(text, strings=True), blank(text, strings=False)
    edits, count, total, position = [], 0, 0, 0
    for header in re.finditer(r'\bocv_sigma_\w+\s*\([^)]*\)\s*\{', code):
        if header.start() < position:
            continue
        depth, end = 0, header.end() - 1
        while end < len(code):
            depth += {'{': 1, '}': -1}.get(code[end], 0)
            end += 1
            if depth == 0:
                break
        if depth:
            raise AuditError('Unbalanced ocv_sigma group')
        position = end
        # The keyword is found in the masked copy; its argument is read at the same offsets in the original text.
        groups = list(VALUES.finditer(code[header.start():end]))
        if not groups:
            raise AuditError('ocv_sigma group without a values list')
        for values in groups:
            offset = header.start() + values.start(1)
            argument = plain[offset:header.start() + values.end(1)]
            for start, stop, number_ in sigma_entries(argument):
                count += number_ != 0
                total += 1
                edits.append((offset + start, offset + stop))
    if not zero:
        return text, count, total
    out, last = [], 0
    for start, stop in edits:
        out += [text[last:start], '0']
        last = stop
    return ''.join(out) + text[last:], count, total


def purge_waveforms(directory):
    """Delete waveform dumps below directory and return the bytes that remain."""
    for pattern in WAVEFORMS:
        for path in Path(directory).rglob(pattern):
            path.unlink(missing_ok=True)
    return sum(p.stat().st_size for pattern in WAVEFORMS for p in Path(directory).rglob(pattern) if p.exists())


def input_file(path):
    """Return the path of a regular, non-symlinked input file or raise OSError."""
    try:
        resolved = safe_path(path)
    except (OSError, ValueError) as error:
        raise OSError(f'Unsafe or missing input {path}: {error}') from error
    if not resolved.is_file():
        raise OSError(f'Input is not a regular file: {path}')
    return resolved


def decompress_gzip(raw):
    """Decompress gzip with a 32 MiB limit; AuditError on corrupt data or oversized payload."""
    buf = io.BytesIO(raw)
    try:
        with gzip.GzipFile(fileobj=buf) as gz:
            result = gz.read(MAX_GZIP_BYTES + 1)
    except (OSError, EOFError, zlib.error) as error:
        raise AuditError(f'corrupt gzip: {error}') from error
    if len(result) > MAX_GZIP_BYTES:
        raise AuditError(f'gzip payload exceeds {MAX_GZIP_BYTES // (1024 * 1024)} MiB')
    return result


def sta_script(inputs, *, spef=None, pocv=False):
    lines = [f'read_liberty {inputs["lib"]}', f'read_verilog {inputs["netlist"]}',
             f'link_design {{{inputs["top"]}}}', f'read_sdc {inputs["sdc"]}',
             # The caller's Liberty and SDC are read in their own units; report in ns afterwards.
             'set_cmd_units -time ns -capacitance pf -resistance kohm']
    if pocv:
        # Set the mode before parasitics are reduced; the reverse order crashes OpenSTA 3.1.0.
        lines += ['sta::set_pocv_mode normal', f'sta::set_pocv_quantile {POCV_QUANTILE}']
    if spef:
        lines += [f'read_spef -coupling_reduction_factor 1.0 {spef}', 'puts ZPSA_ANNOTATION',
                  'report_parasitic_annotation -report_unannotated']
    lines += ['puts ZPSA_PATHS', f'report_checks -path_delay max -group_path_count {PATH_COUNT} -unique_edges_to_endpoint '
                                   '-endpoint_path_count 2 -digits 9', 'puts ZPSA_DONE']
    return '\n'.join(lines) + '\n'


def sta_executable():
    """Return the OpenSTA to run: TOOLS_PREFIX pins it; without one, the build tree's, else the one on PATH."""
    pinned = manifest.executable('sta')
    # PATH serves only if the build tree has nothing there. Anything present (a directory, a dangling link here or
    # above) or a path that cannot be inspected stays selected or raises OSError, so a broken install fails the run.
    if 'TOOLS_PREFIX' in os.environ or any(p.is_symlink() and not p.exists() for p in Path(pinned).parents):
        return pinned
    try:
        os.lstat(pinned)
    except FileNotFoundError:
        found = shutil.which('sta')
        # Absolute: the run changes into its scratch directory, where a relative PATH entry means something else.
        return str(Path(found).absolute()) if found else pinned
    return pinned


def run_sta(work, name, script):
    path = Path(work) / f'{name}.tcl'
    path.write_text(script, encoding='utf-8')
    env = single_thread_env(extra={'HOME': str(work), 'TMPDIR': str(work), 'LC_ALL': 'C', 'TZ': 'UTC'})
    try:
        result = subprocess.run([sta_executable(), '-no_splash', '-exit', '-threads', '1', path.name],
                                cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding='utf-8', errors='replace',
                                timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AuditError(f'OpenSTA {name} did not run: {error}') from error
    log = result.stdout
    (Path(work) / f'{name}.log').write_text(log, encoding='utf-8')
    problems = [m.group(0).strip() for m in WARNING.finditer(log)]
    if result.returncode or problems:
        raise AuditError(f'OpenSTA {name}: ' + (problems[0] if problems else f'exit {result.returncode}'))
    if not log.rstrip().endswith('ZPSA_DONE'):
        raise AuditError(f'OpenSTA {name}: incomplete run')
    return log


def unannotated(log):
    """Count unannotated and partially unannotated drivers/nets in the annotation report."""
    section = log.partition('ZPSA_ANNOTATION')[2].partition('ZPSA_PATHS')[0]
    counts = re.findall(r'(?m)^Found\s+(\d+)\s+(?:[a-z]+\s+)*?unannotated', section)
    if not counts:
        raise AuditError('OpenSTA printed no parasitic annotation report')
    return sum(map(int, counts))


def timed_paths(log):
    """Return [(identity, arrival in ps)], one per 'Startpoint:' block.

    The identity is every line of the block above its data arrival time (start, end, path group, launch and capture
    edges, each pin with its rising/falling edge) without the delay and time columns.
    """
    paths = []
    for block in log.partition('ZPSA_PATHS')[2].split('Startpoint:')[1:]:
        lines = block.splitlines()
        # The first line carrying the label is the path's arrival; it must hold exactly one finite number.
        at = next((i for i, line in enumerate(lines) if 'data arrival time' in line), len(lines))
        label = lines[at] if at < len(lines) else ''
        before, _, after = label.partition('data arrival time')
        found = before.split()
        if len(found) != 1 or after.strip() or not re.fullmatch(NUMBER, found[0]):
            raise AuditError(f'A timed path has no valid data arrival time ({label.strip()!r})')
        identity = tuple(re.sub(rf'^\s*(?:{NUMBER}\s+)+', '', line).strip() for line in lines[:at] if line.strip())
        paths.append((identity, float(found[0]) * 1000.0))
    if not all(math.isfinite(arrival) for _, arrival in paths):
        raise AuditError('Non-finite OpenSTA arrival')
    return paths


def late_arrival_ps(log):
    """Return (worst data arrival in ps, timed path count)."""
    paths = timed_paths(log)
    return (max((arrival for _, arrival in paths), default=0.0), len(paths))


def matched_arrival_ps(paths, identity):
    """Return the arrival of the one path with this identity, or None if it is absent or ambiguous."""
    found = [arrival for other, arrival in paths if other == identity]
    return found[0] if len(found) == 1 else None


def judge(delta, applicable, reason):
    """Map a measured arrival shift to a (verdict, explanation) control result."""
    if not applicable:
        return 'UNSUPPORTED', reason
    if delta is None:
        return 'INCONCLUSIVE', 'the baseline path is not in the perturbed OpenSTA report'
    delta = delta if finite(delta) else 0.0
    return ('PASS' if delta > NOISE_FLOOR_PS else 'FAIL'), f'shift {delta:.6g} ps'


def measure(root, out, netlist, spef, lib, sdc, top, pocv_lib, read_spef):
    """Fill out with the baseline and the three perturbation measurements, run in the scratch root."""
    if not TOP_NAME.fullmatch(top):
        raise AuditError(f'--top must be a plain module name, got {top!r}')
    inputs = {'top': top}
    for key, source in (('netlist', netlist), ('lib', lib), ('sdc', sdc)):
        # The copies are named into the Tcl script, so only a plain suffix is kept.
        suffix = Path(source).suffix
        inputs[key] = f'{key}_in{suffix if re.fullmatch(r"[.][A-Za-z0-9]{1,8}", suffix) else ""}'
        shutil.copyfile(input_file(source), root / inputs[key])
    given = input_file(spef).read_bytes()  # bytes, not text: CRLF inside strings and comments stays
    original = given.decode('utf-8')
    variants = {'base': {}, 'r13': {'res_scale': R_SCALE}, 'cc0': {'drop_coupling': True}}
    stats = {}
    for name, kwargs in variants.items():
        body, stats[name] = rewrite_spef(original, **kwargs)
        (root / f'{name}.spef').write_bytes(given if name == 'base' else body.encode('utf-8'))  # base: the caller's exact bytes

    def timed(name, spef_name, lib_name=None, pocv=False):
        run = dict(inputs, lib=lib_name or inputs['lib'])
        log = run_sta(root, name, sta_script(run, spef=spef_name if read_spef else None, pocv=pocv))
        if read_spef and unannotated(log):
            raise AuditError(f'OpenSTA {name}: unannotated or partially unannotated drivers after read_spef')
        paths = timed_paths(log)
        if name != 'base' and paths and len(paths) != out['metrics']['timed_paths']:
            raise AuditError(f'OpenSTA {name}: {len(paths)} timed paths, the baseline has {out["metrics"]["timed_paths"]}')
        return paths

    def shift(reference, paths):
        """Arrival of the worst reference path minus the arrival of that same path in paths; None if unmatched."""
        identity, arrival = max(reference, key=lambda path: path[1])
        matched = matched_arrival_ps(paths, identity)
        return None if matched is None else matched - arrival

    base_stats = stats['base']
    out['metrics'].update(spef_resistors=base_stats['resistors'], spef_coupling_caps=base_stats['coupling_caps'])
    log = run_sta(root, 'base', sta_script(inputs, spef='base.spef' if read_spef else None))
    if read_spef and unannotated(log):
        raise AuditError('OpenSTA base: unannotated or partially unannotated drivers after read_spef')
    reference = timed_paths(log)
    base, paths = late_arrival_ps(log)
    out['metrics'].update(baseline_arrival_ps=base, timed_paths=paths)
    if paths == 0:
        out['baseline_note'] = '0 timed paths'
        out['controls'] = {c: ('UNSUPPORTED', '0 timed paths') for c in CONTROLS}
        return
    # Each perturbed run is compared on the baseline's worst path itself (start, end, edges, pins), never on
    # whichever path the perturbation makes worst.
    empty = '0 timed paths in the perturbed run'  # a perturbation that times nothing cannot be compared: UNSUPPORTED
    paths = timed('r13', 'r13.spef')
    delta = shift(reference, paths) if paths else None
    if delta is not None:
        out['metrics']['delta_r13_ps'] = delta
    out['controls']['wire_r_1p3x'] = judge(delta, bool(paths), empty)
    paths = timed('cc0', 'cc0.spef')
    delta = shift(reference, paths) if paths else None
    delta = None if delta is None else abs(delta)
    if delta is not None:
        out['metrics']['delta_cc0_ps'] = delta
    out['controls']['cc_zero'] = judge(delta, base_stats['coupling_caps'] > 0 and bool(paths),
                                       empty if base_stats['coupling_caps'] else 'SPEF has 0 coupling capacitors')
    lvf = input_file(pocv_lib or lib).read_text(encoding='utf-8')
    if pocv_lib:
        liberty_sigma(input_file(lib).read_text(encoding='utf-8'))  # sigma groups in --lib are validated too
    _, nonzero, values = liberty_sigma(lvf)
    out['metrics'].update(ocv_sigma_values=values, ocv_sigma_nonzero_values=nonzero)
    delta, timed_lvf = None, True
    if values:
        # A present table that is all zero still runs: it must then FAIL, not look absent.
        (root / 'lvf.lib').write_text(lvf, encoding='utf-8')
        (root / 'lvf_zero.lib').write_text(liberty_sigma(lvf, zero=True)[0], encoding='utf-8')
        with_sigma = timed('lvf', 'base.spef', 'lvf.lib', pocv=True)
        zeroed = timed('lvf0', 'base.spef', 'lvf_zero.lib', pocv=True)
        timed_lvf = bool(with_sigma and zeroed)
        delta = shift(with_sigma, zeroed) if timed_lvf else None
        delta = None if delta is None else -delta
        if delta is not None:
            out['metrics']['delta_lvf_ps'] = delta
    out['controls']['ocv_sigma_zero'] = judge(delta, values > 0 and timed_lvf, 'no ocv_sigma table supplied' if not values else empty)


def audit(netlist, spef, lib, sdc, top, *, pocv_lib=None, read_spef=True):
    """Run OpenSTA on the inputs and three perturbed copies; return controls, metrics and any failure."""
    out = {'controls': {}, 'metrics': {}, 'baseline_note': None, 'failure': None}
    work = tempfile.TemporaryDirectory(prefix='zprobe-sta-')
    root = Path(work.name)
    retained = 0
    try:
        purge_waveforms(root)
        measure(root, out, netlist, spef, lib, sdc, top, pocv_lib, read_spef)
    except (AuditError, ArithmeticError) as error:
        out['failure'] = ('FAIL', str(error) if isinstance(error, AuditError) else f'Numeric conversion failed: {error!r}')
    except (OSError, UnicodeError) as error:
        out['failure'] = ('UNSUPPORTED', f'Unreadable input: {error}')
    finally:
        try:
            retained = purge_waveforms(root)
        finally:
            work.cleanup()
    out['metrics']['waveform_bytes_retained'] = retained
    if retained or root.exists():
        out['failure'] = ('FAIL', 'Temporary OpenSTA data was not removed')
    return out


def aggregate(controls):
    verdicts = [verdict for verdict, _ in controls.values()]
    if 'FAIL' in verdicts:
        return 'FAIL'
    if verdicts and all(v == 'PASS' for v in verdicts):
        return 'PASS'
    return 'INCONCLUSIVE' if 'PASS' in verdicts else 'UNSUPPORTED'


def receipt(case_id, verdict, summary, metrics, controls=()):
    """Build one receipt; controls are (control_id, expected, observed) verdict words."""
    open_items = [c for c, expected, observed in controls if expected != observed]
    record = {
        'schema_version': 1, 'case_id': case_id, 'domain': PROBE_SPEC['domain'], 'verdict': verdict,
        'summary': summary, 'metrics': {k: v for k, v in metrics.items() if finite(v)},
        'limit_ids': list(LIMIT_IDS),
        'levers': [] if verdict == 'PASS' else [f'Repair or supply input for {c}' for c in open_items]
        or ['Repair the flagged input'],
        'indistinguishable_candidates':
            ['Controls the input cannot exercise are not proven'] if verdict == 'INCONCLUSIVE' else [],
        'next_best_probe': {'probe_id': 'sta-audit-full-inputs', 'discriminates': open_items or ['sta-consumption'],
                            'measurement': 'Re-run with a coupled SPEF and an LVF Liberty'}
        if verdict == 'INCONCLUSIVE' else None,
        'consumer_gate': CONSUMER_GATE,
        'negative_controls': [{'control_id': c, 'expected': e, 'observed': o, 'passed': e == o}
                              for c, e, o in controls],
    }
    return validate_receipt(record)


def audit_receipt(flow):
    controls, metrics = flow['controls'], flow['metrics']
    if flow['failure']:
        verdict, why = flow['failure']
        return receipt('sta-audit-failed' if verdict == 'FAIL' else 'sta-audit-unsupported', verdict, why, metrics)
    verdict = 'UNSUPPORTED' if flow['baseline_note'] else aggregate(controls)
    summary = '; '.join(f'{c}={v} ({why})' for c, (v, why) in controls.items())
    return receipt('sta-audit', verdict, summary, metrics, [(c, 'PASS', v) for c, (v, _) in controls.items()])


# --- harvested 7-lane crosstalk and LVF receipts -------------------------------------------------

def number(row, key):
    value = row.get(key) if isinstance(row, dict) else None
    if type(value) is Decimal:  # a number kept as written, so no limit sees a rounded value
        if math.isfinite(float(value)) and bool(float(value)) == bool(value):  # no overflow, no underflow to 0
            return value
    elif finite(value):
        return float(value)
    raise AuditError(f'{key}: expected a finite number, got {value!r}')


def check_lvf_row(row):
    early, late, delay = (number(row, k) for k in ('early_sigma_ps', 'late_sigma_ps', 'delay_sigma_ps'))
    if early < 0 or late < 0:
        raise AuditError('negative early or late sigma')
    if delay <= 0:
        raise AuditError('delay_sigma_ps must be > 0')
    if not 0 <= number(row, 'zero_variation_sigma_ps') <= ZERO_VARIATION_PS:
        raise AuditError('zero-variation control sigma must be within [0, 1e-6] ps')
    if number(row, 'pmos_polarity_ps_per_sigma') <= 0:
        raise AuditError('inverted PMOS spatial polarity')
    stages = row.get('stage_sigma_ps')
    if not isinstance(stages, list) or not stages or not all(map(finite, stages)) or min(stages) < 0:
        raise AuditError('stage_sigma_ps: expected a nonempty list of finite sigmas >= 0')
    rss = math.hypot(*map(float, stages))  # scaled norm: no overflow from squaring
    tolerance = RSS_REL_TOL * rss
    if not all(map(math.isfinite, (rss, tolerance, abs(delay - rss)))):
        raise AuditError('RSS of the stage sigmas is not finite')
    if rss <= 0:
        raise AuditError('stage sigmas are all zero but the path sigma is positive')
    if abs(delay - rss) > tolerance:
        raise AuditError(f'path sigma {delay} differs from RSS of stages {rss}')


EDGES = ('rise', 'fall', 'quiet')
# Numeric evidence for a required control must lie inside the task's limit for it (verdict words are not numeric).
CONTROL_LIMITS = {'zero_variation': (0.0, ZERO_VARIATION_PS)}
# Required controls with one accepted outcome: the deliberately inverted PMOS stimulus must be rejected (FAIL/FAIL).
# An unresolved INCONCLUSIVE/UNSUPPORTED pair does not count as recorded; any other evidence is a FAIL.
CONTROL_OUTCOMES = {'pmos_polarity_inverted': 'FAIL'}
UNRESOLVED = ('INCONCLUSIVE', 'UNSUPPORTED')
# Required controls that state verdict evidence only; a number or an interval is not evidence for them.
TEXT_CONTROLS = ('quiet_aggressor', 'no_coupling', 'pmos_polarity_inverted')


# Collected receipts state limits with their unit (strictly ps) and directions as fixed text. In them each of these
# identifiers accepts only its own form; the stated limit may tighten the canonical one but never relax it.
THRESHOLD = re.compile(rf'<= ?({NUMBER}) ?ps', re.ASCII)
# The canonical limits as the exact decimals written above (the binary 1e-3 is slightly larger than 0.001).
ZERO_VARIATION_LIMIT, ZERO_CC_LIMIT, SI_METRIC_LIMIT = (
    Decimal(repr(limit)) for limit in (ZERO_VARIATION_PS, ZERO_CC_PS, SI_METRIC_TOL_PS))
THRESHOLD_LIMITS = {'zero_variation': ZERO_VARIATION_LIMIT, 'zero_variation_sigma_zero': ZERO_VARIATION_LIMIT,
                    'zero_cc_identical_delay': ZERO_CC_LIMIT}
DIRECTIONS = {'pmos_spatial_sign_ss_correlated': 'slower_at_+20mV', 'si_miller_monotonicity': 'anti>quiet>in_phase',
              'mulu0_mobility_sensitivity': 'slower_at_mulu0=0.85'}
PMOS_DIR_TEXTS = frozenset({'slower_at_+20mV', 'slower_baseline_at_+20mV'})
MULU_DIR_TEXTS = frozenset({'slower_at_mulu0=0.85', 'slower_baseline_at_mulu0=0.85'})
GT_ZERO_PS_RE = re.compile(r'> ?0 ?ps', re.ASCII)


def collected_holds(key, expected, observed):
    """True if a collected control states its documented specification and the observed value satisfies it.

    observed is the value as written (a number is a Decimal); the stated limit is compared as written too.
    """
    if key in THRESHOLD_LIMITS:
        match = THRESHOLD.fullmatch(expected) if isinstance(expected, str) else None
        return bool(match) and type(observed) is Decimal and 0 <= observed <= Decimal(match[1]) <= THRESHOLD_LIMITS[key]
    if key == 'si_miller_monotonicity':
        return expected == 'anti>quiet>in_phase' and observed is True
    if key == 'pmos_spatial_sign_ss_correlated':
        if isinstance(expected, str) and expected in PMOS_DIR_TEXTS:
            return observed is True
        if isinstance(expected, str) and GT_ZERO_PS_RE.fullmatch(expected):
            return type(observed) is Decimal and 0 < float(observed) < math.inf
        return False
    if key == 'mulu0_mobility_sensitivity':
        ok = isinstance(expected, str) and (expected in MULU_DIR_TEXTS or GT_ZERO_PS_RE.fullmatch(expected))
        return ok and type(observed) is Decimal and 0 < float(observed) < math.inf
    return False


def control_key(name):
    """One identifier form for duplicate, limit, outcome and required-control matching."""
    return name.strip().casefold()


REQUIRED_CONTROLS = {'lvf': ('zero_variation', 'pmos_polarity_inverted'), 'si': ('quiet_aggressor', 'no_coupling')}


def check_si_lanes(row):
    """Check 7 lanes against C_eff = C_g + k*C_c and the switching evidence.

    Each lane names the victim edge (rise or fall) and the aggressor edge (rise, fall or quiet). Inside the switching
    window k_miller must follow from them: k < 1 only for the same direction, k > 1 only for the opposite direction,
    k = 1 for a quiet aggressor. A lane outside the window always has k = 1, whatever edge the aggressor makes there.
    Within a matched (C_g, C_c, R, victim edge) group the delay must strictly rise with k, by at least 5 % of the
    modeled coupling-dependent step between neighbours; a zero modeled step is no evidence. One group must span
    k = 0 to k = 2.
    """
    lanes = row.get('lanes') if isinstance(row, dict) else None
    if not isinstance(lanes, list) or len(lanes) != LANES:
        raise AuditError(f'expected {LANES} lanes')
    groups, couples = {}, False
    for lane in lanes:
        cg, cc, r, k = (number(lane, key) for key in ('c_ground_ff', 'c_couple_ff', 'r_ohm', 'k_miller'))
        if min(cg, cc, r) < 0 or not 0 <= k <= 2:
            raise AuditError('lane values out of range')
        aligned = lane.get('window_aligned')
        if type(aligned) is not bool:
            raise AuditError('window_aligned must be true or false')
        if not aligned and k != 1:
            raise AuditError('lane outside the switching window must report k_miller 1')
        victim, aggressor = lane.get('victim_edge'), lane.get('aggressor_edge')
        if victim not in EDGES[:2] or aggressor not in EDGES:
            raise AuditError('victim_edge must be rise or fall and aggressor_edge rise, fall or quiet')
        relation = 'quiet' if aggressor == 'quiet' else 'same' if aggressor == victim else 'opposite'
        if aligned and relation != ('same' if k < 1 else 'opposite' if k > 1 else 'quiet'):
            raise AuditError(f'k_miller {k} contradicts victim {victim} and aggressor {aggressor} switching')
        # C_eff = C_g + k_miller*C_c; a lane outside the switching window sees a quiet aggressor (k=1).
        bound = r * (cg + k * cc) * 1e-3
        observed = number(lane, 'delay_ps')
        if not math.isfinite(bound) or not 0 <= observed <= bound * (1 + SI_REL_TOL):
            raise AuditError(f'lane delay {observed} ps is not within a finite Elmore bound ({bound:.6g} ps)')
        if aligned:
            groups.setdefault((cg, cc, r, victim), []).append((k, observed))
        couples |= cc > 0
    if not couples:
        raise ZeroSamples('0 coupling capacitors in the 7 lanes')
    contrast = False
    for (cg, cc, r, victim), cases in groups.items():
        cases.sort()
        if cc <= 0:
            continue
        solid = True
        for (k0, d0), (k1, d1) in zip(cases, cases[1:]):
            # The modeled step is the coupling-dependent part only (R*C_c*dk), not the ground-loaded delay.
            step = SI_REL_TOL * r * cc * (k1 - k0) * 1e-3
            if k1 <= k0:
                continue
            if step <= 0:
                solid = False  # the step underflowed or R is 0: no evidence from this group
            elif not (d1 - d0 > 0 and d1 - d0 >= step):
                raise AuditError(f'matched {victim}-edge lanes (r={r}, cc={cc}): delay {d0} -> {d1} ps does not rise '
                                 f'with the modeled step as k_miller rises {k0} -> {k1}')
        contrast |= solid and cases[0][0] == 0 and cases[-1][0] == 2
    if not contrast:
        raise AuditError('no aligned matched lanes with R > 0 and C_c > 0 span k_miller 0 (same direction) to '
                         '2 (opposite direction) with a strictly rising delay for one victim edge')


def check_controls(data, written, collected):
    """Validate the harvested negative controls; return (control_id, expected, observed) triples.

    Evidence is a canonical verdict word or a finite number (an interval for expected), or the exact specification of
    a collected control (see collected_holds); any other text is rejected. Expected must be met by observed and the
    control must be recorded as passed. A collected receipt must use the collected form for those controls; a rows
    receipt keeps numbers, intervals and verdict words, and only its zero_variation may also state a "<=... ps" limit.
    written is the same document as data with every number as written.
    """
    controls = data.get('negative_controls')
    if not isinstance(controls, list) or not controls:
        raise ZeroSamples('no harvested negative_controls')
    seen, triples = set(), []
    for index, control in enumerate(controls):
        if not isinstance(control, dict) or set(control) != CONTROL_FIELDS:
            raise AuditError('malformed negative control')
        name, passed = control['control_id'], control['passed']
        if not isinstance(name, str) or not name.strip() or control_key(name) in seen or type(passed) is not bool:
            raise AuditError('malformed or duplicate negative control')
        seen.add(control_key(name))
        expected, observed = control['expected'], control['observed']
        key = control_key(name)
        if key == 'zero_variation':  # the older identifier keeps its numeric and verdict forms everywhere
            own_form = isinstance(expected, str) and expected.startswith('<=')
        else:
            own_form = collected and (key in DIRECTIONS or key in THRESHOLD_LIMITS)
        if own_form:
            if not passed or not collected_holds(key, expected, written['negative_controls'][index]['observed']):
                raise AuditError(f'collected negative control {name} failed: expected {expected!r}, '
                                 f'observed {observed!r}, passed {passed}')
            triples.append((name, *[f'{observed} meets {expected}'] * 2))
            continue
        limit = CONTROL_LIMITS.get(key)
        if limit:
            band = [expected['lower'], expected['upper']] if isinstance(expected, dict) and metric(expected) else [expected]
            for value in band + [observed]:
                if finite(value) and not limit[0] <= value <= limit[1]:
                    raise AuditError(f'negative control {name}: value {value} is outside the limit '
                                     f'[{limit[0]}, {limit[1]}] ps')
        if limit:
            # A numeric control carries numbers (or an interval for expected), or canonical verdict words; other text is no evidence.
            words = [isinstance(v, str) and v.strip().upper() in VERDICTS for v in (expected, observed)]
            if not all(words) and not (finite(observed) and (finite(expected) or isinstance(expected, dict))):
                raise AuditError(f'negative control {name}: requires finite numeric evidence (observed, and expected or '
                                 'an interval) or verdict words')
        if control_key(name) in TEXT_CONTROLS and any(isinstance(v, dict) or finite(v) for v in (expected, observed)):
            raise AuditError(f'negative control {name}: requires verdict evidence, not a number or an interval')
        if isinstance(expected, dict):
            # A numeric control may state its expected value as an interval, as the producer metrics do.
            if not metric(expected) or not finite(observed):
                raise AuditError(f'negative control {name}: an interval needs finite bounds and a finite observed value')
            inside = expected['lower'] <= observed <= expected['upper']
            pair = [f'{observed} within [{expected["lower"]}, {expected["upper"]}]'] * 2 if inside else ['inside', 'outside']
        else:
            pair = []
            for value in (expected, observed):
                if isinstance(value, str) and value.strip().upper() in VERDICTS:
                    pair.append(value.strip().upper())
                elif finite(value):
                    pair.append(value)
                else:
                    raise AuditError(f'negative control {name}: expected and observed must be finite numbers, '
                                     'canonical verdict words or an interval; other text is no evidence')
        if not passed or pair[0] != pair[1]:
            raise AuditError(f'harvested negative control {name} failed: expected {pair[0]}, observed {pair[1]}')
        outcome = CONTROL_OUTCOMES.get(control_key(name))
        if outcome and pair[0] != outcome and pair[0] not in UNRESOLVED:
            raise AuditError(f'negative control {name} must be recorded as {outcome}/{outcome}, got {pair[0]}/{pair[1]}')
        triples.append((name, *pair))
    return triples


def collected_table(entries, fields):
    """Return {name: {field: value}} of a collected table; every value must be a finite number >= 0."""
    if not isinstance(entries, dict):
        raise AuditError('expected an object of named entries')
    table = {name: {f: number(entry, f) for f in fields} for name, entry in entries.items()}
    for name, values in table.items():
        if min(values.values()) < 0:
            raise AuditError(f'{name}: negative value')
    return table


def check_lvf_tables(entries, metrics):
    """Check a collected LVF table and its zero-variation run; return the number of entries.

    early_sigma_ps and late_sigma_ps are optional; if present they must be finite and >= 0.
    """
    if not 0 <= number(metrics, 'zero_var_sigma_ps') <= ZERO_VARIATION_LIMIT:
        raise AuditError('zero_var_sigma_ps must be within [0, 1e-6] ps')
    table = collected_table(entries, ('delay_mean_ps', 'delay_sigma_ps', 'slew_mean_ps', 'slew_sigma_ps'))
    for name, entry in (entries.items() if isinstance(entries, dict) else ()):
        for opt in ('early_sigma_ps', 'late_sigma_ps'):
            if isinstance(entry, dict) and opt in entry and number(entry, opt) < 0:
                raise AuditError(f'{name}: negative {opt}')
        if min(table[name]['delay_mean_ps'], table[name]['delay_sigma_ps']) <= 0:
            raise AuditError(f'{name}: delay_mean_ps and delay_sigma_ps must be > 0')
    if not table:
        raise ZeroSamples('0 lvf_tables entries')
    return len(table)


def check_lvf_constraint_tables(entries, metrics):
    """Check a collected LVF constraint table; return the number of entries.

    baseline_delay_mean_ps > 0, baseline_delay_sigma_ps > 0, constraint_sigma_ps > 0.
    constraint_mean_ps may be any finite number (hold constraints can be negative).
    early_sigma_ps and late_sigma_ps are optional and must be >= 0 when present.
    """
    if not 0 <= number(metrics, 'zero_var_sigma_ps') <= ZERO_VARIATION_LIMIT:
        raise AuditError('zero_var_sigma_ps must be within [0, 1e-6] ps')
    if not isinstance(entries, dict):
        raise AuditError('expected an object of named entries')
    if not entries:
        raise ZeroSamples('0 lvf_constraint_tables entries')
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise AuditError(f'{name}: not an object')
        number(entry, 'constraint_mean_ps')  # finite, any sign
        for field in ('baseline_delay_mean_ps', 'baseline_delay_sigma_ps', 'constraint_sigma_ps'):
            if number(entry, field) <= 0:
                raise AuditError(f'{name}: {field} must be > 0')
        for opt in ('early_sigma_ps', 'late_sigma_ps'):
            if opt in entry and number(entry, opt) < 0:
                raise AuditError(f'{name}: negative {opt}')
    return len(entries)


def check_mode_stats(entries, metrics):
    """Check Miller ordering from the collected mode means themselves; return the number of modes."""
    if 'zero_cc_ctrl_diff_ps' in metrics and not 0 <= number(metrics, 'zero_cc_ctrl_diff_ps') <= ZERO_CC_LIMIT:
        raise AuditError('zero_cc_ctrl_diff_ps must be within [0, 1e-3] ps')
    table = collected_table(entries, ('mean', 'sigma', 'slew_mean_ps'))
    if not table:
        raise ZeroSamples('0 mode_stats entries')
    core = ('anti_phase_worst', 'quiet_ref', 'in_phase_assist', 'glitch_victim_quiet')
    missing = [mode for mode in core if mode not in table]
    if missing:
        raise AuditError(f'missing core modes: {", ".join(missing)}')
    anti, quiet, assist = (table[mode]['mean'] for mode in core[:3])
    if not anti > quiet > assist > 0:
        raise AuditError(f'Miller ordering anti > quiet > in_phase > 0 violated: {anti}, {quiet}, {assist} ps')
    anti, quiet, assist = map(Fraction, (anti, quiet, assist))  # exact: Decimal - and abs() round to 28 digits
    for key, value in (('anti_phase_delay_ps', anti), ('quiet_delay_ps', quiet), ('in_phase_delay_ps', assist),
                       ('si_pushout_ps', anti - quiet), ('si_assist_ps', quiet - assist)):
        if key in metrics and not abs(Fraction(number(metrics, key)) - value) <= Fraction(SI_METRIC_LIMIT):
            raise AuditError(f'metrics.{key} is inconsistent with mode_stats ({float(value):.6g} ps)')
    return len(table)


def check_counts(metrics, collected):
    """A sample or run count that the producer records, in either receipt form, must be above 0.

    A rows receipt may state it as a {lower, upper} interval, like any of its metrics. Its lower bound is judged;
    check_envelope already fails an interval that is malformed or unordered.
    """
    counts = []
    for key in ('n_samples', 'n_runs'):
        if key in metrics:
            interval = not collected and isinstance(metrics[key], dict)
            counts.append(number(metrics[key], 'lower') if interval else number(metrics, key))
    if min(counts, default=1) < 0:
        raise AuditError('negative n_samples or n_runs')
    if 0 in counts:
        raise ZeroSamples('0 samples or runs')


# kind -> (key that marks a collected receipt, its check, the controls it must record)
COLLECTED = {'lvf': ('lvf_tables', check_lvf_tables, ('zero_variation_sigma_zero', 'pmos_spatial_sign_ss_correlated')),
             'si': ('mode_stats', check_mode_stats, ('zero_cc_identical_delay', 'si_miller_monotonicity'))}
# Collected producers omit these descriptive envelope fields; a field that is present is still validated.
ENVELOPE_DEFAULTS = {'summary': 'collected', 'limit_ids': [], 'levers': ['collected'],
                     'indistinguishable_candidates': [], 'next_best_probe': None, 'consumer_gate': 'collected'}


def check_envelope(data, collected=False):
    """Check the producer envelope fields that are present; return (failures, skipped) message lists.

    A collected receipt must always carry its identity, verdict, metrics and controls.
    """
    failures, skipped = [], []
    if collected or 'schema_version' in data or 'case_id' in data:
        try:
            validate_receipt({**ENVELOPE_DEFAULTS, **data} if collected else data)
        except ValueError as error:
            failures.append(f'producer receipt invalid: {error}')
    if 'metrics' in data and not (isinstance(data['metrics'], dict) and all(map(metric, data['metrics'].values()))):
        failures.append('producer metrics must be finite numbers or {lower, upper} intervals')
    if 'verdict' in data:
        word = data['verdict'].strip().upper() if isinstance(data['verdict'], str) else None
        if word not in VERDICTS:
            failures.append(f'producer verdict {data["verdict"]!r} is not one of {", ".join(VERDICTS)}')
        elif word == 'FAIL':
            failures.append('producer verdict is FAIL')
        elif word != 'PASS':
            skipped.append(f'producer verdict is {word}')
    return failures, skipped


def metric(value):
    if isinstance(value, dict):
        return set(value) == {'lower', 'upper'} and all(map(finite, value.values())) and value['lower'] <= value['upper']
    return finite(value)


def same_json(left, right):
    """True if two parsed JSON values agree at every depth; unlike ==, true is not 1.

    int and float compare as finite numbers, any other pair needs one type. It keeps its own stack, because accepted
    JSON nests deeper than Python can recurse.
    """
    stack = [(left, right)]
    while stack:
        a, b = stack.pop()
        if type(a) in (int, float) and type(b) in (int, float):
            if not (finite(a) and finite(b) and a == b):
                return False
        elif type(a) is not type(b):
            return False
        elif isinstance(a, dict):
            if a.keys() != b.keys():
                return False
            stack.extend((a[k], b[k]) for k in a)
        elif isinstance(a, list):
            if len(a) != len(b):
                return False
            stack.extend(zip(a, b))
        elif a != b:
            return False
    return True


def check_rows_lvf_consistency(rows, tables):
    """rows and lvf_tables must have exactly one row per arc key and agree on every value that both record.

    The four delay and slew statistics are required on both sides. An early or late sigma must be on both sides or on
    neither. load_ff, slew_ps and n_samples are compared where both sides record them. A compared value must be a finite
    number: a boolean or an explicit null is a recorded value that fails, not an omitted one.
    A recorded edge must be rise or fall, a recorded pin, related_pin or cell a non-empty string, and one that both
    sides record must be equal. Any other field that both sides record must also agree, in type and value.
    """
    if not (isinstance(rows, list) and isinstance(tables, dict)):
        raise AuditError('malformed rows or lvf_tables')
    if len(rows) != len(tables):
        raise AuditError(f'rows count {len(rows)} != lvf_tables count {len(tables)}')
    seen_arcs = set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise AuditError(f'row {i}: not an object')
        arc = row.get('arc_key')
        if not isinstance(arc, str) or arc not in tables:
            raise AuditError(f'row {i}: arc_key {arc!r} not found in lvf_tables')
        if arc in seen_arcs:
            raise AuditError(f'row {i}: duplicate arc_key {arc!r}')
        seen_arcs.add(arc)
        tbl = tables[arc]
        if not isinstance(tbl, dict):
            raise AuditError(f'lvf_tables entry for {arc!r} is not an object')
        for f in ('edge', 'pin', 'related_pin', 'cell'):
            names = [side[f] for side in (row, tbl) if f in side]
            valid = all(isinstance(v, str) and (v in ('rise', 'fall') if f == 'edge' else v) for v in names)
            if not valid or names[1:] not in ([], names[:1]):
                raise AuditError(f'row {i} ({arc}): {f}: row has {row.get(f, "no value")!r}, '
                                 f'lvf_tables has {tbl.get(f, "no value")!r}')
        required = ('delay_mean_ps', 'delay_sigma_ps', 'slew_mean_ps', 'slew_sigma_ps')
        paired = [f for f in ('early_sigma_ps', 'late_sigma_ps') if f in row or f in tbl]
        shared = [f for f in ('load_ff', 'slew_ps', 'n_samples') if f in row and f in tbl]
        for f in (*required, *paired, *shared):
            if f not in row or f not in tbl or number(row, f) != number(tbl, f):
                raise AuditError(f'row {i} ({arc}): {f}: row has {row.get(f, "no value")}, '
                                 f'lvf_tables has {tbl.get(f, "no value")}')
        for f in sorted(row.keys() & tbl.keys()):
            if not same_json(row[f], tbl[f]):
                raise AuditError(f'arc {arc}: field {f!r} differs between rows and lvf_tables')  # no values: any depth


def check_arc_points(data, written, table_key):
    """Check the operating point, sample count and own key of every LVF arc, in rows and table entries, where recorded.

    A table entry's own arc_key must be the non-empty table key it is stored under, with or without rows.
    load_ff and slew_ps must be finite numbers >= 0 and n_samples an integer >= 0. An arc with 0 samples is no
    evidence, whatever the aggregate count says; that is reported only if no arc has an invalid value.
    """
    unsampled = []
    for name in ('rows', table_key):
        arcs = data.get(name)
        if not isinstance(arcs, (list, dict)):
            continue
        for label in range(len(arcs)) if isinstance(arcs, list) else arcs:
            arc = arcs[label]
            if not isinstance(arc, dict):
                continue  # the table and row checks reject it
            if name == table_key and 'arc_key' in arc and (not label or arc['arc_key'] != label):
                raise AuditError(f'{name}[{label}]: entry names arc_key {arc["arc_key"]!r}')
            for field in ('load_ff', 'slew_ps'):
                if field in arc and number(written[name][label], field) < 0:
                    raise AuditError(f'{name}[{label}]: negative {field}')
            if 'n_samples' in arc:
                samples = arc['n_samples']  # as parsed: a literal such as 24.0 is not an integer
                if type(samples) is not int or samples < 0:
                    raise AuditError(f'{name}[{label}]: n_samples must be an integer >= 0, got {samples!r}')
                if not samples:
                    unsampled.append(f'{name}[{label}]')
    if unsampled:
        raise ZeroSamples(f'0 samples recorded on {len(unsampled)} arc record(s), first {unsampled[0]}')


def evaluate_table(path, kind):
    """Return (verdict, summary, metrics, controls, provenance) for a harvested JSON receipt file.

    Failures (a failed row, control or producer verdict) take precedence over zero-sample inputs (UNSUPPORTED):
    the controls and the envelope are examined even when there are no rows. An unreadable or missing file raises
    OSError (UNSUPPORTED, exit 2). Numbers are decoded strictly: NaN, infinity and overflowing literals fail.
    provenance is {'source_case_id': ..., 'source_sha256': ...} for collected receipts, else None.
    """
    raw = input_file(path).read_bytes()
    if raw[:2] == GZIP_MAGIC or str(path).lower().endswith('.gz'):
        try:
            raw = decompress_gzip(raw)
        except AuditError as error:
            return 'FAIL', f'{kind}: {error}', {}, [], None
    source_sha256 = hashlib.sha256(raw).hexdigest()
    try:
        data = parse_strict_json(raw, kind)
        # The same, now validated, document with every number as written, for the limit checks.
        written = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    except ValueError as error:
        return 'FAIL', f'{kind}: unreadable or non-finite JSON ({error})', {}, [], None
    if not isinstance(data, dict):
        return 'FAIL', f'{kind}: expected a JSON object', {}, [], None
    key, check_collected, required = COLLECTED[kind]
    # For LVF receipts, also accept lvf_constraint_tables when lvf_tables is absent.
    if kind == 'lvf' and key not in data and 'lvf_constraint_tables' in data:
        key, check_collected = 'lvf_constraint_tables', check_lvf_constraint_tables
    collected = key in data
    source_case_id = data.get('case_id') if isinstance(data.get('case_id'), str) else None
    provenance = {'source_case_id': source_case_id, 'source_sha256': source_sha256} if collected else None
    failures, skipped = check_envelope(data, collected)
    failures, skipped = [f'{kind}: {m}' for m in failures], [f'{kind}: {m}' for m in skipped]
    if 'sha256' in data:
        sha_field = data.get('sha256')
        if not isinstance(sha_field, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', sha_field):
            failures.append(f'{kind}: sha256 field is not a valid 64-hex string')
        else:
            # Producers sign the compact body without the newline with which canonical_json ends a file.
            body = canonical_json({k: v for k, v in data.items() if k != 'sha256'})[:-1]
            actual = hashlib.sha256(body).hexdigest()
            # The digest covers binary floats; the limit checks read numbers as written, so both must be equal.
            covered = json.loads(body, parse_float=Decimal, parse_int=Decimal)
            if actual != sha_field.lower():
                failures.append(f'{kind}: sha256 body digest mismatch '
                                f'(recorded={sha_field[:12]}, actual={actual[:12]})')
            elif not same_json(covered, {k: v for k, v in written.items() if k != 'sha256'}):
                failures.append(f'{kind}: sha256 body digest mismatch '
                                f'(recorded={sha_field[:12]}, a number is written beyond the precision it covers)')
    rows, count = data.get('rows'), 0
    produced = written['metrics'] if isinstance(written.get('metrics'), dict) else {}
    try:
        check_counts(produced, collected)
    except ZeroSamples as error:
        skipped.append(f'{kind}: {error}')
    except AuditError as error:
        failures.append(f'{kind}: {error}')
    if kind == 'lvf':
        try:
            check_arc_points(data, written, key)
        except ZeroSamples as error:
            skipped.append(f'{kind}: {error}')
        except AuditError as error:
            failures.append(f'{kind}: {error}')
    if collected:
        has_rows = isinstance(rows, list) and rows
        if has_rows and key == 'lvf_tables':
            try:
                check_rows_lvf_consistency(written.get('rows', []), written[key])
            except AuditError as error:
                failures.append(f'{kind} rows/lvf_tables: {error}')
        elif rows not in (None, []):
            failures.append(f'{kind}: a receipt carries rows or {key}, not both')
        if produced.get('waveform_bytes_retained', 0) != 0:
            failures.append(f'{kind}: producer retained waveform bytes')
        try:
            count = check_collected(written[key], produced)
        except ZeroSamples as error:
            skipped.append(f'{kind}: {error}')
        except AuditError as error:
            failures.append(f'{kind} {key}: {error}')
    else:
        required = REQUIRED_CONTROLS[kind]
        if not isinstance(rows, list) or not rows:
            skipped.append(f'{kind}: 0 rows')
            rows = []
        check, count = check_lvf_row if kind == 'lvf' else check_si_lanes, len(rows)
        for index, row in enumerate(rows):
            try:
                check(row)
            except ZeroSamples as error:
                skipped.append(f'{kind} row {index}: {error}')
            except AuditError as error:
                failures.append(f'{kind} row {index}: {error}')
    triples = []
    try:
        triples = check_controls(data, written, collected)
    except ZeroSamples as error:
        skipped.append(f'{kind}: {error}')
    except AuditError as error:
        failures.append(f'{kind}: {error}')
    metrics = {'rows': count}
    # An unresolved (INCONCLUSIVE/UNSUPPORTED) pair does not establish any required control.
    recorded = {control_key(n) for n, e, _ in triples if e not in UNRESOLVED}
    missing = [c for c in required if c not in recorded]
    if missing and not failures and count:
        skipped.append(f'{kind}: required controls not recorded: {", ".join(missing)}')
    triples = [(f'{kind}:{name}', e, o) for name, e, o in triples]
    if failures:
        return 'FAIL', '; '.join(failures), metrics, triples, provenance
    if skipped:
        return 'UNSUPPORTED', '; '.join(skipped), metrics, triples, provenance
    return 'PASS', f'{kind}: {count} {key + " entries" if collected else "rows"} consistent', metrics, triples, provenance


# --- self-calibration fixture --------------------------------------------------------------------

FIXTURE_LIB = """library (zp_cal) {
  delay_model : table_lookup; time_unit : "1ns"; voltage_unit : "1V"; capacitive_load_unit (1,pf);
  input_threshold_pct_rise : 50; input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50; output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20; slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_rise : 80; slew_upper_threshold_pct_fall : 80;
  lu_table_template (dly) { variable_1 : input_net_transition; variable_2 : total_output_net_capacitance;
    index_1 ("0.01, 1.0"); index_2 ("0.001, 1.0"); }
  cell (INV_X1) {
    pin (A) { direction : input; capacitance : 0.002; }
    pin (Y) { direction : output; function : "!A";
      timing () { related_pin : "A"; timing_sense : negative_unate;
        cell_rise (dly) { values ("0.050, 0.150", "0.060, 0.160"); }
        cell_fall (dly) { values ("0.050, 0.150", "0.060, 0.160"); }
        rise_transition (dly) { values ("0.020, 0.120", "0.030, 0.130"); }
        fall_transition (dly) { values ("0.020, 0.120", "0.030, 0.130"); }
        ocv_sigma_cell_rise (scalar) { sigma_type : early_and_late; values ("0.005"); }
        ocv_sigma_cell_fall (scalar) { sigma_type : early_and_late; values ("0.005"); }
      }
    }
  }
}
"""
FIXTURE_NETLIST = """module chain3(input a, output y);
wire n1, n2;
INV_X1 u1(.A(a), .Y(n1));
INV_X1 u2(.A(n1), .Y(n2));
INV_X1 u3(.A(n2), .Y(y));
endmodule
"""
FIXTURE_SDC = """create_clock -name ck -period 2
set_input_delay 0 -clock ck [get_ports a]
set_output_delay 0 -clock ck [get_ports y]
set_load 0.002 [get_ports y]
"""
FIXTURE_SPEF = """*SPEF "IEEE 1481-1998"
*DESIGN "chain3"
*DATE "2000-01-01"
*VENDOR "ZPDK45"
*PROGRAM "sta-audit"
*VERSION "1"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
*D_NET a 0.010
*CONN
*P a I
*I u1:A I
*CAP
1 a 0.005
2 u1:A 0.005
*RES
1 a u1:A 400
*END
*D_NET n1 0.040
*CONN
*I u1:Y O
*I u2:A I
*CAP
1 u1:Y 0.005
2 u2:A 0.005
3 u1:Y u2:Y 0.015
4 u2:A u3:A 0.015
*RES
1 u1:Y u2:A 800
*END
*D_NET n2 0.040
*CONN
*I u2:Y O
*I u3:A I
*CAP
1 u2:Y 0.005
2 u3:A 0.005
3 u2:Y u1:Y 0.015
4 u3:A u2:A 0.015
*RES
1 u2:Y u3:A 800
*END
*D_NET y 0.010
*CONN
*I u3:Y O
*P y O
*CAP
1 u3:Y 0.005
2 y 0.005
*RES
1 u3:Y y 400
*END
"""


def write_fixture(directory, *, coupled=True, ohms=True):
    root = Path(directory)
    spef = FIXTURE_SPEF
    if not coupled:
        spef = rewrite_spef(spef, drop_coupling=True)[0]
    if not ohms:
        spef = rewrite_spef(spef, res_scale=0.0)[0]
    paths = dict(netlist=root / 'chain3.v', spef=root / 'chain3.spef', lib=root / 'zp_cal.lib',
                 sdc=root / 'chain3.sdc')
    for key, text in (('netlist', FIXTURE_NETLIST), ('spef', spef), ('lib', FIXTURE_LIB), ('sdc', FIXTURE_SDC)):
        paths[key].write_text(text, encoding='utf-8')
    return paths


def self_calibrate():
    """Run the fixture: the real flow must pass every control and each broken flow must be caught."""
    metrics, controls = {'waveform_bytes_retained': 0}, []
    with tempfile.TemporaryDirectory(prefix='zprobe-cal-') as scratch:
        for name, fixture, options in (('coupled', {}, {}), ('blind', {}, {'read_spef': False}),
                                       ('uncoupled', {'coupled': False}, {}), ('zero_r', {'ohms': False}, {})):
            (Path(scratch) / name).mkdir()
            paths = write_fixture(Path(scratch) / name, **fixture)
            flow = audit(paths['netlist'], paths['spef'], paths['lib'], paths['sdc'], 'chain3', **options)
            metrics['waveform_bytes_retained'] += flow['metrics']['waveform_bytes_retained']
            if flow['failure']:
                controls.append((f'{name}_fixture_runs', 'PASS', flow['failure'][0]))
                continue
            seen = {c: v for c, (v, _) in flow['controls'].items()}
            if name == 'coupled':
                metrics.update(flow['metrics'], waveform_bytes_retained=metrics['waveform_bytes_retained'])
                controls += [(c, 'PASS', v) for c, v in seen.items()]
            elif name == 'blind':
                controls.append(('blind_flow_without_read_spef', 'FAIL', aggregate(flow['controls'])))
            elif name == 'uncoupled':
                controls.append(('uncoupled_spef_cc_zero', 'UNSUPPORTED', seen['cc_zero']))
            else:
                controls.append(('zero_resistance_wire_r_1p3x', 'FAIL', seen['wire_r_1p3x']))
    return metrics, controls


def run_mode(args):
    """Return the receipt for the one mode the arguments select."""
    if args.self_calibrate:
        metrics, controls = self_calibrate()
        ok = all(e == o for _, e, o in controls)
        return receipt('sta-audit-self-calibrate', 'PASS' if ok else 'FAIL',
                       'OpenSTA fixture: ' + ', '.join(f'{c}={o}' for c, _, o in controls), metrics, controls)
    tables = [(kind, getattr(args, f'{kind}_table')) for kind in ('si', 'lvf')
              if getattr(args, f'{kind}_table') is not None]
    if tables:
        results = []
        for kind, path in tables:
            try:
                results.append(evaluate_table(path, kind))
            except (OSError, UnicodeError) as error:
                if len(tables) == 1:
                    raise
                # An unreadable companion table is UNSUPPORTED; the other table is still judged, so a FAIL survives.
                results.append(('UNSUPPORTED', f'{kind}: unreadable input: {error}', {}, [], None))
        rank = {'FAIL': 0, 'UNSUPPORTED': 1, 'PASS': 2}
        verdict = min((r[0] for r in results), key=rank.get)
        controls = [(f'{kind}_table', 'PASS', r[0]) for (kind, _), r in zip(tables, results)]
        controls += [triple for r in results for triple in r[3]]
        # Table checks create no scratch files, so no waveform bytes can remain.
        metrics = {f'{kind}_rows': r[2].get('rows', 0) for (kind, _), r in zip(tables, results)}
        rec = receipt('sta-audit-tables', verdict, '; '.join(r[1] for r in results),
                      dict(metrics, waveform_bytes_retained=0), controls)
        provenances = [r[4] for r in results if r[4]]
        if len(provenances) == 1:
            p = provenances[0]
            rec['source_case_id'] = p['source_case_id']
            rec['source_sha256'] = p['source_sha256']
            if p['source_case_id']:
                rec['case_id'] = f'sta-audit:{p["source_case_id"]}:{p["source_sha256"][:12]}'
        elif provenances:
            for i, p in enumerate(provenances):
                rec[f'source_case_id_{i}'] = p['source_case_id']
                rec[f'source_sha256_{i}'] = p['source_sha256']
            ids = [p['source_case_id'] for p in provenances if p.get('source_case_id')]
            if ids:
                shas = [p['source_sha256'][:12] for p in provenances if p.get('source_case_id')]
                rec['case_id'] = 'sta-audit:' + ':'.join(ids) + ':' + ':'.join(shas)
        return rec
    return audit_receipt(audit(args.netlist, args.spef, args.lib, args.sdc, args.top, pocv_lib=args.pocv_lib,
                               read_spef=not args.no_read_spef))


def output_path(out, inputs=()):
    """Validate --out before any work: not a waveform name, not an input, no symlinks, parent exists, regular file."""
    path = Path(out)
    if not out.strip() or any(fnmatch.fnmatch(path.name.lower(), pattern) for pattern in WAVEFORMS):
        raise ValueError('--out must be nonempty and must not use a .raw or .dat name')
    safe = safe_path(path, allow_missing=True)
    if not safe.parent.is_dir() or (safe.exists() and not safe.is_file()):
        raise ValueError(f'--out parent directory missing or target is not a regular file: {out}')
    for source in inputs:
        if safe.exists() and Path(source).exists() and os.path.samefile(safe, source):
            raise ValueError(f'--out must not overwrite the input {source}')
    return safe


def main(argv=None):
    parser = argparse.ArgumentParser(prog='checks.probes.sta_audit', description=__doc__.splitlines()[0],
                                     allow_abbrev=False)
    for flag in ('netlist', 'spef', 'lib', 'sdc', 'top', 'pocv-lib', 'si-table', 'lvf-table', 'out'):
        parser.add_argument('--' + flag)
    parser.add_argument('--self-calibrate', action='store_true')
    parser.add_argument('--no-read-spef', action='store_true', help='negative control: omit read_spef')
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return 2 if error.code else 0
    flow_args = [args.netlist, args.spef, args.lib, args.sdc, args.top]
    given = [v for v in flow_args + [args.pocv_lib, args.si_table, args.lvf_table, args.out] if v is not None]
    if not all(v.strip() for v in given):
        print('An option was given an empty value', file=sys.stderr)
        return 2
    if args.top is not None and not TOP_NAME.fullmatch(args.top):
        print(f'--top must be a plain module name, got {args.top!r}', file=sys.stderr)
        return 2
    modes = [args.self_calibrate, args.si_table is not None or args.lvf_table is not None,
             args.no_read_spef or args.pocv_lib is not None or any(v is not None for v in flow_args)]
    if sum(modes) != 1 or (modes[2] and None in flow_args):
        print('Choose --self-calibrate, --si-table/--lvf-table, or all of --netlist --spef --lib --sdc --top '
              '(--pocv-lib and --no-read-spef only with the flow)', file=sys.stderr)
        return 2
    try:
        sources = [v for v in flow_args[:4] + [args.pocv_lib, args.si_table, args.lvf_table] if v is not None]
        target = output_path(args.out, sources) if args.out is not None else None
    except (OSError, ValueError) as error:
        print(f'Invalid --out: {error}', file=sys.stderr)
        return 2
    try:
        record = run_mode(args)
    except AuditError as error:
        record = receipt('sta-audit-failed', 'FAIL', str(error), {'waveform_bytes_retained': 0})
    except ArithmeticError as error:
        record = receipt('sta-audit-failed', 'FAIL', f'Numeric conversion failed: {error!r}', {'waveform_bytes_retained': 0})
    except (OSError, UnicodeError) as error:
        record = receipt('sta-audit-unsupported', 'UNSUPPORTED', f'Unreadable input: {error}',
                         {'waveform_bytes_retained': 0})
    text = json.dumps(record, sort_keys=True, indent=1, allow_nan=False) + '\n'
    if target:
        try:
            target.write_text(text, encoding='utf-8')
        except OSError as error:
            print(f'Cannot write --out: {error}', file=sys.stderr)
            return 2
    print(text, end='')
    return {'PASS': 0, 'INCONCLUSIVE': 0, 'FAIL': 1, 'UNSUPPORTED': 2}[record['verdict']]
