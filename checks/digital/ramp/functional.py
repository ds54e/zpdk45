# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check public pins with Yosys on a four-step-per-clock testbench."""
from dataclasses import dataclass

from checks.digital.simulation import compare_mapped, equivalence, rising_samples
from generators.digital.flow.run import Runner
from generators.klayout.manifest import executable


@dataclass(frozen=True)
class Conversion:
    name: str
    trip: tuple[int, int] | None  # Cycle and phase relative to the accepted start.
    outcomes: tuple[tuple[int, int | None], ...]  # End cycle and code (None on reset).
    retry: int | None = None
    reset: int | None = None
    fall: int | None = None  # Drive cmp low before this edge relative to start.


CONVERSIONS = (
    Conversion('already-high', (-3, -1), ((1, 0),)),
    # The pulse reaches cmp_sync one edge before start and leaves on the start edge.
    Conversion('before-start-pulse', (-2, -1), ((1, 0),), fall=-1),
    Conversion('low-phase', (4, -1), ((6, 5),), retry=2),
    Conversion('high-phase', (4, 1), ((7, 6),)),
    Conversion('sample-edge', (4, 0), ((6, 5), (7, 6))),
    Conversion('code-14', (13, -1), ((15, 14),)),
    Conversion('no-trip', None, ((15, 15),)),
    Conversion('reset-during-ramp', None, ((6, None),), reset=4),
    Conversion('after-reset', (4, -1), ((6, 5),)),
)

QUIET = (0, 0, 0)
BUSY = (1, 0, 0)
PINS = ('rst_n', 'start', 'cmp')
OUTPUTS = ('ramp_en', 'data', 'done')


def sample(cycle, phase=0):
    # step[1] is low at phases -2 and -1, then high at 0 and 1.
    return 4 * cycle + 2 + phase


def stimulus():
    events = {}
    placements = []

    def drive(cycle, phase=-1, **pins):
        events.setdefault(sample(cycle, phase), {}).update(pins)

    drive(3, rst_n=1)
    start = 6
    for case in CONVERSIONS:
        placements.append((case, start))
        drive(start, start=1)
        drive(start + 1, start=0)
        if case.retry is not None:
            drive(start + case.retry, start=1)
            drive(start + case.retry + 1, start=0)
        if case.trip is not None:
            cycle, phase = case.trip
            drive(start + cycle, phase, cmp=1)
        if case.fall is not None:
            drive(start + case.fall, cmp=0)
        if case.reset is not None:
            drive(start + case.reset, rst_n=0)
            drive(start + case.reset + 3, rst_n=1)
        end = start + max(cycle for cycle, _ in case.outcomes)
        drive(end + 1, cmp=0)
        start = end + 6

    state = dict.fromkeys(PINS, 0)
    pins = []
    for step in range(sample(start)):
        state.update(events.get(step, {}))
        pins.append(tuple(state[pin] for pin in PINS))
    return pins, placements


def bench(steps):
    return f'''module bench(
    input wire step_clk,
    output reg [{(steps - 1).bit_length() - 1}:0] step = 0,
    output wire clk, rst_n, start, cmp, ramp_en, done,
    output wire [3:0] data
);
    reg [2:0] pins [0:{steps-1}];
    initial $readmemh("pins.hex", pins);
    always @(posedge step_clk) step <= step + 1'b1;
    assign clk = step[1];
    assign {{rst_n, start, cmp}} = pins[step];
    ramp_ctrl dut(.clk(clk), .rst_n(rst_n), .start(start), .cmp(cmp),
                  .ramp_en(ramp_en), .data(data), .done(done));
endmodule
'''


def read_trace(path, pins):
    rows = rising_samples(path, 'step_clk', ('step', 'clk', *PINS, *OUTPUTS))
    assert len(rows) == len(pins) - 1, 'Incomplete ramp testbench trace'
    trace = [None]
    for step, row in enumerate(rows, 1):
        values = tuple(int(bits, 2) if set(bits) <= {'0', '1'} else None for bits in row)
        assert values[:5] == (step, (step >> 1) & 1, *pins[step]), (
            f'Incorrect ramp testbench stimulus at step {step}')
        trace.append(values[5:])
    return trace


class WaveformMismatch(AssertionError):
    """A complete trace with the wrong controller outputs."""


