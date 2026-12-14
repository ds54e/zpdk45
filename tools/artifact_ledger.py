# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read-only source dependency and reseal planning for release artifacts."""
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
from collections import defaultdict
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from functools import cache
from importlib.util import resolve_name
import json
import os
from pathlib import PurePosixPath
import subprocess


ROOT = Path(__file__).resolve().parents[1]
sys.path[:] = [str(ROOT)] + [path for path in sys.path if path != str(ROOT)]

from checks.status_inputs import GIT_ATTRIBUTES

MODELS = 'models/lib/zpdk45*.lib'
STDCELLS = 'generators/digital/stdcells/**'
TOOLS_LOCK = 'env/tools.lock.json'
POWER_DIR = 'generators/digital/power'
POWER_SOURCES = f'{POWER_DIR}/*.py'
FLOW_INPUTS = ('env/*.py', 'sources/openroad-orfs-26Q2.json', 'tools/zpdk45_flow.py')
STATUS_INPUTS = (
    'checks/**', 'devices/**', 'docs/**', 'env/**', 'examples/**', 'generators/**', 'liberty/**',
    'models/**', 'sources/**', 'sram/**', 'tech/**', 'tests/**', 'tools/**', 'LICENSES/**',
    GIT_ATTRIBUTES, '.gitignore', 'CONTRIBUTING.md', 'LICENSE', 'Makefile', 'NOTICE', 'README.md', 'REUSE.toml',
)
EXPORT_IGNORED_OPTIONAL = frozenset({GIT_ATTRIBUTES})
TIMING_RECEIPT = 'liberty/record.json'
SRAM_RECEIPT = 'sram/liberty/record.json'
TIMING_CHECK_IMPORTS = (
    'checks/common.py', 'checks/cells/junction_geometry.py', 'checks/cells/oracle.py', 'checks/cells/verilog.py',
    'checks/digital/platform/fixture.py', 'checks/digital/scan_liberty.py',
    'checks/digital/simulation.py', 'checks/digital/tools/check.py',
    'checks/liberty/check.py', 'checks/liberty/history.py', 'checks/liberty/interpolation.py',
    'checks/liberty/oracle.py', 'checks/liberty/sta.py', 'checks/liberty/validation.py', 'checks/techlef/oracle.py',
    'env/check_tools.py', 'env/digital_tools.py', 'env/lock.py', 'env/python_requirement.py',
    'generators/digital/library.py', 'generators/digital/rcx/generate.py', 'generators/digital/techlef/generate.py',
)
TIMING_LAYOUT_IMPORTS = (
    'generators/digital/flow/choices.py', 'generators/digital/flow/kit_select.py',
    'generators/digital/flow/scripts.py',
    'generators/digital/platform/choices.py', 'generators/digital/platform/routing.py',
    'generators/klayout/generate.py', 'generators/klayout/lvs.py', 'generators/klayout/manifest.py',
    'generators/klayout/netlist_ref.py', 'generators/klayout/release.py', 'generators/klayout/thin/**',
    'generators/pcells/__init__.py', 'generators/pcells/contracts.py', 'generators/pcells/hvt_rules.py',
    'generators/pcells/mos.py', 'generators/pcells/passive.py', 'generators/pcells/tapvia.py',
    'generators/pex/__init__.py', 'generators/pex/coefficients.py',
    'generators/pex/field_solver.py', 'generators/pex/rules.py', 'generators/sram/timing/view_guard.py',
)
# The installer loads SRAM release validation, and the SRAM release tools
# load the installer. Both reach the timing qualifiers and kit generators.
# The converter check also exposes the compact comparator command, which
# reaches the example, schematic and model checks.
KIT_IMPORTS = (
    *TIMING_CHECK_IMPORTS, 'checks/status_inputs.py', 'checks/digital/paths/*.py',
    'checks/digital/ramp/*.py', 'checks/digital/routed.py', 'checks/drc/runtime.py',
    'checks/examples/check.py', 'checks/examples/waveforms.py', 'checks/io/spice.py', 'checks/mixed/*.py',
    'checks/models/grid/decks.py', 'checks/models/grid/readers.py', 'checks/models/hvt/criteria.py',
    'checks/models/hvt/nominal.py', 'checks/models/junction/layout.py', 'checks/models/libraries.py',
    'checks/models/live_spice.py', 'checks/models/noise/verify_source.py', 'checks/models/thkox/bench.py',
    'checks/models/thkox/criteria.py', 'checks/models/thkox/loaded.py', 'checks/models/thkox/loaded_bench.py',
    'checks/models/thkox/loaded_controls.py', 'checks/pex/*.py',
    'checks/schematic/check.py', 'checks/schematic/hvt.py', 'checks/schematic/installed.py',
    'checks/schematic/oracle.py', 'checks/schematic/thkox.py', 'checks/schematic/waveforms.py',
    'checks/sram/abstract/check.py', 'checks/sram/array/check.py', 'checks/sram/core/**',
    'checks/sram/functional/**', 'checks/sram/pilot/**', 'checks/sram/timing/**', 'checks/top/*.py',
    'examples/analog/**', 'examples/first_exercise.py', 'examples/inductor/tank/**',
    'examples/mixed/converter/layout.py', 'examples/mixed/converter/supply_budget.py',
    'examples/sram/bit/**', 'examples/sram/column/**', 'examples/sram/tile/**',
    'generators/digital/flow/**', 'generators/digital/liberty/**', 'generators/digital/librelane/**',
    'generators/digital/platform/**', 'generators/inductor/geometry.py', 'generators/inductor/segments.py',
    'generators/io/**', 'generators/klayout/**', 'generators/pcells/**', 'generators/pex/**',
    'generators/symbols/**', 'generators/top/assemble.py', 'generators/top/description.py',
    'generators/top/routing.py', 'models/corner/generate.py', 'models/corner/loader.py',
    'models/fit/__init__.py', 'models/fit/config.py', 'models/fit/hvt/__init__.py', 'models/fit/hvt/inputs.py',
    'models/fit/hvt/library.py', 'models/fit/hvt/nominal.py', 'models/fit/junction_geometry.py',
    'models/fit/log/hvt/n/solve.py', 'models/fit/log/hvt/p/fit.py', 'models/fit/log/hvt/p/guard.py',
    'models/fit/measure.py', 'models/fit/physical_oxide.py', 'models/fit/run.py', 'models/fit/scoring.py',
    'models/fit/spice.py', 'models/fit/thkox/__init__.py', 'models/fit/thkox/inputs.py',
    'models/fit/thkox/library.py', 'models/fit/thkox/nominal.py', 'models/fit/thkox/records.py',
    'models/fit/thkox/spice.py', 'models/mc/generate.py', 'models/mc/targets.py',
    'models/passive/*.py', 'tests/__init__.py', 'tests/test_sram_abstract.py',
    'tools/strict_io.py',
    'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py',
)


