# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract and characterize the routed comparator with the pinned tools."""
from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from itertools import product
import math
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, job_budget, write_json
from checks.contract_core import EvidenceError, SemanticError, load_json_bounded
from checks.examples.waveforms import edges
from checks.mixed import comparator_route
from checks.pex import netlist_oracle
from checks.pex.layout_rc import check as wire_check
from checks.pex.post_sim.check import NATIVE_ERROR
from env.lock import load_lock
from examples.analog import comparator_package as package
from examples.analog.layout import build as drawing
from examples.analog.schematic import selectors
from examples.analog.sim import benches, netlist
from generators.klayout.manifest import executable
from generators.pcells import mos, tap
from generators.pcells.tapvia import Inputs
from generators.pex import layout_ports
from tools.zpdk45_lvs import read_netgen_report

MASTER = comparator_route.MASTER
PINS = ('VDD', 'VSS', 'VRAMP', 'VIN', 'IBIAS', 'CMP')
RC_CORNERS = ('low', 'typ', 'high')
SMOKE_PVT = (('tt', 27), ('ss', 125), ('ff', -40))
FULL_PVT = tuple(product(('tt', 'ss', 'ff', 'sf', 'fs'), (-40, 27, 125)))
BIASES_UA = (8, 10, 12)
SUPPLIES = (Decimal('0.90'), Decimal('0.95'), Decimal('1.00'))
NGSPICE = '44.2'
COMPLETE = 'ZPDK45_COMPARATOR_TRANSIENT_COMPLETE'
STEP_PS = float(benches.COMPARATOR_SAMPLING['max_step_ps'])
HOLD_NS = benches.COMPARATOR_SAMPLING['hold_ns']
# Use the nominal bench input excursion at every supply, including 0.90 V,
# so that the ramp reaches every input setpoint at the frozen slew rate.
RAMP_END_V = benches.SUPPLY_V
RAMP_SLOPE_V_PER_NS = benches.comparator_slope_v_per_ns()
RAMP_NS = RAMP_END_V / RAMP_SLOPE_V_PER_NS
RISE_START_NS = HOLD_NS
RISE_END_NS = RISE_START_NS + RAMP_NS
FALL_START_NS = RISE_END_NS + HOLD_NS
FALL_END_NS = FALL_START_NS + RAMP_NS
STOP_NS = FALL_END_NS + HOLD_NS
SOURCE_OHM = 1000
# Project sampling window around the rising trip and preceding baseline interval.
KICKBACK_PRE_PS = 1000
KICKBACK_POST_PS = 3000
KICKBACK_BASELINE_PS = 1000
TIME_READBACK_PS = 1e-7
COLUMNS = ('time', 'v(vramp)', 'v(vin)', 'v(cmp)')
PROBE_COLUMNS = ('time', 'v(ramp_src)', 'v(vin_src)', *COLUMNS[1:])


@dataclass(frozen=True)
class Point:
    corner: str
    temperature_c: int
    vin_v: Decimal
    vdd_v: Decimal
    ibias_ua: int

    def record(self):
        return dict(corner=self.corner, temperature_c=self.temperature_c, vin_v=str(self.vin_v),
                    vdd_v=str(self.vdd_v), ibias_ua=self.ibias_ua)


def campaign(smoke, supplies=SUPPLIES):
    """Stable ordering, with every RC leg and its schematic on the same shard."""
    pvt = SMOKE_PVT if smoke else FULL_PVT
    inputs = tuple(benches.COMPARATOR_INPUTS_V.values()) if smoke else benches.comparator_range_points()
    biases = (int(benches.BENCH_SAMPLING['bias_a'] * 1e6),) if smoke else BIASES_UA
    return tuple(Point(corner, temp, vin, supply, bias)
                 for (corner, temp), supply, bias, vin in product(pvt, supplies, biases, inputs))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def native(argv, log, *, cwd=None, env=None, timeout=300):
    process = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                             env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', **(env or {})})
    log.write_text(process.stdout + '\n' + process.stderr)
    return process


