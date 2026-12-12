# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise LibreLane step and qualification decisions without EDA."""
from contextlib import redirect_stderr
from importlib import import_module, util
from io import StringIO
import json
from pathlib import Path
import resource
from subprocess import CalledProcessError
import sys
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from checks.common import ROOT
from generators.digital.flow import choices
from generators.digital.flow.run import Runner
from generators.digital.librelane.generate import CORNER_NAMES


def misbound_liberty(config):
    """Return a LIB table whose typical early/late binding is wrong."""
    libs = dict(config['LIB'])
    typical = config['DEFAULT_CORNER']
    early, late = libs[typical]
    # Reversing one file used for both changes nothing: put the slow library on the late side instead.
    libs[typical] = [late, early] if early != late else [early, libs[CORNER_NAMES['ss']][1]]
    assert libs[typical] != list(config['LIB'][typical]), 'The Liberty control changed nothing'
    return libs


def check_refusals(config):
    from librelane.common import Path as LanePath
    from librelane.state import DesignFormat, State
    from librelane.steps import StepError

    from generators.digital.librelane.steps import Placement, PowerGrid, Synthesis, Timing
    from generators.digital.librelane.verification import RoutedCDL

    case = TestCase()
    with tempfile.TemporaryDirectory() as directory, patch.object(Runner, 'stage',
            side_effect=AssertionError('Unexpected native tool call')):
        work = Path(directory)
        checkpoint = work/'placed.odb'
        checkpoint.touch()
        netlist = work/'synth.v'
        netlist.touch()
        state = State({DesignFormat.ODB: LanePath(checkpoint), DesignFormat.NETLIST: LanePath(netlist)})
        bad = work/'synth-exclude.txt'
        bad.write_text('')
        with case.assertRaisesRegex(StepError, 'synthesis exclusion list'):
            Synthesis(config=config.copy(SYNTH_EXCLUDED_CELL_FILE=LanePath(bad)), state_in=state).run(state)

        libs = misbound_liberty(config)
        for step in (Synthesis, Timing):
            with case.assertRaisesRegex(StepError, 'early/late Liberty binding'):
                step(config=config.copy(LIB=libs), state_in=state).run(state)

        for step in (Placement, Timing):
            with case.assertRaisesRegex(StepError, 'requires PNR_SDC_FILE'):
                step(config=config.copy(PNR_SDC_FILE=None), state_in=state).run(state)

        wrong_pdn = work/'pdn.tcl'
        wrong_pdn.write_bytes(Path(config['PDN_CFG']).read_bytes())
        with case.assertRaisesRegex(StepError, 'Expected the installed ZPDK45 PDN script'):
            PowerGrid(config=config.copy(PDN_CFG=LanePath(wrong_pdn)), state_in=state).run(state)

        step = PowerGrid(config=config, state_in=state)
        step.step_dir = str(work)
        for present, missing in (('VDD', 'VSS'), ('VSS', 'VDD')):
            log = f'[INFO PSM-0040] All shapes on net {present} are connected.'
            with patch.object(step, 'openroad', return_value=log):
                with case.assertRaisesRegex(StepError, f'power grid check for {missing}'):
                    step.run(state)

        clean = dict.fromkeys(('route__drc_errors', 'route__antenna_violation__count',
                               'antenna__violating__nets', 'antenna__violating__pins'), 0)
        for metric in clean:
            invalid = State(state, metrics={**clean, metric: 1})
            step = RoutedCDL(config=config, state_in=invalid)
            with case.assertRaisesRegex(StepError, f'requires zero {metric}, got 1'):
                step.run(invalid)

        check_lvs_refusals(config, work)


