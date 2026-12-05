# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan IO PEX characterization shards, merge them, and verify their receipts."""

import argparse
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import ctypes
from decimal import Decimal, InvalidOperation
import errno
import fcntl
import grp
from itertools import product
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile

from env.python_requirement import require_python
require_python()

from checks.io.liberty_v16_check import RELEASE_REPORT_FIELDS, REPORT_BINDING_FIELDS, sta_matches
from checks.io import v16_liberty_release_contract as contract
from generators.io import liberty_v16 as lib
from tools import v16_banked_io_closure as closure
from tools.shard_plan import (DIGEST, SHA, canonical, fields, finite_float, integer, matches, parse_json, sha256,
                              unique_object, without_holdout)


TOOL_LOCK = lib.ROOT / 'env/tools.lock.json'
GRIDS = {'smoke': lib.SMOKE_GRID, 'full': lib.FULL_GRID}
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
SYSTEM_TEMP_DIRECTORIES = {Path('/tmp'), Path('/var/tmp'), Path('/dev/shm')}
# The check image creates this sticky work directory before running as a numeric user.
CONTAINER_CHECK_WORKDIR = Path('/opt/zpdk45/check')
# Exact paths that may share the root's unmapped owner when used as ancestors.
SYSTEM_ANCESTORS = {Path('/home'), Path('/var'), Path('/usr'), Path('/opt'), Path('/run'), Path('/dev'),
                    CONTAINER_CHECK_WORKDIR.parent, CONTAINER_CHECK_WORKDIR}
RENAME_NOREPLACE = 1
PLAN_FILES = ('plan.json', 'wq-shards.jsonl', 'plan-manifest.json')
MANIFEST = 'reduce-manifest.json'
CHARACTERIZATION = 'characterization.json'
LIBERTY = 'zpdk45_io_v16.lib'
VERIFICATION_RECEIPT = 'verification.json'
REPORT_KINDS = ('extracted', 'sta')
BOUND_REPORTS = {kind: f'{kind}-bound-report.json' for kind in REPORT_KINDS}
REPORT_FILES = (VERIFICATION_RECEIPT, *BOUND_REPORTS.values(),
                *(f'{kind}{suffix}.json' for kind in REPORT_KINDS for suffix in ('', '-report')))
PENDING = 'pending_independent_reports'
VERIFIED = 'verified_independent_reports'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_path(path):
    """Check lexical and normalized components without following links."""
    absolute = Path(path).absolute()
    normalized = Path('/') / os.path.normpath(absolute).lstrip('/')
    for candidate in (absolute, normalized):
        for component in (*reversed(candidate.parents), candidate):
            try:
                mode = component.lstat().st_mode
            except FileNotFoundError:
                continue
            require(not stat.S_ISLNK(mode), f'symlink path component: {component.name}')
    return normalized


def is_private_upg(uid, gid):
    if (uid, gid) != (os.geteuid(), os.getegid()):
        return False
    try:
        user = pwd.getpwuid(uid).pw_name
        return set(grp.getgrgid(gid).gr_mem) <= {user} and all(
            entry.pw_uid == uid and entry.pw_name == user for entry in pwd.getpwall() if entry.pw_gid == gid)
    except (KeyError, OSError):
        return False


def valid_posix_acl(acl, *, default, private_upg):
    header = struct.Struct('<I')
    entry = struct.Struct('<HHI')
    entries = acl[header.size:]
    if acl[:header.size] != header.pack(2) or len(entries) % entry.size:
        return False
    # Linux ACL v2 tags are ordered. Only the base entries and mask are allowed.
    tags = set()
    previous = 0
    for tag, perm, identifier in entry.iter_unpack(entries):
        if tag <= previous or tag not in (0x01, 0x04, 0x10, 0x20) or perm & ~7:
            return False
        if identifier != 0xffffffff or (tag == 0x20 and perm & 2):
            return False
        if default and not private_upg and tag in (0x04, 0x10) and perm & 2:
            return False
        tags.add(tag)
        previous = tag
    return {0x01, 0x04, 0x20} <= tags


def trusted_access_acl(fd, mode, *, private_upg=False):
    for attr, default in (('system.posix_acl_access', False), ('system.posix_acl_default', True)):
        try:
            acl = os.getxattr(fd, attr)
        except OSError as error:
            if error.errno == errno.ENODATA:
                continue
            if error.errno in (errno.EOPNOTSUPP, errno.ENOSYS) and not (mode & 0o020):
                continue
            return False
        if not valid_posix_acl(acl, default=default, private_upg=private_upg):
            return False
    return True


def trusted_directory(fd, *, owned=False, ancestor=False, system_root_uid=None, container_ancestor=False):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        return False
    uid = os.geteuid()
    if container_ancestor and info.st_mode & 0o002:
        # The sticky bit protects the next entry from removal by other users.
        system_owner = info.st_uid == 0 or (info.st_uid == system_root_uid and info.st_uid != uid)
        return (system_owner and bool(info.st_mode & stat.S_ISVTX)
                and trusted_access_acl(fd, info.st_mode))
    owners = {uid} if owned else {uid, 0}
    if info.st_uid not in owners:
        return not owned and info.st_uid == system_root_uid and not (info.st_mode & 0o022)
    if info.st_mode & 0o002:
        return not owned and not ancestor and bool(info.st_mode & stat.S_ISVTX)
    if info.st_uid != uid:
        return not (info.st_mode & 0o020)
    private_upg = is_private_upg(info.st_uid, info.st_gid)
    return (private_upg or not (info.st_mode & 0o020)) and trusted_access_acl(
        fd, info.st_mode, private_upg=private_upg)


