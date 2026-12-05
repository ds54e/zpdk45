#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Time public-port accesses on the qualified routed SRAM and exercise its STA interface."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import math
from pathlib import Path
import re
import resource
from statistics import mean
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, command, main, write_json
from checks.mixed.execution import timed_command
from env.lock import DEFAULT_LOCK, load_lock
from generators.digital.liberty.bench import bisect_constraint
from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.timing.pieces import make_piece, piece_key, qualified_inputs, verify_piece
from generators.sram.timing.stimulus import (
    Constraint, Point, Stimulus, UnsettledOutput, Waveform, capture_evidence, endpoint_bits,
    READBACK_OPEN_PS, SETTLED_HIGH, SETTLED_LOW, observed_pins, ports_by_role, readback_windows, spice_deck, word_bits,
    readback_bounds, table_read_timing, validate_evidence, validate_readback,
)

MODEL_FILES = {'tt': 'zpdk45_mc.lib', 'ss': 'zpdk45_corner.lib', 'ff': 'zpdk45_corner.lib'}
# Resolve the public ramps at 1 ps, half the routed functional bench step.
# The independent SPICE measurements use a ten times finer step.
NOMINAL = Point(max_step_ps=1.)
FULL_SEARCH_PS = (-64., 64.)
# Repeat the fail/pass endpoints of the measured low-bit rising write at TT.
REGISTERED_BOUNDS_PS = {'setup': (18., 19.), 'hold': (-11., -10.)}
TOOL_HANG_GUARD_S = 60
# A primary write setup deck was still running at 35 s in the loaded full run.
PRIMARY_HANG_GUARD_S = 300
# Independent decks took 58.55 s standalone and up to 78 s in the two-process
# pilot. Allow at least three times the estimate at a four- to fivefold slowdown.
INDEPENDENT_HANG_GUARD_S = 1200
EXTENDED_HANG_GUARD_S = 1200


def refused_read(contract, plan, wave, error):
    """Preserve both consecutive reads, including crossings after the deadline."""
    period = plan.point.period_ps
    clock, *pins = observed_pins(contract, plan)
    windows = readback_windows(plan)
    result = dict(passed=False, refused=str(error), windows={})
    if isinstance(error, UnsettledOutput):
        result.update(error.observation)
    for cycle, label, word in ((5, 'readback', plan.after), (6, 'neighbor_readback', plan.neighbor_data)):
        center, _ = wave.edge(clock, True, (cycle - .25) * period, (cycle + .25) * period)
        start, end = windows[label]
        observations = {}
        for pin, bit in word_bits(pins, word).items():
            rail = SETTLED_HIGH if bit else SETTLED_LOW
            samples = wave.window(pin, start, end)
            record = dict(threshold_vdd=rail, opening_vdd=samples[0][1], bounds_vdd=wave.bounds(pin, start, end))
            try:
                record['crossing_ps'] = wave.crossing(pin, rail, bool(bit), center, end) - center
            except ValueError as exc:
                record['crossing_error'] = str(exc)
            observations[pin] = record
        result['windows'][label] = observations
    return result


def native(tool, argv, directory, log):
    mode = 'version' if argv in (('--version',), ('-version',)) else 'pilot-sta'
    return timed_command([executable(tool), *argv], directory/log,
                         mode=mode, cwd=directory, timeout=TOOL_HANG_GUARD_S)


def ngspice(directory, name, *, extended=False):
    from checks.mixed.check import simulate

    path = directory / 'spice.log'
    independent = name == 'independent.cir'
    timeout = INDEPENDENT_HANG_GUARD_S if independent else PRIMARY_HANG_GUARD_S
    kind = 'independent' if independent else 'primary'
    mode = f'pilot-{kind}'
    if extended:
        timeout = EXTENDED_HANG_GUARD_S
        mode = f'pilot-extended-{kind}'
    simulate([executable('ngspice'), '-n', '-b', name], directory, path, mode=mode, timeout=timeout)
    log = path.read_text()
    assert not re.search(r'(?im)^\s*(?:error|fatal|doAnalyses\b|run simulation\(s\) aborted)', log), (
        f'Failed ngspice transient in {directory.name}')
    return log


class TransientRuns:
    """Account for each launch, including repeats of the same prepared deck."""

    def __init__(self, *, extended=False):
        self.seconds_by_type = defaultdict(list)
        self._attempts = Counter()
        self.extended = extended

    @property
    def retries(self):
        return self._attempts.total() - len(self._attempts)

    @property
    def retries_by_type(self):
        totals = Counter()
        for (kind, _), count in self._attempts.items():
            totals[kind] += count - 1
        return dict(totals)

    def run(self, kind, directory, name):
        self._attempts[kind, directory / name] += 1
        start = time.perf_counter()
        try:
            return ngspice(directory, name, extended=self.extended)
        finally:
            self.seconds_by_type[kind].append(time.perf_counter() - start)


