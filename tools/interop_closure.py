# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Capture or verify deterministic evidence for the integrated verification tools."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()
# Leave path setup for subsequent imports to the deduplication below.
sys.path.pop(0)

import argparse
import ast
import builtins
from contextlib import redirect_stderr
from dataclasses import replace
import grp
from hashlib import sha256
from io import StringIO
import os
import pwd
import re
import struct
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path[:] = [str(ROOT)] + [path for path in sys.path if path != str(ROOT)]

from checks import common, run_all
from checks.cells.fixtures import swapped_input
from checks.common import single_thread_env
from checks.models import qualification_matrix as qualification
from checks.pex import kelvin
from generators.digital.stdcells.generate import abut, build, cdl, negative
from generators.digital.stdcells.gds import write_gds
from generators.klayout import set_version
from generators.pex import corners, rules
from tests.test_omp_thread_limit import (
    HASH_FROZEN_EXEMPTIONS, LAUNCH_APIS, SIMULATE_DELEGATES, command_arguments, strings, uncapped_launchers,
)
from tools import artifact_ledger as ledger, zpdk45_drc as drc, zpdk45_lvs as lvs
from tools.shard_plan import OVERLAY_PREFIX, fields, parse_json
from tools.release_closure import safe_path
from tools._receipt_io import canonical, receipt_bytes, stage_output, write_private_file

SCHEMA = 1
RECEIPT = 'receipt.json'
OMP_SCOPE = ('checks', 'generators', 'tools')
LEGACY_SCOPE = (OVERLAY_PREFIX.removesuffix('/'), 'examples', 'models')
LEGACY_SITE = re.compile(rf"(?:{'|'.join(map(re.escape, LEGACY_SCOPE))})/.+\.py:[1-9]\d*")
THREADS = dict.fromkeys(('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'), '1')
EXTRA_ENV = {'RUBYOPT': '--disable-gems', 'QT_QPA_PLATFORM': 'offscreen'}
STANDALONE = ['checks/lvs/power_erc.py', 'checks/models/qualification_matrix.py', 'checks/pex/kelvin.py']
CHECKS = ('cells', 'drc', 'lvs', 'models/grid')
BATCH_CELLS = ('INV_X1', 'NAND2_X1', 'DFF_X1')
BATCH_TOOLS = ('tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py')
LEDGER_FAMILIES = [
    'stdcell_timing', 'sram_core_and_a2', 'pdk_install', 'stdcell_power', 'clkbuf_handoff',
    'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure', 'release_status',
]
FROZEN_SEALS = {
    'liberty/record.json': '76aa26aaaa0171ae1a1fe55766c27f6dc7671ac02bc4a5cb78cefd08afd999a8',
    'sram/liberty/record.json': '30b8feab037b7e936cc6737845035a08c229acd06ccc40dd62eba1713c6ac20a',
    'generators/sram/contract.py': '909df33daa1371d8d63e1f8c38690575c647157b6b4f71d771737117a006ae21',
    'generators/digital/liberty/characterize/shipped_inputs.py':
        '22fe5301990cea2f5ac3f2500035345736f424e34918d36138bc8572c7aae6cf',
}
QUALIFIED = (('nfet_core', 'ss', 125, 1.0), ('nfet_hvt', 'tt', 27, 1.0))
UNQUALIFIED = (('nfet_hvt', 'ss', 125, 1.0), ('pfet_thkox', 'tt', 125, 1.8))
ERC_OVERVOLTAGE = 'ERC_THIN_OXIDE_OVERVOLTAGE'
HARDENING = (
    'symlink', 'duplicate_key', 'nan', 'infinity', 'boolean_integer', 'existing_output',
    'shared_group', 'world_writable', 'posix_acl', 'foreign_owner',
)


class Regression(Exception):
    """A check or its planted control produced an unexpected verdict."""


def digest(raw):
    return sha256(raw).hexdigest()


def require(condition, message):
    if not condition:
        raise Regression(message)


def require_refusal(probe, error, reason):
    try:
        probe()
    except error as exc:
        require(reason in str(exc), f'Expected refusal for {reason}: {exc}')
    else:
        raise Regression(f'Expected refusal for {reason}')


def run_cli(entry, *args, cwd=ROOT, extra=None, outcomes=(0, 1)):
    env = single_thread_env(extra={**EXTRA_ENV, **(extra or {})})
    result = subprocess.run([sys.executable, '-B', *entry, *map(str, args)], cwd=cwd,
                            env=env, capture_output=True, timeout=180, check=False)
    if result.returncode not in outcomes:
        output = (result.stdout + result.stderr).decode('utf-8', errors='replace').strip()
        raise ValueError(f'{entry[-1]} returned {result.returncode}: {output}')
    return result


def registration():
    result = dict(count=len(run_all.CHECKS), unregistered=run_all.unregistered(), missing=run_all.missing_children(),
                  standalone=[name for name in STANDALONE if name in run_all.STANDALONE_SCRIPTS])
    require(result == dict(count=60, unregistered=[], missing=[], standalone=STANDALONE),
            f'Runner registration changed: {result}')
    return result


def verified_ledger_output():
    outputs = []
    for seed in ('1', '42'):
        for entry in (('-m', 'tools.artifact_ledger'), ('tools/artifact_ledger.py',)):
            result = run_cli(entry, 'verify', extra={'PYTHONHASHSEED': seed, 'PYTHONPATH': ''}, outcomes=(0, 1, 2))
            require(result.returncode == 0,
                    f'Ledger rejected {entry} with seed {seed}: {result.stderr.decode(errors="replace").strip()}')
            outputs.append(result.stdout)
    require(all(raw == outputs[0] for raw in outputs), 'Ledger CLI output depends on entry point or hash seed')
    report = parse_json(outputs[0])
    families = [row['name'] for row in report['artifacts']]
    require(report['status'] == 'ok' and families == LEDGER_FAMILIES, 'Ledger family verdict changed')
    return outputs[0]


def ledger_evidence():
    return dict(families=LEDGER_FAMILIES.copy(), verify_sha256=digest(verified_ledger_output()))


def verified_omission_path(saved_digest):
    raw = verified_ledger_output()
    if saved_digest == digest(raw):
        return 'tools/interop_closure.py'

    # Replay the two renamed fields in the verified CLI output. Every other
    # byte still contributes to the saved schema-1 digest.
    report = parse_json(raw)
    routed = next(row for row in report['artifacts'] if row['name'] == 'routed_power_closure')
    paths = routed['input_globs']
    hint = 'Rerun both routed power checks and run python -m tools.release_closure seal.'
    if (ledger.verification_json(report).encode() == raw and paths.count('tools/release_closure.py') == 1
            and routed['reseal_hint'] == hint):
        paths[paths.index('tools/release_closure.py')] = 'tools/v15_release_closure.py'
        routed['reseal_hint'] = hint.replace('tools.release_closure', 'tools.v15_release_closure')
        if saved_digest == digest(ledger.verification_json(report).encode()):
            return 'tools/v21_interop_closure.py'
    raise ValueError('Invalid ledger evidence: live verification digest changed')


