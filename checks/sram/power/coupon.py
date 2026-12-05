# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the separate SRAM power view with the pinned tools."""
import argparse
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
from math import isclose
from os.path import relpath
from pathlib import Path
import re
from statistics import mean
import subprocess
from tempfile import mkdtemp

from env.python_requirement import require_python
require_python()

from checks.common import ROOT, command, write_json
from checks.mixed.check import ngspice_version
from checks.sram.power import routed
from env.lock import load_lock
from generators.digital.flow import scripts
from generators.digital.liberty.config import CORNERS, FINAL_CELLS, corner_conditions
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import build as build_cell
from generators.digital.stdcells.lef import generate as cell_lef
from generators.digital.techlef.generate import generate as technology_lef
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.lef import generate as macro_lef
from generators.sram.timing.liberty import library_name, read_library
from generators.sram.timing.power import ClockPower, Counts, EdgeEnergy, Energy, MODE_LEVELS
from generators.sram.timing.power import emit_power_view, power_filename, read_power_view
from generators.sram.timing.power import FIT_FLOOR_FJ, FIT_FRACTION, fit_limit_fj, leakage_fj, switching_fj
from generators.sram.timing.power import STANDBY_PERIODS
from generators.sram.timing.stimulus import ports_by_role
from generators.sram.timing.view_guard import POWER_ATTRIBUTE, POWER_MARKER, POWER_NAME_SUFFIX, REFUSAL, tcl_check


TOOLS = ('sta', 'openroad')
COMPONENTS = ('internal', 'switching', 'leakage')
FIXTURE_LEAKAGE_UW = .875
NATIVE_REL_TOLERANCE = 5e-6  # Floating-point precision of the pinned power report.
BUFFER = 'BUF_X1'


@dataclass(frozen=True)
class Activity:
    mode: str
    elapsed_ps: float
    slew_ps: float
    clock: Counts
    loads_ff: tuple[float, ...]
    output: tuple[Counts, ...]
    inputs: dict[str, tuple[Counts, float]] = field(default_factory=dict)
    data_slew_ps: float = 20.

    def switching(self, voltage):
        return switching_fj(self.loads_ff, self.output, voltage)

    def density(self, count):
        return (count.rise + count.fall) / (self.elapsed_ps / 1000)


CONTROL_READ = Activity('read', 8000., 30., Counts(4, 4), (4., 2.), (Counts(2, 2), Counts(1, 1)))


def _timing_path(contract, corner):
    return ROOT / 'sram/liberty' / (library_name(contract, corner, 'max') + '.lib')


def _power_view(contract, corner, table, leakage):
    return emit_power_view(_timing_path(contract, corner).read_bytes(), corner, table, leakage, contract=contract)


def _top(contract, *, buffered=False):
    ports = [port for port in contract.data['ports_in_order'] if port['direction'] != 'inout']
    declarations = []
    for port in ports:
        bounds = '[%d:%d] ' % tuple(port['range']) if 'range' in port else ''
        declarations.append(f'{port["direction"]} {bounds}{port["name"]}')
    output = ports_by_role(contract)['read_data']
    name = output['name']
    signals = {port['name']: port['name'] for port in ports}
    body = []
    if buffered:
        signals[name] = 'macro_data'
        body.append('  wire [%d:%d] macro_data;' % tuple(output['range']))
        for index, pin in enumerate(contract.port_bits[name]):
            bit = pin.removeprefix(name)
            body.append(f'  {BUFFER} sink{index}(.A(macro_data{bit}), .Y({pin}));')
    bindings = [f'.{port}({signal})' for port, signal in signals.items()]
    body.insert(int(buffered), f'  {contract.data["master"]} mem({", ".join(bindings)});')
    return (f'module coupon({", ".join(declarations)});\n'
            + '\n'.join(body) + '\nendmodule\n')


