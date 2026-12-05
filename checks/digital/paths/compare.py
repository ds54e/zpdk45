# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare routed setup or hold paths against pinned ngspice."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from shutil import copyfileobj
from tempfile import mkdtemp, TemporaryFile
import time

from checks.common import ROOT, job_budget, write_json, single_thread_env
from env.check_tools import guarded_run
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow.run import sha
from generators.digital.flow.scripts import quote, setup
from generators.klayout.manifest import executable

from .combinational import combinational_vector
from .physical import Liberty, read_cdl, read_spef
from .results import (arrival_interval, blocked_control, load_control, metric, partition, render,
                      summarize, summary_values)
from .slice import prepare
from .spice import (LAUNCH, Simulator, arrival_window, full_trace, isolated_arc,
                    path_edges, setup_search)
from .timing import (Arc, canonical_port_loads, check_same_path, read_lookup, read_path,
                     report_command, sensitized_lookup, setup_candidates)
from .vector import NoStableSensitization, reachable_vector, side_pins

SMALL_DESIGNS = ('counter4', 'divider')
DESIGNS = (*SMALL_DESIGNS, 'fracn')
ADDED_LOAD_FF = 4.


# The fractional-N distributed-RC transient took 60.96 s in an earlier run.
# Keep the wider guard for the setup and hold sweeps.
PATH_COMMAND_HANG_SECONDS = 900
# The pinned ngspice version probe took 0.004 s.
PATH_VERSION_HANG_SECONDS = 60
# The fresh fractional-N flow for the path comparison took 176.561 s.
# An earlier whole-flow run took 285.968 s, including startup and handoff.
PATH_FLOW_HANG_SECONDS = 900


class NativeCommands:
    def __init__(self, out):
        self.ledger = out/'commands.jsonl'
        self.env = {**os.environ, 'ZPDK45_JOBS': str(min(job_budget(), 4)),
                    'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1',
                    'PYTHONDONTWRITEBYTECODE': '1'}

    def __call__(self, command, cwd, log, timeout=PATH_COMMAND_HANG_SECONDS):
        start = time.monotonic()
        env = single_thread_env(self.env) if Path(command[0]).name == 'ngspice' else self.env
        row = dict(command=list(map(str, command)), cwd=str(cwd), log=str(log),
                   start_load=os.getloadavg(), exit_status=None)
        try:
            with TemporaryFile(dir=log.parent) as stream:
                result = guarded_run(command, operation=f'Path comparison {log.stem}',
                                     cwd=cwd, env=env, stdout=stream,
                                     stderr=subprocess.STDOUT, timeout=timeout)
                stream.seek(0)
                with log.open('wb') as finished:
                    copyfileobj(stream, finished)
            row['exit_status'] = result.returncode
            if result.returncode:
                raise ValueError(f'Command exited {result.returncode}. See {log}')
        except subprocess.TimeoutExpired:
            row['exit_status'] = 'timeout'
            raise
        except OSError:
            row['exit_status'] = 'could not start'
            raise
        finally:
            row['wall_seconds'] = round(time.monotonic()-start, 3)
            with self.ledger.open('a') as stream:
                stream.write(json.dumps(row)+'\n')


def openroad(native, out, name, base, commands):
    script = out/(name+'.tcl')
    script.write_text('set_thread_count 1\n'+base+'\n'+'\n'.join(commands)+'\nexit\n')
    log = out/(name+'.log')
    native([executable('openroad'), '-exit', script.name], out, log)
    return log.read_text()


def timing_base(pdk, libraries, sdc, flow, spef):
    return (setup(pdk, libraries, sdc, flow/'routed.odb') + 'set_propagated_clock [all_clocks]\n'
            + f'read_spef {quote(spef)}\n')


def paired_view_order(libraries, paths, digests):
    entries = libraries.record['files']
    return all(entries[path.name]['view'] == role and entries[path.name]['sha256'] == digests[path.name]
               for role, path in zip(('min', 'max'), paths, strict=True))


def split_arc_reports(log, prefix, count):
    """Validate the complete marker sequence before returning any report bodies."""
    sections = re.split(rf'^({re.escape(prefix)}[0-9]+)$', log, flags=re.M)
    markers = sections[1::2]
    for index, marker in enumerate(markers):
        if index >= count:
            raise ValueError(f'Unexpected arc report marker {marker} after {count} requested reports')
        expected = f'{prefix}{index}'
        if marker != expected:
            raise ValueError(f'Expected arc report marker {expected}, found {marker}')
    if len(markers) < count:
        raise ValueError(f'Missing arc report marker {prefix}{len(markers)}')
    return sections[2::2]


