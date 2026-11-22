# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Report standard-cell junction geometry without changing the cell templates."""
from generators.digital.stdcells.generate import build, cdl
from generators.pcells.tapvia import Inputs
from checks.common import write_json


def report(work):
    inputs = Inputs()
    scale = float(inputs.dbu_nm)/1000
    records = []
    for name in ('INV_X1','NAND2_X1','NOR2_X1'):
        cell = build(name)
        def layer(name):
            spec = inputs.layers[name]
            return [r for r in cell.rectangles if (r.layer,r.datatype)==
                    (spec['gds_layer'],spec['purposes']['drawing'])]
        regions = []
        for active in layer('active'):
            gates = sorted([p for p in layer('poly') if p.y1 <= active.y1
                            and p.y2 >= active.y2 and active.x1 < p.x1 < p.x2 < active.x2],
                           key=lambda r:r.x1)
            if not gates:
                continue  # Well taps are not transistor diffusions.
            boundaries = [active.x1, *[x for gate in gates for x in (gate.x1,gate.x2)], active.x2]
            for i in range(0,len(boundaries)-1,2):
                width = (boundaries[i+1]-boundaries[i])*scale
                height = (active.y2-active.y1)*scale
                gate_edges = 1 if i in (0,len(boundaries)-2) else 2
                regions.append(dict(area_um2=width*height,gate_um=gate_edges*height,
                                    isolation_um=2*(width+height)-gate_edges*height))
        (work/(name+'.cdl')).write_text(cdl(cell))
        records.append(dict(cell=name,regions=regions))
    write_json(work/'standard-cells.json',dict(drawn=records))
    return records
