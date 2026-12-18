# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cold-start check of a kit root: capability registry, profile choice, version round trip.

A library module with no command line; the check registry does not list it yet.
The kit is copied into a fresh temporary directory, so nothing is pre-warmed and
the caller's tree is never changed. After every switch the kit is installed (the
installed views are what a user runs), and both the source and the installed tree
are compared. The directory is removed on every exit path, read-only parts included.
The result is a receipt for the consumer gate in `CONSUMER_GATE`.
"""
import contextlib
import errno
import fnmatch
import hashlib
import importlib.util
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from checks.evidence_schema import validate_receipt
from generators.digital.flow import kit_select
from tools.strict_io import parse_strict_json

CONSUMER_GATE = 'v50-rc-ux-gate'
ROOT = Path(__file__).resolve().parents[2]
SCRATCH = frozenset({'.git', 'build', '.staged'})     # skipped at the top of the copied tree only, never deeper
VARIANTS = '.staged'
TIMEOUT = 600
REPORT_KEYS = {'missing_limit_ids', 'unmapped_limit_sections', 'registry_errors'}
REQUIRED = ('capabilities_clean', 'profile_newer', 'profile_older', 'older_has_no_newer_only_files',
            'round_trip_identical', 'profile_newer_again', 'source_follows_switch')


def _raise(error):
    """`os.walk` error hook: an unreadable folder makes the inventory incomplete, so the run fails."""
    raise error


def walk(root):
    """`os.walk` that raises on any folder it cannot list (a silently skipped subtree is not a manifest)."""
    return os.walk(root, onerror=_raise)


def _file_digest(path):
    """SHA-256 of a regular file's bytes, marked when its owner may execute it (as the installation digest does)."""
    mark = '+x' if os.stat(path).st_mode & stat.S_IXUSR else ''
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() + mark


def _reach(path):
    """What lies behind a link: `dir` for a folder (its entries have their own paths), else the file's digest."""
    real = os.path.realpath(path)
    if os.path.isdir(real):
        return 'dir'
    return _file_digest(real) if os.path.isfile(real) else 'dangling'


def digest(root, skip=SCRATCH):
    """Map every entry of the tree (relative path) to its SHA-256; a link to its target and the bytes behind it.

    Nothing is ignored but the `skip` names directly under `root` (the scratch of the copy): bytecode files
    and nested folders of any name are deliverables like the rest.
    """
    table = {}
    for base, folders, names in walk(root):
        if Path(base) == Path(root):
            folders[:] = [name for name in folders if name not in skip]
            names[:] = [name for name in names if name not in skip]
        folders.sort()
        for name in sorted((*folders, *names)):
            path = Path(base)/name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():                       # a link to a folder is recorded, never entered
                table[relative] = 'link:' + os.readlink(path) + ':' + _reach(path)
            elif path.is_file():
                table[relative] = _file_digest(path)
            elif path.is_dir():                         # an empty folder is a deliverable too
                table[relative] = 'dir'
            else:
                table[relative] = 'special:%o' % (os.lstat(path).st_mode & 0o170000)
    return table


def inventory(root, skip=SCRATCH):
    """Relative paths of every entry of the tree, bytecode and cache folders included (a link is not entered).

    Unlike a manifest of one release, it excludes only the `skip` names directly under `root`, so a compiled
    module that outlives its removed source, or a file moved into any nested folder, is seen.
    """
    names = set()
    for base, folders, files in walk(root):
        if Path(base) == Path(root):
            folders[:] = [name for name in folders if name not in skip]
            files = [name for name in files if name not in skip]
        folders.sort()
        names.update(Path(base, name).relative_to(root).as_posix() for name in (*folders, *files))
    return names


def reachable_paths(root, skip=SCRATCH, limit=500000):
    """Relative paths of every entry of the tree, entering directory links; a link back to an ancestor is a ValueError.

    A file kept behind a link of the tree is reachable under every path that leads to it, so a declaration
    that matches one of those paths is violated. The links must already be confined to the tree. A cycle
    would hide the entries of the folder it points back to, so it fails the run instead of being skipped.
    """
    names, pending = set(), [(os.fspath(root), '', (os.path.realpath(root),))]
    while pending:
        folder, prefix, ancestors = pending.pop()
        for name in sorted(os.listdir(folder)):
            if not prefix and name in skip:
                continue
            path = os.path.join(folder, name)
            names.add(prefix + name)
            if len(names) > limit:
                raise ValueError('the installed tree has too many reachable paths')
            real = os.path.realpath(path)
            if os.path.isdir(path):
                if real in ancestors:
                    raise ValueError(f'directory link back to an ancestor: {prefix + name}')
                pending.append((path, prefix + name + '/', (*ancestors, real)))
    return names


