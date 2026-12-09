#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise a JSON tool's contract with one boundary fault per fresh fixture.

A ContractSpec builds the valid input and supplies a verifier and a diagnostic
regex for each fault. JSON field paths are tuples of object keys or array indices.
The input needs a parent directory that does not contain the output.
Fixtures with a fixed package inventory can supply prepared input link targets.
The writable-parent fault checks 0777 and the clean mode with other-write added
in separate fixtures.
Use number_field to select a member that accepts finite floating-point values.
The integer_field fixture value must be 0 or 1 to isolate the type change.
Command arguments can contain {input}, {output}, and {root}. A synchronous
callable receives absolute fixture paths and can use fixture.root for scratch
files. It returns a ContractResult with diagnostics or a bare exit code for a
silent result. Use a command verifier to match printed diagnostics.
Run a spec from Python with run(spec), or from the CLI with MODULE:FACTORY.
"""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
import errno
import importlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

from checks.common import single_thread_env
from checks.contract_core import ContractResult, SHA256
from checks.mixed.execution import run_process
from tools._receipt_io import canonical
from tools.release_closure import open_directory, safe_path

FAULTS = (
    'duplicate_json_key',
    'json_nan_constant',
    'json_infinity_constant',
    'json_float_overflow_1e999',
    'bool_for_int_field',
    'missing_required_field',
    'unexpected_extra_field',
    'stale_sha256_digest',
    'symlink_input_leaf',
    'symlink_input_parent',
    'dangling_symlink_output',
    'existing_output_clobber',
    'world_writable_parent_0777',
    'non_canonical_receipt_bytes',
)


class BoundaryFailure(ValueError):
    """The fixture is invalid or the verifier did not refuse the named fault."""


@dataclass(frozen=True)
class BoundaryFixture:
    input: Path
    output: Path
    root: Path | None = None


@dataclass(frozen=True)
class ContractSpec:
    build: Callable[[Path], BoundaryFixture]
    verify: Callable[[BoundaryFixture], int | ContractResult] | tuple[str, ...]
    refusals: Mapping[str, str | re.Pattern]
    integer_field: tuple[str | int, ...]
    required_field: tuple[str | int, ...]
    digest_field: tuple[str | int, ...]
    number_field: tuple[str | int, ...] | None = None
    # Use the tool's own serialization when its canonical JSON differs. The
    # duplicate-key probe supplies a dict whose items() repeats one member.
    encode: Callable[[dict | list], bytes] = canonical
    decode: Callable[[bytes], dict | list] = json.loads
    # Refresh any dependent bindings for schema-valid document edits. The stale
    # digest fault intentionally bypasses this callback.
    refresh: Callable[[dict | list], None] | None = None
    directory_output: bool = False
    timeout: float = 30
    # When refresh is used, supply this callback for numeric faults too. Use
    # the provided encoder to hash payload bytes containing the injected token.
    refresh_numeric: Callable[[dict | list, Callable[[dict | list], bytes]], None] | None = None
    # Encode the document or its payload with the repeated member still present
    # when computing raw-byte bindings. The callback may update digest_field
    # and any additional bindings declared here.
    refresh_duplicate: Callable[[dict | list], None] | None = None
    duplicate_binding_fields: tuple[tuple[str | int, ...], ...] = ()
    # For fixtures with a fixed inventory, return a prepared in-package target
    # for the named input symlink fault. A directory target must contain the
    # same input at its original relative path within the linked directory.
    symlink_target: Callable[[BoundaryFixture, str], Path] | None = None


def _member(document, path):
    if not path or type(path[-1]) is not str:
        raise BoundaryFailure('a field path must name an object member')
    for key in path[:-1]:
        if (type(key) is int and key >= 0 and isinstance(document, list)
                or type(key) is str and isinstance(document, dict)):
            document = document[key]
        else:
            raise BoundaryFailure(f'invalid field path {path!r}')
    if not isinstance(document, dict) or path[-1] not in document:
        raise BoundaryFailure(f'no object member at {path!r}')
    return document, path[-1]


def _encode(spec, document):
    if spec.refresh is not None:
        spec.refresh(document)
    return spec.encode(document)


class _RepeatedMember(dict):
    def __init__(self, members, key):
        super().__init__(members)
        self.key = key

    def items(self):
        for key, value in super().items():
            yield key, value
            if key == self.key:
                yield key, value


def _same_json(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    if isinstance(left, Decimal):
        return left.compare_total(right) == 0
    return left == right


def _duplicate_fault(spec, raw, document):
    path = spec.integer_field
    parent, key = _member(document, path)
    repeated = _RepeatedMember(parent, key)
    if len(path) == 1:
        document = repeated
    else:
        container = document
        for part in path[:-2]:
            container = container[part]
        container[path[-2]] = repeated
    if spec.refresh_duplicate is not None:
        spec.refresh_duplicate(document)
    changed = spec.encode(document)

    duplicates = []

    def pairs(items):
        members = {}
        for name, value in items:
            if name in members:
                if not _same_json(value, members[name]):
                    raise BoundaryFailure('duplicate member must repeat the original value')
                duplicates.append((members, name))
            members[name] = value
        return members

    parsed = json.loads(changed, object_pairs_hook=pairs, parse_float=Decimal, parse_constant=_invalid_constant)
    owner, name = _member(parsed, path)
    if len(duplicates) != 1 or duplicates[0][0] is not owner or duplicates[0][1] != name:
        raise BoundaryFailure('encoder must repeat only the selected JSON member with its original value')
    original = json.loads(raw, parse_float=Decimal)
    if spec.refresh_duplicate is not None:
        digest, key = _member(parsed, spec.digest_field)
        if not isinstance(digest[key], str) or not SHA256.fullmatch(digest[key]):
            raise BoundaryFailure('duplicate binding refresh must preserve a lowercase SHA-256 digest')
        for binding in (spec.digest_field, *spec.duplicate_binding_fields):
            if path[:len(binding)] == binding:
                raise BoundaryFailure('a duplicate binding cannot contain the repeated member')
            before, key = _member(original, binding)
            after, key = _member(parsed, binding)
            after[key] = before[key]
    if not _same_json(parsed, original):
        raise BoundaryFailure('duplicate probe changed a field outside its declared bindings')
    return changed


def _token_fault(spec, document, parent, key, token):
    # The marker addresses this specific member even when values elsewhere in
    # the fixture have the same spelling. Encode before injecting raw JSON.
    marker = '__zpdk45_boundary_fuzzer_token__'
    placeholder = json.dumps(marker).encode()
    original = spec.encode(document)
    if placeholder in original:
        raise BoundaryFailure('fixture contains the reserved token marker')
    parent[key] = marker
    if spec.refresh_numeric is not None:
        spec.refresh_numeric(document, lambda payload: spec.encode(payload).replace(placeholder, token))
    elif spec.refresh is not None:
        raise BoundaryFailure('fixture needs a numeric binding refresh callback')
    marked = spec.encode(document)
    if marked.count(placeholder) != 1:
        raise BoundaryFailure('encoder did not preserve the token marker')
    return marked.replace(placeholder, token, 1)


def _json_fault(spec, fault, raw, document):
    if fault == 'non_canonical_receipt_bytes':
        return b' ' + raw
    if fault == 'unexpected_extra_field':
        parent = document if isinstance(document, dict) else _member(document, spec.required_field)[0]
        key = '__boundary_extra__'
        if key in parent:
            raise BoundaryFailure('fixture contains the reserved extra field')
        parent[key] = 0
        return _encode(spec, document)
    if fault == 'missing_required_field':
        parent, key = _member(document, spec.required_field)
        del parent[key]
        return _encode(spec, document)
    if fault == 'stale_sha256_digest':
        parent, key = _member(document, spec.digest_field)
        digest = parent[key]
        parent[key] = ('1' if digest[0] == '0' else '0') + digest[1:]
        return spec.encode(document)
    if fault == 'bool_for_int_field':
        parent, key = _member(document, spec.integer_field)
        if parent[key] not in (0, 1):
            raise BoundaryFailure('fixture integer must be 0 or 1 to preserve its value as a boolean')
        parent[key] = bool(parent[key])
        return _encode(spec, document)

    if fault == 'duplicate_json_key':
        return _duplicate_fault(spec, raw, document)

    token = {
        'json_nan_constant': b'NaN',
        'json_infinity_constant': b'Infinity',
        'json_float_overflow_1e999': b'1e999',
    }[fault]
    parent, key = _member(document, spec.number_field or spec.integer_field)
    return _token_fault(spec, document, parent, key, token)


def _unique_pairs(pairs):
    document = dict(pairs)
    if len(document) != len(pairs):
        raise BoundaryFailure('fixture contains a duplicate JSON key')
    return document


def _invalid_constant(token):
    raise BoundaryFailure(f'fixture contains a nonfinite JSON constant {token}')


def _fixture(spec, root):
    fixture = spec.build(root)
    source, output = (root / fixture.input).absolute(), (root / fixture.output).absolute()
    for path in (source, output):
        if not path.is_relative_to(root) or path == root or safe_path(path) != path:
            raise BoundaryFailure('fixture paths must stay inside the sandbox and avoid symlinks')
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or os.path.lexists(output) or not output.parent.is_dir()):
        raise BoundaryFailure('fixture needs a regular input with one link and an absent output in an existing directory')
    if output.is_relative_to(source.parent):
        raise BoundaryFailure('input parent must exclude the output path for the parent symlink probe')
    raw = source.read_bytes()
    json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant, parse_float=Decimal)
    document = spec.decode(raw)
    if not isinstance(document, (dict, list)) or spec.encode(document) != raw:
        raise BoundaryFailure('fixture input must be a canonical JSON object or array')
    for path, types in ((spec.integer_field, (int,)),
                        (spec.number_field or spec.integer_field, (int, float, Decimal)),
                        (spec.digest_field, (str,))):
        parent, key = _member(document, path)
        if type(parent[key]) not in types:
            raise BoundaryFailure(f'fixture field has the wrong type at {path!r}')
    parent, key = _member(document, spec.digest_field)
    if not SHA256.fullmatch(parent[key]):
        raise BoundaryFailure('fixture digest must be lowercase SHA-256')
    _member(document, spec.required_field)
    parent, key = _member(document, spec.number_field or spec.integer_field)
    if not math.isfinite(parent[key]):
        raise BoundaryFailure('fixture number must be finite')
    return BoundaryFixture(source, output, root), raw, document


def _output_state(path):
    entries = [path]
    if stat.S_ISDIR(path.lstat().st_mode):
        entries.extend(sorted(path.rglob('*')))
    state = []
    for entry in entries:
        info = entry.lstat()
        if stat.S_ISREG(info.st_mode):
            payload = entry.read_bytes()
        elif stat.S_ISLNK(info.st_mode):
            payload = entry.readlink()
        else:
            payload = None
        state.append((entry, info.st_dev, info.st_ino, info.st_mode, info.st_nlink, payload))
    return state


def _input_link(spec, fixture, fault, stack):
    source, root = fixture.input, fixture.root
    parent_link = fault == 'symlink_input_parent'
    entry = source.parent if parent_link else source
    if spec.symlink_target is None:
        auxiliary = Path(stack.enter_context(TemporaryDirectory(prefix='boundary-path-', dir=root)))

        def ignore(directory, names):
            return {path.name for path in (auxiliary, entry) if path.parent == Path(directory)}

        # Preserve relative references such as ../shared/sample from the
        # relocated manifest while keeping its resolution inside the package.
        shutil.copytree(root, auxiliary, symlinks=True, dirs_exist_ok=True, ignore=ignore)
        target = auxiliary / entry.relative_to(root)
        entry.rename(target)
    else:
        target = safe_path(root / spec.symlink_target(fixture, fault))
        if not target.is_relative_to(root) or target.is_relative_to(entry):
            raise BoundaryFailure('symlink target must stay inside the package and outside the replaced path')
        target_input = safe_path(target / source.relative_to(entry)) if parent_link else target
        if not target_input.is_file() or target_input.read_bytes() != source.read_bytes():
            raise BoundaryFailure('symlink target must have the original input bytes')
        if parent_link:
            shutil.rmtree(entry)
        else:
            entry.unlink()
    entry.symlink_to(os.path.relpath(target, entry.parent), target_is_directory=parent_link)


def _verify(spec, fixture):
    if callable(spec.verify):
        try:
            result = spec.verify(fixture)
        except SystemExit as exit_status:
            if exit_status.code is None or isinstance(exit_status.code, int):
                return int(exit_status.code or 0), ''
            return 1, str(exit_status.code)
        if isinstance(result, ContractResult):
            return result.status, '\n'.join(result.diagnostics)
        return result, ''

    root = fixture.root
    args = []
    for template in spec.verify:
        for name, value in (('input', fixture.input), ('output', fixture.output), ('root', root)):
            template = template.replace('{' + name + '}', str(value))
        args.append(template)
    completed = run_process(
        args, cwd=root, env=single_thread_env(extra={'TMPDIR': str(root)}),
        timeout=spec.timeout, text=True, errors='replace', stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, check=False,
    )
    return completed.returncode, completed.stdout


def _require_refusal(spec, fixture, pattern):
    code, diagnostic = _verify(spec, fixture)
    if type(code) is not int or code <= 0 or not diagnostic.strip() or not pattern.search(diagnostic):
        raise BoundaryFailure(f'expected refusal /{pattern.pattern}/, got {code!r}: {diagnostic.strip()}')


def _user_xattrs(path):
    if not hasattr(os, 'listxattr'):
        return {}
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return {}
        raise
    return {name: os.getxattr(path, name, follow_symlinks=False)
            for name in names if name.startswith('user.')}


def _make_fixture_directory_writable(path, info, mode):
    writable = mode | stat.S_IRWXU
    if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) != writable):
        path.chmod(writable, follow_symlinks=False)


def _remove_fixture_entry(path, info):
    if stat.S_ISDIR(info.st_mode):
        _make_fixture_directory_writable(path, info, stat.S_IMODE(info.st_mode))
        for child in path.iterdir():
            _remove_fixture_entry(child, child.lstat())
        path.rmdir()
    else:
        path.unlink()


def _restore_publication_metadata(original, path):
    # copystat merges attributes, so remove publication-only attributes first.
    original_attrs = _user_xattrs(original)
    current_attrs = _user_xattrs(path)
    if current_attrs != original_attrs:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IWUSR:
            path.chmod(stat.S_IMODE(info.st_mode) | stat.S_IWUSR, follow_symlinks=False)
        for name in current_attrs.keys() - original_attrs.keys():
            os.removexattr(path, name, follow_symlinks=False)
        for name, value in original_attrs.items():
            if current_attrs.get(name) != value:
                os.setxattr(path, name, value, follow_symlinks=False)
    shutil.copystat(original, path, follow_symlinks=False)


def _snapshot_publication_fixture(root, snapshot):
    copies = {}

    def copy_file(source, target):
        info = os.lstat(source)
        inode = info.st_dev, info.st_ino
        if inode in copies:
            os.link(copies[inode], target)
        else:
            shutil.copy2(source, target)
            copies[inode] = target

    shutil.copytree(root, snapshot, symlinks=True, copy_function=copy_file)


def _remove_publication_entries(snapshot, directory, output, link_counts):
    # Each live directory has been checked before descending into it. Unlink
    # replaced symlinks without following them into the receipt or elsewhere.
    _make_fixture_directory_writable(directory, directory.lstat(), stat.S_IMODE(snapshot.stat().st_mode))
    for path in directory.iterdir():
        if path == output:
            continue
        original = snapshot / path.name
        info = path.lstat()
        original_info = original.lstat() if os.path.lexists(original) else None
        if original_info is None or stat.S_IFMT(info.st_mode) != stat.S_IFMT(original_info.st_mode):
            _remove_fixture_entry(path, info)
        elif stat.S_ISDIR(info.st_mode):
            _remove_publication_entries(original, path, output, link_counts)
        elif stat.S_ISREG(info.st_mode):
            group = original_info.st_dev, original_info.st_ino
            link_counts[(info.st_dev, info.st_ino), group] += 1


def _restore_publication_fixture(snapshot, directory, link_counts, restored):
    for original in snapshot.iterdir():
        path = directory / original.name
        if original.is_symlink():
            if (not path.is_symlink() or path.readlink() != original.readlink()
                    or _user_xattrs(path) != _user_xattrs(original)):
                path.unlink(missing_ok=True)
                shutil.copy2(original, path, follow_symlinks=False)
        elif original.is_dir():
            path.mkdir(exist_ok=True)
            _restore_publication_fixture(original, path, link_counts, restored)
        else:
            original_info = original.lstat()
            group = original_info.st_dev, original_info.st_ino
            member = restored.get(group)
            if path.exists():
                if member is not None and path.samefile(member):
                    continue
                info = path.lstat()
                links = (info.st_dev, info.st_ino), group
                # Only update inodes whose links all belong to this restored group.
                if (member is None and info.st_nlink == link_counts[links]
                        and path.read_bytes() == original.read_bytes()):
                    _restore_publication_metadata(original, path)
                    restored[group] = path
                    continue
                path.unlink()
                link_counts[links] -= 1
            if member is None:
                shutil.copy2(original, path, follow_symlinks=False)
                restored[group] = path
            else:
                path.hardlink_to(member)
    _restore_publication_metadata(snapshot, directory)


def _verify_existing_output(spec, fixture, pattern):
    root, output = fixture.root, fixture.output
    with TemporaryDirectory(prefix='boundary-clean-', dir=root.parent) as directory:
        snapshot = Path(directory) / 'fixture'
        _snapshot_publication_fixture(root, snapshot)
        code, diagnostic = _verify(spec, fixture)
        if type(code) is not int or code != 0:
            raise BoundaryFailure(f'publication failed with {code!r}: {diagnostic.strip()}')
        safe_path(root)
        link_counts = Counter()
        _remove_publication_entries(snapshot, root, output, link_counts)
        _restore_publication_fixture(snapshot, root, link_counts, {})
    safe_path(output.parent)
    expected_type = stat.S_ISDIR if spec.directory_output else stat.S_ISREG
    if not os.path.lexists(output) or not expected_type(output.lstat().st_mode):
        raise BoundaryFailure('valid verification did not create the expected output')
    previous = _output_state(output)
    _require_refusal(spec, fixture, pattern)
    safe_path(output.parent)
    if not os.path.lexists(output) or _output_state(output) != previous:
        raise BoundaryFailure('verifier changed the pre-existing output')


def _verify_writable_parent(spec, fixture, pattern, other_write_only):
    output = fixture.output
    with ExitStack() as stack:
        parent = stack.enter_context(open_directory(output.parent))
        clean_mode = stat.S_IMODE(os.fstat(parent).st_mode)
        stack.callback(os.fchmod, parent, clean_mode)
        mode = clean_mode | stat.S_IWOTH if other_write_only else 0o777
        os.fchmod(parent, mode)
        try:
            _require_refusal(spec, fixture, pattern)
            safe_path(output.parent)
            if os.path.lexists(output):
                raise BoundaryFailure('verifier created an output in the writable parent')
        except BoundaryFailure as error:
            raise BoundaryFailure(f'parent mode {mode:04o}: {error}') from error


def _verify_case(spec, root, fault, pattern, other_write_only):
    fixture, raw, document = _fixture(spec, root)
    output = fixture.output
    if fault == 'existing_output_clobber':
        _verify_existing_output(spec, fixture, pattern)
        return
    if fault == 'world_writable_parent_0777':
        _verify_writable_parent(spec, fixture, pattern, other_write_only)
        return
    with ExitStack() as stack:
        if fault in FAULTS[:8] or fault == 'non_canonical_receipt_bytes':
            changed = _json_fault(spec, fault, raw, document)
            if changed == raw:
                raise BoundaryFailure('generated fault did not change the fixture')
            fixture.input.write_bytes(changed)
        elif fault == 'dangling_symlink_output':
            auxiliary = Path(stack.enter_context(TemporaryDirectory(prefix='boundary-path-', dir=root.parent)))
            target = auxiliary / 'absent'
            output.symlink_to(target)
        else:
            _input_link(spec, fixture, fault, stack)
        _require_refusal(spec, fixture, pattern)
        if fault == 'dangling_symlink_output':
            safe_path(output.parent)
            if not output.is_symlink() or output.readlink() != target or os.path.lexists(target):
                raise BoundaryFailure('verifier changed the dangling output or its target')


def run(spec):
    """Return the number of faults refused; raise on the first invalid verdict."""
    if spec.refusals.keys() != set(FAULTS):
        raise BoundaryFailure('contract must declare exactly one diagnostic per boundary fault')
    patterns = {fault: re.compile(spec.refusals[fault]) for fault in FAULTS}
    if any(pattern.search('') is not None for pattern in patterns.values()):
        raise BoundaryFailure('a refusal pattern must require nonempty diagnostic text')
    if not math.isfinite(spec.timeout) or spec.timeout <= 0:
        raise BoundaryFailure('command timeout must be positive and finite')

    def case_directory():
        return TemporaryDirectory(prefix='boundary-fuzz-', dir=os.environ.get('TMPDIR'))

    with ExitStack() as cases:
        for fault in (None, *FAULTS):
            try:
                if fault is None:
                    root = Path(cases.enter_context(case_directory())).resolve()
                    nominal, _, _ = _fixture(spec, root)
                    code, diagnostic = _verify(spec, nominal)
                    if type(code) is not int or code != 0:
                        raise BoundaryFailure(f'valid fixture failed with {code!r}: {diagnostic.strip()}')
                else:
                    probes = (False, True) if fault == 'world_writable_parent_0777' else (False,)
                    for other_write_only in probes:
                        with case_directory() as directory:
                            _verify_case(spec, Path(directory).resolve(), fault, patterns[fault],
                                         other_write_only)
            except (Exception, SystemExit) as error:
                raise BoundaryFailure(f'{fault or "valid_fixture"}: {error}') from error
    return len(FAULTS)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('spec', metavar='MODULE:FACTORY')
    args = parser.parse_args(argv)
    module, separator, factory = args.spec.partition(':')
    if not separator or not module or not factory:
        parser.error('spec must name MODULE:FACTORY')
    try:
        count = run(getattr(importlib.import_module(module), factory)())
    except (ValueError, ImportError, AttributeError, re.error, TypeError, SystemExit) as error:
        print(error, file=sys.stderr)
        return 1
    print(f'{count}/{len(FAULTS)} boundary faults refused')
    return 0


if __name__ == '__main__':
    sys.exit(main())