def ledger_omission():
    omitted = 'tools/interop_closure.py'
    release = ledger.ARTIFACTS[-1]
    tools = tuple(path.relative_to(ROOT).as_posix() for path in sorted((ROOT/'tools').rglob('*'))
                  if path.is_file() and path.relative_to(ROOT).as_posix() != omitted)
    restricted = replace(release, input_globs=tuple(pattern for pattern in release.input_globs
                                                   if pattern != 'tools/**') + tools)
    artifacts = (*ledger.ARTIFACTS[:-1], restricted)
    with patch.object(ledger, 'ARTIFACTS', artifacts):
        require_refusal(lambda: ledger.verify_ledger(ROOT), ValueError, f'unmapped live status input {omitted}')
        ordered = ledger._topological_order(artifacts)
        require_refusal(lambda: ledger._verify_imports(ROOT, ordered), ValueError,
                        f'release_status: unmapped producer or repository import {omitted}')
    return omitted


def reuse_evidence(work, *, controls):
    for name in CHECKS[:3]:
        require(all(run_all.matches_input(path, run_all.CHECK_INPUT_PREFIXES[name]) for path in BATCH_TOOLS),
                f'{name} does not track both batch tools')
    sources = work/'snapshot'
    paths = {run_all.SCRIPTS[name] for name in CHECKS} | set(BATCH_TOOLS)
    paths.update(path for path in run_all.GLOBAL_INPUT_PREFIXES if (ROOT/path).is_file())
    for name in sorted(paths):
        path = sources/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT/name).read_bytes())
    snapshot = run_all.reuse_input_digests(sources)
    rows = [dict(name=name, status='pass', counts={}, tool_versions={}, wall_seconds=1.0)
            for name in run_all.check_order()]
    fingerprint = 'interop-fixture'
    published = dict.fromkeys(run_all.CHECKS, 'kit:' + digest(b'published fixture'))
    seconds, budget = 1.0, 1
    table = run_all.render(rows, seconds, budget).encode('utf-8')
    record = dict(schema_version=run_all.RESULTS_SCHEMA_VERSION, cold=True, reused_checks=[], results=rows,
                  tool_fingerprint=fingerprint, input_digests=published, reuse_input_digests=snapshot,
                  inputs_sha256=run_all.input_binding(published, snapshot), status_sha256=digest(table),
                  exit_code=0, wall_seconds=seconds, process_budget=budget)
    prior = work/'results.json'
    prior.write_bytes(canonical(record))
    reused = run_all.reusable_rows(prior, snapshot, fingerprint)
    require(sorted(reused) == list(CHECKS)
            and all(row['reused'] and row['wall_seconds'] == 0 for row in reused.values()),
            'Identical inputs did not reuse all four clean rows')
    with patch.object(run_all, 'check_order', return_value=list(CHECKS)), patch.object(run_all, 'BUILD', work), \
            patch.object(run_all, 'run_one') as launch:
        scheduled = run_all.run_checks(1, reused=reused)
        require(launch.call_count == 0 and scheduled == [reused[name] for name in CHECKS],
                'Runner launched a check with a reusable row')

    def publication():
        with run_all.open_directory(work) as directory:
            return set_version.result_inputs(table, run_all, directory=directory, publishing=True)

    require(run_all.valid_digests(published, publication=True) and not run_all.valid_digests(published),
            'Publication and reuse digest formats are no longer distinct')
    with patch.object(set_version, 'input_digests', return_value=published):
        require(publication().keys() == run_all.CHECKS.keys(), 'Cold results did not bind every registered check')
    result = dict(reused=sorted(reused), launches=0, cold_publication='accepted')
    if controls:
        changed = sources/BATCH_TOOLS[0]
        changed.write_bytes(changed.read_bytes() + b'\n')
        after = run_all.reusable_rows(prior, run_all.reuse_input_digests(sources), fingerprint)
        require(sorted(after) == ['models/grid'], 'Batch tool tamper invalidated the wrong runner rows')
        for change in (dict(cold=False), dict(reused_checks=['cells']),
                       dict(results=[dict(row, reused=True) if row['name'] == 'cells' else row for row in rows])):
            prior.write_bytes(canonical({**record, **change}))
            require_refusal(publication, ValueError, 'Status publication requires cold check results')
        result.update(reused_after_tamper=sorted(after), refused_publication=['non_cold', 'reuse_list', 'reused_row'])
    return result


def elastic_evidence(work, *, controls):
    path = work/'slots.json'
    valid = []
    for granted in (1, 3, 4):
        run_all._write_slot_grant(path, granted, 4)
        with patch.object(common.os, 'open', wraps=os.open) as open_file:
            actual = common._read_elastic_grant(path, 1)
        require(actual == (granted, 4), f'Elastic grant {granted} was not accepted')
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        require(open_file.call_args_list == [((path, flags), {})], 'Elastic grants require a pinned nonblocking read')
        valid.append(list(actual))
    result = dict(grants=valid)
    if controls:
        alias = work/'slot-link'
        alias.symlink_to(path)
        message = 'valid slot grant'
        require_refusal(lambda: common._read_elastic_grant(alias, 1), ValueError, message)
        for granted, capacity in ((0, 4), (5, 4), (4, 65), (True, 4)):
            run_all._write_slot_grant(path, granted, capacity)
            require_refusal(lambda: common._read_elastic_grant(path, 1), ValueError, message)
        result['refused'] = ['symlink', 'below_base', 'above_capacity', 'above_maximum', 'boolean_integer']
    return result


def _call_name(func):
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)


_SUBPROCESS_APIS = frozenset(f'subprocess.{name}' for name in ('run', 'Popen', 'call', 'check_call', 'check_output'))
_PROJECT_LAUNCH_ENV = {
    'checks.common.command': 'extra_env',
    'checks.mixed.execution.child_process': 'env',
    'checks.mixed.execution.run_process': 'env',
    'checks.mixed.execution.timed_command': 'extra_env',
    'checks.mixed.execution.timed_run': 'env',
    'checks.models.libraries.cpu_process': 'env',
    'tools.zpdk45_drc.run_tool': 'env',
}
_THREAD_ENV_HELPERS = frozenset(f'{module}.single_thread_env' for module in (
    'checks.common', 'checks.mixed.execution', 'tests.test_omp_thread_limit',
))
_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_DYNAMIC_ATTRIBUTES = {'__dict__', '__setattr__', '__delattr__'}
_DYNAMIC_CALLS = {'setattr', 'delattr', 'vars', 'locals', 'globals'}


