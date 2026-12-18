# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the installed logic pads with the kit's transistor and diode models."""
from bisect import bisect_left
from math import isfinite
import re

from checks.common import guarded_spice_command
from generators.io.views import LIBRARY
from generators.klayout.manifest import executable
from generators.klayout.release import kit_version


CORNERS = ('tt', 'ss', 'ff', 'fs', 'sf')
VDD = 1.0
TEMPERATURE_C = 27
CORE_LOAD_FF = 10
PAD_LOAD_PF = 2
DRIVE_CURRENT_UA = 100
DRIVER_LEVEL_SIGNALS = ('v(outlo)', 'v(outhi)', 'v(bilo)', 'v(bihi)')
CLAMP_RESISTANCE_OHM = 10_000
CLAMP_CURRENT_BAND_NA = (40, 60)
# Project bands around the typical baseline junction currents after removing
# ngspice's default GMIN contribution. It dominates the driven IO_OUT result.
NGSPICE_GMIN_S = 1e-12
DRIVER_CLAMP_CURRENT_BANDS_NA = {
    'IO_OUT': {'below': (2e-8, 3e-8), 'above': (4e-8, 6e-8)},
    'IO_BIDIR': {'below': (0.04, 0.06), 'above': (0.085, 0.125)},
}
RELEASE_RESISTANCE_OHM = 5_000
TURN_OFF_CURRENT_FRACTION = 0.10
STEP_PS = 10
INPUT_EDGE_PS = 100
RECEIVER_DC_SWEEP = (0, VDD, .005)
RECEIVER_TRANSIENT_SIGNALS = ('v(pad)', 'v(yin)', 'v(ybi)')


def bind_models(cdl):
    """Bind drawn MOS devices to the kit's guarded transistor subcircuits."""
    return re.sub(r'(?m)^M(\S+)( .*? )([np]fet_core)(?= )', r'X\1\2\3_x', cdl)


def _read_wrdata(data, name, analysis, signals):
    lines = data.read_text().splitlines()
    assert lines, f'{name}: missing wrdata header'
    header, *rows = lines
    tokens = header.lower().split()
    if analysis.split(maxsplit=1)[0] == 'tran':
        assert tokens[:1] == ['time'], f"{name}: expected transient scale 'time' in header {header!r}"
    assert tokens[1:] == list(signals), (name, header)
    if analysis == 'op':
        assert len(rows) == 1, f'{name}: expected one operating-point data row, got {len(rows)}'
    vectors = tuple(zip(*(tuple(map(float, row.split())) for row in rows), strict=True))
    assert len(vectors) == 1 + len(signals) and all(
        isfinite(value) for vector in vectors for value in vector), name
    return vectors


# The ngspice logic-pad enable transient took 0.691 s in an earlier run,
# including launcher startup.
PAD_SPICE_HANG_SECONDS = 60


class Spice:
    def __init__(self, work, pdk, corner, cdl):
        self.work = work
        self.corner = corner
        self.kit_version = kit_version(pdk/'tech')
        self.work.mkdir(parents=True, exist_ok=True)
        models = pdk/'libs.tech/ngspice'
        mos = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
        self.header = (f'Predictive IO pads at {corner}\n.lib "{models/mos}" {corner}\n'
                       f'.lib "{models/"zpdk45_passive.lib"}" typ\n.include cells.cdl\n'
                       f'.temp {TEMPERATURE_C}\n.options tnom=27\nVDD VDD 0 {VDD}\n')
        (self.work/'cells.cdl').write_text(bind_models(cdl))

    def run(self, name, circuit, analysis, signals, *, save=()):
        data = self.work/f'{name}.dat'
        deck = self.work/f'{name}.cir'
        saved = 'save all ' + ' '.join(save) + '\n' if save else ''
        deck.write_text(self.header + circuit + '\n.control\nset noaskquit\n'
                        'set wr_singlescale\nset wr_vecnames\nset numdgt=15\n'
                        f'{saved}{analysis}\nwrdata {data.name} ' + ' '.join(signals) +
                        '\nquit\n.endc\n.end\n')
        result = guarded_spice_command([executable('ngspice'), '-n', '-b', deck.name], self.work/f'{name}.log',
                                       cwd=self.work, timeout=PAD_SPICE_HANG_SECONDS, fresh=(data,))
        log = result.stdout + result.stderr
        assert not re.search(r'error|failed|aborted|timestep too small', log, re.I), (
            f'{name}: ngspice reported a failed analysis')
        return _read_wrdata(data, name, analysis, signals)

    def transient(self, name, circuit, stop_ns, signals):
        t, *vectors = self.run(name, circuit, f'tran {STEP_PS}p {stop_ns}n 0 {STEP_PS}p', signals)
        assert abs(t[0]) < 1e-18 and abs(t[-1]-stop_ns*1e-9) < 1e-17, name
        assert all(0 < right-left <= STEP_PS*1.000001e-12
                   for left, right in zip(t, t[1:])), f'{name}: wrong transient step'
        return tuple(value*1e9 for value in t), *vectors


