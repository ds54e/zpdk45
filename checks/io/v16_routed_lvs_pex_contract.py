# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify normalized routed IO evidence without running an EDA tool.

The caller supplies UTF-8 JSON anchors from a trusted capture of the recipient
run, its installed kit, and its acceptance policy. Capture report hashes from the
fresh outputs of that run, independently of the submitted receipt. Rebuilding
anchors from a submission would give the submission authority over its own
identity, measurements, and limits. This module neither captures evidence nor
interprets native tool formats.

Anchors and receipt share a schema version, release, run ID, top cell, tool-lock
hash, input hashes, installed path/hash records by role, and report hash table.
Only anchors carry the acceptance policy. All six reports have a common envelope
with a version, kind, run ID, cell, native process exit code, and normalized data.
A zero native exit establishes tool completion. The report data supplies the
comparison results, including when a user-facing tool would exit with a mismatch.
Capture the source GDS digest with the DRC, LVS and PEX results, and the source
reference CDL digest with the LVS comparisons. Use the actual tool inputs for
these digests. The reference CDL must be independent of the installed IO CDL.

The PEX capture inventories GDS-derived MOS classes, resolved rail nodes and
individual wire resistors (ohms) and capacitors (farads). The deck capture reads
back the corresponding inventories after SPICE resolution and hashes the exact
SPICE input simulated by the extracted bench. Junction capacitance
is recorded separately from wire capacitance. The sensitivity capture tracks
one wire on the same layer and net in two GDS layouts, with centerline vertices
in integer nanometres. Both shifters and the active pad report both logic
states, local-rail-relative voltages, peak absolute exposure, delays, release
times and disabled current magnitude. The ring bench also observes each feed
and breaker, high-bank data and OE translation, and readback with the pad
driver disabled at every sample. The trusted policy supplies inclusive absolute
and extracted-minus-schematic bands for each metric.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from fractions import Fraction
from hashlib import sha256
import json
import re


_REPORTS = ('drc', 'lvs', 'pex', 'deck', 'schematic_sim', 'extracted_sim')
_INPUTS = ('layout_gds', 'lengthened_gds', 'reference_cdl', 'schematic_deck', 'bench')
_INSTALLED = ('drc_deck', 'mixed_lvs_deck', 'routed_lvs_setup', 'pex_rules', 'io_gds', 'io_cdl', 'models')
_SCOPE = ('schema_version', 'release', 'run_id', 'cell', 'tool_lock', 'inputs', 'installed', 'reports')
_RAILS = ('VSSC', 'VSSIO', 'VDDC', 'VDDIO')
_SHIFTERS = ('shifter_up', 'shifter_down')
_BREAKERS = ('breaker_a', 'breaker_b')
_RING_SIGNALS = ('high_bank_data', 'high_bank_oe', 'pad_readback')
_RAIL_PROBES = {f'{part}_{rail.lower()}': rail for part in ('feed', *_BREAKERS) for rail in _RAILS}
_SIGNAL_PATHS = {name: (f'{name}_input', f'{name}_output') for name in (*_SHIFTERS, *_RING_SIGNALS)}
_CONNECTIONS = ('io_well_tap', *_RAIL_PROBES, *(probe for path in _SIGNAL_PATHS.values() for probe in path))
_SHIFTER_MODELS = {f'{shifter}_io_{polarity}mos': f'{polarity}fet_thkox'
                   for shifter in _SHIFTERS for polarity in 'np'}
