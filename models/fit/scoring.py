# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Target-driven residuals. Missing, invalid or nonfinite measurements fail."""
import hashlib
import math
from numbers import Real

from tools.strict_io import parse_strict_json

from .config import ROOT, DETERMINED_ROWS


MEASUREMENT_ERROR_RESIDUAL = 100.0
RESIDUAL_DEFINITION = {
    'id':'fixed-inputs-unit-tolerance-v2',
    'two_sided':'linear midpoint/half-width; positive bands hi/lo>=2 use log midpoint/half-log-width with tangent below lo',
    'bound':'zero inside [0,max]; L-04 log10(x/max) above max, one unit per decade; L-05 (x-max)/abs(max); below zero x/abs(max)',
    'derived':'max(0,lo-x)/abs(row offset in V)',
    'fixed':'G-01 and G-03 scored for verdict only, omitted from objective',
    'weight':1,'measurement_error':MEASUREMENT_ERROR_RESIDUAL,
    'physical':'continuous violation margin divided by own limit; temperature sign uses own target-row tolerance',
    'acceptance':'unchanged interval and assess PASS comparisons',
}


def targets(polarity):
    path = ROOT / 'models/targets' / ('nmos.json' if polarity == 'n' else 'pmos.json')
    return [r for r in parse_strict_json(path.read_bytes(), path.name) if r['stage'] == 'B2']


def target_blob(polarity):
    data = (ROOT / 'models/targets' / ('nmos.json' if polarity == 'n' else 'pmos.json')).read_bytes()
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def _finite_float(value):
    if isinstance(value, bool) or type(value).__name__ == 'bool_' or not isinstance(value, Real):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def interval(row, measurements):
    v, t = row['value'], row['tolerance']
    c, k = v.get('centre'), t['kind']
    if k == 'order':
        return v['min'], v['max']
    if k == 'bound':
        return 0, v['max']
    if k == 'derived' and 'reference' in t:
        reference_id = row['id'].split('-')[0] + '-L-01'
        value = measurements.get(reference_id)
        reference = _finite_float(value) if isinstance(value, (int, float)) else None
        if reference is None:
            raise ValueError(f'invalid reference measurement: {reference_id}')
        return reference - 0.015, math.inf
    if t.get('exact'):
        return c, c
    if k == 'abs':
        d = t['amount'] * (0.001 if t.get('unit') == 'mV' and row['unit'] == 'V' else 1)
        return c - d, c + d
    if k == 'rel':
        return c * (1 - t['amount']/100), c * (1 + t['amount']/100)
    if k == 'asym':
        return c*(1-t['minus']/100), c*(1+t['plus']/100)
    if k in ('factor', 'decade'):
        factor = t.get('factor', 10**t.get('amount', 0))
        return c/factor, min(c*factor, v.get('ceiling', math.inf))
    raise ValueError('Unsupported tolerance: ' + row['id'])


def numeric_residual(value, lo, hi):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
        raise ValueError('nonfinite measurement')
    if lo == hi:
        return (value-lo)/max(abs(lo)*0.01, 1e-15)
    if lo > 0 and math.isfinite(hi) and hi/lo >= 2:
        scale = math.log(hi/lo)/2
        # The log residual is -1 at lo, with derivative 1/(lo*scale).
        # Its tangent extends to every x<lo, including zero/negative finite
        # measurements, with the same value and derivative at the join.
        # Acceptance below is still the original interval comparison.
        if value < lo:
            return -1 + (value/lo - 1)/scale
        return math.log(value/math.sqrt(lo*hi))/scale
    if math.isinf(hi):
        return max(0, lo-value)/max(abs(lo)*0.1, 1e-12)
    return (value-(lo+hi)/2)/max((hi-lo)/2, 1e-15)


def gate_annotation(points=None):
    """Diagnostic only: gate current is never subtracted or used to change verdicts."""
    if isinstance(points,dict) and points.get('status')=='NOT_APPLICABLE':return points
    if isinstance(points,dict):points=[points]
    samples=[]
    for point in points or []:
        item=dict(point);gate=abs(float(item['Ig_A']));current=abs(float(item['I_A']))
        item['Ig_A'],item['I_A']=gate,current
        item['ratio']=gate/current if current>0 else None
        item['flagged']=gate>0.01*current
        samples.append(item)
    flagged=any(point['flagged'] for point in samples)
    worst=max(samples,key=lambda p:math.inf if p['ratio'] is None and p['Ig_A']>0 else (p['ratio'] or 0),default=None)
    return {'status':'FLAGGED' if flagged else ('CLEAR' if any(p['I_A']>0 for p in samples) else 'UNDEFINED') if samples else 'NOT_RECORDED',
            'max_ratio':worst['ratio'] if worst else None,'worst_index':samples.index(worst) if worst else None,'points':samples}


