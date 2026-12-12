#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the ZPDK45 guide in a clean checkout and verify its published results."""
from collections import Counter
from contextlib import contextmanager
from itertools import zip_longest
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
from statistics import mean, stdev
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, job_budget, main, single_thread_env, write_json
from checks.digital.simulation import rising_samples
from checks.examples import waveforms
from checks.examples.hvt_inverter import measure as hvt_measure
from checks.guide import pages
from checks.run_all import enable_child_reaping, process_children, stop_adopted_children, stop_process_trees
from env.check_tools import guarded_command
from examples.analog.hvt_inverter import bench as hvt_bench
from examples.analog.schematic import CORNERS as ANALOG_CORNERS, selectors
from generators.digital.flow.kit_select import EULER_FIRST
from generators.digital.flow.validate import timing, timing_met
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.liberty.config import CORNERS
from generators.io.cells import SPECS as IO_CELLS
from generators.io.frame import RAIL_METAL
from generators.klayout import netlist_ref, release
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.symbols.generate import MIXED_LIBRARIES
from tools.zpdk45_lvs import read_netgen_report

GUIDE = ROOT/'docs/guide'
ID_VG_DECK = Path('examples/first-exercise/id-vg.cir')
COUNTER_OUT = Path('build/counter-sim')
COUNTER_EXAMPLE = Path('examples/digital/counter4/README.md')
CELL_VERILOG = 'libs.ref/zpdk45_std/verilog/zpdk45_std.v'
ROUTED_EXAMPLES = ('divider', 'ramp_ctrl', 'fracn')
LIBRELANE_GUIDE = Path('docs/guide/librelane.md')
IO_CDL = Path('libs.ref/zpdk45_io/cdl/zpdk45_io.cdl')
NETGEN_SETUP = Path('libs.tech/klayout/lvs/zpdk45_setup.tcl')
PHASE_BUDGETS = {
    # Allow for cold tool runs and overlap with other checks on a shared host.
    'main': 730,
    'own_design': 240,
    'pad_ring': 120,
    'converter': 300,
    'own_layout': 180,
    'inverter-corners': 30,
    'inverter-mismatch': 40,
    'hvt-inverter': 100,
    # Also covers offline LibreLane installation and a fresh divider route.
    'relocated': 960,
}
# The guide process imports its code before it starts. Bound the small handoff
# between phase records and the final result separately from the phase work.
HANDOFF_SECONDS = 15
phase_updates = None


class CommandFailed(AssertionError):
    def __init__(self, block, status, output):
        super().__init__(f'{block}: shell commands exited with status {status}\n{output}')
        self.block, self.status, self.output = block, status, output


class ClaimMismatch(AssertionError):
    """A measurement disagrees with the value in the published page."""


def shell_blocks(blocks, source, logs, prefix, deadline, section_store=None, *,
                 phase='main', kit=None, errexit=True):
    logs.mkdir()
    home = logs/'home'
    home.mkdir()
    tmp = logs/'tmp'
    tmp.mkdir()
    current_block = logs/'current-block'
    if phase_updates is not None:
        phase_updates.send(('shell', current_block))
    # Guide blocks share a shell with the digital flows. Cap only the simulator.
    thread_settings = ' '.join(f'{name}={value}' for name, value in single_thread_env({}).items())
    shell = [f'ngspice() {{ {thread_settings} command ngspice "$@"; }}']
    for label, commands in blocks:
        script = logs/(label+'.sh')
        script.write_text(commands, encoding='utf-8')
        shell.append(f'printf "%s\\n" {shlex.quote(label)} > {shlex.quote(str(current_block))}')
        shell.append(f'printf "%s\\n" {shlex.quote(label)}')
        shell.append(f'source {shlex.quote(str(script))} > {shlex.quote(str(logs/(label+".log")))} 2>&1')
        if label == 'install':
            shell.append('test "$PDK_ROOT/$PDK" = "$PWD/build/pdk"')
            shell.append('test "$(command -v python)" = "$TOOLS_PREFIX/bin/python"')

    # Keep the parent process's native loader environment, including any
    # sandbox runtime. Discard settings that can select tools or startup files.
    env = {key: value for key, value in os.environ.items()
           if key == 'PATH' or key.startswith('LD_')}
    env.update(TOOLS_PREFIX=str(prefix), HOME=str(home), TMPDIR=str(tmp),
               QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1',
               OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
               ZPDK45_JOBS=str(job_budget()), LANG='C.UTF-8')
    if blocks and blocks[0][0] != 'install':
        # Standalone blocks use the PATH established by the install page.
        env['PATH'] = str(prefix/'bin') + os.pathsep + env['PATH']
        kit = kit if kit is not None else source/'build/pdk'
        env.update(PDK_ROOT=str(kit.parent), PDK=kit.name)
    if section_store is not None:
        env['ZPDK45_PEX_SECTION_STORE'] = str(section_store)
    options = '-euo' if errexit else '-uo'
    with subprocess.Popen(['bash', '--noprofile', '--norc', options, 'pipefail',
                           '-c', '\n'.join(shell)], cwd=source, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True) as process:
        try:
            remaining = max(0, deadline - time.monotonic()) if phase_updates is None else None
            stdout, stderr = process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, _ = process.communicate()
            label = stdout.splitlines()[-1] if stdout else 'shell setup'
            raise AssertionError(
                f'Guide phase {phase} hung after {PHASE_BUDGETS[phase]:g} seconds in {label}') from None
    if phase_updates is not None:
        label = stdout.splitlines()[-1] if stdout else 'shell setup'
        phase_updates.send(('python', f'Python verification after {label}'))
    if process.returncode:
        label = stdout.splitlines()[-1] if stdout else 'shell setup'
        log = logs/(label+'.log')
        raise CommandFailed(label, process.returncode, stderr + (log.read_text() if log.exists() else ''))


def artifact(root, page, relative, *, allow_empty=False):
    if f'`{relative}`' not in page:
        raise AssertionError(f'Guide no longer names the output {relative}')
    path = root/relative
    if not path.is_file() or (not allow_empty and not path.stat().st_size):
        raise AssertionError(f'Missing or empty output {relative}')
    return path


def close(label, actual, expected, allowance):
    if (actual is None or not all(map(math.isfinite, (actual, expected, allowance)))
            or allowance < 0 or abs(actual-expected) > allowance):
        raise ClaimMismatch(f'{label}: measured {actual}, guide states {expected} ± {allowance}')


def measure_id_vg(root, text, log, *, kit=None):
    data = artifact(root, text, 'build/first-exercise/id-vg.dat')
    plot = artifact(root, text, 'build/first-exercise/id-vg.ps')
    kit = kit if kit is not None else root/'build/pdk'
    deck_dir = (kit/ID_VG_DECK).parent
    if any((deck_dir/output.name).exists() for output in (data, plot)):
        raise AssertionError('Id–Vg outputs were written into the installed kit')
    if not plot.read_bytes().startswith(b'%!PS-Adobe-') or '%%Creator: ngspice' not in plot.read_text():
        raise AssertionError('The headless Id–Vg plot is not ngspice PostScript')
    lines = data.read_text().splitlines()
    if lines[0].split() != ['v-sweep', 'id_ua'] or len(lines) != 102:
        raise AssertionError('Unexpected Id–Vg data header or sample count')
    rows = [tuple(map(float, line.split())) for line in lines[1:]]
    for i, (voltage, current) in enumerate(rows):
        if not math.isclose(voltage, i/100, abs_tol=1e-9) or not math.isfinite(current):
            raise AssertionError('Invalid Id–Vg sweep data')
    if not rows[0][1] < rows[-1][1] or re.search(r'\b(?:error|fatal)\b', log, re.I):
        raise AssertionError('Id–Vg simulation did not complete with rising current')
    gate, expected, allowance = pages.id_claim(text)
    actual, = [current for voltage, current in rows if math.isclose(voltage, gate, abs_tol=1e-9)]
    close('Id–Vg drain current (µA)', actual, expected, allowance)
    return {'gate_v': gate, 'current_ua': actual, 'points': len(rows)}


def verify_install(root, text):
    kit = root/'build/pdk'
    if ('`build/pdk`' not in text or
            any(not (kit/'libs.tech/ngspice'/lib).is_file() for lib, _ in selectors('tt')) or
            not (kit/'examples/analog/schematic/OTA5T.sch').is_file() or
            not (kit/ID_VG_DECK).is_file()):
        raise AssertionError('The build did not install the kit described by the guide')


def counter_samples(count):
    samples = [int(q, 2) for (q,) in rising_samples(count, 'clk', ('q',))]
    assert samples == [cycle % 16 for cycle in range(1, 21)], 'Guide counter waveform differs'
    return samples


def verify_counter(root, text):
    out = COUNTER_OUT
    samples = counter_samples(artifact(root, text, f'{out}/count.vcd'))
    artifact(root, text, f'{out}/synth.v')
    artifact(root, text, f'{out}/merged.gds')
    artifact(root/out, text, 'flow.json')
    reports = {}
    for corner in CORNERS:
        report = artifact(root/out, text, f'timing-{corner}.log')
        values = timing(report.read_text())
        if values['max_slew_ps'] is None or values['max_capacitance_ff'] is None:
            raise AssertionError(f'{report.name}: missing measured slew or capacitance')
        reports[corner] = values
    return {'clock_edges': len(samples), 'final_count': samples[-1], 'timing': reports}


