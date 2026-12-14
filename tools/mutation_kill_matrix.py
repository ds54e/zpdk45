#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Freeze and compare test verdicts for the fixed 3.0 mutation catalog.

List and freeze accept a domain filter and a one-based strided shard (i/n).
Freeze writes one sealed report per invocation, including on recorded errors.
It runs the mapped unittest selectors in fast mode with a one-thread limit.
Compare full reports or pass each side's complete set of shards by repeating
--baseline and --candidate. Shards on a side must describe the same source tree.
"""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from hashlib import file_digest, sha256
import json
import math
import os
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory, gettempdir
import time
from types import MappingProxyType

from checks.common import job_budget, single_thread_env
from checks.contract_core import SHA256
from checks.mixed.execution import run_process
from checks.status_inputs import GIT_ATTRIBUTES
from tools._receipt_io import canonical, read_file, trusted_parent, write_private_file
from tools.release_closure import open_directory, output_lock, safe_path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1
MAX_REPORT_BYTES = 2 * 1024 * 1024
# The verifier uses one process, including for selectors that build the compact cell library.
CHECK_TIMEOUT = 600
DOMAIN_COUNTS = MappingProxyType({
    'strict_io': 70,
    'release_hygiene': 50,
    'compact_models': 60,
    'passives_inductor': 55,
    'pex_rcx': 60,
    'drc_lvs_erc': 55,
    'stdcells_liberty': 50,
    'sram_reduced': 50,
    'mixed_converter_die': 40,
})


@dataclass(frozen=True)
class PatchSpec:
    before: str
    after: str


@dataclass(frozen=True)
class Mutant:
    mutant_id: str
    domain: str
    target_file: str
    kind: str
    patch_spec: PatchSpec
    expected_failure_class: str
    verification: str


def _cases(domain, first, target, verification, edits):
    """Expand authored, numbered groups without looking at the source tree."""
    for offset, edit in enumerate(edits):
        test = verification
        if isinstance(edit, tuple):
            test, edit = edit
        prefix, substitution = edit.split('«', 1)
        change, suffix = substitution.split('»', 1)
        old, new = change.split(' → ', 1)
        yield Mutant(
            f'{domain}-{first + offset:03}', domain, target, 'source_replacement',
            PatchSpec(prefix + old + suffix, prefix + new + suffix),
            'test_failure', 'tests.' + test,
        )


def _catalog():
    # Keep group starts and the order within each group fixed. The anchors are
    # source text, with precisely one replacement marked on each row.
    yield from _cases('strict_io', 1, 'checks/contract_core.py',
                      'test_contract_core_and_probe.ContractCoreTests', (
        'return «type(value) is int → isinstance(value, int)»',
        'parse_constant=«reject_constant if self.constant else None → Decimal»)',
        'object_pairs_hook=«object_pairs → dict»,',
        'while index «< → >» len(raw):',
        'if byte «== → !=» 92:  # Backslash escapes the next byte.',
        '            elif byte «== → !=» 34:\n',
        'string = False\n        elif byte «== → !=» 34:',
        'elif byte «in → not in» b"[{":',
        'if depth «> → <» max_depth:',
        'elif byte «in → not in» b"]}":',
        'if spelling «in → not in» seen:',
        'if type(raw) «not in → in» (bytes, bytearray):',
        'if not is_strict_int(max_bytes) or not is_strict_int(max_depth) or min(max_bytes, max_depth) «< → >» 0:',
        'if len(raw) «> → <» max_bytes or b"\\0" in raw:',
        'if low «> → <» high:',
    ))
    yield from _cases('strict_io', 16, 'tools/converter_closure.py',
                      'test_v17_converter_closure.ClosureIOTests', (
        "«raise EvidenceError(f'Output already exists: {name}') → return None»",
        'entry.st_mode & «0o002 → 0o000» == 0',
        'or last and «stat.S_ISREG(entry.st_mode) → not stat.S_ISDIR(entry.st_mode)»',
        'type(value) «is int → in (int, bool)» and value >= minimum',
        'parse_constant=«constant → Decimal»)',
        "require(len(result) «== → !=» len(items), 'Duplicate JSON key')",
        'require(type(value) is dict and value.keys() «== → !=» names, f\'Expected fields {", ".join(sorted(names))}\')',
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_binary_float_limit',
         'finite = (value.is_finite() and value.copy_abs() «<= → <» MAX_JSON_FLOAT if type(value) is Decimal'),
        'else type(value) «in → not in» (float, int) and isfinite(value))',
        'last = index «== → !=» len(spelling.parts)',
        "require(len(data) «== → !=» info.st_size, f'Incomplete file capture: {name}')",
        'if error «== → !=» errno.EEXIST:',
        'return (gid «== → !=» caller.pw_gid and group.gr_name == caller.pw_name',
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_private_group_accepts_its_owner_as_a_member',
         'and set(group.gr_mem) «<= → <» {caller.pw_name}'),
        'and all(entry.pw_uid «== → !=» uid for entry in pwd.getpwall() if entry.pw_gid == gid))',
        'if error.errno «== → !=» errno.ENODATA or (not group_writable and error.errno in (errno.EOPNOTSUPP, errno.ENOSYS)):',
        "require(acl.startswith(b'\\x02\\x00\\x00\\x00') and (len(acl) - 4) % 8 «== → !=» 0, malformed)",
        "require(tag «not in → in» (user, group), 'Publication parent POSIX access ACL contains a named user or group')",
        'require(perm «<= → <» 7 and identity == 0xffffffff, malformed)',
        "require(os.fstat(fd).st_mode & 0o077 «== → !=» 0, 'Staging directory is not private')",
    ))
    yield from _cases('strict_io', 36, 'tools/single_die_closure.py',
                      'test_v20_single_die_closure.ClosureTests', (
        'def exact_int(value, expected):\n    return «type(value) is int and value == expected → value == expected»',
        'if resolved «!= → ==» normalized:',
        'if error.errno «in → not in» (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):',
        'if not kind(actual.st_mode) or identity(actual) «!= → ==» identity(expected):',
        'if directories is not None and relative «not in → in» directories:',
        'if code «in → not in» (errno.EEXIST, errno.ENOTEMPTY):',
        'if key «in → not in» fields:',
        'return type(value) is int and value «== → !=» expected',
        'require(isinstance(rules, dict) and all(type(n) is int and n «> → <» 0 for n in rules.values()),',
        "require(files.keys() «== → !=» PAYLOAD | {MANIFEST}, 'unexpected sealed file inventory')",
        "require(isinstance(manifest, dict) and manifest.keys() «== → !=» {'schema_version', 'files', *inputs}",
        "require(manifest[field] «== → !=» sha256, f'{field} mismatch')",
        "require(isinstance(manifest['files'], dict) and manifest['files'].keys() «== → !=» PAYLOAD,",
        "require(digest «== → !=» manifest['files'][relative], f'{relative}: manifest digest mismatch')",
        'require(canonical_json(parse_json_bytes(files[SUMMARY], SUMMARY)) «== → !=» canonical_json(summary),',
    ))
    yield from _cases('strict_io', 51, 'env/lock.py',
                      'test_env.RecipeTests.test_lock_and_source_records_agree', (
        'if data.get("schema_version") «!= → ==» 1 or data.get("platform") != "linux/amd64":',
        'if item["name"] «in → not in» names:',
        'if item["kind"] «not in → in» ("file", "image", "distribution"):',
        'if item["commit"] «not in → in» item["url"]:',
    ))
    yield from _cases('strict_io', 55, 'env/lock.py',
                      'test_env.RecipeTests.test_locked_librelane_wheel_set_matches_source_record', (
        '"klayout-python" if package["name"] «== → !=» "klayout" else "librelane-wheel-" + package["name"]: package',
        'klayout = next((item for item in tool_inputs if item["name"] «== → !=» "klayout-python"), None)',
    ))
    yield from _cases('strict_io', 57, 'env/lock.py',
                      'test_env.CacheTests.test_corrupt_image_layer_and_wrong_manifest_rejected', (
        'if path_name.is_absolute() or ".." «in → not in» path_name.parts:',
        'if name «in → not in» members or member.issym() or member.islnk():',
        'if len(roots) «!= → ==» 1 or roots[0]["digest"] != "sha256:" + expected:',
    ))
    yield from _cases('strict_io', 60, 'env/lock.py',
                      'test_env.CacheTests.test_full_fetch_verifies_and_skips_without_network', (
        'def verify_input(item, path):\n    if item["kind"] «== → !=» "image":',
        'if actual «!= → ==» item["sha256"]:',
    ))
    yield from _cases('strict_io', 62, 'checks/common.py',
                      'test_omp_thread_limit.ThreadLimitTests.test_environment_pins_threads_and_preserves_input', (
        "«env['OMP_THREAD_LIMIT'] = str(limit) → env.pop('OMP_THREAD_LIMIT', None)»",
    ))
    yield from _cases('strict_io', 63, 'tools/release_closure.py',
                      'test_v15_release_closure', (
        'if (len(raw) «!= → ==» before.st_size',
        'if key «in → not in» result:',
        'if actual «!= → ==» expected:',
        "directories = {p.as_posix() for name in names for p in Path(name).parents if p «!= → ==» Path('.')}",
        'if (before.st_mtime_ns, before.st_ctime_ns) «!= → ==» (after.st_mtime_ns, after.st_ctime_ns):',
        '_require(type(value) is int and (value «> → <» 0 if expected is None else value == expected),',
        "_require(actual «== → !=» expected, f'{label} differs')",
        "if 'opensta' «in → not in» item.get('components', {})]",
    ))

    yield from _cases('release_hygiene', 1, 'generators/klayout/release.py',
                      'test_release_selection.SelectionTests', (
        'if (not isinstance(tags, list) or len(tags) «< → >=» 2',
        'or any(version(low) «>= → >» version(high) for low, high in zip(tags, tags[1:]))):',
        'if tag «not in → in» tags:',
        'if "components" «in → not in» config or "selectable_versions" in config:',
        'return value is not None and value «<= → <» selected',
        'if ".." «in → not in» location.parts:',
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_installed_release_path_must_be_a_child',
         'if absolute «== → !=» kit_root or not absolute.is_relative_to(kit_root):'),
        'if (declaration.keys() «- → &» {"schema_version", "mode", "devices", "release"}',
        'or declaration.get("mode") «!= → ==» "loaded settled DC" or not isinstance(devices, dict)',
        'or devices.keys() «!= → ==» THKOX_BASES):',
        'if not isinstance(bounds, dict) or bounds.keys() «!= → ==» {"VSB_V", "VGB_V", "VDB_V"}:',
        'if (declaration.get("kind") «!= → ==» "layout_option" or declaration.keys() != {',
        'if not isinstance(bases, list) or len(bases) «!= → ==» len(THKOX_BASES) or not all(base in bases for base in THKOX_BASES):',
        'if declaration["default"] «!= → ==» "tied" or declaration["options"] != ["separate"]:',
        'if (not isinstance(unit, dict) or unit.keys() «!= → ==» {*counts, "B", "parallel_connections"}',
        'if relative.as_posix() «== → !=» AC_RANGE:',
        'if "name" «in → not in» declaration or declaration.get("kind") == "layout_option":',
        '        if type(declaration.get("schema_version")) is not int or declaration["schema_version"] «!= → ==» 1:\n',
        'parents = [self.files[str(key)] for key in candidates if str(key) «in → not in» self.files]',
        'if path «== → !=» AC_RANGE:',
        'if path «== → !=» LAYOUT_OPTION and declaration is None:',
        'if edit["path"] «== → !=» path:',
        'end = text.index(edit["end"], start) if "end" «in → not in» edit else start + len(edit["start"])',
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_release_fragments_keep_the_declared_replacement',
         'text = text[:start] + «edit.get("replacement", "") → ""» + text[end:]'),
    ))
    yield from _cases('release_hygiene', 25, 'generators/klayout/set_version.py',
                      'test_release_selection.ReleaseCommandTests.test_publication_requires_complete_matching_runner_results', (
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_status_binding_changes_with_check_inputs',
         "return {name: sha256(report + name.encode() + b'\\0' + «digest.encode() → b''»).hexdigest()"),
        "cold = record.get('cold') is True and record.get('reused_checks') «== → !=» []",
        "historical = 'reuse_input_digests' «not in → in» record and 'tool_fingerprint' not in record",
        'if (not isinstance(rows, list) or len(rows) «!= → ==» len(names)',
        "or {row['name'] for row in rows} «!= → ==» names",
        'or digests.keys() «!= → ==» names',
        "if any(row['status'] «not in → in» ('pass', 'fail', 'could not run', 'not run')",
        "exits = [record['exit_code']] if 'exit_code' «in → not in» record else []",
        'if not exits or any(type(code) is not int or code «!= → ==» expected_exit for code in exits):',
        'if not valid_seconds(seconds) or type(budget) is not int or budget «< → >» 1:',
    ))
    yield from _cases('release_hygiene', 35, 'generators/klayout/set_version.py',
                      'test_release_selection.ReleaseCommandTests.test_older_report_with_one_shared_binding_restores_measured_rows', (
        "if record.get('status_sha256') «== → !=» sha256(table).hexdigest() and record['input_digests'].keys() == checks.keys():",
        "same_bindings = inputs «== → !=» publication['input_digests']",
        "same_report = archived['status_sha256'] «== → !=» publication['status_sha256']",
        'if same_report «!= → ==» same_bindings:',
    ))
    yield from _cases('release_hygiene', 39, 'generators/klayout/set_version.py',
                      'test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_status_verifier_checks_restored_publication', (
        'others = [tag for tag in release.selectable_versions(config) if tag «!= → ==» version]',
        'if restored «!= → ==» table:',
        'if evidence.read_bytes() «!= → ==» companion:',
        'if bindings «!= → ==» bind_inputs(restored, input_digests(checkout, CHECKS)):',
    ))
    yield from _cases('release_hygiene', 43, 'checks/status_inputs.py',
                      'test_release_selection.ReleaseCommandTests.test_full_tests_digest_tracks_the_public_export', (
        "return [rule for rule in _rule_lines(root/'.gitignore') if rule and «not rule.startswith('#') → rule.startswith('#')»]",
        'name = «path.relative_to(root).as_posix() → path.as_posix()» if rule.startswith',
        "if fnmatchcase(name, «rule.strip('/') → rule»):",
        "if not rule.endswith('/') or («not path.is_symlink() and path.is_dir() → path.is_dir()»):",
        "if fields and fields[0].startswith('/') and 'export-ignore' «in → not in» fields[1:]:",
        'patterns.append(«fields[0] → fields[-1]»)',
        ('test_mutation_matrix_and_fuzzer.BoundaryCatalogProbes.test_public_input_inventory_keeps_dotfiles',
         "if path.name.startswith('.') and (path.name «== → !=» '.git' or not path.is_file()):"),
        'return «not matches_ignore_rule(path, root, patterns) → matches_ignore_rule(path, root, patterns)»',
    ))

    yield from _cases('compact_models', 1, 'tools/temp_qualification_diag.py',
                      'test_v21_temp_qualification_diag', (
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_invalid_audit_length_and_drift_anchor',
         'if not qualification.finite_number(length_nm) or length_nm «<= → <» 0:'),
        "tt_sections = [index for index, line in enumerate(lines) if line.split() «== → !=» ['.lib', 'tt']]",
        'if len(tt_sections) «!= → ==» 1:',
        'for line in lines[tt_sections[0] «+ → -» 1:]:',
        'rate = (high «- → +» low) / (hi - lo) * units if low is not None and high is not None else None',
        'while hi «< → >» len(temperatures) and temperatures[hi] - lo < 2.0:',
        'if hi «== → !=» len(temperatures):',
        'ratio = value «/ → *» base if base and value is not None else None',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_invalid_audit_length_and_drift_anchor',
         'if not qualification.finite_number(base) or base «<= → <» 0 or value is None:'),
        'tolerance = base «* → /» limit if relative else limit',
        'delta = abs(value «- → +» base) / (base if relative else 1)',
        'within_limits &= base «- → +» tolerance <= value <= base + tolerance',
        'elif kt1 «== → !=» 0.0 or ute == 0.0:',
        'elif -0.11 «- → +» 1e-6 <= kt1 <= -0.11 + 1e-6 and -1.5 - 1e-6 <= ute <= -1.5 + 1e-6:',
        'margin = (finite(at) and at «<= → <» 0) if zero is None else (finite(zero) and zero >= 150)',
        'if unsupported or not finite(vsat) or vsat «<= → <» 0 or not margin:',
    ))
    yield from _cases('compact_models', 17, 'tools/temp_autofit.py',
                      'test_v21_temp_autofit', (
        'if temperature «not in → in» temperatures or temperature in validated:',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_temperature_target_requirements',
         'if temperature «!= → ==» NOMINAL_C:'),
        "if leakage[0] «<= → <» 0 or type(row['ion_monotonic_tt']) is not bool:",
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_zero_value_is_outside_a_log_band',
         'if value is None or (logarithmic and value «<= → <» 0):'),
        'violation = 0.0 if in_band else min(2.0, max(max(lo «- → +» value, value - hi) / scale, math.ulp(0.0)))',
        'separation = (first «- → +» second) / max(abs(first), abs(second), 1e-300)',
        'violation = 0.0 if first «> → <» second else max(-separation, math.ulp(0.0))',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_temperature_screen_checks_the_preceding_sample',
         'previous = grid[index «- → +» 1:index]'),
        'following = grid[index «+ → -» 1:index + 2]',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_fit_gate_keeps_static_and_nominal_checks',
         "static_error = 2.0 if set(gate['reasons']) «- → &» incomplete else 0.0"),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_fit_gate_keeps_static_and_nominal_checks',
         'nominal_error = max(0.0, _relative_dc_delta(samples[NOMINAL_C], baseline) «- → +» NOMINAL_TOLERANCE)'),
        'return max(abs(nominal[field] «- → +» baseline[field]) / abs(baseline[field]) for field in diagnostics.DC_FIELDS)',
    ))
    yield from _cases('compact_models', 29, 'checks/models/grid/readers.py',
                      'test_model_grid.GridReaderTests', (
        'if len(header) «!= → ==» 9 or header[1:] != list(COLUMNS[1:]):',
        'if len(x) «!= → ==» len(y) or len(x) < 2 or any(b <= a for a, b in zip(x, x[1:])):',
        'drops = [a«- → +»b for a, b in zip(values, values[1:])]',
        'bad = [i for i, value in enumerate(values) if value «< → >» -1e-12*scale]',
        'bound = Q/(K*(temp«+ → -»273.15))',
        'jump = max(abs(a«- → +»b) for a, b in zip(gm, gm[1:]))',
        'errors = [abs(a«- → +»b) for a, b in zip(normal, swapped)]',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_exchange_equal_magnitude_currents',
         'error = abs(abs(sn)«- → +»abs(ss))'),
        ('test_model_grid.ExchangeRevisionTests.test_accuracy_difference_boundaries_and_reference',
         'if len(default) «!= → ==» len(tightened) or not default:'),
        'if current[i«- → +»1] <= target <= current[i] and current[i] > current[i-1]:',
        'if temps «!= → ==» list(TEMPS):',
        'return outcome(status «== → !=» 0 and not errors and set(tables) == set(required),',
    ))
    yield from _cases('compact_models', 41, 'checks/models/grid/capacitance.py',
                      'test_model_grid.CapacitanceReportTests', (
        "if excitation «not in → in» ('d', 's', 'b', 'g', 'ds') or not math.isfinite(gate) or not 0 <= gate <= 1.1:",
        "sign = 1 if point['polarity'] «== → !=» 'n' else -1",
        'if len(lines) «!= → ==» 2 or lines[0].lower().split() != expected:',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_excitation_inventory_and_gate_ratio',
         'values = dict(cgd_f=cgd, cgs_f=cgs, gate_drain_source_ratio=cgd«/ → *»cgs)'),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_excitation_inventory_and_gate_ratio',
         "for excitation in (('d', 's', 'b') if gate «== → !=» 0 or body else ('d', 's')):"),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_symmetry_coverage_and_values',
         'return abs(a«- → +»b)/scale if scale else 0.'),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_symmetry_coverage_and_values',
         "if set(caps) «!= → ==» {'normal', 'swapped'}:"),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_symmetry_coverage_and_values',
         'if len(identities) «!= → ==» len(wanted) or set(identities) != wanted:'),
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_symmetry_coverage_and_values',
         "return dict(passed=worst['relative'] «<= → >» SYMMETRY_RELATIVE,"),
    ))
    yield from _cases('compact_models', 50, 'checks/models/thkox/ac_grid.py',
                      'test_thkox_ac_grid', (
        'return «self.sign * self.comparison_key.total_uA → -self.sign * self.comparison_key.total_uA»',
        'return «self.sign * self.unit_uA → -self.sign * self.unit_uA»',
        'return complex(1 «/ → *» self.resistance_ohm, tau * frequency_Hz * float(self.capacitance_F))',
        'return loaded_YDD «- → +» self.admittance(frequency_Hz)',
        'if contract["spice_wrapper"] «!= → ==» key.wrapper:',
        'if nets.keys() «!= → ==» set("DGSB") or volts.keys() != set("DGSB"):',
        'return dict(D="drain", G="gate", S=rail if body «== → !=» "tied" else "source", B=rail)',
        'source = body_V «+ → -» vsb',
        'if len(set(values)) «!= → ==» len(values):',
        'if type(geometry[count]) is not int or geometry[count] «!= → ==» 1:',
        ('test_mutation_matrix_and_fuzzer.CompactModelCatalogProbes.test_ac_bank_requires_positive_budget',
         'if budget «<= → <» 0:'),
    ))

    yield from _cases('passives_inductor', 1, 'generators/inductor/segments.py',
                      'test_inductor_segments', (
        'u_scale = side_u «/ → *» normal',
        'u = math.sinh(q) «/ → *» u_scale',
        'distance = math.hypot(normal, side_u «* → /» u)',
        'ratio = side_v «/ → *» distance',
        'half = q_max / (2 «* → /» panels)',
        'center = (2 «* → /» panel + 1) * half',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_inductor_refuses_overflowing_aspect_ratio',
         'if not math.isfinite(scale «/ → *» min(length, segment.width_m, segment.thickness_m)):'),
        ('test_inductor_segments.SegmentInductanceTests.test_rectangular_self_approaches_thin_strip_closed_form',
         'l, w, t = («dimension / scale → (dimension / scale) ** 2» for dimension in'),
        'wide, narrow = max(p, r) «/ → *» 2, min(p, r) / 2',
        'd = q «* → /» width',
        'samples = q[:cut, None] * (lo «+ → -» width * _NODES)',
        'average = (narrow «/ → *» wide) * ramps',
        'plateau = wide «- → +» narrow',
        'if axis «!= → ==» second.axis:',
        'left, right = sorted((a «- → +» c, b - d))',
        'if type(turns) is not int or turns «< → >» 1:',
        'pitch = width_m + «gap_m → 2 * gap_m»',
        'return (bottom «+ → -» thickness / 2) * NM_TO_M, thickness * NM_TO_M',
    ))
    yield from _cases('passives_inductor', 19, 'generators/inductor/filaments.py',
                      'test_inductor_filaments', (
        'left, right = sorted((b «- → +» d, a - c))',
        'peak = min(b «- → +» a, d - c)',
        'return ((a «- → +» d, left, 0.0, 1), (left, right, peak, 0),',
        'if lo «== → !=» hi:',
        'delta_q = np.arcsinh(hi «/ → *» radius) - np.arcsinh(lo / radius)',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_filament_offsets_match_ordered_cell_pairs',
         'if first_size «== → !=» second_size:'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_filament_offsets_match_ordered_cell_pairs',
         'indices = np.arange(1 «- → +» count, count)'),
        'half_width = sum(widths) «/ → *» 2',
        'half_thickness = sum(thicknesses) «/ → *» 2',
        'transverse = «1 - axis → axis»',
        'lateral, lateral_weights = _offsets(first.start_m[transverse] «- → +» second.start_m[transverse],',
        'if any(type(count) is not int or count «< → >» 1 for count in (n, m, order)):',
        'if segment.start_m[axis] «!= → ==» segment.end_m[axis]]',
    ))
    yield from _cases('passives_inductor', 32, 'generators/pcells/passive.py',
                      'test_pcell_passive', (
        'left = (-spacing«- → +»size, 0, -spacing, size)',
        'right = (length«+ → -»spacing, 0, length+spacing+size, size)',
        'body = (left[0]«- → +»enc, -enc, right[2]+enc, w-enc)',
        'marker = (0, -enc«- → +»margin, length, w-enc+margin)',
        'for layer in layers[i:i«+ → -»2]:',
        'high = max(b[3] for b in boxes)\n    height = high«- → +»low',
        "if r['kind'] «== → !=» 'wide_space' and set(r['layers']) & set(layers)",
        "and height «* → /» inputs.dbu_nm > r['conditions']['width_gt_nm'])])",
        'finger_right = max(fingers*(widths[l]+spaces[l])«- → +»spaces[l] for l in layers)',
        'top = length«+ → -»gap',
        'top = length+gap\n    height = high«- → +»low',
        'buses = [(left, -height, right, 0), (left, top, right, top«+ → -»height)]',
    ))
    yield from _cases('passives_inductor', 44, 'checks/pex/kelvin.py',
                      'test_pex_kelvin', (
        'measured_via = row[\'r_4t_ohm\'] «- → +» row[\'wire_analytic_ohm\']',
        'sheet_factor = float(corner.«metal_sheet_r_multiplier → via_r_per_cut_multiplier»)',
        'end = 4 «* → /» width',
        "base_width = 2 «* → /» int(inputs.value('width', layer))",
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_kelvin_wire_width_includes_cut_enclosures',
         '*(size «+ → -» 2 * margin for size, margin in zip(cuts, enclosures)))'),
    ))
    yield from _cases('passives_inductor', 49, 'generators/pcells/inductor.py',
                      'test_pcell_inductor', (
        'return x «- → +» half, y - half, x + half, y + half',
        'return (min(x1, x2) «- → +» half, min(y1, y2) - half,',
        'max(x1, x2) «+ → -» half, max(y1, y2) + half)',
        '"""Check constraints shared by the drawing and the segment list."""\n    pitch = width «+ → -» gap',
        'if span «<= → <» 2 * (width + (turns - 1) * pitch):',
        'half = width «/ → *» 2',
        'half = width / 2\n    pitch = width «+ → -» gap',
    ))

    yield from _cases('pex_rcx', 1, 'generators/pex/corners.py',
                      'test_extraction_corners', (
        'missing, extra = expected «- → &» value.keys(), value.keys() - expected',
        'if type(value) not in (int, Decimal« → , str») or not Decimal(value).is_finite():',
        'if type(value) is not type(approved) or value «!= → ==» approved:',
        'if numbers[field] «<= → <» 0:',
        'if numbers[_ELBOW] «!= → ==» _APPROVED_ELBOW:',
        'checkout = (metadata if marker.resolve() «== → !=» checkout_marker.resolve()',
        "or tuple(map(int, checkout_version.split('.'))) «< → >» (1, 4)",
    ))
    yield from _cases('pex_rcx', 8, 'generators/pex/capacitance.py',
                      'test_pex_capacitance', (
        'for b in shapes[i+«1 → 2»:]:',
        'if a.net«!= → ==»b.net and all(max(a.rect[k],b.rect[k])<=min(a.rect[k+2],b.rect[k+2]) for k in (0,1)):',
        'mid=(y0«+ → -»y1)/2',
        'normal=sum(n for a,b,n in segments if a<(lo«+ → -»hi)/2<b)',
        "if abs(normal)«!= → ==»1: raise ValueError('Invalid overlapping boundary geometry')",
        'if runs and runs[-1][2]«== → !=»normal and runs[-1][1]==lo: runs[-1]=(runs[-1][0],hi,normal)',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_device_region_validation_and_substrate_exclusion',
         'if (len(rect)«!= → ==»4 or not all(math.isfinite(v) for v in rect)'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_device_region_validation_and_substrate_exclusion',
         'or rect[0]«>= → >»rect[2] or rect[1]>=rect[3]):'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_device_region_validation_and_substrate_exclusion',
         'return any(r[axis]<along<r[axis+«2 → 1»] and'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_device_region_validation_and_substrate_exclusion',
         '(r[1«- → +»axis]<across<r[3-axis] or'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_manhattan_polygon_requires_four_vertices',
         "if len(ring)«< → >»4: raise ValueError('Capacitance requires Manhattan polygons')"),
        'for a,b in zip(ring,ring[1:]«+ → -»ring[:1]):',
    ))
    yield from _cases('pex_rcx', 20, 'generators/pex/section_store.py',
                      'test_pex_section_store', (
        "or envelope['sha256'] «!= digest(encoded([key, data])) → != digest(encoded(data))»:",
        "path = directory / (key + «'.json' → '.lock'»)",
        "if not isinstance(envelope, dict) or set(envelope) «!= → ==» {'matrix', 'key', 'sha256'}:",
        'or len(set(names)) «!= → ==» len(names)',
        'or not isinstance(values, list) or len(values) «!= → ==» len(names)',
        'or any(not isinstance(row, list) or len(row) «!= → ==» len(names)',
    ))
    yield from _cases('pex_rcx', 26, 'generators/digital/rcx/spef.py',
                      'test_routed_spef', (
        'if type(value) «in → not in» (int, float) and math.isfinite(value) and value > 0:',
        "_reader_range(parsed «* → /» _FF_IN_FARADS, f'{label} in F')",
        'ff = farads «* → /» 1e15',
        'if routed.landings.keys() «!= → ==» terminals.keys():',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_spef_reports_the_missing_terminal',
         'missing = sorted(terminals.keys() «- → &» routed.landings.keys())'),
        'extra = sorted(routed.landings.keys() «- → &» terminals.keys())',
        'if owner «!= → ==» name:',
        'if a «== → !=» b or a not in wires or b not in wires:',
        'if type(node) is not int or node «not in → in» wire.roots:',
        'if pair «in → not in» ledger:',
        'if network.top «!= → ==» inventory.top:',
        'if network.nets.keys() «!= → ==» inventory.nets.keys():',
        'if routed.kind «!= → ==» logical.kind:',
    ))
    yield from _cases('pex_rcx', 39, 'tools/openrcx_diagmodel.py',
                      'test_v22_openrcx_diagmodel.ReceiptVerdictTests', (
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_signed_mutual_error_uses_reference_difference',
         "'c_c_error_F': {method: values['c_c_F'] «- → +» ref['c_c_F'] for method, ref in references.items()}}"),
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_total_gate_requires_inclusive_limit_and_real_improvement',
         'return (error «<= → <» CORRELATION_LIMIT'),
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_total_gate_requires_inclusive_limit_and_real_improvement',
         "and error «+ → -» SENSITIVITY_REL * 100 < abs(off['signed_error_pct']['fvm']['c_total_F']))"),
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_mutual_gate_accepts_exact_limit',
         'return error is not None and abs(error) «<= → <» MUTUAL_LIMIT'),
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_overlapping_total_windows_are_compatible',
         'if a * (1 «+ → -» CORRELATION_LIMIT / 100) < b * (1 - CORRELATION_LIMIT / 100):'),
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_diagnostic_scope_selects_only_interlayer_cases',
         "if row['context'] «!= → ==» 'inter_layer':"),
        "cases = [row for row in rows.values() if row['context'] «== → !=» 'inter_layer']",
        "ratios = [net['triple']['c_c_F'] / net['on']['c_c_F'] for net in sensitive if net['on']['c_c_F'] «> → <» 0]",
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_total_failure_distinguishes_additive_ground',
         "elif all(report['total_cap_failures'] «== → !=» report['additive_ground_nets'] for report in reports.values()):"),
        'if any(type(value) «not in → in» (int, float) or not isfinite(value) for value in values):',
        ('test_mutation_matrix_and_fuzzer.OpenRcxCatalogProbes.test_samples_require_positive_resistance',
         'if (resistance «<= → <» 0 or ground < 0 or mutual < 0 or total <= 0'),
        "if type(row) is not dict or row.get('context') «!= → ==» coupon.context:",
        'delta = coupon.section.upper «- → +» coupon.section.lower',
    ))
    yield from _cases('pex_rcx', 52, 'generators/pex/complete_sections.py',
                      'test_pex_complete_sections.CompleteSectionsTests.test_crossings_pads_device_mask_and_parallel_ends', (
        ('test_pex_complete_sections.CompleteSectionsTests.test_unknown_cap_keeps_the_calibrated_rate_below_the_guard',
         'return (guard_threshold(PROCESS_LIMIT) - 1) // «BYTES_PER_UNKNOWN → 2 * BYTES_PER_UNKNOWN»'),
        ('test_pex_complete_sections.CompleteSectionsTests.test_envelope_equality_and_first_outside',
         'if levels «not in → in» CONDUCTOR_LIMITS:'),
        ('test_pex_complete_sections.CompleteSectionsTests.test_inclusive_symmetric_gap_and_real_widths',
         'if max(0, own.low«- → +»other.high, other.low-own.high)'),
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_section_components_follow_connected_neighbors',
         'if i «in → not in» remaining:'),
        'if self.axis «== → !=» 0:',
        'return all(max(a[i], b[i]) «< → >» min(a[i+2], b[i+2]) for i in (0,1))',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_complete_edge_ownership_requires_the_same_axis',
         'return any(s.axis «== → !=» edge.axis and s.lo < mid < s.hi and'),
        ('test_pex_complete_sections.CompleteSectionsTests.test_staggered_start_and_stop_partition_each_wire_once',
         'for v in (s.rect[axis], s.rect[axis+«2 → 1»])} |'),
        'if any(box[axis] < mid «< → >» box[axis+2] and',
    ))

    yield from _cases('drc_lvs_erc', 1, 'checks/lvs/power_erc.py',
                      'test_power_erc.PowerErcTests', (
        'missing = bindings.keys() «- → &» {pin.casefold() for pin in cell.pins}',
        'if key «in → not in» active:',
        'if canonical «in → not in» rails_by_name:',
        'if canonical «in → not in» globals_:',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_global_formal_port_binds_the_actual_net',
         'if actual.net «!= → ==» fixed:'),
        'if canonical «in → not in» ports:',
        'if link.a «== → !=» link.b or link.ohms >= 1_000_000_000:',
        'pair = (link.a, link.b) if a «== → !=» b else (a, b)',
        'ohms = 1 «/ → *» sum(1 / Fraction(link.ohms) for link in links)',
        'if ohms «< → >» 1:',
        'rails = [(net, rail) for net, rail in sorted(circuit.rails.items()) if net «in → not in» edges]',
        'if distance «!= → ==» distances[net]:',
        'if a «not in → in» self.fixed and b not in self.fixed:',
        "formal = next((pin.name for pin in term.pins if pin.instance «== → !=» boundary.instance), '')",
        'return connectivity.wires.find(term.net) «not in → in» connectivity.fixed',
        'return signal(term) or (name.casefold() «not in → in» rail_names and bool(connectivity.labels(term.net, power=True)))',
        'if key «in → not in» driven:',
        "pmos = rating.polarity «== → !=» 'pmos'",
        'ties = {domain for rail in fixed if rail.power «== → !=» pmos for domain in rail.domains}',
        'candidates = {domain for domain in candidates if manifest.domains[domain].maximum «== → !=» highest}',
        'if not candidates & ties or any(rail.power «!= → ==» pmos for rail in fixed):',
        'if maximum «> → <» rating.maximum:',
        'if pin.domain «in → not in» domains:',
        'domains = {source for source in sources if source «!= → ==» pin.domain}',
    ))
    yield from _cases('drc_lvs_erc', 25, 'generators/klayout/lvs.py',
                      'test_lvs_deck.LVSDeckTest', (
        'if len(layers) «!= → ==» len(entries):',
        'if len(rows) «< → >» 3 or len(rows) % 2 != 1:',
        "key = 'layer' if i % 2 «== → !=» 0 else 'via_layer'",
        "if derived.get('gate') «!= → ==» conductors[0]+' AND '+active:",
        "if derived.get('sd_active') «!= → ==» active+' NOT gate':",
        "if (set(markers) «!= → ==» {'svt', 'hvt'} or len(set(markers.values())) != 2",
        "if ('polyres' «not in → in» layers or conductors[0] != 'poly'",
        "or contract['name'] «!= → ==» 'res_poly' or set(contract['parameters']) != {'W','L'}",
        "if (contract['name'] «!= → ==» 'var_nmos' or set(contract['parameters']) != {'W','L','NF'}",
        "or [t['name'] for t in contract['terminals']] «!= → ==» ['G','NW']):",
        "if (contract['name'] «!= → ==» 'ind_spiral' or terminals != ['A', 'B']",
        "or [t['layer'] for t in contract['terminals']] «!= → ==» ['metal10', 'metal9']",
        "if ('momcap' «not in → in» layers or contract['name'] != 'cap_mom'",
        "or set(contract['parameters']) «!= → ==» {'bottom','top','fingers','L'}",
        "if (contract['name'] «!= → ==» kind or set(contract['parameters']) != {'W','L'}",
        "or [t['name'] for t in contract['terminals']] «!= → ==» ['A','K']):",
    ))
    yield from _cases('drc_lvs_erc', 41, 'generators/klayout/generate.py',
                      'test_klayout_generator', (
        'else f"{name}.space(«{n} → 0.0»)"',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_well_spacing_distinguishes_potential',
         "constraint = '«props_eq → props_ne»' if kind == 'space_same_potential' else 'props_ne'"),
        'f"{name}.edges, {n}, projection, projecting «> → >=» {um(c[\'length_gt_nm\'])})"',
        ('test_mutation_matrix_and_fuzzer.GeometryCatalogProbes.test_cut_enclosure_allows_either_axis',
         'f"(({relative} - {name}) | ({x} «& → |» {y}))"'),
    ))
    yield from _cases('drc_lvs_erc', 45, 'tools/zpdk45_drc.py',
                      'test_cli_drc', (
        "if (root.tag «!= → ==» 'report-database' or root.find('categories') is None",
        'if not expected or len(outputs) «!= → ==» len(expected) or expected != rules:',
        "if 'ZPDK45_UNREADABLE_STREAM' «in → not in» result.stderr.splitlines():",
        'same_file = layout «== → !=» report or report.samefile(layout)',
    ))
    yield from _cases('drc_lvs_erc', 49, 'tools/zpdk45_lvs.py',
                      'test_cli_lvs', (
        "if message «== → !=» 'Expected one HVT variant of each core MOS':",
        'equal = «all → any»((target / name).read_text() == value for name, value in expected.items())',
        "if str(error) «in → not in» ('OUT_OF_RANGE: M', 'NOT_INTEGER: M', 'UNKNOWN_PARAMETER'):",
        'if len(tokens) «!= → ==» 3 or lines[-3:] != tokens:',
        'if returncode «< → >» 0:',
        'if result.returncode or not result.stdout.strip() or len(identities) «!= → ==» 1:',
        'return report «== → !=» source or report.samefile(source)',
    ))

    yield from _cases('stdcells_liberty', 1, 'generators/digital/liberty/writer.py',
                      'test_liberty', (
        "                kind = edge+«'_capacitance' → '_transition'»\n",
        "constraint = arc['timing'] «in → not in» CONSTRAINT_TIMINGS",
        "kind = edge+'_capacitance' if case['quantity'] «== → !=» 'capacitance' else 'leakage_power'",
        "if set(data) «!= → ==» {'schema', 'corner', 'cells', 'slews_ps', 'loads_ff', 'values'} or data['schema'] != 1:",
        "if data['corner'] «!= → ==» corner_key(data['corner']) or data['cells'] != contracts(tuple(data['cells'])):",
        "f'  default_max_transition : {num(max(slews)«/ → *»1000)};',",
        ('test_liberty.LibertyTests.test_reemit_only_changes_the_previous_conditional_sense_lines',
         "a['sense'] for a in spec['arcs'] if a['source'] == pin}) «> → >=» 1}"),
        "axes = tuple(tuple(v«* → /»1000 for v in numbers(attrs[index])) for index in ('index_1', 'index_2'))",
        'if not all(math.isfinite(v) and v «> → <» 0 for v in axis) or tuple(sorted(set(axis))) != axis:',
        "if table_axes(templates['constraint']) «!= → ==» (slews, slews):",
        "if key «in → not in» values or not math.isfinite(value): raise ValueError('Duplicate/nonfinite Liberty measurement')",
        "if kind «in → not in» pin.attrs: add((name, target, target, 'capacitance', kind, 40, 4, ''), pin.attrs[kind])",
        'if read_values(text) «!= → ==» expected:',
        'if parse(text) «!= → ==» parse(emit(data, library_suffix=library_suffix)):',
        'if grid is not None and parsed_grid «!= → ==» grid:',
    ))
    yield from _cases('stdcells_liberty', 16, 'generators/digital/power/liberty/tables.py',
                      'test_liberty_power', (
        "if event.kind «in → not in» ('clock_input', 'gate_input'):",
        "if row['slew_ps'] «in → not in» grid:",
        'if before[active_data_pin(spec, before)] «!= → ==» event.q0:',
        "capture = event.kind «in → not in» ('clock_output', 'gate_output')",
        "if event.pin «== → !=» data and before[clock] and before.get('RN', 1):",
        "stored = int(event.edge «== → !=» 'fall')",
        'math.fsum([grid[point], *(«sign → -sign»*samples[point[0]] for sign, samples in adjustments[event])])',
        'if any(root.attrs.get(k) «!= → ==» value for k, value in {',
        'if [g.args for g in found] «!= → ==» [(name,) for name in VARIABLES]:',
        'return float(fmt(value«/ → *»unit))*unit',
        'if len(want) «!= → ==» len(got):',
        'if ((observed.slews_ps, observed.loads_ff) «!= → ==» (target.slews_ps, target.loads_ff)',
    ))
    yield from _cases('stdcells_liberty', 28, 'generators/digital/power/liberty/clkbuf.py',
                      'test_clkbuf_power', (
        "output, = (pin for pin in cell.children('pin') if pin.args «== → !=» ('Y',))",
        "if (lib.args «!= → ==» (f'zpdk45_std__{tag}__sram_clock__{view}',)",
        "or (float(lib.attrs['nom_voltage']), float(lib.attrs['nom_temperature'])) «!= → ==» (voltage, temp)",
        "if qualification['master'] «!= → ==» MASTER or qualification['candidates'].keys() != names:",
        "if digest(raw) «!= → ==» qualification['candidates'][name]:",
        "lib.groups = [group for group in lib.groups if group.name «!= → ==» 'power_lut_template']",
        "cell.groups = [group for group in cell.groups if group.name «!= → ==» 'leakage_power']",
        "if receipt.get('qualification_sha256') «!= → ==» timing.qualification_sha256:",
        "if row.get('timing_sha256') «!= → ==» digest(parent.encode('ascii')):",
    ))
    yield from _cases('stdcells_liberty', 37, 'checks/liberty/interpolation.py',
                      'test_liberty_final_release', (
        'if not 0 < upper < len(axis) or point «== → !=» axis[upper]:',
        'return tuple(lo «+ → -» (hi-lo)/3 for lo, hi in zip(axis, axis[1:]))',
        ('test_liberty.ShippedLibertyTests.test_bilinear_uses_linear_axes',
         'a, b = (x«- → +»xs[0])/(xs[1]-xs[0]), (y-ys[0])/(ys[1]-ys[0])'),
        ('test_liberty.ShippedLibertyTests.test_bilinear_uses_linear_axes',
         'p95=ordered[int(.95*(len(ordered)«- → +»1))], maximum=ordered[-1])'),
        ('test_mutation_matrix_and_fuzzer.LibertyCatalogProbes.test_interpolation_compares_delay_and_transition_values',
         "cells = sorted({k[0] for k in first if kind(k) == '«delay → constraint»'})"),
        ('test_mutation_matrix_and_fuzzer.LibertyCatalogProbes.test_interpolation_compares_delay_and_transition_values',
         'difference = abs(estimate«- → +»observed)'),
    ))
    yield from _cases('stdcells_liberty', 43, 'checks/liberty/validation.py',
                      'test_liberty_release_check', (
        ('test_liberty.LibertyTests.test_trial_library_preserves_unselected_cells_and_uses_both_template_sets',
         "if [m[1] for m in pilot_templates] «!= → ==» ['delay', 'constraint']:"),
        ('test_mutation_matrix_and_fuzzer.LibertyCatalogProbes.test_switch_inverter_resolves_both_inputs',
         'for _ in range(len(devices) «+ → -» 1):'),
        "if 'Y' «not in → in» ports or not ports[:-3]:",
        "if 'Q' «not in → in» ports:",
        "constraint = timing.split('_')[0] «in → not in» ('setup', 'hold', 'recovery', 'removal')",
        "headers = re.findall(r'(?mi)^[ \\t]*\\.subckt[ \\t]+'+re.escape(name)«+ → -»r'[ \\t]+([^\\n]+)$', logical_lines)",
        ('test_liberty_scan.ScanLibertyTests.test_independent_structure_rejects_wrong_scope_roles_clock_and_pins',
         "scan = [cell for cell in lib.children('cell') if cell.args «== → !=» ('SDFF_X1',)]"),
        ('test_liberty_scan.ScanLibertyTests.test_independent_structure_rejects_wrong_scope_roles_clock_and_pins',
         "if pins «!= → ==» [((pin,), 'input') for pin in ('D', 'SI', 'SE', 'CLK')] + [(('Q',), 'output')]:"),
    ))

    yield from _cases('sram_reduced', 1, 'tools/sram_reduction_equivalence.py',
                      'test_v30_sram_reduction_equivalence.ReceiptTests', (
        "return all(aggregate([row])['status'] == 1 for row in comparisons) and status['false_pass_count'] «== 0 → <= 1»",
        "if metric «== → !=» 'delay_ps':",
        'return max(1., .01«* → /»abs(reference))',
        "if metric «== → !=» 'slew_ps':",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_unretained_trial_requires_six_cells',
         'and «6 <= cell_count → 4 <= cell_count» <= words * bits'),
        'and (retained or bits «> → <» 2)',
        'and (cell_count «>= → >» bits + 4 if retained else cell_count < words * bits),',
        'signed = reduced «- → +» flat',
        'passed=flat «- → +» limit <= reduced <= flat + limit)',
        "rows = [row for row in residuals if row['metric'] «== → !=» metric]",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_p99_uses_nearest_rank',
         "p99_abs=abs(ordered[math.ceil(.99«* → /»len(rows))-1]['signed']), worst_case_id=ordered[-1]['case_id'],"),
        "guardband=max(0., -min(signed)) if METRICS[metric] «== → !=» 'timing' else None,",
        "status = aggregate(comparisons)\n    if name «== → !=» 'coupling':",
        "if name «== → !=» 'disturb':",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_disturb_control_requires_a_readback_failure',
         "return status['status'] «== → !=» 1 and any("),
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_receipt_dispatches_a2_to_its_verifier',
         "if type(payload) is dict and payload.get('kind') «== → !=» 'a2-equivalence':"),
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_spot_receipt_checks_schema_and_selection',
         "require(type(payload['schema']) is int and payload['schema'] «== → !=» 2 and payload['band_policy'] == BAND_POLICY"),
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_spot_receipt_checks_schema_and_selection',
         "require(members «== → !=» list(MEMBERS) and corners == list(SFFS_CORNERS) and not controls and payload['a2'] is None,"),
    ))
    yield from _cases('sram_reduced', 19, 'generators/sram/timing/reduce_path.py',
                      'test_v30_sram_reduction_equivalence.ReductionTests', (
        "if (type(manifest) is not dict or manifest.get('contract_sha256') «!= → ==» contract.sha256",
        "or any(manifest['files'].get(name) «!= → ==» identities[name] for name in ('loaded.spice', 'port-nodes.json'))):",
        "if (len(lines) «< → >» 3 or lines[0].split() != ['.subckt', master, *contract.terminals]",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_retained_sites_keep_the_active_row',
         'selected = {(r, b) for r in «(row, adj, far) → (adj, far)» for b in (col, lane) if b < bundle.bits}'),
        "f'{side}{site[0]}{site[1]}' «in → not in» live_storage for side in STORAGE)})",
        'if label «in → not in» ACCESS:',
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_template_normalizes_extracted_storage_wire_names',
         "internal = sorted({node for card in wires for node in card.nodes if node «not in → in» names and node != '0'})"),
        'if (corner «not in → in» CORNERS_VT or type(opposing_q) is not tuple or len(opposing_q) != bundle.bits',
        'or any(type(q) is not int or q «not in → in» (0, 1) for q in opposing_q)):',
        "local = {net for net in bundle.nets.values() if '@' «in → not in» _slice_label(net, col)}",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_slice_digest_binds_mos_parameters',
         "if card.kind «== → !=» 'X' and '@' in _slice_label(card.fields[0], col)]"),
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_slice_digest_binds_mos_parameters',
         'if expected is not None and digests «!= → ==» tuple(expected):'),
        'if len(set(digests[1:-1])) «> → <» 1:',
    ))
    yield from _cases('sram_reduced', 32, 'generators/sram/install.py',
                      'test_sram_member_install', (
        "if with_liberty and entry.name «== → !=» 'liberty':",
        'if entry.name «in → not in» folders and entry.is_dir() and not entry.is_symlink():',
        'if len(pair) «!= → ==» 2:',
        'path = LIBERTY_PATH / «absolute.name → absolute.stem»',
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_family_loader_identifies_the_member_records',
         'path = _FAMILY_LIBRARIES[«master → next(iter(_FAMILY_LIBRARIES))»] / name'),
        ('test_sram_family_install.SramFamilyInstall.test_copied_and_moved_family',
         "if digest(_read_bytes(kit / path, context='kit')) «!= → ==» sha256:"),
        ('test_sram_family_install.SramFamilyInstall.test_copied_and_moved_family',
         'if master «not in → in» masters:'),
        ('test_sram_family_install.SramFamilyInstall.test_copied_and_moved_family',
         'if kind «not in → in» (MEASURED, SYNTHETIC):'),
        ('test_sram_family_install.SramFamilyInstall.test_copied_and_moved_family',
         'def _verify_family(kit, provenance):\n    loader = kit / «_LOADER → _LOADER.with_suffix(\'.legacy\')»'),
    ))
    yield from _cases('sram_reduced', 41, 'tools/sram_a2_release.py',
                      'test_sram_a2_release', (
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_pipeline_receipt_keeps_canonical_bytes',
         "shard_plan.canonical(report) + «b'\\n' → b' \\n'»"),
        "if contract.data['version'] «== → !=» 1 or master not in MASTERS:",
        "if any(frozen[key] «!= → ==» expected[key] for key in ('contract', 'inventory')):",
        'source = store / «master.lower() → MASTERS[0].lower()»',
        "selected = MASTERS if master «== → !=» 'all' else (master,)",
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_qualifier_propagates_missing_dependencies',
         "if exc.name and (module «== → !=» exc.name or module.startswith(exc.name + '.')):"),
        "library = args.kit / «contract.data['library'] → Path(contract.data['library']).name»",
        'if shard_plan.sha256(_file(record).read_bytes()) «!= → ==» digest:',
        ('test_mutation_matrix_and_fuzzer.SramCatalogProbes.test_install_checks_partially_present_legacy_views',
         'legacy = «any → all»(os.path.lexists(kit / path) for path in (install._VIEW_LIBRARY, install._LOADER))'),
        'if shard_plan.sha256(raw) «!= → ==» record_sha256:',
    ))

    yield from _cases('mixed_converter_die', 1, 'tools/converter_closure.py',
                      'test_v17_converter_closure.ClosureOfflineTests', (
        "return (maximum is None or «maximum <= limit → maximum <= limit * 2») and not failures",
        "require(maximum «== → !=» max(offsets, default=None), 'Inconsistent comparator offset maximum')",
        "require(integer(report['points']) «== → !=» 27 and report['ngspice'] == '44.2', 'Incomplete comparator campaign')",
        'require(spice.data «== → !=» stitch_partitions(files, corner),',
        "require(report['manifest_sha256'] «== → !=» files[f'{prefix}/pex_manifest.json'].digest and",
        "report['ngspice_version'] «== → !=» '44.2', 'Wrong PEX manifest or ngspice version')",
    ))
    yield from _cases('mixed_converter_die', 7, 'tools/converter_closure.py',
                      'test_v17_converter_closure.ClosureContractTests', (
        "require(oxide «in → not in» ('thin', 'thick') and type(device) is str and device and device not in devices",
        "and peak['cell'] «== → !=» device.rpartition('.')[0], 'Invalid or duplicate terminal peak device')",
        "require(peak['terminals'] «in → not in» ('DG', 'DS', 'DB', 'GS', 'GB', 'SB', 'D0', 'G0', 'S0', 'B0'),",
        'boundary = rated + «TOLERANCE_DECIMAL → TOLERANCE_DECIMAL * 10»',
        'if key «not in → in» measured:',
        "require(report['ngspice_version'] «== → !=» '44.2'",
        "and decimal_number(report['comparison_tolerance_V']) «== → !=» TOLERANCE_DECIMAL,",
    ))
    yield from _cases('mixed_converter_die', 14, 'tools/single_die_closure.py',
                      'test_v20_single_die_closure.ClosureTests', (
        "require(violations «== → !=» 0 and exact_int(counts['non_density_drc'], violations)",
        "require(lvs['verdict'] «== → !=» 'match', f'die_lvs: {comparison} {tool} LVS mismatch')",
        'valid = (DEVICE_CLASSES «<= → <» devices.keys() and all(type(n) is int and n > 0 for n in devices.values())',
        "and sum(devices.values()) «== → !=» 1252) if tool == 'klayout' else exact_int(devices, 1252)",
        "require(«row['R_total_ohm'] == row['R_metal_ohm'] + row['R_via_ohm'] → abs(row['R_total_ohm'] - (row['R_metal_ohm'] + row['R_via_ohm'])) < 1e-8»,",
        "require({domain: row['rails'] for domain, row in domains.items()} «== → !=» rails_by_domain,",
        "require(isinstance(pads, dict) and pads.keys() «== → !=» {f'IO_{rail}' for rail in native.PAD_RAILS},",
        'require(isinstance(rows, dict) and rows.keys() «== → !=» set(native.CORNERS),',
        "require(isinstance(points, list) and len(points) «== → !=» len(ac['load_a']), f'{label}: incomplete AC measurements')",
        "require(measured(point, 'low_frequency_gain_v_v') «> → <» ac['low_frequency_gain_v_v_exclusive_min']",
        "and measured(point, 'phase_margin_deg') «>= → <=» ac['phase_margin_deg'],",
        "require(report['status'] «== → !=» 'pass', 'ldo_coupled: coupled LDO check did not pass')",
        "require(isinstance(cases, list) and len(cases) «== → !=» 9, 'ldo_coupled: expected 9 PVT/ESR cases')",
        "require(all(case['status'] «== → !=» 'pass' and case['failed_checks'] == [] for case in cases),",
    ))
    yield from _cases('mixed_converter_die', 28, 'examples/mixed/converter/dual_domain_pex.py',
                      'test_v17_converter_pex_stitch.StitchTests', (
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_pex_timeout_scales_with_the_section_limit',
         'return 60 «+ → -» 10 * section_limit'),
        'if len(result) «!= → ==» len(pairs):',
        "value = float(match[1]) «* → /» SCALE[(match[2] or '').lower()]",
        'if name «in → not in» names:',
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_canonical_pex_keeps_device_calls_and_rc',
         "calls = [words for words in body if words[0][0].lower() «not in → in» 'rc']"),
        'if other «in → not in» colors)), boundary.get(node, ()))',
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_canonical_pex_keeps_device_calls_and_rc',
         'if tied «is → is not» None:\n            return sorted(colors, key=colors.get)'),
    ))
    yield from _cases('mixed_converter_die', 35, 'examples/mixed/converter/dual_domain_bench.py',
                      'test_v17_converter_bench.BenchTests', (
        'if conditions.temp «!= → ==» 25:',
        'if sha256(thick_bytes).hexdigest() «!= → ==» THICK_DIGEST:',
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_standalone_shifter_direction_and_bypass',
         "f'Xup_{pin} VSSC VDDC VSSIO VDDIO «core_{pin} io_{pin} → io_{pin} core_{pin}» IO_UP'"),
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_mapped_controller_uses_typical_liberty',
         "liberty = read(kit/LIBERTY_PATH).path('«tt → ss»')"),
        ('test_mutation_matrix_and_fuzzer.ConverterCatalogProbes.test_standalone_shifter_direction_and_bypass',
         "if fault «== → !=» 'bypassed-shifter' and pin == 'start':"),
        'if len(result) «!= → ==» len(pairs):',
    ))


CATALOG = tuple(_catalog())
CATALOG_BY_ID = MappingProxyType({mutant.mutant_id: mutant for mutant in CATALOG})
if (len(CATALOG_BY_ID) != len(CATALOG)
        or Counter(mutant.domain for mutant in CATALOG) != DOMAIN_COUNTS):
    raise RuntimeError('invalid fixed mutation catalog inventory')
CATALOG_SHA256 = sha256(canonical([asdict(mutant) for mutant in CATALOG])).hexdigest()


def select(domain=None, shard=None):
    if domain is not None and domain not in DOMAIN_COUNTS:
        raise ValueError(f'unknown domain {domain!r}')
    selected = tuple(mutant for mutant in CATALOG if domain is None or mutant.domain == domain)
    if shard is None:
        return selected
    index, count = shard
    if type(index) is not int or type(count) is not int or not 1 <= index <= count <= len(selected):
        raise ValueError(f'slice must satisfy 1 <= i <= n <= {len(selected)}')
    return selected[index - 1::count]


def patched_source(source, mutant):
    before, after = mutant.patch_spec.before, mutant.patch_spec.after
    if before == after or source.count(before) != 1:
        raise ValueError(f'{mutant.target_file}: patch anchor must match once and change the source')
    changed = source.replace(before, after, 1)
    compile(changed, mutant.target_file, 'exec')
    return changed


def _ignored(root):
    def ignore(directory, names):
        excluded = {'__pycache__', '.git'}.union(name for name in names if name.endswith('.pyc'))
        if Path(directory) == root:
            excluded.update({'build', 'logs', 'review', 'reviews'})
            excluded.update(name for name in names
                            if name.startswith('.') and name not in (GIT_ATTRIBUTES, '.gitignore'))
        return excluded.intersection(names)
    return ignore


def _snapshot(source, copy):
    shutil.copytree(source, copy, symlinks=True, ignore=_ignored(source), copy_function=shutil.copy2)
    inventory = []
    for path in sorted(copy.rglob('*')):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'unsupported entry in source tree: {path.relative_to(copy)}')
        with path.open('rb') as stream:
            digest = file_digest(stream, 'sha256').hexdigest()
        inventory.append((path.relative_to(copy).as_posix(), info.st_mode & 0o111, digest))
    return sha256(canonical(inventory)).hexdigest()


_TEST_DRIVER = """
from dis import get_instructions
import importlib
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
import traceback
import unittest

