# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Ring placements and deliberate layout faults for the IO check."""
from dataclasses import replace

from generators.digital.stdcells.generate import abut, build as standard_cell
from generators.klayout.netlist_ref import hierarchy_name
from generators.pcells import via_stack

from generators.io.cells import Cell, shift
from generators.io.frame import CORE_METAL, CORE_SUPPLIES, PAD_METAL, RAIL_METAL, SUPPLIES, Frame
from generators.io.logic import LOGIC_PORTS
from generators.io.resistance import supply_resistances


def rotation(x, y, turns):
    return ((x, y), (-y, x), (-x, -y), (y, -x))[turns]


def transform(cell, turns, dx, dy):
    def point(x, y):
        rx, ry = rotation(x, y, turns)
        return rx + dx, ry + dy

    def rect(r):
        x1, y1 = point(r.x1, r.y1)
        x2, y2 = point(r.x2, r.y2)
        return replace(r, x1=min(x1, x2), y1=min(y1, y2),
                       x2=max(x1, x2), y2=max(y1, y2))

    width, height = (cell.height, cell.width) if turns % 2 else (cell.width, cell.height)
    return replace(cell, width=width, height=height, rectangles=tuple(map(rect, cell.rectangles)),
                   terminals=tuple(replace(pin, ports=tuple(replace(p, shape=rect(p.shape))
                                                            for p in pin.ports))
                                   for pin in cell.terminals),
                   labels=tuple((layer, dtype, net, *point(x, y))
                                for layer, dtype, net, x, y in cell.labels))


def oriented(cell, turns):
    offsets = ((0, 0), (cell.height, 0), (cell.width, cell.height), (0, cell.width))
    return transform(cell, turns, *offsets[turns])


def ring(cells, *, logic=False):
    """Four oriented sides with abutting power rails and distinct signal nets."""
    corner = cells['IO_CORNER']
    plain = ['IO_VDD', 'IO_VSS', 'IO_ANA']
    pads = ([list(LOGIC_PORTS) + [name] for name in (*plain, 'IO_ANA')]
            if logic else [plain] * 4)
    sides = [[corner, *(cells[name] for name in (*side, 'IO_FILL_1', 'IO_FILL_5'))]
             for side in pads]
    top = 'IO_LOGIC_RING' if logic else 'IO_RING'
    return _assemble_ring(top, sides)


def supply_ring(cells):
    """One pad per side. Probe each plate as well as the cell's own contacts."""
    sides = [[cells['IO_CORNER'], plate_label(cells[f'IO_{net}'], net)]
             for net in ('VDD', 'VSS', 'CVDD', 'CVSS')]
    return _assemble_ring('IO_SUPPLY_RING', sides, label_all_supplies=True)


def _assemble_ring(top, sides, *, label_all_supplies=False):
    corner = sides[0][0]
    size = sum(c.width for c in sides[0]) + corner.width
    assert all(sum(c.width for c in side) + corner.width == size for side in sides)
    circuit, shapes, labels, paths = [], [], [], []
    nets = ['VSS', 'VDD']
    for turn, side in enumerate(sides):
        offset_x, offset_y = ((0, 0), (size, 0), (size, size), (0, size))[turn]
        x = 0
        for index, cell in enumerate(side):
            dx, dy = rotation(x, size - corner.height, turn)
            placed = transform(cell, turn, dx + offset_x, dy + offset_y)
            shapes.extend(placed.rectangles)
            paths.append((turn, cell.name))
            tag = f'X{turn}_{index}'
            bindings = {'VSS': 'VSS', 'VDD': 'VDD'}
            for pin in cell.terminals:
                if pin.name not in bindings:
                    prefix = f'{cell.name}_' if cell.name in LOGIC_PORTS else ''
                    bindings[pin.name] = pin.name if label_all_supplies else f'{prefix}{pin.name}_{turn*90}'
                    nets.append(bindings[pin.name])
            for layer, dtype, net, px, py in placed.labels:
                if label_all_supplies or net not in ('VSS', 'VDD') or turn == index == 0:
                    label = bindings.get(net, hierarchy_name((tag,), net))
                    labels.append((layer, dtype, label, px, py))
            pins = ' '.join(bindings[pin.name] for pin in cell.terminals)
            circuit.append(f'{tag} {pins} {cell.name}')
            x += cell.width
    return (Cell(top, size, size, tuple(shapes), tuple(labels), ()),
            '\n'.join([f'.subckt {top} ' + ' '.join(nets), *circuit, f'.ends {top}', '']),
            tuple(paths))


