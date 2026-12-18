# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Integrity and regeneration of the experimental model's separate qualification."""
from collections import Counter
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
import time
from pathlib import Path
import tempfile
import traceback
import zlib

from checks.pex.qualification import canonical
from generators.klayout import release
from generators.pex.rules import ROOT

RECORD = ROOT/'generators/pex/complete_qualification.json.gz'
COMMAND = 'python -m generators.pex.qualify_complete --stage all --work build/complete-qualification'


def identities(root=ROOT, *, kit_version=None):
    root = Path(root)
    if kit_version is None:
        kit_version = release.kit_version(root/'tech')
    # Only measured code, frozen reference data, and the technology fields
    # used to construct these drawings and their field equations are inputs.
    paths = {
        'generators/pex/'+name for name in (
            'qualification.json.gz','cap_coupons.json','rules.json','rules.py','extract.py',
            'spice_writer.py','solve_layout.py','capacitance.py','coefficients.py','field_solver.py',
            'section_store.py','complete_order.py','complete_layout.py','complete_memory.py','complete_mesh.py',
            'complete_sections.py')}
    paths.update('checks/pex/'+name for name in (
        'boundary_reference.py','complete_reference.json.gz','complete_memory_trials.json.gz',
        'qualification.py','complete_controls.py','complete_corpus.py','complete_cost.py',
        'complete_cutoff.py','complete_dense_proof.py','complete_envelope.py','complete_mesh_proof.py',
        'complete_native.py','complete_preservation.py','complete_proof.py','complete_record.py',
        'complete_reference_order.py','complete_seams.py','complete_truncation.py'))
    result = {name:sha256((root/name).read_bytes()).hexdigest() for name in sorted(paths)}
    stack = read(root/'tech/stack.json')
    layers = read(root/'tech/layers.json')
    rules = read(root/'tech/rules.json')['rules']
    stack_layers = {r.get('layer',r.get('via_layer')) for r in stack['rows']}
    names = stack_layers | {'active','contact','metal1','metal2','poly'}
    fields = {
        'tech/kit.json': dict(version=kit_version),
        'tech/stack.json': dict(rows=[{k:v.get('value') if isinstance(v,dict) else v
                                for k,v in r.items() if k in ('name','type','layer','via_layer',
                                'thickness_nm','bottom_nm','top_nm','eps_r','sheet_res_ohm_sq',
                                'via_size_nm','via_length_nm','via_res_ohm')} for r in stack['rows']],
                                oxide={k:stack['field_oxide_reference'][k]['value']
                                       for k in ('depth_nm','eps_r')}),
        'tech/layers.json': dict(dbu=layers['database_unit_nm']['value'],
                                 layers=[(r['name'],r['gds_layer'],r['purposes'])
                                         for r in layers['layers'] if r['name'] in names]),
        'tech/rules.json': [{k:r[k] for k in ('id','kind','layers','value','conditions') if k in r}
                            for r in rules if r['id']=='GRID.1' or
                            (r['kind'] in ('width','space','wide_space') and names.intersection(r['layers']))]}
    result.update({path:sha256(canonical(values)).hexdigest() for path,values in fields.items()})
    return result


def load_record(path=RECORD, root=ROOT, *, require_pass=True, check_inputs=True, kit_version=None):
    """Verify the manifest and measurements. Only a pinned archive can omit live input checks."""
    try:
        with gzip.open(path,'rb') as stream:
            header = json.loads(stream.readline())
            if not isinstance(header,dict):
                raise ValueError('invalid manifest')
            checksum = header.pop('header_sha256')
            if sha256(canonical(header)).hexdigest() != checksum:
                raise ValueError('invalid manifest')
            if not isinstance(header['inputs'],dict):
                raise ValueError('invalid input identities')
            if check_inputs:
                try:
                    current = identities(root, kit_version=kit_version)
                except FileNotFoundError as exc:
                    raise ValueError(f'missing qualification input: {Path(exc.filename).relative_to(root)}') from exc
                changed = sorted(k for k in current.keys() | header['inputs'].keys()
                                 if current.get(k) != header['inputs'].get(k))
                if changed:
                    raise ValueError('changed inputs: '+', '.join(changed))
            if header['schema'] != 1:
                raise ValueError('unsupported schema')
            if (header['counts'] != expected_counts() or type(header['passed']) is not bool
                    or not isinstance(header['stage_failures'],dict)
                    or header['passed'] != (not header['stage_failures'])):
                raise ValueError('incomplete qualification')
            digest = sha256()
            inventory = Counter()
            for line in stream:
                stage,row = json.loads(line)
                if stage not in header['counts'] or not isinstance(row,dict):
                    raise ValueError('invalid measurement row')
                inventory[stage] += 1
                digest.update(line)
            if digest.hexdigest() != header['payload_sha256'] or inventory != header['counts']:
                raise ValueError('invalid measurements or inventory')
            if require_pass and not header['passed']:
                raise ValueError('incomplete qualification')
            return header
    except (OSError,ValueError,KeyError,TypeError,EOFError,zlib.error) as exc:
        reason = 'missing record' if isinstance(exc, FileNotFoundError) else str(exc) or type(exc).__name__
        raise ValueError(f'Complete wire qualification unavailable: {reason}. Regenerate with {COMMAND}') from exc


