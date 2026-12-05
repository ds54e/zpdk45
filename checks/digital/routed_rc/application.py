# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pinned KLayout measurements for the routed-layout check."""

from dataclasses import replace
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from generators.digital.rcx.native import resistance
from generators.pex import corners, extract, layout_rc, spice_writer


def _box(db, rect):
    return db.Polygon(db.Box(*rect))


def _flat(db, item, kit, tech):
    bindings = item['bindings']
    geo, _, _, rectangles = spice_writer.read_layout(item['gds'], tech, kit)
    nets = layout_rc.named_regions(geo, bindings['nets'], tech)
    ports = layout_rc.wire_ports(bindings)
    request = spice_writer.field_request(nets, tech, bindings['substrate'], kit, rectangles)
    pins = {name: {p.key: [(p.layer, _box(db, p.rect))] for p in items} for name, items in ports.items()}
    result = dict(field_request=request, corners={})
    for selector in ('low', 'typ', 'high'):
        selected = corners.load_corner(selector, kit_root=kit)
        scaled = layout_rc.scaled_technology(tech, selected)
        result['corners'][selector] = {name: resistance(db, masks, pins[name], (), scaled)
                                       for name, masks in nets.items()}
    high = corners.load_corner('high', kit_root=kit)
    doubled = replace(high, via_r_per_cut_multiplier=high.via_r_per_cut_multiplier**2)
    scaled = layout_rc.scaled_technology(tech, doubled)
    result['double_cut'] = {name: resistance(db, masks, pins[name], (), scaled)
                            for name, masks in nets.items()}
    return result


def _read_coupon(db, item, tech):
    layout = db.Layout()
    layout.read(item['path'])
    top, = layout.top_cells()
    masks = {}
    for instance in top.each_inst():
        geo = {}
        cell = instance.cell
        for name, row in tech['layers'].items():
            index = layout.find_layer(*row['gds'])
            if index is not None and not cell.shapes(index).is_empty():
                geo[name] = db.Region(cell.shapes(index)).merged()
        masks[cell.name] = geo
    return masks


def _scale(stack, tech, corner):
    """Independently derive sheet and cut-area corner inputs."""
    rows = {row['layer']: row for row in stack['rows']}
    layers = {}
    for layer, info in tech['layers'].items():
        row = rows[layer]
        if info['type'] == 'via':
            source = row['res_per_cut_ohm']['value'] * (row['via_size_nm']['value'] / 1000)**2
            factor = corner.via_r_per_cut_multiplier
        else:
            source = row['sheet_res_ohm_sq']['value']
            factor = corner.metal_sheet_r_multiplier
        layers[layer] = dict(info, resistance=source * float(factor))
    return dict(tech, layers=layers)


def _coupon(db, item, kit, tech, table):
    masks = _read_coupon(db, item, tech)
    ports = {name: {pin: [(layer, _box(db, box)) for layer, *box in items]
                   for pin, items in endpoints.items()} for name, endpoints in item['ports'].items()}
    if not ports:
        return {}
    result = {}
    for selector in ('low', 'typ', 'high'):
        corner = corners.load_corner(selector, kit_root=kit)
        scaled = _scale(table, tech, corner)
        vertices = item['vertices']
        result[selector] = {}
        for name, endpoints in ports.items():
            first, second = tuple(endpoints.values())
            oracle = extract.net_resistance(masks[name], [first[0], second[0]], scaled)
            network = resistance(db, masks[name], endpoints, vertices.get(name, ()), scaled)
            row = dict(native_two_port_ohm=oracle, adapter=network)
            if Path(item['path']).stem.endswith('_cut'):
                # Measure the cuts alone with equipotential terminal plates.
                # The full-sheet case above retains the enclosure spreading R.
                stripped = {layer: dict(info, resistance=0.) if info['type'] == 'conductor' else info
                            for layer, info in scaled['layers'].items()}
                row['cut_only_ohm'] = extract.net_resistance(
                    masks[name], [first[0], second[0]], dict(scaled, layers=stripped))
            result[selector][name] = row
    return result


def run(request):
    import pya
    extract.application_version(pya.Application.instance().version())
    job = json.loads(Path(request).read_text())
    kit = Path(job['kit'])
    table = json.loads((kit/'libs.tech/pex/rules.json').read_text())
    tech = extract.technology(table)
    output = dict(
        flat={key: _flat(pya, value, kit, layout_rc.scaled_technology(
            tech, corners.load_corner('typ', kit_root=kit))) for key, value in job['flat'].items()},
        coupons={Path(item['path']).stem: _coupon(pya, item, kit, tech, table)
                 for item in job['coupons']})
    Path(job['result']).write_text(json.dumps(output, allow_nan=False))


if 'request' in globals():
    run(request)
