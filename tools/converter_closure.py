# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run or verify the five-stage predictive dual-domain converter closure."""

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, DecimalException, localcontext, ROUND_FLOOR
import errno
import fcntl
import grp
from hashlib import sha256
from io import StringIO
from itertools import combinations
import json
from math import isfinite
import os
from pathlib import Path
import pwd
import re
import stat
import struct
import subprocess
import sys
from tempfile import mkdtemp
from xml.etree.ElementTree import ParseError

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT
from checks.contract_core import EvidenceError, is_sha256
from checks.digital.ramp.check import SYNCHRONIZERS
from checks.mixed import comparator_compact_pex_check as comparator_check
from checks.mixed import comparator_pex_check as qualification
from checks.mixed import dual_domain_compact_die_check as physical
from checks.mixed import dual_domain_conversion_check as conversion
from examples.analog import comparator_pex as comparator
from examples.mixed.converter import dual_domain_bench as bench
from examples.mixed.converter import dual_domain_compact_die as compact
from examples.mixed.converter import dual_domain_die as die
from examples.mixed.converter import dual_domain_pex as pex
from generators.digital.flow.validate import timing_met
from generators.digital.library import CORNERS as LIBERTY_CORNERS, LIBERTY_PATH
from generators.klayout.netlist_ref import subcircuits
from tools.zpdk45_drc import CLIError

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
RENAME_NOREPLACE = 1
RESULT = 'closure-result.json'
CONTROLS = 'controls.json'
TOLERANCE = 1e-4
STAGE5_TIMEOUT_SECONDS = 1800.0
THICK_DIGEST = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
THICK_MODEL = (bench.MODEL_DIR/bench.THICK_LIB).as_posix()
TOLERANCE_DECIMAL = Decimal(str(TOLERANCE))
MAX_JSON_FLOAT = Decimal(str(sys.float_info.max))
STAGE_FLAGS = (
    'stage1_die_physical_pass', 'stage2_comparator_25mv_pass', 'stage3_die_pex_pass',
    'stage4_sta_3corner_pass', 'stage5_conversion_replay_pass', 'stage5_overdrive_pass',
)
GDS, CDL, PLACEMENT = f'die/{die.GDS}', f'die/{die.CDL}', 'die/placement.json'
COMP_GDS, COMP_CDL = compact.HANDOFF_ARGS['--comparator-gds'], compact.HANDOFF_ARGS['--comparator-spice']
HANDOFF_FILES = (GDS, CDL, PLACEMENT, compact.COMPACT_GDS, COMP_GDS, COMP_CDL)
FLOW_FILES = ('routed.v', 'nominal.spef', 'merged.gds', 'routed.cdl', 'routed.def', 'routed.odb')
KIT_FILES = ('tech/kit.json', 'env/tools.lock.json', THICK_MODEL)
MODEL_FILES = tuple(f'{bench.MODEL_DIR}/{name}' for name, _ in bench.selectors('tt'))
REPLAY_FILES = ('conversion/rtl.v', 'conversion/mapped.v', 'conversion/standard_cells.v')
PARTITIONS = ('top', 'controller', 'comparator', *pex.ACTIVE)


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def strict_json(data):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), 'Duplicate JSON key')
        return result

    def constant(value):
        raise EvidenceError(f'Nonfinite JSON constant {value}')

    return json.loads(data.decode('utf-8'), object_pairs_hook=pairs, parse_float=lambda value: number(Decimal(value)),
                      parse_constant=constant)


def decimal_json(value):
    """Keep JSON's float spelling for ordinary values and retain extra decimal digits."""
    number(value)
    if not value:
        return '-0.0' if value.is_signed() else '0.0'
    if -4 <= value.adjusted() < 16:
        whole, _, fraction = format(value, 'f').partition('.')
        return whole + '.' + (fraction.rstrip('0') or '0')
    mantissa, exponent = format(value, 'e').split('e')
    if '.' in mantissa:
        mantissa = mantissa.rstrip('0').rstrip('.')
    return f'{mantissa}e{int(exponent):+03d}'


def canonical(value):
    def encode(item, depth):
        if type(item) is Decimal:
            return decimal_json(item)
        if isinstance(item, dict) and item:
            pairs = (f'{encode(key, depth + 1)}: {encode(item[key], depth + 1)}' for key in sorted(item))
            return block('{', pairs, '}', depth)
        if isinstance(item, (list, tuple)) and item:
            return block('[', (encode(child, depth + 1) for child in item), ']', depth)
        return json.dumps(item, ensure_ascii=False, allow_nan=False)

    def block(start, items, end, depth):
        indent = '  ' * (depth + 1)
        return start + '\n' + indent + (',\n' + indent).join(items) + '\n' + '  ' * depth + end

    return (encode(value, 0) + '\n').encode('utf-8')


def fields(value, names):
    names = set(names)
    require(type(value) is dict and value.keys() == names, f'Expected fields {", ".join(sorted(names))}')
    return value


def equal(left, right, message):
    require(canonical(left) == canonical(right), message)


def number(value):
    finite = (value.is_finite() and value.copy_abs() <= MAX_JSON_FLOAT if type(value) is Decimal
              else type(value) in (float, int) and isfinite(value))
    require(finite, 'Expected a finite number')
    return value


def decimal_number(value):
    number(value)
    return value if type(value) is Decimal else Decimal(str(value))


def binary_numbers(value):
    """Adapt captured measurements to the Stage 2 binary-float arithmetic."""
    if type(value) is Decimal:
        return float(value)
    if type(value) is dict:
        return {key: binary_numbers(item) for key, item in value.items()}
    if type(value) is list:
        return [binary_numbers(item) for item in value]
    return value


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, 'Expected a nonnegative integer')
    return value