class Consumer:
    def __init__(self, work, contract):
        self.work = work
        self.contract = contract
        role = ports_by_role(contract)
        self.clock, self.cs, self.we = (role[key]['name'] for key in ('clock', 'select', 'write_enable'))
        self.outputs = contract.port_bits[role['read_data']['name']]
        self.inputs = (*contract.port_bits[role['word_address']['name']],
                       *contract.port_bits[role['write_data']['name']])
        (work / 'coupon.v').write_text(_top(contract), encoding='ascii')
        (work / 'tech.lef').write_text(technology_lef(), encoding='ascii')
        layout = work / 'coupon.gds'
        Core().write_gds(layout)
        (work / 'macro.lef').write_text(macro_lef(layout, outline_layer=OUTLINE_LAYER), encoding='ascii')

    def prepare_buffered(self, corner):
        (self.work / 'buffered.v').write_text(_top(self.contract, buffered=True), encoding='ascii')
        (self.work / 'standard.lef').write_text(cell_lef(tuple(build_cell(name) for name in FINAL_CELLS)),
                                               encoding='ascii')
        corner = corner_conditions(corner)[2]
        self.standard_library = ROOT / 'liberty' / f'zpdk45_std__{corner}__max.lib'
        standard = parse(self.standard_library.read_text(encoding='ascii'))
        buffer, = (cell for cell in standard.children('cell') if cell.args == (BUFFER,))
        in_pin, = (pin for pin in buffer.children('pin') if pin.args == ('A',))
        self.buffer_input_ff = 1000 * float(in_pin.attrs['rise_capacitance'])

    def report(self, tool, label, library, activity, *, corner='tt', clock_scale=1., switching_only=None,
               buffered=False, output_activity='pins', without_state=False):
        timing = _timing_path(self.contract, corner).read_bytes()
        read_power_view(library, timing, corner, contract=self.contract)
        if without_state:
            library, count = re.subn(r'(?m)^    ff \(IQ, IQN\) \{\n[^}]*^    \}\n', '', library)
            library, functions = re.subn(r'(?m)^ +function : "IQ";\n', '', library)
            if count != 1 or functions != len(self.outputs):
                raise ValueError('Expected one state group and a state function on each DOUT bit')
        folder = self.work / tool / label
        folder.mkdir(parents=True)
        power_file = power_filename(self.contract, corner)
        (folder / power_file).write_text(library, encoding='ascii')
        rows = []
        if tool == 'openroad':
            rows.extend(('read_lef ../../tech.lef', 'read_lef ../../macro.lef'))
            if buffered:
                rows.append('read_lef ../../standard.lef')
        if buffered:
            rows.append(f'read_liberty {{{relpath(self.standard_library, folder)}}}')
        netlist = 'buffered.v' if buffered else 'coupon.v'
        rows.extend((f'read_liberty {{{power_file}}}', f'read_verilog ../../{netlist}', 'link_design coupon',
                     f'set_input_transition {activity.slew_ps / 1000:g} [get_ports {self.clock}]'))
        clock_constrained = buffered or output_activity == 'vcd'
        if clock_constrained:
            rows.extend((
                f'create_clock -name sample -period {activity.elapsed_ps / activity.clock.rise / 1000:g} '
                f'[get_ports {self.clock}]',
                f'set_clock_transition {activity.slew_ps / 1000:g} [get_clocks sample]',
            ))
        if output_activity == 'vcd':
            rows.append('read_vcd -scope coupon ../../activity.vcd')
        for pin, duty in zip((self.cs, self.we), MODE_LEVELS[activity.mode], strict=True):
            rows.append(f'set_power_activity -input_ports [get_ports {pin}] -density 0 -duty {duty}')
        if not clock_constrained:
            rows.append(f'set_power_activity -input_ports [get_ports {self.clock}] '
                        f'-density {activity.density(activity.clock) * clock_scale:.15g} '
                        f'-duty {0.5 if activity.clock.rise else 0:g}')
        for pin in self.inputs:
            count, duty = activity.inputs.get(pin, (Counts(0, 0), 0.))
            rows.append(f'set_input_transition {activity.data_slew_ps / 1000:g} [get_ports {{{pin}}}]')
            rows.append(f'set_power_activity -input_ports [get_ports {{{pin}}}] '
                        f'-density {activity.density(count):.15g} -duty {duty:.12g}')
        for index, (pin, load, count) in enumerate(zip(self.outputs, activity.loads_ff, activity.output, strict=True)):
            if switching_only is None and output_activity == 'pins':
                rows.append(f'set_power_activity -pins {{mem/{pin}}} -density {activity.density(count):.15g} '
                            f'-duty {0.5 if count.rise else 0:g}')
            elif switching_only is not None and switching_only != index:
                load = 0.
            rows.append(f'set_load {load / 1000:.15g} [get_ports {{{pin}}}]')
        if switching_only is not None:
            density = activity.density(activity.output[switching_only])
            rows.append(f'set_power_activity -global -density {density:.15g} -duty 0.5')
        instances = ['mem', *(f'sink{i}' for i in range(len(self.outputs)) if buffered)]
        rows += ['report_units', 'report_activity_annotation -report_annotated',
                 f'report_power -instances [get_cells {{{" ".join(instances)}}}] -digits 9 -format json > power.json']
        script = '\n'.join(rows) + '\n'
        (folder / 'coupon.tcl').write_text(script, encoding='ascii')
        argv = [executable(tool), '-no_splash', '-threads', '1', '-exit']
        legacy_diagnostic = None
        if output_activity == 'vcd':
            legacy = script.replace('read_vcd -scope coupon', 'read_power_activities -scope coupon -vcd', 1)
            (folder / 'legacy-vcd.tcl').write_text(legacy, encoding='ascii')
            legacy_log = folder / 'legacy-vcd.log'
            try:
                command([*argv, 'legacy-vcd.tcl'], legacy_log, cwd=folder, timeout=30)
            except RuntimeError:
                diagnostic = 'Wrong number of arguments :sta::read_vcd_file filename scope mode_name  argument 3'
                legacy_text = legacy_log.read_text()
                if 'read_power_activities is deprecated' not in legacy_text or diagnostic not in legacy_text:
                    raise
                legacy_diagnostic = diagnostic
        result = command([*argv, 'coupon.tcl'],
                         folder / 'consumer.log', cwd=folder, timeout=30)
        log = result.stdout + result.stderr
        if (re.search(r'(?im)^\s*(?:\[?(?:error|warning)\b)', log) or
                not all(re.search(rf'(?im)^\s*{name} {unit}\s*$', log)
                        for name, unit in (('time', '1ns'), ('capacitance', '1pF'), ('voltage', '1v')))):
            raise ValueError(f'{tool} {label}: unexpected diagnostics or units')
        annotated = {pin: origin for origin, pin in re.findall(r'(?m)^\s*(user|vcd) (\S+)\s*$', log)}
        expected_origin = {'pins': 'user', 'vcd': 'vcd', 'none': None}[output_activity]
        if switching_only is None and any(annotated.get(f'mem/{pin}') != expected_origin for pin in self.outputs):
            raise ValueError(f'{tool} {label}: missing DOUT activity annotations')
        if buffered and any(pin.startswith('sink') for pin in annotated):
            raise ValueError(f'{tool} {label}: downstream pins must receive propagated activity')
        power_rows = json.loads((folder / 'power.json').read_bytes())
        if (len(power_rows) != len(instances) or {row['name'] for row in power_rows} != set(instances) or
                any(set(row) != {'name', *COMPONENTS, 'total'} for row in power_rows)):
            raise ValueError(f'{tool} {label}: expected complete per-instance power rows')
        power = {row['name']: {name: row[name] for name in (*COMPONENTS, 'total')} for row in power_rows}
        watts = power.pop('mem')
        # W * ps * (10^-12 s/ps) * (10^15 fJ/J).
        energy = {name: value * activity.elapsed_ps * 1000 for name, value in watts.items()}
        if not _near(energy['total'], sum(energy[key] for key in COMPONENTS)):
            raise ValueError(f'{tool} {label}: power columns do not sum to total')
        report = dict(activity=asdict(activity), watts=watts, energy_fj=energy,
                      output_annotations={pin: annotated.get(f'mem/{pin}') for pin in self.outputs})
        if buffered:
            report['downstream_watts'] = power
        if output_activity == 'vcd':
            report['vcd_command'] = 'read_vcd -scope coupon'
            report['read_power_activities_error'] = legacy_diagnostic
        return report


