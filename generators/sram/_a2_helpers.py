# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Piece checks and collection staging shared by the SRAM A2 tools."""
import argparse
import ctypes
import errno
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import struct
import sys
import tempfile
import time
from checks.sram.timing.samples import collection_jobs, ordered_shard_results
from contextlib import ExitStack, contextmanager
from functools import lru_cache, partial
from generators.sram.timing import sweep
from pathlib import Path
from tools import shard_plan
from tools.shard_plan import canonical, finite_float, unique_object


MASTERS = {'8x2': 'ZPDK45_SRAM_8X2', '8x4': 'ZPDK45_SRAM_8X4'}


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
        # Collapse '.' and '..' lexically (never resolve(): every component must still be opened with O_NOFOLLOW).
        parts = Path(os.path.normpath(store.absolute())).parts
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


def expected_case_digest(cases):
    return case_set_digest(sweep.case_path(Path(), case).name for case in cases)


def write_bytes(path, data):
    with shard_plan.atomic_file(path) as stream:
        stream.write(data)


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
    # One lexically normalised store identity (same rule as open_store) serves the overlap check, inventory,
    # staging and both partial scans; resolve() could select a different directory across '..' after a symlink.
    store = Path(os.path.normpath(args.piece_store.expanduser().absolute()))
    out = args.out.expanduser().resolve()
    if any(out.is_relative_to(root) or root.is_relative_to(out) for root in (store, store.resolve())):
        raise shard_plan.Refusal('--out and --piece-store must be separate directories')
    source = store / args.master.lower()
    make_output_directory(out)
    report = out / ('reduce-verify-status.json' if args.verify_only else 'reduce-status.json')
    with shard_plan.output_lock(out):
        status = dict(complete=False, status='in_progress')
        write_bytes(report, shard_plan.canonical(status) + b'\n')
        try:
            contract = sweep.resolve_member(args.master)
            shards = sweep.inventory(contract)
            expected_cases = sum(map(len, shards.values()))
            freeze_sha = shard_plan.sha256(args.freeze.read_bytes())
            if args.prune_orphans:
                status['prune_orphans'] = scan_partials(store, args.master, shards,
                                                       min_age=args.min_age_seconds,
                                                       legacy_quiesced=args.legacy_quiesced, include_quarantine=True)
            jobs = getattr(args, 'jobs', None)
            missing, invalid = inspect_pieces(source, args.master, shards, freeze_sha, jobs=jobs)
            status.update(present_count=len(shards) - len(missing), expected_count=len(shards),
                          missing_shards=missing, invalid_shards=invalid)
            if any(is_partial(name) or is_quarantine(name) for name in invalid):
                partials = scan_partials(store, args.master, shards, dry_run=True,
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


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    reducing = commands.add_parser('reduce', allow_abbrev=False)
    reducing.add_argument('--master', choices=tuple(MASTERS.values()), required=True)
    for option in ('piece-store', 'freeze', 'out'):
        reducing.add_argument(f'--{option}', type=Path, required=True)
    for option in ('core', 'qualification'):
        reducing.add_argument(f'--{option}', type=Path)
    reducing.add_argument('--jobs', type=int)
    for flag in ('verify-only', 'require-same-fs'):
        reducing.add_argument(f'--{flag}', action='store_true')
    reducing.set_defaults(prune_orphans=False, min_age_seconds=300, legacy_quiesced=False)
    args = parser.parse_args(argv)
    try:
        return reduce(args)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f'{args.command}: {exc}', file=sys.stderr)
        return 2