def counter_limit_control(source, text, work, kind):
    original = source/COUNTER_OUT
    report = 'timing-tt.log'
    lines = (original/report).read_bytes().splitlines(keepends=True)
    markers = [line.rstrip(b'\r\n') for line in lines]
    begin = f'LIMIT_{kind.upper()}_BEGIN'.encode()
    end = f'LIMIT_{kind.upper()}_END'.encode()
    if markers.count(begin) != 1 or markers.count(end) != 1:
        raise AssertionError(f'Expected one {kind} section for the counter control')
    start, stop = markers.index(begin) + 1, markers.index(end)
    section = lines[start:stop]
    retained = [line for line in section if not line.rstrip().endswith((b'(MET)', b'(VIOLATED)'))]
    if retained == section:
        raise AssertionError(f'Expected measured {kind} rows for the counter control')

    output = work/COUNTER_OUT
    output.mkdir(parents=True)
    unchanged = ('count.vcd', 'synth.v', 'merged.gds', 'flow.json',
                 *(f'timing-{corner}.log' for corner in CORNERS if corner != 'tt'))
    for name in unchanged:
        (output/name).symlink_to(original/name)

    (output/report).write_bytes(b''.join(lines[:start] + retained + lines[stop:]))
    try:
        verify_counter(work, text)
    except AssertionError as exc:
        if str(exc) != f'{report}: missing measured slew or capacitance':
            raise
        return str(exc)
    raise AssertionError(f'Counter timing report passed without {kind} rows')


def saved_placement_legal(out):
    """Check the saved database itself: the stage script may never have run its own check."""
    def completed(result):
        if 'SAVED_PLACEMENT_LEGAL' not in result.stdout.splitlines():
            raise RuntimeError('The saved placement check did not finish')

    (out/'saved-placement.tcl').write_text('read_db placed.odb\ncheck_placement -verbose\nputs SAVED_PLACEMENT_LEGAL\n')
    try:
        guarded_command([executable('openroad'), '-no_splash', '-exit', 'saved-placement.tcl'],
                        out/'saved-placement.log', timeout=300, validate=completed, cwd=out)
    except RuntimeError:
        return False
    return True


def verify_own_placement(out, text):
    """Require legal placement from the sign that the selected floorplan gives."""
    count = r'^Total Placement Failures:\s+(\d+)$'
    placement = (out/'placement.log').read_text()
    documented = all(sign in text for sign in ('`Total Placement Failures: 0`', '`check_placement -verbose`'))
    if (out/'scaled-floorplan.tsv').exists():
        failures = re.findall(count, placement, re.M)
        legal = bool(failures) and all(value == '0' for value in failures)
    else:
        # Tapped row packing prints no summary: the stage's own legality check decides.
        database = out/'placed.odb'
        legal = (re.search(r'^check_placement -verbose$', (out/'placement.tcl').read_text(), re.M)
                 and re.search(r'^\[INFO PPL-0008\] Successfully assigned pins', placement, re.M)
                 and not re.search(r'Total Placement Failures:\s+0*[1-9]|DPL-0036|Check placement failed|\[ERROR|^Error:',
                                   placement, re.M)
                 and database.is_file() and database.stat().st_size
                 and all(value == '0' for log in ('clock-tree.log', 'hold-check.log')
                         for value in re.findall(count, (out/log).read_text(), re.M)))
    if not documented or not legal or not saved_placement_legal(out):
        raise AssertionError('Shift register: expected zero placement failures')


def verify_own_design(root, text, logs, *, kit=None):
    out = root/'build/shift-register/route'
    for name in ('synth.v', 'merged.gds', 'routed.v', 'routed.def', 'routed.cdl', 'nominal.spef'):
        artifact(out, text, name)
    receipt = json.loads(artifact(out, text, 'flow.json').read_text())
    placed = {}
    for stage in ('placement', 'clock-tree', 'post-clock-repair', 'hold-check'):
        artifact(out, text, stage+'.log')
        row, = (row for row in receipt['stages'] if row['name'] == stage)
        if row['exit_status'] != 0 or 'error' in row:
            raise AssertionError(f'Shift register: {stage} did not complete')
        placed[stage] = 'complete'
    verify_own_placement(out, text)
    artifact(out, text, 'antennas.rpt', allow_empty=True)
    routing = artifact(out, text, 'detailed-route.log').read_text()
    for marker in ('ROUTE_DRVS', 'ROUTED_ANTENNA_VIOLATIONS'):
        if re.findall(rf'^{marker} (\d+)$', routing, re.M) != ['0']:
            raise AssertionError(f'Shift register: expected {marker} 0')

    reports = {}
    kit = kit if kit is not None else root/'build/pdk'
    libraries = read_libraries(kit/LIBERTY_PATH)
    for corner in CORNERS:
        report = artifact(out, text, f'timing-{corner}.log')
        values = timing(report.read_text())
        if (values['max_slew_ps'] is None or values['max_capacitance_ff'] is None
                or not timing_met(values)):
            raise AssertionError(f'{report.name}: missing or failing shift register timing results {values}')
        files = libraries.timing(corner)
        script = report.with_suffix('.tcl').read_text().splitlines()
        if 'read_spef {nominal.spef}' not in script:
            raise AssertionError(f'{report.name}: nominal SPEF not loaded')
        # One file for early and late timing is read once, without a mode.
        modes = ('',) if len(files) == 1 else ('-min ', '-max ')
        for mode, path in zip(modes, files, strict=True):
            if f'`{path.name}`' not in text or f'read_liberty {mode}{{{path}}}' not in script:
                raise AssertionError(f'{report.name}: wrong or undocumented {corner} library')
        reports[corner] = values

    artifact(out, text, 'drc.lyrdb')
    drc = (logs/'shift-register-drc.log').read_text()
    warnings = int(pages.one(r'^DRC: 0 violations, (\d+) warnings$', drc))
    lvs = read_netgen_report(artifact(out, text, 'lvs.rpt').read_bytes(), 'shift_register')
    if not lvs['matches'] or 'LVS: match ' not in (logs/'shift-register-lvs.log').read_text():
        raise AssertionError('Shift register: routed LVS did not match')

    refused = root/'build/shift-register/refused'
    stages = json.loads((refused/'flow.json').read_text())['stages']
    synthesis_log = (refused/'synthesis.log').read_text()
    diagnostic = pages.one(r'^(ERROR: .*missing_register.*)$', synthesis_log)
    stated = pages.one(r'^```text\n(ERROR: .+)\n```$', text)
    if (diagnostic != stated or stages[-1]['name'] != 'synthesis'
            or not stages[-1]['exit_status']):
        raise AssertionError('Missing module: expected the documented synthesis refusal')
    return {'placement': placed, 'routing_violations': 0, 'antenna_violations': 0, 'timing': reports,
            'drc': {'violations': 0, 'warnings': warnings}, 'lvs': lvs, 'refusal': diagnostic}


def verify_flow(root, text, logs):
    from klayout import db
    out = 'build/ota-flow/'
    netlist = artifact(root, text, out+'OTA5T.spice').read_text()
    if not re.search(r'^\.subckt OTA5T\b', netlist, re.M):
        raise AssertionError('Xschem did not netlist the OTA5T subcircuit')
    expected = [(str(root/'build/pdk/libs.tech/ngspice'/library), section)
                for library, section in selectors('tt')]
    selected = [tuple(shlex.split(line)[1:]) for line in netlist.splitlines()
                if line.startswith('.lib ')]
    if sorted(selected) != sorted(expected):
        raise AssertionError('Xschem did not select the installed typical libraries')

    path = artifact(root, text, out+'ota5t.gds')
    layout = db.Layout()
    layout.read(str(path))
    if layout.top_cell().name != 'OTA5T' or layout.top_cell().is_empty():
        raise AssertionError('GDS does not contain the OTA5T layout')
    for stage, extension, pattern in (
            ('drc', 'lyrdb', r'`(DRC: \d+ violations, \d+ warnings)`'),
            ('lvs', 'lvsdb', r'`(LVS: (?:match|mismatch) \(connectivity and drawn device parameters\))`')):
        artifact(root, text, out+'ota5t.'+extension)
        stated = pages.one(pattern, text)
        if stated not in logs[stage].splitlines():
            raise ClaimMismatch(f'{stage.upper()} output differs from the guide: {stated}')
    warnings = [line for line in logs['drc'].splitlines() if line.endswith(' (warning)')]
    if not warnings or any(not line.startswith('PRJ.DENSITY.') for line in warnings):
        raise AssertionError('DRC warnings differ from the stated metal density markers')

    extracted = artifact(root, text, out+'ota5t-extracted.spice').read_text()
    report = json.loads(logs['extraction'])
    stated = int(pages.one(r'`refusals` equal to `(\d+)`', text))
    if report['refusals'] != stated:
        raise ClaimMismatch(f'Extraction printed {report["refusals"]} refusals, guide states {stated}')
    if not (re.search(r'^\.subckt OTA5T\b', extracted, re.M)
            and re.search(r'^R\w+ ', extracted, re.M) and re.search(r'^C\w+ ', extracted, re.M)
            and report['section_solves'] > 0):
        raise AssertionError('Extraction did not produce the extended OTA netlist and report')

    measured = {}
    meta = dict(bench='ota5t_ac', columns=['frequency', 'gain_real', 'gain_imag'],
                points=221, section='tt', temperature_c=27)
    for label in ('schematic', 'extracted'):
        wave = artifact(root, text, out+label+'/wave.dat')
        result = waveforms.assess(0, logs[label+'-ac'], wave.read_text(), meta)
        if result['errors']:
            raise AssertionError(f'{label} AC simulation: {result["errors"]}')
        measured[label] = result['measured']
    for label, (key, scale) in pages.AC_MEASUREMENTS.items():
        pre, post, allowance = pages.ac_claim(text, label)
        for kind, expected_value in (('schematic', pre), ('extracted', post)):
            actual = measured[kind][key]
            close(f'{kind} {label}', actual*scale if actual is not None else None, expected_value, allowance)

    return {'drc': pages.one(r'`(DRC: [^`]+)`', text), 'lvs': pages.one(r'`(LVS: [^`]+)`', text),
            'extraction': {k: report[k] for k in ('refusals', 'section_solves', 'extraction_seconds')},
            **measured}


