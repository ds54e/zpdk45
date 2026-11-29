# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared native checks for routed digital examples."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from checks.common import ROOT, job_budget, write_json, CheckFailure
from env.check_tools import guarded_run
from generators.klayout.manifest import executable
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow.run import Runner, StageFailure, sha
from generators.digital.flow.validate import timing, timing_met
from tools.zpdk45_drc import report_counts
from tools.zpdk45_lvs import read_netgen_report, tool_interruption
from generators.klayout.generate import load_tech, output_rules


# Fractional-N merged-layout DRC took 116.7 s in an earlier run with two
# processes. Routed LVS took up to 20.274 s, and LibreLane counter LVS controls
# took up to 1.883 s.
DEFAULT_CHECK_TIMEOUT_SECONDS = 420
# The whole fractional-N flow took 177.115 s at two processes and up to
# 285.968 s previously. This includes startup, routing and the completed handoff.
FLOW_CHECK_TIMEOUT_SECONDS = 900


def reset_paths(log):
    """Read one recovery and removal slack for each timed reset endpoint."""
    lines = log.splitlines()
    paths = {}
    for check, mode in (('recovery', 'max'), ('removal', 'min')):
        begin, end = f'RESET_{check}_BEGIN', f'RESET_{check}_END'
        if lines.count(begin) != 1 or lines.count(end) != 1:
            raise ValueError(f'Missing reset {check} section')
        section = '\n'.join(lines[lines.index(begin)+1:lines.index(end)]).strip()
        paths[check] = slacks = {}
        if section == 'No paths found.':
            continue
        prefix, *reports = section.split('Startpoint: ')
        if prefix or not reports:
            raise ValueError(f'Malformed reset {check} report')
        for report in reports:
            endpoint = re.search(rf'^Endpoint: (\S+) \({check} check against rising-edge clock clk\)$',
                                 report, re.M)
            slack = re.findall(r'^\s*([-+\d.eE]+)\s+slack \((MET|VIOLATED)\)$', report, re.M)
            if (not report.startswith('rst_n (input port clocked by clk)\n')
                    or not endpoint or len(slack) != 1
                    or f'\nPath Group: asynchronous\nPath Type: {mode}\n' not in report):
                raise ValueError(f'Malformed reset {check} path')
            if endpoint[1] in slacks:
                raise ValueError(f'Reset {check} endpoint {endpoint[1]} appears more than once '
                                 'because the report lists separate rising and falling paths. '
                                 'Report the worst path to each endpoint.')
            printed_slack, verdict = slack[0]
            value = float(printed_slack)
            if not math.isfinite(value):
                raise ValueError(f'Non-finite reset {check} slack')
            if verdict == 'VIOLATED' and value >= 0:
                reason = ('contradictory positive slack' if value > 0
                          else 'insufficient precision to record the violation')
                raise ValueError(f'Reset {check} endpoint {endpoint[1]} reports VIOLATED with '
                                 f'slack {printed_slack} ({reason})')
            slacks[endpoint[1]] = value
    return paths


def command(argv, out, name, environment=None):
    timeout = FLOW_CHECK_TIMEOUT_SECONDS if name == 'flow' else DEFAULT_CHECK_TIMEOUT_SECONDS
    result = guarded_run(argv, operation=f'Routed {name}', cwd=out, capture_output=True, text=True,
        env={**os.environ,'TMPDIR':str(out),'PYTHONDONTWRITEBYTECODE':'1','QT_QPA_PLATFORM':'offscreen',
             **(environment or {})}, timeout=timeout)
    (out/(name+'.log')).write_text(result.stdout+result.stderr)
    return result


def require_clean_drc(counts, deck, warnings):
    expected = set(re.findall(r'\.output\(\s*"([^"]+)"', deck)) - warnings
    assert {'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'} <= expected, 'Missing well-tap rules'
    assert counts.keys() == expected, 'Incomplete non-density DRC rules'
    assert all(value == 0 for value in counts.values()), 'Non-density DRC markers'


def require_timing(result, corner):
    typical = corner == 'tt'
    if timing_met(result, electrical=typical):
        return
    failures = []
    for name in ('setup', 'hold'):
        slack, tns = result[name+'_slack_ns'], result[name+'_tns_ns']
        if slack < 0:
            failures.append(f'{name} slack {slack} ns')
        if tns != 0:
            failures.append(f'{name} total negative slack {tns} ns')
    if typical:
        for name in ('slew', 'capacitance'):
            count = result[name+'_violations']
            if count:
                failures.append(f'{name} violations {count}')
    label = {'tt': 'Typical', 'ss': 'Slow', 'ff': 'Fast'}[corner]
    raise AssertionError(f"{label} routed timing failed ({', '.join(failures)}). See timing-{corner}.log")


@contextmanager
def record_failure(errors):
    try:
        yield
    except (AssertionError, ValueError, StageFailure, subprocess.TimeoutExpired) as error:
        errors.append(str(error) or type(error).__name__)


