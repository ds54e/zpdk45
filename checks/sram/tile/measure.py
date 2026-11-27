# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the LVS database and independently integrate the isolated MOS lobes."""
from collections import Counter
from functools import lru_cache
from itertools import pairwise
from types import SimpleNamespace

from checks.cells.junction_geometry import measure
from generators.pcells.mos import mos
from generators.pcells.tapvia import Inputs


@lru_cache(maxsize=None)
def lobe(kind, width, length):
    tech = Inputs()
    geom = mos(kind, W=width*tech.dbu_nm, L=length*tech.dbu_nm, NF=1, M=1)
    label = tech.layers['metal1']['purposes']['label']
    pads = [(p.layer, label, terminal, (p.x1+p.x2)//2, (p.y1+p.y2)//2)
            for terminal in ('D','S') for p in geom.terminals[terminal]]
    regions = measure(SimpleNamespace(name=kind, rectangles=geom.rectangles, labels=pads))
    assert {r['net'] for r in regions} == {'S','D'} and len(regions) == 2
    values = {(r['area'], r['isolation']+r['gate']) for r in regions}
    assert len(values) == 1, 'Isolated site MOS needs symmetric source and drain lobes'
    return values.pop()


def junctions(database):
    """Full merged diffusion perimeter, including its edge against the gate."""
    circuit = database.netlist().top_circuit()
    taps = database.layer_by_name('ntap') | database.layer_by_name('ptap')
    sd = database.layer_by_name('sd_active')
    expected = Counter()
    for device in circuit.each_device():
        assert device.parameter('NF') == device.parameter('M') == 1
        kind = device.device_class().name
        area, perimeter = lobe(kind, device.parameter('W'), device.parameter('L'))
        for terminal in ('S', 'D'):
            net = device.net_for_terminal(terminal).name
            for key, value in [('area_dbu2',area), ('perimeter_dbu',perimeter), ('regions',1)]:
                expected[net, kind, key] += value

    result = {}
    for net in circuit.each_net():
        diffusion = database.shapes_of_net(net, sd) - taps
        halves = {}
        for kind, well in [('nfet_core','pwell'), ('pfet_core','nwell')]:
            material = (diffusion & database.layer_by_name(well)).merged()
            values = dict(area_dbu2=material.area(), perimeter_dbu=material.perimeter(),
                          regions=material.count())
            for key, value in values.items():
                assert value == expected[net.name,kind,key], f'{net.name} {kind} junction {key}'
            halves[kind] = values
        assert net.name and net.name not in result, 'Each net needs one distinct probe'
        result[net.name] = halves
    assert sum(v['regions'] for row in result.values() for v in row.values()) == 48
    return result


def accesses(circuit):
    """Wordline-gated diffusion pairs, independent of source/drain orientation."""
    pairs = Counter()
    for mos_device in circuit.each_device():
        gate = mos_device.net_for_terminal('G').name
        if gate in ('WL0','WL1'):
            ends = sorted(mos_device.net_for_terminal(t).name for t in ('D','S'))
            pairs[gate, *ends] += 1
    return pairs


def footprint(path):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    bounds = top.bbox()
    instances = list(top.each_inst())
    pitch = []
    # The instance origins in GDS are reflection origins. Transform the
    # same local site centre to recover centre-to-centre placement pitch.
    site = instances[0].cell.bbox().center()
    centers = [i.trans * site for i in instances]
    for axis in ('x','y'):
        positions = sorted({getattr(c,axis) for c in centers})
        if len(positions) > 1:
            steps = {right-left for left, right in pairwise(positions)}
            assert len(steps) == 1, f'Nonuniform site pitch along {axis}'
            pitch.append(steps.pop())
    return dict(width_dbu=bounds.width(), height_dbu=bounds.height(),
                area_dbu2=bounds.width()*bounds.height(), sites=len(instances), pitch_dbu=pitch)
