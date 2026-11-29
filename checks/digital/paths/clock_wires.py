# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare placement and routed wire models in timing and hold slices."""

from dataclasses import asdict
from functools import partial
from pathlib import Path
import re

from checks.common import ROOT, write_json
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow.run import sha
from generators.digital.flow.scripts import quote, setup, timing

from .hold import measure, model_for, side_load_paths
from .hold_spice import HoldSlice
from .hold_vector import held_vectors
from .physical import Liberty, Spef, checked_wire, read_cdl, read_spef
from .routed_rc import Model, read_geometry, wire_totals
from .spice import Simulator
from .timing import NUMBER, canonical_port_loads, read_path, report_command, scalar
from .wire_spef import merge_spef, write_clock_spef

CORNERS = ('tt', 'ff', 'ss')
REFERENCE_PS = 25.
MODELS = {
    'placement': 'Placement only',
    'clock-only': 'Routed clocks only (worst case for hold)',
    'all-routed': 'All routed, next lower metal',
    'substrate': 'All routed over substrate',
}
GEOMETRY = Path(__file__).with_name('route_geometry.tcl')
WIRE_PATH = re.compile(r'^WIRE_PATH (\S+)$', re.M)
SAMPLE_PATHS = {
    'counter4': {'loop': ('_12_/Q', '_12_/D'), 'output': ('_12_/Q', 'q[3]')},
    'divider': {'loop': ('_35_/Q', '_35_/D'), 'input': ('n[2]', '_37_/D')},
    'fracn': {'direct': ('_5569_/Q', '_5539_/D'), 'side-load': ('_5431_/Q', '_5565_/D')},
}
RESET_SIGNALS = {'counter4': (), 'divider': ('rst_n',),
                 'fracn': ('rst_n', 'reset_sample', 'running')}


def reset_nets(routes, top):
    result = {name for name, route in routes.items()
              if name in RESET_SIGNALS[top] or route.kind == 'RESET'
              or any(pin.endswith('/RN') for pin in route.pins)}
    buffer_inputs = {pin: name for name, route in routes.items()
                     for pin, term in route.pins.items() if term.master.startswith(('BUF_', 'INV_'))}
    pending = list(result)
    while pending:
        name = pending.pop()
        for pin in routes[name].pins:
            instance, _, port = pin.rpartition('/')
            if port not in ('A', 'Y') or pin not in buffer_inputs:
                continue
            other = buffer_inputs.get(instance + ('/Y' if port == 'A' else '/A'))
            if other is not None and other not in result:
                result.add(other)
                pending.append(other)
    return result


def coverage(routes, clocks, nominal, propagated, top):
    resets = reset_nets(routes, top)
    signals = routes.keys() - clocks - resets
    return {kind: dict(nets=len(names), routed=sum(routes[name].wired for name in names),
                       nominal=sorted(names & nominal.wires.keys()),
                       estimated_with_propagation=sorted(names & propagated.wires.keys()))
            for kind, names in (('clock', clocks), ('reset', resets), ('signal', signals))}


def path_probes(design, nets, top):
    probes = {'register': report_command('clk', mode='min', registers=True),
              'overall': report_command('clk', mode='min')}
    if top == 'fracn':
        for i, (through, _, sinks) in enumerate(side_load_paths(design, nets)):
            if sinks:
                collection = '[get_pins [list ' + ' '.join(map(quote, sinks)) + ']]'
                probes[f'side-load-{i}'] = report_command('clk', mode='min', through=through,
                                                         to=collection)
    for role, (start, end) in SAMPLE_PATHS[top].items():
        collection = 'get_pins' if '/' in end else 'get_ports'
        constrain = report_command('clk', mode='min', to=f'[{collection} {quote(end)}]')
        if '/' in start:
            constrain += f' -through [get_pins {quote(start)}]'
        else:
            constrain += f' -from [get_ports {quote(start)}]'
        probes[f'sample-{role}'] = constrain
    return probes


def read_probes(log):
    sections = WIRE_PATH.split(log)[1:]
    return {name: read_path(block, detailed=True, mode='min')
            for name, block in zip(sections[::2], sections[1::2], strict=True)
            if 'Startpoint:' in block}


def clock_points(path):
    launch = path.launch_clock[-1] if path.launch_clock else None
    capture = path.capture_clock[-1] if path.capture_clock else None
    launch_ps = launch.time_ps-path.origin_ps if launch else 0.
    capture_ps = capture.time_ps-path.capture_origin_ps if capture else 0.
    return dict(launch_pin=launch.pin if launch else None, launch_ps=launch_ps,
                capture_pin=capture.pin if capture else None, capture_ps=capture_ps,
                skew_ps=capture_ps-launch_ps)


