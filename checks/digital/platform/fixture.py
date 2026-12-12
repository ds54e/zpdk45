# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural designs exercising installed signal masters without synthesis."""
from generators.digital.flow.kit_select import EULER_ONLY_CELLS
from generators.digital.liberty.config import ALL_NAMES as PREVIEW_CELLS
from generators.digital.stdcells.generate import ALL_NAMES, FILLERS, topology
from generators.digital.platform.choices import TAP_MASTER

LOGIC = tuple(name for name in ALL_NAMES if name not in (*FILLERS, TAP_MASTER))
# Keep the existing routed fixture and exercise added masters in a second
# fixture within the same fixed floorplan and tap contract.
BATCHES = (tuple(name for name in LOGIC if name in PREVIEW_CELLS),
           tuple(name for name in LOGIC if name not in PREVIEW_CELLS))


def routing_layers():
    """Coverage promised for this fixture; the native GDS inventory must agree."""
    from generators.pcells.tapvia import Inputs
    from generators.digital.platform.choices import STRAP_METAL_INDICES
    inputs = Inputs()
    metals = [r['layer'] for r in inputs.stack if r.get('layer', '').startswith('metal')]
    last = max(STRAP_METAL_INDICES)
    cuts = [r['via_layer'] for r in inputs.stack if r.get('via_layer', '').startswith('via')]
    return dict(routing_metals_used=metals[:last+1], routing_cuts_used=cuts[:last])


def signature(master):
    """(pins, output pins) of a signal master, from the generator sources."""
    if master in EULER_ONLY_CELLS:
        from generators.digital.stdcells.euler_v2 import source_cell
        return source_cell(master).ports, source_cell(master).outputs
    return topology(master)[0], ('Y', 'Q')


def generate(names=LOGIC):
    outputs = sum(pin in driven for pins, driven in map(signature, names) for pin in pins)
    lines = ['// Project fixture; all logic outputs are observable.',
             f'module route_fixture(input clk, din, select, output [{outputs-1}:0] q);']
    free = 0
    for index, master in enumerate(names):
        pins, driven = signature(master)
        connections, previous = [], free
        for pin in pins:
            if pin in ('VDD', 'VSS'):
                continue  # Supplies are connected by the generated PDN script.
            if pin in driven:
                net, free = f'q[{free}]', free+1
            elif pin in ('CLK', 'G'):
                net = 'clk'
            elif pin == 'RN':
                net = 'select'
            elif pin in ('A', 'A1', 'D'):
                net = f'q[{previous-1}]' if previous else 'din'
            else:
                net = 'select'
            connections.append(f'.{pin}({net})')
        lines.append(f'  {master} cell_{index:02d} ('+', '.join(connections)+');')
    return '\n'.join(lines+['endmodule', ''])
