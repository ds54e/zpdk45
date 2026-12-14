# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Find a stable side-input vector and check it against the routed logic."""

from dataclasses import dataclass

from generators.digital.liberty.config import logic_value


@dataclass
class Vector:
    fixed: dict[str, int]
    proof: dict
    blocked_net: str
    blocked_pin: str
    blocked_cell_output: str


class NoStableSensitization(ValueError):
    """The routed logic is valid but the path has no stable-side witness."""


def logic_order(design, sources):
    """Resolve the combinational evaluation order once for a set of boundaries."""
    known = set(sources)
    pending = []
    for inst in design.instances.values():
        if 'Q' in inst.pins:
            continue
        outputs = ('S', 'CO') if inst.master == 'FA_X1' else ('Y',)
        if not any(pin in inst.pins for pin in outputs):
            continue
        data = tuple((pin, net) for pin, net in inst.pins.items() if pin not in (*outputs, 'VDD', 'VSS'))
        pending.append((inst, outputs, data))
    ordered = []
    while pending:
        ready, waiting = [], []
        for inst, outputs, data in pending:
            if all(net in known for _, net in data):
                ready.append((inst, outputs, data))
            else:
                waiting.append((inst, outputs, data))
        if not ready:
            raise ValueError('Routed combinational loop or missing primary input')
        for inst, outputs, data in ready:
            for pin in outputs:
                output = inst.pins[pin]
                if output in known:
                    raise ValueError(f'Multiple drivers during logic evaluation: {output}')
                known.add(output)
                entry = (output, inst.master, data)
                ordered.append(entry if pin == 'Y' else (*entry, pin))
        pending = waiting
    return ordered


def snapshot(design, state, inputs, flops, *, order=None):
    """Evaluate combinational logic without traversing sequential feedback."""
    values = {**inputs, **state}
    if order is None:
        order = logic_order(design, values)
    for output, master, terminals, *pins in order:
        bits = {pin: values[net] for pin, net in terminals}
        if pins:
            if bits.keys() != {'A', 'B', 'CI'} or any(type(bit) is not int or bit not in (0, 1)
                                                     for bit in bits.values()):
                raise ValueError('Invalid binary input vector')
            # The full-adder outputs are the low and high bits of the sum.
            carry, sum_bit = divmod(sum(bits.values()), 2)
            values[output] = {'S': sum_bit, 'CO': carry}[pins[0]]
        else:
            values[output] = logic_value(master, bits)
    for inst in flops.values():
        if 'SE' in inst.pins and values.get(inst.pins['SE'], 0) != 0:
            raise ValueError(f'Functional scan select must be tied low on {inst.pins["SE"]}')
    next_state = {out: values[inst.pins['D']] if 'RN' not in inst.pins or values[inst.pins['RN']] else 0
                  for out, inst in flops.items()}
    return values, next_state


def bus(name, number):
    return {f'{name}[{index}]': (number >> index) & 1 for index in range(4)}


def side_pins(design, arc):
    inst = design.instances[arc.sink.instance]
    return {p: net for p, net in inst.pins.items()
            if p not in (arc.source.port, arc.sink.port, 'VDD', 'VSS')}


def path_vector(design, path, before, after):
    for point in path.data:
        net = design.signal(point.pin)
        if (before[net], after[net]) != (int(not point.rising), int(point.rising)):
            return None
    side = {net for arc in path.data_arcs[1:] for net in side_pins(design, arc).values()}
    if any(before[net] != after[net] for net in side):
        return None
    return {net: before[net] for net in sorted(side)}


def find_block(design, path, fixed):
    """Find one consistently tied side net whose complement blocks an arc."""
    for arc in path.data_arcs[1:]:
        inst = design.instances[arc.sink.instance]
        side = side_pins(design, arc)
        for pin, net in side.items():
            forced = {p: fixed[n] ^ int(n == net) for p, n in side.items()}
            if logic_value(inst.master, {**forced, arc.source.port: 0}) == logic_value(
                    inst.master, {**forced, arc.source.port: 1}):
                return net, f'{arc.sink.instance}/{pin}', arc.sink.pin
    raise ValueError('No controlling side input on this path')


def reachable_vector(top, design, path):
    """Verify RTL transitions against routed D values from each initial state."""
    if top == 'counter4':
        initial = bus('q', 0)
        cases = [(None, {'clk': 0})]
        description = 'initialized q=0 (the RTL has no reset)'
    elif top == 'divider':
        initial = {**bus('count', 0), 'clk_out': 0}
        cases = [(n, {'clk': 0, 'rst_n': 1, **bus('n', n)}) for n in range(16)]
        description = 'asynchronous active-low reset'
    else:
        raise ValueError(f'No reachability model for {top}')
    flops = {inst.pins['Q']: inst for inst in design.instances.values() if 'CLK' in inst.pins}
    if set(flops) != set(initial):
        raise ValueError('Routed registers do not match the RTL state')
    for n, inputs in cases:
        state = initial
        before, next_state = snapshot(design, state, inputs, flops)
        if n is not None:
            _, reset = snapshot(design, {key: 1 for key in initial},
                                {**inputs, 'rst_n': 0}, flops)
            if reset != initial:
                raise ValueError('Routed async reset does not give the RTL initial state')
        seen, step, witness = set(), 0, None
        while tuple(state[p] for p in initial) not in seen:
            seen.add(tuple(state[p] for p in initial))
            if n is None:
                expected = bus('q', (step + 1) % 16)
            else:
                count = step % (n + 1)
                expected = {**bus('count', 0 if count == n else count + 1),
                            'clk_out': ((step + 1) // (n + 1)) % 2}
            if next_state != expected:
                raise ValueError(f'Routed state differs from {top} RTL at edge {step+1}')
            after, following = snapshot(design, next_state, inputs, flops)
            if witness is None:
                fixed = path_vector(design, path, before, after)
                if fixed is not None:
                    witness = dict(initialization=description, input_n=n, launch_edge=step+1,
                                   before=state, after=next_state, stable_side_nets=fixed)
            state, before, next_state = next_state, after, following
            step += 1
        if witness:
            witness['verified_cycle_states'] = len(seen)
            fixed = witness['stable_side_nets']
            return Vector(fixed, witness, *find_block(design, path, fixed))
    raise NoStableSensitization(f'No reachable sensitization with stable side nets on {top}')