def independent(work, contract, stimulus, evidence, transients):
    """Rebuild the selected vector sequence and measure it with SPICE .meas."""
    # Independently describe the six public operations on row 0 and its neighbor.
    roles = ports_by_role(contract)
    pins = {name: role['name'] for name, role in roles.items()}
    a1, a0 = contract.port_bits[pins['word_address']]
    d1, d0 = contract.port_bits[pins['write_data']]
    q1, q0 = contract.port_bits[pins['read_data']]
    clock = pins['clock']
    trial = stimulus.constraint
    events = {clock: [(n * 1000, 1) for n in range(1, 7)] + [(n * 1000 + 500, 0) for n in range(1, 7)],
              pins['select']: [(750, 1)], pins['write_enable']: [(750, 1), (2750, 0), (3750, 1), (4750, 0)],
              a1: [], a0: [(750, 1), (1750, 0), (5750, 1)]}
    if trial is None:
        assert (stimulus.before, stimulus.after, stimulus.neighbor_data) == (2, 1, 2)
        events[d1] = [(750, 1), (2750, 0), (4750, 1), (5750, 0)]
        events[d0] = [(2750, 1), (4750, 0), (5750, 1)]
    else:
        assert (stimulus.before, stimulus.after, stimulus.neighbor_data, trial.pin) == (2, 3, 1, d0)
        events[a0] += [(2750, 1), (3750, 0)]
        events[d1] = [(1750, 1), (5750, 0)]
        events[d0] = [(750, 1), (1750, 0)]
        if trial.kind == 'setup':
            events[d0] += [(4000 - trial.offset_ps, 1), (4750, 0)]
        else:
            events[d0] += [(2750, 1), (4000 + trial.offset_ps, 0)]
    assert stimulus.point == replace(NOMINAL, max_step_ps=.1) and (stimulus.address, stimulus.neighbor) == (0, 1)
    nodes = {pin: '0' if pin == pins['primary_ground'] else f'node{i}'
             for i, pin in enumerate(contract.terminals)}
    ordered = list(nodes.values())
    rows = ['Independent SRAM sample', '.include "circuit.cdl"', f'.lib "{MODEL_FILES["tt"]}" tt', '.temp 27',
            f'Vpower {nodes[pins["primary_power"]]} 0 1',
            f'Xm {" ".join(ordered)} {contract.data["master"]}', '.tran .1p 7000p 0 .1p']
    rows.append('.save ' + ' '.join(f'v({nodes[pin]})' for pin in (clock, d0, q0, q1)))
    for i, (pin, edges) in enumerate(events.items()):
        rows.append(f'V{i} {nodes[pin]} 0 PWL(0 0')
        level = 0
        for center, next_level in sorted(edges):
            rows.append(f'+ {center - 50 / 3:.12f}p {level} {center + 50 / 3:.12f}p {next_level}')
            level = next_level
        rows.append(f'+ 7000p {level})')
    for i, pin in enumerate((q0, q1)):
        pin = nodes[pin]
        rows.append(f'C{i} {pin} 0 2f')
        # The thresholds apply throughout each observation interval, including
        # the intervening write. Measure extrema directly in the simulator.
        for index, (start, end) in enumerate(readback_windows(stimulus).values()):
            for operation in ('min', 'max'):
                rows.append(f'.meas tran w{index}_{operation}{i} {operation} v({pin}) '
                            f'FROM={start:.12f}p TO={end:.12f}p')
        if trial is None:
            direction, start, stop = ('rise', .2, .8) if i == 0 else ('fall', .8, .2)
            rows += [f'.meas tran delay{i} TRIG v({nodes[clock]}) VAL=.5 RISE=1 TD=4750p '
                     f'TARG v({pin}) VAL=.5 {direction}=1 TD=5000p',
                     f'.meas tran slew{i} TRIG v({pin}) VAL={start} {direction}=1 TD=5000p '
                     f'TARG v({pin}) VAL={stop} {direction}=1 TD=5000p',
                     f'.meas tran rail{i} TRIG v({nodes[clock]}) VAL=.5 RISE=1 TD=4750p '
                     f'TARG v({pin}) VAL={SETTLED_HIGH if i == 0 else SETTLED_LOW} {direction}=1 TD=5000p',
                     f'.meas tran adjacent{i} TRIG v({nodes[clock]}) VAL=.5 RISE=1 TD=5750p '
                     f'TARG v({pin}) VAL={SETTLED_LOW if i == 0 else SETTLED_HIGH} {"fall" if i == 0 else "rise"}=1 TD=6000p']
    if trial:
        direction = 'rise' if trial.kind == 'setup' else 'fall'
        rows += [f'.meas tran clock_cross WHEN v({nodes[clock]})=.5 RISE=1 TD=3750p',
                 f'.meas tran data_cross WHEN v({nodes[d0]})=.5 {direction}=1 TD=3750p']
    (work / 'independent.cir').write_text('\n'.join([*rows, '.end', '']), encoding='ascii')
    log = transients.run('independent', work, 'independent.cir')
    values = {key: float(value) for key, value in re.findall(r'(?m)^(\w+)\s+=\s+([-+\d.eE]+)', log)}

    readback = {}
    words = []
    for index, label in enumerate(('pre_read_and_write_hold', 'readback', 'neighbor_readback')):
        readback[label] = {}
        word = 0
        for i, pin in enumerate((q0, q1)):
            low, high = (values[f'w{index}_{op}{i}'] for op in ('min', 'max'))
            assert math.isfinite(low) and math.isfinite(high) and low <= high
            assert high <= SETTLED_LOW or low >= SETTLED_HIGH, f'Independent {label}: unsettled {pin}'
            readback[label][pin] = [low, high]
            word |= int(low >= SETTLED_HIGH) << i
        words.append(word)
    previous, actual, adjacent = words
    assert previous == (stimulus.neighbor_data if trial else 2) and adjacent == stimulus.neighbor_data
    if trial:
        assert actual in (2, 3)
        signed_offset = values['clock_cross'] - values['data_cross']
        offset = (signed_offset if trial.kind == 'setup' else -signed_offset) * 1e12
        assert abs(offset - evidence['offset_ps']) < .05, 'Independent write offset differs'
        return actual == 3, dict(readback=readback, offset_ps=offset)
    assert actual == 1
    timing = {}
    for i, pin in enumerate((q0, q1)):
        timing[pin] = {'edge': 'rise' if i == 0 else 'fall'}
        for quantity, name in [('delay_ps', 'delay'), ('transition_ps', 'slew'),
                               ('rail_crossing_ps', 'rail'), ('neighbor_rail_crossing_ps', 'adjacent')]:
            timing[pin][quantity] = values[f'{name}{i}'] * 1e12
            # Independent time-step and interpolation comparison, project value.
            assert abs(evidence['timing'][pin][quantity] - timing[pin][quantity]) < .5, (
                f'Independent {pin} {quantity} differs')
    return True, dict(readback=readback, timing=timing)


