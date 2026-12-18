# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproducible field-solver and wire-extraction verification.

Run with the pinned Python as ``-m checks.pex.field --out build/pex-field/result.json``.
Synthetic verification geometries and numerical thresholds are project values.
The 15% formula threshold is read unchanged from the admitted coupons. No formula enters the solver.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from env.check_tools import NativeHang
import argparse
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import os
# A solve is serial; do not multiply the shared check runner's process budget.
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['OMP_NUM_THREADS'] = '1'
import hashlib
import json
import math
import time

DEPENDENCY_ERROR = None
try:
    import numpy as np
    import scipy
    from generators.pex.field_solver import Rectangle, graded_axis, solve, wire_section
except ImportError as error:
    DEPENDENCY_ERROR = str(error)
    np = scipy = None
from generators.pex.rules import EPSILON_0_F_PER_M
from checks.pex.stack_reference import dimensions

ROOT = Path(__file__).resolve().parents[2]
MESH_LIMIT = 0.01
DOMAIN_LIMIT = 0.002
MATRIX_LIMIT = 1e-9
EXACT_LIMIT = 1e-10
COAX_LIMIT = 0.02


def metrics(solution):
    c = solution.matrix_F_per_m
    i = solution.terminals.index('wire0')
    result = {'total_F_per_m': float(c[i,i])}
    if 'wire1' in solution.terminals:
        result['lateral_F_per_m'] = float(-c[i,solution.terminals.index('wire1')])
    return result


def coupon_metrics(solution, coupon):
    result = metrics(solution)
    if coupon['kind'] == 'isolated':
        g = coupon['geometry']
        plate = EPSILON_0_F_PER_M*g['eps_r']*g['width_nm']/g['height_nm']
        result['fringe_F_per_m'] = result['total_F_per_m']-plate
    return result


def compare(actual, expected, tolerance):
    if not np.isfinite(actual) or not np.isfinite(expected) or expected <= 0:
        return False
    return bool(abs(actual/expected-1) <= tolerance)


def matrix_checks(solution):
    c = solution.matrix_F_per_m
    scale = np.max(np.abs(c))
    # Row sums of the reduced matrix equal flux with all wires at one volt.
    common = np.ones(len(c))
    common[0] = 0
    charges = solution.charges(common)
    arbitrary = np.linspace(-0.7,1.3,len(c))
    q = solution.charges(arbitrary)
    return {
        'reciprocity_relative': float(np.max(np.abs(c-c.T))/scale),
        'full_row_sum_relative': float(np.max(np.abs(c.sum(axis=1)))/scale),
        'common_voltage_charge_relative': float(np.max(np.abs(c[:,1:].sum(axis=1)-charges))/scale),
        'arbitrary_voltage_charge_relative': float(np.max(np.abs(c@arbitrary-q))/scale),
        'total_charge_relative': float(abs(q.sum())/scale),
        'positive_diagonal': bool(np.all(np.diag(c)>0)),
        'nonpositive_mutual': bool(np.all((c-np.diag(np.diag(c))) <= scale*MATRIX_LIMIT)),
        'positive_energy': bool(arbitrary@c@arbitrary >= 0),
    }


def coax_section(cells):
    """Staircase rectangular approximation to radii 1 and 2, in arbitrary units.

    For the exact cylinder Gauss's law gives E=Q/(2*pi*epsilon*r);
    integration from a to b gives C=2*pi*epsilon/log(b/a).
    Pixel centres choose the circles. The solver sees only rectangles, not
    their exact capacitance, and convergence includes the geometry error.
    """
    edges = np.linspace(-2.2,2.2,cells+1)
    centres = (edges[1:]+edges[:-1])/2
    rects = []
    for row,y in enumerate(centres):
        radius2 = centres**2+y*y
        labels = np.where(radius2 < 1, 1, np.where(radius2 > 4, 2, 0))
        for label, name in ((1,'inner'),(2,'outer')):
            indices = np.flatnonzero(labels == label)
            for run in np.split(indices, np.flatnonzero(np.diff(indices)>1)+1):
                if len(run):
                    rects.append(Rectangle(name,edges[run[0]],edges[row],edges[run[-1]+1],edges[row+1]))
    return solve(edges,edges,rects,[(edges[0],edges[-1],2.5)])


