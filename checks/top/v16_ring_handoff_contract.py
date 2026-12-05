# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the normalized evidence for the dual-domain routed ring handoff.

The caller supplies independently obtained digests in `expected`. Native-tool
adapters supply the normalized observations and raw artifact identities. The
contract does not invoke tools or authenticate a caller-supplied trust root.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
import math
import re


_BANKS = {'core': 1.0, 'io': 1.8}
_INPUT_ROLES = ('input', 'enable')
_ROLES = ('power', 'ground', *_INPUT_ROLES, 'output', 'plate')
_ROTATIONS = ('N', 'W', 'S', 'E')
_VIEWS = ('gds', 'lef', 'cdl', 'liberty', 'xschem')
_CROSSINGS = {'up': ('core', 'io'), 'down': ('io', 'core'), 'oe': ('core', 'io')}
_UNITS = {'capacitance': 'fF', 'resistance': 'ohm', 'distance': 'dbu'}
_CHECKS = {'drc', 'lvs', 'routed-rc', 'sta', 'extracted-bench', 'legacy-assembler'}
_MAX_BYTES = 8 * 1024 * 1024
_MAX_DEPTH = 32
_MAX_PLACEMENTS = 128
_MAX_INTEGER = 2**53 - 1
_JSON_MARKS = re.compile(r'"(?:[^"\\]|\\.)*+(?:"|\\?\Z)|[\[\]{}]', re.S)
_NAME = r'[A-Za-z][A-Za-z0-9_]*'
_PIN = rf'{_NAME}\.{_NAME}'
_DIGEST = r'[0-9a-f]{64}'

# Project values for this small-ring contract. Distances are in layout DBU.
_DELAY_PS = 5.0
_DELAY_FRACTION = 0.10
_LEVEL_V = 0.10
_SENSITIVITY_PS = 1.0


@dataclass(frozen=True)
class HandoffVerdict:
    status: int
    diagnostic: str


class _Invalid(ValueError):
    pass


class _Failure(ValueError):
    pass


def _need(condition, diagnostic):
    if not condition:
        raise _Invalid(diagnostic)


def _check(condition, diagnostic):
    if not condition:
        raise _Failure(diagnostic)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _need(key not in result, 'duplicate JSON key')
        result[key] = value
    return result


def _integer(token):
    _need(len(token) <= 17, 'oversized integer')
    return int(token)


def _constant(_token):
    raise _Invalid('non-finite number')


def _decode(bundle):
    if type(bundle) in (str, bytes):
        _need(len(bundle) <= _MAX_BYTES, 'oversized JSON input')
        if type(bundle) is bytes:
            bundle = bundle.decode('utf-8')
        depth = 0
        for match in _JSON_MARKS.finditer(bundle):
            mark = match[0][0]
            if mark in '[{':
                depth += 1
                _need(depth <= _MAX_DEPTH, 'deeply nested evidence')
            elif mark in ']}':
                depth -= 1
        bundle = json.loads(bundle, object_pairs_hook=_unique_object, parse_int=_integer, parse_constant=_constant)

    def visit(value, depth):
        _need(depth <= _MAX_DEPTH, 'deeply nested evidence')
        kind = type(value)
        if kind is dict:
            charge(2)
            for key, child in value.items():
                _need(type(key) is str, 'evidence object keys must be strings')
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif kind is list:
            charge(2)
            for child in value:
                visit(child, depth + 1)
        elif kind is str:
            charge(len(value.encode('utf-8')) + 2)
        elif kind is int:
            charge(17)
            _need(abs(value) <= _MAX_INTEGER, 'oversized integer')
        elif kind is float:
            charge(24)
            _need(math.isfinite(value), 'non-finite number')
        else:
            charge(5)
            _need(value is None or kind is bool, 'unsupported evidence value')

    def charge(size):
        nonlocal remaining
        remaining -= size
        _need(remaining >= 0, 'oversized evidence')

    remaining = _MAX_BYTES
    visit(bundle, 0)
    return bundle


