# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Scan capture and one-dimensional setup/hold estimates in ps."""
from bisect import bisect_right
from itertools import product

from checks.common import ROOT, write_json
from generators.digital.liberty.config import corner_conditions
from generators.digital.stdcells.candidate_topology import SCAN_CELL
from generators.digital.stdcells.generate import build, cdl, topology
from generators.pcells.tapvia import Inputs
from .measure import crossing, input_cap, storage_agrees, transient

SCAN_STIMULI = {
    'CLK': (0, (400, 800, 1400, 1800, 2400, 2800, 3400, 3800, 4400, 4800)),
    'D': (0, (1000, 3100)),
    'SI': (1, (1050, 3000)),
    'SE': (0, (1700, 4050)),
}
SCAN_STOP = 5200
CORNERS = ('tt', 'ff', 'ss')
TIMING_LOAD_FF = 4
TIMING_RESULT = ROOT/'build/checks/candidates'/SCAN_CELL/'timing.json'


def scan_expectations(stimuli, *, wrong=False):
    """Predict Q only on rising CLK, with a wrong-input control on the first edge."""
    def level(pin, time):
        initial, edges = stimuli[pin]
        return initial ^ (bisect_right(edges, time) % 2)

    return tuple((edge, level('SI' if level('SE', edge) or (wrong and index == 0)
                              else 'D', edge))
                 for index, edge in enumerate(stimuli['CLK'][1][::2]))


def scan_storage(cell, work):
    name = cell.name
    ports, _ = topology(name)
    expected = scan_expectations(SCAN_STIMULI)
    wrong = scan_expectations(SCAN_STIMULI, wrong=True)
    for load in (2, 8):
        wave = transient(name, cdl(cell), ports, SCAN_STIMULI, SCAN_STOP, 'tt', load,
                         ['v(Q)'], work/f'scan-{load}ff')
        assert storage_agrees(wave['time'], wave['v(Q)'], expected, SCAN_STOP), (
            f'Scan capture/hold failed at {load} fF')
        assert not storage_agrees(wave['time'], wave['v(Q)'], wrong, SCAN_STOP), (
            f'Wrong scan capture escaped at {load} fF')
    return dict(expected_q=expected, wrong_capture='detected', loads_ff=[2, 8])


def aperture_stimuli(ports, pin, rising, target, mode, event):
    """Initialize Q to the opposite value, then test a single edge at capture."""
    at_capture = int(rising) if mode == 'setup' else int(not rising)
    stimuli = {p: (1-target, ()) for p in ports[:-3] if p != 'CLK'}
    stimuli['CLK'] = (0, (400, 800, 1400))
    if pin == 'SE':
        selected = 'SI' if at_capture else 'D'
        stimuli[selected] = (1-target, (1000,))
    elif 'SE' in stimuli:
        stimuli['SE'] = (int(pin == 'SI'), ())
    # For a hold test on D or SI, establish the data before the clock edge.
    prepare = (1000,) if mode == 'hold' and pin != 'SE' else ()
    initial = 1-int(rising) if not prepare else 1-at_capture
    stimuli[pin] = (initial, (*prepare, event))
    return stimuli


