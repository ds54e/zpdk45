#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan distributed SRAM timing sweeps and reduce their completed pieces."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
import ast
import base64
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass
import errno
import fcntl
from functools import lru_cache, partial
import grp
import gzip
import hashlib
from inspect import getsource
import io
import json
import math
import os
import pwd
import re
import secrets
import shlex
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import time
from types import SimpleNamespace
import zlib

from checks.sram.timing.samples import collection_jobs, ordered_shard_results
from generators.sram.timing import sweep
from tools import shard_plan
from tools.shard_plan import canonical, finite_float, unique_object


MASTERS = {'8x2': 'ZPDK45_SRAM_8X2', '8x4': 'ZPDK45_SRAM_8X4'}
SWEEP_PATH = 'generators/sram/timing/sweep.py'
INPUT_PATHS = [SWEEP_PATH, 'generators/sram/macro.json',
               'generators/sram/contract.py', 'generators/sram/family.py', 'env/tools.lock.json']
RC_DIRECTORY = '.a2-rc'
RUNNER_DIRECTORY = '.a2-runner'

FROZEN_PROBE = """\
import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from generators.sram.timing import sweep

parser_init = argparse.ArgumentParser.__init__

def exact_parser(self, *args, **kwargs):
    kwargs['allow_abbrev'] = False
    parser_init(self, *args, **kwargs)

argparse.ArgumentParser.__init__ = exact_parser

for master, (shard, expected) in json.load(sys.stdin).items():
    options = {'master': master, 'shard': shard, 'out': Path('probe-output'),
               'freeze': '0' * 64, 'rc_order': 'probe-numbering'}
    checked = []

    def check_run(args, contract, shards):
        if any(getattr(args, name, None) != value for name, value in options.items()):
            raise ValueError('run did not receive the expected options')
        if sweep.digest(sweep.canonical(sweep.freeze(contract, {}, shards))) != expected:
            raise ValueError(f'{master}: frozen revision has a different sweep inventory')
        checked.append(True)
        return 0

    # Check the parsed options and inventory before qualification or simulation.
    sweep.run_shard = check_run
    if sweep.main(['run', '--master', master, '--shard', shard, '--out', str(options['out']),
                   '--freeze', options['freeze'], '--rc-order', options['rc_order']]) != 0 or not checked:
        raise ValueError('run did not select the requested shard')
"""


def is_partial(name):
    return '.tmp.' in name


def is_quarantine(name):
    return re.fullmatch(r'\.a2-quarantine-[0-9a-f]{32}', name) is not None


def plain_tree(directory):
    """Accept only regular directories and files without unfinished copies."""
    for item in directory.iterdir():
        if item.is_symlink():
            return False
        if item.is_dir():
            if is_partial(item.name) or not plain_tree(item):
                return False
        elif not item.is_file():
            return False
    return True


def case_set_digest(names):
    # Bind the full receipt set without embedding each filename in the command.
    return hashlib.sha256('\n'.join(sorted(names)).encode('ascii')).hexdigest()


CONTRACTS = {master: sweep.resolve_member(master) for master in MASTERS.values()}
INVENTORIES = {master: sweep.inventory(contract) for master, contract in CONTRACTS.items()}


def read_receipt(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                      parse_float=finite_float, parse_constant=finite_float)


def receipt_case_name(record):
    if isinstance(record, dict) and isinstance(record.get('case'), dict):
        return hashlib.sha256(canonical(record['case'])).hexdigest() + '.json'
    return None


def matches_case(record, name):
    filename = receipt_case_name(record)
    return filename is not None and filename == name


def valid_shard(directory, shard, count, case_digest, *, pinned=False):
    try:
        if (not pinned and directory.is_symlink()) or not plain_tree(directory):
            return False
        progress = read_receipt(directory / 'progress.json')
        if not isinstance(progress, dict) or progress.get('shard') != shard or 'interrupted_probe' in progress:
            return False
        for key, value in (('planned_cases', count), ('complete_cases', count), ('refused_cases', 0)):
            if type(progress.get(key)) is not int or progress[key] != value:
                return False

        receipts = list((directory / 'cases').iterdir())
        if count < 1 or len(receipts) != count or case_set_digest(path.name for path in receipts) != case_digest:
            return False
        return all(matches_case(read_receipt(path), path.name) for path in receipts)
    except (OSError, ValueError, RecursionError):
        return False


def valid_piece(directory, master, shard, freeze_sha, count, case_digest, *, pinned=False):
    try:
        receipt = directory / '.complete'
        if (not pinned and directory.is_symlink()) or receipt.is_symlink() or not receipt.is_file():
            return False
        marker = read_receipt(receipt)
        if (not isinstance(marker, dict) or marker.get('master') != master or marker.get('shard') != shard
                or marker.get('freeze_sha256') != freeze_sha or type(marker.get('case_count')) is not int
                or marker['case_count'] != count):
            return False
    except (OSError, ValueError, RecursionError):
        return False
    return valid_shard(directory, shard, count, case_digest, pinned=pinned)


def entry_stat(name, parent=None):
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def fd_path(fd, process='self'):
    return Path(f'/proc/{process}/fd/{fd}')


@contextmanager
def open_directory(name, parent=None, *, create=False):
    try:
        before = entry_stat(name, parent)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        before = entry_stat(name, parent)
    if not stat.S_ISDIR(before.st_mode):
        raise ValueError(f'Unsafe directory: {name}')
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise ValueError(f'Directory replaced while opening: {name}')
        yield fd
    finally:
        os.close(fd)


@lru_cache(maxsize=None)
def is_private_upg(uid, gid):
    if (uid, gid) != (os.geteuid(), os.getegid()):
        return False
    try:
        user = pwd.getpwuid(uid).pw_name
        return set(grp.getgrgid(gid).gr_mem) <= {user} and all(
            entry.pw_uid == uid for entry in pwd.getpwall() if entry.pw_gid == gid)
    except (KeyError, OSError):
        return False


def trusted_access_acl(fd, mode):
    try:
        acl = os.getxattr(fd, 'system.posix_acl_access')
    except OSError as error:
        if error.errno == errno.ENODATA:
            return True
        return error.errno in (errno.EOPNOTSUPP, errno.ENOSYS) and not (mode & 0o020)

    header = struct.Struct('<I')
    entry = struct.Struct('<HHI')
    entries = acl[header.size:]
    if acl[:header.size] != header.pack(2) or len(entries) % entry.size:
        return False
    # Linux ACL v2 tags are ordered. Reject named user and group entries.
    tags = set()
    previous = 0
    for tag, perm, identifier in entry.iter_unpack(entries):
        if tag <= previous or tag not in (0x01, 0x04, 0x10, 0x20) or perm & ~7:
            return False
        if identifier != 0xffffffff or (tag == 0x20 and perm & 2):
            return False
        tags.add(tag)
        previous = tag
    return {0x01, 0x04, 0x20} <= tags


def trusted_directory(fd, *, ancestor=False, system=False):
    info = os.fstat(fd)
    # User namespaces can expose the system ancestors with the root mount's overflow UID.
    owners = {os.geteuid(), 0} if ancestor else {os.geteuid()}
    if system:
        owners.add(entry_stat('/').st_uid)
    sticky = ancestor and info.st_mode & stat.S_ISVTX
    if (info.st_uid not in owners or (info.st_mode & 0o002 and not sticky)
            or not trusted_access_acl(fd, info.st_mode)
            or (info.st_mode & 0o020 and not sticky and not is_private_upg(info.st_uid, info.st_gid))):
        raise ValueError('Untrusted piece-store directory or ancestor')


@contextmanager
def open_store(store, *, create=False, entries=None):
    with ExitStack() as stack:
        parts = store.absolute().parts
        root = None
        # Open and check each component, creating missing parents with the same private mode as the store.
        for index, name in enumerate(parts):
            parent = root
            root = stack.enter_context(open_directory(name, parent, create=create))
            ancestor = index < len(parts) - 1
            system = ancestor and (index == 0 or index == 1 and name in ('home', 'tmp'))
            trusted_directory(root, ancestor=ancestor, system=system)
            if entries is not None:
                entries.append((root, name, parent))
        yield root


def tree_mtime(fd, *, reject_partials=False):
    newest = os.fstat(fd).st_mtime_ns
    for name in os.listdir(fd):
        info = entry_stat(name, fd)
        if stat.S_ISDIR(info.st_mode) and not (reject_partials and is_partial(name)):
            with open_directory(name, fd) as child:
                newest = max(newest, tree_mtime(child, reject_partials=reject_partials))
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Unsafe tree entry: {name}')
        newest = max(newest, info.st_mtime_ns)
    return newest


