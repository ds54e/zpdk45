# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Release budget gates, capability registry, receipt rules and unified command."""
import ast
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
import copy
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

from checks import evidence_schema
from tools import code_budget_gate as gate, field_rc, stage0_p1_m1_probes, stage0_spef_p3_probe, strict_io
from tools import zpdk45_cli as cli

ROOT = Path(__file__).resolve().parents[1]
LIMITS = ('# Model limits\n\n## First (LVS)\n\ntext\n\n```text\n## fenced\n```\n<!--\n## hidden\n-->\n'
          '<a name="pinned"></a>\n### Deeper\n\n## Release 2.1 models\n')
# The registry entries each shipped command relies on. A new command must be added here.
COMMAND_CAPABILITIES = {'zpdk45_assume': ('devices.model_assumption_audit',),
    'zpdk45_cosim': ('mixed_signal.cosimulation',), 'zpdk45_drc': ('physical.drc',),
    'zpdk45_f0_die': ('mixed_signal.f0_coupling_experiment',), 'zpdk45_fill': ('physical.metal_fill',),
    'zpdk45_flow': ('digital.rtl_to_layout_flow',), 'zpdk45_lvs': ('physical.lvs', 'physical.routed_lvs'),
    'zpdk45_mc': ('devices.deterministic_monte_carlo_sampling',),
    'zpdk45_pdn_synth': ('physical.supply_network_synthesis',), 'zpdk45_pex': ('physical.parasitic_extraction',),
    'zpdk45_top': ('mixed_signal.top_assembly',),}
# The registry entry for each script that the release notes name. A hand classification:
# a script that a new release names must be added here or to SUPPORT_SCRIPTS.
RELEASE_FLOWS = {
    'analog.noise_and_transient_supply_drop': 'tools/noise_transient_ir.py',
    'analog.vertical_pnp_and_bandgap_reference': 'tools/pnp_bandgap.py',
    'devices.deterministic_monte_carlo_sampling': 'tools/zpdk45_mc.py tools/mc_yield_sensitivity.py',
    'digital.routed_timing': 'tools/m2_rtl_pnr_proof.py',
    'digital.sram_macros': 'tools/sram_reduction_equivalence.py tools/sram_tiled_compiler.py '
                           'tools/sram_tile_invariance.py tools/sram_a2_release.py',
    'digital.standard_cell_liberty': 'tools/multicell_fast_harness.py',
    'digital.standard_cells_and_tech_lef': 'generators/digital/stdcells/euler_v2.py tools/utility_cells.py '
                                           'tools/mirrored_block_closure.py tools/integrated_closure.py',
    'mixed_signal.circuit_benches_45': 'generators/mixed/v45_sar10b.py generators/sram/v45_sram_kib.py '
                                       'checks/mixed/v45_dnwell_sub.py',
    'mixed_signal.cosimulation': 'tools/zpdk45_cosim.py',
    'mixed_signal.dual_domain_converter': 'tools/converter_closure.py',
    'mixed_signal.f0_coupling_experiment': 'checks/mixed/counterfactual_f0.py',
    'mixed_signal.io_signal_pads': 'generators/io/liberty_v16.py tools/io_v16_pex_plan.py '
                                   'tools/banked_io_closure.py checks/io/dual_domain_switching.py',
    'mixed_signal.top_assembly': 'tools/zpdk45_top.py tools/single_die_closure.py '
                                 'examples/mixed/single_die/assemble.py',
    'physical.drc': 'tools/zpdk45_drc.py', 'physical.lvs': 'tools/zpdk45_lvs.py checks/lvs/power_erc.py',
    'physical.metal_fill': 'tools/pex_sparse_schur.py',
    'physical.openrcx_rules': 'tools/openrcx_rules.py tools/openrcx_diagmodel.py',
    'physical.parasitic_extraction': 'tools/analog_pex_ext.py tools/pex_correlation_ladder.py checks/pex/kelvin.py',
    'physical.supply_network_synthesis': 'tools/mirrored_flow_ir_em.py'}
# Named by the release notes, but release handling, shared helpers or qualification records, not flows.
SUPPORT_SCRIPTS = frozenset("""examples/analog/schematic.py tools/clkbuf_handoff.py tools/release_closure.py
tools/artifact_ledger.py checks/models/qualification_matrix.py""".split())
MISSING_EXAMPLE, MISSING_ONLY = (['limit.added-0'], ['Example']), (['limit.added-0'], [])
SCRIPT_NAME = re.compile(r'(?<![\w-])(?:tools|checks|generators|examples|env|models)/[\w./-]+?\.py\b')

def release_coverage_gaps(notes, entries):
    """Return the released scripts and flow entries that the registry does not account for."""
    named = set(SCRIPT_NAME.findall(notes))
    mapped = {script for scripts in RELEASE_FLOWS.values() for script in scripts.split()}
    return sorted((named ^ (mapped | SUPPORT_SCRIPTS)) | (set(RELEASE_FLOWS) - set(entries)))

def registry():
    limits = {f'limit.{anchor}': dict(doc_path='docs/limits.md', anchor=anchor, heading=heading)
              for anchor, heading in (('first-lvs', 'First (LVS)'), ('release-21-models', 'Release 2.1 models'))}
    entry = dict(status='installed', consumer_gate='ngspice simulation', limit_ids=['limit.first-lvs'])
    return dict(schema_version=1, kit_release='5.0', verdict_enum=list(evidence_schema.VERDICTS),
                capabilities=dict(devices=dict(core=entry)), limits=limits)

def receipt(**changes):
    record = dict(schema_version=1, case_id='case-1', domain='devices', verdict='PASS', summary='Within limits',
        metrics=dict(gain=2.5, offset=dict(lower=-1, upper=1)), limit_ids=['limit.first-lvs'], levers=[],
        indistinguishable_candidates=[], next_best_probe=None, consumer_gate='ngspice simulation',
        negative_controls=[dict(control_id='open', expected='fail', observed='fail', passed=True)])
    record.update(changes)
    return record

def inconclusive(**changes):
    probe = dict(probe_id='p1', measurement='gate sweep', discriminates=['model', 'bench'])
    return receipt(**dict(dict(verdict='INCONCLUSIVE', levers=['sweep the gate'],
                               indistinguishable_candidates=['model', 'bench'], next_best_probe=probe), **changes))

class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

