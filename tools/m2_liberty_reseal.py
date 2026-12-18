#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Generate the global corners and characterize the sealed standard cell library."""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache, partial
import math
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
import threading
from contextlib import ExitStack, contextmanager, suppress
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
import os
import re
from uuid import uuid4

from generators.digital import reseal_liberty as reseal
from generators.digital.liberty import config, run, writer
from generators.digital.power import bench as power_bench, inventory
from generators.digital.power.liberty import tables as power_tables
from generators.digital.stdcells import euler_v2 as euler, generate as stdcells
from generators.klayout.manifest import executable
from generators.klayout.release import kit_version
from tools import strict_io
from tools._receipt_io import read_file, stage_output, write_private_file
from tools.release_closure import output_lock
from tools.single_die_closure import open_directory, publish

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / 'models/lib/v40/zpdk45_v40.lib'
CORNER_LIB = LIB.with_name('zpdk45_v40_corner.lib')
VARIATION = ROOT / 'tech/variation.json'
HANDOFF = 'a5f0c6e6662c39cc4429352532d39ccd01a2ea6867b69ad9df573a740969ac25'
GRID = dict(slews_ps=[2., 5., 10., 20., 40., 80., 120.],
            loads_ff=[.5, 2., 4., 8., 16., 48., 128.], max_load_ff=128.,
            max_transition_ps=120., include_internal_power=True, include_2d_setup_hold=True)
GRID_NAME = 'grid-7x7-spec.json'
CELL_PARASITICS = 'euler_v2_diffusion_geometry_cdl'
LARGE_LOAD_FF = 48
SETTLING_PS = 12000
MAX_SETTLING_PS = 48000
# Each ngspice run gets a directory of its own here, or under the work directory without it.
SCRATCH = Path('/dev/shm')
MAX_JOBS = 16


def reseal_path(path, *, allow_missing=False):
    lexical = Path(path).absolute()
    if any(part.casefold() == 'holdout' for part in lexical.parts):
        raise ValueError(f'Holdout path refused: {path}')
    # safe_path rejects symlinks and requires the resolved and normalized
    # spellings to agree. Normalization can only remove lexical components.
    return strict_io.safe_path(lexical, allow_missing=allow_missing)


def parse_input(raw, label):
    value = strict_io.parse_strict_json(raw, label)
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item.get('holdout_touched'):
                raise ValueError(f'{label}: holdout_touched')
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return value


def read(path):
    path = reseal_path(path)
    with open_directory(path.parent) as parent:
        return read_file(parent, path.name, limit=256 * 1024**2)


def digest(raw):
    return sha256(raw).hexdigest()


def handoff_model(path):
    directory = reseal_path(path).parent
    raw = read(directory / 'm1_reseal_handoff.json')
    data = parse_input(raw, 'M1 handoff')
    if not isinstance(data, dict) or raw != strict_io.canonical_json(data).rstrip(b'\n'):
        raise ValueError('Noncanonical M1 handoff')
    if data.pop('handoff_sha256') != HANDOFF or digest(strict_io.canonical_json(data)[:-1]) != HANDOFF:
        raise ValueError('M1 handoff digest mismatch')
    model = read(path)
    for name, expected in data['files'].items():
        content = model if name == 'zpdk45_v40.lib' else read(directory / name)
        if digest(content) != expected:
            raise ValueError(f'{name}: M1 input digest mismatch')
        if name.endswith('.json'):
            parse_input(content, name)
    return model


def corner_bytes(path, variation_path, *, selected=None):
    return render_corners(handoff_model(path), read(variation_path), selected=selected)


