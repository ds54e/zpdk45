# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the flow's routed CDL and placement SPEF, and audit slice connections."""

from collections import defaultdict
from dataclasses import dataclass, field
import math
import re
from struct import pack, unpack
from typing import Optional

from generators.digital.liberty.parse import parse


def reject_if(failed, message, error=ValueError):
    """Raise `error(message)` when `failed` is true."""
    if failed:
        raise error(message)


@dataclass(frozen=True)
class Instance:
    master: str
    pins: dict[str, str]


@dataclass
class Design:
    instances: dict[str, Instance]
    ports: set[str]
    pin_order: dict[str, tuple[str, ...]]

    def signal(self, terminal):
        if terminal in self.ports:
            return terminal
        instance, pin = terminal.rsplit('/', 1)
        try:
            return self.instances[instance].pins[pin]
        except KeyError as error:
            raise ValueError(f'Unknown routed terminal {terminal}') from error

    def terminals(self, liberty):
        nets = defaultdict(dict)
        for name, instance in self.instances.items():
            for pin, net in instance.pins.items():
                if pin not in ('VDD', 'VSS'):
                    nets[net][f'{name}/{pin}'] = liberty.pin(instance.master, pin).attrs['direction']
        for port in self.ports:
            nets[port][port] = 'port'
        return nets


def decode_name(encoded):
    if not re.fullmatch(r'[xXN][0-9a-f]+', encoded):
        raise ValueError(f'Invalid routed CDL name {encoded}')
    return bytes.fromhex(encoded[1:]).decode('utf-8')


def read_cdl(text, top, installed):
    """Use the flow CDL's own instance order and reversible name encoding."""
    def definitions(source):
        return {m[1]: tuple(m[2].split()) for m in
                re.finditer(r'^\.subckt[ \t]+(\S+)[ \t]+(.+)$', source, re.M | re.I)}

    pin_order = definitions(installed)
    reject_if(not pin_order or top in pin_order, 'Missing installed CDL definitions')
    blocks = re.findall(r'^\.subckt[ \t]+(\S+)[ \t]+([^\n]+)\n(.*?)^\.ends[ \t]+(\S+)[ \t]*$',
                        text, re.M | re.I | re.S)
    reject_if(len(blocks) != len(pin_order) + 1 or {name for name, _, _, _ in blocks} != set(pin_order) | {top}
              or any(name != end for name, _, _, end in blocks), 'Malformed routed CDL hierarchy')
    routed_order = definitions(text)
    routed_order.pop(top)
    reject_if(routed_order != pin_order, 'Routed CDL pin order differs from installed CDL')
    _, ports_text, body, _ = next(block for block in blocks if block[0] == top)
    ports = set(ports_text.split())
    instances = {}
    for line in body.splitlines():
        if not line.strip() or line.startswith('*'):
            continue
        label, *nodes, master = line.split()
        name = decode_name(label)
        if name in instances or not label.lower().startswith('x') or master not in pin_order:
            raise ValueError(f'Invalid routed CDL instance {label}')
        if len(nodes) != len(pin_order[master]):
            raise ValueError(f'Wrong pin count for routed CDL instance {name}')
        pins = {p: n if n in ports else decode_name(n) for p, n in zip(pin_order[master], nodes)}
        instances[name] = Instance(master, pins)
    return Design(instances, ports, pin_order)


class Liberty:
    def __init__(self, text):
        library = parse(text)
        reject_if(library.attrs.get('time_unit') != '1ns'
                  or library.attrs.get('capacitive_load_unit') != ('1', 'pf'), 'Expected Liberty units ns and pF')
        for key, value in (('input_threshold_pct', 50), ('output_threshold_pct', 50),
                           ('slew_lower_threshold_pct', 20), ('slew_upper_threshold_pct', 80)):
            for edge in ('rise', 'fall'):
                reject_if(float(library.attrs[f'{key}_{edge}']) != value, 'Unexpected Liberty timing thresholds')
        self.templates = {table.args[0]: table for table in library.children('lu_table_template')}
        self.cells = {cell.args[0]: {pin.args[0]: pin for pin in cell.children('pin')}
                      for cell in library.children('cell')}

    def pin(self, master, pin):
        try:
            return self.cells[master][pin]
        except KeyError as error:
            raise ValueError(f'Unknown Liberty pin {master}/{pin}') from error

    def pin_load_ff(self, master, pin, rising):
        attrs = self.pin(master, pin).attrs
        key = 'rise_capacitance' if rising else 'fall_capacitance'
        # OpenSTA uses the transition-specific value when Liberty specifies it.
        return 1000 * float(attrs[key] if key in attrs else attrs['capacitance'])


# OpenSTA uses square brackets for linked name lookup under any SPEF bus header.
_SPEF_BUS_BRACKETS = '[]'


