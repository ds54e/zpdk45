#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the predictive MOS qualification matrix and measure temperature gaps."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

ROOT = Path(__file__).resolve().parents[2]

import argparse
from hashlib import sha256
import json
import math
import re
import subprocess
from tempfile import mkdtemp

from checks.common import single_thread_env, write_json
from checks.examples.conditions.probe import pinned_ngspice, require_success
from checks.mixed.execution import run_process
from checks.models.grid.decks import STEP
from checks.models.grid.readers import convergence, crossing
from generators.symbols.schematic import thkox_library_source

MATRIX_PATH = Path('checks/models/qualification_matrix.json')
BUILD = ROOT / 'build/models/qualification_matrix'
DEVICES = tuple(f'{polarity}fet_{family}' for family in ('core', 'hvt', 'thkox') for polarity in ('n', 'p'))
TEMPERATURES_C = (-40, 25, 27, 85, 100, 125)
ANALYSIS = 'transfer.dat'
COLUMNS = ('v-sweep', 'i(vd)', 'i(vs)', 'i(vg)')
DECK_TIMEOUT_S = 40


class QualificationError(ValueError):
    """The qualification declaration or requested operating condition is invalid."""


def finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def qualification_row(matrix, device):
    if not isinstance(device, str) or device not in DEVICES:
        raise QualificationError(f'unknown MOS device {device!r}')
    if not isinstance(matrix, dict) or type(matrix.get('schema_version')) is not int or matrix['schema_version'] != 1:
        raise QualificationError('expected qualification matrix schema version 1')
    rows = matrix.get('devices')
    if not isinstance(rows, dict) or not isinstance(row := rows.get(device), dict):
        raise QualificationError(f'{device}: missing qualification row')
    family = device.split('_', 1)[1]
    core = family == 'core'
    expected_corners = ['tt', 'ss', 'ff'] if core else ['tt']
    expected_status = 'qualified' if core else 'tt_nominal_only'
    if row.get('corners') != expected_corners or row.get('qualification_status') != expected_status:
        raise QualificationError(f'{device}: invalid qualified corners or status')
    temperatures = row.get('temperatures_c')
    if (not isinstance(temperatures, list) or not temperatures or not all(map(finite_number, temperatures))
            or temperatures != sorted(set(temperatures))
            or row.get('temperature_range_c') != [temperatures[0], temperatures[-1]]
            or (core and temperatures != [-40, 27, 125])
            or (family == 'hvt' and temperatures != [27])):
        raise QualificationError(f'{device}: invalid qualified temperatures')
    if not all(map(finite_number, row['temperature_range_c'])):
        raise QualificationError(f'{device}: invalid temperature bounds')
    nominal, maximum = row.get('nominal_v'), row.get('max_v')
    if (not (finite_number(nominal) and finite_number(maximum) and 0 < nominal <= maximum)
            or (family == 'core' and (nominal, maximum) != (1.0, 1.1))
            or (family == 'hvt' and (nominal, maximum) != (1.0, 1.0))):
        raise QualificationError(f'{device}: invalid qualified supply limits')
    return row


def read_text(path, label):
    try:
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise QualificationError(f'cannot read {label}: {path.name}') from exc


def read_json(path, label):
    try:
        data = json.loads(read_text(path, label))
    except json.JSONDecodeError as exc:
        raise QualificationError(f'invalid {label}: {path.name}') from exc
    if not isinstance(data, dict):
        raise QualificationError(f'expected an object for {label}: {path.name}')
    return data


def section_definitions(path, corner):
    text = read_text(path, 'model library')
    sections = re.findall(rf'(?ims)^[ \t]*\.lib[ \t]+{corner}[ \t]*\n(.*?)'
                          rf'^[ \t]*\.endl[ \t]+{corner}[ \t]*$', text)
    if len(sections) != 1:
        raise QualificationError(f'{path.name}: expected a single .lib section {corner}')
    definitions = re.findall(r'(?im)^[ \t]*\.(model|subckt)[ \t]+(\S+)', sections[0].lower())
    models = {re.sub(r'\.\d+$', '', name) for kind, name in definitions if kind == 'model'}
    wrappers = {name for kind, name in definitions if kind == 'subckt'}
    return models, wrappers


