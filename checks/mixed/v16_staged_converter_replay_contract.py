# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify Phase A converter evidence without executing any circuit tools.

The caller supplies independently captured SHA-256 anchors for the manifest
and installed kit. The manifest pins every artifact in the bundle, and the
RTL must match the shipped source. Readbacks carry the run, case and input
digests as applicable. The mapped connectivity check inspects the recorded
CMP connections through the kit flip-flops to the trip logic. Execution and
synthesis provenance require live tools.

The normalized analog deck records the flat external bench, with fixed
measured_<signal> probe names and literal SPICE values for the bias, pad
loads and transient timing. The ramp sources use the loaded enable and the
elapsed-time capacitor. This deck format covers synthetic captures.

Each analog trace has a shared elapsed-time axis in ps. Signal points are
[index, volts] pairs. Collinear samples on the axis may be elided losslessly.
Trace domains refer to measured rail channels. Vectors contain four phases
per clock, with each row ordered (rst_n, start, cmp). Flat bench VCDs contain
one 625 ps tick per phase, concatenating branches in binary assignment order.
The VCD comment binds the source and vector bytes. The corner readback keeps
the published descriptive observations for each corner independently.
"""

import argparse
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import chain, groupby, product
import json
import os
from pathlib import Path
import re
import stat
import sys
import tomllib
from typing import NamedTuple


MAX_BYTES = 1 << 20
MAX_DEPTH = 24
PERIOD = 2500
STEP = 10
CLOCKS = 24
START_EDGE = 6
TIMEOUT = 15
BASE = Fraction('0.53')
SLOPE = Fraction('0.0125') / 1000  # V/ps
SETUP, HOLD = 40, 10
HALF = Fraction('0.5')
LOW, HIGH = Fraction('0.2'), Fraction('0.8')
VOLT_TOLERANCE = Fraction('0.000001')
EQUALITY_TOLERANCE = 100  # ps, including loaded enable edge shape
QUIET, BUSY = (0, 0, 0), (1, 0, 0)
PINS = ('rst_n', 'start', 'cmp')
PADS = ('enable', 'done', 'data0', 'data1', 'data2', 'data3')
DOMAINS = {
    **dict.fromkeys((*PINS, 'clk', 'vdd', 'vss'), 'core'),
    **dict.fromkeys(PADS, 'pad'),
    **dict.fromkeys(('vin', 'ramp'), 'analog'),
}
PROBES = {name: f'measured_{name}' for name in DOMAINS}
BENCH = dict(period_ps=PERIOD, max_step_ps=STEP, ramp_base_v=Decimal('0.53'),
             slope_mv_ns=Decimal('12.5'), bias_ua=10, loads_pf=dict.fromkeys(PADS, 2),
             feedback='loaded_enable_pad')
VERSIONS = dict(analog='44.2', digital='0.63+post', digital_commit='d3e297fcd479247322f83d14f42b3556db7acdfb')
BASELINES = tuple(map(Fraction, ('0.55', '0.625', '0.70', '0.775', '0.85', '0.8577', '0.875', '0.91', '0.93', '0.95')))
CASES = {f'tt-{index:02}': vin for index, vin in enumerate(BASELINES)} | {
    'near-edge': Fraction('0.8577'), 'aperture': Fraction('0.625'),
    'normal': Fraction('0.625'), 'timeout': Fraction('0.95'),
}
SOURCES = {'rtl': 'ramp_ctrl.v', 'mapped': 'mapped.v', 'analog': 'converter.cir'}
ARTIFACTS = {*SOURCES.values(), 'corners.json'}
for _case in CASES:
    ARTIFACTS.update(f'{_case}.{suffix}' for suffix in ('trace.json', 'vectors.json', 'rtl.vcd', 'mapped.vcd'))

DIGEST = re.compile(r'[0-9a-f]{64}')
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_.$\[\]-]{0,79}')
NUMBER = re.compile(r'[+-]?[0-9]{1,8}(?:\.[0-9]{1,16})?(?:[eE][+-]?[0-9]{1,2})?')
VERILOG_NAME = re.compile(r'\\[!-~]+|[A-Za-z_$][A-Za-z0-9_$]*')
VERILOG_NET = re.compile(r'\\[!-~]+|[A-Za-z_][A-Za-z0-9_$]*')
VERILOG_TOKEN = re.compile(
    r'//|/\*|"|' + VERILOG_NAME.pattern
    + r"|[0-9][0-9_]*(?:\.[0-9][0-9_]*(?:[eE][+-]?[0-9][0-9_]*)?|[eE][+-]?[0-9][0-9_]*"
      r"|'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+)?|'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01]"
      r'|===|!==|==|!=|<=|>=|\|\||&&|\S')
VERILOG_INTEGER = re.compile(r"([0-9]+)|([0-9]*)'([bodh])([0-9a-f]+)", re.IGNORECASE)
VERILOG_STRING = re.compile(r'(?:[^"\\\r\n]|\\[^\r\n])*"')
VERILOG_KEYWORDS = frozenset('''
    always and assign automatic begin buf bufif0 bufif1 case casex casez cell cmos config deassign default
    defparam design disable edge else end endcase endconfig endfunction endgenerate endmodule endprimitive
    endspecify endtable endtask event for force forever fork function generate genvar highz0 highz1 if ifnone
    incdir include initial inout input instance integer join large liblist library localparam macromodule
    medium module nand negedge nmos nor noshowcancelled not notif0 notif1 or output parameter pmos posedge
    primitive pull0 pull1 pulldown pullup pulsestyle_ondetect pulsestyle_onevent rcmos real realtime reg
    release repeat rnmos rpmos rtran rtranif0 rtranif1 scalared showcancelled signed small specify specparam
    strong0 strong1 supply0 supply1 table task time tran tranif0 tranif1 tri tri0 tri1 triand trior trireg
    unsigned use uwire vectored wait wand weak0 weak1 while wire wor xnor xor
'''.split())
VERILOG_GROUPS = {'(': ')', '[': ']', '{': '}'}
VERILOG_CLOSERS = frozenset(VERILOG_GROUPS.values())
LOCAL_DECLARATIONS = frozenset('event integer localparam logic parameter real realtime reg time wire'.split())
PORT_DECLARATIONS = {'input', 'output', 'inout'}
NET_DECLARATIONS = PORT_DECLARATIONS | {'wire', 'reg'}
PROCEDURAL_STATEMENT_ERROR = 'unsupported mapped procedural statement'
PROCEDURAL_LHS_FORBIDDEN = VERILOG_KEYWORDS | LOCAL_DECLARATIONS | {'#', '@'}
SPICE_VALUE = re.compile(r'([+-]?(?:[0-9]{1,8}(?:\.[0-9]{1,16})?|\.[0-9]{1,16})'
                         r'(?:e[+-]?[0-9]{1,2})?)(meg|[tgkmunpf])?')
SPICE_SCALE = dict(t=12, g=9, meg=6, k=3, m=-3, u=-6, n=-9, p=-12, f=-15)
ROOT = Path(__file__).resolve().parents[2]
CORNERS = ROOT / 'examples/mixed/converter/corners.toml'
RTL = ROOT / 'examples/digital/ramp_ctrl/ramp_ctrl.v'
SAMPLER_CELLS = {'DFF_X1', 'DFF_X2', 'DFF_X4'}

# Resolve shipped cells from their topology in isolated CLI and library calls.
sys.path.insert(0, str(ROOT))
try:
    from generators.digital.stdcells.generate import ALL_NAMES, topology
finally:
    sys.path.pop(0)

KIT_PINS = {cell: frozenset(topology(cell)[0]) for cell in ALL_NAMES}


class Invalid(ValueError):
    """Malformed or untrusted input."""


def require(condition, message):
    if not condition:
        raise Invalid(message)


def fields(value, names, label):
    require(type(value) is dict and value.keys() == set(names), f'{label}: missing or unexpected fields')
    return value


def digest(value, label):
    require(type(value) is str and DIGEST.fullmatch(value), f'{label}: invalid SHA-256')
    return value


def identifier(value, label):
    require(type(value) is str and IDENTIFIER.fullmatch(value), f'{label}: invalid identifier')
    return value


def unique_names(names, label):
    seen = set()
    for value in names:
        key = identifier(value, label).lower()
        require(key not in seen, f'{label}: case-colliding names')
        seen.add(key)


def number(value, lower, upper, label):
    if type(value) is int:
        result = value
    else:
        require(type(value) in (str, Decimal) and NUMBER.fullmatch(str(value)), f'{label}: invalid decimal')
        exact = Decimal(value)
        require(-16 <= exact.as_tuple().exponent <= 8, f'{label}: decimal precision out of bounds')
        result = Fraction(exact)
    require(lower <= result <= upper, f'{label}: decimal out of bounds')
    return result


def array(value, minimum, maximum, label):
    require(type(value) is list and minimum <= len(value) <= maximum, f'{label}: invalid array length')
    return value


def integer(text):
    require(len(text) <= 10, 'JSON integer out of bounds')
    return int(text)


def decimal(text):
    require(NUMBER.fullmatch(text), 'invalid JSON decimal')
    value = Decimal(text)
    require(-16 <= value.as_tuple().exponent <= 8, 'JSON decimal precision out of bounds')
    return value


def reject_constant(_):
    raise Invalid('non-finite JSON number')


def object_pairs(pairs):
    result, seen = {}, set()
    for key, value in pairs:
        folded = key.casefold()
        require(folded not in seen, 'duplicate or case-colliding JSON key')
        seen.add(folded)
        result[key] = value
    return result


def json_data(raw):
    require(len(raw) <= MAX_BYTES, 'JSON exceeds 1 MiB')
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            require(depth <= MAX_DEPTH, 'JSON nesting exceeds 24')
        elif byte in (93, 125):
            depth -= 1
    return json.loads(raw.decode('utf-8'), object_pairs_hook=object_pairs, parse_int=integer,
                      parse_float=decimal, parse_constant=reject_constant)


@contextmanager
def bundle_directory(path):
    fd = os.open(Path(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def read_artifact(directory, name, expected):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode), f'{name}: expected a regular file')
        raw = stream.read(MAX_BYTES + 1)
    require(0 < len(raw) <= MAX_BYTES, f'{name}: empty or exceeds 1 MiB')
    require(sha256(raw).hexdigest() == expected, f'{name}: SHA-256 anchor mismatch')
    return raw


def manifest(directory, anchor_sha256, kit_sha256):
    anchor = digest(anchor_sha256, 'caller manifest anchor')
    kit_anchor = digest(kit_sha256, 'caller kit anchor')
    data = json_data(read_artifact(directory, 'manifest.json', anchor))
    fields(data, ('schema', 'run', 'kit', 'versions', 'bench', 'artifacts'), 'manifest')
    require(type(data['schema']) is int and data['schema'] == 1, 'unsupported manifest schema')
    identifier(data['run'], 'run')
    kit = fields(data['kit'], ('version', 'sha256'), 'kit')
    require(kit['version'] == '1.6', 'kit version mismatch')
    require(digest(kit['sha256'], 'kit') == kit_anchor, 'kit SHA-256 anchor mismatch')
    require(data['versions'] == VERSIONS, 'tool version mismatch')
    bench = fields(data['bench'], BENCH, 'bench')
    for name in ('period_ps', 'max_step_ps', 'ramp_base_v', 'slope_mv_ns', 'bias_ua'):
        bench[name] = number(bench[name], 0, PERIOD, name)
    loads = fields(bench['loads_pf'], PADS, 'pad loads')
    bench['loads_pf'] = {name: number(load, 0, 100, 'pad load') for name, load in loads.items()}
    identifier(bench['feedback'], 'feedback')
    for role, pin in fields(data['artifacts'], ARTIFACTS, 'artifact pins').items():
        digest(pin, role)
    return data


def verilog_tokens(raw):
    source = raw.decode('ascii')
    cursor = 0
    while match := VERILOG_TOKEN.search(source, cursor):
        token = match[0]
        cursor = match.end()
        if token == '//':
            end = source.find('\n', cursor)
            cursor = len(source) if end == -1 else end + 1
        elif token == '/*':
            end = source.find('*/', cursor)
            require(end != -1, 'unterminated Verilog comment')
            cursor = end + 2
        elif token == '"':
            quoted = VERILOG_STRING.match(source, cursor)
            require(quoted is not None, 'unterminated Verilog string')
            cursor = quoted.end()
            yield token
        else:
            yield token


def check_verilog(raw):
    """Return the controller tokens and any bundled definitions of kit cells."""
    modules = {}
    tokens = list(verilog_tokens(raw))
    require('`' not in tokens, 'expected mapped Verilog without preprocessing')
    require(not {'primitive', 'endprimitive'}.intersection(tokens), 'unsupported mapped Verilog primitive')
    start = None
    for index, token in enumerate(tokens):
        if token in ('module', 'macromodule'):
            require(start is None and index + 1 < len(tokens), 'malformed Verilog module')
            start = index + 1
            require(VERILOG_NAME.fullmatch(tokens[start]), 'invalid Verilog module name')
            identifiers = {}
        elif token == 'endmodule':
            require(start is not None, 'unexpected Verilog endmodule')
            name = tokens[start].removeprefix('\\')
            require(name.lower() not in modules, 'duplicate or case-colliding Verilog module')
            modules[name.lower()] = (name, start + 1, index)
            start = None
        elif start is not None and index > start and VERILOG_NAME.fullmatch(token):
            name = token.removeprefix('\\')
            formal = tokens[index - 1] == '.' and tokens[index + 1:index + 2] == ['(']
            first = identifiers.setdefault((formal, name.lower()), name)
            require(first == name, 'case-colliding Verilog names')
    require(start is None and modules.get('ramp_ctrl', ('',))[0] == 'ramp_ctrl', 'missing complete ramp_ctrl module')
    _, first, last = modules['ramp_ctrl']
    redefined = sorted(name for name in KIT_PINS if name.lower() in modules)
    return tokens[first:last], redefined


def token_groups(tokens, separator):
    first = 0
    for end, token in enumerate(tokens):
        if token == separator:
            yield tokens[first:end]
            first = end + 1
    yield tokens[first:]


def verilog_net(token):
    return VERILOG_NET.fullmatch(token) and token not in VERILOG_KEYWORDS


def instance_ports(statement):
    require(len(statement) >= 4 and verilog_net(statement[1])
            and statement[2] == '(' and statement[-1] == ')', 'malformed mapped cell instance')
    ports = {}
    for connection in token_groups(statement[3:-1], ','):
        require(len(connection) >= 5 and connection[0] == '.' and connection[2] == '(' and connection[-1] == ')',
                'malformed mapped cell pin')
        port = connection[1]
        net, *select = connection[3:-1]
        require(verilog_net(net) and (not select or
                len(select) == 3 and select[0] == '[' and select[1].isdigit() and select[2] == ']'),
                'invalid mapped port net')
        require(verilog_net(port) and port.removeprefix('\\') not in ports,
                'invalid or duplicate mapped cell pin')
        ports[port.removeprefix('\\')] = (net.removeprefix('\\'), *select)
    return ports


def mapped_cmp_ports(header):
    """Count CMP in the port list, including ANSI input declarations."""
    scalar_input = True  # A bare non-ANSI port list has separate declarations.
    count = 0
    for group in token_groups(header, ','):
        if len(group) > 1:
            scalar_input = group[:-1] in (['input'], ['input', 'wire'])
        if scalar_input and group[-1:] == ['cmp']:
            count += 1
    return count


def verilog_integer(tokens):
    """Return a bounded unsigned literal's value, or None for other expressions."""
    tokens = strip_parens(tokens)
    if len(tokens) != 1 or tokens[0] is None or len(tokens[0]) > 128:
        return None
    token = tokens[0]
    if token in ("'0", "'1"):
        return int(token[1])
    # An identifier such as _0 must stay an identifier after tokenization.
    if token[0] not in "0123456789'":
        return None
    match = VERILOG_INTEGER.fullmatch(token.replace('_', ''))
    if not match:
        return None
    decimal, width, base, digits = match.groups()
    if decimal is not None:
        return int(decimal)
    radix = {'b': 2, 'o': 8, 'd': 10, 'h': 16}[base.lower()]
    try:
        value = int(digits, radix)
    except ValueError:
        return None
    if width:
        size = int(width)
        if not size:
            return None
        if size < value.bit_length():
            value &= (1 << size) - 1
    return value


