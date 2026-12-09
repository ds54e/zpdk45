# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact variance disclosure for independent, equiprobable band endpoints."""
from env.python_requirement import require_python

require_python()

from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256
from itertools import combinations, product
import json
from math import fsum, isfinite
import os
from pathlib import Path
import stat


def finite_number(value):
    try:
        return type(value) in (float, int) and isfinite(value)
    except OverflowError:
        return False


def decode_json(data):
    """Read JSON without discarding conflicting keys or nonzero numbers."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def reject_constant(token):
        raise ValueError(f'Nonfinite JSON number: {token}')

    def parse_float(token):
        value = float(token)
        if not isfinite(value) or (value == 0.0 and Decimal(token) != 0):
            raise ValueError(f'JSON number outside floating-point range: {token}')
        return value

    try:
        return json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant,
                          parse_float=parse_float)
    except (ArithmeticError, RecursionError) as error:
        raise ValueError('JSON value outside supported range') from error


def validate_defaults(percentage):
    """Refuse any undeclared BSIM4 default in the uncertainty budget."""
    if not finite_number(percentage) or percentage != 0.0:
        raise ValueError('undeclared_bsim4_default_pct must be 0.0')


def _tech_profile(name, record):
    if not isinstance(record, dict) or 'parameters' in record or 'schema_version' not in record:
        return record
    if type(record['schema_version']) is not int or record['schema_version'] != 1:
        raise ValueError(f'Unsupported {name} schema version')
    try:
        if name == 'package':
            source = record['profiles']['nominal']
            fields = (('package_r_ohm', 'r_ohm', 1.), ('package_l_h', 'l_nh', 1e-9),
                      ('package_c_f', 'c_pf', 1e-12))
        else:
            source = record['tap_coupling']['pwell']
            fields = (('substrate_r_ohm', 'r_ohm', 1.),)
        low, high = (source['uncertainty'][key] for key in ('min_mult', 'max_mult'))
        if not (finite_number(low) and finite_number(high) and 0 < low < 1 < high):
            raise ValueError(f'{name}: uncertainty multipliers must strictly enclose one')
        bands = {}
        for parameter, field, scale in fields:
            if not finite_number(source[field]):
                raise ValueError(f'{parameter}: expected a finite number')
            nominal = source[field] * scale
            bands[parameter] = dict(low=nominal * low, nominal=nominal, high=nominal * high)
    except (KeyError, TypeError) as error:
        raise ValueError(f'Incomplete {name} assumption profile') from error
    return record | {'parameters': bands}


def load_profile(fallback, *, tech=None, profile=None, source_digests=None):
    """Load project bands with explicit profiles taking precedence.

    A profile contains a 'parameters' mapping and an optional
    'undeclared_bsim4_default_pct'. Bands contain low, nominal and high
    values in the units indicated by the parameter name. Each optional tech
    file replaces the bands it declares in the fallback profile. When supplied,
    source_digests receives the SHA-256 of each technology file used.
    """
    profiles = [fallback]
    if profile is not None:
        profiles = [profile]
    elif tech is not None:
        for name in ('package', 'substrate'):
            path = Path(tech)/f'{name}.json'
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f'{path.name} must be a regular profile file')
                raw = stream.read()
                profiles.append(_tech_profile(name, decode_json(raw.decode('utf-8'))))
                if source_digests is not None:
                    source_digests[name] = sha256(raw).hexdigest()

    parameters = {}
    for entry in profiles:
        if not isinstance(entry, Mapping) or not isinstance(entry.get('parameters'), Mapping):
            raise ValueError('An assumption profile must declare a parameters mapping')
        validate_defaults(entry.get('undeclared_bsim4_default_pct', 0.0))
        for name, band in entry['parameters'].items():
            if not isinstance(name, str) or not name or not isinstance(band, Mapping):
                raise ValueError('Invalid assumption band')
            if band.keys() != {'low', 'nominal', 'high'} or not all(
                    finite_number(value) for value in band.values()):
                raise ValueError(f'{name}: expected finite low, nominal and high values')
            if not 0 < band['low'] < band['nominal'] < band['high']:
                raise ValueError(f'{name}: expected 0 < low < nominal < high')
            parameters[name] = dict(band)
    if not parameters:
        raise ValueError('An assumption profile must declare at least one band')
    return dict(sorted(parameters.items()))


def factorial_points(bands):
    """Yield the signed design point and simulator parameters in sorted band order."""
    names = sorted(bands)
    for signs in product((-1, 1), repeat=len(names)):
        yield signs, {name: bands[name]['low' if sign == -1 else 'high']
                      for name, sign in zip(names, signs, strict=True)}


def variance_contributions(bands, responses, *, undeclared_bsim4_default_pct=0.0):
    """Decompose each live metric's population variance over a full factorial.

    Each nonempty subset contributes the square of its orthogonal factorial
    coefficient. Per-parameter fractions divide an interaction equally among
    its participants. A constant metric has zero variance and zero fractions.
    """
    validate_defaults(undeclared_bsim4_default_pct)
    points = tuple(signs for signs, _ in factorial_points(bands))
    if not bands or responses.keys() != set(points):
        raise ValueError('Expected every endpoint combination exactly once')
    names = sorted(bands)
    metrics = responses[points[0]].keys()
    if not metrics or any(row.keys() != metrics for row in responses.values()):
        raise ValueError('Every endpoint must provide the same metrics')

    disclosure = {}
    for metric in sorted(metrics):
        values = [responses[point][metric] for point in points]
        if not all(map(finite_number, values)):
            raise ValueError(f'{metric}: responses must be finite')
        mean = fsum(values)/len(points)
        centered = [value - mean for value in values]
        effects = {}
        for size in range(1, len(names) + 1):
            for subset in combinations(range(len(names)), size):
                coefficient = fsum(
                    value * (-1)**sum(point[i] == -1 for i in subset)
                    for value, point in zip(centered, points, strict=True)
                )/len(points)
                effects[tuple(names[i] for i in subset)] = coefficient**2
        variance = fsum(effects.values())
        contributions = dict.fromkeys(names, 0.0)
        terms = []
        for subset, effect in effects.items():
            fraction = effect/variance if variance else 0.0
            terms.append({'parameters': list(subset), 'fraction': fraction})
            for name in subset:
                contributions[name] += fraction/len(subset)
        disclosure[metric] = {'mean': mean, 'variance': variance,
                              'fraction_by_parameter': contributions, 'terms': terms}
    return {'distribution': 'independent equiprobable low and high endpoints',
            'interaction_allocation': 'equal share among parameters in each term',
            'undeclared_bsim4_default_pct': 0.0, 'parameters': bands, 'metrics': disclosure}
