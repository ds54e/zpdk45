# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify a schematic two-bank IO characterization matrix.

Run with two JSON files: `python -m checks.io.pvt_matrix_contract CONTRACT ROWS`.
The contract fixes the kit version, sampled axes, supported and prohibited
operating points, and acceptance bands independently of the measurements.
Operating points contain requested_sections, vddc_v, vddio_v and
temperature_c. All section selectors use lowercase identifiers. Supply
voltages are relative to VSSC and VSSIO, tied at the external fixture.
Only explicitly approved operating points are sampled. If the supported
points omit opposing ss/ff or ff/ss core/thick-oxide selectors, a prohibited
point with one of those pairs must give a nonempty string in its reason field.
Both supply axes and the temperature axis must straddle their nominal values.
The slew axis is input_slew_ns. The output_load_f object maps PAD and Y
to their load axes. Each band identifies a cell, direction, metric and
pin and sets inclusive min and max bounds in the units of the metric.
VOH_V and VOL_V bands use fractions of the local output supply.

Use enumerate_matrix() for the row keys. Each measurement supplies its key,
numeric value, source ('measured'), measured_temperature_c and the complete
set of bench checks (true means passed). The bench supplies the resolved
selectors and actual temperature. The verifier checks their bindings.
"""

import argparse
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, MAX_EMAX, MIN_EMIN
from itertools import product
import json
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()


class ContractError(ValueError):
    """A refusal with a machine-readable status and diagnostic."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code

    def result(self):
        return {'status': self.status, 'error': {'code': self.code, 'message': str(self)}}


class Sections(NamedTuple):
    core: str
    thick_oxide: str
    passive: str


class OperatingPoint(NamedTuple):
    requested_sections: Sections
    vddc_v: Decimal
    vddio_v: Decimal
    temperature_c: Decimal


class PathSpec(NamedTuple):
    cell: str
    direction: str
    input_pin: str
    output_pin: str
    output_rail: str


# The high-bank pads use the core-facing shifter connections of the schematic
# bench. Bidirectional readback is exercised with OE low and PAD driven.
PATHS = (
    PathSpec('IO_UP', 'UP', 'A', 'Y', 'VDDIO'),
    PathSpec('IO_DOWN', 'DOWN', 'A', 'Y', 'VDDC'),
    PathSpec('IO_IN_IO', 'DOWN', 'PAD', 'Y', 'VDDC'),
    PathSpec('IO_OUT_IO', 'UP', 'A', 'PAD', 'VDDIO'),
    PathSpec('IO_BIDIR_IO', 'UP', 'A', 'PAD', 'VDDIO'),
    PathSpec('IO_BIDIR_IO', 'DOWN', 'PAD', 'Y', 'VDDC'),
    PathSpec('IO_BIDIR_IO', 'OE', 'OE', 'PAD', 'VDDIO'),
)
RAILS = ('VDDC', 'VDDIO')
CHECKS = ('terminal_stress', 'rail_contention', 'settling', 'input_acceptance', 'readback')
LEVEL_METRICS = ('VOH_V', 'VOL_V')
RELEASE_METRICS = ('release_delta_V', 'bias_current_max_abs_A')
CURRENT_METRICS = ('static_max_abs_A', 'peak_abs_A')
NOMINAL = OperatingPoint(Sections('tt', 'tt', 'typ'), Decimal('1.0'), Decimal('1.8'), Decimal(27))
POINT_FIELDS = OperatingPoint._fields
AXES = (*POINT_FIELDS[1:], 'input_slew_ns')
LOAD_PINS = ('PAD', 'Y')


class Metric(NamedTuple):
    cell: str
    direction: str
    metric: str
    pin: str


class RowKey(NamedTuple):
    kit_version: str
    point: OperatingPoint
    resolved_sections: Sections
    input_slew_ns: Decimal
    output_load_f: Decimal
    cell: str
    direction: str
    input_pin: str
    bias: str
    metric: str
    pin: str
    polarity: str

    def record(self):
        key = self._asdict()
        point = key.pop('point')
        key['input_slew_ns'] = _record_number(self.input_slew_ns)
        key['output_load_f'] = _record_number(self.output_load_f)
        key['resolved_sections'] = self.resolved_sections._asdict()
        return key | _point_record(point)

    def band_key(self):
        return Metric(self.cell, self.direction, self.metric, self.pin)


