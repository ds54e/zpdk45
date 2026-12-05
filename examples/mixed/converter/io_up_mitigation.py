# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Slew conditioning for the two-supply converter's output path."""
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
import re

from checks.pex.io.oracle import reachable
from checks.pex.netlist_oracle import elements
from generators.io.active_circuits import PADS
from generators.io.catalog import Bank, CELLS
from generators.io.shifters import CIRCUITS, Circuit, Device, device_line, inverter, render


BASELINE = (CIRCUITS['IO_UP'], PADS['IO_OUT_IO'])
CORE_CELL = 'X5f39325f'


def poly(name, first, second, length):
    return Device('R' + name, 'res_poly', (first, second), 100, length)


def rail_bias(node):
    # Two long poly resistors in each leg leave headroom for capacitive
    # feedthrough at both logic levels while limiting static rail current.
    return tuple(
        device
        for end, rail in (('Low', 'VSSIO'), ('High', 'VDDIO'))
        for device in (
            poly(node + end + '1', node, node + end, 200_000),
            poly(node + end + '2', node + end, rail, 200_000),
        )
    )


def circuit(name, devices, core_nodes=()):
    pins = CELLS[name].pin_order
    internal = dict.fromkeys(node for device in devices for node in device.nets if node not in pins)
    return Circuit(name, tuple(devices), tuple(
        (node, Bank.CORE if node in core_nodes else Bank.IO) for node in internal
    ))


def up_shifter():
    # Slow the complementary pull-down gates and the PMOS feedback gates
    # independently. Read the complementary latch node with a restoring
    # inverter so the pad predriver's gate charge no longer loads the latch.
    drains = {'Y': 'Y_INT'}
    gates = {'Y': 'Y_INT_S', 'LATCH_BAR': 'LATCH_BAR_S',
             'INPUT_TRUE': 'INPUT_TRUE_S', 'INPUT_BAR': 'INPUT_BAR_S'}
    devices = [replace(device, nets=(drains.get(d, d), gates.get(g, g), s, b))
               for device in BASELINE[0].devices for d, g, s, b in (device.nets,)]
    for node in ('INPUT_TRUE', 'INPUT_BAR', 'LATCH_BAR', 'Y_INT'):
        devices.append(poly(node, node, node + '_S', 120_000))
    devices.extend((poly('Isolate', 'LATCH_BAR', 'OUT_S', 30_000),
                    *inverter('Output', 'OUT_S', 'Y', Bank.IO)))
    for node in ('LATCH_BAR', 'Y_INT', 'Y'):
        devices.extend(rail_bias(node))
    return circuit('IO_UP', devices, ('INPUT_TRUE', 'INPUT_BAR', 'INPUT_TRUE_S', 'INPUT_BAR_S'))


def out_pad():
    # Isolate the predriver gates from the latch, and slew the loaded pad
    # through poly. The internal drain has its own rail headroom and the
    # external pad retains its clamp connections.
    nodes = {'A': 'A_S', 'PAD': 'PAD_INT'}
    devices = [replace(device, nets=tuple(nodes.get(node, node) for node in device.nets))
               for device in BASELINE[1].devices]
    devices.extend((poly('Input', 'A', 'A_S', 70_000),
                    poly('PadSlew', 'PAD_INT', 'PAD', 40_000)))
    for node in ('A_S', 'DRIVE_BAR', 'PAD_INT'):
        devices.extend(rail_bias(node))
    return circuit('IO_OUT_IO', devices)


def mitigated():
    return up_shifter(), out_pad()


def bypassed():
    """Bypass the slew and restoring stage, and lift the LATCH_BAR rail load."""
    up, pad = mitigated()
    renamed = {'Y_INT': 'Y', 'Y_INT_S': 'Y', 'LATCH_BAR_S': 'LATCH_BAR',
               'INPUT_TRUE_S': 'INPUT_TRUE', 'INPUT_BAR_S': 'INPUT_BAR'}
    removed = {'RINPUT_TRUE', 'RINPUT_BAR', 'RLATCH_BAR', 'RY_INT', 'RIsolate',
               'MOutputN', 'MOutputP',
               *(device.name for node in ('Y', 'LATCH_BAR') for device in rail_bias(node))}
    devices = [replace(device, nets=tuple(renamed.get(node, node) for node in device.nets))
               for device in up.devices if device.name not in removed]
    return circuit('IO_UP', devices, ('INPUT_TRUE', 'INPUT_BAR')), pad


