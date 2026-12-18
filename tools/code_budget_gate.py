#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Report source and verification line counts and enforce release budgets."""
import argparse
import ast
from contextlib import nullcontext
import hashlib
from html.entities import html5
from html.parser import HTMLParser
from importlib.util import resolve_name
import os
from pathlib import Path
import re
from shutil import copyfileobj
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

from tools.strict_io import _assignment_targets, _open_directory, canonical_json, parse_strict_json, safe_path


ROOT = Path(__file__).resolve().parents[1]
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

# Release 5.0 limits.
V50_VERIF_LIMIT = 155_500
VERIF_HARD_LIMIT = 165_000
V50_PROD_LIMIT = 124_500
V50_TOOLS_LIMIT = 60
# Release 5.5 limits. They count the same lines as release 5.0.
V55_VERIF_LIMIT = 165_000
V55_PROD_LIMIT = 128_000
V55_TOOLS_LIMIT = 60
# Release 6.0 keeps the release 5.0 counts and gates on structure and product size.
V60_PROD_LIMIT = 136_000
V60_BUGFIX_MAX_DELTA = 50
V60_TOOLS_LIMIT = 60
V60_UNFROZEN_DATA_MAX_LINES = 300
V60_UNFROZEN_DATA_MAX_BYTES = 16_384
V60_MAX_PY_LINES = 1_500
# The product-to-verification imports at the start of release 6.0.
# Each row starts with a source path, followed by its allowed targets. Retire only.
LEGACY_PROD_VERIF_IMPORTS = frozenset(
    (path, target) for path, *targets in map(str.split, """
generators/analog/boot_mos.py checks.common
generators/cosim/engine.py checks.common
generators/cosim/equivalence.py checks.common
generators/digital/liberty/characterize/__main__.py checks.common
generators/digital/liberty/characterize/independent.py checks.common checks.liberty.check checks.liberty.interpolation checks.liberty.oracle
generators/digital/liberty/characterize/release.py checks.liberty.check checks.liberty.interpolation checks.liberty.validation
generators/digital/liberty/record.py checks.liberty.validation
generators/digital/liberty/run.py checks.common checks.liberty.check checks.liberty.interpolation
generators/digital/librelane/flow.py checks.common
generators/digital/librelane/steps.py checks.common
generators/digital/librelane/verification.py checks.common
generators/digital/stdcells/hvt_catalog.py checks.common
generators/digital/stdcells/icg_antenna.py checks.common
generators/digital/zvariant_grid.py checks.evidence_schema
generators/io/liberty_v16.py checks.common checks.contract_core checks.io.dual_domain_switching checks.io.routed_prototype checks.io.shifter_dc checks.io.spice checks.io.v16_liberty_release_contract checks.models.thkox.bench checks.schematic.installed
generators/klayout/pdk.py checks.examples.waveforms checks.status_inputs
generators/klayout/set_version.py checks.run_all checks.status_inputs
generators/mixed/v45_sar10b.py checks.common
generators/pex/coefficients.py checks.common
generators/pex/complete_layout.py checks.common
generators/pex/generate.py checks.pex.complete_record checks.pex.qualification
generators/pex/qualify.py checks.common checks.pex.qualification
generators/pex/qualify_complete.py checks.pex.complete_proof
generators/pex/section_store.py checks.pex.qualification
generators/pex/solve_layout.py checks.common
generators/pex/spice_writer.py checks.pex.complete_record
generators/sram/_a2_helpers.py checks.sram.timing.samples
generators/sram/timing/power.py checks.mixed.check
generators/sram/timing/publish.py checks.mixed.check checks.sram.timing.inputs checks.sram.timing.samples
generators/sram/timing/reduce_path.py checks.sram.core.bench
generators/sram/timing/sweep.py checks.common checks.mixed.check checks.sram.core.bench checks.sram.core.check checks.sram.pilot.check checks.sram.timing.samples
generators/sram/v45_sram_kib.py checks.common checks.sram.core.bench
models/fit/hvt/library.py checks.models.hvt.criteria
models/fit/hvt/nominal.py checks.models.hvt.criteria
models/fit/limits.py checks.digital.harvest_replay checks.digital.platform.fixture checks.evidence_schema checks.liberty.history checks.mixed.converter checks.mixed.corners checks.models.grid.facts checks.models.thkox.ac_criteria checks.models.thkox.ac_replay checks.models.thkox.loaded checks.models.thkox.loaded_bench checks.pex.expectations checks.pex.multiwire checks.pex.qualification
models/fit/log/hvt/p/round-2/as-run/nominal.py checks.models.hvt.criteria
models/fit/thkox/ac13/bench.py checks.models.thkox.ac_criteria checks.models.thkox.criteria
models/fit/thkox/ac13/inputs.py checks.models.thkox.ac_criteria
models/fit/thkox/ac13/records.py checks.models.thkox.ac_criteria checks.models.thkox.ac_replay checks.models.thkox.check
models/fit/thkox/ac13/replay.py checks.models.thkox.ac_replay
models/fit/thkox/ac13/search.py checks.models.thkox.ac_criteria
models/fit/thkox/inputs.py checks.models.thkox.criteria
models/fit/thkox/nominal.py checks.models.thkox.criteria
models/fit/v40_lib_builder.py checks.common
models/fit/v40_noise_gummel.py checks.common checks.models.noise.fixture
models/fit/v40_train_driver.py checks.models.grid.decks checks.models.grid.readers checks.models.thkox.ac_criteria checks.models.thkox.criteria
models/mc/v40_injector.py checks.common
models/passive/varactor_evidence.py checks.mixed.execution
tools/adversarial_probe.py checks.common checks.contract_core tests.run_tests tests.test_licence_headers tests.test_tree_privacy
tools/analog_pex_ext.py checks.common checks.examples.conditions.probe checks.pex.kelvin checks.pex.netlist_oracle
tools/artifact_ledger.py checks.models.noise.verify_source checks.run_all checks.sram.timing.inputs checks.status_inputs
tools/banked_io_closure.py checks.common checks.io.banked_verilog checks.io.liberty_v16_check checks.io.openroad.banked_active_ring checks.io.openroad.native checks.io.v16_liberty_release_contract checks.io.v16_release_bridge checks.io.verilog checks.run_all checks.top.banked_ring_check
tools/boundary_fuzzer.py checks.common checks.contract_core checks.mixed.execution
tools/clkbuf_handoff.py checks.cells.candidates.sram_clock_physical checks.common checks.digital.sram_ctrl.physical checks.digital.sram_ctrl.routed_power checks.liberty.sram_clock_electrical checks.liberty.sram_clock_grid checks.liberty.sram_clock_qualification checks.liberty.sram_clock_views
tools/converter_closure.py checks.common checks.contract_core checks.digital.ramp.check checks.mixed.comparator_compact_pex_check checks.mixed.comparator_pex_check checks.mixed.dual_domain_compact_die_check checks.mixed.dual_domain_conversion_check checks.mixed.ramp_ctrl_sta
tools/integrated_closure.py checks.common
tools/m2_rtl_pnr_proof.py checks.common
tools/mc_yield_sensitivity.py checks.common
tools/mirrored_block_closure.py checks.lvs.power_erc
tools/mirrored_flow_ir_em.py checks.common
tools/multicell_fast_harness.py checks.examples.conditions.probe
tools/mutation_kill_matrix.py checks.common checks.contract_core checks.mixed.execution checks.status_inputs
tools/noise_transient_ir.py checks.common checks.models.noise.equations checks.models.noise.fixture
tools/openrcx_diagmodel.py checks.common checks.digital.paths.physical
tools/openrcx_rules.py checks.common checks.digital.paths.physical
tools/pnp_bandgap.py checks.common checks.drc.runtime
tools/release_closure.py checks.digital.routed_power.inputs checks.digital.sram_ctrl.routed_power checks.digital.sram_ctrl.spef_handoff
tools/single_die_closure.py checks.examples.ldo.measure checks.top.v20_floorplan_check checks.top.v20_ldo_ir_signoff checks.top.v20_power_ir_check checks.top.v20_single_die_physical
tools/sram_a2_release.py checks.sram.timing.check
tools/sram_reduction_equivalence.py checks.common checks.sram.core.bench
tools/sram_tiled_compiler.py checks.common
tools/stage0_spef_p3_probe.py checks.digital.routed_spef.check checks.digital.routed_spef.reader
tools/temp_autofit.py checks.common checks.models.qualification_matrix
tools/temp_qualification_diag.py checks.common checks.models.qualification_matrix
tools/utility_cells.py checks.common
tools/zpdk45_cli.py checks.evidence_schema
tools/zpdk45_f0_die.py checks.common
tools/zpdk45_flow.py checks.common
""".strip().splitlines()) for target in targets
)
LEGACY_MODULE_SHIMS = frozenset((
    'checks/analog/zprobe_lut_size.py',
    'checks/evidence_schema.py',
    'checks/mixed/ownership_ledger.py',
    'checks/mixed/zprobe_ms_check.py',
    'checks/probes/match_audit.py',
    'checks/probes/sta_audit.py',
))
# Retire only. Each helper allowance is an exact statement shape and count.
LEGACY_SYS_MODULES_HELPERS = {
    'tools/adversarial_probe.py': {
        'sys.modules[module] = loaded': 1,
        'del sys.modules[name]': 2,
        'sys.modules.update(target_modules)': 1,
        'sys.modules.update(previous)': 1,
    },
    'tools/stage0_spef_p3_probe.py': {'sys.modules[__name__].__class__ = _Reexports': 1},
}
LARGE_FILE_RATCHET = {
    'checks/guide/check.py': 1605,
    'checks/models/libraries.py': 1693,
    'examples/mixed/converter/dual_domain_pex.py': 1603,
    'generators/digital/stdcells/euler_v2.py': 1600,
    'generators/digital/view_audit.py': 2205,
    'generators/klayout/generate.py': 1560,
    'generators/klayout/lvs.py': 2413,
    'generators/sram/timing/sweep.py': 2512,
    'generators/zprobe/sta_audit.py': 1746,
    'models/fit/limits.py': 2735,
    'tests/test_check_runner.py': 1602,
    'tests/test_job_budget.py': 1536,
    'tests/test_kit50_euler_selection.py': 1663,
    'tests/test_mutation_matrix_and_fuzzer.py': 2377,
    'tests/test_release_selection.py': 2635,
    'tests/test_zprobe_match_audit.py': 1621,
    'tests/test_zprobe_sta_audit.py': 1840,
    'tools/converter_closure.py': 1538,
    'tools/sram_reduction_equivalence.py': 2076,
}
VERSIONED_NAME = re.compile(r'(^|/|test_)v\d+_')
VERSIONED_DIRS = ('generators', 'models', 'tools', 'checks', 'tests')
PRODUCT_CODE_DIRS = ('generators', 'models', 'tools')
# The version-prefixed files of release 4.5. Entries may be retired, never added.
VERSIONED_BASELINE = frozenset("""
generators/mixed/v45_sar10b.py generators/sram/v45_sram_kib.py generators/top/v20_floorplan.py
models/fit/v40_candidate_bridge.py models/fit/v40_lib_builder.py models/fit/v40_m1_physics_closure.py
models/fit/v40_noise_gummel.py models/fit/v40_pipeline.py models/fit/v40_targets.py
models/fit/v40_train_driver.py models/mc/v40_injector.py
checks/digital/routed_rc/v15_layout_rc_contract.py checks/io/v16_liberty_release_contract.py
checks/io/v16_pex_closure.py checks/io/v16_release_bridge.py checks/mixed/v20_die_assembly.py
checks/mixed/v45_dnwell_sub.py checks/top/v20_floorplan_check.py checks/top/v20_ldo_ir_signoff.py
checks/top/v20_power_ir_check.py checks/top/v20_preflight.py checks/top/v20_single_die_physical.py
""".split()) | frozenset(f'tests/test_{name}.py' for name in """
v15_release_closure v17_converter_bench v17_converter_closure v17_converter_pex_stitch
v20_single_die_closure v20_single_die_physical v21_temp_autofit v21_temp_qualification_diag
v22_openrcx_diagmodel v30_sram_reduction_equivalence v40_cosim_pkg v40_euler_stdcell_v2
v40_f0_extensions v40_f0_pkg v40_fast_kit_and_dropin_registry v40_m1_candidate_bridge
v40_m1_fit_pipeline v40_m1_lib_builder v40_m1_noise_gummel v40_m1_physics_closure v40_m1_train_driver
v40_m2_rtl_pnr_proof v40_m3_cosim_rff v40_m5_f0_die v40_passives_and_pdn_synth
v40_reseal_liberty_and_sta_gates v40_tech_schemas v45_dnwell_sub v45_sar10b v45_sram_kib
""".split())
CAPABILITIES = 'models/capabilities.json'
LIMITS_DOC = 'docs/limits.md'
VERDICTS = ['PASS', 'FAIL', 'UNSUPPORTED', 'INCONCLUSIVE']
# Inline Markdown, read left to right: whichever construct starts first holds the others.
_INLINE_HTML = (r"""(?P<comment><!--(?:-?>|.*?-->))"""
                r"""|(?P<tag></?[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][\w.:-]*"""
                r"""(?:\s*=\s*(?:[^\s"'=<>`]+|'[^']*'|"[^"]*"))?)*\s*/?>)""")
