# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Characterize the release clock pulse limits and asynchronous clear bounds.

Screen the complete slew and load grid in each corner, in both data
directions and both scan modes. Keep the worst passing endpoint of the
1 ps brackets, add 5 ps, then round up to a whole ps for Liberty. Q must
start at the opposite rail, capture, and hold within 5% of its target.
Clear is measured separately in each clock phase on the same grid.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from . import bench
from .characterize.config import GRIDS
from .characterize.identity import cell_inputs, identity, json_bytes, write
from .config import CORNERS, FINAL_CELLS, ROOT, contracts
from .record import MODELS, digest

GRID = GRIDS['final']
GUARDBAND_PS = 5
TABLE = 'v60_min_pulse_width.json'
CLEAR_CELLS = ('DFFR_X1', 'DFFR_X2')
QUANTITIES = ('cell_fall', 'fall_transition')
PHASES = ('high', 'low')

# Exact source revisions that preserve the input identities of the sealed
# publication. New assemblies still record all current input hashes.
BASE_INPUTS = {
    'bench.py': (
        'd82bea90c3559968835fa5062d0608392c6213f85c6528f8c582e66afe644b23',
        '0db1b2a9d8dcbf3454392beda640106ed16d15c3d5bb27650749a864424e8273',
    ),
    'parse.py': (
        '710b0ee35b354970441ba583fc403f2a3487ed83c5beb7a9d0b111fd7631bf98',
        '715c6d148fd26601421d1920c1080691fb22631fede45a4168cca95c0ed70673',
        '56d377bca88a98aae655a5858b475a6c19fbdce418bfb92b057f521378906d1b',
        'e29d6186e76bf7eafdfc585c8943f6cd0059815765cd1139f65e098a06082b1f',
    ),
    'writer.py': (
        '6b74f5c9361a93f57339c33c118ffd69e6390786fed9e136039f20c1be3ef8e7',
        '3f0dbd2fc07715f4ffc1e7f7cc56a13b2433612b0a3fdba96603cc3496337759',
    ),
    'characterize/shipped_inputs.py': (
        'ec8ffe8ea49697a4c5e8d3554ac146df64a21d3ad7596aab8b818be241ccc0bf',
        '09e0a071eed9a221601a3ef1f1d5a5415ce395915aaa0005b420f5c990f3cc8e',
        'cfb6bf2b0690e4544f045ba643490589fece298543559a9eaa48c396c41fe97e',
        '22fe5301990cea2f5ac3f2500035345736f424e34918d36138bc8572c7aae6cf',
    ),
    'characterize/independent.py': (
        '9883bbd5d52bf418de90a26482406a3d41471081637ca231e9672cf7f3b8c13d',
        '4eeb806ae49cdc1da7ffaf84f1e887c832d731563ad6e93e31b5a1c0475977b4',
        '46752cdd0578a48751e249c189b5abcf2a5b589ce1adf74e9fffaeab57175ab9',
        '0cef6cd0b76b97bf5b71a6f5a60c28f37c393a129c41a86088b95e9ff6a24f65',
    ),
    'characterize/release.py': (
        '3f6113f5e9ae9954f2f25b7951863f0ab626cdf5ce37994a28eda4b23dac052a',
        '332798691f03af1057f32aad2134b535c9a5aa95792dbd858d79c20a78e52908',
    ),
}


def replay_base_inputs(files, recorded):
    prefix = 'generators/digital/liberty/'
    if prefix + 'min_pulse_width.py' in recorded:
        return
    files.pop(prefix + 'min_pulse_width.py', None)
    for path, (*compatible, base) in BASE_INPUTS.items():
        if files.get(prefix + path) in compatible:
            files[prefix + path] = base


def clock_pins(specs):
    return {name: spec['clock'].split()[-1] for name, spec in specs.items() if 'clock' in spec}


def provenance(specs):
    return {
        'cells': cell_inputs(specs),
        'models': {f'models/lib/{name}': digest((ROOT/'models/lib'/name).read_bytes()) for name in MODELS},
        'conditions': identity(CORNERS),
    }


# Project limits qualified together at the closing gate edge with ngspice
# 44.2. A constant table preserves the bound across STA slew interpolation.
DLH_CAPTURE_MARGIN_PS = 256
DLH_CAPTURE_INPUT_SHA256 = 'f5c408442e645deeb20afc880ef10512466a11829bdccaaabc51fa0bc85616b2'
DLH_CAPTURE_FILES = (
    'env/tools.lock.json', 'generators/digital/liberty/bench.py',
    'generators/digital/liberty/config.py', 'models/lib/zpdk45_mc.lib',
    'models/lib/zpdk45_corner.lib',
)


