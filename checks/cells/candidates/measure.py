# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Opt-in transient benches. Event times and reported timing are in ps."""
import math
from bisect import bisect_left

from checks.common import ROOT
from env.check_tools import guarded_command
from generators.digital.liberty.config import corner_cdl, corner_conditions
from generators.digital.stdcells.generate import topology
from generators.klayout.manifest import executable

# Each event changes just one pin. Each reset assertion starts with Q high.
CLOCK = (400, 800, 1400, 2000, 2400, 2800, 3400, 4400, 4800, 5100, 6000)
# After the zero capture, D rises with CLK high and stays high through CLK falling.
DATA = (1000, 1700, 2650, 2900, 3000)
RESET = (3800, 4100, 5400, 5700)
CAPTURE = ((400, 0), (1400, 1), (2400, 0), (3400, 1))
RESET_CAPTURE = ((3800, 0), (4800, 1), (5400, 0), (6000, 1))
RAMP_PS = 20 / 0.6


def storage_agrees(times, volts, expectations, stop):
    """Check every sample in each hold interval after 200 ps of settling."""
    if (not expectations or not times or len(times) != len(volts) or times[0] > expectations[0][0]
            or times[-1] < stop - 1e-5 or any(b <= a for a, b in zip(times, times[1:]))):
        return False
    for index, (edge, level) in enumerate(expectations):
        # Hold until the next permitted transition starts, or through the last sample.
        right = (bisect_left(times, expectations[index+1][0] - RAMP_PS/2)
                 if index+1 < len(expectations) else len(times))
        start = edge + 200
        window = volts[bisect_left(times, start):right]
        if not window or not all(abs(v - level) <= 0.05 for v in window):
            return False
    return True


# The slowest candidate ngspice transient took 0.7206 s with two processes.
TRANSIENT_HANG_SECONDS = 60


def transient(name, netlist, ports, stimuli, stop, corner, load, probes, work):
    work.mkdir(parents=True, exist_ok=True)
    voltage, temp, _ = corner_conditions(corner)
    lib = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
    model = ROOT/'build/pdk/libs.tech/ngspice'/lib
    (work/'device.cdl').write_text(corner_cdl(netlist, corner))
    lines = ['Candidate transient', f'.lib "{model}" {corner}', '.include device.cdl',
             f'.temp {temp}', '.options tnom=27', f'Vsupply VDD 0 {voltage}']
    for pin, (bit, events) in stimuli.items():
        points = ['0', str(bit*voltage)]
        for center in events:
            points += [f'{center-RAMP_PS/2:.10f}p', str(bit*voltage)]
            bit = 1-bit
            points += [f'{center+RAMP_PS/2:.10f}p', str(bit*voltage)]
        source = 'PWL('+' '.join(points)+')' if events else points[1]
        lines.append(f'V{pin} {pin} 0 {source}')
    lines += ['Xdut '+' '.join((*ports[:-1], '0', name)), f'Cload {ports[-3]} 0 {load}f',
              '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=16',
              f'tran 0.5p {stop}p 0 0.5p', 'wrdata samples.dat '+' '.join(probes),
              'quit', '.endc', '.end']
    (work/'bench.cir').write_text('\n'.join(lines)+'\n')
    wave = work/'samples.dat'
    columns = None

    def validate(_):
        nonlocal columns
        assert wave.is_file(), f'{name} transient delay: missing fresh output {wave.name}'
        header, *rows = wave.read_text().splitlines()
        assert header.lower().split() == ['time', *(p.lower() for p in probes)], (
            'Unexpected candidate transient waveform header')
        data = (tuple(map(float, row.split())) for row in rows)
        columns = dict(zip(('time', *probes), zip(*data, strict=True), strict=True))
        columns['time'] = tuple(t*1e12 for t in columns['time'])
        times = columns['time']
        assert abs(times[-1] - stop) < 1e-5 and all(b > a for a, b in zip(times, times[1:]))
        assert all(math.isfinite(v) for column in columns.values() for v in column)

    guarded_command([executable('ngspice'), '-n', '-b', 'bench.cir'], work/'ngspice.log',
                    cwd=work, operation=f'{name} transient delay', timeout=TRANSIENT_HANG_SECONDS,
                    fresh=(wave,), validate=validate)
    return columns


