# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen physical checks. No simulator operating-point gm/gds are used.

Finite differences: D[i]=(I[i+1]-I[i-1])/(x[i+1]-x[i-1]); at either
endpoint use its adjacent one-sided difference. I=abs(source-terminal
current), x=abs(swept voltage). The same formula defines gm and gds.
Only roundoff (1e-12 of local current/derivative scale) is ignored for sign
checks. No physical tolerance is added. Symmetry uses exactly 1e-6 relative
OR 1e-15 A absolute. Temperature comparisons are strictly ordered.
"""
import math
import re
from pathlib import Path
from .decks import ANALYSES, COLUMNS, STEP, TEMPS

Q = 1.602176634e-19
K = 1.380649e-23
BIAS_TOLERANCE = 1e-10


def read_table(path, op=False):
    lines = Path(path).read_text().splitlines()
    if not lines:
        raise ValueError('empty table')
    header = lines[0].lower().split()
    if len(header) != 9 or header[1:] != list(COLUMNS[1:]):
        raise ValueError('unexpected table header')
    rows = [list(map(float, line.split())) for line in lines[1:] if line.strip()]
    if len(rows) != (1 if op else 501):
        raise ValueError('wrong sample count')
    if any(len(row) != 9 or not all(math.isfinite(v) for v in row) for row in rows):
        raise ValueError('nonfinite or malformed table')
    if not op and header[0] != 'v-sweep':
        raise ValueError('unexpected sweep axis')
    if not op and any(abs(abs(row[0])-i*STEP) > BIAS_TOLERANCE for i, row in enumerate(rows)):
        raise ValueError('wrong sweep grid')
    return rows


def derivative(x, y):
    if len(x) != len(y) or len(x) < 2 or any(b <= a for a, b in zip(x, x[1:])):
        raise ValueError('derivative requires increasing grid')
    return [(y[min(i+1, len(y)-1)]-y[max(i-1, 0)]) /
            (x[min(i+1, len(x)-1)]-x[max(i-1, 0)]) for i in range(len(x))]


def outcome(ok, **metrics):
    return dict(verdict='PASS' if ok else 'FAIL', **metrics)


def monotonic(values):
    drops = [a-b for a, b in zip(values, values[1:])]
    bad = [i for i, drop in enumerate(drops) if drop > 1e-12*max(abs(values[i]), abs(values[i+1]), 1e-300)]
    return outcome(not bad, violations=len(bad), max_drop=max(drops, default=0.0))


def nonnegative(values):
    scale = max(map(abs, values), default=0.0)
    bad = [i for i, value in enumerate(values) if value < -1e-12*scale]
    return outcome(not bad, violations=len(bad), minimum=min(values))


def gm_ratio(current, gm, temp):
    bound = Q/(K*(temp+273.15))
    ratios = [g/i for i, g in zip(current, gm) if i > 0]
    undefined = sum(i <= 0 for i in current)
    return outcome(not undefined and bool(ratios) and max(ratios) <= bound*(1+1e-12),
                   maximum=max(ratios, default=0), bound=bound, undefined_samples=undefined)


def gm_continuity(gm):
    peak = max(map(abs, gm))
    jump = max(abs(a-b) for a, b in zip(gm, gm[1:]))
    return outcome(jump <= 0.05*peak*(1+1e-12), max_adjacent_change=jump, sweep_maximum=peak)


def symmetry(normal, swapped):
    errors = [abs(a-b) for a, b in zip(normal, swapped)]
    bad = [i for i, (a, b, e) in enumerate(zip(normal, swapped, errors))
           if e > 1e-15 and e > 1e-6*max(abs(a), abs(b))]
    return outcome(len(normal) == len(swapped) and not bad, violations=len(bad),
                   max_absolute_error=max(errors, default=0.0))


def exchange_details(rows):
    """Signed terminal probes and historical half-Ig diagnostic, without causal attribution.

    The half-Ig correlation in an inaccurate default solution does not show
    gate-current partition is the cause. Only abs(Is) enters the criterion.
    """
    misses = []
    for index, row in enumerate(rows):
        sn, dn, gn, ss, ds, gs = row[3:]
        error = abs(abs(sn)-abs(ss))
        bound = max(1e-15, 1e-6*max(abs(sn), abs(ss)))
        if error > bound:
            misses.append(dict(index=index, vds=row[1], vgs=row[2],
                normal_source=sn, normal_drain=dn, normal_gate=gn,
                swapped_source=ss, swapped_drain=ds, swapped_gate=gs,
                absolute_error=error, allowed_error=bound,
                relative_error=error/max(abs(sn), abs(ss)),
                signed_difference=sn-ss, half_gate_difference=(gn-gs)/2,
                gate_removed_difference=(sn+gn/2)-(ss+gs/2)))
    return misses


def accuracy_difference(default, tightened):
    """Compare low-terminal currents at every sample and in both orientations.

    Relative error uses the tightened solution as reference. Separate maxima
    retain their own bias and orientation. Zero reference is explicit.
    """
    if len(default) != len(tightened) or not default:
        raise ValueError('mismatched accuracy comparison')
    observations = []
    for index, (a, b) in enumerate(zip(default, tightened)):
        if a[:3] != b[:3]:
            raise ValueError('mismatched accuracy comparison bias')
        for name, column in (('normal', 3), ('swapped', 6)):
            error = abs(a[column]-b[column])
            relative = error/abs(b[column]) if b[column] else (0 if not error else None)
            observations.append(dict(index=index, vds=a[1], vgs=a[2], orientation=name,
                default_current=a[column], tightened_current=b[column],
                absolute_error=error, relative_error=relative,
                exceeds_allowance=symmetry([a[column]], [b[column]])['verdict'] == 'FAIL'))
    return dict(max_absolute=max(observations, key=lambda v: v['absolute_error']),
                max_relative=max(observations, key=lambda v: float('inf') if v['relative_error'] is None else v['relative_error']),
                exceeds_allowance=any(v['exceeds_allowance'] for v in observations))


def crossing(x, current, gate, target):
    for i in range(1, len(x)):
        if current[i-1] <= target <= current[i] and current[i] > current[i-1]:
            fraction = (target-current[i-1])/(current[i]-current[i-1])
            return dict(vth=x[i-1]+fraction*(x[i]-x[i-1]), source_current=target,
                        gate_current=gate[i-1]+fraction*(gate[i]-gate[i-1]),
                        gate_flag=(gate[i-1]+fraction*(gate[i]-gate[i-1])) > 0.01*target)
    raise ValueError('constant-current Vth not crossed in 0..1 V')


def temperature(rows):
    rows = sorted(rows, key=lambda row: row['point']['temp'])
    temps = [r['point']['temp'] for r in rows]
    if temps != list(TEMPS):
        return dict(verdict='NOT_TESTED', reason='requires all three temperatures')
    if len(set(temps)) != len(temps) or any(not all(k in r.get('extractions', {}) for k in ('vth_lin', 'ioff')) for r in rows):
        return outcome(False, reason='missing extraction or duplicate temperature')
    off = [r['extractions']['ioff']['source_current'] for r in rows]
    vt = [r['extractions']['vth_lin']['vth'] for r in rows]
    return outcome(all(a < b for a, b in zip(off, off[1:])) and all(a > b for a, b in zip(vt, vt[1:])),
                   temperatures=temps, ioff=off, vth_lin=vt)


def convergence(status, log, tables, required=ANALYSES):
    # ngspice may return zero even after a control-command failure.
    errors = re.findall(r'(?im)^.*(?:error|fatal|failed|not converg|no convergence|singular matrix|timestep too small|doanalyses|unknown (?:device|parameter)|no such vector|dc simulation.*aborted).*$', log)
    return outcome(status == 0 and not errors and set(tables) == set(required),
                   exit_status=status, diagnostics=errors, analyses=sorted(tables))


def assess(point, tables, status=0, log=''):
    sign = 1 if point['polarity'] == 'n' else -1
    for label, rows in tables.items():
        if label not in ANALYSES:
            continue
        for i, row in enumerate(rows):
            x = i*STEP
            if label != 'op' and abs(row[0]-sign*x) > BIAS_TOLERANCE:
                log += '\nError: table sweep scale does not match registered analysis '+label
                break
            vd = (0.05 if label == 'vg_005' else 1.0) if label.startswith('vg_') else (1 if label == 'op' else x)
            vg = x if label.startswith('vg_') else (1 if label == 'op' else int(label[3:])/100)
            if abs(row[1]-sign*vd) > BIAS_TOLERANCE or abs(row[2]-sign*vg) > BIAS_TOLERANCE:
                log += '\nError: table bias does not match registered analysis '+label
                break
    checks = {'convergence': convergence(status, log, tables)}
    result = dict(point=point, checks=checks, extractions={}, exchange_misses={})
    if checks['convergence']['verdict'] != 'PASS':
        for name in ('monotonic', 'gds', 'gm_over_id', 'gm_continuity', 'symmetry'):
            checks[name] = dict(verdict='NOT_TESTED', reason='incomplete or invalid simulation')
        return result
    checks.update({name: {} for name in ('monotonic', 'gds', 'gm_over_id', 'gm_continuity', 'symmetry')})
    for label, rows in tables.items():
        misses = exchange_details(rows)
        if misses:
            result['exchange_misses'][label] = misses
        gate_report = {}
        for prefix, source_index, gate_index in (('', 3, 5), ('swapped_', 6, 8)):
            currents = [abs(r[source_index]) for r in rows]
            gates = [abs(r[gate_index]) for r in rows]
            ratios = [g/i if i else (0 if not g else 1e300) for i, g in zip(currents, gates)]
            gate_report.update({prefix+'flagged_samples': sum(r > 0.01 for r in ratios),
                                prefix+'max_gate_ratio': max(ratios), prefix+'max_gate_current': max(gates)})
        result['extractions'][label+'_gate_report'] = dict(samples=len(rows), **gate_report)
        if label == 'op':
            checks['symmetry'][label] = symmetry([abs(rows[0][3])], [abs(rows[0][6])])
            continue
        x = [abs(r[0]) for r in rows]
        current = [abs(r[3]) for r in rows]
        gate = [abs(r[5]) for r in rows]
        normal_drain = [abs(r[4]) for r in rows]
        swapped = [abs(r[6]) for r in rows]
        d = derivative(x, current)
        checks['monotonic'][label] = monotonic(current)
        checks['symmetry'][label] = symmetry(current, swapped)
        if label.startswith('vg_'):
            checks['gm_over_id'][label] = gm_ratio(current, d, point['temp'])
            checks['gm_continuity'][label] = gm_continuity(d)
            try:
                extraction = crossing(x, current, gate, 1e-7*point['w']/point['l'])
                result['extractions']['vth_lin' if label == 'vg_005' else 'vth_sat'] = extraction
            except ValueError as exc:
                result['extractions']['error_'+label] = str(exc)
            if label == 'vg_100':
                result['extractions']['ioff'] = dict(source_current=current[0], drain_current=normal_drain[0],
                    gate_current=gate[0], gate_flag=gate[0] > 0.01*current[0])
        else:
            checks['gds'][label] = nonnegative(d)
    for name in ('monotonic', 'gds', 'gm_over_id', 'gm_continuity', 'symmetry'):
        details = checks[name]
        checks[name] = dict(verdict='PASS' if all(v['verdict'] == 'PASS' for v in details.values()) else 'FAIL', analyses=details)
    checks['temperature'] = dict(verdict='NOT_TESTED', reason='batch comparison pending')
    return result


def attach_temperature(results):
    groups = {}
    for row in results:
        p = row['point']
        groups.setdefault((p['w'], p['l'], p['corner'], p['polarity']), []).append(row)
    for rows in groups.values():
        check = temperature(rows)
        for row in rows:
            row['checks']['temperature'] = check
