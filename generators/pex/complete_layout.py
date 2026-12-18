# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan complete and retained sections together, solve through the existing store."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import math
import time

from generators.pex import complete_memory, complete_order, section_store
from generators.pex.capacitance import extract
from generators.pex.complete_mesh import canonical, chosen_grid
from generators.pex.complete_sections import Flux, Ownership, assemble, outside, strips


def calculate(request, args, provider, jobs, store, activity=None, guarded=None):
    from checks.common import job_budget
    if type(jobs) is not int or not 1 <= jobs <= min(6, job_budget()):
        raise ValueError('Invalid complete-section process count')
    start = time.monotonic()
    shapes, _, substrate, order, regions = args
    environments = {layer:provider.environment(layer)[2] for layer in order}
    cutoffs = {layer:provider.environment(layer)[0]['cutoff'] for layer in order}
    mesh_identity = complete_order.identity(store.identity)
    ownership = Ownership()
    grids = {}
    required = {}
    rows = []
    excluded = []
    retained = []
    guarded = guarded or {}
    memory_stretches = 0
    events = {}
    # Plan exact meshes once per distinct geometry, retaining terminal permutations.
    for group in strips(shapes, order, regions, cutoffs, request.get('device_poly', ()), retained):
        pending = []
        reasons = {}
        for stretch, window in group:
            wires = [r.wire for r in window]
            reason = outside(wires)
            if reason is None:
                permutation = canonical(wires)
                geometry = tuple(w for w,_ in permutation)
                if geometry not in grids:
                    grid = chosen_grid(geometry, environments)
                    reason = outside(geometry, grid.unknowns, grid.physical)
                    key = None if reason else section_store.matrix_key(mesh_identity, grid.mesh)
                    grids[geometry] = key, reason, grid
                key, reason, grid = grids[geometry]
                if key in guarded:
                    events[key] = guarded[key]
                    reason = 'memory guard'
                pending.append((stretch,tuple(window[i] for _,i in permutation),key,grid))
            if reason:
                reasons[stretch] = reason
        if reasons:
            guard_group = all(reason=='memory guard' for reason in reasons.values())
            if guard_group:
                memory_stretches += len(group)
            for stretch, _ in group:
                reason = 'memory guard' if guard_group else reasons.get(stretch,'reciprocal peer')
                excluded.append(dict(section=stretch.name, reason=reason))
            continue
        for stretch, window, key, grid in pending:
            ownership.add(stretch)
            rows.append((stretch, window, key))
            required.setdefault(key, (stretch.name, key, grid.mesh))
    audit = request.get('audit_area')
    tiles = [] if audit else None
    edges = [] if audit else None
    kit_version = tuple(request.get('kit_version', (0, 0)))
    provider.collect()
    extract(*args, ownership=ownership, kit_version=kit_version, wire_model='complete')
    count = len(required)+len(provider.requests)
    if count > provider.section_limit:
        raise ValueError(f'Layout needs {count} distinct cross sections; section limit is {provider.section_limit}')
    provider.finish(jobs, store=store)
    solve_start = time.monotonic()
    solved = 0
    original = complete_order.unmodified()
    directory = store.directory if original else None
    with store.memory_lock:
        matrices = store.memory if original and directory is None else {}
        missing = [item for key,item in required.items() if key not in matrices]
        obtain = partial(complete_memory.obtain, directory, activity)
        def collect(results):
            nonlocal solved
            for (_, key, _), (matrix, executed, _) in zip(missing, results, strict=True):
                matrices[key] = matrix
                solved += executed
        if jobs > 1 and len(missing) > 1:
            with ProcessPoolExecutor(max_workers=min(jobs,len(missing))) as pool:
                collect(pool.map(obtain, missing))
        else:
            collect(map(obtain,missing))
        solve_seconds = provider.seconds + time.monotonic()-solve_start
        fluxes = {}
        for stretch, window, key in rows:
            result = matrices[key]
            column = result.terminals.index(f'w{window.index(stretch.owner)}')
            values = result.matrix_F_per_m[:,column]
            fluxes[stretch] = Flux(float(values[column]), -float(values[result.terminals.index('substrate')]),
                                   {r:-float(values[result.terminals.index(f'w{i}')])
                                    for i,r in enumerate(window) if r != stretch.owner})
    field = defaultdict(list)
    def emit(a,b,value):
        if a != b and value:
            field[tuple(sorted((a,b)))].append(value)
    exempt, worst = assemble(fluxes, substrate, emit)
    old, report = extract(*args, ownership=ownership, area_tiles=tiles, substrate_edges=edges,
                          kit_version=kit_version, wire_model='complete')
    totals = {pair:math.fsum(v) for pair,v in field.items()}
    report['components'].extend(dict(a=a,b=b,kind='complete',farads=v) for (a,b),v in sorted(totals.items()))
    for cap in old:
        pair = cap['a'],cap['b']
        totals[pair] = totals.get(pair,0.) + cap['farads']
    caps = [dict(a=a,b=b,farads=v) for (a,b),v in sorted(totals.items())]
    report.update(provider.report())
    report.update(wire_model='complete', complete_stretches=len(rows),
                  retained_parallel_count=len(retained), retained_parallel_sections=retained,
                  fallback_count=len(excluded), fallback_sections=excluded,
                  envelope_fallback_count=len(excluded)-memory_stretches,
                  memory_guard_count=memory_stretches, memory_guard_windows=list(events.values()),
                  exempt_mutuals=exempt, worst_reciprocity=worst,
                  distinct_sections=count, section_solves=solved+provider.solves,solve_seconds=solve_seconds,
                  extraction_seconds=time.monotonic()-start, refusals=0,
                  net_totals_F={n:math.fsum(c['farads'] for c in caps if n in (c['a'],c['b']))
                                for n in sorted({s.net for s in shapes}|{substrate})})
    if request.get('audit_keys') or request.get('audit_sections'):
        report['section_keys'] = sorted(set(required) | set(provider.section_keys))
    if request.get('audit_sections'):
        mesh_by_key = {key:dict(divisions=g.resolution,physical=g.physical,
                                cells=g.cells,unknowns=g.unknowns)
                       for key,reason,g in grids.values() if reason is None}
        directed = []
        for stretch, _, key in rows:
            flux = fluxes[stretch]
            directed.append(dict(section=stretch.name,net=stretch.owner.net,axis=stretch.axis,
                lo=stretch.lo,hi=stretch.hi,across=[stretch.owner.low,stretch.owner.high],
                length_nm=stretch.hi-stretch.lo,mesh=mesh_by_key[key],total=flux.total,
                substrate=flux.substrate,mutual=[(r.net,v) for r,v in flux.mutual.items()]))
        report['directed'] = directed
    if audit:
        report.update(area_tiles=tiles,substrate_edges=edges)
    return dict(caps=caps,report=report)