def exact_checks():
    rows = []
    # Homogeneous plates with insulating sides have an exactly uniform field.
    x, y = np.linspace(0,3,18), np.linspace(0,2,25)
    plate = solve(x,y,[],[(0,2,2.5)],{'bottom':'ground','top':'wire'})
    expected = EPSILON_0_F_PER_M*2.5*3/2
    rows.append({'id':'parallel_plate','actual_F_per_m':float(plate.matrix_F_per_m[1,1]),
                 'expected_F_per_m':expected,'tolerance':EXACT_LIMIT})
    # Unequal permittivities and off-centre interface exercise harmonic flux.
    y = np.array([0,.1,.3,.6,.9,1.2,1.7,2.0])
    layered = solve(x,y,[],[(0,.6,2),( .6,2,5)],{'bottom':'ground','top':'wire'})
    expected = EPSILON_0_F_PER_M*3/(.6/2+1.4/5)
    rows.append({'id':'layered_series_plate','actual_F_per_m':float(layered.matrix_F_per_m[1,1]),
                 'expected_F_per_m':expected,'tolerance':EXACT_LIMIT})
    for n in (128,256,512):
        start = time.monotonic()
        solution = coax_section(n)
        rows.append({'id':f'coax_{n}','actual_F_per_m':float(solution.matrix_F_per_m[0,0]),
                     'expected_F_per_m':2*np.pi*EPSILON_0_F_PER_M*2.5/np.log(2),
                     'tolerance':COAX_LIMIT,'seconds':time.monotonic()-start})
    for row in rows:
        row['ratio'] = row['actual_F_per_m']/row['expected_F_per_m']
        row['pass'] = compare(row['actual_F_per_m'],row['expected_F_per_m'],row['tolerance'])
    return rows


def substrate_sensitivity(depth_nm, eps_r):
    """Evaluate an explicit proposal; never insert it into technology data."""
    stack = json.loads((ROOT/'tech/stack.json').read_text())
    rules = json.loads((ROOT/'tech/rules.json').read_text())['rules']
    width = next(r['value'] for r in rules if r['id'] == 'METAL1.1')
    if not np.isfinite(depth_nm) or depth_nm <= 0 or not np.isfinite(eps_r) or eps_r <= 0:
        raise ValueError('positive explicit field oxide proposal required')
    output = []
    for label,depth_factor,eps_factor in (('nominal',1,1),('depth_low',.5,1),
            ('depth_high',1.5,1),('epsilon_low',1,.5),('epsilon_high',1,1.5)):
        depth, epsilon = depth_nm*depth_factor,eps_r*eps_factor
        stack['field_oxide_reference']={'depth_nm':{'value':depth},'eps_r':{'value':epsilon}}
        section=substrate_section(stack,'metal1',width)
        _,height,_,bands=dimensions(stack,'metal1','substrate','open')
        distance=sum(max(0,min(b,height)-a)/e for a,b,e in bands)
        output.append(dict(id=label,depth_nm=depth,eps_r=epsilon,
                           total_F_per_m=metrics(section)['total_F_per_m'],
                           plate_F_per_m=EPSILON_0_F_PER_M*width/distance))
    for row in output:
        row['relative_change'] = row['total_F_per_m']/output[0]['total_F_per_m']-1
    return output


def substrate_section(stack, layer, width):
    """Build a refined open-top section directly from stack rows."""
    thickness, bottom, _, bands = dimensions(stack,layer,'substrate','open')
    distance=32*max(width,thickness,bottom)
    top=bottom+thickness+distance
    materials=[*bands[:-1],(bands[-1][0],top,bands[-1][2])]
    step=min(width,thickness,*(b-a for a,b,_ in bands))/48
    x=graded_axis([-width/2-distance,-width/2,width/2,width/2+distance],step,1+2/48)
    y=graded_axis(sorted({0,bottom,bottom+thickness,top}|{a for a,_,_ in bands}),step,1+2/48)
    return solve(x,y,[Rectangle('wire0',-width/2,bottom,width/2,bottom+thickness)],
                 materials,{'bottom':'ground'})