def load_frozen_record(data):
    """The published digest binds these measurements to the original sources."""
    from generators.pex.generate import FROZEN_COMPLETE_SHA256
    if sha256(data).hexdigest() != FROZEN_COMPLETE_SHA256:
        raise ValueError('Complete wire qualification unavailable: frozen record digest differs')
    return load_record(BytesIO(data), check_inputs=False)


def load_snapshot(path, root=ROOT, *, frozen=False, kit_version=None):
    """Return the validated header and the exact compressed bytes it describes."""
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        if frozen:
            raise ValueError('Complete wire qualification unavailable: cannot read frozen record') from exc
        reason = 'missing record' if isinstance(exc, FileNotFoundError) else 'unreadable record'
        raise ValueError(f'Complete wire qualification unavailable: {reason}. Regenerate with {COMMAND}') from exc
    header = load_frozen_record(data) if frozen else load_record(BytesIO(data), root, kit_version=kit_version)
    return header, data


def installed_record(root=ROOT, *, return_bytes=False, return_snapshot=False):
    """Optionally include the compressed bytes and the release validated with them."""
    kit = Path(root)/'build/pdk'
    folder = kit/'libs.tech/pex'
    path = folder/RECORD.name
    reason = folder/'complete-unavailable.txt'
    if not path.exists() and reason.is_file():
        raise ValueError(reason.read_text().strip())
    # kit_version otherwise falls back to the checkout for a missing marker.
    if not (kit/'tech/kit.json').is_file():
        raise ValueError('Complete wire qualification unavailable: missing installed kit version')
    selected = release.kit_version(kit/'tech')
    if selected != release.kit_version(Path(root)/'tech'):
        raise ValueError('Complete wire qualification unavailable: installed and selected kit versions differ; '
                         'rebuild the kit')
    header, data = load_snapshot(path, root, frozen=selected < (6, 0), kit_version=selected)
    if return_snapshot:
        return header, data, selected
    return (header, data) if return_bytes else header


def expected_counts():
    return dict(envelope=1,boundary=12,mesh=73,known_misses=6,truncation=6,controls=1,seams=6,corpus=707,groupings=20879,
                preservation=10152+20+24+30+2+1974)


def read(path):
    return json.loads(path.read_bytes())


def records(work):
    from checks.pex.complete_corpus import saved_cases
    yield 'envelope', read(work/'envelope/probe.json')
    for row in read(work/'d/boundary.json'):
        yield 'boundary', row
    for p in sorted((work/'b').glob('*.json')):
        if p.name != 'mesh-status.json':
            yield 'mesh', read(p)
    for row in read(work/'ac/truncation.json'):
        yield 'truncation', row
    for row in read(work/'cutoff/known-misses.json'):
        yield 'known_misses', row
    controls = read(work/'e/controls.json')
    for name in ('layers','conductors','unknowns','unknowns-2','unknowns-3','unknowns-5','minimum-pitch-wide'):
        new = read(work/'e/native'/(name+'.json'))
        old = read(work/'e/native'/(name+'-present.json'))
        controls[name].update(fallback_sections=new['report']['fallback_sections'],
                              emitted=new['caps'],present=old['caps'])
    yield 'controls', controls
    for row in read(work/'e/seams/seams.json'):
        name = row['name']
        yield 'seams', dict(row,native=read(work/'e/seams/native'/(name+'.json')),
                            present=read(work/'e/seams/native'/(name+'-present.json')))
    for case in saved_cases():
        yield 'corpus', read(work/'corpus'/(case['name']+'.json'))
    for p in sorted((work/'groupings').glob('batch-*/groupings.json')):
        for row in read(p):
            yield 'groupings', row
    for p in sorted((work/'preservation').glob('batch-*/comparisons.json')):
        for row in read(p):
            yield 'preservation', row


