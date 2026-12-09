#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Publish and verify the version-isolated typical-corner temperature libraries."""
import argparse
from contextlib import contextmanager
import ctypes
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import sys
sys.dont_write_bytecode = True
from tempfile import TemporaryDirectory, gettempdir

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from checks.common import single_thread_env
from checks.models import qualification_matrix as qualification
from tools import temp_autofit as autofit
from tools import temp_qualification_diag as diagnostics

ROOT = Path(__file__).resolve().parents[1]
TARGETS = Path('models/targets/v21_temp')
PUBLICATION = Path('models/fit/v21_temp')
RECEIPT = 'publication-receipt.json'
MANIFEST = 'SHA256SUMS'
CURRENT_FITTER = 'tools/temp_autofit.py'
ORIGINAL_FITTER = 'tools/v21_temp_autofit.py'
STARTS, MAX_NFEV = 4, 30
NOMINAL = autofit.NOMINAL_C
DENSE_GRID = tuple(sorted({point / 2 for point in range(-80, 251, 5)} | set(range(20, 33))))
INVERTER_GRID = (-40, 27, 125)
FAMILIES = ('hvt', 'thkox')
FAMILY_BASE = {'hvt': 'models/lib/zpdk45_hvt.lib', 'thkox': 'models/fit/thkox/ac13/zpdk45_thkox.lib'}
BASE_PINS = {
    FAMILY_BASE['hvt']: '8c7365fbc70882e49ef89d01cc1eaa99d61b4209107fb0c01f67778eaf3a303a',
    FAMILY_BASE['thkox']: 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20',
    'models/lib/zpdk45_thkox.lib': 'c2a57ecfb229fb9d866404fc127c6dec0a3056ce94e22953cd98a6b33edaffb8',
    'models/lib/zpdk45_hvt_x.lib': '735e8b38b0c82cda2f95201237679a13f38b0a9587097fa2c3da864179902b34',
}
TARGET_MANIFEST_SHA256 = '9b135d50e788d7ecbdebb8c9f2f809c14e60ea2ffe6fcdc50029865d8ab2e511'


def library_name(family):
    return f'zpdk45_{family}.lib'


def fit_receipt(device):
    return f'{device}/fit-receipt.json'


ARTIFACTS = tuple(library_name(family) for family in FAMILIES) + tuple(map(fit_receipt, autofit.DEVICES))
TARGET_FILES = tuple(f'{device}.json' for device in autofit.DEVICES)


def regular_file_bytes(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'{path.name}: expected a regular file')
    return path.read_bytes()


def digest(path):
    return sha256(regular_file_bytes(path)).hexdigest()


def fitter_input(root, historical=False):
    path = root / CURRENT_FITTER
    if not historical:
        return {CURRENT_FITTER: dict(file_sha256=digest(path))}
    # The shipped fitter used the original diagnostics module name.
    data = regular_file_bytes(path)
    current = b'\nfrom tools import temp_qualification_diag as diagnostics\n'
    original = b'\nfrom tools import v21_temp_qualification_diag as diagnostics\n'
    if data.count(current) != 1:
        raise ValueError(f'{CURRENT_FITTER}: expected exactly one diagnostics import')
    return {ORIGINAL_FITTER: dict(file_sha256=sha256(data.replace(current, original, 1)).hexdigest())}


def manifest_bytes(directory, names):
    return ''.join(f'{digest(directory / name)}  {name}\n' for name in sorted(names)).encode('ascii')


def check_layout(directory, names):
    files = {directory / name for name in (*names, MANIFEST)}
    subdirs = {parent for path in files for parent in path.parents if parent.is_relative_to(directory)}
    if directory.is_symlink() or set(directory.rglob('*')) != files | (subdirs - {directory}):
        raise ValueError(f'{directory.name}: unexpected or missing publication files')
    if any(path.is_symlink() or not path.is_dir() for path in subdirs):
        raise ValueError(f'{directory.name}: expected regular publication directories')
    if any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError(f'{directory.name}: expected regular publication files')