_MODELS = {f'{polarity}fet_{family}' for polarity in 'np' for family in ('core', 'hvt', 'thkox')}
_WIRE_GROUPS = ('internal_shifter_up', 'internal_shifter_down', 'pad_route')
_WIRE_KINDS = ('resistors', 'capacitors')
_METRICS = ('low_v', 'high_v', 'exposure_v', 'rise_s', 'fall_s', 'dc_low_v', 'dc_high_v')
_RELEASE_METRICS = ('off_current_a', 'release_to_low_s', 'release_to_high_s')
_BLOCK_METRICS = {
    **dict.fromkeys((*_SHIFTERS, 'active_pad'), (*_METRICS, *_RELEASE_METRICS)),
    **dict.fromkeys(_RING_SIGNALS, _METRICS),
    'ring': (*(f'feed_{rail.lower()}_v' for rail in _RAILS), *(f'{name}_leakage_a' for name in _BREAKERS)),
}
_SENSITIVITY = ('resistance_ratio', 'capacitance_ratio')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_TOKEN = re.compile(r'[A-Za-z0-9_$][A-Za-z0-9_.$:/!+\[\]-]{0,127}')
_PATH_PART = re.compile(r'[A-Za-z0-9_.+-]{1,128}')
_MAX_JSON_BYTES = 8 << 20
_MAX_JSON_DEPTH = 32


@dataclass(frozen=True, slots=True)
class RoutedIoBundle:
    """Trusted recipient anchors, submitted receipt, and named report bytes."""

    anchors: bytes
    receipt: bytes
    reports: dict[str, bytes]


@dataclass(frozen=True, slots=True)
class RoutedIoVerdict:
    """Status 0 passes, status 1 fails a check, and status 2 refuses the evidence."""

    status: int
    diagnostics: tuple[str, ...]


class _Invalid(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise _Invalid(message)


def _json_depth(text, label):
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
            _require(depth <= _MAX_JSON_DEPTH, f'{label}: JSON nesting too deep')
        elif char in ']}':
            depth -= 1
            _require(depth >= 0, f'{label}: malformed JSON')
    _require(not quoted and depth == 0, f'{label}: malformed JSON')


def _read_json(raw, label):
    _require(type(raw) is bytes and bool(raw), f'{label}: expected nonempty JSON bytes')
    _require(len(raw) <= _MAX_JSON_BYTES, f'{label}: JSON exceeds byte limit')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise _Invalid(f'{label}: expected UTF-8') from None
    _json_depth(text, label)

    def pairs(items):
        result = {}
        for key, value in items:
            _require(key not in result, f'{label}: duplicate JSON key')
            result[key] = value
        return result

    def integer(token):
        _require(len(token.removeprefix('-')) <= 18, f'{label}: oversized JSON integer')
        return int(token)

    def decimal(token):
        _require(len(token) <= 64, f'{label}: oversized JSON number')
        value = Decimal(token)
        _require(value.is_finite() and abs(value.as_tuple().exponent) <= 300,
                 f'{label}: JSON number exponent out of range')
        return value

    def constant(_token):
        raise _Invalid(f'{label}: non-finite JSON number')

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_int=integer,
                          parse_float=decimal, parse_constant=constant)
    except (json.JSONDecodeError, DecimalException):
        raise _Invalid(f'{label}: malformed JSON') from None


def _fields(value, names, label):
    _require(type(value) is dict and all(type(name) is str for name in value) and value.keys() == set(names),
             f'{label}: wrong fields')
    return value


def _token(value, label):
    _require(type(value) is str and _TOKEN.fullmatch(value), f'{label}: invalid token')
    return value


def _namespace(names, label):
    folded = set()
    for name in names:
        _token(name, label)
        lower = name.lower()
        _require(lower not in folded, f'{label}: case-colliding tokens')
        folded.add(lower)
    return set(names)


def _array(value, label, *, length=None, minimum=1):
    _require(type(value) is list and (len(value) == length if length is not None else len(value) >= minimum),
             f'{label}: invalid array')
    return value


def _mapping(value, label):
    _require(type(value) is dict and bool(value), f'{label}: expected nonempty object')
    _namespace(value, label)
    return value


def _hash(value, label):
    _require(type(value) is str and _DIGEST.fullmatch(value), f'{label}: invalid SHA-256')
    return value


def _integer(value, label, minimum=None):
    _require(type(value) is int and (minimum is None or value >= minimum), f'{label}: expected integer')
    return value


