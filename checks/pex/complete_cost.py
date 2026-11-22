# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cold writer measurements and post-layout forecasts with the existing benches."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from generators.pex.rules import ROOT, NETLIST_BYTE_LIMIT
from generators.klayout.manifest import executable


def record_process_peak(folder):
    """Save post-exec kernel high-water marks before Python and pool processes exit."""
    import atexit
    import sys
    from multiprocessing import util
    def save():
        lines = Path('/proc/self/status').read_text().splitlines()
        peak = next(int(s.split()[1])*1024 for s in lines if s.startswith('VmHWM:'))
        (Path(folder)/f'{os.getpid()}.json').write_text(json.dumps(dict(peak_bytes=peak)))
    def after_fork(_module):
        util.Finalize(None,save,exitpriority=-100)
    util.register_after_fork(sys.modules[__name__],after_fork)
    atexit.register(save)
    return save


def measure(argv, folder, env, *, process_limit=2_000_000_000, headroom_bytes=64_000_000):
    """Kernel high-water marks per observed process, plus wait4's tree maximum."""
    folder.mkdir(parents=True,exist_ok=True)
    import tempfile
    receipts = Path(tempfile.mkdtemp(prefix='memory-',dir=folder))
    hook = receipts/'sitecustomize.py'
    hook.write_text('from checks.pex.complete_cost import record_process_peak\n'
                    +f'record_process_peak({str(receipts.resolve())!r})\n')
    env = dict(env,PYTHONPATH=os.pathsep.join([str(receipts.resolve()),str(ROOT),
                                               env.get('PYTHONPATH','')]))
    # The embedded interpreter resets PYTHONPATH at startup. Wrap its macro
    # so that both KLayout and the numerical children save their final HWM.
    if '-r' in argv:
        argv = list(argv)
        index = argv.index('-r')+1
        macro = Path(argv[index]).resolve()
        observed = receipts/'observed.py'
        observed.write_text('import os, sys\nfrom pathlib import Path\n'
                            + f'sys.path.insert(0,{str(ROOT)!r})\n'
                            + 'from checks.pex.complete_cost import record_process_peak\n'
                            + f'os.environ["PYTHONPATH"] = {env["PYTHONPATH"]!r}\n'
                            + f'_save = record_process_peak({str(receipts.resolve())!r})\n'
                            + f'Path({str(receipts / "reader-started")!r}).touch()\n'
                            + f'_macro = Path({str(macro)!r})\n'
                            + 'try:\n    exec(compile(_macro.read_bytes(),str(_macro),"exec"),globals())\n'
                            + 'finally:\n    _save()\n')
        argv[index] = str(observed.resolve())
    peaks = {}
    concurrent = 0
    writer_concurrent = 0
    aggregate = 0
    memory_stop = None
    peak_sample = {}
    start_load = os.getloadavg()
    start_ns = time.time_ns()
    start = time.monotonic()
    with (folder/'command.log').open('w') as log:
        proc = subprocess.Popen(argv,stdout=log,stderr=subprocess.STDOUT,env=env,start_new_session=True)
        while True:
            pid, status, usage = os.wait4(proc.pid,os.WNOHANG)
            if pid:
                proc.returncode = os.waitstatus_to_exitcode(status)
                break
            pending = [proc.pid]
            seen = set()
            resident = {}
            while pending:
                pid = pending.pop()
                if pid in seen:
                    continue
                seen.add(pid)
                base = Path('/proc')/str(pid)
                try:
                    data = dict(line.split(':',1) for line in (base/'status').read_text().splitlines()
                                if ':' in line)
                    if 'VmHWM' in data:
                        peak = int(data['VmHWM'].split()[0])*1024
                        peaks[pid] = max(peaks.get(pid,0),peak)
                        resident[pid] = int(data['VmRSS'].split()[0])*1024
                    pending.extend(int(s) for s in (base/'task'/str(pid)/'children').read_text().split())
                except (FileNotFoundError,ProcessLookupError):
                    pass
            rss = sum(resident.values())
            if rss > aggregate:
                aggregate = rss
                peak_sample = dict(unix_ns=time.time_ns(),process_rss_bytes=resident)
            concurrent = max(concurrent,len(seen))
            if (receipts/'reader-started').is_file():
                writer_concurrent = max(writer_concurrent,len(seen))
            # Allow for allocations between samples. The receipt gives the
            # observed high-water mark, including on a protective termination.
            headroom = min(headroom_bytes, process_limit//20)
            if memory_stop is None and max(peaks.values(), default=0) >= process_limit-headroom:
                memory_stop = dict(pid=max(peaks, key=peaks.get), headroom_bytes=headroom,
                                   process_limit_bytes=process_limit)
                os.killpg(proc.pid, signal.SIGKILL)
            time.sleep(.005)
    post_exec = {int(p.stem):json.loads(p.read_bytes())['peak_bytes'] for p in receipts.glob('*.json')}
    for pid,peak in post_exec.items():
        peaks[pid] = max(peak,peaks.get(pid,0))
    peak_sum = sum(sorted(peaks.values(),reverse=True)[:concurrent])
    result = dict(concurrent_hwm_upper_estimate_bytes=peak_sum,exit_hwm_bytes=post_exec,start_unix_ns=start_ns,end_unix_ns=time.time_ns(),start_load=start_load,
                  seconds=time.monotonic()-start,exit=proc.returncode,per_process_hwm_bytes=peaks,
                  wait4_max_bytes=usage.ru_maxrss*1024,peak_sampled_total_bytes=aggregate,peak_sample=peak_sample,
                  max_observed_processes=concurrent,max_writer_processes=writer_concurrent,sample_seconds=.005,memory_stop=memory_stop)
    (folder/'timing.json').write_text(json.dumps(result,indent=2))
    if proc.returncode:
        raise ValueError(f'{folder.name}: writer exited {proc.returncode}')
    return result


def analog_native(folder, name, mode):
    from examples.analog.layout import build as layouts
    from generators.pex import spice_writer
    folder = Path(folder)
    report = spice_writer.write(layouts.load(name),folder.parent/(name+'.gds'),
                                folder/(name+'.spice'),wire_model=mode,section_store=folder/'store')
    (folder/'report.json').write_text(json.dumps(report['capacitance_report']))


def forecast(work):
    from checks.examples import waveforms
    from examples.analog.sim import benches
    rows = []
    for bench in ('inv_tran','ota5t_ac'):
        name = bench.rsplit('_',1)[0]
        for mode in ('present','complete'):
            folder = work/(name+'-'+mode)
            deck,meta = benches.deck(bench,(folder/(name+'.spice')).read_text(),
                                     library_dir=ROOT/'build/pdk/libs.tech/ngspice')
            (folder/'bench.cir').write_text(deck)
            proc = subprocess.run([executable('ngspice'),'-b','bench.cir'],cwd=folder,
                                  capture_output=True,text=True,timeout=120)
            log = proc.stdout+'\n'+proc.stderr
            (folder/'bench.log').write_text(log)
            obs = waveforms.assess(proc.returncode,log,(folder/'wave.dat').read_text(),meta)
            if obs['errors']:
                raise ValueError(f'{bench}: {obs["errors"]}')
            rows.append(dict(mode=mode,**obs))
    (work/'forecast.json').write_text(json.dumps(rows,indent=2))


def cost(work, repeat=True):
    from checks.common import job_budget
    from checks.pex.complete_corpus import dense_block
    from examples.analog.layout import build as layouts
    if job_budget() < 6:
        raise ValueError('Cold writer qualification requires six allocated processes')
    work.mkdir(exist_ok=True,parents=True)
    env = {**os.environ,'QT_QPA_PLATFORM':'offscreen','ZPDK45_JOBS':'6'}
    rows = {}
    for name in ('inv','mirror','ota5t','dense'):
        if name != 'dense':
            layouts.write_gds(layouts.build(layouts.load(name)),work/(name+'.gds'))
        runs = {}
        for mode in (('complete',) if name=='dense' else ('present','complete')):
            folder = (work/(name+'-'+mode)).resolve()
            folder.mkdir(exist_ok=True)
            if (folder/'store').exists():
                raise ValueError('Cold timing requires a fresh store directory')
            if name == 'dense':
                code = ('from checks.pex.complete_native import run\nrun('+repr(dict(
                    cases=[dict(name='dense',wires=dense_block(),resistance=True)],
                    folder=str(folder),store=str(folder/'store')))+')\n')
            else:
                code = ('from checks.pex.complete_cost import analog_native\n'
                        +f'analog_native({str(folder)!r},{name!r},{mode!r})\n')
            runner = folder/'writer.py'
            runner.write_text('import sys\nsys.path.insert(0,'+repr(str(ROOT))+')\n'+code)
            # The present model takes a numerical process count. The complete
            # writer takes the overall budget and reserves its two callers.
            run_env = dict(env, ZPDK45_JOBS='4') if mode == 'present' else env
            timing = measure([executable('klayout'),'-b','-r',str(runner)],folder,run_env)
            if mode == 'complete' and name == 'inv':
                two = work/'two-process'
                two.mkdir()
                macro = two/'writer.py'
                macro.write_text(runner.read_text().replace(repr(str(folder)), repr(str(two.resolve()))))
                budget = measure([executable('klayout'),'-b','-r',str(macro)],two,dict(env,ZPDK45_JOBS='2'))
                if budget['max_writer_processes'] > 2 or (two/'inv.spice').read_bytes() != (folder/'inv.spice').read_bytes():
                    raise ValueError('Two-process writer budget or emitted inverter netlist changed')
            spice = (folder/(name+'.spice')).read_text()
            report = (json.loads((folder/'dense.json').read_text())['report'] if name=='dense'
                      else json.loads((folder/'report.json').read_text()))
            runs[mode] = dict(timing=timing,bytes=len(spice.encode()),limit=NETLIST_BYTE_LIMIT,
                              capacitors=sum(s.startswith('C') for s in spice.splitlines()),
                              resistors=sum(s.startswith('R') for s in spice.splitlines()),
                              retained_parallel=report.get('retained_parallel_count',0),
                              complete=report.get('complete_stretches',0),
                              outside=report.get('fallback_count',0),solves=report['section_solves'],
                              totals=report['net_totals_F'])
            if report['section_solves'] == 0 or runs[mode]['bytes'] >= NETLIST_BYTE_LIMIT:
                raise ValueError(f'{name}: missing cold solve or over-limit output')
        rows[name] = runs
        if name != 'dense':
            runs['ratio'] = runs['complete']['timing']['seconds']/runs['present']['timing']['seconds']
            runs['net_changes'] = {n:dict(before=v,after=runs['complete']['totals'][n],
                                           relative=runs['complete']['totals'][n]/v-1 if v else None)
                                   for n,v in runs['present']['totals'].items()}
        else:
            result = runs['complete']
            if result['outside']:
                from checks.pex.complete_proof import native
                reference, = native([dict(name='dense-present',wires=dense_block(),resistance=True,
                                          wire_model='present')],work/'dense-baseline',jobs=1)
                complete = json.loads((folder/'dense.json').read_bytes())
                if result['outside'] != 128 or complete['caps'] != reference['caps']:
                    raise ValueError('Dense fallback differs from the present model')
            elif result['capacitors'] != 128*129//2:
                raise ValueError('Incomplete dense capacitance netlist')
            if result['resistors'] != 128:
                raise ValueError('Incomplete dense resistance netlist')
        (work/'cost.json').write_text(json.dumps(rows,indent=2))
    missed = []
    if rows['dense']['complete']['outside']:
        missed.append('dense complete-model coverage')
    for name,runs in rows.items():
        if name == 'dense':
            if runs['complete']['timing']['seconds'] > 600:
                missed.append('dense elapsed time')
        elif runs['ratio'] > 3:
            missed.append(name+' time ratio')
        for mode in ('present','complete'):
            if mode not in runs:
                continue
            measured = runs[mode]['timing']
            if max(measured['wait4_max_bytes'],*measured['per_process_hwm_bytes'].values()) > 2_000_000_000:
                missed.append(name+' '+mode+' process memory')
            if measured['max_writer_processes'] > 6:
                missed.append(name+' '+mode+' writer process count')
            if measured['peak_sampled_total_bytes'] >= 16_000_000_000:
                missed.append(name+' '+mode+' aggregate memory')
    (work/'cost-lines.json').write_text(json.dumps(dict(missed=missed)))
    forecast(work)
    if repeat and any('time' in label for label in missed):
        cost(work/'repeat',repeat=False)
    elif missed:
        raise ValueError('Cold writer qualification missed '+', '.join(missed))
