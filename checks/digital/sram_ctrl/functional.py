# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthesize, time and replay the SRAM controller with the installed kit."""
import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, command, write_json
from checks.digital.simulation import rising_samples
from checks.sram.functional.scoreboard import Access
from examples.digital.sram_ctrl.binding import EXAMPLE, INSTANCE, TOP, read_latency, render_top, roles
from generators.digital.flow.scripts import quote, synthesis
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract

SDC = EXAMPLE / 'sram_ctrl.sdc'
CONTROLLER = EXAMPLE / 'controller.v'
BENCH = 'bench'
DUT = (BENCH, 'dut')
PIN_ROLES = ('clock', 'select', 'write_enable', 'word_address', 'write_data',
             'primary_power', 'primary_ground')
MODES = ('idle', 'read', 'write')


@dataclass(frozen=True)
class Cycle:
    reset: bool
    command: Access


@dataclass(frozen=True)
class Window:
    first_edge: int
    cycles: int


def stimulus(contract):
    """Issue commands in the setup half-cycle before each numbered edge."""
    words, width = contract.data['words'], contract.data['bits_per_word']
    mask = (1 << width) - 1
    address_width = roles(contract)['word_address']['width']
    idle = Cycle(False, Access(False, False, 0, 0))

    def read(address):
        return Cycle(False, Access(True, False, address, 0))

    def write(address, data):
        return Cycle(False, Access(True, True, address, data))

    # The initial read probes an unwritten location. Initialize all locations
    # and capture a known word before either activity window.
    initial = [(address + 1) & mask for address in range(words)]
    cycles = [Cycle(True, idle.command), read(words - 2)]
    cycles += [write(address, data) for address, data in enumerate(initial)]
    # A write enable alone must leave initialized storage untouched.
    cycles += [Cycle(False, Access(False, True, 0, initial[0] ^ mask)), read(0), idle, idle]

    # Each pass writes and reads every location. The address chunks give every
    # location a unique signature across passes even for narrower data buses.
    active = []
    shifts = range(0, address_width, width)
    for shift in shifts:
        active += [write(address, ((address >> shift) ^ (mask - 1)) & mask)
                   for address in range(words)]
        active += [read(address) for address in range(words)]
    final_value_at_one = ((1 >> shifts[-1]) ^ (mask - 1)) & mask
    active += [write(1, final_value_at_one ^ mask), read(1), read(0), idle, idle]

    quiet = Window(len(cycles) + 1, len(active))
    cycles += [idle] * (len(active) + 1)
    working = Window(len(cycles) + 1, len(active))
    cycles += active + [idle, idle]
    return cycles, {'idle': quiet, 'active': working}


def clock_period_ps(sdc=SDC):
    """Read the example's sole cycle definition for zero-delay replay."""
    clock, = re.findall(r'^create_clock -name clk -period ([\d.]+) '
                        r'-waveform \{([\d.]+) ([\d.]+)\} \[get_ports clk\]$',
                        sdc.read_text(), re.M)
    period, rise, fall = map(Decimal, clock)
    period_ps = period * 1000
    if not (rise == 0 and 0 < fall * 2 == period and period_ps % 4 == 0):
        raise ValueError('Replay needs equal clock phases and integral quarter-period ticks')
    return int(period_ps)


def bench_source(contract, cycles):
    ports = roles(contract)
    aw, dw = (ports[role]['width'] for role in ('word_address', 'write_data'))
    sw = (len(cycles) - 1).bit_length()
    cases = []
    for index, cycle in enumerate(cycles):
        cmd = cycle.command
        cases.append(f"      {sw}'d{index}: controls = {{1'b{int(cycle.reset)}, "
                     f"1'b{int(cmd.selected)}, 1'b{int(cmd.writing)}, "
                     f"{aw}'d{cmd.address}, {dw}'d{cmd.data}}};")
    return f"""module {BENCH}(input wire clk, output wire [{dw - 1}:0] readback);
  reg [{sw - 1}:0] step = 0;
  reg [{2 + aw + dw}:0] controls;
  wire reset, request, write_enable;
  wire [{aw - 1}:0] address;
  wire [{dw - 1}:0] write_data;

  always @(negedge clk)
    step <= step + 1'b1;

  always @* begin
    case (step)
{chr(10).join(cases)}
      default: controls = 0;
    endcase
  end

  assign {{reset, request, write_enable, address, write_data}} = controls;
  {TOP} dut (
    .clk(clk), .reset(reset), .request(request), .write_enable(write_enable),
    .address(address), .write_data(write_data), .readback(readback),
    .VDD(1'b1), .VSS(1'b0)
  );
endmodule
"""


def bits(value, width):
    return 'x' * width if value is None else f'{value:0{width}b}'