@dataclass(frozen=True)
class ArtifactSpec:
    """Receipt locations, checkout inputs and parent artifacts for one seal."""

    name: str
    receipt_paths: tuple[str, ...]
    input_globs: tuple[str, ...]
    depends_on: tuple[str, ...]
    reseal_hint: str
    seal_tables: tuple[str, ...] = ()
    optional: bool = False


# Receipt globs describe generated outputs under build, including suggested
# output directory names where a producer takes an explicit --out argument.
# Declaration order breaks ties between independent artifacts.
ARTIFACTS = (
    ArtifactSpec(
        'pdk_install',
        ('build/release-status/*.kit-sha256',),
        ('tech/**', 'devices/**', 'models/lib/**', STDCELLS, *KIT_IMPORTS,
         'generators/sram/*.py', 'generators/sram/*.json',
         'generators/sram/core/*.py', 'generators/sram/timing/*.py',
         TIMING_RECEIPT, 'liberty/*.lib', 'liberty/v40/*.lib', 'liberty/v40/*.json', 'liberty/v50/*.lib',
         'liberty/v50/*.json', SRAM_RECEIPT, 'sram/liberty/*.lib',
         'sram/liberty_v55/record.json', 'sram/liberty_v55/*.lib',
         'checks/examples/ldo/conditions/check.py', 'checks/examples/ldo/measure.py',
         'checks/examples/ldo/spec.json', 'checks/pex/io/**', 'checks/pex/layout_ports/**',
         'checks/pex/layout_rc/**', 'checks/pex/post_sim/**', 'tests/test_io_pex.py', 'tests/test_layout_ports.py',
         'tests/test_layout_rc.py', 'tests/test_ldo_conditions.py', 'tests/test_post_sim.py',
         'generators/mixed/__init__.py', 'generators/mixed/v45_sar10b.py', 'tools/_receipt_io.py',
         'tools/clkbuf_handoff.py', 'tools/release_closure.py', 'tools/single_die_closure.py',
         'tools/stage0_p1_m1_probes.py', 'tools/strict_io.py',
         'checks/evidence_schema.py', 'checks/kit/cold_start_ux.py', 'docs/limits.md', 'generators/digital/library.py',
         'models/capabilities.json', 'tools/code_budget_gate.py', 'tools/zpdk45_cli.py',
         'LICENSE', 'LICENSES/**', 'NOTICE', TOOLS_LOCK),
        ('stdcell_timing', 'sram_core_and_a2'),
        'Run make pdk for the selected kit version.',
    ),
    ArtifactSpec(
        'stdcell_timing',
        (TIMING_RECEIPT,),
        (MODELS, STDCELLS, 'generators/digital/liberty/**', *TIMING_CHECK_IMPORTS, *TIMING_LAYOUT_IMPORTS, TOOLS_LOCK),
        (),
        'Run python -m generators.digital.liberty.characterize and publish the selected timing views.',
        ('generators/digital/liberty/characterize/shipped_inputs.py',),
    ),
    ArtifactSpec(
        'stdcell_power',
        ('build/**/candidate-liberty/power-record.json',),
        (TIMING_RECEIPT, 'liberty/*.lib', MODELS, STDCELLS, POWER_SOURCES,
         f'{POWER_DIR}/liberty/*.py', TOOLS_LOCK),
        ('stdcell_timing',),
        'Run generators.digital.power.run and assemble production views with generators.digital.power.liberty.views.',
    ),
    ArtifactSpec(
        'clkbuf_handoff',
        ('build/**/clkbuf-handoff/handoff-manifest.json',),
        ('tools/clkbuf_handoff.py', 'checks/liberty/sram_clock_*.py', 'checks/cells/candidates/*.py',
         'checks/cells/fixtures.py', 'checks/cells/views.py', 'checks/digital/paths/*.py',
         'checks/digital/routed_power/inputs.py', 'checks/digital/routed_rc/**', 'checks/digital/routed_spef/**',
         'checks/digital/sram_ctrl/functional.py', 'checks/digital/sram_ctrl/physical.py',
         'checks/digital/sram_ctrl/power.py', 'checks/digital/sram_ctrl/routed_power.py',
         'checks/digital/sram_ctrl/routed_spef.py', 'checks/digital/sram_ctrl/score.py',
         'checks/digital/sram_ctrl/spef_handoff.py', 'checks/digital/sram_ctrl/sta.py', 'checks/guide/pages.py',
         'examples/digital/sram_ctrl/binding.py',
         'generators/digital/rcx/**', 'generators/digital/stdcells/generate.py'),
        ('pdk_install', 'stdcell_timing'),
        'Run python -m tools.clkbuf_handoff build against the rebuilt kit.',
    ),
    ArtifactSpec(
        'clkbuf_power',
        ('build/**/clkbuf-power*/views/power-record.json',),
        (f'{POWER_DIR}/__init__.py', f'{POWER_DIR}/bench.py', f'{POWER_DIR}/inventory.py',
         f'{POWER_DIR}/method.py', f'{POWER_DIR}/record.py', f'{POWER_DIR}/liberty/clkbuf.py',
         f'{POWER_DIR}/liberty/tables.py', 'checks/digital/power/fixture.py', 'checks/digital/power/sta.py',
         'checks/liberty/power/clkbuf.py', 'checks/liberty/power/controls.py', 'checks/liberty/power/replay.py'),
        ('clkbuf_handoff',),
        'Run python -m checks.liberty.power.clkbuf with the qualified clock timing handoff.',
    ),
    ArtifactSpec(
        'sram_core_and_a2',
        (SRAM_RECEIPT, 'sram/liberty_v55/record.json', 'build/8a-jobs*/freeze.json',
         'build/sram-timing/zpdk45_sram_8x[24]/jobs/freeze.json',
         'build/**/sram_8x[24]/pipeline-result.json'),
        (MODELS, STDCELLS, *KIT_IMPORTS, 'generators/sram/**', 'devices/**', 'tech/*.json',
         'tools/sram_a2_plan.py', 'tools/sram_a2_release.py', 'tools/shard_plan.py', TOOLS_LOCK),
        (),
        'Requalify the routed cores, freeze the timing sweeps, and publish the SRAM timing views.',
        ('generators/sram/contract.py',),
    ),
    ArtifactSpec(
        'sram_ctrl_spef',
        ('build/**/ctrl-spef-handoff/handoff-manifest.json',),
        ('examples/digital/sram_ctrl/**', 'checks/digital/sram_ctrl/physical.py',
         'checks/digital/sram_ctrl/routed_power.py', 'checks/digital/routed_spef/**',
         'checks/digital/sram_ctrl/routed_spef.py', 'checks/digital/sram_ctrl/spef_handoff.py',
         'generators/digital/flow/**', 'generators/digital/rcx/**', *FLOW_INPUTS),
        ('pdk_install', 'clkbuf_handoff', 'sram_core_and_a2'),
        'Run python -m checks.digital.sram_ctrl.routed_spef with --export-handoff.',
    ),
    ArtifactSpec(
        'routed_power_closure',
        ('build/**/counter4/result.json', 'build/**/sram_ctrl/result.json', 'build/**/closure-manifest.json'),
        ('checks/digital/routed_power/**', 'checks/digital/sram_ctrl/routed_power.py',
         'tools/release_closure.py'),
        ('stdcell_power', 'clkbuf_power', 'clkbuf_handoff', 'sram_ctrl_spef', 'sram_core_and_a2'),
        'Rerun both routed power checks and run python -m tools.release_closure seal.',
    ),
    ArtifactSpec(
        'release_status',
        ('docs/status.md', 'docs/status.inputs.toml'),
        STATUS_INPUTS,
        ('routed_power_closure',),
        'Run make check in the pinned tool environment to publish the status pair.',
    ),
)