def library_sources(root, device, corner, entries):
    if device.endswith('_thkox'):
        try:
            installed = thkox_library_source(root)
        except (OSError, ValueError) as exc:
            raise QualificationError(f'{device}: cannot resolve the installed thick-oxide library') from exc
        if entries != [installed.relative_to(root).as_posix()]:
            raise QualificationError(f'{device}: .lib {corner} must use the installed thick-oxide library')
        return [installed]

    expected_count = 2 if device.endswith('_hvt') else 1
    if (not isinstance(entries, list) or len(entries) != expected_count
            or not all(isinstance(name, str) and re.fullmatch(r'[a-z0-9_]+\.lib', name) for name in entries)
            or len(set(entries)) != len(entries)):
        raise QualificationError(f'{device}: invalid library list for {corner}')
    return [root / 'models/lib' / name for name in entries]


def check_libraries(root, device, row):
    libraries = row.get('libraries')
    if not isinstance(libraries, dict) or libraries.keys() != set(row['corners']):
        raise QualificationError(f'{device}: libraries must cover its qualified corner sections')
    model = row['spice_model']
    for corner, entries in libraries.items():
        for index, library in enumerate(library_sources(root, device, corner, entries)):
            models, wrappers = section_definitions(library, corner)
            wrapper = row.get('spice_wrapper') if (index or device.endswith('_thkox')) else None
            if corner != 'tt':
                wrapper = f'{model}_x'
            model_names = {model, f'zpdk45_{model}'} if wrapper else {model}
            if models.isdisjoint(model_names) or (wrapper and wrapper not in wrappers):
                raise QualificationError(f'{device}: missing SPICE model or wrapper in {library.name} .lib {corner}')


def load_matrix(path=None, *, root=ROOT):
    """Read the matrix and verify its bindings to the shipped contracts and model sections."""
    matrix = read_json(root / MATRIX_PATH if path is None else Path(path), 'qualification matrix')
    rows = matrix.get('devices')
    if not isinstance(rows, dict) or rows.keys() != set(DEVICES):
        raise QualificationError('qualification matrix must declare exactly the six shipped MOS devices')
    ac_range = read_json(root / 'devices/thkox/ac_range.json', 'thick-oxide AC range')
    for device in DEVICES:
        row = qualification_row(matrix, device)
        family = device.split('_', 1)[1]
        folder = root / 'devices' if family == 'core' else root / 'devices' / family
        contract = read_json(folder / f'{device}.json', 'device contract')
        if (contract.get('name') != device or not isinstance(row.get('spice_model'), str)
                or row['spice_model'] != contract.get('spice_model')
                or row.get('spice_wrapper') != contract.get('spice_wrapper')
                or (family != 'core' and not isinstance(row.get('spice_wrapper'), str))):
            raise QualificationError(f'{device}: SPICE model or wrapper differs from its device contract')
        if family == 'hvt':
            parent = device.removesuffix('_hvt') + '_core'
            if contract.get('interface_from') != parent:
                raise QualificationError(f'{device}: interface must come from {parent}')
            core_row = rows[parent]
            if row['nominal_v'] != core_row['nominal_v'] or row['max_v'] != row['nominal_v']:
                raise QualificationError(f'{device}: nominal supply must match {parent} and max_v must equal it')
        elif family == 'thkox':
            temperatures = ac_range.get('temperatures_C', {})
            bench = contract.get('bench', {})
            if (not isinstance(temperatures, dict) or not isinstance(bench, dict)
                    or [temperatures.get('fit'), temperatures.get('nominal')] != row['temperatures_c']
                    or bench.get('temperature_C') != temperatures.get('nominal')
                    or not row['nominal_v'] == row['max_v'] == bench.get('supply_V')):
                raise QualificationError(f'{device}: qualification limits differ from the thick-oxide contracts')
        check_libraries(root, device, row)
    return matrix


def require_qualified(device, *, corner, temperature_c, vdd_v, matrix=None):
    """Raise QualificationError unless the requested MOS operating point is qualified."""
    row = qualification_row(load_matrix() if matrix is None else matrix, device)
    if not isinstance(corner, str) or corner not in row['corners']:
        raise QualificationError(f'{device}: unqualified corner {corner!r}')
    if row['qualification_status'] == 'tt_nominal_only':
        temperatures = row['temperatures_c']
        if not finite_number(temperature_c) or temperature_c not in temperatures:
            raise QualificationError(f'{device}: temperature must be one of {temperatures} C')
        nominal = row['nominal_v']
        if not finite_number(vdd_v) or vdd_v != nominal:
            raise QualificationError(f'{device}: supply must be {nominal} V')
        return
    lower, upper = row['temperature_range_c']
    if not finite_number(temperature_c) or not lower <= temperature_c <= upper:
        raise QualificationError(f'{device}: temperature must be in [{lower}, {upper}] C')
    if not finite_number(vdd_v) or not 0 < vdd_v <= row['max_v']:
        raise QualificationError(f"{device}: supply must be in (0, {row['max_v']}] V")


