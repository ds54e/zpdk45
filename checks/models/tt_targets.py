#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproduce the 56 shipped tt target measurements, including known limits."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
from checks.common import job_budget
from checks.models.live_spice import LiveSimulator
from models.fit.physical_oxide import measure
from models.fit.run import combine_rows, parse_library
from models.fit.measure import Measurements
from models.fit.scoring import assess, targets
from models.fit.shipped import previous_source_values

EXPECTED = Path(__file__).with_suffix('.expected.json')
BUILD = ROOT/'build/models'
FAILURES = {'N-L-05', 'P-L-02', 'P-L-05', 'P-L-06'}
THRESHOLD_ROWS = {'N-S-01', 'N-S-02', 'N-L-01', 'N-L-02',
                  'P-S-01', 'P-S-02', 'P-L-01', 'P-L-02'}
RELATIVE_TOLERANCE = 1e-6
MEASUREMENT_HANG_GUARD_S = 1200
EDGE_ROWS = {p+'-P-0'+str(i) for p in ('N', 'P') for i in range(2, 6)}
FAILED_SOURCE_DIFFERENCE = ': failed source measurement differs'


def measure_both_edges(simulator, polarity, parameters):
    result = measure(simulator, polarity, parameters)
    source = Measurements(simulator, polarity, parameters)
    source.parasitics(exchanged=True)
    result['execution_errors'].extend(source.execution_errors)
    specifications = {r['id']: r for r in targets(polarity)}
    for row in result['rows']:
        if row['id'] in EDGE_ROWS:
            other = assess(specifications[row['id']], source.values, source.errors)
            row['value'] = dict(drain=row['value'], source=other['value'])
            row['source_verdict'] = other['verdict']
            if other['verdict'] != 'PASS':
                row['verdict'] = 'FAIL'
    return result


def close_value(actual, expected):
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(close_value(actual[k], expected[k]) for k in expected))
    if type(actual) not in (int, float) or type(expected) not in (int, float):
        return False
    return (math.isfinite(actual) and math.isfinite(expected)
            and abs(actual-expected) <= RELATIVE_TOLERANCE*abs(expected))


def compare(rows, expected):
    """Missing, duplicate, nonfinite, changed-value and changed-verdict rows fail."""
    errors = []
    actual = {r['id']: r for r in rows}
    reference = {r['id']: r for r in expected['rows']}
    if (len(reference) != 56 or len(expected['rows']) != 56
            or {k for k,r in reference.items() if r['verdict']=='FAIL'} != FAILURES
            or expected['relative_tolerance'] != RELATIVE_TOLERANCE
            or expected['pass_count'] != 52 or expected['fail_count'] != 4):
        raise ValueError('invalid expected target inventory')
    if any(not isinstance(reference.get(key, {}).get('value'), dict)
           or set(reference[key]['value']) != {'drain', 'source'} for key in EDGE_ROWS):
        raise ValueError('expected target inventory must measure both edges')
    if len(rows) != 56 or len(actual) != len(rows) or actual.keys() != reference.keys():
        errors.append('row inventory differs')
    for identifier, before in reference.items():
        after = actual.get(identifier)
        if after is None:
            continue
        if after['verdict'] != before['verdict']:
            errors.append(identifier + ': verdict differs')
        if after.get('unit') != before.get('unit'):
            errors.append(identifier + ': unit differs')
        value = after.get('value')
        if close_value(value, before['value']):
            continue
        errors.append(identifier + ': measured value differs')
        if (identifier in EDGE_ROWS and after['verdict'] == 'FAIL'
                and after.get('source_verdict') == 'FAIL' and isinstance(value, dict)):
            source = value.get('source')
            if (type(source) in (int, float) and math.isfinite(source)
                    and not close_value(source, before['value']['source'])):
                errors.append(identifier + FAILED_SOURCE_DIFFERENCE)
    return errors


def shifted_card(text):
    count = 0
    def shift(match):
        nonlocal count
        count += 1
        return match[1] + format(float(match[2]) + 0.05, '.17g')
    shifted = re.sub(r'(?im)^(\+\s*vth0=)(\S+)', shift, text)
    if count != 2:
        raise ValueError('expected exactly two threshold voltages')
    return shifted


def outcome(result):
    """0 matches/detected control, 1 comparison differences, 2 could not run."""
    if (result.get('execution') != 'RUN' or 'error' in result
            or result.get('verdict') not in ('PASS', 'FAIL')):
        return 2
    if result['negative_control']:
        if result.get('control') == 'previous_source_values':
            differences = result.get('differences', ())
            source_difference = any(
                identifier + FAILED_SOURCE_DIFFERENCE in differences
                for identifier in EDGE_ROWS)
            return 0 if result['verdict'] == 'FAIL' and source_difference else 2
        threshold_difference = any(
            difference == identifier + ': measured value differs'
            for difference in result['differences'] for identifier in THRESHOLD_ROWS)
        return 0 if result['verdict'] == 'FAIL' and threshold_difference else 2
    return 1 if result['verdict'] == 'FAIL' else 0