def liberty_fixture(contract, *, omit_read_pin=None):
    """Emit synthetic Liberty groups for the interfaces exercised by OpenSTA."""
    data, timing = contract.data, contract.data['timing']
    roles = ports_by_role(contract)
    clock = timing['related_pin']
    read = next(mode['when'] for mode in data['modes'] if mode['name'] == 'read')
    write = next(mode['when'] for mode in data['modes'] if mode['name'] == 'write')
    address, write_data = (roles[role] for role in ('word_address', 'write_data'))
    input_checks = {pin for check in timing['input_checks'] if 'write' in check.get('modes', ())
                    for pin in endpoint_bits(contract, check['pin'])}
    output_arcs = {pin: arc for arc in timing['propagation'] for pin in endpoint_bits(contract, arc['to'])}
    rows = ['/* Synthetic SRAM syntax fixture. Values are project values. */',
            'library (sram_fixture) {', '  delay_model : table_lookup;', '  time_unit : "1ns";',
            '  capacitive_load_unit (1, pf);', '  voltage_unit : "1V";']
    for edge in ('rise', 'fall'):
        for attr, level in [('input_threshold', 50), ('output_threshold', 50),
                            ('slew_lower_threshold', 20), ('slew_upper_threshold', 80)]:
            rows.append(f'  {attr}_pct_{edge} : {level};')
    widths = sorted({p['width'] for p in data['ports_in_order'] if p['width'] > 1})
    for width in widths:
        rows += [f'  type (bus_{width}) {{ base_type : array; data_type : bit; bit_width : {width}; '
                 f'bit_from : {width - 1}; bit_to : 0; downto : true; }}']
    rows += [f'  cell ({data["master"]}) {{ area : 1;',
             f'    memory () {{ type : ram; address_width : {address["width"]}; '
             f'word_width : {data["bits_per_word"]}; }}']
    for role in ('primary_power', 'primary_ground'):
        pin = roles[role]['name']
        rows.append(f'    pg_pin ({pin}) {{ pg_type : {role}; voltage_name : "{pin}"; }}')
    for port in data['ports_in_order']:
        if port['direction'] == 'inout':
            continue
        name, direction = port['name'], port['direction']
        common = f'direction : {direction};'
        if port['role'] == 'read_data':
            common += f' max_capacitance : {port["max_capacitance_ff"] / 1000:g};'
        bus = port['width'] > 1
        if bus:
            rows.append(f'    bus ({name}) {{ bus_type : bus_{port["width"]}; {common}')
            if direction == 'output':
                rows.append(f'      memory_read () {{ address : {address["name"]}; }}')
            elif name == write_data['name']:
                rows.append(f'      memory_write () {{ address : {address["name"]}; clocked_on : "{clock}"; }}')
        for pin in contract.port_bits[name]:
            rows.append(f'      pin ("{pin}") {{ {common}')
            if pin == clock:
                rows.append('        clock : true;')
            if pin in output_arcs and pin != omit_read_pin:
                arc = output_arcs[pin]
                rows += [f'        timing () {{ related_pin : "{clock}"; timing_type : {arc["type"]};',
                         f'          timing_sense : non_unate; when : "{read}";']
                rows.extend(f'          {table} (scalar) {{ values ("0.06"); }}' for table in arc['tables'])
                rows.append('        }')
            if pin in input_checks and name == write_data['name']:
                for kind in timing['input_check_types']:
                    rows += [f'        timing () {{ related_pin : "{clock}"; timing_type : {kind}; when : "{write}";']
                    rows.extend(f'          {edge}_constraint (scalar) {{ values ("0.04"); }}'
                                for edge in timing['input_transitions'])
                    rows.append('        }')
            rows.append('      }')
        if bus:
            rows.append('    }')
    return '\n'.join([*rows, '  }', '}', ''])


