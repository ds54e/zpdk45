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
from decimal import Decimal
import fcntl
from hashlib import sha256
from itertools import combinations, product
import json
from math import fsum, isclose, isfinite, ulp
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
from generators.sram.contract import resolve_member
from generators.sram.liberty_release import MEASURED
from generators.sram.timing.liberty import check_pair_bounds, read_library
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
COUNTER_POWER_COMPONENTS = ('internal', 'switching', 'leakage', 'total')
COUNTER_POWER_GROUPS = ('Sequential', 'Combinational', 'Clock', 'Macro', 'Pad', 'Total')
COUNTER_CLOCK_PERIOD_PS = 2000
COUNTER_CLOCK_CYCLES = 32
COUNTER_OUTPUT_LOAD_PF = Decimal('0.004')  # set_load in examples/digital/counter4/counter4.sdc.
COUNTER_POWER_DIGITS = 5  # Digits after the decimal point in the OpenSTA power report.
COUNTER_SWITCHING_BAND = Decimal('0.01')  # Native per-instance VCD reconciliation band.
COUNTER_WIRE_REL_ROUNDING = Decimal(2)**-18  # Allow for single-precision SPEF accumulation and unit conversion.
COUNTER_CAP_REPORT_ROUNDING_PF = Decimal('5e-16')  # Half a digit in the 15-place pF report.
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
        tree = capture_tree(path)
        tree.exact({RESULT}, f'{path.name} power result')
    else:
        tree = Capture({RESULT: capture_file(path)}, set())
    result = tree.object(RESULT)
    _same('pass', result.get('status'), f'{path.name} status')
    return result, tree.hashes[RESULT]


def _counter_numbers(row, keys, label, *, signed=False):
    row = _object(row, label)
    _inventory(row.keys(), set(keys), label)
    values = {key: Decimal(str(_number(value, f'{label} {key}'))) for key, value in row.items()}
    _require(signed or all(value >= 0 for value in values.values()), f'{label}: negative measurement')
    return values


def _counter_interval(bounds, label):
    _require(type(bounds) is list and len(bounds) == 2, f'{label}: expected two bounds')
    low, high = (Decimal(str(_number(value, label))) for value in bounds)
    _require(0 <= low <= high, f'{label}: invalid bounds')
    return low, high


def _counter_half_digit(value):
    # JSON drops trailing zeroes from the original scientific notation.
    reported = Decimal(format(value, f'.{COUNTER_POWER_DIGITS}e'))
    return Decimal(5).scaleb(reported.as_tuple().exponent - 1) if reported else Decimal(0)


def _counter_power_sum(measured, expected, label, *, allowance=Decimal(0)):
    tolerance = _counter_half_digit(measured) + allowance
    _require(abs(measured - expected) <= tolerance,
             f'{label}: {measured} W versus {expected} W (allowance {tolerance} W)')