def module_path(path):
    """The source path a compiled module stands for (the kit builder's own normalization of a `.pyc` path)."""
    if path.endswith('.pyc'):
        if PurePosixPath(path).parts[-2:-1] != ('__pycache__',):     # a cache folder at the root has no slash before it
            return str(Path(path).with_suffix('.py'))
        try:
            return importlib.util.source_from_cache(path)
        except ValueError:
            pass
    return path


def write_marker(root, config, mode=None):
    path = Path(root)/'tech/kit.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (json.dumps(config, indent=2, sort_keys=True) + '\n').encode('utf-8')
    old_mode = stat.S_IMODE(os.lstat(path).st_mode) if path.is_file() and not path.is_symlink() else None
    with _writable(path.parent):
        path.unlink(missing_ok=True)
        path.write_bytes(text)
        final_mode = mode if mode is not None else old_mode
        if final_mode is not None:
            os.chmod(path, final_mode)


def read_marker(root):
    return kit_select.read_marker(Path(root)/'tech/kit.json')


def _files(base, dirs=False):
    """Relative paths of the regular files under `base` (and of all its folders, with `dirs`; links not entered);
    an unlistable folder raises.
    """
    return {rel for rel, path in ((Path(folder, name).relative_to(base), Path(folder, name)) for folder, folders, names
                                  in walk(base) for name in (*names, *(folders if dirs else ())))
            if path.is_file() or (dirs and path.is_dir() and not path.is_symlink())}


def _dirs(base):
    """Relative paths of the non-symlink directories under `base`; an unlistable folder raises."""
    return {Path(folder, name).relative_to(base)
            for folder, folders, _ in walk(base) for name in folders
            if not Path(folder, name).is_symlink()}


@contextlib.contextmanager
def _writable(folder):
    """Allow changes to entries in an existing `folder` while ensuring that
    a read-only mode is restored on every exit.
    """
    mode = stat.S_IMODE(os.lstat(folder).st_mode) if os.path.lexists(folder) else 0o700
    if not mode & 0o200:
        os.chmod(folder, mode | 0o200)
    try:
        yield
    finally:
        if not mode & 0o200:
            os.chmod(folder, mode)


def _mkdir(root, relative):
    """Create the folders of `relative` below `root`, opening a read-only parent only while one is made in it."""
    folder = root
    for part in relative.parts:
        folder = folder/part
        if not folder.is_dir():
            with _writable(folder.parent):
                folder.mkdir()


