# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline, selected runtime extraction of the pinned digital tool image (Python 3.9)."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import tarfile

from lock import digest, verify_input

INSTALL = 'OpenROAD-flow-scripts/tools/install/'
PROGRAMS = {name: INSTALL + package + '/bin/' + name for name, package in (
    ('openroad', 'OpenROAD'), ('sta', 'OpenROAD'), ('yosys', 'yosys'), ('yosys-abc', 'yosys'))}
LIBRARIES = ('usr/lib/x86_64-linux-gnu', 'usr/local/lib', 'opt/or-tools/lib')
TREES = (INSTALL + 'yosys/share/yosys', 'usr/share/tcltk')
# These aliases target trees that are not installed; top-level LLVM libraries remain.
EXCLUDED_ALIASES = ('libclang-cpp.so.14', 'libiomp5.so', 'libomp.so.5', 'libomp5.so')
LOADER = LIBRARIES[0] + '/ld-linux-x86-64.so.2'
RUNTIME = 'libexec/digital'
INVENTORY = 'image-files.json'


def selected(name):
    if name in PROGRAMS.values() or any(name == p or name.startswith(p + '/') for p in TREES):
        return True
    parent, leaf = posixpath.split(name)
    return parent in LIBRARIES and leaf not in EXCLUDED_ALIASES and bool(
        re.fullmatch(r'.+\.so(?:\.[A-Za-z0-9_.+-]+)?', leaf))


def safe_name(name):
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('unsafe archive member: ' + name)
    return str(path)


def contained(root, path):
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError('archive path escapes destination')
    return path


def reject_symlinks(root, path):
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        if current.is_symlink():
            raise ValueError('archive path traverses symlink: ' + str(current.relative_to(root)))


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def link_target(name, target, hard=False):
    if not target:
        raise ValueError('empty archive link target: ' + name)
    # Strip the image root before normalization to retain any leading '..'.
    if target.startswith('/'):
        target = target.lstrip('/')
    elif not hard:
        target = posixpath.join(posixpath.dirname(name), target)
    target = safe_name(posixpath.normpath(target))
    if target.startswith('lib/'):
        target = 'usr/' + target
    if not selected(target):
        raise ValueError('link leaves selected runtime: ' + name)
    return target


def resolve_runtime_link(root, path):
    seen = set()
    while True:
        reject_symlinks(root, path.parent)
        if not path.is_symlink():
            return path
        name = path.relative_to(root).as_posix()
        if path in seen:
            raise ValueError('cyclic runtime link: ' + name)
        seen.add(path)
        recorded = os.readlink(path)
        destination = root / link_target(name, recorded)
        # Installed aliases use canonical relative paths within the image.
        if recorded != os.path.relpath(destination, path.parent):
            raise ValueError('unsafe runtime symlink target: ' + name)
        path = destination


def apply_layer(archive, root):
    """Whiteouts affect lower layers only; never extract ownership or devices."""
    members = [(safe_name(m.name), m) for m in archive.getmembers()]
    # Reject unsafe names even in omitted trees, but never open their payloads.
    for name, _ in members:
        leaf = posixpath.basename(name)
        if not leaf.startswith('.wh.'):
            continue
        parent = root / posixpath.dirname(name)
        reject_symlinks(root, parent)
        if leaf == '.wh..wh..opq':
            if parent.is_dir():
                for child in parent.iterdir():
                    remove(child)
        else:
            if leaf[4:] in ('', '.', '..'):
                raise ValueError('unsafe whiteout target')
            remove(parent / leaf[4:])
    pending = []
    for name, member in members:
        if not selected(name) or posixpath.basename(name).startswith('.wh.'):
            continue
        target = root / name
        reject_symlinks(root, target.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        if member.isdir():
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                remove(target)
            target.mkdir(exist_ok=True)
        elif member.isfile():
            remove(target)
            with archive.extractfile(member) as source, target.open('wb') as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)  # Never retain setuid/setgid bits.
        elif member.issym() or member.islnk():
            destination = link_target(name, member.linkname, member.islnk())
            remove(target)
            if member.issym():
                target.symlink_to(os.path.relpath(root / destination, target.parent))
                try:
                    resolve_runtime_link(root, target)
                except ValueError:
                    target.unlink()
                    raise
            else:
                pending.append((target, root / destination))
        # Device nodes, FIFOs and other special files are deliberately omitted.
    for target, source in pending:
        reject_symlinks(root, source)
        reject_symlinks(root, target)
        if not source.is_file():
            raise ValueError('missing hard-link target')
        shutil.copyfile(source, target)
        target.chmod(source.stat().st_mode & 0o777)


def unpack(archive_path, root):
    root.mkdir(parents=True)
    root = root.resolve()
    with tarfile.open(archive_path) as image:
        index = json.load(image.extractfile('index.json'))
        manifest = json.load(image.extractfile('blobs/sha256/' + index['manifests'][0]['digest'].split(':')[1]))
        for descriptor in manifest['layers']:
            with image.extractfile('blobs/sha256/' + descriptor['digest'].split(':')[1]) as blob:
                with tarfile.open(fileobj=blob, mode='r:*') as layer:
                    apply_layer(layer, root)
    for directory in LIBRARIES:
        (root / directory).mkdir(parents=True, exist_ok=True)
    for path in root.rglob('*'):
        if path.is_symlink() and not resolve_runtime_link(root, path).exists():
            raise ValueError('dangling runtime link: ' + str(path.relative_to(root)))


