# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that extracted coupling is conserved, with the Python standard library only.

Exit 0: digests, geometry, conservation checks, controls and recorded numbers agree with case.json.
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
SPICE_TO_FF = {'f': 1., 'p': 1e3, 'n': 1e6, 'u': 1e9, 'm': 1e12, '': 1e15,
               'k': 1e18, 'meg': 1e21, 'g': 1e24, 't': 1e27}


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


def geometry(text):
    """Width, length and spacing in nm of the two parallel wires of the ASCII geometry file."""
    spec = read_json(text)
    if spec.get('unit') != 'nm' or len(spec.get('rects', ())) != 2:
        raise Refused('the geometry file needs two rectangles in nm')
    low, high = sorted(spec['rects'], key=lambda rect: rect[1])
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for rect in (low, high) for v in rect) \
            or len(low) != 4 or len(high) != 4:
        raise Refused('a rectangle needs four finite numbers')
    # Both wires must be the same straight run: equal width and the same extent along x.
    if low[3] - low[1] != high[3] - high[1] or (low[0], low[2]) != (high[0], high[2]) or high[1] < low[3] or low[2] <= low[0]:
        raise Refused('the two rectangles are not a parallel pair of equal width and equal length')
    return dict(layer=spec['layer'], width_nm=float(low[3] - low[1]), length_nm=float(low[2] - low[0]),
                spacing_nm=float(high[1] - low[3]))


def read_spef(text):
    if not (re.search(r'\*C_UNIT 1 FF', text) and re.search(r'\*R_UNIT 1 OHM', text)):
        raise Refused('the SPEF units are not fF and ohm')
    nets, net, section = {}, None, None
    for words in map(str.split, text.splitlines()):
        if not words:
            continue
        if words[0] == '*D_NET':
            net = nets[words[1]] = dict(total=num(words[2]), ground=0.0, coupling=0.0)
        elif words[0] in ('*CAP', '*RES', '*CONN', '*END'):
            section = words[0]
        elif section == '*CAP' and len(words) == 3:
            net['ground'] += num(words[2])
        elif section == '*CAP' and len(words) == 4:
            net['coupling'] += num(words[3])
        elif section == '*RES' and len(words) == 4:
            num(words[3])  # a resistor is not part of the capacitance sums, but it must still be a finite number
    return nets


def read_spice(text):
    """Sum ground and non-ground capacitance in fF for a SPICE excerpt."""
    _, grounded, _, coupling = parse_spice(text)
    return sum((value for _, _, value in grounded), 0.0), coupling


def parse_spice(text):
    coupling = 0.0
    resistors, grounded, mutual = [], [], []
    seen = set()
    ended = False
    for line in text.splitlines():
        if line.lstrip().startswith('*#'):
            raise Refused('executable ngspice *# command lines are unsupported')
        words = re.split(r';|//|[ \t]\$', line, maxsplit=1)[0].split()
        if not words or words[0].startswith('*'):
            continue
        name = words[0].lower()
        kind = name[0]
        if ended:
            raise Refused('SPICE card after .end')
        if kind == '.':
            if name != '.end' or len(words) != 1:
                raise Refused(f'unsupported SPICE directive {name}')
            ended = True
            continue
        if kind == '+':
            raise Refused('SPICE continuation lines are unsupported')
        if kind not in ('r', 'c'):
            raise Refused(f'unsupported SPICE device {name}')
        if name in seen:
            raise Refused(f'duplicate SPICE device name {name}')
        seen.add(name)
        if len(words) != 4:
            device = 'resistor' if kind == 'r' else 'capacitor'
            raise Refused(f'a SPICE {device} needs two nodes and a value')
        label, n1, n2, token = words
        if any(not re.fullmatch(r'[A-Za-z0-9_]+', node) for node in (n1, n2)):
            raise Refused(f'invalid SPICE node name on {label}')
        n1, n2 = n1.lower(), n2.lower()
        if 'gnd' in (n1, n2):
            raise Refused(f'reserved SPICE ground alias gnd on {label}')
        if kind == 'r':
            num(token)  # a resistor value must be finite even though it does not enter the sums
            resistors.append((n1, n2))
            continue
        match = re.fullmatch(r'([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?)(meg|[fpnumkgt]?)', token.lower())
        if match is None:
            raise Refused(f'unreadable number {token!r}')
        value = num(match[1]) * SPICE_TO_FF[match[2]]
        if not finite(value):
            raise Refused(f'{token!r} is not finite in fF')
        if n1 != n2 and '0' in (n1, n2):
            node = n2 if n1 == '0' else n1
            grounded.append((label, node, value))
        else:
            coupling += value
            mutual.append((label, n1, n2))
    return resistors, grounded, mutual, coupling