def make_deck(device, row, library, temperature_c, signed_supply, length_nm):
    thick = device.endswith('_thkox')
    name = row['spice_wrapper'] if thick else row['spice_model']
    instance = 'Xdut' if thick else 'Mdut'
    step = math.copysign(STEP, signed_supply)
    return '\n'.join((
        'Predictive ZPDK45 MOS temperature probe',
        f'.lib "{library.as_posix()}" tt',
        f'.temp {temperature_c}',
        f'Vd d 0 {signed_supply:g}',
        'Vg g 0 0',
        'Vs s 0 0',
        f'{instance} d g s s {name} w=1u l={length_nm}n nf=1 m=1',
        '.control',
        'set wr_singlescale',
        'set wr_vecnames',
        'set numdgt=17',
        f'dc Vg 0 {signed_supply:g} {step:g}',
        f'wrdata {ANALYSIS} {" ".join(COLUMNS[1:])}',
        'quit',
        '.endc',
        '.end',
        '',
    ))


def read_transfer(path, signed_supply):
    lines = path.read_text(encoding='ascii').splitlines()
    steps = round(abs(signed_supply) / STEP)
    if not lines or tuple(lines[0].split()) != COLUMNS or len(lines) != steps + 2:
        raise ValueError(f'expected {steps + 1} DC samples with drain, source and gate currents')
    rows = []
    step = math.copysign(STEP, signed_supply)
    for index, line in enumerate(lines[1:]):
        values = tuple(map(float, line.split()))
        # Match the requested bias within the accumulated binary step error.
        if (len(values) != len(COLUMNS) or not all(map(math.isfinite, values))
                or not math.isclose(values[0], index * step, rel_tol=0, abs_tol=1e-12)):
            raise ValueError(f'invalid DC sweep sample {index}')
        rows.append(tuple(map(abs, values)))
    return tuple(zip(*rows, strict=True))


def measure(executable, directory, deck, signed_supply, length_nm):
    directory.mkdir()
    circuit = directory / 'probe.cir'
    circuit.write_text(deck, encoding='utf-8')
    log_path = directory / 'ngspice.log'
    result = dict(converged=False, error_summary='', ion_a=None, ioff_a=None, vth_v=None, returncode=None)
    try:
        proc = run_process([str(executable), '-n', '-Dno_spinit', '-b', circuit.name], cwd=directory,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                           text=True, errors='replace', timeout=DECK_TIMEOUT_S,
                           env=single_thread_env(extra={'LC_ALL': 'C'}))
    except subprocess.TimeoutExpired as exc:
        log_path.write_bytes(exc.stdout or b'')
        result['error_summary'] = f'ngspice timed out after {DECK_TIMEOUT_S} s'
        return result
    except OSError as exc:
        result['error_summary'] = f'ngspice could not start: {exc.strerror or type(exc).__name__}'
        log_path.write_text(result['error_summary'] + '\n', encoding='utf-8')
        return result
    log_path.write_text(proc.stdout, encoding='utf-8')
    result['returncode'] = proc.returncode
    path = directory / ANALYSIS
    verdict = convergence(proc.returncode, proc.stdout, [ANALYSIS] if path.is_file() else [], required=[ANALYSIS])
    if verdict['diagnostics']:
        result['error_summary'] = '\n'.join(line.strip() for line in verdict['diagnostics'])
        return result
    try:
        require_success(proc.returncode, proc.stdout)
        if verdict['verdict'] != 'PASS':
            raise ValueError(f'missing DC output {ANALYSIS}')
        vg, drain, source, gate = read_transfer(path, signed_supply)
        result.update(converged=True, ion_a=drain[-1], ioff_a=drain[0])
        # Use the shipped model grid's constant source-current extraction (100 nA * W/L).
        result['vth_v'] = crossing(vg, source, gate, 1e-7 * 1000 / length_nm)['vth']
    except (OSError, ValueError) as exc:
        result['error_summary'] = str(exc)
    return result


