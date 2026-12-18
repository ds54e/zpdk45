# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Passive networks for the power ERC. Voltages, seconds, siemens and farads."""
from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from heapq import heapify, heappop, heappush
from itertools import combinations, product


class Components:
    """Net equivalence with iterative path compression."""

    def __init__(self):
        self.parents = {}

    def find(self, net):
        while net in self.parents:
            parent = self.parents[net]
            self.parents[net] = self.parents.get(parent, parent)
            net = self.parents[net]
        return net

    def join(self, a, b):
        a, b = sorted((self.find(a), self.find(b)))
        if a != b:
            self.parents[b] = a


def pulled_up(connectivity, circuit, boundary, device, terminal, domain, passes):
    """Lower bound on the pin's high level with the pass device off. It can sink into resistors both ways and
    diodes anode to cathode, up to fixed rails; a boundary resistor path without diodes must pull it to its rail
    and a conducting MOS channel on that network withholds the exemption. A diode is an ideal short only while
    its anode is above its cathode, so none sources the pin; at 10/11 of the rail the exemption holds."""
    find, volts = connectivity.wires.find, connectivity.manifest.domains
    fixed = {**dict.fromkeys(connectivity.zero, ()), **connectivity.fixed}  # SPICE ground is a 0 V sink without a domain
    wire, high = find(terminal.net), Fraction(str(volts[domain].maximum))
    links = [(a, b, link) for link in circuit.links if link.nominal
             if (a := find(link.a)) != (b := find(link.b)) and not (a in fixed and b in fixed)]
    diodes = [(a, c) for d in circuit.diode_instances if (a := find(d.anode)) != (c := find(d.cathode))]
    resistive, forward = defaultdict(set), defaultdict(set)
    for a, b, _ in links:
        for graph in (resistive, forward):
            graph[a].add(b)
            graph[b].add(a)
    for a, c in diodes:
        forward[a].add(c)

    def walk(graph):
        seen, todo = set(), [wire]
        while todo:
            if (node := todo.pop()) not in fixed and node not in seen:
                seen.add(node)
                todo.extend(graph[node])
        return seen

    free, pulling = walk(forward), walk(resistive)
    links = [link for link in links if link[0] in free or link[1] in free]
    diodes = [(a, c) for a, c in diodes if a in free]

    def level(node):
        rails = {Fraction(str(max(volts[name].maximum for name in rail.domains))) if rail.power else Fraction(0)
                 for rail in fixed.get(node, ())}
        return rails.pop() if len(rails) == 1 else Fraction(0) if node in connectivity.zero and not rails else None

    for other in circuit.mos:
        if (other is not device and other.instance not in passes and find(other.channel[0]) != find(other.channel[1])
                and any(find(net) in free for net in other.channel)):
            gate = level(find(other.terminals[1].net))
            # A gate at ground holds an NMOS off, and one at the high rail or above holds a PMOS off.
            if gate is None or not (gate == 0 if connectivity.polarity(other) == 'nmos' else gate >= high):
                return False
    pulled = any(find(x.net) in pulling and any(rail.power and domain in rail.domains for rail in fixed.get(
        find(y.net), ())) for a, b, ohms in boundary.links if ohms for x, y in ((a, b), (b, a)))
    held = {n for e in links + diodes for n in e[:2] if n in fixed}
    if not pulled or any(abs(link.exponent) > 40 for *_, link in links) or any(level(n) is None for n in held):
        return False
    edges = [(a, b, link.conductance()) for a, b, link in links]
    network = _Network(free, held, edges, [], diodes)
    try:
        solution = _Step(network, 0, require_bias=True).solve({n: level(n) for n in held}, {})
    except NetworkError:
        return False
    return solution[wire] * 11 >= high * 10


class NetworkError(ValueError):
    """The specified ideal circuit has no supported operating point."""


@dataclass
class _Network:
    nodes: set = field(default_factory=set)
    held: set = field(default_factory=set)
    resistors: list = field(default_factory=list)
    capacitors: list = field(default_factory=list)
    diodes: list = field(default_factory=list)