def regular_fd(name, parent, flags=os.O_RDONLY):
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, mode=0o600, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f'Expected a regular file: {name}')
    return fd


def trusted_file_fd(name, parent):
    fd = regular_fd(name, parent)
    info = os.fstat(fd)
    if (info.st_uid not in (os.geteuid(), 0) or info.st_mode & 0o002
            or not trusted_access_acl(fd, info.st_mode)
            or (info.st_mode & 0o020 and not is_private_upg(info.st_uid, info.st_gid))):
        os.close(fd)
        raise ValueError(f'Untrusted bundle input file: {name}')
    return fd


def read_at(name, parent):
    with os.fdopen(regular_fd(name, parent), encoding='utf-8') as receipt:
        return json.load(receipt, object_pairs_hook=unique_object, parse_float=finite_float,
                         parse_constant=finite_float)


def same_entry(fd, name, parent=None):
    try:
        return os.path.samestat(entry_stat(name, parent), os.fstat(fd))
    except FileNotFoundError:
        return False


def rename_new(source, target, source_parent, target_parent):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename_noreplace = 1
    if rename(source_parent, os.fsencode(source), target_parent, os.fsencode(target), rename_noreplace) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), source)


@contextmanager
def quarantine(parent, *, locks=None, master=None):
    name = '.a2-quarantine-' + secrets.token_hex(16)
    with ExitStack() as stack:
        lock = None
        if locks is not None:
            lock = stack.enter_context(open_lock(locks, staging_lock(master, name), create=True, exclusive=True))
        os.mkdir(name, mode=0o700, dir_fd=parent)
        private = stack.enter_context(open_directory(name, parent))
        trusted_directory(private)
        info = os.fstat(private)
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('Quarantine directory is not private')
        if lock is not None:
            record_owner(lock, master, None, name, info)
        try:
            yield private
        finally:
            if same_entry(private, name, parent) and not os.listdir(private):
                os.rmdir(name, dir_fd=parent)


@contextmanager
def open_quarantine_parent(root, master, *, create=False, entries=None):
    member = master.lower()
    with open_directory('.a2-quarantine', root, create=create) as directory:
        trusted_directory(directory)
        with open_directory(member, directory, create=create) as parent:
            trusted_directory(parent)
            parents = ((directory, '.a2-quarantine', root), (parent, member, directory))
            if not all(same_entry(*entry) for entry in parents):
                raise ValueError('Quarantine parent replaced')
            if entries is not None:
                entries.extend(parents)
            yield parent


@contextmanager
def piece_quarantine(root, master, locks):
    with (open_quarantine_parent(root, master, create=True) as parent,
          quarantine(parent, locks=locks, master=master) as private):
        yield private


def claim(name, parent, candidate, private):
    # The private directory is new and this slot is used for one entry.
    os.rename(name, 'claimed', src_dir_fd=parent, dst_dir_fd=private)
    if not same_entry(candidate, 'claimed', private):
        try:
            rename_new('claimed', name, private, parent)
        except FileExistsError:
            pass
        raise ValueError(f'Directory replaced while claiming: {name}')


def remove_claimed(name, parent, candidate, *, private_dir=None):
    with (quarantine(parent) if private_dir is None else private_dir) as private:
        claim(name, parent, candidate, private)
        shutil.rmtree('claimed', dir_fd=private)


@contextmanager
def open_lock(directory, name, *, create=False, exclusive=False, remove=False, shared=False):
    created = False
    if create:
        try:
            fd = regular_fd(name, directory, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            created = True
        except FileExistsError:
            if exclusive:
                raise
    if not created:
        fd = regular_fd(name, directory, os.O_RDONLY if shared else os.O_RDWR)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        # A waiter can open a lock just before its owner unlinks it.
        if not same_entry(fd, name, directory):
            raise BlockingIOError(errno.EAGAIN, f'Lock changed: {name}')
        try:
            yield fd
        finally:
            if (created or remove) and same_entry(fd, name, directory):
                os.unlink(name, dir_fd=directory)
    finally:
        os.close(fd)


def staging_lock(master, name):
    return f'{master.lower()}--{name}.lock'


def record_owner(fd, master, shard, name, info):
    owner = dict(pid=os.getpid(), master=master, shard=shard, tmp_name=name,
                 st_dev=info.st_dev, st_ino=info.st_ino)
    with os.fdopen(os.dup(fd), 'wb') as record:
        record.write(json.dumps(owner).encode('ascii'))
        record.flush()
        os.fsync(record.fileno())


def has_owner(fd, master, shard, name, candidate):
    # Lock metadata is small. Malformed content cannot establish ownership.
    if os.fstat(fd).st_size > 4096:
        return False
    try:
        owner = json.loads(os.read(fd, 4096).decode('utf-8'), object_pairs_hook=unique_object,
                           parse_float=finite_float, parse_constant=finite_float)
    except (ValueError, RecursionError):
        return False
    info = os.fstat(candidate)
    return (isinstance(owner, dict) and type(owner.get('pid')) is int and owner['pid'] > 0
            and owner.get('master') == master and owner.get('shard') == shard and owner.get('tmp_name') == name
            and type(owner.get('st_dev')) is int and owner['st_dev'] == info.st_dev
            and type(owner.get('st_ino')) is int and owner['st_ino'] == info.st_ino)


def inspect_partial(entries, root, source, locks, master, shard, name, min_age, dry_run, legacy_quiesced,
                    external_quarantine):
    lock_name = staging_lock(master, name)
    legacy_fallback = legacy_quiesced and not external_quarantine
    with open_directory(name, source) as candidate:
        if shard is None:
            trusted_directory(candidate)
            if stat.S_IMODE(os.fstat(candidate).st_mode) != 0o700:
                return 'refused_unsafe'
        with ExitStack() as stack:
            lock = None
            owned = False
            if locks is not None:
                try:
                    lock = stack.enter_context(open_lock(locks, lock_name, create=legacy_fallback and not dry_run,
                                                        shared=dry_run))
                except FileNotFoundError:
                    pass
                except BlockingIOError:
                    return 'skipped_active'
                else:
                    owned = has_owner(lock, master, shard, name, candidate)
            if not same_entry(candidate, name, source):
                return 'refused_unsafe'
            newest = tree_mtime(candidate)
            if not owned and not legacy_fallback:
                return 'unknown_ownership'
            if (external_quarantine or not owned) and time.time_ns() - newest < min_age * 1_000_000_000:
                return 'skipped_recent_legacy'
            if not dry_run:
                if (lock is None or not same_entry(candidate, name, source)
                        or not all(same_entry(*entry) for entry in entries)):
                    return 'refused_unsafe'
                remove_claimed(name, source, candidate, private_dir=piece_quarantine(root, master, locks))
                if same_entry(lock, lock_name, locks):
                    os.unlink(lock_name, dir_fd=locks)
            return 'pruned'


def scan_partials(store, master, shards, *, min_age=300, dry_run=False, legacy_quiesced=False,
                  include_quarantine=False):
    summary = {key: [] for key in ('pruned', 'skipped_active', 'skipped_recent_legacy', 'refused_unsafe',
                                  'unknown_ownership')}
    if not shards:
        return summary
    with ExitStack() as stack:
        entries = []
        try:
            root = stack.enter_context(open_store(store, entries=entries))
        except FileNotFoundError:
            return summary
        pattern = re.compile(r'(' + '|'.join(map(re.escape, sorted(shards))) + r')\.tmp\.[A-Za-z0-9_-]+')
        candidates = []
        member = master.lower()
        try:
            source = stack.enter_context(open_directory(member, root))
        except FileNotFoundError:
            pass
        else:
            trusted_directory(source)
            source_entries = ((source, member, root),)
            for name in sorted(os.listdir(source)):
                match = pattern.fullmatch(name)
                if match or is_quarantine(name):
                    candidates.append((name, match[1] if match else None, source, source_entries, False))
        create_locks = legacy_quiesced and not dry_run and bool(candidates)
        if include_quarantine:
            quarantine_entries = []
            try:
                parent = stack.enter_context(open_quarantine_parent(root, master, entries=quarantine_entries))
            except FileNotFoundError:
                pass
            else:
                candidates.extend((name, None, parent, quarantine_entries, True)
                                  for name in sorted(os.listdir(parent)) if is_quarantine(name))
        if not candidates:
            return summary
        try:
            locks = stack.enter_context(open_directory('.a2-locks', root, create=create_locks))
            trusted_directory(locks)
            entries.append((locks, '.a2-locks', root))
        except FileNotFoundError:
            locks = None
        except (OSError, ValueError):
            summary['refused_unsafe'] = sorted(name for name, *_ in candidates)
            return summary
        for name, shard, source, source_entries, external_quarantine in sorted(candidates, key=lambda item: item[0]):
            try:
                result = inspect_partial((*entries, *source_entries), root, source, locks, master, shard, name,
                                         min_age, dry_run, legacy_quiesced, external_quarantine)
            except (OSError, ValueError, RecursionError):
                result = 'refused_unsafe'
            summary[result].append(name)
    return summary


def digest_map(values):
    return isinstance(values, dict) and all(
        isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) for value in values.values())


