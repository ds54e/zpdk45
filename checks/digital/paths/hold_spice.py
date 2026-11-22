# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Same-edge routed transients and whole-slice hold margin search."""

from dataclasses import asdict
from math import isfinite

from generators.digital.liberty.bench import bisect_constraint
from .hold_vector import comb_arcs, combinational_drivers
from .slice import Circuit, audit_network, make_network, validate_path_wiring
from .spice import LAUNCH, wave
from .vector import side_pins

STOP = 3000.
BEFORE = 1500.
Q = 'capture/Q'
CLK = 'capture/CLK'


def clock_wave(slew, at, *, capture=False):
    # Sample the initial D plateau after the launchers have settled their
    # first value, then reopen the latch before preparing the pre-edge D.
    if capture:
        # Allow both initialization ramps to finish at large routed clock slews.
        events = [(800., True), (800. + max(100., 2. * slew), False)]
    else:
        events = [(500., True), (650., False), (1000., True), (1200., False)]
    return wave(0, [*events, (at, True)], slew, STOP)


def data_wave(before, after, slew, at, *, port=False):
    if port:
        return wave(after, [(1000., bool(before)), (at, bool(after))], slew, STOP)
    return wave(after, [(750., bool(before)), (1350., bool(after))], slew, STOP)


def captured(trace, rising):
    """Return the clock-to-Q push-out observable and settled functional state."""
    clock, _ = trace.edge(CLK, True, BEFORE, STOP)
    prev, final = trace.at(Q, BEFORE), trace.samples[-1][trace.columns[Q]]
    wanted = int(rising)
    if (prev >= .8 if rising else prev <= .2):
        raise ValueError('Capture Q was already in its intended state before the tested edge')
    if not (prev <= .2 if rising else prev >= .8):
        raise ValueError('Capture Q did not initialize')
    correct = final >= .8 if rising else final <= .2
    wrong = final <= .2 if rising else final >= .8
    crossings = trace.crossings(Q, .5, rising, clock, STOP)
    back = trace.crossings(Q, .5, not rising, clock, STOP)
    delay = crossings[0]-clock if correct and crossings else None
    return dict(delay_ps=delay, correct=correct, wrong=wrong, observed_bit=wanted if correct
                else 1-wanted if wrong else None, output_crossings=len(crossings)+len(back))


def hold_search(trial, *, guess=None):
    """Find the latest passing capture offset using the characterization rule."""
    early, nominal = trial(-384.), trial(-256.)
    delays = [row['delay_ps'] for row in (early, nominal)]
    limit = hold_limit(delays)

    def passes(offset):
        delay = trial(offset)['delay_ps']
        return delay is not None and 0 < delay <= limit

    start, end = -256., 512.
    if guess is not None:
        candidate = max(start, guess-16.)
        if candidate < end and passes(candidate):
            start = candidate
        candidate = min(end, guess+16.)
        if candidate > start and not passes(candidate):
            end = candidate
    bracket = bisect_constraint(lambda lead: passes(-lead), -end, -start)
    at_nominal = trial(0.)
    late = trial(512.)
    return dict(margin_ps=-bracket['estimate_ps'], last_pass_ps=-bracket['pass_ps'],
                first_fail_ps=-bracket['fail_ps'], maximum_delay_ps=limit,
                baseline_delay_ps=delays[1], actual=at_nominal, late=late,
                status='passes' if passes(0.) else 'fails',
                late_status='fails' if not passes(512.) else 'passes')


def hold_limit(delays):
    if (any(v is None or not isfinite(v) or v <= 0 for v in delays)
            or abs(delays[0]-delays[1]) > 1.):
        raise ValueError('Unsettled hold reference')
    return 1.2*delays[1]


