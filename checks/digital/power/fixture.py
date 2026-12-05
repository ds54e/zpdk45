# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""An activity-controlled buffer, gated path and clocked storage fixture."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import math
import re
import subprocess

from checks.common import single_thread_env
from checks.liberty.oracle import checked_netlist, integral
from generators.digital.liberty.config import CORNERS, ROOT
from generators.digital.liberty.parse import parse
from generators.digital.liberty.record import MODELS
from generators.digital.power.inventory import Event
from generators.digital.stdcells.generate import build, cdl
from generators.digital.power.bench import ENV

PERIOD_PS = 10000
TRANSITION_PS = 20
LOAD_FF = 4
SCOPE = 'tb/dut'
PORTS = ('a', 'en', 'd', 'ck', 'y', 'q')
INSTANCES = {
    'buf1': ('BUF_X1', {'A': 'a', 'Y': 'b'}),
    'gate1': ('NAND2_X1', {'A': 'b', 'B': 'en', 'Y': 'y'}),
    'ff1': ('DFF_X1', {'D': 'd', 'CLK': 'ck', 'Q': 'q'}),
}
TRACE = dict((port, port) for port in PORTS)
TRACE.update((f'{inst}/{pin}', net) for inst, (_, pins) in INSTANCES.items() for pin, net in pins.items())
CAPTURE_MODES = ('q_toggling', 'quarter_rate')
MODES = ('idle', 'clock_only', 'data_toggling', 'blocked', *CAPTURE_MODES)


@dataclass(frozen=True)
class Activity:
    rises: int
    falls: int
    duty: float


def verilog():
    lines = ['module dut(input a, en, d, ck, output y, q);', '  wire b;']
    for inst, (master, pins) in INSTANCES.items():
        lines.append(f'  {master} {inst}(' + ', '.join(f'.{p}({n})' for p,n in pins.items()) + ');')
    return '\n'.join((*lines, 'endmodule', ''))


def window_ps(mode):
    return (8 if mode == 'quarter_rate' else 4)*PERIOD_PS