def _reference_parts(node):
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute) and (parts := _reference_parts(node.value)):
        return (*parts, node.attr)
    return ()


class _AuditBindings:
    def __init__(self, tree, nodes, parents):
        self.parents = parents
        self.imports = {}
        self.bindings = {}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = tuple(alias.name.split('.'))
                    spelling = (alias.asname,) if alias.asname else parts
                    self.imports[spelling[0]] = (spelling, parts, alias)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                for alias in node.names:
                    spelling = (alias.asname or alias.name,)
                    self.imports[spelling[0]] = (spelling, (*node.module.split('.'), alias.name), alias)

        self.modified_members = set()
        for node in nodes:
            names = _binding_names(node)
            if names:
                scope = next(self.scopes(node))
                for name in names:
                    self.bindings.setdefault((scope, name), []).append(node)
                    if isinstance(node, ast.Global) and scope is not tree:
                        self.bindings.setdefault((tree, name), []).append(node)
            if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
                path, _ = self.import_path(node)
                self.modified_members.add(path)

    def scopes(self, node):
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, _SCOPES):
                yield node

    def unshadowed(self, node, name, imported=None):
        # Refuse competing bindings anywhere in an enclosing scope, including
        # class bodies, without assuming when any given statement executes.
        for scope in self.scopes(node):
            bindings = self.bindings.get((scope, name), [])
            if bindings != ([imported] if imported is not None and isinstance(scope, ast.Module) else []):
                return False
            if self.bindings.get((scope, '*')):
                return False
        return True

    def import_path(self, node):
        parts = _reference_parts(node)
        if parts and parts[0] in self.imports:
            spelling, origin, alias = self.imports[parts[0]]
            if parts[:len(spelling)] == spelling and len(parts) <= len(spelling) + 1:
                return '.'.join((*origin, *parts[len(spelling):])), alias
        return None, None

    def trusted_reference(self, node):
        path, alias = self.import_path(node)
        if path is not None and path not in self.modified_members:
            if self.unshadowed(node, alias.asname or alias.name.split('.')[0], alias):
                return path
        return None


def _launch_env(call, origin):
    if origin == 'checks.models.libraries.cpu_process' and len(call.args) == 4:
        return call.args[3]
    parameter = 'env' if origin in _SUBPROCESS_APIS else _PROJECT_LAUNCH_ENV.get(origin)
    if parameter is not None:
        return next((kw.value for kw in call.keywords if kw.arg == parameter), None)
    return None


def _base_launch_calls(path, tree, nodes, bindings, hits):
    # Match the frozen scanner's command qualification. On a flagged line,
    # check every launch independently, including direct environments.
    parents = bindings.parents

    def scope(node):
        while node is not tree and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            node = parents[node]
        return node

    definitions = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    definitions.setdefault((scope(node), target.id), []).append(node)

    def resolve(node, at):
        if isinstance(node, ast.Name):
            local = scope(at)
            while True:
                previous = [d for d in definitions.get((local, node.id), ()) if d.lineno < at.lineno]
                if previous:
                    definition = max(previous, key=lambda d: d.lineno)
                    return resolve(definition.value, definition)
                if local is tree:
                    break
                local = scope(parents[local])
        return node

    for call in nodes:
        if not isinstance(call, ast.Call) or not call.args or call.lineno not in hits:
            continue
        if _call_name(call.func) not in LAUNCH_APIS:
            origin, _ = bindings.import_path(call.func)
            if origin not in _SUBPROCESS_APIS and origin not in _PROJECT_LAUNCH_ENV:
                continue
        name = ast.unparse(call.func)
        first = resolve(call.args[0], call)
        second = resolve(call.args[1], call) if len(call.args) > 1 else None
        recipe = path == 'checks/pex/post_sim/check.py' and {'sh', '-c'} <= strings(first)
        if command_arguments(first, second) is None and not recipe:
            continue
        if path in HASH_FROZEN_EXEMPTIONS or (path, name) in SIMULATE_DELEGATES or name == 'guarded_spice_command':
            continue
        if name in ('native.invoke', 'self.invoke') and isinstance(first, ast.Constant) and first.value == 'ngspice':
            continue
        if path == 'checks/models/live_spice.py' and name == 'run_process':
            continue
        yield call


def _dict_literal_omits_omp_limit(node):
    return isinstance(node, ast.Dict) and all(
        isinstance(key, ast.Constant) and key.value != 'OMP_THREAD_LIMIT' for key in node.keys
    )


def _is_builtin_dict_call(node, bindings):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'dict'
            and bindings.unshadowed(node.func, 'dict'))


def _is_safe_mapping_expr(node, bindings, resolve_local):
    if isinstance(node, ast.Name) and resolve_local is not None:
        if (value := resolve_local(node)) is not None:
            return _is_safe_mapping_expr(value, bindings, resolve_local)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return (_is_safe_mapping_expr(node.left, bindings, resolve_local)
                and _is_safe_mapping_expr(node.right, bindings, resolve_local))
    if isinstance(node, ast.Call):
        return _is_builtin_dict_call(node, bindings) or bindings.trusted_reference(node.func) in _THREAD_ENV_HELPERS
    return isinstance(node, ast.Dict) or bindings.trusted_reference(node) == 'os.environ'


def _is_pinned_env_expr(node, bindings, resolve_local=None):
    if isinstance(node, ast.Call):
        if bindings.trusted_reference(node.func) in _THREAD_ENV_HELPERS:
            # An unpacked keyword can supply an otherwise absent limit.
            limits = [kw.value for kw in node.keywords if kw.arg == 'omp_thread_limit']
            if not limits:
                return all(kw.arg is not None for kw in node.keywords)
            return len(limits) == 1 and isinstance(limits[0], ast.Constant) and limits[0].value in (1, '1')
        if _is_builtin_dict_call(node, bindings):
            limits = [kw.value for kw in node.keywords if kw.arg == 'OMP_THREAD_LIMIT']
            return len(limits) == 1 and isinstance(limits[0], ast.Constant) and limits[0].value == '1' and all(
                kw.arg is not None or _is_pinned_env_expr(kw.value, bindings, resolve_local) for kw in node.keywords
            )
    if isinstance(node, ast.Dict):
        for key, value in reversed(list(zip(node.keys, node.values))):
            if key is None:
                return _is_pinned_env_expr(value, bindings, resolve_local)
            if not isinstance(key, ast.Constant):
                return False  # A computed key can override the cap.
            if key.value == 'OMP_THREAD_LIMIT':
                return isinstance(value, ast.Constant) and value.value == '1'
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_safe_mapping_expr(node.left, bindings, resolve_local) and (
            _is_pinned_env_expr(node.right, bindings, resolve_local)
            or (_dict_literal_omits_omp_limit(node.right) and _is_pinned_env_expr(node.left, bindings, resolve_local))
        )
    if isinstance(node, ast.Name) and resolve_local is not None:
        return _is_pinned_env_expr(resolve_local(node), bindings, resolve_local)
    return False


