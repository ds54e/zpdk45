# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise ownership and refusal paths on native coupons. Fault runs use private memory."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from generators.pex.complete_sections import CONDUCTOR_LIMITS


def inject(fault):
    from generators.pex import complete_layout, solve_layout
    from generators.pex.complete_sections import Flux, Ownership, assemble
    def changed(rows,substrate,emit):
        owner,flux = next(iter(rows.items()))
        target = next(iter(flux.mutual))
        value = -1. if fault=='negative' else 2*flux.mutual[target]
        rows[owner] = Flux(flux.total,flux.substrate,{**flux.mutual,target:value})
        return assemble(rows,substrate,emit)
    from generators.pex.section_store import SectionStore
    open_store = SectionStore.__init__
    def private_store(store,directory=None):
        if directory is not None:
            raise AssertionError('Fault run attempted to open a shared section store')
        open_store(store)
    original = Ownership.add
    def duplicate(plan,stretch):
        original(plan,stretch)
        if stretch.owner.net == 'line':
            original(plan,stretch)
    with ExitStack() as stack:
        stack.enter_context(patch.object(SectionStore,'__init__',private_store))
        if fault=='duplicate':
            stack.enter_context(patch.object(Ownership,'add',duplicate))
        elif fault in ('negative','asymmetric'):
            stack.enter_context(patch.object(complete_layout,'assemble',changed))
        else:
            raise ValueError('Unknown deliberate fault')
        return solve_layout.main()


