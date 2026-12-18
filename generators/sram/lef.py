# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate a fixed SRAM abstract from the selected master's GDS."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from generators.digital.stdcells.junction import decimal
from generators.digital.stdcells.lef import antenna_lines, cdl_antenna_areas, difference, mos_antenna_areas
from generators.klayout.release import kit_version
from generators.pcells.tapvia import Inputs, ROOT
from generators.sram.contract import load_contract

if TYPE_CHECKING:
    import klayout.db as db


@dataclass(frozen=True)
class MacroLayout:
    outline: db.Box
    markers: dict[str, tuple[db.Box, ...]]
    conductors: dict[str, dict[str, db.Region]]
    occupied: dict[str, db.Region]


def _bounds(box):
    return box.left, box.bottom, box.right, box.top


def rectangle_line(bounds, units):
    coordinates = (decimal(Fraction(value, units)) for value in bounds)
    return '      RECT ' + ' '.join(coordinates) + ' ;'


def _top_shapes(layout, cell, layer, purpose):
    index = layout.find_layer(layer['gds_layer'], layer['purposes'][purpose])
    return () if index is None else cell.shapes(index).each()


def _region(layout, cell, layer, purpose):
    import klayout.db as db

    region = db.Region()
    index = layout.find_layer(layer['gds_layer'], layer['purposes'][purpose])
    if index is not None:
        region.insert(cell.begin_shapes_rec(index))
    return region.merged()


def metal_vias(stack):
    return [(lower['layer'], cut['via_layer'], upper['layer'])
            for lower, cut, upper in zip(stack, stack[1:], stack[2:])
            if lower.get('layer', '').startswith('metal') and upper.get('layer', '').startswith('metal')]


def extract_wiring(name, dbu, layers, vias):
    """Extract metal components through the stack. The extractor owns its regions."""
    import klayout.db as db

    extractor = db.LayoutToNetlist(name, dbu)
    for layer, region in layers.items():
        extractor.register(region, layer)
        extractor.connect(region)
    for lower, cut, upper in vias:
        if cut in layers:
            for metal in (lower, upper):
                if metal in layers:
                    extractor.connect(layers[metal], layers[cut])
    extractor.extract_netlist()
    extractor.check_extraction_errors()
    return extractor


def _metal_nets(layout, cell, metal, vias, drawing, contract, inputs):
    import klayout.db as db

    # Keep the drawing for obstruction generation after extraction.
    layers = {name: region.dup() for name, region in drawing.items()}
    extractor = extract_wiring(cell.name, layout.dbu, layers, vias)
    labelled, owners = {}, {}
    expected = set(contract.terminals)
    for name in metal:
        for shape in _top_shapes(layout, cell, inputs.layers[name], 'label'):
            if not shape.is_text():
                raise ValueError(f'GDS {name}: expected text on label purpose')
            text = shape.text
            pin = text.string
            if pin not in expected:
                continue
            if pin in labelled:
                raise ValueError(f'GDS {pin}: duplicate metal label')
            net = extractor.probe_net(layers[name], db.Point(text.x, text.y))
            if net is None:
                raise ValueError(f'GDS {pin}: label is off its {name} conductor')
            if net.cluster_id in owners:
                raise ValueError(f'GDS {pin}: conductor also carries {owners[net.cluster_id]}')
            labelled[pin] = net
            owners[net.cluster_id] = pin
    missing = expected - labelled.keys()
    if missing:
        raise ValueError(f'GDS missing metal label for {", ".join(sorted(missing))}')

    return {
        pin: {layer: extractor.shapes_of_net(net, layers[layer]).merged()
              for layer in metal}
        for pin, net in labelled.items()
    }


def read_layout(path, *, outline_layer, contract, inputs):
    """Read GDS geometry in integer DBU.

    The handoff supplies the GDS (layer, datatype) of a top-level outline box.
    Top-level port markers use the metal pin purposes. Routed geometry may
    be hierarchical, while external label and marker ownership stays at top.
    """
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    tops = layout.top_cells()
    if len(tops) != 1 or tops[0].name != contract.data['master']:
        raise ValueError(f'GDS must have one top cell named {contract.data["master"]}')
    cell = tops[0]
    if Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm:
        raise ValueError('GDS database unit differs from the technology')

    index = layout.find_layer(*outline_layer)
    outlines = [] if index is None else list(cell.shapes(index).each())
    if len(outlines) != 1 or not outlines[0].is_box() or outlines[0].box.area() <= 0:
        raise ValueError('GDS requires one nonempty rectangular top-level outline')
    outline = outlines[0].box

    stack = inputs.stack
    metal = [row['layer'] for row in stack if row.get('layer', '').startswith('metal')]
    vias = metal_vias(stack)
    drawing = {name: _region(layout, cell, inputs.layers[name], 'drawing')
               for name in [*metal, *(cut for _, cut, _ in vias)]}
    conductors = _metal_nets(layout, cell, metal, vias, drawing, contract, inputs)

    markers = {}
    occupied = dict(drawing)
    boundary = db.Region(outline)
    for layer in metal:
        spec = inputs.layers[layer]
        shapes = []
        for shape in _top_shapes(layout, cell, spec, 'pin'):
            if not shape.is_box() or shape.box.area() <= 0:
                raise ValueError(f'GDS {layer}: expected a nonempty pin rectangle')
            shapes.append(shape.box)
        if shapes:
            markers[layer] = tuple(shapes)
        if 'fill' in spec['purposes']:
            occupied[layer] = drawing[layer] | _region(layout, cell, spec, 'fill')
    for layer, region in occupied.items():
        if not (region - boundary).is_empty():
            raise ValueError(f'GDS {layer}: occupied geometry extends outside the outline')
    return MacroLayout(outline, markers, conductors, occupied)


