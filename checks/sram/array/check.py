#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract the storage array and probe its addressed schematic at nominal TT."""
from bisect import bisect_left, bisect_right
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, main, single_thread_env
from checks.mixed.execution import timed_command, timed_run
from checks.io.spice import bind_models
from examples.sram.bit.bench import pulse
from examples.sram.bit.measure import load_samples, stored_bit
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.core.array import Array
from generators.sram.core.schematic import render
from tools import zpdk45_lvs as lvs

REFERENCE = ROOT/'checks/sram/core/reference.cdl'
# Nominal schematic probe, in ps. Project stimulus, independent of the
# internal clock taps. Drive unlike bits as well as both equal-data words.
PERIOD = 1200
WRITES = ((0, 2), (1, 0), (2, 3), (3, 1))
READS = (2, 0, 3, 1)
OPERATIONS = [*WRITES, *((row, None) for row in READS)]
DECK_HANG_GUARD_S = 180
VERSION_HANG_GUARD_S = 60


def transient(work, name, schematic, operations, *, crossed_data=False):
    contract = load_contract()
    starts = [i * PERIOD for i in range(len(operations))]
    clock = pulse([(t+200, t+800) for t in starts], 1)
    sources = [f'Vclk clk 0 {clock}', 'Vcs cs 0 1']
    for pin, levels in (
        ('we', [int(data is not None) for _, data in operations]),
        *((f'a{b}', [row >> b & 1 for row, _ in operations]) for b in range(2)),
        *((f'd{b}', [(data or 0) >> b & 1 for _, data in operations]) for b in range(2)),
    ):
        intervals = [(t+30, t+350) for t, high in zip(starts, levels, strict=True) if high]
        sources.append(f'V{pin} {pin} 0 {pulse(intervals, 1)}')
    data_pins = 'd0 d1 y0 y1' if crossed_data else 'd1 d0 y1 y0'
    pins = f'clk cs we a1 a0 {data_pins} vdd 0'
    nodes = [*(f'xdut.wl{r}' for r in range(4)), 'y0', 'y1',
             *(f'xdut.xarray.{q}{r}{b}' for r in range(4) for b in range(2) for q in ('q', 'qb'))]
    probes = [f'v({n})' for n in nodes]
    stop = len(operations)*PERIOD
    data_path = work/(name + '.dat')
    data_path.unlink(missing_ok=True)
    deck = work/(name + '.cir')
    deck.write_text('\n'.join([
        'Addressed SRAM schematic at TT', f'.lib "{ROOT}/models/lib/zpdk45_mc.lib" tt',
        '.temp 27', 'Vdd vdd 0 1', bind_models(schematic),
        f"Xdut {pins} {contract.data['master']}", *sources, '.control',
        'set wr_singlescale', 'set wr_vecnames', 'set numdgt=15',
        'save ' + ' '.join(probes), f'tran 4p {stop}p 0 4p',
        f'wrdata {data_path.name} ' + ' '.join(probes), 'quit', '.endc', '.end', '']))
    timed_command([executable('ngspice'), '-n', '-b', deck.name], work/(name+'.log'),
                  mode='array', cwd=work, timeout=DECK_HANG_GUARD_S, extra_env=single_thread_env({}))
    times, volts = load_samples(data_path, 'time', probes, 0, stop*1e-12)
    return [t*1e12 for t in times], {n: volts[p] for n, p in zip(nodes, probes, strict=True)}


def wordlines(times, volts, cycle, address):
    """Require the selected plateau and reject any unselected pulse in the cycle."""
    start = cycle*PERIOD
    active = []
    lo = bisect_left(times, start)
    hi = bisect_right(times, start+PERIOD)
    for row in range(4):
        trace = volts[f'xdut.wl{row}']
        if max(trace[lo:hi]) > .2:
            active.append(row)
    assert active == [address], f'address {address}: active physical wordlines {active}'
    wl = volts[f'xdut.wl{address}']
    assert max(wl[lo:bisect_right(times, start+195)]) <= .2, f'WL{address} active before clock'
    assert min(wl[bisect_left(times, start+600):bisect_right(times, start+750)]) >= .8, (
        f'address {address}: selected wordline did not reach high')
    assert max(wl[bisect_left(times, start+1100):hi]) <= .2, f'WL{address} did not release'
    return active[0]


def check_storage(volts, sample, cycle, row, word):
    for b in range(2):
        q, qb = (volts[f'xdut.xarray.{n}{row}{b}'][sample] for n in ('q', 'qb'))
        assert stored_bit(q, qb, 1) == (word >> b & 1), (
            f'cycle {cycle}, physical Q{row}{b}: {q:g} V, QB{row}{b}: {qb:g} V')


def read_outputs(volts, sample, row, word):
    result = [volts[f'y{b}'][sample] for b in range(2)]
    for b, voltage in enumerate(result):
        high = word >> b & 1
        assert (voltage >= .8 if high else voltage <= .2), (
            f'read row {row}, DOUT[{b}]={voltage:g} V, expected {high}')
    return result


