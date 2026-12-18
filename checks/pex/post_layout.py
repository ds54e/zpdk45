# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Analog observations with unchanged benches and resistance networks.

Capacitance changes are observations, not performance acceptance criteria.
The area-only and extended netlists are produced from the same layout audit.
"""
from pathlib import Path
from env.check_tools import guarded_run

from checks.common import single_thread_env
from checks.examples import waveforms
from checks.pex.netlist_oracle import shorted
from examples.analog.sim import benches, netlist
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import card_words, logical_lines, parse
from generators.pex.rules import ROOT


# The twelve native post-layout ngspice calls (two capacitance modes) each
# finished within 0.028 s.
POST_LAYOUT_HANG_SECONDS = 60


def offset(rows):
    """Input difference where the DC output crosses the bench common mode."""
    cm=benches.BENCH_SAMPLING['ota_common_mode_v']
    for a,b in zip(rows,rows[1:]):
        if a[2]==cm: return a[1]-cm
        if (a[2]-cm)*(b[2]-cm)<=0 and a[2]!=b[2]:
            return waveforms.crossing(a[1],b[1],a[2],b[2],cm)-cm
    return None


def check_connectivity(folder):
    """Compare both extracted circuits with their ordered schematic terminals."""
    for name in netlist.NAMES:
        design = netlist.load(name)
        cell = netlist.circuit_name(name)
        expected, _ = parse(netlist.render(design), cell)
        for suffix in ('.area-only.spice', '.spice'):
            path = Path(folder)/(name+suffix)
            text = path.read_text()
            pins = next((card_words(line)[2:] for line in logical_lines(text)
                         if line.split()[0].lower() == '.subckt'), [])
            if pins != design['pins']:
                raise ValueError(f'{path.name}: ordered external pins changed')
            actual, ignored = parse(shorted(text, design['nets']), cell)
            if ignored or actual != expected:
                raise ValueError(f'{path.name}: device connections changed after shorting parasitics')


def run(folder):
    """Simulate the extraction fixtures in both capacitance modes."""
    folder=Path(folder);output=[]
    libraries=ROOT/'build/pdk/libs.tech/ngspice'
    for bench in benches.BENCHES:
        name=bench.split('_',1)[0]
        if name not in netlist.NAMES:
            continue
        record=dict(bench=bench)
        for mode,suffix in (('area_only','.area-only.spice'),('with_edges','.spice')):
            circuit=(folder/(name+suffix)).read_text()
            deck,meta=benches.deck(bench,circuit,library_dir=libraries)
            work=folder/('post-'+bench+'-'+mode);work.mkdir()
            (work/'bench.cir').write_text(deck)
            process=guarded_run([executable('ngspice'), '-b', 'bench.cir'], cwd=work,
                                operation=f'{bench} post-layout {mode}', capture_output=True,
                                text=True, timeout=POST_LAYOUT_HANG_SECONDS, env=single_thread_env())
            log=process.stdout+'\n'+process.stderr
            (work/'run.log').write_text(log)
            data=(work/'wave.dat').read_text() if (work/'wave.dat').exists() else ''
            measured=waveforms.assess(process.returncode,log,data,meta)
            if measured['errors']:
                raise ValueError('Post-layout bench could not be measured: '+bench+' '+str(measured['errors']))
            if bench=='ota5t_dc': measured['measured']['input_offset_v']=offset(waveforms.parse(data,meta))
            record[mode]=measured['measured']
            record[mode+'_failed_checks']=measured['failed_checks']
        record['new_post_layout_misses']=sorted(set(record['with_edges_failed_checks'])-set(record['area_only_failed_checks']))
        output.append(record)
    return output
