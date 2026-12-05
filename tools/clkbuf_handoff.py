# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build, export and verify a sealed CLKBUF_X4 handoff."""

import argparse
from contextlib import contextmanager
import ctypes
import errno
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory, mkdtemp

from env.python_requirement import require_python

require_python()

from checks.common import ROOT
from checks.digital.sram_ctrl import physical
from checks.digital.sram_ctrl.routed_power import power_payload
from checks.liberty.sram_clock_views import validate_rating
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx.routed import json_text
from generators.digital.stdcells.generate import build as build_cell, cdl

MASTER = physical.DRIVER
WIRE_FF = physical.WIRE_LIMIT_FF
RATING_FF = physical.DRIVER_RATING_FF
MANIFEST = Path('handoff-manifest.json')
QUALIFICATION = Path('qualification.json')
PHYSICAL_RESULT = Path('physical/result.json')
PHYSICAL_VIEWS = {kind: Path('physical/pdk') / LIBERTY_PATH.parent / kind / f'{MASTER}.{kind}'
                  for kind in ('gds', 'lef', 'cdl')}
MODES = ('min', 'max')
TIMING_NAMES = {corner: {mode: f'zpdk45_clock_driver__{tag}__{mode}.lib' for mode in MODES}
                for corner, (_, _, tag) in CORNERS.items()}
TIMING_VIEWS = {name: Path('liberty') / name for names in TIMING_NAMES.values() for name in names.values()}
BASE_LIBERTY_NAMES = {f'zpdk45_std__{tag}__{mode}.lib' for _, _, tag in CORNERS.values() for mode in MODES}
PAYLOAD = {QUALIFICATION, PHYSICAL_RESULT, *PHYSICAL_VIEWS.values(), *TIMING_VIEWS.values()}
INVENTORY = PAYLOAD | {MANIFEST}
DIRECTORIES = {parent for path in INVENTORY for parent in path.parents} - {Path('.')}
BUILD_EVIDENCE = {PHYSICAL_RESULT, Path('electrical/result.json'), Path('grid/summary.json')}
POWER_RECORD = Path('power-record.json')
POWER_GROUPS = {'power_lut_template', 'leakage_power', 'internal_power'}
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# A FIFO could replace the inspected file before open.
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
RENAME_NOREPLACE = 1


def _mode(path):
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f'Cannot inspect path {path}: {exc}') from exc


def _path(path):
    path = Path(path).absolute()
    normalized = Path('/') / os.path.normpath(path).lstrip('/')
    for candidate in (path, normalized):
        for part in (*reversed(candidate.parents), candidate):
            mode = _mode(part)
            if mode is not None and stat.S_ISLNK(mode):
                raise ValueError(f'Symlink in handoff path: {part}')
    # Keep the checked lexical path. The descriptor walk also refuses links introduced after this check.
    return normalized


def _directory(path):
    path = _path(path)
    mode = _mode(path)
    if mode is None or not stat.S_ISDIR(mode):
        raise ValueError(f'Expected a directory: {path}')
    return path


def _separate(path, inputs):
    if any(path.is_relative_to(other) or other.is_relative_to(path) for other in inputs):
        raise ValueError(f'Output and input directories must be separate: {path}')


def _output(path, inputs):
    path = _path(path)
    if _mode(path) is not None:
        raise ValueError(f'Output already exists: {path}')
    _separate(path, inputs)
    return path


@contextmanager
def _directory_fd(path, *, create=False):
    fd = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_tree(root_fd):
    """Capture each regular file from the directory entry that was inspected."""
    files, directories = {}, set()

    def walk(directory_fd, prefix):
        for name in os.listdir(directory_fd):
            relative = prefix / name
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(info.st_mode)
            if not (is_dir or stat.S_ISREG(info.st_mode)):
                kind = 'Symlink' if stat.S_ISLNK(info.st_mode) else 'Special file'
                raise ValueError(f'{kind} in handoff tree: {relative}')
            try:
                fd = os.open(name, DIRECTORY_FLAGS if is_dir else FILE_FLAGS, dir_fd=directory_fd)
            except OSError as exc:
                raise ValueError(f'Cannot open inspected handoff path {relative}: {exc}') from exc
            try:
                opened = os.fstat(fd)
                expected_type = stat.S_ISDIR if is_dir else stat.S_ISREG
                if not expected_type(opened.st_mode) or not os.path.samestat(info, opened):
                    raise ValueError(f'Handoff path changed during capture: {relative}')
                if is_dir:
                    directories.add(relative)
                    walk(fd, relative)
                else:
                    with open(fd, 'rb', closefd=False) as stream:
                        files[relative] = stream.read()
            finally:
                os.close(fd)

    walk(root_fd, Path('.'))
    return files, directories