def id_vg_controls(text, run, source, prefix, deadline):
    needle = '\nngspice '
    if text.count(needle) != 1:
        raise AssertionError('Expected one ngspice invocation for the misspelling control')
    match = pages.ID_ROW.search(text)
    wrong_current = (text[:match.start('current')] + str(float(match['current'])+10)
                     + text[match.end('current'):])
    mutations = {'misspelled-command': text.replace(needle, '\nngpsice '),
                 'wrong-stated-current': wrong_current}
    detected = {}
    for name, modified in mutations.items():
        work = run/name
        kit = work/'build/pdk'
        shutil.copytree(source/'build/pdk', kit)
        path = work/'first-exercise.md'
        path.write_text(modified, encoding='utf-8')
        page = path.read_text()
        logs = work/'logs'
        try:
            shell_blocks(pages.blocks(page, path.name), work, logs, prefix, deadline)
            measure_id_vg(work, page, (logs/'id-vg.log').read_text())
        except CommandFailed as exc:
            if name != 'misspelled-command' or (exc.block, exc.status) != ('id-vg', 127) or (
                    'ngpsice: command not found' not in exc.output):
                raise
            detected[name] = 'ngpsice: command not found (127)'
        except ClaimMismatch as exc:
            if name != 'wrong-stated-current' or not str(exc).startswith('Id–Vg drain current (µA):'):
                raise
            detected[name] = str(exc)
        else:
            raise AssertionError(f'{name}: changed page passed the guide check')
    return detected


def extracted_frequency_control(text, run, source, logs):
    label = 'Unity-gain frequency (MHz)'
    match = pages.ac_row(label).search(text)
    start, end = match.span('extracted')
    allowance = pages.ac_claim(text, label)[2]
    wrong_frequency = float(match['extracted']) + 2*allowance + 10
    path = run/'wrong-post-layout-unity-gain.md'
    path.write_text(text[:start] + str(wrong_frequency) + text[end:], encoding='utf-8')
    try:
        verify_flow(source, path.read_text(), logs)
    except ClaimMismatch as exc:
        if not str(exc).startswith(f'extracted {label}:'):
            raise
        return str(exc)
    raise AssertionError('wrong-post-layout-unity-gain: changed page passed the guide check')


def verify_pad_ring(source, text, logs, *, kit=None):
    from klayout import db

    lef = (logs/'pad-ring-lef.log').read_text()
    names = re.findall(r'^IO cell (\w+)$', lef, re.M)
    if sorted(names) != sorted(IO_CELLS):
        raise AssertionError(f'OpenROAD loaded the wrong IO library: {names}')

    layout = db.Layout()
    layout.read(str(artifact(source, text, 'build/pad-ring/ring.gds')))
    ring = layout.top_cell()
    if ring.name != 'PAD_RING' or ring.is_empty():
        raise AssertionError('Expected the PAD_RING layout')
    placed = {instance.cell.name for instance in ring.each_inst()}
    if placed != set(IO_CELLS):
        raise AssertionError(f'Pad ring placed the wrong IO masters: {sorted(placed)}')
    kit = kit if kit is not None else source/'build/pdk'
    spec = Inputs(kit).layers[RAIL_METAL]
    layer = layout.layer(spec['gds_layer'], spec['purposes']['drawing'])
    merged = db.Region(ring.begin_shapes_rec(layer)).merged()
    center = ring.bbox().center()
    rings = [polygon for polygon in merged.each()
             if any(db.Polygon(list(polygon.each_point_hole(i))).inside(center)
                    for i in range(polygon.holes()))]
    if len(rings) != 2:
        raise AssertionError('Expected two separate closed metal3 rails around the center')

    artifact(source, text, 'build/pad-ring/ring.lyrdb')
    drc = (logs/'pad-ring-drc.log').read_text()
    warnings = int(pages.one(r'^DRC: 0 violations, (\d+) warnings$', drc))
    markers = [line for line in drc.splitlines() if line.endswith(' (warning)')]
    if not warnings or not markers or any(not line.startswith('PRJ.DENSITY.') for line in markers):
        raise AssertionError('Pad ring: expected only metal density warnings')

    artifact(source, text, 'build/pad-ring/ring.lvsdb')
    lvs = (logs/'pad-ring-lvs.log').read_text()
    stated = pages.one(r'`(LVS: [^`]+)`', text)
    if stated != 'LVS: match (connectivity and drawn device parameters)' or stated not in lvs.splitlines():
        raise ClaimMismatch('Pad ring LVS did not match as stated')
    return {'lef_cells': len(names), 'gds_cells': len(placed), 'closed_rails': len(rings),
            'drc': {'violations': 0, 'warnings': warnings}, 'lvs': stated}


def pad_ring_control(source, directory, prefix, deadline, commands):
    # Change only the supply connections of the analog pad in the top CDL.
    label = 'pad-ring-lvs'
    shell = dict(commands)[label]
    original = 'Xana VSS VDD ANA IO_ANA'
    if shell.count(original) != 1:
        raise AssertionError('Expected one analog pad instance for the swapped-rails control')
    changed = shell.replace(original, 'Xana VDD VSS ANA IO_ANA').replace(
        'build/pad-ring/ring.cdl', 'build/pad-ring/swapped.cdl').replace(
        'build/pad-ring/ring.lvsdb', 'build/pad-ring/swapped.lvsdb')
    mismatch = 'LVS: mismatch (connectivity and drawn device parameters)'
    try:
        shell_blocks([(label, changed)], source, directory, prefix, deadline, phase='pad_ring')
    except CommandFailed as exc:
        report = source/'build/pad-ring/swapped.lvsdb'
        if (exc.block != label or exc.status != 1 or mismatch not in exc.output.splitlines()
                or not report.is_file() or not report.stat().st_size):
            raise
        return mismatch
    raise AssertionError('Pad ring LVS missed the swapped supply connections')


def missing_io_cdl_control(kit, directory, prefix, deadline, script):
    incomplete = directory/'kits'/kit.name
    shutil.copytree(kit, incomplete)
    (incomplete/IO_CDL).unlink()
    control = directory/'source'
    out = control/'build/pad-ring'
    out.mkdir(parents=True)
    tools = control/'tools'
    tools.mkdir()
    (tools/'zpdk45_lvs.py').write_text(
        "from pathlib import Path\nPath('build/pad-ring/lvs-called').touch()\n")
    failure = None
    try:
        shell_blocks([('pad-ring-lvs', script)], control, directory/'logs', prefix, deadline,
                     phase='relocated', kit=incomplete, errexit=False)
    except CommandFailed as exc:
        failure = exc
    status = 0 if failure is None else failure.status
    cdl = out/'ring.cdl'
    size = cdl.stat().st_size if cdl.exists() else 0
    lvs_called = (out/'lvs-called').exists()
    if status != 1 or size or lvs_called:
        raise AssertionError(
            f'Missing IO CDL: expected exit 1, an empty CDL and no LVS call. '
            f'Got exit {status}, {size} CDL bytes and LVS called: {lvs_called}')
    if (failure.block != 'pad-ring-lvs' or str(incomplete/IO_CDL) not in failure.output
            or 'No such file or directory' not in failure.output):
        raise failure
    return 'Missing IO CDL stopped the pad-ring commands before LVS'


def verify_converter(source, text, log):
    code = int(pages.one(pages.CONVERTER_CODE, log))
    stated = int(pages.one(pages.CONVERTER_CODE, text))
    if code != stated:
        raise ClaimMismatch(f'Converter printed code {code}, guide states {stated}')
    edge = int(pages.one(pages.CONVERTER_DONE_EDGE, log))
    stated_edge = int(pages.one(pages.CONVERTER_DONE_EDGE, text))
    if edge != stated_edge:
        raise ClaimMismatch(f'Converter printed done edge {edge}, guide states {stated_edge}')
    waveform = (source/Path(pages.one(r'^Waveform: (.+)$', log))).resolve()
    output = source/'build/converter'
    if (not waveform.is_relative_to(output) or waveform.name != 'converter.dat'
            or not waveform.is_file() or not waveform.stat().st_size):
        raise AssertionError(f'Missing or invalid converter waveform: {waveform}')
    return {'code': code, 'done_edge': edge, 'waveform': waveform.relative_to(source).as_posix()}


def converter_code_control(source, text, log, directory, code):
    wrong = (code + 1) % 16
    changed = directory/'wrong-converter-code.md'
    changed.write_text(pages.CONVERTER_CODE.sub(f'Code: {wrong}', text), encoding='utf-8')
    try:
        verify_converter(source, changed.read_text(encoding='utf-8'), log)
    except ClaimMismatch as exc:
        if str(exc) != f'Converter printed code {code}, guide states {wrong}':
            raise
        return str(exc)
    raise AssertionError('wrong-converter-code: changed page passed the guide check')


def converter_done_edge_control(source, text, log, directory, edge):
    wrong = edge + 1
    changed = directory/'wrong-converter-done-edge.md'
    changed.write_text(pages.CONVERTER_DONE_EDGE.sub(f'Done edge: {wrong}', text), encoding='utf-8')
    try:
        verify_converter(source, changed.read_text(encoding='utf-8'), log)
    except ClaimMismatch as exc:
        if str(exc) != f'Converter printed done edge {edge}, guide states {wrong}':
            raise
        return str(exc)
    raise AssertionError('wrong-converter-done-edge: changed page passed the guide check')


OWN_LAYOUT_OUT = 'build/own-layout'


