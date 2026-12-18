#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile, stage, and verify frozen Git shard plans."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
import ast
from collections import deque
from contextlib import contextmanager, nullcontext
import fcntl
import gzip
import hashlib
from importlib.util import resolve_name
import io
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import unicodedata


PLAN_LIMIT = 1024 * 1024
A2_PLAN_LIMIT = 4 * PLAN_LIMIT
OVERLAY_LIMIT = 2 * 1024 * 1024
OVERLAY_PREFIX = 'de' + 'v/'
GIT_ATTRIBUTES = '.' + 'gitattributes'
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
RECORD_DIGEST = re.compile(r'[0-9a-fA-F]{64}')
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9._-]{0,31}')
NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,40}')
HOST = re.compile(r'[a-z0-9][a-z0-9-]{0,62}')
HOLDOUT = re.compile(r'(?<![a-z0-9])holdout(?![a-z0-9])|'
                     r'models(?:/fit(?:/|(?![\w.-]))|\.fit(?:[/.]|(?![\w-])))', re.I)
HEAVY = re.compile(r'''(?:tools/heavy|(?:^|[\s;|&(`"'])heavy)(?=$|[\s;|&()`"'<>])''')
SHELL_PATH_PREFIX = re.compile(r'\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})/')
PATH_TOKEN = re.compile(rf'''(?:{SHELL_PATH_PREFIX.pattern})?[^\s"'\x60;|&()<>$={{}},:]+''')
SHELL_TOKEN = re.compile(
    r'(?P<redirect>&>>?|[0-9]*(?:<<<|<<-?|<>|<&|<|>>|>&|>\||>))'
    r'|(?P<boundary>&&|\|\||\|&|[();|&])'
    r"""|(?P<word>(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.|[^ \t\r\n();<>|&'"\\]++)+)"""
    r'|(?P<invalid>[^ \t\r\n])'
)
PYTHON_COMMAND = re.compile(r'python(?:[23](?:\.[0-9]+)?t?)?')
PYTHON_OPTION = re.compile(r'-[bBdEhiIOPqRsSuvVx]*(?:([cmWX])(.*))?')
PYTHON_MODULE = re.compile(r'[\w-]+(?:\.[\w-]+)*')
MODES = ('public-export', 'dev-overlay')
REGULAR = ('100644', '100755')

PLAN_FIELDS = {'schema_version', 'frozen_sha', 'stage', 'approval', 'input_paths', 'shards'}
SHARD_FIELDS = {'shard', 'name', 'purpose', 'cmd', 'threads', 'mem_gb', 'hours'}
SHARD_OPTIONS = {'priority', 'host', 'export_mode', 'required_paths', 'dev_paths', 'parameters'}
QUEUE_FIELDS = {'name', 'purpose', 'cmd', 'threads', 'mem_gb', 'hours', 'priority', 'host', 'dir'}
RECORD_FIELDS = QUEUE_FIELDS | {
    'key', 'tier', 'frozen_sha', 'archive_sha', 'input_digest', 'tree_sha', 'tools_lock_sha256',
    'stage', 'shard', 'export_mode', 'dev_paths', 'dev_overlay_sha256', 'dev_overlay_archive', 'approval',
}


