#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run local native checks and generate the single user-facing result table.

The process budget allows up to four checks at a time, with at least two
processes per check when the budget permits.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import argparse
from hashlib import sha256
import json
import math
import os
import subprocess
import time
import tempfile
from generators.klayout import release
from checks.common import ROOT, BUILD, write_json, job_budget, error_summary
from checks.status_inputs import input_digests

TOOL_LOCK = ROOT/'env/tools.lock.json'

CHECKS = {
    'digital/counter': 'Counter: RTL to routed GDS, DRC, LVS and timing',
    'digital/librelane': 'LibreLane digital examples: tapped placement, routing, timing, DRC and LVS',
    'digital/fracn': 'Fractional-N controller: RTL to routed GDS, DRC, LVS and timing',
    'digital/divider': 'Divider: RTL to routed GDS, DRC, LVS and timing',
    'digital/ramp': 'Ramp controller: RTL to routed GDS, DRC, LVS and timing',
    'mixed': 'Four-bit converter with analog and logic pads, transistor simulation and whole-die DRC and LVS',
    'digital/platform': 'OpenROAD platform: tapped placement, power, routing, DRC and nominal RC',
    'fill': 'Metal fill: persisted geometry, density, isolation and controls',
    'digital/tools': 'Digital tools: synthesis, timing and LEF/netlist reading',
    'liberty': 'Liberty: file identities, independent samples and corner ordering',
    'cells': 'Standard cells: GDS, LEF, CDL, DRC and LVS',
    'io': 'IO pads and ring: GDS, LEF, CDL, DRC, LVS and clamp diodes',
    'io/openroad': 'OpenROAD placement of IO pads, corners and fillers with rail abutment',
    'top': 'Mixed-signal top assembly, whole-chip DRC and LVS',
    'techlef': 'Technology LEF: exact data and KLayout reading',
    'full-tests': 'Complete pure Python assertions, grids and seeded sweeps',
    'drc': 'Design rules, marker locations and metal density',
    'pcells': 'Device layout samples, parameter refusals and connectivity',
    'lvs': 'Extracted devices, connections and deliberate circuit faults',
    'pcells/passive': 'Passive layouts across corners, grid points and seeded samples',
    'pcells/technology': 'Application loading of technology, layer mapping and PCell library',
    'models/libraries': 'Model library interfaces, parameter limits and electrical controls',
    'models/hvt/nominal': 'High-threshold transistor models: typical behavior, geometry and parameter limits',
    'models': 'Reproduction of shipped transistor target measurements',
    'models/thkox/installed': 'Installed thick-oxide transistors: signed DC curves, geometry and limits',
    'models/thkox': 'Nominal thick-oxide thresholds and drive currents at two lengths',
    'models/varactor': 'MOS varactor: charge, capacitance, corners, temperature and layout',
    'models/noise': 'Core transistor noise: flicker, white floor, gate-referred spectra and corners',
    'models/junction': 'Transistor junction capacitance versus drawn diffusion geometry',
    'models/grid': 'Transistor convergence and physical sanity over geometry, corners and temperature',
    'examples': 'Analog inverter, current mirror and five-transistor OTA',
    'examples/hvt_inverter': 'Matched standard- and high-threshold inverters: DRC, LVS, leakage and delay',
    'sram/tile': 'Tapped SRAM tile and mirrored seams: DRC, LVS and junction geometry',
    'sram/functional': 'SRAM Verilog: port agreement, explicit synthesis instance and routed core replay',
    'sram/bit': 'Six-transistor SRAM bit: write, read, hold and margins',
    'sram/abstract': 'Routed SRAM abstract: GDS, LEF and CDL agreement and OpenROAD access',
    'sram/core': 'Routed SRAM core: DRC, LVS, junctions, route loads and synchronous accesses',
    'sram/array': 'SRAM array: eight physical sites, addressed wordlines and both data paths',
    'sram/column': 'Loaded SRAM column: near and far reads, writes and unselected row retention',
    'sram/timing/samples': 'Measured SRAM timing coverage, readback and constraint bounds',
    'sram/pilot': 'Routed SRAM timing pilot: read delays, write timing limits and OpenSTA paths',
    'sram/timing': 'Installed SRAM timing: explicit-instance paths, clock limits and electrical replay',
    'sram/assembled': 'Assembled SRAM example: controller operation and signal connections',
    'guide': ('User guide: installation, nMOS sweep, OTA post-layout simulation, counter, '
              'custom digital design, pad ring, converter and custom analog layout'),
    'schematic': 'Schematic device lines, mixed-threshold selection and characterization benches',
    'pex': 'Parasitic extraction coupons and analog SPICE netlists',
    'pex/complete': 'Complete parallel wire sections, reference cases and refusal controls',
    'pex/field': 'Electrostatic field solver: exact geometries and published capacitance formulas',
}