def slacks(log):
    return {mode: scalar(log, rf'^worst slack {mode} ({NUMBER})$', f'worst {mode} slack')
            for mode in ('max', 'min')}


def valid_wire(model, name, route, terminals, design):
    wire, summary = model.extract(name, route)
    driver, = (pin for pin, term in route.pins.items()
               if term.direction == ('O' if term.master else 'I'))
    checked_wire(name, driver, terminals, Spef({name: wire}, '', 1., {}, {}), design=design)
    return wire, summary


def simulate_hold(top, out, pdk, native, cdl, design, liberty, nets, paths, spefs):
    ports = canonical_port_loads((out/'canonical.sdc').read_text(), design.ports)
    sim = Simulator(out/'spice', model_for(pdk, 'ff'), cdl, native, corner='ff')
    result = {}
    # Hold sweeps need a launch and capture register. The overall path can
    # duplicate the register path or have an external endpoint.
    for role, models in paths.items():
        baseline = models['placement']
        if role == 'overall' or not (baseline.data[0].instance and baseline.data[-1].instance):
            continue
        vectors = list(held_vectors(design, baseline))
        if not vectors:
            raise ValueError(f'No consistent constant-side sensitization for {top} {role}')
        print(f'{top} ff {role}: sweep all four wire models', flush=True)
        trials = []
        for index, vector in enumerate(vectors):
            row = dict(stimulus=asdict(vector))
            for mode, path in models.items():
                slice_ = HoldSlice(design, path, liberty, spefs[mode], nets, ports, vector,
                                   clock_branch=True)
                measured = measure(sim, f'{role}-{index}-{mode}', slice_)
                if not measured['late']['wrong'] or measured['late_status'] != 'fails':
                    raise ValueError(f'Late capture control failed for {top} {role} {mode}')
                row[mode] = measured
            trials.append(row)
        result[role] = trials
        write_json(out/'hold-sweeps.json', result)
    return result


def run_timing(native, out, pdk, lib, sdc, flow, spef, name, probes):
    from .compare import openroad

    commands = ['report_parasitic_annotation -report_unannotated', 'report_clock_latency -digits 9',
                'foreach pin [all_registers -clock_pins] {',
                '  puts "CLOCK_PIN [get_full_name $pin]"',
                '  report_arrival $pin -digits 9',
                '}',
                'puts SYNCHRONOUS_SETUP',
                'report_checks -path_delay max -path_group clk -format full_clock_expanded -digits 9',
                'puts END_SYNCHRONOUS_SETUP']
    if name == 'placement-ff':
        commands.append('write_sdc -no_timestamp -digits 12 canonical.sdc')
    commands.extend(line for role, command in probes.items()
                    for line in (f'puts {{WIRE_PATH {role}}}', command))
    # Use the same slack and expanded reports as the routed flow.
    base = timing(pdk, lib, sdc, str(spef)).replace('read_db {routed.odb}',
                                                    f'read_db {quote(flow/"routed.odb")}', 1)
    return openroad(native, out, f'timing-{name}', base, commands)


def synchronous_setup(log):
    markers = list(re.finditer(r'^(?:SYNCHRONOUS_SETUP|END_SYNCHRONOUS_SETUP)$', log, re.M))
    first_probe = WIRE_PATH.search(log)
    if ([marker.group() for marker in markers] != ['SYNCHRONOUS_SETUP', 'END_SYNCHRONOUS_SETUP']
            or (first_probe and markers[1].start() >= first_probe.start())):
        raise ValueError('Invalid synchronous setup report framing')
    start, end = markers
    block = log[start.end():end.start()]
    return scalar(block, rf'^\s*({NUMBER})\s+slack \((?:MET|VIOLATED)\)\s*$',
                  'synchronous setup slack')


def annotation_counts(log):
    matches = re.findall(r'^Found (\d+) ((?:partially )?unannotated) drivers\.$', log, re.M)
    counts = {}
    for count, label in matches:
        if label in counts:
            raise ValueError(f'Duplicate OpenSTA parasitic annotation count for {label}')
        counts[label] = count
    if counts.keys() != {'unannotated', 'partially unannotated'}:
        raise ValueError('Missing OpenSTA parasitic annotation counts')
    return {label.replace(' ', '_'): int(count) for label, count in counts.items()}


