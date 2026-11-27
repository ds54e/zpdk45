# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the actual synthesis, placement, timing and verification handoffs."""
from collections import Counter
from contextlib import contextmanager
import json
import re
from pathlib import Path

from librelane.common import Path as LanePath
from librelane.flows import FlowError
from librelane.state import DesignFormat, State
from librelane.steps import StepError

from checks.common import ROOT, job_budget
from checks.digital.counter.check import check_controls
from checks.digital.fracn.qualification import check_design as check_fracn
from checks.digital.platform.physical import used_routing_layers
from checks.digital.ramp.check import check_controls as check_ramp
from checks.digital.routed import command, require_timing
from generators.digital.flow import choices, scripts
from generators.digital.flow.run import Runner, sha
from generators.digital.flow.validate import timing
from generators.digital.librelane.flow import start_flow
from generators.digital.librelane.generate import CORNER_NAMES, timing_views
from generators.digital.librelane.steps import (
    CLOCK_REPAIR_BUFFERS, DESIGN_BUFFERS, SYNTH_JSON, PowerGrid, Synthesis, Timing,
)
from generators.digital.librelane.verification import DRC, LVS, RoutedCDL
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from tools.zpdk45_drc import report_counts
from .divider import check_divider


MAPPED_FAULTS = frozenset({'mapped_inverted_term_detected', 'mapped_wrong_edge_detected'})
EXPECTED_CONTROLS = {
    'counter4': MAPPED_FAULTS | {
        'mapped_equivalence_inverted_term_detected', 'swapped', 'removed', 'unlabelled',
        'impossible_clock', 'swapped_registers', 'missing_one_tap', 'swapped_cdl_lvs',
        'impossible_clock_timing', 'swapped_liberty', 'missing_taps', 'missing_array_tap',
    },
    'divider': MAPPED_FAULTS | {'reset_unconstrained', 'hold_disabled'},
    'ramp_ctrl': frozenset({'comparator-bypass', 'data-not-held', 'done-stuck-low', 'overflow'}),
    'fracn': MAPPED_FAULTS | {
        'serial_read_bit_flip_detected', 'low_fraction_bits_detected',
        'wide_divider_truncation_detected', 'mirrored_row_detected',
    },
}


@contextmanager
def require_refusal(error_type, message):
    try:
        yield
    except error_type as error:
        assert message in str(error), f'Expected {message}, got {error}'
    else:
        raise AssertionError(f'Expected refusal: {message}')


def require_control_inventory(top, controls):
    expected = EXPECTED_CONTROLS[top]
    missing = expected - controls.keys()
    unexpected = controls.keys() - expected
    problems = []
    if missing:
        problems.append('missing ' + ', '.join(sorted(missing)))
    if unexpected:
        problems.append('unexpected ' + ', '.join(sorted(unexpected)))
    if problems:
        raise AssertionError(f'{top} design faults: ' + '; '.join(problems))


def check_control_inventory(top, controls):
    require_control_inventory(top, controls)
    fault = min(controls)
    missing = controls.copy()
    evidence = missing.pop(fault)
    message = f'{top} design faults: missing {fault}'
    with require_refusal(AssertionError, message):
        require_control_inventory(top, missing)

    replacement = {**missing, 'unexpected_control': evidence}
    with require_refusal(AssertionError, message + '; unexpected unexpected_control'):
        require_control_inventory(top, replacement)


def check_scaled_pitch(work, flow, grid):
    # Exercise the other floorplan decision on the same pre-PDN database.
    placed = grid.state_in.result()
    scaled = State(placed, metrics={**placed.metrics, 'zpdk45__scaled_floorplan': 1})
    result = PowerGrid(config=flow.config, state_in=scaled).start(step_dir=str(work/'scaled-grid'))

    def pitches(state):
        text = Path(state[DesignFormat.DEF]).read_text().split('SPECIALNETS ', 1)[1]
        power = text.split(' - VDD ', 1)[1].split(' - VSS ', 1)[0]
        axes = {}
        for layer, x1, y1, x2, y2 in re.findall(
                r'(\w+) [1-9]\d* \+ SHAPE STRIPE \( (\d+) (\d+) \) \( (\d+) (\d+) \)', power):
            axes.setdefault(layer, set()).add(int(x1 if x1 == x2 else y1))
        assert axes, 'No VDD straps in power DEF'
        result = {}
        for layer, coordinates in axes.items():
            positions = sorted(coordinates)
            spacings = {b-a for a, b in zip(positions, positions[1:])}
            assert len(spacings) == 1, f'Missing or nonuniform VDD strap pitch on {layer}'
            result[layer] = spacings.pop()
        return result

    fixed = pitches(grid.state_out)
    assert pitches(result) == {layer: pitch * choices.SCALED_STRAP_PITCH_MULTIPLIER
                               for layer, pitch in fixed.items()}, 'Scaled strap pitch differs from native'


