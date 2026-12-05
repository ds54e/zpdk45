# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify a miniature 2.0 die handoff against a separately selected release.

The bundle contains handoff.json and its declared views. The trusted selection
directory contains selection.json, its pinned intent and bound, the kit and
tool records, source inputs and installed views. The default is bundle/selected
for local fixtures. Select an independent directory to verify a supplied bundle.

Schema 1 uses keyed view receipts, instance names and scalar net names. A net
can contain a bus index. Pin lists keep the master's positional CDL order. The
independent intent declares ring rules, intended connections and per-element
RC ownership. The handoff records placement and route waypoints in integer DBU
and names all observed owners for every load and route. The result selects a
bound, a run case and an exact extraction receipt against a particular layout.
The rc_selection_sha256 field hashes the canonical JSON object keyed by the
selected RC view name with its full receipt as the value.

Layout and extraction files are identified by bytes and receipt roles. The
contract checks the accompanying placement and routes and reads the positional
CDL connections. A clean fixture leaves the release status unavailable.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys

from generators.klayout.netlist_ref import guarded_contracts, subcircuits
from generators.top.description import ROTATIONS, SIDES, block_bounds, route_paths

RELEASE = '2.0'
MAX_JSON = 1 << 20
MAX_DEPTH = 24
MAX_DBU = (1 << 31) - 1
COMPONENTS = {'top', 'ldo', 'sram', 'converter', 'pad_ring'}
RAIL_ROLES = ('producers', 'consumers', 'returns', 'wells', 'clamps', 'pads')
IDENT = r'[a-zA-Z][a-zA-Z0-9_]{0,95}'
BIT = IDENT + r'(?:\[(?:0|[1-9][0-9]{0,8})\])?'
CDL_NODE = rf'(?:{BIT}|0)'
CDL_TERMINALS = {'r': 2, 'l': 2, 'v': 2, 'c': 2, 'd': 2, 'm': 4}
CDL_CONDUCTORS = {'r', 'l', 'v'}
CDL_CONDUCTIVE_PASSIVES = {'res_poly', 'ind_spiral'}
CDL_PASSIVES = CDL_CONDUCTIVE_PASSIVES | {'cap_mom', 'dio_np', 'dio_pn', 'var_nmos'}
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
UNITS = {
    'delay': {'s', 'ns', 'ps'}, 'capacitance': {'F', 'fF', 'pF'},
    'resistance': {'ohm', 'kohm'}, 'voltage': {'V', 'mV'},
    'current': {'A', 'mA', 'uA'}, 'power': {'W', 'mW'}, 'energy': {'J', 'pJ'},
}


class InvalidInput(ValueError):
    """Invalid schema or untrusted identity."""


def require(condition, at, message):
    if not condition:
        raise InvalidInput(f'{at}: {message}')


def fields(value, at, required, optional=''):
    required = set(required.split())
    require(isinstance(value, dict), at, 'expected an object')
    missing = required - value.keys()
    extra = value.keys() - required - set(optional.split())
    require(not missing, at, f'missing fields {", ".join(sorted(missing))}')
    require(not extra, at, f'unexpected fields {", ".join(sorted(extra))}')


def array(value, at, *, size=None):
    require(isinstance(value, list), at, 'expected an array')
    require(size is None or len(value) == size, at, f'expected {size} entries')
    return value


def token(value, pattern, at):
    require(isinstance(value, str) and re.fullmatch(pattern, value), at, f'invalid name or value {value!r}')
    return value


def digest_hex(value, at):
    return token(value, r'[0-9a-f]{64}', at)


def integer(value, at, low=-MAX_DBU):
    require(type(value) is int and low <= value <= MAX_DBU, at, 'expected a bounded integer')
    return value


def coordinates(value, at, size):
    return tuple(integer(v, f'{at}[{i}]') for i, v in enumerate(array(value, at, size=size)))


def decimal(value, at):
    if isinstance(value, str):
        require(len(value) <= 72, at, 'decimal is too long')
        token(value, NUMBER, at)
    else:
        require(type(value) in (Decimal, int), at, 'expected a decimal')
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise InvalidInput(f'{at}: decimal is out of range') from None
    _, digits, exponent = result.as_tuple()
    require(result.is_finite() and len(digits) <= 64 and abs(exponent) <= 100
            and abs(result.adjusted()) <= 100, at, 'decimal is non-finite or out of range')
    return result


def json_record(raw, at):
    """Check bytes and nesting before calling the decoder."""
    require(len(raw) <= MAX_JSON, at, 'JSON exceeds 1 MiB')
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
            require(depth <= MAX_DEPTH, at, 'JSON nesting exceeds 24')
        elif byte in (93, 125):
            depth -= 1
            require(depth >= 0, at, 'unbalanced JSON')

    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, at, f'duplicate JSON key {key!r}')
            result[key] = value
        return result

    def whole(value):
        require(len(value.lstrip('-')) <= 64, at, 'integer is out of range')
        return int(value)

    def constant(value):
        raise InvalidInput(f'{at}: non-finite number {value}')

    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_int=whole,
                          parse_float=lambda value: decimal(value, at), parse_constant=constant)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise InvalidInput(f'{at}: malformed JSON: {error}') from None


def relative_path(value, at):
    require(isinstance(value, str) and len(value) <= 4096, at, 'invalid path length')
    token(value, r'[A-Za-z0-9_.-]{1,255}(?:/[A-Za-z0-9_.-]{1,255})*', at)
    require(not {'.', '..'}.intersection(value.split('/')), at, 'unsafe relative path')
    return value


@contextmanager
def directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular_file(root, path, at):
    """Resolve each component beneath the open root without following symlinks."""
    with ExitStack() as stack:
        parts = relative_path(path, at).split('/')
        try:
            for part in parts[:-1]:
                root = stack.enter_context(directory(part, root))
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        except OSError as error:
            raise InvalidInput(f'{at}: cannot open {path}: {error.strerror}') from None
        with os.fdopen(fd, 'rb') as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), at, f'{path} is not a regular file')
            yield stream


def read_json(root, path):
    with regular_file(root, path, path) as stream:
        return json_record(stream.read(MAX_JSON + 1), path)


def checked_file(root, entry, at, *, keep=False):
    path = entry['path']
    with regular_file(root, path, at) as stream:
        if path.endswith('.json'):
            raw = stream.read(MAX_JSON + 1)
            parsed = json_record(raw, at)
        elif keep:
            raw = stream.read()
            parsed = raw
        else:
            raw = None
            parsed = None
        actual = sha256(raw).hexdigest() if raw is not None else _stream_digest(stream)
    require(actual == entry['sha256'], at, f'{path}: digest mismatch')
    return parsed


def _stream_digest(stream):
    digest = sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b''):
        digest.update(chunk)
    return digest.hexdigest()