def checked_arc_report_blocks(log, prefix, count):
    """Require rejection of a renumbered marker in the completed native log."""
    blocks = split_arc_reports(log, prefix, count)
    if count == 0:
        return blocks
    expected = f'{prefix}{count-1}'
    renumbered = f'{prefix}{count}'
    damaged = re.sub(rf'^{re.escape(expected)}$', renumbered, log, count=1, flags=re.M)
    try:
        split_arc_reports(damaged, prefix, count)
    except ValueError as error:
        if str(error) != f'Expected arc report marker {expected}, found {renumbered}':
            raise
    else:
        raise ValueError(f'Renumbered arc report marker {renumbered} was accepted')
    return blocks


def lookup_arcs(native, out, base, path, lib, *, clock_branch=True):
    data = path.data_arcs
    clocks = (*path.clock_arcs[0], *path.clock_arcs[1]) if clock_branch else ()
    unique = {arc.key: arc for arc in (*data, *clocks)}
    setup_arc = Arc(path.capture_clock[-1], path.data[-1])
    prefix = 'PATH_ARC_'
    commands = [report_command(path.group, path)]
    for index, arc in enumerate([*unique.values(), setup_arc]):
        commands += [f'puts {prefix}{index}',
                     f'report_dcalc -from {quote(arc.source.pin)} -to {quote(arc.sink.pin)} -max -digits 9']
    log = openroad(native, out, 'sta-lookup', base, commands)
    sections = checked_arc_report_blocks(log, prefix, len(unique)+1)
    result = {arc.key: read_lookup(block, lib, arc, arc.sink.delay_ps)
              for arc, block in zip(unique.values(), sections[:-1], strict=True)}
    result[setup_arc.key] = read_lookup(sections[-1], lib, setup_arc, path.setup_ps, setup=True)
    return result


def isolate(sim, design, path, lookups, vector, clock_branch, liberty):
    clock_arcs = (*path.clock_arcs[0], *path.clock_arcs[1]) if clock_branch else ()
    arcs = {arc.key: arc for arc in (*path.data_arcs, *clock_arcs)}
    rows, deltas, selections = [], {}, {}
    for index, arc in enumerate(arcs.values()):
        lookup = lookups[arc.key]
        sequential = arc == path.data_arcs[0]
        active = lookup
        if not sequential:
            side = {pin: vector.fixed[net] for pin, net in side_pins(design, arc).items()}
            active = sensitized_lookup(liberty, arc, lookup, side)
        values = isolated_arc(sim, f'isolated-{index:02d}', design, arc, active,
                              vector.fixed, sequential=sequential)
        description = f"`{arc.source.pin} → {arc.sink.pin}`"
        rows.extend([
            metric(description+' delay', active.value_ps, values['delay'], active),
            metric(description+' table slew', active.table_slew_ps, values['slew'], active),
        ])
        deltas[arc.key] = values['delay'] - active.value_ps
        selections[arc.key] = active.value_ps - lookup.value_ps
        rows[-2].update(path_condition=lookup.condition, path_table_ps=lookup.value_ps,
                        condition_delta_ps=selections[arc.key])
    setup_lookup = lookups[path.capture_clock[-1].pin, path.data[-1].pin]
    setup = setup_search(sim, 'isolated-setup', design, path,
                         setup_lookup.input_ps, setup_lookup.second, load=4.)
    estimate = setup['estimate_ps']
    rows.append(metric('Capture setup (4 fF Liberty bench load)', path.setup_ps, estimate,
                       setup_lookup, lookup_kind='setup'))
    return rows, deltas, selections, estimate-path.setup_ps, setup


def measure_phase(sim, name, design, slice_, path, vector, lookups, *, branch, phase):
    mode = {}
    for label, lumped in (('distributed', False), ('lumped', True)):
        prefix = f'{name}-{label}'
        trace = full_trace(sim, prefix, slice_, path, vector, clock_branch=branch,
                           capture_phase=phase, lumped=lumped)
        _, data, capture, _, _ = edges = path_edges(trace, path, slice_, branch, phase)
        clk, pin = path.capture_clock[-1], path.data[-1]
        data_at, data_slew = data[pin.pin]
        clk_at, clk_slew = capture[clk.pin]
        setup = setup_search(sim, prefix+'-setup', design, path, data_slew, clk_slew,
                             load=slice_.networks[slice_.capture_q], lumped=lumped,
                             data_shape=trace.shape(pin.pin, pin.rising, data_at, data_slew),
                             clock_shape=trace.shape(clk.pin, clk.rising, clk_at, clk_slew))
        mode[label] = summarize(path, edges, setup, lookups, branch, phase)
    return mode


