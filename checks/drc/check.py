#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rule-by-rule layouts, exact marker locations and independent density controls."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import subprocess
from checks.common import main, ROOT
from checks.drc.fixtures import all_cases, write_layout, untapped_islands
from checks.drc.verify import verify, marker_center
from checks.drc.density_oracle import (array_shapes, expected_density, compare_density,
    boundary_controls, validate_boundary_hand_expectations, to_dbu)
from checks.drc.runtime import invoke, items, identities
from generators.klayout.generate import generate, load_tech, reached_rules


def run(out):
    import klayout.db as db
    doc = load_tech()
    deck = generate(out)/'drc/zpdk45.drc'
    counts = {'rules': len(reached_rules(doc))}
    for bad, label in ((False, 'positives'), (True, 'negatives')):
        cases = all_cases(bad, doc)
        locations = write_layout(cases, out/(label+'.gds'), doc)
        invoke(deck, out/(label+'.gds'), out/(label+'.lyrdb'))
        actual = items(out/(label+'.lyrdb'))
        observed = verify(actual, locations)
        compare_density(actual, expected_density(array_shapes(cases, doc=doc), doc), doc)
        for case, location in zip(cases, locations):
            x1,y1,x2,y2 = location['bbox_um']
            count = sum(i['rule']=='PRJ.WELL.TAP.2' and x1<=marker_center(i)[0]<x2
                        and y1<=marker_center(i)[1]<y2 for i in actual)
            assert count == len(untapped_islands(case['shapes'], doc)), location['case_id']
        if bad:
            assert all(c['rule'] in observed[c['case_id']] for c in locations)
        counts[label] = len(cases)
        if not bad:
            counts['fully_clean_layouts'] = sum(not c['expected'] for c in cases)
        else:
            counts['combined_category_layouts'] = sum(len(c['expected'])>1 for c in cases)
    controls = boundary_controls(doc)
    for control in controls:
        expected = validate_boundary_hand_expectations(control, doc)
        ly = db.Layout(); ly.dbu = doc['layers.json']['database_unit_nm']['value']/1000
        cell = ly.create_cell('DENSITY_'+control['case_id'])
        layers = {l['name']:ly.layer(l['gds_layer'],l['purposes']['drawing']) for l in doc['layers.json']['layers']}
        for name,*box in control['shapes']:
            cell.shapes(layers[name]).insert(db.Box(*(to_dbu(x,ly.dbu*1000) for x in box)))
        stem = out/control['case_id']
        ly.write(str(stem.with_suffix('.gds')))
        invoke(deck, stem.with_suffix('.gds'), stem.with_suffix('.lyrdb'))
        compare_density(items(stem.with_suffix('.lyrdb')), expected, doc, full_report=True)
    counts['density_controls'] = len(controls)
    from checks.drc.layer_controls import verify_layer_removals, verify_contact_terms
    counts['layer_removal_controls'] = len(verify_layer_removals(out, doc))
    counts['contact_term_controls'] = len(verify_contact_terms(out, doc))
    counts['density_layer_cases'] = sum(c['kind'] in ('density_min','density_max') for c in cases)
    from checks.drc.wide_space import verify_wide_space
    counts['wide_spacing_comparisons'] = verify_wide_space(out, doc)
    counts['wide_spacing_filter_controls'] = 2*counts['wide_spacing_comparisons']
    # Exercise the public command, including clean/violation/tool-error exits.
    for bad in (False, True):
        case = next(c for c in all_cases(bad,doc) if c['rule']=='METAL1.1')
        path=out/('cli-bad.gds' if bad else 'cli-clean.gds')
        write_layout([case],path,doc)
        args=[sys.executable,str(ROOT/'tools/zpdk45_drc.py'),'--layout',str(path),
              '--report',str(out/('cli-bad.lyrdb' if bad else 'cli-clean.lyrdb'))]
        result=subprocess.run(args,capture_output=True,text=True)
        (out/('cli-bad.log' if bad else 'cli-clean.log')).write_text(result.stdout+'\n'+result.stderr)
        assert result.returncode==int(bad), 'DRC CLI exit differs'
    result=subprocess.run(args+['--klayout',str(out/'missing-tool')],capture_output=True,text=True)
    assert result.returncode==2
    counts['cli_cases']=3
    return dict(counts=counts, tool_versions={'klayout':identities()['tools']['klayout']['version']},
                limits=['Wide-spacing comparisons include L shapes, holes and triangles. The triangles alone produce no markers and do not establish that the rectilinear guard is necessary.'])


if __name__ == '__main__':
    raise SystemExit(main('drc', run))
