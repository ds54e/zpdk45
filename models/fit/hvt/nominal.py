# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure and score the absolute HVT rows in their frozen order and units."""

from decimal import Decimal
import math

from checks.models.hvt import criteria
from models.fit.config import ROOT
from models.fit.measure import Measurements
from models.fit.physical_oxide import oxide_values
from models.fit.scoring import MEASUREMENT_ERROR_RESIDUAL, numeric_residual
from models.fit.spice import MeasurementError

EDGE_ROWS = ('-P-02', '-P-03', '-P-04', '-P-05')
OFF_ROWS = ('-S-04', '-L-04')


def target(polarity, *, root=ROOT):
    name = polarity + 'mos'
    return criteria.load_fit_target(name, criteria.TARGETS / 'hvt' / (name + '.json'), root=root)


def measure(simulator, polarity, parameters, *, defaults=None):
    """Return the 23 row values, including both edges and both off-point traces."""
    if simulator.option != 'hvt':
        raise ValueError('HVT measurement requires an HVT simulator')
    spec = target(polarity)
    bench = Measurements(simulator, polarity, parameters, defaults=defaults)
    if bench.card_values.get('epsrox') != 3.9:
        raise ValueError('G-01: EPSROX must be exactly 3.9')
    bench.geometry()
    bench.values.update(oxide_values(bench.card_values))
    bench.iv(nominal_only=True)
    bench.resistance()
    bench.parasitics()
    source = Measurements(simulator, polarity, parameters, defaults=defaults)
    source.parasitics(exchanged=True)
    for result in (bench, source):
        if result.execution_errors:
            raise MeasurementError(result.execution_errors[0])

    values = {}
    for row in spec['nominal']:
        key = row['id']
        if key.endswith(EDGE_ROWS):
            values[key] = dict(source=source.required_value(key), drain=bench.required_value(key))
        elif key.endswith(OFF_ROWS):
            if key not in bench.off_points:
                raise ValueError(f'{key}: missing off point')
            values[key] = bench.off_points[key]
        else:
            values[key] = bench.required_value(key)
    return values


def _residual(row, value, measurements, *, margin=0):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{row['id']}: missing or nonfinite measurement")
    interval = row['acceptance']
    kind = interval['kind']
    if kind == 'band':
        upper = min(interval['max'], interval.get('ceiling', math.inf))
        lower, centre = interval['min'], interval['centre']
        width = upper - lower
        move_aim = margin > 0 and centre in (lower, upper)
        aim = centre
        if move_aim:
            aim += margin * (width if centre == lower else -width)
        if lower > 0 and upper / lower >= 2:
            # At zero margin, even an edge-centred factor band keeps the
            # original geometric midpoint as its aim.
            residual = numeric_residual(value, lower, upper)
            if move_aim:
                residual -= numeric_residual(aim, lower, upper)
            return residual
        scale = centre - lower if value < centre else upper - centre
        # Access resistance has +0% allowance. Use the finite band width
        # to scale an overshoot; the frozen verdict still rejects any excess.
        return (value - aim) / (scale or width)
    if kind == 'relative_min':
        offset = Decimal(str(interval['offset']))
        minimum = Decimal(str(measurements[interval['reference']])) + offset
        if margin:
            # Reduce the permitted drop from the measured reference.
            minimum -= offset * Decimal(str(margin))
        return float(max(0, minimum - Decimal(str(value))) / abs(offset))
    if kind == 'max':
        bound = interval['max']
        aim = bound * (1 - margin) if margin else bound
        if value <= aim:
            return 0.0
        if row['id'].endswith('-L-04'):
            return math.log10(value / aim)
        # Preserve the original arithmetic order for zero-margin replays.
        return (value - aim) / bound if margin else value / bound - 1
    raise ValueError(f'unsupported nominal criterion {kind}')


def score(polarity, measurements, *, margin=0):
    """Apply frozen verdicts and return a stable least-squares vector in row order.

    The two static oxide rows constrain the card. The other rows use unit
    tolerance residuals around the centre (log scale for factor bands),
    separately for each edge. The margin is a fraction in [0, 1) that moves
    objective aims inward from one-sided bounds and band edge centres at
    the original scales. Bounds contribute only beyond the objective aim.
    Paired comparisons belong to post-fit qualification.
    """
    if type(margin) not in (int, float) or not 0 <= margin < 1:
        raise ValueError('margin must be a fraction in [0, 1)')
    spec = target(polarity)
    failures = criteria.check_nominal(spec, measurements)
    residuals = []
    for row in spec['nominal']:
        key = row['id']
        value = measurements[key]
        if key in ('G-01', 'G-03'):
            if key in failures:
                raise ValueError(f'{key}: HVT physical oxide input differs')
            continue
        if key.endswith(EDGE_ROWS):
            residuals.extend(_residual(row, value[edge], measurements, margin=margin)
                             for edge in ('source', 'drain'))
        elif key.endswith(OFF_ROWS):
            current, floor = abs(value['Is_A']), value['floor_A']
            if current <= floor and row['acceptance']['kind'] == 'band':
                residuals.append(MEASUREMENT_ERROR_RESIDUAL)
            else:
                leakage = max(current, floor) * 1e9 / row['condition']['W_um']
                residuals.append(_residual(row, leakage, measurements, margin=margin))
        elif key.endswith(('-S-05', '-L-05')):
            linear, sat = (Decimal(str(measurements[key[:-2] + number])) for number in ('01', '02'))
            span = row['condition']['abs_Vds_V']
            dibl = float((linear - sat) * 1000 / (Decimal(str(span[1])) - Decimal(str(span[0]))))
            residuals.append(max((_residual(row, v, measurements, margin=margin)
                                  for v in (value, dibl)), key=abs))
        else:
            residuals.append(_residual(row, value, measurements, margin=margin))
    if not all(math.isfinite(value) for value in residuals):
        raise ValueError('nonfinite HVT objective residual')
    return {'failed_rows': failures, 'residuals': residuals}
