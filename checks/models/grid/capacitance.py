# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure terminal capacitances and check exchange at nonzero channel bias.

The project measurement frequency is 1 MHz. Other terminals are AC grounded.
A +1 V AC excitation on d, s or b gives off-diagonal admittance; voltage
source currents oppose currents entering the device, so Cxy=Im(Iprobe_x)/omega.
Both drawn orientations are measured using the guarded typical subcircuits.
"""
from itertools import product
import math
from pathlib import Path
import re
from . import decks

FREQUENCY = 1e6
TERMINALS = ('d', 'g', 's', 'b')
SYMMETRY_RELATIVE = 1e-6
DRAIN_BIASES = (-1, -.1, -.01, .01, .1, 1)
# Project probes for the sign step and the extent of near-zero unequal sharing.
REPORT_BIASES = (-1e-12, 1e-12, .01, .05, .1, .2, .3)
DIFFUSION = dict(ad=1e-12, **{'as': 1e-12}, pd=4e-6, ps=4e-6)


def points():
    result = []
    for polarity in ('n', 'p'):
        parameters = decks.contract(polarity)['parameters']
        axes = [(parameters[key]['min']/1000, parameters[key]['max']/1000) for key in ('W', 'L')]
        geometries = [*product(*axes), (1, .2)]
        result.extend(dict(w=w, l=l, polarity=polarity, corner='tt', temp=27) for w, l in geometries)
    return result


def symmetry_points():
    # Nonzero, equal drawn junctions isolate source/drain parameter equality.
    return points() + [dict(w=1, l=.2, polarity=p, corner='tt', temp=27, direct=True)
                       for p in ('n', 'p')]


def point_id(point):
    return decks.point_id(point) + ('-diffusion' if point.get('direct') else '')


def deck(point, gate, excitation, library, drain=0):
    if excitation not in ('d', 's', 'b', 'g', 'ds') or not math.isfinite(gate) or not 0 <= gate <= 1.1:
        raise ValueError('invalid capacitance bias or excitation')
    # Reuse the validated library selector and contract terminal order.
    selector = decks.deck(point, library).splitlines()[1]
    if point.get('direct'):
        selector = selector.replace('/zpdk45_mc.lib', '/zpdk45.lib')
    device = decks.contract(point['polarity'])
    order = [t['name'].lower() for t in device['terminals']]
    sign = 1 if point['polarity'] == 'n' else -1
    lines = ['* Predictive terminal capacitance measurement', selector, '.temp 27',
             '.options '+decks.TIGHT_OPTIONS]
    for tag in ('n', 's'):
        for terminal in TERMINALS:
            lines.append('V{0}{1} {0}{1} 0 DC {2} AC {3}'.format(
                terminal, tag, sign*gate if terminal == 'g' else sign*drain if terminal == 'd' else 0,
                int(terminal in excitation)))
        pins = {t: t+tag for t in order}
        if tag == 's':
            pins['d'], pins['s'] = pins['s'], pins['d']
        direct = point.get('direct', False)
        geometry = ' '.join(f'{key}={value:g}' for key, value in DIFFUSION.items()) if direct else ''
        lines.append('{}{} {} {}{} w={}u l={}u {}'.format('M' if direct else 'X', tag,
                     ' '.join(pins[t] for t in order), device['spice_model'], '' if direct else '_x',
                     point['w'], point['l'], geometry).rstrip())
    vectors = ' '.join('imag(i(v{}{}))'.format(t, tag) for tag in ('n', 's') for t in TERMINALS)
    return '\n'.join(lines + ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
        'ac lin 1 {0:g} {0:g}'.format(FREQUENCY), 'wrdata ac.dat '+vectors,
        'quit', '.endc', '.end', ''])


def read(path):
    lines = Path(path).read_text().splitlines()
    expected = ['frequency'] + ['imag(i(v{}{}))'.format(t, tag) for tag in ('n', 's') for t in TERMINALS]
    if len(lines) != 2 or lines[0].lower().split() != expected:
        raise ValueError('unexpected AC table')
    values = list(map(float, lines[1].split()))
    if len(values) != 9 or not all(math.isfinite(v) for v in values) or values[0] != FREQUENCY:
        raise ValueError('invalid AC sample')
    return {name: dict(zip(TERMINALS, [v/(2*math.pi*FREQUENCY) for v in values[start:start+4]]))
            for name, start in (('normal', 1), ('swapped', 5))}


def summarize(samples, gate, *, body=False):
    result = {}
    for orientation in ('normal', 'swapped'):
        cgd = samples['d'][orientation]['g']
        cgs = samples['s'][orientation]['g']
        if not cgs:
            raise ValueError('zero gate-source capacitance prevents ratio')
        values = dict(cgd_f=cgd, cgs_f=cgs, gate_drain_source_ratio=cgd/cgs)
        # Diagonal currents oppose current entering the excited terminal.
        cdd = -samples['d'][orientation]['d']
        css = -samples['s'][orientation]['s']
        if min(cdd, css) <= 0:
            raise ValueError('nonpositive terminal total capacitance')
        values.update(cdd_f=cdd, css_f=css, terminal_larger_smaller_ratio=max(cdd, css)/min(cdd, css))
        values.update(cbd_f=samples['d'][orientation]['b'], cbs_f=samples['s'][orientation]['b'])
        if gate == 0 or body:
            cdb = samples['b'][orientation]['d']
            csb = samples['b'][orientation]['s']
            if not csb:
                raise ValueError('zero source-body capacitance prevents ratio')
            values.update(cdb_f=cdb, csb_f=csb, body_drain_source_ratio=cdb/csb)
        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError('nonfinite capacitance measurement')
        result[orientation] = values
    return result


def sample(simulator, directory, library, point, gate, drain=0, *, body=False):
    samples, receipts = {}, {}
    for excitation in (('d', 's', 'b') if gate == 0 or body else ('d', 's')):
        work = directory/excitation
        receipt = simulator.execute(work, deck(point, gate, excitation, library, drain))
        log = (work/'ngspice.log').read_text().lower()
        if receipt['exit_status'] or any(word in log for word in ('error', 'fatal', 'failed', 'singular', 'not converg')):
            raise ValueError('capacitance analysis failed: '+decks.point_id(point))
        samples[excitation] = read(work/'ac.dat')
        receipts[excitation] = receipt
    return dict(point=point, gate_magnitude_v=gate, drain_normalized_v=drain,
                frequency_hz=FREQUENCY, options=decks.TIGHT_OPTIONS,
                capacitances=summarize(samples, gate, body=body), execution=receipts)


def relative_difference(a, b):
    if not all(math.isfinite(v) for v in (a, b)):
        raise ValueError('nonfinite symmetry operand')
    scale = max(abs(a), abs(b))
    return abs(a-b)/scale if scale else 0.


def comparisons(row):
    caps = row['capacitances']
    if set(caps) != {'normal', 'swapped'}:
        raise ValueError('incomplete capacitance orientation coverage')
    if row['drain_normalized_v'] == 0:
        return [(side, caps[side]['cdb_f'], caps[side]['csb_f']) for side in caps]
    return [(key, caps['normal'][key], caps['swapped'][key])
            for key in ('cgd_f', 'cgs_f', 'cdb_f', 'csb_f')]


def symmetry(observations):
    """Require every planned sample; compare circuit nodes, never model pin names."""
    wanted = {(point_id(p), gate, drain) for p in symmetry_points()
              for gate, drain in [(0, 0), *product((0, 1), DRAIN_BIASES)]}
    identities = [(point_id(r['point']), r['gate_magnitude_v'], r['drain_normalized_v'])
                  for r in observations]
    if len(identities) != len(wanted) or set(identities) != wanted:
        raise ValueError('incomplete capacitance symmetry coverage')
    differences = []
    for row in observations:
        for component, a, b in comparisons(row):
            differences.append(dict(point=point_id(row['point']),
                gate_magnitude_v=row['gate_magnitude_v'], drain_normalized_v=row['drain_normalized_v'],
                component=component, relative=relative_difference(a, b)))
    worst = max(differences, key=lambda r: r['relative'])
    return dict(passed=worst['relative'] <= SYMMETRY_RELATIVE,
                relative_tolerance=SYMMETRY_RELATIVE, comparisons=len(differences),
                worst=worst, failures=[r for r in differences if r['relative'] > SYMMETRY_RELATIVE])


def measure_symmetry(simulator, directory, library):
    from checks.common import write_json
    observations = []
    for point in symmetry_points():
        for gate, drain in [(0, 0), *product((0, 1), DRAIN_BIASES)]:
            work = directory/point_id(point)/f'vg{gate}-vd{drain:g}'
            observations.append(sample(simulator, work, library, point, gate, drain, body=True))
    result = symmetry(observations)
    write_json(directory/'measurements.json', dict(observations=observations, criterion=result))
    return result


def previous_values_control(simulator, directory, library):
    from models.fit.shipped import previous_source_values
    control = directory/'lib'
    control.mkdir(parents=True, exist_ok=True)
    (control/'zpdk45_mc.lib').write_text(previous_source_values((library/'zpdk45_mc.lib').read_text()))
    (control/'zpdk45.lib').write_text(previous_source_values((library/'zpdk45.lib').read_text()))
    result = measure_symmetry(simulator, directory/'points', control)
    return not result['passed']


def previous_area_control(simulator, directory, library):
    """Restore only cjs: zero-area wrappers cannot detect this regression."""
    from models.fit.shipped import previous_source_values
    from checks.common import write_json
    text = (library/'zpdk45.lib').read_text()
    old = re.findall(r'(?m)^\+ cjs=\S+', previous_source_values(text))
    replacements = iter(old)
    changed = re.sub(r'(?m)^\+ cjs=\S+', lambda _: next(replacements), text)
    control = directory/'lib'
    control.mkdir(parents=True, exist_ok=True)
    (control/'zpdk45.lib').write_text(changed)
    rows = [sample(simulator, directory/point_id(p)/f'vd{drain:g}', control, p, 0, drain, body=True)
            for p in symmetry_points() if p.get('direct') for drain in (0, .01)]
    failures = {polarity: {label: any(relative_difference(a, b) > SYMMETRY_RELATIVE
                        for r in rows if r['point']['polarity'] == polarity and r['drain_normalized_v'] == drain
                        for _, a, b in comparisons(r))
                 for label, drain in (('zero_bias_junction', 0), ('nonzero_exchange', .01))}
                for polarity in ('n', 'p')}
    write_json(directory/'measurements.json', dict(observations=rows, detected=failures))
    return all(detected for values in failures.values() for detected in values.values())


def measure(simulator, directory, library):
    from checks.common import write_json
    observations = []
    for point in points():
        for gate, drain in [(0, 0), (1, 0), *product((1,), REPORT_BIASES)]:
            observation = sample(simulator, directory/point_id(point)/f'vg{gate}-vd{drain:g}',
                                 library, point, gate, drain, body=True)
            observations.append(observation)
            write_json(directory/'measurements.json', dict(observations=observations))
    return observations