def _number(value, label, *, nonnegative=False):
    _require(type(value) in (int, Decimal) and (not nonnegative or value >= 0),
             f'{label}: expected {"nonnegative " if nonnegative else ""}number')
    # JSON decoding bounds magnitudes and exponents. Fractions preserve exact
    # decimal differences and ratios regardless of the caller's Decimal context.
    return Fraction(value)


def _boolean(value, label):
    _require(type(value) is bool, f'{label}: expected boolean')
    return value


def _band(value, label):
    low, high = (_number(item, label) for item in _array(value, label, length=2))
    _require(low <= high, f'{label}: inverted interval')
    return low, high


def _within(value, band):
    low, high = band
    return low <= value <= high


def _installed(value, label):
    files = {}
    spellings = {}
    roles = {}
    for role, entries in _fields(value, _INSTALLED, label).items():
        paths = {}
        for entry in _array(entries, f'{label} {role}'):
            _fields(entry, ('path', 'sha256'), f'{label} {role}')
            path = entry['path']
            _require(type(path) is str and 0 < len(path) <= 512, f'{label}: invalid relative path')
            parts = path.split('/')
            _require(all(_PATH_PART.fullmatch(part) and part not in ('.', '..') for part in parts),
                     f'{label}: invalid relative path')
            for end in range(1, len(parts) + 1):
                prefix = '/'.join(parts[:end])
                _require(spellings.setdefault(prefix.lower(), prefix) == prefix,
                         f'{label}: case-colliding installed paths')
            digest = _hash(entry['sha256'], f'{label} {role}')
            _require(path not in files or files[path] == digest, f'{label}: conflicting installed-path digests')
            _require(path not in paths, f'{label}: duplicate path within role')
            paths[path] = files[path] = digest
        roles[role] = paths

    for path in files:
        _require(not any(path[:i] in files for i, char in enumerate(path) if char == '/'),
                 f'{label}: ancestor/descendant path collision')
    return roles


def _scope(doc, fields, label):
    _fields(doc, fields, label)
    _require(type(doc['schema_version']) is int and doc['schema_version'] == 1, f'{label}: wrong schema version')
    _require(doc['release'] == '1.6', f'{label}: wrong kit release')
    _token(doc['run_id'], f'{label} run ID')
    _token(doc['cell'], f'{label} top cell')
    _hash(doc['tool_lock'], f'{label} tool lock')
    for field, keys in (('inputs', _INPUTS), ('reports', _REPORTS)):
        for name, digest in _fields(doc[field], keys, f'{label} {field}').items():
            _hash(digest, f'{label} {name}')
    _require(doc['inputs']['layout_gds'] != doc['inputs']['lengthened_gds'],
             f'{label}: nominal and lengthened GDS are identical')
    installed = _installed(doc['installed'], f'{label} installed views')
    _require(doc['inputs']['reference_cdl'] not in installed['io_cdl'].values(),
             f'{label}: reference CDL duplicates an installed IO CDL')
    return installed


def _logic(value, label, *, length=None):
    readings = _array(value, label, length=length, minimum=2)
    for reading in readings:
        _require(type(reading) is int and reading in (0, 1), f'{label}: expected logic bits')
    return readings


def _policy(doc):
    _fields(doc, ('drc_rules', 'sensitivity', 'simulation'), 'acceptance policy')
    rules = _mapping(doc['drc_rules'], 'DRC rule policy')
    for severity in rules.values():
        _require(severity in ('error', 'warning'), 'DRC rule policy: invalid severity')
    _require('error' in rules.values(), 'DRC rule policy: missing error rules')
    sensitivity = {name: _band(value, f'{name} sensitivity band')
                   for name, value in _fields(doc['sensitivity'], _SENSITIVITY, 'sensitivity policy').items()}
    simulation = {}
    for name, channels in _fields(doc['simulation'], _BLOCK_METRICS, 'simulation policy').items():
        _fields(channels, ('metrics',) if name == 'ring' else ('logic', 'metrics'), f'{name} policy')
        logic = None
        if name != 'ring':
            logic = _logic(channels['logic'], f'{name} policy logic')
            _require(set(logic) == {0, 1}, f'{name} policy: both logic states required')
        limits = {}
        for channel, bands in _fields(channels['metrics'], _BLOCK_METRICS[name], f'{name} metric policy').items():
            label = f'{name} {channel} policy'
            _fields(bands, ('absolute', 'delta'), label)
            limits[channel] = (_band(bands['absolute'], f'{label} absolute'), _band(bands['delta'], f'{label} delta'))
        simulation[name] = logic, limits
    return rules, sensitivity, simulation