class _Reduction:
    """Factor a passive nodal matrix once for all steps with the same active diodes.

    Eliminate in order of degree. Leaves disappear and series pairs combine
    before any higher-degree node needs a star-to-mesh transformation.
    """

    def __init__(self, free, edges, require_bias):
        near = defaultdict(dict)

        def connect(a, b, weight):
            if a != b and (a in free or b in free):
                near[a][b] = near[b][a] = near[a].get(b, 0) + weight

        for edge in edges:
            connect(*edge)
        self.rows = []
        queue = [(len(near[n]), n) for n in free]
        heapify(queue)
        while queue:
            degree, node = heappop(queue)
            if node not in free or degree != len(near[node]):
                continue
            if require_bias and (not degree or (degree > 2 and len(free) > 60)):
                raise NetworkError('unresolved DC pull-up')
            free.remove(node)
            links = near.pop(node)
            total = sum(links.values())
            # No path to a reference means an arbitrary common-mode voltage.
            # Choose zero on the last node of that floating island.
            self.rows.append((node, total, tuple((n, g / total) for n, g in links.items())))
            for (a, x), (b, y) in combinations(links.items(), 2):
                connect(a, b, x * y / total)
            for other in links:
                del near[other][node]
                if other in free:
                    heappush(queue, (len(near[other]), other))

    def solve(self, levels, injections):
        volts = levels.copy()
        for node, total, weights in self.rows:
            current = injections[node]
            volts[node] = current / total if total else Fraction(0)
            if current:
                for other, ratio in weights:
                    injections[other] += current * ratio
        for node, _, weights in reversed(self.rows):
            volts[node] += sum(ratio * volts[n] for n, ratio in weights)
        return volts


class _Step:
    """Backward Euler companion circuit, or DC with capacitors open.

    Active ideal diodes impose equality by contracting their endpoints.
    A blocking diode can join two different components only, so the active
    edges form a forest with at most one voltage source per tree.
    """

    def __init__(self, net, inverse_dt, require_bias=False):
        self.net = net
        self.require_bias = require_bias
        self.history = [(a, b, c * inverse_dt) for a, b, c in net.capacitors] if inverse_dt else []
        self.edges = net.resistors + self.history
        self.reductions = {}

    def contracted(self, active):
        if active not in self.reductions:
            groups = Components()
            for a, b in active:
                groups.join(a, b)
            root = {n: groups.find(n) for n in self.net.nodes | self.net.held}
            free = {root[n] for n in self.net.nodes} - {root[n] for n in self.net.held}
            edges = ((root[a], root[b], g) for a, b, g in self.edges)
            self.reductions[active] = root, _Reduction(free, edges, self.require_bias)
        return self.reductions[active]

    def reverse_current(self, active, volts, previous):
        """Recover each diode current from KCL on its free side, leaves first."""
        residual = defaultdict(int)
        for edges, state, sign in ((self.edges, volts, 1), (self.history, previous, -1)):
            for a, b, weight in edges:
                current = sign * weight * (state[a] - state[b])
                residual[a] += current
                residual[b] -= current
        tree = defaultdict(set)
        for a, b in active:
            tree[a].add(b)
            tree[b].add(a)
        leaves = [n for n in tree if n not in self.net.held and len(tree[n]) == 1]
        while leaves:
            n = leaves.pop()
            if not tree[n]:
                continue
            parent = tree[n].pop()
            # At a cathode the diode supplies the outgoing passive current.
            if (parent, n) in active:
                if residual[n] < 0:
                    return parent, n
            elif residual[n] > 0:
                return n, parent
            residual[parent] += residual[n]
            tree[parent].remove(n)
            if parent not in self.net.held and len(tree[parent]) == 1:
                leaves.append(parent)
        return None

    def feasible_start(self, levels):
        """Propagate only lower bounds to start the inequality line search."""
        volts = {**dict.fromkeys(self.net.nodes, Fraction(0)), **levels}
        forward = defaultdict(list)
        for a, b in self.net.diodes:
            forward[a].append(b)
        stack = list(levels)
        while stack:
            a = stack.pop()
            for b in forward[a]:
                if volts[a] > volts[b]:
                    if b in levels:
                        raise NetworkError('incompatible held voltages across an ideal diode path')
                    volts[b] = volts[a]
                    stack.append(b)
        return volts

    def solve(self, levels, previous):
        """Minimize the passive quadratic subject to Va <= Vk.

        Move toward the KCL solution until the first diode blocks the
        move. At a feasible solution release any reverse-current branch
        and repeat. Reconsider all switches at every time step.
        """
        active = frozenset()
        start = None
        visited = set()
        while active not in visited:
            visited.add(active)
            root, reduction = self.contracted(active)
            rhs = defaultdict(int)
            for a, b, weight in self.history:
                current = weight * (previous[a] - previous[b])
                rhs[root[a]] += current
                rhs[root[b]] -= current
            solved = reduction.solve({root[n]: v for n, v in levels.items()}, rhs)
            volts = {n: solved[r] for n, r in root.items()}
            blocking = [(a, b) for a, b in self.net.diodes if volts[a] > volts[b]]
            if blocking:
                if start is None:
                    start = self.feasible_start(levels)
                step, diode = min((gap / (gap + volts[a] - volts[b]), (a, b))
                                  for a, b in blocking for gap in (start[b] - start[a],))
                start = {n: v + step * (volts[n] - v) for n, v in start.items()}
                active = active | {diode}
            elif active and (reverse := self.reverse_current(active, volts, previous)):
                start = volts
                active = active - {reverse}
            else:
                return volts
        raise NetworkError('ideal diode active set did not converge')


