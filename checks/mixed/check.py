#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the typical converter, its die layout and its published corner readings."""
import json
import os
import re
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, CheckFailure, command, main, write_json
from checks.digital.paths.spice import Simulator
from checks.digital.ramp.check import HOLD_NETS
from checks.mixed import converter, corners, layout_check
from checks.mixed.measurement import assess
from env.lock import load_lock
from generators.klayout.manifest import check_version, executable


NGSPICE_TIMEOUT_S = 600


class SimulationSignal(RuntimeError):
    """The simulator process was terminated by a signal."""


def simulate(argv, directory, log, *, timeout=NGSPICE_TIMEOUT_S):
    """Record the Linux wait4 peak RSS of this ngspice process, including on failure."""
    started = time.monotonic()
    timed_out = False
    with log.open('w') as output, subprocess.Popen(
            argv, cwd=directory, stdout=output, stderr=subprocess.STDOUT,
            env={**os.environ, 'OMP_NUM_THREADS': '1'}) as process:
        while True:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                break
            if time.monotonic() - started >= timeout:
                timed_out = True
                os.kill(process.pid, signal.SIGKILL)
                _, status, usage = os.wait4(process.pid, 0)
                break
            time.sleep(.05)
        process.returncode = os.waitstatus_to_exitcode(status)
    metrics = dict(wall_s=round(time.monotonic()-started, 3), peak_rss_kib=usage.ru_maxrss,
                   exit_status=process.returncode)
    write_json(directory/'resources.json', metrics)
    if timed_out:
        raise TimeoutError(f'ngspice exceeded {timeout:g} s, see {log}')
    if process.returncode < 0:
        raise SimulationSignal(f'ngspice exited with {process.returncode}, see {log}')
    if process.returncode:
        raise RuntimeError(f'ngspice exited with {process.returncode}, see {log}')


def ngspice_version(work):
    probe = command([executable('ngspice'), '--version'], work/'ngspice-version.log', timeout=30)
    versions = re.findall(r'\bngspice-([^\s:]+)', probe.stdout + probe.stderr)
    if len(versions) != 1:
        raise ValueError('Could not identify the ngspice version')
    version, = versions
    pinned = next(pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
    check_version(version, pinned)
    return version


def run(out):
    if not {converter.LO, converter.HI}.issubset(converter.INPUTS_V):
        raise AssertionError('The input sweep must include both range endpoints')
    work = Path(tempfile.mkdtemp(prefix='run-', dir=out))
    version = ngspice_version(work)
    pdk = ROOT/'build/pdk'
    rtl = ROOT/'examples/digital/ramp_ctrl'
    hold_args = [arg for net in HOLD_NETS for arg in ('--hold-dont-touch', net)]
    command([sys.executable, ROOT/'tools/zpdk45_flow.py', '--top', 'ramp_ctrl',
             '--verilog', rtl/'ramp_ctrl.v', '--sdc', rtl/'ramp_ctrl.sdc',
             *hold_args, '--out', work/'flow'], work/'flow.log')
    module = json.loads((work/'flow/synth.json').read_text())['modules']['ramp_ctrl']
    summary = dict(max_step_ps=converter.STEP_PS, conversions=[], controls={})
    result = work/'measurements.json'

    def conversion(label, vin, design, *, bypass=False):
        directory = work/label
        directory.mkdir()
        cdl, order, devices = converter.libraries(directory, pdk, module, design, bypass=bypass)
        circuit, probes, model = converter.compose(design, order, pdk/'libs.tech/ngspice', vin)
        summary['devices'] = devices
        write_json(result, summary)
        sim = Simulator(directory/'spice', model, cdl, simulate, corner=converter.CORNER)
        trace = sim.trace('converter', circuit, probes, converter.END_PS, step=converter.STEP_PS)
        row = assess(trace, vin)
        converter.verify_supplies(design)
        return row | json.loads((sim.directory/'resources.json').read_text())

    for vin in converter.INPUTS_V:
        row = conversion(f'vin-{vin:g}', vin, converter.connections())
        if (row['code'] == converter.TIMEOUT_CODE) != (vin >= converter.TIMEOUT_REGION_V):
            raise AssertionError(f'Unexpected timeout classification at VIN={vin:g} V: code {row["code"]}')
        summary['conversions'].append(row)
        write_json(result, summary)
    if not {13, 14} <= {row['code'] for row in summary['conversions']}:
        raise AssertionError('The input sweep must produce both codes 13 and 14')

    def control(label, reason, design, *, vin=.625, bypass=False):
        try:
            conversion(label, vin, design, bypass=bypass)
        except AssertionError as exc:
            if not str(exc).startswith(reason):
                raise
            summary['controls'][label] = str(exc)
            write_json(result, summary)
        else:
            raise AssertionError(f'{label} escaped detection')

    design = converter.connections()
    a, b = (design['pins'][pin]['nets'] for pin in ('vin', 'vramp'))
    a['ANA'], b['ANA'] = b['ANA'], a['ANA']
    control('exchanged-pads', 'Input pad does not carry VIN', design)
    design = converter.connections()
    nets = design['blocks']['comparator']['nets']
    nets['VIN'], nets['VRAMP'] = nets['VRAMP'], nets['VIN']
    control('exchanged-comparator-inputs', 'Comparator polarity reversed', design)
    control('bypassed-sampler', 'Wrong code or done cycle', converter.connections(), bypass=True)
    design = converter.connections()
    design['blocks']['controller']['nets']['VDD'] = 'open_controller_supply'
    control('open-controller-supply', 'Controller VDD off supply', design)
    design = converter.connections()
    nets = design['blocks']['controller']['nets']
    nets['cmp'] = nets['VSS']
    for vin in converter.INPUTS_V:
        if vin < converter.TIMEOUT_REGION_V:
            control(f'comparator-tied-low-{vin:g}', 'Wrong code or done cycle: observed (15, 15)', design, vin=vin)
    result = dict(counts=dict(**summary['devices'], conversions=len(summary['conversions']),
                            controls=len(summary['controls']), max_step_ps=converter.STEP_PS),
                measurements=summary, tool_versions={'ngspice': version})
    result = layout_check.add_layout(work, pdk, result)
    summary['corners'] = corners.sweep(work, pdk, module, simulate)
    corner_rows = [(corner, row) for corner in corners.CORNERS
                   for row in summary['corners'][corner]['conversions']]
    errors = [f"{corner} VIN={row['input_v']:g} V: {row['note']}"
              for corner, row in corner_rows if row['completed'] is not True]
    result['counts'].update(corner_conversions=len(corner_rows),
                            corner_completed=len(corner_rows) - len(errors))
    control = summary['corners']['held_done_low']
    if (control['completed'] is not False or control['done_edge'] is not None
            or control['delay_ps'] is None):
        errors.append(f'Held-low done pad did not produce the expected incomplete conversion: {control}')
    write_json(work/'measurements.json', summary)
    errors.extend(corners.record_errors(summary['corners']))
    if errors:
        raise CheckFailure(errors, result['counts'], result['tool_versions'], measurements=summary)
    return result


if __name__ == '__main__':
    raise SystemExit(main('mixed', run))
