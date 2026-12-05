# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Held-out scan path with independently integrated transistor supply currents."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from hashlib import sha256
import math
import re
import subprocess

from checks.common import single_thread_env
from checks.digital.power import fixture, sta
from checks.liberty.oracle import checked_netlist, integral, interpolate
from generators.digital.liberty.config import CORNERS, FINAL_CELLS, ROOT, logic_value
from generators.digital.liberty.parse import parse
from generators.digital.liberty.record import MODELS
from generators.digital.power import bench
from generators.digital.power.inventory import plan
from generators.digital.power.method import READER, SETTLE_V_FRACTION, agreement
from generators.digital.stdcells.generate import build, cdl

PERIOD_PS = 10000
WINDOW_PS = 4*PERIOD_PS
LOAD_FF = 4
MUX_SLEW_PS = {'rise': 20, 'fall': 80}
MODE_INPUTS = {
    'select': (1, 0, 0, 'sel'),
    'data_a': (1, 0, 0, 'a'),
    'data_b': (0, 1, 1, 'b'),
    'select_ab01': (0, 1, 0, 'sel'),
}
MODES = tuple(MODE_INPUTS)
INPUTS = ('a', 'b', 'sel', 'lo', 'hi', 'ck')
INSTANCES = {
    'mux': ('MUX2_X1', {'A': 'a', 'B': 'b', 'S': 'sel', 'Y': 'mux_y'}),
    'aoi': ('AOI21_X1', {'A1': 'mux_y', 'A2': 'hi', 'B': 'lo', 'Y': 'aoi_y'}),
    'oai': ('OAI21_X1', {'A1': 'aoi_y', 'A2': 'lo', 'B': 'hi', 'Y': 'oai_y'}),
    'buf1': ('BUF_X1', {'A': 'oai_y', 'Y': 'buf_y'}),
    'inv1': ('INV_X1', {'A': 'buf_y', 'Y': 'scan_data'}),
    'scan': ('SDFF_X1', {'D': 'lo', 'SI': 'scan_data', 'SE': 'hi', 'CLK': 'ck', 'Q': 'q'}),
}
OUTPUTS = {inst: next(reversed(pins.values())) for inst, (_, pins) in INSTANCES.items()}
NETS = (*INPUTS, *OUTPUTS.values())
LINKS = tuple(net for net in OUTPUTS.values() if net != 'q')
TRACE = {pin: pin for pin in (*INPUTS, 'q')}
TRACE.update((f'{inst}/{pin}', net) for inst, (_, pins) in INSTANCES.items() for pin, net in pins.items())


def stimulus(mode):
    if mode not in MODE_INPUTS:
        raise ValueError('Unknown held-out stimulus')
    a, b, sel, toggle = MODE_INPUTS[mode]
    states = {pin: [(0, bit)] for pin, bit in dict(a=a, b=b, sel=sel, lo=0, hi=1, ck=0).items()}
    first = states[toggle][0][1]
    states[toggle] += list(zip((1250, 6250, 16250, 31250), (1-first, first, 1-first, first)))
    states['ck'] += [(i*PERIOD_PS+phase, bit) for i in range(4)
                     for phase, bit in ((2500, 1), (7500, 0))]
    return states


def expected_logic(inputs):
    """Evaluate settled states from the topology and sample scan data at clock rises."""
    changes = defaultdict(dict)
    for pin, points in inputs.items():
        for time, bit in points:
            changes[time][pin] = bit
    levels = {}
    result = {net: [] for net in NETS if net != 'q'}
    captures = []
    for time, update in sorted(changes.items()):
        levels.update(update)
        for inst, (master, pins) in INSTANCES.items():
            out = OUTPUTS[inst]
            if inst == 'scan':
                if update.get('ck') == 1:
                    captures.append((time, levels[pins['SI']]))
            else:
                levels[out] = logic_value(master, {pin: levels[net] for pin, net in pins.items()
                                                  if net != out})
        for net, trace in result.items():
            if not trace or trace[-1][1] != levels[net]:
                trace.append((time, levels[net]))
    # The final capture of the preceding cycle supplies the starting Q.
    result['q'] = [(0, captures[-1][1])]
    for time, bit in captures:
        if result['q'][-1][1] != bit:
            result['q'].append((time, bit))
    return result


