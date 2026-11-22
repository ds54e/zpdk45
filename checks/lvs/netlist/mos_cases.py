# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""MOS SPICE fixtures and deliberate parameter and pin errors."""
from checks.lvs.devices import fixtures
from generators.klayout import netlist_ref

def spice(case):
    ref=case['reference']
    lines=['.subckt '+ref['circuit']+' '+' '.join(g[0] for g in ref['expected_nets'])]
    for d in ref['devices']:
        contract=next(c for c in netlist_ref.contracts() if c['name']==d['device'])
        p=d['parameters']
        values=dict(W="'"+str(p['W'])+'*'+str(p['NF'])+"*1e-9'",L="'"+str(p['L'])+"*1e-9'",NF=p['NF'],M=p['M'])
        lines.append(' '.join([d['name'],*(d['terminals'][t['name']] for t in contract['terminals']),
                               contract['spice_model'],*(k+'='+str(v) for k,v in values.items())]))
    return '\n'.join(lines+['.ends'])+'\n'


def exact_api_number(value):
    """Bridge exact decimals to the existing PCell API without rounding."""
    from fractions import Fraction
    exact=Fraction(value)
    if exact.denominator == 1:
        return exact.numerator
    candidate=float(exact)
    # Check both binary representation and the API's str -> Fraction protocol.
    if Fraction.from_float(candidate) != exact or Fraction(str(candidate)) != exact:
        raise ValueError('Width is not exactly representable by the numeric API')
    return candidate


def registered_cases():
    """Construct the actual nine native cases, also exercised by light tests."""
    n=fixtures.single(name='NFET',kind='nfet_core')
    p=fixtures.single(name='PFET',kind='pfet_core')
    texts={'nfet':spice(n),'pfet':spice(p)}
    spec=netlist_ref.namespace()['MOS_SPEC']
    step=spec['grid_dbu']
    if step != spec['devices']['nfet_core']['parameters']['W']['grid']:
        raise ValueError('GRID.1 and nfet W contract grid differ')
    from decimal import Decimal
    width=Decimal(n['reference']['devices'][0]['parameters']['W'])+Decimal(netlist_ref.namespace()['exact_nm'](step))
    changed=fixtures.single(name='NFET',kind='nfet_core',W=exact_api_number(width))
    return [('nfet',n,texts['nfet'],0,None),('pfet',p,texts['pfet'],0,None),
           ('width',n,spice(changed),1,None),
           ('gate_bulk',p,texts['pfet'].replace('M0 X0D X0G X0S X0B','M0 X0D X0B X0S X0G'),1,None),
           ('extra',n,texts['nfet'].replace('.ends',texts['nfet'].splitlines()[1].replace('M0 ','Mextra ')+'\n.ends'),1,None),
           ('multiplier',n,texts['nfet'].replace('M=1','M=2'),1,None),
           ('hierarchy',n,texts['nfet'].replace('M0 ','X0 '),2,'NOT_SUPPORTED_ELEMENT'),
           ('number',n,texts['nfet'].replace("W='1000*2*1e-9'",'W=bad'),2,'MALFORMED_NUMBER'),
           ('passive',n,texts['nfet'].replace('M0 X0D X0G X0S X0B nfet_core', 'RES0 X0D X0G res_poly'),2,'NOT_SUPPORTED_ELEMENT')]