def aperture(name, netlist, ports, pin, rising, target, mode, corner, work):
    voltage = corner_conditions(corner)[0]
    clock, stop = 1400, 1850
    expected = ((400, 1-target), (clock, target))

    def probe(distance):
        event = clock + (-distance if mode == 'setup' else distance)
        stimuli = aperture_stimuli(ports, pin, rising, target, mode, event)
        wave = transient(name, netlist, ports, stimuli, stop, corner, TIMING_LOAD_FF,
                         ['v(Q)', 'v(CLK)'], work/f'{distance:+g}ps')
        levels = tuple(q/voltage for q in wave['v(Q)'])
        if not storage_agrees(wave['time'], levels, expected, stop):
            return None
        return (crossing(wave, 'v(Q)', voltage/2, bool(target), clock)
                - crossing(wave, 'v(CLK)', voltage/2, True, clock))

    safe = 240
    nominal = probe(safe)
    assert nominal is not None and nominal > 0, f'{name}.{pin}: no stable isolated capture'
    limit = 1.2*nominal

    def passes(delay):
        return delay is not None and 0 < delay <= limit

    for unsafe in (120, 60, 30, 15, 0, -15, -30, -60, -120, -240):
        if not passes(probe(unsafe)):
            break
        safe = unsafe
    else:
        raise AssertionError(f'{name}.{pin}: no failing {mode} edge')
    while safe - unsafe > 1:
        mid = (safe+unsafe)/2
        if passes(probe(mid)):
            safe = mid
        else:
            unsafe = mid
    return dict(pass_ps=safe, fail_ps=unsafe, nominal_clk_q_ps=nominal)


def capacitance(name, netlist, ports, corner, pin, work):
    event = 600
    stimuli = {p: (0, ()) for p in ports[:-3]}
    if 'SE' in stimuli:
        stimuli.update(SE=(int(pin == 'SI'), ()), SI=(int(pin == 'SE'), ()))
    stimuli[pin] = (0, (event,))
    wave = transient(name, netlist, ports, stimuli, 1000, corner, TIMING_LOAD_FF,
                     [f'v({pin})', f'i(V{pin})'], work)
    return input_cap(wave, pin, event, corner_conditions(corner)[0])


def measure_scan():
    candidate, unit, mux = map(build, (SCAN_CELL, 'DFF_X1', 'MUX2_X1'))
    ports = topology(candidate.name)[0]
    separate = ('* Separate MUX2_X1 and DFF_X1\n' + cdl(mux) + cdl(unit)
                + f'.subckt scan_separate {" ".join(ports)}\n'
                'Xmux D SI SE selected VDD VSS MUX2_X1\n'
                'Xff selected CLK Q VDD VSS DFF_X1\n.ends scan_separate\n')
    dbu_um = float(Inputs().dbu_nm) / 1000

    def area(cell):
        return cell.width * cell.height * dbu_um**2

    results = dict(load_ff=TIMING_LOAD_FF, area_um2={
        candidate.name: area(candidate), unit.name: area(unit),
        'scan_separate': area(unit)+area(mux)}, devices={
        candidate.name: len(candidate.devices), unit.name: len(unit.devices),
        'scan_separate': len(unit.devices)+len(mux.devices)}, corners={})
    work = TIMING_RESULT.parent/'aperture'
    TIMING_RESULT.unlink(missing_ok=True)
    for corner in CORNERS:
        cells = results['corners'][corner] = {}
        for name, netlist, pins, timed in (
            (unit.name, cdl(unit), topology(unit.name)[0], ('D',)),
            ('scan_separate', separate, ports, ('D',)),
            (candidate.name, cdl(candidate), ports, ('D', 'SI', 'SE')),
        ):
            cell_work = work/corner/name
            measurements = cells[name] = dict(input_ff={}, setup={}, hold={})
            for pin in timed:
                measurements['input_ff'][pin] = capacitance(
                    name, netlist, pins, corner, pin, cell_work/'cap'/pin)
                for mode in ('setup', 'hold'):
                    if name == 'scan_separate' and mode == 'hold':
                        continue
                    pin_results = measurements[mode][pin] = {}
                    for rising in (True, False):
                        captured = int(rising == (mode == 'setup'))
                        for target in (0, 1) if pin == 'SE' else (captured,):
                            edge = 'rise' if rising else 'fall'
                            label = f'{edge}_q{target}' if pin == 'SE' else edge
                            pin_results[label] = aperture(
                                name, netlist, pins, pin, rising, target, mode, corner,
                                cell_work/mode/pin/label)
            print(f'{name} {corner}: aperture measurements complete', flush=True)
    write_json(TIMING_RESULT, results)
    return results
