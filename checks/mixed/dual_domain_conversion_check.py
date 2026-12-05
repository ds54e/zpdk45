# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Decode the routed converter and replay its sampled core inputs in Yosys."""
from bisect import bisect_left, bisect_right
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import product
from math import isfinite
from pathlib import Path
import re
import sys
from tempfile import mkdtemp
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.digital.ramp import functional
from checks.mixed import converter, measurement
from examples.mixed.converter import dual_domain_bench as bench


# Two rising edges fill the reset synchronizer before controller outputs are defined.
FIRST_DEFINED = 2


class ConversionFailure(AssertionError):
    def __init__(self, criterion, message):
        super().__init__(message)
        self.criterion = criterion


def require(condition, criterion, message):
    if not condition:
        raise ConversionFailure(criterion, message)


def logic(trace, pin, time, supply):
    voltage = trace.at(pin, time)
    if voltage <= .2*supply:
        return 0
    if voltage >= .8*supply:
        return 1
    raise ConversionFailure('logic-level', f'{pin} at {time:.1f} ps has unsettled logic level '
                            f'{voltage:.9g} V on a {supply:g} V rail')


def transitions(trace, pin, supply, *, start_ps=0):
    return sorted((time, int(rising)) for rising in (True, False)
                  for time in trace.crossings(pin, supply/2, rising, start_ps, bench.END_PS))


def check_pulse_levels(trace, pin, supply, edges, criterion, *, start_ps=0):
    """Check a cropped window's entrance and require each pulse phase to settle."""
    if start_ps > 0:
        logic(trace, pin, start_ps, supply)
    if not edges:
        return
    column = trace.columns[pin]
    first = bisect_left(trace.samples, start_ps, key=lambda row: row[0])
    for time, next_bit in (*edges, (bench.END_PS, 1-edges[-1][1])):
        last = bisect_right(trace.samples, time, lo=first, key=lambda row: row[0])
        phase = trace.samples[first:last]
        if next_bit == 0:
            settled = any(row[column] >= .8*supply for row in phase)
            level = 'high'
        else:
            settled = any(row[column] <= .2*supply for row in phase)
            level = 'low'
        require(settled, criterion, f'{pin} did not reach a valid {level} before {time:.1f} ps')
        first = last


def check_boundary(trace, source, target, source_v, target_v, *, start_ps=0):
    """Preserve polarity and edge order across a shifter or pad buffer."""
    before = transitions(trace, source, source_v, start_ps=start_ps)
    after = transitions(trace, target, target_v, start_ps=start_ps)
    require(len(before) == len(after), 'level-shifter', f'{source} to {target} lost or added an edge')
    require(all(bit == out and start <= end for (start, bit), (end, out) in zip(before, after)),
            'level-shifter', f'{source} to {target} changed polarity or edge order')
    check_pulse_levels(trace, source, source_v, before, 'level-shifter', start_ps=start_ps)
    check_pulse_levels(trace, target, target_v, after, 'level-shifter', start_ps=start_ps)
    final = bench.END_PS
    require(logic(trace, source, final, source_v) == logic(trace, target, final, target_v),
            'level-shifter', f'{source} to {target} differs at the end of the transient')


def code_at(trace, prefix, time, supply):
    return sum(logic(trace, f'{prefix}data{i}', time, supply) << i for i in range(4))


def cmp_candidates(trace, edges, supply, trip):
    """Allow either sampled value only inside the established capture aperture."""
    options = []
    aperture = []
    for index, edge in enumerate(edges):
        fixed = tuple(logic(trace, 'core_'+pin, edge, supply) for pin in ('rst_n', 'start'))
        if trip is not None and trip - measurement.CAPTURE_HOLD_PS <= edge <= trip + measurement.CAPTURE_SETUP_PS:
            aperture.append(index)
            options.append([(*fixed, 0), (*fixed, 1)])
        else:
            options.append([(*fixed, logic(trace, 'cmp', edge, supply))])
    return list(product(*options)), aperture


