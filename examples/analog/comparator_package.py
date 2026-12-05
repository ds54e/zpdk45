# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build the comparator GDS, router LEF, CDL and SPICE from the shared design."""
import argparse
from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from examples.analog import schematic
from examples.analog.layout import build as layout_builder
from examples.analog.sim import netlist
from generators.digital.stdcells.junction import decimal
from generators.digital.techlef.generate import generate as technology_lef
from generators.klayout import netlist_ref, release
from generators.pcells.tapvia import Inputs
from generators.sram.lef import (_bounds, _obstruction_groups, _region, _top_shapes,
                                extract_wiring, metal_vias, rectangle_line)

if TYPE_CHECKING:
    import klayout.db as db

PORT_ROLES = {
    'VDD': ('INOUT', 'POWER'), 'VSS': ('INOUT', 'GROUND'),
    'VRAMP': ('INPUT', 'SIGNAL'), 'VIN': ('INPUT', 'SIGNAL'),
    'IBIAS': ('INPUT', 'SIGNAL'), 'CMP': ('OUTPUT', 'SIGNAL'),
}
ACCESS_LAYER, CUT_LAYER, ESCAPE_LAYER = 'metal2', 'via2', 'metal3'
ORIENTATIONS = ('N',)
LIBRARIES = Path('libs.tech/ngspice')
INSTALLED_SPICE = Path('examples/analog/netlist/comparator.spice')
VIEWS = {kind: f'comparator.{kind}' for kind in ('gds', 'lef', 'cdl', 'spice')}


def units_per_micron(inputs):
    units = 1000 / inputs.dbu_nm
    if units.denominator != 1:
        raise ValueError('Technology database unit cannot be represented in LEF')
    return int(units)


def port_roles(design):
    pins = design['pins']
    if len(pins) != len(set(pins)):
        raise ValueError('Duplicate comparator port')
    if set(pins) != PORT_ROLES.keys():
        raise ValueError('Unexpected comparator terminals')
    return {pin: PORT_ROLES[pin] for pin in pins}