INLINE_MARKDOWN = re.compile(r"""(?P<escape>\\[!-/:-@\[-`{-~])|(?P<ticks>`+)|""" + _INLINE_HTML, re.S)
# Raw HTML has no escapes and no code spans, so a backslash does not hide the tag after it.
RAW_INLINE = re.compile(_INLINE_HTML, re.S)
# The text of these elements is never parsed as markup, so a tag inside one defines no anchor.
RAW_TEXT_ELEMENTS = frozenset('script style textarea title xmp iframe noembed noframes plaintext'.split())
FENCE = re.compile(r' {0,3}(`{3,}(?=[^`]*$)|~{3,})')
# An ATX heading marker is followed by a space, a tab or the end of the line.
HEADING = re.compile(r' {0,3}(#{1,6})(?:[ \t]+|$)(.*?)(?:[ \t]+#+)?[ \t]*')
# A raw HTML block hides every Markdown construct. Type 1 ends at a closing tag, type 6 at a blank line.
RAW_HTML = re.compile(r' {0,3}<(?:pre|script|style|textarea)(?:[ \t>]|$)', re.I)
RAW_HTML_END = re.compile(r'</(?:pre|script|style|textarea)>', re.I)
BLOCK_HTML = re.compile(r' {0,3}</?(?:%s)(?:[ \t]|/?>|$)' % '|'.join("""
address article aside base basefont blockquote body caption center col colgroup dd details dialog dir div dl dt
fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 head header hr html iframe legend li link
main menu menuitem nav noframes ol optgroup option p param search section summary table tbody td tfoot th thead
title tr track ul""".split()), re.I)
LIST_ITEM = re.compile(r' {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]')
ITEM_CONTENT = re.compile(r'( {0,3}(?:[-+*]|\d{1,9}[.)]))( +)\S')
# A reference definition, written at the start of a paragraph.
DEFINITION = re.compile(r' {0,3}\[((?:[^\[\]\\]|\\.)+)\]:[ \t]*\n?[ \t]*(?:<[^<>\n]*>|[^\s<]\S*)'
                        r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^()]*\)))?[ \t]*(?:\n|\Z)""")
LINK_TITLE = re.compile(r"""[ \t\n]+(?:"[^"]*"|'[^']*'|\([^()]*\))""")
# Emphasis delimiters, strong before plain. An underscore inside a word is not a delimiter.
EMPHASIS = tuple(re.compile(pattern) for pattern in (
    r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)',
    r'\*(?=\S)(.+?)(?<=\S)\*', r'(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)'))