def _networks(circuit, connectivity):
    """Split at held wires so unrelated capacitors sharing a rail stay independent."""
    find = connectivity.wires.find
    edges = [(find(a), find(b), 'capacitors', c) for a, b, c in circuit.capacitors]
    edges.extend((find(link.a), find(link.b), 'resistors', link) for link in circuit.links if link.nominal)
    edges.extend((find(a), find(b), 'diodes', None) for a, b in circuit.diodes)
    held = set(connectivity.fixed) | connectivity.zero
    held.update(n for n in connectivity.driving if connectivity.swing(n))
    parts = Components()
    for a, b, _, _ in edges:
        if a not in held and b not in held:
            parts.join(a, b)
    networks = defaultdict(_Network)
    for a, b, kind, value in edges:
        if a == b or (a in held and b in held):
            continue
        net = networks[parts.find(b if a in held else a)]
        net.nodes.update({a, b} - held)
        net.held.update({a, b} & held)
        getattr(net, kind).append((a, b) if value is None else (a, b, value))
    for net in networks.values():
        if net.capacitors and net.held:
            if any(abs(link.exponent) > 40 for _, _, link in net.resistors):
                raise NetworkError('resistor conductance outside transient solver range')
            net.resistors = [(a, b, link.conductance()) for a, b, link in net.resistors]
            yield net


@dataclass
class _Response:
    peak: dict
    after_edge: dict
    settled: dict


class _Ramp:
    """Peak response of one connected network to a linear 1 ns supply edge."""

    voltage_places = 24
    settling_dt = Fraction(20, 10**12)

    def __init__(self, net, connectivity):
        self.net = net
        self.sources = {n: connectivity.swing(n) if n not in connectivity.zero else set() for n in net.held}
        self.domains = set().union(*self.sources.values())
        self.zero = dict.fromkeys(net.nodes | net.held, Fraction(0))
        self.steps = {}
        # 5 ps during the edge and 20 ps for 4 ns of charge redistribution.
        # A purely capacitive divider needs only the endpoint.
        self.count = 200 if net.resistors or net.diodes else 1
        self.rising = self.step(Fraction(1, self.count * 10**9))
        if net.resistors:
            self.rc = sum(1 / g for _, _, g in net.resistors) * sum(c for _, _, c in net.capacitors)
        self.results = {}

    def step(self, dt):
        if dt not in self.steps:
            self.steps[dt] = _Step(self.net, 1 / dt)
        return self.steps[dt]

    def levels(self, supplies):
        return {n: max((supplies.get(d, Fraction(0)) for d in domains), default=Fraction(0))
                for n, domains in self.sources.items()}

    def precharges(self, domains):
        """Nonempty subsets that leave at least one of these rails to rise later."""
        if not (self.net.resistors or self.net.diodes):
            return  # A purely capacitive divider is order independent.
        rails = sorted(domains)
        # Bound the search above six rails to single-rail precharges.
        sizes = range(1, len(rails)) if len(rails) <= 6 else (1,)
        for size in sizes:
            yield from combinations(rails, size)

    def peak(self, supplies, steady=(), *, after_edge=False):
        """Charge floating nodes from the first supply edge before applying the next."""
        previous = self.zero
        if steady:
            initial = self.levels({d: supplies[d] for d in steady})
            previous = self.response(self.zero, initial).settled
        response = self.response(previous, self.levels(supplies))
        return response.after_edge if after_edge else response.peak

    def response(self, previous, final):
        """Cache the full peak, peak from the ramp endpoint and final charge state."""
        key = tuple(previous[n] for n in self.zero), tuple(final[n] for n in self.sources)
        if key in self.results:
            return self.results[key]
        initial = {n: previous[n] for n in self.sources}
        peak = previous.copy()
        if initial != final:
            for i in range(1, self.count + 1):
                levels = {n: initial[n] + (v - initial[n]) * i / self.count for n, v in final.items()}
                previous = self.advance(self.rising, levels, previous, peak)
        after_edge = previous.copy()
        if self.net.resistors:
            if initial != final:
                previous = self.settle(final, previous, after_edge)
            for node in self.net.nodes:
                peak[node] = round(max(peak[node], after_edge[node]), self.voltage_places)
                after_edge[node] = round(after_edge[node], self.voltage_places)
        self.results[key] = _Response(peak, after_edge, previous)
        return self.results[key]

    def settle(self, levels, previous, peak):
        """Retain the fine steps through 5 ns, then double the step in blocks.

        A slow branch can appear stationary over a 20 ps step. Wait until
        the step reaches total R times total C before testing convergence.
        Each block reuses one factorization while sampling intermediate peaks.
        """
        step = self.step(self.settling_dt)
        for _ in range(200):
            now = self.advance(step, levels, previous, peak)
            if now == previous:
                break
            previous = now

        dt = self.settling_dt
        resolution = Fraction(1, 10**self.voltage_places)
        # Allow six more doublings beyond the network RC scale. Fail
        # closed if the voltages still move at the reported precision.
        stop = 64 * max(dt, self.rc)
        while dt < stop:
            dt *= 2
            step = self.step(dt)
            for _ in range(24):
                now = self.advance(step, levels, previous, peak)
                if dt >= self.rc and all(abs(now[n] - previous[n]) < resolution for n in self.net.nodes):
                    return now
                if now == previous:
                    break
                previous = now
        raise NetworkError('RC settling did not converge')

    def advance(self, step, levels, previous, peak):
        now = step.solve(levels, previous)
        for node in self.net.nodes:
            # Keep guard digits for floating-node charge so accumulated
            # rounding does not push an on-limit divider above its limit.
            if self.net.resistors:
                now[node] = round(now[node], self.voltage_places + 8)
            peak[node] = max(peak[node], now[node])
        return now


