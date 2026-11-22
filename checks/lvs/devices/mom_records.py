# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent integer extraction records and comparison keys."""
import re
from fractions import Fraction
from checks.lvs.devices import mom_oracle as oracle

def records(stdout):
    rows=[]
    for line in stdout.splitlines():
        if not line.startswith('MOM_EXTRACTED\t'):continue
        fields=line.split('\t')
        if len(fields)!=8 or fields[1]!='cap_mom' or any(not re.fullmatch('[0-9]+',v) for v in fields[2:6]):
            raise ValueError('Malformed integer MOM record')
        _,kind,bottom,top,count,length,a,b=fields
        rows.append(dict(device=kind,bottom=int(bottom),top=int(top),fingers=int(count),L_dbu=int(length),terminals=dict(A=a,B=b)))
    return rows


def key(row):
    return (row['device'],row['bottom'],row['top'],row['fingers'],row['L_dbu'],*sorted(row['terminals'].values()))


def expected_records(case):
    spec=case['reference'];rows=[]
    for device in spec.get('devices',[]):
        if device['device']!='cap_mom':continue
        terminals={t:','.join(sorted(next(g for g in spec['expected_nets'] if label in g))) for t,label in device['terminals'].items()}
        rows.append(dict(device='cap_mom',**oracle.expected_parameters(device['parameters']),terminals=terminals))
    return rows


