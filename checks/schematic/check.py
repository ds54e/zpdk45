#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native Xschem contract checks and ngspice device benches."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from collections.abc import Mapping
import copy
import json
import os
import re
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]
from generators.klayout import release
from checks.common import error_summary, write_json, job_budget, single_thread_env
from env.check_tools import NativeHang, guarded_run
from checks.schematic.installed import BENCHES, LIBRARIES, SYMBOLS, validate_kit
from checks.schematic.oracle import check_netlist, check_ranges, swap_ds
from checks.schematic.waveforms import assess, close, parse_sweep, UNKNOWN
from generators.symbols import generate as symbols, schematic


# Native Xschem and ngspice calls across schematic, analog, tank and
# matched-inverter checks took up to 1.3126 s with two processes allocated.
SCHEMATIC_HANG_SECONDS = 60


class Unavailable(RuntimeError):
    """The pinned native tools cannot execute this check."""


def spiral_current_diagnosis(meta, index, voltage, expected, observed):
    return (f'ind_spiral {meta["section"]} {meta["geometry_label"]} sample {index} '
            f'at {voltage:.12g} V: expected {expected:.12g} A, observed {observed:.12g} A')


def assess_bench(code, output, directory, meta):
    paths = [directory/spec['file'] for spec in meta['sweeps']]
    texts = [path.read_text() if path.exists() else '' for path in paths]
    reasons = assess(code, output, texts, meta)
    if reasons or meta['contract'] != 'ind_spiral':
        return reasons

    nominal = meta['response_bound']['nominal']  # PCell DC resistance at 1 V.
    rows = parse_sweep(texts[0], meta['sweeps'][0], passive=True)
    for index, (voltage, observed) in enumerate(rows):
        expected = voltage * nominal  # Voltage in volts, nominal current in amperes.
        if not close(observed, expected):
            reasons.append(spiral_current_diagnosis(meta, index, voltage, expected, observed))
    return reasons


def spiral_current_control(directory, source, output, meta):
    directory.mkdir()
    name = meta['sweeps'][0]['file']
    measured = (source/name).read_bytes()
    trace = directory/name
    lines = measured.splitlines(keepends=True)
    index = 50
    line_index = [i for i, line in enumerate(lines) if line.strip()][index+1]
    line = lines[line_index]
    voltage, current = line.split()
    offset = line.rindex(current)
    fault = float(current) / 2
    lines[line_index] = line[:offset] + repr(fault).encode() + line[offset+len(current):]
    expected = float(voltage) * meta['response_bound']['nominal']
    diagnosis = spiral_current_diagnosis(meta, index, 0.5, expected, fault)
    try:
        trace.write_bytes(b''.join(lines))
        reasons = assess_bench(0, output, directory, meta)
        assert reasons == [diagnosis], (diagnosis, reasons)
    finally:
        trace.write_bytes(measured)
    reasons = assess_bench(0, output, directory, meta)
    assert not reasons, ('restored spiral trace', reasons)
    print(f'{diagnosis}; restored {float(current):.12g} A')