def _counter_measurement(row, corner, label, spef, *, placement=False):
    _, coupling_f, ground_by_net, incident_ff = spef
    voltage = CORNERS[corner][0]
    _same(voltage, _number(row['voltage_v'], f'{label} voltage'), f'{label} voltage')
    quantities = _object(row['power'], label)
    _inventory(quantities.keys(), {'w', 'nw', 'uw'}, f'{label} power units')
    watts = _counter_numbers(quantities['w'], COUNTER_POWER_COMPONENTS, f'{label} power w')
    _require(all(value > 0 for value in watts.values()), f'{label}: design power must be positive')
    for unit, scale in (('nw', 9), ('uw', 6)):
        scaled = _counter_numbers(quantities[unit], COUNTER_POWER_COMPONENTS, f'{label} power {unit}')
        _same({key: float(value.scaleb(scale)) for key, value in watts.items()},
              {key: float(value) for key, value in scaled.items()}, f'{label} power {unit} conversion')

    native = _object(row['native_power_groups_w'], label)
    _inventory(native.keys(), set(COUNTER_POWER_GROUPS), f'{label} native power groups')
    groups = {}
    for name in COUNTER_POWER_GROUPS:
        component = _counter_numbers(native[name], COUNTER_POWER_COMPONENTS, f'{label} native {name}')
        groups[name] = component
        if name == 'Total':
            _same(watts, component, f'{label} native power total')
        values = [component[key] for key in COUNTER_POWER_COMPONENTS[:3]]
        _counter_power_sum(component['total'], sum(values), f'{label} {name} component sum',
                           allowance=sum(_counter_half_digit(value) for value in values))
    for key in COUNTER_POWER_COMPONENTS:
        values = [groups[name][key] for name in COUNTER_POWER_GROUPS if name != 'Total']
        _counter_power_sum(watts[key], sum(values), f'{label} {key} group sum',
                           allowance=sum(_counter_half_digit(value) for value in values))

    bounds = _object(row['vcd_switching_bounds_w'], f'{label} VCD switching bounds')
    loads = _object(row['native_capacitance_pf'], f'{label} net capacitances')
    _require(bounds, f'{label}: missing VCD switching measurements')
    _inventory(loads.keys(), ground_by_net.keys(), f'{label} native load net inventory')
    intervals = [_counter_interval(interval, f'{label} VCD switching {instance}')
                 for instance, interval in bounds.items()]
    low, high = map(sum, zip(*intervals))
    switching = watts['switching']
    rounding = _counter_half_digit(switching)
    # Each instance half-digit is at most this fraction of its printed power.
    # The producer counts it against the VCD bounds and again in the design sum.
    half_digit_ratio = Decimal(5).scaleb(-COUNTER_POWER_DIGITS - 1)
    instance_rounding = (switching + rounding) * half_digit_ratio / (1 - half_digit_ratio)
    allowance = (low + high) / 2 * COUNTER_SWITCHING_BAND + rounding + 2 * instance_rounding
    _require(low - allowance <= switching <= high + allowance, f'{label}: VCD switching differs from power')
    has_load = False
    wire_bounds = {}
    for net, values in loads.items():
        _inventory(_object(values, label).keys(), {'pin_pf', 'wire_pf', 'total_pf'}, f'{label} {net} capacitance')
        (pin_low, pin_high), (wire_low, wire_high), (total_low, total_high) = (
            _counter_interval(values[field], f'{label} {net} {field}') for field in ('pin_pf', 'wire_pf', 'total_pf')
        )
        wire_bounds[net] = wire_low, wire_high
        if placement:
            ground_pf = Decimal.from_float(ground_by_net[net]).scaleb(12)
            rounding = ground_pf * COUNTER_WIRE_REL_ROUNDING + COUNTER_CAP_REPORT_ROUNDING_PF
            _require(ground_pf - rounding <= wire_low <= wire_high <= ground_pf + rounding,
                     f'{label} {net}: wire capacitance differs from SPEF ground')
        cross = (pin_low + wire_high, pin_high + wire_low)
        for measured, low, high in ((total_low, pin_low + wire_low, min(cross)),
                                    (total_high, max(cross), pin_high + wire_high)):
            nearest = min(max(measured, low), high)
            # Allow for single-precision arithmetic and three 15-place pF reports.
            rounding = (measured + nearest) * Decimal(2)**-23 + Decimal('1.5e-15')
            _require(abs(measured - nearest) <= rounding, f'{label} {net}: total capacitance differs')
        has_load = has_load or total_high > 0
    _require(has_load, f'{label}: positive switching power requires a positive total load')
    if not placement:
        coupling_pf = coupling_f.scaleb(12)
        for net, (wire_low, wire_high) in wire_bounds.items():
            ground_pf = Decimal.from_float(ground_by_net[net]).scaleb(12)
            # Each physical mutual capacitor can contribute at most once to this net.
            maximum = ground_pf + coupling_pf
            lower_rounding = ground_pf * COUNTER_WIRE_REL_ROUNDING + COUNTER_CAP_REPORT_ROUNDING_PF
            upper_rounding = maximum * COUNTER_WIRE_REL_ROUNDING + COUNTER_CAP_REPORT_ROUNDING_PF
            _require(ground_pf - lower_rounding <= wire_low <= wire_high <= maximum + upper_rounding,
                     f'{label} {net}: wire capacitance outside SPEF ground and coupling bounds')
        incident_pf = incident_ff.scaleb(-3)
        rounding = incident_pf * COUNTER_WIRE_REL_ROUNDING + len(loads) * COUNTER_CAP_REPORT_ROUNDING_PF
        _require(all(abs(sum(bounds) - incident_pf) <= rounding for bounds in zip(*wire_bounds.values())),
                 f'{label}: wire capacitance sum differs from SPEF incident total')
    return watts