def _near(actual, expected):
    return isclose(actual, expected, rel_tol=NATIVE_REL_TOLERANCE, abs_tol=1e-10)


def _compare(errors, label, result, expected):
    differences = []
    for name, value in expected.components().items():
        actual = result['energy_fj'][name]
        if not _near(actual, value):
            differences.append(name)
            errors.append(f'{label} {name}: expected {value:.9g} fJ, reported {actual:.9g} fJ')
    return differences


def _refused(contract, text, diagnostic):
    try:
        read_power_view(text, _timing_path(contract, 'tt').read_bytes(), 'tt', contract=contract)
    except ValueError as exc:
        if diagnostic in str(exc):
            return str(exc)
        raise
    raise AssertionError(f'Semantic control accepted: {diagnostic}')


def _write_activity_vcd(consumer, activity):
    # Dump the macro output in its instance scope. Leave the sink pins and
    # top-level outputs out of the dump so any sink activity is propagated.
    output = ports_by_role(consumer.contract)['read_data']
    msb, lsb = output['range']
    rows = ['$timescale 1ps $end', '$scope module coupon $end',
            f'$var wire 1 s {consumer.cs} $end',
            f'$var wire 1 w {consumer.we} $end', '$scope module mem $end',
            f'$var wire 2 q {output["name"]} [{msb}:{lsb}] $end',
            '$upscope $end', '$upscope $end', '$enddefinitions $end',
            '#0', '$dumpvars', '1s', '0w', 'b00 q', '$end']
    assert activity.elapsed_ps == 8000 and activity.clock == Counts(4, 4)
    assert activity.output == (Counts(2, 2), Counts(1, 1))
    for i, bits in enumerate(('11', '01', '10', '00')):
        start = i * 2000
        rows.extend((f'#{start + 700}', f'b{bits} q'))
    rows.append('#8000')
    (consumer.work / 'activity.vcd').write_text('\n'.join(rows) + '\n', encoding='ascii')