def _reports(bundle):
    anchors = _read_json(bundle.anchors, 'recipient anchors')
    installed = _scope(anchors, (*_SCOPE, 'policy'), 'recipient anchors')
    receipt = _read_json(bundle.receipt, 'receipt')
    submitted = _scope(receipt, _SCOPE, 'receipt')
    _require(receipt['tool_lock'] == anchors['tool_lock'], 'receipt: wrong tool lock')
    _require(all(receipt[name] == anchors[name] for name in ('run_id', 'cell', 'inputs')),
             'receipt: recipient run or inputs differ')
    _require(installed == submitted, 'receipt: installed views differ from recipient')
    _fields(bundle.reports, _REPORTS, 'reports')
    reports = {}
    for name in _REPORTS:
        raw = bundle.reports[name]
        report = _read_json(raw, name)
        _fields(report, ('schema_version', 'kind', 'run_id', 'cell', 'exit_code', 'data'), name)
        _require(type(report['schema_version']) is int and report['schema_version'] == 1,
                 f'{name}: wrong schema version')
        _require(report['kind'] == name, f'{name}: wrong report kind')
        _require(report['run_id'] == anchors['run_id'] and report['cell'] == anchors['cell'],
                 f'{name}: report belongs to another run or cell')
        digest = sha256(raw).hexdigest()
        _require(digest == receipt['reports'][name], f'{name}: report digest differs from receipt')
        _require(digest == anchors['reports'][name], f'{name}: report differs from recipient anchor')
        code = _integer(report['exit_code'], f'{name} exit code')
        _require(code == 0, f'{name}: nonzero tool exit code')
        reports[name] = report['data']
    return anchors, reports


def _check_drc(doc, layout_gds, rules, failures):
    _fields(doc, ('gds_sha256', 'counts'), 'DRC report')
    _require(_hash(doc['gds_sha256'], 'DRC layout GDS') == layout_gds, 'DRC report: foreign layout GDS')
    for name, count in _fields(doc['counts'], rules, 'DRC rule counts').items():
        if _integer(count, 'DRC rule count', minimum=0) and rules[name] == 'error':
            failures.append(f'DRC violation: {name}')


def _lvs_pairs(value, required, allowed, label):
    rows = _mapping(value, label)
    _require(rows.keys() >= set(required), f'{label}: missing required probes')
    for name, sides in rows.items():
        layout, reference = _array(sides, f'{label} {name}', length=2)
        _require((layout is not None or reference is not None)
                 and all(item is None or (type(item) is str and item in allowed) for item in sides),
                 f'{label} {name}: unknown or missing on both sides')
    return rows


def _shared_net(first, second):
    return any(net is not None and net == other for net, other in zip(first, second, strict=True))