def _single_assignment(statement):
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        return statement.targets[0], statement.value
    if isinstance(statement, ast.AnnAssign) and statement.value is not None:
        return statement.target, statement.value
    return None, None


def _binding_names(node):
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return (node.id,)
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.ExceptHandler,
                         ast.MatchAs, ast.MatchStar)):
        return (node.name,)
    if isinstance(node, ast.MatchMapping):
        return (node.rest,)
    if isinstance(node, ast.alias):
        return (node.asname or node.name.split('.')[0],)
    if isinstance(node, (ast.arg, ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple)):
        return (node.arg if isinstance(node, ast.arg) else node.name,)
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return node.names
    return ()


def _is_dynamic_env_access(node):
    return ((isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_ATTRIBUTES)
            or (isinstance(node, ast.Call) and _call_name(node.func) in _DYNAMIC_CALLS))


def _local_env_is_pinned(fn, at, value, bindings):
    parents = bindings.parents
    definitions = {}
    local_targets = set()
    for statement in fn.body:
        target, rhs = _single_assignment(statement)
        if isinstance(target, ast.Name):
            definitions.setdefault(target.id, []).append((statement, rhs))
            local_targets.add(target)

    used_loads = set()
    first_definition = {}

    def resolve_local(load):
        position = (load.lineno, load.col_offset)
        for statement, rhs in reversed(definitions.get(load.id, ())):
            end = (statement.end_lineno, statement.end_col_offset)
            if end <= position:
                used_loads.add(load)
                first_definition[load.id] = min(first_definition.get(load.id, end), end)
                return rhs  # Each step moves backward through the function body.
        return None

    def executes_in_fn(node):
        scope = parents[node]
        while not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)):
            scope = parents[scope]
        return scope is fn

    if not _is_pinned_env_expr(value, bindings, resolve_local):
        return False
    use_position = (at.lineno, at.col_offset)
    for node in ast.walk(fn):
        if _is_dynamic_env_access(node):
            return False
        if (isinstance(node, ast.Return) and (node.lineno, node.col_offset) < use_position
                and executes_in_fn(node)):
            return False
        # A local feeding the environment must keep its proven binding and
        # stay private, including after it could alias the instance attribute.
        if isinstance(node, (ast.Global, ast.Nonlocal)) and first_definition.keys() & set(node.names):
            return False
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            end = first_definition.get(node.id)
            if end is not None and node not in used_loads and (
                (node.lineno, node.col_offset) >= end or not executes_in_fn(node)
            ):
                return False
        elif node not in local_targets:
            for name in _binding_names(node):
                end = first_definition.get(name)
                if end is not None and (node.lineno, node.col_offset) >= end:
                    return False
    return True


def _instance_receiver(method):
    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
        positional = method.args.posonlyargs + method.args.args
        if positional:
            return positional[0].arg
    return None


def _class_keeps_env(cls, init, attr, approved_target, bindings):
    parents = bindings.parents
    nodes = list(ast.walk(cls))
    receivers = {
        receiver for node in nodes if isinstance(node, ast.ClassDef)
        for method in node.body if (receiver := _instance_receiver(method)) is not None
    }
    protected = {attr, '__init__', '__setattr__', '__getattribute__', '__getattr__'}
    for node in nodes[1:]:
        if _is_dynamic_env_access(node):
            return False
        names = _binding_names(node)
        if not isinstance(node, ast.arg) and receivers.intersection(names):
            return False
        if node is not init and protected.intersection(names):
            scope = parents[node]
            while not isinstance(scope, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                scope = parents[scope]
            if scope is cls:
                return False  # A descriptor or hook can replace normal initialization or lookup.
        if isinstance(node, ast.Name) and node.id in receivers:
            field = parents[node]
            # A bare receiver can escape through an alias, helper, or reflection
            # such as setattr, delattr, vars or getattr.
            if not isinstance(field, ast.Attribute) or field.attr in (
                '__class__', '__getattribute__', '__getattr__',
            ):
                return False
        # A parameter or another attribute can refer to the same instance.
        if not isinstance(node, ast.Attribute) or node.attr != attr or node is approved_target:
            continue
        if not isinstance(node.ctx, ast.Load):
            return False
        use = parents[node]
        if isinstance(use, ast.Attribute) and use.attr in ('copy', 'get', 'items', 'keys', 'values'):
            invocation = parents[use]
            if isinstance(invocation, ast.Call) and invocation.func is use:
                continue
        call = parents[use] if isinstance(use, ast.keyword) else use
        if isinstance(call, ast.Call) and _launch_env(call, bindings.trusted_reference(call.func)) is node:
            continue
        return False
    return True


def _uses_receiver_in_call(statement, receiver):
    return any(
        _call_name(node.func) == 'super'
        or any(isinstance(part, ast.Name) and part.id == receiver for part in ast.walk(node))
        for node in ast.walk(statement) if isinstance(node, ast.Call)
    )


def _class_references_are_safe(cls, tree, bindings):
    parents = bindings.parents
    nodes = list(ast.walk(tree))
    import_targets = {}
    for statement in tree.body:
        if not isinstance(statement, ast.Import):
            continue
        for alias in statement.names:
            path = tuple(alias.name.split('.'))
            root = alias.asname or path[0]
            import_targets.setdefault(root, set()).add(path if alias.asname else path[:1])

    def canonical_paths(parts):
        if parts:
            for path in import_targets.get(parts[0], ()):
                yield (*path, *parts[1:])

    assigned_members = {
        path for node in nodes
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load)
        for path in canonical_paths(_reference_parts(node))
    }

    def safe_base(base, other):
        parts = _reference_parts(base)
        if not parts or cls.name in parts:
            return False
        root = parts[0]
        # A class's base expressions are evaluated outside its own body.
        for scope in bindings.scopes(other):
            if bindings.bindings.get((scope, '*')) or (scope is not tree and bindings.bindings.get((scope, root))):
                return False
        definitions = bindings.bindings.get((tree, root), [])
        if not definitions:
            return len(parts) == 1 and isinstance(getattr(builtins, root, None), type)
        if len(definitions) != 1:
            return False
        definition, = definitions
        if isinstance(definition, ast.alias):
            imported = parents[definition]
            if parents[imported] is not tree:
                return False
            if len(parts) == 1:
                return True
            return isinstance(imported, ast.Import) and all(
                path[:end] not in assigned_members
                for path in canonical_paths(parts) for end in range(2, len(path)+1)
            )
        # All other classes' bases are checked below, including this definition's.
        return (len(parts) == 1 and isinstance(definition, ast.ClassDef) and parents[definition] is tree
                and not definition.decorator_list and not definition.keywords)

    for node in nodes:
        if isinstance(node, ast.ImportFrom) and any(alias.name == cls.name for alias in node.names):
            return False
        if (isinstance(node, ast.Call) and _call_name(node.func) in ('setattr', 'delattr') and node.args
                and any(canonical_paths(_reference_parts(node.args[0])))):
            return False
        if isinstance(node, ast.ClassDef) and node is not cls and not all(safe_base(base, node) for base in node.bases):
            return False
        # A class reference outside a constructor call can escape through an alias.
        if isinstance(node, (ast.Name, ast.Attribute)) and _call_name(node) == cls.name:
            use = parents[node]
            if not isinstance(use, ast.Call) or use.func is not node:
                return False
    return True


