# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Transient stimulus for the near and far sites on the loaded column."""

from collections import defaultdict

from examples.sram.bit.bench import SENSE_DELAY_PS, pulse, simulate
from generators.digital.liberty.config import CORNERS

from .circuit import column, line_load


PERIOD_PS = 800
WL_ON = 300
WL_OFF = 600
# Each write pair sets opposite bits, then each read uses the actual sense stage.
# No simulator initial condition supplies either bit.
OPERATIONS = (
    ('write', 0, 0), ('write', 3, 1), ('read', 0, None), ('read', 3, None),
    ('write', 0, 1), ('write', 3, 0), ('read', 0, None), ('read', 3, None),
    ('write', 0, 0), ('write', 3, 1), ('read', 0, None), ('read', 3, None),
)
FAULTS = ('short', 'missing_precharge', 'unselected_wordline')
NODES = ('q0', 'qb0', 'q3', 'qb3', 'bl', 'blb', 'bl0', 'blb0', 'bl3', 'blb3',
         'out', 'out_b', 'wl0', 'wl3', 'pre_b', 'sense', 'wr0', 'wr1')


def stimulus(vdd, fault=None):
    if fault is not None and fault not in FAULTS:
        raise ValueError(f'unknown fault {fault}')
    pulses = defaultdict(list)
    for i, (op, row, bit) in enumerate(OPERATIONS):
        base = i * PERIOD_PS
        start, end = base + WL_ON, base + WL_OFF
        if fault == 'unselected_wordline' and i == 4:
            # Near WL stays high from its write through the following far write.
            end += PERIOD_PS
        pulses[f'wl{row}'].append((start, end))
        if op == 'write':
            pulses[f'wr{bit}'].append((start - 60, base + WL_OFF + 60))
        else:
            if not (fault == 'missing_precharge' and i == 2):
                pulses['pre'].append((base + 25, start - 45))
            pulses['sense'].append((start + SENSE_DELAY_PS + 5, end - 15))
            if fault == 'short' and i == 2:
                pulses['bridge'].append((start, end))

    lines = [f'V{name} {name} 0 {pulse(intervals, vdd)}' for name, intervals in pulses.items()
             if name != 'pre']
    # Active-low precharge control, referred to VDD for inverted polarity.
    lines.append(f'Vpre vdd pre_b {pulse(pulses["pre"], vdd)}')
    if fault == 'short':
        lines += [f'.model bridge_switch SW(Ron=1 Roff=1e15 Vt={vdd/2:g})',
                  'Sbridge bl blb bridge 0 bridge_switch']
    return lines


def waveforms(work, spice, corner, fault=None):
    vdd = CORNERS[corner][0]
    stop = len(OPERATIONS) * PERIOD_PS
    time, values = simulate(spice, work, corner, f'column-{corner}-{fault or "nominal"}',
                            [*column(line_load()), *stimulus(vdd, fault)],
                            f'tran 2p {stop}p 0 2p', [f'v({n})' for n in NODES],
                            'time', 0, stop * 1e-12)
    return [t * 1e12 for t in time], {n: values[f'v({n})'] for n in NODES}