@contextmanager
def native_runtime(executable, build):
    """Keep native scratch under build without changing later callers' defaults."""
    previous = {key: os.environ.get(key) for key in ('NGSPICE', 'TMPDIR')}
    previous_tempdir = tempfile.tempdir
    try:
        os.environ['NGSPICE'] = str(executable)
        os.environ['TMPDIR'] = str(build)
        tempfile.tempdir = str(build)
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--negative-control', action='store_true', help='shift VTH0 by +50 mV in a build copy; must fail comparison')
    parser.add_argument('--asymmetry-control', action='store_true', help='restore previous source capacitances in a build copy')
    args = parser.parse_args(argv)
    job_budget()
    build = BUILD
    output = build/('tt_targets-asymmetry.json' if args.asymmetry_control else
                   'tt_targets-negative.json' if args.negative_control else 'tt_targets.json')
    result = {'check':'models/tt_targets', 'execution':'NOT_RUN', 'verdict':'ERROR',
              'negative_control':args.negative_control or args.asymmetry_control, 'rows':[]}
    try:
        build.mkdir(parents=True, exist_ok=True)
        prefix = os.environ.get('TOOLS_PREFIX')
        if not prefix:
            raise RuntimeError('TOOLS_PREFIX is not set')
        executable = Path(prefix)/'bin/ngspice'
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise RuntimeError('TOOLS_PREFIX/bin/ngspice is not executable')
        # Evaluation uses NumPy/SciPy, while checker and comparison unit tests do not.
        try:
            import numpy
            import scipy
        except ImportError as exc:
            raise RuntimeError('native evaluation requires numpy and scipy') from exc
        text = (ROOT/'models/lib/zpdk45.lib').read_text()
        if args.asymmetry_control:
            result['control'] = 'previous_source_values'
            text = previous_source_values(text)
            (build/'tt_targets-asymmetric.lib').write_text(text)
        if args.negative_control:
            text = shifted_card(text)
            (build/'tt_targets-shifted.lib').write_text(text)
        vectors = parse_library(text)
        with native_runtime(executable, build):
            simulator = LiveSimulator(time.monotonic()+MEASUREMENT_HANG_GUARD_S,
                                      execution_log=build/'ngspice-executions.jsonl')
            version = simulator.version()
            result['execution'] = 'RUN'
            result['card_sha256'] = hashlib.sha256(text.encode()).hexdigest()
            result['tool_versions'] = {'ngspice':version, 'numpy':numpy.__version__, 'scipy':scipy.__version__}
            measured = {p:measure_both_edges(simulator,p,vectors[p]) for p in ('n','p')}
        execution_errors = [e for v in measured.values() for e in v.get('execution_errors',[])]
        if execution_errors:
            raise RuntimeError('native measurement execution failed; see build logs')
        rows = combine_rows(measured)
        reported_rows = []
        for row in rows:
            reported = {k: row[k] for k in ('id', 'unit', 'value', 'verdict')}
            if args.asymmetry_control and row['id'] in EDGE_ROWS:
                reported['source_verdict'] = row['source_verdict']
            reported_rows.append(reported)
        result['rows'] = reported_rows
        if any(not close_value(r['value'], r['value']) for r in result['rows']):
            raise RuntimeError('native measurement is missing or nonfinite')
        result['pass_count'] = sum(r['verdict']=='PASS' for r in rows)
        result['fail_count'] = sum(r['verdict']=='FAIL' for r in rows)
        result['differences'] = compare(result['rows'], json.loads(EXPECTED.read_text()))
        result['verdict'] = 'FAIL' if result['differences'] else 'PASS'
    except Exception as exc:
        result['verdict'] = 'ERROR'
        result['error'] = str(exc)
    # Nonfinite measurements are rejected before serialization, not accepted as JSON NaN.
    def finite(value):
        if isinstance(value, float) and not math.isfinite(value): return None
        if isinstance(value, dict): return {k:finite(v) for k,v in value.items()}
        if isinstance(value, list): return [finite(v) for v in value]
        return value
    code = outcome(result)
    result['exit_code'] = code
    if result['negative_control']:
        result['negative_control_detected'] = code == 0
    try:
        output.write_text(json.dumps(finite(result), indent=2, allow_nan=False)+'\n')
    except OSError as exc:
        print('ERROR: could not write target check result: ' + str(exc), file=sys.stderr)
        return 2
    print(result['verdict'] + ': ' + str(output.relative_to(ROOT) if output.is_relative_to(ROOT) else output.name))
    if 'error' in result: print(result['error'])
    return code


if __name__ == '__main__':
    raise SystemExit(main())
