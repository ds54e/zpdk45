# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Export and verify a sealed handoff for the routed SRAM controller SPEF."""

import argparse
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import shutil
import stat
import sys

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from checks.digital.sram_ctrl import physical, routed_power, routed_spef
from checks.digital.sram_ctrl.physical import reject_if
from generators.digital.flow.validate import MACRO_SCRIPTS, macro_plan
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.rcx import geometry, routed, spef
from generators.sram.verilog import render as render_model

MANIFEST = Path('handoff-manifest.json')
CLOCK_LIBRARY = Path('libs.ref/zpdk45_sram_clock')
QUALIFICATION = CLOCK_LIBRARY / 'qualification.json'
DRIVER_LIBERTIES = {f'zpdk45_clock_driver__{tag}__{mode}.lib'
                    for _, _, tag in physical.CORNERS.values() for mode in ('min', 'max')}
ROUTE_FILES = routed_spef.BINDINGS | routed.FLOW_FILES.keys() | routed.MACRO_FILES.keys() | {
    'flow.json', 'merge.json'}
PHYSICAL_FILES = {Path('result.json'), Path('macro-flow.json'), *(Path('route') / name for name in ROUTE_FILES)}
REQUIRED_FILES = {Path('result.json'), Path('physical/pdk') / QUALIFICATION,
                  *(Path('physical') / path for path in PHYSICAL_FILES),
                  *(Path(corner) / name for corner in routed_spef.CORNERS for name in routed.OUTPUTS)}


def reject_symlink_path(path):
    """Check the original path and its ancestors before resolving it."""
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError(f'Symlink in handoff path: {part}')


def _directory(path, *, may_be_absent=False):
    reject_symlink_path(path)
    path = Path(path).resolve()
    if not path.is_dir() and (not may_be_absent or path.exists()):
        raise ValueError(f'Expected a directory: {path}')
    return path


def _tree(root):
    """Inventory regular files and directories without following symlinks."""
    files, directories = set(), set()
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            relative = path.relative_to(root)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                directories.add(relative)
                pending.append(path)
            elif stat.S_ISREG(mode):
                files.add(relative)
            else:
                kind = 'Symlink' if stat.S_ISLNK(mode) else 'Special file'
                raise ValueError(f'{kind} in handoff tree: {relative}')
    return files, directories


def _require_files(files, required):
    missing = required - files
    if missing:
        raise ValueError('Missing required handoff paths: ' + ', '.join(sorted(map(str, missing))))


def _copy_files(source, target, files):
    for relative in sorted(files):
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, path, follow_symlinks=False)


def _script_files(macro, root):
    return {macro[key].relative_to(root) for key in MACRO_SCRIPTS}


def stage_physical(source, target, pdk):
    """Copy the bound route and its installed overlay into a fresh SPEF run."""
    files, _ = _tree(source)
    _require_files(files, PHYSICAL_FILES)
    binding = routed_spef.bind_physical(source, pdk)
    macro = macro_plan(source / 'macro-flow.json', source / 'pdk')
    required = PHYSICAL_FILES | _script_files(macro, source.resolve())
    _require_files(files, required)
    target.mkdir()
    try:
        _copy_files(source, target, required | {path for path in files if path.is_relative_to('pdk')})
        _tree(target)
        if routed_spef.bind_physical(target, pdk) != binding:
            raise ValueError('Physical binding changed while staging the routed SPEF input')
    except BaseException:
        shutil.rmtree(target)
        raise
    return binding


def _read_object(path):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f'Invalid JSON constant: {value}')

    def finite_float(value):
        number = float(value)
        if not isfinite(number):
            reject_constant(value)
        return number

    try:
        result = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                            parse_constant=reject_constant, parse_float=finite_float)
        reject_if(not isinstance(result, dict), 'Expected a JSON object')
    except ValueError as exc:
        raise ValueError(f'{path.name}: {exc}') from exc
    return result


def _digests(root, files):
    return {str(path): routed.digest(root / path) for path in sorted(files, key=str)}


def _check_qualification(kit, base, digests, liberty):
    receipt = _read_object(kit / QUALIFICATION)
    base_liberty = {path.name: base[str(path.relative_to(kit))]
                    for corner in physical.CORNERS for path in liberty.timing(corner)}
    candidates = {name: digests[str(Path('physical/pdk') / CLOCK_LIBRARY / 'liberty' / name)]
                  for name in DRIVER_LIBERTIES}
    observations = receipt['observations']
    if (receipt.get('master') != physical.DRIVER or receipt.get('wire_ff') != physical.WIRE_LIMIT_FF
            or receipt.get('base_liberty_sha256') != base_liberty or receipt.get('candidates') != candidates
            or len(observations) != len(physical.CORNERS)
            or {row['corner'] for row in observations} != physical.CORNERS.keys()
            or any(row['design']['violations'] != [] for row in observations)
            or any(physical.validate_rating((kit / CLOCK_LIBRARY / 'liberty' / name).read_text())
                   != physical.DRIVER_RATING_FF for name in candidates)):
        raise ValueError('Clock driver qualification differs from the bound overlay or allocated envelope')


