#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the installed passive tank and distinguish physical and circuit faults."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from dataclasses import dataclass
import math
import re
import shutil
import subprocess
import tempfile

from checks.common import ROOT, CheckFailure, main, write_json
from checks.drc import runtime
from checks.examples.check import check_installed_deck, check_installed_netlist
from checks.lvs.inductor import refused
from checks.schematic.check import Native
from examples.analog.layout.passive import tank
from examples.inductor.tank import bench, design
from generators.digital.stdcells.gds import write_gds
from generators.klayout import generate, netlist_ref
from tools.zpdk45_drc import report_counts


TANK_README = Path('examples/inductor/tank/README.md')
# REUSE-IgnoreStart
TABLE_PREFIX = """<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Current-driven LC tank

The metal10 spiral and a metal1–metal5 MOM capacitor connect in parallel
between `P` and `RET`. In the bench, `RET` and coil pin `B` are at ground.
The coil uses `typ` from `zpdk45_inductor.lib` and the capacitor uses `typ`
from `zpdk45_passive.lib`, both at 27 °C. A 1 µA AC current
enters `P`. A separate transient analysis uses a single 1 µA pulse and
then measures the free voltage oscillation. The layout places the capacitor
and both via stacks beside the winding.

The four-turn coil has an 80 µm outside span, 1.6 µm traces and 1.5 µm
gaps. The 128 MOM fingers are 50 µm long. The nominal component values
are 21.55 Ω, 2.097 nH and 1.402 pF. These dimensions and bench settings
are project choices. [Build and run the example](../../../docs/guide/spiral-inductor.md)

## Reading the measurements

For series resistance `R` and inductance `L` in parallel with capacitance
`C`, the port impedance is `Z(s) = (R + sL)/(1 + sRC + s²LC)`.
Let `f₀ = 1/(2π√(LC))` and `a = R²C/L`. The peak of the impedance magnitude
is at `f₀ √(√(1 + 2a) − a)`. The damped oscillation period is
`1/(f₀ √(1 − a/4))`, and the amplitude decay time is `2L/R`.
The bench reads the peak inside the sweep. For successive positive voltage
crests after release it divides their time separation by the natural
logarithm of their amplitude ratio to recover the decay time.

The project acceptance band is 1% for impedance magnitude throughout the
sweep, peak frequency, peak impedance, ring-down period and decay time. A separate control uses ideal L and C
with a small series resistance of `0.01 √(L/C)`. Its peak must lie within
0.5% of `f₀`. Opening the underpass leaves a capacitive response. In that
simulation a separate 1 TΩ resistor across the port supplies the DC return. Halving
the MOM finger count moves the peak outside the nominal band. Flat LVS
also detects both changes and a bridge between adjacent turns.

## Nominal simulation

| Quantity | Circuit equation | ngspice |
| --- | ---: | ---: |
""".splitlines()
# REUSE-IgnoreEnd
TABLE_ROWS = (
    ('peak_hz', 'Impedance peak frequency', 1e-9, 5, 'GHz'),
    ('peak_ohm', 'Peak impedance magnitude', 1, 5, 'Ω'),
    ('period_s', 'Ring-down period', 1e12, 2, 'ps'),
    ('decay_s', 'Amplitude decay time', 1e12, 2, 'ps'),
    ('low_loss_hz', 'Low-loss peak frequency', 1e-9, 5, 'GHz'),
)
TABLE_SUFFIX = """
The open gives a decreasing capacitive impedance across the sweep. The
64-finger MOM moves the peak to 4.145 GHz. The nominal layout has zero DRC
violations and 19 metal density warnings. Flat LVS matches the Xschem
circuit and rejects an open underpass, a bridged turn and the smaller MOM.

To reproduce the comparison after building the kit, run this command from
the checkout root in the pinned tool environment. The JSON report gives
both the measured and calculated values in SI units.

```sh
python checks/examples/tank/check.py --out build/checks/examples/tank.json
```

## Frequency limits
""".splitlines()

