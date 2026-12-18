# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate and check a complete count window from the routed Verilog."""

from decimal import Decimal
import re

from checks.digital.routed_power.inputs import TOP, nonempty
from checks.digital.sram_ctrl.power import read_vcd
from checks.digital.sram_ctrl.sta import require

CYCLES = 32
TICK_S = Decimal('1e-12')
PERIOD_PS = 2000
HALF_PS = PERIOD_PS // 2
WINDOW_PS = CYCLES * PERIOD_PS
HEADER_END = '$enddefinitions $end\n'


def window_vcd(text):
    """Drop Yosys's unknown clock at tick zero and keep 32 full cycles."""
    header, separator, body = text.partition(HEADER_END)
    require(separator and '$timescale 1ps $end' in header, 'activity', 'Unexpected Yosys VCD header')
    widths = {code: int(width) for width, code in re.findall(r'^\$var \w+ (\d+) (\S+) ', header, re.M)}
    prefix, *samples = re.split(r'^#(\d+)\n', body, flags=re.M)
    steps = list(zip(map(int, samples[::2]), samples[1::2], strict=True))
    ticks = [tick for tick, _ in steps]
    require(not prefix and ticks[:2] == [0, HALF_PS] and HALF_PS + WINDOW_PS in ticks
            and ticks == sorted(set(ticks)), 'activity', 'Unexpected Yosys VCD timestamps')

    def changes(sample):
        for row in sample.splitlines():
            match = re.fullmatch(r'b([01xz]+) (\S+)', row)
            error = f'Invalid Yosys VCD update {row!r}'
            require(match is not None and match[2] in widths, 'activity', error)
            bits, code = match.groups()
            if widths[code] == 1:
                require(not bits[:-1].strip('0'), 'activity', error)
                row = f'{bits[-1]}{code}'
            yield code, row

    initial = dict(changes(steps[0][1]))
    initial.update(changes(steps[1][1]))
    require(initial.keys() == widths.keys(), 'activity', 'Incomplete initialized Yosys VCD')
    rows = [header + HEADER_END.rstrip('\n'), '#0', '$dumpvars', *initial.values(), '$end']
    for tick, sample in steps[2:]:
        if tick > HALF_PS + WINDOW_PS:
            break
        rows.extend([f'#{tick - HALF_PS}', *(row for _, row in changes(sample))])
    return '\n'.join(rows) + '\n'


def validate(path, nets):
    source = nonempty(path, 'activity', 'Missing or empty VCD activity file')
    pins = {pin for members in nets.values() for pin in members}
    outputs = {f'q[{bit}]' for bit in range(4)}
    require('clk' in nets and {'clk', *outputs} <= pins, 'activity', 'Counter clock or output pin is missing')
    window = read_vcd(source.text, TOP, pins)
    require((window.start, window.end, window.tick_s) == (0, WINDOW_PS, TICK_S),
            'activity', 'Counter VCD interval or timescale differs')
    clock = window.traces['clk'].changes
    require(len(clock) > 1, 'activity', 'Zero-toggle VCD clock window')
    require(clock == tuple((edge * HALF_PS, edge % 2) for edge in range(2 * CYCLES + 1)),
            'activity', 'Counter VCD clock does not match the stimulus')
    for bit in range(4):
        expected = [(0, 0)]
        for count in range(1, CYCLES + 1):
            value = (count >> bit) & 1
            if expected[-1][1] != value:
                expected.append(((2 * count - 1) * HALF_PS, value))
        require(window.traces[f'q[{bit}]'].changes == tuple(expected), 'activity',
                f'Counter VCD does not count correctly on q[{bit}]')

    traces = {}
    for net, members in nets.items():
        trace = window.traces[members[0]]
        require(all(window.traces[pin] == trace for pin in members), 'activity',
                f'VCD terminal histories differ on {net}')
        require(len(trace.changes) > 1, 'activity', f'Zero-toggle VCD net {net}')
        traces[net] = trace
    return source, window, traces