def select_paths(top, reports):
    placement = reports['placement']
    rows = {name: placement[name] for name in ('overall', 'register')}
    side = [path for name, path in placement.items() if name.startswith('side-load-')]
    if side:
        rows['side-load'] = min(side, key=lambda path: path.slack_ps)
    sample_rows = {}
    for role in SAMPLE_PATHS[top]:
        name = f'sample-{role}'
        path = placement[name]
        equivalent = next((key for key, row in rows.items() if row.signature() == path.signature()), None)
        sample_rows[role] = equivalent or name
        if equivalent is None:
            rows[name] = path
    signatures = {path.signature() for path in rows.values()}
    for mode, paths in reports.items():
        for role in ('register', 'overall'):
            path = paths[role]
            if path.signature() not in signatures:
                rows[f'{mode}-{role}'] = path
                signatures.add(path.signature())
    return rows, sample_rows


def match_paths(rows, reports, rerun):
    """Get each selected data path and edge sequence under every wire model."""
    matched = {role: {} for role in rows}
    for mode, paths in reports.items():
        by_signature = {path.signature(): path for path in paths.values()}
        missing = {role: path for role, path in rows.items() if path.signature() not in by_signature}
        fixed = rerun(mode, missing) if missing else {}
        for role, path in rows.items():
            other = fixed.get(role) if role in missing else by_signature[path.signature()]
            if other is None or other.signature() != path.signature():
                raise ValueError(f'Cannot match hold path {role} with {mode} parasitics')
            matched[role][mode] = other
    return matched


def write_routed_models(out, nominal, units, routes, clocks, nets, design):
    extracted = {}
    for mode in ('all-routed', 'substrate'):
        model = Model(units, over_substrate=mode == 'substrate')
        extracted[mode] = {name: valid_wire(model, name, route, nets[name], design)
                           for name, route in routes.items()}
        (out/(mode+'.spef')).write_text(write_clock_spef(
            nominal.text, {name: wire for name, (wire, _) in extracted[mode].items()}))
    routed = write_clock_spef(nominal.text,
                              {name: extracted['all-routed'][name][0] for name in clocks})
    (out/'clock.spef').write_text(routed)
    (out/'merged.spef').write_text(merge_spef(nominal.text, routed))
    return extracted


def path_comparison(models):
    clocks = {mode: clock_points(path) for mode, path in models.items()}
    baseline = clocks['placement']['skew_ps']
    rows = {}
    for mode, path in models.items():
        delta = clocks[mode]['skew_ps']-baseline
        rows[mode] = dict(path=asdict(path), clocks=clocks[mode], skew_delta_ps=delta,
                          share_of_25_ps_percent=100*delta/REFERENCE_PS)
    return rows


def compare_timing(top, native, out, pdk, liberty, sdc, flow, spef_paths, probes, corner):
    from .compare import openroad, timing_base

    run = partial(run_timing, native, out, pdk, liberty, sdc, flow)
    logs = {mode: run(spef, f'{mode}-{corner}', probes) for mode, spef in spef_paths.items()}
    reports = {mode: read_probes(log) for mode, log in logs.items()}
    metrics = {}
    for mode, log in logs.items():
        annotation = annotation_counts(log)
        if mode != 'placement' and any(annotation.values()):
            raise ValueError(f'Incomplete OpenSTA parasitic annotation on {top} {corner} {mode}')
        metrics[mode] = dict(global_slack_ps=slacks(log), annotation=annotation,
                             setup_ps=synchronous_setup(log), hold_ps=reports[mode]['overall'].slack_ps,
                             worst_register=asdict(reports[mode]['register']),
                             worst_overall=asdict(reports[mode]['overall']))
    saved = slacks((flow/f'timing-{corner}.log').read_text())
    if any(abs(value-saved[mode]) > .002 for mode, value in metrics['placement']['global_slack_ps'].items()):
        raise ValueError(f'Placement timing did not reproduce the saved {top} {corner} flow report')

    def rerun(mode, missing):
        commands = [line for role, path in missing.items()
                    for line in (f'puts {{WIRE_PATH {role}}}', report_command('clk', path, mode='min'))]
        base = timing_base(pdk, liberty, sdc, flow, spef_paths[mode])
        return read_probes(openroad(native, out, f'timing-matched-{mode}-{corner}', base, commands))

    rows, sample_rows = select_paths(top, reports)
    return metrics, sample_rows, match_paths(rows, reports, rerun)