class GateTests(Scratch):
    def setUp(self):
        super().setUp()
        self.registry = registry()
        self.write('docs/limits.md', LIMITS)
        self.write('models/capabilities.json', json.dumps(self.registry))
        self.write('generators/main.py', '\n' * 100)

    def bundle_fifo(self):
        pipe = self.root / 'examples/repro_bundles/pipe.json'
        pipe.parent.mkdir(parents=True)
        os.mkfifo(pipe)
        return pipe

    def report(self, status):
        report = gate.budget_report(self.root)
        self.assertEqual(report['status']['v50'], status, report['v50_checks'])
        return report['v50_checks']

    def write_line_counts(self, prod, verif):
        for name, count in (('generators/main.py', prod), ('tests/contract.py', verif)):
            self.write(name, '\n' * count)

    def counted(self, status, prod, verif):
        """Require that the line counts alone decide the release 5.0 result."""
        checks = self.report(status)
        self.assertEqual(gate.budget_report(self.root)['stage_counts']['v50'], dict(prod_loc=prod, verif_loc=verif))
        self.assertLessEqual(checks.pop('tools_py_count'), 60)
        checks.pop('case_json_loc')
        self.assertEqual([name for name, found in checks.items() if found], [])

    def test_live_repository_passes(self):
        result = subprocess.run([sys.executable, '-B', 'tools/code_budget_gate.py', '--enforce', '--stage', 'v60'],
                                cwd=ROOT, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['status']['v60'], 'pass')
        checks = report['v60_checks']
        self.assertLessEqual(checks.pop('v60_tools_py_count'), 60)
        self.assertEqual(checks, dict.fromkeys(('new_prod_verif_imports', 'new_module_shims',
                                               'oversized_unfrozen_verif_data', 'oversized_py_files'), []))

    def test_line_ceilings_and_ratio_are_inclusive(self):
        self.counted('pass', 100, 0)
        self.write('generators/main.py', '\n' * 124_500)
        self.counted('pass', 124_500, 0)
        self.write('generators/main.py', '\n' * 124_501)
        self.counted('fail', 124_501, 0)
        self.write_line_counts(110_000, 155_500)
        self.counted('pass', 110_000, 155_500)
        self.write('tests/contract.py', '\n' * 155_501)
        self.counted('fail', 110_000, 155_501)
        self.assertEqual(gate.budget_report(self.root)['status']['v40'], 'pass')
        self.write_line_counts(100, 150)
        self.counted('pass', 100, 150)
        self.write('tests/contract.py', '\n' * 151)
        self.counted('fail', 100, 151)

    def test_release_55_line_ceilings_and_ratio_are_inclusive(self):
        # 120,000 product lines leave the ratio slack at the verification ceilings, so only a ceiling decides.
        for prod, verif, v50, v55 in ((0, 0, 'fail', 'fail'), (124_501, 0, 'fail', 'pass'),
            (128_000, 0, 'fail', 'pass'), (128_001, 0, 'fail', 'fail'), (120_000, 155_501, 'fail', 'pass'),
            (120_000, 165_000, 'fail', 'pass'), (120_000, 165_001, 'fail', 'fail'), (100, 150, 'pass', 'pass'),
            (100, 151, 'fail', 'fail')):
            with self.subTest(prod=prod, verif=verif):
                self.write_line_counts(prod, verif)
                report = gate.budget_report(self.root, 'v55')
                self.assertEqual((report['prod_loc'], report['verif_loc']), (prod, verif))
                self.assertEqual((report['status']['v50'], report['status']['v55']), (v50, v55))

    def enforce(self, stage, *options):
        output = io.TextIOWrapper(io.BytesIO())
        argv = ['--enforce', '--stage', stage] if stage else ['--report']
        with patch.object(gate, 'ROOT', self.root), patch.object(sys, 'stdout', output):
            code = gate.main([*argv, *options])
        return code, json.loads(output.buffer.getvalue())

    def release_55_exit(self):
        code, report = self.enforce('v55')
        return code, report['status']['v55'], report['status']['v60']

    def test_release_55_keeps_the_release_50_refusals(self):
        for number in range(60):
            self.write(f'tools/helper{number}.py', '')
        self.assertEqual(self.release_55_exit(), (0, 'pass', 'pass'))
        for name, text in (('tools/helper60.py', ''), ('models/fit/v55_extra.py', ''),
            ('models/bad.py', 'import tools.stage0_x\n'), ('docs/limits.md', LIMITS + '\n## Unmapped\n')):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes() if path.exists() else None
                self.write(name, text)
                self.assertEqual(self.release_55_exit(), (1, 'fail', 'fail'))
                path.unlink() if before is None else path.write_bytes(before)
                self.assertEqual(self.release_55_exit(), (0, 'pass', 'pass'))
        pipe = self.root / 'examples/repro_bundles/pipe.json'
        pipe.parent.mkdir(parents=True)
        os.mkfifo(pipe)
        self.assertEqual(self.release_55_exit(), (1, 'fail', 'fail'))

    def test_tool_helpers_starting_with_v_are_product_code_in_release_50(self):
        self.write('generators/main.py', '\n' * 124_000)
        for name in ('tools/value_helper.py', 'tools/validate.py'):
            with self.subTest(name=name):
                path = self.write(name, '\n' * 500)
                self.counted('pass', 124_500, 0)
                self.write(name, '\n' * 501)
                self.counted('fail', 124_501, 0)
                report = gate.budget_report(self.root)
                self.assertEqual(report['stage_counts']['v40'], dict(prod_loc=124_000, verif_loc=0))
                self.assertEqual((report['prod_loc'], report['unpromoted_v_tools']),
                                 (124_000, dict(count=1, loc=501)))
                self.assertEqual((report['status']['stage0'], report['status']['v40']), ('pass', 'pass'))
                path.unlink()

    def test_version_prefixed_files_are_frozen(self):
        counts = Counter(name.split('/')[0] for name in gate.VERSIONED_BASELINE)
        self.assertEqual(counts, dict(generators=3, models=8, checks=11, tests=30))
        self.assertTrue(all(map(gate.VERSIONED_NAME.search, gate.VERSIONED_BASELINE)))
        self.write('generators/mixed/v45_sar10b.py', '')
        self.write('tests/test_v45_sar10b.py', '')
        self.report('pass')
        for name in ('models/fit/v50_extra.py', 'tests/test_v50_extra.py', 'tools/v50_extra.py',
                     'checks/v50_pack/inner.py'):
            with self.subTest(name=name):
                path = self.write(name, '')
                self.assertEqual(self.report('fail')['new_version_prefixed_files'], [name])
                path.unlink()
                self.report('pass')

    def test_sixty_first_tool_is_refused(self):
        for number in range(60):
            self.write(f'tools/helper{number}.py', '')
        self.write('tools/nested/helper.py', '')
        self.assertEqual(self.report('pass')['tools_py_count'], 60)
        self.write('tools/helper60.py', '')
        self.assertEqual(self.report('fail')['tools_py_count'], 61)

    def test_product_code_cannot_import_stage0_modules(self):
        self.write('tools/stage0_a.py', 'from tools import stage0_b\n')
        self.write('tests/probe.py', 'from tools import stage0_b\n')
        self.write('tools/code_budget_gate.py', 'stage0_ok = True\n')
        self.write('tools/clean.py', 'from tools import strict_io\nfrom tools.code_budget_gate import stage0_ok\n'
                                     'from .code_budget_gate import stage0_ok\n')
        self.report('pass')
        for statement in ('import tools.stage0_other', 'import stage0_x as helper', 'from tools import stage0_x',
            'from tools.stage0_x import Spice', 'from stage0_x import Spice', 'from . import stage0_x',
            'from .stage0_x import Spice', 'from tools.nested import stage0_local',
            'from .nested import stage0_local', 'from ..nested.deeper import stage0_local',
            'from ......... import stage0_local', 'def late():\n    import tools.stage0_x',
            "import_module('tools.stage0_x')", "__import__('tools.stage0_x')", 'def broken(:'):
            for folder in ('models', 'generators', 'tools'):
                with self.subTest(statement=statement, folder=folder):
                    path = self.write(f'{folder}/bad.py', statement + '\n')
                    found = self.report('fail')['stage0_product_imports']
                    self.assertEqual(len(found), 1, found)
                    self.assertTrue(found[0].startswith(f'{folder}/bad.py'))
                    self.assertIn('cannot parse' if 'broken' in statement else 'stage0_', found[0])
                    path.unlink()
        # A package wins over a module of the same name, so its names can be modules.
        self.write('tools/nested.py', '')
        self.write('models/bad.py', 'from tools.nested import stage0_local\n')
        self.report('pass')
        self.write('tools/nested/__init__.py', '')
        self.assertEqual(self.report('fail')['stage0_product_imports'],
                         ['models/bad.py:1: tools.nested.stage0_local'])

    def test_a_file_named_only_by_its_suffix_counts_in_release_50(self):
        def git(*arguments):
            subprocess.run(['git', *arguments], cwd=self.root, check=True)
        for number in range(60):
            self.write(f'tools/helper{number}.py', '')
        git('init', '-q')
        git('add', '-f', '--', 'docs', 'models', 'generators', 'tools')
        self.assertEqual(self.report('pass')['tools_py_count'], 60)
        self.write('tools/.py', '\n' * 3)
        git('add', '-f', '--', 'tools/.py')
        self.assertEqual(self.report('fail')['tools_py_count'], 61)
        git('rm', '-q', '-f', '--', 'tools/helper0.py')
        self.counted('pass', 103, 0)
        self.write('tools/.py', 'import tools.stage0_x\n')
        self.assertEqual(self.report('fail')['stage0_product_imports'], ['tools/.py:1: tools.stage0_x'])
        for name in ('tools/.py', 'generators/.py', 'checks/.py', 'tests/.json', 'examples/repro_bundles/.json'):
            self.write(name, '\n' * 4)
        git('add', '-f', '--', 'tools', 'generators', 'checks', 'tests', 'examples')
        report = gate.budget_report(self.root)
        self.assertEqual(report['stage_counts'], dict(
            stage0=dict(prod_loc=100, verif_loc=0), v40=dict(prod_loc=100, verif_loc=0),
            v50=dict(prod_loc=108, verif_loc=12), v55=dict(prod_loc=108, verif_loc=12)))
        self.assertEqual((report['status']['stage0'], report['status']['v40']), ('pass', 'pass'))
        # A bare-suffix file that is no longer a regular file stops only release 5.0.
        for name in ('tools/.py', 'tests/.json'):
            with self.subTest(fifo=name):
                path = self.root / name
                path.unlink()
                os.mkfifo(path)
                try:
                    report = gate.budget_report(self.root)
                    self.assertEqual((report['status']['stage0'], report['status']['v40']), ('pass', 'pass'))
                    self.assertEqual(report['status']['v50'], 'fail')
                    self.assertEqual(report['v50_checks']['unreadable_case_json'], [f'{name}: ValueError'])
                finally:
                    path.unlink()
                    self.write(name, '\n' * 4)

    def test_top_level_totals_describe_the_selected_stage(self):
        self.write('tools/validate.py', '\n' * 100)
        self.write('tests/contract.py', '\n')
        self.write('checks/contract.py', '\n')
        self.write('examples/repro_bundles/case.json', '\n' * 198)
        stage_counts = (dict.fromkeys(('stage0', 'v40'), dict(prod_loc=100, verif_loc=2))
                        | dict.fromkeys(('v50', 'v55', 'v60'), dict(prod_loc=200, verif_loc=200)))
        for stage, totals in (('stage0', (100, 2, 0.02)), ('v40', (100, 2, 0.02)), ('v50', (200, 200, 1.0)),
                              ('v55', (200, 200, 1.0)), ('v60', (200, 200, 1.0)), (None, (100, 2, 0.02))):
            with self.subTest(stage=stage):
                code, report = self.enforce(stage)
                self.assertEqual(code, 0)
                self.assertEqual((report['prod_loc'], report['verif_loc'], report['ratio']), totals)
                self.assertEqual(report['stage_counts'], stage_counts)
                self.assertEqual(report['status'], dict.fromkeys(stage_counts, 'pass'))
                self.assertLessEqual({'verif_loc', 'prod_loc', 'ratio', 'unpromoted_v_tools', 'per_dir_loc',
                                      'status'}, set(report))

    def test_release_60_telemetry_and_product_limit(self):
        for number in range(111):
            self.write(f'tests/cases{number}.py', '\n' * 1500)
        code, report = self.enforce('v60')
        self.assertEqual((code, report['verif_loc'], report['ratio']), (0, 166_500, 1665.0))
        self.assertEqual(self.release_55_exit(), (1, 'fail', 'pass'))
        for number in range(90):
            self.write(f'generators/part{number}.py', '\n' * 1500)
        for lines, expected in ((1000, 0), (1001, 1)):
            self.write('generators/main.py', '\n' * lines)
            code, report = self.enforce('v60')
            self.assertEqual((code, report['prod_loc']), (expected, 135_000 + lines))

    def test_release_60_counts_nested_tools(self):
        for number in range(59):
            self.write(f'tools/helper{number}.py', '')
        for count in (60, 61):
            self.write(f'tools/sub/deeper/helper{count}.py', '')
            code, report = self.enforce('v60')
            self.assertEqual((code, report['v60_checks']['v60_tools_py_count']), (count - 60, count))
            self.assertEqual((report['status']['v55'], report['v50_checks']['tools_py_count']), ('pass', 59))

    def test_release_60_structural_boundaries(self):
        self.write('checks/__init__.py', '')
        self.write('checks/common.py', '')
        self.write('checks/mixed/__init__.py', '')
        cases = {
            'new_prod_verif_imports': (
                ('generators/analog/boot_mos.py', 'from checks.common import helper', None),
                ('generators/new.py', 'from checks.common import helper', ': checks.common'),
                ('models/new.py', 'import tests.contract', ': tests.contract'),
                ('tools/stage0_new.py', 'run_module("checks.new")', ': checks.new'),
                ('tools/stage0_new.py', 'def broken(:', ': cannot parse'),
                ('generators/klayout/set_version.py', 'from checks import run_all', None),
                ('generators/klayout/set_version.py', 'from checks import brand_new', ': checks.brand_new'),
                ('generators/klayout/set_version.py', 'from checks import *', ': checks'),
                ('models/fit/limits.py', 'from checks.mixed import new_mod', ': checks.mixed.new_mod'),
                ('models/fit/limits.py', 'from checks.missing import new_mod', ': checks.missing.new_mod'),
                ('tools/probe.py', 'import_module("...common", "checks")', ': checks'),
                ('tools/probe.py', 'run_module(mod_name="tests.contract")', ': tests.contract'),
                ('tools/probe.py', '__import__(name="checks.common")', ': checks.common'),
                *(('tools/probe.py', call, ': checks.common') for call in ('import_module(name="checks.common")',
                    'import importlib\nimportlib.import_module(".common", "checks")',
                    'import_module(".common", package="checks")', 'import_module("..common", "checks.sub")')),
            ),
            'new_module_shims': (
                ('checks/evidence_schema.py', 'sys.modules[__name__] = mod', None),
                ('tests/new.py', 'sys.modules[__name__] = mod', ''),
                ('examples/new.py', 'system.modules[__name__] |= mod', ''),
                ('checks/new.py', 'sys.modules.setdefault(__name__, mod)', ''),
                ('env/new.py', 'sys.modules.update({__name__: mod})', ''),
                ('tests/new.py', 'def broken(:', ': cannot parse'),
                ('tools/typed.py', 'import sys\nregistry: dict = sys.modules\nregistry[name] = mod', ''),
                ('tools/typed.py', 'registry: dict\nregistry[name] = mod', None),
                *(('tools/probe.py', read, None) for read in (
                    'sys.modules.get("checks.x")', 'sys.modules.keys()', 'sys.modules["checks.x"]',
                    'sys.modules.pop("checks.x", None)', 'patch.dict(sys.modules, {"checks.x": mod})',
                    'from sys import modules as m; m.pop(name, None); value = m[name]',
                    'from sys import modules as m; private = {}; private["gain"] = m.get(name)',
                    'from sys import modules as m; private = m.copy(); private[name] = mod',
                    'def read(name):\n    from sys import modules as cache\n    return cache.get(name)\n'
                    'def write():\n    private = {}; private["gain"] = 1')),
                *(('tools/probe.py', write, '') for write in (
                    'from sys import modules; modules[__name__] = mod',
                    'from sys import modules as m; m["checks.x"] = mod',
                    'm = sys.modules; m[name] = mod',
                    'import sys as s; m = s.modules; alias = m; alias[name, 1:2] = mod',
                    'import sys as s; s2 = s; m = getattr(s2, "modules"); m2 = m; m2[name] = mod',
                    'm2[name] = mod; m2 = m; m = getattr(s2, "modules"); s2 = s; import sys as s',
                    'm = sys.modules; m = {}; m[name] = mod',
                    'from sys import modules as m; m |= replacements',
                    'sys.modules["checks.x"] = mod', 'sys.modules[name] = mod',
                    'sys.modules.__setitem__("checks.x", mod)', 'sys.modules.update(x=mod)',
                    'm = sys.modules; m.setdefault(name, mod)',
                    'm = sys.modules; del m[name]', 'm = sys.modules; m.clear()',
                    'sys.modules[__name__].__class__ = cls',
                    'm = sys.modules; setattr(m[name], "__class__", cls)',
                    'import sys as s; s2 = s; setattr(s2, "modules", replacements)',
                    'sys.modules = replacements', 'm = sys.modules; setattr(m, "attr", mod)',
                    'from sys import modules as m\nasync def write():\n    m[name] = mod',
                    'def bind():\n    global m\n    from sys import modules as m\nbind()\nm[name] = mod')),
            ),
            'oversized_unfrozen_verif_data': (
                ('tests/data.json', '{}\n' + '\n' * 299, None),
                ('tests/data.json', '{}\n' + '\n' * 300, ' (301L, 303B)'),
                ('checks/data.toml', '#' * 16_384, None),
                ('checks/data.toml', '#' * 16_385, ' (1L, 16385B)'),
            ),
            'oversized_py_files': tuple((name, '\n' * (limit + delta), f' ({limit + 1} > {limit})' if delta else None)
                                        for name, limit in (('tests/new.py', 1500), ('checks/guide/check.py', 1605))
                                        for delta in (0, 1)),
        }
        for check, rows in cases.items():
            for name, data, suffix in rows:
                with self.subTest(check=check, path=name, violation=suffix):
                    path = self.write(name, data)
                    code, report = self.enforce('v60')
                    self.assertEqual(code, int(suffix is not None), report)
                    self.assertEqual(report['v60_checks'][check], [] if suffix is None else [name + suffix])
                    path.unlink()

    def test_release_60_helper_exemptions_are_per_operation(self):
        for module in ('checks/common.py', 'checks/digital/routed_spef/check.py',
                       'checks/digital/routed_spef/reader.py', 'tests/run_tests.py'):
            self.write(module, '')
        for name, duplicate in (
                ('tools/adversarial_probe.py', 'sys.modules[module] = loaded'),
                ('tools/stage0_spef_p3_probe.py', 'sys.modules[__name__].__class__ = _Reexports')):
            source = (ROOT / name).read_text(encoding='utf-8')
            for added in ('', 'sys.modules["brand_new"] = mod', duplicate):
                with self.subTest(path=name, added=added):
                    self.write(name, source + '\n' + added + '\n')
                    code, report = self.enforce('v60')
                    self.assertEqual(code, int(bool(added)), report)
                    self.assertEqual(report['v60_checks']['new_module_shims'], [name] if added else [])
            (self.root / name).unlink()

    def test_release_60_unreadable_verification_python_fails_closed(self):
        path = self.write('tests/broken.py', '')
        path.unlink()
        os.mkfifo(path)
        code, report = self.enforce('v60')
        self.assertEqual(code, 1)
        self.assertEqual(report['v60_checks']['new_module_shims'], ['tests/broken.py: cannot parse'])

    def test_release_60_exceptions_use_an_exported_commit(self):
        def git(*args, data=None):
            return subprocess.check_output(['git', *args], cwd=self.root, input=data).decode().strip()

        def base_ref():
            git('add', '-f', '--', 'docs', 'models', 'generators')
            tree = git('write-tree')
            # A standalone fixture object needs no user identity or branch.
            identity = 'Test <test> 1 +0000'
            commit = f'tree {tree}\nauthor {identity}\ncommitter {identity}\n\nBudget base\n'
            return git('hash-object', '-w', '-t', 'commit', '--stdin', data=commit.encode())

        for number in range(90):
            self.write(f'generators/part{number}.py', '\n' * 1500)
        git('init', '-q')
        self.write('generators/main.py', '\n' * 1100)
        ref = base_ref()
        options = ('--base-ref', ref)
        for lines, flags, expected, exception in (
                (1050, (), 1, None), (1050, options, 0, 'net_reduction'),
                (1000, options, 0, None), (1100, options, 1, None),
                (1100, (*options, '--bugfix'), 0, 'bugfix_le_50'),
                (1150, (*options, '--bugfix'), 0, 'bugfix_le_50'),
                (1151, (*options, '--bugfix'), 1, None)):
            with self.subTest(lines=lines, flags=flags):
                self.write('generators/main.py', '\n' * lines)
                code, report = self.enforce('v60', *flags)
                self.assertEqual((code, report['prod_loc']), (expected, 135_000 + lines))
                if flags:
                    self.assertEqual(report['v60_base_comparison'],
                                     dict(base_prod_loc=136_100, delta_prod_loc=lines - 1100, exception=exception))
                else:
                    self.assertNotIn('v60_base_comparison', report)

        self.write('generators/main.py', 'sys.modules[name] = mod\n' + '\n' * 1049)
        code, report = self.enforce('v60', *options)
        self.assertEqual(code, 1)
        self.assertEqual(report['v60_checks']['new_module_shims'], ['generators/main.py'])

        (self.root / 'generators/link').symlink_to('main.py')
        linked_ref = base_ref()
        for stage, flags, error in (
                ('v60', ('--bugfix',), '--bugfix requires'), ('v55', ('--bugfix',), '--bugfix requires'),
                ('v55', (*options, '--bugfix'), '--base-ref requires'), (None, options, '--base-ref requires'),
                ('v60', ('--base-ref', 'missing-base'), 'cannot export --base-ref'),
                ('v60', ('--base-ref', ''), 'cannot export --base-ref'),
                ('v60', ('--base-ref', '-evil'), 'expected one argument'),
                ('v60', ('--base-ref=-evil',), 'cannot export --base-ref'),
                ('v60', ('--base-ref', linked_ref), 'unsupported archive member')):
            with self.subTest(stage=stage, flags=flags), redirect_stderr(io.StringIO()) as stderr:
                # Git's stderr is separate from argparse's diagnostic.
                with self.assertRaises(SystemExit) as caught:
                    self.enforce(stage, *flags)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(error, stderr.getvalue())

    def test_release_60_rejects_unsafe_git_archive_entries(self):
        destination = self.root / 'base'
        destination.mkdir()
        for name, kind in (
                ('/absolute', tarfile.REGTYPE), ('part/../../outside', tarfile.REGTYPE),
                ('.git/config', tarfile.REGTYPE), ('hardlink', tarfile.LNKTYPE),
                ('symlink', tarfile.SYMTYPE), ('device', tarfile.CHRTYPE)):
            with self.subTest(name=name):
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = 'target'
                payload = io.BytesIO()
                with tarfile.open(fileobj=payload, mode='w') as stream:
                    stream.addfile(member)
                payload.seek(0)
                with (patch.object(gate.subprocess, 'check_output', return_value=b'fixture'),
                      patch.object(gate.subprocess, 'Popen') as process):
                    process.return_value.__enter__.return_value.stdout = payload
                    with self.assertRaisesRegex(ValueError, 'unsafe archive path|unsupported archive member'):
                        gate._export_git_ref(self.root, 'fixture', destination)
                self.assertEqual(list(destination.iterdir()), [])

    def limit_page(self, added, *entries, expect=None):
        """Add text to the limits page and one registry entry for each (anchor, heading). Optionally judge it."""
        value = copy.deepcopy(self.registry)
        for number, (anchor, heading) in enumerate(entries):
            value['limits'][f'limit.added-{number}'] = dict(doc_path='docs/limits.md', anchor=anchor,
                                                            heading=heading)
        self.write('models/capabilities.json', json.dumps(value))
        self.write('docs/limits.md', LIMITS + added)
        return self.report(expect) if expect else None

    def pass_each(self, pages, *entries, wrap='{}'):
        for page in pages:
            with self.subTest(page=page):
                self.limit_page(wrap.format(page), *entries, expect='pass')

    def unmapped(self, added, *entries):
        return self.limit_page(added, *entries, expect='fail')['unmapped_limit_sections']

    def gaps(self, added, anchor='phantom', heading='Example'):
        """Return the missing ids and unmapped sections for an entry that names the anchor and heading."""
        checks = self.limit_page(added, (anchor, heading), expect='fail')
        return checks['missing_limit_ids'], checks['unmapped_limit_sections']

    def ambiguous(self, added, anchor, *entries):
        errors = self.limit_page(added, *entries, expect='fail')['registry_errors']
        self.assertEqual(errors, [f"docs/limits.md: ambiguous anchor '{anchor}'"])

    def anchors_follow(self, rows, heading=True):
        """Each row names the page, the anchor that renders from it and a wrong anchor that must be refused."""
        for text, anchor, wrong in rows:
            with self.subTest(text=text):
                page = f'## {text}\n' if heading else text
                title = gate.limit_sections(page)[0][1]
                self.limit_page(f'\n{page}', (anchor, title), expect='pass')
                checks = self.limit_page(f'\n{page}', (wrong, title), expect='fail')
                self.assertEqual(checks['missing_limit_ids'], ['limit.added-0'])

    def test_anchors_come_from_parsed_tag_attributes(self):
        for tag in ("""<a title='id="phantom"'></a>""", """<a title='name="phantom"'></a>""",
                    """<a title="x id='phantom'"></a>""", '<a data-id="phantom"></a>',
                    '<span name="phantom"></span>', '<!-- <a id="phantom"></a> -->'):
            with self.subTest(tag=tag):
                self.assertEqual(self.gaps(f'\n{tag}\n## Example\n'), MISSING_EXAMPLE)
        self.pass_each(('<a title="a > b" id="phantom"></a>', "<a name='phantom'></a>", '<A ID=phantom></A>',
                        '<a id="phantom" name="phantom"></a>', '<a\n  id="phantom"></a>'),
                       ('phantom', 'Example'), wrap='\n{}\n## Example\n')

    def test_comment_markers_that_open_no_comment_hide_no_heading(self):
        for prose in ('Write `<!--` to open a comment.', 'Write ``a ` <!--`` to open a comment.',
                      'Write `<!--` and later `-->`.', 'An unfinished <!-- marker.', r'An escaped \<!-- marker.',
                      'A <span title="<!--">tag</span>.', '    <!--', '```not a `fence', '- item `<!--`'):
            with self.subTest(prose=prose):
                self.assertEqual(self.unmapped(f'\n{prose}\n\n## New limit\n\ntext -->\n'), ['New limit'])
        self.pass_each(('<!--\n## New limit\n-->', '  <!-- `\n## New limit\n` -->', '~~~\n## New limit\n~~~',
                        '<!--\n## New limit'), wrap='\n{}\n')

    def test_heading_anchors_ignore_inline_html(self):
        self.anchors_follow((('Minimum V<sub>DD</sub>', 'minimum-vdd', 'minimum-vsubddsub'),
                ('The `<sub>` tag', 'the-sub-tag', 'the--tag'), ('Gain <!-- note --> floor', 'gain--floor',
                    'gain-note-floor'), ('See [the `a[0]` net](x.md)', 'see-the-a0-net', 'see-the-a0-netxmd')))

    def test_indented_code_defines_no_anchor_and_hides_no_heading(self):
        # Four columns of spaces, tabs or both make a code block after a blank line.
        for indent in ('    ', '\t', ' \t', '  \t', '   \t', '\t\t', '    \t'):
            with self.subTest(indent=indent):
                self.assertEqual(self.gaps(f'\n{indent}<a id="phantom"></a>\n\n## Example\n'), MISSING_EXAMPLE)
                # Code does not open a comment either.
                self.assertEqual(self.unmapped(f'\n{indent}<!--\n\n## Example\n'), ['Example'])
        # Controls: three columns are not code, a code block ends and the anchor then counts.
        self.pass_each(('\n   <a id="phantom"></a>\n\n## Example\n', '\n <a id="phantom"></a>\n## Example\n',
                        '\n\tcode\n\n<a id="phantom"></a>\n## Example\n',
                        '\n\tcode\n    more code\n\n<a id="phantom"></a>\n## Example\n'), ('phantom', 'Example'))
        # An anchor in code does not make the real anchor of the same name ambiguous.
        self.pass_each(('    ', '\t', ' \t'), ('dup', 'B'), wrap='\n{0}<a id="dup"></a>\n\n<a id="dup"></a>\n## B\n')
        # A line that continues a paragraph is no code, and the page of the live repository still passes.
        self.assertEqual(self.unmapped('\ntext\n\t<a id="phantom"></a>\n\n## Example\n'), ['Example'])

    def test_raw_html_blocks_hide_fences_and_headings(self):
        for start, end in (('pre', 'pre'), ('PRE', 'pre'), ('script', 'script'), ('style', 'STYLE'),
                           ('textarea', 'textarea'), ('pre class="x"', 'pre')):
            with self.subTest(block=start):
                # The fence opens nothing, so the heading after the block is rendered.
                page = f'\n<{start}>\n```\n</{end}>\n\n## New limit\n'
                self.assertEqual(self.unmapped(page), ['New limit'])
                self.limit_page(page, ('new-limit', 'New limit'), expect='pass')
                # The heading inside the block is text, and no section has its anchor.
                self.assertEqual(self.gaps(f'\n<{start}>\n## Phantom\n</{end}>\n', 'phantom', 'Phantom'), MISSING_ONLY)
        # Controls: the same heading outside a block, one after an indented tag and one after a closed block.
        self.pass_each(('\n## Phantom\n', '\n    <pre>\n\n## Phantom\n', '\n<pre>\n</pre>\n## Phantom\n',
                        '\n<style>a</style>\n## Phantom\n', '\ntext\n<pre>\n</pre>\n## Phantom\n'),
                       ('phantom', 'Phantom'))
        # A fence after a closed block still hides what it holds, and an unclosed block hides the rest.
        self.pass_each(('<pre>\n</pre>\n```\n## New limit\n```', '<pre>x</pre>\n~~~\n## New limit\n~~~',
                        '<pre>\n## New limit\n', '<script>\n## New limit\n</script>'), wrap='\n{}\n')

    def test_a_heading_is_judged_before_its_comments_are_stripped(self):
        for text in ('##<!--comment-->text', '#<!--comment-->text', '#hashtag <!-- c -->',
                     'text\n##<!--comment-->text\n\n- list'):
            with self.subTest(text=text):
                self.assertEqual([section[1] for section in gate.limit_sections(text)], [])
                self.limit_page(f'\n{text}\n', expect='pass')
        self.assertEqual(self.unmapped('\n##<!--comment-->text\n\n## New limit\n'), ['New limit'])
        for text, title in (('## <!--comment-->text', 'text'), ('##\t<!-- c -->x <!-- d --> y', 'x' + ' ' * 12 + 'y'),
                            ('##', ''), ('## ', '')):
            with self.subTest(text=text):
                self.assertEqual([section[1] for section in gate.limit_sections(text)], [title])
        self.assertEqual(self.unmapped('\n##\n'), [''])

    def test_heading_anchors_come_from_the_rendered_text(self):
        self.anchors_follow((
                ('Minimum _voltage_', 'minimum-voltage', 'minimum-_voltage_'),
                ('Minimum V&#68;D', 'minimum-vdd', 'minimum-v68d'),
                ('Minimum V&#x44;D', 'minimum-vdd', 'minimum-vx44d'),
                ('Resistance &amp; capacitance', 'resistance--capacitance', 'resistance-amp-capacitance'),
                ('A **strong** and __bold__ *word*', 'a-strong-and-bold-word', 'a-strong-and-bold-word-'),
                ('Read snake_case_name and 2 * 3 * 4', 'read-snake_case_name-and-2--3--4', 'read-snakecasename-and-2-3-4'),
                ('The `_x_` and `&#68;` codes', 'the-_x_-and-68-codes', 'the-x-and-d-codes'),
                ('Use `V&amp;D` and \\*stars\\*', 'use-vampd-and-stars', 'use-vd-and-stars'),
                ('Unknown &nosuchname; and &amp text', 'unknown-nosuchname-and-amp-text', 'unknown-and-and-text'),
                # Only a complete, known reference is decoded, never the legacy prefix of a longer name.
                ('Minimum &notit; voltage', 'minimum-notit-voltage', 'minimum-it-voltage'),
                ('Minimum &notin; voltage', 'minimum--voltage', 'minimum-notin-voltage'),
                ('Minimum &#0; &#xD800; voltage', 'minimum---voltage', 'minimum-0-voltage'),
                # Parentheses in the destination of a link nest.
                ('[Minimum voltage](limits_(DC).md)', 'minimum-voltage', 'minimum-voltagemd'),
                ('[Minimum](a_(b)_(c) "t") voltage', 'minimum-voltage', 'minimum-voltage-voltage'),
                ('[Minimum voltage](<limits (DC).md>)', 'minimum-voltage', 'minimum-voltagedcmd'),
                ('[Minimum voltage](limits_(DC.md)', 'minimum-voltagelimits_dcmd', 'minimum-voltage')))

    def test_reference_links_render_as_their_text_when_defined(self):
        self.anchors_follow((
                ('## Minimum [voltage][spec]\n\n[spec]: /spec\n', 'minimum-voltage', 'minimum-voltagespec'),
                ('[spec]: /spec "Title"\n\n## Minimum [voltage][spec]\n', 'minimum-voltage', 'minimum-voltagespec'),
                ('## Minimum [voltage][SPEC]\n\n[ spec ]: <a b>\n', 'minimum-voltage', 'minimum-voltagespec'),
                ('## Minimum [voltage][]\n\n[Voltage]: /v\n', 'minimum-voltage', 'minimum-voltage-'),
                ('## Minimum [voltage]\n\n[voltage]: /v\n', 'minimum-voltage', 'minimum-voltage-'),
                # Nothing defines the label, so the label stays in the anchor as written.
                ('## Minimum [voltage][spec]\n', 'minimum-voltagespec', 'minimum-voltage'),
                ('## Minimum [voltage][spec]\n\n```\n[spec]: /spec\n```\n', 'minimum-voltagespec', 'minimum-voltage'),
                ('## Minimum [voltage][spec]\n\n    [spec]: /spec\n', 'minimum-voltagespec', 'minimum-voltage'),
                ('## Minimum [voltage][spec]\n\ntext\n[spec]: /spec\n', 'minimum-voltagespec', 'minimum-voltage'),
                ('## Minimum [voltage][spec]\n\n<pre>\n[spec]: /spec\n</pre>\n', 'minimum-voltagespec',
                 'minimum-voltage')), heading=False)

    def test_html_blocks_of_type_six_hide_headings_and_fences(self):
        for tag in ('div', 'DIV', 'table', 'section', 'article', 'aside', 'details', 'dl', 'fieldset', 'footer',
                    'form', 'header', 'iframe', 'li', 'main', 'nav', 'ol', 'p', 'ul', 'blockquote', 'hr'):
            with self.subTest(tag=tag):
                # The heading is text of the block, which only a blank line ends.
                for added in (f'\n<{tag}>\n## Phantom\n</{tag}>\n', f'\n<{tag}>x\n## Phantom\n',
                              f'\ntext\n</{tag}>\n## Phantom\n', f'\n <{tag} class="x">\n## Phantom\n'):
                    self.assertEqual(self.gaps(added, 'phantom', 'Phantom'), MISSING_ONLY)
                # A blank line ends the block, and the fence inside it opens nothing.
                self.limit_page(f'\n<{tag}>\n```\n</{tag}>\n\n## Phantom\n', ('phantom', 'Phantom'), expect='pass')
        # Controls: other names, four columns and the heading after the blank line are no block.
        self.pass_each(('\n<divx>\n## Phantom\n', '\n<span>\n## Phantom\n', '\n    <div>\n\n## Phantom\n',
                        '\n<div>\n\n## Phantom\n', '\n<div></div>\n\n## Phantom\n', '\n<div\n\n## Phantom\n'),
                       ('phantom', 'Phantom'))
        self.limit_page('\n<div>\n```\n</div>\n\n## Real\n', ('real', 'Real'), expect='pass')
        self.limit_page('\n<div>\n## New limit\n</div>\n', expect='pass')

    def test_raw_text_elements_define_no_anchor(self):
        for name in ('textarea', 'script', 'style', 'TEXTAREA', 'title', 'iframe'):
            with self.subTest(name=name):
                self.pass_each((f'\n<{name}>\n<a id="example"></a>\n</{name}>\n\n## Example\n',
                        f'\ntext <{name}><a id="example"></a></{name}>\n\n## Example\n'), ('example', 'Example'))
        # Controls: the same anchor in an element that holds markup is an anchor.
        for name in ('pre', 'div', 'span', 'p'):
            with self.subTest(control=name):
                for added in (f'\n<{name}>\n<a id="example"></a>\n</{name}>\n\n## Example\n',
                              f'\n<{name}><a id="example"></a></{name}>\n\n## Example\n'):
                    self.ambiguous(added, 'example', ('example', 'Example'))
        # An anchor after the element is still an anchor.
        self.ambiguous('\n<textarea>x</textarea><a id="example"></a>text\n\n## Example\n', 'example',
                       ('example', 'Example'))

    def test_raw_html_is_scanned_without_markdown_escapes(self):
        for block in ('<pre>\n{}<a id="real"></a>\n</pre>', '<div>\n{}<a id="real"></a>\n</div>',
                      '<pre>{}<a id="real"></a></pre>', '<div>{}<a id="real"></a>'):
            for escape in ('', '\\'):
                with self.subTest(block=block, escape=escape):
                    self.ambiguous(f'\n{block.format(escape)}\n\n## Real\n', 'real', ('real', 'Real'))
        # Controls: outside raw HTML the backslash escapes the tag, and a code span holds it.
        self.pass_each(('\\<a id="real"></a>', '`<a id="real"></a>`', '<a id="real"></a>'), ('real', 'Real'),
                       wrap='\n{}\n## Real\n')
        self.limit_page('\ntext\n\n\\<a id="real"></a>\n\n## Real\n', ('real', 'Real'), expect='pass')

    def test_indented_code_in_a_list_is_relative_to_the_item(self):
        real = ('real', 'Real')
        # The content of "- " begins at column 2 and that of "1. " at column 3: code needs 4 more columns.
        for marker, indents in (('- ', ('      ', '        ', '\t\t', '  \t\t', ' \t\t')),
                                ('1. ', ('       ', '\t\t', '\t   \t'))):
            for indent in indents:
                with self.subTest(marker=marker, indent=indent):
                    item = f'\n{marker}Item\n\n{indent}'
                    page = f'\n{marker}Example\n\n{indent}<a id="phantom"></a>text\n\n## Example\n'
                    self.assertEqual(self.gaps(page), MISSING_EXAMPLE)
                    self.assertEqual(self.gaps(f'{item}## Phantom\n', 'phantom', 'Phantom'), MISSING_ONLY)
                    self.limit_page(f'{item}<a id="real"></a>text\n\n## Real\n', real, expect='pass')
        # Controls: less than four columns past the content column is a paragraph of the item.
        for marker, indents in (('- ', ('    ', '\t', '     ', '  ')), ('1. ', ('    ', '\t', '  ', '      '))):
            for indent in indents:
                with self.subTest(marker=marker, control=indent):
                    self.ambiguous(f'\n{marker}Item\n\n{indent}<a id="real"></a>text\n\n## Real\n', 'real', real)
                    self.limit_page(f'\n{marker}Item\n\n{indent}## Phantom\n', ('phantom', 'Phantom'), expect='pass')
        # After the list ends, four columns are code again. A nested item moves the content column.
        self.limit_page('\n- Item\n\ntext\n\n    <a id="real"></a>text\n\n## Real\n', real, expect='pass')
        self.ambiguous('\n- Item\n  - Nested\n\n      <a id="real"></a>text\n\n## Real\n', 'real', real)
        self.limit_page('\n- Item\n  - Nested\n\n        <a id="real"></a>text\n\n## Real\n', real, expect='pass')

    def test_example_receipt_json_counts_as_verification(self):
        self.write('examples/analog/design.json', '\n' * 500)
        self.assertEqual(self.report('pass')['case_json_loc'], 0)
        self.write('examples/repro_bundles/one/case.json', '\n' * 100)
        self.write('examples/mixed/bundle_v50/receipt.json', '\n' * 30)
        self.write('examples/analog/ldo/bundle_v50/deep/receipt.json', '\n' * 20)
        report = gate.budget_report(self.root, 'v50')
        self.assertEqual((report['v50_checks']['case_json_loc'], report['verif_loc'], report['prod_loc']),
                         (150, 150, 100))
        self.report('pass')
        self.write('examples/repro_bundles/two.json', '\n')
        self.assertEqual(self.report('fail')['case_json_loc'], 151)
        self.assertEqual(gate.budget_report(self.root)['stage_counts']['v50'], dict(prod_loc=100, verif_loc=151))
        # Earlier stages keep their original count.
        self.write('tests/contract.py', '\n' * 150)
        report = gate.budget_report(self.root, 'v50')
        self.assertEqual((report['verif_loc'], report['status']['v40']), (301, 'pass'))
        self.assertEqual(gate.budget_report(self.root, 'v40')['verif_loc'], 150)

    def test_bundle_directories_of_every_workstream_are_counted(self):
        for name in ('examples/analog/bundle_sizing/case.json', 'examples/mixed/bundle_sar_write/case.json',
                     'examples/bundle_top/case.json'):
            self.write(name, '\n' * 10)
        for name in ('examples/analog/bundles/case.json', 'examples/analog/bundle_notes.json',
                     'examples/analog/my_bundle_x/case.json'):
            self.write(name, '\n' * 10)
        self.assertEqual(self.report('pass')['case_json_loc'], 30)

    def test_unreadable_case_json_fails_release_50_only(self):
        self.write('tests/contract.py', '\n' * 100)
        before = gate.budget_report(self.root)
        pipe = self.bundle_fifo()
        after = gate.budget_report(self.root)
        self.assertEqual(after['v50_checks']['unreadable_case_json'], ['examples/repro_bundles/pipe.json: ValueError'])
        self.assertEqual(after['status'], dict(before['status'], v50='fail', v55='fail'))
        self.assertEqual(after['stage_counts'], before['stage_counts'])
        pipe.unlink()
        self.write('examples/repro_bundles/locked.json', '\n')
        read = gate._read_budget_file
        def refuse(path):
            if path.name == 'locked.json':
                raise PermissionError(13, 'denied')
            return read(path)
        with patch.object(gate, '_read_budget_file', refuse):
            report = gate.budget_report(self.root)
        self.assertEqual(report['v50_checks']['unreadable_case_json'],
                         ['examples/repro_bundles/locked.json: PermissionError'])
        self.assertEqual((report['status']['stage0'], report['status']['v40']), ('pass', 'pass'))

    def test_ambiguous_anchors_are_refused(self):
        # Two spellings of one heading's own anchor are not ambiguous.
        self.limit_page('\n<a id="a"></a>\n## A\n\n## A\n', ('a', 'A'), ('a-1', 'A'), expect='pass')
        for anchor, added, entries in (('a-1', '\n## A\n\n## A\n\n## A-1\n', (('a', 'A'), ('a-1', 'A'),
                    ('a-1', 'A-1'))), ('same', '\n<a id="same"></a>\n## B\n\n<a id="same"></a>\n## C\n',
                (('b', 'B'), ('c', 'C'))), ('b', '\n## B\n\n<a name="b"></a>\n## C\n', (('b', 'B'), ('c', 'C'))),
            ('b', "\n## B\n\ntext <span id='b'>here</span>\n", (('b', 'B'),)),
            ('release-21-models', '\n<a id="release-21-models"></a>\n\ntext\n', ()),
            ('dup', '\ntext <span id="dup"></span><span id="dup"></span>\n', ()),
            ('dup', '\n<a id="dup"></a><a id="dup"></a>\n## B\n', (('b', 'B'),)),
            ('dup', '\n## B <span id="dup"></span><span id="dup"></span>\n', (('b', 'B'),))):
            with self.subTest(added=added):
                self.ambiguous(added, anchor, *entries)
        # Inline code defines no anchor.
        self.limit_page('\ntext `<a id="release-21-models">` text\n', expect='pass')

    def broken_registry(self, change):
        value = copy.deepcopy(self.registry)
        change(value)
        self.write('models/capabilities.json', json.dumps(value))
        return self.report('fail')

    def test_limit_ids_and_sections_correspond_one_to_one(self):
        self.report('pass')
        checks = self.broken_registry(lambda value: value['limits'].pop('limit.release-21-models'))
        self.assertEqual(checks['unmapped_limit_sections'], ['Release 2.1 models'])
        checks = self.broken_registry(lambda value: value['limits'].pop('limit.first-lvs'))
        self.assertEqual(checks['missing_limit_ids'], ['limit.first-lvs'])
        for field, wrong in (('anchor', 'nowhere'), ('anchor', 'fenced'), ('heading', 'First'),
                             ('doc_path', 'docs/other.md')):
            with self.subTest(field=field, wrong=wrong):
                checks = self.broken_registry(lambda value: value['limits']['limit.first-lvs'].update({field: wrong}))
                self.assertEqual(checks['missing_limit_ids'], ['limit.first-lvs'])
                self.assertEqual(checks['unmapped_limit_sections'], ['First (LVS)'])
        extra = dict(self.registry['limits']['limit.first-lvs'])
        checks = self.broken_registry(lambda value: value['limits'].update({'limit.copy': extra}))
        self.assertIn('same section', checks['registry_errors'][0])
        for change in (lambda value: value.update(kit_release='4.5'), lambda value: value.update(schema_version=True),
                       lambda value: value['verdict_enum'].append('WARN'), lambda value: value.update(capabilities={}),
                       lambda value: value['capabilities']['devices']['core'].update(consumer_gate=' ')):
            self.assertTrue(self.broken_registry(change)['registry_errors'])
        # A deeper section may be declared through its explicit anchor.
        value = copy.deepcopy(self.registry)
        value['limits']['limit.pinned'] = dict(doc_path='docs/limits.md', anchor='pinned', heading='Deeper')
        self.write('models/capabilities.json', json.dumps(value))
        self.report('pass')
        self.write('docs/limits.md', LIMITS + '\n## Unlisted\n')
        self.assertEqual(self.report('fail')['unmapped_limit_sections'], ['Unlisted'])
        self.write('docs/limits.md', LIMITS)
        for damaged in ('{', '[]', '{"limits":{},"limits":{}}'):
            self.write('models/capabilities.json', damaged)
            self.assertTrue(self.report('fail')['registry_errors'])
        (self.root / 'models/capabilities.json').unlink()
        self.assertTrue(self.report('fail')['registry_errors'])

    def test_live_registry_covers_the_shipped_commands_and_flows(self):
        domains = json.loads((ROOT / 'models/capabilities.json').read_bytes())['capabilities']
        entries = {f'{domain}.{name}': entry for domain, group in domains.items() for name, entry in group.items()}
        shipped = {path.stem for path in (ROOT / 'tools').glob('zpdk45_*.py')} - {'zpdk45_cli'}
        self.assertEqual(set(COMMAND_CAPABILITIES), shipped)
        self.assertEqual({name for names in COMMAND_CAPABILITIES.values() for name in names} - set(entries), set())
        self.assertTrue((ROOT / 'generators/digital/librelane/flow.py').is_file())
        self.assertIn('digital.librelane_flow', entries)
        for name in ('physical.routed_lvs', 'digital.librelane_flow'):
            self.assertIn('netgen comparison of KLayout extraction', entries[name]['consumer_gate'])

    def test_live_registry_covers_the_released_flows(self):
        domains = json.loads((ROOT / 'models/capabilities.json').read_bytes())['capabilities']
        entries = {f'{domain}.{name}' for domain, group in domains.items() for name in group}
        notes = (ROOT / 'docs/release-notes.md').read_text('utf-8')
        self.assertEqual(release_coverage_gaps(notes, entries), [])
        for scripts in (*RELEASE_FLOWS.values(), ' '.join(SUPPORT_SCRIPTS)):
            for script in scripts.split():
                self.assertTrue((ROOT / script).is_file(), script)
        for name in ('analog.vertical_pnp_and_bandgap_reference', 'analog.noise_and_transient_supply_drop'):
            self.assertEqual(release_coverage_gaps(notes, entries - {name}), [name])
            self.assertIn("if __name__ == '__main__':", (ROOT / RELEASE_FLOWS[name]).read_text('utf-8'))
        added = notes + '\nThe [new flow](../tools/unlisted_flow.py) and `checks/unlisted.py`.\n'
        self.assertEqual(release_coverage_gaps(added, entries), ['checks/unlisted.py', 'tools/unlisted_flow.py'])

    def test_live_registry_ids_follow_the_headings(self):
        live = json.loads((ROOT / 'models/capabilities.json').read_bytes())
        headings = [title for level, title, _ in gate.limit_sections((ROOT / 'docs/limits.md').read_text('utf-8'))
                    if level == 2]
        self.assertEqual(sorted(entry['heading'] for entry in live['limits'].values()), sorted(headings))
        self.assertEqual([name for name, entry in live['limits'].items() if name != f'limit.{entry["anchor"]}'], [])
        text = json.dumps(live, sort_keys=True, indent=2) + '\n'
        self.assertEqual((ROOT / 'models/capabilities.json').read_text('utf-8'), text)

    def test_large_file_ratchet_is_current_and_release_50_restores_cleanly(self):
        self.assertIn('generators/klayout/generate.py', gate.LARGE_FILE_RATCHET)
        for name, cap in gate.LARGE_FILE_RATCHET.items():
            with self.subTest(path=name):
                lines = len((ROOT / name).read_text('utf-8').splitlines())
                self.assertGreater(cap, gate.V60_MAX_PY_LINES)
                self.assertLessEqual(lines, cap)
        self.assertEqual((gate.V60_PROD_LIMIT, gate.V60_TOOLS_LIMIT, gate.V60_MAX_PY_LINES), (136_000, 60, 1_500))
        from generators.klayout import pdk
        restored = pdk.shipped_50_sources(ROOT)['tools/code_budget_gate.py'].decode()
        self.assertNotIn('LARGE_FILE_RATCHET', restored)
        self.assertEqual(restored.count('V60_'), 0)