def verify_own_layout(source, text, logs, *, kit=None):
    def read(name):
        return (logs/(name+'.log')).read_text()

    out = OWN_LAYOUT_OUT
    kit = kit if kit is not None else source/'build/pdk'
    pcells = kit/'generators/pcells/zpdk45_pcells.py'
    if f'Loaded PCells from {pcells}' not in read('own-layout-draw').splitlines():
        raise AssertionError('The layout did not use the installed PCells')
    drc = {}
    match = pages.one(r'`(LVS: match \(connectivity and drawn device parameters\))`', text)
    for name, block in (('inverter', None), ('inverter-filled', 'own-layout-check-fill')):
        for extension in ('gds', 'lyrdb', 'lvsdb'):
            artifact(source, text, f'{out}/{name}.{extension}')
        rules = read(block or 'own-layout-drc')
        drc[name] = int(pages.one(r'^DRC: 0 violations, (\d+) warnings$', rules))
        warnings = [line for line in rules.splitlines() if line.endswith(' (warning)')]
        if not warnings or any(not line.startswith('PRJ.DENSITY.') for line in warnings):
            raise ClaimMismatch(f'{name}: expected only metal density warnings')
        if match not in read(block or 'own-layout-lvs').splitlines():
            raise ClaimMismatch(f'{name}: LVS did not print the documented match')
    if drc['inverter-filled'] != drc['inverter'] - 1:
        raise ClaimMismatch('Expected one fewer DRC density warning after fill')

    fill = json.loads(artifact(source, text, f'{out}/fill.json').read_text())
    layer, = fill['layers']
    if (layer['layer'] != 'metal2' or layer['input_rectangles'] != 0 or layer['fill_shapes'] <= 0
            or not any(window['below_minimum'] for window in layer['before'])
            or any(window['below_minimum'] or window['above_maximum'] for window in layer['after'])):
        raise ClaimMismatch('Expected the added metal2 tiles to meet the selected density limits')

    refusal = pages.one(r'`(each net requires exactly one known M2 label)`', text)
    if (refusal not in read('own-layout-extraction')
            or (source/out/'inverter-extracted.spice').exists()):
        raise ClaimMismatch('The extraction command did not refuse the layout for the stated reason')

    curves = {}
    for corner in ('ss', 'ff'):
        for temperature in (-40, 27, 125):
            name = f'{corner}-{temperature}'
            verify_model_paths(source/out/(name+'.cir'), kit, [('zpdk45_corner.lib', corner)])
            data = (source/out/(name+'.dat')).read_text().splitlines()
            rows = [tuple(map(float, line.split())) for line in data[1:]]
            if (len(rows) != 21 or data[0].lower().split() != ['v-sweep', 'v(out)']
                    or any(not math.isclose(vin, i/20, abs_tol=1e-9) or not math.isfinite(vout)
                           for i, (vin, vout) in enumerate(rows))
                    or rows[0][1] <= rows[-1][1]):
                raise ClaimMismatch(f'{name}: expected an inverter transfer curve from 0 to 1 V')
            curves[name] = [vout for _, vout in rows]
    if curves['ss-27'] == curves['ff-27'] or curves['ss--40'] == curves['ss-125']:
        raise ClaimMismatch('Expected the example curves to change with corner and temperature')
    return {'drc_warnings': drc, 'lvs': match, 'metal2_fill_shapes': layer['fill_shapes'],
            'extraction_refusal': refusal, 'corner_runs': list(curves)}


def own_layout_label_control(source, logs, prefix, deadline, commands, text):
    commands = dict(commands)
    draw, lvs = 'own-layout-draw', 'own-layout-lvs'
    labels = '("IN", 0.2, 0.8), ("OUT", 0.73, 0.8)'
    if commands[draw].count(labels) != 1:
        raise AssertionError('Expected one pair of IN and OUT labels for the LVS control')
    swapped = commands[draw].replace(labels, '("OUT", 0.2, 0.8), ("IN", 0.73, 0.8)')
    changed = [(draw, swapped.replace('inverter.gds', 'swapped.gds')),
               (lvs, commands[lvs].replace('inverter.gds', 'swapped.gds')
                .replace('inverter.lvsdb', 'swapped.lvsdb'))]
    # Keep the real input GDS and the original LVS report available.
    mismatch = pages.one(r'`(LVS: mismatch \(connectivity and drawn device parameters\))`', text)
    try:
        shell_blocks(changed, source, logs, prefix, deadline, phase='own_layout')
    except CommandFailed as exc:
        report = source/OWN_LAYOUT_OUT/'swapped.lvsdb'
        if ((exc.block, exc.status) != (lvs, 1) or mismatch not in exc.output.splitlines()
                or not report.is_file() or not report.stat().st_size):
            raise
        return mismatch
    raise AssertionError('Inverter LVS missed the swapped IN and OUT labels')


INVERTER_OUT = 'build/inverter-variation'
INVERTER_TEMPERATURES = (-40, 27, 125)
INVERTER_SEEDS = range(1, 17)


def inverter_readings(text, header, keys):
    lines = [line.split('\t') for line in text.splitlines()]
    if not lines or lines[0] != header or [tuple(row[:-1]) for row in lines[1:]] != keys:
        raise AssertionError('Missing, repeated or reordered inverter runs')
    try:
        values = [float(row[-1]) for row in lines[1:]]
    except ValueError as exc:
        raise AssertionError('Invalid inverter switching point') from exc
    if any(not 0 < value < 1 for value in values):
        raise AssertionError('Inverter switching point must be inside the input sweep')
    return [1000 * value for value in values]


def verify_model_paths(deck, kit, libraries):
    lines = deck.read_text().splitlines()
    selected = [tuple(shlex.split(line)[1:]) for line in lines if line.startswith('.lib ')]
    expected = [(str(kit/'libs.tech/ngspice'/library), section) for library, section in libraries]
    if selected != expected:
        raise AssertionError(f'{deck.name}: unexpected inverter library selection')
    return lines


def verify_inverter_run(source, name, libraries, temperature, seed, *, kit=None):
    output = source/INVERTER_OUT
    kit = kit if kit is not None else source/'build/pdk'
    netlist = verify_model_paths(output/f'{name}.cir', kit, libraries)
    temperatures = [line for line in netlist if line.startswith('.temp ')]
    if temperatures != [f'.temp {temperature}']:
        raise AssertionError(f'{name}: unexpected inverter temperature')
    driver = (output/f'{name}-driver.cir').read_text()
    if f'\nsetseed {seed}\nsource {INVERTER_OUT}/{name}.cir\n' not in driver:
        raise AssertionError(f'{name}: expected the seed to be set before sourcing the circuit')
    log = (output/f'{name}.log').read_text()
    if re.search(r'\b(?:error|fatal|redefinition)\b', log, re.I):
        raise AssertionError(f'{name}: ngspice reported a circuit or measurement error')


def verify_inverter_corners(source, text, log, *, kit=None):
    runs = [(corner, temp) for corner in ANALOG_CORNERS for temp in INVERTER_TEMPERATURES]
    values = inverter_readings(log, ['corner', 'temperature_c', 'trip_v'],
                               [(corner, str(temp)) for corner, temp in runs])
    measured = dict(zip(runs, values))
    for corner in ANALOG_CORNERS:
        claims = pages.one(pages.inverter_corner_row(corner), text)
        for temp, claim in zip(INVERTER_TEMPERATURES, claims):
            verify_inverter_run(source, f'{corner}-{temp}', selectors(corner), temp, 1, kit=kit)
            close(f'Inverter {corner} at {temp} °C (mV)', measured[corner, temp], float(claim), 0.5)
    return {corner: {str(temp): measured[corner, temp] for temp in INVERTER_TEMPERATURES}
            for corner in ANALOG_CORNERS}


def verify_inverter_mismatch(source, text, log, *, kit=None):
    data = artifact(source, text, f'{INVERTER_OUT}/mismatch.tsv').read_text()
    samples = inverter_readings(data, ['seed', 'trip_v'], [(str(seed),) for seed in INVERTER_SEEDS])
    for seed in INVERTER_SEEDS:
        verify_inverter_run(source, f'mc-{seed}',
                            [('zpdk45_mc.lib', 'tt_mc'), ('zpdk45_passive.lib', 'typ')], 27, seed, kit=kit)
    count, *claims = pages.one(pages.INVERTER_MISMATCH_ROW, text)
    if len(samples) != int(count):
        raise ClaimMismatch(f'Inverter mismatch: measured {len(samples)} samples, guide states {count}')
    average, spread, minimum, maximum = mean(samples), stdev(samples), min(samples), max(samples)
    if spread <= 0:
        raise ClaimMismatch('Inverter mismatch: expected a spread across seeds')
    for label, actual, claim in zip(('mean', 'sample standard deviation', 'minimum', 'maximum'),
                                    (average, spread, minimum, maximum), claims):
        close(f'Inverter mismatch {label} (mV)', actual, float(claim), 0.05)
    expected = (f'Switching point (mV): mean {average:.1f}, sample standard deviation {spread:.1f}\n'
                f'Sample range (mV): {minimum:.1f} to {maximum:.1f}\n')
    if log != expected:
        raise AssertionError('Printed mismatch summary disagrees with the samples')
    return dict(samples=len(samples), mean_mv=average, stdev_mv=spread,
                min_mv=minimum, max_mv=maximum)


def inverter_claim_control(verify, source, text, log, row, label):
    match = row.search(text)
    start, end = match.span('value')
    changed = text[:start] + str(float(match['value']) + 100) + text[end:]
    try:
        verify(source, changed, log)
    except ClaimMismatch as exc:
        if not str(exc).startswith(label):
            raise
        return str(exc)
    raise AssertionError('Changed inverter measurement passed the guide check')


HVT_PHASE = 'hvt-inverter'
HVT_SIMULATE = 'hvt-inverter-simulate'
HVT_EXAMPLE = Path('examples/analog/hvt_inverter')
HVT_LIBRARIES = Path('libs.tech/ngspice')
HVT_OUTPUT = Path('build/hvt-inverter')


