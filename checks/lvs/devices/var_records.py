# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent integer oracle for varactor extraction, including pin orientation."""
from fractions import Fraction
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[3]


def records(output):
    result=[]
    for line in output.splitlines():
        if line.startswith('VAR_EXTRACTED\t'):
            _,kind,w,length,nf,gate,well=line.split('\t')
            result.append(dict(device=kind,W=int(w),L=int(length),NF=int(nf),G=gate,NW=well))
    return result


def expected_records(case):
    dbu=Fraction(str(json.loads((ROOT/'tech/layers.json').read_text())['database_unit_nm']['value']))
    nets={label:','.join(sorted(group)) for group in case['reference']['expected_nets'] for label in group}
    result=[]
    for instance in case['reference']['devices']:
        if instance['device'] != 'var_nmos':continue
        p=instance['parameters']; t=instance['terminals']
        values=[Fraction(str(p[k]))/(dbu if k in ('W','L') else 1) for k in ('W','L','NF')]
        assert all(v.denominator==1 for v in values)
        result.append(dict(device='var_nmos',**dict(zip(('W','L','NF'),map(int,values))),G=nets[t['G']],NW=nets[t['NW']]))
    return result


def key(row):
    return tuple(row[k] for k in ('device','W','L','NF','G','NW'))
