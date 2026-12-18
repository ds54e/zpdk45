#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the routed SPEF contract with a hand oracle and pinned OpenSTA."""

from dataclasses import asdict, replace
from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, command, main
from checks.digital.routed_spef.fixture import (
    CORNERS, DATA, DRIVER, FF, INVENTORY, NEIGHBOR_DRIVER, PORTLESS_INVENTORY, SINK, TAP,
    network, portless_network,
)
from checks.digital.routed_spef.oracle import (
    EXCLUSIONS, hand_oracle, negative_controls, remove_net, remove_row,
)
from checks.digital.routed_spef.reader import read_spef
from generators.digital.rcx.spef import Ground, Resistor, read_identity, serialize

HERE = Path(__file__).resolve().parent
LIBERTY = HERE.parent/'tools/fixtures/smoke_fixture.lib'
TOOL_LOCK = ROOT/'env/tools.lock.json'
SCRIPT = HERE/'probe.tcl'
PORTLESS_SCRIPT = HERE/'portless.tcl'
VERILOG = HERE/'top.v'
MARKERS = ['UNITS', 'PORTS', 'NETLIST', 'ANNOTATION', 'TAP_LOAD', 'NEAR_LOAD',
           'TIMED_PATH', 'ALIAS_PATH', 'SPUR_PATH', 'END']
READLINE_NOTICE = 'Failed to load tclreadline.tcl'
BASE_CAPS = {DRIVER: (8, 6, 14), NEIGHBOR_DRIVER: (4, 5, 9)}
# The near side has a 4 fF external load. The tap side has 3 fF at the tap
# port, 4 fF at the spur and 1 fF from Liberty. These are outside SPEF.
HIGHER_MUTUAL_CAPS = {DRIVER: (8, 9, 17), NEIGHBOR_DRIVER: (4, 8, 12)}


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _reject(call, pattern):
    try:
        call()
    except ValueError as error:
        _require(re.search(pattern, str(error)), f'Wrong control failure: {error}')
        return str(error)
    raise AssertionError(f'Control was accepted, expected {pattern}')


def _digest(path):
    return sha256(path.read_bytes()).hexdigest()


def _sections(log, markers):
    parts = re.split(r'^@(\w+)$', log, flags=re.M)
    _require(parts[1::2] == markers and not parts[-1].strip(), 'Incomplete OpenSTA probe log')
    return {key: body.strip('\n') for key, body in zip(markers, parts[2::2])}


def _driver_inventory(netlist, ports):
    expected_ports = sorted(terminal.name for net in INVENTORY.nets.values()
                            for terminal in net.terminals if terminal.master is None)
    _require(sorted(ports.splitlines()) == expected_ports, 'Linked top port names differ')
    io = {'I': 'input', 'O': 'output', 'B': 'inout'}
    expected_pins, expected_drivers = [], {}
    for name, logical in INVENTORY.nets.items():
        for terminal in logical.terminals:
            record = f'{name} {terminal.name} {io[terminal.direction]}'
            if terminal.master is not None:
                record += f' {terminal.master}'
            expected_pins.append(record)
            if terminal.direction == ('I' if terminal.master is None else 'O'):
                _require(name not in expected_drivers, f'Unexpected multi-driver fixture net {name}')
                expected_drivers[name] = terminal.name
    pins, drivers = [], []
    for line in netlist.splitlines():
        kind, value = line.split(' ', 1)
        _require(kind in ('P', 'D'), f'Unexpected linked inventory row {line}')
        (pins if kind == 'P' else drivers).append(value)
    _require(sorted(pins) == sorted(expected_pins), f'Linked terminal inventory differs: {pins}')
    _require(sorted(drivers) == sorted(f'{n} {p}' for n, p in expected_drivers.items()),
             f'Linked driver inventory differs: {drivers}')
    return expected_drivers