def condition_receiver(card, contracts):
    """Load the routed receiver at its signal and local supply terminals."""
    wires = elements(card, 'R')
    instances = [line.split() for line in card.splitlines() if line.startswith('X')]
    nmos = [line[1:5] for line in instances if line[5] == 'nfet_thkox_x']
    pmos = [line[1:5] for line in instances if line[5] == 'pfet_thkox_x']
    pad = reachable(wires, 'PAD')
    clamps = {node for line in instances if line[3] in ('dio_np', 'dio_pn')
              for node in line[1:3] if node in pad}
    first_n, = (mos for mos in nmos if mos[1] in pad)
    first_p, = (mos for mos in pmos if mos[1] in pad)
    gates = {first_n[1], first_p[1]}

    # Find the shared wire branch that feeds the two gates while leaving both
    # clamps at the pad. Keep the extracted wire with its original resistance.
    feeds = []
    for wire in wires:
        label, a, b, _ = wire
        if {a, b} <= pad:
            after = reachable([row for row in wires if row != wire], 'PAD')
            if not gates & after and clamps <= after and (a in after) != (b in after):
                feeds.append((label, b if a in after else a))
    (feed, input_gate), = feeds
    cut = 'RECEIVER_GATE_FEED'
    lines = []
    for line in card.splitlines():
        fields = line.split()
        if fields and fields[0] == feed:
            line = ' '.join(cut if field == input_gate else field for field in fields)
        lines.append(line)

    devices = [poly('ReceiveSlew', cut, input_gate, 12_000)]
    output = reachable(wires, 'Y')
    last_n, = (mos for mos in nmos if mos[0] in output)
    last_p, = (mos for mos in pmos if mos[0] in output)
    for signal, node, n, p in (('Gate', input_gate, first_n, first_p),
                               ('Bar', 'RECEIVE_BAR', first_n, first_p),
                               ('Out', 'Y', last_n, last_p)):
        devices.extend((poly('Receive' + signal + 'Low', node, n[2], 200_000),
                        poly('Receive' + signal + 'High', node, p[2], 200_000)))
    lines[-1:-1] = [device_line(device, contracts) for device in devices]
    return '\n'.join((*lines, ''))


def definition(spice, name):
    key = re.escape(name)
    match = re.findall(rf'^\.subckt {key}\b[^\n]*\n.*?^\.ends {key}\b[^\n]*\n',
                       spice, flags=re.M | re.S | re.I)
    if len(match) != 1:
        raise ValueError(f'Expected exactly one {name} definition')
    return match[0]