def _check_corners(root, route, binding, summaries, digests):
    units, nets = physical.read_geometry((route / 'geometry.tsv').read_text())
    reject_if(nets.keys() & routed_spef.SUPPLIES, 'Unexpected supply net in the bound signal geometry')
    inventory = spef.Inventory(physical.TOP, {
        name: spef.LogicalNet(geometry.KINDS[net.kind], tuple(
            spef.Terminal(pin, row.direction, row.master or None) for pin, row in net.pins.items()))
        for name, net in nets.items()
    } | {name: spef.LogicalNet('pg', ()) for name in physical.SUPPLIES})
    terminals = routed_spef.terminal_inventory(inventory)
    caps, corner_digests = [], {}
    for name in routed_spef.CORNERS:
        folder = root / name
        receipt = _read_object(folder / 'extraction.json')
        digest = digests[f'{name}/routed.spef']
        if receipt.get('spef_sha256') != digest or summaries[name].get('spef_sha256') != digest:
            raise ValueError(f'Raw SPEF SHA-256 differs from the receipt or result: {name}/routed.spef')
        _, decoded = routed_power.load_spef(folder, inventory, binding, name, summaries[name])
        routed_spef.check_network(decoded, terminals)
        if (receipt['units']['dbu_per_micron'] != units
                or {net: set(pins) for net, pins in receipt['electrical_pin_locations'].items()}
                != {net: set(pins) for net, pins in terminals.items()}):
            raise ValueError(f'Extraction pin locations or units differ at {name}')
        caps.append(decoded.wires[physical.DRIVER_NET].total)
        corner_digests[name] = digest
    low, typ, high = caps
    reject_if(not 0 < low < typ < high, 'Expected min < typ < max extracted clock wire capacitance')
    for name, cap in zip(routed_spef.CORNERS, caps, strict=True):
        if summaries[name]['clock']['wire_ff'] != float(cap * routed_spef.FF):
            raise ValueError(f'Clock wire capacitance differs from the SPEF result at {name}')
    return corner_digests


def _manifest(root, pdk, files, *, listed=None):
    _require_files(files, REQUIRED_FILES)
    source = root / 'physical'
    route, kit = source / 'route', source / 'pdk'
    kit_prefix = kit.relative_to(root)
    try:
        base = _digests(pdk, _tree(pdk)[0])
        macro = macro_plan(source / 'macro-flow.json', kit)
        if tuple(macro[key] for key in ('instance', 'master', 'driver_instance', 'driver', 'driver_net')) != (
                physical.INSTANCE, physical.MASTER, physical.DRIVER_INSTANCE, physical.DRIVER, physical.DRIVER_NET):
            raise ValueError('Unexpected SRAM controller macro or clock driver declaration')
        contract = physical.resolve_member(macro['master'])
        library = Path(contract.data['library'])
        contract_file = library / 'macro.json'
        behavior = library / 'verilog' / f'{macro["master"]}.v'
        overlay = {*(path.relative_to(kit) for key in routed.MACRO_VIEWS for path in macro[key]),
                   contract_file, behavior, QUALIFICATION,
                   *(CLOCK_LIBRARY / 'liberty' / name for name in DRIVER_LIBERTIES)}
        required = (REQUIRED_FILES | _script_files(macro, root)
                    | {kit_prefix / path for path in set(map(Path, base)) | overlay})
        _require_files(files, required)
        if listed is not None and files != required | {MANIFEST}:
            raise ValueError('Unexpected handoff paths: ' + ', '.join(sorted(map(str, files - required - {MANIFEST}))))
        digests = _digests(root, required)
        if listed is not None:
            for name, digest in digests.items():
                if listed[name] != digest:
                    raise ValueError(f'Handoff file SHA-256 differs: {name}')
        if any(digests[f'{kit_prefix}/{path}'] != digest for path, digest in base.items()):
            raise ValueError('The physical overlay differs from the selected installed kit')

        binding = routed_spef.bind_physical(source, pdk)
        _, flow_sha, _, physical_sha = binding
        report = _read_object(source / 'result.json')
        if (digests[str(kit_prefix / contract_file)] != contract.sha256
                or report.get('contract_sha256') != contract.sha256):
            raise ValueError('SRAM macro.json SHA-256 differs from the resolved contract or physical result')
        if digests[str(kit_prefix / behavior)] != sha256(render_model(contract).encode('ascii')).hexdigest():
            raise ValueError('SRAM behavioral Verilog differs from the generated model')
        result = _read_object(root / 'result.json')
        hashes, summaries = result['sha256'], result['corners']
        if (result.get('status') != 'pass' or result.get('provenance') != 'physical_route_only'
                or hashes['physical_result'] != physical_sha or hashes['flow_receipt'] != flow_sha
                or hashes['route'] != report['digest'] or summaries.keys() != routed_spef.CORNERS.keys()
                or hashes['constraints'] != routed.digest(physical.functional.SDC)
                or hashes['tool_lock'] != routed.digest(routed_spef.TOOL_LOCK)
                or result['physical'] != {key: report[key] for key in ('drc', 'expanded_lvs', 'controls')}):
            raise ValueError('Expected a passing three-corner routed controller SPEF result with matching bindings')
        liberty = read_libraries(kit / LIBERTY_PATH)
        libraries = liberty.timing('tt') + tuple(macro['liberty_min'] + macro['liberty_max'])
        if hashes['liberty'] != _digests(kit, {path.relative_to(kit) for path in libraries}):
            raise ValueError('Liberty digests differ from the routed SPEF result')
        _check_qualification(kit, base, digests, liberty)
        corners = _check_corners(root, route, binding, summaries, digests)
    except (AttributeError, KeyError, OSError, TypeError) as exc:
        raise ValueError(f'Invalid routed SPEF handoff: {exc}') from exc

    # The installed kit identity hashes its canonical relative-path digest map.
    return dict(schema_version=1, top=physical.TOP, master=physical.MASTER, driver=physical.DRIVER,
                pdk_sha256=sha256(routed.json_text(base).encode('utf-8')).hexdigest(),
                flow_receipt_sha256=flow_sha, physical_result_sha256=physical_sha,
                spef_result_sha256=digests['result.json'],
                clock_driver_qualification_sha256=digests[str(Path('physical/pdk') / QUALIFICATION)],
                corner_spef_sha256=corners, files=digests)