def sta_top(contract):
    ports = [port for port in contract.data['ports_in_order'] if port['direction'] == 'input']
    names = ports_by_role(contract)
    clock = names['clock']['name']
    output = names['read_data']['name']
    terminals = [port['name'] for port in ports]
    width = names['read_data']['width']
    connections = [f'.{pin}({pin})' for pin in terminals]
    connections.append(f'.{output}(read_data)')
    lines = [f'module pilot_sta({", ".join(terminals)}, q);']
    for port in ports:
        vector = f'[{port["width"] - 1}:0] ' if port['width'] > 1 else ''
        lines.append(f'  input {vector}{port["name"]};')
    lines += [f'  output [{width - 1}:0] q;', f'  wire [{width - 1}:0] read_data;',
              f'  {contract.data["master"]} mem({", ".join(connections)});']
    lines.extend(f'  DFF_X1 capture{i}(.CLK({clock}), .D(read_data[{i}]), .Q(q[{i}]));' for i in range(width))
    return '\n'.join([*lines, 'endmodule', ''])


def verify_sta(work, contract):
    from generators.digital.flow.scripts import read_liberty

    roles = ports_by_role(contract)
    clock, select, enable, write_data, output = (roles[role]['name'] for role in
        ('clock', 'select', 'write_enable', 'write_data', 'read_data'))
    output_pins = tuple(reversed(contract.port_bits[output]))
    data_pin = contract.port_bits[write_data][-1]
    _, _, corner = corner_conditions('tt')
    # Use matching shipped TT standard-cell views for the receiving flops.
    for mode in ('min', 'max'):
        library = ROOT / 'liberty' / f'zpdk45_std__{corner}__{mode}.lib'
        (work / f'standard-{mode}.lib').write_bytes(library.read_bytes())
    (work / 'macro.lib').write_text(liberty_fixture(contract), encoding='ascii')
    (work / 'missing-arc.lib').write_text(liberty_fixture(contract, omit_read_pin=output_pins[0]), encoding='ascii')
    (work / 'top.v').write_text(sta_top(contract), encoding='ascii')

    def run_sta(label, lib, cs, we):
        loading = read_liberty(work / lib)
        rows = ['read_liberty -min standard-min.lib', 'read_liberty -max standard-max.lib',
                loading.rstrip(), 'read_verilog top.v', 'link_design pilot_sta',
                f'create_clock -name clk -period 1.0 [get_ports {clock}]',
                f'set_input_delay -clock clk 0.1 [get_ports {{{data_pin}}}]',
                f'set_case_analysis {cs} [get_ports {select}]',
                f'set_case_analysis {we} [get_ports {enable}]']
        for i, pin in enumerate(output_pins):
            rows += [f'puts "BEGIN read{i}"', f'report_checks -through [get_pins {{mem/{pin}}}] '
                     f'-to [get_pins capture{i}/D] -path_delay max', 'puts END']
        for kind, path_delay in [('setup', 'max'), ('hold', 'min')]:
            rows += [f'puts "BEGIN {kind}"', f'report_checks -from [get_ports {{{data_pin}}}] '
                     f'-to [get_pins {{mem/{data_pin}}}] -path_delay {path_delay}', 'puts END']
        rows.append('puts PILOT_STA_DONE')
        script = f'{label}.tcl'
        (work / script).write_text('\n'.join(rows) + '\n', encoding='ascii')
        # The pinned launcher already supplies -no_init.
        result = native('sta', ('-no_splash', '-threads', '1', '-exit', script), work, f'{label}.log')
        log = result.stdout + result.stderr
        assert 'PILOT_STA_DONE' in log and not re.search(r'(?im)^\s*(?:error|warning)', log), (
            f'OpenSTA fixture {label} did not complete cleanly')
        return dict(re.findall(r'(?ms)^BEGIN (\w+)\n(.*?)^END$', result.stdout))

    read_mode = roles['select']['active'], 1 - roles['write_enable']['active']
    write_mode = read_mode[0], 1 - read_mode[1]
    read = run_sta('read', 'macro.lib', *read_mode)
    write = run_sta('write', 'macro.lib', *write_mode)
    missing = run_sta('missing-arc', 'missing-arc.lib', *read_mode)
    for i, pin in enumerate(output_pins):
        label = f'read{i}'
        assert (f'Startpoint: mem' in read[label] and f'Endpoint: capture{i}' in read[label]
                and f'mem/{pin}' in read[label] and 'clocked by clk' in read[label]), (
            f'OpenSTA did not time {pin} into capture{i}')
        assert 'No paths found.' in write[label], f'OpenSTA enabled the read arc for {pin} during write'
        if i == 0:
            assert 'No paths found.' in missing[label], f'OpenSTA accepted the missing arc for {pin}'
        else:
            assert f'Endpoint: capture{i}' in missing[label], f'The control also removed timing on {pin}'
    for kind in ('setup', 'hold'):
        assert f'Startpoint: {data_pin}' in write[kind] and 'Endpoint: mem' in write[kind]
        assert f'{kind} time' in write[kind] and 'No paths found.' in read[kind], (
            f'OpenSTA did not apply the write-only {kind} check on {data_pin}')
    return {'sta_cases': 3, 'sta_read_paths': len(output_pins), 'sta_write_checks': 2}