def tap_geometry(flow, state, expected):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(state[DesignFormat.GDS]))
    top = layout.cell(flow.config['DESIGN_NAME'])
    # Use the actual transforms in the stream, including CTS and repair buffers.
    lef, = flow.config['CELL_LEFS']
    widths = {name: round(float(width)/layout.dbu) for name, width in re.findall(
        r'^MACRO (\S+)\n.*?^  SIZE ([\d.]+) BY ', Path(lef).read_text(), re.M | re.S)}
    tap = flow.config['WELLTAP_CELL']
    taps = []
    streamed_taps = Counter()
    abutting = Counter()
    for inst in top.each_inst():
        name = inst.cell.name
        if name == tap:
            taps.append(inst)
            streamed_taps.update(inst.cell_inst.each_cplx_trans())
        elif name in widths:
            offset = db.Trans(widths[name], 0)
            abutting.update(trans * offset for trans in inst.cell_inst.each_cplx_trans())
    assert streamed_taps == abutting, 'A placed cell lacks an abutting tap'
    assert streamed_taps.total() == expected > 0, 'Streamed tap count differs from the routed inventory'
    return layout, top, taps


def missing_array_tap(work, flow, state, layout, expected):
    import klayout.db as db

    scratch = layout.dup()
    top = scratch.cell(flow.config['DESIGN_NAME'])
    flops = [inst for inst in top.each_inst() if inst.cell.name.startswith('DFF_X')]
    flop = next((inst for inst in flops if not inst.is_regular_array()), None)
    bounds = top.bbox()
    if flop is None:
        flop = next(iter(flops))
        transform, *other_members = flop.cell_inst.each_cplx_trans()
        # Keep the other members in place when the original reference is replaced.
        for member in other_members:
            top.insert(db.CellInstArray(flop.cell_index, member))
    else:
        transform = flop.cplx_trans
    # Positive local x keeps the original placement at the streamed array origin.
    pitch = transform * db.Vector(max(bounds.width(), bounds.height()) + 1, 0)
    flop.cell_inst = db.CellInstArray(flop.cell_index, transform, pitch, db.Vector(), 2, 1)
    broken = work/'missing-array-tap.gds'
    scratch.write(str(broken))
    fault = State(state, overrides={DesignFormat.GDS: LanePath(broken)})
    message = 'A placed cell lacks an abutting tap'
    with require_refusal(AssertionError, message):
        tap_geometry(flow, fault, expected)
    return message


def missing_taps(work, flow, state, layout, top, taps):
    import klayout.db as db
    for inst in taps:
        inst.delete()
    broken = work/'missing-taps.gds'
    options = db.SaveLayoutOptions()
    options.select_cell(top.cell_index())
    layout.write(str(broken), options)
    fault = State(state, overrides={DesignFormat.GDS: LanePath(broken)})
    step = DRC(config=flow.config, state_in=fault)
    output = work/'missing-taps-drc'
    with require_refusal(StepError, 'ZPDK45 DRC violations'):
        step.start(step_dir=str(output))
    markers, _ = report_counts(output/'routed.lyrdb', load_tech())
    rule_counts = {rule: markers[rule] for rule in ('PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2')}
    assert all(rule_counts.values()), 'Tap removal did not trigger both well-tap rules'
    return rule_counts