def _tree(path):
    with _directory_fd(path) as fd:
        return _read_tree(fd)


def _require_files(files, required):
    if missing := required - files.keys():
        raise ValueError('Missing required handoff paths: ' + ', '.join(sorted(map(str, missing))))


def _read_object(files, path):
    def unique(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f'Duplicate JSON key: {key}')
            fields[key] = value
        return fields

    def invalid_number(value):
        raise ValueError(f'Nonfinite JSON number: {value}')

    def finite_float(value):
        number = float(value)
        if not isfinite(number):
            invalid_number(value)
        return number

    try:
        value = json.loads(files[path].decode('utf-8'), object_pairs_hook=unique,
                           parse_constant=invalid_number, parse_float=finite_float)
        if not isinstance(value, dict):
            raise ValueError('Expected a JSON object')
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{path.name}: {exc}') from exc
    return value


def _timing_ast(group):
    group.groups[:] = [child for child in group.groups if child.name not in POWER_GROUPS]
    for child in group.groups:
        _timing_ast(child)
    return group


def _check_timing(raw, name, corner, mode):
    text = raw.decode('ascii')
    library = parse(text)
    voltage, temperature, tag = CORNERS[corner]
    conditions = library.children('operating_conditions')
    expected = (1, voltage, temperature)
    if (tuple(float(library.attrs[key]) for key in ('nom_process', 'nom_voltage', 'nom_temperature')) != expected
            or library.attrs.get('default_operating_conditions') != corner
            or [group.args for group in conditions] != [(corner,)]
            or tuple(float(conditions[0].attrs[key]) for key in ('process', 'voltage', 'temperature')) != expected):
        raise ValueError(f'Clock driver Liberty operating conditions differ for {corner}: {name}')
    # Native qualification emits this alternate spelling for the same corner and mode.
    native_name = f'zpdk45_std__{tag}__sram_clock__{mode}'
    if library.args not in ((Path(name).stem,), (native_name,)):
        raise ValueError(f'Clock driver Liberty library identity differs: {name}')
    if [cell.args for cell in library.children('cell')] != [(MASTER,)]:
        raise ValueError(f'Expected exactly one {MASTER} cell in clock driver Liberty: {name}')
    if validate_rating(text) != RATING_FF:
        raise ValueError(f'Clock driver load rating differs from {RATING_FF} fF: {name}')
    return library


def _check_power(files, qualification_sha, timing, parents):
    _require_files(files, {POWER_RECORD, *map(Path, timing)})
    record = _read_object(files, POWER_RECORD)
    if record.get('qualification_sha256') != qualification_sha:
        raise ValueError('Power-view qualification SHA-256 differs')
    entries = record['files']
    if entries.keys() != timing.keys():
        raise ValueError('Power-view record differs from the required corner and mode inventory')
    candidates = {}
    for name, timing_sha in timing.items():
        if entries[name]['timing_sha256'] != timing_sha:
            raise ValueError(f'Power-view timing parent SHA-256 differs: {name}')
        raw = files[Path(name)]
        if sha256(raw).hexdigest() != entries[name]['candidate_sha256']:
            raise ValueError(f'Power-view candidate SHA-256 differs: {name}')
        candidates[name] = parse(raw.decode('ascii'))
    for corner, names in TIMING_NAMES.items():
        payloads = []
        for name in names.values():
            library = candidates[name]
            payloads.append((library.children('power_lut_template'),
                             [(cell.args, power_payload(cell)) for cell in library.children('cell')]))
        if payloads[0] != payloads[1]:
            raise ValueError(f'Minimum and maximum Liberty power payloads differ at {corner}')
        for name in names.values():
            if _timing_ast(candidates[name]) != _timing_ast(parents[name]):
                raise ValueError(f'Power view changes its qualified timing AST: {name}')


def _write_files(root, files):
    for relative, raw in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