def decode(trace, vin, conditions, result):
    core, io = conditions.v_core, conditions.v_io
    end = bench.END_PS
    clock = transitions(trace, 'core_clk', core)
    edges = [time for time, bit in clock if bit]
    require([bit for _, bit in clock] == [1, 0] * (converter.START_EDGE + 18),
            'clock', 'Missing or extra core clock edge')
    check_pulse_levels(trace, 'core_clk', core, clock, 'clock')
    for pin in bench.INPUTS:
        check_boundary(trace, f'pad_{pin}', f'io_{pin}', io, io)
        check_boundary(trace, f'io_{pin}', f'core_{pin}', io, core)

    start = converter.START_EDGE
    active_edges = edges[start:]
    times = [edge + .75*converter.PERIOD_PS for edge in edges]
    reset_done_ps = times[FIRST_DEFINED]
    core_outputs = [None] * FIRST_DEFINED + [
        (logic(trace, 'core_ramp_en', time, core), code_at(trace, 'core_', time, core),
         logic(trace, 'core_done', time, core))
        for time in times[FIRST_DEFINED:]
    ]
    done_edges = [i for i, outputs in enumerate(core_outputs) if i >= FIRST_DEFINED and outputs[2]]
    require(done_edges, 'incomplete', 'Core done never asserted')
    done_cycle = done_edges[0] - start
    core_code = core_outputs[done_edges[0]][1]
    timed_out = vin >= converter.TIMEOUT_REGION_V
    result.update(core_code=core_code, done_cycle=done_cycle, timeout_expected=timed_out)
    require(done_cycle >= 0, 'conversion', 'Core done asserted before start')
    require((core_code == converter.TIMEOUT_CODE) == timed_out, 'timeout',
            f'Wrong timeout classification: VIN={vin:g} V produced core code {core_code}')
    idle = (edges[start-1] + edges[start]) / 2
    for pin in bench.OUTPUTS:
        require(logic(trace, f'pad_{pin}', idle, io) == 0, 'reset', f'pad_{pin} did not reset before conversion')
    for prefix, rail in (('core', core), ('io', io), ('pad', io)):
        for pin in bench.OUTPUTS:
            name = f'{prefix}_{pin}'
            require(logic(trace, name, reset_done_ps, rail) == 0,
                    'reset', f'{name} did not reset by the first defined sample')
    pad_done = transitions(trace, 'pad_done', io, start_ps=reset_done_ps)
    require(len(pad_done) == 1 and pad_done[0][1] and logic(trace, 'pad_done', end, io),
            'incomplete', 'Done pad never completed a stable conversion')
    pad_edge = pad_done[0][0]
    settled = trace.crossings('pad_done', .8*io, True, pad_edge, end)
    require(settled, 'incomplete', 'Done pad did not reach a valid high')
    result.update(pad_done_ps=pad_edge, pad_done_settled_ps=settled[0],
                  pad_done_cycle=bisect_right(active_edges, pad_edge)-1)
    pad_code = code_at(trace, 'pad_', settled[0], io)
    result['code'] = pad_code
    require(pad_code == core_code, 'conversion', 'Loaded pad code differs from core code when pad_done settles')
    require(code_at(trace, 'pad_', end, io) == core_code, 'conversion',
            'Core code differs from the loaded pad code at the end of the transient')
    for pin in bench.OUTPUTS:
        check_boundary(trace, f'core_{pin}', f'io_{pin}', core, io, start_ps=reset_done_ps)
        check_boundary(trace, f'io_{pin}', f'pad_{pin}', io, io, start_ps=reset_done_ps)

    require(abs(trace.at('vin', idle) - vin) <= 1e-6, 'conversion', 'Core VIN differs from the stimulus')
    require(abs(trace.at('vramp', idle) - converter.RAMP_BASE_V) <= measurement.IDLE_RAMP_TOLERANCE_V,
            'conversion', 'Incorrect idle ramp base')
    require(logic(trace, 'cmp', idle, core) == 0, 'comparator', 'Comparator polarity reversed before the ramp')
    enable = [time for time, bit in transitions(trace, 'pad_ramp_en', io, start_ps=reset_done_ps) if bit]
    equality = trace.crossings('vramp', vin, True, active_edges[0], end)
    trips = transitions(trace, 'cmp', core)
    require(len(enable) == 1, 'conversion', 'Expected one rising ramp-enable pad edge')
    require(len(equality) <= 1 and len(trips) <= 1 and all(bit for _, bit in trips),
            'comparator', 'Expected a single rising equality and comparator trip')
    equality = equality[0] if equality else None
    trip = trips[0][0] if trips else None
    projected = enable[0] + 1000 * (vin - converter.RAMP_BASE_V) / converter.SLOPE_V_NS
    result.update(ramp_enable_ps=enable[0], projected_equality_ps=projected, equality_ps=equality,
                  trip_ps=trip, delay_ps=trip-equality if trip is not None and equality is not None else None)
    require(timed_out or (equality is not None and trip is not None), 'comparator',
            'Normal-range conversion is missing ramp equality or comparator trip')
    if equality is not None:
        require(abs(equality-projected) <= measurement.EQUALITY_TOLERANCE_PS, 'conversion',
                'Ramp equality differs from the physical enable-pad projection')
    if trip is not None:
        require(equality is not None and 0 <= trip-equality < converter.PERIOD_PS, 'comparator',
                'Comparator trip must follow equality within one clock period')
    if timed_out:
        require(done_cycle == converter.TIMEOUT_CODE, 'timeout', 'Wrong timeout completion cycle')
    else:
        try:
            allowed = measurement.expected(active_edges, projected, equality, trip)
        except AssertionError as exc:
            raise ConversionFailure('conversion', str(exc)) from exc
        result['expected_codes'] = sorted(allowed)
        require(allowed.get(pad_code) == done_cycle, 'conversion',
                f'Wrong code or done cycle: observed {(pad_code, done_cycle)}, expected {allowed}')
    vectors, aperture = cmp_candidates(trace, edges, core, trip)
    result['capture_aperture_edges'] = aperture
    return vectors, core_outputs


