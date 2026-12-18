# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fingerprint the checkout inputs of registered checks, including their fixtures."""
from fnmatch import fnmatchcase
from functools import cache
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import stat
import tarfile
import zlib
from checks.models.noise.verify_source import CACHED_ARCHIVE, verify
from checks.sram.timing.inputs import INSTALLED, receipt_identities
from generators.klayout.release import loads_strict, version
from generators.sram.liberty_release import release_source


SRAM_TIMING_CHECKS = frozenset({'sram/timing', 'sram/timing/samples'})
GIT_ATTRIBUTES = '.gitattributes'
STATUS_INPUTS = 'docs/status.inputs.toml'
STATUS_OUTPUTS = frozenset({'docs/status.md', STATUS_INPUTS})


def _release_record(raw, entries):
    record = loads_strict(raw, source='SRAM Liberty record')
    views = {entry['filename'] for entry in record['files']}
    if (not views or any(not isinstance(name, str) or not name.endswith('.lib') for name in views)
            or {path.name for path in entries} != views | {'record.json'}):
        raise ValueError('SRAM Liberty directory differs from its release record')
    return record


def installed_digest(kit, *, read_bytes=None):
    """Include every installed path and its contents, even unexpected bytecode."""
    if read_bytes is None:
        read_bytes = Path.read_bytes
    digest = sha256()
    liberty = kit/INSTALLED

    def visit(directory):
        # rglob can silently omit a directory it cannot read.
        entries = sorted(directory.iterdir())
        if directory == liberty and directory/'record.json' not in entries:
            raise ValueError('Missing installed SRAM Liberty record')
        for path in entries:
            mode = path.lstat().st_mode
            if directory == liberty and not stat.S_ISREG(mode):
                raise ValueError(f'Expected a regular SRAM Liberty file: {path.name}')
            if stat.S_ISDIR(mode):
                visit(path)
                continue
            if stat.S_ISLNK(mode):
                contents = b'link:' + bytes(path.readlink())
            elif stat.S_ISREG(mode):
                raw = read_bytes(path)
                if path == liberty/'record.json':
                    _release_record(raw, entries)
                kind = b'executable\0' if mode & stat.S_IXUSR else b'file\0'
                contents = kind + raw
            else:
                raise ValueError(f'Unsupported installed file type: {path.name}')
            digest.update(bytes(path.relative_to(kit)) + b'\0' + sha256(contents).digest())

    visit(kit)
    return digest.hexdigest()


def install_receipt(root, version):
    return root/'build/release-status'/f'{version}.kit-sha256'


def record_install(root, kit, version):
    path = install_receipt(root, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(installed_digest(kit))


def selected_install(root, marker, *, read_bytes=None):
    """Verify the installed tree against the selected version's build receipt."""
    kit = root/'build/pdk'
    if read_bytes is None:
        read_bytes = Path.read_bytes
    try:
        if not kit.is_dir():
            return None
        marker_path = root/'tech/kit.json'
        if marker is None:
            marker = read_bytes(marker_path)
        receipt = install_receipt(root, loads_strict(marker, source=marker_path)['version'])
        if not receipt.is_file():
            return None
        expected = read_bytes(receipt)
        actual = installed_digest(kit, read_bytes=read_bytes)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return actual if expected == actual.encode() else None


class _ArchiveSnapshot(BytesIO):
    """Offer the verifier the same archive bytes for both of its passes."""

    def open(self, mode):
        return self


def noise_archive_matches(archive, record, read_bytes):
    """The source pin is sufficient unless a supplied archive contradicts it."""
    try:
        try:
            archive.lstat()
        except FileNotFoundError:
            return True
        if not archive.is_file():
            return False
        verify(_ArchiveSnapshot(read_bytes(archive)), loads_strict(read_bytes(record), source=record))
        return True
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError, zlib.error):
        return False


def _rule_lines(path):
    try:
        return path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return ()


def root_ignore_rules(root):
    return [rule for rule in _rule_lines(root/'.gitignore') if rule and not rule.startswith('#')]