def _flow_refusals(consumer, library, corner):
    contract, work = consumer.contract, consumer.work
    timing = _timing_path(contract, corner)
    original = work / power_filename(contract, corner)
    renamed = work / timing.name
    original.write_text(library, encoding='ascii')
    marker_only = work / 'marker-only.lib'
    stub_only = work / 'stub-only.lib'
    latch_only = work / 'latch-only.lib'
    marker_only.write_text(re.sub(r'(?m)^    ff \(IQ, IQN\) \{\n[^}]*^    \}\n', '', library),
                           encoding='ascii')
    unmarked = '\n'.join(line for line in library.splitlines()
                         if POWER_MARKER not in line and POWER_ATTRIBUTE not in line)
    unmarked = re.sub(r'\bIQ(N?)\b', r'state\1', unmarked.replace(POWER_NAME_SUFFIX, '')) + '\n'
    stub_only.write_text(unmarked, encoding='ascii')
    latch_only.write_text(unmarked
                          .replace('ff (state, stateN)', 'latch ("state", /* complement */ "stateN")')
                          .replace('clocked_on :', 'enable :')
                          .replace('next_state : "state";', 'data_in : state;'), encoding='ascii')

    source = work / 'synthesis.v'
    source.write_text('module synthesis(input a, b, output y); assign y = a & b; endmodule\n',
                      encoding='ascii')

    def synthesize(path, label):
        script = scripts.synthesis('synthesis', [source], path)
        script_path = work / f'{label}.ys'
        script_path.write_text(script, encoding='ascii')
        command([executable('yosys'), '-Q', '-s', script_path],
                work / f'{label}.log', cwd=work, timeout=30)

    # Run the same Tcl refusal that the installed SRAM timing loader executes
    # on relocated files. A successful timing-library load is the positive control.
    def check_loaders(view, path):
        shipped = sorted((*ROOT.glob('liberty/*.lib'), *ROOT.glob('sram/liberty/*.lib')))
        tcl = work / f'loader-{view}.tcl'
        tcl.write_text('\n'.join([
            'proc guard {path} {', *tcl_check(), '}',
            *(f'guard {scripts.quote(lib)}' for lib in shipped if view == 'timing'),
            f'set path {scripts.quote(path)}',
            'if {[catch {guard $path} message]} { puts stderr $message; exit 19 }',
            'read_liberty $path', 'puts TIMING_LIBERTY_LOADED', '',
        ]), encoding='ascii')
        diagnostics = {}
        for tool in TOOLS:
            result = subprocess.run([executable(tool), '-no_splash', '-threads', '1', '-exit', tcl],
                                    cwd=work, capture_output=True, text=True, timeout=30, check=False)
            log = result.stdout + '\n' + result.stderr
            (work / f'{tool}-loader-{view}.log').write_text(log)
            if view == 'timing':
                if result.returncode or 'TIMING_LIBERTY_LOADED' not in log:
                    raise AssertionError(f'{tool}: timing Liberty positive control failed')
            elif result.returncode != 19 or REFUSAL not in log or 'TIMING_LIBERTY_LOADED' in log:
                raise AssertionError(f'{tool}: {view} power-only timing control did not refuse before loading')
            else:
                diagnostics[f'{tool} installed-loader guard'] = REFUSAL
        return diagnostics

    synthesize(consumer.standard_library, 'synthesis-positive')
    if not (work / 'synth.v').is_file():
        raise AssertionError('Yosys synthesis positive control did not produce a netlist')
    check_loaders('timing', timing)
    controls = {}
    for view, path in (('original', original), ('renamed', renamed), ('marker-only', marker_only),
                       ('stub-only', stub_only), ('latch-only', latch_only)):
        try:
            if view == 'renamed':
                renamed.write_bytes(original.read_bytes())
            diagnostics = {}
            for flow, enter in (
                    ('timing reader', lambda: read_library(path.read_text(encoding='ascii'), corner, 'max',
                                                           contract=contract, measured=True)),
                    ('OpenSTA/OpenROAD timing', lambda: scripts.read_liberty(path)),
                    ('Yosys synthesis', lambda: synthesize(path, f'synthesis-{view}'))):
                try:
                    enter()
                except ValueError as exc:
                    if REFUSAL not in str(exc):
                        raise
                    diagnostics[flow] = str(exc)
                else:
                    raise AssertionError(f'{view}: {flow} accepted a power-only Liberty file')
            controls[view] = dict(diagnostics, **check_loaders(view, path))
        finally:
            if view == 'renamed':
                renamed.unlink(missing_ok=True)
    return controls


def output_state_comparison(consumer, library, corner, read, internal_fj, leakage_uw, errors):
    consumer.prepare_buffered(corner)
    _write_activity_vcd(consumer, read)
    voltage = corner_conditions(corner)[0]
    expected = Energy(internal_fj, read.switching(voltage), leakage_fj(leakage_uw, read.elapsed_ps))
    results = {}
    for tool in TOOLS:
        diagnostics = []
        annotated = consumer.report(tool, 'state-explicit', library, read, corner=corner)
        _compare(diagnostics, f'{tool} state-explicit', annotated, expected)
        unannotated = consumer.report(tool, 'state-unannotated', library, read, corner=corner,
                                      output_activity='none')
        _compare(diagnostics, f'{tool} state-unannotated', unannotated, replace(expected, switching_fj=0.))
        buffered = {}
        for model in ('without-state', 'state'):
            for source in ('pins', 'vcd'):
                label = f'buffered-{model}-{source}'
                buffered[label] = consumer.report(tool, label, library, read, corner=corner, buffered=True,
                                                  output_activity=source, without_state=model == 'without-state')
        for key, report in buffered.items():
            if key.startswith('buffered-without-state'):
                if not _near(report['watts']['switching'], 0.) or any(
                        not _near(power['internal'] + power['switching'], 0.)
                        for power in report['downstream_watts'].values()):
                    diagnostics.append(f'{tool} {key}: expected zero DOUT and buffer dynamic power')
            else:
                expected_macro = switching_fj((consumer.buffer_input_ff,) * len(read.output), read.output,
                                              voltage)
                if not _near(report['energy_fj']['switching'], expected_macro):
                    diagnostics.append(f'{tool} {key}: expected {expected_macro:g} fJ of DOUT switching')
                for index, (load, count) in enumerate(zip(read.loads_ff, read.output, strict=True)):
                    expected_watts = switching_fj((load,), (count,), voltage) / (read.elapsed_ps * 1000)
                    sink = report['downstream_watts'][f'sink{index}']
                    if not isclose(sink['switching'], expected_watts, rel_tol=NATIVE_REL_TOLERANCE):
                        diagnostics.append(f'{tool} {key}: unexpected propagated switching at sink{index}')
                    from_pins = buffered['buffered-state-pins']['downstream_watts'][f'sink{index}']
                    if any(not _near(sink[column], from_pins[column]) for column in COMPONENTS):
                        diagnostics.append(f'{tool} {key}: downstream power differs between annotations at sink{index}')
        results[tool] = dict(explicit=annotated, unannotated=unannotated, buffered=buffered,
                             diagnostics=diagnostics)
        errors.extend(f'{corner}: {item}' for item in diagnostics)
    return dict(consumers=results, flow_refusals=_flow_refusals(consumer, library, corner))


