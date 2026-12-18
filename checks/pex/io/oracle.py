# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the emitted IO deck and measure its wire branches."""
from dataclasses import dataclass
import json
import math
import re

from checks.guide.pages import NUMBER
from checks.pex import netlist_oracle
from checks.pex.io.fixtures import DRAIN, MEASURED, REFERENCE, LENGTHS
from checks.pex.layout_rc.check import compare_ratio, expected_header, verify_report
from generators.klayout.netlist_ref import IDENT
from generators.pex import corners, thkox

# Approved project bands for the 20W/70W coupons.
RESISTANCE_BAND = 0.01
CAPACITANCE_BAND = 0.05
CAP_PAIR = tuple(sorted((DRAIN, REFERENCE)))


@dataclass(frozen=True)
class Deck:
    text: str
    terminals: dict
    resistors: tuple
    capacitors: dict
    terminal_nets: dict


def parse_deck(text, schematic, selector, kit):
    cell = schematic.reference['circuit']
    lines = text.splitlines()
    if (len(lines) < 4 or lines[0] != expected_header(selector)
            or lines[1].split() != ['.subckt', cell, *schematic.pins]
            or lines[-1].split() != ['.ends', cell]):
        raise ValueError('IO_PEX_TOPOLOGY: extracted units, top or ordered pins differ')
    nets = {net for net, in schematic.reference['expected_nets']}
    node_spellings = {net.lower(): net for net in nets}
    terminals, resistors, capacitors = {}, [], {}
    names = set()
    for line in lines[2:-1]:
        fields = line.split()
        if not fields:
            raise ValueError('IO_PEX_FORMAT: empty element record')
        name, *args = fields
        if not IDENT.fullmatch(name) or name.lower() in names:
            raise ValueError(f'IO_PEX_FORMAT: invalid or duplicate element {name}')
        names.add(name.lower())
        kind = name[0]
        if kind == 'X' or kind == 'x':
            if len(args) != 9:
                raise ValueError(f'IO_PEX_FORMAT: malformed guarded call {name}')
            nodes = args[:4]
            terminals[name] = tuple(nodes)
        elif kind in ('R', 'C'):
            if len(args) != 3 or not re.fullmatch(NUMBER, args[2], re.ASCII):
                raise ValueError(f'IO_PEX_FORMAT: malformed wire element {name}')
            a, b, number = args
            nodes = (a, b)
            value = float(number)
            if a == b or not math.isfinite(value) or value <= 0:
                raise ValueError(
                    f'IO_PEX_FORMAT: wire endpoints must differ and value must be finite and positive ({name})')
            if kind == 'R':
                resistors.append((name, a, b, value))
            else:
                pair = tuple(sorted(nodes))
                if not set(pair) <= nets or pair in capacitors:
                    raise ValueError(f'IO_PEX_TOPOLOGY: unresolved or duplicate capacitor endpoints {pair}')
                capacitors[pair] = value
        else:
            raise ValueError(f'IO_PEX_FORMAT: unknown element {name}')
        for node in nodes:
            if not IDENT.fullmatch(node) or node_spellings.setdefault(node.lower(), node) != node:
                raise ValueError(f'IO_PEX_FORMAT: invalid or case-colliding node {node}')

    canonical = {f'X{name[1:]}': name for name in terminals}
    cards = '\n'.join('X' + line[1:] if line.startswith('x') else line for line in lines)
    try:
        collapsed = thkox.read_reference(netlist_oracle.shorted(cards, nets), cell, kit)
    except ValueError as exc:
        raise ValueError(f'IO_PEX_TOPOLOGY: {exc}') from exc
    reference, shorted = schematic.reference, collapsed.reference
    expected = {device['name']: device for device in reference['devices']}
    observed = {}
    for device in shorted['devices']:
        name = canonical[device['name']]
        observed[name] = {**device, 'name': name}
    if observed.keys() != expected.keys():
        raise ValueError('IO_PEX_TOPOLOGY: device inventory differs')
    for name, device in expected.items():
        if observed[name] != device:
            raise ValueError(f'IO_PEX_TOPOLOGY: ordered D/G/S/B, class or dimensions differ for {name}')
    if {net for net, in shorted['expected_nets']} != nets:
        raise ValueError('IO_PEX_TOPOLOGY: unresolved or missing nets')
    return Deck(text, terminals, tuple(resistors), capacitors,
                {name: device['terminals'] for name, device in expected.items()})