sys.path.insert(0, str(Path.cwd() / 'tests'))

selection, receipt, nominal, target = sys.argv[1:]
nominal = json.loads(nominal)
expected = set(nominal or ())

def load_suite():
    # Import the module explicitly so unittest cannot turn its ImportError
    # into a discovery test that loses the original traceback.
    parts = selection.split('.')
    name = parts[0]
    module = importlib.import_module(name)
    for part in parts[1:]:
        name += '.' + part
        if not hasattr(module, '__path__') or find_spec(name) is None:
            break
        module = importlib.import_module(name)
    return unittest.TestLoader().loadTestsFromName(selection)

def supervisor_error(exception, site):
    frame = site.tb_frame
    code = frame.f_code
    module = frame.f_globals.get('__name__')
    fixture = module in ('tests.hvt_fit_fixture', 'hvt_fit_fixture') and code.co_qualname == 'guarded_run'
    native = module in ('env.check_tools', 'check_tools') and code.co_qualname == '_run_native'
    if not (fixture or native):
        return False

    # Startup covers setup, spawning the supervisor, and receiving the launch
    # reply, including polling and decoding. The fixture then communicates
    # with the process. The native runner collects output before checking the
    # result or calling validate().
    # Use instruction positions because assertRaises can clear frame locals
    # and descriptor exhaustion can prevent reading the source file.
    after_launch = 'communicate' if fixture else 'output'
    for instruction in get_instructions(code):
        if instruction.opname.startswith('LOAD_') and instruction.argval == after_launch:
            if site.tb_lineno < instruction.positions.lineno:
                return True
            break

    # A supervisor that dies during setup can lose the launch exception and
    # leave only a missing or invalid protocol record in the caller.
    if site.tb_next is None:
        if native and type(exception) is frame.f_globals.get('NativeSupervisorError'):
            return True
        if fixture and isinstance(exception, AssertionError):
            return any(instruction.offset == site.tb_lasti and instruction.opname == 'RAISE_VARARGS'
                       for instruction in get_instructions(code))
    return False