def check_manifest(directory, names):
    check_layout(directory, names)
    if (directory / MANIFEST).read_bytes() != manifest_bytes(directory, names):
        raise ValueError(f'{directory.name}/{MANIFEST}: manifest or artifact SHA-256 mismatch')


def load_inputs(root):
    targets = root / TARGETS
    check_manifest(targets, TARGET_FILES)
    if digest(targets / MANIFEST) != TARGET_MANIFEST_SHA256:
        raise ValueError('frozen target manifest SHA-256 differs from the publication pin')
    for name, expected in BASE_PINS.items():
        if digest(root / name) != expected:
            raise ValueError(f'{name}: shipped base library SHA-256 mismatch')
    matrix = qualification.read_json(root / qualification.MATRIX_PATH, 'qualification matrix')
    inputs = {}
    for device in autofit.DEVICES:
        path = targets / f'{device}.json'
        spec = autofit.load_target_spec(path, digest(path))
        row = qualification.qualification_row(matrix, device)
        family = device.split('_', 1)[1]
        source = qualification.library_sources(root, device, 'tt', row['libraries']['tt'])[0]
        if spec['device'] != device or source != root / FAMILY_BASE[family]:
            raise ValueError(f'{device}: unexpected frozen target or shipped library binding')
        inputs[device] = (spec, row)
    return inputs


def read_receipt(path):
    data = json.loads(path.read_bytes(), object_pairs_hook=autofit._unique_object)
    if not isinstance(data, dict):
        raise ValueError(f'{path.name}: expected a JSON object')
    return data


def write_receipt(path, data):
    autofit._write_synced(path, (json.dumps(data, indent=2, allow_nan=False) + '\n').encode('ascii'))


def audit_libraries(directory, root, inputs, starts, max_nfev):
    audits = {}
    for family in FAMILIES:
        source = root / FAMILY_BASE[family]
        path = directory / library_name(family)
        base = source.read_bytes()
        unselected, expected = path.read_bytes(), base
        masked_base = base
        for device, (spec, row) in inputs.items():
            if not device.endswith('_' + family):
                continue
            receipt = read_receipt(directory / fit_receipt(device))
            versions = receipt.get('tool_versions')
            if (receipt.get('schema_version') != 1
                    or type(receipt.get('starts')) is not int or receipt['starts'] != starts
                    or type(receipt.get('max_nfev')) is not int or receipt['max_nfev'] != max_nfev
                    or receipt.get('target_spec_sha256') != spec['target_spec_sha256']
                    or receipt.get('base_library_sha256') != BASE_PINS[FAMILY_BASE[family]]
                    or not isinstance(versions, dict) or versions.get('ngspice') != autofit.NGSPICE_VERSION):
                raise ValueError(f'{device}: fit receipt provenance or settings mismatch')
            params = receipt.get('fitted_params')
            autofit._check_param_keys(params)
            bounds = spec['param_bounds']
            if params.keys() != bounds.keys() or any(
                    not lo <= autofit._number(params[key], key) <= hi for key, (lo, hi) in bounds.items()):
                raise ValueError(f'{device}: fitted parameters outside the frozen bounds')
            model = row['spice_model']
            audit = diagnostics.audit_model_temperature_params(path, model, length_nm=spec['length_nm'])
            if any(audit[key] != value for key, value in params.items()):
                raise ValueError(f'{device}: receipt/library parameter mismatch')
            candidate = autofit._render_candidate(base, model, params)
            if receipt.get('candidate_library_sha256') != sha256(candidate).hexdigest():
                raise ValueError(f'{device}: single-device candidate SHA-256 mismatch')
            if audit['tnom'] != NOMINAL or any(audit[key] for key in ('kt1l', 'kt2', 'uc1')):
                raise ValueError(f'{device}: invalid tnom or body-bias/length temperature term')
            minimum = max(target['vsat_zero_min_c']
                          for target in (spec['targets'] | spec['holdout_targets']).values())
            zero = audit['t_vsat_zero_c']
            if zero is None or zero < minimum:
                raise ValueError(f'{device}: Vsat reaches zero below the {minimum:g} C floor')
            unselected = autofit._without_updates(unselected, model, params)
            masked_base = autofit._without_updates(masked_base, model, params)
            expected = autofit._render_candidate(expected, model, params)
            audits[device] = audit
        if unselected != masked_base:
            raise ValueError(f'{family}: unselected-byte identity failed')
        if path.read_bytes() != expected:
            raise ValueError(f'{family}: combined library differs from the generated bytes')
    return audits