def forecast_hours(counts, seconds_per_run, serial_seconds, processes):
    """Forecast elapsed hours for an explicitly counted workload."""
    parallel = sum(count * seconds_per_run[kind] for kind, count in counts.items())
    return (parallel / processes + serial_seconds) / 3600


def sweep_workload(contract, grid, probes_per_search):
    """Count the transients for a proposed release sweep."""
    data = contract.data
    timing = data['timing']
    states = data['words'] * 2  # each row with the adjacent word equal or complementary
    corners = len(CORNERS)
    slews, loads = len(grid.slews_ps), len(grid.loads_ff)
    read_cases = corners * states * len(timing['input_transitions'])
    # One read measures both DOUT bits. Use the slow-run rate on the last
    # row or column of the grid, and the nominal-run rate elsewhere.
    slow_points = slews + loads - 1
    counts = dict(nominal_read=read_cases * (slews * loads - slow_points),
                  slow_read=read_cases * slow_points)

    roles = ports_by_role(contract)
    # A in each enabled mode, DIN in write, WE when selected, CS with
    # each WE level. Resolve the scalar members and mode counts from the contract.
    pin_modes = 0
    for check in timing['input_checks']:
        mode_count = len(check['modes']) if 'modes' in check else (
            2 if check['pin'] == roles['select']['name'] else 1)
        pin_modes += len(endpoint_bits(contract, check['pin'])) * mode_count
    searches = corners * states * pin_modes * len(timing['input_transitions']) * slews**2
    for kind in ('setup', 'hold'):
        counts['write_' + kind] = math.ceil(searches * probes_per_search[kind])

    # Clock high, low and period across RR, RW, WR and WW at the largest load.
    limits = corners * states * len(timing['clock_limits']) * 4 * slews
    counts['clock_trial'] = math.ceil(limits * max(probes_per_search.values()))
    # Measure operation energy in the access decks. Budget separate capacitance
    # transients per scalar input/slew/direction and four standby patterns per corner.
    pins = sum(port['width'] for port in data['ports_in_order'] if port['direction'] == 'input')
    counts['capacitance_or_leakage'] = corners * (pins * slews * 2 + 4)
    # One on-grid and one between-grid replay set per corner: read and both
    # endpoints of a setup and hold bracket. Use the pilot's observed retry rate (zero).
    counts['independent'] = corners * 2 * 5
    return counts


def forecast_memory(driver, producer, child, simulator):
    """Budget the serial qualification and the concurrent simulators in KiB."""
    # Qualification waits for one native command at a time. Summing their
    # high-water marks conservatively allows the parent and child to overlap.
    qualification = driver + producer + child
    parallel = {n: driver + n * simulator for n in (2, 4)}
    return dict(qualification_budget_kib=qualification, simulation_budget_kib=parallel,
                peak_budget_kib={n: max(qualification, rss) for n, rss in parallel.items()})


def sweep_forecast(contract, grid, durations, brackets, fixed_seconds, serial_per_run, *, full_search=True):
    probes = {kind: mean(b['simulator_runs'] for b in brackets if b['constraint'] == kind)
              for kind in ('setup', 'hold')}
    if not full_search:
        # Two endpoints plus seven bisections over 128 ps to reach 1 ps.
        lower, upper = FULL_SEARCH_PS
        probes = dict.fromkeys(probes, 2 + math.ceil(math.log2(upper - lower)))
    counts = sweep_workload(contract, grid, probes)
    serial = fixed_seconds + sum(counts.values()) * serial_per_run
    rates = {kind: durations[kind] for kind in counts if kind in durations}
    rates['clock_trial'] = durations['write_setup'] + durations['write_hold']
    rates['capacitance_or_leakage'] = durations['nominal_read']
    estimates = {}
    for label, summarize in (('low', min), ('mean', mean), ('high', max)):
        seconds = {kind: summarize(times) for kind, times in rates.items()}
        estimates[label] = {processes: forecast_hours(counts, seconds, serial, processes)
                            for processes in (2, 4)}
    by_kind = {kind: dict(transients=count, hours={processes: count * mean(rates[kind]) / processes / 3600
                                                  for processes in (2, 4)})
               for kind, count in counts.items()}
    return dict(counts=counts, by_kind=by_kind, probes_per_search=probes, retry_allowance=0,
                fixed_seconds=fixed_seconds, serial_seconds_per_run=serial_per_run,
                projected_serial_seconds=serial, hours=estimates,
                assumptions='Read rates use observed TT/SS/FF launches, including additional nominal TT histories. '
                'The full sweep retains all seven load columns including those beyond maximum capacitance. '
                'Full 128 ps searches resolve 1 ps brackets. TT write and replay rates apply to all corners, '
                'four rows and two neighbor histories. '
                'Clock trials use write-trial runtimes. Input capacitance and standby use read runtimes. '
                'Access decks also measure energy. Each corner has on-grid and between-grid replays. '
                'The range uses observed durations. The history set and process budget require approval.')


def load_corner_inputs(core, contract, measurements, model_dir, *, grid, tool):
    models = {name: (model_dir / name).read_bytes() for name in set(MODEL_FILES.values())}
    inputs = qualified_inputs(core, contract, measurements, required_corners=CORNERS,
                              model=models[MODEL_FILES['tt']],
                              grid=json.dumps(asdict(grid), sort_keys=True).encode('ascii'), tool=tool)
    return {corner: replace(inputs, model=models[MODEL_FILES[corner]]) for corner in CORNERS}