def timeline(mode):
    if mode not in MODES:
        raise ValueError('Unknown activity window')
    busy = mode in ('data_toggling', 'blocked')
    enabled = int(mode == 'data_toggling')
    states = {pin: [(0, value)] for pin, value in
              dict(a=0, en=enabled, d=0, ck=0, b=0, y=1, q=0).items()}
    for i in range(window_ps(mode)//PERIOD_PS):
        start = i*PERIOD_PS
        if mode != 'idle':
            states['ck'] += [(start+2500, 1), (start+7500, 0)]
        if busy:
            edges = [(start+1250, 1), (start+6250, 0)]
            states['a'] += edges
            # Deterministic functional waveform. Finite propagation delays
            # are measured independently in the transistor-level cycle.
            states['b'] += [(t+20, v) for t, v in edges]
            if enabled:
                states['y'] += [(t+40, 1-v) for t, v in edges]
    if mode == 'q_toggling':
        # Capture a new value on every clock rise. Each direction on D
        # occurs once with CLK low and once with CLK high.
        states['d'] += [(1250, 1), (6250, 0), (16250, 1), (31250, 0)]
        states['q'] += [(t+40, (i+1) % 2)
                        for i, (t, _) in enumerate(states['ck'][1::2])]
    if mode == 'quarter_rate':
        # Two captures close the cycle. D changes while the clock is low,
        # before the fourth and eighth rising edges.
        states['d'] += [(i*PERIOD_PS+1250, bit) for i, bit in ((3, 1), (7, 0))]
        states['q'] += [(i*PERIOD_PS+2540, bit) for i, bit in ((3, 1), (7, 0))]
    return states


def activity(changes, stop_ps):
    if changes[0][0] or any(not first[0] < second[0] or first[1] == second[1]
                            for first, second in zip(changes, changes[1:])):
        raise ValueError('Invalid activity transition record')
    durations = zip(changes, [*(t for t, _ in changes[1:]), stop_ps], strict=True)
    return Activity(sum(v for _,v in changes[1:]), sum(1-v for _,v in changes[1:]),
                    sum((stop-start)*v for (start,v),stop in durations)/stop_ps)


def vcd(mode, *, drop=None, shift_end=0):
    states = timeline(mode)
    lines = ['$timescale 1 ps $end', '$scope module tb $end', '$scope module dut $end']
    changes = defaultdict(list)
    for scope, members in (('', PORTS), *((inst, tuple(pins)) for inst,(_,pins) in INSTANCES.items())):
        if scope:
            lines.append(f'$scope module {scope} $end')
        for pin in members:
            path = f'{scope}/{pin}' if scope else pin
            if path == drop:
                continue
            alias = f'v{len(changes[0])}'
            lines.append(f'$var wire 1 {alias} {pin} $end')
            for t, bit in states[TRACE[path]]:
                changes[t].append(f'{bit}{alias}')
        if scope:
            lines.append('$upscope $end')
    lines += ['$upscope $end', '$upscope $end', '$enddefinitions $end']
    for t, rows in sorted(changes.items()):
        lines.extend((f'#{t}', *rows))
    lines.append(f'#{window_ps(mode)+shift_end}')
    return '\n'.join(lines)+'\n'


def count_vcd(text, mode, scope=SCOPE):
    stack, paths = [], {}
    data = defaultdict(list)
    timestamp = -1
    units = False
    definitions = True
    for row in text.splitlines():
        if definitions and row == '$timescale 1 ps $end' and not units:
            units = True
        elif definitions and (m := re.fullmatch(r'\$scope module (\w+) \$end', row)):
            stack.append(m[1])
        elif definitions and row == '$upscope $end' and stack:
            stack.pop()
        elif definitions and (m := re.fullmatch(r'\$var wire 1 (v\d+) (\w+) \$end', row)):
            parent = '/'.join(stack)
            if not parent.startswith(scope) or m[1] in paths:
                raise ValueError('Unexpected activity hierarchy or duplicate VCD signal')
            suffix = parent.removeprefix(scope)
            if suffix and not suffix.startswith('/'):
                raise ValueError('Unexpected activity hierarchy')
            paths[m[1]] = (suffix+'/'+m[2]).strip('/')
        elif definitions and not stack and row == '$enddefinitions $end':
            definitions = False
        elif not definitions and (m := re.fullmatch(r'#(\d+)', row)) and int(m[1]) > timestamp:
            timestamp = int(m[1])
        elif not definitions and (m := re.fullmatch(r'([01])(v\d+)', row)) and m[2] in paths and timestamp >= 0:
            data[paths[m[2]]].append((timestamp, int(m[1])))
        else:
            raise ValueError('Invalid deterministic VCD syntax')
    stop_ps = window_ps(mode)
    if not units or definitions or timestamp != stop_ps:
        raise ValueError('Incorrect VCD units or activity window')
    if len(paths) != len(TRACE) or set(data) != set(TRACE):
        raise ValueError('Missing or unexpected VCD coverage')
    expected = timeline(mode)
    for pin, net in TRACE.items():
        if data[pin] != expected[net]:
            raise ValueError(f'Unexpected waveform for observed pin {pin}')
    return {pin: activity(rows, stop_ps) for pin, rows in data.items()}


def contract_cap_pf(text):
    cell = next(cell for cell in parse(text).children('cell') if cell.args == ('NAND2_X1',))
    group = next(pin for pin in cell.children('pin') if pin.args == ('A',))
    cap = float(group.attrs['capacitance'])
    if not 0 < cap < LOAD_FF/1000:
        raise ValueError('Receiver input capacitance outside fixture scope')
    return cap


def state_occupancy(changes, pins, stop_ps):
    times = sorted({0, stop_ps, *(t for rows in changes.values() for t, _ in rows)})
    occupancy = defaultdict(int)
    for start, stop in zip(times, times[1:]):
        state = tuple((pin, next(v for t,v in reversed(changes[net]) if t <= start))
                      for pin, net in pins.items())
        occupancy[state] += stop-start
    return {state: elapsed/stop_ps for state, elapsed in occupancy.items()}


def event_occurrences(changes, spec, pins):
    output = spec['output']
    flows = defaultdict(int)
    for pin in spec['inputs']:
        for t, edge in changes[pins[pin]][1:]:
            inputs = tuple((p, next(v for time,v in reversed(changes[pins[p]]) if time < t))
                           for p in spec['inputs'])
            y = changes[pins[output]]
            q0 = next(v for time,v in reversed(y) if time < t)
            # No competing related input edges are within the propagation window.
            q1 = next((v for time,v in y if t <= time <= t+40), q0)
            flows[(pin, inputs, q0, q1, 'rise' if edge else 'fall')] += 1
    return flows


def reference(mode, corner, specs, pieces, *, load_ff=LOAD_FF):
    voltage = CORNERS[corner][0]
    stop_ps = window_ps(mode)
    seconds = stop_ps*1e-12
    changes = timeline(mode)
    result, internal_magnitude = {}, {}
    for inst, (master, pins) in INSTANCES.items():
        spec = specs[master]
        piece = pieces[master, corner]
        from_rows = {}
        for row in piece['events']:
            if (row['slew_ps'], row['load_ff']) == (TRANSITION_PS, LOAD_FF):
                evt = Event(**row['event'])
                from_rows[evt.pin, tuple(map(tuple, evt.before)), evt.q0, evt.q1, evt.edge] = row['internal_j']
        contributions = [from_rows[event]*count/seconds for event, count in
                         event_occurrences(changes, spec, pins).items()]
        internal = math.fsum(contributions)
        internal_magnitude[inst] = math.fsum(map(abs, contributions))
        out = activity(changes[pins[spec['output']]], stop_ps)
        switching = .5*load_ff*1e-15*voltage**2*(out.rises+out.falls)/seconds
        has_storage = 'sequential' in spec
        leakage_pins = pins if has_storage else {pin: pins[pin] for pin in spec['inputs']}
        watts = {(tuple(map(tuple, row['state'])), row['q'] if has_storage else None): row['leakage_w']
                 for row in piece['leakage']}
        leakage = 0.
        for state, duty in state_occupancy(changes, leakage_pins, stop_ps).items():
            values = dict(state)
            key = (tuple((pin, values[pin]) for pin in spec['inputs']),
                   values[spec['output']] if has_storage else None)
            leakage += duty*watts[key]
        result[inst] = dict(internal=internal, switching=switching, leakage=leakage,
                            total=internal+switching+leakage)
    result['Total'] = {term: math.fsum(row[term] for row in result.values()) for term in result['buf1']}
    internal_magnitude['Total'] = math.fsum(internal_magnitude.values())
    return result, internal_magnitude


def reader_reference(mode, corner, pieces, physical, magnitude):
    """Independently evaluate the pinned reader's DFF duty-weighted terms."""
    if mode not in CAPTURE_MODES:
        return physical, magnitude
    changes = timeline(mode)
    pins = INSTANCES['ff1'][1]
    stop_ps = window_ps(mode)
    stats = {pin: activity(changes[net], stop_ps) for pin, net in pins.items()}
    seconds = stop_ps*1e-12
    piece = pieces['DFF_X1', corner]

    def probability(pin, bit):
        duty = stats[pin].duty
        return duty if bit else 1-duty

    samples = [(Event(**row['event']), row['internal_j']) for row in piece['events']
               if (row['slew_ps'], row['load_ff']) == (TRANSITION_PS, LOAD_FF)]
    clock_j = {(dict(event.before)['D'], event.q0, event.edge): energy
               for event, energy in samples if event.kind == 'clock_input'}
    densities = {pin: (a.rises+a.falls)/seconds for pin, a in stats.items()}
    contributions = []
    for event, energy in samples:
        before = dict(event.before)
        if event.switching:
            baseline = clock_j[event.q0, event.q0, 'rise']
            contributions.append((energy-baseline)*densities['Q']/2)
        elif event.pin == 'CLK':
            if before['D'] == event.q0:
                contributions.append(energy*densities['CLK']*probability('Q', event.q0)/2)
        else:
            # Each D direction uses the mean energy of the two stored states.
            contributions.append(energy*densities['D']*probability('CLK', before['CLK'])/4)
    for stored in (0, 1):
        extra = clock_j[1-stored, stored, 'fall'] - clock_j[stored, stored, 'fall']
        contributions.append(extra*densities['D']*probability('CLK', 1)/2)
    flop = dict(physical['ff1'], internal=math.fsum(contributions), leakage=math.fsum(
        row['leakage_w']*probability('Q', row['q'])
        *math.prod(probability(pin, bit) for pin, bit in row['state'])
        for row in piece['leakage']))
    flop['total'] = math.fsum(flop[term] for term in ('internal', 'switching', 'leakage'))
    result = dict(physical, ff1=flop)
    result['Total'] = {term: math.fsum(result[inst][term] for inst in INSTANCES) for term in flop}
    magnitudes = dict(magnitude, ff1=math.fsum(map(abs, contributions)))
    magnitudes['Total'] = math.fsum(magnitudes[inst] for inst in INSTANCES)
    return result, magnitudes


def metered(folder, binary, corner, mode, cap_pf):
    folder.mkdir(parents=True, exist_ok=True)
    voltage, temp, _ = CORNERS[corner]
    for model in MODELS:
        path = folder/model
        path.write_bytes((ROOT/'models/lib'/model).read_bytes())
    netlists = ''.join(checked_netlist(cdl(build(master))) for master, _ in INSTANCES.values())
    (folder/'fixture.cdl').write_text(netlists)
    changes = timeline(mode)
    # Establish Q through a clock pulse, then replay one full stimulus cycle.
    stop_ps = window_ps(mode)
    warmup = stop_ps if mode in CAPTURE_MODES else PERIOD_PS
    origin = 2000+warmup
    end = origin+stop_ps
    lines = ['Independently metered logic path', '.include fixture.cdl',
             f'.lib {MODELS[int(corner != "tt")]} {corner}', f'.temp {temp}', 'VG VSS 0 0']
    for node in ('a', 'en', 'd', 'ck'):
        start = changes[node][0][1]
        edges = [(t+offset, v) for offset, duration in ((2000, warmup), (origin, stop_ps))
                 for t, v in changes[node][1:] if t < duration]
        if node == 'ck':
            edges = [(500, 1), (1100, 0), *edges]
        pts = [(0, start)]
        for t, bit in edges:
            pts += [(t-TRANSITION_PS/1.2, 1-bit), (t+TRANSITION_PS/1.2, bit)]
        lines.append(f'Vi{node} {node} 0 PWL(' + ' '.join(f'{t:.15g}p {bit*voltage:g}' for t,bit in pts) + ')')
    for inst, (master, pins) in INSTANCES.items():
        lines += [f'V{inst} {inst}vdd 0 {voltage}', 'X'+inst+' '+' '.join(pins.values())
                  +f' {inst}vdd VSS {master}']
    nodes = ('a', 'd', 'ck', 'b', 'y', 'q')
    signals = [*(f'v({node})' for node in nodes), *(f'i(V{inst})' for inst in INSTANCES)]
    lines += [f'Cb b 0 {LOAD_FF-1000*cap_pf:.15g}f', f'Cy y 0 {LOAD_FF}f', f'Cq q 0 {LOAD_FF}f',
              '.control', 'set wr_singlescale', 'set numdgt=17',
              f'tran 1p {end+100}p 0 1p',
              'wrdata cycle.dat ' + ' '.join(signals),
              'quit', '.endc', '.end', '']
    deck = '\n'.join(lines)
    (folder/'fixture.cir').write_text(deck)
    with (folder/'fixture.log').open('w') as log:
        subprocess.run([str(binary), '-n', '-b', 'fixture.cir'], env=single_thread_env(ENV), cwd=folder,
                       stdout=log, stderr=subprocess.STDOUT, timeout=120, check=True)
    raw = (folder/'cycle.dat').read_bytes()
    wave = [tuple(map(float, row.split())) for row in raw.splitlines()]
    window = [x for x in wave if origin*1e-12 <= x[0] <= end*1e-12]
    if not window or any(len(row) != len(signals)+1 or not all(map(math.isfinite, row)) for row in wave):
        raise ValueError('Invalid metered fixture waveform')
    for i, node in enumerate(nodes, 1):
        levels = [int(row[i] >= voltage/2) for row in window]
        transitions = [b-a for a,b in zip(levels, levels[1:])]
        expected = activity(changes[node], stop_ps)
        if ((transitions.count(1), transitions.count(-1)) != (expected.rises, expected.falls)
                or (levels[0], levels[-1]) != (changes[node][0][1], changes[node][-1][1])):
            raise ValueError(f'Metered logic transition or endpoint mismatch on {node}')
    watts = {inst: -voltage*integral(wave, index, origin*1e-12, end*1e-12)/(stop_ps*1e-12)
             for index, inst in enumerate(INSTANCES, len(nodes)+1)}
    return dict(supply_w=watts, total_w=math.fsum(watts.values()),
                waveform_sha256=sha256(raw).hexdigest(), deck_sha256=sha256(deck.encode()).hexdigest(),
                cdl_sha256=sha256(netlists.encode()).hexdigest(), period_ps=PERIOD_PS, window_ps=[origin,end],
                requested_load_ff=LOAD_FF, buffer_wire_load_ff=LOAD_FF-1000*cap_pf)