def receiver_loads(liberty):
    """Use the recorded timing pin load to size the fixture's lumped wire caps."""
    cells = {cell.args[0]: cell for cell in parse(liberty).children('cell')}
    loads = dict.fromkeys(OUTPUTS.values(), 0.)
    for master, pins in INSTANCES.values():
        for pin in cells[master].children('pin'):
            net = pins[pin.args[0]]
            if net in loads and pin.attrs['direction'] == 'input':
                loads[net] += float(pin.attrs['capacitance'])*1000
    if any(not 0 <= load < LOAD_FF for load in loads.values()):
        raise ValueError('Receiver capacitance outside the circuit load budget')
    return loads


def drive(pin, points, origin, voltage):
    warmup = origin-WINDOW_PS
    edges = [(offset+t, bit) for offset in (warmup, origin) for t, bit in points[1:]]
    if pin == 'ck':
        edges = [(500, 1), (1100, 0), *edges]
    wave = [(0, points[0][1])]
    for time, bit in edges:
        slew = 20 if pin == 'ck' else MUX_SLEW_PS['rise' if bit else 'fall']
        wave += [(time-slew/1.2, 1-bit), (time+slew/1.2, bit)]
    return f'Vi{pin} {pin} 0 PWL(' + ' '.join(f'{t:.16g}p {v*voltage:g}' for t, v in wave) + ')'


def circuit(corner, mode, loads, origin):
    voltage, temp, _ = CORNERS[corner]
    rails = [f'V{inst} {inst}_vdd 0 {voltage}' for inst in INSTANCES]
    cells = []
    for inst, (master, pins) in INSTANCES.items():
        nodes = [f'{net}_receiver' if net in LINKS and net != OUTPUTS[inst] else net
                 for net in pins.values()]
        cells.append(f'X{inst} ' + ' '.join(nodes) + f' {inst}_vdd VSS {master}')
    sensors = [f'Vlink_{net} {net} {net}_receiver 0' for net in LINKS]
    caps = [f'C{net} {net} 0 {LOAD_FF-load:.16g}f' for net, load in loads.items()]
    signals = [*(f'v({net})' for net in NETS), *(f'i(V{inst})' for inst in INSTANCES),
               *(f'i(Vlink_{net})' for net in LINKS)]
    return '\n'.join([
        'Independently metered scan path', '.include fixture.cdl',
        f'.lib {bench.power_model(corner)} {corner}', f'.temp {temp}',
        '.options tnom=27 reltol=1e-5', 'VG VSS 0 0',
        *(drive(pin, points, origin, voltage) for pin, points in stimulus(mode).items()),
        *rails, *sensors, *cells, *caps, '.control', 'set wr_singlescale', 'set numdgt=17',
        f'tran 1p {origin+WINDOW_PS+100}p 0 1p', 'wrdata cycle.dat ' + ' '.join(signals),
        'quit', '.endc', '.end', '',
    ])


def crossings(wave, column, level):
    result = []
    for a, b in zip(wave, wave[1:]):
        if (a[column] >= level) != (b[column] >= level):
            time = a[0]+(b[0]-a[0])*(level-a[column])/(b[column]-a[column])
            result.append((time, int(b[column] >= level)))
    return result


def measured_activity(wave, voltage, origin, mode):
    expected = expected_logic(stimulus(mode))
    traces, transitions, slews = {}, {}, {}
    start, finish = origin*1e-12, (origin+WINDOW_PS)*1e-12
    for column, net in enumerate(NETS, 1):
        low, mid, high = (crossings(wave, column, level*voltage) for level in (.2, .5, .8))
        start_bit = int(interpolate(wave, column, start) >= voltage/2)
        end_bit = int(interpolate(wave, column, finish) >= voltage/2)
        if not (len(low) == len(mid) == len(high) == len(expected[net])-1):
            raise ValueError(f'{mode}/{net}: metered transition count differs from the logic path')
        points = [(0, start_bit)]
        by_edge = defaultdict(list)
        for (t_low, b_low), (t_mid, bit), (t_high, b_high), (time, expected_bit) in zip(
                low, mid, high, expected[net][1:], strict=True):
            start_edge, end_edge = (t_low, t_high) if bit else (t_high, t_low)
            elapsed_ps = t_mid*1e12-origin
            if (bit != expected_bit or b_low != bit or b_high != bit
                    or not start_edge < t_mid < end_edge or abs(elapsed_ps-time) > 500):
                raise ValueError(f'{mode}/{net}: metered transition differs from the logic path')
            points.append((round(elapsed_ps), bit))
            by_edge['rise' if bit else 'fall'].append((end_edge-start_edge)*1e12)
        if (start_bit, end_bit) != (expected[net][0][1], expected[net][-1][1]):
            raise ValueError(f'{mode}/{net}: metered logic endpoints differ')
        traces[net] = points
        transitions[net] = vars(fixture.activity(points, WINDOW_PS))
        slews[net] = {edge: math.fsum(values)/len(values) for edge, values in by_edge.items()}
    return traces, transitions, slews