def analytic(consumer, errors):
    table = ClockPower((20., 40.), {mode: EdgeEnergy((10. * n, 20. * n), (1. * n, 2. * n))
                                   for n, mode in enumerate(MODE_LEVELS, 1)})
    lib = _power_view(consumer.contract, 'tt', table, FIXTURE_LEAKAGE_UW)
    read_group = re.compile(r'(?m)^      internal_power \(\) \{\n        when : "CS & !WE";\n'
                            r'(?s:.*?)^      \}\n')
    missing, count = read_group.subn('', lib)
    if count != 1:
        raise AssertionError('Expected exactly one read power group for the omission control')
    overlap = lib.replace('when : "CS & !WE";', 'when : "CS";', 1)
    controls = dict(missing_read=_refused(consumer.contract, missing, 'missing'),
                    overlap=_refused(consumer.contract, overlap, 'overlapping'))
    (consumer.work / 'analytic-missing-read.lib').write_text(missing, encoding='ascii')
    (consumer.work / 'analytic-overlap.lib').write_text(overlap, encoding='ascii')

    held = (Counts(0, 0),) * 2
    read = CONTROL_READ
    modes = [read, replace(read, mode='write', output=held), replace(read, mode='idle', output=held)]
    stopped = replace(modes[-1], clock=Counts(0, 0))
    zero_fall = replace(table, modes={mode: replace(edge, fall_fj=(0., 0.)) for mode, edge in table.modes.items()})
    scaled = replace(table, modes={mode: EdgeEnergy(tuple(x * 1000 for x in edge.rise_fj),
                                                   tuple(x * 1000 for x in edge.fall_fj))
                                  for mode, edge in table.modes.items()})
    read_edge = table.modes['read']
    duplicate = read.switching(1.) / read.clock.rise
    repeated_load = replace(table, modes={**table.modes, 'read': replace(
        read_edge, rise_fj=tuple(x + duplicate for x in read_edge.rise_fj))})
    variants = {label: _power_view(consumer.contract, 'tt', rows, FIXTURE_LEAKAGE_UW)
                for label, rows in (('zero-fall', zero_fall), ('fj-times-1000', scaled),
                                    ('duplicate-load', repeated_load))}
    other_corner = _power_view(consumer.contract, 'ff', table, FIXTURE_LEAKAGE_UW)
    results = {}
    for tool in TOOLS:
        details = {}
        leakage = leakage_fj(FIXTURE_LEAKAGE_UW, read.elapsed_ps)
        for n, activity in enumerate(modes, 1):
            expected = Energy(66. * n, activity.switching(1.), leakage)
            label = f'analytic-{activity.mode}'
            report = consumer.report(tool, label, lib, activity)
            details[activity.mode] = dict(report, expected_fj=expected.components(),
                                          mismatches=_compare(errors, f'{tool} {label}', report, expected))
        idle = consumer.report(tool, 'analytic-stopped', lib, stopped)
        _compare(errors, f'{tool} analytic-stopped', idle, Energy(0., 0., leakage))
        details['stopped'] = idle

        for label, expected_internal, clock_scale in (
                ('zero-fall', 60., 1.), ('both-edges-as-accesses', 132., 2.),
                ('fj-times-1000', 66_000., 1.), ('duplicate-load', 76., 1.)):
            report = consumer.report(tool, f'analytic-{label}', variants.get(label, lib),
                                     read, clock_scale=clock_scale)
            actual = report['energy_fj']['internal']
            reference = details['read']['energy_fj']
            if (_near(actual, reference['internal']) or not _near(actual, expected_internal) or
                    any(not _near(report['energy_fj'][name], reference[name]) for name in ('switching', 'leakage'))):
                errors.append(f'{tool} {label}: internal energy control expected {expected_internal:g} fJ, got {actual:g}')
            details[label] = dict(report, expected_internal_fj=expected_internal)

        # Isolate the loaded bit and use global activity to verify the native
        # switching formula even if the normal DOUT annotations are ignored.
        # Only the switching column has the intended activity in these runs.
        switching_checks = {}
        for corner, text in (('tt', lib), ('ff', other_corner)):
            voltage = corner_conditions(corner)[0]
            bits = []
            for index, (load, count) in enumerate(zip(read.loads_ff, read.output, strict=True)):
                probe = consumer.report(tool, f'analytic-switch-{corner}-{index}', text, read,
                                        corner=corner, switching_only=index)
                expected = load * voltage**2 * count.rise
                if not _near(probe['energy_fj']['switching'], expected):
                    errors.append(f'{tool} {corner} DOUT{index}: switching calibration expected {expected:g} fJ')
                bits.append(dict(probe, expected_switching_fj=expected))
            switching_checks[corner] = bits
        details['switching_calibration'] = switching_checks
        results[tool] = details
    return dict(table=asdict(table), leakage_uw=FIXTURE_LEAKAGE_UW, controls=controls, consumers=results,
                output_state_comparison=output_state_comparison(
                    consumer, lib, 'tt', read, 66., FIXTURE_LEAKAGE_UW, errors))