GUIDE = ROOT/'docs/guide/spiral-inductor.md'
READBACK_LEAD = 'Both data files are in `build/tank/`.'
PARAGRAPH_BREAK = re.compile(
    r'\n[ \t]*\n|^[ \t]{0,3}#{1,6}(?:[ \t]+.*)?$|'
    r'^[^\n]+\n[ \t]{0,3}(?:=+|-+)[ \t]*$', re.M
)
READBACK_FILE = re.compile(r'\bIn `(impedance\.dat|ring\.dat)`,')
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
READING = re.compile(rf'({NUMBER})(?: (\S+))?')
PEAK_CLAUSE = r'\bpeak near\b'
PERIOD_CLAUSE = r'\bcrests are about\b'
DECAY_CLAUSE = r'\bdecay time of\b'
TIME_UNITS = {'s': 1, 'ms': 1e-3, 'µs': 1e-6, 'ns': 1e-9, 'ps': 1e-12, 'fs': 1e-15}
# Find candidates by their wording before looking for a value.
GUIDE_QUANTITIES = (
    ('peak_hz', 'peak frequency', 'impedance.dat', PEAK_CLAUSE, r'(.*?)(?= and\b|$)',
     {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}),
    ('peak_ohm', 'peak impedance', 'impedance.dat', PEAK_CLAUSE, r'.*? and\b(.*)',
     {'Ω': 1, 'mΩ': 1e-3, 'kΩ': 1e3, 'MΩ': 1e6}),
    ('period_s', 'ring-down period', 'ring.dat', PERIOD_CLAUSE, r'(.*?)\bapart\b', TIME_UNITS),
    ('decay_s', 'amplitude decay time', 'ring.dat', DECAY_CLAUSE, r'(.*)', TIME_UNITS),
)


@dataclass(frozen=True)
class ReadingDisagreement:
    location: str
    number: str
    unit: str
    measured_si: float
    scale: float

    def __str__(self):
        return (f'{self.location}: printed {self.number} {self.unit}, '
                f'measured {self.measured_si / self.scale:g} {self.unit}'
                f' (outside the {bench.RESPONSE_LIMIT:.1%} band)')


def guide_readback_paragraph(guide):
    guide = re.sub(r'^[ \t]*<!--.*?-->[ \t]*\n?|<!--.*?-->', '', guide, flags=re.M | re.S)
    paragraphs = [' '.join(part.split()) for part in PARAGRAPH_BREAK.split(guide)]
    readbacks = [paragraph for paragraph in paragraphs if paragraph.startswith(READBACK_LEAD)]
    assert len(readbacks) == 1, (
        f'{GUIDE.name}: expected one tank readback paragraph, found {len(readbacks)}'
    )
    return readbacks[0]


def guide_disagreements(paragraph, measured):
    """Compare the guide's named waveform claims with the nominal SI record."""
    sections = READBACK_FILE.split(paragraph)
    sentences = [(file, sentence) for file, section in zip([None, *sections[1::2]], sections[::2])
                 for sentence in re.split(r'[.!?](?: |$)', section)]
    errors = {}
    for key, label, file, anchor, pattern, units in GUIDE_QUANTITIES:
        candidates = [(source, sentence[match.end():]) for source, sentence in sentences
                      for match in re.finditer(anchor, sentence)]
        location = f'{GUIDE.name} ({file}), {label}'
        if not candidates:
            errors[key] = f'{location}: missing printed value'
            continue
        if len(candidates) != 1:
            errors[key] = f'{location}: expected one claim, found {len(candidates)}'
            continue
        (source, suffix), = candidates
        if source != file:
            errors[key] = f'{location}: expected the claim in the discussion of {file}'
            continue
        value = re.match(pattern, suffix)
        claim = value[1].strip() if value else ''
        if not claim:
            errors[key] = f'{location}: missing printed value'
            continue
        reading = READING.fullmatch(claim)
        if reading is None:
            errors[key] = f'{location}: expected one printed value with a unit, found {claim!r}'
            continue
        number, unit = reading.groups()
        if unit is None:
            errors[key] = f'{location}: missing unit in printed {number}'
            continue
        if unit not in units:
            errors[key] = f'{location}: inappropriate unit in printed {number} {unit}'
            continue
        scale = units[unit]
        measured_in_unit = measured[key] / scale
        if not abs(float(number) / measured_in_unit - 1) <= bench.RESPONSE_LIMIT:
            errors[key] = ReadingDisagreement(location, number, unit, measured[key], scale)
    return errors


