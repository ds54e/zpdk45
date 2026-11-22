# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Layout flat passive library syntax and fixed native acceptance cases."""
from copy import deepcopy
from decimal import Decimal
from generators.klayout import netlist_ref
from checks.lvs.devices import res_fixtures, dio_fixtures, mom_fixtures, var_fixtures


def spice(reference):
    """Render X<device name>, using the helper's authoritative terminal order."""
    contracts = netlist_ref.namespace()['MOS_SPEC']['devices']
    lines = ['.subckt '+reference['circuit']+' '+' '.join(g[0] for g in reference['expected_nets'])]
    for device in reference['devices']:
        contract = contracts[device['device']]
        nodes = [device['terminals'][t] for t in contract['terminals']]
        parameters = dict(device['parameters'])
        if device['device'] == 'cap_mom':
            parameters['bottom'] = int(parameters['bottom'][5:])
        values = [key+'='+str(parameters[key]) for key in contract['parameters']]
        lines.append(' '.join(['X'+device['name'], *nodes, device['device'], *values]))
    return '\n'.join([*lines, '.ends'])+'\n'


def baselines():
    return [res_fixtures.single(), dio_fixtures.single(kind='dio_np'),
            dio_fixtures.single(kind='dio_pn'), mom_fixtures.single(), var_fixtures.single()]


def registered_cases():
    res, np, pn, mom, var = baselines()
    r, dn, dp, c, v = [spice(case['reference']) for case in (res, np, pn, mom, var)]
    changed = deepcopy(res['reference'])
    ns = netlist_ref.namespace()
    step = Decimal(ns['exact_nm'](ns['MOS_SPEC']['grid_dbu']))
    changed['devices'][0]['parameters']['L'] += step
    extra = deepcopy(res['reference'])
    instance = deepcopy(extra['devices'][0]); instance['name'] = 'extra'
    extra['devices'].append(instance)
    return [
        ('var_model', var, v, 0, None),
        ('var_swapped', var, v.replace('XV0 X0G X0NW','XV0 X0NW X0G'), 1, None),
        ('var_width', var, v.replace('W=1000','W=1002.5'), 1, None),
        ('var_extra_m', var, v.replace('NF=2','NF=2 M=1'), 2, 'UNSUPPORTED_PARAMETER'),
        ('res', res, r, 0, None), ('dio_np', np, dn, 0, None),
        ('dio_pn', pn, dp, 0, None), ('mom', mom, c, 0, None),
        ('res_swap', res, r.replace('XR0 X0A X0B', 'XR0 X0B X0A'), 0, None),
        ('res_length', res, spice(changed), 1, None),
        ('mom_fingers', mom, c.replace('fingers=8', 'fingers=9'), 1, None),
        ('dio_swap', np, dn.replace('XD0 X0A X0K', 'XD0 X0K X0A'), 1, None),
        ('dio_type', np, dn.replace('dio_np', 'dio_pn'), 1, None),
        ('res_extra', res, spice(extra), 1, None),
        ('varactor', res, r.replace('res_poly', 'var_nmos'), 2, 'MISSING_PARAMETER'),
        ('suffix', res, r.replace('W=1000', 'W=1u'), 2, 'MALFORMED_PASSIVE_NUMBER: W'),
        ('missing', pn, dp.replace(' L=2000', ''), 2, 'MISSING_PARAMETER'),
        ('stack', mom, c.replace('bottom=1', 'bottom=5'), 2, 'UNSUPPORTED_MOM_STACK')]