def check_lvs_refusals(config, work):
    from librelane.common import Path as LanePath
    from librelane.state import DesignFormat, State
    from librelane.steps import StepError

    from generators.digital.librelane import verification
    from generators.digital.librelane.verification import LVS

    case = TestCase()
    top = config['DESIGN_NAME']
    gds = work/'routed.gds'
    cdl = work/'routed.cdl'
    gds.touch()
    cdl.touch()
    state = State({DesignFormat.GDS: LanePath(gds), DesignFormat.CDL: LanePath(cdl)})
    step = LVS(config=config, state_in=state)
    step.step_dir = str(work)
    # The device count is a project value for this synthetic match report.
    matching = (f'Subcircuit summary:\nCircuit 1: {top} |Circuit 2: {top}\n'
                'Number of devices: 1 |Number of devices: 1\n'
                'Netlists match uniquely.\nCell pin lists are equivalent.\n'
                f'Device classes {top} and {top} are equivalent.\n'
                'Final result: Circuits match uniquely.\n.\n').encode()

    def run_step(code, contents):
        def subprocess_result(command, *, check):
            case.assertFalse(check)
            report = Path(command[command.index('--report') + 1])
            case.assertFalse(report.exists())
            if contents is not None:
                report.write_bytes(contents)
            return {'returncode': code}

        with patch.object(step, 'run_subprocess', side_effect=subprocess_result):
            return step.run(state)

    case.assertEqual(run_step(0, matching), ({}, {'zpdk45__matched_mos': 1}))
    with case.assertRaises(CalledProcessError) as failure:
        run_step(1, matching)
    case.assertEqual(failure.exception.returncode, 1)

    with patch.object(verification, 'read_netgen_report') as parse:
        with case.assertRaises(CalledProcessError) as failure:
            run_step(2, None)
        case.assertEqual(failure.exception.returncode, 2)
        parse.assert_not_called()

    mismatch = (Path(__file__).with_name('fixtures')/'netgen-counter-removed.rpt').read_bytes()
    with case.assertRaisesRegex(StepError, 'ZPDK45 routed LVS mismatch'):
        run_step(1, mismatch)


def _load_handoffs():
    # The handoff check imports LibreLane types and stages even when those
    # stages are mocked. Load a test-local module with stand-ins for them.
    spec = util.spec_from_file_location('checks.digital.librelane.handoffs',
                                        ROOT/'checks/digital/librelane/handoffs.py')
    handoffs = util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        'librelane.common': SimpleNamespace(Path=Path),
        'librelane.flows': SimpleNamespace(FlowError=RuntimeError),
        'librelane.state': SimpleNamespace(DesignFormat=Mock(), State=Mock()),
        'librelane.steps': SimpleNamespace(StepError=RuntimeError),
        'generators.digital.librelane.flow': SimpleNamespace(start_flow=Mock()),
        'generators.digital.librelane.steps': SimpleNamespace(
            CLOCK_REPAIR_BUFFERS='clock_repair_buffers', DESIGN_BUFFERS='design_buffers',
            SYNTH_JSON='synth_json', PowerGrid=Mock(), Synthesis=Mock(), Timing=Mock()),
        'generators.digital.librelane.verification': SimpleNamespace(
            DRC=Mock(), LVS=Mock(), RoutedCDL=Mock()),
        'checks.digital.librelane.divider': SimpleNamespace(check_divider=Mock()),
    }):
        spec.loader.exec_module(handoffs)
    return handoffs


def check_fracn_control_inventory(case):
    handoffs = _load_handoffs()
    formats = handoffs.DesignFormat
    top = 'fracn'
    complete = dict.fromkeys(('mapped_inverted_term_detected', 'mapped_wrong_edge_detected',
                              'serial_read_bit_flip_detected', 'low_fraction_bits_detected',
                              'wide_divider_truncation_detected', 'mirrored_row_detected'), True)
    missing = complete.copy()
    del missing['serial_read_bit_flip_detected']
    replaced = {**missing, 'unexpected_fault': True}
    omitted = 'fracn design faults: missing serial_read_bit_flip_detected'
    metrics = dict.fromkeys(('zpdk45__clock_buffers', 'zpdk45__taps', 'zpdk45__unwired_nets',
                             'route__drc_errors', 'route__antenna_violation__count',
                             'klayout__drc_error__count', 'zpdk45__density_warnings',
                             'zpdk45__matched_mos'), 0)
    for controls, error in ((complete, None), (missing, omitted),
                            (replaced, omitted + '; unexpected unexpected_fault')):
        with case.subTest(error=error), tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work/'power-grid.log').write_text('POWER_GRID_OK VDD\nPOWER_GRID_OK VSS\n')
            placed = {formats.ODB: work/'placed.odb', formats.NETLIST: work/'synth.v'}
            grid = SimpleNamespace(id=handoffs.PowerGrid.id, step_dir=work,
                                   state_in=Mock(**{'result.return_value': placed}))
            routed = SimpleNamespace(id=handoffs.RoutedCDL.id, step_dir=work)
            timing = SimpleNamespace(id=handoffs.Timing.id, step_dir=work)
            flow = SimpleNamespace(config={'DESIGN_NAME': top}, step_objects=[grid, routed, timing])
            state = MagicMock(metrics=metrics)
            state.__getitem__.side_effect = {
                formats.ODB: work/'routed.odb', formats.DEF: work/'routed.def',
                formats.GDS: work/'merged.gds', formats.CDL: work/'routed.cdl',
                formats.SPEF: {'*': work/'nominal.spef'}, handoffs.SYNTH_JSON: work/'synth.json',
                handoffs.DESIGN_BUFFERS: work/'design-buffers.txt',
                handoffs.CLOCK_REPAIR_BUFFERS: work/'clock-repair-buffers.txt',
            }.__getitem__
            report = work/'controls.json'
            arguments = (work, work/'pdk', work/'example', flow, state, {})
            with (patch.multiple(handoffs, used_routing_layers=Mock(return_value={}),
                                 tap_geometry=Mock(), verify_timing=Mock(return_value={}),
                                 check_fracn=Mock(return_value=controls)),
                  patch.object(handoffs, 'check_control_inventory',
                               wraps=handoffs.check_control_inventory) as inventory):
                if error is None:
                    counts = handoffs.verify_handoffs(*arguments)
                    case.assertEqual(counts['negative_controls'], len(complete))
                    case.assertEqual(json.loads(report.read_text()), complete)
                else:
                    with case.assertRaisesRegex(AssertionError, error):
                        handoffs.verify_handoffs(*arguments)
                    case.assertFalse(report.exists())
                inventory.assert_called_once_with(top, controls)