def _accesses(physical, contract):
    import klayout.db as db

    pins = defaultdict(lambda: defaultdict(list))
    for layer, markers in physical.markers.items():
        for marker in markers:
            area = db.Region(marker)
            owners = [pin for pin, conductor in physical.conductors.items()
                      if (area - conductor[layer]).is_empty()]
            if len(owners) != 1:
                raise ValueError(f'GDS {layer}: pin rectangle {marker} is off its labelled conductor')
            pins[owners[0]][layer].append(_bounds(marker))
    missing = set(contract.terminals) - pins.keys()
    if missing:
        raise ValueError(f'GDS missing access rectangle for {", ".join(sorted(missing))}')
    return pins


def _maximal_bands(polygon, min_length):
    """Find horizontal rectangles that cannot grow within an orthogonal polygon."""
    import klayout.db as db

    levels = sorted({edge.p1.y for edge in polygon.each_edge()})
    bounds = polygon.bbox()
    metal = db.Region(polygon)
    slabs = []
    for bottom, top in zip(levels, levels[1:]):
        slab = metal & db.Region(db.Box(bounds.left, bottom, bounds.right, top))
        slabs.append([(box.left, box.right) for piece in slab.each()
                      if (box := piece.bbox()).width() >= min_length])
    slabs.append([])

    for start, slab in enumerate(slabs[:-1]):
        intervals = slab
        below = slabs[start-1] if start else ()
        for end in range(start + 1, len(slabs)):
            # Intersect the available length across every slab in the band.
            continuing = [(max(left, a), min(right, b)) for left, right in intervals
                          for a, b in slabs[end] if min(right, b) - max(left, a) >= min_length]
            for left, right in intervals:
                if (left, right) not in continuing and not any(
                        a <= left and right <= b for a, b in below):
                    yield db.Box(left, levels[start], right, levels[end])
            intervals = continuing
            if not intervals:
                break


def _parallel_runs(occupied, exposed, tiers):
    """Keep the spacing width of a drawn band even at branches and access cuts."""
    import klayout.db as db

    if not tiers:
        return
    for polygon in occupied.each():
        for transform in (db.Trans(), db.Trans.M45):
            oriented = polygon.transformed(transform)
            limit = oriented.bbox()
            lengths = [length for width, length in tiers
                       if min(limit.width(), limit.height()) > width and limit.width() >= length]
            if not lengths:
                continue
            mask = exposed.transformed(transform)
            for band in _maximal_bands(oriented, min(lengths)):
                width = min(band.width(), band.height())
                lengths = [run for threshold, run in tiers if width > threshold and band.width() >= run]
                if not lengths:
                    continue
                available = db.Region(band) - mask
                if available.area() == band.area():
                    yield width, _bounds(band.transformed(transform))
                    continue
                for piece in available.each():
                    for clipped in _maximal_bands(piece, min(lengths)):
                        yield width, _bounds(clipped.transformed(transform))


def _preserve_runs(layer, occupied, exposed, groups, inputs):
    import klayout.db as db

    tiers = [(rule['conditions']['width_gt_nm'] / inputs.dbu_nm,
              rule['conditions']['length_gt_nm'] / inputs.dbu_nm)
             for rule in inputs.rules if rule['kind'] == 'wide_space' and layer in rule['layers']]
    if not tiers:
        return groups
    widths = {box: width for width, boxes in groups for box in boxes if width is not None}
    candidates = _parallel_runs(occupied, db.Region([db.Box(*box) for box in exposed]), tiers)
    for width, box in sorted(set(candidates), reverse=True):
        left, bottom, right, top = box
        if not any(value >= width and a <= left and b <= bottom and right <= c and top <= d
                   for (a, b, c, d), value in widths.items()):
            widths[box] = width

    # Keep the original partition where it already carries enough spacing.
    # A new run can overlap other rectangles, but each rectangle has one rule width.
    updated = defaultdict(list)
    for box, width in widths.items():
        updated[width].append(box)
    plain = [box for width, boxes in groups if width is None for box in boxes if box not in widths]
    return [(width, sorted(updated[width])) for width in sorted(updated, reverse=True)] + (
        [(None, plain)] if plain else [])