CHARACTER_REFERENCE = re.compile(r'&(?:#(\d{1,7})|#[xX]([0-9A-Fa-f]{1,6})|([A-Za-z][A-Za-z0-9]*));')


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
            try:
                safe_path(root / relative)
            except FileNotFoundError:
                # The index still lists unstaged deletions.
                continue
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


def _case_json(relative):
    """Select receipt fixtures that live among the examples."""
    parts = relative.parts
    return (len(parts) > 1 and parts[0] == 'examples' and relative.name.endswith('.json')
            and (parts[1] == 'repro_bundles' or any(part.startswith('bundle_') for part in parts[1:-1])))


def _staged(name):
    return any(part.startswith('stage0_') for part in name.split('.'))


def _plain_module(base, name):
    """True when the name is one source file, so what is imported from it is not a module."""
    if not name:
        return False
    path = base.joinpath(*name.split('.'))
    return os.path.isfile(f'{path}.py') and not os.path.isfile(path / '__init__.py')


def _literal_string_arg(node, index, keyword):
    arg = (node.args[index] if len(node.args) > index
           else next((item.value for item in node.keywords if keyword and item.arg == keyword), None))
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ''


def _literal_module_call(node, *, expanded=True):
    if not isinstance(node, ast.Call):
        return ''
    called = getattr(node.func, 'attr', getattr(node.func, 'id', None))
    if called not in ('import_module', '__import__', 'run_module'):
        return ''
    keyword = 'mod_name' if called == 'run_module' else 'name'
    target = _literal_string_arg(node, 0, keyword if expanded else None)
    if expanded and called == 'import_module' and target.startswith('.'):
        package = _literal_string_arg(node, 1, 'package')
        try:
            return resolve_name(target, package)
        except (ImportError, ValueError):
            return package
    return target


# BEGIN_V60_LOADER_AUDIT
LEGACY_DYNAMIC_LOADER_FILES = frozenset(('tools/adversarial_probe.py',))
LEGACY_FILE_LOADER_FILES = frozenset(('generators/zprobe/match_audit.py',))
LEGACY_RUN_PATH_FILES = frozenset("""models/fit/log/hvt/p/guard.py models/fit/log/hvt/p/round-1/guard.py
models/fit/log/hvt/p/round-2/guard.py models/fit/log/hvt/p/round-2/as-run/guard.py""".split())
LOADER_ROOTS = frozenset(('importlib runpy builtins _imp _frozen_importlib _frozen_importlib_external '
                          'pkgutil zipimport imp').split())
# The loader members a file may use: each maps to the module it opens, or to None for a function.
_LOADER_MEMBERS = {
    'importlib': {'import_module': None, 'reload': None, 'metadata': 'importlib.metadata', 'util': 'importlib.util'},
    'importlib.metadata': dict.fromkeys(('version', 'distribution', 'entry_points')),
    'importlib.util': dict.fromkeys(('find_spec', 'source_from_cache', 'resolve_name')),
    'runpy': {'run_module': None},
}
_LOADER_PARAMS = {'import_module': ('name', 'package'), 'run_module': ('mod_name',), 'find_spec': ('name', 'package'),
                  '__import__': ('name', 'globals', 'locals', 'fromlist', 'level')}
_FILE_LOADERS = ('spec_from_file_location', 'module_from_spec', 'run_path')
_literal_module_call = lambda node, *, expanded=True: ''  # the audit below reads each call by its binding