def _sha(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    return sha256(encoded.encode('utf-8')).hexdigest()


def _record(value, required, where, optional=''):
    keys = set(required.split())
    _need(type(value) is dict and keys <= value.keys() <= keys | set(optional.split()), f'{where}: fields')


def _map(value, where, pattern=_NAME, *, empty=False):
    _need(type(value) is dict and (empty or value), f'{where}: object')
    for key in value:
        _match(key, pattern, where)
    _need(len(value) == len({key.casefold() for key in value}), f'{where}: case collision')


def _match(value, pattern, where):
    _need(type(value) is str and re.fullmatch(pattern, value, re.ASCII), f'{where}: invalid name or digest')


def _text(value, where):
    _need(type(value) is str and value.strip(), f'{where}: empty or invalid text')


def _list(value, where, *, size=None, empty=False):
    _need(type(value) is list and (empty or value) and (size is None or len(value) == size), f'{where}: array')


def _names(value, where, pattern=_NAME, *, size=None, empty=False):
    _list(value, where, size=size, empty=empty)
    for item in value:
        _match(item, pattern, where)
    _need(len(value) == len({item.casefold() for item in value}), f'{where}: duplicate name')


def _number(value, where, low=0, high=1e12, *, integer=False):
    kinds = (int,) if integer else (int, float)
    _need(type(value) in kinds and low <= value <= high, f'{where}: invalid number')


def _boolean(value, where):
    _need(type(value) is bool, f'{where}: expected boolean')


def _point(value, where, dimensions=2):
    _list(value, where, size=dimensions)
    for coord in value:
        _number(coord, where, integer=True)


def _digest_map(value, where, fields):
    _record(value, ' '.join(fields), where)
    for digest in value.values():
        _match(digest, _DIGEST, where)


def _path(value, where):
    _need(type(value) is str and all(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', part, re.ASCII)
                                     for part in value.split('/')), f'{where}: relative installed path')


def _kit(kit):
    _record(kit, 'release manifest_sha256 tool_lock files masters models liberty_corner corner_map', 'kit')
    _need(kit['release'] == '1.6', 'kit release')
    _match(kit['manifest_sha256'], _DIGEST, 'kit manifest digest')
    _match(kit['tool_lock'], _DIGEST, 'tool lock digest')
    _list(kit['files'], 'installed inventory')
    files = {}
    for row in kit['files']:
        _record(row, 'path sha256', 'installed inventory row')
        _path(row['path'], 'installed inventory')
        _match(row['sha256'], _DIGEST, 'installed file digest')
        _need(files.setdefault(row['path'], row['sha256']) == row['sha256'], 'conflicting installed-path digests')

    def installed(view, where):
        _record(view, 'path sha256', where)
        _path(view['path'], where)
        _match(view['sha256'], _DIGEST, where)
        _need(files.get(view['path']) == view['sha256'], f'{where}: installed view digest mismatch')

    _map(kit['masters'], 'installed masters')
    for spec in kit['masters'].values():
        _record(spec, 'kind pins views arcs clamps', 'installed master')
        _need(spec['kind'] in ('logic', 'pad', 'up', 'down', 'feed', 'corner', 'filler', 'breaker'),
              'installed master kind')
        _record(spec['views'], ' '.join(_VIEWS), 'installed views')
        for view in spec['views'].values():
            installed(view, 'installed view')
        _list(spec['pins'], 'ordered installed pins')
        pins = {}
        for pin in spec['pins']:
            _record(pin, 'name bank role cap_ff', 'installed pin')
            _match(pin['name'], _NAME, 'installed pin')
            _need(pin['name'].casefold() not in pins, 'duplicate installed pin')
            pins[pin['name'].casefold()] = pin
            _need(pin['bank'] in tuple(_BANKS) and pin['role'] in _ROLES, 'installed pin bank or role')
            _number(pin['cap_ff'], 'Liberty pin capacitance')
            _need(pin['role'] in _INPUT_ROLES or pin['cap_ff'] == 0, 'Liberty load on non-input pin')
        names = {pin['name']: pin for pin in spec['pins']}
        _map(spec['arcs'], 'Liberty arcs', empty=True)
        for arc in spec['arcs'].values():
            _record(arc, 'from to when', 'Liberty arc')
            for end, roles in (('from', (*_INPUT_ROLES, 'plate')), ('to', ('output', 'plate'))):
                _match(arc[end], _NAME, 'Liberty arc pin')
                _need(arc[end] in names and names[arc[end]]['role'] in roles, 'Liberty arc pin role')
            _text(arc['when'], 'Liberty arc condition')
        _map(spec['clamps'], 'installed clamps', empty=True)
        plates = {pin for pin, details in names.items() if details['role'] == 'plate'}
        _need(spec['clamps'].keys() == (plates if spec['kind'] == 'pad' else set()), 'installed clamp coverage')
        for plate, pair in spec['clamps'].items():
            _names(pair, 'clamp endpoints', size=2)
            for end, role in zip(pair, ('power', 'ground'), strict=True):
                _need(end in names and names[end]['role'] == role and names[end]['bank'] == names[plate]['bank'],
                      'installed clamp rail')
    _map(kit['models'], 'model selectors')
    for view in kit['models'].values():
        installed(view, 'installed model')
    _match(kit['liberty_corner'], _NAME, 'installed Liberty corner')
    _need(kit['liberty_corner'] in kit['models'], 'installed Liberty corner model')
    _map(kit['corner_map'], 'RC/cell corner map')
    for cell_corners in kit['corner_map'].values():
        _names(cell_corners, 'supported cell corners')
        _need(set(cell_corners) <= kit['models'].keys(), 'unsupported cell corner model')


def _placements(value, where):
    _map(value, where)
    _need(len(value) <= _MAX_PLACEMENTS, f'{where}: small-ring placement capacity')
    for row in value.values():
        _record(row, 'master rotation box slots', where)
        _match(row['master'], _NAME, where)
        _need(row['rotation'] in _ROTATIONS, f'{where}: rotation')
        _point(row['box'], where, 4)
        x1, y1, x2, y2 = row['box']
        _need(x1 < x2 and y1 < y2, f'{where}: empty placement box')
        _list(row['slots'], where, empty=True)
        for slot in row['slots']:
            _number(slot, where, integer=True)
        _need(len(set(row['slots'])) == len(row['slots']), f'{where}: duplicate slot')


def _case(row, where):
    _record(row, 'rc_corner cell_corner temperature_c slew_ps load_ff edge', where)
    for field in ('rc_corner', 'cell_corner'):
        _match(row[field], _NAME, where)
    _number(row['temperature_c'], where, -273, 1000)
    _number(row['slew_ps'], where, 1e-9)
    _number(row['load_ff'], where)
    _need(row['edge'] in ('rise', 'fall'), f'{where}: edge')


def _plan(plan, kit):
    _record(plan, 'top size_dbu banks slots placements bonds nets wire_layers paths cases', 'approved plan')
    _match(plan['top'], _NAME, 'approved top')
    _point(plan['size_dbu'], 'approved die size')
    _need(all(plan['size_dbu']), 'approved die size')
    _record(plan['banks'], 'core io', 'approved banks')
    rails = []
    for bank, voltage in _BANKS.items():
        row = plan['banks'][bank]
        _record(row, 'power ground voltage reference_v power_feed ground_feed', 'approved bank')
        _number(row['voltage'], 'bank voltage')
        _number(row['reference_v'], 'bank reference')
        _need(row['voltage'] == voltage and row['reference_v'] == 0, 'bank voltage or ground reference')
        rails.extend((row['power'], row['ground']))
        for field in ('power_feed', 'ground_feed'):
            _match(row[field], _PIN, 'approved rail feed')
    _names(rails, 'approved rail names')
    _placements(plan['placements'], 'approved placements')
    _list(plan['slots'], 'approved slots')
    for bank in plan['slots']:
        _need(bank in ('core', 'io', 'breaker'), 'approved slot bank')
    _map(plan['bonds'], 'bond map')
    _names(list(plan['bonds'].values()), 'bond pins', _PIN)
    _map(plan['nets'], 'approved nets', _PIN)
    for net in plan['nets'].values():
        _match(net, _NAME, 'approved net name')
    _names(list(set(plan['nets'].values()) | set(rails) | set(plan['bonds'])), 'approved net or rail names')
    _map(plan['wire_layers'], 'approved wire layers')
    for layer in plan['wire_layers'].values():
        _need(layer in ('core-wire', 'pad-wire'), 'approved wire layer')
    _record(plan['paths'], 'up down oe low', 'approved paths')
    for name, path in plan['paths'].items():
        _record(path, 'pins arc' if name in _CROSSINGS else 'pins', 'approved path')
        _names(path['pins'], 'approved path pins', _PIN, size=4 if name in _CROSSINGS else 2)
        if name in _CROSSINGS:
            _match(path['arc'], _NAME, 'approved Liberty arc')
    _map(plan['cases'], 'approved operating cases')
    for row in plan['cases'].values():
        _case(row, 'approved operating case')
        _need(row['cell_corner'] in kit['corner_map'].get(row['rc_corner'], []), 'unsupported RC/cell corner mapping')
    _need({row['cell_corner'] for row in plan['cases'].values()} == {kit['liberty_corner']},
          'operating cases must match the installed Liberty corner')
    _need({row['edge'] for row in plan['cases'].values()} == {'rise', 'fall'}, 'operating cases need both edges')
    return rails


def _die(die):
    _record(die, 'top gds_sha256 placements access labels components ports clamps', 'placed die')
    _match(die['top'], _NAME, 'placed top')
    _match(die['gds_sha256'], _DIGEST, 'placed GDS digest')
    _placements(die['placements'], 'observed placements')
    _map(die['access'], 'placed pin access', _PIN, empty=True)
    for access in die['access'].values():
        _record(access, 'at layer', 'placed pin access')
        _point(access['at'], 'placed pin access location')
        _match(access['layer'], r'metal[1-9][0-9]*', 'placed pin access layer')
    _map(die['labels'], 'placed labels', _PIN, empty=True)
    for label in die['labels'].values():
        _record(label, 'net at layer', 'placed label')
        _match(label['net'], _NAME, 'placed label')
        _point(label['at'], 'placed label location')
        _match(label['layer'], r'metal[1-9][0-9]*', 'placed label layer')
    _list(die['components'], 'placed components', empty=True)
    for component in die['components']:
        _names(component, 'placed component pins', _PIN)
    _map(die['ports'], 'observed external ports', empty=True)
    _names(list(die['ports'].values()), 'observed external pins', _PIN, empty=True)
    _map(die['clamps'], 'observed clamps', _PIN, empty=True)
    for ends in die['clamps'].values():
        # Ordered as upper diode cathode and lower diode anode.
        _names(ends, 'observed clamp endpoints', size=2)


def _cdl(cdl):
    _record(cdl, 'top source_sha256 ports instances', 'independent CDL')
    _match(cdl['top'], _NAME, 'CDL top')
    _match(cdl['source_sha256'], _DIGEST, 'CDL source digest')
    _names(cdl['ports'], 'CDL external ports', empty=True)
    _map(cdl['instances'], 'CDL instances')
    spellings = {port.casefold(): port for port in cdl['ports']}
    for row in cdl['instances'].values():
        _record(row, 'master nodes', 'CDL instance')
        _match(row['master'], _NAME, 'CDL master')
        _list(row['nodes'], 'CDL positional nodes')
        for node in row['nodes']:
            _match(node, _NAME, 'CDL node')
            _need(spellings.setdefault(node.casefold(), node) == node, 'CDL node spelling: case collision')


def _receipt(receipt, label, tool, inputs):
    _record(receipt, 'tool exit_code inputs data log sha256', label)
    _need(receipt['tool'] == tool, f'{label}: unexpected tool')
    _need(type(receipt['exit_code']) is int and receipt['exit_code'] == 0, f'{label}: tool exit code')
    _digest_map(receipt['inputs'], f'{label} input digests', inputs)
    for key, digest in inputs.items():
        _need(receipt['inputs'][key] == digest, f'{label}: {key} digest mismatch')
    _text(receipt['log'], f'{label} report')
    _match(receipt['sha256'], _DIGEST, f'{label} report digest')
    _need(receipt['sha256'] == _sha({key: val for key, val in receipt.items() if key != 'sha256'}),
          f'{label}: report digest mismatch')
    return receipt['data']


def _wire(row, where):
    _record(row, 'pins segments resistors caps_ff', where)
    _names(row['pins'], f'{where} endpoints', _PIN, size=2)
    _list(row['segments'], f'{where} physical segments')
    for segment in row['segments']:
        _record(segment, 'layer from to width_dbu', f'{where} physical segment')
        _match(segment['layer'], r'metal[1-9][0-9]*', where)
        _point(segment['from'], where)
        _point(segment['to'], where)
        _number(segment['width_dbu'], where, 1, integer=True)
        x1, y1 = segment['from']
        x2, y2 = segment['to']
        _need((x1 == x2) != (y1 == y2), f'{where}: non-Manhattan or empty segment')
    node = rf'(?:{_PIN}|n[0-9]+)'
    _map(row['caps_ff'], f'{where} ground capacitances', node)
    for cap in row['caps_ff'].values():
        _number(cap, f'{where} capacitance', 1e-12)
    _list(row['resistors'], f'{where} resistors')
    adjacent = defaultdict(set)
    for resistor in row['resistors']:
        _list(resistor, f'{where} resistor', size=3)
        a, b, ohm = resistor
        _names([a, b], f'{where} resistor endpoints', node, size=2)
        _number(ohm, f'{where} resistance', 1e-12)
        adjacent[a].add(b)
        adjacent[b].add(a)
    nodes = set(row['pins']) | row['caps_ff'].keys()
    _need(nodes <= adjacent.keys(), f'{where}: RC graph endpoints or orphan nodes')
    _need({node for node in adjacent if '.' in node} == set(row['pins']), f'{where}: extra RC pin node')
    seen = set()
    pending = [row['pins'][0]]
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(adjacent[node] - seen)
    _need(seen == adjacent.keys(), f'{where}: disconnected RC graph')


def _source(data, where, kind):
    fields = 'method corner units pin_capacitance netlist_sha256 layout_sha256 export_sha256 wires'
    _record(data, fields,
            where, 'release netlist_nets' if kind == 'routed-extraction' else '')
    _need(data['method'] == kind, f'{where}: actual {kind} required')
    _need(data['units'] == _UNITS, f'{where}: RC units')
    _need(data['pin_capacitance'] == 'excluded', f'{where}: RC must exclude Liberty pin capacitance')
    _match(data['corner'], _NAME, f'{where} RC corner')
    for field in ('netlist_sha256', 'layout_sha256', 'export_sha256'):
        _match(data[field], _DIGEST, f'{where} {field}')
    _map(data['wires'], f'{where} wire inventory', empty=kind == 'pad-extraction')
    for row in data['wires'].values():
        _wire(row, where)
    if kind == 'routed-extraction':
        _need(data.get('release') == '1.5', 'routed RC release')
        nets = data.get('netlist_nets')
        _map(nets, 'routed netlist endpoints')
        _need(nets.keys() == data['wires'].keys(), 'routed export/netlist net inventory mismatch')
        for name, pins in nets.items():
            _names(pins, 'routed netlist endpoints', _PIN, size=2)
            _need(set(pins) == set(data['wires'][name]['pins']), 'routed export/netlist endpoint mismatch')
        _names([pin for pins in nets.values() for pin in pins], 'routed netlist pin inventory', _PIN)


def _measurements(sta, bench):
    _record(sta, 'units paths', 'STA measurements', 'sensitivity')
    _record(bench, 'units paths rails_v', 'extracted bench measurements', 'sensitivity')
    _need(sta['units'] == {'delay': 'ps', 'load': 'fF'}, 'STA units')
    _need(bench['units'] == {'delay': 'ps', 'level': 'V'}, 'extracted bench units')
    _map(bench['rails_v'], 'measured rails', empty=True)
    for voltage in bench['rails_v'].values():
        _number(voltage, 'measured rail voltage', -100, 100)
    for report, where, fields in (
        (sta, 'STA', 'conditions pins arc when wire_loads load_ff delay_ps logic'),
        (bench, 'extracted bench', 'conditions pins delay_ps level_v'),
    ):
        _map(report['paths'], f'{where} paths', empty=True)
        for cases in report['paths'].values():
            _map(cases, f'{where} path cases', empty=True)
            for row in cases.values():
                _record(row, fields, f'{where} path case')
                _case(row['conditions'], f'{where} conditions')
                _names(row['pins'], f'{where} path pins', _PIN, size=4)
                _number(row['delay_ps'], f'{where} path delay', 1e-9)
                if report is sta:
                    _match(row['arc'], _NAME, 'STA Liberty arc')
                    _text(row['when'], 'STA Liberty condition')
                    _need(row['logic'] in ('high', 'low'), 'STA final logic')
                    _number(row['load_ff'], 'STA annotated load')
                    _list(row['wire_loads'], 'STA wire loads', empty=True)
                    for load in row['wire_loads']:
                        _record(load, 'wire ff', 'STA wire load')
                        _match(load['wire'], _NAME, 'STA wire load')
                        _number(load['ff'], 'STA wire load')
                else:
                    _number(row['level_v'], 'extracted final level', -100, 100)
    sensitivity_fields = 'path case wire conditions layout_sha256 export_sha256'
    for report, fields in ((sta, 'delay_ps'), (bench, 'delay_ps variant')):
        sensitivity = report.get('sensitivity')
        if sensitivity is None:
            continue
        _record(sensitivity, f'{sensitivity_fields} {fields}', 'wire sensitivity record')
        for key in ('path', 'case', 'wire'):
            _match(sensitivity[key], _NAME, 'wire sensitivity record')
        for key in ('layout_sha256', 'export_sha256'):
            _match(sensitivity[key], _DIGEST, 'wire sensitivity artifact')
        _case(sensitivity['conditions'], 'wire sensitivity conditions')
        _number(sensitivity['delay_ps'], 'wire sensitivity delay', 1e-9)
        if report is bench:
            _wire(sensitivity['variant'], 'wire sensitivity variant')
    if sta.get('sensitivity') is not None and bench.get('sensitivity') is not None:
        _need(all(sta['sensitivity'][key] == bench['sensitivity'][key] for key in sensitivity_fields.split()),
              'wire sensitivity evidence binding mismatch')


def _manifest(manifest, bindings):
    _record(manifest, 'scope bindings ownership unresolved_limits rebuild checks', 'handoff manifest',
            'legacy_preserved')
    _need(manifest['scope'] == 'small-ring', 'handoff scope must be small-ring')
    _digest_map(manifest['bindings'], 'handoff binding digests', bindings)
    _need(manifest['bindings'] == bindings, 'handoff binding digest mismatch')
    _list(manifest['ownership'], 'RC ownership ledger', empty=True)
    for row in manifest['ownership']:
        _record(row, 'owner id', 'RC ownership entry')
        _need(row['owner'] in ('cell-liberty', 'core-wire', 'pad-wire'), 'RC ownership layer')
        _match(row['id'], _NAME, 'RC ownership identity')
    if 'legacy_preserved' in manifest:
        _boolean(manifest['legacy_preserved'], 'legacy assembler preservation')
    for field in ('unresolved_limits', 'rebuild'):
        _list(manifest[field], f'handoff {field}')
        for item in manifest[field]:
            _text(item, f'handoff {field}')
    _names(manifest['checks'], 'handoff rerun checks', r'[a-z][a-z-]*')
    _need(set(manifest['checks']) == _CHECKS, 'handoff rerun check coverage')


def _installed_pins(instances, kit, where):
    pins = {}
    for instance, row in instances.items():
        spec = kit['masters'].get(row['master'])
        _need(spec is not None, f'{where}: master missing from installed kit')
        pins.update({f"{instance}.{pin['name']}": pin for pin in spec['pins']})
    return pins


def _validate(bundle):
    fields = 'schema_version expected kit plan die cdl routed_rc pad_rc drc lvs sta bench handoff'
    _record(bundle, fields, 'bundle')
    _need(type(bundle['schema_version']) is int and bundle['schema_version'] == 1, 'schema version')
    expected = bundle['expected']
    _digest_map(expected, 'expected inputs', ('manifest', 'kit', 'tool_lock', 'plan', 'cdl', 'routed_rc',
                                              'pad_rc', 'lvs'))
    kit, plan, die, cdl = (bundle[key] for key in ('kit', 'plan', 'die', 'cdl'))
    _kit(kit)
    rails = _plan(plan, kit)
    _die(die)
    _cdl(cdl)
    pins = _installed_pins(plan['placements'], kit, 'approved plan')
    _installed_pins(die['placements'], kit, 'placed die')
    _installed_pins(cdl['instances'], kit, 'independent CDL')
    for row in cdl['instances'].values():
        _need(len(row['nodes']) == len(kit['masters'][row['master']]['pins']), 'CDL installed pin order or count')

    common = {'manifest': kit['manifest_sha256'], 'kit': _sha(kit), 'tool_lock': kit['tool_lock'],
              'plan': _sha(plan), 'bond_map': _sha(plan['bonds'])}
    physical = dict(common, die=_sha(die), gds=die['gds_sha256'], cdl=_sha(cdl), cdl_source=cdl['source_sha256'])
    for name, digest in (common | {'cdl': physical['cdl']}).items():
        if name in expected:
            _need(expected[name] == digest, f'expected {name} digest mismatch')

    routed = _receipt(bundle['routed_rc'], 'routed RC', 'zpdk45-routed-rc', common)
    pad = _receipt(bundle['pad_rc'], 'pad RC', 'zpdk45-pex', physical)
    _source(routed, 'routed RC', 'routed-extraction')
    _source(pad, 'pad RC', 'pad-extraction')
    _need(pad['layout_sha256'] == physical['gds'], 'pad RC GDS digest mismatch')
    _need(pad['netlist_sha256'] == physical['cdl_source'], 'pad RC CDL digest mismatch')
    _need({row['rc_corner'] for row in plan['cases'].values()} == {routed['corner']} == {pad['corner']},
          'RC export corner mismatch')

    for name, tool in (('drc', 'klayout-drc'), ('lvs', 'klayout-lvs')):
        data = _receipt(bundle[name], name.upper(), tool, physical)
        _record(data, 'passed', name.upper())
        _boolean(data['passed'], f'{name.upper()} verdict')

    for name, label in (('routed_rc', 'routed RC'), ('pad_rc', 'pad RC'), ('lvs', 'LVS')):
        _need(bundle[name]['sha256'] == expected[name], f'expected {label} digest mismatch')

    liberty = _sha({master: spec['views']['liberty'] for master, spec in kit['masters'].items()})
    electrical = dict(physical, routed_rc=bundle['routed_rc']['sha256'], pad_rc=bundle['pad_rc']['sha256'],
                      spef=routed['export_sha256'], pad_export=pad['export_sha256'],
                      liberty=liberty, models=_sha(kit['models']))
    sta = _receipt(bundle['sta'], 'STA', 'opensta', electrical)
    bench = _receipt(bundle['bench'], 'extracted bench', 'ngspice', electrical)
    _measurements(sta, bench)
    for report, label in ((sta, 'STA'), (bench, 'extracted bench')):
        _need(report['paths'].keys() == _CROSSINGS.keys(), f'{label}: crossing path evidence coverage')
        for rows in report['paths'].values():
            _need(rows.keys() == plan['cases'].keys(), f'{label}: operating case evidence coverage')
            for name, row in rows.items():
                _need(row['conditions'] == plan['cases'][name], f'{label}: operating conditions mismatch')
        if report.get('sensitivity') is not None:
            row = report['sensitivity']
            _need(row['conditions'] == plan['cases'].get(row['case']), f'{label}: sensitivity conditions mismatch')
    manifest_bindings = dict(electrical, drc=bundle['drc']['sha256'], lvs=bundle['lvs']['sha256'],
                             sta=bundle['sta']['sha256'], bench=bundle['bench']['sha256'])
    _manifest(bundle['handoff'], manifest_bindings)
    return pins, rails


def _ring(plan, die, masters, pins, rails):
    slots = plan['slots']
    breakers = {i for i, bank in enumerate(slots) if bank == 'breaker'}
    _check(len(breakers) == 2 and set(slots) == {'core', 'io', 'breaker'}, 'ring needs two banks and two breakers')
    _check(all({slots[i - 1], slots[(i + 1) % len(slots)]} == _BANKS.keys() for i in breakers),
           'breaker slots must separate different banks')
    _check(all(bank == 'breaker' or slots[i - 1] in (bank, 'breaker') for i, bank in enumerate(slots)),
           'bank discontinuity at breaker slots')

    for placements in (plan['placements'], die['placements']):
        coverage = Counter(slot for row in placements.values() for slot in row['slots'])
        for instance, row in placements.items():
            is_breaker = masters[row['master']]['kind'] == 'breaker'
            footprint = set(row['slots'])
            if is_breaker or footprint & breakers:
                _check(is_breaker and len(footprint) == 1 and footprint <= breakers,
                       f'breaker slot bridged or misplaced at {instance}')
        _check(all(coverage[slot] == 1 for slot in breakers), 'breaker slot missing or overlapped')
        _check(coverage == Counter(range(len(slots))), 'ring slot coverage')

    _check(die['top'] == plan['top'] and die['placements'] == plan['placements'], 'placed topology or geometry')
    corners = Counter()
    width, height = plan['size_dbu']
    for instance, row in die['placements'].items():
        _, _, x2, y2 = row['box']
        _check(x2 <= width and y2 <= height, f'placement outside die at {instance}')
        spec = masters[row['master']]
        _check(bool(row['slots']) == (spec['kind'] in ('corner', 'pad', 'feed', 'filler', 'breaker')),
               f'ring slot or interior role at {instance}')
        for slot in row['slots']:
            if slot not in breakers:
                _check(all(pin['bank'] == slots[slot] for pin in spec['pins']), 'ring cell outside its bank')
        if spec['kind'] == 'breaker':
            domains = {(pin['bank'], pin['role']) for pin in spec['pins']}
            _check(domains == {(bank, role) for bank in _BANKS for role in ('power', 'ground')},
                   'breaker slots need isolated rail ends for each bank')
        if spec['kind'] == 'corner':
            corners[row['rotation']] += 1
    _check(corners == Counter(_ROTATIONS), 'ring corner coverage')
    boxes = [row['box'] for row in die['placements'].values()]
    for i, (x1, y1, x2, y2) in enumerate(boxes):
        _check(all(x1 >= u2 or u1 >= x2 or y1 >= v2 or v1 >= y2 for u1, v1, u2, v2 in boxes[i + 1:]),
               'overlapping placed geometry')

    nets = plan['nets']
    _check(nets.keys() == pins.keys(), 'approved pin connectivity coverage')
    _check(die['labels'].keys() == die['access'].keys() == pins.keys(), 'placed label or pin access coverage')
    for pin, spec in pins.items():
        label = die['labels'][pin]
        _check(die['access'][pin] == {key: label[key] for key in ('at', 'layer')},
               f'placed label misses pin access at {pin}')
        instance = pin.split('.')[0]
        x1, y1, x2, y2 = die['placements'][instance]['box']
        x, y = label['at']
        _check(x1 <= x <= x2 and y1 <= y <= y2, f'placed label outside pin geometry at {pin}')
        if spec['role'] in ('power', 'ground'):
            mapped = plan['banks'][spec['bank']][spec['role']]
            _check(nets[pin] == label['net'] == mapped, f'rail confinement at {pin}')
        else:
            _check(nets[pin] not in rails, f'signal pin on a bank rail at {pin}')

    for bank, spec in plan['banks'].items():
        for role in ('power', 'ground'):
            pin = spec[role + '_feed']
            instance = pin.split('.')[0]
            _check(pin in pins and pins[pin]['role'] == role and pins[pin]['bank'] == bank
                   and masters[die['placements'][instance]['master']]['kind'] == 'feed'
                   and die['placements'][instance]['slots'] and plan['bonds'].get(spec[role]) == pin,
                   f'{bank} bank {role} rail feed')

    _check(all(pin in pins and nets[pin] == port for port, pin in plan['bonds'].items())
           and {pin for pin, spec in pins.items() if spec['role'] == 'plate'} <= set(plan['bonds'].values())
           and die['ports'] == plan['bonds'], 'external ports or bond map')
    clamps = {}
    for instance, row in die['placements'].items():
        for plate, ends in masters[row['master']]['clamps'].items():
            clamps[f'{instance}.{plate}'] = [nets[f'{instance}.{pin}'] for pin in ends]
    _check(die['clamps'] == clamps, 'pad clamping endpoints')


def _crossings(plan, die, masters, pins):
    nets = plan['nets']
    used = set()
    for name, path in plan['paths'].items():
        ends = path['pins']
        _check(not used.intersection(ends), f'{name}: crossing paths share a signal pin')
        used.update(ends)
        _check(all(pin in pins for pin in ends), f'{name}: unknown crossing pin')
        if name == 'low':
            banks, roles = ('core', 'core'), ('output', 'input')
            kinds = [masters[die['placements'][pin.split('.')[0]]['master']]['kind'] for pin in ends]
            _check(sorted(kinds) == ['logic', 'pad'], 'low bank needs an ordinary pad signal')
        else:
            source_bank, sink_bank = _CROSSINGS[name]
            banks = (source_bank, source_bank, sink_bank, sink_bank)
            roles = ('output', 'input', 'output', 'enable' if name == 'oe' else 'input')
            instances = [pin.split('.')[0] for pin in ends]
            specs = [masters[die['placements'][instance]['master']] for instance in instances]
            expected_kinds = ('pad', 'down', 'down', 'logic') if name == 'down' else ('logic', 'up', 'up', 'pad')
            _check(tuple(spec['kind'] for spec in specs) == expected_kinds and instances[1] == instances[2],
                   f'{name}: voltage-domain shifter path')
            arc = specs[1]['arcs'].get(path['arc'])
            _check(arc is not None and [arc['from'], arc['to']] == [pin.split('.')[1] for pin in ends[1:3]],
                   f'{name}: approved Liberty arc wiring')
        _check(all((pins[pin]['bank'], pins[pin]['role']) == (bank, role)
                   for pin, bank, role in zip(ends, banks, roles, strict=True)), f'{name}: voltage-domain pin roles')
        pad_end = ends[0] if name == 'down' else ends[-1]
        instance, name_on_pad = pad_end.split('.')
        spec = masters[die['placements'][instance]['master']]
        expected_pad_arcs = {(plate, name_on_pad) if name == 'down' else (name_on_pad, plate)
                             for plate in spec['clamps']}
        _check(any((arc['from'], arc['to']) in expected_pad_arcs for arc in spec['arcs'].values()),
               f'{name}: missing pad Liberty arc')
        for source, sink in zip(ends[::2], ends[1::2], strict=True):
            _check(nets[source] == nets[sink] == die['labels'][source]['net'] == die['labels'][sink]['net'],
                   f'{name}: voltage-domain crossing bypass or broken signal route')

    terminals = defaultdict(list)
    for pin, net in nets.items():
        if pins[pin]['role'] not in ('power', 'ground'):
            terminals[net].append(pin)
    signals = {}
    for net, ends in terminals.items():
        _check(len({pins[pin]['bank'] for pin in ends}) == 1, f'{net}: voltage-domain confinement')
        routed_ends = [pin for pin in ends if pins[pin]['role'] != 'plate']
        if len(routed_ends) > 1:
            _check(sum(pins[pin]['role'] == 'output' for pin in routed_ends) == 1, f'{net}: signal driver count')
        if routed_ends:
            signals[net] = routed_ends
    return signals


def _connectivity(plan, die, cdl, masters, rails):
    expected = defaultdict(list)
    for pin, net in plan['nets'].items():
        expected[net].append(pin)
    actual = Counter(frozenset(pins) for pins in die['components'])
    for rail in rails:
        _check(frozenset(expected[rail]) in actual, f'rail confinement or interrupted segment at {rail}')
    _check(actual == Counter(frozenset(pins) for pins in expected.values()), 'placed connected components')
    _check(all(label['net'] == plan['nets'][pin] for pin, label in die['labels'].items()), 'placed net labels')
    nets_at = {}
    for pin, access in die['access'].items():
        location = (*access['at'], access['layer'])
        net = plan['nets'][pin]
        _check(nets_at.setdefault(location, net) == net, f'conflicting physical nets at shared pin access: {pin}')
    _check(cdl['top'] == plan['top'] and set(cdl['ports']) == plan['bonds'].keys(), 'CDL top or external ports')
    reference = {}
    for instance, row in plan['placements'].items():
        names = [pin['name'] for pin in masters[row['master']]['pins']]
        reference[instance] = {'master': row['master'],
                               'nodes': [plan['nets'][f'{instance}.{pin}'] for pin in names]}
    _check(cdl['instances'] == reference, 'independent CDL positional connectivity')


def _wire_geometry(row, pins_at, size):
    segments = row['segments']
    first, last = (tuple(point) for point in pins_at)
    # Joins at a normalized coordinate may include a via verified by extraction.
    return (all(x <= size[0] and y <= size[1] for segment in segments for x, y in (segment['from'], segment['to']))
            and (tuple(segments[0]['from']), tuple(segments[-1]['to'])) in ((first, last), (last, first))
            and all(left['to'] == right['from'] for left, right in zip(segments, segments[1:])))


def _ownership(bundle, signals):
    plan, die = bundle['plan'], bundle['die']
    masters = bundle['kit']['masters']
    core, pad = (bundle[key]['data']['wires'] for key in ('routed_rc', 'pad_rc'))
    wired = {net for net, ends in signals.items() if len(ends) > 1}
    _check(wired == plan['wire_layers'].keys() and wired == core.keys() | pad.keys()
           and not core.keys() & pad.keys(), 'RC ownership dropped or double-counted interface wire')
    _check(all(len(signals[net]) == 2 for net in wired), 'interface RC needs two routed endpoints')
    expected = Counter()
    for master in {row['master'] for row in die['placements'].values()}:
        if masters[master]['arcs']:
            expected['cell-liberty', master] = 1
    for layer, inventory in (('core-wire', core), ('pad-wire', pad)):
        _check(inventory, f'RC ownership missing {layer}')
        for net, row in inventory.items():
            _check(plan['wire_layers'][net] == layer, f'{net}: incorrect RC ownership layer')
            _check(set(row['pins']) == set(signals[net]), f'{net}: RC endpoint binding')
            _check(_wire_geometry(row, [die['labels'][pin]['at'] for pin in row['pins']], plan['size_dbu']),
                   f'{net}: routed geometry misses RC endpoints')
            expected[layer, net] = 1
    ledger = Counter((row['owner'], row['id']) for row in bundle['handoff']['ownership'])
    _check(ledger == expected, 'RC ownership ledger dropped or double-counted contribution')
    return core | pad


def _cap(wire):
    return math.fsum(wire['caps_ff'].values())


def _delays_agree(sta, bench):
    tolerance = max(_DELAY_PS, _DELAY_FRACTION * bench)
    return bench - tolerance <= sta <= bench + tolerance


def _timing(bundle, pins, wires):
    plan = bundle['plan']
    sta, bench = (bundle[key]['data'] for key in ('sta', 'bench'))
    rail_voltages = {spec[role]: spec[key] for spec in plan['banks'].values()
                     for role, key in (('power', 'voltage'), ('ground', 'reference_v'))}
    _check(bench['rails_v'].keys() == rail_voltages.keys(), 'bench rail confinement and reference coverage')
    tolerance = Decimal(str(_LEVEL_V))
    _check(all(abs(Decimal(str(bench['rails_v'][rail])) - Decimal(str(voltage))) <= tolerance
               for rail, voltage in rail_voltages.items()),
           'bench rail confinement and reference voltage')
    _check(bench['rails_v'][plan['banks']['core']['ground']] == bench['rails_v'][plan['banks']['io']['ground']],
           'bench ground references must be equal potential')

    path_wires = {}
    for name, (_, sink_bank) in _CROSSINGS.items():
        path = plan['paths'][name]
        ends = path['pins']
        instance = ends[1].split('.')[0]
        master = plan['placements'][instance]['master']
        arc_condition = bundle['kit']['masters'][master]['arcs'][path['arc']]['when']
        nets = [plan['nets'][pin] for pin in ends[::2]]
        path_wires[name] = nets
        for case, conditions in plan['cases'].items():
            timing, measured = sta['paths'][name][case], bench['paths'][name][case]
            _check(timing['pins'] == measured['pins'] == ends, f'{name}/{case}: STA or extracted path endpoints')
            _check(timing['arc'] == path['arc'] and timing['when'] == arc_condition,
                   f'{name}/{case}: wrong Liberty arc')
            loads = timing['wire_loads']
            _check(Counter(row['wire'] for row in loads) == Counter(nets),
                   f'{name}/{case}: RC annotation dropped or double-counted interface wire')
            _check(all(math.isclose(row['ff'], _cap(wires[row['wire']]), rel_tol=1e-9, abs_tol=1e-9)
                       for row in loads), f'{name}/{case}: STA annotated wire load attribution')
            expected_load = math.fsum([*(_cap(wires[net]) for net in nets),
                                       *(pins[pin]['cap_ff'] for pin in ends[1::2]), conditions['load_ff']])
            _check(math.isclose(timing['load_ff'], expected_load, rel_tol=1e-9, abs_tol=1e-9),
                   f'{name}/{case}: STA total annotated load')
            _check(_delays_agree(timing['delay_ps'], measured['delay_ps']), f'{name}/{case}: STA vs extracted delay')
            high = conditions['edge'] == 'rise'
            expected_v = _BANKS[sink_bank] if high else 0
            _check((timing['logic'] == ('high' if high else 'low'))
                   and expected_v - _LEVEL_V <= measured['level_v'] <= expected_v + _LEVEL_V,
                   f'{name}/{case}: STA vs extracted level')
    _sensitivity(bundle, sta, bench, wires, path_wires)


def _wire_length(wire):
    # Count the union of collinear centerlines separately on each metal layer.
    lines = defaultdict(list)
    for segment in wire['segments']:
        x1, y1 = segment['from']
        x2, y2 = segment['to']
        layer = segment['layer']
        if x1 == x2:
            lines[layer, 'vertical', x1].append((min(y1, y2), max(y1, y2)))
        else:
            lines[layer, 'horizontal', y1].append((min(x1, x2), max(x1, x2)))
    length = 0
    for intervals in lines.values():
        covered_end = 0
        for start, end in sorted(intervals):
            length += max(0, end - max(start, covered_end))
            covered_end = max(covered_end, end)
    return length


def _sensitivity(bundle, sta, bench, wires, path_wires):
    row = bench.get('sensitivity')
    _check(row is not None and sta.get('sensitivity') is not None, 'missing wire sensitivity record')
    path, case, net = (row[key] for key in ('path', 'case', 'wire'))
    _check(net in path_wires.get(path, ()) and case in sta['paths'][path], 'wire sensitivity path binding')
    base, variant = wires[net], row['variant']
    rc = 'routed_rc' if net in bundle['routed_rc']['data']['wires'] else 'pad_rc'
    source = bundle[rc]['data']

    # The control lengthens a route with its terminals, corner and stimulus fixed.
    labels = bundle['die']['labels']
    _check(row['layout_sha256'] != source['layout_sha256'] and row['export_sha256'] != source['export_sha256']
           and set(variant['pins']) == set(base['pins'])
           and _wire_geometry(variant, [labels[pin]['at'] for pin in base['pins']], bundle['plan']['size_dbu'])
           and _wire_length(variant) > _wire_length(base), 'wire sensitivity physical change')
    _check(_cap(variant) > _cap(base)
           and math.fsum(r[2] for r in variant['resistors']) > math.fsum(r[2] for r in base['resistors']),
           'wire sensitivity extracted RC change')
    delay_sta, delay_bench = sta['sensitivity']['delay_ps'], row['delay_ps']
    _check(delay_sta - sta['paths'][path][case]['delay_ps'] >= _SENSITIVITY_PS
           and delay_bench - bench['paths'][path][case]['delay_ps'] >= _SENSITIVITY_PS
           and _delays_agree(delay_sta, delay_bench), 'wire sensitivity delay change')


def _score(bundle, pins, rails):
    plan, die, cdl = (bundle[key] for key in ('plan', 'die', 'cdl'))
    masters = bundle['kit']['masters']
    _ring(plan, die, masters, pins, rails)
    signals = _crossings(plan, die, masters, pins)
    _connectivity(plan, die, cdl, masters, rails)
    for check in ('drc', 'lvs'):
        _check(bundle[check]['data']['passed'], f'{check.upper()} failed with a clean tool exit')
    wires = _ownership(bundle, signals)
    _timing(bundle, pins, wires)
    _check(bundle['handoff'].get('legacy_preserved') is True, 'missing legacy assembler preservation')


def verify(bundle) -> HandoffVerdict:
    """Score a dict or UTF-8 JSON document. Invalid evidence has priority."""
    try:
        bundle = _decode(bundle)
        pins, rails = _validate(bundle)
        _score(bundle, pins, rails)
    except _Invalid as error:
        return HandoffVerdict(2, str(error))
    except _Failure as error:
        return HandoffVerdict(1, str(error))
    except UnicodeError:
        return HandoffVerdict(2, 'non-UTF-8 evidence')
    except (RecursionError, json.JSONDecodeError):
        return HandoffVerdict(2, 'malformed or deeply nested JSON')
    except Exception:
        return HandoffVerdict(2, 'malformed evidence')
    return HandoffVerdict(0, 'small-ring handoff passed')