def _compare_counter_pin_loads(first, second, label):
    # The same netlist, Liberty view and SDC fix the pin loads across wire models.
    other_loads = second['native_capacitance_pf']
    for net, load in first['native_capacitance_pf'].items():
        for before, after in zip(load['pin_pf'], other_loads[net]['pin_pf']):
            low, high = sorted((Decimal(str(before)), Decimal(str(after))))
            # Allow for single-precision conversion and rounding in both pF reports.
            rounding = high * Decimal(2)**-23 + 2 * COUNTER_CAP_REPORT_ROUNDING_PF
            _require(high - low <= rounding, f'{label} {net}: pin capacitance differs')


def _compare_counter_wire_loads(readings):
    # Each extraction fixes the wire loads independently of the Liberty view.
    for (reference, first), (label, second) in combinations(readings, 2):
        for net, load in first['native_capacitance_pf'].items():
            other = second['native_capacitance_pf'][net]['wire_pf']
            _require(all(isclose(a, b, rel_tol=1e-6, abs_tol=1e-12) for a, b in zip(load['wire_pf'], other)),
                     f'{label} {net}: wire capacitance differs for the same SPEF ({reference})')


def _counter_output_nets(row, nets, label):
    label = f'{label} coverage.pins_by_net'
    coverage = _object(_object(row, label).get('coverage'), label)
    pins_by_net = _object(coverage.get('pins_by_net'), label)
    outputs = tuple(f'q[{bit}]' for bit in range(4))
    output_nets = {}
    for net, pins in pins_by_net.items():
        _require(net in nets, f'{label}: unknown net {net}')
        _require(type(pins) is list and all(type(pin) is str for pin in pins),
                 f'{label} {net}: expected a list of pin names')
        for pin in pins:
            if pin in outputs:
                _require(pin not in output_nets, f'{label}: duplicate output pin {pin}')
                output_nets[pin] = net
    _inventory(output_nets.keys(), set(outputs), f'{label} Counter4 output pins')
    mapped_nets = tuple(output_nets[pin] for pin in outputs)
    _require('clk' not in mapped_nets and len(set(mapped_nets)) == len(outputs),
             f'{label}: expected a distinct non-clock net for each Counter4 output pin')
    return mapped_nets


def _counter_vcd_rates(result, nets, output_nets):
    label = 'Counter4 VCD activity'
    activity = _object(result.get('activity'), label)
    period = _int(activity['clock_period_ps'], f'{label} clock period', COUNTER_CLOCK_PERIOD_PS)
    cycles = _int(activity['clock_cycles'], f'{label} clock cycles', COUNTER_CLOCK_CYCLES)
    interval = activity['interval_ps']
    _require(type(interval) is list and interval == [0, period * cycles]
             and all(type(tick) is int for tick in interval),
             f'{label}: interval must span {cycles} clock cycles from zero')
    duration = Decimal(str(_number(activity['duration_s'], f'{label} duration')))
    _same(Decimal(interval[1] - interval[0]).scaleb(-12), duration, f'{label} duration')
    counts = _object(activity['per_net'], label)
    _inventory(counts.keys(), nets, f'{label} net inventory')
    _require('clk' in counts, f'{label}: missing external clock')
    output_bits = {net: bit for bit, net in enumerate(output_nets)}
    transitions = {}
    for net, trace in counts.items():
        summary = _object(trace, f'{label} {net}')
        rises, falls = summary['rises'], summary['falls']
        _require(all(type(count) is int and count >= 0 for count in (rises, falls)),
                 f'{label} {net}: expected non-negative integer transition counts')
        initial, final = summary['initial'], summary['final']
        _require(all(type(bit) is int and bit in (0, 1) for bit in (initial, final)),
                 f'{label} {net}: expected binary endpoints')
        _require(rises + falls > 0 and rises - falls == final - initial,
                 f'{label} {net}: invalid binary transition history')
        if net == 'clk':
            _same((cycles, cycles, 0, 0), (rises, falls, initial, final), f'{label} clock summary')
        if net in output_bits:
            bit = output_bits[net]
            expected = cycles >> (bit + 1)
            _same((expected, expected, 0, 0), (rises, falls, initial, final),
                  f'{label} q[{bit}] on {net} summary')
        transitions[net] = rises + falls
    # The external clock driver consumes power outside Counter4.
    return {net: Decimal(count).scaleb(-12) / (2 * duration)
            for net, count in transitions.items() if net != 'clk'}