def dlh_capture_limits(receipt):
    """Bind the capture qualification to the transistor bench and timing axes."""
    inputs = receipt['inputs']
    grid = receipt['grid']
    binding = identity(dict(cell=inputs['cells']['DLH_X1'], grid=grid,
        files={path: inputs['common']['files'][path] for path in DLH_CAPTURE_FILES}))
    if binding != DLH_CAPTURE_INPUT_SHA256 or receipt['simulator'] != 'ngspice-44.2':
        raise ValueError('DLH_X1 capture-load qualification inputs changed')
    return dict(inputs_sha256=binding, max_capacitance_ff=max(grid['loads_ff']),
                setup_ps=DLH_CAPTURE_MARGIN_PS, hold_ps=DLH_CAPTURE_MARGIN_PS)


def bound_dlh_capture(text, slews):
    """Project the qualified setup and hold limits onto canonical latch tables."""
    from .parse import numbers, parse

    width = len(slews)
    limit_ns = DLH_CAPTURE_MARGIN_PS / 1000
    row = '"' + ', '.join([str(limit_ns)] * width) + '"'
    rows = ', '.join([row] * width)
    latch, = re.finditer(r'^  cell \(DLH_X1\) \{\n.*?^  \}\n', text, re.M | re.S)
    cell, = parse('library (capture) {\n' + latch[0] + '}').children('cell')
    data, = [pin for pin in cell.children('pin') if pin.args == ('D',)]
    arcs = data.children('timing')
    if sorted(arc.attrs['timing_type'] for arc in arcs) != ['hold_falling', 'setup_falling']:
        raise ValueError('Unexpected DLH_X1 constraint arcs')
    for arc in arcs:
        if (arc.attrs['related_pin'] != 'G'
                or sorted(table.name for table in arc.groups) != ['fall_constraint', 'rise_constraint']):
            raise ValueError('Unexpected DLH_X1 constraint edges')
        for table in arc.groups:
            values = [numbers(row) for row in table.attrs['values']]
            if (table.args != ('constraint',) or len(values) != width
                    or any(len(row) != width or max(row) > limit_ns for row in values)):
                raise ValueError('DLH_X1 constraint table exceeds the qualified bound or grid')
    bounded, count = re.subn(r'(        (?:rise|fall)_constraint \(constraint\) \{\n'
                             r'          values \()[^\n]+(?=\);\n)',
                             lambda match: match[1] + rows, latch[0])
    if count != 4:
        raise ValueError('Unexpected DLH_X1 Liberty table format')
    return text[:latch.start()] + bounded + text[latch.end():]


