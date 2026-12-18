#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Validate paths and JSON, publish files through directory descriptors and run ngspice."""
import sys

sys.dont_write_bytecode = True

from env.python_requirement import require_python

require_python()

import ast
from contextlib import contextmanager
import ctypes
import errno
import grp
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import stat
import struct
import subprocess
from time import perf_counter
from uuid import uuid4


OVERFLOW_UID = 65534
RENAME_NOREPLACE = 1
MAX_JSON_DEPTH = 999
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SEARCH_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
ACL_HEADER = struct.Struct('<I')
ACL_ENTRY = struct.Struct('<HHI')
SENSITIVE_JSON = re.compile(r'receipt|manifest|(?<![a-z])kit(?![a-z])', re.IGNORECASE)
COMPREHENSIONS = (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)
ROOT = Path(__file__).resolve().parents[1]
THREAD_ENV = {"OMP_NUM_THREADS": "1", "OMP_THREAD_LIMIT": "1", "OPENBLAS_NUM_THREADS": "1"}
SPICE_TIMEOUT_SECONDS = 120
SIM_ERROR = re.compile(
    r"^\s*(?:error\b|fatal\b)|unrecognized parameter|no such (?:parameter|vector)"
    r"|timestep too small|simulation interrupted|singular matrix|iteration limit",
    re.IGNORECASE | re.MULTILINE,
)


def safe_path(path, *, allow_missing=False):
    """Return the normalized absolute path after checking both spellings."""
    lexical = Path(path).absolute()
    lexical = Path('/' + str(lexical).lstrip('/'))
    normalized = Path(os.path.normpath(lexical))
    for spelling in (lexical, normalized):
        missing = False
        for component in (*reversed(spelling.parents), spelling):
            try:
                info = component.lstat()
            except FileNotFoundError:
                if not allow_missing or component.name == '..':
                    raise
                missing = True
                continue
            if missing or stat.S_ISLNK(info.st_mode):
                raise ValueError(f'Unsafe path component: {component}')
    if lexical.resolve(strict=not allow_missing) != normalized:
        raise ValueError(f'Path differs from its resolved spelling: {lexical}')
    return normalized


def _check_json_depth(value):
    # The decoder's recursion limit differs across Python versions.
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if not isinstance(value, (dict, list)):
            continue
        if depth > MAX_JSON_DEPTH:
            raise ValueError(f'nesting exceeds {MAX_JSON_DEPTH} levels')
        children = value.values() if isinstance(value, dict) else value
        stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))


