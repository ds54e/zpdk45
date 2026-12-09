#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Report source and verification line counts and enforce release budgets."""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys

from env.python_requirement import require_python

require_python()

from tools.strict_io import _open_directory, canonical_json, safe_path


ROOT = Path(__file__).absolute().parents[1]
VERIFICATION_DIRS = ('tests', 'checks')
PRODUCT_DIRS = ('generators', 'models', 'tools', 'examples', 'env', 'docs', 'sources')
VERIFICATION_SUFFIXES = {'.py', '.json', '.toml', '.yaml', '.yml'}
ARTIFACT_NAMES = {'build', '__pycache__', '.git'}
# Exclude these reference files only while their bytes match the pinned digests.
FROZEN_REFERENCES = {
    'checks/digital/sram_ctrl/fixtures/coupon.json': '0520677e8d9f67282c1b078f771e56006cef960d84e42fe1857f1c607a7e23bf',
    'checks/digital/sram_ctrl/fixtures/expectations.json': 'c7916c51bbe715af9a7df84cabdc91f5197cc06679ed02e476bd1a62485a574a',
    'checks/digital/sram_ctrl/fixtures/manifest.json': '5024dc968c88257d9e295c9f71635e8c0194fd5d97df5f8ce44a8ef1e08408ed',
    'checks/examples/expected.json': 'f6dea2a00a06edbcdb0b2db084e9e39552e9e2b93b2bfc8e3397badb8e9ae367',
    'checks/examples/ldo/spec.json': '81c1f810936eb98b2f9c3b8f5e8ec71907d1b1982330fdf380641b7193524a37',
    'checks/models/grid/expected.json': '50a32ffe42d7286a4236f57a674faa6bb340132e08f9d0ea51902a2b955b9cff',
    'checks/models/grid/measured.json': 'd03e27f99cfc2680b61e95e33b0123b606d58dc1a6e1a36035f45f6d7d837b51',
    'checks/models/junction/facts.json': '45c39535a27f840267e4a5ad034c1e7c5847a3272a2e9eb2f046deb65f5aaabc',
    'checks/models/qualification_matrix.json': '75701dc0cc703506c24b6be6638781ff495462cd5088db747a001ce3328b9493',
    'checks/models/tt_targets.expected.json': '1fdf9ffd4183e32a0a1b1119211d7076cf650a83c6e60be15507363f36a537e3',
    'checks/pex/expected.json': '43a7846cb5a56ab29ca1cfaf426f31dd5d28f9e554540e2177eca89b171f655a',
    'checks/pex/multiwire.json': '5b4776a6262dc0127cf6d19ca755c199354279cb5ddb861769ebecb99d805bcb',
    'checks/top/fixture.json': '89c7214ee2a7fa2681f7fd42434aa4a163adff1ed79a3a561a169e50cbf9a082',
    'tests/cell_physical_bytes.json': 'dfcda6584777bb061a9ae95568b8d49dfffe76c06c8822c4c35f053590114983',
}


def _raise_walk_error(error):
    raise error


def _tracked_paths(root, folders):
    # Treat the selected root as a whole tree. Test fixtures can live inside a checkout.
    marker = root / '.git'
    if marker.is_symlink():
        raise ValueError(f'Symlink in Git metadata path: {marker}')
    if marker.is_file():
        pointer = marker.read_bytes().rstrip(b'\r\n')
        if pointer.startswith(b'gitdir: ') and not (root / os.fsdecode(pointer[8:])).exists():
            # Exported worktrees can retain the pointer without the metadata.
            return None
    elif not marker.is_dir():
        return None
    result = subprocess.run(['git', '--literal-pathspecs', 'ls-files', '-z', '--cached', '--', *folders],
                            cwd=root, stdout=subprocess.PIPE, check=True)
    return sorted({Path(os.fsdecode(name)) for name in result.stdout.split(b'\0') if name})


def _budget_paths(root, folders):
    tracked = _tracked_paths(root, folders)
    for folder in folders:
        base = root / folder
        try:
            mode = base.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError(f'Budget root must be a directory: {folder}')
        for directory, subdirs, filenames in base.walk(on_error=_raise_walk_error):
            for name in (*subdirs, *filenames):
                path = directory / name
                if path.is_symlink():
                    raise ValueError(f'Symlink in budget input: {path.relative_to(root)}')
            if tracked is None:
                yield from ((directory / name).relative_to(root) for name in filenames if name not in ARTIFACT_NAMES)
            subdirs[:] = [name for name in subdirs if name not in ARTIFACT_NAMES]
    if tracked is not None:
        for relative in tracked:
            safe_path(root / relative)
            yield relative


def _read_budget_file(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _open_directory(path.parent) as parent:
        fd = os.open(path.name, flags, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'Budget input must be a regular file: {path}')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)


def budget_report(root=ROOT):
    """Count physical lines in the budgeted files, including blank lines."""
    root = safe_path(root)
    counts = dict.fromkeys((*VERIFICATION_DIRS, *PRODUCT_DIRS), 0)
    unpromoted_count = 0
    unpromoted_loc = 0
    for relative in _budget_paths(root, counts):
        folder = relative.parts[0]
        suffixes = VERIFICATION_SUFFIXES if folder in VERIFICATION_DIRS else {'.py'}
        if relative.suffix not in suffixes:
            continue
        raw = _read_budget_file(root / relative)
        frozen = FROZEN_REFERENCES.get(relative.as_posix())
        if frozen is not None and hashlib.sha256(raw).hexdigest() == frozen:
            continue
        lines = len(raw.splitlines())
        if folder == 'tools' and relative.parent == Path('tools') and relative.name.startswith('v'):
            unpromoted_count += 1
            unpromoted_loc += lines
        else:
            counts[folder] += lines

    verif_loc = sum(counts[folder] for folder in VERIFICATION_DIRS)
    prod_loc = sum(counts[folder] for folder in PRODUCT_DIRS)
    # Compare by integer multiplication so the exact limits pass.
    stage0_ok = prod_loc > 0 and verif_loc * 100 <= prod_loc * 180 and verif_loc <= 165_000
    v40_ok = prod_loc > 0 and verif_loc * 100 <= prod_loc * 150 and unpromoted_count <= 3
    return {
        'verif_loc': verif_loc,
        'prod_loc': prod_loc,
        'ratio': verif_loc / prod_loc if prod_loc else None,
        'unpromoted_v_tools': {'count': unpromoted_count, 'loc': unpromoted_loc},
        'per_dir_loc': counts,
        'status': {'stage0': 'pass' if stage0_ok else 'fail', 'v40': 'pass' if v40_ok else 'fail'},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--report', action='store_true', help='print the counts and status for both stages')
    mode.add_argument('--enforce', action='store_true', help='exit with failure when the selected budget is exceeded')
    parser.add_argument('--stage', choices=('stage0', 'v40'))
    args = parser.parse_args(argv)
    if args.enforce != (args.stage is not None):
        parser.error('--stage is required with --enforce and applies only to --enforce')
    report = budget_report()
    sys.stdout.buffer.write(canonical_json(report))
    return int(args.enforce and report['status'][args.stage] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
