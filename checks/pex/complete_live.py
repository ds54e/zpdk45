# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live coverage of each sampled family, the boundary method and refusal controls."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
from importlib import import_module
from io import BytesIO
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import time


def physical_members(report):
    members = {}
    for row in report['directed']:
        owner = int(row['net'][1:])
        neighbors = {int(net[1:]) for net,_ in row['mutual']}
        members[owner] = neighbors | {owner}
    return members


def sparse_owner_sample(row, *, pair_only=False):
    """Draw both ends of every directed interaction contributing to the sampled owners."""
    case = row['case']
    wires = case['wires']
    first = min(range(len(wires)),key=lambda i:wires[i][1])
    layer = wires[first][0]
    peer_layer = next((wire[0] for wire in wires if wire[0] != layer),layer)
    second = min((i for i,w in enumerate(wires) if i != first and w[0] == peer_layer),
                 key=lambda i:abs(wires[i][1]-wires[first][1]))
    owners = {first,second}
    members = physical_members(row['report'])
    direct = set.union(*(members[i] for i in owners))
    # The reverse flux for each neighbor needs its own complete physical window.
    # The mutual of the two selected owners needs just their two windows.
    # Totals also need the reverse fluxes from every neighboring window.
    checked = owners if pair_only else direct
    retained = sorted(set.union(*(members[i] for i in checked)))
    local = {port:i for i,port in enumerate(retained)}
    for pair in row['reciprocity']:
        ports = set(pair['ports'])
        if not pair['exempt'] and owners & ports and not ports.issubset(local):
            raise ValueError(f'{case["name"]}: non-exempt owner pair outside live drawing')
    full = row['whole_reference']
    reference = {field:[full[field][i] for i in retained] for field in ('total','substrate')}
    reference['mutual'] = [[full['mutual'][i][j] for j in retained] for i in retained]
    return dict(name=case['name']+'-owners',family=f'periodic-{len({w[0] for w in wires})}',
                wires=[wires[i] for i in retained],reference=reference,original_ports=retained,
                owners=sorted(local[i] for i in owners),pair_only=pair_only,
                expected_windows={local[i]:sorted(local[j] for j in members[i]) for i in checked})


def check_owner_windows(case, report):
    drawn = physical_members(report)
    for i,expected in case['expected_windows'].items():
        if drawn.get(i) != set(expected):
            raise AssertionError(f'{case["name"]}: changed forward or reverse window at terminal {i}')


def sample_cases(mesh_rows, truncation_rows=()):
    from checks.pex.complete_corpus import saved_cases
    from generators.pex.complete_mesh import canonical
    # Use the original sample for each family whenever it was admitted.
    # A centered drawing keeps coverage when the wider bus used fallback.
    admitted_families = {r['case']['family'] for r in mesh_rows
                         if not r.get('fallback_count') and not r['case']['name'].endswith('-center')}
    eligible = [r for r in mesh_rows if not r.get('fallback_count') and
                r['case']['name'] not in ('both-4500','both-6000','composite','composite-wide') and
                (not r['case']['name'].endswith('-center') or r['case']['family'] not in admitted_families)]
    cases = [dict(row['case'],reference=next(
        ref for ref in reversed(row['refinements']) if 'total' in ref)) for row in eligible]
    families = Counter(case['family'] for case in cases)
    def geometry(case):
        return case['family'],tuple(wire for wire,_ in canonical(case['wires']))
    drawn = {geometry(case) for case in cases}
    from generators.pex.coefficients import Coefficients
    provider = Coefficients()
    for case in saved_cases():
        # The dense family has one full drawing in the corpus. Its small
        # four-level slice is checked live and the full drawing is qualified
        # by the envelope, corpus and cold netlist measurements.
        if case.get('group') == 'dense' and families[case['family']]:
            continue
        # Every vertical family has its three-wire finest-grid comparison.
        # Keep the additional five-wire comparisons for both-plane shielding.
        if case.get('group') == 'vertical' and not case['family'].endswith('both_planes'):
            continue
        # Each bus with an added plane already has its finest-grid drawing.
        # The vertical and panel cases also exercise shielding by a wide strip.
        if families[case['family']] and (case['family'].endswith('+plane')
                                         or case.get('group') in ('two','three')):
            # The full corpus replays every bus geometry. Keep its finest-grid
            # representative here alongside all three cold resident-stop buses.
            continue
        if families[case['family']] < 2:
            key = geometry(case)
            if key not in drawn:
                from generators.pex.complete_mesh import chosen_grid
                from generators.pex.complete_sections import outside
                wires = key[1]
                if outside(wires):
                    continue
                env = {l:provider.environment(l)[2] for l,_,_ in wires}
                g = chosen_grid(wires,env)
                if outside(wires,g.unknowns,g.physical):
                    continue
                cases.append(case)
                drawn.add(key)
                families[case['family']] += 1
    for row in truncation_rows:
        case = row['case']
        if case['name'].startswith('block-') and 'reciprocity' in row:
            cases.append(sparse_owner_sample(row,pair_only=True))
    return cases