def staged_switch(root, tag):
    """Switch a staged tree: files of `.staged/<tag>/` appear, those of the other versions go.

    The folders of the other versions that the target lacks go too, deepest first, once they hold nothing
    that is kept. No path is touched through a link: a link in any folder above an entry refuses the switch
    before anything changes. A read-only folder is opened for the owner only while it is edited.
    The release marker (`tech/kit.json`) is excluded from the ordinary copy and removal loops and published
    last, so any earlier failure leaves the recorded version intact and the old marker is never prematurely
    replaced by the new one.
    """
    root = Path(root)
    wanted = root/VARIANTS/tag
    if not wanted.is_dir():
        raise ValueError(f'No staged variant {tag!r}')
    marker_rel = Path('tech/kit.json')
    target_config, target_marker_mode = None, None            # parsed before any mutation
    _tm = wanted/marker_rel
    if _tm.is_file() and not _tm.is_symlink():
        target_config = parse_strict_json(_tm.read_bytes(), 'target overlay tech/kit.json')
        if not isinstance(target_config, dict):
            raise ValueError('target overlay tech/kit.json is not an object')
        choices = kit_select.selectable(target_config, 'target overlay tech/kit.json')
        if choices is None or tag not in choices:
            raise ValueError(f'target overlay tech/kit.json does not offer version {tag!r}')
        if 'version' in target_config and (not isinstance(target_config['version'], str)
                                           or target_config['version'] not in choices):
            raise ValueError(f'target overlay tech/kit.json has invalid stored version')
        target_marker_mode = stat.S_IMODE(_tm.stat().st_mode)
    keep_files = _files(wanted) - {marker_rel}
    keep_dirs = _dirs(wanted)
    gone_files, gone_dirs = set(), set()
    for other in (d for d in (root/VARIANTS).iterdir() if d.name != tag):
        gone_files.update(_files(other) - {marker_rel} - keep_files)
        gone_dirs.update(_dirs(other) - keep_dirs)
    for relative in keep_files | keep_dirs | gone_files | gone_dirs | {marker_rel}:
        for parent in relative.parents:
            if parent.parts and (root/parent).is_symlink():
                raise ValueError(f'refusing to switch through the link {parent.as_posix()!r}')
    for relative in gone_files:
        target = root/relative
        try:
            st = target.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        with _writable(target.parent):
            target.unlink(missing_ok=True)
    for relative in sorted(gone_dirs, key=lambda path: len(path.parts), reverse=True):  # deepest first
        target = root/relative
        try:
            st = target.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            with _writable(target.parent):
                target.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):      # a folder with kept content stays
                raise
    for relative in sorted(keep_dirs):
        _mkdir(root, relative)
    for relative in keep_files:
        _mkdir(root, relative.parent)
        with _writable((root/relative).parent):
            (root/relative).unlink(missing_ok=True)               # replaced, never written through
            (root/relative).write_bytes((wanted/relative).read_bytes())
            shutil.copymode(wanted/relative, root/relative)       # a script keeps its executable bit and its mode
    if target_config is None:
        target_config = read_marker(root)
    target_config['version'] = tag
    write_marker(root, target_config, mode=target_marker_mode)


def staged_install(root, tag):
    """A staged tree holds its installed views itself."""
    return Path(root)


def _child(argv, cwd, extra=None):
    """Run a command in its own process group; the group is killed on every exit path."""
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **(extra or {})}
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, errors='replace', start_new_session=True)
    try:
        out, err = process.communicate(timeout=TIMEOUT)
        return process.returncode, out, err
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()
        for stream in (process.stdout, process.stderr):
            stream.close()


def real_switch(root, tag):
    """Switch with the kit's own set_version.py, run inside the copied tree."""
    code, _, err = _child([sys.executable, '-B', 'generators/klayout/set_version.py', tag], root)
    if code:
        raise ValueError(f'set_version {tag} failed: {err.strip()[-300:]}')


def real_install(root, tag):
    """Build the installed kit of the copied tree with its own pdk builder; return the installed root.

    The destination is kept between builds, as `make pdk` keeps `build/pdk`: the builder must remove
    the files of a later release itself. The first build starts in an empty workspace (`build` is not copied).
    """
    out = Path(root)/'build/pdk'
    code, _, err = _child([sys.executable, '-B', 'generators/klayout/pdk.py', '--out', str(out)], root)
    if code:
        raise ValueError(f'install of {tag} failed: {err.strip()[-300:]}')
    return out


def _capabilities_clean(root):
    """Run the kit's own `capabilities --check`; clean means exit 0, no stderr and every list empty."""
    cli = Path(root)/'tools/zpdk45_cli.py'
    if not cli.is_file():
        raise ValueError('the kit carries no tools/zpdk45_cli.py, so its capability inputs cannot be checked')
    code, out, err = _child([sys.executable, '-B', str(cli), 'capabilities', '--check'], root,
                            {'PYTHONPATH': str(root)})
    try:
        report = parse_strict_json(out.encode('utf-8'), 'capabilities report')
    except ValueError:
        return False
    return (code == 0 and not err.strip() and type(report) is dict and set(report) == REPORT_KEYS
            and all(type(value) is list and not value for value in report.values()))


def _profile(config, root, tag):
    """(Profile, cell names) of the installed views at `root`, judged as the source selector and as
    the installed flow judge it.

    The flow (`run()`) knows only the installed marker, so `installed_profile` must agree with the
    source-side answer. A legacy profile also needs its own usable view inventory. `config` is always the marker
    as received (its selectable pair included), never one re-read after a switch.
    """
    found = kit_select.resolve_stdcell_profile(config, kit_root=root, requested_version=tag)
    flow = kit_select.installed_profile(root)
    if flow is None or (flow['profile'], flow['version']) != (found['profile'], tag):
        raise ValueError(f'the installed flow selects {flow and flow["profile"]!r} for {tag}, '
                         f'not {found["profile"]!r}')
    cells = kit_select.legacy_cells(found['views']) if found['profile'] == kit_select.LEGACY else found['cells']
    return found['profile'], tuple(cells)


