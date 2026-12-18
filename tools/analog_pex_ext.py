# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run opt-in analog extraction coupons and publish a receipt after all checks pass."""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
# The CLI uses the pinned Python. The native macro is imported by KLayout,
# whose embedded interpreter and native extraction API are pinned separately.
if __name__ == '__main__': require_python()
if __name__ != '__main__' and 'pya' not in sys.modules: require_python()

ROOT = Path(__file__).resolve().parents[1]

import argparse
from collections import defaultdict
from dataclasses import replace
import json
import math
import os
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from checks.common import single_thread_env
from checks.pex import kelvin, netlist_oracle
from generators.klayout import generate, release
from generators.klayout.manifest import executable
from generators.pcells import mos, passive
from generators.pcells.tapvia import Inputs, tap
from generators.pex import corners, extract, spice_writer
from generators.pex.rules import EPSILON_0_F_PER_M
from generators.symbols.testbench import instance_line

METALS = tuple(f'metal{i}' for i in range(1, 7))
VIAS = tuple(f'via{i}' for i in range(1, 6))
MOM_METALS = METALS[1:4]
FINGERS = (1, 2, 4, 8)
MOM_FINGERS = (4, 8, 16)
MOS_DEVICES = ('nfet_core', 'pfet_core')
CORNERS = ('low', 'typ', 'high')
CAP_CORNERS = ('min', 'typ', 'max')
VIA_RELATIVE_TOLERANCE = 0.02
RECEIPT = 'analog-pex-ext-receipt.json'

# Coupon dimensions and measurement loads are project bench choices, in nm or SI.
MOS_W, MOS_L = 1000, 100
POLY_W, POLY_L = 200, 20000
MOM_L = 10000
GATE_BLEED_OHM = 1e9

class FingerScalingError(AssertionError):
    """The measured drain current disagrees with the declared finger count."""

class ViaResidualError(AssertionError):
    """The wire-subtracted Kelvin measurement disagrees with the via rules."""

class MomShortError(ValueError):
    """Both MOM terminal anchors land on the same extracted component."""

def layer_boxes(inputs, rectangles):
    names = {(row['gds_layer'], row['purposes']['drawing']): name for name, row in inputs.layers.items()}
    layers = defaultdict(list)
    for r in rectangles:
        layers[names[r.layer, r.datatype]].append((r.x1, r.y1, r.x2, r.y2))
    return dict(layers)

def box(rect):
    return rect.x1, rect.y1, rect.x2, rect.y2