def drawn(cell, layer, frame):
    spec = frame.inputs.layers[layer]
    return tuple(r for r in cell.rectangles
                 if (r.layer, r.datatype) == (spec['gds_layer'], spec['purposes']['drawing']))


def supply_measurements(cell):
    """Probe the drawn core path and the rail contacts using the three-port solver."""
    net = cell.name.removeprefix('IO_')
    if net not in CORE_SUPPLIES:
        return supply_resistances(cell)
    pins = {pin.name: pin for pin in cell.terminals}
    paths = {}
    for rail in SUPPLIES:
        # Select the physical plate, core and one rail as solver electrodes.
        # Grouping contacts selects their shapes only. All conductance comes
        # from the original metal and cuts, including any accidental short.
        electrodes = replace(pins[rail], ports=(*pins[net].ports, *pins[rail].ports))
        probe = replace(cell, name=f'IO_{rail}', terminals=(electrodes,))
        measured = supply_resistances(probe)
        paths['core'] = measured['core']
        paths[rail] = measured['rail']
    return paths


def single_supply_core_cut(cell, frame):
    """Leave one via1 on the plate's core branch and preserve its rail path."""
    pin, = (p for p in cell.terminals if p.name == cell.name.removeprefix('IO_'))
    core, = (port.shape for port in pin.ports if port.layer == CORE_METAL)
    layer = next(upper['via_layer'] for lower, upper in
                 zip(frame.inputs.stack, frame.inputs.stack[1:]) if lower.get('layer') == CORE_METAL)
    cuts = {r for r in drawn(cell, layer, frame) if core.x1 <= r.x1 < r.x2 <= core.x2}
    assert len(cuts) > 1, f'{cell.name}: expected a core via array for the control'
    cuts.remove(min(cuts, key=lambda r: (abs(r.x1 + r.x2 - core.x1 - core.x2), r.x1)))
    return replace(cell, rectangles=tuple(r for r in cell.rectangles if r not in cuts))


def pad_rules(cell):
    frame = Frame()
    grid = int(frame.inputs.grid)
    opening, = drawn(cell, 'pad', frame)
    plate, = drawn(cell, PAD_METAL, frame)
    plate_only = replace(cell, rectangles=(opening, plate), labels=(), terminals=())

    def pair(gap):
        dx = frame.opening + gap
        return replace(plate_only, rectangles=plate_only.rectangles
                       + tuple(shift(r, dx, 0) for r in plate_only.rectangles))

    return (
        ('plate-only', plate_only, None),
        ('opening-short', replace(plate_only, rectangles=(replace(opening, x2=opening.x2-grid),
                                                          plate)), 'PRJ.PAD.1'),
        ('enclosure-short', replace(plate_only, rectangles=(opening,
                                  replace(plate, x2=plate.x2-grid))), 'PRJ.PAD.2'),
        ('spacing-exact', pair(frame.opening_space), None),
        ('spacing-short', pair(frame.opening_space - grid), 'PRJ.PAD.3'),
    )


