# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Analog observations with unchanged benches and resistance networks.

Capacitance changes are observations, not performance acceptance criteria.
The area-only and extended netlists are produced from the same layout audit.
"""
from pathlib import Path
import subprocess

from checks.examples import waveforms
from examples.analog.sim import benches, netlist
from generators.klayout.manifest import executable
from generators.pex.rules import ROOT


def offset(rows):
    """Input difference where the DC output crosses the bench common mode."""
    cm=benches.BENCH_SAMPLING['ota_common_mode_v']
    for a,b in zip(rows,rows[1:]):
        if a[2]==cm: return a[1]-cm
        if (a[2]-cm)*(b[2]-cm)<=0 and a[2]!=b[2]:
            return waveforms.crossing(a[1],b[1],a[2],b[2],cm)-cm
    return None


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
            process=subprocess.run([executable('ngspice'),'-b','bench.cir'],cwd=work,
                                   capture_output=True,text=True,timeout=120)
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
