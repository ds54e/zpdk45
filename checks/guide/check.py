#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the ZPDK45 guide in a clean checkout and verify its published results."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, job_budget, main, write_json
from checks.digital.simulation import rising_samples
from checks.examples import waveforms
from checks.guide import pages
from examples.analog.schematic import selectors
from generators.digital.flow.validate import timing, timing_met
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.liberty.config import CORNERS
from generators.io.cells import SPECS as IO_CELLS
from generators.io.frame import RAIL_METAL
from generators.pcells.tapvia import Inputs
from tools.zpdk45_lvs import read_netgen_report

GUIDE = ROOT/'docs/guide'
ID_VG_DECK = Path('examples/first-exercise/id-vg.cir')
COUNTER_OUT = Path('build/counter-sim')
PHASE_BUDGETS = {
    # Keep the pages in one shell so they share the installation exports.
    # With two processes the main phase took 120.866 s, including the uncached
    # extraction replay. Round 1.5 times that time up for shared-machine load.
    'main': 190,
    'own_design': 120,
    'pad_ring': 30,
    'converter': 30,
    # The layout phase took 19.173 s with two processes, including the LVS control.
    'own_layout': 35,
}


class CommandFailed(AssertionError):
    def __init__(self, block, status, output):
        super().__init__(f'{block}: shell commands exited with status {status}\n{output}')
        self.block, self.status, self.output = block, status, output


class ClaimMismatch(AssertionError):
    """A measurement disagrees with the value in the published page."""