def verify_hvt_selectors(deck, directory, kit):
    selected = []
    cards = re.sub(r'\n[ \t]*\+', ' ', deck.read_text())
    for line in cards.splitlines():
        words = line.split(maxsplit=1)
        directive = words[0].lower() if words else ''
        if not directive.startswith(('.lib', '.inc')):
            continue
        tokens = shlex.split(line)
        if directive != '.lib' or len(tokens) != 3:
            raise AssertionError(f'{deck.name}: expected only the installed TT library directives')
        _, filename, section = tokens
        selected.append((directory/filename, section.lower()))
    if [(path.name, section) for path, section in selected] != [(name, 'tt') for name in MIXED_LIBRARIES]:
        raise AssertionError(f'{deck.name}: expected exactly the installed TT library pair')

    kit_root = kit.resolve()
    for path, _ in selected:
        resolved = path.resolve()
        if not resolved.is_relative_to(kit_root):
            raise AssertionError(f'{deck.name}: selected library is outside the installed kit: {path}')
        if not path.is_file() or resolved != (kit/HVT_LIBRARIES/path.name).resolve():
            raise AssertionError(f'{deck.name}: expected the installed library {path.name}, selected {path}')


def hvt_inverter_devices(text, cell, kit, *, guarded):
    label, prefix = ('Xschem', 'x') if guarded else ('CDL', 'm')
    # Fold continuations before removing whitespace around assignments.
    lines = '\n'.join(line for raw in text.splitlines()
                      if (line := raw.strip()) and not line.startswith('*'))
    folded = re.sub(r'\n\+', ' ', lines)
    text = re.sub(r'\b(w|l|nf|m)[ \t]*=[ \t]*', r'\1=', folded, flags=re.I)
    try:
        spec, _ = netlist_ref.parse(text, cell, kit=kit)
        definitions, _ = netlist_ref.subcircuits(text, kit=kit)
    except (OSError, ValueError) as exc:
        raise AssertionError(f'{cell} {label}: {exc}') from exc
    _, ports, cards = definitions[cell.lower()]
    for card in cards:
        if not card[0].lower().startswith(prefix):
            raise AssertionError(f'{cell} {label}: expected {prefix.upper()} device card, found {card[0]}')

    family = 'core' if cell == 'INV_SVT' else 'hvt'
    expected = sorted((f'nfet_{family}', f'pfet_{family}'))
    devices = spec['devices']
    actual = sorted(device['device'] for device in devices)
    if actual != expected:
        raise AssertionError(f'{cell} {label}: expected devices {expected}, found {actual}')
    fields = {device['device']: ({pin: net.upper() for pin, net in device['terminals'].items()}
                                 | device['parameters']) for device in devices}
    return tuple(port.upper() for port in ports), fields


def verify_hvt_circuit(text, reference, cell, kit):
    actual_ports, actual = hvt_inverter_devices(text, cell, kit, guarded=True)
    expected_ports, expected = hvt_inverter_devices(reference, cell, kit, guarded=False)
    for position, (actual_port, expected_port) in enumerate(zip_longest(actual_ports, expected_ports), 1):
        if actual_port != expected_port:
            raise AssertionError(f'{cell} public pin order differs at position {position}: '
                                 f'Xschem {" ".join(actual_ports)}, CDL {" ".join(expected_ports)}')
    if set(expected_ports) != {'VDD', 'VSS', 'IN', 'OUT'}:
        raise AssertionError(f'{cell} CDL: expected public nets VDD VSS IN OUT, found {" ".join(expected_ports)}')
    for device, fields in expected.items():
        for field, value in fields.items():
            measured = actual[device][field]
            if measured != value:
                raise AssertionError(f'{cell} {device} {field}: Xschem {measured}, CDL {value}')


def hvt_body_control(text, reference, kit):
    cell = 'INV_HVT'
    # Match the fourth node of the guarded pMOS, allowing continuation lines.
    gap = r'[ \t]*(?:\n[ \t]*\+[ \t]*|[ \t])'
    pattern = rf'^[ \t]*X\S+(?:{gap}\S+){{3}}{gap}(VDD)(?={gap}pfet_hvt_x\b)'
    bodies = list(re.finditer(pattern, text, re.I | re.M))
    if len(bodies) != 1:
        raise AssertionError(f'{cell}: expected one guarded pMOS body on VDD for the wiring control')
    start, end = bodies[0].span(1)
    changed = text[:start] + 'VSS' + text[end:]
    try:
        verify_hvt_circuit(changed, reference, cell, kit)
    except AssertionError as exc:
        if str(exc) != f'{cell} pfet_hvt B: Xschem VSS, CDL VDD':
            raise
        verify_hvt_circuit(text, reference, cell, kit)
        return str(exc)
    raise AssertionError(f'{cell}: changed pMOS body passed the inverter guide circuit comparison')


def verify_hvt_measurements(out):
    values = {}
    for index, family in enumerate(('svt', 'hvt'), 1):
        readings = values[family] = {}
        for analysis in hvt_bench.ANALYSES:
            path = out/f'{analysis}-{family}.dat'
            meta = dict(bench='hvt_inverter', analysis=analysis)
            if analysis == 'delay':
                meta.update(columns=['time', 'input_v', f'output{index}_v'],
                            points=None, max_step_s=hvt_bench.MAX_STEP_S)
            else:
                meta.update(columns=['op_index', 'input_v', f'output{index}_v', f'supply{index}_a'], points=1)
            try:
                readings.update(hvt_measure.assess(path.read_text(), meta))
            except (OSError, ValueError) as exc:
                raise AssertionError(f'{path.name}: invalid inverter waveform: {exc}') from exc

    results, failures = {}, []
    for quantity, unit in hvt_measure.UNITS.items():
        svt, hvt = (values[family][quantity] for family in ('svt', 'hvt'))
        results[quantity] = dict(svt=svt, hvt=hvt, units=unit)
        leakage = quantity in hvt_measure.LEAKAGE_QUANTITIES
        if not (hvt < svt if leakage else hvt > svt):
            relation = 'less than' if leakage else 'greater than'
            failures.append(f'{quantity}: HVT {hvt:.6g} {unit}, expected {relation} SVT {svt:.6g} {unit}')
    if failures:
        raise ClaimMismatch('High-threshold inverter contradicts the guide: ' + ', '.join(failures))
    return results


def hvt_simulation(kit, commands):
    return f'example={shlex.quote(str(kit/HVT_EXAMPLE))}\n' + commands


def hvt_model_control(kit, work, prefix, deadline, simulation):
    work.mkdir()
    copied = work/'pdk'
    shutil.copytree(kit, copied, symlinks=True)
    library = copied/HVT_LIBRARIES/'zpdk45_hvt_x.lib'
    mutated, changes = re.subn(r'^(\+ vth0=)0\.4', r'\g<1>0.0', library.read_text(), flags=re.M)
    if changes != 1:
        raise AssertionError('Expected one nMOS threshold for the inverter claim control')
    # Replace the copy's directory entry even if the installed file was a symlink.
    library.unlink()
    library.write_text(mutated)
    out = work/HVT_OUTPUT
    out.mkdir(parents=True)
    shell_blocks([(HVT_SIMULATE, hvt_simulation(copied, simulation))], work, work/'logs',
                 prefix, deadline, phase=HVT_PHASE)
    try:
        verify_hvt_measurements(out)
    except ClaimMismatch as exc:
        return str(exc)
    raise AssertionError('The changed nMOS threshold passed the inverter guide claims')


def missing_hvt_library_control(source, kit, work, prefix, deadline, simulation):
    work.mkdir()
    library = kit/HVT_LIBRARIES/'zpdk45_hvt_x.lib'
    sim = shlex.quote(str(kit/HVT_EXAMPLE/'sim'))
    scripts = {HVT_SIMULATE: hvt_simulation(kit, simulation)}
    scripts.update((analysis, f'cd {sim}\nngspice -n -b {analysis}.cir\n')
                   for analysis in hvt_bench.ANALYSES)
    saved = library.rename(work/library.name)
    refusals = {}
    try:
        for label, script in scripts.items():
            try:
                shell_blocks([(label, script)], source, work/label, prefix, deadline, phase=HVT_PHASE)
            except CommandFailed as exc:
                if ((exc.block, exc.status) != (label, 1)
                        or not re.search(rf'^Error: Could not find library file .*{re.escape(library.name)}$',
                                         exc.output, re.M)):
                    raise
                refusals[label] = f'ngspice reported the missing installed {library.name} (exit 1)'
            else:
                raise AssertionError(f'{label}: simulation passed without its installed high-threshold library')
    finally:
        saved.rename(library)
    return refusals


def run_hvt_inverter_page(source, text, work, prefix, deadline):
    commands = pages.blocks(text, pages.HVT_INVERTER)
    logs = work/HVT_PHASE
    kit = source/'build/pdk'
    sim = kit/HVT_EXAMPLE/'sim'
    for analysis in hvt_bench.ANALYSES:
        verify_hvt_selectors(sim/f'{analysis}.cir', sim, kit)

    shell_blocks(commands, source, logs, prefix, deadline, phase=HVT_PHASE)
    out = source/HVT_OUTPUT
    for cell in ('INV_SVT', 'INV_HVT'):
        deck = out/f'{cell}.spice'
        verify_hvt_selectors(deck, source, kit)
        netlist = deck.read_text()
        reference = (kit/HVT_EXAMPLE/'netlist'/f'{cell.lower()}.cdl').read_text()
        verify_hvt_circuit(netlist, reference, cell, kit)
        if cell == 'INV_HVT':
            changed_body = hvt_body_control(netlist, reference, kit)
    measurements = verify_hvt_measurements(out)
    outputs = [out/f'inv_{kind}.{suffix}' for kind in ('svt', 'hvt') for suffix in ('lyrdb', 'lvsdb')]
    if any(not path.is_file() or not path.stat().st_size for path in outputs):
        raise AssertionError('Missing inverter layout report')
    layout_log = (logs/'hvt-inverter-layout.log').read_text()
    warnings = [line for line in layout_log.splitlines() if line.endswith(' (warning)')]
    if (len(re.findall(r'^DRC: 0 violations, [1-9]\d* warnings$', layout_log, re.M)) != 2
            or not warnings or any(not line.startswith('PRJ.DENSITY.') for line in warnings)
            or layout_log.count('LVS: match (connectivity and drawn device parameters)') != 2):
        raise AssertionError('Expected two clean inverter layouts with density warnings and matching LVS')

    simulation = dict(commands)[HVT_SIMULATE]
    return measurements, {
        'changed-hvt-body': changed_body,
        'changed-hvt-threshold': hvt_model_control(kit, work/'changed-hvt-threshold',
                                                   prefix, deadline, simulation),
        'missing-hvt-library': missing_hvt_library_control(source, kit, work/'missing-hvt-library',
                                                           prefix, deadline, simulation),
    }