def _manifest(files, directories, pdk, power):
    _require_files(files, PAYLOAD)
    if {path for path in files if path.is_relative_to('liberty')} != set(TIMING_VIEWS.values()) or any(
            path != Path('liberty') and path.is_relative_to('liberty') for path in directories):
        raise ValueError('Unexpected paths in the qualified timing views')

    try:
        qualification = _read_object(files, QUALIFICATION)
        receipt = _read_object(files, PHYSICAL_RESULT)
        base = {path: sha256(raw).hexdigest() for path, raw in pdk.items()}
        base_liberty = {path.name: sha for path, sha in base.items()
                        if path.parent == LIBERTY_PATH and path.suffix == '.lib'}
        if base_liberty.keys() != BASE_LIBERTY_NAMES or qualification.get('base_liberty_sha256') != base_liberty:
            raise ValueError('Clock driver base Liberty SHA-256 map differs from the installed kit')
        observations = qualification['observations']
        if (len(observations) != len(CORNERS) or any(row['design']['violations'] != [] for row in observations)
                or type(qualification['wire_ff']) not in (int, float)):
            raise ValueError('Clock driver qualification differs from the allocated envelope')
        with TemporaryDirectory(prefix='clkbuf-verify-') as snapshot:
            root = Path(snapshot)
            _write_files(root, {path: files[path] for path in PAYLOAD})
            _write_files(root / 'installed-pdk',
                         {LIBERTY_PATH / name: pdk[LIBERTY_PATH / name] for name in base_liberty})
            physical.qualified_driver(root, base)
        fields = dict(master=MASTER, tapped_drc='pass', lvs='match', junction_geometry='match', truth_table='pass')
        if any(receipt.get(key) != value for key, value in fields.items()):
            raise ValueError('Clock driver physical result must report passing DRC, LVS, junction geometry and logic')
        digests = {path.as_posix(): sha256(files[path]).hexdigest() for path in PAYLOAD}
        netlist_sha = digests[PHYSICAL_VIEWS['cdl'].as_posix()]
        if netlist_sha != sha256(cdl(build_cell(MASTER)).encode('utf-8')).hexdigest():
            raise ValueError('Clock driver CDL differs from the generated netlist')

        timing = {name: digests[path.as_posix()] for name, path in TIMING_VIEWS.items()}
        if qualification.get('candidates') != timing:
            raise ValueError('Qualified timing-view SHA-256 map differs from the Liberty files')
        parents = {name: _check_timing(files[TIMING_VIEWS[name]], name, corner, mode)
                   for corner, names in TIMING_NAMES.items() for mode, name in names.items()}
        qualification_sha = digests[QUALIFICATION.as_posix()]
        if power is not None:
            _check_power(power, qualification_sha, timing, parents)
    except (AttributeError, IndexError, KeyError, OSError, RecursionError, TypeError) as exc:
        raise ValueError(f'Invalid clock-driver handoff: {exc}') from exc

    pdk_sha = sha256(json_text({path.as_posix(): sha for path, sha in base.items()}).encode('utf-8')).hexdigest()
    return dict(schema_version=1, master=MASTER, wire_ff=WIRE_FF, driver_rating_ff=RATING_FF,
                pdk_sha256=pdk_sha, qualification_sha256=qualification_sha,
                physical_result_sha256=digests[PHYSICAL_RESULT.as_posix()], netlist_sha256=netlist_sha,
                timing_views_sha256=timing, files=digests)


def _sealed_manifest(files, directories):
    _require_files(files, INVENTORY)
    if files.keys() != INVENTORY or directories != DIRECTORIES:
        raise ValueError('Unexpected paths in the sealed handoff')
    return _read_object(files, MANIFEST)


def verify_handoff(handoff_dir, pdk, *, power_dir=None):
    """Return the manifest after verifying the exact inventory and its evidence."""
    root, pdk = _directory(handoff_dir), _directory(pdk)
    power = _tree(_directory(power_dir))[0] if power_dir is not None else None
    files, directories = _tree(root)
    manifest = _sealed_manifest(files, directories)
    expected = _manifest(files, directories, _tree(pdk)[0], power)
    if manifest != expected or files[MANIFEST] != json_text(expected).encode('utf-8'):
        raise ValueError('Handoff manifest differs from the verified inputs or canonical JSON')
    return manifest


def _rename_noreplace(parent_fd, staged_name, out_name):
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, 'Atomic handoff publication requires renameat2')
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    if renameat2(parent_fd, os.fsencode(staged_name), parent_fd, os.fsencode(out_name), RENAME_NOREPLACE) != 0:
        error = ctypes.get_errno()
        if error in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(error, 'Output already exists', out_name)
        raise OSError(error, os.strerror(error), out_name)


def export_handoff(source, out, pdk, *, power_dir=None):
    """Verify native qualification output and publish a fresh, sealed handoff."""
    return _export_handoff(source, out, pdk, power_dir)