@dataclass(frozen=True)
class _SpefName:
    """Decoded name and the positions of its unescaped hierarchy and bus punctuation."""

    text: str
    syntax: frozenset[int]

    def as_port(self, divider):
        # A port declaration can name a literal divider without escaping it.
        return _SpefName(self.text, frozenset(i for i in self.syntax if self.text[i] != divider))


@dataclass
class Wire:
    terminals: dict[str, str] = field(default_factory=dict)
    masters: dict[str, str] = field(default_factory=dict)
    capacitors: dict[str, float] = field(default_factory=dict)
    resistors: list[tuple[str, str, float]] = field(default_factory=list)
    port_kinds: dict[str, str] = field(default_factory=dict)
    instance_pins: dict[str, tuple[_SpefName, _SpefName]] = field(default_factory=dict, kw_only=True)
    port_names: dict[str, _SpefName] = field(default_factory=dict, kw_only=True)
    master_names: dict[str, _SpefName] = field(default_factory=dict, kw_only=True)
    net_name: Optional[_SpefName] = field(default=None, kw_only=True)

    def terminal_identity(self, terminal):
        kind = self.port_kinds.get(terminal, '*I' if terminal in self.masters else '*P')
        if kind == '*P':
            return kind, self.port_names.get(terminal) or _spef_generated_name(terminal, port=True)
        reject_if(kind != '*I', f'Invalid SPEF terminal kind {kind!r}')
        if terminal in self.instance_pins:
            instance, pin = self.instance_pins[terminal]
        else:
            # Extracted wires use the last slash as their instance/pin separator.
            instance, separator, pin = terminal.rpartition('/')
            reject_if(not separator or not pin, f'Invalid SPEF instance terminal {terminal!r}')
            instance = _spef_generated_name(instance)
            pin = _spef_generated_name(pin, port=True)
        return kind, instance, pin


_SPEF_SPACE = ' \t\r\n'
_SPEF_QUOTED = r'"(?:\\.|[^"\\])*"'
_SPEF_ESCAPE = r'''\\[!"#$%&'()*+,\-./:;<=>?@\[\]\\^\x60{|}~]'''
_SPEF_INDEX = re.compile(r'[0-9]+')
_SPEF_INTEGER = re.compile(r'[+-]?[0-9]+')
_SPEF_EXPONENT = r'[eE][+-]?[0-9]+'
_SPEF_DECIMAL = r'(?:[0-9]+\.[0-9]*|\.[0-9]+)'
_SPEF_NUMBER = re.compile(rf'[+-]?(?:[0-9]+|{_SPEF_DECIMAL})(?:{_SPEF_EXPONENT})?')
_SPEF_SEPARATORS = './:|'
_SPEF_BUS = re.compile(r'\[\]|\(\)|\{\}|<>')
_SPEF_BUS_INDEX = r'(?:\[[A-Za-z0-9_]+\]|\([A-Za-z0-9_]+\)|\{[A-Za-z0-9_]+\}|<[A-Za-z0-9_]+>)'
_SPEF_NAME = rf'(?:[+-]?[0-9]+{_SPEF_EXPONENT}|[A-Za-z0-9_]|{_SPEF_ESCAPE})' \
             rf'(?:[A-Za-z0-9_./:|]|{_SPEF_ESCAPE}|{_SPEF_BUS_INDEX})*'
_SPEF_NAME_PART = re.compile(rf'(?:[A-Za-z0-9_+-]|{_SPEF_ESCAPE})+|{_SPEF_BUS_INDEX}|[./:|]')
_SPEF_REF = re.compile(r'\*([0-9]+)')
_SPEF_NAME_OR_REF = rf'(?:\*[0-9]+(?:[./:|]{_SPEF_NAME})?|{_SPEF_NAME})'
_SPEF_TOKEN = re.compile(
    rf'(?P<space>[ \t\r\n]+)|(?P<comment>//[^\n]*|/\*.*?\*/)|(?P<unclosed>/\*)|{_SPEF_QUOTED}'
    rf'|\*[A-Za-z_][A-Za-z_0-9]*'
    # An exponent with an integer mantissa can continue as a name at a slash.
    rf'|[+-]?(?:[0-9]+|{_SPEF_DECIMAL}(?:{_SPEF_EXPONENT})?)(?=/[/*])'
    rf'|{_SPEF_NUMBER.pattern}(?![A-Za-z0-9_./:|()[\]{{}}<>\\])'
    rf'|{_SPEF_NAME_OR_REF}|[./:|()[\]{{}}<>]', re.S)