def resume_manifest(directory, shard, master, freeze, launch, masters, contract_for, legacy):
    owners = set()
    for name in ('manifest.json', 'freeze.json'):
        try:
            manifest = read_at(name, directory)
        except FileNotFoundError:
            continue
        owner = None
        valid = False
        if isinstance(manifest, dict):
            if name == 'manifest.json':
                owner = manifest.get('master')
                digest = manifest.get('freeze_sha256')
                valid = (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                         and (owner != master or digest == freeze))
            else:
                digest = manifest.get('contract')
                valid = (set(manifest) == {'contract', 'inventory', 'inputs'}
                         and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                         and isinstance(manifest['inputs'], dict) and all(map(digest_map, manifest['inputs'].values()))
                         and digest_map(manifest['inventory']) and shard in manifest['inventory'])
                if valid:
                    candidates = (master, *(member for member in masters if legacy and member != master))
                    owner = next((member for member in candidates if digest == contract_for(member).sha256), None)
                    valid = owner != master or hashlib.sha256(canonical(manifest)).hexdigest() == launch
        if not valid or owner not in masters or (owner != master and not legacy):
            raise ValueError(f'Invalid resume {name}: {shard}')
        owners.add(owner)
    if len(owners) > 1:
        raise ValueError(f'Conflicting resume manifests: {shard}')
    return next(iter(owners), None)


def validate_resume_dir(directory, shard, master, freeze, launch, masters, contract_for, case_inventory, *,
                        min_age=None, pending=None, verify=None, legacy_cleanup=None):
    newest = tree_mtime(directory, reject_partials=True)
    legacy = min_age is not None
    quiesced = legacy and time.time_ns() - newest >= min_age * 1_000_000_000
    owner = resume_manifest(directory, shard, master, freeze, launch, masters, contract_for, legacy)
    expected = case_inventory(owner) if owner is not None else set()
    entries = os.listdir(directory)
    if owner is None and {'cases', 'pieces'}.intersection(entries):
        raise ValueError(f'Missing resume manifest: {shard}')
    if 'pieces' in entries and not stat.S_ISDIR(entry_stat('pieces', directory).st_mode):
        raise ValueError(f'Invalid resume pieces: {shard}')
    count = 0
    if 'cases' in entries:
        with open_directory('cases', directory) as receipts, ExitStack() as opened:
            trusted_directory(receipts)
            interrupted = {}
            for name in os.listdir(receipts):
                if not re.fullmatch(r'[0-9a-f]{64}\.json', name):
                    if legacy and re.fullmatch(r'tmp[A-Za-z0-9_-]+', name):
                        fd = regular_fd(name, receipts)
                        opened.callback(os.close, fd)
                        if quiesced and owner == master and legacy_cleanup is not None:
                            interrupted[name] = fd
                    elif pending is not None and name in pending and same_entry(pending[name], name, receipts):
                        interrupted[name] = pending[name]
                    else:
                        raise ValueError(f'Unexpected resume case file: {name}')
                    continue
                if not matches_case(read_at(name, receipts), name):
                    raise ValueError(f'Resume case digest mismatch: {name}')
                if name not in expected:
                    raise ValueError(f'Resume case is outside the shard: {name}')
                count += 1
            if interrupted:
                case_entry = (receipts, 'cases', directory)
                verify(case_entry)
                for name, fd in interrupted.items():
                    private_dir = legacy_cleanup() if legacy_cleanup is not None else None
                    remove_pending_receipt(name, receipts, fd, private_dir=private_dir)
                verify(case_entry)
    if owner != master or (legacy and not quiesced):
        return None
    return count


def remove_pending_receipt(name, receipts, recorded, *, private_dir=None):
    with (quarantine(receipts) if private_dir is None else private_dir) as private:
        os.rename(name, 'claimed', src_dir_fd=receipts, dst_dir_fd=private)
        # Open the claimed object itself, including if a symlink was swapped in.
        claimed = os.open('claimed', os.O_PATH | os.O_NOFOLLOW, dir_fd=private)
        try:
            if os.path.samestat(os.fstat(claimed), os.fstat(recorded)):
                os.unlink('claimed', dir_fd=private)
                return
        finally:
            os.close(claimed)
        rename_new('claimed', name, private, receipts)
        raise ValueError(f'Unexpected resume case file: {name}')


def legacy_work_names(root):
    candidates = []
    for name in sorted(os.listdir(root)):
        if not name.startswith('.a2-work-'):
            continue
        try:
            info = entry_stat(name, root)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            candidates.append(name)
    return candidates


def adopt_legacy(root, resumes, validate, verify, shard, min_age, private_dir):
    with ExitStack() as stack:
        best = None
        for name in legacy_work_names(root):
            with ExitStack() as candidate_stack:
                try:
                    work = candidate_stack.enter_context(open_directory(name, root))
                except FileNotFoundError:
                    continue
                trusted_directory(work)
                try:
                    candidate = candidate_stack.enter_context(open_directory(shard, work))
                except FileNotFoundError:
                    continue
                trusted_directory(candidate)
                count = validate(candidate, min_age=min_age)
                if count is not None and (best is None or count > best[0]):
                    stack.close()
                    source = os.dup(work)
                    stack.callback(os.close, source)
                    pinned = os.dup(candidate)
                    stack.callback(os.close, pinned)
                    best = count, name, source, pinned
        if best is not None:
            _, name, source, pinned = best
            if not (same_entry(source, name, root) and same_entry(pinned, shard, source)):
                raise ValueError(f'Legacy resume directory replaced: {shard}')

            def verify_legacy(*extra):
                verify((source, name, root), (pinned, shard, source), *extra)

            verify_legacy()
            if validate(pinned, min_age=min_age, verify=verify_legacy, legacy_cleanup=private_dir) is None:
                return
            with quarantine(resumes) as private:
                verify_legacy()
                claim(shard, source, pinned, private)
                try:
                    verify((source, name, root), (pinned, 'claimed', private))
                    rename_new('claimed', shard, private, resumes)
                except (OSError, ValueError):
                    rename_new('claimed', shard, private, source)
                    raise


def same_files(source, target, name):
    with (os.fdopen(regular_fd(name, source), 'rb') as left,
          os.fdopen(regular_fd(name, target), 'rb') as right):
        while (chunk := left.read(64 * 1024)) == right.read(64 * 1024):
            if not chunk:
                return True
    return False


def same_tree(source, target, *, exact=True):
    entries = set(os.listdir(source))
    targets = set(os.listdir(target))
    if not entries <= targets or (exact and entries != targets):
        return False
    for name in entries:
        mode = stat.S_IFMT(entry_stat(name, source).st_mode)
        if mode != stat.S_IFMT(entry_stat(name, target).st_mode):
            return False
        if mode == stat.S_IFDIR:
            with open_directory(name, source) as src, open_directory(name, target) as dest:
                if not same_tree(src, dest, exact=exact):
                    return False
        elif mode != stat.S_IFREG or not same_files(source, target, name):
            return False
    return True


def copy_contents(source, target, copy_file):
    for item in source.iterdir():
        dest = target / item.name
        mode = entry_stat(item).st_mode
        if stat.S_ISDIR(mode):
            dest.mkdir(mode=0o700)
            copy_contents(item, dest, copy_file)
        elif stat.S_ISREG(mode):
            copy_file(item, dest)
        else:
            raise ValueError(f'Unsafe tree entry: {item.name}')


# Share these checks with the self-contained bundle command.
BUNDLE_VALIDATORS = (is_partial, is_quarantine, plain_tree, case_set_digest,
                     read_receipt, receipt_case_name, matches_case, valid_shard, valid_piece, entry_stat, fd_path,
                     open_directory, is_private_upg, trusted_access_acl, trusted_directory, open_store, tree_mtime,
                     regular_fd, trusted_file_fd, read_at, same_entry, rename_new,
                     quarantine, open_quarantine_parent, piece_quarantine, claim, remove_claimed, open_lock,
                     staging_lock, record_owner,
                     has_owner, inspect_partial,
                     scan_partials, digest_map, resume_manifest, validate_resume_dir, remove_pending_receipt,
                     legacy_work_names, adopt_legacy, same_files, same_tree, copy_contents)