def mux_select_point(meter):
    """Find the isolated select activity that can explain the MUX instance total."""
    traces = meter['traces']
    if not (len(traces['a']) == len(traces['b']) == 1):
        return None
    counts = {net: tuple(meter['transitions'][net][edge+'s'] for edge in ('rise', 'fall'))
              for net in ('sel', 'mux_y')}
    rises, falls = counts['mux_y']
    if counts['sel'] != counts['mux_y'] or not rises == falls > 0:
        return None
    duration = (meter['window_ps'][1]-meter['window_ps'][0])*1e-12
    return dict(side_inputs={'A': traces['a'][0][1], 'B': traces['b'][0][1]},
                slew_ps=meter['slew_ps']['sel'], load_ff=meter['total_load_ff'],
                edge_rate_hz={'rise': rises/duration, 'fall': falls/duration})


def plateaus(pins, traces):
    events = sorted({time for net in pins.values() for time, _ in traces[net][1:]})
    # Nearby input/output crossings bracket the same settled-state change.
    groups = [[0]]
    for time in (*events, WINDOW_PS):
        if time-groups[-1][-1] < 500:
            groups[-1].append(time)
        else:
            groups.append([time])
    boundaries = [(group[0]+group[-1])/2 for group in groups]
    return [((left+right)/2, right-left) for left, right in zip(boundaries, boundaries[1:])]


def metered_supply(wave, voltage, origin, traces):
    start = origin*1e-12
    seconds = WINDOW_PS*1e-12
    times = [row[0] for row in wave]
    gross_supply, receiver_bias = {}, {}
    for column, (inst, (_, pins)) in enumerate(INSTANCES.items(), len(NETS)+1):
        output = OUTPUTS[inst]
        receiver_j = []
        if output in LINKS:
            vcol = 1+NETS.index(output)
            icol = 1+len(NETS)+len(INSTANCES)+LINKS.index(output)
            # The cell supply meter excludes DC bias provided to a receiving
            # input by its driver. Keep it separate from the gross reading.
            for center, duration_ps in plateaus(pins, traces):
                a, b = ((origin+center+shift)*1e-12 for shift in (-50, 50))
                samples = wave[bisect_left(times, a)-1:bisect_right(times, b)+1]
                delivered = [(row[0], row[vcol]*row[icol]) for row in samples]
                receiver_j.append(integral(delivered, 1, a, b)*duration_ps*1e-12/(b-a))
        receiver_bias[inst] = math.fsum(receiver_j)/seconds
        gross_supply[inst] = -voltage*integral(wave, column, start, start+seconds)/seconds
    gross_supply['Total'] = math.fsum(gross_supply.values())
    return gross_supply, receiver_bias


