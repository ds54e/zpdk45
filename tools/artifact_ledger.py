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
    'models/fit/__init__.py',
)
RECEIPT_IO = 'tools/_receipt_io.py'
TIMING_LAYOUT_IMPORTS = (
    RECEIPT_IO, 'tools/strict_io.py',
    'generators/digital/flow/choices.py', 'generators/digital/flow/kit_select.py',
    'generators/digital/flow/scripts.py',
    'generators/digital/platform/choices.py', 'generators/digital/platform/routing.py',
    'generators/klayout/_drc_v60.py',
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
    'examples/mixed/bundle_sar_write/fixture.py',
    'examples/mixed/converter/layout.py', 'examples/mixed/converter/supply_budget.py',
    'examples/sram/bit/**', 'examples/sram/column/**', 'examples/sram/tile/**',
    'generators/digital/flow/**', 'generators/digital/liberty/**', 'generators/digital/librelane/**',
    'generators/digital/platform/**', 'generators/inductor/geometry.py', 'generators/inductor/segments.py',
    'generators/io/**', 'generators/klayout/**', 'generators/pcells/**', 'generators/pex/**',
    'generators/symbols/**', 'generators/top/assemble.py', 'generators/top/description.py',
    'generators/top/routing.py', 'models/corner/generate.py', 'models/corner/loader.py',
    'models/fit/assume.py', 'models/fit/config.py',
    'models/fit/hvt/__init__.py', 'models/fit/hvt/inputs.py',
    'models/fit/hvt/library.py', 'models/fit/hvt/nominal.py', 'models/fit/junction_geometry.py',
    'models/fit/log/hvt/n/solve.py', 'models/fit/log/hvt/p/fit.py', 'models/fit/log/hvt/p/guard.py',
    'models/fit/measure.py', 'models/fit/physical_oxide.py', 'models/fit/run.py', 'models/fit/scoring.py',
    'models/fit/spice.py', 'models/fit/thkox/__init__.py', 'models/fit/thkox/inputs.py',
    'models/fit/thkox/library.py', 'models/fit/thkox/nominal.py', 'models/fit/thkox/records.py',
    'models/fit/thkox/spice.py', 'models/mc/generate.py', 'models/mc/local_variation.py', 'models/mc/targets.py',
    'models/passive/*.py', 'tech/schemas_v40.py', 'tests/__init__.py', 'tests/test_sram_abstract.py',
    RECEIPT_IO, 'tools/strict_io.py', 'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py',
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
         'generators/mixed/__init__.py', 'generators/mixed/v45_sar10b.py',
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
        (MODELS, STDCELLS, 'generators/digital/liberty/**', *TIMING_CHECK_IMPORTS, *TIMING_LAYOUT_IMPORTS,
         'tech/kit.json', TOOLS_LOCK),
        (),
        'Run python -m generators.digital.liberty.characterize and publish the selected timing views.',
        ('generators/digital/liberty/characterize/shipped_inputs.py',),
    ),
    ArtifactSpec(
        'stdcell_power',
        ('build/**/candidate-liberty/power-record.json',),
        (TIMING_RECEIPT, 'liberty/*.lib', MODELS, STDCELLS, POWER_SOURCES,
         f'{POWER_DIR}/liberty/*.py', 'tools/strict_io.py', 'tech/kit.json', TOOLS_LOCK),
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
         'checks/liberty/power/clkbuf.py', 'checks/liberty/power/controls.py', 'checks/liberty/power/replay.py',
         'tech/kit.json'),
        ('clkbuf_handoff',),
        'Run python -m checks.liberty.power.clkbuf with the qualified clock timing handoff.',
    ),
    ArtifactSpec(
        'sram_core_and_a2',
        (SRAM_RECEIPT, 'sram/liberty_v55/record.json', 'build/8a-jobs*/freeze.json',
         'build/sram-timing/zpdk45_sram_8x[24]/jobs/freeze.json',
         'build/**/sram_8x[24]/pipeline-result.json'),
        (MODELS, STDCELLS, *KIT_IMPORTS, 'generators/sram/**', 'devices/**', 'tech/*.json',
         'tools/sram_a2_release.py', 'tools/shard_plan.py', TOOLS_LOCK),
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
                       'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py'),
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