def yosys_replay(work, pins, sources, label, timeout):
    phases = [row for row in pins for _ in range(4)]
    (work/'pins.hex').write_text(''.join(f'{4*rst + 2*start + cmp:x}\n' for rst, start, cmp in phases))
    (work/'bench.v').write_text(functional.bench(len(phases)))
    reads = ' '.join(f'"{path}"' for path in sources)
    script, vcd = f'{label}.ys', f'{label}.vcd'
    (work/script).write_text(f'read_verilog {reads} bench.v\nprep -top bench -flatten\n'
                             f'sim -q -clock step_clk -n {len(phases)-1} -vcd {vcd}\n')
    bench.native([bench.executable('yosys'), '-s', script], work, f'{label}.log', timeout)
    trace = functional.read_trace(work/vcd, phases)
    return [trace[functional.sample(i)] for i in range(len(pins))]


def verify_replay(work, vectors, observed, library, mapped, timeout):
    for index, pins in enumerate(vectors):
        rtl = yosys_replay(work, pins, [bench.RTL], f'rtl-{index}', timeout)
        gates = yosys_replay(work, pins, [library, mapped], f'gates-{index}', timeout)
        try:
            functional.compare_mapped(rtl[FIRST_DEFINED:], gates[FIRST_DEFINED:])
        except AssertionError as exc:
            raise ConversionFailure('replay', str(exc)) from exc
        if observed[FIRST_DEFINED:] == gates[FIRST_DEFINED:]:
            return {'sampled_core_inputs': pins, 'verified_cycles': len(pins)-FIRST_DEFINED}
    mismatch = next(i for i in range(FIRST_DEFINED, len(observed)) if observed[i] != gates[i])
    raise ConversionFailure('replay', f'Core replay differs at cycle {mismatch}: '
                            f'observed {observed[mismatch]}, expected {gates[mismatch]}')


def run_point(work, tool, models, network, topology, conditions, vin, library, mapped, fault=None):
    started = monotonic()
    row = dict(input_v=vin, status=2)
    try:
        work.mkdir()
        sim_started = monotonic()
        trace = bench.simulate(tool, work, models, network, topology, conditions, vin)
        row['simulation_wall_s'] = round(monotonic() - sim_started, 3)
        row['terminal_maxima'], overdrives = bench.audit_terminals(trace, topology[1], conditions)
        row['failures'] = failures = [
            dict(peak, criterion='overdrive',
                 diagnostic=f'{peak["oxide"]} oxide {peak["device"]} {peak["terminals"]}: '
                            f'{peak["voltage_V"]:.12g} V over {peak["limit_V"]:g} V '
                            f'(comparison tolerance {peak["comparison_tolerance_V"] * 1000:g} mV)')
            for peak in overdrives]
        try:
            vectors, observed = decode(trace, vin, conditions, row)
            if fault == 'corrupted-replay':
                cycle = converter.START_EDGE + row['done_cycle']
                enable, code, done = observed[cycle]
                observed[cycle] = (enable, code ^ 1, done)
            row['replay'] = verify_replay(work, vectors, observed, library, mapped, conditions.timeout)
        except ConversionFailure as exc:
            failures.append(dict(criterion=exc.criterion, diagnostic=str(exc)))
        row['status'] = int(bool(failures))
    except bench.ERRORS as exc:
        row['error'] = str(exc)
    finally:
        row['wall_s'] = round(monotonic() - started, 3)
        raw = work/'transient.dat'
        if row['status'] == 0 and not row['capture_aperture_edges']:
            raw.unlink(missing_ok=True)
        elif raw.exists():
            row['waveform'] = str(raw.relative_to(bench.ROOT))
    return row


CONTROLS = {'bypassed-shifter': {'level-shifter', 'logic-level'},
            'stuck-cmp': {'timeout'}, 'held-done': {'incomplete'}, 'corrupted-replay': {'replay'}}


