# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical slew-conditioned IO masters in the converter's private library."""

from collections import Counter, defaultdict
from dataclasses import replace
from functools import lru_cache
from itertools import pairwise

from generators.io import active
from generators.io.active_layout import Routing, _device_geometry
from generators.io.catalog import BANKS, CELLS, Bank
from generators.io.cells import DIODE_L_NM, DIODE_W_NM, Cell, Diode, Pin, Port, build, pin_labels, shift
from generators.io.frame import CORE_METAL, DIODE_METAL, SUPPLIES, Frame
from generators.io.shifters import Circuit, Device, device_line, inverter, render
from generators.io.views import cdl, lef, write_gds
from generators.pcells.tapvia import ROOT
from generators.symbols.generate import all_contracts
from generators.symbols.schematic import validated_values


MIN_SEGMENT_NM = 500
MAX_SEGMENT_NM = 44_000
PAD_ACTIVE_EDGE_NM = 50_800
UP_WIDTH_NM = 27_500


def poly(name, a, b, length):
    return Device('R' + name, 'res_poly', (a, b), 100, length)


def bias_leg(node, side, rail, lengths):
    stem = f'{node}_{side}'
    nodes = (node, *(f'{stem}{i}' for i in range(1, len(lengths))), rail)
    return tuple(poly(f'{stem}{i}', a, b, length)
                 for i, ((a, b), length) in enumerate(zip(pairwise(nodes), lengths, strict=True), 1))


def rail_bias(node, lengths):
    return (bias_leg(node, 'LOW', 'VSSIO', lengths),
            bias_leg(node, 'HIGH', 'VDDIO', lengths))


def rebind(devices, *, drain=None, gate=None):
    drain = drain or {}
    gate = gate or {}
    return tuple(replace(device, nets=(drain.get(d, d), gate.get(g, g), s, b))
                 for device in devices for d, g, s, b in (device.nets,))


def topology(name):
    """Return MOS devices, ordered resistor chains, and core-domain node names."""
    if name == 'IO_UP':
        core = ('INPUT_TRUE', 'INPUT_BAR')
        latch = ('LATCH_BAR', 'Y_INT')
        devices = rebind(active.CIRCUITS[name].devices, drain={'Y': 'Y_INT'},
                         gate={n: n + '_S' for n in (*core, *latch)} | {'Y': 'Y_INT_S'})
        stacks = tuple((poly(n, n, n + '_S', 120_000),) for n in core)
        # Shorter latch links let the bias legs damp the gates with less current.
        stacks += tuple((poly(n, n, n + '_S', 14_000),) for n in latch)
        stacks += ((poly('Isolate', 'LATCH_BAR', 'OUT_S', 30_000),),)
        # Bias the latch and let the restoring inverter drive Y directly.
        # The Y divider drew current on the IO return shared with the down shifters.
        stacks += tuple(chain for n in latch for chain in rail_bias(n, (200_000,) * 4))
        return (*devices, *inverter('Output', 'OUT_S', 'Y', Bank.IO)), stacks, {*core, *(n + '_S' for n in core)}
    if name == 'IO_OUT_IO':
        supply = 'DRIVE_VDD'
        driver = rebind(active.PADS[name].devices, drain={'PAD': 'PAD_INT'}, gate={'A': 'A_S'})
        devices = tuple(replace(d, nets=(*d.nets[:2], supply, supply)) if d.model == 'pfet_thkox' else d
                        for d in driver)
        # Delay the loaded ramp-enable pad edge to clear the core sampling edge.
        stacks = ((poly('Input', 'A', 'A_S', 70_000),), (poly('PadSlew', 'PAD_INT', 'PAD', 46_000),))
        stacks += tuple(chain for n in ('A_S', 'DRIVE_BAR', 'PAD_INT') for chain in rail_bias(n, (200_000, 200_000)))
        # Ballast the PMOS supply to limit its terminal peak. The clamps use the frame rails.
        stacks += ((poly('DriveSupply', 'VDDIO', supply, 1000),),)
        return devices, stacks, set()
    if name == 'IO_IN_IO':
        supply = 'RECEIVE_VDD'
        receiver = rebind(active.PADS[name].devices, gate={'PAD': 'RECEIVE_GATE'})
        devices = tuple(
            replace(device, nets=(*device.nets[:2], supply, supply),
                    width=1250 if device.name == 'MRestoreP' else device.width)
            if device.model == 'pfet_thkox' else device
            for device in receiver
        )
        # Weaken the Y pull-down to recover the high level. Retain the pull-up
        # to limit low-going kickback during the next rising input edge.
        stacks = (
            (poly('ReceiveSlew', 'PAD', 'RECEIVE_GATE', 12_000),),
            *rail_bias('RECEIVE_GATE', (200_000,)),
            bias_leg('RECEIVE_BAR', 'LOW', 'VSSIO', (150_000,)),
            bias_leg('RECEIVE_BAR', 'HIGH', supply, (200_000, 200_000)),
            bias_leg('Y', 'LOW', 'VSSIO', (200_000,) * 4),
            bias_leg('Y', 'HIGH', supply, (200_000, 120_000)),
            # Ballast the two PMOS source/body ties. The PAD clamps use the frame rails.
            (poly('ReceiveSupply', 'VDDIO', supply, 1000),),
        )
        return devices, stacks, set()
    raise ValueError(f'No conditioned converter topology for {name}')