def _assemble_table(samples):
    if tuple(sample['point']['clock_slew_ps'] for sample in samples) != routed.SLEWS_PS:
        raise ValueError('Expected one anchor measurement for each clock slew, in grid order')
    modes = {}
    ranges = {}
    for mode in MODE_LEVELS:
        points = []
        for sample in samples:
            records = [sample['histories'][f'{mode}_{kind}'] for kind in ('held', 'cycling')]
            residual = {item['kind']: item['energy']['internal_fj'] / item['clock_counts']['rise']
                        for item in records}
            values = tuple(residual.values())
            center = mean(values)
            spread = {kind: value - center for kind, value in residual.items()}
            points.append(dict(slew_ps=sample['point']['clock_slew_ps'], histories_fj_per_cycle=residual,
                               mean_fj_per_cycle=center, range_fj_per_cycle=(min(values), max(values)),
                               deviation_fj_per_cycle=spread,
                               deviation_percent={kind: 100 * diff / center if center else None
                                                  for kind, diff in spread.items()}))
        ranges[mode] = points
        modes[mode] = EdgeEnergy(tuple(item['mean_fj_per_cycle'] for item in points), (0.,) * len(points))
    return ClockPower(routed.SLEWS_PS, modes), ranges


def _routed_activity(history, slew):
    inputs = {pin: (Counts(**item['counts']), item['duty']) for pin, item in history['input_activity'].items()}
    return Activity(history['mode'], history['elapsed_ps'], slew, Counts(**history['clock_counts']),
                    tuple(history['loads_ff'].values()),
                    tuple(Counts(**count) for count in history['output_counts'].values()), inputs,
                    data_slew_ps=history['data_slew_ps'])


def _gross_fit(histories, errors, label):
    gross = {name: mean(row[name + '_fj_per_cycle']['total'] for row in histories.values())
             for name in ('measured', 'table', 'pattern_corrected', 'reported')}
    limit = fit_limit_fj(gross['measured'])
    differences = {name: abs(gross[name] - gross['measured'])
                   for name in ('table', 'pattern_corrected', 'reported')}
    for column, diff in differences.items():
        if diff > limit:
            errors.append(f'{label}: {column} gross error {diff:g} fJ/cycle exceeds {limit:g}')
    return dict(histories=histories, mean_gross_fj_per_cycle=gross,
                absolute_error_fj_per_cycle=differences, limit_fj_per_cycle=limit)


def _measured_breakdown(histories, errors, label):
    columns = {}
    for name in (*COMPONENTS, 'total'):
        measured = mean(row['measured_fj_per_cycle'][name] for row in histories.values())
        reported = mean(row['reported_fj_per_cycle'][name] for row in histories.values())
        limit = fit_limit_fj(abs(measured))
        difference = abs(reported - measured)
        if difference > limit:
            errors.append(f'{label}: {name} error {difference:g} fJ/cycle exceeds {limit:g}')
        columns[name] = dict(ngspice=measured, native=reported, absolute_error=difference, limit=limit)
    return columns