def _annotation(report):
    heading = r'Found (\d+) unannotated drivers\.\n(.*?)Found (\d+) partially unannotated drivers\.(.*)'
    match = re.fullmatch(heading, report, flags=re.S)
    _require(match is not None, 'Missing parasitic annotation counts')
    unannotated = match[2].splitlines()
    _require(len(unannotated) == int(match[1]) and all(re.fullmatch(r' \S+', row)
             for row in unannotated), 'Incomplete unannotated driver list')
    missing = sorted(row.strip() for row in unannotated)
    _require(len(missing) == len(set(missing)), 'Duplicate unannotated driver')

    partial = {}
    current = None
    for row in match[4].removeprefix('\n').splitlines():
        if re.fullmatch(r' \S+', row):
            current = row.strip()
            _require(current not in partial, f'Duplicate partially annotated driver {current}')
            partial[current] = []
        else:
            _require(current is not None and re.fullmatch(r'  \S+', row),
                     f'Invalid partial annotation row {row!r}')
            partial[current].append(row.strip())
    _require(len(partial) == int(match[3]) and all(pins and len(pins) == len(set(pins))
             for pins in partial.values()), 'Incomplete partially annotated driver list')
    return missing, {driver: sorted(pins) for driver, pins in partial.items()}


def _net_cap(report, net, driver):
    _require(report.startswith(f'Net {net}\n'), f'Missing load report for {net}')
    driver_rows = re.findall(r'^Driver pins\n ([^\n]+)\n\nLoad pins$', report, re.M)
    _require(len(driver_rows) == 1 and driver_rows[0].split()[0] == driver,
             f'Expected one load report for driver {driver}')
    result = {}
    for kind in ('Pin', 'Wire', 'Total'):
        values = re.findall(rf'^ {kind} capacitance: (\d+\.\d{{6}})$', report, re.M)
        _require(len(values) == 1, f'Missing {kind.lower()} capacitance for {driver}')
        result[kind.lower() + '_ff'] = float(Decimal(values[0]) * 1000)
    return result


def _path_row(report, pin):
    rows = re.findall(rf'^ +([0-9. ]+) [\^v] {re.escape(pin)} \([^)]+\)$', report, re.M)
    _require(len(rows) == 1, f'Expected one timing row for {pin}')
    values = [Decimal(value) for value in rows[0].split()]
    _require(len(values) in (3, 4), f'Incomplete timing row for {pin}')
    return {'load_ff': float(values[0] * 1000) if len(values) == 4 else None,
            'delay_ns': float(values[-2])}


def _probe(work, sta, label, spef, script):
    case = work/label
    case.mkdir(exist_ok=True)
    (case/'top.v').write_bytes(VERILOG.read_bytes())
    (case/'fixture.lib').write_bytes(LIBERTY.read_bytes())
    (case/'probe.tcl').write_bytes(script.read_bytes())
    (case/'input.spef').write_text(spef, encoding='ascii')
    result = command([sta, '-threads', '1', '-exit', 'probe.tcl'], case/'opensta.log',
                     cwd=case, stdin=subprocess.DEVNULL, timeout=60)
    stdout = result.stdout.splitlines()
    stderr = result.stderr.splitlines()
    if (stdout + stderr).count(READLINE_NOTICE) == 1:
        (stdout if READLINE_NOTICE in stdout else stderr).remove(READLINE_NOTICE)
    _require(not any(line.strip() for line in stderr) and
             not any(re.match(r'^\s*(Warning|Error|Failed)\b', line) for line in stdout),
             f'OpenSTA diagnostic in {label}/opensta.log')
    return result.stdout, _digest(case/'input.spef')