# Keep the sweep hooks available on frozen trees that predate the planner.
SWEEP_SITE = """\
import os
import signal
import stat
import sys
import tempfile
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path

# Keep any existing startup hook in effect for the sweep and its subprocesses.
scratch = os.environ['TMPDIR']
previous = PathFinder.find_spec(__name__, [path for path in sys.path if path != scratch])
if previous is not None and previous.loader is not None:
    original = sys.modules[__name__]
    try:
        sys.modules[__name__] = module_from_spec(previous)
        previous.loader.exec_module(sys.modules[__name__])
    finally:
        sys.modules[__name__] = original

resolve = Path.resolve
anchors = Path(os.environ['ZPDK45_A2_SWEEP_OUT']), Path(scratch)


def resolve_pinned(path, strict=False):
    # The sweep and its core qualification subprocess resolve output paths
    # before writing. Keep the process's open descriptors in those paths.
    if any(path.is_relative_to(anchor) for anchor in anchors):
        if '..' in path.parts:
            raise ValueError(f'Parent traversal in pinned sweep path: {path}')
        if strict:
            path.stat()
        return path
    return resolve(path, strict=strict)


def journal_receipts(locks, prefix, cases):
    named_temp = tempfile.NamedTemporaryFile
    replace = os.replace
    pending = {}
    receipts = None

    def receipt_temp(*args, dir=None, **kwargs):
        nonlocal receipts
        if dir is None or Path(os.fsdecode(dir)).resolve() != cases:
            return named_temp(*args, dir=dir, **kwargs)
        if receipts is None:
            receipts = os.open(cases, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(receipts)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError('Untrusted sweep cases directory')
        # Persist the journal entry before exposing the temporary name in cases.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
        try:
            temp = named_temp(*args, dir=f'/proc/self/fd/{locks}', **kwargs)
            os.fsync(temp.fileno())
            info = os.fstat(temp.fileno())
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                raise ValueError('Sweep receipt temporary file is not private')
            name = Path(temp.name).name
            journal = f'{prefix}{info.st_dev}.{info.st_ino}.{name}'
            os.link(f'/proc/self/fd/{temp.fileno()}', journal, dst_dir_fd=locks)
            os.unlink(name, dir_fd=locks)
            os.fsync(locks)
            os.link(f'/proc/self/fd/{temp.fileno()}', name, dst_dir_fd=receipts)
            temp.name = f'/proc/self/fd/{receipts}/{name}'
            pending[temp.name] = journal
            return temp
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    def receipt_replace(source, target, **kwargs):
        journal = pending.get(os.fspath(source))
        if journal is None:
            return replace(source, target, **kwargs)
        target = Path(target)
        if target.parent != cases:
            raise ValueError('Sweep receipt replacement is outside its cases directory')
        replace(source, Path(f'/proc/self/fd/{receipts}') / target.name, **kwargs)
        os.unlink(journal, dir_fd=locks)
        del pending[os.fspath(source)]

    tempfile.NamedTemporaryFile = receipt_temp
    os.replace = receipt_replace


# Qualification subprocesses keep path pinning but receive no receipt journal descriptor.
journal = os.environ.pop('ZPDK45_A2_RECEIPT_JOURNAL', None)
if journal is not None:
    descriptor, prefix = journal.split(':', 1)
    journal_receipts(int(descriptor), prefix, anchors[0] / 'cases')
Path.resolve = resolve_pinned
"""

SWEEP_ENTRY = """\
import runpy
import sys
from pathlib import Path

out = Path(sys.argv[sys.argv.index('--out') + 1])
if out.resolve(strict=True) != out:
    sys.exit('Sweep output is not descriptor-pinned')
runpy.run_module('generators.sram.timing.sweep', run_name='__main__', alter_sys=True)
"""