def verify_coupon(coupon, tolerance):
    g = coupon['geometry']
    args = (g['width_nm'],g['thickness_nm'],g['height_nm'],g['eps_r'],g['spacing_nm'])
    row = {'id':coupon['id'], 'expected':coupon['expected'], 'runs':{}}
    solutions = {}
    for name,resolution,extent in (('chosen',24,32),('fine',48,32),('remote',24,64)):
        t = time.monotonic()
        solutions[name] = s = wire_section(*args,resolution=resolution,extent=extent)
        row['runs'][name] = dict(coupon_metrics(s,coupon),seconds=time.monotonic()-t,unknowns=s.unknowns,
                                 residual=s.residual)
    a, b, d = (row['runs'][key] for key in ('chosen','fine','remote'))
    quantities = coupon_metrics(solutions['chosen'],coupon).keys()
    row['ratios'] = {k:a[k]/coupon['expected'][k] for k in quantities}
    row['fine_ratios'] = {k:b[k]/coupon['expected'][k] for k in quantities}
    row['mesh_change'] = {k:abs(a[k]/b[k]-1) for k in quantities}
    row['domain_change'] = {k:abs(a[k]/d[k]-1) for k in quantities}
    row['matrix_checks'] = matrix_checks(solutions['fine'])
    row['pass'] = (all(compare(a[k],coupon['expected'][k],tolerance) for k in quantities)
                   and max(row['mesh_change'].values()) <= MESH_LIMIT
                   and max(row['domain_change'].values()) <= DOMAIN_LIMIT
                   and all(v if isinstance(v,bool) else v <= MATRIX_LIMIT
                           for v in row['matrix_checks'].values()))
    return row


def verify(jobs=None, *, technology_sha256=None):
    start = time.monotonic()
    document = json.loads((ROOT/'generators/pex/cap_coupons.json').read_text())
    tolerance = document['comparison_relative_tolerance']
    run_coupon=partial(verify_coupon,tolerance=tolerance)
    if jobs is None or jobs==1:
        rows=list(map(run_coupon,document['coupons']))
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            rows=list(pool.map(run_coupon,document['coupons']))
    for row in rows:
        print(row['id'], 'PASS' if row['pass'] else 'FAIL', row['ratios'], flush=True)
    coupon_seconds = time.monotonic()-start
    exact = exact_checks()
    # Coarse circle approximations are observations; acceptance is at 512.
    coax_mesh_change = abs(exact[-2]['actual_F_per_m']/exact[-1]['actual_F_per_m']-1)
    exact_pass = coax_mesh_change <= MESH_LIMIT and all(r['pass'] for r in exact if r['id'] not in ('coax_128','coax_256'))
    g = document['coupons'][0]['geometry']
    doubled = wire_section(g['width_nm'],g['thickness_nm'],g['height_nm'],2*g['eps_r'])
    controls = {
        'doubled_permittivity': not compare(metrics(doubled)['total_F_per_m'],
                                            rows[0]['expected']['total_F_per_m'],tolerance),
        'wrong_coax_radius_ratio': not compare(exact[-1]['actual_F_per_m'],
                                              exact[-1]['expected_F_per_m']/2,COAX_LIMIT),
    }
    technology = ('tech/stack.json','tech/rules.json')
    sources = ('generators/pex/cap_coupons.json','generators/pex/closed_form.py',
               'generators/pex/field_solver.py','checks/pex/field.py')
    input_sha256 = {p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in sources}
    input_sha256.update({p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() if technology_sha256 is None
                         else technology_sha256[p] for p in technology})
    return {'status':'pass' if all(r['pass'] for r in rows) and exact_pass and all(controls.values()) else 'fail',
            'input_sha256':input_sha256,
            'project_limits':dict(mesh=MESH_LIMIT,domain=DOMAIN_LIMIT,matrix=MATRIX_LIMIT,
                                  exact=EXACT_LIMIT,coax=COAX_LIMIT,closed_form=tolerance),
            'coupons':rows,'exact':exact,'coax_mesh_change':coax_mesh_change,
            'negative_controls':controls,
            'coupon_set_seconds':coupon_seconds,'total_seconds':time.monotonic()-start}


