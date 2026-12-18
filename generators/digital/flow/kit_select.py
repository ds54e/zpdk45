# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select the standard-cell profile (and its view files) for a kit version.

Kit 5.0 and later use the Euler v2 library; earlier kits keep the legacy one.
The module is written in Python 3.9 syntax (the dialect of KLayout's Python); it
carries its own small strict JSON reader and imports nothing from the tools.
"""
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import struct


MAX_DEPTH = 999            # the fixed nesting bound of tools.strict_io.MAX_JSON_DEPTH (a test pins equality)
MAX_NODES = 1000000


def check_metadata(value, label):
    """Bound and screen parsed or in-memory metadata without recursion.

    Raises ValueError for a non-finite float, nesting deeper than MAX_DEPTH (a cyclic structure
    always exceeds it, and is also named), or an absurd node count.
    """
    stack, onpath, nodes = [(value, 1, False)], set(), 0
    while stack:
        item, depth, leaving = stack.pop()
        if leaving:
            onpath.discard(id(item))
            continue
        nodes += 1
        if nodes > MAX_NODES:
            raise ValueError(f'{label}: too many values')
        if type(item) is float and not math.isfinite(item):
            raise ValueError(f'{label}: non-finite number')
        if isinstance(item, (dict, list, tuple)):
            if id(item) in onpath:
                raise ValueError(f'{label}: cyclic structure')
            if depth > MAX_DEPTH:
                raise ValueError(f'{label}: nesting exceeds {MAX_DEPTH} levels')
            onpath.add(id(item))
            stack.append((item, depth, True))
            stack.extend((child, depth + 1, False) for child in (item.values() if isinstance(item, dict) else item))


def parse_strict_json(raw, label):
    """Parse JSON bytes, rejecting duplicate keys, NaN/Infinity, non-finite numbers and deep nesting (stdlib only)."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate key {key!r}')
            result[key] = value
        return result

    def reject_constant(token):
        raise ValueError(f'non-standard constant {token}')

    def finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError(f'non-finite number {token}')
        return value

    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant,
                           parse_float=finite_float)
        check_metadata(value, 'JSON')
    except (ValueError, RecursionError) as error:
        raise ValueError(f'{label}: invalid JSON ({error})') from error
    return value


EULER_V2 = 'euler_v2'
LEGACY = 'legacy_v45'
EULER_FIRST = (5, 0)
# Releases any marker, with or without a selectable pair, may name; raise it when a later release exists.
KNOWN = ('3.0', '4.0', '4.5', '5.0', '5.5', '6.0')
LIBRARY = Path('libs.ref/zpdk45_std')
MARKER = Path('tech/kit.json')
# Cells that only the Euler v2 library provides; a 5.0 marker over old views is refused.
EULER_ONLY_CELLS = ('FA_X1', 'SDFFR_X1')
# Masters the Euler v2 library adds beyond the legacy inventory (a legacy SPICE view must not define them).
LATER_RELEASE_MASTERS = ('CLKBUF_X4', *EULER_ONLY_CELLS)
# LEF SYMMETRY words the reader accepts: mirror in X or Y, or a quarter turn.
LEF_SYMMETRY_WORDS = ('X', 'Y', 'R' + str(90))
_VERSION = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')
_SPICE_IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_]*')
_LIBERTY_WORD = re.compile(r'[^\s{}():;,"\\]+')
_LIBERTY_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.$-]*')
_LIBERTY_CONTINUATION = re.compile(r'\\[ \t]*\r?\n')
_LIBERTY_STRING = re.compile(r'"(?:\\.|[^"\\])*"', re.S)
# GDSII record types and their data types (0 none, 1 bits, 2 int16, 3 int32, 4 real4, 5 real8, 6 ascii).
GDS_DATA = {0x00: 2, 0x01: 2, 0x02: 6, 0x03: 5, 0x04: 0, 0x05: 2, 0x06: 6, 0x07: 0, 0x08: 0, 0x09: 0, 0x0A: 0,
            0x0B: 0, 0x0C: 0, 0x0D: 2, 0x0E: 2, 0x0F: 3, 0x10: 3, 0x11: 0, 0x12: 6, 0x13: 2, 0x14: 0, 0x15: 0,
            0x16: 2, 0x17: 1, 0x19: 6, 0x1A: 1, 0x1B: 5, 0x1C: 5, 0x1F: 6, 0x20: 6, 0x21: 2, 0x22: 2, 0x23: 6,
            0x24: 6, 0x25: 2, 0x26: 1, 0x27: 3, 0x2A: 2, 0x2B: 2, 0x2C: 6, 0x2D: 0, 0x2E: 2, 0x2F: 3, 0x30: 3,
            0x31: 3, 0x32: 2, 0x33: 2, 0x34: 1, 0x35: 3, 0x36: 2, 0x37: 6, 0x38: 0, 0x39: 2, 0x3A: 6}
GDS_SIZE = {0: 1, 1: 2, 2: 2, 3: 4, 4: 4, 5: 8, 6: 1}
HEADER, BGNLIB, LIBNAME, UNITS, ENDLIB, BGNSTR, STRNAME, ENDSTR = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07
BOUNDARY, PATH, SREF, AREF, TEXT, NODE, BOX = 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x15, 0x2D
ENDEL, XY, WIDTH, SNAME = 0x11, 0x10, 0x0F, 0x12
GDS_ELEMENTS = (BOUNDARY, PATH, SREF, AREF, TEXT, NODE, BOX)
# Element grammar: the slots of each element in stream order, (record types, required, repeatable).
_LAYER, _DATATYPE, _TEXTTYPE, _NODETYPE, _BOXTYPE = 0x0D, 0x0E, 0x16, 0x2A, 0x2E
_FLAGS, _PLEX, _PATHTYPE, _BGNEXTN, _ENDEXTN = (0x26, 0x2F, 0x21, 0x30, 0x31)
_COLROW, _PRESENTATION, _STRING, _STRANS, _MAG, _ANGLE, _PROPATTR, _PROPVALUE = (
    0x13, 0x17, 0x19, 0x1A, 0x1B, 0x1C, 0x2B, 0x2C)
# Records that carry exactly one value: a short or empty body is malformed (KLayout reads none of them).
GDS_FIXED = {kind: 2 for kind in (_LAYER, _DATATYPE, _TEXTTYPE, _NODETYPE, _BOXTYPE, _FLAGS, _PATHTYPE, _PRESENTATION,
                                  _STRANS, _PROPATTR)}
GDS_FIXED.update({_COLROW: 4, WIDTH: 4, _PLEX: 4, _BGNEXTN: 4, _ENDEXTN: 4, _MAG: 8, _ANGLE: 8})
_HEAD = (((_FLAGS,), False, False), ((_PLEX,), False, False))
_TAIL = (((_PROPATTR, _PROPVALUE), False, True),)
_PLACED = (((_STRANS,), False, False), ((_MAG,), False, False), ((_ANGLE,), False, False))
GDS_GRAMMAR = {
    BOUNDARY: _HEAD + (((_LAYER,), True, False), ((_DATATYPE,), True, False), ((XY,), True, False)) + _TAIL,
    PATH: _HEAD + (((_LAYER,), True, False), ((_DATATYPE,), True, False), ((_PATHTYPE,), False, False),
                   ((WIDTH,), False, False), ((_BGNEXTN,), False, False), ((_ENDEXTN,), False, False),
                   ((XY,), True, False)) + _TAIL,
    SREF: _HEAD + (((SNAME,), True, False),) + _PLACED + (((XY,), True, False),) + _TAIL,
    AREF: _HEAD + (((SNAME,), True, False),) + _PLACED + (((_COLROW,), True, False), ((XY,), True, False)) + _TAIL,
    TEXT: _HEAD + (((_LAYER,), True, False), ((_TEXTTYPE,), True, False), ((_PATHTYPE,), False, False),
                   ((WIDTH,), False, False), ((_PRESENTATION,), False, False)) + _PLACED
          + (((XY,), True, False), ((_STRING,), True, False)) + _TAIL,
    NODE: _HEAD + (((_LAYER,), True, False), ((_NODETYPE,), True, False), ((XY,), True, False)) + _TAIL,
    BOX: _HEAD + (((_LAYER,), True, False), ((_BOXTYPE,), True, False), ((XY,), True, False)) + _TAIL,
}
# Library-preamble records KLayout reads between LIBNAME and UNITS (it refuses TAPENUM, STRCLASS and the like there):
# the exact body size, or None for a nonempty string. REFLIBS, FONTS, ATTRTABLE, MASK, SRFNAME; GENERATIONS, FORMAT,
# LIBDIRSIZE; ENDMASKS. LIBDIRSIZE and SRFNAME may also stand between BGNLIB and LIBNAME.
GDS_LIBRARY_RECORDS = {0x1F: None, 0x20: None, 0x23: None, 0x37: None, 0x3A: None, 0x22: 2, 0x36: 2, 0x39: 2, 0x38: 0}


