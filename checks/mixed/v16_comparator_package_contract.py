# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify a rectangular comparator package handoff without running EDA tools.

The caller supplies a dict with recipient, artifacts, second_build and receipts.
The recipient is trusted runner state captured independently of the receipts:
run_id, tool_lock (SHA-256 of the project's lock), installed (kit-relative paths
to SHA-256), sources (artifact names to SHA-256), and reports (report names to
records with sha256 and runner-observed exit_code). Obtain these pins from trusted
records of the recipient run and installed kit before receiving the receipts.

Both builds supply byte maps keyed by gds, lef, cdl, spice and keepout. Each
receipt (gds, lef, lvs, trip, rebuild) supplies exit_code, sha256 and report bytes.
Reports are UTF-8 JSON with kind, run_id, tool_lock, installed, sources and data.
See the report readers for the data fields. GDS and router observations are
integer DBU in their stated frames. LEF source coordinates are exact microns.
LEF uses the same drawn coordinates as GDS, with ORIGIN shifting the outline to
the placement lower-left. Router observations are relative to the oriented
lower-left. Track witnesses use the installed platform's track convention.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re

from examples.analog.sim import benches
from generators.digital.platform.choices import TRACK_OFFSET_GRID_STEPS

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ('gds', 'lef', 'cdl', 'spice', 'keepout')
REPORTS = ('gds', 'lef', 'lvs', 'trip', 'rebuild')
TECH_FILES = ('tech/layers.json', 'tech/rules.json', 'tech/stack.json')
KIT_FILES = (*TECH_FILES, 'libs.tech/lef/zpdk45.tech.lef', 'libs.tech/librelane/tracks.info',
             'libs.tech/klayout/lvs/zpdk45.lvs', 'libs.tech/klayout/lvs/zpdk45_setup.tcl',
             'libs.tech/ngspice/zpdk45_mc.lib')
PIN_ROLES = {
    'VDD': ('INOUT', 'POWER', 'SUPPLY'),
    'VSS': ('INOUT', 'GROUND', 'GROUND'),
    'VRAMP': ('INPUT', 'SIGNAL', 'RISING_RAMP'),
    'VIN': ('INPUT', 'SIGNAL', 'FIXED_INPUT'),
    'IBIAS': ('INPUT', 'SIGNAL', 'CURRENT_BIAS'),
    'CMP': ('OUTPUT', 'SIGNAL', 'OUTPUT'),
}
# Ngspice treats GND as a global alias for node 0 by default.
GLOBAL_NETS = frozenset({'0', 'GND'})
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_REPORT_BYTES = 1024 * 1024
MAX_INVENTORY = 256
MAX_GEOMETRY = 1024
MAX_PORT_RECTS = 16
MAX_COORD = 2**31 - 1
ASCII_SPACE = ' \t\r\n\v\f'
TOKEN = re.compile(r'[!-~]{1,128}')
DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?')
DIGEST = re.compile(r'[0-9a-f]{64}')
PATH_PART = re.compile(r'[A-Za-z0-9_.+-]{1,128}')
LEF_TOKEN = re.compile(r'"[^"\r\n]*+"|#[^\r\n]*+|[^\s;"]++|[;"]', re.ASCII)
NETLIST_WORD = re.compile(r'\S+', re.ASCII)
JSON_SPACE = re.compile(r'[ \t\r\n]*')
LEF_SYMMETRY = {'X': 'FS', 'Y': 'FN', f'R{360 // 4}': 'W'}


@dataclass(frozen=True)
class ComparatorPackageVerdict:
    """Status 0 passes, 1 fails the package contract, and 2 refuses evidence."""

    status: int
    diagnostic: str


class InvalidEvidence(ValueError):
    pass


def require(condition, diagnostic):
    if not condition:
        raise InvalidEvidence(diagnostic)


def fields(value, names, label):
    require(type(value) is dict and len(value) == len(names), f'{label}: invalid fields')
    # Keep validated bytes tied to the same dictionary entries during hashing
    # and parsing even when the caller reuses its mutable bundle.
    value = value.copy()
    require(all(type(key) is str and len(key) <= 128 for key in value), f'{label}: invalid fields')
    require(value.keys() == set(names), f'{label}: invalid fields')
    return value


def inventory(value, limit, label, *, exact=None):
    require(type(value) is list and len(value) <= limit, f'{label}: invalid inventory or count')
    require(exact is None or len(value) == exact, f'{label}: invalid inventory or count')
    return value


def integer(value, label, low=0, high=MAX_COORD):
    require(type(value) is int and low <= value <= high, f'{label}: invalid integer')
    return value


def token(value, label, *, literal=False):
    require(type(value) is str and len(value) <= 140 and value.isascii(), f'{label}: invalid ASCII token')
    stripped = value.strip(ASCII_SPACE)
    require(TOKEN.fullmatch(stripped) is not None and not any(c in stripped for c in '";='),
            f'{label}: invalid ASCII token')
    return value if literal else stripped.upper()


def unique(items, label):
    require(len(set(items)) == len(items), f'{label}: duplicate ports or names')
    return items


def names(value, label, *, literal=False):
    items = inventory(value, 64, label)
    aliases = unique([token(item, label) for item in items], label)
    return tuple(items if literal else aliases)


def named_object(value, limit, label, *, literal=False):
    require(type(value) is dict and len(value) <= limit, f'{label}: invalid inventory or count')
    aliases = unique([token(key, label) for key in value], label)
    return dict(value) if literal else dict(zip(aliases, value.values()))


def digest(value, label):
    require(type(value) is str and len(value) == 64 and DIGEST.fullmatch(value), f'{label}: invalid SHA-256')
    return value


def digest_map(value, keys, label):
    return {key: digest(item, label) for key, item in fields(value, keys, label).items()}


def installed(value, label):
    """Use path components as the namespace so directory prefixes cannot be files."""
    require(type(value) is dict and 0 < len(value) <= MAX_INVENTORY, f'{label}: invalid installed inventory')
    result = {}
    for path, checksum in value.items():
        require(type(path) is str and 0 < len(path) <= 256, f'{label}: invalid installed path')
        parts = path.split('/')
        require(len(parts) <= 16 and all(PATH_PART.fullmatch(part) and part not in ('.', '..') for part in parts),
                f'{label}: invalid installed path')
        result[path] = digest(checksum, label)
    check_path_collisions(result, label)
    return result


def check_path_collisions(paths, label):
    for path in paths:
        parts = path.split('/')
        require(all('/'.join(parts[:index]) not in paths for index in range(1, len(parts))),
                f'{label}: ancestor/descendant installed path collision')


def blob(value, limit, label, *, text=True):
    require(type(value) is bytes and 0 < len(value) <= limit, f'{label}: empty or oversized byte evidence')
    if not text:
        return value
    try:
        decoded = value.decode('utf-8')
    except UnicodeDecodeError:
        raise InvalidEvidence(f'{label}: non-UTF-8 evidence') from None
    require(bool(decoded.strip(ASCII_SPACE)), f'{label}: empty text evidence')
    return decoded