_SPEF_STRINGS = {'*SPEF', '*DESIGN', '*DATE', '*VENDOR', '*PROGRAM', '*VERSION', '*DESIGN_FLOW'}
# Each unit has a factor for the reader's units and a factor for OpenSTA's SI units.
_SPEF_UNITS = {'*T_UNIT': {'PS': (1., 1e-12), 'NS': (1e3, 1e-9)},
               '*C_UNIT': {'FF': (1., 1e-15), 'PF': (1e3, 1e-12)},
               '*R_UNIT': {'OHM': (1., 1.), 'KOHM': (1e3, 1e3)},
               '*L_UNIT': {'HENRY': (1., 1.), 'MH': (1e-3, 1e-3), 'UH': (1e-6, 1e-6)}}
_SPEF_HEADERS = ('*SPEF', '*DESIGN', '*DATE', '*VENDOR', '*PROGRAM', '*VERSION', '*DESIGN_FLOW',
                 '*DIVIDER', '*DELIMITER', '*BUS_DELIMITER', *_SPEF_UNITS)
_SPEF_SHORT_HEADERS = {'*SPEF', '*DESIGN', '*DESIGN_FLOW', '*DELIMITER', '*C_UNIT', '*R_UNIT'}
_SPEF_PREAMBLE = ('*NAME_MAP', '*POWER_NETS', '*GROUND_NETS', '*PORTS', '*PHYSICAL_PORTS')
_SPEF_FLOAT32_MIN = 2.**-126
_SPEF_FLOAT32_MAX = (2. - 2.**-23) * 2.**127
_SPEF_FLOAT32_RANGE = 'SPEF value outside the normal binary32 range'


def _spef_lex(text):
    # Match at every offset. In particular // consumes CR and stops only at LF.
    cursor = 0
    while cursor < len(text):
        token = _SPEF_TOKEN.match(text, cursor)
        if token is None:
            raise ValueError(f'Invalid SPEF token at offset {cursor}: {text[cursor:cursor + 16]!r}')
        reject_if(token['unclosed'], 'Unterminated SPEF block comment')
        yield token
        cursor = token.end()


def _spef_code(text):
    """Mask comments while keeping source offsets and line breaks."""
    return ''.join(re.sub(r'[^\r\n]', ' ', token[0]) if token['comment'] else token[0]
                   for token in _spef_lex(text))


class _SpefTokens:
    def __init__(self, text):
        self._tokens = (token for token in _spef_lex(text) if not (token['space'] or token['comment']))
        self.current = next(self._tokens, None)

    @property
    def key(self):
        return self.current[0] if self.current is not None else ''

    def take(self):
        token = self.current
        reject_if(token is None, 'Unexpected end of SPEF')
        self.current = next(self._tokens, None)
        return token

    def accept(self, key):
        return self.take() if self.key == key else None

    def require(self, key):
        reject_if(self.key != key, f'Expected SPEF {key}, found {self.key or "end of file"}')
        return self.take()


def _spef_integer_fits(raw):
    # Compare digits before conversion to match OpenSTA's signed 32-bit integer tokens.
    digits = raw.lstrip('+-').lstrip('0')
    limit = '2147483648' if raw.startswith('-') else '2147483647'
    return (len(digits), digits) <= (len(limit), limit)


def _spef_float32(value):
    reject_if(value != 0. and not _SPEF_FLOAT32_MIN <= abs(value) <= _SPEF_FLOAT32_MAX,
              _SPEF_FLOAT32_RANGE)
    native, = unpack('=f', pack('=f', value))
    return native


@dataclass(frozen=True)
class _SpefScale:
    factor: float
    native: float


def _spef_scale(factor, si_scale):
    reject_if(factor <= 0. or si_scale <= 0., 'Invalid SPEF unit scale')
    return _SpefScale(factor, _spef_float32(si_scale))


def _spef_operand(raw, *, signed=False):
    reject_if(not _SPEF_NUMBER.fullmatch(raw), f'Invalid SPEF element value {raw!r}')
    reject_if(_SPEF_INTEGER.fullmatch(raw) and not _spef_integer_fits(raw),
              f'SPEF integer value out of range {raw!r}')
    value = float(raw)
    if value == 0.:
        reject_if(raw.lower().partition('e')[0].strip('+-0.'),
                  f'{_SPEF_FLOAT32_RANGE} {raw!r}')
    reject_if(not signed and value < 0., 'Invalid SPEF element value')
    # OpenSTA converts real tokens through double before rounding to float.
    return value, _spef_float32(value)


def _spef_amount(raw, scale=None, *, signed=False):
    value, native = _spef_operand(raw, signed=signed)
    if scale is None:
        return value
    _spef_float32(native * scale.native)
    return value * scale.factor