def project_pulse_widths(source, receipt):
    """Apply clock pulse limits and asynchronous clear bounds to the verified base."""
    from . import writer

    raw_table = (source/TABLE).read_bytes()
    table = json.loads(raw_table)
    if (table['schema'] != 1 or table['simulator'] != 'ngspice-44.2'
            or table['guardband_ps'] != GUARDBAND_PS or table['corners'].keys() != CORNERS.keys()
            or table['clear_order'] != ['clock high', 'clock low']
            or table['clear_columns_ps'] != list(QUANTITIES)
            or table['slews_ps'] != list(GRID.slews_ps) or table['loads_ff'] != list(GRID.loads_ff)):
        raise ValueError('Invalid clock pulse characterization inventory')
    names = receipt['cell_set']['cells']
    specs = contracts(tuple(names))
    clocked = clock_pins(specs)
    inputs = receipt['inputs']
    if table['inputs'] != {
            'cells': {name: inputs['cells'][name] for name in clocked},
            'models': {f'models/lib/{name}': inputs['common']['files'][f'models/lib/{name}'] for name in MODELS},
            'conditions': inputs['common']['configuration']}:
        raise ValueError('Clock pulse characterization inputs differ from the base publication')
    grid_points = list(product(GRID.slews_ps, GRID.loads_ff))
    samples = {}
    limits = {}
    for corner, measurements in table['corners'].items():
        if measurements['pulses'].keys() != clocked.keys():
            raise ValueError(f'Incomplete clock pulse measurements in {corner}')
        if measurements['clear'].keys() != set(CLEAR_CELLS):
            raise ValueError(f'Incomplete asynchronous clear measurements in {corner}')
        limits[corner] = {cell: pulse_limits(phases, specs[cell]) for cell, phases in measurements['pulses'].items()}
        clear = {}
        for cell, points in measurements['clear'].items():
            if len(points) != len(grid_points):
                raise ValueError(f'Incomplete asynchronous clear grid for {cell} in {corner}')
            for (slew, load), phases in zip(grid_points, points):
                if (len(phases) != 2 or any(len(pair) != len(QUANTITIES) for pair in phases)
                        or any(not math.isfinite(v) or v <= 0 for pair in phases for v in pair)):
                    raise ValueError(f'Invalid asynchronous clear sample for {cell} in {corner}')
                clear.update({(cell, kind, slew, load): max(values) / 1000
                              for kind, values in zip(QUANTITIES, zip(*phases))})
        samples[corner] = clear

    installed, entries = {}, {}
    for name, entry in receipt['files'].items():
        corner, view = entry['corner'], entry['view']
        suffix = '' if view == 'default' else f'__{view}'
        text = (source/name).read_text()
        data, averages = writer._read_library(text, corner, names, GRID)
        clear = samples[corner]
        for row in data['values']:
            if row['timing'] == 'clear':
                bound = clear[row['cell'], row['kind'], row['x'], row['y']]
                # The base late view can include a larger history-dependent bound.
                row['value'] = max(bound, row['value'])
        projected = writer.emit(data, parsed_capacitances=averages, library_suffix=suffix,
                                min_pulse_widths=limits[corner]).encode()
        installed[name] = projected
        entries[name] = dict(entry, base_sha256=entry['sha256'], sha256=digest(projected))
    projected_record = dict(receipt, files=entries, pulse_characterization_sha256=digest(raw_table))
    return installed, projected_record


def project_release(source, receipt):
    """Render all Release 6.0 timing changes for installation and verification."""
    limits = dlh_capture_limits(receipt)
    pulse_views, projected_record = project_pulse_widths(source, receipt)
    installed = {}
    for name, payload in pulse_views.items():
        bounded = bound_dlh_capture(payload.decode(), receipt['grid']['slews_ps']).encode()
        installed[name] = bounded
        projected_record['files'][name]['sha256'] = digest(bounded)
    limits['base_files_sha256'] = {name: entry['sha256'] for name, entry in receipt['files'].items()}
    projected_record['dlh_x1_capture_limits'] = limits
    installed['record.json'] = json_bytes(projected_record)
    return installed


def install_projection(target, source):
    from .record import verify

    projected = project_release(source, verify(source))
    target.mkdir(parents=True, exist_ok=True)
    for name, payload in projected.items():
        (target/name).write_bytes(payload)


def pulse_limits(phases, spec):
    if phases.keys() != set(PHASES):
        raise ValueError('Incomplete high and low clock pulse characterization')
    expected = set(product(('fall', 'rise'), range(2 if 'scan' in spec else 1)))
    limits = {}
    for phase, measurements in phases.items():
        trials = measurements['trials']
        if len(trials) != len(expected) or {(t['edge'], t['scan']) for t in trials} != expected:
            raise ValueError('Incomplete clock pulse edges or scan modes')
        for trial in trials:
            lower, upper = trial['bracket_ps']
            if ((trial['slew_ps'], trial['load_ff']) not in product(GRID.slews_ps, GRID.loads_ff)
                    or not .25 <= upper <= 512
                    or (upper != .25 if lower is None else not .25 <= lower < upper <= lower + 1)):
                raise ValueError('Invalid clock pulse threshold bracket')
        limit = math.ceil(max(trial['bracket_ps'][1] for trial in trials) + GUARDBAND_PS)
        if measurements['limit_ps'] != limit:
            raise ValueError('Clock pulse limit differs from the guarded threshold')
        limits[phase] = limit
    return limits


def ramp_wave(initial, events, ramp):
    points = [(0, initial)]
    value = initial
    for center, after in events:
        points.extend([(center - ramp / 2, value), (center + ramp / 2, after)])
        value = after
    return points