def shell_blocks(blocks, source, logs, prefix, deadline, section_store=None, *, phase='main'):
    logs.mkdir()
    home = logs/'home'
    home.mkdir()
    tmp = logs/'tmp'
    tmp.mkdir()
    shell = []
    for label, commands in blocks:
        script = logs/(label+'.sh')
        script.write_text(commands, encoding='utf-8')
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
    if section_store is not None:
        env['ZPDK45_PEX_SECTION_STORE'] = str(section_store)
    with subprocess.Popen(['bash', '--noprofile', '--norc', '-euo', 'pipefail',
                           '-c', '\n'.join(shell)], cwd=source, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=max(0, deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, _ = process.communicate()
            label = stdout.splitlines()[-1] if stdout else 'shell setup'
            raise AssertionError(
                f'Guide phase {phase} exceeded {PHASE_BUDGETS[phase]} seconds in {label}') from None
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


def measure_id_vg(root, text, log):
    data = artifact(root, text, 'build/first-exercise/id-vg.dat')
    plot = artifact(root, text, 'build/first-exercise/id-vg.ps')
    deck_dir = (root/'build/pdk'/ID_VG_DECK).parent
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


def verify_counter(root, text):
    out = COUNTER_OUT
    count = artifact(root, text, f'{out}/count.vcd')
    samples = [int(q, 2) for (q,) in rising_samples(count, 'clk', ('q',))]
    assert samples == [cycle % 16 for cycle in range(1, 21)], 'Guide counter waveform differs'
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


def counter_slew_control(source, text, work):
    original = source/COUNTER_OUT
    output = work/COUNTER_OUT
    output.mkdir(parents=True)
    unchanged = ('count.vcd', 'merged.gds', 'flow.json',
                 *(f'timing-{corner}.log' for corner in CORNERS if corner != 'tt'))
    for name in unchanged:
        (output/name).symlink_to(original/name)

    report = 'timing-tt.log'
    changed, count = re.subn(r'(^LIMIT_SLEW_BEGIN\n).*?(^LIMIT_SLEW_END$)', r'\1\2',
                             (original/report).read_text(), flags=re.M | re.S)
    if count != 1:
        raise AssertionError('Expected one slew section for the counter control')
    (output/report).write_text(changed)
    try:
        verify_counter(work, text)
    except AssertionError as exc:
        if str(exc) != f'{report}: missing measured slew or capacitance':
            raise
        return str(exc)
    raise AssertionError('Counter timing report passed without slew rows')


def verify_own_design(root, text, logs):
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
    placement = (out/'placement.log').read_text()
    failures = re.findall(r'^Total Placement Failures:\s+(\d+)$', placement, re.M)
    if ('`Total Placement Failures: 0`' not in text
            or not failures or any(count != '0' for count in failures)):
        raise AssertionError('Shift register: expected zero placement failures')
    artifact(out, text, 'antennas.rpt', allow_empty=True)
    routing = artifact(out, text, 'detailed-route.log').read_text()
    for marker in ('ROUTE_DRVS', 'ROUTED_ANTENNA_VIOLATIONS'):
        if re.findall(rf'^{marker} (\d+)$', routing, re.M) != ['0']:
            raise AssertionError(f'Shift register: expected {marker} 0')

    reports = {}
    libraries = read_libraries(root/'build/pdk'/LIBERTY_PATH)
    for corner in CORNERS:
        report = artifact(out, text, f'timing-{corner}.log')
        values = timing(report.read_text())
        if (values['max_slew_ps'] is None or values['max_capacitance_ff'] is None
                or not timing_met(values)):
            raise AssertionError(f'{report.name}: missing or failing shift register timing results {values}')
        early, late = libraries.timing(corner)
        script = report.with_suffix('.tcl').read_text().splitlines()
        if 'read_spef {nominal.spef}' not in script:
            raise AssertionError(f'{report.name}: nominal SPEF not loaded')
        for mode, path in (('min', early), ('max', late)):
            if f'`{path.name}`' not in text or f'read_liberty -{mode} {{{path}}}' not in script:
                raise AssertionError(f'{report.name}: wrong or undocumented {mode} library')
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


def verify_pad_ring(source, text, logs):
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
    spec = Inputs(source).layers[RAIL_METAL]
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
    return {'lef_cells': len(names), 'closed_rails': len(rings),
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


def verify_converter(source, text, log):
    code = int(pages.one(pages.CONVERTER_CODE, log))
    stated = int(pages.one(pages.CONVERTER_CODE, text))
    if code != stated:
        raise ClaimMismatch(f'Converter printed code {code}, guide states {stated}')
    edge = int(pages.one(r'^Done edge: ([0-9]+)$', log))
    stated_edge = int(pages.one(r'^Done edge: ([0-9]+)$', text))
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


OWN_LAYOUT_OUT = 'build/own-layout'


def verify_own_layout(source, text, logs):
    def read(name):
        return (logs/(name+'.log')).read_text()

    out = OWN_LAYOUT_OUT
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


def start_phase(phase):
    return time.monotonic() + PHASE_BUDGETS[phase]


def finish_phase(deadline, phase, phases, *, enforce_budget=True):
    budget = PHASE_BUDGETS[phase]
    remaining = deadline - time.monotonic()
    phases[phase] = {'wall_seconds': round(budget - remaining, 3), 'budget_seconds': budget}
    if enforce_budget and remaining < 0:
        raise AssertionError(f'Guide phase {phase} exceeded {budget} seconds')


@contextmanager
def timed_phase(phase, phases):
    deadline = start_phase(phase)
    try:
        yield deadline
        finish_phase(deadline, phase, phases)
    except Exception:
        # An overrun from finish_phase already has a timing record.
        if phase not in phases:
            finish_phase(deadline, phase, phases, enforce_budget=False)
        phases[phase]['failed'] = True
        raise


def run(work):
    phases = {}
    try:
        return run_pages(work, phases)
    except Exception as exc:
        measurements = {'phases': phases}
        try:
            write_json(work/'measurements.json', measurements)
        except OSError as error:
            exc.add_note(f'Could not write guide phase timings: {error}')
        if isinstance(exc, AssertionError):
            raise CheckFailure([str(exc)], {}, {}, measurements=measurements) from exc
        raise


def run_pages(work, phases):
    with timed_phase('main', phases) as deadline:
        prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).absolute()
        directory = Path(tempfile.mkdtemp(prefix='run-', dir=work))
        source = directory/'source'
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
            '.git', 'build', 'logs', 'reviews', '.venv', '__pycache__', '*.pyc'))
        published = {file: (source/GUIDE.relative_to(ROOT)/file).read_text() for file in pages.PAGES}
        commands = [block for file, text in published.items()
                    if file not in (pages.OWN_DESIGN, pages.PAD_RING, pages.CONVERTER, pages.OWN_LAYOUT)
                    for block in pages.blocks(text, file)]
        log_dir = directory/'logs'
        store = os.environ.get('ZPDK45_CHECK_SECTION_STORE', directory/'sections')
        shell_blocks(commands, source, log_dir, prefix, deadline, section_store=store)
        logs = {label: (log_dir/(label+'.log')).read_text() for label, _ in commands}

        verify_install(source, published['install.md'])
        digital_flow = published['digital-flow.md']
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
            'shared_extraction': dict(identical_bytes=True, section_solves=shared_report['section_solves']),
            'controls': {
                **id_vg_controls(first, directory, source, prefix, deadline),
                'wrong-post-layout-unity-gain': extracted_frequency_control(analog_flow, directory, source, checked_logs),
                'counter-missing-slew': counter_slew_control(source, digital_flow, directory/'counter-missing-slew'),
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

    write_json(work/'measurements.json', measurements)
    return {'counts': {'blocks': len(measurements['blocks']), 'negative_controls': len(measurements['controls'])},
            'tool_versions': {'python': sys.version.split()[0]},
            'measurements': {'phases': phases}}


if __name__ == '__main__':
    raise SystemExit(main('guide', run))