IM = 'from importlib import import_module as im\n'
FS = 'from importlib.util import find_spec\n'
TYPE_ALIAS = 'type Cell = tuple[int, str]'  # a Python 3.12 statement, kept in a string so the file parses on 3.9
# Names that no loader binds, so that no release refuses them.
LOADER_CLEAN = (
    "load = str\nload('checks.extra')", IM + "im('json')", "import importlib.metadata as md\nmd.version('klayout')",
    "[import_module('tests.extra') for import_module in (str,)]",
    "from importlib import import_module as importlib\nimportlib('json')",
    "def render(__import__):\n    return __import__('checks.extra')\ndef unrelated():\n    global __import__",
    "lambda __import__: __import__('checks.extra')", IM + "MOD = 'json'\nim(MOD)",
    "import importlib\nimportlib.reload(m)\nimportlib.metadata.entry_points()\nimportlib.import_module('json')",
    "from importlib import metadata as md\nmd.distribution('klayout')",
    "from importlib.util import find_spec, resolve_name, source_from_cache\nfind_spec('json')", "from os import *",
    # A parameter named __import__ is exempt only in its own function body; a global elsewhere does not taint it.
    "def f(__import__):\n    class C:\n        global __import__\n    return __import__('checks.extra')",
    "def f(__import__):\n    def g():\n        global __import__\n    return __import__('checks.extra')",
    "def f(__import__):\n    return __import__('checks.extra')\nclass C:\n    global __import__",
    "def f(__import__):\n    return [x for x in __import__(name)]",
    # A loader that a method imports, a submodule opened by its own path, and a name that no namespace call mutates.
    "class C:\n    def f(self):\n        from importlib import import_module as im\n        return im('json')",
    "import importlib.metadata\nimportlib.metadata.version('klayout')\nimportlib.metadata.entry_points()",
    "import importlib.util\nimportlib.util.find_spec('json')", IM + "MOD = 'json'\nvars(args).update(a=1)\nim(MOD)",
    IM + "im(f\"{'json'!s}\")",
    # Round 3: a sibling module that is named like a loader, an empty constant, and vars applied to a plain name.
    "class Example:\n    from .runpy import formatter", IM + "EMPTY = ''\nim(EMPTY + 'json')",
    "class Example:\n    def f(self):\n        from importlib import import_module as load\n        return load('json')",
    # Round 4: only a loader item is judged, a straight-line alias of __import__ is that loader, and a class-private name
    # is read by the spelling that its class gives it.
    "import importlib as il, json as __json\nil.import_module('json')",
    "class Example:\n    def f(self):\n        import importlib as il, json as __json\n        return il.import_module('json')",
    "from importlib import import_module as __import__\n__import__('json')",
    "def f():\n    from importlib import import_module as __import__\n    return __import__('json')\n__import__('json')",
    "class Example:\n    def f(self):\n        from importlib import import_module as _Example__load\n        return __load('json')",
    TYPE_ALIAS, "def render(__import__, name):\n    type Cell = int\n    return __import__('checks.extra')",
    # Round 7 controls: a plain annotation, a default value and the body belong to the function with the parameter.
    "def render(__import__, name):\n    def f(x: __import__('checks.extra')) -> __import__('checks.extra'): pass",
    "def render(__import__, name):\n    def f[T](x=__import__(name)): pass",
    "def render(__import__, name):\n    return __import__(name)",
    # Round 8: the result of find_spec only feeds a test, and a constant is read after its one store.
    FS + "if find_spec('json') is not None:\n    pass", FS + "ok = bool(find_spec('json'))",
    FS + "ok = not find_spec('json')", FS + "ok = 1 if find_spec('json') else 2",
    FS + "if find_spec('json') or find_spec('os'):\n    pass", "import importlib.util\nimportlib.util.find_spec('json') is None",
    IM + "MOD = 'json'\ndef f():\n    return im(MOD)", IM + "MOD = 'json'\ndef f():\n    return im(MOD)\nf()")