def window_batches(cases, jobs):
    """Balance native invocations by the dielectric grids each must solve."""
    from generators.pex.coefficients import Coefficients
    from generators.pex.complete_mesh import canonical, chosen_grid
    from generators.pex.complete_sections import Run, windows
    if not cases:
        raise ValueError('No live window cases')
    provider = Coefficients()
    layers = {layer for case in cases for layer,_,_ in case['wires']}
    environments = {layer:provider.environment(layer)[2] for layer in layers}
    cutoffs = {layer:provider.environment(layer)[0]['cutoff'] for layer in layers}

    def work(case):
        runs = [Run(layer,a,b,str(i)) for i,(layer,a,b) in enumerate(case['wires'])]
        geometries = {tuple(wire for wire,_ in canonical([runs[j].wire for j in members]))
                      for members in windows(runs,cutoffs)}
        return sum(chosen_grid(geometry,environments).unknowns for geometry in geometries)

    demands = [(work(case),case) for case in cases]
    groups = [[] for _ in range(min(jobs,len(cases)))]
    allocations = [0]*len(groups)
    for demand,case in sorted(demands,key=lambda item:(-item[0],item[1]['name'])):
        index = min(range(len(groups)),key=allocations.__getitem__)
        groups[index].append(case)
        allocations[index] += demand
    return groups


def native_batch(cases, folder, store, kit_version):
    """Run a live batch with the release from the validated snapshot."""
    from generators.klayout.manifest import executable
    from generators.klayout.release import read
    from generators.pex.rules import ROOT
    folder.mkdir(parents=True, exist_ok=True)
    store = os.environ.get('ZPDK45_CHECK_SECTION_STORE') or os.environ.get('ZPDK45_PEX_SECTION_STORE') or store
    job = dict(cases=cases, folder=str(folder.resolve()), store=str(Path(store).resolve()))
    if kit_version is not None:
        job['kit_version'] = list(kit_version)
    request = folder/'request.json'
    request.write_text(json.dumps(job))
    runner = folder/'coupon.py'
    runner.write_text('import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path.cwd()))\n'
                      'from generators.klayout.release import read\n'
                      'from checks.pex.complete_native import run\nrun(read(Path(request)))\n')
    with (folder/'native.log').open('w') as log:
        subprocess.run([executable('klayout'), '-b', '-r', str(runner.resolve()),
                        '-rd', 'request='+str(request.resolve())], cwd=ROOT, check=True,
                       env={**os.environ, 'ZPDK45_JOBS':'1', 'QT_QPA_PLATFORM':'offscreen'},
                       stdout=log, stderr=subprocess.STDOUT)
    return [read(folder/(case['name']+'.json')) for case in cases]