def save_routed_layout(path, merged, fixture, wires, inputs):
    """Promote the six verified access wires to the macro's electrical boundary."""
    import klayout.db as db

    route = comparator_route.route
    layout = db.Layout()
    layout.read(str(merged))
    top = layout.top_cell()
    instance, = top.each_inst()
    # The routing fixture also tests an unrelated through net. Copy the
    # macro instance and the six verified terminal routes into a flat cell.
    source = instance.cell
    for index in layout.layer_indexes():
        top.shapes(index).clear()
    for purpose in ('label', 'pin'):
        shapes = source.shapes(route.layer_index(layout, inputs, route.M2, purpose))
        for shape in list(shapes.each()):
            if shape.is_text() and shape.text.string in PINS:
                shape.delete()
    for (net, layer), boxes in wires.items():
        if net in PINS:
            shapes = top.shapes(route.layer_index(layout, inputs, layer, 'drawing'))
            for box in boxes:
                shapes.insert(db.Box(*box))
    for (kind, net, _, layer), bounds in fixture.endpoints.items():
        if kind == 'TOP' and net in PINS:
            box = db.Box(*bounds)
            top.shapes(route.layer_index(layout, inputs, layer, 'drawing')).insert(box)
            for purpose in ('label', 'pin'):
                shapes = top.shapes(route.layer_index(layout, inputs, layer, purpose))
                shapes.insert(db.Text(net, db.Trans(box.center().x, box.center().y)))
    top.flatten(-1, True)
    top.name = MASTER
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


def save_placements(path, design, inputs, origin):
    """Recover the generated MOS and tap origins from the design's active geometry."""
    generated = drawing.build(design, inputs.root)
    active = inputs.layers['active']
    layer = active['gds_layer'], active['purposes']['drawing']

    def active_boxes(rectangles):
        return [r for r in rectangles if (r.layer, r.datatype) == layer]

    tap_indices = {index for group in generated.taps for index in group}
    # Each one-finger MOS has an enclosing active rectangle and two marker
    # rectangles inside it. The enclosing one is the widest at its origin.
    devices = active_boxes(r for index, r in enumerate(generated.rectangles) if index not in tap_indices)
    mos_boxes = [r for r in devices if not any(
        other.x1 <= r.x1 < r.x2 <= other.x2 and other.x2 - other.x1 > r.x2 - r.x1 for other in devices)]

    def placement(actual, local):
        if (actual.x2 - actual.x1, actual.y2 - actual.y1) != (local.x2 - local.x1, local.y2 - local.y1):
            raise EvidenceError('Generated comparator active geometry differs from its PCell')
        return dict(origin_nm=[float((actual.x1 - local.x1 + origin[0]) * inputs.dbu_nm),
                               float((actual.y1 - local.y1 + origin[1]) * inputs.dbu_nm)],
                    rotation=0, mirror=False)

    instances = {}
    for device, box, indices in zip(design['devices'], mos_boxes, generated.taps, strict=True):
        local_mos = max(active_boxes(mos(device['device'], root=inputs.root, **device['parameters']).rectangles),
                        key=lambda r: r.x2 - r.x1)
        actual_tap, = active_boxes(generated.rectangles[index] for index in indices)
        kind = 'ptap' if device['device'] == 'nfet_core' else 'ntap'
        local_tap, = active_boxes(tap(kind=kind, W=300, L=300, root=inputs.root))
        instances['X' + device['name']] = dict(mos=placement(box, local_mos), tap=placement(actual_tap, local_tap))
    write_json(path, dict(schema_version=1, instances=instances))