def generate_integer(tokens):
    value = verilog_integer(tokens)
    require(value is not None, 'unsupported nonconstant or invalid mapped generate expression')
    return value


def locally_declared(name, scopes):
    return any(name in scope for scope in scopes)


def scoped_token(token, scopes):
    """Compare simple escaped names by spelling and keep local bindings distinct."""
    name = token.removeprefix('\\')
    if verilog_net(token) and locally_declared(name, scopes):
        return None
    return name if token.startswith('\\') and verilog_net(name) else token


def mapped_statements(tokens, inactive):
    """Yield statements with generate activity, procedural paths and block-local names."""
    cursor = 0

    def take_until(ends):
        nonlocal cursor
        start = cursor
        groups = []
        while cursor < len(tokens):
            token = tokens[cursor]
            if not groups and token in ends:
                return tokens[start:cursor]
            if token in VERILOG_GROUPS:
                groups.append(VERILOG_GROUPS[token])
            elif token in VERILOG_CLOSERS:
                require(groups and groups.pop() == token, 'unbalanced mapped Verilog delimiters')
            cursor += 1
        raise Invalid('unterminated mapped controller statement')

    def peek():
        return tokens[cursor] if cursor < len(tokens) else ''

    def take(token):
        nonlocal cursor
        require(peek() == token, f'expected {token} in mapped Verilog')
        cursor += 1

    def control(loop=False):
        take('(')
        condition = take_until({')'})
        take(')')
        require('@' not in condition, PROCEDURAL_STATEMENT_ERROR)
        require(condition and condition.count(';') == (2 if loop else 0) and '.' not in condition,
                'invalid or hierarchical mapped control expression')
        return condition

    def arm(process, generated, path, depth, selected):
        first = cursor
        state = selected if generated is not False else False
        yield from statement(process, state, path, depth)
        if generated is not False and not selected:
            inactive.append((first, cursor))

    def statement(process=0, generated=None, path=(), depth=0, scopes=()):
        nonlocal cursor
        require(depth <= 64, 'mapped Verilog statement nesting exceeds 64')
        position = cursor
        kind = peek()
        nested = depth + 1
        if kind in ('always', 'initial'):
            require(not process, 'nested mapped Verilog process')
            take(kind)
            yield from statement(cursor, generated, ((position, (kind,)),), nested, (set(),))
        elif kind in ('if', 'case') or (not process and kind in ('for', 'casex', 'casez')):
            if not process and generated is None:
                yield process, generated, path, scopes, None
            take(kind)
            condition = control(loop=kind == 'for')
            branch = (kind, *(scoped_token(token, scopes) for token in strip_parens(condition)))
            branch_path = (*path, (position, branch))
            if kind in ('case', 'casex', 'casez'):
                if not process:
                    require(kind == 'case', 'unsupported mapped generate case')
                    selector = generate_integer(condition)
                    matched = False
                while peek() != 'endcase':
                    label_position = cursor
                    case_path = (*branch_path, (label_position, ('case arm',)))
                    if process and peek() == 'default':
                        take('default')
                        if peek() == ':':
                            take(':')
                        yield from statement(process, generated, case_path, nested, scopes)
                        continue
                    labels = take_until({':', 'endcase', ';'})
                    require('@' not in labels, PROCEDURAL_STATEMENT_ERROR)
                    require(labels and '.' not in labels, 'invalid or hierarchical mapped case label')
                    take(':')
                    if process:
                        yield from statement(process, generated, case_path, nested, scopes)
                    else:
                        default = labels == ['default']
                        values = [] if default else [generate_integer(label) for label in token_groups(labels, ',')]
                        selected = not matched and (default or selector in values)
                        yield from arm(process, generated, path, nested, selected)
                        matched |= selected
                        require(not default or peek() == 'endcase', 'mapped generate default must be last')
                take('endcase')
            elif kind == 'for':
                initialize, test, update = token_groups(condition, ';')
                require(len(initialize) >= 3 and verilog_net(initialize[0]) and initialize[1] == '=',
                        'unsupported mapped generate loop initialization')
                variable = initialize[0]
                require(test[:2] == [variable, '<'] and update == [variable, '=', variable, '+', '1'],
                        'unsupported mapped generate loop condition or update')
                selected = generate_integer(initialize[2:]) < generate_integer(test[2:])
                yield from arm(process, generated, path, nested, selected)
            else:
                if process:
                    yield from statement(process, generated, branch_path, nested, scopes)
                else:
                    selected = bool(generate_integer(condition))
                    yield from arm(process, generated, path, nested, selected)
                if peek() == 'else':
                    take('else')
                    if process:
                        other_path = (*path, (position, ('else', *branch[1:])))
                        yield from statement(process, generated, other_path, nested, scopes)
                    else:
                        yield from arm(process, generated, path, nested, not selected)
        elif kind == 'begin':
            require(process or generated is not None, 'unexpected module-level begin in mapped Verilog')
            take('begin')
            scopes = (*scopes, set())
            if peek() == ':':
                take(':')
                require(verilog_net(peek()), 'invalid mapped block name')
                cursor += 1
            while peek() != 'end':
                yield from statement(process, generated, path, nested, scopes)
            take('end')
        elif process and kind == '@':
            require(path[0][1] == ('initial',) or cursor == process, PROCEDURAL_STATEMENT_ERROR)
            take(kind)
            if peek() == '(':
                event = control()
            else:
                token = peek()
                require(token == '*' or verilog_net(token) or token.isdigit(), 'invalid mapped timing control')
                cursor += 1
                event = [token]
            event = tuple(scoped_token(token, scopes) for token in event)
            yield from statement(process, generated, (*path, (position, (kind, *event))), nested, scopes)
        else:
            require(not process or kind in LOCAL_DECLARATIONS or kind == '{' or verilog_net(kind),
                    PROCEDURAL_STATEMENT_ERROR)
            body = take_until({';', 'else', 'end', 'endcase'})
            take(';')
            require(not process or '@' not in body, PROCEDURAL_STATEMENT_ERROR)
            if process and kind in LOCAL_DECLARATIONS:
                scopes[-1].update(local_declarations(body))
            yield process, generated, path, scopes, body

    header = take_until({';'})
    take(';')
    yield 0, None, (), (), header
    while cursor < len(tokens):
        yield from statement()