def _audit_loader_calls(tree, relative):
    """Return the (line, module) pairs of loader calls, and each loader use that is refused: no data flow."""
    resolved, refused, bound, kinds, stars, assigns, nodes = [], [], [], {}, [], {}, list(ast.walk(tree))
    parent = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    members = {module: dict(names) for module, names in _LOADER_MEMBERS.items()}
    members['importlib.util'].update(dict.fromkeys(_FILE_LOADERS[:2] * (relative in LEGACY_FILE_LOADER_FILES)))
    members['runpy'].update(dict.fromkeys(_FILE_LOADERS[2:] * (relative in LEGACY_RUN_PATH_FILES)))
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    comps = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    lazy = tuple(getattr(ast, k) for k in ('TypeAlias', 'TypeVar', 'ParamSpec', 'TypeVarTuple') if hasattr(ast, k))
    refuse = lambda node, reason: refused.append(f'{relative}:{node.lineno}: unresolved dynamic import ({reason})')
    def scope(node):
        outer = below = child = None
        while node in parent:
            below, child, node = child, node, parent[node]
            if isinstance(node, ast.comprehension) and child is node.iter and node is parent[node].generators[0]:
                outer = parent[node]
            elif getattr(node, 'type_params', None) and (
                    child is getattr(node, 'returns', 0) or child in (*getattr(node, 'bases', ()), *getattr(
                        node, 'keywords', ())) or isinstance(child, ast.arguments) and isinstance(below, ast.arg)):
                return node.type_params[0]  # a generic definition reads annotations and bases in its own scope
            elif isinstance(node, (*funcs, ast.ClassDef, *comps, *lazy)) and node is not outer:
                body = getattr(node, 'body', child)  # a type alias or a type parameter is read later, in its own scope
                if child in (body if isinstance(body, list) else [body]) and child is not getattr(node, 'name', 0):
                    return node
        return tree
    inside_class = lambda n: n in parent and (isinstance(parent[n], ast.ClassDef) or inside_class(parent[n]))
    in_class = lambda home: in_class(scope(home)) if isinstance(home, lazy) else isinstance(home, ast.ClassDef)
    private = lambda name: name.startswith('__') and not name.endswith('__')
    def mangle(name, node):  # a class renames its private names to _Class__name, so a name is read by that spelling
        child, above = node, parent.get(node)
        while private(name) and above is not None and not (isinstance(above, ast.ClassDef) and child in above.body):
            child, above = above, parent.get(above)
        owner = above.name.lstrip('_') if private(name) and isinstance(above, ast.ClassDef) else ''
        return f'_{owner}{name}' if owner else name
    for node in nodes:
        bound.extend(mangle(name, node) for name in (  # every name that a statement binds, whatever the scope
            [node.id] if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) else
            [node.arg] if isinstance(node, ast.arg) else
            [(node.asname or node.name).partition('.')[0]] if isinstance(node, ast.alias) else
            node.names if isinstance(node, (ast.Global, ast.Nonlocal)) else
            (x for x in (getattr(node, 'name', None), getattr(node, 'rest', None)) if x and isinstance(x, str))))
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            assigns[mangle(node.targets[0].id, node)] = node
        loaders = [item for item in node.names if (item.name if isinstance(node, ast.Import) else node.module or ''
                                                   ).partition('.')[0] in LOADER_ROOTS] if isinstance(
            node, (ast.Import, ast.ImportFrom)) and not getattr(node, 'level', 0) else []
        if loaders and isinstance(scope(node), ast.ClassDef):
            refuse(node, 'a loader import in a class body')
        if inside_class(node) and any(private(item.asname or item.name.partition('.')[0]) for item in loaders):
            refuse(node, 'a class-private name for a loader')  # its use could not be matched to it
        if isinstance(node, ast.Import):
            for item in node.names:
                head = item.name.partition('.')[0]
                if head in LOADER_ROOTS and item.name in members:
                    path = item.name if item.asname or item.name == head else '.' + item.name
                    members.setdefault(path, {item.name.rpartition('.')[2]: item.name})
                    kinds[mangle(item.asname or head, node)] = (path, '', node)
                elif head in LOADER_ROOTS:
                    refuse(node, f'import {item.name}')
        elif isinstance(node, ast.ImportFrom):
            stars.extend([node] * ('*' in [item.name for item in node.names]))
            for item in node.names if not node.level and (node.module or '').partition('.')[0] in LOADER_ROOTS else ():
                if item.name not in members.get(node.module, ()):
                    refuse(node, f'from {node.module} import {item.name}')
                else:
                    opens = members[node.module][item.name]
                    kinds[mangle(item.asname or item.name, node)] = (opens, '' if opens else item.name, node)
    [refuse(at, f'{alias} is bound more than once') for alias, (_, _, at) in kinds.items() if bound.count(alias) != 1]
    tainted = {scope(node) for node in nodes if '__import__' in getattr(node, 'names', ())}  # global or nonlocal
    sees = lambda statement, home: home is scope(statement) or home is not tree and sees(statement, scope(home))
    def bound_before(statement, node, nested=False):  # whether statement is straight in a body, before node's statement
        owner, top = scope(statement), node
        while top is not None and parent.get(top) is not owner:
            top = parent.get(top)
        return (parent.get(statement) is owner and (nested or scope(node) is owner) and top in owner.body
                and owner.body.index(top) > owner.body.index(statement))
    def builtin_import(node):
        home, alias = scope(node), kinds.get('__import__', (None,) * 3)[2]
        if alias and bound_before(alias, node):
            return False
        if alias and sees(alias, home):
            refuse(node, '__import__ alias is ambiguous with builtin __import__')
        return not isinstance(home, funcs) or home in tainted or '__import__' not in (
            arg.arg for arg in ast.iter_child_nodes(home.args) if isinstance(arg, ast.arg))
    def own_namespace(node):
        call = parent.get(node)
        return isinstance(node, ast.Name) and (node.id in ('globals', 'locals') or node.id == 'vars' and not (
            isinstance(call, ast.Call) and call.func is node and not call.keywords and len(call.args) == 1
            and isinstance(call.args[0], ast.Name) and call.args[0].id not in ('sys', '__name__')))
    unsafe = bool(stars) or any(own_namespace(node) for node in nodes)  # a wildcard or a namespace call
    def text(expr, home, seen=()):
        if isinstance(expr, ast.Constant):
            return expr.value if isinstance(expr.value, str) else None
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            parts = [text(expr.left, home, seen), text(expr.right, home, seen)]
        elif isinstance(expr, ast.JoinedStr):
            ok = lambda item: getattr(item, 'conversion', -1) in (-1, 115) and not getattr(item, 'format_spec', None)
            parts = [text(item.value if isinstance(item, ast.FormattedValue) else item, home, seen)
                     if ok(item) else None for item in expr.values]
        elif (isinstance(expr, ast.Name) and (key := mangle(expr.id, expr)) not in seen and not unsafe
              and not in_class(home) and bound.count(key) == 1 and key not in dir(len.__self__)
              and key[:2] + key[-2:] != '____' and (assign := assigns.get(key)) and parent[assign] in (tree, home)
              and bound_before(assign, expr, True)):  # not __doc__ or a builtin, and a store before the use
            return text(assign.value, scope(assign), (*seen, key))
        else:
            return None
        return None if None in parts else ''.join(parts)
    def tested(node):  # whether node only feeds a test: if, while, assert, not, bool(), is, and, or
        return (isinstance(up := parent.get(node), (ast.If, ast.While, ast.IfExp, ast.Assert)) and up.test is node
                or isinstance(up, ast.Expr) or isinstance(up, ast.BoolOp) and tested(up) or isinstance(up, ast.Compare)
                and {type(op) for op in up.ops} <= {ast.Is, ast.IsNot} or type(getattr(up, 'op', 0)) is ast.Not
                or isinstance(up, ast.Call) and up.args == [node] and not up.keywords and not unsafe
                and 'bool' not in bound and not in_class(scope(up)) and getattr(up.func, 'id', '') == 'bool')
    def audit(call, api):
        home, params = scope(call), _LOADER_PARAMS[api]
        while isinstance(home, comps):  # a comprehension reads the names of the function around it
            home = scope(home)
        given = {**dict(zip(params, call.args)), **{item.arg: item.value for item in call.keywords}}
        try:
            if any(isinstance(item, ast.Starred) for item in call.args) or None in given:
                raise ValueError('*args or **kwargs')
            name, items = text(given.get(params[0]), home), ()
            if name is None:
                raise ValueError('module name is not a straight-line constant')
            package = text(given.get('package'), home) if api != '__import__' and name[:1] == '.' else ''
            if api == '__import__':
                level = ast.literal_eval(given.get('level', ast.Constant(0)))
                listed = given.get('fromlist', ast.Constant(None))
                if not isinstance(listed, (ast.List, ast.Tuple)) and not (isinstance(listed, ast.Constant)
                                                                        and listed.value is None):
                    raise ValueError('fromlist is not None or a literal list or tuple')
                items = [text(item, home) for item in getattr(listed, 'elts', ())]
                if not (type(level) is int and 0 <= level <= 32 and all(item not in (None, '*') for item in items)):
                    raise ValueError('level or fromlist is not a literal without a wildcard')
                table = given.get('globals')
                packages = [value for key, value in zip(table.keys, table.values) if key.value == '__package__'] if (
                    isinstance(table, ast.Dict) and all(isinstance(key, ast.Constant) for key in table.keys)) else []
                if level and len(packages) != 1:
                    raise ValueError('relative import needs a literal globals with one __package__')
                package, name = text(packages[0], home) if level else '', '.' * level + name
            try:
                base = resolve_name(name, package)
            except (ImportError, ValueError):
                base = package
            if not base:
                raise ValueError('the module name has no package to resolve against, or is empty')
            modules = [base, *(f'{base}.{item}' for item in items)]
            if any(module.partition('.')[0] in LOADER_ROOTS for module in modules):
                raise ValueError(f'{base} is a loader module')
            resolved.extend((call.lineno, module) for module in modules)
        except (ValueError, TypeError, RecursionError) as error:
            refuse(call, f'{api}: {error}')
    for node in nodes:
        loaders, p = (*_LOADER_PARAMS, *_FILE_LOADERS, 'load_module', 'create_module'), parent.get(node)
        if isinstance(node, ast.Name):
            if node.id in ('__builtins__', '__loader__', '__spec__'): refuse(node, node.id)
            if (builtin := node.id == '__import__' and builtin_import(node)) or (key := mangle(node.id, node)) in kinds:
                use, m = node, None if builtin else kinds[key][0]
                while m and (a := getattr(up := parent.get(use), 'attr', '')) in members[m]: use, m = up, members[m][a]
                if m or getattr(parent.get(use), 'func', None) is not use: refuse(node, node.id)
        elif isinstance(node, ast.Attribute) and ((a := node.attr) == '__dict__' and not (isinstance(p, ast.Compare)
              and len(p.ops) == 1 and isinstance(p.ops[0], (ast.In, ast.NotIn)) and p.comparators == [node]) or
              a in ('__builtins__', '__loader__', '__spec__', '__import__', 'load_module', 'create_module') or
              a == 'exec_module' and relative not in LEGACY_FILE_LOADER_FILES or
              a in loaders and getattr(p, 'func', None) is not node): refuse(node, a)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and (key := node.slice.value) in (
              *loaders, 'exec_module', 'importlib', 'builtins', '_imp', 'runpy', 'pkgutil') and not (key == 'runpy'
              and relative == 'tools/code_budget_gate.py' and getattr(node.value, 'id', '') == 'members'
              and getattr(p, 'attr', '') == 'update' and getattr(parent.get(p), 'func', None) is p): refuse(node, key)
        elif isinstance(node, ast.Call) and (root := node.func):
            while isinstance(root, ast.Attribute): root = root.value
            fn, direct = getattr(node.func, 'attr', rid := mangle(getattr(root, 'id', ''), root)), root is node.func
            if isinstance(root, ast.Subscript) and any(getattr(n, 'id', '') in ('__dict__', 'vars')
                or getattr(n, 'attr', '') == 'modules' or isinstance(n, ast.Subscript) and text(n.slice,
                    scope(node)) in (*loaders, 'exec_module') for n in ast.walk(root)): refuse(node, 'subscript loader')
            for star in stars if fn in loaders or rid in kinds else (): refuse(star, 'wildcard import')
            api = rid if direct and rid == '__import__' and builtin_import(root) else (
                kinds[rid][1] if direct else fn) if rid in kinds else fn if rid and rid not in bound else None
            if rid not in kinds and (api in _FILE_LOADERS or not direct and fn in loaders): refuse(node, fn)
            if api in _LOADER_PARAMS: audit(node, api)
            if api == 'find_spec' and not tested(node): refuse(node, 'find_spec outside a test')
    return resolved, [] if relative in LEGACY_DYNAMIC_LOADER_FILES else list(dict.fromkeys(refused))