def decimal(value, label):
    if type(value) is int:
        return Fraction(integer(value, label, -MAX_COORD, MAX_COORD))
    if type(value) is str:
        require(len(value) <= 48 and DECIMAL.fullmatch(value), f'{label}: invalid decimal')
        value = Decimal(value)
    require(type(value) is Decimal and value.is_finite(), f'{label}: invalid decimal')
    parts = value.as_tuple()
    require(len(parts.digits) <= 48 and -48 <= parts.exponent <= 48 and value.copy_abs() <= MAX_COORD,
            f'{label}: decimal outside evidence bounds')
    return Fraction(value)


@dataclass(frozen=True)
class JsonBounds:
    limit: int
    diagnostic: str
    children: dict


def json_inventory(limit, label, item=None):
    return JsonBounds(limit, f'{label}: invalid inventory or count', {None: item})


def json_fields(label, **children):
    return JsonBounds(len(children), f'{label}: invalid fields', children)


SOURCE_BOUNDS = {name: None for name in ARTIFACTS}
GDS_BOUNDS = json_fields(
    'GDS readback', master=None, dbu_nm=None, outline=json_inventory(4, 'GDS outline'),
    shapes=json_inventory(MAX_GEOMETRY, 'GDS shapes',
                          json_inventory(3, 'GDS shape', json_inventory(4, 'GDS shape'))),
    labels=json_inventory(MAX_INVENTORY, 'GDS labels',
                          json_inventory(3, 'GDS labels', json_inventory(2, 'GDS labels'))),
    terminals=json_inventory(MAX_INVENTORY, 'GDS terminals',
                             json_inventory(3, 'GDS terminals', json_inventory(2, 'GDS terminals'))),
)
PLACEMENT_BOUNDS = json_fields(
    'LEF readback orientation',
    gds_bounds=json_inventory(4, 'LEF readback GDS bounds'),
    lef_bounds=json_inventory(4, 'LEF readback LEF bounds'),
    gds_pin_texts=json_inventory(64, 'placement GDS pin texts', json_inventory(2, 'placement GDS pin text')),
    ports=json_inventory(64, 'LEF readback ports',
                         json_inventory(MAX_PORT_RECTS, 'LEF readback PORT', json_inventory(4, 'LEF readback PORT'))),
    landings=json_inventory(64, 'LEF readback landings', json_inventory(
        MAX_PORT_RECTS, 'LEF landing', json_inventory(2, 'LEF landing', json_inventory(2, 'LEF landing location')))),
)
LEF_BOUNDS = json_fields('LEF readback', dbu_per_micron=None,
                         placements=json_inventory(8, 'LEF readback orientations', PLACEMENT_BOUNDS))
LVS_BOUNDS = json_fields('mixed LVS', matched=None, layout_master=None, reference_master=None,
                         ports=json_inventory(64, 'mixed LVS'))
TRIP_ANALOG = ('vin_v', 'vdd_v', 'vss_v', 'low_min_v', 'low_max_v', 'high_min_v', 'high_max_v', 'trip_ramp_v')
TRIP_COUNTS = ('rises', 'falls')
SAMPLE_BOUNDS = json_fields('trip bench sample', **dict.fromkeys((*TRIP_ANALOG, *TRIP_COUNTS)))
TRIP_BOUNDS = json_fields('trip bench', roles=json_inventory(64, 'trip bench roles'),
                          samples=json_inventory(16, 'trip bench samples', SAMPLE_BOUNDS))
REBUILD_BOUNDS = json_fields('rebuild report', second_run_id=None,
                             first=json_fields('rebuild first build', **SOURCE_BOUNDS),
                             second=json_fields('rebuild second build', **SOURCE_BOUNDS))
KEEPOUT_BOUNDS = json_fields('analog keepout', master=None, frame=None, purpose=None,
                             bounds=json_inventory(4, 'analog keepout'))
REPORT_BOUNDS = {
    kind: json_fields(f'{kind} report', kind=None, run_id=None, tool_lock=None,
                      installed=JsonBounds(MAX_INVENTORY, f'{kind} report: invalid installed inventory', {}),
                      sources=json_fields(f'{kind} report sources', **SOURCE_BOUNDS), data=bounds)
    for kind, bounds in {'gds': GDS_BOUNDS, 'lef': LEF_BOUNDS, 'lvs': LVS_BOUNDS,
                         'trip': TRIP_BOUNDS, 'rebuild': REBUILD_BOUNDS}.items()
}


class BoundedJson:
    """Decode JSON scalars with the stdlib and bound collections before inserting members."""

    def __init__(self, source, label):
        self.source = source
        self.label = label
        self.decoder = json.JSONDecoder(parse_int=self.parse_int, parse_float=self.parse_float,
                                        parse_constant=self.nonfinite)

    def parse_int(self, source):
        require(len(source) <= 11, f'{self.label}: oversized JSON integer')
        return integer(int(source), self.label, -MAX_COORD, MAX_COORD)

    def parse_float(self, source):
        require(len(source) <= 48 and DECIMAL.fullmatch(source), f'{self.label}: invalid JSON decimal')
        value = Decimal(source)
        decimal(value, self.label)
        return value

    def nonfinite(self, _):
        raise InvalidEvidence(f'{self.label}: non-finite JSON number')

    def space(self, index):
        return JSON_SPACE.match(self.source, index).end()

    def expect(self, index, char):
        require(self.source.startswith(char, index), f'{self.label}: malformed JSON')
        return self.space(index + 1)

    def value(self, index, depth, bounds):
        opener = self.source[index:index + 1]
        if opener not in ('{', '['):
            # The decoder scans quoted strings once, including escape sequences.
            value, end = self.decoder.raw_decode(self.source, index)
            return value, self.space(end)
        require(depth < 24, f'{self.label}: JSON depth exceeds limit')
        index = self.space(index + 1)
        if opener == '{':
            result = {}
            closer, kind = '}', 'object'
        else:
            result = []
            closer, kind = ']', 'array'
        if self.source.startswith(closer, index):
            return result, self.space(index + 1)
        limit = bounds.limit if bounds else MAX_GEOMETRY
        diagnostic = bounds.diagnostic if bounds else f'{self.label}: JSON {kind} exceeds count limit'
        children = bounds.children if bounds else {}
        while True:
            require(len(result) < limit, diagnostic)
            key = None
            if opener == '{':
                require(self.source.startswith('"', index), f'{self.label}: malformed JSON')
                key, end = self.decoder.raw_decode(self.source, index)
                require(key not in result, f'{self.label}: duplicate JSON key')
                index = self.expect(self.space(end), ':')
            value, index = self.value(index, depth + 1, children.get(key, children.get(None)))
            if opener == '{':
                result[key] = value
            else:
                result.append(value)
            if self.source.startswith(closer, index):
                return result, self.space(index + 1)
            index = self.expect(index, ',')


def json_document(data, label, bounds):
    source = blob(data, MAX_REPORT_BYTES, label)
    decoder = BoundedJson(source, label)
    try:
        value, end = decoder.value(decoder.space(0), 0, bounds)
    except json.JSONDecodeError:
        raise InvalidEvidence(f'{label}: malformed JSON') from None
    require(end == len(source), f'{label}: malformed JSON')
    return value