def _compare_counter_vcd_loads(row, reference, rates, output_nets, label):
    loads = row['native_capacitance_pf']
    _same(output_nets, _counter_output_nets(row, loads, label), f'{label} Counter4 output pin mapping')
    _same(reference['coverage'], row['coverage'], f'{label} Counter4 pin coverage')
    # Allow for single-precision OpenSTA arithmetic and pF unit conversion.
    minimum_pin_pf = COUNTER_OUTPUT_LOAD_PF * (1 - Decimal('1e-6'))
    for net in output_nets:
        _require(all(Decimal(str(pin_pf)) >= minimum_pin_pf for pin_pf in loads[net]['pin_pf']),
                 f'{label} {net}: pin capacitance below Counter4 external load of {COUNTER_OUTPUT_LOAD_PF} pF')
    voltage_squared = Decimal(str(row['voltage_v']))**2
    bounds = row['vcd_switching_bounds_w']
    _inventory(bounds.keys(), reference['vcd_switching_bounds_w'].keys(), f'{label} VCD instance inventory')
    for endpoint in range(2):
        reported = sum(Decimal(str(interval[endpoint])) for interval in bounds.values())
        expected = voltage_squared * sum(rate * Decimal(str(loads[net]['total_pf'][endpoint]))
                                         for net, rate in rates.items())
        # Allow binary64 JSON rounding of the duration, loads and instance bounds.
        rounding = expected * Decimal(2)**-49
        _require(abs(reported - expected) <= rounding,
                 f'{label}: VCD switching bound differs from activity and total loads')


