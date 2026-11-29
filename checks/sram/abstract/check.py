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

from checks.common import CheckFailure, main
from checks.mixed.execution import timed_command
from env.lock import load_lock
from generators.digital.stdcells.junction import decimal
from generators.digital.techlef.generate import generate as technology_lef
from generators.klayout.generate import load_tech
from tools import zpdk45_drc
from generators.klayout.manifest import check_version, executable
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import Inputs
from generators.sram.contract import load_contract
from generators.sram.lef import extract_wiring, generate, metal_vias, read_layout, rectangle_line

Bounds = tuple[int, int, int, int]
Rectangles = dict[str, list[Bounds]]
ACCESS_LAYER = 'metal4'
PROBE_LAYER = 'metal3'
WIDE_RAIL = (0, 0, 59660, 280)  # Bottom metal1 rail in the fixed core, in GDS DBU.
PROBE_OBSTRUCTION = (39340, 350, 59380, 490)  # Drawn channel in the fixed core, in GDS DBU.
STUB_PITCHES = 2  # Project value: space the fixture terminals from the macro edge.
MARGIN_PITCHES = 8  # Project value: leave room for routing outside the macro.
OPENROAD_TIMEOUT = 60  # Project value: bound startup and routing of the small fixture.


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
        if not self.tokens:
            raise ValueError('Unexpected end of LEF')
        return self.tokens.popleft()

    def expect(self, *tokens):
        for expected in tokens:
            actual = self.take()
            if actual != expected:
                raise ValueError(f'LEF: expected {expected!r}, got {actual!r}')

    def dbu(self):
        token = self.take()
        if not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', token):
            raise ValueError(f'LEF: invalid coordinate {token!r}')
        value = Fraction(token) * self.units
        if value.denominator != 1:
            raise ValueError(f'LEF coordinate {token} is off the database grid')
        return int(value)

    def geometry(self, description, rule_widths=None):
        layers = defaultdict(list)
        while self.peek() == 'LAYER':
            self.expect('LAYER')
            layer = self.take()
            width = None
            if rule_widths is not None and self.peek() == 'DESIGNRULEWIDTH':
                self.take()
                width = self.dbu()
                if width <= 0:
                    raise ValueError(f'LEF {layer}: invalid obstruction rule width')
            self.expect(';')
            if self.peek() != 'RECT':
                raise ValueError(f'LEF {description}: {layer} has no rectangles')
            while self.peek() == 'RECT':
                self.expect('RECT')
                left, bottom, right, top = (self.dbu() for _ in range(4))
                self.expect(';')
                if left >= right or bottom >= top:
                    raise ValueError(f'LEF {description}: empty rectangle on {layer}')
                box = (left, bottom, right, top)
                if width is not None:
                    rule_widths[layer, box] = width
                layers[layer].append(box)
        if not layers:
            raise ValueError(f'LEF {description}: missing layer geometry')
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
    if reader.peek() == 'SYMMETRY':
        raise ValueError('LEF SRAM macro only supports the drawn orientation')
    pins = {}
    while reader.peek() == 'PIN':
        reader.expect('PIN')
        pin = reader.take()
        if pin in pins:
            raise ValueError(f'LEF {pin}: duplicate pin')
        reader.expect('DIRECTION')
        direction = reader.take()
        reader.expect(';', 'USE')
        use = reader.take()
        reader.expect(';')
        if reader.peek() != 'PORT':
            raise ValueError(f'LEF {pin}: missing PORT')
        geometry = defaultdict(list)
        while reader.peek() == 'PORT':
            reader.expect('PORT')
            for layer, boxes in reader.geometry(pin).items():
                geometry[layer].extend(boxes)
        pins[pin] = Pin(direction, use, geometry)
        reader.expect('END', pin)
    obstructions, rule_widths = {}, {}
    if reader.peek() == 'OBS':
        reader.expect('OBS')
        obstructions = reader.geometry('OBS', rule_widths)
    reader.expect('END', name, 'END', 'LIBRARY')
    if reader.peek() is not None:
        raise ValueError('Unexpected content after LEF END LIBRARY')
    return Abstract(name, origin, (width, height), pins, obstructions, rule_widths)


