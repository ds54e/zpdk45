#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check code budgets, the capability registry, receipts and reproduction bundles.

Exit codes: 0 passed, 1 refused, 2 invalid arguments or receipt, 3 unreadable input.
A receipt or bundle path that contains ".." or passes through a link is unreadable.
"""
import sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager
import errno
import math
import os
import signal
import stat
import subprocess
import tempfile

from checks.evidence_schema import validate_receipt
from tools import code_budget_gate
from tools.strict_io import _open_directory, canonical_json, parse_strict_json

ROOT = Path(__file__).resolve().parents[1]
PASSED, REFUSED, INVALID, UNREADABLE = range(4)
BUNDLE_BYTE_LIMIT = 51_200
BUNDLE_SECONDS = 600


@contextmanager
def _directory(path, supplied):
    """Open a directory one component at a time, following no link."""
    if '..' in supplied.parts:
        raise OSError(f'Path must not contain "..": {supplied}')
    with _open_directory(path.absolute()) as directory:
        yield directory


def _read(path):
    # O_NONBLOCK keeps a named pipe from stalling the command before it is refused.
    with _directory(path.parent, path) as directory:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError(f'Not a regular file: {path}')
            return stream.read()


def budget(args):
    argv = ['--enforce'] if args.enforce else ['--report']
    if args.stage is not None:
        argv += ['--stage', args.stage]
    try:
        return code_budget_gate.main(argv)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return UNREADABLE


def capabilities(args):
    try:
        raw = _read(ROOT / code_budget_gate.CAPABILITIES)
        if args.check:
            _read(ROOT / code_budget_gate.LIMITS_DOC)
            report = code_budget_gate.limit_report(ROOT)
        else:
            report = parse_strict_json(raw, code_budget_gate.CAPABILITIES)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return UNREADABLE
    sys.stdout.write(canonical_json(report).decode('utf-8'))
    return REFUSED if args.check and any(report.values()) else PASSED


def check_receipt(args):
    try:
        raw = _read(args.path)
        registry = parse_strict_json(_read(ROOT / code_budget_gate.CAPABILITIES), 'capability registry')
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return UNREADABLE
    try:
        record = validate_receipt(parse_strict_json(raw, 'receipt'), registry)
    except ValueError as error:
        print(f'Receipt refused: {error}', file=sys.stderr)
        return INVALID
    print(f'Receipt is valid: {record["verdict"]}')
    return PASSED


def _snapshot(source, target):
    """Copy the opened bundle into an empty directory and return the number of bytes copied.

    Every entry is judged by its open descriptor, so later changes to the bundle have no effect.
    The target is never copied into itself, even when it lies inside the bundle.
    """
    total = 0
    own = os.stat(target)

    def copy(directory, destination):
        nonlocal total
        for name in sorted(os.listdir(directory)):
            refusal = ValueError(f'Bundle entry is neither a file nor a directory: {name}')
            try:
                # O_NONBLOCK keeps a named pipe from stalling the open.
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except OSError as error:
                # A link gives ELOOP and a socket gives ENXIO.
                if error.errno in (errno.ELOOP, errno.ENXIO):
                    raise refusal from error
                raise
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == (own.st_dev, own.st_ino):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    (destination / name).mkdir(mode=0o700)
                    copy(fd, destination / name)
                elif stat.S_ISREG(info.st_mode):
                    mode = 0o700 if info.st_mode & 0o111 else 0o600
                    created = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
                    with os.fdopen(created, 'wb') as output:
                        # Count the bytes read, not the size reported before reading.
                        while chunk := os.read(fd, BUNDLE_BYTE_LIMIT - total):
                            total += len(chunk)
                            if total >= BUNDLE_BYTE_LIMIT:
                                raise ValueError(f'Bundle holds at least {total} bytes; '
                                                 f'it must be smaller than {BUNDLE_BYTE_LIMIT}')
                            output.write(chunk)
                else:
                    raise refusal
            finally:
                os.close(fd)

    copy(source, target)
    return total


def _scratch_parent(directory, supplied):
    """Return a directory for the snapshot that is neither the opened bundle nor inside it."""
    bundle = os.fstat(directory)
    beside = Path(os.path.realpath(supplied)).parent
    for candidate in (Path(tempfile.gettempdir()), Path('/tmp'), Path('/var/tmp'), beside):
        try:
            path = candidate.resolve(strict=True)
            if not os.access(path, os.W_OK | os.X_OK):
                continue
            # The temporary directory can be the bundle, a folder in it, or a link into it.
            if not any((info.st_dev, info.st_ino) == (bundle.st_dev, bundle.st_ino)
                       for info in map(os.stat, (path, *path.parents))):
                return str(path)
        except OSError:
            continue
    raise OSError('No temporary directory outside the bundle is available')


def verify_bundle(args):
    scratch = None
    try:
        with _directory(args.bundle_dir, args.bundle_dir) as directory:
            _require_verifier(os.stat('verify.py', dir_fd=directory, follow_symlinks=False), args)
            parent = _scratch_parent(directory, args.bundle_dir)
            scratch = tempfile.TemporaryDirectory(prefix='zpdk45-bundle-', dir=parent)
            snapshot = Path(scratch.name)
            snapshot.chmod(0o700)
            size = _snapshot(directory, snapshot)
        _require_verifier((snapshot / 'verify.py').lstat(), args)
        return _verify(args, snapshot, size, parent)
    except (ValueError, RecursionError) as error:
        print(error, file=sys.stderr)
        return REFUSED
    except OSError as error:
        print(error, file=sys.stderr)
        return UNREADABLE
    finally:
        if scratch:
            scratch.cleanup()


def _require_verifier(info, args):
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f'Expected a directory containing verify.py: {args.bundle_dir}')


def _verify(args, snapshot, size, parent):
    """Run the verifier of the private copy, never of the supplied directory."""
    env = {name: os.environ[name] for name in ('PATH', 'TMPDIR') if name in os.environ}
    if 'TMPDIR' in env and Path(env['TMPDIR']).resolve() != Path(parent):
        # The verifier must not write its temporary files into the bundle either.
        env['TMPDIR'] = parent
    env.update(PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1', LC_ALL='C.UTF-8')
    sys.stdout.flush()
    try:
        with subprocess.Popen([sys.executable, '-s', '-B', 'verify.py'], env=env, cwd=snapshot,
                              stdin=subprocess.DEVNULL, start_new_session=True) as process:
            try:
                status = process.wait(timeout=args.timeout)
            finally:
                # Stop the verifier and anything it left running.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    except subprocess.TimeoutExpired:
        print(f'verify.py exceeded {args.timeout} seconds', file=sys.stderr)
        return REFUSED
    except (OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return UNREADABLE
    if status:
        print(f'verify.py refused the bundle with status {status}', file=sys.stderr)
        return REFUSED
    print(f'Bundle verified: {size} bytes')
    return PASSED


def _seconds(text):
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError('expected a positive number of seconds')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('budget', help='report or enforce the source line budgets')
    command.add_argument('--enforce', action='store_true')
    command.add_argument('--stage', choices=('stage0', 'v40', 'v50'))
    command.set_defaults(run=budget)
    command = commands.add_parser('capabilities', help='print the capability registry or check its limit links')
    command.add_argument('--check', action='store_true')
    command.set_defaults(run=capabilities)
    command = commands.add_parser('validate-receipt', help='check a receipt JSON file')
    command.add_argument('path', type=Path)
    command.set_defaults(run=check_receipt)
    command = commands.add_parser('verify-bundle', help="run a bundle's verify.py; use only bundles you trust")
    command.add_argument('bundle_dir', type=Path)
    command.add_argument('--timeout', type=_seconds, default=BUNDLE_SECONDS, help='seconds (default %(default)s)')
    command.set_defaults(run=verify_bundle)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == '__main__':
    raise SystemExit(main())