class Schema:
    """Validate input types and reject ambiguous case across declarations and references."""

    def __init__(self):
        self.spellings = {}

    def name(self, value, at, space, pattern=IDENT):
        return self.spelling(token(value, pattern, at), at, space)

    def spelling(self, value, at, space):
        previous = self.spellings.setdefault((space, value.lower()), value)
        require(value == previous, at, f'case collision between {previous} and {value}')
        return value

    def endpoint(self, value, at):
        token(value, IDENT + r'\.' + BIT, at)
        instance, pin = value.split('.')
        self.name(instance, at, 'instance')
        self.name(pin, at, ('pin', instance), BIT)
        return value

    def distinct(self, value, at, validate):
        seen = set()
        for item in array(value, at):
            item = validate(item, at)
            require(item not in seen, at, f'duplicate entry {item}')
            seen.add(item)

    def table(self, value, at, space, validate, *, pattern=None):
        require(isinstance(value, dict), at, 'expected a keyed object')
        pattern = pattern or (BIT if space == 'net' else IDENT)
        for key, item in value.items():
            label = f'{at}.{key}'
            self.name(key, label, space, pattern)
            validate(item, label)

    def opens(self, value, at):
        require(isinstance(value, dict), at, 'expected pin reasons')
        for pin, reason in value.items():
            self.endpoint(pin, at)
            require(isinstance(reason, str) and reason.strip(), f'{at}.{pin}', 'missing open reason')

    def pad(self, value, at):
        fields(value, at, 'side slot label')
        token(value['side'], '|'.join(SIDES), f'{at}.side')
        integer(value['slot'], f'{at}.slot', 0)
        self.name(value['label'], f'{at}.label', 'net', BIT)

    def geometry(self, value, *, rules=False):
        at = 'intent.geometry' if rules else 'handoff.geometry'
        fields(value, at, 'units dbu_nm grid die' + (' pitch clearance plate_center metals' if rules else ''))
        require(value['units'] == 'dbu', f'{at}.units', 'expected dbu')
        require(decimal(value['dbu_nm'], f'{at}.dbu_nm') > 0, f'{at}.dbu_nm', 'expected positive DBU size')
        integer(value['grid'], f'{at}.grid', 1)
        require(all(v > 0 for v in coordinates(value['die'], f'{at}.die', 2)), at, 'invalid die dimensions')
        if rules:
            integer(value['pitch'], f'{at}.pitch', 1)
            integer(value['clearance'], f'{at}.clearance', 0)
            coordinates(value['plate_center'], f'{at}.plate_center', 2)
            self.distinct(value['metals'], f'{at}.metals', lambda v, a: token(v, IDENT, a))
            require(len(value['metals']) >= 2, at, 'at least two routing metals are required')

    def shift(self, value, at):
        fields(value, at, 'input output from_domain to_domain')
        for key in ('input', 'output'):
            self.endpoint(value[key], f'{at}.{key}')
        for key in ('from_domain', 'to_domain'):
            self.name(value[key], f'{at}.{key}', 'domain')

    def electrical(self, value, at, *, observed=False):
        fields(value, at, 'domains rails signals shifters')
        node = CDL_NODE if observed else BIT

        def domain(item, label):
            fields(item, label, 'supply return')
            for key in ('supply', 'return'):
                self.name(item[key], f'{label}.{key}', 'net', node)

        def rail(item, label):
            fields(item, label, 'regulated ' + ' '.join(RAIL_ROLES))
            require(type(item['regulated']) is bool, label, 'regulated must be boolean')
            for key in RAIL_ROLES:
                self.distinct(item[key], f'{label}.{key}', self.endpoint)

        def signal(item, label):
            fields(item, label, 'domain source sinks')
            self.name(item['domain'], f'{label}.domain', 'domain')
            self.endpoint(item['source'], f'{label}.source')
            self.distinct(item['sinks'], f'{label}.sinks', self.endpoint)

        self.table(value['domains'], f'{at}.domains', 'domain', domain)
        self.table(value['rails'], f'{at}.rails', 'net', rail, pattern=node)
        self.table(value['signals'], f'{at}.signals', 'net', signal, pattern=node)
        self.table(value['shifters'], f'{at}.shifters', 'instance', self.shift)

    def ownership(self, value, at, category, *, observed):
        require(isinstance(value, dict), at, 'expected an ownership object')
        for element, scopes in value.items():
            label = f'{at}.{element}'
            if category == 'loads':
                self.endpoint(element, label)
            else:
                self.name(element, label, 'route')
            if not observed:
                scopes = [scopes]
            for scope in array(scopes, label):
                self.name(scope, label, 'instance')

    def result(self, value, at, *, bound=False):
        fields(value, at, 'case quantity unit endpoint ' +
               ('minimum maximum' if bound else 'bound_source rc_sha256 layout_sha256 value'),
               '' if bound else 'rc_selection_sha256')
        token(value['case'], IDENT, f'{at}.case')
        quantity = token(value['quantity'], '|'.join(UNITS), f'{at}.quantity')
        token(value['unit'], '|'.join(UNITS[quantity]), f'{at}.unit')
        self.endpoint(value['endpoint'], f'{at}.endpoint')
        if bound:
            low = decimal(value['minimum'], f'{at}.minimum')
            high = decimal(value['maximum'], f'{at}.maximum')
            require(low <= high, at, 'minimum exceeds maximum')
        else:
            for key in ('bound_source', 'rc_sha256', 'layout_sha256'):
                digest_hex(value[key], f'{at}.{key}')
            if 'rc_selection_sha256' in value:
                digest_hex(value['rc_selection_sha256'], f'{at}.rc_selection_sha256')
            decimal(value['value'], f'{at}.value')

    def intent(self, value):
        at = 'intent'
        fields(value, at, 'geometry masters instances top_ports opens electrical rc')
        self.geometry(value['geometry'], rules=True)

        def master(item, label):
            fields(item, label, 'component bounds pins', 'plate_pin')
            token(item['component'], '|'.join(COMPONENTS - {'top'}), f'{label}.component')
            coordinates(item['bounds'], f'{label}.bounds', 4)
            pin = lambda v, a: self.name(v, a, ('master pin', label), BIT)
            self.distinct(item['pins'], f'{label}.pins', pin)
            if 'plate_pin' in item:
                pin(item['plate_pin'], f'{label}.plate_pin')

        def instance(item, label):
            fields(item, label, 'master', 'pad')
            self.name(item['master'], f'{label}.master', 'master')
            if 'pad' in item:
                self.pad(item['pad'], f'{label}.pad')

        self.table(value['masters'], 'intent.masters', 'master', master)
        self.table(value['instances'], 'intent.instances', 'instance', instance)
        self.distinct(value['top_ports'], 'intent.top_ports', lambda v, a: self.name(v, a, 'net', BIT))
        self.opens(value['opens'], 'intent.opens')
        self.electrical(value['electrical'], 'intent.electrical')
        rc = value['rc']
        fields(rc, 'intent.rc', 'loads routes result_view')
        for key in ('loads', 'routes'):
            self.ownership(rc[key], f'intent.rc.{key}', key, observed=False)
        self.name(rc['result_view'], 'intent.rc.result_view', 'view')

    def handoff(self, value):
        fields(value, 'handoff', 'schema release projection kit_sha256 tools_sha256 top views '
               'geometry instances top_ports nets opens electrical rc')
        self.name(value['top'], 'handoff.top', 'master')
        self.geometry(value['geometry'])
        require(isinstance(value['instances'], dict), 'handoff.instances', 'expected a keyed object')
        for instance, item in value['instances'].items():
            at = f'handoff.instances.{instance}'
            self.name(instance, at, 'instance')
            fields(item, at, 'master origin orientation bounds pins', 'pad')
            self.name(item['master'], f'{at}.master', 'master')
            token(item['orientation'], '|'.join(ROTATIONS), f'{at}.orientation')
            coordinates(item['origin'], f'{at}.origin', 2)
            x1, y1, x2, y2 = coordinates(item['bounds'], f'{at}.bounds', 4)
            require(x1 < x2 and y1 < y2, f'{at}.bounds', 'expected increasing bounds')
            seen = set()
            for pin in array(item['pins'], f'{at}.pins'):
                fields(pin, f'{at}.pins', 'name at')
                name = token(pin['name'], BIT, f'{at}.pins')
                endpoint = self.endpoint(f'{instance}.{name}', at)
                require(name not in seen, endpoint, 'duplicate pin')
                seen.add(name)
                coordinates(pin['at'], endpoint, 2)
            if 'pad' in item:
                pad = item['pad']
                fields(pad, f'{at}.pad', 'side slot label center')
                self.pad({k: pad[k] for k in ('side', 'slot', 'label')}, f'{at}.pad')
                coordinates(pad['center'], f'{at}.pad.center', 2)

        def net(item, at):
            fields(item, at, 'pins layers paths')
            self.distinct(item['pins'], f'{at}.pins', self.endpoint)
            for layer in array(item['layers'], f'{at}.layers', size=2):
                token(layer, IDENT, f'{at}.layers')
            self.table(item['paths'], f'{at}.paths', 'route', path)

        def path(item, at):
            fields(item, at, 'from to points')
            for end in ('from', 'to'):
                self.endpoint(item[end], f'{at}.{end}')
            for point in array(item['points'], f'{at}.points'):
                coordinates(point, f'{at}.points', 2)

        self.table(value['nets'], 'handoff.nets', 'net', net, pattern=CDL_NODE)
        self.distinct(value['top_ports'], 'handoff.top_ports', lambda v, a: self.name(v, a, 'net', BIT))
        self.opens(value['opens'], 'handoff.opens')
        self.electrical(value['electrical'], 'handoff.electrical', observed=True)
        rc = value['rc']
        fields(rc, 'handoff.rc', 'ports loads routes', 'result')
        require(isinstance(rc['ports'], dict), 'handoff.rc.ports', 'expected a port map')
        for endpoint, net_name in rc['ports'].items():
            self.endpoint(endpoint, 'handoff.rc.ports')
            self.name(net_name, f'handoff.rc.ports.{endpoint}', 'net', CDL_NODE)
        for key in ('loads', 'routes'):
            self.ownership(rc[key], f'handoff.rc.{key}', key, observed=True)
        if rc.get('result') is not None:
            self.result(rc['result'], 'handoff.rc.result')

    def receipt(self, value, at, *, kit=False):
        fields(value, at, 'path sha256' + (' release' if kit else ''))
        relative_path(value['path'], at)
        digest_hex(value['sha256'], f'{at}.sha256')

    def selection(self, value):
        fields(value, 'selection', 'schema kit tools intent bounds components views')
        self.version(value, 'selection')
        self.receipt(value['kit'], 'selection.kit', kit=True)
        require(value['kit']['release'] == RELEASE, 'selection.kit', f'expected release {RELEASE}')
        for key in ('tools', 'intent', 'bounds'):
            self.receipt(value[key], f'selection.{key}')
        require(isinstance(value['components'], dict) and value['components'].keys() == COMPONENTS,
                'selection.components', 'expected top, ldo, sram, converter and pad_ring')
        for component, entry in value['components'].items():
            at = f'selection.components.{component}'
            fields(entry, at, 'master source')
            self.name(entry['master'], f'{at}.master', 'master')
            self.receipt(entry['source'], f'{at}.source')

    def version(self, value, at):
        require(type(value['schema']) is int and value['schema'] == 1, f'{at}.schema', 'expected schema 1')

    def views(self, value, at):
        def view(item, label):
            fields(item, label, 'component kind path sha256 generated_from', 'layout_sha256')
            token(item['component'], '|'.join(COMPONENTS), f'{label}.component')
            kind = token(item['kind'], 'gds|cdl|timing|rc', f'{label}.kind')
            path = relative_path(item['path'], label)
            suffixes = {'gds': {'.gds'}, 'cdl': {'.cdl'}, 'timing': {'.lib', '.json'},
                        'rc': {'.spef', '.dspf', '.spf', '.cdl', '.spice', '.json'}}
            require(Path(path).suffix in suffixes[kind], label, f'{path}: wrong suffix for {kind}')
            for key in ('sha256', 'generated_from'):
                digest_hex(item[key], f'{label}.{key}')
            require(('layout_sha256' in item) == (kind == 'rc'), label, 'expected layout digest only for RC')
            if kind == 'rc':
                digest_hex(item['layout_sha256'], f'{label}.layout_sha256')

        self.table(value, at, 'view', view)
        owners = {}
        for key, item in value.items():
            path = item['path']
            previous = owners.setdefault(path, key)
            require(key == previous, f'{at}.{key}', f'{path}: view path also used by {previous}')


