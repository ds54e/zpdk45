# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify normalized, independently anchored evidence for the 1.6 IO release.

The caller supplies the trusted characterization and view plan, independently
observed installation manifests, and report digests captured for the recipient
run. A report receipt is supplied by the producer. The caller must obtain the
anchors independently of the receipts being checked. This module reads JSON
observations from collectors, including Liberty readback and installed-view
observations. It does not run tools or parse native EDA files.

Quantities in the plan and measurements are ps, fF, V and degrees C. Liberty
table observations retain their declared units and original numeric values.
Table matrices are indexed by input slew row, then output load column.

Each report has a kind, run_id, tool_lock_sha256, plan_sha256, kit_sha256,
and data. These digests cover the exact bytes supplied in the anchors.
Timing observations are rows ordered by corner, cell, source, target, timing
type, metric, slew, load, and value (or a refusal boolean). The STA BIDIR and
Verilog logic vectors record four-state inputs and outputs. Installed paths
are relative to the kit root, with one SHA-256 digest per path per selection.
LEF and GDS readbacks carry explicit terminal order alongside geometry maps.
GDS net groups follow the reference group order, with unordered labels within
each group.
"""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
import re


RELEASE = '1.6'
OWNED_VIEW_DIR = 'libs.ref/zpdk45_io_v16'
REPORT_NAMES = ('liberty', 'extracted', 'sta', 'cross_view', 'release_selection')
VIEW_NAMES = frozenset(('xschem', 'lef', 'gds', 'cdl'))
METRICS = ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition')
ACTIVE_PINS = {
    'up': {'A': 'input', 'Y': 'output'},
    'down': {'A': 'input', 'Y': 'output'},
    'input': {'PAD': 'input', 'Y': 'output'},
    'output': {'A': 'input', 'PAD': 'output'},
    'bidir': {'PAD': 'inout', 'A': 'input', 'OE': 'input', 'Y': 'output'},
}
PAD_SHIFTERS = {'input': ('down',), 'output': ('up',), 'bidir': ('up', 'down')}
ARC_CONTRACT = {
    'up': (('A', 'Y', 'combinational', '', 'positive_unate'),),
    'down': (('A', 'Y', 'combinational', '', 'positive_unate'),),
    'input': (('PAD', 'Y', 'combinational', '', 'positive_unate'),),
    'output': (('A', 'PAD', 'combinational', '', 'positive_unate'),),
    'bidir': (
        ('PAD', 'Y', 'combinational', '', 'positive_unate'),
        ('A', 'PAD', 'combinational', 'OE', 'positive_unate'),
        ('OE', 'PAD', 'three_state_enable', 'OE', 'positive_unate'),
        ('OE', 'PAD', 'three_state_disable', '!OE', 'negative_unate'),
    ),
}
FUNCTIONS = {
    'up': {'Y': 'A'}, 'down': {'Y': 'A'}, 'input': {'Y': 'PAD'},
    'output': {'PAD': 'A'}, 'bidir': {'PAD': 'A', 'Y': 'PAD'},
}
TIME_PS = {'ps': 1, 'ns': 1000}
LOAD_FF = {'ff': 1, 'pf': 1000}
THRESHOLDS = tuple(f'{kind}_{edge}' for kind in ('input', 'output', 'lower', 'upper') for edge in ('rise', 'fall'))
_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.$:+!-]{0,127}')
_PATH = re.compile(r'[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_VERSION = re.compile(r'[1-9][0-9]{0,2}\.(?:0|[1-9][0-9]{0,2})')
_JSON_STRUCTURE = re.compile(r'["\\{}\[\]]')
_MAX_JSON_BYTES = 32 * 1024 * 1024
_MAX_DEPTH = 48
_MAX_NUMBER_CHARS = 128
_MAX_EXPONENT = 128


@dataclass(frozen=True, slots=True)
class IoLibertyReleaseAnchors:
    """Trusted run ID, tool-lock digest, plan and manifest JSON, and report digests."""

    run_id: str
    tool_lock_sha256: str
    plan: bytes
    installed: bytes
    report_sha256: dict[str, str]


@dataclass(frozen=True, slots=True)
class IoLibertyReportReceipt:
    """Producer receipt for the exact UTF-8 report bytes."""

    payload: bytes
    sha256: str
    tool_lock_sha256: str
    exit_code: int


@dataclass(frozen=True, slots=True)
class IoLibertyReleaseBundle:
    anchors: IoLibertyReleaseAnchors
    reports: dict[str, IoLibertyReportReceipt]


@dataclass(frozen=True, slots=True)
class IoLibertyReleaseVerdict:
    status: int
    diagnostic: str


class _Invalid(ValueError):
    pass


class _Failed(ValueError):
    pass


def _require(condition, label, message):
    if not condition:
        raise _Invalid(f'{label}: {message}')


def _check(condition, message):
    if not condition:
        raise _Failed(message)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Invalid('duplicate JSON key')
        result[key] = value
    return result


def _json_int(value):
    if len(value) > _MAX_NUMBER_CHARS:
        raise _Invalid('oversized JSON integer')
    return int(value)


def _json_decimal(value):
    if len(value) > _MAX_NUMBER_CHARS:
        raise _Invalid('oversized JSON decimal')
    number = Decimal(value)
    if abs(number.as_tuple().exponent) > _MAX_EXPONENT:
        raise _Invalid('JSON decimal exponent out of range')
    return Fraction(number)


def _json_constant(_value):
    raise _Invalid('non-finite JSON number')


def _decode(payload, label):
    _require(type(payload) is bytes, label, 'expected report or anchor bytes')
    _require(0 < len(payload) <= _MAX_JSON_BYTES, label, 'empty or oversized payload')
    try:
        text = payload.decode('utf-8')
    except UnicodeDecodeError:
        raise _Invalid(f'{label}: non-UTF-8 JSON') from None
    _require(bool(text.strip()), label, 'empty report or anchor')
    # Scan only structural characters. An escape masks the following character
    # in a string. The JSON decoder checks whether the escape itself is legal.
    depth, escaped, quoted = 0, -1, False
    for match in _JSON_STRUCTURE.finditer(text):
        token = match[0]
        if quoted:
            if match.start() != escaped:
                if token == '"':
                    quoted = False
                elif token == '\\':
                    escaped = match.end()
        elif token == '"':
            quoted = True
        elif token in '[{':
            depth += 1
            _require(depth <= _MAX_DEPTH, label, 'excessive JSON depth')
        elif token in ']}':
            depth -= 1
            _require(depth >= 0, label, 'malformed JSON')
    _require(not quoted, label, 'unterminated JSON string')
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_int=_json_int,
                          parse_float=_json_decimal, parse_constant=_json_constant)
    except (json.JSONDecodeError, _Invalid) as exc:
        message = str(exc) if isinstance(exc, _Invalid) else 'malformed JSON'
        raise _Invalid(f'{label}: {message}') from None


def _mapping(value, label):
    _require(type(value) is dict and all(type(key) is str for key in value), label, 'expected an object')
    return value


def _fields(value, label, fields):
    _require(_mapping(value, label).keys() == fields, label, 'wrong fields')
    return value


def _text(value, label, *, empty=False):
    _require(type(value) is str and len(value) <= 256 and (empty or bool(value))
             and value == value.strip() and (not value or value.isprintable()), label, 'invalid text')
    return value


def _expression(value, label):
    return _text(value, label, empty=True)


def _name(value, label):
    _require(type(value) is str and _NAME.fullmatch(value), label, 'invalid token (including whitespace)')
    return value


def _path(value, label):
    _require(type(value) is str and len(value) <= 1024 and _PATH.fullmatch(value)
             and not {'.', '..'}.intersection(value.split('/')), label, 'invalid installed path')
    return value


def _digest(value, label):
    _require(type(value) is str and _SHA256.fullmatch(value), label, 'invalid SHA-256 digest')
    return value


def _version(value, label):
    _require(type(value) is str and _VERSION.fullmatch(value), label, 'invalid release version')
    return value


def _integer(value, label):
    _require(type(value) is int and value.bit_length() <= 432, label, 'expected a bounded integer')
    return value


def _number(value, label):
    _require(type(value) in (int, Fraction), label, 'expected a finite decimal number')
    return value


def _boolean(value, label):
    _require(type(value) is bool, label, 'expected a boolean')
    return value


def _nullable(read):
    def nullable(value, label):
        return None if value is None else read(value, label)
    return nullable


def _sequence(value, label):
    _require(type(value) is list, label, 'expected an array')
    return value


def _array(read):
    def array(value, label):
        return tuple(read(item, label) for item in _sequence(value, label))
    return array


def _tuple(*readers):
    def row(value, label):
        _require(len(_sequence(value, label)) == len(readers), label, 'wrong row width')
        return tuple(read(item, label) for read, item in zip(readers, value, strict=True))
    return row


def _record(**readers):
    def record(value, label):
        _fields(value, label, readers.keys())
        return {key: read(value[key], f'{label}.{key}') for key, read in readers.items()}
    return record


def _map(read, key_reader=_name):
    def mapping(value, label):
        return {key_reader(key, label): read(item, label) for key, item in _mapping(value, label).items()}
    return mapping


def _indexed(read, key_size):
    def indexed(value, label):
        rows = {}
        for row in _array(read)(value, label):
            key = row[:key_size]
            _require(key not in rows, label, 'duplicate observation')
            rows[key] = row[key_size]
        return rows
    return indexed


def _manifest(value, label):
    entries = {}
    for path, digest in _array(_tuple(_path, _digest))(value, label):
        if path in entries:
            _require(entries[path] == digest, label, 'conflicting installed-path digests')
            raise _Invalid(f'{label}: duplicate installed path')
        entries[path] = digest
    _check_path_tree(entries, label)
    return entries


def _check_path_tree(paths, label):
    for path in paths:
        parent = path.rpartition('/')[0]
        while parent:
            _require(parent not in paths, label, 'ancestor/descendant installed path collision')
            parent = parent.rpartition('/')[0]


def _namespace(tokens, label):
    spellings = {}
    for token in tokens:
        folded = token.lower()
        _require(spellings.setdefault(folded, token) == token, label, 'case-colliding SPICE rail/CDL tokens')


def _unique(items, label):
    _require(len(set(items)) == len(items), label, 'duplicate item')


def _increasing(points):
    return len(points) >= 2 and 0 < points[0] and all(a < b for a, b in zip(points, points[1:]))


def _unit(supported):
    def unit(value, label):
        value = _text(value, label)
        _require(value in supported, label, 'unsupported Liberty units')
        return value
    return unit


_time_unit = _unit(TIME_PS)
_load_unit = _unit(LOAD_FF)
_units = _record(time=_time_unit, capacitance=_load_unit, voltage=_unit(('V',)), temperature=_unit(('C',)))
_pvt = _record(process=_number, temperature_c=_number, rails_v=_map(_number))
_domain = _record(power=_name, ground=_name)
_rectangles = _array(_tuple(_name, _integer, _integer, _integer, _integer))
_lef_pin = _record(direction=_text, use=_text, shapes=_rectangles)
_lef = _map(_lef_pin)
_gds_geometry = dict(nets=_array(_array(_name)), shapes=_map(_rectangles))
_gds = _record(**_gds_geometry)
_cdl_instances = _map(_record(model=_name, nets=_array(_name)))


def _logic_level(value, label):
    _require(type(value) is str and value in ('0', '1', 'x', 'z'), label, 'invalid four-state logic level')
    return value


_vector = _record(inputs=_map(_logic_level), outputs=_map(_logic_level))


def _vectors(value, label):
    vectors = {}
    for row in _array(_vector)(value, label):
        stimulus = tuple(sorted(row['inputs'].items()))
        _require(stimulus not in vectors, label, 'duplicate stimulus')
        vectors[stimulus] = row['outputs']
    return vectors


_plan_cell_fields = _record(
    role=_name, pins=_array(_name), domains=_map(_domain), pin_domains=_map(_name),
    slew_ps=_array(_number), load_ff=_array(_number), held_out=_array(_tuple(_number, _number)),
    views=_map(_path), lef=_lef, gds=_gds, cdl=_cdl_instances,
)


def _plan_cell(value, label):
    fields = _mapping(value, label).copy()
    mode = fields.pop('domain_mode', 'local')
    _require(type(mode) is str and mode in ('local', 'composite'), label, 'invalid domain_mode')
    spec = {'domain_mode': mode}
    if mode == 'composite':
        components = _array(_name)(fields.pop('components', None), f'{label}.components')
        _require(bool(components), label, 'empty composite components')
        _unique(components, f'{label}.components')
        spec['components'] = components
    else:
        _require('components' not in fields, label, 'local cell cannot declare components')
    return _plan_cell_fields(fields, label) | spec


_bound = _record(absolute=_number, relative=_number)
_plan = _record(
    earlier_release=_version, units=_units, corners=_map(_pvt), cells=_map(_plan_cell),
    thresholds_pct=_map(_number), threshold_bound_v=_number, sta_bound_ps=_bound,
    grid_bound_ps=_bound, interpolation_bound_ps=_bound, liberty_files=_map(_path),
    additional_views=_array(_path), new_rows=_array(_text), legacy_views=_manifest,
)
_signal = _record(
    direction=_text, related_power_pin=_name, related_ground_pin=_name,
    function=_expression, three_state=_expression, thresholds=_map(_tuple(_number, _number)),
)
_table = _record(
    time_unit=_time_unit, load_unit=_load_unit, slew=_array(_number), load=_array(_number),
    values=_array(_array(_number)),
)
_arc = _record(source=_name, target=_name, type=_name, condition=_expression, sense=_name, tables=_map(_table))
_lib_cell = _record(pg_pins=_map(_text), pins=_map(_signal), arcs=_array(_arc))
_liberty = _map(_record(pvt=_pvt, units=_units, cells=_map(_lib_cell)))
_point_key = (_name, _name, _name, _name, _name, _name, _number, _number)
_timing_points = _indexed(_tuple(*_point_key, _number), len(_point_key))
_extracted = _record(grid=_timing_points, held_out=_timing_points)
_sta = _record(grid=_timing_points, held_out=_timing_points,
               outside=_indexed(_tuple(*_point_key, _boolean), len(_point_key)), bidir=_map(_map(_vectors)))
_cdl = _record(pins=_array(_name), instances=_cdl_instances)
_verilog = _record(pins=_array(_name), directions=_map(_text), vectors=_vectors)
_cross_view = _map(_record(xschem=_array(_name), lef=_record(pins=_array(_name), geometry=_lef),
                          gds=_record(pins=_array(_name), **_gds_geometry), cdl=_cdl, verilog=_nullable(_verilog)))
_release_selection = _map(_record(views=_manifest, rows=_array(_text)), _version)
_REPORT_READERS = dict(zip(REPORT_NAMES, (_liberty, _extracted, _sta, _cross_view, _release_selection), strict=True))


def _attributes(value, cls, *names):
    _require(type(value) is cls, cls.__name__, 'unexpected type')
    try:
        return tuple(getattr(value, name) for name in names)
    except AttributeError:
        raise _Invalid(f'{cls.__name__}: uninitialized evidence') from None


def _payload_digest(payload, label):
    _require(type(payload) is bytes, label, 'expected report or anchor bytes')
    _require(0 < len(payload) <= _MAX_JSON_BYTES, label, 'empty or oversized payload')
    return sha256(payload).hexdigest()


def _read_reports(receipts, pins, run, lock, plan_digest, installed_digest):
    _fields(receipts, 'report receipts', _REPORT_READERS.keys())
    _fields(pins, 'recipient report anchors', _REPORT_READERS.keys())
    reports = {}
    for name, read in _REPORT_READERS.items():
        anchor = _digest(pins[name], f'{name} recipient anchor')
        payload, digest, tool_lock, exit_code = _attributes(
            receipts[name], IoLibertyReportReceipt, 'payload', 'sha256', 'tool_lock_sha256', 'exit_code',
        )
        _require(_integer(exit_code, f'{name} exit code') == 0, name, 'nonzero tool exit code')
        _require(_digest(tool_lock, f'{name} tool lock') == lock, name, 'wrong tool lock')
        observed = _payload_digest(payload, name)
        _require(_digest(digest, f'{name} receipt') == observed, name, 'report receipt digest mismatch')
        _require(anchor == observed, name, 'report does not match recipient anchor')
        envelope = _fields(_decode(payload, name), name,
                           {'kind', 'run_id', 'tool_lock_sha256', 'plan_sha256', 'kit_sha256', 'data'})
        _require(_name(envelope['kind'], name) == name, name, 'wrong report kind')
        _require(_name(envelope['run_id'], name) == run, name, 'wrong recipient run')
        _require(_digest(envelope['tool_lock_sha256'], name) == lock, name, 'wrong report tool lock')
        _require(_digest(envelope['plan_sha256'], name) == plan_digest, name, 'stale characterization plan')
        _require(_digest(envelope['kit_sha256'], name) == installed_digest, name, 'stale installed kit')
        _require(bool(_mapping(envelope['data'], name)), name, 'empty report data')
        reports[name] = read(envelope['data'], name)
    _require(any(reports['extracted'].values()), 'extracted', 'empty report data')
    sta = reports['sta']
    for group in ('grid', 'held_out', 'outside', 'bidir'):
        _require(bool(sta[group]), f'sta.{group}', 'empty observation set')
    for corner, cells in sta['bidir'].items():
        _require(bool(cells) and all(cells.values()), f'sta.bidir {corner}', 'empty observation set')
    return reports


def _lef_pg_pins(geometry):
    return {pin: f'primary_{data["use"]}' for pin, data in geometry.items() if data['use'] in ('power', 'ground')}


def _pg_pins(spec):
    if spec['role'] not in ACTIVE_PINS:
        return _lef_pg_pins(spec['lef'])
    return {domain[role]: f'primary_{role}' for domain in spec['domains'].values()
            for role in ('power', 'ground')}


def _pin_domain(spec, pin):
    return spec['domains'][spec['pin_domains'][pin]]


def _physical_pg_pins(spec):
    if spec['domain_mode'] == 'composite':
        return {rail: f'primary_{kind}' for kind, rail in _pin_domain(spec, 'PAD').items()}
    return _pg_pins(spec)


def _core_pins(role):
    return tuple(pin for pin in ACTIVE_PINS[role] if pin != 'PAD')


def _check_plan_cell(spec, corners):
    role = spec['role']
    composite = spec['domain_mode'] == 'composite'
    _require(not composite or role in PAD_SHIFTERS, 'plan cell', 'composite mode requires a signal pad')
    pins = spec['pins']
    _unique(pins, 'plan cell pins')
    views = VIEW_NAMES | {'verilog'} if role in ACTIVE_PINS else VIEW_NAMES
    _require(spec['views'].keys() == views, 'plan cell', 'missing or unexpected view kinds')
    _require(spec['lef'].keys() == set(pins), 'plan cell', 'incomplete LEF pin reference')
    labels = [pin for net in spec['gds']['nets'] for pin in net]
    _require(all(spec['gds']['nets']) and sorted(labels) == sorted(pins), 'plan cell', 'invalid GDS pin reference')
    lef_shapes = {pin: Counter(data['shapes']) for pin, data in spec['lef'].items() if data['shapes']}
    gds_shapes = {pin: Counter(shapes) for pin, shapes in spec['gds']['shapes'].items()}
    _require(lef_shapes == gds_shapes, 'plan cell', 'inconsistent LEF/GDS shape reference')
    for shapes in gds_shapes.values():
        _require(all(x1 < x2 and y1 < y2 for _, x1, y1, x2, y2 in shapes), 'plan cell', 'invalid reference rectangle')
    slew, load, held_out = spec['slew_ps'], spec['load_ff'], spec['held_out']
    associations = spec['pin_domains']
    domains = spec['domains']
    if role not in ACTIVE_PINS:
        _require(not (slew or load or held_out or associations or domains), 'plan cell', 'unexpected timing plan')
        return
    _require(lef_shapes.keys() == set(pins), 'plan cell', 'missing active terminal geometry')
    _require(_increasing(slew) and _increasing(load), 'plan cell', 'invalid slew/load axes')
    _unique(held_out, 'plan held-out probes')
    grid_slews, grid_loads = set(slew), set(load)
    _require(bool(held_out) and all(slew[0] < x < slew[-1] and load[0] < y < load[-1]
                                   and (x not in grid_slews or y not in grid_loads) for x, y in held_out),
             'plan cell', 'invalid held-out coordinates')
    signals = ACTIVE_PINS[role]
    _require(associations.keys() == signals.keys() and set(associations.values()) == domains.keys(),
             'plan cell', 'incomplete pin domain reference')
    pg = _pg_pins(spec)
    physical_pg = _physical_pg_pins(spec)
    power = {domain['power'] for domain in domains.values()}
    ground = {domain['ground'] for domain in domains.values()}
    _require(not (power & ground or pg.keys() & signals.keys()) and set(pins) == physical_pg.keys() | signals.keys(),
             'plan cell', 'invalid power/ground pin reference')
    for pin, direction in signals.items():
        data = spec['lef'][pin]
        _require(data['direction'] == direction and data['use'] == 'signal', 'plan cell', 'invalid LEF signal role')
    for pin, kind in physical_pg.items():
        _require(spec['lef'][pin]['use'] == kind.removeprefix('primary_'), 'plan cell', 'invalid LEF supply role')
    shifter = role in ('up', 'down')
    if shifter:
        _require(len(domains) == len(power) == 2, 'plan cell', 'shifter requires distinct input/output domains')
    elif composite:
        _require(len(domains) == len(power) == 2 and len(ground) in (1, 2),
                 'plan cell', 'composite pad requires distinct core and pad domains')
        pad_domain = associations['PAD']
        core_domains = {associations[pin] for pin in _core_pins(role)}
        _require(len(core_domains) == 1 and pad_domain not in core_domains,
                 'plan cell', 'composite core pins must share one domain distinct from PAD')
        core_domain, = core_domains
    else:
        _require(len(domains) == 1, 'plan cell', 'local pad requires a single rail domain')
    for pvt in corners.values():
        rails = pvt['rails_v']
        _require(pg.keys() <= rails.keys(), 'plan corner', 'missing rail voltage')
        swings = {name: rails[domain['power']] - rails[domain['ground']] for name, domain in domains.items()}
        _require(all(swing > 0 for swing in swings.values()), 'plan corner', 'nonpositive local rail swing')
        if shifter:
            source, target = (swings[associations[pin]] for pin in ('A', 'Y'))
            _require(source < target if role == 'up' else source > target,
                     'plan corner', 'incorrect shifter rail direction')
        elif composite:
            _require(swings[core_domain] < swings[pad_domain], 'plan corner', 'incorrect composite pad rail swing')


def _check_components(name, spec, cells):
    components = spec['components']
    _require(name in components, name, 'composite pad is missing itself from components')
    shifters = [cell for cell in components if cell != name]
    _require(all(cell in cells for cell in shifters), name, 'unknown composite component')
    _require(Counter(cells[cell]['role'] for cell in shifters) == Counter(PAD_SHIFTERS[spec['role']]),
             name, 'incorrect composite shifter roles')

    component_pg = {}
    for cell in components:
        for rail, kind in _physical_pg_pins(cells[cell]).items():
            _require(component_pg.setdefault(rail, kind) == kind, name, 'conflicting component rail roles')
    _require(component_pg == _pg_pins(spec), name, 'Liberty rails differ from component rail union')

    pad_domain = _pin_domain(spec, 'PAD')
    core_domain = _pin_domain(spec, _core_pins(spec['role'])[0])
    for cell in shifters:
        shifter = cells[cell]
        source, target = (core_domain, pad_domain) if shifter['role'] == 'up' else (pad_domain, core_domain)
        _require(_pin_domain(shifter, 'A') == source and _pin_domain(shifter, 'Y') == target,
                 name, f'{cell} rail domains do not align with the composite pad')


def _check_plan(plan):
    _require(tuple(map(int, plan['earlier_release'].split('.'))) < (1, 6),
             'plan', 'expected an earlier selectable release')
    corners = plan['corners']
    _require(bool(corners) and corners.keys() == plan['liberty_files'].keys(),
             'plan', 'incomplete PVT/library inventory')
    for name, pvt in corners.items():
        _require(pvt['process'] > 0 and pvt['temperature_c'] >= Fraction('-273.15'), 'plan corner', 'invalid PVT')
        _namespace(pvt['rails_v'], f'{name} plan rails')
    cells = plan['cells']
    _require({spec['role'] for spec in cells.values()} == ACTIVE_PINS.keys() | {'passive', 'physical'},
             'plan', 'incomplete IO role inventory')
    for spec in cells.values():
        _check_plan_cell(spec, corners)
    for name, spec in cells.items():
        if spec['domain_mode'] == 'composite':
            _check_components(name, spec, cells)
    thresholds = plan['thresholds_pct']
    _require(thresholds.keys() == set(THRESHOLDS), 'plan', 'incomplete threshold reference')
    for edge in ('rise', 'fall'):
        low, high = thresholds[f'lower_{edge}'], thresholds[f'upper_{edge}']
        _require(0 <= low < high <= 100 and all(low <= thresholds[f'{kind}_{edge}'] <= high
                                                for kind in ('input', 'output')),
                 'plan', 'threshold percent out of range')
    bounds = ('sta_bound_ps', 'grid_bound_ps', 'interpolation_bound_ps')
    _require(plan['threshold_bound_v'] >= 0 and all(min(plan[key].values()) >= 0 for key in bounds),
             'plan', 'negative comparison bound')
    _unique(plan['new_rows'], 'plan status rows')
    view_formats = dict.fromkeys(plan['liberty_files'].values(), 'liberty')
    for spec in cells.values():
        for kind, path in spec['views'].items():
            _require(view_formats.setdefault(path, kind) == kind, 'plan installed paths',
                     'incompatible view formats for an installed path')
    new_views = view_formats.keys() | set(plan['additional_views'])
    legacy = plan['legacy_views']
    _require(bool(plan['new_rows']) and bool(legacy) and not new_views.intersection(legacy),
             'plan', 'invalid release ownership inventory')
    _check_path_tree(new_views | legacy.keys(), 'plan installed paths')
    return new_views, view_formats


def _check_namespaces(plan, reports):
    liberty = reports['liberty']
    views = reports['cross_view']
    cells = plan['cells']
    subcircuits = cells.keys() | views.keys()
    _namespace(subcircuits, 'CDL cell names')
    rails = {rail for pvt in plan['corners'].values() for rail in pvt['rails_v']}
    pg_by_cell = {name: set(_pg_pins(spec)) for name, spec in cells.items()}
    for name, view in views.items():
        pg_by_cell.setdefault(name, set()).update(_lef_pg_pins(view['lef']['geometry']))
    for lib in liberty.values():
        rails.update(lib['pvt']['rails_v'])
        for name, cell in lib['cells'].items():
            tokens = pg_by_cell.setdefault(name, set())
            tokens.update(cell['pg_pins'])
            for signal in cell['pins'].values():
                tokens.update((signal['related_power_pin'], signal['related_ground_pin']))
    rails.update(rail for tokens in pg_by_cell.values() for rail in tokens)
    _namespace(rails, 'SPICE rails')

    models = set()
    for name, pg in pg_by_cell.items():
        spec = cells.get(name)
        cdl = views[name]['cdl'] if name in views else None
        instances = (spec['cdl'] if spec else {}, cdl['instances'] if cdl else {})
        if cdl:
            _unique(cdl['pins'], f'{name} ordered CDL pins')
        pins = set(spec['pins'] if spec else ()) | set(cdl['pins'] if cdl else ())
        networks = [net for group in instances for item in group.values() for net in item['nets']]
        _namespace([*pg, *pins, *networks], f'{name} SPICE/CDL nets')
        _namespace((key for group in instances for key in group), f'{name} CDL instance names')
        for group in instances:
            for key, item in group.items():
                model = item['model']
                models.add(model)
                if key.lower().startswith('x'):
                    subcircuits.add(model)
    _namespace(models, 'CDL model names')
    _namespace(subcircuits, 'CDL subcircuit names')


def _read_evidence(bundle):
    anchors, receipts = _attributes(bundle, IoLibertyReleaseBundle, 'anchors', 'reports')
    run_id, lock, plan_bytes, installed_bytes, pins = _attributes(
        anchors, IoLibertyReleaseAnchors, 'run_id', 'tool_lock_sha256', 'plan', 'installed', 'report_sha256',
    )
    run_id = _name(run_id, 'recipient run')
    lock = _digest(lock, 'recipient tool lock')
    plan_digest = _payload_digest(plan_bytes, 'plan')
    installed_digest = _payload_digest(installed_bytes, 'installed kit')
    plan = _plan(_decode(plan_bytes, 'plan'), 'plan')
    new_views, view_formats = _check_plan(plan)
    installed = _map(_manifest, _version)(_decode(installed_bytes, 'installed kit'), 'installed kit')
    _require(installed.keys() == {RELEASE, plan['earlier_release']}, 'installed kit', 'wrong release selections')
    reports = _read_reports(receipts, pins, run_id, lock, plan_digest, installed_digest)
    selections = reports['release_selection']
    _require(selections.keys() == installed.keys(), 'release selection', 'wrong release selections')
    for version, manifest in installed.items():
        selection = selections[version]
        _require(selection['views'] == manifest, f'{version} release selection',
                 'installed manifest mismatch or conflicting installed-path digests')
        _unique(selection['rows'], f'{version} release status rows')
    current = installed[RELEASE]
    digest_formats = {}
    for path, kind in view_formats.items():
        if path in current:
            digest = current[path]
            _require(digest_formats.setdefault(digest, kind) == kind, '1.6 installed paths',
                     'incompatible view formats for an installed content digest')
    _check_namespaces(plan, reports)
    return plan, new_views, reports


def _check_thresholds(plan, signal, direction, pvt, domain, label):
    expected = set(THRESHOLDS)
    if direction != 'inout':
        opposite = 'output_' if direction == 'input' else 'input_'
        expected = {name for name in expected if not name.startswith(opposite)}
    thresholds = signal['thresholds']
    _check(thresholds.keys() == expected, f'{label}: incomplete pin threshold inventory')
    ground, power = (pvt['rails_v'][domain[polarity]] for polarity in ('ground', 'power'))
    for name, (percent, volts) in thresholds.items():
        expected_v = ground + Fraction(plan['thresholds_pct'][name], 100) * (power - ground)
        _check(percent == plan['thresholds_pct'][name] and ground <= volts <= power
               and abs(volts - expected_v) <= plan['threshold_bound_v'],
               f'{label}: {name} threshold differs from local rail swing')


def _check_lib_cell(plan, spec, lib_cell, pvt, label):
    role = spec['role']
    _check(lib_cell['pg_pins'] == _pg_pins(spec), f'{label}: power/ground pin roles differ')
    signals = ACTIVE_PINS.get(role, {})
    _check(lib_cell['pins'].keys() == signals.keys(), f'{label}: Liberty signal pin inventory differs')
    if role not in ACTIVE_PINS:
        _check(not lib_cell['arcs'], f'{label}: passive or physical cell carries timing arcs')
        return {}
    for pin, signal in lib_cell['pins'].items():
        pin_label = f'{label} {pin}'
        direction = signals[pin]
        _check(signal['direction'] == direction, f'{pin_label}: Liberty pin direction differs')
        domain = spec['domains'][spec['pin_domains'][pin]]
        _check(signal['related_power_pin'] == domain['power'], f'{pin_label}: related power pin differs')
        _check(signal['related_ground_pin'] == domain['ground'], f'{pin_label}: related ground pin differs')
        three_state = '!OE' if role == 'bidir' and pin == 'PAD' else ''
        _check(signal['function'] == FUNCTIONS[role].get(pin, '') and signal['three_state'] == three_state,
               f'{pin_label}: Liberty function or three-state expression differs')
        _check_thresholds(plan, signal, direction, pvt, domain, pin_label)

    arcs = {}
    expected = {(a, b, kind): (condition, sense) for a, b, kind, condition, sense in ARC_CONTRACT[role]}
    for arc in lib_cell['arcs']:
        key = (arc['source'], arc['target'], arc['type'])
        _check(key in expected and key not in arcs, f'{label}: Liberty arc inventory differs')
        condition, sense = expected[key]
        _check(arc['condition'] == condition, f'{label} {arc["type"]}: Liberty arc condition differs')
        _check(arc['sense'] == sense, f'{label}: Liberty arc timing sense differs')
        _check(arc['tables'].keys() == set(METRICS), f'{label}: rise/fall delay and transition tables are incomplete')
        arcs[key] = arc['tables']
    _check(arcs.keys() == expected.keys(), f'{label}: Liberty arc inventory differs')
    return arcs


def _timing_tables(plan, liberty):
    _check(liberty.keys() == plan['corners'].keys(), 'Liberty PVT corner inventory differs')
    cells = plan['cells']
    required = {name for name, spec in cells.items() if spec['role'] in ACTIVE_PINS}
    time_unit, load_unit = (plan['units'][key] for key in ('time', 'capacitance'))
    time_ps, load_ff = TIME_PS[time_unit], LOAD_FF[load_unit]
    for corner, lib in liberty.items():
        _check(lib['pvt'] == plan['corners'][corner], f'{corner}: Liberty PVT values differ')
        _check(lib['units'] == plan['units'], f'{corner}: Liberty declared units differ')
        _check(required <= lib['cells'].keys() <= cells.keys(), f'{corner}: Liberty cell inventory differs')
        for name, cell in lib['cells'].items():
            spec = cells[name]
            label = f'{corner} {name}'
            arcs = _check_lib_cell(plan, spec, cell, lib['pvt'], label)
            slew, load = spec['slew_ps'], spec['load_ff']
            for arc, tables in arcs.items():
                for metric, table in tables.items():
                    _check((table['time_unit'], table['load_unit']) == (time_unit, load_unit),
                           f'{label} {metric}: timing table units differ')
                    _check(tuple(point * time_ps for point in table['slew']) == slew
                           and tuple(point * load_ff for point in table['load']) == load,
                           f'{label} {metric}: timing table slew/load axes differ')
                    data = table['values']
                    _check(len(data) == len(slew) and all(len(row) == len(load) for row in data),
                           f'{label} {metric}: timing table dimensions differ')
                    if metric.endswith('_transition'):
                        _check(all(value >= 0 for row in data for value in row),
                               f'{label} {metric}: negative transition time')
                    yield (corner, name, *arc, metric), spec, tuple(tuple(t * time_ps for t in row) for row in data)


def _within(actual, expected, bound):
    return abs(actual - expected) <= bound['absolute'] + bound['relative'] * abs(expected)


def _interpolate(slew, load, values, x, y):
    # Held-out coordinates were checked against the inclusive grid and are
    # strictly inside its outer bounds. Either coordinate can be a grid tick.
    i, j = bisect_right(slew, x) - 1, bisect_right(load, y) - 1
    u = Fraction(x - slew[i], slew[i + 1] - slew[i])
    v = Fraction(y - load[j], load[j + 1] - load[j])
    low = values[i][j] * (1 - v) + values[i][j + 1] * v
    high = values[i + 1][j] * (1 - v) + values[i + 1][j + 1] * v
    return low * (1 - u) + high * u


def _outside(slew, load):
    return ((Fraction(slew[0], 2), load[0]), (slew[-1] * 2, load[-1]),
            (slew[0], Fraction(load[0], 2)), (slew[-1], load[-1] * 2))


def _check_samples(estimate, key, extracted, sta, sta_bound, measurement_bound, label):
    _check(key in extracted, f'{label}: missing extracted point')
    _check(key in sta, f'{label}: missing STA point')
    measured, readback = extracted[key], sta[key]
    _check(_within(estimate, measured, measurement_bound), f'{label}: Liberty differs from independent measurement')
    _check(_within(readback, estimate, sta_bound) and _within(readback, measured, measurement_bound),
           f'{label}: STA readback mismatch')


def _verify_timing(plan, reports):
    extracted, sta = reports['extracted'], reports['sta']
    sta_bound, grid_bound = plan['sta_bound_ps'], plan['grid_bound_ps']
    held_bound = plan['interpolation_bound_ps']
    size = {'grid': 0, 'held_out': 0, 'outside': 0}
    for key, spec, values in _timing_tables(plan, reports['liberty']):
        corner, cell, source, target, timing, metric = key
        label = f'{corner} {cell} {source}->{target} {timing} {metric}'
        slew, load = spec['slew_ps'], spec['load_ff']
        for i, x in enumerate(slew):
            for j, y in enumerate(load):
                _check_samples(values[i][j], (*key, x, y), extracted['grid'], sta['grid'],
                               sta_bound, grid_bound, f'{label} grid')
        for x, y in spec['held_out']:
            estimate = _interpolate(slew, load, values, x, y)
            _check_samples(estimate, (*key, x, y), extracted['held_out'], sta['held_out'],
                           sta_bound, held_bound, f'{label} held-out')
        for x, y in _outside(slew, load):
            _check(sta['outside'].get((*key, x, y), False), f'{label}: out-of-grid load/slew refusal missing')
        size['grid'] += len(slew) * len(load)
        size['held_out'] += len(spec['held_out'])
        size['outside'] += 4
    for key in ('grid', 'held_out'):
        _check(len(extracted[key]) == size[key], f'unexpected extracted {key} point')
    for key, count in size.items():
        _check(len(sta[key]) == count, f'unexpected STA {key} point')

    bidirs = {name for name, spec in plan['cells'].items() if spec['role'] == 'bidir'}
    _check(sta['bidir'].keys() == plan['corners'].keys(), 'STA BIDIR readback corner inventory differs')
    for corner, observed in sta['bidir'].items():
        _check(observed.keys() == bidirs, f'{corner}: STA BIDIR readback cell inventory differs')
        for name, vectors in observed.items():
            _check(vectors == _expected_vectors('bidir'), f'{corner} {name}: STA BIDIR drive/release readback differs')


def _expected_vectors(role):
    if role == 'bidir':
        vectors = {}
        for data, (enable, outside) in product(('0', '1'), (('1', 'z'), ('0', 'z'), ('0', '0'), ('0', '1'))):
            pad = data if enable == '1' else outside
            vectors[(('A', data), ('OE', enable), ('external', outside))] = {'PAD': pad, 'Y': pad}
        return vectors
    source, target = ARC_CONTRACT[role][0][:2]
    return {((source, level),): {target: level} for level in ('0', '1')}


def _geometry(pins):
    return {pin: (data['direction'], data['use'], Counter(data['shapes'])) for pin, data in pins.items()}


def _gds_nets(nets):
    return tuple(tuple(sorted(net)) for net in nets)


def _verify_views(plan, observed):
    cells = plan['cells']
    _check(observed.keys() == cells.keys(), 'cross-view cell inventory differs')
    for name, spec in cells.items():
        view = observed[name]
        pins = spec['pins']
        _check(view['xschem'] == pins, f'{name}: Xschem ordered pins differ')
        lef = view['lef']
        _check(lef['pins'] == pins, f'{name}: OpenROAD LEF ordered pins differ')
        _check(_geometry(lef['geometry']) == _geometry(spec['lef']), f'{name}: OpenROAD LEF pin shape or role differs')
        gds, expected = view['gds'], spec['gds']
        _check(gds['pins'] == pins, f'{name}: GDS ordered pins differ')
        _check(_gds_nets(gds['nets']) == _gds_nets(expected['nets']),
               f'{name}: GDS label, connectivity or net group order differs')
        _check({pin: Counter(shapes) for pin, shapes in gds['shapes'].items()}
               == {pin: Counter(shapes) for pin, shapes in expected['shapes'].items()},
               f'{name}: GDS pin shapes differ')
        _check(view['cdl']['pins'] == pins, f'{name}: CDL ordered pins differ')
        _check(view['cdl']['instances'] == spec['cdl'], f'{name}: CDL connectivity differs')
        model = view['verilog']
        role = spec['role']
        if role in ACTIVE_PINS:
            _check(model is not None and model['pins'] == pins, f'{name}: Verilog ordered pins differ')
            directions = dict.fromkeys(_physical_pg_pins(spec), 'inout') | ACTIVE_PINS[role]
            _check(model['directions'] == directions, f'{name}: Verilog pin directions differ')
            _check(model['vectors'] == _expected_vectors(role), f'{name}: Verilog driven/released behavior differs')
        else:
            _check(model is None, f'{name}: unexpected functional Verilog view')


def _verify_selection(plan, new_views, selection):
    current, earlier = selection[RELEASE], selection[plan['earlier_release']]
    legacy = plan['legacy_views']
    new_rows = set(plan['new_rows'])
    _check(new_views <= current['views'].keys(), '1.6 selection omits a new installed view')
    _check(new_rows <= set(current['rows']), '1.6 selection omits a new check row')
    _check(all(current['views'].get(path) == digest for path, digest in legacy.items()),
           '1.6 selection loses or changes a legacy 1.0 V view')
    _check(not new_views.intersection(earlier['views']), 'earlier selection leaks a 1.6-owned view')
    _check(not new_rows.intersection(earlier['rows']), 'earlier selection leaks a 1.6-owned row')
    _check(all(earlier['views'].get(path) == digest for path, digest in legacy.items()),
           'earlier selection loses or changes a legacy 1.0 V view')
    owned_prefix = f'{OWNED_VIEW_DIR}/'
    new_digests = {digest for path, digest in current['views'].items()
                   if path in new_views or path.startswith(owned_prefix)}
    for path, digest in earlier['views'].items():
        if path not in legacy:
            _check(path != OWNED_VIEW_DIR and not path.startswith(owned_prefix),
                   'earlier selection installs an unlisted file in the 1.6-owned directory')
            _check(digest not in new_digests, 'earlier selection leaks 1.6-owned content by digest')


def verify(bundle) -> IoLibertyReleaseVerdict:
    """Return status 0 for a pass, 1 for a failed check, or 2 for refused evidence."""
    try:
        plan, new_views, reports = _read_evidence(bundle)
        _verify_timing(plan, reports)
        _verify_views(plan, reports['cross_view'])
        _verify_selection(plan, new_views, reports['release_selection'])
    except _Invalid as exc:
        return IoLibertyReleaseVerdict(2, str(exc))
    except _Failed as exc:
        return IoLibertyReleaseVerdict(1, str(exc))
    except Exception:
        return IoLibertyReleaseVerdict(2, 'invalid bundle or evidence')
    return IoLibertyReleaseVerdict(0, 'IO Liberty release contract passed')