# Entry points that produce, assemble or qualify the seals. Package commands
# use their __main__.py, whose imports can differ from the package initializer.
PRODUCERS = {
    'pdk_install': ('generators/klayout/pdk.py', 'generators/pcells/zpdk45_pcells.py'),
    'stdcell_timing': ('generators/digital/liberty/characterize/__main__.py',),
    'stdcell_power': (f'{POWER_DIR}/run.py', f'{POWER_DIR}/liberty/views.py'),
    'clkbuf_handoff': ('tools/clkbuf_handoff.py',),
    'clkbuf_power': (f'{POWER_DIR}/liberty/clkbuf.py', 'checks/liberty/power/clkbuf.py'),
    'sram_core_and_a2': ('generators/sram/core/layout.py', 'generators/sram/timing/sweep.py',
                        'tools/sram_a2_release.py', 'checks/sram/timing/check.py'),
    'sram_ctrl_spef': ('checks/digital/sram_ctrl/spef_handoff.py', 'generators/digital/flow/identity.py',
                      'tools/zpdk45_flow.py'),
    'routed_power_closure': ('checks/digital/routed_power/check.py', 'checks/digital/sram_ctrl/routed_power.py',
                             'tools/release_closure.py'),
    'release_status': ('checks/run_all.py', 'checks/status_inputs.py', 'checks/lvs/power_erc.py',
                       'checks/models/qualification_matrix.py', 'checks/pex/kelvin.py',
                       'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py', 'tools/interop_closure.py'),
}
# Keep this inventory independent of the glob. Adding a module to the live
# binding changes the receipt inputs and requires reviewing the ledger.
POWER_BINDING_MODULES = (
    '__init__.py', 'bench.py', 'inventory.py', 'method.py', 'record.py', 'run.py',
)
SRAM_BINDING_PATHS = (
    'generators/sram/contract.py',
    'generators/sram/core/layout.py',
    'generators/sram/timing/sweep.py',
    'generators/sram/timing/pieces.py',
    'generators/digital/liberty/config.py',
    'generators/digital/stdcells/generate.py',
    'generators/pcells/mos.py',
    'models/lib/zpdk45_mc.lib',
    'models/lib/zpdk45_corner.lib',
    TOOLS_LOCK,
)


