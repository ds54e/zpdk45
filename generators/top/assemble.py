# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hierarchical layout and positional CDL from one placement and wiring description."""
from collections import defaultdict
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from generators.io.cells import SPECS
from generators.io.frame import Frame, PAD_METAL, SUPPLIES
from generators.io.views import LIBRARY
from generators.klayout.netlist_ref import subcircuits
from generators.top.description import (Placement, ROTATIONS, bind, block_bounds, fields,
                                        name, pad_ports, point, ring, route_paths)
from generators.top.routing import Routing
from tools.zpdk45_lvs import mixed_reference


_REQUIRED_FIELDS = 'name die_dbu pads blocks nets'
_OPTIONAL_FIELDS = 'open_pins'


def label_points(layout, master, layers):
    """Yield named metal labels on the master in local database units."""
    for metal, spec in sorted(layers.items()):
        if metal.startswith('metal'):
            layer = layout.layer(spec['gds_layer'], spec['purposes']['label'])
            for shape in master.shapes(layer).each():
                if shape.is_text():
                    pos = shape.text.trans.disp
                    yield shape.text.string, metal, pos.x, pos.y


def routed_ports(work, block):
    """Read the routed block's pin labels in die coordinates."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(work/block['gds']))
    master = layout.cell(block['cell'])
    transform = db.Trans(ROTATIONS.index(block['orientation']), False, *block['origin'])
    ports = defaultdict(set)
    for pin, metal, x, y in label_points(layout, master, Frame().inputs.layers):
        loc = transform * db.Point(x, y)
        ports[pin].add((metal, loc.x, loc.y))
    return ports


class Assembly:
    def __init__(self, description, base, pdk):
        import klayout.db as db
        self.db = db
        fields(description, _REQUIRED_FIELDS, _OPTIONAL_FIELDS)
        self.frame = Frame()
        self.tech = self.frame.inputs
        self.grid = int(self.tech.grid)
        self.die = point(description['die_dbu'], self.grid)
        self.layout = db.Layout()
        self.layout.dbu = float(self.tech.dbu_nm / 1000)
        self.top = self.layout.create_cell(name(description['name']))
        self.definitions = {}
        self.masters = {}
        self.instances = {}
        self.access = {}
        self.plates = {}
        self.library = Path(pdk) / 'libs.ref' / LIBRARY
        self.metals = {n for n in self.tech.layers if n.startswith('metal')}
        rail_pins = set()
        placements = list(ring(self.die, description['pads'], self.frame.pitch))
        plate_ports = pad_ports(description['pads'])
        for placement in placements:
            cell = placement.cell
            self.place(placement, self.library/'gds'/f'{cell}.gds',
                       self.library/'cdl'/f'{cell}.cdl', plate_terminal=SPECS[cell][2])
            rail_pins.update(f'{placement.instance}.{pin}' for pin in SUPPLIES)

        boxes = {}
        for block in description['blocks']:
            fields(block, 'instance cell gds netlist origin orientation')
            placement = Placement(name(block['instance']), name(block['cell']), block['orientation'],
                                  point(block['origin'], self.grid))
            bounds = self.place(placement, base/block['gds'], base/block['netlist'])
            block_bounds(boxes, placement.instance, bounds, self.die, self.frame.pitch)

        nets = description['nets']
        paths = [(net, route_paths(net, self.access, self.grid, self.metals))
                 for net in nets]
        open_pins = description.get('open_pins', {})
        bound = bind(nets, self.access, rail_pins, open_pins, plate_ports, top_name=self.top.name)
        self.routing = Routing(self.tech, self.die)
        for pin, labels in self.access.items():
            for layer, x, y in labels:
                if (layer, x, y) != self.plates.get(pin):
                    self.label(bound[pin], layer, x, y)
        for pin, (layer, x, y) in self.plates.items():
            self.label(plate_ports[pin], layer, x, y)
        for net, routes in paths:
            for points, layers, ends in routes:
                self.routing.path(net['name'], points, layers, ends,
                                  net.get('width_multiple', 1), net.get('via_cuts', 1))
        for shapes in self.routing.geometry.values():
            for layer, box in shapes:
                self.top.shapes(self.layer(layer, 'drawing')).insert(db.Box(*box))
        self.cdl = self.netlist(bound)
        # Check the same hierarchy, devices and port spelling that the public LVS reads.
        mixed_reference(self.cdl, self.top.name)
        pads = []
        for pad in description['pads']:
            pin = f"{pad['instance']}.{SPECS[pad['cell']][2]}"
            _, x, y = self.plates[pin]
            pads.append(dict(port=plate_ports[pin], cell=pad['cell'], side=pad['side'],
                             slot=pad['slot'], plate_center_dbu=(x, y)))
        self.record = dict(name=self.top.name, die_dbu=self.die, dbu_um=self.layout.dbu,
                           placements=list(self.instances.values()), pads=pads, nets=bound,
                           open_pins=open_pins, routes=self.routing.geometry)

    def layer(self, name, purpose):
        spec = self.tech.layers[name]
        return self.layout.layer(spec['gds_layer'], spec['purposes'][purpose])

    def label(self, net, layer, x, y):
        self.routing.occupy(net, layer, (x, y, x, y))
        self.top.shapes(self.layer(layer, 'label')).insert(self.db.Text(net, x, y))

    def load(self, cell, gds, cdl):
        identity = (gds.resolve(), cdl.resolve())
        if cell in self.masters:
            previous, master, labels = self.masters[cell]
            if previous != identity:
                raise ValueError(f'Conflicting source files for {cell}')
            return master, labels
        definitions, ignored = subcircuits(cdl.read_text())
        if cell.lower() not in definitions or ignored and any(s.lower() != '.end' for s in ignored):
            raise ValueError(f'{cell}: expected self-contained CDL definitions')
        for key, definition in definitions.items():
            if key == self.top.name.lower() or self.definitions.setdefault(key, definition) != definition:
                raise ValueError(f'Conflicting CDL definition {key}')
        source = self.db.Layout()
        source.read(str(gds))
        original = source.cell(cell)
        if original is None or original.is_empty() or source.dbu != self.layout.dbu:
            raise ValueError(f'{cell}: missing geometry or wrong database unit in {gds.name}')
        if self.layout.cell(cell) is not None:
            raise ValueError(f'Conflicting GDS master {cell}')
        master = self.layout.create_cell(cell)
        master.copy_tree(original)
        ports = definitions[cell.lower()][1]
        labels = {port: set() for port in ports}
        for pin, metal, x, y in label_points(self.layout, master, self.tech.layers):
            if pin in labels:
                labels[pin].add((metal, x, y))
        for port, anchors in labels.items():
            if not anchors:
                raise ValueError(f'{cell}: no metal label for pin {port}')
            for metal, x, y in anchors:
                loc = self.db.Point(x, y)
                nearby = master.begin_shapes_rec_touching(self.layer(metal, 'drawing'),
                                                          self.db.Box(loc, loc))
                if not any(it.shape().polygon.transformed(it.trans()).inside(loc)
                           for it in nearby.each() if it.shape().polygon is not None):
                    raise ValueError(f'{cell}: label for pin {port} is off {metal} at {(x, y)}')
        self.masters[cell] = identity, master, labels
        return master, labels

    def place(self, placement, gds, cdl, *, plate_terminal=None):
        instance = placement.instance
        if any(k.lower() == instance.lower() for k in self.instances):
            raise ValueError(f'Duplicate instance {instance}')
        if placement.orientation not in ROTATIONS:
            raise ValueError(f'{instance}: invalid orientation {placement.orientation}')
        master, labels = self.load(placement.cell, gds, cdl)
        transform = self.db.Trans(ROTATIONS.index(placement.orientation), False, *placement.origin)
        self.top.insert(self.db.CellInstArray(master.cell_index(), transform))
        if plate_terminal is not None:
            left, bottom, right, top = self.frame.plate_box
            x = (left + right) // (2 * self.grid) * self.grid
            y = (bottom + top) // (2 * self.grid) * self.grid
            loc = transform * self.db.Point(x, y)
            self.plates[f'{instance}.{plate_terminal}'] = (PAD_METAL, loc.x, loc.y)
        box = master.bbox().transformed(transform)
        bounds = (box.left, box.bottom, box.right, box.top)
        pins = {}
        for port, anchors in labels.items():
            placed = []
            for metal, x, y in sorted(anchors):
                loc = transform * self.db.Point(x, y)
                placed.append((metal, loc.x, loc.y))
            pins[port] = self.access[f'{instance}.{port}'] = placed
        self.instances[instance] = dict(**asdict(placement), bounds=bounds, pins=pins)
        return bounds

    def netlist(self, bound):
        lines = []
        for cell, ports, body in self.definitions.values():
            lines.append(' '.join(['.subckt', cell, *ports]))
            lines.extend(' '.join(words) for words in body)
            lines.append('.ends '+cell)
        lines.append(' '.join(['.subckt', self.top.name, *dict.fromkeys(bound.values())]))
        for instance, record in self.instances.items():
            cell = record['cell']
            ports = self.definitions[cell.lower()][1]
            lines.append(' '.join(['X'+instance, *(bound[f'{instance}.{p}'] for p in ports), cell]))
        return '\n'.join([*lines, '.ends '+self.top.name, ''])

    def write(self, out):
        if out.exists():
            raise ValueError(f'Output already exists: {out}')
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent) as scratch:
            stage = Path(scratch)/'output'
            stage.mkdir()
            options = self.db.SaveLayoutOptions()
            options.gds2_write_timestamps = False
            self.layout.write(str(stage/'top.gds'), options)
            (stage/'top.cdl').write_text(self.cdl)
            (stage/'placement.json').write_text(json.dumps(self.record, indent=2)+'\n')
            stage.rename(out)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON field {key!r}')
        result[key] = value
    return result


def assemble(source, out, pdk, *, check_top_name=None):
    description = json.loads(source.read_text(), object_pairs_hook=_unique_object)
    # Incomplete descriptions keep their existing field and reference diagnostics.
    if isinstance(description, dict) and set(_REQUIRED_FIELDS.split()) <= description.keys():
        for field in ('pads', 'blocks', 'nets'):
            if not isinstance(description[field], list):
                raise ValueError(f'{field!r} must be a JSON array')
    if check_top_name is not None:
        check_top_name(name(description['name']))
    fields(description, _REQUIRED_FIELDS, _OPTIONAL_FIELDS)
    assembly = Assembly(description, source.parent, pdk)
    assembly.write(out)
    return assembly.top.name