# A loader call that the audit reads: the releases 5.0, 5.5 and 6.0, then the two lists that it feeds.
LOADER_FOUND = (
    ("__import__('fixture.stage0_demo')", 'FFF', ['tools/probe.py:1: fixture.stage0_demo'], []),
    (IM + "im('.extra', package='checks')", 'PPF', [], ['tools/probe.py: checks.extra']),
    (IM + "im('.extra', 'checks')", 'PPF', [], ['tools/probe.py: checks.extra']),
    ("__import__('checks', None, None, ('extra',), 0)", 'PPF', [], ['tools/probe.py: checks', 'tools/probe.py: checks.extra']),
    ("__import__('extra', {'__package__': 'fixture.stage0_pkg'}, None, (), 1)", 'FFF',
     ['tools/probe.py:1: fixture.stage0_pkg.extra'], []),
    (IM + "MOD = 'tests'\nim(f'{MOD}.extra')", 'PPF', [], ['tools/probe.py: tests.extra']),
    (IM + "def load():\n    name = 'checks.' + 'extra'\n    return im(name)", 'PPF', [], ['tools/probe.py: checks.extra']),
    ("import runpy\nrunpy.run_module(mod_name='tests.extra')", 'PPF', [], ['tools/probe.py: tests.extra']),
    ("import importlib\nimportlib.import_module(name='checks.extra')", 'PPF', [], ['tools/probe.py: checks.extra']),
    ("import_module('tests.extra')", 'PPF', [], ['tools/probe.py: tests.extra']),
    ("[0 for d[__import__('fixture.stage0_demo')] in (1,)]", 'FFF', ['tools/probe.py:1: fixture.stage0_demo'], []),
    ("def f(__import__, y=__import__('checks.extra')):\n    pass", 'PPF', [], ['tools/probe.py: checks.extra']),
    # The builtin reading comes before any alias of the name, and before any parameter of another scope.
    ("def f():\n    from importlib import reload as __import__\n__import__('checks.extra')", 'PPF', [],
     ['tools/probe.py: checks.extra']),
    ("def f(__import__):\n    class C:\n        __import__('checks.extra')", 'PPF', [], ['tools/probe.py: checks.extra']),
    # A constant that a function, a comprehension or a method reads, and a wildcard-free fromlist of constants.
    (IM + "def f():\n    MOD = 'checks.extra'\n    return [im(MOD) for _ in x]", 'PPF', [], ['tools/probe.py: checks.extra']),
    (IM + "MOD = 'tests.extra'\nclass C:\n    def f(self):\n        return im(MOD)", 'PPF', [],
     ['tools/probe.py: tests.extra']),
    (IM + "MOD = 'tests.extra'\nvars(args).update(a=1)\nim(MOD)", 'PPF', [], ['tools/probe.py: tests.extra']),
    (IM + "im(f\"{'tests.extra'!s}\")", 'PPF', [], ['tools/probe.py: tests.extra']),
    ("__import__('checks', None, None, ('ex' + 'tra',))", 'PPF', [], ['tools/probe.py: checks', 'tools/probe.py: checks.extra']),
    ("ITEM = 'extra'\n__import__('checks', fromlist=[ITEM])", 'PPF', [],
     ['tools/probe.py: checks', 'tools/probe.py: checks.extra']),
    ("__import__('checks', fromlist=None)", 'PPF', [], ['tools/probe.py: checks']),
    # Round 3: an empty constant is a constant; an import of the name __import__ is read as that loader, in its scope only.
    (IM + "EMPTY = ''\nim('checks.' + EMPTY + 'extra')", 'PPF', [], ['tools/probe.py: checks.extra']),
    ("EMPTY = ''\n__import__('checks', None, None, ('ex' + EMPTY + 'tra',))", 'PPF', [],
     ['tools/probe.py: checks', 'tools/probe.py: checks.extra']),
    ("from importlib import import_module as __import__\n__import__('.extra', package='checks')", 'PPF', [],
     ['tools/probe.py: checks.extra']),
    ("from importlib import import_module as __import__\n__import__('.extra', 'tests')", 'PPF', [],
     ['tools/probe.py: tests.extra']),
    ("def f():\n    from importlib import import_module as __import__\n    return __import__('.extra', package='tests')",
     'PPF', [], ['tools/probe.py: tests.extra']),
    ("def f():\n    from importlib import import_module as __import__\n__import__('checks.extra')", 'PPF', [],
     ['tools/probe.py: checks.extra']),
    # Round 4: an alias that is bound before the call, in the same body, is the loader; a class-private name is mangled.
    ("from importlib import import_module as __import__\n__import__('checks.extra')", 'PPF', [],
     ['tools/probe.py: checks.extra']),
    ("class Example:\n    def f(self):\n        from importlib import import_module as _Example__load\n"
     "        return __load('checks.common')", 'PPF', [], ['tools/probe.py: checks.common']),
    (IM + "_Example__MOD = 'checks.extra'\nclass Example:\n    def f(self):\n        return im(__MOD)", 'PPF', [],
     ['tools/probe.py: checks.extra']),
    (TYPE_ALIAS + '\n' + IM + "im('checks.common')", 'PPF', [], ['tools/probe.py: checks.common']),
    # Round 7: a literal name and a method body are read in a class that has a custom namespace.
    (IM + "class C(metaclass=Namespace):\n    type Cell = im('checks.common')", 'PPF', [],
     ['tools/probe.py: checks.common']),
    (IM + "MOD = 'checks.common'\nclass C(metaclass=Namespace):\n    def f(self):\n        return im(MOD)", 'PPF', [],
     ['tools/probe.py: checks.common']),
    # Round 8: find_spec names a module like import_module does, and a constant is read after its store.
    (FS + "find_spec('checks.common')", 'PPF', [], ['tools/probe.py: checks.common']),
    (FS + "ok = find_spec('checks.common') is not None", 'PPF', [], ['tools/probe.py: checks.common']),
    (FS + "ok = find_spec('.common', package='checks') is None", 'PPF', [], ['tools/probe.py: checks.common']),
    (FS + "ok = bool(find_spec('fixture.stage0_demo'))", 'FFF', ['tools/probe.py:2: fixture.stage0_demo'], []),
    ("import importlib\nimportlib.util.find_spec('tests.extra') is None", 'PPF', [], ['tools/probe.py: tests.extra']),
    (IM + "MOD = 'checks.common'\ndef f():\n    return im(MOD)", 'PPF', [], ['tools/probe.py: checks.common']))
