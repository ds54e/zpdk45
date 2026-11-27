# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Matched inverter stimuli for the installed guarded TT models."""
from examples.analog.sim import benches as analog

SUPPLY_V = 1.0
TEMPERATURE_C = 27
LOAD_F = 5e-15
RAMP_S = 20e-12
START_S = analog.BENCH_SAMPLING['pulse_delay_s']
STOP_S = analog.BENCH_SAMPLING['pulse_period_s']
HIGH_S = STOP_S/2 - RAMP_S
FALL_START_S = START_S + RAMP_S + HIGH_S
MAX_STEP_S = analog.BENCH_SAMPLING['tran_max_step_s']
LEAKAGE = {'leakage_in_0': 0.0, 'leakage_in_1': SUPPLY_V}
ANALYSES = (*LEAKAGE, 'delay')
# Use the same ngspice defaults for both DC analyses.
DC_TOLERANCES = dict(reltol=1e-3, abstol=1e-12, vntol=1e-6, pivrel=1e-3, pivtol=1e-13)
DC_REPEAT_STEP_V = 0.125


def deck(circuits, libraries, pins, analysis, *, repeat=False):
    """Return an ngspice deck and one waveform description per circuit."""
    if analysis not in ANALYSES:
        raise ValueError(f'Unknown inverter bench {analysis}')
    if not circuits or len(pins) != 4 or set(pins) != {'VDD', 'VSS', 'IN', 'OUT'}:
        raise ValueError('Expected at least one inverter circuit with four ports')
    control = ['.control', 'set noaskquit', 'set wr_singlescale', 'set wr_vecnames',
               'set numdgt=17']
    sources = ['VS VSS 0 0']
    options = []
    if analysis == 'delay':
        vin = f'PULSE(0 {SUPPLY_V:g} {START_S:.12g} {RAMP_S:.12g} {RAMP_S:.12g} {HIGH_S:.12g} {STOP_S:.12g})'
        step = MAX_STEP_S/2 if repeat else MAX_STEP_S
        control += [f'tran {step:g} {STOP_S:g} 0 {step:g}']
        scale = 'time'
        meta = dict(points=None, max_step_s=step)
    else:
        options = ['.options ' + ' '.join(f'{name}={value:g}' for name, value in DC_TOLERANCES.items())]
        rail = LEAKAGE[analysis]
        vin = f'{rail:g}'
        if repeat:
            start = SUPPLY_V - rail
            step = DC_REPEAT_STEP_V if rail > start else -DC_REPEAT_STEP_V
            # The waveform reader expects the scale to start at zero.
            scale = 'sweep_offset_v'
            control += [f'dc VIN {start:g} {rail:g} {step:g}',
                        f'let {scale} = v(in) - {start:g}', f'setscale {scale}']
            meta = dict(points=round(SUPPLY_V/DC_REPEAT_STEP_V)+1, sweep_step_v=step)
        else:
            scale = 'op_index'
            control += ['op', 'let op_index = 0', 'setscale op_index']
            meta = dict(points=1)
    sources.append(f'VIN IN VSS {vin}')
    control.append('let input_v = v(in)')
    waveforms = {}
    for index, cell in enumerate(circuits, 1):
        sources += [f'VDD{index} VDD{index} VSS {SUPPLY_V:g}', f'CLOAD{index} OUT{index} VSS {LOAD_F:g}']
        nets = {'VDD': f'VDD{index}', 'OUT': f'OUT{index}', 'VSS': 'VSS', 'IN': 'IN'}
        sources.append(' '.join([f'XDUT{index}', *(nets[pin] for pin in pins), cell]))
        filename = f'wave{index}.dat'
        output = f'output{index}_v'
        control.append(f'let {output} = v(out{index})')
        columns = [scale, 'input_v', output]
        if analysis in LEAKAGE:
            supply = f'supply{index}_a'
            control.append(f'let {supply} = -vdd{index}#branch')
            columns.append(supply)
        control.append(f'wrdata {filename} ' + ' '.join(columns[1:]))
        waveforms[cell] = dict(meta, bench='hvt_inverter', analysis=analysis,
                               columns=columns, file=filename)
    control += ['quit 0', '.endc']
    text = '\n'.join(['* Matched inverter bench', *libraries, f'.temp {TEMPERATURE_C}', *options,
                      *(circuit.rstrip() for circuit in circuits.values()), *sources,
                      *control, '.end', ''])
    return text, waveforms