def _spef_format_amount(value, scale):
    reject_if(not math.isfinite(value) or value < 0, 'Invalid SPEF element value')
    operand = value / scale.factor
    reject_if(value != 0. and operand == 0., _SPEF_FLOAT32_RANGE)
    _spef_float32(_spef_float32(operand) * scale.native)
    raw = f'{operand:.15g}'
    if _SPEF_INTEGER.fullmatch(raw) and not _spef_integer_fits(raw):
        # A decimal point keeps the lexer from converting the token to an integer.
        raw += '.0'
    if float(raw) != operand:
        try:
            _spef_amount(raw, scale)
        except ValueError:
            # Retain full precision when decimal shortening crosses a native range limit.
            return repr(operand)
    return raw


def _spef_bounded_index(raw, kind):
    reject_if(not _spef_integer_fits(raw), f'SPEF {kind} index out of range {raw!r}')
    return raw.lstrip('0') or '0'


def _spef_index(raw):
    match = _SPEF_REF.fullmatch(raw)
    if match is None:
        return None
    index = match[1].lstrip('0') or '0'
    reject_if(not _spef_integer_fits(index), f'SPEF name-map index out of range {raw}')
    return index


def _spef_unescape(raw):
    return re.sub(r'\\(.)', r'\1', raw, flags=re.S)


def _spef_escape_divider(raw, divider):
    return re.sub(r'\\.|' + re.escape(divider),
                  lambda token: '\\' + divider if token[0] == divider else token[0], raw)


def _spef_numeric_name_punctuation(raw, *, after_separator=False):
    """Find unescaped punctuation that OpenSTA splits off after an integer."""
    previous = None
    for part in _SPEF_NAME_PART.finditer(raw):
        if (previous is not None and _SPEF_INDEX.fullmatch(previous[0])
                and (part[0][0] in '[({<' or
                     (not after_separator and previous.start() == 0 and part[0] in _SPEF_SEPARATORS))):
            yield part
        previous = part


def _spef_name_parts(raw, divider, *, quoted=False):
    # Quotes add a layer of escaping before OpenSTA interprets name syntax.
    markers = _SPEF_BUS_BRACKETS + divider
    if quoted:
        reject_if(raw == '""', 'Empty SPEF mapped name')
        raw = _spef_unescape(raw[1:-1])
    escape = '[' + re.escape(markers + '\\') + ']' if quoted else '.'
    text, syntax = [], set()
    for escaped, bare in re.findall(rf'\\({escape})|(.)', raw, re.S):
        if bare and bare in markers:
            syntax.add(len(text))
        text.append(escaped or bare)
    return _SpefName(''.join(text), frozenset(syntax))


def _spef_name(raw, divider, *, quoted=False, after_separator=False):
    if not quoted:
        reject_if(not re.fullmatch(_SPEF_NAME, raw) or _SPEF_NUMBER.fullmatch(raw)
                  or any(_spef_numeric_name_punctuation(raw, after_separator=after_separator)),
                  f'Invalid SPEF name {raw!r}')
    return _spef_name_parts(raw, divider, quoted=quoted)


def _spef_spelling(name, *, literal_divider=None):
    if isinstance(name, _SpefName):
        raw = ''.join(char if i in name.syntax or re.fullmatch(r'[A-Za-z0-9_.]', char) else '\\' + char
                      for i, char in enumerate(name.text))
    else:
        # Names from extraction have no SPEF spelling. Infer hierarchy and bus indices.
        raw = re.sub(r'(\[[A-Za-z0-9_]+\])|[^A-Za-z0-9_./]',
                     lambda match: match[1] or '\\' + match[0], name)
    if literal_divider is not None:
        raw = _spef_escape_divider(raw, literal_divider)
    if raw.startswith(('.', '/')):
        raw = '\\' + raw
    for part in reversed(list(_spef_numeric_name_punctuation(raw))):
        escaped = '\\' + part[0] if len(part[0]) == 1 else '\\' + part[0][:-1] + '\\' + part[0][-1]
        raw = raw[:part.start()] + escaped + raw[part.end():]
    return raw


def _spef_generated_name(text, *, port=False):
    return _spef_name_parts(_spef_spelling(text, literal_divider='/' if port else None), '/')


def _spef_encode_name(name, *, literal_divider=None):
    raw = _spef_spelling(name, literal_divider=literal_divider)
    parsed = _spef_name(raw, '/')
    if isinstance(name, _SpefName):
        reject_if(parsed != name, f'SPEF name {name.text!r} requires a name-map entry')
    return raw


def _spef_quote_name(name, divider):
    # Quoted aliases escape the quote layer and preserve literal bus and divider characters.
    markers = _SPEF_BUS_BRACKETS + divider
    escapes = frozenset(markers + '\\')
    raw = []
    for i, char in enumerate(name.text):
        if (char in markers and i not in name.syntax
                or char == '\\' and name.text[i + 1:i + 2] in escapes):
            raw.append('\\')
        raw.append(char)
    raw = ''.join(raw)
    return '"' + raw.replace('\\', '\\\\').replace('"', r'\"') + '"'


