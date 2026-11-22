# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Enumerate input histories in the generated MOS switch topology."""
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from itertools import product

from generators.digital.stdcells.generate import topology
from ..config import contracts, stored_value, switch_value


def shared_level(*levels):
    return '+'.join(sorted({source for level in levels for source in level.split('+')}))


@dataclass(frozen=True)
class PreState:
    """A witness in input port order, and its internal node levels."""
    history: tuple[tuple[int, ...], ...]
    levels: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    output: int
    channels: tuple
    driven: tuple[str, ...]
    floating: tuple[tuple[int, ...], ...]

    def charge(self, previous):
        levels = list(self.driven)
        for i, level in enumerate(self.driven):
            if level in ('h', 'l') and not set(previous[i].split('+')) <= {level, level.upper()}:
                # A pass-limited path can move charge without erasing the
                # previous level within the preconditioning plateau.
                levels[i] = shared_level(level, previous[i])
        for component in self.floating:
            # An isolated node retains its previous level. A group shares
            # the union of the levels it contained before being joined.
            shared = shared_level(*(previous[i] for i in component))
            for i in component:
                levels[i] = shared
        return tuple(levels)


def internal_nodes(cell):
    ports, rows = topology(cell)
    return tuple(sorted({node for row in rows for node in row[2:]} - set(ports)))


def connected(start, channels, polarity=None):
    reached = {start}
    while True:
        before = len(reached)
        for _, p, drain, _, source in channels:
            if polarity is not None and p != polarity:
                continue
            if drain in reached or source in reached:
                reached.update((drain, source))
        if len(reached) == before:
            return reached


def conducting(rows, gates):
    return tuple(row for row in rows if gates[row[3]] == int(row[1] == 'n'))


def classify(channels, fixed, nodes, output):
    output_drives = {fixed[n] for n in connected(output, channels) & fixed.keys()}
    if len(output_drives) != 1:
        return None
    indices = {node: i for i, node in enumerate(nodes)}
    driven = ['?'] * len(nodes)
    floating = []
    for i, node in enumerate(nodes):
        reached = connected(node, channels)
        drivers = reached & fixed.keys()
        if drivers:
            levels = {fixed[driver] for driver in drivers}
            if len(levels) != 1:
                return None
            level, = levels
            # An nMOS-only route passes a strong zero, a pMOS-only route
            # passes a strong one. A complementary transmission gate has
            # a strong route in either direction.
            strong = connected(node, channels, 'p' if level else 'n') & drivers
            driven[i] = ('H' if level else 'L') if strong else ('h' if level else 'l')
        else:
            component = tuple(sorted(indices[n] for n in reached))
            if i == component[0]:
                floating.append(component)
    return Snapshot(output_drives.pop(), channels, tuple(driven), tuple(floating))


def snapshot(rows, inputs, nodes):
    fixed = dict(inputs, VDD=1, VSS=0)
    gates = {g: fixed[g] if g in fixed else switch_value(rows, inputs, g) for _, _, _, g, _ in rows}
    state = classify(conducting(rows, gates), fixed, nodes, 'Y')
    if state is None:
        raise ValueError('Floating output or shorted switch topology')
    return state


@lru_cache(None)
def snapshots(cell):
    ports, rows = topology(cell)
    if 'Y' not in ports or not ports[:-3]:
        raise ValueError('Pre-states require a combinational cell with inputs')
    inputs, nodes = ports[:-3], internal_nodes(cell)
    return {bits: snapshot(rows, dict(zip(inputs, bits)), nodes)
            for bits in product((0, 1), repeat=len(inputs))}


def enumerate_histories(states, roots, successors):
    """Close the finite state graph in breadth-first order."""
    result = {(key, states[key].driven): (key,) for key in roots}
    pending = deque(result)
    while pending:
        key, levels = pending.popleft()
        for next_key in successors[key]:
            next_state = (next_key, states[next_key].charge(levels))
            if next_state not in result:
                result[next_state] = (*result[key, levels], next_key)
                pending.append(next_state)
    return result


