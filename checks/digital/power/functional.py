# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the activity windows with the generated functional cells."""
from hashlib import sha256
import os
from pathlib import Path
import subprocess

from checks.digital.simulation import rising_samples
from generators.digital.liberty.config import ROOT
from generators.digital.stdcells.verilog import render
from . import fixture


def vectors():
    for mode in fixture.MODES:
        changes = fixture.timeline(mode)
        pins = ('a', 'en', 'd', 'ck')
        # Include a storage initialization edge before each activity window.
        initial = tuple(changes[pin][0][1] for pin in pins)
        yield initial, None
        yield (*initial[:-1], 1), None
        ticks = sorted({t for pin in pins for t, _ in changes[pin]})
        for tick in ticks:
            values = tuple(next(v for t,v in reversed(changes[pin]) if t <= tick) for pin in pins)
            outputs = tuple(next(v for t,v in reversed(changes[pin]) if t <= tick+40) for pin in ('y','q'))
            yield values, outputs


def verify(folder):
    folder.mkdir(parents=True, exist_ok=True)
    cases = tuple(vectors())
    sources = render(tuple(master for master, _ in fixture.INSTANCES.values()))
    lines = [
        'module playback(input step, output y, q);',
        '  reg [7:0] step_number = 0;',
        '  reg [3:0] inputs;',
        '  always @(posedge step) step_number <= step_number + 1;',
        '  always @* begin',
        '    case (step_number)',
    ]
    for i, (values, _) in enumerate(cases):
        lines.append(f"      8'd{i}: inputs = 4'b{''.join(map(str, values))};")
    lines += [
        "      default: inputs = 4'b0000;",
        '    endcase',
        '  end',
        '  dut u(inputs[3], inputs[2], inputs[1], inputs[0], y, q);',
        'endmodule',
    ]
    (folder/'fixture.v').write_text(fixture.verilog()+'\n'+'\n'.join(lines)+'\n')
    (folder/'cells.v').write_text(sources)
    script = '\n'.join([
        'read_verilog cells.v fixture.v', 'hierarchy -check -top playback', 'proc',
        f'sim -q -clock step -n {len(cases)} -vcd sampled.vcd', '',
    ])
    (folder/'run.ys').write_text(script)
    yosys = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/yosys'
    with (folder/'yosys.log').open('w') as log:
        subprocess.run([str(yosys), '-Q', '-T', '-s', 'run.ys'], cwd=folder, stdout=log,
                       stderr=subprocess.STDOUT, check=True, timeout=60)
    observed = {int(i, 2): (y,q) for i,y,q in rising_samples(
        folder/'sampled.vcd', 'step', ('step_number','y','q'))}
    expected = {i: tuple(map(str, out)) for i, (_,out) in enumerate(cases) if out is not None}
    if {i: observed.get(i) for i in expected} != expected:
        raise ValueError('Generated functional models disagree with the counted waveform')
    return dict(samples=len(expected), models_sha256=sha256(sources.encode()).hexdigest())