def _counter_power_totals(result):
    measurements = _object(result.get('measurements'), 'Counter4 measurements')
    _inventory(measurements.keys(), counter_inputs.CELL_WIRE.keys(), 'Counter4 measurement corners')
    sweep = _object(result.get('tt_switching_over_wire_corners'), 'Counter4 switching sweep')
    views = set(counter_inputs.VIEWS)
    _inventory(sweep.keys(), views, 'Counter4 switching sweep views')
    wires = _object(result.get('routed_spef'), 'Counter4 routed SPEF')
    wire_corners = counter_inputs.WIRE_CORNERS
    _inventory(wires.keys(), set(wire_corners), 'Counter4 routed wire corners')
    for view, rows in sweep.items():
        label = f'Counter4 tt/{view} switching sweep'
        _inventory(_object(rows, label).keys(), set(wire_corners), label)

    def capacitance(row, label):
        report = _object(row['wire_capacitance'], label)

        def nonnegative(raw, key):
            value = float(_number(raw, f'{label} {key}'))
            _require(value >= 0, f'{label} {key}: negative capacitance')
            return value

        fields = ('ground_f', 'coupling_f', 'total_f', 'total_ff', 'incident_total_ff')
        values = [nonnegative(report[key], key) for key in fields]
        ground, coupling, total_f, total_ff, incident_ff = map(Decimal.from_float, values)
        # The producer sums in Decimal and rounds each receipt field to a JSON float.
        ground_ulp, coupling_ulp, total_ulp, ff_ulp, incident_ulp = (Decimal.from_float(ulp(v)) for v in values)
        expected = ground + coupling
        rounding = ground_ulp + coupling_ulp
        _require(abs(total_f - expected) <= rounding + total_ulp, f'{label}: total_f capacitance differs')
        _require(abs(total_ff - expected.scaleb(15)) <= rounding.scaleb(15) + ff_ulp,
                 f'{label}: total_ff capacitance differs')
        incident = (ground + 2 * coupling).scaleb(15)
        _require(abs(incident_ff - incident) <= (ground_ulp + 2 * coupling_ulp).scaleb(15) + incident_ulp,
                 f'{label}: incident_total_ff capacitance differs')
        ground_nets = _object(report['ground_by_net_f'], f'{label} ground_by_net_f')
        _require(ground_nets, f'{label}: empty ground net inventory')
        by_net = {net: nonnegative(raw, f'ground_by_net_f {net}') for net, raw in ground_nets.items()}
        ground_sum = sum(map(Decimal.from_float, by_net.values()))
        net_rounding = sum(Decimal.from_float(ulp(value)) for value in by_net.values())
        _require(abs(ground - ground_sum) <= ground_ulp + net_rounding, f'{label}: ground_f net sum differs')
        return float(total_ff), coupling, by_net, incident_ff

    placement_label = 'Counter4 placement SPEF'
    placement_spef = capacitance(result['placement_spef'], placement_label)
    placement, placement_coupling, placement_ground, _ = placement_spef
    _require(placement_coupling == 0, f'{placement_label}: coupling capacitance must be zero')
    routed_caps = {wire: capacitance(wires[wire], f'Counter4 {wire} SPEF') for wire in wire_corners}
    _, _, typical_ground, _ = routed_caps['typ']
    _inventory(placement_ground.keys(), typical_ground.keys(), f'{placement_label} ground net inventory')
    for lower, upper in zip(wire_corners, wire_corners[1:]):
        _, lower_coupling, lower_ground, _ = routed_caps[lower]
        _, upper_coupling, upper_ground, _ = routed_caps[upper]
        label = 'Counter4 routed SPEF'
        _inventory(lower_ground.keys(), upper_ground.keys(), f'{label} {lower}/{upper} ground net inventory')
        # Rounding to float preserves order but can make distinct readings equal.
        for net, value in lower_ground.items():
            _require(upper_ground[net] > 0, f'{label}: ground capacitance for {net} must be positive at {upper}')
            _require(value <= upper_ground[net],
                     f'{label}: ground capacitance for {net} decreases from {lower} to {upper}')
        _require(upper_coupling > 0, f'{label}: coupling capacitance must be positive at {upper}')
        _require(lower_coupling <= upper_coupling, f'{label}: coupling capacitance decreases from {lower} to {upper}')

    reference = sweep['max']['typ']
    output_nets = _counter_output_nets(reference, typical_ground, 'Counter4 tt/max switching sweep typ')
    rates = _counter_vcd_rates(result, typical_ground.keys(), output_nets)
    wire_readings = {wire: [] for wire in (*wire_corners, 'placement')}
    for corner, wire in counter_inputs.CELL_WIRE.items():
        rows = _object(measurements[corner], f'Counter4 {corner}')
        _inventory(rows.keys(), views, f'Counter4 {corner} views')
        routed_spef = routed_caps[wire]
        routed_cap = routed_spef[0]
        for view, row in rows.items():
            label = f'Counter4 {corner}/{view}'
            _same(wire, row.get('wire_corner'), f'{label} wire corner')
            routed_w = _counter_measurement(row['routed'], corner, f'{label} routed', routed_spef)
            placement_w = _counter_measurement(row['placement'], corner, f'{label} placement',
                                               placement_spef, placement=True)
            _compare_counter_pin_loads(row['routed'], row['placement'], f'{label} routed/placement')
            delta = row['routed_minus_placement']
            _inventory(_object(delta['power'], label).keys(), {'w', 'nw', 'uw'}, f'{label} delta units')
            for unit, scale in (('w', 0), ('nw', 9), ('uw', 6)):
                values = _counter_numbers(delta['power'][unit], COUNTER_POWER_COMPONENTS, f'{label} delta {unit}',
                                          signed=True)
                _same({key: float((routed_w[key] - placement_w[key]).scaleb(scale)) for key in routed_w},
                      {key: float(value) for key, value in values.items()}, f'{label} delta {unit}')
            expected = routed_cap - placement
            measured = _number(delta['capacitance_ff'], f'{label} capacitance delta')
            # The producer subtracts before converting from Decimal to JSON floats.
            _require(abs(expected - measured) <= ulp(routed_cap) + ulp(placement) + ulp(measured),
                     f'{label} capacitance delta differs')
            for kind, extraction in (('routed', wire), ('placement', 'placement')):
                reading_label = f'{label} {kind}'
                _compare_counter_vcd_loads(row[kind], reference, rates, output_nets, reading_label)
                wire_readings[extraction].append((reading_label, row[kind]))
    for view, rows in sweep.items():
        label = f'Counter4 tt/{view} switching sweep'
        _same(measurements['tt'][view]['routed'], rows['typ'], f'{label} typical measurement')
        low, typ, high = (
            _counter_measurement(rows[wire], 'tt', f'{label} {wire}', routed_caps[wire])['switching']
            for wire in wire_corners
        )
        for wire in ('low', 'high'):
            _compare_counter_pin_loads(rows['typ'], rows[wire], f'{label} {wire}/typ')
            _compare_counter_vcd_loads(rows[wire], reference, rates, output_nets, f'{label} {wire}')
            wire_readings[wire].append((f'{label} {wire}', rows[wire]))
        _require(low < typ < high, f'{label}: switching power must increase with the wire corner')
    for readings in wire_readings.values():
        _compare_counter_wire_loads(readings)
    for lower, upper in zip(wire_corners, wire_corners[1:]):
        _, lower_coupling, lower_ground, _ = routed_caps[lower]
        _, upper_coupling, upper_ground, _ = routed_caps[upper]
        coupling_increase = (upper_coupling - lower_coupling).scaleb(12)
        coupling_sum = (lower_coupling + upper_coupling).scaleb(12)
        for (_, first), (_, second) in product(wire_readings[lower], wire_readings[upper]):
            for net, load in first['native_capacitance_pf'].items():
                before_ground = Decimal.from_float(lower_ground[net]).scaleb(12)
                after_ground = Decimal.from_float(upper_ground[net]).scaleb(12)
                # Sum the two wire rounding allowances, each bounded by ground plus all coupling.
                rounding = ((before_ground + after_ground + coupling_sum) * COUNTER_WIRE_REL_ROUNDING
                            + 2 * COUNTER_CAP_REPORT_ROUNDING_PF)
                other = second['native_capacitance_pf'][net]['wire_pf']
                for before, after in zip(load['wire_pf'], other):
                    change = (Decimal(str(after)) - after_ground) - (Decimal(str(before)) - before_ground)
                    label = f'Counter4 {lower}/{upper} {net}: incident coupling capacitance'
                    _require(change >= -rounding, f'{label} decreases')
                    _require(change <= coupling_increase + rounding, f'{label} grows beyond the design increase')