class Measurement(NamedTuple):
    key: RowKey
    value: Decimal
    source: str
    measured_temperature_c: Decimal
    checks: dict


def _measurements():
    for path in PATHS:
        biases = ('pull_up', 'pull_down') if path.direction == 'OE' else ('none',)
        for bias, polarity in product(biases, ('rise', 'fall')):
            # OE assertion drives opposite the bias. Release returns to it.
            rising = (polarity == 'rise') != (bias == 'pull_up')
            delay = 'tPLH_ns' if rising else 'tPHL_ns'
            edge = 'rise_ns' if rising else 'fall_ns'
            level = LEVEL_METRICS[0] if rising else LEVEL_METRICS[1]
            metrics = (delay, edge, level)
            if path.direction == 'OE':
                phase = 'enable' if polarity == 'rise' else 'release'
                metrics = tuple(f'{phase}_{name}' for name in (delay, edge)) + (level,)
                if phase == 'release':
                    metrics += RELEASE_METRICS
            for metric in metrics:
                yield path, bias, polarity, metric, path.output_pin
            for rail, metric in product(RAILS, CURRENT_METRICS):
                yield path, bias, polarity, metric, rail


MEASUREMENTS = tuple(_measurements())
BAND_KEYS = frozenset(Metric(path.cell, path.direction, metric, pin)
                      for path, _, _, metric, pin in MEASUREMENTS)
KEY_FIELDS = (set(RowKey._fields) - {'point'}) | set(POINT_FIELDS)
PATH_BY_NAME = MappingProxyType({(path.cell, path.direction): path for path in PATHS})


def _schema(message):
    return ContractError(2, 'schema', message)


def _object(data, fields, label):
    if not isinstance(data, dict) or data.keys() != set(fields):
        raise _schema(f'{label} requires exactly these fields: {", ".join(sorted(fields))}')
    return data


def _list(data, label):
    if not isinstance(data, list):
        raise _schema(f'{label} must be an array')
    return data


def _name(value, label, pattern=r'[A-Za-z_][A-Za-z_0-9]*'):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise _schema(f'{label} must match {pattern}')
    return value


def _number(value, label, *, finite=True):
    if type(value) not in (int, float, Decimal):
        raise _schema(f'{label} must be numeric')
    number = Decimal(str(value)) if type(value) is float else Decimal(value)
    if finite and not number.is_finite():
        raise _schema(f'{label} must be finite')
    return number


def _record_number(value):
    # Keep native numbers in API reports wherever they preserve the decimal.
    if value.as_tuple().exponent == 0:
        return int(value)
    approximate = float(value)
    return approximate if Decimal(str(approximate)) == value else value


def _axis(data, label, minimum, *, count=2):
    axis = tuple(_number(value, label) for value in _list(data, label))
    if len(axis) < count or axis[0] <= minimum or tuple(sorted(set(axis))) != axis:
        raise _schema(f'{label} requires at least {count} increasing samples above {minimum:g}')
    return axis


def _sections(data, label):
    _object(data, Sections._fields, label)
    return Sections(*(_name(data[family], f'{label}.{family}', r'[a-z_][a-z_0-9]*')
                      for family in Sections._fields))


def _point(data, *, finite=True):
    return OperatingPoint(
        _sections(data['requested_sections'], 'requested_sections'),
        *(_number(data[field], field, finite=finite) for field in POINT_FIELDS[1:]),
    )


def _points(data, label, *, allow_reason=False):
    points = {}
    for record in _list(data, label):
        fields = POINT_FIELDS
        reason = None
        if allow_reason and isinstance(record, dict) and 'reason' in record:
            fields = (*POINT_FIELDS, 'reason')
            reason = record['reason']
            if not isinstance(reason, str) or not reason.strip():
                raise _schema(f'{label} reason must be a nonempty string')
        point = _point(_object(record, fields, label))
        if point in points:
            raise _schema(f'{label} contains duplicate operating points')
        points[point] = reason
    return points