def exact_nominal(samples, baseline):
    nominal = samples[NOMINAL]
    if not diagnostics.dc_succeeded(baseline) or not diagnostics.dc_succeeded(nominal):
        raise ValueError('shipped and combined 27 C DC measurements must converge')
    if any(not baseline[field] for field in diagnostics.DC_FIELDS):
        raise ValueError('27 C baseline Ion, Ioff and Vth must be nonzero')
    if any(nominal[field] != baseline[field] for field in diagnostics.DC_FIELDS):
        delta = autofit._relative_dc_delta(nominal, baseline)
        raise ValueError(f'27 C relative DC delta {delta:.12g} is nonzero')
    return 0.0


def check_dense(samples):
    if set(samples) != set(DENSE_GRID):
        raise ValueError('incomplete dense temperature grid')
    failed = [(temp, samples[temp]['error_summary']) for temp in DENSE_GRID
              if not diagnostics.dc_succeeded(samples[temp])]
    if failed:
        temp, reason = failed[0]
        raise ValueError(f'dense sweep failed to converge at {temp:g} C: {reason}')
    for field in diagnostics.DC_FIELDS:
        values = [abs(samples[temp][field]) for temp in DENSE_GRID]
        direction = 1 if field == 'ioff_a' else -1
        for index, (low, high) in enumerate(zip(values, values[1:])):
            if direction * (high - low) <= 0:
                lo, hi = DENSE_GRID[index:index + 2]
                raise ValueError(f'dense sweep {field} is not strictly monotonic at {lo:g} to {hi:g} C')
    return dict(points=len(DENSE_GRID), low_c=DENSE_GRID[0], high_c=DENSE_GRID[-1],
                converged=len(DENSE_GRID), vsat_aborts=0, ion_decreasing=True, vth_decreasing=True,
                ioff_increasing=True)


def check_contract(probe, audit, samples, spec, baseline):
    gate = diagnostics.evaluate_requalification_gate(probe.device, audit, samples, supply_v=probe.supply_v,
                                                     dc_baseline=baseline)
    _, _, fit = autofit._target_metrics(samples, spec['fit_temperatures_c'], spec['targets'], audit)
    _, _, holdout = autofit._target_metrics(samples, spec['holdout_temperatures_c'], spec['holdout_targets'], audit)
    failed = {row['temperature_c']: row['failed_targets'] for row in fit + holdout if row['failed_targets']}
    if gate['status'] != 'pass' or gate['reasons'] or failed:
        raise ValueError(f'{probe.device}: contract verification failed: gate={gate["reasons"]}, targets={failed}')
    return fit, holdout, gate