def memory_coupon(job):
    """Lower the live layout reader's guard and check its output destination."""
    from checks.pex.complete_native import run as extract_coupon
    from generators.pex import complete_memory
    folder = Path(job['folder'])
    destination = folder/'memory.spice'
    if job.get('store') is not None or destination.exists():
        raise ValueError('Memory control needs private storage and a fresh destination')
    limit = job['guard_bytes']
    observations = []
    original_check = complete_memory.check_peak
    def observe(section, key, peak, ceiling):
        observations.append(peak)
        original_check(section,key,peak,ceiling)
    with patch.object(complete_memory, 'PROCESS_LIMIT', limit), patch.object(complete_memory,'check_peak',observe):
        extract_coupon(job)
    result = json.loads((folder/'memory.json').read_bytes())
    present = json.loads((folder/'present.json').read_bytes())
    report = result['report']
    if (not destination.exists() or result['caps'] != present['caps']
            or report['memory_guard_count'] != 16 or report['envelope_fallback_count']
            or len(report['memory_guard_windows']) != 1):
        raise AssertionError('memory: expected 16 present-rule stretches after the resident stop')
    event, = report['memory_guard_windows']
    trigger = limit - min(complete_memory.HEADROOM,limit//20)
    if (event['limit'] != limit or not observations
            or not min(observations) < trigger <= event['peak'] == max(observations)):
        raise AssertionError('memory: running solve did not cross its guard')
    (folder/'memory-fallback.json').write_text(json.dumps(dict(event=event,guard_bytes=limit,
        netlist_exists=True,samples=len(observations),first_bytes=observations[0],
        triggered_bytes=max(observations),count=report['memory_guard_count'])))


def check_memory_writer(work, width):
    from generators.klayout.manifest import executable
    from generators.pex.rules import ROOT
    folder = (work/'memory-writer').resolve()
    folder.mkdir(parents=True, exist_ok=True)
    case = dict(name='memory', wires=[('metal1', 2*i*width, (2*i+1)*width) for i in range(16)])
    from checks.pex.complete_envelope import measure
    baseline = measure(case['wires'], folder/'unguarded')
    if not baseline.get('completed'):
        raise ValueError('Memory control needs a completed cold window solve')
    limit = baseline['peak_bytes']*98//100
    job = dict(folder=str(folder), cases=[case,dict(case,name='present',wire_model='present')], store=None, guard_bytes=limit)
    macro = folder/'coupon.py'
    macro.write_text('import sys\nsys.path.insert(0,'+repr(str(ROOT))+')\n'
                     'from checks.pex.complete_controls import memory_coupon\n'
                     +'memory_coupon('+repr(job)+')\n')
    with (folder/'command.log').open('w') as log:
        subprocess.run([executable('klayout'), '-b', '-r', str(macro)],
                       stdout=log, stderr=subprocess.STDOUT, check=True,
                       env={**os.environ, 'QT_QPA_PLATFORM':'offscreen'})
    return dict(json.loads((folder/'memory-fallback.json').read_bytes()), unguarded=baseline)


def guard_buses(work):
    """Cold native buses that passed the geometry screen and exceeded the guard."""
    from checks.pex.complete_proof import native
    from generators.pex.coefficients import Coefficients
    provider = Coefficients()
    layouts = (
        ('guard-metal2', [(2,63,10920,2)]),
        ('guard-metal7-8', [(7,24,94400,2),(8,23,95200,2)]),
        ('guard-metal2-6', [(2,37,7280,1),(3,36,7350.5,1),(4,19,7280,1),
                            (5,18,7350.5,1),(6,18,7280,1)]))
    rows = {}
    for name, layers in layouts:
        wires = []
        for level, count, first, multiple in layers:
            layer = f'metal{level}'
            rule = provider.environment(layer)[0]
            width = rule['minimum_width']
            pitch = multiple * (width + rule['minimum_spacing'])
            wires.extend((layer,first+i*pitch,first+i*pitch+width) for i in range(count))
        new, old = native([dict(name=name,wires=wires),
                           dict(name='present',wire_model='present',wires=wires)],work/name)
        report = new['report']
        if report['memory_guard_count'] or report['memory_guard_windows']:
            raise AssertionError(f'{name}: unexpected resident guard on a cold bus')
        if name == 'guard-metal2-6':
            reasons = {s['reason'] for s in report['fallback_sections']}
            if (report['envelope_fallback_count'] != len(wires) or report['complete_stretches']
                    or reasons != {'grid unknowns'} or new['caps'] != old['caps']):
                raise AssertionError(f'{name}: expected exact present capacitors above the grid cap')
        elif (report['complete_stretches'] != len(wires) or report['fallback_count']
              or report['section_solves'] == 0 or new['caps'] == old['caps']):
            raise AssertionError(f'{name}: expected a cold complete solve for every wire')
        rows[name] = dict(wires=wires, windows=report['memory_guard_windows'],
                          complete=report['complete_stretches'], sections=report['fallback_sections'],
                          emitted=new['caps'], present=old['caps'])
    return rows


def grid_crossing(provider, levels):
    """Add one physical conductor to an admitted finite drawing to cross the grid limit."""
    from checks.pex.complete_envelope import historical_trials
    from generators.pex.complete_mesh import canonical, chosen_grid
    from generators.pex.complete_sections import Run, outside, unknown_limit, windows
    trials = historical_trials()
    if levels in (2, 3):
        # Offset opposing edges by one database unit on a four-pitch bus.
        # At these larger caps the older finite prefixes fit in their entirety.
        from generators.pex.extract import technology
        layers = [f'metal{i}' for i in range(2, 2+levels)]
        rules = [provider.environment(layer)[0] for layer in layers]
        pitch = 4 * (rules[0]['minimum_width'] + rules[0]['minimum_spacing'])
        shift = rules[0]['minimum_width'] + technology()['dbu_nm']
        wires = []
        for k in range(CONDUCTOR_LIMITS[levels] // levels):
            for i, layer in enumerate(layers):
                low = k*pitch + (i % 2)*shift
                wires.append((layer, low, low+rules[i]['minimum_width']))
        trials.insert(0, dict(wires=wires))
    for trial in trials:
        wires = trial['wires']
        layers = {w[0] for w in wires}
        if len(layers)!=levels:
            continue
        env = {l:provider.environment(l)[2] for l in layers}
        cutoffs = {l:provider.environment(l)[0]['cutoff'] for l in layers}
        runs = [Run(*w,f'n{i}') for i,w in enumerate(wires)]
        neighborhoods = windows(runs,cutoffs)
        owner = next((i for i,ids in enumerate(neighborhoods) if len(ids)==len(wires)),None)
        if owner is None:
            continue
        ordered = sorted(wires,key=lambda w:abs(w[1]-runs[owner].low))
        previous = None
        for n in range(1,min(len(ordered),CONDUCTOR_LIMITS[levels])+1):
            sample = ordered[:n]
            if len({w[0] for w in sample}) != levels:
                continue
            g = chosen_grid([w for w,_ in canonical(sample)],env)
            rejected = outside(sample,g.unknowns,g.physical)
            row = dict(conductors=n,unknowns=g.unknowns,physical=g.physical,
                       limit=unknown_limit(levels,g.physical),reason=rejected)
            if previous and previous['reason'] is None and rejected=='grid unknowns':
                return dict(name='unknowns' if levels==4 else f'unknowns-{levels}',
                            wires=sample, previous=previous, refused=row)
            previous = row
    raise ValueError(f'No measured grid-limit crossing on {levels} layers')


def run(work):
    from generators.pex.coefficients import Coefficients
    from checks.pex.complete_proof import native
    p = Coefficients()
    w = p.environment('metal1')[0]['minimum_width']
    bus = [('metal1',0.,w),('metal1',2*w,3*w)]
    layers = [('metal'+str(k),0.,p.environment('metal'+str(k))[0]['minimum_width']) for k in range(1,7)]
    bus_width = p.environment('metal4')[0]['minimum_width']
    outside = [dict(name='layers',wires=layers),
               dict(name='conductors',wires=[('metal4',2*i*bus_width,(2*i+1)*bus_width) for i in range(CONDUCTOR_LIMITS[1]+1)]),
               *(grid_crossing(p,levels) for levels in (2,3,4,5))]
    from checks.pex.complete_truncation import block
    minimum = block(p,1,1)
    outside.append(dict(name='minimum-pitch-wide', wires=minimum['wires']))
    present = [dict(c,name=c['name']+'-present',wire_model='present') for c in outside]
    batch = native([*outside,dict(name='fault-input',wires=bus,save_request=True),*present],work/'native')
    results,legacy = batch[:len(outside)],batch[len(outside)+1:]
    receipts = {}
    for case,result in zip(outside,results):
        key = ('grid unknowns' if 'refused' in case else
               'occupied layers' if case['name']=='layers' else 'conductors')
        report = result['report']
        file = work/'native'/(case['name']+'.spice')
        reasons = {item['reason'] for item in report['fallback_sections']}
        named = {item['section'] for item in report['fallback_sections']}
        assert (key in reasons and reasons <= {key,'reciprocal peer'} and len(named)==report['fallback_count']==len(case['wires'])
                and report['complete_stretches']==0), (case['name'],reasons)
        summary = f"Complete wire sections using the present model: {report['fallback_count']}"
        assert file.read_text().count('* '+summary+'\n')==1
        assert summary in (work/'native'/'native.log').read_text().splitlines()
        receipts[case['name']] = dict(count=report['fallback_count'],reasons=sorted(reasons),
                                      **{k:case[k] for k in ('previous','refused') if k in case})
    for c,new,old in zip(outside,results,legacy):
        assert new['caps']==old['caps'],c['name']+' fallback differs from present model'
    from checks.pex.complete_seams import seams
    seams(work/'seams')
    for fault,reason in (('negative','negative capacitance'),('asymmetric','asymmetric mutual'),
                         ('duplicate','Duplicate stretch ownership')):
        source = (work/'seams/native/crossing.request.json' if fault=='duplicate' else
                  work/'native/fault-input.request.json')
        owner = 'line/metal1' if fault=='duplicate' else 'n0/metal1'
        output = work/(fault+'.json')
        proc = subprocess.run([sys.executable,'-c',
                               'import sys; from checks.pex.complete_controls import inject; '
                               'sys.exit(inject(sys.argv.pop(1)))',fault,
                               '--input',str(source),'--output',str(output)],check=False)
        message = json.loads(output.read_text()).get('error')
        if not message:
            raise AssertionError(f'{fault}: deliberate fault went undetected for {owner}')
        assert proc.returncode==2 and reason in message and owner in message,(fault,message)
        receipts[fault] = dict(exit_status=proc.returncode,error=message,store='process memory only')
    receipts['memory'] = check_memory_writer(work, w)
    receipts.update(guard_buses(work))
    from generators.pex.rules import NETLIST_BYTE_LIMIT
    from generators.pex.spice_writer import write_text
    try:
        write_text(work/'over-limit.spice','x'*NETLIST_BYTE_LIMIT,{})
    except ValueError as error:
        if 'size limit' not in str(error):
            raise
        receipts['byte_limit'] = dict(bytes=NETLIST_BYTE_LIMIT, error=str(error))
    else:
        raise ValueError('Over-limit netlist accepted')
    (work/'controls.json').write_text(json.dumps(receipts,indent=2))