def check_fracn_resident_memory(case=None):
    from checks.digital.fracn import qualification
    from checks.digital.librelane import check

    if case is None:
        case = TestCase()
    handoffs = import_module('checks.digital.librelane.handoffs')
    lane_flow = import_module('generators.digital.librelane.flow')
    passing_kib = choices.FRACN_PEAK_RSS_LIMIT_BYTES // 1024
    address_limit = choices.FRACN_ADDRESS_SPACE_BYTES
    for peak, accepted in ((passing_kib, True), (passing_kib + 1, False)):
        with (case.subTest(peak_process_rss_kib=peak), tempfile.TemporaryDirectory() as directory,
              patch.object(resource, 'getrlimit', return_value=(resource.RLIM_INFINITY,) * 2),
              patch.object(resource, 'setrlimit') as set_limit,
              patch.object(qualification, 'ProcessMemory') as monitor,
              patch.object(lane_flow, 'load_flow'), patch.object(lane_flow, 'start_flow'),
              patch.object(handoffs, 'verify_handoffs', return_value={})):
            work = Path(directory)
            measurements = monitor.return_value.__enter__.return_value.measurements
            measurements.return_value = {'peak_process_rss_kib': peak}
            report = work/'observations.json'
            if accepted:
                check.qualify(work, 'fracn')
                case.assertEqual(json.loads(report.read_text())['measurements']['peak_process_rss_kib'], peak)
            else:
                with case.assertRaisesRegex(AssertionError, 'exceeded .* of resident memory'):
                    check.qualify(work, 'fracn')
                case.assertFalse(report.exists())
            set_limit.assert_called_once_with(resource.RLIMIT_AS, (address_limit, address_limit))


def check_design_command(config, kit):
    from generators.digital.librelane import flow as lane_flow

    case = TestCase()
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory)/'run'
        args = [str(config), '--pdk', str(kit), '--out', str(out)]
        with patch.dict('os.environ', {'ZPDK45_JOBS': '4'}):
            flow = lane_flow.load_flow(config, kit)
            case.assertEqual(flow.config['DRT_THREADS'], 4)
            with patch.object(type(flow), 'start') as start:
                with patch('generators.digital.librelane.flow.version', return_value='0'), \
                        redirect_stderr(StringIO()) as error:
                    case.assertEqual(lane_flow.main(args), 1)
                case.assertIn('requires LibreLane', error.getvalue())
                case.assertFalse(out.exists())
                start.assert_not_called()

                case.assertEqual(lane_flow.main(args), 0)
                start.assert_called_once_with(_force_run_dir=str(out))
                with redirect_stderr(StringIO()) as error:
                    case.assertEqual(lane_flow.main(args), 1)
                case.assertIn(str(out), error.getvalue())
                case.assertEqual(start.call_count, 1)