def start_phase(phase):
    return time.monotonic() + PHASE_BUDGETS[phase]


def finish_phase(deadline, phase, phases):
    budget = PHASE_BUDGETS[phase]
    remaining = deadline - time.monotonic()
    phases[phase] = {'wall_seconds': round(budget - remaining, 3), 'budget_seconds': budget}


@contextmanager
def timed_phase(phase, phases):
    deadline = start_phase(phase)
    if phase_updates is not None:
        phase_updates.send(('start', phase, deadline, PHASE_BUDGETS[phase]))
    failed = False
    try:
        yield deadline
    except BaseException:
        failed = True
        raise
    finally:
        finish_phase(deadline, phase, phases)
        if failed:
            phases[phase]['failed'] = True
        if phase_updates is not None:
            phase_updates.send(('finish', phase, phases[phase]))


def guide_process(work, updates, reader):
    global phase_updates
    reader.close()
    phase_updates = updates
    enable_child_reaping()
    phases = {}
    try:
        result = run_pages(work, phases)
    except Exception as exc:
        updates.send(('error', isinstance(exc, AssertionError), str(exc), traceback.format_exc()))
    else:
        updates.send(('result', result))
    finally:
        updates.close()


def guide_failure(work, phases, message, *, assertion=True, detail=None):
    measurements = {'phases': phases}
    error = (CheckFailure([message], {}, {}, measurements=measurements)
             if assertion else RuntimeError(message))
    if detail is not None:
        error.add_note(detail)
    try:
        write_json(work/'measurements.json', measurements)
    except OSError as exc:
        error.add_note(f'Could not write guide phase timings: {exc}')
    raise error


def stop_guide_process(child, previous_children):
    if child.is_alive():
        stop_process_trees({child.pid})
        child.join(5)
    if child.is_alive():
        raise TimeoutError('Could not reap the stopped guide process')
    stop_adopted_children(previous_children)


def run(work):
    enable_child_reaping()
    phases = {}
    phase = None
    active = 'guide startup'
    previous_children = process_children(os.getpid())
    context = multiprocessing.get_context('fork')
    reader, updates = context.Pipe(duplex=False)
    child = context.Process(target=guide_process, args=(work, updates, reader))
    with reader, updates:
        child.start()
        updates.close()
        deadline = time.monotonic() + HANDOFF_SECONDS
        try:
            while reader.poll(max(0, deadline - time.monotonic())):
                try:
                    event, *data = reader.recv()
                except EOFError:
                    guide_failure(work, phases, f'Guide process exited during {phase or active}',
                                  assertion=False)
                match event:
                    case 'start':
                        phase, deadline, budget = data
                        active = 'Python setup'
                    case 'shell' | 'python':
                        active, = data
                    case 'finish':
                        finished, record = data
                        phases[finished] = record
                        phase, active = None, 'guide phase handoff'
                        deadline = time.monotonic() + HANDOFF_SECONDS
                    case 'error':
                        assertion, message, detail = data
                        guide_failure(work, phases, message, assertion=assertion, detail=detail)
                    case 'result':
                        result, = data
                        return result

            if phase is None:
                guide_failure(work, phases, f'Guide process hung during {active}')
            stop_guide_process(child, previous_children)
            if isinstance(active, Path):
                try:
                    active = active.read_text().strip() or 'shell setup'
                except FileNotFoundError:
                    active = 'shell setup'
            finish_phase(deadline, phase, phases)
            phases[phase].update(failed=True, current_block=active)
            guide_failure(work, phases, f'Guide phase {phase} hung after {budget:g} seconds in {active}')
        finally:
            child.join(0 if phase is not None else 1)
            if child.is_alive():
                stop_guide_process(child, previous_children)


def copy_checkout(destination):
    shutil.copytree(ROOT, destination, ignore=shutil.ignore_patterns(
        '.git', 'build', 'logs', 'reviews', '.venv', '__pycache__', '*.pyc'))


def example_route_commands(source):
    commands = []
    for example in ROUTED_EXAMPLES:
        readme = source/f'examples/digital/{example}/README.md'
        blocks = pages.SHELL.findall(readme.read_text())
        if not blocks:
            raise AssertionError(f'{example}: missing shell block for routing')
        commands.append((f'{example}-route', blocks[0]))
    return commands


def replay_example_routes(source, directory, prefix, deadline, kit):
    return replay_route_commands(example_route_commands(source), directory, prefix, deadline, kit)


def replay_route_commands(commands, directory, prefix, deadline, kit):
    # Run the printed shell blocks with small stand-ins for the three tools.
    # Keep this checkout empty so the blocks cannot use a kit at build/pdk.
    scratch = directory/'source'
    tools = scratch/'tools'
    tools.mkdir(parents=True)
    scripts = [f'tools/zpdk45_{tool}.py' for tool in ('flow', 'drc', 'lvs')]
    for script in scripts:
        (scratch/script).write_text(
            'import json\nimport sys\nprint("Guide argv", json.dumps(sys.argv))\n')
    logs = directory/'logs'
    shell_blocks(commands, scratch, logs, prefix, deadline, phase='relocated', kit=kit)
    for label, _ in commands:
        calls = [json.loads(line.removeprefix('Guide argv '))
                 for line in (logs/f'{label}.log').read_text().splitlines()
                 if line.startswith('Guide argv ')]
        if [call[0] for call in calls] != scripts:
            raise AssertionError(f'{label}: expected one route, DRC and LVS call in order')
        for arguments, option, path in ((calls[0][1:], '--pdk', kit),
                                        (calls[2][1:], '--netgen-setup', kit/NETGEN_SETUP)):
            values = []
            for argument, following in zip_longest(arguments, arguments[1:]):
                flag, equals, value = argument.partition('=')
                if flag == option:
                    values.append(value if equals else following)
            if values != [str(path)] or not path.exists():
                raise AssertionError(f'{label}: {option} must select {path}, got {values}')
    return [label for label, _ in commands]


def duplicate_divider_pdk_control(source, directory, prefix, deadline, kit):
    script = dict(example_route_commands(source))['divider-route']
    route, drc, rest = script.partition('\npython tools/zpdk45_drc.py ')
    if not drc:
        raise AssertionError('Expected a DRC command after the divider route')
    changed = route.rstrip() + ' --pdk=build/pdk' + drc + rest
    try:
        replay_route_commands([('divider-route', changed)], directory, prefix, deadline, kit)
    except AssertionError as exc:
        if str(exc) != f'divider-route: --pdk must select {kit}, got {[str(kit), "build/pdk"]}':
            raise
        return str(exc)
    raise AssertionError('Divider route accepted a second --pdk option')


TIMING_LABEL = 'counter-timing-libraries'
READLINE_NOTICE = 'Failed to load tclreadline.tcl'
TIMING_DIAGNOSTIC = re.compile(
    r'(?<![\w-])(?:warning|error|fatal|failed|failure)(?:[ \t]+\d+)?:'  # OpenSTA
    r'|\[(?:warning|error|fatal|failed|failure)(?:[ \t]+[^\]]+)?\]'  # OpenROAD
    r'|\bfailed to\b', re.I)


def trace_counter_timing(script, wrapper):
    # Observe the expanded Tcl arguments in both real tools without editing the page.
    wrapper.write_text('''\
proc guide_read_liberty {command operation} {
    puts "Guide read_liberty\t[join [lrange $command 1 end] "\t"]"
}
trace add execution read_liberty enter guide_read_liberty
source $::env(ZPDK45_GUIDE_TIMING_SCRIPT)
''')
    return (
        '''(
guide_timing() {
    local tool=$1
    shift
    printf 'Guide timing tool %s\\n' "$tool"
    ZPDK45_GUIDE_TIMING_SCRIPT="${!#}" command "$tool" "${@:1:$#-1}" '''
        + shlex.quote(str(wrapper)) + '''
}
sta() { guide_timing sta "$@"; }
openroad() { guide_timing openroad "$@"; }
''' + script + '\n)\n')


def digital_timing_variants(script, text, libdir):
    substitutions = pages.digital_timing_substitutions(text)
    libraries = read_libraries(libdir)
    condition_line = r'^set conditions \S+$'
    if (script.count('set corner tt\n') != 1
            or len(re.findall(condition_line, script, re.M)) != 1):
        raise AssertionError(f'{pages.DIGITAL_FLOW}: expected one typical corner and conditions assignment')

    variants = [('tt', script)]
    for kind, expected_corner in (('slow', 'ss'), ('fast', 'ff')):
        corner, conditions, stated_pair = substitutions[kind].groups()
        pair = f'{corner}_{conditions}'
        names = ({'default': f'zpdk45_v50_{pair}.lib'} if libraries.record['views'] == ['default']
                 else {mode: f'zpdk45_std__{pair}__{mode}.lib' for mode in ('min', 'max')})
        if any(libraries.files.get((corner, mode)) != name for mode, name in names.items()):
            raise AssertionError(f'{pages.DIGITAL_FLOW}: Liberty pair {pair} is not installed')
        if stated_pair != pair:
            raise AssertionError(f'{pages.DIGITAL_FLOW}: stated Liberty pair {stated_pair} differs from {pair}')
        if corner != expected_corner:
            raise AssertionError(f'{pages.DIGITAL_FLOW}: Liberty pair {pair} must select {expected_corner}')
        variant = script.replace('set corner tt\n', f'set corner {corner}\n')
        variant = re.sub(condition_line, f'set conditions {conditions}', variant, flags=re.M)
        variants.append((corner, variant))
    return variants


