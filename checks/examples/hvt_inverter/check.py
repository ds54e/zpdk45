#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check matched inverter layouts and their guarded TT electrical separation."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import re
import subprocess
import tempfile

from checks.common import CheckFailure, ROOT, main
from checks.examples.hvt_inverter import measure
from checks.schematic.check import Native
from checks.schematic.oracle import active_lines, normalize_device_line
from env.lock import load_lock
from examples.analog.hvt_inverter import bench, layout
from generators.klayout import netlist_ref
from generators.klayout.manifest import executable
from generators.pcells.contracts import load_contracts
from generators.symbols import generate as symbols
from tools.zpdk45_lvs import extracted_spice

CHECK = 'examples/hvt_inverter'
EXAMPLE = ROOT/'examples/analog/hvt_inverter'


def invoke(argv, work, label):
    # The whole matched-inverter check, including every native call, took 15.510 s.
    proc = subprocess.run([str(arg) for arg in argv], cwd=work,
                          capture_output=True, text=True, timeout=300)
    (work/f'{label}.log').write_text(proc.stdout+'\n'+proc.stderr)
    return proc


def tool_versions(work, native):
    pins = {item['name']: item['version'] for item in load_lock()}
    versions = {}
    for tool, arguments, pattern, exit_codes in (
            ('klayout', ['-b', '-v'], r'KLayout (\d+\.\d+\.\d+)', (0,)),
            # The pinned Xschem version command can print its banner and exit 1.
            ('xschem', ['--version', '--no_rcload'], r'^XSCHEM V(\d+\.\d+\.\d+)$', (0, 1)),
            ('ngspice', ['--version'], r'ngspice-(\d+\.\d+(?:\.\d+)?)', (0,))):
        label = tool+'-version'
        if tool == 'klayout':
            proc = invoke([executable(tool), *arguments], work, label)
        else:
            proc = native.invoke(tool, arguments, work, label)
        version = re.search(pattern, proc.stdout+proc.stderr, re.M)
        if proc.returncode not in exit_codes or not version or version[1] != pins[tool]:
            raise RuntimeError(f'Expected pinned {tool} {pins[tool]}')
        versions[tool] = version[1]
    return versions


def port_order(text):
    header, = (line.split() for line in active_lines(text)
               if line.split()[0].lower() == '.subckt')
    return header[2:]


def signature(spec):
    """Keep exact extracted terminal roles, sizes, classes and public nets."""
    return (sorted(spec['expected_nets']),
            sorted((d['device'], sorted(d['parameters'].items()), sorted(d['terminals'].items()))
                   for d in spec['devices']))


def verify_circuit(text, reference, cell):
    actual, _ = netlist_ref.parse(text, cell)
    expected, _ = netlist_ref.parse(reference, cell)
    if sorted(port_order(text)) != sorted(port_order(reference)) or signature(actual) != signature(expected):
        raise AssertionError(f'{cell} device classes, dimensions or connections differ from its reference')
    return actual


def judge_marker_swap(exit_code):
    if exit_code == 2:
        raise RuntimeError('LVS could not run for the marker swap')
    if exit_code != 1:
        raise AssertionError(f'Marker swap LVS must exit with mismatch code 1, got {exit_code}')