def _native(work, sta, label, spef, *, omitted=None, partial=None, caps=None):
    log, digest = _probe(work, sta, label, spef, SCRIPT)
    sections = _sections(log, MARKERS)
    _require({' time 1ns', ' capacitance 1pF'} <= set(sections['UNITS'].splitlines()),
             'Unexpected OpenSTA report units')
    drivers = _driver_inventory(sections['NETLIST'], sections['PORTS'])
    expected_missing = {drivers[name] for name in EXCLUSIONS}
    if omitted is not None:
        expected_missing.add(drivers[omitted])
    missing, partially = _annotation(sections['ANNOTATION'])
    _require(missing == sorted(expected_missing),
             f'{label}: unannotated drivers {missing}, expected {sorted(expected_missing)}')
    _require(partially == (partial or {}), f'{label}: partially annotated drivers {partially}')

    loads = {DRIVER: _net_cap(sections['TAP_LOAD'], TAP, DRIVER),
             NEIGHBOR_DRIVER: _net_cap(sections['NEAR_LOAD'], 'near', NEIGHBOR_DRIVER)}
    path = sections['TIMED_PATH']
    alias_path = sections['ALIAS_PATH']
    spur_path = sections['SPUR_PATH']
    for report, endpoint in ((path, 'out'), (alias_path, TAP), (spur_path, 'spur')):
        _require(report.startswith(f'Startpoint: {DATA} (input port clocked by timing_reference)\n'
                                   f'Endpoint: {endpoint} (output port clocked by timing_reference)\n'
                                   'Path Group: timing_reference\nPath Type: max\n'),
                 f'Missing timed path to {endpoint}')
    driver_load = _path_row(path, DRIVER)['load_ff']
    if caps is not None:
        for driver, expected in caps.items():
            # A six-digit pF report has 0.001 fF increments. The inputs and
            # expected loads are all exact integer fF at this resolution.
            _require(tuple(loads[driver].values()) == expected,
                     f'{label}: {driver} load {loads[driver]}, expected {expected} fF')
        # The path printer uses nine digits and exposes the reader's internal
        # float roundoff. Compare the driver load at the load report precision.
        _require(driver_load is not None and round(driver_load, 3) == loads[DRIVER]['total_ff'],
                 f'{label}: timed driver load differs from net load')
    return {
        'unannotated_drivers': missing, 'partially_annotated_drivers': partially,
        'loads': loads, 'timed_driver_load_ff': driver_load,
        'data_wire_delay_ns': _path_row(path, 'stage$0/A')['delay_ns'],
        'sink_wire_delay_ns': _path_row(path, SINK)['delay_ns'],
        'tap_alias_wire_delay_ns': _path_row(alias_path, TAP)['delay_ns'],
        'spur_wire_delay_ns': _path_row(spur_path, 'spur')['delay_ns'],
        'spef_sha256': digest,
    }


def _int32_boundary(work, sta):
    value = 2**31
    routed = network()
    nets = {**routed.nets,
            DATA: replace(routed.nets[DATA], resistors=(Resistor(1, 2, value),)),
            'near': replace(routed.nets['near'], ground=(Ground(2, value * FF),))}
    text = serialize(replace(routed, nets=nets, mutual=()), INVENTORY)
    result = _native(work, sta, 'int32-boundary', text)
    # The data path has one RC section with 1 fF of wire capacitance and
    # 1 fF of Liberty input capacitance. The large RC dominates input slew.
    expected_delay_ns = math.log(2) * value * 2e-6
    _require(math.isclose(result['data_wire_delay_ns'], expected_delay_ns, abs_tol=0.001),
             f'OpenSTA did not retain the {value} ohm resistance: {result["data_wire_delay_ns"]} ns')
    load = result['loads'][NEIGHBOR_DRIVER]['wire_ff']
    # At this magnitude the binary32 pF report has a 0.25 pF step.
    _require(abs(load - value) <= 125, f'OpenSTA did not retain the {value} fF load: {load} fF')
    return result


def _portless(work, sta):
    text = serialize(portless_network(), PORTLESS_INVENTORY)
    _require(not read_spef(text, inventory=PORTLESS_INVENTORY).ports, 'Unexpected ports in the portless SPEF')
    log, digest = _probe(work, sta, 'portless', text, PORTLESS_SCRIPT)
    sections = _sections(log, ['PORTS', 'ANNOTATION', 'LINK_LOAD', 'END'])
    _require(not sections['PORTS'], 'Unexpected ports in the linked portless top')
    missing, partial = _annotation(sections['ANNOTATION'])
    _require(missing == ['load_buf/Y'] and not partial,
             f'Unexpected annotation of the portless top: missing {missing}, partial {partial}')
    load = _net_cap(sections['LINK_LOAD'], 'link', 'source_buf/Y')
    _require(tuple(load.values()) == (1, 3, 4), f'Unexpected portless driver load: {load}')
    return {'unannotated_drivers': missing, 'partially_annotated_drivers': partial,
            'load': load, 'spef_sha256': digest}