def sample_batch(group, folder, store, kit_version):
    from checks.pex.complete_corpus import assess, input_case
    from checks.pex.complete_mesh_proof import emitted
    from checks.pex.complete_truncation import reciprocity
    from generators.pex.extract import technology
    dbu = technology(kit_version=kit_version)['dbu_nm']
    exemptions = Counter()
    inputs = [input_case(case,dbu) for case in group]
    results = native_batch(inputs,folder,store,kit_version)
    for case,layout,result in zip(group,inputs,results,strict=True):
        actual = emitted(layout,result)
        observations,_,missed = assess(case,actual)
        if 'owners' in case:
            check_owner_windows(case,result['report'])
            owners = set(case['owners'])
            def sampled(observation):
                ports = set(observation['ports'])
                if case['pair_only']:
                    return ports == owners
                return ports <= owners if observation['kind']=='stacked' else bool(owners & ports)
            missed = [v for v in missed if sampled(v)]
            pairs = [p for p in reciprocity(result['report'],case['reference']) if sampled(dict(kind='mutual',ports=p['ports']))]
            observations = [v for v in observations if sampled(v)]
            audit = dict(owners=case['owners'],original_ports=case['original_ports'],
                         pair_only=case['pair_only'],windows=case['expected_windows'],
                         errors=observations,
                         reciprocity=pairs)
            (folder/(case['name']+'-comparisons.json')).write_text(json.dumps(audit))
            if any(not p['exempt'] and (not p['windows_differ'] or p['relative'] > .10) for p in pairs):
                raise AssertionError(f'{case["name"]}: live directed window comparison failed')
        exemptions.update(v['kind'] for v in observations if v.get('exempt'))
        if missed or result['report']['fallback_count']:
            raise AssertionError(f'{case["name"]}: live window comparison failed {missed[:1]}')

    (folder/'exemptions.json').write_text(json.dumps(exemptions))



def single_process_stage(stage, folder, kit_version=None):
    # The outer pool allocates one numerical process to this stage.
    path = folder.parent/(stage+'.log')
    env = {**os.environ, 'ZPDK45_JOBS':'1'}
    if kit_version is not None:
        env['ZPDK45_LIVE_PEX_STAGE'] = str(folder.resolve())
        env['ZPDK45_LIVE_PEX_VERSION'] = '.'.join(map(str, kit_version))
    with path.open('w') as log:
        result = subprocess.run([sys.executable,'-m','generators.pex.qualify_complete','--stage',stage,
                        '--work',str(folder)],env=env,
                       stdout=log,stderr=subprocess.STDOUT)
    if result.returncode:
        lines = path.read_text().strip().splitlines()
        reason = lines[-1] if lines else f'exit {result.returncode} without a diagnostic'
        raise AssertionError(f'{stage}: {reason}')


def run(work, record=None):
    timing = dict(start_load=os.getloadavg(),start_unix_ns=time.time_ns())
    from generators.klayout.manifest import executable
    from generators.pex.rules import ROOT
    version = subprocess.check_output([executable('klayout'),'-v'],text=True).strip()
    for module in ('numpy', 'scipy'):
        import_module(module)
    subprocess.check_output([executable('python'), '-c', 'import numpy, scipy'])

    installed = ROOT/'build/pdk/libs.tech/pex'
    # The PEX rules are installed even when the optional record is unavailable.
    if not (installed/'rules.json').is_file():
        raise FileNotFoundError('The kit has not been built. Run make pdk.')

    from checks.pex.complete_record import installed_record, load_snapshot
    from generators.klayout import release
    try:
        if record is None:
            header, data, kit_version = installed_record(ROOT, return_snapshot=True)
        else:
            kit_version = release.kit_version(ROOT/'tech')
            header, data = load_snapshot(record, ROOT, kit_version=kit_version)
    except ValueError as exc:
        raise AssertionError(str(exc)) from exc
    rows = []
    blocks = []
    with gzip.open(BytesIO(data),'rt') as stream:
        next(stream)
        for line in stream:
            stage,row = json.loads(line)
            if stage == 'mesh':
                rows.append(row)
            elif stage == 'truncation':
                blocks.append(row)
                if len(blocks) == header['counts']['truncation']:
                    break
    counts = run_samples(work, rows, timing, blocks, header['live_drawings'], kit_version=kit_version)
    versions = {'klayout':version}
    return dict(counts=counts,tool_versions=versions)


