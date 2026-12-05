# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify saved routed wire-RC evidence without running an extraction tool.

RoutedRcBundle contains a byte snapshot keyed by canonical absolute file paths.
The caller supplies the run identity and SHA-256 pins from a trusted capture of
the recipient run and relocated installation, independently of its reports.
Receipts and report-provided hashes cannot establish that trust.

The route inventory contains split centerline edges, named nodes and logical
pins. The mask inventory contains top-level metal, via children (origin and
local polygons) and labeled pin polygons. Polygons are simple outer rings in
route DBU. The route's unfactored C inventory is an independent route-only
reference. The flat report uses the same node identities for individual R
elements and gives C totals by net and net pair in fF from the flat command. Coupon
limits and factors come from the pinned installed policy and nominal R comes
from the installed PEX rule table. The file readers below define the format.
"""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from hashlib import sha256
from pathlib import Path, PurePosixPath
import json
import re


CORNERS = ('low', 'typ', 'high')
POLICY = 'libs.tech/pex/routed-rc-policy.json'
RULES = 'libs.tech/pex/rules.json'
TOOL_LOCK = 'env/tools.lock.json'
REPORTS = ('route.json', 'masks.json', 'flat.json', 'coupons.json')
RELATIVE = Decimal('1e-9')
STRAIGHT_RELATIVE = Decimal('0.01')
_SIZE_LIMIT = 32 * 1024 * 1024
_DEPTH_LIMIT = 64
_JSON_TOKEN = re.compile(r'"(?:[^"\\]++|\\.)*+"|(?P<mark>["{}\[\]])', re.S)
_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
_NAME = re.compile(r'[A-Za-z0-9_.$/\[\]:+<>-]{1,256}')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_QUOTED = re.compile(r'"(?:[^"\\]++|\\.)*+"')


@dataclass(frozen=True, slots=True)
class RoutedRcBundle:
    checkout: str
    kit: str
    run_dir: str
    run_id: str
    files: dict[str, bytes]
    pins: dict[str, str]


@dataclass(frozen=True, slots=True)
class RoutedRcVerdict:
    status: int
    diagnostic: str


class _Invalid(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise _Invalid(message)


def _fields(value, keys, label):
    _require(type(value) is dict and value.keys() == set(keys.split()), f'{label}: invalid fields')
    return value


def _mapping(value, label, *, nonempty=True):
    _require(type(value) is dict and (value or not nonempty), f'{label}: expected object')
    return value


def _list(value, label, count=None):
    _require(type(value) is list and (count is None or len(value) == count), f'{label}: invalid array')
    return value


def _name(value, label):
    _require(type(value) is str and _NAME.fullmatch(value), f'{label}: invalid name')
    return value


def _integer(value, label, minimum=-(2**63), maximum=2**63-1):
    _require(type(value) is int and minimum <= value <= maximum, f'{label}: invalid integer')
    return value


def _decimal_token(token):
    _require(len(token) <= 80 and _NUMBER.fullmatch(token), 'invalid numeric token')
    try:
        return Decimal(token)
    except InvalidOperation as exc:
        raise _Invalid('numeric exponent out of range') from exc


def _number(value, label, *, positive=False):
    if type(value) is int:
        value = Decimal(_integer(value, label))
    _require(type(value) is Decimal and value.is_finite() and
             -128 <= value.as_tuple().exponent <= 128 and value.adjusted() <= 128 and
             len(value.as_tuple().digits) <= 64 and (value > 0 if positive else value >= 0),
             f'{label}: invalid quantity')
    return value


def _text(data, label):
    _require(type(data) is bytes and 0 < len(data) <= _SIZE_LIMIT, f'{label}: missing or oversized bytes')
    try:
        return data.decode('utf-8', errors='strict')
    except UnicodeDecodeError as exc:
        raise _Invalid(f'{label}: invalid UTF-8') from exc


def _json(data, label):
    source = _text(data, label)
    depth = 0
    for match in _JSON_TOKEN.finditer(source):
        mark = match['mark']
        if mark == '"':
            raise _Invalid(f'{label}: malformed JSON string')
        if mark in ('{', '['):
            depth += 1
            _require(depth <= _DEPTH_LIMIT, f'{label}: JSON nesting limit')
        elif mark in ('}', ']'):
            depth -= 1
            _require(depth >= 0, f'{label}: malformed JSON')

    def object_pairs(pairs):
        obj = {}
        for key, value in pairs:
            _require(key not in obj, 'duplicate JSON key')
            obj[key] = value
        return obj

    def integer(token):
        _require(len(token) <= 20, 'oversized JSON integer')
        return _integer(int(token), 'JSON')

    def decimal(token):
        result = _decimal_token(token)
        _require(result.is_finite() and -128 <= result.as_tuple().exponent <= 128 and
                 result.adjusted() <= 128 and len(result.as_tuple().digits) <= 64, 'invalid JSON number')
        return result

    def constant(_token):
        raise _Invalid('non-finite JSON number')

    try:
        value = json.loads(source, object_pairs_hook=object_pairs, parse_constant=constant,
                           parse_int=integer, parse_float=decimal)
        return _mapping(value, 'report')
    except ValueError as exc:
        detail = 'malformed JSON' if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise _Invalid(f'{label}: {detail}') from exc


def _path(value, label, *, absolute):
    _require(type(value) is str and 0 < len(value) <= 4096, f'{label}: invalid path')
    parts = value.split('/')
    names = parts[1:] if absolute else parts
    _require((parts[0] == '') == absolute and len(names) <= 128 and
             all(name not in ('', '.', '..') and name.isascii() and
                 all(32 <= ord(ch) < 127 and ch != '\\' for ch in name) for name in names),
             f'{label}: noncanonical path')
    path = PurePosixPath(value)
    if absolute:
        try:
            _require(str(Path(value).resolve()) == value, f'{label}: noncanonical resolved path')
        except (OSError, RuntimeError) as exc:
            raise _Invalid(f'{label}: cannot resolve path') from exc
    return path


def _path_collisions(paths):
    names = set(paths)
    _require(not any(parent in names for path in names for parent in path.parents),
             'ancestor/descendant path collision')


def _digest(value, label):
    _require(type(value) is str and _DIGEST.fullmatch(value), f'{label}: invalid SHA-256')
    return value


def _capture(bundle):
    _require(type(bundle) is RoutedRcBundle and all(hasattr(bundle, field) for field in
             ('checkout', 'kit', 'run_dir', 'run_id', 'files', 'pins')), 'invalid or uninitialized bundle')
    checkout = _path(bundle.checkout, 'checkout', absolute=True)
    kit = _path(bundle.kit, 'installed kit', absolute=True)
    run = _path(bundle.run_dir, 'run directory', absolute=True)
    _name(bundle.run_id, 'recipient run')
    _require(not kit.is_relative_to(checkout), 'relocated kit inside checkout')
    _require(not any(a.is_relative_to(b) for a, b in ((checkout, kit), (run, kit), (kit, run))),
             'overlapping evidence roots')
    files = _mapping(bundle.files, 'file snapshot')
    pins = _mapping(bundle.pins, 'recipient pins')
    paths = {key: _path(key, 'snapshot', absolute=True) for key in files}
    _path_collisions(paths.values())
    _require(not any(path.name == 'nominal.spef' for path in paths.values()),
             'nominal.spef substitution')
    required_run = {*REPORTS, *(f'{corner}/{name}' for corner in CORNERS
                               for name in ('routed.spef', 'extraction.json'))}
    required = {str(run / path) for path in required_run} | {str(checkout / TOOL_LOCK)}
    _require(str(kit / POLICY) in files, 'missing installed policy')
    _require(str(kit / RULES) in files, 'missing installed PEX rules')
    _require(required <= files.keys(), 'missing routed evidence file')
    _require(files.keys() == pins.keys(), 'recipient pin inventory differs from file snapshot')
    actual, installed = {}, {}
    for key, path in paths.items():
        _require(key in required or path.is_relative_to(kit), 'unexpected evidence path')
        data = files[key]
        _require(type(data) is bytes and 0 < len(data) <= _SIZE_LIMIT, f'{path.name}: missing or oversized bytes')
        actual[key] = sha256(data).hexdigest()
        _digest(pins[key], 'recipient pin')
        if path.is_relative_to(kit):
            installed[str(path.relative_to(kit))] = actual[key]
    return checkout, kit, run, actual, installed


def _report_identity(report, run_id, tool_lock, label):
    _require(report['run'] == run_id, f'{label}: wrong recipient run')
    _require(_digest(report['tool_lock'], label) == tool_lock, f'{label}: wrong tool lock')
    _require(_integer(report['exit_code'], f'{label} exit code') == 0, f'{label}: nonzero tool exit code')


def _authenticate(bundle):
    checkout, kit, run, actual, installed = _capture(bundle)
    files = bundle.files
    lock_path = str(checkout / TOOL_LOCK)
    lock = actual[lock_path]
    _require(lock == bundle.pins[lock_path], 'wrong tool lock')
    _json(files[lock_path], 'tool lock')
    inputs = {name: actual[str(run / name)] for name in REPORTS}
    seen = {}
    for corner in CORNERS:
        label = f'{corner} extraction receipt'
        path = str(run / corner / 'extraction.json')
        receipt = _fields(_json(files[path], label), 'run tool_lock exit_code corner mode installed inputs spef', label)
        _report_identity(receipt, bundle.run_id, lock, label)
        _require(receipt['corner'] == corner, f'{label}: wrong corner')
        _require(receipt['mode'] == 'routed-layout', f'{label}: placement-RC substitution')
        reported = _mapping(receipt['installed'], f'{label} installed inputs')
        names = [_path(name, 'installed input', absolute=False) for name in reported]
        _path_collisions(names)
        for name, value in reported.items():
            digest = _digest(value, 'installed input')
            _require(seen.setdefault(name, digest) == digest, 'conflicting installed-path digests')
        _require(reported.keys() == installed.keys(), f'{label}: installed input inventory mismatch')
        _require(receipt['inputs'] == inputs, f'{label}: wrong input digests')
        spef_path = str(run / corner / 'routed.spef')
        _require(_digest(receipt['spef'], label) == actual[spef_path], f'{label}: wrong SPEF digest')
    _require(seen == installed, 'installed input digest mismatch')
    for key, digest in actual.items():
        path = PurePosixPath(key)
        label = str(path.relative_to(run)) if path.is_relative_to(run) else path.name
        _require(bundle.pins[key] == digest, f'{label}: recipient digest mismatch')
    corner_digests = {actual[str(run / corner / 'routed.spef')] for corner in CORNERS}
    _require(len(corner_digests) == len(CORNERS), 'duplicate corner SPEF evidence')
    return ({name: files[str(run / name)] for name in REPORTS},
            {corner: files[str(run / corner / 'routed.spef')] for corner in CORNERS},
            files[str(kit / POLICY)], files[str(kit / RULES)], lock)


def _bounds(value, label):
    a, b = (_number(item, label) for item in _list(value, label, 2))
    _require(a <= b, f'{label}: reversed bounds')
    return a, b


@dataclass
class _Policy:
    sheet: dict
    cuts: dict
    layers: tuple
    factors: dict
    delta_c: tuple
    shield_ratio: tuple
    transition: dict


def _policy(raw, rules_raw):
    doc = _fields(_json(raw, 'installed policy'), 'schema_version layers corners coupons', 'installed policy')
    _require(_integer(doc['schema_version'], 'policy version') == 1, 'unsupported policy version')
    layers = tuple(_name(layer, 'routing layer') for layer in _list(doc['layers'], 'routing layers'))
    _require(len(layers) >= 2 and len(set(layers)) == len(layers), 'invalid routing layer stack')
    rules = _json(rules_raw, 'installed PEX rules')
    _require(_integer(rules.get('schema_version'), 'PEX rules version') == 1, 'unsupported PEX rules version')
    sheet, cuts = {}, {}
    transitions = set(zip(layers, layers[1:]))
    rows = [_mapping(row, 'PEX rule row') for row in _list(rules.get('rows'), 'PEX rules rows')]
    rule_layers = [_name(row.get('layer'), 'PEX rule layer') for row in rows]
    for index, (row, layer) in enumerate(zip(rows, rule_layers)):
        if row.get('type') == 'conductor' and layer in layers:
            _require(layer not in sheet, 'duplicate PEX conductor rule')
            sheet[layer] = _number(_mapping(row.get('sheet_res_ohm_sq'), 'sheet resistance').get('value'),
                                   'sheet resistance', positive=True)
        neighbors = tuple(rule_layers[index-1:index+2:2]) if index else ()
        if row.get('type') == 'via' and neighbors in transitions:
            _require(layer not in cuts and layer not in layers, 'duplicate PEX cut rule')
            cuts[layer] = (*neighbors,
                           _number(_mapping(row.get('res_per_cut_ohm'), 'cut resistance').get('value'),
                                   'cut resistance', positive=True),
                           _number(_mapping(row.get('via_size_nm'), 'cut size').get('value'),
                                   'cut size', positive=True))
    _require(sheet.keys() == set(layers) and {(a, b) for a, b, _, _ in cuts.values()} == transitions,
             'incomplete PEX routing stack')
    factors = {}
    for corner, value in _fields(doc['corners'], ' '.join(CORNERS), 'policy corners').items():
        row = _fields(value, 'sheet via cap', 'corner factors')
        factors[corner] = tuple(_number(row[key], 'corner factor', positive=True) for key in ('sheet', 'via', 'cap'))
    coupons = _fields(doc['coupons'], 'delta_c_ff shield_ratio transition_ohm', 'coupon policy')
    delta_c = _bounds(coupons['delta_c_ff'], 'coupled extension band')
    shield = _bounds(coupons['shield_ratio'], 'shield ratio band')
    transition = {key: _bounds(value, 'longest transition band') for key, value in
                  _fields(coupons['transition_ohm'], ' '.join(CORNERS), 'longest transition policy').items()}
    _require(delta_c[0] > 0 and shield[1] <= 1 and all(lo > 0 for lo, _ in transition.values()),
             'invalid coupon policy band')
    return _Policy(sheet, cuts, layers, factors, delta_c, shield, transition)


def _named_rows(value, label, *, nonempty=True):
    for key, row in _mapping(value, label, nonempty=nonempty).items():
        yield _name(key, label), row


def _point(value, label):
    return tuple(_integer(x, label) for x in _list(value, label, 2))


def _polygon(value, label):
    ring = tuple(_point(item, label) for item in _list(value, label))
    _require(3 <= len(ring) <= 4096 and len(set(ring)) == len(ring), f'{label}: invalid polygon ring')
    return ring


def _polygons(value, layers, label, *, nonempty=True):
    shapes = {}
    for layer, rings in _named_rows(value, label, nonempty=nonempty):
        _require(layer in layers, f'{label}: unknown layer')
        shapes[layer] = [_polygon(ring, label) for ring in _list(rings, label)]
        _require(shapes[layer], f'{label}: empty layer')
    return shapes


def _via_children(value, policy, label):
    children = {}
    for via, raw in _named_rows(value, label, nonempty=False):
        cut, origin, shapes = _list(raw, label, 3)
        _require(type(cut) is str and cut in policy.cuts, f'{label}: unknown cut layer')
        lower, upper, _, _ = policy.cuts[cut]
        shapes = _polygons(shapes, {cut, lower, upper}, label)
        _require(shapes.keys() == {cut, lower, upper}, f'{label}: incomplete via child')
        children[via] = cut, _point(origin, label), shapes
    return children


def _series(value, label, terminals, *, repeated=False):
    result = {}
    for row in _list(value, label):
        *names, amount = _list(row, label, terminals + 1)
        key = tuple(sorted(_name(name, label) for name in names))
        _require((repeated or key not in result) and len(set(key)) == terminals,
                 f'{label}: duplicate or self element')
        number = _number(amount, label)
        if repeated:
            result.setdefault(key, []).append(number)
        else:
            result[key] = number
    return result


@dataclass
class _Route:
    design: str
    dbu: Decimal
    nodes: dict
    pins: dict
    segments: dict
    vias: dict
    children: dict
    ground: dict
    mutual: dict


def _route(raw, policy):
    label = 'route inventory'
    doc = _fields(_json(raw, label), 'design dbu_nm nodes pins segments vias via_children ground mutual', label)
    nodes, pins, segments, vias = {}, {}, {}, {}
    for name, row in _named_rows(doc['nodes'], 'route nodes'):
        net, layer, x, y = _list(row, 'route node', 4)
        _require(type(layer) is str and layer in policy.sheet, 'route node: unknown metal layer')
        nodes[name] = _name(net, 'route net'), layer, _integer(x, 'route x'), _integer(y, 'route y')
    nets = {net for net, *_ in nodes.values()}
    for name, row in _named_rows(doc['pins'], 'route pins'):
        kind, direction, master = _list(row, 'route pin', 3)
        _require(name in nodes and kind in ('port', 'cell', 'macro') and direction in ('I', 'O', 'B'),
                 'route pin: invalid endpoint')
        if kind == 'port':
            _require(master is None, 'route port: unexpected master')
        else:
            _name(master, 'route pin master')
        pins[name] = kind, direction, master
    _require({nodes[name][0] for name in pins} == nets, 'route net missing logical endpoints')
    for name, row in _named_rows(doc['segments'], 'route segments'):
        a, b, width, start, end = _list(row, 'route segment', 5)
        a, b = (_name(node, 'segment node') for node in (a, b))
        _require(a in nodes and b in nodes and a != b, 'route segment: invalid node reference')
        segments[name] = (a, b, _integer(width, 'segment width', 1), _integer(start, 'segment extension', 0),
                          _integer(end, 'segment extension', 0))
    children = _via_children(doc['via_children'], policy, 'route via child')
    for via, row in _named_rows(doc['vias'], 'route vias', nonempty=False):
        a, b = (_name(node, 'via node') for node in _list(row, 'route via', 2))
        _require(a in nodes and b in nodes and a != b, 'route via: invalid node reference')
        vias[via] = a, b
    _require(vias.keys() == children.keys(), 'route via child inventory differs from route vias')
    ground = _series(doc['ground'], 'route ground C', 1)
    mutual = _series(doc['mutual'], 'route mutual C', 2)
    _require(all(node in nodes for row in (ground, mutual) for key in row for node in key) and
             all(nodes[a][0] != nodes[b][0] for a, b in mutual), 'route C: invalid node reference')
    return _Route(_name(doc['design'], 'route design'), _number(doc['dbu_nm'], 'route DBU', positive=True),
                  nodes, pins, segments, vias, children, ground, mutual)


def _masks(raw, policy):
    label = 'GDS mask inventory'
    doc = _fields(_json(raw, label), 'metal via_children pins', label)
    pins = {}
    for name, row in _named_rows(doc['pins'], 'GDS pins', nonempty=False):
        layer, ring = _list(row, 'GDS pin', 2)
        _require(type(layer) is str and layer in policy.sheet, 'GDS pin: unknown metal layer')
        pins[name] = layer, _polygon(ring, 'GDS pin')
    return (_polygons(doc['metal'], policy.sheet, 'GDS metal'),
            _via_children(doc['via_children'], policy, 'GDS via child'), pins)


def _flat(raw, run_id, lock):
    label = 'flat CLI report'
    doc = _fields(_json(raw, label), 'run tool_lock exit_code resistors ground mutual', label)
    _report_identity(doc, run_id, lock, label)
    resistors = _series(doc['resistors'], 'flat CLI resistance', 2, repeated=True)
    _require(resistors, 'empty flat CLI resistance report')
    return (resistors, _series(doc['ground'], 'flat CLI ground C', 1),
            _series(doc['mutual'], 'flat CLI mutual C', 2))


def _coupons(raw, run_id, lock, policy):
    label = 'coupon report'
    doc = _fields(_json(raw, label), 'run tool_lock exit_code corners', label)
    _report_identity(doc, run_id, lock, label)
    results = {}
    for corner, raw in _fields(doc['corners'], ' '.join(CORNERS), 'coupon corners').items():
        row = _fields(raw, 'straight cuts coupling transition', 'coupon corner')
        straight, cuts = {}, {}
        for layer, value in _fields(row['straight'], ' '.join(policy.layers), 'straight coupons').items():
            width, extension, short, long = _list(value, 'straight coupon', 4)
            straight[layer] = (_integer(width, 'straight width', 1), _integer(extension, 'straight extension', 1),
                               _number(short, 'straight R'), _number(long, 'straight R'))
        for cut, value in _fields(row['cuts'], ' '.join(policy.cuts), 'cut coupons').items():
            count, single, parallel = _list(value, 'cut coupon', 3)
            cuts[cut] = (_integer(count, 'parallel cut count', 2), _number(single, 'single cut R'),
                         _number(parallel, 'parallel cut R'))
        coupling = tuple(_number(n, 'coupling coupon') for n in _list(row['coupling'], 'coupling coupon', 3))
        stack, resistance = _list(row['transition'], 'transition coupon', 2)
        layers = tuple(_name(n, 'transition layer') for n in _list(stack, 'transition layers'))
        results[corner] = straight, cuts, coupling, (layers, _number(resistance, 'transition R'))
    return results


@dataclass
class _SpefNet:
    total: Decimal
    pins: dict
    ground: dict
    mutual: dict
    resistors: dict


def _spef(raw, corner, design):
    """Read the routed writer's explicit, line-oriented coupled SPEF profile."""
    label = f'{corner} routed.spef'
    headers, aliases, ports, nets = {}, {}, {}, {}
    section, block = 'header', None
    cap_scale = res_scale = None
    cap_units = {'FF': 1, 'PF': 1000, 'F': 10**15}
    res_units = {'OHM': 1, 'KOHM': 1000}

    def name(token):
        base, colon, suffix = token.partition(':')
        if base.startswith('*'):
            _require(base in aliases, f'{label}: unknown SPEF alias')
            base = aliases[base]
        return _name(re.sub(r'\\(.)', r'\1', base + colon + suffix), label)

    def quantity(token):
        try:
            return _number(_decimal_token(token), 'SPEF amount')
        except _Invalid as exc:
            raise _Invalid(f'{label}: {exc}') from exc

    for line in _text(raw, label).splitlines():
        tokens = line.split()
        if not tokens or tokens[0].startswith('//'):
            continue
        key, *fields = tokens
        if key == '*D_NET':
            _require(section in ('header', 'names', 'ports', 'between') and len(fields) == 2 and
                     cap_scale is not None and res_scale is not None, f'{label}: invalid net header')
            net = name(fields[0])
            _require(net not in nets, f'{label}: duplicate net')
            block = nets[net] = _SpefNet(quantity(fields[1]) * cap_scale, {}, {}, {}, {})
            section = 'net'
        elif key in ('*CONN', '*CAP', '*RES', '*END'):
            before, after = {'*CONN': ('net', 'conn'), '*CAP': ('conn', 'cap'), '*RES': ('cap', 'res'),
                             '*END': ('res', 'between')}[key]
            _require(not fields and section == before, f'{label}: unexpected {key} section')
            if after in ('cap', 'res'):
                indices = set()
            section = after
        elif section == 'conn':
            _require((key == '*P' and len(fields) == 2 or
                      key == '*I' and len(fields) == 4 and fields[2] == '*D') and fields[1] in ('I', 'O', 'B'),
                     f'{label}: invalid connection')
            pin = name(fields[0])
            _require(pin not in block.pins, f'{label}: duplicate terminal')
            block.pins[pin] = fields[1], name(fields[3]) if key == '*I' else None
        elif section in ('cap', 'res'):
            _require(key.isascii() and key.isdecimal() and len(key) <= 9 and
                     (len(fields) == 3 or len(fields) == 2 and section == 'cap'), f'{label}: invalid RC row')
            index = int(key)
            _require(index > 0 and index not in indices, f'{label}: duplicate or invalid RC index')
            indices.add(index)
            parts = tuple(sorted(name(token) for token in fields[:-1]))
            value = quantity(fields[-1])
            if section == 'res':
                block.resistors.setdefault(parts, []).append(value * res_scale)
            else:
                table = block.ground if len(parts) == 1 else block.mutual
                _require(parts not in table, f'{label}: duplicate capacitor')
                table[parts] = value * cap_scale
        elif key in ('*NAME_MAP', '*PORTS') and section in ('header', 'names'):
            _require(not fields and key not in headers, f'{label}: invalid {key} section')
            headers[key] = fields
            section = 'names' if key == '*NAME_MAP' else 'ports'
        elif section == 'names':
            _require(re.fullmatch(r'\*[0-9]{1,9}', key) and key not in aliases and len(fields) == 1,
                     f'{label}: invalid SPEF alias')
            aliases[key] = name(fields[0])
        elif section == 'ports':
            _require(len(fields) == 1 and fields[0] in ('I', 'O', 'B'), f'{label}: invalid SPEF port')
            port = name(key)
            _require(port not in ports, f'{label}: duplicate SPEF port')
            ports[port] = fields[0]
        elif section == 'header':
            _require(key in ('*SPEF', '*DESIGN', '*DATE', '*VENDOR', '*PROGRAM', '*VERSION', '*DESIGN_FLOW',
                             '*DIVIDER', '*DELIMITER', '*BUS_DELIMITER', '*T_UNIT', '*C_UNIT', '*R_UNIT', '*L_UNIT')
                     and key not in headers and fields, f'{label}: invalid SPEF header')
            headers[key] = fields
            if key in ('*SPEF', '*DESIGN', '*DATE', '*VENDOR', '*PROGRAM', '*VERSION'):
                _require(_QUOTED.fullmatch(' '.join(fields)), f'{label}: invalid SPEF quoted header')
            if key in ('*C_UNIT', '*R_UNIT', '*T_UNIT', '*L_UNIT'):
                units = {'*C_UNIT': cap_units, '*R_UNIT': res_units, '*T_UNIT': {'PS': 1, 'NS': 1},
                         '*L_UNIT': {'HENRY': 1, 'MH': 1, 'UH': 1, 'NH': 1}}[key]
                _require(len(fields) == 2 and fields[1] in units, f'{label}: invalid SPEF unit')
                scale = quantity(fields[0]) * units[fields[1]]
                _require(scale > 0, f'{label}: invalid SPEF scale')
                if key == '*C_UNIT':
                    cap_scale = scale
                if key == '*R_UNIT':
                    res_scale = scale
        else:
            raise _Invalid(f'{label}: unexpected SPEF record')
    _require(section == 'between' and any(block.pins or block.resistors for block in nets.values()),
             f'{label}: incomplete SPEF')
    _require(headers.get('*DESIGN_FLOW') == ['"ROUTED_LAYOUT_RC"', '"PIN_CAP', 'NONE"'],
             f'{label}: placement-RC substitution or included pin capacitance declaration')
    _require(' '.join(headers.get('*SPEF', ())).lower() in ('"ieee 1481-1998"', '"ieee 1481-1999"'),
             f'{label}: missing or invalid SPEF version')
    _require(headers.get('*DESIGN') == [f'"{design}"'] and headers.get('*DIVIDER') == ['/'] and
             headers.get('*DELIMITER') == [':'] and ''.join(headers.get('*BUS_DELIMITER', ())) == '[]',
             f'{label}: wrong SPEF design or separators')
    return ports, nets