def _check_lvs(doc, inputs, failures):
    _fields(doc, ('gds_sha256', 'reference_sha256', 'cdl_nets', 'mixed', 'routed'), 'LVS report')
    _require(_hash(doc['gds_sha256'], 'LVS layout GDS') == inputs['layout_gds'], 'LVS report: foreign layout GDS')
    _require(_hash(doc['reference_sha256'], 'LVS reference CDL') == inputs['reference_cdl'],
             'LVS report: foreign reference CDL')
    nets = _namespace(_array(doc['cdl_nets'], 'CDL nets'), 'CDL nets')
    _require(nets >= set(_RAILS), 'CDL nets: missing supply rails')
    reference_spellings = {net.lower(): net for net in nets}
    reference_connections = {}
    reference_devices = {}
    for mode in ('mixed', 'routed'):
        label = f'{mode} LVS'
        compare = _fields(doc[mode], ('matched', 'layout_nets', 'connections', 'devices'), label)
        matched = _boolean(compare['matched'], f'{label} match')
        drawn = _namespace(_array(compare['layout_nets'], f'{label} layout nets'), f'{label} layout nets')
        _require(all(reference_spellings.get(net.lower(), net) == net for net in drawn),
                 f'{label}: layout/reference net names differ only in case')
        connections = _lvs_pairs(compare['connections'], _CONNECTIONS, nets | drawn, f'{label} connections')
        devices = _lvs_pairs(compare['devices'], _SHIFTER_MODELS, _MODELS, f'{label} devices')
        prior = len(failures)
        for name, (layout, reference) in connections.items():
            _require((layout is None or layout in drawn) and (reference is None or reference in nets),
                     f'{label} {name}: net absent from its comparison side')
            _require(reference_connections.setdefault(name, reference) == reference,
                     f'LVS reference connectivity differs between modes: {name}')
            if layout != reference or (name in _RAIL_PROBES and layout != _RAIL_PROBES[name]):
                failures.append(f'{label} connectivity mismatch: {name}')
        for name, (source, destination) in _SIGNAL_PATHS.items():
            if _shared_net(connections[source], connections[destination]):
                failures.append(f'{label} shorted signal path: {name}')
        for data, oe in zip(_SIGNAL_PATHS['high_bank_data'], _SIGNAL_PATHS['high_bank_oe'], strict=True):
            if _shared_net(connections[data], connections[oe]):
                failures.append(f'{label} high-bank data/OE short: {data}, {oe}')
        for name, (layout, reference) in devices.items():
            _require(reference_devices.setdefault(name, reference) == reference,
                     f'LVS reference device class differs between modes: {name}')
            if layout != reference or (name in _SHIFTER_MODELS and layout != _SHIFTER_MODELS[name]):
                failures.append(f'{label} device mismatch: {name}')
        if not matched and len(failures) == prior:
            failures.append(f'{label} comparison mismatch')


def _rails(value, nets, label):
    _fields(value, _RAILS, label)
    nodes = tuple(_token(value[rail], label) for rail in _RAILS)
    _require(all(node in nets for node in nodes), f'{label}: undeclared rail node')
    _require(nodes[0] != nodes[1], f'{label}: global VSSC/VSSIO alias')
    _require(len(set(nodes)) == len(_RAILS), f'{label}: aliased supply rails')
    return nodes


def _models(value, label):
    models = _mapping(value, label)
    _require(models.keys() >= _SHIFTER_MODELS.keys(), f'{label}: missing shifter models')
    for model in models.values():
        _require(type(model) is str and model in _MODELS, f'{label}: unknown MOS class')
    return models


def _inventory(doc, label):
    nets = _namespace(_array(doc['nets'], f'{label} nets'), f'{label} nets')
    rails = _rails(doc['rails'], nets, f'{label} rails')
    models = _models(doc['models'], f'{label} models')
    inventory = {}
    for kind, parts in _fields(doc['wire'], _WIRE_KINDS, f'{label} wire inventory').items():
        _require(type(parts) is dict, f'{label} {kind}: expected object')
        _namespace(parts, f'{label} {kind}')
        inventory[kind] = {}
        for name, row in parts.items():
            part = f'{label} {kind} {name}'
            _fields(row, ('group', 'nodes', 'value'), part)
            group = row['group']
            _require(group in _WIRE_GROUPS, f'{part}: unknown wire group')
            nodes = tuple(_token(node, part) for node in _array(row['nodes'], part, length=2))
            _require(nodes[0] != nodes[1] and all(node in nets for node in nodes), f'{part}: invalid endpoints')
            inventory[kind][name] = group, tuple(sorted(nodes)), _number(row['value'], part, nonnegative=True)
    return rails, models, inventory


