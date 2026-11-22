# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare complete native coupon outcomes with recorded project measurements."""
import math

from generators.pex.rules import compare_coupon


def assess(coupons, observations, expected):
    """Class changes in either direction, missing data and exceptions are errors.

    The analytic tolerance remains the coupon's own frozen tolerance. Recorded
    values also freeze deterministic native results at 1e-9 relative tolerance,
    with zero absolute tolerance, independently of the analytic verdict.
    """
    wanted = {c['id']: c for c in coupons}
    measured = {r['id']: r for r in observations}
    recorded = {r['id']: r for r in expected['coupons']}
    if (len(wanted) != len(coupons) or len(measured) != len(observations)
            or len(recorded) != len(expected['coupons'])
            or set(wanted) != set(measured) or set(wanted) != set(recorded)):
        raise ValueError('Coupon inventory differs')
    errors, families = [], {}
    for name, coupon in wanted.items():
        row, saved = measured[name], recorded[name]
        if row.get('error'):
            errors.append(name + ': native extraction error')
        if coupon['status'] == 'EVALUABLE':
            valid = True
            for item in (row, saved):
                value = item.get('measured')
                if (type(value) not in (float, int) or not math.isfinite(value)
                        or value <= 0):
                    errors.append(name + ': invalid measurement')
                    valid = False
            if valid and not math.isclose(row['measured'], saved['measured'],
                                          rel_tol=1e-9, abs_tol=0):
                errors.append(name + ': recorded measurement changed')
            verdict = compare_coupon(coupon, row.get('measured'), row.get('unit'))['verdict']
            saved_verdict = compare_coupon(coupon, saved.get('measured'), saved.get('unit'))['verdict']
            if saved_verdict != saved['verdict']:
                errors.append(name + ': inconsistent expected outcome')
        else:
            verdict = 'NOT_TESTED'
            if row.get('measured') is not None or saved.get('measured') is not None:
                errors.append(name + ': missing substrate data cannot be measured')
        if (row.get('kind') != coupon['kind'] or saved.get('kind') != coupon['kind']
                or row.get('unit') != coupon['unit'] or saved.get('unit') != coupon['unit']):
            errors.append(name + ': kind or unit differs')
        if row.get('verdict') != verdict or saved['verdict'] != verdict:
            errors.append(name + ': coupon outcome changed')
        family = families.setdefault(coupon['kind'], dict(run=0, passing=0, known_failures=0, not_evaluable=0))
        family['run'] += verdict != 'NOT_TESTED'
        family[{'PASS': 'passing', 'FAIL': 'known_failures', 'NOT_TESTED': 'not_evaluable'}[verdict]] += 1
    return errors, families
