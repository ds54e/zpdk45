# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Screen delay circuits before drawing a candidate. Run with --delay-study."""
from checks.common import ROOT, write_json
from generators.digital.liberty.config import corner_conditions
from generators.digital.stdcells.generate import build, cdl, topology
from .measure import combinational

PORTS = topology('BUF_X1')[0]
PROPOSALS = ('chain', 'miller', 'keeper')


def proposal(kind):
    """Use the isolated pair's junctions for each proposed column."""
    stages = [('A', 'Z1', 200), ('Z1', 'Z2', 200), ('Z2', 'Z3', 200), ('Z3', 'Y', 200)]
    if kind == 'miller':
        # A complementary MOS capacitor between opposite-moving internal nodes.
        stages.append(('Z2', 'Z3', 200))
    elif kind == 'keeper':
        # Weak positive feedback opposes the start of each transition on Z2.
        stages.append(('Z3', 'Z2', 115))
    elif kind != 'chain':
        raise ValueError('Unknown delay proposal')
    name = 'DLY_'+kind
    lines = [f'.subckt {name} '+' '.join(PORTS)]
    for index, (gate, drain, width) in enumerate(stages):
        donor = cdl(build('BUF_X1', Wn=width, Wp=width))
        for row in donor.splitlines():
            if row.startswith('MB0'):
                identity, _, _, source, *rest = row.split()
                if kind == 'miller' and index == 4:
                    source = drain
                lines.append(' '.join((f'M{index}{identity[-1]}', drain, gate, source, *rest)))
    return name, '\n'.join([*lines, f'.ends {name}', '']), len(stages)/2


def select(results):
    eligible = [name for name, c in results.items() if name != 'BUF_X1' and c['area_in_buffers'] < 3
                and c['ff']['delay_in_buffers'] >= 3 and all(
                    c[k]['static_ok'] and c[k]['edge_difference'] < .25 and c[k]['transition_ok']
                    for k in ('tt', 'ff'))]
    return max(eligible, key=lambda n: results[n]['ff']['delay_in_buffers']/results[n]['area_in_buffers'],
                 default=None)


def study():
    work = ROOT/'build/checks/candidates/delay-study'
    work.mkdir(parents=True, exist_ok=True)
    summary = work/'result.json'
    summary.unlink(missing_ok=True)
    buf = (ROOT/'build/pdk/libs.ref/zpdk45_std/cdl/BUF_X1.cdl').read_text()
    results = {}
    for name, netlist, area in [('BUF_X1', buf, 1), *(proposal(k) for k in PROPOSALS)]:
        cell = dict(area_in_buffers=area)
        for corner in ('tt', 'ff'):
            nodes = ('AB',) if name == 'BUF_X1' else ('Z1', 'Z2', 'Z3')
            data = combinational(name, netlist, PORTS, 2, corner, work/name/corner, internal=nodes)
            edges = data['timing']['A']
            mean = sum(e['delay_ps'] for e in edges.values()) / 2
            difference = abs(edges['rise']['delay_ps'] - edges['fall']['delay_ps']) / mean
            reference = results.get('BUF_X1', {}).get(corner)
            # All forward-chain nodes have a DC path through an on transistor.
            voltage = corner_conditions(corner)[0]
            static_ok = all(abs(v - (bit ^ int(n in ('AB','Z1','Z3')))*voltage) <= .05*voltage
                            for n, values in data['static_volts'].items() for bit, v in enumerate(values))
            cell[corner] = dict(edges=edges, mean_delay_ps=mean, edge_difference=difference,
                                delay_in_buffers=mean/reference['mean_delay_ps'] if reference else 1,
                                transition_ok=all(e['transition_ps'] <= 2*reference['edges'][k]['transition_ps']
                                                  for k, e in edges.items()) if reference else True,
                                static_volts=data['static_volts'], static_ok=static_ok)
        results[name] = cell
    winner = select(results)
    write_json(summary, dict(circuits=results, selected=winner))
    print('Delay selection:', winner, flush=True)