def timing_replays(commands, wrapper, digital_flow, libdir):
    replay = []
    for label, script in commands:
        if label == pages.DIGITAL_TIMING:
            for corner, variant in digital_timing_variants(script, digital_flow, libdir):
                replay.append((f'{label}-{corner}', trace_counter_timing(variant, wrapper)))
        elif label == TIMING_LABEL:
            replay.append((label, trace_counter_timing(script, wrapper)))
        else:
            replay.append((label, script))
    return replay


def verify_counter_timing(log, kit, *, corner=None):
    libraries = read_libraries(kit/LIBERTY_PATH)
    single = libraries.record['views'] == ['default']
    corners = CORNERS if corner is None else (corner,)
    names = sorted(path.stem for key in corners for path in libraries.timing(key))
    library_records = {f'Liberty library {name}' for name in names}
    read_prefix = 'Guide read_liberty\t'
    expected = Counter(('-corner', key, *(() if single else (f'-{mode}',)), str(libraries.path(key, mode)))
                       for key in corners for mode in (('max',) if single else ('min', 'max')))
    _, *tool_logs = re.split(r'^Guide timing tool (\S+)$', log, flags=re.M)
    if tool_logs[::2] != ['sta', 'openroad']:
        raise AssertionError('Expected one timing run each in OpenSTA and OpenROAD')
    for tool, output in zip(tool_logs[::2], tool_logs[1::2]):
        lines = output.splitlines()
        loaded = re.findall(r'^Liberty library (\S+)$', output, re.M)
        if sorted(loaded) != names:
            target = 'every Liberty file' if corner is None else f'the {corner} Liberty files'
            raise AssertionError(f'{tool} must load {target}')
        reads = Counter(tuple(line.split('\t')[1:]) for line in lines
                        if line.startswith(read_prefix))
        if reads != expected:
            files = [Counter(tuple(word for word in args if word not in ('-min', '-max'))
                             for args in found.elements()) for found in (reads, expected)]
            same_paths_and_corners = files[0] == files[1]
            reason = ('wrong Liberty min/max role' if same_paths_and_corners
                      else 'wrong Liberty corner, min/max mode or file')
            raise AssertionError(
                f'{tool}: {reason}: '
                f'missing {list((expected - reads).elements())}, '
                f'unexpected {list((reads - expected).elements())}')
        allow_readline = tool == 'sta'
        for line in lines:
            # Validated records can contain diagnostic words in their paths or names.
            if line.startswith(read_prefix) or line in library_records:
                continue
            if allow_readline and line == READLINE_NOTICE:
                allow_readline = False
            elif TIMING_DIAGNOSTIC.search(line):
                raise AssertionError(f'{tool}: {line}')
    return names


def verify_digital_timing(logs, kit):
    return {
        corner: verify_counter_timing(
            (logs/f'{pages.DIGITAL_TIMING}-{corner}.log').read_text(), kit, corner=corner)
        for corner in CORNERS
    }


def counter_timing_warning_control(log, kit):
    # OpenROAD prints this after get_lib_cells NO_SUCH_CELL, with exit status zero.
    warning = "[WARNING STA-0354] cell 'NO_SUCH_CELL' not found."
    changed = log.rstrip('\n') + f'\n{warning}\n'
    try:
        verify_counter_timing(changed, kit)
    except AssertionError as exc:
        if str(exc) != f'openroad: {warning}':
            raise
        return str(exc)
    raise AssertionError('Counter timing replay accepted an OpenROAD missing-cell warning')


def digital_path_controls(source, directory, prefix, deadline, kit, commands):
    results = {}
    for label, block, selection, replacement, status, diagnostic in (
        ('digital-missing-kit', 'digital-route', '--pdk "$PDK_ROOT/$PDK" ', '', 2,
         'Missing installed kit for --pdk; run make pdk or select an installed kit.'),
        ('digital-missing-cell-verilog', 'digital-simulation',
         rf'\"$PDK_ROOT/$PDK/{CELL_VERILOG}\"', f'build/pdk/{CELL_VERILOG}', 1,
         f"ERROR: File `build/pdk/{CELL_VERILOG}' not found or is a directory"),
    ):
        work = directory/label
        checkout = work/'source'
        script = commands[block]
        if script.count(selection) != 1:
            raise AssertionError(f'{block}: expected one kit path to change for the control')
        changed = script.replace(selection, replacement)
        if block == 'digital-route':
            copy_checkout(checkout)
        else:
            (checkout/COUNTER_OUT).mkdir(parents=True)
            shutil.copyfile(source/COUNTER_OUT/'synth.v', checkout/COUNTER_OUT/'synth.v')
        try:
            shell_blocks([(block, changed)], checkout, work/'logs', prefix, deadline,
                         phase='relocated', kit=kit)
        except CommandFailed as exc:
            if exc.block != block or exc.status != status or diagnostic not in exc.output.splitlines():
                raise
            results[label] = diagnostic
        else:
            raise AssertionError(f'{block} passed with the kit path missing')
    return results


def digital_timing_role_control(script, directory, prefix, deadline, kit):
    label = pages.DIGITAL_TIMING
    source = directory/'source'
    source.mkdir(parents=True)
    single = 'read_liberty -corner $corner $single'
    if script.count(single) != 1 or any(
            script.count(f'read_liberty -corner $corner -{role} ') != 1 for role in ('min', 'max')):
        raise AssertionError(f'{label}: expected one single read, one early read and one late read')
    if read_libraries(kit/LIBERTY_PATH).record['views'] == ['default']:
        # The one file must serve both roles: restrict it to early timing.
        changed = script.replace(single, 'read_liberty -corner $corner -min $single')
    else:
        changed = re.sub(r'(read_liberty -corner \$corner -)(min|max) ',
                         lambda match: match[1] + {'min': 'max', 'max': 'min'}[match[2]] + ' ', script)
    replay = trace_counter_timing(changed, directory/'trace-liberty.tcl')
    logs = directory/'logs'
    shell_blocks([(label, replay)], source, logs, prefix, deadline, phase='relocated', kit=kit)
    try:
        verify_counter_timing((logs/f'{label}.log').read_text(), kit, corner='tt')
    except AssertionError as exc:
        if not str(exc).startswith('sta: wrong Liberty min/max role:'):
            raise
        return 'Swapped early and late Liberty roles were rejected'
    raise AssertionError('Digital guide accepted swapped Liberty roles')


def digital_timing_conditions_control(text, wrapper, kit):
    slow = pages.digital_timing_substitutions(text)['slow']
    corner, conditions = slow['corner'], slow['conditions']
    start, stop = slow.span('conditions')
    typo = conditions[:-1] + 'X'
    changed = text[:start] + typo + text[stop:]
    commands = pages.blocks(changed, pages.DIGITAL_FLOW)
    try:
        timing_replays(commands, wrapper, changed, kit/LIBERTY_PATH)
    except AssertionError as exc:
        if str(exc) != f'{pages.DIGITAL_FLOW}: Liberty pair {corner}_{typo} is not installed':
            raise
        return str(exc)
    raise AssertionError('Digital guide accepted a mistyped Liberty condition')


def run_relocated_pages(default_source, directory, prefix, deadline, published):
    source = directory/'source'
    copy_checkout(source)
    kit = directory/'kits/renamed-kit'
    shutil.copytree(default_source/'build/pdk', kit)
    selected_pages = ('first-exercise.md', pages.DIGITAL_FLOW, pages.OWN_LAYOUT, pages.INVERTER_VARIATION,
                      pages.PAD_RING, pages.OWN_DESIGN)
    commands = [block for file in selected_pages for block in pages.blocks(published[file], file)]
    counter = (source/COUNTER_EXAMPLE).read_text()
    librelane = (source/LIBRELANE_GUIDE).read_text()
    commands.extend(pages.BLOCK.findall(counter))
    commands.extend(pages.BLOCK.findall(librelane))
    example_routes = replay_example_routes(source, directory/'example-routes', prefix, deadline, kit)
    duplicate_pdk = duplicate_divider_pdk_control(source, directory/'duplicate-divider-pdk',
                                                  prefix, deadline, kit)
    digital_flow = published[pages.DIGITAL_FLOW]
    replay = timing_replays(commands, directory/'trace-liberty.tcl', digital_flow, kit/LIBERTY_PATH)
    logs = directory/'logs'
    shell_blocks(replay, source, logs, prefix, deadline, phase='relocated', kit=kit)
    if (source/'build/pdk').exists():
        raise AssertionError('The relocated exercises recreated the kit at build/pdk')

    def log(label):
        return (logs/f'{label}.log').read_text()

    count = counter_samples(artifact(source, counter, 'build/counter4/count.vcd'))
    counter_lvs = read_netgen_report((source/'build/counter4/lvs.rpt').read_bytes(), 'counter4')
    if not counter_lvs['matches'] or 'LVS: match ' not in log('counter-route'):
        raise AssertionError('The relocated counter routed LVS did not match')
    timing_log = log(TIMING_LABEL)
    names = verify_counter_timing(timing_log, kit)
    missing_cell = counter_timing_warning_control(timing_log, kit)
    digital_simulation = verify_counter(source, digital_flow)
    digital_timing = verify_digital_timing(logs, kit)
    digital_commands = dict(commands)
    digital_controls = digital_path_controls(source, directory, prefix, deadline, kit, digital_commands)
    digital_controls['digital-swapped-liberty-roles'] = digital_timing_role_control(
        digital_commands[pages.DIGITAL_TIMING], directory/'digital-swapped-liberty-roles',
        prefix, deadline, kit)
    digital_controls['digital-mistyped-liberty-conditions'] = digital_timing_conditions_control(
        digital_flow, directory/'mistyped-liberty-conditions.tcl', kit)
    lane_out = source/'build/librelane-divider'
    lane_views = ('final/gds/divider.gds', 'final/cdl/routed.cdl')
    for view in lane_views:
        output = lane_out/view
        if not output.is_file() or not output.stat().st_size:
            raise AssertionError(f'LibreLane did not write {output.name}')

    variation = published[pages.INVERTER_VARIATION]
    ring = verify_pad_ring(source, published[pages.PAD_RING], logs, kit=kit)
    design = verify_own_design(source, published[pages.OWN_DESIGN], logs, kit=kit)
    missing = missing_io_cdl_control(kit, directory/'without-io-cdl', prefix, deadline,
                                     dict(commands)['pad-ring-lvs'])
    return {
        'blocks': [label for label, _ in commands] + example_routes,
        'id_vg': measure_id_vg(source, published['first-exercise.md'], log('id-vg'), kit=kit),
        'own_layout': verify_own_layout(source, published[pages.OWN_LAYOUT], logs, kit=kit),
        'inverter-corners': verify_inverter_corners(source, variation, log('inverter-corners'), kit=kit),
        'inverter-mismatch': verify_inverter_mismatch(source, variation, log('inverter-mismatch'), kit=kit),
        'pad_ring': ring,
        'own_design': design,
        'counter': {'clock_edges': len(count), 'final_count': count[-1], 'lvs': counter_lvs},
        'liberty_views': names,
        'digital_simulation': digital_simulation,
        'digital_timing': digital_timing,
        'librelane_divider': list(lane_views),
    }, {**digital_controls, 'duplicate-divider-pdk': duplicate_pdk, 'missing-io-cdl': missing,
        'counter-timing-missing-cell': missing_cell}


