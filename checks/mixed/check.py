#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the typical converter, its die layout and its published corner readings."""
from functools import partial
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, CheckFailure, checkout_path, command, main, write_json
from checks.digital.paths.spice import Simulator
from checks.digital.ramp.check import HOLD_NETS
from checks.mixed import converter, corners, layout_check
from checks.mixed.execution import child_process, pinned_versions, timed_command
from checks.mixed.measurement import assess
from env.lock import load_lock
from generators.klayout.manifest import check_version, executable


NGSPICE_TIMEOUT_S = 600
# The slow-corner converter at VIN 0.875 V completed in 89.354 s under this 300 s guard.
CONVERTER_HANG_GUARD_S = 300
VERSION_HANG_GUARD_S = 60


class SimulationSignal(RuntimeError):
    """The simulator process was terminated by a signal."""


class SimulationTimeout(TimeoutError):
    """The simulator was still running at the hang deadline."""


def simulate(argv, directory, log, *, timeout=NGSPICE_TIMEOUT_S, omp_thread_limit=None, mode='transient', case=None):
    """Record the Linux wait4 peak RSS of this ngspice process, including on failure."""
    case = case or '/'.join(directory.parts[-2:])
    started = time.monotonic()
    env = {**os.environ, 'OMP_NUM_THREADS': '1'}
    if omp_thread_limit is not None:
        try:
            inherited_limit = int(env.get('OMP_THREAD_LIMIT', ''))
        except ValueError:
            inherited_limit = omp_thread_limit
        if inherited_limit > 0:
            omp_thread_limit = min(omp_thread_limit, inherited_limit)
        env['OMP_THREAD_LIMIT'] = str(omp_thread_limit)
    with log.open('w') as output, child_process(
            argv, started=started, timeout=timeout, interval=.05,
            cwd=directory, stdout=output, stderr=subprocess.STDOUT, env=env) as process:
        usage, timed_out = process.wait()
    metrics = dict(wall_s=round(time.monotonic()-started, 6), peak_rss_kib=usage.ru_maxrss,
                   exit_status=process.returncode, case=case, mode=mode, deck=Path(argv[-1]).name,
                   pinned_version=pinned_versions()['ngspice'], hang_guard_s=timeout,
                   outcome='timeout' if timed_out else 'signal' if process.returncode < 0 else 'exit')
    if Path(case).is_absolute():
        case = checkout_path(case)
    timeout_error = None
    if timed_out:
        timeout_error = SimulationTimeout(f'{case}: ngspice exceeded {timeout:g} s, see {checkout_path(log)}')
    receipt = directory/'resources.json'
    try:
        write_json(receipt, metrics)
    except OSError as exc:
        if timeout_error is None:
            raise
        reason = exc.strerror or type(exc).__name__
        timeout_error.add_note(f'Could not write execution record {checkout_path(receipt)}: {reason}')
    if timeout_error is not None:
        raise timeout_error
    if process.returncode < 0:
        raise SimulationSignal(f'{case}: ngspice exited with {process.returncode}, see {checkout_path(log)}')
    if process.returncode:
        raise RuntimeError(f'ngspice exited with {process.returncode}, see {checkout_path(log)}')


def ngspice_version(work):
    probe = timed_command([executable('ngspice'), '--version'], work/'ngspice-version.log',
                          mode='version', timeout=VERSION_HANG_GUARD_S)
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
    run_deck = partial(simulate, timeout=CONVERTER_HANG_GUARD_S, mode='converter')

    def conversion(label, vin, design, *, bypass=False):
        directory = work/label
        directory.mkdir()
        cdl, order, devices = converter.libraries(directory, pdk, module, design, bypass=bypass)
        circuit, probes, model = converter.compose(design, order, pdk/'libs.tech/ngspice', vin)
        summary['devices'] = devices
        write_json(result, summary)
        sim = Simulator(directory/'spice', model, cdl, run_deck, corner=converter.CORNER)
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
    summary['corners'] = corners.sweep(work, pdk, module, run_deck)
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
    if sys.argv[1:2] == ['comparator-package']:
        from checks.mixed import comparator_package

        comparator_package.main(sys.argv[2:])
    else:
        raise SystemExit(main('mixed', run))