class Refusal(ValueError):
    """A plan, record, or staging operation cannot be accepted."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise Refusal(f'non-finite JSON number {text!r}')
    return value


def parse_json(data):
    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=unique_object,
                          parse_float=finite_float, parse_constant=finite_float)
    except RecursionError as error:
        raise Refusal('JSON nesting is too deep') from error


def check_depth(value, remaining=24):
    if isinstance(value, (dict, list)):
        if remaining == 0:
            raise Refusal('plan nesting exceeds 24 levels')
        for child in value.values() if isinstance(value, dict) else value:
            check_depth(child, remaining - 1)


def fields(value, required, label, optional=()):
    if not isinstance(value, dict):
        raise Refusal(f'{label} must be a JSON object')
    missing = required - value.keys()
    extra = value.keys() - required - set(optional)
    if missing or extra:
        raise Refusal(f'{label} has missing keys {sorted(missing)} or unknown keys {sorted(extra)}')


def matches(value, pattern, label):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refusal(f'invalid {label}: {value!r}')
    return value


def single_line(value, label):
    if not isinstance(value, str) or not value.strip() or any(char in value for char in '\n\r\0'):
        raise Refusal(f'{label} must be a non-empty single-line string')
    return value


def integer(value, label, minimum, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bounds = f'{minimum}..{maximum}' if maximum is not None else f'at least {minimum}'
        raise Refusal(f'{label} must be an integer {bounds}')


def without_holdout(value, label):
    if isinstance(value, str):
        simplified = re.sub(r'/+(?:\./+)*', '/', value)
        if (HOLDOUT.search(simplified) or HOLDOUT.search(posixpath.normpath(simplified)) or
                any(HOLDOUT.search(posixpath.normpath(token)) for token in PATH_TOKEN.findall(simplified))):
            raise Refusal(f'{label} references holdout or models/fit/')
    elif isinstance(value, dict):
        for key, child in value.items():
            without_holdout(key, label)
            without_holdout(child, label)
    elif isinstance(value, list):
        for child in value:
            without_holdout(child, label)


def relative_path(value, label):
    if (not isinstance(value, str) or '\0' in value or
            any(part in ('', '.', '..') for part in value.split('/'))):
        raise Refusal(f'{label} must be a relative POSIX path without traversal: {value!r}')
    return value


def paths(value, label, *, nonempty=False, unique=False):
    if not isinstance(value, list) or (nonempty and not value):
        raise Refusal(f'{label} must be a {"non-empty " if nonempty else ""}list of paths')
    for path in value:
        relative_path(path, label)
        without_holdout(path, label)
    if unique and len(set(value)) != len(value):
        raise Refusal(f'{label} contains duplicate paths')
    return value


def absolute_path(value, label):
    if (not isinstance(value, str) or not value.startswith('/') or '..' in value.split('/') or
            any(char.isspace() or unicodedata.category(char) == 'Cc' for char in value)):
        raise Refusal(f'{label} must be an absolute POSIX path without traversal, whitespace or control characters')
    return value


def approval(value, frozen_sha):
    fields(value, {'seats'}, 'approval')
    seats = value['seats']
    if not isinstance(seats, list) or len(seats) != 2:
        raise Refusal('approval must contain exactly two ACCEPT seats')
    names = set()
    for seat in seats:
        fields(seat, {'seat', 'verdict', 'sha'}, 'approval seat', {'record_sha256', 'record_path'})
        name = single_line(seat['seat'], 'approval seat name')
        if name != name.strip():
            raise Refusal('approval seat name must not have surrounding whitespace')
        names.add(name.casefold())
        if seat['verdict'] != 'ACCEPT' or seat['sha'] != frozen_sha:
            raise Refusal('each approval seat must ACCEPT frozen_sha')
        if 'record_sha256' in seat:
            matches(seat['record_sha256'], RECORD_DIGEST, 'approval record_sha256')
        if 'record_path' in seat:
            single_line(seat['record_path'], 'approval record_path')
        if 'record_sha256' not in seat and 'record_path' not in seat:
            raise Refusal('each approval seat needs record_sha256 or record_path')
    if len(names) != 2:
        raise Refusal('approval seats must be distinct')


def queue_fields(row, *, max_memory=None):
    name = matches(row['name'], NAME, 'name')
    single_line(row['purpose'], 'purpose')
    single_line(row['cmd'], 'cmd')
    matches(row['host'], HOST, 'host')
    integer(row['priority'], 'priority', 0, 3)
    integer(row['threads'], 'threads', 1, 64)
    integer(row['hours'], 'hours', 1, 24)
    integer(row['mem_gb'], 'mem_gb', 1, max_memory)
    directory = Path(absolute_path(row['dir'], 'dir'))
    if directory.name != name:
        raise Refusal('dir must end with the shard name')


def export_mode(value):
    if value not in MODES:
        raise Refusal(f'invalid export_mode: {value!r}')
    return value


def key_for(stage, shard, digest, priority=2):
    return f'p{priority}:{stage}:{digest[:16]}:{shard}'


def shell_tokens(command):
    for match in SHELL_TOKEN.finditer(command):
        kind = match.lastgroup
        word = match[kind]
        if kind == 'invalid':
            raise Refusal('cmd contains an unclosed quote or trailing escape')
        if kind == 'word' and any(char in word for char in "'\"\\"):
            word, = shlex.split(word)
        yield kind, word


def shell_arguments(tokens):
    # A redirection and its target are shell syntax, even between Python options.
    arguments = []
    redirect_target = False
    for kind, word in tokens:
        if kind == 'boundary':
            if arguments:
                yield arguments
            arguments = []
            redirect_target = False
        elif kind == 'redirect':
            redirect_target = True
        elif redirect_target:
            redirect_target = False
        else:
            arguments.append(word)
    if arguments:
        yield arguments


def unittest_discovery_start(words):
    # Match the unittest discovery grammar, including positional overrides,
    # abbreviated long options, and clustered short options.
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument('-s', '--start-directory', dest='start')
    parser.add_argument('-p', '--pattern', dest='pattern')
    parser.add_argument('-t', '--top-level-directory', dest='top')
    parser.add_argument('-k')
    parser.add_argument('--durations', type=int)
    parser.add_argument('--locals', action='store_true')
    for short, long in (('-v', '--verbose'), ('-q', '--quiet'), ('-f', '--failfast'),
                        ('-c', '--catch'), ('-b', '--buffer'), ('-h', '--help')):
        parser.add_argument(short, long, action='store_true')
    for name in ('start', 'pattern', 'top'):
        parser.add_argument(name, nargs='?', default=argparse.SUPPRESS)
    try:
        args, _ = parser.parse_known_args(words)
    except argparse.ArgumentError:
        return None
    return args.start


def unittest_selectors(words):
    options = True
    remaining = iter(words)
    for word in remaining:
        if options and word == '--':
            options = False
        elif options and word.startswith('-'):
            if word == '--durations' or re.fullmatch(r'-[vqfcb]*k', word):
                next(remaining, None)
        elif PYTHON_MODULE.fullmatch(word):
            yield word, 'selector'


def literal_argument(call, index, name):
    node = (call.args[index] if len(call.args) > index
            else next((arg.value for arg in call.keywords if arg.arg == name), None))
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ''


def inline_imports(code):
    try:
        tree = ast.parse(code)
    except (SyntaxError, RecursionError) as error:
        raise Refusal('cmd contains invalid Python for -c') from error
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                yield node.module
            prefix = f'{node.module}.' if node.module else ''
            yield from (prefix + alias.name for alias in node.names if alias.name != '*')
        elif isinstance(node, ast.Call):
            func = node.func
            is_builtin = isinstance(func, ast.Name) and func.id == '__import__'
            is_import_module = (isinstance(func, ast.Attribute) and func.attr == 'import_module'
                                and isinstance(func.value, ast.Name) and func.value.id == 'importlib')
            if is_builtin or is_import_module:
                target = literal_argument(node, 0, 'name')
                if is_import_module and target.startswith('.'):
                    package = literal_argument(node, 1, 'package')
                    try:
                        target = resolve_name(target, package)
                    except ImportError:
                        target = package
                if PYTHON_MODULE.fullmatch(target):
                    yield target


def python_module_arguments(words, inline_code=None):
    words = iter(words)
    for word in words:
        if not PYTHON_COMMAND.fullmatch(posixpath.basename(word)):
            continue
        # Python consumes options up to its script, -c command, or -m module.
        for option in words:
            if option == '--check-hash-based-pycs':
                next(words, None)
                continue
            match = PYTHON_OPTION.fullmatch(option)
            if not match or option == '-':
                break
            action, argument = match.groups()
            if action == 'c':
                code = argument or next(words, None)
                if code is None:
                    raise Refusal('cmd is missing Python code for -c')
                if inline_code is not None:
                    inline_code.add(code)
                yield from ((module, 'import') for module in inline_imports(code))
                return
            if action == 'm':
                argument = argument or next(words, '')
                if PYTHON_MODULE.fullmatch(argument):
                    yield argument, 'module'
                    if argument in ('unittest', 'unittest.__main__'):
                        args = list(words)
                        if args and args[0].lower() == 'discover':
                            if start := unittest_discovery_start(args[1:]):
                                yield start, 'discovery'
                        else:
                            yield from unittest_selectors(args)
                break
            if action in ('W', 'X') and not argument:
                next(words, None)


def python_targets(tokens, inline_code=None):
    for arguments in shell_arguments(tokens):
        yield from python_module_arguments(arguments, inline_code)


def command_paths(command, directory, entries):
    # Inspect both the literal command (including quoted scripts) and shell words.
    without_holdout(command, 'cmd')
    if HEAVY.search(command):
        raise Refusal('cmd references tools/heavy or standalone heavy')
    words = list(shell_tokens(command))
    tokens = set(PATH_TOKEN.findall(command))
    inline_code = set()
    targets = set(python_targets(words, inline_code))
    for _, word in words:
        without_holdout(word, 'cmd')
        parts = PATH_TOKEN.findall(word)
        tokens.update(parts)
        # A quoted shell script can launch Python, but a Python argument is already parsed.
        if word not in inline_code and any(char.isspace() for char in word):
            try:
                quoted = list(shell_tokens(word))
            except Refusal:
                quoted = [('word', part) for part in parts]
            targets.update(python_targets(quoted))
        tokens.add(word)
        _, equals, value = word.partition('=')
        if equals:
            tokens.add(value)

    tokens.update(value for value, kind in targets if kind == 'discovery')
    candidates = set()
    stage_prefix = posixpath.normpath(directory).strip('/') + '/'
    for token in tokens:
        if prefix := SHELL_PATH_PREFIX.match(token):
            token = token[prefix.end():].lstrip('/')
        normalized = posixpath.normpath(token)
        absolute = normalized.startswith('/')
        path = normalized.lstrip('/')
        while path.startswith('../'):
            path = path[3:]
        if path in ('', '.', '..'):
            continue
        in_stage = absolute and path.startswith(stage_prefix)
        candidate = path[len(stage_prefix):] if in_stage else path
        without_holdout(path, 'cmd')
        if HEAVY.search(path) or HEAVY.search(candidate):
            raise Refusal('cmd references tools/heavy or standalone heavy')
        if in_stage or not absolute:
            candidates.add(candidate)

    for module, kind in sorted(targets):
        if kind == 'discovery':
            # Unittest tries a literal directory before importing a name.
            if not PYTHON_MODULE.fullmatch(module) or entries.get(module, (None, None))[0] == '040000':
                continue
        path = module.replace('.', '/')
        without_holdout(path, 'cmd')
        package = Path(path)
        prefixes = [parent.as_posix() for parent in (package, *package.parents) if parent.parts]
        possible = {f'{prefix}/__init__.py' for prefix in prefixes}
        if kind in ('selector', 'import'):
            possible.update(f'{prefix}.py' for prefix in prefixes)
            if kind == 'import':
                possible.update(prefix for prefix in prefixes if entries.get(prefix, (None, None))[0] == '040000')
        elif kind == 'module':
            possible.update((f'{path}.py', f'{path}/__main__.py'))
        else:
            if entries.get(path, (None, None))[0] == '040000':
                possible.add(path)
            if f'{path}/__init__.py' not in entries:
                possible.add(f'{path}.py')
        candidates.update(name for name in possible if name in entries)
    return candidates


class Repository:
    """Read objects without applying mutable Git attributes or replacement refs."""

    def __init__(self, repo, metadata):
        self.repo = repo
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ATTR_NOSYSTEM='1', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1')
        objects = os.fsdecode(self.run('rev-parse', '--path-format=absolute', '--git-path', 'objects').rstrip(b'\n'))
        self.run('init', '--bare', '--quiet', '--template=', '--object-format=sha1', str(metadata))
        self.env.update(GIT_DIR=str(metadata), GIT_OBJECT_DIRECTORY=objects)
        self.snapshots = {}

    def command(self, *args):
        return ['git', '-C', self.repo, '-c', f'core.attributesFile={os.devnull}', *args]

    def run(self, *args, data=None):
        result = subprocess.run(self.command(*args), input=data, capture_output=True, env=self.env, check=False)
        if result.returncode or result.stderr:
            stderr = result.stderr.decode('utf-8', errors='replace').strip()
            raise Refusal(f'git {args[0]} failed: {stderr or result.returncode}')
        return result.stdout

    def snapshot(self, sha):
        matches(sha, SHA, 'frozen_sha')
        if sha not in self.snapshots:
            self.snapshots[sha] = Snapshot(self, sha)
        return self.snapshots[sha]


class Snapshot:
    def __init__(self, repo, sha):
        self.repo = repo
        self.sha = sha
        if self.repo.run('rev-parse', '--verify', f'{sha}^{{commit}}').decode().strip() != sha:
            raise Refusal('frozen_sha must identify the commit object itself')
        self.tree_sha = self.repo.run('rev-parse', f'{sha}^{{tree}}').decode().strip()
        self.entries = {}
        for entry in self.repo.run('ls-tree', '-rtz', '--full-tree', sha).split(b'\0'):
            if entry:
                info, name = entry.split(b'\t', 1)
                mode, _, oid = info.decode().split()
                self.entries[os.fsdecode(name)] = (mode, oid)
        if GIT_ATTRIBUTES in self.entries:
            # Check the frozen source file rather than any copy in the checkout.
            self.blob(GIT_ATTRIBUTES)
        self.attributes = {}
        self.lock_digest = None

    def regular(self, path):
        mode, oid = self.entries.get(path, (None, None))
        if mode not in REGULAR:
            raise Refusal(f'{path!r} is missing or is not a regular blob in frozen_sha')
        return mode, oid

    def blob(self, path):
        self.regular(path)
        return self.repo.run('show', f'{self.sha}:{path}')

    def tools_lock(self):
        if self.lock_digest is None:
            self.lock_digest = sha256(self.blob('env/tools.lock.json'))
        return self.lock_digest

    def ignored(self, names):
        queries = {}
        for name in names:
            # Directory exclusions prune their descendants in git archive.
            parts = name.rstrip('/').split('/')
            ancestors = {'/'.join(parts[:index]) + '/' for index in range(1, len(parts))}
            mode, _ = self.entries.get(name, (None, None))
            if mode == '040000' or mode is None:
                ancestors.add(name.rstrip('/') + '/')
            queries[name] = ancestors | {name}

        missing = sorted({path for group in queries.values() for path in group} - self.attributes.keys())
        if missing:
            stdin = b''.join(os.fsencode(path) + b'\0' for path in missing)
            result = self.repo.run('check-attr', f'--source={self.sha}', '-z', '--stdin', 'export-ignore', data=stdin)
            columns = result.split(b'\0')[:-1]
            if len(columns) != 3 * len(missing):
                raise Refusal('git check-attr returned an incomplete response')
            for path, attribute, value in zip(columns[::3], columns[1::3], columns[2::3]):
                if attribute != b'export-ignore':
                    raise Refusal('git check-attr returned an unexpected attribute')
                self.attributes[os.fsdecode(path)] = value == b'set'
        return sorted(name for name, group in queries.items() if any(self.attributes[path] for path in group))

    def overlay(self, mode, dev_paths):
        paths(dev_paths, 'dev_paths', nonempty=(mode == 'dev-overlay'))
        if mode == 'public-export':
            if dev_paths:
                raise Refusal('public-export does not allow dev_paths')
            return {}

        members = {}
        total = 0
        for path in sorted(set(dev_paths)):
            if not path.startswith(OVERLAY_PREFIX):
                raise Refusal(f'dev_paths entry must be under {OVERLAY_PREFIX}: {path!r}')
            mode, oid = self.regular(path)
            size = int(self.repo.run('cat-file', '-s', oid))
            total += size
            if total > OVERLAY_LIMIT:
                raise Refusal('dev_paths exceed 2 MiB uncompressed')
            data = self.blob(path)
            members[path] = (data, mode)
        return members

    def check_paths(self, row, required, overlay):
        commands = command_paths(row['cmd'], row['dir'], self.entries)
        for path in self.ignored(set(required) - overlay.keys()):
            raise Refusal(f'required_paths entry {path!r} is export-ignored')
        available = set(overlay)
        for path in overlay:
            available.update(parent.as_posix() for parent in Path(path).parents)
        for path in self.ignored(commands - available):
            raise Refusal(f'cmd references export-ignored path {path!r}')


def overlay_digest(members):
    if members:
        return sha256(canonical([(path, sha256(members[path][0])) for path in sorted(members)]))
    return None


def load_plan(path):
    with path.open('rb') as stream:
        data = stream.read(A2_PLAN_LIMIT + 1)
    if len(data) > A2_PLAN_LIMIT:
        raise Refusal('plan exceeds 4 MiB')
    try:
        plan = parse_json(data)
    except ValueError as exc:
        if len(data) > PLAN_LIMIT:
            raise Refusal('plan exceeds 1 MiB') from exc
        raise
    # A2 can emit one self-contained command per logical sweep shard.
    if len(data) > PLAN_LIMIT and (not isinstance(plan, dict) or plan.get('stage') != 'sram-a2'):
        raise Refusal('plan exceeds 1 MiB')
    check_depth(plan)
    fields(plan, PLAN_FIELDS, 'plan')
    integer(plan['schema_version'], 'schema_version', 1, 1)
    matches(plan['frozen_sha'], SHA, 'frozen_sha')
    matches(plan['stage'], IDENTIFIER, 'stage')
    approval(plan['approval'], plan['frozen_sha'])
    paths(plan['input_paths'], 'input_paths', nonempty=True, unique=True)
    if not isinstance(plan['shards'], list) or not plan['shards']:
        raise Refusal('shards must be a non-empty list')
    return plan


def compile_rows(args, repo):
    plan = load_plan(args.plan)
    work_root = Path(absolute_path(args.work_root, '--work-root'))
    snapshot = repo.snapshot(plan['frozen_sha'])
    identity = {
        'tree_sha': snapshot.tree_sha,
        'tools_lock_sha256': snapshot.tools_lock(),
        'input_files': {path: sha256(snapshot.blob(path)) for path in plan['input_paths']},
    }
    rows, archives = [], {}
    names, shards = set(), set()
    for raw in plan['shards']:
        fields(raw, SHARD_FIELDS, 'shard', SHARD_OPTIONS)
        shard = matches(raw['shard'], IDENTIFIER, 'shard')
        name = matches(raw['name'], NAME, 'name')
        if shard in shards or name in names:
            raise Refusal(f'duplicate shard or name: {shard!r}, {name!r}')
        shards.add(shard)
        names.add(name)

        row = {field: raw[field] for field in SHARD_FIELDS}
        row.update(priority=raw.get('priority', 2), host=raw.get('host', 'any'), dir=str(work_root / name))
        queue_fields(row, max_memory=256)
        mode = export_mode(raw.get('export_mode', 'public-export'))
        required = paths(raw.get('required_paths', []), 'required_paths')
        parameters = raw.get('parameters', {})
        if not isinstance(parameters, dict):
            raise Refusal('parameters must be a JSON object')
        without_holdout(parameters, 'parameters')

        if mode == 'dev-overlay' and args.overlay_dir is None:
            raise Refusal('dev-overlay requires --overlay-dir')
        overlay = snapshot.overlay(mode, raw.get('dev_paths', []))
        snapshot.check_paths(row, required, overlay)
        digest = overlay_digest(overlay)
        archive = None
        if digest is not None:
            archive = args.overlay_dir / f'{digest}.tar.gz'
            archives[archive] = overlay
        input_digest = sha256(canonical(dict(identity, export_mode=mode, dev_overlay_sha256=digest,
                                            parameters=parameters)))
        priority = row['priority']
        row.update(key=key_for(plan['stage'], shard, input_digest, priority), tier=f'P{priority}',
                   frozen_sha=snapshot.sha,
                   archive_sha=snapshot.sha, input_digest=input_digest, tree_sha=snapshot.tree_sha,
                   tools_lock_sha256=identity['tools_lock_sha256'], stage=plan['stage'], export_mode=mode,
                   dev_paths=sorted(overlay), dev_overlay_sha256=digest,
                   dev_overlay_archive=str(archive) if archive is not None else None, approval=plan['approval'])
        rows.append(row)

    return sorted(rows, key=lambda row: (row['stage'], row['shard'])), archives


def jsonl_lines(data):
    for number, line in enumerate(data.split(b'\n'), 1):
        if line.strip() and not line.lstrip().startswith(b'#'):
            try:
                row = parse_json(line)
                if not isinstance(row, dict):
                    raise Refusal('expected a JSON object')
            except (ValueError, OSError) as error:
                raise Refusal(f'line {number}: {error}') from error
            yield number, row


def shard_identity(row):
    return row['stage'], row['shard'], row['input_digest']


def append_rows(existing, rows, repo):
    by_key, names, identities = {}, set(), set()
    for row in verified_rows(existing, repo):
        by_key[row['key']] = canonical(row)
        names.add(row['name'])
        identities.add(shard_identity(row))

    new_lines = []
    for row in rows:
        key, name = row['key'], row['name']
        identity = shard_identity(row)
        line = canonical(row)
        if key in by_key:
            if line != by_key[key]:
                raise Refusal(f'key {key!r} already exists with a different record')
        elif identity in identities:
            raise Refusal(f'duplicate logical shard: {identity!r}')
        elif name in names:
            raise Refusal(f'name {name!r} already exists under a different key')
        else:
            new_lines.append(line + b'\n')
            by_key[key] = line
            names.add(name)
            identities.add(identity)
    if new_lines and existing and not existing.endswith(b'\n'):
        existing += b'\n'
    return existing + b''.join(new_lines), len(new_lines)


@contextmanager
def output_lock(directory):
    # Serialize read/replace against other invocations without a persistent lock file.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def atomic_file(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.shard-plan-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            yield stream
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def write_overlay(path, members):
    with atomic_file(path) as stream:
        with gzip.GzipFile(filename='', mode='wb', fileobj=stream, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w|', format=tarfile.PAX_FORMAT,
                              encoding='utf-8') as archive:
                for name, (data, _) in sorted(members.items()):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    # The archive identity binds blob bytes; stage restores Git's executable bit.
                    info.mode = 0o644
                    archive.addfile(info, io.BytesIO(data))


def compile_plan(args, repo):
    rows, archives = compile_rows(args, repo)
    if any(path.resolve() == args.out.resolve() for path in archives):
        raise Refusal('--out must not be an overlay archive')
    with nullcontext() if args.dry_run else output_lock(args.out.parent):
        existing = b''
        output_exists = args.out.exists()
        if args.append and output_exists:
            existing = args.out.read_bytes()
        contents, added = append_rows(existing, rows, repo)
        if args.dry_run:
            print(canonical({'shards': len(rows), 'added': added, 'overlays': len(archives)}).decode())
            return
        write_output = not args.append or added or not output_exists
        with atomic_file(args.out) if write_output else nullcontext() as stream:
            if stream is not None:
                stream.write(contents)
            for path, members in sorted(archives.items()):
                path.parent.mkdir(parents=True, exist_ok=True)
                write_overlay(path, members)


def ready_destination(dest):
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise Refusal('--dest must be absent or an empty directory and cannot be a symlink')


def check_archive_links(links):
    # Resolve links within the archive namespace. A path that climbs above its
    # root can change meaning when the staging directory is renamed.
    for name, link in links.items():
        if not link or posixpath.isabs(link):
            raise Refusal(f'unsafe archive symlink {name!r} -> {link!r}')
    for name in links:
        pending = deque(name.split('/'))
        resolved = []
        followed = 0
        while pending:
            part = pending.popleft()
            if part in ('', '.'):
                continue
            if part == '..':
                if not resolved:
                    raise Refusal(f'unsafe archive symlink {name!r} escapes the staged tree')
                resolved.pop()
                continue
            resolved.append(part)
            link = links.get('/'.join(resolved))
            if link is not None:
                followed += 1
                if followed > 40:
                    raise Refusal(f'unsafe archive symlink {name!r} has too many link traversals')
                resolved.pop()
                pending.extendleft(reversed(link.split('/')))


def extract_archive(snapshot, root):
    seen, links = set(), {}
    repo = snapshot.repo
    with tempfile.TemporaryFile(dir=root.parent) as errors:
        with subprocess.Popen(repo.command('archive', '--format=tar', snapshot.sha), env=repo.env,
                              stdout=subprocess.PIPE, stderr=errors) as process:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                for member in archive:
                    name = relative_path(member.name, 'archive member')
                    if name in seen:
                        raise Refusal(f'duplicate archive member {name!r}')
                    seen.add(name)
                    target = root / name
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif member.isreg():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.extractfile(member) as source, target.open('xb') as stream:
                            shutil.copyfileobj(source, stream)
                        target.chmod(0o755 if member.mode & 0o111 else 0o644)
                    elif member.issym():
                        links[name] = member.linkname
                    else:
                        raise Refusal(f'unsupported archive member type for {name!r}')
            # Drain tar padding and examine Git's exit status before publishing.
            while process.stdout.read(65536):
                pass
            status = process.wait()
        errors.seek(0)
        stderr = errors.read().decode('utf-8', errors='replace').strip()
        if status or stderr:
            raise Refusal(f'git archive failed: {stderr or status}')

    check_archive_links(links)
    # Write links after preparing all other paths so extraction never follows them.
    for name in links:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
    for name, link in links.items():
        (root / name).symlink_to(link)
    ignored = snapshot.ignored(seen)
    if ignored:
        raise Refusal(f'git archive contains export-ignored path {ignored[0]!r}')


def apply_overlay(root, snapshot, members):
    for path, (data, mode) in members.items():
        target = root / path
        if target.is_symlink() or any((root / parent).is_symlink() for parent in Path(path).parents):
            raise Refusal(f'overlay path traverses an archive symlink: {path!r}')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if mode == '100755' else 0o644)
        if sha256(target.read_bytes()) != sha256(data):
            raise Refusal(f'overlay verification failed for {path!r}')
    receipt = {'frozen_sha': snapshot.sha, 'tree_sha': snapshot.tree_sha, 'export_mode': 'dev-overlay',
               'dev_paths': sorted(members), 'dev_overlay_sha256': overlay_digest(members)}
    with (root / '.staging-receipt.json').open('xb') as stream:
        stream.write(canonical(receipt) + b'\n')


def stage_tree(args, repo):
    ready_destination(args.dest)
    snapshot = repo.snapshot(args.sha)
    members = snapshot.overlay(args.mode, args.dev_path)
    with tempfile.TemporaryDirectory(dir=args.dest.parent, prefix='.shard-stage-') as temporary:
        root = Path(temporary).resolve() / 'tree'
        root.mkdir()
        extract_archive(snapshot, root)
        if members:
            apply_overlay(root, snapshot, members)
        ready_destination(args.dest)
        os.replace(root, args.dest)


def verify_row(row, repo):
    fields(row, RECORD_FIELDS, 'record')
    queue_fields(row)
    priority = row['priority']
    if row['tier'] != f'P{priority}':
        raise Refusal('tier must match priority')
    stage = matches(row['stage'], IDENTIFIER, 'stage')
    shard = matches(row['shard'], IDENTIFIER, 'shard')
    digest = matches(row['input_digest'], DIGEST, 'input_digest')
    if row['key'] != key_for(stage, shard, digest, priority):
        raise Refusal('key does not match priority, stage, input_digest and shard')
    sha = matches(row['frozen_sha'], SHA, 'frozen_sha')
    if row['archive_sha'] != sha:
        raise Refusal('archive_sha must equal frozen_sha')
    approval(row['approval'], sha)
    snapshot = repo.snapshot(sha)
    if row['tree_sha'] != snapshot.tree_sha or row['tools_lock_sha256'] != snapshot.tools_lock():
        raise Refusal('tree_sha or tools_lock_sha256 differs from frozen_sha')
    mode = export_mode(row['export_mode'])
    members = snapshot.overlay(mode, row['dev_paths'])
    expected = overlay_digest(members)
    if row['dev_overlay_sha256'] != expected:
        raise Refusal('dev_overlay_sha256 differs from frozen dev_paths')
    archive = row['dev_overlay_archive']
    if expected is None:
        if archive is not None:
            raise Refusal('public-export cannot have a dev_overlay_archive')
    elif Path(single_line(archive, 'dev_overlay_archive')).name != f'{expected}.tar.gz':
        raise Refusal('dev_overlay_archive must be named for dev_overlay_sha256')
    snapshot.check_paths(row, [], members)


def verified_rows(data, repo):
    keys, names, identities = set(), set(), set()
    for number, row in jsonl_lines(data):
        try:
            verify_row(row, repo)
            key, name = row['key'], row['name']
            identity = shard_identity(row)
            if identity in identities and key not in keys:
                raise Refusal(f'duplicate logical shard: {identity!r}')
            if key in keys or name in names:
                raise Refusal(f'duplicate key or name: {key!r}, {name!r}')
            keys.add(key)
            names.add(name)
            identities.add(identity)
        except (ValueError, OSError) as error:
            raise Refusal(f'line {number}: {error}') from error
        yield row


def verify_jsonl(args, repo):
    for _ in verified_rows(args.jsonl.read_bytes(), repo):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subcommands = parser.add_subparsers(dest='subcommand', required=True)
    compile_cli = subcommands.add_parser('compile', allow_abbrev=False, help='compile a plan to JSONL')
    stage_cli = subcommands.add_parser('stage', allow_abbrev=False, help='stage a frozen tree')
    verify_cli = subcommands.add_parser('verify', allow_abbrev=False, help='validate compiled JSONL')
    for subcommand in (compile_cli, stage_cli, verify_cli):
        subcommand.add_argument('--repo', required=True)
    compile_cli.add_argument('--plan', type=Path, required=True)
    compile_cli.add_argument('--out', type=Path, required=True)
    compile_cli.add_argument('--work-root', required=True)
    compile_cli.add_argument('--overlay-dir', type=Path)
    compile_cli.add_argument('--append', action='store_true')
    compile_cli.add_argument('--dry-run', action='store_true')
    stage_cli.add_argument('--sha', required=True)
    stage_cli.add_argument('--dest', type=Path, required=True)
    stage_cli.add_argument('--mode', choices=MODES, required=True)
    stage_cli.add_argument('--dev-path', action='append', default=[])
    verify_cli.add_argument('--jsonl', type=Path, required=True)
    args = parser.parse_args(argv)
    run = {'compile': compile_plan, 'stage': stage_tree, 'verify': verify_jsonl}[args.subcommand]
    try:
        with tempfile.TemporaryDirectory(prefix='shard-git-') as temporary:
            run(args, Repository(args.repo, Path(temporary) / 'git'))
    except (ValueError, OSError, RuntimeError, tarfile.TarError) as error:
        print(f'{args.subcommand}: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
