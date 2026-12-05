# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Saved Manhattan coupons. Dimensions are project test choices on the kit grid."""

from dataclasses import dataclass
from pathlib import Path

from klayout import db

from generators.digital.rcx.geometry import Net, Route

LAYERS = ('metal1', 'metal2', 'metal3', 'metal4')
CUTS = ('via1', 'via2', 'via3')
RESISTANCE_DELTA_BAND = 0.01
PLATE_AREA_BAND = 1e-9
# The broad-overlap coupons have no nearby same-layer neighbour. Their plate
# comparison allows the open-edge fringe on those plates.
BROAD_PLATE_TOTAL_BAND = 0.10


@dataclass(frozen=True)
class Coupon:
    path: Path
    ports: dict
    vertices: dict


def saved(work, tech, name, nets, ports=None, vertices=None):
    """Write labelled child cells for explicit conductor ownership in the coupon."""
    layout = db.Layout()
    layout.dbu = tech['dbu_nm'] / 1000
    top = layout.create_cell(name)
    for net, rects in sorted(nets.items()):
        child = layout.create_cell(net)
        for layer, *rect in rects:
            child.shapes(layout.layer(*tech['layers'][layer]['gds'])).insert(db.Box(*rect))
        top.insert(db.CellInstArray(child.cell_index(), db.Trans()))
    path = work / (name + '.gds')
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)
    return Coupon(path, ports or {}, vertices or {})


def reopen(coupon, tech):
    layout = db.Layout()
    layout.read(str(coupon.path))
    if (layout.dbu != tech['dbu_nm'] / 1000 or len(layout.top_cells()) != 1
            or layout.top_cell().name != coupon.path.stem):
        raise ValueError('Coupon layout identity differs')
    regions = {}
    for instance in layout.top_cell().each_inst():
        cell = instance.cell
        if instance.trans != db.Trans() or cell.name in regions:
            raise ValueError('Unexpected coupon ownership')
        masks = {}
        for name, row in tech['layers'].items():
            index = layout.find_layer(*row['gds'])
            if index is not None and not cell.shapes(index).is_empty():
                masks[name] = db.Region(cell.shapes(index)).merged()
        regions[cell.name] = masks
    return regions


def bounds(tech, layer):
    row = tech['layers'][layer]
    return int(row['min_width_nm'] / tech['dbu_nm'])