def _call_has_safe_self_env(call, env, tree, bindings):
    if not isinstance(env, ast.Attribute) or not isinstance(env.value, ast.Name):
        return False

    parents = bindings.parents
    body_node = call
    method = parents[body_node]
    while method is not tree and not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                         ast.Lambda, ast.ClassDef)):
        body_node, method = method, parents[method]
    if _instance_receiver(method) != env.value.id or method.decorator_list or body_node not in method.body:
        return False
    cls = parents[method]
    if not isinstance(cls, ast.ClassDef) or cls.bases or cls.keywords or cls.decorator_list:
        return False
    if not _class_references_are_safe(cls, tree, bindings):
        return False
    initializers = [node for node in cls.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == '__init__']
    if len(initializers) != 1 or not isinstance(initializers[0], ast.FunctionDef):
        return False
    init = initializers[0]
    receiver = _instance_receiver(init)
    if receiver is None or init.decorator_list:
        return False
    assignments = []
    for statement in init.body:
        target, rhs = _single_assignment(statement)
        if (isinstance(target, ast.Attribute) and target.attr == env.attr
                and isinstance(target.value, ast.Name) and target.value.id == receiver):
            assignments.append((statement, target, rhs))
    if len(assignments) != 1:
        return False
    assignment, target, rhs = assignments[0]
    if method is init and assignment.lineno >= call.lineno:
        return False
    if any(_uses_receiver_in_call(statement, receiver) for statement in init.body[:init.body.index(assignment)]):
        return False
    if _uses_receiver_in_call(rhs, receiver):
        return False
    return _local_env_is_pinned(init, assignment, rhs, bindings) and _class_keeps_env(
        cls, init, env.attr, target, bindings
    )


def audit_uncapped_launchers(path, source):
    base_hits = uncapped_launchers(path, source)
    if not base_hits:
        return []

    tree = ast.parse(source, filename=path)
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    bindings = _AuditBindings(tree, nodes, parents)

    def safe_call(call):
        env = _launch_env(call, bindings.trusted_reference(call.func))
        if _is_pinned_env_expr(env, bindings) or _call_has_safe_self_env(call, env, tree, bindings):
            return True
        scope = next(bindings.scopes(call))
        return (env is not None and isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _local_env_is_pinned(scope, call, env, bindings))

    by_line = {int(hit.rsplit(':', 1)[1]): [] for hit in base_hits}
    for call in _base_launch_calls(path, tree, nodes, bindings, by_line):
        by_line[call.lineno].append(call)
    return [f'{path}:{line}' for line, calls in by_line.items()
            if not calls or not all(map(safe_call, calls))]


def omp_scan(root, trees):
    files = sorted(path for tree in trees for path in (root/tree).rglob('*.py'))
    hits = []
    for path in files:
        relative = path.relative_to(root).as_posix()
        if relative not in HASH_FROZEN_EXEMPTIONS:
            hits.extend(audit_uncapped_launchers(relative, path.read_bytes()))
    return len(files), sorted(hits)


def omp_evidence(*, controls):
    count, missing = omp_scan(ROOT, OMP_SCOPE)
    require(not missing, 'Uncapped production launchers: ' + ', '.join(missing))
    _, advisory = omp_scan(ROOT, LEGACY_SCOPE)
    base = dict.fromkeys(THREADS, '8')
    expected = {**THREADS, **EXTRA_ENV}
    require(single_thread_env(base, extra=EXTRA_ENV) == expected, 'Native environment did not preserve caps and extras')
    require(single_thread_env(dict(base, OMP_THREAD_LIMIT='1'), extra=EXTRA_ENV, omp_thread_limit=8) == expected,
            'Native environment loosened an inherited cap')
    result = dict(scope=list(OMP_SCOPE), scanned=count, uncapped=missing, environment=expected)
    if controls:
        path = 'tools/synthetic_launcher.py'
        source = "import subprocess\nsubprocess.run(['ngspice', '-b', 'probe.cir'])\n"
        detected = audit_uncapped_launchers(path, source)
        require(detected == [f'{path}:2'], 'OpenMP audit missed its uncapped launcher control')
        result['synthetic_uncapped'] = detected
    return result, advisory


def cell_views(work, cell):
    layout, netlist = work/f'{cell.name}.gds', work/f'{cell.name}.cdl'
    write_gds(abut(cell), layout)
    netlist.write_text(cdl(cell), encoding='utf-8')
    return layout, netlist


def require_lvs_circuit(report, cell):
    nodes = lvs._extraction_nodes(report.read_text(encoding='utf-8'))
    layouts = [node[1] for node in nodes if isinstance(node, tuple) and node[0] == 'layout']
    require(len(layouts) == 1, f'LVS report for {cell} must contain one layout')
    fields = [node for node in layouts[0] if isinstance(node, tuple)]
    tops = [values for tag, values in fields if tag == 'top']
    circuits = [values[:1] for tag, values in fields if tag == 'circuit']
    require(tops == [[cell]] and [cell] in circuits, f'LVS report circuit does not match {cell}')