def expected_history(contract, cycles):
    """Model queued commands, storage, the macro output and the capture flop."""
    ports = roles(contract)
    latency = read_latency(contract)
    aw, dw = (ports[role]['width'] for role in ('word_address', 'read_data'))
    cs, we = (ports[role]['active'] for role in ('select', 'write_enable'))
    storage = [None] * contract.data['words']
    registered = read_data = pending = issued = None
    rows = []
    for edge, cycle in enumerate(cycles, 1):
        before = registered
        captured_from = None
        selected = not cycle.reset and issued is not None and issued.selected
        mode = issued.mode if selected else 'idle'
        by_role = {
            'clock': '1',
            'select': str(cs if selected else 1 - cs),
            'write_enable': bits(None if issued is None else
                                 we if issued.writing else 1 - we, 1),
            'word_address': bits(None if issued is None else issued.address, aw),
            'write_data': bits(None if issued is None else issued.data, dw),
            'primary_power': '1',
            'primary_ground': '0',
        }
        if cycle.reset:
            registered, pending = 0, None
            issued = Access(False, False, 0, 0)
        else:
            if pending is not None:
                captured_from, registered = pending
                if edge != captured_from + latency:
                    raise AssertionError('Unexpected capture latency in scoreboard')
            pending = None
            if mode == 'write':
                storage[issued.address] = issued.data
            if mode == 'read':
                read_data = storage[issued.address]
                pending = (edge, read_data)
            issued = cycle.command
        rows.append({
            'edge': edge, 'operation': mode,
            'pins_at_sample': {port['name']: by_role[port['role']]
                               for port in contract.data['ports_in_order']
                               if port['role'] in by_role},
            'macro_word_after_sample': bits(read_data, dw),
            'readback_before_edge': bits(before, dw),
            'readback_after_capture': bits(registered, dw),
            'captured_from_edge': captured_from,
        })
    return rows


class TraceMismatch(AssertionError):
    def __init__(self, edge, tick, pin, expected, observed):
        self.edge, self.pin = edge, pin
        self.expected, self.observed = expected, observed
        super().__init__(f'Edge {edge} at VCD tick {tick}, {pin}: expected {expected}, got {observed}')


def path_name(parts):
    """Render a hierarchy path without hiding slashes inside identifiers."""
    return '/'.join(part.replace('%', '%25').replace('/', '%2F') for part in parts)


@dataclass(frozen=True)
class Signal:
    scope: tuple
    name: str
    code: str
    width: int
    indices: tuple

    @property
    def path(self):
        return path_name((*self.scope, self.name))

    def bit_names(self):
        return [f'{self.path}[{bit}]' for bit in self.indices] if self.indices else [self.path]


@dataclass(frozen=True)
class Trace:
    header: tuple
    timescale: str
    signals: dict
    events: dict


def read_vcd(path):
    """Read the grouped, four-state, zero-delay VCD emitted by Yosys sim."""
    scope, signals, widths, header, events = [], {}, {}, [], {}
    timescale = tick = None
    in_header = True
    for raw in path.read_text(encoding='ascii').splitlines():
        line = raw.strip()
        if not line:
            continue
        fields = line.split()
        if in_header:
            header.append(line)
            if fields[0] == '$timescale':
                _, timescale, _ = fields
            elif fields[0] == '$scope':
                scope.append(fields[2])
            elif fields[0] == '$upscope':
                scope.pop()
            elif fields[0] == '$var':
                _, _, size, code, name, *suffix, _ = fields
                width = int(size)
                indices = ()
                if suffix:
                    bounds = re.fullmatch(r'\[(-?\d+):(-?\d+)\]', suffix[0])
                    if bounds is None or len(suffix) != 1:
                        raise AssertionError(f'Invalid VCD bit range for {name}')
                    left, right = map(int, bounds.groups())
                    step = 1 if left < right else -1
                    indices = tuple(range(left, right + step, step))
                signal = Signal(tuple(scope), name, code, width, indices)
                key = (*signal.scope, signal.name)
                if (key in signals or widths.get(code, width) != width
                        or len(indices) != width and (width != 1 or indices)):
                    raise AssertionError(f'Conflicting VCD declaration for {signal.path}')
                signals[key] = signal
                widths[code] = width
            elif fields[0] == '$enddefinitions':
                in_header = False
        elif line.startswith('#') and line[1:].isascii() and line[1:].isdecimal():
            next_tick = int(line[1:])
            if tick is not None and next_tick <= tick:
                raise AssertionError(f'Unordered VCD timestamp {next_tick}')
            tick = next_tick
            events[tick] = {}
        else:
            match = re.fullmatch(r'b([01xz]+)\s+(\S+)|([01xz])(\S+)', line)
            if not match or tick is None:
                raise AssertionError(f'Invalid VCD event {line!r}')
            vector, bus, scalar, single = match.groups()
            value, code = (vector, bus) if vector is not None else (scalar, single)
            if code not in widths or len(value) > widths[code] or code in events[tick]:
                raise AssertionError(f'Invalid VCD value for {code} at tick {tick}')
            events[tick][code] = value.rjust(widths[code], value[0] if value[0] in 'xz' else '0')
    if in_header or scope or timescale != '1ps' or not events or events.get(0, {}).keys() != widths.keys():
        raise AssertionError('Incomplete or unsupported VCD header and initial values')
    return Trace(tuple(header), timescale, signals, events)