def public_layout_checks(work, geometries, counts):
    def public(tool, gds, report, options=(), *, marker_swap=False):
        proc = invoke([sys.executable, ROOT/f'tools/zpdk45_{tool}.py', '--layout', gds,
                       '--report', report, *options], work, report.stem+'-'+tool)
        if marker_swap:
            judge_marker_swap(proc.returncode)
        elif proc.returncode == 2:
            raise RuntimeError(f'{tool.upper()} could not run for {report.stem}')
        elif proc.returncode != 0:
            raise AssertionError(f'{tool.upper()} did not return 0 for {report.stem}')
        if not report.is_file() or not report.stat().st_size:
            raise AssertionError(f'{tool.upper()} did not write a report for {report.stem}')
        return report

    def lvs(gds, reference, cell, label, *, marker_swap=False):
        report = public('lvs', gds, work/f'{label}.lvsdb',
                        ['--netlist', reference, '--cell', cell], marker_swap=marker_swap)
        spice = extracted_spice(report, cell)
        # The report exporter places placeholder .model cards outside the DUT.
        body = spice[spice.index('.subckt '):]
        (work/f'{label}.extracted.cdl').write_text(body)
        return body

    extracted = {}
    for family, geometry in geometries.items():
        gds = work/f'{geometry.name}.gds'
        reference = EXAMPLE/f'{geometry.name}.cdl'
        cell = geometry.name.upper()
        layout.write_gds(geometry, gds)
        public('drc', gds, work/f'{geometry.name}.lyrdb')
        counts['drc_clean'] += 1
        body = lvs(gds, reference, cell, geometry.name)
        expected = reference.read_text()
        pins = port_order(expected)
        if pins != [pin[2] for pin in geometry.pins]:
            raise AssertionError(f'{cell} does not retain the analog design pin order')
        extracted[family] = pins, verify_circuit(body, expected, cell)
        counts['lvs_matched'] += 1

    hvt = geometries['hvt']
    gds = work/'marker_swap.gds'
    layout.write_gds(layout.swap_nmos_marker(hvt), gds)
    public('drc', gds, work/'marker_swap.lyrdb')
    reference = EXAMPLE/f'{hvt.name}.cdl'
    cell = hvt.name.upper()
    body = lvs(gds, reference, cell, 'marker_swap', marker_swap=True)
    swapped = work/'marker_swap.cdl'
    swapped.write_text(reference.read_text().replace(' nfet_hvt ', ' nfet_core '))
    verify_circuit(body, swapped.read_text(), cell)
    # The same layout matches when only the expected nMOS class is changed.
    lvs(gds, swapped, cell, 'marker_swap_reclassified')
    counts['negative_controls'] += 1
    return extracted


def guarded_circuit(native, family, pins, extracted, contracts):
    """Use the installed Xschem selector and symbols on the verified extraction."""
    instances = [dict(name='X'+d['name'], contract=d['device'], values=d['parameters'],
                      nets=d['terminals'], symbol=d['device']+'_x.sym')
                 for d in extracted['devices']]
    case = dict(selector=symbols.MIXED_SYMBOL, instances=instances)
    cell = extracted['circuit']
    lines = active_lines(native.netlist(case, family+'-xschem'))
    expected_libraries = [f'.lib {native.library_dir/name} tt' for name in symbols.MIXED_LIBRARIES]
    libraries = [line for line in lines if line.startswith('.lib ')]
    x_cards = [line for line in lines if line[0].lower() == 'x']
    if (libraries != expected_libraries
            or sorted(lines) != sorted([*libraries, *x_cards, '.end'])):
        raise AssertionError(f'{family} Xschem did not emit the two installed guarded TT selectors')
    expected_wrappers = sorted(contracts[d['device']]['spice_wrapper'] for d in extracted['devices'])
    wrappers = [line.split()[5:6] for line in x_cards]
    if sorted(wrappers) != [[wrapper] for wrapper in expected_wrappers]:
        raise AssertionError(f'{family} Xschem changed the extracted wrappers')
    circuit = '\n'.join([' '.join(['.subckt', cell, *pins]),
                        *map(normalize_device_line, x_cards), '.ends '+cell, ''])
    checked, _ = netlist_ref.parse(circuit, cell)
    if signature(checked) != signature(extracted):
        raise AssertionError(f'{family} guarded circuit differs from the extraction')
    return circuit, libraries


def svt_substitution(circuit, contracts):
    replacements = {c['spice_wrapper']: contracts[c['core']]['spice_wrapper']
                    for c in contracts.values() if c['threshold'] == 'hvt'}
    changed = []
    for line in circuit.splitlines():
        if line.lower().startswith('x'):
            fields = line.split()
            fields[5] = replacements[fields[5]]
            line = ' '.join(fields)
        changed.append(line)
    return '\n'.join(changed)+'\n'


