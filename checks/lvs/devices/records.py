# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent integer extraction records and comparison keys."""
import re
from fractions import Fraction
from checks.lvs.devices.oracle import expected_parameters, inputs
from generators.klayout.netlist_ref import contracts

def exact_decimal(value):
    value=Fraction(value)
    scale=1
    while (value*scale).denominator != 1:
        scale *= 10
        if scale>10**12: raise ValueError('Nondecimal geometry unit')
    places=len(str(scale))-1
    text=str(abs(int(value*scale))).zfill(places+1)
    return ('-' if value<0 else '')+(text[:-places]+'.'+text[-places:] if places else text)


def records(stdout):
    """Read only native MOS_EXTRACTED lines, never substitute the reference."""
    rows=[]
    _,dbu,_=inputs()
    names={contract['name'] for contract in contracts()}
    for line in stdout.splitlines():
        if not line.startswith('MOS_EXTRACTED\t'): continue
        fields=line.split('\t')
        if len(fields)!=9 or fields[1] not in names: raise ValueError('Malformed extracted record')
        _,kind,w,length,nf,d,g,s,b=fields
        if any(not re.fullmatch('[0-9]+',v) for v in (w,length,nf)):
            raise ValueError('Noninteger extracted record')
        rows.append(dict(device=kind,W_dbu=int(w),L_dbu=int(length),NF=int(nf),
                         W_nm=exact_decimal(int(w)*dbu),L_nm=exact_decimal(int(length)*dbu),
                         terminals=dict(D=d,G=g,S=s,B=b)))
    return rows


def key(record):
    t=record['terminals']
    return (record['device'],record['W_dbu'],record['L_dbu'],record['NF'],t['G'],t['B'],*sorted((t['D'],t['S'])))


def expected_records(case):
    result=[]
    spec=case['reference']
    for instance in spec['devices']:
        row=dict(device=instance['device'],**expected_parameters(instance['parameters']))
        row['terminals']={terminal:','.join(sorted(next(g for g in spec['expected_nets'] if label in g))) for terminal,label in instance['terminals'].items()}
        result.append(row)
    return result