def matches_ignore_rule(path, root, rules):
    for rule in rules:
        name = path.relative_to(root).as_posix() if rule.startswith('/') else path.name
        if fnmatchcase(name, rule.strip('/')):
            if not rule.endswith('/') or (not path.is_symlink() and path.is_dir()):
                return True
    return False


def _full_test_paths(root):
    """Select public top-level entries using the checkout's ignore and export rules."""
    patterns = root_ignore_rules(root)
    for line in _rule_lines(root/GIT_ATTRIBUTES):
        fields = line.split()
        if fields and fields[0].startswith('/') and 'export-ignore' in fields[1:]:
            patterns.append(fields[0])

    def included(path):
        if path.name in ('build', 'logs', 'reviews', '__pycache__'):
            return False
        if path.name.startswith('.') and (path.name == '.git' or not path.is_file()):
            return False
        return not matches_ignore_rule(path, root, patterns)

    return tuple(sorted(path.name for path in root.iterdir() if included(path)))


def input_digests(root, names, *, marker=None):
    """Hash shared inputs once per snapshot, including relative names and new files.

    Integrated checks can invoke other checks, tools and kit generators in child
    processes. Use their full source trees as a conservative dependency set.
    Source-only checks with narrower inputs can retain their own measurements.
    Build products are regenerated from these inputs by make check.
    """
    root = root.resolve()
    common = ('env', 'checks/common.py', 'checks/run_all.py', 'checks/status_inputs.py')
    # Native programs and their fixtures live in the check subdirectories.
    check_dirs = tuple(sorted(str(path.relative_to(root)) for path in (root/'checks').glob('*')
                              if path.is_dir() and path.name != '__pycache__'))
    integrated = check_dirs + ('devices', 'docs', 'examples', 'generators', 'liberty',
                               'models', 'sources', 'tech', 'tests', 'tools',
                               'Makefile', 'LICENSE', 'LICENSES', 'NOTICE')
    execution_inputs = ('checks/mixed/execution.py', 'checks/mixed/process_watchdog.py', 'tools/strict_io.py')
    model_inputs = execution_inputs + ('generators/klayout/release.py', 'generators/klayout/thin')
    source_only = {
        'drc': ('checks/drc', 'checks/lvs/devices', 'devices', 'generators/klayout',
                'generators/pcells', 'generators/symbols', 'models/fit/__init__.py', 'tech',
                'tests/__init__.py', 'tests/test_thkox_boundary_closure.py', 'tests/test_thkox_drc.py', 'tools'),
        'models/grid': ('checks/models/grid', 'devices/nfet_core.json', 'devices/pfet_core.json',
                        'models/lib', 'models/fit', 'generators/pcells') + model_inputs,
        'models': ('checks/models/check.py', 'checks/models/live_spice.py', 'checks/models/tt_targets.py',
                   'checks/models/tt_targets.expected.json', 'models', 'devices',
                   'generators/pcells') + model_inputs,
        'models/noise': ('checks/models/noise', 'models', 'devices', 'generators/pcells',
                         'sources/ngspice-44.2.json', 'docs/mos-noise.md') + model_inputs,
        'models/thkox': ('checks/models/thkox', 'checks/models/grid/decks.py', 'checks/models/grid/readers.py',
                         'checks/models/hvt/criteria.py', 'checks/models/junction/layout.py',
                         'checks/models/libraries.py', 'checks/schematic/installed.py',
                         'generators/inductor/geometry.py', 'generators/io/catalog.py', 'generators/io/frame.py',
                         'generators/pcells', 'generators/pex/__init__.py', 'generators/pex/corners.py',
                         'generators/pex/rules.py', 'generators/symbols', 'models/corner', 'models/fit',
                         'models/mc', 'models/passive', 'models/targets/thkox', 'devices/thkox',
                         'sources', 'tech/kit.json', 'tech/rules.json') + model_inputs,
        'sram/assembled': ('checks/sram/assembled', 'checks/digital/simulation.py',
                           'examples/sram/assembled', 'generators', 'models/fit/__init__.py') + execution_inputs,
    }

    marker_path = root/'tech/kit.json'
    kit_record = root/'build/pdk'/INSTALLED/'record.json'
    noise_record = root/'sources/ngspice-44.2.json'
    cache_dir = Path(os.environ.get('TOOLS_CACHE', root/'build/cache'))
    archive = cache_dir/CACHED_ARCHIVE
    shared_files = {marker_path, kit_record, noise_record}
    try:
        archive_stat = archive.stat()
    except OSError:
        # The verifier decides whether an unavailable archive is absent or invalid.
        archive_stat = None
    outputs = {root/path for path in STATUS_OUTPUTS}

    # Retain the bytes only for files that need both hashing and validation.
    @cache
    def shared_bytes(path):
        return marker if path == marker_path and marker is not None else path.read_bytes()

    def is_archive(path):
        return archive_stat is not None and os.path.samestat(path.stat(), archive_stat)

    def read_bytes(path):
        # A source-tree alias and the verifier must see one snapshot of the archive.
        if is_archive(path):
            return shared_bytes(archive)
        return shared_bytes(path) if path in shared_files else path.read_bytes()

    @cache
    def digest(path, *, noise=False):
        result = sha256()
        if path.is_dir():
            result.update(b'directory\0')
            empty = True
            for child in sorted(path.iterdir()):
                if child.name == '__pycache__' or child.suffix == '.pyc' or child in outputs:
                    continue
                child_digest = digest(child, noise=noise)
                if child_digest is not None:
                    result.update(child.name.encode() + b'\0' + child_digest)
                    empty = False
            if noise and empty:
                return None
        elif noise:
            # The pin covers the verified archive wherever the cache is placed.
            # Keep the ordinary file digest for every neighboring source file.
            return None if path.is_file() and is_archive(path) else digest(path)
        elif path.is_file():
            mode = path.stat().st_mode
            result.update(b'executable\0' if mode & stat.S_IXUSR else b'file\0')
            result.update(read_bytes(path))
        else:
            result.update(b'missing\0')
        return result.digest()

    @cache
    def combined(paths, *, noise=False):
        value = sha256()
        for path in paths:
            contents = digest(root/path, noise=noise)
            value.update(path.encode() + b'\0' + (contents or sha256(b'missing\0').digest()))
        return value.digest()

    @cache
    def installed():
        return selected_install(root, marker, read_bytes=read_bytes)

    @cache
    def selected_sram_source():
        try:
            selected = version(loads_strict(shared_bytes(marker_path), source=marker_path)['version'])
            return None if selected is None else release_source(selected)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @cache
    def sram_handoff(shipped_record):
        try:
            for directory in (shipped_record.parent, kit_record.parent):
                while directory != root:
                    if not stat.S_ISDIR(directory.lstat().st_mode):
                        return None
                    directory = directory.parent
            entries = list(shipped_record.parent.iterdir())
            if any(not stat.S_ISREG(path.lstat().st_mode) for path in entries):
                return None
            raw = read_bytes(kit_record)
            if raw != read_bytes(shipped_record):
                return None
            record = _release_record(raw, entries)
            return tuple(bytes.fromhex(value) for value in receipt_identities(record))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    inputs = {}
    for name in names:
        paths = source_only.get(name, integrated)
        if name not in source_only:
            kit = installed()
            if kit is None:
                continue
        if name in SRAM_TIMING_CHECKS:
            sram_source = selected_sram_source()
            if sram_source is None:
                continue
            shipped_record = root/sram_source/'record.json'
            shared_files.add(shipped_record)
            handoff = sram_handoff(shipped_record)
            if handoff is None:
                continue
            paths += (sram_source,)
        if name == 'full-tests':
            paths = _full_test_paths(root)
        noise = name == 'models/noise'
        if noise and not noise_archive_matches(archive, noise_record, read_bytes):
            continue
        source = sha256(name.encode() + b'\0' + combined(common + paths, noise=noise)).digest()
        if name not in source_only:
            if name in SRAM_TIMING_CHECKS:
                source = sha256(source + b''.join(handoff)).digest()
            inputs[name] = 'kit:' + sha256(source + kit.encode()).hexdigest()
        else:
            inputs[name] = source.hex()
    return inputs