def parse_strict_json(raw: bytes, label: str):
    """Parse JSON while rejecting ambiguous keys and non-finite numbers."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate key {key!r}')
            result[key] = value
        return result

    def reject_constant(token):
        raise ValueError(f'non-standard constant {token}')

    def finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError(f'non-finite number {token}')
        return value

    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant,
                           parse_float=finite_float)
        _check_json_depth(value)
    except (ValueError, RecursionError) as error:
        raise ValueError(f'{label}: invalid JSON ({error})') from error
    return value


def canonical_json(value) -> bytes:
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def require_int(value, label, *, minimum=None, maximum=None):
    if type(value) is not int:
        raise ValueError(f'{label}: expected an integer')
    if minimum is not None and value < minimum:
        raise ValueError(f'{label}: must be at least {minimum}')
    if maximum is not None and value > maximum:
        raise ValueError(f'{label}: must be at most {maximum}')
    return value


def _private_group(uid, gid):
    if uid == gid:
        return True
    try:
        user = pwd.getpwuid(uid)
        group = grp.getgrgid(gid)
        primary_members = {entry.pw_name for entry in pwd.getpwall() if entry.pw_gid == gid}
    except (KeyError, OSError):
        return False
    return primary_members.union(group.gr_mem) == {user.pw_name}


def _check_acl(fd, kind, mode, group_is_private):
    attribute = f'system.posix_acl_{kind}'
    try:
        acl = os.getxattr(fd, attribute)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.EOPNOTSUPP):
            return
        raise ValueError(f'Cannot verify {attribute}') from error

    entries = acl[ACL_HEADER.size:]
    if acl[:ACL_HEADER.size] != ACL_HEADER.pack(2) or len(entries) % ACL_ENTRY.size:
        raise ValueError(f'Malformed {attribute}')
    entries = list(ACL_ENTRY.iter_unpack(entries))
    if tuple(tag for tag, _, _ in entries) not in ((1, 4, 32), (1, 4, 16, 32)):
        raise ValueError(f'Malformed or named entries in {attribute}')
    if any(perm > 7 or identity != 0xffffffff for _, perm, identity in entries):
        raise ValueError(f'Malformed {attribute}')

    user, group, *mask, other = (perm for _, perm, _ in entries)
    effective_group = group if not mask else group & mask[0]
    if other & 2 or (effective_group & 2 and not group_is_private):
        raise ValueError(f'Non-owner write access in {attribute}')
    if kind == 'access' and (user, mask[0] if mask else group, other) != (
            (mode >> 6) & 7, (mode >> 3) & 7, mode & 7):
        raise ValueError(f'{attribute} disagrees with directory mode')


def private_parent(fd):
    """Require a directory writable only by its owning user."""
    info = os.fstat(fd)
    mode = info.st_mode
    if (not stat.S_ISDIR(mode) or info.st_uid == OVERFLOW_UID or info.st_uid != os.geteuid()
            or not mode & stat.S_IWUSR or mode & stat.S_IWOTH):
        raise ValueError('Unsafe publication parent owner or mode')
    group_is_private = _private_group(info.st_uid, info.st_gid)
    if mode & stat.S_IWGRP and not group_is_private:
        raise ValueError('Publication parent group can write and is not private')
    for kind in ('access', 'default'):
        _check_acl(fd, kind, mode, group_is_private)


def _entry_name(name):
    name = os.fsencode(name)
    if name in (b'', b'.', b'..') or b'/' in name or b'\0' in name:
        raise ValueError('Expected a single directory entry name')
    return name


def atomic_publish_dir(parent_fd, staged_name, out_name):
    """Rename a staged directory without replacing any destination entry."""
    staged = _entry_name(staged_name)
    out = _entry_name(out_name)
    private_parent(parent_fd)
    if not stat.S_ISDIR(os.stat(staged, dir_fd=parent_fd, follow_symlinks=False).st_mode):
        raise ValueError('Staged entry must be a directory')
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(parent_fd, staged, parent_fd, out, RENAME_NOREPLACE):
        error = ctypes.get_errno()
        if error in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(error, os.strerror(error), out_name)
        raise OSError(error, os.strerror(error), out_name)


@contextmanager
def _open_directory(path):
    path = path.absolute()
    fd = os.open(path.anchor, SEARCH_FLAGS)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, SEARCH_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        directory = os.open(path.name or '.', DIRECTORY_FLAGS, dir_fd=fd)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(fd)


def atomic_write_file(path, data):
    """Write bytes privately and atomically replace a regular file."""
    path = safe_path(path, allow_missing=True)
    if not path.name:
        raise ValueError('Expected an output file name')
    with _open_directory(path.parent) as parent_fd:
        private_parent(parent_fd)
        try:
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Output entry must be a regular file: {path.name}')
        prefix = '.stage-' if not path.name.startswith('.stage-') else '.replace-'
        staged = f'{prefix}{uuid4().hex}'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(staged, flags, 0o600, dir_fd=parent_fd)
        try:
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            os.unlink(staged, dir_fd=parent_fd)
            raise


def sha256_tree(root_path):
    """Hash relative names, directories and regular file bytes without following links."""
    digest = hashlib.sha256()

    def visit(directory_fd, prefix):
        for name in sorted(map(os.fsencode, os.listdir(directory_fd))):
            relative = prefix + name
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                digest.update(b'D' + relative + b'\0')
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_fd)
                try:
                    if not os.path.samestat(info, os.fstat(child)):
                        raise ValueError(f'Tree entry changed during traversal: {os.fsdecode(relative)}')
                    visit(child, relative + b'/')
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=directory_fd), 'rb') as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise ValueError(f'Tree entry changed during traversal: {os.fsdecode(relative)}')
                    digest.update(b'F' + relative + b'\0' + hashlib.file_digest(stream, 'sha256').digest())
            else:
                raise ValueError(f'Symlink or special tree entry: {os.fsdecode(relative)}')

    with _open_directory(safe_path(root_path)) as fd:
        visit(fd, b'')
    return digest.hexdigest()


def _sensitive_input(node):
    for part in ast.walk(node):
        if isinstance(part, ast.Name):
            name = part.id
        elif isinstance(part, ast.Attribute):
            name = part.attr
        elif isinstance(part, ast.Constant) and isinstance(part.value, str):
            name = part.value
        else:
            continue
        if SENSITIVE_JSON.search(name):
            return True
    return False


def _assignment_targets(node):
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
        return (node.target,)
    return ()


def _target_names(targets):
    return {node.id for target in targets for node in ast.walk(target)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}


def _inspects_returncode(expression, run, processes, statuses, resolve, *, uses_value=True, propagates=False):
    if (isinstance(expression, ast.Call) and isinstance(expression.func, ast.Attribute)
            and expression.func.attr == 'check_returncode'):
        receiver = expression.func.value
    elif uses_value and isinstance(expression, ast.Attribute) and expression.attr == 'returncode':
        receiver = expression.value
    else:
        receiver = None
    if receiver is run or (isinstance(receiver, ast.Name) and receiver.id in processes):
        return True
    if isinstance(expression, (ast.Name, ast.Attribute, ast.Subscript, ast.Call, ast.Dict, ast.List, ast.Tuple)):
        if uses_value:
            fields = _status_fields(expression, run, processes, statuses, resolve)
            if () in fields or (propagates and fields):
                return True
        # Evaluating an argument can call check_returncode(), but the called
        # function's return value depends on how it uses the argument.
        uses_value = False
    saved = bool(processes or statuses)
    if saved and isinstance(expression, ast.BoolOp):
        # A later operand can be skipped. An inline run is checked whenever
        # its operand executes, since the inspection uses that call directly.
        return _inspects_returncode(expression.values[0], run, processes, statuses, resolve,
                                    uses_value=uses_value, propagates=propagates)
    if isinstance(expression, ast.IfExp):
        # A saved result already exists on either branch. An inline call
        # only produces a result in the part of the expression that runs it.
        branches_checked = all if saved else any
        return _inspects_returncode(expression.test, run, processes, statuses, resolve) or branches_checked(
            _inspects_returncode(branch, run, processes, statuses, resolve,
                                 uses_value=uses_value, propagates=propagates)
            for branch in (expression.body, expression.orelse))
    children = ast.iter_child_nodes(expression)
    # A result already saved needs an inspection even if a body never runs.
    # The outer iterable and lambda defaults are evaluated at construction.
    if saved and isinstance(expression, COMPREHENSIONS):
        children = (expression.generators[0].iter,)
    elif saved and isinstance(expression, ast.Lambda):
        children = (*expression.args.defaults, *filter(None, expression.args.kw_defaults))
    elif saved and isinstance(expression, ast.Compare):
        # A false comparison skips the remaining operands.
        children = (expression.left, expression.comparators[0])
    return any(_inspects_returncode(child, run, processes, statuses, resolve, uses_value=uses_value)
               for child in children)


def _statement_list(statement, parents):
    for _, siblings in ast.iter_fields(parents[statement]):
        if isinstance(siblings, list) and statement in siblings:
            return siblings, siblings.index(statement)
    return (), 0


def _checks_run_result(run, parents, resolve):
    current = run
    while not isinstance(current, ast.stmt):
        current = parents[current]
    statement = current
    if isinstance(statement, (ast.If, ast.While, ast.Assert)):
        return _inspects_returncode(statement.test, run, set(), {}, resolve)
    if isinstance(statement, (ast.Return, ast.Expr)) and _inspects_returncode(
            statement.value, run, set(), {}, resolve, uses_value=isinstance(statement, ast.Return),
            propagates=isinstance(statement, ast.Return)):
        return True
    value = getattr(statement, 'value', None)
    saved_status = isinstance(value, ast.Attribute) and value.attr == 'returncode' and value.value is run
    if value is not run and not saved_status:
        return False
    names = _target_names(_assignment_targets(statement))
    if not names:
        return False
    processes, statuses = (set(), dict.fromkeys(names, {()})) if saved_status else (names, {})
    while True:
        siblings, index = _statement_list(statement, parents)
        parent = parents[statement]
        in_try_body = isinstance(parent, (ast.Try, ast.TryStar)) and siblings is parent.body
        following = siblings[index + 1:]
        if in_try_body:
            # The run itself can fail before the assignment. Its handlers
            # only owe a status check on paths reached after the assignment.
            if following and any(_unchecked_names(handler.body, run, processes, statuses, resolve,
                                                  handles_exception=True) is not None
                                 for handler in parent.handlers):
                return False
            following += parent.orelse + parent.finalbody
        unchecked = _unchecked_names(following, run, processes, statuses, resolve)
        if unchecked is None:
            return True
        processes, statuses = unchecked
        # A live result is still available after normal exit from these blocks.
        if not (processes or statuses) or not (in_try_body or isinstance(parent, (ast.If, ast.With, ast.AsyncWith))):
            return False
        statement = parent


def _merge_statuses(left, right):
    return {name: left[name] & right[name] for name in left.keys() & right.keys()
            if left[name] & right[name]}


def _update_status_bindings(targets, fields, processes, statuses):
    overwritten = _target_names(targets)
    remaining = {name: paths for name, paths in statuses.items() if name not in overwritten}
    if fields:
        remaining.update((target.id, fields) for target in targets if isinstance(target, ast.Name))
    return processes - overwritten, remaining


def _status_fields(value, run, processes, statuses, resolve, active=frozenset()):
    """Return paths to status-dependent fields. The empty path denotes a scalar."""
    def fields(expression):
        return _status_fields(expression, run, processes, statuses, resolve, active)

    def prefixed(items):
        return {(key, *path) for key, expression in items for path in fields(expression)}

    if isinstance(value, ast.Name):
        return statuses.get(value.id, set())
    if isinstance(value, ast.Attribute):
        receiver = value.value
        if value.attr == 'returncode' and (receiver is run or
                isinstance(receiver, ast.Name) and receiver.id in processes):
            return {()}
        key = ('attribute', value.attr)
    elif isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant):
        key = value.slice.value
    elif isinstance(value, (ast.List, ast.Tuple)):
        return prefixed(enumerate(value.elts))
    elif isinstance(value, ast.Dict):
        if all(isinstance(key, ast.Constant) for key in value.keys):
            entries = {key.value: item for key, item in zip(value.keys, value.values)}
            return prefixed(entries.items())
        return set()
    elif isinstance(value, ast.Call):
        origins = resolve(value.func)
        returns = [_call_status_fields(origin, value, run, processes, fields, resolve, active)
                   for origin in origins]
        return set.intersection(*returns) if returns else set()
    elif isinstance(value, ast.IfExp):
        return fields(value.body) & fields(value.orelse)
    elif isinstance(value, (ast.UnaryOp, ast.BinOp, ast.BoolOp, ast.Compare, ast.JoinedStr, ast.FormattedValue)):
        if isinstance(value, ast.BoolOp):
            operands = value.values[:1]
        elif isinstance(value, ast.Compare):
            operands = (value.left, value.comparators[0])
        else:
            operands = ast.iter_child_nodes(value)
        return {()} if any(() in fields(operand) for operand in operands) else set()
    else:
        return set()
    return {path[1:] for path in fields(value.value) if path and path[0] == key}


def _call_status_fields(origin, call, run, processes, fields, resolve, active):
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(
            keyword.arg is None for keyword in call.keywords):
        return set()
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}

    def arguments(parameters):
        return {**dict(zip(parameters, call.args)), **keywords}

    if origin == 'checks.examples.waveforms.assess':
        # assess records a nonzero status in its returned 'errors' field.
        return {('errors',)} if () in fields(arguments(('status',)).get('status')) else set()
    if origin in ('bool', 'int', 'str', 'range'):
        return {()} if any(() in fields(arg) for arg in call.args) else set()
    if origin == 'dict' and not call.args:
        return {(key, *path) for key, value in keywords.items() for path in fields(value)}
    if isinstance(origin, ast.ClassDef) and any(
            'dataclasses.dataclass' in resolve(decorator.func if isinstance(decorator, ast.Call) else decorator)
            for decorator in origin.decorator_list):
        parameters = [item.target.id for item in origin.body
                      if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)]
        return {(('attribute', key), *path) for key, value in arguments(parameters).items()
                if key in parameters for path in fields(value)}
    if not isinstance(origin, ast.FunctionDef) or origin in active or origin.decorator_list:
        return set()
    parameters = [arg.arg for arg in (*origin.args.posonlyargs, *origin.args.args)]
    allowed = {*parameters, *(arg.arg for arg in origin.args.kwonlyargs)}
    inputs = {key: value for key, value in arguments(parameters).items() if key in allowed}
    input_processes = {key for key, value in inputs.items()
                       if value is run or isinstance(value, ast.Name) and value.id in processes}
    input_statuses = {key: paths for key, value in inputs.items() if (paths := fields(value))}
    returns, remaining = _validator_returns(origin.body, input_processes, input_statuses,
                                            resolve, active | {origin})
    return set.intersection(*returns) if returns and remaining is None else set()


def _validator_returns(statements, processes, statuses, resolve, active):
    """Follow local assignments and collect the fields shared by all returns."""
    returns = []
    for statement in statements:
        if isinstance(statement, ast.Return):
            returns.append(_status_fields(statement.value, None, processes, statuses, resolve, active))
            return returns, None
        if isinstance(statement, ast.Raise):
            return returns, None
        if isinstance(statement, ast.If):
            body, left = _validator_returns(statement.body, processes, statuses, resolve, active)
            other, right = _validator_returns(statement.orelse, processes, statuses, resolve, active)
            returns.extend(body + other)
            if left is None and right is None:
                return returns, None
            if left is None or right is None:
                processes, statuses = right if left is None else left
            else:
                processes, statuses = left[0] & right[0], _merge_statuses(left[1], right[1])
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            paths = _status_fields(statement.value, None, processes, statuses, resolve, active)
            processes, statuses = _update_status_bindings(_assignment_targets(statement), paths, processes, statuses)
        elif not isinstance(statement, ast.Pass) and not (
                isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)):
            return [set()], None
    return returns, (processes, statuses)


def _unchecked_names(statements, run, processes, statuses, resolve, *, handles_exception=False):
    """Track saved processes and statuses on unchecked branches."""
    for statement in statements:
        if isinstance(statement, (ast.If, ast.While, ast.Assert)):
            test = statement.test
        elif isinstance(statement, (ast.Return, ast.Expr)):
            test = statement.value
        elif isinstance(statement, ast.Raise):
            if handles_exception:
                return None
            test = statement.exc
        else:
            test = None
        if test is not None and _inspects_returncode(
                test, run, processes, statuses, resolve, uses_value=not isinstance(statement, ast.Expr),
                propagates=isinstance(statement, ast.Return)):
            return None
        if isinstance(statement, ast.If):
            body = _unchecked_names(statement.body, run, processes, statuses, resolve,
                                    handles_exception=handles_exception)
            other = _unchecked_names(statement.orelse, run, processes, statuses, resolve,
                                     handles_exception=handles_exception)
            if body is None and other is None:
                return None
            if body is None or other is None:
                processes, statuses = body if other is None else other
            else:
                processes, statuses = body[0] & other[0], _merge_statuses(body[1], other[1])
        if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            return set(), {}
        value = getattr(statement, 'value', None)
        fields = (_status_fields(value, run, processes, statuses, resolve)
                  if isinstance(statement, (ast.Assign, ast.AnnAssign)) else set())
        processes, statuses = _update_status_bindings(_assignment_targets(statement), fields, processes, statuses)
        if not (processes or statuses):
            break
    return processes, statuses


def _trace_input(targets, value, names):
    bound = _target_names(targets)
    if value is None or names.isdisjoint(bound):
        return False
    names.difference_update(bound)
    names.update(node.id for node in ast.walk(value) if isinstance(node, ast.Name))
    return _sensitive_input(value)


def _trace_input_block(statements, names):
    for statement in reversed(statements):
        if isinstance(statement, ast.If):
            body, other = names.copy(), names.copy()
            if _trace_input_block(statement.body, body) or _trace_input_block(statement.orelse, other):
                return True
            names.clear()
            names.update(body | other)
        elif _trace_input(_assignment_targets(statement), getattr(statement, 'value', None), names):
            return True
        if not names:
            break
    return False


def _trace_comprehension_input(generator, names):
    target, iterable = generator.target, generator.iter
    if not (isinstance(target, (ast.Tuple, ast.List)) and isinstance(iterable, ast.Call)
            and isinstance(iterable.func, ast.Name)
            and all(not isinstance(arg, ast.Starred) for arg in iterable.args)):
        return _trace_input((target,), iterable, names)
    if iterable.func.id == 'zip' and len(target.elts) == len(iterable.args):
        values = iterable.args
    elif iterable.func.id == 'enumerate' and len(target.elts) == 2 and iterable.args:
        start = next((kw.value for kw in iterable.keywords if kw.arg == 'start'), None)
        values = (iterable.args[1] if len(iterable.args) > 1 else start, iterable.args[0])
    else:
        return _trace_input((target,), iterable, names)
    # Evaluate all iterable arguments in the scope before unpacking.
    before = names - _target_names((target,))
    for element, value in zip(target.elts, values):
        reaching = names & _target_names((element,))
        if _trace_input((element,), value, reaching):
            return True
        if value is not None:
            before.update(reaching)
    names.clear()
    names.update(before)
    return False


def _function_locals(function):
    """Find names whose lookup cannot fall back to a module binding."""
    local = {arg.arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs,
                                function.args.vararg, function.args.kwarg) if arg is not None}
    external = set()
    pending = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            local.update(alias.asname or alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            external.update(node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            local.add(node.id)
        elif isinstance(node, ast.comprehension):
            pending.extend((node.iter, *node.ifs))
        elif not isinstance(node, ast.Lambda):
            if isinstance(node, ast.ExceptHandler) and node.name:
                local.add(node.name)
            pending.extend(ast.iter_child_nodes(node))
    return local - external


def _sensitive_load(path, call, parents):
    if SENSITIVE_JSON.search(path.stem) or _sensitive_input(call):
        return True
    context = call
    names = {node.id for node in ast.walk(call) if isinstance(node, ast.Name)}
    while not isinstance(context, ast.stmt):
        child, context = context, parents[context]
        if isinstance(context, ast.comprehension) and child in context.ifs:
            if _trace_comprehension_input(context, names):
                return True
        elif isinstance(context, COMPREHENSIONS):
            generators = context.generators
            # A generator's iterable and filters see earlier targets. Its own
            # target is bound only when evaluating the filters and result.
            if isinstance(child, ast.comprehension):
                generators = generators[:generators.index(child)]
            for generator in reversed(generators):
                if _trace_comprehension_input(generator, names):
                    return True
    if any(_sensitive_input(target) for target in _assignment_targets(context)):
        return True
    while context in parents:
        siblings, index = _statement_list(context, parents)
        if _trace_input_block(siblings[:index], names):
            return True
        context = parents[context]
        if isinstance(context, (ast.With, ast.AsyncWith)):
            for item in reversed(context.items):
                if item.optional_vars is not None and _trace_input((item.optional_vars,), item.context_expr, names):
                    return True
        if isinstance(context, (ast.For, ast.AsyncFor)) and _trace_input((context.target,), context.iter, names):
            return True
        if isinstance(context, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if SENSITIVE_JSON.search(context.name):
                return True
            names.difference_update(_function_locals(context))
            if not names:
                return False
            module = context
            while module in parents:
                module = parents[module]
            return _trace_input_block(module.body, names)
    return False


def _import_scopes(node, parents):
    """Yield visible scopes and whether their imports are looked up later."""
    in_nested_scope = False
    deferred = False
    while node in parents:
        child, node = node, parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child in node.body:
            if not isinstance(node, ast.ClassDef) or not in_nested_scope:
                yield node, False
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                deferred = True
            in_nested_scope = True
    yield node, deferred


def _runs_at_module_level(node, parents, tree):
    if next(_import_scopes(node, parents))[0] is not tree:
        return False
    while node in parents:
        child, node = node, parents[node]
        if isinstance(node, ast.Lambda) and child is node.body:
            return False
        if isinstance(node, ast.GeneratorExp) and child is not node.generators[0]:
            return False
        if (isinstance(node, ast.comprehension) and isinstance(parents[node], ast.GeneratorExp)
                and child is not node.iter):
            return False
    return True


def _module_invocations(tree, nodes, parents):
    """Find source positions where module initialization calls a named function."""
    generators = {next(_import_scopes(node, parents))[0] for node in nodes
                  if isinstance(node, (ast.Yield, ast.YieldFrom))}
    functions = {}
    invocations = {}
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and parents[node] is tree:
            if isinstance(node, ast.FunctionDef) and not node.decorator_list and node not in generators:
                functions[node.name] = node
            else:
                functions.pop(node.name, None)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            function = functions.get(node.func.id)
            if function is not None and _runs_at_module_level(node, parents, tree):
                invocations.setdefault(function, []).append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and _runs_at_module_level(node, parents, tree):
            for alias in node.names:
                functions.pop(alias.asname or alias.name.split('.')[0], None)
        elif (isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
              and node.id in functions and _runs_at_module_level(node, parents, tree)):
            functions.pop(node.id)
    return invocations


def _import_branches(node, scope, parents):
    """Yield the enclosing if statements and their body or else index."""
    while node is not scope:
        child, node = node, parents[node]
        if isinstance(node, ast.If):
            if child in node.body:
                yield node, 0
            elif child in node.orelse:
                yield node, 1


def _import_origins(bindings, position, branches, origins):
    """Apply visible imports in source order, preserving incoming bindings on empty branches."""
    for statement, binding in bindings.items():
        if position is not None and (statement.lineno, statement.col_offset) >= position:
            break
        if not isinstance(statement, ast.If):
            origins = {binding}
        elif statement in branches:
            origins = _import_origins(binding[branches[statement]], position, branches, origins)
        else:
            body, other = binding
            origins = (_import_origins(body, position, branches, origins)
                       | _import_origins(other, position, branches, origins))
    return origins


def _call_origins(func, parents, bindings_by_scope, invocations):
    if isinstance(func, ast.Name):
        name, suffix = func.id, ''
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        name, suffix = func.value.id, '.' + func.attr
    else:
        return set()
    scopes = tuple(_import_scopes(func, parents))

    def resolve(invocation):
        origins = set()
        for scope, deferred in scopes:
            bindings = bindings_by_scope.get(scope, {}).get(name)
            if not bindings:
                continue
            # Without a known invocation, use the completed module's imports.
            lookup = invocation if deferred else func
            position = (lookup.lineno, lookup.col_offset) if lookup is not None else None
            branches = dict(_import_branches(lookup, scope, parents)) if lookup is not None else {}
            visible = _import_origins(bindings, position, branches, {None})
            origins.update(visible - {None})
            if None not in visible:
                break
        else:
            if name in ('json', 'subprocess', 'dict', 'bool', 'int', 'str', 'range'):
                origins.add(name)
        return {origin + suffix if isinstance(origin, str) else origin
                for origin in origins if not suffix or isinstance(origin, str)}

    return {origin for invocation in invocations.get(scopes[0][0], (None,)) for origin in resolve(invocation)}


def strict_io_ast_audit(paths):
    """Return sorted file and line diagnostics for unsafe I/O idioms."""
    diagnostics = []
    for path in sorted(map(Path, paths)):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        bindings_by_scope = {}
        nodes = sorted(ast.walk(tree), key=lambda node: (getattr(node, 'lineno', 0), getattr(node, 'col_offset', 0)))
        invocations = _module_invocations(tree, nodes, parents)
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [(node.name, node)]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = []
                for alias in node.names:
                    name = alias.asname or alias.name.split('.')[0]
                    if isinstance(node, ast.ImportFrom):
                        origin = '.' * node.level + (node.module or '') + '.' + alias.name
                    else:
                        origin = alias.name if alias.asname else name
                    names.append((name, origin))
            else:
                continue
            scope, _ = next(_import_scopes(node, parents))
            scope_bindings = bindings_by_scope.setdefault(scope, {})
            branches = tuple(_import_branches(node, scope, parents))
            for name, origin in names:
                bindings = scope_bindings.setdefault(name, {})
                for branch, index in reversed(branches):
                    bindings = bindings.setdefault(branch, ({}, {}))[index]
                bindings[node] = origin

        def resolve(func):
            return _call_origins(func, parents, bindings_by_scope, invocations)

        for node in nodes:
            message = None
            if isinstance(node, ast.Call):
                origins = resolve(node.func)
                if 'json.loads' in origins and _sensitive_load(path, node, parents):
                    message = 'use parse_strict_json for receipt, kit or manifest input'
                elif 'subprocess.run' in origins and not any(
                        kw.arg == 'check' and isinstance(kw.value, ast.Constant) and kw.value.value is True
                        for kw in node.keywords) and not _checks_run_result(node, parents, resolve):
                    message = 'inspect the returncode of subprocess.run or pass check=True'
            elif isinstance(node, ast.ExceptHandler) and all(
                    isinstance(item, ast.Pass) or isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
                    for item in node.body):
                if node.type is None or any(
                        isinstance(part, ast.Name) and part.id in ('Exception', 'BaseException')
                        or isinstance(part, ast.Attribute) and part.attr in ('Exception', 'BaseException')
                        for part in ast.walk(node.type)):
                    message = 'do not silence broad exceptions with pass'
            if message:
                diagnostics.append(f'{path}:{node.lineno}:{node.col_offset + 1}: {message}')
    return diagnostics


@contextmanager
def output_parent(path):
    """Anchor the destination in a directory opened without following symlinks."""
    path = path.absolute()
    if ".." in path.parts or path == path.parent:
        raise ValueError("invalid output path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            next_directory = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = next_directory
        if os.fstat(directory).st_mode & stat.S_IWOTH:
            raise ValueError("output parent is world-writable")
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("output already exists")
        yield directory, path.name
    finally:
        os.close(directory)


def raw_plots(path):
    """Decode concatenated native-endian, point-major ngspice binary plots."""
    # Only the raw-file reader needs NumPy; every other user stays standard library.
    import numpy as np

    plots = []
    with path.open("rb") as stream:
        while title := stream.readline():
            if not title.startswith(b"Title: "):
                raise ValueError("invalid ngspice raw title")

            def line():
                row = stream.readline()
                if not row.endswith(b"\n"):
                    raise ValueError("truncated ngspice raw header")
                return row.decode("ascii").strip()

            header = {}
            while (row := line()) != "Variables:":
                match = re.fullmatch(r"([\w. ]+): (.+)", row)
                if not match or match[1] in header:
                    raise ValueError("invalid ngspice raw header")
                header[match[1]] = match[2]
            count = header.get("No. Variables", "")
            points = header.get("No. Points", "")
            flags = header.get("Flags")
            if (not count.isdecimal() or not points.isdecimal()
                    or flags not in ("real", "complex") or not header.get("Plotname")):
                raise ValueError("invalid ngspice raw dimensions or encoding")
            count, points = int(count), int(points)
            dtype = np.dtype("=f8" if flags == "real" else "=c16")
            byte_count = count * points * dtype.itemsize
            if count == 0 or points == 0 or byte_count > os.fstat(stream.fileno()).st_size:
                raise ValueError("invalid ngspice raw payload length")
            names = []
            for index in range(count):
                fields = line().split()
                if len(fields) != 3 or fields[0] != str(index):
                    raise ValueError("invalid ngspice raw variable table")
                names.append(fields[1].lower())
            if line() != "Binary:" or len(set(names)) != count:
                raise ValueError("invalid ngspice raw encoding or duplicate variables")
            data = stream.read(byte_count)
            if len(data) != byte_count:
                raise ValueError("truncated ngspice raw payload")
            array = np.frombuffer(data, dtype=dtype).reshape(points, count)
            if not np.isfinite(array).all():
                raise ValueError("nonfinite ngspice raw data")
            plots.append((names, array))
    if not plots:
        raise ValueError("empty ngspice raw file")
    return plots


def parse_raw(path):
    """Read exactly one binary plot and return named vector views."""
    plots = raw_plots(path)
    if len(plots) != 1:
        raise ValueError("expected exactly one ngspice raw plot")
    names, array = plots[0]
    return dict(zip(names, array.T, strict=True))


class Spice:
    def __init__(self, work):
        self.work = work
        prefix = os.environ.get("TOOLS_PREFIX")
        self.binary = str((Path(prefix) / "bin/ngspice").absolute()) if prefix else "ngspice"
        lock = json.loads((ROOT / "env/tools.lock.json").read_text())
        self.version = next(item["version"] for item in lock["inputs"] if item["name"] == "ngspice")
        self.env = dict(os.environ, **THREAD_ENV, LC_ALL="C")
        version = subprocess.run(
            [self.binary, "--version"], env=self.env, cwd=work, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=True, timeout=SPICE_TIMEOUT_SECONDS,
        ).stdout
        if not re.search(rf"(?m)^\*\* ngspice-{re.escape(self.version)}\s+:", version):
            raise ValueError(f"expected locked ngspice-{self.version}")

    def run(self, deck):
        for raw in self.work.glob("*.raw"):
            raw.unlink()
        circuit = self.work / "probe.cir"
        circuit.write_text(deck, encoding="ascii")
        with (self.work / "probe.log").open("w+b") as output:
            start = perf_counter()
            child = subprocess.run(
                [self.binary, "-n", "-Dno_spinit", "-b", circuit.name],
                cwd=self.work, env={**self.env, "OMP_THREAD_LIMIT": "1"},
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                timeout=SPICE_TIMEOUT_SECONDS,
            )
            elapsed = perf_counter() - start
            output.seek(0)
            log = output.read().decode("utf-8", errors="replace")
        failure = SIM_ERROR.search(log)
        if child.returncode or failure:
            detail = log[failure.start():].strip().splitlines()[0] if failure else log[-600:].strip()
            raise ValueError(f"ngspice simulation failed ({child.returncode}): {detail}")
        return log, elapsed

    def raw(self, name):
        return parse_raw(self.work / name)
