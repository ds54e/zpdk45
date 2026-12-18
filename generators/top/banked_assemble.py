# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble the two-bank IO ring from JSON or TOML.

List every perimeter position, including corners (slot -1) and fillers. Slots
start at zero after each corner and advance clockwise in units of one IO pitch.
Routes use the top assembler's layers, paths and integer waypoint format.
A path can override the direction-based layers with a layer per segment.
Blocks and shifters use an origin and one of R0, R90, R180, R270. A non-supply
pad declares its external port. Signal pin aliases DATA_IO, ENABLE_IO and
RECEIVER_IO resolve to A, OE and Y on the 1.8 V active pads.
Block pin_domains can assign individual pins to CORE or IO. Other pins use CORE.
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from hashlib import sha256
import json
import tempfile
import tomllib

from generators.io import active, segmented
from generators.io.catalog import BANKS, RING_MODES, Bank
from generators.io.frame import Frame
from generators.top.assemble import Assembly, _unique_object
from generators.top.description import Placement, block_bounds, fields, name, point, route_paths
from generators.top.routing import Routing
from tools.zpdk45_lvs import mixed_reference

DUAL = frozenset((Bank.CORE, Bank.IO))
_GROUND_RAILS = {BANKS[bank].rails[0] for bank in DUAL}
_POWER_RAILS = {BANKS[bank].rails[1] for bank in DUAL}
RAILS = _GROUND_RAILS | _POWER_RAILS
_RAIL_OPPOSITES = (dict.fromkeys(_POWER_RAILS, _GROUND_RAILS | {'VSS'})
                   | dict.fromkeys(_GROUND_RAILS, _POWER_RAILS | {'VDD'}))
SIDES = ('north', 'east', 'south', 'west')
ALIASES = {'DATA_IO': 'A', 'ENABLE_IO': 'OE', 'RECEIVER_IO': 'Y'}
SHIFTERS = {'IO_UP', 'IO_DOWN'}
BREAKER = {
    (Bank.CORE, Bank.IO): 'IO_BREAK_CORE_IO',
    (Bank.IO, Bank.CORE): 'IO_BREAK_IO_CORE',
}
PASSIVE = segmented.catalog()