def _spef_label(raw, names, divider):
    index = _spef_index(raw)
    if index is None:
        return _spef_name(raw, divider)
    reject_if(index not in names, f'Unknown SPEF name-map reference {raw}')
    return names[index]


def _spef_network_label(raw, names, divider):
    # OpenSTA interprets a leading escaped star as a lookup in net and RC names.
    if raw.startswith(r'\*'):
        raw = raw[1:]
        reject_if(_spef_index(raw) is None, f'Invalid SPEF name-map reference {raw!r}')
    return _spef_label(raw, names, divider)


def _spef_partition(raw, delimiter):
    # OpenSTA splits a direct RC name at the last delimiter, even if escaped.
    # Earlier occurrences belong to the instance or net name.
    root, separator, suffix = raw.rpartition(delimiter)
    if not separator:
        return raw, '', ''
    if (len(root) - len(root.rstrip('\\'))) % 2:
        root = root[:-1]
    return root, separator, suffix


def _spef_attributes(tokens, names, scales, divider):
    master = None
    while tokens.key in ('*C', '*L', '*S', '*D'):
        key = tokens.take()[0]
        if key == '*D':
            reject_if(master is not None, 'Duplicate SPEF *D terminal attribute')
            master = _spef_label(tokens.take()[0], names, divider)
            continue
        count, unit = {'*L': (1, '*C_UNIT'), '*C': (2, None), '*S': (2, '*T_UNIT')}[key]
        for _ in range(count):
            _spef_amount(tokens.take()[0], scales.get(unit), signed=key == '*C')
        if key == '*S' and _SPEF_NUMBER.fullmatch(tokens.key):
            for _ in range(2):
                _spef_amount(tokens.take()[0])
    return master


def _spef_direction(tokens):
    direction = tokens.take()[0]
    reject_if(direction not in ('I', 'O', 'B'), f'Invalid SPEF terminal direction {direction!r}')
    return direction


@dataclass
class _SpefPreamble:
    headers: dict[str, tuple[str, ...]]
    names: dict[str, _SpefName]
    scales: dict[str, _SpefScale]
    net_start: int
    name_map_end: int
    has_name_map: bool
    pin_cap_none: bool

    def operands(self, key):
        reject_if(key not in self.headers, f'Expected one SPEF {key[1:]} header')
        return self.headers[key]

    def wire_units(self):
        reject_if(not self.scales.keys() >= {'*C_UNIT', '*R_UNIT'}, 'Missing SPEF units or unclosed net')
        return self.scales['*C_UNIT'], self.scales['*R_UNIT']

    @property
    def divider(self):
        return self.headers.get('*DIVIDER', ('/',))[0]

    def port_divider_safe(self, name):
        return name.as_port(self.divider) == name

    def port_aliases(self):
        aliases = {}
        for index, name in self.names.items():
            alias = '*' + index
            if self.port_divider_safe(name):
                aliases[name] = alias
        return aliases

    def insert_names(self, text, rows):
        site = self.name_map_end
        heading = '' if self.has_name_map else '*NAME_MAP\n'
        return text[:site] + '\n' + heading + ''.join(rows) + text[site:]