def _resistor_components(branches):
    neighbors = defaultdict(list)
    for left, right in branches:
        neighbors[left].append(right)
        neighbors[right].append(left)
    components = {}
    for node in neighbors:
        if node in components:
            continue
        components[node] = node
        pending = [node]
        while pending:
            for neighbor in neighbors[pending.pop()]:
                if neighbor not in components:
                    components[neighbor] = node
                    pending.append(neighbor)
    return components


def _check_wire_shorts(rails, resistors):
    branches = resistors.values()
    shorts = _resistor_components(nodes for _, nodes, value in branches if value == 0)
    rail_components = [shorts.get(rail, rail) for rail in rails]
    _require(rail_components[0] != rail_components[1], 'PEX: zero-ohm VSSC/VSSIO bridge')
    _require(len(set(rail_components)) == len(_RAILS), 'PEX: zero-ohm supply rail bridge')
    if shorts:
        positive = _resistor_components(nodes for _, nodes, value in branches if value > 0)
        all_components = _resistor_components(nodes for _, nodes, _ in branches)
        node_count = len(all_components)
        # Count missing nodes as isolated components in each subgraph.
        cc_pos = len(set(positive.values())) + node_count - len(positive)
        cc_zero = len(set(shorts.values())) + node_count - len(shorts)
        cc_all = len(set(all_components.values()))
        # Each node links its positive and zero components. A cycle among
        # those links means a zero-ohm shunt crosses positive wire.
        _require(node_count + cc_all <= cc_pos + cc_zero, 'PEX: zero-ohm shunt across extracted wire')


def _crosses_or_retraces(intervals, turns):
    # Count each perpendicular intersection with a sweep over x. A simple
    # path has exactly one intersection per turn and no collinear overlap.
    start, query, end = range(3)
    events = []
    levels = []
    for (axis, fixed), spans in intervals.items():
        spans.sort()
        for (_, high, first), (low, _, second) in zip(spans, spans[1:]):
            if low < high or (low == high and abs(first - second) != 1):
                return True
        if axis == 'x':
            levels.append(fixed)
            for low, high, _ in spans:
                events.extend(((low, start, fixed, fixed), (high, end, fixed, fixed)))
        else:
            events.extend((fixed, query, low, high) for low, high, _ in spans)

    if not turns:
        return False
    levels.sort()
    # A Fenwick tree counts active horizontal spans by y coordinate.
    active = [0] * (len(levels) + 1)

    def prefix(index):
        total = 0
        while index:
            total += active[index]
            index -= index & -index
        return total

    events.sort()
    for _, event, low, high in events:
        index = bisect_left(levels, low)
        if event == query:
            turns -= prefix(bisect_right(levels, high)) - prefix(index)
            if turns < 0:
                return True
        else:
            step = 1 if event == start else -1
            index += 1
            while index < len(active):
                active[index] += step
                index += index & -index
    return False


def _route(doc, digest, label):
    _fields(doc, ('gds_sha256', 'net', 'layer', 'vertices_nm', 'resistance_ohm', 'capacitance_f'), label)
    _require(_hash(doc['gds_sha256'], label) == digest, f'{label}: foreign extraction layout')
    net = _token(doc['net'], f'{label} net')
    layer = _token(doc['layer'], f'{label} layer')
    points = [tuple(_integer(coord, f'{label} vertex') for coord in _array(point, f'{label} vertex', length=2))
              for point in _array(doc['vertices_nm'], f'{label} vertices', minimum=2)]
    intervals = defaultdict(list)
    length = 0
    turns = 0
    previous_axis = None
    for index, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:])):
        _require((x1 == x2) != (y1 == y2), f'{label}: expected nonzero Manhattan segment')
        axis, fixed, a, b = ('x', y1, x1, x2) if y1 == y2 else ('y', x1, y1, y2)
        low, high = sorted((a, b))
        intervals[axis, fixed].append((low, high, index))
        length += high - low
        turns += previous_axis is not None and previous_axis != axis
        previous_axis = axis
    rc = tuple(_number(doc[key], f'{label} {key}', nonnegative=True) for key in ('resistance_ohm', 'capacitance_f'))
    return (net, layer, frozenset((points[0], points[-1]))), length, _crosses_or_retraces(intervals, turns), rc