def physical_array(model, work, reference=REFERENCE):
    import klayout.db as db

    array = work/'array.gds'
    model.write_gds(array)
    app = executable('klayout')
    report = work/'array.lvsdb'
    assert lvs.run_mixed(array, reference, report, app, model.master) == 0, (
        'Tapped storage array differs from physical row/column intent')
    database = db.LayoutVsSchematic()
    database.read(str(report))
    devices = list(database.netlist().top_circuit().each_device())
    sites = model.contract.data['words'] * model.contract.data['bits_per_word']
    assert len(devices) == 6*sites, f'Expected {sites} six-transistor sites'

    # Exchange only the labels on two physical rows in the emitted GDS.
    layout = db.Layout()
    layout.read(str(array))
    metal1 = model.tech.layers['metal1']
    labels = layout.top_cell().shapes(layout.layer(metal1['gds_layer'], metal1['purposes']['label']))
    swapped_names = {'WL0': 'WL1', 'WL1': 'WL0'}
    swapped_labels = [shape for shape in labels.each()
                      if shape.is_text() and shape.text_string in swapped_names]
    assert sorted(shape.text_string for shape in swapped_labels) == sorted(swapped_names), (
        'Expected one label each for WL0 and WL1')
    for shape in swapped_labels:
        shape.text_string = swapped_names[shape.text_string]
    swapped = work/'swapped_wl.gds'
    layout.write(str(swapped))
    swapped_lvs = lvs.run_mixed(swapped, reference, work/'swapped_wl.lvsdb', app, model.master)
    assert swapped_lvs == 1, 'Expected LVS mismatch for swapped WL0 and WL1 labels'
    return len(devices), swapped_lvs


def run(work):
    import klayout.db as db

    version = timed_run([executable('ngspice'), '--version'], work/'ngspice-version.log', mode='version',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    storage_mos, swapped_lvs = physical_array(Array(), work)

    schematic = render()
    (work/'core.cdl').write_text(schematic)
    times, volts = transient(work, 'address', schematic, OPERATIONS)
    state, selected, outputs = {}, [], []
    for cycle, (address, data) in enumerate(OPERATIONS):
        selected.append(wordlines(times, volts, cycle, address))
        sample = bisect_left(times, cycle*PERIOD + 1100)
        if data is not None:
            state[address] = data
        for row, word in state.items():
            check_storage(volts, sample, cycle, row, word)
        if data is None:
            outputs.append(read_outputs(volts, sample, address, state[address]))
    assert selected[:4] == list(range(4)) and sorted(selected[4:]) == list(range(4))
    assert sorted(state.values()) == list(range(4)), 'Expected all four two-bit words in storage'
    assert len(outputs) == 4, 'Missing four addressed readbacks'

    # Feed the row-2 minterm to the row-3 driver as well. Probe the same
    # physical nets with the same one-hot judgement as the good circuit.
    old = 'ACCESS A1_Q A0_Q WL3'
    assert schematic.count(old) == 1, 'Missing row-3 decode gate'
    aliased = schematic.replace(old, 'ACCESS A1_Q A0_B WL3')
    t, v = transient(work, 'alias', aliased, [(2, 3)])
    try:
        wordlines(t, v, 0, 2)
    except AssertionError as exc:
        assert str(exc) == 'address 2: active physical wordlines [2, 3]', str(exc)
        detected = str(exc)
    else:
        raise AssertionError('Decode alias escaped the physical wordline check')
    at = bisect_left(t, 650)
    alias_volts = [v[f'xdut.wl{r}'][at] for r in range(4)]
    assert max(alias_volts[:2]) <= .2 and min(alias_volts[2:]) >= .8, (
        f'Expected WL2 and WL3 high together at address 2: {alias_volts}')

    # Crossing both buses preserves the external readback of an unequal word.
    # The physical storage probe must still see the bits in the wrong columns.
    address, data = WRITES[0]
    t, v = transient(work, 'crossed_data', schematic, [(address, data), (address, None)],
                     crossed_data=True)
    for cycle in range(2):
        wordlines(t, v, cycle, address)
    crossed_readback = read_outputs(v, bisect_left(t, PERIOD + 1100), address, data)
    sample = bisect_left(t, 1100)
    check_storage(v, sample, 0, address, ((data & 1) << 1) | (data >> 1))
    try:
        check_storage(v, sample, 0, address, data)
    except AssertionError as exc:
        assert str(exc).startswith(f'cycle 0, physical Q{address}0: '), str(exc)
        crossed_storage = str(exc)
    else:
        raise AssertionError('Crossed DIN and DOUT escaped the physical storage check')

    return dict(counts=dict(storage_mos=storage_mos, writes=len(state), reads=len(outputs),
                            negative_controls=3),
                measurements=dict(contract_sha256=load_contract().sha256, wordlines=selected,
                                  dout_volts_lsb_first=outputs, decode_alias=detected,
                                  alias_wl_volts=alias_volts, swapped_wl_lvs_exit=swapped_lvs,
                                  crossed_data_storage=crossed_storage,
                                  crossed_data_dout_volts_lsb_first=crossed_readback),
                tool_versions=dict(klayout=db.__version__, ngspice=re.search(r'ngspice-([\d.]+)', version)[1]))


if __name__ == '__main__':
    sys.exit(main('sram/array', run))