def top_level(tokens):
    depth = 0
    for index, token in enumerate(tokens):
        if token in VERILOG_CLOSERS:
            depth -= 1
        if not depth:
            yield index, token
        if token in VERILOG_GROUPS:
            depth += 1


def mapped_declaration_widths(tokens, widths):
    """Collect proven packed widths from ANSI ports and module declarations."""
    first, width = 0, None
    ends = (index for index, token in top_level(tokens) if token == ',')
    for end in chain(ends, (len(tokens),)):
        part = tokens[first:end]
        first = end + 1
        initializer = next((index for index, token in top_level(part) if token == '='), len(part))
        lhs = part[:initializer]
        names = [(index, token) for index, token in top_level(lhs) if verilog_net(token)]
        if not names:
            continue
        index, name = names[-1]
        if index:
            # Subsequent names in a comma-separated declaration inherit the range.
            prefix = lhs[:index]
            packed = [token for token in prefix if token not in NET_DECLARATIONS | {'signed', 'unsigned'}]
            width = None
            if prefix[0] in NET_DECLARATIONS:
                if not packed:
                    width = 1
                elif len(packed) == 5 and packed[::2] == ['[', ':', ']']:
                    left, right = (verilog_integer([token]) for token in packed[1::2])
                    if left is not None and right is not None:
                        width = abs(left - right) + 1
        name = name.removeprefix('\\')
        declared = width if index == len(lhs) - 1 else None
        if widths.setdefault(name, declared) != declared:
            widths[name] = None


def mapped_assignments(statement, process):
    """Read assignments and wire declarators, splitting at statement-level operators."""
    if process:
        operator = next((index for index, token in top_level(statement) if token in ('=', '<=')), None)
        require(operator is not None and 0 < operator < len(statement) - 1, PROCEDURAL_STATEMENT_ERROR)
        rhs = statement[operator + 1:]
        require(not {'#', '@'}.intersection(rhs) and all(token not in ('=', ',') for _, token in top_level(rhs)),
                PROCEDURAL_STATEMENT_ERROR)
        yield statement[:operator], statement[operator], rhs
        return
    if statement[0] not in ('wire', 'reg', 'assign'):
        return
    start = 0
    operator = None
    for index, token in chain(top_level(statement), ((len(statement), ','),)):
        if token == ',':
            if operator is None:
                if statement[0] == 'wire':
                    yield statement[start:index], None, []
            else:
                yield statement[start:operator], statement[operator], statement[operator + 1:index]
            start, operator = index + 1, None
        elif operator is None and token == '=':
            operator = index


def assignment_targets(lhs):
    """Find the driven nets, excluding names in bit and part selects."""
    depth = 0
    names = []
    for token in lhs:
        if token == '[':
            depth += 1
        elif token == ']':
            depth -= 1
        elif not depth and verilog_net(token):
            names.append(token.removeprefix('\\'))
    return set(names if lhs[-1:] == ['}'] else names[-1:])


def procedural_targets(lhs):
    """Read a net, optionally selected, or a concatenation of such targets."""
    require(not PROCEDURAL_LHS_FORBIDDEN.intersection(lhs), PROCEDURAL_STATEMENT_ERROR)
    tokens = iter(lhs)
    targets = set()

    def target(token, depth):
        if token == '{':
            require(depth < 64, PROCEDURAL_STATEMENT_ERROR)
            following = target(next(tokens, ''), depth + 1)
            while following == ',':
                following = target(next(tokens, ''), depth + 1)
            require(following == '}', PROCEDURAL_STATEMENT_ERROR)
            return next(tokens, '')
        require(verilog_net(token), PROCEDURAL_STATEMENT_ERROR)
        targets.add(token.removeprefix('\\'))
        following = next(tokens, '')
        while following == '[':
            select = next(tokens, '')
            require(select and select != ']', PROCEDURAL_STATEMENT_ERROR)
            brackets = 1
            while brackets:
                require(select, PROCEDURAL_STATEMENT_ERROR)
                brackets += (select == '[') - (select == ']')
                select = next(tokens, '')
            following = select
        return following

    require(not target(next(tokens, ''), 0), PROCEDURAL_STATEMENT_ERROR)
    return targets


def local_declarations(statement):
    """Find each declared name before its initializer, if any."""
    start, initializer = 1, None

    def names(end):
        targets = assignment_targets(statement[start:end if initializer is None else initializer])
        require(targets and (initializer is None or initializer + 1 < end), PROCEDURAL_STATEMENT_ERROR)
        return targets

    for index, token in top_level(statement):
        if token == ',':
            yield from names(index)
            start, initializer = index + 1, None
        elif token in ('=', '<=') and initializer is None:
            require(token == '=', PROCEDURAL_STATEMENT_ERROR)
            initializer = index
    yield from names(len(statement))