def batch_evidence(work, cells, kind):
    suffix = '.lyrdb' if kind == 'drc' else '.lvsdb'
    entries = []
    for name, (layout, netlist) in cells.items():
        entry = dict(id=name, layout=str(layout), report=str(work/(name+suffix)))
        if kind == 'lvs':
            entry.update(netlist=str(netlist), cell=name)
        entries.append(entry)
    if kind == 'drc':
        layout = work/'poly-spacing.gds'
        write_gds(negative(abut(build('NAND2_X1')), 'poly_spacing'), layout)
        entry = dict(id='poly-spacing', layout=str(layout), report=str(work/'poly-spacing.lyrdb'))
    else:
        layout, netlist = cell_views(work, build('AOI211_X1'))
        netlist.write_text(swapped_input(), encoding='utf-8')
        entry = dict(id='swapped-input', layout=str(layout), report=str(work/'swapped-input.lvsdb'),
                     netlist=str(netlist), cell='AOI211_X1')
    # Keep the fault between clean jobs to detect contamination in either direction.
    entries.insert(1, entry)
    manifest, summary = work/f'{kind}-jobs.json', work/f'{kind}-summary.json'
    manifest.write_bytes(canonical(entries))
    result = run_cli((str(ROOT/f'tools/zpdk45_{kind}.py'),), '--batch', manifest, '--summary', summary,
                     '--timeout', '120', cwd=work, extra={'TMPDIR': str(work)})
    rows = parse_json(summary.read_bytes())
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f'Invalid {kind.upper()} batch output')
    if any(row.get('returncode') == 2 for row in rows):
        raise ValueError(f'{kind.upper()} batch tool error: ' +
                         ', '.join(str(row.get('error')) for row in rows if isinstance(row, dict)))
    require(result.returncode == 1 and len(rows) == len(entries), f'{kind.upper()} batch exit or length')
    evidence = {}
    if kind == 'drc':
        doc = drc.generate.load_tech(ROOT/'tech')
    for entry, row in zip(entries, rows, strict=True):
        name = entry['id']
        fault = name not in cells
        status = ('violation' if fault else 'clean') if kind == 'drc' else ('mismatch' if fault else 'match')
        require(canonical(row) == canonical(dict(id=name, report=entry['report'], error=None,
                                                 returncode=int(fault), status=status)),
                f'{kind.upper()} unexpected result for {name}: {row}')
        report = Path(entry['report'])
        require(report.stat().st_size > 0, f'{kind.upper()} missing report for {name}')
        evidence[name] = dict(status=row['status'], returncode=row['returncode'])
        if kind == 'drc':
            cell = 'NAND2_X1' if fault else name
            tops = [node.text for node in ET.parse(report).findall('top-cell')]
            require(tops == [cell], f'DRC report top cell does not match {cell}: {tops}')
            counts, warnings = drc.report_counts(report, doc)
            violations = {rule: count for rule, count in counts.items() if rule not in warnings}
            require(set(violations) == ({'POLY.2'} if fault else set()), f'DRC markers for {name}: {violations}')
            evidence[name]['non_density_violations'] = violations
        else:
            require_lvs_circuit(report, entry['cell'])
    return dict(exit_code=result.returncode, entries=evidence)


def erc_evidence(work, inverter):
    domains, report = work/'domains.json', work/'erc.json'
    core = dict(power='VDD', ground='VSS', nominal_v=1.0, max_v=1.1)

    def invoke(netlist, top, supply):
        domains.write_bytes(canonical(dict(domains={'core': supply})))
        result = run_cli((str(ROOT/STANDALONE[0]),), '--netlist', netlist, '--top', top,
                         '--domains', domains, '--out', report, cwd=work)
        row = parse_json(report.read_bytes())
        rules_found = sorted({violation['rule'] for violation in row['violations']})
        require(row['top'].casefold() == top.casefold() and row['devices_checked'] > 0, f'ERC did not check {top}')
        return dict(exit_code=result.returncode, status=row['status'], rules=rules_found,
                    violations=len(row['violations']))

    observed = dict(clean=invoke(inverter, 'INV_X1', core))
    require(observed['clean'] == dict(exit_code=0, status='pass', rules=[], violations=0), 'ERC rejected INV_X1')
    fault = work/'thin-oxide.cdl'
    fault.write_text('.SUBCKT THIN_OXIDE A Y VDD VSS\n'
                     'Mp Y A VDD VDD pfet_core\nMn Y A VSS VSS nfet_core\n.ENDS THIN_OXIDE\n',
                     encoding='utf-8')
    observed['overvoltage'] = invoke(fault, 'THIN_OXIDE', dict(core, nominal_v=1.8, max_v=1.8))
    row = observed['overvoltage']
    require(row['exit_code'] == 1 and row['status'] == 'fail' and row['rules'] == [ERC_OVERVOLTAGE],
            f'ERC missed the thin-oxide control: {row}')
    return observed


def qualification_evidence(*, controls):
    try:
        matrix = qualification.load_matrix(root=ROOT)

        def probe(row):
            device, corner, temp, supply = row
            return qualification.require_qualified(device, corner=corner, temperature_c=temp, vdd_v=supply,
                                                   matrix=matrix)

        for row in QUALIFIED:
            probe(row)
    except qualification.QualificationError as exc:
        raise Regression(f'Expected qualified model: {exc}') from exc
    observed = dict(accepted=[list(row) for row in QUALIFIED])
    if controls:
        for row in UNQUALIFIED:
            require_refusal(lambda: probe(row), qualification.QualificationError, row[0])
        observed['refused'] = [list(row) for row in UNQUALIFIED]
    return observed