def anchor(layer, area, grid):
    x0, y0, x1, y1 = area
    x, y = ((x0 + x1) // (2 * grid)) * grid, ((y0 + y1) // (2 * grid)) * grid
    return layer, (x - grid, y - grid, x + grid, y + grid)

def chain_coupon(inputs):
    grid = int(inputs.grid)
    sizes = [int(inputs.value('cut_size', via)) for via in VIAS]
    landings = []
    for lower, via, upper, size in zip(METALS[:-1], VIAS, METALS[1:], sizes):
        cut = kelvin.bar(-size // 2, size // 2, size)
        landings.append(max(abs(coord) for layer in (lower, upper)
                            for coord in inputs.landing(layer, [(via, cut)])))
    width = max(*(int(inputs.value('width', layer)) for layer in METALS), 2 * max(landings))
    width = math.ceil(width / (2 * grid)) * 2 * grid
    length = 50 * width
    reach = 4 * width + grid
    limits = [reach, *(int(landing) + grid for landing in landings), reach]
    layers = {layer: [kelvin.bar(i * length - limits[i], (i + 1) * length + limits[i + 1], width)]
              for i, layer in enumerate(METALS)}
    for i, (via, size) in enumerate(zip(VIAS, sizes), 1):
        x = i * length
        layers[via] = [kelvin.bar(x - size // 2, x + size // 2, size)]
    pins = kelvin.terminals(layers, inputs, METALS[0], METALS[-1], 0, len(METALS) * length, width)
    return kelvin.Coupon('m1_m6', layers, pins, tuple((layer, length, width) for layer in METALS))

def poly_coupon(inputs):
    layout = passive.res_poly(W=POLY_W, L=POLY_L)
    layers = layer_boxes(inputs, layout.rectangles)
    body = layers['polyres'][0]
    _, y0, _, y1 = layers['poly'][0]
    start, stop = body[0], body[2]
    grid = int(inputs.grid)
    pins = {'FORCE_P': anchor('metal1', box(layout.terminals['A'][0]), grid),
        'FORCE_N': anchor('metal1', box(layout.terminals['B'][0]), grid), 'SENSE_P': ('poly',
            (start - grid, y0, start + grid, y1)), 'SENSE_N': ('poly', (stop - grid, y0, stop + grid, y1))}
    return kelvin.Coupon('res_poly', layers, pins, (('poly', stop - start, y1 - y0),))

def analytic_parts(coupon, rows, corner):
    sheet = float(corner.metal_sheet_r_multiplier)
    wire = sheet * math.fsum(rows[layer]['sheet_res_ohm_sq']['value'] * length / width
                             for layer, length, width in coupon.spans)
    via = float(corner.via_r_per_cut_multiplier) * math.fsum(
        rows[layer]['res_per_cut_ohm']['value'] * len(coupon.layers.get(layer, ())) for layer in VIAS)
    access = None
    if coupon.name != 'res_poly':
        access = sheet * math.fsum(4 * rows[coupon.anchors[pin][0]]['sheet_res_ohm_sq']['value']
                                   for pin in kelvin.PINS[:2])
    return dict(wire_analytic_ohm=wire, via_analytic_ohm=via, access_analytic_ohm=access, analytic_ohm=wire + via)

def extraction_corners():
    path = ROOT / 'tech' / corners.FILENAME
    return corners.parse_corners(path.read_bytes(), path)

def scaled_technology(tech, corner):
    factors = {'conductor': float(corner.metal_sheet_r_multiplier), 'via': float(corner.via_r_per_cut_multiplier)}
    return {**tech, 'layers': {name: {**row, 'resistance': row['resistance'] * factors[row['type']]}
                               for name, row in tech['layers'].items()}}

def mom_coupon(inputs, fingers, *, shorted=False):
    layout = passive.cap_mom(bottom='metal2', top=4, fingers=fingers, L=MOM_L)
    layers = layer_boxes(inputs, layout.rectangles)
    if shorted:
        (x0, y0, _, y1), (_, _, x1, _) = layers['metal3'][2:4]
        grid = int(inputs.grid)
        middle = ((y0 + y1) // (2 * grid)) * grid
        width = int(inputs.value('width', 'metal3'))
        layers['metal3'].append((x0, middle, x1, middle + width))
    pins = {name: anchor('metal2', box(layout.terminals[key][0]), int(inputs.grid))
            for name, key in (('PLUS', 'A'), ('MINUS', 'B'))}
    name = 'shorted_cap_mom' if shorted else f'cap_mom_{fingers}'
    return kelvin.Coupon(name, layers, pins, ())

def mos_coupon(inputs, device, nf, *, disconnected=False):
    if disconnected and nf != 4: raise ValueError('The disconnected coupon requires four fingers')
    layout = mos(device, W=MOS_W, L=MOS_L, NF=nf, M=1)
    layers = layer_boxes(inputs, layout.rectangles)
    # Replace the PCell's one contact and continuous poly gate tie with a
    # separate contacted head at each finger and one metal1 gate bus.
    gates = layers['poly'][:-1]
    layers['poly'] = list(gates)
    layers['contact'].pop()
    layers['metal1'].remove(box(layout.terminals['G'][0]))
    grid = int(inputs.grid)
    cut = int(inputs.value('cut_size', 'contact'))
    enc = int(inputs.value('enclosure', 'poly', 'contact'))
    m1 = int(inputs.value('width', 'metal1'))
    gate_ports, pads = {}, []
    for i, (x0, _, x1, y1) in enumerate(gates):
        mid = ((x0 + x1) // (2 * grid)) * grid
        left = mid - (cut // (2 * grid)) * grid
        # The extension increases the measurable resistance of each gate branch.
        head_y = y1 + 4 * m1
        contact = left, head_y, left + cut, head_y + cut
        layers['poly'] += [(x0, y1 - grid, x1, head_y + cut),
                           (left - enc, head_y - enc, left + cut + enc, head_y + cut + enc)]
        pads.append(tuple(map(int, inputs.landing('metal1', [('contact', contact)]))))
        layers['contact'].append(contact)
        gate_ports[f'g{i}'] = anchor('poly', (x0, y1 - 4 * grid, x1, y1), grid)

    connected = pads[:-2] if disconnected else pads
    gate_low = pads[0][3] + int(inputs.value('space', 'metal1'))
    gate_bus = connected[0][0], gate_low, connected[-1][2], gate_low + 4 * m1
    layers['metal1'] += [gate_bus, *((p[0], p[1], p[2], gate_low + m1) for p in connected), *pads]
    pins = {'G': anchor('metal1', gate_bus, grid), **gate_ports}

    # Alternate diffusion accesses share physical pads. Drain drops cross
    # the source bus on metal2, through one via1 at each drain pad.
    sources = [box(r) for r in layout.terminals['S']]
    drains = [box(r) for r in layout.terminals['D']]
    src_low = sources[0][1] - 3 * m1
    src_bus = sources[0][0], src_low, sources[-1][2], src_low + 2 * m1
    layers['metal1'] += [src_bus, *((x0, src_low, x1, y1) for x0, _, x1, y1 in sources)]
    size = int(inputs.value('cut_size', 'via1'))
    margin = int(inputs.value('enclosure_two_opposite_sides', 'metal1', 'via1'))
    via = [(x0 + margin, y0 + margin, x0 + margin + size, y0 + margin + size) for x0, y0, _, _ in drains]
    layers['via1'] = via
    drain_pads = [tuple(map(int, inputs.landing('metal2', [('via1', cut)]))) for cut in via]
    m2 = int(inputs.value('width', 'metal2'))
    drn_bus = drain_pads[0][0], src_low, drain_pads[-1][2], src_low + 2 * m2
    layers['metal2'] = [drn_bus, *((x0, src_low, x1, y1) for x0, _, x1, y1 in drain_pads)]
    pins.update(S=anchor('metal1', src_bus, grid), D=anchor('metal2', drn_bus, grid))

    diffusions = sorted([*sources, *drains])
    pins.update({f'sd{i}': anchor('metal1', area, grid) for i, area in enumerate(diffusions)})

    # Place the polarity-appropriate body tap beside the PCell and overlap the
    # well regions. Bulk and diffusion below the landing centres are intrinsic.
    kind = 'ptap' if device == 'nfet_core' else 'ntap'
    body = layer_boxes(inputs, tap(kind=kind, W=300, L=300))
    body_m1 = body['metal1'][0]
    offset = max(layers['active'][0][2] + int(inputs.rule('ACTIVE.2')),
                 layers['active'][0][2] + int(inputs.rule('IMPLANT.4') + inputs.rule('IMPLANT.2')),
                 max(r[2] for r in layers['metal1']) - body_m1[0] + int(inputs.rule('METAL1.2')))
    pins['B'] = anchor('metal1', (body_m1[0] + offset, body_m1[1], body_m1[2] + offset, body_m1[3]), grid)
    for layer, rects in body.items():
        layers.setdefault(layer, []).extend((x0 + offset, y0, x1 + offset, y1) for x0, y0, x1, y1 in rects)
    name = 'wrong_finger_count' if disconnected else f'{device}_{nf}'
    return kelvin.Coupon(name, layers, pins, ())

def round_trip(coupon, inputs, tech, gds):
    # The same GDS writer/reader must also preserve nonconducting DRC layers.
    save_tech = {**tech, 'layers': dict(tech['layers'])}
    for layer in coupon.layers.keys() - tech['layers'].keys():
        row = inputs.layers[layer]
        save_tech['layers'][layer] = dict(gds=[row['gds_layer'], row['purposes']['drawing']],
                                         min_width_nm=tech['grid_nm'])
    geometry = coupon.geometry(inputs)
    extract.write_gds(geometry, gds, save_tech)
    saved = extract.read_gds(gds, save_tech)
    drawn = extract.regions(geometry, save_tech)
    if saved.keys() != drawn.keys() or any(not (saved[layer] ^ drawn[layer]).is_empty() for layer in drawn):
        raise AssertionError(f'{coupon.name}: GDS round-trip changed geometry')
    return saved


def components(geo, anchors, tech, connections=()):
    """Bind each port to its KLayout component and return owned native regions."""
    import pya
    graph = pya.LayoutToNetlist('Analog coupon', tech['dbu_nm'] / 1000)
    layers = {name: r.dup() for name, r in geo.items()}
    for name, region in layers.items():
        graph.register(region, name)
        graph.connect(region)
    for layer, info in tech['layers'].items():
        if layer not in layers:
            continue
        if info['type'] == 'via':
            for side in ('bottom', 'top'):
                conductor = info[side]
                if conductor in layers:
                    graph.connect(layers[layer], layers[conductor])
    for a, b in connections:
        graph.connect(layers[a], layers[b])
    graph.extract_netlist()
    graph.check_extraction_errors()
    nets = {}
    groups = defaultdict(list)
    for name, (layer, rect) in anchors.items():
        net = graph.probe_net(layers[layer], pya.Box(*rect).center())
        if net is None: raise extract.OpenCircuit(f'{name}: port has no conductor')
        nets[net.cluster_id] = net
        groups[net.cluster_id].append(name)
    circuit = graph.netlist().top_circuit()
    if circuit is None or {net.cluster_id for net in circuit.each_net()} != nets.keys():
        raise extract.OpenCircuit('coupon contains an unbound conductor')
    result = {}
    for index, names in groups.items():
        regions = {name: pya.Region(list(graph.shapes_of_net(nets[index], region).each())).merged()
                   for name, region in layers.items()}
        result[tuple(sorted(names))] = {name: region for name, region in regions.items() if not region.is_empty()}
    return result

def electrical_regions(saved, tech):
    """Select layers for the native resistance model after connectivity checks."""
    return {name: region for name, region in saved.items() if name in tech['layers']}

def resistor_lines(edges, names):
    return '\n'.join(f'R{i} {names[a]} {names[b]} {value:.17g}' for i, (a, b, value) in enumerate(edges))

def require_gate_scaling(rows):
    resistances = [rows[n]['gate_strap_ohm'] for n in FINGERS]
    if not all(math.isfinite(r) and r > 0 for r in resistances):
        raise AssertionError('gate strap requires finite positive resistance')
    if not all(a > b for a, b in zip(resistances, resistances[1:])):
        raise AssertionError('gate strap resistance must decrease with finger count')
    for nf, resistance in zip(FINGERS, resistances):
        kelvin.compare(nf * resistance, resistances[0], f'NF={nf} gate strap inverse scaling', 0.10)

def current_ratio(current, reference, nf):
    if not (math.isfinite(current) and math.isfinite(reference) and reference > 0):
        raise FingerScalingError('drain current requires finite readings and a positive reference')
    ratio = current / (nf * reference)
    if not 0.90 < ratio < 1.01:
        raise FingerScalingError(f'NF={nf} normalized drain current {ratio:.8g} outside (0.90, 1.01)')
    return ratio

def require_current_scaling(rows):
    currents = [rows[n]['id_a'] for n in FINGERS]
    for nf, row in rows.items():
        row['normalized_id'] = current_ratio(row['id_a'], currents[0], nf)
    if not all(a < b for a, b in zip(currents, currents[1:])):
        raise FingerScalingError('drain current must increase with finger count')

def mos_network(coupon, saved, tech, device, nf):
    import pya

    # Active and the gate marks determine the actual channel count. The network
    # ends at S/D contact landings, where the shipped compact model takes over.
    channels = sorted((saved['active'] & saved['poly']).merged().each(), key=lambda p: p.bbox().left)
    if len(channels) != nf:
        raise AssertionError(f'{coupon.name}: extracted {len(channels)} channels, expected {nf}')
    inputs = Inputs()
    body_kind, sd_kind = ('ptap', 'ntap') if device == 'nfet_core' else ('ntap', 'ptap')
    body = inputs.tap_layers(body_kind)
    well = saved.get(body['well'], pya.Region())
    contact = saved.get('contact', pya.Region())
    ungated = saved['active'] - saved['poly']
    diffusion = ungated & well & saved.get(inputs.tap_layers(sd_kind)['implant'], pya.Region())
    tap_active = ungated & well & saved.get(body['implant'], pya.Region())
    # Cross-layer connectivity requires contact area on both materials.
    # KLayout also joins touching region edges, which do not make an ohmic cut.
    ohmic = contact.overlapping(saved['metal1'])
    geo = {**electrical_regions(saved, tech), 'contact': contact,
           'diffusion': diffusion, 'diffusion_contact': ohmic & diffusion,
           'tap_active': tap_active, 'tap_contact': ohmic & tap_active, body['well']: well}
    intrinsic = {f'intrinsic_sd{i}': ('diffusion', coupon.anchors[f'sd{i}'][1]) for i in range(nf + 1)}
    bulk = {}
    for i, channel in enumerate(channels):
        bounds = channel.bbox()
        bulk[f'intrinsic_body{i}'] = (body['well'], (bounds.left, bounds.bottom, bounds.right, bounds.top))
    intrinsic.update(bulk)
    parts = components(geo, {**coupon.anchors, **intrinsic}, tech,
                       (('contact', 'diffusion_contact'), ('diffusion_contact', 'diffusion'),
                        ('contact', 'tap_contact'), ('tap_contact', 'tap_active'), ('tap_active', body['well'])))
    gate_names = tuple(f'g{i}' for i in range(nf))
    expected = {frozenset(('G', *gate_names)), frozenset(('B',)), frozenset(('S', *(f'sd{i}' for i in range(0,
                    nf + 1, 2)))), frozenset(('D', *(f'sd{i}' for i in range(1, nf + 1, 2))))}
    if coupon.name == 'wrong_finger_count':
        expected.remove(frozenset(('G', *gate_names)))
        expected.update((frozenset(('G', *gate_names[:2])), *(frozenset((g,)) for g in gate_names[2:])))
    metal_parts = {}
    for keys, geometry in parts.items():
        metal = tuple(key for key in keys if key in coupon.anchors)
        required = {f'intrinsic_{key}' for key in metal if key.startswith('sd')}
        if 'B' in metal:
            required.update(bulk)
        if set(keys).difference(metal) != required:
            raise extract.OpenCircuit(f'{coupon.name}: missing body-tap or diffusion contact')
        metal_parts[metal] = geometry
    if set(map(frozenset, metal_parts)) != expected:
        raise AssertionError(f'{coupon.name}: unexpected MOS strap connectivity')

    # Metal can tie separate islands together. Check the silicon at each
    # landing against both of the channel faces it is meant to serve.
    islands = list(diffusion.merged().each())
    landings = [pya.Box(*coupon.anchors[f'sd{i}'][1]).center() for i in range(nf + 1)]
    for i, channel in enumerate(channels):
        bounds = channel.bbox()
        if not landings[i].x < bounds.center().x < landings[i + 1].x:
            raise AssertionError(f'{coupon.name}: channel is outside its diffusion pair')
        channel_edges = pya.Region(channel).edges()
        for port, x in ((i, bounds.left), (i + 1, bounds.right)):
            face = channel_edges & pya.Edges([pya.Edge(x, bounds.bottom, x, bounds.top)])
            if not any(poly.inside(landings[port]) and (pya.Region(poly).edges() & face).length() > 0
                       for poly in islands):
                raise extract.OpenCircuit(f'{coupon.name}: sd{port} does not reach channel {i}')

    physical = {}
    all_edges = []
    gate_resistance = None
    for index, (keys, geometry) in enumerate(metal_parts.items()):
        geometry = electrical_regions(geometry, tech)
        # Native contact resistance is defined for poly to metal1. The
        # checked diffusion and body connections end at their metal landings.
        if 'poly' not in geometry:
            geometry.pop('contact', None)
        ports = [spice_writer.Port(key, str(index), *coupon.anchors[key]) for key in keys]
        edges, nodes = spice_writer.native_network(geometry, ports, tech)
        names = {node: f'm{index}_{node}' for node in {*nodes.values(), *(v for a, b, _ in edges for v in (a, b))}}
        for pin, name in (('S', 's_bias'), ('D', 'd_bias'), ('G', 'g_bias'), ('B', 'body')):
            if pin in nodes:
                names[nodes[pin]] = name
        physical.update({key: names[node] for key, node in nodes.items()})
        all_edges.extend((names[a], names[b], value) for a, b, value in edges)
        if 'G' in keys and coupon.name != 'wrong_finger_count':
            tips = {nodes[key] for key in gate_names}
            if nodes['G'] in tips or len(tips) != nf:
                raise AssertionError(f'{coupon.name}: native extraction collapsed the gate test ports')
            shorted = {**names, **dict.fromkeys(tips, 'gate_tips')}
            test_edges = [(a, b, r) for a, b, r in edges if shorted[a] != shorted[b]]
            gate_resistance = netlist_oracle.resistance(resistor_lines(test_edges, shorted), 'g_bias', 'gate_tips')

    contract = release.read(ROOT / 'devices' / f'{device}.json')
    lines = [resistor_lines(all_edges, {n: n for a, b, _ in all_edges for n in (a, b)})]
    for i in range(nf):
        a, b = physical[f'sd{i}'], physical[f'sd{i + 1}']
        source, drain = (a, b) if i % 2 == 0 else (b, a)
        gate = physical[gate_names[i]]
        line = instance_line(contract, dict(W=MOS_W, L=MOS_L, NF=1, M=1),
                             nets=dict(D=drain, G=gate, S=source, B=physical['B']))
        lines.extend((f'Xfinger{i}' + line[len('X1'):], f'Rbleed{i} {gate} s_bias {GATE_BLEED_OHM:g}'))
    return '\n'.join(lines), gate_resistance

def mom_section(coupon, saved, tech, count):
    import pya
    groups = components(electrical_regions(saved, tech), coupon.anchors, tech)
    if ('MINUS', 'PLUS') in groups:
        raise MomShortError('PLUS and MINUS share an extracted conductor')
    marker = saved['momcap'].bbox()
    length = int(MOM_L / tech['dbu_nm'])
    overlap = 2 * length - marker.height()
    if overlap <= 0: raise AssertionError('MOM fingers have no common overlap')
    y = marker.center().y
    stripe = pya.Region(pya.Box(marker.left, y, marker.right, y + 1))
    wires = []
    for name, expected in (('PLUS', (count + 1) // 2), ('MINUS', count // 2)):
        regions = groups[name,]
        for layer in MOM_METALS:
            region = regions.get(layer)
            teeth = [] if region is None else list((region & stripe).each())
            if len(teeth) != expected:
                raise AssertionError(f'{coupon.name}: {name} has the wrong number of fingers on {layer}')
            wires.extend((name, layer, p.bbox().left * tech['dbu_nm'], p.bbox().right * tech['dbu_nm'])
                         for p in teeth)
    return dict(wires=wires, overlap_nm=overlap * tech['dbu_nm'])

def mom_capacitances(section, stack, selected, count):
    """Apply the corner-invariant passive model to the verified comb geometry."""
    length = section['overlap_nm']
    if not math.isfinite(length) or length <= 0:
        raise ValueError('MOM fingers require positive, finite overlap')
    layers = {row['layer']: row for row in stack['rows'] if row['type'] == 'conductor'}
    by_layer = defaultdict(list)
    for pin, layer, left, right in section['wires']:
        by_layer[layer].append((left, right, pin))
    gaps = []
    for layer in MOM_METALS:
        wires = sorted(by_layer[layer])
        if len(wires) != count or count < 2:
            raise ValueError(f'{layer}: expected {count} MOM fingers with at least one gap')
        row = layers[layer]
        facing = EPSILON_0_F_PER_M * row['eps_r']['value'] * row['thickness_nm']['value']
        for (_, right, pin), (left, _, other) in zip(wires, wires[1:]):
            if left <= right or pin == other:
                raise ValueError(f'{layer}: expected separated, alternating MOM fingers')
            gaps.append(facing / (left - right))
    coupling = math.fsum(gaps) * (length * 1e-9)
    return {name: dict(capacitance_f=coupling, per_finger_f=coupling / (count - 1))
            for name in CAP_CORNERS}

def require_mom_scaling(rows):
    for count in MOM_FINGERS:
        values = [rows[count][corner]['capacitance_f'] for corner in CAP_CORNERS]
        if not math.isfinite(values[0]) or not 0 < values[0] == values[1] == values[2]:
            raise AssertionError(f'MOM N={count}: requires positive, corner-invariant capacitance')
    for corner in CAP_CORNERS:
        for a, b in zip(MOM_FINGERS, MOM_FINGERS[1:]):
            ratio = rows[b][corner]['capacitance_f'] / rows[a][corner]['capacitance_f']
            kelvin.compare(ratio, (b - 1) / (a - 1), f'MOM N={b}/N={a} ({corner})', 0.15)

def require_kelvin(row, label):
    if not math.isfinite(row['r_2t_ohm']) or not row['r_2t_ohm'] > row['r_4t_ohm'] > 0:
        raise AssertionError(f'{label}: requires R_2t > R_4t > 0')
    kelvin.compare(row['r_4t_ohm'], row['analytic_ohm'], f'{label} total')
    if row['access_analytic_ohm'] is not None:
        kelvin.compare(row['r_end_access_ohm'], row['access_analytic_ohm'], f'{label} end access')
    expected = row['via_analytic_ohm']
    if expected > 0:
        measured = row['r_4t_ohm'] - row['wire_analytic_ohm']
        if not math.isfinite(measured) or measured <= 0 or abs(measured - expected) > VIA_RELATIVE_TOLERANCE * expected:
            raise ViaResidualError(f'{label} via residual: {measured:.8g} Ω versus {expected:.8g} Ω '
                                   f'({VIA_RELATIVE_TOLERANCE:.0%} tolerance)')

def require_kelvin_order(rows, label):
    fields = ['r_4t_ohm', 'r_end_access_ohm']
    if rows['typ']['via_analytic_ohm'] > 0: fields.append('measured_via_ohm')
    for field in fields:
        low, typ, high = (rows[corner][field] for corner in CORNERS)
        if not all(map(math.isfinite, (low, typ, high))) or not 0 < low < typ < high:
            raise AssertionError(f'{label} {field}: requires positive low < typ < high')

def expect_refusal(error_type, operation, label):
    try:
        operation()
    except error_type as exc:
        return {'error': type(exc).__name__, 'reason': str(exc)}
    raise AssertionError(f'{label}: negative control was accepted')

def native_run(work):
    """Run only inside the pinned KLayout application."""
    import pya

    version = extract.application_version(pya.Application.instance().version())
    inputs = Inputs()
    table, _ = extract.load_inputs()
    nominal = extract.technology(table)
    selected = extraction_corners()
    technology = {name: scaled_technology(nominal, corner) for name, corner in selected.items()}
    rows = {r['layer']: r for r in table['rows']}
    data = dict(klayout=version, kelvin={}, mos={}, mom={}, controls={})

    def save(coupon):
        return round_trip(coupon, inputs, nominal, work / f'{coupon.name}.gds')

    def deck(coupon, geo, tech, label):
        text, _ = kelvin.extracted_deck(electrical_regions(geo, tech), coupon, tech)
        path = work / f'{label}.spice'
        path.write_text(text, encoding='utf-8')
        return path.name

    chain = chain_coupon(inputs)
    for coupon in (poly_coupon(inputs), *(kelvin.straight(inputs, m) for m in METALS[-2:]), chain):
        geo = save(coupon)
        data['kelvin'][coupon.name] = {name: dict(analytic_parts(coupon, rows, selected[name]),
                       deck=deck(coupon, geo, technology[name], f'{coupon.name}_{name}')) for name in CORNERS}
        if coupon is chain:
            low = technology['low']
            unscaled = {**low, 'layers': {**low['layers'], 'via5': nominal['layers']['via5']}}
            data['controls']['unscaled_via5_low'] = dict(
                data['kelvin'][coupon.name]['low'], deck=deck(coupon, geo, unscaled, 'unscaled_via5_low'))
    missing = replace(chain, name='missing_via5', layers={k: v for k, v in chain.layers.items() if k != 'via5'})
    geo = save(missing)
    data['controls'][missing.name] = expect_refusal(
        extract.OpenCircuit, lambda: deck(missing, geo, technology['typ'], missing.name), missing.name)

    for count in MOM_FINGERS:
        coupon = mom_coupon(inputs, count)
        data['mom'][count] = mom_section(coupon, save(coupon), nominal, count)
    shorted = mom_coupon(inputs, 4, shorted=True)
    geo = save(shorted)
    data['controls'][shorted.name] = expect_refusal(
        MomShortError, lambda: mom_section(shorted, geo, nominal, 4), shorted.name)

    def mos_deck(device, nf, disconnected=False):
        coupon = mos_coupon(inputs, device, nf, disconnected=disconnected)
        text, strap = mos_network(coupon, save(coupon), nominal, device, nf)
        path = work / f'{coupon.name}.spice'
        path.write_text(text, encoding='utf-8')
        return dict(deck=path.name, gate_strap_ohm=strap)

    for device in MOS_DEVICES:
        data['mos'][device] = {nf: mos_deck(device, nf) for nf in FINGERS}
    data['controls']['wrong_finger_count'] = mos_deck('nfet_core', 4, disconnected=True)
    (work / 'native.json').write_text(json.dumps(data, allow_nan=False), encoding='utf-8')

def native_command(argv, work, label):
    run = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        env=single_thread_env(extra={'QT_QPA_PLATFORM': 'offscreen',
                'KLAYOUT_HOME': str(work / 'klayout-home'), 'PYTHONDONTWRITEBYTECODE': '1'}))
    (work / f'{label}.log').write_text(run.stdout + run.stderr, encoding='utf-8')
    if run.returncode: raise RuntimeError(f'{label}: KLayout failed\n{run.stdout}{run.stderr}')
    return run

def check_drc(work, klayout, doc):
    from tools.zpdk45_drc import report_complete, report_counts
    deck = generate.generate(work, doc=doc) / 'drc/zpdk45.drc'
    results = {}
    for layout in sorted(work.glob('*.gds')):
        name = layout.stem
        report = layout.with_suffix('.lyrdb')
        native_command([klayout, '-b', '-r', deck, '-rd', f'input={layout}', '-rd', f'report={report}'],
                       work, f'{name}_drc')
        report_complete(report, deck, doc)
        counts, warnings = report_counts(report, doc)
        errors = {rule: count for rule, count in counts.items() if rule not in warnings}
        if errors: raise AssertionError(f'{name}: DRC violations {errors}')
        results[name] = dict(violations=0, warnings=dict(counts))
    return results

def ngspice_version(ngspice):
    output = subprocess.run([ngspice, '--version'], check=True, capture_output=True, text=True, timeout=15,
                            env=single_thread_env(extra={'LC_ALL': 'C'}))
    version = re.search(r'\bngspice-([\d.]+)\b', output.stdout)
    if not version or version[1] != '44.2': raise ValueError('expected pinned ngspice 44.2')
    return version[1]

def operating_point(ngspice, work, deck, setup, vectors):
    from checks.examples.conditions import probe
    circuit = (work / deck).with_suffix('.cir')
    data = circuit.with_suffix('.dat')
    names = tuple(vectors)
    if not names:
        raise ValueError('Operating point requires measurement vectors')
    control = [*(f'let {name} = {expr}' for name, expr in vectors.items()),
               f'let sample = 0 * {names[0]}', 'setscale sample', f'wrdata {data.name} {" ".join(names)}']
    circuit.write_text('\n'.join(('* Analog PEX operating point', f'.include "{deck}"', *setup,
                                  f'.temp {corners.REFERENCE_TEMPERATURE_C}', '.control', 'op',
                                  'set numdgt=17', 'set wr_singlescale', 'set wr_vecnames', *control,
                                  'quit', '.endc', '.end', '')), encoding='utf-8')
    data.unlink(missing_ok=True)
    try:
        run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', circuit.name], cwd=work, capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, timeout=60,
                             env=single_thread_env(extra={'LC_ALL': 'C', 'TMPDIR': str(work)}))
        log = run.stdout + '\n' + run.stderr
        circuit.with_suffix('.log').write_text(log, encoding='utf-8')
        probe.require_success(run.returncode, log)
        _, *values = probe.read_operating_point(data.read_text(encoding='ascii'), ('sample', *names))
        return values
    finally:
        data.unlink(missing_ok=True)

def measure_kelvin(ngspice, work, row):
    current = kelvin.FORCE_CURRENT_A
    force_p, sense_p, sense_n = operating_point(
        ngspice, work, row.pop('deck'), (f'Iforce 0 force_p DC {current:g}', 'Xcoupon force_p 0 sense_p sense_n PEX'),
        dict(force_v='v(force_p)', sense_p_v='v(sense_p)', sense_n_v='v(sense_n)'))
    r4 = (sense_p - sense_n) / current
    r2 = force_p / current
    row.update(r_4t_ohm=r4, r_2t_ohm=r2, r_end_access_ohm=r2 - r4)
    if row['via_analytic_ohm'] > 0: row['measured_via_ohm'] = r4 - row['wire_analytic_ohm']

def measure_mos(ngspice, work, row, device):
    polarity = 1 if device == 'nfet_core' else -1
    setup = ('.lib "zpdk45_mc.lib" tt', f'Vd d_bias 0 {polarity}', f'Vg g_bias 0 {polarity}',
             'Vs s_bias 0 0', 'Vb body 0 0')
    row['id_a'], = operating_point(ngspice, work, row.pop('deck'), setup, dict(id_a=f'{-polarity} * i(vd)'))

def run_coupons(work):
    from shutil import copyfile

    klayout, ngspice = executable('klayout'), executable('ngspice')
    version = ngspice_version(ngspice)
    macro = work / 'extract_coupons.py'
    macro.write_text(f'from pathlib import Path\nimport sys\nsys.dont_write_bytecode = True\n' f'import pya\n'
        f'sys.path.insert(0, {str(ROOT)!r})\n'
        f'from tools.analog_pex_ext import native_run\nnative_run(Path({str(work)!r}))\n', encoding='utf-8')
    native_command([klayout, '-b', '-r', macro], work, 'extraction')
    data = release.read(work / 'native.json')
    drc = check_drc(work, klayout, generate.load_tech())
    if not drc: raise AssertionError('no coupon DRC reports')
    copyfile(ROOT / 'models/lib/zpdk45_mc.lib', work / 'zpdk45_mc.lib')

    controls = data['controls']
    for name in ('res_poly', *METALS[-2:], 'm1_m6'):
        rows = data['kelvin'][name]
        for corner, row in rows.items():
            measure_kelvin(ngspice, work, row)
            require_kelvin(row, f'{name} {corner}')
        require_kelvin_order(rows, name)
    unscaled = controls['unscaled_via5_low']
    measure_kelvin(ngspice, work, unscaled)
    controls['unscaled_via5_low'].update(
        expect_refusal(ViaResidualError, lambda: require_kelvin(unscaled, 'unscaled_via5_low'), 'unscaled_via5_low'))

    mos_rows = {dev: {int(nf): row for nf, row in rows.items()} for dev, rows in data['mos'].items()}
    for device in MOS_DEVICES:
        rows = mos_rows[device]
        for row in rows.values():
            measure_mos(ngspice, work, row, device)
        require_current_scaling(rows)
        require_gate_scaling(rows)
    wrong = controls['wrong_finger_count']
    measure_mos(ngspice, work, wrong, 'nfet_core')
    reference = mos_rows['nfet_core'][1]['id_a']
    wrong['normalized_id'] = wrong['id_a'] / (4 * reference)
    wrong.update(expect_refusal(
        FingerScalingError, lambda: current_ratio(wrong['id_a'], reference, 4), 'wrong_finger_count'))
    kelvin.compare(wrong['normalized_id'], 0.5, 'wrong_finger_count expected two conducting fingers', 0.10)

    _, stack = extract.load_inputs()
    selected = extraction_corners()
    caps = {int(n): mom_capacitances(section, stack, selected, int(n)) for n, section in data['mom'].items()}
    require_mom_scaling(caps)
    return dict(schema_version=1, tool_versions=dict(klayout=data['klayout'], ngspice=version),
                drc=drc, mos=mos_rows, kelvin=data['kelvin'], mom=caps, controls=controls)

def publish_receipt(path, data):
    text = json.dumps(data, indent=2, allow_nan=False) + '\n'
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, prefix=f'.{path.name}.',
                                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None: temporary.unlink(missing_ok=True)

def run(output):
    """Check all coupons in a scratch directory and retain only the receipt."""
    output = Path(output).resolve()
    if not output.is_dir(): raise ValueError('output must be an existing directory')
    with TemporaryDirectory(prefix='analog-pex-ext-', dir=output) as directory:
        data = run_coupons(Path(directory))
    path = output / RECEIPT
    publish_receipt(path, data)
    return path

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='existing directory for the receipt')
    args = parser.parse_args()
    print(run(args.out))

if __name__ == '__main__': main()
