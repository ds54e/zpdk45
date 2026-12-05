# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check a relocated SRAM install from captured bytes and tool observations.

The task record describes the evidence format. The verifier reads captured
paths, file bytes, and tool observations in memory.
"""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import re
from struct import Struct


_MEMBERS = {'4x2': (4, 2), '8x2': (8, 2), '8x4': (8, 4)}
_CORNERS = {'tt': 'tt_1p00V_27C', 'ss': 'ss_0p90V_125C', 'ff': 'ff_1p10V_m40C'}
_SIDES = ('min', 'max')
_TOOLS = ('sta', 'openroad')
_LOADER = 'libs.tech/openroad/zpdk45_sram.tcl'
_LOAD_COMMAND = 'zpdk45::load_sram'
_TECH_LEF = 'libs.tech/lef/zpdk45.tech.lef'
_STD_LEF = 'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
_LOCK = '696cf2351646ad967265da6a6081f1fa85f86ec328dc145d75d8a0d620179db3'
# SHA-256 of the original single-master loader generated with the shipped timing pairs.
_LEGACY_LOADER = 'd207157a53d70a54161d3f81a8b4db4e49ab0be6856b289fe1e993aace1f4276'
_LEGACY_SHARED_TIMING = re.compile(
    rb'(?m)^ +check_sram_liberty \[file join \$sram_kit \{(libs\.ref/zpdk45_std/liberty/[^}\n]+)\}\] ([0-9a-f]{64})$')
_TCL_SPECIAL = re.compile(r'\\[^\n]|[{}\[\]";#\n \t\v\f]')
_TCL_GROUP_END = {'{': '}', '"': '"', '[': ']'}
_TCL_VARIABLE = re.compile(r'(?<!\\)\$(?:\{([a-zA-Z_]\w*)\}|([a-zA-Z_]\w*)(?![\w(]|::))', re.ASCII)
_TCL_QUOTED_SPECIAL = re.compile(
    r'\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-3][0-7]{0,2}|[4-7][0-7]?|.)'
    r'|\[|\$')
_TCL_BACKSLASH = dict(zip('abfnrtv', '\a\b\f\n\r\t\v'))
_TCL_VIEW_READS = {'read_lef', 'read_liberty'}
_TCL_BODY_EXITS = {'error', 'return'}
_TCL_HASH_HELPER = 'zpdk45::check_sram_liberty'
_TCL_HASH_SCRIPT = re.compile(r'[ \t]*exec[ \t]+sha256sum[ \t]+<[ \t]+\$[a-zA-Z_]\w*[ \t]*', re.ASCII)
_TCL_VALUE_COMMANDS = {
    'concat', 'dict', 'expr', 'file', 'format', 'info', 'lindex', 'list', 'llength', 'lrange', 'lsearch', 'set',
}
_TCL_VALUE_SUBCOMMANDS = {
    'dict': {'exists', 'get', 'keys', 'size', 'values'},
    'file': {'dirname', 'isfile', 'join', 'normalize'},
    'info': {'commands', 'exists', 'script'},
}
_TCL_BINDING = re.compile(r'[a-zA-Z_]\w*', re.ASCII)
_TCL_SOURCE_COMMANDS = {'eval', 'namespace', 'proc', 'set', 'variable'}
_TCL_BODY_COMMANDS = {'foreach', 'if', 'lappend', 'switch', 'unset', 'variable'}
_TCL_RESERVED_COMMANDS = (_TCL_SOURCE_COMMANDS | _TCL_BODY_COMMANDS | _TCL_VALUE_COMMANDS
                          | _TCL_VIEW_READS | _TCL_BODY_EXITS | {'catch', 'exec', 'unknown'})
_TCL_STATIC_DECLARATION = f'{_LOAD_COMMAND} declaration cannot be verified statically'
_TCL_STATIC_SELECTION = f'{_LOAD_COMMAND} master selection cannot be verified statically'
# Tcl declares an optional formal as a two-element list containing its name and default.
_FAMILY_FORMALS = re.compile(
    r'\{\s*(?P<corner>[a-zA-Z_]\w*)\s+\{\s*(?P<masters>[a-zA-Z_]\w*)\s+'
    r'(?:\{[^{}]*\}|"[^"\r\n]*"|[^{}"\s]+)\s*\}\s*\}', re.ASCII)
# Binding of the sorted names in the published standard-cell catalog.
_STD_CELLS = '4c31b274ccd1bc4924281fdf7140e501ef7195f7b6f37066fcb3c4b1faec323e'
_RECORD_SCHEMAS = {'1.4': 'zpdk45-sram-liberty-v2', '1.5': 'zpdk45-sram-liberty-v3'}
_TECH_LAYERS = [('poly', 'MASTERSLICE'), ('contact', 'CUT'), ('metal1', 'ROUTING')]
for _index in range(1, 10):
    _TECH_LAYERS.extend(((f'via{_index}', 'CUT'), (f'metal{_index + 1}', 'ROUTING')))
# SHA-256 of the original timing release under sram/liberty.
_LEGACY_TIMING = {
    ('tt', 'min'): 'e9f17cba9ce557547f0326da0681085f351b810020801818c2d07d97c0147735',
    ('tt', 'max'): '355e7bd723d92314e861a7733300f1b38d9e6987e89a65efcee430ba47d134e2',
    ('ss', 'min'): 'b153597df1c67ee4fc60246f2ca0849035f57a6dd56998fbf403c6d9800ae3d9',
    ('ss', 'max'): '9f817f738763ec209518144ac9a8612cb920fe233b612bd365ea14721a3c2a50',
    ('ff', 'min'): 'f8545b633798bfa34a24626683ec54e230ddeeefa4a6ab5d9debc85f682d8a0a',
    ('ff', 'max'): 'e640a590669071b1836563ddea0fb9c1df03612b1bc23ae6a40c3ab2d57ca85d',
}
_STEPS = {'initial': '1.5', 'legacy': '1.4', 'restored': '1.5'}
_RAILS = {'VDD': 'VDD', 'VSS': 'VSS'}
_UNKNOWN = 'ZPDK45_SRAM_UNKNOWN'
_LIMIT = 64 * 1024 * 1024
_INVENTORY_ENTRIES = 256
_INVENTORY_BYTES = 256 * 1024 * 1024
_LEF_TOKEN_LIMIT = 1_000_000
_JSON_MARK = re.compile(r'["{}\[\]]')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_STATUS_RELEASE = re.compile(
    r' {0,3}(?P<heading>#{1,6}[ \t]+)?Release[ \t]+(?P<version>[0-9]+(?:\.[0-9]+)+)'
    r'(?(heading)(?:[ \t]+#+)?)[ \t]*')
_STATUS_FENCE = re.compile(r' {0,3}(?P<marker>`{3,}|~{3,})(?P<info>.*)')
_STATUS_LIST_ITEM = re.compile(r' {0,3}(?P<marker>[-+*]|[0-9]{1,9}[.)])(?: +|$)')
_STATUS_QUOTE = re.compile(r' {0,3}> ?')
_STATUS_ATX = re.compile(r' {0,3}#{1,6}(?: |$)')
_STATUS_BREAK = re.compile(r' {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})')
_STATUS_SETEXT = re.compile(r' {0,3}(?:=+|-+) *')
_STATUS_HTML_BLOCKS = (
    (re.compile(r' {0,3}<(?:pre|script|style|textarea)(?: |>|$)', re.I),
     re.compile(r'</(?:pre|script|style|textarea)>', re.I)),
    (re.compile(r' {0,3}<!--'), re.compile(r'-->')),
    (re.compile(r' {0,3}<\?'), re.compile(r'\?>')),
    (re.compile(r' {0,3}<![A-Z]'), re.compile(r'>')),
    (re.compile(r' {0,3}<!\[CDATA\['), re.compile(r'\]\]>')),
    (re.compile(
        r' {0,3}</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|'
        r'dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|'
        r'iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary|'
        r'table|tbody|td|tfoot|th|thead|title|tr|track|ul)(?: |/?>|$)', re.I), re.compile(r'^ *$')),
)
_STATUS_HTML_TAG = re.compile(
    r' {0,3}(?:</[a-zA-Z][a-zA-Z0-9-]* *>|<[a-zA-Z][a-zA-Z0-9-]*'
    r'''(?: +[a-zA-Z_:][a-zA-Z0-9_.:-]*(?: *= *(?:[^ "'=<>`]+|"[^"]*"|'[^']*'))?)* */?>) *$''')
_STATUS_BLANK = re.compile(r'^ *$')
_CDL_COMMENT = re.compile(r'(?<![^ \t])\$')
_CDL_WORD = re.compile(r'[^ \t]+')
# Skip comments and quoted text before interpreting identifiers or punctuation.
_TOKEN = re.compile(r'/\*|(?P<line_comment>//|#)|"|[A-Za-z_][A-Za-z0-9_]*(?:\[[0-9]+\])?|[^\s]')
_LEF_TOKEN = re.compile(r'/\*|(?P<line_comment>//|(?<![^ \t\r\n])#)|"|;|[^ \t\r\n;"]+')
_LEF_CHILDREN = {
    None: {'MACRO', 'SITE', 'LAYER', 'VIA', 'VIARULE', 'UNITS', 'PROPERTYDEFINITIONS'},
    'MACRO': {'PIN', 'OBS'},
    'PIN': {'PORT'},
}
_GDS_HEADER = Struct('>HBB')


@dataclass(frozen=True, slots=True)
class InstallVerdict:
    status: int
    diagnostic: str


class _Invalid(ValueError):
    pass


def _require(test, label, reason):
    if not test:
        raise _Invalid(f'{label}: {reason}')


def _fields(value, keys, label):
    _require(type(value) is dict, label, 'expected an object')
    _require(all(type(key) is str for key in value) and value.keys() == set(keys.split()),
             label, f'expected fields {keys}')


def _list(value, label):
    _require(type(value) is list, label, 'expected an array')
    return value


def _string(value, label, *, empty=False):
    _require(type(value) is str and len(value) <= 4096 and (value or empty), label, 'expected text')
    _require(not value or value.isprintable(), label, 'expected printable text')
    return value


def _zero(value, label):
    _require(type(value) is int and value == 0, label, 'expected exit_code == 0')


def _digest(value, label):
    _require(type(value) is str and len(value) == 64 and _DIGEST.fullmatch(value), label, 'invalid SHA-256')
    return value


def _path(value, label, *, absolute=False):
    name = _string(value, label)
    relative = name[1:] if absolute else name
    _require(name.startswith('/') == absolute and '\\' not in name
             and not {'', '.', '..'}.intersection(relative.split('/')), label, 'non-canonical path')
    return name


def _under(name, root):
    return name == root or name.startswith(root + '/')


def _text(value, label):
    _require(type(value) is bytes and 0 < len(value) <= _LIMIT, label, 'expected nonempty bounded bytes')
    try:
        return value.decode('utf-8')
    except UnicodeDecodeError:
        raise _Invalid(f'{label}: invalid UTF-8') from None


def _json(value, label):
    source = _text(value, label)

    def unique(pairs):
        result = {}
        for key, entry in pairs:
            _require(key not in result, label, 'duplicate JSON key')
            result[key] = entry
        return result

    def integer(token):
        _require(len(token.lstrip('-')) <= 256, label, 'oversized JSON integer')
        return int(token)

    def real(token):
        number = float(token)
        _require(isfinite(number), label, 'non-finite JSON number')
        return number

    # Skip each quoted string once and bound nesting before invoking the decoder.
    depth, index = 0, 0
    try:
        while match := _JSON_MARK.search(source, index):
            index = match.end()
            char = match[0]
            if char == '"':
                _, index = json.decoder.scanstring(source, index)
            elif char in '{[':
                depth += 1
                _require(depth <= 64, label, 'JSON nesting exceeds 64 levels')
            else:
                depth -= 1
                _require(depth >= 0, label, 'malformed JSON')
        return json.loads(source, object_pairs_hook=unique, parse_int=integer,
                          parse_float=real, parse_constant=real)
    except json.JSONDecodeError:
        raise _Invalid(f'{label}: malformed JSON') from None


def _hash(raw):
    return sha256(raw).hexdigest()


def _binding(value):
    return _hash(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii'))


def _inventory(entries, label, *, payload=False):
    _list(entries, label)
    _require(len(entries) <= _INVENTORY_ENTRIES, label, 'inventory entry count exceeds limit')
    hashes, contents = {}, {}
    total = 0
    for entry in entries:
        _fields(entry, 'path sha256 bytes' if payload else 'path sha256', label)
        path = _path(entry['path'], label)
        file_label = f'{label} {path}'
        digest = _digest(entry['sha256'], file_label)
        if path in hashes:
            reason = 'conflicting digests for the same path' if hashes[path] != digest else 'duplicate file path'
            raise _Invalid(f'{file_label}: {reason}')
        hashes[path] = digest
        if payload:
            raw = entry['bytes']
            _require(type(raw) is bytes and 0 < len(raw) <= _LIMIT, file_label, 'expected nonempty bounded bytes')
            total += len(raw)
            _require(total <= _INVENTORY_BYTES, label, 'inventory total size exceeds limit')
            contents[path] = raw
    paths = sorted(hashes)
    for path in paths:
        prefix = path + '/'
        index = bisect_left(paths, prefix)
        if index < len(paths) and paths[index].startswith(prefix):
            raise _Invalid(f'{label} {paths[index]}: ancestor/descendant file path collision')
    for path, raw in contents.items():
        _require(_hash(raw) == hashes[path], f'{label} {path}', 'file SHA-256 differs from manifest')
    return hashes, contents


def _master(member):
    return 'ZPDK45_SRAM_' + member.upper()


def _library(member):
    return 'zpdk45_sram' + ('' if member == '4x2' else '_' + member)


def _root(member):
    return 'libs.ref/' + _library(member)


def _liberty(library, corner, side):
    return f'libs.ref/{library}/liberty/{library}__{_CORNERS[corner]}__{side}.lib'


def _views(member):
    name = _master(member)
    return {kind: f'{subdir}/{name}{extension}' for kind, subdir, extension in (
        ('gds', 'gds', '.gds'), ('lef', 'lef', '.lef'), ('cdl', 'cdl', '.cdl'),
        ('behavior', 'verilog', '.v'), ('blackbox', 'verilog', '_blackbox.v'))}


def _ports(member):
    words, bits = _MEMBERS[member]
    return (
        ('CLK', 1, 'input', 'clock'), ('CS', 1, 'input', 'select'), ('WE', 1, 'input', 'write_enable'),
        ('A', (words - 1).bit_length(), 'input', 'word_address'),
        ('DIN', bits, 'input', 'write_data'), ('DOUT', bits, 'output', 'read_data'),
        ('VDD', 1, 'inout', 'primary_power'), ('VSS', 1, 'inout', 'primary_ground'),
    )


def _pins(ports):
    return [bit for name, width in ports
            for bit in ([name] if width == 1 else [f'{name}[{i}]' for i in reversed(range(width))])]


def _contract(raw, member, label):
    data = _json(raw, label)
    _fields(data, 'version master library banks ports words bits_per_word ports_in_order '
            'scalar_bit_format address_encoding data_mapping sample initial modes timing', label)
    expected = dict(banks=1, ports=1, words=_MEMBERS[member][0], bits_per_word=_MEMBERS[member][1])
    _require(type(data['version']) is int and data['version'] in (1, 2), label, 'invalid contract version')
    _require(all(type(data[k]) is int and data[k] == size for k, size in expected.items()),
             label, 'contract shape differs from member')
    _require(data['master'] == _master(member) and data['library'] == _root(member) + '/',
             label, 'contract identity differs from member')
    _require(data['scalar_bit_format'] == '%s[%d]' and data['address_encoding'] == 'unsigned_binary_lsb0'
             and data['data_mapping'] == 'DIN[i] -> word[A][i] -> DOUT[i]', label, 'invalid bus mapping')
    _require(data['sample'] == {'pin': 'CLK', 'edge': 'rising'}
             and data['initial'] == {'words': 'unknown', 'DOUT': 'unknown'}, label, 'invalid sampling or initial state')
    modes = [dict(name='idle', when='!CS', storage='hold', DOUT='hold'),
             dict(name='write', when='CS & WE', storage='word[A] <- DIN', DOUT='hold'),
             dict(name='read', when='CS & !WE', storage='hold', DOUT='word[A]')]
    _require(data['modes'] == modes, label, 'invalid mode declarations')
    timing = dict(
        related_pin='CLK',
        propagation=[{'to': 'DOUT[*]', 'type': 'rising_edge', 'mode': 'read',
                      'tables': ['cell_rise', 'cell_fall', 'rise_transition', 'fall_transition']}],
        input_checks=[{'pin': 'A[*]', 'modes': ['read', 'write']}, {'pin': 'DIN[*]', 'modes': ['write']},
                      {'pin': 'WE', 'when': 'CS'}, {'pin': 'CS', 'when': 'always'}],
        input_check_types=['setup_rising', 'hold_rising'], input_transitions=['rise', 'fall'],
        clock_limits=['min_pulse_width_high', 'min_pulse_width_low', 'minimum_period'],
    )
    _require(data['timing'] == timing, label, 'invalid timing declarations')
    ports = _list(data['ports_in_order'], label)
    _require(len(ports) == len(_ports(member)), label, 'wrong port count')
    for port, (name, width, direction, role) in zip(ports, _ports(member), strict=True):
        port_label = f'{label} {name}'
        fields = 'name width direction role'
        if width > 1:
            fields += ' range'
        if name in ('CS', 'WE'):
            fields += ' active'
        if name == 'DOUT':
            fields += ' max_capacitance_ff'
        _fields(port, fields, port_label)
        _require((port['name'], port['direction'], port['role']) == (name, direction, role)
                 and type(port['width']) is int and port['width'] == width, port_label, 'invalid port identity')
        if width > 1:
            span = port['range']
            _require(span == [width - 1, 0] and all(type(i) is int for i in span), port_label, 'invalid bus range')
        if 'active' in port:
            _require(type(port['active']) is int and port['active'] == 1, port_label, 'invalid active level')
        if 'max_capacitance_ff' in port:
            load = port['max_capacitance_ff']
            _require(type(load) in (float, int) and load > 0, port_label, 'invalid output load')
    return _pins((port['name'], port['width']) for port in ports)


def _tokens(source, label, *, pattern=_TOKEN):
    index = 0
    while match := pattern.search(source, index):
        index = match.end()
        token = match[0]
        if token == '/*':
            end = source.find('*/', index)
            _require(end >= 0, label, 'unclosed comment')
            index = end + 2
        elif match['line_comment']:
            end = source.find('\n', index)
            index = len(source) if end < 0 else end + 1
        elif token == '"':
            try:
                quoted, index = json.decoder.scanstring(source, index)
            except json.JSONDecodeError:
                raise _Invalid(f'{label}: malformed quoted string') from None
            # Keep quoted values distinct from syntax and keywords.
            yield (quoted,)
        else:
            yield token


def _lef_tokens(source, label):
    for count, token in enumerate(_tokens(source, label, pattern=_LEF_TOKEN), 1):
        _require(count <= _LEF_TOKEN_LIMIT, label, 'LEF token count exceeds limit')
        yield token


def _lef_identity(source, label):
    identities = {kind: [] for kind in ('MACRO', 'PIN', 'SITE', 'LAYER')}
    tokens = _lef_tokens(source, label)
    blocks = []
    for keyword in tokens:
        parent = blocks[-1][0] if blocks else None
        if keyword == 'END':
            if not blocks:
                _require(next(tokens, None) == 'LIBRARY' and next(tokens, None) is None,
                         label, 'missing or misplaced LEF library end')
                return identities
            kind, name, qualifier = blocks.pop()
            _require(name is None or next(tokens, None) == name, label, f'mismatched LEF {kind} end')
            if kind in identities:
                identities[kind].append((name, qualifier) if kind in ('SITE', 'LAYER') else name)
        elif keyword in _LEF_CHILDREN.get(parent, ()):
            if keyword in ('PORT', 'OBS'):
                name = None
            elif keyword in ('UNITS', 'PROPERTYDEFINITIONS'):
                name = keyword
            else:
                name = next(tokens, None)
                _require(type(name) is str and name not in (';', 'END'), label, f'missing LEF {keyword} name')
                _require(name.isascii(), label, f'non-ASCII LEF {keyword} name')
            blocks.append((keyword, name, None))
        elif (parent, keyword) in (('SITE', 'CLASS'), ('LAYER', 'TYPE')):
            kind, name, qualifier = blocks[-1]
            value = next(tokens, None)
            _require(qualifier is None and type(value) is str and next(tokens, None) == ';',
                     label, f'invalid LEF {kind} {keyword} statement')
            blocks[-1] = (kind, name, value)
        else:
            _require(parent == 'PROPERTYDEFINITIONS' or keyword not in ('PIN', 'MACRO', 'PORT', 'OBS'),
                     label, 'misplaced LEF block')
            for token in tokens:
                if token == ';':
                    break
                _require(token != 'END', label, 'missing LEF statement terminator')
            else:
                raise _Invalid(f'{label}: missing LEF statement terminator')
    _require(not blocks, label, 'unclosed LEF block')
    raise _Invalid(f'{label}: missing LEF library end')


def _cdl_directives(source):
    pending = []
    for match in re.finditer(r'[^\r\n]+', source):
        line = match[0].lstrip(' \t')
        if not line or line.startswith(('*', '$')):
            continue
        if line.startswith('+'):
            if pending:
                continuation = line[1:]
                if pending[0] == '.ENDS':
                    continuation = _CDL_COMMENT.split(continuation, maxsplit=1)[0]
                pending.extend(_CDL_WORD.findall(continuation))
            continue
        if pending:
            yield pending
            pending = []
        directive = _CDL_WORD.match(line)[0]
        if not directive.isascii():
            continue
        directive = directive.upper()
        if directive == '.END':
            return
        if directive in ('.SUBCKT', '.ENDS'):
            # Netgen treats dollar-prefixed words in a subcircuit header as ports.
            if directive == '.ENDS':
                line = _CDL_COMMENT.split(line, maxsplit=1)[0]
            pending = _CDL_WORD.findall(line)
            pending[0] = directive
    if pending:
        yield pending


def _gds_identity(raw, label):
    cells, references = set(), set()
    offset, cell = 0, None
    inside, named, end = False, False, False
    while offset < len(raw):
        _require(offset + 4 <= len(raw) and not end, label, 'malformed GDS record stream')
        size, kind, dtype = _GDS_HEADER.unpack_from(raw, offset)
        _require(size >= 4 and size % 2 == 0 and offset + size <= len(raw), label, 'malformed GDS record size')
        if offset == 0:
            _require((size, kind, dtype) == (6, 0, 2), label, 'missing GDS header')
        if kind == 5:  # BGNSTR
            _require(not inside, label, 'nested GDS structure')
            inside, named = True, False
        elif kind in (6, 18):  # STRNAME, SNAME
            name_bytes = raw[offset + 4:offset + size].removesuffix(b'\0')
            _require(inside and dtype == 6 and name_bytes and name_bytes.isascii(), label, 'invalid GDS cell name')
            name = name_bytes.decode('ascii')
            if kind == 6:
                _require(not named and name not in cells, label, 'duplicate GDS cell name')
                cell, named = name, True
                cells.add(cell)
            else:
                _require(named and name != cell, label, 'invalid GDS cell reference')
                references.add(name)
        elif kind == 7:  # ENDSTR
            _require(inside and named, label, 'invalid GDS structure end')
            inside = False
        elif kind == 4:  # ENDLIB
            _require(not inside and size == 4 and dtype == 0, label, 'invalid GDS library end')
            end = True
        offset += size
    _require(end and cells and references <= cells, label, 'incomplete GDS hierarchy')
    return cells - references


def _view_identity(raw, member, kind, terminals, label):
    master = _master(member)
    if kind == 'gds':
        actual = _gds_identity(raw, label)
        _require(actual == {master}, label, f'expected GDS top {master}')
        return
    source = _text(raw, label)
    if kind == 'cdl':
        subcircuits, active = {}, None
        for directive, *args in _cdl_directives(source):
            if directive == '.SUBCKT':
                _require(len(args) >= 2 and active is None, label, 'malformed CDL subcircuit')
                _require(args[0].isascii(), label, 'non-ASCII CDL subcircuit name')
                active = args[0].upper()
                _require(active not in subcircuits, label, 'duplicate CDL subcircuit')
                subcircuits[active] = args[1:]
            else:
                _require(active and (not args or (len(args) == 1 and args[0].isascii() and args[0].upper() == active)),
                         label, 'malformed CDL subcircuit end')
                active = None
        _require(active is None, label, 'unclosed CDL subcircuit')
        _require(subcircuits.keys() & {_master(name) for name in _MEMBERS} == {master},
                 label, f'expected CDL subcircuit {master}')
        _require(subcircuits[master] == terminals, label, 'CDL terminal order differs from contract')
        return
    if kind == 'lef':
        identities = _lef_identity(source, label)
        _require(identities['MACRO'] == [master], label, f'expected MACRO {master}')
        _require(Counter(identities['PIN']) == Counter(terminals), label, 'LEF pins differ from contract')
        return
    tokens = list(_tokens(source, label))
    names = [name for word, name in zip(tokens, tokens[1:]) if word == 'module']
    _require(names == [master], label, f'expected module {master}')
    _require(tokens.count('endmodule') == 1 and ('blackbox' in tokens) == (kind == 'blackbox'),
             label, 'wrong Verilog view kind')


def _standard_cells(names):
    return bool(names) and all(type(name) is str for name in names) and _binding(sorted(names)) == _STD_CELLS


def _shared_lef(raw, path, label):
    identities = _lef_identity(_text(raw, label), label)
    macros = identities['MACRO']
    if path == _STD_LEF:
        _require(_standard_cells(macros), label, 'expected standard-cell LEF')
        _require(identities['SITE'] == [('zpdk45_core', 'CORE')], label, 'expected zpdk45_core site with CLASS CORE')
    else:
        _require(not macros and identities['LAYER'] == _TECH_LAYERS,
                 label, 'expected technology LEF layer declarations')


def _liberty_identity(raw, path, corner, *, member=None, power=False, label):
    groups = {}
    stack = []
    tail = []
    for token in _tokens(_text(raw, label), label):
        if token == '{':
            name, argument = '', ''
            if len(tail) >= 4 and tail[-3] == '(' and tail[-1] == ')':
                name, argument = tail[-4], tail[-2]
                if type(argument) is tuple:
                    argument, = argument
            elif len(tail) >= 3 and tail[-2:] == ['(', ')']:
                name = tail[-3]
            if name in ('library', 'cell', 'operating_conditions', 'pg_pin', 'internal_power'):
                groups.setdefault((tuple(stack), name), []).append(argument)
            stack.append(name)
            _require(len(stack) <= 64, label, 'Liberty nesting exceeds 64 levels')
        elif token == '}':
            _require(stack, label, 'unmatched Liberty brace')
            stack.pop()
        tail.append(token)
        if len(tail) > 4:
            del tail[0]
    _require(not stack, label, 'unclosed Liberty group')
    expected = path.rsplit('/', 1)[-1].removesuffix('.lib')
    _require(groups.get(((), 'library')) == [expected], label, f'expected Liberty library {expected}')
    cells = groups.get((('library',), 'cell'))
    if member is None:
        _require(_standard_cells(cells), label, 'expected standard-cell Liberty catalog')
    else:
        _require(cells == [_master(member)], label, f'expected Liberty cell {_master(member)}')
    _require(groups.get((('library',), 'operating_conditions')) == [corner],
             label, f'expected Liberty operating corner {corner}')
    if power:
        rails = groups.get((('library', 'cell'), 'pg_pin'), [])
        internal = any(name == 'internal_power' and parents[:2] == ('library', 'cell')
                       for parents, name in groups)
        _require(sorted(rails) == sorted(_RAILS) and internal, label, 'missing power-qualified Liberty groups')


def _expect_inventory(hashes, version):
    expected = {_LOADER, _STD_LEF, _TECH_LEF}
    expected.update(_liberty('zpdk45_std', c, s) for c in _CORNERS for s in _SIDES)
    for member in (_MEMBERS if version == '1.5' else ('4x2',)):
        root = _root(member)
        expected.update(f'{root}/{name}' for name in (*_views(member).values(), 'macro.json', 'views.json',
                                                       'liberty/record.json'))
        for corner in _CORNERS:
            for side in _SIDES:
                path = _liberty(_library(member), corner, side)
                _require(path in hashes, f'{version} {member} {path}', f'missing {corner}/{side} Liberty pair side')
                expected.add(path)
    extra = hashes.keys() - expected
    if extra:
        path = min(extra)
        member = next((m + ' ' for m in _MEMBERS if _under(path, _root(m))), '')
        raise _Invalid(f'{version} {member}{path}: unexpected installed file')
    if missing := expected - hashes.keys():
        raise _Invalid(f'{version} {min(missing)}: missing installed file')


def _member_artifacts(hashes, data, version, member):
    root, library = _root(member), _library(member)
    contract_path, view_path, record_path = (f'{root}/{name}' for name in ('macro.json', 'views.json',
                                                                         'liberty/record.json'))
    label = f'{version} {member}'
    terminals = _contract(data[contract_path], member, f'{label} {contract_path}')
    view_label = f'{label} {view_path}'
    view = _json(data[view_path], view_label)
    _fields(view, 'schema contract_sha256 files', view_label)
    _require(type(view['schema']) is int and view['schema'] == 1, view_label, 'invalid view manifest schema')
    _require(view['contract_sha256'] == hashes[contract_path], view_label, 'stale contract SHA-256')
    bindings = {name: hashes[f'{root}/{name}'] for name in _views(member).values()}
    _require(type(view['files']) is dict, view_label, 'invalid view bindings')
    for name, expected in bindings.items():
        _require(view['files'].get(name) == expected, f'{label} {root}/{name}', 'view manifest SHA-256 mismatch')
    _require(view['files'].keys() == bindings.keys(), view_label, 'unexpected view binding')
    for kind, name in _views(member).items():
        path = f'{root}/{name}'
        _view_identity(data[path], member, kind, terminals, f'{label} {path}')

    record_label = f'{label} {record_path}'
    record = _json(data[record_path], record_label)
    _require(type(record) is dict and record.get('provenance') == 'measured',
             record_label, 'expected measured Liberty record')
    _require(record.get('schema') == _RECORD_SCHEMAS[version], record_label,
             f'expected measured record schema {_RECORD_SCHEMAS[version]}')
    _require(record.get('master') == _master(member), record_label, 'record master differs from member')
    _require(record.get('contract_sha256') == hashes[contract_path], record_label, 'stale contract SHA-256')
    for field in ('freeze_sha256', 'collection_sha256'):
        _digest(record.get(field), f'{record_label} {field}')
    tool = record.get('tool')
    _require(type(tool) is dict and tool.get('lock_sha256') == _LOCK, record_label, 'wrong measured tool lock')
    _require(type(record.get('bounds')) is dict and record['bounds'], record_label, 'missing measured bounds')
    pairs = {}
    for entry in _list(record.get('files'), record_label):
        _fields(entry, 'corner view filename sha256', record_label)
        corner = _string(entry['corner'], record_label)
        side = _string(entry['view'], record_label)
        _require(corner in _CORNERS and side in _SIDES, record_label, 'invalid corner/side')
        path = _liberty(library, corner, side)
        file_label = f'{label} {path}'
        _require((corner, side) not in pairs, file_label, 'duplicate Liberty binding')
        _require(entry['filename'] == path.rsplit('/', 1)[-1], file_label, 'Liberty binding filename mismatch')
        _require(entry['sha256'] == hashes[path], file_label, 'Liberty record SHA-256 mismatch')
        pairs[corner, side] = path
    for corner in _CORNERS:
        for side in _SIDES:
            path = _liberty(library, corner, side)
            file_label = f'{label} {path}'
            _require((corner, side) in pairs, file_label, f'missing {corner}/{side} Liberty record pair side')
            _liberty_identity(data[path], path, corner, member=member, power=version == '1.5', label=file_label)
            if version == '1.4':
                _require(hashes[path] == _LEGACY_TIMING[corner, side], file_label, 'original timing SHA-256 mismatch')


def _tcl_commands(source, label, *, list_words=False, substitutions=None):
    """Read literal commands and keep grouped words intact without evaluating Tcl."""
    source = source.replace('\r\n', '\n').replace('\r', '\n')
    source = re.sub(r'\\\\|\\\n[ \t]*', lambda match: ' ' if '\n' in match[0] else match[0], source)
    words, groups = [], []
    start = index = bracket_count = bracket_start = 0
    while match := _TCL_SPECIAL.search(source, index):
        char = match[0]
        index = match.end()
        if char.startswith('\\'):
            continue
        closing = groups[-1] if groups else None
        if char == closing:
            groups.pop()
            if char == ']':
                bracket_count -= 1
                if substitutions is not None and not bracket_count:
                    substitutions.append(source[bracket_start:match.start()])
        elif closing == '}':
            if char == '{':
                groups.append('}')
        elif ((char == '[' and not list_words)
              or (char in '{"' and closing != '"' and (groups or match.start() == start))):
            groups.append(_TCL_GROUP_END[char])
            if char == '[':
                if not bracket_count:
                    bracket_start = index
                bracket_count += 1
        elif not groups:
            if not list_words and char == '#' and not words and start == match.start():
                end = source.find('\n', index)
                start = index = len(source) if end < 0 else end + 1
            elif char in '\n \t\v\f' or (char == ';' and not list_words):
                if start < match.start():
                    words.append(source[start:match.start()])
                start = index
                if not list_words and char in ';\n' and words:
                    yield words
                    words = []
    _require(not groups, label, 'unclosed Tcl word')
    if start < len(source):
        words.append(source[start:])
    if words:
        yield words


def _tcl_literal(word):
    if (word[0], word[-1]) in (('{', '}'), ('"', '"')):
        return word[1:-1]
    return word


def _tcl_constant_word(word, *, list_word=False):
    if not list_word and word.startswith('{*}') and word != '{*}':
        return None
    if word.startswith('{'):
        return _tcl_literal(word)
    script = _tcl_literal(word)
    if not list_word and any(match[1] is None for match in _TCL_QUOTED_SPECIAL.finditer(script)):
        return None

    def unescape(match):
        escape = match[1]
        if escape is None:
            return match[0]
        if len(escape) > 1 and escape[0] in 'xuU':
            codepoint = int(escape[1:], 16)
            return chr(codepoint) if codepoint <= 0xFFFF else '\ufffd'
        if escape[0] in '01234567':
            return chr(int(escape, 8))
        return _TCL_BACKSLASH.get(escape, escape)

    return _TCL_QUOTED_SPECIAL.sub(unescape, script)


def _tcl_qualify(name, namespace):
    name = re.sub(r':{2,}', '::', name)
    if name.startswith('::'):
        return name[2:]
    return f'{namespace}::{name}' if namespace else name


def _loader_declarations(source, label, namespace=''):
    diagnostic = _TCL_STATIC_DECLARATION
    for name, *args in _tcl_commands(source, label):
        command = _tcl_qualify(_tcl_constant_word(name) or '', '')
        _require(command in _TCL_SOURCE_COMMANDS, label, diagnostic)
        if command == 'proc':
            words = [_tcl_constant_word(word) for word in args]
            _require(len(words) == 3 and None not in words, label, diagnostic)
            procedure = _tcl_qualify(words[0], namespace)
            owner, _, local = procedure.rpartition('::')
            _require(owner in ('', 'zpdk45') and _TCL_BINDING.fullmatch(local)
                     and local not in _TCL_RESERVED_COMMANDS, label, diagnostic)
            yield procedure, args[1:]
        elif command in ('eval', 'namespace'):
            target = namespace
            if command == 'namespace':
                _require(len(args) >= 3 and _tcl_constant_word(args[0]) == 'eval', label, diagnostic)
                target = _tcl_constant_word(args[1])
                _require(target, label, diagnostic)
                target = _tcl_qualify(target, namespace)
                _require(target in ('', 'zpdk45'), label, diagnostic)
                args = args[2:]
            scripts = [_tcl_constant_word(word) for word in args]
            _require(scripts and None not in scripts, label, diagnostic)
            # Tcl concatenates multiple script arguments, trimming whitespace around each.
            if len(scripts) > 1:
                stripped = [script.strip(' \t\n\r\v\f') for script in scripts]
                _require(all(not part.endswith('\\') for part in stripped), label, diagnostic)
                scripts = stripped
            yield from _loader_declarations(' '.join(scripts), label, target)
        else:
            # Source-time setup may bind scalars and compute the installed path.
            _require(len(args) == 2 and _TCL_BINDING.fullmatch(_tcl_constant_word(args[0]) or '')
                     and _tcl_source_value(args[1], label), label, diagnostic)


def _tcl_source_value(word, label):
    if _tcl_constant_word(word) is not None:
        return True
    command = _tcl_substitution(word, label)
    if command == ['info', 'script']:
        return True
    return (len(command) >= 3 and command[0] == 'file'
            and (command[1] == 'join' or len(command) == 3 and command[1] in ('dirname', 'normalize'))
            and all(_tcl_source_value(arg, label) for arg in command[2:]))


def _tcl_variables(word):
    return {braced or bare for braced, bare in _TCL_VARIABLE.findall(word)}


def _tcl_variable_reference(word):
    reference = _TCL_VARIABLE.fullmatch(_tcl_literal(word) if word.startswith('"') else word)
    return (reference[1] or reference[2]) if reference else None


def _tcl_substitution(word, label):
    if word.startswith('[') and word.endswith(']'):
        commands = iter(_tcl_commands(word[1:-1], label))
        one = next(commands, ())
        if next(commands, None) is None:
            return one
    return ()


def _tcl_master_list_source(word, label):
    if reference := _tcl_variable_reference(word):
        return reference
    command = _tcl_substitution(_tcl_literal(word) if word.startswith('"') else word, label)
    if len(command) == 4 and command[0].removeprefix('::') == 'lrange' and command[2:] == ['0', 'end']:
        return _tcl_variable_reference(command[1])
    return None


def _tcl_value_depends_on(word, names, label):
    word = word.removeprefix('{*}')
    if not names or word.startswith('{'):
        return False
    if word.startswith('"'):
        word = _tcl_literal(word)
    if word.startswith('[') and word.endswith(']'):
        substitution = _tcl_substitution(word, label)
        if not substitution or substitution[0].removeprefix('::') not in _TCL_VALUE_COMMANDS:
            return False
        return any(_tcl_value_depends_on(arg, names, label) for arg in substitution[1:])
    return bool(names & _tcl_variables(word))


def _tcl_check_substitutions(word, label, *, hash_helper=False):
    substitutions = []
    # At an argument position, a leading hash is part of the word.
    for _ in _tcl_commands('list ' + word, label, substitutions=substitutions):
        pass
    for source in substitutions:
        commands = list(_tcl_commands(source, label))
        _require(len(commands) == 1, label, _TCL_STATIC_SELECTION)
        name, *args = commands[0]
        command = _tcl_qualify(_tcl_constant_word(name) or '', '')
        if hash_helper and command == 'catch':
            # The installed hash helper runs a fixed command with a scalar input path.
            _require(len(args) == 2 and _TCL_HASH_SCRIPT.fullmatch(_tcl_constant_word(args[0]) or '')
                     and _TCL_BINDING.fullmatch(_tcl_constant_word(args[1]) or ''), label, _TCL_STATIC_SELECTION)
            continue
        _require(command in _TCL_VALUE_COMMANDS, label, _TCL_STATIC_SELECTION)
        if command in _TCL_VALUE_SUBCOMMANDS:
            subcommand = _tcl_constant_word(args[0]) if args else None
            _require(subcommand in _TCL_VALUE_SUBCOMMANDS[command], label, _TCL_STATIC_SELECTION)
        if command == 'set':
            _require(len(args) == 1 and not args[0].startswith('{*}'), label, _TCL_STATIC_SELECTION)
        if command == 'expr':
            expression = _tcl_constant_word(args[0]) if len(args) == 1 else None
            _require(expression is not None, label, _TCL_STATIC_SELECTION)
            _tcl_check_substitutions(expression, label, hash_helper=hash_helper)
        for arg in args:
            _require(not arg.startswith('{*}'), label, _TCL_STATIC_SELECTION)
            _tcl_check_substitutions(arg, label, hash_helper=hash_helper)


def _tcl_switch_cases(args, label):
    index = 0
    if args and _tcl_constant_word(args[index]) == '-exact':
        index += 1
    end_options = index < len(args) and _tcl_constant_word(args[index]) == '--'
    if end_options:
        index += 1
    _require(index + 1 < len(args), label, _TCL_STATIC_SELECTION)
    selector, *cases = args[index:]
    _require(end_options or not (_tcl_constant_word(selector) or '').startswith('-'), label, _TCL_STATIC_SELECTION)
    cases = [_tcl_constant_word(word) for word in cases]
    _require(None not in cases, label, _TCL_STATIC_SELECTION)
    if len(cases) == 1:
        cases = [_tcl_constant_word(word, list_word=True)
                 for row in _tcl_commands(cases[0], label, list_words=True) for word in row]
    _require(cases and len(cases) % 2 == 0 and cases[-1] != '-', label, _TCL_STATIC_SELECTION)
    return selector, list(zip(cases[::2], cases[1::2]))


def _tcl_if_branches(args, label):
    words = [_tcl_constant_word(word) for word in args]
    _require(words and None not in words, label, _TCL_STATIC_SELECTION)
    index = 0
    while True:
        test = words[index]
        index += 1
        if index < len(words) and words[index] == 'then':
            index += 1
        _require(index < len(words), label, _TCL_STATIC_SELECTION)
        yield test, words[index]
        index += 1
        if index == len(words) or words[index] != 'elseif':
            break
        index += 1
        _require(index < len(words), label, _TCL_STATIC_SELECTION)
    if index < len(words) and words[index] == 'else':
        index += 1
        _require(index < len(words), label, _TCL_STATIC_SELECTION)
    _require(len(words) - index <= 1, label, _TCL_STATIC_SELECTION)
    yield None, words[index] if index < len(words) else ''


def _tcl_resolve_command(word, procedure, procedures):
    name = _tcl_constant_word(word) or ''
    command = _tcl_qualify(name, '')
    local = _tcl_qualify(name, procedure.rpartition('::')[0])
    return command, local if local in procedures else command


def _tcl_loop_body(args, label):
    _require(len(args) >= 3 and len(args) % 2, label, _TCL_STATIC_SELECTION)
    script = _tcl_constant_word(args[-1])
    _require(script is not None, label, _TCL_STATIC_SELECTION)
    return script


def _tcl_validate_body(body, label, procedure, procedures):
    """Check all nested scripts, including paths that cannot select a view."""
    hash_helper = procedure == _TCL_HASH_HELPER
    for word, *args in _tcl_commands(body, label):
        command, helper = _tcl_resolve_command(word, procedure, procedures)
        _require(command in _TCL_BODY_COMMANDS | {'set'} | _TCL_VIEW_READS | _TCL_BODY_EXITS
                 or helper in procedures, label, _TCL_STATIC_SELECTION)
        for index, arg in enumerate(args):
            _require(not arg.startswith('{*}') or command == 'lappend' and index > 0,
                     label, _TCL_STATIC_SELECTION)
            _tcl_check_substitutions(arg.removeprefix('{*}'), label, hash_helper=hash_helper)
        scripts = ()
        if command == 'foreach':
            scripts = (_tcl_loop_body(args, label),)
        elif command == 'if':
            branches = list(_tcl_if_branches(args, label))
            for test, _ in branches:
                if test is not None:
                    _tcl_check_substitutions(test, label, hash_helper=hash_helper)
            scripts = (script for _, script in branches)
        elif command == 'switch':
            _, cases = _tcl_switch_cases(args, label)
            scripts = (script for _, script in cases if script != '-')
        for script in scripts:
            _tcl_validate_body(script, label, procedure, procedures)


def _tcl_branches(command, args, master_lists, dependent, label, controlled):
    if command == 'switch':
        selector, cases = _tcl_switch_cases(args, label)
        fallback = cases.pop()[1] if cases[-1][0] == 'default' else None
        scripts, body = {}, fallback
        for pattern, script in reversed(cases):
            # A hyphen body shares the next case's script, including the default's.
            if script != '-':
                body = script
            scripts[pattern] = body
        literal = _tcl_constant_word(selector)
        if literal is not None:
            yield scripts.get(literal, fallback) or '', controlled, True
        else:
            branches = dict.fromkeys((*scripts.values(), fallback or ''))
            conditional = controlled or (
                len(branches) > 1 and _tcl_value_depends_on(selector, master_lists | dependent, label))
            for script in branches:
                yield script, conditional, True
        return

    branches = []
    conditional = False
    reachable = True
    for test, script in _tcl_if_branches(args, label):
        value = test.strip().lower() if test is not None else 'true'
        conditional |= bool(test and dependent & _tcl_variables(test))
        branches.append((script, conditional, reachable and value not in ('0', 'false', 'no', 'off')))
        if value in ('1', 'true', 'yes', 'on'):
            reachable = False
    distinct_scripts = len({script for script, _, reachable in branches if reachable}) > 1
    for script, conditional, reachable in branches:
        yield script, controlled or conditional and distinct_scripts, reachable


def _tcl_helper_selection(name, args, master_lists, dependent, label, procedures, calls, controlled):
    _require(name not in calls, label, _TCL_STATIC_SELECTION)
    formal_word, body = procedures[name]
    family = _FAMILY_FORMALS.fullmatch(formal_word)
    if family:
        parameters = [family['corner'], family['masters']]
        required = 1
    else:
        parameters = (_tcl_constant_word(formal_word) or '').split()
        required = len(parameters)
    _require(required <= len(args) <= len(parameters) and len(parameters) == len(set(parameters))
             and all(_TCL_BINDING.fullmatch(param) for param in parameters), label, _TCL_STATIC_SELECTION)
    passed = list(zip(parameters, args))
    lists = {param for param, arg in passed if _tcl_master_list_source(arg, label) in master_lists}
    values = {param for param, arg in passed if _tcl_value_depends_on(arg, dependent, label)}
    selects, _ = _tcl_selects_views(_tcl_constant_word(body), lists, values, label, procedures,
                                    (*calls, name), controlled=controlled)
    return selects


def _tcl_selects_views(body, master_lists, dependent, label, procedures, calls, *, controlled=False):
    # Follow loop values through assignments and aggregations to view reads.
    selected_views = False
    reaches_next = True
    for word, *args in _tcl_commands(body, label):
        if not reaches_next:
            break
        command, helper = _tcl_resolve_command(word, calls[-1], procedures)
        if command in ('set', 'lappend') and len(args) >= 2:
            target = _tcl_constant_word(args[0]) or ''
            _require(_TCL_BINDING.fullmatch(target), label, _TCL_STATIC_SELECTION)
            uses_master = controlled or any(_tcl_value_depends_on(word, dependent, label) for word in args[1:])
            copies_list = command == 'set' and _tcl_master_list_source(args[1], label) in master_lists
            master_lists.discard(target)
            if copies_list:
                master_lists.add(target)
            if command == 'set':
                dependent.discard(target)
            if uses_master:
                dependent.add(target)
        elif command == 'unset':
            targets = {_tcl_constant_word(word) or '' for word in args if word not in ('-nocomplain', '--')}
            _require(all(_TCL_BINDING.fullmatch(target) for target in targets), label, _TCL_STATIC_SELECTION)
            master_lists.difference_update(targets)
            dependent.difference_update(targets)
        elif command == 'foreach':
            script = _tcl_loop_body(args, label)
            targets, selected = set(), set()
            must_iterate = False
            for names, values in zip(args[:-1:2], args[1:-1:2]):
                items = set((_tcl_constant_word(names) or '').split())
                _require(items and all(_TCL_BINDING.fullmatch(item) for item in items), label, _TCL_STATIC_SELECTION)
                targets.update(items)
                must_iterate |= bool((_tcl_constant_word(values) or '').strip(' \t\n\r\v\f'))
                if (_tcl_master_list_source(values, label) in master_lists
                        or _tcl_value_depends_on(values, dependent, label)):
                    selected.update(items)
            loop_lists, loop_dependent = master_lists - targets, dependent - targets | selected
            selects, continues = _tcl_selects_views(script, loop_lists, loop_dependent, label, procedures, calls,
                                                     controlled=controlled)
            selected_views |= selects
            if must_iterate:
                master_lists.clear()
                dependent.clear()
                reaches_next = continues
            if continues:
                master_lists.update(loop_lists)
                dependent.update(loop_dependent)
        elif command in ('if', 'switch'):
            outgoing_lists, outgoing_dependent = set(), set()
            reaches_next = False
            for script, conditional, reachable in _tcl_branches(
                command, args, master_lists, dependent, label, controlled,
            ):
                branch_lists, branch_dependent = master_lists.copy(), dependent.copy()
                selects, continues = _tcl_selects_views(script, branch_lists, branch_dependent, label,
                                                         procedures, calls, controlled=conditional)
                selected_views |= reachable and selects
                if reachable and continues:
                    reaches_next = True
                    outgoing_lists.update(branch_lists)
                    outgoing_dependent.update(branch_dependent)
            master_lists.clear()
            master_lists.update(outgoing_lists)
            dependent.clear()
            dependent.update(outgoing_dependent)
        elif command in _TCL_VIEW_READS:
            selected_views |= bool(args) and (controlled or _tcl_value_depends_on(args[-1], dependent, label))
        elif command in _TCL_BODY_EXITS:
            reaches_next = False
        elif helper in procedures:
            selected_views |= _tcl_helper_selection(helper, args, master_lists, dependent, label,
                                                    procedures, calls, controlled)
        else:
            _require(command == 'variable' and len(args) == 1
                     and _TCL_BINDING.fullmatch(_tcl_constant_word(args[0]) or ''), label, _TCL_STATIC_SELECTION)
            target = _tcl_constant_word(args[0])
            master_lists.discard(target)
            dependent.discard(target)
    return selected_views, reaches_next


def _family_loader(source, label):
    declarations = list(_loader_declarations(source, label))
    procedures = {}
    for name, definition in declarations:
        _require(name == _LOAD_COMMAND or name not in procedures, label,
                 f'{_TCL_STATIC_DECLARATION}: procedure {name} is redefined')
        procedures[name] = definition
    declaration = procedures.get(_LOAD_COMMAND, ())
    formals = _FAMILY_FORMALS.fullmatch(declaration[0]) if len(declaration) == 2 else None
    _require(formals and formals['corner'] != formals['masters'] and declaration[1].startswith('{'), label,
             f'{_LOAD_COMMAND} must accept a corner and an optional master list')
    for name, (_, body) in declarations:
        _tcl_validate_body(_tcl_constant_word(body), label, name, procedures)
    selects, _ = _tcl_selects_views(_tcl_literal(declaration[1]), {formals['masters']}, set(), label,
                                    procedures, (_LOAD_COMMAND,))
    _require(selects, label,
             f'{_LOAD_COMMAND} must select views from the requested masters')


def _release(value, version):
    hashes, data = _inventory(value, version, payload=True)
    _expect_inventory(hashes, version)
    loader_label = f'{version} {_LOADER}'
    if version == '1.4':
        _require(hashes[_LOADER] == _LEGACY_LOADER, loader_label, 'original 1.4 loader SHA-256 mismatch')
        shared_timing = {path.decode('ascii'): digest.decode('ascii')
                         for path, digest in _LEGACY_SHARED_TIMING.findall(data[_LOADER])}
    else:
        _family_loader(_text(data[_LOADER], loader_label), loader_label)
    for path in (_STD_LEF, _TECH_LEF):
        _shared_lef(data[path], path, f'{version} {path}')
    for corner in _CORNERS:
        for side in _SIDES:
            path = _liberty('zpdk45_std', corner, side)
            label = f'{version} {path}'
            if version == '1.4':
                # The pinned loader authenticates the exact published library bytes.
                _require(hashes[path] == shared_timing.get(path), label, 'SHA-256 differs from original 1.4 loader')
            else:
                _liberty_identity(data[path], path, corner, label=label)
    for member in (_MEMBERS if version == '1.5' else ('4x2',)):
        _member_artifacts(hashes, data, version, member)
    return hashes


def _location(bundle):
    roots = {name: _path(bundle[name], name, absolute=True)
             for name in ('checkout', 'previous_checkout', 'kit', 'roundtrip_kit')}
    for name in ('kit', 'roundtrip_kit'):
        for checkout in ('checkout', 'previous_checkout'):
            root, source = roots[name], roots[checkout]
            _require(not (_under(root, source) or _under(source, root)), name, f'overlaps {checkout}')
    kit, disposable = roots['kit'], roots['roundtrip_kit']
    _require(not (_under(kit, disposable) or _under(disposable, kit)),
             'roundtrip_kit', 'overlaps relocated kit')
    return roots


def _status_list_item(line, paragraph, sibling):
    item = _STATUS_LIST_ITEM.match(line)
    if not item:
        return None
    marker = item['marker']
    empty = item.end() == len(line)
    if paragraph and marker[-1] != sibling and (empty or len(marker) > 1 and int(marker[:-1]) != 1):
        return None
    spaces = item.end() - item.end('marker')
    return item.end('marker') + (spaces if not empty and spaces <= 4 else 1), marker[-1]


def _status_opening_fence(line):
    marker = _STATUS_FENCE.fullmatch(line)
    if marker and (marker['marker'][0] == '~' or '`' not in marker['info']):
        return marker
    return None


def _status_html_end(line, paragraph):
    for opener, closer in _STATUS_HTML_BLOCKS:
        if opener.match(line):
            return closer
    if not paragraph and _STATUS_HTML_TAG.fullmatch(line):
        return _STATUS_BLANK
    return None


def _status_releases(source):
    fence = ''
    html_end = None
    containers = []
    empty_item = None
    paragraph = False
    for line in re.split(r'\r\n|\r|\n', source):
        line = relative = line.expandtabs(4)
        for depth, (indent, marker) in enumerate(containers):
            if marker == '>':
                quote = _STATUS_QUOTE.match(relative)
                if not quote:
                    break
                relative = relative[quote.end():]
            else:
                if relative.strip(' ') and not relative.startswith(' ' * indent):
                    break
                relative = relative[indent:]
        else:
            depth = len(containers)

        if empty_item is not None:
            if not relative.strip(' '):
                depth = min(depth, empty_item)
            empty_item = None
        if depth < len(containers):
            sibling = containers[depth][1]
            if (paragraph and relative.strip(' ') and not _STATUS_ATX.match(relative)
                    and not _STATUS_QUOTE.match(relative) and not _STATUS_BREAK.fullmatch(relative)
                    and not _status_opening_fence(relative) and not _status_html_end(relative, True)
                    and not _status_list_item(relative, True, sibling)):
                # An outdented line can continue an open paragraph in the container.
                if release := _STATUS_RELEASE.fullmatch(line):
                    yield release['version']
                continue
            del containers[depth:]
            paragraph = False
            fence = ''
            html_end = None

        if fence:
            marker = _STATUS_FENCE.fullmatch(relative)
            if marker and marker['marker'].startswith(fence) and not marker['info'].strip(' \t'):
                fence = ''
            continue
        if html_end:
            if html_end.search(relative):
                html_end = None
            continue

        while not _STATUS_BREAK.fullmatch(relative):
            if quote := _STATUS_QUOTE.match(relative):
                indent, marker = quote.end(), '>'
            elif item := _status_list_item(relative, paragraph, None):
                indent, marker = item
            else:
                break
            containers.append((indent, marker))
            relative = relative[indent:]
            if marker != '>' and not relative.strip(' '):
                empty_item = len(containers) - 1
            paragraph = False

        if _STATUS_BREAK.fullmatch(relative) or (paragraph and _STATUS_SETEXT.fullmatch(relative)):
            paragraph = False
            continue
        if marker := _status_opening_fence(relative):
            fence = marker['marker']
            paragraph = False
            continue
        if closer := _status_html_end(relative, paragraph):
            html_end = None if closer.search(relative) else closer
            paragraph = False
            continue
        heading = _STATUS_ATX.match(relative)
        release = _STATUS_RELEASE.fullmatch(relative if heading else line)
        if release:
            yield release['version']
        paragraph = bool(relative.strip(' ') and not heading and (paragraph or not relative.startswith('    ')))


def _round_trip(entries, roots, releases):
    _list(entries, 'round-trip')
    _require(len(entries) == len(_STEPS), 'round-trip', 'expected initial, legacy and restored captures')
    snapshots = {}
    for entry, (step, version) in zip(entries, _STEPS.items(), strict=True):
        label = f'round-trip {step}'
        _fields(entry, 'step version manifest status', label)
        _require((entry['step'], entry['version']) == (step, version), label, 'wrong release switch order')
        manifest, _ = _inventory(entry['manifest'], label)
        _expect_inventory(manifest, version)
        status = entry['status']
        _fields(status, 'exit_code report binding', label)
        _zero(status['exit_code'], f'{label} status')
        status_text = status['report']
        _require(type(status_text) is str and 0 < len(status_text) <= 65536 and status_text.strip(),
                 label, 'empty or malformed status report')
        binding = _digest(status['binding'], f'{label} status binding')
        _require(binding == _binding([step, version, roots['roundtrip_kit'], _LOCK, manifest, status_text]),
                 label, 'stale status binding')
        _require(list(_status_releases(status_text)) == [version],
                 label, f'published status must declare Release {version}')
        if version == '1.4':
            for path, digest in manifest.items():
                _require(digest == releases[version][path], f'{label} {path}', 'preserved 1.4 SHA-256 mismatch')
        snapshots[step] = manifest
    return snapshots


def _rollback(value, releases):
    label = 'rollback'
    _fields(value, 'exit_code previous_version injected_failure before after retry', label)
    _zero(value['exit_code'], label)
    previous = _string(value['previous_version'], label)
    _require(previous in releases, label, 'unknown previous version')
    _require(type(value['injected_failure']) is bool, label, 'expected staging-failure observation')
    captures = {}
    for step in ('before', 'after', 'retry'):
        capture = value[step]
        capture_label = f'{label} {step}'
        _fields(capture, 'manifest verified', capture_label)
        hashes, _ = _inventory(capture['manifest'], capture_label)
        _require(type(capture['verified']) is bool, capture_label, 'expected verification observation')
        captures[step] = hashes
    _require(captures['before'] == releases[previous] and value['before']['verified'],
             'rollback before', 'expected a verifiable previous install')
    return captures


def _file_reference(entry, root, hashes, label):
    path = _path(entry['path'], label, absolute=True)
    _require(path.startswith(root + '/'), label, f'{path}: checkout fallback or input outside kit')
    relative = path[len(root) + 1:]
    digest = _digest(entry['sha256'], f'{label} {relative}')
    _require(hashes.get(relative) == digest, f'{label} {relative}', 'input SHA-256 differs from snapshot')
    return relative


def _probe_matrix():
    single = [(_master(member),) for member in _MEMBERS]
    mixed = tuple(_master(member) for member in ('8x4', '4x2', '8x2'))
    return {(step, tool, corner, request)
            for step in ('relocated', *_STEPS)
            for tool in _TOOLS for corner in _CORNERS
            for request in ((None, *single, mixed, (mixed[0], _UNKNOWN)) if step == 'relocated' else (None,))}


def _validate_probes(entries, roots, snapshots):
    remaining = _probe_matrix()
    for probe in _list(entries, 'loader probes'):
        _fields(probe, 'step tool corner command request exit_code source events refusal instances', 'loader probe')
        step, tool, corner = (_string(probe[key], 'loader probe') for key in ('step', 'tool', 'corner'))
        request = probe['request']
        if request is not None:
            request = tuple(_string(master, 'loader request') for master in _list(request, 'loader request'))
        label = f'{step} {tool} {corner} loader'
        case = step, tool, corner, request
        _require(case in remaining, label, 'unexpected or duplicate probe case')
        remaining.remove(case)
        _zero(probe['exit_code'], label)
        _require(probe['command'] == _LOAD_COMMAND, label, f'expected invocation of {_LOAD_COMMAND}')
        root = roots['kit' if step == 'relocated' else 'roundtrip_kit']
        hashes = snapshots[step]

        source = probe['source']
        _fields(source, 'path sha256', label)
        _require(_file_reference(source, root, hashes, label) == _LOADER, label, 'wrong loader source')
        if probe['refusal'] is not None:
            _string(probe['refusal'], label, empty=True)
        for event in _list(probe['events'], label):
            _fields(event, 'op path sha256 exit_code', label)
            _require(event['op'] in ('hash', 'read_min', 'read_max', 'read_lef'), label, 'unknown trace operation')
            _zero(event['exit_code'], f'{label} trace event')
            _file_reference(event, root, hashes, label)
        names = set()
        for instance in _list(probe['instances'], label):
            _fields(instance, 'name cell pins rails early_library late_library', f'{label} instance')
            name = _string(instance['name'], label)
            _require(name not in names, label, 'duplicate instance name')
            names.add(name)
            for field in ('cell', 'early_library', 'late_library'):
                _string(instance[field], f'{label} {name} {field}')
            for field in ('pins', 'rails'):
                mapping = instance[field]
                _require(type(mapping) is dict, f'{label} {name} {field}', 'expected pin mapping object')
                for pin, net in mapping.items():
                    _string(pin, f'{label} {name} {field}')
                    _string(net, f'{label} {name} {field}')
    _require(not remaining, 'loader probes', 'missing required probe case')


def _validate_hierarchy(value, root, hashes):
    _fields(value, 'gds cdl', 'hierarchy')
    for kind, report in value.items():
        label = f'{kind.upper()} hierarchy'
        _fields(report, 'exit_code instances', label)
        _zero(report['exit_code'], label)
        names = set()
        for edge in _list(report['instances'], label):
            _fields(edge, 'name cell path sha256', label)
            name = _string(edge['name'], label)
            _require(name not in names, label, 'duplicate instance name')
            names.add(name)
            _string(edge['cell'], label)
            _file_reference(edge, root, hashes, label)


def _tool_observations(bundle, roots, releases):
    report = _json(bundle['report'], 'report')
    receipt = _digest(bundle['capture_report_sha256'], 'capture report receipt')
    _require(receipt == _hash(bundle['report']), 'report', 'SHA-256 differs from capture receipt')
    _fields(report, 'schema binding round_trip rollback probes hierarchy', 'report')
    _require(type(report['schema']) is int and report['schema'] == 1, 'report', 'invalid schema')
    snapshots = _round_trip(report['round_trip'], roots, releases)
    snapshots['relocated'] = releases['1.5']
    rollback = _rollback(report['rollback'], releases)
    _validate_probes(report['probes'], roots, snapshots)
    _validate_hierarchy(report['hierarchy'], roots['kit'], releases['1.5'])
    binding = _digest(report['binding'], 'report binding')
    observations = {field: value for field, value in report.items() if field != 'binding'}
    _require(binding == _binding([roots, _LOCK, releases, observations]), 'report', 'stale round-trip/evidence binding')
    return report, snapshots, rollback


def _probe_failure(probe, root):
    step, tool, corner = (probe[name] for name in ('step', 'tool', 'corner'))
    request = probe['request']
    label = f'{step} {tool} {corner} loader'
    refusal = probe['refusal']
    events = [(event['op'], event['path'][len(root) + 1:]) for event in probe['events']]
    if request and _UNKNOWN in request:
        if refusal is None:
            return f'{label}: accepted unknown master {_UNKNOWN}'
        if _UNKNOWN not in re.findall(r'[A-Za-z0-9_]+', refusal):
            return f'{label}: refusal does not name unknown master {_UNKNOWN}'
        if events or probe['instances']:
            return f'{label}: unknown master {_UNKNOWN} left loads or instances'
        return None
    if refusal is not None:
        return f'{label}: refused requested catalog masters'

    members = ('4x2',) if request is None else tuple(master.removeprefix('ZPDK45_SRAM_').lower() for master in request)
    standard = [(f'read_{side}', _liberty('zpdk45_std', corner, side)) for side in _SIDES]
    macros = [(f'read_{side}', _liberty(_library(member), corner, side))
              for member in members for side in _SIDES]
    lefs = [('read_lef', _TECH_LEF), ('read_lef', _STD_LEF)] if tool == 'openroad' else []
    macro_lefs = [('read_lef', f'{_root(member)}/{_views(member)["lef"]}')
                  for member in members] if lefs else []
    hashes = [('hash', path) for _, path in standard + macros]
    counts = Counter(events)
    for event in standard:
        if counts[event] != 1:
            return f'{label}: standard Liberty must load exactly once ({event[1]})'
    for event in lefs:
        if counts[event] != 1:
            return f'{label}: {"technology" if event[1] == _TECH_LEF else "standard"} LEF must load exactly once'
    if Counter(events[:len(hashes)]) != Counter(hashes):
        return f'{label}: verify every min/max hash before loading'
    loads = events[len(hashes):]
    if Counter(loads) != Counter(standard + lefs + macros + macro_lefs):
        return f'{label}: unexpected macro Liberty or LEF loads'
    if step == 'legacy':
        # The original loader reads Liberty, followed by technology, standard and macro LEFs.
        if loads != standard + macros + lefs + macro_lefs:
            return f'{label}: original 4x2 load order changed'
    else:
        shared, member_loads = set(standard + lefs), set(macros + macro_lefs)
        if max(loads.index(event) for event in shared) >= min(loads.index(event) for event in member_loads):
            return f'{label}: shared libraries and technology LEF must load before macro views'
        if list(event for event in loads if event[0] == 'read_lef')[:len(lefs)] != lefs:
            return f'{label}: technology LEF must load before the standard LEF'

    instances = {entry['name']: entry for entry in probe['instances']}
    if instances.keys() != {f'u_{member}' for member in members}:
        return f'{label}: explicit instance inventory differs from catalog request'
    for member in members:
        name = f'u_{member}'
        instance = instances[name]
        if instance['cell'] != _master(member):
            return f'{label} {member} {name}: linked cell differs from catalog master'
        terminals = _pins((port, width) for port, width, _, _ in _ports(member))
        if instance['pins'] != {pin: f'{name}_{pin}' for pin in terminals if pin not in _RAILS}:
            return f'{label} {member} {name}: bus pin mapping differs from contract'
        if instance['rails'] != _RAILS:
            return f'{label} {member} {name}: rail mapping differs from contract'
        for side, field in zip(_SIDES, ('early_library', 'late_library'), strict=True):
            library = _liberty(_library(member), corner, side).rsplit('/', 1)[-1].removesuffix('.lib')
            if instance[field] != library:
                return f'{label} {member} {name}: wrong {field} for {corner}/{side}'
    return None


def _semantic_failure(report, roots, snapshots, rollback):
    expected = snapshots['relocated']
    if snapshots['initial'] != expected or snapshots['restored'] != expected:
        return 'round-trip 1.5: installed bytes differ from the requested family'
    for probe in report['probes']:
        root = roots['kit' if probe['step'] == 'relocated' else 'roundtrip_kit']
        if failure := _probe_failure(probe, root):
            return failure
    for kind, capture in report['hierarchy'].items():
        actual = {edge['name']: (edge['cell'], edge['path']) for edge in capture['instances']}
        expected_edges = {f'u_{member}': (_master(member), f'{roots["kit"]}/{_root(member)}/{_views(member)[kind]}')
                          for member in _MEMBERS}
        if actual != expected_edges:
            return f'{kind.upper()} hierarchy: mixed instance bindings differ from catalog'
    staging = report['rollback']
    if not staging['injected_failure']:
        return 'rollback: injected staging failure was not observed'
    if rollback['after'] != rollback['before'] or not staging['after']['verified']:
        return 'rollback: staging failure changed or invalidated the previous install'
    if rollback['retry'] != expected or not staging['retry']['verified']:
        return 'rollback: retry did not restore the requested 1.5 install'
    return None


def verify(bundle) -> InstallVerdict:
    """Return 0 for a clean install, 1 for a failed check or 2 for refused evidence."""
    try:
        _fields(bundle, 'checkout previous_checkout kit roundtrip_kit tool_lock_sha256 legacy family '
                'report capture_report_sha256', 'bundle')
        roots = _location(bundle)
        _require(_digest(bundle['tool_lock_sha256'], 'tool lock') == _LOCK, 'tool lock', 'wrong pinned tool lock')
        releases = {'1.4': _release(bundle['legacy'], '1.4'), '1.5': _release(bundle['family'], '1.5')}
        report, snapshots, rollback = _tool_observations(bundle, roots, releases)
        # Every evidence guard above runs before any semantic verdict.
        if failure := _semantic_failure(report, roots, snapshots, rollback):
            return InstallVerdict(1, failure)
        return InstallVerdict(0, 'clean SRAM family install, rollback, and release round-trip')
    except _Invalid as exc:
        return InstallVerdict(2, str(exc))
    except Exception:
        return InstallVerdict(2, 'malformed install evidence')