@contextmanager
def directory(path, *, create=False, trusted=None, owned=False):
    """Pin each directory component, starting with the filesystem root."""
    path = safe_path(path)
    fd = os.open('/', DIRECTORY_FLAGS)
    try:
        if trusted is not None:
            root_uid = os.fstat(fd).st_uid
            root_is_final = path == Path('/')
            require(trusted_directory(fd, owned=owned and root_is_final, ancestor=True,
                                      system_root_uid=None if root_is_final else root_uid),
                    f'untrusted {trusted} ancestor: /')
        for component in (*reversed(path.parents), path)[1:]:
            try:
                child = os.open(component.name, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(component.name, mode=0o700, dir_fd=fd)
                child = os.open(component.name, DIRECTORY_FLAGS, dir_fd=fd)
            parent, fd = fd, child
            try:
                # A retry may open an entry left by a failed parent sync.
                if create:
                    os.fsync(parent)
            finally:
                os.close(parent)
            if trusted is not None:
                intermediate = component != path
                owned_target = owned and not intermediate
                system_temp = component in SYSTEM_TEMP_DIRECTORIES
                system_root_uid = root_uid if intermediate and component in SYSTEM_ANCESTORS else None
                require(not (owned_target and system_temp) and trusted_directory(
                            fd, owned=owned_target, ancestor=intermediate and not system_temp,
                            system_root_uid=system_root_uid,
                            container_ancestor=intermediate and component == CONTAINER_CHECK_WORKDIR),
                        f'untrusted {trusted} component: {component.name}')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def subdirectory(parent, name, *, create=False):
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
    fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def read_file(parent, name):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode), f'{name}: expected a regular file')
        with open(fd, 'rb', closefd=False) as stream:
            raw = stream.read()
        after = os.fstat(fd)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        require(len(raw) == before.st_size == after.st_size
                and (before.st_mtime_ns, before.st_ctime_ns) == (after.st_mtime_ns, after.st_ctime_ns)
                and os.path.samestat(before, after) and os.path.samestat(before, named),
                f'{name}: file changed during capture')
    finally:
        os.close(fd)
    return raw


def capture(path):
    path = safe_path(path)
    with directory(path.parent) as parent:
        return read_file(parent, path.name)


def inventory(parent, names, label):
    actual, expected = set(os.listdir(parent)), set(names)
    require(actual == expected,
            f'{label}: inventory differs (missing {sorted(expected - actual)}, extra {sorted(actual - expected)})')