def pulse(node, delay_ns, high_ns):
    return (f'V{node} {node} 0 DC 0 PULSE(0 {VDD} {delay_ns}n {INPUT_EDGE_PS}p '
            f'{INPUT_EDGE_PS}p {high_ns}n 1u)')


def crossing(axis, trace, level, edge, start, end):
    """Find the unique threshold crossing in the specified edge window."""
    sign = 1 if edge == 'rise' else -1
    first = max(0, bisect_left(axis, start)-1)
    last = min(len(axis)-1, bisect_left(axis, end))
    hits = [x + (x2-x)*(level-y)/(y2-y)
            for x, x2, y, y2 in zip(axis[first:last], axis[first+1:last+1],
                                    trace[first:last], trace[first+1:last+1], strict=True)
            if sign*(y-level) < 0 <= sign*(y2-level)]
    assert len(hits) == 1 and start <= hits[0] <= end, (
        f'Expected one {edge} crossing of {level:g} between {start:g} and {end:g}. Found {hits}.')
    return hits[0]


def data_timing(t, stimulus, trace, rise, fall, *, measure_edges=False):
    result = {}
    for edge, (start, end) in (('rise', rise), ('fall', fall)):
        launch = crossing(t, stimulus, VDD/2, edge, start, end)
        arrive = crossing(t, trace, VDD/2, edge, start, end)
        result[f'delay_{edge}_ns'] = arrive - launch
        if measure_edges:
            low, high = (0.1*VDD, 0.9*VDD) if edge == 'rise' else (0.9*VDD, 0.1*VDD)
            result[f'edge_{edge}_ns'] = (crossing(t, trace, high, edge, start, end)
                                         - crossing(t, trace, low, edge, start, end))
    return result


def logic_levels(low, high, label):
    # Project functional bounds. The exact voltages and timings are observations.
    assert low < .2*VDD and high > .8*VDD, f'{label}: expected logic low and high, got {low:g}, {high:g}'


def _check_receiver_dc_grid(pad):
    start, stop, step = RECEIVER_DC_SWEEP
    samples = round((stop-start)/step) + 1
    assert len(pad) == samples, f'Receiver DC grid: expected {samples} samples, got {len(pad)}'
    for index, voltage in enumerate(pad):
        expected = start + index*step
        assert abs(voltage-expected) < 1e-9, (
            f'Receiver DC grid: sample {index} expected {expected:.15g} V, got {voltage:.15g} V')


def _measure_receivers(spice):
    circuit = (pulse('pad', 1, 3) +
               f'\nXin 0 VDD pad yin IO_IN\nXbi 0 VDD pad 0 0 ybi IO_BIDIR\n'
               f'Cin yin 0 {CORE_LOAD_FF}f\nCbi ybi 0 {CORE_LOAD_FF}f')
    start, stop, step = RECEIVER_DC_SWEEP
    pad, *transfer = spice.run('receiver-dc', circuit, f'dc Vpad {start} {stop} {step}',
                               RECEIVER_TRANSIENT_SIGNALS[1:])
    _check_receiver_dc_grid(pad)
    results = {}
    for name, dc in zip(('IO_IN', 'IO_BIDIR'), transfer, strict=True):
        logic_levels(dc[0], dc[-1], f'{name} receiver')
        results[name] = {'threshold_v': crossing(pad, dc, VDD/2, 'rise', 0, VDD+1e-12)}
    t, driven, *waveforms = spice.transient('receiver-transient', circuit, 7, RECEIVER_TRANSIENT_SIGNALS)
    for name, y in zip(results, waveforms, strict=True):
        results[name].update(data_timing(t, driven, y, (.9, 4), (4.05, 7)))
    return results, pad


def receivers(spice):
    results, _ = _measure_receivers(spice)
    return results