def _run_native(folder):
    from checks.common import command
    from generators.klayout.manifest import executable

    store = str(Path(os.environ.get('ZPDK45_CHECK_SECTION_STORE', folder/'sections')).resolve())
    runner=folder/'run.py'
    runner.write_text('import sys\nfrom pathlib import Path\nsys.path.insert(0,'+repr(str(ROOT))+')\n'
        'from checks.pex.field_native import run\nrun('+repr(str(folder))+', '+repr(store)+')\n')
    command([executable('klayout'),'-b','-r',runner],folder/'native.log',extra_env={'TMPDIR':str(folder)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--proposed-field-oxide-nm',type=float)
    parser.add_argument('--proposed-field-oxide-eps-r',type=float)
    args = parser.parse_args()
    if (args.proposed_field_oxide_nm is None) != (args.proposed_field_oxide_eps_r is None):
        parser.error('both explicit field oxide proposal values are required')
    if args.proposed_field_oxide_nm is not None and any(
            not math.isfinite(v) or v <= 0 for v in
            (args.proposed_field_oxide_nm,args.proposed_field_oxide_eps_r)):
        parser.error('field oxide proposal values must be positive and finite')
    from checks.common import write_json, job_budget
    jobs=min(6,job_budget())
    start = time.monotonic()
    result = dict(name='pex/field',status='could not run',counts={},
                  tool_versions={'python':sys.version.split()[0],
                                 'numpy':np.__version__ if np is not None else 'unavailable',
                                 'scipy':scipy.__version__ if scipy is not None else 'unavailable'})
    code = 2
    try:
        if DEPENDENCY_ERROR:
            raise ImportError('Field solver requires NumPy and SciPy from the pinned environment: '+DEPENDENCY_ERROR)
        from checks.pex.qualification import load_record
        reference=load_record()
        measurements = verify(jobs)
        from checks.pex.coupling import verify as extraction_verify
        live=extraction_verify(jobs)
        measurements['extraction']=live
        from checks.pex.multiwire import verify as observe_multiwire
        multiwire=observe_multiwire(jobs)
        measurements['multiwire']=multiwire
        measurements['qualification_summary']=reference['summary']
        # Native geometry is read by the pinned application; numerical processes
        # use its sibling pinned Python and obey the inherited process budget.
        import tempfile
        args.out.parent.mkdir(parents=True,exist_ok=True)
        folder=Path(tempfile.mkdtemp(prefix='field-native-',dir=args.out.parent.resolve()))
        _run_native(folder)
        analog=json.loads((folder/'analog.json').read_text())
        from checks.pex import post_layout
        post_layout.check_connectivity(folder)
        analog['post_layout']=post_layout.run(folder)
        measurements['analog']=analog
        if not live['passed'] or not multiwire['passed']:measurements['status']='fail'
        if args.proposed_field_oxide_nm is not None:
            measurements['proposed_substrate_sensitivity'] = substrate_sensitivity(
                args.proposed_field_oxide_nm,args.proposed_field_oxide_eps_r)
        write_json(args.out.with_suffix('.measurements.json'),measurements)
        result.update(status=measurements['status'], counts=dict(
            coupons=len(measurements['coupons']),
            failed_coupons=sum(not row['pass'] for row in measurements['coupons']),
            exact_cases=len(measurements['exact']),
            negative_controls=sum(sum(report['negative_controls'].values())
                                  for report in (measurements,live,analog,multiwire)),
            live_arrays=1,live_flanked=1,live_extrapolation=len(live['extrapolation']),
            multiwire_layouts=len(multiwire['layouts']),
            analog_layouts=len(analog['circuits']),reference_flanked=reference['summary']['flanked_cases']))
        code = 0 if result['status'] == 'pass' else 1
        if code:
            result['error'] = 'Field verification failed; see measurements beside result'
    except (ValueError, ArithmeticError, OSError, ImportError, RuntimeError, NativeHang) as error:
        result['error'] = str(error)
    result['wall_seconds'] = time.monotonic()-start
    write_json(args.out,result)
    print(result['status'],f"{result['wall_seconds']:.3f} seconds",flush=True)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