def ring(die, pads, pitch):
    """Validate every seam in cyclic order and return placements with their specs."""
    if any(length % pitch or length < 3*pitch for length in die):
        raise ValueError('Die needs a whole number of IO pitches and space inside the ring')
    w, h = die
    lengths = dict(zip(SIDES, (w, h, w, h), strict=True))
    slots = {side: {} for side in SIDES}
    for pad in pads:
        fields(pad, 'instance cell side slot', 'port')
        inst, cell = name(pad['instance']), name(pad['cell'])
        side, slot = pad['side'], pad['slot']
        spec = PASSIVE.get(cell)
        if spec is not None:
            left, right = Bank[spec.left.name], Bank[spec.right.name]
            pitches, _, plate = spec.dimensions
            corner = spec.base == 'IO_CORNER'
            library = segmented.LIBRARY
        elif cell in active.PADS:
            spec = active.SPECS[cell]
            left = right = spec.banks[0]
            pitches, plate, corner = spec.pitches, spec.plate, False
            library = active.LIBRARY
        else:
            raise ValueError(f'{inst}: unknown banked perimeter master {cell}')
        if (not isinstance(side, str) or side not in slots or type(slot) is not int
                or (slot != -1 if corner else not 0 <= slot <= lengths[side]//pitch - 2 - pitches)):
            raise ValueError(f'{inst}: invalid perimeter position {side} {slot}')
        if slot in slots[side]:
            raise ValueError(f'{inst}: duplicate perimeter position {side} {slot}')
        if 'port' in pad and plate is None:
            raise ValueError(f'{inst}: a cell without a plate cannot declare a port')
        slots[side][slot] = (pad, left, right, pitches, plate, library)

    pending = [entry for side in SIDES for _, entry in sorted(slots[side].items())]
    transitions = []
    for previous, following in zip(pending, pending[1:] + pending[:1], strict=True):
        pad, left, right, *_ = previous
        if right != following[1]:
            raise ValueError(f"Bank continuity violation between {pad['instance']} and "
                             f"{following[0]['instance']}")
        if left != right:
            if pad['cell'] != BREAKER[left, right]:
                raise ValueError(f"{pad['instance']}: bank transition requires a breaker")
            transitions.append((left, right))
    if len(transitions) != RING_MODES[DUAL].boundaries or set(transitions) != BREAKER.keys():
        raise ValueError('Bank continuity requires one breaker in each direction')

    missing = {f'IO_{rail}' for rail in RAILS} - {pad['cell'] for pad, *_ in pending}
    if missing:
        raise ValueError(f'Missing required supply pad masters: {", ".join(sorted(missing))}')

    for side, turn in zip(SIDES, (0, 3, 2, 1), strict=True):
        end = -1
        for slot, (pad, _, _, pitches, plate, library) in sorted(slots[side].items()):
            if slot != end:
                raise ValueError(f'{side}: gap or overlap at slot {end}')
            offset = (slot + 1)*pitch
            origin = ((offset, h-pitch), (w-pitch, h-offset),
                      (w-offset, pitch), (pitch, offset))[SIDES.index(side)]
            yield Placement(pad['instance'], pad['cell'], f'R{90*turn}', origin), pad, plate, library
            end += pitches
        if end != lengths[side]//pitch - 2:
            raise ValueError(f'{side}: perimeter does not reach the next corner')


class BankedAssembly(Assembly):
    def __init__(self, description, base, pdk):
        import klayout.db as db

        fields(description, 'name die_dbu pads shifters blocks nets', 'open_pins')
        for member in ('pads', 'shifters', 'blocks', 'nets'):
            if not isinstance(description[member], list):
                raise ValueError(f'{member} must be an array')
        self.db = db
        self.frame = Frame()
        self.tech = self.frame.inputs
        self.grid = int(self.tech.grid)
        self.die = point(description['die_dbu'], self.grid)
        self.layout = db.Layout()
        self.layout.dbu = float(self.tech.dbu_nm / 1000)
        self.top = self.layout.create_cell(name(description['name']))
        self.definitions, self.masters = {}, {}
        self.instances, self.access, self.plates = {}, {}, {}
        self.metals = {layer for layer in self.tech.layers if layer.startswith('metal')}
        self.routing = Routing(self.tech, self.die)
        self.domains, self.rails, self.ports = {}, {}, {}
        self.perimeter = set()
        pads = list(ring(self.die, description['pads'], self.frame.pitch))
        for placement, pad, plate, library in pads:
            self.place_library(placement, pdk, library, plate=plate)
            inst, cell = placement.instance, placement.cell
            self.perimeter.add(inst)
            if cell in active.PADS:
                self.assign_catalog_pins(placement)
            else:
                spec = PASSIVE[cell]
                for pin in self.instances[inst]['pins']:
                    qualified = f'{inst}.{pin}'
                    if pin in RAILS:
                        self.rails[qualified] = pin
                    else:
                        self.domains[qualified] = Bank[spec.left.name]
            if plate is not None:
                if plate not in RAILS and 'port' not in pad:
                    raise ValueError(f'{inst}: missing external port')
                port = name(pad.get('port', plate))
                if (plate in RAILS and port != plate) or (plate not in RAILS and port.upper() in RAILS):
                    raise ValueError(f'{inst}: external port {port} conflicts with bank rail')
                self.ports[f'{inst}.{plate}'] = port

        boxes = {}
        for shifter in description['shifters']:
            fields(shifter, 'instance cell origin orientation')
            placement = self.interior_placement(shifter)
            if placement.cell not in SHIFTERS:
                raise ValueError(f'{placement.instance}: expected IO_UP or IO_DOWN')
            bounds = self.place_library(placement, pdk, active.LIBRARY)
            block_bounds(boxes, placement.instance, bounds, self.die, self.frame.pitch)
            self.assign_catalog_pins(placement)

        for block in description['blocks']:
            fields(block, 'instance cell gds netlist origin orientation', 'pin_domains')
            placement = self.interior_placement(block)
            bounds = self.place(placement, base/block['gds'], base/block['netlist'])
            inst = placement.instance
            block_bounds(boxes, inst, bounds, self.die, self.frame.pitch)
            pins = self.instances[inst]['pins']
            domains = block.get('pin_domains', {})
            if not isinstance(domains, dict):
                raise ValueError(f'{inst}: pin_domains must be a mapping')
            for pin in pins:
                self.domains[f'{inst}.{pin}'] = Bank.CORE
            for pin, domain in domains.items():
                if pin not in pins:
                    raise ValueError(f'{inst}: unknown pin {pin!r} in pin_domains')
                bank = Bank.__members__.get(domain) if isinstance(domain, str) else None
                if bank not in DUAL:
                    raise ValueError(f'{inst}.{pin}: expected CORE or IO in pin_domains')
                self.domains[f'{inst}.{pin}'] = bank

        # A supply plate has a top-metal plate but only a core-side label in
        # its shipped master. Include both access points in the pin contract.
        for pin, anchor in self.plates.items():
            if anchor not in self.access[pin]:
                self.access[pin].append(anchor)
        nets = [self.canonical_net(net) for net in description['nets']]
        opens = description.get('open_pins', {})
        bound = self.bind_nets(nets, opens)
        self.reserve_pins(bound)
        for net in nets:
            for points, layers, ends in self.paths(net):
                self.routing.path(net['name'], points, layers, ends,
                                  net.get('width_multiple', 1), net.get('via_cuts', 1))

        anchors = {}
        for pin, net in bound.items():
            if net not in anchors or pin in self.plates:
                anchors[net] = self.plates.get(pin, self.access[pin][0])
        # Keep a representative anchor per net in the placement record.
        labels = dict.fromkeys(anchors.items())
        labels.update(dict.fromkeys((bound[pin], anchor) for pin, anchor in self.plates.items()))
        for net, anchor in labels:
            self.label(net, *anchor)
        for shapes in self.routing.geometry.values():
            for layer, box in shapes:
                self.top.shapes(self.layer(layer, 'drawing')).insert(db.Box(*box))

        self.cdl = self.netlist(bound)
        mixed_reference(self.cdl, self.top.name)
        self.record = dict(name=self.top.name, die_dbu=self.die, dbu_um=self.layout.dbu,
                           placements=list(self.instances.values()), nets=bound, anchors=anchors,
                           ports=self.ports, open_pins=opens, routes=self.routing.geometry)

    def place_library(self, placement, pdk, library, *, plate=None):
        source = Path(pdk)/'libs.ref'/library
        cell = placement.cell
        return self.place(placement, source/'gds'/f'{cell}.gds', source/'cdl'/f'{cell}.cdl',
                          plate_terminal=plate)

    def interior_placement(self, entry):
        return Placement(name(entry['instance']), name(entry['cell']), entry['orientation'],
                         point(entry['origin'], self.grid))

    def assign_catalog_pins(self, placement):
        spec = active.SPECS[placement.cell]
        if set(self.instances[placement.instance]['pins']) != set(spec.pin_order):
            raise ValueError(f'{placement.cell}: unexpected library pin inventory')
        for pin in spec.terminals:
            qualified = f'{placement.instance}.{pin.name}'
            if pin.rail:
                self.rails[qualified] = pin.rail
            else:
                self.domains[qualified] = pin.bank

    def canonical_pin(self, qualified):
        if not isinstance(qualified, str):
            raise ValueError('Expected an instance.pin reference')
        inst, _, pin = qualified.partition('.')
        if inst in self.instances and self.instances[inst]['cell'] in active.PADS:
            return f'{inst}.{ALIASES.get(pin, pin)}'
        return qualified

    def canonical_net(self, net):
        fields(net, 'name pins layers paths', 'width_multiple via_cuts')
        if not isinstance(net['pins'], list) or not isinstance(net['paths'], list):
            raise ValueError('Net pins and paths must be arrays')
        layers = net['layers']
        if not isinstance(layers, list) or any(not isinstance(layer, str) for layer in layers):
            raise ValueError(f"{net['name']}: invalid horizontal and vertical metals {layers}")
        paths = []
        for path in net['paths']:
            fields(path, 'from to points', 'segments')
            if not isinstance(path['points'], list):
                raise ValueError(f"{net['name']}: path points must be an array")
            paths.append({**path, 'from': self.canonical_pin(path['from']),
                          'to': self.canonical_pin(path['to'])})
        return {**net, 'pins': [self.canonical_pin(pin) for pin in net['pins']], 'paths': paths}

    def paths(self, net):
        plain = {**net, 'paths': [{key: value for key, value in path.items() if key != 'segments'}
                                  for path in net['paths']]}
        routes = route_paths(plain, self.access, self.grid, self.metals)
        for path, (points, layers, ends) in zip(net['paths'], routes, strict=True):
            override = path.get('segments', layers)
            if (not isinstance(override, list) or len(override) != len(layers)
                    or any(not isinstance(layer, str) or layer not in self.metals for layer in override)):
                raise ValueError(f"{net['name']}: invalid segment layers")
            yield points, override, ends

    def bind_nets(self, nets, opens):
        if not isinstance(opens, dict):
            raise ValueError('open_pins must map instance.pin to a reason')
        bound = {}
        top_key = self.top.name.casefold()
        owners = {net.casefold(): net for net in RAILS}
        for pin, port in self.ports.items():
            key = port.casefold()
            if key == top_key:
                raise ValueError(f'Port {port} conflicts with top cell name {self.top.name}')
            if pin not in self.rails and key in owners:
                raise ValueError(f'{pin}: duplicate external port {port}')
            owners[key] = port
        declared = set()
        for net in nets:
            wire = name(net['name'])
            key = wire.casefold()
            if key == top_key:
                raise ValueError(f'Net {wire} conflicts with top cell name {self.top.name}')
            if key in declared or owners.setdefault(key, wire) != wire:
                raise ValueError(f'Duplicate or case-colliding net {wire}')
            declared.add(key)
            domains = set()
            opposites = _RAIL_OPPOSITES.get(wire, ())
            for pin in net['pins']:
                if pin not in self.access:
                    raise ValueError(f'{wire}: unknown pin {pin}')
                if pin in bound:
                    raise ValueError(f'{pin}: already assigned to {bound[pin]}')
                required = self.rails.get(pin) or self.ports.get(pin)
                if required is not None and required != wire:
                    raise ValueError(f'{pin}: must bind to {required}, got {wire}')
                if pin.partition('.')[2].upper() in opposites:
                    raise ValueError(f'{wire}: supply pin {pin} has opposite polarity')
                if pin in self.domains:
                    domains.add(self.domains[pin])
                bound[pin] = wire
            if wire in RAILS:
                bank = next(bank for bank in DUAL if wire in BANKS[bank].rails)
                ring_pin = any(self.rails.get(pin) == wire and pin.split('.')[0] in self.perimeter
                               for pin in net['pins'])
                if not ring_pin or domains - {bank}:
                    raise ValueError(f'{wire}: expected a matching bank ring rail and same-bank pins')
            if len(domains) > 1:
                raise ValueError(f'{wire}: unshifted CORE to IO signal tie')
            if wire in self.ports.values() and wire not in RAILS and not any(
                    self.ports.get(pin) == wire for pin in net['pins']):
                raise ValueError(f'{wire}: net does not reach its declared external plate')

        for original, reason in opens.items():
            pin = self.canonical_pin(original)
            if (pin not in self.access or pin in self.rails or pin in bound
                    or not isinstance(reason, str) or not reason.strip()):
                raise ValueError(f'{original}: invalid deliberate open pin')
            if pin in self.ports:
                bound[pin] = self.ports[pin]
            else:
                wire = 'OPEN_' + pin.replace('.', '_').replace('[', '_').replace(']', '')
                key = wire.casefold()
                if key == top_key or key in owners:
                    raise ValueError(f'{pin}: open net name collision')
                owners[key] = wire
                bound[pin] = wire
        for pin in self.access:
            if pin.split('.')[0] in self.perimeter:
                if pin in self.rails:
                    bound.setdefault(pin, self.rails[pin])
                if pin in self.ports:
                    bound.setdefault(pin, self.ports[pin])
            if pin not in bound:
                raise ValueError(f'{pin}: no route or deliberate open')
        return bound

    def ring_metal(self, master, pins, to_local):
        """Find the terminal of each drawn conductor by following its vias."""
        db = self.db
        stack = self.tech.stack
        vias = [(lower['layer'], cut['via_layer'], upper['layer'])
                for lower, cut, upper in zip(stack, stack[1:], stack[2:])
                if lower.get('layer') in self.metals and upper.get('layer') in self.metals]
        metals = sorted(self.metals)
        layers = {}
        extractor = db.LayoutToNetlist(master.name, self.layout.dbu)
        for layer in [*metals, *(via for _, via, _ in vias)]:
            region = db.Region(master.begin_shapes_rec(self.layer(layer, 'drawing')))
            layers[layer] = region
            extractor.register(region, layer)
            extractor.connect(region)
        for lower, via, upper in vias:
            extractor.connect(layers[lower], layers[via])
            extractor.connect(layers[via], layers[upper])
        extractor.extract_netlist()
        extractor.check_extraction_errors()

        owners = {}
        for port, anchors in pins.items():
            for layer, x, y in anchors:
                conductor = extractor.probe_net(layers[layer], to_local*db.Point(x, y))
                if conductor is None:
                    raise ValueError(f'{master.name}.{port}: access is off {layer} drawing')
                other = owners.setdefault(conductor.cluster_id, port)
                if other != port:
                    raise ValueError(f'{master.name}: pins {other} and {port} share a metal conductor')

        return [(owners.get(conductor.cluster_id), layer, trapezoid.bbox())
                for conductor in extractor.netlist().top_circuit().each_net()
                for layer in metals
                for polygon in extractor.shapes_of_net(conductor, layers[layer]).merged().each()
                for trapezoid in polygon.decompose_trapezoids()]

    def reserve_pins(self, bound):
        """Reserve pin-connected and unassigned metal for every placement."""
        components = {}
        for inst, rec in self.instances.items():
            master = self.masters[rec['cell']][1]
            turn = int(rec['orientation'][1:])//90
            transform = self.db.Trans(turn, False, *rec['origin'])
            key = master.cell_index()
            if key not in components:
                pins = {port: self.access[f'{inst}.{port}'] for port in rec['pins']}
                components[key] = self.ring_metal(master, pins, transform.inverted())
            for port, layer, local in components[key]:
                net = bound[f'{inst}.{port}'] if port is not None else f'{inst}.unassigned metal'
                box = local.transformed(transform)
                self.routing.occupy(net, layer, (box.left, box.bottom, box.right, box.top))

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

            def hashes(gds, cdl):
                return dict(gds=sha256(gds.read_bytes()).hexdigest(),
                            cdl=sha256(cdl.read_bytes()).hexdigest())

            masters = {cell: hashes(*identity) for cell, (identity, _, _) in self.masters.items()}
            record = dict(self.record, sha256=hashes(stage/'top.gds', stage/'top.cdl'),
                          masters=masters)
            (stage/'placement.json').write_text(json.dumps(record, indent=2, sort_keys=True)+'\n')
            stage.rename(out)


def assemble(source, out, pdk):
    source, out = Path(source), Path(out)
    if source.suffix == '.json':
        description = json.loads(source.read_text(), object_pairs_hook=_unique_object)
    elif source.suffix == '.toml':
        description = tomllib.loads(source.read_text())
    else:
        raise ValueError('Expected a JSON or TOML die description')
    assembly = BankedAssembly(description, source.parent, pdk)
    assembly.write(out)
    return assembly.top.name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--pdk', required=True, type=Path)
    args = parser.parse_args()
    try:
        assemble(args.source, args.out, args.pdk)
    except (ValueError, OSError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