def drivers(spice):
    circuit = (pulse('a', 1, 25) +
               f'\nXout 0 VDD pout a IO_OUT\nXbi 0 VDD pbi a VDD ybi IO_BIDIR\n'
               f'Cout pout 0 {PAD_LOAD_PF}p\nCbi pbi 0 {PAD_LOAD_PF}p'
               f'\nCy ybi 0 {CORE_LOAD_FF}f')
    t, driven, out, bidir = spice.transient('driver-transient', circuit, 55,
                                          ('v(a)', 'v(pout)', 'v(pbi)'))
    dc = []
    for name, tag in (('IO_OUT', 'out'), ('IO_BIDIR', 'bi')):
        for level, control, direction in (('lo', '0', '-'), ('hi', 'VDD', '')):
            node = tag+level
            enable = f' VDD y{node}' if name == 'IO_BIDIR' else ''
            dc += [f'X{node} 0 VDD {node} {control}{enable} {name}',
                   f'I{node} {node} 0 {direction}{DRIVE_CURRENT_UA}u']
    _, out_lo, out_hi, bi_lo, bi_hi = spice.run(
        'driver-levels', '\n'.join(dc), 'op', DRIVER_LEVEL_SIGNALS)
    results = {}
    for name, waveform, lo, hi in (('IO_OUT', out, out_lo, out_hi), ('IO_BIDIR', bidir, bi_lo, bi_hi)):
        logic_levels(lo[0], hi[0], f'{name} loaded driver')
        results[name] = dict(vol_v=lo[0], voh_v=hi[0],
                             **data_timing(t, driven, waveform, (.9, 26), (26.05, 55),
                                           measure_edges=True))
    return results


def enable(spice, *, inverted=False):
    oe = 'oe_wrong' if inverted else 'oe'
    wrong = '\nBwrong oe_wrong 0 V=V(VDD)-V(oe)' if inverted else ''
    circuit = (pulse('oe', 2, 35) + wrong +
               f'\nXhi 0 VDD hi VDD {oe} yhi IO_BIDIR'
               f'\nXlo 0 VDD lo 0 {oe} ylo IO_BIDIR'
               f'\nRlo lo VDD {RELEASE_RESISTANCE_OHM}\nRhi hi 0 {RELEASE_RESISTANCE_OHM}'
               f'\nChi hi 0 {PAD_LOAD_PF}p\nClo lo 0 {PAD_LOAD_PF}p'
               f'\nCyhi yhi 0 {CORE_LOAD_FF}f\nCylo ylo 0 {CORE_LOAD_FF}f')
    t, stimulus, hi, lo = spice.transient('enable', circuit, 85, ('v(oe)', 'v(hi)', 'v(lo)'))
    on = bisect_left(t, 36)
    logic_levels(hi[0], lo[0], 'IO_BIDIR release at OE low')
    logic_levels(lo[on], hi[on], 'IO_BIDIR drive at OE high')
    logic_levels(hi[-1], lo[-1], 'IO_BIDIR release after OE falls')
    begin = crossing(t, stimulus, VDD/2, 'rise', 1.9, 36)
    end = crossing(t, stimulus, VDD/2, 'fall', 37.05, 85)
    return dict(
        drive_high_ns=crossing(t, hi, VDD/2, 'rise', 1.9, 36) - begin,
        drive_low_ns=crossing(t, lo, VDD/2, 'fall', 1.9, 36) - begin,
        pull_high_to_low_ns=crossing(t, hi, VDD/2, 'fall', 37.05, 85) - end,
        pull_low_to_high_ns=crossing(t, lo, VDD/2, 'rise', 37.05, 85) - end)