def _check_cdl(path, contract):
    definitions, _ = subcircuits(Path(path).read_text())
    master = contract.data['master']
    actual = definitions.get(master.lower())
    if actual is None or actual[0] != master:
        raise ValueError(f'CDL missing subcircuit {master}')
    for position, (expected, port) in enumerate(zip_longest(contract.terminals, actual[1]), 1):
        if port != expected:
            raise ValueError(f'CDL port order at position {position}: expected {expected}, got {port}')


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
        raise ValueError(f'LEF pins differ from contract: missing {sorted(missing)}, '
                         f'unexpected {sorted(extra)}')
    uses = {'primary_power': 'POWER', 'primary_ground': 'GROUND'}
    exposed = defaultdict(db.Region)
    for port in contract.data['ports_in_order']:
        for name in contract.port_bits[port['name']]:
            pin = abstract.pins[name]
            direction = port['direction'].upper()
            use = uses.get(port['role'], 'SIGNAL')
            if pin.direction != direction:
                raise ValueError(f'LEF {name}: DIRECTION {pin.direction}, expected {direction}')
            if pin.use != use:
                raise ValueError(f'LEF {name}: USE {pin.use}, expected {use}')
            conductor = physical.conductors[name]
            for layer, boxes in pin.geometry.items():
                if layer not in conductor:
                    raise ValueError(f'LEF {name}: {layer} is not an access metal')
                for coords in boxes:
                    if not _within_outline(coords, physical.outline):
                        raise ValueError(f'LEF {name}: rectangle {coords} on {layer} extends outside the outline')
                    box = db.Box(*coords)
                    if not (db.Region(box) - conductor[layer]).is_empty():
                        raise ValueError(f'LEF {name}: rectangle {box} is off its {layer} conductor')
                    exposed[layer].insert(box)
    for layer in sorted(physical.markers.keys() | exposed.keys()):
        drawn = db.Region(list(physical.markers.get(layer, ())))
        if not (drawn ^ exposed[layer]).is_empty():
            raise ValueError(f'LEF {layer}: port access differs from GDS pin markers')
    return exposed


def _check_obstructions(abstract, physical, exposed):
    import klayout.db as db

    for layer in sorted(physical.occupied.keys() | abstract.obstructions.keys()):
        if layer not in physical.occupied:
            raise ValueError(f'LEF {layer}: unknown obstruction layer')
        drawn = physical.occupied[layer] - exposed.get(layer, db.Region())
        boxes = abstract.obstructions.get(layer, ())
        if any(not _within_outline(coords, physical.outline) for coords in boxes):
            raise ValueError(f'LEF {layer}: obstruction extends outside the outline')
        blocked = db.Region([db.Box(*coords) for coords in boxes])
        if not (drawn ^ blocked).is_empty():
            raise ValueError(f'LEF {layer}: obstruction differs from occupied GDS geometry')


def check(gds_path, lef_path, cdl_path, *, outline_layer, contract=None):
    """Raise ValueError on a view mismatch. Layout lengths stay in integer DBU."""
    contract = load_contract() if contract is None else contract
    inputs = Inputs()
    physical = read_layout(gds_path, outline_layer=outline_layer, contract=contract, inputs=inputs)
    abstract = read_lef(lef_path, int(1000 / inputs.dbu_nm))
    if abstract.name != contract.data['master']:
        raise ValueError(f'LEF master {abstract.name}: expected {contract.data["master"]}')
    outline = physical.outline
    if abstract.origin != (-outline.left, -outline.bottom):
        raise ValueError('LEF origin differs from the GDS outline')
    if abstract.size != (outline.width(), outline.height()):
        raise ValueError('LEF size differs from the GDS outline')
    _check_cdl(cdl_path, contract)
    exposed = _check_pins(abstract, physical, contract)
    _check_obstructions(abstract, physical, exposed)


def _replace_rectangle(source, section, layer, old, new, units):
    """Edit one persisted rectangle within a named PIN or OBS layer."""
    block = re.escape(f'  {section}\n') + r'(?:^ {4,}[^\n]*\n)*?'
    layer_header = rf'^ +LAYER {re.escape(layer)}(?: DESIGNRULEWIDTH [^ ]+)? ;\n(?:^      RECT [^\n]*\n)*?'
    target = re.escape(rectangle_line(old, units) + '\n')
    edit = '' if new is None else rectangle_line(new, units) + '\n'
    result, count = re.subn(f'(?m)({block}{layer_header})^{target}',
                            lambda match: match[1] + edit, source)
    if count != 1:
        raise ValueError(f'LEF {section}: expected one target rectangle on {layer}, found {count}')
    return result