def gate_cause(annotation):
    if annotation.get('status')!='FLAGGED':return ''
    point=annotation['points'][annotation['worst_index']];ratio=point['ratio']
    if ratio is None:return 'FLAGGED: Ig='+format(point['Ig_A'],'.9g')+' A with zero current denominator'
    return f'FLAGGED: Ig/I={ratio:.9g} exceeds 1% by {ratio-0.01:.9g}; Ig={point["Ig_A"]:.9g} A, I={point["I_A"]:.9g} A'


def bound_cause(value, lo, hi, label='value'):
    if value<lo:return f'{label}={value:.9g} below lower bound {lo:.9g} by {lo-value:.9g}'
    if value>hi:return f'{label}={value:.9g} above upper bound {hi:.9g} by {value-hi:.9g}'
    return ''


def assess(row, measurements, errors=None, gate_points=None):
    identifier = row['id']
    result = {'id': identifier, 'target': row['value']['text'],
              'tolerance': row['tolerance']['text'], 'unit': row['unit'],
              'value': measurements.get(identifier), 'verdict': 'FAIL'}
    try:
        value = measurements[identifier]
        if row['tolerance'].get('components'):
            c, t = row['value'], row['tolerance']['components']
            lo, hi = c['centre']/t['S_fb']['factor'], c['centre']*t['S_fb']['factor']
            ol, oh = c['omega']*(1-t['Ω']['amount']/100), c['omega']*(1+t['Ω']['amount']/100)
            residuals = [numeric_residual(value['S_fb'], lo, hi), numeric_residual(value['omega'], ol, oh)]
            passed = lo <= value['S_fb'] <= hi and ol <= value['omega'] <= oh
            cause='; '.join(c for c in [bound_cause(value['S_fb'],lo,hi,'S_fb'),bound_cause(value['omega'],ol,oh,'Omega')] if c)
            finite = all(math.isfinite(value[k]) for k in ('S_fb', 'omega'))
        else:
            lo, hi = interval(row, measurements)
            residuals = [row_residual(row, value, measurements)]
            passed = lo <= value <= hi
            cause=bound_cause(value,lo,hi,row['unit'])
            if row['tolerance'].get('exact'):
                passed = residuals[0] == 0.0
            elif row['tolerance'].get('sign_mandatory'):
                passed = passed and value*row['value']['centre'] > 0
            finite = math.isfinite(value)
        if not finite:
            raise ValueError('nonfinite measurement')
        result.update(verdict='PASS' if passed else 'FAIL', residuals=residuals,
                      cause='' if passed else cause or 'mandatory sign/exact-input condition failed')
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        result.update(residuals=[MEASUREMENT_ERROR_RESIDUAL, MEASUREMENT_ERROR_RESIDUAL] if row['tolerance'].get('components') else [MEASUREMENT_ERROR_RESIDUAL],
                      cause='measurement error: ' + (errors or {}).get(identifier, str(exc)))
    result['gate']=gate_annotation(gate_points)
    flag=gate_cause(result['gate'])
    if flag:result['cause']='; '.join(c for c in [result['cause'],flag] if c)
    return result


def assess_all(polarity, measurements, errors=None, gate_points=None):
    return [assess(row, measurements, errors,(gate_points or {}).get(row['id'])) for row in targets(polarity)]


def row_residual(row, value, measurements):
    lo,hi=interval(row,measurements)
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
        raise ValueError('nonfinite measurement')
    kind=row['tolerance']['kind']
    if row['tolerance'].get('exact'):
        accepted = math.isclose(value, lo, rel_tol=2e-12, abs_tol=0)
        if row['tolerance'].get('sign_mandatory'):
            accepted = accepted and value * lo > 0
        return 0.0 if accepted else MEASUREMENT_ERROR_RESIDUAL
    if kind=='bound':
        if value<0:return value/abs(hi)
        if value<=hi:return 0.0
        return math.log10(value/hi) if row['id'].endswith('-L-04') else (value-hi)/abs(hi)
    if kind=='derived':
        scale=abs(row['value']['offset'])*(0.001 if row['value']['offset_unit']=='mV' else 1)
        return max(0,lo-value)/scale
    return numeric_residual(value,lo,hi)