# END_V60_LOADER_AUDIT


def _stage0_imports(tree, relative, root):
    """Name each statement that loads a stage0_* module."""
    found = []
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            parents = (root / relative).parents
            base = parents[min(node.level, len(parents)) - 1] if node.level else root
            if _staged(module):
                names = [module]
            elif not _plain_module(base, module):
                # A package, or a source this tree does not hold: each name can be a module.
                names = [f'{module}.{alias.name}' for alias in node.names]
        elif literal := _literal_module_call(node, expanded=False):
            names = [literal]
        found.extend(f'{relative}:{node.lineno}: {name.lstrip(".")}' for name in names if _staged(name))
    resolved, unresolved = _audit_loader_calls(tree, relative)
    found.extend(f'{relative}:{line}: {name.lstrip(".")}' for line, name in resolved if _staged(name))
    return found + unresolved


def _prod_verif_imports(tree, root, relative=''):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            if module.partition('.')[0] not in VERIFICATION_DIRS:
                continue
            plain = _plain_module(root, module)
            names = (module if plain or alias.name == '*' else f'{module}.{alias.name}' for alias in node.names)
        else:
            names = (_literal_module_call(node),)
        yield from (name for name in names if name.partition('.')[0] in VERIFICATION_DIRS)
    yield from (name for _, name in _audit_loader_calls(tree, relative)[0] if name.partition('.')[0] in VERIFICATION_DIRS)


def _registered_sys_modules_writes(nodes, name):
    remaining = {ast.dump(ast.parse(statement).body[0]): count
                 for statement, count in LEGACY_SYS_MODULES_HELPERS.get(name, {}).items()}
    allowed = set()
    for node in nodes:
        if not remaining:
            break
        if isinstance(node, (ast.Assign, ast.Delete, ast.Expr)):
            shape = ast.dump(node)
            if shape in remaining:
                allowed.update(ast.walk(node))
                remaining[shape] -= 1
                if remaining[shape] == 0:
                    del remaining[shape]
    return allowed


def _has_sys_modules_write(tree, name):
    nodes = list(ast.walk(tree))
    sys_names, modules_names = {'sys'}, set()
    bindings = []
    for node in nodes:
        if isinstance(node, ast.Import):
            sys_names.update(alias.asname or alias.name for alias in node.names if alias.name == 'sys')
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == 'sys':
            modules_names.update(alias.asname or alias.name for alias in node.names if alias.name == 'modules')
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.extend((target.id, node.value) for target in _assignment_targets(node)
                            if isinstance(target, ast.Name))

    def is_sys(node):
        return isinstance(node, ast.Name) and node.id in sys_names

    def is_modules(node):
        if isinstance(node, ast.Name):
            return node.id in modules_names
        if isinstance(node, ast.Attribute):
            # Also flag mapping writes through a bare name followed by .modules.
            return node.attr == 'modules' and isinstance(node.value, ast.Name)
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr'
                and node.args and is_sys(node.args[0]) and _literal_string_arg(node, 1, None) == 'modules')

    def is_entry(node):
        return isinstance(node, ast.Subscript) and is_modules(node.value)

    # Names are collected across the file. Rebinding and statement order do not clear them.
    while True:
        before = len(sys_names), len(modules_names)
        for target, value in bindings:
            if is_sys(value):
                sys_names.add(target)
            if is_modules(value):
                modules_names.add(target)
        if before == (len(sys_names), len(modules_names)):
            break

    allowed = _registered_sys_modules_writes(nodes, name)
    mutators = {'update', 'setdefault', 'clear', 'popitem', '__init__', '__ior__',
                '__setitem__', '__delitem__', '__setattr__', '__delattr__'}
    for node in nodes:
        if node in allowed:
            continue
        if is_entry(node) and isinstance(node.ctx, (ast.Store, ast.Del)):
            return True
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if (is_modules(node.value) or (node.attr == 'modules' and is_sys(node.value))
                    or (node.attr == '__class__' and is_entry(node.value))):
                return True
        if isinstance(node, ast.AugAssign) and is_modules(node.target):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in mutators and is_modules(func.value):
                return True
            if isinstance(func, ast.Name) and func.id in ('setattr', 'delattr') and node.args:
                obj = node.args[0]
                attr = _literal_string_arg(node, 1, None)
                if (is_modules(obj) or (attr == 'modules' and is_sys(obj))
                        or (attr == '__class__' and is_entry(obj))):
                    return True
    return False


def _v60_python_checks(tree, folder, name, checks, root):
    if tree is None:
        key = 'new_prod_verif_imports' if folder in PRODUCT_CODE_DIRS else 'new_module_shims'
        checks[key].append(f'{name}: cannot parse')
        return
    if folder in PRODUCT_CODE_DIRS:
        checks['new_prod_verif_imports'].extend(f'{name}: {target}' for target in set(_prod_verif_imports(tree, root, name))
                                               if (name, target) not in LEGACY_PROD_VERIF_IMPORTS)
        checks['new_prod_verif_imports'].extend(_audit_loader_calls(tree, name)[1])
    if name not in LEGACY_MODULE_SHIMS and _has_sys_modules_write(tree, name):
        checks['new_module_shims'].append(name)


def _inline(text, raw=False, markup=False):
    """Yield (kind, start, end) for each escape, code span, comment and HTML tag of one block.

    Raw HTML has no escapes and no code spans. With markup set, the text of a raw text element is
    skipped, because a browser reads it as text and not as tags.
    """
    pattern = RAW_INLINE if raw else INLINE_MARKDOWN
    position = 0
    while token := pattern.search(text, position):
        kind, start, position = token.lastgroup, token.start(), token.end()
        if kind == 'ticks':
            # A code span ends at a run of the same length. Without one the ticks are plain text.
            closing = re.compile(f'(?<!`){token[0]}(?!`)').search(text, position)
            if not closing:
                continue
            kind, position = 'code', closing.end()
        yield kind, start, position
        if markup and kind == 'tag' and text[start + 1] != '/':
            name = re.match(r'<([A-Za-z][A-Za-z0-9-]*)', token[0])[1].lower()
            if name in RAW_TEXT_ELEMENTS:
                closing = re.compile(f'</{name}(?=[\\s/>])', re.I).search(text, position)
                position = closing.start() if closing else len(text)


def _indent(line):
    """Return the width of the leading spaces and tabs, with a tab ending at the next multiple of 4."""
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(' '))


def _view(line, column):
    """Return the line with tabs expanded and up to column leading columns taken away."""
    expanded = line.expandtabs(4)
    return expanded[min(column, _indent(expanded)):]


def _content_column(view):
    """Return the column where the content of the list item that opens the line begins."""
    found = ITEM_CONTENT.match(view)
    if not found:
        return LIST_ITEM.match(view).end()
    # Five or more spaces after the marker leave the content as indented code after one space.
    return len(found[1]) + (len(found[2]) if len(found[2]) < 5 else 1)