def rectangle(values, label):
    require(values[0] < values[2] and values[1] < values[3], f'{label}: empty or reversed rectangle')
    return values


def coords(value, length, label):
    return tuple(integer(item, label, -MAX_COORD, MAX_COORD)
                 for item in inventory(value, length, label, exact=length))


def box(value, label):
    return rectangle(coords(value, 4, label), label)


def read_project():
    tech = {name: (ROOT / name).read_bytes() for name in TECH_FILES}
    layers, rules, stack = (json.loads(source, parse_float=Decimal) for source in tech.values())
    rules = {rule['id']: rule for rule in rules['rules']}
    design = json.loads((ROOT / 'examples/analog/design/comparator.json').read_bytes())
    devices = {name: json.loads((ROOT / 'devices' / (name + '.json')).read_bytes())
               for name in {device['device'] for device in design['devices']}}
    return tech, Technology(layers, rules, stack), design, devices


class Technology:
    def __init__(self, layers, rules, stack):
        self.dbu_nm = Fraction(layers['database_unit_nm']['value'])
        self.units = 1000 / self.dbu_nm
        self.grid = Fraction(rules['GRID.1']['value'], 1000) / self.dbu_nm
        # The technology LEF emits layer names with their stack spelling.
        layer_names = [item.get('layer', item.get('via_layer')) for item in stack['rows'][2:]]
        self.lef_layers = {name: name.upper() for name in layer_names}
        routing = list(self.lef_layers.values())
        self.vias = {cut: (lower, upper) for lower, cut, upper in zip(routing, routing[1:], routing[2:])
                     if cut.startswith('VIA')}
        self.layers = frozenset(routing)
        self.metals = self.layers - self.vias.keys()
        self.width = {layer: rules[layer + '.1']['value'] / self.dbu_nm for layer in self.layers}
        self.space = {layer: rules[layer + '.2']['value'] / self.dbu_nm for layer in self.layers}
        self.wide = defaultdict(list)
        for rule in rules.values():
            if rule['kind'] == 'wide_space':
                width, length = (rule['conditions'][key] / self.dbu_nm
                                 for key in ('width_gt_nm', 'length_gt_nm'))
                self.wide[rule['layers'][0].upper()].append((width, length, rule['value'] / self.dbu_nm))
        self.landings = {}
        self.enclosures = {}
        for cut, adjacent in self.vias.items():
            sizes = {cut: (self.width[cut],) * 2}
            self.enclosures[cut] = {}
            for index, metal in enumerate(adjacent):
                enclosure = rules[metal + ('.4' if index == 0 else '.3')]['value'] / self.dbu_nm
                self.enclosures[cut][metal] = enclosure
                extended = max(self.width[metal], self.width[cut] + 2 * enclosure)
                across = max(self.width[metal], self.width[cut])
                sizes[metal] = (extended, across) if int(metal[5:]) % 2 else (across, extended)
            self.landings[cut] = sizes

    def track(self, layer, location):
        # Preferred routing is horizontal on odd metals and vertical on even metals.
        axis = int(layer[5:]) % 2
        pitch = self.width[layer] + self.space[layer]
        return (location[axis] - TRACK_OFFSET_GRID_STEPS * self.grid) % pitch == 0


class LefReader:
    """Parse the bounded rectangular macro LEF subset used for the handoff."""

    def __init__(self, source, tech):
        self.tokens = []
        for item in LEF_TOKEN.finditer(source):
            if source[item.start()] == '#':
                continue
            require(len(self.tokens) < 16 * MAX_GEOMETRY, 'LEF: token count exceeds limit')
            word = item.group()
            require(word.isascii(), 'LEF: invalid ASCII token')
            self.tokens.append(word)
        self.index = 0
        self.rectangles = 0
        self.tech = tech

    def peek(self):
        return self.tokens[self.index].upper() if self.index < len(self.tokens) else None

    def take(self):
        require(self.index < len(self.tokens), 'LEF: unexpected end of file')
        raw = self.tokens[self.index]
        self.index += 1
        return raw

    def expect(self, *words):
        for word in words:
            require(self.take().upper() == word, f'LEF: expected {word}')

    def coord(self):
        value = decimal(self.take(), 'LEF coordinate') * self.tech.units
        # Preserve an off-grid coordinate for the geometric checks.
        require(abs(value) <= MAX_COORD, 'LEF coordinate: outside evidence bounds')
        return int(value) if value.denominator == 1 else value

    def geometry(self, entries, *, obstruction=False):
        while self.peek() == 'LAYER':
            self.expect('LAYER')
            layer = token(self.take(), 'LEF layer', literal=True)
            width = None
            if obstruction and self.peek() == 'DESIGNRULEWIDTH':
                self.expect('DESIGNRULEWIDTH')
                width = self.coord()
                require(width > 0, 'LEF OBS: invalid DESIGNRULEWIDTH')
            self.expect(';')
            require(self.peek() == 'RECT', 'LEF: LAYER without RECT')
            while self.peek() == 'RECT':
                self.expect('RECT')
                require(obstruction or len(entries) < MAX_PORT_RECTS, 'LEF: PORT rectangle count exceeds limit')
                self.rectangles += 1
                require(self.rectangles <= MAX_GEOMETRY, 'LEF: rectangle count exceeds limit')
                rect = rectangle(tuple(self.coord() for _ in range(4)), 'LEF')
                self.expect(';')
                entries.append((layer, rect, width))
        self.expect('END')

    def read(self):
        self.expect('VERSION', '5.8', ';')
        for tag, value in (('BUSBITCHARS', '"[]"'), ('DIVIDERCHAR', '"/"')):
            if self.peek() == tag:
                self.expect(tag, value, ';')
        self.expect('UNITS', 'DATABASE', 'MICRONS')
        require(decimal(self.take(), 'LEF DBU') == self.tech.units, 'LEF: wrong DBU')
        self.expect(';', 'END', 'UNITS', 'MACRO')
        master = token(self.take(), 'LEF master', literal=True)
        self.expect('CLASS')
        macro_class = token(self.take(), 'LEF CLASS')
        self.expect(';', 'ORIGIN')
        origin = self.coord(), self.coord()
        self.expect(';', 'SIZE')
        width = self.coord()
        self.expect('BY')
        height = self.coord()
        self.expect(';')
        symmetry = []
        if self.peek() == 'SYMMETRY':
            self.expect('SYMMETRY')
            while self.peek() in LEF_SYMMETRY:
                require(len(symmetry) < 3, 'LEF: invalid symmetry inventory')
                symmetry.append(self.take().upper())
            self.expect(';')
            unique(symmetry, 'LEF symmetry')
            require(symmetry, 'LEF: empty symmetry')
        pins = {}
        folded_pins = set()
        while self.peek() == 'PIN':
            self.expect('PIN')
            pin = token(self.take(), 'LEF pin', literal=True)
            folded = pin.upper()
            require(folded not in folded_pins, 'LEF: duplicate ports or names')
            require(len(pins) < 64, 'LEF: port count exceeds limit')
            folded_pins.add(folded)
            self.expect('DIRECTION')
            direction = token(self.take(), 'LEF DIRECTION')
            self.expect(';', 'USE')
            use = token(self.take(), 'LEF USE')
            self.expect(';')
            entries = []
            port_groups = []
            while self.peek() == 'PORT':
                self.expect('PORT')
                start = len(entries)
                self.geometry(entries)
                require(len(entries) > start, 'LEF PORT: empty geometry')
                group = defaultdict(list)
                for layer, rect, _ in entries[start:]:
                    group[layer].append(rect)
                require(not any(same_port_geometry(group, previous) for previous in port_groups),
                        'LEF PORT: duplicate ports or names')
                port_groups.append(group)
            unique(entries, 'LEF PORT')
            self.expect('END')
            require(self.take() == pin, 'LEF: mismatched END pin')
            pins[pin] = direction, use, entries
        obstructions = []
        if self.peek() == 'OBS':
            self.expect('OBS')
            self.geometry(obstructions, obstruction=True)
        self.expect('END')
        require(self.take() == master, 'LEF: mismatched END master')
        self.expect('END', 'LIBRARY')
        require(self.peek() is None, 'LEF: content after END LIBRARY')
        return master, macro_class, origin, (width, height), symmetry, pins, obstructions


