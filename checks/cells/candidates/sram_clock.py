# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exploratory comparison of two-stage buffers for the SRAM clock."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from itertools import product

from checks.common import ROOT, job_budget, write_json
from checks.liberty.oracle import Oracle, checked_netlist, crossing, integral, interpolate
from checks.liberty.sram_clock_load import design_load_ff, read_clock_pins
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.manifest import executable

# BUF_X4 supplies the proposed four-finger output topology for the pilot.
# Stimulus and test capacitor are project choices.
COMPARISON = ('CLKBUF_X2', 'BUF_X4', 'BUF_X8')
CENTERS_PS = (900, 1500, 2100)
SLEWS_PS = (2, 20, 160)


def pulse_metrics(samples, voltage):
    """Measure the two edges of one pulse and both half-cycles at 50%."""
    results, output_crossings = {}, []
    for center, rising in zip(CENTERS_PS, (True, False, True), strict=True):
        after = (center - 200) * 1e-12
        input_crossing = crossing(samples, 1, .5 * voltage, rising, after)
        output_crossing = crossing(samples, 2, .5 * voltage, rising, after)
        output_crossings.append(output_crossing)
        if len(output_crossings) == 3:
            break
        start, stop = (.2, .8) if rising else (.8, .2)
        first = crossing(samples, 2, start * voltage, rising, after)
        last = crossing(samples, 2, stop * voltage, rising, first)
        charge = -integral(samples, 3, after, (center + 300) * 1e-12)
        before_v, after_v = (interpolate(samples, 2, (center + offset) * 1e-12)
                             for offset in (-200, 400))
        low_v, high_v = (before_v, after_v) if rising else (after_v, before_v)
        capacitance = charge * (1 if rising else -1) / voltage * 1e15
        edge = 'rise' if rising else 'fall'
        if capacitance <= 0 or not (low_v <= .2 * voltage < .8 * voltage <= high_v):
            raise ValueError(f'{edge}: input capacitance {capacitance:g} fF, '
                             f'output swing {low_v:g} to {high_v:g} V at {voltage:g} V')
        results[edge] = dict(
            delay_ps=(output_crossing - input_crossing) * 1e12,
            transition_ps=(last - first) * 1e12, input_ff=capacitance,
            low_v=low_v, high_v=high_v)
    rise, fall, next_rise = output_crossings
    high, low = (fall-rise) * 1e12, (next_rise-fall) * 1e12
    return dict(edges=results, high_ps=high, low_ps=low, period_ps=high+low,
                high_width_distortion_ps=high-(CENTERS_PS[1]-CENTERS_PS[0]))


def pilot(work, wire_ff):
    sram = ROOT/'build/pdk/libs.ref/zpdk45_sram/liberty'
    pins = read_clock_pins(sram)
    design = design_load_ff(pins, wire_ff)
    loads = sorted({24, design, 28, 32})
    work.mkdir(parents=True, exist_ok=True)
    (work/'pilot.json').unlink(missing_ok=True)
    kit = ROOT/'build/pdk'
    models = kit/'libs.tech/ngspice'
    generated = {}
    for name in COMPARISON:
        netlist = cdl(build(name))
        installed = kit/'libs.ref/zpdk45_std/cdl'/(name+'.cdl')
        if netlist != installed.read_text():
            raise ValueError(f'{name}: installed CDL differs from the generator')
        generated[name] = netlist

    for corner in CORNERS:
        receiver = pins[corner]
        if not (receiver.high_ps < 600 and receiver.low_ps < 600 and receiver.period_ps < 1200):
            raise ValueError(f'{corner}: clock pilot source waveform violates the SRAM limits')

    def run(point):
        corner, name, slew, load = point
        voltage, temperature, _ = CORNERS[corner]
        model = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
        directory = work/corner/name/f'{slew:g}ps-{loads.index(load)}'
        directory.mkdir(parents=True, exist_ok=True)
        (directory/(name+'.cdl')).write_text(checked_netlist(generated[name]))
        (directory/model).write_bytes((models/model).read_bytes())
        oracle = Oracle(directory, executable('ngspice'), voltage, temperature, model, corner)
        source = oracle.wave(0, list(zip(CENTERS_PS, (1, 0, 1), strict=True)), slew)
        wave = oracle.capture(name, ('A',), 'Y', {'A': source}, load, 'A', 'pilot',
                              stop=2.5e-9, step_ps=.1)
        try:
            metrics = pulse_metrics(wave, voltage)
        except ValueError as exc:
            metrics = {'waveform_failure': str(exc)}
        return dict(corner=corner, voltage_v=voltage, temperature_c=temperature, master=name,
                    source_slew_ps=slew, load_ff=load, **metrics,
                    deck_sha256=sha256((directory/'pilot.cir').read_bytes()).hexdigest())

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        observations = list(pool.map(run, product(CORNERS, COMPARISON, SLEWS_PS, loads)))
    write_json(work/'pilot.json', dict(wire_ff=wire_ff, design_load_ff=design,
                                      observations=observations))
    print(f'SRAM clock pilot completed {len(observations)} observations', flush=True)