def _patterns(value, label):
    if type(value) is not list or not all(type(item) is str and item for item in value):
        raise ValueError(f'{label}: expected a list of nonempty strings')
    return value


def _read_tech(tree, name):
    try:
        document = parse_strict_json((Path(tree)/'tech'/name).read_bytes(), name)
    except (OSError, ValueError) as error:
        raise ValueError(f'tech/{name} is unreadable: {error}') from error
    if type(document) is not dict:
        raise ValueError(f'tech/{name} is not an object')
    return document


def _release_of(tree, component, label):
    """Release of a component: its technology owner (a policy file or a layer) first, else its own tag."""
    owner = component.get('technology')
    if owner is None:
        tag = component.get('release')
    elif type(owner) is not str or not owner:
        raise ValueError(f'{label}: technology must be a nonempty string')
    elif owner.endswith('.json'):
        tag = _read_tech(tree, owner).get('release')
    else:
        layers = _read_tech(tree, 'layers.json').get('layers')
        rows = [row for row in layers if type(row) is dict and row.get('name') == owner] \
            if type(layers) is list else []
        if len(rows) != 1:
            raise ValueError(f'{label}: technology layer {owner!r} not found in tech/layers.json')
        tag = rows[0].get('release')
    if type(tag) is str and tag.startswith('v'):          # layer files write v1.2
        tag = tag[1:]
    return kit_select.parse_version(tag, f'{label} release')


def _declared(tree, config, older, newer):
    """Install patterns of components introduced after `older` up to `newer` (the kit builder's pruning window).

    A component of any release in that window is absent from the older install, so its declared
    files must be gone after the downgrade. Owners are resolved as the release reader does.
    """
    low, high = kit_select.parse_version(older), kit_select.parse_version(newer)
    components = config.get('components', [])
    if type(components) is not list:
        raise ValueError('kit marker: components must be a list')
    found = []
    for index, component in enumerate(components):
        label = f'components[{index}]'
        if type(component) is not dict:
            raise ValueError(f'{label} must be an object')
        if low < _release_of(tree, component, label) <= high:
            found.extend(_patterns(component['installed'] if 'installed' in component
                                   else component.get('files', []), label))
    return found


def _cell_files(cells):
    """Per-cell view files of the given cells (those only the newer library has must be absent under an older kit)."""
    return [(kit_select.LIBRARY/folder/(cell + '.' + extension)).as_posix()
            for cell in sorted(cells) for folder, extension in (('gds', 'gds'), ('lef', 'lef'), ('cdl', 'cdl'))]


def _timing_names(root, profile, cells):
    """Names of the timing files that the record of the installation at `root` selects."""
    return kit_select.timing_files(kit_select.view_paths(root), profile, cells)


def _installed(top, tree, dirs=False):
    """Exact relative paths of the readable files of an installed kit, and of its folders with `dirs`
    (links entered, scratch skipped when it is the tree).
    """
    return {name for name in reachable_paths(top, SCRATCH if _same(top, tree) else ())
            if _readable(top/name) or (dirs and os.path.isdir(top/name))}


def _newer_only(work, kit_root, tree, config, newer, older, switch, install, newer_exact, newer_dirs,
                newer_files, keep=()):
    """Return (file paths, dir paths, module paths, older dirs) of the newer install vs the older install.

    A staged kit states them in its two overlays. Any installer may also write outputs no overlay names, so
    unless the tree is its own installed kit the kit is installed again, cleanly, at the older release from a
    second untouched copy, and the two answers are joined: a release-specific output without a declaration is found.
    The clean copy must itself be the older kit (source marker, pair and installed profile) before it is trusted.
    Files and directories stay in separate sets: file paths are checked against installed files; directory paths
    against installed directories. The fourth element is the older side's directory set, used to skip type-swapped
    paths where the older release intentionally provides a directory at a path the newer release had as a file.
    """
    overlays = [Path(tree)/VARIANTS/tag for tag in (newer, older)]
    staged = (set(), set(), set(), set())
    if all(path.is_dir() for path in overlays):
        newer_f = {r.as_posix() for r in _files(overlays[0])}
        newer_d = {r.as_posix() for r in _dirs(overlays[0])}
        older_f = {r.as_posix() for r in _files(overlays[1])}
        older_d = {r.as_posix() for r in _dirs(overlays[1])}
        staged = (newer_f - older_f, newer_d - older_d,
                  {module_path(n) for n in newer_f} - {module_path(n) for n in older_f},
                  older_d)
        if install is staged_install:
            return staged
    clean = Path(work)/'clean'
    shutil.copytree(kit_root, clean, symlinks=True, ignore=_ignored(kit_root, keep))
    switch(clean, older)
    _followed(clean, older, {}, config)                   # the reference copy really is the older release
    top = Path(install(clean, older))
    _confine(clean, top)
    if _profile(config, top, older)[0] != kit_select.LEGACY:
        raise ValueError(f'the clean {older} install is not a legacy profile')
    exact_all = _installed(top, clean, True)
    exact_f = {name for name in exact_all if not os.path.isdir(top/name)}
    exact_d = exact_all - exact_f
    return ((newer_exact - exact_f) | staged[0],
            (newer_dirs - exact_d) | staged[1],
            (newer_files - {module_path(name) for name in exact_f}) | staged[2],
            exact_d)