BUNDLE_PROGRAM = """\
import ctypes
import errno
import fcntl
from dataclasses import asdict
from functools import lru_cache, partial
import grp
import hashlib
import json
import math
import os
import pwd
import re
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

cwd = str(Path.cwd())
saved_path = list(sys.path)
sys.path.append(cwd)
try:
    from generators.sram.timing import sweep
finally:
    sys.path[:] = saved_path

# Bundle validators are inserted here.

store, master, sha, freeze, launch, rc, *shards = sys.argv[1:]
try:
    slots = int(os.environ['WQ_THREADS'])
except (KeyError, ValueError):
    slots = 0
if slots < 1:
    sys.exit('WQ_THREADS must be a positive integer')

masters = ('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4')
if master not in masters:
    sys.exit('Invalid master name')
store = Path(store)
destination = store / master.lower()
stop_event = threading.Event()
stop_signal = None
children = set()
gate = threading.Lock()


class Stopped(Exception):
    pass


def request_stop(signum, _frame):
    # The main loop sets the Event outside the handler, under the same gate
    # used to launch sweeps and commit pieces. The handler acquires no lock.
    global stop_signal
    if stop_signal is None:
        stop_signal = signum


def check_running():
    if stop_signal is not None or stop_event.is_set():
        raise Stopped


def signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        return False
    return True


def drain_group(proc):
    # Reap the sweep first, then any descendants adopted from its group.
    deadline = time.monotonic() + 5
    if not stop_event.is_set():
        signal_group(proc.pid, signal.SIGTERM)
    while signal_group(proc.pid, 0):
        if proc.poll() is not None:
            with suppress(ChildProcessError):
                while os.waitpid(-proc.pid, os.WNOHANG)[0]:
                    pass
        if time.monotonic() >= deadline:
            signal_group(proc.pid, signal.SIGKILL)
        time.sleep(0.02)
    proc.wait()


def run_sweep(source, scratch, order, shard, verify, locks, journal):
    shard_tmp = str(fd_path(scratch, os.getpid()))
    with os.fdopen(regular_fd('sitecustomize.py', scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'w') as hook:
        hook.write(sweep_site)
    env = dict(os.environ, ZPDK45_JOBS='1', OMP_NUM_THREADS='1', OMP_THREAD_LIMIT='1',
               OPENBLAS_NUM_THREADS='1', TMPDIR=shard_tmp, ZPDK45_A2_SWEEP_OUT=str(source),
               ZPDK45_A2_RECEIPT_JOURNAL=f'{locks}:{journal}')
    inherited = env.get('PYTHONPATH')
    env['PYTHONPATH'] = os.pathsep.join((shard_tmp, inherited)) if inherited else shard_tmp
    with gate:
        check_running()
        verify()
        proc = subprocess.Popen([sys.executable, '-B', '-c', sweep_entry, 'run',
                                 '--master', master, '--shard', shard, '--out', str(source),
                                 '--freeze', launch, '--rc-order', order], env=env, start_new_session=True,
                                umask=0o077, pass_fds=(locks,))
        children.add(proc)
    try:
        while not stop_event.is_set():
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
            break
    finally:
        drain_group(proc)
        with gate:
            children.remove(proc)
    check_running()
    verify()
    if proc.returncode:
        raise ValueError(f'sweep run exited with status {proc.returncode}')


def completed(pieces, shard, count, case_digest):
    return valid_piece(fd_path(pieces) / shard, master, shard, freeze, count, case_digest)


def copy_file(source, target):
    check_running()
    shutil.copy2(source, target)


def publish(source, shard, count, case_digest, pieces, locks, verify, discard_resume, private_dir):
    check_running()
    name = f'{shard}.tmp.{secrets.token_hex(12)}'
    marker = dict(master=master, shard=shard, freeze_sha256=freeze, frozen_sha=sha, case_count=count)
    with open_lock(locks, staging_lock(master, name), create=True, exclusive=True) as lock:
        os.mkdir(name, mode=0o700, dir_fd=pieces)
        with open_directory(name, pieces) as staging:
            temporary = fd_path(staging)
            try:
                trusted_directory(staging)
                info = os.fstat(staging)
                if stat.S_IMODE(info.st_mode) != 0o700:
                    raise ValueError('Staging directory is not private')
                record_owner(lock, master, shard, name, info)
                verify((staging, name, pieces))
                copy_contents(source, temporary, copy_file)
                if not valid_shard(temporary, shard, count, case_digest, pinned=True):
                    raise ValueError('Incomplete or invalid sweep receipts')
                with (temporary / '.complete').open('x', encoding='ascii') as receipt:
                    receipt.write(json.dumps(marker) + chr(10))
                verify((staging, name, pieces))
                with private_dir() as private:
                    claim(name, pieces, staging, private)
                    try:
                        with gate:
                            check_running()
                            verify((staging, 'claimed', private))
                            rename_new('claimed', shard, private, pieces)
                    except FileExistsError:
                        if completed(pieces, shard, count, case_digest):
                            return
                        raise ValueError(f'Conflicting or invalid piece: {destination / shard}')
                    finally:
                        if same_entry(staging, 'claimed', private):
                            shutil.rmtree('claimed', dir_fd=private)
                verify((staging, shard, pieces))
                if not valid_piece(temporary, master, shard, freeze, count, case_digest, pinned=True):
                    raise ValueError(f'Conflicting or invalid piece: {destination / shard}')
                discard_resume(staging)
            finally:
                if same_entry(staging, name, pieces):
                    remove_claimed(name, pieces, staging, private_dir=private_dir())


@lru_cache(maxsize=None)
def contract_for(owner):
    try:
        return sweep.resolve_member(owner)
    except (LookupError, OSError, ValueError) as error:
        raise ValueError(f'Cannot resolve frozen SRAM member {owner}: {error}') from error


@lru_cache(maxsize=None)
def inventory_for(owner):
    return sweep.inventory(contract_for(owner))


def case_names(owner, shard, *, resume=False):
    cases = inventory_for(owner).get(shard)
    if cases is None:
        label = 'Resume shard' if resume else 'Shard'
        raise ValueError(f'{label} is outside the owner inventory: {shard}')
    return {hashlib.sha256(canonical(asdict(case))).hexdigest() + '.json' for case in cases}


@contextmanager
def shard_scratch(root, shard):
    name = f'.a2-tmp-{shard}-{secrets.token_hex(12)}'
    os.mkdir(name, mode=0o700, dir_fd=root)
    created = entry_stat(name, root)
    with open_directory(name, root) as scratch:
        trusted_directory(scratch)
        info = os.fstat(scratch)
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('Sweep scratch directory is not private')
        if os.listdir(scratch):
            raise ValueError('Sweep scratch directory is not empty')
        if not os.path.samestat(created, info) or not same_entry(scratch, name, root):
            raise ValueError(f'Sweep scratch directory replaced: {name}')
        try:
            yield scratch
        finally:
            remove_claimed(name, root, scratch)


@contextmanager
def pending_receipts(locks, prefix):
    with ExitStack() as opened:
        pending = {}
        for entry in os.listdir(locks):
            if not entry.startswith(prefix):
                continue
            identity, _, name = entry[len(prefix):].rpartition('.')
            if not re.fullmatch(r'tmp[a-z0-9_]{8}', name):
                raise ValueError(f'Invalid pending receipt journal: {entry}')
            fd = regular_fd(entry, locks)
            opened.callback(os.close, fd)
            info = os.fstat(fd)
            if (identity != f'{info.st_dev}.{info.st_ino}' or name in pending
                    or info.st_uid not in (os.geteuid(), 0) or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError(f'Untrusted pending receipt journal: {entry}')
            pending[name] = fd
        yield pending
        # A signal after replacement can leave a journal link with no temporary name.
        # Drop those links as well after the whole resume validates.
        for name, fd in pending.items():
            entry = prefix + '{0.st_dev}.{0.st_ino}.'.format(os.fstat(fd)) + name
            with quarantine(locks) as private:
                try:
                    claim(entry, locks, fd, private)
                except (FileNotFoundError, ValueError) as error:
                    raise ValueError(f'Pending receipt journal replaced: {entry}') from error
                os.unlink('claimed', dir_fd=private)


def run_shard(root, pieces, resumes, locks, order, verify, shard, count, case_digest, expected):
    check_running()
    lock = f'resume--{master.lower()}--{shard}.lock'
    try:
        with open_lock(locks, lock, create=True, remove=True):
            check_running()
            verify()
            done = completed(pieces, shard, count, case_digest)
            if not done and (order is None or os.path.lexists(fd_path(pieces) / shard)):
                raise ValueError(f'Invalid or changed piece: {destination / shard}')
            exists = shard in os.listdir(resumes)
            if done and not exists:
                return
            def case_inventory(owner):
                return expected if owner == master else case_names(owner, shard, resume=True)

            private_dir = partial(piece_quarantine, root, master, locks)
            validate = partial(validate_resume_dir, shard=shard, master=master, freeze=freeze, launch=launch,
                               masters=masters, contract_for=contract_for, case_inventory=case_inventory)
            if not exists and os.environ.get('ZPDK45_A2_LEGACY_QUIESCED') == '1':
                min_age = float(os.environ.get('ZPDK45_A2_LEGACY_MIN_AGE', '300'))
                if not math.isfinite(min_age) or min_age < 0:
                    raise ValueError('Invalid legacy minimum age')
                adopt_legacy(root, resumes, validate, verify, shard, min_age, private_dir)
            with open_directory(shard, resumes, create=not done) as work:
                trusted_directory(work)

                def verify_work(*extra):
                    verify((work, shard, resumes), *extra)

                def discard_resume(target):
                    check_running()
                    verify_work((target, shard, pieces))
                    remove_claimed(shard, resumes, work)

                verify_work()
                if done:
                    verified = validate(work)
                    with open_directory(shard, pieces) as target:
                        if (verified is not None
                                and valid_piece(fd_path(target), master, shard, freeze, count, case_digest, pinned=True)
                                and same_tree(work, target, exact=False)):
                            discard_resume(target)
                    return
                journal = f'receipt--{master.lower()}--{shard}.'
                with pending_receipts(locks, journal) as pending:
                    validate(work, pending=pending, verify=verify_work)
                with shard_scratch(root, shard) as scratch:
                    run_sweep(fd_path(work, os.getpid()), scratch, order, shard, verify_work, locks, journal)
                validate(work)
                publish(fd_path(work), shard, count, case_digest, pieces, locks, verify_work,
                        discard_resume, private_dir)
    except BlockingIOError as error:
        raise ValueError(f'Resume workspace is locked: {shard}') from error


def run_pending(root, pieces, resumes, locks, order, verify, items):
    # Keep orphaned simulator descendants reapable even if their sweep exits
    # on SIGTERM while they are still running.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'Cannot adopt sweep descendants')
    errors = []
    with ThreadPoolExecutor(max_workers=min(len(items), slots)) as pool:
        futures = {pool.submit(run_shard, root, pieces, resumes, locks, order, verify, *item): item[0]
                   for item in items}
        remaining = set(futures)
        while remaining and stop_signal is None:
            _, remaining = wait(remaining, timeout=0.05)
        if stop_signal is not None:
            with gate:
                stop_event.set()
                for proc in children:
                    signal_group(proc.pid, signal.SIGTERM)
            for future in remaining:
                future.cancel()
        for future, shard in futures.items():
            if future.cancelled():
                continue
            try:
                future.result()
            except Stopped:
                pass
            except (Exception, SystemExit) as error:
                errors.append(f'{shard}: {error}')
    if errors:
        message = chr(10).join(['Failed shards:', *errors])
        if stop_signal is None:
            sys.exit(message)
        print(message, file=sys.stderr)


def bundle():
    items = [(name, int(count), digest) for name, count, digest in (item.split('=') for item in shards)]
    if (not items or not re.fullmatch('[0-9a-f]{64}', rc)
            or any(not re.fullmatch('[a-z0-9][a-z0-9_-]*', name)
                   or count < 1 or not re.fullmatch('[0-9a-f]{64}', digest) for name, count, digest in items)):
        sys.exit('Invalid shard or numbering specification')
    expected = {shard: case_names(master, shard) for shard, _, _ in items}
    for shard, count, case_digest in items:
        names = expected[shard]
        if len(names) != count or case_set_digest(names) != case_digest:
            raise ValueError(f'Shard case inventory digest mismatch: {shard}')
    ancestors = []
    with (open_store(store, create=True, entries=ancestors) as root,
          open_directory(master.lower(), root, create=True) as pieces,
          open_directory('.a2-locks', root, create=True) as locks,
          open_directory('.a2-resume', root, create=True) as resumes,
          open_directory(master.lower(), resumes, create=True) as member):
        parents = ((pieces, master.lower(), root), (locks, '.a2-locks', root),
                   (resumes, '.a2-resume', root), (member, master.lower(), resumes))
        for fd, _, _ in parents:
            trusted_directory(fd)

        def verify(*extra):
            for fd, name, parent in (*ancestors, *parents, *extra):
                if not same_entry(fd, name, parent):
                    raise ValueError(f'Directory replaced: {name}')

        verify()
        partials = scan_partials(store, master, [item[0] for item in items])
        unknown = [f'{master.lower()}/{name}' for name in partials['unknown_ownership']]
        if os.environ.get('ZPDK45_A2_LEGACY_QUIESCED') != '1':
            unknown.extend(legacy_work_names(root))
        if unknown:
            print(json.dumps(dict(unknown_ownership=unknown)), file=sys.stderr)
        order = None
        for shard, count, case_digest in items:
            if completed(pieces, shard, count, case_digest):
                continue
            if os.path.lexists(fd_path(pieces) / shard):
                sys.exit(f'Invalid existing piece: {destination / shard}')
            if order is None:
                with open_directory('.a2-rc', root) as numbering:
                    trusted_directory(numbering)
                    with os.fdopen(trusted_file_fd(rc, numbering), 'rb') as stream:
                        encoded = stream.read()
                if hashlib.sha256(encoded).hexdigest() != rc:
                    sys.exit('RC numbering digest mismatch')
                order = encoded.decode('ascii')
        run_pending(root, pieces, member, locks, order, verify,
                    [(shard, count, digest, expected[shard]) for shard, count, digest in items])


signal.signal(signal.SIGTERM, request_stop)
signal.signal(signal.SIGINT, request_stop)
try:
    bundle()
except (OSError, ValueError) as error:
    if stop_signal is None:
        sys.exit(str(error))
finally:
    if stop_signal is not None:
        sys.exit(128 + stop_signal)
"""