def _controller_power_totals(result, spef):
    corners = _object(result.get('corners'), 'Controller power corners')
    _inventory(corners.keys(), CORNERS.keys(), 'Controller power corners')
    reference_modes = corners['tt']['modes']
    instances = _object(reference_modes['idle']['instance_switching_delta_w'], 'Controller power instances')
    signal_pins = _int(result['counts'].get('signal_pins'), 'Controller power signal pins')
    for corner, selector in routed_power.WIRE_CORNER.items():
        row = corners[corner]
        selected = SPEF_CORNERS[selector]
        _same(spef[selected], row.get('spef_sha256'), f'Controller power {corner} SPEF SHA-256')
        _same(selector, row.get('spef_corner'), f'Controller power {corner} SPEF selector')
        _inventory(row['modes'].keys(), set(routed_power.functional.MODES), f'Controller power {corner} modes')
        for mode, power in row['modes'].items():
            label = f'Controller power {corner}/{mode}'
            # Each mode replays the same stimulus on the same routed netlist at every corner.
            _int(power.get('annotated_signal_pins'), f'{label} annotated signal pins', signal_pins)
            _int(power.get('duration_ps'), f'{label} activity duration')
            _digest(power.get('vcd_sha256'), f'{label} VCD SHA-256')
            for field in ('operations', 'duration_ps', 'vcd_sha256'):
                _same(_canonical(reference_modes[mode][field]), _canonical(power[field]), f'{label} {field}')
            logic, driver, combined = (power[key] for key in ('controller_logic_w', 'clock_driver_w',
                                                             'characterized_w'))
            for key in routed_power.COMPONENTS:
                expected = _number(logic[key], label) + _number(driver[key], label)
                _same(expected, _number(combined[key], label), f'{label} characterized {key}')
            delta = _object(power['instance_switching_delta_w'], f'{label} instance switching delta')
            _inventory(delta.keys(), instances.keys(), f'{label} instance switching inventory')
            for field, part in (('switching_delta_w', 'opensta_w'), ('independent_delta_w', 'independent_w')):
                expected = fsum(_number(row[part], label) for row in delta.values())
                _same(expected, _number(power[field], label), f'{label} {field}')
    routed_power.corner_sanity(corners)