# Each of these touches a loader in a form that is not allowed, so every release refuses it.
LOADER_REFUSED = (
    "Recipe().import_module('checks.extra')", "import_module = Recipe().import_module\nimport_module('checks.extra')",
    # A type alias statement next to a loader alias.
    TYPE_ALIAS + '\n' + IM + 'f = im',
    TYPE_ALIAS + "\nfrom importlib import import_module as Cell\nCell('json')",
    # Round 6: a type alias or a type parameter bound is read later, in its own scope, not in the body of the function.
    "def render(__import__, name):\n    type Cell = __import__(name)",
    "def render(__import__, name):\n    type Cell[T: __import__(name)] = int",
    "def render(__import__, name):\n    def f[T: __import__(name)](): pass",
    "def render(__import__, name):\n    class C[T: __import__(name)]: pass",
    "def render(__import__, name):\n    type Cell = __import__(name, fromlist=('__name__',))",
    # Round 7: an annotation scope in a class body reads the namespace of that class, so a name is not a constant.
    IM + "MOD = 'checks.common'\nclass C(metaclass=Namespace):\n    type Cell = im(MOD)",
    IM + "MOD = 'checks.common'\nclass C(metaclass=Namespace):\n    type Cell[T: im(MOD)] = int",
    IM + "MOD = 'checks.common'\nclass C(metaclass=Namespace):\n    def f[T: im(MOD)](self): pass",
    IM + "MOD = 'checks.common'\nclass C(metaclass=Namespace):\n    class D[T: im(MOD)]: pass",
    # Round 7: a generic definition reads its annotations and its bases in its own scope, not in the function around it.
    "def render(__import__, name):\n    def f[T]() -> __import__(name): pass",
    "def render(__import__, name):\n    def f[T](x: __import__(name)): pass",
    "def render(__import__, name):\n    async def f[T]() -> __import__(name): pass",
    "def render(__import__, name):\n    class C[T](__import__(name).Base): pass",
    # An unapproved file loader.
    "from importlib.util import spec_from_file_location", "from importlib.util import module_from_spec",
    "import importlib.util as u\nu.spec_from_file_location('x', 'y')", "import runpy\nrunpy.run_path('x.py')",
    "from runpy import run_path", "run_path('x.py')",
    # Entry points, resources and the machinery modules.
    "from importlib.metadata import EntryPoint\nEntryPoint('a', 'b', 'c').load()", "import importlib.resources",
    "from importlib import resources\nresources.files('x')", "import importlib.machinery", "import importlib.abc",
    "import zipimport", "import pkgutil", "import imp", "import _imp", "import _frozen_importlib_external",
    # Members of an allowed module that are not allowed.
    "import importlib.metadata as md\nmd.import_module('checks.extra')", "from importlib.metadata import import_module",
    "from importlib import metadata\nloads = [metadata.import_module]",
    "import builtins\nbuiltins.__dict__['__import__']('checks.extra')", "from builtins import __dict__",
    "import importlib\ngetattr(importlib, 'reload').__globals__['import_module']('checks.extra')",
    "import importlib\ngetattr = lambda obj, name: obj\ngetattr(importlib, 'reload')", "import importlib\nvars(importlib)",
    "import importlib\nloads = [importlib]", "from importlib import reload\nreload.__globals__",
    "from importlib.metadata import version\nversion.__globals__", "from importlib import import_module\nloads = [import_module]",
    "from importlib import __import__", "import importlib\nimportlib.__import__('json')",
    "from importlib._bootstrap import __import__", "import importlib\nimportlib.metadata.import_module('x')",
    # A name that is bound twice, or that a wildcard may bind.
    IM + "im = 3", "from importlib.metadata import version\nversion = 1", "import importlib\nimport importlib.metadata",
    "from generators.settings import *\nimport_module('checks.extra')",
    "from generators.settings import *\nimport_module(mod_name='checks.extra')",
    "from generators.settings import *\n__import__('json')", "from importlib import *", "from importlib.util import *",
    "print(__builtins__)", "print(__loader__)",
    # A builtin __import__ that a class body or a comprehension may have replaced.
    "class Config:\n    __import__ = str\n    del locals()['__import__']\n    __import__('checks.extra')",
    "class Meta(type):\n    @classmethod\n    def __prepare__(cls, name, bases):\n        return {'__import__': str}\n"
    "class Config(metaclass=Meta):\n    __import__(NAME)",
    "[__import__('checks.extra') for d[__import__] in (1,)]",
    "list(1 for d[__import__] in (1,) if __import__('tests.extra'))", "f = __import__", "d[__import__] = 1",
    "def f(__import__):\n    return 1\ndef g():\n    global __import__\n    return __import__(name)",
    # A target that is not a straight-line constant.
    IM + "for name in ('checks.extra',):\n    pass\nim(name)", IM + "im(*args)", IM + "im(**kwargs)",
    IM + "(f := im)('checks.extra')", IM + "def wrap(x):\n    return im(x)", IM + "loads = [im]",
    IM + "if flag:\n    MOD = 'checks.extra'\nim(MOD)", IM + "MOD = 'checks.extra'\nMOD += 'x'\nim(MOD)",
    IM + "MOD = 'checks.extra'\ndef f():\n    global MOD\n    MOD = 'x'\nim(MOD)",
    IM + "class C:\n    MOD = 'checks.extra'\n    im(MOD)", IM + "[im(MOD) for MOD in ('checks.extra',)]",
    IM + "im('.extra')", IM + "im(f'{x}')", IM + "im(name)", "__import__(name)", "__import__(**kwargs)",
    "__import__('checks', None, None, ('*',))", "__import__('checks', fromlist=['a', *rest])",
    "__import__('checks', fromlist=names)", "__import__('x', {**d}, None, (), 1)", "__import__('x', None, None, (), 1)",
    "__import__('x', {'__package__': 'a', '__package__': 'b'}, None, (), 1)", "__import__('x', {'a': 1}, None, (), 1)",
    "__import__('x', {'__package__': 'a'}, None, (), 33)", "__import__('x', level=True)",
    # A parameter named __import__ does not reach a nested class, comprehension, generator or closure.
    "def f(__import__):\n    class C:\n        __import__(name)", "def f(__import__):\n    return [__import__(name) for _ in x]",
    "def f(__import__):\n    return [0 for d[__import__] in (1,)]",
    "def f(__import__):\n    return list(1 for _ in (1,) if __import__(name))",
    "def f(__import__):\n    def g():\n        return __import__(name)",
    "def f(__import__):\n    class Meta(type):\n        pass\n    class C(metaclass=Meta):\n        __import__(name)",
    "def f():\n    from importlib import reload as __import__\n__import__(name)",
    # A loader import in a class body, however deep, and one that a method keeps apart.
    "class C:\n    import importlib", "class C:\n    from importlib import import_module",
    "class C:\n    if flag:\n        from runpy import run_module", "class C:\n    for x in y:\n        import runpy",
    "class C:\n    try:\n        import importlib.metadata\n    except ImportError:\n        pass",
    # A call that opens a loader or bootstrap module, by itself or through its fromlist or package.
    "__import__('builtins')", "__import__('runpy')", "__import__('_imp')", IM + "im('importlib.resources')",
    IM + "im('importlib._bootstrap')", IM + "im('pkgutil')", "__import__('importlib').import_module('checks.extra')",
    IM + "im('builtins').__import__('checks.extra')", "__import__('importlib', None, None, ('metadata',))",
    "__import__('x', {'__package__': 'importlib'}, None, (), 1)",
    # A submodule imported by its own path opens only that submodule.
    "import importlib.metadata\nimportlib.reload(m)", "import importlib.metadata\nimportlib.import_module('checks.extra')",
    "import importlib.util\nimportlib.import_module('json')", "import importlib.util\nimportlib.metadata.version('x')",
    "import importlib.metadata\nimportlib.metadata.import_module('x')", "import importlib.util\nloads = [importlib.util]",
    # A constant that a class body, or a namespace call, may change.
    IM + "MOD = 'checks.extra'\nclass C:\n    im(MOD)", IM + "MOD = 'checks.extra'\nglobals()['MOD'] = 'x'\nim(MOD)",
    IM + "MOD = 'checks.extra'\nlocals().update(MOD='x')\nim(MOD)", IM + "MOD = 'checks.extra'\nvars()['MOD'] = 'x'\nim(MOD)",
    IM + "MOD = 'checks.extra'\nglobals().update(MOD='x')\nim(MOD)", IM + "MOD = 'a'\ng = globals\nim(MOD)",
    IM + "def f():\n    MOD = 'checks.extra'\n    locals()['MOD'] = 'x'\n    return im(MOD)",
    # A fromlist that is not a literal list or tuple of constant strings, and a format that changes the text.
    "__import__('checks', fromlist=False)", "__import__('checks', None, None, 0)", "__import__('checks', None, None, {})",
    "__import__('checks', None, None, '')", "__import__('checks', None, None, b'')", "__import__('checks', None, None, set())",
    "__import__('checks', None, None, ('a', 1))", "__import__('checks', None, None, (name,))",
    "__import__('checks', None, None, ('a' + name,))", "__import__('checks', None, None, {'extra'})",
    IM + "im(f\"{'json'!r}\")", IM + "im(f\"{'json':>10}\")",
    # Round 3: vars as a value or applied to the module itself, which may rebind a constant.
    IM + "MOD = 'checks.extra'\nvars(sys.modules[__name__])['MOD'] = 'x'\nim(MOD)",
    IM + "MOD = 'checks.extra'\nvars(sys.modules[__name__]).update(MOD='x')\nim(MOD)",
    IM + "MOD = 'checks.extra'\nmapping = vars\nmapping()['MOD'] = 'x'\nim(MOD)",
    IM + "MOD = 'checks.extra'\nvars(sys).update(MOD='x')\nim(MOD)", IM + "MOD = 'checks.extra'\nvars(__name__)\nim(MOD)",
    IM + "MOD = 'checks.extra'\nvars(a, b)\nim(MOD)",
    # Round 3: an import of the name __import__ is that loader, so its package is read, and a relative name needs one.
    "from importlib import import_module as __import__\n__import__('.extra', package=name)",
    "from importlib import import_module as __import__\n__import__('.extra')",
    "from importlib import import_module as __import__\n__import__(name)",
    "def f():\n    from importlib import import_module as __import__\n    return __import__('.extra', package=name)",
    "__import__('.extra')", "__import__('')", IM + "im('')", IM + "im('.', package='')", IM + "im('.extra', package='')",
    "__import__('extra', {'__package__': ''}, None, (), 1)",
    # Round 3: a relative import in a class body is not a loader import, an absolute one is, and a private alias is refused.
    "class Example:\n    from runpy import run_module", "class Example:\n    import importlib.metadata as __md",
    "class Example:\n    def f(self):\n        from importlib import import_module as __load\n        return __load('json')",
    "class Example:\n    class Inner:\n        def f(self):\n            import importlib as __il\n            return 1",
    "class Example:\n    def f(self):\n        import importlib.metadata as __md\n        return __md.version('x')",
    "class Example:\n    def f(self):\n        import importlib as il, importlib.metadata as __md\n        return 1",
    # Round 4: an alias of __import__ that is bound later, in a branch, or in an enclosing scope hides the builtin.
    "__import__('checks.extra')\nfrom importlib import reload as __import__",
    "__import__('checks.extra')\nfrom importlib import import_module as __import__",
    "if flag:\n    from importlib import reload as __import__\n__import__('checks.extra')",
    "if flag:\n    from importlib import import_module as __import__\n__import__('checks.extra')",
    "try:\n    from importlib import import_module as __import__\nexcept ImportError:\n    pass\n__import__('checks.extra')",
    "def f():\n    return __import__('checks.extra')\nfrom importlib import reload as __import__\nf()",
    "from importlib import import_module as __import__\ndef f():\n    return __import__('checks.extra')",
    "from importlib import import_module as __import__\n[__import__('checks.extra') for _ in x]",
    "def f():\n    if flag:\n        from importlib import reload as __import__\n    return __import__('checks.extra')",
    # Round 4: a class-private name is one name with its mangled spelling, so two stores make it bound more than once.
    IM + "class Example:\n    __prefix = ''\n    _Example__prefix = 'checks.'\n    def f(self):\n"
    "        return im(__prefix + 'common')",
    IM + "_Example__prefix = 'checks.'\nclass Example:\n    __prefix = ''\n    def f(self):\n"
    "        return im(__prefix + 'common')",
    IM + "__MOD = 'checks.extra'\nclass Example:\n    def f(self):\n        return im(__MOD)",
    "class Example:\n    def f(self):\n        from importlib import import_module as _Example__load\n"
    "        return __load(name)",
    # Round 8: a module binds __doc__ and the like with no store, and a store after the use is too late.
    '"""tests.secret"""\n' + IM + "im(__doc__)\n__doc__ = 'json'", IM + "__doc__ = 'json'\nim(__doc__)",
    IM + "__file__ = 'json'\nim(__file__)", IM + "str = 'json'\nim(str)", IM + "im(MOD)\nMOD = 'json'",
    IM + "def f():\n    return im(MOD)\nMOD = 'json'", IM + "def f():\n    im(MOD)\n    MOD = 'json'",
    # Round 8: the spec of a module reaches its loader.
    "__spec__.loader.load_module('tests.secret')", "print(__spec__)",
    "__spec__.loader.__init__.__globals__['_bootstrap'].__import__('tests.secret')",
    # Round 8: find_spec names a module, and its result is only tested, never kept, passed on or opened.
    FS + "find_spec(name)", FS + "find_spec(name) is not None", FS + "find_spec(*names)", FS + "find_spec('importlib.resources')",
    FS + "spec = find_spec('json')\nspec.loader.load_module('tests.secret')",
    FS + "find_spec('json').loader.load_module('tests.secret')", FS + "keep(find_spec('json'))",
    FS + "spec = find_spec('json') or 3", FS + "specs = [find_spec('json')]", FS + "find_spec('json') == other",
    FS + "bool = str\nok = bool(find_spec('json'))", FS + "ok = bool(find_spec('json'), 1)",
    FS + "value = +find_spec('json')", FS + "value = -find_spec('json')", FS + "value = ~find_spec('json')",
    FS + "globals()['bool'] = lambda item: item\nvalue = bool(find_spec('json'))",
    FS + "class C(metaclass=Namespace):\n    ok = bool(find_spec('json'))",  # next: a 3.12 class-visible alias
    FS + "class C(metaclass=Namespace):\n    type Cell = bool(find_spec('json'))", FS + "ok = bool(*[find_spec('json')])",
    "import importlib.util\nspec = importlib.util.find_spec('json')", "from importlib.util import find_spec\nf = find_spec",
    "from importlib.util import find_spec\nfind_spec('.x') is None")


