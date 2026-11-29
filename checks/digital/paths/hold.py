# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare minimum timing reports with same-edge transistor simulations."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
import os
import platform
import re

from checks.common import ROOT, write_json
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow.run import sha
from generators.digital.flow.scripts import quote
from generators.digital.stdcells.generate import topology

from .hold_spice import BEFORE, CLK, Q, STOP, HoldSlice, captured, clock_wave, hold_search, pulse_search
from .hold_vector import changing_stimulus, comb_arcs, held_vectors, search_vectors, sequential_cases
from .physical import Liberty, read_cdl, read_spef
from .results import load_control
from .slice import Circuit
from .spice import LAUNCH, Simulator, isolated_arc, wave
from .timing import (Arc, canonical_port_loads, check_same_path, read_lookup, read_path,
                     report_command, sensitized_lookup)
from .vector import side_pins

CORNERS = ('tt', 'ff')
MAX_EXHAUSTIVE = 12
HEURISTIC_LIMIT = 8


def machine():
    return f'{platform.system()} {platform.machine()}, {len(os.sched_getaffinity(0))} available CPUs'


def blocked_launch(row, run):
    """Identify a launch blocked by held side pins at the first path gate."""
    first_gate = next((point['pin'] for point in row['path']['data']
                       if point['pin'].endswith('/Y')), None)
    if first_gate is None:
        return None
    instance = first_gate.rsplit('/', 1)[0]
    if any(pin.startswith(instance+'/') for pin in run['result']['actual']['side_edges']):
        return None
    net = next(network['net'] for network in row['network_audit'] if network['driver'] == first_gate)
    before, after = run['stimulus']['proof']['path_values'][net]
    return first_gate if before == after else None


def empty_switching_outcome(row, case, state):
    if not any(point['pin'].endswith('/Y') and
               len(set(topology(point['master'])[0]) - {'Y', 'VDD', 'VSS'}) > 1
               for point in row['path']['data']):
        return 'no side gate on the path'
    witness = state.get('stationary_side_witness', row.get('stationary_side_witness'))
    if witness and witness['modulus_changes'] == (case == 'modulus_changes'):
        return 'no side input moves on the start edge'
    return 'start edge does not occur in the functional trace'