def netlist(source, label, device_subcircuits):
    """Read the library subset with positional X/M cards and continuation lines."""
    cards = []
    for raw in StringIO(source, newline=None):
        words = NETLIST_WORD.finditer(raw)
        first = next(words, None)
        if first is None or raw[first.start()] in '*#$':
            continue
        # A comment begins at a token boundary, so a net such as BUS#1 or
        # BUS$1 keeps its full spelling.
        start = first.start()
        if raw[start] == '+':
            require(cards, f'{label}: orphan continuation')
            card = cards[-1]
            start += 1
        else:
            require(len(cards) < MAX_INVENTORY, f'{label}: card count exceeds limit')
            card = []
            cards.append(card)
        if start < first.end():
            require(len(card) < 128, f'{label}: card count exceeds limit')
            card.append(raw[start:first.end()])
        for word in words:
            if raw[word.start()] in '#$':
                break
            require(len(card) < 128, f'{label}: card count exceeds limit')
            card.append(word.group())

    definitions = {}
    active = None
    ended = False
    for words in cards:
        # These delimiters can change the positional fields read by ngspice.
        require(not any(c in word for word in words for c in '(),'), f'{label}: unsupported netlist delimiter')
        tag = token(words[0], label)
        args = words[1:]
        require(not ended, f'{label}: content after .end')
        if tag == '.SUBCKT':
            require(active is None and len(args) >= 1, f'{label}: invalid .subckt')
            active = token(args[0], label)
            require(active not in definitions, f'{label}: duplicate subcircuit name')
            require(active not in device_subcircuits, f'{label}: local subcircuit shadows a kit device subcircuit')
            definitions[active] = names(args[1:], label), {}
        elif tag == '.ENDS':
            require(active is not None and (not args or (len(args) == 1 and token(args[0], label) == active)),
                    f'{label}: invalid .ends')
            active = None
        elif tag == '.END':
            require(active is None and not args, f'{label}: invalid .end')
            ended = True
        else:
            require(active is not None and tag.startswith(('X', 'M')) and len(args) >= 2,
                    f'{label}: unsupported instance or directive')
            instances = definitions[active][1]
            require(tag not in instances, f'{label}: duplicate instance name')
            nodes = []
            parameters = {}
            for word in args:
                if '=' not in word:
                    require(not parameters, f'{label}: positional token after parameters')
                    nodes.append(token(word, label))
                    continue
                param, value = word.split('=', 1)
                param = token(param, label)
                require(param not in parameters, f'{label}: duplicate parameter name')
                parameters[param] = decimal(value, f'{label} parameter')
            require(len(nodes) >= 2, f'{label}: missing instance terminals or model')
            instances[tag] = tuple(nodes[:-1]), nodes[-1], parameters
    require(active is None and definitions, f'{label}: missing or incomplete subcircuit')
    return definitions, ended


def read_gds(data, tech):
    data = fields(data, GDS_BOUNDS.children, 'GDS readback')
    require(decimal(data['dbu_nm'], 'GDS DBU') == tech.dbu_nm, 'GDS: wrong DBU')
    shapes = []
    for row in inventory(data['shapes'], MAX_GEOMETRY, 'GDS shapes'):
        layer, purpose, rect = inventory(row, 3, 'GDS shape', exact=3)
        layer, purpose = token(layer, 'GDS layer'), token(purpose, 'GDS purpose')
        require(layer in tech.layers and (purpose == 'DRAWING' or (purpose == 'FILL' and layer in tech.metals)),
                'GDS shape: unknown layer or purpose')
        shapes.append((layer, purpose, box(rect, 'GDS shape')))

    def points(key):
        rows = []
        aliases = []
        for row in inventory(data[key], MAX_INVENTORY, f'GDS {key}'):
            name, layer, location = inventory(row, 3, f'GDS {key}', exact=3)
            alias = token(name, f'GDS {key}')
            if key == 'terminals' or alias in PIN_ROLES:
                aliases.append(alias)
            layer = token(layer, f'GDS {key} layer')
            require(layer in tech.metals, f'GDS {key}: unknown metal layer')
            rows.append((name, layer, coords(location, 2, f'GDS {key}')))
        unique(aliases, f'GDS {key}')
        return rows

    token(data['master'], 'GDS master')
    return (data['master'], box(data['outline'], 'GDS outline'), shapes,
            points('labels'), points('terminals'))


def read_placements(data, tech):
    data = fields(data, LEF_BOUNDS.children, 'LEF readback')
    require(integer(data['dbu_per_micron'], 'LEF readback DBU') == tech.units, 'LEF readback: wrong DBU')
    placements = {}
    for direction, record in named_object(data['placements'], 8, 'LEF readback orientations').items():
        require(direction in ORIENTATIONS, 'LEF readback: unknown orientation')
        record = fields(record, PLACEMENT_BOUNDS.children, 'LEF readback orientation')
        texts = {name: coords(point, 2, 'placement GDS pin text')
                 for name, point in named_object(record['gds_pin_texts'], 64, 'placement GDS pin texts',
                                                 literal=True).items()}
        ports = {}
        for name, rows in named_object(record['ports'], 64, 'LEF readback ports', literal=True).items():
            rects = [box(rect, 'LEF readback PORT') for rect in inventory(rows, MAX_PORT_RECTS, 'LEF readback PORT')]
            ports[name] = unique(rects, 'LEF readback PORT')
        landings = {}
        for name, rows in named_object(record['landings'], 64, 'LEF readback landings', literal=True).items():
            landings[name] = []
            for row in inventory(rows, MAX_PORT_RECTS, 'LEF landing'):
                via, point = inventory(row, 2, 'LEF landing', exact=2)
                via = token(via, 'LEF landing via')
                require(via in tech.vias, 'LEF landing: unknown via')
                landings[name].append((via, coords(point, 2, 'LEF landing location')))
        placements[direction] = (box(record['gds_bounds'], 'LEF readback GDS bounds'),
                                 box(record['lef_bounds'], 'LEF readback LEF bounds'), texts, ports, landings)
    return placements