class LoaderAuditTests(Scratch):
    def setUp(self):
        super().setUp()
        self.write('docs/limits.md', LIMITS)
        self.write('models/capabilities.json', json.dumps(registry()))
        self.write('generators/main.py', '\n' * 100)

    def audit(self, source, name='tools/probe.py'):
        """Return the releases 5.0, 5.5 and 6.0 as P or F, and the two lists that the loader audit feeds."""
        self.write(name, source + '\n')
        report = gate.budget_report(self.root, 'v60', include_v60=True)
        marks = ''.join('P' if report['status'][stage] == 'pass' else 'F' for stage in ('v50', 'v55', 'v60'))
        return marks, report['v50_checks']['stage0_product_imports'], report['v60_checks']['new_prod_verif_imports']

    def test_names_that_no_loader_binds_pass_every_release(self):
        for source in LOADER_CLEAN:
            with self.subTest(source=source):
                self.assertEqual(self.audit(source), ('PPP', [], []))

    def test_loader_calls_are_read_by_binding_and_constant_arguments(self):
        for source, marks, staged, verification in LOADER_FOUND:
            with self.subTest(source=source):
                self.assertEqual(self.audit(source), (marks, staged, verification))

    def test_every_other_loader_form_fails_closed_in_every_release(self):
        for source in LOADER_REFUSED:
            with self.subTest(source=source):
                marks, staged, verification = self.audit(source)
                self.assertEqual(marks, 'FFF')
                for found in (staged, verification):
                    self.assertTrue(any(': ' in line and 'unresolved dynamic import (' in line for line in found), found)

    def test_legacy_loader_files_are_exact_and_still_needed(self):
        self.assertEqual(gate.LEGACY_DYNAMIC_LOADER_FILES, {'tools/adversarial_probe.py'})
        self.assertEqual(gate.LEGACY_FILE_LOADER_FILES, {'generators/zprobe/match_audit.py'})
        self.assertEqual(len(gate.LEGACY_RUN_PATH_FILES), 4)
        cases = (('from importlib.util import module_from_spec, spec_from_file_location\n'
                  'module_from_spec(spec_from_file_location("x", path))', 'generators/zprobe/match_audit.py'),
                 ('import builtins\nimport importlib.machinery\nbuiltins.__import__(name)', 'tools/adversarial_probe.py'),
                 ('import runpy\nrun = runpy.run_path(str(path))', sorted(gate.LEGACY_RUN_PATH_FILES)[0]))
        for source, legacy in cases:
            for name in (legacy, 'tools/other.py'):
                with self.subTest(name=name):
                    self.assertEqual(self.audit(source, name)[0], 'PPP' if name == legacy else 'FFF')
                    (self.root / name).unlink()
        # The harness keeps its static imports under audit.
        self.assertEqual(self.audit('import tools.stage0_x\nimport builtins', 'tools/adversarial_probe.py')[0], 'FFF')
        # Each allowance is used by its real file, and is refused anywhere else.
        for name in sorted(gate.LEGACY_DYNAMIC_LOADER_FILES | gate.LEGACY_FILE_LOADER_FILES | gate.LEGACY_RUN_PATH_FILES):
            with self.subTest(real=name):
                tree = ast.parse((ROOT / name).read_text())
                self.assertEqual(gate._audit_loader_calls(tree, name)[1], [])
                self.assertTrue(gate._audit_loader_calls(tree, 'tools/other.py')[1])

