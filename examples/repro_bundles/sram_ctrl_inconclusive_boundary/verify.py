# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check an honest INCONCLUSIVE timing verdict with the Python standard library only.

The macro boundary has two conditional read arcs that the constraints cannot tell apart.
Exit 0: digests, verdict, controls and recorded numbers all agree with case.json.
Exit 1: a verdict, a control or a recorded number disagrees.
Exit 2: a file is missing, unreadable or changed.
"""
import hashlib
import json
import math
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
LN2 = 0.693


class Refused(Exception):
    pass


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def reject_constant(name):
    raise ValueError(f'{name} is not a finite number')


def num(token):
    """A finite number from a fixture file: NaN and infinities are refused wherever they stand."""
    try:
        value = float(token)
    except ValueError:
        raise Refused(f'unreadable number {token!r}') from None
    if not math.isfinite(value):
        raise Refused(f'{token!r} is not a finite number')
    return value


def whole(token):
    num(token)  # an integer too large for a float is refused as well
    return int(token)


def read_json(text):
    """Decode JSON with every number finite: NaN, Infinity and an exponent that overflows are refused."""
    return json.loads(text, parse_constant=reject_constant, parse_float=num, parse_int=whole)


def interpolate(xs, ys, x):
    if not xs[0] <= x <= xs[-1]:
        raise Refused('load outside the Liberty table')
    k = max(i for i in range(len(xs) - 1) if xs[i] <= x)
    return ys[k] + (ys[k + 1] - ys[k]) * (x - xs[k]) / (xs[k + 1] - xs[k])


def read_arcs(text, load):
    """Delay of every conditional clock-to-output arc at the given load, in ps."""
    arcs = {}
    for block in re.findall(r'timing \(\) \{(.*?)\n      \}', text, re.S):
        name = re.search(r'when : "(\w+)"', block)
        tables = [[num(x) for x in m.split(',')]
                  for m in re.findall(r'(?:index_1|values) \("([^"]*)"\)', block)]
        if name is None or len(tables) != 2:
            raise Refused('an arc has no condition or table')
        arcs[name[1]] = interpolate(*tables, load)
    return arcs


def read_spef(text):
    section, res, caps = None, [], []
    for words in map(str.split, text.splitlines()):
        if words and words[0] == '*D_NET':
            num(words[2])  # the stated total of every net must be finite
        elif words and words[0] in ('*CAP', '*RES', '*CONN', '*END'):
            section = words[0]
        elif section == '*CAP' and len(words) == 3:
            caps.append(num(words[2]))
        elif section == '*RES' and len(words) == 4:
            res.append(num(words[3]))
    return res, caps


def read_sdc(text):
    period = re.search(r'-period (\S+)', text)
    uncertainty = re.search(r'set_clock_uncertainty (\S+)', text)
    output = re.search(r'set_output_delay (\S+)', text)
    if None in (period, uncertainty, output):
        raise Refused('the constraints lack a period, an uncertainty or an output delay')
    return num(period[1]), num(uncertainty[1]), num(output[1])


def slacks(files, period_add):
    res, caps = read_spef(files['boundary.spef'])
    elmore = sum(r * sum(caps[i:]) for i, r in enumerate(res)) * 1e-3
    period, uncertainty, output = read_sdc(files['boundary.sdc'])
    values = {name: period + period_add - uncertainty - output - delay - LN2 * elmore
              for name, delay in read_arcs(files['macro.lib'], sum(caps)).items()}
    if not all(map(finite, values.values())):
        raise Refused('a slack is not finite')
    return values


def verdict(values):
    """PASS or FAIL only when every arc that the constraints allow gives the same sign."""
    signs = {value >= 0 for value in values.values()}
    return 'INCONCLUSIVE' if len(signs) == 2 else 'PASS' if signs == {True} else 'FAIL'


def load():
    try:
        case = read_json((HERE / 'case.json').read_text())
        files = {}
        for name, digest in case['digests'].items():
            data = (HERE / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise Refused(f'{name} changed')
            files[name] = data.decode()
        return case, files
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        raise Refused(f'unreadable bundle: {error}') from error


# Every scenario that a bundle must carry, with the verdict it must reach.
SCENARIOS = {'macro_boundary': 'INCONCLUSIVE', 'force_pass_without_probe': 'FAIL',
             'repair_period_plus_closing_delta': 'PASS'}
CONTROLS = ('force_pass_without_probe',)
ARCS = ('row_far', 'row_near')


def check(case, files):
    problems = []
    probe = case['next_best_probe']
    for field in ('indistinguishable_candidates', 'levers', 'limit_ids'):
        if not case[field] or not all(isinstance(item, str) and item.strip() for item in case[field]):
            problems.append(f'{field} must be a nonempty list of texts')
    if not probe or not all(probe.get(key) for key in ('probe_id', 'measurement', 'discriminates')):
        problems.append('next_best_probe is incomplete')
    base = slacks(files, 0.0)
    closing = -min(base.values())
    # The probe must separate exactly the arcs that the Liberty fixture leaves open.
    if not probe or sorted(probe.get('discriminates', ())) != sorted(base):
        problems.append(f'the probe discriminates {probe and probe.get("discriminates")}, the arcs are {sorted(base)}')
    actual = {}
    for name, expected in SCENARIOS.items():
        scenario = case['scenarios'].get(name)
        if scenario is None:
            problems.append(f'{name}: the mandatory scenario is missing')
            continue
        add = scenario['period_add_ps']
        if (name == 'force_pass_without_probe' and (scenario.get('claim') != 'PASS' or scenario.get('probe_applied') is not False)) \
                or (name == 'repair_period_plus_closing_delta' and add < closing - 1e-3) \
                or (name == 'macro_boundary' and add != 0):
            problems.append(f'{name}: the scenario does not apply its defect or repair')
        values = slacks(files, add)
        result = verdict(values)
        if name == 'force_pass_without_probe':
            # A claimed pass is accepted only when no allowed arc has a negative slack.
            result = 'FAIL' if min(values.values()) < 0 else 'PASS'
        actual[name] = result
        if result != expected or scenario['expected'] != expected:
            problems.append(f'{name}: verdict {result}, required {expected}')
        if sorted(scenario['metrics']) != sorted(ARCS):
            problems.append(f'{name}: the recorded metrics must name the arcs {ARCS}')
        for key in ARCS:
            if not (finite(scenario['metrics'].get(key)) and abs(values[key] - scenario['metrics'][key]) <= 1e-6):
                problems.append(f'{name}: {key} is {values[key]:.6f}, recorded {scenario["metrics"].get(key)}')
        print(f'{name}: {result} (slack ' + ', '.join(f'{k} {v:.3f} ps' for k, v in values.items()) + ')')
    if case['verdict'] != verdict(base):
        problems.append(f'the case verdict {case["verdict"]} differs from {verdict(base)}')
    published = case['metrics']
    if not (finite(published.get('closing_delta_ps')) and abs(closing - published['closing_delta_ps']) <= 1e-3):
        problems.append('the closing delta differs from the worst slack')
    for arc, value in base.items():
        if not (finite(published.get(f'slack_{arc}_ps')) and abs(value - published[f'slack_{arc}_ps']) <= 1e-3):
            problems.append(f'the published slack of {arc} {published.get(f"slack_{arc}_ps")} differs from {value:.4f}')
    for arc in base:
        if not any(arc in text for text in case['indistinguishable_candidates']):
            problems.append(f'arc {arc} is not listed as a candidate')
    records = {c['control_id']: c for c in case['negative_controls']}
    if len(records) != len(case['negative_controls']) or sorted(records) != sorted(CONTROLS):
        problems.append(f'the negative controls must be exactly {CONTROLS}')
    for name in CONTROLS:
        record = records.get(name, {})
        if name in actual and (record.get('expected'), record.get('observed'), record.get('passed')) != (
                SCENARIOS[name], actual[name], actual[name] == SCENARIOS[name]):
            problems.append(f'{name}: the control record disagrees with its evaluation')
    return problems


def main():
    try:
        problems = check(*load())
    except Refused as error:
        print(f'refused: {error}', file=sys.stderr)
        return 2
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as error:
        problems = [f'the case is malformed: {error!r}']
    for problem in problems:
        print(f'mismatch: {problem}', file=sys.stderr)
    return 1 if problems else 0


sys.exit(main())