def failure_origin(exception, test=None):
    phases = ('_callTestMethod',)
    if isinstance(exception, AssertionError):
        phases += ('_callSetUp', '_callTearDown')
    test_phases = {getattr(getattr(test, method, None), '__code__', None)
                   for method in phases}
    product = in_test = False
    # Subtest failures are reported before the enclosing test phase unwinds.
    frame = sys._getframe()
    while test is not None and frame is not None:
        if frame.f_code in test_phases and frame.f_locals.get('self') is test:
            in_test = True
            break
        frame = frame.f_back
    # Check hidden exceptions for infrastructure errors. Attribute the reported chain.
    pending = [(exception, True)]
    seen = set()
    while pending:
        exception, reported = pending.pop()
        entry = (id(exception), reported)
        if entry in seen:
            continue
        seen.add(entry)
        frames = []
        site = exception.__traceback__
        while site is not None:
            if supervisor_error(exception, site):
                return False, False
            frames.append(site.tb_frame)
            site = site.tb_next
        # Process.start() can fail while importing the backend, before it gets a PID.
        process_error = isinstance(exception, OSError) and any(
            frame.f_globals is vars(subprocess)
            or (frame.f_globals.get('__name__') == 'multiprocessing.process'
                and frame.f_code.co_qualname == 'BaseProcess.start')
            or frame.f_globals.get('__name__', '').startswith('multiprocessing.popen_')
            or (frame.f_globals.get('__name__') == 'checks.mixed.execution'
                and (frame.f_code.co_name in ('child_process', 'run_process')
                     or frame.f_code.co_qualname.startswith('_Invocation.')))
            for frame in frames)
        if (isinstance(exception, (subprocess.TimeoutExpired, SystemExit, unittest.SkipTest))
                or isinstance(exception, subprocess.CalledProcessError) and exception.returncode < 0
                or process_error):
            return False, False
        if reported:
            product |= bool(target) and any(frame.f_code.co_filename == target for frame in frames)
            in_test |= any(frame.f_code in test_phases for frame in frames)
        cause, context = exception.__cause__, exception.__context__
        if cause is not None:
            pending.append((cause, reported))
        if context is not None:
            pending.append((context, reported and cause is None and not exception.__suppress_context__))
        if isinstance(exception, BaseExceptionGroup):
            pending.extend((member, False) for member in exception.exceptions)
    return product, in_test