def require_value(edge, tick, path, indices, expected, observed):
    if observed != expected:
        pin = path
        if indices:
            different = (f'{path}[{index}]' for index, a, b in zip(indices, expected, observed, strict=True)
                         if a != b)
            pin = ', '.join(different)
        raise TraceMismatch(edge, tick, pin, expected, observed)


def signal_at(trace, path, width):
    signal = trace.signals.get(path)
    if signal is None or signal.width != width:
        raise AssertionError(f'VCD needs {path_name(path)} with width {width}')
    if width > 1 and signal.indices != tuple(range(width - 1, -1, -1)):
        raise AssertionError(f'VCD needs descending [width-1:0] bits at {path_name(path)}')
    return signal


def score_trace(trace, contract, expected, period, macro):
    """Score real macro pins just before its clock edge and readback after it."""
    if max(trace.events) != len(expected) * period + 2:  # Yosys final VCD marker.
        raise AssertionError(f'Incomplete trace: expected {len(expected)} clock edges and final VCD marker, '
                             f'got final tick {max(trace.events)}')
    ports = roles(contract)
    clock = signal_at(trace, (BENCH, 'clk'), 1)
    clock_name = ports['clock']['name']
    pins = {p['name']: signal_at(trace, (*macro, p['name']), p['width'])
            for p in contract.data['ports_in_order'] if p['role'] in PIN_ROLES}
    output = ports['read_data']
    macro_word = signal_at(trace, (*macro, output['name']), output['width'])
    readback = signal_at(trace, (*DUT, 'readback'), output['width'])
    cs_name, we_name = (ports[role]['name'] for role in ('select', 'write_enable'))
    cs, we = (str(ports[role]['active']) for role in ('select', 'write_enable'))
    values, rows = {}, []
    half = period // 2
    expected_clock = {0: 'x'}
    expected_clock.update((tick, '1' if tick % period == 0 else '0')
                          for tick in range(half, len(expected) * period + 1, half))
    for signal in (clock, pins[clock_name]):
        actual_clock = {tick: changes[signal.code] for tick, changes in trace.events.items()
                        if signal.code in changes}
        if actual_clock != expected_clock:
            first = min(tick for tick in actual_clock.keys() | expected_clock.keys()
                        if actual_clock.get(tick) != expected_clock.get(tick))
            raise AssertionError(f'{signal.path}: unexpected clock event at tick {first}')
    for tick, changes in trace.events.items():
        if tick and changes.get(clock.code) == '1':
            edge = tick // period
            want = expected[edge - 1]
            sampled = {name: ('1' if name == clock_name else values[pin.code])
                       for name, pin in pins.items()}
            for name, pin in pins.items():
                require_value(edge, tick, pin.path, pin.indices, want['pins_at_sample'][name], sampled[name])
            require_value(edge, tick, readback.path + ' before edge', readback.indices,
                          want['readback_before_edge'], values[readback.code])
            values.update(changes)
            require_value(edge, tick, macro_word.path, macro_word.indices,
                          want['macro_word_after_sample'], values[macro_word.code])
            require_value(edge, tick, readback.path, readback.indices,
                          want['readback_after_capture'], values[readback.code])
            mode = 'idle'
            if sampled[cs_name] == cs:
                mode = 'write' if sampled[we_name] == we else 'read'
            rows.append(dict(want, tick=tick, operation=mode, pins_at_sample=sampled,
                             macro_word_after_sample=values[macro_word.code],
                             readback_after_capture=values[readback.code]))
        else:
            values.update(changes)
    return rows


def operation_counts(rows):
    return {mode: sum(row['operation'] == mode for row in rows) for mode in MODES}


def write_vcd(path, header, events):
    with path.open('w', encoding='ascii') as stream:
        stream.write('\n'.join(header) + '\n')
        for tick, changes in events.items():
            stream.write(f'#{tick}\n')
            for code, value in changes.items():
                stream.write(f'b{value} {code}\n')