def _blocks(text):
    """Yield (first line number, text, raw) for each rendered block, leaving out code and comment blocks.

    A raw HTML block has raw set. It defines anchors, but it holds no fence and no heading.
    A line is read from the content column of the innermost list item that still holds it, so
    indented code is code relative to that item.
    """
    lines = text.splitlines()
    paragraph, first, number, columns = [], 0, 0, []
    while number < len(lines):
        line = lines[number]
        levels = [column for column in columns if column <= _indent(line)]
        base = levels[-1] if levels else 0
        view = _view(line, base)
        raw = RAW_HTML.match(view)
        block = BLOCK_HTML.match(view)
        fence = FENCE.match(view)
        comment = re.match(r' {0,3}<!--', view)
        alone = HEADING.fullmatch(view)
        interrupt = (fence or raw or block or comment or alone or not line.strip()
                     or re.match(r' {0,3}(?:(?:[-+*]|\d{1,9}[.)])[ \t]|\|)', view))
        continuing = bool(paragraph) and not interrupt
        if paragraph and interrupt:
            yield first, '\n'.join(paragraph), False
            paragraph = []
        if raw:
            start = number
            while not RAW_HTML_END.search(lines[number]) and number + 1 < len(lines):
                number += 1
            yield start, '\n'.join(lines[start:number + 1]), True
        elif block:
            start = number
            while number + 1 < len(lines) and lines[number + 1].strip():
                number += 1
            yield start, '\n'.join(lines[start:number + 1]), True
        elif fence:
            closing = re.compile(f' {{0,3}}{fence[1][0]}{{{len(fence[1])},}}[ \t]*')
            number += 1
            while number < len(lines) and not closing.fullmatch(_view(lines[number], base)):
                number += 1
        elif comment:
            # Only a comment that starts a line can hide the blocks after it.
            current = view
            end = current.find('-->', comment.end() - 2)
            while end < 0 and number + 1 < len(lines):
                number += 1
                current = lines[number]
                end = current.find('-->')
            if end >= 0 and current[end + 3:].strip():
                yield number, ' ' * (end + 3) + current[end + 3:], True
        elif alone:
            yield number, view, False
        elif line.strip() and (continuing or _indent(view) < 4):
            # Otherwise the line is indented code, which defines no heading and no anchor.
            if not paragraph:
                first = number
            paragraph.append(view)
        if LIST_ITEM.match(view):
            columns = [*levels, base + _content_column(view)]
        elif line.strip() and not continuing:
            columns = levels
        number += 1
    if paragraph:
        yield first, '\n'.join(paragraph), False


def _definitions(blocks):
    """Return the normalized labels of the reference definitions that start a paragraph."""
    labels = set()
    for _, source, raw in blocks:
        position = 0
        while not raw and (found := DEFINITION.match(source, position)):
            if found[1].strip():
                labels.add(_label(found[1]))
            position = found.end()
    return labels


class _AnchorParser(HTMLParser):
    """Collect the anchors that one HTML start tag defines."""

    def __init__(self):
        super().__init__()
        self.anchors = set()

    def handle_starttag(self, tag, attrs):
        values = {}
        for key, value in attrs:
            values.setdefault(key, value)
        self.anchors.update(filter(None, (values.get('id'), values.get('name') if tag == 'a' else None)))


def _tag_anchors(tag):
    parser = _AnchorParser()
    parser.feed(tag)
    parser.close()
    return sorted(parser.anchors)


def _label(text):
    """Normalize the label of a reference: case-folded, with runs of white space made one space."""
    return ' '.join(text.split()).casefold()


def _target_end(text, index):
    """Return the index after the ) that closes the inline link target opening at index, or -1."""
    size = len(text)
    index = re.compile(r'[ \t\n]*').match(text, index + 1).end()
    if text[index:index + 1] == '<':
        pointed = re.compile(r'<[^<>\n]*>').match(text, index)
        if not pointed:
            return -1
        index = pointed.end()
    else:
        depth = 0
        while index < size and text[index] not in ' \t\n':
            # Parentheses in a destination nest. Unbalanced ones belong to no link.
            if text[index] == '(':
                depth += 1
            elif text[index] == ')':
                if not depth:
                    break
                depth -= 1
            index += 1
        if depth:
            return -1
    titled = LINK_TITLE.match(text, index)
    index = re.compile(r'[ \t\n]*').match(text, titled.end() if titled else index).end()
    return index + 1 if text[index:index + 1] == ')' else -1


def _unlink(text, defined, restore):
    """Return the text with each inline and defined reference link replaced by its link text."""
    result, index = [], 0
    while (start := text.find('[', index)) >= 0:
        depth, end = 0, -1
        for position in range(start, len(text)):
            depth += (text[position] == '[') - (text[position] == ']')
            if not depth:
                end = position
                break
        if end < 0:
            break
        inner = text[start + 1:end]
        after = text[end + 1:end + 2]
        label = re.compile(r'\[([^\[\]]*)\]').match(text, end + 1) if after == '[' else None
        stop = -1
        if after == '(':
            stop = _target_end(text, end + 1)
        elif label and _label(restore(label[1] or inner)) in defined:
            stop = label.end()
        elif _label(restore(inner)) in defined:
            # A shortcut reference, with no label of its own after it.
            stop = end + 1
        if stop < 0:
            result.append(text[index:start + 1])
            index = start + 1
        else:
            result.extend((text[index:start], _unlink(inner, defined, restore)))
            index = stop
    return ''.join((*result, text[index:]))


def _reference(found):
    """Return the character of a complete, known character reference. Anything else stays as written."""
    if found[3] is not None:
        return html5.get(found[3] + ';', found[0])
    code = int(found[1], 10) if found[1] is not None else int(found[2], 16)
    return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else '�'


def _slug(title, defined=frozenset()):
    """Return the anchor of a heading from the text that it renders."""
    title = title.replace('\0', '�')
    pieces, literal, source, last = [], [], [], 0
    for kind, start, end in _inline(title):
        pieces.append(title[last:start])
        last = end
        if kind in ('code', 'escape'):
            # Keep literal text away from the rules below.
            ticks = len(title[start:end]) - len(title[start:end].lstrip('`'))
            pieces.append(f'\0{len(literal)}\0')
            content = title[start + ticks:end - ticks] if ticks else title[start + 1:end]
            if ticks and content[:1] == content[-1:] == ' ' and content.strip():
                content = content[1:-1]
            literal.append(content)
            source.append(title[start:end])
    plain = _unlink(''.join((*pieces, title[last:])), defined,
                    lambda label: re.sub('\0(\\d+)\0', lambda kept: source[int(kept[1])], label))
    for emphasis in EMPHASIS:
        plain = emphasis.sub(r'\1', plain)
    # A reference gives literal text, so it can neither open emphasis nor stay in the anchor as source.
    plain = CHARACTER_REFERENCE.sub(_reference, plain)
    plain = re.sub('\0(\\d+)\0', lambda kept: literal[int(kept[1])], plain)
    return re.sub(r'[^\w\- ]', '', plain.strip().lower()).replace(' ', '-')