def run_samples(work, rows, timing, blocks=(), expected=None, *, kit_version=None):
    from checks.common import job_budget
    # Each simultaneously running native comparison needs the layout reader
    # and a numerical process. At budget two there is one live writer at a time.
    writers = max(1,min(6,job_budget())//2)
    cases = sample_cases(rows,blocks)
    missing = {row['case']['family'] for row in rows} - {case['family'] for case in cases}
    if missing:
        raise AssertionError('Missing live families: '+', '.join(sorted(missing)))
    names = sorted(c['name'] for c in cases)
    if expected is not None and names != expected:
        raise AssertionError(f'Live drawing inventory differs from the record ({len(names)} of {len(expected)})')
    from checks.pex.complete_corpus import saved_cases
    all_names = {c['name'] for c in saved_cases()} | {r['case']['name'] for r in [*rows,*blocks]}
    counts = run_cases(work,cases,timing,writers,kit_version=kit_version)
    if counts['sampled_layouts'] != len(names):
        raise AssertionError('Incomplete live drawing count')
    omitted = sorted(all_names-set(names))
    (Path(work)/'omitted-drawings.json').write_text(json.dumps(omitted,indent=2))
    counts['omitted_layouts'] = len(omitted)
    return counts


def run_cases(work, cases, timing, jobs, *, kit_version=None):
    from checks.common import job_budget
    if not 1 <= jobs <= min(6,job_budget()):
        raise ValueError('Invalid live comparison process allocation')
    work = Path(work)
    work.mkdir(parents=True,exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='live-',dir=work))
    tasks = [(f'samples-{i}',sample_batch,(group,folder/f'samples-{i}',folder/'store',kit_version))
             for i,group in enumerate(window_batches(cases,jobs))]
    tasks.extend([('controls',single_process_stage,('controls',folder/'e',kit_version)),
                  ('boundary',single_process_stage,('boundary',folder/'d',kit_version))])

    def timed(call, args):
        start = time.monotonic()
        call(*args)
        return time.monotonic()-start

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(timed,call,args):label for label,call,args in tasks}
        for future in as_completed(futures):
            timing[futures[future]+'_seconds'] = future.result()
            timing['end_unix_ns'] = time.time_ns()
            (folder/'timing.json').write_text(json.dumps(timing))
    boundary_count = len(json.loads((folder/'d/boundary.json').read_bytes()))
    control_count = len(json.loads((folder/'e/controls.json').read_bytes()))
    if boundary_count != 12 or control_count != 15:
        raise AssertionError('Incomplete live boundary comparison or fault controls')
    from checks.pex.complete_corpus import input_case
    from generators.pex.extract import technology
    dbu = technology(kit_version=kit_version)['dbu_nm']
    coverage = [dict(name=case['name'],family=case['family'],path=input_case(case,dbu)['path'])
                for case in cases]
    (folder/'coverage.json').write_text(json.dumps(coverage,indent=2))
    exemptions = Counter()
    for summary in folder.glob('samples-*/exemptions.json'):
        exemptions.update(json.loads(summary.read_bytes()))
    substrates = exemptions.pop('stacked',0)
    return dict(sampled_layouts=len(cases),families=len({case['family'] for case in cases}),
                gds_layouts=sum(c['path']=='GDS' for c in coverage),
                request_only_layouts=sum(c['path']=='request path only' for c in coverage),
                boundary_cases=boundary_count,controls=control_count,
                exempt_substrates=substrates,exempt_mutuals=sum(exemptions.values()))