def verify_handoff(handoff_dir, pdk):
    """Return the manifest after checking the exact inventory and route bindings."""
    handoff_dir, pdk = _directory(handoff_dir), _directory(pdk)
    files, directories = _tree(handoff_dir)
    _require_files(files, REQUIRED_FILES | {MANIFEST})
    manifest = _read_object(handoff_dir / MANIFEST)
    listed = manifest.get('files')
    version = manifest.get('schema_version')
    if type(version) is not int or version != 1 or not isinstance(listed, dict):
        raise ValueError('Invalid handoff manifest schema or file inventory')
    actual = set(map(str, files - {MANIFEST}))
    if listed.keys() - actual:
        raise ValueError('Missing manifest paths: ' + ', '.join(sorted(listed.keys() - actual)))
    if actual - listed.keys():
        raise ValueError('Unexpected handoff paths: ' + ', '.join(sorted(actual - listed.keys())))
    expected_dirs = {parent for path in files for parent in path.parents} - {Path('.')}
    if directories != expected_dirs:
        raise ValueError('Unexpected handoff directories: ' +
                         ', '.join(sorted(map(str, directories - expected_dirs))))
    reject_if(list(listed) != sorted(listed), 'Handoff manifest file paths must be sorted')
    expected = _manifest(handoff_dir, pdk, files, listed=listed)
    reject_if(manifest != expected, 'Handoff manifest metadata differs from the verified inputs')
    return manifest


def export_handoff(spef_dir, out, pdk):
    """Validate the source and atomically publish only its required handoff files."""
    spef_dir, pdk, out = _directory(spef_dir), _directory(pdk), _directory(out, may_be_absent=True)
    if any(out.is_relative_to(path) or path.is_relative_to(out) for path in (spef_dir, pdk)):
        raise ValueError('Output and input directories must be separate')
    reject_if(out.exists() and any(out.iterdir()), 'Output directory must be empty')
    manifest = _manifest(spef_dir, pdk, _tree(spef_dir)[0])
    temp = out.parent / f'.spef-handoff-{os.getpid()}'
    reject_if(temp == out, 'Output path collides with the handoff staging directory')
    out.parent.mkdir(parents=True, exist_ok=True)
    temp.mkdir()
    try:
        _copy_files(spef_dir, temp, map(Path, manifest['files']))
        (temp / MANIFEST).write_text(routed.json_text(manifest), encoding='utf-8')
        verify_handoff(temp, pdk)
        _directory(out, may_be_absent=True)
        os.replace(temp, out)
    except BaseException:
        shutil.rmtree(temp)
        raise
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export', allow_abbrev=False)
    export.add_argument('--pdk', required=True, type=Path)
    export.add_argument('--spef-dir', required=True, type=Path)
    export.add_argument('--out', required=True, type=Path)
    verify = commands.add_parser('verify', allow_abbrev=False)
    verify.add_argument('--pdk', required=True, type=Path)
    verify.add_argument('--handoff-dir', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'export':
            manifest = export_handoff(args.spef_dir, args.out, args.pdk)
        else:
            manifest = verify_handoff(args.handoff_dir, args.pdk)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
    print(f'{args.command}: {len(manifest["files"]) + 1} files including the manifest for {manifest["top"]}')


# This entry point is an artifact utility outside the registered EDA checks.
if globals() is vars(sys.modules['__main__']):
    main()