def _timing_files(names):
    """Install paths of timing files, which only the newer record selects."""
    return [(kit_select.LIBRARY/'liberty'/name).as_posix() for name in sorted(names)]


def _readable(path):
    """True for a regular file (a link to one included) whose bytes can be read; False for a folder or dangling link.

    The type is judged before anything is opened: a pipe would wait for a writer. A device, pipe or socket
    is no installable file, so it makes the inventory fail; so does a regular file that cannot be opened or read.
    """
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False                                  # a dangling link
    if stat.S_ISDIR(mode):
        return False
    if not stat.S_ISREG(mode):
        raise ValueError(f'unsupported special file in the installed tree: {os.fspath(path)}')
    with open(path, 'rb') as stream:                  # a regular file that cannot be read fails the run (OSError)
        stream.read(1)
    return True


def _literal(name):
    """The `fnmatch` pattern that matches exactly `name`."""
    return ''.join('[' + char + ']' if char in '*?[' else char for char in name)


def _matches(patterns, files):
    return {name for name in files if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)}


def _same(first, second):
    return Path(first).resolve() == Path(second).resolve()


def _snapshot(tree, installed):
    """Digest of the source tree, plus the installed tree when it is a different directory."""
    table = digest(tree)
    if _same(installed, tree):
        return table
    return {**{'source/' + k: v for k, v in table.items()},
            **{'installed/' + k: v for k, v in digest(installed, ()).items()}}


def _compare(before, after):
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _check_links(tree, bound=None):
    """Refuse a kit whose links leave the tree `bound` (default `tree`): the check would read some other tree."""
    top = os.path.realpath(bound or tree)
    for base, folders, names in walk(tree):
        for name in (*folders, *names):
            path = os.path.join(base, name)
            if os.path.islink(path) and os.path.commonpath([top, os.path.realpath(path)]) != top:
                raise ValueError(f'link leaves the kit tree: {os.path.relpath(path, tree)}')


def _confine(tree, installed):
    """After a switch or an install: every link of the source and of the installed tree stays inside the copy."""
    _check_links(tree)
    if os.path.islink(installed):
        raise ValueError('the installed root is a link')
    if not _same(installed, tree):
        inside = os.path.commonpath([os.path.realpath(tree), os.path.realpath(installed)]) == os.path.realpath(tree)
        _check_links(installed, tree if inside else installed)


def _explicit(kit_root, five_only):
    """Declared patterns (marker `components` and `inherited` files and installed lists, `five_only`); only matching
    files survive inside a cache folder."""
    names = [name for name in five_only or () if type(name) is str]
    try:
        config = read_marker(kit_root)
        for field in ('components', 'inherited'):
            for item in config.get(field, ()):
                for value in (item.get('files'), item.get('installed')):
                    if type(value) is list:            # a malformed key never hides its sibling
                        names += [name for name in value if type(name) is str]
    except (OSError, ValueError, AttributeError, TypeError):
        pass                                           # a malformed marker is refused later, with its own message
    return names


