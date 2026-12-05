# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Seal or verify the digital and Option A2 SRAM evidence for ZPDK45 1.5.

The closure directory holds one JSON file. Its manifest_sha256 hashes the
canonical JSON payload with that field omitted. Live verification recomputes
the payload from all artifact inputs and compares it with the sealed bytes.

The output parent must be an owner-writable directory trusted for staging
and cleanup. The caller must ensure that writers honor output_lock and
cannot unlink or rename each other's sibling staging entries.
"""

import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
from math import fsum, isfinite
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

from checks.digital.routed_power import inputs as counter_inputs
from checks.digital.sram_ctrl import routed_power, spef_handoff
from env import lock as env_lock
from generators.digital.library import LIBERTY_PATH
from generators.digital.liberty.config import CORNERS, FINAL_CELLS
from generators.digital.liberty.parse import parse
from generators.digital.rcx import routed
from generators.sram.liberty_release import MEASURED
from tools import clkbuf_handoff

MANIFEST = 'closure-manifest.json'
HANDOFF = 'handoff-manifest.json'
POWER_RECORD = 'power-record.json'
TIMING_RECORD = (LIBERTY_PATH / 'record.json').as_posix()
RESULT = 'result.json'
PIPELINE = 'pipeline-result.json'
REDUCE = 'collected/reduce-status.json'
COLLECTION = 'collected/collection.json'
RECORD = 'published/record.json'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
DIGEST = re.compile(r'[0-9a-f]{64}')
POWER_RECORD_SHA256 = counter_inputs.POWER_RECORD_SHA256
STANDARD_VIEWS = clkbuf_handoff.BASE_LIBERTY_NAMES
DRIVER_VIEWS = clkbuf_handoff.TIMING_VIEWS.keys()
SPEF_CORNERS = spef_handoff.routed_spef.CORNERS
MEMBERS = {'sram_8x2': ('ZPDK45_SRAM_8X2', 255, 9318), 'sram_8x4': ('ZPDK45_SRAM_8X4', 279, 9918)}
MIN_PATH_QUERIES = {'ZPDK45_SRAM_8X2': 480, 'ZPDK45_SRAM_8X4': 768}
SHARD_TOTAL = sum(shards for _, shards, _ in MEMBERS.values())
STAGES = {'reduce', 'publish', 'install', 'opensta'}
INPUTS = ('pdk', 'tools_lock', 'std_power_dir', 'driver_power_dir', 'clkbuf_handoff', 'ctrl_spef_handoff',
          'counter4_power', 'sram_ctrl_power', *MEMBERS)
HASH_FIELDS = (
    'pdk_sha256', 'tools_lock_sha256', 'std_power_record_sha256', 'driver_record_sha256', 'qualification_sha256',
    'clkbuf_handoff_manifest_sha256', 'ctrl_spef_handoff_manifest_sha256', 'spef_result_sha256',
    'counter4_power_sha256', 'sram_ctrl_power_sha256',
)
MEMBER_HASH_FIELDS = ('pipeline_result_sha256', 'reduce_status_sha256', 'collection_sha256', 'record_sha256',
                      'freeze_sha256')


def _lstat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def safe_path(path):
    """Check links in both spellings before discarding any lexical components."""
    lexical = Path(path).absolute()
    normalized = Path('/') / os.path.normpath(lexical).lstrip('/')
    for candidate in (lexical, normalized):
        for part in (*reversed(candidate.parents), candidate):
            info = _lstat(part)
            if info is not None and stat.S_ISLNK(info.st_mode):
                raise ValueError(f'Symlink in artifact path: {part}')
    return normalized


@contextmanager
def open_entry(parent_fd, name, *, directory, create=False, inspected=None):
    """Open and pin an entry relative to its already pinned parent."""
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass
    entry = inspected if inspected is not None else os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    check_kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not check_kind(entry.st_mode):
        kind = 'Symlink' if stat.S_ISLNK(entry.st_mode) else 'Unexpected entry type'
        raise ValueError(f'{kind}: {name}')
    fd = os.open(name, DIRECTORY_FLAGS if directory else FILE_FLAGS, dir_fd=parent_fd)
    try:
        opened = os.fstat(fd)
        if not check_kind(opened.st_mode) or not os.path.samestat(entry, opened):
            raise ValueError(f'Artifact path changed during capture: {name}')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_directory(path, *, create=False):
    """Walk an absolute path without following entries swapped for symlinks."""
    fd = os.open('/', DIRECTORY_FLAGS)
    with ExitStack() as stack:
        stack.callback(os.close, fd)
        for part in path.parts[1:]:
            fd = stack.enter_context(open_entry(fd, part, directory=True, create=create))
        yield fd


def _read_file(parent_fd, name, inspected=None):
    with open_entry(parent_fd, name, directory=False, inspected=inspected) as fd:
        before = os.fstat(fd)
        with open(fd, 'rb', closefd=False) as stream:
            raw = stream.read()
        after = os.fstat(fd)
        if (len(raw) != before.st_size
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError(f'Artifact file changed while being read: {name}')
        return raw


def _json(raw, label):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f'Nonfinite JSON number: {value}')

    def finite_float(value):
        number = float(value)
        if not isfinite(number):
            reject_constant(value)
        return number

    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique,
                          parse_constant=reject_constant, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{label}: {exc}') from exc


def _hash(raw):
    return sha256(raw).hexdigest()


def _canonical(value):
    return routed.json_text(value).encode('utf-8')


def _inventory(actual, expected, label):
    if actual != expected:
        raise ValueError(f'{label}: missing {sorted(expected - actual)}, unexpected {sorted(actual - expected)}')


@dataclass
class Capture:
    files: dict
    directories: set

    def __post_init__(self):
        self.hashes = {name: _hash(raw) for name, raw in self.files.items()}
        self.documents = {name: _json(raw, name) for name, raw in self.files.items() if name.endswith('.json')}

    def object(self, name):
        return _object(self.documents.get(name), name)

    def exact(self, names, label):
        _inventory(self.files.keys(), names, f'{label} files')
        directories = {p.as_posix() for name in names for p in Path(name).parents if p != Path('.')}
        _inventory(self.directories, directories, f'{label} directories')

    def snapshot(self, root):
        for name, raw in self.files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)


def capture_tree(path, *, select=None):
    """Read each selected regular file once and audit the whole tree for special entries."""
    files, directories = {}, set()

    def walk(fd, prefix):
        before = os.fstat(fd)
        for name in sorted(os.listdir(fd)):
            relative = (prefix / name).as_posix()
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                directories.add(relative)
                with open_entry(fd, name, directory=True, inspected=entry) as child_fd:
                    walk(child_fd, Path(relative))
            elif not stat.S_ISREG(entry.st_mode):
                raise ValueError(f'Symlink or special file in artifact tree: {relative}')
            elif select is None or select(relative):
                files[relative] = _read_file(fd, name, entry)
        after = os.fstat(fd)
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f'Artifact directory changed during capture: {prefix}')

    with open_directory(path) as root_fd:
        walk(root_fd, Path('.'))
    return Capture(files, directories)


def capture_file(path):
    with open_directory(path.parent) as fd:
        return _read_file(fd, path.name)


def _require(condition, label):
    if not condition:
        raise ValueError(label)


def _object(value, label):
    _require(type(value) is dict, f'{label}: expected a JSON object')
    return value


def _int(value, label, expected=None):
    _require(type(value) is int and (value > 0 if expected is None else value == expected),
             f'{label}: expected ' + ('a positive integer' if expected is None else f'integer {expected}'))
    return value


def _number(value, label):
    _require(type(value) is int or (type(value) is float and isfinite(value)), f'{label}: expected a finite number')
    return value


def _digest(value, label):
    _require(type(value) is str and DIGEST.fullmatch(value), f'{label}: expected a lowercase SHA-256 digest')
    return value


def _same(expected, actual, label):
    _require(actual == expected, f'{label} differs')


def _digest_map(value, keys, label):
    value = _object(value, label)
    _inventory(value.keys(), keys, label)
    for name, digest in value.items():
        _digest(digest, f'{label}.{name}')
    return value


def _opensta_version(lock):
    _int(lock.get('schema_version'), 'Tool lock schema version', 1)
    versions = [item['components']['opensta']['version'] for item in lock['inputs']
                if 'opensta' in item.get('components', {})]
    _require(len(versions) == 1 and type(versions[0]) is str and versions[0].strip(),
             'Tool lock must pin one OpenSTA version')
    return versions[0]


def _power_views(tree, names, parents, *, label):
    tree.exact(set(names) | {POWER_RECORD}, label)
    record = tree.object(POWER_RECORD)
    _int(record.get('schema'), f'{label} schema', 1)
    entries = _object(record.get('files'), f'{label} record files')
    _inventory(entries.keys(), set(names), f'{label} record files')
    for name, entry in entries.items():
        _same(tree.hashes[name], entry['candidate_sha256'], f'{label} candidate SHA-256 for {name}')
        _same(parents[name], entry['timing_sha256'], f'{label} timing SHA-256 for {name}')
    return {name: tree.hashes[name] for name in names}


def _standard_power(tree, pdk, pin):
    _same(pin, tree.hashes.get(POWER_RECORD), 'Standard-cell power record SHA-256')
    parent = LIBERTY_PATH.as_posix()
    parents = {name: pdk.hashes[f'{parent}/{name}'] for name in STANDARD_VIEWS}
    views = _power_views(tree, STANDARD_VIEWS, parents, label='Standard-cell power')
    record = tree.object(POWER_RECORD)
    _same('production', record.get('scope'), 'Standard-cell power scope')
    _same(list(FINAL_CELLS), record.get('cells'), 'Standard-cell power cell inventory')
    timing_record = pdk.object(TIMING_RECORD)
    _int(timing_record.get('schema'), 'Installed standard-cell timing record schema', 4)
    _same(pdk.hashes[TIMING_RECORD], record.get('timing_record_sha256'),
          'Standard-cell timing record SHA-256')
    for name in sorted(views):
        _same(parents[name], timing_record['files'][name].get('sha256'), f'Installed timing file SHA-256 for {name}')
        candidate = counter_inputs.timing_only(parse(tree.files[name].decode('ascii')))
        timing = counter_inputs.timing_only(parse(pdk.files[f'{parent}/{name}'].decode('ascii')))
        _same(timing, candidate, f'Standard-cell timing AST for {name}')
    return views


def _check_spef_numbers(spef, result):
    flow = spef.object('physical/route/flow.json')
    _int(flow.get('schema_version'), 'Routed flow schema version', 1)
    for row in flow['stages']:
        _int(row.get('exit_status'), 'Routed flow exit status', 0)
    physical = spef.object('physical/result.json')
    drc = physical['drc']
    for field in ('status', 'non_density'):
        _int(drc.get(field), f'Controller DRC {field}', 0)
    _int(drc.get('density'), 'Controller DRC density markers', sum(drc['markers'].values()))
    _int(drc.get('categories'), 'Controller DRC categories')
    for name in SPEF_CORNERS:
        extraction = spef.object(f'{name}/extraction.json')
        _int(extraction.get('schema_version'), f'{name} SPEF extraction schema version', 1)
        _int(extraction['units'].get('dbu_per_micron'), f'{name} SPEF database units')
        _number(result['corners'][name]['clock']['wire_ff'], f'{name} SPEF clock wire capacitance')


def _handoffs(pdk, clkbuf, driver, ctrl_spef, tool_sha):
    clkbuf.exact({path.as_posix() for path in clkbuf_handoff.INVENTORY}, 'Clock driver handoff')
    clk_manifest = clkbuf.object(HANDOFF)
    spef_manifest = ctrl_spef.object(HANDOFF)
    handoffs = (('Clock driver', clk_manifest, clkbuf), ('Controller SPEF', spef_manifest, ctrl_spef))
    for label, manifest, tree in handoffs:
        _int(manifest.get('schema_version'), f'{label} handoff schema version', 1)
        expected = {name: digest for name, digest in tree.hashes.items() if name != HANDOFF}
        _same(expected, manifest.get('files'), f'{label} handoff digest inventory')
        tree.exact(set(expected) | {HANDOFF}, f'{label} handoff')

    pdk_sha = _hash(_canonical(pdk.hashes))
    _same(pdk_sha, clk_manifest.get('pdk_sha256'), 'Clock driver handoff PDK SHA-256')
    _same(pdk_sha, spef_manifest.get('pdk_sha256'), 'Controller SPEF handoff PDK SHA-256')

    qualification = clkbuf.hashes['qualification.json']
    _same(qualification, clk_manifest.get('qualification_sha256'), 'Clock driver handoff qualification SHA-256')
    _same(qualification, spef_manifest.get('clock_driver_qualification_sha256'),
          'Controller SPEF qualification SHA-256')
    _same(qualification, driver.object(POWER_RECORD).get('qualification_sha256'), 'Power-view qualification SHA-256')
    _same(clkbuf_handoff.MASTER, driver.object(POWER_RECORD).get('master'), 'Clock driver power master')
    timing = {name: clkbuf.hashes[f'liberty/{name}'] for name in DRIVER_VIEWS}
    _same(timing, clk_manifest.get('timing_views_sha256'), 'Clock driver timing views')
    driver_views = _power_views(driver, DRIVER_VIEWS, timing, label='Clock driver power')

    spef = ctrl_spef.object(RESULT)
    _same(tool_sha, spef['sha256']['tool_lock'], 'Controller SPEF tool lock SHA-256')
    _same(ctrl_spef.hashes[RESULT], spef_manifest.get('spef_result_sha256'), 'Controller SPEF result SHA-256')
    _check_spef_numbers(ctrl_spef, spef)

    return dict(pdk_sha256=pdk_sha, qualification_sha256=qualification, timing_views_sha256=timing,
                clock_driver_power=driver_views, driver_record_sha256=driver.hashes[POWER_RECORD],
                clkbuf_handoff_manifest_sha256=clkbuf.hashes[HANDOFF],
                ctrl_spef_handoff_manifest_sha256=ctrl_spef.hashes[HANDOFF],
                spef_result_sha256=ctrl_spef.hashes[RESULT],
                corner_spef_sha256={selector: ctrl_spef.hashes[f'{name}/routed.spef']
                                    for name, selector in SPEF_CORNERS.items()})


def _verify_native(pdk, clkbuf, driver, ctrl_spef, tool_raw, tool_sha):
    # These native verifiers take paths. Give them private copies of the captured
    # bytes so they never reopen live handoff, Liberty, or PDK paths.
    with TemporaryDirectory(prefix='v15-closure-') as scratch:
        root = Path(scratch)
        for name, tree in (('pdk', pdk), ('clkbuf', clkbuf), ('driver', driver), ('spef', ctrl_spef)):
            tree.snapshot(root / name)
        clkbuf_handoff.verify_handoff(root / 'clkbuf', root / 'pdk', power_dir=root / 'driver')

        # The SPEF verifier hashes the checkout lock and the deck readers load
        # its tool configuration. Supply both from the captured lock.
        snapshot = root / 'lock-snapshot.json'
        snapshot.write_bytes(tool_raw)
        load_lock, digest = env_lock.load_lock, routed.digest
        tool_inputs = load_lock(snapshot)

        def captured_lock(path=env_lock.DEFAULT_LOCK):
            return tool_inputs if Path(path) == env_lock.DEFAULT_LOCK else load_lock(path)

        def captured_digest(path):
            return tool_sha if path == spef_handoff.routed_spef.TOOL_LOCK else digest(path)

        with patch.object(env_lock, 'load_lock', captured_lock), patch.object(routed, 'digest', captured_digest):
            spef_handoff.verify_handoff(root / 'spef', root / 'pdk')


def _power_result(path):
    if (info := _lstat(path)) is not None and stat.S_ISDIR(info.st_mode):
        tree = capture_tree(path, select=lambda name: name == RESULT)
    else:
        tree = Capture({RESULT: capture_file(path)}, set())
    result = tree.object(RESULT)
    _same('pass', result.get('status'), f'{path.name} status')
    return result, tree.hashes[RESULT]


def _controller_power_totals(result, spef):
    corners = _object(result.get('corners'), 'Controller power corners')
    _inventory(corners.keys(), CORNERS.keys(), 'Controller power corners')
    for corner, selector in routed_power.WIRE_CORNER.items():
        row = corners[corner]
        selected = SPEF_CORNERS[selector]
        _same(spef[selected], row.get('spef_sha256'), f'Controller power {corner} SPEF SHA-256')
        _same(selector, row.get('spef_corner'), f'Controller power {corner} SPEF selector')
        _inventory(row['modes'].keys(), set(routed_power.functional.MODES), f'Controller power {corner} modes')
        for mode, power in row['modes'].items():
            label = f'Controller power {corner}/{mode}'
            logic, driver, combined = (power[key] for key in ('controller_logic_w', 'clock_driver_w',
                                                             'characterized_w'))
            for key in routed_power.COMPONENTS:
                expected = _number(logic[key], label) + _number(driver[key], label)
                _same(expected, _number(combined[key], label), f'{label} characterized {key}')
            delta = power['instance_switching_delta_w'].values()
            for field, part in (('switching_delta_w', 'opensta_w'), ('independent_delta_w', 'independent_w')):
                expected = fsum(_number(row[part], label) for row in delta)
                _same(expected, _number(power[field], label), f'{label} {field}')


def _routed_power(paths, pins, timing_record_sha256):
    counter, counter_sha = _power_result(paths['counter4_power'])
    controller, ctrl_sha = _power_result(paths['sram_ctrl_power'])
    _int(counter.get('schema_version'), 'Counter4 result schema', 1)
    _same('counter4', counter.get('top'), 'Counter4 routed power design')
    for name, result in (('Counter4', counter), ('SRAM controller', controller)):
        _same(pins['std_power_record_sha256'], result.get('power_record_sha256'), f'{name} power record SHA-256')
    _same(timing_record_sha256, counter.get('timing_record_sha256'), 'Counter4 timing record SHA-256')
    _same(pins['standard_power'], counter.get('candidate_liberties_sha256'), 'Counter4 power Liberty SHA-256 map')
    _same(pins['driver_record_sha256'], controller.get('driver_record_sha256'), 'SRAM controller driver record SHA-256')
    hashes = _object(controller.get('sha256'), 'SRAM controller routed power SHA-256')
    for pin, field in (('qualification_sha256', 'clock_driver_qualification'),
                       ('spef_result_sha256', 'routed_spef_result'), ('tools_lock_sha256', 'tool_lock')):
        _same(pins[pin], hashes.get(field), f'SRAM controller routed power {field} binding')
    for field, record in (('standard_power', 'std_power_record_sha256'),
                          ('clock_driver_power', 'driver_record_sha256')):
        _same(pins[field] | {POWER_RECORD: pins[record]}, hashes.get(field),
              f'SRAM controller routed power {field} binding')
    _controller_power_totals(controller, pins['corner_spef_sha256'])
    return dict(counter4_power_sha256=counter_sha, sram_ctrl_power_sha256=ctrl_sha)


def _qualification(value, master, version=None):
    label = f'{master} OpenSTA qualification'
    data = _object(value, label)
    _same(master, data.get('master'), f'{label} master')
    _int(data.get('liberty_views'), f'{label} Liberty views', 6)
    queries = _int(data.get('path_queries'), f'{label} path queries')
    controls = _int(data.get('negative_controls'), f'{label} negative controls')
    _require(queries >= MIN_PATH_QUERIES[master], f'{label}: incomplete path queries')
    _require(controls >= 2, f'{label}: fewer than two passing negative controls')
    reported = data.get('opensta_version')
    _require(type(reported) is str and reported.strip(), f'{label}: missing OpenSTA version')
    if version is not None:
        _same(version, reported, f'{label} tool version')
    return data


def _shard_coverage(value, shards, label):
    _int(value.get('present_count'), f'{label} present_count', shards)
    _int(value.get('expected_count'), f'{label} expected_count', shards)
    for key in ('missing_shards', 'invalid_shards'):
        _same([], value.get(key), f'{label} {key}')


def _collection_coverage(collection, cases, master):
    for key in ('missing', 'refused'):
        _same([], collection.get(key), f'{master} collection {key}')
    bounds = collection.get('verified_replay_bounds')
    _require(type(bounds) is list and bounds and all(type(bound) is str and bound for bound in bounds)
             and len(set(bounds)) == len(bounds), f'{master}: invalid verified replay bounds')
    samples = collection.get('samples')
    _require(type(samples) is list and len(samples) == cases, f'{master}: collection sample count differs')
    identities = set()
    label = f'{master} collection sample'
    for sample in samples:
        row = _object(sample, label)
        case = _object(row.get('case'), f'{label} case')
        _require(case, f'{label} case is empty')
        identities.add(json.dumps(case, sort_keys=True, separators=(',', ':'), allow_nan=False))
    _require(len(identities) == cases, f'{master}: duplicate collection sample cases')


def _member_views(master):
    return {(corner, view): f'{master.lower()}__{tag}__{view}.lib'
            for corner, (_, _, tag) in CORNERS.items() for view in ('min', 'max')}


def _member(path, master, shards, cases, version):
    names = _member_views(master)
    published = {RECORD, *(f'published/{name}' for name in names.values())}
    required = {PIPELINE, REDUCE, COLLECTION, *published}
    tree = capture_tree(path, select=lambda name: name in required or name.startswith('published/'))
    pipeline = tree.object(PIPELINE)
    _int(pipeline.get('schema_version'), f'{master} pipeline schema version', 1)
    for key, value in (('status', 'pass'), ('mode', 'run'), ('master', master)):
        _same(value, pipeline.get(key), f'{master} pipeline {key}')
    _inventory(tree.files.keys(), required, f'{master} release files')
    _require(not any(name.startswith('published/') for name in tree.directories),
             f'{master}: unexpected directories in the published Liberty release')
    reduce, collection, record = map(tree.object, (REDUCE, COLLECTION, RECORD))
    stages = _object(pipeline.get('stages'), f'{master} pipeline stages')
    _inventory(stages.keys(), STAGES, f'{master} pipeline stages')
    for name, stage in stages.items():
        _same('pass', stage.get('status'), f'{master} {name} status')
    # The producer passes install only after KLayout and the cross-view checks succeed.
    _require(stages['install'].get('legacy_verified') is True, f'{master}: legacy installation was not verified')
    qualification = _qualification(stages['opensta'].get('qualification'), master, version)

    _same('complete', reduce.get('status'), f'{master} reducer status')
    _shard_coverage(reduce, shards, f'{master} reducer')
    _shard_coverage(stages['reduce'], shards, f'{master} pipeline reducer')
    for label, data in (('collection', collection), ('reducer', reduce)):
        _require(data.get('complete') is True, f'{master} {label}: incomplete coverage')
        for key in ('completed_cases', 'expected_cases'):
            _int(data.get(key), f'{master} {label} {key}', cases)
    _collection_coverage(collection, cases, master)

    collection_sha, record_sha = (tree.hashes[name] for name in (COLLECTION, RECORD))
    for label, data, key in (
            ('pipeline', pipeline, 'collection_sha256'), ('reducer', reduce, 'collection_json_sha256'),
            ('pipeline reduce', stages['reduce'], 'collection_sha256'),
            ('pipeline publish', stages['publish'], 'collection_sha256'), ('publication record', record,
                                                                          'collection_sha256')):
        _same(collection_sha, data.get(key), f'{master} {label} collection SHA-256')
    for label, data in [('pipeline', pipeline), *((name, stages[name]) for name in ('publish', 'install', 'opensta'))]:
        _same(record_sha, data.get('record_sha256'), f'{master} {label} record SHA-256')
    freeze = _digest(pipeline.get('freeze_sha256'), f'{master} freeze SHA-256')
    for label, data in (('reduce', stages['reduce']), ('publish', stages['publish']), ('publication record', record)):
        _same(freeze, data.get('freeze_sha256'), f'{master} {label} freeze SHA-256')

    _same(master, record.get('master'), f'{master} publication record master')
    _same('zpdk45-sram-liberty-v2', record.get('schema'), f'{master} publication schema')
    _same(MEASURED, record.get('provenance'), f'{master} publication provenance')
    entries = record.get('files')
    _require(type(entries) is list and len(entries) == len(names), f'{master}: expected six published Liberty views')
    liberty = {}
    for entry in entries:
        name = names.get((entry.get('corner'), entry.get('view')))
        _require(name is not None and name == entry.get('filename') and name not in liberty,
                 f'{master}: invalid or duplicate published Liberty view')
        liberty[name] = tree.hashes[f'published/{name}']
        _same(liberty[name], entry.get('sha256'), f'{master} {name} publication SHA-256')
    return dict(pipeline_result_sha256=tree.hashes[PIPELINE], reduce_status_sha256=tree.hashes[REDUCE],
                collection_sha256=collection_sha, record_sha256=record_sha, freeze_sha256=freeze,
                liberty_sha256=liberty, shards=shards, cases=cases, klayout='pass', qualification=qualification)


def _live_manifest(paths, pin):
    tool_raw = capture_file(paths['tools_lock'])
    lock = _object(_json(tool_raw, 'Tool lock'), 'Tool lock')
    version = _opensta_version(lock)
    tool_sha = _hash(tool_raw)
    pdk = capture_tree(paths['pdk'])
    standard = _standard_power(capture_tree(paths['std_power_dir']), pdk, pin)
    clkbuf, driver, spef = (capture_tree(paths[key]) for key in ('clkbuf_handoff', 'driver_power_dir',
                                                               'ctrl_spef_handoff'))
    pins = _handoffs(pdk, clkbuf, driver, spef, tool_sha)
    pins.update(tools_lock_sha256=tool_sha, standard_power=standard, std_power_record_sha256=pin)
    pins.update(_routed_power(paths, pins, pdk.hashes[TIMING_RECORD]))
    members = {master: _member(paths[key], master, shards, cases, version)
               for key, (master, shards, cases) in MEMBERS.items()}
    _verify_native(pdk, clkbuf, driver, spef, tool_raw, tool_sha)
    manifest = dict(schema_version=1, release='1.5', inventory=[MANIFEST], sram_shards=SHARD_TOTAL,
                    sram_members=members, **pins)
    return dict(manifest, manifest_sha256=_hash(_canonical(manifest)))


def _check_manifest(tree):
    tree.exact({MANIFEST}, 'Closure')
    manifest = tree.object(MANIFEST)
    fields = {'schema_version', 'release', 'inventory', 'sram_shards', 'sram_members', 'manifest_sha256',
              'timing_views_sha256', 'corner_spef_sha256', 'standard_power', 'clock_driver_power', *HASH_FIELDS}
    _inventory(manifest.keys(), fields, 'Closure manifest')
    _int(manifest['schema_version'], 'Closure schema version', 1)
    _same('1.5', manifest['release'], 'Closure release')
    _same([MANIFEST], manifest['inventory'], 'Closure inventory')
    _int(manifest['sram_shards'], 'Closure SRAM shards', SHARD_TOTAL)
    for field in HASH_FIELDS:
        _digest(manifest[field], field)
    for field, keys in (('timing_views_sha256', DRIVER_VIEWS), ('corner_spef_sha256', set(SPEF_CORNERS.values())),
                        ('standard_power', STANDARD_VIEWS), ('clock_driver_power', DRIVER_VIEWS)):
        _digest_map(manifest[field], keys, field)

    members = _object(manifest['sram_members'], 'Closure SRAM members')
    _inventory(members.keys(), {master for master, _, _ in MEMBERS.values()}, 'Closure SRAM members')
    for master, shards, cases in MEMBERS.values():
        member = _object(members[master], master)
        _inventory(member.keys(), {'shards', 'cases', 'klayout', 'qualification', 'liberty_sha256',
                                   *MEMBER_HASH_FIELDS}, master)
        _int(member['shards'], f'{master} shards', shards)
        _int(member['cases'], f'{master} cases', cases)
        _same('pass', member['klayout'], f'{master} KLayout status')
        _qualification(member['qualification'], master)
        for field in MEMBER_HASH_FIELDS:
            _digest(member[field], f'{master}.{field}')
        _digest_map(member['liberty_sha256'], set(_member_views(master).values()), f'{master} Liberty views')

    payload = {key: value for key, value in manifest.items() if key != 'manifest_sha256'}
    _same(_hash(_canonical(payload)), manifest['manifest_sha256'], 'Closure manifest SHA-256')
    _same(_canonical(manifest), tree.files[MANIFEST], 'Canonical closure manifest bytes')
    return manifest


def _separate(path, inputs):
    for source in inputs:
        if path.is_relative_to(source) or source.is_relative_to(path):
            raise ValueError(f'Closure and artifact paths must be separate: {path} overlaps {source}')


@contextmanager
def output_lock(parent_fd):
    fcntl.flock(parent_fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(parent_fd, fcntl.LOCK_UN)


def _publish(out, manifest):
    with open_directory(out.parent, create=True) as parent_fd, output_lock(parent_fd):
        # Linux procfs anchors staging and cleanup to the same parent as renameat2.
        prefix = '.v15-closure-'
        if out.name.startswith(prefix):
            prefix = '.closure-stage-'
        with TemporaryDirectory(prefix=prefix, dir=f'/proc/self/fd/{parent_fd}') as stage:
            name = Path(stage).name
            with open_entry(parent_fd, name, directory=True) as stage_fd:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(MANIFEST, flags, 0o600, dir_fd=stage_fd), 'wb') as stream:
                    stream.write(_canonical(manifest))
                staged = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                _require(os.path.samestat(os.fstat(stage_fd), staged),
                         'Closure staging entry changed before publication')
                clkbuf_handoff._rename_noreplace(parent_fd, name, out.name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    seal = commands.add_parser('seal', help='verify live artifacts and publish a new closure', allow_abbrev=False)
    verify = commands.add_parser(
        'verify', help='verify a closure, optionally against all live inputs', allow_abbrev=False)
    seal.add_argument('--out', required=True, type=Path)
    verify.add_argument('--closure', required=True, type=Path)
    for command in (seal, verify):
        for name in INPUTS:
            command.add_argument('--' + name.replace('_', '-'), type=Path, required=command is seal)
        command.add_argument('--std-power-record-sha256', metavar='SHA256', default=POWER_RECORD_SHA256,
                             help='override the production standard-cell power record pin')
    args = parser.parse_args(argv)
    try:
        paths = {name: safe_path(getattr(args, name)) for name in INPUTS if getattr(args, name) is not None}
        pin = _digest(args.std_power_record_sha256, 'Standard-cell power record pin')
        if args.command == 'seal':
            out = safe_path(args.out)
            _separate(out, paths.values())
            manifest = _live_manifest(paths, pin)
            _publish(out, manifest)
        else:
            closure = safe_path(args.closure)
            _separate(closure, paths.values())
            manifest = _check_manifest(capture_tree(closure))
            _same(pin, manifest['std_power_record_sha256'], 'Sealed standard-cell power record pin')
            if paths:
                _require(paths.keys() == set(INPUTS), 'Live verification requires all artifact inputs')
                live = _live_manifest(paths, pin)
                _same(_canonical(manifest), _canonical(live), 'Sealed closure and live artifacts')
    except (ArithmeticError, AssertionError, AttributeError, IndexError, KeyError, OSError, RecursionError,
            RuntimeError, TypeError, ValueError) as exc:
        print(f'v15_release_closure: {exc}', file=sys.stderr)
        return 2
    print(f'PASS: {SHARD_TOTAL} SRAM shards, manifest_sha256={manifest["manifest_sha256"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
