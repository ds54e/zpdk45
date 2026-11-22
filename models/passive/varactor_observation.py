# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Observe the transistor depletion inconsistency without fitting or acceptance."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
import csv
import json
import math

from models.passive import varactor as v
from models.passive.moscap import ROOT, cards
from models.passive.varactor_evidence import run as measure_pmos, csv_file


def observe(out):
    out=Path(out).resolve()
    native=measure_pmos(out/'pmos')
    with (out/'pmos/curves.csv').open() as handle:
        measured=list(csv.DictReader(handle))
    values=cards()
    delta=v.K*300.15/v.Q*math.log(values['pfet_core']['ngate']*values['nfet_core']['ngate']*1e12/v.NI_27_M3**2)
    rows=[];corners={}
    for corner in ('tt','ff','ss'):
        cap=v.capacitor(27,corner)
        selected=[r for r in measured if r['corner']==corner and float(r['gate_v']) > -float(r['threshold_magnitude_v'])]
        comparison=[]
        for r in selected:
            voltage=float(r['gate_v'])-delta
            solution=cap.point(voltage)['capacitance_f_m2']
            row=dict(corner=corner,pmos_gate_v=float(r['gate_v']),varactor_gate_v=voltage,
                pmos_cgg_f_m2=float(r['pmos_cgg_f_m2']),solution_f_m2=solution,
                relative_error=abs(float(r['pmos_cgg_f_m2'])/solution-1))
            comparison.append(row)
        rows+=comparison
        worst=max(comparison,key=lambda r:r['relative_error'])
        corners[corner]=dict(points=len(comparison),worst=worst,
            pmos_inversion_threshold_v=native['corners'][corner]['pmos_inversion_threshold_v'])
    csv_file(out/'shifted-curves.csv',rows)
    return dict(schema_version=1,library_sha256=v.identities(),physics_sha256=v.physics_identities(),temperature_c=27,
        probe_hz=v.FREQUENCY,gate_work_function_difference_v=delta,corners=corners,
        denominator='one-dimensional n+ varactor solution',
        statement="The transistor card's depletion capacitance is not consistent with its own doping parameter; the varactor follows the doping.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=ROOT/'build/varactor-observation')
    args=parser.parse_args()
    record=observe(args.out)
    (ROOT/'models/passive/varactor_observation.json').write_text(json.dumps(record,indent=2)+'\n')


if __name__=='__main__':main()
