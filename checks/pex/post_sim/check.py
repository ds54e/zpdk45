# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare one inverter bench before and after saved-layout wire extraction."""
from bisect import bisect_left
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import CheckFailure, ROOT, main, single_thread_env
from checks.examples.waveforms import crossing
from checks.pex import netlist_oracle
from checks.pex.layout_rc import check as extraction
from env.lock import load_lock
from examples.analog.schematic import selectors
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex.layout_ports import parse_schematic

CHECK = 'pex/post_sim'
CELL = 'MY_INV'
PINS = ('IN', 'OUT', 'VDD', 'VSS')
TEMPERATURE_C = 27
LOAD_FF = 10
THRESHOLD = Decimal('0.5')

# Project values fixed before comparison. Readback allowances cover only
# the native time grid and the arithmetic of the ideal input source.
HIGH_RAIL_V = Decimal('0.9')
LOW_RAIL_V = Decimal('0.1')
MAX_RAIL_CHANGE_V = Decimal('0.010')
MIN_DELAY_CHANGE_PS = Decimal('1')
MAX_DELAY_CHANGE_PS = Decimal('100')
GRID_READBACK_PS = Decimal('1e-9')
INPUT_READBACK_V = Decimal('1e-9')
INPUT_EDGE_READBACK_PS = Decimal('1e-6')

TITLE = 'ZPDK45 inverter wire comparison'
COMPLETE = 'ZPDK45_TRANSIENT_COMPLETE'
WAVE = 'wave.dat'
NUMBER = re.compile(extraction.NUMBER, re.ASCII)
NATIVE_ERROR = re.compile(
    r'\b(?:error|fatal|abort(?:ed|ing)?|ignored|skipped|dropped)\b|'
    r'no such (?:vector|plot)|timestep too small|simulation interrupted|singular matrix|'
    r'unknown (?:model|param)|unrecogni[sz]ed param|invalid param|'
    r'can.t find.*model|could not find.*model|no matching.*bin|redefinition of \.subckt',
    re.I,
)