def screened(table):
    actual = table['extracted']
    i,j = 2,5
    def sub(m):
        return m['substrate'][i]+m['substrate'][j]
    solved = [m for m in table['refinements'] if 'total' in m]
    refinements = {m['divisions']:sub(m) for m in solved}
    return dict(case=table['case']['name'],terminals=[i,j],chosen_F_per_m=sub(actual),
                relative_32_to_48=refinements[48]/refinements[32]-1,
                relative_48_to_64=refinements[64]/refinements[48]-1,
                chosen_vs_finest=sub(actual)/refinements[max(refinements)]-1,
                finest_divisions=max(refinements),
                fraction_of_merged_total=sub(actual)/(actual['total'][i]+actual['total'][j]
                                                      -2*actual['mutual'][i][j]),
                individual_fractions=[actual['substrate'][k]/actual['total'][k] for k in (i,j)],
                refinements=[dict(divisions=m['divisions'],physical=m['physical'],F_per_m=sub(m))
                             for m in solved],converged=False)


def package(work, inputs):
    from checks.pex.complete_proof import boundary_failures
    from checks.pex.complete_truncation import verify_truncation
    if inputs != identities():
        raise ValueError('Qualification inputs changed during regeneration')
    corpus = read(work/'corpus/corpus.json')
    old = read(work/'preservation/preservation.json')
    grouped = read(work/'groupings/groupings.json')
    if grouped['count'] != 20879 or grouped['missed']:
        raise ValueError('Shorted coupon qualification failed')
    if (corpus['failures'] or (corpus['gds'],len(corpus['request_path_only']),
            corpus['stacked_groups'] + corpus['fallback_stacked_groups']) != (671,36,20879)):
        raise ValueError('Incomplete corpus qualification')
    if (set(old['missed_cases'])-{'flanked/adjacent'} or old['cases']['flanked'] != 10152 or
            old['nonexempt_flanked_exceptions']):
        raise ValueError('Current qualification is not preserved')
    if read(work/'b/mesh-status.json') != dict(failures=[],missing=[]):
        raise ValueError('Incomplete mesh qualification')
    if boundary_failures(read(work/'d/boundary.json')):
        raise ValueError('Boundary comparison failed')
    verify_truncation(read(work/'ac/truncation.json'))
    checks = read(work/'e/controls.json')
    if set(checks) != {'negative','asymmetric','duplicate','layers','conductors','unknowns',
                       'unknowns-2','unknowns-3','unknowns-5','minimum-pitch-wide','byte_limit','memory',
                       'guard-metal2','guard-metal7-8','guard-metal2-6'}:
        raise ValueError('Incomplete fault or envelope controls')
    packed = write_measurements(work, inputs, {})
    load_record(packed)
    return packed


