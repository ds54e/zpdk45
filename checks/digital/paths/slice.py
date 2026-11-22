# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble a checked electrical slice with one load per routed receiver."""

from dataclasses import dataclass
import math

from .physical import checked_wire
from .vector import side_pins


@dataclass(frozen=True)
class Load:
    terminal: str
    kind: str
    ff: float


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

    @property
    def total_ff(self):
        return sum(self.wire_caps.values()) + sum(load.ff for load in self.loads)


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


def make_network(design, liberty, spef, nets, driver, rising, retained, port_loads):
    net = design.signal(driver)
    terminals = nets[net]
    wire = checked_wire(net, driver, terminals, spef, design=design)
    if not retained <= terminals.keys() - {driver}:
        raise ValueError(f'Retained receivers differ from the routed CDL on {net}')
    loads = [receiver_load(liberty, design, terminal, direction, rising, retained, port_loads)
             for terminal, direction in sorted(terminals.items()) if terminal != driver]
    return Network(net, driver, rising, set(retained), list(wire.resistors) if wire else [],
                   dict(wire.capacitors) if wire else {}, loads, wire is not None)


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
    if sorted(load.terminal for load in network.loads) != sorted(terminals.keys() - {driver}):
        raise ValueError(f'Slice must account for each routed receiver exactly once on {net}')
    for load in network.loads:
        expected = receiver_load(liberty, design, load.terminal, terminals[load.terminal],
                                 network.rising, retained, port_loads)
        if load != expected:
            raise ValueError(f'Incorrect slice load kind or capacitance at {load.terminal}')


def validate_path_wiring(design, path, liberty):
    """Check every STA point, cell traversal and wire traversal against the CDL."""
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


class Circuit:
    """Turns checked symbolic pins and RC nodes into safe SPICE node names."""

    def __init__(self):
        self.nodes = {}
        self.lines = []

    def node(self, key):
        return self.nodes.setdefault(key, f'n{len(self.nodes)+1}')

    def emit_network(self, network, *, lumped, namespace=None):
        nodes = {network.driver, *network.wire_caps, *(load.terminal for load in network.loads)}
        nodes.update(end for a, b, _ in network.resistors for end in (a, b))
        root = self.node((namespace, network.net, network.driver))
        actual = {node: root if lumped or not network.annotated else self.node((namespace, network.net, node))
                  for node in sorted(nodes)}
        if not lumped:
            for a, b, ohms in network.resistors:
                # The placement exporter writes some same-node bookkeeping resistors.
                if a != b:
                    self.lines.append(f'R{len(self.lines)} {actual[a]} {actual[b]} {ohms:.15g}')
        for node, ff in network.wire_caps.items():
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


def prepare(design, path, liberty, spef, port_loads, nets, *, clock_branch):
    """Map timed pin-to-pin links to electrical networks with complete fanout."""
    validate_path_wiring(design, path, liberty)
    launch_clk, capture_clk = path.launch_clock[-1].pin, path.capture_clock[-1].pin
    launch, capture = path.data[0].instance, path.data[-1].instance
    if launch == capture:
        raise ValueError('A physical self-capture path requires a different slice stimulus')
    capture_q = f'{capture}/Q'
    output_edges = {point.pin: point.rising for point in path.data if point.load_ff is not None}
    output_edges[capture_q] = path.data[-1].rising
    sequences = [path.data]
    if clock_branch:
        sequences += [path.launch_clock, path.capture_clock]
        output_edges.update({point.pin: point.rising
                             for sequence in sequences[1:] for point in sequence
                             if point.load_ff is not None})
    links = {pin: set() for pin in output_edges}
    for sequence in sequences:
        for a, b in zip(sequence, sequence[1:]):
            if a.instance == b.instance:
                continue
            if a.pin not in links:
                raise ValueError(f'Missing reported output capacitance at {a.pin}')
            links[a.pin].add(b.pin)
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
    terminals = {pin: driver for driver, network in networks.items()
                 for pin in (driver, *network.retained)}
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
    for instance in sorted({point.instance for point in path.data}
                           | {p.instance for seq in sequences[1:] for p in seq if p.instance}):
        inst = design.instances[instance]
        for pin in inst.pins:
            if pin == 'RN':
                sources[f'{instance}/{pin}'] = 'released reset'
            elif pin not in ('VDD', 'VSS'):
                terminal = f'{instance}/{pin}'
                attached = terminal in terminals
                source = terminal in sources
                if attached + source != 1:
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
        circuit.cell(master, tuple(pin if pin in ('VDD', 'VSS') else nodes[f'{instance}/{pin}']
                                   for pin in order))
    return circuit, nodes