def _open(tokens, text, states=(0,)):
    """Positions of the `fnmatch` pattern `tokens` that can still match after `text` (a `*` also crosses `/`)."""
    def skipped(states):
        for index, token in enumerate(tokens):
            if token == '*' and index in states:       # a `*` may also match nothing
                states.add(index + 1)
        return states
    states = skipped(set(states))
    for char in text:
        states = skipped({index if tokens[index] == '*' else index + 1
                          for index in states if index < len(tokens)
                          and (tokens[index] == '*' or fnmatch.fnmatchcase(char, tokens[index]))})
    return states


def _in_stem(token):
    """True when `token` matches some character of a module stem: any but `/` and `.`."""
    # the characters of the token and their neighbours hold one member of every non-empty class or negated class
    near = {chr(code) for char in token for code in (ord(char) - 1, ord(char), ord(char) + 1) if 0 <= code <= 0x10ffff}
    return any(fnmatch.fnmatchcase(char, token) for char in near - {'/', '.'})


def _reaches(pattern, folder):
    """True when `pattern` could match a file below the relative `folder`, or the module of bytecode in that cache."""
    tokens = [found.group() for found in re.finditer(r'\[(?=(!?))\1(?=(\]?))\2[^\]]*\]|.', pattern, re.S)]
    if any(index < len(tokens) for index in _open(tokens, folder + '/')):
        return True
    parent, _, name = folder.rpartition('/')
    if name != '__pycache__':
        return False
    # `module_path` maps bytecode of this cache only to `<parent>/<stem>.py`; the stem ends at the first dot.
    states = _open(tokens, parent and parent + '/')
    pending = list(states)
    while pending:                                     # every position that some stem can lead to
        index = pending.pop()
        if index < len(tokens) and (tokens[index] == '*' or _in_stem(tokens[index])):
            found = _open(tokens, '', (index if tokens[index] == '*' else index + 1,)) - states
            states |= found
            pending.extend(found)
    return len(tokens) in _open(tokens, '.py', states)


def _ignored(kit_root, keep=()):
    """`copytree` ignore rule: caches anywhere, version control and build scratch only at the top of the kit.

    A file that a pattern of `keep` names (the glob and module rules of the inventory, also as staged under
    `.staged/<tag>/`) survives inside a cache folder; a cache folder no pattern can reach is never listed.
    """
    def relative(path):
        name = os.path.relpath(path, kit_root).replace(os.sep, '/')
        return name.split('/', 2)[-1] if name.startswith(VARIANTS + '/') else name

    def kept(path):
        name = relative(path)
        if os.path.isdir(path) and not os.path.islink(path):
            return any(_reaches(pattern, name) for pattern in keep) and any(
                kept(os.path.join(path, entry)) for entry in os.listdir(path))
        return bool(_matches(keep, (name, module_path(name))))

    def ignore(folder, names):
        top = os.fspath(folder) == os.fspath(kit_root)
        inside = '__pycache__' in os.path.relpath(folder, kit_root).split(os.sep)
        return [name for name in names if ((name == '__pycache__' or inside) and not kept(os.path.join(folder, name)))
                or (top and name in ('.git', 'build'))]
    return ignore