def rename_noreplace(source_parent, source, destination_parent, destination):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(source_parent, os.fsencode(source), destination_parent, os.fsencode(destination), RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def staging_identity(parent, name, identity):
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    require(os.path.samestat(identity, named), 'staging directory changed')


@contextmanager
def temporary_base():
    # An explicit TMPDIR must be checked even when tempfile cached a different default.
    path = safe_path(os.environ.get('TMPDIR') or tempfile.gettempdir())
    with directory(path, trusted='temporary directory') as fd:
        yield path, fd


def private_directory(fd, info):
    require(info.st_uid == os.geteuid(), 'expected an owned staging directory')
    # A setgid parent can pass its setgid bit to the private directory.
    if stat.S_IMODE(info.st_mode) == (stat.S_ISGID | 0o700):
        os.fchmod(fd, 0o700)
    require(stat.S_IMODE(os.fstat(fd).st_mode) == 0o700, 'expected a private staging directory')


@contextmanager
def sticky_staging_base(base, prefix, out_name, *, parent_info):
    """Use a fresh private directory when the persistent name is unusable."""
    if out_name.startswith(prefix):
        prefix += 'a-' if out_name.startswith(prefix + 'b-') else 'b-'
    path = Path('/proc/self/fd') / str(base)
    name = Path(tempfile.mkdtemp(prefix=prefix, dir=path)).name
    identity = os.stat(name, dir_fd=base, follow_symlinks=False)
    with ExitStack() as stack:
        try:
            private = stack.enter_context(subdirectory(base, name))
            info = os.fstat(private)
            require(os.path.samestat(identity, info), 'staging base changed')
            private_directory(private, info)
            yield private
        finally:
            # Retain this private base when it is a direct child of the output parent.
            with suppress(OSError):
                if not os.path.samestat(os.fstat(base), parent_info):
                    named = os.stat(name, dir_fd=base, follow_symlinks=False)
                    if named.st_uid == os.geteuid() and os.path.samestat(identity, named):
                        os.rmdir(name, dir_fd=base)


def mount_id(fd):
    with suppress(OSError), open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as info:
        for line in info:
            key, _, value = line.partition(':')
            if key == 'mnt_id':
                return value.strip()
    return None


@contextmanager
def publication_base(parent, out, temp_path, temp_fd):
    """Keep cleanup inside a private base, separate from the output parent."""
    parent_info = os.fstat(parent)
    temp = os.fstat(temp_fd)
    sticky = bool(temp.st_mode & stat.S_ISVTX)
    external = (temp.st_dev == parent_info.st_dev and not os.path.samestat(temp, parent_info)
                and not temp_path.is_relative_to(out.parent)
                and trusted_directory(temp_fd, owned=not sticky))
    if external:
        # Separate bind mounts report the same st_dev but cannot share an atomic rename.
        temp_mount = mount_id(temp_fd)
        external = temp_mount is not None and temp_mount == mount_id(parent)
    if external and temp.st_uid == os.geteuid() and stat.S_IMODE(temp.st_mode) == 0o700:
        yield temp_fd
        return

    # Keep one private directory in a shared temp base or on the destination filesystem.
    # Its name can be moved by the same uid. All cleanup is inside its pinned descriptor.
    base, base_info = (temp_fd, temp) if external else (parent, parent_info)
    sticky = bool(base_info.st_mode & stat.S_ISVTX)
    prefix = f'.io-pex-staging-{os.geteuid()}'
    name = prefix
    if not external and name == out.name:
        name += '-'
    with ExitStack() as stack:
        try:
            private = stack.enter_context(subdirectory(base, name, create=True))
            info = os.fstat(private)
            if os.path.samestat(info, parent_info):
                require(not sticky, 'staging base matches output parent')
                inner = f'{prefix}-inner'
                if inner == out.name:
                    inner += '-'
                private = stack.enter_context(subdirectory(parent, inner, create=True))
                info = os.fstat(private)
            require(info.st_dev == parent_info.st_dev, 'expected a staging base on the same filesystem')
            private_directory(private, info)
        except (OSError, ValueError):
            if not sticky:
                raise
            private = stack.enter_context(sticky_staging_base(base, f'{prefix}-', out.name, parent_info=parent_info))
        info = os.fstat(private)
        require(not os.path.samestat(info, parent_info), 'staging base matches output parent')
        require(trusted_access_acl(private, info.st_mode, private_upg=is_private_upg(info.st_uid, info.st_gid)),
                'untrusted private staging directory ACL')
        yield private


@contextmanager
def publication(out, *, temporary=None):
    out = safe_path(out)
    require(bool(out.name), '--out must name a new directory')
    location = temporary_base() if temporary is None else nullcontext(temporary)
    with (directory(out.parent, create=True, trusted='output parent', owned=True) as parent,
          location as (temp_path, temp_fd)):
        with publication_base(parent, out, temp_path, temp_fd) as base, staged_root(base) as (source, name, root):
            os.mkdir('payload', mode=0o700, dir_fd=source)
            payload = os.stat('payload', dir_fd=source, follow_symlinks=False)
            try:
                with subdirectory(source, 'payload') as stage:
                    require(os.path.samestat(payload, os.fstat(stage)), 'staging directory changed')
                    yield stage
                    os.fsync(stage)
                    fcntl.flock(parent, fcntl.LOCK_EX)
                    staging_identity(base, name, root)
                    staging_identity(source, 'payload', payload)
                    rename_noreplace(source, 'payload', parent, out.name)
                    os.fsync(parent)
            except BaseException:
                with suppress(FileNotFoundError):
                    staging_identity(source, 'payload', payload)
                    shutil.rmtree('payload', dir_fd=source)
                raise


@contextmanager
def staged_root(base):
    base_path = Path('/proc/self/fd') / str(base)
    name = Path(tempfile.mkdtemp(prefix='.io-pex-', dir=base_path)).name
    identity = os.stat(name, dir_fd=base, follow_symlinks=False)
    with subdirectory(base, name) as source:
        root = os.fstat(source)
        require(os.path.samestat(identity, root), 'staging directory changed')
        try:
            private_directory(source, root)
            yield source, name, root
        finally:
            # Only the private staging base is searched for the empty, owned root.
            with suppress(OSError):
                current = Path(os.readlink(Path('/proc/self/fd') / str(source))).name
                named = os.stat(current, dir_fd=base, follow_symlinks=False)
                if os.path.samestat(root, named):
                    os.rmdir(current, dir_fd=base)


def json_bytes(value):
    return canonical(value) + b'\n'


def json_object(raw, label, *, decode=parse_json):
    value = decode(raw)
    require(type(value) is dict, f'{label}: expected a JSON object')
    return value


def tool_lock_digest():
    raw = capture(TOOL_LOCK)
    json_object(raw, 'tool lock')
    return sha256(raw)


def file_hashes(files):
    return {name: sha256(raw) for name, raw in files.items()}


def same_json(actual, expected):
    # JSON booleans compare equal to integers in Python.
    return canonical(actual) == canonical(expected)


def condition(plan, corner):
    core, separator, rc = corner.partition(':')
    require(separator and core and rc, f'invalid corner pair: {corner!r}')
    cfg = lib.Conditions(**plan['conditions'], core_corner=core, rc_corner=rc, frozen_sha=plan['frozen_sha'])
    cfg.validate()
    return cfg


def corner_dir(corner):
    return corner.replace(':', '_')


def shard_command(cfg, grid, index, shard_count, destination, threads):
    arguments = [
        '--frozen-sha', cfg.frozen_sha, '--core-corner', cfg.core_corner, '--rc-corner', cfg.rc_corner,
        '--temp', str(cfg.temp), '--v-core', str(cfg.v_core), '--v-io', str(cfg.v_io),
        '--shard-index', str(index), '--shard-count', str(shard_count),
    ]
    if grid == 'full':
        arguments.append('--full-grid')
    shard = f'shard-{index}.json'
    return '; '.join((
        'set -eu',
        'unset OMP_NUM_THREADS',
        'export OMP_THREAD_LIMIT=1',
        f'export ZPDK45_JOBS="${{WQ_THREADS:-{threads}}}"',
        ': "${TOOLS_PREFIX:?Set TOOLS_PREFIX to the pinned tool prefix}"',
        'export TOOLS_PREFIX PATH="$TOOLS_PREFIX/bin:$PATH"',
        'make pdk PYTHON="$TOOLS_PREFIX/bin/python"',
        'scratch=$(mktemp -d)',
        """trap 'rm -rf -- "$scratch"' EXIT""",
        '"$TOOLS_PREFIX/bin/python" -m generators.io.liberty_v16 --out "$scratch" ' + shlex.join(arguments),
        'destination=' + shlex.quote(str(destination)),
        '"$TOOLS_PREFIX/bin/python" -m tools.io_v16_pex_plan publish-shard '
        f'--source "$scratch/{shard}" --destination "$destination" --name {shard}',
    ))


def publish_shard(source, destination, name):
    """Publish a complete shard into a trusted, pinned destination."""
    require(re.fullmatch(r'shard-[0-9]+\.json', name), 'invalid shard filename')
    raw = capture(source)
    with directory(destination, create=True, trusted='shard destination', owned=True) as parent:
        temporary = f'.{name}.{secrets.token_hex(8)}'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o644, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
                os.fsync(stream.fileno())
            try:
                os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            except FileExistsError:
                existing_fd = os.open(name, FILE_FLAGS, dir_fd=parent)
                try:
                    require(stat.S_ISREG(os.fstat(existing_fd).st_mode), f'{name}: expected a regular file')
                    with open(existing_fd, 'rb', closefd=False) as existing:
                        require(existing.read(len(raw) + 1) == raw, f'{name}: existing shard differs')
                finally:
                    os.close(existing_fd)
        finally:
            os.unlink(temporary, dir_fd=parent)
        os.fsync(parent)


def plan_documents(frozen_sha, shard_count, grid, corners, conditions, queue, tool_lock):
    matches(frozen_sha, SHA, 'frozen SHA')
    require(type(grid) is str and grid in GRIDS, 'unknown characterization grid')
    points = lib.points(GRIDS[grid])
    integer(shard_count, 'shard count', 2, len(points))
    fields(conditions, {'temp', 'v_core', 'v_io'}, 'conditions')
    require(all(type(value) in (float, int) and -math.inf < value < math.inf for value in conditions.values()),
            'conditions must be finite numbers')
    fields(queue, {'threads', 'mem_gb', 'hours', 'priority', 'work_dir', 'output_root'}, 'queue')
    for key in ('threads', 'mem_gb', 'hours'):
        integer(queue[key], key, 1)
    integer(queue['priority'], 'priority', 1, 3)
    for path, label in ((queue['work_dir'], 'work directory'), (queue['output_root'], 'output root')):
        require(type(path) is str and path.strip() and path.isprintable(), f'invalid {label}')
        without_holdout(path, label)
        require('holdout' not in path.casefold() and 'tools/heavy' not in path, f'forbidden {label}')
    work_dir = Path(queue['work_dir'])
    require(work_dir.is_absolute() and '..' not in work_dir.parts,
            '--work-dir must be absolute and contain no .. components')
    output_root = Path(queue['output_root'])
    require('..' not in output_root.parts, '--output-root must contain no .. components')
    norm_work = Path('/') / os.path.normpath(work_dir).lstrip('/')
    staging_root = norm_work / 'wq-auto'
    norm_output = Path('/') / os.path.normpath(norm_work / output_root).lstrip('/')
    require(not ('wq-auto' in norm_output.parts or norm_output.is_relative_to(staging_root)
                 or staging_root.is_relative_to(norm_output)),
            'output root must not overlap wq-auto staging directory')
    output_root = work_dir / output_root
    require(corners and all(type(corner) is str for corner in corners) and len(set(corners)) == len(corners),
            'expected unique, non-empty corner pairs')
    slices = [points[index::shard_count] for index in range(shard_count)]
    require(sorted(point for part in slices for point in part) == sorted(set(points)), 'invalid shard partition')
    header = dict(schema_version=1, frozen_sha=frozen_sha, tool_lock_sha256=tool_lock, thkox_sha256=lib.THKOX_SHA256,
                  ngspice_version=lib.NGSPICE_VERSION, thin_max_v=lib.THIN_MAX_V, grid=grid, conditions=conditions,
                  queue=queue, shard_count=shard_count)
    key_pin = sha256(canonical(dict(header, corners=sorted(corners))))[:16]
    staging = Path('wq-auto') / key_pin
    plan_output_root = output_root / key_pin
    table, rows = {}, []
    for corner in sorted(corners):
        cfg = condition(header, corner)
        target = corner_dir(corner)
        table[corner] = []
        for index, part in enumerate(slices):
            name = f'io-v16-pex-{cfg.core_corner}-{cfg.rc_corner}-{index}'
            key = f'p{queue["priority"]}:io-v16-pex:{key_pin}:{target}-{index}'
            cmd = shard_command(cfg, grid, index, shard_count, plan_output_root / target, queue['threads'])
            table[corner].append(dict(key=key, point_count=len(part),
                                      output_relpath=f'{key_pin}/{target}/shard-{index}.json', cmd=cmd))
            rows.append(dict(key=key, cmd=cmd, purpose='Characterize extracted banked IO timing', host='any',
                             name=name, dir=str(work_dir / staging / name), archive_sha=frozen_sha,
                             **{key: queue[key] for key in ('priority', 'threads', 'mem_gb', 'hours')}))
    return dict(header, corners=table), rows


def plan_manifest(files, tool_lock):
    hashes = file_hashes(files)
    return dict(schema_version=1, tool_lock_sha256=tool_lock, plan_sha256=hashes['plan.json'],
                jsonl_sha256=hashes['wq-shards.jsonl'], files=hashes)


def write_files(parent, files):
    for name, raw in files.items():
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())