def _routed_power(paths, pins, timing_record_sha256):
    counter, counter_sha = _power_result(paths['counter4_power'])
    controller, ctrl_sha = _power_result(paths['sram_ctrl_power'])
    _int(counter.get('schema_version'), 'Counter4 result schema', 1)
    _same('counter4', counter.get('top'), 'Counter4 routed power design')
    for name, result in (('Counter4', counter), ('SRAM controller', controller)):
        _same(pins['std_power_record_sha256'], result.get('power_record_sha256'), f'{name} power record SHA-256')
    _same(timing_record_sha256, counter.get('timing_record_sha256'), 'Counter4 timing record SHA-256')
    _same(pins['standard_power'], counter.get('candidate_liberties_sha256'), 'Counter4 power Liberty SHA-256 map')
    _counter_power_totals(counter)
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
    _inventory(data.keys(), {'master', 'liberty_views', 'path_queries', 'negative_controls', 'opensta_version'}, label)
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


def _member(path, master, shards, cases, version, pdk):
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
    contract = resolve_member(master)
    installed = Path(contract.data['library']) / 'liberty'
    liberty = {}
    parsed = {}
    for entry in entries:
        corner, view = entry.get('corner'), entry.get('view')
        name = names.get((corner, view))
        _require(name is not None and name == entry.get('filename') and name not in liberty,
                 f'{master}: invalid or duplicate published Liberty view')
        liberty[name] = tree.hashes[f'published/{name}']
        _same(liberty[name], entry.get('sha256'), f'{master} {name} publication SHA-256')
        try:
            parsed[corner, view] = read_library(tree.files[f'published/{name}'].decode('ascii'), corner, view,
                                                contract=contract, measured=True)
        except ValueError as exc:
            raise ValueError(f'{master} {name}: invalid published Liberty: {exc}') from exc
        _same(liberty[name], pdk.hashes.get((installed / name).as_posix()),
              f'{master} {name} installed Liberty SHA-256')
    _same(record_sha, pdk.hashes.get((installed / Path(RECORD).name).as_posix()),
          f'{master} installed publication record SHA-256')
    for corner in CORNERS:
        try:
            check_pair_bounds(parsed[corner, 'min'], parsed[corner, 'max'])
        except ValueError as exc:
            raise ValueError(f'{master} {corner}: invalid published Liberty pair: {exc}') from exc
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
    members = {master: _member(paths[key], master, shards, cases, version, pdk)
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
        print(f'release_closure: {exc}', file=sys.stderr)
        return 2
    print(f'PASS: {SHARD_TOTAL} SRAM shards, manifest_sha256={manifest["manifest_sha256"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