def unique_object(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f'IO_PEX_REPORT: duplicate JSON key {key}')
        record[key] = value
    return record


def reject_constant(value):
    raise ValueError(f'IO_PEX_REPORT: nonfinite JSON value {value}')


def finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        reject_constant(token)
    return value


def report_for(log, deck, selector, schematic, dbu_nm, evidence, verdict):
    report = json.loads(log, object_pairs_hook=unique_object, parse_constant=reject_constant,
                        parse_float=finite_float)
    identity = {**evidence, **verdict}
    declared = report['io_lvs']
    if (declared != identity or any(type(declared[key]) is not type(value)
                                    for key, value in identity.items())):
        raise ValueError('IO_PEX_STALE_LVS: extraction and independently checked saved input identities differ')
    if report['connected_poly_components'] != len(schematic.reference['devices']):
        raise ValueError('IO_PEX_REPORT: poly inventory differs from the saved units')
    if not deck.capacitors:
        raise ValueError('IO_PEX_WIRE_C: missing extracted wire capacitance')
    if (any(type(value) not in (float, int) for value in report['net_totals_F'].values())
            or any(type(row['farads']) not in (float, int) for row in report['components'])):
        raise ValueError('IO_PEX_REPORT: expected numeric capacitance in farads')
    # The installed layout RC report accounts for each C and each named net.
    return verify_report(log, deck, selector, schematic, dbu_nm)


def relative(value, expected, band, label):
    try:
        compare_ratio(value, expected, band)
    except ValueError as exc:
        raise ValueError(f'{label}: {exc}') from exc


def reachable(resistors, start):
    reached, pending = {start}, [start]
    while pending:
        node = pending.pop()
        for _, a, b, _ in resistors:
            adjacent = b if a == node else a if b == node else None
            if adjacent is not None and adjacent not in reached:
                reached.add(adjacent)
                pending.append(adjacent)
    return reached


def single_series_via(deck, external, landing, expected):
    """Require one in-band R bridge separating the external M2 and local M1."""
    matches = []
    for edge in deck.resistors:
        name, a, b, value = edge
        if abs(value - expected) > RESISTANCE_BAND * expected:
            continue
        remaining = tuple(row for row in deck.resistors if row[0] != name)
        m2, m1 = reachable(remaining, external), reachable(remaining, landing)
        if landing not in m2 and ((a in m1 and b in m2) or (b in m1 and a in m2)):
            matches.append(edge)
    if len(matches) != 1:
        raise ValueError('IO_PEX_VIA: expected one series via1 bridge between M1 landing and M2 port')
    name, a, b, value = matches[0]
    return dict(element=name, nodes=[a, b], branch=[external, landing],
                expected_ohm=expected, observed_ohm=value)


def verify_via_ports(deck, report, cut_dbu):
    """Check the reported layer transition against its drawn cut and written nodes."""
    series = report['series_via1']
    if len(series) != 1:
        raise ValueError('IO_PEX_VIA: expected one reported via1')
    row, = series
    if (row.keys() != {'net', 'cut_dbu', 'element', 'metal_nodes'} or row['net'] != DRAIN
            or row['cut_dbu'] != list(cut_dbu) or len(row['metal_nodes']) != 2):
        raise ValueError('IO_PEX_VIA: reported branch does not match the saved single cut')
    selected = [edge for edge in deck.resistors if edge[0] == row['element']]
    if len(selected) != 1 or set(selected[0][1:3]) != set(row['metal_nodes']):
        raise ValueError('IO_PEX_VIA: reported transition does not name the written resistor')
    m1, m2 = row['metal_nodes']
    landing = deck.terminals[MEASURED][0]
    remaining = tuple(edge for edge in deck.resistors if edge[0] != row['element'])
    local = reachable(remaining, landing)
    external = reachable(remaining, DRAIN)
    if m1 not in local or m2 not in external or local & external:
        raise ValueError('IO_PEX_VIA: open or exchanged M1/M2 segments at the measured cut')
    return row['element']