def sweep(work, circuits, pins, libraries, counts, native):
    runs = {cell: [] for cell in circuits}
    for repeat in (False, True):
        values = {cell: {} for cell in circuits}
        for analysis in bench.ANALYSES:
            directory = work/(analysis+('-repeat' if repeat else ''))
            directory.mkdir(parents=True)
            text, waveforms = bench.deck(circuits, libraries, pins, analysis, repeat=repeat)
            (directory/'bench.cir').write_text(text)
            proc = native.invoke('ngspice', ['-n', '-b', 'bench.cir'], directory, 'ngspice')
            if proc.returncode or re.search(r'error|fatal|abort|failed|no convergence|timestep too small',
                                            proc.stderr, re.I):
                raise RuntimeError(f'{work.name} {directory.name} simulation failed')
            for cell, meta in waveforms.items():
                try:
                    wave = (directory/meta['file']).read_text()
                    values[cell].update(measure.assess(wave, meta))
                except (OSError, ValueError) as error:
                    raise AssertionError(f'{cell} {directory.name}: {error}') from error
            counts['benches_run'] += 1
        for cell in circuits:
            runs[cell].append(values[cell])
    return runs


def comparison(runs):
    original, repeat = ({family: rows[i] for family, rows in runs.items()} for i in range(2))
    return measure.compare(original, repeat)


def judge_electrical(rows, rejected, control_rows, control_rejected):
    errors = []
    if rejected:
        errors.append('Insufficient electrical separation: '+', '.join(rejected))
    for label, comparison_rows in (('Inverter comparison', rows), ('Same-model control', control_rows)):
        for quantity in measure.LEAKAGE_QUANTITIES:
            if comparison_rows[quantity]['margin'] == 0:
                errors.append(f'{label} has a zero repeat margin for {quantity}')
    unexpected = [quantity for quantity in measure.UNITS if quantity not in control_rejected]
    if unexpected:
        errors.append('Identical SVT models must fail each comparison; passed: '+', '.join(unexpected))
    return errors


def run(work):
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work)).resolve()
    native = Native(work/'native')
    versions = tool_versions(work, native)
    counts = dict(drc_clean=0, lvs_matched=0, benches_run=0, negative_controls=0)
    geometries = layout.build_pair()
    extracted = public_layout_checks(work, geometries, counts)
    contracts = load_contracts()
    circuits, runs = {}, {}
    for family, (pins, spec) in extracted.items():
        circuit, libraries = guarded_circuit(native, family, pins, spec, contracts)
        cell = spec['circuit']
        circuits[family] = cell, circuit, libraries
        runs[family] = sweep(work/family, {cell: circuit}, pins, libraries, counts, native)[cell]

    measurements = dict(conditions=dict(section='tt', temperature_c=bench.TEMPERATURE_C,
                                        vdd_v=bench.SUPPLY_V, input_ramp_s=bench.RAMP_S,
                                        load_f=bench.LOAD_F, max_step_s=bench.MAX_STEP_S,
                                        repeat_max_step_s=bench.MAX_STEP_S/2,
                                        dc_tolerances=bench.DC_TOLERANCES,
                                        dc_repeat_step_v=bench.DC_REPEAT_STEP_V),
                        runs=runs)

    svt_cell, svt, libraries = circuits['svt']
    hvt_cell, hvt, _ = circuits['hvt']
    controls = {svt_cell: svt, hvt_cell: svt_substitution(hvt, contracts)}
    control = sweep(work/'same_svt_models', controls, extracted['svt'][0], libraries, counts, native)
    try:
        rows, rejected = comparison(runs)
        control_rows, control_rejected = comparison({'svt': control[svt_cell], 'hvt': control[hvt_cell]})
    except ValueError as error:
        raise CheckFailure([str(error)], counts, versions, measurements=measurements) from error
    measurements['comparison'] = rows
    measurements['same_svt_models'] = dict(comparison=control_rows, rejected=control_rejected)
    errors = judge_electrical(rows, rejected, control_rows, control_rejected)
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    counts['negative_controls'] += 1
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    sys.exit(main(CHECK, run))