_MODULE_LOADERS = {
    '__import__': ('name', 'globals', 'locals', 'fromlist', 'level'),
    'importlib.import_module': ('name', 'package'),
    'importlib.reload': ('module',),
    'importlib.util.find_spec': ('name', 'package'),
    'runpy.run_module': ('mod_name', 'init_globals', 'run_name', 'alter_sys'),
}
_FILE_LOADERS = {
    'runpy.run_path': ('path_name', 'init_globals', 'run_name'),
    'importlib.util.spec_from_file_location': ('name', 'location', 'loader', 'submodule_search_locations'),
}
_SPEC_FACTORY = 'importlib.util.spec_from_file_location'
_SPEC_MODULE = 'importlib.util.module_from_spec'
_DYNAMIC_CALLS = {*_MODULE_LOADERS, *_FILE_LOADERS, _SPEC_MODULE}
_LOADER_MODULES = {'importlib', 'importlib.util', 'runpy', 'builtins'}
_SAFE_LOADER_HELPERS = {
    'importlib.util.resolve_name', 'importlib.util.source_from_cache', 'importlib.metadata.version',
    'builtins.exec', 'builtins.eval', 'builtins.compile',
}
_LOADER_NAMES = {name.rpartition('.')[2] for name in _DYNAMIC_CALLS}
_LOADER_ATTRIBUTES = _LOADER_NAMES | {
    'exec_module', 'load_module', 'loader', 'submodule_search_locations', '__builtins__', '__loader__',
}
_KEY_LOOKUPS = {'get', 'pop', 'setdefault', '__getitem__', 'getitem'}


def _loader_module(name):
    head, _, member = name.partition('.')
    return head in {'runpy', 'builtins', 'pkgutil', 'imp', 'zipimport',
                    '_frozen_importlib', '_frozen_importlib_external', '_imp'} or (
        head == 'importlib' and member.partition('.')[0] != 'metadata'
    )


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        if base:
            return f'{base}.{node.attr}'
    return ''


def _module_name(name):
    return all(part.isidentifier() for part in name.split('.'))


