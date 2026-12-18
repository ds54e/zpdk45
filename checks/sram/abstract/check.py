#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the routed SRAM views and verify external routes in OpenROAD."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import zip_longest
from math import gcd
from pathlib import Path
import re
import shutil
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, main, write_json
from checks.mixed.execution import timed_command
from env.lock import load_lock
from generators.digital.stdcells.junction import decimal
from generators.digital.techlef.generate import generate as technology_lef
from generators.klayout.generate import load_tech
from tools import zpdk45_drc
from generators.klayout.manifest import check_version, executable
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import Inputs
from generators.sram.contract import load_contract, member_names, resolve_member
from generators.sram.lef import _region as layout_region
from generators.sram.lef import extract_wiring, generate, metal_vias, read_layout, rectangle_line
from generators.sram.verilog import write as write_verilog

Bounds = tuple[int, int, int, int]
Rectangles = dict[str, list[Bounds]]
ACCESS_LAYER = 'metal4'
PROBE_LAYER = 'metal3'
WIDE_RAIL_LAYER = 'metal1'
STUB_PITCHES = 2  # Project value: space the fixture terminals from the macro edge.
MARGIN_PITCHES = 8  # Project value: leave room for routing outside the macro.
OPENROAD_TIMEOUT = 60  # Project value: bound startup and routing of the small fixture.
REVIEWED_RAIL_Y = (2520, 2800)
STEPPED_RAIL_ORIGIN = (39200, -780)
STEPPED_RAIL_PIECES = ((0, 0, 1200, 280), (1200, 0, 2400, 320),
                       (2400, 0, 3600, 360), (3600, 140, 4000, 360))
STEPPED_RAIL_BAND = (0, 0, 3600, 280)


def _require(condition, message):
    if not condition:
        raise ValueError(message() if callable(message) else message)


def _refusal(kind, accepted, expected, action, *args, report=str, **kwargs):
    """Return the error that a negative control must raise, after checking its diagnosis."""
    try:
        action(*args, **kwargs)
    except kind as error:
        assert expected(error), report(error)  # Inside the handler: a wrong diagnosis keeps its cause.
        return error
    raise AssertionError(accepted() if callable(accepted) else accepted)


def _port_name(contract, role):
    return next(port['name'] for port in contract.data['ports_in_order'] if port['role'] == role)


def _open_gds(path):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    return layout, layout.top_cell()


@dataclass(frozen=True)
class Pin:
    direction: str
    use: str
    geometry: Rectangles


@dataclass(frozen=True)
class Abstract:
    name: str
    origin: tuple[int, int]
    size: tuple[int, int]
    pins: dict[str, Pin]
    obstructions: Rectangles
    rule_widths: dict[tuple[str, Bounds], int] = field(default_factory=dict)


class _LefReader:
    """Read the rectangular LEF subset emitted for this macro."""

    def __init__(self, text, units):
        self.tokens = deque(token for token in
                            re.findall(r'"[^"\n]*"|#[^\n]*|[^\s;"]+|[;"]', text)
                            if not token.startswith('#'))
        self.units = units

    def peek(self):
        return self.tokens[0] if self.tokens else None

    def take(self):
        _require(self.tokens, 'Unexpected end of LEF')
        return self.tokens.popleft()

    def expect(self, *tokens):
        for expected in tokens:
            actual = self.take()
            _require(actual == expected, lambda: f'LEF: expected {expected!r}, got {actual!r}')

    def after(self, *tokens):
        """Consume the given tokens and return the one that follows them."""
        self.expect(*tokens)
        return self.take()

    def dbu(self):
        token = self.take()
        _require(re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', token),
                 lambda: f'LEF: invalid coordinate {token!r}')
        value = Fraction(token) * self.units
        _require(value.denominator == 1, lambda: f'LEF coordinate {token} is off the database grid')
        return int(value)

    def geometry(self, description, rule_widths=None):
        layers = defaultdict(list)
        while self.peek() == 'LAYER':
            layer = self.after('LAYER')
            width = None
            if rule_widths is not None and self.peek() == 'DESIGNRULEWIDTH':
                self.take()
                width = self.dbu()
                _require(width > 0, lambda: f'LEF {layer}: invalid obstruction rule width')
            self.expect(';')
            _require(self.peek() == 'RECT', lambda: f'LEF {description}: {layer} has no rectangles')
            while self.peek() == 'RECT':
                self.expect('RECT')
                left, bottom, right, top = (self.dbu() for _ in range(4))
                self.expect(';')
                _require(left < right and bottom < top, lambda: f'LEF {description}: empty rectangle on {layer}')
                box = (left, bottom, right, top)
                if width is not None:
                    rule_widths[layer, box] = width
                layers[layer].append(box)
        _require(layers, lambda: f'LEF {description}: missing layer geometry')
        self.expect('END')
        return layers


def read_lef(path, units):
    """Read persisted pins and obstructions without rounding LEF coordinates."""
    reader = _LefReader(Path(path).read_text(), units)
    reader.expect('VERSION', '5.8', ';', 'BUSBITCHARS', '"[]"', ';',
                  'DIVIDERCHAR', '"/"', ';', 'UNITS', 'DATABASE', 'MICRONS',
                  str(units), ';', 'END', 'UNITS', 'MACRO')
    name = reader.take()
    reader.expect('CLASS', 'BLOCK', ';', 'ORIGIN')
    origin = reader.dbu(), reader.dbu()
    reader.expect(';', 'SIZE')
    width = reader.dbu()
    reader.expect('BY')
    height = reader.dbu()
    reader.expect(';')
    _require(reader.peek() != 'SYMMETRY', 'LEF SRAM macro only supports the drawn orientation')
    pins = {}
    while reader.peek() == 'PIN':
        pin = reader.after('PIN')
        _require(pin not in pins, lambda: f'LEF {pin}: duplicate pin')
        direction = reader.after('DIRECTION')
        use = reader.after(';', 'USE')
        reader.expect(';')
        antenna_layers = {}
        while reader.peek() in ('ANTENNAGATEAREA', 'ANTENNADIFFAREA'):
            kind, area = reader.take(), reader.take()
            _require(use == 'SIGNAL' and kind not in antenna_layers
                     and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', area) and Fraction(area) > 0,
                     lambda: f'LEF {pin}: invalid {kind} {area}')
            antenna_layers[kind] = reader.after('LAYER')
            reader.expect(';')
        _require(reader.peek() == 'PORT', lambda: f'LEF {pin}: missing PORT')
        geometry = defaultdict(list)
        while reader.peek() == 'PORT':
            reader.expect('PORT')
            for layer, boxes in reader.geometry(pin).items():
                geometry[layer].extend(boxes)
        _require(set(antenna_layers.values()) <= geometry.keys(),
                 lambda: f'LEF {pin}: antenna layer is missing from PORT')
        pins[pin] = Pin(direction, use, geometry)
        reader.expect('END', pin)
    obstructions, rule_widths = {}, {}
    if reader.peek() == 'OBS':
        reader.expect('OBS')
        obstructions = reader.geometry('OBS', rule_widths)
    reader.expect('END', name, 'END', 'LIBRARY')
    _require(reader.peek() is None, 'Unexpected content after LEF END LIBRARY')
    return Abstract(name, origin, (width, height), pins, obstructions, rule_widths)


def _check_cdl(path, contract):
    definitions, _ = subcircuits(Path(path).read_text())
    master = contract.data['master']
    actual = definitions.get(master.lower())
    _require(actual is not None and actual[0] == master, lambda: f'CDL missing subcircuit {master}')
    for position, (expected, port) in enumerate(zip_longest(contract.terminals, actual[1]), 1):
        _require(port == expected, lambda: f'CDL port order at position {position}: expected {expected}, got {port}')


