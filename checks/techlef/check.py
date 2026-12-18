#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact technology LEF parse-back and pinned KLayout combined LEF reader."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import importlib.metadata
import re
from checks.common import ROOT, main
from checks.techlef.oracle import check_lef
from generators.digital.flow.kit_select import uses_euler
from generators.digital.library import EULER_NAMES
from generators.digital.stdcells.generate import ALL_NAMES
from generators.klayout.manifest import validate_manifest, check_python, check_version
from generators.klayout.release import kit_version


def mutations(text):
    pitch = re.search(r'  PITCH ([^;]+) ;',text)
    via = re.search(r'VIA VIA1_H\n.*?LAYER via1 ;\s+RECT ([^;]+) ;',text,re.S)
    assert pitch and via
    from decimal import Decimal
    delta = Decimal('0.0025')  # Project fault injection, not an acceptance tolerance.
    changed_pitch = text[:pitch.start(1)]+str(Decimal(pitch[1])+delta)+text[pitch.end(1):]
    box = via[1].split();box[2] = str(Decimal(box[2])+delta)
    changed_cut = text[:via.start(1)]+' '.join(box)+text[via.end(1):]
    diffusion = re.sub(r'(  ANTENNAAREARATIO (\S+) ;)', r'\1\n  ANTENNADIFFAREARATIO \2 ;',
                       text, count=1)
    assert diffusion != text
    early_end = text.replace('LAYER poly\n', 'END LIBRARY\nLAYER poly\n', 1)
    assert early_end != text
    conflicting_units, declarations = re.subn(r'^  DATABASE MICRONS \S+ ;$',
                                              r'  DATABASE MICRONS 100 ;\n\g<0>',
                                              text, flags=re.M)
    assert declarations == 1
    metal1 = text.index('LAYER metal1\n')
    metal1_end = text.index('END metal1\n', metal1)
    axis = text.index('    PARALLELRUNLENGTH ', metal1, metal1_end)
    conflicting_axis = text[:axis] + '    PARALLELRUNLENGTH 9\n' + text[axis:]
    return {'changed-pitch':changed_pitch, 'wrong-cut-size':changed_cut,
            'unexpected-diffusion-limit':diffusion, 'early-library-end':early_end,
            'conflicting-database-units':conflicting_units,
            'conflicting-spacing-table-axis':conflicting_axis}


def run(out):
    import klayout.db as db
    manifest = validate_manifest()
    check_python(manifest)
    version = importlib.metadata.version('klayout')
    check_version(version,manifest['tools']['klayout']['version'])
    path = ROOT/'build/pdk/libs.tech/lef/zpdk45.tech.lef'
    text = path.read_text()
    counts = check_lef(text)
    controls = 0
    diagnostics = {'early-library-end': 'early END LIBRARY',
                   'conflicting-database-units': 'duplicate DATABASE MICRONS declaration',
                   'conflicting-spacing-table-axis': 'metal1 SPACINGTABLE: duplicate PARALLELRUNLENGTH axis'}
    for name, broken in mutations(text).items():
        (out/(name+'.lef')).write_text(broken)
        try:
            check_lef(broken)
        except AssertionError as error:
            if name in diagnostics:
                assert str(error) == diagnostics[name], (
                    f'{name} expected {diagnostics[name]}, got {error!s}')
            controls += 1
        else:
            raise AssertionError(name+' escaped technology oracle')
    layout = db.Layout()
    layout.read(str(path))
    layout.read(str(ROOT/'build/pdk/libs.ref/zpdk45_std/lef/zpdk45_std.lef'))
    names = EULER_NAMES if uses_euler(kit_version(ROOT/'build/pdk/tech')) else ALL_NAMES
    assert {c.name for c in layout.top_cells()} == set(names)
    counts.update(cells=len(names), KLayout_reads=2, controls_detected=controls)
    return dict(counts=counts,tool_versions={'klayout':version},limits=[
        'Technology LEF defines per-metal antenna limits. The absence of a diffusion limit exempts connected n-diffusion in OpenROAD. Technology LEF has no cut or cumulative antenna limits, capacitance tables, end-of-line or area rules. The digital smoke check reads technology and cell LEF in OpenROAD and compares layer, via, library-cell and instance counts.'])


if __name__=='__main__':
    raise SystemExit(main('techlef',run))