def write_measurements(work, inputs, failures):
    """Keep completed trials available even if the qualification gate refuses publication."""
    if inputs != identities():
        raise ValueError('Qualification inputs changed during measurement')
    counts = Counter()
    mesh_near = []
    mesh_fallback = {}
    mesh_resolutions = {}
    mesh_rows = []
    blocks = []
    digest = sha256()
    with tempfile.TemporaryFile(dir=work) as body:
        for stage,row in records(work):
            encoded = canonical([stage,row])+b'\n'
            digest.update(encoded)
            if stage == 'truncation':
                blocks.append(row)
            if stage == 'mesh':
                mesh_rows.append(row)
                name = row['case']['name']
                mesh_resolutions[name] = row['finest']
                if row['fallback_count']:
                    mesh_fallback[name] = row['fallback_count']
            if stage == 'mesh' and not row['fallback_count']:
                for obs in row['errors']:
                    if obs['kind'] != 'other' and not obs.get('exempt'):
                        limit = .15 if obs['kind'] in ('total','stacked') else .20
                        if abs(abs(obs['relative'])-limit) <= .02:
                            mesh_near.append(dict(case=row['case']['name'],limit=limit,**obs))
            counts[stage] += 1
            body.write(encoded)
        if counts != expected_counts():
            raise ValueError(f'Incomplete measured inventory {counts}')
        from generators.pex.section_store import solver_identity
        from generators.pex.coefficients import identities as numerical_inputs
        from checks.pex.complete_live import sample_cases
        live_names = sorted(c['name'] for c in sample_cases(mesh_rows,blocks))
        from generators.pex.complete_order import identity
        complete_solver_identity = identity(solver_identity(numerical_inputs()))
        guard_events = {p.parent.relative_to(work).as_posix(): read(p)
                        for p in work.rglob('guard-events.json')}
        header = dict(live_drawings=live_names,guard_events=guard_events,schema=1,passed=not failures,stage_failures=failures,inputs=inputs,
                      counts=dict(counts),mesh_near_line=mesh_near,store_reuse=read(work/'store-reuse.json'),
                      ordering=read(work/'ac/ordering.json'),timing=read(work/'regeneration-timing.json'),
                      numerical_identity=complete_solver_identity,
                      screened=screened(read(work/'b/v4-3-both_planes.json')),
                      finest_meshes=mesh_resolutions,mesh_fallback=mesh_fallback,
                      cutoff_misses=[dict(name=r['case']['name'],expected=r['expected'],
                                          relative=r['relative'],**{k:r[k] for k in ('share_of_smaller_total','nets')
                                                                    if k in r})
                                     for r in read(work/'cutoff/known-misses.json')],
                      corpus=read(work/'corpus/corpus.json'),groupings=read(work/'groupings/groupings.json'),
                      preservation=read(work/'preservation/preservation.json'),payload_sha256=digest.hexdigest())
        header['header_sha256'] = sha256(canonical(header)).hexdigest()
        body.seek(0)
        packed = work/('partial-measurements.json.gz' if failures else 'complete_qualification.json.gz')
        with packed.open('wb') as output, gzip.GzipFile(fileobj=output,mode='wb',mtime=0) as stream:
            stream.write(canonical(header)+b'\n')
            while chunk := body.read(1024*1024):
                stream.write(chunk)
    return packed


def envelope_probe(work):
    from checks.pex.complete_corpus import dense_block
    from checks.pex.complete_proof import native
    from generators.pex.coefficients import Coefficients
    from generators.pex.complete_mesh import chosen_grid,canonical
    from checks.pex.complete_envelope import alternate_trials, boundary_trials, calibrate, historical_trials, rates
    from generators.pex.complete_memory import PROCESS_LIMIT, guard_threshold
    from generators.pex.complete_sections import BYTES_PER_UNKNOWN, CONDUCTOR_LIMITS, outside
    trials = calibrate(work/'calibration')
    trials.extend(alternate_trials(work/'alternate'))
    trials.extend(boundary_trials(work/'boundaries'))
    for trial in trials:
        if trial['completed'] and trial['peak_bytes'] > BYTES_PER_UNKNOWN * trial['unknowns']:
            raise ValueError(f"Calibration window exceeded the measured rate: {trial['name']}")
        if outside(trial['wires'], trial['unknowns'], trial['physical']) is None and (
                not trial['completed'] or trial['peak_bytes'] >= guard_threshold(PROCESS_LIMIT)):
            raise ValueError(f"Admitted calibration window reached the guard: {trial['name']}")
    measurements = rates(trials)
    wires = dense_block()
    provider = Coefficients()
    env = {l:provider.environment(l)[2] for l,_,_ in wires}
    grid = chosen_grid([w for w,i in canonical(wires)],env)
    result, = native([dict(name='probe',wires=wires)],work/'native',jobs=1,measure_resources=True)
    report = result['report']
    timing = read(work/'native/timing.json')
    probe = dict(wires=wires,cells=grid.cells,unknowns=grid.unknowns,divisions=grid.resolution,
                 physical=grid.physical,resources=timing,solves=report['section_solves'],
                 complete=report['complete_stretches'],outside=report['fallback_count'],
                 conductors=CONDUCTOR_LIMITS,bytes_per_unknown=BYTES_PER_UNKNOWN,
                 worst_rates=[dict(layers=k[0],physical=k[1],**v) for k,v in measurements.items()],
                 trials=trials, historical_mmd_trials=historical_trials())
    (work/'probe.json').write_text(json.dumps(probe))
    if (outside(wires,grid.unknowns,grid.physical) is None and (probe['solves'] != 1 or probe['complete'] != len(wires)
                                                or probe['outside'])
            or outside(wires,grid.unknowns,grid.physical) and probe['outside'] != len(wires)
            or max(timing['per_process_hwm_bytes'].values()) > 2_000_000_000):
        raise ValueError('Dense envelope probe failed')