def plan(out, *, frozen_sha, shard_count, work_dir, grid='smoke', corners=('tt:typ',), temp=float(lib.TEMPERATURE_C),
         v_core=lib.Conditions.v_core, v_io=lib.Conditions.v_io, threads=4, mem_gb=8, hours=4, priority=2,
         output_root='build/io-liberty-v16'):
    """Build and publish a deterministic plan and queue inventory."""
    tool_lock = tool_lock_digest()
    conditions = dict(temp=temp, v_core=v_core, v_io=v_io)
    queue = dict(threads=threads, mem_gb=mem_gb, hours=hours, priority=priority, work_dir=work_dir,
                 output_root=output_root)
    document, rows = plan_documents(frozen_sha, shard_count, grid, tuple(corners), conditions, queue, tool_lock)
    files = {'plan.json': json_bytes(document), 'wq-shards.jsonl': b''.join(map(json_bytes, rows))}
    files['plan-manifest.json'] = json_bytes(plan_manifest(files, tool_lock))
    with publication(out) as stage:
        write_files(stage, files)


def verify_plan(plan_dir):
    """Capture a plan and reconstruct its permitted commands and inventories."""
    tool_lock = tool_lock_digest()
    with directory(plan_dir) as parent:
        inventory(parent, PLAN_FILES, 'plan')
        files = {name: read_file(parent, name) for name in PLAN_FILES}
    manifest = json_object(files.pop('plan-manifest.json'), 'plan manifest')
    require(same_json(manifest, plan_manifest(files, tool_lock)), 'plan manifest or tool lock differs')
    document = json_object(files['plan.json'], 'plan')
    require(type(document['corners']) is dict, 'expected a corner table')
    expected, rows = plan_documents(document['frozen_sha'], document['shard_count'], document['grid'],
                                    document['corners'], document['conditions'], document['queue'], tool_lock)
    require(same_json(document, expected), 'plan fields or shard table differ')
    observed = [parse_json(line) for line in files['wq-shards.jsonl'].splitlines()]
    require(same_json(observed, rows), 'queue rows differ from plan')
    return document, manifest['plan_sha256']