def _runtime_imports(root, tree, path, package, module):
    """Resolve the supported loader calls without running producer code."""
    bindings = defaultdict(lambda: defaultdict(list))
    aliases = {}
    imported = {}
    nodes = {}
    parents = {}
    uses = defaultdict(list)

    def refuse(node, message):
        raise ValueError(f'{path}:{node.lineno}: {message}')

    def indirect(node):
        refuse(node, 'indirect or unsupported dynamic loader access')

    def record_import(node, local):
        for alias in node.names:
            if alias.name == '*':
                refuse(node, 'star import cannot be audited')
            if isinstance(node, ast.Import):
                source = alias.name
                name = alias.asname or source.partition('.')[0]
                target = source if alias.asname else name
                if _loader_module(source) and source not in _LOADER_MODULES:
                    indirect(node)
                if source in {'importlib.util', 'runpy'} and alias.asname:
                    indirect(node)
            else:
                source = f'{node.module or ""}.{alias.name}'
                target = source
                name = alias.asname or alias.name
                if alias.name in _LOADER_ATTRIBUTES and (node.level or source not in _DYNAMIC_CALLS):
                    indirect(node)
                if not node.level and (_loader_module(source) or _loader_module(node.module or '')):
                    if source not in _DYNAMIC_CALLS | _SAFE_LOADER_HELPERS | {'importlib.metadata'}:
                        indirect(node)
                    if alias.asname and source in _DYNAMIC_CALLS - {'importlib.import_module'}:
                        indirect(node)
            if target in _DYNAMIC_CALLS | {'importlib', 'runpy', 'builtins'}:
                if name in aliases and aliases[name] != target:
                    indirect(node)
                aliases[name] = target
            imported[alias] = target
            local[name].append(alias)

    def collect(node, scopes):
        outer = scopes
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[scopes[0]][node.name].append(None)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            scopes = (node, *scopes)
            if not isinstance(node, ast.ClassDef):
                args = node.args
                for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                    if arg is not None:
                        bindings[node][arg.arg].append(None)
        nodes[node] = scopes
        local = bindings[scopes[0]]
        parent = parents.get(node)
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                uses[node.id].append(node)
            else:
                value = None
                if isinstance(parent, ast.Assign) or (
                    isinstance(parent, (ast.AnnAssign, ast.NamedExpr)) and parent.target is node
                ):
                    value = parent.value
                elif isinstance(parent, (ast.For, ast.AsyncFor)) and parent.target is node:
                    value = parent
                local[node.id].append(value)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            name = node.rest if isinstance(node, ast.MatchMapping) else node.name
            if name:
                local[name].append(None)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                for scope in scopes:
                    bindings[scope][name].append(None)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            record_import(node, local)
        for field, value in ast.iter_fields(node):
            # Defaults, decorators and class bases are evaluated in the enclosing scope.
            child_scopes = scopes if field == 'body' else outer
            for child in value if isinstance(value, list) else (value,):
                if isinstance(child, ast.AST):
                    parents[child] = node
                    collect(child, child_scopes)

    def lookup(name, scopes):
        for index, scope in enumerate(scopes):
            if index and isinstance(scope, ast.ClassDef):
                continue
            if name in bindings[scope]:
                # Class body reads can reach an outer binding before a local store.
                if isinstance(scope, ast.ClassDef):
                    refuse(scope, f'cannot resolve runtime import from class-local name {name!r}')
                return bindings[scope][name], scopes[index:]
        return (), scopes

    def symbol(node, scopes):
        head, dot, rest = _dotted(node).partition('.')
        expressions, _ = lookup(head, scopes)
        options = {imported.get(expr) for expr in expressions}
        if len(options) == 1 and None not in options:
            return options.pop() + dot + rest
        return ''

    def canonical(node):
        head, dot, rest = _dotted(node).partition('.')
        return aliases.get(head, head) + dot + rest

    def check_container_reads(node, expressions):
        containers = [expr for expr in expressions if isinstance(expr, (ast.List, ast.Dict, ast.Set))]
        if not containers:
            return
        for expr in containers:
            parent = parents[expr]
            if isinstance(parent, ast.NamedExpr) or isinstance(parent, ast.Assign) and len(parent.targets) > 1:
                refuse(node, f'cannot resolve runtime import from shared mutable selector {node.id!r}')
        # A mutable selector is only static while its uses are limited to reads.
        for use in uses[node.id]:
            if lookup(node.id, nodes[use])[0] is not expressions:
                continue
            parent = parents[use]
            if isinstance(parent, ast.Subscript) and parent.value is use and isinstance(parent.ctx, ast.Load):
                continue
            if isinstance(parent, ast.Attribute) and parent.attr == 'get' and isinstance(parent.ctx, ast.Load):
                call = parents[parent]
                if isinstance(call, ast.Call) and call.func is parent:
                    continue
            if isinstance(parent, (ast.For, ast.AsyncFor)) and parent.iter is use:
                continue
            if isinstance(parent, ast.keyword) and parent.arg == 'fromlist':
                parent = parents[parent]
            if isinstance(parent, ast.Call) and canonical(parent.func) == '__import__':
                if (len(parent.args) > 3 and use is parent.args[3]
                        or any(kw.arg == 'fromlist' and kw.value is use for kw in parent.keywords)):
                    continue
            refuse(use, f'cannot resolve runtime import from mutable selector {node.id!r}')

    def values(node, scopes, seen=frozenset(), *, mode='value'):
        def resolve(expr, next_mode=mode):
            return values(expr, scopes, seen, mode=next_mode)

        if isinstance(node, ast.Name):
            expressions, owner = lookup(node.id, scopes)
            key = (owner[0], node.id)
            if expressions and key not in seen:
                if mode in {'select', 'mapping', 'iteration', 'fromlist'}:
                    check_container_reads(node, expressions)
                return [value for expr in expressions
                        for value in values(expr, owner, seen | {key}, mode=mode)]
            if not expressions and mode == 'value':
                if node.id == '__package__':
                    return [package]
                if node.id == '__file__':
                    return [str(root/path)]
        elif mode in {'select', 'mapping', 'iteration', 'fromlist'}:
            if isinstance(node, (ast.Tuple, ast.List)) and mode != 'mapping':
                return [value for expr in node.elts for value in resolve(expr, 'value')]
            if mode in {'select', 'mapping'} and isinstance(node, ast.Dict) and None not in node.keys:
                return [value for expr in node.values for value in resolve(expr, 'value')]
            if mode == 'fromlist':
                if isinstance(node, ast.Set):
                    return [value for expr in node.elts for value in resolve(expr, 'value')]
                if isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, str)):
                    return list(node.value or '')
        elif mode == 'value':
            if isinstance(node, (ast.For, ast.AsyncFor)):
                return resolve(node.iter, 'iteration')
            if isinstance(node, ast.Constant) and type(node.value) in (str, int, type(None)):
                return [node.value]
            if isinstance(node, ast.Subscript):
                owner = node.value
                if (isinstance(owner, ast.Attribute) and owner.attr == 'parents'
                        and isinstance(node.slice, ast.Constant) and type(node.slice.value) is int):
                    paths = resolve(owner.value)
                    if all(isinstance(value, Path) and -len(value.parents) <= node.slice.value < len(value.parents)
                           for value in paths):
                        return [value.parents[node.slice.value] for value in paths]
                return resolve(owner, 'select')
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                bases, tails = resolve(node.left), resolve(node.right)
                if all(isinstance(base, Path) for base in bases) and all(isinstance(tail, str) for tail in tails):
                    return [base/tail for base in bases for tail in tails]
            if isinstance(node, ast.Attribute) and node.attr == 'parent':
                paths = resolve(node.value)
                if all(isinstance(value, Path) for value in paths):
                    return [value.parent for value in paths]
            if isinstance(node, ast.Call):
                result = call_values(node, scopes, resolve)
                if result is not None:
                    return result
        elif mode == 'spec' and isinstance(node, ast.Call) and canonical(node.func) == _SPEC_FACTORY:
            return [node]
        expression = ast.unparse(node) if isinstance(node, ast.expr) else 'binding'
        raise ValueError(f'{path}: cannot resolve runtime import expression {expression}')

    def call_values(call, scopes, resolve):
        func = call.func
        if call.keywords or any(isinstance(arg, ast.Starred) for arg in call.args):
            return None
        if isinstance(func, ast.Attribute) and func.attr == 'get' and len(call.args) == 2:
            mapping = resolve(func.value, 'mapping')
            return mapping + resolve(call.args[1])
        if isinstance(func, ast.Attribute) and func.attr == 'resolve' and not call.args:
            paths = resolve(func.value)
            if all(isinstance(value, Path) for value in paths):
                return [(root/value).resolve() for value in paths]
        if len(call.args) != 1:
            return None
        if _dotted(func) == 'str' and not lookup('str', scopes)[0]:
            return [str(value) for value in resolve(call.args[0])]
        if symbol(func, scopes) == 'pathlib.Path':
            entries = resolve(call.args[0])
            if all(isinstance(value, (str, Path)) for value in entries):
                return [Path(value) for value in entries]
        # The fit guard binds os.path to a local name before deriving __file__'s directory.
        if isinstance(func, ast.Attribute) and func.attr in {'abspath', 'dirname'}:
            owner = func.value
            owner_scopes = scopes
            if isinstance(owner, ast.Name):
                expressions, owner_scopes = lookup(owner.id, scopes)
                if len(expressions) == 1:
                    owner = expressions[0]
            if symbol(owner, owner_scopes) == 'os.path':
                entries = resolve(call.args[0])
                if all(isinstance(value, str) for value in entries):
                    if func.attr == 'abspath':
                        return [os.path.abspath(root/value) for value in entries]
                    return [os.path.dirname(value) for value in entries]
        return None

    def arguments(call, signature):
        if (len(call.args) > len(signature) or any(isinstance(arg, ast.Starred) for arg in call.args)
                or any(kw.arg not in signature for kw in call.keywords)):
            refuse(call, 'expected explicit runtime import arguments')
        args = dict(zip(signature, call.args))
        for kw in call.keywords:
            if kw.arg in args:
                refuse(call, 'duplicate runtime import argument')
            args[kw.arg] = kw.value
        return args

    def names(expr, scopes, call, *, mode='value', empty=False):
        result = values(expr, scopes, mode=mode)
        if (not result and mode != 'fromlist') or any(
            not isinstance(name, str) or not (name or empty) for name in result
        ):
            refuse(call, 'expected statically resolvable runtime import names')
        return result

    def relative(name, base, node):
        if not base:
            refuse(node, 'relative runtime import has no package')
        try:
            return resolve_name(name, base)
        except ImportError as exc:
            raise ValueError(f'{path}:{node.lineno}: {exc}') from exc

    def module_targets(call, api, args, scopes):
        target = args.get(_MODULE_LOADERS[api][0])
        children = ()
        level = 0
        if api == '__import__':
            if 'fromlist' in args:
                children = tuple(names(args['fromlist'], scopes, call, mode='fromlist'))
                if '*' in children:
                    refuse(call, 'star import cannot be audited')
            if 'level' in args:
                levels = values(args['level'], scopes)
                if len(levels) != 1 or type(levels[0]) is not int or not 0 <= levels[0] <= len(package.split('.')):
                    refuse(call, 'expected a statically resolvable __import__ level')
                level = levels[0]
            if level:
                global_arg = args.get('globals')
                if (not isinstance(global_arg, ast.Call) or _dotted(global_arg.func) != 'globals'
                        or global_arg.args or global_arg.keywords):
                    refuse(call, 'relative __import__ requires globals()')
                if lookup('globals', scopes)[0] or lookup('__package__', scopes)[0]:
                    refuse(call, 'relative __import__ requires the current package')
            if any(not _module_name(child) for child in children):
                refuse(call, 'unsupported runtime import fromlist entry')
        targets = [symbol(target, scopes)] if api == 'importlib.reload' else names(
            target, scopes, call, empty=bool(level)
        )
        for name in targets:
            if level:
                if name and not _module_name(name):
                    refuse(call, 'invalid relative __import__ target')
                name = relative('.' * level + name, package, call)
            if api in {'importlib.import_module', 'importlib.util.find_spec'} and name.startswith('.'):
                bases = names(args.get('package'), scopes, call)
                candidates = [relative(name, base, call) for base in bases]
            else:
                candidates = [name]
            for candidate in candidates:
                if not _module_name(candidate) or _loader_module(candidate):
                    refuse(call, f'unsupported runtime import target {candidate!r}')
                if any(_loader_module(f'{candidate}.{child}') for child in children):
                    indirect(call)
                if api == 'importlib.util.find_spec':
                    # Looking up a spec may import its parent package.
                    candidate = candidate.rpartition('.')[0]
                if candidate:
                    yield candidate, children, api == 'runpy.run_module'

    def file_targets(call, api, args, scopes):
        if api == _SPEC_FACTORY:
            for option in ('loader', 'submodule_search_locations'):
                if option in args and values(args[option], scopes) != [None]:
                    indirect(call)
            module_names = names(args.get('name'), scopes, call)
        else:
            run_names = values(args['run_name'], scopes) if 'run_name' in args else [None]
            if not run_names or any(name is not None and not isinstance(name, str) for name in run_names):
                refuse(call, 'expected a statically resolvable runpy run_name')
            module_names = [name or '' for name in run_names]
        location = args.get('location' if api == _SPEC_FACTORY else 'path_name')
        try:
            paths = values(location, scopes)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f'{path}:{call.lineno}: cannot resolve runtime import path') from exc
        if not paths or any(not isinstance(value, (str, Path)) or value == '' for value in paths):
            refuse(call, 'expected a statically resolvable runtime import path')
        for value in paths:
            lexical = Path(os.path.abspath(root/value))
            try:
                resolved = (root/value).resolve()
                candidates = {p.relative_to(root).as_posix() for p in (lexical, resolved)}
            except (OSError, RuntimeError, ValueError):
                refuse(call, 'runtime import path escapes the repository or cannot be resolved')
            if resolved.suffix != '.py' or not resolved.is_file():
                refuse(call, 'runtime import path must name an existing Python source file')
            for candidate in candidates:
                for name in module_names:
                    is_package = (api == _SPEC_FACTORY and 'submodule_search_locations' not in args
                                  and lexical.name == '__init__.py' and name.rpartition('.')[2] != '__init__')
                    context = name if is_package else name.rpartition('.')[0]
                    if context and not _module_name(context):
                        refuse(call, 'invalid runtime import package')
                    # The recursive audit resolves package children by dotted name.
                    if is_package:
                        initializer = PurePosixPath(*name.split('.'), '__init__.py').as_posix()
                        if (lexical != resolved or candidate != initializer
                                or module(name)[0][-1:] != (candidate,)):
                            refuse(call, 'runtime import package location does not match its repository module name')
                    yield candidate, context

    def is_module_registration(statement, module, spec, factory, scopes):
        if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.value, ast.Name) and statement.value.id == module.id):
            return False
        target = statement.targets[0]
        if not isinstance(target, ast.Subscript) or symbol(target.value, scopes) != 'sys.modules':
            return False
        key = target.slice
        if (isinstance(key, ast.Attribute) and key.attr == 'name'
                and isinstance(key.value, ast.Name) and key.value.id == spec.id):
            return True
        name = arguments(factory, _FILE_LOADERS[_SPEC_FACTORY]).get('name')
        spec_names = names(name, nodes[factory], factory)
        return isinstance(key, ast.Constant) and isinstance(key.value, str) and spec_names == [key.value]

    def check_exec_module(call, scopes):
        spec = call.func.value.value
        module = arguments(call, ('module',)).get('module')
        statement = parents[call]
        if not (isinstance(spec, ast.Name) and isinstance(module, ast.Name)
                and isinstance(statement, ast.Expr)):
            refuse(call, 'exec_module requires a local module created directly by module_from_spec')
        expressions, owner = lookup(module.id, scopes)
        if (owner != scopes or len(expressions) != 1 or not isinstance(expressions[0], ast.Call)
                or symbol(expressions[0].func, scopes) != _SPEC_MODULE):
            refuse(call, 'exec_module requires a local module created directly by module_from_spec')
        creation = expressions[0]
        assignment = parents[creation]
        source_spec = arguments(creation, ('spec',)).get('spec')
        if not (isinstance(assignment, ast.Assign) and len(assignment.targets) == 1
                and isinstance(source_spec, ast.Name) and source_spec.id == spec.id):
            refuse(call, 'exec_module requires a direct assignment from module_from_spec with the matching spec')
        factories = values(spec, scopes, mode='spec')
        if len(factories) != 1:
            refuse(call, 'exec_module requires a single matching spec')

        block = next(value for _, value in ast.iter_fields(parents[statement])
                     if isinstance(value, list) and statement in value)
        prior = block[:block.index(statement)]
        if prior and prior[-1] is assignment:
            return
        # An intervening call can reach the module through a closure or the registry.
        if len(prior) >= 2 and prior[-2] is assignment and is_module_registration(
            prior[-1], module, spec, factories[0], scopes
        ):
            return
        refuse(call, 'exec_module must follow module_from_spec with only optional sys.modules registration')

    collect(tree, (tree,))
    protected = set(aliases) | {'importlib', 'runpy', 'builtins', '__builtins__', '__loader__'} | _LOADER_NAMES
    for local in bindings.values():
        for name in sorted(protected & local.keys()):
            if any(not isinstance(expr, ast.alias) or imported[expr] != aliases.get(name)
                   for expr in local[name]):
                raise ValueError(f'{path}: rebound dynamic loader name {name!r}')

    modules, files = [], set()
    allowed = set()

    def allow_chain(node):
        while isinstance(node, ast.Attribute):
            allowed.add(node)
            node = node.value
        allowed.add(node)

    for node, scopes in nodes.items():
        if isinstance(node, ast.Call):
            api = canonical(node.func)
            signature = _MODULE_LOADERS.get(api) or _FILE_LOADERS.get(api)
            if signature:
                args = arguments(node, signature)
                # The recursive audit starts with no caller-supplied globals.
                initial = args.get('init_globals')
                if initial is not None and not (
                    isinstance(initial, ast.Constant) and initial.value is None
                    or isinstance(initial, ast.Dict) and not initial.keys
                ):
                    refuse(node, 'runpy init_globals must be omitted, None, or a literal empty dict')
                allow_chain(node.func)
                if api in _MODULE_LOADERS:
                    modules.extend(module_targets(node, api, args, scopes))
                else:
                    files.update(file_targets(node, api, args, scopes))
            elif api == _SPEC_MODULE:
                args = arguments(node, ('spec',))
                values(args.get('spec'), scopes, mode='spec')
                allow_chain(node.func)
            elif (isinstance(node.func, ast.Attribute) and node.func.attr == 'exec_module'
                  and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == 'loader'):
                check_exec_module(node, scopes)
                allowed.update((node.func, node.func.value))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            if canonical(node) in _SAFE_LOADER_HELPERS:
                allow_chain(node)

    for node in nodes:
        if node in allowed:
            continue
        if isinstance(node, ast.Name) and node.id in protected:
            indirect(node)
        if isinstance(node, ast.Attribute) and node.attr in _LOADER_ATTRIBUTES:
            indirect(node)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            parent = parents.get(node)
            if (node.value in _LOADER_ATTRIBUTES or _loader_module(node.value)) and (
                isinstance(parent, ast.Subscript) and parent.slice is node
                or isinstance(parent, ast.Call) and (
                    _dotted(parent.func) in {'getattr', 'setattr', 'delattr'} and node in parent.args[1:2]
                    or isinstance(parent.func, ast.Attribute) and parent.func.attr in _KEY_LOOKUPS
                    and node in parent.args[:2]
                )
            ):
                indirect(node)
    return modules, files