def fingerprint(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def lstat_at(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def unchanged(before, after, name):
    require(os.path.samestat(before, after) and fingerprint(before) == fingerprint(after),
            f'File changed during capture: {name}')


def absolute_lexical(path):
    path = Path(path)
    return path if path.is_absolute() else Path.cwd()/path


def safe_path(path, *, missing=False):
    """Check both spellings before using the normalized name with pinned I/O."""
    lexical = absolute_lexical(path)
    normalized = Path('/' + os.path.abspath(lexical).lstrip('/'))
    for spelling in (lexical, normalized):
        current = Path(spelling.anchor)
        for index, name in enumerate(spelling.parts[1:], 2):
            current /= name
            last = index == len(spelling.parts)
            try:
                entry = current.lstat()
            except FileNotFoundError:
                if missing and last:
                    continue
                raise
            require(stat.S_ISDIR(entry.st_mode) or last and stat.S_ISREG(entry.st_mode),
                    f'Unsafe path component: {current}')
    return normalized


@contextmanager
def directory(parent, name):
    before = lstat_at(parent, name)
    require(stat.S_ISDIR(before.st_mode), f'Expected a real directory: {name}')
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        require(os.path.samestat(before, os.fstat(fd)), f'Directory changed while opening: {name}')
        yield fd
        require(os.path.samestat(before, lstat_at(parent, name)), f'Directory entry changed: {name}')
    finally:
        os.close(fd)


@contextmanager
def directory_path(path):
    with ExitStack() as stack:
        fd = os.open(path.anchor, DIR_FLAGS)
        stack.callback(os.close, fd)
        for name in path.parts[1:]:
            fd = stack.enter_context(directory(fd, name))
        yield fd


@dataclass(frozen=True)
class Capture:
    data: bytes
    digest: str
    identity: tuple | None = None

    @classmethod
    def from_bytes(cls, data, identity=None):
        return cls(data, sha256(data).hexdigest(), identity)

    def json(self):
        return strict_json(self.data)


@contextmanager
def regular_file(fd, name):
    before = lstat_at(fd, name)
    require(stat.S_ISREG(before.st_mode), f'Expected a regular file: {name}')
    descriptor = os.open(name, READ_FLAGS, dir_fd=fd)
    try:
        opened = os.fstat(descriptor)
        require(stat.S_ISREG(opened.st_mode), f'Expected a regular file: {name}')
        unchanged(before, opened, name)
        yield descriptor, opened
        unchanged(opened, os.fstat(descriptor), name)
        unchanged(before, lstat_at(fd, name), name)
    finally:
        os.close(descriptor)


def read_at(fd, name):
    with regular_file(fd, name) as (descriptor, info):
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            data = stream.read()
        require(len(data) == info.st_size, f'Incomplete file capture: {name}')
    return Capture.from_bytes(data, (info.st_dev, info.st_ino, *fingerprint(info)))


def capture(path):
    path = safe_path(path)
    with directory_path(path.parent) as fd:
        return read_at(fd, path.name)


def tree(fd, *, read_files=False, pin_files=False, prefix=''):
    """Collect a whole tree and refuse special entries even outside the expected inventory."""
    initial = os.fstat(fd)
    entries = {}
    files = {}
    for name in sorted(os.listdir(fd)):
        path = prefix + name
        info = lstat_at(fd, name)
        entries[path] = (info.st_dev, info.st_ino, info.st_mode, *fingerprint(info))
        if stat.S_ISDIR(info.st_mode):
            with directory(fd, name) as child:
                require(os.path.samestat(info, os.fstat(child)), f'Directory changed: {path}')
                subentries, subfiles = tree(child, read_files=read_files, pin_files=pin_files, prefix=path + '/')
            entries.update(subentries)
            files.update(subfiles)
        else:
            require(stat.S_ISREG(info.st_mode), f'Unsafe tree entry: {path}')
            if read_files:
                file = files[path] = read_at(fd, name)
                require(file.identity == (info.st_dev, info.st_ino, *fingerprint(info)),
                        f'File changed before capture: {path}')
            elif pin_files:
                with regular_file(fd, name) as (_, opened):
                    unchanged(info, opened, path)
        unchanged(info, lstat_at(fd, name), path)
    unchanged(initial, os.fstat(fd), prefix or 'tree root')
    return entries, files


def no_clobber(fd, name):
    try:
        lstat_at(fd, name)
    except FileNotFoundError:
        return
    raise EvidenceError(f'Output already exists: {name}')


def rename_noreplace(fd, staged, out):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(fd, os.fsencode(staged), fd, os.fsencode(out), RENAME_NOREPLACE):
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise EvidenceError(f'Output already exists: {out}')
        raise OSError(error, os.strerror(error))


def is_user_private_group(uid, gid):
    try:
        caller = pwd.getpwuid(uid)
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    return (gid == caller.pw_gid and group.gr_name == caller.pw_name
            and set(group.gr_mem) <= {caller.pw_name}
            and all(entry.pw_uid == uid for entry in pwd.getpwall() if entry.pw_gid == gid))


def check_parent_acl(fd, group_writable):
    try:
        acl = os.getxattr(fd, 'system.posix_acl_access')
    except OSError as error:
        if error.errno == errno.ENODATA or (not group_writable and error.errno in (errno.EOPNOTSUPP, errno.ENOSYS)):
            return
        raise EvidenceError('Cannot verify publication parent POSIX access ACL') from error

    # Linux ACL xattrs have a version-2 header and eight-byte entries in little-endian order.
    user_obj, user, group_obj, group, mask, other = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20)
    malformed = 'Malformed publication parent POSIX access ACL'
    require(acl.startswith(b'\x02\x00\x00\x00') and (len(acl) - 4) % 8 == 0, malformed)
    entries = list(struct.iter_unpack('<HHI', acl[4:]))
    for tag, perm, identity in entries:
        require(tag not in (user, group), 'Publication parent POSIX access ACL contains a named user or group')
        require(perm <= 7 and identity == 0xffffffff, malformed)
    require(tuple(tag for tag, _, _ in entries) in ((user_obj, group_obj, other), (user_obj, group_obj, mask, other)),
            malformed)
    # The group mode bits match the mask when present and the owning group's permissions otherwise.
    require(bool(entries[-2][1] & 2) == group_writable, malformed)
    require(entries[-1][1] & 2 == 0, 'Publication parent POSIX access ACL must deny other writes')


def private_parent(fd):
    entry = os.fstat(fd)
    require(entry.st_uid == os.geteuid() and entry.st_mode & 0o002 == 0,
            'Publication parent must be owned by the caller and deny other writes')
    group_writable = bool(entry.st_mode & 0o020)
    require(not group_writable or is_user_private_group(entry.st_uid, entry.st_gid),
            "Publication parent with group write access must use the caller's user private group")
    check_parent_acl(fd, group_writable)


def write_at(fd, name, data):
    with os.fdopen(os.open(name, WRITE_FLAGS, 0o600, dir_fd=fd), 'wb') as stream:
        stream.write(data)
        stream.flush()
        unchanged(lstat_at(fd, name), os.fstat(stream.fileno()), name)


def write_artifact(fd, name, data):
    *parts, leaf = name.split('/')
    with ExitStack() as stack:
        for part in parts:
            try:
                os.mkdir(part, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            fd = stack.enter_context(directory(fd, part))
        write_at(fd, leaf, data)


def remove_tree(fd):
    for name in os.listdir(fd):
        if stat.S_ISDIR(lstat_at(fd, name).st_mode):
            with directory(fd, name) as child:
                remove_tree(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def publish(parent, parent_fd, out, files, result):
    private_parent(parent_fd)
    proc = Path('/proc/self/fd')/str(parent_fd)
    name = Path(mkdtemp(prefix='.v17-closure-', dir=proc)).name
    staged = lstat_at(parent_fd, name)
    renamed = False
    try:
        with directory(parent_fd, name) as fd:
            require(os.fstat(fd).st_mode & 0o077 == 0, 'Staging directory is not private')
            for path, file in sorted(files.items()):
                write_artifact(fd, path, file.data)
            write_at(fd, RESULT, canonical(result))
            check = verify_fd(fd)
            equal(check, result, 'Staged closure differs from the verified result')
        require(os.path.samestat(os.fstat(parent_fd), safe_path(parent).lstat()),
                'Publication parent path changed')
        require(os.path.samestat(staged, lstat_at(parent_fd, name)), 'Staged directory entry changed')
        private_parent(parent_fd)
        rename_noreplace(parent_fd, name, out)
        renamed = True
        require(os.path.samestat(staged, lstat_at(parent_fd, out)), 'Published directory entry changed')
    finally:
        if not renamed:
            try:
                current = lstat_at(parent_fd, name)
            except FileNotFoundError:
                current = None
            if current is not None and os.path.samestat(staged, current):
                with directory(parent_fd, name) as fd:
                    remove_tree(fd)
                os.rmdir(name, dir_fd=parent_fd)


class Evidence:
    def __init__(self):
        self.files = {}
        self.sources = {}

    def guard(self, path):
        file = capture(path)
        self.sources[path] = file
        return file

    def add(self, name, path):
        file = self.guard(path)
        self.files[name] = file
        return file

    def record(self, name, value):
        self.files[name] = Capture.from_bytes(canonical(value))

    def recheck(self):
        for path, file in self.sources.items():
            require(capture(path) == file, f'Pinned source changed: {path.name}')


@dataclass(frozen=True)
class BytesInput:
    """Present the captured bytes to an upstream reader without reopening a path."""

    data: bytes

    def read_bytes(self):
        return self.data

    def read_text(self):
        with StringIO(self.data.decode('utf-8'), newline=None) as stream:
            return stream.read()

    def open(self):
        return StringIO(self.data.decode('utf-8'))


def external(files, corner, conditions):
    prefix = f'pex/{corner}'
    spice = files[f'{prefix}/die_pex.spice']
    manifest = files[f'{prefix}/pex_manifest.json']
    return bench.external(BytesInput(spice.data), BytesInput(manifest.data), conditions)


def envelope(conditions, thick):
    require(bench.THIN_MAX_V == 1.1 and bench.TERMINAL_COMPARISON_TOLERANCE_V == TOLERANCE
            and bench.THICK_DIGEST == THICK_DIGEST, 'Upstream terminal comparison contract changed')
    temp, core, io, timeout = map(decimal_number, (conditions.temp, conditions.v_core,
                                                  conditions.v_io, conditions.timeout))
    require(temp == Decimal('25'), 'Thick-oxide temperature must be 25 °C')
    require(0 < core <= Decimal('1.0') and 0 < io <= Decimal('1.8'),
            'Thick-oxide supply envelope requires 0 < VDDC <= 1 V and 0 < VDDIO <= 1.8 V')
    require(timeout > 0, 'Tool timeout must be positive and finite')
    # The upstream validator also checks the frozen model digest.
    bench.validate_envelope(conditions, thick)
    require(conditions.corner == 'tt' and conditions.rc_corner in pex.CORNERS, 'Unexpected conversion conditions')


def validate_handoff(files):
    handoff = fields(files['handoff/handoff.json'].json(), ('schema_version', 'cwd', 'argv', 'sha256'))
    integer(handoff['schema_version'])
    equal(handoff, dict(schema_version=1, cwd='..', argv=compact.HANDOFF_ARGV,
                        sha256={path: files[path].digest for path in HANDOFF_FILES}),
          'Compact comparator handoff digest mismatch')
    record = fields(files[PLACEMENT].json(), (
        'name', 'die_dbu', 'dbu_um', 'placements', 'nets', 'anchors', 'ports', 'open_pins', 'routes',
        'sha256', 'masters', 'die_um', 'pad_counts', 'macro_counts', 'shifter_counts',
    ))
    equal(record['sha256'], dict(gds=files[GDS].digest, cdl=files[CDL].digest),
          'Die placement digest mismatch')
    equal(record['masters']['COMPARATOR'], dict(gds=files[COMP_GDS].digest, cdl=files[COMP_CDL].digest),
          'Comparator master digest mismatch')
    equal(record['masters']['ramp_ctrl'], dict(gds=files['leaves/flow/merged.gds'].digest,
                                              cdl=files['leaves/flow/routed.cdl'].digest),
          'Controller master digest mismatch')
    require(files[compact.COMPACT_GDS].digest == files[COMP_GDS].digest,
            'Emitted compact layout differs from the handoff')
    return record


def check_physical(files, report):
    record = validate_handoff(files)
    definitions, _ = subcircuits(files[CDL].data.decode('utf-8'))
    name, ports, _ = definitions[die.TOP.lower()]
    fields(report, ('drc', 'self_lvs', 'reference_lvs', 'rail_access_points', 'comparator_pins', 'failure'))
    require(report['failure'] is None or type(report['failure']) is str, 'Malformed die physical failure')
    if report['failure'] is not None:
        require(all(report[key] is None for key in report if key != 'failure'), 'Partial die receipt')
        return False
    drc = fields(report['drc'], ('non_density', 'violations_by_rule', 'density_warnings', 'density_by_rule'))
    for total, counts in (('non_density', 'violations_by_rule'), ('density_warnings', 'density_by_rule')):
        require(integer(drc[total]) == sum(integer(count) for count in drc[counts].values()),
                'Inconsistent DRC counts')
    for key in ('self_lvs', 'reference_lvs'):
        lvs = fields(report[key], ('verdict', 'devices', 'devices_by_class'))
        require(lvs['verdict'] in ('match', 'mismatch') and integer(lvs['devices']) ==
                sum(integer(count) for count in lvs['devices_by_class'].values()), 'Inconsistent LVS counts')
    rail_contacts = fields(report['rail_access_points'], physical.native.RAIL_ACCESS_COUNTS)
    require(all(type(value) is int for value in rail_contacts.values()), 'Invalid rail contact counts')
    expected_pins = dict(VDD='VDDC', VSS='VSSC', CMP='cmp', **{pin: net for net, pin in die.ANALOG.items()})
    fields(report['comparator_pins'], expected_pins)
    return (record['name'] == name == die.TOP and tuple(ports) == die.PORT_ORDER
            and [number(value) for value in record['die_um']] == physical.DIE_UM
            and drc['non_density'] == 0 and rail_contacts == physical.native.RAIL_ACCESS_COUNTS
            and report['comparator_pins'] == expected_pins and report['self_lvs'] == report['reference_lvs']
            and report['self_lvs']['verdict'] == 'match' and report['self_lvs']['devices'] == physical.DEVICE_COUNT)


def comparator_verdict(files, report):
    fields(report, ('extraction', 'rows', 'offset_limit_mV', 'points', 'max_offset_mV', 'failures', 'ngspice'))
    limit = Decimal('25')
    require(decimal_number(qualification.OFFSET_LIMIT_MV) == decimal_number(report['offset_limit_mV']) == limit,
            'Comparator offset limit differs from the fixed 25 mV')
    offsets = [decimal_number(leg['metrics']['offset_mV']).copy_abs()
               for row in report['rows'] for leg in row['pex'].values() if 'offset_mV' in leg['metrics']]
    maximum = report['max_offset_mV']
    if maximum is not None:
        maximum = decimal_number(maximum)
    require(maximum == max(offsets, default=None), 'Inconsistent comparator offset maximum')
    report = binary_numbers(report)
    require(integer(report['points']) == 27 and report['ngspice'] == '44.2', 'Incomplete comparator campaign')
    corners = comparator.RC_CORNERS
    source = fields(report['extraction'], corners)
    extractions = {corner: source[corner] for corner in corners}
    for corner, row in extractions.items():
        fields(row, ('wire_R_sum_ohm', 'wire_C_sum_F', 'resistors', 'capacitors', 'core_mos', 'net_capacitance_F',
                     'layout_sha256', 'spice_sha256'))
        require(row['layout_sha256'] == files[COMP_GDS].digest
                and row['spice_sha256'] == files[f'comparator/{corner}.spice'].digest,
                'Comparator extraction does not use the exact Stage 1 layout')
        require(integer(row['core_mos']) == 10 and integer(row['resistors'], 1) and integer(row['capacitors'], 1)
                and number(row['wire_R_sum_ohm']) > 0 and number(row['wire_C_sum_F']) > 0,
                'Invalid comparator wire evidence')
        require(all(number(value) >= 0 for value in
                    fields(row['net_capacitance_F'], ('AMP', 'LOAD', 'RESTORE')).values()),
                'Invalid comparator net capacitance')
    points = comparator.campaign(True, (comparator_check.benches.SUPPLY_V,))
    rows = report['rows']
    qualification.validate_rows(rows, points, range(len(points)), corners)
    failures = comparator_check.check_capacitance(extractions) + qualification.qualify_rows(rows, points, corners)
    for row in rows:
        equal(row['point'], points[row['index']].record(), 'Invalid comparator point types')
        for corner in corners:
            leg = row['pex'][corner]
            if leg['delta']['delta_delay_ps'] is not None and leg['delta']['delta_delay_ps'] <= 0:
                failures.append(dict(index=row['index'], rc_corner=corner, failure='nonpositive_wire_delay_shift'))
    equal(report['failures'], failures, 'Inconsistent comparator qualification verdict')
    return (maximum is None or maximum <= limit) and not failures


def validate_comparator_placements(file):
    placement = fields(file.json(), ('schema_version', 'instances'))
    require(integer(placement['schema_version']) == 1, 'Invalid comparator placement version')
    instances = placement['instances']
    require(type(instances) is dict and len(instances) == 10, 'Incomplete compact comparator placement')
    for instance in instances.values():
        for transform in fields(instance, ('mos', 'tap')).values():
            fields(transform, ('origin_nm', 'rotation', 'mirror'))
            require(type(transform['origin_nm']) is list and len(transform['origin_nm']) == 2,
                    'Invalid comparator placement origin')
            for value in transform['origin_nm']:
                number(value)
            require(integer(transform['rotation']) in (0, 90, 180, 270) and type(transform['mirror']) is bool,
                    'Invalid comparator placement transform')


def stitch_partitions(files, corner):
    prefix = f'pex/{corner}'
    partitions = fields(files[f'{prefix}/partitions.json'].json(), PARTITIONS)
    input_files = {'top': (GDS, CDL), 'comparator': (COMP_GDS, COMP_CDL),
                   'controller': tuple(f'leaves/flow/{name}' for name in ('merged.gds', 'routed.cdl', 'routed.def'))}
    masters = files[PLACEMENT].json()['masters']
    retained = pex.definitions(files[CDL].data.decode('utf-8'))
    for owner, row in partitions.items():
        partition = files[f'{prefix}/{owner}.spice']
        fields(row, ('partition', 'rc_corner', 'stack_corner', 'gds_sha256', 'cdl_sha256',
                     'route_sha256', 'spice_sha256'))
        require(row['partition'] == owner and row['rc_corner'] == corner and row['stack_corner'] == pex.CORNERS[corner]
                and row['spice_sha256'] == partition.digest,
                'Wrong PEX partition or partition digest')
        require(type(row['route_sha256']) is list
                and all(map(is_sha256, (row['gds_sha256'], row['cdl_sha256'], *row['route_sha256']))),
                'Invalid PEX partition input digest')
        if owner in input_files:
            gds, cdl, *route = (files[name].digest for name in input_files[owner])
        else:
            master = masters[owner]
            gds, cdl, route = master['gds'], master['cdl'], []
        equal((row['gds_sha256'], row['cdl_sha256'], row['route_sha256']), (gds, cdl, route),
              f'{corner} {owner} PEX consumed a different layout, netlist, or route')
        cell = {'top': die.TOP.lower(), 'controller': 'ramp_ctrl'}.get(owner, owner.lower())
        circuits = pex.definitions(partition.data.decode('utf-8'))
        require(circuits.keys() == {cell} and cell in retained, f'{corner} {owner}: unexpected partition definitions')
        retained.update(circuits)
    # Apply the same sorted assembly and device normalization as pex.assemble_corner.
    deck = '\n'.join(pex.block(*retained[name]) for name in sorted(retained))
    return pex.corner_cdl(deck, 'tt').encode('utf-8')


def controller_cross_owner_caps(caps):
    """Record each top-level mutual capacitor from a controller tap to another owner."""
    return {' '.join(cap.pair): cap.value for cap in caps
            if '0' not in cap.pair and cap.a.startswith(pex.CONTROLLER_TAP) != cap.b.startswith(pex.CONTROLLER_TAP)}


def pex_corner(files, corner, report):
    prefix = f'pex/{corner}'
    manifest = files[f'{prefix}/pex_manifest.json'].json()
    spice = files[f'{prefix}/die_pex.spice']
    require(spice.data == stitch_partitions(files, corner),
            f'{corner} stitched PEX differs from the captured CDL and partitions')
    identity = dict(top=die.TOP, rc_corner=corner, stack_corner=pex.CORNERS[corner], temperature_C=25,
                    ports=pex.PORTS, probes=pex.PROBES, gds_sha256=files[GDS].digest, cdl_sha256=files[CDL].digest,
                    kit_sha256=files['tech/kit.json'].digest, tools_lock_sha256=files['env/tools.lock.json'].digest,
                    thkox_sha256=THICK_DIGEST, die_pex_sha256=spice.digest, spice_sha256=spice.digest)
    circuits = pex.reconcile_top(spice.data.decode('utf-8'))
    totals = pex.rc_totals(circuits)
    equal(manifest, dict(identity, **totals), f'{corner} stitched PEX manifest does not match the pinned files')
    _, top_caps = pex.elements(circuits[die.TOP.lower()][2])
    _, comparator_caps = pex.elements(circuits['comparator'][2])
    cross = controller_cross_owner_caps(top_caps)
    comparator_cap = sum(cap.value for cap in comparator_caps)
    fields(report, ('manifest_sha256', 'ngspice_version', 'operating_point', 'controller_cross_owner_caps_F',
                    'compact_comparator_capacitance_F', 'rc'))
    require(report['manifest_sha256'] == files[f'{prefix}/pex_manifest.json'].digest and
            report['ngspice_version'] == '44.2', 'Wrong PEX manifest or ngspice version')
    equal(report['operating_point'], dict(verdict='PASS', exit_status=0, diagnostics=[], analyses=['op']),
          'Missing clean ngspice DC operating point')
    voltages = [number(float(value)) for value in files[f'{prefix}/op.dat'].data.decode('utf-8').split()]
    require(len(voltages) == len(pex.PROBES) + 1, 'Incomplete ngspice DC operating point')
    equal(report['rc'], totals, 'PEX receipt R/C totals do not match stitched SPICE')
    equal(report['controller_cross_owner_caps_F'], cross, 'PEX receipt differs from stitched cross-owner coupling')
    require(decimal_number(report['compact_comparator_capacitance_F']) == decimal_number(comparator_cap),
            'PEX receipt differs from stitched comparator capacitance')
    return (0 < comparator_cap <= comparator_check.TOTAL_LIMIT_F
            and totals['wire_R_sum_ohm'] > 0 and totals['wire_C_sum_F'] > comparator_cap)


def pex_verdict(files, selectors, report):
    fields(report, ('stock_comparator', 'corners'))
    require(report['stock_comparator'] is False, 'PEX did not consume the compact comparator')
    corners = fields(report['corners'], selectors)
    valid = [pex_corner(files, corner, corners[corner]) for corner in selectors]
    if len(selectors) == 3:
        capacitances = [corners[corner]['rc']['wire_C_sum_F'] for corner in selectors]
        valid.append(capacitances[0] < capacitances[1] < capacitances[2])
        coupling = [corners[corner]['controller_cross_owner_caps_F'] for corner in selectors]
        for pair in set().union(*coupling):
            low, typical, high = (caps.get(pair, 0) for caps in coupling)
            valid.append((low == typical == 0 or low < typical) and typical < high)
    return all(valid)


STA_METRICS = (
    'endpoint_coverage',
    'propagated_clock', 'status', 'setup_slack_ns', 'setup_tns_ns', 'hold_slack_ns', 'hold_tns_ns',
    'setup_skew_ns', 'hold_skew_ns', 'sync_hold_slack_ns', 'min_period_ns', 'min_pulse_width_status',
    'min_pulse_width_violations', 'max_slew_ps', 'slew_violations', 'max_capacitance_ff', 'capacitance_violations',
)
STA_BOUNDARY = dict(period_ns=2.5, io_down_ps=80, comparator_ps=150, output_load_ff=8)


def sta_verdict(files, report):
    from checks.mixed.ramp_ctrl_sta import audit_liberty

    fields(report, ('schema_version', 'status', 'tool_versions', 'boundary', 'sha256', 'liberty_sha256', 'corners'))
    corners = fields(report['corners'], LIBERTY_CORNERS)
    require(integer(report['schema_version']) == 1, 'Unexpected STA schema')
    bounds = fields(report['boundary'], STA_BOUNDARY)
    require(all(decimal_number(bounds[key]) == decimal_number(value) for key, value in STA_BOUNDARY.items()),
            'STA boundary changed')
    equal(report['sha256'], {name: files[f'leaves/flow/{name}'].digest for name in FLOW_FILES[:2]},
          'STA did not consume the exact Stage 1 routed Verilog and SPEF')
    lock = files['env/tools.lock.json'].json()
    pins, = [pin['components'] for pin in lock['inputs'] if pin['name'] == 'openroad']
    equal(report['tool_versions'], {name: pins[name]['version'] for name in ('openroad', 'opensta')},
          'Unexpected OpenROAD or OpenSTA tool version')
    libs = fields(report['liberty_sha256'], liberty_names(files))
    equal(libs, {name: files[f'{LIBERTY_PATH}/{name}'].digest for name in libs}, 'Changed STA Liberty views')
    verdicts = []
    upstream_verdicts = []
    for corner, row in corners.items():
        if row.get('propagated_clock') is False:
            fields(row, ('status', 'propagated_clock', 'error'))
            require(row['status'] == 'fail' and type(row['error']) is str, 'Malformed unpropagated clock receipt')
            verdicts.append(False)
            upstream_verdicts.append(False)
            continue
        fields(row, STA_METRICS)
        require(row['propagated_clock'] is True and row['endpoint_coverage'] is True, 'Missing propagated clock')
        for key in ('min_pulse_width_violations', 'slew_violations', 'capacitance_violations'):
            integer(row[key])
        for key in ('setup_slack_ns', 'setup_tns_ns', 'hold_slack_ns', 'hold_tns_ns', 'setup_skew_ns',
                    'hold_skew_ns', 'min_period_ns', 'max_slew_ps', 'max_capacitance_ff'):
            number(row[key])
        require(row['min_period_ns'] > 0 and row['max_slew_ps'] >= 0 and row['max_capacitance_ff'] >= 0,
                'Invalid STA measurement range')
        sync = fields(row['sync_hold_slack_ns'], (f'{launch}->{capture}' for _, launch, capture in SYNCHRONIZERS))
        for value in sync.values():
            number(value)
        pulse = any(audit_liberty(BytesInput(files[f'{LIBERTY_PATH}/{name}'].data))
                    for name in libs if name.startswith(f'zpdk45_std__{corner}_'))
        require(row['min_pulse_width_status'] == ('checked' if pulse else 'absent_in_liberty'),
                'STA pulse-width status disagrees with the pinned Liberty views')
        ok = (timing_met(row) and row['setup_slack_ns'] > 0 and row['hold_slack_ns'] > 0
              and all(value > 0 for value in sync.values()) and row['min_period_ns'] < bounds['period_ns']
              and row['min_pulse_width_violations'] == 0)
        require(row['status'] == ('pass' if ok else 'fail'), 'STA corner disagrees with measured timing')
        upstream_verdicts.append(ok)
        verdicts.append(ok and row['min_pulse_width_status'] in ('absent_in_liberty', 'checked'))
    require(report['status'] == ('pass' if all(upstream_verdicts) else 'fail'), 'STA rollup disagrees with its corners')
    return all(verdicts)


def liberty_names(files):
    prefix = f'{LIBERTY_PATH}/'
    names = {path.removeprefix(prefix) for path in files if path.startswith(prefix) and path.endswith('.lib')}
    for corner in LIBERTY_CORNERS:
        for view in ('min', 'max'):
            require(sum(bool(re.fullmatch(rf'zpdk45_std__{corner}_[\w]+__{view}\.lib', name))
                        for name in names) == 1, f'Missing or ambiguous {corner}/{view} Liberty')
    require(len(names) == 6, 'Expected exactly six Liberty views')
    return names


def terminal_disclosure(peaks, conditions):
    maxima = {}
    within = []
    violations = []
    devices = set()
    for peak in peaks:
        fields(peak, ('oxide', 'cell', 'device', 'terminals', 'voltage_V', 'limit_V', 'time_ps',
                      'comparison_tolerance_V'))
        oxide = peak['oxide']
        device = peak['device']
        require(oxide in ('thin', 'thick') and type(device) is str and device and device not in devices
                and peak['cell'] == device.rpartition('.')[0], 'Invalid or duplicate terminal peak device')
        require(peak['terminals'] in ('DG', 'DS', 'DB', 'GS', 'GB', 'SB', 'D0', 'G0', 'S0', 'B0'),
                'Invalid terminal pair')
        devices.add(device)
        rated = decimal_number(bench.THIN_MAX_V if oxide == 'thin' else conditions.v_io)
        require(decimal_number(peak['limit_V']) == rated
                and decimal_number(peak['comparison_tolerance_V']) == TOLERANCE_DECIMAL,
                'Terminal peak changed the rated limit or comparison tolerance')
        measured = decimal_number(peak['voltage_V'])
        require(measured >= 0 and 0 <= number(peak['time_ps']) <= bench.END_PS, 'Invalid terminal peak magnitude/time')
        if oxide not in maxima or measured > decimal_number(maxima[oxide]['voltage_V']):
            maxima[oxide] = {key: value for key, value in peak.items() if key not in ('oxide', 'cell')}
        # Rounding the sum down at the measurement's precision preserves the strict comparison.
        with localcontext(prec=len(measured.as_tuple().digits), rounding=ROUND_FLOOR):
            boundary = rated + TOLERANCE_DECIMAL
        if measured > boundary:
            violations.append(peak)
        elif measured > rated:
            within.append(peak)
    return dict(terminal_maxima=maxima, within_tolerance_excursions=within, overdrive_violations=violations)


def measured_peaks(trace, devices, conditions):
    """Retain the peak of every device, including excursions the upstream audit accepts."""
    measured = {}
    peaks = []
    terminals = 'DGSB'
    pairs = (*combinations(range(4), 2), *((index, -1) for index in range(4)))
    for device, model, nodes in devices:
        columns = [trace.columns[node] for node in nodes]
        readings = []
        for first, second in pairs:
            a = columns[first]
            b = columns[second] if second >= 0 else None
            key = tuple(sorted((a, b))) if b is not None else (a,)
            if key not in measured:
                samples = ((abs(row[a] - row[b]), row[0]) for row in trace.samples) if b is not None else (
                    (abs(row[a]), row[0]) for row in trace.samples)
                peak = max(samples)
                number(peak[0])
                measured[key] = peak
            readings.append(measured[key])
        index = max(range(len(pairs)), key=lambda index: readings[index][0])
        first, second = pairs[index]
        voltage, time = readings[index]
        oxide = 'thin' if model in bench.THIN else 'thick'
        peaks.append(dict(oxide=oxide, cell=device.rpartition('.')[0], device=device,
                          terminals=terminals[first] + (terminals[second] if second >= 0 else '0'),
                          voltage_V=voltage, time_ps=time, limit_V=1.1 if oxide == 'thin' else conditions.v_io,
                          comparison_tolerance_V=TOLERANCE))
    return peaks


class WaveformInput(Path):
    @contextmanager
    def open(self):
        path = safe_path(Path(self))
        with directory_path(path.parent) as fd, regular_file(fd, path.name) as (descriptor, info):
            with os.fdopen(descriptor, encoding='utf-8', closefd=False) as stream:
                yield stream
                require(stream.buffer.tell() == info.st_size, 'Incomplete transient waveform capture')


class Stage5Work(Path):
    """Supply the upstream waveform and replay parsers with descriptor-checked input."""

    def __init__(self, path):
        super().__init__(path)
        self.vcds = {}

    def __truediv__(self, name):
        path = Path(self)/name
        if name == 'transient.dat':
            return WaveformInput(path)
        if path.suffix == '.vcd':
            file = self.vcds[name] = capture(path)
            return BytesInput(file.data)
        return path


def replay_paths(corner, index, candidate=None):
    prefix = f'conversion/{corner}/vin-{index:02}'
    suffix = '' if candidate is None else f'-{candidate}'
    return {'rtl': f'{prefix}/rtl{suffix}.vcd', 'gates': f'{prefix}/mapped{suffix}.vcd'}


def replay_samples(vcd):
    functional = conversion.functional
    signals = ('step', 'clk', *functional.PINS, *functional.OUTPUTS)
    names = {'step_clk', *signals}
    tokens = iter(vcd.data.decode('utf-8').split())
    codes, declared = {}, set()
    scopes = []
    for directive in tokens:
        if directive == '$var':
            _, width, code, name = (next(tokens, '') for _ in range(4))
            require(re.fullmatch(r'[!-~]+', code), f'Malformed VCD identifier {code!r}')
            declared.add(code)
            if scopes == [('module', 'bench')] and name in names:
                require(name not in codes, f'Duplicate VCD signal {name}')
                require(name != 'step_clk' or width == '1', 'Expected a scalar VCD step_clk')
                codes[name] = code
            end = next(tokens, '')
            if re.fullmatch(r'\[-?[0-9]+(?::-?[0-9]+)?\]', end):
                end = next(tokens, '')
            require(end == '$end', 'Malformed VCD $var')
        elif directive == '$scope':
            kind, name, end = (next(tokens, '') for _ in range(3))
            require(kind in ('begin', 'fork', 'function', 'module', 'task') and name and not name.startswith('$')
                    and end == '$end', 'Malformed VCD $scope')
            scopes.append((kind, name))
        elif directive == '$upscope':
            require(scopes, 'Unmatched VCD $upscope')
            require(next(tokens, '') == '$end', 'Malformed VCD $upscope')
            scopes.pop()
        elif directive == '$enddefinitions':
            require(next(tokens, None) == '$end' and not scopes and codes.keys() == names,
                    'Incomplete testbench VCD')
            break
        elif directive in ('$comment', '$date', '$timescale', '$version'):
            require('$end' in tokens, f'Unterminated VCD {directive} block')
        else:
            raise EvidenceError(f'Unexpected VCD declaration {directive!r}')
    else:
        raise EvidenceError('Missing VCD $enddefinitions')

    values, samples = {}, []
    clock = codes['step_clk']
    tick = 0
    dump = clock_at_tick = previous_clock = None

    def record():
        if previous_clock == '0' and clock_at_tick == '1':
            samples.append(tuple(values[codes[name]] for name in signals))

    for token in tokens:
        if token == '$end':
            require(dump is not None, 'Unexpected VCD $end')
            dump = None
        elif token.startswith('$'):
            require(dump is None, f'Unexpected VCD directive {token!r} in {dump}')
            if token == '$comment':
                require('$end' in tokens, 'Unterminated VCD $comment block')
            else:
                require(token in ('$dumpvars', '$dumpon', '$dumpoff', '$dumpall'),
                        f'Unexpected VCD directive {token!r}')
                dump = token
        elif token.startswith('#'):
            require(dump is None and re.fullmatch(r'#[0-9]+', token), f'Invalid VCD time marker {token!r}')
            next_tick = int(token[1:])
            require(next_tick >= tick, 'VCD time decreased')
            if next_tick != tick:
                record()
                previous_clock, clock_at_tick = values.get(clock), None
                tick = next_tick
        else:
            if token[0] in '01xXzZ':
                value, code = token[0], token[1:]
            else:
                require(re.fullmatch(r'[bB][01xXzZ]+', token), f'Malformed VCD value change {token!r}')
                value, code = token[1:], next(tokens, '')
            require(code in declared, f'Undeclared VCD identifier {code!r}')
            value = value.lower()
            if code == clock:
                require(clock_at_tick is None and value in ('0', '1', 'x', 'z'),
                        'Invalid VCD step_clk assignment at one timestamp')
                clock_at_tick = value
            values[code] = value
    require(dump is None, f'Unterminated VCD {dump} block')
    record()
    return samples


def replay_outputs(files, paths, pins):
    functional = conversion.functional
    replay = {}
    for label, path in paths.items():
        require(path in files, f'Missing {label} replay VCD')
        samples = replay_samples(files[path])
        require(len(samples) == 95, 'Expected 95 distinct rising step_clk edges in the ramp testbench trace')
        outputs = [None]
        for step, sample in enumerate(samples, 1):
            require(all(bits and set(bits) <= {'0', '1', 'x', 'z'} for bits in sample),
                    f'Invalid VCD signal value at step {step}')
            values = tuple(int(bits, 2) if set(bits) <= {'0', '1'} else None for bits in sample)
            require(values[:5] == (step, (step >> 1) & 1, *pins[step//4]),
                    f'Incorrect ramp testbench stimulus at step {step}')
            require(all(bit is None or 0 <= bit <= limit for bit, limit in zip(values[5:], (1, 15, 1), strict=True)),
                    f'Invalid VCD output at step {step}')
            outputs.append(values[5:])
        replay[label] = outputs
    return {label: [outputs[functional.sample(cycle)] for cycle in range(2, len(pins))]
            for label, outputs in replay.items()}


def stage5_point(work, evidence, tool, models, network, topology, conditions, index, vin, library, mapped):
    raw = work/'transient.dat'
    native_work = Stage5Work(work)
    audit_terminals, verify_replay = bench.audit_terminals, conversion.verify_replay
    peaks = candidates = observed = None

    def audit(trace, devices, conditions):
        nonlocal peaks
        peaks = measured_peaks(trace, devices, conditions)
        disclosure = terminal_disclosure(peaks, conditions)
        return disclosure['terminal_maxima'], disclosure['overdrive_violations']

    def replay_with_evidence(folder, vectors, core_outputs, library, mapped, timeout):
        nonlocal candidates, observed
        candidates, observed = vectors, core_outputs[2:]
        return verify_replay(folder, vectors, core_outputs, library, mapped, timeout)

    # The native point runner has no hooks for all-device peaks or failed replay inputs.
    # Bind the two callbacks while this synchronous point is running.
    try:
        bench.audit_terminals = audit
        conversion.verify_replay = replay_with_evidence
        row = conversion.run_point(native_work, tool, models, network, topology, conditions, vin, library, mapped)
    finally:
        bench.audit_terminals = audit_terminals
        conversion.verify_replay = verify_replay
    if row['status'] == 0 and not row.get('capture_aperture_edges'):
        raw.unlink(missing_ok=True)
    require(row['status'] in (0, 1), row.get('error', 'Native conversion did not finish'))
    failures = [fault for fault in row['failures'] if fault['criterion'] != 'overdrive']
    replay = None
    if candidates is not None:
        count = len(native_work.vcds) // 2
        require(0 < count <= len(candidates) and len(native_work.vcds) == 2 * count,
                'Incomplete native replay VCD pairs')
        attempts = []
        for candidate, pins in enumerate(candidates[:count]):
            paths = replay_paths(conditions.rc_corner, index, candidate if candidate < count - 1 else None)
            for label, path in paths.items():
                leaf = f'{label}-{candidate}.vcd'
                evidence.files[path] = evidence.sources[work/leaf] = native_work.vcds[leaf]
            attempts.append(dict(sampled_core_inputs=pins, **replay_outputs(evidence.files, paths, pins)))
        verified_cycles = row.get('replay', {}).get('verified_cycles', 0)
        replay = dict(attempts.pop(), observed=observed, verified_cycles=verified_cycles)
        if attempts:
            replay['earlier_candidates'] = attempts
    return dict(index=index, input_v=vin, code=row.get('code'), core_code=row.get('core_code'),
                done_cycle=row.get('done_cycle'), replay=replay, peaks=peaks, failures=failures)


def conversion_verdict(files, selectors, vin_slice, report):
    fields(report, ('ngspice_version', 'comparison_tolerance_V', 'model_sha256', 'replay_sha256', 'corners'))
    require(report['ngspice_version'] == '44.2'
            and decimal_number(report['comparison_tolerance_V']) == TOLERANCE_DECIMAL,
            'Invalid ngspice version or comparison tolerance')
    equal(report['model_sha256'], {name: files[name].digest for name in (*MODEL_FILES, THICK_MODEL)},
          'Staged transient model digests differ')
    equal(report['replay_sha256'], {name: files[name].digest for name in REPLAY_FILES}, 'Stale Yosys replay inputs')
    points = bench.select_vin(vin_slice)
    corners = fields(report['corners'], selectors)
    rows = []
    all_replays = True
    for corner in selectors:
        row = fields(corners[corner], ('conditions', 'pex', 'points'))
        condition_fields = fields(row['conditions'], asdict(bench.Conditions()))
        conditions = bench.Conditions(**condition_fields)
        envelope(conditions, files[THICK_MODEL].data)
        require(conditions.rc_corner == corner, 'Stage 5 corner differs from Stage 3')
        network, port_map = external(files, corner, conditions)
        equal(row['pex'], network.provenance, 'Transient did not consume the stitched PEX artifacts')
        _, devices = bench.prepare(network, port_map)
        expected_devices = [(name, 'thin' if model in bench.THIN else 'thick') for name, model, _ in devices]
        require(type(row['points']) is list and len(row['points']) == len(points), 'Incomplete VIN slice')
        for (index, vin), measured in zip(points, row['points'], strict=True):
            fields(measured, ('index', 'input_v', 'code', 'core_code', 'done_cycle', 'replay', 'peaks', 'failures'))
            require(integer(measured['index']) == index
                    and decimal_number(measured['input_v']) == decimal_number(vin), 'Wrong VIN point')
            require(type(measured['peaks']) is list
                    and [(p['device'], p['oxide']) for p in measured['peaks']] == expected_devices,
                    'Incomplete or unordered transient device peaks')
            disclosure = terminal_disclosure(measured['peaks'], conditions)
            require(disclosure['terminal_maxima'].keys() == {'thin', 'thick'}, 'Missing oxide maximum')
            replay = replay_verdict(files, corner, measured)
            all_replays = all_replays and replay
            rows.append(dict(rc_corner=corner, index=index, input_v=vin, temperature_C=conditions.temp,
                             v_core=conditions.v_core, v_io=conditions.v_io, code=measured['code'],
                             core_code=measured['core_code'], done_cycle=measured['done_cycle'],
                             verified_cycles=measured['replay']['verified_cycles'] if replay else 0,
                             failures=measured['failures'], **disclosure))
    return all_replays, rows


def replay_verdict(files, corner, point):
    faults = point['failures']
    require(type(faults) is list and len(faults) <= 1, 'Invalid conversion failure inventory')
    for fault in faults:
        fields(fault, ('criterion', 'diagnostic'))
        require(fault['criterion'] in ('clock', 'level-shifter', 'logic-level', 'incomplete', 'conversion',
                                       'timeout', 'reset', 'comparator', 'replay')
                and type(fault['diagnostic']) is str, 'Malformed conversion failure')
    for key in ('code', 'core_code'):
        if point[key] is not None:
            require(integer(point[key]) <= 15, f'Invalid conversion {key}')
    done = point['done_cycle']
    require(done is None or type(done) is int and -6 <= done < 18, 'Invalid conversion done cycle')
    replay_failed = bool(faults and faults[0]['criterion'] == 'replay')
    if faults and not replay_failed:
        require(point['replay'] is None, 'A failed decode cannot have replay evidence')
        return False
    replay = point['replay']
    require(type(replay) is dict, 'Missing 22-cycle Yosys replay evidence')
    names = ('verified_cycles', 'sampled_core_inputs', 'observed', 'rtl', 'gates')
    if 'earlier_candidates' in replay:
        names += ('earlier_candidates',)
        require(type(replay['earlier_candidates']) is list and replay['earlier_candidates'],
                'Invalid earlier replay candidates')
    fields(replay, names)
    require(integer(replay['verified_cycles']) == (0 if replay_failed else 22)
            and point['code'] is not None and point['code'] == point['core_code']
            and done is not None and 0 <= done <= 15,
            'Incomplete or invalid 22-cycle Yosys replay')
    observed = replay['observed']
    require(type(observed) is list and len(observed) == 22, 'Incomplete observed replay outputs')
    for cycle in observed:
        require(type(cycle) is list and len(cycle) == 3 and all(type(bit) is int for bit in cycle)
                and cycle[0] in (0, 1) and 0 <= cycle[1] <= 15 and cycle[2] in (0, 1),
                'Invalid observed replay output')
    index = bench.converter.START_EDGE - 2 + done
    require(observed[index][1:] == [point['core_code'], 1]
            and all(cycle[2] == 0 for cycle in observed[:index]), 'Replay code or done cycle disagrees with the die')

    def audit_attempt(attempt, candidate):
        pins = attempt['sampled_core_inputs']
        require(type(pins) is list and len(pins) == 24 and all(
            type(row) is list and len(row) == 3 and all(type(bit) is int and bit in (0, 1) for bit in row)
            for row in pins), 'Invalid replay candidate inputs')
        paths = replay_paths(corner, point['index'], candidate)
        outputs = replay_outputs(files, paths, pins)
        for label, samples in outputs.items():
            equal(attempt[label], samples, f'{label} VCD replay disagrees with the saved outputs')
        return outputs

    observed = [tuple(cycle) for cycle in observed]
    for candidate, earlier in enumerate(replay.get('earlier_candidates', ())):
        fields(earlier, ('sampled_core_inputs', 'rtl', 'gates'))
        outputs = audit_attempt(earlier, candidate)
        conversion.functional.compare_mapped(outputs['rtl'], outputs['gates'])
        require(outputs['gates'] != observed, 'Replay should have stopped at an earlier candidate')

    outputs = audit_attempt(replay, None)
    diagnostic = None
    try:
        conversion.functional.compare_mapped(outputs['rtl'], outputs['gates'])
    except AssertionError as error:
        diagnostic = str(error)
    else:
        for cycle, (actual, expected) in enumerate(zip(observed, outputs['gates'], strict=True), 2):
            if actual != expected:
                diagnostic = f'Core replay differs at cycle {cycle}: observed {actual}, expected {expected}'
                break
    if replay_failed:
        require(diagnostic is not None and faults[0]['diagnostic'] == diagnostic,
                'Pinned replay does not reproduce the recorded mismatch')
    else:
        require(diagnostic is None, 'Yosys replay disagrees with observed outputs')
    return not replay_failed


def capture_inputs(evidence, pdk, mitigation):
    for name in (*KIT_FILES, *MODEL_FILES):
        evidence.add(name, pdk/name)
    source_lock = evidence.guard(ROOT/'env/tools.lock.json')
    require(evidence.files['env/tools.lock.json'].digest == source_lock.digest, 'Installed tool lock changed')
    selected = evidence.guard(ROOT/'tech/kit.json').json()
    require(evidence.files['tech/kit.json'].json()['version'] == selected['version'],
            'Installed kit differs from the selected checkout release')
    for name in MODEL_FILES:
        require(evidence.files[name].digest == evidence.guard(ROOT/'models/lib'/Path(name).name).digest,
                'Installed nominal core model changed')
    for artifact in sorted((pdk/LIBERTY_PATH).iterdir()):
        if artifact.suffix == '.lib':
            evidence.add(artifact.relative_to(pdk).as_posix(), artifact)
    liberty_names(evidence.files)
    if mitigation is not None:
        record = evidence.add('mitigation-receipt.json', mitigation).json()
        require(type(record) is dict and record, 'Expected an independent mitigation receipt object')
    envelope(bench.Conditions(), evidence.files[THICK_MODEL].data)


@contextmanager
def stage_environment(pdk):
    changes = {'PDK_ROOT': str(pdk.parent), 'PDK': pdk.name, 'QT_QPA_PLATFORM': 'offscreen',
               'PYTHONDONTWRITEBYTECODE': '1', 'ZPDK45_JOBS': os.environ.get('ZPDK45_JOBS', '6'),
               'OMP_THREAD_LIMIT': None, 'OMP_NUM_THREADS': None}
    previous = {key: os.environ.get(key) for key in changes}
    try:
        for key, value in changes.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def stage1(work, pdk, evidence):
    leaves, out = work/'leaves', work/'converter'
    leaves.mkdir()
    library = compact.build_leaves(leaves, pdk)
    record = compact.assemble(leaves, library, out)
    for name in (*HANDOFF_FILES, 'handoff/handoff.json'):
        evidence.add(name, out/name)
    for name in FLOW_FILES:
        evidence.add(f'leaves/flow/{name}', leaves/'flow'/name)
    equal(validate_handoff(evidence.files), record, 'Assembly result does not match the captured placement receipt')
    reference = physical.native.reference_cdl(leaves, library)
    keys = ('drc', 'self_lvs', 'reference_lvs', 'rail_access_points', 'comparator_pins')
    try:
        report = physical.verify_die(work, out, record, reference)
        report = {key: report[key] for key in keys}
        report['failure'] = None
    except AssertionError as error:
        print(f'Stage 1 physical check failed: {error}', file=sys.stderr)
        report = dict.fromkeys(keys) | {'failure': 'physical check failed'}
    evidence.add('leaves/comparator_placements.json', leaves/'comparator_placements.json')
    evidence.record('stage1.json', report)
    return out


def stage2(work, pdk, evidence, out):
    work.mkdir()
    source = out/COMP_CDL
    gds = out/COMP_GDS
    placements = work.parent/'leaves/comparator_placements.json'
    validate_comparator_placements(evidence.files['leaves/comparator_placements.json'])
    require(evidence.files[COMP_CDL].digest == evidence.guard(pdk/comparator_check.SCHEMATIC).digest,
            'Stage 1 comparator CDL differs from the nominal comparator schematic')
    decks, extraction = {}, {}
    for corner in comparator.RC_CORNERS:
        decks[corner], extraction[corner] = comparator_check.extract(work, pdk, source, gds, placements, corner)
        evidence.add(f'comparator/{corner}.spice', decks[corner])
    points = comparator.campaign(True, (comparator_check.benches.SUPPLY_V,))
    rows, faults = comparator_check.measure(work, pdk, source, decks, points)
    offsets = [abs(leg['metrics']['offset_mV']) for row in rows for leg in row['pex'].values()
               if 'offset_mV' in leg['metrics']]
    evidence.record('stage2.json', dict(extraction=extraction, rows=rows, offset_limit_mV=qualification.OFFSET_LIMIT_MV,
                                       points=len(points) * len(decks), max_offset_mV=max(offsets, default=None),
                                       failures=comparator_check.check_capacitance(extraction) + faults,
                                       ngspice=comparator.ngspice_version(work)))


def stage3(work, pdk, evidence, out, selectors):
    work.mkdir()
    result = pex.extract_die(work, pdk, die_dir=out/'die', comparator_gds=out/COMP_GDS,
                             comparator_spice=out/COMP_CDL, selectors=selectors)
    request = evidence.guard(work/'request.json').json()
    equal(request['receipt'], evidence.files[PLACEMENT].json(), 'PEX used a different placement receipt')
    equal(request['selectors'], list(selectors), 'PEX used a different RC selector list')
    stock = request['sources']['standard_comparator']
    require(stock is False, 'PEX used the stock comparator')
    for corner, upstream in fields(result, selectors).items():
        folder = work/corner
        prefix = f'pex/{corner}'
        leaves = ('pex_manifest.json', 'die_pex.spice', 'partitions.json', 'op.dat',
                  *(f'{owner}.spice' for owner in PARTITIONS))
        for leaf in leaves:
            evidence.add(f'{prefix}/{leaf}', folder/leaf)
        manifest = evidence.files[f'{prefix}/pex_manifest.json'].json()
        equal(upstream, dict(manifest, **{key: upstream[key] for key in
                                        ('manifest_sha256', 'ngspice_version', 'operating_point')}),
              'PEX returned inconsistent manifest evidence')
        circuits = pex.definitions(evidence.files[f'{prefix}/die_pex.spice'].data.decode('utf-8'))
        _, caps = pex.elements(circuits[die.TOP.lower()][2])
        _, comp_caps = pex.elements(circuits['comparator'][2])
        result[corner] = dict(manifest_sha256=upstream['manifest_sha256'], ngspice_version=upstream['ngspice_version'],
                              operating_point=upstream['operating_point'], rc=pex.rc_totals(circuits),
                              controller_cross_owner_caps_F=controller_cross_owner_caps(caps),
                              compact_comparator_capacitance_F=sum(cap.value for cap in comp_caps))
    evidence.record('stage3.json', dict(stock_comparator=stock, corners=result))


def stage4(work, pdk, evidence, flow, sta):
    work.mkdir()
    report = sta.run(work, pdk, flow, sta.Boundary())
    for corner, metrics in report['corners'].items():
        if metrics['propagated_clock']:
            log = evidence.guard(work/corner/'openroad.log').data.decode('utf-8')
            sta.single(r'^ENDPOINT_COVERAGE_VERIFIED$', log, 'endpoint constraint coverage')
            metrics['endpoint_coverage'] = True
    evidence.record('stage4.json', report)


def stage5(work, pdk, evidence, selectors, vin_slice, timeout):
    work.mkdir()
    files = evidence.files
    thick = files[THICK_MODEL].data
    nominal = bench.Conditions(timeout=timeout)
    envelope(nominal, thick)
    models = bench.stage_models(pdk, work, nominal, thick)
    model_digests = {path.relative_to(work).as_posix(): evidence.guard(path).digest for path, _ in models}
    equal(model_digests, {name: files[name].digest for name in (*MODEL_FILES, THICK_MODEL)},
          'Transient stage copied a different model')
    tool, version = bench.pinned_ngspice()
    require(version == '44.2', 'ngspice 44.2 is required')
    library = pdk/bench.STD/'verilog/zpdk45_std.v'
    replay_digests = {
        'conversion/rtl.v': evidence.add('conversion/rtl.v', bench.RTL).digest,
        'conversion/standard_cells.v': evidence.add('conversion/standard_cells.v', library).digest,
    }
    _, mapped = bench.mapped_controller(pdk, work, nominal.timeout)
    replay_digests['conversion/mapped.v'] = evidence.add('conversion/mapped.v', mapped).digest
    corners = {}
    for corner in selectors:
        conditions = replace(nominal, rc_corner=corner)
        envelope(conditions, thick)
        network, port_map = external(files, corner, conditions)
        topology = bench.prepare(network, port_map)
        folder = work/corner
        folder.mkdir()
        points = []
        for index, vin in bench.select_vin(vin_slice):
            print(f'Stage 5 {corner} VIN={vin:g} V', flush=True)
            points.append(stage5_point(folder/f'vin-{index:02}', evidence, tool, models, network, topology,
                                       conditions, index, vin, library, mapped))
        corners[corner] = dict(conditions=asdict(conditions), pex=network.provenance, points=points)
    evidence.record('stage5.json', dict(ngspice_version=version, comparison_tolerance_V=TOLERANCE,
                                       model_sha256=model_digests, replay_sha256=replay_digests, corners=corners))


def corner_selection(value):
    choices = value.split(',')
    require(choices in (['typ'], list(pex.CORNERS)), 'Use --pex-corners typ or min,typ,max')
    return tuple(choices)


def expected_artifacts(selectors, libs, files, conversion_corners):
    names = {
        *HANDOFF_FILES, 'handoff/handoff.json', 'leaves/comparator_placements.json', *KIT_FILES, *MODEL_FILES,
        *(f'leaves/flow/{name}' for name in FLOW_FILES), *(f'{LIBERTY_PATH}/{name}' for name in libs),
        *(f'comparator/{corner}.spice' for corner in comparator.RC_CORNERS),
        *(f'stage{stage}.json' for stage in range(1, 6)), *REPLAY_FILES,
    }
    for corner in selectors:
        leaves = ('pex_manifest.json', 'die_pex.spice', 'partitions.json', 'op.dat',
                  *(f'{owner}.spice' for owner in PARTITIONS))
        names.update(f'pex/{corner}/{name}' for name in leaves)
    names.update(name for name in ('mitigation-receipt.json', CONTROLS) if name in files)
    for corner, conversion_corner in conversion_corners.items():
        for point in conversion_corner['points']:
            replay = point['replay']
            if replay is not None:
                names.update(replay_paths(corner, point['index']).values())
                for candidate in range(len(replay.get('earlier_candidates', ()))):
                    names.update(replay_paths(corner, point['index'], candidate).values())
    return names


def result_for(files, selectors, vin_slice):
    require(type(vin_slice) is str, 'Missing VIN slice')
    controls = controls_verdict(files)
    kit = fields(files['tech/kit.json'].json(), ('version', 'thkox_body_modes'))
    require(type(kit['version']) is str and re.fullmatch(r'\d+\.\d+', kit['version']),
            'Invalid installed kit version')
    lock = fields(files['env/tools.lock.json'].json(), ('schema_version', 'platform', 'inputs'))
    require(integer(lock['schema_version']) == 1, 'Invalid tool lock schema')
    validate_comparator_placements(files['leaves/comparator_placements.json'])
    if 'mitigation-receipt.json' in files:
        mitigation = files['mitigation-receipt.json'].json()
        require(type(mitigation) is dict and mitigation, 'Invalid independent mitigation receipt')
    stage1_report, stage2_report, stage3_report, stage4_report, stage5_report = (
        files[f'stage{stage}.json'].json() for stage in range(1, 6)
    )
    flags = [check_physical(files, stage1_report), comparator_verdict(files, stage2_report),
             pex_verdict(files, selectors, stage3_report), sta_verdict(files, stage4_report)]
    replays, rows = conversion_verdict(files, selectors, vin_slice, stage5_report)
    require(set(files) == expected_artifacts(selectors, liberty_names(files), files, stage5_report['corners']),
            'Incomplete or unexpected closure artifact inventory')
    flags.extend((replays, all(not row['overdrive_violations'] for row in rows)))
    return dict(schema_version=1, kit_version=kit['version'], pex_corners=list(selectors), vin_slice=vin_slice,
                status=int(not all(flags)), comparison_tolerance_V=TOLERANCE, **dict(zip(STAGE_FLAGS, flags)),
                sha256={name: file.digest for name, file in files.items()}, controls=controls,
                stage1=stage1_report, stage2={key: value for key, value in stage2_report.items() if key != 'rows'},
                stage3=stage3_report, stage4=stage4_report,
                stage5=dict(ngspice_version=stage5_report['ngspice_version'], points=rows))


def verify_fd(fd):
    root = os.fstat(fd)
    entries, files = tree(fd, read_files=True)
    require(RESULT in files, 'Missing closure-result.json')
    artifact = files.pop(RESULT)
    result = fields(artifact.json(), (
        'schema_version', 'kit_version', 'pex_corners', 'vin_slice', 'status', 'comparison_tolerance_V', *STAGE_FLAGS,
        'sha256', 'controls', 'stage1', 'stage2', 'stage3', 'stage4', 'stage5',
    ))
    require(artifact.data == canonical(result), 'Closure result is not canonical UTF-8 JSON')
    require(integer(result['schema_version']) == 1 and integer(result['status']) in (0, 1)
            and all(type(result[key]) is bool for key in STAGE_FLAGS), 'Invalid closure result types')
    require(decimal_number(result['comparison_tolerance_V']) == TOLERANCE_DECIMAL,
            'Tampered terminal comparison tolerance')
    require(type(result['pex_corners']) is list, 'Invalid PEX corner inventory')
    selectors = corner_selection(','.join(result['pex_corners']))
    paths = {part.as_posix() for name in files for part in Path(name).parents if part != Path('.')}
    require(set(entries) == set(files) | paths | {RESULT}, 'Unexpected closure directories')
    equal(result['sha256'], {name: file.digest for name, file in files.items()}, 'Closure artifact digest mismatch')
    equal(result, result_for(files, selectors, result['vin_slice']),
          'Closure result disagrees with audited evidence')
    require(tree(fd, pin_files=True)[0] == entries, 'Closure inventory changed during the semantic audit')
    unchanged(root, os.fstat(fd), 'closure root')
    return result


def verify(path):
    path = safe_path(path)
    with directory_path(path) as fd:
        return verify_fd(fd)


CONTROL_PROBES = {
    'legacy_comparator': {'handoff_digest': (2, 'Compact comparator handoff digest mismatch')},
    'tampered_die_pex': {'deck_digest': (2, 'digest or operating conditions')},
    'invalid_envelope': {
        'temperature': (2, 'temperature must be 25'),
        'supply': (2, 'supply envelope'),
        'model_digest': (2, 'SHA-256 differs'),
    },
    'incomplete_sta_or_tolerance': {
        'sta_corners': (2, 'Expected fields'),
        'comparison_band': (2, 'comparison tolerance'),
    },
    'terminal_comparison_boundary': {
        'small_excursion': (0, 'within_tolerance_excursions'),
        'at_band': (0, 'within_tolerance_excursions'),
        'at_scaled_band': (0, 'within_tolerance_excursions'),
        'just_above_band': (1, 'overdrive_violations'),
        '110_uv': (1, 'overdrive_violations'),
        '200_uv': (1, 'overdrive_violations'),
        'overdrive': (1, 'overdrive_violations'),
        'nonfinite_peak': (2, 'finite number'),
    },
    'io_hardening': {
        'symlink': (2, 'Unsafe path component'),
        'duplicate_key': (2, 'Duplicate JSON key'),
        'nonfinite_json': (2, 'Nonfinite JSON'),
        'boolean_integer': (2, 'integer'),
        'no_clobber': (2, 'Output already exists'),
    },
}


def controls_verdict(files):
    if CONTROLS not in files:
        return {}
    receipt = fields(files[CONTROLS].json(), ('schema_version', 'controls'))
    require(integer(receipt['schema_version']) == 1, 'Invalid closure control schema')
    controls = fields(receipt['controls'], CONTROL_PROBES)
    for name, probes in CONTROL_PROBES.items():
        expected = {key: dict(status=status, diagnostic=diagnostic) for key, (status, diagnostic) in probes.items()}
        equal(controls[name], expected, f'Incomplete or failed closure control: {name}')
    return dict.fromkeys(controls, True)


def reject(control, probe, operation):
    status, message = CONTROL_PROBES[control][probe]
    require(status == 2, 'Expected a rejection probe')
    try:
        operation()
    except (EvidenceError, ValueError, OSError) as error:
        require(message in str(error), f'Wrong negative control diagnostic: {error}')
        return dict(status=status, diagnostic=message)
    raise EvidenceError(f'Negative control was accepted: {message}')


def legacy_control(work, pdk, files):
    work.mkdir()
    routed, *_ = comparator.build_layout(work, pdk)
    substituted = files | {COMP_GDS: capture(routed)}
    return {'handoff_digest': reject('legacy_comparator', 'handoff_digest', lambda: validate_handoff(substituted))}


def pex_and_envelope_controls(files):
    name = 'pex/typ/die_pex.spice'
    original = files[name].data
    corrupted = Capture.from_bytes(bytes([original[0] ^ 1]) + original[1:])
    nominal = bench.Conditions()
    tamper = reject('tampered_die_pex', 'deck_digest', lambda: external(files | {name: corrupted}, 'typ', nominal))
    thick = files[THICK_MODEL].data
    envelope_probes = {}
    for probe, conditions, model in (
        ('temperature', replace(nominal, temp=85), thick),
        ('supply', replace(nominal, v_io=1.80005), thick),
        ('model_digest', nominal, thick + b' '),
    ):
        envelope_probes[probe] = reject('invalid_envelope', probe, lambda: envelope(conditions, model))
    return dict(tampered_die_pex={'deck_digest': tamper}, invalid_envelope=envelope_probes)


def completeness_control(files, selectors, vin_slice):
    report = files['stage4.json'].json()
    report['corners'].pop('ff')
    control = 'incomplete_sta_or_tolerance'
    sta = reject(control, 'sta_corners', lambda: sta_verdict(files, report))
    stage5_report = files['stage5.json'].json() | {'comparison_tolerance_V': 2e-4}
    band = reject(control, 'comparison_band', lambda: conversion_verdict(files, selectors, vin_slice, stage5_report))
    return dict(sta_corners=sta, comparison_band=band)


def terminal_control():
    def peak(voltage, limit):
        return dict(oxide='thick', cell='xdut', device='xdut.pad', terminals='D0', voltage_V=voltage,
                    limit_V=limit, time_ps=10, comparison_tolerance_V=TOLERANCE)

    nominal = bench.Conditions()
    control = 'terminal_comparison_boundary'
    receipts = {}
    for probe, voltage, limit in (
        ('small_excursion', 1.800014, 1.8),
        ('at_band', 1.8001, 1.8),
        ('at_scaled_band', 1.1301, 1.13),
        ('just_above_band', Decimal('1.80010000000000001'), 1.8),
        ('110_uv', 1.80011, 1.8),
        ('200_uv', 1.8002, 1.8),
        ('overdrive', 1.85, 1.8),
    ):
        exact = peak(voltage, limit)
        conditions = replace(nominal, v_io=limit)
        measured = terminal_disclosure([exact], conditions)
        status = int(bool(measured['overdrive_violations']))
        key = 'overdrive_violations' if status else 'within_tolerance_excursions'
        require(measured[key] == [exact] and (status, key) == CONTROL_PROBES[control][probe],
                'Terminal boundary control was not classified or disclosed correctly')
        receipts[probe] = dict(status=status, diagnostic=key)
    receipts['nonfinite_peak'] = reject(control, 'nonfinite_peak',
                                       lambda: terminal_disclosure([peak(float('nan'), 1.8)], nominal))
    return receipts


def io_control(work):
    work.mkdir()
    target = work/'target'
    target.mkdir()
    (work/'symlink').symlink_to(target, target_is_directory=True)
    control = 'io_hardening'
    receipts = dict(
        symlink=reject(control, 'symlink', lambda: safe_path(work/'symlink/../target')),
        duplicate_key=reject(control, 'duplicate_key', lambda: strict_json(b'{"n":1,"n":2}')),
        nonfinite_json=reject(control, 'nonfinite_json', lambda: strict_json(b'{"n":NaN}')),
        boolean_integer=reject(control, 'boolean_integer', lambda: integer(strict_json(b'true'))),
    )
    with directory_path(work) as fd:
        with directory(fd, target.name) as pinned:
            before = os.fstat(pinned)
        os.mkdir('staged', mode=0o700, dir_fd=fd)
        receipts['no_clobber'] = reject(control, 'no_clobber', lambda: rename_noreplace(fd, 'staged', target.name))
        with directory(fd, target.name) as pinned:
            require(os.path.samestat(before, os.fstat(pinned)) and not os.listdir(pinned),
                    'Atomic publication changed the foreign directory')
    return receipts


def overlapping(left, right):
    return left == right or left in right.parents or right in left.parents


def run(args):
    pdk = safe_path(args.pdk)
    out = safe_path(args.out, missing=True)
    mitigation = safe_path(args.mitigation_receipt) if args.mitigation_receipt else None
    build = ROOT/'build'
    input_paths = [pdk, *(ROOT/name for name in ('tech', 'env', 'models', 'examples', 'devices'))]
    if mitigation is not None:
        input_paths.append(mitigation)
    require(not any(overlapping(out, path) for path in input_paths)
            and out != build and out not in build.parents, 'Closure output overlaps an input or the work directory')
    selectors = corner_selection(args.pex_corners)
    bench.select_vin(args.vin_slice)
    with directory_path(pdk) as kit_fd, directory_path(out.parent) as parent_fd:
        private_parent(parent_fd)
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        no_clobber(parent_fd, out.name)
        kit_entry = os.fstat(kit_fd)
        footprint, _ = tree(kit_fd)
        evidence = Evidence()
        capture_inputs(evidence, pdk, mitigation)
        try:
            from checks.mixed import ramp_ctrl_sta as sta
        except ImportError as error:
            raise EvidenceError(f'Stage 4 OpenSTA verifier is unavailable: {error}') from error
        build.mkdir(mode=0o700, exist_ok=True)
        build = safe_path(build)
        with directory_path(build) as work_base:
            private_parent(work_base)
            work = Path(mkdtemp(prefix='v17-closure-work-', dir=build))
        print(f'Native logs: {work.relative_to(ROOT)}', flush=True)
        controls = {}
        with stage_environment(pdk):
            print('Stage 1: assemble and check the compact converter die', flush=True)
            assembly = stage1(work, pdk, evidence)
            print('Stage 2: qualify the exact comparator on 27 PVT and RC points', flush=True)
            stage2(work/'comparator', pdk, evidence, assembly)
            validate_handoff(evidence.files)
            if args.run_controls:
                controls['legacy_comparator'] = legacy_control(work/'legacy', pdk, evidence.files)
            evidence.recheck()
            print('Stage 3: extract and stitch the assembled die', flush=True)
            stage3(work/'pex', pdk, evidence, assembly, selectors)
            pex_verdict(evidence.files, selectors, evidence.files['stage3.json'].json())
            if args.run_controls:
                controls.update(pex_and_envelope_controls(evidence.files))
            print('Stage 4: audit three-corner propagated-clock timing', flush=True)
            stage4(work/'sta', pdk, evidence, work/'leaves/flow', sta)
            sta_verdict(evidence.files, evidence.files['stage4.json'].json())
            print('Stage 5: simulate the stitched die and replay the conversion', flush=True)
            stage5(work/'conversion', pdk, evidence, selectors, args.vin_slice, args.stage5_timeout)
        if args.run_controls:
            controls['incomplete_sta_or_tolerance'] = completeness_control(evidence.files, selectors, args.vin_slice)
            controls['terminal_comparison_boundary'] = terminal_control()
            controls['io_hardening'] = io_control(work/'io-control')
            evidence.record(CONTROLS, dict(schema_version=1, controls=controls))
        evidence.recheck()
        unchanged(kit_entry, os.fstat(kit_fd), 'installed kit root')
        require(tree(kit_fd)[0] == footprint, 'Installed kit changed during closure')
        result = result_for(evidence.files, selectors, args.vin_slice)
        publish(out.parent, parent_fd, out.name, evidence.files, result)
        return result


def positive_timeout(value):
    value = float(value)
    if not isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('expected a positive finite timeout')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subcommands = parser.add_subparsers(dest='command', required=True)
    execute = subcommands.add_parser('run', allow_abbrev=False, help='Run the five native stages')
    execute.add_argument('--pdk', type=Path, required=True, help='Installed kit directory')
    execute.add_argument('--out', type=Path, required=True, help='New closure directory in a trusted parent')
    execute.add_argument('--pex-corners', default='min,typ,max', help='Die RC corners, either typ or min,typ,max')
    execute.add_argument('--vin-slice', default='0/1', help='Zero-based index/total slice of the converter VIN sweep')
    execute.add_argument('--stage5-timeout', type=positive_timeout, default=STAGE5_TIMEOUT_SECONDS, metavar='SEC',
                         help='Stage 5 tool hang guard in seconds (default: %(default)g)')
    execute.add_argument('--run-controls', action='store_true', help='Exercise the six planted fault checks')
    execute.add_argument('--mitigation-receipt', type=Path, help='Bind a separately verified mitigation receipt')
    audit = subcommands.add_parser('verify', allow_abbrev=False, help='Verify a saved closure offline')
    audit.add_argument('--closure', type=Path, required=True, help='Directory containing closure-result.json')
    args = parser.parse_args(argv)
    try:
        result = run(args) if args.command == 'run' else verify(args.closure)
    except pex.PhysicalError as error:
        print(f'Physical closure failed: {error}', file=sys.stderr)
        return 1 if args.command == 'run' else 2
    except (EvidenceError, OSError, ImportError, ValueError, TypeError, KeyError, AttributeError,
            IndexError, AssertionError, CLIError, ParseError, DecimalException,
            OverflowError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'Invalid closure evidence or tool failure: {error}', file=sys.stderr)
        return 2
    print(f'Closure {"passes" if result["status"] == 0 else "fails"} (status {result["status"]})')
    return result['status']


if __name__ == '__main__':
    raise SystemExit(main())