def _spef_preamble(tokens, length):
    headers, names, scales = {}, {}, {}
    reject_if(tokens.key not in _SPEF_HEADERS, f'Expected SPEF header, found {tokens.key or "end of file"}')
    ordered = tokens.key == '*SPEF'
    header_index = -1
    while tokens.key in _SPEF_HEADERS:
        key = tokens.take()[0]
        reject_if(key in headers, f'Duplicate SPEF {key}')
        reject_if(key == '*SPEF' and headers, 'Unexpected SPEF *SPEF after other headers')
        index = _SPEF_HEADERS.index(key)
        reject_if(ordered and index <= header_index, f'Out-of-order SPEF {key} header')
        header_index = index
        if key == '*DESIGN_FLOW':
            values = []
            while tokens.key.startswith('"'):
                values.append(tokens.take()[0])
            reject_if(not values, 'Invalid SPEF *DESIGN_FLOW declaration')
            headers[key] = tuple(values)
            continue
        operand = tokens.take()[0]
        fields = (operand,)
        if key in _SPEF_STRINGS:
            reject_if(not operand.startswith('"'), f'Invalid SPEF {key} declaration')
        elif key in ('*DIVIDER', '*DELIMITER'):
            reject_if(operand not in tuple(_SPEF_SEPARATORS), f'Invalid SPEF {key} declaration')
        elif key == '*BUS_DELIMITER':
            fields += (tokens.take()[0],)
            reject_if(not _SPEF_BUS.fullmatch(''.join(fields)), f'Invalid SPEF {key} declaration')
        else:
            unit = tokens.take()[0]
            factors = _SPEF_UNITS[key].get(unit.upper())
            reject_if(factors is None, f'Invalid SPEF {key} declaration')
            factor, si_factor = factors
            try:
                value, native = _spef_operand(operand)
                scales[key] = _spef_scale(value * factor, native * _spef_float32(si_factor))
            except ValueError as error:
                raise ValueError(f'Invalid SPEF {key} declaration') from error
            fields += (unit,)
        headers[key] = fields
        if key in _SPEF_UNITS and tokens.key and not tokens.key.startswith('*'):
            raise ValueError(f'Invalid SPEF {key} declaration')

    # Keep the short reader fixtures, including those with a SPEF version line.
    # File metadata also identifies a full header if its version line was hidden.
    if (ordered and headers.keys() - _SPEF_SHORT_HEADERS
            or headers.keys() & {'*DATE', '*PROGRAM', '*VERSION'}):
        for key in _SPEF_HEADERS:
            reject_if(key not in headers, f'Missing required SPEF {key} header')

    pin_cap = [field[1:-1].split() for field in headers.get('*DESIGN_FLOW', ())]
    policies = [fields for fields in pin_cap if fields and fields[0] == 'PIN_CAP']
    reject_if(policies and policies != [['PIN_CAP', 'NONE']],
              'Expected one SPEF PIN_CAP NONE field')

    name_map_end = tokens.current.start() if tokens.current is not None else length
    divider = headers.get('*DIVIDER', ('/',))[0]
    section_index = -1
    while tokens.key in _SPEF_PREAMBLE:
        key = tokens.take()[0]
        index = _SPEF_PREAMBLE.index(key)
        reject_if(index <= section_index, f'Duplicate or out-of-order SPEF {key} section')
        section_index = index
        next_key = tokens.key
        if key == '*NAME_MAP':
            while (index := _spef_index(tokens.key)) is not None:
                reject_if(index in names, f'Duplicate SPEF name {tokens.key}')
                tokens.take()
                raw = tokens.take()[0]
                names[index] = _spef_name(raw, divider, quoted=raw.startswith('"'))
            reject_if(not names or tokens.key not in (*_SPEF_PREAMBLE, '', '*D_NET'),
                      f'Invalid SPEF *NAME_MAP record {tokens.key!r}')
            name_map_end = tokens.current.start() if tokens.current is not None else length
        elif key in ('*PORTS', '*PHYSICAL_PORTS'):
            while tokens.key and not (tokens.key.startswith('*') and _spef_index(tokens.key) is None):
                _spef_label(tokens.take()[0], names, divider)
                _spef_direction(tokens)
                _spef_attributes(tokens, names, scales, divider)
        else:
            while tokens.key and not (tokens.key.startswith('*') and _spef_index(tokens.key) is None):
                _spef_label(tokens.take()[0], names, divider)
        reject_if(next_key == tokens.key, f'Empty SPEF {key} section')

    reject_if(tokens.key not in ('', '*D_NET'), f'Unexpected SPEF preamble record {tokens.key!r}')
    net_start = tokens.current.start() if tokens.current is not None else length
    return _SpefPreamble(headers, names, scales, net_start, name_map_end, bool(names), bool(policies))


@dataclass(frozen=True)
class _LoadSite:
    total_span: tuple[int, int]
    cap_end: int
    next_cap: Optional[int]
    cap_units: _SpefScale


@dataclass
class Spef:
    wires: dict[str, Wire]
    text: str
    cap_scale: float
    load_sites: dict[str, _LoadSite]
    raw_nodes: dict[tuple[str, str], str]
    preamble: Optional[_SpefPreamble] = None

    def with_load(self, net, terminal, added_ff):
        reject_if(not math.isfinite(added_ff) or added_ff <= 0, 'Added load must be finite and positive')
        site = self.load_sites[net]
        reject_if(site.next_cap is None, f'No free SPEF capacitor row index on {net}')
        start, end = site.total_span
        text = self.text
        raw = self.raw_nodes[net, terminal]
        new_alias = None
        if self.wires[net].port_kinds[terminal] == '*P':
            preamble = self.preamble
            name = self.wires[net].port_names[terminal]
            delimiter, = preamble.operands('*DELIMITER')
            needs_alias = terminal.startswith('*') or delimiter in terminal
            if needs_alias or not preamble.port_divider_safe(
                    _spef_label(raw, preamble.names, preamble.divider)):
                alias = preamble.port_aliases().get(name)
                if alias is not None:
                    raw = alias
                else:
                    reject_if(needs_alias and not preamble.has_name_map,
                              f'SPEF port {terminal!r} requires an RC-safe name-map entry')
                    if _spef_index(raw) is None:
                        raw = _spef_escape_divider(raw, preamble.divider)
                    else:
                        raw = _spef_encode_name(name, literal_divider=preamble.divider)
                    if needs_alias:
                        index = next(i for i in range(1, len(preamble.names) + 2) if str(i) not in preamble.names)
                        new_alias = f'*{index} {raw}\n'
                        raw = f'*{index}'
        added = _spef_format_amount(added_ff, site.cap_units)
        total = _spef_amount(text[start:end], site.cap_units) + added_ff
        new_row = f'{site.next_cap} {raw} {added}'
        insertion = text.rfind('\n', end, site.cap_end) + 1
        if insertion <= end or text[insertion:site.cap_end].strip(_SPEF_SPACE):
            # A block comment can end on the row that closes the capacitor section.
            insertion = site.cap_end
            new_row = '\n' + new_row
        total = _spef_format_amount(total, site.cap_units)
        edited = f'{text[:start]}{total}{text[end:insertion]}{new_row}\n{text[insertion:]}'
        return self.preamble.insert_names(edited, [new_alias]) if new_alias else edited


