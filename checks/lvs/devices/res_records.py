# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent integer extraction records and comparison keys."""
import re
from fractions import Fraction
from checks.lvs.devices import res_oracle as oracle

def records(stdout):
    rows=[]
    for line in stdout.splitlines():
        if not line.startswith('RES_EXTRACTED\t'):continue
        fields=line.split('\t')
        if len(fields)!=6 or fields[1]!='res_poly' or any(not re.fullmatch('[0-9]+',v) for v in fields[2:4]):
            raise ValueError('Malformed integer resistor record')
        _,kind,w,length,a,b=fields
        rows.append(dict(device=kind,W_dbu=int(w),L_dbu=int(length),terminals=dict(A=a,B=b)))
    return rows


def key(row):
    return (row['device'],row['W_dbu'],row['L_dbu'],*sorted(row['terminals'].values()))


def expected_records(case):
    spec=case['reference'];rows=[]
    for device in spec['devices']:
        terminals={t:','.join(sorted(next(g for g in spec['expected_nets'] if label in g)))
                   for t,label in device['terminals'].items()}
        rows.append(dict(device=device['device'],**oracle.expected_parameters(device['parameters']),terminals=terminals))
    return rows