class PromotedHelperTests(unittest.TestCase):
    def test_probes_reexport_the_permanent_helpers(self):
        for name in ('Design', 'compute', 'conductor_segments', 'exposed_boundaries', 'indexed_contacts',
                     'indexed_segment_sites'):
            self.assertIs(getattr(stage0_spef_p3_probe, name), getattr(field_rc, name))
        for name in ('Spice', 'output_parent'):
            self.assertIs(getattr(stage0_p1_m1_probes, name), getattr(strict_io, name))

    def test_substitution_on_the_probe_reaches_the_helper(self):
        original = field_rc.scan_field
        with patch.object(stage0_spef_p3_probe, 'scan_field') as substitute:
            self.assertIs(field_rc.scan_field, substitute)
        self.assertIs(field_rc.scan_field, original)

    def test_same_net_notch_is_bounded_but_distinct_net_notch_fails_closed(self):
        corner = stage0_spef_p3_probe.corner_for('typ')
        design, name = stage0_spef_p3_probe.synthetic(1, corner), 'n00000000_0'
        design.segments = [stage0_spef_p3_probe.Segment(name, 2, (0, y, 2000, y + 140)) for y in (0, 210)]
        network, result = field_rc.compute(design, corner)
        row = result['net_totals'][name]
        self.assertEqual((result['accepted'], network.mutual, row['incident_mutual_F']), (True, (), 0))
        opened, grounded = row['open_vacuum']['ground_lower_F'], row['grounded_boundary']['ground_upper_F']
        self.assertTrue(0 < opened <= row['ground_F'] <= grounded)
        # The 70-unit notch must equal a gap at the 140-unit minimum, not two open edges.
        narrow = design.segments[1]
        design.segments[1] = replace(narrow, box=(0, 280, 2000, 420))
        self.assertEqual(field_rc.compute(design, corner)[1]['net_totals'][name]['ground_F'], row['ground_F'])
        design.segments[1] = replace(narrow, net='n00000000_1')
        self.assertRaisesRegex(ValueError, 'metal2: spacing below minimum', field_rc.compute, design, corner)

class ReceiptTests(unittest.TestCase):
    def accept(self, record):
        for validate in (evidence_schema.validate_receipt, evidence_schema.validate_case):
            self.assertIs(validate(record, registry()), record)

    def refuse(self, record, message):
        for validate in (evidence_schema.validate_receipt, evidence_schema.validate_case):
            self.assertRaisesRegex(ValueError, message, lambda: validate(record, registry()))

    def test_four_verdicts(self):
        self.accept(receipt())
        for verdict in ('FAIL', 'UNSUPPORTED'):
            self.accept(receipt(verdict=verdict, levers=['widen the device']))
            self.refuse(receipt(verdict=verdict), 'levers')
        self.accept(inconclusive())
        for verdict in ('WARN', 'pass', None, 1, ['PASS']):
            self.refuse(receipt(verdict=verdict), 'verdict|not a finite')

    def test_inconclusive_requires_candidates_levers_and_a_probe(self):
        self.refuse(inconclusive(indistinguishable_candidates=[]), 'indistinguishable_candidates: required')
        self.refuse(inconclusive(next_best_probe=None), 'next_best_probe: required')
        self.refuse(inconclusive(levers=[]), 'levers')
        for probe in ({}, dict(probe_id='p', measurement='m'), dict(probe_id='', measurement='m', discriminates=['a']),
                      dict(probe_id='p', measurement='m', discriminates=[])):
            self.refuse(inconclusive(next_best_probe=probe), 'next_best_probe')

    def test_pass_refuses_a_failed_negative_control(self):
        failed = [dict(control_id='open', expected='fail', observed='pass', passed=False)]
        self.refuse(receipt(negative_controls=failed), 'failed control')
        self.accept(receipt(verdict='FAIL', levers=['repair the bench'], negative_controls=failed))
        good = receipt()['negative_controls'][0]
        for controls in ([{}], [dict(good, passed=1)], [dict(good, observed=None)], [good, good], None):
            self.refuse(receipt(negative_controls=controls), 'negative_controls')

    def test_negative_control_cannot_contradict_its_own_verdict_words(self):
        def control(expected, observed, passed):
            return [dict(control_id='open', expected=expected, observed=observed, passed=passed)]
        for expected, observed, passed in (('FAIL', 'PASS', True), ('fail', ' Pass ', True),
                                           ('UNSUPPORTED', 'INCONCLUSIVE', True), ('FAIL', 'FAIL', False)):
            for changes in ({}, dict(verdict='FAIL', levers=['repair the bench'])):
                with self.subTest(expected=expected, observed=observed, passed=passed, **changes):
                    self.refuse(receipt(negative_controls=control(expected, observed, passed), **changes),
                                'negative_controls.open: passed contradicts')
        self.accept(receipt(negative_controls=control('FAIL', 'fail', True)))
        # Free text and measured values are judged by their author.
        self.accept(receipt(negative_controls=control('FAIL', 'exit status 1', True)))
        self.accept(receipt(negative_controls=control(0.5, 0.6, True)))

    def test_fields_numbers_and_identifiers(self):
        self.refuse(receipt(limit_ids=['limit.unknown']), 'unknown limit.unknown')
        for name in evidence_schema.FIELDS:
            record = receipt()
            del record[name]
            with self.subTest(missing=name):
                self.refuse(record, f'missing {name}')
        for value in ('', '  ', None):
            self.refuse(receipt(consumer_gate=value), 'consumer_gate')
        for value in (float('nan'), float('inf'), float('-inf')):
            self.refuse(receipt(metrics=dict(gain=value)), 'finite')
            self.refuse(receipt(extra=[dict(deep=value)]), 'finite')
        for value in (True, '1', None, 10**400, [0, 1], dict(lower=2, upper=1), dict(lower=0)):
            with self.subTest(metric=value):
                self.refuse(receipt(metrics=dict(gain=value)), 'metrics.gain')
        for version in (2, 1.0, True):
            self.refuse(receipt(schema_version=version), 'schema_version')
        self.refuse([], 'expected an object')
        with self.assertRaisesRegex(ValueError, 'limits object'):
            evidence_schema.validate_receipt(receipt(), {})

    def test_default_registry_is_the_shipped_one(self):
        evidence_schema.validate_receipt(receipt(limit_ids=['limit.metal-fill']))
        with self.assertRaisesRegex(ValueError, 'unknown limit.first-lvs'):
            evidence_schema.validate_receipt(receipt())

