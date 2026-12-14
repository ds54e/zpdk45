# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble a checked electrical slice with one load per routed receiver."""

from dataclasses import asdict, dataclass, field
import math

from .physical import Wire, checked_wire, reject_if
from .vector import side_pins


@dataclass(frozen=True)
class Load:
    terminal: str
    kind: str
    ff: float


@dataclass
class CoupledWire(Wire):
    """A routed wire whose extraction also gives its coupling capacitance (fF) per node.

    The coupling belongs to the same extraction as the resistors and ground capacitors, so
    the audit and the measured network cannot describe different circuits.
    """
    coupling: dict[str, float] = field(default_factory=dict)


@dataclass
class Network:
    net: str
    driver: str
    rising: bool
    retained: set[str]
    resistors: list[tuple[str, str, float]]
    wire_caps: dict[str, float]
    loads: list[Load]
    annotated: bool
    # Node to coupling capacitance in fF, taken from the extraction of the routed wire. It is
    # empty when the extraction has none (the placement SPEF carries no coupling). Like OpenSTA
    # with a coupling reduction factor of 1, the total and the SPICE circuit count it once, as
    # capacitance to ground at its node. The ground capacitors in `wire_caps` exclude it.
    coupling_caps: dict[str, float] = field(default_factory=dict)

    @property
    def total_ff(self):
        return (sum(self.wire_caps.values()) + sum(self.coupling_caps.values()) + sum(load.ff for load in self.loads))


def receiver_load(liberty, design, terminal, direction, rising, retained, port_loads):
    if direction == 'port':
        return Load(terminal, 'SDC output', port_loads.get(terminal, 0.))
    if direction != 'input':
        raise ValueError(f'Unexpected extra driver {terminal}')
    name, pin = terminal.rsplit('/', 1)
    cap = liberty.pin_load_ff(design.instances[name].master, pin, rising)
    if not math.isfinite(cap) or cap < 0:
        raise ValueError(f'Invalid Liberty pin capacitance at {terminal}')
    return Load(terminal, 'transistor' if terminal in retained else 'Liberty', cap)