def _topological_order(artifacts):
    by_name = {spec.name: spec for spec in artifacts}
    if len(by_name) != len(artifacts):
        raise ValueError('Duplicate artifact name in ledger')
    ordered = {}
    visiting = set()

    def visit(name):
        if name in ordered:
            return
        if name in visiting:
            raise ValueError(f'Artifact dependency cycle at {name}')
        visiting.add(name)
        spec = by_name[name]
        for parent in spec.depends_on:
            if parent not in by_name:
                raise ValueError(f'{name}: unknown dependency {parent}')
            visit(parent)
        visiting.remove(name)
        ordered[name] = spec

    for name in by_name:
        visit(name)
    return tuple(ordered.values())


def _matches(path, pattern):
    # A trailing /** selects files at any depth. Other wildcards stay within
    # a single path component, just like the power binding's Path.glob.
    if pattern.endswith('/**'):
        return path.startswith(pattern[:-2])
    parts, selectors = path.split('/'), pattern.split('/')
    return len(parts) == len(selectors) and all(map(fnmatchcase, parts, selectors))


def _covers(spec, path):
    if spec.name == 'release_status' and (
        path in spec.receipt_paths or '__pycache__' in path.split('/') or path.endswith('.pyc')
    ):
        return False
    return any(_matches(path, pattern) for pattern in spec.input_globs)