class CommandTests(Scratch):
    def status(self, *argv):
        self.errors, self.output = io.StringIO(), io.StringIO()
        with redirect_stderr(self.errors), redirect_stdout(self.output):
            try:
                return cli.main(list(map(str, argv)))
            except SystemExit as error:
                return error.code

    def test_script_runs_outside_the_checkout(self):
        for argv, expected in ((['capabilities', '--check'], 0), (['validate-receipt', 'absent.json'], 3), ([], 2)):
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/zpdk45_cli.py'), *argv],
                                    cwd=self.root, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, expected, result.stderr)

    def test_budget(self):
        for status, expected in (('pass', 0), ('fail', 1)):
            report = dict(status=dict(v50=status))
            output = io.TextIOWrapper(io.BytesIO())
            with patch.object(gate, 'budget_report', return_value=report), patch.object(sys, 'stdout', output):
                self.assertEqual(cli.main(['budget', '--enforce', '--stage', 'v50']), expected)
                self.assertEqual(cli.main(['budget']), 0)
        self.assertEqual(self.status('budget', '--enforce'), 2)
        self.assertEqual(self.status('budget', '--stage', 'v50'), 2)
        with patch.object(gate, 'budget_report', side_effect=ValueError('Symlink in budget input')):
            self.assertEqual(self.status('budget'), 3)

    def test_capabilities(self):
        self.assertEqual(self.status('capabilities'), 0)
        self.assertEqual(self.status('capabilities', '--check'), 0)
        with patch.object(cli, 'ROOT', self.root):
            self.assertEqual(self.status('capabilities', '--check'), 3)
            self.write('models/capabilities.json', json.dumps(registry()))
            self.assertEqual(self.status('capabilities', '--check'), 3)
            self.write('docs/limits.md', LIMITS)
            self.assertEqual(self.status('capabilities', '--check'), 0)
            self.write('docs/limits.md', LIMITS + '## Unlisted\n')
            self.assertEqual(self.status('capabilities', '--check'), 1)
            self.assertEqual(json.loads(self.output.getvalue()),
                             dict(missing_limit_ids=[], registry_errors=[], unmapped_limit_sections=['Unlisted']))

    def test_validate_receipt(self):
        path = self.write('receipt.json', json.dumps(receipt(limit_ids=['limit.metal-fill'])))
        self.assertEqual(self.status('validate-receipt', path), 0)
        for text, diagnostic in ((json.dumps(receipt(verdict='WARN', limit_ids=[])), 'verdict: expected one of'),
            (json.dumps(receipt(limit_ids=[], consumer_gate=' ')), 'consumer_gate'), (json.dumps(receipt(
                    limit_ids=['limit.nowhere'])), 'unknown limit.nowhere'), (json.dumps(receipt(limit_ids=[],
                    verdict='FAIL')), 'levers'), ('{', 'receipt: invalid JSON (Expecting property name'),
            ('{"a":1,"a":1}', "receipt: invalid JSON (duplicate key 'a'"),
            ('{"a":NaN}', 'receipt: invalid JSON (non-standard constant NaN'),
            ('', 'receipt: invalid JSON (Expecting value')):
            path.write_text(text)
            with self.subTest(diagnostic=diagnostic):
                self.assertEqual(self.status('validate-receipt', path), 2, text)
                self.assertIn('Receipt refused: ', self.errors.getvalue())
                self.assertIn(diagnostic, self.errors.getvalue())
        pipe = self.root / 'pipe'
        os.mkfifo(pipe)
        for unreadable in (self.root / 'absent.json', self.root, pipe):
            self.assertEqual(self.status('validate-receipt', unreadable), 3)

    def test_supplied_paths_refuse_parent_components_and_links(self):
        marker = self.root / 'ran'
        self.write('real/receipt.json', json.dumps(receipt(limit_ids=['limit.metal-fill'])))
        self.write('real/bundle/verify.py', f'open({str(marker)!r}, "w").close()\n')
        (self.root / 'link').symlink_to(self.root / 'real')
        (self.root / 'real/alias.json').symlink_to('receipt.json')
        for command, name in (('validate-receipt', 'receipt.json'), ('verify-bundle', 'bundle')):
            for path, message in ((self.root / 'real/bundle/..' / name, 'must not contain ".."'),
                                  (self.root / 'link' / name, 'Not a directory')):
                with self.subTest(command=command, path=path):
                    self.assertEqual(self.status(command, path), 3)
                    self.assertIn(message, self.errors.getvalue())
        self.assertEqual(self.status('validate-receipt', self.root / 'real/alias.json'), 3)
        self.assertIn('symbolic links', self.errors.getvalue())
        self.assertFalse(marker.exists())
        self.assertEqual(self.status('validate-receipt', self.root / 'real/receipt.json'), 0)
        self.assertEqual(self.status('verify-bundle', self.root / 'real/bundle'), 0)

    def bundle(self, source):
        return self.write('bundle/verify.py', source).parent

    def test_verify_bundle_runs_in_a_clean_environment(self):
        bundle = self.bundle('import os, sys\n' 'from pathlib import Path\n'
            "assert os.environ['PYTHONPATH'] == ''\n" "assert 'ZPDK45_MARKER' not in os.environ\n"
            "assert Path.cwd() == Path(__file__).resolve().parent\n" f'assert {str(ROOT)!r} not in sys.path\n')
        with patch.dict(os.environ, PYTHONPATH=str(ROOT), ZPDK45_MARKER='set'):
            self.assertEqual(self.status('verify-bundle', bundle), 0)
        self.bundle('raise SystemExit(7)\n')
        self.assertEqual(self.status('verify-bundle', bundle), 1)
        self.assertIn('verify.py refused the bundle with status 7\n', self.errors.getvalue())

    def test_verify_bundle_runs_a_private_copy_of_the_checked_bytes(self):
        outside = self.write('outside.txt', 'swapped')
        record, temporary = self.root / 'record', self.root / 'temporary'
        temporary.mkdir()
        bundle = self.bundle('import json, os\n' 'from pathlib import Path\n' 'import helper\n'
            "assert helper.VALUE == 'checked'\n" "assert not Path('data/value.txt').is_symlink()\n"
            "assert Path('data/value.txt').read_text() == 'checked'\n"
            f'Path({str(record)!r}).write_text(json.dumps([os.getcwd(), os.stat(".").st_mode]))\n')
        self.write('bundle/helper.py', "VALUE = 'checked'\n")
        value = self.write('bundle/data/value.txt', 'checked')
        copy_bundle = cli._snapshot

        def change_after_copying(directory, target):
            size = copy_bundle(directory, target)
            self.write('bundle/helper.py', "VALUE = 'swapped'\n")
            value.unlink()
            value.symlink_to(outside)
            bundle.rename(self.root / 'checked')
            self.bundle('raise SystemExit(7)\n')
            return size
        with patch.object(cli.tempfile, 'tempdir', str(temporary)):
            with patch.object(cli, '_snapshot', change_after_copying):
                self.assertEqual(self.status('verify-bundle', bundle), 0, self.errors.getvalue())
            cwd, mode = json.loads(record.read_text())
            self.assertEqual((Path(cwd).parent, stat.S_IMODE(mode)), (temporary, 0o700))
            self.assertEqual(list(temporary.iterdir()), [])
            # A new run copies the replacement, so the mutation above was a real one.
            self.assertEqual(self.status('verify-bundle', bundle), 1)
            self.assertIn('status 7', self.errors.getvalue())
            self.assertEqual(list(temporary.iterdir()), [])

    def test_verify_bundle_refuses_a_link_swapped_in_during_the_copy(self):
        marker = self.root / 'ran'
        outside = self.write('outside.txt', 'swapped')
        bundle = self.bundle(f'open({str(marker)!r}, "w").close()\n')
        value = self.write('bundle/value.txt', 'checked')
        listdir = os.listdir
        def swap_after_listing(directory):
            names = listdir(directory)
            if 'value.txt' in names:
                value.unlink()
                value.symlink_to(outside)
            return names
        with patch.object(cli.os, 'listdir', swap_after_listing):
            self.assertEqual(self.status('verify-bundle', bundle), 1)
        self.assertIn('neither a file nor a directory: value.txt', self.errors.getvalue())
        value.unlink()
        os.mkfifo(value)
        self.assertEqual(self.status('verify-bundle', bundle), 1)
        self.assertIn('neither a file nor a directory: value.txt', self.errors.getvalue())
        self.assertFalse(marker.exists())

    def test_verify_bundle_snapshot_stays_outside_the_bundle(self):
        # The temporary directory is the bundle itself, a folder in it, or a link to it.
        code = ('import os, sys\n'
                'print(42)\n'
                f"sys.exit(9 if os.environ.get('TMPDIR', '').startswith({str(self.root / 'bundle')!r}) else 0)\n")
        bundle = self.bundle(code)
        (bundle / 'inner').mkdir()
        (self.root / 'link').symlink_to(bundle, target_is_directory=True)
        names = sorted(path.name for path in bundle.iterdir())
        for temporary in (bundle, bundle / 'inner', self.root / 'link'):
            with self.subTest(temporary=temporary):
                with patch.dict(os.environ, TMPDIR=str(temporary)), patch.object(tempfile, 'tempdir', None):
                    self.assertEqual(self.status('verify-bundle', bundle), 0, self.errors.getvalue())
                self.assertEqual(self.output.getvalue(), f'Bundle verified: {len(code)} bytes\n')
                self.assertEqual(sorted(path.name for path in bundle.iterdir()), names)
        # Defense in depth: a snapshot target inside the bundle is not copied into itself.
        target = bundle / 'snapshot'
        target.mkdir()
        with cli._directory(bundle, bundle) as directory:
            self.assertEqual(cli._snapshot(directory, target), len(code))
        self.assertEqual(sorted(path.name for path in target.rglob('*')), ['inner', 'verify.py'])

    def test_verify_bundle_size_and_entries(self):
        marker = self.root / 'ran'
        bundle = self.bundle(f'open({str(marker)!r}, "w").close()\n')
        padding = 51_200 - (bundle / 'verify.py').stat().st_size
        self.write('bundle/data/padding', b'x' * (padding - 1))
        self.assertEqual(self.status('verify-bundle', bundle), 0)
        self.assertEqual(self.output.getvalue(), 'Bundle verified: 51199 bytes\n')
        marker.unlink()
        self.write('bundle/data/padding', b'x' * padding)
        self.assertEqual(self.status('verify-bundle', bundle), 1)
        self.assertIn('at least 51200 bytes; it must be smaller than 51200', self.errors.getvalue())
        self.assertFalse(marker.exists())
        (bundle / 'data/padding').unlink()
        (bundle / 'data/link').symlink_to(self.root)
        self.assertEqual(self.status('verify-bundle', bundle), 1)
        self.assertIn('neither a file nor a directory: link', self.errors.getvalue())
        self.assertFalse(marker.exists())
        for missing in (self.root / 'absent', self.root, bundle / 'verify.py'):
            self.assertEqual(self.status('verify-bundle', missing), 3)

    def test_verify_bundle_stops_at_the_time_limit(self):
        bundle = self.bundle('import time\ntime.sleep(60)\n')
        start = time.monotonic()
        self.assertEqual(self.status('verify-bundle', bundle, '--timeout', '0.5'), 1)
        self.assertEqual(self.errors.getvalue(), 'verify.py exceeded 0.5 seconds\n')
        self.assertLess(time.monotonic() - start, 30)
        for invalid in ('0', '-1', 'nan', 'inf'):
            self.assertEqual(self.status('verify-bundle', bundle, '--timeout', invalid), 2)