def read_lvs(data):
    data = fields(data, LVS_BOUNDS.children, 'mixed LVS')
    require(type(data['matched']) is bool, 'mixed LVS: invalid match flag')
    token(data['layout_master'], 'mixed LVS layout master')
    return (data['matched'], data['layout_master'],
            token(data['reference_master'], 'mixed LVS reference master'),
            names(data['ports'], 'mixed LVS', literal=True))


def read_trip(data):
    data = fields(data, TRIP_BOUNDS.children, 'trip bench')
    roles = {pin: token(role, 'trip bench role')
             for pin, role in named_object(data['roles'], 64, 'trip bench roles').items()}
    samples = {}
    for point, sample in named_object(data['samples'], 16, 'trip bench samples').items():
        sample = fields(sample, SAMPLE_BOUNDS.children, 'trip bench sample')
        row = {key: decimal(sample[key], f'trip bench {key}') for key in TRIP_ANALOG
               if key != 'trip_ramp_v' or sample[key] is not None}
        row.update({key: integer(sample[key], f'trip bench {key}', high=MAX_GEOMETRY) for key in TRIP_COUNTS})
        require(row['low_min_v'] <= row['low_max_v'] and row['high_min_v'] <= row['high_max_v'],
                'trip bench: inverted rail extrema')
        samples[point] = row
    return roles, samples


def read_keepout(raw):
    data = fields(json_document(raw, 'analog keepout', KEEPOUT_BOUNDS), KEEPOUT_BOUNDS.children, 'analog keepout')
    return (token(data['master'], 'analog keepout', literal=True), token(data['frame'], 'analog keepout'),
            token(data['purpose'], 'analog keepout'), box(data['bounds'], 'analog keepout'))


def artifact_map(value, label):
    value = fields(value, ARTIFACTS, label)
    for name, raw in value.items():
        blob(raw, MAX_ARTIFACT_BYTES if name == 'gds' else MAX_TEXT_BYTES, f'{label} {name}', text=name != 'gds')
    return value


def receipt_data(receipts, recipient, report_anchors, trusted_kit, sources):
    records = {}
    for kind in REPORTS:
        label = f'{kind} report'
        receipt = fields(receipts[kind], ('exit_code', 'sha256', 'report'), f'{kind} receipt')
        exit_code = integer(receipt['exit_code'], f'{kind} exit code', -MAX_COORD)
        require(exit_code == 0, f'{kind}: nonzero tool exit code')
        pinned_hash, pinned_exit_code = report_anchors[kind]
        require(exit_code == pinned_exit_code, f'{kind}: recipient tool exit code mismatch')
        bounds = REPORT_BOUNDS[kind]
        document = fields(json_document(receipt['report'], label, bounds), bounds.children, label)
        report_hash = sha256(receipt['report']).hexdigest()
        require(digest(receipt['sha256'], f'{kind} receipt') == report_hash, f'{label}: receipt digest mismatch')
        require(pinned_hash == report_hash, f'{label}: recipient report anchor mismatch')
        require(document['kind'] == kind and document['run_id'] == recipient['run_id'],
                f'{label}: wrong kind or recipient run')
        require(digest(document['tool_lock'], label) == recipient['tool_lock'], f'{label}: wrong tool lock')
        observed_kit = installed(document['installed'], label)
        check_path_collisions(observed_kit.keys() | trusted_kit.keys(), label)
        require(not any(path in trusted_kit and trusted_kit[path] != value for path, value in observed_kit.items()),
                f'{label}: conflicting installed-path digest')
        require(observed_kit == trusted_kit, f'{label}: installed inventory differs from recipient')
        require(digest_map(document['sources'], ARTIFACTS, f'{label} sources') == sources,
                f'{label}: source digest mismatch')
        records[kind] = document['data']
    return records


def report_pins(value):
    pins = {}
    for kind, anchor in fields(value, REPORTS, 'recipient report anchors').items():
        label = f'recipient {kind} report anchor'
        anchor = fields(anchor, ('sha256', 'exit_code'), label)
        pins[kind] = digest(anchor['sha256'], label), integer(anchor['exit_code'], f'{label} exit code', -MAX_COORD)
    require(len({checksum for checksum, _ in pins.values()}) == len(REPORTS), 'recipient: duplicate report anchors')
    return pins


def load_evidence(bundle):
    bundle = fields(bundle, ('recipient', 'artifacts', 'second_build', 'receipts'), 'bundle')
    recipient = fields(bundle['recipient'], ('run_id', 'tool_lock', 'installed', 'sources', 'reports'), 'recipient')
    token(recipient['run_id'], 'recipient run')
    lock = sha256((ROOT / 'env/tools.lock.json').read_bytes()).hexdigest()
    require(digest(recipient['tool_lock'], 'recipient') == lock, 'recipient: wrong tool lock')
    pinned_reports = report_pins(recipient['reports'])
    kit = installed(recipient['installed'], 'recipient')
    require(set(KIT_FILES) <= kit.keys(), 'recipient: missing installed kit inputs')
    tech_sources, tech, design, devices = read_project()
    require(all(kit[path] == sha256(raw).hexdigest() for path, raw in tech_sources.items()),
            'recipient: wrong installed technology digest')
    artifacts = artifact_map(bundle['artifacts'], 'artifact')
    second = artifact_map(bundle['second_build'], 'second-build artifact')
    sources = {name: sha256(raw).hexdigest() for name, raw in artifacts.items()}
    require(digest_map(recipient['sources'], ARTIFACTS, 'recipient sources') == sources,
            'recipient: source digest mismatch')
    receipts = fields(bundle['receipts'], REPORTS, 'receipts')
    records = receipt_data(receipts, recipient, pinned_reports, kit, sources)
    reproduction = fields(records['rebuild'], REBUILD_BOUNDS.children, 'rebuild report')
    second_run = token(reproduction['second_run_id'], 'rebuild second run')
    require(second_run != token(recipient['run_id'], 'recipient run'), 'rebuild: second run reuses recipient run')
    require(digest_map(reproduction['first'], ARTIFACTS, 'rebuild first build') == sources,
            'rebuild: first-build source digest mismatch')
    require(digest_map(reproduction['second'], ARTIFACTS, 'rebuild second build')
            == {name: sha256(raw).hexdigest() for name, raw in second.items()},
            'rebuild: second-build source digest mismatch')
    gds = read_gds(records['gds'], tech)
    device_subcircuits = {contract['spice_model'].upper() + '_X' for contract in devices.values()}
    readers = {
        'lef': lambda raw: LefReader(raw.decode('utf-8'), tech).read(),
        'cdl': lambda raw: netlist(raw.decode('utf-8'), 'CDL', device_subcircuits),
        'spice': lambda raw: netlist(raw.decode('utf-8'), 'SPICE', device_subcircuits),
        'keepout': read_keepout,
    }
    parsed = {name: read(artifacts[name]) for name, read in readers.items()}
    for name, read in readers.items():
        if second[name] != artifacts[name]:
            read(second[name])
    placements = read_placements(records['lef'], tech)
    lvs = read_lvs(records['lvs'])
    trip = read_trip(records['trip'])
    identical = all(artifacts[name] == second[name] for name in ARTIFACTS)
    return Evidence(tech, design, devices, gds, parsed['lef'], placements, parsed['cdl'], parsed['spice'],
                    parsed['keepout'], lvs, trip, identical)