def compare_extensions(short, long, wire_before, wire_after, sheet, via, corner, width_nm):
    c_before = short.capacitors.get(CAP_PAIR, 0)
    c_after = long.capacitors.get(CAP_PAIR, 0)
    delta_c = c_after - c_before
    expected_c = wire_after - wire_before
    if min(c_before, c_after, wire_before, wire_after, delta_c, expected_c) <= 0:
        raise ValueError('IO_PEX_WIRE_C: expected positive coupling to VSS and a positive length increment')
    relative(delta_c, expected_c, CAPACITANCE_BAND, 'IO_PEX_WIRE_C')

    ports = [deck.terminals[MEASURED][0] for deck in (short, long)]
    r_before, r_after = (netlist_oracle.resistance(deck.text, DRAIN, port)
                         for deck, port in zip((short, long), ports, strict=True))
    expected_r = sheet * float(corner.metal_sheet_r_multiplier) * (LENGTHS[1] - LENGTHS[0])
    delta_r = r_after - r_before
    relative(delta_r, expected_r, RESISTANCE_BAND, f'IO_PEX_WIRE_R: {MEASURED}.D')
    expected_via = via * float(corner.via_r_per_cut_multiplier)
    if short.terminal_nets != long.terminal_nets:
        raise ValueError('IO_PEX_WIRE_R: terminal inventories differ between coupons')
    # Use the long coupon's drawn via and added strip as an upper bound on
    # local access, including the measured drain's complete short route.
    local_limit = expected_via + expected_r * LENGTHS[1] / (LENGTHS[1] - LENGTHS[0])
    terminal_resistance = {}
    for name, nets in short.terminal_nets.items():
        for index, term in enumerate(thkox.TERMINALS):
            label = f'{name}.{term}'
            extended = (name, term) == (MEASURED, 'D')
            if extended:
                values = r_before, r_after
            else:
                try:
                    values = tuple(netlist_oracle.resistance(deck.text, nets[term], deck.terminals[name][index])
                                   for deck in (short, long))
                except ValueError as exc:
                    raise ValueError(f'IO_PEX_WIRE_R: {label}: {exc}') from exc
                relative(*values, RESISTANCE_BAND, f'IO_PEX_WIRE_R: {label}')
            access = values[:1] if extended else values
            if not all(0 <= value < local_limit for value in access):
                raise ValueError(f'IO_PEX_WIRE_R: {label} local resistance exceeds extended wire access')
            terminal_resistance[label] = values
    vias = [single_series_via(deck, DRAIN, port, expected_via)
            for deck, port in zip((short, long), ports, strict=True)]
    return dict(units=dict(length='nm', resistance='ohm', capacitance='F'),
                length_nm=[n * width_nm for n in LENGTHS], width_nm=width_nm,
                resistance_branch=[DRAIN, f'{MEASURED}.D'], capacitance_branch=list(CAP_PAIR),
                observed_delta_ohm=delta_r, expected_delta_ohm=expected_r,
                terminal_resistance_ohm=terminal_resistance,
                observed_delta_F=delta_c, expected_delta_F=expected_c, via1=vias)