def _parse_limits(text):
    """Return the headings and every final anchor that names more than one place or element."""
    sections, pending, seen, places, elements = [], [], {}, {}, {}

    def occupy(anchor, place, element=None):
        places.setdefault(anchor, set()).add(place)
        if element:
            elements.setdefault(anchor, set()).add(element)

    def release():
        # Anchors that no heading follows each stand for themselves.
        for anchor, element in pending:
            occupy(anchor, element, element)
        pending.clear()

    blocks = list(_blocks(text))
    defined = _definitions(blocks)
    for first, source, raw in blocks:
        # The residue is what remains after comments and <a> tags are blanked.
        declared, residue, visible, rendered = {}, list(source), list(source), list(source)
        for kind, start, end in _inline(source, raw, markup=True):
            token = source[start:end]
            blank = [char if char == '\n' else ' ' for char in token]
            if kind == 'comment':
                visible[start:end] = residue[start:end] = blank
                rendered[start:end] = [''] * len(blank)
            elif kind == 'tag':
                if re.match(r'</?a(?![\w-])', token, re.I):
                    residue[start:end] = blank
                number = first + source.count('\n', 0, start)
                # Each element has its own identity: its block's line and its offset there.
                declared.setdefault(number, []).extend((anchor, (first, start)) for anchor in _tag_anchors(token))
        # Judge the heading by the source line. A comment that is blanked or removed must not make one.
        heading = None if raw else HEADING.fullmatch(source)
        if heading:
            begin, stop = heading.span(2)
            title = ''.join(visible[begin:stop]).strip()
            # A comment renders as nothing, not as the spaces that stand for it in the title.
            slug = _slug(''.join(rendered[begin:stop]), defined)
            repeat = seen.get(slug, 0)
            seen[slug] = repeat + 1
            slug = f'{slug}-{repeat}' if repeat else slug
            found = [*pending, *declared.get(first, [])]
            pending.clear()
            # The slug and one explicit element may both name the same heading.
            place = ('heading', len(sections))
            occupy(slug, place)
            for anchor, element in found:
                occupy(anchor, place, element)
            sections.append((len(heading[1]), title, {slug, *(anchor for anchor, _ in found)}))
            continue
        for number, (line, rest) in enumerate(zip(source.split('\n'), ''.join(residue).split('\n')), first):
            found = declared.get(number, [])
            if not rest.strip() and _indent(line) <= 3:
                pending.extend(found)
            else:
                release()
                for anchor, element in found:
                    occupy(anchor, element, element)
    release()
    return sections, sorted(anchor for anchor, where in places.items()
                            if len(where) > 1 or len(elements.get(anchor, ())) > 1)


def limit_sections(text):
    """Return (level, heading, anchors) for each Markdown heading outside code and comments."""
    return _parse_limits(text)[0]


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def limit_report(root=ROOT):
    """Compare the capability registry with the headings of the limits page, both ways."""
    root = safe_path(root)
    missing, unmapped, errors = set(), [], []
    try:
        sections, ambiguous = _parse_limits(_read_budget_file(root / LIMITS_DOC).decode('utf-8'))
    except (OSError, ValueError) as error:
        sections, ambiguous = [], []
        errors.append(f'{LIMITS_DOC}: unreadable ({type(error).__name__})')
    errors.extend(f'{LIMITS_DOC}: ambiguous anchor {anchor!r}' for anchor in ambiguous)
    try:
        registry = parse_strict_json(_read_budget_file(root / CAPABILITIES), CAPABILITIES)
    except (OSError, ValueError, RecursionError) as error:
        registry = None
        errors.append(f'{CAPABILITIES}: unreadable ({type(error).__name__})')
    if not isinstance(registry, dict):
        registry = {}
    keys = {'schema_version', 'kit_release', 'verdict_enum', 'capabilities', 'limits'}
    if (set(registry) != keys or type(registry.get('schema_version')) is not int
            or registry['schema_version'] != 1 or registry['kit_release'] != '5.0'
            or registry['verdict_enum'] != VERDICTS):
        errors.append('registry header differs from schema version 1 of release 5.0')
    limits, domains = registry.get('limits'), registry.get('capabilities')
    if not isinstance(limits, dict) or not limits:
        errors.append('limits must be a nonempty object')
        limits = {}
    if not isinstance(domains, dict) or not domains:
        errors.append('capabilities must be a nonempty object')
        domains = {}

    mapped = {}
    for limit_id, entry in sorted(limits.items()):
        targets = []
        if (isinstance(entry, dict) and set(entry) == {'doc_path', 'anchor', 'heading'}
                and entry['doc_path'] == LIMITS_DOC and _text(entry['anchor'])
                and entry['anchor'] not in ambiguous):
            targets = [index for index, (_, title, anchors) in enumerate(sections)
                       if entry['anchor'] in anchors and entry['heading'] == title]
        if len(targets) != 1:
            missing.add(limit_id)
        elif targets[0] in mapped:
            errors.append(f'{limit_id} and {mapped[targets[0]]} name the same section')
        else:
            mapped[targets[0]] = limit_id
    unmapped.extend(title for index, (level, title, _) in enumerate(sections)
                    if level == 2 and index not in mapped)

    for domain, entries in sorted(domains.items()):
        if not isinstance(entries, dict) or not entries:
            errors.append(f'capabilities.{domain}: expected a nonempty object')
            continue
        for name, entry in sorted(entries.items()):
            if not (isinstance(entry, dict) and set(entry) == {'status', 'consumer_gate', 'limit_ids'}
                    and _text(entry['status']) and _text(entry['consumer_gate'])
                    and isinstance(entry['limit_ids'], list) and all(map(_text, entry['limit_ids']))):
                errors.append(f'capabilities.{domain}.{name}: invalid entry')
                continue
            missing.update(limit_id for limit_id in entry['limit_ids'] if limit_id not in limits)
    return {'missing_limit_ids': sorted(missing), 'unmapped_limit_sections': unmapped,
            'registry_errors': errors}


def _export_git_ref(root, ref, dest):
    if not ref or ref.startswith('-'):
        raise ValueError('expected a nonempty Git ref that does not start with a dash')
    if any(dest.iterdir()):
        raise ValueError('Git export destination must be empty')
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}'],
                                     cwd=root).strip().decode('ascii')
    with subprocess.Popen(['git', 'archive', '--format=tar', commit], cwd=root, stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode='r|') as stream:
            for member in stream:
                relative = Path(member.name)
                if relative.is_absolute() or '..' in relative.parts or '.git' in relative.parts:
                    raise ValueError(f'unsafe archive path: {member.name!r}')
                path = dest / relative
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with stream.extractfile(member) as source, path.open('xb') as output:
                        copyfileobj(source, output)
                else:
                    raise ValueError(f'unsupported archive member: {member.name!r}')
        archive.stdout.read()  # Drain trailing tar padding before waiting.
        if status := archive.wait():
            raise subprocess.CalledProcessError(status, archive.args)