def render(result):
    lines = [f"# {result['design']} {result['corner'].upper()} hold comparison", '',
             f"Saved from {result['machine']}. Status **{result['status']}**.", '',
             '| Path | STA slack (ps) | Held margin (ps) | Difference (ps) | Table | Wire | Arc sense | Capture load | Remaining |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for name, row in result['paths'].items():
        if 'same_as' in row:
            continue
        path = row['path']
        split = row.get('split_ps', {})
        components = []
        for key in ('delta', 'table', 'wire', 'arc_sense', 'capture_phase', 'remaining'):
            precision = 0 if key in ('wire', 'capture_phase') else 3
            components.append(f'{split[key]:+.{precision}f}' if key in split else '—')
        start, end = path['data'][0]['pin'], path['data'][-1]['pin']
        lines.append(f"| {name} `{start}` → `{end}` | {path['slack_ps']:.3f} | "
                     f"{row['held']['margin_ps']:.3f} | {' | '.join(components)} |")
    lines += ['', 'Wire and capture load are shown in whole picoseconds. For register paths, '
              'each is the difference between two 1 ps capture brackets.', '',
              '| Path | Side input state | Cases tried / found | Margin (ps) | Loss (ps) | Outcome |',
              '| --- | --- | ---: | ---: | ---: | --- |']
    for name, row in result['paths'].items():
        if 'same_as' in row:
            lines.append(f"| {name} | Same path as {row['same_as']} | — | — | — | — |")
        for case, state in row.get('switching', {}).items():
            if case == 'modulus_changes' and result['design'] != 'divider':
                continue
            label = 'stated use' if case == 'in_use' else 'modulus changes'
            fastest = state['fastest']
            count = margin = loss = outcome = '—'
            if state['candidate_count']:
                count = f"{len(state['runs'])} / {state['candidate_count']}"
                if not fastest:
                    outcome = 'no sampled failure'
            else:
                outcome = empty_switching_outcome(row, case, state)
            if fastest:
                measured = fastest['result']['margin_ps']
                margin = f'{measured:.3f}'
                label += ' ('+', '.join(f'`{net}`' for net in
                                       fastest['stimulus']['proof']['switching_side_nets'])+')'
                blocked = blocked_launch(row, fastest)
                if blocked:
                    outcome = f'separate launch (timed arc blocked at `{blocked}`)'
                else:
                    loss = f"{row['held']['margin_ps']-measured:+.3f}"
            if any('error' in run for run in state['runs']):
                outcome = 'incomplete' if outcome == '—' else f'{outcome}. Incomplete search'
            lines.append(f'| {name} | {label} | {count} | {margin} | {loss} | {outcome} |')
    lines.append('')
    for name, row in result['paths'].items():
        errors = [run['error'] for group in row.get('switching', {}).values()
                  for run in group['runs'] if 'error' in run]
        for error in errors:
            lines.append(f"- {name} switching simulation failed. {error}")
        side = row.get('side_load_comparison')
        if side:
            lines.append(f"- {name} margin with clocked side D minus Liberty side D "
                         f"is {side['delta_ps']:+.3f} ps.")
        for control, data in row.items():
            if control.endswith('_control'):
                status = 'passed' if data['passed'] else 'failed'
                detail = f" The late capture reports **{data['report']}**." if 'report' in data else ''
                lines.append(f"- {name} {control.removesuffix('_control').replace('_', ' ')} "
                             f"control {status}.{detail}")
    return '\n'.join(lines)+'\n'


def measure(sim, label, slice_, *, lumped=False):
    path = slice_.path
    end = path.data[-1]
    proof = slice_.stimulus.proof
    from_bit = proof.get('data_before', int(not end.rising))
    to_bit = proof.get('data_after', int(end.rising))
    pulse = from_bit == to_bit
    side_pins_to_watch = {
        f'{arc.sink.instance}/{pin}': slice_.stimulus.changes[net]
        for arc in comb_arcs(path) for pin, net in side_pins(slice_.design, arc).items()
        if net in slice_.stimulus.changes
    }

    @lru_cache(None)
    def trial(offset):
        circuit, nodes = slice_.circuit(offset, lumped)
        points = [*path.data, *path.launch_clock[-1:]]
        observations = {point.pin: nodes[point.pin] for point in points}
        observations.update({pin: nodes[pin] for pin in side_pins_to_watch})
        if end.instance:
            observations.update({Q: nodes[Q], CLK: nodes[CLK]})
        trace = sim.trace(f'{label}-{trial.cache_info().misses:02d}', circuit, observations, STOP)
        result = captured(trace, bool(from_bit)) if end.instance else {}
        before = trace.at(end.pin, BEFORE)
        after = trace.samples[-1][trace.columns[end.pin]]
        if abs(before-from_bit) > .2 or abs(after-to_bit) > .2:
            raise ValueError(f'{label}: capture D or output failed to settle to its path values')
        crossings = trace.crossings(end.pin, .5, not from_bit, BEFORE, STOP)
        if not crossings and not pulse:
            raise ValueError(f'{label}: missing path endpoint transition')
        result.update(arrival_ps=crossings[0]-LAUNCH if crossings else None,
                      data_crossings_ps=[value-LAUNCH for value in crossings])
        if end.instance and crossings:
            result['capture_clock_level_at_arrival'] = trace.at(CLK, crossings[0])
        if slice_.clock_branch and end.instance:
            capture_edge, _ = trace.edge(CLK, True, BEFORE, STOP)
            launch_pin = path.launch_clock[-1].pin
            launch_edge, _ = trace.edge(launch_pin, True, BEFORE, STOP)
            result.update(launch_clock_ps=launch_edge-LAUNCH, capture_clock_ps=capture_edge-LAUNCH,
                          skew_ps=capture_edge-launch_edge)
        if pulse:
            index = trace.columns[end.pin]
            events = [row[0]-LAUNCH for row in trace.samples
                      if row[0] >= LAUNCH-64. and (row[index] < .8 if from_bit else row[index] > .2)]
            result['departure_window_ps'] = (events[0], events[-1]) if events else None
        if offset == 0. and side_pins_to_watch:
            result['side_edges'] = {}
            for pin, (old, new) in side_pins_to_watch.items():
                before = trace.at(pin, BEFORE)
                settled = trace.samples[-1][trace.columns[pin]]
                if abs(before-old) > .2 or abs(settled-new) > .2:
                    raise ValueError(f'{label}: side input {pin} did not reproduce its witnessed bits')
                edges = trace.crossings(pin, .5, bool(new), BEFORE, STOP)
                if len(edges) == 1:
                    _, slew = trace.edge(pin, bool(new), BEFORE, STOP)
                else:
                    slew = None
                result['side_edges'][pin] = dict(crossings_ps=[t-LAUNCH for t in edges], slew_ps=slew)
        return result

    if end.instance:
        result = (pulse_search(trial, path.capture_latency_ps, path.arrival_ps) if pulse else
                  hold_search(trial, guess=path.slack_ps))
        if result['margin_ps'] is not None:
            result['boundary'] = trial(result['last_pass_ps'])
            result['first_failure'] = trial(result['first_fail_ps'])
    else:
        actual = trial(0.)
        margin = actual['arrival_ps'] - path.required_ps
        result = dict(margin_ps=margin, actual=actual, status='passes' if margin >= 0 else 'fails')
    result['simulator_calls'] = trial.cache_info().misses
    return result


def isolated_hold(sim, label, design, pin, lookup):
    @lru_cache(None)
    def trial(offset):
        circuit = Circuit()
        old = int(not pin.rising)
        circuit.voltage('D', wave(1-old, [(1000., bool(old)), (LAUNCH, pin.rising)],
                                  lookup.input_ps, STOP))
        circuit.voltage('CLK', clock_wave(lookup.second, LAUNCH+offset, capture=True))
        if 'RN' in design.pin_order[pin.master]:
            circuit.voltage('RN', 1)
        circuit.cell(pin.master, design.pin_order[pin.master])
        circuit.cap('Q', 4.)
        trace = sim.trace(f'{label}-{trial.cache_info().misses:02d}', circuit,
                          {Q: 'Q', CLK: 'CLK'}, STOP, step=.1)
        return captured(trace, bool(old))
    return hold_search(trial, guess=-lookup.value_ps)


def lookup_min(native, out, base, name, path, liberty):
    from .compare import checked_arc_report_blocks, openroad
    arcs = list(path.data_arcs)
    constraint = bool(path.data[-1].instance)
    if constraint:
        arcs.append(Arc(path.capture_clock[-1], path.data[-1]))
    prefix = 'HOLD_ARC_'
    commands = []
    for i, arc in enumerate(arcs):
        commands += [f'puts {prefix}{i}',
                     f'report_dcalc -from {quote(arc.source.pin)} -to {quote(arc.sink.pin)} -min -digits 9']
    log = openroad(native, out, name+'-lookups', base, commands)
    blocks = checked_arc_report_blocks(log, prefix, len(arcs))
    result = {}
    for i, (arc, block) in enumerate(zip(arcs, blocks, strict=True)):
        check = constraint and i == len(arcs)-1
        result[arc.key] = read_lookup(block, liberty, arc,
                                      path.hold_ps if check else arc.sink.delay_ps, hold=check)
    return result


def side_load_paths(design, nets):
    """List direct D loads and any other register endpoints reached by the net."""
    for name, launch in sorted(design.instances.items()):
        if 'CLK' not in launch.pins:
            continue
        root = launch.pins['Q']
        direct = {pin for pin in nets[root] if pin.endswith('/D') and pin != name+'/D'
                  and 'CLK' in design.instances[pin.rsplit('/', 1)[0]].pins}
        if not direct:
            continue
        seen, pending, reachable = set(), [root], set()
        while pending:
            net = pending.pop()
            if net in seen:
                continue
            seen.add(net)
            for terminal in nets[net]:
                instance, _, pin = terminal.rpartition('/')
                if not instance or nets[net][terminal] != 'input':
                    continue
                cell = design.instances[instance]
                if 'Y' in cell.pins:
                    pending.append(cell.pins['Y'])
                elif pin == 'D' and instance != name and 'CLK' in cell.pins:
                    reachable.add(terminal)
        targets = sorted(reachable if len(direct) > 1 else reachable-direct)
        yield name+'/Q', sorted(direct), targets


def check_forbidden(design, path, cases, sources):
    """Try to force a steady side input directly driven by a flip-flop."""
    flops = {inst.pins['Q'] for inst in design.instances.values() if 'CLK' in inst.pins}
    sides = {net for arc in comb_arcs(path) for net in side_pins(design, arc).values()}
    for before, after, proof in cases:
        if not changing_stimulus(design, path, before, after, sources, functional=True):
            continue
        for net in sorted(sides & flops):
            if before[net] != after[net]:
                continue
            try:
                changing_stimulus(design, path, before, after, sources, requested={net}, functional=True)
            except ValueError as error:
                return dict(passed=True, net=net, value=before[net], state=proof, reason=str(error))
            raise ValueError('Functional state admitted a forced transition on a held flop')
    return None


def selected_vectors(vectors):
    if len(vectors) <= MAX_EXHAUSTIVE:
        return vectors
    # Prioritize simultaneous changes at path gates, then fewer upstream
    # changes. Preserve distinct switching-side sets before filling the quota.
    ordered = sorted(vectors, key=lambda row: (-row.proof['sta_edge_agreement'],
                                               -len(row.proof['switching_side_nets']),
                                               len(row.changes)))
    distinct = {}
    for vector in ordered:
        distinct.setdefault(tuple(vector.proof['switching_side_nets']), vector)
    preferred = list(distinct.values())
    return (preferred + [vector for vector in ordered if vector not in preferred])[:HEURISTIC_LIMIT]


def model_for(pdk, corner):
    return pdk/'libs.tech/ngspice'/('zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib')


def compare_hold(top, flow, out, pdk, native, corner, *, jobs):
    from .compare import ADDED_LOAD_FF, openroad, timing_base

    out.mkdir()
    sdc = ROOT/'examples/digital'/top/(top+'.sdc')
    library = pdk/'libs.ref/zpdk45_std'
    timing_views = read(pdk/LIBERTY_PATH).timing(corner)
    lib_path = timing_views[0]
    cdl_path = library/'cdl/zpdk45_std.cdl'
    cdl = cdl_path.read_text()
    liberty = Liberty(lib_path.read_text())
    routed, spef_path = flow/'routed.cdl', flow/'nominal.spef'
    design = read_cdl(routed.read_text(), top, cdl)
    nets = design.terminals(liberty)
    spef = read_spef(spef_path.read_text())
    base = timing_base(pdk, timing_views, sdc, flow, spef_path)
    compact_file = flow/f'timing-{corner}.log'
    compact = read_path(compact_file.read_text(), detailed=False, mode='min')
    group = compact.group
    branches = list(side_load_paths(design, nets)) if top == 'fracn' else []
    targets = [branch for branch in branches if branch[2]]
    probes = [('register', report_command(group, mode='min', registers=True)),
              ('overall', report_command(group, mode='min'))]
    for i, (through, _, sinks) in enumerate(targets):
        collection = '[get_pins [list '+ ' '.join(quote(pin) for pin in sinks)+']]'
        probes.append((f'side-load-{i}', report_command(group, mode='min', to=collection,
                                                       through=through)))
    log = openroad(native, out, 'sta-paths', base,
                   ['write_sdc -no_timestamp -digits 12 canonical.sdc',
                    *(line for name, command in probes for line in ('puts HOLD_PATH_'+name, command))])
    sections = re.split(r'^HOLD_PATH_(\S+)$', log, flags=re.M)[1:]
    paths = {name: read_path(block, detailed=True, mode='min')
             for name, block in zip(sections[::2], sections[1::2], strict=True)
             if 'Startpoint:' in block}
    overall = paths['overall']
    check_same_path(compact, overall)
    port_loads = canonical_port_loads((out/'canonical.sdc').read_text(), design.ports)
    model = model_for(pdk, corner)
    sim = Simulator(out/'spice', model, cdl, native, corner=corner)
    cases = list(sequential_cases(top, design))
    flops = {inst.pins['Q'] for inst in design.instances.values() if 'CLK' in inst.pins}
    port_timing = None
    if top == 'divider':
        port = overall.data[0]
        if port.instance or not port.pin.startswith('n['):
            raise ValueError('Divider modulus stimulus requires its reported minimum input timing')
        canonical = (out/'canonical.sdc').read_text()
        lines = [line for line in canonical.splitlines()
                 if line.startswith(('set_input_delay ', 'set_input_transition ')) and '{n[' in line]
        constraints = {name: sorted(line.replace('{'+name+'}', '{}') for line in lines
                                    if '{'+name+'}' in line) for name in (f'n[{i}]' for i in range(4))}
        if not constraints[port.pin] or any(rows != constraints[port.pin] for rows in constraints.values()):
            raise ValueError('Divider modulus ports have different input constraints')
        port_timing = port.time_ps-overall.origin_ps, port.slew_ps
        flops |= set(constraints)

    def build(path, stimulus, **kwargs):
        return HoldSlice(design, path, liberty, spef, nets, port_loads, stimulus,
                         port_stimulus=port_timing, **kwargs)

    result = dict(design=top, corner=corner, machine=machine(), status='measuring', paths={},
                  side_load_candidates=[dict(launch=q, direct_d=d, reachable_d=sinks)
                                        for q, d, sinks in branches],
                  inputs_sha256={file.name: sha(file) for file in
                                 (sdc, cdl_path, *timing_views, routed, flow/'routed.odb',
                                  spef_path, compact_file, model)})
    report = out/'hold.json'
    seen = {}
    path_checks = [('register', paths['register']), ('overall', overall)]
    side_paths = [path for name, path in paths.items() if name.startswith('side-load-')]
    if side_paths:
        path_checks.append(('side-load', min(side_paths, key=lambda path: path.slack_ps)))
    for name, path in path_checks:
        if path.signature() in seen:
            result['paths'][name] = dict(same_as=seen[path.signature()])
            continue
        seen[path.signature()] = name
        print(f'{top} {corner} {name}: {path.data[0].pin} to {path.data[-1].pin}', flush=True)
        held = list(held_vectors(design, path))
        if not held:
            raise ValueError('No consistent constant-side sensitization')
        measured = []
        for i, vector in enumerate(held):
            slice_ = build(path, vector)
            measured.append((measure(sim, f'{name}-held-{i}', slice_), vector, slice_))
        baseline, vector, slice_ = min(measured, key=lambda row: row[0]['margin_ps'])
        record = dict(path=asdict(path), held=baseline, held_vector=asdict(vector),
                      held_alternatives=[dict(stimulus=asdict(v), result=m) for m, v, _ in measured],
                      network_audit=slice_.audit(), clocked_side_loads=sorted(slice_.side_loads))
        result['paths'][name] = record
        write_json(report, result)
        if name == 'side-load':
            without = measure(sim, name+'-liberty-load', build(path, vector, side_loads=False))
            record['side_load_comparison'] = dict(liberty=without, transistor=baseline,
                                                 delta_ps=baseline['margin_ps']-without['margin_ps'])
        lookups = lookup_min(native, out, base, name, path, liberty)
        table, arc_sense, arc_rows = 0., 0., []
        for i, arc in enumerate(path.data_arcs):
            lookup = lookups[arc.key]
            seq = arc.source.port == 'CLK'
            active = lookup if seq else sensitized_lookup(liberty, arc, lookup, {
                pin: vector.fixed[net] for pin, net in side_pins(design, arc).items()})
            value = isolated_arc(sim, f'{name}-arc-{i}', design, arc, active, vector.fixed, sequential=seq)
            table += value['delay']-active.value_ps
            arc_sense += active.value_ps-lookup.value_ps
            arc_rows.append(dict(source=arc.source.pin, sink=arc.sink.pin, sta=asdict(lookup),
                                 sensitized=asdict(active), spice=value))
        capture_phase = 0.
        if path.hold_ps is not None:
            lookup = lookups[path.capture_clock[-1].pin, path.data[-1].pin]
            isolated = isolated_hold(sim, name+'-isolated-hold', design, path.data[-1], lookup)
            isolated_ps = -isolated['margin_ps']
            table += path.hold_ps-isolated_ps
            record['hold_lookup'] = dict(lookup=asdict(lookup), isolated_hold_ps=isolated_ps, sweep=isolated)
            fixed = measure(sim, name+'-fixed-capture-d', build(path, vector, capture_load=False))
            capture_phase = baseline['margin_ps']-fixed['margin_ps']
            record['fixed_capture_load'] = fixed
        lumped = measure(sim, name+'-lumped', slice_, lumped=True)
        wire = baseline['margin_ps']-lumped['margin_ps']
        delta = baseline['margin_ps']-path.slack_ps
        record['arcs'] = arc_rows
        record['lumped'] = lumped
        record['split_ps'] = dict(delta=delta, table=table, wire=wire, arc_sense=arc_sense,
                                  capture_phase=capture_phase,
                                  remaining=delta-table-wire-arc_sense-capture_phase)
        write_json(report, result)
        candidates, stationary = search_vectors(design, path, cases, flops, functional=True)
        record['stationary_side_witness'] = next(iter(stationary.values()), None)
        record['switching'] = {}
        for excluded, category in ((False, 'in_use'), (True, 'modulus_changes')):
            subset = [candidate for candidate in candidates if candidate.proof['modulus_changes'] == excluded]
            selected = selected_vectors(subset)
            def switched(item):
                index, candidate = item
                label = f'{name}-{category}-{index}'
                try:
                    measurement = measure(sim, label, build(path, candidate))
                except ValueError as error:
                    return dict(stimulus=asdict(candidate), error=f'{label} {error}')
                return dict(stimulus=asdict(candidate), result=measurement)

            with ThreadPoolExecutor(max_workers=jobs) as executor:
                runs = list(executor.map(switched, enumerate(selected)))
            fastest = min((row for row in runs if 'result' in row and row['result']['margin_ps'] is not None),
                          key=lambda row: row['result']['margin_ps'], default=None)
            record['switching'][category] = dict(candidate_count=len(subset),
                                                 stationary_side_witness=stationary.get(excluded),
                                                 search='all' if len(subset) == len(selected)
                                                 else 'prioritize STA edge agreement and distinct switching side sets',
                                                 runs=runs, fastest=fastest)
            write_json(report, result)
        control = check_forbidden(design, path, cases, flops)
        if control:
            record['forbidden_switch_control'] = control
        if path.hold_ps is not None:
            record['late_capture_control'] = dict(passed=baseline['late']['wrong'],
                                                  report=baseline['late_status'], trial=baseline['late'])
        if top == 'counter4' and corner == 'tt' and name == 'register':
            driver = next(point for point in path.data if point.pin in slice_.networks
                          and slice_.networks[point.pin].annotated)
            control_net = design.signal(driver.pin)
            loaded_file = out/'added-load.spef'
            loaded_file.write_text(spef.with_load(control_net, driver.pin, ADDED_LOAD_FF))
            loaded_report = openroad(native, out, 'sta-added-load',
                                     timing_base(pdk, timing_views, sdc, flow, loaded_file),
                                     [report_command(group, path, mode='min')])
            loaded_path = read_path(loaded_report, detailed=True, mode='min')
            if path.signature() != loaded_path.signature():
                raise ValueError('Hold load control changed the timing path')
            loaded = HoldSlice(design, loaded_path, liberty, read_spef(loaded_file.read_text()), nets,
                               port_loads, vector)
            value = measure(sim, 'added-load', loaded)
            record['added_load_control'] = dict(net=control_net, added_ff=ADDED_LOAD_FF,
                                               **load_control(path.slack_ps, loaded_path.slack_ps,
                                                              baseline['margin_ps'], value['margin_ps']))
        write_json(report, result)
    controls = [control for record in result['paths'].values() for name, control in record.items()
                if name.endswith('_control')]
    incomplete = any('error' in run for row in result['paths'].values()
                     for group in row.get('switching', {}).values() for run in group['runs'])
    result['status'] = ('incomplete switching measurements' if incomplete else
                        'measured' if all(control['passed'] for control in controls) else 'failed controls')
    write_json(report, result)
    (out/'hold.md').write_text(render(result))
    print(f'{top} {corner}: {report} ({result["status"]})', flush=True)
    return result['status'] == 'measured'