@dataclass(frozen=True)
class Pulse:
    delay_ps: int = 500
    edge_ps: int = 20
    period_ps: int = 2000
    stop_ps: int = 8000
    step_ps: Decimal = Decimal('0.5')

    def voltage(self, time_ps):
        if time_ps < self.delay_ps:
            return Decimal(0)
        phase = (time_ps - self.delay_ps) % self.period_ps
        if phase < self.edge_ps:
            return phase / self.edge_ps
        return min(Decimal(1), max(Decimal(0),
                   (self.period_ps // 2 + self.edge_ps - phase) / self.edge_ps))

    def input_edges(self):
        first_ps = self.delay_ps + Decimal(self.edge_ps) / 2
        half_period_ps = self.period_ps // 2
        return [(time_ps, index % 2 == 0)
                for index in range(self.stop_ps // half_period_ps + 1)
                if (time_ps := first_ps + index * half_period_ps) < self.stop_ps]


PULSE = Pulse()


def bench(dut, libraries):
    """Render one wrapper. Only the include filename changes between legs."""
    includes = [f'.lib "{path}" {section}' for path, section in libraries]
    return '\n'.join([
        TITLE,
        *includes,
        f'.include "{dut}"',
        f'.temp {TEMPERATURE_C}',
        'VS vss 0 0',
        'VDD vdd vss 1',
        f'XDUT in out vdd vss {CELL}',
        f'VIN in vss PULSE(0 1 {PULSE.delay_ps}p {PULSE.edge_ps}p {PULSE.edge_ps}p '
        f'{PULSE.period_ps // 2 - PULSE.edge_ps}p {PULSE.period_ps}p)',
        f'CLOAD out vss {LOAD_FF}f',
        '.control',
        'set noaskquit',
        'set wr_singlescale',
        'set wr_vecnames',
        'set numdgt=17',
        f'tran {PULSE.step_ps}p {PULSE.stop_ps}p 0 {PULSE.step_ps}p',
        'let input_v = v(in)',
        'let output_v = v(out)',
        f'wrdata {WAVE} input_v output_v',
        f'echo {COMPLETE}',
        'quit 0',
        '.endc',
        '.end',
        '',
    ])


def read_waveform(text, pulse):
    lines = iter(text.splitlines())
    if next(lines, '').lower().split() != ['time', 'input_v', 'output_v']:
        raise ValueError('waveform header must be time, input_v, output_v')
    rows = []
    for line in lines:
        fields = line.split()
        if len(fields) != 3:
            raise ValueError('waveform must have three numeric columns')
        try:
            seconds, vin, vout = map(Decimal, fields)
        except InvalidOperation as exc:
            raise ValueError('malformed waveform number') from exc
        if not all(map(math.isfinite, (seconds, vin, vout))):
            raise ValueError('nonfinite waveform value')
        if not all(NUMBER.fullmatch(value) for value in fields):
            raise ValueError('malformed waveform number')
        time_ps = seconds * 10**12
        if rows and not 0 < time_ps - rows[-1][0] <= pulse.step_ps + GRID_READBACK_PS:
            raise ValueError('waveform time is not increasing within the step bound')
        if abs(vin - pulse.voltage(time_ps)) > INPUT_READBACK_V:
            raise ValueError('input waveform differs from the declared pulse')
        rows.append((time_ps, vin, vout))
    if not rows or rows[0][0] != 0 or abs(rows[-1][0] - pulse.stop_ps) > GRID_READBACK_PS:
        raise ValueError('waveform does not cover the full transient')
    return rows


def crossings(rows, column):
    """Find threshold crossings, counting a sample on the threshold only once."""
    if rows[0][column] == THRESHOLD or rows[-1][column] == THRESHOLD:
        raise ValueError('ambiguous threshold at waveform endpoint')
    events = []
    previous = 0
    for index, row in enumerate(rows[1:], 1):
        value = row[column]
        if value == THRESHOLD:
            continue
        last = rows[previous]
        if (last[column] < THRESHOLD) != (value < THRESHOLD):
            if index - previous == 1:
                time_ps = crossing(last[0], row[0], last[column], value, THRESHOLD)
            elif index - previous == 2:
                time_ps = rows[index - 1][0]
            else:
                raise ValueError('ambiguous threshold plateau')
            events.append((time_ps, value > THRESHOLD))
        previous = index
    return events


@dataclass(frozen=True)
class Trace:
    input_edges: list
    output_edges: list
    settled: list
    points: int


def measure(text, pulse=PULSE):
    rows = read_waveform(text, pulse)
    inputs = crossings(rows, 1)
    expected = pulse.input_edges()
    if len(inputs) != len(expected) or any(
            rising != direction or abs(time_ps - target_ps) > INPUT_EDGE_READBACK_PS
            for (time_ps, rising), (target_ps, direction) in zip(inputs, expected)):
        raise ValueError('input edge count, direction or timing differs from the declared pulse')
    outputs = crossings(rows, 2)
    times = [row[0] for row in rows]
    settled = []
    for (start_ps, high_in), (end_ps, _) in zip(inputs, inputs[1:]):
        midpoint_ps = (start_ps + end_ps) / 2
        index = bisect_left(times, midpoint_ps)
        left, right = rows[index - 1], rows[index]
        out_v = left[2] + (right[2] - left[2]) * (midpoint_ps - left[0]) / (right[0] - left[0])
        settled.append((midpoint_ps, high_in, out_v))
    return Trace(inputs, outputs, settled, len(rows))


def delays(trace, pulse):
    if len(trace.output_edges) != len(trace.input_edges):
        raise ValueError('output_edge_count')
    end_times = [time_ps for time_ps, _ in trace.input_edges[1:]] + [pulse.stop_ps]
    readings = []
    for (in_ps, in_rises), (out_ps, out_rises), end_ps in zip(
            trace.input_edges, trace.output_edges, end_times, strict=True):
        if out_rises == in_rises or not in_ps <= out_ps < end_ps:
            raise ValueError('output_edge_pairing')
        readings.append((in_ps, out_ps, out_rises))
    return readings


def compare(pre, post, corner, pulse=PULSE):
    """Compare two observed waveforms independently of their circuit files."""
    result = dict(wire_corner=corner, units=dict(time='ps', voltage='V'),
                  points=dict(schematic=pre.points, extracted=post.points),
                  transitions=[], settled=[], failures=[])
    try:
        pre_edges, post_edges = delays(pre, pulse), delays(post, pulse)
    except ValueError as exc:
        result['failures'].append(str(exc))
    else:
        for (a_in, a_out, rises), (b_in, b_out, _) in zip(pre_edges, post_edges, strict=True):
            before, after = a_out - a_in, b_out - b_in
            change = after - before
            result['transitions'].append(dict(
                output_edge='rise' if rises else 'fall',
                schematic_input_ps=float(a_in), extracted_input_ps=float(b_in),
                schematic_ps=float(before), extracted_ps=float(after), delta_ps=float(change),
            ))
            if not MIN_DELAY_CHANGE_PS <= change <= MAX_DELAY_CHANGE_PS:
                result['failures'].append('delay_change')
    for (a_time, high_in, a), (b_time, _, b) in zip(pre.settled, post.settled, strict=True):
        change = b - a
        result['settled'].append(dict(input_v=int(high_in),
                                      schematic_sample_ps=float(a_time), extracted_sample_ps=float(b_time),
                                      schematic_v=float(a), extracted_v=float(b), delta_v=float(change)))
        if (max(a, b) > LOW_RAIL_V if high_in else min(a, b) < HIGH_RAIL_V):
            result['failures'].append('settled_rail')
        if abs(change) > MAX_RAIL_CHANGE_V:
            result['failures'].append('settled_change')
    result['failures'] = sorted(set(result['failures']))
    return result


def corner_errors(rows):
    """Compare native RC totals and each corresponding delay across corners."""
    low, typ, high = (rows[corner] for corner in ('low', 'typ', 'high'))

    def increasing(values):
        return all(math.isfinite(value) for value in values) and values[0] < values[1] < values[2]

    errors = []
    for field in ('total_R_ohm', 'total_C_F'):
        values = [row['extraction'][field] for row in (low, typ, high)]
        if not increasing(values):
            errors.append(f'{field}: requires low < typ < high, got {values}')
    edges = [row['transitions'] for row in (low, typ, high)]
    if not edges[0] or len({len(leg) for leg in edges}) != 1:
        errors.append('delay corners have missing or unequal transition counts')
        return errors
    for index, transitions in enumerate(zip(*edges, strict=True), 1):
        values = [row['delta_ps'] for row in transitions]
        if len({row['output_edge'] for row in transitions}) != 1 or not increasing(values):
            errors.append(f'delta_ps transition {index}: requires matching edges and low < typ < high, got {values}')
    return errors


def completed_rows(status, log, version):
    if status:
        raise ValueError(f'ngspice exited with status {status}')
    if match := NATIVE_ERROR.search(log):
        raise ValueError(f'ngspice reported {match[0]}')
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    if (lines.count(f'Circuit: {TITLE.lower()}') != 1 or lines.count(COMPLETE) != 1
            or lines[-2:] != [COMPLETE, f'ngspice-{version} done']):
        raise ValueError('ngspice did not finish the inverter transient')
    temperatures = re.findall(r'^Doing analysis at TEMP = (\S+) and TNOM = ', log, re.M)
    if len(temperatures) != 1 or float(temperatures[0]) != TEMPERATURE_C:
        raise ValueError('ngspice transient temperature differs')
    counts = re.findall(r'^No\. of Data Rows\s*:\s*([0-9]+)[ \t]*$', log, re.M)
    if len(counts) != 1 or int(counts[0]) < 1:
        raise ValueError('ngspice did not report one nonempty transient')
    return int(counts[0])


def require_fresh_waveform(path):
    if path.exists() or path.is_symlink():
        raise ValueError('waveform already exists before ngspice')


def library_inputs(kit):
    library_dir = kit/'libs.tech/ngspice'
    snapshots = {}
    for name, section in selectors('tt'):
        path = library_dir/name
        if not path.is_file() or path.resolve() != path or any(c in str(path) for c in '"\n\r'):
            raise ValueError(f'missing or unsafe installed library {name}')
        raw = path.read_bytes()
        cards = [tuple(line.lower().split()) for line in raw.decode().splitlines()]
        start, end = ('.lib', section), ('.endl', section)
        if cards.count(start) != 1 or cards.count(end) != 1 or cards.index(start) >= cards.index(end):
            raise ValueError(f'incomplete installed {name} section {section}')
        if any(card and card[0].startswith(('.lib', '.endl', '.inc', '.control', '.endc'))
               for card in cards[cards.index(start) + 1:cards.index(end)]):
            raise ValueError(f'external input in installed {name} section {section}')
        snapshots[path, section] = raw
    return snapshots


def verify_saved_inputs(path, expected, dut, source, libraries):
    if path.is_symlink() or not path.is_file() or path.read_text() != expected:
        raise ValueError('saved ngspice wrapper differs from the declared bench')
    if dut.is_symlink() or not dut.is_file() or dut.read_bytes() != source:
        raise ValueError('included subcircuit differs from the verified input')
    for (library, _), raw in libraries.items():
        if library.resolve() != library or library.read_bytes() != raw:
            raise ValueError(f'installed library changed during comparison: {library.name}')


def simulate(directory, dut, source, libraries, version):
    directory.mkdir()
    deck_path, waveform_path = directory/'bench.cir', directory/WAVE
    include = Path('..')/dut.name
    if directory.parent/dut.name != dut:
        raise ValueError('bench requires a sibling subcircuit include')
    wrapper = bench(include.as_posix(), libraries)
    deck_path.write_text(wrapper)
    verify_saved_inputs(deck_path, wrapper, dut, source, libraries)
    require_fresh_waveform(waveform_path)
    start = time.monotonic()
    process = subprocess.run(
        [executable('ngspice'), '-n', '-b', deck_path.name], cwd=directory,
        env=single_thread_env(extra={'HOME': str(directory), 'LC_ALL': 'C'}),
        capture_output=True, text=True,
    )
    elapsed = time.monotonic() - start
    log = process.stderr + '\n' + process.stdout
    (directory/'ngspice.log').write_text(log)
    verify_saved_inputs(deck_path, wrapper, dut, source, libraries)
    points = completed_rows(process.returncode, log, version)
    if not waveform_path.is_file() or waveform_path.is_symlink():
        raise ValueError(f'{directory.name}: ngspice produced no new waveform')
    trace = measure(waveform_path.read_text())
    if points != trace.points:
        raise ValueError('ngspice analysis row count differs from waveform')
    return trace, elapsed


def extract(case, work, corner, kit, inputs):
    path = work/f'{corner}.spice'
    start = time.monotonic()
    process = extraction.invoke(case, path, corner, kit, work)
    elapsed = time.monotonic() - start
    if process.returncode == 0 and (path.is_symlink() or not path.is_file()):
        raise ValueError('extraction produced no new subcircuit')
    deck, report = extraction.verify_extraction(process, path, case, corner, kit, inputs)
    resistance = {name: netlist_oracle.resistance(deck.text, 'OUT', nodes[0])
                  for name, nodes in deck.terminals.items()}
    capacitance = deck.capacitors.get(('OUT', 'VSS'), 0)
    if capacitance <= 0 or not all(math.isfinite(value) and value > 0 for value in resistance.values()):
        raise ValueError('extracted output lead must contain finite positive R and C')
    return path, dict(
        wall_seconds=elapsed, resistor_count=report['resistor_count'],
        capacitor_count=len(deck.capacitors), out_to_drain_ohm=resistance, out_to_vss_F=capacitance,
        total_R_ohm=math.fsum(row[3] for row in netlist_oracle.elements(deck.text, 'R')),
        total_C_F=math.fsum(deck.capacitors.values()),
    ), deck.text.encode()


def replay_usage(work, case, kit, version):
    """Run the installed recipe with the checked fixture at its example paths."""
    page = (kit/extraction.USAGE).read_text()
    blocks = re.findall(r'^```[^\n]*\n(.*?)^```[ \t]*$', page, re.M | re.S)
    if not blocks or not blocks[-1].strip():
        raise ValueError('expected a final fenced simulation recipe')

    cwd = Path(tempfile.mkdtemp(prefix='usage-', dir=work))
    fixture = cwd/'build/own-layout'
    fixture.mkdir(parents=True)
    for filename, path in (('inverter.gds', case.gds), ('inverter.spice', case.schematic),
                           ('inverter-placements.json', case.placements)):
        (fixture/filename).symlink_to(path)
    (cwd/'tools').symlink_to(ROOT/'tools', target_is_directory=True)
    env = single_thread_env(extraction.extraction_env(kit, cwd))
    # KLayout reads UTF-8 kit metadata, and ngspice needs decimal points.
    env.update(PATH=os.pathsep.join((str(Path(executable('ngspice')).parent), env['PATH'])),
               HOME=str(cwd), LC_ALL='C.UTF-8')
    process = subprocess.run(['sh', '-eu', '-c', blocks[-1]], cwd=cwd, env=env,
                             capture_output=True, text=True)
    (cwd/'recipe.log').write_text(process.stdout + process.stderr)
    if process.returncode:
        raise ValueError(f'shell exited with status {process.returncode}; see {cwd.name}/recipe.log')
    lines = process.stdout.splitlines()
    if len(lines) != 1:
        raise ValueError('expected one simulation run directory from the recipe')
    saved = Path(lines[0])
    if saved.parent != cwd/'build' or saved.is_symlink() or not saved.is_dir():
        raise ValueError('recipe did not report a fresh simulation run directory')

    for leg in ('schematic', 'low', 'typ', 'high'):
        native = work/(leg if leg == 'schematic' else f'extracted-{leg}')
        for replayed, checked in (
                (saved/f'{leg}.spice', work/f'{leg}.spice'),
                (saved/leg/'bench.cir', native/'bench.cir'),
                (saved/leg/WAVE, native/WAVE)):
            if (replayed.is_symlink() or not replayed.is_file()
                    or replayed.read_bytes() != checked.read_bytes()):
                raise ValueError(f'{leg} leg: recipe {replayed.name} differs from the checked run')
        log = saved/leg/'ngspice.log'
        if log.is_symlink() or not log.is_file():
            raise ValueError(f'{leg} leg: recipe did not save an ngspice log')
        try:
            completed_rows(0, log.read_text(), version)
        except ValueError as exc:
            raise ValueError(f'{leg} leg: {exc}') from exc


@contextmanager
def product_leg(name):
    """Report invalid native products as check failures with their leg name."""
    try:
        yield
    except ValueError as exc:
        raise AssertionError(f'{name}: {exc}') from exc


def run(work):
    from klayout import db
    from checks.pex.layout_ports import fixtures

    kit = (ROOT/'build/pdk').resolve()
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    version, = (pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
    for name in ('ngspice', 'klayout'):
        if not os.access(executable(name), os.X_OK):
            raise RuntimeError(f'pinned {name} is not executable')
    versions = dict(ngspice=version, klayout=db.__version__)
    libraries = library_inputs(kit)
    measurements = dict(
        device_corner='tt', temperature_c=TEMPERATURE_C, load_fF=LOAD_FF, ports=PINS,
        libraries=[dict(file=path.name, section=section, sha256=sha256(raw).hexdigest())
                   for (path, section), raw in libraries.items()],
        corners={}, controls={},
    )
    counts = dict(corners=0, negative_controls=0)
    inputs = Inputs(kit)
    guide = fixtures.guide(work/'guide', kit)
    case = extraction.add_lead(db, guide, work, inputs, extraction.LEAD_LENGTH_UM)
    with product_leg('schematic leg'):
        source = case.schematic.read_bytes()
        schematic = parse_schematic(source.decode(), kit)
        if schematic.pins != PINS or schematic.reference['circuit'] != CELL:
            raise ValueError('schematic subcircuit or ordered public pins differ from the bench')
        schematic_path = work/'schematic.spice'
        schematic_path.write_bytes(source)
        pre, elapsed = simulate(work/'schematic', schematic_path, source, libraries, version)
    measurements['schematic_wall_seconds'] = elapsed
    measurements['schematic_dut_sha256'] = sha256(source).hexdigest()

    def try_corner(corner):
        with product_leg(f'extracted {corner} leg'):
            path, rc, actual = extract(case, work, corner, kit, inputs)
            if case.schematic.read_bytes() != source:
                raise ValueError('extraction ran against a different schematic input')
            post, seconds = simulate(work/f'extracted-{corner}', path, actual, libraries, version)
            score = compare(pre, post, corner)
        measurements['corners'][corner] = dict(score, extraction=rc, wall_seconds=seconds,
                                              dut_sha256=sha256(actual).hexdigest())
        counts['corners'] += 1
        return path, actual

    try_corner('low')
    typical, original = try_corner('typ')

    # Keep the same wrapper and let the waveform comparison alone reject
    # a schematic substituted for the extracted DUT.
    for name, path, raw, expected_failures in (
        ('schematic_substitution', schematic_path, source, {'delay_change'}),
        ('extra_output_capacitor', work/'extra-cap.spice',
         original.replace(b'.ends MY_INV\n', b'COVERLOAD OUT VSS 1e-11\n.ends MY_INV\n'),
         {'output_edge_count', 'delay_change'}),
    ):
        if path != schematic_path:
            if raw == original:
                raise AssertionError('could not insert the overload capacitor')
            path.write_bytes(raw)
        with product_leg(f'{name} control'):
            trace, seconds = simulate(work/name, path, raw, libraries, version)
            score = compare(pre, trace, 'typ')
        failures = set(score['failures'])
        rejected = bool(failures & expected_failures)
        if name == 'schematic_substitution':
            rejected = failures == expected_failures and all(
                row['delta_ps'] == 0 for row in score['transitions'])
        measurements['controls'][name] = dict(score, rejected=rejected, wall_seconds=seconds)
        counts['negative_controls'] += int(rejected)

    with product_leg('restored typ leg'):
        restored, seconds = simulate(work/'restored', typical, original, libraries, version)
        measurements['restored'] = dict(compare(pre, restored, 'typ'), wall_seconds=seconds)
    # The final corner is held out until the ordinary runs and controls are done.
    try_corner('high')
    with product_leg('documented command replay'):
        replay_usage(work, case, kit, version)
    errors = [f'{corner} wire comparison: {", ".join(row["failures"])}'
              for corner, row in measurements['corners'].items() if row['failures']]
    errors.extend(corner_errors(measurements['corners']))
    if measurements['restored']['failures']:
        errors.append('restored typical wire comparison failed')
    errors.extend(f'{name} control was accepted'
                  for name, score in measurements['controls'].items() if not score['rejected'])
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main(CHECK, run))