def crossing(wave, probe, threshold, rising, event):
    times, values = wave['time'], wave[probe]
    for i in range(max(1, bisect_left(times, event - RAMP_PS/2)), bisect_left(times, event+500)):
        a, b = values[i-1:i+1]
        if (rising and a < threshold <= b) or (not rising and a > threshold >= b):
            return times[i-1]+(times[i]-times[i-1])*(threshold-a)/(b-a)
    raise ValueError(f'Missing edge on {probe} at {event} ps')


def timing(wave, pin, output, event, input_rises, output_rises, voltage):
    def at(level):
        return crossing(wave, f'v({output})', voltage*level, output_rises, event)
    trigger = crossing(wave, f'v({pin})', voltage/2, input_rises, event)
    return dict(delay_ps=at(.5)-trigger, transition_ps=abs(at(.8)-at(.2)))


def input_cap(wave, pin, event, voltage):
    # Single rising edge, signed integral of current into the DUT in fF.
    times, current = wave['time'], wave[f'i(V{pin})']
    left, right = (bisect_left(times, event+d) for d in (-80, 180))
    delta = wave[f'v({pin})'][right] - wave[f'v({pin})'][left]
    assert abs(delta-voltage) < 1e-6, f'Incomplete rising ramp at {pin}'
    charge = -sum((current[i]+current[i-1])*(times[i]-times[i-1])/2
                  for i in range(left+1, right+1))
    value = charge*1000/voltage
    assert value > 0, f'Nonpositive input capacitance at {pin}'
    return value


def storage(name, netlist, load, work):
    ports = topology(name)[0]
    stimuli = {'CLK': (0, CLOCK), 'D': (0, DATA)}
    expectations = CAPTURE
    if 'RN' in ports:
        stimuli['RN'] = (1, RESET)
        expectations += RESET_CAPTURE
    probes = ['v(Q)', *(f'v({p})' for p in stimuli), *(f'i(V{p})' for p in stimuli)]
    stop = 6400
    wave = transient(name, netlist, ports, stimuli, stop, 'tt', load, probes, work)
    # Without reset, all later rising edges capture the held one.
    assert storage_agrees(wave['time'], wave['v(Q)'], expectations, stop), 'Storage sequence failed'
    wrong = ((400, 0), (1400, 0), *expectations[2:])
    assert not storage_agrees(wave['time'], wave['v(Q)'], wrong, stop), 'Missed wrong capture'
    return dict(timing={edge: timing(wave, 'CLK', 'Q', event, True, edge=='rise', 1)
                        for edge, event in [('rise', 1400), ('fall', 2400)]},
                input_ff={p: input_cap(wave, p, {'CLK': 1400, 'D': 1000, 'RN': 4100}[p], 1)
                          for p in stimuli}, expected_q=expectations, wrong_capture='detected')


def combinational(name, netlist, ports, load, corner, work, *, internal=()):
    voltage = corner_conditions(corner)[0]
    positive = name.startswith(('BUF', 'DLY'))
    side = int(name.startswith('NAND'))
    timings, caps, nodes = {}, {}, {}
    for pin in ports[:-3]:
        stimuli = {p: (side, ()) for p in ports[:-3]}
        stimuli[pin] = (0, (600, 1200))
        probes = ['v(Y)', f'v({pin})', f'i(V{pin})', *(f'v(xdut.{n})' for n in internal)]
        wave = transient(name, netlist, ports, stimuli, 1700, corner, load, probes, work/pin)
        caps[pin] = input_cap(wave, pin, 600, voltage)
        timings[pin] = {('rise' if rising == positive else 'fall'):
                        timing(wave, pin, 'Y', event, rising, rising == positive, voltage)
                        for rising, event in ((True, 600), (False, 1200))}
        if internal:
            for n in ('Y', *internal):
                probe = 'v(Y)' if n == 'Y' else f'v(xdut.{n})'
                nodes[n] = [wave[probe][bisect_left(wave['time'], t)] for t in (500, 1100)]
    result = dict(timing=timings, input_ff=caps)
    if internal:
        result['static_volts'] = nodes
    return result