def _holdout(consumer, measurement, table, leakage, library, errors):
    slew, load = (measurement['point'][key] for key in ('clock_slew_ps', 'load_ff'))
    corner = measurement['point']['corner']
    voltage = corner_conditions(corner)[0]
    label = f'{corner}-{slew:g}ps-{load:g}fF'
    comparisons = {}
    for mode in MODE_LEVELS:
        energies = table.modes[mode]
        rise = energies.rise_fj[table.slew_ps.index(slew)]
        by_tool = {}
        for tool in TOOLS:
            histories = {}
            for kind in ('held', 'cycling'):
                trace = measurement['histories'][f'{mode}_{kind}']
                activity = _routed_activity(trace, slew)
                cycles = activity.clock.rise
                tag = f'routed-{label}-{mode}-{kind}'
                report = consumer.report(tool, tag, library, activity, corner=corner)
                expected = Energy(rise * cycles, activity.switching(voltage),
                                  leakage_fj(leakage, activity.elapsed_ps))
                mismatch = _compare(errors, f'{tool} {tag}', report, expected)
                actual = Energy(**trace['energy'])
                pattern_prediction = replace(expected, leakage_fj=actual.leakage_fj)
                rows = dict(measured=actual, table=expected, pattern_corrected=pattern_prediction)
                histories[kind] = dict(
                    **{name + '_fj_per_cycle': {**{key: value / cycles for key, value in row.components().items()},
                                                'total': row.total / cycles} for name, row in rows.items()},
                    reported_fj_per_cycle={name: value / cycles for name, value in report['energy_fj'].items()},
                    leakage_uw=dict(pattern=trace['leakage_uw'], liberty=leakage),
                    report=report, mismatches=mismatch)
            message = f'{tool} {label} {mode}'
            by_tool[tool] = dict(_gross_fit(histories, errors, message),
                                 breakdown_fj_per_cycle=_measured_breakdown(histories, errors, message))
        comparisons[mode] = by_tool
    return comparisons


def routed_comparisons(work, consumer, corner, measurements, spice_version, core_result, errors):
    contract = consumer.contract
    nominal_slew = 20.
    samples = [measurements[False, slew, routed.ANCHOR_FF] for slew in routed.SLEWS_PS]
    table, ranges = _assemble_table(samples)
    nominal = measurements[False, nominal_slew, routed.ANCHOR_FF]
    standby = [row for row in nominal['histories'].values() if not row['operations']]
    maximum = max(standby, key=lambda row: row['leakage_uw'])
    leakage = maximum['leakage_uw']
    reference = routed.reference_leakage(work, contract, spice_version, core_result, nominal, maximum['pattern'])
    difference = leakage - reference['leakage_uw']
    library = _power_view(contract, corner, table, leakage)
    candidate = work / power_filename(contract, corner)
    candidate.write_text(library, encoding='ascii')
    stopped = {}
    for tool in TOOLS:
        activity = _routed_activity(maximum, nominal_slew)
        report = consumer.report(tool, f'routed-{corner}-stopped', library, activity, corner=corner)
        expected = Energy(0., 0., maximum['gross_fj'])
        _compare(errors, f'{tool} routed-{corner}-stopped', report, expected)
        stopped[tool] = report
    holdouts = []
    for (holdout, slew, load), measurement in sorted(measurements.items()):
        if not holdout:
            continue
        comparison = _holdout(consumer, measurement, table, leakage, library, errors)
        write_json(work / f'holdout-{slew:g}ps-{load:g}fF' / 'comparison.json', comparison)
        holdouts.append(dict(measurement, comparison=comparison))
    control_work = consumer.work / f'controls-{corner}'
    control_work.mkdir()
    read = replace(CONTROL_READ, slew_ps=nominal_slew)
    read_table = table.modes['read']
    index = table.slew_ps.index(nominal_slew)
    internal_fj = read_table.rise_fj[index] * read.clock.rise + read_table.fall_fj[index] * read.clock.fall
    controls = output_state_comparison(Consumer(control_work, contract), library, corner, read,
                                       internal_fj, leakage, errors)
    return dict(samples=samples, history_ranges=ranges, table=asdict(table), standby=standby,
                candidate=dict(filename=candidate.name, sha256=sha256(library.encode('ascii')).hexdigest(),
                               timing_sha256=sha256(_timing_path(contract, corner).read_bytes()).hexdigest()),
                cell_leakage_power_uw=leakage, stopped_clock=stopped, holdouts=holdouts,
                standby_reference=dict(periods=routed.STANDBY_REFERENCE_PERIODS, measurement=reference,
                                       difference_uw=difference,
                                       relative_difference=difference / reference['leakage_uw']),
                output_state_comparison=controls)