def straight(work, tech, layer, length_nm):
    width = bounds(tech, layer)
    length = int(length_nm / tech['dbu_nm'])
    end = int(tech['grid_nm'] / tech['dbu_nm'])
    shapes = {'A': [(layer, 0, 0, length, width)]}
    ports = {'A': {'left': [(layer, 0, 0, end, width)],
                   'right': [(layer, length - end, 0, length, width)]}}
    return saved(work, tech, f'{layer}_lead_{length_nm}', shapes, ports,
                 {'A': [(layer, length // 2, width // 2)]})


def cut_array(work, tech, cut, count):
    info = tech['layers'][cut]
    layers = info['bottom'], info['top']
    width = bounds(tech, cut)
    # Two minimum-size cuts with two cut-widths of spacing. Both port plates
    # are identical across the one-cut and two-cut drawings.
    pad = (0, 0, 5 * width, 3 * width)
    masks = [(layer, *pad) for layer in layers]
    for i in range(count):
        x = (1 + 3 * i) * width
        masks.append((cut, x, width, x + width, 2 * width))
    ports = {'A': {pin: [(layer, *pad)] for pin, layer in zip(('left', 'right'), layers)}}
    return saved(work, tech, f'{cut}_{count}_cut', {'A': masks}, ports)


def stack(work, tech, top):
    layers = LAYERS[:LAYERS.index(top) + 1]
    cuts = CUTS[:len(layers) - 1]
    half = 4 * max(bounds(tech, via) for via in cuts)
    masks = [(layer, -half, -half, half, half) for layer in layers]
    for via in cuts:
        radius = bounds(tech, via) // 2
        masks.append((via, -radius, -radius, radius, radius))
    port_boxes = {'left': [masks[0]], 'right': [masks[len(layers) - 1]]}
    return saved(work, tech, f'longest_transition_{top}', {'A': masks}, {'A': port_boxes})


def plates(work, tech, upper, lower, shield=None):
    width = 128 * bounds(tech, upper)
    length = max(3 * width, int(60_000 / tech['dbu_nm']))
    shape = (0, 0, length, width)
    nets = {'A': [(lower, *shape)], 'B': [(upper, *shape)]}
    if shield is not None:
        margin = 16 * bounds(tech, shield)
        nets['VSS'] = [(shield, -margin, -margin, length + margin, width + margin)]
    tail = f'_with_{shield}' if shield else ''
    coupon = saved(work, tech, f'{lower}_{upper}_plates{tail}', nets)
    return coupon, width * length * (tech['dbu_nm'] * 1e-9)**2


def two_spans(work, tech):
    unit = int(1000 / tech['dbu_nm'])
    m2, m3 = 'metal2', 'metal3'
    width = 4 * max(bounds(tech, m2), bounds(tech, m3))
    left, right, high = -40 * unit, 110 * unit, 18 * unit
    first, second = (0, 30 * unit), (60 * unit, 70 * unit)
    ends = (first[0], second[1])
    # The upper horseshoe overlaps the long lower wire twice. The
    # continuations leave the overlap in y and join far from both spans.
    masks = {'A': [(m2, left, 0, right, width)],
             'B': [(m3, a, 0, b, width) for a, b in (first, second)] +
                  [(m3, ends[0], 0, ends[0]+width, high+width),
                   (m3, ends[1]-width, 0, ends[1], high+width),
                   (m3, ends[0], high, ends[1], high+width)]}
    port_width = int(tech['grid_nm'] / tech['dbu_nm'])
    ports = {'A': {'A_left': [(m2, left, 0, left+port_width, width)],
                   'A_right': [(m2, right-port_width, 0, right, width)]},
             'B': {'B_left': [(m3, ends[0], high, ends[0]+port_width, high+width)],
                   'B_right': [(m3, ends[1]-port_width, high, ends[1], high+width)]}}
    sites = {net: [(layer, (a+b)//2, width//2) for a, b in (first, second)]
             for net, layer in (('A', m2), ('B', m3))}
    return saved(work, tech, 'two_overlap_spans', masks, ports, sites)


def parallel(work, tech, shielded):
    layer = 'metal2'
    width = bounds(tech, layer)
    length = int(15_000 / tech['dbu_nm'])
    masks = {'A': [(layer, 0, 0, length, width)],
             'B': [(layer, 0, 4*width, length, 5*width)]}
    if shielded:
        masks['VSS'] = [(layer, 0, 2*width, length, 3*width)]
    return saved(work, tech, 'side_shielded' if shielded else 'side_unshielded', masks)


def fault_fixture(work, tech):
    """One via per bus sink, with two independent logical bit assignments."""
    m1, m2, cut = 'metal1', 'metal2', 'via1'
    width = 4 * bounds(tech, cut)
    cut_width = bounds(tech, cut)
    nets, masks = {}, {}
    for bit in range(2):
        y = bit * 3 * width
        name = f'q[{bit}]'
        cuts = (cut, width, y + cut_width, width + cut_width, y + 2 * cut_width)
        wire = (m2, 0, y, 2 * width, y + width)
        sink = (m1, width - cut_width, y, 2 * width, y + width)
        port = (m2, 0, y, cut_width, y + width)
        masks[name] = [wire, sink, cuts]
        nets[name] = Net('signal', {
            name: ('I', [port]), f'macro/D[{bit}]': ('I', [sink])})
    return Route('bus_contacts', int(1000 / tech['dbu_nm']), {'macro': ('TEST', 'R' + '0', 0, 0)}, nets), masks