class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = set()
        self.detected = set()
        self.blocked = set()
        self.errors_found = []

    def startTest(self, test):
        super().startTest(test)
        self.started.add(test.id())

    def classify(self, test, error):
        name = test.id()
        product, in_test = failure_origin(error[1], test)
        if not (product or target and in_test and name in expected):
            self.errors_found.append(f'{name}: {type(error[1]).__name__}')
            return
        if isinstance(test, unittest.loader._FailedTest):
            self.blocked.update(expected)
            name = selection
        elif isinstance(test, unittest.suite._ErrorHolder):
            phase, _, scope = name.partition(' (')
            if phase in ('setUpClass', 'setUpModule') and scope.endswith(')'):
                self.blocked.update(test_id for test_id in expected if test_id.startswith(scope[:-1] + '.'))
        self.detected.add(name)

    def addError(self, test, error):
        super().addError(test, error)
        self.classify(test, error)

    def addFailure(self, test, error):
        super().addFailure(test, error)
        self.classify(test, error)

    def addSubTest(self, test, subtest, error):
        super().addSubTest(test, subtest, error)
        if error is not None:
            self.classify(test, error)

try:
    suite = load_suite()
except (Exception, SystemExit) as error:
    traceback.print_exc()
    verdict = {'executed': [], 'detected': [], 'errors': []}
    if failure_origin(error)[0]:
        verdict['detected'].append(selection)
    else:
        verdict['errors'].append(f'{selection} discovery: {type(error).__name__}')