def pulse_search(trial, latency, sta_arrival):
    """Find the first sampled failure when D returns to its pre-edge bit."""
    early, nominal = trial(-384.), trial(-256.)
    limit = hold_limit([early['delay_ps'], nominal['delay_ps']])

    def passes(offset):
        delay = trial(offset)['delay_ps']
        return delay is not None and 0 < delay <= limit

    actual = trial(0.)
    intervals = [row['departure_window_ps'] for row in (early, nominal, actual)
                 if row['departure_window_ps']]
    if intervals:
        start = min(window[0] for window in intervals) - latency - 16.
        end = max(window[1] for window in intervals) - latency + 16.
    else:
        start, end = sta_arrival - latency - 20., sta_arrival - latency + 20.
    nominal_passes = passes(0.)
    grid = sorted({0., start, end, *(start+i*6. for i in range(1, int((end-start)/6.)+1))})
    if nominal_passes:
        grid = [offset for offset in grid if offset >= 0.]
    else:
        grid = [offset for offset in grid if -256. < offset <= 0.]
    result = dict(margin_ps=None, actual=actual, status='passes' if nominal_passes else 'fails',
                  maximum_delay_ps=limit, baseline_delay_ps=nominal['delay_ps'],
                  scanned_offsets_ps=[], sweep='6 ps pulse scan with 1 ps failure bracket')
    prior = 0. if nominal_passes else -256.
    for offset in grid:
        result['scanned_offsets_ps'].append(offset)
        if passes(offset):
            prior = offset
            continue
        bounds = bisect_constraint(lambda lead: passes(-lead), -offset, -prior)
        result.update(margin_ps=-bounds['estimate_ps'], last_pass_ps=-bounds['pass_ps'],
                      first_fail_ps=-bounds['fail_ps'])
        break
    return result