def select_setup_path(worst, candidates, vector_for):
    """Try register paths in slack order and give the first stable-side witness."""
    try:
        return worst, vector_for(worst), None
    except NoStableSensitization as error:
        reason = str(error)
    tried = {worst.signature()}
    count = 8
    while True:
        paths = candidates(count)
        for path in paths:
            signature = path.signature()
            if signature in tried:
                continue
            tried.add(signature)
            try:
                return path, vector_for(path), reason
            except NoStableSensitization:
                continue
        if len(paths) < count:
            raise NoStableSensitization(reason)
        count *= 2


def compare(top, flow, out, pdk, native):
    print(f'{top}: audit routed timing, netlist and parasitics', flush=True)
    out.mkdir()
    example = ROOT/'examples/digital'/top
    sdc = example/(top+'.sdc')
    library = pdk/'libs.ref/zpdk45_std'
    cdl_path = library/'cdl/zpdk45_std.cdl'
    libraries = read(pdk/LIBERTY_PATH)
    views = libraries.timing('tt')
    pair = len(views) == 2
    digests = {path.name: sha(path) for path in views}
    if pair and not paired_view_order(libraries, views, digests):
        raise ValueError('Expected minimum Liberty for early timing and maximum Liberty for late timing')
    model = pdk/'libs.tech/ngspice/zpdk45_mc.lib'
    cdl = cdl_path.read_text()
    lib = Liberty(views[-1].read_text())
    design = read_cdl((flow/'routed.cdl').read_text(), top, cdl)
    nets = design.terminals(lib)
    spef_path = flow/'nominal.spef'
    spef = read_spef(spef_path.read_text())
    compact = read_path((flow/'timing-tt.log').read_text(), detailed=False)
    base = timing_base(pdk, views, sdc, flow, spef_path)
    detailed = openroad(native, out, 'sta-path', base, [
        report_command(compact.group, compact),
        'write_sdc -no_timestamp -digits 12 canonical.sdc',
    ])
    path = read_path(detailed, detailed=True)
    check_same_path(compact, path)
    worst = path

    def candidates(count):
        report = openroad(native, out, f'sta-setup-candidates-{count}', base,
                          [report_command(worst.group, registers=True, path_count=count)])
        return setup_candidates(report)

    def vector_for(candidate):
        if top in SMALL_DESIGNS:
            return reachable_vector(top, design, candidate)
        directory = out if candidate is worst else Path(mkdtemp(prefix='setup-cone-', dir=out))
        return combinational_vector(directory, native, design, candidate)

    path, vector, fallback = select_setup_path(worst, candidates, vector_for)
    early = None
    failures = []
    if pair:
        early_log = openroad(native, out, 'sta-early-path', base,
                             [report_command(path.group, path, mode='min')])
        early = read_path(early_log, detailed=True, mode='min')
        if early.signature() != path.signature():
            raise ValueError('Early timing selected a different path or edge')
    port_loads = canonical_port_loads((out/'canonical.sdc').read_text(), design.ports)
    branch = top in SMALL_DESIGNS
    modes = {'ideal clocks': False}
    if branch:
        modes['simulated clock branch'] = True
    slices = {name: prepare(design, path, lib, spef, port_loads, nets, clock_branch=clock)
              for name, clock in modes.items()}
    lookups = lookup_arcs(native, out, base, path, lib, clock_branch=branch)
    sim = Simulator(out/'spice', model, cdl, native)
    print(f'{top}: isolated arcs and capture at STA lookup coordinates', flush=True)
    isolated, lookup_delay, selections, lookup_setup, isolated_setup = isolate(
        sim, design, path, lookups, vector, branch, lib)
    result = dict(design=top, status='measured', corner='tt',
                  inputs_sha256={**digests, **{p.name: sha(p) for p in (cdl_path, model,
                      sdc, spef_path, flow/'timing-tt.log', flow/'routed.cdl', flow/'routed.odb')}},
                  timing_path=asdict(path), worst_setup_path=asdict(worst),
                  setup_fallback_reason=fallback, reachability=vector.proof, isolated=isolated,
                  isolated_setup=isolated_setup, modes={})
    for index, (name, is_branch) in enumerate(modes.items()):
        slice_ = slices[name]
        phases = {}
        for phase in ('high', 'low'):
            print(f'{top}: {name}, capture clock {phase} at D arrival', flush=True)
            runs = measure_phase(sim, f'mode-{index}-{phase}', design, slice_, path, vector,
                                 lookups, branch=is_branch, phase=phase)
            runs['split'] = partition(path, summary_values(runs['distributed']),
                                      summary_values(runs['lumped']), lookup_delay,
                                      lookup_setup, is_branch, selections)
            if early is not None:
                observed = summary_values(runs['distributed'])['arrival']['spice_ps']
                interval = arrival_interval(early.arrival_ps, path.arrival_ps, observed)
                runs['arrival_interval'] = interval
                lumped = summary_values(runs['lumped'])['arrival']['spice_ps']
                runs['lumped_arrival_interval'] = arrival_interval(early.arrival_ps, path.arrival_ps,
                                                                  lumped)
                if not interval['passed']:
                    failures.append(f'{name}, capture clock {phase}: DC arrival {observed:.6g} ps '
                                    f'outside the early and late interval '
                                    f'[{early.arrival_ps:.6g}, {path.arrival_ps:.6g}] ps with tolerance')
            phases[phase] = runs
        last = path.data_arcs[-1]
        arc_name = f'`{last.source.pin} → {last.sink.pin}`'
        isolated_delay = next(row['spice_ps'] for row in isolated
                              if row['metric'] == arc_name+' delay')
        high_delay, low_delay = (next(row['spice_ps'] for row in run['distributed']['rows']
                                      if row['metric'] == 'Data '+arc_name+' delay')
                                 for run in phases.values())
        mode = dict(capture_phases=phases,
                    last_arc=dict(arc=arc_name, isolated_delay_ps=isolated_delay,
                                  high_minus_isolated_ps=high_delay-isolated_delay,
                                  low_minus_isolated_ps=low_delay-isolated_delay,
                                  low_minus_high_ps=low_delay-high_delay),
                    network_audit=[dict(asdict(net), retained=sorted(net.retained),
                                        total_liberty_ff=net.total_ff)
                                   for net in slice_.networks.values()])
        result['modes'][name] = mode

    print(f'{top}: added load and controlling-value controls', flush=True)
    launch_q, capture_d = path.data[0], path.data[-1]
    load_driver = next((p for p in path.data
                        if p.load_ff is not None and design.signal(p.pin) in spef.wires), None)
    if load_driver is None:
        raise ValueError('The added-load control needs an annotated driver')
    control_net = design.signal(load_driver.pin)
    load_spef = out/'added-load.spef'
    load_spef.write_text(spef.with_load(control_net, load_driver.pin, ADDED_LOAD_FF))
    loaded_report = openroad(native, out, 'sta-added-load',
                             timing_base(pdk, views, sdc, flow, load_spef),
                             [report_command(path.group, path)])
    loaded_path = read_path(loaded_report, detailed=True)
    if loaded_path.signature() != path.signature():
        raise ValueError('Added load timing selected a different path or edge')
    loaded = prepare(design, loaded_path, lib, read_spef(load_spef.read_text()),
                     port_loads, nets, clock_branch=False)
    trace = full_trace(sim, 'added-load', loaded, loaded_path, vector, clock_branch=False,
                       capture_phase='low')
    _, loaded_edges, _, _, _ = path_edges(trace, loaded_path, loaded, False, 'low')
    baseline = result['modes']['ideal clocks']['capture_phases']['low']['distributed']
    baseline_sim = summary_values(baseline)['arrival']['spice_ps']
    load = load_control(path.arrival_ps, loaded_path.arrival_ps, baseline_sim,
                        loaded_edges[capture_d.pin][0]-LAUNCH)
    load.update(added_ff=ADDED_LOAD_FF, net=control_net, driver=load_driver.pin,
                capture_data_phase='low')

    blocked_slice = slices['ideal clocks']
    blocked_trace = full_trace(sim, 'blocked', blocked_slice, path, vector,
                               clock_branch=False, capture_phase='low', blocked=True)
    start, stop = arrival_window(blocked_trace, path)
    blocked_trace.edge(launch_q.pin, launch_q.rising, start, stop)
    blocked = blocked_control(blocked_trace, vector.blocked_cell_output, capture_d.pin, start, stop)
    blocked.update(net=vector.blocked_net, pin=vector.blocked_pin,
                   value=1-vector.fixed[vector.blocked_net])
    result['controls'] = dict(load=load, blocked=blocked)
    if pair:
        detected = not paired_view_order(libraries, views[::-1], digests)
        result['controls']['exchanged_libraries'] = dict(detected=detected)
        if not detected:
            failures.append('exchanged Liberty libraries were accepted')
    if not load['passed']:
        failures.append('added-load arrival shift did not agree with STA')
    if not blocked['blocked']:
        failures.append('a transition survived the controlling value')
    if failures:
        result['status'] = 'failed comparison'
        result['failures'] = failures
    write_json(out/'comparison.json', result)
    (out/'comparison.md').write_text(render(result))
    if failures:
        raise ValueError(f"{top}: {', '.join(failures)}")
    print(f'{top}: {out/"comparison.md"}', flush=True)


