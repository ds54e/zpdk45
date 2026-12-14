# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Release 5.0 and 5.5 budget gate, capability registry, receipt rules and unified command."""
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
        result = subprocess.run([sys.executable, '-B', '-m', 'tools.code_budget_gate', '--enforce', '--stage', 'v55'],
                                cwd=ROOT, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['status']['v55'], 'pass')
        self.assertLessEqual(report['v50_checks']['tools_py_count'], 60)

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

    def release_55_exit(self):
        output = io.TextIOWrapper(io.BytesIO())
        with patch.object(gate, 'ROOT', self.root), patch.object(sys, 'stdout', output):
            code = gate.main(['--enforce', '--stage', 'v55'])
        return code, json.loads(output.buffer.getvalue())['status']['v55']

    def test_release_55_keeps_the_release_50_refusals(self):
        for number in range(60):
            self.write(f'tools/helper{number}.py', '')
        self.assertEqual(self.release_55_exit(), (0, 'pass'))
        for name, text in (('tools/helper60.py', ''), ('models/fit/v55_extra.py', ''),
            ('models/bad.py', 'import tools.stage0_x\n'), ('docs/limits.md', LIMITS + '\n## Unmapped\n')):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes() if path.exists() else None
                self.write(name, text)
                self.assertEqual(self.release_55_exit(), (1, 'fail'))
                path.unlink() if before is None else path.write_bytes(before)
                self.assertEqual(self.release_55_exit(), (0, 'pass'))
        self.bundle_fifo()
        self.assertEqual(self.release_55_exit(), (1, 'fail'))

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
        stage_counts = dict(stage0=dict(prod_loc=100, verif_loc=2), v40=dict(prod_loc=100, verif_loc=2),
                            v50=dict(prod_loc=200, verif_loc=200), v55=dict(prod_loc=200, verif_loc=200))
        for stage, totals in (('stage0', (100, 2, 0.02)), ('v40', (100, 2, 0.02)), ('v50', (200, 200, 1.0)),
                              ('v55', (200, 200, 1.0)), (None, (100, 2, 0.02))):
            with self.subTest(stage=stage):
                output = io.TextIOWrapper(io.BytesIO())
                argv = ['--enforce', '--stage', stage] if stage else ['--report']
                with patch.object(gate, 'ROOT', self.root), patch.object(sys, 'stdout', output):
                    self.assertEqual(gate.main(argv), 0)
                report = json.loads(output.buffer.getvalue())
                self.assertEqual((report['prod_loc'], report['verif_loc'], report['ratio']), totals)
                self.assertEqual(report['stage_counts'], stage_counts)
                self.assertEqual(report['status'], dict.fromkeys(stage_counts, 'pass'))
                self.assertLessEqual({'verif_loc', 'prod_loc', 'ratio', 'unpromoted_v_tools', 'per_dir_loc',
                                      'status'}, set(report))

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