def compare_clock_wires(top, flow, out, pdk, native, corners):
    from .compare import openroad

    print(f'{top}: extract routed wires and compare timing', flush=True)
    out.mkdir()
    nominal_path = flow/'nominal.spef'
    nominal = read_spef(nominal_path.read_text())
    database = flow/'routed.odb'
    sdc = ROOT/'examples/digital'/top/(top+'.sdc')
    library = pdk/'libs.ref/zpdk45_std'
    cdl_path = library/'cdl/zpdk45_std.cdl'
    cdl = cdl_path.read_text()
    design = read_cdl((flow/'routed.cdl').read_text(), top, cdl)
    libraries = read(pdk/LIBERTY_PATH)
    lib = Liberty(libraries.path('tt').read_text())
    nets = design.terminals(lib)
    openroad(native, out, 'geometry', f'read_db {quote(database)}', [f'source {quote(GEOMETRY)}'])
    units, routes = read_geometry((out/'geometry.tsv').read_text())
    clocks = {name for name, route in routes.items() if route.kind == 'CLOCK'}
    if not clocks or nominal.wires.keys() - routes.keys():
        raise ValueError('Routed database and placement SPEF net inventory disagree')
    openroad(native, out, 'placement-clock-control', setup(pdk, libraries.path('tt'), sdc, database), [
        'help estimate_parasitics', 'help set_propagated_clock', 'help report_clock_latency',
        'help report_arrival', 'help report_parasitic_annotation',
        'set_propagated_clock [all_clocks]',
        'estimate_parasitics -placement -spef_file propagated-placement.spef'])
    propagated = read_spef((out/'propagated-placement.spef').read_text())
    if top == 'counter4':
        openroad(native, out, 'placement-no-clock-control', setup(pdk, libraries.path('tt'), None, database),
                 ['estimate_parasitics -placement -spef_file no-clock-placement.spef'])
        openroad(native, out, 'placement-net-type-control', setup(pdk, libraries.path('tt'), sdc, database), [
            'foreach net [[ord::get_db_block] getNets] {',
            '  if {[$net getSigType] eq "CLOCK"} {$net setSigType SIGNAL}',
            '}',
            'estimate_parasitics -placement -spef_file signal-type-placement.spef'])
    extracted = write_routed_models(out, nominal, units, routes, clocks, nets, design)
    spef_paths = {'placement': nominal_path, 'clock-only': out/'merged.spef',
                  'all-routed': out/'all-routed.spef', 'substrate': out/'substrate.spef'}
    data_wires, timing_rows = {}, {}
    result = dict(design=top, models=MODELS, coverage=coverage(routes, clocks, nominal, propagated, top),
                  clock_wires={mode: {name: rows[name][1] for name in sorted(clocks)}
                               for mode, rows in extracted.items()},
                  timing=timing_rows, data_wires=data_wires,
                  sha256={path.name: sha(path) for path in (database, sdc, cdl_path, *spef_paths.values())})
    probes = path_probes(design, nets, top)
    fast_paths = None
    for corner in corners:
        metrics, sample_rows, matched = compare_timing(top, native, out, pdk, libraries.timing(corner),
                                                        sdc, flow, spef_paths, probes, corner)
        comparison = {}
        for role, models in matched.items():
            path = models['placement']
            data = list(dict.fromkeys(design.signal(point.pin) for point in path.data))
            for net in data:
                if net not in data_wires:
                    data_wires[net] = dict(placement=wire_totals(nominal.wires.get(net)),
                                           placement_annotated=net in nominal.wires,
                                           **{mode: rows[net][1] for mode, rows in extracted.items()})
            comparison[role] = dict(data_nets=data, models=path_comparison(models))
        timing_rows[corner] = dict(models=metrics, sample_paths=sample_rows, paths=comparison)
        write_json(out/'clock-wires.json', result)
        if corner == 'ff' and top in ('counter4', 'fracn'):
            fast_paths = matched
    if fast_paths:
        (out/'clock-wires.md').write_text(render(result))
        spefs = {mode: read_spef(path.read_text()) for mode, path in spef_paths.items()}
        result['hold_sweeps'] = simulate_hold(top, out, pdk, native, cdl, design,
            Liberty(libraries.path('ff', 'min').read_text()), nets, fast_paths, spefs)
        write_json(out/'clock-wires.json', result)
    (out/'clock-wires.md').write_text(render(result))


def table_row(label, values):
    return '| ' + ' | '.join([label, *values]) + ' |'