def main(argv=None):
    from env.python_requirement import require_python
    from .clock_wires import CORNERS as CLOCK_CORNERS, compare_clock_wires
    from .hold import CORNERS, compare_hold
    from .hold_cells import characterize
    require_python()
    parser = argparse.ArgumentParser(prog='sh checks/digital/paths/compare.sh',
                                     description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    parser.add_argument('--design', choices=DESIGNS, action='append')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--hold', action='store_true', help='compare worst minimum-delay paths')
    mode.add_argument('--cells', action='store_true', help='compare simultaneous inputs in isolated cells')
    mode.add_argument('--clock-wires', action='store_true', help='compare routed clock wire parasitics')
    parser.add_argument('--cell', action='append', help='limit the isolated grid to named shipped cells')
    parser.add_argument('--corner', choices=CLOCK_CORNERS, action='append',
                        help='select corners for hold, isolated cells, or clock wires')
    parser.add_argument('--flow-root', type=Path,
                        help='read existing flow outputs from this directory instead of routing again')
    args = parser.parse_args(argv)
    if args.corner and not (args.hold or args.cells or args.clock_wires):
        parser.error('--corner is available with --hold, --cells or --clock-wires')
    if args.corner and not args.clock_wires and set(args.corner) - set(CORNERS):
        parser.error('the slow corner is available with --clock-wires')
    if args.cell and not args.cells:
        parser.error('--cell is available with --cells')
    if args.cells and (args.design or args.flow_root):
        parser.error('isolated cells use the kit installation and do not take a design or flow')
    out, pdk = args.out.resolve(), args.pdk.resolve()
    try:
        out.mkdir(parents=True)
        native = NativeCommands(out)
        version = out/'ngspice-version.log'
        native([executable('ngspice'), '--version'], out, version, timeout=PATH_VERSION_HANG_SECONDS)
        if not re.search(r'\bngspice-44\.2(?![\w.])', version.read_text()):
            raise ValueError('The comparison requires pinned ngspice 44.2')
        # Each ngspice run can use about two processors on the shared machine.
        jobs = max(1, min(6, job_budget())//2)
        if args.cells:
            characterize(out, pdk, native, args.corner or CORNERS, args.cell, jobs=jobs)
            return 0
        passed = True
        for top in dict.fromkeys(args.design or (DESIGNS if args.hold or args.clock_wires else SMALL_DESIGNS)):
            flow = args.flow_root.resolve()/top if args.flow_root else out/'flow'/top
            if not args.flow_root:
                source = ROOT/'examples/digital'/top
                native([executable('python'), '-B', ROOT/'tools/zpdk45_flow.py', '--top', top,
                        '--verilog', source/(top+'.v'), '--sdc', source/(top+'.sdc'),
                        '--out', flow, '--pdk', pdk], ROOT, out/(top+'-flow.log'), timeout=PATH_FLOW_HANG_SECONDS)
            if args.clock_wires:
                compare_clock_wires(top, flow, out/top, pdk, native,
                                    tuple(dict.fromkeys(args.corner or CLOCK_CORNERS)))
            elif args.hold:
                (out/top).mkdir(exist_ok=True)
                for corner in dict.fromkeys(args.corner or ('tt',)):
                    passed = compare_hold(top, flow, out/top/corner, pdk, native, corner, jobs=jobs) and passed
            else:
                compare(top, flow, out/top, pdk, native)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0 if passed else 2
