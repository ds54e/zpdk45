# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand-computable routed fixture and its independent logical inventory."""

from dataclasses import replace

from generators.digital.rcx.spef import (
    Ground, Inventory, LogicalNet, Mutual, Network, Point, Provenance,
    Resistor, RoutedNet, Terminal,
)

TOP = 'routed_top'
DATA = 'data[0]'
TAP = 'tap[0]'
DRIVER = 'stage$0/Y'
SINK = 'chain/stage.1/A'
NEIGHBOR_DRIVER = 'near'

# Transcribed from top.v and the project fixture's Liberty pin directions.
# The native check compares this inventory against the linked Verilog.
INVENTORY = Inventory(TOP, {
    'clk': LogicalNet('clock', (Terminal('clk', 'I'), Terminal('clk_mon', 'O'),
                                Terminal('clk_spur', 'O'))),
    DATA: LogicalNet('signal', (Terminal(DATA, 'I'), Terminal('stage$0/A', 'I', 'BUF_X1'))),
    'near': LogicalNet('signal', (Terminal('near', 'I'), Terminal('near_mon', 'O'))),
    'out': LogicalNet('signal', (Terminal('out', 'O'), Terminal('chain/stage.1/Y', 'O', 'BUF_X1'))),
    TAP: LogicalNet('signal', (Terminal(TAP, 'O'), Terminal('spur', 'O'),
                               Terminal(DRIVER, 'O', 'BUF_X1'), Terminal(SINK, 'I', 'BUF_X1'))),
    'stub': LogicalNet('signal', (Terminal('stub', 'I'),)),
    'vdd': LogicalNet('pg', (Terminal('vdd', 'I'),)),
    'vss': LogicalNet('pg', (Terminal('vss', 'I'),)),
})

PORTLESS_INVENTORY = Inventory('portless_top', {
    'link': LogicalNet('signal', (Terminal('source_buf/Y', 'O', 'BUF_X1'),
                                  Terminal('load_buf/A', 'I', 'BUF_X1'))),
    'src': LogicalNet('signal', (Terminal('source_buf/A', 'I', 'BUF_X1'),)),
    'sink': LogicalNet('signal', (Terminal('load_buf/Y', 'O', 'BUF_X1'),)),
})

# Synthetic labels and scales are fixture inputs. The serializer accepts
# already-scaled SI values for any corner and does not select scale factors.
CORNERS = {'nominal': (1., 1.), 'lower': (0.5, 0.75), 'upper': (1.25, 1.5)}
DBU = 1000
FF = 1e-15


def network(corner='nominal', *, tap_resistance=1., coupling=1.):
    r_scale, c_scale = CORNERS[corner]
    wires = {
        'clk': RoutedNet('clock', {
            1: Point(0, 400, 'metal1'), 2: Point(100, 400, 'metal1'),
            3: Point(200, 400, 'metal1'),
        }, {'clk': 1, 'clk_mon': 2, 'clk_spur': 3},
            resistors=(Resistor(1, 2, 25), Resistor(1, 3, 35)),
            ground=(Ground(2, 1 * FF),)),
        DATA: RoutedNet('signal', {
            1: Point(-100, 0, 'metal1'), 2: Point(-20, 0, 'metal1'),
        }, {DATA: 1, 'stage$0/A': 2}, resistors=(Resistor(1, 2, 10),),
            ground=(Ground(2, 1 * FF),)),
        'near': RoutedNet('signal', {
            1: Point(0, 120, 'metal1'), 2: Point(100, 120, 'metal1'),
        }, {'near': 1, 'near_mon': 2}, resistors=(Resistor(1, 2, 25),),
            ground=(Ground(2, 3 * FF),)),
        'out': RoutedNet('signal', {
            1: Point(220, 0, 'metal1'), 2: Point(300, 0, 'metal1'),
        }, {'chain/stage.1/Y': 1, 'out': 2}, resistors=(Resistor(1, 2, 15),)),
        TAP: RoutedNet('signal', {
            1: Point(0, 0, 'metal1'), 2: Point(100, 0, 'metal1'),
            3: Point(200, 0, 'metal1'), 4: Point(100, -100, 'metal1'),
            5: Point(200, 0, 'metal1'),
        }, {DRIVER: 1, TAP: 3, 'spur': 4, SINK: 5}, joins=((3, 5),),
            resistors=(Resistor(1, 2, 20), Resistor(2, 3, 30),
                       Resistor(2, 4, 40), Resistor(2, 4, 120)),
            ground=(Ground(5, 4 * FF),)),
        'stub': RoutedNet('signal', exclusion='one-terminal-stub'),
        'vdd': RoutedNet('pg', exclusion='power-ground'),
        'vss': RoutedNet('pg', exclusion='power-ground'),
    }
    for name, wire in wires.items():
        resistance = r_scale * (tap_resistance if name == TAP else 1.)
        wires[name] = replace(
            wire,
            resistors=tuple(replace(edge, ohms=edge.ohms * resistance) for edge in wire.resistors),
            ground=tuple(replace(cap, farads=cap.farads * c_scale) for cap in wire.ground),
        )
    return Network(1, TOP, DBU, Provenance('synthetic', 'hand-network', corner, 'branched-two-buffer'),
                   wires, (Mutual(('near', 2), (TAP, 2), 2 * FF * c_scale * coupling),))


def portless_network():
    return Network(1, PORTLESS_INVENTORY.top, DBU,
                   Provenance('synthetic', 'hand-network', 'nominal', 'portless-two-buffer'), {
        'link': RoutedNet('signal', {1: Point(0, 0, 'metal1'), 2: Point(100, 0, 'metal1')},
                          {'source_buf/Y': 1, 'load_buf/A': 2}, resistors=(Resistor(1, 2, 20),),
                          ground=(Ground(2, 3 * FF),)),
        'src': RoutedNet('signal', exclusion='one-terminal-stub'),
        'sink': RoutedNet('signal', exclusion='one-terminal-stub'),
    })