def _bands(data):
    bands = {}
    for band in _list(data, 'bands'):
        _object(band, (*Metric._fields, 'min', 'max'), 'band')
        key = Metric(*(_name(band[field], f'band {field}') for field in Metric._fields))
        low, high = (_number(band[field], f'{key} {field}') for field in ('min', 'max'))
        if key in bands or low > high:
            raise _schema(f'{key}: duplicate band or reversed bounds')
        bands[key] = (low, high)
    if bands.keys() != BAND_KEYS:
        missing = sorted(BAND_KEYS - bands.keys())
        extra = sorted(bands.keys() - BAND_KEYS)
        raise _schema(f'bands do not match the measurement inventory. Missing {missing}. Extra {extra}')
    return bands


def _prohibition(point):
    if point.requested_sections.core != 'tt' and point.requested_sections.thick_oxide == 'tt':
        return 'a non-nominal core section cannot be paired with nominal thick oxide'
    return None


def _opposing_sections(point):
    sections = point.requested_sections
    return (sections.core, sections.thick_oxide) in (('ss', 'ff'), ('ff', 'ss'))


@dataclass(frozen=True)
class Matrix:
    kit_version: str
    axes: dict
    loads: dict
    supported: frozenset
    prohibited: dict
    bands: dict

    def keys(self):
        for point in sorted(self.supported):
            for path, bias, polarity, metric, pin in MEASUREMENTS:
                for slew, load in product(self.axes['input_slew_ns'], self.loads[path.output_pin]):
                    yield RowKey(self.kit_version, point, point.requested_sections, slew, load,
                                 path.cell, path.direction, path.input_pin, bias, metric, pin,
                                 polarity)

    def unsupported(self):
        def limits(axis):
            samples = [_record_number(value) for value in axis]
            return {'below': samples[0], 'above': samples[-1], 'supported_samples': samples}

        prohibited = []
        for point, reason in sorted(self.prohibited.items()):
            record = _point_record(point)
            if reason is not None:
                record['reason'] = reason
            prohibited.append(record)

        return {
            **{name: limits(axis) for name, axis in self.axes.items()},
            'output_load_f': {pin: limits(axis) for pin, axis in self.loads.items()},
            'prohibited_operating_points': prohibited,
            'policy': 'Unlisted operating points and conditions between grid samples are prohibited.',
        }


def _point_record(point):
    return {'requested_sections': point.requested_sections._asdict(),
            **{field: _record_number(getattr(point, field)) for field in POINT_FIELDS[1:]}}


def _read_contract(contract):
    _object(contract, ('kit_version', *AXES, 'output_load_f', 'supported', 'prohibited', 'bands'),
            'contract')
    version = _name(contract['kit_version'], 'kit_version', r'[0-9]+(?:\.[0-9]+)+')
    axes = {field: _axis(contract[field], field, minimum, count=count)
            for field, minimum, count in (
                ('vddc_v', 0, 2), ('vddio_v', 0, 2),
                ('temperature_c', Decimal('-273.15'), 3), ('input_slew_ns', 0, 1),
            )}
    if axes['vddc_v'][-1] >= axes['vddio_v'][0]:
        raise _schema('VDDC and VDDIO must have separate, ordered supply envelopes')
    for field in ('vddc_v', 'vddio_v'):
        if not axes[field][0] < getattr(NOMINAL, field) < axes[field][-1]:
            raise _schema(f'{field} needs low and high endpoints around nominal')
    if not axes['temperature_c'][0] < NOMINAL.temperature_c < axes['temperature_c'][-1]:
        raise _schema('temperature_c needs cold and hot endpoints around nominal')
    loads = _object(contract['output_load_f'], LOAD_PINS, 'output_load_f')
    loads = {pin: _axis(loads[pin], f'{pin} output_load_f', 0, count=1) for pin in LOAD_PINS}
    supported = frozenset(_points(contract['supported'], 'supported operating point'))
    prohibited = _points(contract['prohibited'], 'prohibited operating point', allow_reason=True)
    bands = _bands(contract['bands'])
    return Matrix(version, axes, loads, supported, prohibited, bands)