def inverter_vm(spice, spec, library, temperature, work):
    family = spec['device'].split('_', 1)[1]
    supply = spec['supply_v']
    size = f"w={spec['width_nm']:g}n l={spec['length_nm']:g}n nf=1 m=1"
    instance, suffix = ('M', '') if family == 'hvt' else ('X', '_x')
    step = qualification.STEP
    table = work / 'inverter.dat'
    deck = work / 'inverter.cir'
    work.mkdir()
    deck.write_text('\n'.join((
        'Predictive ZPDK45 CMOS inverter',
        f'.lib "{library.as_posix()}" tt',
        f'.temp {temperature:g}',
        f'Vdd dd 0 {supply:g}',
        'Vin in 0 0',
        f'{instance}n out in 0 0 nfet_{family}{suffix} {size}',
        f'{instance}p out in dd dd pfet_{family}{suffix} {size}',
        '.control',
        'set wr_singlescale',
        'set wr_vecnames',
        'set numdgt=17',
        f'dc Vin 0 {supply:g} {step:g}',
        f'wrdata {table.name} v(out)',
        'quit',
        '.endc',
        '.end',
        '',
    )), encoding='utf-8')
    result = qualification.run_process(
        [str(spice), '-n', '-Dno_spinit', '-b', deck.name], cwd=work, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=qualification.DECK_TIMEOUT_S,
        env=single_thread_env(extra={'LC_ALL': 'C'}),
    )
    verdict = qualification.convergence(result.returncode, result.stdout, [table.name] if table.is_file() else [],
                                        required=[table.name])
    if verdict['verdict'] != 'PASS':
        raise ValueError(f'{family} inverter at {temperature:g} C did not converge: {verdict["diagnostics"]}')
    qualification.require_success(result.returncode, result.stdout)
    header, *lines = table.read_text(encoding='ascii').splitlines()
    if header.split() != ['v-sweep', 'v(out)'] or len(lines) != round(supply / step) + 1:
        raise ValueError(f'{family} inverter: incomplete DC transfer')
    differences = []
    for index, line in enumerate(lines):
        vin, vout = map(float, line.split())
        if not (math.isclose(vin, index * step, abs_tol=1e-12, rel_tol=0) and math.isfinite(vout)):
            raise ValueError(f'{family} inverter: invalid DC transfer sample {index}')
        differences.append((vin, vout - vin))
    crossings = [x0 + (x1 - x0) * d0 / (d0 - d1)
                 for (x0, d0), (x1, d1) in zip(differences, differences[1:]) if d0 >= 0 > d1]
    if (len(crossings) != 1 or not 0 < crossings[0] < supply
            or differences[0][1] <= 0 or differences[-1][1] >= 0):
        raise ValueError(f'{family} inverter at {temperature:g} C has no unique interior switching threshold')
    return crossings[0]


def check_inverters(directory, root, inputs, spice, work):
    results = {}
    for family in FAMILIES:
        spec = inputs[f'nfet_{family}'][0]
        library = directory / library_name(family)
        values = [inverter_vm(spice, spec, library, temp, work / f'{family}-{temp}')
                  for temp in INVERTER_GRID]
        shipped = root / FAMILY_BASE[family]
        nominal = inverter_vm(spice, spec, shipped, NOMINAL, work / f'{family}-base')
        if values[INVERTER_GRID.index(NOMINAL)] != nominal:
            raise ValueError(f'{family}: inverter switching threshold changed at 27 C')
        results[family] = dict(supply_v=spec['supply_v'], nominal_27c_delta_v=0.0,
                               switching_thresholds=[dict(temperature_c=temp, vm_v=vm)
                                                     for temp, vm in zip(INVERTER_GRID, values, strict=True)])
    return results


def live_metrics(directory, root, inputs, audits, work):
    spice = autofit._pinned_ngspice()
    devices = {}
    for device, (spec, row) in inputs.items():
        family = device.split('_', 1)[1]
        library = directory / library_name(family)
        source = root / FAMILY_BASE[family]
        probe = autofit.Probe(device, row, spice, spec['supply_v'], spec['length_nm'], spec['width_nm'])
        reference = work / f'{device}-nominal'
        reference.mkdir()
        baseline = autofit._measure(probe, source, (NOMINAL,), reference)[NOMINAL]
        fit_grid, holdout_grid = spec['fit_temperatures_c'], spec['holdout_temperatures_c']
        contract_grid = sorted(set(fit_grid + holdout_grid) | set(diagnostics.REQUIRED_TEMPERATURES))
        cases = work / device
        cases.mkdir()
        samples = autofit._measure(probe, library, sorted(set(DENSE_GRID) | set(contract_grid)), cases)
        delta = exact_nominal(samples, baseline)
        fit, holdout, gate = check_contract(probe, audits[device], {t: samples[t] for t in contract_grid},
                                            spec, baseline)
        receipt = read_receipt(directory / fit_receipt(device))
        if (receipt.get('fit_metrics') != fit or receipt.get('holdout_metrics') != holdout
                or receipt.get('gate_verdict') != gate or receipt.get('nominal_27c_max_rel_delta') != delta):
            raise ValueError(f'{device}: live contract results differ from the fit receipt')
        dense = check_dense({t: samples[t] for t in DENSE_GRID})
        devices[device] = dict(
            supply_v=probe.supply_v, length_nm=probe.length_nm, width_nm=probe.width_nm,
            nominal_27c_max_rel_delta=delta, t_vsat_zero_c=audits[device]['t_vsat_zero_c'],
            vsat_zero_min_c=spec['targets'][NOMINAL]['vsat_zero_min_c'], dense_sweep=dense,
            fit_temperatures_c=fit_grid, holdout_temperatures_c=holdout_grid, contract_temperatures_c=contract_grid,
            failed_targets=[], gate=dict(status=gate['status'], reasons=gate['reasons']),
            endpoint_ratios=[dict(temperature_c=temp, ion_ratio=diagnostics.sample_ratio(samples, temp, 'ion_a'),
                                  ioff_ratio=diagnostics.sample_ratio(samples, temp, 'ioff_a'))
                             for temp in (DENSE_GRID[0], DENSE_GRID[-1])],
        )
    return devices, check_inverters(directory, root, inputs, spice, work)