def shard_names(plan):
    return tuple(f'shard-{index}.json' for index in range(plan['shard_count']))


def configuration_fields(record, cfg, grid):
    rails = record['rails_v']
    require(type(rails) is dict and all(type(value) in (float, int) for value in rails.values())
            and rails == cfg.rails(), 'characterization rails differ')
    require(same_json(record['grid'], grid), 'characterization grid differs')


def point_rows(raw, expected):
    require(type(raw) is list and len(raw) == len(expected), 'point coverage differs')
    for row, point in zip(raw, expected, strict=True):
        require(type(row) is list and len(row) == 4 and all(type(value) is int for value in row[:3])
                and tuple(row[:3]) == point, 'point coverage differs')
        require(type(row[3]) is dict, 'expected point metrics')
        lib.validate_metrics(row[3])
    return raw


def validate_shards(files, plan, cfg, grid):
    """Validate every shard and collect the inputs the merged receipt must preserve."""
    count = plan['shard_count']
    expected_points = lib.points(grid)
    pins = dict(frozen_sha=plan['frozen_sha'], thkox_sha256=lib.THKOX_SHA256, ngspice_version=lib.NGSPICE_VERSION,
                tool_lock_sha256=plan['tool_lock_sha256'], core_corner=cfg.core_corner, rc_corner=cfg.rc_corner)
    common, pex, points = None, [], []
    for index, name in enumerate(shard_names(plan)):
        shard = json_object(files[name], name)
        integer(shard['shard_index'], 'shard index', index, index)
        integer(shard['shard_count'], 'shard count', count, count)
        configuration_fields(shard, cfg, grid)
        source = shard['provenance']
        require(type(source) is dict and all(source.get(key) == value for key, value in pins.items()),
                f'{name}: provenance pins differ')
        decks = source['decks']
        require(type(decks) is dict and decks.keys() == lib.ROLES.keys(), f'{name}: extraction deck set differs')
        layouts, pex_hashes = {}, {}
        for cell, deck in decks.items():
            require(type(deck) is dict, f'{name}: expected a {cell} extraction deck')
            layouts[cell] = {'layout_sha256': matches(deck.get('layout_sha256'), DIGEST, f'{cell} layout SHA-256')}
            pex_hashes[cell] = matches(deck.get('pex_sha256'), DIGEST, f'{cell} PEX SHA-256')
        provenance = dict(source, decks=layouts)
        if common is None:
            common = provenance
        require(same_json(provenance, common), f'{name}: shard provenance differs')
        pex.append(pex_hashes)
        points.extend(point_rows(shard['points'], expected_points[index::count]))
    return common, pex, sorted(points, key=lambda row: row[:3])


def validate_characterization(files, cfg, grid, expected):
    record = json_object(files[CHARACTERIZATION], CHARACTERIZATION)
    provenance, pex, points = expected
    configuration_fields(record, cfg, grid)
    require(type(record['temperature_c']) in (float, int) and record['temperature_c'] == cfg.temp,
            'characterization temperature differs')
    require(same_json(record['arcs'], lib.ARCS) and same_json(record['points'], points),
            'merged characterization rows differ')
    require(same_json(record['provenance'], provenance) and same_json(record['shard_pex_sha256'], pex),
            'merged characterization provenance or PEX hashes differ')
    peak = record['peak_thin_voltage_v']
    require(type(peak) in (float, int) and 0 <= peak <= lib.THIN_MAX_V
            and peak == max(row[3]['peak_thin_voltage_v'] for row in points), 'merged thin-oxide peak differs')
    require(record.get('liberty_mode', 'real_pex') == 'real_pex', 'invalid merged Liberty mode')
    require(record['liberty_sha256'] == sha256(files[LIBERTY]), 'merged Liberty digest differs')
    require(files[LIBERTY] == lib.emit(cfg, grid, provenance, points).encode(), 'merged Liberty content differs')
    return record