else:
    result = unittest.TextTestRunner(resultclass=Result).run(suite)
    skipped = {(test.test_case if isinstance(test, unittest.case._SubTest) else test).id()
               for test, reason in result.skipped}
    executed = result.started - skipped
    if nominal is not None:
        missing = expected - executed - result.blocked
        unexpected = executed - expected
        if missing or unexpected or skipped & expected:
            result.errors_found.append(
                f'test inventory changed (missing={sorted(missing)}, '
                f'unexpected={sorted(unexpected)}, skipped={sorted(skipped & expected)})')
    if not result.wasSuccessful() and not (result.detected or result.errors_found):
        result.errors_found.append('unittest failed without a failing test')
    verdict = {'executed': sorted(executed), 'detected': sorted(result.detected),
               'errors': result.errors_found}
Path(receipt).write_text(json.dumps(verdict))
sys.exit(int(bool(verdict['detected'] or verdict['errors'])))
"""


def _verify(checkout, work, verification, nominal, mutant):
    temporary = work / 'tmp'
    temporary.mkdir()
    receipt = work / 'test-result.json'
    environment = single_thread_env(extra={
        'ZPDK45_JOBS': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'TMPDIR': str(temporary),
        'ZPDK45_TEST_MODE': 'fast',
    })
    for variable in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONPYCACHEPREFIX'):
        environment.pop(variable, None)
    with (work / 'test.log').open('wb') as log:
        try:
            result = run_process(
                [sys.executable, '-B', '-c', _TEST_DRIVER, verification, str(receipt), json.dumps(nominal),
                 str(checkout / mutant.target_file) if mutant else ''],
                cwd=checkout, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=CHECK_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return None, None
    rc = result.returncode
    if rc not in (0, 1):
        return rc, None
    with open_directory(work) as parent:
        try:
            verdict = _load_json(read_file(parent, receipt.name, limit=MAX_REPORT_BYTES))
        except FileNotFoundError:
            return rc, None
    if (not isinstance(verdict, dict) or verdict.keys() != {'executed', 'detected', 'errors'}
            or any(not isinstance(verdict[key], list) or any(type(item) is not str for item in verdict[key])
                   for key in ('executed', 'detected', 'errors'))
            or rc != int(bool(verdict['errors'] or verdict['detected']))):
        raise ValueError('invalid verifier result')
    return rc, verdict


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _run(test_root, snapshot, verification, mutant=None, nominal=None, *, read_only_catalog=False):
    with TemporaryDirectory(prefix='case-', dir=test_root) as directory:
        work = Path(directory)
        checkout = work / 'checkout'
        copy_file = shutil.copy2
        # Only the read-only catalog test can share files. Freeze verifiers may write fixtures.
        if (read_only_catalog and mutant is None and nominal is None
                and os.environ.get('ZPDK45_NO_MUTATION_SHARD') != '1'):
            copy_file = _link_or_copy
        shutil.copytree(snapshot, checkout, copy_function=copy_file)
        if mutant is not None:
            target = checkout / mutant.target_file
            st = os.stat(target)
            changed = patched_source(target.read_bytes().decode('utf-8'), mutant)
            target.write_bytes(changed.encode('utf-8'))
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        rc, verdict = _verify(checkout, work, verification, nominal, mutant)
        label = mutant.mutant_id if mutant is not None else f'{verification} nominal'
        if verdict is None:
            print(f'{label}: verifier timed out or exited without a test result (rc={rc})', file=sys.stderr)
            return 'error', None, rc, None
        executed = verdict['executed']
        if verdict['errors']:
            print(f'{label}: test infrastructure error: {verdict["errors"][0]}', file=sys.stderr)
            return 'error', None, rc, executed
        if (mutant is not None and mutant.expected_failure_class == 'test_failure'
                and rc == 1 and verdict['detected']):
            return 'detected', verdict['detected'], rc, executed
        if rc == 0 and executed and (nominal is None or executed == nominal):
            return 'survived', None, rc, executed
        with (work / 'test.log').open('rb') as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 4000))
            diagnostic = log.read().decode(errors='replace').strip()
        print(f'{label}: verifier did not pass with the expected test inventory (rc={rc})\n'
              f'{diagnostic}', file=sys.stderr)
        return 'error', None, rc, executed


def _run_mutant(test_root, snapshot, mutant, nominal, verification=None):
    started = time.monotonic()
    status, killed_by, rc = 'error', None, None
    try:
        if nominal[0] == 'survived':
            verification = verification or mutant.verification
            first = _run(test_root, snapshot, verification, mutant, nominal[3])
            status, detected, rc, _ = first
            if status == 'detected':
                status = 'error'
                # Confirm that both the failing tests and the executed inventory repeat.
                replay, _, _, _ = _run(test_root, snapshot, verification, nominal=nominal[3])
                if replay != 'survived':
                    print(f'{mutant.mutant_id}: test infrastructure error: unmodified replay failed',
                          file=sys.stderr)
                elif _run(test_root, snapshot, verification, mutant, nominal[3]) != first:
                    print(f'{mutant.mutant_id}: test infrastructure error: mutant failure did not repeat',
                          file=sys.stderr)
                else:
                    status, killed_by = 'killed', detected[0]
    except (OSError, ValueError, SyntaxError) as error:
        print(f'{mutant.mutant_id}: {error}', file=sys.stderr)
    return {'mutant_id': mutant.mutant_id, 'status': status, 'killed_by': killed_by,
            'rc': rc, 'wall_s': round(time.monotonic() - started, 6)}


def _check_nominal(work, snapshot, verifications, pool, *, read_only_catalog=False):
    def check(verification):
        try:
            return _run(work, snapshot, verification, read_only_catalog=read_only_catalog)
        except (OSError, ValueError) as error:
            print(f'{verification}: {error}', file=sys.stderr)
            return 'error', None, None, None

    return dict(zip(verifications, pool.map(check, verifications), strict=True))


def seal(document):
    """Add the SHA-256 of the canonical document before the seal field."""
    return {**document, 'seal_sha256': sha256(canonical(document)).hexdigest()}


def _publish(path, document):
    path = safe_path(path)
    with open_directory(path.parent, create=True) as parent, output_lock(parent):
        trusted_parent(parent)
        try:
            existing = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
                raise ValueError(f'expected a regular output file with one link: {path.name}')
        with TemporaryDirectory(prefix='.matrix-', dir=f'/proc/self/fd/{parent}') as directory:
            stage = Path(directory) / 'report.json'
            write_private_file(stage, canonical(seal(document)))
            trusted_parent(parent)
            if safe_path(path) != path or not os.path.samestat(path.parent.stat(), os.fstat(parent)):
                raise ValueError('matrix output path changed during publication')
            os.replace(f'{stage.parent.name}/{stage.name}', path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)


def freeze(out, *, domain=None, shard=None, jobs=1, verify_with=None):
    mutants = select(domain, shard)
    if type(jobs) is not int or not 1 <= jobs <= job_budget():
        raise ValueError(f'jobs must be between 1 and {job_budget()}')
    out = safe_path(out)
    if out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / 'build'):
        raise ValueError('freeze output inside the checkout must be under build/')
    if verify_with is not None and not re.fullmatch(r'tests(?:\.[A-Za-z_][A-Za-z_0-9]*)+', verify_with):
        raise ValueError('verify-with must name a unittest module, class, or test in tests/')
    verifications = sorted({verify_with or mutant.verification for mutant in mutants})
    temporary = Path(os.environ.get('TMPDIR') or gettempdir()).resolve()
    if temporary.is_relative_to(ROOT) and not temporary.is_relative_to(ROOT / 'build'):
        raise ValueError('TMPDIR must be outside the source tree or under build/')
    with TemporaryDirectory(prefix='mutation-matrix-', dir=temporary) as directory:
        work = Path(directory)
        snapshot = work / 'snapshot'
        source_sha256 = _snapshot(ROOT, snapshot)
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            nominal = _check_nominal(work, snapshot, verifications, pool)

            def evaluate(mutant):
                verification = verify_with or mutant.verification
                return _run_mutant(work, snapshot, mutant, nominal[verification], verification)

            rows = list(pool.map(evaluate, mutants))
    _publish(out, {'schema_version': SCHEMA, 'catalog_sha256': CATALOG_SHA256,
                   'source_sha256': source_sha256, 'domain': domain, 'slice': shard, 'results': rows})
    return rows


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def _finite_float(token):
    number = float(token)
    if not math.isfinite(number):
        raise ValueError(f'nonfinite JSON number {token}')
    return number


def _load_json(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_json,
                          parse_constant=_finite_float, parse_float=_finite_float)
    except RecursionError as error:
        raise ValueError('JSON is nested too deeply') from error


def _read_report(path):
    path = safe_path(path)
    with open_directory(path.parent) as parent:
        raw = read_file(parent, path.name, limit=MAX_REPORT_BYTES)
    document = _load_json(raw)
    fields = {'schema_version', 'catalog_sha256', 'source_sha256', 'domain', 'slice', 'results', 'seal_sha256'}
    if not isinstance(document, dict) or document.keys() != fields:
        raise ValueError('invalid matrix report fields')
    if document['catalog_sha256'] != CATALOG_SHA256:
        raise ValueError('catalog_sha256 does not match the fixed catalog')
    if (type(document['schema_version']) is not int or document['schema_version'] != SCHEMA
            or not isinstance(document['source_sha256'], str) or not SHA256.fullmatch(document['source_sha256'])):
        raise ValueError('invalid matrix report version or source_sha256')
    if canonical(document) != raw:
        raise ValueError('matrix report is not canonical')
    expected_seal = document.pop('seal_sha256')
    if seal(document)['seal_sha256'] != expected_seal:
        raise ValueError('matrix report seal_sha256 mismatch')

    domain, shard = document['domain'], document['slice']
    if (domain is not None and not isinstance(domain, str)
            or shard is not None and (not isinstance(shard, list) or len(shard) != 2)):
        raise ValueError('invalid matrix report selection')
    expected = {mutant.mutant_id for mutant in select(domain, shard)}
    if not isinstance(document['results'], list):
        raise ValueError('matrix results must be an array')
    rows = {}
    for row in document['results']:
        _validate_row(row)
        name = row['mutant_id']
        if name in rows:
            raise ValueError(f'duplicate mutant_id: {name}')
        rows[name] = row
    _inventory(expected, rows)
    return document['source_sha256'], rows


def _validate_row(row):
    fields = {'mutant_id', 'status', 'killed_by', 'rc', 'wall_s'}
    if not isinstance(row, dict) or row.keys() != fields or not isinstance(row['mutant_id'], str):
        raise ValueError('invalid matrix result fields')
    status, killed_by, rc, wall = (row[key] for key in ('status', 'killed_by', 'rc', 'wall_s'))
    if (status not in ('killed', 'survived', 'error') or (rc is not None and type(rc) is not int)
            or type(wall) not in (int, float) or not math.isfinite(wall) or wall < 0):
        raise ValueError(f'invalid matrix verdict for {row["mutant_id"]}')
    if status == 'killed':
        if rc != 1 or not isinstance(killed_by, str) or not killed_by.strip():
            raise ValueError(f'missing kill evidence for {row["mutant_id"]}')
    elif killed_by is not None or (status == 'survived' and rc != 0):
        raise ValueError(f'inconsistent matrix verdict for {row["mutant_id"]}')


def _inventory(expected, rows):
    missing = sorted(expected - rows.keys())
    extra = sorted(rows.keys() - expected)
    if missing or extra:
        raise ValueError(f'mutant inventory mismatch; missing={missing}, extra={extra}')


def _read_side(paths):
    rows = {}
    digests = set()
    for path in paths:
        try:
            digest, shard = _read_report(path)
        except (OSError, ValueError, OverflowError, RecursionError) as error:
            raise ValueError(f'{path}: {error}') from error
        digests.add(digest)
        if overlapping := sorted(shard.keys() & rows.keys()):
            raise ValueError(f'duplicate mutant_id across shards: {", ".join(overlapping)}')
        rows.update(shard)
    if len(digests) != 1:
        raise ValueError('matrix shards must bind to one source_sha256 per side')
    _inventory(CATALOG_BY_ID.keys(), rows)
    return rows


def check_retirement(baseline, candidate):
    old, new = _read_side(baseline), _read_side(candidate)
    regressions = [name for name in CATALOG_BY_ID
                   if old[name]['status'] == 'killed' and new[name]['status'] != 'killed']
    errors = [name for name in CATALOG_BY_ID if 'error' in (old[name]['status'], new[name]['status'])]
    return regressions, errors


def _slice(value):
    match = re.fullmatch(r'([1-9][0-9]*)/([1-9][0-9]*)', value)
    if not match:
        raise argparse.ArgumentTypeError('expected one-based i/n')
    return tuple(map(int, match.groups()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    listing = commands.add_parser('list', help='print catalog descriptors as JSON', allow_abbrev=False)
    freezing = commands.add_parser('freeze', help='run mutants and seal a report', allow_abbrev=False)
    for command in (listing, freezing):
        command.add_argument('--domain', choices=DOMAIN_COUNTS)
        command.add_argument('--slice', type=_slice)
    freezing.add_argument('--out', required=True, type=Path)
    freezing.add_argument('--jobs', default=1, type=int)
    freezing.add_argument('--verify-with', metavar='TEST',
                          help='use a replacement unittest selector for the selected mutants')
    retirement = commands.add_parser('check-retirement', help='compare complete matrices', allow_abbrev=False)
    retirement.add_argument('--baseline', required=True, action='append', type=Path)
    retirement.add_argument('--candidate', required=True, action='append', type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == 'list':
            mutants = select(args.domain, args.slice)
            print(canonical({'catalog_sha256': CATALOG_SHA256, 'mutants': [asdict(m) for m in mutants]}).decode(),
                  end='')
        elif args.command == 'freeze':
            rows = freeze(args.out, domain=args.domain, shard=args.slice, jobs=args.jobs,
                          verify_with=args.verify_with)
            counts = Counter(row['status'] for row in rows)
            print(f'{counts["killed"]} killed, {counts["survived"]} survived, {counts["error"]} errors')
            for row in rows:
                if row['status'] == 'error':
                    print(f'{row["mutant_id"]}: verification error (rc={row["rc"]})', file=sys.stderr)
            return int(bool(counts['error']))
        else:
            regressions, errors = check_retirement(args.baseline, args.candidate)
            print(canonical({'regressions': regressions, 'errors': errors}).decode(), end='')
            return int(bool(regressions or errors))
    except (OSError, ValueError) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