@dataclass(frozen=True)
class MemberPlan:
    master: str
    bundles: list
    case_counts: dict
    case_digests: dict
    inventory_sha: str
    freeze_sha: str
    launch_sha: str
    rc_order: bytes
    rc_sha: str


def expected_case_digest(cases):
    return case_set_digest(sweep.case_path(Path(), case).name for case in cases)


def pack(shards, count):
    shard_plan.integer(count, 'bundle count', 1)
    n = min(count, len(shards))
    if not n:
        return []
    weights = {name: sum(8 if case.kind in ('setup', 'hold') else 1 for case in cases)
               for name, cases in shards.items()}
    ordered = sorted(shards, key=lambda name: (-weights[name], name))
    bundles = [[] for _ in range(n)]
    loads = [0] * n
    for name in ordered:
        index = min(range(n), key=lambda i: (loads[i], len(bundles[i]), i))
        bundles[index].append(name)
        loads[index] += weights[name]
    assigned = [name for bundle in bundles for name in bundle]
    if not all(bundles) or len(assigned) != len(shards) or set(assigned) != shards.keys():
        raise AssertionError('Bundles do not partition the sweep inventory')
    return bundles


def read_member_plan(master, freeze_path, rc_path, count):
    contract = CONTRACTS[master]
    shards = INVENTORIES[master]
    raw_freeze = freeze_path.read_bytes()
    frozen = shard_plan.parse_json(raw_freeze)
    expected = sweep.freeze(contract, {}, shards)
    shard_plan.fields(frozen, set(expected), 'freeze manifest')
    if frozen['contract'] != expected['contract'] or frozen['inventory'] != expected['inventory']:
        raise shard_plan.Refusal(f'{master}: freeze manifest differs from the sweep inventory')
    inputs = frozen['inputs']
    if not isinstance(inputs, dict) or not inputs:
        raise shard_plan.Refusal(f'{master}: freeze inputs must be a non-empty object')
    rc = shard_plan.parse_json(rc_path.read_bytes())
    shard_plan.fields(rc, {'nominal_sha256', 'nodes'}, 'RC numbering')
    shard_plan.matches(rc['nominal_sha256'], shard_plan.DIGEST, 'nominal_sha256')
    if not isinstance(rc['nodes'], dict):
        raise shard_plan.Refusal('RC numbering nodes must be an object')
    numbering = sweep.canonical(rc)
    if not all(isinstance(row, dict) and row.get('numbering') == sweep.digest(numbering)
               for row in map(inputs.get, sweep.CORNERS_ORDER)):
        raise shard_plan.Refusal(f'{master}: RC numbering digest differs from the freeze inputs')
    order = base64.b64encode(zlib.compress(numbering, 9))
    return MemberPlan(master=master, bundles=pack(shards, count),
                      case_counts={name: len(cases) for name, cases in shards.items()},
                      case_digests={name: expected_case_digest(cases) for name, cases in shards.items()},
                      inventory_sha=sweep.digest(sweep.canonical(expected)),
                      freeze_sha=shard_plan.sha256(raw_freeze), launch_sha=sweep.digest(sweep.canonical(frozen)),
                      rc_order=order, rc_sha=shard_plan.sha256(order))


def runner_from_source(source, json_helpers):
    # Rebuild the byte-pinned runner from literals and function definitions only.
    nodes = ast.parse(source).body
    values = {node.targets[0].id: node.value for node in nodes if isinstance(node, ast.Assign)
              and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}
    functions = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
    lines = source.splitlines(keepends=True)

    def literal(name):
        value = values.get(name)
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            raise ValueError(f'Expected runner literal: {name}')
        return value.value

    validators = values.get('BUNDLE_VALIDATORS')
    if not isinstance(validators, ast.Tuple):
        raise ValueError('Expected runner validator tuple')
    header, marker, body = literal('BUNDLE_PROGRAM').partition('# Bundle validators are inserted here.\n')
    if not marker:
        raise ValueError('Missing runner validator insertion point')
    parts = [header, 'Refusal = ValueError\n', json_helpers,
             f'sweep_site = {literal("SWEEP_SITE")!r}\n', f'sweep_entry = {literal("SWEEP_ENTRY")!r}\n']
    for name in validators.elts:
        if not isinstance(name, ast.Name) or name.id not in functions:
            raise ValueError('Expected runner validator function')
        function = functions[name.id]
        start = min([function.lineno, *(node.lineno for node in function.decorator_list)])
        parts.append(''.join(lines[start - 1:function.end_lineno]))
    parts.append(body)
    return '\n'.join(parts).encode('ascii')


BUNDLE_JSON_HELPERS = '\n'.join(map(getsource, (canonical, unique_object, finite_float)))
BUNDLE_BYTES = runner_from_source(Path(__file__).read_text(encoding='utf-8'), BUNDLE_JSON_HELPERS)
BUNDLE_SHA = hashlib.sha256(BUNDLE_BYTES).hexdigest()


def compressed_payload(data):
    return base64.b64encode(zlib.compress(data, 9)).decode('ascii')


BOOTSTRAP_SOURCE = '''\
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import ast, base64, errno, grp, hashlib, os, pwd, stat, struct, sys, zlib
from pathlib import Path
''' + '\n'.join(map(getsource, (entry_stat, open_directory, is_private_upg, trusted_access_acl, trusted_directory,
                                 open_store, regular_fd, trusted_file_fd, runner_from_source))) + f'''
BUNDLE_SHA = {BUNDLE_SHA!r}
embedded = sys.argv.pop(1)

def resolve_runner():
    staged_mismatch = False
    try:
        with open_directory('tools') as tools:
            trusted_directory(tools, ancestor=True)
            with os.fdopen(trusted_file_fd('sram_a2_plan.py', tools), encoding='utf-8') as stream:
                source = stream.read()
        code = runner_from_source(source, {BUNDLE_JSON_HELPERS!r})
        if hashlib.sha256(code).hexdigest() == BUNDLE_SHA:
            return code
        staged_mismatch = True
    except FileNotFoundError:
        pass
    except (SyntaxError, ValueError, RecursionError):
        staged_mismatch = True
    if embedded:
        try:
            code = zlib.decompress(base64.b64decode(embedded, validate=True))
        except (ValueError, zlib.error) as error:
            raise ValueError('Invalid embedded A2 runner') from error
    else:
        try:
            with open_store(Path(sys.argv[1])) as root, open_directory({RUNNER_DIRECTORY!r}, root) as runner:
                trusted_directory(runner)
                with os.fdopen(trusted_file_fd(BUNDLE_SHA, runner), 'rb') as stream:
                    code = stream.read({len(BUNDLE_BYTES) + 1})
        except FileNotFoundError:
            detail = 'Staged A2 runner digest mismatch. ' if staged_mismatch else ''
            raise ValueError(detail + f'Missing A2 runner {{BUNDLE_SHA}}. '
                             'Sync .a2-runner/ with export-inputs or compile with --embed-runner.')
    if hashlib.sha256(code).hexdigest() != BUNDLE_SHA:
        raise ValueError(f'A2 runner digest mismatch: {{BUNDLE_SHA}}')
    return code

try:
    code = resolve_runner()
except (OSError, ValueError) as error:
    sys.exit(str(error))
exec(code)
'''
BUNDLE_BOOTSTRAP = ('import base64,zlib;exec(zlib.decompress(base64.b64decode('
                    + repr(compressed_payload(BOOTSTRAP_SOURCE.encode('ascii'))) + ')))')