def render_corners(model, variation, *, selected=None):
    selected = kit_version() if selected is None else selected
    settings = parse_input(variation, 'variation')['global']
    sigma = Decimal(str(settings['vt_magnitude_v_per_sigma']))
    match = re.fullmatch(r'\*[^\n]*\n\.lib tt\n(.*)\.endl tt\n?', model.decode('ascii'), re.S)
    if match is None:
        raise ValueError('Expected one nominal model section')
    body = match[1]
    result = ['* Required zpdk45_v40.lib SHA-256: ' + digest(model),
              '* Required tech/variation.json SHA-256: ' + digest(variation)]
    cards = re.compile(r'^\.model (\S+) ([np])mos \(\n(?:^\+[^\n]*\n)+', re.M)
    # Inverse of the threshold response to a symmetric vth0 perturbation in
    # ngspice 44.2, including poly depletion. Use W/L = 1 um/50 nm,
    # |Vds| = 1 V, 27 C and the 100 nA * W/L source-current threshold.
    scale = {'nfet_core': '0.920', 'pfet_core': '0.888',
             'nfet_hvt': '0.947', 'pfet_hvt': '0.946'}
    for corner in ('tt', 'ss', 'ff', 'sf', 'fs'):
        def shift(card):
            name, polarity = card[1].split('.')[0], card[2]
            delta = sigma * Decimal(str(settings['corner_shifts_sigma'][corner][polarity]))
            if selected >= (6, 0):
                if name.startswith(('nfet_thkox', 'pfet_thkox')) or not delta:
                    return card[0]
                if name not in scale:
                    raise ValueError(f'No threshold calibration for {name}')
                delta *= Decimal(scale[name])

            def threshold(match):
                value = Decimal(match[1]) + (delta if polarity == 'n' else -delta)
                return f'+ vth0={value:f}'

            block, count = re.subn(r'^\+ vth0=(\S+)$', threshold, card[0], flags=re.M)
            if count != 1:
                raise ValueError('Expected exactly one vth0 per model')
            return block
        section, count = cards.subn(shift, body)
        if count != body.count('.model ') or not count:
            raise ValueError('Unrecognized model syntax')
        result.extend((f'.lib {corner}', section.rstrip('\n'), f'.endl {corner}'))
    return ('\n'.join(result) + '\n').encode('ascii')


def write_new(path, raw):
    path = reseal_path(path, allow_missing=True)
    with open_directory(path.parent, create=True) as parent:
        strict_io.private_parent(parent)
        staged = '.reseal-' + uuid4().hex
        try:
            write_private_file(Path(f'/proc/self/fd/{parent}') / staged, raw)
            with open_directory(path.parent) as current:
                if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                    raise ValueError('Output parent changed during publication')
            publish(parent, staged, path.name)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(staged, dir_fd=parent)


def generate_corners(v40_lib_path, variation_path, out_path, *, overwrite=False):
    out_path = reseal_path(out_path, allow_missing=True)
    selected = kit_version()
    if selected >= (6, 0) and out_path in (LIB, CORNER_LIB):
        raise ValueError('Choose an output path outside the frozen model libraries')
    data = corner_bytes(v40_lib_path, variation_path, selected=selected)
    (strict_io.atomic_write_file if overwrite else write_new)(out_path, data)


def frozen_inputs(nominal, variation):
    paths = (ROOT / 'tech/pvt.json', LIB, ROOT / 'generators/digital/stdcells/euler_v2.py',
             ROOT / 'generators/pex/rules.json', VARIATION, Path(GRID_NAME))
    snapshots = {LIB: nominal, VARIATION: variation, paths[-1]: strict_io.canonical_json(GRID)}
    inputs = {}
    for role, path in zip(reseal.INPUT_DIGESTS, paths, strict=True):
        raw = snapshots[path] if path in snapshots else read(path)
        if path == VARIATION or path.suffix.lower() == '.json':
            parse_input(raw, path.name)
        inputs[role] = (path.name, raw)
    return inputs


def require_empty(parent, directory):
    strict_io.private_parent(parent)
    if os.listdir(parent):
        raise FileExistsError(f'Output directory is not empty: {directory}')


@contextmanager
def empty_output(directory):
    with open_directory(directory, create=True) as parent, output_lock(parent):
        require_empty(parent, directory)
        yield parent


def seal_manifest(directory):
    directory = reseal_path(directory, allow_missing=True)
    sources = frozen_inputs(handoff_model(LIB), read(VARIATION))
    inputs = {role: dict(path=name, sha256=digest(raw)) for role, (name, raw) in sources.items()}
    with empty_output(directory) as parent, ExitStack() as rollback:
        for name, raw in [*sources.values(), ('inputs.json', strict_io.canonical_json(inputs))]:
            write_new(directory / name, raw)
            rollback.callback(os.unlink, name, dir_fd=parent)
        reseal.seal_inputs(directory / 'inputs.json', directory)
        rollback.pop_all()


def verified_inputs(manifest):
    nominal = handoff_model(LIB)
    variation = read(VARIATION)
    corners = read(CORNER_LIB)
    # Characterization and assembly remain bound to the frozen corner library.
    if corners != render_corners(nominal, variation, selected=(4, 0)):
        raise ValueError('Global corner library disagrees with the sealed inputs')
    sources = frozen_inputs(nominal, variation)
    payload = {role: digest(raw) for role, (_, raw) in sources.items()}
    payload['parasitic_ownership'] = reseal.PARASITIC_OWNERSHIP
    sealed = strict_io.canonical_json(dict(payload, manifest_sha256=digest(strict_io.canonical_json(payload))))
    if manifest is not None:
        raw = read(manifest)
        parse_input(raw, 'single-reseal manifest')
        if raw != sealed:
            raise ValueError('Unexpected single-reseal manifest')
    return nominal, corners, dict(v40_lib_sha256=digest(nominal), v40_corner_lib_sha256=digest(corners),
                                  single_reseal_manifest_sha256=digest(sealed))


