#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the routed divider and check its asynchronous reset timing."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import json
from checks.common import ROOT, job_budget, main
from checks.digital.mapped import verify
from checks.digital.routed import reset_paths, run_example
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow import scripts
from generators.digital.flow.run import run as run_flow
from generators.digital.flow.validate import timing, timing_met
from generators.klayout.manifest import executable
from generators.digital.stdcells.install import VERILOG_VIEW


def reset_timing_met(paths, expected):
    return bool(expected) and paths.keys() == {'recovery', 'removal'} and all(
        slacks.keys() == expected and min(slacks.values()) >= 0 for slacks in paths.values())


def report_reset(runner, pdk, sdc, corner, register_count, *, unconstrained=False):
    liberty = read(pdk/LIBERTY_PATH).timing(corner)
    text = scripts.timing_setup(pdk, liberty, sdc)
    if unconstrained:
        text += 'unset_input_delay -clock [get_clocks clk] [get_ports rst_n]\n'
    for check, mode in (('recovery', 'max'), ('removal', 'min')):
        text += (f'puts RESET_{check}_BEGIN\n'
                 'report_checks -from [get_ports rst_n] -to [get_pins */RN] '
                 f'-path_delay {mode} -group_path_count {register_count} -format full -digits 9\n'
                 f'puts RESET_{check}_END\n')
    suffix = 'control' if unconstrained else corner
    log = runner.openroad('timing-reset-'+suffix, text, executable('openroad'),
                          inputs=[*liberty, sdc])
    return reset_paths(log)


def check_controls(work, runner, _lvs, top, source, sdc, counts, _measurements):
    pdk = ROOT/'build/pdk'
    library = pdk/'libs.ref/zpdk45_std'/VERILOG_VIEW
    mapped_counts, mapped_controls = verify(work, top, source, runner.out/'synth.v', library, job_budget())
    counts.update(mapped_counts)
    synth = json.loads((runner.out/'synth.json').read_text())
    expected = {name for name, cell in synth['modules'][top]['cells'].items()
                if cell['type'] in ('DFFR_X1', 'DFFR_X2')}
    assert len(expected) == 5, 'Expected five active-low asynchronous reset registers'
    counts['hold_buffers'] = counts.get('hold_buffers', 0)
    for corner in ('tt', 'ss', 'ff'):
        paths = report_reset(runner, pdk, sdc, corner, len(expected))
        assert all(slacks.keys() == expected for slacks in paths.values()), (
            f'Incomplete reset timing paths at {corner}')
        summary = counts['reset_timing_'+corner] = {
            check: dict(worst_slack_ns=min(slacks.values()), endpoints=len(slacks))
            for check, slacks in paths.items()
        }
        if corner == 'tt' and not reset_timing_met(paths, expected):
            failures = [f"{check} slack {row['worst_slack_ns']} ns"
                        for check, row in summary.items() if row['worst_slack_ns'] < 0]
            raise AssertionError(f"Typical routed reset timing failed ({', '.join(failures)}). "
                                 'See timing-reset-tt.log')

    reset_control = report_reset(runner, pdk, sdc, 'tt', len(expected), unconstrained=True)
    assert reset_control == {'recovery': {}, 'removal': {}} and not reset_timing_met(
        reset_control, expected), 'Unconstrained reset control did not lose recovery and removal paths'

    unrepaired = work/'hold-disabled'
    run_flow(top, [source], sdc, unrepaired, pdk, job_budget(),
             repair_hold=False)
    bad = timing((unrepaired/'timing-tt.log').read_text())
    inventory = json.loads((unrepaired/'physical.json').read_text())
    assert not inventory.get('hold_buffers'), 'Hold-disabled control inserted hold buffers'
    assert (bad['hold_slack_ns'] < 0 and bad['hold_tns_ns'] < 0
            and timing_met({**bad, 'hold_slack_ns': 0, 'hold_tns_ns': 0})
            and not timing_met(bad)), 'Hold-disabled control did not fail on hold alone'
    return dict(mapped_controls, hold_disabled=bad, reset_unconstrained={
        check+'_endpoints': len(slacks) for check, slacks in reset_control.items()
    })


def run(out):
    return run_example(out, 'divider', check_controls, [
        'Predictive divider. Setup and hold are required at all three Liberty corners.',
        'The reset is timed for recovery and removal. The output is timed as data.',
        'All corners use nominal placement RC on signal and clock nets, with area and fringe capacitance.',
        'The flow checks power-grid connectivity and leaves fill and power analysis to other tools.',
    ])


if __name__ == '__main__':
    raise SystemExit(main('digital/divider', run))