def _faults(gds, lef, cdl, abstract, units, options):
    source = lef.read_text()
    clock = options['contract'].data['sample']['pin']
    access, = abstract.pins[clock].geometry[ACCESS_LAYER]
    displaced = _shift(access, 2 * (access[2] - access[0]), 0)
    cases = (
        ('off-metal', f'PIN {clock}', ACCESS_LAYER, access, displaced,
         f'LEF {clock}:', f'off its {ACCESS_LAYER} conductor'),
        ('missing-obstruction', 'OBS', PROBE_LAYER, PROBE_OBSTRUCTION, None,
         f'LEF {PROBE_LAYER}:', 'obstruction differs'),
    )
    diagnoses = {}
    for name, section, layer, old, new, prefix, cause in cases:
        bad = lef.with_name(f'{name}.lef')
        bad.write_text(_replace_rectangle(source, section, layer, old, new, units))
        try:
            check(gds, bad, cdl, **options)
        except ValueError as error:
            message = str(error)
            assert message.startswith(prefix) and cause in message, f'{name}: {message}'
            diagnoses[name] = message
        else:
            raise AssertionError(f'{name}: comparison accepted the edited LEF')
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


def _route_fixture(path, abstract, inputs):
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

    barrier = _shift(PROBE_OBSTRUCTION, *origin)
    x1, x2 = margin - 2*stub, margin + width + 2*stub
    y = (barrier[1] + barrier[3])//2
    half = int(inputs.value('width', PROBE_LAYER))//2
    top_pin('probe_left', 'probe', 'INPUT', 'SIGNAL', PROBE_LAYER, x1, y, half)
    top_pin('probe_right', 'probe', 'OUTPUT', 'SIGNAL', PROBE_LAYER, x2, y, half)
    track = (x1, y-half, x2, y+half)
    blocked = _region(_shift(box, *origin) for box in abstract.obstructions.get(PROBE_LAYER, ()))
    if not ((_region([track]) & blocked) ^ _region([barrier])).is_empty():
        raise ValueError(f'LEF {PROBE_LAYER}: probe track does not cross only the designated obstruction')
    signals.append('- probe ( PIN probe_left ) ( PIN probe_right ) + USE SIGNAL ;')

    # The second track reproduces the reviewed 75 nm gap alongside the
    # bottom metal1 rail. Ordinary spacing fits, wide-wire spacing does not.
    half_m1 = int(inputs.value('width', 'metal1'))//2
    rail_y = origin[1] + WIDE_RAIL[1] - int(75 / inputs.dbu_nm) - half_m1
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
    return RoutingFixture(units, (margin, margin), origin, pitch, endpoints, tuple(supplies), track, barrier)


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
foreach net $supplies {check_power_grid -net $net}
# Read integer geometry from OpenDB, including all enclosures on routed vias.
set dut [$block findInst dut]
puts "PLACEMENT [$block getDbUnitsPerMicron] [$dut getLocation] [$dut getOrigin]"
lassign [$dut getOrigin] dx dy
proc emit_box {tag net pin box dx dy} {
    set layer [[$box getTechLayer] getName]
    puts "$tag $net $pin $layer [expr {[$box xMin]+$dx}] [expr {[$box yMin]+$dy}] [expr {[$box xMax]+$dx}] [expr {[$box yMax]+$dy}]"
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


def _check_route_readback(text, fixture, abstract, *, omitted=False):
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
    for supply in fixture.supplies:
        assert lines.count(f'[INFO PSM-0040] All shapes on net {supply} are connected.') == 1, (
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


def _merged_drc(work, core_gds, fixture, wires, inputs):
    """Place the GDS master at the verified instance origin and add all routing."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(core_gds))
    macro = layout.top_cell()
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
    merged, report = work/'merged.gds', work/'merged.lyrdb'
    layout.write(str(merged))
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


def _route(work, abstract, inputs, app, clock):
    fixture = _route_fixture(work/'access.def', abstract, inputs)
    (work/'technology.lef').write_text(technology_lef())
    (work/'straight.guide').write_text(_straight_guides(fixture, abstract))
    pitch = decimal(Fraction(fixture.pitch, fixture.units))
    rail = fixture.endpoints['TOP', 'rail_probe', 'rail_left', 'metal1']
    m1_pitch = int(inputs.value('width', 'metal1') + inputs.value('space', 'metal1'))
    offset = decimal(Fraction(((rail[1]+rail[3])//2) % m1_pitch, fixture.units))
    setup = ('set_thread_count 1\nread_lef technology.lef\nread_lef core.lef\n'
             f'set supplies {{{" ".join(fixture.supplies)}}}\n')
    script = (setup + 'read_def access.def\n' + f'make_tracks metal1 -y_offset {offset}\n'
              f'make_tracks {ACCESS_LAYER} -x_pitch {pitch} -x_offset {pitch}\n'
              + ROUTE_SCRIPT + READBACK_SCRIPT)

    def route_copy(directory, view, omitted=False):
        (directory/'route.tcl').write_text(script)
        drc = directory/'route.drc'
        drc.unlink(missing_ok=True)
        result = timed_command([app, '-exit', 'route.tcl'], directory/'openroad.log',
                               case=directory.name, mode='abstract-route', cwd=directory, timeout=OPENROAD_TIMEOUT)
        routed_def = (directory/'routed.def').read_text()
        _check_route_outputs(result.stdout, drc.read_text(), routed_def, fixture, view)
        return routed_def, _check_route_readback(result.stdout, fixture, view, omitted=omitted)

    routed_def, wires = route_copy(work, abstract)
    warnings = _merged_drc(work, work/'core.gds', fixture, wires, inputs)

    def copy_fixture(name, lef):
        directory = work/name
        directory.mkdir(exist_ok=True)
        for filename in ('access.def', 'technology.lef', 'straight.guide'):
            shutil.copyfile(work/filename, directory/filename)
        (directory/'core.lef').write_text(lef)
        return directory, read_lef(directory/'core.lef', fixture.units)

    omitted, view = copy_fixture('omitted', (work/'missing-obstruction.lef').read_text())
    route_copy(omitted, view, omitted=True)

    # Give just the reviewed rail ordinary spacing, preserving its rectangle.
    assert abstract.rule_widths.get(('metal1', WIDE_RAIL)) == WIDE_RAIL[3] - WIDE_RAIL[1], (
        'LEF metal1: bottom rail is missing its drawn rule width')
    no_width = _replace_rectangle((work/'core.lef').read_text(), 'OBS', 'metal1',
                                  WIDE_RAIL, None, fixture.units)
    end = f'  END\nEND {abstract.name}\n'
    no_width = no_width.replace(end, f'    LAYER metal1 ;\n{rectangle_line(WIDE_RAIL, fixture.units)}\n{end}')
    narrow, view = copy_fixture('missing-rule-width', no_width)
    _, wires = route_copy(narrow, view)
    try:
        _merged_drc(narrow, work/'core.gds', fixture, wires, inputs)
    except MergedDRCError as error:
        errors = error.violations
        assert set(errors) == {'METAL1.5'}, f'Missing rail width: expected METAL1.5, got {errors}'
    else:
        raise AssertionError('Missing metal1 rule width: merged DRC accepted the route')

    (work/'split-clock.def').write_text(_split_clock(routed_def, fixture, clock))
    (work/'split-clock.tcl').write_text(setup + 'read_def split-clock.def\n' + READBACK_SCRIPT)
    split = timed_command([app, '-exit', 'split-clock.tcl'], work/'split-clock.log',
                          mode='abstract-route-control', cwd=work, timeout=OPENROAD_TIMEOUT)
    try:
        _check_route_readback(split.stdout, fixture, abstract)
    except AssertionError as error:
        assert clock in str(error) and 'endpoints are disconnected' in str(error), str(error)
        diagnosis = str(error)
    else:
        raise AssertionError(f'{clock}: split routed stub accepted')
    return {'orientation': 'N', 'probe_layer': PROBE_LAYER, 'probe_track_dbu': fixture.track,
            'probe_obstruction_gds_dbu': PROBE_OBSTRUCTION, 'supply_nets': fixture.supplies,
            'omitted_probe_straight': True, 'merged_drc_warnings': warnings,
            'controls': {'split-clock': diagnosis, 'missing-rule-width': errors}}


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

    core = Core()
    options = dict(outline_layer=OUTLINE_LAYER, contract=core.contract)
    gds, lef, cdl = (work/f'core.{suffix}' for suffix in ('gds', 'lef', 'cdl'))
    core.write_gds(gds)
    write_cdl(cdl)
    units = int(1000 / core.tech.dbu_nm)
    try:
        lef.write_text(generate(gds, **options))
        check(gds, lef, cdl, **options)
        abstract = read_lef(lef, units)
        counts.update(pins=len(abstract.pins), obstruction_layers=len(abstract.obstructions))
        faults = _faults(gds, lef, cdl, abstract, units, options)
        route = _route(work, abstract, core.tech, app, core.contract.data['sample']['pin'])
    except ValueError as error:
        raise CheckFailure([str(error)], counts, versions) from error
    faults.update(route.pop('controls'))
    signals = sum(pin.use == 'SIGNAL' for pin in abstract.pins.values())
    counts.update(routed_signals=signals, connected_supplies=len(route['supply_nets']),
                  detailed_route_violations=0, merged_drc_violations=0, avoided_tracks=1, controls=len(faults))
    result['measurements'] = dict(origin_dbu=abstract.origin, size_dbu=abstract.size,
                                  controls=faults, **route)
    return result


if __name__ == '__main__':
    raise SystemExit(main('sram/abstract', run))