def parse_version(tag, label='kit version', known=None):
    """Return (major, minor); a tuple `known` of tags restricts which canonical versions are accepted."""
    if type(tag) is not str or not _VERSION.fullmatch(tag):
        raise ValueError(f'{label}: expected a MAJOR.MINOR string, got {tag!r}')
    if known is not None and tag not in known:
        raise ValueError(f'{label}: unknown kit version {tag!r}')
    return tuple(int(part) for part in tag.split('.'))


def selectable(config, label='kit config'):
    """Return the selectable releases of a source marker, or None without them.

    The list contains at least two known releases in increasing order. The installed flow can only name a release
    of `KNOWN`, so the source and the installed consumer apply one rule.
    """
    for field in ('components', 'inherited'):          # the declarations the release reader indexes
        if field in config and (type(config[field]) is not list or not all(type(item) is dict for item in config[field])):
            raise ValueError(f'{label}: {field} must be a list of objects')
        for item in config.get(field, ()):              # an explicit release is read by the release reader
            for key in ('files', 'installed'):          # the cold-start copy reads both keys of both fields
                needed = field == 'components' and key == 'installed' and item.get('required')
                if (key in item or needed) and not (type(item.get(key)) is list and all(
                        type(path) is str and path and not path.startswith('/') for path in item[key])):
                    raise ValueError(f'{label}: {field} {key} must be a list of relative path strings')
            if 'release' in item and not (type(item['release']) is str and re.fullmatch(r'v?\d+\.\d+', item['release'])):
                raise ValueError(f'{label}: {field} release {item["release"]!r} is not a release version')
    devices = config.get('non_mos_devices')
    if 'non_mos_devices' in config and (type(devices) is not list or not all(
            type(name) is str and re.fullmatch(r'[a-z][a-z0-9_]*', name) for name in devices)):
        raise ValueError(f'{label}: invalid non_mos_devices list')
    if 'thkox_body_modes' in config and config['thkox_body_modes'] not in (['tied'], ['tied', 'separate']):
        raise ValueError(f"{label}: thkox_body_modes must be ['tied'] or ['tied', 'separate']")
    reader = config.get('extended_reader_from')       # the release readers treat an absent or null boundary alike
    if reader is not None and not (type(reader) is str and re.fullmatch(r'v?\d+\.\d+', reader)):
        raise ValueError(f'{label}: extended_reader_from {reader!r} is not a release version')
    if 'selectable_versions' not in config:
        if 'components' in config:           # a source marker: the release reader requires its pair
            raise ValueError(f'{label}: components without selectable_versions')
        return None
    pair = config['selectable_versions']
    if type(pair) is not list or len(pair) < 2:
        raise ValueError(f'{label}: selectable_versions must list at least two versions')
    numbers = [parse_version(tag, f'{label} selectable version', KNOWN) for tag in pair]
    if any(low >= high for low, high in zip(numbers, numbers[1:])):
        raise ValueError(f'{label}: selectable_versions must be in increasing release order')
    return pair


def supported(tag, pair, label):
    """Parse `tag`; it must be in the marker's own pair (itself known), or among the known releases when there is none."""
    value = parse_version(tag, label)
    if tag not in (KNOWN if pair is None else pair):
        raise ValueError(f'{label}: unknown or unselectable kit version {tag!r}')
    return value


def view_paths(root=None):
    """Return the four view locations, relative when no kit root is given."""
    base = Path(root) if root is not None else Path()
    library = base/LIBRARY
    return {'lef': library/'lef/zpdk45_std.lef', 'gds': library/'gds',
            'liberty': library/'liberty', 'spice': library/'cdl/zpdk45_std.cdl'}


