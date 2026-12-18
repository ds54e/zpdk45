# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check a timing false-optimism case with the Python standard library only.

Exit 0: digests, verdicts, controls and recorded numbers all agree with case.json.
Exit 1: a verdict, a control or a recorded number disagrees.
Exit 2: a file is missing, unreadable or changed.
"""
import hashlib
import json
import math
from pathlib import Path
import re
import sys

if __name__ == '__main__':
    if sys.version_info[:2] < (3, 12):
        found = '.'.join(str(part) for part in sys.version_info[:3])
        sys.stderr.write(f'Python {found} was found; Python 3.12 or later is required; '
                         'select the pinned interpreter with TOOLS_PREFIX.\n')
        raise SystemExit(2)

HERE = Path(__file__).resolve().parent
LN2 = 0.693
SUFFIX = {'f': 1e-15, 'p': 1e-12, 'n': 1e-9, 'k': 1e3, '': 1.0}
TIME_SUFFIX = {**SUFFIX, 'u': 1e-6, 'm': 1e-3, 'meg': 1e6, 'g': 1e9, 't': 1e12}
TRANSIENT_WINDOW = 2e-9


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


def number(token, suffixes=SUFFIX):
    match = re.fullmatch(r'([-+]?[\d.]+(?:e[-+]?\d+)?)([a-z]*)', token.lower())
    if match is None or match[2] not in suffixes:
        raise Refused(f'unreadable number {token!r}')
    return num(match[1]) * suffixes[match[2]]


def liberty_delay(text, load_ff):
    found = [re.search(rf'{key}\s*\(\s*"([^"]*)"', text) for key in ('index_1', 'values')]
    if None in found:
        raise Refused('no delay table in the Liberty file')
    xs, ys = ([num(item) for item in match[1].split(',')] for match in found)
    if len(xs) != len(ys) or not xs[0] <= load_ff <= xs[-1]:
        raise Refused('load outside the Liberty table')
    k = max(i for i in range(len(xs) - 1) if xs[i] <= load_ff)
    return ys[k] + (ys[k + 1] - ys[k]) * (load_ff - xs[k]) / (xs[k + 1] - xs[k])


def read_spef(text):
    if not (re.search(r'\*C_UNIT 1 FF', text) and re.search(r'\*R_UNIT 1 OHM', text)):
        raise Refused('the SPEF units are not fF and ohm')
    section, resistors, caps, stated, total = None, [], {}, None, 0.0
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == '*D_NET':
            stated = num(words[2])
        elif words[0] in ('*CAP', '*RES', '*CONN', '*END'):
            section = words[0]
        elif section == '*CAP' and len(words) in (3, 4):
            caps[words[1]] = caps.get(words[1], 0.0) + num(words[-1])
            total += num(words[-1])
        elif section == '*RES' and len(words) == 4:
            resistors.append((words[1], words[2], num(words[3])))
    if stated is None or abs(stated - total) > 1e-9:
        raise Refused('the SPEF net total disagrees with its capacitors')
    return resistors, caps


def sta_arrival(lib_text, spef_text, r_scale):
    """Liberty delay at the total load plus the Elmore delay of the wire, in ps."""
    resistors, caps = read_spef(spef_text)
    loads = [caps[b] for _, b, _ in resistors]
    elmore = sum(r * r_scale * sum(loads[i:]) for i, (_, _, r) in enumerate(resistors)) * 1e-3
    return liberty_delay(lib_text, sum(caps.values())) + LN2 * elmore


def pulse_timing(waveform):
    match = re.fullmatch(r'pulse\s*\(([^()]*)\)', waveform.strip())
    args = match[1].split() if match else []
    if len(args) != 7:
        raise Refused('the SPICE source needs PULSE(v1 v2 td tr tf pw per)')
    values = tuple(map(number, args))
    if not all(map(math.isfinite, values)):
        raise Refused('SPICE PULSE values must be finite')
    low, high, delay, rise, fall, width, period = values
    if (low, high) != (0.0, 1.0) or delay < 0 or not 0 < rise <= 1e-12 or fall < 0:
        raise Refused('SPICE PULSE must step from 0 to 1 V with nonnegative delay and fall times '
                      'and a rise above 0 and at most 1 ps')
    if width < TRANSIENT_WINDOW or period < rise + width + fall:
        raise Refused('SPICE PULSE must stay high through the solver window and complete before repeating')
    return delay, rise


def transient_window(args):
    if not 2 <= len(args) <= 4 or not all(token.isascii() for token in args):
        raise Refused('the SPICE .tran needs two to four numeric times')
    times = [number(token, TIME_SUFFIX) for token in args]
    if not all(map(math.isfinite, times)):
        raise Refused('SPICE .tran times must be finite')
    tstep, tstop = times[:2]
    tstart = times[2] if len(times) >= 3 else 0.0
    if not 0 <= tstart < tstop or (len(times) == 4 and not 0 < times[3] <= 2e-12):
        raise Refused('the SPICE .tran needs 0 <= tstart < tstop and 0 < tmax <= 2 ps when given')
    if not 0 < tstep <= min(1e-12, tstop):
        raise Refused('the SPICE .tran step must be positive, at most 1 ps and no longer than tstop')
    return tstart, tstop


def spice_arrival(text, r_scale):
    """Time at which the last node of the ladder crosses half the supply, in ps."""
    if not text.startswith('*'):
        raise Refused('the SPICE deck must start with a * comment title')
    start, rise, res, cap = 0.0, 0.0, [], {}
    source_node = meas_node = None
    tran = None
    seen = set()
    ended = False
    for line in text.splitlines():
        if line.lstrip().startswith('*#'):
            raise Refused('executable ngspice *# command lines are unsupported')
        card = re.split(r';|//|[ \t]\$', line, maxsplit=1)[0]
        words = card.split()
        if not words or words[0].startswith('*'):
            continue
        name = words[0].lower()
        kind = name[0]
        if ended:
            raise Refused('SPICE card after .end')
        if kind == '.':
            ended = name == '.end' and len(words) == 1
            if name == '.meas':
                if meas_node is not None:
                    raise Refused('the SPICE deck needs exactly one .meas card')
                match = re.fullmatch(
                    r'\.meas\s+tran\s+[a-z0-9_]+\s+when\s+v\(([a-z0-9_]+)\)\s*=\s*'
                    r'([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?)\s+rise\s*=\s*1',
                    card.strip(), re.IGNORECASE | re.ASCII,
                )
                if match is None:
                    raise Refused('the SPICE .meas must use .meas tran <name> when v(<node>)=<threshold> rise=1')
                if num(match[2]) != 0.5:
                    raise Refused('the SPICE .meas threshold must be 0.5 V')
                meas_node = match[1].lower()
            elif name == '.tran':
                if tran is not None:
                    raise Refused('the SPICE deck needs exactly one .tran card')
                tran = words[1:]
            elif not ended:
                raise Refused(f'unsupported SPICE directive {name}')
            continue
        if kind == '+':
            raise Refused('SPICE continuation lines are unsupported')
        if kind not in ('v', 'r', 'c'):
            raise Refused(f'unsupported SPICE device {name}')
        if name in seen:
            raise Refused(f'duplicate SPICE device name {name}')
        seen.add(name)
        terminals = words[1:3]
        if any(not re.fullmatch(r'[A-Za-z0-9_]+', node) for node in terminals):
            raise Refused(f'invalid SPICE node name on {name}')
        nodes = [node.lower() for node in terminals]
        if 'gnd' in nodes:
            raise Refused(f'reserved SPICE ground alias gnd on {name}')
        if kind == 'v':
            if source_node is not None or len(words) < 4 or nodes[1] != '0' or nodes[0] == '0':
                raise Refused('the ladder needs a single voltage source with a grounded negative terminal')
            source_node = nodes[0]
            start, rise = pulse_timing(card.split(maxsplit=3)[3].lower())
            continue
        if len(words) != 4:
            device = 'resistor' if kind == 'r' else 'capacitor'
            raise Refused(f'a SPICE {device} needs two nodes and a value')
        n1, n2 = nodes
        value = words[3]
        if kind == 'r':
            res.append((n1, n2, number(value) * (1 if name == 'rdrv' else r_scale)))
        else:
            if n1 == n2 or '0' not in (n1, n2):
                raise Refused(f'{name} must connect a ladder node to ground')
            node = n2 if n1 == '0' else n1
            cap[node] = cap.get(node, 0.0) + number(value)
    if meas_node is None:
        raise Refused('the SPICE deck needs exactly one .meas card')
    if tran is None:
        raise Refused('the SPICE deck needs exactly one .tran card')
    tstart, tstop = transient_window(tran)
    if not tstart <= start < tstop:
        raise Refused('the .tran recording window must include the SPICE PULSE start before tstop')
    if not res or res[0][0] != source_node:
        raise Refused('the SPICE source must drive the first ladder resistor')
    previous = source_node
    visited = {source_node}
    for n1, n2, _ in res:
        if n1 != previous or n2 == '0' or n2 in visited:
            raise Refused('the SPICE resistors must form a single ladder with distinct non-ground nodes')
        visited.add(n2)
        previous = n2
    if meas_node != previous:
        raise Refused('the SPICE .meas must target the final ladder node')
    for node in cap:
        if node not in visited:
            raise Refused(f'SPICE capacitor node {node} is outside the ladder')
    g = [1 / r for _, _, r in res]
    c = [cap.get(b, 0.0) for _, b, _ in res]
    n = len(res)
    dt, t, v = 2e-14, 0.0, [0.0] * n
    # Trapezoidal rule on the tridiagonal system, solved by forward elimination.
    diag = [g[i] + (g[i + 1] if i + 1 < n else 0.0) for i in range(n)]
    while t < TRANSIENT_WINDOW:
        rhs = [(c[i] / dt - diag[i] / 2) * v[i] + (g[0] if i == 0 else 0.0) for i in range(n)]
        for i in range(n):
            rhs[i] += (g[i] / 2 * v[i - 1] if i else 0.0) + (g[i + 1] / 2 * v[i + 1] if i + 1 < n else 0.0)
        low = [-g[i] / 2 if i else 0.0 for i in range(n)]
        up = [-g[i + 1] / 2 if i + 1 < n else 0.0 for i in range(n)]
        main = [c[i] / dt + diag[i] / 2 for i in range(n)]
        for i in range(1, n):
            ratio = low[i] / main[i - 1]
            main[i] -= ratio * up[i - 1]
            rhs[i] -= ratio * rhs[i - 1]
        new = [0.0] * n
        for i in range(n - 1, -1, -1):
            new[i] = (rhs[i] - (up[i] * new[i + 1] if i + 1 < n else 0.0)) / main[i]
        t += dt
        if new[-1] >= 0.5 > v[-1]:
            arrival_ps = start * 1e12 + (t - dt + dt * (0.5 - v[-1]) / (new[-1] - v[-1])) * 1e12
            arrival_s = arrival_ps * 1e-12
            # A finite ramp can delay the crossing by up to one rise time.
            if not (tstart <= arrival_s and arrival_s + rise < tstop):
                raise Refused('the .tran recording window must include the first half-supply crossing before tstop')
            return arrival_ps
        v = new
    raise Refused('the ladder never reached half the supply')


def judge(early, late, spice, widen):
    if not all(map(finite, (early, late, spice, widen))):
        raise Refused('an arrival or the widening is not finite')
    low, high = early * (1 - widen), late * (1 + widen)
    return dict(early_ps=early, late_ps=late, spice_ps=spice, t_min_wide_ps=low, t_max_wide_ps=high,
                delta_raw_ps=spice - late, raw_false_optimism=spice > late,
                verdict='PASS' if low <= spice <= high else 'FAIL')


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


def close(a, b):
    return finite(a) and finite(b) and abs(a - b) <= 1e-6 * max(1.0, abs(b))


# Every scenario that a bundle must carry: the verdict it must reach and its (STA, SPICE) resistance scales.
SCENARIOS = {'baseline': ('PASS', 1.0, 1.0), 'wire_r_1p3x': ('FAIL', 1.0, 1.3), 'repair_r_1p3x': ('PASS', 1.3, 1.3)}
CONTROLS = ('wire_r_1p3x', 'repair_r_1p3x')
METRICS = ('delta_raw_ps', 'early_ps', 'late_ps', 'spice_ps', 't_max_wide_ps', 't_min_wide_ps')


def check(case, files):
    problems = []
    if 'BUFX2' not in re.findall(r'MACRO (\w+)', files['path.lef']) or 'cell (BUFX2)' not in files['late.lib']:
        problems.append('the LEF and Liberty cell names differ')
    if not finite(case['widen']) or not 0 < case['widen'] < 1:
        problems.append('the widening must be a finite fraction between 0 and 1')
    actual, evaluated = {}, {}
    for name, (expected, sta_scale, spice_scale) in SCENARIOS.items():
        scenario = case['scenarios'].get(name)
        if scenario is None:
            problems.append(f'{name}: the mandatory scenario is missing')
            continue
        if (scenario['sta_r_scale'], scenario['spice_r_scale']) != (sta_scale, spice_scale):
            problems.append(f'{name}: the resistance scales differ from the required {sta_scale} and {spice_scale}')
        early = sta_arrival(files['early.lib'], files['path.spef'], sta_scale)
        late = sta_arrival(files['late.lib'], files['path.spef'], sta_scale)
        got = judge(early, late, spice_arrival(files['path.spice'], spice_scale), case['widen'])
        actual[name] = got['verdict']
        evaluated[name] = got
        if got['verdict'] != expected or scenario['expected'] != expected:
            problems.append(f'{name}: verdict {got["verdict"]}, required {expected}')
        if sorted(scenario['metrics']) != sorted(METRICS):
            problems.append(f'{name}: the recorded metrics must be {METRICS}')
        for key in METRICS:
            if not close(got[key], scenario['metrics'].get(key, float('inf'))):
                problems.append(f'{name}: {key} is {got[key]:.6f}, recorded {scenario["metrics"].get(key)}')
        print(f'{name}: {got["verdict"]} (spice {got["spice_ps"]:.3f} ps, window '
              f'[{got["t_min_wide_ps"]:.3f}, {got["t_max_wide_ps"]:.3f}] ps)')
    published, repair = case['metrics'], evaluated.get('repair_r_1p3x', {})
    for key, got in (*((key, evaluated.get('baseline', {}).get(key)) for key in METRICS),
                     ('control_spice_ps', evaluated.get('wire_r_1p3x', {}).get('spice_ps')),
                     ('repair_late_ps', repair.get('late_ps'))):
        if not close(got, published.get(key)):
            problems.append(f'the published metric {key} {published.get(key)} differs from the evaluated {got}')
    if not finite(case['ngspice_baseline_ps']) or abs(spice_arrival(files['path.spice'], 1.0) - case['ngspice_baseline_ps']) > 0.01 * case['ngspice_baseline_ps']:
        problems.append('the ladder solver disagrees with the recorded ngspice arrival')
    if case['verdict'] != actual.get('baseline'):
        problems.append(f'the case verdict {case["verdict"]} differs from the baseline {actual.get("baseline")}')
    records = {c['control_id']: c for c in case['negative_controls']}
    if len(records) != len(case['negative_controls']) or sorted(records) != sorted(CONTROLS):
        problems.append(f'the negative controls must be exactly {CONTROLS}')
    for name in CONTROLS:
        record = records.get(name, {})
        if name in actual and (record.get('expected'), record.get('observed'), record.get('passed')) != (
                SCENARIOS[name][0], actual[name], actual[name] == SCENARIOS[name][0]):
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


if __name__ == '__main__':
    sys.exit(main())
