# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate case and receipt records that carry one of four verdicts.

A record is a JSON object. A metric is a finite number or a bounded interval
{"lower": a, "upper": b}. Fields beyond the mandatory ones are allowed, but no
number anywhere in a record may be NaN or infinite. When a negative control
states both its expected and observed result as one of the four verdict words,
in any letter case, it passed exactly when the two words agree.
"""
import math
from pathlib import Path

from env.python_requirement import require_python

require_python()

from tools.strict_io import canonical_json, parse_strict_json


CAPABILITIES = Path(__file__).resolve().parents[1] / 'models/capabilities.json'
VERDICTS = ('PASS', 'FAIL', 'UNSUPPORTED', 'INCONCLUSIVE')
FIELDS = ('schema_version', 'case_id', 'domain', 'verdict', 'summary', 'metrics', 'limit_ids', 'levers',
          'indistinguishable_candidates', 'next_best_probe', 'consumer_gate', 'negative_controls')
PROBE_FIELDS = {'probe_id', 'measurement', 'discriminates'}
CONTROL_FIELDS = {'control_id', 'expected', 'observed', 'passed'}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return type(value) is str and bool(value.strip())


def _texts(value, label):
    _require(type(value) is list and all(map(_text, value)), f'{label}: expected a list of nonempty strings')
    _require(len(set(value)) == len(value), f'{label}: duplicate entry')
    return value


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _metric(value):
    if type(value) is dict:
        return (set(value) == {'lower', 'upper'} and all(map(_number, value.values()))
                and value['lower'] <= value['upper'])
    return _number(value)


def _known_limits(capabilities):
    if capabilities is None:
        capabilities = parse_strict_json(CAPABILITIES.read_bytes(), 'models/capabilities.json')
    limits = capabilities.get('limits') if type(capabilities) is dict else None
    _require(type(limits) is dict, 'capabilities: expected an object with a limits object')
    return limits


def _validate(record, capabilities, label):
    _require(type(record) is dict, f'{label}: expected an object')
    missing = [name for name in FIELDS if name not in record]
    _require(not missing, f'{label}: missing {", ".join(missing)}')
    try:
        # Serialising refuses NaN and infinity at any depth, cycles and foreign types.
        canonical_json(record)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(f'{label}: not a finite JSON value ({error})') from error

    _require(type(record['schema_version']) is int and record['schema_version'] == 1,
             'schema_version: expected the integer 1')
    for name in ('case_id', 'domain', 'summary', 'consumer_gate'):
        _require(_text(record[name]), f'{name}: expected a nonempty string')
    verdict = record['verdict']
    _require(type(verdict) is str and verdict in VERDICTS, f'verdict: expected one of {", ".join(VERDICTS)}')

    metrics = record['metrics']
    _require(type(metrics) is dict, 'metrics: expected an object')
    for name, value in metrics.items():
        _require(_text(name) and _metric(value),
                 f'metrics.{name}: expected a finite number or an interval with lower <= upper')

    unknown = sorted(set(_texts(record['limit_ids'], 'limit_ids')) - _known_limits(capabilities).keys())
    _require(not unknown, f'limit_ids: unknown {", ".join(unknown)}')
    levers = _texts(record['levers'], 'levers')
    _require(levers or verdict == 'PASS', f'levers: required for a {verdict} verdict')
    candidates = _texts(record['indistinguishable_candidates'], 'indistinguishable_candidates')
    _require(candidates or verdict != 'INCONCLUSIVE',
             'indistinguishable_candidates: required for an INCONCLUSIVE verdict')

    probe = record['next_best_probe']
    _require(probe is not None or verdict != 'INCONCLUSIVE',
             'next_best_probe: required for an INCONCLUSIVE verdict')
    if probe is not None:
        _require(type(probe) is dict and set(probe) == PROBE_FIELDS,
                 'next_best_probe: expected probe_id, measurement and discriminates')
        _require(_text(probe['probe_id']) and _text(probe['measurement']),
                 'next_best_probe: probe_id and measurement must be nonempty strings')
        _require(_texts(probe['discriminates'], 'next_best_probe.discriminates'),
                 'next_best_probe.discriminates: expected at least one entry')

    controls = record['negative_controls']
    _require(type(controls) is list, 'negative_controls: expected a list')
    seen = set()
    for control in controls:
        _require(type(control) is dict and set(control) == CONTROL_FIELDS,
                 'negative_controls: expected control_id, expected, observed and passed')
        name = control['control_id']
        _require(_text(name) and name not in seen, 'negative_controls: control_id must be unique and nonempty')
        seen.add(name)
        _require(control['expected'] is not None and control['observed'] is not None,
                 f'negative_controls.{name}: expected and observed must be recorded')
        _require(type(control['passed']) is bool, f'negative_controls.{name}: passed must be true or false')
        words = [value.strip().upper() if type(value) is str else None
                 for value in (control['expected'], control['observed'])]
        if all(word in VERDICTS for word in words):
            _require(control['passed'] == (words[0] == words[1]),
                     f'negative_controls.{name}: passed contradicts expected {words[0]} and observed {words[1]}')
        _require(control['passed'] or verdict != 'PASS',
                 f'negative_controls.{name}: a PASS verdict cannot carry a failed control')
    return record


def validate_receipt(receipt, capabilities=None):
    """Return the receipt, or raise ValueError naming the first violation."""
    return _validate(receipt, capabilities, 'receipt')


def validate_case(case, capabilities=None):
    """Return the case, or raise ValueError naming the first violation."""
    return _validate(case, capabilities, 'case')