def _intersects(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _contains(box, x, y):
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _contacts(rows, *, intersects=_intersects):
    """Yield the owners of rectangle pairs that satisfy the intersection test."""
    active = []
    for box, owner in sorted(rows, key=lambda row: row[0]):
        active = [(other, peer) for other, peer in active if other[2] >= box[0]]
        for other, peer in active:
            if intersects(box, other):
                yield owner, peer
        active.append((box, owner))


def _intervals(intervals):
    merged = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            left, previous = merged.pop()
            right = max(right, previous)
        merged.append((left, right))
    return tuple(merged)


def _cover(boxes):
    """Canonical horizontal bands of a rectangle union, independent of fracture."""
    events = defaultdict(list)
    for left, bottom, right, top in boxes:
        events[bottom].append((left, right, 1))
        events[top].append((left, right, -1))
    active, bands = {}, []
    previous, start = (), None
    for y, changes in sorted(events.items()):
        for left, right, delta in changes:
            pair = left, right
            active[pair] = active.get(pair, 0) + delta
            if not active[pair]:
                del active[pair]
        current = _intervals(active)
        if current != previous:
            if previous:
                bands.append((start, y, previous))
            start, previous = y, current
    return tuple(bands)


def _orientation(a, b, c):
    return (b[0]-a[0]) * (c[1]-a[1]) - (b[1]-a[1]) * (c[0]-a[0])


def _rectangles(ring):
    """Return Manhattan polygon bands, or None for a diagonal edge."""
    pairs = list(zip(ring, ring[1:] + ring[:1]))
    manhattan = all(x == u or y == v for (x, y), (u, v) in pairs)
    edges = [(min(x, u), min(y, v), max(x, u), max(y, v)) for (x, y), (u, v) in pairs]
    # Only consecutive edges may touch, and only at the common endpoint.
    for i, (a, (p, q)) in enumerate(zip(edges, pairs)):
        for j in range(i):
            b = edges[j]
            if not _intersects(a, b):
                continue
            r, s = pairs[j]
            adjacent = j == i-1 or (j == 0 and i == len(edges)-1)
            if adjacent:
                overlap = min(a[2], b[2]) > max(a[0], b[0]) or min(a[3], b[3]) > max(a[1], b[1])
                simple = not overlap or (not manhattan and _orientation(r, s, p if q == r else q) != 0)
            else:
                simple = not manhattan and (_orientation(p, q, r) * _orientation(p, q, s) > 0 or
                                            _orientation(r, s, p) * _orientation(r, s, q) > 0)
            _require(simple, 'self-intersecting polygon ring')
    if not manhattan:
        return None
    events = defaultdict(list)
    for x, bottom, u, top in edges:
        if x == u:
            events[bottom].append(x)
            events[top].append(x)
    active, boxes, start = set(), [], None
    for y, changes in sorted(events.items()):
        xs = sorted(active)
        _require(len(xs) % 2 == 0, 'unclosed polygon ring')
        boxes.extend((left, start, right, y) for left, right in zip(xs[::2], xs[1::2]))
        for x in changes:
            active.symmetric_difference_update((x,))
        start = y
    _require(boxes and not active, 'empty or unclosed polygon ring')
    return tuple(boxes)


def _mask_boxes(shapes):
    return {layer: [_rectangles(ring) for ring in rings] for layer, rings in shapes.items()}


def _child_boxes(children):
    return {name: (cut, origin, _mask_boxes(shapes)) for name, (cut, origin, shapes) in children.items()}


def _shift(box, origin):
    x, y = origin
    return box[0] + x, box[1] + y, box[2] + x, box[3] + y


def _flatten(polygons):
    return [box for polygon in polygons for box in polygon]


def _segment_box(a, b, width, start, end):
    _, layer, x, y = a
    _, _, u, v = b
    half = Decimal(width) / 2
    if x == u:
        bottom, top = (y - start, v + end) if y < v else (v - end, y + start)
        return x-half, bottom, x+half, top
    left, right = (x - start, u + end) if x < u else (u - end, x + start)
    return left, y-half, right, y+half


def _cut_boxes(child, dbu, policy):
    cut, origin, shapes = child
    lower, upper, _, size = policy.cuts[cut]
    # Each polygon is one distinct, nominal-sized parallel cut.
    cuts = []
    for polygon in shapes[cut]:
        bands = _cover(polygon)
        if len(bands) != 1 or len(bands[0][2]) != 1:
            return None
        bottom, top, ((left, right),) = bands[0]
        cuts.append((left, bottom, right, top))
    for index, box in enumerate(cuts):
        x, y, u, v = box
        if ((u-x)*dbu != size or (v-y)*dbu != size or
                any(_intersects(box, other) for other in cuts[:index])):
            return None
        for layer in (lower, upper):
            landing = _flatten(shapes[layer])
            if _cover(landing + [box]) != _cover(landing):
                return None
    return [_shift(box, origin) for box in cuts]


class _Components:
    def __init__(self):
        self.parent = []

    def add(self):
        number = len(self.parent)
        self.parent.append(number)
        return number

    def root(self, number):
        while self.parent[number] != number:
            self.parent[number] = self.parent[self.parent[number]]
            number = self.parent[number]
        return number

    def join(self, first, second):
        a, b = self.root(first), self.root(second)
        self.parent[max(a, b)] = min(a, b)


def _layout_connectivity(route, metal, children, pins, policy):
    components = _Components()
    layers = defaultdict(list)
    for layer, rings in metal.items():
        layers[layer].extend((box, components.add()) for box in _flatten(rings))
    for cut, origin, shapes in children.values():
        lower, upper, _, _ = policy.cuts[cut]
        landings = []
        for layer in (lower, upper):
            rows = [(_shift(box, origin), components.add()) for box in _flatten(shapes[layer])]
            layers[layer].extend(rows)
            landings.append(rows)
        for cut_box in _flatten(shapes[cut]):
            cut_box = _shift(cut_box, origin)
            contact = components.add()
            for rows in landings:
                for box, index in rows:
                    if _intersects(box, cut_box):
                        components.join(contact, index)
    for rows in layers.values():
        for first, second in _contacts(rows):
            components.join(first, second)
    nets_by_component, components_by_net = defaultdict(set), defaultdict(set)
    for net, layer, x, y in route.nodes.values():
        hits = {components.root(i) for box, i in layers[layer] if _contains(box, x, y)}
        if len(hits) != 1:
            return f'layout connectivity: missing conductor at a node of {net}'
        root, = hits
        nets_by_component[root].add(net)
        components_by_net[net].add(root)
    if any(len(nets) != 1 for nets in nets_by_component.values()):
        return 'layout connectivity: separate nets bridged'
    if any(len(islands) != 1 for islands in components_by_net.values()):
        return 'layout connectivity: disconnected net'
    # Each pin must attach to its own routed component. Contact between
    # two pins also joins the components they attach to.
    pin_layers = defaultdict(list)
    for name, (layer, boxes) in pins.items():
        net = route.nodes[name][0]
        touched = {components.root(index) for other, index in layers[layer]
                   if any(_intersects(box, other) for box in boxes)}
        if touched != components_by_net[net]:
            return f'endpoint mapping: pin contacts the wrong conductor at {name}'
        pin_layers[layer].extend((box, net) for box in boxes)
    if any(first != second for rows in pin_layers.values() for first, second in _contacts(rows)):
        return 'layout connectivity: separate nets bridged by pin contact'
    return None


def _route_connectivity(route):
    components = _Components()
    ids = {node: components.add() for node in route.nodes}
    for a, b, *_ in (*route.segments.values(), *route.vias.values()):
        components.join(ids[a], ids[b])
    by_net = defaultdict(set)
    for node, (net, *_) in route.nodes.items():
        by_net[net].add(components.root(ids[node]))
    return all(len(roots) == 1 for roots in by_net.values())


def _geometry(route, metal, children, pins, route_children, policy):
    shape_maps = [metal, *(shapes for _, _, shapes in children.values()),
                  *(shapes for _, _, shapes in route_children.values())]
    if (any(boxes is None for shapes in shape_maps for polygons in shapes.values() for boxes in polygons)
            or any(boxes is None for _, boxes in pins.values())):
        return 'non-Manhattan mask polygon'

    expected, spans = defaultdict(list), defaultdict(list)
    for name, (a, b, width, start, end) in route.segments.items():
        first, second = route.nodes[a], route.nodes[b]
        net, layer, x, y = first
        other, upper, u, v = second
        if net != other:
            return f'route connectivity: segment {name} bridges nets'
        if layer != upper or (x == u) == (y == v):
            return f'non-Manhattan route segment {name}'
        expected[layer].append(_segment_box(first, second, width, start, end))
        # End extensions contribute to the mask. Resistance uses the span
        # between endpoints, which may abut another span at a route split.
        spans[layer, x == u].append((_segment_box(first, second, width, 0, 0), name))
    for (layer, _), rows in spans.items():
        collision = next(_contacts(rows, intersects=_overlaps), None)
        if collision:
            first, second = collision
            return f'overlapping same-layer route segments {first} and {second} on {layer}'
    for name, (a, b) in route.vias.items():
        cut, origin, _ = route_children[name]
        net, lower, x, y = route.nodes[a]
        other, upper, u, v = route.nodes[b]
        if net != other:
            return f'route connectivity: via {name} bridges nets'
        if (x, y) != origin or (u, v) != origin or (lower, upper) != policy.cuts[cut][:2]:
            return f'via child geometry: route landing differs for {name}'
    if pins.keys() != route.pins.keys():
        return 'endpoint mapping: GDS and logical pin inventories differ'
    for name, (kind, _, _) in route.pins.items():
        _, layer, x, y = route.nodes[name]
        observed, boxes = pins[name]
        if observed != layer or not any(_contains(box, x, y) for box in boxes):
            label = 'standard-cell route pin' if kind == 'cell' else 'endpoint mapping'
            return f'{label}: wrong landing for {name}'
    if not any(kind == 'cell' for kind, _, _ in route.pins.values()):
        return 'standard-cell route pin: no qualifying endpoints'
    if not _route_connectivity(route):
        return 'route connectivity: disconnected net'
    failure = _layout_connectivity(route, metal, children, pins, policy)
    if failure:
        return failure
    if children.keys() != route_children.keys():
        return 'via child geometry: inventory differs'
    cut_layers = defaultdict(list)
    for name, child in route_children.items():
        observed = children[name]
        placed = _cut_boxes(child, route.dbu, policy)
        if (placed is None or _cut_boxes(observed, route.dbu, policy) is None or
                child[:2] != observed[:2] or
                {layer: _cover(_flatten(rings)) for layer, rings in child[2].items()} !=
                {layer: _cover(_flatten(rings)) for layer, rings in observed[2].items()}):
            return f'via child geometry: masks differ for {name}'
        cut_layers[child[0]].extend((box, name) for box in placed)
    collision = next((pair for rows in cut_layers.values() for pair in _contacts(rows)), None)
    if collision:
        first, second = collision
        return f'via child geometry: overlapping cuts in {first} and {second}'
    expected_regions = {layer: _cover(boxes) for layer, boxes in expected.items()}
    observed_regions = {layer: _cover(_flatten(rings)) for layer, rings in metal.items()}
    if expected_regions != observed_regions:
        return 'route-to-GDS metal masks differ'
    return None


def _close(measured, numerator, denominator=1, relative=RELATIVE):
    """Inclusive relative error against a rational reference, without division."""
    return abs(measured * denominator - numerator) <= numerator * relative


def _expected_r(route, children, policy, corner):
    sheet_factor, via_factor, _ = policy.factors[corner]
    resistance = defaultdict(list)
    for a, b, width, _, _ in route.segments.values():
        _, layer, x, y = route.nodes[a]
        _, _, u, v = route.nodes[b]
        length = abs(x-u) + abs(y-v)
        pair = tuple(sorted((a, b)))
        resistance[pair].append((policy.sheet[layer] * length * sheet_factor, width, 'sheet'))
    for via, (a, b) in route.vias.items():
        cut, _, shapes = children[via]
        pair = tuple(sorted((a, b)))
        resistance[pair].append((policy.cuts[cut][2] * via_factor, len(shapes[cut]), 'cut'))
    return resistance


def _cap_reference(actual, base, factor):
    return actual.keys() == base.keys() and all(_close(actual[key], value * factor) for key, value in base.items())


def _sums_by_net(route, rows):
    totals = defaultdict(Decimal)
    for key, value in rows.items():
        nets = tuple(sorted(route.nodes[node][0] for node in key))
        totals[nets] += value
    return totals


def _check_spef(route, children, policy, corner, network, flat):
    ports, nets = network
    expected_pins, expected_ports = defaultdict(dict), {}
    expected_nets = {net for net, *_ in route.nodes.values()}
    for name, (kind, direction, master) in route.pins.items():
        expected_pins[route.nodes[name][0]][name] = direction, master
        if kind == 'port':
            expected_ports[name] = direction
    if ports != expected_ports:
        return f'{corner}: SPEF port declarations differ from route'
    if nets.keys() != expected_nets or any(block.pins != expected_pins[net] for net, block in nets.items()):
        return f'{corner}: SPEF endpoint mapping differs from route'
    resistors, ground, mutual, totals = {}, {}, {}, {}
    expected_r = _expected_r(route, children, policy, corner)
    for net, block in nets.items():
        local = {name for name, node in route.nodes.items() if node[0] == net}
        foreign = any(node not in local for key in (*block.resistors, *block.ground) for node in key)
        if foreign:
            return f'{corner}: intra-master or foreign node in wire SPEF'
        for key, value in block.mutual.items():
            if (any(node not in route.nodes for node in key) or
                    {route.nodes[node][0] for node in key} <= {net} or not any(node in local for node in key)):
                return f'{corner}: intra-master or invalid coupling endpoint in wire SPEF'
            if key in mutual and mutual[key] != value:
                return f'{corner}: coupling entries disagree'
            mutual[key] = value
        resistors.update(block.resistors)
        ground.update(block.ground)
        totals[net] = sum(block.ground.values(), Decimal(0)) + sum(block.mutual.values(), Decimal(0))
    if (resistors.keys() != expected_r.keys() or
            any(len(resistors[key]) != len(rows) for key, rows in expected_r.items())):
        return f'{corner}: SPEF connectivity or intra-master resistance topology differs'
    for key, rows in expected_r.items():
        # Compare the multiset in ascending expected resistance order. Fractions
        # only determine order; the tolerance test uses exact cross products.
        for actual, (expected, divisor, kind) in zip(sorted(resistors[key]), sorted(rows, key=_resistance_order)):
            if not _close(actual, expected, divisor):
                return f'{corner}: {kind} resistance factor differs'
    factor = policy.factors[corner][2]
    if not _cap_reference(ground, route.ground, factor):
        return f'{corner}: ground capacitance factor or intra-master exclusion differs'
    if not _cap_reference(mutual, route.mutual, factor):
        return f'{corner}: coupling inventory or factor differs'
    if any(not _close(block.total, totals[net]) for net, block in nets.items()):
        return f'{corner}: SPEF reported capacitance total differs'
    if corner == 'typ':
        flat_resistors, flat_ground, flat_mutual = flat
        if resistors.keys() != flat_resistors.keys() or any(
                len(rows) != len(flat_resistors[key]) or
                any(not _close(a, b) for a, b in zip(sorted(rows), sorted(flat_resistors[key])))
                for key, rows in resistors.items()):
            return 'flat CLI mismatch: resistance'
        for label, rows, expected in (('ground C', ground, flat_ground), ('mutual C', mutual, flat_mutual)):
            actual = _sums_by_net(route, rows)
            if not _cap_reference(actual, expected, 1):
                return f'flat CLI mismatch: {label}'
    return None


def _resistance_order(row):
    return Fraction(row[0]) / row[1]


def _coupon_failure(coupons, policy):
    for corner in CORNERS:
        straight, cuts, coupling, (layers, resistance) = coupons[corner]
        sheet_factor, via_factor, cap_factor = policy.factors[corner]
        for layer, (width, extension, short, long) in straight.items():
            if not _close(long - short, policy.sheet[layer] * sheet_factor * extension, width, STRAIGHT_RELATIVE):
                return f'{corner}: straight-extension delta R out of band on {layer}'
        for cut, (count, single, parallel) in cuts.items():
            if not 0 < parallel < single:
                return f'{corner}: parallel-cut resistance did not decrease on {cut}'
            if not _close(single, policy.cuts[cut][2] * via_factor):
                return f'{corner}: single-cut resistance factor differs on {cut}'
            if not _close(parallel, single, count):
                return f'{corner}: parallel-cut resistance scaling differs on {cut}'
        short, long, shielded = coupling
        lo, hi = policy.delta_c
        if not lo * cap_factor <= long - short <= hi * cap_factor:
            return f'{corner}: coupled extension delta C out of band'
        lo, hi = policy.shield_ratio
        if not (shielded < long and lo * long <= shielded <= hi * long):
            return f'{corner}: shield did not reduce direct coupling into band'
        lo, hi = policy.transition[corner]
        if layers != policy.layers or not lo <= resistance <= hi:
            return f'{corner}: longest layer transition differs from qualification'
    return None


def verify(bundle: RoutedRcBundle) -> RoutedRcVerdict:
    """Return 0 for pass, 1 for a physical failure, or 2 for invalid evidence."""
    try:
        # The input digit/exponent, coordinate and byte limits keep arithmetic
        # within this exact precision, including sums and relative-error products.
        with localcontext(Context(prec=1024)):
            reports, spefs, policy_raw, rules, lock = _authenticate(bundle)
            policy = _policy(policy_raw, rules)
            route = _route(reports['route.json'], policy)
            metal, children, pins = _masks(reports['masks.json'], policy)
            flat = _flat(reports['flat.json'], bundle.run_id, lock)
            coupons = _coupons(reports['coupons.json'], bundle.run_id, lock, policy)
            networks = {corner: _spef(spefs[corner], corner, route.design) for corner in CORNERS}
            # Decode every polygon before considering any physical outcome.
            metal = _mask_boxes(metal)
            children = _child_boxes(children)
            route_children = _child_boxes(route.children)
            pins = {name: (layer, _rectangles(ring)) for name, (layer, ring) in pins.items()}
            failure = _geometry(route, metal, children, pins, route_children, policy)
            for corner in CORNERS:
                if not failure:
                    failure = _check_spef(route, route_children, policy, corner, networks[corner], flat)
            failure = failure or _coupon_failure(coupons, policy)
    except _Invalid as exc:
        return RoutedRcVerdict(2, str(exc))
    return RoutedRcVerdict(1, failure) if failure else RoutedRcVerdict(0, 'routed RC contract passed')