def publication_receipt(directory, root, inputs, devices, inverters, starts, max_nfev, *, historical_fitter=False):
    return dict(
        schema_version=1, model_release='2.1', corner='tt', nominal_temperature_c=NOMINAL,
        starts=starts, max_nfev=max_nfev, seed_indices=list(range(starts)),
        tool_versions=read_receipt(directory / fit_receipt(autofit.DEVICES[0]))['tool_versions'],
        omp_thread_limit=1,
        target_manifest_sha256=TARGET_MANIFEST_SHA256,
        fit_inputs={
            (TARGETS / f'{device}.json').as_posix(): dict(target_spec_sha256=spec['target_spec_sha256'])
            for device, (spec, _) in inputs.items()
        } | {
            qualification.MATRIX_PATH.as_posix(): dict(file_sha256=digest(root / qualification.MATRIX_PATH)),
        } | fitter_input(root, historical=historical_fitter),
        base_libraries={name: dict(base_library_sha256=value) for name, value in BASE_PINS.items()},
        artifacts={name: dict(file_sha256=digest(directory / name)) for name in sorted(ARTIFACTS)},
        devices=devices, inverters=inverters,
    )


@contextmanager
def directory_fd(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def needs_exchange(out, force):
    if not os.path.lexists(out):
        return False
    if not force:
        raise FileExistsError(f'{out}: publication already exists, use --force to replace it')
    if not out.is_symlink() and out.is_dir() and not any(out.iterdir()):
        return False
    check_layout(out, (*ARTIFACTS, RECEIPT))
    return True


def replace_publication(staged, out, force):
    with directory_fd(out.parent) as fd, directory_fd(staged.parent) as source_fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if needs_exchange(out, force):
            # Exchange complete directories in one operation even when the destination is nonempty.
            rename = ctypes.CDLL(None, use_errno=True).renameat2
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            rename.restype = ctypes.c_int
            rename_exchange = 2
            if rename(source_fd, os.fsencode(staged.name), fd, os.fsencode(out.name), rename_exchange):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), out)
        else:
            os.replace(staged.name, out.name, src_dir_fd=source_fd, dst_dir_fd=fd)
        os.fsync(source_fd)
        os.fsync(fd)