def report_envelope(raw, kind, cfg, run_id, tool_lock, targets, record, probes):
    # The release parser converts JSON decimals to exact rational numbers.
    envelope = contract._decode(raw, kind)
    label = f'{kind} native report'
    fields(envelope, RELEASE_REPORT_FIELDS | REPORT_BINDING_FIELDS, label)
    for field, expected in targets.items():
        require(envelope[field] == expected, f'{label}: {field} differs from reduced corner')
    require(envelope['kind'] == kind and envelope['run_id'] == run_id and envelope['tool_lock_sha256'] == tool_lock,
            f'{kind}: report kind, run or tool lock differs')
    pins = tuple(matches(envelope[name], DIGEST, f'{kind} {name}') for name in ('plan_sha256', 'kit_sha256'))
    data = envelope['data']
    require(type(data) is dict and data, f'{kind}: expected non-empty report data')
    observations = contract._REPORT_READERS[kind](data, kind)
    corners = {key[0] for group in ('grid', 'held_out', 'outside') for key in observations.get(group, {})}
    corners.update(observations.get('bidir', {}))
    require(corners == {cfg.core_corner}, f'{kind}: report core corner differs')
    require({key[-2:] for key in observations['held_out']} == probes, f'{kind}: report held-out coordinates differ')
    tables = [(cfg.core_corner, *arc[:4], metric) for arc, metric in product(lib.ARCS, lib.METRICS)]
    expected_held_out = {(*table, *point) for table, point in product(tables, probes)}
    require(observations['held_out'].keys() == expected_held_out, f'{kind}: report held-out observations differ')
    expected_grid = {(cfg.core_corner, *lib.ARCS[index][:4], metric, x, y):
                     Decimal(str(metrics[metric])) if kind == 'extracted' else round(metrics[metric])
                     for index, x, y, metrics in record['points'] for metric in lib.METRICS}
    observed_grid = observations['grid']
    if kind == 'sta':
        grid_matches = (observed_grid.keys() == expected_grid.keys()
                        and all(sta_matches(observed_grid[key], expected) for key, expected in expected_grid.items()))
    else:
        grid_matches = observed_grid == expected_grid
    require(grid_matches, f'{kind}: report grid observations differ')
    return pins


def parse_decimal_json(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object,
                          parse_float=Decimal, parse_constant=finite_float)
    except (InvalidOperation, RecursionError) as error:
        raise ValueError('invalid JSON decimal or nesting') from error


def exact_json(value):
    """Encode parsed release JSON without rounding exact decimal observations."""
    if isinstance(value, Decimal):
        require(value.is_finite(), 'expected a finite JSON decimal')
        return str(value).encode('ascii')
    if isinstance(value, list):
        return b'[' + b','.join(map(exact_json, value)) + b']'
    if isinstance(value, dict):
        return b'{' + b','.join(canonical(key) + b':' + exact_json(item) for key, item in sorted(value.items())) + b'}'
    return canonical(value)


def probe_pairs(probes):
    require(type(probes) is list and probes and all(type(row) is list and len(row) == 2
            and all(type(value) in (Decimal, float, int) for value in row)
            for row in probes), 'expected held-out slew and load pairs')
    exact = [[Decimal(str(value)) for value in row] for row in probes]
    require(all(value.is_finite() and value > 0 for row in exact for value in row),
            'expected finite positive held-out coordinates')
    return exact


def validate_probes(probes, grid):
    coordinates = {tuple(row) for row in probe_pairs(probes)}
    require(len(coordinates) == len(probes), 'duplicate held-out probes')
    slew, load = grid
    require(all(slew[0] < x < slew[-1] and load[0] < y < load[-1]
                and (x not in slew or y not in load) for x, y in coordinates), 'invalid held-out coordinates')
    return coordinates


def validate_verification_receipt(raw, targets, reports):
    receipt = json_object(raw, VERIFICATION_RECEIPT)
    fields(receipt, {'status', 'code', 'diagnostics', 'details'}, VERIFICATION_RECEIPT)
    require(type(receipt['status']) is int and receipt['status'] == 0 and receipt['code'] == 'pass',
            f'{VERIFICATION_RECEIPT}: expected a passing native check')
    details = receipt['details']
    require(isinstance(details, dict), f'{VERIFICATION_RECEIPT}: expected an object in details')
    for field, expected in targets.items():
        require(details.get(field) == expected, f'{VERIFICATION_RECEIPT}: {field} differs from reduced corner')
    for kind, name in BOUND_REPORTS.items():
        field = f'{kind}_report_sha256'
        require(details.get(field) == sha256(reports[name]),
                f'{VERIFICATION_RECEIPT}: {field} differs from report bytes')


