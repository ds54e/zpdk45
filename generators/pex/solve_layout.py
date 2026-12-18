# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pinned-Python process for the native writer's rectangular wire geometry."""
import argparse
import json
from pathlib import Path
import time

from env.python_requirement import require_python
require_python()
from checks.common import job_budget
from generators.pex.capacitance import Shape, extract
from generators.pex.coefficients import Coefficients


def geometry(request, provider):
    shapes=[Shape(s['net'],s['layer'],tuple(s['rect'])) for s in request['shapes']]
    return shapes, provider, request['substrate'], request['order'], request.get('device_regions',())


def calculate(request, provider=None, jobs=None, store=None, activity=None, guarded=None):
    start=time.monotonic()
    provider=provider or Coefficients(section_limit=request.get('section_limit',5000))
    args=geometry(request,provider)
    model = request.get('wire_model', 'present')
    if model == 'complete' or activity is not None:
        # A process pool runs alongside the coordinator. A native writer also
        # keeps the layout reader alive. Serial solves run in the coordinator.
        callers = 2 if activity is not None else 1
        available = max(1, min(6, job_budget()) - callers)
        if jobs is None:
            jobs = available
        elif type(jobs) is not int or not 1 <= jobs <= available:
            raise ValueError('Complete wire solve exceeds the process budget with its callers')
    if model == 'complete':
        from generators.pex import complete_layout
        from generators.pex.section_store import SectionStore
        return complete_layout.calculate(request, args, provider, jobs,
                                         store if store is not None else SectionStore(), activity, guarded)
    if model != 'present':
        raise ValueError(f'Unknown wire model {model!r}')
    kit_version = tuple(request.get('kit_version', (0, 0)))
    provider.collect()
    extract(*args,kit_version=kit_version)
    provider.finish(min(6,job_budget()) if jobs is None else jobs, store=store)
    audit=request.get('audit_area')
    tiles=[] if audit else None
    substrate_edges=[] if audit else None
    caps,report=extract(*args,area_tiles=tiles,substrate_edges=substrate_edges,kit_version=kit_version)
    report.update(provider.report(),extraction_seconds=time.monotonic()-start,refusals=0)
    if request.get('audit_sections') and store is not None:
        report['section_keys'] = provider.section_keys
    if audit:
        report['area_tiles']=tiles
        report['substrate_edges']=substrate_edges
    report['net_totals_F']={net:sum(c['farads'] for c in caps if net in (c['a'],c['b']))
                            for net in sorted({s['net'] for s in request['shapes']}|{request['substrate']})}
    return dict(caps=caps,report=report)


def calculate_many(requests, directory=None, activity=None, guarded=None):
    """Share numerical sections while keeping admission and assembly per layout."""
    from generators.pex import coefficients as numerical
    from generators.pex.section_store import SectionStore
    store = SectionStore(directory)
    # Coefficient-injection controls must call the replacement, including
    # when the same request is present in a populated shared directory.
    guarded = dict(guarded or {})
    from generators.pex.complete_memory import GuardReached
    results = []
    for request in requests:
        provider = Coefficients(section_limit=request['section_limit'])
        if numerical.implementation() == numerical.ORIGINAL_IMPLEMENTATION:
            while True:
                try:
                    result = calculate(request, provider, store=store, activity=activity, guarded=guarded)
                    break
                except GuardReached as stop:
                    if activity or stop.key in guarded:
                        raise
                    guarded[stop.key] = dict(section=stop.section, key=stop.key, peak=stop.peak, limit=stop.limit)
                    provider = Coefficients(section_limit=request['section_limit'])
            bypass = provider.section_store_bypass
        else:
            provider.cache = store.memory
            result = calculate(request, provider)
            bypass = 'solver replaced'
        if store.requested:
            result['report']['section_store'] = (dict(status='used') if bypass is None
                                                else dict(status='bypassed', reason=bypass))
        results.append(result)
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--section-store', type=Path, help='Directory for reusable solved sections')
    args=parser.parse_args()
    from generators.pex.complete_memory import GuardReached
    try:
        request=json.loads(args.input.read_text())
        if 'layouts' in request:
            activity = args.output.parent/'active' if request.get('monitor_memory') else None
            result=dict(layouts=calculate_many(request['layouts'], args.section_store, activity, request.get('guarded')))
        else:
            result, = calculate_many([{**request, 'section_limit':request.get('section_limit',5000)}], args.section_store)
        status=0
    except GuardReached as stop:
        result = dict(memory_guard=stop.args)
        status = 2
    except Exception as error:
        result=dict(error=str(error));status=2
    args.output.write_text(json.dumps(result,allow_nan=False))
    return status


if __name__=='__main__':
    raise SystemExit(main())