def check_database_faults(work, kit, flow, grid, routed, runner):
    openroad = executable('openroad')
    placed = State.loads((Path(grid.step_dir)/'state_in.json').read_text())
    placed_db = Path(placed[DesignFormat.ODB])
    runner.openroad('swap-register-inputs', f'read_db {scripts.quote(placed_db)}\n' + '''
set data_pins {}
foreach inst [[ord::get_db_block] getInsts] {
 if {[string match DFF_X* [[$inst getMaster] getName]]} {lappend data_pins [$inst findITerm D]}
}
if {[llength $data_pins] != 4} {error "Expected four counter registers"}
lassign $data_pins first second
set first_net [$first getNet]
set second_net [$second getNet]
if {$first_net eq $second_net || "NULL" in [list $first_net $second_net]} {error "Expected distinct data nets"}
$first disconnect
$second disconnect
$first connect $second_net
$second connect $first_net
write_db swapped.odb
''', openroad, inputs=[placed_db], outputs=['swapped.odb'])
    swapped = State(placed, overrides={DesignFormat.ODB: LanePath(runner.out/'swapped.odb')},
                    metrics=placed.metrics)
    swapped_flow = type(flow)(flow.config)
    swap_error = 'Synthesized connectivity changed'
    with require_refusal(FlowError, 'ZPDK45 routed connectivity failed: '+swap_error):
        start_flow(swapped_flow, work/'swapped-registers', with_initial_state=swapped,
                   frm=PowerGrid.id, to=RoutedCDL.id)
    assert not list(Path(swapped_flow.run_dir).glob('*/routed.cdl')), 'Swapped database produced a CDL'

    odb = Path(routed[DesignFormat.ODB])
    tap = scripts.tap_master(kit/'libs.tech/openroad')
    runner.openroad('remove-one-tap', f'read_db {scripts.quote(odb)}\nset tap {scripts.quote(tap)}\n' + '''
set taps {}
foreach inst [[ord::get_db_block] getInsts] {
 if {[[$inst getMaster] getName] eq $tap} {lappend taps $inst}
}
if {[llength $taps] == 0} {error "No tap to remove"}
odb::dbInst_destroy [lindex $taps 0]
write_db missing-one-tap.odb
''', openroad, inputs=[odb], outputs=['missing-one-tap.odb'])
    missing = State(routed, overrides={DesignFormat.ODB: LanePath(runner.out/'missing-one-tap.odb')},
                    metrics=routed.metrics)
    output = work/'missing-one-tap-cdl'
    tap_error = 'Unexpected physical cells or missing taps'
    with require_refusal(StepError, 'ZPDK45 routed connectivity failed: '+tap_error):
        RoutedCDL(config=flow.config, state_in=missing).start(step_dir=str(output))
    assert not (output/'routed.cdl').exists(), 'Database without one tap produced a CDL'
    return dict(swapped_registers=swap_error, missing_one_tap=tap_error)


def check_step_faults(work, flow, state, runner):
    config = flow.config
    swapped = State(state, overrides={DesignFormat.CDL: LanePath(work/'swapped.cdl')},
                    metrics=state.metrics)
    lvs_error = 'ZPDK45 routed LVS mismatch'
    with require_refusal(StepError, lvs_error):
        LVS(config=config, state_in=swapped).start(step_dir=str(work/'swapped-cdl-lvs'))

    timing_config = config.copy(PNR_SDC_FILE=LanePath(runner.out/'impossible.sdc'))
    output = work/'impossible-clock-timing'
    timing_error = 'ZPDK45 routed timing failed at tt'
    with require_refusal(StepError, timing_error):
        Timing(config=timing_config, state_in=state).start(step_dir=str(output))
    bad = timing((output/'timing-tt.log').read_text())
    assert bad['setup_slack_ns'] < 0, 'Impossible clock did not violate setup'

    libs = dict(config['LIB'])
    typical = config['DEFAULT_CORNER']
    libs[typical] = list(reversed(libs[typical]))
    liberty_error = 'early/late Liberty binding'
    with require_refusal(FlowError, liberty_error):
        start_flow(type(flow)(config.copy(LIB=libs)), work/'swapped-liberty', to=Synthesis.id)
    return dict(swapped_cdl_lvs=lvs_error, impossible_clock_timing=bad, swapped_liberty=liberty_error)


def require_successful_timing_stage(receipt):
    name = receipt['name']
    status = receipt.get('exit_status')
    assert type(status) is int and status == 0, f'{name}: exit_status must be integer zero'
    assert 'error' not in receipt, f'{name}: error field must be absent'


def verify_timing(kit, config, reports, spef, *, controls=None):
    stages = json.loads((reports/'flow.json').read_text())['stages']
    receipts = {}
    for corner in CORNER_NAMES:
        name = 'timing-'+corner
        matches = [row for row in stages if row['name'] == name]
        assert matches, f'Missing timing stage receipt for {name}'
        assert len(matches) == 1, f'Duplicate timing stage receipt for {name}'
        receipt, = matches
        require_successful_timing_stage(receipt)
        receipts[corner] = receipt

    results = {}
    spef_sha = sha(spef)
    groups = ('clk', 'asynchronous') if config['DESIGN_NAME'] == 'divider' else ('clk',)
    for corner, pair in timing_views(kit, config).items():
        name = 'timing-'+corner
        inputs = receipts[corner]['inputs']
        log = (reports/(name+'.log')).read_text()
        result = timing(log)
        require_timing(result, corner)
        for group in groups:
            for mode in ('max', 'min'):
                assert f'Path Group: {group}\nPath Type: {mode}' in log, f'Missing {corner} {mode} {group} path'
        script = (reports/(name+'.tcl')).read_text()
        assert scripts.read_liberty(pair) in script, f'Incorrect early/late loads at {corner}'
        assert inputs[str(spef)] == spef_sha, f'Different SPEF for {corner}'
        for role, path in zip(('early', 'late'), pair):
            assert inputs.get(str(path)) == sha(path), (
                f'{corner} {role} Liberty input hash for {path.name} is missing or different')
        results['timing_'+corner] = result

    if controls is not None:
        message = 'timing-ss: exit_status must be integer zero'
        with require_refusal(AssertionError, message):
            require_successful_timing_stage({**receipts['ss'], 'exit_status': 17})
        controls['failed_timing_stage'] = message
    return results