class GateExcitation:
    """Joint, individual and precharged supply envelopes on free wires."""

    def __init__(self, circuit, connectivity):
        domains = connectivity.manifest.domains if connectivity.manifest else {}
        self.maximum = {d: Fraction(str(v.maximum)) for d, v in domains.items()}
        self.nominal = {d: Fraction(str(v.nominal)) for d, v in domains.items()}
        self.peaks = defaultdict(dict)
        self.ramps = {}
        if not circuit.capacitors or not domains:
            return
        for net in _networks(circuit, connectivity):
            ramp = _Ramp(net, connectivity)
            if not ramp.domains:
                continue
            self.ramps.update(dict.fromkeys(net.nodes, ramp))
            for domain in sorted(ramp.domains):
                alone = ramp.peak({domain: self.maximum[domain]})
                self.peaks[domain].update((n, alone[n]) for n in net.nodes)
            cases = [ramp.peak(self.maximum)]
            # Each settled supply may bias the gate at nominal or maximum.
            for settled in ramp.precharges(ramp.domains):
                choices = ({self.nominal[d], self.maximum[d]} for d in settled)
                for voltages in product(*choices):
                    supplies = {**self.maximum, **dict(zip(settled, voltages))}
                    cases.append(ramp.peak(supplies, settled))
            self.peaks[''].update((n, max(case[n] for case in cases)) for n in net.nodes)

    def well_swing(self, wire, ties, foreign=None):
        """Peak with nominal well supplies and the selected foreign rails at maximum."""
        ramp = self.ramps[wire]
        if foreign is None:
            foreign = ramp.domains - ties
        supplies = {d: self.maximum[d] for d in foreign}
        supplies.update((d, self.nominal[d]) for d in ties)
        peak = max(ramp.peak(supplies)[wire], ramp.peak(supplies, ties)[wire])
        # If the well rises last, measure only once it has reached nominal.
        if foreign and ties & ramp.domains:
            peak = max(peak, ramp.peak(supplies, foreign, after_edge=True)[wire])
        for settled in ramp.precharges(foreign):
            # The well can rise with the remaining rails or already be at nominal.
            peak = max(peak, ramp.peak(supplies, settled, after_edge=True)[wire],
                       ramp.peak(supplies, (*settled, *ties))[wire])
        return peak