def _spef_net(tokens, net_name, preamble, delimiter):
    names, scales = preamble.names, preamble.scales
    cap_scale, resistance_scale = scales['*C_UNIT'], scales['*R_UNIT']
    net, divider = net_name.text, preamble.divider

    def instance_pin(root, suffix):
        reject_if(_spef_escape_divider(suffix, divider) != suffix,
                  f'Unescaped SPEF divider in instance pin {suffix!r}')
        pin = (_SpefName(suffix, frozenset()) if _SPEF_INDEX.fullmatch(suffix)
               else _spef_name(suffix, divider, after_separator=not root.startswith('*')))
        return _spef_network_label(root, names, divider), pin

    value = tokens.take()
    try:
        total = _spef_amount(value[0], cap_scale)
    except ValueError as error:
        raise ValueError(f'Invalid SPEF net total on {net}') from error
    if tokens.accept('*V'):
        confidence = tokens.key
        reject_if(not _SPEF_INTEGER.fullmatch(confidence), f'Invalid SPEF net confidence {confidence!r}')
        _spef_amount(confidence)
        tokens.take()

    wire, raw_nodes, instance_pins = Wire(net_name=net_name), {}, {}
    tokens.require('*CONN')
    while tokens.key in ('*I', '*P'):
        kind = tokens.take()[0]
        raw = tokens.take()[0]
        if kind == '*I':
            root, separator, suffix = _spef_partition(raw, delimiter)
            reject_if(not separator, f'Missing SPEF instance pin delimiter in {raw!r}')
            pin = instance_pin(root, suffix)
            terminal = '/'.join(part.text for part in pin)
            instance_pins[pin] = terminal
            wire.instance_pins[terminal] = pin
        else:
            port = _spef_label(raw, names, divider)
            terminal = port.text
            wire.port_names[terminal] = port.as_port(divider)
        reject_if(terminal in wire.terminals or raw in raw_nodes, f'Duplicate SPEF terminal {terminal}')
        wire.terminals[terminal] = _spef_direction(tokens)
        wire.port_kinds[terminal] = kind
        master = _spef_attributes(tokens, names, scales, divider)
        if master is not None:
            wire.masters[terminal] = master.text
            wire.master_names[terminal] = master
        raw_nodes[raw] = terminal

    def endpoint(raw):
        root, separator, suffix = _spef_partition(raw, delimiter)
        if not separator:
            port = _spef_network_label(root, names, divider)
            reject_if(wire.port_names.get(port.text) != port.as_port(divider),
                      f'Undeclared SPEF port endpoint {raw!r} on {net}')
            reject_if(not preamble.port_divider_safe(port), f'Unsafe SPEF RC port endpoint {raw!r} on {net}')
            return port.text
        if not _SPEF_INDEX.fullmatch(suffix):
            pin = instance_pin(root, suffix)
            reject_if(pin not in instance_pins, f'Undeclared SPEF instance pin endpoint {raw!r} on {net}')
            return instance_pins[pin]

        message = f'Literal-star SPEF RC branch {raw!r} collides with name-map references'
        escaped_star = root.startswith(r'\*')
        name = names.get(_spef_index(root[1:])) if escaped_star else _spef_network_label(root, names, divider)
        reject_if(name is None, message)
        # Equivalent aliases can identify a numbered instance pin.
        pin = name, _SpefName(suffix, frozenset())
        if pin in instance_pins:
            return instance_pins[pin]
        reject_if(escaped_star or name.text.startswith('*'), message)
        reject_if(name != net_name, f'Unresolved numbered SPEF endpoint {raw!r} on {net}')
        internal = net + '/' + _spef_bounded_index(suffix, 'internal node')
        reject_if(internal in wire.terminals, f'Ambiguous numbered SPEF endpoint {raw!r} on {net}')
        return internal

    tokens.require('*CAP')
    cap_indices = set()
    while _SPEF_INDEX.fullmatch(tokens.key):
        cap_indices.add(int(_spef_bounded_index(tokens.take()[0], 'capacitor row')))
        pin = endpoint(tokens.take()[0])
        amount = _spef_amount(tokens.take()[0], cap_scale)
        wire.capacitors[pin] = wire.capacitors.get(pin, 0.) + amount
    cap_end = tokens.current.start() if tokens.current is not None else value.end()
    if tokens.accept('*RES'):
        while _SPEF_INDEX.fullmatch(tokens.key):
            _spef_bounded_index(tokens.take()[0], 'resistor row')
            a, b = (endpoint(tokens.take()[0]) for _ in range(2))
            wire.resistors.append((a, b, _spef_amount(tokens.take()[0], resistance_scale)))
    tokens.require('*END')
    reject_if(not wire.terminals, 'Incomplete SPEF net')
    reject_if(not math.isclose(sum(wire.capacitors.values()), total, rel_tol=2e-5, abs_tol=1e-6),
              f'SPEF capacitance sum differs on {net}')
    next_cap = max(cap_indices, default=0) + 1
    if not _spef_integer_fits(str(next_cap)):
        next_cap = next((index for index in range(next_cap) if index not in cap_indices), None)
    load_site = _LoadSite(value.span(), cap_end, next_cap, cap_scale)
    return wire, load_site, {terminal: raw for raw, terminal in raw_nodes.items()}