def read_regular(path):
    """Bytes of a regular, non-link file; the type is judged before opening, so a pipe or device never blocks."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(f'not a regular file: {path}')
    return Path(path).read_bytes()


def _read_text(path, what, label='Euler v2'):
    try:
        return read_regular(path).decode('utf-8')
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f'{label} view missing or unreadable: {what} ({path})') from error


def _gds_records(data):
    """Yield (type, body) of each record; raise ValueError for a malformed or unknown record."""
    position = 0
    while position < len(data):
        if position + 4 > len(data):
            raise ValueError('truncated record header')
        length, kind, form = struct.unpack('>HBB', data[position:position + 4])
        if length < 4 or length % 2 or position + length > len(data):
            raise ValueError(f'malformed record at byte {position}')
        if GDS_DATA.get(kind) != form:
            raise ValueError(f'record type {kind:#04x} with data type {form} at byte {position}')
        body = data[position + 4:position + length]
        if len(body) % GDS_SIZE[form] or (form == 0 and body):
            raise ValueError(f'record {kind:#04x} has a body of the wrong size at byte {position}')
        yield kind, body
        position += length
        if kind == ENDLIB:
            if any(data[position:]):
                raise ValueError('data after ENDLIB')
            return
    raise ValueError('no ENDLIB record (truncated or empty)')


def _real8(body):
    """Value of one 8-byte GDSII excess-64 base-16 real."""
    head, mantissa = body[0], int.from_bytes(body[1:], 'big')
    return (-1 if head & 0x80 else 1) * mantissa / 2 ** 56 * 16.0 ** ((head & 0x7F) - 64)


def _drawn(kind, body, width):
    """True when an element's coordinates (int32 pairs) enclose or stroke a nonempty area."""
    points = struct.unpack('>%di' % (len(body) // 4), body)
    if len(points) % 2 or not points:
        return False
    xs, ys = points[0::2], points[1::2]
    wide, high = max(xs) - min(xs), max(ys) - min(ys)
    if kind in (BOUNDARY, BOX):
        # shoelace formula: twice the signed area
        twice = sum(x0 * y1 - x1 * y0 for x0, y0, x1, y1 in zip(xs, ys, xs[1:], ys[1:]))
        return len(xs) >= 4 and (xs[0], ys[0]) == (xs[-1], ys[-1]) and wide > 0 and high > 0 and abs(twice) > 0
    return kind == PATH and len(xs) >= 2 and width > 0 and (wide > 0 or high > 0)


def _gds_problem(data, name):
    """Walk the records of a GDSII stream; return why it is unusable, or None.

    The stream must follow the library grammar (HEADER, BGNLIB, LIBNAME, UNITS, structures
    with a leading STRNAME and balanced elements, ENDLIB), have exactly one top structure called `name`,
    and that top must draw something (as the flow's master loader requires).
    """
    state, current, element, structures, order = 'header', None, None, {}, []
    try:
        for index, (kind, body) in enumerate(_gds_records(data)):
            if state == 'header':
                if index > 1 and kind == LIBNAME and body.rstrip(b'\0'):
                    state = 'units'
                elif not ((index, kind, len(body)) in ((0, HEADER, 2), (1, BGNLIB, 24)) or index > 1 and (
                        kind == 0x39 and len(body) == 2 or kind == 0x3A and body.rstrip(b'\0'))):
                    raise ValueError('does not start with HEADER, BGNLIB and LIBNAME')
            elif state == 'units':
                if kind == UNITS and len(body) == 16:
                    if not all(math.isfinite(unit) and unit > 0 for unit in (_real8(body[:8]), _real8(body[8:]))):
                        raise ValueError('UNITS record needs finite, positive database units')
                    state = 'library'
                elif kind not in GDS_LIBRARY_RECORDS:
                    raise ValueError('UNITS record missing or misplaced')
                elif len(body) != GDS_LIBRARY_RECORDS[kind] if GDS_LIBRARY_RECORDS[kind] is not None \
                        else not body.rstrip(b'\0'):
                    raise ValueError(f'library record {kind:#04x} has a body of the wrong size')
            elif state == 'library':
                if kind == BGNSTR and len(body) == 24:
                    state = 'structure name'
                elif kind != ENDLIB:
                    raise ValueError(f'record {kind:#04x} outside a structure')
            elif state == 'structure name':
                if kind != STRNAME or not body.rstrip(b'\0') or body.rstrip(b'\0') in structures:
                    raise ValueError('structure without a unique name')
                current = body.rstrip(b'\0')
                structures[current] = [False, []]              # drawn, referenced structures
                order.append(current)
                state = 'structure'
            elif state == 'structure':
                if kind == ENDSTR:
                    state = 'library'
                elif kind in GDS_ELEMENTS:
                    element, state = [kind, None, 0, None, 0], 'element'      # kind, xy, width, sname, next grammar slot
                else:
                    raise ValueError(f'record {kind:#04x} between elements')
            else:
                slots = GDS_GRAMMAR[element[0]]
                if kind == ENDEL:
                    if any(required for _, required, _ in slots[element[4]:]):
                        raise ValueError('element lacks a mandatory record')
                    if element[1] is None or (element[0] in (SREF, AREF) and element[3] is None):
                        raise ValueError('element without coordinates or reference name')
                    if element[0] in (SREF, AREF):
                        structures[current][1].append(element[3])
                    elif _drawn(element[0], element[1], element[2]):
                        structures[current][0] = True
                    element, state = None, 'structure'
                    continue
                position = element[4]
                while position < len(slots) and kind not in slots[position][0]:
                    if slots[position][1]:
                        raise ValueError(f'record {kind:#04x} where a mandatory element record is due')
                    position += 1
                if position == len(slots):
                    raise ValueError(f'record {kind:#04x} misplaced or repeated inside an element')
                element[4] = position if slots[position][2] else position + 1
                if len(body) != GDS_FIXED.get(kind, len(body)):
                    raise ValueError('COLROW record needs two positive 16-bit counts' if kind == _COLROW
                                     else f'record {kind:#04x} must have exactly {GDS_FIXED[kind]} bytes')
                if kind == _COLROW and min(struct.unpack('>2h', body)) <= 0:
                    raise ValueError('COLROW record needs two positive 16-bit counts')
                if kind == XY:
                    if not body or len(body) % 8:
                        raise ValueError('element coordinates are not whole points')
                    if element[0] in (SREF, AREF) and len(body) != (8 if element[0] == SREF else 24):
                        raise ValueError('SREF needs one coordinate pair and AREF three')
                    element[1] = body
                elif kind == WIDTH:
                    element[2] = struct.unpack('>i', body)[0]                  # signed: a negative width draws nothing
                elif kind == SNAME:
                    element[3] = body.rstrip(b'\0')
            if kind == ENDLIB and state != 'library':
                raise ValueError('ENDLIB inside a structure or before UNITS')
    except (ValueError, struct.error) as error:
        return str(error)
    if not order:
        return 'no structure'
    wanted = name.encode('ascii', 'replace')
    referenced = {child for _, children in structures.values() for child in children}
    if any(child not in structures for child in referenced):
        return 'a structure reference has no definition'
    if [top for top in order if top not in referenced] != [wanted]:
        return f'its one top structure is not {name}'
    done, drawn = set(), False                           # depth-first with the active path: a back edge is a cycle
    for start in order:
        path, stack = {start}, [(start, iter(structures[start][1]))]
        if start in done:
            continue
        while stack:
            current, children = stack[-1]
            child = next(children, None)
            if child is None:
                stack.pop()
                path.discard(current)
                done.add(current)
            elif child in path:
                return 'its structure references form a cycle'
            elif child not in done:
                path.add(child)
                stack.append((child, iter(structures[child][1])))
    stack, seen = [wanted], set()
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            drawn = drawn or structures[current][0]
            stack.extend(structures[current][1])
    return None if drawn else f'structure {name} draws nothing'


def check_gds(path, name, label='Euler v2'):
    """Require a complete GDSII stream that defines the structure `name`."""
    try:
        data = read_regular(path)
    except OSError as error:
        raise ValueError(f'{label} GDS view missing: {name}') from error
    problem = _gds_problem(data, name)
    if problem:
        raise ValueError(f'{label} GDS view is not a usable GDSII stream: {name} ({problem})')


def _liberty_name(token):
    """A group argument the way OpenSTA reads it: quotes removed, `\\`+newline joined, edges trimmed.

    Any other line break in the name (a blank between the backslash and the newline, say) is a ValueError.
    """
    name = re.sub(r'(\\\\)|\\\r?\n', r'\1', token.strip('"'))       # left to right: a doubled backslash stays
    if '\n' in name or '\r' in name:
        raise ValueError('a line break inside a Liberty name that is not a plain line continuation')
    return name.strip()


def _liberty_tokens(text):
    """Tokens of a Liberty file: comments and line continuations dropped, strings kept whole.

    Raises ValueError for an unterminated comment or string, or an unexpected character.
    """
    tokens, position, length = [], 0, len(text)
    while position < length:
        char = text[position]
        if char in ' \t\r\n\f\v':
            position += 1
        elif char == '\\' and _LIBERTY_CONTINUATION.match(text, position):
            position = _LIBERTY_CONTINUATION.match(text, position).end()     # a line continuation is white space
        elif text.startswith('/*', position):
            end = text.find('*/', position + 2)
            if end < 0:
                raise ValueError('unterminated Liberty comment')
            position = end + 2
        elif text.startswith('//', position):
            end = text.find('\n', position)
            position = length if end < 0 else end + 1
        elif char == '"':
            match = _LIBERTY_STRING.match(text, position)
            if match is None:
                raise ValueError('unterminated Liberty string')
            tokens.append(match.group(0))
            position = match.end()
        elif char in '{}():;,':
            tokens.append(char)
            position += 1
        else:
            match = _LIBERTY_WORD.match(text, position)
            if match is None:
                raise ValueError(f'unexpected character {char!r} in Liberty file')
            tokens.append(match.group(0))
            position = match.end()
    return tokens


def liberty_cells(text):
    """Names of the cell groups that sit directly in the one `library` group.

    The text must follow the Liberty statement grammar (what Yosys and the other consumers read):
    `name : value ;`, `name ( arguments ) ;` or `name ( arguments ) { statements }`, with comma separated
    arguments and exactly one top `library` group. Comments and strings are not code. A stray token,
    such as a comma between statements, is a ValueError.
    """
    tokens, position = _liberty_tokens(text), 0
    names, groups, libraries = [], [], 0          # groups: names of the open groups

    while position < len(tokens):
        token = tokens[position]
        if token == '}':
            if not groups:
                raise ValueError('unbalanced Liberty braces')
            groups.pop()
            position += 1
            continue
        if not _LIBERTY_NAME.fullmatch(token):
            raise ValueError(f'unexpected token {token!r} in Liberty file')
        following = tokens[position + 1] if position + 1 < len(tokens) else None
        if following == ':':                                   # simple attribute: name : value ;
            if not groups:
                raise ValueError(f'attribute {token!r} outside the library group')
            end = position + 2
            while end < len(tokens) and tokens[end] not in ';{}':
                if tokens[end] in '(),:':
                    raise ValueError(f'unexpected token {tokens[end]!r} in a Liberty attribute value')
                end += 1
            if end == position + 2 or end >= len(tokens) or tokens[end] != ';':
                raise ValueError(f'malformed Liberty attribute {token!r}')
            position = end + 1
        elif following == '(':                                 # complex attribute or group header
            end, expect = position + 2, True
            while end < len(tokens) and tokens[end] != ')':
                if expect == (tokens[end] == ','):
                    raise ValueError(f'malformed Liberty argument list of {token!r}')
                if tokens[end] in '{};:(':
                    raise ValueError(f'unexpected token {tokens[end]!r} in a Liberty argument list')
                expect = tokens[end] == ','
                end += 1
            if end >= len(tokens) or (end > position + 2 and tokens[end - 1] == ',') or end + 1 >= len(tokens):
                raise ValueError(f'malformed Liberty argument list of {token!r}')
            arguments = [_liberty_name(t) for t in tokens[position + 2:end] if t != ',']
            if tokens[end + 1] == '{':
                if token == 'library':
                    if groups:
                        raise ValueError('a library group inside another group')
                    if len(arguments) != 1 or not arguments[0]:
                        raise ValueError('a library group needs exactly one name')
                    libraries += 1
                elif token == 'cell' and groups == ['library']:
                    if len(arguments) != 1 or not arguments[0]:
                        raise ValueError('a cell group needs exactly one name')
                    names.append(arguments[0])
                elif not groups:
                    raise ValueError(f'group {token!r} outside the library group')
                groups.append(token)
                position = end + 2
            elif tokens[end + 1] == ';':
                if not groups:
                    raise ValueError(f'attribute {token!r} outside the library group')
                position = end + 2
            else:
                raise ValueError(f'Liberty {token!r} is neither a group nor a terminated attribute')
        else:
            raise ValueError(f'unexpected token after {token!r} in Liberty file')
    if groups or libraries != 1:
        raise ValueError('Liberty file has unbalanced braces or not exactly one library group')
    if len(set(names)) != len(names):
        raise ValueError('Liberty file repeats a cell group')
    return set(names)


def liberty_conditions(text):
    """(nom_voltage, nom_temperature) of the one library group of a Liberty file; ValueError unless both are numbers."""
    tokens, depth, found, in_library = _liberty_tokens(text), 0, {}, False
    for position, token in enumerate(tokens):
        if token == '{':
            if depth == 0:                                     # a top-level `{` must open `library (name)`
                in_library = position > 3 and tokens[position - 4:position - 2] == ['library', '(']
            depth += 1
        elif token == '}':
            depth -= 1
        elif (depth == 1 and in_library and token in ('nom_voltage', 'nom_temperature')
              and tokens[position + 1:position + 2] == [':']):
            if token in found or tokens[position + 3:position + 4] != [';']:
                raise ValueError(f'Liberty {token} is repeated or malformed')
            try:
                found[token] = float(tokens[position + 2].strip('"'))
            except (ValueError, IndexError) as error:
                raise ValueError(f'Liberty {token} is not a number') from error
            if not math.isfinite(found[token]):
                raise ValueError(f'Liberty {token} is not a finite number')
    if len(found) != 2:
        raise ValueError('Liberty file states no nominal voltage and temperature')
    return found['nom_voltage'], found['nom_temperature']


def _require_corner(text, corner, name):
    """ValueError unless the Liberty text states the nominal voltage and temperature of `corner`."""
    from generators.digital.liberty.config import CORNERS
    expected = CORNERS.get(corner)
    if expected is None or liberty_conditions(text) != (float(expected[0]), float(expected[1])):
        raise ValueError(f'{name} is not characterized at the {corner} corner')


@lru_cache(maxsize=1)
def required_cells():
    """The cells a complete Euler v2 library provides: the generator's inventory without fillers (the tap cell stays; the flow places it)."""
    from generators.digital.liberty.config import FINAL_CELLS
    from generators.digital.stdcells.generate import FILLERS, SRAM_CLOCK_PROTOTYPE
    return tuple(name for name in FINAL_CELLS if name not in FILLERS) + (
        SRAM_CLOCK_PROTOTYPE, *EULER_ONLY_CELLS)


def _liberty_files(views, cells):
    """Validate the Liberty record and every timing file against `cells`; return (record, {(corner, view): name}).

    The build's checks of units, table axes and cell areas apply to the installed files too: a recorded
    hash only says which bytes were installed, not that a consumer reads them with the right scale.
    """
    from generators.digital.liberty.config import CORNERS
    from generators.digital.library import LibraryError, check_euler_timing, lef_areas
    record = parse_text_json(_read_text(views['liberty']/'record.json', 'liberty record'), 'Liberty record')
    try:
        if type(record) is not dict or type(record.get('schema')) is not int or record['schema'] != 4:
            raise ValueError('unsupported schema')
        cell_set = record['cell_set']
        listed = cell_set['cells'] if type(cell_set) is dict else None
        if (type(listed) is not list or not all(type(name) is str for name in listed)
                or len(set(listed)) != len(listed) or set(listed) != set(cells) or len(listed) != len(cells)):
            raise ValueError('the cell inventory differs from the Euler v2 views')
        chosen = record['views']
        if chosen not in (['default'], ['min', 'max']):
            raise ValueError('unsupported views')
        table = record['files']
        if type(table) is not dict or not table:
            raise ValueError('the record lists no library files')
        files, texts = {}, {}
        for name, entry in table.items():
            if type(entry) is not dict or type(entry['corner']) is not str or type(entry['view']) is not str:
                raise ValueError('malformed file entry')
            key = entry['corner'], entry['view']
            path = views['liberty']/name
            digest = entry['sha256']
            if (key in files or not re.fullmatch(r'[A-Za-z0-9_.-]+\.lib', name) or type(digest) is not str):
                raise ValueError('duplicate or unsafe library file')
            data = read_regular(path)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f'altered library file {name}')
            text = data.decode('utf-8')
            groups = liberty_cells(text)
            _require_corner(text, entry['corner'], name)
            _require_view(text, entry['view'], name)
            absent, extra = sorted(set(listed) - groups), sorted(groups - set(listed))
            if absent:
                raise ValueError(f'{name} has no cell group for {", ".join(absent[:3])}')
            if extra:
                raise ValueError(f'{name} has cell groups without a physical master: {", ".join(extra[:3])}')
            files[key], texts[name] = name, text
        if files.keys() != {(corner, view) for corner in CORNERS for view in chosen}:
            raise ValueError('incomplete corner and view inventory')
        areas = lef_areas(_read_text(views['lef'], 'lef'))
        for name, text in texts.items():
            check_euler_timing(text, areas, name, table[name]['corner'])
    except (KeyError, TypeError, ValueError, OSError, AttributeError) as error:
        kind = LibraryError if isinstance(error, LibraryError) else ValueError
        raise kind(f'Euler v2 Liberty view is invalid: {error}') from error
    return record, files


def _published_view(name):
    """The view a published Liberty file name states: `__min.lib` and `__max.lib` suffixes, else `default`."""
    match = re.search(r'__(min|max)\.lib\Z', name)
    return match[1] if match else 'default'


def _require_view(text, view, name):
    """ValueError unless the `library (...)` name carries the suffix the release writer gives `view` (and the file name does)."""
    liberty_cells(text)                                # the one top group is `library (name)` (ValueError otherwise)
    library = _liberty_name(_liberty_tokens(text)[2])     # as the grammar reads it
    if _published_view(name) != view or _published_view(library + '.lib') != view:
        raise ValueError(f'{name} is not a {view} view library (file or library name)')


def parse_text_json(text, label):
    try:
        return parse_strict_json(text.encode('utf-8'), label)
    except (UnicodeEncodeError, ValueError) as error:
        raise ValueError(f'Euler v2 view unreadable: {label} ({error})') from error


def spice_subcircuits(text):
    """Names of the complete `.SUBCKT` definitions of a CDL view; ValueError for a malformed one."""
    return {name for name, _ in _spice_definitions(text).values()}


def spice_interfaces(text):
    """{lower-case name: port names in order} of the complete `.SUBCKT` definitions of a CDL view."""
    return {key: ports for key, (_, ports) in _spice_definitions(text).items()}


def _spice_definitions(text):
    """{lower-case name: (name, ports)} of the definitions of a CDL view; ValueError for a malformed one.

    The structure rules are those of the kit's reference netlist reader (generators.klayout.netlist_ref):
    `*` comments and `+` continuations, unique identifier names, no nesting, every definition closed by a
    `.ENDS` (naming the open definition, when it names one), no other dot card inside a definition.
    """
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise ValueError('continuation line without a card')
            lines[-1] += ' ' + line[1:].strip()
        else:
            lines.append(line)
    names, active = {}, None
    for line in lines:
        words = line.split()
        tag = words[0].lower()
        if tag == '.subckt':
            if active is not None or len(words) < 3 or not _SPICE_IDENT.fullmatch(words[1]):
                raise ValueError('invalid or nested .SUBCKT')
            if words[1].lower() in names:
                raise ValueError(f'duplicate .SUBCKT {words[1]}')
            if len({port.lower() for port in words[2:]}) != len(words[2:]) or any(
                    '=' in port or port.lower() == 'params:' for port in words[2:]):
                raise ValueError(f'invalid ports of .SUBCKT {words[1]}')
            names[words[1].lower()] = (words[1], words[2:])
            active = words[1].lower()
        elif tag == '.ends':
            if active is None or len(words) > 2 or (len(words) == 2 and words[1].lower() != active):
                raise ValueError('invalid .ENDS')
            active = None
        elif active is None:
            if tag not in ('.include', '.lib', '.end'):
                raise ValueError('card outside a .SUBCKT definition')
        elif tag.startswith('.') and tag != '.lib':
            raise ValueError(f'unsupported dot card {words[0]} inside .SUBCKT {names[active][0]}')
    if active is not None:
        raise ValueError(f'.SUBCKT {names[active][0]} has no .ENDS')
    return names


_LEF_WORD = re.compile(r'"[^"\n]*"|;|[^\s;"]+')
_LEF_NUMBER = re.compile(r'[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?')


def _lef_tokens(text):
    """Words of a LEF file (`;` is a word, `#` after whitespace is a comment)."""
    tokens, position, at_bound = [], 0, True
    while position < len(text):
        if text[position].isspace():
            position += 1
            at_bound = True
            continue
        if at_bound and text[position] == '#':
            end = text.find('\n', position)
            position = len(text) if end < 0 else end
            continue
        at_bound = False
        match = _LEF_WORD.match(text, position)
        if match is None:
            raise ValueError('unterminated string or stray character in LEF')
        tokens.append(match.group(0))
        position = match.end()
    return tokens


def _numbers(words, *counts):
    return all(_LEF_NUMBER.fullmatch(word) and math.isfinite(float(word)) for word in words) and (
        not counts or len(words) in counts)


def _foreign(words):
    """`FOREIGN name ;` or `FOREIGN name x y [orientation] ;`: a point is two numbers, never one."""
    return len(words) == 1 or (len(words) in (3, 4) and _numbers(words[1:3]) and (
        len(words) == 3 or words[3] in ('N', 'S', 'E', 'W', 'FN', 'FS', 'FE', 'FW')))


def _masked(words):
    """The geometry words after an optional `MASK n` prefix; the mask number must be a whole number (OpenROAD reads an integer)."""
    return words[2:] if words[:1] == ['MASK'] and len(words) > 1 and re.fullmatch('[0-9]+', words[1]) else words


# LEF 5.8 macro classes: the class, then the subclasses it admits (ENDCAP needs one).
_LEF_CLASSES = {
    'COVER': ('BUMP',), 'RING': (), 'BLOCK': ('BLACKBOX', 'SOFT'),
    'PAD': ('INPUT', 'OUTPUT', 'INOUT', 'POWER', 'SPACER', 'AREAIO'),
    'CORE': ('FEEDTHRU', 'TIEHIGH', 'TIELOW', 'SPACER', 'ANTENNACELL', 'WELLTAP'),
    'ENDCAP': ('PRE', 'POST', 'TOPLEFT', 'TOPRIGHT', 'BOTTOMLEFT', 'BOTTOMRIGHT')}


def _macro_class(words):
    """True for a supported `CLASS` value of a macro (what OpenROAD's LEF reader accepts)."""
    if not words or words[0] not in _LEF_CLASSES:
        return False
    allowed = _LEF_CLASSES[words[0]]
    if len(words) == 1:
        return words[0] != 'ENDCAP'
    return len(words) == 2 and words[1] in allowed


def _lef_shapes():
    """Statement shapes by keyword, per LEF section: the supported subset of LEF 5.8 that the flow reads."""
    antenna = lambda w: _numbers(w[:1], 1) and (len(w) == 1 or (len(w) == 3 and w[1] == 'LAYER'))
    geometry = {
        'LAYER': lambda w: len(w) == 1, 'WIDTH': lambda w: _numbers(w, 1), 'SPACING': lambda w: _numbers(w, 1),
        'DESIGNRULEWIDTH': lambda w: _numbers(w, 1), 'CLASS': lambda w: len(w) == 1,
        'RECT': lambda w: _numbers(_masked(w), 4),
        'POLYGON': lambda w: len(_masked(w)) >= 6 and _numbers(_masked(w)) and len(_masked(w)) % 2 == 0,
        'PATH': lambda w: len(_masked(w)) >= 4 and _numbers(_masked(w)) and len(_masked(w)) % 2 == 0,
        'VIA': lambda w: len(_masked(w)) == 3 and _numbers(_masked(w)[:2])}
    pin = {'DIRECTION': lambda w: w in (['INPUT'], ['OUTPUT'], ['INOUT'], ['FEEDTHRU'], ['OUTPUT', 'TRISTATE']),
           'USE': lambda w: w in (['SIGNAL'], ['ANALOG'], ['POWER'], ['GROUND'], ['CLOCK']),
           'SHAPE': lambda w: w in (['ABUTMENT'], ['RING'], ['FEEDTHRU']), 'ANTENNAMODEL': lambda w: len(w) == 1,
           **{name: lambda w: len(w) == 1 for name in ('TAPERRULE', 'NETEXPR', 'SUPPLYSENSITIVITY',
                                                       'GROUNDSENSITIVITY', 'MUSTJOIN')},
           **{'ANTENNA' + name: antenna for name in ('GATEAREA', 'DIFFAREA', 'PARTIALMETALAREA',
                                                     'PARTIALMETALSIDEAREA', 'PARTIALCUTAREA', 'MAXAREACAR',
                                                     'MAXSIDEAREACAR', 'MAXCUTCAR')}}
    macro = {'CLASS': _macro_class, 'SOURCE': lambda w: len(w) == 1, 'EEQ': lambda w: len(w) == 1,
             'FOREIGN': _foreign, 'ORIGIN': lambda w: _numbers(w, 2),
             'SIZE': lambda w: len(w) == 3 and w[1] == 'BY' and _numbers(w[::2]),
             'SYMMETRY': lambda w: bool(w) and all(word in LEF_SYMMETRY_WORDS for word in w),
             'SITE': lambda w: len(w) == 1, 'FIXEDMASK': lambda w: not w}
    top = {'VERSION': lambda w: _numbers(w, 1), 'NAMESCASESENSITIVE': lambda w: w in (['ON'], ['OFF']),
           'BUSBITCHARS': lambda w: len(w) == 1, 'DIVIDERCHAR': lambda w: len(w) == 1,
           'MANUFACTURINGGRID': lambda w: _numbers(w, 1)}
    site = {'CLASS': lambda w: w in (['CORE'], ['PAD']), 'SYMMETRY': macro['SYMMETRY'], 'SIZE': macro['SIZE']}
    return geometry, pin, macro, top, site, {'DATABASE': lambda w: len(w) == 2 and w[0] == 'MICRONS' and _numbers(w[1:])}


_LEF_GEOMETRY, _LEF_PIN, _LEF_MACRO, _LEF_TOP, _LEF_SITE, _LEF_UNITS = _lef_shapes()


def _lef_body(tokens, position, shapes, where, nested=None):
    """Read statements, each ended by `;` and of a supported shape, up to the `END` word; return the position after it."""
    while position < len(tokens) and tokens[position] != 'END':
        if nested and tokens[position] in nested:
            position = nested[tokens[position]](tokens, position + 1)
            continue
        end = position
        while end < len(tokens) and tokens[end] != ';':
            end += 1
        rule = shapes.get(tokens[position])
        if end >= len(tokens) or rule is None or not rule(tokens[position + 1:end]):
            raise ValueError(f'unsupported or unterminated LEF statement in {where}: ' + ' '.join(tokens[position:end][:4]))
        position = end + 1
    if position >= len(tokens):
        raise ValueError(f'LEF {where} is not closed')
    return position + 1


def _lef_named(tokens, position, shapes, kind, nested=None):
    """A `KIND name ... END name` block that starts after its keyword; return (name, position after it)."""
    name = tokens[position] if position < len(tokens) else ';'
    if name in (';', 'END'):
        raise ValueError(f'LEF {kind} without a name')
    position = _lef_body(tokens, position + 1, shapes, f'{kind} {name}', nested)
    if tokens[position:position + 1] != [name]:
        raise ValueError(f'LEF {kind} {name} is not closed by END {name}')
    return name, position + 1


def _lef_pin(tokens, position, pins):
    name, position = _lef_named(tokens, position, _LEF_PIN, 'PIN',
                                {'PORT': lambda t, p: _lef_body(t, p, _LEF_GEOMETRY, 'PORT')})
    if name in pins:
        raise ValueError(f'LEF PIN {name} is defined twice')
    pins.append(name)
    return position


def lef_macros(text):
    """Names of the MACRO definitions of a LEF file; ValueError unless every statement is in the supported syntax."""
    return [name for name, _ in lef_interfaces(text)]


def lef_interfaces(text):
    """[(macro name, pin names)] of a LEF file; ValueError unless every statement is in the supported syntax."""
    return lef_parse(text)[0]


def lef_parse(text):
    """([(macro name, pin names)], {site name: (width, height) or None}) of a LEF file; ValueError for a bad statement.

    Each `MACRO`, `PIN` and `SITE` block must end with `END` and its own name, `PORT` and `OBS` blocks with `END`,
    every other statement with `;` and a known keyword of the right shape (what OpenROAD's LEF reader needs).
    """
    tokens, names, sites, position = _lef_tokens(text), [], {}, 0
    while position < len(tokens):
        word = tokens[position]
        if word == 'MACRO':
            pins = []
            name, position = _lef_named(tokens, position + 1, _LEF_MACRO, 'MACRO', {
                'PIN': lambda t, p: _lef_pin(t, p, pins), 'OBS': lambda t, p: _lef_body(t, p, _LEF_GEOMETRY, 'OBS')})
            names.append((name, pins))
        elif word == 'SITE':
            name, end = _lef_named(tokens, position + 1, _LEF_SITE, 'SITE')
            body = tokens[position + 2:end - 2]                # after the site name, before `END name`
            size = [i for i, token in enumerate(body) if token == 'SIZE']
            sites[name] = tuple(float(body[size[-1] + k]) for k in (1, 3)) if size else None      # the last SIZE wins
            position = end
        elif word == 'UNITS':
            position = _lef_body(tokens, position + 1, _LEF_UNITS, 'UNITS')
            if tokens[position:position + 1] != ['UNITS']:
                raise ValueError('LEF UNITS is not closed by END UNITS')
            position += 1
        elif word == 'END':
            if tokens[position + 1:] != ['LIBRARY']:
                raise ValueError('LEF has an END that closes nothing, or text after END LIBRARY')
            break
        else:
            position = _lef_top(tokens, position)
    return names, sites


def _lef_top(tokens, position):
    end = position
    while end < len(tokens) and tokens[end] != ';':
        end += 1
    rule = _LEF_TOP.get(tokens[position])
    if end >= len(tokens) or rule is None or not rule(tokens[position + 1:end]):
        raise ValueError('unsupported or unterminated LEF statement: ' + ' '.join(tokens[position:end][:4]))
    return end + 1


KIT_DBU_PER_MICRON = 2000                  # the technology LEF of the kit (generators/digital/techlef)


# Blocks that `_lef_scales` skips: the top-level ones, and what each may open (`name` None: a bare `END` closes it).
_LEF_OPENS = {None: ('MACRO', 'SITE', 'LAYER', 'VIA', 'VIARULE', 'NONDEFAULTRULE', 'ARRAY', 'PROPERTYDEFINITIONS',
                     'SPACING', 'IRDROP', 'NOISETABLE', 'CORRECTIONTABLE'),
              'MACRO': ('PIN', 'OBS', 'TIMING', 'DENSITY'), 'PIN': ('PORT',), 'ARRAY': ('FLOORPLAN', 'DEFAULTCAP'),
              'NONDEFAULTRULE': ('LAYER', 'VIA', 'VIARULE', 'SPACING')}
_LEF_UNNAMED = ('OBS', 'PORT', 'DENSITY')                     # closed by a bare `END`
_LEF_SELF_NAMED = ('PROPERTYDEFINITIONS', 'SPACING', 'TIMING', 'IRDROP', 'NOISETABLE', 'CORRECTIONTABLE',
                   'DEFAULTCAP')                              # closed by `END` and their own keyword
_LEF_UNIT_PAIRS = {                                           # LEF 5.8 §5.5.1 exact (keyword, unit) pairs
    'DATABASE': 'MICRONS', 'TIME': 'NANOSECONDS', 'CAPACITANCE': 'PICOFARADS',
    'RESISTANCE': 'OHMS', 'POWER': 'MILLIWATTS', 'CURRENT': 'MILLIAMPS',
    'VOLTAGE': 'VOLTS', 'FREQUENCY': 'MEGAHERTZ'}


def _lef_units(words, at, found):
    """Add the `DATABASE MICRONS n ;` scales of the UNITS block that starts at `at`; return the position after it."""
    up = [word.upper() for word in words]                     # LEF keywords are not case sensitive
    while up[at:at + 1] != ['END']:
        end = at
        while up[end:end + 1] not in (['END'], [';'], []):
            end += 1
        statement = up[at:end]
        val = float(statement[2]) if (len(statement) == 3 and _LEF_NUMBER.fullmatch(statement[2])) else None
        if (up[end:end + 1] != [';'] or len(statement) != 3
                or statement[0] not in _LEF_UNIT_PAIRS or statement[1] != _LEF_UNIT_PAIRS[statement[0]]
                or val is None or not math.isfinite(val)):
            raise ValueError('unsupported or unterminated LEF UNITS statement')
        if statement[0] == 'DATABASE':
            found.append(val)
        at = end + 1
    if up[at:at + 2] != ['END', 'UNITS']:
        raise ValueError('LEF UNITS is not closed by END UNITS')
    return at + 2


def _lef_scales(text):
    """Database units per micron of every top-level `UNITS ... DATABASE MICRONS n ;` of `text`, None if unreadable.

    Walks the words of the LEF lexer (a quoted or commented scale is no word) and skips the blocks (`MACRO`, `SITE`,
    `LAYER`, `ARRAY`, ... with the `PIN`, `PORT`, `FLOORPLAN`, `SPACING` they hold) and the statements, so that
    `PROPERTY UNITS DATABASE MICRONS 1 ;` inside one of them states no scale. The word after a block keyword is its
    name, even if it reads `END`. Every `UNITS` at the start of a top-level statement is read up to its `END UNITS`,
    whatever other unit statements (`TIME NANOSECONDS 1000 ;`) it holds. A block that cannot be closed is no LEF.
    """
    try:
        words = _lef_tokens(text)
        found, stack, start, at = [], [], True, 0
        while at < len(words):
            word, at, kind = words[at].upper(), at + 1, stack[-1][0] if stack else None
            if word == 'END' and start:
                if not stack:                                            # only `END LIBRARY` ends a LEF file
                    if [w.upper() for w in words[at:]] != ['LIBRARY']:
                        raise ValueError('LEF has an END that closes nothing')
                    break
                kind, name, is_kw = stack.pop()
                following = (words[at:at + 1] or [''])[0]
                if is_kw and following.upper() == kind:                  # keyword-terminated: case-insensitive close
                    at += 1
                elif not is_kw and following == name:                    # named: exact case required
                    at += 1
                elif name and kind != 'NONDEFAULTRULE':                  # a rule may end by a bare `END`
                    raise ValueError(f'LEF block {name} is not closed by END {name}')
            elif word == 'UNITS' and start and not stack:
                at = _lef_units(words, at, found)
            elif word in _LEF_OPENS.get(kind, ()) and start:
                named = word not in _LEF_UNNAMED + _LEF_SELF_NAMED
                name = (words[at:at + 1] or [';'])[0] if named else word if word in _LEF_SELF_NAMED else None
                if name == ';':
                    raise ValueError(f'LEF {word} without a name')
                is_kw = word in _LEF_SELF_NAMED                       # keyword-terminated (not a named identifier)
                stack.append((word, name, is_kw))
                at += named or word == 'DEFAULTCAP'                   # DEFAULTCAP has a numeric count after the keyword
            else:
                start = word == ';'
                continue
            start = True
    except ValueError:
        return None
    if stack:                               # unclosed block is not a valid LEF
        return None
    return found if all(math.isfinite(scale) and scale > 0 for scale in found) else None


def lef_site_size(text, site):
    """Match of the final `SIZE w BY h ;` of `SITE site`, or None unless the floorplan and OpenROAD can read it.

    `#` comments are not code and a statement may span lines. Every `SIZE` of the site body must be well formed:
    unsigned numbers, white space before the `;` and white space or the end of the text after it. The last one
    gives the size; it must be finite and at least one database unit in each direction at the scale of the kit
    (2000 per micron) and at every `UNITS DATABASE MICRONS` the file declares, so the floorplan never divides
    by a zero pitch or height. `END` and `SIZE` are only recognised at statement start (after `;` or at the
    beginning of the body), so `ROWPATTERN end N ;` and `ROWPATTERN size N ;` never trigger these handlers.
    The `SITE site` block must be at the top level (not inside a `MACRO`), and its header line must have no
    trailing whitespace before the newline.
    """
    stripped = re.sub(r'("[^"\n]*")|(?:^|(?<=\s))#[^\n]*', r'\1', text, flags=re.MULTILINE)
    number = r'(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?'
    _sz, _by = r'[Ss][Ii][Zz][Ee]', r'[Bb][Yy]'
    # collect (token, char_start, char_end) for all non-comment tokens from the entire text
    spans, pos = [], 0
    while pos < len(stripped):
        m = _LEF_WORD.match(stripped, pos)
        if m is None:
            pos += 1
            continue
        if not m.group(0).startswith('#'):
            spans.append((m.group(0), m.start(), m.end()))
        pos = m.end()
    # Walk the top-level tokens using the same block table as _lef_scales to find SITE <site>.
    # Named blocks (MACRO, SITE, LAYER, ...) are pushed and popped; SITE is only valid at depth 0.
    stack, start, body_i, at = [], True, None, 0
    while at < len(spans) and body_i is None:
        tok, at = spans[at][0], at + 1
        word, kind = tok.upper(), stack[-1][0] if stack else None
        if word == 'END' and start:
            if not stack:
                break
            top_kind, top_name, is_kw = stack.pop()
            following = (spans[at:at + 1] or [('', 0, 0)])[0][0]
            if is_kw and following.upper() == top_kind:
                at += 1
            elif not is_kw and following == top_name:
                at += 1
            elif top_name and top_kind != 'NONDEFAULTRULE':
                return None
        elif word == 'UNITS' and start and not stack:
            stack.append(('UNITS', 'UNITS', True))      # keyword-terminated, like PROPERTYDEFINITIONS
        elif word == 'SITE' and start and not stack:
            if at < len(spans) and spans[at][0] == site:
                if stripped[spans[at][2]:spans[at][2] + 1] != '\n':
                    return None             # trailing whitespace before the newline is not valid
                body_i = at + 1
            elif at < len(spans):
                name = spans[at][0]
                if name == ';':
                    return None
                stack.append(('SITE', name, False))
                at += 1
            else:
                return None
        elif word in _LEF_OPENS.get(kind, ()) and start:
            named = word not in _LEF_UNNAMED + _LEF_SELF_NAMED
            if named:
                name = (spans[at:at + 1] or [(';', 0, 0)])[0][0]
                if name == ';':
                    return None
            else:
                name = word if word in _LEF_SELF_NAMED else None
            stack.append((word, name, word in _LEF_SELF_NAMED))
            at += named or word == 'DEFAULTCAP'
        else:
            start = word == ';'
            continue
        start = True
    if body_i is None:
        return None
    # scan the site body: SIZE only at statement start, END <site> (exact case) ends the block
    reads, found_end, stmt_start = [], False, True
    for i in range(body_i, len(spans)):
        tok, tok_s = spans[i][0], spans[i][1]
        if stmt_start:
            if tok.upper() == 'END':
                if i + 1 < len(spans) and spans[i + 1][0] == site:
                    found_end = True
                    break
                return None
            if tok.upper() == 'SIZE':
                reads.append(re.match(
                    rf'{_sz}\s+({number})\s+{_by}\s+({number})\s+;(?:\s|\Z)', stripped[tok_s:]))
        stmt_start = (tok == ';')
    if not found_end:
        return None
    scales = _lef_scales(stripped)
    if not reads or not all(reads) or scales is None:
        return None
    scale = min([KIT_DBU_PER_MICRON, *scales])
    if not all(math.isfinite(float(n) * scale) and float(n) * scale >= 0.5 for n in reads[-1].groups()):
        return None
    return reads[-1]


def _view_cells(views, label):
    """Cells of the LEF (each in a well-formed, closed macro), in the SPICE view and a complete GDS stream."""
    lef = _read_text(views['lef'], 'lef', label)
    from generators.digital.stdcells.lef import SITE
    try:
        macros, sites = lef_parse(lef)
        if not sites.get(SITE) or not all(math.isfinite(size) and size > 0 for size in sites[SITE]):
            raise ValueError(f'no SITE {SITE} with a positive SIZE (the floorplan needs it)')
        text = lef.replace('\r\n', '\n').replace('\r', '\n')       # Path.read_text: universal newlines
        read = lef_site_size(text, SITE)
        if not read or tuple(float(number) for number in read.groups()) != sites[SITE]:
            raise ValueError(f'SITE {SITE} is not in the exact form the floorplan reads')
    except ValueError as error:
        raise ValueError(f'{label} LEF is malformed: {error}') from error
    cells = [name for name, _ in macros]
    if not cells or len(set(cells)) != len(cells):
        raise ValueError(f'{label} LEF lists no cells or a duplicate cell')
    spice = _read_text(views['spice'], 'spice', label)
    try:
        defined = spice_interfaces(spice)
    except ValueError as error:
        raise ValueError(f'{label} SPICE view is malformed: {error}') from error
    spelled = {name for name, _ in _spice_definitions(spice).values()}
    headers = {m[1]: m[2].split() for m in re.finditer(r'(?im)^\.subckt (\S+) (.+)$', spice)}     # as physical.write_cdl reads
    for name, pins in macros:
        if name.lower() not in defined:
            raise ValueError(f'{label} SPICE view lacks {name}')
        if name not in spelled:                           # the merge indexes the CDL by the exact master name
            raise ValueError(f'{label} SPICE view spells {name} differently from its LEF macro')
        if headers.get(name) != defined[name.lower()]:    # one physical line, a literal space after the card, all ports
            raise ValueError(f'{label} SPICE .SUBCKT header of {name} is not the single-line form the merge reads')
        if set(defined[name.lower()]) != set(pins):       # the physical merge keys the CDL ports by the LEF pins
            raise ValueError(f'{label} SPICE ports of {name} differ from its LEF pins')
        check_gds(views['gds']/(name + '.gds'), name, label)
    return cells


def _euler_cells(views):
    """Check every required Euler v2 view; return the cell names of the LEF."""
    lef = _read_text(views['lef'], 'lef')
    try:
        listed = lef_macros(lef)
    except ValueError as error:
        raise ValueError(f'Euler v2 LEF is malformed: {error}') from error
    absent = [name for name in required_cells() if listed and name not in listed]
    if absent:
        raise ValueError('Euler v2 LEF lacks cells ' + ', '.join(absent))
    cells = _view_cells(views, 'Euler v2')
    _liberty_files(views, cells)
    return cells


def legacy_cells(views):
    """Check that a legacy installation carries a usable view inventory; return its cell names.

    The flow reads legacy kits unchanged; the cold-start gate calls this to refuse a marker over nothing,
    and reads the timing set with the same `read` the flow calls (a missing corner is refused alike).
    """
    from generators.digital.stdcells.generate import ALL_NAMES
    cells = _view_cells(views, 'legacy')
    missing = [name for name in ALL_NAMES if name not in cells]
    stale = [name for name in EULER_ONLY_CELLS if name in cells]
    if missing or stale:
        raise ValueError('legacy LEF cell inventory is wrong: missing ' + (', '.join(missing[:3]) or 'none')
                         + '; later-release cells ' + (', '.join(stale) or 'none'))
    masters = spice_interfaces(_read_text(views['spice'], 'spice', 'legacy'))     # helper subcircuits stay allowed
    later = [name for name in LATER_RELEASE_MASTERS if name not in ALL_NAMES and name.lower() in masters]
    if later:
        raise ValueError('legacy SPICE view defines later-release masters ' + ', '.join(later))
    from generators.digital.library import read
    record = parse_text_json(_read_text(views['liberty']/'record.json', 'liberty record', 'legacy'), 'Liberty record')
    try:
        libraries = read(views['liberty'])                # the flow's own reader: record, corners, files
    except (AttributeError, KeyError, TypeError) as error:     # shapes that reader does not screen
        raise ValueError(f'legacy Liberty record is malformed: {error!r}') from error
    for (corner, view), name in sorted(libraries.files.items()):
        try:
            data = read_regular(views['liberty']/name)
        except OSError as error:
            raise ValueError(f'legacy timing library {name} is unreadable') from error
        try:
            recorded = record['files'][name]['sha256']
        except (KeyError, TypeError) as error:
            raise ValueError(f'legacy timing library {name} has no recorded digest') from error
        if type(recorded) is not str or hashlib.sha256(data).hexdigest() != recorded:
            raise ValueError(f'legacy timing library {name} differs from its recorded digest')
        try:
            groups = liberty_cells(data.decode('utf-8'))
        except ValueError as error:                   # includes UnicodeDecodeError
            raise ValueError(f'legacy timing library {name} is not valid Liberty: {error}') from error
        if groups != set(cells):                       # a cell group without a physical master is refused too
            raise ValueError(f'legacy timing library {name} does not match the legacy cells: '
                             + ', '.join(sorted(groups ^ set(cells))[:3]))
        _require_corner(data.decode('utf-8'), corner, name)        # the record's corner is the one the flow selects
        _require_view(data.decode('utf-8'), view, name)            # and its min or max view the one its file states
    return cells


def timing_files(views, profile, cells):
    """Names of the timing files that the record of a profile's own installation selects."""
    if profile == EULER_V2:
        return set(_liberty_files(views, cells)[1].values())
    from generators.digital.library import read
    return set(read(views['liberty']).files.values())


def euler_libraries(profile):
    """Timing libraries of an Euler v2 profile, validated against that profile's own cells."""
    from generators.digital.library import Libraries
    if profile['profile'] != EULER_V2 or not profile['verified']:
        raise ValueError('Euler v2 timing libraries need a verified Euler v2 profile')
    record, files = _liberty_files(profile['views'], profile['cells'])
    return Libraries(profile['views']['liberty'], record, files)


def uses_euler(version):
    """Select the sealed Euler library from release 5.0 onward."""
    return version >= EULER_FIRST


def resolve_stdcell_profile(kit_config, *, kit_root=None, requested_version=None):
    """Return the standard-cell profile and view paths; raise ValueError when unsafe.

    The effective version is requested_version, else kit_config['version']. A config
    with selectable_versions (canonical versions in increasing order) must list both its
    active and its requested version; without a list only the known releases are
    accepted. With a kit_root, the installed tech/kit.json must carry the same version
    (and, when it has a pair, the same pair); the release 5.0 and 5.5 profile must find every
    Euler v2 view, the full cell inventory and complete timing libraries (no fallback).
    """
    if type(kit_config) is not dict:
        raise ValueError('kit config: expected an object')
    check_metadata(kit_config, 'kit config')
    pair = selectable(kit_config)
    declared = kit_config.get('version')
    supported(declared, pair, 'kit config version')
    effective = declared if requested_version is None else requested_version
    value = supported(effective, pair, 'requested version')
    if kit_root is not None:
        installed = read_marker(Path(kit_root)/MARKER)
        check_metadata(installed, 'kit marker')
        installed_pair = selectable(installed, 'kit marker')
        if installed.get('version') != effective:
            raise ValueError(f'kit marker version does not match {effective!r}')
        if installed_pair is not None and pair is not None and installed_pair != pair:
            raise ValueError('kit marker selectable_versions differ from the config')
        if pair is None:
            supported(effective, installed_pair, 'kit marker version')
    views = view_paths(kit_root)
    profile = EULER_V2 if uses_euler(value) else LEGACY
    cells = ()
    if profile == EULER_V2 and kit_root is not None:
        cells = tuple(_euler_cells(views))
    return {'profile': profile, 'version': effective, 'views': views, 'cells': cells,
            'verified': profile == EULER_V2 and kit_root is not None}


def read_marker(marker):
    """Parse a kit marker file (a regular file holding a JSON object); raise ValueError otherwise."""
    marker = Path(marker)
    try:
        config = parse_strict_json(read_regular(marker), str(marker))
    except (OSError, ValueError) as error:
        raise ValueError(f'kit marker missing or unreadable: {marker} ({error})') from error
    if type(config) is not dict:
        raise ValueError(f'kit marker is not an object: {marker}')
    return config


def installed_profile(pdk):
    """Profile of an installed kit, or None when it carries no marker at all.

    A marker that exists in any form (directory, link, bad JSON) is judged, never skipped.
    """
    marker = Path(pdk)/MARKER
    if not os.path.lexists(marker):
        return None
    return resolve_stdcell_profile(read_marker(marker), kit_root=pdk)
