# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the four single-die checks and verify a sealed handoff."""

import argparse
from contextlib import contextmanager, redirect_stderr
import ctypes
import errno
import fcntl
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from unittest.mock import patch
from uuid import uuid4

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

ROOT = Path(__file__).resolve().parents[1]
SUMMARY = 'closure-summary.json'
MANIFEST = 'closure-manifest.json'
RECEIPT = 'result.json'
FLOORPLAN = ('floorplan.gds',)
PHYSICAL = ('top.gds', 'top.cdl', 'placement.json', 'reference.cdl')
STAGE_FILES = {'floorplan': FLOORPLAN, 'die_lvs': PHYSICAL, 'power_ir': (), 'ldo_coupled': ()}
PAYLOAD = frozenset({SUMMARY, *(f'{stage}/{name}' for stage, names in STAGE_FILES.items()
                                for name in (RECEIPT, *names))})
TELEMETRY = {'work', 'wall_seconds', 'peak_rss_kib', 'assembly_wall_seconds', 'assembly_peak_rss_kib'}
DEVICE_CLASSES = {'nfet_core', 'pfet_core', 'nfet_thkox', 'pfet_thkox', 'res_poly', 'cap_mom', 'dio_np', 'dio_pn'}
GRID_CONTROLS = {'narrow_trunk': 'ir_drop', 'starved_via': 'via_count', 'missed_contact': 'pad_contact',
                 'cross_domain_short': 'domain_isolation'}
PHYSICAL_DIGESTS = {'top.gds': 'top.gds', 'top.cdl': 'top.cdl',
                    'reference.cdl': 'reference_cdl', 'placement.json': 'placement_json'}
CHECKOUT_FILES = (
    'examples/mixed/single_die/pin_plan.toml',
    'examples/mixed/single_die/reference.cdl',
    'checks/digital/ramp/check.py',
    'checks/examples/ldo/spec.json',
    'checks/examples/ldo/measure.py',
    'examples/analog/design/comparator.json',
    'examples/analog/ldo/bench.py',
    'examples/analog/ldo/design.json',
    'examples/digital/ramp_ctrl/ramp_ctrl.v',
    'examples/digital/ramp_ctrl/ramp_ctrl.sdc',
    'generators/pex/corners.py',
    'generators/pex/extract.py',
    'generators/pex/layout_ports.py',
    'generators/pex/layout_rc.py',
    'generators/pex/rules.json',
    # Native LDO extraction checks the section cache qualification against these sources.
    'generators/pex/coefficients.py',
    'generators/pex/field_solver.py',
    'generators/pex/qualification.json.gz',
    'generators/pex/section_store.py',
    'generators/sram/macro.json',
    'models/lib/zpdk45_corner.lib',
    'models/lib/zpdk45_mc.lib',
    'models/lib/zpdk45_passive.lib',
    'sources/openroad-orfs-26Q2.json',
)
# Local imports of the controller flow command. Keep the inventory independent
# of the modules loaded by the process verifying the handoff.
CONTROLLER_FLOW_MODULES = (
    'tools/zpdk45_flow.py',
    'tools/zpdk45_drc.py',
    'checks/common.py',
    'generators/digital/library.py',
    'generators/digital/liberty/__init__.py',
    'generators/digital/liberty/config.py',
    'generators/digital/liberty/characterize/__init__.py',
    'generators/digital/liberty/characterize/config.py',
    'generators/digital/platform/choices.py',
    'generators/digital/platform/routing.py',
    'generators/digital/stdcells/__init__.py',
    'generators/digital/stdcells/architecture.py',
    'generators/digital/stdcells/candidate_topology.py',
    'generators/digital/stdcells/generate.py',
    'generators/digital/stdcells/junction.py',
    'generators/digital/stdcells/rail.py',
    'generators/digital/stdcells/scan.py',
    'generators/digital/techlef/generate.py',
    'generators/klayout/generate.py',
    'generators/klayout/manifest.py',
    'generators/klayout/release.py',
    'generators/klayout/thin/__init__.py',
    'generators/klayout/thin/hvt_rules.py',
    'generators/pcells/__init__.py',
    'generators/pcells/contracts.py',
    'generators/pcells/hvt_rules.py',
    'generators/pcells/mos.py',
    'generators/pcells/passive.py',
    'generators/pcells/tapvia.py',
    'generators/sram/timing/view_guard.py',
)
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
RENAME_NOREPLACE = 1
PVT_ESR = {(corner, temp, esr) for corner, temp in (('tt', 27), ('ss', 125), ('ff', -40))
           for esr in (.25, 1, 5)}


class ClosureError(ValueError):
    """The evidence failed a closure contract."""


class PathError(ClosureError):
    """The supplied path cannot be used safely."""


def require(condition, message):
    if not condition:
        raise ClosureError(message)


def safe_path(path):
    absolute = Path(path).absolute()
    normalized = Path(os.path.normpath(absolute))
    for candidate in (absolute, normalized):
        for part in (*reversed(candidate.parents), candidate):
            if part.is_symlink():
                raise PathError(f'symlink in path: {part}')
    resolved = absolute.resolve()
    if resolved != normalized:
        raise PathError(f'path resolves outside its normalized location: {absolute}')
    return resolved


def identity(info):
    return info.st_dev, info.st_ino


def entry_stat(directory_fd, name):
    return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)


def open_entry(directory_fd, name, flags, expected):
    kind = stat.S_ISDIR if flags & os.O_DIRECTORY else stat.S_ISREG
    if not kind(expected.st_mode):
        raise PathError(f'symlink or unexpected file type: {name}')
    try:
        fd = os.open(name, flags, dir_fd=directory_fd)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            raise PathError(f'path changed or became a symlink: {name}') from error
        raise
    actual = os.fstat(fd)
    if not kind(actual.st_mode) or identity(actual) != identity(expected):
        os.close(fd)
        raise PathError(f'path changed before it was opened: {name}')
    return fd