def run_corner_reads(contract, corner_inputs, primary_wave, save_piece):
    grid = GRIDS['pilot']
    slow = replace(NOMINAL, clock_slew_ps=grid.slews_ps[-1], data_slew_ps=grid.slews_ps[-1],
                   load_ff=ports_by_role(contract)['read_data']['max_capacitance_ff'])
    points = {'nominal_read': NOMINAL, 'slow_read': slow}
    corner_reads = {}
    # Each pair uses the same opposite words on rows 3 and 2 at consecutive
    # rising clock edges. Compare the interior and extreme point at each PVT.
    for corner in CORNERS:
        results = {}
        for kind, point in points.items():
            plan = Stimulus(replace(point, corner=corner), 3, 2, 1, 2, 1)
            target, deck, wave = primary_wave(kind, plan)
            write_json(target / 'stimulus.json', asdict(plan))
            try:
                evidence = capture_evidence(contract, plan, wave)
                validate_evidence(contract, plan, evidence)
            except ValueError as exc:
                record = refused_read(contract, plan, wave, exc)
                record['key'] = piece_key(contract, plan, corner_inputs[corner], deck)
            else:
                piece = save_piece(target, plan, deck, evidence)
                record = dict(passed=True, piece=piece['id'], timing=evidence['timing'],
                              readback=evidence['readback'])
                latest = max(row[key] for row in record['timing'].values()
                             for key in ('rail_crossing_ps', 'neighbor_rail_crossing_ps'))
                record['margin_ps'] = READBACK_OPEN_PS - latest
            record.update(stimulus=asdict(plan), window_open_ps=READBACK_OPEN_PS, directory=target.name)
            write_json(target / 'read-result.json', record)
            results[kind] = record
        corner_reads[corner] = results

    for corner in ('tt', 'ss', 'ff'):
        pair = corner_reads.get(corner, {})
        assert set(pair) == {'nominal_read', 'slow_read'}, f'{corner}: missing required read point'
        for kind, record in pair.items():
            assert record['stimulus']['point'] == asdict(replace(points[kind], corner=corner)), (
                f'{corner} {kind}: wrong read point')
    errors = [f'{corner} {kind}: {record["refused"]}' for corner, pair in corner_reads.items()
              for kind, record in pair.items() if not record['passed']]
    return corner_reads, errors, {'failed_corner_reads': len(errors)}


def write_searches(contract, heavy):
    """Select the registered bracket repeats or all the full-range searches."""
    pin_data = ports_by_role(contract)['write_data']['name']
    data_pins = tuple(reversed(contract.port_bits[pin_data]))
    for check_type in contract.data['timing']['input_check_types']:
        kind = check_type.removesuffix('_' + contract.data['sample']['edge'])
        for bit, pin in enumerate(data_pins):
            for before in (2, 3) if bit == 0 else (1, 3):
                selected_replay = (bit, before) == (0, 2)
                if not heavy and not selected_replay:
                    continue
                after = before ^ (1 << bit)
                original = Stimulus(NOMINAL, 0, 1, before, after, 1 if bit == 0 else 0)
                bounds = FULL_SEARCH_PS if heavy else REGISTERED_BOUNDS_PS[kind]
                yield kind, pin, original, bounds, selected_replay