def finite_number(value):
    """True for a real int or float that is finite as a float (a huge int is not)."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def checked_coupling(net, caps, nodes):
    """Return a validated copy of the coupling capacitance (fF) of the nodes of one net.

    A missing field is not an empty record: it must be a dict, which may be empty.
    """
    if not isinstance(caps, dict):
        raise ValueError(f'Coupling capacitance of {net} must map nodes to fF')
    result = {}
    for node, ff in caps.items():
        if node not in nodes:
            raise ValueError(f'Coupling capacitance of {net} names unknown node {node}')
        if not finite_number(ff) or ff < 0:
            raise ValueError(f'Invalid coupling capacitance at {node} on {net}')
        result[node] = float(ff)
    return result


def wire_coupling(wire):
    """The coupling record of the extraction of one wire; `{}` for an uncoupled extraction.

    The field is returned as it is, so `checked_coupling` rejects a malformed one."""
    return getattr(wire, 'coupling', {}) if wire else {}


def network_nodes(terminals, wire):
    nodes = set(terminals)
    if wire:
        nodes.update(wire.capacitors)
        nodes.update(end for a, b, _ in wire.resistors for end in (a, b))
    return nodes


def make_network(design, liberty, spef, nets, driver, rising, retained, port_loads):
    net = design.signal(driver)
    terminals = nets[net]
    wire = checked_wire(net, driver, terminals, spef, design=design)
    if not retained <= terminals.keys() - {driver}:
        raise ValueError(f'Retained receivers differ from the routed CDL on {net}')
    loads = [receiver_load(liberty, design, terminal, direction, rising, retained, port_loads)
             for terminal, direction in sorted(terminals.items()) if terminal != driver]
    coupled = checked_coupling(net, wire_coupling(wire), network_nodes(terminals, wire))
    return Network(net, driver, rising, set(retained), list(wire.resistors) if wire else [],
                   dict(wire.capacitors) if wire else {}, loads, wire is not None, coupled)


def audit_network(network, design, liberty, spef, terminals, retained, port_loads):
    """Check the electrical ledger against independent input records before emission."""
    net, driver = network.net, network.driver
    if design.signal(driver) != net or network.retained != retained:
        raise ValueError(f'Slice wiring differs from routed CDL on {net}')
    wire = checked_wire(net, driver, terminals, spef, design=design)
    if (network.annotated != (wire is not None)
            or network.resistors != (wire.resistors if wire else [])
            or network.wire_caps != (wire.capacitors if wire else {})):
        raise ValueError(f'Slice wire elements differ from SPEF on {net}')
    expected_coupling = checked_coupling(net, wire_coupling(wire), network_nodes(terminals, wire))
    if checked_coupling(net, network.coupling_caps, expected_coupling.keys()) != expected_coupling:
        raise ValueError(f'Slice coupling capacitance differs from the extraction on {net}')
    if sorted(load.terminal for load in network.loads) != sorted(terminals.keys() - {driver}):
        raise ValueError(f'Slice must account for each routed receiver exactly once on {net}')
    for load in network.loads:
        expected = receiver_load(liberty, design, load.terminal, terminals[load.terminal],
                                 network.rising, retained, port_loads)
        if load != expected:
            raise ValueError(f'Incorrect slice load kind or capacitance at {load.terminal}')


def validate_path_wiring(design, path, liberty):
    """Check every STA point, cell traversal and wire traversal against the CDL."""
    end = path.data[-1]
    reject_if(end.instance and end.port != 'D', f'Capture endpoint must be D: {end.pin}')
    for points in (path.launch_clock, (*path.launch_clock[-1:], *path.data), path.capture_clock):
        for point in points:
            if not point.instance:
                if point.master not in ('in', 'out') or point.pin not in design.ports:
                    raise ValueError(f'Invalid timed port {point.pin}')
            elif design.instances[point.instance].master != point.master:
                raise ValueError(f'Timing master differs from routed CDL at {point.pin}')
            design.signal(point.pin)
        for a, b in zip(points, points[1:]):
            if a.instance and a.instance == b.instance and a.port not in ('Q', 'Y'):
                if (liberty.pin(a.master, a.port).attrs['direction'] != 'input'
                        or liberty.pin(b.master, b.port).attrs['direction'] != 'output'):
                    raise ValueError(f'Unexpected timing arc {a.pin} to {b.pin}')
            else:
                if design.signal(a.pin) != design.signal(b.pin) or a.rising != b.rising:
                    raise ValueError(f'Timing link differs from routed CDL: {a.pin} to {b.pin}')
                if (a.instance and liberty.pin(a.master, a.port).attrs['direction'] != 'output'
                        or b.instance and liberty.pin(b.master, b.port).attrs['direction'] != 'input'
                        or not b.instance and b.master != 'out'):
                    raise ValueError(f'Timing link does not join a driver to a receiver: {a.pin} to {b.pin}')


@dataclass
class PathSlice:
    networks: dict[str, Network]
    cells: dict[str, tuple[str, tuple[str, ...]]]
    sources: dict[str, str]
    capture_q: str


def joined_nodes(network):
    """Map every node of a network to the representative of the nodes a zero-ohm resistor joins.

    The route writer emits a zero-ohm resistor for coincident terminals. The representative is the
    driver for the driver's group and the smallest name otherwise, so the mapping is stable.
    """
    nodes = {network.driver, *network.wire_caps, *network.coupling_caps, *(load.terminal for load in network.loads)}
    nodes.update(end for a, b, _ in network.resistors for end in (a, b))
    parents = {node: node for node in nodes}

    def find(node):
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    for a, b, ohms in network.resistors:
        if not ohms:
            first, second = sorted((find(a), find(b)))
            parents[second] = first
    groups = {}
    for node in nodes:
        groups.setdefault(find(node), []).append(node)
    representative = {}
    for members in groups.values():
        name = network.driver if network.driver in members else min(members)
        representative.update(dict.fromkeys(members, name))
    return representative


def card_audit(network):
    """The network audit record of a measured comparison, as the STA card evaluates it.

    The card solves an RC tree and refuses a zero-ohm resistor, and it holds the driver node ideal.
    Nodes joined by a zero-ohm resistor are one electrical node, so the record names that node once
    (every resistor whose ends share a node is dropped, whether a zero-ohm alias or a bookkeeping
    resistor from a node to itself, so no edge of the record is a loop; capacitances add). A receiver joined to the driver
    has no wire delay: it is listed under `root_loads` with its capacitance, which the ideal driver
    holds, and not among the sinks. Ground and coupling capacitance, receiver loads and the total
    are unchanged, and every terminal keeps its name in `receiver`. A network with no zero-ohm
    resistor is recorded as it is.
    """
    joined = joined_nodes(network)
    root = joined[network.driver]

    def summed(caps):
        merged = {}
        for node, ff in caps.items():
            merged[joined[node]] = merged.get(joined[node], 0.) + ff
        return merged

    def load_record(load, **extra):
        return dict(asdict(load), **extra)

    sinks, root_loads = [], []
    for load in network.loads:
        node = joined[load.terminal]
        (root_loads if node == root else sinks).append(load_record(load, terminal=node, receiver=load.terminal))
    return dict(net=network.net, driver=network.driver, rising=network.rising, retained=sorted(network.retained),
                resistors=[[joined[a], joined[b], ohms] for a, b, ohms in network.resistors
                           if joined[a] != joined[b]],
                wire_caps=summed(network.wire_caps), loads=sinks, root_loads=root_loads,
                annotated=network.annotated, coupling_caps=summed(network.coupling_caps),
                total_liberty_ff=network.total_ff)


class Circuit:
    """Turns checked symbolic pins and RC nodes into safe SPICE node names."""

    def __init__(self):
        self.nodes = {}
        self.lines = []

    def node(self, key):
        return self.nodes.setdefault(key, f'n{len(self.nodes)+1}')

    def emit_network(self, network, *, lumped, namespace=None):
        # A zero-ohm resistor joins terminals at one electrical node (the route writer emits it
        # for coincident terminals): they share one SPICE node and keep their own identity.
        joined = joined_nodes(network)
        root = self.node((namespace, network.net, joined[network.driver]))
        actual = {node: root if lumped or not network.annotated else self.node((namespace, network.net, joined[node]))
                  for node in sorted(joined)}
        if not lumped:
            for a, b, ohms in network.resistors:
                # Same-node bookkeeping resistors (the placement exporter) and zero-ohm aliases
                # join one node: nothing to emit.
                if actual[a] != actual[b]:
                    self.lines.append(f'R{len(self.lines)} {actual[a]} {actual[b]} {ohms:.15g}')
        for node, ff in network.wire_caps.items():
            self.cap(actual[node], ff)
        # Coupling counts once, as capacitance to ground at its node, as OpenSTA does with a
        # coupling reduction factor of 1. The ground capacitors above do not include it.
        for node, ff in network.coupling_caps.items():
            self.cap(actual[node], ff)
        for load in network.loads:
            if load.kind != 'transistor':
                self.cap(actual[load.terminal], load.ff)
        return actual

    def cap(self, node, ff):
        if ff:
            self.lines.append(f'C{len(self.lines)} {node} 0 {ff:.15g}f')

    def cell(self, master, pins):
        self.lines.append(f'X{len(self.lines)} ' + ' '.join((*pins, master)))

    def voltage(self, node, waveform):
        self.lines.append(f'V{len(self.lines)} {node} 0 {waveform}')


def scan_select_can_tie_low(design, nets, net, *, undriven):
    """Trace an omitted scan driver through noninverting buffers to a low tie."""
    seen = set()
    while net != 'VDD' and net not in seen:
        seen.add(net)
        drivers = [pin for pin, kind in nets.get(net, {}).items() if kind == 'output']
        if not drivers:
            return net == 'VSS' or undriven
        if len(drivers) != 1:
            return False
        name, pin = drivers[0].rsplit('/', 1)
        cell = design.instances[name]
        if pin == 'Y' and cell.master == 'TIELO':
            return True
        if pin != 'Y' or cell.master not in ('BUF_X1', 'BUF_X2', 'BUF_X4', 'BUF_X8',
                                              'CLKBUF_X1', 'CLKBUF_X2', 'CLKBUF_X4'):
            return False
        # An undriven SE can default low, but a buffer input must be proven low.
        net, undriven = cell.pins['A'], False
    return False


def prepare(design, path, liberty, spef, port_loads, nets, *, clock_branch):
    """Map timed pin-to-pin links to electrical networks with complete fanout."""
    validate_path_wiring(design, path, liberty)
    launch_clk, capture_clk = path.launch_clock[-1].pin, path.capture_clock[-1].pin
    launch, capture = path.data[0].instance, path.data[-1].instance
    reject_if(launch == capture, 'A physical self-capture path requires a different slice stimulus')
    capture_q = f'{capture}/Q'
    output_edges = {point.pin: point.rising for point in path.data if point.load_ff is not None}
    data_drivers = {design.signal(pin): pin for pin in output_edges}
    output_edges[capture_q] = path.data[-1].rising
    sequences = [path.data]
    if clock_branch:
        sequences += [path.launch_clock, path.capture_clock]
        output_edges.update({point.pin: point.rising for sequence in sequences[1:] for point in sequence
                             if point.load_ff is not None})
    links = {pin: set() for pin in output_edges}
    for sequence in sequences:
        for a, b in zip(sequence, sequence[1:]):
            if a.instance == b.instance:
                continue
            if a.pin not in links:
                raise ValueError(f'Missing reported output capacitance at {a.pin}')
            links[a.pin].add(b.pin)
    instances = {point.instance for point in path.data} | {p.instance for seq in sequences[1:] for p in seq if p.instance}
    for instance in instances:
        driver = data_drivers.get(design.instances[instance].pins.get('SI'))
        if driver is not None:
            links[driver].add(f'{instance}/SI')
    networks = {}
    for pin, rising in output_edges.items():
        network = make_network(design, liberty, spef, nets, pin, rising, links[pin], port_loads)
        audit_network(network, design, liberty, spef, nets[network.net], links[pin], port_loads)
        networks[pin] = network
    for point in path.points():
        if point.pin in networks and point.load_ff is not None:
            expected_ff = networks[point.pin].total_ff
            if abs(expected_ff - point.load_ff) > .00002:
                raise ValueError(f'CDL/SPEF/SDC load differs from STA at {point.pin}: '
                                 f'{expected_ff:.9g} vs {point.load_ff:.9g} fF')

    # A side pin on a retained cell may be driven by a cut feedback net. Its
    # detached gate is tied at the side voltage and accounted for once on the
    # original driving network, as a Liberty load instead of a transistor load.
    cells = {}
    sources = {}
    terminals = {pin: driver for driver, network in networks.items() for pin in (driver, *network.retained)}
    if clock_branch:
        root = path.launch_clock[0].pin
        sources[root] = 'clock root'
    else:
        sources[launch_clk] = 'launch clock'
        sources[capture_clk] = 'capture clock'
    driven_d = f'{launch}/D'
    sources[driven_d] = 'launch data'
    for arc in path.data_arcs[1:]:
        for pin, net in side_pins(design, arc).items():
            sources[f'{arc.sink.instance}/{pin}'] = 'side:' + net
    side_sources = set(sources.values())
    for instance in sorted(instances):
        inst = design.instances[instance]
        for pin, net in inst.pins.items():
            terminal = f'{instance}/{pin}'
            if pin == 'RN':
                sources[terminal] = 'released reset'
            elif pin not in ('VDD', 'VSS'):
                attached = terminal in terminals
                side = f'side:{net}'
                if pin == 'SI' and not attached and side in side_sources:
                    sources[terminal] = side
                source = terminal in sources
                if pin == 'SE':
                    undriven = net not in design.ports and side not in side_sources
                    reject_if(attached or source or net in data_drivers
                              or not scan_select_can_tie_low(design, nets, net, undriven=undriven),
                              f'Slice scan select must be tied low at {terminal}')
                elif attached + source != 1 and (pin != 'SI' or attached or source):
                    raise ValueError(f'Expected one slice connection for {terminal}')
        cells[instance] = inst.master, design.pin_order[inst.master]
    return PathSlice(networks, cells, sources, capture_q)


def embed(slice_, *, lumped):
    circuit = Circuit()
    nodes = {}
    for driver, network in slice_.networks.items():
        actual = circuit.emit_network(network, lumped=lumped)
        for terminal in (driver, *network.retained):
            nodes[terminal] = actual[terminal]
    for terminal, source in slice_.sources.items():
        if source != 'clock root':
            nodes[terminal] = circuit.node(('source', source))
    for instance, (master, order) in slice_.cells.items():
        for pin in ('SI', 'SE'):
            if pin in order:
                nodes.setdefault(f'{instance}/{pin}', 'VSS')
        circuit.cell(master, tuple(pin if pin in ('VDD', 'VSS') else nodes[f'{instance}/{pin}'] for pin in order))
    return circuit, nodes
