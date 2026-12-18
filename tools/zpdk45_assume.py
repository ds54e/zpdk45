#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure circuit sensitivity across declared assumption and BSIM4 default bands."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from collections.abc import Mapping
from dataclasses import asdict
from math import fsum
from numbers import Real
import os
import re
import subprocess

import numpy as np

from env.check_tools import guarded_run
from models.fit.config import spice_number
from models.fit.holdout_vault import canonical_json, in_optimization, parse_json
from models.fit.v40_pipeline import DefaultDominanceLedger, Sensitivity

BAND_SAMPLES = 5


def _is_name(value):
    return isinstance(value, str) and bool(value.strip())


def _default_inventory(inventory):
    if not isinstance(inventory, Mapping) or not inventory or not all(map(_is_name, inventory)):
        raise ValueError('the default inventory must map evaluated metric names to parameter lists')
    defaults = {}
    for metric, names in inventory.items():
        if (not isinstance(names, (list, tuple)) or not all(map(_is_name, names))
                or len(names) != len(set(names))):
            raise ValueError(f'default inventory for {metric} must list distinct parameter names')
        defaults[metric] = frozenset(names)
    return defaults


def _metric_values(response, metrics):
    if not isinstance(response, Mapping) or response.keys() != set(metrics):
        raise ValueError('circuit evaluator metric names must match the default inventory')
    values = [response[name] for name in metrics]
    if any(isinstance(value, bool) or not isinstance(value, Real) for value in values):
        raise ValueError('circuit metrics must be finite real scalars')
    array = np.asarray(values, dtype=float)
    if not np.isfinite(array).all():
        raise ValueError('circuit metrics must be finite real scalars')
    return array