def run(work, *, heavy=False):
    start = time.perf_counter()
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    contract = load_contract()
    grid = GRIDS['pilot']
    lock = {item['name']: item for item in load_lock()}
    spice_version = native('ngspice', ('--version',), work, 'ngspice-version.log').stdout
    spice_version = re.search(r'ngspice-([\d.]+)', spice_version)[1]
    sta_version = native('sta', ('-version',), work, 'sta-version.log').stdout.strip()
    sta_versions = [item['components']['opensta']['version'] for item in lock.values()
                    if 'opensta' in item.get('components', {})]
    assert spice_version == lock['ngspice']['version'] and sta_version in sta_versions, (
        'The SRAM pilot requires the locked ngspice and OpenSTA versions')
    binary = hashlib.sha256(Path(executable('ngspice')).read_bytes()).hexdigest()
    tool = json.dumps([spice_version, binary, hashlib.sha256(DEFAULT_LOCK.read_bytes()).hexdigest()])
    core = work / 'core'
    core.mkdir()
    # Release the extraction process and its layout database before timing.
    # Otherwise wait4 also counts that large inherited RSS when ngspice forks.
    producer = """from pathlib import Path
import sys
import resource
from checks.common import write_json
from checks.sram.core.check import run
work = Path(sys.argv[1])
result = run(work)
result['producer_peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
result['child_peak_rss_kib'] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
write_json(work / 'qualification-result.json', result)
"""
    command([sys.executable, '-B', '-c', producer, core], core / 'core-check.log', cwd=ROOT)
    handoff = json.loads((core / 'qualification-result.json').read_bytes())
    corner_inputs = load_corner_inputs(core, contract, handoff['measurements'], ROOT / 'models/lib',
                                       grid=grid, tool=tool.encode('ascii'))
    inputs = corner_inputs['tt']
    qualification_seconds = time.perf_counter() - start
    transients = TransientRuns(extended=heavy)
    durations = transients.seconds_by_type
    receipts, brackets, reads = [], [], []

    def directory(label, plan):
        target = work / label
        target.mkdir()
        (target / 'circuit.cdl').write_bytes(inputs.circuit)
        (target / MODEL_FILES[plan.point.corner]).write_bytes(corner_inputs[plan.point.corner].model)
        return target

    def save_piece(target, plan, deck, evidence):
        current = corner_inputs[plan.point.corner]
        piece = make_piece(contract, plan, current, deck, evidence)
        write_json(target / 'stimulus.json', asdict(plan))
        write_json(target / 'piece.json', piece)
        stored = json.loads((target / 'piece.json').read_bytes())
        verify_piece(contract, plan, current, deck, stored)
        receipts.append({'label': target.name, 'id': piece['id'], 'passed': piece['passed']})
        if not plan.constraint and not target.name.startswith('independent-'):
            reads.append(dict(point=asdict(plan.point), address=plan.address, neighbor=plan.neighbor,
                              before=plan.before, after=plan.after, neighbor_data=plan.neighbor_data,
                              timing=evidence['timing'], piece=piece['id']))
        return piece

    def primary_wave(kind, plan):
        label = f'{kind}-{len(durations[kind]):02d}'
        target = directory(label, plan)
        deck = spice_deck(contract, plan, model_file=MODEL_FILES[plan.point.corner])
        (target / 'bench.cir').write_text(deck, encoding='ascii')
        transients.run(kind, target, 'bench.cir')
        return target, deck, Waveform.read(target / 'waveform.dat', contract, plan)

    def trial(kind, plan, *, expect_unsettled=False):
        target, deck, wave = primary_wave(kind, plan)
        if expect_unsettled:
            try:
                # Negative control: deliberately apply the in-range window
                # to an overloaded output and require an electrical refusal.
                validate_readback(contract, plan, readback_bounds(contract, plan, wave))
            except UnsettledOutput as exc:
                limit = ports_by_role(contract)['read_data']['max_capacitance_ff']
                assert plan.point.load_ff > limit
                record = refused_read(contract, plan, wave, exc)
                record.update(stimulus=asdict(plan), key=piece_key(contract, plan, corner_inputs[plan.point.corner], deck),
                              beyond_max_capacitance=True, max_capacitance_ff=limit)
                if kind == 'ss_overload':
                    record['table_timing'] = table_read_timing(contract, plan, wave)
                    assert record['table_timing']['beyond_max_capacitance']
                write_json(target / 'read-result.json', record)
                return record
            raise AssertionError('The overloaded output escaped the settling check')
        evidence = capture_evidence(contract, plan, wave)
        return save_piece(target, plan, deck, evidence)

    nominal = Stimulus(NOMINAL, 0, 1, 2, 1, 2)
    corner_reads, errors, read_counts = run_corner_reads(contract, corner_inputs, primary_wave, save_piece)
    ss = corner_reads['ss']['slow_read']
    if ss['passed']:
        # Check the published margin against both consecutive reads on both bits.
        point = ss['stimulus']['point']
        statement = (f"At SS with {point['clock_slew_ps']:g} ps clock slew and {point['load_ff']:g} fF load, "
                     f"the settling margin is {ss['margin_ps']:.1f} ps.")
        for path in ('docs/limits.md', 'generators/sram/README.md'):
            assert statement in (ROOT / path).read_text(), f'{path}: expected measured margin: {statement}'

    nominal_piece = trial('nominal_read', nominal)
    extra_addresses = ((0, 1), (3, 2)) if heavy else ()
    for address, neighbor in extra_addresses:
        for before, after in ((2, 1), (1, 2)):
            for neighbor_data in (before, after):
                plan = Stimulus(NOMINAL, address, neighbor, before, after, neighbor_data)
                if plan != nominal and (address, before, neighbor_data) != (3, 1, 1):
                    trial('nominal_read', plan)
    reference_cases = [(nominal, nominal_piece)]
    for kind, pin, original, (lower, upper), selected_replay in write_searches(contract, heavy):
        tested = {}

        dur = durations[f'write_{kind}']
        first = len(dur)

        def passes(offset):
            plan = replace(original, constraint=Constraint(kind, pin, offset))
            piece = trial(f'write_{kind}', plan)
            tested[offset] = plan, piece
            return piece['passed']

        # The registered repeat checks the two measured 1 ps endpoints.
        # Heavy mode rediscovers each bracket over the full search range.
        bounds = bisect_constraint(passes, lower, upper)
        bad, good = (tested[bounds[f'{edge}_ps']] for edge in ('fail', 'pass'))
        assert not bad[1]['passed'] and good[1]['passed']
        transition = 'rise' if (original.after > original.before) == (kind == 'setup') else 'fall'
        brackets.append(dict(pin=pin, constraint=kind, transition=transition, **bounds,
                             fail_piece=bad[1]['id'], pass_piece=good[1]['id'],
                             simulator_runs=len(tested), simulator_seconds=sum(dur[first:])))
        if heavy and selected_replay:
            reference_cases.extend((bad, good))

    independent_cases = []
    for index, (plan, piece) in enumerate(reference_cases):
        plan = replace(plan, point=replace(plan.point, max_step_ps=.1))
        target = directory(f'independent-{index:02d}', plan)
        verdict, evidence = independent(target, contract, plan, piece['evidence'], transients)
        replay = save_piece(target, plan, (target / 'independent.cir').read_text(), evidence)
        independent_cases.append(dict(primary=piece['id'], independent=replay['id'], passed=verdict))
        assert verdict is piece['passed'], f'Independent legal readback differs for {target.name}'

    controls = {'unsettled waveform': trial('analog_control',
                replace(nominal, point=replace(NOMINAL, load_ff=128)), expect_unsettled=True)}
    over = Point(corner='ss', clock_slew_ps=160, data_slew_ps=160, load_ff=16, max_step_ps=NOMINAL.max_step_ps)
    controls['SS unsettled output beyond maximum load'] = trial(
        'ss_overload', Stimulus(over, 3, 2, 1, 2, 1), expect_unsettled=True)
    deck = spice_deck(contract, nominal, model_file=MODEL_FILES['tt'])
    missing = deepcopy(nominal_piece)
    missing['evidence']['readback'].pop('readback')
    for error, current_contract, current_inputs, piece in (
        ('Stale loads digest', contract, replace(inputs, loads=b'changed loads'), nominal_piece),
        ('Stale contract digest', replace(contract, sha256='0' * 64), inputs, nominal_piece),
        ('Missing readback window', contract, inputs, missing),
    ):
        try:
            verify_piece(current_contract, nominal, current_inputs, deck, piece)
        except ValueError as exc:
            assert str(exc) == error, f'{error}: unexpected refusal {exc}'
            controls[error] = str(exc)
        else:
            raise AssertionError(f'{error}: control escaped piece verification')

    sta = work / 'sta'
    sta.mkdir()
    then = time.perf_counter()
    sta_counts = verify_sta(sta, contract)
    sta_seconds = time.perf_counter() - then
    controls['missing STA arc'] = 'The receiving register on the affected bit lost its read path'
    counts = {kind: len(values) for kind, values in durations.items()}
    elapsed = time.perf_counter() - start
    assembly = elapsed - qualification_seconds - sta_seconds - sum(map(sum, durations.values()))
    forecast = sweep_forecast(contract, grid, durations, brackets, qualification_seconds + sta_seconds,
                              assembly / sum(counts.values()), full_search=heavy)
    peak = max(json.loads(p.read_bytes())['peak_rss_kib'] for p in work.glob('*/resources.json'))
    driver_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    producer_peak = handoff['producer_peak_rss_kib']
    child_peak = handoff['child_peak_rss_kib']
    forecast['memory'] = forecast_memory(driver_peak, producer_peak, child_peak, peak)
    measurements = dict(scope='TT write brackets and TT/SS/FF read samples', release_timing_authorized=False,
                        mode='heavy' if heavy else 'registered',
                        contract_sha256=contract.sha256,
                        counts=counts, retries=transients.retries, retries_by_type=transients.retries_by_type,
                        seconds_by_type=dict(durations), elapsed_seconds=elapsed,
                        qualification_seconds=qualification_seconds,
                        serial_assembly_and_verification_seconds=assembly, serial_sta_seconds=sta_seconds,
                        sweep_forecast=forecast, simulator_peak_rss_kib=peak,
                        driver_peak_rss_kib=driver_peak, qualification_producer_peak_rss_kib=producer_peak,
                        qualification_child_peak_rss_kib=child_peak,
                        qualification_peak_rss_kib=max(producer_peak, child_peak),
                        nominal_timing=nominal_piece['evidence']['timing'],
                        corner_reads=corner_reads, readback_open_ps=READBACK_OPEN_PS, reads=reads, brackets=brackets,
                        independent=independent_cases, pieces=receipts, controls=controls)
    write_json(work / 'observations.json', measurements)
    counts = dict(ngspice_transients=sum(counts.values()), write_brackets=len(brackets),
                  known_failures=0, **read_counts, negative_controls=len(controls), **sta_counts)
    versions = {'ngspice': spice_version, 'OpenSTA': sta_version}
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, measurements=measurements, tool_versions=versions)


def cli():
    import argparse
    from functools import partial

    from checks.sram.core.check import electrical_work
    from checks.sram.pilot.family import run as run_master
    from generators.sram.contract import member_names

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', required=True, type=Path)
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument('--heavy', action='store_true')
    stage.add_argument('--master', choices=member_names())
    parser.add_argument('--core-result', type=Path)
    parser.add_argument('--external-wire-ff', type=float)
    options = parser.parse_args()
    if options.external_wire_ff is not None and (
            not math.isfinite(options.external_wire_ff) or options.external_wire_ff < 0):
        parser.error('--external-wire-ff must be finite and nonnegative')
    if not options.master and (options.core_result is not None or options.external_wire_ff is not None):
        parser.error('Per-master pilot inputs require --master')
    sys.argv[1:] = ['--out', str(options.out)]
    if options.master:
        return main(electrical_work(options.master, 'pilot'), partial(
            run_master, master=options.master, core_result=options.core_result,
            external_wire_ff=options.external_wire_ff))
    name = 'sram/pilot-heavy' if options.heavy else 'sram/pilot'
    return main(name, partial(run, heavy=options.heavy))


if __name__ == '__main__':
    sys.exit(cli())
