# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate functional Verilog from the logic used to characterize the cells."""
from generators.digital.liberty.config import contracts, truth_table
from . import hvt_library
from .generate import ALL_NAMES, topology

# REUSE-IgnoreStart
HEADER = """// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Generated from the standard-cell topology truth tables and Liberty state contracts.
// Functional model only. No delays or timing checks. Timing lives in Liberty.
"""
# REUSE-IgnoreEnd
SUPPLIES = ('VDD', 'VSS')


def expression(inputs, table):
    # Combine adjacent true rows, keeping every prime implicant, including
    # redundant ones. Thus a known-true completion cube drives 1 even with
    # unknown inputs, and a known-false cube disables every product term.
    cubes = {tuple(map(str, bits)) for bits, value in table if value}
    primes = set()
    while cubes:
        combined = set()
        for cube in sorted(cubes):
            merged = False
            for i, bit in enumerate(cube):
                if bit == '-':
                    continue
                other = cube[:i] + ('0' if bit == '1' else '1',) + cube[i+1:]
                if other in cubes:
                    combined.add(cube[:i] + ('-',) + cube[i+1:])
                    merged = True
            if not merged:
                primes.add(cube)
        cubes = combined
    if not primes:
        return "1'b0"
    if ('-',) * len(inputs) in primes:
        return "1'b1"
    terms = []
    for cube in sorted(primes):
        literals = [pin if bit == '1' else '~'+pin
                    for pin, bit in zip(inputs, cube, strict=True) if bit != '-']
        terms.append('(' + ' & '.join(literals) + ')' if len(literals) > 1 else literals[0])
    if len(terms) == 1 and terms[0] in inputs:
        # A buffer drives x for a high-impedance input, just like other gates.
        return terms[0] + " | 1'b0"
    return ' | '.join(terms)


def storage(name, spec):
    if 'sequential' not in spec:
        raise ValueError(f'{name}: no storage contract')
    state, data = spec['state'].split(' = ')
    mode, clock = spec['clock'].split()
    out = spec['output']
    if state != spec['function'] or clock not in spec['inputs']:
        raise ValueError(f'{name}: unsupported Verilog state contract')
    clear = spec.get('clear')
    if scan := spec.get('scan'):
        low, high, select = scan
        if ({*scan, clock} != set(spec['inputs']) or clear is not None
                or data != f'(!{select} & {low}) | ({select} & {high})'):
            raise ValueError(f'{name}: unsupported scan state contract')
        data = f'{select} ? {high} : {low}'
    elif data not in spec['inputs']:
        raise ValueError(f'{name}: unsupported data pin')
    if (spec['sequential'], mode) == ('latch', 'level') and clear is None and not scan:
        # The Liberty latch enable is the uncomplemented gate.
        return ['  always @*', f'    if ({clock}) {out} <= {data};']
    if (spec['sequential'], mode) != ('ff', 'posedge'):
        raise ValueError(f'{name}: unsupported Verilog clock contract')
    if clear is None:
        return [f'  always @(posedge {clock})', f'    {out} <= {data};']
    if not clear.startswith('!') or clear[1:] not in spec['inputs']:
        raise ValueError(f'{name}: unsupported Verilog clear contract')
    # The Liberty clear forces the true state (and hence Q) to zero.
    return [f'  always @(posedge {clock} or negedge {clear[1:]})',
            f"    if ({clear}) {out} <= 1'b0;",
            f'    else {out} <= {data};']


def render(names=ALL_NAMES):
    names = tuple(names)
    if not names or len(names) != len(set(names)):
        raise ValueError('Expected a nonempty set of distinct cells')
    modules = []
    for name in names:
        base = hvt_library.base_name(name) if name in hvt_library.NAMES else name
        ports, _ = topology(base)
        if ports[-2:] != SUPPLIES:
            raise ValueError(f'{name}: unsupported supply pins')
        signals = ports[:-2]
        body = []
        if signals:
            output = signals[-1]
            if output == 'Y':
                body = [f'  assign {output} = {expression(signals[:-1], truth_table(base))};']
            elif output == 'Q':
                spec = contracts((base,))[base]
                if (*spec['inputs'], spec['output']) != signals:
                    raise ValueError(f'{name}: ports differ from the storage contract')
                body = storage(name, spec)
            else:
                raise ValueError(f'{name}: unsupported output pin')
            declarations = [f'  input {pin}' for pin in signals[:-1]]
            declarations.append(f"  output {'reg' if output == 'Q' else 'wire'} {output}")
            interface = [',\n'.join(declarations)]
        else:
            interface = []
        comma = ', ' if signals else ''
        modules.append('\n'.join([f'module {name}(', *interface, '`ifdef USE_POWER_PINS',
                                  f'  {comma}inout VDD, inout VSS', '`endif',
                                  ');', *body, 'endmodule', '']))
    return HEADER + '\n' + '\n'.join(modules)


def write(path, names=ALL_NAMES):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(names), encoding='ascii')
