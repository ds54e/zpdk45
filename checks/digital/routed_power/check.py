# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure counter power from routed geometry and simulated activity."""

import argparse
import fcntl
from itertools import pairwise
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import mkdtemp
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget, write_json
from checks.digital.routed_power import activity, inputs, native
from checks.digital.routed_power.inputs import CELL_WIRE, TOP, VIEWS, WIRE_CORNERS
from checks.digital.routed_spef.oracle import remove_net
from checks.digital.sram_ctrl import score
from checks.digital.sram_ctrl.sta import Rejected, require
from generators.digital.flow.run import Runner, StageFailure, run as digital_flow
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx import routed
from generators.klayout.manifest import executable

EXAMPLE = ROOT / 'examples/digital' / TOP
MODELS = LIBERTY_PATH.parent / 'verilog/zpdk45_std.v'


def simulate(work, models, netlist, yosys_sha, jobs):
    runner = Runner(work, [], jobs)
    (work / models.path).write_bytes(models.raw)
    (work / netlist.path).write_bytes(netlist.raw)
    script = work / 'activity.ys'
    script.write_text(f'read_verilog {models.path} {netlist.path}\nprep -top {TOP}\n'
                      f'sim -q -clock clk -zinit -timescale 1ps -width {activity.PERIOD_PS} '
                      f'-n {activity.CYCLES + 1} -vcd simulation.vcd\n')
    runner.stage('activity', [executable('yosys'), '-s', script],
                 [script, work / models.path, work / netlist.path], ['simulation.vcd'])
    raw = inputs.file(work / 'simulation.vcd')
    (work / 'activity.vcd').write_text(activity.window_vcd(raw.text), encoding='ascii')
    stage, = runner.receipt['stages']
    require(stage['outputs']['simulation.vcd'] == raw.sha and stage['executable_sha256'] == yosys_sha,
            'provenance', 'Simulation VCD or Yosys differs from its bound digest')
    return raw


def rejected(operation, category, diagnostic):
    try:
        operation()
    except Rejected as error:
        require(error.category == category and diagnostic in str(error), 'control',
                f'Expected {category} with {diagnostic!r}, observed {error.category}: {error}')
        return dict(status='refused', category=category, diagnostic=str(error))
    raise Rejected('control', f'Unexpected acceptance, expected {diagnostic!r}')


def negative_controls(folder, pdk, routed_wires, route_inputs, flow_sha, vcd, views, record, def_file, measure):
    folder.mkdir()
    controls = {}
    controls['missing_spef'] = rejected(
        lambda: inputs.read_routed(folder, route_inputs, flow_sha, 'typ'), 'spef', 'Missing routed SPEF file')
    controls['missing_vcd'] = rejected(lambda: activity.validate(folder / 'absent.vcd', routed_wires.pins),
                                       'activity', 'Missing or empty VCD activity file')
    empty = folder / 'empty.vcd'
    empty.touch()
    controls['empty_vcd'] = rejected(lambda: activity.validate(empty, routed_wires.pins),
                                     'activity', 'Missing or empty VCD activity file')
    zero = folder / 'zero-toggle.vcd'
    header, initial = vcd.text.split('\n$dumpvars\n', 1)
    zeros = initial.split('\n$end\n', 1)[0]
    zero.write_text(f'{header}\n$dumpvars\n{zeros}\n$end\n#{activity.WINDOW_PS}\n')
    controls['zero_toggle_vcd'] = rejected(lambda: activity.validate(zero, routed_wires.pins),
                                           'activity', 'Zero-toggle VCD clock window')

    missing_clock = folder / 'missing-clock.spef'
    missing_clock.write_text(remove_net(routed_wires.source.text, 'clk'), encoding='ascii')
    changed = inputs.file(missing_clock)
    controls['missing_clock_spef'] = rejected(
        lambda: measure(('tt', 'typ', 'missing-clock', 'max'), routed_wires, changed),
        'annotation', 'Unannotated clock net clk in routed SPEF')

    swapped = folder / 'swapped'
    swapped.mkdir()
    for (corner, view), library in views.items():
        content = views['ff', view] if (corner, view) == ('ss', 'max') else library
        (swapped / library.path).write_bytes(content.raw)
    (swapped / record.path).write_bytes(record.raw)
    controls['swapped_liberty'] = rejected(
        lambda: inputs.load_candidates(pdk, swapped, power_record_sha256=record.sha), 'liberty',
        f'Candidate Liberty digest differs: {views["ss", "max"].path}')

    stale = folder / 'routed.def'
    stale.write_bytes(def_file.raw + b'\n')
    altered = dict(route_inputs, **{'routed.def': routed.digest(stale)})
    controls['stale_routed_def'] = rejected(
        lambda: inputs.validate_extraction(routed_wires.source, score.decode(routed_wires.receipt.raw),
                                           altered, flow_sha, 'typ'),
        'provenance', 'Stale routed DEF digest in SPEF extraction receipt')
    return controls


