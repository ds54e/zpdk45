# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare small synthesized examples against RTL using the Verilog view."""
import re

from checks.digital.simulation import (
    clock_samples, compare_mapped, equivalence, mapped_fault_mismatch, mapped_faults, rising_samples,
)
from generators.digital.flow.run import Runner, StageFailure
from generators.klayout.manifest import executable

CYCLES = 40
DIVIDER_BENCH = """module bench(input clk, output clk_out);
  reg [5:0] cycle = 0;
  always @(negedge clk) cycle <= cycle + 1'b1;
  wire rst_n = cycle > 0 && cycle != 19;
  wire [3:0] n = cycle < 19 ? 4'd2 : 4'd5;
  divider dut(.clk(clk), .rst_n(rst_n), .n(n), .clk_out(clk_out));
endmodule
"""


def verify(out, top, source, netlist, library, jobs):
    folder = out/'mapped-verilog'
    runner = Runner(folder, [source, netlist, library], jobs)
    rtl = f'read_verilog "{source}"'
    bench = folder/'bench.v'
    if top == 'counter4':
        sim_top, output, init = top, 'q', ' -zinit'
        setup, inputs = '', []
        logic_fault, term, clock_fault = 'XNOR2_X1', '(~A & ~B)', 'DFF_X1'
    elif top == 'divider':
        sim_top, output, init = 'bench', 'clk_out', ''
        bench.write_text(DIVIDER_BENCH)
        setup, inputs = 'read_verilog bench.v\n', [bench]
        logic_fault, term, clock_fault = 'XOR2_X1', '(~A & B)', 'DFFR_X1'
    else:
        raise ValueError(f'Unknown small example {top}')

    def read_gate(models):
        return f'read_verilog "{models}" "{netlist}"'

    def simulate(name, read, models=()):
        script = folder/(name+'.ys')
        vcd = name+'.vcd'
        script.write_text(f'{read}\n{setup}prep -top {sim_top} -flatten\n'
                          f'sim -q -clock clk{init} -n {CYCLES} -vcd {vcd}\n')
        runner.stage(name, [executable('yosys'), '-s', script], [script, *inputs, *models], [vcd])
        samples = rising_samples(folder/vcd, 'clk', (output,))
        if top == 'divider':
            # A falling-edge register can reach the same state by the next rising edge.
            falling = clock_samples(folder/vcd, 'clk', (output,), level='0')
            samples = [rise + fall for rise, fall in zip(samples, falling, strict=True)]
        return [tuple(int(value, 2) if set(value) <= {'0', '1'} else None for value in sample)
                for sample in samples]

    reference = simulate('rtl', rtl)
    mapped = simulate('mapped', read_gate(library))
    assert len(reference) == CYCLES and len(set(reference)) > 1, 'Incomplete or constant RTL stimulus'
    compare_mapped(reference, mapped)
    inverted_term, wrong_edge = mapped_faults(folder, library, netlist, logic_fault, term, clock_fault)
    controls = {}
    for fault in (inverted_term, wrong_edge):
        altered = simulate(fault.stem, read_gate(fault), [fault])
        key = 'mapped_'+fault.stem.replace('-', '_')+'_detected'
        controls[key] = mapped_fault_mismatch(reference, altered, fault.stem)
    counts = dict(mapped_verilog_cycles=len(mapped))
    if top == 'counter4':
        def prove(name, models):
            script = folder/(name+'.ys')
            script.write_text(equivalence(top, source, read_gate(models)))
            runner.stage(name, [executable('yosys'), '-s', script], [script, models])

        prove('equivalence', library)
        try:
            prove('equivalence-inverted-term', inverted_term)
        except StageFailure as exc:
            failure = re.search(r"^ERROR: Found [1-9]\d* unproven \$equiv cells in 'equiv_status -assert'\.$",
                                str(exc), re.M)
            if not failure:
                raise
            controls['mapped_equivalence_inverted_term_detected'] = failure[0]
        else:
            raise AssertionError('Inverted product term escaped mapped equivalence')
        counts['mapped_verilog_equivalence'] = True
    return counts, controls