def meter(folder, binary, corner, mode, loads):
    folder.mkdir(parents=True, exist_ok=True)
    for model in MODELS:
        (folder/model).write_bytes((ROOT/'models/lib'/model).read_bytes())
    netlists = ''.join(checked_netlist(cdl(build(master))) for master, _ in INSTANCES.values())
    (folder/'fixture.cdl').write_text(netlists)
    origin = 2000+WINDOW_PS
    deck = circuit(corner, mode, loads, origin)
    (folder/'fixture.cir').write_text(deck)
    data = folder/'cycle.dat'
    data.unlink(missing_ok=True)
    with (folder/'fixture.log').open('w') as log:
        subprocess.run([str(binary), '-n', '-b', 'fixture.cir'], cwd=folder,
                       env=single_thread_env(bench.ENV), stdout=log, stderr=subprocess.STDOUT, timeout=120, check=True)
    raw = data.read_bytes()
    wave = [tuple(map(float, row.split())) for row in raw.splitlines()]
    columns = 1+len(NETS)+len(INSTANCES)+len(LINKS)
    if (not wave or any(len(row) != columns or not all(map(math.isfinite, row)) for row in wave)
            or any(a[0] >= b[0] for a, b in zip(wave, wave[1:]))):
        raise ValueError('Invalid ngspice waveform')
    start, stop = origin*1e-12, (origin+WINDOW_PS)*1e-12
    times = [row[0] for row in wave]
    if not times[0] < start < stop < times[-1]:
        raise ValueError('Incomplete ngspice measurement window')
    window = wave[bisect_left(times, start)-1:bisect_right(times, stop)+1]
    voltage = CORNERS[corner][0]
    traces, transitions, slews = measured_activity(window, voltage, origin, mode)
    gross_supply, receiver_bias = metered_supply(window, voltage, origin, traces)
    return dict(traces=traces, transitions=transitions, slew_ps=slews,
                gross_supply_w=gross_supply, receiver_bias_w=receiver_bias,
                receiver_load_ff=loads, total_load_ff=LOAD_FF, window_ps=[origin, origin+WINDOW_PS],
                waveform_sha256=sha256(raw).hexdigest(), deck_sha256=sha256(deck.encode()).hexdigest(),
                cdl_sha256=sha256(netlists.encode()).hexdigest())


def state_times(traces, specs):
    occupancy = Counter()
    for inst, (master, pins) in INSTANCES.items():
        spec = specs[master]
        for time, duration in plateaus(pins, traces):
            levels = {pin: next(bit for t, bit in reversed(traces[net]) if t <= time)
                      for pin, net in pins.items()}
            state = tuple((pin, levels[pin]) for pin in spec['inputs'])
            occupancy[inst, state, levels[spec['output']]] += duration
    return occupancy


def static_instance(index, master, spec, state, q, voltage):
    tag = f's{index}'
    pins = [*spec['inputs'], spec['output']]
    lines = [f'VP{tag} {tag}_vdd 0 {voltage:.16g}',
             f'X{tag} '+' '.join(f'{tag}_{pin}' for pin in pins) + f' {tag}_vdd VSS {master}']
    for pin in spec['inputs']:
        stages = bench.stages(spec, dict(state), q)
        bit = stages[0][1][pin]
        points = [(0, bit)]
        for time, vector in stages[1:]:
            if vector[pin] != bit:
                points.extend(((time-25, bit), (time+25, vector[pin])))
                bit = vector[pin]
        drive = f'{bit*voltage:.16g}' if len(points) == 1 else (
            'PWL('+' '.join(f'{t}p {value*voltage:.16g}' for t, value in points)+')')
        lines.append(f'V{tag}_{pin} {tag}_{pin} 0 {drive}')
    measures = [f'let rail{index} = {-voltage:.16g} * i(VP{tag})',
                f'meas tran leak{index} avg rail{index} from=10n to=11n',
                f'meas tran level{index} find v({tag}_{spec["output"]}) at=11n']
    return lines, measures


