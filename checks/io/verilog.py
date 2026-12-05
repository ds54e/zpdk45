# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the installed functional models with the pinned Yosys simulator."""
import re

from checks.digital.simulation import mutate_module, rising_samples
from env.check_tools import guarded_command
from generators.io.frame import SUPPLIES
from generators.io.logic import LOGIC_PORTS
from generators.io.views import LIBRARY
from generators.klayout.manifest import executable


BENCH = """module bench(input clk, output input_y, output output_pad,
             output bidir_pad, output bidir_y);
  reg [2:0] step = 0;
  always @(negedge clk) step <= step + 1'b1;
  wire a = step[0];
  wire outside = step[1];
  wire oe = step[2];
  assign bidir_pad = oe ? 1'bz : outside;
  IO_IN rx(1'b0, 1'b1, outside, input_y);
  IO_OUT tx(1'b0, 1'b1, output_pad, a);
  IO_BIDIR bi(1'b0, 1'b1, bidir_pad, a, oe, bidir_y);
endmodule

module float_bench(input clk, output pad, output y);
  reg oe = 0;
  always @(negedge clk) oe <= !oe;
  IO_BIDIR bi(1'b0, 1'b1, pad, clk, oe, y);
endmodule
"""


# Yosys took up to 0.013 s for the pad simulations and readback control.
PAD_YOSYS_HANG_SECONDS = 60


def command(argv, log, *, cwd, timeout):
    # The closure runner replaces this launcher to report its external log paths.
    return guarded_command(argv, log, cwd=cwd, timeout=timeout, fresh=(log.with_suffix('.vcd'),))


def simulate(out, bench, label, source, top, signals, *, permit_two_drivers=False):
    script = out/f'{label}.ys'
    vcd = out/f'{label}.vcd'
    # For the shared pad, merge the mutually exclusive drivers and assert
    # they never contend. The floating-pad bench samples literal Z.
    merge = 'tribuf -formal\n' if permit_two_drivers else ''
    script.write_text(f'read_verilog {source.name} {bench.name}\n'
                      f'hierarchy -check -top {top}\nproc\nflatten\n{merge}'
                      f'sim -q -assert -clock clk -n 8 -vcd {vcd.name}\n')
    command([executable('yosys'), '-Q', '-T', '-s', script], out/f'{label}.log',
            cwd=out, timeout=PAD_YOSYS_HANG_SECONDS)
    return rising_samples(vcd, 'clk', signals)


def check_verilog(out, library):
    models = library/'verilog'/f'{LIBRARY}.v'
    sources = []
    for name, pins in LOGIC_PORTS.items():
        text = (library/'verilog'/f'{name}.v').read_text()
        sources.append(text)
        header, = re.findall(r'^module ' + name + r'\(([^\n]+)\);$', text, re.M)
        assert header.split(', ') == [*SUPPLIES, *pins], f'{name}: Verilog port order mismatch'
        declarations = re.findall(r'^\s+(input|output|inout) ([^\n]+);$', text, re.M)
        actual = {pin: role.upper() for role, names in declarations for pin in names.split(', ')}
        assert actual == (dict.fromkeys(SUPPLIES, 'INOUT') | pins), (
            f'{name}: Verilog port direction mismatch')
    text = models.read_text()
    assert text == '\n'.join(sources), 'Individual and combined Verilog views disagree'
    installed = out/'io-models.v'
    installed.write_text(text)
    bench = out/'io-benches.v'
    bench.write_text(BENCH)

    def shared_pad(label, source):
        return simulate(out, bench, label, source, 'bench', ('input_y', 'output_pad', 'bidir_pad', 'bidir_y'),
                        permit_two_drivers=True)

    expected = []
    for step in range(8):
        a, outside = str(step & 1), str((step >> 1) & 1)
        pad = a if step >= 4 else outside
        expected.append((outside, a, pad, pad))
    assert shared_pad('shared-pad', installed) == expected, 'IO Verilog readback or drive mismatch'
    floating = simulate(out, bench, 'floating-pad', installed, 'float_bench', ('pad', 'y'))
    assert floating == [('z', 'z'), ('1', '1')]*4, 'Disabled IO Verilog driver does not release PAD'

    wrong = mutate_module(out, text, 'bad-readback', 'IO_BIDIR', 'assign Y = PAD;',
                          'assign Y = ~PAD;')
    observed = shared_pad('readback-control', wrong)
    assert len(observed) == len(expected) and all(
        got[:3] == want[:3] and got[3] == str(1-int(want[3]))
        for got, want in zip(observed, expected, strict=True)), 'Readback control escaped detection'
    return len(expected) + len(floating)