def strip_parens(tokens):
    first, last = 0, len(tokens)
    while first < last and tokens[first] == '(' and tokens[last - 1] == ')':
        first += 1
        last -= 1
    if not first:
        return tokens
    depth = minimum = 0
    for token in tokens[first:last]:
        if token in ('(', ')'):
            depth += 1 if token == '(' else -1
            minimum = min(minimum, depth)
    # Restore pairs that belong to separate subexpressions such as (a) || (b).
    return tokens[first + minimum:last - minimum]


def trip_expression(rhs):
    rhs = strip_parens(rhs)
    for index, token in top_level(rhs):
        if token in ('||', '|'):
            sides = strip_parens(rhs[:index]), strip_parens(rhs[index + 1:])
            return all(len(side) == 1 for side in sides) and {side[0].removeprefix('\\') for side in sides} == {
                'cmp_at_start', 'cmp_sync'}
    return False


RAMP_BITS = ('running', 'ramp_en', 'tripped', 'start')
RAMP_GUARD_SIGNALS = (*RAMP_BITS, 'count')
RAMP_OUTPUT_VALUES = {'ramp_en': 0, 'done': 1, 'data': TIMEOUT}
MAX_RAMP_SCALARS = 4
MAX_RAMP_STATES = 8_192
LOGIC_VALUES = (False, True, None)  # X and Z have the same effect on these guards.
UNBOUND = object()  # An auxiliary scalar whose value has not been observed on this path.


class RampWrite(NamedTuple):
    path: tuple
    outputs: frozenset = frozenset()
    confirmed: frozenset = frozenset()
    blocking: tuple = ()


class RampState(NamedTuple):
    values: tuple
    incoming_trip: bool
    incoming_timeout: bool
    took_trip: bool = False
    queued: frozenset = frozenset()


def ramp_guard(tokens, signals):
    """Compile the supported guard expressions over the ramp state."""
    tokens = strip_parens(tokens)
    if len(tokens) > 128:
        return None
    literal = verilog_integer(tokens)
    if literal is not None:
        return lambda _: bool(literal)
    if len(tokens) == 1 and tokens[0] != 'count' and tokens[0] in signals:
        index = signals[tokens[0]]
        return lambda values: values[index]
    if tokens[:2] == ('count', '==') and verilog_integer(tokens[2:]) == 14:
        return lambda values: values[len(RAMP_BITS)]
    # Recognize only complete expressions. An unsupported operand can change
    # the meaning of the whole guard (for example, by introducing a ternary).
    operators = [(index, token) for index, token in top_level(tokens) if token in ('||', '&&')]
    if operators:
        index, operator = min(operators, key=lambda item: item[1] == '&&')
        left = ramp_guard(tokens[:index], signals)
        right = ramp_guard(tokens[index + 1:], signals)
        if left is not None and right is not None:
            decisive = operator == '||'

            def evaluate(values):
                operands = left(values), right(values)
                if decisive in operands:
                    return decisive
                return None if None in operands else not decisive

            return evaluate
    elif tokens[:1] == ('!',):
        suffix = tokens[1:]
        # Unary negation binds before equality, so a comparison needs parentheses.
        unary_operand = len(suffix) == 1 or suffix[:1] == ('!',) or strip_parens(suffix) != suffix
        operand = ramp_guard(suffix, signals) if unary_operand else None
        if operand is not None:
            def negate(values):
                value = operand(values)
                return None if value is None else not value

            return negate
    return None


def ramp_guards(writes, widths):
    conditions = {}
    for write in writes:
        for position, arm in write.path:
            if arm[0] in ('if', 'else') and position not in conditions:
                conditions[position] = arm[1:]

    # Retain the first few scalar bindings in source order. Guards that need
    # other scalars use the same conservative fallback as unsupported syntax.
    scalar_reads = {}
    for position, condition in sorted(conditions.items()):
        if len(condition) <= 128:
            for name in condition:
                if name in scalar_reads or (len(scalar_reads) < MAX_RAMP_SCALARS
                                            and name not in RAMP_GUARD_SIGNALS and widths.get(name) == 1):
                    scalar_reads[name] = position

    signals = {name: index for index, name in enumerate((*RAMP_GUARD_SIGNALS, *scalar_reads))}
    guards = {}
    for position, condition in conditions.items():
        predicate = ramp_guard(condition, signals)
        if predicate is not None:
            bindings = tuple((signals[name], position == scalar_reads[name])
                             for name in dict.fromkeys(condition) if name in scalar_reads)
            guards[position] = predicate, bindings
    return signals, guards


def ramp_blocking_update(lhs, rhs, targets, widths, signals):
    """Track bit values and whether the four-bit counter equals 14."""
    literal = verilog_integer(rhs) if len(lhs) == 1 else None
    for name in targets & signals.keys():
        width = 4 if name == 'count' else 1
        if literal is None or widths.get(name) != width:
            values = LOGIC_VALUES if name in RAMP_GUARD_SIGNALS else (UNBOUND,)
        else:
            mask = (1 << width) - 1
            value = mask if strip_parens(rhs) == ["'1"] else literal & mask
            values = (value == (14 if name == 'count' else 1),)
        yield signals[name], values


def with_ramp_value(state, index, value):
    return state._replace(values=state.values[:index] + (value,) + state.values[index + 1:])


def bounded_ramp_states(states):
    require(len(states) <= MAX_RAMP_STATES, 'mapped ramp state limit exceeded')
    return states


def split_ramp_guard(states, predicate, bindings):
    for index, _ in bindings:
        expanded = set()
        for state in states:
            if state.values[index] is UNBOUND:
                expanded.update(with_ramp_value(state, index, value) for value in LOGIC_VALUES)
            else:
                expanded.add(state)
        states = bounded_ramp_states(expanded)
    taken = {state for state in states if predicate(state.values) is True}
    skipped = states - taken
    # Keep each binding through the whole expression, including under negation.
    for index, last_read in bindings:
        if last_read:
            taken = {with_ramp_value(state, index, UNBOUND) for state in taken}
            skipped = {with_ramp_value(state, index, UNBOUND) for state in skipped}
    return taken, skipped


def execute_ramp_writes(writes, states, trip_positions, widths, signals, guards, depth=0):
    """Walk the ordered writes, evaluating each if once on each incoming state."""
    if not states:
        return states

    def branch_position(write):
        return write.path[depth][0] if depth < len(write.path) else None

    for position, group in groupby(writes, branch_position):
        if position is None:
            for write in group:
                if write.outputs:
                    states = {state._replace(queued=(state.queued - write.outputs) | write.confirmed)
                              for state in states}
                if write.blocking:
                    for index, values in ramp_blocking_update(*write.blocking, widths, signals):
                        states = bounded_ramp_states({with_ramp_value(state, index, value)
                                                     for state in states for value in values})
            continue

        group = list(group)
        kind = group[0].path[depth][1][0]
        if kind == 'case':
            # Any one case arm may run. It may also leave the state unchanged.
            outcomes = states.copy()
            for _, arm in groupby(group, key=lambda write: write.path[depth + 1][0]):
                outcomes.update(execute_ramp_writes(arm, states, trip_positions, widths, signals,
                                                    guards, depth + 2))
                bounded_ramp_states(outcomes)
            states = outcomes
            continue

        if position in guards:
            taken, skipped = split_ramp_guard(states, *guards[position])
        else:
            taken, skipped = states, states
        if position in trip_positions:
            taken = {state._replace(took_trip=True) for state in taken}
        arms = {'if': [], 'else': []}
        for write in group:
            arms[write.path[depth][1][0]].append(write)
        yes = execute_ramp_writes(arms['if'], taken, trip_positions, widths, signals, guards, depth + 1)
        no = execute_ramp_writes(arms['else'], skipped, trip_positions, widths, signals, guards, depth + 1)
        states = bounded_ramp_states(yes | no)
    return states


def ramp_clears_on_trip(writes, trip, widths):
    trip_positions = set()
    has_direct_clear = False
    for write in writes:
        if tuple(arm for _, arm in write.path[:len(trip)]) == trip:
            trip_positions.add(write.path[len(trip) - 1][0])
            has_direct_clear |= 'ramp_en' in write.confirmed and len(write.path) == len(trip)
    if not has_direct_clear:
        return False
    signals, guards = ramp_guards(writes, widths)
    unbound = (UNBOUND,) * (len(signals) - len(RAMP_GUARD_SIGNALS))
    initial = set()
    for values in product(LOGIC_VALUES, repeat=len(RAMP_GUARD_SIGNALS)):
        running, ramp_en, tripped, _, timeout = values
        active = running is True and ramp_en is True
        incoming_trip = active and (tripped is True or timeout is True)
        incoming_timeout = active and tripped is False and timeout is True
        initial.add(RampState(values + unbound, incoming_trip, incoming_timeout))
    final = execute_ramp_writes(writes, initial, trip_positions, widths, signals, guards)
    completion_widths = widths.get('done') == 1 and widths.get('data') == 4
    return (any(state.took_trip for state in final)
            and all('ramp_en' in state.queued for state in final if state.incoming_trip or state.took_trip)
            and all(completion_widths and RAMP_OUTPUT_VALUES.keys() <= state.queued
                    for state in final if state.incoming_timeout and not state.took_trip))