def _spef_wires(text, tokens, preamble):
    cap_scale, _ = preamble.wire_units()
    delimit, = preamble.operands('*DELIMITER')
    reject_if(not preamble.pin_cap_none,
              'Expected placement SPEF without included pin capacitance (PIN_CAP NONE)')
    wires, load_sites, raw_nodes = {}, {}, {}
    while tokens.key:
        if tokens.key in _SPEF_UNITS and tokens.key in preamble.headers:
            raise ValueError(f'Duplicate SPEF {tokens.key}')
        tokens.require('*D_NET')
        name = _spef_network_label(tokens.take()[0], preamble.names, preamble.divider)
        net = name.text
        reject_if(net in wires, f'Duplicate SPEF net {net}')
        wires[net], load_sites[net], nodes = _spef_net(tokens, name, preamble, delimit)
        raw_nodes.update(((net, terminal), raw) for terminal, raw in nodes.items())
    reject_if(not wires, 'Incomplete placement SPEF')
    return Spef(wires, text, cap_scale.factor, load_sites, raw_nodes, preamble)


def read_spef(text):
    """Read uncoupled placement SPEF, converting to ohms and femtofarads."""
    tokens = _SpefTokens(text)
    return _spef_wires(text, tokens, _spef_preamble(tokens, len(text)))


def checked_wire(net, driver, terminals, spef, *, design=None):
    """Require routed terminals, directions and a connected explicit RC graph."""
    if driver not in terminals or terminals[driver] not in ('output', 'port'):
        raise ValueError(f'Path driver {driver} differs from routed net {net}')
    if {pin for pin, direction in terminals.items() if direction == 'output'} - {driver}:
        raise ValueError(f'Multiple drivers on {net}')
    wire = spef.wires.get(net)
    if wire is None:
        # The placer does not annotate every net. STA also has no wire on these.
        return None
    if set(wire.terminals) != set(terminals):
        raise ValueError(f'SPEF/routed CDL terminals differ on {net}: '
                         f'{sorted(set(wire.terminals) ^ set(terminals))}')
    for pin, direction in terminals.items():
        expected = {'input': 'I', 'output': 'O'}.get(direction)
        if direction == 'port':
            expected = 'I' if pin == driver else 'O'
        if wire.terminals[pin] != expected:
            raise ValueError(f'SPEF direction differs on {net} at {pin}')
    if design is not None:
        for pin, master in wire.masters.items():
            if design.instances[pin.rsplit('/', 1)[0]].master != master:
                raise ValueError(f'SPEF master differs from routed CDL on {net} at {pin}')
    neighbors = defaultdict(set)
    for a, b, _ in wire.resistors:
        neighbors[a].add(b)
        neighbors[b].add(a)
    seen = {driver}
    pending = [driver]
    while pending:
        node = pending.pop()
        unseen = neighbors[node] - seen
        seen.update(unseen)
        pending.extend(unseen)
    if (set(terminals) | set(wire.capacitors) | set(neighbors)) != seen:
        raise ValueError(f'Disconnected SPEF network on {net}')
    return wire