@lru_cache(maxsize=None)
def cell_view(cell):
    if cell in (*stdcells.FILLERS, 'TAPCELL_X1'):
        layout = euler.utility_cell(cell)
        cdl = stdcells.cdl(layout)
    else:
        placement = euler.place(cell)
        layout = placement.cell
        cdl = euler.cdl_text(cell, placement.columns, placement.centers)
    return cdl.encode('ascii'), float(euler.um(layout.width)) * float(euler.um(layout.height))


def metadata(kind, cell, corner, cdl, bindings):
    voltage, temperature, _ = config.corner_conditions(corner)
    return dict(schema=f'zpdk45-v40-liberty-{kind}-piece-v1', cell=cell, corner=corner,
                vdd_v=voltage, temp_c=temperature, grid=GRID, **bindings,
                pg_pins=dict(VDD='primary_power', VSS='primary_ground'),
                cell_netlist_parasitics=CELL_PARASITICS,
                euler_v2_cdl_sha256=digest(cdl), parasitic_ownership=reseal.PARASITIC_OWNERSHIP)


AXES = config.Grid(tuple(GRID['slews_ps']), tuple(GRID['loads_ff']))


def extend_plateau(line, plateau, extra, unit):
    """Insert time on a flat part of a PWL source, preserving every edge slope."""
    def shift(match):
        fields = match[1].split()
        times = (float(t.removesuffix(unit)) for t in fields[::2])
        points = list(zip(times, fields[1::2], strict=True))
        for (left, before), (right, after) in pairwise(points):
            if left <= plateau < right and before != after:
                raise ValueError('Timing stimulus changes across the initialization plateau')
        shifted = ((t + extra if t > plateau else t, v) for t, v in points)
        return 'PWL(' + ' '.join(f'{t:.16g}{unit} {v}' for t, v in shifted) + ')'

    return re.sub(r'PWL\(([^)]+)\)', shift, line)


def settled_timing_deck(text):
    """Allow the large output loads to settle before and after the measured edge."""
    load = re.search(r'^Cload ([QY]) 0 ([\d.]+)f$', text, re.M)
    if not load or float(load[2]) < LARGE_LOAD_FF or '.meas tran delay ' not in text:
        return text
    settle = SETTLING_PS * 1e-12
    # Keep the initialization clock high until the loaded output can drive
    # its storage feedback. All sequential inputs are steady at 0.65 ns.
    plateau = 0.65e-9
    initial = settle if load[1] == 'Q' else 0

    def shift_measure(match):
        time = float(match[2]) * (1e-9 if match[3] else 1)
        return match[1] + format(time + offset, '.16g')

    lines = []
    for line in text.splitlines():
        if initial and 'PWL(' in line:
            line = extend_plateau(line, plateau, initial, '')
        elif line.startswith('.meas tran '):
            offset = initial + (settle if line.split()[2] in ('y_after', 'q_late') else 0)
            line = re.sub(r'\b(td=|at=)([\d.eE+-]+)(n?)\b', shift_measure, line)
        elif line.startswith('.tran '):
            step, stop, start, max_step = line.split()[1:]
            if stop != '5n':
                raise ValueError('Unexpected propagation timing window')
            line = f'.tran {step} {5e-9 + initial + settle:.16g} {start} {max_step}'
        lines.append(line)
    return '\n'.join(lines) + '\n'