def check_guide_readings(paragraph, measured):
    if errors := guide_disagreements(paragraph, measured):
        raise AssertionError('. '.join(map(str, errors.values())))
    fault, edits = re.subn(rf'({DECAY_CLAUSE} ){NUMBER} [^\s.!?]+', r'\g<1>95 ps', paragraph)
    assert edits == 1, f'{GUIDE.name}: expected one decay claim to change, found {edits}'
    errors = guide_disagreements(fault, measured)
    decay = errors.get('decay_s')
    assert (errors.keys() == {'decay_s'} and isinstance(decay, ReadingDisagreement)
            and float(decay.number) == 95 and decay.unit == 'ps' and decay.measured_si == measured['decay_s']), (
        f'{GUIDE.name}: decay control expected a numeric disagreement for printed 95 ps, '
        f'got {"; ".join(map(str, errors.values())) or "no disagreement"}'
    )
    assert not guide_disagreements(paragraph, measured), f'{GUIDE.name}: intact readings failed after decay control'
    return str(decay)


def measured_table_cells(measurements):
    values = dict(measurements['measured'], low_loss_hz=measurements['low_loss_hz'])
    return {key: f'{values[key] * scale:.{places}f} {unit}'
            for key, _, scale, places, unit in TABLE_ROWS}


def read_measured_table(path):
    """Read the UTF-8 page with LF as the only line separator."""
    return path.read_bytes().decode('utf-8').split('\n')


def measured_table_disagreements(lines, measurements):
    """Compare the ngspice cells at their fixed positions in the example."""
    first = len(TABLE_PREFIX)
    end = first + len(TABLE_ROWS)
    assert lines[:first] == TABLE_PREFIX, f'{TANK_README}: expected fixed lines 1–{first}'
    assert lines[end:end+len(TABLE_SUFFIX)] == TABLE_SUFFIX, (
        f'{TANK_README}: expected the end of the five-row table and fixed lines {end + 1}–{end + len(TABLE_SUFFIX)}'
    )
    cells = measured_table_cells(measurements)
    errors = {}
    for index, (key, quantity, _, _, _) in enumerate(TABLE_ROWS, start=first):
        prefix = f'| {quantity} | '
        row = lines[index]
        # The equation comparison owns the value in the middle cell.
        equation, separator, measured = row.removeprefix(prefix).partition(' | ')
        assert (row.startswith(prefix) and separator and equation and equation == equation.strip()
                and '|' not in equation
                and measured.endswith(' |') and '|' not in measured[:-2]), (
            f'{TANK_README}:{index + 1}: expected the {quantity} row with Circuit equation and ngspice cells'
        )
        printed = measured[:-2]
        if printed != cells[key]:
            errors[key] = f'{quantity} (ngspice): printed {printed}, expected {cells[key]}'
    return errors


def check_measured_table(lines, measurements):
    if errors := measured_table_disagreements(lines, measurements):
        raise AssertionError('\n'.join(errors.values()))
    sampled = measured_table_cells(measurements)['peak_hz']
    equation = f'{measurements["expected"]["peak_hz"] * 1e-9:.5f} GHz'
    fault = lines.copy()
    first = len(TABLE_PREFIX)
    fault[first] = fault[first].removesuffix(f'{sampled} |') + f'{equation} |'
    errors = measured_table_disagreements(fault, measurements)
    expected = f'Impedance peak frequency (ngspice): printed {equation}, expected {sampled}'
    assert errors == {'peak_hz': expected}, f'measured peak control: expected {expected}, got {errors}'
    assert not measured_table_disagreements(lines, measurements), 'intact ngspice table failed after peak control'
    return errors['peak_hz']


def within(label, value, expected, band):
    if not abs(value / expected - 1) <= band:
        raise AssertionError(f'{label}: measured {value:g}, expected {expected:g} within {band:.1%}')


