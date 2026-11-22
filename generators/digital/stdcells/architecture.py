# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rule-derived architecture. All public dimensions are in nm."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from fractions import Fraction
import json
from generators.pcells.tapvia import Inputs, ROOT


def derive(root=ROOT):
    i = Inputs(root)
    def r(key):
        return i.rule(key)*i.dbu_nm
    gate = r('POLY.1')
    contact = r('CONTACT.1')
    pitch = max(contact+2*r('CONTACT.6')+gate, gate+r('POLY.2'))
    grid = r('GRID.1')
    if pitch % grid:
        raise ValueError('Architecture pitch is off grid')
    return dict(schema_version=1, units='nm', grid_nm=float(grid),
                gate_length_nm=float(gate), gate_pitch_nm=float(pitch),
                site_pitch_nm=float(pitch), gate_pitch_grid_steps=int(pitch/grid),
                contact_to_gate_nm=float((pitch-gate-contact)/2),
                row_height_nm=float(10*(r('METAL2.1')+r('METAL2.2'))),
                sd_metal_width_nm=float(max(contact,r('METAL1.1'))),
                sd_metal_end_enclosure_nm=float(r('METAL1.3')),
                well_gap_nm=float(r('WELL.2')),
                opposite_active_gap_nm=float(2*r('ACTIVE.3')+r('WELL.2')),
                tap_distance_nm=float(r('PRJ.WELL.TAP.1')),
                routing_layers=['metal1'],
                pin_grid_nm=float(grid),
                policy='Fixed X1 geometry; W/L are checked against devices/ and the template envelope. No characterization.')


def load(root=ROOT):
    expected=derive(root)
    stored=json.loads((Path(__file__).parent/'architecture.json').read_text())
    if stored != expected:
        raise ValueError('Stale architecture.json; recompute from tech/')
    return expected


if __name__ == '__main__':
    print(json.dumps(derive(), indent=2))