def kelvin_evidence(*, controls):
    require(kelvin.VIA_RELATIVE_TOLERANCE == 0.02, 'Kelvin via tolerance changed')
    path = ROOT/'tech'/corners.FILENAME
    selected = corners.parse_corners(path.read_bytes(), path.name)
    table = rules.build_rule_table(rules.load_stack())
    rows = {row['layer']: row for row in table['rows']}
    coupon = kelvin.via_chain(kelvin.Inputs(ROOT))
    parts = {name: list(kelvin.analytical_parts(coupon, rows, selected[name])) for name in kelvin.CORNERS}
    require(kelvin.CORNERS == ('low', 'typ', 'high'), 'Kelvin corner order changed')
    require(all(0 < low < typ < high for low, typ, high in zip(*parts.values(), strict=True)),
            'Kelvin wire, via and access must increase at every corner')
    measurements = {
        name: dict(wire_analytic_ohm=wire, via_analytic_ohm=via, access_analytic_ohm=access,
                   analytic_ohm=wire+via, r_4t_ohm=wire+via, r_2t_ohm=wire+via+access, r_end_access_ohm=access)
        for name, (wire, via, access) in parts.items()
    }
    for name, row in measurements.items():
        kelvin.require_kelvin(row, name)
    kelvin.require_monotonic(measurements, coupon.name)
    observed = dict(parts_ohm=parts, via_relative_tolerance=kelvin.VIA_RELATIVE_TOLERANCE)
    if controls:
        row = measurements['low']
        scaled = float(selected['low'].via_r_per_cut_multiplier)
        via1 = rows['via1']['res_per_cut_ohm']['value'] * len(coupon.layers['via1'])
        injected = row['analytic_ohm'] + via1*(1-scaled)
        require(round(injected, 3) == 63.550, f'Unexpected Kelvin unscaled via1 total: {injected}')
        kelvin.compare(injected, row['analytic_ohm'], 'unscaled via1 total')
        fault = dict(row, r_4t_ohm=injected, r_2t_ohm=injected+row['r_end_access_ohm'])
        require_refusal(lambda: kelvin.require_kelvin(fault, 'unscaled via1 low'), AssertionError, 'via residual')
        observed['unscaled_via1_low'] = dict(total_ohm=63.55, total='accepted', via_residual='refused')
    return observed


def live_evidence(work):
    cells = {name: cell_views(work, build(name)) for name in BATCH_CELLS}
    return dict(drc=batch_evidence(work, cells, 'drc'), lvs=batch_evidence(work, cells, 'lvs'),
                erc=erc_evidence(work, cells['INV_X1'][1]),
                qualification=qualification_evidence(controls=True), kelvin=kelvin_evidence(controls=True))


def seal_evidence():
    actual = {name: digest((ROOT/name).read_bytes()) for name in FROZEN_SEALS}
    require(actual == FROZEN_SEALS, 'Frozen seal SHA-256 drift')
    return actual


def write_receipt(stage, record):
    write_private_file(stage/RECEIPT, canonical({**record, 'receipt_sha256': digest(canonical(record))}))


def validate_live(live):
    fields(live, {'drc', 'lvs', 'erc', 'qualification', 'kelvin'}, 'native evidence')
    for kind, fault_name, good, bad in (('drc', 'poly-spacing', 'clean', 'violation'),
                                        ('lvs', 'swapped-input', 'match', 'mismatch')):
        batch = live[kind]
        fields(batch, {'exit_code', 'entries'}, f'{kind} batch')
        entries = batch['entries']
        fields(entries, {*BATCH_CELLS, fault_name}, f'{kind} rows')
        if type(batch['exit_code']) is not int or batch['exit_code'] != 1:
            raise ValueError(f'Invalid {kind} exit code')
        for name, row in entries.items():
            fault = name == fault_name
            expected = dict(returncode=int(fault), status=bad if fault else good)
            if kind == 'drc':
                counts = row.get('non_density_violations') if isinstance(row, dict) else None
                fields(counts, {'POLY.2'} if fault else set(), 'DRC counts')
                if any(type(n) is not int or n <= 0 for n in counts.values()):
                    raise ValueError('Invalid DRC counts')
                expected['non_density_violations'] = counts
            if canonical(row) != canonical(expected):
                raise ValueError(f'Invalid {kind} verdict for {name}')
    erc = live['erc']
    fields(erc, {'clean', 'overvoltage'}, 'ERC evidence')
    if canonical(erc['clean']) != canonical(dict(exit_code=0, status='pass', rules=[], violations=0)):
        raise ValueError('Invalid clean ERC row')
    fault = erc['overvoltage']
    fields(fault, {'exit_code', 'status', 'rules', 'violations'}, 'ERC fault')
    count = fault['violations']
    expected = dict(exit_code=1, status='fail', rules=[ERC_OVERVOLTAGE], violations=count)
    if type(count) is not int or count < 1 or canonical(fault) != canonical(expected):
        raise ValueError('Invalid ERC control verdict')
    for key, expected in (('qualification', qualification_evidence(controls=True)),
                          ('kelvin', kelvin_evidence(controls=True))):
        if canonical(live[key]) != canonical(expected):
            raise ValueError(f'Invalid {key} evidence')