def bundle_command(store, member, sha, cases, *, legacy_quiesced=False, min_age=300, embedded=''):
    python_args = [embedded, str(store), member.master, sha, member.freeze_sha, member.launch_sha, member.rc_sha]
    python_args.extend(f'{name}={count}={member.case_digests[name]}' for name, count in cases.items())
    legacy_env = (f'export ZPDK45_A2_LEGACY_QUIESCED=1 ZPDK45_A2_LEGACY_MIN_AGE={min_age}; '
                  if legacy_quiesced else '')
    return (': "${WQ_THREADS:?WQ_THREADS is required}"; '
            'export PYTHONDONTWRITEBYTECODE=1 ZPDK45_JOBS=1; '
            + legacy_env + '"${TOOLS_PREFIX:+$TOOLS_PREFIX/bin/}python3.12" -I -B -c '
            + shlex.quote(BUNDLE_BOOTSTRAP) + ' ' + shlex.join(python_args))


def bundle_inputs(rc_sha):
    return {f'{RUNNER_DIRECTORY}/{BUNDLE_SHA}': BUNDLE_SHA, f'{RC_DIRECTORY}/{rc_sha}': rc_sha}


def make_plan(args, members, store):
    bundles = []
    embedded = compressed_payload(BUNDLE_BYTES) if args.embed_runner else ''
    for slug, member in members:
        for index, bundle in enumerate(member.bundles, 1):
            name = f'a2-{slug}-{index:03d}'
            cases = {shard: member.case_counts[shard] for shard in bundle}
            bundles.append(dict(
                shard=name, name=name, purpose=f'Characterize {member.master} timing bundle {index}',
                cmd=bundle_command(store, member, args.frozen_sha, cases, legacy_quiesced=args.legacy_quiesced,
                                   min_age=args.min_age_seconds, embedded=embedded),
                threads=min(len(bundle), args.threads), mem_gb=min(max(2, len(bundle) * 2), args.mem_gb),
                hours=args.hours, priority=args.priority,
                host='any', export_mode='public-export', required_paths=INPUT_PATHS,
                parameters=dict(master=member.master, cases=cases, freeze_sha256=member.freeze_sha,
                                launch_sha256=member.launch_sha, rc_order_sha256=member.rc_sha,
                                bundle_inputs=bundle_inputs(member.rc_sha))))
    return dict(schema_version=1, frozen_sha=args.frozen_sha, stage='sram-a2',
                approval=shard_plan.parse_json(args.approval_json.read_bytes()),
                input_paths=INPUT_PATHS, shards=bundles)


def write_bytes(path, data):
    with shard_plan.atomic_file(path) as stream:
        stream.write(data)


def write_bundle_inputs(store, members):
    # Each job binds these shared files by digest, keeping the commands small.
    inputs = {
        RUNNER_DIRECTORY: {BUNDLE_SHA: BUNDLE_BYTES},
        RC_DIRECTORY: {member.rc_sha: member.rc_order for member in members},
    }
    with open_store(store, create=True) as root:
        for name, files in inputs.items():
            with open_directory(name, root, create=True) as directory:
                trusted_directory(directory)
                for digest, data in files.items():
                    try:
                        os.close(trusted_file_fd(digest, directory))
                    except FileNotFoundError:
                        pass
                    with shard_plan.atomic_file(fd_path(directory) / digest) as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(data)


