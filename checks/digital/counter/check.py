#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The user's counter flow, routed DRC/LVS, timing and deliberate faults."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import re
from checks.common import ROOT, job_budget, main
from checks.digital.mapped import verify
from checks.digital.routed import run_example
from generators.klayout.manifest import executable
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow import scripts
from generators.digital.flow.validate import timing, timing_met
from generators.digital.stdcells.install import VERILOG_VIEW
from tools.zpdk45_lvs import read_netgen_report


def faulty_cdl(text, kind):
    before,top = text.rsplit('.subckt counter4 ',1)
    lines = top.splitlines()
    flop = r'DFF_X[124]'
    indices = [i for i, line in enumerate(lines) if re.search(rf' {flop}$', line)]
    if len(indices)!=4:
        raise ValueError('Expected four counter registers for controls')
    if kind=='removed':
        del lines[indices[0]]
    elif kind=='swapped':
        definitions = re.findall(r'(?im)^\.subckt DFF_X1 (.+)$',before)
        order = definitions[0].split()
        position = order.index('D')+1
        left,right = (lines[i].split() for i in indices[:2])
        if left[position]==right[position]:
            raise ValueError('Control needs distinct data nets')
        left[position],right[position] = right[position],left[position]
        lines[indices[0]],lines[indices[1]] = ' '.join(left),' '.join(right)
    else:
        raise ValueError('Unknown control')
    return before+'.subckt counter4 '+'\n'.join(lines)+'\n'


def check_controls(work, runner, lvs, top, source, sdc, counts, _measurements):
    flow = runner.out
    library = ROOT/'build/pdk/libs.ref/zpdk45_std'
    mapped_counts, controls = verify(work, top, source, flow/'synth.v', library/VERILOG_VIEW, job_budget())
    counts.update(mapped_counts)
    for kind in ('swapped','removed'):
        cdl = work/(kind+'.cdl')
        cdl.write_text(faulty_cdl((flow/'routed.cdl').read_text(),kind))
        result = lvs(flow/'merged.gds',cdl,kind)
        assert result.returncode==1, kind+' control did not produce an LVS mismatch'
        parsed = read_netgen_report((work/(kind+'.rpt')).read_bytes(),'counter4')
        assert not parsed['matches'], kind+' control matched'
        controls[kind] = parsed
    import klayout.db as db
    layout = db.Layout();layout.read(str(flow/'merged.gds'))
    top = layout.cell('counter4')
    removed = 0
    for layer in layout.layer_indexes():
        for shape in list(top.shapes(layer).each()):
            if shape.is_text():
                shape.delete();removed += 1
    assert removed>0, 'No top-level labels removed'
    layout.write(str(work/'unlabelled.gds'))
    result = lvs(work/'unlabelled.gds',flow/'routed.cdl','unlabelled')
    assert result.returncode in (1,2), 'Missing-label control matched'
    assert ('Missing required ports' in result.stdout+result.stderr or
            'LVS: mismatch' in result.stdout), 'Missing-label control failed for an unrelated reason'
    controls['unlabelled'] = dict(labels_removed=removed,exit_status=result.returncode)
    impossible = flow/'impossible.sdc'
    # Deliberately impossible project control, not a replacement acceptance period.
    impossible.write_text(sdc.read_text().replace('-period 2.0','-period 0.001'))
    lib = read(ROOT/'build/pdk'/LIBERTY_PATH).timing('tt')
    log = runner.openroad('timing-control',scripts.timing(ROOT/'build/pdk',lib,impossible),executable('openroad'),inputs=lib)
    bad = timing(log)
    assert bad['setup_slack_ns']<0 and not timing_met(bad), 'Impossible clock control escaped'
    controls['impossible_clock'] = bad
    return controls


def run(out):
    return run_example(out,'counter4',check_controls,[
        'Predictive counter. Setup and hold are required at all three Liberty corners.',
        'All corners use nominal placement RC on signal and clock nets, with area and fringe capacitance.',
        'Hold repair runs after the clock tree. '
        'Setup optimization, fill, voltage-drop and current analysis are outside the flow.',
        'mapped_verilog_equivalence compares logic cones between matched flip-flops. '
        'It does not check the clock edge, which the mapped simulation checks.'])


if __name__ == '__main__':
    raise SystemExit(main('digital/counter',run))