def _export_handoff(source, out, pdk, power_dir, *, reuse=False):
    source, pdk = _directory(source), _directory(pdk)
    power = _directory(power_dir) if power_dir is not None else None
    inputs = (source, pdk) if power is None else (source, pdk, power)
    out = _output(out, inputs)
    files, directories = _tree(source)
    if reuse:
        _check_reuse(files)
    manifest = _manifest(files, directories, _tree(pdk)[0], _tree(power)[0] if power is not None else None)
    sealed = {path: files[path] for path in PAYLOAD} | {MANIFEST: json_text(manifest).encode('utf-8')}
    with _directory_fd(out.parent, create=True) as parent_fd:
        # Anchor staging and its cleanup to the same parent used by renameat2.
        with TemporaryDirectory(prefix='.clkbuf-handoff-', dir=f'/proc/self/fd/{parent_fd}') as stage:
            temp = Path(stage)
            fd = os.open(temp.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                _write_files(Path(f'/proc/self/fd/{fd}'), sealed)
                staged, staged_dirs = _read_tree(fd)
                if _sealed_manifest(staged, staged_dirs) != manifest or staged != sealed:
                    raise ValueError('Staged handoff differs from its verified bytes')
                _rename_noreplace(parent_fd, temp.name, out.name)
            finally:
                os.close(fd)
    return manifest


def _check_reuse(files):
    _require_files(files, BUILD_EVIDENCE | {QUALIFICATION})
    recorded = _read_object(files, QUALIFICATION).get('evidence_sha256')
    expected = {path.as_posix(): sha256(files[path]).hexdigest() for path in BUILD_EVIDENCE}
    if recorded != expected:
        raise ValueError('Reused work evidence SHA-256 map differs from qualification')
    for path in BUILD_EVIDENCE:
        _read_object(files, path)


def build_handoff(pdk, out, *, work=None, reuse_work=None, wire_ff=WIRE_FF):
    """Run the native qualification stages or reuse their bound evidence."""
    pdk = _path(pdk)
    if pdk != ROOT / 'build/pdk':
        raise ValueError('build requires --pdk ROOT/build/pdk because the native stages read that installed kit')
    _directory(pdk)
    if wire_ff != WIRE_FF:
        raise ValueError(f'CLKBUF_X4 qualification requires --wire-ff {WIRE_FF}')
    if work is not None and reuse_work is not None:
        raise ValueError('Select one of --work and --reuse-work')
    out = _output(out, (pdk,))
    if reuse_work is not None:
        work = _directory(reuse_work)
        _output(out, (work,))
    else:
        if work is None:
            work = Path(mkdtemp(prefix='clkbuf-work-', dir=ROOT / 'build'))
        else:
            work = _path(work)
            _separate(work, (pdk, out))
            work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise ValueError('Build requires an empty --work directory. Use --reuse-work for completed work.')

        from checks.cells.candidates.sram_clock_physical import physical as qualify_physical
        from checks.liberty.sram_clock_electrical import driven_sram
        from checks.liberty.sram_clock_grid import collect
        from checks.liberty.sram_clock_qualification import qualify_clock

        qualify_physical(work / 'physical')
        driven_sram(work / 'electrical', wire_ff)
        collect(work / 'grid', wire_ff)
        qualify_clock(work, wire_ff)
    _export_handoff(work, out, pdk, None, reuse=reuse_work is not None)
    return verify_handoff(out, pdk)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    build = subcommands.add_parser('build', help='run native qualification and export a handoff')
    export = subcommands.add_parser('export', help='seal existing qualification output')
    verify = subcommands.add_parser('verify', help='verify a sealed handoff')
    for command in (build, export, verify):
        command.add_argument('--pdk', type=Path, required=True)
    for command in (build, export):
        command.add_argument('--out', type=Path, required=True)
    for command in (export, verify):
        command.add_argument('--power-dir', type=Path)
    scratch = build.add_mutually_exclusive_group()
    scratch.add_argument('--work', type=Path)
    scratch.add_argument('--reuse-work', type=Path)
    build.add_argument('--wire-ff', type=float, default=WIRE_FF)
    export.add_argument('--source', type=Path, required=True)
    verify.add_argument('--handoff-dir', type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == 'build':
            manifest = build_handoff(args.pdk, args.out, work=args.work, reuse_work=args.reuse_work,
                                     wire_ff=args.wire_ff)
        elif args.command == 'export':
            manifest = export_handoff(args.source, args.out, args.pdk, power_dir=args.power_dir)
        else:
            manifest = verify_handoff(args.handoff_dir, args.pdk, power_dir=args.power_dir)
        manifest_sha = sha256(json_text(manifest).encode('utf-8')).hexdigest()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f'clkbuf_handoff: {exc}', file=sys.stderr)
        return 2
    print(f'PASS: {len(manifest["files"]) + 1} files, qualification_sha256={manifest["qualification_sha256"]}, '
          f'{MANIFEST} SHA-256={manifest_sha}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
