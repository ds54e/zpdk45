# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Find held sensitizations and same-edge witnesses in the routed logic."""

from dataclasses import dataclass
from itertools import product, repeat

from generators.digital.liberty.config import logic_value
from .vector import bus, logic_order, side_pins, snapshot


@dataclass(frozen=True)
class Stimulus:
    fixed: dict[str, int]
    changes: dict[str, tuple[int, int]]
    proof: dict


def comb_arcs(path):
    return tuple(arc for arc in path.data_arcs if arc.source.port != 'CLK')


def held_vectors(design, path):
    arcs = [(arc, side_pins(design, arc)) for arc in comb_arcs(path)]
    sides = sorted({net for _, pins in arcs for net in pins.values()})
    for bits in product((0, 1), repeat=len(sides)):
        values = dict(zip(sides, bits, strict=True))
        if all(logic_value(arc.sink.master, {**{pin: values[net] for pin, net in pins.items()},
                                           arc.source.port: int(arc.source.rising) ^ phase})
               == int(arc.sink.rising) ^ phase
               for arc, pins in arcs for phase in (0, 1)):
            yield Stimulus(values, {}, {'scope': 'held single-input sensitization'})


def combinational_drivers(design):
    return {inst.pins['Y']: name for name, inst in design.instances.items() if 'Y' in inst.pins}


def changing_stimulus(design, path, before, after, sources, *, requested=None, functional=False):
    """Retain the changing cone of each side pin back to its same-clock sources."""
    for point in path.data[:1] if functional else path.data:
        net = design.signal(point.pin)
        if (before[net], after[net]) != (int(not point.rising), int(point.rising)):
            return None
    drivers = combinational_drivers(design)
    sides = {net for arc in comb_arcs(path) for net in side_pins(design, arc).values()}
    changed_sides = {net for net in sides if before[net] != after[net]}
    if requested is not None and not set(requested) <= changed_sides:
        raise ValueError('Requested side transition is incompatible with functional state')
    fixed, changes = {}, {}
    pending = set(sides)
    while pending:
        net = min(pending)
        pending.remove(net)
        if net in fixed or net in changes:
            continue
        if before[net] == after[net]:
            fixed[net] = before[net]
            continue
        changes[net] = before[net], after[net]
        if net in drivers:
            inst = design.instances[drivers[net]]
            pending.update(source for pin, source in inst.pins.items() if pin not in ('Y', 'VDD', 'VSS'))
        elif net not in sources:
            raise ValueError(f'Switching side cone has no same-clock source on {net}')
    proof = dict(switching_side_nets=sorted(changed_sides))
    if functional:
        end = design.signal(path.data[-1].pin)
        nets = {design.signal(point.pin): int(point.rising) for point in path.data}
        proof.update(data_before=before[end], data_after=after[end],
                     sta_edge_agreement=sum(int(before[n] != direction) + int(after[n] == direction)
                                            for n, direction in nets.items()),
                     path_values={n: (before[n], after[n]) for n in nets})
    return Stimulus(fixed, changes, proof)


def fracn_inputs():
    """Drive legal serial frames with four clk edges per high and low phase."""
    def pins(reset, select, serial_clock=0, data=0):
        return dict(clk=0, rst_n=reset, serial_cs_n=select, serial_clk=serial_clock, serial_in=data)

    yield from repeat(pins(0, 1), 8)
    yield from repeat(pins(1, 1), 16)
    for address, word in ((1, 0x15555), (2, 7), (132, 0)):
        yield from repeat(pins(1, 0), 4)
        for bit in f'{address:08b}{word:019b}':
            yield from repeat(pins(1, 0, 0, int(bit)), 4)
            yield from repeat(pins(1, 0, 1, int(bit)), 4)
        yield from repeat(pins(1, 1), 16)
    yield from repeat(pins(1, 1), 32)


def sequential_cases(top, design):
    """Yield settled states on both sides of a functional rising edge."""
    flops = {inst.pins['Q']: inst for inst in design.instances.values() if 'CLK' in inst.pins}
    if top == 'fracn':
        state = dict.fromkeys(flops, 0)
        order = logic_order(design, state.keys() | next(fracn_inputs()).keys())
        for edge, inputs in enumerate(fracn_inputs(), 1):
            before, following = snapshot(design, state, inputs, flops, order=order)
            after, _ = snapshot(design, following, inputs, flops, order=order)
            if inputs['rst_n']:
                yield before, after, dict(edge=edge, input_values=inputs,
                                          scope='reachable in reset and serial stimulus trace',
                                          modulus_changes=False)
            state = following
        return
    initial = bus('q' if top == 'counter4' else 'count', 0)
    if top == 'divider':
        initial['clk_out'] = 0
    if set(initial) != flops.keys():
        raise ValueError('Routed state differs from example state')
    for modulus in (range(16) if top == 'divider' else (None,)):
        inputs = {'clk': 0} if modulus is None else {'clk': 0, 'rst_n': 1, **bus('n', modulus)}
        order = logic_order(design, initial.keys() | inputs.keys())
        if modulus is not None:
            _, reset = snapshot(design, dict.fromkeys(initial, 1), {**inputs, 'rst_n': 0},
                                flops, order=order)
            if reset != initial:
                raise ValueError('Routed divider reset differs from RTL')
        state = initial
        seen = set()
        while True:
            key = tuple(state[net] for net in initial)
            if key in seen:
                break
            seen.add(key)
            before, following = snapshot(design, state, inputs, flops, order=order)
            if modulus is None:
                q = sum(state[f'q[{i}]'] << i for i in range(4))
                if following != bus('q', (q+1) % 16):
                    raise ValueError('Routed counter transition differs from RTL')
            else:
                count = sum(state[f'count[{i}]'] << i for i in range(4))
                expected = {**bus('count', 0 if count == modulus else count+1),
                            'clk_out': state['clk_out'] ^ int(count == modulus)}
                if following != expected:
                    raise ValueError('Routed divider transition differs from RTL')
            for new in (range(16) if modulus is not None else (None,)):
                after_inputs = inputs if new == modulus else {**inputs, **bus('n', new)}
                after, _ = snapshot(design, following, after_inputs, flops, order=order)
                yield before, after, dict(edge=len(seen), modulus_before=modulus,
                                          modulus_after=new, modulus_changes=new != modulus,
                                          scope='cycle from zero' if modulus is None else 'cycle from reset')
            state = following


def search_vectors(design, path, cases, sources, *, functional=False):
    """Group identical electrical stimuli and keep one stationary witness per use case."""
    unique, witnesses = {}, {}
    for before, after, proof in cases:
        vector = changing_stimulus(design, path, before, after, sources, functional=functional)
        if vector is None:
            continue
        moving = vector.proof['switching_side_nets']
        if not moving:
            witnesses.setdefault(proof['modulus_changes'], {**proof, **vector.proof})
            continue
        key = (proof['modulus_changes'], tuple(sorted(vector.changes.items())),
               tuple(sorted(vector.fixed.items())), vector.proof.get('data_before'),
               vector.proof.get('data_after'))
        unique.setdefault(key, Stimulus(vector.fixed, vector.changes,
                                       {**proof, **vector.proof}))
    return list(unique.values()), witnesses