def export_window(trace, rows, period, window, path, macro):
    """Cut an integral window with its initial values and count bit transitions."""
    first, cycles = window.first_edge, window.cycles
    start = first * period - period // 4
    duration = cycles * period
    end = start + duration
    state, cropped = {}, {}
    transitions, unknown = Counter(), Counter()
    for tick, changes in trace.events.items():
        if tick in (start, end):
            raise AssertionError(f'Activity boundary coincides with VCD tick {tick}')
        if tick < start:
            state.update(changes)
        elif tick < end:
            if not cropped:
                cropped[0] = state.copy()
            cropped[tick - start] = changes
            for code, value in changes.items():
                for offset, (prev, new) in enumerate(zip(state[code], value, strict=True)):
                    if prev != new:
                        counts = transitions if prev in '01' and new in '01' else unknown
                        counts[code, offset] += 1
            state.update(changes)
        else:
            break
    if not cropped or end > max(trace.events):
        raise AssertionError('Incomplete activity window')
    cropped[duration] = {}
    write_vcd(path, trace.header, cropped)

    bit_counts = {name: {'known': transitions[signal.code, offset],
                         'unknown': unknown[signal.code, offset]}
                  for signal in trace.signals.values() if signal.scope[:len(DUT)] == DUT
                  for offset, name in enumerate(signal.bit_names())}
    if bit_counts[path_name((*DUT, 'clk'))] != {'known': 2 * cycles, 'unknown': 0}:
        raise AssertionError('Activity window has the wrong number of clock transitions')
    return dict(vcd=path.name, timescale=trace.timescale, scope=path_name(DUT),
                macro_scope=path_name(macro), start_tick=start, end_tick=end, duration_ticks=duration,
                cycle_boundaries=[start + index * period for index in range(cycles + 1)],
                rising_edges=[row['tick'] for row in rows[first - 1:first - 1 + cycles]],
                clock_cycles=cycles, operations=operation_counts(rows[first - 1:first - 1 + cycles]),
                bit_transitions=bit_counts)


class InstanceMismatch(AssertionError):
    pass


def mapped_instances(data, contract):
    master = contract.data['master']
    modules = data['modules']
    top = modules[TOP]
    cells = top['cells']
    macros = [name for name, cell in cells.items() if cell['type'] == master]
    if len(macros) != 1:
        raise InstanceMismatch(f'Post-map {master} instance count: expected 1, got {len(macros)}')
    if macros != [INSTANCE] or int(modules[master]['attributes'].get('blackbox', '0'), 2) != 1:
        raise InstanceMismatch(f'Post-map {master} must be a black box at {TOP}/{INSTANCE}')
    # DFF_X1 is the clocked cell used by the mapping recipe for this controller.
    clock = top['ports']['clk']['bits']
    flops = {name: cell for name, cell in cells.items()
             if cell['type'] == 'DFF_X1' and cell['connections']['CLK'] == clock}
    outputs = top['ports']['readback']['bits']
    capture = {cell['connections']['Q'][0]: name for name, cell in flops.items()}
    if not set(outputs) <= capture.keys() or len(flops) <= len(outputs):
        raise AssertionError('Post-map design needs registered readback and clocked controller flip-flops')
    return dict(master=master, instance=INSTANCE, flip_flops=sorted(flops),
                capture_flops=[capture[bit] for bit in outputs])


def macro_instances(netlist, master, module=TOP, path=()):
    for name, cell in netlist['modules'][module]['cells'].items():
        kind = cell['type']
        if kind == master:
            yield (*path, name)
        elif kind in netlist['modules']:
            yield from macro_instances(netlist, master, kind, (*path, name))


def yosys(work, label, script):
    work.mkdir(parents=True, exist_ok=True)
    source = work / f'{label}.ys'
    source.write_text(script, encoding='ascii')
    command([executable('yosys'), '-Q', '-T', '-s', source.name], work / f'{label}.log',
            cwd=work, timeout=60)


def simulate(work, contract, behavior, sources, bench, macro, period, ncycles, *, power_pins=False):
    libraries = ' -D USE_POWER_PINS' if power_pins else ''
    paths = (*sources, behavior, bench)
    if any(re.search(r'[\r\n"\\]', str(path)) for path in paths):
        raise ValueError('Unsupported Verilog source path')
    paths = ' '.join(f'"{path}"' for path in paths)
    yosys(work, 'simulate', f'read_verilog -noautowire{libraries} {paths}\n'
          f'hierarchy -check -top {BENCH}\nproc\nopt_clean\nmemory_map\ncheck -assert\n'
          f'write_json linked.json\nsim -clock clk -timescale 1ps -width {period} '
          f'-n {ncycles} -vcd trace.vcd\n')
    linked = json.loads((work / 'linked.json').read_text())
    master = contract.data['master']
    instances = list(macro_instances(linked, master))
    if instances != [macro]:
        raise InstanceMismatch(f'Replay expected one {master} at {macro}, got {instances}')
    return work / 'trace.vcd'


class TimingConstraintMismatch(AssertionError):
    pass


