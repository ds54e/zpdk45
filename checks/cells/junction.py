# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Paired zero-bias AC measurements of the installed cell transistor lines."""
from concurrent.futures import ThreadPoolExecutor
import math
import re
import subprocess
import time

from checks.common import ROOT, job_budget, write_json, single_thread_env
from checks.models.junction.check import ALLOWANCE, variant
from checks.cells.junction_geometry import compare, drawn_totals
from env.check_tools import guarded_run
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from models.fit.run import parse_library


# The slowest ngspice junction AC probe took 0.029 s with two processes.
JUNCTION_HANG_SECONDS = 60


def agrees(actual, expected):
    return (actual.keys() == expected.keys() and bool(expected)
            and all(math.isfinite(actual[k]) and expected[k] >= 0
                    and abs(actual[k]-expected[k]) <= ALLOWANCE*expected[k] for k in expected))


def without_terms(text):
    return re.sub(r'\s+(?:AS|AD|PS|PD)=\S+', '', text)


def expected_capacitance(totals, cards):
    scale = float(Inputs().dbu_nm)*1e-9
    result = {}
    for (net,polarity),geometry in totals.items():
        card = cards[polarity]
        # Shipped cards use equal source/drain junction coefficients.
        for stem in ('cj','cjsw','cjswg'):
            assert card[stem+'s'] == card[stem+'d'], 'Asymmetric junction coefficients'
        value = (geometry['area']*scale**2*card['cjs']
                 + geometry['isolation']*scale*card['cjsws']
                 + geometry['gate']*scale*card['cjswgs'])
        result[net] = result.get(net,0)+value
    return result


def sample(cell, text, library, folder, nets):
    """Keep D/G/S connectivity; expose bodies as one independent AC probe.

    All original nets are voltage-clamped at zero, including internal nets and
    supplies. Exposing the bodies also measures diffusion on its own body net.
    Four isolated copies give new/old geometry with/without junction charge.
    """
    folder.mkdir(parents=True,exist_ok=True)
    lines = ['* Project cell junction probe; zero bias, typical corner',
             '.options wnflag=1', '.temp 27']
    vectors = []
    instances = [line.split() for line in text.splitlines() if line.startswith('M')]
    all_nets = sorted({net for words in instances for net in words[1:5]})
    for index in range(4):
        section = variant(library,zero=bool(index%2))
        section = re.sub(r'\b([np]fet_core)(?=[.\s])', lambda m:m[1]+str(index),section)
        section = section.replace('_x','_x'+str(index)).replace('zpdk45_','zpdk45_'+str(index)+'_')
        lines.append(section)
        node = {net:f'c{index}n{j}' for j,net in enumerate(all_nets)}
        for j,net in enumerate(all_nets):
            source = f'v{index}n{j}'
            lines.append(f'{source} {node[net]} 0 0')
            if net in nets:
                vectors.append(f'imag(i({source}))')
        for words in instances:
            words = words[:]
            words[0] += 'c'+str(index)
            words[1:5] = [node[words[1]],node[words[2]],node[words[3]],'body']
            words[5] += str(index)
            line = ' '.join(words)
            lines.append(without_terms(line) if index >= 2 else line)
    lines += ['Vbody body 0 DC 0 AC 1', '.control', 'set wr_singlescale',
              'set wr_vecnames', 'set numdgt=17', 'ac lin 1 1e6 1e6',
              'wrdata ac.dat '+' '.join(vectors), 'quit', '.endc', '.end', '']
    (folder/'probe.cir').write_text('\n'.join(lines))
    result = guarded_run([executable('ngspice'), '-n', '-b', 'probe.cir'], cwd=folder,
                         operation=f'{cell.name} junction probe', capture_output=True, text=True,
                         timeout=JUNCTION_HANG_SECONDS, fresh=(folder/'ac.dat',), env=single_thread_env())
    log = result.stdout+result.stderr
    (folder/'ngspice.log').write_text(log)
    assert result.returncode == 0 and not re.search(r'error|fatal|unknown|aborted',log,re.I), cell.name+': junction simulation failed'
    values = list(map(float,(folder/'ac.dat').read_text().splitlines()[1].split()))[1:]
    ordered = [net for net in all_nets if net in nets]
    count = len(ordered)
    assert len(values) == 4*count, 'Incomplete junction AC output'
    return [{net:(values[offset+j]-values[offset+count+j])/(2*math.pi*1e6)
             for j,net in enumerate(ordered)} for offset in (0,2*count)]


def run(cells, installed, work, *, folded=False):
    start = time.monotonic()
    library = (ROOT/'models/lib/zpdk45.lib').read_text()
    cards = parse_library(library)
    section = library.split('.lib tt\n')[1].split('.endl tt')[0]
    version = subprocess.check_output([executable('ngspice'),'--version'],text=True)
    assert re.search(r'ngspice-44\.2\b',version), 'Pinned ngspice required'
    def execute(cell):
        text = (installed/(cell.name+'.cdl')).read_text()
        regions = compare(cell,text,folded)
        totals = drawn_totals(regions)
        expected = expected_capacitance(totals,cards)
        for _,_,net,_,_ in cell.labels:
            expected.setdefault(net,0.0)
        measured,old = sample(cell,text,section,work/cell.name,expected)
        return dict(cell=cell.name,nets=len(expected),regions=len(regions),
                    more_than_two_gates=sum(len(r['gate_edges'])>2 for r in regions),
                    drawn=[dict(net=r['net'],polarity=r['polarity'],
                                area_dbu2=r['area'],isolation_dbu=r['isolation'],
                                gate_edges_dbu=list(r['gate_edges'].values())) for r in regions],
                    expected=expected,measured=measured,old=old,
                    old_ratios={net:old[net]/value for net,value in expected.items() if value > 0},
                    matches=agrees(measured,expected))
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        records = list(pool.map(execute,(cell for cell in cells.values() if cell.devices)))
    write_json(work/'measurements.json',records)
    assert all(r['matches'] for r in records), 'Explicit cell junction terms differ from drawing'
    controls = {r['cell']:not agrees(r['old'],r['expected']) for r in records
                if r['cell'] in ('INV_X1','NAND2_X1')}
    write_json(work/'controls.json',controls)
    assert len(controls) == 2 and all(controls.values()), 'Old cell junction terms escaped'
    ratios = [(ratio,r['cell'],net) for r in records for net,ratio in r['old_ratios'].items()]
    write_json(work/'summary.json',dict(wall_seconds=time.monotonic()-start,
        smallest_old_ratio=min(ratios),largest_old_ratio=max(ratios),
        more_than_two_gates=[r['cell'] for r in records if r['more_than_two_gates']]))
    return dict(junction_cells=len(records),junction_nets=sum(len(r['old_ratios']) for r in records),
                junction_zero_nets=sum(r['nets']-len(r['old_ratios']) for r in records),
                junction_regions=sum(r['regions'] for r in records),junction_controls=len(controls))