def run_pages(work, phases):
    with timed_phase('main', phases) as deadline:
        prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).absolute()
        directory = Path(tempfile.mkdtemp(prefix='run-', dir=work))
        source = directory/'source'
        copy_checkout(source)
        published = {file: (source/GUIDE.relative_to(ROOT)/file).read_text() for file in pages.PAGES}
        commands = [block for file, text in published.items()
                    if file not in (pages.OWN_DESIGN, pages.PAD_RING, pages.CONVERTER, pages.OWN_LAYOUT,
                                    pages.INVERTER_VARIATION, pages.HVT_INVERTER)
                    for block in pages.blocks(text, file)]
        log_dir = directory/'logs'
        store = os.environ.get('ZPDK45_CHECK_SECTION_STORE', directory/'sections')
        digital_flow = published[pages.DIGITAL_FLOW]
        # The install block copies this inventory into the kit before the timing runs.
        inventory = source/('liberty/v50' if release.kit_version() >= EULER_FIRST else 'liberty')
        replay = timing_replays(commands, directory/'trace-liberty.tcl', digital_flow, inventory)
        shell_blocks(replay, source, log_dir, prefix, deadline, section_store=store)
        logs = {label: (log_dir/(label+'.log')).read_text() for label, _ in replay}

        verify_install(source, published['install.md'])
        counter = verify_counter(source, digital_flow)
        first = published['first-exercise.md']
        analog_flow = published['analog-flow.md']
        # Run the very same extraction block with no store. Its newly solved
        # matrices witness the solve-count assertion even if the published flow
        # obtained every matrix from another check. The AC runs above used the
        # netlist from the published flow.
        netlist = source/'build/ota-flow/ota5t-extracted.spice'
        shared_netlist = netlist.read_bytes()
        shared_report = json.loads(logs['extraction'])
        netlist.unlink()
        replay = directory/'uncached'
        extraction = [(label, script) for label, script in commands if label == 'extraction']
        shell_blocks(extraction, source, replay, prefix, deadline)
        cold_log = (replay/'extraction.log').read_text()
        cold_report = json.loads(cold_log)
        if (netlist.read_bytes() != shared_netlist or
                any(cold_report[k] != shared_report[k] for k in ('refusals','distinct_sections','net_totals_F'))):
            raise AssertionError('The published extraction differs with a named section store')
        checked_logs = {**logs, 'extraction':cold_log}
        measurements = {
            'installation': 'built',
            'blocks': [label for label, _ in commands],
            'id_vg': measure_id_vg(source, first, logs['id-vg']),
            'ota': verify_flow(source, analog_flow, checked_logs),
            'counter': counter,
            'digital_timing': verify_digital_timing(log_dir, source/'build/pdk'),
            'shared_extraction': dict(identical_bytes=True, section_solves=shared_report['section_solves']),
            'controls': {
                **id_vg_controls(first, directory, source, prefix, deadline),
                'wrong-post-layout-unity-gain': extracted_frequency_control(analog_flow, directory, source, checked_logs),
                'counter-missing-slew': counter_limit_control(
                    source, digital_flow, directory/'counter-missing-slew', 'slew'),
                'counter-missing-capacitance': counter_limit_control(
                    source, digital_flow, directory/'counter-missing-capacitance', 'capacitance'),
            },
        }
    measurements['phases'] = phases

    with timed_phase('own_design', phases) as own_deadline:
        own_text = published[pages.OWN_DESIGN]
        own_commands = pages.blocks(own_text, pages.OWN_DESIGN)
        own_logs = directory/'own-design'
        shell_blocks(own_commands, source, own_logs, prefix, own_deadline, phase='own_design')
        own = verify_own_design(source, own_text, own_logs)
        measurements['controls']['missing-module'] = own.pop('refusal')
        measurements['own_design'] = own
        measurements['blocks'].extend(label for label, _ in own_commands)

    with timed_phase('pad_ring', phases) as ring_deadline:
        ring_text = published[pages.PAD_RING]
        ring_commands = pages.blocks(ring_text, pages.PAD_RING)
        ring_logs = directory/'pad-ring'
        shell_blocks(ring_commands, source, ring_logs, prefix, ring_deadline, phase='pad_ring')
        measurements['pad_ring'] = verify_pad_ring(source, ring_text, ring_logs)
        measurements['controls']['swapped-pad-rails'] = pad_ring_control(
            source, directory/'swapped-pad-rails', prefix, ring_deadline, ring_commands)
        measurements['blocks'].extend(label for label, _ in ring_commands)

    with timed_phase('converter', phases) as converter_deadline:
        converter_text = published[pages.CONVERTER]
        converter_commands = pages.blocks(converter_text, pages.CONVERTER)
        converter_logs = directory/'converter'
        shell_blocks(converter_commands, source, converter_logs, prefix, converter_deadline,
                     phase='converter')
        converter_log = (converter_logs/'converter.log').read_text()
        conversion = measurements['converter'] = verify_converter(source, converter_text, converter_log)
        measurements['controls']['wrong-converter-code'] = converter_code_control(
            source, converter_text, converter_log, directory, conversion['code'])
        measurements['controls']['wrong-converter-done-edge'] = converter_done_edge_control(
            source, converter_text, converter_log, directory, conversion['done_edge'])
        measurements['blocks'].extend(label for label, _ in converter_commands)

    with timed_phase('own_layout', phases) as layout_deadline:
        layout_text = published[pages.OWN_LAYOUT]
        layout_commands = pages.blocks(layout_text, pages.OWN_LAYOUT)
        layout_logs = directory/'own-layout'
        shell_blocks(layout_commands, source, layout_logs, prefix, layout_deadline, phase='own_layout')
        measurements['own_layout'] = verify_own_layout(source, layout_text, layout_logs)
        measurements['controls']['swapped-inverter-labels'] = own_layout_label_control(
            source, directory/'swapped-inverter-labels', prefix, layout_deadline, layout_commands, layout_text)
        measurements['blocks'].extend(label for label, _ in layout_commands)

    variation = published[pages.INVERTER_VARIATION]
    variation_checks = {
        'inverter-corners': (verify_inverter_corners, pages.inverter_corner_row('tt'),
                             'Inverter tt at -40 °C (mV):'),
        'inverter-mismatch': (verify_inverter_mismatch, pages.INVERTER_MISMATCH_ROW,
                              'Inverter mismatch mean (mV):'),
    }
    for phase, script in pages.blocks(variation, pages.INVERTER_VARIATION):
        with timed_phase(phase, phases) as deadline:
            logs = directory/phase
            shell_blocks([(phase, script)], source, logs, prefix, deadline, phase=phase)
            log = (logs/f'{phase}.log').read_text()
            verify, row, label = variation_checks[phase]
            measurements[phase] = verify(source, variation, log)
            measurements['controls'][f'wrong-{phase}-result'] = inverter_claim_control(
                verify, source, variation, log, row, label)
            measurements['blocks'].append(phase)

    with timed_phase(HVT_PHASE, phases) as deadline:
        measurements[HVT_PHASE], controls = run_hvt_inverter_page(
            source, published[pages.HVT_INVERTER], directory, prefix, deadline)
        measurements['controls'].update(controls)
        measurements['blocks'].extend(pages.PAGES[pages.HVT_INVERTER])

    with timed_phase('relocated', phases) as deadline:
        relocated, controls = run_relocated_pages(source, directory/'relocated', prefix, deadline, published)
        measurements['relocated'] = relocated
        measurements['controls'].update(controls)

    write_json(work/'measurements.json', measurements)
    return {'counts': {'blocks': len(measurements['blocks']) + len(relocated['blocks']),
                       'negative_controls': len(measurements['controls'])},
            'tool_versions': {'python': sys.version.split()[0]},
            'measurements': {'phases': phases}}


if __name__ == '__main__':
    raise SystemExit(main('guide', run))