class HoldSlice:
    def __init__(self, design, path, liberty, spef, nets, port_loads, stimulus,
                 *, side_loads=True, capture_load=True, port_stimulus=None, clock_branch=False):
        validate_path_wiring(design, path, liberty)
        self.design, self.path, self.stimulus = design, path, stimulus
        self.liberty, self.spef, self.nets, self.port_loads = liberty, spef, nets, port_loads
        start, end = path.data[0], path.data[-1]
        self.launch, self.capture = start.instance, end.instance
        self.clock = path.capture_clock[-1] if self.capture else None
        self.clock_root = (path.capture_clock or path.launch_clock)[0]
        self.capture_load = capture_load
        self.port_stimulus = port_stimulus
        self.clock_branch = clock_branch
        self.drivers = {net: pin for net, terminals in nets.items()
                        for pin, kind in terminals.items() if kind == 'output'}
        self.edges = {design.signal(point.pin): point.rising for point in path.data}
        self.data_drivers = {point.pin for point in path.data
                             if point.port in ('Q', 'Y') or point == start}
        self.networks, self.cells, self.ports, self.clocks = {}, set(), {}, set()
        self.connections, self.fixed = {}, {}
        self.launch_data = {}
        self.side_loads = set()

        for point in path.data:
            if point.instance and point.pin != end.pin:
                self.cells.add(point.instance)
            if point.pin not in self.data_drivers:
                self.connect(point.pin)
        if self.launch:
            self.launch_data[self.launch] = int(not start.rising), int(start.rising)
            if clock_branch:
                self.connect_clock(self.launch)
        else:
            self.ports[start.pin] = (start.time_ps-path.origin_ps, start.slew_ps,
                                     (int(not start.rising), int(start.rising)))

        self.attach_side_logic()
        if side_loads:
            for driver in sorted(self.data_drivers):
                for terminal in nets[design.signal(driver)]:
                    name, _, pin = terminal.rpartition('/')
                    if (pin == 'D' and name not in (self.launch, self.capture)
                            and 'CLK' in design.instances[name].pins):
                        scripted = self.launch_data.pop(name, None)
                        self.side_loads.add(terminal)
                        self.cells.add(name)
                        self.connect(terminal)
                        self.connect_clock(name)
                        if scripted is None:
                            self.add_driver(f'{name}/Q', True)
        for driver in sorted(self.data_drivers):
            net = design.signal(driver)
            self.add_driver(driver, self.edges[net])
        for point in path.data:
            if point.pin in self.networks and point.load_ff is not None:
                estimate = self.networks[point.pin].total_ff
                if abs(estimate-point.load_ff) > .00002:
                    raise ValueError(f'STA and slice loads differ at {point.pin}: {estimate} vs {point.load_ff}')
        if self.capture:
            expected_q = bool(stimulus.proof.get('data_before', not end.rising))
            self.capture_q = self.network(f'{self.capture}/Q', expected_q, set())
            if clock_branch:
                self.capture_networks = [self.network(a.pin, a.rising, {b.pin})
                                         for a, b in zip(path.capture_clock, path.capture_clock[1:])
                                         if a.instance != b.instance]
        else:
            self.capture_q = None

    def connect(self, terminal):
        net = self.design.signal(terminal)
        driver = self.drivers.get(net, net)
        self.connections.setdefault(driver, set()).add(terminal)

    def network(self, driver, rising, retained):
        network = make_network(self.design, self.liberty, self.spef, self.nets, driver,
                               rising, retained, self.port_loads)
        audit_network(network, self.design, self.liberty, self.spef,
                      self.nets[network.net], retained, self.port_loads)
        return network

    def add_driver(self, driver, rising):
        retained = self.connections.get(driver, set())
        if self.capture and not self.capture_load:
            retained = retained - {self.path.data[-1].pin}
        self.networks[driver] = self.network(driver, rising, retained)

    def connect_clock(self, name):
        terminal = f'{name}/CLK'
        self.connect(terminal)
        root = self.clock_root.pin
        while self.design.signal(terminal) != root:
            net = self.design.signal(terminal)
            driver = self.drivers[net]
            instance = driver.rsplit('/', 1)[0]
            if instance in self.clocks:
                break
            pins = self.design.instances[instance].pins
            if set(pins) != {'A', 'Y', 'VDD', 'VSS'}:
                raise ValueError(f'Unsupported routed clock branch at {instance}')
            self.clocks.add(instance)
            terminal = f'{instance}/A'
            self.connect(terminal)

    def attach_side_logic(self):
        design, stimulus = self.design, self.stimulus
        drivers = combinational_drivers(design)
        changing = stimulus.changes
        for net, (_, bit) in changing.items():
            driver = self.drivers.get(net)
            if driver and driver in self.data_drivers:
                continue
            self.edges[net] = bool(bit)
            self.data_drivers.add(driver or net)
            if net in drivers:
                self.cells.add(drivers[net])
            elif driver:
                name = driver.rsplit('/', 1)[0]
                self.cells.add(name)
                self.launch_data[name] = changing[net]
                self.connect_clock(name)
            else:
                # Divider modulus bits share the same min input delay and slew.
                # For a register path the canonical min port timing supplies these.
                if self.port_stimulus is None:
                    raise ValueError(f'Missing constrained same-edge port stimulus for {net}')
                delay, slew = self.port_stimulus
                self.ports[net] = (delay, slew, changing[net])

        for arc in comb_arcs(self.path):
            for pin, net in side_pins(design, arc).items():
                terminal = f'{arc.sink.instance}/{pin}'
                if net in changing:
                    self.connect(terminal)
                else:
                    self.fixed[terminal] = (net, stimulus.fixed[net])
        path_cells = {arc.sink.instance for arc in comb_arcs(self.path)}
        for net in changing.keys() & drivers.keys():
            name = drivers[net]
            if name in path_cells:
                continue
            for pin, source in design.instances[name].pins.items():
                terminal = f'{name}/{pin}'
                if pin in ('Y', 'VDD', 'VSS'):
                    continue
                if source in changing or source in self.edges:
                    self.connect(terminal)
                else:
                    self.fixed[terminal] = (source, stimulus.fixed[source])

    def capture_clock_node(self, circuit, offset, lumped):
        if not self.clock_branch:
            node = circuit.node(CLK)
            circuit.voltage(node, clock_wave(self.clock.slew_ps,
                            LAUNCH+self.path.capture_latency_ps+offset, capture=True))
            return node
        # A second copy of the capture branch moves the clock without changing
        # launch, including for a register whose D path returns to itself.
        # Receivers outside this copy contribute Liberty loads.
        nodes = {}
        for net in self.capture_networks:
            actual = circuit.emit_network(net, lumped=lumped, namespace='capture clock')
            nodes.update((pin, actual[pin]) for pin in (net.driver, *net.retained))
        root = self.path.capture_clock[0]
        circuit.voltage(nodes[root.pin], clock_wave(root.slew_ps,
                        LAUNCH+root.time_ps-self.path.capture_origin_ps+offset, capture=True))
        for arc in self.path.clock_arcs[1]:
            name = arc.sink.instance
            inst = self.design.instances[name]
            if set(inst.pins) != {'A', 'Y', 'VDD', 'VSS'}:
                raise ValueError(f'Unsupported routed capture clock buffer {name}')
            circuit.cell(inst.master, tuple(pin if pin in ('VDD', 'VSS') else nodes[f'{name}/{pin}']
                                           for pin in self.design.pin_order[inst.master]))
        return nodes[self.clock.pin]

    def circuit(self, offset, lumped):
        circuit, nodes = Circuit(), {}
        root = self.clock_root.pin
        clock_drivers = [root, *(f'{name}/Y' for name in sorted(self.clocks))] if root in self.connections else []
        networks = dict(self.networks)
        for driver in clock_drivers:
            networks[driver] = self.network(driver, True, self.connections[driver])
        terminal_loads = {terminal for terminals in self.connections.values() for terminal in terminals}
        for driver, network in networks.items():
            actual = circuit.emit_network(network, lumped=lumped)
            for terminal in (driver, *(actual.keys() & terminal_loads)):
                nodes[terminal] = actual[terminal]
        driven = set()
        for terminal, (net, bit) in self.fixed.items():
            nodes[terminal] = node = circuit.node(('fixed', net))
            if node not in driven:
                circuit.voltage(node, bit)
                driven.add(node)
        for port, (delay, slew, bits) in self.ports.items():
            circuit.voltage(nodes[port], data_wave(*bits, slew, LAUNCH+delay, port=True))
        if clock_drivers:
            point = self.clock_root
            circuit.voltage(nodes[root], clock_wave(point.slew_ps, LAUNCH+point.time_ps-self.path.origin_ps))
        capture_node = nodes[self.path.data[-1].pin]
        for name in sorted(self.cells | self.clocks):
            instance = self.design.instances[name]
            if 'RN' in instance.pins:
                nodes[f'{name}/RN'] = 'VDD'
            if name == self.launch and not self.clock_branch:
                point = self.path.launch_clock[-1]
                nodes[point.pin] = circuit.node(point.pin)
                circuit.voltage(nodes[point.pin], clock_wave(point.slew_ps,
                                                            LAUNCH+point.time_ps-self.path.origin_ps))
            if name in self.launch_data:
                terminal = f'{name}/D'
                drive = circuit.node(('launch fixture', terminal))
                circuit.voltage(drive, data_wave(*self.launch_data[name], 40., LAUNCH))
                actual = {p: nodes[f'{name}/{p}'] for p in instance.pins
                          if p not in ('D', 'VDD', 'VSS')}
                actual['D'] = drive
            else:
                actual = {p: nodes[f'{name}/{p}'] for p in instance.pins if p not in ('VDD', 'VSS')}
            order = self.design.pin_order[instance.master]
            circuit.cell(instance.master, tuple(pin if pin in ('VDD', 'VSS') else actual[pin]
                                               for pin in order))
        if self.capture:
            pin = self.path.data[-1]
            cq = circuit.emit_network(self.capture_q, lumped=lumped, namespace='capture')[self.capture_q.driver]
            ck = self.capture_clock_node(circuit, offset, lumped)
            cd = capture_node
            if not self.capture_load:
                follower = circuit.node('capture replay')
                circuit.lines.append(f'Ecapture {follower} 0 {cd} 0 1')
                cd = follower
            if 'data_before' in self.stimulus.proof:
                # This series source is a zero-volt short throughout the test
                # window. During initialization it sets Q to the opposite bit.
                initial = circuit.node('capture initialization')
                sense = circuit.node('capture D')
                circuit.voltage(initial, wave(1, [(900., False)], 20., STOP))
                bit = self.stimulus.proof['data_before']
                circuit.lines.append(f'Bcapture {sense} {cd} V='
                                     f'(1-{bit}-v({cd})/v(VDD))*v({initial})')
                cd = sense
            plugs = dict(Q=cq, CLK=ck, D=cd, RN='VDD', VDD='VDD', VSS='VSS')
            circuit.cell(pin.master, tuple(plugs[p] for p in self.design.pin_order[pin.master]))
            nodes.update({Q: cq, CLK: ck})
        return circuit, nodes

    def audit(self):
        return [dict(asdict(net), retained=sorted(net.retained), total_liberty_ff=net.total_ff)
                for net in self.networks.values()]