def _check_sensitivity(doc, inputs, nets, bands, failures):
    _fields(doc, ('nominal', 'lengthened'), 'wire sensitivity')
    baseline, base_length, base_retrace, base_rc = _route(doc['nominal'], inputs['layout_gds'], 'nominal wire')
    variant, length, retrace, rc = _route(doc['lengthened'], inputs['lengthened_gds'], 'lengthened wire')
    base_endpoints, endpoints = baseline[2], variant[2]
    closed = min(len(base_endpoints), len(endpoints)) == 1
    # A closed route that returns to a common endpoint is a geometry failure.
    same_endpoints = base_endpoints == endpoints or (closed and bool(base_endpoints & endpoints))
    _require(baseline[:2] == variant[:2] and same_endpoints, 'wire sensitivity: net, layer or endpoints differ')
    _require(baseline[0] in nets, 'wire sensitivity: net absent from PEX')
    if closed or base_retrace or retrace:
        failures.append('wire sensitivity: retraced same-layer metal')
    if length <= base_length:
        failures.append('wire sensitivity: route did not lengthen')
    for channel, base, changed in zip(_SENSITIVITY, base_rc, rc, strict=True):
        if base <= 0 or changed <= 0 or not _within(changed / base, bands[channel]):
            failures.append(f'wire sensitivity: {channel} outside band')


def _check_extraction(pex, deck, anchors, bands, failures):
    fields = ('nets', 'rails', 'models', 'wire')
    _fields(pex, (*fields, 'source', 'gds_sha256', 'sensitivity'), 'PEX report')
    _fields(deck, (*fields, 'pex_sha256', 'spice_sha256', 'model_policy', 'wire_policy', 'junctions'),
            'extracted deck')
    _require(pex['source'] == 'gds-only', 'PEX report: extraction must be GDS-only')
    _require(_hash(pex['gds_sha256'], 'PEX layout GDS') == anchors['inputs']['layout_gds'],
             'PEX report: foreign layout GDS')
    _require(_hash(deck['pex_sha256'], 'extracted deck PEX source') == anchors['reports']['pex'],
             'extracted deck: foreign PEX source')
    spice = _hash(deck['spice_sha256'], 'extracted deck SPICE input')
    _require(spice != anchors['inputs']['schematic_deck'], 'extracted deck: same SPICE input as schematic')
    _require(deck['model_policy'] == 'from-layout', 'extracted deck: forced core model or unsupported model policy')
    _require(deck['wire_policy'] == 'extracted', 'extracted deck: ideal wire or unsupported wire policy')
    rails, models, wires = _inventory(pex, 'PEX')
    deck_rails, deck_models, deck_wires = _inventory(deck, 'SPICE')
    _require(rails == deck_rails, 'extracted deck: rail nodes differ from PEX')
    _require(models == deck_models, 'extracted deck: forced core model or MOS classes differ from PEX')
    for kind in _WIRE_KINDS:
        _require(wires[kind].keys() <= deck_wires[kind].keys(), f'extracted deck: removed wire {kind}')
        _require(wires[kind] == deck_wires[kind], f'extracted deck: wire {kind} differ from PEX')
        for group in _WIRE_GROUPS:
            if not any(tag == group and value > 0 for tag, _, value in wires[kind].values()):
                failures.append(f'PEX: zero {group} wire {kind}')
    _check_wire_shorts(rails, wires['resistors'])
    for name, model in _SHIFTER_MODELS.items():
        if models[name] != model:
            failures.append(f'PEX device mismatch: {name}')
    junctions = _fields(deck['junctions'], ('device_model', 'explicit'), 'junction capacitance')
    model = _boolean(junctions['device_model'], 'junction capacitance device model')
    explicit = _boolean(junctions['explicit'], 'explicit junction capacitance')
    _require(model or explicit, 'extracted deck: missing junction capacitance')
    if model and explicit:
        failures.append('extracted deck: junction-capacitance double counting')
    _check_sensitivity(pex['sensitivity'], anchors['inputs'], set(pex['nets']), bands, failures)