def run_example(out, top, check_controls, limits, *, hold_dont_touch=()):
    pdk = ROOT/'build/pdk'
    if not (pdk/'libs.tech/openroad/rc.tcl').is_file():
        raise FileNotFoundError('Missing installed platform RC; run make pdk')
    read(pdk/LIBERTY_PATH)
    for tool in ('yosys','sta','openroad','klayout','netgen'):
        if not os.access(executable(tool),os.X_OK):
            raise FileNotFoundError('Missing tool: '+tool)
    work = Path(tempfile.mkdtemp(prefix='run-',dir=out))
    example = ROOT/'examples/digital'/top
    source = example/(top+'.v')
    sdc = example/(top+'.sdc')
    flow = work/'flow'
    caller_home = Path(tempfile.mkdtemp(prefix='caller-home-',dir=work))
    caller_tmp = Path(tempfile.mkdtemp(prefix='caller-tmp-',dir=work))
    started = time.monotonic()
    protect = [arg for net in hold_dont_touch for arg in ('--hold-dont-touch', net)]
    result = command([sys.executable,ROOT/'tools/zpdk45_flow.py','--top',top,'--verilog',
        source,'--sdc',sdc,'--out',flow,*protect],work,'flow',
        {'HOME':str(caller_home),'TMPDIR':str(caller_tmp)})
    flow_seconds = round(time.monotonic()-started, 3)
    assert result.returncode==0, f'{top} user command failed; see flow stage logs'
    assert not any(caller_home.iterdir()), 'Flow wrote to caller HOME'
    assert not any(caller_tmp.iterdir()), 'Flow wrote to caller TMPDIR'
    counts = json.loads((flow/'physical.json').read_text())
    seconds = {'user_flow': flow_seconds}
    measurements = {'check_stage_wall_seconds': seconds}
    counts['home_directory_empty_after_run'] = counts['temporary_directory_empty_after_run'] = True
    versions = json.loads((flow/'tool-versions.json').read_text())
    errors = []
    with record_failure(errors):
        route = (flow/'detailed-route.log').read_text()
        matches = re.findall(r'^ROUTE_DRVS (\d+)$',route,re.M)
        assert len(matches)==1, 'Missing routing violation count'
        counts['routing_violations'] = int(matches[0])
        lengths = re.findall(r'^Total wire length = (\d+) um\.$',route,re.M)
        assert lengths, 'Missing routed wire length'
        counts['routed_wire_length_um_rounded'] = int(lengths[-1])
        assert counts['routing_violations']==counts['unwired_nets']==0, 'Routing violations or unwired nets'
        power = (flow/'power-grid.log').read_text().splitlines()
        for net in ('VDD','VSS'):
            assert power.count('POWER_GRID_OK '+net)==1
            assert power.count(f'[INFO PSM-0040] All shapes on net {net} are connected.')==1
        counts['power_grid_checks'] = 2
    def measured_command(argv, label):
        start = time.monotonic()
        try:
            return command(argv, work, label)
        finally:
            seconds[label] = round(time.monotonic()-start, 3)

    with record_failure(errors):
        result = measured_command([sys.executable,ROOT/'tools/zpdk45_drc.py','--layout',flow/'merged.gds',
                                   '--report',work/'merged.lyrdb'], 'drc')
        assert result.returncode in (0, 1), 'Merged DRC could not run'
        doc = load_tech()
        markers,warnings = report_counts(work/'merged.lyrdb',doc)
        counts['drc_markers_by_rule'] = {r['id']:markers[r['id']] for r in output_rules(doc) if r['id'] not in warnings}
        counts['density_markers_by_rule'] = {r:markers[r] for r in sorted(warnings)}
        require_clean_drc(counts['drc_markers_by_rule'],
                          (pdk/'libs.tech/klayout/drc/zpdk45.drc').read_text(), warnings)
        assert result.returncode==0, 'Merged DRC failed'

    def lvs(layout, cdl, label):
        return measured_command([sys.executable,ROOT/'tools/zpdk45_lvs.py','--layout',layout,
            '--routed-netlist',cdl,'--cell',top,'--report',work/(label+'.rpt')], label)

    before_timing = len(errors)
    for corner in ('tt', 'ss', 'ff'):
        with record_failure(errors):
            counts['timing_'+corner] = timing((flow/f'timing-{corner}.log').read_text())
            require_timing(counts['timing_'+corner], corner)
    if len(errors) == before_timing:
        # Every corner reads the one saved nominal network, including typical.
        spef_sha = sha(flow/'nominal.spef')
        counts['parasitics_sha256'] = spef_sha
        runner = Runner(flow,[flow/'routed.odb',pdk/'libs.tech/openroad/rc.tcl'],job_budget())
        runner.receipt = json.loads((flow/'flow.json').read_text())
        measurements['flow_stage_wall_seconds'] = {
            stage['name']: stage['wall_seconds'] for stage in runner.receipt['stages']}
        started = time.monotonic()
        with record_failure(errors):
            controls = check_controls(work, runner, lvs, top, source, sdc, counts, measurements)
            counts['controls'] = controls
            counts['negative_controls'] = len(controls)
        seconds['controls'] = round(time.monotonic()-started, 3)
        with record_failure(errors):
            assert sha(flow/'nominal.spef')==spef_sha, 'Nominal parasitics changed between corners'
            for stage in runner.receipt['stages']:
                if stage['name'].startswith('timing-'):
                    assert stage['inputs'][str(flow/'nominal.spef')]==spef_sha, 'Timing did not use the same SPEF'
    with record_failure(errors):
        result = lvs(flow/'merged.gds',flow/'routed.cdl','lvs')
        if result.returncode < 0:
            detail = tool_interruption('Routed LVS command', result.returncode, result.stderr)
            raise AssertionError(f'{detail}. See lvs.log.')
        if result.returncode == 2:
            detail = (result.stderr or '').strip().removeprefix('Error: ') or 'Routed LVS could not run'
            raise AssertionError(f'{detail}. See lvs.log.')
        assert result.returncode == 0, 'Routed LVS did not match. See lvs.log.'
        counts['lvs'] = read_netgen_report((work/'lvs.rpt').read_bytes(),top)
    write_json(work/'observations.json', {**counts, **measurements})
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, limits=limits, measurements=measurements)