@dataclass(frozen=True)
class Evidence:
    tech: Technology
    design: dict
    devices: dict
    gds: tuple
    lef: tuple
    placements: dict
    cdl: tuple
    spice: tuple
    keepout: tuple
    lvs: tuple
    trip: tuple
    identical: bool


ORIENTATIONS = {
    'N': (1, 0, 0, 1), 'W': (0, -1, 1, 0), 'S': (-1, 0, 0, -1), 'E': (0, 1, -1, 0),
    'FN': (-1, 0, 0, 1), 'FS': (1, 0, 0, -1), 'FW': (0, 1, 1, 0), 'FE': (0, -1, -1, 0),
}


def apply(matrix, point):
    a, b, c, d = matrix
    x, y = point
    return a*x + b*y, c*x + d*y


def oriented(matrix, rect):
    x1, y1, x2, y2 = rect
    corners = [apply(matrix, (x, y)) for x in (x1, x2) for y in (y1, y2)]
    xs, ys = zip(*corners)
    return min(xs), min(ys), max(xs), max(ys)


def enabled_orientations(symmetry):
    possible = {ORIENTATIONS['N']}
    pending = list(possible)
    while pending:
        a, b, c, d = pending.pop()
        for name in symmetry:
            matrix = ORIENTATIONS[LEF_SYMMETRY[name]]
            e, g = apply(matrix, (a, c))
            f, h = apply(matrix, (b, d))
            if (e, f, g, h) not in possible:
                possible.add((e, f, g, h))
                pending.append((e, f, g, h))
    return {name for name, transform in ORIENTATIONS.items() if transform in possible}


def translate(rect, delta):
    dx, dy = delta
    x1, y1, x2, y2 = rect
    return x1 + dx, y1 + dy, x2 + dx, y2 + dy


def lower_left(rect):
    return -rect[0], -rect[1]


def contains(outer, inner):
    return (outer[0] <= inner[0] <= inner[2] <= outer[2]
            and outer[1] <= inner[1] <= inner[3] <= outer[3])


def at(rect, point):
    x, y = point
    return contains(rect, (x, y, x, y))