def _check_contract(matrix):
    for point in sorted(matrix.supported):
        reason = _prohibition(point)
        if point in matrix.prohibited or reason:
            raise ContractError(1, 'prohibited', f'{point}: {reason or "explicitly prohibited"}')
    if NOMINAL not in matrix.supported:
        raise ContractError(1, 'completeness', f'missing nominal operating point {NOMINAL}')
    for field in POINT_FIELDS[1:]:
        if {getattr(point, field) for point in matrix.supported} != set(matrix.axes[field]):
            raise ContractError(1, 'completeness', f'supported operating points do not cover {field}')
    if (not any(_opposing_sections(point) for point in matrix.supported)
            and not any(reason and _opposing_sections(point)
                        for point, reason in matrix.prohibited.items())):
        raise ContractError(1, 'completeness',
                            'opposing core/thick-oxide strengths require support '
                            'or a prohibited point with a reason')


def enumerate_matrix(contract):
    """Return every expected measurement key in stable order."""
    matrix = _read_contract(contract)
    _check_contract(matrix)
    return [key.record() for key in matrix.keys()]


def _sample(value, samples, field, code):
    if not value.is_finite():
        raise ContractError(1, code, f'{field} must be finite')
    if value not in samples:
        raise ContractError(1, code, f'{field}={value!r} is outside the supported samples {samples}')


def _read_key(data):
    _object(data, KEY_FIELDS, 'row key')
    point = _point(data, finite=False)
    version = _name(data['kit_version'], 'kit_version', r'[0-9]+(?:\.[0-9]+)+')
    resolved = _sections(data['resolved_sections'], 'resolved_sections')
    slew = _number(data['input_slew_ns'], 'input_slew_ns', finite=False)
    load = _number(data['output_load_f'], 'output_load_f', finite=False)
    names = [_name(data[field], field) for field in RowKey._fields[5:]]
    return RowKey(version, point, resolved, slew, load, *names)


def _check_key(matrix, key):
    point = key.point
    if key.kit_version != matrix.kit_version:
        raise ContractError(1, 'version', f'kit {key.kit_version} does not match {matrix.kit_version}')
    if key.resolved_sections != point.requested_sections:
        raise ContractError(1, 'section',
                            f'requested {point.requested_sections}, resolved {key.resolved_sections}')
    _sample(point.vddc_v, matrix.axes['vddc_v'], 'VDDC (vddc_v)', 'supply')
    _sample(point.vddio_v, matrix.axes['vddio_v'], 'VDDIO (vddio_v)', 'supply')
    _sample(point.temperature_c, matrix.axes['temperature_c'], 'temperature_c', 'envelope')
    if point not in matrix.supported:
        raise ContractError(1, 'prohibited', f'{point}: {_prohibition(point) or "not approved"}')
    path = PATH_BY_NAME.get((key.cell, key.direction))
    if path is None:
        raise ContractError(1, 'prohibited', f'{key.cell} direction {key.direction} not approved')
    _sample(key.input_slew_ns, matrix.axes['input_slew_ns'], 'input_slew_ns', 'envelope')
    _sample(key.output_load_f, matrix.loads[path.output_pin], f'{path.output_pin} output_load_f', 'envelope')
    return path


def _read_row(row):
    _object(row, ('key', 'value', 'source', 'measured_temperature_c', 'checks'), 'measurement')
    key = _read_key(row['key'])
    source = row['source']
    if not isinstance(source, str):
        raise _schema('source must be a string')
    temperature = _number(row['measured_temperature_c'], 'measured_temperature_c', finite=False)
    checks = _object(row['checks'], CHECKS, 'row checks')
    if any(type(value) is not bool for value in checks.values()):
        raise _schema('row checks must be booleans')
    value = _number(row['value'], 'measurement value', finite=False)
    return Measurement(key, value, source, temperature, checks)