def descriptor_files(reports, files, cfg, run_id, probes, tool_lock, record):
    require(type(run_id) is str and bool(run_id), 'expected a run ID')
    targets = dict(rc_corner=cfg.rc_corner, characterization_sha256=sha256(files[CHARACTERIZATION]),
                   liberty_sha256=sha256(files[LIBERTY]))
    coordinates = validate_probes(probes, record['grid'])
    pins = []
    descriptors = dict(reports)
    for kind, bound_name in BOUND_REPORTS.items():
        raw = reports[bound_name]
        pins.append(report_envelope(raw, kind, cfg, run_id, tool_lock, targets, record, coordinates))
        bound = parse_decimal_json(raw)
        # The downstream release contract has a fixed report schema.
        report = f'{kind}-report.json'
        descriptors[report] = exact_json({key: bound[key] for key in RELEASE_REPORT_FIELDS}) + b'\n'
        descriptor = dict(report=report, sha256=sha256(descriptors[report]), exit_code=0)
        if kind == 'extracted':
            descriptor.update(run_id=run_id, characterization_sha256=targets['characterization_sha256'],
                              held_out=probe_pairs(probes))
        descriptors[f'{kind}.json'] = exact_json(descriptor) + b'\n'
    require(pins[0] == pins[1], 'independent report plan or kit pins differ')
    validate_verification_receipt(reports[VERIFICATION_RECEIPT], targets, reports)
    return descriptors


def validate_descriptors(files, record, run_id, probes):
    observed = {name: files[name] for name in REPORT_FILES}
    # The closure API opens paths. Give it private copies of the verified bytes.
    with (temporary_base() as (base, _),
          tempfile.TemporaryDirectory(prefix='io-pex-verify-', dir=base) as scratch):
        directory_path = Path(scratch)
        with directory(directory_path) as fd:
            private_directory(fd, os.fstat(fd))
            write_files(fd, observed | {name: files[name] for name in (LIBERTY, CHARACTERIZATION)})
        arguments = (directory_path / name for name in (LIBERTY, CHARACTERIZATION, 'extracted.json', 'sta.json'))
        pex = closure.pex_inputs(*arguments)
        closure_probes = parse_json(exact_json(probe_pairs(probes)))
        require(pex.liberty == files[LIBERTY] and same_json(pex.characterization, record)
                and pex.run_id == run_id and same_json(pex.probes, closure_probes)
                and all(pex.reports[kind].payload == observed[f'{kind}-report.json'] for kind in REPORT_KINDS),
                'closure inputs differ from captured files')


@contextmanager
def merge_scratch_base(out):
    # characterize resolves its output path before writing, so keep it outside the output parent.
    with temporary_base() as temporary:
        path, _ = temporary
        require(not path.is_relative_to(out.parent), 'set TMPDIR outside the output parent for merge')
        yield temporary


def reduce(plan_dir, shards_dir, out, *, corner=None, extracted_report=None, sta_report=None, run_id=None,
           held_out=None, verification_receipt=None):
    """Validate imported shards and publish the merged corner directories."""
    supplied = [value is not None for value in (extracted_report, sta_report, run_id, held_out, verification_receipt)]
    require(all(supplied) or not any(supplied), 'supply all five independent report options together')
    plan, plan_pin = verify_plan(plan_dir)
    corners = [corner] if corner is not None else sorted(plan['corners'])
    require(all(target in plan['corners'] for target in corners), 'selected corner is absent from plan')
    grid = GRIDS[plan['grid']]
    reports = {}
    if all(supplied):
        require(len(corners) == 1, 'independent reports require a single target corner')
        reports = {name: capture(path) for name, path in zip(BOUND_REPORTS.values(), (extracted_report, sta_report))}
        reports[VERIFICATION_RECEIPT] = capture(verification_receipt)

    out = safe_path(out)
    names = shard_names(plan)
    hashes, validated = {}, {}
    with merge_scratch_base(out) as temporary, publication(out, temporary=temporary) as stage:
        temp_base, _ = temporary
        with directory(shards_dir) as shards:
            for target in corners:
                cfg = condition(plan, target)
                paths = [Path(shard['output_relpath']) for shard in plan['corners'][target]]
                # Plan verification reconstructs every path and checks that they match.
                pin, folder = paths[0].parent.parts
                with subdirectory(shards, pin) as plan_shards, subdirectory(plan_shards, folder) as source:
                    files = {path.name: read_file(source, path.name) for path in paths}
                validated[target] = cfg, files, validate_shards(files, plan, cfg, grid)
        for target in corners:
            name = corner_dir(target)
            cfg, shards, expected = validated[target]
            with tempfile.TemporaryDirectory(prefix='io-pex-merge-', dir=temp_base) as scratch:
                work = Path(scratch)
                with directory(work) as work_fd:
                    private_directory(work_fd, os.fstat(work_fd))
                    write_files(work_fd, shards)
                    lib.characterize(cfg, work, grid=grid, shard_count=plan['shard_count'], merge=True)
                    files = {key: read_file(work_fd, key) for key in (LIBERTY, CHARACTERIZATION)}
            record = validate_characterization(files, cfg, grid, expected)
            if reports:
                files.update(descriptor_files(reports, files, cfg, run_id, held_out, plan['tool_lock_sha256'], record))
                validate_descriptors(files, record, run_id, held_out)
            corner_files = shards | files
            os.mkdir(name, mode=0o755, dir_fd=stage)
            with subdirectory(stage, name) as fd:
                write_files(fd, corner_files)
                inventory(fd, (*names, *files), name)
                os.fsync(fd)
            hashes.update({f'{name}/{key}': pin for key, pin in file_hashes(corner_files).items()})
        manifest = dict(schema_version=1, plan_sha256=plan_pin, tool_lock_sha256=plan['tool_lock_sha256'],
                        corners=corners, descriptors_status=VERIFIED if reports else PENDING, files=hashes)
        write_files(stage, {MANIFEST: json_bytes(manifest)})
        inventory(stage, (MANIFEST, *(corner_dir(target) for target in corners)), 'reduction')