def spans(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def overlaps(a, b):
    x1, y1, x2, y2 = spans(a, b)
    return x1 < x2 and y1 < y2


def touches(a, b):
    x1, y1, x2, y2 = spans(a, b)
    return (x1 <= x2 and y1 < y2) or (x1 < x2 and y1 <= y2)


def covered(rect, masks):
    """Test exact union coverage by checking the intervals in each X slab."""
    clipped = []
    for mask in masks:
        if contains(mask, rect):
            return True
        x1, y1, x2, y2 = spans(mask, rect)
        if x1 < x2 and y1 < y2:
            clipped.append((x1, y1, x2, y2))
    xs = sorted({rect[0], rect[2], *(x for a, _, b, _ in clipped for x in (a, b))})
    clipped.sort(key=lambda item: item[1])
    for left, right in zip(xs, xs[1:]):
        height = rect[1]
        for x1, y1, x2, y2 in clipped:
            if x1 <= left and right <= x2:
                if height < y1:
                    break
                height = max(height, y2)
                if height >= rect[3]:
                    break
        if height < rect[3]:
            return False
    return True


def same_port_geometry(first, second):
    """Check mutual union coverage on each layer, independent of rectangle tiling."""
    return first.keys() == second.keys() and all(
        covered(rect, other[layer])
        for group, other in ((first, second), (second, first))
        for layer, rects in group.items()
        for rect in rects
    )


def width(rect):
    return min(rect[2] - rect[0], rect[3] - rect[1])


def width_sections(rectangles):
    """Keep joined wire widths in both directions before carving port windows."""
    def transpose(rect):
        left, bottom, right, top = rect
        return bottom, left, top, right

    def along_x(rects):
        edges = sorted({x for left, _, right, _ in rects for x in (left, right)})
        rects = sorted(rects, key=lambda rect: rect[1])
        active = {}
        for left, right in zip(edges, edges[1:]):
            intervals = []
            for start, bottom, end, top in rects:
                if start <= left and right <= end:
                    if intervals and bottom <= intervals[-1][1]:
                        intervals[-1] = intervals[-1][0], max(intervals[-1][1], top)
                    else:
                        intervals.append((bottom, top))
            current = {interval: active.get(interval, left) for interval in intervals}
            for (bottom, top), start in active.items():
                if (bottom, top) not in current:
                    yield start, bottom, left, top
            active = current
        for (bottom, top), start in active.items():
            yield start, bottom, edges[-1], top

    return set(rectangles).union(along_x(rectangles), map(transpose, along_x(list(map(transpose, rectangles)))))


def on_grid(values, grid):
    return all(value % grid == 0 for value in values)


class Wiring:
    """Find conductive components and keep fill out of the connectivity graph."""

    def __init__(self, shapes):
        self.boxes = []
        self.parent = []
        self.drawing = defaultdict(list)
        self.occupied = defaultdict(list)
        for layer, purpose, rect in shapes:
            self.occupied[layer].append(rect)
            if purpose == 'DRAWING':
                index = len(self.boxes)
                self.boxes.append(rect)
                self.parent.append(index)
                self.drawing[layer].append(index)

    def root(self, index):
        while self.parent[index] != index:
            self.parent[index] = self.parent[self.parent[index]]
            index = self.parent[index]
        return index

    def join(self, index, other):
        self.parent[self.root(index)] = self.root(other)

    def connect(self, tech):
        for layer in tech.metals:
            indices = self.drawing[layer]
            for position, index in enumerate(indices):
                for other in indices[:position]:
                    if touches(self.boxes[index], self.boxes[other]):
                        self.join(index, other)
        for layer, metals in tech.vias.items():
            for index in self.drawing[layer]:
                cut = self.boxes[index]
                if (cut[2] - cut[0], cut[3] - cut[1]) != (tech.width[layer],) * 2:
                    return f'GDS {layer}: via cut size differs from the kit'
                for metal in metals:
                    indices = self.drawing[metal]
                    neighbors = [other for other in indices if overlaps(cut, self.boxes[other])]
                    if not covered(cut, (self.boxes[other] for other in neighbors)):
                        return f'GDS {layer}: via cut is off its conductor'
                    enclosure = tech.enclosures[layer][metal]
                    if enclosure:
                        # The kit accepts either opposite pair, independent of routing direction.
                        left, bottom, right, top = cut
                        x_enclosure = (left - enclosure, bottom, right + enclosure, top)
                        y_enclosure = (left, bottom - enclosure, right, top + enclosure)
                        if not any(covered(rect, (self.boxes[other] for other in indices))
                                   for rect in (x_enclosure, y_enclosure)):
                            return f'GDS {layer}: insufficient {metal.lower()} via enclosure'
                    for other in neighbors:
                        self.join(index, other)
        return None

    def point_nets(self, layer, point):
        return {self.root(index) for index in self.drawing[layer] if at(self.boxes[index], point)}

    def metal_parts(self, layer, net):
        return [self.boxes[index] for index in self.drawing[layer] if self.root(index) == net]

    def foreign_parts(self, layer, net):
        foreign = [self.boxes[index] for index in self.drawing[layer] if self.root(index) != net]
        drawing = {self.boxes[index] for index in self.drawing[layer]}
        return foreign + [rect for rect in self.occupied[layer] if rect not in drawing]


def check_netlist(parsed, design, devices, label):
    definitions, ended = parsed
    master = design['name'].upper()
    terminals = tuple(design['pins'])
    if master not in definitions:
        return f'{label}: comparator master mismatch'
    ports, instances = definitions[master]
    if ports != terminals:
        return f'{label}: comparator terminal order mismatch'
    if ended and label == 'SPICE':
        return 'SPICE: .end makes the package unsuitable for inclusion'
    if len(definitions) == 2 and len(instances) == 1:
        (name, (nodes, child, parameters)), = instances.items()
        if (not name.startswith('X') or child not in definitions or child == master
                or nodes != terminals or parameters or definitions[child][0] != terminals):
            return f'{label}: wrapper positional connection mismatch'
        instances = definitions[child][1]
    elif len(definitions) != 1:
        return f'{label}: unexpected subcircuit inventory'

    internal = dict(zip(terminals, terminals))
    seen_nets = set(terminals) | GLOBAL_NETS
    if len(instances) != len(design['devices']):
        return f'{label}: comparator device inventory mismatch'
    for device in design['devices']:
        contract = devices[device['device']]
        name = device['name']
        native, guarded = name in instances, 'X' + name in instances
        if native == guarded:
            return f'{label}: comparator device inventory mismatch'
        nodes, model, parameters = instances[name if native else 'X' + name]
        expected_model = contract['spice_model'].upper()
        if guarded:
            expected_model += '_X'
        if model != expected_model:
            return f'{label}: {name} device polarity or model mismatch'
        expected = [device['terminals'][term['name']] for term in contract['terminals']]
        if len(nodes) != len(expected):
            return f'{label}: {name} positional device terminals mismatch'
        for wanted, actual in zip(expected, nodes):
            if wanted not in internal and actual not in seen_nets:
                internal[wanted] = actual
                seen_nets.add(actual)
            if internal.get(wanted) != actual:
                return f'{label}: {name} positional device terminals mismatch'
        sizes = device['parameters']
        expected_params = {'W': Fraction(sizes['W'], 10**9), 'L': Fraction(sizes['L'], 10**9),
                           'NF': sizes['NF'], 'M': sizes['M']}
        if parameters != expected_params:
            return f'{label}: {name} device parameters mismatch'
    return None


def check_ports(ports, pins, public_labels, terminals, wiring, outline, tech):
    if tuple(ports) != pins:
        return 'LEF: ordered six-pin interface mismatch'
    terminals = {name: (layer, point) for name, layer, point in terminals}
    if public_labels.keys() != set(pins) or terminals.keys() != set(pins):
        return 'GDS: missing or unexpected external label or extracted terminal'
    owners = {}
    for name in pins:
        direction, use, rectangles = ports[name]
        if (direction, use) != PIN_ROLES[name][:2]:
            return f'LEF {name}: pin direction or use mismatch'
        layer, point = public_labels[name]
        nets = wiring.point_nets(layer, point)
        if layer != 'METAL2' or len(nets) != 1:
            return f'GDS {name}: pin text is off its metal2 conductor'
        net, = nets
        terminal_layer, terminal_point = terminals[name]
        if terminal_layer == 'METAL2' or wiring.point_nets(terminal_layer, terminal_point) != {net}:
            return f'GDS {name}: net identity is unconfirmed through vias'
        if net in owners.values():
            return f'GDS {name}: shorted public pin conductors'
        owners[name] = net
        conductor = wiring.metal_parts('METAL2', net)
        if not any(at(rect, point) for _, rect, _ in rectangles):
            return f'LEF {name}: PORT misses the external pin text'
        for port_layer, rect, _ in rectangles:
            if (tech.lef_layers.get(port_layer) != 'METAL2' or not contains(outline, rect)
                    or not on_grid(rect, tech.grid)):
                return f'LEF {name}: illegal or off-grid metal2 PORT'
            if not covered(rect, conductor):
                return f'LEF {name}: PORT is off its labelled metal2 conductor'
    return owners


def obstructions(entries, ports, occupied, outline, tech):
    exposed = [rect for _, _, boxes in ports.values() for _, rect, _ in boxes]
    blocked = defaultdict(list)
    for name, rect, rule_width in entries:
        layer = tech.lef_layers.get(name)
        if layer is None or not contains(outline, rect) or not on_grid(rect, tech.grid):
            return 'LEF OBS: illegal layer or off-grid obstruction'
        if rule_width is not None and (layer not in tech.metals or rule_width < width(rect)
                                       or rule_width % tech.grid):
            return 'LEF OBS: invalid obstruction spacing width'
        if layer == 'METAL2' and any(overlaps(rect, port) for port in exposed):
            return 'LEF OBS: obstruction overlaps a PORT access window'
        blocked[layer].append((rect, rule_width))
    for layer, rectangles in occupied.items():
        masks = exposed if layer == 'METAL2' else []
        obstacle_geometry = [rect for rect, _ in blocked[layer]]
        for rect in rectangles:
            if not covered(rect, obstacle_geometry + masks):
                return f'LEF OBS {layer.lower()}: uncovered occupied geometry'
        if layer in tech.metals:
            for rect in width_sections(rectangles):
                if width(rect) <= tech.width[layer]:
                    continue
                qualified = [part for part, rule in blocked[layer]
                             if (width(part) if rule is None else rule) >= width(rect)]
                if not covered(rect, qualified + masks):
                    return f'LEF OBS {layer.lower()}: obstruction understates drawn spacing width'
    return blocked


def distance_ok(rect, obstacle, spacing, wide, route_width, obstacle_width):
    x1, y1, x2, y2 = spans(rect, obstacle)
    parallel = max(x2 - x1, y2 - y1)
    spacing = max([spacing] + [gap for minimum_width, minimum_length, gap in wide
                               if max(route_width, obstacle_width) >= minimum_width
                               and parallel >= minimum_length])
    dx, dy = max(0, x1 - x2), max(0, y1 - y2)
    return dx*dx + dy*dy >= spacing*spacing


def legal_landing(via, point, rect, outline, obstacles, tech):
    adjacent = tech.vias[via]
    if 'METAL2' not in adjacent or not all(tech.track(layer, point) for layer in adjacent):
        return False
    for layer, (w, h) in tech.landings[via].items():
        x, y = point
        landing = (x - w/2, y - h/2, x + w/2, y + h/2)
        if not on_grid(landing, tech.grid) or not contains(outline, landing):
            return False
        if layer == 'METAL2' and not contains(rect, landing):
            return False
        for obstruction, design_width in obstacles[layer]:
            if not distance_ok(landing, obstruction, tech.space[layer], tech.wide[layer],
                               width(landing), design_width or width(obstruction)):
                return False
    return True


def check_placements(placements, lef, public_labels, owners, wiring, blocked, outline, tech):
    _, _, origin, size, symmetry, ports, _ = lef
    if placements.keys() != enabled_orientations(symmetry):
        return 'LEF: advertised placement orientation is unverified'
    macro = (0, 0, *size)
    for name, (gds_bounds, lef_bounds, texts, read_ports, landings) in placements.items():
        matrix = ORIENTATIONS[name]
        placed = oriented(matrix, macro)
        offset = lower_left(placed)
        expected = translate(placed, offset)

        def move(rect):
            return translate(oriented(matrix, translate(rect, origin)), offset)

        if gds_bounds != expected or lef_bounds != expected or move(outline) != expected:
            return f'LEF/GDS {name}: placement transform mismatch'
        if any(observed.keys() != ports.keys() for observed in (texts, read_ports, landings)):
            return f'LEF {name}: incomplete orientation port readback'
        for pin, (_, _, entries) in ports.items():
            rects = [move(rect) for _, rect, _ in entries]
            if sorted(rects) != sorted(read_ports[pin]):
                return f'LEF/GDS {name} {pin}: PORT transform mismatch'
            x, y = public_labels[pin][1]
            if texts[pin] != move((x, y, x, y))[:2] or not any(at(rect, texts[pin]) for rect in rects):
                return f'LEF/GDS {name} {pin}: pin text transform mismatch'
            obstacles = defaultdict(list, {layer: [(move(rect), rule) for rect, rule in masks]
                                            for layer, masks in blocked.items() if layer != 'METAL2'})
            own_metal = wiring.metal_parts('METAL2', owners[pin])
            obstacles['METAL2'] = [(move(rect), None) for rect in wiring.foreign_parts('METAL2', owners[pin])]
            obstacles['METAL2'].extend((move(rect), rule) for rect, rule in blocked['METAL2']
                                       if not covered(rect, own_metal))
            if len(landings[pin]) != len(rects) or any(
                    not legal_landing(via, point, rect, expected, obstacles, tech)
                    for rect, (via, point) in zip(rects, landings[pin])):
                return f'LEF {pin}: no legal via/track landing in {name}'
    return None


def check_physical(evidence):
    tech = evidence.tech
    master = evidence.design['name'].upper()
    gds_master, outline, shapes, labels, terminals = evidence.gds
    lef_master, macro_class, origin, size, _, ports, obs = evidence.lef
    if gds_master != master or lef_master != master:
        return 'LEF/GDS: comparator master mismatch'
    if macro_class != 'BLOCK':
        return 'LEF: expected CLASS BLOCK'
    if origin != lower_left(outline) or size != (outline[2] - outline[0], outline[3] - outline[1]):
        return 'LEF/GDS: SIZE or ORIGIN transform mismatch'
    if not on_grid(outline, tech.grid):
        return 'GDS: outline is off the manufacturing grid'
    if any(not contains(outline, rect) or not on_grid(rect, tech.grid) for _, _, rect in shapes):
        return 'GDS: occupied geometry is outside the outline or off grid'
    keep_master, frame, purpose, keepout = evidence.keepout
    if ((keep_master, frame, purpose) != (gds_master, 'GDS_DBU', 'ANALOG')
            or not contains(keepout, outline) or not on_grid(keepout, tech.grid)):
        return 'analog keepout: declaration does not reserve the comparator outline'
    wiring = Wiring(shapes)
    failure = wiring.connect(tech)
    if failure:
        return failure
    public_labels = {name: (layer, point) for name, layer, point in labels if name in PIN_ROLES}
    owners = check_ports(ports, tuple(evidence.design['pins']), public_labels, terminals, wiring, outline, tech)
    if isinstance(owners, str):
        return owners
    public_nets = set(owners.values())
    for name, layer, point in labels:
        if name not in public_labels and public_nets & wiring.point_nets(layer, point):
            return f'GDS {name}: private label shares a public pin conductor'
    blocked = obstructions(obs, ports, wiring.occupied, outline, tech)
    if isinstance(blocked, str):
        return blocked
    return check_placements(evidence.placements, evidence.lef, public_labels, owners, wiring, blocked, outline, tech)


def check_trip(trip):
    roles, samples = trip
    if roles != {pin: spec[2] for pin, spec in PIN_ROLES.items()}:
        return 'trip bench: independent pin-role expectations differ'
    expected = {name.upper(): Fraction(vin) for name, vin in benches.COMPARATOR_INPUTS_V.items()}
    if samples.keys() != expected.keys():
        return 'trip bench: missing or unexpected operating point'
    supply = Fraction(benches.SUPPLY_V)
    rail = supply * Fraction(benches.COMPARATOR_RAIL_FRACTION)
    offset = Fraction(benches.COMPARATOR_OFFSET_LIMIT_V)
    for point, vin in expected.items():
        values = samples[point]
        if values['vin_v'] != vin or values['vdd_v'] != supply or values['vss_v'] != 0:
            return f'trip bench {point}: input or supply stimulus mismatch'
        trip_v = values.get('trip_ramp_v')
        if values['rises'] != 1 or values['falls'] or trip_v is None or not 0 < trip_v < supply:
            return f'trip bench {point}: expected one rising CMP trip'
        if abs(trip_v - vin) > offset:
            return f'trip bench {point}: trip voltage exceeds offset limit'
        if (max(abs(values['low_min_v']), abs(values['low_max_v'])) > rail
                or max(abs(supply - values['high_min_v']), abs(supply - values['high_max_v'])) > rail):
            return f'trip bench {point}: output does not reach both rails'
    return None


def assess(evidence):
    failure = check_physical(evidence)
    if failure:
        return failure
    for label, parsed in (('CDL', evidence.cdl), ('SPICE', evidence.spice)):
        failure = check_netlist(parsed, evidence.design, evidence.devices, label)
        if failure:
            return failure
    master = evidence.design['name'].upper()
    if evidence.lvs != (True, evidence.gds[0], master, tuple(evidence.design['pins'])):
        return 'mixed LVS: comparator match failed'
    failure = check_trip(evidence.trip)
    if failure:
        return failure
    if not evidence.identical:
        return 'rebuild: second build differs byte-for-byte'
    return None


def verify(bundle) -> ComparatorPackageVerdict:
    """Validate every evidence source before assessing any contract finding."""
    try:
        evidence = load_evidence(bundle)
        failure = assess(evidence)
    except InvalidEvidence as error:
        return ComparatorPackageVerdict(2, str(error))
    except Exception:
        # Keep unexpected malformed objects and unavailable project inputs
        # on the evidence side of the public status boundary.
        return ComparatorPackageVerdict(2, 'invalid comparator package evidence')
    if failure:
        return ComparatorPackageVerdict(1, failure)
    return ComparatorPackageVerdict(0, 'comparator package contract passed')
