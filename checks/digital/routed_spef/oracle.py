# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand expectations and fault injections for the routed fixture."""

import math
import re

from checks.digital.routed_spef.fixture import (
    CORNERS, DATA, DRIVER, INVENTORY, SINK, TAP, TOP,
)
from checks.digital.routed_spef.reader import equivalent_resistance, read_spef

EXCLUSIONS = {'stub': 'one-terminal-stub', 'vdd': 'power-ground', 'vss': 'power-ground'}
JUNCTION = 'tap[0]:2'

# The tap path is 20 + 30 ohms. Its separate branch has 40 || 120 = 30
# ohms beyond the junction. The two tips therefore see 60 ohms between
# them. The top tap and the next buffer's input share the same landing.
PATHS = {
    'clk': {('clk', 'clk_mon'): 25, ('clk', 'clk_spur'): 35, ('clk_mon', 'clk_spur'): 60},
    DATA: {(DATA, 'stage$0/A'): 10},
    'near': {('near', 'near_mon'): 25},
    'out': {('chain/stage.1/Y', 'out'): 15},
    TAP: {(DRIVER, TAP): 50, (DRIVER, SINK): 50, (DRIVER, 'spur'): 50,
          (TAP, SINK): 0, (TAP, 'spur'): 60, (SINK, 'spur'): 60},
}
EDGES = {
    'clk': [('clk', 'clk_mon', 25), ('clk', 'clk_spur', 35)],
    DATA: [(DATA, 'stage$0/A', 10)],
    'near': [('near', 'near_mon', 25)],
    'out': [('chain/stage.1/Y', 'out', 15)],
    TAP: [(DRIVER, JUNCTION, 20), (JUNCTION, TAP, 30), (JUNCTION, 'spur', 30), (TAP, SINK, 0)],
}
GROUND_FF = {'clk': {'clk_mon': 1}, DATA: {'stage$0/A': 1},
             'near': {'near_mon': 3}, 'out': {}, TAP: {TAP: 4}}


def _coverage(actual, expected, label):
    if actual != expected:
        raise ValueError(f'{label} coverage differs: {actual!r} versus {expected!r}')


def _quantity(actual, expected, label):
    matches = actual == 0 if expected == 0 else math.isclose(
        actual, expected, rel_tol=1e-9, abs_tol=0.)
    if not matches:
        raise ValueError(f'{label}: read {actual}, expected {expected}')


def hand_oracle(text, corner='nominal', *, tap_resistance=1., coupling=1.):
    readback = read_spef(text, inventory=INVENTORY)
    r_scale, c_scale = CORNERS[corner]
    _coverage(readback.design, TOP, 'Design name')
    _coverage(readback.identity, {
        'schema': 1, 'top': TOP, 'dbu_per_micron': 1000,
        'provenance': {'kind': 'synthetic', 'extractor': 'hand-network',
                       'corner': corner, 'route': 'branched-two-buffer'},
        'nets': {name: net.kind for name, net in INVENTORY.nets.items()},
        'exclusions': EXCLUSIONS,
    }, 'Routed identity')
    _coverage(readback.ports, {
        terminal.name: terminal.direction
        for net in INVENTORY.nets.values() for terminal in net.terminals
        if terminal.master is None
    }, 'Port name')
    _coverage(set(readback.wires), set(PATHS), 'Net')
    mutual_farads = 2e-15 * c_scale * coupling
    _coverage(set(readback.mutual), {('near_mon', JUNCTION)}, 'Physical mutual')
    _quantity(readback.mutual['near_mon', JUNCTION], mutual_farads, 'Physical mutual in F')

    for net, wire in readback.wires.items():
        terminals = {terminal.name: ((terminal.direction, terminal.master) if terminal.master
                                     else (terminal.direction,))
                     for terminal in INVENTORY.nets[net].terminals}
        _coverage(wire.terminals, terminals, f'Terminal name on {net}')
        _coverage(wire.nodes, terminals.keys() | ({JUNCTION} if net == TAP else set()),
                  f'Node on {net}')
        ground = GROUND_FF[net]
        _coverage(wire.ground.keys(), ground.keys(), f'Ground capacitor on {net}')
        expected_total = sum(ground.values()) * 1e-15 * c_scale
        if net in ('near', TAP):
            expected_total += mutual_farads
        _quantity(wire.total, expected_total, f'D_NET charge on {net} in F')
        for node, expected_ff in ground.items():
            _quantity(wire.ground[node], expected_ff * 1e-15 * c_scale, f'Ground at {node} in F')
        edges = sorted((*sorted((a, b)), resistance) for a, b, resistance in EDGES[net])
        actual = sorted(wire.resistors)
        _coverage([(a, b) for a, b, _ in actual], [(a, b) for a, b, _ in edges],
                  f'Resistive edges on {net}')
        factor = r_scale * (tap_resistance if net == TAP else 1.)
        for (a, b, value), (_, _, expected) in zip(actual, edges):
            _quantity(value, expected * factor, f'Edge {a} to {b} in ohms')
        for (a, b), expected in PATHS[net].items():
            _quantity(equivalent_resistance(wire, a, b), expected * factor,
                      f'Equivalent resistance {a} to {b} in ohms')
    return readback