def objective_residuals(result):
    return [r for row in result['rows'] if row['id'] not in DETERMINED_ROWS for r in row['residuals']]


def residual_audit(polarity, measurements=None):
    measurements=measurements or {polarity.upper()+'-L-01':next(r['value']['centre'] for r in targets(polarity) if r['id']==polarity.upper()+'-L-01')}
    output=[]
    for row in targets(polarity):
        components=row['tolerance'].get('components')
        entries=[]
        if components:
            c=row['value']; t=components
            entries=[('S_fb',c['centre']/t['S_fb']['factor'],c['centre']*t['S_fb']['factor']),
                     ('omega',c['omega']*(1-t['Ω']['amount']/100),c['omega']*(1+t['Ω']['amount']/100))]
        else: entries=[('',*interval(row,measurements))]
        for component,lo,hi in entries:
            kind=row['tolerance']['kind']; included=row['id'] not in DETERMINED_ROWS
            form='linear';scale=(hi-lo)/2;origin='own acceptance half-width'
            if lo>0 and math.isfinite(hi) and hi/lo>=2:form='log-band+tangent';scale=math.log(hi/lo)/2;origin='own log acceptance half-width'
            if kind=='bound':form='log10 upper hinge' if row['id'].endswith('-L-04') else 'linear upper hinge';scale=1 if form.startswith('log10') else abs(hi);origin='own bound; one decade convention' if scale==1 else 'own bound magnitude'
            if kind=='derived':form='lower hinge';scale=abs(row['value']['offset'])*0.001;origin='own 15 mV offset'
            if not included:form='fixed relation; verdict only';scale=None;origin='G-01 fixed inputs'
            f=(lambda x:numeric_residual(x,lo,hi)) if component else (lambda x:row_residual(row,x,measurements))
            output.append({'id':row['id'],'component':component,'kind':kind,'interval':[lo,hi],
                           'form':form,'scale':scale,'origin':origin,'edges':[f(lo),f(hi) if math.isfinite(hi) else None],
                           'weight':1,'objective':included})
    return output


def physical_residual(name, check, polarity):
    if check.get('verdict')=='PASS':return 0.0
    def upper(key,limit):
        value = _finite_float(check.get(key))
        limit = _finite_float(limit)
        if value is None or limit is None or limit <= 0:
            return MEASUREMENT_ERROR_RESIDUAL
        return max(0,(value-limit)/abs(limit))
    if name=='GATE-1':return upper('maximum_ceiling_ratio',1)
    if name.startswith('gm-over-Is'):return upper('maximum_per_V',1.602176634e-19/(1.380649e-23*300.15))
    if name.startswith('derivative-continuity'):return upper('maximum_relative_refinement_error',0.01)
    if name.startswith('source-drain-zero'):return upper('maximum_difference_A',check.get('ceiling_A',1e-15))
    if name.startswith('OFF-1'):return upper('excess_nA',check.get('ceiling_nA',0.52 if polarity=='n' else 0.16))
    if name=='injection-velocity':return upper('value_cm_s',check.get('ceiling_cm_s',1.6e7 if polarity=='n' else 1e7))
    if name.startswith('temperature-sign'):
        rowid=polarity.upper()+('-S-07' if name.endswith('-S') else '-L-09')
        scale=next(r['tolerance']['amount'] for r in targets(polarity) if r['id']==rowid)
        value = _finite_float(check.get('slope_mV_K'))
        return max(0,value)/scale if value is not None else MEASUREMENT_ERROR_RESIDUAL
    if name.startswith('monotonic'):
        try:
            values = [_finite_float(check[key]) for key in (
                'minimum_dIs_dVg_step_A', 'minimum_dIs_dVd_step_A', 'current_floor_A')]
            if None in values or values[2] <= 0:
                return MEASUREMENT_ERROR_RESIDUAL
            return max(0,-min(values[:2])/values[2]-1)
        except (KeyError,TypeError):return MEASUREMENT_ERROR_RESIDUAL
    return MEASUREMENT_ERROR_RESIDUAL