class Simulator(run.Simulator):
    """Reuse the qualified timing and constraint stimuli with the sealed model and CDL."""

    def __init__(self, work, cell, corner, nominal, corners, cdl):
        self.directory = work
        self.binary = executable('ngspice')
        self.specs = config.contracts((cell,))
        self.grid = AXES
        self.corner = corner
        self.voltage = config.corner_conditions(corner)[0]
        self.counter = self.table_entries_with_retries = 0
        self.lock = threading.Lock()
        self.sequential_cache = {}
        self.static_leakage_cache = {}
        self.environment = dict(os.environ, OMP_NUM_THREADS='1', OMP_THREAD_LIMIT='1', OPENBLAS_NUM_THREADS='1')
        version = subprocess.check_output([self.binary, '--version'], env=self.environment, text=True)
        if 'ngspice-44.2 ' not in version:
            raise ValueError('Expected ngspice-44.2')
        self.model = LIB.name if corner == 'tt' else CORNER_LIB.name
        (work / self.model).write_bytes(nominal if corner == 'tt' else corners)
        (work / (cell + '.cdl')).write_bytes(cdl)
        (work / 'dut.cdl').write_bytes(cdl)
        self.inputs = (self.model, cell + '.cdl', 'dut.cdl')

    def read_input(self, name):
        """Read one prepared input; refuse links and non-regular files without leaking the descriptor."""
        # O_NONBLOCK: a FIFO is refused below, not waited on.
        fd = os.open(self.directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'Reseal input is not a regular file: {name}')
            source = os.fdopen(fd, 'rb')
        except BaseException:
            os.close(fd)
            raise
        with source:
            return source.read()

    def stage(self, parent, stimulus, files):
        """Write the inputs and the deck into a new mode-0700 directory."""
        directory = Path(mkdtemp(prefix='zpdk45-reseal-', dir=parent))
        try:
            for name, data in files.items():
                (directory / name).write_bytes(data)
            (directory / 'bench.cir').write_text(stimulus)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return directory

    @contextmanager
    def private_run(self, stimulus):
        """Yield a staged directory that is removed on exit. Only a scratch failure retries on disk."""
        files = {name: self.read_input(name) for name in self.inputs}  # A refusal is final: no retry.
        try:
            directory = self.stage(SCRATCH, stimulus, files)
        except OSError:
            directory = self.stage(self.directory, stimulus, files)
        try:
            yield directory
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def execute(self, text, label=None):
        old = power_bench.power_model(self.corner)
        source = f'.lib {old} {self.corner}'
        if text.count(source) != 1:
            raise ValueError('Invalid characterization model selection')
        stimulus = settled_timing_deck(text).replace(source, f'.lib {self.model} {self.corner}')
        with self.private_run(stimulus) as directory:
            result = subprocess.run([self.binary, '-n', '-b', 'bench.cir'], cwd=directory,
                                    env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, timeout=900)
            if result.returncode or re.search(r'(?im)^(?:doAnalyses:|fatal error|simulation interrupted)',
                                              result.stdout):
                raise ValueError(f'ngspice failed: {result.stdout[-512:]}')
            # The inherited capacitance measurement reads its waveform from the work directory.
            if label and (wave := directory / (label + '.wave')).exists():
                shutil.move(wave, self.directory / wave.name)
        return result.stdout

    def measure(self, case):
        arc = case.get('arc', {})
        if arc.get('timing') not in config.CONSTRAINT_TIMINGS:
            return super().measure(case)
        # Keep the qualified search and publish its result in the private piece.
        axis = arc['timing'].split('_')[0]
        rising = case['edge'] == 'rise'

        def sample(edge, setup, hold, load):
            result = self.sequential(case['cell'], arc['measurement'], edge, case['x'], case['y'],
                                     load, setup, hold, probe=True, case=case)
            return result['delay'] * 1e12 if result else None

        search = run.bench.independent_constraint(sample, not rising if axis == 'hold' else rising,
                                                  'setup' if axis in ('setup', 'recovery') else 'hold')
        return [dict(cell=case['cell'], source=arc['source'], target=arc['target'], timing=arc['timing'],
                     kind=case['edge'] + '_constraint', x=case['x'], y=case['y'], when=arc['when'],
                     value=search['estimate_ps'] / 1000)]


def parallel_map(function, items, jobs):
    """Apply function to independent items on a bounded pool; keep the item order."""
    if jobs is None:
        jobs = max(1, int(os.environ.get('ZPDK45_RESEAL_JOBS') or os.environ.get('ZPDK45_JOBS') or '1'))
    # A failure cancels the items that have not started.
    with ThreadPoolExecutor(max_workers=min(jobs, MAX_JOBS)) as pool:
        return list(pool.map(function, items))


def timing_piece(sim, cell, jobs=None):
    pins, arcs, constraints = [], [], []
    cases = [case for case in run.plan(sim.specs, AXES.slews_ps, AXES.loads_ff)
             if case.get('quantity') != 'leakage']
    for case, rows in zip(cases, parallel_map(sim.measure, cases, jobs), strict=True):
        if 'arc' not in case:
            pins.extend(rows)
        elif case['arc']['timing'] in config.CONSTRAINT_TIMINGS:
            constraints.extend(rows)
        else:
            arcs.extend(rows)
    result = dict(pins=pins, timing_arcs=arcs, sequential_constraints=constraints,
                  units=dict(time='ns', capacitance='pF'))
    timing_values(cell, sim.specs[cell], result)
    return result


def settled_power_deck(deck, spec, extra_ps):
    initial = extra_ps if 'sequential' in spec else 0
    if extra_ps:
        # The initialization clock is high between its 800 and 1700 ps edges.
        # Move the event and its input/output observation windows together.
        if initial:
            deck = extend_plateau(deck, 1250, initial, 'p')
        times = (power_bench.START_PS - power_bench.BASELINE_PS, power_bench.START_PS,
                 power_bench.END_PS, power_bench.STOP_PS)
        for t in reversed(times):
            shifted = t + initial + (extra_ps if t >= power_bench.END_PS else 0)
            deck = re.sub(rf'(?<![.\d]){t}p\b', f'{shifted}p', deck)
    return deck


