# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Zero-drain gate sweep and equal channel currents under common excitation."""
import math
from pathlib import Path

from checks.common import write_json
from . import capacitance as cap, decks

GATES = tuple(i/10 for i in range(12))  # Project descriptive probe grid, volts.
EXCITATIONS = {'gate': 'g', 'body': 'b', 'source and drain together': 'ds'}


def sweep(simulator, directory, library):
    rows = []
    for point in cap.points():
        for gate in GATES:
            row = cap.sample(simulator, directory/cap.point_id(point)/f'vg{gate:g}',
                             library, point, gate)
            values = row['capacitances']['normal']
            # Signed larger/smaller ratio, matching the existing 1 V table.
            # Keep both shares so opposite signs remain visible in the record.
            smaller, larger = sorted((values['cgd_f'], values['cgs_f']))
            rows.append(dict(point=decks.point_id(point), gate_magnitude_v=gate,
                gate_drain_f=values['cgd_f'], gate_source_f=values['cgs_f'],
                gate_ratio=larger/smaller if smaller else math.nan,
                terminal_total_ratio=values['terminal_larger_smaller_ratio']))
    validate_sweep(rows)

    # Change one measured ratio in a copy so no simulator runs are needed.
    for index, row in enumerate(rows):
        if row['gate_ratio'] != 0:
            break
    else:
        raise ValueError('gate sweep has no nonzero gate_ratio for the sign-flip control')
    control = rows.copy()
    control[index] = dict(row, gate_ratio=-row['gate_ratio'])
    try:
        validate_sweep(control)
    except ValueError as exc:
        if not str(exc).startswith('invalid gate_ratio '):
            raise
    else:
        raise ValueError('gate sweep accepted the sign-flipped gate_ratio control')

    write_json(directory/'measurements.json', rows)
    return rows


def validate_sweep(rows):
    wanted = {(decks.point_id(p), g) for p in cap.points() for g in GATES}
    actual = [(r['point'], r['gate_magnitude_v']) for r in rows]
    if len(actual) != len(wanted) or set(actual) != wanted:
        raise ValueError('incomplete gate-voltage sweep')
    for row in rows:
        if not all(math.isfinite(row[k]) for k in
                   ('gate_drain_f', 'gate_source_f', 'terminal_total_ratio')):
            raise ValueError('nonfinite gate-voltage fact')
        smaller, larger = sorted((row['gate_drain_f'], row['gate_source_f']))
        ratio = row['gate_ratio']
        # The JSON rounds each field independently, so check only the ratio's range.
        if smaller == 0:
            valid = False
        elif smaller > 0:
            valid = ratio >= 1
        elif larger > 0:
            valid = ratio < 0
        elif larger == 0:
            valid = ratio == 0
        else:
            valid = 0 < ratio <= 1
        if not valid or not math.isfinite(ratio):
            raise ValueError(f"invalid gate_ratio {ratio} for {row['point']} at "
                             f"{row['gate_magnitude_v']:g} V with shares {smaller:g}, {larger:g}")


def excitation_deck(point, gate, excitation, library):
    text = cap.deck(point, gate, EXCITATIONS[excitation], library)
    original = next(line for line in text.splitlines() if line.startswith('wrdata '))
    vectors = ' '.join(f'{part}(i(v{t}{tag}))' for tag in ('n', 's')
                       for t in ('d', 's') for part in ('real', 'imag'))
    return text.replace(original, 'wrdata ac.dat '+vectors)


def read_currents(path):
    """Complex probe currents in amperes, encoded as [real, imaginary]."""
    lines = Path(path).read_text().splitlines()
    header = ['frequency']+[f'{part}(i(v{t}{tag}))' for tag in ('n', 's')
                           for t in ('d', 's') for part in ('real', 'imag')]
    if len(lines) != 2 or lines[0].lower().split() != header:
        raise ValueError('unexpected channel-current table')
    values = list(map(float, lines[1].split()))
    if len(values) != 9 or values[0] != cap.FREQUENCY or not all(map(math.isfinite, values)):
        raise ValueError('invalid channel-current sample')
    return {side: dict(drain_a=values[i:i+2], source_a=values[i+2:i+4])
            for side, i in (('normal', 1), ('swapped', 5))}


def equal_currents(rows):
    wanted = {(decks.point_id(p), g, ex) for p in cap.points()
              for g in (0, 1) for ex in EXCITATIONS}
    actual = [(r['point'], r['gate_magnitude_v'], r['excitation']) for r in rows]
    if len(actual) != len(wanted) or set(actual) != wanted:
        raise ValueError('incomplete common-excitation coverage')
    differences = []
    for row in rows:
        if set(row['currents']) != {'normal', 'swapped'}:
            raise ValueError('incomplete common-excitation orientations')
        for side, pair in row['currents'].items():
            for v in pair.values():
                if len(v) != 2 or not all(map(math.isfinite, v)):
                    raise ValueError('invalid complex channel current')
            d, s = complex(*pair['drain_a']), complex(*pair['source_a'])
            scale = max(abs(d), abs(s))
            relative = abs(d-s)/scale if scale else 0.
            differences.append(dict(point=row['point'], gate_magnitude_v=row['gate_magnitude_v'],
                                    excitation=row['excitation'], orientation=side, relative=relative))
    return dict(passed=all(r['relative'] <= cap.SYMMETRY_RELATIVE for r in differences),
                relative_tolerance=cap.SYMMETRY_RELATIVE, comparisons=len(differences),
                worst=max(differences, key=lambda r:r['relative']),
                failures=[r for r in differences if r['relative'] > cap.SYMMETRY_RELATIVE])


def measure_excitations(simulator, directory, library):
    rows = []
    for point in cap.points():
        for gate in (0, 1):
            for excitation in EXCITATIONS:
                work = directory/cap.point_id(point)/f'vg{gate}'/EXCITATIONS[excitation]
                receipt = simulator.execute(work, excitation_deck(point, gate, excitation, library))
                log = (work/'ngspice.log').read_text().lower()
                if receipt['exit_status'] or any(w in log for w in ('error', 'fatal', 'failed', 'singular', 'not converg')):
                    raise ValueError('common-excitation analysis failed')
                rows.append(dict(point=decks.point_id(point), gate_magnitude_v=gate,
                                 excitation=excitation, currents=read_currents(work/'ac.dat')))
    criterion = equal_currents(rows)
    write_json(directory/'measurements.json', dict(observations=rows, criterion=criterion))
    return rows, criterion


def previous_values_control(simulator, directory, library):
    from models.fit.shipped import previous_source_values
    control = directory/'lib'
    control.mkdir(parents=True, exist_ok=True)
    (control/'zpdk45_mc.lib').write_text(previous_source_values((library/'zpdk45_mc.lib').read_text()))
    _, result = measure_excitations(simulator, directory/'points', control)
    return all(any(r['point'].startswith(p+'-') for r in result['failures']) for p in 'np')