@lru_cache(None)
def reachable(cell):
    """Start from DC at every input vector, trying single-pin changes first."""
    states = snapshots(cell)
    successors = {
        bits: sorted((other for other in states if other != bits),
                     key=lambda other: (sum(a != b for a, b in zip(bits, other)), other))
        for bits in states
    }
    return enumerate_histories(states, states, successors)


def arc_vectors(cell, arc, rising):
    pins = topology(cell)[0][:-3]
    pin, side = arc['source'], arc['side']
    if (type(rising) is not bool or pin not in pins or set(side) != set(pins) - {pin}
            or any(type(bit) is not int or bit not in (0, 1) for bit in side.values())):
        raise ValueError('Invalid combinational edge or side inputs')
    before = tuple(int(not rising) if p == pin else side[p] for p in pins)
    after = tuple(int(rising) if p == pin else side[p] for p in pins)
    states = snapshots(cell)
    start, end = states[before].output, states[after].output
    if start == end or arc['positive'] != (bool(end) == rising):
        raise ValueError('Controlling or incorrectly directed arc')
    return before, after


def pre_states(cell, arc, rising):
    """Non-default states reachable at the sensitized vector before the edge."""
    before, _ = arc_vectors(cell, arc, rising)
    snapshot = snapshots(cell)[before]
    if not snapshot.floating and not {'h', 'l'}.intersection(snapshot.driven):
        return ()
    return tuple(PreState(history, levels)
                 for (bits, levels), history in reachable(cell).items()
                 if bits == before and len(history) > 1)


@lru_cache(None)
def storage_snapshots(cell):
    """Resolve stable feedback configurations at every external input vector."""
    ports, rows = topology(cell)
    if 'Q' not in ports:
        raise ValueError('Expected a storage output')
    nodes = internal_nodes(cell)
    controls = sorted({row[3] for row in rows} - set(ports))
    indices = tuple(nodes.index(gate) for gate in controls)
    result = {}
    for bits in product((0, 1), repeat=len(ports[:-3])):
        fixed = dict(zip(ports[:-3], bits), VDD=1, VSS=0)
        states = {}
        for guess in product((0, 1), repeat=len(controls)):
            gates = dict(fixed, **dict(zip(controls, guess)))
            state = classify(conducting(rows, gates), fixed, nodes, 'Q')
            if state is None:
                continue
            if any(state.driven[i] not in ('Hh' if bit else 'Ll')
                   for i, bit in zip(indices, guess)):
                continue
            if state.output in states:
                raise ValueError('Ambiguous feedback configuration for stored output')
            states[state.output] = state
        if not states:
            raise ValueError('No stable feedback configuration')
        result[bits] = states
    return result


@lru_cache(None)
def storage_histories(cell):
    """Trace settled single-pin changes of a positive-edge flip-flop."""
    pins = topology(cell)[0][:-3]
    spec = contracts((cell,))[cell]
    if spec.get('clock') != 'posedge CLK':
        raise ValueError('Expected a positive-edge flip-flop')
    stable = storage_snapshots(cell)
    states = {(bits, q): snapshot for bits, outputs in stable.items() for q, snapshot in outputs.items()}
    roots = [key for key in states if 'RN' not in pins or key[0][pins.index('RN')] == 0]
    successors = {}
    for key in states:
        bits, q = key
        following = []
        for i in range(len(bits)):
            next_bits = (*bits[:i], 1-bits[i], *bits[i+1:])
            inputs = dict(zip(pins, next_bits))
            if inputs.get('RN') == 0 or (pins[i] == 'CLK' and inputs['CLK'] == 1):
                next_q = stored_value(spec, inputs)
            else:
                next_q = q
            following.append((next_bits, next_q))
        successors[key] = following
    return enumerate_histories(states, roots, successors)


def candidate_spec(cell):
    """Return the generated contract for a candidate."""
    return contracts((cell,))[cell]