def _check_verilog(path, contract):
    source = Path(path).read_text()
    header = re.search(r'(?m)^module (\w+)\s*\((.*?)\)\s*;', source, re.S)
    master = contract.data['master']
    _require(not (header is None or header[1] != master), lambda: f'Verilog {path.name}: missing module {master}')
    actual = []
    for port in header[2].split(','):
        decl = re.fullmatch(r'\s*(input|output|inout)(?:\s+reg)?'
                            r'(?:\s+\[(\d+):(\d+)\])?\s+(\w+)\s*', port)
        _require(decl is not None, lambda: f'Verilog {path.name}: invalid port {port.strip()}')
        direction, left, right, name = decl.groups()
        actual.append((name, direction, None if left is None else (int(left), int(right))))
    expected = [(port['name'], port['direction'], port.get('range'))
                for port in contract.data['ports_in_order']]
    for position, (want, found) in enumerate(zip_longest(expected, actual), 1):
        _require(want == found, lambda: f'Verilog {path.name} port {position}: expected {want}, got {found}')


def _within_outline(coords, outline):
    # Check the integer coordinates before converting to KLayout's box type.
    left, bottom, right, top = coords
    return (outline.left <= left < right <= outline.right
            and outline.bottom <= bottom < top <= outline.top)


def _check_pins(abstract, physical, contract):
    import klayout.db as db

    expected = set(contract.terminals)
    missing = expected - abstract.pins.keys()
    extra = abstract.pins.keys() - expected
    if missing or extra:
        raise ValueError(f'LEF pins differ from contract: missing {sorted(missing)}, unexpected {sorted(extra)}')
    uses = {'primary_power': 'POWER', 'primary_ground': 'GROUND'}
    exposed = defaultdict(db.Region)
    for port in contract.data['ports_in_order']:
        for name in contract.port_bits[port['name']]:
            pin = abstract.pins[name]
            direction = port['direction'].upper()
            use = uses.get(port['role'], 'SIGNAL')
            _require(pin.direction == direction, lambda: f'LEF {name}: DIRECTION {pin.direction}, expected {direction}')
            _require(pin.use == use, lambda: f'LEF {name}: USE {pin.use}, expected {use}')
            conductor = physical.conductors[name]
            for layer, boxes in pin.geometry.items():
                _require(layer in conductor, lambda: f'LEF {name}: {layer} is not an access metal')
                for coords in boxes:
                    _require(_within_outline(coords, physical.outline),
                             lambda: f'LEF {name}: rectangle {coords} on {layer} extends outside the outline')
                    box = db.Box(*coords)
                    if not (db.Region(box) - conductor[layer]).is_empty():
                        raise ValueError(f'LEF {name}: rectangle {box} is off its {layer} conductor')
                    exposed[layer].insert(box)
    for layer in sorted(physical.markers.keys() | exposed.keys()):
        drawn = db.Region(list(physical.markers.get(layer, ())))
        _require((drawn ^ exposed[layer]).is_empty(), lambda: f'LEF {layer}: port access differs from GDS pin markers')
    return exposed


def _check_parallel_runs(layer, occupied, exposed, abstract, tiers):
    """Measure inward from each GDS edge and check the persisted LEF rectangles."""
    import klayout.db as db

    min_width = min(width for width, _ in tiers)
    min_run = min(run for _, run in tiers)
    for transform in (db.Trans(), db.Trans.M45):
        obstructions = [(db.Box(*box).transformed(transform), width)
                        for (name, box), width in abstract.rule_widths.items()
                        if name == layer and width > min_width]
        access = exposed.transformed(transform)
        for polygon in occupied.each():
            polygon = polygon.transformed(transform)
            bounds = polygon.bbox()
            if min(bounds.width(), bounds.height()) <= min_width or bounds.width() < min_run:
                continue
            metal = db.Region(polygon)
            levels = sorted({edge.p1.y for edge in polygon.each_edge()})
            for edge in polygon.each_edge():
                if edge.p1.y != edge.p2.y or edge.length() < min_run:
                    continue
                y = edge.p1.y
                left, right = sorted((edge.p1.x, edge.p2.x))
                # KLayout orients hull and hole edges with metal to their right.
                inside = y + (1 if edge.p1.x > edge.p2.x else -1)
                floor, ceiling = sorted((y, inside))
                footprint = db.Region(db.Box(left, floor, right, ceiling))
                available = footprint - access
                matching = [(box, width) for box, width in obstructions
                            if box.bottom <= floor and box.top >= ceiling
                            and box.right > left and box.left < right]
                for limit in levels:
                    if (limit-y)*(inside-y) <= min_width:
                        continue
                    band = db.Box(left, min(y, limit), right, max(y, limit))
                    gaps = [gap.bbox() for gap in (db.Region(band) - metal).each()]
                    spans = available - db.Region([db.Box(gap.left, floor, gap.right, ceiling)
                                                   for gap in gaps])
                    for piece in spans.each():
                        span = piece.bbox()
                        length = span.width()
                        width = min(band.height(), length)
                        if not any(width > w and length >= run for w, run in tiers):
                            continue
                        if not any(rule_width >= width and box.left <= span.left and box.right >= span.right
                                   for box, rule_width in matching):
                            missing = db.Edge(span.left, y, span.right, y).transformed(transform)
                            raise ValueError(f'LEF {layer}: wide parallel run {missing} needs one OBS '
                                             f'rectangle with DESIGNRULEWIDTH >= {width} DBU')


def _check_obstructions(abstract, physical, exposed, inputs):
    import klayout.db as db

    for layer in sorted(physical.occupied.keys() | abstract.obstructions.keys()):
        _require(layer in physical.occupied, lambda: f'LEF {layer}: unknown obstruction layer')
        drawn = physical.occupied[layer] - exposed.get(layer, db.Region())
        boxes = abstract.obstructions.get(layer, ())
        _require(all(_within_outline(coords, physical.outline) for coords in boxes),
                 lambda: f'LEF {layer}: obstruction extends outside the outline')
        _require((drawn ^ _region(boxes)).is_empty(),
                 lambda: f'LEF {layer}: obstruction differs from occupied GDS geometry')
        tiers = [(rule['conditions']['width_gt_nm'] / inputs.dbu_nm,
                  rule['conditions']['length_gt_nm'] / inputs.dbu_nm)
                 for rule in inputs.rules if rule['kind'] == 'wide_space' and layer in rule['layers']]
        if tiers:
            _check_parallel_runs(layer, physical.occupied[layer].merged(),
                                 exposed.get(layer, db.Region()), abstract, tiers)


def check(gds_path, lef_path, cdl_path, *, outline_layer, contract=None, verilog_paths=()):
    """Raise ValueError on a view mismatch. Layout lengths stay in integer DBU."""
    contract = load_contract() if contract is None else contract
    _read_checked_abstract(gds_path, lef_path, cdl_path, outline_layer=outline_layer,
                           contract=contract, inputs=Inputs(), verilog_paths=verilog_paths)


def _read_checked_abstract(gds_path, lef_path, cdl_path, *, outline_layer, contract, inputs, verilog_paths=()):
    physical = read_layout(gds_path, outline_layer=outline_layer, contract=contract, inputs=inputs)
    abstract = read_lef(lef_path, int(1000 / inputs.dbu_nm))
    master = contract.data['master']
    _require(abstract.name == master, lambda: f'LEF master {abstract.name}: expected {master}')
    outline = physical.outline
    _require(abstract.origin == (-outline.left, -outline.bottom), 'LEF origin differs from the GDS outline')
    _require(abstract.size == (outline.width(), outline.height()), 'LEF size differs from the GDS outline')
    _check_cdl(cdl_path, contract)
    for verilog in verilog_paths:
        _check_verilog(verilog, contract)
    exposed = _check_pins(abstract, physical, contract)
    _check_obstructions(abstract, physical, exposed, inputs)
    return abstract, physical