@contextmanager
def open_directory(path, *, create=False):
    path = safe_path(path)
    fd = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for name in path.parts[1:]:
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            child = open_entry(fd, name, DIRECTORY_FLAGS, entry_stat(fd, name))
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_regular_file(path):
    path = Path(path).absolute()
    with open_directory(path.parent) as parent:
        fd = open_entry(parent, path.name, REGULAR_FLAGS, entry_stat(parent, path.name))
        with os.fdopen(fd, 'rb') as stream:
            yield stream


def tree_files(directory_fd, capture, *, directories=None):
    """Capture each file from its checked descriptor during the inventory walk."""
    files = {}

    def visit(folder_fd, prefix):
        for name in sorted(os.listdir(folder_fd)):
            relative = prefix + name
            info = entry_stat(folder_fd, name)
            if stat.S_ISDIR(info.st_mode):
                if directories is not None and relative not in directories:
                    raise ClosureError(f'unexpected directory in sealed inventory: {relative}')
                child = open_entry(folder_fd, name, DIRECTORY_FLAGS, info)
                try:
                    visit(child, relative + '/')
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                with os.fdopen(open_entry(folder_fd, name, REGULAR_FLAGS, info), 'rb') as stream:
                    files[relative] = capture(stream)
            else:
                raise PathError(f'symlink or special file in tree: {relative}')

    visit(directory_fd, '')
    return files


def read_handoff(directory_fd):
    return tree_files(directory_fd, lambda stream: stream.read(), directories=STAGE_FILES)