def _verify_coverage(root, spec, paths):
    for path in sorted(paths):
        if not (root/path).is_file():
            raise ValueError(f'{spec.name}: missing live binding input {path}')
        if not _covers(spec, path):
            raise ValueError(f'{spec.name}: unmapped live binding input {path}')


def _verify_power_binding(root, spec):
    record = root/POWER_DIR/'record.py'
    tree = ast.parse(record.read_text(encoding='utf-8'), filename=record.name)
    binding = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'binding'), None)
    selector = ast.parse(f"(ROOT / {POWER_DIR!r}).glob('*.py')", mode='eval').body
    calls = [] if binding is None else [
        ast.dump(node) for node in ast.walk(binding)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr in ('glob', 'rglob')
    ]
    if calls != [ast.dump(selector)]:
        raise ValueError(f'{spec.name}: live source selector changed in {POWER_DIR}/record.py')
    live = {path.name for path in (root/POWER_DIR).glob('*.py')}
    expected = set(POWER_BINDING_MODULES)
    if live != expected:
        raise ValueError(f'{spec.name}: power binding inventory drift, '
                         f'unmapped {sorted(live - expected)}, missing {sorted(expected - live)}')
    _verify_coverage(root, spec, (f'{POWER_DIR}/{name}' for name in live))


