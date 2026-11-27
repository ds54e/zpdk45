# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the pinned LibreLane environment from offline wheels."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import venv

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from env.lock import LIBRELANE_SOURCE, LIBRELANE_WHEEL_DIR
from generators.klayout.manifest import executable

ROOT = Path(__file__).resolve().parents[3]
LIBRELANE_VERSION = '3.0.17'
SOURCE = ROOT/LIBRELANE_SOURCE


def wheel_directory():
    override = os.environ.get('ZPDK45_LIBRELANE_WHEELS')
    if override:
        return Path(override).absolute()
    return Path(executable('openroad')).parents[1]/LIBRELANE_WHEEL_DIR


def verified_wheels(cache):
    packages = json.loads(SOURCE.read_text())['packages']
    paths = [cache/package['filename'] for package in packages]
    found = sum(path.is_file() for path in paths)
    if found != len(paths):
        raise FileNotFoundError(
            f'Incomplete LibreLane wheel directory {cache} (found {found} of {len(paths)} pinned wheels). '
            'Run `make tools`, use the wheels-only update in `env/README.md`, or rebuild with `make image`.')
    wheels = []
    for package, wheel in zip(packages, paths):
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != package['sha256']:
            raise ValueError(f'LibreLane wheel hash mismatch: {wheel.name}')
        wheels.append(str(wheel.resolve()))
    return wheels


@contextmanager
def _open_directory(path, flags=0, *, dir_fd=None):
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | flags, dir_fd=dir_fd)
    try:
        yield fd
    except BaseException as error:
        try:
            os.close(fd)
        except BaseException as close_error:
            error.add_note(f'Could not close directory descriptor ({path}): {close_error!r}')
        raise
    else:
        os.close(fd)


def _matches_claim(parent_fd, name, claimed):
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(current.st_mode) and os.path.samestat(claimed, current)


def install(destination, cache=None):
    wheels = verified_wheels(wheel_directory() if cache is None else cache)
    destination.parent.mkdir(parents=True, exist_ok=True)
    name = destination.name or '.'
    with _open_directory(destination.parent) as parent_fd, ExitStack() as stack:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            raise ValueError('Use a fresh directory for the LibreLane environment') from None

        claimed = None
        builder_started = False
        try:
            # Record the identity before opening so cleanup can handle an open failure.
            claimed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            # Keep the inode allocated through cleanup.
            claimed_fd = stack.enter_context(_open_directory(name, os.O_NOFOLLOW, dir_fd=parent_fd))
            if not os.path.samestat(claimed, os.fstat(claimed_fd)):
                raise RuntimeError(f'LibreLane environment destination changed ({destination})')
            builder = venv.EnvBuilder(with_pip=True)
            builder_started = True
            builder.create(destination)
            python = destination/'bin/python'
            subprocess.run([python, '-m', 'pip', '--isolated', '--disable-pip-version-check',
                            'install', '--no-cache-dir', '--no-index', '--no-deps', *wheels], check=True)
        except BaseException as error:
            try:
                if claimed is None:
                    error.add_note(f'Skipped cleanup because the destination identity could not be verified ({destination})')
                elif _matches_claim(parent_fd, name, claimed):
                    # The cleanup guarantee starts once the claimed directory's identity has been recorded.
                    # Cleanup assumes entries inside the claimed directory stay stable during rmtree.
                    if builder_started:
                        shutil.rmtree(name, dir_fd=parent_fd)
                    else:
                        os.rmdir(name, dir_fd=parent_fd)
                else:
                    error.add_note(f'Skipped cleanup because the destination changed ({destination})')
            except BaseException as cleanup_error:
                error.add_note(f'Could not remove incomplete LibreLane environment ({cleanup_error!r})')
            raise
    return python


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    install(args.destination)