def budget_report(root=ROOT, stage=None, *, include_v60=False, base_root=None, allow_bugfix=False):
    """Count physical lines in the budgeted files, including blank lines.

    The top-level totals and ratio describe the given stage, or stage0 without one.
    Include the release 6.0 results when requested or selecting that stage.
    """
    root = safe_path(root)
    include_v60 = include_v60 or stage == 'v60'
    counts = dict.fromkeys((*VERIFICATION_DIRS, *PRODUCT_DIRS), 0)
    unpromoted_count = 0
    unpromoted_loc = 0
    v_helper_loc = 0
    case_json_loc = 0
    suffix_only_prod_loc = 0
    suffix_only_verif_loc = 0
    tools_py_count = 0
    v60_tools_py_count = 0
    v60_checks = dict(new_prod_verif_imports=[], new_module_shims=[],
                      oversized_unfrozen_verif_data=[], oversized_py_files=[])
    versioned, stage0_imports, unreadable_cases = set(), set(), set()
    for relative in _budget_paths(root, counts):
        folder = relative.parts[0]
        name = relative.as_posix()
        if _case_json(relative):
            # A bad receipt must not stop stages before 5.0.
            try:
                raw = _read_budget_file(root / relative)
            except (OSError, ValueError) as error:
                unreadable_cases.add(f'{name}: {type(error).__name__}')
                continue
            if FROZEN_REFERENCES.get(name) != hashlib.sha256(raw).hexdigest():
                case_json_loc += len(raw.splitlines())
            continue
        suffixes = VERIFICATION_SUFFIXES if folder in VERIFICATION_DIRS else {'.py'}
        counted_before_50 = relative.suffix in suffixes
        # Stages from 5.0 match the whole name: Path('.py').suffix is empty, yet *.py matches it.
        if not relative.name.endswith(tuple(suffixes)):
            continue
        python = relative.name.endswith('.py')
        if python:
            if folder in VERSIONED_DIRS and VERSIONED_NAME.search(name) and name not in VERSIONED_BASELINE:
                versioned.add(name)
            if folder == 'tools':
                v60_tools_py_count += 1
                if relative.parent == Path('tools'):
                    tools_py_count += 1
        try:
            raw = _read_budget_file(root / relative)
        except (OSError, ValueError) as error:
            if counted_before_50 and not (stage == 'v60' and python):
                raise
            if include_v60 and python:
                _v60_python_checks(None, folder, name, v60_checks, root)
            # Record unreadable inputs without stopping the release 6.0 report.
            unreadable_cases.add(f'{name}: {type(error).__name__}')
            continue
        frozen = FROZEN_REFERENCES.get(name)
        if frozen is not None and hashlib.sha256(raw).hexdigest() == frozen:
            continue
        lines = len(raw.splitlines())
        shipped_probe = relative.parent == Path('tools') and relative.name.startswith('stage0_')
        check_stage0 = folder in PRODUCT_CODE_DIRS and python and not shipped_probe
        tree = None
        try:
            if check_stage0 or (include_v60 and python):
                tree = ast.parse(raw)
            if check_stage0:
                stage0_imports.update(_stage0_imports(tree, name, root))
        except (SyntaxError, ValueError, RecursionError):
            if check_stage0:
                stage0_imports.add(f'{name}: cannot parse')
        if include_v60:
            if python:
                limit = LARGE_FILE_RATCHET.get(name, V60_MAX_PY_LINES)
                if lines > limit:
                    v60_checks['oversized_py_files'].append(f'{name} ({lines} > {limit})')
                _v60_python_checks(tree, folder, name, v60_checks, root)
            elif folder in VERIFICATION_DIRS and (lines > V60_UNFROZEN_DATA_MAX_LINES
                                                  or len(raw) > V60_UNFROZEN_DATA_MAX_BYTES):
                v60_checks['oversized_unfrozen_verif_data'].append(f'{name} ({lines}L, {len(raw)}B)')
        if not counted_before_50:
            if folder in VERIFICATION_DIRS:
                suffix_only_verif_loc += lines
            else:
                suffix_only_prod_loc += lines
        elif relative.parent == Path('tools') and relative.name.startswith('v'):
            unpromoted_count += 1
            unpromoted_loc += lines
            # Releases 5.0 and 5.5 count helpers whose names merely start with v as product code.
            if not VERSIONED_NAME.search(name):
                v_helper_loc += lines
        else:
            counts[folder] += lines

    # Stages before 5.0 keep their original counts: no example fixtures, tools/v*.py or bare suffixes.
    base_verif_loc = sum(counts[folder] for folder in VERIFICATION_DIRS)
    v50_verif_loc = base_verif_loc + case_json_loc + suffix_only_verif_loc
    prod_loc = sum(counts[folder] for folder in PRODUCT_DIRS)
    # Compare by integer multiplication so the exact limits pass.
    stage0_ok = (prod_loc > 0 and base_verif_loc * 100 <= prod_loc * 180
                 and base_verif_loc <= VERIF_HARD_LIMIT)
    v40_ok = prod_loc > 0 and base_verif_loc * 100 <= prod_loc * 150 and unpromoted_count <= 3
    v50_prod_loc = prod_loc + v_helper_loc + suffix_only_prod_loc
    limits = limit_report(root)
    structure_ok = not (versioned or stage0_imports or unreadable_cases or any(limits.values()))
    v50_ok = (v50_prod_loc > 0 and v50_verif_loc <= min(V50_VERIF_LIMIT, VERIF_HARD_LIMIT)
              and v50_prod_loc <= V50_PROD_LIMIT and v50_verif_loc * 100 <= v50_prod_loc * 150
              and tools_py_count <= V50_TOOLS_LIMIT and structure_ok)
    v55_ok = (v50_prod_loc > 0 and v50_verif_loc <= min(V55_VERIF_LIMIT, VERIF_HARD_LIMIT)
              and v50_prod_loc <= V55_PROD_LIMIT and v50_verif_loc * 100 <= v50_prod_loc * 150
              and tools_py_count <= V55_TOOLS_LIMIT and structure_ok)
    status = {stage: 'pass' if ok else 'fail'
              for stage, ok in (('stage0', stage0_ok), ('v40', v40_ok), ('v50', v50_ok), ('v55', v55_ok))}
    stage_counts = {name: {'prod_loc': prod, 'verif_loc': verif}
                    for name, prod, verif in (('stage0', prod_loc, base_verif_loc),
                                              ('v40', prod_loc, base_verif_loc),
                                              ('v50', v50_prod_loc, v50_verif_loc),
                                              ('v55', v50_prod_loc, v50_verif_loc))}
    if include_v60:
        prod_ok = 0 < v50_prod_loc <= V60_PROD_LIMIT
        if base_root is not None:
            base_prod_loc = budget_report(base_root, 'v60')['stage_counts']['v60']['prod_loc']
            delta = v50_prod_loc - base_prod_loc
            exception = None
            if v50_prod_loc > V60_PROD_LIMIT and delta < 0:
                exception = 'net_reduction'
            elif v50_prod_loc > V60_PROD_LIMIT and allow_bugfix and 0 <= delta <= V60_BUGFIX_MAX_DELTA:
                exception = 'bugfix_le_50'
            prod_ok = prod_ok or exception is not None
        v60_ok = (structure_ok and prod_ok
                  and v60_tools_py_count <= V60_TOOLS_LIMIT and not any(v60_checks.values()))
        stage_counts['v60'] = stage_counts['v50'].copy()
        status['v60'] = 'pass' if v60_ok else 'fail'
    selected = stage_counts[stage or 'stage0']
    report = {
        'verif_loc': selected['verif_loc'],
        'prod_loc': selected['prod_loc'],
        'ratio': selected['verif_loc'] / selected['prod_loc'] if selected['prod_loc'] else None,
        'unpromoted_v_tools': {'count': unpromoted_count, 'loc': unpromoted_loc},
        'per_dir_loc': counts,
        'stage_counts': stage_counts,
        'v50_checks': {'new_version_prefixed_files': sorted(versioned), 'tools_py_count': tools_py_count,
                       'case_json_loc': case_json_loc, 'stage0_product_imports': sorted(stage0_imports),
                       'unreadable_case_json': sorted(unreadable_cases), **limits},
        'status': status,
    }
    if include_v60:
        report['v60_checks'] = {key: sorted(violations) for key, violations in v60_checks.items()}
        report['v60_checks']['v60_tools_py_count'] = v60_tools_py_count
        if base_root is not None:
            report['v60_base_comparison'] = dict(base_prod_loc=base_prod_loc, delta_prod_loc=delta, exception=exception)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--report', action='store_true', help='print the counts and status for every stage')
    mode.add_argument('--enforce', action='store_true', help='exit with failure when the selected budget is exceeded')
    parser.add_argument('--stage', choices=('stage0', 'v40', 'v50', 'v55', 'v60'))
    parser.add_argument('--base-ref', help='Git base ref for release 6.0 enforcement')
    parser.add_argument('--bugfix', action='store_true', help='allow up to 50 added product lines above the ceiling')
    args = parser.parse_args(argv)
    if args.enforce != (args.stage is not None):
        parser.error('--stage is required with --enforce and applies only to --enforce')
    if args.base_ref is not None and args.stage != 'v60':
        parser.error('--base-ref requires --enforce --stage v60')
    if args.bugfix and args.base_ref is None:
        parser.error('--bugfix requires --enforce --stage v60 --base-ref')
    with TemporaryDirectory() if args.base_ref is not None else nullcontext() as base:
        try:
            if base is not None:
                _export_git_ref(ROOT, args.base_ref, Path(base))
        except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
            parser.error(f'cannot export --base-ref: {error}')
        report = budget_report(ROOT, args.stage, include_v60=True, base_root=Path(base) if base else None,
                               allow_bugfix=args.bugfix)
    sys.stdout.buffer.write(canonical_json(report))
    return int(args.enforce and report['status'][args.stage] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