@dataclass(frozen=True)
class Access:
    pitch: tuple[int, int]
    via: dict[str, tuple[int, int, int, int]]
    space: dict[str, int]

    @classmethod
    def for_kit(cls, inputs):
        # Use the actual via offered to the router, including both metal enclosures.
        tech = technology_lef(inputs.root/'tech')
        name = CUT_LAYER.upper() + '_H'
        block = re.search(rf'(?ms)^VIA {name}\n(.*?)^END {name}$', tech)
        if block is None:
            raise ValueError(f'Missing technology LEF via {name}')
        units = units_per_micron(inputs)
        via = {}
        for layer, rect in re.findall(r'LAYER (\w+) ;\s+RECT ([^;]+);', block[1]):
            coords = tuple(Fraction(token) * units for token in rect.split())
            if len(coords) != 4 or any(c % inputs.grid for c in coords):
                raise ValueError(f'Technology LEF {name}: off-grid via')
            via[layer] = tuple(map(int, coords))
        if via.keys() != {ACCESS_LAYER, CUT_LAYER, ESCAPE_LAYER}:
            raise ValueError(f'Technology LEF {name}: incomplete via')
        space = {layer: int(inputs.value('space', layer)) for layer in via}

        def track_pitch(layer, direction):
            routing = re.search(rf'(?ms)^LAYER {layer}\n(.*?)^END {layer}$', tech)
            if routing is None or f'  DIRECTION {direction} ;\n' not in routing[1]:
                raise ValueError(f'Technology LEF {layer}: expected {direction} routing')
            match = re.search(r'(?m)^  PITCH (\S+) ;$', routing[1])
            pitch = Fraction(match[1]) * units if match else 0
            if pitch <= 0 or pitch % inputs.grid:
                raise ValueError(f'Technology LEF {layer}: missing or off-grid pitch')
            return int(pitch)

        return cls((track_pitch(ACCESS_LAYER, 'VERTICAL'),
                    track_pitch(ESCAPE_LAYER, 'HORIZONTAL')), via, space)

    def window(self, outline, pin, inputs):
        """Cover the original bus edge and the nearby track intersection."""
        px, py = pin
        pitch_x, pitch_y = self.pitch
        left, bottom, right, top = self.via[ACCESS_LAYER]
        # The track phases are measured from the placement boundary. Keep the
        # cut and both enclosures inside the outline, including at the bottom bus.
        x = outline.left + pitch_x
        min_y = -min(coords[1] for coords in self.via.values())
        track = (py - outline.bottom + pitch_y // 2) // pitch_y
        y = outline.bottom + max(track, -(-min_y // pitch_y)) * pitch_y
        # The original text is one manufacturing grid above the bottom of
        # its minimum-width bus. The window contains that full bus cross
        # section and leaves room at the right of the via for normal spacing.
        bus_bottom = py - int(inputs.grid)
        bus_top = bus_bottom + int(max(inputs.value('width', layer)
                                      for layer in ('metal1', ACCESS_LAYER)))
        if px < outline.left or x + left < outline.left:
            raise ValueError('No legal via/track landing at west edge')
        return (outline.left, min(bus_bottom, y + bottom),
                x + right + self.space[ACCESS_LAYER], max(bus_top, y + top))


def draw(design, path, inputs, access):
    """Add only the metal2 landings to the existing flat comparator layout."""
    import klayout.db as db

    source = layout_builder.build(design, inputs.root)
    outline = db.Box()
    for shape in source.rectangles:
        outline += db.Box(shape.x1, shape.y1, shape.x2, shape.y2)
    landings = tuple(inputs.rectangle(ACCESS_LAYER, access.window(outline, (x, y), inputs))
                     for _, _, _, x, y in source.pins)
    layout_builder.write_gds(replace(source, rectangles=source.rectangles + landings), path, inputs.root)


@dataclass(frozen=True)
class Physical:
    outline: 'db.Box'
    points: dict[str, 'db.Point']
    conductors: dict[str, 'db.Region']
    occupied: dict[str, 'db.Region']


def read_gds(path, design, inputs):
    """Recover text ownership with the metal/via stack and the full drawn outline."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    if Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm:
        raise ValueError('GDS database unit differs from the technology')
    master = netlist.circuit_name(design['name'])
    tops = layout.top_cells()
    if len(tops) != 1 or tops[0].name != master or not tops[0].is_leaf():
        raise ValueError(f'GDS requires one flat top named {master}')
    cell = tops[0]
    metal = [row['layer'] for row in inputs.stack if row.get('layer', '').startswith('metal')]
    vias = metal_vias(inputs.stack)
    drawings = {layer: _region(layout, cell, inputs.layers[layer], 'drawing')
                for layer in [*metal, *(cut for _, cut, _ in vias)]}
    outline = db.Box()
    for spec in inputs.layers.values():
        for purpose in ('drawing', 'fill'):
            if purpose in spec['purposes']:
                outline += _region(layout, cell, spec, purpose).bbox()
    if outline.empty() or any(edge % inputs.grid for edge in _bounds(outline)):
        raise ValueError('GDS requires a nonempty on-grid drawing outline')

    layers = {name: region.dup() for name, region in drawings.items()}
    extractor = extract_wiring(master, layout.dbu, layers, vias)

    def texts(purpose, expected):
        points, nets = {}, {}
        for layer in metal:
            for shape in _top_shapes(layout, cell, inputs.layers[layer], purpose):
                if layer != ACCESS_LAYER or not shape.is_text():
                    raise ValueError(f'GDS {purpose}: expected {ACCESS_LAYER} text')
                text = shape.text
                name, point = text.string, db.Point(text.x, text.y)
                if name in points:
                    raise ValueError(f'GDS {name}: duplicate {purpose} text')
                net = extractor.probe_net(layers[layer], point)
                # The extractor probes a small area around the point. Require
                # the text coordinate itself to belong to the returned net.
                if net is None or not any(polygon.inside(point) for polygon in
                                          extractor.shapes_of_net(net, layers[layer]).each()):
                    raise ValueError(f'GDS {name}: {purpose} text is off its conductor')
                points[name], nets[name] = point, net
        if points.keys() != set(expected):
            raise ValueError(f'GDS {purpose} names differ from the design')
        return points, nets

    _, labels = texts('label', design['nets'])
    if len({net.cluster_id for net in labels.values()}) != len(labels):
        raise ValueError('GDS distinct net labels are shorted through routing')
    points, pins = texts('pin', design['pins'])
    for name, net in pins.items():
        if net.cluster_id != labels[name].cluster_id:
            raise ValueError(f'GDS {name}: pin text is on the wrong labelled net')
        if not any(not extractor.shapes_of_net(net, layers[cut]).is_empty()
                   for _, cut, _ in vias):
            raise ValueError(f'GDS {name}: no via connects the pin conductor')
    conductors = {name: extractor.shapes_of_net(net, layers[ACCESS_LAYER]).merged()
                  for name, net in pins.items()}
    occupied = dict(drawings)
    for layer in metal:
        spec = inputs.layers[layer]
        if 'fill' in spec['purposes']:
            occupied[layer] |= _region(layout, cell, spec, 'fill')
    return Physical(outline, points, conductors, occupied)


def maximal_rectangles(region):
    """Yield the largest rectangles that fit inside merged Manhattan polygons."""
    for polygon in region.each():
        vertical = [(edge.p1.x, *sorted((edge.p1.y, edge.p2.y)))
                    for edge in polygon.each_edge() if edge.p1.x == edge.p2.x]
        levels = sorted({y for _, low, high in vertical for y in (low, high)})
        slabs = []
        for bottom, top in zip(levels, levels[1:]):
            # The crossings alternate between entering and leaving metal,
            # including when the scan passes through a hole.
            crossings = sorted(x for x, low, high in vertical if low <= bottom and top <= high)
            slabs.append((bottom, top, list(zip(crossings[::2], crossings[1::2], strict=True))))
        for index, (bottom, _, intervals) in enumerate(slabs):
            # Intersect x intervals over every contiguous run of horizontal
            # slabs. This recovers rectangles missed by either single-axis
            # tiling where a narrow wire continues past a widened section.
            below = slabs[index - 1][2] if index else []
            for end in range(index, len(slabs)):
                _, top, spans = slabs[end]
                if end != index:
                    intervals = [(max(left, x1), min(right, x2))
                                 for left, right in intervals for x1, x2 in spans
                                 if max(left, x1) < min(right, x2)]
                if not intervals:
                    break
                above = slabs[end + 1][2] if end + 1 < len(slabs) else []
                for left, right in intervals:
                    if not any(x1 <= left and right <= x2 for x1, x2 in below + above):
                        yield left, bottom, right, top


def obstruction_groups(layer, occupied, exposed, inputs):
    """Preserve wide-metal width and parallel run length when writing OBS."""
    import klayout.db as db

    if not layer.startswith('metal'):
        yield from _obstruction_groups(layer, occupied, exposed, inputs)
        return
    if not occupied.non_rectilinear().is_empty():
        raise ValueError(f'GDS {layer}: nonorthogonal obstruction geometry')
    nominal = inputs.value('width', layer)
    metal = occupied.merged()
    ports = db.Region([db.Box(*box) for box in exposed])
    wide = defaultdict(set)
    for bounds in maximal_rectangles(metal):
        box = db.Box(*bounds)
        width = min(box.width(), box.height())
        if width > nominal:
            # Keep each wide rectangle intact up to the PORTs. Where wide
            # rectangles overlap, both edges can matter to router spacing.
            wide[width].update(maximal_rectangles((db.Region(box) - ports).merged()))

    drawn = set()
    for width in sorted(wide, reverse=True):
        blocked = wide[width] - drawn
        if blocked:
            yield width, sorted(blocked)
            drawn.update(blocked)

    remaining = metal - ports - db.Region([db.Box(*box) for box in sorted(drawn)])
    rectangles = [_bounds(p.bbox()) for p in remaining.decompose_trapezoids_to_region().each()]
    if rectangles:
        yield None, sorted(rectangles)


def render_lef(master, roles, physical, inputs, access):
    import klayout.db as db

    units = units_per_micron(inputs)

    def um(value):
        return decimal(Fraction(value, units))

    outline = physical.outline
    # LEF geometry stays in GDS coordinates. ORIGIN shifts it when placed.
    rows = ['# Generated comparator abstract.', 'VERSION 5.8 ;',
            'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;', 'UNITS',
            f'  DATABASE MICRONS {units} ;', 'END UNITS', f'MACRO {master}',
            '  CLASS BLOCK ;', f'  ORIGIN {um(-outline.left)} {um(-outline.bottom)} ;',
            f'  SIZE {um(outline.width())} BY {um(outline.height())} ;']
    exposed = defaultdict(list)
    for pin, (direction, use) in roles.items():
        point = physical.points[pin]
        bounds = access.window(outline, (point.x, point.y), inputs)
        box = db.Box(*bounds)
        if not box.contains(point) or not (db.Region(box) - physical.conductors[pin]).is_empty():
            raise ValueError(f'GDS {pin}: access window is off its labelled conductor')
        exposed[ACCESS_LAYER].append(bounds)
        rows.extend([f'  PIN {pin}', f'    DIRECTION {direction} ;', f'    USE {use} ;',
                     '    PORT', f'      LAYER {ACCESS_LAYER} ;', rectangle_line(bounds, units),
                     '    END', f'  END {pin}'])
    rows.append('  OBS')
    for layer, occupied in physical.occupied.items():
        for width, boxes in obstruction_groups(layer, occupied, exposed[layer], inputs):
            rule = '' if width is None else f' DESIGNRULEWIDTH {um(width)}'
            rows.extend([f'    LAYER {layer}{rule} ;', *(rectangle_line(box, units) for box in boxes)])
    return '\n'.join([*rows, '  END', f'END {master}', 'END LIBRARY', ''])


def model_selectors(kit):
    """Resolve the existing bench choices against the selected kit's inventory."""
    selected = []
    for name, section in schematic.selectors('tt'):
        path = LIBRARIES/name
        netlist_ref.kit_selector(('.lib', name, section), kit=kit)
        selected.append(dict(path=path.as_posix(), section=section,
                             sha256=sha256((kit/path).read_bytes()).hexdigest()))
    return selected


def build(out, kit):
    kit, out = Path(kit), Path(out)
    design = netlist.load('comparator')
    roles = port_roles(design)
    # The converter transient uses the installed circuit. Require its exact
    # generated bytes, including all SPICE cards, before writing any view.
    circuit = netlist.render(design, kit)
    if (kit/INSTALLED_SPICE).read_bytes() != circuit.encode('utf-8'):
        raise ValueError(f'Installed {INSTALLED_SPICE} differs from the comparator design')
    inputs = Inputs(kit)
    access = Access.for_kit(inputs)
    selectors = model_selectors(kit)
    kit_release = release.read(kit/'tech/kit.json')['version']
    master = netlist.circuit_name(design['name'])
    out.mkdir(parents=True, exist_ok=True)
    draw(design, out/VIEWS['gds'], inputs, access)
    physical = read_gds(out/VIEWS['gds'], design, inputs)
    lef = render_lef(master, roles, physical, inputs, access)
    for kind, content in [('lef', lef), ('cdl', circuit), ('spice', circuit)]:
        (out/VIEWS[kind]).write_text(content, encoding='utf-8')
    manifest = dict(
        schema_version=1, kit_release=kit_release, master=master, ports=list(roles),
        units_per_micron=units_per_micron(inputs), manufacturing_grid_dbu=int(inputs.grid),
        orientations=list(ORIENTATIONS), outline_gds_dbu=list(_bounds(physical.outline)),
        track_pitch_dbu=list(access.pitch), track_phase_from_boundary_dbu=[0, 0],
        analog_keepout=None, model_selectors=selectors,
        views={kind: dict(path=name, sha256=sha256((out/name).read_bytes()).hexdigest())
               for kind, name in VIEWS.items()},
    )
    (out/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n', encoding='utf-8')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit', type=Path, required=True, help='Root of the selected installed kit')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    build(args.out, args.kit)


if __name__ == '__main__':
    main()