def check_ac_grid(curve, deck, nominal_f0):
    points, start_hz, stop_hz = bench.ac_sweep(nominal_f0)
    assert len(curve) == points, (
        f'{deck}: AC frequency grid expected {points} samples, observed {len(curve)}'
    )
    step_hz = (stop_hz - start_hz)/(points - 1)
    for index, (observed, _) in enumerate(curve):
        expected = start_hz + index*step_hz
        # Allow the same printed-frequency roundoff as the ngspice AC waveform check.
        if not math.isclose(observed, expected, rel_tol=1e-7):
            raise AssertionError(f'{deck}: AC frequency grid at sample {index}: '
                                 f'expected {expected:.17g} Hz, observed {observed:.17g} Hz')


def check_time_grid(ring, data, nominal_f0):
    start_s, stop_s, max_step_s = bench.transient_request(nominal_f0)
    start, stop = ring[0][0], ring[-1][0]
    if start != start_s:
        raise AssertionError(f'{data}: transient start: observed {start:.17g} s, requested {start_s:.17g} s')
    if not math.isclose(stop, stop_s, rel_tol=0, abs_tol=1e-18):
        raise AssertionError(f'{data}: transient stop: observed {stop:.17g} s, requested {stop_s:.17g} s')
    limit = max_step_s*(1+1e-7)
    largest = 0
    for index, ((left, _), (right, _)) in enumerate(zip(ring, ring[1:]), start=1):
        gap = right - left
        if not 0 < gap <= limit:
            raise AssertionError(f'{data}: transient time gap between samples '
                                 f'{index-1} ({left:.17g} s) and {index} ({right:.17g} s): '
                                 f'observed {gap:.17g} s, limit {limit:.17g} s')
        largest = max(largest, gap)
    return largest


def simulation(native, path, nominal_f0, *, transient=False):
    folder = path.parent
    # The two installed decks share a directory. Require fresh data from each.
    for name in ('impedance.dat', 'ring.dat'):
        (folder/name).unlink(missing_ok=True)
    result = native.invoke('ngspice', ['-n', '-b', path.name], folder, path.stem)
    log = result.stdout + result.stderr
    assert result.returncode == 0 and 'error' not in log.lower() and 'aborted' not in log.lower(), log[-2000:]
    data = folder/'impedance.dat'
    rows = (line.split() for line in data.read_text().splitlines())
    curve = [(float(hz), float(z)) for hz, z in rows]
    # Checking the expected frequency at each index also verifies order.
    check_ac_grid(curve, path.relative_to(native.work), nominal_f0)
    if any(not math.isfinite(z) for _, z in curve):
        raise ValueError(f'Invalid sample in {data.name}')
    assert all(z > 0 for _, z in curve)
    ring = None
    if transient:
        data = folder/'ring.dat'
        ring = bench.read_curve(data)
        check_time_grid(ring, data.relative_to(native.work), nominal_f0)
    return curve, ring


def check_ac_grid_control(curve, deck, nominal_f0):
    control = curve.copy()
    index = 100
    hz, z = control[index]
    control[index] = ((hz + control[index + 1][0])/2, z)
    try:
        check_ac_grid(control, deck, nominal_f0)
    except AssertionError as error:
        if not str(error).startswith(f'{deck}: AC frequency grid at sample {index}: '):
            raise
    else:
        raise AssertionError(f'{deck}: AC frequency grid control missed sample {index}')
    control[index] = curve[index]
    check_ac_grid(control, deck, nominal_f0)