def event_energy(sim, cell, event, slew, load, *, static_leakage=None):
    def leakage(before, q):
        key = tuple(sorted(before.items())), q
        if static_leakage is not None:
            return getattr(static_leakage, '__getitem__', static_leakage)(key)
        key = cell, *key
        if key not in sim.static_leakage_cache:
            sim.static_leakage_cache[key] = state_leakage(sim, cell, before, q)['leakage_w']
        return sim.static_leakage_cache[key]

    spec = sim.specs[cell]
    deck = power_bench.deck(cell, spec, sim.corner, event, slew, load)
    extra_ps = SETTLING_PS if load >= LARGE_LOAD_FF else 0
    measures = power_bench.measure_log(sim.execute(settled_power_deck(deck, spec, extra_ps)))
    idle0_w = leakage(dict(event.before), event.q0)
    idle1_w = leakage(event.after(), event.q1)
    tolerance_w = max(5e-9, 0.20 * idle1_w)
    while True:
        try:
            return power_bench.account(measures, sim.voltage, event, slew, load, extra_ps=extra_ps,
                                       idle0_w=idle0_w, idle1_w=idle1_w, max_idle_excess_w=tolerance_w)
        except ValueError as exc:
            if extra_ps == MAX_SETTLING_PS or not str(exc).startswith((
                    'Incorrect or unsettled endpoint:', 'Output did not settle:',
                    'After-edge supply draw did not settle to static leakage:')):
                raise
        extra_ps = min(MAX_SETTLING_PS, max(SETTLING_PS, 2 * extra_ps))
        measures = power_bench.measure_log(sim.execute(settled_power_deck(deck, spec, extra_ps)))


def state_leakage(sim, cell, before, q):
    spec = sim.specs[cell]
    log = sim.execute(power_bench.static_deck(cell, spec, sim.corner, before, q))
    pairs = re.findall(r'(?m)^\s*(bias|low|high)\s*=\s*(\S+)', log)
    values = {key: float(value) for key, value in pairs}
    if (len(pairs) != 3 or values.keys() != {'bias', 'low', 'high'}
            or not all(math.isfinite(v) for v in values.values())
            or (values['bias'] < -1e-15 if cell in inventory.TIES else values['bias'] <= 0)
            or any(abs(values[k] - q * sim.voltage) > power_bench.SETTLE_V_FRACTION * sim.voltage
                   for k in ('low', 'high'))):
        raise ValueError(f'{cell}: invalid settled leakage measurement')
    # A tie cell has no DC supply path, so roundoff can put its leakage just below zero.
    watts = max(0.0, values['bias'])
    return dict(state=list(before.items()), q=q, leakage_w=watts)


def power_piece(sim, cell, jobs=None):
    spec = sim.specs[cell]
    static_states = list(inventory.states(cell, spec))
    pending = {(tuple(sorted(before.items())), q): Future() for before, q in static_states}

    def measure_state(before, q):
        future = pending[tuple(sorted(before.items())), q]
        try:
            row = state_leakage(sim, cell, before, q)
        except BaseException as exc:
            future.set_exception(exc)
            raise
        future.set_result(row)
        return row

    points = [(event, slew, load) for event in inventory.events(cell, spec) for slew in AXES.slews_ps
              for load in (AXES.loads_ff if event.switching else (inventory.INPUT_LOAD_FF,))]
    characterize = partial(event_energy, sim, cell, static_leakage=lambda key: pending[key].result()['leakage_w'])
    tasks = [partial(measure_state, *state) for state in static_states]
    tasks.extend(partial(characterize, *point) for point in points)
    rows = parallel_map(lambda task: task(), tasks, jobs)
    leakage, events = rows[:len(static_states)], rows[len(static_states):]
    tables, states = power_tables.payload(dict(header=dict(mode='production'), events=events, leakage=leakage), spec)
    groups = []
    for table in tables:
        groups.append(dict(pin=table.owner, related_pin=table.related, when=table.when,
                           slews_ps=table.slews_ps, loads_ff=table.loads_ff,
                           rise_power=table.values_j['rise'], fall_power=table.values_j['fall']))
    if spec['output'] is None:
        voltage, temp, _ = config.corner_conditions(sim.corner)
        deck = (f'Utility supply current\n.include dut.cdl\n.lib {power_bench.power_model(sim.corner)} {sim.corner}\n'
                f'.temp {temp}\nVDD VDD 0 {voltage}\nVSS VSS 0 0\nXdut VDD VSS {cell}\n'
                f'.control\nop\nlet leakage = -{voltage} * i(VDD)\nprint leakage\nquit\n.endc\n.end\n')
        value, = re.findall(r'(?m)^leakage\s*=\s*(\S+)\s*$', sim.execute(deck))
        watts = float(value)
        if not math.isfinite(watts) or watts < 0:
            raise ValueError(f'{cell}: invalid utility leakage')
        states = (('', abs(watts)),)
    return dict(internal_power=groups, leakage_power=[dict(when=when, watts=w) for when, w in states],
                units=dict(energy='J', leakage='W'))