def mapped_sampler_errors(tokens, redefined):
    """Check both CMP sampler stages and their connections to the trip logic."""
    require(not {'generate', 'endgenerate'}.intersection(tokens), 'expected flat mapped Verilog')
    inactive = []
    statements = mapped_statements(tokens, inactive)
    _, _, _, _, header = next(statements)
    require(not header or (len(header) >= 2 and header[0] == '(' and header[-1] == ')'),
            'malformed mapped controller port list')
    require('.' not in header, 'hierarchical name in mapped controller port list')
    cmp_ports = mapped_cmp_ports([token.removeprefix('\\') for token in header[1:-1]])
    widths = {}
    if header and header[1] in PORT_DECLARATIONS:
        mapped_declaration_widths(header[1:-1], widths)
    declarations = {'cmp': cmp_ports, 'cmp_sample': 0}
    uses = {name: sum(token.removeprefix('\\') == name for token in tokens) for name in declarations}
    drivers = {'cmp_sample': [], 'cmp_sync': []}
    protected = {*drivers, 'tripped', 'cmp_at_start'}
    instances = set()
    extra_driver = conditional = conditional_driver = False
    generate_seen = generate_body = trip_net_modified = False
    trip_drivers, capture_writes, ramp_writes = [], [], {}
    # Match writes on the controller's clock edge and on the arms that own
    # reset, start acceptance and ramp termination in the shipped RTL.
    clock = (('always',), ('@', 'posedge', 'clk'))
    reset = (*clock, ('if', '!', 'running'))
    running = (*clock, ('else', '!', 'running'))
    start = (*running, ('else', 'ramp_en'), ('if', 'start'))
    trip = (*running[2:], ('if', 'ramp_en'), ('if', 'tripped', '||', 'count', '==', "4'd14"))
    for process, generated, path, scopes, statement in statements:
        if statement is None:
            generate_seen = True
            continue
        if not statement:
            continue
        generate_body |= generated is not None
        conditional |= generated is True
        kind = statement[0]
        if not process and generated is None and kind in NET_DECLARATIONS:
            mapped_declaration_widths(statement, widths)
        if not process and generated is None and kind in ('input', 'wire'):
            names = statement[2:] if statement[1:2] == ['wire'] else statement[1:]
            if (len(names) % 2 and all(map(verilog_net, names[::2]))
                    and all(net == ',' for net in names[1::2])):
                for net in names[::2]:
                    name = net.removeprefix('\\')
                    if name == 'cmp' or (name == 'cmp_sample' and kind == 'wire'):
                        declarations[name] += 1
        if process or kind in NET_DECLARATIONS or kind in ('assign', 'genvar'):
            require('.' not in statement, 'hierarchical name outside a mapped cell pin connection')
            if (process and kind in LOCAL_DECLARATIONS) or (not process and generated is False):
                continue
            for part, (lhs, operator, rhs) in enumerate(mapped_assignments(statement, process)):
                if not process and kind == 'wire':
                    name_index, name = max(((i, token) for i, token in top_level(lhs) if verilog_net(token)),
                                           default=(0, ''))
                    if part == 0:
                        # Modifiers before the first net name apply to all declarators.
                        wire_modifiers = {'#', '(', '['}.intersection(lhs[:name_index])
                    if name.removeprefix('\\') == 'tripped':
                        trip_net_modified |= bool(wire_modifiers or '[' in lhs[name_index + 1:])
                if operator is None:
                    continue
                require(lhs and rhs, 'malformed mapped assignment')
                targets = procedural_targets(lhs) if process else assignment_targets(lhs)
                if generated is False:
                    continue
                if process:
                    targets = {name for name in targets if not locally_declared(name, scopes)}
                extra_driver |= bool(targets.intersection(drivers))
                conditional_driver |= generated is True and bool(targets & protected)
                if 'tripped' in targets:
                    trip_drivers.append(not process and generated is None and len(lhs) == 2
                                        and lhs[0] in ('wire', 'assign')
                                        and lhs[1].removeprefix('\\') == 'tripped' and trip_expression(rhs))
                if 'cmp_at_start' in targets:
                    value = (0,) if verilog_integer(rhs) == 0 else tuple(
                        scoped_token(token, scopes) for token in strip_parens(rhs))
                    sequential = process and generated is None and operator == '<=' and len(lhs) == 1
                    capture_writes.append((process, tuple(arm for _, arm in path), value) if sequential else None)
                if generated is None and tuple(arm for _, arm in path[:2]) == clock:
                    body_path = path[2:]
                    outputs = targets & RAMP_OUTPUT_VALUES.keys()
                    if operator == '<=' and outputs:
                        value = verilog_integer(rhs) if len(lhs) == 1 else None
                        confirmed = frozenset(name for name in outputs if value == RAMP_OUTPUT_VALUES[name])
                        ramp_writes.setdefault(process, []).append(RampWrite(body_path, frozenset(outputs), confirmed))
                    elif operator == '=' and targets:
                        ramp_writes.setdefault(process, []).append(RampWrite(body_path, blocking=(lhs, rhs, targets)))
                    elif tuple(arm for _, arm in body_path[:len(trip)]) == trip:
                        # Keep the trip decision even if its clear was removed or moved.
                        ramp_writes.setdefault(process, []).append(RampWrite(body_path))
            continue
        cell = kind.removeprefix('\\')
        require(cell in KIT_PINS, f'unresolved mapped cell {cell}')
        ports = instance_ports(statement)
        instance = statement[1].removeprefix('\\')
        if cell in SAMPLER_CELLS:
            require(ports.keys() == {'CLK', 'D', 'Q'}, 'mapped flip-flop pins must be CLK, D and Q')
        require(ports.keys() <= KIT_PINS[cell], f'invalid mapped cell pin on {cell}')
        if generated is False:
            continue
        require(instance not in instances, 'duplicate mapped cell instance')
        instances.add(instance)
        for pin in ports.keys() & {'Y', 'Q'}:
            output, *select = ports[pin]
            conditional_driver |= generated is True and output in protected
            if output in drivers:
                if cell in SAMPLER_CELLS and not select and generated is None:
                    drivers[output].append((ports['CLK'], ports['D']))
                else:
                    extra_driver = True
            elif output == 'tripped':
                trip_drivers.append(generated is None and cell == 'OR2_X1' and not select
                                    and {ports.get('A'), ports.get('B')} == {('cmp_at_start',), ('cmp_sync',)})
            elif output == 'cmp_at_start':
                capture_writes.append(None)

    # Validate all arms, then count only the elaborated logic.
    for first, last in inactive:
        for token in tokens[first:last]:
            name = token.removeprefix('\\')
            if name in uses:
                uses[name] -= 1
    require((not generate_seen or generate_body) and (not conditional or conditional_driver),
            'unsupported module-level conditional generate in mapped Verilog')
    errors = [f'mapped source redefines kit cell {name}' for name in redefined]
    expected_drivers = {'cmp_sample': [(('clk',), ('cmp',))], 'cmp_sync': [(('clk',), ('cmp_sample',))]}
    # The expected drivers account for one CMP reference and two cmp_sample references.
    # The declarations must account for every other reference to these nets.
    if (extra_driver
            or cmp_ports != 1 or declarations['cmp_sample'] != 1
            or uses != {'cmp': declarations['cmp'] + 1, 'cmp_sample': declarations['cmp_sample'] + 2}
            or drivers != expected_drivers):
        errors.append('mapped CMP sampler must connect cmp only through cmp_sample to cmp_sync on clk')
    capture_ok = len(capture_writes) == 2 and any(
        capture_writes == [(process, reset, (0,)), (process, start, ('cmp_sync',))]
        and ramp_clears_on_trip(writes, trip, widths) for process, writes in ramp_writes.items())
    if trip_net_modified or trip_drivers != [True] or not capture_ok:
        errors.append('mapped CMP sampler must feed tripped and the cmp_at_start capture from cmp_sync')
    return errors


def spice_value(text):
    match = SPICE_VALUE.fullmatch(text)
    require(match is not None, 'invalid SPICE value')
    value, suffix = match.groups()
    return Fraction(Decimal(value)) * Fraction(10) ** SPICE_SCALE.get(suffix, 0)


def spice_node(text):
    return text if text == '0' else identifier(text, 'analog deck node')