def _replace_rectangle(source, section, layer, old, replacements, units):
    """Replace one persisted rectangle within a named PIN or OBS layer."""
    block = re.escape(f'  {section}\n') + r'(?:^ {4}[^\n]*\n)*?'
    layer_header = rf'^ +LAYER {re.escape(layer)}(?: DESIGNRULEWIDTH [^ ]+)? ;\n(?:^      RECT [^\n]*\n)*?'
    target = re.escape(rectangle_line(old, units) + '\n')
    edit = ''.join(rectangle_line(box, units) + '\n' for box in replacements)
    result, count = re.subn(f'(?m)({block}{layer_header})^{target}',
                            lambda match: match[1] + edit, source)
    _require(count == 1, lambda: f'LEF {section}: expected one target rectangle on {layer}, found {count}')
    return result


def _fracture_rail(source, rail, units):
    # Project fixture length below the metal1 parallel-run threshold.
    length = 1000
    left, bottom, right, top = rail
    pieces = [(x, bottom, min(x + length, right), top) for x in range(left, right, length)]
    return _replace_rectangle(source, 'OBS', WIDE_RAIL_LAYER, rail, pieces, units)


def _faults(gds, lef, cdl, abstract, units, options, obstruction):
    source = lef.read_text()
    contract = options['contract']
    clock = contract.data['sample']['pin']
    access, = abstract.pins[clock].geometry[ACCESS_LAYER]
    displaced, = abstract.pins[_port_name(contract, 'select')].geometry[ACCESS_LAYER]
    cases = (
        ('off-metal', f'PIN {clock}', ACCESS_LAYER, access, [displaced],
         f'LEF {clock}:', f'off its {ACCESS_LAYER} conductor'),
        ('missing-obstruction', 'OBS', PROBE_LAYER, obstruction, [],
         f'LEF {PROBE_LAYER}:', 'obstruction differs'),
    )
    diagnoses = {}
    for name, section, layer, old, new, prefix, cause in cases:
        bad = lef.with_name(f'{name}.lef')
        bad.write_text(_replace_rectangle(source, section, layer, old, new, units))
        diagnoses[name] = str(_refusal(ValueError, lambda: f'{name}: comparison accepted the edited LEF',
                                       lambda error: str(error).startswith(prefix) and cause in str(error),
                                       check, gds, bad, cdl, report=lambda error: f'{name}: {error}', **options))

    high, next_bit, *_ = contract.port_bits[_port_name(contract, 'word_address')]
    master = contract.data['master']
    header = rf'(?im)^\.subckt {re.escape(master)} [^\n]*'

    def swap(match):
        return re.sub(r'\S+', lambda token: {high: next_bit, next_bit: high}.get(token[0], token[0]),
                      match[0])

    source = cdl.read_text()
    swapped, count = re.subn(header, swap, source)
    assert count == 1 and swapped != source, f'{master}: failed to swap {high} and {next_bit}'
    bad = cdl.with_name('swapped-address.cdl')
    bad.write_text(swapped)
    diagnoses['swapped-address'] = str(_refusal(
        ValueError, lambda: f'{master}: comparison accepted the swapped CDL address bits',
        lambda error: str(error).startswith('CDL port order') and f'expected {high}, got {next_bit}' in str(error),
        check, gds, lef, bad, **options))
    return diagnoses


def _shift(box, dx, dy):
    left, bottom, right, top = box
    return left + dx, bottom + dy, right + dx, top + dy


def _square(x, y, half):
    return x - half, y - half, x + half, y + half


def _region(boxes):
    import klayout.db as db

    return db.Region([db.Box(*box) for box in boxes])


@dataclass(frozen=True)
class RoutingFixture:
    units: int
    offset: tuple[int, int]
    origin: tuple[int, int]
    pitch: int
    endpoints: dict[tuple[str, str, str, str], Bounds]
    supplies: tuple[str, ...]
    track: Bounds
    obstruction: Bounds
    wide_rail: Bounds | None = None
    rail_probe_gap: int | None = None