def verify(plan_dir, reduce_dir=None):
    """Verify exact plan and reduction inventories without reopening input files."""
    plan, plan_pin = verify_plan(plan_dir)
    if reduce_dir is None:
        return
    with directory(reduce_dir) as root:
        manifest = json_object(read_file(root, MANIFEST), MANIFEST)
        fields(manifest, {'schema_version', 'plan_sha256', 'tool_lock_sha256', 'corners',
                          'descriptors_status', 'files'}, MANIFEST)
        integer(manifest['schema_version'], 'reduction schema version', 1, 1)
        require(manifest['plan_sha256'] == plan_pin and manifest['tool_lock_sha256'] == plan['tool_lock_sha256'],
                'reduction plan or tool lock differs')
        corners = manifest['corners']
        require(type(corners) is list and (corners == sorted(plan['corners'])
                or (len(corners) == 1 and type(corners[0]) is str and corners[0] in plan['corners'])),
                'invalid reduction corners')
        status = manifest['descriptors_status']
        require(status == PENDING or (status == VERIFIED and len(corners) == 1), 'invalid descriptor status')
        names = (*shard_names(plan), LIBERTY, CHARACTERIZATION, *(REPORT_FILES if status == VERIFIED else ()))
        inventory(root, (MANIFEST, *(corner_dir(corner) for corner in corners)), 'reduction')
        files = {}
        for corner in corners:
            name = corner_dir(corner)
            with subdirectory(root, name) as fd:
                inventory(fd, names, name)
                files[corner] = {key: read_file(fd, key) for key in names}
        hashes = {f'{corner_dir(corner)}/{key}': pin
                  for corner, captured in files.items() for key, pin in file_hashes(captured).items()}
        require(same_json(hashes, manifest['files']), 'reduction manifest digests differ')
    grid = GRIDS[plan['grid']]
    for corner, captured in files.items():
        cfg = condition(plan, corner)
        expected = validate_shards(captured, plan, cfg, grid)
        record = validate_characterization(captured, cfg, grid, expected)
        if status == VERIFIED:
            extracted = json_object(captured['extracted.json'], 'extracted descriptor', decode=parse_decimal_json)
            run_id, probes = extracted['run_id'], extracted['held_out']
            reports = {name: captured[name] for name in (*BOUND_REPORTS.values(), VERIFICATION_RECEIPT)}
            descriptors = descriptor_files(reports, captured, cfg, run_id, probes, plan['tool_lock_sha256'], record)
            for kind in REPORT_KINDS:
                report, name = f'{kind}-report.json', f'{kind}.json'
                require(captured[report] == descriptors[report], f'{kind}: report differs from native report')
                require(same_json(parse_json(captured[name]), parse_json(descriptors[name])),
                        f'{kind}: descriptor differs')
            validate_descriptors(captured, record, run_id, probes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    planning = commands.add_parser('plan')
    planning.add_argument('--out', type=Path, required=True)
    planning.add_argument('--frozen-sha', required=True)
    planning.add_argument('--shard-count', type=int, required=True)
    planning.add_argument('--grid', choices=GRIDS, default='smoke')
    planning.add_argument('--corners', type=lambda value: value.split(','), default=('tt:typ',))
    planning.add_argument('--temp', type=float, default=float(lib.TEMPERATURE_C))
    planning.add_argument('--v-core', type=float, default=lib.Conditions.v_core)
    planning.add_argument('--v-io', type=float, default=lib.Conditions.v_io)
    for flag, default in (('threads', 4), ('mem-gb', 8), ('hours', 4), ('priority', 2)):
        planning.add_argument('--' + flag, type=int, default=default)
    planning.add_argument('--work-dir', required=True, help='absolute root for isolated queue checkouts')
    planning.add_argument('--output-root', default='build/io-liberty-v16',
                          help='shared shard output root, absolute or relative to --work-dir')

    reducing = commands.add_parser('reduce')
    reducing.add_argument('--plan-dir', type=Path, required=True)
    reducing.add_argument('--shards-dir', type=Path, required=True)
    reducing.add_argument('--out', type=Path, required=True)
    reducing.add_argument('--corner')
    for kind in REPORT_KINDS:
        reducing.add_argument(f'--{kind}-report', type=Path,
                              help='native report with RC corner, characterization digest and Liberty digest')
    reducing.add_argument('--verification-receipt', type=Path, help='passing native verification.json for both reports')
    reducing.add_argument('--run-id')
    reducing.add_argument('--held-out', type=lambda value: probe_pairs(parse_decimal_json(value.encode('utf-8'))))

    verifying = commands.add_parser('verify')
    verifying.add_argument('--plan-dir', type=Path, required=True)
    verifying.add_argument('--reduce-dir', type=Path)

    publishing = commands.add_parser('publish-shard')
    publishing.add_argument('--source', type=Path, required=True)
    publishing.add_argument('--destination', type=Path, required=True)
    publishing.add_argument('--name', required=True)
    args = vars(parser.parse_args(argv))
    command = args.pop('command')
    try:
        {'plan': plan, 'reduce': reduce, 'verify': verify, 'publish-shard': publish_shard}[command](**args)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, AssertionError,
            subprocess.SubprocessError) as error:
        print(f'IO PEX {command} refused: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