def render(result):
    lines = [f"# Routed wire comparison in {result['design']}", '',
             '| Net class | In database | Routed | Placement SPEF | Estimation with propagated clock |',
             '| --- | ---: | ---: | ---: | ---: |']
    for kind, row in result['coverage'].items():
        lines.append(f"| {kind} | {row['nets']} | {row['routed']} | {len(row['nominal'])} | "
                     f"{len(row['estimated_with_propagation'])} |")
    model_header = table_row('Measure', MODELS.values())
    alignment = '| --- | ---: | ---: | ---: | ---: |'
    clock_rc = result['clock_wires']
    cap, substrate_cap = (sum(row['cap_ff'] for row in clock_rc[mode].values())
                          for mode in ('all-routed', 'substrate'))
    resistance = sum(row['res_ohm'] for row in clock_rc['all-routed'].values())
    lines += ['', f'Routed clock nets total {resistance:.3f} Ω. Their capacitance totals {cap:.3f} fF '
              f'over the next lower metal and {substrate_cap:.3f} fF over the substrate.', '',
              'The clock-only model keeps the placement data wires. The substrate model gives a '
              'lower bound on wire capacitance. The global minimum includes removal checks where timed.',
              '', '## Worst slack', '', model_header, alignment]
    for corner, row in result['timing'].items():
        metrics = row['models']
        for key in ('setup', 'hold'):
            lines.append(table_row(f'{corner.upper()} synchronous {key} (ps)',
                                   (f"{metrics[mode][key+'_ps']:.3f}" for mode in MODELS)))
        for key in ('max', 'min'):
            lines.append(table_row(f'{corner.upper()} global {key} (ps)',
                                   (f"{metrics[mode]['global_slack_ps'][key]:.3f}" for mode in MODELS)))
    lines += ['', '## Matched hold paths', '',
              'Each row compares the same data path and edges. An external port uses the clock '
              'reference at 0 ps. Skew is capture latency minus launch latency. '
              'Skew changes are relative to placement.', '', model_header, alignment]
    for corner, row in result['timing'].items():
        for role, path in row['paths'].items():
            models = path['models']
            start, end = (models['placement']['path']['data'][i]['pin'] for i in (0, -1))
            label = f'{corner.upper()} {role} `{start}` → `{end}`'
            lines.append(table_row(f'{label} hold (ps)',
                                   (f"{models[mode]['path']['slack_ps']:.3f}" for mode in MODELS)))
            for key in ('launch', 'capture', 'skew'):
                lines.append(table_row(f'{key.capitalize()} (ps)',
                                       (f"{models[mode]['clocks'][key+'_ps']:.3f}" for mode in MODELS)))
            lines.append(table_row('Skew change (ps / share of 25 ps)',
                                   (f"{models[mode]['skew_delta_ps']:+.3f} / "
                                    f"{models[mode]['share_of_25_ps_percent']:+.1f}%" for mode in MODELS)))
    if result.get('hold_sweeps'):
        lines += ['', '## Fast-corner held-input sweeps', '', model_header, alignment]
        for role, trials in result['hold_sweeps'].items():
            path = result['timing']['ff']['paths'][role]['models']['placement']['path']
            start, end = (path['data'][i]['pin'] for i in (0, -1))
            for i, row in enumerate(trials, 1):
                label = f'{role} {i} `{start}` → `{end}`'
                skews = {mode: row[mode]['actual']['skew_ps'] for mode in MODELS}
                deltas = {mode: skew-skews['placement'] for mode, skew in skews.items()}
                lines.append(table_row(f'{label} margin (ps)',
                                       (f"{row[mode]['margin_ps']:.3f}" for mode in MODELS)))
                lines.append(table_row('Capture at nominal source edge',
                                       ('wrong' if row[mode]['actual']['wrong'] else 'correct'
                                        for mode in MODELS)))
                lines.append(table_row('Nominal skew (ps)', (f'{skews[mode]:.3f}' for mode in MODELS)))
                lines.append(table_row('Skew change (ps / share of 25 ps)',
                                       (f'{delta:+.3f} / {100*delta/REFERENCE_PS:+.1f}%'
                                        for delta in deltas.values())))
    lines += ['', '## Data wires on matched paths', '',
              '| Data net | Placement C (fF) | Next lower metal C (fF) | Substrate C (fF) | Placement R (Ω) | Routed R (Ω) |',
              '| --- | ---: | ---: | ---: | ---: | ---: |']
    for net, row in sorted(result['data_wires'].items()):
        cap_models = ('placement', 'all-routed', 'substrate')
        values = [f"{row[mode]['cap_ff']:.3f}" for mode in cap_models]
        values += [f"{row[mode]['res_ohm']:.3f}" for mode in ('placement', 'all-routed')]
        lines.append(table_row(f'`{net}`', values))
    return '\n'.join(lines)+'\n'