def rail_pair(cell, *, broken=False):
    frame = Frame()
    first = cell.rectangles
    if broken:
        vdd = max(drawn(cell, RAIL_METAL, frame), key=lambda r: r.y1)
        first = tuple(replace(r, x2=r.x2-int(frame.inputs.grid)) if r == vdd else r for r in first)
    second = transform(cell, 0, cell.width, 0)
    labels = tuple((layer, dtype, f'{net}_{i}', x, y)
                   for i, part in enumerate((cell, second)) for layer, dtype, net, x, y in part.labels)
    return replace(cell, width=2*cell.width, rectangles=first+second.rectangles,
                   labels=labels, terminals=())


def plate_label(cell, name='PAD'):
    frame = Frame()
    plate, = drawn(cell, PAD_METAL, frame)
    spec = frame.inputs.layers[PAD_METAL]
    anchor = (spec['gds_layer'], spec['purposes']['label'], name,
              (plate.x1+plate.x2)//2, (plate.y1+plate.y2)//2)
    return replace(cell, labels=cell.labels+(anchor,))


def short_core_to_ground(cell, frame):
    """Extend the core via array's metal3 landing down to the VSS rail."""
    rail, = frame.rail_boxes('VSS', cell.width)
    landing, = (r for r in drawn(cell, RAIL_METAL, frame) if r.x1 > 0)
    assert landing.y1 > rail[3]
    bridge = replace(landing, y1=rail[3], y2=landing.y1)
    return replace(cell, rectangles=(*cell.rectangles, bridge))


def diode_fault(cell, *, remove=(), exchange=()):
    frame = Frame()
    layers = {frame.inputs.layers[name]['gds_layer']: name for name in
              ('active', 'contact', 'nwell', 'pwell', 'nimplant', 'pimplant')}
    swapped = {'nwell': 'pwell', 'pwell': 'nwell', 'nimplant': 'pimplant', 'pimplant': 'nimplant'}
    shapes = []
    for r in cell.rectangles:
        layer = layers.get(r.layer)
        net = 'VSS' if r.x1 < frame.core_x['ANA'] else 'VDD'
        if layer and net in remove:
            continue
        if net in exchange and layer in swapped:
            r = replace(r, layer=frame.inputs.layers[swapped[layer]]['gds_layer'])
        shapes.append(r)
    return replace(cell, rectangles=tuple(shapes))


def wrong_core_pin(cell):
    frame = Frame()
    metals = drawn(cell, CORE_METAL, frame)
    via_x = frame.core_x['ANA']
    runway, = (r for r in metals if r.x1 <= via_x <= r.x2 and r.y1 == 0)
    vdd = frame.core_x['VDD']
    width = frame.pin_depth
    # Separate the core-side ANA port from its via and connect it to VDD.
    shapes = tuple(r for r in cell.rectangles if r != runway)
    shapes += (replace(runway, y1=frame.dbu(3_000)),
               frame.inputs.rectangle(CORE_METAL, (runway.x1, 0, vdd, width)))
    return replace(cell, rectangles=shapes)


def antenna(cell):
    frame = Frame()
    inv = abut(standard_cell('INV_X1'))
    layer, _, _, x, y = next(label for label in inv.labels if label[2] == 'A')
    gate, = (r for r in inv.pins if r.layer == layer and r.x1 <= x <= r.x2 and r.y1 <= y <= r.y2)
    core_x = frame.core_x['ANA']
    dx = core_x - gate.x1
    dy = -frame.dbu(2_000)
    shapes = [*cell.rectangles, *(shift(r, dx, dy) for r in inv.rectangles)]
    via = via_stack(bottom=CORE_METAL, top=2, rows=1, columns=1)
    m2 = frame.inputs.layers['metal2']['gds_layer']
    landings = []
    for y in (gate.y1+dy, frame.pin_depth//2):
        placed = [shift(r, core_x, y) for r in via]
        shapes.extend(placed)
        landings.append(next(r for r in placed if r.layer == m2))
    low, high = landings
    shapes.append(frame.inputs.rectangle('metal2', (low.x1, low.y1, high.x2, high.y2)))
    return replace(cell, name='IO_GATE', rectangles=tuple(shapes), labels=(), terminals=())