def publish(out, *, starts=STARTS, max_nfev=MAX_NFEV, jobs=1, allow_nondefault=False, force=False):
    if any(type(value) is not int or value < 1 for value in (starts, max_nfev, jobs)):
        raise ValueError('starts, max_nfev and jobs must be positive integers')
    if (starts, max_nfev) != (STARTS, MAX_NFEV) and not allow_nondefault:
        raise ValueError('production publication requires starts=4 and max_nfev=30')
    out = Path(out).absolute()
    needs_exchange(out, force)
    inputs = load_inputs(ROOT)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Keep temporary artifacts out of the source tree when the scratch space
    # and destination share a filesystem. An atomic rename cannot cross filesystems.
    stage_parent = None if os.stat(gettempdir()).st_dev == out.parent.stat().st_dev else out.parent
    with TemporaryDirectory(prefix='.v21-temperature-', dir=stage_parent) as stage, \
            TemporaryDirectory(prefix='v21-temperature-fit-') as scratch:
        staged = Path(stage) / 'publication'
        staged.mkdir()
        work = Path(scratch)
        libraries = {family: (ROOT / source).read_bytes() for family, source in FAMILY_BASE.items()}
        for device, (spec, row) in inputs.items():
            print(f'Fitting {device}', flush=True)
            receipt = autofit.fit_temperature_params(
                ROOT / TARGETS / f'{device}.json', target_spec_sha256=spec['target_spec_sha256'],
                out=work / device, starts=starts, max_nfev=max_nfev, jobs=jobs,
            )
            family = device.split('_', 1)[1]
            libraries[family] = autofit._render_candidate(libraries[family], row['spice_model'],
                                                         receipt['fitted_params'])
            (staged / device).mkdir()
            autofit._write_synced(staged / fit_receipt(device), (work / fit_receipt(device)).read_bytes())
        for family, data in libraries.items():
            autofit._write_synced(staged / library_name(family), data)
        audits = audit_libraries(staged, ROOT, inputs, starts, max_nfev)
        cases = work / 'combined'
        cases.mkdir()
        devices, inverters = live_metrics(staged, ROOT, inputs, audits, cases)
        write_receipt(staged / RECEIPT, publication_receipt(staged, ROOT, inputs, devices, inverters, starts, max_nfev))
        autofit._write_synced(staged / MANIFEST, manifest_bytes(staged, (*ARTIFACTS, RECEIPT)))
        for directory in [*(staged / device for device in inputs), staged, Path(stage)]:
            with directory_fd(directory) as fd:
                os.fsync(fd)
        replace_publication(staged, out, force)


def verify(directory, *, root=ROOT):
    directory, root = Path(directory).absolute(), Path(root).absolute()
    with directory_fd(directory.parent) as fd, TemporaryDirectory(prefix='v21-temperature-verify-') as scratch:
        fcntl.flock(fd, fcntl.LOCK_SH)
        inputs = load_inputs(root)
        check_manifest(directory, (*ARTIFACTS, RECEIPT))
        audits = audit_libraries(directory, root, inputs, STARTS, MAX_NFEV)
        recorded = read_receipt(directory / RECEIPT)
        fit_inputs = recorded.get('fit_inputs')
        expected = publication_receipt(directory, root, inputs, recorded.get('devices'),
                                       recorded.get('inverters'), STARTS, MAX_NFEV,
                                       historical_fitter=isinstance(fit_inputs, dict) and ORIGINAL_FITTER in fit_inputs)
        if recorded != json.loads(json.dumps(expected, allow_nan=False)):
            raise ValueError('publication receipt provenance or artifact SHA-256 mismatch')
        devices, inverters = live_metrics(directory, root, inputs, audits, Path(scratch))
        live = dict(expected, devices=devices, inverters=inverters)
        if recorded != json.loads(json.dumps(live, allow_nan=False)):
            raise ValueError('publication receipt differs from live verification metrics')
        return recorded


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('publish', allow_abbrev=False)
    create.add_argument('--out', type=Path, default=ROOT / PUBLICATION)
    create.add_argument('--jobs', type=int, default=1)
    create.add_argument('--starts', type=int, default=STARTS)
    create.add_argument('--max-nfev', type=int, default=MAX_NFEV)
    create.add_argument('--allow-nondefault', action='store_true')
    create.add_argument('--force', action='store_true')
    check = commands.add_parser('verify', allow_abbrev=False)
    check.add_argument('--out', type=Path, default=ROOT / PUBLICATION)
    args = parser.parse_args(argv)
    try:
        if args.command == 'publish':
            publish(args.out, starts=args.starts, max_nfev=args.max_nfev, jobs=args.jobs,
                    allow_nondefault=args.allow_nondefault, force=args.force)
        else:
            verify(args.out)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'{args.command}: {exc}', file=sys.stderr)
        return 1
    print(f'{args.command}: {args.out / RECEIPT}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
