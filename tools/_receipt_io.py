# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read and publish private, canonical JSON receipts."""
from contextlib import contextmanager
import errno
import grp
import json
import os
from pathlib import Path
import pwd
import stat
import struct
from tempfile import TemporaryDirectory

from tools.clkbuf_handoff import _rename_noreplace
from tools.v15_release_closure import open_directory, open_entry, output_lock, safe_path

RECEIPT = 'receipt.json'
RECEIPT_LIMIT = 128 * 1024


def canonical(record):
    return (json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def private_group(info, user, group):
    if info.st_gid != user.pw_gid or info.st_gid != os.getegid() or set(group.gr_mem) - {user.pw_name}:
        return False
    try:
        return all(entry.pw_uid == info.st_uid for entry in pwd.getpwall() if entry.pw_gid == info.st_gid)
    except (KeyError, OSError):
        return False


def trusted_parent(fd):
    """Refuse writers other than the owner, including named ACL principals."""
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & stat.S_IWOTH:
        raise ValueError('Unsafe receipt parent owner or mode')
    try:
        user = pwd.getpwuid(info.st_uid)
        group = grp.getgrgid(info.st_gid)
    except KeyError as error:
        raise ValueError('Unresolved receipt parent owner or group') from error
    if info.st_mode & stat.S_IWGRP and not private_group(info, user, group):
        raise ValueError('Receipt parent group is not a private user group')
    entry = struct.Struct('<HHI')
    for attribute in ('system.posix_acl_access', 'system.posix_acl_default'):
        try:
            acl = os.getxattr(fd, attribute)
        except OSError as error:
            if error.errno == errno.ENODATA:
                continue
            if error.errno == errno.ENOTSUP and not (info.st_mode & stat.S_IWGRP):
                continue
            raise
        if acl[:4] != struct.pack('<I', 2) or (len(acl) - 4) % entry.size:
            raise ValueError('Malformed receipt parent ACL')
        if any(tag not in (0x01, 0x04, 0x10, 0x20) or perm & ~7 or identity != 0xffffffff
               for tag, perm, identity in entry.iter_unpack(acl[4:])):
            raise ValueError('Receipt parent ACL grants named access')


def unchanged(before, after):
    return os.path.samestat(before, after) and (
        before.st_mode, before.st_uid, before.st_gid, before.st_nlink, before.st_size,
        before.st_mtime_ns, before.st_ctime_ns,
    ) == (
        after.st_mode, after.st_uid, after.st_gid, after.st_nlink, after.st_size,
        after.st_mtime_ns, after.st_ctime_ns,
    )


def private_entry(info, mode):
    if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise ValueError('Receipt does not have private ownership and permissions')


def read_file(parent_fd, name, *, limit, private=False):
    before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    with open_entry(parent_fd, name, directory=False, inspected=before) as fd:
        if private:
            private_entry(before, 0o600)
        if before.st_size > limit:
            raise ValueError(f'Input file is too large: {name}')
        with open(fd, 'rb', closefd=False) as stream:
            raw = stream.read(before.st_size + 1)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if len(raw) != before.st_size or not unchanged(before, after) or not unchanged(after, current):
            raise ValueError(f'File changed during read: {name}')
    return raw


@contextmanager
def stage_output(path):
    out = safe_path(path)
    with open_directory(out.parent) as parent_fd, output_lock(parent_fd):
        trusted_parent(parent_fd)
        fd_path = Path(f'/proc/self/fd/{parent_fd}')
        # A staging name must leave the destination absent until the rename.
        prefix = '.stage-receipt-' if not out.name.startswith('.stage-receipt-') else '.alt-receipt-'
        with TemporaryDirectory(prefix=prefix, dir=fd_path) as directory:
            stage = Path(directory)
            assert stage.name != out.name
            with open_entry(parent_fd, stage.name, directory=True) as stage_fd:
                os.fchmod(stage_fd, 0o700)
                yield stage
                trusted_parent(parent_fd)
                if (safe_path(out) != out or not os.path.samestat(out.parent.stat(), os.fstat(parent_fd))
                        or not os.path.samestat(stage.lstat(), os.fstat(stage_fd))):
                    raise ValueError('Receipt path changed during publication')
                os.fsync(stage_fd)
                _rename_noreplace(parent_fd, stage.name, out.name)
                os.fsync(parent_fd)


def write_private_file(path, raw):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), 'wb') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def pinned_directory(parent, name, *, private=False):
    with open_entry(parent, name, directory=True) as directory:
        before = os.fstat(directory)
        if private:
            private_entry(before, 0o700)
        yield directory
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not unchanged(before, after):
            raise ValueError(f'Directory changed during read: {name}')


@contextmanager
def receipt_directory(path):
    path = safe_path(path)
    with open_directory(path.parent) as parent_fd:
        trusted_parent(parent_fd)
        with pinned_directory(parent_fd, path.name, private=True) as directory:
            yield directory
        if not os.path.samestat(path.parent.stat(), os.fstat(parent_fd)):
            raise ValueError('Receipt parent changed during read')


def receipt_bytes(path):
    with receipt_directory(path) as directory:
        return read_file(directory, RECEIPT, limit=RECEIPT_LIMIT, private=True)