def image_inventory(root, identity):
    """Hash the selected verified archive bytes before adding project launchers."""
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            source = path.relative_to(root).as_posix()
            installed = source + '.bin' if source in PROGRAMS.values() else source
            with path.open('rb') as stream:
                files[installed] = dict(archive_path=source, sha256=digest(stream))
    for program in PROGRAMS.values():
        loader = str(PurePosixPath(program).parent / '.image-loader')
        files[loader] = dict(files[LOADER])
    return dict(schema_version=1, image_sha256=identity, files=files)


def verify_programs(prefix, identity):
    """Check all four image programs and every installed loader copy."""
    root = prefix / RUNTIME
    record = json.loads((root / INVENTORY).read_text())
    if (not isinstance(record, dict) or record.get('schema_version') != 1
            or record.get('image_sha256') != identity):
        raise ValueError('digital inventory does not identify the pinned image')
    if not isinstance(record.get('files'), dict):
        raise ValueError('invalid digital inventory files')
    required = {program + '.bin': program for program in PROGRAMS.values()}
    required[LOADER] = LOADER
    for program in PROGRAMS.values():
        required[str(PurePosixPath(program).parent / '.image-loader')] = LOADER
    for installed, source in required.items():
        entry = record['files'].get(installed)
        if (not isinstance(entry, dict) or entry.get('archive_path') != source
                or not isinstance(entry.get('sha256'), str)
                or not re.fullmatch('[0-9a-f]{64}', entry['sha256'])):
            raise ValueError('missing or invalid digital inventory entry: ' + installed)
        path = contained(root.resolve(), root / installed)
        if not path.is_file() or path.is_symlink():
            raise ValueError('missing image file: ' + installed)
        with path.open('rb') as stream:
            if digest(stream) != entry['sha256']:
                raise ValueError('changed image file (SHA-256 mismatch): ' + installed)


def wrapper(name):
    options = {'openroad': '-no_init -no_settings', 'sta': '-no_init', 'yosys': '', 'yosys-abc': '-s'}[name]
    # Resolve every launcher symlink, including relative links outside the prefix.
    probe = ''
    if name in ('openroad', 'sta'):
        probe = 'if [[ $# == 1 && ( $1 == -version || $1 == -help ) ]]; then options=(); fi\n'
    if name == 'yosys-abc':
        # ABC toggles its startup setting for each -s. Yosys also passes -s.
        probe = ('arguments=()\nfor argument in "$@"; do\n'
                 '    [[ "$argument" == -s ]] || arguments+=("$argument")\ndone\n'
                 'set -- "${arguments[@]}"\n')
    return '''#!/bin/bash
set -euo pipefail
unset LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT TCLLIBPATH TCL_LIBRARY TK_LIBRARY YOSYS_DATDIR ABC_RC
launcher=$(readlink -f -- "${BASH_SOURCE[0]}")
program_dir=$(dirname -- "$launcher")
runtime=$(cd -- "$program_dir/../../../../.." && pwd)
''' + '\n'.join('test -d "$runtime/' + p + '" || { echo "digital runtime: missing library directory" >&2; exit 126; }'
                 for p in LIBRARIES) + '''
export TCL_LIBRARY="$runtime/usr/share/tcltk/tcl8.6"
export YOSYS_DATDIR="$runtime/''' + INSTALL + '''yosys/share/yosys"
# Resolve all ELF dependencies before execution. Refuse default host search hits.
libraries="''' + ':'.join('$runtime/' + p for p in LIBRARIES) + '''"
loader="$program_dir/.image-loader"
program="$program_dir/''' + name + '''.bin"
resolved=$("$loader" --inhibit-cache --library-path "$libraries" --list "$program") || exit 126
while IFS= read -r line; do
    case "$line" in
        *"=> "*) dependency=${line#*=> }; dependency=${dependency% \\(*}
            case "$dependency" in "$runtime"/*) ;; *) echo "digital runtime: library outside installation" >&2; exit 126;; esac ;;
    esac
done <<< "$resolved"
''' + 'options=(' + options + ')\n' + probe + 'exec "$loader" --inhibit-cache --library-path "$libraries" --argv0 ' + name + ' "$program" "${options[@]}" "$@"\n'


def prepare(item, cache, scratch):
    """Verify before extraction; caller must not touch the prefix before this."""
    archive = cache / item['filename']
    verify_input(item, archive)
    root = scratch / 'digital'
    unpack(archive, root)
    inventory = image_inventory(root, item['sha256'])
    for name, program in PROGRAMS.items():
        path = root / program
        if not path.is_file() or path.is_symlink():
            raise ValueError('missing image program: ' + name)
        path.rename(path.with_name(name + '.bin'))
        shutil.copyfile(root / LOADER, path.parent / '.image-loader')
        (path.parent / '.image-loader').chmod(0o755)
        path.write_text(wrapper(name))
        path.chmod(0o755)
    (root / INVENTORY).write_text(json.dumps(inventory, indent=2, sort_keys=True) + '\n')
    return root


def install(root, prefix):
    destination = prefix / RUNTIME
    destination.parent.mkdir(parents=True, exist_ok=True)
    remove(destination)
    shutil.copytree(root, destination, symlinks=True)
    (prefix / 'bin').mkdir(parents=True, exist_ok=True)
    for name, program in PROGRAMS.items():
        launcher = prefix / 'bin' / name
        remove(launcher)
        launcher.symlink_to('../' + RUNTIME + '/' + program)


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
