# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the divider's asynchronous reset and required hold repair."""
import json
from pathlib import Path

from librelane.common import Path as LanePath
from librelane.state import DesignFormat, State
from librelane.steps import StepError

from checks.common import job_budget
from checks.digital.divider.check import report_reset, reset_timing_met
from checks.digital.mapped import verify
from generators.digital.flow.validate import timing, timing_met
from generators.digital.librelane.flow import start_flow
from generators.digital.librelane.steps import PowerGrid, Timing
from generators.digital.librelane.verification import RoutedCDL
from generators.digital.stdcells.install import VERILOG_VIEW


def check_divider(work, kit, flow, placed, runner, source, sdc, counts):
    top = flow.config['DESIGN_NAME']
    library = kit/'libs.ref/zpdk45_std'/VERILOG_VIEW
    mapped_counts, controls = verify(work, top, source, runner.out/'synth.v', library, job_budget())
    counts.update(mapped_counts)
    synth = json.loads((runner.out/'synth.json').read_text())['modules'][top]
    expected = {name for name, cell in synth['cells'].items() if cell['type'] in ('DFFR_X1', 'DFFR_X2')}
    assert len(expected) == 5, 'Expected five active-low asynchronous reset registers'
    for corner in ('tt', 'ss', 'ff'):
        paths = report_reset(runner, kit, sdc, corner, len(expected))
        assert all(slacks.keys() == expected for slacks in paths.values()), (
            f'Incomplete reset timing paths at {corner}')
        counts['reset_timing_'+corner] = {
            check: dict(worst_slack_ns=min(slacks.values()), endpoints=len(slacks))
            for check, slacks in paths.items()
        }
        if corner == 'tt':
            assert reset_timing_met(paths, expected), 'Typical routed reset timing failed'

    control = report_reset(runner, kit, sdc, 'tt', len(expected), unconstrained=True)
    assert control == {'recovery': {}, 'removal': {}} and not reset_timing_met(control, expected), (
        'Unconstrained reset control did not lose recovery and removal paths')
    controls['reset_unconstrained'] = {check+'_endpoints': len(slacks) for check, slacks in control.items()}

    # Start the same flow at the grid using the pre-hold database, which has
    # the electrical repair cells and taps but none of the hold repair cells.
    electrical = Path(placed[DesignFormat.ODB]).with_name('electrical.odb')
    fault = State(placed, overrides={DesignFormat.ODB: LanePath(electrical)}, metrics=placed.metrics)
    disabled = start_flow(type(flow)(flow.config), work/'hold-disabled', with_initial_state=fault,
                          frm=PowerGrid.id, to=RoutedCDL.id)
    assert disabled.metrics.get('zpdk45__hold_buffers', 0) == 0, 'Hold-disabled control inserted buffers'
    reports = work/'hold-disabled-timing'
    try:
        Timing(config=flow.config, state_in=disabled).start(step_dir=str(reports))
    except StepError as error:
        assert 'ZPDK45 routed timing failed at tt' in str(error), str(error)
    else:
        raise AssertionError('The routed timing step accepted the divider without hold repair')
    bad = timing((reports/'timing-tt.log').read_text())
    assert (bad['hold_slack_ns'] < 0 and bad['hold_tns_ns'] < 0
            and timing_met({**bad, 'hold_slack_ns': 0, 'hold_tns_ns': 0})), (
        'Hold-disabled control did not fail on hold alone')
    controls['hold_disabled'] = bad
    return controls