def turn_off(spice):
    # Hold each pad at the opposite rail so its enabled driver carries current.
    fall_ns, stop_ns = 2, 3
    edge_end_ns = fall_ns + INPUT_EDGE_PS/1000
    circuit = (f'Voe oe 0 PWL(0 {VDD} {fall_ns}n {VDD} {edge_end_ns:g}n 0)'
               f'\nVpad0 pad0 0 0\nVpad1 pad1 0 {VDD}'
               '\nXup 0 VDD pad0 VDD oe yup IO_BIDIR'
               '\nXdown 0 VDD pad1 0 oe ydown IO_BIDIR'
               f'\nCyup yup 0 {CORE_LOAD_FF}f\nCydown ydown 0 {CORE_LOAD_FF}f')
    t, oe, up, down = spice.transient('driver-turn-off', circuit, stop_ns,
                                     ('v(oe)', 'i(vpad0)', 'i(vpad1)'))
    start = crossing(t, oe, VDD/2, 'fall', fall_ns, stop_ns)
    results = {}
    for device, trace, sign in (('pull_up', up, 1), ('pull_down', down, -1)):
        current = tuple(sign*i for i in trace)
        threshold = TURN_OFF_CURRENT_FRACTION * current[0]
        assert abs(current[-1]) < threshold, f'IO_BIDIR {device}: expected enabled and disabled currents'
        end = crossing(t, current, threshold, 'fall', fall_ns, stop_ns)
        results[f'turn_off_{device}_ns'] = end - start
    return results


def leakage_and_clamps(spice):
    circuit, vectors, diode_vectors = [], [], []
    # For BSIM4, ibd measures the drain-bulk junction and id measures the channel.
    device, observable = ('m', 'ibd') if spice.kit_version >= (6, 0) else ('d', 'id')
    for data, a in (('0', '0'), ('1', 'VDD')):
        for rail, v in (('0', '0'), ('1', 'VDD')):
            tag = f'z{data}{rail}'
            circuit += [f'V{tag} {tag} {v} 0', f'X{tag} 0 VDD {tag} {a} 0 y{tag} IO_BIDIR']
            vectors.append(f'i(v{tag})')
    tags = {'IO_IN': 'in', 'IO_OUT': 'out', 'IO_BIDIR': 'bi'}
    for name, tag in tags.items():
        for side, supply, forced in (('lo', '0', '-0.5'), ('hi', 'VDD', '0.5')):
            node = tag+side
            if name == 'IO_IN':
                ports = f'y{node}'
            elif name == 'IO_OUT':
                ports = supply
            else:
                ports = f'0 0 y{node}'
            circuit += [f'V{node} s{node} {supply} {forced}',
                        f'R{node} s{node} {node} {CLAMP_RESISTANCE_OHM}',
                        f'X{node} 0 VDD {node} {ports} {name}']
            diode = 'vss' if side == 'lo' else 'vdd'
            current = f'@{device}.x{node}.xclamp_{diode}.{device}_junction[{observable}]'
            vectors += [f'v({node})', f'i(v{node})', current]
            diode_vectors.append(current)
    op = spice.run('pad-currents', '\n'.join(circuit), 'op', vectors, save=diode_vectors)
    values = iter(vector[0] for vector in op[1:])
    # ngspice reports source current flowing back into its positive terminal.
    leakage = {f'a{a}_pad{p}_a': -next(values) for a in (0, 1) for p in (0, 1)}
    assert all(abs(i) < 1e-6 for i in leakage.values()), f'IO_BIDIR pad is driving with OE low: {leakage}'
    clamps = {}
    for name in tags:
        by_rail = {}
        for side, rail, sign in (('below', 0, -1), ('above', VDD, 1)):
            voltage, source, diode = (next(values) for _ in range(3))
            drop = sign*(voltage-rail)
            assert 0 < drop < .5, (name, side, voltage)
            assert 0 < -sign*source <= .5/CLAMP_RESISTANCE_OHM and diode > 0, (
                name, side, source, diode)
            if spice.corner == 'tt':
                if name == 'IO_IN':
                    low, high = CLAMP_CURRENT_BAND_NA
                    diode_na = diode * 1e9
                else:
                    low, high = DRIVER_CLAMP_CURRENT_BANDS_NA[name][side]
                    diode_na = (diode - NGSPICE_GMIN_S*drop) * 1e9
                assert low <= diode_na <= high, (
                    f'{name} {side} clamp current {diode_na:g} nA outside {low}–{high} nA')
            by_rail[side] = dict(pad_v=voltage, source_a=-source, diode_a=diode)
        clamps[name] = by_rail
    return leakage, clamps


def reject(function, expected):
    try:
        function()
    except AssertionError as exc:
        assert expected in str(exc), str(exc)
        return str(exc)
    raise AssertionError(f'Transistor bench missed the fault: {expected}')