def validate_record(raw, *, allow_partial):
    record = parse_json(raw)
    fields(record, {'schema', 'live', 'controls', 'registration', 'ledger', 'reuse', 'elastic', 'omp',
                    'advisory_legacy_sites', 'seals', 'native', 'negative', 'receipt_sha256'}, 'receipt')
    if canonical(record) != raw:
        raise ValueError('Receipt is not canonical UTF-8 JSON')
    if type(record['schema']) is not int or record['schema'] != SCHEMA:
        raise ValueError('Unknown receipt schema')
    live, controls = record['live'], record['controls']
    if type(live) is not bool or type(controls) is not bool:
        raise ValueError('Invalid receipt coverage flags')
    if not allow_partial and not (live and controls):
        raise ValueError('Partial receipt requires --allow-partial')
    checksum = record.pop('receipt_sha256')
    if checksum != digest(canonical(record)):
        raise ValueError('Receipt SHA-256 mismatch')
    ledger_report = record['ledger']
    fields(ledger_report, {'families', 'verify_sha256'}, 'ledger evidence')
    if (ledger_report['families'] != LEDGER_FAMILIES or not isinstance(ledger_report['verify_sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', ledger_report['verify_sha256'])):
        raise ValueError('Invalid ledger evidence')
    omission = verified_omission_path(ledger_report['verify_sha256'])
    reuse = dict(reused=list(CHECKS), launches=0, cold_publication='accepted')
    elastic = dict(grants=[[1, 4], [3, 4], [4, 4]])
    negative = None
    if controls:
        reuse.update(reused_after_tamper=['models/grid'], refused_publication=['non_cold', 'reuse_list', 'reused_row'])
        elastic['refused'] = ['symlink', 'below_base', 'above_capacity', 'above_maximum', 'boolean_integer']
        negative = dict(ledger_omission=omission, hardening=hardening_verdicts())
    advisory = record['advisory_legacy_sites']
    if (not isinstance(advisory, list)
            or any(not isinstance(site, str) or not LEGACY_SITE.fullmatch(site)
                   for site in advisory)
            or advisory != sorted(set(advisory))):
        raise ValueError('Invalid legacy launcher advisory')
    omp, live_advisory = omp_evidence(controls=controls)
    expected = dict(registration=registration(), reuse=reuse, elastic=elastic, omp=omp,
                    advisory_legacy_sites=live_advisory,
                    seals=seal_evidence(), negative=negative)
    for key, value in expected.items():
        if canonical(record[key]) != canonical(value):
            raise ValueError(f'Invalid {key} evidence')
    if live:
        validate_live(record['native'])
    elif record['native'] is not None:
        raise ValueError('Unexpected native evidence')
    return {**record, 'receipt_sha256': checksum}


def verify(directory, *, allow_partial=False):
    return validate_record(receipt_bytes(directory), allow_partial=allow_partial)


def publish(out, record):
    with stage_output(out) as stage:
        write_receipt(stage, record)


def hardening_verdicts():
    return {**dict.fromkeys(HARDENING, 2), 'private_group_0775': 0}


def hardening_evidence(work, record):
    """Run the CLI refusal paths against staged receipts in private scratch."""
    parent = work/'parent'
    parent.mkdir(mode=0o700)
    out = parent/'existing'
    fixture = dict(record, controls=False, native=None, live=False, negative=None)
    fixture['reuse'] = {key: record['reuse'][key] for key in ('reused', 'launches', 'cold_publication')}
    fixture['elastic'] = dict(grants=record['elastic']['grants'])
    fixture['omp'] = {key: value for key, value in record['omp'].items() if key != 'synthetic_uncapped'}
    publish(out, fixture)
    original = (out/RECEIPT).read_bytes()

    def status(args, expected, reason=''):
        with redirect_stderr(StringIO()) as stderr:
            code = main(args)
        require(code == expected and reason in stderr.getvalue(), f'Hardening control {reason}: {stderr.getvalue()}')
        return code

    def verify_args(path):
        return ['verify', '--dir', str(path), '--allow-partial']

    alias = work/'alias'
    alias.symlink_to(out, target_is_directory=True)
    observed = dict(symlink=status(verify_args(alias), 2, 'Symlink'))
    corrupt = parent/'corrupt'
    publish(corrupt, fixture)
    corrupt_receipt = corrupt/RECEIPT
    invalid = {
        'duplicate_key': (b'{"schema":1,' + original[1:], 'duplicate'),
        'nan': (original.replace(b'"schema":1', b'"schema":NaN'), 'non-finite'),
        'infinity': (original.replace(b'"schema":1', b'"schema":Infinity'), 'non-finite'),
        'boolean_integer': (canonical({**fixture, 'schema': True,
                                       'receipt_sha256': digest(canonical(dict(fixture, schema=True)))}), 'schema'),
    }
    for key, (raw, reason) in invalid.items():
        corrupt_receipt.write_bytes(raw)
        observed[key] = status(verify_args(corrupt), 2, reason)
    observed['existing_output'] = status(['capture', '--out', str(out)], 2, 'exists')

    def refuse_parent(reason):
        status(verify_args(out), 2, reason)
        return status(['capture', '--out', str(parent/'absent')], 2, reason)

    parent.chmod(0o777)
    observed['world_writable'] = refuse_parent('owner or mode')
    parent.chmod(0o775)
    private = parent/'private-group'
    group = grp.getgrgid(parent.stat().st_gid)
    owner = pwd.getpwuid(os.geteuid())
    sole_member = grp.struct_group((group.gr_name, group.gr_passwd, group.gr_gid, [owner.pw_name]))
    with patch.object(grp, 'getgrgid', return_value=sole_member), patch.object(pwd, 'getpwall', return_value=[owner]):
        publish(private, fixture)
        observed['private_group_0775'] = status(verify_args(private), 0)

    # A shared group and a foreign owner cannot be assigned by every unprivileged user.
    # Substitute only their observed metadata, then exercise the real CLI and access policy.
    shared = grp.struct_group((group.gr_name, group.gr_passwd, group.gr_gid, [owner.pw_name, 'other_member']))
    with patch.object(grp, 'getgrgid', return_value=shared):
        observed['shared_group'] = refuse_parent('not a private user group')
    parent.chmod(0o700)
    actual_fstat, target = os.fstat, parent.stat()

    def foreign_fstat(fd):
        info = actual_fstat(fd)
        if os.path.samestat(info, target):
            values = list(info)
            values[4] = info.st_uid + 1
            return os.stat_result(values)
        return info

    with patch.object(os, 'fstat', side_effect=foreign_fstat):
        observed['foreign_owner'] = refuse_parent('owner or mode')

    # An explicit named entry is refused even when it names the mapped owner.
    entries = [(1, 7, 0xffffffff), (2, 4, os.geteuid()), (4, 0, 0xffffffff),
               (16, 4, 0xffffffff), (32, 0, 0xffffffff)]
    acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
    os.setxattr(parent, 'system.posix_acl_access', acl)
    try:
        observed['posix_acl'] = refuse_parent('ACL grants named access')
    finally:
        os.removexattr(parent, 'system.posix_acl_access')
    require((out/RECEIPT).read_bytes() == original and not (parent/'absent').exists(),
            'A refusal altered an existing receipt or created an output')
    return observed


def capture(out, *, run_live=False, run_controls=False):
    out = safe_path(out)
    with stage_output(out) as stage:
        if out.exists():
            raise FileExistsError('Receipt output already exists')
        build_dir = ROOT/'build'
        build_dir.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='v21-interop-', dir=build_dir) as directory:
            work = Path(directory)
            seals = seal_evidence()
            omp, advisory = omp_evidence(controls=run_controls)
            record = dict(schema=SCHEMA, live=run_live, controls=run_controls, registration=registration(),
                          ledger=ledger_evidence(), reuse=reuse_evidence(work, controls=run_controls),
                          elastic=elastic_evidence(work, controls=run_controls), omp=omp,
                          advisory_legacy_sites=advisory, seals=seals, native=None, negative=None)
            if run_live:
                record['native'] = live_evidence(work)
            if run_controls:
                record['negative'] = dict(ledger_omission=ledger_omission(), hardening=hardening_evidence(work, record))
            seal_evidence()
            write_receipt(stage, record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    collect = commands.add_parser('capture')
    collect.add_argument('--out', required=True, type=Path)
    collect.add_argument('--run-live', action='store_true')
    collect.add_argument('--run-controls', action='store_true')
    check = commands.add_parser('verify')
    check.add_argument('--dir', required=True, type=Path)
    check.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'capture':
            capture(args.out, run_live=args.run_live, run_controls=args.run_controls)
        else:
            verify(args.dir, allow_partial=args.allow_partial)
    except (Regression, AssertionError) as exc:
        print(f'interop_closure: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ImportError, SyntaxError,
            subprocess.TimeoutExpired, ET.ParseError, drc.CLIError) as exc:
        print(f'interop_closure: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
