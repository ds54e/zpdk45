# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Sequenced user flow and durable per-stage input identities."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.liberty.config import CORNERS
from . import choices, scripts

ROOT = Path(__file__).resolve().parents[3]


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def kit_modules():
    """Include imported kit code as well as the subprocess helper sources."""
    paths = {Path(module.__file__).resolve() for module in tuple(sys.modules.values())
             if getattr(module, '__file__', None)}
    return sorted(p for p in paths if p.suffix == '.py' and ROOT in p.parents)


class StageFailure(RuntimeError):
    pass


class Runner:
    def __init__(self, out, inputs, jobs):
        self.out = Path(out).resolve()
        self.inputs = inputs
        self.jobs = jobs
        self.receipt = dict(schema_version=1, stages=[])
        home = self.out/'home'
        locations = {'HOME': home,
                     'XDG_STATE_HOME': home/'.local/state',
                     'XDG_CACHE_HOME': home/'.cache', 'XDG_CONFIG_HOME': home/'.config',
                     'XDG_DATA_HOME': home/'.local/share',
                     'XDG_RUNTIME_DIR': self.out/'runtime'}
        for directory in locations.values():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.env = {**os.environ, **{key: str(value) for key, value in locations.items()},
                    # Pinned Yosys needs a relative temporary path. Every stage
                    # starts in self.out, so this also confines its children.
                    'TMPDIR': '.',
                    'PYTHONDONTWRITEBYTECODE': '1',
                    'OMP_NUM_THREADS': str(jobs), 'QT_QPA_PLATFORM': 'offscreen'}

    def stage(self, name, command, inputs=(), outputs=()):
        paths = list(dict.fromkeys([*self.inputs, *inputs]))
        row = dict(name=name, command=list(map(str,command)),
                   inputs={str(p):sha(p) for p in paths}, exit_status=None)
        binary = Path(command[0])
        if binary.is_file():
            row['executable_sha256'] = sha(binary)
        self.receipt['stages'].append(row)
        def save():
            (self.out/'flow.json').write_text(json.dumps(self.receipt,indent=2)+'\n')
        save()
        started = time.monotonic()
        timeout = (choices.ROUTING_TIMEOUT_SECONDS if name == 'detailed-route'
                   else choices.STAGE_TIMEOUT_SECONDS)
        try:
            # A timed-out Yosys can leave ABC running unless its process group
            # is stopped too. Keep partial diagnostics and reap the parent.
            with subprocess.Popen(row['command'], cwd=self.out, env=self.env,
                    stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,
                    start_new_session=True) as process:
                try:
                    log, _ = process.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    log, _ = process.communicate()
                    log += '\nStage timed out; process group stopped.\n'
                    row['error'] = 'TimeoutExpired'
                row['exit_status'] = process.returncode
        except OSError as error:
            log = str(error)
            row['error'] = type(error).__name__
        row['outputs'] = {str(p):sha(self.out/p) for p in outputs if (self.out/p).is_file()}
        missing = set(map(str,outputs))-row['outputs'].keys()
        if row['exit_status']==0 and missing:
            row['error'] = 'Missing stage outputs: '+', '.join(sorted(missing))
        elif row['exit_status'] == 0 and name == 'synthesis' and re.search(
                r'^Warning: Resizing cell port ', log, re.M):
            row['error'] = 'Cell port width mismatch'
        elif row['exit_status'] == 0 and name == 'detailed-route':
            counts = re.findall(r'^ROUTED_ANTENNA_VIOLATIONS (0|[1-9][0-9]*)$', log, re.M)
            if len(counts) != 1:
                row['error'] = 'Missing or invalid routed antenna count'
            elif counts[0] != '0':
                row['error'] = f'Routed antenna violations: {counts[0]} (antennas.rpt)'
        if row['exit_status'] == 0 and 'error' in row:
            log += '\n'+row['error']+'\n'
        row['wall_seconds'] = round(time.monotonic()-started,3)
        (self.out/(name+'.log')).write_text(log)
        save()
        if row['exit_status'] != 0 or 'error' in row:
            raise StageFailure(name+' failed:\n'+log)
        print(name+': complete',flush=True)
        return log

    def openroad(self, name, text, binary, inputs=(), outputs=()):
        path = self.out/(name+'.tcl')
        path.write_text(f'set_thread_count {self.jobs}\n'+text+'\nexit\n')
        dependencies = [p for p in self.out.iterdir()
                        if p.suffix in ('.odb','.v','.sdc','.guide','.spef')
                        or p.name in ('scaled-floorplan.tsv', 'placement-buffers.txt',
                                      'design-buffers.txt', 'clock-repair-buffers.txt')]
        return self.stage(name,[binary,'-exit',str(path)],[path,*dependencies,*inputs],outputs)