def generate(work, jobs):
    from checks.pex.complete_controls import run
    from checks.pex.complete_cutoff import known_misses
    from checks.pex.complete_corpus import replay, regroupings
    from checks.pex.complete_dense_proof import truncation
    from checks.pex.complete_mesh_proof import mesh_proof
    from checks.pex.complete_preservation import preservation
    from checks.pex.complete_proof import boundary
    inputs = identities()
    work.mkdir(parents=True,exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix='qualification-',dir=work))
    print('Measurements:',folder,flush=True)
    (folder/'inputs.json').write_bytes(canonical(inputs))
    # Each bulk replay holds one layout reader and one serial numerical process.
    native_writers = max(1, jobs//2)
    stages = [('envelope',envelope_probe,(folder/'envelope',)),
              ('mesh',mesh_proof,(folder/'b',None,jobs)),
              ('cutoff',known_misses,(folder/'cutoff',)),
              ('truncation',truncation,(folder/'ac',folder/'b')),
              ('controls',run,(folder/'e',)),
              ('boundary',boundary,(folder/'d',)),
              ('corpus',replay,(None,folder/'corpus',native_writers)),
              ('groupings',regroupings,(None,folder/'groupings',native_writers)),
              ('preservation',preservation,(folder/'preservation',max(1,jobs-1)))]
    named_store = os.environ.get('ZPDK45_CHECK_SECTION_STORE') or os.environ.get('ZPDK45_PEX_SECTION_STORE')
    initial_keys = {p.stem for p in Path(named_store).glob('*.json')} if named_store else set()
    failures = {}
    timing = dict(start_unix_ns=time.time_ns(),start_load=os.getloadavg(),jobs=jobs,stages={})
    for name,calculate,args in stages:
        stage = dict(start_unix_ns=time.time_ns(),start_load=os.getloadavg())
        print('Starting',name,flush=True)
        try:
            calculate(*args)
        except Exception as error:
            (folder/(name+'-failure.log')).write_text(traceback.format_exc())
            failures[name] = str(error)
            print(name,error,flush=True)
        stage['seconds'] = (time.time_ns()-stage['start_unix_ns'])/1e9
        timing['stages'][name] = stage
        timing['end_unix_ns'] = time.time_ns()
        (folder/'regeneration-timing.json').write_text(json.dumps(timing,indent=2))
    used = {key for path in folder.rglob('used-keys.json') for key in read(path)}
    reuse = dict(initial_entries=len(initial_keys), requested_keys=len(used),
                 initial_entries_used=len(initial_keys & used))
    (folder/'store-reuse.json').write_text(json.dumps(reuse))
    (folder/'stage-failures.json').write_text(json.dumps(failures,indent=2))
    if failures:
        # A complete inventory of trials can include refused product solves.
        # It is a diagnostic artifact in the work directory. load_record()
        # still requires a passing qualification before publication.
        if set(failures) == {'truncation'} and (folder/'ac/truncation.json').is_file():
            partial = write_measurements(folder,inputs,failures)
            load_record(partial,require_pass=False)
        raise ValueError('Qualification failed in '+', '.join(failures))
    packed = package(folder,inputs)
    # Verify the whole body before replacing the published record.
    with tempfile.NamedTemporaryFile(dir=RECORD.parent,delete=False) as output:
        target = Path(output.name)
        try:
            output.write(packed.read_bytes())
            output.close()
            target.replace(RECORD)
        finally:
            target.unlink(missing_ok=True)