def _obstruction_groups(layer, occupied, exposed, inputs, *, preserve_runs=False):
    """Preserve drawn wire widths before clipping access windows or slicing bends."""
    import klayout.db as db

    if not occupied.non_rectilinear().is_empty():
        raise ValueError(f'GDS {layer}: nonorthogonal obstruction geometry')
    remaining = occupied.merged()
    wide = defaultdict(db.Region)
    if layer.startswith('metal'):
        nominal = inputs.value('width', layer)
        # A horizontal slice can split a vertical rail at each side branch,
        # and vice versa. Keep the widest drawn section covering each point.
        for direction in (db.Polygon.TD_htrapezoids, db.Polygon.TD_vtrapezoids):
            for piece in remaining.decompose_trapezoids_to_region(direction).each():
                box = piece.bbox()
                width = min(box.width(), box.height())
                if width > nominal:
                    wide[width].insert(box)
    groups = []
    for width in [*sorted(wide, reverse=True), None]:
        region = remaining if width is None else remaining & wide[width]
        if width is not None:
            remaining = remaining - region
        rectangles = [_bounds(p.bbox()) for p in region.decompose_trapezoids_to_region().each()]
        blocked = difference(rectangles, exposed)
        if blocked:
            groups.append((width, sorted(blocked)))
    yield from (_preserve_runs(layer, occupied.merged(), exposed, groups, inputs)
                if preserve_runs else groups)


def pin_antenna_areas(contract, cdl, selected, *, root=ROOT, definitions=None):
    if selected < (6, 0):
        return {}
    signal_pins = [pin for port in contract.data['ports_in_order']
                   if port['role'] not in ('primary_power', 'primary_ground')
                   for pin in contract.port_bits[port['name']]]
    master = contract.data['master']
    if definitions is None:
        return cdl_antenna_areas(cdl, master, signal_pins, root=root)
    from generators.sram.install import _bound_mos_cards, _cdl_number

    return mos_antenna_areas(_bound_mos_cards(definitions, master), signal_pins, _cdl_number)


def generate(gds_path, *, outline_layer, contract=None, cdl=None, selected=None):
    """Return a one-macro LEF in its drawn orientation (DEF N)."""
    contract = load_contract() if contract is None else contract
    inputs = Inputs()
    physical = read_layout(gds_path, outline_layer=outline_layer, contract=contract, inputs=inputs)
    pins = _accesses(physical, contract)
    selected = kit_version() if selected is None else selected
    if selected >= (6, 0) and cdl is None:
        from generators.sram.core.schematic import render

        cdl = render(contract)
    areas = pin_antenna_areas(contract, cdl, selected)
    uses = {'primary_power': 'POWER', 'primary_ground': 'GROUND'}
    units = 1000 / inputs.dbu_nm
    if units.denominator != 1:
        raise ValueError('Technology database unit cannot be represented in LEF')
    units = int(units)

    def um(dbu):
        return decimal(Fraction(dbu, units))

    def rect(bounds):
        return rectangle_line(bounds, units)

    name = contract.data['master']
    outline = physical.outline
    # The LEF placement origin shifts GDS coordinates to the lower-left.
    out = ['# Project-generated predictive SRAM abstract.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', f'  DATABASE MICRONS {units} ;', 'END UNITS',
           f'MACRO {name}', '  CLASS BLOCK ;',
           f'  ORIGIN {um(-outline.left)} {um(-outline.bottom)} ;',
           f'  SIZE {um(outline.width())} BY {um(outline.height())} ;']
    exposed = defaultdict(list)
    for port in contract.data['ports_in_order']:
        for pin in contract.port_bits[port['name']]:
            out += [f'  PIN {pin}', f'    DIRECTION {port["direction"].upper()} ;',
                    f'    USE {uses.get(port["role"], "SIGNAL")} ;']
            if pin in areas:
                out += antenna_lines(areas[pin], next(iter(pins[pin])))
            out.append('    PORT')
            for layer, boxes in pins[pin].items():
                out += [f'      LAYER {layer} ;', *map(rect, sorted(set(boxes)))]
                exposed[layer].extend(boxes)
            out += ['    END', f'  END {pin}']

    # As with the IO views, obstruct drawn routing outside the exported
    # access windows. Keep the established partition where it preserves spacing.
    obstructions = []
    for layer, occupied in physical.occupied.items():
        for width, boxes in _obstruction_groups(layer, occupied, exposed[layer], inputs,
                                                preserve_runs=True):
            rule = '' if width is None else f' DESIGNRULEWIDTH {um(width)}'
            obstructions += [f'    LAYER {layer}{rule} ;', *map(rect, boxes)]
    if obstructions:
        out += ['  OBS', *obstructions, '  END']
    return '\n'.join([*out, f'END {name}', 'END LIBRARY', ''])
