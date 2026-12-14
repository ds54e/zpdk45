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
from tools.zpdk45_drc import run_tool
from . import kit_select, scripts
from .validate import macro_plan, macro_synthesis

ROOT = Path(__file__).resolve().parents[3]
VERILOG_SUFFIXES = ('.v', '.sv', '.vh', '.svh')
VERILOG_TOKEN = re.compile(
    r'`include(?>(?:\s|//[^\n]*|/\*.*?\*/)+)(?:"(?P<quoted>[^"]+)"|<(?P<angle>[^>]+)>)'
    r'|(?P<trivia>\s+|//[^\n]*|/\*.*?(?:\*/|\Z))'
    r'|`"(?:`\\`"|\\.|[^"\\])*`"|"(?:\\.|[^"\\])*(?:"|\\?\Z)|\\\S*|[^`"\\/\s]+|.', re.S | re.A)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verilog_includes(sources, *, cwd=None):
    """Find literal include dependencies in first-encounter order."""
    roots = {p: p.resolve() for p in sources if p.suffix.lower() in VERILOG_SUFFIXES}
    headers = {}
    active, visited = set(), set()

    def visit(path):
        current, parent = path.resolve(), path.parent.resolve()
        if current in active:
            raise ValueError(f'Cyclic Verilog include: {current}')
        if (current, parent) in visited:
            return
        active.add(current)
        source = current.read_bytes().decode('utf-8', 'surrogateescape')
        line_start = True
        for token in VERILOG_TOKEN.finditer(source):
            if token['trivia']:
                line_start |= '\n' in token['trivia']
                continue
            if line_start and (name := token['quoted'] or token['angle']):
                target = path.parent / name
                if not target.is_file():
                    raise ValueError(f'Missing Verilog include: {target} (included by {path})')
                resolved = target.resolve()
                if cwd is not None and (shadow := cwd / name).is_file() and (
                        shadow.resolve(), shadow.parent.resolve()) != (resolved, target.parent.resolve()):
                    raise ValueError(f'Verilog include {target} is shadowed by {shadow}')
                headers[resolved] = None
                visit(target)
            line_start = False
        active.remove(current)
        visited.add((current, parent))

    for root in roots:
        visit(root)
    root_paths = set(roots.values())
    return [p for p in headers if p not in root_paths]


def kit_modules():
    """Include imported kit code as well as the subprocess helper sources."""
    paths = {Path(module.__file__).resolve() for module in tuple(sys.modules.values())
             if getattr(module, '__file__', None)}
    return sorted(p for p in paths if p.suffix == '.py' and ROOT in p.parents)


class StageFailure(RuntimeError):
    pass


class Runner:
    def __init__(self, out, inputs, jobs, *, timeout=None, headers=()):
        self.out = Path(out).resolve()
        self.inputs = inputs
        # Rediscover preflight headers through their include spellings.
        self.preflight_headers = set(headers)
        self.jobs = jobs
        self.timeout = timeout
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
        sources = (p for p in map(Path, paths) if p.suffix.lower() in VERILOG_SUFFIXES
                   and p not in self.preflight_headers and p.is_file())
        headers = verilog_includes(sources, cwd=self.out)
        paths = list(dict.fromkeys([*paths, *headers]))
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
        timeout_note = ''
        options = dict(cwd=self.out, env=self.env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, start_new_session=True)
        try:
            if self.timeout is None:
                with subprocess.Popen(row['command'], **options) as process:
                    log, _ = process.communicate()
                    row['exit_status'] = process.returncode
            else:
                result = run_tool(row['command'], timeout=self.timeout, **options)
                log = result.stdout
                row['exit_status'] = result.returncode
        except subprocess.TimeoutExpired as error:
            log = error.output or b''
            timeout_note = '\nStage timed out; process group stopped.\n'
            row['error'] = 'TimeoutExpired'
            row['exit_status'] = -signal.SIGKILL
        except OSError as error:
            log = str(error)
            row['error'] = type(error).__name__
        unreadable_log = None
        if isinstance(log, bytes):
            try:
                log = log.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
            except UnicodeDecodeError as error:
                unreadable_log = log
                log = f'Unreadable stage log (invalid UTF-8 at byte {error.start}): {error.reason}'
                row['error'] = f'{row["error"]}. {log}' if 'error' in row else log
        log += timeout_note
        row['outputs'] = {str(p):sha(self.out/p) for p in outputs if (self.out/p).is_file()}
        if row['exit_status'] == 0 and 'error' not in row:
            missing = set(map(str,outputs))-row['outputs'].keys()
            if missing:
                row['error'] = 'Missing stage outputs: '+', '.join(sorted(missing))
            elif name == 'synthesis' and re.search(r'^Warning: Resizing cell port ', log, re.M):
                row['error'] = 'Cell port width mismatch'
            elif name == 'detailed-route':
                counts = re.findall(r'^ROUTED_ANTENNA_VIOLATIONS (0|[1-9][0-9]*)$', log, re.M)
                if len(counts) != 1:
                    row['error'] = 'Missing or invalid routed antenna count'
                elif counts[0] != '0':
                    row['error'] = f'Routed antenna violations: {counts[0]} (antennas.rpt)'
            if 'error' in row:
                log += '\n'+row['error']+'\n'
        row['wall_seconds'] = round(time.monotonic()-started,3)
        log_path = self.out/(name+'.log')
        if unreadable_log is None:
            log_path.write_text(log, encoding='utf-8')
        else:
            log_path.write_bytes(unreadable_log + timeout_note.encode('utf-8'))
        save()
        if row['exit_status'] != 0 or 'error' in row:
            raise StageFailure(name+' failed:\n'+(timeout_note.lstrip('\n') if timeout_note else log))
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