def _verify_imports(root, ordered):
    checkout_modules = {
        path.name if path.is_dir() else path.stem
        for path in root.iterdir()
        if not path.name.startswith('.') and path.name not in ('build', 'venv', '__pycache__')
        and (path.is_dir() and not (path/'pyvenv.cfg').is_file() or path.is_file() and path.suffix == '.py')
    }

    @cache
    def module(name):
        """Return files loaded during lookup and the package flag (None if absent)."""
        parent, _, leaf = name.rpartition('.')
        if parent:
            files, package = module(parent)
            if not package:
                return files, None
        elif leaf in checkout_modules:
            files = ()
        else:
            return (), None

        path = PurePosixPath(*name.split('.'))
        initializer = (path/'__init__.py').as_posix()
        if (root/initializer).is_file():
            return (*files, initializer), True
        source = path.with_suffix('.py').as_posix()
        if (root/source).is_file():
            return (*files, source), False
        if (root/path).is_dir():
            return files, True  # Namespace package.
        # A failed lookup can still execute the sources found along the way.
        return files, None

    def import_names(name):
        yield name
        if name and name.partition('.')[0] != 'env':
            # Native entry points also add env to sys.path. Its helpers can
            # continue using bare imports after the path change in their caller.
            yield f'env.{name}'

    def package_of(path):
        return '.'.join(PurePosixPath(path).parts[:-1])

    @cache
    def imports(path, package):
        try:
            tree = ast.parse((root/path).read_bytes(), filename=path)
        except SyntaxError as exc:
            raise ValueError(f'{path}:{exc.lineno}: cannot audit Python source: {exc.msg}') from exc
        runtime_modules, runtime_files = _runtime_imports(root, tree, path, package, module)
        # Include parent initializers for producer entry points too.
        files = set(module(package)[0])

        def include(name, children=(), execute=False):
            imported, is_package = module(name)
            files.update(imported)
            if is_package:
                # A from-list can name either attributes or child modules.
                for child in children:
                    files.update(module(f'{name}.{child}')[0])
                if execute:
                    main, main_package = module(f'{name}.__main__')
                    if main_package is None or not main:
                        raise ValueError(f'{path}: cannot resolve runpy entry point {name}.__main__')
                    files.update(main)
            return is_package is not None

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for name in import_names(alias.name):
                        include(name)
            elif isinstance(node, ast.ImportFrom):
                name = node.module or ''
                if node.level:
                    try:
                        name = resolve_name('.' * node.level + name, package)
                    except ImportError as exc:
                        raise ValueError(f'{path}:{node.lineno}: {exc}') from exc
                for target in (name,) if node.level else import_names(name):
                    include(target, (alias.name for alias in node.names))
        for name, children, execute in runtime_modules:
            found = False
            for target in import_names(name):
                found = include(target, children, execute) or found
            if not found and name.partition('.')[0] in checkout_modules:
                raise ValueError(f'{path}: cannot resolve repository runtime import {name}')
        return runtime_files | {(file, package_of(file)) for file in files}

    ancestors = {}
    specs = {spec.name: spec for spec in ordered}
    omissions = []
    for spec in ordered:
        inherited = {name for parent in spec.depends_on for name in ancestors[parent] | {parent}}
        ancestors[spec.name] = inherited
        covering = (spec, *(specs[name] for name in sorted(inherited)))
        if spec.name not in PRODUCERS:
            raise ValueError(f'{spec.name}: no registered artifact producers')
        pending = [(path, package_of(path)) for path in PRODUCERS[spec.name]]
        seen = set()
        while pending:
            entry = pending.pop()
            if entry in seen:
                continue
            seen.add(entry)
            pending.extend(sorted(imports(*entry) - seen))
        omissions.extend(f'{spec.name}: unmapped producer or repository import {path}'
                         for path in sorted({path for path, _ in seen})
                         if not any(_covers(owner, path) for owner in covering))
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