def run(top, verilog, sdc, out, pdk, jobs, *, repair_hold=True, hold_dont_touch=()):
    from generators.klayout.manifest import executable
    hold_dont_touch = tuple(hold_dont_touch)
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',top):
        raise ValueError('Top must be a simple Verilog identifier')
    out, pdk, sdc = (Path(p).resolve() for p in (out,pdk,sdc))
    sources = [Path(p).resolve() for p in verilog]
    if not sources:
        raise ValueError('At least one Verilog source is required')
    if out.exists() and any(out.iterdir()):
        raise ValueError('Output directory must be empty')
    if any(out == p or out in p.parents for p in [pdk,sdc,*sources]):
        raise ValueError('Inputs must be outside the output directory')
    platform = pdk/'libs.tech/openroad'
    if not (platform/'config.mk').is_file():
        raise ValueError('Missing installed kit for --pdk; run make pdk or select an installed kit.')
    libraries = read(pdk/LIBERTY_PATH)
    liberty = libraries.path('tt')
    slow_liberty = libraries.path('ss')
    fast_liberty = libraries.path('ff', 'min')
    installed = [p for folder in (platform,pdk/'libs.tech/lef',pdk/'libs.ref/zpdk45_std',pdk/'tech')
                 for p in sorted(folder.rglob('*')) if p.is_file()]
    inputs = [*sources,sdc,*installed,ROOT/'tools/zpdk45_flow.py',
              ROOT/'env/tools.lock.json',*sorted(Path(__file__).parent.glob('*.py')),
              *kit_modules()]
    for p in inputs:
        if not p.is_file():
            raise ValueError('Missing flow input')
    out.mkdir(parents=True,exist_ok=True)
    runner = Runner(out,inputs,jobs)
    identity = Path(__file__).with_name('identity.py')
    runner.stage('tool-identity',[executable('python'),'-B',str(identity)],
                 [ROOT/'env/tools.lock.json',*sorted((ROOT/'env').glob('*.py')),
                  ROOT/'sources/openroad-orfs-26Q2.json'],['tool-versions.json'])
    synth = out/'synthesis.ys'
    synth.write_text(scripts.synthesis(top,sources,liberty))
    runner.stage('synthesis',[executable('yosys'),'-s',str(synth)],[synth],['synth.v','synth.json'])
    outputs = {'floorplan':['floorplan.odb'], 'placement':['placed.odb', 'placement-buffers.txt'],
               'clock-tree':['clock.odb'],
               'post-clock-repair':['electrical.odb', 'design-buffers.txt'],
               'power-grid':['power.odb'],
               'global-route':['global.odb','route.guide'],
               'detailed-route':['routed.odb','routed.def','routed.v','inventory.tsv','antennas.rpt']}
    for name,text in scripts.stages(pdk,top,liberty,sdc,slow_liberty=slow_liberty):
        if name == 'power-grid' and repair_hold:
            log = runner.openroad('hold-repair',
                scripts.hold_repair(pdk, fast_liberty, sdc, hold_dont_touch, database='electrical.odb'),
                executable('openroad'), outputs=['hold.odb'])
            runner.openroad('hold-check', scripts.hold_check(pdk, fast_liberty, sdc, hold_dont_touch),
                            executable('openroad'))
            # Keep the repaired clock database as the downstream input on a no-op.
            if 'HOLD_BUFFERS 0' not in log.splitlines():
                text = scripts.power_grid(pdk,liberty,sdc,'hold.odb')
        runner.openroad(name,text,executable('openroad'),outputs=outputs[name])
    runner.openroad('parasitics',scripts.parasitics(pdk,liberty,sdc),executable('openroad'),outputs=['nominal.spef'])
    for corner in CORNERS:
        timing_libraries = libraries.timing(corner)
        runner.openroad('timing-'+corner,scripts.timing(pdk,timing_libraries,sdc),
                        executable('openroad'),inputs=timing_libraries)
    job = out/'merge.json'
    job.write_text(json.dumps(dict(pdk=str(pdk),out=str(out),top=top)))
    helper = Path(__file__).with_name('physical.py')
    repairs = [out/name for name in ('design-buffers.txt', 'clock-repair-buffers.txt')
               if (out/name).exists()]
    runner.stage('merge',[executable('python'),'-B',str(helper),str(job)],
                 [job,out/'routed.def',out/'inventory.tsv',out/'synth.json',*repairs],
                 ['merged.gds','routed.cdl','physical.json'])
    return runner