def run(top, verilog, sdc, out, pdk, jobs, *, repair_hold=True, hold_dont_touch=(), timeout=None,
        macro_manifest=None):
    from generators.klayout.manifest import executable
    hold_dont_touch = tuple(hold_dont_touch)
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',top):
        raise ValueError('Top must be a simple Verilog identifier')
    out, pdk, sdc = (Path(p).resolve() for p in (out,pdk,sdc))
    sources = [Path(p).resolve() for p in verilog]
    if not sources:
        raise ValueError('At least one Verilog source is required')
    if any(out == p or out in p.parents for p in [pdk,sdc,*sources]):
        raise ValueError('Inputs must be outside the output directory')
    if any(not p.is_file() for p in sources):
        raise ValueError('Missing flow input')
    macro = macro_plan(macro_manifest, pdk) if macro_manifest else None
    headers = verilog_includes([*sources, *(macro['blackbox'] if macro else ())], cwd=out)
    if any(out == p or out in p.parents for p in headers):
        raise ValueError('Inputs must be outside the output directory')
    if out.exists() and any(out.iterdir()):
        raise ValueError('Output directory must be empty')
    platform = pdk/'libs.tech/openroad'
    if not (platform/'config.mk').is_file():
        raise ValueError('Missing installed kit for --pdk; run make pdk or select an installed kit.')
    # A kit without a version marker keeps the legacy views; a marked kit is
    # validated, and a 5.0 kit never falls back to the legacy library.
    profile = kit_select.installed_profile(pdk)
    if profile is not None and profile['profile'] == kit_select.EULER_V2:
        libraries = kit_select.euler_libraries(profile)   # inventory of the Euler v2 cells
    else:
        libraries = read(profile['views']['liberty'] if profile else pdk/LIBERTY_PATH)
    if macro and hold_dont_touch:
        raise ValueError('Hold repair constraints require characterized macro timing')
    liberty = libraries.path('tt')
    slow_liberty = libraries.path('ss')
    fast_liberty = libraries.path('ff', 'min')
    installed = [p for folder in (platform,pdk/'libs.tech/lef',pdk/'libs.ref/zpdk45_std',pdk/'tech')
                 for p in sorted(folder.rglob('*')) if p.is_file()]
    inputs = [*sources,*headers,sdc,*installed,ROOT/'tools/zpdk45_flow.py',
              ROOT/'env/tools.lock.json',*sorted(Path(__file__).parent.glob('*.py')),
              *kit_modules()]
    if macro:
        inputs.extend([Path(macro_manifest).resolve(), macro['floorplan'], macro['power_grid'], macro['tracks']])
        for key in ('blackbox', 'lef', 'gds', 'cdl', 'liberty_min', 'liberty_max'):
            inputs.extend(macro[key])
    for p in inputs:
        if not p.is_file():
            raise ValueError('Missing flow input')
    out.mkdir(parents=True,exist_ok=True)
    runner = Runner(out,inputs,jobs,timeout=timeout,headers=headers)
    identity = Path(__file__).with_name('identity.py')
    runner.stage('tool-identity',[executable('python'),'-B',str(identity)],
                 [ROOT/'env/tools.lock.json',*sorted((ROOT/'env').glob('*.py')),
                  ROOT/'sources/openroad-orfs-26Q2.json'],['tool-versions.json'])
    synth = out/'synthesis.ys'
    synth.write_text(scripts.synthesis(top,sources,liberty,macro['blackbox'] if macro else ()))
    runner.stage('synthesis',[executable('yosys'),'-s',str(synth)],[synth],['synth.v','synth.json'])
    if macro:
        macro_synthesis(json.loads((out/'synth.json').read_text()), top, macro)
    outputs = {'floorplan':['floorplan.odb'], 'placement':['placed.odb', 'placement-buffers.txt'],
               'clock-tree':['clock.odb'],
               'post-clock-repair':['electrical.odb', 'design-buffers.txt'],
               'power-grid':['power.odb'],
               'global-route':['global.odb','route.guide'],
               'detailed-route':['routed.odb','routed.def','routed.v','inventory.tsv','antennas.rpt']}
    if macro:
        outputs['detailed-route'].remove('inventory.tsv')
        outputs['floorplan'].append('fixed-placement.tsv')
        outputs['placement'][-1] = 'design-buffers.txt'
    for name,text in scripts.stages(pdk,top,liberty,sdc,slow_liberty=slow_liberty,macro=macro):
        if name == 'power-grid' and repair_hold and not macro:
            log = runner.openroad('hold-repair',
                scripts.hold_repair(pdk, fast_liberty, sdc, hold_dont_touch, database='electrical.odb'),
                executable('openroad'), outputs=['hold.odb'])
            runner.openroad('hold-check', scripts.hold_check(pdk, fast_liberty, sdc, hold_dont_touch),
                            executable('openroad'))
            # Keep the repaired clock database as the downstream input on a no-op.
            if 'HOLD_BUFFERS 0' not in log.splitlines():
                text = scripts.power_grid(pdk,liberty,sdc,'hold.odb')
        runner.openroad(name,text,executable('openroad'),outputs=outputs[name])
    if macro:
        runner.openroad('routed-readback', scripts.macro_readback(pdk, liberty, sdc, macro),
                        executable('openroad'),
                        outputs=['inventory.tsv', 'terminal-boxes.tsv', 'placements.tsv',
                                 'readback.def', 'clock-route.rpt'])
        if (out/'routed.def').read_bytes() != (out/'readback.def').read_bytes():
            raise StageFailure('Routed DEF differs after reopening the routed database')
    else:
        runner.openroad('parasitics',scripts.parasitics(pdk,liberty,sdc),executable('openroad'),
                        outputs=['nominal.spef'])
        for corner in CORNERS:
            timing_libraries = libraries.timing(corner)
            runner.openroad('timing-'+corner,scripts.timing(pdk,timing_libraries,sdc),
                            executable('openroad'),inputs=timing_libraries)
    job = out/'merge.json'
    job.write_text(json.dumps(dict(pdk=str(pdk),out=str(out),top=top,
                                  macro_manifest=str(Path(macro_manifest).resolve()) if macro else None)))
    helper = Path(__file__).with_name('physical.py')
    repairs = [out/name for name in ('design-buffers.txt', 'clock-repair-buffers.txt')
               if (out/name).exists()]
    merge_inputs = [job, out/'routed.def', out/'inventory.tsv', out/'synth.json', *repairs]
    merge_outputs = ['merged.gds', 'routed.cdl', 'physical.json']
    if macro:
        merge_inputs.extend(out/name for name in ('terminal-boxes.tsv', 'placements.tsv', 'fixed-placement.tsv'))
        merge_outputs.extend(('pin-map.json', 'intended.cdl'))
    runner.stage('merge',[executable('python'),'-B',str(helper),str(job)],merge_inputs,merge_outputs)
    return runner