def check_io_constraints(setup, effective_sdc, contract):
    """Verify OpenSTA's setup diagnostics and resolved per-bit I/O delays."""
    supplies = {'VDD', 'VSS'}
    exceptions = {}
    lines = iter(setup.read_text().splitlines())
    for line in lines:
        if not line.strip():
            continue
        warning = re.fullmatch(
            r'Warning: There (?:is|are) (\d+) (input ports? missing set_input_delay|'
            r'output ports? missing set_output_delay|unconstrained endpoints?)\.', line)
        if warning is None:
            raise TimingConstraintMismatch(f'{setup.name}: {line}')
        count, category = warning.groups()
        names = [next(lines, '').strip() for _ in range(int(count))]
        unexpected = set(names) - supplies
        if unexpected:
            raise TimingConstraintMismatch(f'{setup.name}: {category}: {", ".join(sorted(unexpected))}')
        exceptions[category] = names

    ports = roles(contract)
    aw, dw = (ports[role]['width'] for role in ('word_address', 'read_data'))
    expected = {
        'set_input_delay': {'reset', 'request', 'write_enable'}
        | {f'address[{bit}]' for bit in range(aw)}
        | {f'write_data[{bit}]' for bit in range(dw)},
        'set_output_delay': {f'readback[{bit}]' for bit in range(dw)},
    }
    actual = {name: set() for name in expected}
    for line in effective_sdc.read_text().splitlines():
        name, _, arguments = line.strip().partition(' ')
        if name not in actual:
            continue
        # Without edge or min/max qualifiers, the constraint applies to
        # both transitions for setup and hold.
        delay = re.fullmatch(
            r'0(?:\.0+)? -clock \[get_clocks \{clk\}\] -add_delay \[get_ports \{([^}]+)\}\]',
            arguments)
        if delay is None or delay[1] in actual[name]:
            raise TimingConstraintMismatch(f'{effective_sdc.name}: unexpected constraint: {line}')
        actual[name].add(delay[1])
    for name, pins in expected.items():
        if actual[name] != pins:
            raise TimingConstraintMismatch(
                f'{effective_sdc.name}: {name} missing {sorted(pins - actual[name])}, '
                f'unexpected {sorted(actual[name] - pins)}')
    return dict(input_ports=sorted(actual['set_input_delay']), output_ports=sorted(actual['set_output_delay']),
                setup_exceptions=exceptions)


def time_corner(work, pdk, netlist, corner, sdc, contract, path_reports=()):
    loader = pdk / 'libs.tech/openroad/zpdk45_sram.tcl'
    script = work / f'timing-{corner}.tcl'
    setup = work / f'{script.stem}-setup.txt'
    effective_sdc = work / f'{script.stem}-effective.sdc'
    lines = [f'source {quote(loader)}', f'zpdk45::load_sram {corner}',
             f'read_verilog {quote(netlist)}', f'link_design {TOP}', f'read_sdc {quote(sdc)}',
             'unset_propagated_clock [get_clocks clk]', 'report_clock_properties [get_clocks clk]',
             f'check_setup -verbose > {setup.name}',
             f'write_sdc -no_timestamp -digits 9 {effective_sdc.name}', *path_reports]
    script.write_text('\n'.join(['if {[catch {', *lines, '} message]} {',
                                 '  puts stderr $message', '  exit 1', '}', '']), encoding='ascii')
    result = command([executable('sta'), '-exit', script.name], work / f'{script.stem}.log',
                     cwd=work, timeout=60)
    if re.search(r'^Error:', result.stdout + '\n' + result.stderr, re.M):
        raise AssertionError(f'OpenSTA error in {script.stem}.log')
    return check_io_constraints(setup, effective_sdc, contract)


def time_design(work, pdk, netlist, contract, instances):
    ports = roles(contract)

    def pin_list(roles_to_time):
        return ' '.join(f'{INSTANCE}/{pin}' for role in roles_to_time
                        for pin in contract.port_bits[ports[role]['name']])

    inputs = pin_list(('select', 'write_enable', 'word_address', 'write_data'))
    outputs = pin_list(('read_data',))
    launch = ' '.join(f'{name}/Q' for name in instances['flip_flops'])
    capture = ' '.join(f'{name}/D' for name in instances['capture_flops'])
    filters = {
        'register_to_macro': f'-from [get_pins {{{launch}}}] -to [get_pins {{{inputs}}}]',
        'macro_to_capture': f'-through [get_pins {{{outputs}}}] -to [get_pins {{{capture}}}]',
    }
    results, io_constraints = {}, {}
    for corner in ('tt', 'ss', 'ff'):
        reports = []
        destinations = {}
        for direction, path_filter in filters.items():
            for mode in ('min', 'max'):
                name = f'{direction}-{mode}'
                report = f'timing-{corner}-{name}.json'
                reports.append(f'report_checks {path_filter} -path_delay {mode} -group_path_count 20 '
                               f'-format json -digits 9 > {report}')
                reports.append(f'report_checks {path_filter} -path_delay {mode} -group_path_count 20 '
                               '-format full_clock_expanded -digits 6')
                destinations[name] = report
        io_constraints[corner] = time_corner(work, pdk, netlist, corner, SDC, contract, reports)
        results[corner] = {name: timing_paths(work / report, name, inputs, outputs, launch, capture, ports)
                           for name, report in destinations.items()}
    return dict(clock='ideal', slack_unit='ns', corners=results, io_constraints=io_constraints)