def _verify_status_inputs(root, spec):
    # Run the live selector logic with the digest operation replaced by a
    # recorder. Make each conditional row reachable without a built kit,
    # installed handoff or simulator archive.
    from checks.models.noise.verify_source import CACHED_ARCHIVE
    from checks.run_all import ALL_CHECKS
    from checks.sram.timing.inputs import INSTALLED
    from generators.klayout.release import loads_strict, version
    from generators.sram.liberty_release import release_source
    from hashlib import sha256

    path = 'checks/status_inputs.py'
    tree = ast.parse((root/path).read_bytes(), filename=path)
    functions = {'_rule_lines', 'root_ignore_rules', 'matches_ignore_rule', '_full_test_paths', 'input_digests'}
    constants = {'SRAM_TIMING_CHECKS', 'GIT_ATTRIBUTES', 'STATUS_INPUTS', 'STATUS_OUTPUTS'}
    body = [node for node in tree.body
            if (isinstance(node, ast.FunctionDef) and node.name in functions)
            or (isinstance(node, ast.Assign) and all(isinstance(target, ast.Name) and target.id in constants
                                                     for target in node.targets))]
    digests = next((node for node in body if isinstance(node, ast.FunctionDef) and node.name == 'input_digests'),
                   None)
    stubs = {
        'digest': 'return record_input(path)',
        'installed': "record_input(marker_path)\nreturn 'kit'",
        'sram_handoff': 'record_input(shipped_record)\nreturn ()',
    }
    if digests is None:
        raise ValueError(f'{path}: missing input_digests selector')
    for node in digests.body:
        if isinstance(node, ast.FunctionDef) and node.name in stubs:
            node.body = ast.parse(stubs.pop(node.name)).body
    if stubs:
        raise ValueError(f'{path}: missing status selector audit hooks {sorted(stubs)}')

    selected = set()

    def record_input(path):
        selected.add(_relative_path(path.relative_to(root)))
        return b''

    def record_noise_pin(archive, pin, read_bytes):
        record_input(pin)
        return True

    namespace = dict(Path=Path, fnmatchcase=fnmatchcase, cache=cache, sha256=sha256, os=os,
                     INSTALLED=INSTALLED, CACHED_ARCHIVE=CACHED_ARCHIVE, loads_strict=loads_strict,
                     version=version, release_source=release_source,
                     record_input=record_input, noise_archive_matches=record_noise_pin)
    probe = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    try:
        exec(compile(probe, path, 'exec'), namespace)
        names = ALL_CHECKS.keys() | namespace['SRAM_TIMING_CHECKS']
        for tag in ('5.0', '5.5'):
            marker = json.dumps({'version': tag}).encode()
            actual = namespace['input_digests'](root, sorted(names), marker=marker)
            if actual.keys() != names or not selected:
                raise ValueError(f'{path}: did not collect inputs for every status row')
    except (AttributeError, KeyError, NameError, TypeError) as exc:
        raise ValueError(f'{path}: cannot audit live status selectors: {exc}') from exc
    outputs = namespace['STATUS_OUTPUTS']

    def files(relative):
        if relative in outputs:
            return
        candidate = root/relative
        if candidate.is_dir():
            for child in candidate.iterdir():
                if child.name != '__pycache__' and child.suffix != '.pyc':
                    yield from files(child.relative_to(root).as_posix())
        else:
            yield relative

    # Include missing file selectors because input_digests hashes their absence.
    paths = {path for selector in selected for path in files(selector)}
    for relative in sorted(paths):
        if not _covers(spec, relative):
            raise ValueError(f'{spec.name}: unmapped live status input {relative}')