def export_inputs(args):
    # A store can retain numbering files from earlier plans. Select exactly
    # the referenced files when a plan is supplied.
    with (open_store(args.piece_store.expanduser()) as root,
          open_directory(RUNNER_DIRECTORY, root) as runner,
          open_directory(RC_DIRECTORY, root) as numbering):
        trusted_directory(runner)
        trusted_directory(numbering)
        if args.plan is None:
            digests = set(os.listdir(numbering))
        else:
            plan = shard_plan.load_plan(args.plan)
            if plan['stage'] != 'sram-a2':
                raise shard_plan.Refusal('expected an sram-a2 plan for --plan')
            digests = set()
            for shard in plan['shards']:
                parameters = shard.get('parameters', {}) if isinstance(shard, dict) else {}
                digest = parameters.get('rc_order_sha256') if isinstance(parameters, dict) else None
                shard_plan.matches(digest, shard_plan.DIGEST, 'RC numbering digest')
                if parameters.get('bundle_inputs') != bundle_inputs(digest):
                    raise shard_plan.Refusal('plan has an invalid bundle_inputs manifest for this runner')
                digests.add(digest)
        if not 1 <= len(digests) <= len(MASTERS):
            raise shard_plan.Refusal('expected one or two RC numbering files, select the active plan with --plan')
        files = [(RUNNER_DIRECTORY, runner, BUNDLE_SHA)]
        files.extend((RC_DIRECTORY, numbering, digest) for digest in sorted(digests))
        inputs = {}
        for name, directory, digest in files:
            shard_plan.matches(digest, shard_plan.DIGEST, 'bundle input digest')
            with os.fdopen(trusted_file_fd(digest, directory), 'rb') as stream:
                data = stream.read()
            if shard_plan.sha256(data) != digest:
                raise shard_plan.Refusal(f'Bundle input digest mismatch: {name}/{digest}')
            inputs[f'{name}/{digest}'] = data
    with shard_plan.atomic_file(args.out) as stream:
        with gzip.GzipFile(filename='', mode='wb', fileobj=stream, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w|') as archive:
                for path, data in sorted(inputs.items()):
                    info = tarfile.TarInfo(path)
                    info.mode = 0o600
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
    return 0


def check_frozen_sweep(snapshot, root, members):
    snapshot.regular(SWEEP_PATH)
    root.mkdir(mode=0o700)
    shard_plan.extract_archive(snapshot, root)
    expected = {member.master: (next(iter(member.case_counts)), member.inventory_sha) for _, member in members}
    try:
        probe = subprocess.run([sys.executable, '-I', '-B', '-c', FROZEN_PROBE], cwd=root,
                               input=json.dumps(expected), capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise shard_plan.Refusal('frozen sweep compatibility check timed out') from exc
    if probe.returncode:
        details = probe.stderr.strip().splitlines() or [f'exited with {probe.returncode}']
        raise shard_plan.Refusal(f'incompatible frozen sweep (run --master --shard --out --freeze --rc-order): '
                                 f'{details[-1]}')


def plan(args):
    selected = [(slug, master) for slug, master in MASTERS.items() if args.master in (None, master)]
    members = []
    for slug, master in selected:
        freeze_path = getattr(args, f'freeze_{slug}')
        rc_path = getattr(args, f'rc_{slug}')
        if freeze_path is None or rc_path is None:
            raise shard_plan.Refusal(f'{master} requires --freeze-{slug} and --rc-{slug}')
        members.append((slug, read_member_plan(master, freeze_path, rc_path, getattr(args, f'bundles_{slug}'))))
    store = args.piece_store.expanduser().absolute()
    plan_data = shard_plan.canonical(make_plan(args, members, store)) + b'\n'
    if args.embed_runner and len(plan_data) > shard_plan.PLAN_LIMIT:
        raise shard_plan.Refusal('--embed-runner plan exceeds 1 MiB, use fewer bundles or export-inputs')
    with tempfile.TemporaryDirectory(prefix='sram-a2-plan-') as temporary:
        root = Path(temporary)
        candidate = root / 'plan.json'
        candidate.write_bytes(plan_data)
        repo = shard_plan.Repository(str(args.repo), root / 'git')
        rows, _ = shard_plan.compile_rows(SimpleNamespace(plan=candidate, work_root=args.work_root,
                                                         overlay_dir=None), repo)
        check_frozen_sweep(repo.snapshot(args.frozen_sha), root / 'frozen-tree', members)
        jsonl = b''.join(shard_plan.canonical(row) + b'\n' for row in rows)
        for _ in shard_plan.verified_rows(jsonl, repo):
            pass
    if not args.dry_run:
        if args.out_plan.resolve() == args.out_jsonl.resolve():
            raise shard_plan.Refusal('--out-plan and --out-jsonl must be different files')
        write_bundle_inputs(store, [member for _, member in members])
        write_bytes(args.out_plan, plan_data)
        write_bytes(args.out_jsonl, jsonl)
    print(f'{len(rows)} bundles verified')
    return 0


def _inspect_piece(source, master, freeze_sha, name, cases):
    return valid_piece(source / name, master, name, freeze_sha, len(cases), expected_case_digest(cases))


def inspect_pieces(source, master, shards, freeze_sha, *, jobs=None):
    if source.is_symlink() or (source.exists() and not source.is_dir()):
        return sorted(shards), [source.name]
    entries = {item.name: item for item in source.iterdir()} if source.exists() else {}
    missing = sorted(shards.keys() - entries.keys())

    present = sorted(shards.keys() & entries.keys())
    verified = ordered_shard_results(_inspect_piece, ((name, shards[name]) for name in present), jobs,
                                     shared_args=(source, master, freeze_sha))
    invalid = [name for name, valid in zip(present, verified, strict=True) if not valid]
    invalid.extend(name for name in entries.keys() - shards.keys()
                   if entries[name].is_dir() or entries[name].is_symlink() or is_partial(name) or is_quarantine(name))
    return missing, sorted(invalid)


def link_or_copy(source, target, *, require_same_fs=False):
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        if require_same_fs:
            raise shard_plan.Refusal('Piece store and collection must share a filesystem (--require-same-fs)') from exc
        shutil.copy2(source, target)


def stage_pieces(source, out, shards, *, require_same_fs=False):
    """Stage complete shards before promotion, optionally refusing cross-mount copies."""
    if require_same_fs and source.stat().st_dev != out.stat().st_dev:
        raise shard_plan.Refusal('Piece store and collection must share a filesystem (--require-same-fs)')
    copy_file = partial(link_or_copy, require_same_fs=require_same_fs)
    with tempfile.TemporaryDirectory(prefix='.a2-stage-', dir=out) as temporary:
        staging = Path(temporary)
        for name in shards:
            src, dest = source / name, out / name
            if os.path.lexists(dest):
                with open_directory(src) as original, open_directory(dest) as existing:
                    if not same_tree(original, existing):
                        raise shard_plan.Refusal(f'Existing staged shard differs from the piece store: {name}')
            else:
                target = staging / name
                target.mkdir(mode=0o700)
                copy_contents(src, target, copy_file)
        for directory in sorted(staging.iterdir()):
            os.replace(directory, out / directory.name)


def make_output_directory(directory):
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        make_output_directory(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)


def reduce(args):
    requested_store = args.piece_store.expanduser()
    store, out = requested_store.resolve(), args.out.expanduser().resolve()
    if out.is_relative_to(store) or store.is_relative_to(out):
        raise shard_plan.Refusal('--out and --piece-store must be separate directories')
    source = store / args.master.lower()
    make_output_directory(out)
    report = out / 'reduce-status.json'
    with shard_plan.output_lock(out):
        status = dict(complete=False, status='in_progress')
        write_bytes(report, shard_plan.canonical(status) + b'\n')
        try:
            contract = sweep.resolve_member(args.master)
            shards = sweep.inventory(contract)
            expected_cases = sum(map(len, shards.values()))
            freeze_sha = shard_plan.sha256(args.freeze.read_bytes())
            if args.prune_orphans:
                status['prune_orphans'] = scan_partials(requested_store, args.master, shards,
                                                       min_age=args.min_age_seconds,
                                                       legacy_quiesced=args.legacy_quiesced, include_quarantine=True)
            jobs = getattr(args, 'jobs', None)
            missing, invalid = inspect_pieces(source, args.master, shards, freeze_sha, jobs=jobs)
            status.update(present_count=len(shards) - len(missing), expected_count=len(shards),
                          missing_shards=missing, invalid_shards=invalid)
            if any(is_partial(name) or is_quarantine(name) for name in invalid):
                partials = scan_partials(requested_store, args.master, shards, dry_run=True,
                                         min_age=args.min_age_seconds, legacy_quiesced=args.legacy_quiesced)
                status.update(orphaned_partials=partials['pruned'], active_partials=partials['skipped_active'],
                              unknown_ownership=sorted(partials['unknown_ownership']
                                                       + partials['skipped_recent_legacy']))
            if not missing and not invalid:
                if args.verify_only:
                    status.update(complete=True, completed_cases=expected_cases, expected_cases=expected_cases,
                                  collection_json_sha256=None)
                else:
                    stage_pieces(source, out, shards, require_same_fs=getattr(args, 'require_same_fs', False))
                    args.out = out
                    budget = collection_jobs.set(jobs)
                    try:
                        collection = sweep.collect_member(args, contract, shards)
                    finally:
                        collection_jobs.reset(budget)
                    status.update(complete=collection['complete'] is True,
                                  completed_cases=collection['completed_cases'],
                                  expected_cases=collection['expected_cases'],
                                  collection_json_sha256=shard_plan.sha256((out / 'collection.json').read_bytes()))
        except Exception as exc:
            status.update(complete=False, error=f'{type(exc).__name__}: {exc}')
            print(f"reduce: {status['error']}", file=sys.stderr)
        finally:
            status['status'] = 'complete' if status['complete'] else 'failed'
            write_bytes(report, shard_plan.canonical(status) + b'\n')
    return 0 if status['complete'] else 2


def prune(args):
    shards = sweep.inventory(sweep.resolve_member(args.master))
    summary = scan_partials(args.piece_store.expanduser(), args.master, shards,
                            min_age=args.min_age_seconds, dry_run=args.dry_run, legacy_quiesced=args.legacy_quiesced,
                            include_quarantine=True)
    print(json.dumps(summary, sort_keys=True))
    return 0


def min_age_seconds(text):
    try:
        seconds = float(text)
    except ValueError:
        seconds = -1
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError('expected non-negative, finite seconds')
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    planning = commands.add_parser('plan', allow_abbrev=False, help='compile and verify timing bundles')
    planning.add_argument('--repo', type=Path, required=True)
    planning.add_argument('--frozen-sha', required=True)
    planning.add_argument('--approval-json', type=Path, required=True)
    planning.add_argument('--master', choices=tuple(MASTERS.values()))
    for slug, count in zip(MASTERS, (43, 47), strict=True):
        planning.add_argument(f'--freeze-{slug}', type=Path)
        planning.add_argument(f'--rc-{slug}', type=Path)
        planning.add_argument(f'--bundles-{slug}', type=int, default=count)
    planning.add_argument('--piece-store', type=Path, required=True)
    planning.add_argument('--work-root', required=True)
    planning.add_argument('--out-plan', type=Path, required=True)
    planning.add_argument('--out-jsonl', type=Path, required=True)
    planning.add_argument('--threads', type=int, default=6)
    planning.add_argument('--mem-gb', type=int, default=10)
    planning.add_argument('--hours', type=int, default=8)
    planning.add_argument('--priority', type=int, default=2)
    planning.add_argument('--embed-runner', action='store_true', help='embed the verified runner in each command')
    planning.add_argument('--dry-run', action='store_true')
    planning.add_argument('--legacy-quiesced', action='store_true', help='assert that legacy processes have stopped')
    planning.add_argument('--min-age-seconds', type=min_age_seconds, default=300)

    exporting = commands.add_parser('export-inputs', allow_abbrev=False, help='archive the shared bundle inputs')
    exporting.add_argument('--piece-store', type=Path, required=True)
    exporting.add_argument('--out', type=Path, required=True)
    exporting.add_argument('--plan', type=Path, help='select inputs for one plan from a reused piece store')

    reducing = commands.add_parser('reduce', allow_abbrev=False, help='validate and collect completed pieces')
    reducing.add_argument('--master', choices=tuple(MASTERS.values()), required=True)
    reducing.add_argument('--piece-store', type=Path, required=True)
    reducing.add_argument('--freeze', type=Path, required=True)
    reducing.add_argument('--out', type=Path, required=True)
    reducing.add_argument('--core', type=Path)
    reducing.add_argument('--qualification', type=Path)
    reducing.add_argument('--jobs', type=int, help='shard verification jobs (defaults to ZPDK45_JOBS)')
    reducing.add_argument('--require-same-fs', action='store_true', help='refuse cross-filesystem shard copies')
    reducing.add_argument('--verify-only', action='store_true', help='verify the piece store without collecting')
    reducing.add_argument('--prune-orphans', action='store_true', help='remove verified orphaned staging directories')
    reducing.add_argument('--min-age-seconds', type=min_age_seconds, default=300)
    reducing.add_argument('--legacy-quiesced', action='store_true', help='assert that legacy processes have stopped')

    pruning = commands.add_parser('prune-orphans', allow_abbrev=False, help='remove orphaned staging directories')
    pruning.add_argument('--master', choices=tuple(MASTERS.values()), required=True)
    pruning.add_argument('--piece-store', type=Path, required=True)
    pruning.add_argument('--min-age-seconds', type=min_age_seconds, default=300)
    pruning.add_argument('--legacy-quiesced', action='store_true', help='assert that legacy processes have stopped')
    pruning.add_argument('--dry-run', action='store_true', help='report candidates without removing them')
    args = parser.parse_args(argv)
    actions = {'plan': plan, 'export-inputs': export_inputs, 'reduce': reduce, 'prune-orphans': prune}
    try:
        return actions[args.command](args)
    except (ValueError, OSError, RuntimeError, tarfile.TarError) as exc:
        print(f'{args.command}: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