def run(work):
    sta = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).absolute()/'bin/sta'
    _require(sta.is_file(), 'Pinned OpenSTA is missing from TOOLS_PREFIX/bin')
    binary = sta.resolve().with_suffix('.bin').resolve(strict=True)
    lock = json.loads(TOOL_LOCK.read_text())
    locked = next(item['components']['opensta'] for item in lock['inputs']
                  if 'opensta' in item.get('components', {}))
    version = command([sta, '-version'], work/'version.log', timeout=60).stdout.strip()
    _require(version == locked['version'], f'Expected OpenSTA {locked["version"]}, found {version}')

    corners = {}
    for corner in CORNERS:
        routed = network(corner)
        text = serialize(routed, INVENTORY)
        _require(text == serialize(routed, INVENTORY), f'Non-deterministic SPEF at {corner}')
        readback = hand_oracle(text, corner)
        corners[corner] = {
            'sha256': sha256(text.encode('ascii')).hexdigest(),
            'ground_ff': {name: float(sum(wire.ground.values()) * 10**15)
                          for name, wire in readback.wires.items()},
            'physical_mutual_ff': float(sum(readback.mutual.values()) * 10**15),
        }
    baseline = serialize(network(), INVENTORY)
    controls = {name: _reject(lambda: hand_oracle(text), expected)
                for name, (text, expected) in negative_controls(baseline).items()}
    controls['release_provenance'] = _reject(lambda: read_identity(baseline, release=True),
                                             'Release mode requires extracted provenance')

    native = {'baseline': _native(work, sta, 'baseline', baseline, caps=BASE_CAPS)}
    resistance = serialize(network(tap_resistance=100.), INVENTORY)
    hand_oracle(resistance, tap_resistance=100.)
    native['higher_resistance'] = _native(work, sta, 'higher-resistance', resistance, caps=BASE_CAPS)
    mutual = serialize(network(coupling=2.5), INVENTORY)
    hand_oracle(mutual, coupling=2.5)
    native['higher_mutual'] = _native(work, sta, 'higher-mutual', mutual, caps=HIGHER_MUTUAL_CAPS)
    native['missing_timed_net'] = _native(work, sta, 'missing-timed-net', remove_net(baseline, DATA),
                                         omitted=DATA, caps=BASE_CAPS)
    without_alias = remove_row(baseline, r'3 tap\[0\] chain/stage\\\.1:A 0\.0')
    native['missing_alias_join'] = _native(work, sta, 'missing-alias-join', without_alias,
                                           partial={DRIVER: [SINK]})
    native['restored'] = _native(work, sta, 'restored', baseline, caps=BASE_CAPS)
    native['int32_boundary'] = _int32_boundary(work, sta)
    native['portless'] = _portless(work, sta)

    base = native['baseline']
    # The spur delay is 20 ohms times all 14 fF, then 30 ohms times the spur's
    # 4 fF. Allow one last printed digit for OpenSTA's float roundoff.
    spur_delay = Decimal(str(base['spur_wire_delay_ns']))
    _require(abs(spur_delay - Decimal('0.000400000')) <= Decimal('1e-9'),
             f'Expected a 30 ohm parallel branch, got a spur delay of {spur_delay} ns')
    _require(0 < base['sink_wire_delay_ns'] < native['higher_resistance']['sink_wire_delay_ns'],
             'Increasing only wire resistance did not increase sink wire delay')
    _require(0 < base['data_wire_delay_ns'] and native['missing_timed_net']['data_wire_delay_ns'] == 0,
             'Omitting the timed net did not remove its sink wire delay')
    for case in ('baseline', 'higher_resistance', 'higher_mutual', 'restored'):
        result = native[case]
        _require(result['sink_wire_delay_ns'] == result['tap_alias_wire_delay_ns'],
                 f'{case}: co-located terminal wire delays differ')
    _require(native['restored'] == base, 'Restored SPEF did not reproduce baseline annotation and timing')
    return {
        'counts': {'routed_nets': len(corners['nominal']['ground_ff']),
                   'excluded_nets': len(EXCLUSIONS), 'corners': len(corners),
                   'independent_reader_controls': len(controls) - 1, 'native_cases': len(native)},
        'tool_versions': {'opensta': version},
        'measurements': {'identity': asdict(read_identity(baseline)),
                         'coupling_reduction_factor': 1.0, 'corners': corners, 'native': native,
                         'controls': controls},
        'sha256': {'top.v': _digest(VERILOG), 'fixture.lib': _digest(LIBERTY),
                   'probe.tcl': _digest(SCRIPT), 'tools.lock.json': _digest(TOOL_LOCK),
                   'portless.tcl': _digest(PORTLESS_SCRIPT), 'sta': _digest(sta),
                   'sta.bin': _digest(binary)},
    }


if __name__ == '__main__':
    raise SystemExit(main('routed-spef', run))