def _runtime_imports(tree, path, package):
    """Find possible targets of import_module calls without importing producers."""
    bindings = defaultdict(lambda: defaultdict(list))
    calls = []
    direct = {'import_module'}
    qualified = {'importlib'}

    def walk(node, scopes):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scopes = (node, *scopes)
            if not isinstance(node, ast.ClassDef):
                args = node.args
                positional = args.posonlyargs + args.args
                defaults = zip(reversed(positional), reversed(args.defaults))
                for arg, default in (*defaults, *zip(args.kwonlyargs, args.kw_defaults)):
                    if default is not None:
                        bindings[node][arg.arg].append(default)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.For)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            value = ast.Subscript(value=node.iter, slice=ast.Slice()) if isinstance(node, ast.For) else node.value
            for target in targets:
                if isinstance(target, ast.Name) and value is not None:
                    bindings[scopes[0]][target.id].append(value)
        if isinstance(node, ast.Import):
            qualified.update(alias.asname for alias in node.names if alias.name == 'importlib' and alias.asname)
        if isinstance(node, ast.ImportFrom) and node.module == 'importlib':
            direct.update(alias.asname or alias.name for alias in node.names if alias.name == 'import_module')
        if isinstance(node, ast.Call):
            calls.append((node, scopes))
        for child in ast.iter_child_nodes(node):
            walk(child, scopes)

    def values(node, scopes, seen=frozenset(), *, select=False):
        """Resolve literal strings and containers that supply module names."""
        if isinstance(node, ast.Name):
            for index, scope in enumerate(scopes):
                key = (scope, node.id)
                expressions = bindings[scope].get(node.id)
                if expressions and key not in seen:
                    return [value for expr in expressions
                            for value in values(expr, scopes[index:], seen | {key}, select=select)]
                if expressions:
                    break
            else:
                if node.id == '__package__' and not select:
                    return [package]
        elif select and isinstance(node, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
            alternatives = node.values if isinstance(node, ast.Dict) else node.elts
            return [value for expr in alternatives for value in values(expr, scopes, seen)]
        elif not select:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [node.value]
            if isinstance(node, ast.Subscript):
                return values(node.value, scopes, seen, select=True)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get':
                alternatives = values(node.func.value, scopes, seen, select=True)
                return alternatives + (values(node.args[1], scopes, seen) if len(node.args) > 1 else [])
        raise ValueError(f'{path}: cannot resolve runtime import expression {ast.unparse(node)}')

    walk(tree, (tree,))
    for call, scopes in calls:
        func = call.func
        if not (isinstance(func, ast.Name) and func.id in direct or
                isinstance(func, ast.Attribute) and func.attr == 'import_module' and
                isinstance(func.value, ast.Name) and func.value.id in qualified):
            continue
        keywords = {item.arg: item.value for item in call.keywords}
        name = call.args[0] if call.args else keywords.get('name')
        targets = values(name, scopes) if name is not None else ()
        if not targets:
            raise ValueError(f'{path}:{call.lineno}: expected a statically resolvable import_module name')
        for target in targets:
            if not target.startswith('.'):
                yield target
                continue
            base = call.args[1] if len(call.args) > 1 else keywords.get('package')
            if base is None:
                raise ValueError(f'{path}:{call.lineno}: relative import_module call has no package')
            for candidate in values(base, scopes):
                try:
                    yield resolve_name(target, candidate)
                except ImportError as exc:
                    raise ValueError(f'{path}:{call.lineno}: {exc}') from exc


def _verify_imports(root, ordered):
    checkout_modules = {
        path.name if path.is_dir() else path.stem
        for path in root.iterdir()
        if not path.name.startswith('.') and path.name not in ('build', 'venv', '__pycache__')
        and (path.is_dir() and not (path/'pyvenv.cfg').is_file() or path.is_file() and path.suffix == '.py')
    }

    @cache
    def module(name):
        """Return Python files loaded for a dotted name and whether it is a package."""
        parent, _, leaf = name.rpartition('.')
        if parent:
            files, package = module(parent)
            if not package:
                return (), False
        elif leaf in checkout_modules:
            files = ()
        else:
            return (), False

        path = PurePosixPath(*name.split('.'))
        initializer = (path/'__init__.py').as_posix()
        if (root/initializer).is_file():
            return (*files, initializer), True
        source = path.with_suffix('.py').as_posix()
        if (root/source).is_file():
            return (*files, source), False
        if (root/path).is_dir():
            return files, True  # Namespace package.
        return (), False

    def import_names(name):
        yield name
        if name and name.partition('.')[0] != 'env':
            # Native entry points also add env to sys.path. Its helpers can
            # continue using bare imports after the path change in their caller.
            yield f'env.{name}'

    @cache
    def imports(path):
        tree = ast.parse((root/path).read_bytes(), filename=path)
        package = '.'.join(PurePosixPath(path).parts[:-1])
        # Include parent initializers for producer entry points too.
        files = set(module(package)[0])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for name in import_names(alias.name):
                        files.update(module(name)[0])
            elif isinstance(node, ast.ImportFrom):
                name = node.module or ''
                if node.level:
                    try:
                        name = resolve_name('.' * node.level + name, package)
                    except ImportError as exc:
                        raise ValueError(f'{path}:{node.lineno}: {exc}') from exc
                for target in (name,) if node.level else import_names(name):
                    imported, is_package = module(target)
                    files.update(imported)
                    if is_package:
                        # A from-list can name either attributes or child modules.
                        for alias in node.names:
                            files.update(module(f'{target}.{alias.name}')[0])
        for name in _runtime_imports(tree, path, package):
            for target in import_names(name):
                files.update(module(target)[0])
        return files

    ancestors = {}
    specs = {spec.name: spec for spec in ordered}
    omissions = []
    for spec in ordered:
        inherited = {name for parent in spec.depends_on for name in ancestors[parent] | {parent}}
        ancestors[spec.name] = inherited
        covering = (spec, *(specs[name] for name in sorted(inherited)))
        if spec.name not in PRODUCERS:
            raise ValueError(f'{spec.name}: no registered artifact producers')
        pending = list(PRODUCERS[spec.name])
        seen = set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            pending.extend(sorted(imports(path) - seen))
        omissions.extend(f'{spec.name}: unmapped producer or repository import {path}'
                         for path in sorted(seen) if not any(_covers(owner, path) for owner in covering))
    if omissions:
        raise ValueError('\n'.join(omissions))


def verify_ledger(root):
    """Validate the graph, checkout paths, live bindings and producer imports."""
    root = Path(root).resolve()
    ordered = _topological_order(ARTIFACTS)
    for spec in ordered:
        for path in (*spec.receipt_paths, *spec.input_globs, *spec.seal_tables):
            if spec.name == 'release_status' and path in EXPORT_IGNORED_OPTIONAL:
                candidate = root/path
                if not os.path.lexists(candidate):
                    continue
                if candidate.is_symlink() or not candidate.is_file():
                    raise ValueError(f'{spec.name}: expected a regular file at {path}')
            if not spec.optional and not any(char in path for char in '*?[') and not (root/path).is_file():
                raise ValueError(f'{spec.name}: missing {path}')
    specs = {spec.name: spec for spec in ordered}
    _verify_power_binding(root, specs['stdcell_power'])
    _verify_coverage(root, specs['sram_core_and_a2'], SRAM_BINDING_PATHS)
    _verify_status_inputs(root, specs['release_status'])
    _verify_imports(root, ordered)
    return {'status': 'ok', 'artifacts': [asdict(spec) for spec in ordered]}


def verification_json(report):
    """Serialize a verified ledger with the same bytes at both entry points."""
    return json.dumps(report, indent=2) + '\n'


def _relative_path(value):
    raw = os.fspath(value)
    path = PurePosixPath(raw)
    if path.is_absolute() or not path.parts or '..' in path.parts or '\0' in raw or '\\' in raw:
        raise ValueError(f'Expected a checkout-relative file path: {value!r}')
    return path.as_posix()


def affected_artifacts(changed_files):
    """Return direct, downstream and seal-table impacts in reseal order."""
    changed = sorted({_relative_path(path) for path in changed_files})
    direct, transitive, order = [], [], []
    invalidated, warnings = set(), set()
    for spec in _topological_order(ARTIFACTS):
        warnings.update(set(spec.seal_tables).intersection(changed))
        if any(_covers(spec, path) for path in changed):
            direct.append(spec.name)
        elif invalidated.intersection(spec.depends_on):
            transitive.append(spec.name)
        else:
            continue
        invalidated.add(spec.name)
        order.append(spec.name)
    return dict(changed_files=changed, direct=direct, transitive=transitive, reseal_order=order,
                seal_table_warnings=sorted(warnings), requires_equivalence_proof=bool(warnings))


def _git_changed_files(root, revision_range):
    base, separator, head = revision_range.partition('..')
    if not (base and separator and head) or head.startswith('.') or '..' in head:
        raise ValueError('Expected a Git range of the form <base>..<head>')
    # Report both paths of a rename. NUL separation preserves Git paths as
    # written, including spaces, newlines and bytes outside UTF-8.
    result = subprocess.run(
        ['git', 'diff', '--name-only', '-z', '--no-renames', '--no-ext-diff', '--no-textconv',
         '--ignore-submodules=none', '--end-of-options', revision_range, '--'],
        cwd=root, capture_output=True, check=False,
    )
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr).strip() or f'git diff exited {result.returncode}')
    return os.fsdecode(result.stdout).split('\0')[:-1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('verify', help='check the ledger against the checkout', allow_abbrev=False)
    affected = commands.add_parser('affected', help='report impacts as JSON', allow_abbrev=False)
    source = affected.add_mutually_exclusive_group(required=True)
    source.add_argument('--files', nargs='+', metavar='PATH', help='checkout-relative changed file paths')
    source.add_argument('--git-range', metavar='BASE..HEAD', help='read changed paths from git diff')
    affected.add_argument('--json', action='store_true', help='emit compact JSON')
    try:
        args = parser.parse_args(argv)
        if args.command == 'verify':
            output = verification_json(verify_ledger(ROOT))
        else:
            changed = args.files if args.files is not None else _git_changed_files(ROOT, args.git_range)
            output = json.dumps(affected_artifacts(changed), separators=(',', ':') if args.json else None,
                                indent=None if args.json else 2) + '\n'
    except (OSError, SyntaxError, ValueError) as exc:
        print(f'artifact_ledger: {exc}', file=sys.stderr)
        return 2
    print(output, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