def _simulation(doc, label, bench, deck, policy):
    _fields(doc, ('bench_sha256', 'deck_sha256', 'blocks'), label)
    _require(_hash(doc['bench_sha256'], f'{label} bench') == bench, f'{label}: foreign simulation bench')
    _require(_hash(doc['deck_sha256'], f'{label} deck') == deck, f'{label}: foreign simulation deck')
    readings = {}
    for block, row in _fields(doc['blocks'], policy, f'{label} blocks').items():
        expected, channels = policy[block]
        fields = ('metrics',) if expected is None else ('metrics', 'logic')
        if block == 'pad_readback':
            fields = (*fields, 'drive_enabled')
        _fields(row, fields, f'{label} {block}')
        logic = None if expected is None else _logic(row['logic'], f'{label} {block} logic', length=len(expected))
        drive_enabled = []
        if block == 'pad_readback':
            state_label = f'{label} {block} drive_enabled'
            drive_enabled = [_boolean(value, state_label)
                             for value in _array(row['drive_enabled'], state_label, length=len(logic))]
        metrics = {key: _number(value, f'{label} {block} {key}')
                   for key, value in _fields(row['metrics'], channels, f'{label} {block} metrics').items()}
        readings[block] = logic, metrics, any(drive_enabled)
    return readings


def _check_simulation(reports, anchors, policy, failures):
    inputs = anchors['inputs']
    schematic = _simulation(reports['schematic_sim'], 'schematic simulation',
                            inputs['bench'], inputs['schematic_deck'], policy)
    extracted = _simulation(reports['extracted_sim'], 'extracted simulation',
                            inputs['bench'], reports['deck']['spice_sha256'], policy)
    for block, (expected, channels) in policy.items():
        before_logic, before, before_driving = schematic[block]
        after_logic, after, after_driving = extracted[block]
        if before_logic != expected or after_logic != expected:
            failures.append(f'{block} function mismatch')
        if before_driving or after_driving:
            failures.append(f'{block}: pad driver enabled during readback')
        for name, (absolute, delta) in channels.items():
            if not (_within(before[name], absolute) and _within(after[name], absolute)
                    and _within(after[name] - before[name], delta)):
                failures.append(f'{block} {name} outside band')


def verify(bundle: RoutedIoBundle) -> RoutedIoVerdict:
    """Refuse invalid evidence before returning any physical or electrical findings."""
    try:
        _require(type(bundle) is RoutedIoBundle, 'bundle: expected RoutedIoBundle')
        _require(all(hasattr(bundle, name) for name in ('anchors', 'receipt', 'reports')),
                 'bundle: uninitialized RoutedIoBundle')
        anchors, reports = _reports(bundle)
        rules, sensitivity, simulation = _policy(anchors['policy'])
        failures = []
        _check_drc(reports['drc'], anchors['inputs']['layout_gds'], rules, failures)
        _check_lvs(reports['lvs'], anchors['inputs'], failures)
        _check_extraction(reports['pex'], reports['deck'], anchors, sensitivity, failures)
        _check_simulation(reports, anchors, simulation, failures)
    except _Invalid as error:
        return RoutedIoVerdict(2, (str(error),))
    except Exception:
        # Keep the public evidence boundary exception-free, including malformed
        # in-memory objects. Do not interpolate an untrusted object into a message.
        return RoutedIoVerdict(2, ('malformed routed IO bundle',))
    if failures:
        return RoutedIoVerdict(1, tuple(failures))
    return RoutedIoVerdict(0, ('routed IO contract satisfied',))