class Native:
    def __init__(self, work):
        self.work = Path(work).resolve()
        self.work.mkdir(parents=True, exist_ok=True)
        prefix = os.environ.get('TOOLS_PREFIX')
        if not prefix:
            raise Unavailable('TOOLS_PREFIX is not set')
        self.executables = {name: Path(prefix).resolve()/'bin'/name for name in ('xschem', 'ngspice')}
        for name, path in self.executables.items():
            if not path.is_file() or not os.access(path, os.X_OK):
                raise Unavailable('pinned ' + name + ' is not executable')
        self.install = self.work/'install'
        self.pdk = self.install/'zpdk45'
        self.library_dir = self.pdk/LIBRARIES
        self.symbol_dir = self.pdk/SYMBOLS
        self.benches = validate_kit(ROOT, self.work, copy_to=self.pdk)
        self.generated = self.work/'generated'
        self.generated.mkdir()
        # Xschem writes startup preferences even in headless mode. Isolate only
        # its child environment; never initialize the user's configuration.
        home = self.work/'home'
        home.mkdir()
        self.env = dict(os.environ, HOME=str(home), TMPDIR=str(home),
                        PDK_ROOT=str(self.install), PDK='zpdk45', OMP_NUM_THREADS='1')
        self.env.pop('DISPLAY', None)
        self.rc = self.work/'xschemrc'
        self.rc.write_text('set XSCHEM_TMP_DIR $env(TMPDIR)\n'
                           'set XSCHEM_LIBRARY_PATH {' + str(self.symbol_dir) + '}\n')

    def invoke(self, tool, args, directory, label):
        env = single_thread_env(self.env) if tool == 'ngspice' else self.env
        try:
            proc = guarded_run([self.executables[tool], *args], cwd=directory, operation=f'{tool} {label}',
                               env=env, capture_output=True, text=True, timeout=SCHEMATIC_HANG_SECONDS)
        except NativeHang as exc:
            raise Unavailable(str(exc)) from exc
        except OSError as exc:
            raise Unavailable(tool + ' could not execute') from exc
        (Path(directory)/(label+'.log')).write_text(proc.stdout+'\n'+proc.stderr)
        return proc

    def preflight(self):
        pins = {item['name']: item['version'] for item in json.loads((ROOT/'env/tools.lock.json').read_text())['inputs']}
        versions = {}
        for tool, args, pattern in (
                ('xschem', ['--version', '--no_rcload'], r'XSCHEM V(\d+\.\d+\.\d+)'),
                ('ngspice', ['--version'], r'ngspice-(\d+\.\d+(?:\.\d+)?)')):
            proc = self.invoke(tool, args, self.work, tool+'-version')
            match = re.search(pattern, proc.stdout+proc.stderr)
            if proc.returncode or not match or match[1] != pins[tool]:
                raise Unavailable('pinned ' + tool + ' version is required')
            versions[tool] = match[1]
        return versions

    def netlist(self, case, label, command=None, extra=''):
        path = self.generated/(label+'.sch')
        path.write_text(schematic.schematic(case, self.symbol_dir, commands=command)+extra)
        return self.netlist_file(path, label)

    def netlist_file(self, path, label):
        directory = self.work/label
        directory.mkdir()
        # Disable readline so a process with captured pipes does not detach
        # and redirect its diagnostics away from the caller.
        proc = self.invoke('xschem', ['--rcfile', self.rc, '-r', '-n', '-s', '-q', '-x', '-o', directory, path],
                           directory, 'xschem')
        files = list(directory.glob('*.spice'))
        if proc.returncode or len(files) != 1:
            raise Unavailable('headless Xschem did not produce one netlist; see ' + label)
        return files[0].read_text()

    def simulate(self, text, meta, label):
        directory = self.work/label
        directory.mkdir()
        (directory/'bench.cir').write_text(text)
        proc = self.invoke('ngspice', ['-b', 'bench.cir'], directory, 'ngspice')
        output = proc.stdout+'\n'+proc.stderr
        return assess_bench(proc.returncode, output, directory, meta), output

    def selector_conflict(self, text, label, group):
        message = 'ZPDK45 selector conflict: select only one '+group+' section'
        assert message in (self.work/label/'xschem.log').read_text()
        lines = [line for line in text.splitlines() if line.startswith('.include ')]
        assert lines and lines[0] == '.include "'+message+'"'
        assert not any(line.startswith('.lib ') for line in text.splitlines())
        directory = self.work/(label+'-simulator')
        directory.mkdir()
        (directory/'conflict.cir').write_text(text)
        proc = self.invoke('ngspice', ['-b', 'conflict.cir'], directory, 'ngspice')
        output = proc.stdout+'\n'+proc.stderr
        assert proc.returncode != 0 and message.lower() in output.lower()
        # The include error must precede unknown-device errors.
        assert not UNKNOWN.search(output), output


