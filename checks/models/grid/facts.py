# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Recorded measurements, independent of the expected physical outcome classes.

Floating measurements compare after rounding to six significant decimal digits
(Python's nearest formatting). Counts and locations compare exactly. This is a
report reproducibility check, not a capacitance acceptance criterion. Ordinary
checks never update the record; --record-facts deliberately replaces it only
after a complete grid with matching physical outcomes and detected controls.
"""
import json
import math
from pathlib import Path
from . import capacitance, decks

PATH = Path(__file__).with_name('measured.json')
DIGITS = 6


def rounded(value):
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('nonfinite report measurement')
        return float(format(value, f'.{DIGITS}g'))
    if isinstance(value, dict):
        return {key: rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [rounded(item) for item in value]
    return value


def report(accuracy, accuracy_points, capacitances, *, planned_points, gate_sweep=None, common_excitation=None):
    summary = dict(planned_points=planned_points, tightened_points=accuracy['compared_points'],
                   exceeds_allowance_points=accuracy_points)
    for name in ('max_absolute', 'max_relative'):
        if name in accuracy:
            row = accuracy[name]
            summary[name] = dict(point=decks.point_id(row['point']),
                                 analysis=row['analysis'], **row[name])
    # Keep all measured biases and orientations as the source for the ranges.
    measurements = []
    for index, row in enumerate(capacitances, start=1):
        point = decks.point_id(row['point'])
        if row.get('frequency_hz') != capacitance.FREQUENCY:
            raise ValueError(f'expected frequency_hz={capacitance.FREQUENCY} for capacitance sample {index} ({point})')
        measurements.append(dict(point=point, gate_magnitude_v=row['gate_magnitude_v'],
                                 drain_normalized_v=row['drain_normalized_v'],
                                 capacitances=row['capacitances']))
    return rounded(dict(schema=1, significant_digits=DIGITS, default_accuracy=summary,
                        capacitance=dict(frequency_hz=capacitance.FREQUENCY, observations=measurements),
                        **(dict(gate_sweep=gate_sweep, common_excitation=common_excitation)
                           if gate_sweep is not None else {})))


def differences(observed, recorded, prefix=''):
    """Identify missing, extra and changed facts, including numerical improvements."""
    if type(observed) is not type(recorded):
        return [prefix or 'record']
    if isinstance(observed, dict):
        keys = set(observed) | set(recorded)
        return [path for key in sorted(keys)
                for path in ([prefix+key] if key not in observed or key not in recorded else
                             differences(observed[key], recorded[key], prefix+key+'.'))]
    if isinstance(observed, list):
        if len(observed) != len(recorded):
            return [prefix+'length']
        return [path for index, (a, b) in enumerate(zip(observed, recorded))
                for path in differences(a, b, prefix+str(index)+'.')]
    return [] if observed == recorded else [prefix.rstrip('.')]


def reconcile(observed, *, record=False, eligible=False, path=PATH):
    """Writing requires both an explicit request and a successful complete run."""
    from checks.common import write_json
    if record:
        if not eligible:
            raise ValueError('cannot record facts from an incomplete or failing grid')
        write_json(path, observed)
    recorded = json.loads(Path(path).read_text())
    return dict(matched=not (changed := differences(observed, recorded)),
                changed=changed, recorded=record)


def capacitance_ranges(record):
    """Ratios for named model terminals in the normal schematic orientation."""
    rows = capacitance_rows(record)
    result = {}
    for polarity in ('n', 'p'):
        selected = [row for row in rows if row['point'].startswith(polarity+'-')
                    and row['drain_normalized_v'] == 0]
        zero = [row['capacitances']['normal'] for row in selected if row['gate_magnitude_v'] == 0]
        on = [row['capacitances']['normal'] for row in selected if row['gate_magnitude_v'] == 1]
        if len(zero) != 5 or len(on) != 5:
            raise ValueError('incomplete capacitance report')
        ratios = dict(gate_source_drain_zero=[v['cgs_f']/v['cgd_f'] for v in zero],
                      body_source_drain_zero=[v['csb_f']/v['cdb_f'] for v in zero],
                      body_drain_source_zero=[v['cdb_f']/v['csb_f'] for v in zero],
                      gate_larger_smaller_on=[max(v['cgd_f'], v['cgs_f'])/min(v['cgd_f'], v['cgs_f']) for v in on],
                      terminal_larger_smaller_on=[v['terminal_larger_smaller_ratio'] for v in on])
        result[polarity] = {name: [min(values), max(values)] for name, values in ratios.items()}
    return result


def capacitance_rows(record):
    section = record['capacitance']
    if section.get('frequency_hz') != capacitance.FREQUENCY:
        raise ValueError(f'expected frequency_hz={capacitance.FREQUENCY} in capacitance report')
    rows = section['observations']
    planned = {(decks.point_id(p), gate, drain) for p in capacitance.points()
               for gate, drain in [(0, 0), (1, 0), *[(1, v) for v in capacitance.REPORT_BIASES]]}
    actual = [(r['point'], r['gate_magnitude_v'], r['drain_normalized_v']) for r in rows]
    if len(actual) != len(planned) or set(actual) != planned:
        raise ValueError('incomplete capacitance report')
    return rows


def near_zero_facts(record):
    """Designer-facing ratios and crossing brackets, derived from recorded probes."""
    rows = capacitance_rows(record)
    result = []
    for point in capacitance.points():
        name = decks.point_id(point)
        by_bias = {r['drain_normalized_v']: r['capacitances']['normal'] for r in rows
                   if r['point'] == name and r['gate_magnitude_v'] == 1}
        zero = by_bias[0]
        crossings = {}
        biases = sorted(v for v in by_bias if v > 0)
        for component, left, right in (('gate', 'cgd_f', 'cgs_f'), ('terminal', 'cdd_f', 'css_f')):
            brackets = [(a, b) for a, b in zip(biases, biases[1:])
                        if (by_bias[a][left]-by_bias[a][right]) *
                           (by_bias[b][left]-by_bias[b][right]) <= 0]
            if not brackets:
                raise ValueError('missing near-zero crossing: '+name+' '+component)
            crossings[component] = brackets[0]
        result.append(dict(point=point, gate_ratio=max(zero['cgd_f'], zero['cgs_f']) /
                           min(zero['cgd_f'], zero['cgs_f']),
                           terminal_ratio=zero['terminal_larger_smaller_ratio'], crossings_v=crossings))
    return result


def gate_sweep_summary(record):
    """Summarize only sampled steps; do not infer continuous monotonicity."""
    from .gate_bias import GATES, validate_sweep
    rows = record['gate_sweep']
    validate_sweep(rows)
    by_point = {decks.point_id(p): {r['gate_magnitude_v']: r for r in rows
                                  if r['point'] == decks.point_id(p)} for p in capacitance.points()}
    intervals = []
    for a, b in zip(GATES, GATES[1:]):
        if (all(values[end][share] > 0 for values in by_point.values()
                for end in (a, b) for share in ('gate_drain_f', 'gate_source_f'))
                and all(values[b][key] > values[a][key] for values in by_point.values()
                        for key in ('gate_ratio', 'terminal_total_ratio'))):
            if intervals and intervals[-1][1] == a:
                intervals[-1][1] = b
            else:
                intervals.append([a, b])
    maxima = {}
    for polarity in 'np':
        row = max((r for r in rows if r['point'].startswith(polarity+'-')),
                  key=lambda r:r['terminal_total_ratio'])
        point = next(p for p in capacitance.points() if decks.point_id(p) == row['point'])
        maxima[polarity] = dict(point=point, gate_magnitude_v=row['gate_magnitude_v'],
                               ratio=row['terminal_total_ratio'])
    return dict(growing_intervals_v=intervals, maxima=maxima,
                opposite_signs=any(r['gate_drain_f']*r['gate_source_f'] < 0 for r in rows))
