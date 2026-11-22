# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Render the comparator measurements for the analog README and kit limits."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import json
from textwrap import wrap

from examples.analog.sim import benches, netlist

CORNER_NAMES = dict(tt='typical', ss='slow-slow', ff='fast-fast',
                    fs='fast-slow', sf='slow-fast')
BEGIN = '<!-- Begin generated comparator measurements -->\n'
END = '<!-- End generated comparator measurements -->'


def comparator_lines(expected):
    lo, hi = benches.COMPARATOR_RANGE_V
    supply = float(benches.SUPPLY_V)
    settings = benches.COMPARATOR_SAMPLING
    step_mv = float(benches.COMPARATOR_OFFSET_LIMIT_V)*1000
    rail_fraction = float(benches.COMPARATOR_RAIL_FRACTION)
    slope = float(benches.comparator_slope_v_per_ns())*1000
    clock_ns = float(settings['conversion_ns'])/2**benches.COMPARATOR_BITS
    temp = expected['conditions']['temperature_c']
    measured = expected['measured']
    chosen = expected['comparator_range']
    total_lo, total_hi = (v*1000 for v in chosen['offset_v'])
    delay_lo, delay_hi = (s*1e9 for s in chosen['delay_s'])
    spread_mv = chosen['offset_spread_v']*1000
    static = [measured[name] for name in benches.COMPARATOR_STATIC_INPUTS_V]
    static_offsets = [row['static_offset_v'] for row in static]
    lag_mv = [(measured[name]['offset_v']-offset)*1000
              for name, offset in zip(benches.COMPARATOR_INPUTS_V, static_offsets, strict=True)]
    offset_list = ', '.join(f'{v*1000:+.2f}'.replace('-', '−') for v in static_offsets)
    input_list = ', '.join(f"{row['vin_v']:.2f}" for row in static)
    low_edge, high_edge = (expected['comparator_edges'][end] for end in ('low', 'high'))
    low_pass, low_fail = low_edge['passing'], low_edge['failing']
    high_pass, high_fail = high_edge['passing'], high_edge['failing']

    paragraphs = [
        f'The comparator raises a logic signal as a rising ramp passes the input '
        f'in a {benches.COMPARATOR_BITS}-bit single-slope converter. It has no '
        'hysteresis, offset trim or silicon comparison.',
        f'The chosen input range is {lo:.2f}–{hi:.2f} V at a {supply:g} V supply. '
        f'The example is accepted at the typical corner and {temp} °C only. '
        f'With a {settings["load_fF"]:g} fF load, the ramp crossed that range in '
        f'{settings["conversion_ns"]:g} ns. All {len(benches.comparator_range_points())} inputs '
        f'sampled at {float(benches.COMPARATOR_RANGE_STEP_V)*1000:g} mV intervals produced one '
        'rising transition and reached valid logic levels.',
        'The chosen range leaves margin at both ends. In the same ramp bench '
        f'with {float(benches.COMPARATOR_EDGE_STEP_V)*1000:g} mV input steps, '
        f'the total trip error rose from {low_pass["offset_v"]*1000:.2f} mV at '
        f'{low_pass["vin_v"]:.3f} V to {low_fail["offset_v"]*1000:.2f} mV at '
        f'{low_fail["vin_v"]:.3f} V, beyond the {step_mv:g} mV bound. '
        f'At the high end, the output reached {high_pass["high_v"]:.3f} V at '
        f'{high_pass["vin_v"]:.3f} V. At {high_fail["vin_v"]:.3f} V, the ramp '
        f'ceiling of {supply:g} V left too little headroom for a valid high, '
        f'and the output reached only {high_fail["high_v"]:.3f} V.',
        f'The DC sweep used {float(benches.COMPARATOR_STATIC_STEP_V)*1000:g} mV ramp voltage '
        f'steps and measured static offsets of {offset_list} mV at inputs '
        f'of {input_list} V, respectively. The static offset is the ramp voltage '
        'minus the input voltage at the output midpoint in the DC sweep.',
        'During the ramp, the voltage difference at the output midpoint includes '
        'static offset and lag. At this slope of '
        f'{slope:g} mV/ns, the total equals the delay from input equality '
        'multiplied by the slope. Across the chosen range, the total was '
        f'{total_lo:.2f}–{total_hi:.2f} mV with a spread of {spread_mv:.2f} mV. '
        f'The delay was {delay_lo:.2f}–{delay_hi:.2f} ns, with the longest delay '
        f'taking most of the controller’s {clock_ns:g} ns timing constraint. Lag '
        f'contributed {min(lag_mv):.2f}–{max(lag_mv):.2f} mV at the three DC test inputs.',
        'The project limits require one rising transition, output levels within '
        f'{rail_fraction*100:g}% of each supply rail, and the magnitude and spread of the '
        f'total trip error (static offset plus lag) each within {step_mv:g} mV '
        f'(the ramp rise over the controller’s {clock_ns:g} ns timing constraint).',
    ]
    lines = [line for paragraph in paragraphs for line in [*wrap(paragraph, width=78), '']]
    observations = expected['comparator_corner_observations']
    if observations:
        lines += ['The other corner and temperature runs recorded these cases.', '']
    for row in observations:
        corner = row['corner']
        temperature = str(row['temperature_c']).replace('-', '−')
        values = row['measured']
        label = f'{CORNER_NAMES[corner]} ({corner}), {temperature} °C, input {values["vin_v"]:.2f} V'
        total = values['offset_v']
        if total is None:
            if (values['rising_edges'] == values['falling_edges'] == 0
                    and max(abs(values[k]) for k in ('low_v', 'high_v')) <= supply*rail_fraction):
                detail = f'no transition and the output stayed low ({values["high_v"]:.3f} V at the end).'
            else:
                detail = 'no clean rising transition.'
        else:
            total_mv = f'{total*1000:+.1f}'.replace('-', '−')
            detail = f'total trip error {total_mv} mV, beyond the {step_mv:g} mV bound.'
        lines += wrap(f'- {label} had {detail}', width=78, subsequent_indent='  ')
    return lines + [''] if observations else lines