def lvs_view(layout_path, destination, kit):
    """Keep the routed masks and expose only the six formal pins to Netgen."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(layout_path))
    top = layout.top_cell()
    inputs = Inputs(kit)
    labels = top.shapes(comparator_route.route.layer_index(layout, inputs, package.ACCESS_LAYER, 'label'))
    internal = set(netlist.load('comparator')['nets']) - set(PINS)
    removed = set()
    for shape in list(labels.each()):
        if shape.is_text() and shape.text.string in internal:
            removed.add(shape.text.string)
            shape.delete()
    if removed != internal:
        raise EvidenceError('Routed layout is missing a named internal net')
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(destination), options)


def build_layout(work, kit):
    inputs = Inputs(kit)
    source = work/'package'
    manifest = package.build(source, kit)
    gds, lef, cdl, spice = (source/package.VIEWS[view] for view in ('gds', 'lef', 'cdl', 'spice'))
    design = netlist.load('comparator')
    if tuple(design['pins']) != PINS:
        raise EvidenceError('Comparator pin order differs from the bench')
    physical = package.read_gds(gds, design, inputs)
    abstract, landings = comparator_route.check_geometry(lef, physical, inputs, package.Access.for_kit(inputs))
    comparator_route.check_electrical(cdl.read_text(), spice.read_text(), kit)
    route = comparator_route.route
    directory = work/'route'
    fixture = route.prepare(directory, kit, lef, manifest, abstract, landings, physical, inputs,
                            manifest['orientations'][0])
    result = route.run_openroad(directory, 'route.tcl', 'route.log')
    route.require_routed(directory, fixture, result.stdout)
    wires = route.geometry(route.readback(directory), fixture)
    from_def = route.geometry(route.readback(directory, 'routed.def'), fixture)
    if not comparator_route.identical_routes(wires, from_def):
        raise EvidenceError('OpenROAD DEF and database routes differ')
    route.verify_routes(wires, fixture, inputs)
    merged = directory/'merged.gds'
    route.merge(merged, gds, fixture, wires, inputs)
    route.verify_gds(merged, fixture, wires, inputs, physical, abstract)
    routed, placements = work/'comparator.gds', work/'placements.json'
    save_routed_layout(routed, merged, fixture, wires, inputs)
    save_placements(placements, design, inputs, fixture.origin)
    return routed, cdl, spice, placements


def audit_extraction(path, schematic, corner, layout_sha, claim, kit):
    """Verify that shorting the positive wire RC leaves the exact core-only schematic."""
    if claim != dict(layout_sha256=layout_sha, spice_sha256=digest(path)):
        raise EvidenceError('Extracted SPICE or layout digest differs from the native extraction record')
    text = path.read_text()
    resistors, capacitors = (netlist_oracle.elements(text, kind) for kind in ('R', 'C'))
    if not resistors or not capacitors:
        raise EvidenceError('Extraction requires non-zero wire resistance and capacitance')
    # The deck reader admits only guarded core MOS and positive R/C cards.
    deck = wire_check.read_deck(text, schematic, corner, kit)
    return deck, dict(resistors=len(resistors), capacitors=len(capacitors),
                      wire_r_ohm=math.fsum(value for _, _, _, value in resistors),
                      wire_c_f=math.fsum(deck.capacitors.values()),
                      core_mos=len(deck.terminals), thick_oxide_mos=0, **claim)


def extract(work, kit, corners):
    layout, cdl, source, placements = build_layout(work, kit)
    layout_sha = digest(layout)
    env = {'PDK_ROOT': str(kit.parent), 'PDK': kit.name,
           'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
           'ZPDK45_JOBS': str(min(6, job_budget()))}
    sections = Path(os.environ.get('ZPDK45_PEX_SECTION_STORE') or work/'sections').resolve()
    lvs_report, lvs_layout = work/'netgen.rpt', work/'lvs.gds'
    lvs_view(layout, lvs_layout, kit)
    lvs = native([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', lvs_layout,
                  '--routed-netlist', cdl, '--cell', MASTER, '--report', lvs_report], work/'lvs.log', env=env)
    if lvs.returncode == 1:
        raise SemanticError('Routed comparator failed Netgen LVS')
    if lvs.returncode or lvs.stderr.strip() or not lvs_report.is_file():
        raise EvidenceError('Netgen did not complete the routed comparator comparison (see lvs.log)')
    report_bytes = lvs_report.read_bytes()
    lvs_result = read_netgen_report(report_bytes, MASTER)
    pin_report = report_bytes.decode().split('Subcircuit pins:\n')[1]
    pins = re.findall(r'^(\w+) +\|(\w+) *$', pin_report, re.M)
    schema = layout_ports.parse_schematic(source.read_text(), kit)
    if (schema.pins != PINS or not lvs_result['matches']
            or lvs_result['layout_mos'] != schema.device_count or lvs_result['reference_mos'] != schema.device_count
            or sorted(pins) != sorted((pin, pin) for pin in PINS)):
        raise EvidenceError('Netgen report lacks the expected six-pin core MOS match')
    lvs_result['pins'] = list(PINS)
    receipts, decks = {}, {}
    dbu_nm = float(Inputs(kit).dbu_nm)
    for corner in corners:
        path = work/f'{corner}.spice'
        result = native([sys.executable, ROOT/'tools/zpdk45_pex.py', '--layout', layout, '--cell', MASTER,
                         '--netlist', source, '--placements', placements, '--output', path, '--rc-corner', corner,
                         '--section-store', sections], work/f'pex-{corner}.log', env=env, timeout=1800)
        if result.returncode or not path.is_file() or digest(layout) != layout_sha:
            raise EvidenceError(f'{corner} wire extraction failed (see pex-{corner}.log)')
        if result.stdout != 'LVS: match (connectivity and drawn device parameters)\n':
            raise EvidenceError(f'{corner} wire extraction lacks native layout/port LVS confirmation')
        load_json_bounded(result.stderr.encode())
        claim = dict(layout_sha256=layout_sha, spice_sha256=digest(path))
        deck, row = audit_extraction(path, schema, corner, layout_sha, claim, kit)
        wire_check.verify_report(result.stderr, deck, corner, schema, dbu_nm)
        receipts[corner], decks[corner] = row, path
    evidence = dict(layout_sha256=layout_sha, lvs_layout_sha256=digest(lvs_layout),
                    lvs_report_sha256=digest(lvs_report), schematic_sha256=digest(source),
                    cdl_sha256=digest(cdl), placement_sha256=digest(placements), lvs=lvs_result, extraction=receipts)
    return source, decks, evidence


def ngspice_version(work):
    pin = next(row['version'] for row in load_lock() if row['name'] == 'ngspice')
    result = native([executable('ngspice'), '--version'], work/'ngspice-version.log', timeout=30)
    if pin != NGSPICE or result.returncode or not re.search(rf'\bngspice-{re.escape(pin)}\b', result.stdout):
        raise EvidenceError(f'Expected pinned ngspice {NGSPICE}')
    return pin


def render_bench(dut, libraries, point, *, kickback=False):
    library_cards = [f'.lib "{libraries / name}" {section}' for name, section in selectors(point.corner)]
    ramp, vin = ('ramp_src', 'vin_src') if kickback else ('vramp', 'vin')
    resistors = [f'RVRAMP {ramp} vramp {SOURCE_OHM}', f'RVIN {vin} vin {SOURCE_OHM}'] if kickback else []
    columns = PROBE_COLUMNS if kickback else COLUMNS
    return '\n'.join([
        '* ZPDK45 routed comparator transient',
        *library_cards, f'.include "{dut}"', f'.temp {point.temperature_c}',
        f'VDD vdd 0 {point.vdd_v}',
        f'VIN {vin} 0 {point.vin_v}',
        f'VRAMP {ramp} 0 PWL(0 0 {RISE_START_NS}n 0 {RISE_END_NS}n {RAMP_END_V} '
        f'{FALL_START_NS}n {RAMP_END_V} {FALL_END_NS}n 0)',
        *resistors,
        f'IBIAS vdd ibias {point.ibias_ua}u',
        f'XDUT vdd 0 vramp vin ibias cmp {MASTER}',
        f'CLOAD cmp 0 {benches.COMPARATOR_SAMPLING["load_fF"]}f',
        '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
        f'tran {STEP_PS:g}p {STOP_NS}n 0 {STEP_PS:g}p',
        'wrdata wave.dat ' + ' '.join(columns[1:]),
        f'echo {COMPLETE}', 'quit 0', '.endc', '.end', '',
    ])


def read_waveform(text, point, expected_rows, columns=COLUMNS):
    lines = iter(text.splitlines())
    if next(lines, '').split() != list(columns):
        raise EvidenceError('Unexpected comparator waveform columns')
    rows = []
    for line in lines:
        row = tuple(map(float, line.split()))
        if len(row) != len(columns) or not all(map(math.isfinite, row)):
            raise EvidenceError('Malformed or nonfinite comparator waveform sample')
        time, ramp_source, vin_source, *ports = row
        t_ns = time * 1e9
        ideal_ramp = min(float(RAMP_END_V), max(0, (t_ns - float(RISE_START_NS)) / float(RAMP_NS)),
                         max(0, (float(FALL_END_NS) - t_ns) / float(RAMP_NS)))
        if abs(vin_source - float(point.vin_v)) > 1e-9 or abs(ramp_source - ideal_ramp) > 1e-9:
            raise EvidenceError('Native voltage sources differ from the requested stimulus')
        time_ps = time * 1e12
        if rows and not 0 < time_ps - rows[-1][0] <= STEP_PS + TIME_READBACK_PS:
            raise EvidenceError('Native time grid exceeds the 5 ps sampling limit')
        rows.append((time_ps, ramp_source, vin_source, *ports))
    if (not rows or len(rows) != expected_rows or rows[0][0] != 0
            or abs(rows[-1][0] - float(STOP_NS) * 1000) > TIME_READBACK_PS):
        raise EvidenceError('Incomplete ngspice transient')
    return rows


def sample_index(rows, time):
    return bisect_left(rows, time, key=lambda row: row[0])


def sample_at(rows, time, column):
    index = sample_index(rows, time)
    if rows[index][0] == time:
        return rows[index][column]
    a, b = rows[index - 1], rows[index]
    return a[column] + (b[column] - a[column]) * (time - a[0]) / (b[0] - a[0])


def measure(rows, point):
    vdd = float(point.vdd_v)
    begin_down = float(FALL_START_NS) * 1000
    up, down = edges(rows, 3, True, vdd / 2), edges(rows, 3, False, vdd / 2)
    if len(up) == len(down) == 1 and down[0] < begin_down < up[0]:
        return dict(failure='reversed_trip_polarity')
    if len(up) != 1 or len(down) != 1 or up[0] > float(RISE_END_NS) * 1000 or down[0] <= begin_down:
        return dict(failure='missing_or_nonmonotonic_trip')

    tr, tf = up[0], down[0]
    ramp_to_vin_ns = point.vin_v / RAMP_SLOPE_V_PER_NS
    equal_up = float((RISE_START_NS + ramp_to_vin_ns) * 1000)
    equal_down = float((FALL_END_NS - ramp_to_vin_ns) * 1000)
    rise_start = edges(rows, 3, True, vdd * 0.1)
    rise_end = edges(rows, 3, True, vdd * 0.9)
    fall_start = edges(rows, 3, False, vdd * 0.9)
    fall_end = edges(rows, 3, False, vdd * 0.1)

    def offset(time):
        return 1000 * (sample_at(rows, time, 1) - sample_at(rows, time, 2))

    # VOL and VOH are measured on settled plateaux before the next ramp.
    vol = max(sample_at(rows, float(RISE_START_NS) * 1000, 3), rows[-1][3])
    voh = sample_at(rows, begin_down, 3)
    rise = rise_end[0] - rise_start[0] if len(rise_start) == len(rise_end) == 1 else None
    fall = fall_end[0] - fall_start[0] if len(fall_start) == len(fall_end) == 1 else None
    return dict(t_eq_ps=equal_up, t_trip_ps=tr, delay_ps=tr - equal_up, offset_mV=offset(tr),
                rise_ps=rise, fall_ps=fall, vol_v=vol, voh_v=voh,
                t_eq_fall_ps=equal_down, t_trip_fall_ps=tf, fall_delay_ps=tf - equal_down,
                fall_offset_mV=offset(tf))


def measure_kickback(rows, trip_ps):
    left, right = max(rows[0][0], trip_ps - KICKBACK_PRE_PS), min(rows[-1][0], trip_ps + KICKBACK_POST_PS)

    def peak(source, pin, end, baseline=0):
        samples = rows[sample_index(rows, left):sample_index(rows, end)]
        interior = max((abs(row[pin] - row[source] - baseline) for row in samples), default=0)
        boundaries = (abs(sample_at(rows, t, pin) - sample_at(rows, t, source) - baseline)
                      for t in (left, end))
        return 1000 * max(interior, *boundaries)

    # Estimate the ramp charging drop before the switching window. At the
    # end of the ramp the source slope changes and this baseline no longer applies.
    prior = rows[sample_index(rows, left - KICKBACK_BASELINE_PS):sample_index(rows, left)]
    ramp_drop = math.fsum(row[3] - row[1] for row in prior) / len(prior) if prior else 0
    ramp_end = min(right, float(RISE_END_NS) * 1000)
    return dict(vin_kickback_mV=peak(2, 4, right), vramp_kickback_mV=peak(1, 3, ramp_end, ramp_drop))


def simulate_waveform(work, kit, spice, point, *, kickback=False):
    work.mkdir(parents=True)
    wave = work/'wave.dat'
    try:
        dut = Path(os.path.relpath(spice, work))
        libraries = Path(os.path.relpath(kit/package.LIBRARIES, work))
        (work/'bench.cir').write_text(render_bench(dut, libraries, point, kickback=kickback))
        log = native([executable('ngspice'), '-n', '-b', 'bench.cir'], work/'ngspice.log',
                     cwd=work, env={'OMP_NUM_THREADS': '1'}, timeout=300)
        lines = [line.strip() for line in log.stdout.splitlines() if line.strip()]
        counts = re.findall(r'^No\. of Data Rows\s*:\s*(\d+)\s*$', log.stdout, re.M)
        temperatures = re.findall(r'^Doing analysis at TEMP = (\S+) and TNOM = ', log.stdout, re.M)
        if (log.returncode or lines[-2:] != [COMPLETE, f'ngspice-{NGSPICE} done']
                or len(counts) != 1 or len(temperatures) != 1 or float(temperatures[0]) != point.temperature_c
                or NATIVE_ERROR.search(log.stdout + '\n' + log.stderr) or not wave.is_file()):
            raise EvidenceError(f'ngspice did not complete the comparator transient in {work.name}')
        text = wave.read_text()
    finally:
        wave.unlink(missing_ok=True)
    return read_waveform(text, point, int(counts[0]), PROBE_COLUMNS if kickback else COLUMNS)


def simulate(work, kit, spice, point):
    metrics = measure(simulate_waveform(work, kit, spice, point), point)
    if 'failure' not in metrics:
        probe = simulate_waveform(work/'kickback', kit, spice, point, kickback=True)
        metrics.update(measure_kickback(probe, metrics['t_trip_ps']))
    return metrics


def compare(before, after):
    if 'failure' in before or 'failure' in after:
        return dict(delta_delay_ps=None, delta_offset_mV=None)
    return dict(delta_delay_ps=after['delay_ps'] - before['delay_ps'],
                delta_offset_mV=after['offset_mV'] - before['offset_mV'])


def main(argv=None):
    from checks.mixed.comparator_pex_check import main as qualify

    return qualify(argv)


if __name__ == '__main__':
    raise SystemExit(main())