def remove_row(text, pattern):
    mutated, count = re.subn(rf'^{pattern}\n', '', text, flags=re.M)
    if count != 1:
        raise AssertionError(f'Expected one fault injection site for {pattern!r}, found {count}')
    return mutated


def remove_net(text, name):
    pattern = rf'^\*D_NET {re.escape(name)} [^\n]+\n.*?^\*END\n'
    result, count = re.subn(pattern, '', text, flags=re.M | re.S)
    if count != 1:
        raise AssertionError(f'Expected one section to omit for {name}')
    return result


def negative_controls(text):
    # Rename only terminal tokens, leaving the logical net and its junction.
    indexed_pin = '\n'.join(
        line if line.startswith('*D_NET ') else re.sub(r'(?<!\S)tap\[0\](?!\S)', 'tap[1]', line)
        for line in text.splitlines()
    ) + '\n'
    # Each alias spelling here has a valid reciprocal row and both net totals
    # include both values. They still charge the same contracted node pair twice.
    aliased_mutual = (text.replace('*D_NET near 5.0', '*D_NET near 6.0')
                     .replace('*D_NET tap[0] 6.0', '*D_NET tap[0] 7.0')
                     .replace('2 near_mon tap[0]:2 2.0\n', '2 near_mon tap[0] 2.0\n'
                              r'3 near_mon chain/stage\.1:A 1.0' '\n')
                     .replace('2 tap[0]:2 near_mon 2.0\n', '2 tap[0] near_mon 2.0\n'
                              r'3 chain/stage\.1:A near_mon 1.0' '\n'))
    return {
        'terminal_index': (indexed_pin, r'Port name coverage.*tap\[1\]'),
        'missing_clock': (remove_net(text, 'clk'), r'Net coverage.*clk'),
        'open_branch': (remove_row(text, r'4 tap\[0\] tap\[0\]:2 30\.0'),
                        r'Connectivity error on tap\[0\]'),
        'wrong_cap_unit': (text.replace('*C_UNIT 1 FF', '*C_UNIT 1 PF'), r'SPEF unit error.*PF'),
        'duplicate_mutual': (text.replace('2 tap[0]:2 near_mon 2.0\n', '2 tap[0]:2 near_mon 2.0\n'
                                          '3 near_mon tap[0]:2 2.0\n'),
                             r'Duplicate physical mutual in one section'),
        'pin_delimiter': (text.replace(r'1 stage\$0:A 1.0', r'1 stage\$0/A 1.0'),
                          r'Invalid SPEF name .*stage.*0/A'),
        'aliased_mutual': (aliased_mutual, r'Duplicate physical mutual through terminal aliases'),
    }