def missing_input_delay(work, pdk, netlist, contract):
    work.mkdir(parents=True, exist_ok=True)
    original = SDC.read_text()
    fault = original.replace('reset request write_enable', 'reset write_enable', 1)
    if fault == original:
        raise AssertionError('Cannot remove the request delay from the example SDC')
    sdc = work / SDC.name
    sdc.write_text(fault, encoding='ascii')
    try:
        time_corner(work, pdk, netlist, 'tt', sdc, contract)
    except TimingConstraintMismatch as exc:
        if str(exc) != 'timing-tt-setup.txt: input ports missing set_input_delay: request':
            raise
        return str(exc)
    raise AssertionError('Missing request delay escaped timing verification')


def timing_paths(report, name, inputs, outputs, launch, capture, ports):
    checks = json.loads(report.read_text())['checks']
    into_macro = name.startswith('register_to_macro')
    sources, endpoints = (launch, inputs) if into_macro else (outputs, capture)
    macro_clk = f'{INSTANCE}/{ports["clock"]["name"]}'
    result = []
    for check in checks:
        start, end = check['startpoint'], check['endpoint']
        launch_clock = check['source_clock_path'][-1]['pin']
        capture_clock = check['target_clock_path'][-1]['pin']
        macro_clock = capture_clock if into_macro else launch_clock
        if (start not in sources.split() or end not in endpoints.split() or macro_clock != macro_clk
                or check['type'] != 'check' or check['path_type'] != name.rsplit('-', 1)[1]
                or check['source_clock'] != 'clk' or check['target_clock'] != 'clk'):
            raise AssertionError(f'{report.name}: unexpected timing path {start} -> {end}')
        result.append(dict(startpoint=start, endpoint=end, launch_clock_pin=launch_clock,
                           capture_clock_pin=capture_clock, slack_ns=check['slack'] * 1e9))
    missing = set(endpoints.split()) - {check['endpoint'] for check in result}
    if not into_macro:
        missing |= set(sources.split()) - {check['startpoint'] for check in result}
    if missing:
        raise AssertionError(f'{report.name}: missing constrained pins {sorted(missing)}')
    return result


def installed_views(pdk, contract):
    macro = pdk / contract.data['library'] / 'verilog'
    master = contract.data['master']
    behavior = macro / f'{master}.v'
    stub = macro / f'{master}_blackbox.v'
    for view in (behavior, stub):
        if f'// SRAM contract SHA-256: {contract.sha256}\n' not in view.read_text():
            raise ValueError(f'{view.name}: installed SRAM contract identity differs')
    std = pdk / 'libs.ref/zpdk45_std'
    lib, = sorted((std / 'liberty').glob('zpdk45_std__tt_*__max.lib'))
    return behavior, stub, std / 'verilog/zpdk45_std.v', lib