def _check_value(row, path, band):
    key = row.key
    if not row.measured_temperature_c.is_finite():
        raise ContractError(1, 'provenance', 'measured_temperature_c must be finite')
    if row.source != 'measured' or row.measured_temperature_c != key.point.temperature_c:
        raise ContractError(1, 'provenance', f'{key}: requires a direct measurement at the requested temperature')
    for name in CHECKS:
        if not row.checks[name]:
            raise ContractError(1, name, f'{key}: {name} check failed')
    if not row.value.is_finite():
        raise ContractError(1, 'measurement', f'{key} value must be finite')
    low, high = band
    if key.metric in LEVEL_METRICS:
        supply = key.point.vddc_v if path.output_rail == 'VDDC' else key.point.vddio_v
        # A product can use as many digits as both operands combined.
        precision = (len(supply.as_tuple().digits)
                     + max(len(bound.as_tuple().digits) for bound in band))
        context = Context(prec=precision, Emax=MAX_EMAX, Emin=MIN_EMIN)
        low, high = (context.multiply(bound, supply) for bound in band)
    if not low <= row.value <= high:
        raise ContractError(1, 'band', f'{key}: {row.value} outside frozen band [{low}, {high}]')


def _verify(matrix, rows):
    expected = set(matrix.keys())
    values = {}
    for row in rows:
        key = row.key
        path = _check_key(matrix, key)
        if key not in expected:
            raise ContractError(1, 'matrix', f'unexpected measurement {key}')
        if key in values:
            raise ContractError(1, 'completeness', f'duplicate measurement {key}')
        _check_value(row, path, matrix.bands[key.band_key()])
        values[key] = row.value
    missing = expected - values.keys()
    if missing:
        raise ContractError(1, 'completeness', f'missing {len(missing)} measurements, first is {min(missing)}')

    # Select maxima only after all required rows pass. Break ties with the
    # first key in lexical order so row order cannot change the report.
    winners = {}
    rail_winners = {}
    for key in sorted(values):
        if key.metric in LEVEL_METRICS + RELEASE_METRICS:
            continue
        group = key.band_key()
        if group not in winners or values[key] > values[winners[group]]:
            winners[group] = key
        if key.metric in CURRENT_METRICS:
            rail_group = key.pin, key.metric
            if rail_group not in rail_winners or values[key] > values[rail_winners[rail_group]]:
                rail_winners[rail_group] = key

    def extrema(groups):
        return [{'key': groups[group].record(), 'value': _record_number(values[groups[group]])}
                for group in sorted(groups)]

    return {
        'status': 0, 'kit_version': matrix.kit_version, 'measurement_count': len(values),
        'supported_operating_points': [_point_record(point) for point in sorted(matrix.supported)],
        'unsupported': matrix.unsupported(),
        'extrema': extrema(winners),
        'rail_current_extrema': extrema(rail_winners),
    }


def verify_matrix(contract, rows):
    """Return status 0 for a complete passing matrix, 1 for mismatches or 2 for bad input.

    Precise decimal inputs can yield Decimal numbers in report fields.
    """
    try:
        matrix = _read_contract(contract)
        measurements = [_read_row(row) for row in _list(rows, 'measurements')]
        _check_contract(matrix)
        return _verify(matrix, measurements)
    except ContractError as error:
        return error.result()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _schema(f'duplicate JSON field {key!r}')
        result[key] = value
    return result


def _json_report(value):
    """Encode report decimals as JSON numbers, keeping all significant digits."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return '{' + ', '.join(f'{json.dumps(key)}: {_json_report(value[key])}'
                               for key in sorted(value)) + '}'
    if isinstance(value, list):
        return '[' + ', '.join(map(_json_report, value)) + ']'
    return json.dumps(value, allow_nan=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('contract', type=Path)
    parser.add_argument('rows', type=Path)
    args = parser.parse_args(argv)
    try:
        contract, rows = (json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object,
                                     parse_float=Decimal, parse_constant=Decimal)
                          for path in (args.contract, args.rows))
        result = verify_matrix(contract, rows)
    except ContractError as error:
        result = error.result()
    except (OSError, ValueError, RecursionError, InvalidOperation) as error:
        result = _schema(str(error)).result()
    print(_json_report(result))
    return result['status']


if __name__ == '__main__':
    raise SystemExit(main())