def _probe_obstruction(abstract, inputs, origin, conductors):
    """Find the lowest isolated metal3 blocker connected to a macro terminal."""
    width = int(inputs.value('width', PROBE_LAYER))
    pitch = width + int(inputs.value('space', PROBE_LAYER))
    boxes = abstract.obstructions[PROBE_LAYER]
    outline_left = -abstract.origin[0]
    right = outline_left + abstract.size[0]
    for box in sorted(boxes, key=lambda b: (b[1], b[0], b[2])):
        x1, y1, x2, y2 = box
        if y2 - y1 != width or x2 - x1 <= pitch or (y1 + width//2 + origin[1]) % pitch:
            continue
        track = _region([(outline_left, y1, right, y2)])
        if not (track & _region(other for other in boxes if other != box)).is_empty():
            continue
        blocker = _region([box])
        if any((blocker - layers[PROBE_LAYER]).is_empty() for layers in conductors.values()):
            return box
    raise ValueError(f'LEF {abstract.name}: no isolated {PROBE_LAYER} probe obstruction on a macro terminal')


def _wide_rail_probe(abstract, inputs):
    """Select a bottom rail and a grid-aligned gap between ordinary and wide spacing."""
    layer = WIDE_RAIL_LAYER
    minimum = inputs.value('space', layer)
    tiers = [(rule['conditions']['width_gt_nm'] / inputs.dbu_nm,
              rule['conditions']['length_gt_nm'] / inputs.dbu_nm,
              inputs.rule_dbu(rule))
             for rule in inputs.rules if rule['kind'] == 'wide_space' and layer in rule['layers']]
    for box in sorted(abstract.obstructions[layer], key=lambda b: (b[1], b[0], b[2])):
        left, bottom, right, top = box
        spaces = [space for width, run, space in tiers
                  if top - bottom > width and right - left > run and space > minimum]
        if spaces and abstract.rule_widths.get((layer, box)) == top - bottom:
            gap = ((minimum + min(spaces)) / 2 // inputs.grid) * inputs.grid
            assert minimum <= gap < min(spaces), 'No legal grid gap for the wide metal probe'
            return box, int(gap)
    raise ValueError(f'LEF {abstract.name}: no bottom wide {layer} rail for the spacing probe')


def _route_fixture(path, abstract, inputs, conductors):
    """Place boundary terminals for every macro pin and an independent track probe."""
    units = int(1000 / inputs.dbu_nm)
    accesses = {}
    for name, pin in abstract.pins.items():
        boxes = pin.geometry.get(ACCESS_LAYER, ())
        if set(pin.geometry) != {ACCESS_LAYER} or len(boxes) != 1:
            raise ValueError(f'LEF {name}: expected one {ACCESS_LAYER} boundary access')
        accesses[name] = boxes[0]
    # The GDS landings share a sparse grid. Match its X pitch in the fixture.
    centers = {name: (box[0]+box[2])//2 for name, box in accesses.items()}
    pitch = gcd(*(x + abstract.origin[0] for x in centers.values()))
    pin_width = int(inputs.value('width', ACCESS_LAYER))
    assert pitch >= pin_width + int(inputs.value('space', ACCESS_LAYER)), 'Access grid is too fine'
    margin = MARGIN_PITCHES * pitch
    stub = STUB_PITCHES * pitch
    origin = margin + abstract.origin[0], margin + abstract.origin[1]
    width, height = abstract.size
    pins, signals, rails, supplies = [], [], [], []
    endpoints = {}

    def top_pin(name, net, direction, use, layer, x, y, half):
        special = '' if use == 'SIGNAL' else ' + SPECIAL'
        pins.append(f'- {name} + NET {net}{special} + DIRECTION {direction} + USE {use}'
                    f' + LAYER {layer} ( {-half} {-half} ) ( {half} {half} )'
                    f' + FIXED ( {x} {y} ) N ;')
        endpoints['TOP', net, name, layer] = _square(x, y, half)

    for index, (name, pin) in enumerate(abstract.pins.items()):
        left, bottom, right, top = box = _shift(accesses[name], *origin)
        assert bottom == margin and right-left == top-bottom == pin_width, (
            f'LEF {name}: access must be a minimum-width square at the lower boundary')
        x, y = centers[name] + origin[0], margin - stub
        port = f'term_{index}'
        net = f'n{index}' if pin.use == 'SIGNAL' else name
        endpoints['MACRO', net, name, ACCESS_LAYER] = box
        top_pin(port, net, pin.direction, pin.use, ACCESS_LAYER, x, y, pin_width//2)
        connection = f'- {net} ( PIN {port} ) ( dut {name} ) + USE {pin.use}'
        if pin.use == 'SIGNAL':
            signals.append(connection + ' ;')
        else:
            supplies.append(net)
            rails.append(f'{connection} + ROUTED {ACCESS_LAYER} {pin_width} + SHAPE STRIPE'
                         f' ( {x} {y} ) ( * {bottom + pin_width//2} ) ;')

    barrier = _shift(_probe_obstruction(abstract, inputs, origin, conductors), *origin)
    x1, x2 = margin - 2*stub, margin + width + 2*stub
    # Put both metal3 pin centers on the vertical access grid. An off-grid
    # right pin can make OpenROAD choose a different endpoint inside the pin.
    probe_right_x = (x2 + pitch - 1) // pitch * pitch
    y = (barrier[1] + barrier[3])//2
    half = int(inputs.value('width', PROBE_LAYER))//2
    top_pin('probe_left', 'probe', 'INPUT', 'SIGNAL', PROBE_LAYER, x1, y, half)
    top_pin('probe_right', 'probe', 'OUTPUT', 'SIGNAL', PROBE_LAYER, probe_right_x, y, half)
    track = (x1, y-half, probe_right_x, y+half)
    blocked = _region(_shift(box, *origin) for box in abstract.obstructions.get(PROBE_LAYER, ()))
    if not ((_region([track]) & blocked) ^ _region([barrier])).is_empty():
        raise ValueError(f'LEF {PROBE_LAYER}: probe track does not cross only the designated obstruction')
    signals.append('- probe ( PIN probe_left ) ( PIN probe_right ) + USE SIGNAL ;')

    # Ordinary spacing fits beside the rail, wide-wire spacing does not.
    rail, gap = _wide_rail_probe(abstract, inputs)
    half_m1 = int(inputs.value('width', 'metal1'))//2
    rail_y = origin[1] + rail[1] - gap - half_m1
    top_pin('rail_left', 'rail_probe', 'INPUT', 'SIGNAL', 'metal1', x1, rail_y, half_m1)
    top_pin('rail_right', 'rail_probe', 'OUTPUT', 'SIGNAL', 'metal1', x2, rail_y, half_m1)
    signals.append('- rail_probe ( PIN rail_left ) ( PIN rail_right ) + USE SIGNAL ;')

    lines = ['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN access ;',
             f'UNITS DISTANCE MICRONS {units} ;',
             f'DIEAREA ( 0 0 ) ( {width + 2*margin} {height + 2*margin} ) ;',
             'COMPONENTS 1 ;', f'- dut {abstract.name} + FIXED ( {margin} {margin} ) N ;',
             'END COMPONENTS', f'PINS {len(pins)} ;', *pins, 'END PINS',
             f'SPECIALNETS {len(rails)} ;', *rails, 'END SPECIALNETS',
             f'NETS {len(signals)} ;', *signals, 'END NETS', 'END DESIGN', '']
    path.write_text('\n'.join(lines))
    return RoutingFixture(units, (margin, margin), origin, pitch, endpoints, tuple(supplies),
                          track, barrier, rail, gap)


def _straight_guides(fixture, abstract):
    # One horizontal guide through each probe's two pins. Use the same guides,
    # including the local metal4 stub guides, for both versions of the macro.
    step = 5 * fixture.pitch  # Project value: fixture global-routing cell size.
    die = tuple(size + 2*margin for size, margin in zip(abstract.size, fixture.offset))
    centers = defaultdict(list)
    for (_, net, _, layer), (left, bottom, right, top) in fixture.endpoints.items():
        if net not in fixture.supplies:
            centers[net, layer].append(((left+right)//2, (bottom+top)//2))
    lines = []
    for (net, layer), points in centers.items():
        lower, upper = [], []
        for coords, limit in zip(zip(*points), die):
            lower.append(min(coords)//step * step)
            end = (max(coords)//step + 1) * step
            upper.append(limit if end + step > limit else end)
        lines.extend((net, '(', ' '.join(map(str, [*lower, *upper, layer])), ')'))
    return '\n'.join(lines) + '\n'


ROUTE_SCRIPT = r'''
foreach layer [[[ord::get_db] getTech] getLayers] {
    if {[$layer getType] eq "ROUTING" && [$layer getName] ni {metal1 metal4}} {
        make_tracks [$layer getName]
    }
}
set_routing_layers -signal metal1-metal5 -clock metal1-metal5
global_route
read_guides straight.guide
detailed_route -output_drc route.drc
puts "ROUTE [detailed_route_num_drvs] [design_is_routed -verbose]"
write_def routed.def
write_db routed.odb
'''


READBACK_SCRIPT = r'''
set block [ord::get_db_block]
foreach net $supplies {
    if {[catch {check_power_grid -net $net} message]} {puts "POWER_ERROR $net $message"}
}
# Read integer geometry from OpenDB, including all enclosures on routed vias.
set dut [$block findInst dut]
puts "PLACEMENT [$block getDbUnitsPerMicron] [$dut getLocation] [$dut getOrigin]"
lassign [$dut getOrigin] dx dy
proc emit_box {tag net pin box dx dy} {
    set layer [[$box getTechLayer] getName]
    puts "$tag $net $pin $layer [expr {[$box xMin]+$dx}] [expr {[$box yMin]+$dy}]\
        [expr {[$box xMax]+$dx}] [expr {[$box yMax]+$dy}]"
}
set itr [odb::new_dbWirePathItr]
set path [odb::new_dbWirePath]
set piece [odb::new_dbWirePathShape]
foreach net [$block getNets] {
    set name [$net getName]
    foreach iterm [$net getITerms] {
        if {[$iterm getInst] ne $dut} {error "Unexpected instance on $name"}
        set mterm [$iterm getMTerm]
        foreach pin [$mterm getMPins] {
            foreach box [$pin getGeometry] {emit_box MACRO $name [$mterm getName] $box $dx $dy}
        }
    }
    foreach bterm [$net getBTerms] {
        foreach pin [$bterm getBPins] {
            foreach box [$pin getBoxes] {emit_box TOP $name [$bterm getName] $box 0 0}
        }
    }
    foreach swire [$net getSWires] {
        foreach box [$swire getWires] {emit_box WIRE $name - $box 0 0}
    }
    set wire [$net getWire]
    if {$wire eq "NULL"} {continue}
    $itr begin $wire
    while {[$itr getNextPath $path]} {
        while {[$itr getNextShape $piece]} {
            set shape [odb::dbWirePathShape_shape_get $piece]
            if {[$shape isVia]} {
                lassign [$shape getViaXY] x y
                set via [$shape getTechVia]
                if {$via eq "NULL"} {set via [$shape getVia]}
                foreach box [$via getBoxes] {emit_box WIRE $name - $box $x $y}
            } else {
                emit_box WIRE $name - $shape 0 0
            }
        }
    }
}
'''


def _check_connections(wires, endpoints, units, stack):
    """Each pair of terminals must overlap one extracted wire component."""
    vias = metal_vias(stack)
    terminals = defaultdict(list)
    for (_, net, name, layer), box in endpoints.items():
        terminals[net].append((name, layer, _region([box])))
    for net, ends in terminals.items():
        layers = {layer: _region(boxes) for (owner, layer), boxes in wires.items() if owner == net}
        extractor = extract_wiring(net, 1 / units, layers, vias)
        circuit = extractor.netlist().top_circuit()
        for component in circuit.each_net():
            if all(not (extractor.shapes_of_net(component, layers[layer]) & access).is_empty()
                   for _, layer, access in ends):
                break
        else:
            names = ', '.join(name for name, _, _ in ends)
            raise AssertionError(f'OpenROAD {names}: route {net} endpoints are disconnected')


def _readback_geometry(text, fixture):
    expected = [str(value) for value in (fixture.units, *fixture.offset, *fixture.origin)]
    lines = text.splitlines()
    assert [line.split()[1:] for line in lines if line.startswith('PLACEMENT ')] == [expected], (
        'OpenROAD macro placement, origin or DBU differs')
    endpoints, wires = {}, defaultdict(list)
    for line in lines:
        fields = line.split()
        if fields and fields[0] in ('MACRO', 'TOP', 'WIRE'):
            kind, net, name, layer, *coords = fields
            box = tuple(map(int, coords))
            if kind == 'WIRE':
                wires[net, layer].append(box)
            else:
                key = kind, net, name, layer
                assert key not in endpoints, f'OpenROAD {name}: duplicate {kind} access on {layer}'
                endpoints[key] = box
    for key in fixture.endpoints.keys() | endpoints.keys():
        kind, net, name, layer = key
        assert endpoints.get(key) == fixture.endpoints.get(key), (
            f'OpenROAD {name}: {kind} access or net {net} differs on {layer}')
        assert not (_region(wires[net, layer]) & _region([endpoints[key]])).is_empty(), (
            f'OpenROAD {name}: route {net} misses its {layer} access')
    return endpoints, wires


def _check_route_readback(text, fixture, abstract, *, omitted=False):
    endpoints, wires = _readback_geometry(text, fixture)
    for supply in fixture.supplies:
        assert text.splitlines().count(f'[INFO PSM-0040] All shapes on net {supply} are connected.') == 1, (
            f'OpenROAD {supply}: missing power-grid connectivity result')

    _check_connections(wires, endpoints, fixture.units, Inputs().stack)

    probe = _region(wires['probe', PROBE_LAYER])
    if omitted:
        track = _region([fixture.track])
        assert (track ^ probe).is_empty() and not any(
            net == 'probe' and layer != PROBE_LAYER for net, layer in wires), (
            f'OpenROAD {PROBE_LAYER}: probe did not cross straight through the omitted obstruction')
    else:
        assert (probe & _region([fixture.obstruction])).is_empty(), (
            f'OpenROAD {PROBE_LAYER}: probe used the designated obstructed track')
    blocked = {layer: _region(_shift(box, *fixture.origin) for box in boxes)
               for layer, boxes in abstract.obstructions.items()}
    for (net, layer), boxes in wires.items():
        if layer in blocked:
            assert (_region(boxes) & blocked[layer]).is_empty(), (
                f'OpenROAD {net}: route overlaps a {layer} obstruction')

    return wires


def _check_route_outputs(log, drc, routed_def, fixture, abstract):
    assert re.findall(r'^ROUTE (\d+) (\d+)$', log, re.M) == [('0', '1')], (
        'Incomplete SRAM fixture route or detailed route violations')
    assert not drc.strip(), 'OpenROAD detailed route emitted a DRC report'
    x, y = fixture.offset
    component = f'- dut {abstract.name} + FIXED ( {x} {y} ) N ;'.split()
    placed = [line.split() for line in routed_def.splitlines()
              if line.lstrip().startswith('- dut ')]
    assert placed == [component], 'OpenROAD routed DEF did not preserve the fixed N placement'


class MergedDRCError(AssertionError):
    def __init__(self, violations):
        self.violations = violations
        super().__init__(f'Merged fixture DRC violations: {violations}')


def _merge_route(work, core_gds, fixture, wires, inputs):
    """Place the GDS master at the verified instance origin and add all routing."""
    import klayout.db as db

    layout, macro = _open_gds(core_gds)
    top = layout.create_cell('access')
    top.insert(db.CellInstArray(macro.cell_index(), db.Trans(*fixture.origin)))

    def add(layer, box):
        spec = inputs.layers[layer]
        drawing = layout.layer(spec['gds_layer'], spec['purposes']['drawing'])
        top.shapes(drawing).insert(db.Box(*box))

    for (_, layer), boxes in wires.items():
        for box in boxes:
            add(layer, box)
    for (kind, _, _, layer), box in fixture.endpoints.items():
        if kind == 'TOP':
            add(layer, box)
    merged = work/'merged.gds'
    layout.write(str(merged))
    return merged


def _merged_probe_overlap(path, fixture, inputs):
    """Measure route crossing with actual child metal in the written merged GDS."""
    import klayout.db as db

    layout, top = _open_gds(path)
    inst, = top.each_inst()
    assert inst.trans == db.Trans(*fixture.origin), 'Merged GDS changed the macro placement'
    layer = inputs.layers[PROBE_LAYER]
    index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
    probe = db.Region(top.shapes(index))
    metal = db.Region(inst.cell.begin_shapes_rec(index)).moved(*fixture.origin)
    return (probe & metal & _region([fixture.obstruction])).area()


def _check_merged_connections(path, fixture, inputs):
    """Trace each external pad to its original macro landing in the merged GDS."""
    import klayout.db as db

    layout, top = _open_gds(path)
    vias = metal_vias(inputs.stack)
    names = {row['layer'] for row in inputs.stack if row.get('layer', '').startswith('metal')}
    names.update(cut for _, cut, _ in vias)
    layers = {name: layout_region(layout, top, inputs.layers[name], 'drawing')
              for name in sorted(names)}
    merged = extract_wiring(top.name, layout.dbu, layers, vias)
    components, owners = {}, {}
    for (_, net, pin, layer), (left, bottom, right, upper) in fixture.endpoints.items():
        point = db.Point((left + right)//2, (bottom + upper)//2)
        component = merged.probe_net(layers[layer], point)
        assert component is not None, f'Merged GDS {net}: no conductor at {pin} on {layer}'
        cluster = component.cluster_id
        assert components.setdefault(net, cluster) == cluster, (
            f'Merged GDS {net}: endpoints are disconnected at {pin}')
        owner = owners.setdefault(cluster, net)
        assert owner == net, f'Merged GDS {net}: short to {owner} at {pin}'


def _merged_drc(merged, inputs):
    report = merged.with_suffix('.lyrdb')
    status = zpdk45_drc.run(merged, report, executable('klayout'))
    counts, warnings = zpdk45_drc.report_counts(report, load_tech())
    errors = {rule: n for rule, n in counts.items() if rule not in warnings}
    assert status == int(bool(errors)), f'Merged fixture DRC status {status} disagrees with {errors}'
    if errors:
        raise MergedDRCError(errors)
    return {rule: n for rule, n in counts.items() if rule in warnings}


def _split_clock(routed_def, fixture, clock):
    """Cut the actual straight CLK stub, preserving metal at both endpoints."""
    key, = (key for key in fixture.endpoints if key[0] == 'MACRO' and key[2] == clock)
    _, net, _, layer = key
    pattern = (rf'(- {re.escape(net)} [^;]+?\+ ROUTED {layer} )'
               r'\( (\d+) (\d+) 0 \) \( \* (\d+) 0 \) ;')

    def cut(match):
        x, start, end = map(int, match.groups()[1:])
        width = fixture.endpoints[key][2] - fixture.endpoints[key][0]
        delta = width if end > start else -width
        assert abs(end-start) > 2*width, f'{clock}: no room to cut the routed stub'
        return (f'{match[1]}( {x} {start} 0 ) ( * {start+delta} 0 ) '
                f'NEW {layer} ( {x} {end-delta} 0 ) ( * {end} 0 ) ;')

    split, count = re.subn(pattern, cut, routed_def)
    assert count == 1, f'{clock}: expected one straight routed stub to split'
    return split


def _split_supply(routed_def, fixture, supply):
    """Open just one routed special-net stripe, with metal still at both ends."""
    key, = (key for key in fixture.endpoints if key[0] == 'MACRO' and key[1] == supply)
    layer = key[3]
    pattern = (rf'(- {re.escape(supply)} [^;]+?)(\+ ROUTED {layer} (\d+) \+ SHAPE STRIPE)'
               r' \( (\d+) (\d+) \) \( \4 (\d+) \) ;')

    def cut(match):
        width, x, start, end = map(int, match.groups()[2:])
        direction = 1 if end > start else -1
        assert abs(end-start) > 3*width, f'{supply}: no room to open the routed stripe'
        prefix = match[2].replace('+ ROUTED', 'NEW')
        return (f'{match[1]}{match[2]} ( {x} {start} ) ( {x} {start+direction*width} )\n'
                f'      {prefix} ( {x} {end-direction*width} ) ( {x} {end} ) ;')

    split, count = re.subn(pattern, cut, routed_def)
    assert count == 1, f'{supply}: expected one straight routed supply stripe to split'
    return split


def _coupon_setup(abstract, fixture):
    return (f'set_thread_count 1\nread_lef technology.lef\nread_lef {abstract.name}.lef\n'
            f'set supplies {{{" ".join(fixture.supplies)}}}\n')


def _route_coupon(work, abstract, inputs, app, fixture, *, omitted=False):
    (work/'technology.lef').write_text(technology_lef())
    (work/'straight.guide').write_text(_straight_guides(fixture, abstract))
    pitch = decimal(Fraction(fixture.pitch, fixture.units))
    rail = fixture.endpoints['TOP', 'rail_probe', 'rail_left', 'metal1']
    m1_pitch = int(inputs.value('width', 'metal1') + inputs.value('space', 'metal1'))
    offset = decimal(Fraction(((rail[1]+rail[3])//2) % m1_pitch, fixture.units))
    script = (_coupon_setup(abstract, fixture) + 'read_def access.def\n'
              + f'make_tracks metal1 -y_offset {offset}\n'
              f'make_tracks {ACCESS_LAYER} -x_pitch {pitch} -x_offset {pitch}\n'
              + ROUTE_SCRIPT + READBACK_SCRIPT)
    (work/'route.tcl').write_text(script)
    drc = work/'route.drc'
    drc.unlink(missing_ok=True)
    # OpenROAD probes OpenMP with two threads before routing with the Tcl thread count of one.
    result = timed_command([app, '-exit', 'route.tcl'], work/'openroad.log',
                           case=work.name, mode='abstract-route', cwd=work, timeout=OPENROAD_TIMEOUT,
                           extra_env={'OMP_THREAD_LIMIT': '2'})
    routed_def = (work/'routed.def').read_text()
    _check_route_outputs(result.stdout, drc.read_text(), routed_def, fixture, abstract)
    return routed_def, _check_route_readback(result.stdout, fixture, abstract, omitted=omitted)


def _route(work, abstract, inputs, app, clock, fixture):
    core_gds = work/'core.gds'
    lef_name = f'{abstract.name}.lef'
    setup = _coupon_setup(abstract, fixture)
    routed_def, wires = _route_coupon(work, abstract, inputs, app, fixture)
    merged = _merge_route(work, core_gds, fixture, wires, inputs)
    assert _merged_probe_overlap(merged, fixture, inputs) == 0, (
        f'Intact route crosses drawn {PROBE_LAYER} in merged GDS')
    _check_merged_connections(merged, fixture, inputs)
    warnings = _merged_drc(merged, inputs)

    def copy_fixture(name, lef):
        directory = work/name
        directory.mkdir(exist_ok=True)
        for filename in ('access.def', 'technology.lef', 'straight.guide'):
            shutil.copyfile(work/filename, directory/filename)
        (directory/lef_name).write_text(lef)
        return directory, read_lef(directory/lef_name, fixture.units)

    omitted, view = copy_fixture('omitted', (work/'missing-obstruction.lef').read_text())
    _, omitted_wires = _route_coupon(omitted, view, inputs, app, fixture, omitted=True)
    omitted_gds = _merge_route(omitted, core_gds, fixture, omitted_wires, inputs)
    crossing = _merged_probe_overlap(omitted_gds, fixture, inputs)
    expected_crossing = _region([fixture.obstruction]).area()
    assert crossing == expected_crossing > 0, (
        f'Omitted obstruction: probe crossed {crossing} DBU² of {expected_crossing} drawn {PROBE_LAYER}')
    overlap = str(_refusal(AssertionError, 'Omitted obstruction: merged GDS accepted the crossing',
                           lambda error: 'short to' in str(error) and 'probe' in str(error),
                           _check_merged_connections, omitted_gds, fixture, inputs))

    # Give just the reviewed rail ordinary spacing, preserving its rectangle.
    rail_box = fixture.wide_rail
    assert abstract.rule_widths.get(('metal1', rail_box)) == rail_box[3] - rail_box[1], (
        'LEF metal1: bottom rail is missing its drawn rule width')
    no_width = _replace_rectangle((work/lef_name).read_text(), 'OBS', 'metal1',
                                  rail_box, [], fixture.units)
    end = f'  END\nEND {abstract.name}\n'
    no_width = no_width.replace(end, f'    LAYER metal1 ;\n{rectangle_line(rail_box, fixture.units)}\n{end}')
    narrow, view = copy_fixture('missing-rule-width', no_width)
    _, narrow_wires = _route_coupon(narrow, view, inputs, app, fixture)
    narrow_gds = _merge_route(narrow, core_gds, fixture, narrow_wires, inputs)
    errors = _refusal(MergedDRCError, 'Missing metal1 rule width: merged DRC accepted the route',
                      lambda error: set(error.violations) == {'METAL1.5'}, _merged_drc, narrow_gds, inputs,
                      report=lambda error: f'Missing rail width: expected METAL1.5, got {error.violations}').violations

    (work/'split-clock.def').write_text(_split_clock(routed_def, fixture, clock))
    (work/'split-clock.tcl').write_text(setup + 'read_def split-clock.def\n' + READBACK_SCRIPT)
    split = timed_command([app, '-exit', 'split-clock.tcl'], work/'split-clock.log',
                          mode='abstract-route-control', cwd=work, timeout=OPENROAD_TIMEOUT)
    diagnosis = str(_refusal(AssertionError, lambda: f'{clock}: split routed stub accepted',
                             lambda error: clock in str(error) and 'endpoints are disconnected' in str(error),
                             _check_route_readback, split.stdout, fixture, abstract))

    supply = next(name for name in fixture.supplies if abstract.pins[name].use == 'GROUND')
    opened, _ = copy_fixture('open-supply', (work/lef_name).read_text())
    (opened/'open-supply.def').write_text(_split_supply(routed_def, fixture, supply))
    (opened/'readback.tcl').write_text(setup + 'read_def open-supply.def\n'
                                      'puts "SIGNALS_ROUTED [design_is_routed -verbose]"\n'
                                      + READBACK_SCRIPT)
    broken = timed_command([app, '-exit', 'readback.tcl'], opened/'openroad.log',
                           case=opened.name, mode='abstract-route-control', cwd=opened, timeout=OPENROAD_TIMEOUT)
    assert re.findall(r'^SIGNALS_ROUTED (\d+)$', broken.stdout, re.M) == ['1'], (
        'Open supply control changed signal routing status')
    _, open_wires = _readback_geometry(broken.stdout, fixture)
    assert ({key: boxes for key, boxes in open_wires.items() if key[0] != supply} ==
            {key: boxes for key, boxes in wires.items() if key[0] != supply}), (
        'Open supply control changed other nets')
    open_gds = _merge_route(opened, core_gds, fixture, open_wires, inputs)
    cause = f'Merged GDS {supply}: endpoints are disconnected'
    opened_diagnosis = str(_refusal(AssertionError, lambda: f'{supply}: open supply accepted by merged GDS extraction',
                                    lambda error: str(error).startswith(cause),
                                    _check_merged_connections, open_gds, fixture, inputs))
    power_errors = re.findall(r'^POWER_ERROR (\S+) (.+)$', broken.stdout, re.M)
    assert [net for net, _ in power_errors] == [supply], (
        f'OpenROAD power grid did not diagnose the open {supply} alone')

    return {'orientation': 'N', 'probe_layer': PROBE_LAYER, 'probe_track_dbu': fixture.track,
            'probe_obstruction_gds_dbu': _shift(fixture.obstruction, *(-v for v in fixture.origin)),
            'wide_rail_gds_dbu': rail_box, 'wide_rail_probe_gap_dbu': fixture.rail_probe_gap,
            'supply_nets': fixture.supplies,
            'omitted_probe_straight': True, 'merged_drc_warnings': warnings,
            'controls': {'split-clock': diagnosis, 'missing-rule-width': errors,
                         'obstruction-crossing': dict(layer=PROBE_LAYER, overlap_dbu2=crossing,
                                                      diagnosis=overlap),
                         'open-supply': dict(diagnosis=opened_diagnosis,
                                             openroad_error=power_errors[0][1], signals_routed=True)}}


def _check_fractured_rail(directory, gds, cdl, lef, abstract, fixture, options):
    import klayout.db as db

    # Locate the reviewed rail by its vertical band and measure its current length.
    rail, = (box for box in abstract.obstructions[WIDE_RAIL_LAYER]
             if box[0] == -abstract.origin[0] and (box[1], box[3]) == REVIEWED_RAIL_Y)
    bad = directory/'fractured-rail.lef'
    bad.write_text(_fracture_rail(lef.read_text(), rail, fixture.units))
    mutated = read_lef(bad, fixture.units)
    assert (_region(mutated.obstructions[WIDE_RAIL_LAYER])
            ^ _region(abstract.obstructions[WIDE_RAIL_LAYER])).is_empty(), (
        'Fractured rail control changed the obstruction union')
    left, bottom, right, top = rail
    wanted = tuple(f'LEF {WIDE_RAIL_LAYER}: wide parallel run {db.Edge(left, y, right, y)} needs one OBS'
                   for y in (bottom, top))
    return str(_refusal(ValueError, 'Fractured rail: comparison accepted sub-threshold rectangles',
                        lambda error: str(error).startswith(wanted), check, gds, bad, cdl, **options))


def _stepped_rail_coupon(work, base, inputs, app, options):
    import klayout.db as db

    work.mkdir(exist_ok=True)
    layout, top = _open_gds(base/'core.gds')
    spec = inputs.layers[WIDE_RAIL_LAYER]
    metal = top.shapes(layout.layer(spec['gds_layer'], spec['purposes']['drawing']))
    for coords in STEPPED_RAIL_PIECES:
        metal.insert(db.Box(*_shift(coords, *STEPPED_RAIL_ORIGIN)))
    gds = work/'core.gds'
    layout.write(str(gds))
    lef = work/f'{options["contract"].data["master"]}.lef'
    source = generate(gds, outline_layer=options['outline_layer'], contract=options['contract'])
    lef.write_text(source)
    abstract, physical = _read_checked_abstract(gds, lef, base/'core.cdl', inputs=inputs, **options)
    fixture = _route_fixture(work/'access.def', abstract, inputs, physical.conductors)
    band = _shift(STEPPED_RAIL_BAND, *STEPPED_RAIL_ORIGIN)
    assert fixture.wide_rail == band, 'Stepped rail: expected one OBS over the full lower band'
    _, wires = _route_coupon(work, abstract, inputs, app, fixture)
    merged = _merge_route(work, gds, fixture, wires, inputs)
    _check_merged_connections(merged, fixture, inputs)
    warnings = _merged_drc(merged, inputs)
    left, _, right, _ = _shift(band, *fixture.origin)
    _, bottom, _, top = fixture.endpoints['TOP', 'rail_probe', 'rail_left', WIDE_RAIL_LAYER]
    track = _region([(left, bottom, right, top)])
    straight = _region(wires['rail_probe', WIDE_RAIL_LAYER])
    assert (track & straight).is_empty(), 'Stepped rail: probe used the wide-spacing keepout track'
    return dict(band_gds_dbu=band, rule_width_dbu=band[3]-band[1],
                probe_gap_dbu=fixture.rail_probe_gap, detoured=True,
                detailed_route_violations=0, merged_drc_violations=0, merged_drc_warnings=warnings)


def run_synthetic(work):
    import unittest

    import klayout.db as db

    from tests.test_sram_abstract import SramAbstract, SramRouteReadback

    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case)
                               for case in (SramAbstract, SramRouteReadback))
    with (work/'synthetic.log').open('w') as log:
        result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
    counts = {'tests': result.testsRun}
    versions = {'klayout': db.__version__}
    if not result.wasSuccessful():
        raise CheckFailure(['SRAM abstract fixture tests failed; see synthetic.log'], counts, versions)
    return dict(counts=counts, tool_versions=versions)


def _handoff(abstract, fixture, inputs):
    """Write all coordinates in the GDS frame, with lower-left-relative access."""
    def um(coordinates):
        return [float(Fraction(value, fixture.units)) for value in coordinates]

    outline = _shift((0, 0, *abstract.size), *(-v for v in abstract.origin))
    pins = {}
    local = []
    for name, pin in abstract.pins.items():
        access, = pin.geometry[ACCESS_LAYER]
        box = _shift(access, *abstract.origin)
        local.append(box)
        pins[name] = dict(direction=pin.direction, use=pin.use, layer=ACCESS_LAYER,
                          gds_dbu=access, gds_um=um(access),
                          lower_left_dbu=box, lower_left_um=um(box))
    local.sort()
    separation = min(right[0] - left[2] for left, right in zip(local, local[1:]))
    stub = STUB_PITCHES * fixture.pitch
    min_width = int(inputs.value('width', ACCESS_LAYER))
    min_space = int(inputs.value('space', ACCESS_LAYER))
    return dict(outline_dbu=outline, outline_um=um(outline),
                origin_dbu=abstract.origin, origin_um=um(abstract.origin),
                size_dbu=abstract.size, size_um=um(abstract.size), dbu_um=1 / fixture.units,
                orientation='as drawn', def_orientation='N', pins=pins,
                supply_attachment={name: pins[name] for name in fixture.supplies},
                lower_edge_access=dict(track_pitch_dbu=fixture.pitch,
                                       track_pitch_um=um([fixture.pitch])[0],
                                       min_access_width_dbu=min_width,
                                       min_access_width_um=um([min_width])[0],
                                       min_access_edge_gap_dbu=separation,
                                       min_access_edge_gap_um=um([separation])[0],
                                       layer_min_space_dbu=min_space,
                                       layer_min_space_um=um([min_space])[0],
                                       tested_external_center_offset_dbu=stub,
                                       tested_external_center_offset_um=um([stub])[0]))


def _check_combined_database(work, app, views):
    units = views[0][2].units
    lines, expected = [], []
    x = 0
    for index, (_, abstract, fixture) in enumerate(views):
        assert fixture.units == units, 'Family abstract DBU differs'
        margin = fixture.offset[0]
        x += margin
        name = f'dut_{index}'
        lines.append(f'- {name} {abstract.name} + FIXED ( {x} {margin} ) N ;')
        pins = sorted(abstract.pins)
        expected.append(f'INSTANCE {name} {abstract.name} {x} {margin} '
                        + ' '.join(map(str, (*abstract.size, *pins))))
        x += abstract.size[0] + margin
    height = max(abstract.size[1] + 2*fixture.offset[1] for _, abstract, fixture in views)
    (work/'family.def').write_text('\n'.join([
        'VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN family ;',
        f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {x} {height} ) ;',
        f'COMPONENTS {len(lines)} ;', *lines, 'END COMPONENTS', 'END DESIGN', '',
    ]))
    # OpenDB uses the file stem as the library name.
    script = ['read_lef technology.lef', *(f'read_lef {directory.name}/{abstract.name}.lef'
                                          for directory, abstract, _ in views)]
    script.append(r'''
read_def family.def
write_db family.odb
write_def family-readback.def
foreach lib [[ord::get_db] getLibs] {
    foreach master [$lib getMasters] {puts "MASTER [$master getName]"}
}
foreach inst [[ord::get_db_block] getInsts] {
    set master [$inst getMaster]
    set pins {}
    foreach pin [$master getMTerms] {lappend pins [$pin getName]}
    puts "INSTANCE [$inst getName] [$master getName] [$inst getLocation]\
        [$master getWidth] [$master getHeight] [join [lsort -ascii $pins] { }]"
}
''')
    (work/'family.tcl').write_text('\n'.join(script))
    result = timed_command([app, '-exit', 'family.tcl'], work/'family.log',
                           mode='abstract-family', cwd=work, timeout=OPENROAD_TIMEOUT)
    names = sorted(abstract.name for _, abstract, _ in views)
    assert sorted(re.findall(r'^MASTER (\S+)$', result.stdout, re.M)) == names, (
        'OpenROAD combined database does not contain each master exactly once')
    assert sorted(re.findall(r'^INSTANCE .+$', result.stdout, re.M)) == sorted(expected), (
        'OpenROAD combined database has a wrong macro, placement, size or terminal inventory')
    placed = re.findall(r'^\s*(- dut_.*);$', (work/'family-readback.def').read_text(), re.M)
    assert sorted(row.split() for row in placed) == sorted(row[:-1].split() for row in lines), (
        'OpenROAD combined database did not preserve the fixed N placements')
    return names


def run(work):
    from generators.sram.core.layout import Core, OUTLINE_LAYER
    from generators.sram.core.schematic import write_cdl

    result = run_synthetic(work)
    counts, versions = result['counts'], result['tool_versions']
    app = executable('openroad')
    version = timed_command([app, '-version'], work/'openroad-version.log',
                            mode='version', timeout=OPENROAD_TIMEOUT).stdout.strip()
    pin = next(item for item in load_lock() if item['name'] == 'openroad')
    check_version(version, pin['components']['openroad']['version'])
    versions['openroad'] = version

    members, views, view_options = {}, [], {}
    result['measurements'] = dict(members=members)
    (work/'technology.lef').write_text(technology_lef())
    try:
        for master in member_names():
            directory = work/master.removeprefix('ZPDK45_SRAM_').lower()
            directory.mkdir(exist_ok=True)
            contract = resolve_member(master)
            core = Core(contract)
            gds, cdl = (directory/f'core.{suffix}' for suffix in ('gds', 'cdl'))
            lef = directory/f'{master}.lef'
            core.write_gds(gds)
            write_cdl(cdl, contract)
            options = dict(outline_layer=OUTLINE_LAYER, contract=contract)
            lef.write_text(generate(gds, **options))
            options['verilog_paths'] = write_verilog(directory, contract)
            abstract, physical = _read_checked_abstract(gds, lef, cdl, inputs=core.tech, **options)
            view_options[master] = options
            fixture = _route_fixture(directory/'access.def', abstract, core.tech, physical.conductors)
            handoff = _handoff(abstract, fixture, core.tech)
            members[master] = dict(floorplan=handoff)
            views.append((directory, abstract, fixture))
        write_json(work/'floorplan.json', {name: data['floorplan'] for name, data in members.items()})
        master = 'Combined OpenROAD database'
        result['measurements']['combined_database'] = _check_combined_database(work, app, views)
        counts['masters'] = len(views)
        for directory, abstract, fixture in views:
            master = abstract.name
            options = view_options[master]
            clock = options['contract'].data['sample']['pin']
            obstruction = _shift(fixture.obstruction, *(-v for v in fixture.origin))
            faults = _faults(directory/'core.gds', directory/f'{master}.lef', directory/'core.cdl',
                             abstract, fixture.units, options, obstruction)
            route = _route(directory, abstract, core.tech, app, clock, fixture)
            checks = route.pop('controls')
            faults['missing-obstruction'] = dict(cross_view=faults['missing-obstruction'],
                                                 merged=checks.pop('obstruction-crossing'))
            faults.update(checks)
            if master == 'ZPDK45_SRAM_8X2':
                faults['fractured-rail'] = _check_fractured_rail(
                    directory, directory/'core.gds', directory/'core.cdl', directory/f'{master}.lef',
                    abstract, fixture, options)
            member_counts = dict(pins=len(abstract.pins), obstruction_layers=len(abstract.obstructions),
                                 routed_signals=sum(pin.use == 'SIGNAL' for pin in abstract.pins.values()),
                                 connected_supplies=len(route['supply_nets']), detailed_route_violations=0,
                                 merged_drc_violations=0, avoided_tracks=1, controls=len(faults))
            members[master].update(counts=member_counts, controls=faults, **route)
            for key, value in member_counts.items():
                counts[key] = counts.get(key, 0) + value
        master = 'Stepped metal1 rail'
        result['measurements']['stepped_rail'] = _stepped_rail_coupon(
            work/'stepped-rail', work/'8x2', core.tech, app, view_options['ZPDK45_SRAM_8X2'])
    except (ValueError, AssertionError, RuntimeError) as error:
        raise CheckFailure([f'{master}: {error}'], counts, versions,
                           measurements=result['measurements']) from error
    return result


if __name__ == '__main__':
    raise SystemExit(main('sram/abstract', run))