def order_wire_nodes(card):
    """Give wire-only nodes stable names based on their terminal connections."""
    edges = elements(card, 'R')
    if not edges:
        return card
    graph = defaultdict(list)
    for _, a, b, resistance in edges:
        graph[a].append((resistance, b))
        graph[b].append((resistance, a))
    lines = card.splitlines()
    terminals = {word for line in lines if not line.startswith('R') for word in line.split()}
    anchors = sorted(graph.keys() & terminals)
    colors = dict.fromkeys(graph, 0)
    colors.update((node, index) for index, node in enumerate(anchors, 1))

    # Preserve physical terminal names. Refine the other node identities
    # using their weighted neighbours until the resistor graph is partitioned.
    while True:
        signatures = {node: (colors[node], tuple(sorted((r, colors[other])
                                                       for r, other in adjacent)))
                      for node, adjacent in graph.items()}
        palette = {signature: index for index, signature in enumerate(sorted(set(signatures.values())))}
        split = len(palette) > len(set(colors.values()))
        colors = {node: palette[signature] for node, signature in signatures.items()}
        if not split:
            break
    private = sorted(graph.keys() - terminals, key=colors.__getitem__)
    if len({colors[node] for node in private}) != len(private):
        raise ValueError('Cannot give the extracted wire-only nodes unambiguous names')
    names = {node: f'wire_{index}' for index, node in enumerate(private)}
    if set(names.values()) & terminals:
        raise ValueError('Canonical wire name conflicts with an extracted terminal')

    ordered = []
    for _, a, b, resistance in edges:
        first, second = sorted((names.get(a, a), names.get(b, b)))
        ordered.append((first, second, resistance))
    ordered.sort()
    first_wire = next(i for i, line in enumerate(lines) if line.startswith('R'))
    return '\n'.join((*lines[:first_wire],
                      *(f'R{i} {a} {b} {r:.17g}' for i, (a, b, r) in enumerate(ordered)),
                      *(line for line in lines[first_wire:] if not line.startswith('R')), ''))


def order_routed(routed):
    spice, cells = routed
    receipts = {}
    for name, info in cells.items():
        original = definition(spice, name)
        ordered = order_wire_nodes(original)
        spice = spice.replace(original, ordered, 1)
        receipts[name] = dict(info, spice_sha256=sha256(ordered.encode()).hexdigest())
    return spice, receipts


def substitute(routed, cards, clamps, contracts):
    """Apply the conditioned output path and keep the routed receive wiring."""
    spice, cells = routed
    cells = dict(cells)
    for name, card in cards.items():
        if name == 'IO_OUT_IO':
            card = card.replace('.ends ' + name, '\n'.join((*clamps, '.ends ' + name)))
        spice = spice.replace(definition(spice, name), card, 1)
        cells[name] = dict(mode='schematic', spice_sha256=sha256(card.encode()).hexdigest())
    name = 'IO_IN_IO'
    original = definition(spice, name)
    conditioned = condition_receiver(original, contracts)
    spice = spice.replace(original, conditioned, 1)
    cells[name] = dict(cells[name], mode='conditioned-routed',
                       spice_sha256=sha256(conditioned.encode()).hexdigest())
    return spice, cells


def condition_controller(network, contracts):
    """Damp the A1 edge that couples to the AOI211_X1 internal NMOS stack."""
    original = definition(network.spice, 'ramp_ctrl')
    lines = original.splitlines()
    locations = [i for i, line in enumerate(lines) if line.split()[:1] == [CORE_CELL]]
    if len(locations) != 1:
        raise ValueError(f'Expected exactly one {CORE_CELL} instance in the mapped controller')
    index = locations[0]
    cell, drive, *pins, master = lines[index].split()
    if master != 'AOI211_X1' or len(pins) != 6:
        raise ValueError(f'{CORE_CELL} in the mapped controller no longer has the expected A1 port')
    if definition(network.spice, master).splitlines()[0].split()[2:] != [
            'A1', 'A2', 'B', 'C', 'Y', 'VDD', 'VSS']:
        raise ValueError(f'{master} port order differs from the mapped controller')
    node = 'AOI_A1_DAMPED'
    lines[index] = ' '.join((cell, node, *pins, master))
    chain = (drive, 'AOI_A1_R1', 'AOI_A1_R2', 'AOI_A1_R3', node)
    lines[index + 1:index + 1] = [
        device_line(poly(f'AoiA1_{i}', a, b, 200_000), contracts)
        for i, (a, b) in enumerate(zip(chain, chain[1:]), 1)
    ]
    spice = network.spice.replace(original, '\n'.join((*lines, '')), 1)
    return replace(network, spice=spice, provenance={
        **network.provenance, 'spice_sha256': sha256(spice.encode()).hexdigest(),
        'core_slew': {'cell': cell, 'master': master, 'port': 'A1',
                      'source': drive, 'node': node},
    })


def render_output(circuits, contracts):
    return {item.name: render(item, contracts) for item in circuits}