def settled_leakage(folder, binary, corner, meters):
    """Meter each occupied state with rail-driven inputs after the cell settles."""
    specs = plan(tuple(master for master, _ in INSTANCES.values()))
    occupancy = {mode: state_times(meter['traces'], specs) for mode, meter in meters.items()}
    states = sorted({state for durations in occupancy.values() for state in durations})
    voltage, temperature, _ = CORNERS[corner]
    folder.mkdir(parents=True, exist_ok=True)
    for model in MODELS:
        (folder/model).write_bytes((ROOT/'models/lib'/model).read_bytes())
    netlists = ''.join(checked_netlist(cdl(build(master))) for master in specs)
    (folder/'fixture.cdl').write_text(netlists)
    lines = ['Independently metered settled cell states', '.include fixture.cdl',
             f'.lib {bench.power_model(corner)} {corner}', f'.temp {temperature}',
             '.options tnom=27 reltol=1e-5', 'VG VSS 0 0']
    measures = []
    for index, (inst, state, q) in enumerate(states):
        master, _ = INSTANCES[inst]
        cells, readings = static_instance(index, master, specs[master], state, q, voltage)
        lines.extend(cells)
        measures.extend(readings)
    lines += ['.control', 'set measdgt=15', 'tran 4p 12n 0 4p', *measures,
              'quit', '.endc', '.end', '']
    deck = '\n'.join(lines)
    (folder/'static.cir').write_text(deck)
    proc = subprocess.run([str(binary), '-n', '-b', 'static.cir'], cwd=folder, env=single_thread_env(bench.ENV),
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    (folder/'static.log').write_text(proc.stdout)
    pairs = re.findall(r'(?m)^\s*((?:leak|level)\d+)\s*=\s*(\S+)', proc.stdout)
    readings = {key: float(value) for key, value in pairs}
    if (proc.returncode or len(pairs) != 2*len(states) or len(readings) != len(pairs)
            or not all(map(math.isfinite, readings.values()))):
        raise ValueError(f'{corner}: incomplete settled leakage measurements')
    for index, (_, _, q) in enumerate(states):
        if (readings[f'leak{index}'] < 0
                or abs(readings[f'level{index}']-q*voltage) > voltage*SETTLE_V_FRACTION):
            raise ValueError(f'{corner}: invalid settled leakage measurement for {states[index]}')
    watts = {state: readings[f'leak{index}'] for index, state in enumerate(states)}
    by_mode = {}
    for mode, durations in occupancy.items():
        by_mode[mode] = {inst: math.fsum(watts[key]*dt/WINDOW_PS for key, dt in durations.items()
                                       if key[0] == inst) for inst in INSTANCES}
    return by_mode, [dict(instance=inst, state=state, output=q, leakage_w=watts[inst, state, q])
                     for inst, state, q in states]


def power_breakdown(meter, voltage, leakage):
    result = {}
    for inst, output in OUTPUTS.items():
        total = meter['gross_supply_w'][inst]-meter['receiver_bias_w'][inst]
        # Rail-to-rail charging draws CV² per observed rise, using the
        # recorded receiver capacitance plus the fixture's explicit wire cap.
        switching = meter['transitions'][output]['rises']*LOAD_FF*1e-15*voltage**2/(WINDOW_PS*1e-12)
        result[inst] = dict(internal=total-switching-leakage[inst], switching=switching,
                            leakage=leakage[inst], total=total)
    result['Total'] = {term: math.fsum(row[term] for row in result.values()) for term in sta.TERMS}
    return result


def verilog():
    lines = ['module dut(input '+', '.join(INPUTS)+', output q);',
             '  wire '+', '.join(net for net in OUTPUTS.values() if net != 'q')+';']
    for inst, (master, pins) in INSTANCES.items():
        lines.append(f'  {master} {inst}(' + ', '.join(f'.{p}({n})' for p, n in pins.items()) + ');')
    return '\n'.join((*lines, 'endmodule', ''))


def vcd(traces):
    lines = ['$timescale 1 ps $end', '$scope module tb $end', '$scope module dut $end']
    changes = defaultdict(list)
    for scope, pins in (('', (*INPUTS, 'q')), *((inst, tuple(pins)) for inst, (_, pins) in INSTANCES.items())):
        if scope:
            lines.append(f'$scope module {scope} $end')
        for pin in pins:
            path = f'{scope}/{pin}' if scope else pin
            alias = f'v{len(changes[0])}'
            lines.append(f'$var wire 1 {alias} {pin} $end')
            for time, bit in traces[TRACE[path]]:
                changes[time].append(f'{bit}{alias}')
        if scope:
            lines.append('$upscope $end')
    lines += ['$upscope $end', '$upscope $end', '$enddefinitions $end']
    for time, values in sorted(changes.items()):
        lines.extend((f'#{time}', *values))
    return '\n'.join((*lines, f'#{WINDOW_PS}', ''))


def tcl(meter, mode):
    lines = [
        'read_liberty power.lib',
        'puts LIB_CELLS',
        'foreach cell [get_lib_cells *] {puts [get_property $cell name]}',
        'puts END_LIB_CELLS',
        'read_verilog fixture.v',
        'link_design dut',
        f'create_clock -name core_clock -period {PERIOD_PS/1000:g} [get_ports ck]',
        'set_clock_transition 0.02 [get_clocks core_clock]',
        'set_input_transition 0.02 [get_ports {a b sel lo hi}]',
        f'set_load {LOAD_FF/1000:g} [get_ports q]',
    ]
    toggling = MODE_INPUTS[mode][3]
    for edge, slew in MUX_SLEW_PS.items():
        lines.append(f'set_input_transition -{edge} {slew/1000:g} [get_ports {toggling}]')
    for net in meter['receiver_load_ff']:
        if net != 'q':
            lines.append(f'set_load -subtract_pin_load {LOAD_FF/1000:g} [get_nets {net}]')
    for inst, (_, pins) in INSTANCES.items():
        for pin, net in pins.items():
            if net in INPUTS or net == OUTPUTS[inst]:
                continue
            for edge, slew in meter['slew_ps'][net].items():
                lines.append(f'set_assigned_transition -{edge} {slew/1000:.12g} [get_pins {inst}/{pin}]')
    lines += [
        f'read_vcd -scope {fixture.SCOPE} fixture.vcd',
        'report_units', 'puts ANNOTATIONS', 'report_activity_annotation -report_annotated',
        'puts END_ANNOTATIONS', 'puts INSTANCES',
        'report_power -digits 12 -instances [get_cells {'+' '.join(INSTANCES)+'}]',
        'puts END_INSTANCES', 'puts DESIGN', 'report_power -digits 12', 'puts END_DESIGN',
    ]
    return '\n'.join((*lines, ''))


def parse_report(output):
    if re.search(r'(?im)^\s*(?:warning|error)\b', output):
        raise ValueError('OpenSTA reported a tool warning or error')
    cells = sta.block(output, 'LIB_CELLS').split()
    if len(cells) != len(FINAL_CELLS) or set(cells) != set(FINAL_CELLS):
        raise ValueError('OpenSTA library query did not return all 53 cells')
    annotations = sta.block(output, 'ANNOTATIONS')
    expected = set(TRACE)
    match = re.fullmatch(r'\s*vcd\s+(\d+)\s+unannotated\s+0\s+Annotated pins:\s*\n(.*)',
                         annotations, re.S)
    if not match or int(match[1]) != len(expected):
        raise ValueError('OpenSTA activity coverage is incomplete')
    pins = [tuple(line.split()) for line in match[2].splitlines() if line.strip()]
    if len(pins) != len(expected) or set(pins) != {('vcd', path) for path in expected}:
        raise ValueError('OpenSTA activity sources or pins differ')
    if not set(sta.UNITS) <= {line.strip() for line in output.splitlines()}:
        raise ValueError('Unexpected OpenSTA report units')
    reports = [sta.block(output, name) for name in ('INSTANCES', 'DESIGN')]
    if any('Power (Watts)' not in report for report in reports):
        raise ValueError('OpenSTA reports must use watts')
    fields = (r'[ \t]+('+sta.FLOAT+')')*4
    rows = re.findall(r'(?m)^'+fields+r'[ \t]+(\w+)[ \t]*$', reports[0])
    totals = re.findall(r'(?m)^Total'+fields+r'[ \t]+[\d.]+%[ \t]*$', reports[1])
    if len(rows) != len(INSTANCES) or {row[-1] for row in rows} != set(INSTANCES) or len(totals) != 1:
        raise ValueError('OpenSTA power rows are incomplete')
    rows.append((*totals[0], 'Total'))
    result = {row[-1]: dict(zip(sta.TERMS, map(float, row[:-1]), strict=True)) for row in rows}
    for inst, terms in result.items():
        if (not all(map(math.isfinite, terms.values()))
                or not agreement(terms['total'], math.fsum(terms[term] for term in sta.TERMS[:-1]), READER)):
            raise ValueError(f'OpenSTA power terms do not reconcile for {inst}')
    if not all(agreement(result['Total'][term], math.fsum(result[inst][term] for inst in INSTANCES),
                         READER) for term in sta.TERMS):
        raise ValueError('OpenSTA design and instance power do not reconcile')
    return result, sorted(expected), sorted(cells)


def report(folder, liberty, meter, mode):
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'power.lib').write_text(liberty)
    (folder/'fixture.v').write_text(verilog())
    (folder/'fixture.vcd').write_text(vcd(meter['traces']))
    (folder/'run.tcl').write_text(tcl(meter, mode))
    proc = subprocess.run([str(sta.binary()), '-exit', 'run.tcl'], cwd=folder, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    (folder/'sta.log').write_text(proc.stdout)
    if proc.returncode:
        raise ValueError('OpenSTA execution failed')
    return parse_report(proc.stdout)