def compare(routed_result, placement_result):
    return native.quantities({key: value - placement_result['power']['w'][key]
                             for key, value in routed_result['power']['w'].items()})


def separate_output(out, *sources):
    return all(not out.is_relative_to(source) and not source.is_relative_to(out) for source in sources)


def run(pdk, candidate_dir, work, out, *, power_record_sha256=inputs.POWER_RECORD_SHA256):
    started = monotonic()
    jobs = job_budget()
    timing, power_record, views = inputs.load_candidates(pdk, candidate_dir, power_record_sha256=power_record_sha256)
    (work / power_record.path).write_bytes(power_record.raw)
    tool = score.lock_identity()
    sta_command = score.pinned_tool(tool)
    flow = work / 'route'
    source, sdc_path = EXAMPLE / f'{TOP}.v', EXAMPLE / f'{TOP}.sdc'
    sdc = inputs.file(sdc_path)
    runner = digital_flow(TOP, [source], sdc_path, flow, pdk, jobs)
    top, files, flow_sha, installed = routed.completed_flow(flow, pdk)
    require(top == TOP, 'provenance', 'Unexpected routed design')
    saved = {name: inputs.file(flow / name) for name in ('routed.v', 'routed.def', 'merged.gds')}
    flow_record = inputs.file(flow / 'flow.json')
    stages = {row['name']: row for row in runner.receipt['stages']}
    versions = inputs.file(flow / 'tool-versions.json')
    require(flow_record.sha == flow_sha and all(value.sha == files[name] for name, value in saved.items())
            and versions.sha == stages['tool-identity']['outputs']['tool-versions.json']
            and sdc.sha == stages['parasitics']['inputs'][str(sdc_path)], 'provenance',
            'Route, tool versions or constraints changed after routing')
    tool.update(score.decode(versions.raw), sta_executable_sha256=routed.digest(sta_command))
    require(tool['sta'] == tool['opensta_version'] == '3.1.0', 'native', 'Expected OpenSTA 3.1.0')

    extracted = {}
    for wire in WIRE_CORNERS:
        folder = work / f'layout-{wire}'
        routed.run(pdk, flow, wire, folder)
        extracted[wire] = inputs.read_routed(folder, files, flow_sha, wire)
        print(f'Routed SPEF {wire}: verified', flush=True)
    inputs.check_capacitance(extracted)
    typical = extracted['typ']
    placement = inputs.read_placement(flow, stages['parasitics'], files, typical)

    simulation = work / 'simulation'
    verilog = saved['routed.v']
    models = inputs.file(pdk / MODELS)
    require(models.sha == installed[str(MODELS)], 'provenance', 'Simulation Verilog models changed after routing')
    raw = simulate(simulation, models, verilog, stages['synthesis']['executable_sha256'], jobs)
    trace, window, traces = activity.validate(simulation / 'activity.vcd', typical.pins)
    provenance = (saved['routed.def'], saved['merged.gds'], flow_record, versions, timing, power_record, models, raw,
                  inputs.file(simulation / 'flow.json', 'simulation-receipt.json'))
    replay = work / 'opensta'
    (replay / 'inputs').mkdir(parents=True)

    def measure(key, wires, source=None):
        case = native.case_for(key, wires, source if source is not None else wires.source, trace,
                               views[key[0], key[-1]], sdc, verilog, provenance)
        return native.measure(case, wires, tool, sta_command, replay, out, window, traces)

    measurements = {}
    for corner, wire in CELL_WIRE.items():
        for view in VIEWS:
            rc = extracted[wire]
            layout = measure((corner, wire, 'power', view), rc)
            estimate = measure((corner, 'placement', 'power', view), placement)
            measurements.setdefault(corner, {})[view] = dict(
                wire_corner=wire, routed=layout, placement=estimate,
                routed_minus_placement=dict(power=compare(layout, estimate),
                    capacitance_ff=rc.capacitance()['total_ff'] - placement.capacitance()['total_ff']))
            print(f'Power {corner}/{wire} {view}: verified', flush=True)

    sweep = {}
    for view in VIEWS:
        readings = {wire: measure(('tt', wire, 'power', view), extracted[wire])
                    for wire in ('low', 'high')}
        readings['typ'] = measurements['tt'][view]['routed']
        low, typ, high = (readings[wire]['power']['w']['switching'] for wire in WIRE_CORNERS)
        require(low < typ < high, 'power', f'Routed switching must increase from low to typ to high at tt/{view}')
        sweep[view] = {wire: readings[wire] for wire in WIRE_CORNERS}
    controls = negative_controls(work / 'controls', pdk, typical, files, flow_sha, trace, views, power_record,
                                 saved['routed.def'], measure)
    staged = replay / typical.source.staged
    original = staged.read_bytes()
    try:
        staged.write_bytes(extracted['high'].source.raw)
        controls['changed_staged_spef'] = rejected(
            lambda: measure(('tt', 'typ', 'changed-staged-spef', 'max'), typical),
            'provenance', f'Staged input digest differs: {typical.source.path}')
    finally:
        staged.write_bytes(original)
    require(routed.digest(sta_command) == tool['sta_executable_sha256'], 'provenance',
            'Pinned OpenSTA changed during the check')

    return dict(schema_version=1, status='pass', top=TOP, wall_seconds=round(monotonic() - started, 3),
                tool_versions=tool, route_inputs_sha256=files, route_receipt_sha256=flow_sha,
                power_record_sha256=power_record.sha, timing_record_sha256=timing.sha,
                candidate_liberties_sha256={lib.path: lib.sha for lib in views.values()},
                routed_spef={wire: dict(spef_sha256=rc.source.sha, extraction_sha256=rc.receipt.sha,
                                        wire_capacitance=rc.capacitance()) for wire, rc in extracted.items()},
                placement_spef=dict(spef_sha256=placement.source.sha, wire_capacitance=placement.capacitance()),
                activity=dict(vcd_sha256=trace.sha, simulation_vcd_sha256=raw.sha, scope=TOP,
                              opensta_clock_reference='virtual',
                              interval_ps=[0, window.end], duration_s=window.seconds,
                              clock_period_ps=activity.PERIOD_PS, clock_cycles=activity.CYCLES,
                              per_net={name: signal.summary() for name, signal in traces.items()}),
                measurements=measurements, tt_switching_over_wire_corners=sweep, negative_controls=controls)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--pdk', required=True, type=Path, action='append')
    parser.add_argument('--candidate-dir', type=Path, action='append')
    pin_option = '--power-record-sha256'
    parser.add_argument(pin_option, nargs='?', action='append', default=[], metavar='SHA256',
                        help='expected SHA-256 of the candidate power-record.json')
    parser.add_argument('--out', required=True, type=Path, action='append')
    tokens = sys.argv[1:] if argv is None else list(argv)
    args, extras = parser.parse_known_args(tokens)
    pins = args.power_record_sha256
    pin_missing = None in pins
    if extras:
        # A hyphen-prefixed pin value can appear as an unrecognized option.
        if not (pin_missing and len(extras) == 1 and extras[0].startswith('-') and extras[0] not in ('-', '--')
                and (pin_option, extras[0]) in pairwise(tokens)):
            parser.error(f'unrecognized arguments: {" ".join(extras)}')
    path_options = (args.pdk, args.candidate_dir or [ROOT / 'build/candidate-liberty'], args.out)
    if pin_missing and any(len(paths) != 1 for paths in path_options):
        parser.error('Output and input directories must be unambiguous')
    if prefix := os.environ.get('ZPDK_TOOLS_PREFIX'):
        os.environ.setdefault('TOOLS_PREFIX', prefix)
    pdk_path, candidate_path, out_path = (paths[-1] for paths in path_options)
    pdk, candidates, out = (path.resolve() for path in (pdk_path, candidate_path, out_path))
    separate = separate_output(out, pdk, candidates)
    directory_error = 'Output and input directories must be separate'
    try:
        require(not pin_missing or separate, 'provenance', directory_error)
        if separate:
            out.mkdir(parents=True, exist_ok=True)
        require(separate or out.is_dir(), 'provenance', directory_error)
        # Lock the directory itself so an overlap creates no lock file in the inputs.
        lock_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if pin_missing:
                require(os.path.samestat(os.fstat(lock_fd), os.stat(out, follow_symlinks=False))
                        and Path(os.path.realpath(out_path, strict=True)) == out,
                        'provenance', 'Output directory changed while acquiring the lock')
                current_inputs = (Path(os.path.realpath(path)) for path in (pdk_path, candidate_path))
                require(separate_output(out, *current_inputs), 'provenance', directory_error)
                try:
                    if stat.S_ISREG(os.lstat('result.json', dir_fd=lock_fd).st_mode):
                        os.unlink('result.json', dir_fd=lock_fd)
                except FileNotFoundError:
                    pass
                raise Rejected('liberty', f'argument {pin_option}: expected one argument')
            result = out / 'result.json'
            if separate or not result.is_dir():
                result.unlink(missing_ok=True)
            require(separate, 'provenance', directory_error)
            work = Path(mkdtemp(prefix='run-', dir=out))
            pin = pins[-1] if pins else inputs.POWER_RECORD_SHA256
            report = run(pdk, candidates, work, out, power_record_sha256=pin)
            pending = work / 'result.json'
            write_json(pending, score.json_value(report))
            pending.replace(result)
        finally:
            os.close(lock_fd)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AssertionError, StageFailure,
            subprocess.SubprocessError) as error:
        print(f'Routed digital power refused: {error}', file=sys.stderr)
        return 1
    print('Routed digital power: pass', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