@contextmanager
def output_lock(parent_fd):
    fcntl.flock(parent_fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(parent_fd, fcntl.LOCK_UN)


def atomic_write(path, data):
    path = Path(path)
    with open_directory(path.parent) as parent:
        temporary = f'.{path.name}-{uuid4().hex}'
        fd = os.open(temporary, NEW_FILE_FLAGS, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
            os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def write_new(parent_fd, name, data):
    with os.fdopen(os.open(name, NEW_FILE_FLAGS, 0o600, dir_fd=parent_fd), 'wb') as stream:
        stream.write(data)


def publish(parent_fd, staged_name, out_name):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(parent_fd, os.fsencode(staged_name), parent_fd, os.fsencode(out_name), RENAME_NOREPLACE):
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise PathError(f'output already exists: {out_name}')
        raise OSError(code, os.strerror(code), out_name)


def canonical_json(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def parse_json(path):
    with open_regular_file(path) as stream:
        return parse_json_bytes(stream.read(), Path(path).name)


def parse_json_bytes(data, name):
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f'duplicate JSON key {key!r}')
            fields[key] = value
        return fields

    def reject_constant(token):
        raise ValueError(f'non-finite JSON number {token}')

    def finite_float(token):
        value = float(token)
        return value if math.isfinite(value) else reject_constant(token)

    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields,
                          parse_constant=reject_constant, parse_float=finite_float)
    except ValueError as error:
        raise ClosureError(f'{name}: {error}') from error


def sha256_file(path):
    with open_regular_file(path) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installed_pdk(pdk):
    pdk = safe_path(pdk)
    if pdk != safe_path(ROOT/'build/pdk'):
        raise PathError('the native checks require --pdk to point to build/pdk in this checkout')
    return pdk


def checkout_inputs(root):
    # The controller flow declares its own package and the tool identity modules.
    patterns = ('tech/*.json', 'devices/**/*.json', 'generators/digital/flow/*.py', 'env/*.py')
    return {*CHECKOUT_FILES, *CONTROLLER_FLOW_MODULES,
            *(path.relative_to(root).as_posix() for pattern in patterns for path in root.glob(pattern))}


def input_digests(pdk):
    with open_directory(pdk) as directory_fd:
        hashes = tree_files(directory_fd, lambda stream: hashlib.file_digest(stream, 'sha256').hexdigest())
    require(bool(hashes), 'installed PDK is empty')
    checkout = {name: sha256_file(ROOT/name) for name in sorted(checkout_inputs(ROOT))}
    return {'pdk_sha256': hashlib.sha256(canonical_json(hashes)).hexdigest(),
            'tool_lock_sha256': sha256_file(ROOT/'env/tools.lock.json'),
            'checkout_inputs_sha256': hashlib.sha256(canonical_json(checkout)).hexdigest()}


def new_output(path):
    path = safe_path(path)
    if path.exists():
        raise PathError(f'output already exists: {path}')
    return path


def normalized_evidence(value):
    if isinstance(value, dict):
        return {key: normalized_evidence(item) for key, item in value.items() if key not in TELEMETRY}
    if isinstance(value, (tuple, list)):
        return [normalized_evidence(item) for item in value]
    return value


def stage_json(files, name):
    report = parse_json_bytes(files[name], name)
    require(isinstance(report, dict), f'{name}: expected an object')
    require(report == normalized_evidence(report), f'{name}: unexpected runtime telemetry')
    return report


def exact_int(value, expected):
    return type(value) is int and value == expected


def finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def counted_rules(rules, label):
    require(isinstance(rules, dict) and all(type(n) is int and n > 0 for n in rules.values()),
            f'{label}: invalid DRC rule counts')
    return sum(rules.values())


def diagnostic(text, expected):
    return isinstance(text, str) and expected in text


def floorplan_gate(files, hashes):
    from generators.klayout.generate import load_tech, output_rules

    report = stage_json(files, 'floorplan/result.json')
    counts = report['counts']
    drc = report['drc']
    violations = counted_rules(drc['non_density'], 'floorplan non-density DRC')
    counted_rules(drc['density'], 'floorplan density DRC')
    kinds = {rule['id']: rule['kind'] for rule in output_rules(load_tech())}
    density = {rule for rule, kind in kinds.items() if kind in ('density_min', 'density_max')}
    require(drc['density'].keys() <= density, 'floorplan: unexpected rule in density DRC')
    require(drc['non_density'].keys() <= kinds.keys() - density, 'floorplan: unexpected rule in non-density DRC')
    require(violations == 0 and exact_int(counts['non_density_drc_violations'], violations),
            'floorplan: non-density DRC violations or inconsistent count')
    topology = report['connectivity']
    pairs = topology['expected_pairs']
    require(type(pairs) is int and pairs > 0 and exact_int(topology['matched_pairs'], pairs)
            and exact_int(counts['bus_pairs'], pairs) and exact_int(counts['matched_bus_pairs'], pairs)
            and all(topology[key] == [] for key in ('opens', 'shorts', 'missing_pins'))
            and exact_int(topology['unclaimed_components'], 0),
            'floorplan: incomplete bus connectivity')
    controls = report['controls']
    messages = {'macro_halo_overlap': 'placement halo overlap', 'power_domain_short': 'Power domain short',
                'insufficient_decoupling': 'Cout >= 200 pF'}
    require(isinstance(controls, dict) and controls.keys() == {*messages, 'metal6_spacing', 'open_address_via'}
            and exact_int(counts['controls_detected'], len(controls)), 'floorplan: expected 5 controls')
    require(all(diagnostic(controls[name], message) for name, message in messages.items())
            and counted_rules(controls['metal6_spacing'], 'floorplan spacing control') > 0
            and controls['metal6_spacing'].get('METAL6.2', 0) > 0
            and controls['open_address_via'] == ['sram_address_0', 'controller.SRAM_A[0]', 'sram.A[0]'],
            'floorplan: detailed control did not detect the planted fault')
    require(hashes['floorplan/floorplan.gds'] == report['gds_sha256'], 'floorplan: gds_sha256 mismatch')
    return counts


def physical_drc_count(drc):
    count = counted_rules(drc['violations'], 'die_lvs')
    require(exact_int(drc['non_density'], count), 'die_lvs: inconsistent non-density DRC count')
    return count


def physical_controls(controls, count):
    require(isinstance(controls, dict)
            and controls.keys() == {'boundary_spacing', 'cut_supply_via', 'exchanged_converter_routes',
                                    'supply_and_ldo_guards'}
            and exact_int(count, len(controls)), 'die_lvs: expected 4 controls')
    spacing = controls['boundary_spacing']
    cut = controls['cut_supply_via']
    swap = controls['exchanged_converter_routes']
    guards = controls['supply_and_ldo_guards']
    terminals = cut['reference_vddc_terminal_count']
    pad_differences = {'IO_VSSC': {'plan': 2, 'reference': 2, 'layout': 3},
                       'IO_VDDC': {'plan': 2, 'reference': 2, 'layout': 1}}
    require(guards['pad_counts'] == f'Banked supply pad count mismatch {pad_differences}',
            'die_lvs: detailed control pad count mismatch details disagree with the planted fault')
    require(physical_drc_count(spacing) > 0 and exact_int(spacing['exit'], 1)
            and spacing['violations'].get('METAL3.2', 0) > 0
            and type(terminals) is int and terminals > 6 and cut['vddc_terminal_counts'] == [6, terminals - 6]
            and swap['swapped_nets'] == {'conv_vin': 'conv_vramp', 'conv_vramp': 'conv_vin'}
            and diagnostic(guards['external_tie'], 'VDD_ANALOG is LDO-only')
            and diagnostic(guards['cout'], 'at least 200 pF'),
            'die_lvs: detailed control did not detect the planted fault')
    for row, verdict in ((cut, 'mismatch'), (swap['reference_lvs'], 'mismatch'), (swap['self_lvs'], 'match'),
                         (guards['unchanged_device_lvs'], 'match')):
        for engine, status in (('klayout', int(verdict == 'mismatch')), ('netgen', 0)):
            require(row[engine]['verdict'] == verdict and exact_int(row[engine]['exit'], status),
                    f'die_lvs: detailed control {engine} LVS verdict or exit disagrees with the planted fault')


def coordinates(value, size):
    return isinstance(value, list) and len(value) == size and all(type(n) is int for n in value)


def placement_gate(placement, dimensions):
    size = placement['die_um']
    require(isinstance(size, list) and len(size) == 2 and all(finite_number(n) and n > 0 for n in size)
            and size == dimensions, 'die_lvs: missing or inconsistent placement die dimensions')
    instances = placement['instances']
    require(isinstance(instances, dict) and instances and all(
        isinstance(row, dict) and row.get('cell') and row.get('orientation')
        and coordinates(row.get('origin'), 2) and coordinates(row.get('bounds'), 4)
        for row in instances.values()), 'die_lvs: missing or invalid placement instances')
    routes = placement['routes']
    require(isinstance(routes, dict) and routes and all(
        isinstance(shapes, list) and shapes and all(
            isinstance(shape, list) and len(shape) == 2 and isinstance(shape[0], str) and shape[0]
            and coordinates(shape[1], 4) for shape in shapes)
        for shapes in routes.values()), 'die_lvs: missing or invalid placement routes')


def physical_gate(files, hashes):
    report = stage_json(files, 'die_lvs/result.json')
    counts = report['counts']
    violations = physical_drc_count(report['drc'])
    require(violations == 0 and exact_int(counts['non_density_drc'], violations)
            and exact_int(report['drc']['exit'], 0), 'die_lvs: non-density DRC violations or inconsistent count')
    require(exact_int(counts['extracted_devices'], 1252), 'die_lvs: expected 1252 extracted devices')
    physical_controls(report['controls'], counts['controls'])
    for comparison in ('self_lvs', 'reference_lvs'):
        for tool in ('klayout', 'netgen'):
            lvs = report[comparison][tool]
            require(lvs['verdict'] == 'match', f'die_lvs: {comparison} {tool} LVS mismatch')
            require(exact_int(lvs.get('exit'), 0), f'die_lvs: {comparison} {tool} LVS exit must be integer 0')
            for side in ('mask_devices', 'schematic_devices'):
                devices = lvs[side]
                valid = (DEVICE_CLASSES <= devices.keys() and all(type(n) is int and n > 0 for n in devices.values())
                         and sum(devices.values()) == 1252) if tool == 'klayout' else exact_int(devices, 1252)
                require(valid, f'die_lvs: {comparison} {tool} {side} inventory mismatch')
            require(lvs['mask_devices'] == lvs['schematic_devices'],
                    f'die_lvs: {comparison} {tool} device inventories disagree')
    digests = report['sha256']
    require(isinstance(digests, dict) and digests.keys() == set(PHYSICAL_DIGESTS.values()),
            'die_lvs: incomplete artifact receipt digests')
    for name, key in PHYSICAL_DIGESTS.items():
        require(hashes[f'die_lvs/{name}'] == digests[key], f'die_lvs: {name} receipt mismatch')
    placement = stage_json(files, 'die_lvs/placement.json')
    require(placement['sha256'] == {key: digests[key] for key in ('top.gds', 'top.cdl')},
            'die_lvs: placement artifact digests disagree')
    for source, record in (('receipt', report), ('placement', placement)):
        controller = record.get('controller_wait4')
        require(isinstance(controller, dict) and exact_int(controller.get('exit'), 0),
                f'die_lvs: {source} controller routing exit must be integer 0')
    placement_gate(placement, report['die_um'])
    return {**counts, 'self_lvs': 'match', 'reference_lvs': 'match'}


def grid_gate(report):
    from checks.top import v20_power_ir_check as native
    from generators.io.resistance import SUPPLY_PATH_LIMIT_OHM

    require(report['status'] == 'pass', 'power_ir: IR audit did not pass')
    require(report['domain_isolation'] is True, 'power_ir: power domains are not isolated')
    domains = report['domains']
    rails_by_domain = {domain: list(rails) for domain, rails, *_ in native.DOMAINS}
    require({domain: row['rails'] for domain, row in domains.items()} == rails_by_domain,
            'power_ir: unexpected power domains or rails')
    pads = report.get('pads')
    require(isinstance(pads, dict) and pads.keys() == {f'IO_{rail}' for rail in native.PAD_RAILS},
            'power_ir: unexpected measured supply pads')
    pad_paths = ('plate_to_core_ohm', 'plate_to_rail_ohm')
    for pad, rows in pads.items():
        label = f'power_ir: {pad}'
        require(isinstance(rows, dict) and rows.keys() == set(native.CORNERS),
                f'{label}: expected low, typ and high pad corners')
        paths = {}
        for corner in native.CORNERS:
            row = rows[corner]
            require(isinstance(row, dict) and row.keys() == {*pad_paths, 'plate_to_landing_ohm'},
                    f'{label}/{corner}: invalid pad paths')
            landings = row['plate_to_landing_ohm']
            require(isinstance(landings, dict) and landings.keys() == {'north', 'south'},
                    f'{label}/{corner}: invalid pad landing paths')
            paths[corner] = {key: row[key] for key in pad_paths} | {
                f'plate_to_landing_ohm/{name}': value for name, value in landings.items()}
        for path in paths['low']:
            low, typ, high = (paths[corner][path] for corner in native.CORNERS)
            require(all(finite_number(value) for value in (low, typ, high))
                    and 0 < low < typ < high <= SUPPLY_PATH_LIMIT_OHM,
                    f'{label}: {path} must satisfy 0 < low < typ < high <= {SUPPLY_PATH_LIMIT_OHM} Ω')

    trunks = report['trunks']
    require(trunks.keys() == {rail for rails in rails_by_domain.values() for rail in rails},
            'power_ir: unexpected measured trunk rails')
    require(all(trunks[rails[0]]['loads'] and
                trunks[rail]['loads'].keys() == trunks[rails[0]]['loads'].keys()
                for rails in rails_by_domain.values() for rail in rails), 'power_ir: inconsistent measured loads')
    for rail, trunk in trunks.items():
        for load, rows in trunk['loads'].items():
            label = f'power_ir: {rail}/{load}'
            require(rows.keys() == set(native.CORNERS), f'{label}: expected low, typ and high measured corners')
            for key in ('R_metal_ohm', 'R_via_ohm', 'R_pad_ohm', 'R_total_ohm', 'R_plate_to_load_ohm'):
                values = [rows[corner].get(key) for corner in native.CORNERS]
                require(all(finite_number(value) and value >= 0 for value in values),
                        f'{label}: invalid measured {key}')
                if key in ('R_total_ohm', 'R_plate_to_load_ohm'):
                    low, typ, high = values
                    require(0 < low < typ < high, f'{label}: non-monotonic {key}')
            for corner, row in rows.items():
                require(row['R_total_ohm'] == row['R_metal_ohm'] + row['R_via_ohm'],
                        f'{label}/{corner}: R_total_ohm disagrees with R_metal_ohm + R_via_ohm')
    for domain, record in domains.items():
        require(record['corners'].keys() == set(native.CORNERS),
                f'power_ir: {domain}: expected low, typ and high domain corners')
    try:
        measured = normalized_evidence(native.domain_results(trunks))
    except native.Violation as error:
        raise ClosureError(f'power_ir: {error}') from error
    require(domains == measured, 'power_ir: domain measurements or budgets disagree with measured trunks')
    require(report['corner_monotonic'] is True, 'power_ir: RC corner ordering flag disagrees with measurements')
    controls = report['negative_controls']
    require(controls.keys() == GRID_CONTROLS.keys() and all(
        controls[name]['status'] == 'caught' and controls[name]['guard'] == guard
        for name, guard in GRID_CONTROLS.items()), 'power_ir: expected all 4 IR controls to be caught')
    return {'corner_monotonic': True, 'domain_isolation': True, 'controls_detected': len(controls)}


def measurement(record, key, label):
    value = record.get(key)
    require(finite_number(value), f'{label}: missing or invalid {key}')
    return value


def ldo_measurements(case, spec):
    from checks.examples.ldo.measure import DRIVE_A_ATOL
    from checks.top import v20_ldo_ir_signoff as native

    label = f"ldo_coupled: {case['corner']}/{case['esr_ohm']} Ω"

    def measured(record, key):
        return measurement(record, key, label)

    ac = spec['ac']
    points = case.get('ac')
    require(isinstance(points, list) and len(points) == len(ac['load_a']), f'{label}: incomplete AC measurements')
    operating_points = []
    for point, expected_load in zip(points, ac['load_a']):
        low_hz, high_hz = ac['frequency_hz']
        require(measured(point, 'low_frequency_gain_v_v') > ac['low_frequency_gain_v_v_exclusive_min']
                and -90 < measured(point, 'low_frequency_phase_deg') < 90
                and low_hz <= measured(point, 'unity_gain_hz') <= high_hz
                and measured(point, 'phase_margin_deg') >= ac['phase_margin_deg'],
                f'{label}: AC gain, feedback sign or phase margin failed native limits')
        op = point.get('operating_point')
        require(isinstance(op, dict) and abs(measured(op, 'load_a') - expected_load) <= DRIVE_A_ATOL,
                f'{label}: AC operating point load disagrees with the native case')
        operating_points.append((measured(op, 'load_v'), measured(op, 'vout_v'), measured(op, 'headroom_v')))

    transient = case.get('transient')
    require(isinstance(transient, dict), f'{label}: missing transient measurements')
    cfg = spec['transient']
    recovery = transient.get('recovery_s')
    excursion = measured(transient, 'maximum_excursion_v')
    require(0 <= excursion <= cfg['excursion_v']
            and isinstance(recovery, list) and len(recovery) == 2
            and all(finite_number(delay) and 0 <= delay <= cfg['recovery_s'] for delay in recovery),
            f'{label}: transient excursion or recovery failed native limits')
    require(excursion > cfg['recovery_v'] or all(delay == 0 for delay in recovery),
            f'{label}: recovery times must be zero inside the native recovery band')

    dc = measured(case, 'maximum_dc_error_v')
    analog = measured(case, 'maximum_analog_drop_v')
    core = measured(case, 'maximum_core_drop_v')
    headroom = measured(case, 'minimum_headroom_v')
    require(dc == max(abs(load - spec['interface']['vref_v']) for load, _, _ in operating_points)
            and dc <= native.MAX_DC_ERROR_V, f'{label}: DC error failed native limits or disagrees with AC records')
    require(0 <= analog
            and max(vout - load for load, vout, _ in operating_points) <= analog <= native.IR_BUDGET_V['analog'],
            f'{label}: analog droop failed native limits or disagrees with AC records')
    require(core == native.CORE_SUPPLY_V - headroom and core <= native.IR_BUDGET_V['core']
            and native.MIN_HEADROOM_V <= headroom <= min(voltage for _, _, voltage in operating_points),
            f'{label}: core droop or headroom failed native limits or disagrees with AC records')


def ldo_gate(report, grid):
    from examples.analog.ldo import bench

    require(report['status'] == 'pass', 'ldo_coupled: coupled LDO check did not pass')
    cases = report['cases']
    require(isinstance(cases, list) and len(cases) == 9, 'ldo_coupled: expected 9 PVT/ESR cases')
    require(all(case['status'] == 'pass' and case['failed_checks'] == [] for case in cases),
            'ldo_coupled: a PVT/ESR case failed')
    require(all(type(case['esr_ohm']) in (int, float) for case in cases)
            and {(case['corner'], case['temperature_c'], case['esr_ohm']) for case in cases} == PVT_ESR
            and all(case['cout_f'] == 200e-12 for case in cases),
            'ldo_coupled: unexpected PVT/ESR matrix or capacitance')
    spec = bench.load_spec()
    for case in cases:
        ldo_measurements(case, spec)
    extraction = report['extraction']
    digest = extraction['netlist_sha256']
    require(extraction['rc_corner'] == 'high', 'ldo_coupled: extraction did not use the high RC corner')
    require(isinstance(digest, str) and re.fullmatch(r'[0-9a-fA-F]{64}', digest), 'ldo_coupled: invalid netlist_sha256')
    require(report['ngspice'] == '44.2', 'ldo_coupled: unexpected ngspice version')

    power = report['power_grid']
    require(canonical_json(power['domains']) == canonical_json(grid['domains']),
            'power_ir/ldo_coupled: power domains disagree')
    require(power['rc_corner'] == 'high' and power['corner_monotonic'] is True and power['domain_isolation'] is True,
            'ldo_coupled: power grid did not establish the high RC corner, monotonicity and isolation')
    loads = {net: domain['corners']['high']['load'] for domain in grid['domains'].values() for net in domain['rails']}
    require(power['path_loads'] == loads, 'power_ir/ldo_coupled: power grid loads disagree')
    resistances = power['resistance_ohm']
    require(resistances.keys() == loads.keys(), 'power_ir/ldo_coupled: power grid resistance nets disagree')
    for net, load in loads.items():
        expected = grid['trunks'][net]['loads'][load]['high']['R_plate_to_load_ohm']
        resistance = resistances[net]
        require(type(resistance) in (float, int) and type(expected) in (float, int)
                and resistance > 0 and resistance == expected,
                f'power_ir/ldo_coupled: {net} resistance mismatch')
    return {'cases_passed': len(cases), 'rc_corner': 'high', 'ngspice': report['ngspice'], 'netlist_sha256': digest}


def summarize(files, hashes):
    grid = stage_json(files, 'power_ir/result.json')
    stages = {'floorplan': floorplan_gate(files, hashes), 'die_lvs': physical_gate(files, hashes),
              'power_ir': grid_gate(grid), 'ldo_coupled': ldo_gate(stage_json(files, 'ldo_coupled/result.json'), grid)}
    return {'schema_version': 1, 'status': 'pass', 'stages': stages}


def payload_hashes(files):
    return {name: hashlib.sha256(files[name]).hexdigest() for name in sorted(PAYLOAD)}


def manifest_bytes(files, inputs):
    return canonical_json({'schema_version': 1, **inputs, 'files': payload_hashes(files)})


def write_manifest(directory, inputs):
    with open_directory(directory) as directory_fd:
        files = read_handoff(directory_fd)
    atomic_write(directory/MANIFEST, manifest_bytes(files, inputs))


def verify_layout_payloads(files):
    from examples.mixed.single_die.assemble import TOP as DIE_TOP
    from generators.klayout.netlist_ref import subcircuits
    from generators.top.v20_floorplan import TOP as FLOORPLAN_TOP
    from klayout import db

    for name, expected in (('floorplan/floorplan.gds', FLOORPLAN_TOP), ('die_lvs/top.gds', DIE_TOP)):
        raw = files[name]
        require(raw.startswith(b'\x00\x06\x00\x02'), f'{name}: invalid GDSII header')
        layout = db.Layout()
        try:
            layout.read_bytes(raw)
        except RuntimeError as error:
            raise ClosureError(f'{name}: invalid GDSII: {error}') from error
        tops = layout.top_cells()
        require(len(tops) == 1 and tops[0].name == expected and not tops[0].bbox().empty(),
                f'{name}: expected one nonempty GDSII top cell named {expected}')
    for name in ('die_lvs/top.cdl', 'die_lvs/reference.cdl'):
        try:
            definitions, _ = subcircuits(files[name].decode('utf-8'))
        except ValueError as error:
            raise ClosureError(f'{name}: invalid CDL: {error}') from error
        top = definitions.get(DIE_TOP.lower())
        require(top is not None and top[2], f'{name}: expected nonempty CDL subcircuit {DIE_TOP}')


def verify_handoff(directory_fd, inputs):
    files = read_handoff(directory_fd)
    require(files.keys() == PAYLOAD | {MANIFEST}, 'unexpected sealed file inventory')
    manifest = parse_json_bytes(files[MANIFEST], MANIFEST)
    require(isinstance(manifest, dict) and manifest.keys() == {'schema_version', 'files', *inputs}
            and exact_int(manifest['schema_version'], 1), 'invalid closure manifest schema')
    for field, sha256 in inputs.items():
        require(manifest[field] == sha256, f'{field} mismatch')
    require(isinstance(manifest['files'], dict) and manifest['files'].keys() == PAYLOAD,
            'unexpected manifest file inventory')
    hashes = payload_hashes(files)
    for relative, digest in hashes.items():
        require(digest == manifest['files'][relative], f'{relative}: manifest digest mismatch')
    summary = summarize(files, hashes)
    verify_layout_payloads(files)
    require(canonical_json(parse_json_bytes(files[SUMMARY], SUMMARY)) == canonical_json(summary),
            'closure summary disagrees with stage receipts')
    return summary


def verify(pdk, handoff_dir):
    """Verify every retained file and the stage bindings against the installed inputs."""
    with open_directory(handoff_dir) as directory_fd:
        return verify_handoff(directory_fd, input_digests(installed_pdk(pdk)))


def keep_json(destination, value):
    atomic_write(destination, canonical_json(normalized_evidence(value)))


def artifact_bytes(source):
    with open_regular_file(source) as incoming:
        return incoming.read()


def write_payload(directory_fd, files):
    for stage, names in STAGE_FILES.items():
        os.mkdir(stage, dir_fd=directory_fd)
        child = open_entry(directory_fd, stage, DIRECTORY_FLAGS, entry_stat(directory_fd, stage))
        try:
            for name in (RECEIPT, *names):
                write_new(child, name, files[f'{stage}/{name}'])
        finally:
            os.close(child)


@contextmanager
def electrical_work_directories(pdk, scratch):
    """Redirect the native electrical checks' checkout-local allocations."""
    from checks.top import v20_ldo_ir_signoff, v20_power_ir_check

    def grid_directory(*, dir):
        return tempfile.TemporaryDirectory(dir=scratch if dir == pdk.parent else dir)

    def ldo_directory(*, prefix, dir):
        return tempfile.mkdtemp(prefix=prefix, dir=scratch if dir == pdk.parent else dir)

    with (patch.object(v20_power_ir_check, 'TemporaryDirectory', grid_directory),
          patch.object(v20_ldo_ir_signoff, 'mkdtemp', ldo_directory)):
        yield


def run_stages(pdk, directory_fd, scratch):
    from checks.top import v20_floorplan_check, v20_ldo_ir_signoff, v20_power_ir_check, v20_single_die_physical
    from generators.pex.corners import load_corner

    print('floorplan: checking abstract floorplan DRC and bus connectivity', flush=True)
    floorplan = scratch/'floorplan'
    report = v20_floorplan_check.run(floorplan)
    files = {'floorplan/floorplan.gds': artifact_bytes(floorplan/'floorplan.gds'),
             'floorplan/result.json': canonical_json(normalized_evidence(report))}
    floor = floorplan_gate(files, {'floorplan/floorplan.gds':
                                  hashlib.sha256(files['floorplan/floorplan.gds']).hexdigest()})

    print('die_lvs: checking assembled die DRC and dual LVS', flush=True)
    # The physical check reports a work path relative to the checkout.
    physical_parent = scratch if scratch.is_relative_to(ROOT) else ROOT
    with tempfile.TemporaryDirectory(prefix='v20-physical-', dir=physical_parent) as temporary:
        physical = Path(temporary)
        report = v20_single_die_physical.run(physical)
        work = safe_path(ROOT/report['work'])
        require(work.parent == physical, 'die_lvs: unexpected native work directory')
        artifacts = {f'die_lvs/{name}': artifact_bytes(work/'die'/name) for name in PHYSICAL}
        placement = parse_json_bytes(artifacts['die_lvs/placement.json'], 'placement.json')
        artifacts['die_lvs/placement.json'] = canonical_json(normalized_evidence(placement))
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()}
        report['sha256'] = {**report['sha256'], 'reference_cdl': hashes['die_lvs/reference.cdl'],
                            'placement_json': hashes['die_lvs/placement.json']}
        files.update(artifacts)
        files['die_lvs/result.json'] = canonical_json(normalized_evidence(report))
    die = physical_gate(files, hashes)

    with electrical_work_directories(pdk, scratch):
        print('power_ir: checking three-corner IR drop on the representative grid', flush=True)
        selections = {corner: load_corner(corner, kit_root=pdk) for corner in ('low', 'typ', 'high')}
        files['power_ir/result.json'] = canonical_json(normalized_evidence(v20_power_ir_check.run_check(selections)))
        grid = stage_json(files, 'power_ir/result.json')
        grid_summary = grid_gate(grid)

        print('ldo_coupled: simulating the stand-alone extracted LDO on the representative grid', flush=True)
        files['ldo_coupled/result.json'] = canonical_json(normalized_evidence(v20_ldo_ir_signoff.run()))
        ldo = ldo_gate(stage_json(files, 'ldo_coupled/result.json'), grid)
    write_payload(directory_fd, files)
    return {'schema_version': 1, 'status': 'pass',
            'stages': {'floorplan': floor, 'die_lvs': die, 'power_ir': grid_summary, 'ldo_coupled': ldo}}