def deck_errors(raw):
    """Read the recording window in ps and check the physical bench connections."""
    lines = iter(raw.decode('ascii').lower().splitlines())
    require(next(lines, '').strip(), 'missing analog deck title')
    elements = {}
    window = None
    ended = False
    for line in lines:
        parts = line.split()
        if not parts or parts[0].startswith('*'):
            continue
        name = parts[0]
        require(not ended, 'unexpected analog statement after .end')
        if name == '.end':
            require(len(parts) == 1, 'malformed .end directive')
            ended = True
            continue
        if name == '.subckt':
            require(len(parts) >= 3, 'missing analog subcircuit name or pins')
            unique_names(parts[2:], 'analog formal pins')
            raise Invalid('expected a flat analog bench')
        if name == '.tran':
            require(window is None and 3 <= len(parts) <= 5, 'missing, duplicated or malformed .tran directive')
            interval, stop, *options = map(spice_value, parts[1:])
            start = options[0] if options else 0
            step = options[1] if len(options) == 2 else interval
            require(interval > 0 and 0 <= start < stop and step > 0, 'invalid .tran timing')
            window = (start * 10**12, stop * 10**12)
            continue

        kind = name[0]
        require(kind in 'bcefghirv' and not name.startswith('.') and len(parts) >= 4,
                'unsupported or malformed analog element')
        require(identifier(name, 'analog element') not in elements, 'duplicate analog element')
        nodes = tuple(map(spice_node, parts[1:3]))
        if kind == 'b':
            value = ''.join(parts[3:])
            require(re.fullmatch(r'[iv]=\{[^{}]+\}', value), 'malformed analog behavioral source')
        else:
            args = parts[3:]
            if kind in 'eg':
                array(args, 3, 3, 'controlled source arguments')
                for node in args[:2]:
                    spice_node(node)
            elif kind in 'fh':
                array(args, 2, 2, 'controlled source arguments')
                identifier(args[0], 'controlling source')
            elif kind in 'iv' and args[0] == 'dc':
                array(args, 2, 2, 'DC source arguments')
            else:
                array(args, 1, 1, 'analog element arguments')
            value = spice_value(args[-1])
        elements[name] = (nodes, value)

    fixed = {'ibias', 'bcharge', 'bramp', 'celapsed', 'rinitial', 'vdd', 'vss'}
    require(ended and window is not None and fixed <= elements.keys(), 'incomplete analog bench')
    errors = []
    if step != Fraction(STEP, 10**12):
        errors.append('deck maximum transient step differs from the bench')
    if elements['ibias'] != ((PROBES['vdd'], 'bias'), Fraction(BENCH['bias_ua'], 10**6)):
        errors.append('deck external bias differs from the bench')

    ground = PROBES['vss']
    pad_nets = {PROBES[pad]: pad for pad in PADS}
    loads = {net: [] for net in pad_nets}
    for name, (nodes, capacitance) in elements.items():
        if name.startswith('c'):
            for net in pad_nets.keys() & set(nodes):
                loads[net].append((name, nodes, capacitance))
    for net, load in loads.items():
        pad = pad_nets[net]
        require(len(load) == 1, f'{pad}: missing or duplicated deck pad load')
        name, nodes, capacitance = load[0]
        fixed.add(name)
        if set(nodes) != {net, ground} or capacitance != Fraction(BENCH['loads_pf'][pad], 10**12):
            errors.append(f'{pad}: deck pad load must be 2 pF to measured VSS')
    if elements.keys() - fixed:
        errors.append('extra analog bench element can drive or load measured signals')

    charge_nodes, charge = elements['bcharge']
    ramp_nodes, ramp = elements['bramp']
    cap_nodes, elapsed_cap = elements['celapsed']
    charging = re.fullmatch(r'i=\{([^*]+)\*max\(0,min\(1,v\(([^()]+)\)\)\)\}', charge)
    ramping = re.fullmatch(r'v=\{min\(1,(.+?)\+v\(elapsed\)\)\}', ramp)
    feedback = (spice_value(charging[1]), spice_node(charging[2])) if charging else None
    ramp_base = spice_value(ramping[1]) if ramping else None
    if (charge_nodes != ('0', 'elapsed') or set(cap_nodes) != {'elapsed', '0'} or elapsed_cap <= 0
            or feedback != (SLOPE * 10**12 * elapsed_cap, PROBES['enable'])):
        errors.append('deck ramp charge must follow the loaded enable pad at the bench slope')
    if ramp_nodes != (PROBES['ramp'], '0') or ramp_base != BASE:
        errors.append('deck ramp voltage must be driven by the elapsed-time capacitor')
    if elements['vdd'] != ((PROBES['vdd'], ground), 1) or elements['vss'] != ((ground, '0'), 0):
        errors.append('deck supplies differ from the bench')
    discharge_nodes, resistance = elements['rinitial']
    if set(discharge_nodes) != {'elapsed', '0'} or resistance != 10**9:
        errors.append('deck elapsed-time discharge must be 1 Gohm from elapsed to ground')
    return window, errors


class Signal:
    def __init__(self, times, points, label):
        indices, values = [], []
        for item in array(points, 2, len(times), label):
            index, value = array(item, 2, 2, label)
            require(type(index) is int and 0 <= index < len(times), f'{label}: invalid sample index')
            indices.append(index)
            values.append(number(value, -1, 2, f'{label} voltage'))
        require(indices[0] == 0 and indices[-1] == len(times) - 1, f'{label}: incomplete signal')
        require(all(a < b for a, b in zip(indices, indices[1:])), f'{label}: unordered samples')
        self.times = [times[index] for index in indices]
        self.values = values

    def at(self, time):
        index = bisect_left(self.times, time)
        if self.times[index] == time:
            return self.values[index]
        a, b = self.times[index - 1:index + 1]
        lo, hi = self.values[index - 1:index + 1]
        return lo + Fraction(time - a, b - a) * (hi - lo)

    def crossings(self, level):
        """Return interpolated (time, new logic level) transitions in order."""
        changes = []
        for index, (lo, hi) in enumerate(zip(self.values, self.values[1:])):
            if (lo < level) != (hi < level):
                a, b = self.times[index:index + 2]
                changes.append((a + Fraction(level - lo, hi - lo) * (b - a), int(hi >= level)))
        return changes


def analog_trace(raw, case, context, window):
    data = json_data(raw)
    fields(data, ('binding', 'domains', 'provenance', 'times_ps', 'signals'), 'analog trace')
    expected = dict(run=context['run'], case=case, kit=context['kit']['sha256'],
                    mapped=context['artifacts'][SOURCES['mapped']], netlist=context['artifacts'][SOURCES['analog']])
    require(data['binding'] == expected, 'analog trace run, case or input binding mismatch')
    require(data['domains'] == dict.fromkeys(DOMAINS.values(), ['vdd', 'vss']), 'missing rail or domain metadata')
    provenance = fields(data['provenance'], ('ramp', 'pad_outputs'), 'analog provenance')
    for value in provenance.values():
        identifier(value, 'analog provenance')
    times = [number(time, 0, 100_000, 'elapsed ps') for time in array(data['times_ps'], 2, 25_000, 'times_ps')]
    require(times[0] == 0, 'analog trace must begin at elapsed ps zero')
    require(all(0 < b - a <= STEP for a, b in zip(times, times[1:])),
            'duplicate/decreasing timestamp or gap exceeds 10 ps')
    require((times[0], times[-1]) == window, 'analog trace must span the deck .tran recording window')
    channels = fields(data['signals'], DOMAINS, 'trace channels')
    signals, nets = {}, {}
    for name, kind in DOMAINS.items():
        signal = fields(channels[name], ('domain', 'net', 'points'), name)
        require(signal['domain'] == kind, f'{name}: missing or incorrect voltage domain')
        nets[name] = signal['net']
        signals[name] = Signal(times, signal['points'], name)
    unique_names(nets.values(), 'analog nets')
    return signals, provenance, nets


def core_level(value, label):
    require(value != HALF, f'{label}: unknown sampled level outside capture aperture')
    return int(value > HALF)


def pad_level(value, label):
    if value <= LOW:
        return 0
    if value >= HIGH:
        return 1
    raise Invalid(f'{label}: unknown sampled level outside capture aperture')