def simulation_faults(work, contract, inputs, expected, period, macro, simulate_with):
    """Modify one connection or capture expression per independently simulated run."""
    controller = CONTROLLER.read_text()
    if any(controller.count(text) != 1 for text in (
            '  reg read_pending;', 'if (read_pending)', 'readback <= macro_read_data;',
            'request_q <= request;')):
        raise AssertionError('Cannot apply the simulation controls to this controller')
    inverted = controller.replace('readback <= macro_read_data;', "readback <= macro_read_data ^ 1'b1;")
    delayed = controller.replace(
        '  reg read_pending;', """  reg read_pending;
  reg delayed_pending;
  always @(posedge clk)
    delayed_pending <= reset ? 1'b0 : read_pending;""").replace('if (read_pending)', 'if (delayed_pending)')
    enabled_without_request = controller.replace('request_q <= request;', 'request_q <= request | write_enable;')

    ports = roles(contract)
    address = ports['word_address']['name']
    cs, we = (ports[role] for role in ('select', 'write_enable'))
    deselected_write = next(row for row in expected if row['operation'] == 'idle'
                            and row['pins_at_sample'][we['name']] == str(we['active']))
    readback = '/'.join((*DUT, 'readback'))
    known_capture = next(row for row in expected if row['captured_from_edge'] is not None
                         and 'x' not in row['readback_after_capture'])
    first_capture = next(row for row in expected if row['captured_from_edge'] is not None)
    a = next(row for row in expected if row['pins_at_sample'][address] in ('01', '10'))
    fault_runs = [
        ('crossed-address', render_top(contract, crossed_address=True), controller,
         (a['edge'], '/'.join((*DUT, *macro, address)) + '[1], ' +
          '/'.join((*DUT, *macro, address)) + '[0]', a['pins_at_sample'][address],
          a['pins_at_sample'][address][::-1])),
        ('inverted-readback', inputs, inverted,
         (known_capture['edge'], readback + '[0]', known_capture['readback_after_capture'],
          bits(int(known_capture['readback_after_capture'], 2) ^ 1, contract.data['bits_per_word']))),
        ('delayed-capture', inputs, delayed,
         (first_capture['edge'], ', '.join(f'{readback}[{i}]'
                                          for i in range(contract.data['bits_per_word'] - 1, -1, -1)),
          first_capture['readback_after_capture'], first_capture['readback_before_edge'])),
        ('write-without-request', inputs, enabled_without_request,
         (deselected_write['edge'], path_name((*DUT, *macro, cs['name'])),
          deselected_write['pins_at_sample'][cs['name']], str(cs['active']))),
    ]
    detected = {}
    for name, top_source, control_source, fault in fault_runs:
        fault_work = work / name
        fault_work.mkdir(parents=True, exist_ok=True)
        top_path, ctrl_path = fault_work / 'top.v', fault_work / 'controller.v'
        top_path.write_text(top_source, encoding='ascii')
        ctrl_path.write_text(control_source, encoding='ascii')
        wave = simulate_with(fault_work, (top_path, ctrl_path))
        if name == 'crossed-address':
            observed = rising_samples(wave, 'clk', ('readback',))
            if observed != [(row['readback_after_capture'],) for row in expected]:
                raise AssertionError('Crossed address control must preserve the external readback history')
        detected[name] = require_fault(wave, contract, expected, period, macro, fault)
    return detected


def require_fault(wave, contract, expected, period, macro, fault):
    try:
        score_trace(read_vcd(wave), contract, expected, period, (*DUT, *macro))
    except TraceMismatch as exc:
        actual = exc.edge, exc.pin, exc.expected, exc.observed
        if actual != fault:
            raise AssertionError(f'{wave.parent.name}: expected {fault}, got {exc}') from exc
        return str(exc)
    raise AssertionError(f'{wave.parent.name}: fault escaped simulation')


def corrupt_traces(work, nominal, contract, expected, period, macro):
    # Remove the final read capture and the terminal time marker.
    final_capture = max(row['edge'] for row in expected if row['captured_from_edge'] is not None)
    shortened = work / 'truncated.vcd'
    write_vcd(shortened, nominal.header, {tick: value for tick, value in nominal.events.items()
                                          if tick < final_capture * period})
    try:
        score_trace(read_vcd(shortened), contract, expected, period, (*DUT, *macro))
    except AssertionError as exc:
        if not str(exc).startswith('Incomplete trace:'):
            raise
        truncated = str(exc)
    else:
        raise AssertionError('Truncated trace passed')

    row = next(row for row in expected if row['captured_from_edge'] is not None
               and 'x' not in row['readback_after_capture'])
    wanted = row['readback_after_capture']
    injected = wanted[:-1] + 'x'
    output = nominal.signals[(*DUT, 'readback')]
    tick = row['edge'] * period
    events = nominal.events.copy()
    events[tick] = {**events[tick], output.code: injected}
    corrupted = work / 'unknown-readback.vcd'
    write_vcd(corrupted, nominal.header, events)
    diagnostic = require_fault(corrupted, contract, expected, period, macro,
                               (row['edge'], f'{output.path}[0]', wanted, injected))
    return {'truncated-trace': truncated, 'unknown-readback': diagnostic}


def replay(work, contract, behavior, sources, bench, macro, period, expected, windows, *, power_pins=False):
    wave = simulate(work, contract, behavior, sources, bench, macro, period, len(expected),
                    power_pins=power_pins)
    trace = read_vcd(wave)
    scope = (*DUT, *macro)
    rows = score_trace(trace, contract, expected, period, scope)
    counts = operation_counts(rows)
    if counts != operation_counts(expected):
        raise AssertionError('Observed operation counts differ from the scoreboard')
    activity = {name: export_window(trace, rows, period, window, work / f'{name}.vcd', scope)
                for name, window in windows.items()}
    idle, active = activity['idle'], activity['active']
    if (idle['operations'] != dict(idle=idle['clock_cycles'], read=0, write=0)
            or not active['operations']['read'] or not active['operations']['write']
            or idle['duration_ticks'] != active['duration_ticks']):
        raise AssertionError('Idle and active windows lack the required clock and operation counts')
    summary = dict(operations=counts, history=rows, activity=activity)
    write_json(work / 'observations.json', summary)
    return summary, trace