def record_digest(record):
    return sha256(json.dumps(record, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()


def generating_digest(release, kit, tools, source, component, kind, layout=None):
    """Hash the canonical JSON of the selected inputs to a view's generating run."""
    inputs = dict(release=release, kit=kit, tools=tools, source=source, component=component, kind=kind)
    if layout is not None:
        inputs['layout'] = layout
    return record_digest(inputs)


def cdl_port_spellings(text, label):
    """Recover the spellings when the shared reader rejects duplicate formal ports."""
    lines = '\n'.join(line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith('*'))
    for header in re.finditer(r'^\.subckt[ \t]+[^\n]+(?:\n\+[^\n]*)*', lines, re.I | re.M):
        _, name, *ports = re.findall(r'''"[^"]*"|'[^']*'|\S+''', header[0].replace('\n+', ' '))
        scope = Schema()
        for port in ports:
            scope.spelling(port, f'{label} {name}', 'net')


def read_views(root, views, selection, at):
    primary = {}
    for key, entry in views.items():
        role = entry['component'], entry['kind']
        if entry['kind'] in {'gds', 'cdl'}:
            require(role not in primary, f'{at}.{key}', f'duplicate {role[0]} {role[1]} view')
            primary[role] = entry['sha256']
    for component in sorted(COMPONENTS):
        for kind in ('gds', 'cdl'):
            require((component, kind) in primary, at, f'missing {component} {kind} view')

    cdl = {}
    for key, entry in views.items():
        label = f'{at}.{key}'
        component, kind = entry['component'], entry['kind']
        layout = entry.get('layout_sha256')
        if kind == 'rc':
            require(layout == primary[component, 'gds'], label, 'stale RC layout digest')
        source = selection['components'][component]['source']['sha256']
        expected = generating_digest(RELEASE, selection['kit']['sha256'], selection['tools']['sha256'],
                                     source, component, kind, layout)
        require(entry['generated_from'] == expected, label, 'generating-input digest mismatch')
        keep = kind == 'cdl' and at == 'selection.views'
        raw = checked_file(root, entry, label, keep=keep)
        if keep:
            try:
                contents = raw.decode('utf-8')
                definitions, cards = subcircuits(contents)
            except (UnicodeError, ValueError) as error:
                if str(error) == 'DUPLICATE_PORT':
                    cdl_port_spellings(contents, label)
                raise InvalidInput(f'{label}: invalid CDL: {error}') from None
            require(all(card.lower() == '.end' for card in cards), label, 'CDL references external cards')
            master = selection['components'][component]['master']
            require(master.lower() in definitions and definitions[master.lower()][0] == master,
                    label, f'CDL is missing selected master {master}')
            cdl[component] = definitions
    return cdl


def selected_definitions(cdl):
    """Require a single definition where installed views repeat a master."""
    definitions, owners = {}, {}
    for component, cells in cdl.items():
        for key, definition in cells.items():
            previous = definitions.setdefault(key, definition)
            owner = owners.setdefault(key, component)
            at = f'selected {component} CDL'
            require(previous[:2] == definition[:2], at,
                    f'conflicting CDL interface for {definition[0]} in {owner} and {component}')
            require(previous[2] == definition[2], at,
                    f'conflicting CDL body for {definition[0]} in {owner} and {component}')
    return definitions


def identities(bundle, selected, schema, handoff):
    selection = read_json(selected, 'selection.json')
    schema.selection(selection)
    schema.version(handoff, 'handoff')
    require(handoff['release'] == RELEASE, 'handoff.release', f'expected release {RELEASE}')
    projection = handoff['projection']
    fields(projection, 'handoff.projection', 'release status')
    require(projection['release'] == RELEASE, 'handoff.projection', 'release projection mismatch')
    require(projection['status'] == 'unavailable', 'handoff.projection', 'fixture cannot publish a status row')
    for key in ('kit', 'tools'):
        actual = digest_hex(handoff[f'{key}_sha256'], f'handoff.{key}_sha256')
        require(actual == selection[key]['sha256'], f'handoff.{key}_sha256', 'selected identity mismatch')
    for key in ('kit', 'intent', 'bounds'):
        require(selection[key]['path'].endswith('.json'), f'selection.{key}', 'expected a JSON file')
    kit = checked_file(selected, selection['kit'], 'selection.kit')
    require(isinstance(kit, dict) and kit.get('version') == RELEASE, 'selection.kit', 'installed release mismatch')
    checked_file(selected, selection['tools'], 'selection.tools')
    top = selection['components']['top']['master']
    require(handoff['top'] == top, 'handoff.top', f'expected selected top {top}')
    for component, entry in selection['components'].items():
        checked_file(selected, entry['source'], f'selection.components.{component}.source')

    for record, at in ((selection, 'selection.views'), (handoff, 'handoff.views')):
        schema.views(record['views'], at)
    cdl = read_views(selected, selection['views'], selection, 'selection.views')
    read_views(bundle, handoff['views'], selection, 'handoff.views')
    expected = selection['views']
    actual = handoff['views']
    for key in sorted(expected.keys() | actual.keys()):
        require(key in expected and key in actual, f'handoff.views.{key}', 'view inventory mismatch')
        require(actual[key] == expected[key], f'handoff.views.{key}', 'view differs from installed role or identity')
    intent = checked_file(selected, selection['intent'], 'selection.intent')
    bounds = checked_file(selected, selection['bounds'], 'selection.bounds')
    schema.intent(intent)
    schema.result(bounds, 'selection.bounds', bound=True)
    return selection, intent, bounds, cdl


def members(electrical):
    result = {name: {pin for role in RAIL_ROLES for pin in rail[role]}
              for name, rail in electrical['rails'].items()}
    result.update({name: {signal['source'], *signal['sinks']} for name, signal in electrical['signals'].items()})
    return result


def pin_bindings(nets):
    bound = defaultdict(set)
    for net, pins in nets.items():
        for pin in pins:
            bound[pin].add(net)
    return bound


def signal_domains(electrical):
    return {pin: signal['domain'] for signal in electrical['signals'].values()
            for pin in (signal['source'], *signal['sinks'])}


class JoinedNets:
    """Track electrically connected nodes in a routing or CDL graph."""

    def __init__(self):
        self.parents = {}

    def root(self, node):
        while node in self.parents:
            parent = self.parents[node]
            if parent in self.parents:
                self.parents[node] = self.parents[parent]
            node = parent
        return node

    def join(self, nodes):
        roots = (self.root(node) for node in nodes)
        first = next(roots)
        for root in roots:
            if root != first:
                self.parents[root] = first

    def groups(self, nodes):
        groups = defaultdict(set)
        for node in nodes:
            groups[self.root(node)].add(node)
        return groups


def domain_crossings(at, pins, domains, sources, issues):
    by_domain = defaultdict(list)
    for pin in sorted(pins & domains.keys()):
        by_domain[domains[pin]].append(pin)
    for domain, connected in by_domain.items():
        source = next((pin for pin in connected if pin in sources), connected[0])
        for other, destinations in by_domain.items():
            if domain != other:
                for pin in destinations:
                    issues.append(f'{at}: direct {domain} to {other} crossing at {pin}; '
                                  f'shifter required (connected to {source})')


def on_grid(values, grid):
    return all(value % grid == 0 for value in values)


def ordered_pins(expected, actual, instance, issues):
    for pin in sorted(set(expected) - set(actual)):
        issues.append(f'{instance}.{pin}: missing required pin')
    for pin in sorted(set(actual) - set(expected)):
        issues.append(f'{instance}.{pin}: unexpected pin')
    if set(expected) == set(actual):
        for position, (want, got) in enumerate(zip(expected, actual, strict=True), 1):
            if want != got:
                issues.append(f'{instance}.{want}: pin order at position {position}, found {instance}.{got}')


def validate_intent(intent, selection, cdl, bounds, handoff):
    geometry = intent['geometry']
    grid, pitch = geometry['grid'], geometry['pitch']
    require(on_grid((pitch, geometry['clearance'], *geometry['plate_center']), grid)
            and all(n >= 3 * pitch and n % pitch == 0 for n in geometry['die'])
            and all(0 < n < pitch for n in geometry['plate_center']),
            'intent.geometry', 'invalid grid, die, pitch, clearance or plate center')

    top = selection['components']['top']['master']
    require(cdl['top'][top.lower()][1] == intent['top_ports'], 'intent.top_ports',
            f'{top}: ordered ports differ from selected CDL')
    for master, record in intent['masters'].items():
        at = f'intent.masters.{master}'
        x1, y1, x2, y2 = record['bounds']
        require(x1 < x2 and y1 < y2 and on_grid((x1, y1, x2, y2), grid), at, 'invalid master bounds')
        definition = cdl[record['component']].get(master.lower())
        require(definition is not None and definition[:2] == (master, record['pins']), at,
                'master or ordered pins differ from selected CDL')
        if 'plate_pin' in record:
            require(record['component'] == 'pad_ring' and record['plate_pin'] in record['pins']
                    and record['bounds'] == [0, 0, pitch, pitch], at, 'invalid plate master')
    instances = intent['instances']
    pads, slots = {}, set()
    declared_pins = set()
    roles = set()
    for instance, record in instances.items():
        at = f'intent.instances.{instance}'
        require(instance != 'top', at, 'top is reserved for boundary ports')
        master = intent['masters'].get(record['master'])
        require(master is not None, at, f"unselected master {record['master']}")
        declared_pins.update(f'{instance}.{pin}' for pin in master['pins'])
        roles.add(master['component'])
        pad = record.get('pad')
        require((pad is not None) == ('plate_pin' in master), at, 'plate metadata differs from master')
        if pad:
            side, slot = pad['side'], pad['slot']
            require(slot < slot_capacity(geometry, side) and (side, slot) not in slots,
                    at, f'invalid or duplicate {side} slot {slot}')
            slots.add((side, slot))
            pads[f"{instance}.{master['plate_pin']}"] = pad['label']
    require(roles == COMPONENTS - {'top'} and pads, 'intent.instances', 'missing required die component or pad')
    for instance, record in handoff['instances'].items():
        at = f'handoff.instances.{instance}'
        require(instance != 'top', at, 'top is reserved for boundary ports')
        require(record['master'] in intent['masters'], at, f"unselected master {record['master']}")
        if instance in instances:
            require(record['master'] == instances[instance]['master'], at, 'master differs from selected role')

    electrical = intent['electrical']
    rails, signals = electrical['rails'], electrical['signals']
    require(not rails.keys() & signals.keys(), 'intent.electrical', 'a net has both rail and signal roles')
    supplies = set()
    returns = set()
    require(len(electrical['domains']) >= 2, 'intent.electrical.domains', 'expected at least two voltage domains')
    for domain, entry in electrical['domains'].items():
        supply, return_net = entry['supply'], entry['return']
        require(supply in rails and supply not in supplies and rails[supply]['producers'],
                f'intent.electrical.domains.{domain}', f'invalid or bridged supply {supply}')
        require(return_net in rails and rails[return_net]['returns'],
                f'intent.electrical.domains.{domain}', f'missing return {return_net}')
        supplies.add(supply)
        returns.add(return_net)
    require(not supplies & returns, 'intent.electrical.domains', 'a supply is also a return')
    for net, rail in rails.items():
        require(not rail['regulated'] or len(rail['producers']) == 1, f'intent.electrical.rails.{net}',
                'regulated rail requires one producer')
    require(any(rail['regulated'] and instances.get(rail['producers'][0].split('.')[0], {}).get('master')
                == selection['components']['ldo']['master'] for rail in rails.values()),
            'intent.electrical.rails', 'missing regulated output from the selected LDO')
    for net, signal in signals.items():
        require(signal['domain'] in electrical['domains'] and signal['sinks']
                and signal['source'] not in signal['sinks'], f'intent.electrical.signals.{net}',
                'invalid signal domain or endpoints')

    expected_nets = members(electrical)
    bound = pin_bindings(expected_nets)
    opened = set(intent['opens'])
    for pin in sorted(declared_pins | bound.keys() | opened):
        require(pin in declared_pins and len(bound.get(pin, ())) + (pin in opened) == 1,
                f'intent.{pin}', 'expected exactly one connection or intentional open for a declared pin')
    require(set(pads.values()) == set(intent['top_ports']), 'intent.top_ports', 'plate labels differ from top ports')
    plate_counts = Counter(pads.values())
    for pin, port in pads.items():
        require(bound.get(pin) == {port}, f'intent.{pin}', f'plate must connect to top port {port}')
        require(plate_counts[port] == 1 or (port in rails and pin in rails[port]['pads']),
                f'intent.{pin}', f'{port}: only supply pads can share a plate label')

    sources = {signal['source'] for signal in signals.values()}
    sinks = {pin for signal in signals.values() for pin in signal['sinks']}
    domains = signal_domains(electrical)
    require(electrical['shifters'], 'intent.electrical.shifters', 'missing accepted crossing')
    for instance, shift in electrical['shifters'].items():
        src, dst = shift['input'], shift['output']
        at = f'intent.electrical.shifters.{instance}'
        require(src.startswith(instance + '.') and dst.startswith(instance + '.')
                and src in sinks and dst in sources, at, f'expected input sink {src} and output source {dst}')
        require(domains[src] == shift['from_domain'] and domains[dst] == shift['to_domain']
                and domains[src] != domains[dst], at, 'shifter capability disagrees with signal domains')

    rc = intent['rc']
    required_loads = sinks | {pin for rail in rails.values() for pin in rail['consumers']}
    for pin in sorted(required_loads | rc['loads'].keys()):
        require(pin in bound and pin in rc['loads'], f'intent.rc.loads.{pin}', 'missing load or connected port')
    for category in ('loads', 'routes'):
        for element, scope in rc[category].items():
            require(scope == 'top' or scope in instances, f'intent.rc.{category}.{element}', 'unknown RC scope')
    view = selection['views'].get(rc['result_view'])
    require(view is not None and (view['component'], view['kind']) == ('top', 'rc'),
            'intent.rc.result_view', 'expected a selected top RC view')
    ports = {pin: next(iter(nets)) for pin, nets in bound.items()}
    ports.update({f'top.{port}': port for port in intent['top_ports']})
    require(bounds['endpoint'] in ports, 'selection.bounds.endpoint', 'expected a connected boundary port')
    return expected_nets, ports


def top_cdl_pins(schema, calls, intent):
    """Read positional bindings from the installed top using selected master ports."""
    pins = {}
    for call, (master, nodes) in calls.items():
        at = f'top CDL {call}'
        instance = schema.name(call[1:], at, 'instance')
        require(instance != 'top', at, 'reserved instance name')
        schema.name(master, at, 'master')
        require(master in intent['masters'], at, f'unselected master {master}')
        plan = intent['instances'].get(instance)
        require(plan is None or master == plan['master'], at, 'master differs from selected role')
        for terminal, net in zip(intent['masters'][master]['pins'], nodes, strict=True):
            pin = f'{instance}.{terminal}'
            schema.endpoint(pin, at)
            pins[pin] = schema.name(net, f'{at} {pin}', 'net', CDL_NODE)
    return pins


def cdl_elements(definitions):
    """Validate names and resolve every element within its own subcircuit."""
    devices = Path(__file__).resolve().parents[2]/'devices'
    primitives = {name: len(spec['terminals']) for name, spec in guarded_contracts().items()}
    for name in CDL_PASSIVES:
        primitives[name] = len(json.loads((devices/f'{name}.json').read_bytes())['terminals'])
    calls, conductors = defaultdict(dict), defaultdict(list)
    for key, (name, ports, body) in definitions.items():
        require('0' not in ports, f'selected CDL {name}', 'global ground cannot be a formal port')
        scope = Schema()
        instances = set()
        for port in ports:
            scope.spelling(port, f'selected CDL {name}', 'net')
        for row in body:
            instance = row[0]
            at = f'selected CDL {name}.{instance}'
            scope.spelling(instance, at, 'instance')
            require(instance not in instances, at, 'duplicate instance name')
            instances.add(instance)
            kind = instance[0].lower()
            conductive = kind in CDL_CONDUCTORS
            if kind == 'x':
                end = next((i for i, word in enumerate(row) if '=' in word or word.lower() == 'params:'), len(row))
                require(end >= 3, at, 'expected terminals and a subcircuit target')
                master = row[end - 1]
                target = master.lower()
                nodes = row[1:end - 1]
                conductive = target in CDL_CONDUCTIVE_PASSIVES
                if target in definitions:
                    count = len(definitions[target][1])
                    require(end == len(row) and len(nodes) == count, at,
                            f'{master}: expected a positional instance with {count} terminals')
                    calls[key][instance] = (master, nodes)
                else:
                    require(target in primitives, at, f'unresolved subcircuit target {master}')
                if target in primitives:
                    count = primitives[target]
                    require(len(nodes) == count, at, f'{master}: expected {count} terminals')
            else:
                require(kind in CDL_TERMINALS, at, f'unsupported CDL element {instance}')
                count = CDL_TERMINALS[kind]
                require(len(row) >= count + 2, at, f'expected {count} terminals and a value or model')
                nodes = row[1:count + 1]
            for node in nodes:
                scope.spelling(node, at, 'net')
            if conductive:
                conductors[key].append(nodes)
    return calls, conductors


def cdl_connections(top, definitions, calls, conductors):
    """Propagate conductive paths and global ground through the hierarchy."""
    dependencies = {key: {master.lower() for master, _ in calls[key].values()} for key in definitions}
    try:
        order = list(TopologicalSorter(dependencies).static_order())
    except CycleError as error:
        raise InvalidInput(f'selected CDL: recursive hierarchy {" -> ".join(error.args[1])}') from None
    exported = {}
    for key in order:
        _, ports, _ = definitions[key]
        joined = JoinedNets()
        for nodes in conductors[key]:
            joined.join(map(str.lower, nodes))
        for master, nodes in calls[key].values():
            target = master.lower()
            bindings = dict(zip(map(str.lower, definitions[target][1]), map(str.lower, nodes), strict=True))
            for group in exported[target]:
                joined.join('0' if node == '0' else bindings[node] for node in group)
        if key == top.lower():
            return joined
        # Only formal ports and global ground can escape this instance.
        exported[key] = [group for group in joined.groups(['0', *map(str.lower, ports)]).values() if len(group) > 1]


def compare_cdl(pins, joined, intent, ports, issues):
    connects = {pin: net for pin, net in ports.items() if not pin.startswith('top.')}
    opens = intent['opens']
    connected_nets = set(ports.values())
    top_nets = defaultdict(list)
    boundary = {f'top.{port}': port for port in intent['top_ports']}
    for pin, net in (pins | boundary).items():
        top_nets[joined.root(net.lower())].append((pin, net))
    ground = joined.root('0')

    for pin in sorted(connects.keys() | opens.keys() | pins.keys()):
        actual = pins.get(pin)
        if pin in opens and actual is not None:
            root = joined.root(actual.lower())
            tied_nets = {net for other, net in top_nets[root] if other != pin}
            if root == ground:
                tied_nets.add('0')
            if actual in connected_nets:
                tied_nets.add(actual)
            if tied_nets:
                issues.append(f'top CDL {pin}: intended open is connected to {" and ".join(sorted(tied_nets))}')
        elif pin in connects:
            if actual != connects[pin]:
                issues.append(f'top CDL {pin}: expected {connects[pin]}, found {actual}')
        elif pin in opens or pin in pins:
            message = 'missing intended open' if actual is None else f'unexpected connection to {actual}'
            issues.append(f'top CDL {pin}: {message}')

    electrical = intent['electrical']
    domains = signal_domains(electrical)
    sources = {signal['source'] for signal in electrical['signals'].values()}
    for root, connections in top_nets.items():
        endpoints, nets = zip(*connections, strict=True)
        names = set(nets)
        if root == ground:
            names.add('0')
        at = f'top CDL {" and ".join(sorted(names))}'
        intended = defaultdict(list)
        for pin in sorted(endpoints):
            if pin in ports:
                intended[ports[pin]].append(pin)
        if len(intended) > 1:
            nets_and_pins = [f'{net} ({", ".join(intended[net])})' for net in sorted(intended)]
            issues.append(f'{at}: shorted intended nets {" and ".join(nets_and_pins)}')
        domain_crossings(at, set(endpoints), domains, sources, issues)


def rotate(point, turn):
    x, y = point
    return ((x, y), (-y, x), (-x, -y), (y, -x))[turn]


def placed_bounds(bounds, origin, turn):
    x1, y1, x2, y2 = bounds
    a = rotate((x1, y1), turn)
    b = rotate((x2, y2), turn)
    x, y = origin
    return min(a[0], b[0]) + x, min(a[1], b[1]) + y, max(a[0], b[0]) + x, max(a[1], b[1]) + y


def placement(intent, handoff, issues):
    rules = intent['geometry']
    geometry = handoff['geometry']
    grid, pitch, clearance = (rules[key] for key in ('grid', 'pitch', 'clearance'))
    die = rules['die']
    for key, observed in geometry.items():
        expected = rules[key]
        if key == 'dbu_nm':
            expected, observed = Decimal(expected), Decimal(observed)
        if observed != expected:
            issues.append(f'die {key}: expected {expected}, found {observed}')

    expected, actual = intent['instances'], handoff['instances']
    slots, boxes, access = {}, {}, {}
    for instance in sorted(expected.keys() - actual.keys()):
        issues.append(f'{instance}: missing instance')
    for instance, record in actual.items():
        if instance not in expected:
            issues.append(f'{instance}: unexpected instance')
        master = intent['masters'][record['master']]
        ordered_pins(master['pins'], [pin['name'] for pin in record['pins']], instance, issues)
        origin, bounds = record['origin'], tuple(record['bounds'])
        turn = ROTATIONS.index(record['orientation'])
        if not on_grid((*origin, *bounds), grid):
            issues.append(f'{instance}: origin or bounds off grid {grid}')
        want_bounds = placed_bounds(master['bounds'], origin, turn)
        if bounds != want_bounds:
            issues.append(f'{instance}: bounds {bounds} differ from rotated master bounds {want_bounds}')
        for pin in record['pins']:
            pin_name = f"{instance}.{pin['name']}"
            x, y = pin['at']
            if not on_grid((x, y), grid) or not (bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]):
                issues.append(f'{pin_name}: access point {(x, y)} off grid or outside instance bounds')
            access[pin_name] = [(None, x, y)]

        pad = record.get('pad')
        plan = expected.get(instance, {}).get('pad')
        if (pad is None) != (plan is None):
            issues.append(f'{instance}: unexpected or missing plate metadata')
        if pad:
            check_pad(instance, pad, plan, record, master, rules, slots, access, issues)
        else:
            try:
                block_bounds(boxes, instance, bounds, die, pitch + clearance)
            except ValueError as error:
                issues.append(str(error))
            else:
                for other, (x1, y1, x2, y2) in boxes.items():
                    a, b, c, d = bounds
                    if other != instance and all((a < x2 + clearance, c > x1 - clearance,
                                                  b < y2 + clearance, d > y1 - clearance)):
                        issues.append(f'{instance} and {other}: insufficient block clearance {clearance}')
    ordered_pins(intent['top_ports'], handoff['top_ports'], 'top', issues)
    return access


def check_pad(instance, pad, plan, record, master, rules, slots, access, issues):
    side, slot, label = (pad[key] for key in ('side', 'slot', 'label'))
    capacity = slot_capacity(rules, side)
    if slot >= capacity:
        issues.append(f'{instance}: {side} slot {slot} outside capacity {capacity}')
    elif (side, slot) in slots:
        issues.append(f'{side} slot {slot}: duplicate occupancy by {slots[side, slot]} and {instance}')
    else:
        slots[side, slot] = instance
    if plan is not None:
        for key, wanted in plan.items():
            if pad[key] != wanted:
                issues.append(f'{instance}: plate {key} expected {wanted}, found {pad[key]}')
    turn = SIDES.index(side)
    width, height = rules['die']
    pitch = rules['pitch']
    offset = (slot + 1) * pitch
    origin = ((offset, height - pitch), (pitch, offset), (width - offset, pitch), (width - pitch, height - offset))
    expected_origin = origin[turn]
    x, y = rotate(rules['plate_center'], turn)
    want_center = expected_origin[0] + x, expected_origin[1] + y
    center = tuple(pad['center'])
    if record['orientation'] != ROTATIONS[turn] or tuple(record['origin']) != expected_origin:
        issues.append(f'{instance}: orientation or origin does not match {side} slot {slot}')
    if center != want_center or not on_grid(center, rules['grid']):
        issues.append(f'{instance}: plate {label} center {center}, expected {want_center} at {side} slot {slot}')
    pin_name = f"{instance}.{master.get('plate_pin', '?')}"
    if access.get(pin_name) != [(None, *center)]:
        issues.append(f'{pin_name}: plate {label} does not reach center {center}')


def slot_capacity(rules, side):
    length = rules['die'][int(side in ('west', 'east'))]
    return length // rules['pitch'] - 2


def connectivity(intent, handoff, wanted, access, issues):
    opens, actual_opens = intent['opens'], handoff['opens']
    for pin in sorted(opens.keys() | actual_opens.keys()):
        if opens.get(pin) != actual_opens.get(pin):
            issues.append(f'{pin}: intentional open or reason differs from pin plan')

    electrical = intent['electrical']
    rails = electrical['rails']
    domains = signal_domains(electrical)
    sources = {signal['source'] for signal in electrical['signals'].values()}
    expected_binding = {pin: net for net, pins in wanted.items() for pin in pins}
    routes = Counter()
    route_geometry = []
    nets = handoff['nets']
    for name in sorted(wanted.keys() | nets.keys()):
        net = nets.get(name, {'pins': [], 'paths': {}, 'layers': []})
        pins = set(net['pins'])
        expected_pins = wanted.get(name, set())
        if name not in wanted:
            issues.append(f'{name}: unexpected net')
        elif name not in nets:
            issues.append(f'{name}: missing net')
        for pin in sorted(expected_pins - pins):
            issues.append(f'{name}: missing connection to {pin}')
        for pin in sorted(pins - expected_pins):
            planned = expected_binding.get(pin)
            suffix = f' (expected on {planned})' if planned else ''
            issues.append(f'{name}: unexpected connection to {pin}{suffix}')
        joined = {expected_binding[pin] for pin in pins if expected_binding.get(pin) in rails}
        if name in rails:
            joined.add(name)
        if len(joined) > 1:
            issues.append(f'{name}: bridged rails {", ".join(sorted(joined))}')
        domain_crossings(name, pins, domains, sources, issues)

        if name in nets:
            route_geometry.extend((name, route, path)
                                  for route, path in check_paths(name, net, access, intent['geometry'], issues))
        routes.update(net['paths'].keys())

    contacts = route_contacts(route_geometry, intent['geometry']['metals'], issues)
    for names in contacts.groups(nets).values():
        if len(names) > 1:
            pins = {pin for name in names for pin in nets[name]['pins']}
            domain_crossings(f'route contact between {" and ".join(sorted(names))}', pins, domains, sources, issues)

    connected = pin_bindings({name: set(net['pins']) for name, net in nets.items()})
    for pin in sorted(access.keys() | connected.keys() | actual_opens.keys()):
        if pin not in access:
            issues.append(f'{pin}: connection or open without a placed pin')
        elif len(connected.get(pin, ())) + (pin in actual_opens) != 1:
            issues.append(f'{pin}: expected one net or intentional open, found {sorted(connected[pin])}')
    for route, count in routes.items():
        if count != 1:
            issues.append(f'{route}: route identity occurs on {count} nets')
    return routes.keys()


def check_paths(name, net, access, geometry, issues):
    width, height = geometry['die']
    paths = net['paths']
    for route, path in paths.items():
        if not all(0 <= x <= width and 0 <= y <= height for x, y in path['points']):
            issues.append(f'{name}.{route}: route point outside die')
    if len(net['pins']) == 1 and not paths:
        if len(set(net['layers'])) != 2 or not set(net['layers']) <= set(geometry['metals']):
            issues.append(f'{name}: invalid horizontal and vertical metals {net["layers"]}')
        return ()
    # The production reader accepts simple net names. The bus bit label stays
    # in the diagnostic while the same waypoint checks run for every net.
    try:
        validated = route_paths(dict(name='net', pins=net['pins'], layers=net['layers'], paths=list(paths.values())),
                                access, geometry['grid'], set(geometry['metals']))
    except ValueError as error:
        issues.append(f'{name}: {str(error).removeprefix("net: ")}')
        return ()
    return zip(paths, validated, strict=True)


def route_contacts(paths, metals, issues):
    """Join different nets whose declared waypoints or segments touch on one metal."""
    occupied = defaultdict(list)
    levels = {layer: int(layer[5:]) for layer in metals if re.fullmatch(r'metal[0-9]+', layer)}
    for name, route, (points, segments, _) in paths:
        for (x, y), (u, v), layer in zip(points[:-1], points[1:], segments, strict=True):
            box = min(x, u), min(y, v), max(x, u), max(y, v)
            occupied[layer].append((box, name, route))
        # Segment endpoints already occupy the two metals of each bend.
        # A via stack also occupies the intermediate metals at that waypoint.
        for (x, y), a, b in zip(points[1:-1], segments[:-1], segments[1:], strict=True):
            if a in levels and b in levels:
                low, high = sorted((levels[a], levels[b]))
                for layer, level in levels.items():
                    if low < level < high:
                        occupied[layer].append(((x, y, x, y), name, route))

    contacts = JoinedNets()
    reported = set()
    for layer, shapes in occupied.items():
        shapes.sort()
        for index, ((left, bottom, right, top), name, route) in enumerate(shapes):
            for other_index in range(index + 1, len(shapes)):
                (x, y, _, upper), other, other_route = shapes[other_index]
                if x > right:
                    break
                if other == name or y > top or upper < bottom:
                    continue
                pair = tuple(sorted((name, other)))
                if (layer, pair) not in reported:
                    reported.add((layer, pair))
                    contacts.join(pair)
                    issues.append(f'{name}.{route} and {other}.{other_route}: electrical contact on {layer} '
                                  f'at {(max(left, x), max(bottom, y))}')
    return contacts


def power_and_crossings(expected, actual, issues):
    for category in ('domains', 'rails', 'signals', 'shifters'):
        want_table, got_table = expected[category], actual[category]
        for name in sorted(want_table.keys() | got_table.keys()):
            if name not in got_table:
                issues.append(f'{category}.{name}: missing declaration')
                continue
            if name not in want_table:
                issues.append(f'{category}.{name}: unexpected declaration')
                continue
            want, got = want_table[name], got_table[name]
            if category == 'rails' and want['regulated'] and len(got['producers']) != 1:
                issues.append(f'{name}: regulated rail requires one producer, found {got["producers"]}')
            for key in want:
                if isinstance(want[key], list):
                    for pin in sorted(set(want[key]) - set(got[key])):
                        issues.append(f'{category}.{name}: missing {key} pin {pin}')
                    for pin in sorted(set(got[key]) - set(want[key])):
                        issues.append(f'{category}.{name}: unexpected {key} pin {pin}')
                elif want[key] != got[key]:
                    issues.append(f'{category}.{name}.{key}: expected {want[key]}, found {got[key]}')


def compare_rc(intent, handoff, selection, bounds, ports, routes, issues):
    expected, actual = intent['rc'], handoff['rc']
    observed_ports = actual['ports']
    for pin in sorted(ports.keys() | observed_ports.keys()):
        want, got = ports.get(pin), observed_ports.get(pin)
        if want != got:
            issues.append(f'RC port {pin}: expected net {want}, found {got}')
    for category, elements in (('loads', set(expected['loads'])), ('routes', set(routes))):
        want, got = expected[category], actual[category]
        for element in sorted(elements | want.keys() | got.keys()):
            at = f'RC {category}.{element}'
            if element not in elements or element not in want:
                issues.append(f'{at}: route or load inventory differs from intent')
            owners = got.get(element, [])
            if len(owners) != 1:
                issues.append(f'{at}: expected one owner, found {owners}')
            elif element in want and owners[0] != want[element]:
                issues.append(f'{at}: expected owner {want[element]}, found {owners[0]}')

    result = actual.get('result')
    if result is None:
        issues.append(f'electrical result {bounds["case"]} at {bounds["endpoint"]}: unavailable (missing result)')
        return
    selector = {key: bounds[key] for key in ('case', 'quantity', 'unit', 'endpoint')}
    selector['bound_source'] = selection['bounds']['sha256']
    view_key = expected['result_view']
    rc_view = selection['views'][view_key]
    selector['rc_sha256'] = rc_view['sha256']
    selector['layout_sha256'] = rc_view['layout_sha256']
    selector['rc_selection_sha256'] = record_digest({view_key: rc_view})
    different = [key for key, wanted in selector.items() if result.get(key) != wanted]
    if different:
        issues.append(f'electrical result {bounds["case"]} at {bounds["endpoint"]}: '
                      f'unavailable (different {", ".join(different)})')
        return
    value, low, high = map(Decimal, (result['value'], bounds['minimum'], bounds['maximum']))
    if not low <= value <= high:
        issues.append(f'electrical result {bounds["case"]} at {bounds["endpoint"]}: '
                      f'{value} {bounds["unit"]} outside [{low}, {high}]')


def verify(bundle_dir: Path | str, *, selection_dir: Path | str | None = None) -> tuple[int, list[str]]:
    """Return the exit status and diagnostics. The selection directory is a trusted input."""
    schema = Schema()
    try:
        with directory(bundle_dir) as bundle, ExitStack() as stack:
            selected = (stack.enter_context(directory('selected', bundle)) if selection_dir is None
                        else stack.enter_context(directory(selection_dir)))
            handoff = read_json(bundle, 'handoff.json')
            schema.handoff(handoff)
            selection, intent, bounds, cdl = identities(bundle, selected, schema, handoff)
            wanted, ports = validate_intent(intent, selection, cdl, bounds, handoff)
            definitions = selected_definitions(cdl)
            calls, conductors = cdl_elements(definitions)
            cdl_pins = top_cdl_pins(schema, calls[handoff['top'].lower()], intent)
            cdl_nets = cdl_connections(handoff['top'], definitions, calls, conductors)
    except InvalidInput as error:
        return 2, [str(error)]
    except OSError as error:
        return 2, [f'handoff or selection input: {error.strerror}']

    issues = []
    access = placement(intent, handoff, issues)
    routes = connectivity(intent, handoff, wanted, access, issues)
    compare_cdl(cdl_pins, cdl_nets, intent, ports, issues)
    power_and_crossings(intent['electrical'], handoff['electrical'], issues)
    compare_rc(intent, handoff, selection, bounds, ports, routes, issues)
    return (1 if issues else 0), issues


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('bundle_dir', type=Path)
    parser.add_argument('--selection-dir', type=Path, help='trusted selected release (default: bundle/selected)')
    args = parser.parse_args(argv)
    status, diagnostics = verify(args.bundle_dir, selection_dir=args.selection_dir)
    for message in diagnostics:
        print(message, file=sys.stderr)
    return status