def meets_limits(row, supply):
    return (row['converged'] and row['returncode'] == 0 and not row['error_summary']
            and all(finite_number(row[key]) for key in ('ion_a', 'ioff_a', 'vth_v'))
            and 0 < row['ioff_a'] and row['ion_a'] > 1e3 * row['ioff_a']
            and 0.1 * supply < row['vth_v'] < 0.9 * supply)


def run(out=BUILD):
    """Run all typical-corner probes and publish their verdict and raw log locations."""
    matrix = load_matrix()
    executable, version = pinned_ngspice()
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='sweep-', dir=out))
    errors = []
    negative_control = True
    for device in ('nfet_hvt', 'pfet_hvt'):
        for corner, temperature in (('tt', 85), ('tt', 125), ('ss', 27)):
            try:
                require_qualified(device, corner=corner, temperature_c=temperature, vdd_v=1.0, matrix=matrix)
            except QualificationError:
                continue
            negative_control = False
            errors.append(f'qualification gate accepted the {device} {corner} {temperature} C negative control')

    diagnostics = {}
    core_trends = {}
    probe_libraries = {}
    for device, declaration in matrix['devices'].items():
        supply = declaration['nominal_v']
        signed_supply = -supply if device.startswith('p') else supply
        length_nm = 180 if device.endswith('_thkox') else 50
        library = library_sources(ROOT, device, 'tt', declaration['libraries']['tt'])[0]
        probe_libraries[device] = dict(path=library.relative_to(ROOT).as_posix(),
                                       sha256=sha256(library.read_bytes()).hexdigest())
        rows = {}
        for temperature in TEMPERATURES_C:
            try:
                require_qualified(device, corner='tt', temperature_c=temperature, vdd_v=supply, matrix=matrix)
            except QualificationError:
                qualified = False
            else:
                qualified = True
            case = work / f'{device}_{temperature}c'
            deck = make_deck(device, declaration, library, temperature, signed_supply, length_nm)
            row = measure(executable, case, deck, signed_supply, length_nm)
            row.update(qualified=qualified, log=(case / 'ngspice.log').relative_to(out).as_posix())
            if qualified and not meets_limits(row, supply):
                errors.append(f"{device} tt {temperature} C: {row['error_summary'] or 'DC limits failed'}")
            rows[temperature] = row

        reference = rows[27]['ioff_a']
        for row in rows.values():
            ioff = row['ioff_a']
            ratio = ioff / reference if ioff is not None and reference else None
            row['ioff_ratio_vs_27c'] = ratio if finite_number(ratio) else None
        diagnostics[device] = {str(temperature): row for temperature, row in rows.items()}

        if device.endswith('_core'):
            # Check every adjacent Vth slope, and the three specified leakage samples.
            if all(meets_limits(row, supply) for row in rows.values()):
                slopes = [(rows[high]['vth_v'] - rows[low]['vth_v']) / (high - low)
                          for low, high in zip(TEMPERATURES_C, TEMPERATURES_C[1:])]
                leakage_ordered = rows[-40]['ioff_a'] < rows[27]['ioff_a'] < rows[125]['ioff_a']
                core_trends[device] = dict(vth_slopes_v_per_c=slopes, leakage_ordered=leakage_ordered)
                if not leakage_ordered or not all(slope < 0 for slope in slopes):
                    errors.append(f'{device}: core temperature trends failed')

    result = dict(status='fail' if errors else 'pass', tool_versions={'ngspice': version},
                  corner='tt', temperatures_c=list(TEMPERATURES_C), negative_control_detected=negative_control,
                  probe_libraries=probe_libraries,
                  temperature_gap_diagnostics=diagnostics, core_temperature_trends=core_trends, errors=errors)
    write_json(work / 'result.json', result)
    (work / 'result.json').replace(out / 'result.json')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=BUILD, help='output directory for result.json and probe logs')
    args = parser.parse_args()
    try:
        result = run(args.out)
    except (OSError, QualificationError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'Could not run the qualification matrix: {exc}', file=sys.stderr)
        return 2
    for error in result['errors']:
        print(error, file=sys.stderr)
    print(f"{result['status']}: {args.out / 'result.json'}")
    return int(result['status'] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