NAMES = ('IO_UP', 'IO_OUT_IO', 'IO_IN_IO')


def segment(device, limit, grid):
    """Split a resistor into a balanced, even number of series bodies."""
    if not 0 < limit <= MAX_SEGMENT_NM:
        raise ValueError('Poly resistor segment limit exceeds the layout allocation')
    if grid <= 0 or device.length <= 0:
        raise ValueError('Poly resistor length and grid must be positive')
    length, remainder = divmod(device.length, grid)
    if remainder:
        raise ValueError('Poly resistor length lies off grid')
    capacity = int(limit // grid)
    if not capacity:
        raise ValueError('Poly resistor segment limit lies below one grid step')
    count = 2 * ((length + 2 * capacity - 1) // (2 * capacity))
    if count < 2:
        raise ValueError('Poly resistor needs at least two segments')
    size, excess = divmod(length, count)
    if size * grid < MIN_SEGMENT_NM:
        raise ValueError(f'Poly resistor segment length must be at least {MIN_SEGMENT_NM} nm')
    a, b = device.nets
    nodes = (a, *(f'{device.name}_S{i}' for i in range(1, count)), b)
    return tuple(replace(device, name=f'{device.name}_{i}', nets=ends, length=int((size + (i <= excess)) * grid))
                 for i, ends in enumerate(pairwise(nodes), 1))


@lru_cache(maxsize=12)
def circuit(name, root=ROOT):
    frame = Frame(root)
    # Integer nanometres keep both the drawn dimensions and CDL exact.
    grid = 2 * frame.inputs.grid * frame.inputs.dbu_nm
    mos, chains, core = topology(name)
    contracts = all_contracts(root)
    for chain in chains:
        for resistor in chain:
            validated_values(contracts[resistor.model], resistor.parameters, root)
    limit = 20_000 if name == 'IO_UP' else MAX_SEGMENT_NM
    stacks = tuple(tuple(d for resistor in chain for d in segment(resistor, limit, grid)) for chain in chains)
    devices = (*mos, *(d for stack in stacks for d in stack))
    sizes = {(device.model, device.width, device.length): device for device in devices}
    for device in sizes.values():
        validated_values(contracts[device.model], device.parameters, root)
    bank = {n: Bank.CORE for n in core}
    for ref, stack in zip(chains, stacks, strict=True):
        if ref[0].nets[0] in core:
            bank.update((n, Bank.CORE) for d in stack for n in d.nets)
    pins = CELLS[name].pin_order
    nodes = dict.fromkeys(n for d in devices for n in d.nets if n not in pins)
    return Circuit(name, devices, tuple((n, bank.get(n, Bank.IO)) for n in nodes)), stacks


def mos_row(route, devices, x, y, *, pad=False):
    for device in devices:
        unit = _device_geometry(device, route.frame)
        rects = unit[0].rectangles
        width = max(r.x2 for r in rects) - min(r.x1 for r in rects) + route.u(180)
        if pad:
            for column in (30_000, 36_000):
                if x < route.u(column+600) and x+width > route.u(column-600):
                    x = route.u(column+600)
        x = route.device(device, x, y, geometry=unit) + route.u(450 if pad else 500)
    return x


def poly_stacks(route, stacks, *, x, y, edge, lanes, separation):
    """Fold each chain on metal1 and bring its two ends to metal2 access lanes."""
    u = route.u
    labels = []
    info = route.inputs.layers[CORE_METAL]
    heads = defaultdict(list)
    overlays = sorted({n for stack in stacks for n in (stack[0].nets[0], stack[-1].nets[1])})
    used = [route.center(rect)[0] for drops in route.drops.values() for rect in drops]
    columns = []
    for net in overlays:
        column = next((i for i in range(*lanes, route.grid) if all(abs(i-j) >= separation for j in used)), None)
        if column is None:
            raise ValueError('No free metal2 lane for the stacked resistor terminals')
        columns.append(column)
        used.append(column)
    columns = dict(zip(overlays, columns, strict=True))

    def bridge(first, second):
        return route.add(CORE_METAL, (min(first.x1, second.x1), min(first.y1, second.y1),
                                      max(first.x2, second.x2), max(first.y2, second.y2)))

    for stack in stacks:
        previous = None
        # A lead on the folded side must clear the opposite resistor head.
        origin = max(x, lanes[1] + u(300) - u(min(d.length for d in stack)))
        for index, device in enumerate(stack):
            if device.width < 100 or not 0 < device.length <= MAX_SEGMENT_NM:
                raise ValueError('Poly resistor segment exceeds the cell-width allocation')
            geom, _ = _device_geometry(device, route.frame)
            rects = tuple(shift(r, origin, y) for r in geom.rectangles)
            if min(r.x1 for r in rects) <= 0 or max(r.x2 for r in rects) > edge:
                raise ValueError('Poly resistor exceeds the cell-width allocation')
            route.shapes.extend(rects)
            first, second = (shift(geom.terminals[key][0], origin, y) for key in ('AB' if index % 2 == 0 else 'BA'))
            a, b = device.nets
            if previous is None:
                heads[a].append(first)
            else:
                turn = bridge(previous, first)
                labels.append((info['gds_layer'], info['purposes']['label'], a, *route.center(turn)))
            previous = second
            y += u(340)
        heads[b].append(previous)

    for net, terminals in heads.items():
        column = columns[net]
        drops = []
        for terminal in terminals:
            _, row = route.center(terminal)
            landings = route.via(CORE_METAL, column, row)
            bridge(terminal, landings[CORE_METAL])
            drops.append(landings[DIODE_METAL])
        width = route.frame.rule_dbu('width', DIODE_METAL)
        half = width // (2 * route.grid) * route.grid
        spine = route.add(DIODE_METAL, (column-half, min(r.y1 for r in drops), column-half+width,
                                       max(r.y2 for r in drops)))
        route.drops[net].append(spine)
    return labels


def pad_layout(circuit, stacks, root):
    order = CELLS[circuit.name].pin_order

    def place(frame, shapes, core_pin, landings):
        supply_nets = BANKS[Bank.IO].rails
        route = Routing(frame, shapes, supply_nets=supply_nets)
        u = route.u
        route.drops['PAD'].append(landings[DIODE_METAL])
        net = 'A' if circuit.name == 'IO_OUT_IO' else 'Y'
        core_pin(net, route.core_pin(net, u(55_000 if net == 'A' else 57_000)))
        edge = u(PAD_ACTIVE_EDGE_NM)
        devices = (d for d in circuit.devices if d.model != 'res_poly')
        if mos_row(route, devices, u(6000), u(24_000), pad=True) > edge:
            raise ValueError('MOS row exceeds the frame allocation')
        local = poly_stacks(route, stacks, x=u(5000), y=u(30_000), edge=edge,
                            lanes=(u(16_000), u(21_000)), separation=u(440))
        for net, rail, y in zip(supply_nets, SUPPLIES, (23_500, 28_250), strict=True):
            route.supply_bus(net, rail, u(y))
        tracks = route.route((n for n in circuit.domains if n in route.drops), order, first=u(36_500))
        return (*tracks, *local)

    cell = build(circuit.name, root=root, place_active=place)
    if any(r.x1 < 0 or r.y1 < 0 or r.x2 > cell.width or r.y2 > cell.height for r in cell.rectangles):
        raise ValueError(f'{cell.name}: drawing extends beyond its pad frame')
    return cell


def up_layout(circuit, stacks, root):
    frame = Frame(root)
    route = Routing(frame, [])
    u = route.u
    order = CELLS[circuit.name].pin_order
    devices = (d for d in circuit.devices if d.model != 'res_poly')
    mos_row(route, devices, u(4000), u(2000))
    pin_type = frame.inputs.layers[CORE_METAL]['purposes']['pin']
    via, = (r for r in route.vias[DIODE_METAL] if route.metals.get(r.layer) == 'metal3')
    first = route.center(via)[0] - via.x1
    terminals = tuple(Pin(net, (Port(CORE_METAL, replace(route.core_pin(net, first + u(600*i)),
                                                       datatype=pin_type)),))
                      for i, net in enumerate(order))
    local = poly_stacks(route, stacks, x=u(6000), y=u(15_000), edge=u(UP_WIDTH_NM),
                        lanes=(u(3650), u(16_000)), separation=u(235))
    nets = ('A', *(n for n in circuit.domains if n != 'A' and n in route.drops))
    tracks = route.route(nets, order, first=u(3800))
    width = max(r.x2 for r in route.shapes)
    if width >= u(UP_WIDTH_NM):
        raise ValueError('IO_UP exceeds the shifter placement pitch')
    height = max(r.y2 for r in route.shapes)
    labels = (*pin_labels(terminals, frame.inputs), *tracks, *local)
    return Cell(circuit.name, width, height, tuple(route.shapes), labels, terminals)


def master(name, *, root=ROOT):
    schematic, stacks = circuit(name, root)
    return up_layout(schematic, stacks, root) if name == 'IO_UP' else pad_layout(schematic, stacks, root)


def inventory(name, root=ROOT):
    schematic, _ = circuit(name, root)
    counts = Counter(d.model for d in schematic.devices)
    counts.update(clamp.kind for clamp in CELLS[name].clamps)
    return dict(counts)


def cards(name, root=ROOT, *, spice=False):
    schematic, _ = circuit(name, root)
    contracts = all_contracts(root)
    spec = CELLS[name]
    if not spec.clamps:
        return render(schematic, contracts, cdl=not spice, root=root)
    clamps = tuple(Diode(rail, clamp.kind, clamp.anode, clamp.cathode, DIODE_W_NM, DIODE_L_NM)
                   for rail, clamp in zip(SUPPLIES, spec.clamps, strict=True))
    cell = Cell(name, 0, 0, (), (), tuple(Pin(net, ()) for net in spec.pin_order), clamps)
    text = cdl(cell)
    lines = (device_line(d, contracts, cdl=not spice, root=root) for d in schematic.devices)
    end = f'.ends {cell.name}'
    return text.replace(end, '\n'.join((*lines, end)))


def install(library, *, root=ROOT):
    """Replace the three masters in the private IO library used by the die."""
    path = library/'libs.ref'/active.LIBRARY
    cells = {name: master(name, root=root) for name in NAMES}
    cdls = {}
    for view in ('gds', 'cdl', 'spice', 'lef'):
        aggregate = path/view/f'{active.LIBRARY}.{view}'
        if view == 'lef':
            all_cells = (cells[name] if name in cells else active.master(name, root=root) for name in active.SPECS)
            aggregate.write_text(lef(all_cells, root=root, specs=active.DIMENSIONS, uses=active.USES, cdls=cdls))
        for name, cell in cells.items():
            dest = path/view/f'{name}.{view}'
            if view == 'gds':
                write_gds(cell, dest, root=root, library=active.LIBRARY)
            elif view == 'lef':
                dest.write_text(lef((cell,), root=root, specs=active.DIMENSIONS, uses=active.USES, cdls=cdls))
            else:
                dest.write_text(cards(name, root, spice=view == 'spice'))
        if view == 'cdl':
            cdls = {name: (path/view/f'{name}.cdl').read_text() for name in active.SPECS}
            aggregate.write_text(''.join(cdls.values()))