def check_waveform(trace, placements):
    starts = [sample(start) for _, start in placements]
    prefix = trace[sample(2):starts[0]]
    if any(outputs != QUIET for outputs in prefix):
        raise WaveformMismatch('Initial reset did not clear ramp_en, data and done')
    fixed = list(prefix)
    results = {}
    stops = starts[1:] + [len(trace)]
    for (case, start), begin, stop in zip(placements, starts, stops, strict=True):
        candidates = {(cycle, code): (BUSY,) * (4 * cycle)
                      + ((QUIET if code is None else (0, code, 1)),) * (stop - begin - 4 * cycle)
                      for cycle, code in case.outcomes}
        # Only the coincident edge can be captured at either of two rising edges.
        # Keep a candidate only while the entire observed waveform agrees with it.
        for offset, actual in enumerate(trace[begin:stop]):
            expected = {wave[offset] for wave in candidates.values()}
            candidates = {outcome: wave for outcome, wave in candidates.items() if wave[offset] == actual}
            if not candidates:
                cycle, phase = divmod(offset, 4)
                raise WaveformMismatch(
                    f'{case.name} at cycle {cycle}, step {phase}: '
                    f'expected {sorted(expected)} for ramp_en, data, done, got {actual}')
        (cycle, code), = candidates
        results[case.name] = dict(end_cycle=cycle, code=code)
        if len(case.outcomes) == 1:
            fixed.extend(trace[begin:stop])
    return results, fixed


FAULTS = {
    'comparator-bypass': (
        ('reg cmp_sample, cmp_sync;', 'wire cmp_sync = cmp;'),
        ('        cmp_sample <= cmp;\n        cmp_sync <= cmp_sample;\n', ''),
    ),
    'data-not-held': (
        ("            cmp_at_start <= cmp_sync;\n            count <= 4'd0;\n        end",
         "            cmp_at_start <= cmp_sync;\n            count <= 4'd0;\n"
         "        end else if (done) begin\n            data <= data + 4'd1;\n        end"),
    ),
    'done-stuck-low': (("done <= 1'b1;", "done <= 1'b0;"),),
    'overflow': (("count == 4'd14", "count == 4'd15"),),
}


def faulty_source(source, fault):
    text = source.read_text()
    for old, new in FAULTS[fault]:
        assert text.count(old) == 1, f'Cannot apply {fault} to ramp controller'
        text = text.replace(old, new)
    return text


def verify(out, top, source, netlist, library, jobs):
    folder = out/'functional'
    runner = Runner(folder, [source, netlist, library], jobs)
    pins, placements = stimulus()
    vectors = folder/'pins.hex'
    vectors.write_text(''.join(f'{4 * rst_n + 2 * start + cmp:x}\n' for rst_n, start, cmp in pins))
    testbench = folder/'bench.v'
    testbench.write_text(bench(len(pins)))

    def simulate(label, *verilog):
        script = folder/(label+'.ys')
        vcd = label+'.vcd'
        reads = ' '.join(f'"{path}"' for path in verilog)
        script.write_text(f'read_verilog {reads} bench.v\nprep -top bench -flatten\n'
                          f'sim -q -clock step_clk -n {len(pins)-1} -vcd {vcd}\n')
        runner.stage(label, [executable('yosys'), '-s', script],
                     [script, vectors, testbench, *verilog], [vcd])
        return read_trace(folder/vcd, pins)

    rtl, rtl_fixed = check_waveform(simulate('rtl', source), placements)
    mapped, mapped_fixed = check_waveform(simulate('mapped', library, netlist), placements)
    compare_mapped(rtl_fixed, mapped_fixed)

    proof = folder/'equivalence.ys'
    proof.write_text(equivalence(top, source, f'read_verilog "{library}" "{netlist}"'))
    runner.stage('equivalence', [executable('yosys'), '-s', proof], [proof])

    controls = {}
    for fault in FAULTS:
        altered = folder/(fault+'.v')
        altered.write_text(faulty_source(source, fault))
        try:
            check_waveform(simulate(fault, altered), placements)
        except WaveformMismatch as error:
            controls[fault] = str(error)
        else:
            raise AssertionError(f'{fault} escaped the ramp waveform check')

    return dict(rtl_conversions=rtl, mapped_conversions=mapped,
                mapped_verilog_equivalence=True), controls