def make_piece(kind, cell, corner, out, manifest):
    out = reseal_path(out, allow_missing=True)
    if out.exists():
        with open_directory(out) as parent:
            require_empty(parent, out)
    nominal, corners, bindings = verified_inputs(manifest)
    cdl, area = cell_view(cell)
    build = ROOT / 'build'
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='reseal-', dir=build) as temp:
        sim = Simulator(Path(temp), cell, corner, nominal, corners, cdl)
        result = (timing_piece if kind == 'timing' else power_piece)(sim, cell)
    record = dict(metadata(kind, cell, corner, cdl, bindings), area_um2=area, **result)
    record['piece_sha256'] = digest(strict_io.canonical_json(record))
    with empty_output(out):
        write_new(out / corner / (cell + '.json'), strict_io.canonical_json(record))


def read_piece(directory, kind, cell, corner, bindings):
    path = directory / corner / (cell + '.json')
    raw = read(path)
    piece = parse_input(raw, str(path))
    if not isinstance(piece, dict) or strict_io.canonical_json(piece) != raw:
        raise ValueError(f'{path}: expected canonical piece')
    if piece.pop('piece_sha256', None) != digest(strict_io.canonical_json(piece)):
        raise ValueError(f'{path}: piece digest mismatch')
    cdl, area = cell_view(cell)
    expected = dict(metadata(kind, cell, corner, cdl, bindings), area_um2=area)
    expected['units'] = (dict(time='ns', capacitance='pF') if kind == 'timing'
                         else dict(energy='J', leakage='W'))
    for field, value in expected.items():
        if strict_io.canonical_json(piece.get(field)) != strict_io.canonical_json(value):
            raise ValueError(f'{path}: {field} mismatch')
    return piece, digest(raw)


def timing_values(cell, spec, piece):
    expected = writer.expected_keys({cell: spec}, AXES.slews_ps, AXES.loads_ff)
    expected = {key for key in expected if key[4] != 'leakage_power'}
    values = {}
    for group in ('pins', 'timing_arcs', 'sequential_constraints'):
        for row in piece[group]:
            key = tuple(row[field] for field in writer.FIELDS)
            value = row['value']
            quantity = key[4]
            category = ('pins' if quantity.endswith('_capacitance') else
                        'sequential_constraints' if quantity.endswith('_constraint') else 'timing_arcs')
            if (category != group or key not in expected or key in values
                    or type(value) not in (int, float) or not math.isfinite(value * 1000)
                    or (quantity.endswith(('_capacitance', '_transition')) and value <= 0)):
                raise ValueError(f'{cell}: invalid timing record {key}')
            values[key] = value * 1000  # ns to ps, or pF to fF
    if values.keys() != expected:
        raise ValueError(f'{cell}: missing timing measurements')
    for arc in writer.arcs(spec):
        if arc['timing'] in config.CONSTRAINT_TIMINGS:
            continue
        for edge in arc['edges']:
            for kind in ('cell_' + edge, edge + '_transition'):
                for slew in AXES.slews_ps:
                    row = [values[cell, arc['source'], arc['target'], arc['timing'], kind, slew, load, arc['when']]
                           for load in AXES.loads_ff]
                    if any(b <= a for a, b in zip(row, row[1:])):
                        raise ValueError(f'{cell}: {kind} does not increase with load at {slew} ps')
    return values


def vector(values):
    return '"' + ', '.join(format(v, '.12g') for v in values) + '"'


def table(kind, template, rows):
    return f'        {kind} ({template}) {{ values (' + ', '.join(map(vector, rows)) + '); }'