def verify_handoffs(work, kit, example, flow, state, measurements):
    top = flow.config['DESIGN_NAME']
    steps = {step.id: step for step in flow.step_objects}
    grid = steps[PowerGrid.id]
    routed = steps[RoutedCDL.id]
    counts = {name: state.metrics.get(f'zpdk45__{name}', 0) for name in ('hold_buffers', 'electrical_buffers')}
    counts.update({name: state.metrics[f'zpdk45__{name}'] for name in ('clock_buffers', 'taps', 'unwired_nets')})
    counts.update(routing_violations=state.metrics['route__drc_errors'],
                  antenna_violations=state.metrics['route__antenna_violation__count'],
                  drc_errors=state.metrics['klayout__drc_error__count'],
                  density_warnings=state.metrics['zpdk45__density_warnings'],
                  matched_mos=state.metrics['zpdk45__matched_mos'])
    counts.update(used_routing_layers(state[DesignFormat.GDS]))
    geometry = tap_geometry(flow, state, counts['taps'])
    power = (Path(grid.step_dir)/'power-grid.log').read_text().splitlines()
    for net in ('VDD', 'VSS'):
        assert power.count('POWER_GRID_OK '+net) == 1, f'Missing power grid check for {net}'

    reports = Path(steps[Timing.id].step_dir)
    spef = Path(state[DesignFormat.SPEF]['*'])
    timing_controls = {}
    counts.update(verify_timing(kit, flow.config, reports, spef, controls=timing_controls))

    # Present the actual LibreLane outputs under the filenames used by the
    # native example checks, including the native placement reports.
    placed = grid.state_in.result()
    placement = Path(placed[DesignFormat.ODB]).parent
    runner = Runner(work/'controls', [], job_budget())
    views = {'synth.v': placed[DesignFormat.NETLIST], 'synth.json': state[SYNTH_JSON],
             'routed.odb': state[DesignFormat.ODB], 'routed.def': state[DesignFormat.DEF],
             'nominal.spef': spef, 'merged.gds': state[DesignFormat.GDS], 'routed.cdl': state[DesignFormat.CDL],
             'inventory.tsv': Path(routed.step_dir)/'inventory.tsv',
             'design-buffers.txt': state[DESIGN_BUFFERS], 'clock-repair-buffers.txt': state[CLOCK_REPAIR_BUFFERS]}
    for filename in ('hold-repair.log', 'hold-check.log', 'scaled-floorplan.tsv'):
        if (placement/filename).is_file():
            views[filename] = placement/filename
    views.update({path.name: path for path in reports.glob('timing-*.log')})
    for name, path in views.items():
        (runner.out/name).symlink_to(path)

    source, sdc = example/(top+'.v'), example/(top+'.sdc')
    if top == 'counter4':
        controls = counter_controls(work, kit, flow, state, grid, routed, runner, source, sdc, counts, geometry)
    elif top == 'divider':
        controls = check_divider(work, kit, flow, placed, runner, source, sdc, counts)
    else:
        check_example = {'ramp_ctrl': check_ramp, 'fracn': check_fracn}[top]
        controls = check_example(work, runner, None, top, source, sdc, counts, measurements)
    check_control_inventory(top, controls)
    controls = {**controls, **timing_controls}
    counts['negative_controls'] = len(controls)
    (work/'controls.json').write_text(json.dumps(controls, indent=2)+'\n')
    return counts


def counter_controls(work, kit, flow, state, grid, routed, runner, source, sdc, counts, geometry):
    top = flow.config['DESIGN_NAME']

    def compare(layout, cdl, label):
        return command([executable('python'), ROOT/'tools/zpdk45_lvs.py', '--layout', layout,
                        '--routed-netlist', cdl, '--cell', top, '--report', work/(label+'.rpt')],
                       work, label)

    check_scaled_pitch(work, flow, grid)
    controls = check_controls(work, runner, compare, top, source, sdc, counts, {})
    controls.update(check_database_faults(work, kit, flow, grid, routed.state_in.result(), runner))
    controls.update(check_step_faults(work, flow, state, runner))
    layout, core, taps = geometry
    controls['missing_array_tap'] = missing_array_tap(work, flow, state, layout, counts['taps'])
    controls['missing_taps'] = missing_taps(work, flow, state, layout, core, taps)
    counts['missing_tap_markers'] = controls['missing_taps']
    return controls