@contextmanager
def without_openmp_limits():
    saved = {name: os.environ.pop(name) for name in ('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS') if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def require_new_output(parent_fd, name):
    try:
        entry_stat(parent_fd, name)
    except FileNotFoundError:
        return
    raise PathError(f'output already exists: {name}')


@contextmanager
def staged_directory(parent_fd):
    name = f'.v20-closure-{uuid4().hex}'
    os.mkdir(name, mode=0o700, dir_fd=parent_fd)
    info = entry_stat(parent_fd, name)
    fd = open_entry(parent_fd, name, DIRECTORY_FLAGS, info)
    try:
        yield name, fd
    finally:
        os.close(fd)
        try:
            current = entry_stat(parent_fd, name)
        except FileNotFoundError:
            pass
        else:
            if identity(current) == identity(info):
                shutil.rmtree(name, dir_fd=parent_fd)


def run(pdk, out, *, run_controls=False):
    """Run the native checks and publish a new handoff directory atomically."""
    pdk = installed_pdk(pdk)
    out = new_output(out)
    if out.is_relative_to(pdk):
        raise PathError('--out must be outside the installed PDK')
    inputs = input_digests(pdk)
    with open_directory(out.parent, create=True) as parent_fd:
        require_new_output(parent_fd, out.name)
        with staged_directory(parent_fd) as (staged_name, directory_fd):
            with tempfile.TemporaryDirectory(prefix='v20-closure-work-', dir=out.parent) as work:
                scratch = Path(work)
                with without_openmp_limits():
                    summary = run_stages(pdk, directory_fd, scratch)
                write_new(directory_fd, SUMMARY, canonical_json(summary))
                files = read_handoff(directory_fd)
                write_new(directory_fd, MANIFEST, manifest_bytes(files, inputs))
                if run_controls:
                    exercise_controls(files, scratch, inputs)
            with output_lock(parent_fd):
                require_new_output(parent_fd, out.name)
                require(input_digests(pdk) == inputs,
                        'installed PDK, tool lock or checkout inputs changed during closure')
                summary = verify_handoff(directory_fd, inputs)
                verified = identity(os.fstat(directory_fd))
                if identity(entry_stat(parent_fd, staged_name)) != verified:
                    raise PathError('staging directory changed before publication')
                publish(parent_fd, staged_name, out.name)
                if identity(entry_stat(parent_fd, out.name)) != verified:
                    raise PathError('published directory does not match the verified staging directory')
    return summary


def expect_refusal(action, diagnostic):
    try:
        action()
    except ClosureError as error:
        require(diagnostic in str(error), f'control triggered an unexpected refusal: {error}')
    else:
        raise ClosureError(f'control passed without triggering {diagnostic!r}')


def exercise_controls(files, scratch, inputs):
    """Challenge the same verifier used at publication with refreshed manifests."""
    directory = scratch/'controls-handoff'
    directory.mkdir()
    with open_directory(directory) as directory_fd:
        write_payload(directory_fd, files)
        write_new(directory_fd, SUMMARY, files[SUMMARY])
        write_new(directory_fd, MANIFEST, manifest_bytes(files, inputs))
        verify_handoff(directory_fd, inputs)

    def fault(relative, diagnostic, *, key=(), value=None, raw=None):
        with tempfile.TemporaryDirectory(dir=scratch) as temporary:
            copy = Path(temporary)/'handoff'
            shutil.copytree(directory, copy, symlinks=True)
            target = copy/relative
            if key:
                document = parse_json(target)
                parent = document
                for field in key[:-1]:
                    parent = parent[field]
                parent[key[-1]] = value
                atomic_write(target, canonical_json(document))
            else:
                atomic_write(target, raw(target))
            write_manifest(copy, inputs)
            if relative not in PAYLOAD:
                manifest = parse_json(copy/MANIFEST)
                manifest['files'][relative] = sha256_file(target)
                atomic_write(copy/MANIFEST, canonical_json(manifest))
            with open_directory(copy) as directory_fd:
                expect_refusal(lambda: verify_handoff(directory_fd, inputs), diagnostic)

    def flip_byte(path):
        with open_regular_file(path) as stream:
            data = stream.read()
        return data[:1] + bytes([data[1] ^ 1]) + data[2:]

    fault('floorplan/floorplan.gds', 'gds_sha256 mismatch', raw=flip_byte)
    fault('die_lvs/top.cdl', 'top.cdl receipt mismatch', raw=flip_byte)
    fault('die_lvs/reference.cdl', 'reference.cdl receipt mismatch', raw=flip_byte)
    placement = parse_json(directory/'die_lvs/placement.json')
    instance, row = next(iter(placement['instances'].items()))
    fault('die_lvs/placement.json', 'placement.json receipt mismatch', key=('instances', instance, 'origin', 0),
          value=row['origin'][0] + 1)
    print('control 1: artifact byte tampering refused', flush=True)

    ldo = parse_json(directory/'ldo_coupled'/RECEIPT)
    power = ldo['power_grid']['resistance_ohm']
    fault('ldo_coupled/result.json', 'VDDC resistance mismatch', key=('power_grid', 'resistance_ohm', 'VDDC'),
          value=power['VDDC'] + 1)
    grid = parse_json(directory/'power_ir'/RECEIPT)
    fault('power_ir/result.json', 'low, typ and high domain corners', key=('domains', 'core', 'corners'),
          value={corner: row for corner, row in grid['domains']['core']['corners'].items() if corner != 'low'})
    print('control 2: cross-stage resistance drift refused', flush=True)

    fault('ldo_coupled/result.json', 'expected 9 PVT/ESR cases', key=('cases',), value=ldo['cases'][:-1])
    fault('ldo_coupled/result.json', 'a PVT/ESR case failed', key=('cases', 0, 'status'), value='fail')
    fault('ldo_coupled/result.json', 'phase margin', key=('cases', 0, 'ac', 0, 'phase_margin_deg'), value=0)
    print('control 3: truncated and failing LDO cases refused', flush=True)

    fault('die_lvs/result.json', 'non-density DRC', key=('counts', 'non_density_drc'), value=1)
    fault('die_lvs/result.json', 'non-density DRC', key=('drc', 'non_density'), value=1)
    fault('floorplan/result.json', 'incomplete bus connectivity', key=('connectivity', 'opens'),
          value=[['sram_address_0', 'controller.SRAM_A[0]', 'sram.A[0]']])
    fault('die_lvs/result.json', '1252 extracted devices', key=('counts', 'extracted_devices'), value=1250)
    fault('die_lvs/result.json', 'LVS mismatch', key=('reference_lvs', 'netgen', 'verdict'), value='mismatch')
    print('control 4: failed physical gates refused', flush=True)

    fault('extra.txt', 'sealed file inventory', raw=lambda _: b'extra\n')
    for data, diagnostic in ((b'{"status":"pass","status":"pass"}', 'duplicate JSON key'),
                             (b'{"status":NaN}', 'non-finite JSON number'),
                             (b'{"status":Infinity}', 'non-finite JSON number'), (b'\xff', 'utf-8')):
        fault('power_ir/result.json', diagnostic, raw=lambda _, data=data: data)
    print('control 5: extra inventory and invalid JSON refused', flush=True)

    def refuse_command(diagnostic, *args):
        with redirect_stderr(StringIO()) as errors:
            code = main(list(map(str, args)))
        require(code == 2 and diagnostic in errors.getvalue(), f'path control did not refuse {diagnostic!r}')

    pdk = ROOT/'build/pdk'
    link, unused = scratch/'link', scratch/'unused'
    link.symlink_to(directory, target_is_directory=True)
    for path in (link, link/'child', link/'..'/'child', unused/'..'/link.name):
        refuse_command('symlink', 'run', '--pdk', pdk, '--out', path)
        refuse_command('symlink', 'run', '--pdk', path, '--out', unused)
        refuse_command('symlink', 'verify', '--pdk', pdk, '--handoff-dir', path)
    refuse_command('output already exists', 'run', '--pdk', pdk, '--out', directory)
    refuse_command('require --pdk', 'run', '--pdk', scratch, '--out', unused)
    print('control 6: symlink paths, existing output and alternate PDK refused', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    execute = commands.add_parser('run', help='run the checks and publish a new handoff')
    execute.add_argument('--pdk', type=Path, required=True)
    execute.add_argument('--out', type=Path, required=True)
    execute.add_argument('--run-controls', action='store_true')
    validate = commands.add_parser('verify', help='verify a handoff against the installed inputs')
    validate.add_argument('--pdk', type=Path, default=ROOT/'build/pdk', help='installed kit (default: build/pdk)')
    validate.add_argument('--closure', '--handoff-dir', dest='handoff_dir', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'run':
            summary = run(args.pdk, args.out, run_controls=args.run_controls)
        else:
            summary = verify(args.pdk, args.handoff_dir)
    except Exception as error:
        print(f'single-die closure: {type(error).__name__}: {error}', file=sys.stderr)
        return 2 if isinstance(error, PathError) else 1
    print(canonical_json(summary).decode('utf-8'), end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