def analyze_assumptions(nominal, assumptions, defaults, evaluate, *, inventory):
    """Estimate signed peak sensitivity and fractions of one-at-a-time variance.

    The evaluator's inventory maps each metric to the applicable implicit
    BSIM4 defaults for its nominal circuit and model. Keep it with the
    evaluator, independent of the nominal and band maps submitted for audit.
    Supply a nominal value and a default band for every inventoried parameter.
    Give each remaining nominal parameter a declared assumption band.
    The circuit evaluator receives the nominal map with one coordinate
    perturbed. S is the signed peak fractional change relative to the magnitude
    of the nominal circuit metric. Variances use equally spaced samples with
    uniform weight. If every sampled band has zero variance for a metric
    with a nominal offset, include the nominal response once in each band
    for that metric. The fractions omit interactions between parameters.
    """
    for group in (nominal, assumptions, defaults):
        if not isinstance(group, Mapping) or not all(map(_is_name, group)):
            raise ValueError('parameter inventories must map nonempty names to values')
    required = set().union(*_default_inventory(inventory).values())
    if missing := required - nominal.keys():
        raise ValueError(f'missing nominal values for inventoried defaults: {", ".join(sorted(missing))}')
    if missing := required - defaults.keys():
        raise ValueError(f'missing uncertainty bands for inventoried defaults: {", ".join(sorted(missing))}')
    if extra := defaults.keys() - required:
        raise ValueError(f'default bands missing from the evaluator inventory: {", ".join(sorted(extra))}')
    if set(assumptions) & set(defaults) or not nominal:
        raise ValueError('provide distinct assumption and BSIM4 default bands')
    bands = {**assumptions, **defaults}
    if missing := nominal.keys() - bands.keys():
        raise ValueError(f'missing uncertainty bands for {", ".join(sorted(missing))}')
    if extra := bands.keys() - nominal.keys():
        raise ValueError(f'uncertainty bands lack nominal values for {", ".join(sorted(extra))}')
    for parameter, band in bands.items():
        low, high = band
        for value in (low, high, nominal[parameter]):
            spice_number(value)
        if not low < high or not low <= nominal[parameter] <= high:
            raise ValueError(f'invalid uncertainty band for {parameter}')
    metrics = tuple(sorted(inventory))
    base = _metric_values(evaluate(dict(nominal)), metrics)
    if np.any(base == 0):
        raise ValueError('nominal circuit metrics must be finite nonzero scalars')

    parameters = sorted(bands)
    magnitude = np.abs(base)
    sensitivities, variances = [], []
    for parameter in parameters:
        samples = np.array([
            _metric_values(evaluate({**nominal, parameter: float(value)}), metrics)
            for value in np.linspace(*bands[parameter], BAND_SAMPLES)
        ])
        with np.errstate(over='ignore'):
            deltas = samples - base
            changes = deltas / magnitude
            # Opposite-sign finite responses can overflow the subtraction
            # even when the fractional change is representable.
            overflowed = ~np.isfinite(deltas)
            np.divide(samples, magnitude, out=changes, where=overflowed)
            np.subtract(changes, np.sign(base), out=changes, where=overflowed)
        peak = np.argmax(np.abs(changes), axis=0)
        sensitivities.append(changes[peak, np.arange(len(metrics))])
        varying = np.any(samples != samples[0], axis=0)
        variance = np.zeros(len(metrics))
        variance[varying] = changes[:, varying].var(axis=0)
        variances.append(variance)
    sensitivities = np.asarray(sensitivities)
    variances = np.asarray(variances)
    if not np.isfinite(sensitivities).all():
        raise ValueError('nonfinite sensitivity')
    for index in np.flatnonzero(~np.any(variances, axis=0)):
        offsets = sensitivities[:, index]
        scale = np.max(np.abs(offsets))
        if scale:
            # Adding one nominal response gives each squared offset the
            # same variance multiplier, which cancels during normalization.
            variances[:, index] = (offsets / scale) ** 2
    total = [fsum(column) for column in zip(*variances, strict=True)]
    if not np.isfinite(total).all():
        raise ValueError('nonfinite sensitivity variance')
    ledger = DefaultDominanceLedger(tuple(
        Sensitivity(parameter, metric, parameter in assumptions, float(sensitivities[i][j]),
                    float(variances[i][j] / total[j]) if total[j] else 0.0)
        for i, parameter in enumerate(parameters) for j, metric in enumerate(metrics)))
    return ledger


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=('Each evaluator response must contain metrics, inventory and circuit_sha256. '
                'The evaluator supplies the complete inventory of applicable implicit BSIM4 defaults '
                'per metric from its nominal circuit and model, independently of audit input. '
                'The lowercase SHA-256 must cover the nominal netlist, model inputs and metric setup '
                'used for all measurements, including perturbations.'))
    parser.add_argument('--inventory', required=True, type=Path,
                        help='expected JSON mapping metric names to applicable BSIM4 default names')
    parser.add_argument('spec', type=Path,
                        help='JSON with nominal values and a band in assumptions or defaults for each entry')
    parser.add_argument('command', nargs=argparse.REMAINDER,
                        help='evaluator command reading parameter JSON on stdin and emitting response JSON')
    args = parser.parse_args(argv)
    if not args.command:
        parser.error('an evaluator command is required')
    env = dict(os.environ, OMP_THREAD_LIMIT='1')
    if in_optimization():
        env['ZPDK45_OPT_LOOP'] = '1'

    circuit_sha256 = None

    def evaluate(parameters):
        nonlocal circuit_sha256
        run = guarded_run(args.command, operation='circuit evaluator', input=canonical_json(parameters),
                          capture_output=True, check=True, timeout=90, env=env)
        response = parse_json(run.stdout)
        if not isinstance(response, dict) or set(response) != {'metrics', 'inventory', 'circuit_sha256'}:
            raise ValueError('circuit evaluator must return metrics, inventory and circuit_sha256')
        digest = response['circuit_sha256']
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('circuit evaluator must return a lowercase SHA-256 circuit digest')
        if circuit_sha256 is not None and digest != circuit_sha256:
            raise ValueError('evaluator circuit or model changed during the audit')
        if _default_inventory(response['inventory']) != expected_inventory:
            raise ValueError('supplied default inventory does not match the evaluated circuit')
        circuit_sha256 = digest
        return response['metrics']

    try:
        inventory = parse_json(args.inventory.read_bytes())
        expected_inventory = _default_inventory(inventory)
        spec = parse_json(args.spec.read_bytes())
        if not isinstance(spec, dict) or set(spec) != {'nominal', 'assumptions', 'defaults'}:
            raise ValueError('specification must contain nominal, assumptions and defaults objects')
        ledger = analyze_assumptions(spec['nominal'], spec['assumptions'], spec['defaults'], evaluate,
                                     inventory=inventory)
        print(canonical_json({
            'schema_version': 1, 'circuit_sha256': circuit_sha256,
            'undeclared_dominant_count': ledger.undeclared_dominant_count,
            'records': [asdict(record) for record in ledger.records],
        }).decode())
        ledger.enforce()
    except (ValueError, TypeError, OverflowError, RecursionError,
            OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
