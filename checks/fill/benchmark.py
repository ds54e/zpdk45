# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the public command at its area and rectangle-count boundaries."""
import json
from checks.common import write_json
from checks.fill import fixtures
from checks.fill.check import command
from generators.fill import MAX_INPUT_RECTS
from generators.fill.gds import MAX_SIDE_NM


def measure(out):
    out.mkdir(parents=True,exist_ok=True)
    layers=[f'metal{n}' for n in range(1,11)]
    rows=[]
    for side,count in ((10000,100),(50000,1000),(MAX_SIDE_NM,MAX_INPUT_RECTS),
                       (MAX_SIDE_NM+2.5,0),(MAX_SIDE_NM,MAX_INPUT_RECTS+1)):
        stem=out/(str(side)+'-'+str(count));source=stem.with_suffix('.gds')
        fixtures.empty(source,side,count)
        destination=stem.with_name(stem.name+'-filled.gds');report=stem.with_suffix('.json')
        destination.unlink(missing_ok=True);report.unlink(missing_ok=True)
        result,seconds=command(source,destination,report,layers)
        expected=2 if side>MAX_SIDE_NM or count>MAX_INPUT_RECTS else 0
        assert result.returncode==expected,(side,count,result.stderr)
        if expected==2:
            assert len(result.stderr.splitlines())==1 and not destination.exists() and not report.exists()
        else:
            assert seconds<60
        row=dict(side_nm=side,area_um2=side*side/1e6,input_rectangles=count,
                 seconds=seconds,exit_code=result.returncode)
        if report.exists():
            data=json.loads(report.read_text())
            assert data['region_nm']==[0,0,side,side]
            assert sum(l['input_rectangles'] for l in data['layers'])==count
            row['fill_shapes']={l['layer']:l['fill_shapes'] for l in data['layers']}
        rows.append(row)
    write_json(out/'measurements.json',dict(process_budget=6,command_processes=1,cases=rows))
    return rows
