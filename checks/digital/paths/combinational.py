# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the long path's side values with the routed combinational cone."""

from itertools import product
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from env.check_tools import NativeHang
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
    """Read one assignment from the single-model Yosys SAT dump."""
    witness = f'Combinational SAT witness for {key}'
    signals = raw.get('signal') if isinstance(raw, dict) else None
    if not isinstance(signals, list):
        raise ValueError(f'{witness} has no signal list')
    entries = [entry for entry in signals if isinstance(entry, dict) and entry.get('name') == key]
    if len(entries) != 1:
        raise ValueError(f'{witness} must have exactly one signal entry')

    entry = entries[0]
    wave = entry.get('wave')
    if wave in ('04', '14') and 'data' not in entry:
        bits = wave[0]
    elif wave == '=4':
        data = entry.get('data')
        if not isinstance(data, list) or len(data) != 2 or data[1] != '':
            raise ValueError(f'{witness} must have exactly one vector value and an empty terminator')
        bits = data[0]
    else:
        raise ValueError(f'{witness} has an invalid waveform')

    if not isinstance(bits, str) or not re.fullmatch(r'[01]+', bits):
        raise ValueError(f'{witness} is not a binary assignment')
    if len(bits) != len(names):
        raise ValueError(f'{witness} must have width {len(names)}')
    return dict(zip(names, map(int, reversed(bits))))


# The routed fractional-N SAT proof took at most 0.666 s, including Yosys
# startup, cone elaboration and teardown. Give the outer command room to
# launch the tool and finish cleanup after the inner solver's deadline.
SAT_SOLVER_HANG_SECONDS = 60
SAT_PROCESS_HANG_SECONDS = 120


def combinational_vector(out, native, design, path):
    before, sides = requirements(design, path)
    source, boundary = cone_source(design, path, before, sides)
    (out/'cone.v').write_text(source)
    with TemporaryDirectory(prefix='sat-', dir=out) as scratch:
        pending = Path(scratch).resolve()/'witness.json'
        script = (f'sat -timeout {SAT_SOLVER_HANG_SECONDS} -set matches 1 -show side_bits '
                  + ('-show held ' if boundary else '')
                  + f'-dump_json {pending.relative_to(out.resolve())}')
        commands = ['read_verilog cone.v', 'hierarchy -top cone', 'proc', 'opt', script]
        (out/'cone.ys').write_text('\n'.join(commands)+'\n')
        argv = [executable('yosys'), '-Q', '-s', 'cone.ys']
        native(argv, out, out/'cone.log', timeout=SAT_PROCESS_HANG_SECONDS)
        evidence = (out/'cone.log').read_text()
        if 'Interrupted SAT solver: TIMEOUT!' in evidence:
            raise NativeHang('Yosys combinational SAT solver', argv, SAT_SOLVER_HANG_SECONDS)
        if 'SAT solving finished - model found:' in evidence:
            raw = json.loads(pending.read_text())
            fixed = decode_bits(raw, sides, 'side_bits')
            witness = decode_bits(raw, boundary, 'held') if boundary else {}
            pending.replace(out/'witness.json')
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