def _write_report(work, record):
    corners = ', '.join(corner.upper() for corner in record['corners_requested'])
    lines = ['ZPDK45_SRAM_4X2 predictive power characterization', '',
             f'Check status {record["status"]}.',
             f'Requested corners {corners}.' if corners else 'Analytic controls.',
             'Table entries are equally weighted means of held and cycling histories at 2 fF per bit.',
             'The spread is the distance from each history to the mean.',
             'Independent load-endpoint checks use 0 and 4 fF per bit at 20 ps.', '']
    for corner, result in record.get('routed', {}).items():
        reference = result['standby_reference']
        measurement = reference['measurement']
        pattern = ''.join(map(str, measurement['pattern']))
        drift = measurement['standby_settle']['relative_period_drift']
        lines.extend((corner.upper(), f'Standby leakage is the supply power {STANDBY_PERIODS} periods '
                      'after the clock stops.',
                      f'Cell leakage: {result["cell_leakage_power_uw"]:.6g} µW for word pattern {pattern}.',
                      f'Reference at {reference["periods"]} periods for the same pattern: '
                      f'{measurement["leakage_uw"]:.6g} µW (period drift {100 * drift:+.4g}%).',
                      f'Difference from the reference: {reference["difference_uw"]:+.6g} µW '
                      f'({reference["relative_difference"]:+.4%}).',
                      'Standby word pattern  Leakage (µW)  Period drift'))
        for row in result['standby']:
            drift = row['standby_settle']['relative_period_drift']
            pattern = ''.join(map(str, row['pattern']))
            lines.append(f'{pattern}  {row["leakage_uw"]:.6g}  {drift:+.4%}')
        lines.extend(('', 'Mode  Slew (ps)  Held  Cycling  Mean (fJ/cycle)  Spread (fJ/cycle, % of mean)'))
        for mode, rows in result['history_ranges'].items():
            for point in rows:
                held, cycle = point['histories_fj_per_cycle'].values()
                spread = abs(point['deviation_fj_per_cycle']['held'])
                percent = point['deviation_percent']['held']
                relative = f'±{abs(percent):.4g}%' if percent is not None else 'undefined'
                lines.append(f'{mode:5} {point["slew_ps"]:9g}  {held:.6g}  {cycle:.6g}  '
                             f'{point["mean_fj_per_cycle"]:.6g}  ±{spread:.5g}, {relative}')
        lines.append('')
        for tool in TOOLS:
            worst = {name: max(point['comparison'][mode][tool]['breakdown_fj_per_cycle'][name]['absolute_error']
                               for point in result['holdouts'] for mode in MODE_LEVELS)
                     for name in (*COMPONENTS, 'total')}
            lines.append(f'{tool} maximum absolute differences from ngspice (fJ/cycle)')
            lines.append('  ' + ', '.join(f'{name} {value:.6g}' for name, value in worst.items()))
        lines.append('')
    if record['errors']:
        lines.extend(record['errors'])
    (work / 'power-report.txt').write_text('\n'.join(lines) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT / 'build/sram-power-prod', help='Work directory below build/')
    parser.add_argument('--core-result', type=Path, help='Passing routed-core result (default: OUT/core-result.json)')
    parser.add_argument('--corner', choices=tuple(CORNERS), action='append', help='Select corners (default: all)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--analytic-only', action='store_true', help='Run the analytic power and refusal controls alone')
    mode.add_argument('--measure-only', action='store_true', help='Generate or verify resumable ngspice pieces alone')
    args = parser.parse_args()
    work = args.out.resolve()
    if not work.is_relative_to(ROOT / 'build'):
        parser.error('--out must be below build/')
    work.mkdir(parents=True, exist_ok=True)
    contract = load_contract()
    corners = tuple(dict.fromkeys(args.corner or CORNERS))
    core_result = args.core_result or work / 'core-result.json'
    if args.measure_only:
        routed.characterize(work, contract, ngspice_version(work), core_result, corners)
        return 0
    reports = work / 'reports'
    reports.mkdir(exist_ok=True)
    native = Path(mkdtemp(prefix='replay-', dir=reports))
    pins = next(item['components'] for item in load_lock() if 'opensta' in item.get('components', {}))
    versions = {}
    for tool, name in (('sta', 'opensta'), ('openroad', 'openroad'), ('yosys', 'yosys')):
        version_flag = '-V' if tool == 'yosys' else '-version'
        result = command([executable(tool), version_flag], native / f'{tool}-version.log', cwd=native, timeout=30)
        versions[tool] = result.stdout.strip()
        version = versions[tool].split()[1] if tool == 'yosys' else versions[tool]
        if version != pins[name]['version']:
            raise ValueError(f'{tool} version differs from the lock')

    errors = []
    consumer = Consumer(native, contract)
    record = dict(tool_versions=versions, qualification='predictive power view', errors=errors,
                  corners_requested=[] if args.analytic_only else corners,
                  fit_band=dict(floor_fj_per_cycle=FIT_FLOOR_FJ, fraction=FIT_FRACTION),
                  units=dict(time='ps', load='fF', energy='fJ', leakage='uW', consumer_power='W',
                             liberty_time='ns', liberty_capacitance='pF', liberty_voltage='V',
                             liberty_internal_energy='pJ'),
                  analytic=analytic(consumer, errors))
    record['status'] = 'fail' if errors else 'pass'
    write_json(native / 'analytic-result.json', record)
    if not args.analytic_only:
        versions['ngspice'] = ngspice_version(work)
        completed = record['routed'] = {}
        record['status'] = 'incomplete'
        for corner in corners:
            try:
                measurements = routed.characterize(work, contract, versions['ngspice'], core_result, (corner,))
                completed[corner] = routed_comparisons(work / corner, consumer, corner, measurements[corner],
                                                       versions['ngspice'], core_result, errors)
            except (RuntimeError, ValueError) as exc:
                errors.append(f'{corner}: {exc}')
            write_json(work / 'power-result.json', record)
            _write_report(work, record)
        record['status'] = 'fail' if errors else 'pass'
    record['native_reports'] = native.relative_to(work).as_posix()
    destination = native if args.analytic_only else work
    write_json(destination / 'power-result.json', record)
    _write_report(destination, record)
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