def library_header(corner):
    voltage, temperature, identity = config.corner_conditions(corner)
    lines = [f'library (zpdk45_v40_{identity}) {{', '  delay_model : table_lookup;',
             '  time_unit : "1ps";', '  capacitive_load_unit (1, ff);', '  voltage_unit : "1V";',
             '  current_unit : "1mA";', '  leakage_power_unit : "1nW";',
             f'  nom_voltage : {voltage:g};', f'  nom_temperature : {temperature};', '  nom_process : 1;',
             f'  default_operating_conditions : {corner};', '  default_max_transition : 120;',
             f'  operating_conditions ({corner}) {{ process : 1; voltage : {voltage:g}; temperature : {temperature}; }}']
    for edge in ('rise', 'fall'):
        for name, value in (('input_threshold', 50), ('output_threshold', 50),
                            ('slew_lower_threshold', 20), ('slew_upper_threshold', 80)):
            lines.append(f'  {name}_pct_{edge} : {value};')
    for name, axes in (
        ('delay', ('input_net_transition', 'total_output_net_capacitance')),
        ('constraint', ('constrained_pin_transition', 'related_pin_transition')),
        *power_tables.VARIABLES.items(),
    ):
        kind = 'power_lut_template' if name in power_tables.VARIABLES else 'lu_table_template'
        lines.append(f'  {kind} ({name}) {{')
        for index, variable in enumerate(axes, 1):
            values = AXES.loads_ff if 'capacitance' in variable else AXES.slews_ps
            lines.extend((f'    variable_{index} : {variable};', f'    index_{index} ({vector(values)});'))
        lines.append('  }')
    return lines


def power_groups(cell, spec, piece):
    expected = set()
    for event in inventory.events(cell, spec):
        if event.kind in ('clock_input', 'gate_input'):
            before = dict(event.before)
            if before[power_tables.active_data_pin(spec, before)] != event.q0:
                continue
        owner, related = (spec['output'], event.pin) if event.switching else (event.pin, '')
        expected.add((owner, related, power_tables.table_condition(event, spec)))
    groups = {}
    for item in piece['internal_power']:
        pin, related, when = key = item['pin'], item['related_pin'], item['when']
        if key not in expected or key in groups:
            raise ValueError(f'{cell}: unexpected or duplicate internal power group')
        if item['slews_ps'] != GRID['slews_ps'] or item['loads_ff'] != (GRID['loads_ff'] if related else []):
            raise ValueError(f'{cell}: wrong energy axes')
        lines = ['      internal_power () {']
        if related:
            lines.append(f'        related_pin : "{related}";')
        if when:
            lines.append(f'        when : "{when}";')
        for edge in power_tables.EDGES:
            quantity = edge + '_power'
            rows = item[quantity]
            if (len(rows) != len(AXES.slews_ps)
                    or any(len(row) != (len(AXES.loads_ff) if related else 1) for row in rows)
                    or any(type(v) not in (int, float) or not math.isfinite(v / 1e-15)
                           for row in rows for v in row)):
                raise ValueError(f'{cell}: invalid energy table')
            # OpenSTA expresses internal energy in the library's capacitance x voltage squared unit.
            energies = [[v / 1e-15 for v in row] for row in rows]
            if not related:
                energies = [[row[0] for row in energies]]
            lines.append(table(quantity, power_tables.OUTPUT if related else power_tables.INPUT, energies))
        groups[key] = [*lines, '      }']
    if groups.keys() != expected:
        raise ValueError(f'{cell}: missing internal power groups')
    return groups