def render_readme(text, expected):
    before, begin, remainder = text.partition(BEGIN)
    _, end, after = remainder.partition(END)
    if not begin or not end:
        raise ValueError('Missing generated comparator section markers')

    lines = comparator_lines(expected)
    settings = benches.COMPARATOR_SAMPLING
    lines += wrap(
        f'Apply the {benches.BENCH_SAMPLING["bias_a"]*1e6:g} µA bias current into '
        '`IBIAS` as for the OTA. The open-loop OTA senses `VRAMP` and `VIN`, '
        'and two CMOS inverters drive `CMP`. The load represents the `DFF_X1` data '
        f'input and its wiring. The transient maximum time step is {settings["max_step_ps"]:g} ps. '
        'Mean supply current includes the bias and is averaged over the full ramp and both holds.',
        width=78,
    )
    lines += [
        '',
        '| VIN (V) | Total trip error (mV) | Delay (ns) | CMP low (µV) | CMP high (V) | Mean supply current (µA) |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for bench in benches.COMPARATOR_INPUTS_V:
        row = expected['measured'][bench]
        lines.append(
            f"| {row['vin_v']:.2f} | {row['offset_v']*1000:.2f} | {row['delay_s']*1e9:.2f} "
            f"| {row['low_v']*1e6:.2f} | {row['high_v']:.6f} | {row['mean_supply_a']*1e6:.2f} |"
        )
    return before + begin + '\n' + '\n'.join(lines) + '\n\n' + end + after


def main():
    root = netlist.ROOT
    path = root/'examples/analog/README.md'
    expected = json.loads((root/'checks/examples/expected.json').read_text())
    path.write_text(render_readme(path.read_text(), expected))


if __name__ == '__main__':
    main()