def pulse_deck(name, spec, corner, phase, rising, width, slew, load, *, scan=0):
    """Stimulate Q with one limited phase, bracketed by ordinary clock phases.

    Width is between half-supply crossings. Ramps have the designated
    full-swing 20--80% slew. Overlapping ramps meet at a triangular vertex.
    """
    if (phase not in PHASES or type(rising) is not bool or not 0 < width <= 512
            or slew not in GRID.slews_ps or load not in GRID.loads_ff
            or scan not in range(2 if 'scan' in spec else 1)):
        raise ValueError('Outside the clock pulse bench scope')
    old, new = int(not rising), int(rising)
    ramp = slew / .6
    pin = spec['clock'].split()[-1]
    latch = spec['sequential'] == 'latch'
    if phase == 'high':
        points = ramp_wave(0, [(500, 1), (1000, 0)], ramp)
        first, level = 2000, 0
        data = ramp_wave(old, [(1500, new), (2800, old)], 2 / .6)
    else:
        points = ramp_wave(0, [(500, 1)], ramp)
        first, level = 2000 - width, 1
        data = ramp_wave(old, [((first + 2000) / 2 if latch else 1200, new)], 2 / .6)
    second = first + width
    plateau = (first + ramp / 2, second - ramp / 2)
    turning = [(t, 1 - level) for t in plateau] if width > ramp else [
        ((first + second) / 2, .5 + (.5 - level) * width / ramp)]
    points += [(first - ramp / 2, level), *turning, (second + ramp / 2, level)]

    def wave(points):
        return 'PWL(' + ' '.join(f'{t * 1e-12:.16g} {v:.16g}' for t, v in points) + ')'

    signals = {p: '0' for p in spec['inputs']}
    signals[pin] = wave(points)
    if 'RN' in signals:
        signals['RN'] = '1'
    inputs = spec.get('scan', ('D',))
    signals[inputs[scan]] = wave(data)
    if len(inputs) == 3:
        signals[inputs[2]] = str(scan)
    isolation = []
    if latch and phase == 'low':
        # A tiny pulse may leave Q unchanged simply because it gives D no
        # time to propagate. Require both latch gate controls to close too.
        center = (first + second) / 2 * 1e-12
        isolation = [
            f'.meas tran g_closed find v(G) at={center:.16g}',
            f'.meas tran gb_closed find v(xdut.gb) at={center:.16g}',
            f'.meas tran q_closed find v(Q) at={(second - .5) * 1e-12:.16g}',
        ]
    step = min(2., slew / 2)
    return bench.at_corner('\n'.join([
        'Project clock pulse width bench', f'.include {name}.cdl', '.lib zpdk45.lib tt',
        'VDD VDD 0 1', 'VSS VSS 0 0', '.temp 27', '.options tnom=27',
        *(f'V{p} {p} 0 {value}' for p, value in signals.items()),
        'Xdut ' + ' '.join((*spec['inputs'], 'Q', 'VDD', 'VSS', name)),
        f'Cload Q 0 {load}f', f'.tran {step:g}p 3.6n 0 {step:g}p',
        f'.meas tran q_before find v(Q) at={1400 * 1e-12:.16g}',
        f'.meas tran q_capture find v(Q) at={2700 * 1e-12:.16g}',
        '.meas tran q_held find v(Q) at=3.5n', *isolation,
        '.meas tran q_peak max v(Q) from=1.6n to=3.5n', '.end', '',
    ]), corner)


def observe_pulse(simulator, name, phase, rising, width, slew, load, *, scan=0):
    spec = simulator.specs[name]
    log = simulator.execute(pulse_deck(name, spec, simulator.corner, phase, rising,
                                      width, slew, load, scan=scan))
    keys = {'q_before', 'q_capture', 'q_held', 'q_peak'}
    if spec['sequential'] == 'latch' and phase == 'low':
        keys.update(('q_closed', 'g_closed', 'gb_closed'))
    pairs = [(key, value) for key, value in re.findall(r'(?m)^\s*(\w+)\s*=\s*(\S+)', log)
             if key in keys]
    measured = {key: float(value) for key, value in pairs}
    if measured.keys() != keys or len(pairs) != len(keys) or not all(map(math.isfinite, measured.values())):
        raise ValueError('Missing, duplicate or nonfinite clock pulse measurement')
    return measured


def pulse_passes(simulator, name, phase, rising, width, slew, load, scan):
    q = observe_pulse(simulator, name, phase, rising, width, slew, load, scan=scan)
    rail = simulator.voltage
    if abs(q['q_before'] - int(not rising) * rail) > .05 * rail:
        raise ValueError('Clock pulse bench did not initialize Q')
    if 'q_closed' in q and (q['g_closed'] > .2 * rail or q['gb_closed'] < .8 * rail
                            or abs(q['q_closed'] - int(not rising) * rail) > .2 * rail):
        return False
    return all(abs(q[k] - int(rising) * rail) <= .05 * rail for k in ('q_capture', 'q_held'))