def ground_capacitance_by_wire(resistors, grounded, mutual):
    """Find the wires by resistor connectivity and account for each capacitor."""
    neighbors = {}
    for n1, n2 in resistors:
        neighbors.setdefault(n1, set()).add(n2)
        neighbors.setdefault(n2, set()).add(n1)

    wire = {}
    # The SPEF ports A:0 and B:0 are a0 and b0 in the SPICE deck.
    for net, root in (('A', 'a0'), ('B', 'b0')):
        if root not in neighbors or root in wire:
            raise Refused('the SPICE resistor network must form two separate wires')
        wire[root] = net
        pending = [root]
        while pending:
            for node in neighbors[pending.pop()]:
                if node not in wire:
                    wire[node] = net
                    pending.append(node)

    if len(wire) != len(neighbors) or '0' in wire:
        raise Refused('the SPICE resistor network must form two separate wires')
    for name, n1, n2 in mutual:
        if n1 not in wire or n2 not in wire or wire[n1] == wire[n2]:
            raise Refused(f'{name} must connect the two SPICE wires')
    ground = {'A': 0.0, 'B': 0.0}
    for name, node, value in grounded:
        if node not in wire:
            raise Refused(f'{name} must connect a SPICE wire to ground')
        ground[wire[node]] += value
    return ground


def measure(files, scale, add):
    """Coupling and total capacitance of the first wire, with the control's change applied."""
    nets = read_spef(files['coupon.spef'])
    spice = files['rc.spice']
    if not spice.startswith('*'):
        raise Refused('the SPICE deck must start with a * comment title')
    resistors, grounded, mutual, spice_coupling = parse_spice(spice)
    spice_ground = ground_capacitance_by_wire(resistors, grounded, mutual)
    wire = nets['A']
    cc = wire['coupling'] * scale + add
    if not all(map(finite, (cc, wire['ground'], nets['B']['ground'], wire['total'],
                            *spice_ground.values(), spice_coupling))):
        raise Refused('a capacitance sum is not finite')
    ground_gap = max(abs(value - nets[net]['ground']) for net, value in spice_ground.items())
    return dict(cc_fF=cc, total_fF=wire['ground'] + cc, mutual_gap_fF=abs(nets['B']['coupling'] - wire['coupling']),
                net_gap_fF=abs(wire['total'] - wire['ground'] - wire['coupling']),
                spice_gap_fF=abs(spice_coupling * scale + add - cc) + ground_gap)


def judge(got, golden, tolerance):
    # the golden solver values and the tolerance are the yardstick: an infinite or negative one would accept any result.
    if not (all(finite(golden.get(key)) and golden[key] > 0 for key in ('cc_fF', 'total_fF', 'ground_fF'))
            and finite(tolerance) and 0 < tolerance < 1):
        raise Refused('the golden solver values and the tolerance must be finite and positive')
    ok = (abs(got['cc_fF'] - golden['cc_fF']) <= tolerance * golden['cc_fF']
          and abs(got['total_fF'] - golden['total_fF']) <= tolerance * golden['total_fF']
          and max(got['mutual_gap_fF'], got['net_gap_fF'], got['spice_gap_fF']) <= 1e-3)
    return 'PASS' if ok else 'FAIL'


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


# Every scenario and control that a bundle must carry, with the verdict it must reach.
SCENARIOS = {'baseline': 'PASS', 'cc_zero': 'FAIL', 'repair_restore_cc': 'PASS'}
CONTROLS = ('cc_zero', 'repair_restore_cc')
METRICS = ('cc_fF', 'total_fF')


def check(case, files):
    problems = []
    drawn = geometry(files['coupon_geom.json'])
    if drawn != case['geometry']:
        problems.append(f'the drawn geometry {drawn} differs from the case {case["geometry"]}')
    actual = {}
    for name, expected in SCENARIOS.items():
        scenario = case['scenarios'].get(name)
        if scenario is None:
            problems.append(f'{name}: the mandatory scenario is missing')
            continue
        scale, add = scenario['cc_scale'], scenario['cc_add_fF']
        if (name == 'cc_zero' and (scale, add) != (0, 0)) or (name == 'repair_restore_cc' and not (scale == 0 and add > 0)) \
                or (name == 'baseline' and (scale, add) != (1, 0)):
            problems.append(f'{name}: the scenario does not apply its defect or repair')
        got = measure(files, scale, add)
        actual[name] = judge(got, case['golden'], case['tolerance'])
        if actual[name] != expected or scenario['expected'] != expected:
            problems.append(f'{name}: verdict {actual[name]}, required {expected}')
        if sorted(scenario['metrics']) != sorted(METRICS):
            problems.append(f'{name}: the recorded metrics must be {METRICS}')
        for key in METRICS:
            if not (finite(scenario['metrics'].get(key)) and abs(got[key] - scenario['metrics'][key]) <= 1e-6):
                problems.append(f'{name}: {key} is {got[key]:.6f}, recorded {scenario["metrics"].get(key)}')
        print(f'{name}: {actual[name]} (Cc {got["cc_fF"]:.4f} fF, total {got["total_fF"]:.4f} fF, '
              f'solver Cc {case["golden"]["cc_fF"]:.4f} fF)')
    published = case['metrics']
    for key, scenario, field in (('cc_fF', 'baseline', 'cc_fF'), ('total_fF', 'baseline', 'total_fF'),
                                 ('cc_zero_total_fF', 'cc_zero', 'total_fF')):
        recorded = case['scenarios'].get(scenario, {}).get('metrics', {}).get(field)
        if not (finite(published.get(key)) and finite(recorded) and abs(published[key] - recorded) <= 1e-6):
            problems.append(f'the published metric {key} {published.get(key)} differs from scenario {scenario} {recorded}')
    if case['verdict'] != actual.get('baseline'):
        problems.append(f'the case verdict {case["verdict"]} differs from the baseline {actual.get("baseline")}')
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


if __name__ == '__main__':
    sys.exit(main())
