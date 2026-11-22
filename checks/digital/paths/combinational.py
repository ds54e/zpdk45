# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the long path's side values with the routed combinational cone."""

from itertools import product
import json
import re

from generators.digital.liberty.config import function, logic_value
from generators.klayout.manifest import executable
from .vector import NoStableSensitization, Vector, find_block, side_pins


def requirements(design, path):
    before = {design.signal(p.pin): int(not p.rising) for p in path.data}
    side = {net for arc in path.data_arcs[1:] for net in side_pins(design, arc).values()}
    if side & before.keys():
        raise NoStableSensitization('A fixed side input is also a transitioning path net: '
                                    + ', '.join(sorted(side & before.keys())))
    return before, sorted(side)


def cone_source(design, path, before, sides):
    """Emit two copies of the routed cone using one set of held state bits."""
    launch = design.signal(path.data[0].pin)
    drivers = {cell.pins['Y']: cell for cell in design.instances.values() if 'Y' in cell.pins}
    boundaries = {cell.pins['Q'] for cell in design.instances.values() if 'Q' in cell.pins}
    boundaries |= design.ports - drivers.keys()
    relevant = set(sides) | before.keys()
    pending = list(relevant)
    while pending:
        net = pending.pop()
        if net in drivers:
            for pin, source in drivers[net].pins.items():
                if pin not in ('Y', 'VDD', 'VSS') and source not in relevant:
                    relevant.add(source)
                    pending.append(source)
        elif net not in boundaries:
            raise ValueError(f'No combinational source for routed net {net}')
    boundary = sorted((relevant & boundaries) - {launch})
    names = {net: f'n{i}' for i, net in enumerate(sorted(relevant))}
    terminals = {net: f'held[{i}]' for i, net in enumerate(boundary)}
    outputs = [f'output wire [{len(sides)-1}:0] side_bits', 'output wire matches']
    if boundary:
        outputs.insert(0, f'input wire [{len(boundary)-1}:0] held')
    lines = ['module cone(' + ', '.join(outputs) + ');']

    def signal(net, phase):
        if net == launch:
            return "1'b" + str(before[net] ^ phase)
        if net in terminals:
            return terminals[net]
        return f'{names[net]}_{phase}'

    for phase in (0, 1):
        for net in sorted(relevant & drivers.keys()):
            lines.append(f'wire {signal(net, phase)};')
        for net in sorted(relevant & drivers.keys()):
            cell = drivers[net]

            def replace(match):
                name = match[0]
                return "1'b"+name if name in ('0', '1') else signal(cell.pins[name], phase)

            expr = re.sub(r'\b[A-Za-z0-9_]+\b', replace, function(cell.master))
            lines.append(f'assign {signal(net, phase)} = {expr};')
    checks = [f"({signal(net, phase)} == 1'b{bit ^ phase})"
              for net, bit in sorted(before.items()) for phase in (0, 1)]
    checks += [f'({signal(net, 0)} == {signal(net, 1)})' for net in sides]
    lines += [f'assign side_bits[{i}] = {signal(net, 0)};' for i, net in enumerate(sides)]
    lines += ['assign matches = ' + '\n  & '.join(checks) + ';', 'endmodule']
    return '\n'.join(lines)+'\n', boundary


def logical_slice(design, path):
    """Find one assignment per held net if the full combinational cone is unsatisfiable."""
    possibilities = []
    for arc in path.data_arcs[1:]:
        side = side_pins(design, arc)
        nets = sorted(set(side.values()))
        valid = []
        for bits in product((0, 1), repeat=len(nets)):
            state = dict(zip(nets, bits))
            inputs = {pin: state[net] for pin, net in side.items()}
            if all(logic_value(arc.sink.master, {**inputs, arc.source.port: x}) == y
                   for x, y in ((int(not arc.source.rising), int(not arc.sink.rising)),
                                (int(arc.source.rising), int(arc.sink.rising)))):
                valid.append(state)
        if not valid:
            raise NoStableSensitization(f'No sensitization on {arc.key}')
        possibilities.append(valid)
    possibilities.sort(key=len)

    def assign(index, state):
        if index == len(possibilities):
            return state
        for candidate in possibilities[index]:
            if all(state.get(net, bit) == bit for net, bit in candidate.items()):
                result = assign(index+1, {**state, **candidate})
                if result is not None:
                    return result
        return None

    result = assign(0, {})
    if result is None:
        raise NoStableSensitization('No mutually consistent held-net assignment for the long path')
    return result


def decode_bits(raw, names, key):
    entries = [entry['data'][0] for entry in raw['signal'] if entry['name'] == key]
    if len(entries) != 1 or len(entries[0]) != len(names) or set(entries[0]) - {'0', '1'}:
        raise ValueError(f'Incomplete combinational SAT witness for {key}')
    return dict(zip(names, map(int, reversed(entries[0]))))


def combinational_vector(out, native, design, path):
    before, sides = requirements(design, path)
    source, boundary = cone_source(design, path, before, sides)
    (out/'cone.v').write_text(source)
    commands = ['read_verilog cone.v', 'hierarchy -top cone', 'proc', 'opt',
                'sat -timeout 60 -set matches 1 -show side_bits '
                + ('-show held ' if boundary else '') + '-dump_json witness.json']
    (out/'cone.ys').write_text('\n'.join(commands)+'\n')
    native([executable('yosys'), '-Q', '-s', 'cone.ys'], out, out/'cone.log', timeout=90)
    evidence = (out/'cone.log').read_text()
    if 'SAT solving finished - model found:' in evidence:
        raw = json.loads((out/'witness.json').read_text())
        fixed = decode_bits(raw, sides, 'side_bits')
        witness = decode_bits(raw, boundary, 'held') if boundary else {}
        proof = dict(combinational_cone='satisfiable with one launch bit changed',
                     held_inputs_and_registers=witness)
    elif 'SAT solving finished - no model found' in evidence:
        fixed = logical_slice(design, path)
        proof = dict(combinational_cone='unsatisfiable with one launch bit changed',
                     scope='forced slice with one consistent value per cut side net')
    else:
        raise ValueError('No satisfiability result from the routed combinational cone')
    proof.update(sequential_reachability='not established', stable_side_nets=fixed)
    return Vector(fixed, proof, *find_block(design, path, fixed))