# Start-order estimates. The complete-wire entry uses the wall time of its
# standalone comparison at two processes with a fresh section store.
TYPICAL_SECONDS = {
    'full-tests': 836.429,
    'pcells': 985.5,
    'lvs': 676.0,
    'liberty': 1207.9,
    'digital/fracn': 360.1,
    'models/libraries': 314.558,
    'pex': 268.794,
    'mixed': 300.78,
    'fill': 188.559,
    'drc': 178.891,
    'pex/complete': 376.216,
    'models/grid': 168.762,
    'pcells/passive': 164.497,
    'cells': 146.387,
    'models': 104.748,
    'models/thkox': 6.987,
    'models/thkox/installed': 11.0,
    'pex/field': 104.587,
    'digital/divider': 100.896,
    'models/junction': 74.578,
    'models/hvt/nominal': 12.5,
    'models/noise': 25.0,
    'guide': 120.9,
    'digital/platform': 50.182,
    'io': 43.317,
    'io/openroad': 0.988,
    'top': 30.0,
    'examples': 42.236,
    'examples/hvt_inverter': 26.8,
    'sram/bit': 2.0,
    'sram/column': 10.0,
    'sram/core': 180.0,
    'sram/array': 20.0,
    'sram/tile': 30.0,
    'sram/functional': 1.0,
    'sram/abstract': 5.0,
    'sram/pilot': 232.218,
    'sram/timing/samples': 0.274,
    'sram/timing': 1766.675,
    'sram/assembled': 0.149,
    'digital/counter': 26.620,
    'digital/librelane': 400.0,
    'digital/ramp': 25.329,
    'models/varactor': 23.052,
    'schematic': 12.078,
    'pcells/technology': 2.821,
    'digital/tools': 1.240,
    'techlef': 0.172,
}

CHECKS['models/inductor'], TYPICAL_SECONDS['models/inductor'] = (
    'Spiral inductor: layout resistance comparison, partial inductance and schematic pins', 40.734)

CHECKS['examples/tank'], TYPICAL_SECONDS['examples/tank'] = (
    'Passive LC tank: impedance peak, ring-down, DRC and flat LVS', 28.744)

CHECKS['kit/inventory'] = 'Installed files, rules, layers and devices for the kit version'
TYPICAL_SECONDS['kit/inventory'] = 1.0
ALL_CHECKS = CHECKS.copy()
SCRIPTS = {name: ('tests/run_tests.py' if name=='full-tests' else
           'checks/models/libraries.py' if name=='models/libraries' else
           'checks/models/thkox/installed.py' if name=='models/thkox/installed' else
           'checks/models/hvt/nominal.py' if name=='models/hvt/nominal' else
           'checks/pex/field.py' if name=='pex/field' else
           'checks/'+name+'/check.py') for name in CHECKS}
SCRIPTS['sram/timing/samples'] = 'checks/sram/timing/samples.py'
for name, path in list(SCRIPTS.items()):
    if not release.includes(path):
        del CHECKS[name], TYPICAL_SECONDS[name], SCRIPTS[name]

# These executable helpers run as part of the named aggregate check.
CHILD_SCRIPTS = {'checks/models/tt_targets.py': 'models',
                 'checks/pcells/application.py': 'pcells/technology'}


def unregistered(root=ROOT):
    import ast
    found = set()
    for path in (root/'checks').rglob('*.py'):
        tree = ast.parse(path.read_text())
        is_entry = path.name=='check.py' or any(
            isinstance(n, ast.If) and '__name__' in ast.unparse(n.test)
            and '__main__' in ast.unparse(n.test) for n in tree.body)
        if is_entry and path.name!='run_all.py': found.add(path.relative_to(root).as_posix())
    found.update(path for path in CHILD_SCRIPTS if (root/path).is_file())
    registered = {path for name, path in SCRIPTS.items() if name in CHECKS}
    registered.update(path for path, owner in CHILD_SCRIPTS.items() if owner in CHECKS)
    return sorted(path for path in found-registered if release.includes(path))


def missing_children(root=ROOT):
    return sorted(path for path in CHILD_SCRIPTS if not (root/path).is_file())


def check_order():
    return sorted(CHECKS, key=lambda name: (-TYPICAL_SECONDS.get(name, math.inf), name))



def exit_code(rows):
    return 0 if all(r['status']=='pass' for r in rows) else 1