def instance_path(path):
    if path is None:
        return (INSTANCE,)
    data = json.loads(path.read_text())
    macro = data.get('macro') if isinstance(data, dict) else None
    if (not isinstance(macro, list) or not macro or set(data) != {'macro'}
            or any(not isinstance(part, str) or not part or re.search(r'\s', part) for part in macro)):
        raise ValueError('Instance map needs a nonempty "macro" list of instance names relative to the core')
    return tuple(macro)


def run(pdk, out, *, netlist=None, macro=(INSTANCE,), power_pins=False):
    contract = load_contract()
    read_latency(contract)
    cycles, windows = stimulus(contract)
    period = clock_period_ps()
    expected = expected_history(contract, cycles)
    behavior, stub, std, liberty = installed_views(pdk, contract)
    out.mkdir(parents=True, exist_ok=True)
    bench = out / 'stimulus.v'
    bench.write_text(bench_source(contract, cycles), encoding='ascii')
    write_json(out / 'stimulus.json', dict(period_ps=period, cycles=[asdict(cycle) for cycle in cycles],
                                         windows={name: asdict(window) for name, window in windows.items()}))
    result = dict(contract_sha256=contract.sha256, macro_master=contract.data['master'],
                  macro_instance=list(macro), read_latency_edges=read_latency(contract))
    if netlist is not None:
        routed, _ = replay(out / 'routed', contract, behavior, (netlist, std), bench, macro,
                           period, expected, windows, power_pins=power_pins)
        return dict(result, operations={'routed': routed['operations']})

    top = out / 'top.v'
    top_source = render_top(contract)
    top.write_text(top_source, encoding='ascii')

    def map_design(work, model):
        yosys(work, 'synthesize', synthesis(TOP, (top, CONTROLLER, model), liberty))
        data = json.loads((work / 'synth.json').read_text())
        return mapped_instances(data, contract)

    mapped_path = out / 'mapped'
    instances = map_design(mapped_path, stub)
    mapped_netlist = mapped_path / 'synth.v'
    rtl, nominal = replay(out / 'rtl', contract, behavior, (top, CONTROLLER), bench, macro,
                          period, expected, windows)
    mapped, _ = replay(mapped_path, contract, behavior, (mapped_netlist, std), bench, macro,
                       period, expected, windows)
    if rtl['history'] != mapped['history']:
        raise AssertionError('RTL and mapped pin/readback histories differ')

    def simulate_with(work, sources):
        return simulate(work, contract, behavior, sources, bench, macro, period, len(cycles))

    diagnostics = simulation_faults(out, contract, top_source, expected, period, macro, simulate_with)
    diagnostics.update(corrupt_traces(out, nominal, contract, expected, period, macro))
    master = contract.data['master']
    try:
        map_design(out / 'storage-instead-of-macro', behavior)
    except InstanceMismatch as exc:
        if str(exc) != f'Post-map {master} instance count: expected 1, got 0':
            raise
        diagnostics['storage-instead-of-macro'] = str(exc)
    else:
        raise AssertionError('Synthesizable storage escaped the instance count')
    # Faults use separate files. Replay the original sources again after them.
    restored_wave = simulate_with(out / 'restored', (top, CONTROLLER))
    restored = score_trace(read_vcd(restored_wave), contract, expected, period, (*DUT, *macro))
    if restored != rtl['history']:
        raise AssertionError('Restored design differs from the original replay')

    diagnostics['missing-input-delay'] = missing_input_delay(
        out / 'missing-input-delay', pdk, mapped_netlist, contract)
    timing = time_design(mapped_path, pdk, mapped_netlist, contract, instances)
    return dict(result, mapped_instances=instances, timing=timing, fault_diagnostics=diagnostics,
                operations={'rtl': rtl['operations'], 'mapped': mapped['operations']})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--netlist', type=Path, help='Replay an alternate core netlist')
    parser.add_argument('--instance-map', type=Path, help='JSON hierarchy of the macro under the core')
    parser.add_argument('--power-pins', action='store_true',
                        help='Enable explicit standard-cell supplies for alternate replay')
    args = parser.parse_args()
    if args.netlist is None and (args.instance_map is not None or args.power_pins):
        parser.error('--instance-map and --power-pins require --netlist')
    out = args.out.resolve()
    if not out.is_relative_to(ROOT / 'build'):
        parser.error('--out must be inside build/')
    out.mkdir(parents=True, exist_ok=True)
    result_path = out / 'result.json'
    result_path.unlink(missing_ok=True)
    result = run(args.pdk.resolve(), out, netlist=args.netlist.resolve() if args.netlist else None,
                 macro=instance_path(args.instance_map), power_pins=args.power_pins)
    write_json(result_path, dict(status='pass', **result))
    print(f'SRAM controller: pass ({result_path.relative_to(ROOT)})')


if __name__ == '__main__':
    main()