def routed_masks(path, kit, cell, squares):
    """Recover the test route and verify its measured dimensions in the saved GDS."""
    from klayout import db
    from generators.pex import extract, layout_ports, layout_rc, spice_writer
    from generators.pcells.tapvia import Inputs

    inputs = Inputs(kit)
    layout = db.Layout()
    layout.read(str(path))
    top, = layout.top_cells()
    assert top.name == cell and layout.dbu * 1000 == float(inputs.dbu_nm)
    nominal = extract.technology()
    corner = corners.load_corner('typ', kit_root=kit)
    tech = layout_rc.scaled_technology(nominal, corner)
    geo, labels, _, rectangles = spice_writer.read_layout(path, tech, kit)
    m1 = inputs.layers['metal1']
    index = layout.find_layer(m1['gds_layer'], m1['purposes']['label'])
    labels = [('metal2', *label) for label in labels]
    labels += [('metal1', shape.text.string, shape.text.x, shape.text.y)
               for shape in top.shapes(index).each()]
    anchors = {name: dict(net=name, layer=layer, rect=layout_ports._label_rect(
        db, geo[layer], x, y, int(inputs.grid))) for layer, name, x, y in labels}
    if len(labels) != len(anchors) or anchors[DRAIN]['layer'] != 'metal2' or anchors[REFERENCE]['layer'] != 'metal1':
        raise ValueError('IO_PEX_WIRE_C: invalid drain or reference access')
    if cell == 'WIRE' and anchors.keys() != set(CAP_PAIR):
        raise ValueError('IO_PEX_WIRE_C: unexpected wire-only net')
    nets = layout_rc.named_regions(geo, anchors, tech)
    via, = list(geo['via1'].each())
    cut = via.bbox()
    cut_size = int(inputs.value('cut_size', 'via1'))
    if ((cut.width(), cut.height()) != (cut_size, cut_size)
            or not (db.Region(cut) ^ nets[DRAIN]['via1']).is_empty()):
        raise ValueError('IO_PEX_VIA: expected one minimum cut on the measured drain')
    width = int(inputs.rule('METAL1.1'))
    strip, = (rect for rect in rectangles if (rect.layer, rect.datatype) == (
        m1['gds_layer'], m1['purposes']['drawing']) and rect.x2 - rect.x1 == width
        and rect.y2 - rect.y1 == squares * width)
    region = db.Region(db.Box(strip.x1, strip.y1, strip.x2, strip.y2))
    if not (region - nets[DRAIN]['metal1']).is_empty():
        raise ValueError('IO_PEX_WIRE_R: minimum-width extension is outside the measured branch')
    active = inputs.layers['active']
    active_index = layout.find_layer(active['gds_layer'], active['purposes']['drawing'])
    if active_index is not None and not (db.Region(top.begin_shapes_rec(active_index)) & region).is_empty():
        raise ValueError('IO_PEX_WIRE_C: measured extension overlaps active')
    return nets, tech, layout_ports._box_tuple(cut)


def wire_capacitances(path, coupon, squares, kit, store):
    """Apply the shared field model to the independent wire-only comparison."""
    from klayout import db
    from generators.pex import spice_writer

    nets, tech, cut = routed_masks(path, kit, 'WIRE', squares)
    drawn, _, device_cut = routed_masks(coupon, kit, 'TOP', squares)
    if cut != device_cut:
        raise ValueError('IO_PEX_VIA: device and wire-only cuts differ')
    for net in CAP_PAIR:
        if nets[net].keys() != drawn[net].keys() or any(
                not (region ^ drawn[net][layer]).is_empty() for layer, region in nets[net].items()):
            raise ValueError('IO_PEX_WIRE_C: device and wire-only branches differ in metal geometry')
    request = spice_writer.region_request(nets, db.Region(), 0, tech, REFERENCE, kit)
    result, = spice_writer.solve_field_requests([request], thkox.ROOT, store)
    values = [cap['farads'] for cap in result['caps']
              if tuple(sorted((cap['a'], cap['b']))) == CAP_PAIR]
    if len(values) != 1 or not math.isfinite(values[0]) or values[0] <= 0:
        raise ValueError('IO_PEX_WIRE_C: missing or invalid wire-only reference capacitance')
    return values[0], cut