def characterize_pulse(simulator, name, phase, rising, scan):
    # Search only where the current upper bound fails. Each grid point is
    # screened at a width at or below the final upper bound for this edge.
    points = list(product(reversed(GRID.slews_ps), reversed(GRID.loads_ff)))
    lower, upper = None, .25
    worst_slew, worst_load = points[0]
    for slew, load in points:
        def passes(width):
            return pulse_passes(simulator, name, phase, rising, width, slew, load, scan)
        if not passes(upper):
            bounds = bench.bisect_constraint(passes, upper, 512)
            lower, upper = bounds['fail_ps'], bounds['pass_ps']
            worst_slew, worst_load = slew, load
    return dict(edge='rise' if rising else 'fall', scan=scan, slew_ps=worst_slew,
                load_ff=worst_load, bracket_ps=[lower, upper])


def measure_clear(simulator, name, slew, load):
    values = []
    for clk_low in (False, True):
        deck = bench.sequential_deck(name, 'clear', False, slew, load, corner=simulator.corner,
                                     grid=GRID, clk_low=clk_low, step_ps=1)
        observation = simulator.timing(deck, False, sequential=True)
        values.append([float(format(observation[key] * 1e12, '.9g'))
                       for key in ('delay', 'transition')])
    return values


def ngspice_program():
    prefix = os.environ.get('TOOLS_PREFIX')
    path = str(Path(prefix)/'bin') if prefix else None
    binary = shutil.which('ngspice', path=path)
    if binary is None:
        raise FileNotFoundError('Missing pinned ngspice')
    version = subprocess.check_output([binary, '--version'], text=True, timeout=30)
    if not re.search(r'\bngspice-44\.2(?![\w.])', version):
        raise ValueError('Clock pulse characterization requires ngspice 44.2')
    return binary


def characterize(out, binary, jobs):
    from .run import Simulator

    all_specs = contracts(FINAL_CELLS)
    specs = {name: all_specs[name] for name in clock_pins(all_specs)}
    table = {
        'schema': 1,
        'simulator': 'ngspice-44.2',
        'guardband_ps': GUARDBAND_PS,
        'clear_order': ['clock high', 'clock low'],
        'clear_columns_ps': QUANTITIES,
        'slews_ps': GRID.slews_ps,
        'loads_ff': GRID.loads_ff,
        'inputs': provenance(specs),
        'corners': {},
    }
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for corner in CORNERS:
            sim = Simulator(out/corner, specs, corner, binary, GRID)
            cases = [(name, phase, rising, scan)
                     for name, spec in specs.items()
                     for phase, rising, scan in product(PHASES, (False, True), range(2 if 'scan' in spec else 1))]
            pulses = {name: {phase: [] for phase in PHASES} for name in specs}
            for (name, phase, _, _), observation in zip(
                    cases, pool.map(lambda case: characterize_pulse(sim, *case), cases)):
                pulses[name][phase].append(observation)
                print(corner, name, phase, observation, flush=True)
            for name, phases in pulses.items():
                pulses[name] = {phase: dict(trials=trials,
                    limit_ps=math.ceil(max(trial['bracket_ps'][1] for trial in trials) + GUARDBAND_PS))
                    for phase, trials in phases.items()}
            clear_cases = list(product(CLEAR_CELLS, GRID.slews_ps, GRID.loads_ff))
            clear = {name: [] for name in CLEAR_CELLS}
            for (name, _, _), values in zip(clear_cases, pool.map(lambda case: measure_clear(sim, *case), clear_cases)):
                clear[name].append(values)
            table['corners'][corner] = dict(pulses=pulses, clear=clear)
            print(f'{corner}: {sim.executions} ngspice runs', flush=True)
    return table


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--jobs', type=int, default=int(os.environ.get('ZPDK45_JOBS', '1')))
    args = parser.parse_args()
    if not 1 <= args.jobs <= int(os.environ.get('ZPDK45_JOBS', '6')):
        parser.error('Select a job count within the shared budget')
    binary = ngspice_program()
    work = ROOT/'build'
    work.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='clock-pulses-', dir=work) as directory:
        table = characterize(Path(directory), binary, args.jobs)
    write(args.out, json_bytes(table))


if __name__ == '__main__':
    main()