def check_time_grid_control(ring, data, nominal_f0, readings):
    released = 0.5/nominal_f0
    second_crest = bench.ringdown_crests(ring, released)[1][0]
    _, _, max_step_s = bench.transient_request(nominal_f0)
    # Start halfway from the second crest to the stop and drop just over two steps.
    midpoint = (second_crest + ring[-1][0])/2
    first = next(i for i, (time, _) in enumerate(ring) if time > midpoint)
    left = ring[first-1][0]
    right = next(i for i in range(first, len(ring)) if ring[i][0] - left > 2*max_step_s)
    assert right < len(ring)-1, f'{data}: transient gap control must retain the stop sample'
    control = ring.copy()
    del control[first:right]
    assert bench.ringdown(control, released) == readings, f'{data}: transient gap control changed crest readings'
    try:
        check_time_grid(control, data, nominal_f0)
    except AssertionError as error:
        diagnostic = str(error)
        if not diagnostic.startswith(f'{data}: transient time gap between samples {first-1} '):
            raise
    else:
        raise AssertionError(f'{data}: transient gap control was accepted between samples {first-1} and {first}')
    largest = check_time_grid(ring, data, nominal_f0)
    assert bench.ringdown(ring, released) == readings, f'{data}: intact crest readings changed after gap control'
    return dict(start_s=ring[0][0], stop_s=ring[-1][0], largest_step_s=largest,
                control_gap_s=ring[right][0] - left, control_error=diagnostic)


def electrical(native, installed, circuit, changed):
    sim = installed/'sim'
    nominal = sim/'nominal.cir'
    rlc = bench.components()
    expected = rlc.response()
    check_installed_deck(nominal.read_text(), circuit)
    curve, _ = simulation(native, sim/'low-loss.cir', rlc.f0)
    low_loss, _ = bench.peak(curve)
    within('low-loss peak', low_loss, rlc.f0, bench.PEAK_LIMIT)
    (sim/'impedance.dat').rename(sim/'low-loss.dat')
    curve, ring = simulation(native, nominal, rlc.f0, transient=True)
    for hz, z in curve:
        within('nominal impedance', z, abs(rlc.impedance(hz)), bench.RESPONSE_LIMIT)
    frequency, impedance = bench.peak(curve)
    period, decay = bench.ringdown(ring, 0.5/rlc.f0)
    measured = dict(peak_hz=frequency, peak_ohm=impedance, period_s=period, decay_s=decay)
    for key in expected:
        within(key, measured[key], expected[key], bench.RESPONSE_LIMIT)
    assert 2*math.pi*frequency*rlc.l > rlc.r
    check_ac_grid_control(curve, nominal.relative_to(native.work), rlc.f0)
    transient_grid = check_time_grid_control(ring, (sim/'ring.dat').relative_to(native.work),
                                             rlc.f0, (period, decay))

    def fault_curve(label, text):
        folder = native.work/label
        folder.mkdir()
        path = folder/'fault.cir'
        path.write_text(bench.deck(text, rlc, native.library_dir, transient=False))
        return simulation(native, path, rlc.f0)[0]

    # Leave the underpass open. A separate 1 TΩ port bleed sets the DC operating point.
    original = 'Xcoil P RET '
    assert circuit.count(original) == 1
    opened = circuit.replace(original, 'Rbias P RET 1e12\nXcoil P open_end ')
    open_curve = fault_curve('open-underpass', opened)
    assert all(left[1] > right[1] for left, right in zip(open_curve, open_curve[1:]))
    for hz, z in open_curve:
        within('open capacitive impedance', z, 1/(2*math.pi*hz*rlc.c), bench.RESPONSE_LIMIT)
    changed_peak, _ = bench.peak(fault_curve('changed-cap', design.netlist(changed)))
    assert abs(changed_peak/expected['peak_hz']-1) > bench.RESPONSE_LIMIT
    within('changed MOM peak', changed_peak, bench.components(changed).response()['peak_hz'],
           bench.RESPONSE_LIMIT)
    return dict(components=vars(rlc), expected=expected, measured=measured, transient_grid=transient_grid,
                low_loss_hz=low_loss, ideal_hz=rlc.f0, changed_cap_hz=changed_peak)