def _force_remove(top):
    """Remove a tree even when it holds read-only directories."""
    if top is None or not os.path.lexists(top):
        return
    top = Path(top)
    pending = [top]
    while pending:
        folder = pending.pop()
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            os.chmod(folder, 0o700)
            with os.scandir(folder) as entries:
                pending.extend(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
        except OSError:
            pass
    if top.is_symlink() or top.is_file():
        top.unlink(missing_ok=True)
    else:
        shutil.rmtree(top, ignore_errors=True)


def _leftover(path):
    """Return (bytes, entries) still present under `path`, the path itself included."""
    if path is None or not os.path.lexists(path):
        return 0, 0
    size, count = 0, 1

    def unlistable(error):                       # contents unknown: never report a clean directory
        nonlocal count
        count += 1
    for base, folders, names in os.walk(path, onerror=unlistable):
        for name in (*folders, *names):
            count += 1
            try:
                size += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return size, count


def _followed(tree, tag, checks, config):
    """After a switch the source marker itself must name `tag` and keep the entry marker's selectable pair."""
    marker = read_marker(tree)
    ok = marker.get('version') == tag
    checks['source_follows_switch'] = min(checks.get('source_follows_switch', 1), int(ok))
    if not ok:
        raise ValueError(f'switch to {tag} left the source marker at {marker.get("version")!r}')
    if kit_select.selectable(marker, 'kit marker') != kit_select.selectable(config, 'kit marker'):
        raise ValueError('kit marker selectable_versions differ from the config after the switch')


def _run(work, kit_root, newer, older, switch, install, five_only, checks):
    """Fill `checks` (name -> 0 or 1) in order; ValueError is a failed run, LookupError an unsupported kit."""
    tree = Path(work)/'kit'
    if kit_select.parse_version(newer, 'newer version') <= kit_select.parse_version(older, 'older version'):
        raise ValueError('newer version must be later than older version')
    if five_only is not None:
        five_only = tuple(five_only)                      # an iterator is read once, here, then reused
    keep = _explicit(kit_root, five_only)
    shutil.copytree(kit_root, tree, symlinks=True, ignore=_ignored(kit_root, keep))
    _check_links(tree)
    config = read_marker(tree)
    pair = kit_select.selectable(config, 'kit marker')
    if pair is None:
        raise LookupError('the kit marker has no selectable_versions (an installed kit cannot switch versions)')
    entry_tag = config.get('version')
    kit_select.parse_version(entry_tag, 'kit marker version', None)
    if entry_tag not in pair:
        raise ValueError(f'kit marker version {entry_tag!r} is not one of its selectable versions')
    if newer not in pair or older not in pair:
        raise LookupError(f'kit does not offer both {older} and {newer}')
    declared = _declared(tree, config, older, newer)      # the marker's declarations always take part
    if five_only is not None:
        declared = declared + _patterns(list(five_only), 'newer-only declaration')
    if not declared:
        raise ValueError(f'no files are declared as {newer}-only, so the round trip would prove nothing')
    entry = digest(tree)                                  # measured before any switch can repair it
    if not entry:
        raise ValueError('kit tree has no files')
    own_views = install is staged_install
    if own_views and entry_tag in (newer, older):
        _profile(config, tree, entry_tag)                 # the views as received, not as repaired
    switch(tree, newer)
    _followed(tree, newer, checks, config)
    top = Path(install(tree, newer))
    if not top.is_dir():
        raise ValueError(f'install of {newer} produced no directory')
    _confine(tree, top)
    if entry_tag == newer:
        checks['entry_unchanged'] = int(not _compare(entry, digest(tree)))
    before = _snapshot(tree, top)
    newer_all = _installed(top, tree, True)               # links entered; folders included
    newer_exact = {name for name in newer_all if not os.path.isdir(top/name)}      # files only
    newer_dirs = newer_all - newer_exact
    newer_files = {module_path(name) for name in newer_exact}
    orphans = [pattern for pattern in declared if not _matches([pattern], newer_files | newer_exact)]
    if orphans:
        raise ValueError(f'{newer}-only declarations match no installed file: ' + ', '.join(orphans))
    checks['capabilities_clean'] = int(_capabilities_clean(tree))
    profile, newer_cells = _profile(config, top, newer)
    newer_timing = _timing_names(top, profile, newer_cells)
    checks['profile_newer'] = int(profile == kit_select.EULER_V2)
    switch(tree, older)
    _followed(tree, older, checks, config)
    low = Path(install(tree, older))
    if not low.is_dir():
        raise ValueError(f'install of {older} produced no directory')
    _confine(tree, low)
    if entry_tag == older:
        checks['entry_unchanged'] = int(not _compare(entry, digest(tree)))
    profile, older_cells = _profile(config, low, older)
    checks['profile_older'] = int(profile == kit_select.LEGACY)
    patterns = declared + _cell_files(set(newer_cells) - set(older_cells))   # the cells only 5.0 installs, by inventory
    patterns += _timing_files(newer_timing - _timing_names(low, profile, older_cells))   # and its own timing files
    exact_only_f, exact_only_d, module_only, older_dirs_ref = _newer_only(work, kit_root, tree, config, newer, older,
                                                                         switch, install, newer_exact, newer_dirs,
                                                                         newer_files, keep)
    literals = lambda names: [_literal(name) for name in sorted(names)]
    matched = _matches(patterns + literals(exact_only_f | module_only), newer_files | newer_exact)
    middle_all = set(reachable_paths(low, SCRATCH if _same(low, tree) else ()))
    middle_exact = {name for name in middle_all if not os.path.isdir(low/name)}      # files only
    middle_dirs_live = middle_all - middle_exact
    _installed(low, tree)                           # a pipe, socket or device is no installable file on this leg either
    middle_modules = {module_path(name) for name in middle_exact}
    hit_modules = _matches(patterns + literals(module_only), middle_modules)     # judged by compiled files
    hit_files = (_matches(patterns + literals(exact_only_f), middle_exact)
                 | {name for name in middle_exact if module_path(name) in hit_modules})
    # a dir at a 5.0-only file path is a violation only when the older side did not intentionally provide that dir
    hit_dirs = {name for name in middle_dirs_live
                if name in exact_only_d or (name in exact_only_f and name not in older_dirs_ref)}
    norm_decl_hits = {n for n in middle_all
                      if _matches(patterns, {module_path(n)}) and n not in older_dirs_ref}
    hit = hit_files | hit_dirs | norm_decl_hits
    stray = hit | {name for name in matched if os.path.lexists(low/name) and not
                   (os.path.isdir(low/name) and name in older_dirs_ref)}
    kept = [name + '/' for name in middle_exact - stray if not os.path.isdir(low/name)]
    # file and module-path hits can never be excused; only pure directory-only candidates may be
    protected = (_matches(patterns, middle_all)
                 | norm_decl_hits
                 | {name for name in stray if module_path(name) in newer_files})
    stray = {name for name in stray if name in protected
             or not os.path.isdir(low/name) or name not in exact_only_d
             or not any(k.startswith(name + '/') for k in kept)}
    checks['older_has_no_newer_only_files'] = int(bool(middle_exact) and not stray)
    switch(tree, newer)
    _followed(tree, newer, checks, config)
    top = Path(install(tree, newer))
    _confine(tree, top)
    after = _snapshot(tree, top)
    changed = _compare(before, after)
    checks['round_trip_identical'] = int(not changed)
    checks['profile_newer_again'] = int(_profile(config, top, newer)[0] == kit_select.EULER_V2)
    return len(before), len(matched), changed


def run_cold_start(kit_root, *, newer='5.0', older='4.5', switch=staged_switch, install=staged_install,
                   five_only=None, negative_controls=()):
    """Return a validated receipt; PASS only when every check ran and passed on a nonempty kit."""
    started = time.monotonic()
    checks, files, declared, changed, verdict, note, parent = {}, 0, 0, [], 'FAIL', '', None
    try:
        try:
            if not Path(kit_root).is_dir():
                raise ValueError(f'kit root is not a directory: {kit_root}')
            parent = tempfile.mkdtemp(prefix='cold-start-')
            files, declared, changed = _run(parent, kit_root, newer, older, switch, install, five_only, checks)
            failed = sorted(name for name, ok in checks.items() if not ok)
            verdict = 'FAIL' if failed else 'PASS'
            note = 'failed: ' + ', '.join(failed) + ('; changed: ' + ', '.join(changed[:5]) if changed else '') \
                if failed else 'all cold-start checks passed'
        except LookupError as error:
            verdict, note = 'UNSUPPORTED', str(error)
        except Exception as error:     # a receipt is always issued; any other defect is a failed run
            verdict, note = 'FAIL', f'{type(error).__name__}: {error}'
    finally:
        _force_remove(parent)
    leftover, entries = _leftover(parent)
    controls = list(negative_controls)
    if any(type(control) is dict and control.get('passed') is False for control in controls):
        verdict = 'FAIL'                                  # a control that missed its fault is a failed run, not a crash
        note = 'a negative control did not behave as expected: ' + note
    seconds = time.monotonic() - started
    metrics = {'wall_seconds': round(seconds, 3), 'checked_files': files, 'newer_only_files': declared,
               'changed_files': len(changed), 'leftover_bytes': leftover, 'leftover_entries': entries,
               **{'check.' + name: ok for name, ok in checks.items()}}
    if verdict == 'PASS' and (entries or not files or not declared or not set(REQUIRED) <= set(checks)
                              or not all(math.isfinite(v) for v in metrics.values())):
        verdict, note = 'FAIL', 'vacuous or unclean run: ' + note
    receipt = {'schema_version': 1, 'case_id': 'kit.cold_start_ux', 'domain': 'kit', 'verdict': verdict,
               'summary': note, 'metrics': metrics, 'limit_ids': [],
               'levers': [] if verdict == 'PASS' else ['repair the kit tree or its version switch, then rerun'],
               'indistinguishable_candidates': [], 'next_best_probe': None,
               'consumer_gate': CONSUMER_GATE, 'negative_controls': controls}
    return validate_receipt(receipt)