def render_cell(cell, timing, power):
    spec = config.contracts((cell,))[cell]
    values = timing_values(cell, spec, timing)
    groups = power_groups(cell, spec, power)
    lines = [f'  cell ({cell}) {{', f'    area : {timing["area_um2"]:.12g};']
    for rail, kind in [('VDD', 'power'), ('VSS', 'ground')]:
        lines.append(f'    pg_pin ({rail}) {{ pg_type : primary_{kind}; voltage_name : "{rail}"; }}')
    if spec.get('sequential') == 'latch':
        lines.append('    latch (IQ, IQN) { data_in : "D"; enable : "G"; }')
    elif spec.get('sequential') == 'ff':
        clear = f' clear : "{spec["clear"]}";' if 'clear' in spec else ''
        state = spec['state'].removeprefix('IQ = ')
        clock = spec['clock'].removeprefix('posedge ')
        lines.append(f'    ff (IQ, IQN) {{ clocked_on : "{clock}"; next_state : "{state}";{clear} }}')
    states = [dict(state=list(bits.items()), q=q, leakage_w=0) for bits, q in inventory.states(cell, spec)]
    _, leaks = power_tables.payload(dict(events=[], leakage=states), spec)
    expected = {when for when, _ in leaks} if spec['output'] else {''}
    for leak in power['leakage_power']:
        when, watts = leak['when'], leak['watts']
        if (when not in expected or type(watts) not in (int, float) or watts < 0
                or not math.isfinite(watts / power_tables.W_PER_LEAKAGE_UNIT)):
            raise ValueError(f'{cell}: invalid leakage')
        expected.remove(when)
        lines.append(power_tables.render_leakage(when, watts).rstrip())
    if expected:
        raise ValueError(f'{cell}: missing leakage states')
    for pin in [*spec['inputs'], *([spec['output']] if spec['output'] else [])]:
        lines.append(f'    pin ({pin}) {{')
        if pin == spec['output']:
            lines.extend(('      direction : output;', f'      function : "{spec["function"]}";',
                          '      max_capacitance : 128;'))
        else:
            lines.append('      direction : input;')
            caps = []
            for edge in ('rise', 'fall'):
                kind = edge + '_capacitance'
                caps.append(values[cell, pin, pin, 'capacitance', kind, 40, 4, ''])
                lines.append(f'      {kind} : {caps[-1]:.12g};')
            lines.append(f'      capacitance : {caps[0]/2 + caps[1]/2:.12g};')
            if spec.get('clock', '').split()[-1:] == [pin]:
                lines.append('      clock : true;')
        for (owner, _, _), body in groups.items():
            if pin == owner:
                lines.extend(body)
        for arc in writer.arcs(spec):
            if arc['target'] != pin:
                continue
            source, timing_type, when = arc['source'], arc['timing'], arc['when']
            constraint = timing_type in config.CONSTRAINT_TIMINGS
            lines.extend(('      timing () {', f'        related_pin : "{source}";',
                          f'        timing_type : {timing_type};'))
            if when:
                lines.append(f'        when : "{when}";')
            if not constraint:
                lines.append(f'        timing_sense : {arc["sense"]};')
            for edge in arc['edges']:
                for kind in ([edge + '_constraint'] if constraint else ['cell_' + edge, edge + '_transition']):
                    rows = [[values[cell, source, pin, timing_type, kind, x, y, when]
                             for y in (AXES.slews_ps if constraint else AXES.loads_ff)] for x in AXES.slews_ps]
                    lines.append(table(kind, 'constraint' if constraint else 'delay', rows))
            lines.append('      }')
        lines.append('    }')
    return [*lines, '  }']


def assemble(timing_dir, power_dir, manifest, out):
    out = reseal_path(out, allow_missing=True)
    if out.exists():
        raise FileExistsError(out)
    timing_dir = reseal_path(timing_dir)
    power_dir = reseal_path(power_dir)
    _, _, bindings = verified_inputs(manifest)
    pieces, libraries = {}, {}
    with open_directory(out.parent, create=True), stage_output(out) as stage:
        for corner, (_, _, identity) in config.CORNERS.items():
            lines = library_header(corner)
            for cell in config.FINAL_CELLS:
                timing, timing_sha = read_piece(timing_dir, 'timing', cell, corner, bindings)
                power, power_sha = read_piece(power_dir, 'power', cell, corner, bindings)
                pieces[f'{corner}/{cell}'] = dict(timing=timing_sha, power=power_sha)
                lines.extend(render_cell(cell, timing, power))
            name = f'zpdk45_v40_{identity}.lib'
            raw = ('\n'.join([*lines, '}', ''])).encode('ascii')
            write_private_file(stage / name, raw)
            libraries[name] = digest(raw)
        record = dict(schema='zpdk45-v40-liberty-assembly-v1', **bindings, pieces=pieces, files=libraries,
                      cell_netlist_parasitics=CELL_PARASITICS, parasitic_ownership=reseal.PARASITIC_OWNERSHIP)
        write_private_file(stage / 'assembly_manifest.json', strict_io.canonical_json(record))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    corners = commands.add_parser('corners')
    corners.add_argument('--out', type=Path, required=True)
    corners.add_argument('--overwrite', action='store_true')
    commands.add_parser('seal-manifest').add_argument('--out-dir', type=Path, required=True)
    for kind in ('timing', 'power'):
        piece = commands.add_parser(kind)
        piece.add_argument('--cell', required=True, choices=config.FINAL_CELLS)
        piece.add_argument('--corner', required=True, choices=config.CORNERS)
        piece.add_argument('--out', required=True, type=Path)
        piece.add_argument('--manifest', type=Path)
    assembly = commands.add_parser('assemble')
    for argument in ('--timing-dir', '--power-dir', '--manifest', '--out'):
        assembly.add_argument(argument, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'corners':
            generate_corners(LIB, VARIATION, args.out, overwrite=args.overwrite)
        elif args.command in ('timing', 'power'):
            make_piece(args.command, args.cell, args.corner, args.out, args.manifest)
        elif args.command == 'assemble':
            assemble(args.timing_dir, args.power_dir, args.manifest, args.out)
        else:
            seal_manifest(args.out_dir)
    except (ValueError, OSError, ArithmeticError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(2, f'{error}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