def analog_events(signals):
    clock = signals['clk']
    clock_events = clock.crossings(HALF)
    require([value for _, value in clock_events] == [1, 0] * CLOCKS, 'missing or extra buffered clock edges')
    require(all(a[0] < b[0] for a, b in zip(clock_events, clock_events[1:])),
            'buffered clock edges are not distinct')
    edges = [time for time, _ in clock_events[::2]]
    falls = [time for time, _ in clock_events[1::2]]
    require(edges[-1] + 3 * PERIOD // 4 <= clock.times[-1], 'missing final loaded pad sample')
    require(all(b - a > 3 * PERIOD // 4 for a, b in zip(edges, edges[1:])), 'overlapping capture cycles')
    require([value for _, value in signals['rst_n'].crossings(HALF)] == [1], 'missing or extra reset edge')
    require([value for _, value in signals['start'].crossings(HALF)] == [1, 0], 'missing or extra start edges')

    cmp = signals['cmp']
    trips = cmp.crossings(HALF)
    trip_times = [time for time, _ in trips]
    ambiguous, phases, pads = [], [], []
    for cycle, edge in enumerate(edges):
        lo = bisect_left(trip_times, edge - SETUP)
        hi = bisect_right(trip_times, edge + HOLD)
        choice = None
        if lo < hi:
            require(hi - lo == 1, 'multiple comparator crossings in one capture aperture')
            ambiguous.append(cycle)
        else:
            choice = core_level(cmp.at(edge), 'CMP capture')
        before = falls[cycle - 1] if cycle else 0
        after = (edge + falls[cycle]) / 2
        # Drive the selected value in the low phase before the simulated rise.
        # Early and late phase reads preserve the neighboring measured levels.
        phases.extend((core_level(signals['rst_n'].at(t), 'reset'), core_level(signals['start'].at(t), 'start'), level)
                      for t, level in ((before, core_level(cmp.at(before), 'CMP low phase')), (edge, choice),
                                       (edge, choice), (after, core_level(cmp.at(after), 'CMP high phase'))))
        sample = edge + 3 * PERIOD // 4
        en, done, *bits = [pad_level(signals[name].at(sample), name) for name in PADS]
        pads.append((en, done, sum(bit << index for index, bit in enumerate(bits))))
    return edges, trips, ambiguous, phases, pads


def vector_branches(raw, binding, ambiguous, phases):
    data = json_data(raw)
    fields(data, ('binding', 'branches'), 'vectors')
    require(data['binding'] == binding, 'vector run, case or trace binding mismatch')
    count = 1 << len(ambiguous)
    branches = array(data['branches'], count, count, 'complete aperture branches')
    expected = []
    for index, branch in enumerate(branches):
        fields(branch, ('choices', 'phases'), 'vector branch')
        choices = [(index >> bit) & 1 for bit in reversed(range(len(ambiguous)))]
        require(branch['choices'] == choices and all(type(bit) is int for bit in branch['choices']),
                'undeclared or misordered aperture choice')
        pins = list(phases)
        for cycle, choice in zip(ambiguous, choices, strict=True):
            for step in (4 * cycle + 1, 4 * cycle + 2):
                pins[step] = (*pins[step][:2], choice)
        rows = array(branch['phases'], len(pins), len(pins), 'vector phases')
        for row, want in zip(rows, pins, strict=True):
            array(row, len(PINS), len(PINS), 'vector pins')
            require(all(type(bit) is int for bit in row) and tuple(row) == want,
                    'vector pins differ from measured events')
        expected.append((choices, pins))
    return expected


DIGITAL_WIDTHS = dict.fromkeys(('clk', *PINS, 'ramp_en', 'done'), 1) | {'data': 4}
PHASES = 4 * CLOCKS
RESET_DEFINED = 4 * 2 + 2


def vcd_readback(raw, binding, branches):
    lines = iter(line.strip() for line in raw.decode('ascii').splitlines() if line.strip())
    comment = next(lines, '')
    require(comment.startswith('$comment ') and comment.endswith(' $end'), 'missing VCD input binding')
    require(json_data(comment[9:-5].encode('ascii')) == binding, 'VCD run, case or input binding mismatch')
    for header in ('$timescale 1 ps $end', '$scope module bench $end'):
        require(next(lines, '') == header, 'invalid VCD bench header')

    declarations, codes = {}, set()
    for line in lines:
        if line == '$upscope $end':
            break
        match = re.fullmatch(r'\$var (?:wire|reg) ([14]) ([!-~]{1,16}) ([A-Za-z_][A-Za-z0-9_]*)'
                             r'( \[3:0\])? \$end', line)
        require(match is not None, 'invalid VCD declaration')
        width, code, name, bus = match.groups()
        require(code.lower() not in codes, 'duplicate or case-colliding VCD identifier code')
        require(bus is None or width == '4', 'invalid VCD signal range')
        codes.add(code.lower())
        declarations[code] = (name, int(width))
    names = [name for name, _ in declarations.values()]
    unique_names(names, 'VCD ports')
    require(all(DIGITAL_WIDTHS.get(name) == width for name, width in declarations.values()),
            'unexpected VCD port or width')
    require(set(names) == DIGITAL_WIDTHS.keys(), 'missing VCD ports')
    require(next(lines, '') == '$enddefinitions $end', 'missing VCD end of definitions')

    samples, current, assigned = [], {}, set()
    step = -1

    def record():
        relative = step % PHASES
        require(current.keys() == DIGITAL_WIDTHS.keys(), 'missing VCD signal value')
        pins = branches[step // PHASES][1][relative]
        require(current['clk'] == (relative >> 1) & 1 and tuple(current[name] for name in PINS) == pins,
                'VCD replay inputs differ from measured vectors')
        outputs = tuple(current[name] for name in ('ramp_en', 'done', 'data'))
        require(relative < RESET_DEFINED or None not in outputs, 'post-reset X/Z in replay outputs')
        samples.append(outputs)

    for line in lines:
        if line.startswith('#'):
            if step >= 0:
                record()
            step += 1
            require(step < len(branches) * PHASES and line == f'#{step * PERIOD // 4}',
                    'duplicate/decreasing, missing or invalid VCD timestamp')
            assigned.clear()
            if step % PHASES == 0:
                current.clear()
        else:
            match = re.fullmatch(r'(?:([01xXzZ])([!-~]+)|b([01xXzZ]{1,4}) ([!-~]+))', line)
            require(step >= 0 and match is not None, 'invalid VCD value change')
            scalar, scalar_code, bits, bus_code = match.groups()
            code = scalar_code or bus_code
            require(code in declarations and code not in assigned, 'unknown or duplicate VCD assignment')
            name, width = declarations[code]
            require((width == 1) == (scalar is not None), 'incorrect VCD assignment width')
            value = (scalar or bits).lower()
            current[name] = None if 'x' in value or 'z' in value else int(value, 2)
            assigned.add(code)
    require(step + 1 == len(branches) * PHASES, 'incomplete VCD replay')
    record()
    return [samples[offset:offset + PHASES] for offset in range(0, len(samples), PHASES)]


def controller(pins):
    """Compute the reference controller waveform at each digital bench phase."""
    reset_sample = running = cmp_sample = cmp_sync = None
    enabled = done = code = count = cmp_at_start = None
    outputs = []
    for step, (reset, start, cmp) in enumerate(pins):
        if step % 4 == 2:
            if running == 0:
                enabled, done, code = QUIET
                count = cmp_at_start = 0
            elif running == 1:
                if enabled:
                    tripped = cmp_at_start or cmp_sync
                    if tripped or count == TIMEOUT - 1:
                        enabled, done, code = 0, 1, count if tripped else TIMEOUT
                    else:
                        count += 1
                elif start:
                    enabled, done, code = BUSY
                    cmp_at_start, count = cmp_sync, 0
            running, reset_sample = reset_sample, reset
            cmp_sync, cmp_sample = cmp_sample, cmp
        outputs.append((enabled, done, code))
    return outputs


def pad_result(edges, trips, ambiguous, choices):
    """Compute completion directly from the measured CMP crossing and clock edges."""
    active = edges[START_EDGE:]
    if trips:
        trip = trips[0][0]
        captured = bisect_left(edges, trip)
        for cycle, choice in zip(ambiguous, choices, strict=True):
            if edges[cycle] - SETUP <= trip <= edges[cycle] + HOLD:
                captured = cycle + (1 - choice)
                break
        code = max(0, min(TIMEOUT, captured - START_EDGE + 1))
    else:
        code = TIMEOUT
    done = min(TIMEOUT, code + 1)
    return [QUIET] * START_EDGE + [BUSY] * done + [(0, 1, code)] * (len(active) - done)


def ramp_interval_exceeds(ramp_start, ramp_end, expected_start, charge_start, charge_end):
    """Check the full interval where measured ramp and clamped enable are linear."""
    tolerance = SLOPE * EQUALITY_TOLERANCE
    rise = ramp_end - ramp_start
    linear = rise - charge_start
    quadratic = (charge_start - charge_end) / 2

    def residual(x):
        return ramp_start - expected_start + x * (linear + x * quadratic)

    # Measured minus capped expected is max(residual, measured - 1).
    turning = -linear / (2 * quadratic) if quadratic else 0
    extrema = (0, turning, 1) if 0 < turning < 1 else (0, 1)
    if max(ramp_start, ramp_end) > 1 + tolerance or any(residual(x) > tolerance for x in extrema):
        return True

    # The maximum can be below -tolerance only where measured - 1 is also below it.
    threshold = 1 - tolerance
    if min(ramp_start, ramp_end) >= threshold:
        return False
    lo, hi = 0, 1
    if ramp_start > threshold:
        lo = (threshold - ramp_start) / rise
    if ramp_end > threshold:
        hi = (threshold - ramp_start) / rise
    extrema = (lo, turning, hi) if lo < turning < hi else (lo, hi)
    return any(residual(x) < -tolerance for x in extrema)


def ramp_errors(signals, edges, trips, vin, timeout):
    errors = []
    idle = edges[START_EDGE] - PERIOD // 4
    for name, nominal in (('vdd', 1), ('vss', 0), ('vin', vin)):
        if any(abs(value - nominal) > VOLT_TOLERANCE for value in signals[name].values):
            errors.append(f'{name} differs from its operating point')
    ramp, enable = signals['ramp'], signals['enable']
    if abs(ramp.at(idle) - BASE) > VOLT_TOLERANCE:
        errors.append('incorrect idle ramp base')
    if core_level(signals['cmp'].at(idle), 'idle CMP') != 0:
        errors.append('comparator high before start')

    enables = [time for time, new in enable.crossings(HALF) if time >= idle and new]
    equality = [time for time, new in ramp.crossings(vin) if time >= idle and new]
    if len(enables) != 1:
        errors.append('expected one loaded ramp enable rise')
        return errors, set()
    if enables[0] < edges[START_EDGE]:
        errors.append('loaded ramp enable rose before the buffered start edge')

    # Check the recorded ramp against the integral of the loaded enable.
    # The 100 ps equality allowance also bounds the corresponding voltage error.
    points = [*ramp.times, *enable.times, *(t for limit in (0, 1) for t, _ in enable.crossings(limit))]
    times = sorted({t for t in points if t > idle})
    expected = BASE
    previous = idle
    prior_level = min(1, max(0, enable.at(idle)))
    prior_ramp = ramp.at(idle)
    for time in times:
        level = min(1, max(0, enable.at(time)))
        measured = ramp.at(time)
        charge = SLOPE * (time - previous)
        if ramp_interval_exceeds(prior_ramp, measured, expected, charge * prior_level, charge * level):
            errors.append('external ramp does not follow loaded enable')
            break
        expected += charge * (prior_level + level) / 2
        previous, prior_level, prior_ramp = time, level, measured

    projected = enables[0] + (vin - BASE) / SLOPE
    if len(equality) > 1 or (equality and abs(equality[0] - projected) > EQUALITY_TOLERANCE):
        errors.append('wrong measured ramp equality')
    if trips:
        trip, polarity = trips[0]
        if len(trips) != 1 or not polarity or len(equality) != 1 or not 0 <= trip - equality[0] < PERIOD:
            errors.append('CMP trip must follow a single measured equality within one clock')
    elif not timeout:
        errors.append('missing CMP trip on converting input')
    nominal = bisect_left(edges[START_EDGE:], projected)
    return errors, {min(TIMEOUT, nominal + 1), min(TIMEOUT, nominal + 2)}


def check_case(read, case, vin, context, window):
    pins = context['artifacts']
    trace_name, vectors_name = f'{case}.trace.json', f'{case}.vectors.json'
    signals, provenance, nets = analog_trace(read(trace_name), case, context, window)
    edges, trips, ambiguous, phases, pads = analog_events(signals)
    binding = dict(run=context['run'], case=case)
    branches = vector_branches(read(vectors_name), binding | {'trace': pins[trace_name]}, ambiguous, phases)
    rtl, mapped = (vcd_readback(read(f'{case}.{role}.vcd'),
                               binding | dict(role=role, source=pins[SOURCES[role]], vectors=pins[vectors_name]),
                               branches) for role in ('rtl', 'mapped'))

    errors, matches = [], []
    if provenance != dict(ramp='loaded_enable_pad', pad_outputs='independent_analog_measurement'):
        errors.append('circular or incorrect analog oracle provenance')
    for name, net in nets.items():
        if net.lower() != PROBES[name]:
            errors.append(f'{name}: trace does not use its physical analog probe')
    starts = [index for index in range(CLOCKS) if phases[4 * index + 2][1] == 1]
    reset = [phases[4 * index + 2][0] for index in range(CLOCKS)]
    if starts != [START_EDGE] or reset[:2] != [0, 0] or reset[START_EDGE - 2:] != [1] * (CLOCKS - START_EDGE + 2):
        errors.append('expected reset followed by one cycle of start')
    if any(abs(b - a - PERIOD) > STEP for a, b in zip(edges, edges[1:])):
        errors.append('measured buffered clock period differs from the bench')
    expects_timeout_code = vin >= Fraction('0.92')
    analog_faults, allowed_codes = ramp_errors(signals, edges, trips, vin, case == 'timeout')
    errors.extend(analog_faults)
    if case == 'aperture' and len(ambiguous) != 1:
        errors.append('in-aperture fixture must have one ambiguous capture')
    if case == 'near-edge' and (not trips or min(abs(trips[0][0] - edge) for edge in edges) > PERIOD // 4):
        errors.append('near-edge fixture must have a trip within one bench phase')
    if case == 'timeout' and trips:
        errors.append('timeout fixture must keep CMP low')
    for (choices, inputs), rtl_rows, mapped_rows in zip(branches, rtl, mapped, strict=True):
        choice = ''.join(map(str, choices)) or 'settled'
        expected = controller(inputs)[RESET_DEFINED:]
        if rtl_rows[RESET_DEFINED:] != mapped_rows[RESET_DEFINED:]:
            errors.append(f'{choice}: RTL and same-run mapped outputs disagree')
        if rtl_rows[RESET_DEFINED:] != expected or mapped_rows[RESET_DEFINED:] != expected:
            errors.append(f'{choice}: replay differs from two-stage controller')
        oracle = pad_result(edges, trips, ambiguous, choices)
        code = oracle[-1][2]
        if code not in allowed_codes or (code == TIMEOUT) != expects_timeout_code:
            continue
        if pads[2:] == oracle[2:] == rtl_rows[11::4] == mapped_rows[11::4]:
            matches.append(choice)
    if not matches:
        errors.append('no whole replay matches measured enable, done, LSB-first code, hold and timeout')
    elif ambiguous:
        matches = [f'{case}: matched CMP capture {choice}' for choice in matches]
    else:
        matches = []
    return errors, matches


def corner_errors(raw, run):
    data = fields(json_data(raw), ('run', 'corners'), 'corner report')
    require(data['run'] == run, 'corner report run binding mismatch')
    corners = fields(data['corners'], ('ss', 'ff'), 'corner records')
    with CORNERS.open('rb') as stream:
        reference = tomllib.load(stream, parse_float=Decimal)
    errors = []
    for corner, record in corners.items():
        saved = reference[corner]
        fields(record, ('temperature_c', 'supply_v', 'conversions'), corner)
        for key, bounds in (('temperature_c', (-100, 200)), ('supply_v', (0, 2))):
            if number(record[key], *bounds, key) != Fraction(saved[key]):
                errors.append(f'{corner}: descriptive {key} changed')
        rows = array(record['conversions'], len(BASELINES), len(BASELINES), corner)
        for row, expected in zip(rows, saved['conversions'], strict=True):
            fields(row, expected, corner)
            values = {
                'input_v': number(row['input_v'], 0, 1, 'corner input'),
                'delay_ps': None if row['delay_ps'] is None else number(row['delay_ps'], -PERIOD, 100_000, 'delay'),
            }
            for key, bound in (('code', 15), ('done_edge', CLOCKS - 1)):
                value = row[key]
                require(value is None or type(value) is int and 0 <= value <= bound, f'{corner}: malformed {key}')
                values[key] = value
            completed = row['completed']
            require(completed is None or type(completed) is bool, f'{corner}: invalid completion status')
            require((completed is True) == (values['code'] is not None and values['done_edge'] is not None),
                    f'{corner}: incomplete completion observation')
            values['completed'] = completed
            for key, value in values.items():
                target = expected[key]
                if key == 'delay_ps' and value is not None:
                    value, target = round(value, 1), round(Fraction(target), 1)
                if value != target:
                    errors.append(f'{corner} VIN={expected["input_v"]}: descriptive {key} changed')
    return errors


def verify(bundle_dir: Path | str, *, anchor_sha256: str | None = None,
           kit_sha256: str | None = None) -> tuple[int, list[str]]:
    """Return status and diagnostics for a bundle with caller-pinned manifest and kit."""
    label = 'manifest'
    try:
        with bundle_directory(bundle_dir) as directory:
            context = manifest(directory, anchor_sha256, kit_sha256)

            def read(name):
                return read_artifact(directory, name, context['artifacts'][name])

            label = SOURCES['rtl']
            require(read(label) == RTL.read_bytes(), 'RTL differs from the shipped ramp controller')
            label = SOURCES['mapped']
            errors = mapped_sampler_errors(*check_verilog(read(label)))
            label = SOURCES['analog']
            window, faults = deck_errors(read(label))
            errors.extend(faults)
            label = 'bench'
            if context['bench'] != BENCH:
                errors.append('bench parameters or loaded feedback differ')
            label = 'corners'
            errors.extend(corner_errors(read('corners.json'), context['run']))
            matches = []
            for label, vin in CASES.items():
                faults, choices = check_case(read, label, vin, context, window)
                errors.extend(f'{label}: {fault}' for fault in faults)
                matches.extend(choices)
            return (1, errors + matches) if errors else (0, matches)
    except (ValueError, OSError, TypeError, OverflowError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        return 2, [f'{label}: {detail}']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('bundle_dir', type=Path)
    parser.add_argument('--anchor-sha256', required=True, help='independently captured SHA-256 of manifest.json')
    parser.add_argument('--kit-sha256', required=True, help='independently captured SHA-256 of the installed kit')
    args = parser.parse_args(argv)
    status, diagnostics = verify(args.bundle_dir, anchor_sha256=args.anchor_sha256, kit_sha256=args.kit_sha256)
    for diagnostic in diagnostics:
        print(diagnostic)
    return status
