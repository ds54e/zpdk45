#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the ramp controller from RTL through routed LVS."""
import json
import re
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget, main
from checks.digital.ramp.functional import verify
from checks.digital.routed import run_example
from generators.digital.stdcells.install import VERILOG_VIEW


SYNCHRONIZERS = (('rst_n', 'reset_sample', 'running'), ('cmp', 'cmp_sample', 'cmp_sync'))
HOLD_NETS = tuple(first for _, first, _ in SYNCHRONIZERS)


def require_synchronizers(repair_log, synth):
    protected = re.findall(r'^HOLD_PROTECTED_NET (.*)$', repair_log, re.M)
    assert tuple(protected) == HOLD_NETS, 'Incorrect synchronizer hold protection'

    def scalar(name, nets):
        bits = nets.get(name, {}).get('bits', [])
        assert len(bits) == 1 and isinstance(bits[0], int), f'Missing scalar synchronizer net {name}'
        return bits[0]

    ports, nets, cells = (synth[key] for key in ('ports', 'netnames', 'cells'))
    clock = scalar('clk', ports)
    output_bits = {bit for port in ports.values() if port['direction'] != 'input' for bit in port['bits']}
    for pin, first, second in SYNCHRONIZERS:
        assert ports.get(pin, {}).get('direction') == 'input', f'Missing synchronizer input {pin}'
        raw = scalar(pin, ports)
        inter, sync = (scalar(name, nets) for name in (first, second))
        assert len({clock, raw, inter, sync}) == 4, f'Short in {pin} synchronizer'

        for name, d, q in ((pin, raw, inter), (first, inter, sync)):
            loads = [(cell, port) for cell in cells.values()
                     for port, bits in cell['connections'].items()
                     if cell['port_directions'][port] == 'input' and d in bits]
            assert len(loads) == 1 and d not in output_bits, (
                f'{name} must load only its synchronizer flip-flop')
            cell, port = loads[0]
            pins = cell['connections']
            assert (cell['type'] in ('DFF_X1', 'DFF_X2', 'DFF_X4') and port == 'D'
                    and pins.get('D') == [d] and pins.get('Q') == [q] and pins.get('CLK') == [clock]), (
                f'{name} must connect directly to its synchronizer flip-flop')
    return protected


def check_controls(work, runner, _lvs, top, source, _sdc, counts, _measurements):
    flow = runner.out
    synth = json.loads((flow/'synth.json').read_text())['modules'][top]
    counts['hold_protected_nets'] = require_synchronizers((flow/'hold-repair.log').read_text(), synth)
    library = ROOT/'build/pdk/libs.ref/zpdk45_std'/VERILOG_VIEW
    functional_counts, controls = verify(work, top, source, flow/'synth.v',
                                         library, job_budget())
    counts.update(functional_counts)
    return controls


def run(out):
    return run_example(out, 'ramp_ctrl', check_controls, [
        'Predictive ramp controller. Setup and hold are required at all three Liberty corners.',
        'All corners use nominal placement resistance and capacitance for signal and clock nets.',
        'RTL and mapped logic simulation cover both clock phases. Metastability needs separate analysis.',
        'The check covers the digital controller alone. The ramp and comparator are external.',
    ], hold_dont_touch=HOLD_NETS)


if __name__ == '__main__':
    raise SystemExit(main('digital/ramp', run))