def physical(work, installed, native_path, reference, changed):
    layout = installed/'layout/TANK.gds'
    report = work/'tank.lyrdb'
    drc = runtime.invoke(ROOT/'build/pdk/libs.tech/klayout/drc/zpdk45.drc', layout, report)
    markers, warnings = report_counts(report, generate.load_tech())
    assert all(key in warnings for key in markers), markers

    def compare(path, match, source=native_path):
        label = path.stem + '-' + source.stem
        report = work/(label+'.lvsdb')
        result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--layout', str(path),
            '--netlist', str(source), '--cell', 'TANK', '--report', str(report)],
            capture_output=True, text=True)
        (work/(label+'-lvs.log')).write_text(result.stdout+result.stderr)
        status = 'match' if match else 'mismatch'
        assert result.returncode == int(not match) and report.stat().st_size > 0, result.stderr
        assert result.stdout.strip() == f'LVS: {status} (connectivity and drawn device parameters)'

    compare(layout, True)
    source = work/'reference.json'
    source.write_text(netlist_ref.dumps(reference))
    for fault, cause in [('open', 'IND_UNDERPASS'), ('bridge', 'IND_WINDING')]:
        path = work/(fault+'.gds')
        write_gds(tank(design.COIL, design.MOM, design.PORTS, fault), path)
        refused(path, cause, source)
    path = work/'changed-cap.gds'
    write_gds(tank(design.COIL, changed, design.PORTS), path)
    compare(path, False)
    changed_reference = work/'resized.spice'
    changed_reference.write_text(design.netlist(changed))
    compare(path, True, changed_reference)
    return sum(markers.values()), drc['version']


def run(out):
    work = Path(tempfile.mkdtemp(prefix='run-', dir=out)).resolve()
    native = Native(work)
    versions = native.preflight()
    relative = Path('examples/inductor/tank')
    kit = ROOT/'build/pdk'
    schematic = kit/relative/'schematic'
    native.env.update(PDK_ROOT=str(kit.parent), PDK=kit.name)
    # Preserve installed deck bytes and relative library paths in a writable copy.
    installed = shutil.copytree(kit/relative, native.pdk/relative)
    libraries = kit/'libs.tech/ngspice'
    for name in design.LIBRARIES:
        shutil.copyfile(libraries/name, native.library_dir/name)
    with native.rc.open('a') as rc:
        rc.write('source {'+str(schematic/'xschemrc')+'}\n')
    text = native.netlist_file(schematic/'TANK.sch', 'xschem')
    native_path = work/'TANK.spice'
    native_path.write_text(text)
    circuit = (installed/'netlist/tank.spice').read_text()
    check_installed_netlist(circuit, text, 'TANK')
    reference, ignored = netlist_ref.parse(text, 'TANK')
    assert [line for line in ignored if line != '.end'] == [
        f'.lib {libraries/name} {design.SECTION}' for name in design.LIBRARIES], ignored
    changed = dict(design.MOM, fingers=design.MOM['fingers']//2)
    measurements = electrical(native, installed, circuit, changed)
    write_json(work/'measurements.json', measurements)
    warnings, versions['klayout'] = physical(work, installed, native_path, reference, changed)
    counts = dict(installed_netlists=1, drc_clean=1, density_warnings=warnings,
                  lvs_matched=1, negative_controls=5, ac_grid_controls=1, time_grid_controls=1)
    try:
        paragraph = guide_readback_paragraph(GUIDE.read_text(encoding='utf-8'))
        guide_decay_control = check_guide_readings(paragraph, measurements['measured'])
    except AssertionError as error:
        raise CheckFailure([str(error)], counts, versions, measurements=measurements) from error
    counts.update(guide_readings=len(GUIDE_QUANTITIES), guide_reading_controls=1)
    return dict(tool_versions=versions, measurements=measurements, counts=counts,
                guide_decay_control=guide_decay_control)


def run_with_measured_table(out):
    result = run(out)
    measurements = result['measurements']
    counts = result['counts']
    try:
        lines = read_measured_table(ROOT/TANK_README)
        result['measured_peak_control'] = check_measured_table(lines, measurements)
    except AssertionError as error:
        raise CheckFailure([str(error)], counts, result['tool_versions'], measurements=measurements) from error
    counts.update(measured_table_readings=len(TABLE_ROWS), measured_table_controls=1)
    return result


if __name__ == '__main__':
    raise SystemExit(main('examples/tank', run_with_measured_table))