def validate_result(row, name, code):
    statuses = {0: ('pass',), 1: ('fail',), 2: ('fail', 'could not run')}
    if (code not in statuses or not isinstance(row,dict) or row.get('name')!=name
            or row.get('status') not in statuses[code]
            or not isinstance(row.get('counts'),dict) or not isinstance(row.get('tool_versions'),dict)
            or type(row.get('wall_seconds')) not in (int,float)
            or not math.isfinite(row['wall_seconds']) or row['wall_seconds']<0
            or ('error' in row and not isinstance(row['error'], str))):
        raise ValueError('Invalid result or exit code')
    return dict(row, status='could not run') if code==2 else row


def summary(row):
    reason = error_summary(row.get('error', ''))
    return row['name']+': '+row['status']+(': '+reason if reason else '')


def division(budget):
    concurrent = min(4, max(1, budget // 2))
    return concurrent, max(1, budget // concurrent)


def run_one(name, jobs=None, section_store=None):
    if jobs is None: jobs = job_budget()
    path=BUILD/(name+'.json')
    script=ROOT/SCRIPTS[name]
    argv=[sys.executable,str(script),'--out',str(path)]
    if name=='full-tests':
        script=ROOT/'tests/run_tests.py'
        argv=[sys.executable,str(script),'--mode','full','--out',str(path)]
    try:
        path.unlink(missing_ok=True)
        if not script.is_file():
            raise OSError('Check script is missing')
        print('Running '+name,flush=True)
        env = {**os.environ, 'ZPDK45_JOBS':str(jobs)}
        env.pop('ZPDK45_PEX_SECTION_STORE', None)
        env.pop('ZPDK45_CHECK_SECTION_STORE', None)
        if section_store is not None and name in ('pex', 'pex/field', 'guide'):
            env['ZPDK45_CHECK_SECTION_STORE'] = str(section_store)
        result=subprocess.run(argv,capture_output=True,text=True,env=env)
        (BUILD/(name+'.log')).write_text(result.stdout+'\n'+result.stderr)
        if result.returncode not in (0, 1, 2):
            raise ValueError('Unexpected check exit status '+str(result.returncode))
        try:
            row=validate_result(json.loads(path.read_text()),name,result.returncode)
        except (OSError, ValueError) as exc:
            raise ValueError('Missing or invalid result; see build/checks logs') from exc
        if row['status']=='could not run' and not row.get('error'):
            row['error']='Check exited with status 2; see build/checks logs'
    except (OSError,ValueError) as exc:
        row=dict(name=name,status='could not run',counts={},error=' '.join(str(exc).split()))
    timing = f" ({row['wall_seconds']:.1f} seconds)" if 'wall_seconds' in row else ''
    print(summary(row)+timing,flush=True)
    return row


def display_counts(row):
    counts = dict(row.get('counts', {}))
    if row['name']=='pcells':
        drc=counts.get('completed_drc', {}); lvs=counts.get('completed_lvs', {})
        return {'sampled layouts': counts.get('samples',0),
                'DRC clean': drc.get('clean',0), 'detected DRC faults': drc.get('negative',0),
                'LVS matches': lvs.get('match',0), 'detected LVS faults': lvs.get('negative',0),
                'rejected parameters': counts.get('refusals',0),
                'density warnings': drc.get('density_warnings',0),
                'detected geometry transfer faults': drc.get('copy_negative_controls',0)}
    if row['name']=='lvs':
        completed=counts.get('completed',{})
        return {'matched circuits': completed.get('match',0),
                'detected circuit mismatches': completed.get('mismatch',0),
                'rejected device geometries': completed.get('recognition',0),
                **{k.replace('_',' '):v for k,v in counts.items() if k.endswith('_samples')},
                'command cases': completed.get('cli_cases',0)}
    labels={'positives':'positive layouts','negatives':'deliberate faults',
            'negative_controls':'detected deliberate faults','negative_layouts':'detected layout faults',
            'cli_cases':'command cases','layer_removal_controls':'detected omitted rule layers',
            'instances_tried':'simulated instances','unclassified':'unclassified simulator outcomes',
            'detected_controls':'detected deliberate fault groups','refused':'rejected instances'}
    return {labels.get(k,k).replace('_',' '):v for k,v in counts.items()}


def render(rows, seconds, budget):
    digest = sha256(TOOL_LOCK.read_bytes()).hexdigest()
    lines=['<!--',
           # REUSE-IgnoreStart
           'SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
           'SPDX-License-Identifier: Apache-2.0',
           # REUSE-IgnoreEnd
           '-->', '', '# Check results','',
           'Predictive checks with the pinned tools. Generated by `make check`.','',
           f'Tool lock SHA-256 ([env/tools.lock.json](../env/tools.lock.json)) is `{digest}`.','',
           '| Covers | Result | Wall seconds | Key numbers |','| --- | --- | --- | --- |']
    for row in rows:
        status = row['status']
        counts = {} if status == 'not run' and not row['counts'] else display_counts(row)
        if status == 'pass' and any(key.startswith('known') and type(value) in (int, float) and value != 0
                                    for key, value in counts.items()):
            status = 'pass (known failures listed)'
        values=[]
        for key,value in counts.items():
            if isinstance(value,dict):value=', '.join(f'{k}: {v}' for k,v in value.items())
            values.append(key.replace('_',' ')+': '+str(value))
        if row.get('error'):
            reason = error_summary(row['error'])
            if len([line for line in row['error'].splitlines() if line.strip()])>1:
                reason += '; see build/checks/'+row['name']+'.log'
            values.append(reason.replace('|', '\\|'))
        label = CHECKS.get(row['name'], row['name'])
        wall_seconds = f"{row['wall_seconds']:.1f}" if 'wall_seconds' in row else '—'
        lines.append(f"| {label} | {status} | {wall_seconds} | {'; '.join(values)} |")
    if seconds is not None:
        lines+=['',f'- Total wall time: {seconds:.1f} seconds; process budget: {budget}.',
                '- Run time budget (1800 seconds): '+('within budget.' if seconds<=1800 else 'over budget.'),'']
    for row in rows:
        if row.get('tool_versions'):
            lines.append('- '+CHECKS.get(row['name'], row['name'])+': '+', '.join(k+' '+str(v).splitlines()[0] for k,v in row['tool_versions'].items())+'.')
        lines.extend('- '+limit for limit in row.get('limits',[]))
    return '\n'.join(lines)+'\n'


def run_core_with_export(name, jobs, section_store):
    from checks.sram.functional.check import CORE_RECEIPT, record_core_export

    receipt = BUILD/'sram/functional'/CORE_RECEIPT
    receipt.unlink(missing_ok=True)
    started_ns = time.time_ns()
    core = run_one(name, jobs, section_store)
    if core['status'] == 'pass':
        try:
            record_core_export(BUILD/'sram/core', BUILD/'sram/core.json', receipt, started_ns)
        except (OSError, ValueError) as exc:
            print(f'SRAM core export receipt: {exc}', flush=True)
    return core


def run_checks(concurrent, per_check):
    paired = {'sram/core', 'sram/functional'} <= CHECKS.keys()
    with tempfile.TemporaryDirectory(prefix='pex-sections-', dir=BUILD) as store:
        with ThreadPoolExecutor(max_workers=concurrent) as pool:
            futures = {}

            def replay_after_core(producer, name, jobs, section_store):
                if producer is None:
                    return dict(name=name, status='could not run', counts={},
                                error='SRAM replay requires sram/core to be submitted first')
                producer.result()
                return run_one(name, jobs, section_store)

            for name in check_order():
                check = run_one
                if paired and name == 'sram/core':
                    check = run_core_with_export
                elif name == 'sram/functional':
                    check = partial(replay_after_core, futures.get('sram/core'))
                futures[name] = pool.submit(check, name, per_check, store)
            return [future.result() for future in futures.values()]


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args(argv)
    budget = job_budget()
    concurrent, per_check = division(budget)
    BUILD.mkdir(parents=True,exist_ok=True)
    scratch=BUILD/'tmp';scratch.mkdir(exist_ok=True)
    os.environ['TMPDIR']=str(scratch)
    start=time.monotonic()
    inputs = input_digests(ROOT, CHECKS)
    # Start the longest checks first.
    rows = run_checks(concurrent, per_check)
    rows += [dict(name=p, status='not run', counts={}, error='Check script is unregistered') for p in unregistered()]
    rows += [dict(name=p, status='not run', counts={}, error='Registered child script is missing')
             for p in missing_children()]
    seconds=time.monotonic()-start
    table = render(rows,seconds,budget).encode()
    (ROOT/'docs/status.md').write_bytes(table)
    write_json(BUILD/'results.json',dict(results=rows,wall_seconds=seconds,process_budget=budget,budget_seconds=1800,
               over_budget=seconds>1800, input_digests=inputs, status_sha256=sha256(table).hexdigest()))
    print('\n'.join(summary(r) for r in rows))
    print(f'Wall time: {seconds:.1f} seconds')
    if seconds>1800:
        print('Complete checks exceeded 1800 seconds')
    return exit_code(rows)


if __name__=='__main__':raise SystemExit(run())