def run(native, counts):
    contracts = symbols.all_contracts()
    cases = schematic.cases()
    for index, case in enumerate(cases):
        for record in case['instances']:
            check_ranges((native.symbol_dir/record['symbol']).read_text(), contracts[record['contract']])
        text = native.netlist(case, 'section-'+str(index))
        if not check_netlist(text, case, native.library_dir):
            raise AssertionError('device or selector mismatch: '+case['file'])
        counts['sections'] += 1
        counts['device_lines'] += len(case['instances'])
        counts['selectors'] += 1

    # Freeze the schematic before mutating pin coordinates. Rebuilding labels
    # from the changed symbol would hide a drain/source swap.
    control = copy.deepcopy(next(c for c in cases if c['instances'][0]['flavor']=='X'))
    control['instances'] = control['instances'][:1]
    record = control['instances'][0]
    path = native.generated/'control.sch'
    path.write_text(schematic.schematic(control, native.symbol_dir))
    text = native.netlist_file(path, 'control-baseline')
    assert check_netlist(text, control, native.library_dir)
    symbol = native.symbol_dir/record['symbol']
    original = symbol.read_text()
    try:
        symbol.write_text(swap_ds(original))
        changed = native.netlist_file(path, 'swapped-drain-source')
        expected_swap = copy.deepcopy(control)
        nets = expected_swap['instances'][0]['nets']
        nets['D'], nets['S'] = nets['S'], nets['D']
        assert not check_netlist(changed, control, native.library_dir)
        assert check_netlist(changed, expected_swap, native.library_dir)
        counts['negative_controls'] += 1
    finally:
        symbol.write_text(original)

    selector = native.symbol_dir/('model_selector_'+Path(control['library']).stem+'_'+control['section']+'.sym')
    original = selector.read_text()
    wrong = next(s for s in symbols.discover()[control['library']] if s != control['section'])
    old_call = 'zpdk45_select '+control['library']+' '+control['section']+']'
    try:
        assert original.count(old_call)==1
        selector.write_text(original.replace(old_call, 'zpdk45_select '+control['library']+' '+wrong+']'))
        changed = native.netlist_file(path, 'wrong-section')
        assert not check_netlist(changed, control, native.library_dir)
        assert check_netlist(changed, dict(control, section=wrong), native.library_dir)
        counts['negative_controls'] += 1
    finally:
        selector.write_text(original)

    contract = copy.deepcopy(contracts[record['contract']])
    contract['parameters']['W']['max'] *= 2
    changed = symbols.symbol(contract)
    assert changed != symbol.read_text()
    try:
        check_ranges(changed, contracts[record['contract']])
    except ValueError:
        counts['negative_controls'] += 1
    else:
        raise AssertionError('range disagreement escaped detection')

    # Duplicate selectors, including different families of transistor libraries,
    # must emit an invalid circuit rather than silently retaining a subcircuit.
    for index, other in enumerate(cases):
        extra = ('C {model_selector_'+Path(other['library']).stem+'_'+other['section']+'.sym} '
                 '500 400 0 0 {name=SECOND_SELECTOR}\n')
        changed = native.netlist(control, 'selection-'+str(index), extra=extra)
        if other['instances'][0]['flavor'] != 'passive' and other['library'] != 'zpdk45_thkox.lib':
            native.selector_conflict(changed, 'selection-'+str(index), 'transistor')
            counts['selector_refusals'] += 1
        else:
            lib = '.lib '+str(native.library_dir/other['library'])+' '+other['section']
            assert check_netlist(changed, control, native.library_dir, commands=[lib])
            counts['mixed_selections'] += 1

    passive = copy.deepcopy(next(c for c in cases if c['library'] == 'zpdk45_passive.lib'))
    passive['instances'] = passive['instances'][:1]
    for index, other in enumerate(c for c in cases if c['instances'][0]['flavor']=='passive'):
        extra = ('C {model_selector_'+Path(other['library']).stem+'_'+other['section']+'.sym} '
                 '500 400 0 0 {name=SECOND_SELECTOR}\n')
        changed = native.netlist(passive, 'passive-selection-'+str(index), extra=extra)
        if other['library'] == 'zpdk45_inductor.lib':
            lib = '.lib '+str(native.library_dir/other['library'])+' '+other['section']
            assert check_netlist(changed, passive, native.library_dir, commands=[lib])
            counts['mixed_selections'] += 1
        else:
            native.selector_conflict(changed, 'passive-selection-'+str(index), 'passive')
            counts['selector_refusals'] += 1

    baselines = {}
    spiral_sweeps = {}
    for index, (case, meta, command) in enumerate(native.benches):
        text = native.netlist_file(native.pdk/BENCHES/case['file'], 'bench-'+str(index))
        # Verify bench netlists too, allowing exactly their stimulus commands.
        cmd = (native.symbol_dir/command).read_text().split('format="', 1)[1].split('"', 1)[0].splitlines()
        assert check_netlist(text, case, native.library_dir, commands=cmd), case['file']
        label = 'simulation-'+str(index)
        reasons, output = native.simulate(text, meta, label)
        assert not reasons, (case['file'], reasons)
        counts['benches'] += 1
        counts['passive_benches' if meta['flavor']=='passive' else 'transistor_benches'] += 1
        if meta['flavor']=='X' or meta['contract']=='res_poly':
            baselines.setdefault(meta['flavor'], (text, meta))
        if meta['contract']=='ind_spiral':
            key = meta['section'], meta['geometry_label']
            assert key not in spiral_sweeps, ('duplicate spiral DC case', key)
            spiral_sweeps[key] = (native.work/label, output, meta)

    expected_spirals = set()
    if release.includes('devices/ind_spiral.json'):
        expected_spirals = {(section, geometry) for section in ('typ', 'high', 'low')
                            for geometry in ('default', 'maximum_span_turns')}
    assert spiral_sweeps.keys() == expected_spirals, (
        'spiral DC cases', sorted(expected_spirals - spiral_sweeps.keys()),
        sorted(spiral_sweeps.keys() - expected_spirals))
    if spiral_sweeps:
        counts['spiral_dc_cases'] = len(spiral_sweeps)
        counts['spiral_dc_samples'] = sum(meta['sweeps'][0]['points']
                                          for _, _, meta in spiral_sweeps.values())
        spiral_current_control(native.work/'spiral-current-control', *spiral_sweeps['typ', 'default'])
        counts['negative_controls'] += 1

    text, meta = baselines['X']
    original = ' '+meta['model']+' '
    assert text.count(original)==1
    reasons, output = native.simulate(text.replace(original, ' zpdk45_unknown_model '), meta, 'unknown-model')
    assert reasons and UNKNOWN.search(output), 'unknown model control did not fail for the intended reason'
    counts['negative_controls'] += 1

    # Replace the installed DUT subcircuit with a dead response, while retaining
    # the generated stimuli and all waveform/bias checks. Only the new bound
    # should reject these otherwise valid simulator runs.
    for flavor, (text, meta) in baselines.items():
        library = native.library_dir/meta['library']
        original = library.read_text()
        pattern = re.compile(r'(?ms)^\.subckt '+re.escape(meta['model'])+
                             r' ([^\n]+)\n.*?^\.ends '+re.escape(meta['model'])+r'[ \t]*$')
        def dead(match):
            pins = match[1].split()
            a, b = (pins[0], pins[2]) if flavor == 'X' else pins[:2]
            return (f'.subckt {meta["model"]} '+match[1]+f'\nRdead {a} {b} 1e30\n'
                    f'.ends {meta["model"]}')
        changed, replacements = pattern.subn(dead, original)
        assert replacements > 0
        try:
            library.write_text(changed)
            reasons, _ = native.simulate(text, meta, 'dead-device-'+flavor)
            assert reasons == ['response_bound'], (flavor, reasons)
        finally:
            library.write_text(original)
        counts['negative_controls'] += 1
        counts['dead_device_controls'] += 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    job_budget()
    start = time.monotonic()
    work = ROOT/'build/checks/schematic'
    work.mkdir(parents=True, exist_ok=True)
    (work/'error.log').unlink(missing_ok=True)
    result = dict(name='schematic', status='fail', tool_versions={}, counts=dict(
        sections=0, device_lines=0, selectors=0, benches=0, transistor_benches=0,
        passive_benches=0, negative_controls=0, dead_device_controls=0,
        selector_refusals=0, mixed_selections=0, spiral_dc_cases=0, spiral_dc_samples=0))
    code = 1
    try:
        native = Native(Path(tempfile.mkdtemp(prefix='run-', dir=work)))
        result['tool_versions'] = native.preflight()
        run(native, result['counts'])
        from checks.schematic import hvt
        result['hvt'] = hvt.run(native)
        if release.includes('checks/schematic/thkox.py'):
            from checks.schematic import thkox
            thkox_result = thkox.run(native)
            loaded = thkox_result.get('loaded') if isinstance(thkox_result, Mapping) else None
            controls = loaded.get('controls') if isinstance(loaded, Mapping) else None
            if not isinstance(controls, Mapping) or not controls:
                raise ValueError('thkox.loaded.controls must be a non-empty mapping')
            loaded_count = len(controls)
            result['thkox'] = thkox_result
            result['counts']['loaded_negative_controls'] = loaded_count
            result['counts']['negative_controls'] += loaded_count
        result['status'], code = 'pass', 0
    except Exception as exc:
        code = 2 if isinstance(exc, Unavailable) else 1
        (work/'error.log').write_text(traceback.format_exc())
        reason = error_summary(str(exc)) or type(exc).__name__
        result['error'] = reason+'; see build/checks/schematic/error.log'
    result['wall_seconds'] = round(time.monotonic()-start, 3)
    result['limits'] = ['Schematic benches check finite data and broad project response bounds at 27 C; transistor benches use the guarded typical section.',
                        'Varactor symbols and all five global-corner selectors are covered; dedicated model checks establish voltage and temperature behavior.',
                        'Unchecked transistor symbols bypass contract guards and use the base typical models.']
    write_json(args.out, result)
    print('schematic: '+result['status'])
    return code


if __name__ == '__main__':
    raise SystemExit(main())