def caught_control(fault, row, network, devices, conditions):
    if row['status'] != 1:
        return False
    failures = row['failures']
    criteria = CONTROLS[fault]
    if fault != 'bypassed-shifter':
        return any(failure['criterion'] in criteria for failure in failures)
    if any(failure['criterion'] in criteria and re.search(r'\bcore_start\b', failure['diagnostic'])
           for failure in failures):
        return True
    start = network.probes['core_start']
    receivers = {name for name, model, nodes in devices if model in bench.THIN and nodes[1] == start}
    return any(failure['criterion'] == 'overdrive' and failure['device'] in receivers
               and failure['voltage_V'] > conditions.v_core + .5 for failure in failures)


def controls(work, kit, tool, models, conditions, module, routed, library, mapped):
    rows = {}
    try:
        bench.checked_thick_model(kit, replace(conditions, temp=85))
    except ValueError as exc:
        rows['forbidden-temp'] = dict(status=2, caught='temperature' in str(exc),
                                      simulation_started=False, diagnostic=str(exc))
    else:
        rows['forbidden-temp'] = dict(status=0, caught=False)
    for fault in CONTROLS:
        network = bench.standalone(kit, work, conditions, module, routed, fault=fault)
        topology = bench.prepare(network)
        row = run_point(work/fault, tool, models, network, topology, conditions,
                        .625, library, mapped, fault=fault)
        row['caught'] = caught_control(fault, row, network, topology[1], conditions)
        rows[fault] = row
    return rows


def run(args, result):
    conditions = bench.Conditions(args.corner, args.rc_corner, args.temp, args.v_core,
                                  args.v_io, args.timeout)
    result.update(conditions=dict(asdict(conditions),
                                  comparison_tolerance_V=bench.TERMINAL_COMPARISON_TOLERANCE_V),
                  vin_slice=args.vin_slice, points=[])
    points = bench.select_vin(args.vin_slice)
    if (args.pex_manifest is not None) != (args.pex_spice is not None):
        raise ValueError('--pex-spice and --pex-manifest must be supplied together')
    kit = bench.installed_kit(bench.ROOT)
    thick = bench.checked_thick_model(kit, conditions)
    if not args.standalone_pex:
        network, port_map = bench.external(args.pex_spice, args.pex_manifest, conditions)
        topology = bench.prepare(network, port_map)

    work = Path(mkdtemp(prefix='dual-domain-', dir=bench.ROOT/'build'))
    result['work_dir'] = str(work.relative_to(bench.ROOT))
    models = bench.stage_models(kit, work, conditions, thick)
    tool, version = bench.pinned_ngspice()
    result['ngspice'] = version
    module, mapped = bench.mapped_controller(kit, work, conditions.timeout)
    library = kit/bench.STD/'verilog/zpdk45_std.v'
    if args.standalone_pex:
        routed = bench.extract_io(work, conditions.rc_corner)
        network = bench.standalone(kit, work, conditions, module, routed)
        topology = bench.prepare(network)
    result['pex'] = network.provenance
    result['model_sha256'] = {path.name: sha256(path.read_bytes()).hexdigest() for path, _ in models}
    for index, vin in points:
        result['points'].append(run_point(work/f'vin-{index:02}', tool, models, network, topology,
                                          conditions, vin, library, mapped))

    status = max(row['status'] for row in result['points'])
    nominal = replace(bench.Conditions(), timeout=conditions.timeout)
    if args.standalone_pex and points[0][0] == 0 and conditions == nominal:
        result['controls'] = verdicts = controls(work, kit, tool, models, conditions, module, routed,
                                                 library, mapped)
        for label, row in verdicts.items():
            if not row['caught']:
                status = max(status, 2 if label == 'forbidden-temp' or row['status'] == 2 else 1)
    return status


def main(argv=None):
    args = bench.argument_parser().parse_args(argv)
    if any(path is not None and path.resolve() == args.piece_out.resolve()
           for path in (args.pex_spice, args.pex_manifest)):
        print('The conversion receipt must differ from the PEX inputs', file=sys.stderr)
        return 2
    result = {}
    try:
        result['status'] = run(args, result)
    except bench.ERRORS as exc:
        result.update(status=2, error=str(exc))
    try:
        # Invalid nonfinite CLI values are reported without emitting non-JSON numbers.
        if 'conditions' in result:
            result['conditions'] = {key: str(value) if isinstance(value, float) and
                                    not isfinite(value) else value
                                    for key, value in result['conditions'].items()}
        bench.write_receipt(args.piece_out, result)
    except bench.ERRORS as exc:
        print(f'Cannot publish conversion receipt: {exc}', file=sys.stderr)
        return 2
    if 'error' in result:
        print(result['error'], file=sys.stderr)
    return result['status']


if __name__ == '__main__':
    raise SystemExit(main())