def characterize(out, pdk, library):
    cdl = (library/'cdl'/f'{LIBRARY}.cdl').read_text()
    results = {}
    controls = {}
    for corner in CORNERS:
        spice = Spice(out/corner, pdk, corner, cdl)
        rx, pad = _measure_receivers(spice)
        if corner == 'tt':
            faulty_pad = list(pad)
            midpoint = len(faulty_pad)//2
            faulty_pad[midpoint] = faulty_pad[midpoint-1]
            controls['receiver_dc_grid'] = reject(lambda: _check_receiver_dc_grid(faulty_pad),
                                                  f'Receiver DC grid: sample {midpoint} expected')
            waveform = spice.work/'receiver-transient.dat'
            wrong_scale = out/'receiver-transient-wrong-scale.dat'
            wrong_scale.write_bytes(re.sub(rb'^([ \t]*)time(?=\s)', rb'\g<1>frequency',
                                           waveform.read_bytes(), count=1, flags=re.I))
            controls['receiver_transient_scale'] = reject(
                lambda: _read_wrdata(wrong_scale, 'receiver-transient', 'tran', RECEIVER_TRANSIENT_SIGNALS),
                "receiver-transient: expected transient scale 'time'")
        tx = drivers(spice)
        if corner == 'tt':
            header, row = (spice.work/'driver-levels.dat').read_text().splitlines()
            duplicate = out/'duplicate-driver-levels.dat'
            duplicate.write_text(f'{header}\n{row}\n{row}\n')
            controls['duplicate_driver_level_row'] = reject(
                lambda: _read_wrdata(duplicate, 'driver-levels', 'op', DRIVER_LEVEL_SIGNALS),
                'driver-levels: expected one operating-point data row, got 2')
        delays = {**enable(spice), **turn_off(spice)}
        leakage, clamps = leakage_and_clamps(spice)
        results[corner] = dict(receivers=rx, drivers=tx, enable=delays,
                               leakage=leakage, clamps=clamps)

    # The controls use the same functional assertions and stimulus.
    inverted = Spice(out/'inverted-enable', pdk, 'tt', cdl)
    receiver = (library/'cdl/IO_IN.cdl').read_text()
    single_stage, removed_count = re.subn(r'(?m)^MCORE_\S+.*\n', '', receiver)
    assert cdl.count(receiver) == 1 and removed_count == 2, 'Cannot remove one receiver stage'
    removed_cdl = cdl.replace(receiver, single_stage.replace(' RXB ', ' Y '))
    removed = Spice(out/'missing-input-stage', pdk, 'tt', removed_cdl)
    controls.update(
        inverted_enable=reject(lambda: enable(inverted, inverted=True), 'release at OE low'),
        missing_input_stage=reject(lambda: receivers(removed), 'IO_IN receiver'),
    )
    for name, side, key in (
        ('IO_IN', 'below', 'weak_clamp_below'),
        ('IO_IN', 'above', 'weak_clamp_above'),
        ('IO_BIDIR', 'below', 'weak_bidir_clamp_below'),
        ('IO_OUT', 'above', 'weak_out_clamp_above'),
    ):
        rail = 'VSS' if side == 'below' else 'VDD'
        nominal = (library/'cdl'/f'{name}.cdl').read_text()
        weak, count = re.subn(rf'(?m)^XCLAMP_{rail} .*$', r'\g<0> m=0.001', nominal)
        assert cdl.count(nominal) == count == 1, f'Cannot weaken the {name} {rail} clamp'
        weakened = Spice(out/key.replace('_', '-'), pdk, 'tt', cdl.replace(nominal, weak))
        controls[key] = reject(lambda: leakage_and_clamps(weakened), f'{name} {side} clamp current')
    return dict(conditions=dict(vdd_v=VDD, temp_c=TEMPERATURE_C, passive='typ',
                                max_step_ps=STEP_PS, input_edge_ps=INPUT_EDGE_PS,
                                core_load_ff=CORE_LOAD_FF, pad_load_pf=PAD_LOAD_PF,
                                drive_current_ua=DRIVE_CURRENT_UA,
                                enable_pull_ohm=RELEASE_RESISTANCE_OHM,
                                turn_off_current_fraction=TURN_OFF_CURRENT_FRACTION,
                                clamp_source_resistance_ohm=CLAMP_RESISTANCE_OHM,
                                io_in_clamp_tt_current_band_na=CLAMP_CURRENT_BAND_NA,
                                driver_clamp_tt_current_bands_na=DRIVER_CLAMP_CURRENT_BANDS_NA,
                                driver_clamp_gmin_s=NGSPICE_GMIN_S),
                corners=results, controls=controls)
