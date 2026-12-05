# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check release invalidation and the ledger's checkout and CLI boundaries."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.status_inputs import GIT_ATTRIBUTES
from tools import artifact_ledger as ledger


ROOT = ledger.ROOT
ARCHITECTURE = 'generators/digital/stdcells/architecture.json'
BENCH = 'generators/digital/power/bench.py'
PASSIVE = 'models/passive/generate.py'
TT_TARGETS = 'checks/models/tt_targets.expected.json'
SEAL_TABLE = 'generators/digital/liberty/characterize/shipped_inputs.py'
RESEAL_ORDER = [
    'stdcell_timing', 'sram_core_and_a2', 'pdk_install', 'stdcell_power', 'clkbuf_handoff',
    'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure', 'release_status',
]


def cli(*args, seed='1', direct=False, cwd=ROOT):
    entry = [str(ROOT/'tools/artifact_ledger.py')] if direct else ['-m', 'tools.artifact_ledger']
    return subprocess.run(
        [sys.executable, '-B', *entry, *args], cwd=cwd,
        env={**os.environ, 'PYTHONHASHSEED': seed, 'PYTHONPATH': ''}, capture_output=True, check=False,
    )


def seed_checkout(root):
    paths = set(ledger.SRAM_BINDING_PATHS)
    paths.update(f'{ledger.POWER_DIR}/{name}' for name in ledger.POWER_BINDING_MODULES)
    for producers in ledger.PRODUCERS.values():
        paths.update(producers)
    for spec in ledger.ARTIFACTS:
        for path in (*spec.receipt_paths, *spec.input_globs, *spec.seal_tables):
            if (ROOT/path).is_file():
                paths.add(path)
            elif path.endswith('/**') and '/' not in path[:-3]:
                (root/path[:-3]).mkdir(exist_ok=True)
    for path in paths:
        target = root/path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    for path in (f'{ledger.POWER_DIR}/record.py', 'checks/status_inputs.py', '.gitignore'):
        (root/path).write_bytes((ROOT/path).read_bytes())
    if (ROOT/GIT_ATTRIBUTES).is_file():
        (root/GIT_ATTRIBUTES).write_bytes((ROOT/GIT_ATTRIBUTES).read_bytes())


class ArtifactLedgerTests(unittest.TestCase):
    def test_live_ledger(self):
        result = ledger.verify_ledger(ROOT)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual([spec['name'] for spec in result['artifacts']], RESEAL_ORDER)
        with self.assertRaises(FrozenInstanceError):
            ledger.ARTIFACTS[0].name = 'different'

    def test_v21_producers_are_audited(self):
        names = ('checks/lvs/power_erc.py', 'checks/models/qualification_matrix.py', 'checks/pex/kelvin.py',
                 'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py', 'tools/v21_interop_closure.py')
        self.assertTrue(set(names) <= set(ledger.PRODUCERS['release_status']))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            (root/'unmapped_dependency.py').touch()
            ordered = ledger._topological_order(ledger.ARTIFACTS)
            for name in names:
                with self.subTest(name=name):
                    producer = root/name
                    producer.write_text('import unmapped_dependency\n', encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'release_status: .*unmapped_dependency.py'):
                        ledger._verify_imports(root, ordered)
                    producer.write_bytes(b'')

    def test_v21_source_changes_affect_expected_seals(self):
        status_only = ('checks/lvs/power_erc.py', 'checks/models/qualification_matrix.py',
                       'checks/models/qualification_matrix.json', 'checks/run_all.py',
                       'tools/_receipt_io.py', 'tools/v21_interop_closure.py',
                       'tools/v22_fast_characterization.py', 'tools/v22_sram_tile_invariance.py')
        for path in status_only:
            with self.subTest(path=path):
                result = ledger.affected_artifacts([path])
                self.assertEqual(result['direct'], ['release_status'])
                self.assertEqual(result['transitive'], [])
                self.assertEqual(result['reseal_order'], ['release_status'])
        for path in ('checks/pex/kelvin.py', 'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py'):
            with self.subTest(path=path):
                result = ledger.affected_artifacts([path])
                self.assertEqual(result['direct'], ['sram_core_and_a2', 'pdk_install', 'release_status'])
                self.assertEqual(result['transitive'],
                                 ['clkbuf_handoff', 'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure'])
        for path in (SEAL_TABLE, 'generators/sram/contract.py'):
            with self.subTest(path=path):
                result = ledger.affected_artifacts([path])
                self.assertIs(result['requires_equivalence_proof'], True)
                self.assertEqual(result['seal_table_warnings'], [path])

    def test_direct_verify_matches_module_with_both_seeds(self):
        expected = cli('verify')
        self.assertEqual(expected.returncode, 0, expected.stderr)
        with TemporaryDirectory() as directory:
            for seed in ('1', '42'):
                for direct in (True, False):
                    with self.subTest(seed=seed, direct=direct):
                        result = cli('verify', seed=seed, direct=direct, cwd=directory if direct else ROOT)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, expected.stdout)

    def test_intended_checkout_precedes_another_checkout_on_pythonpath(self):
        modules = ('checks/run_all.py', 'checks/models/noise/verify_source.py')
        script = """
from pathlib import Path
import runpy
import sys

entry = Path(sys.argv[1])
root = entry.parents[1]
assert sys.path.index(sys.argv[2]) < sys.path.index(str(root))
namespace = runpy.run_path(str(entry))
if entry.name == 'artifact_ledger.py':
    assert namespace['main'](['verify']) == 0
from checks import run_all
from checks.models.noise import verify_source
assert Path(run_all.__file__).resolve() == root/'checks/run_all.py'
assert Path(verify_source.__file__).resolve() == root/'checks/models/noise/verify_source.py'
"""
        with TemporaryDirectory() as directory:
            other = Path(directory)/'other-checkout'
            for name in modules:
                decoy = other/name
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text('raise AssertionError("imported another checkout")\n', encoding='utf-8')
            for entry in ('artifact_ledger.py', 'v21_interop_closure.py'):
                with self.subTest(entry=entry):
                    result = subprocess.run(
                        [sys.executable, '-B', '-c', script, str(ROOT/'tools'/entry), str(other)],
                        cwd=directory, env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (other, ROOT)))},
                        capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))

    def test_standard_cell_geometry_reseal_impact(self):
        result = ledger.affected_artifacts([ARCHITECTURE])
        self.assertEqual(result['changed_files'], [ARCHITECTURE])
        self.assertEqual(result['direct'],
                         ['stdcell_timing', 'sram_core_and_a2', 'pdk_install', 'stdcell_power', 'release_status'])
        self.assertEqual(result['transitive'], ['clkbuf_handoff', 'clkbuf_power', 'sram_ctrl_spef',
                                               'routed_power_closure'])
        self.assertEqual(result['seal_table_warnings'], [])
        self.assertIs(result['requires_equivalence_proof'], False)

    def test_geometry_reseals_timing_and_sram_before_install(self):
        self.assertEqual(ledger.affected_artifacts([ARCHITECTURE])['reseal_order'], RESEAL_ORDER)

    def test_timing_bench_reseals_timing_before_install(self):
        order = ledger.affected_artifacts(['generators/digital/liberty/bench.py'])['reseal_order']
        self.assertLess(order.index('stdcell_timing'), order.index('pdk_install'))

    def test_sram_release_tool_reseals_sram_before_install(self):
        result = ledger.affected_artifacts(['tools/sram_a2_release.py'])
        self.assertEqual(result['direct'], ['sram_core_and_a2', 'release_status'])
        self.assertIn('pdk_install', result['transitive'])
        order = result['reseal_order']
        self.assertLess(order.index('sram_core_and_a2'), order.index('pdk_install'))

    def test_power_bench_change_stays_on_the_power_side(self):
        result = ledger.affected_artifacts([BENCH])
        self.assertEqual(result['direct'], ['stdcell_power', 'clkbuf_power', 'release_status'])
        self.assertEqual(result['transitive'], ['routed_power_closure'])
        self.assertEqual(result['reseal_order'],
                         ['stdcell_power', 'clkbuf_power', 'routed_power_closure', 'release_status'])

    def test_shared_sources_directly_invalidate_each_consumer(self):
        cases = (
            ('generators/digital/liberty/config.py', ['stdcell_timing', 'sram_core_and_a2', 'pdk_install']),
            ('generators/pcells/mos.py', ['stdcell_timing', 'sram_core_and_a2', 'pdk_install']),
            ('generators/digital/power/inventory.py', ['stdcell_power', 'clkbuf_power']),
            ('generators/digital/power/liberty/tables.py', ['stdcell_power', 'clkbuf_power']),
            ('checks/digital/sram_ctrl/physical.py', ['clkbuf_handoff', 'sram_ctrl_spef']),
            ('checks/digital/sram_ctrl/routed_power.py', ['clkbuf_handoff', 'sram_ctrl_spef', 'routed_power_closure']),
            ('generators/digital/rcx/routed.py', ['clkbuf_handoff', 'sram_ctrl_spef']),
            ('checks/common.py', ['stdcell_timing', 'sram_core_and_a2', 'pdk_install']),
            ('checks/status_inputs.py', ['sram_core_and_a2', 'pdk_install']),
            ('tests/test_sram_abstract.py', ['sram_core_and_a2', 'pdk_install']),
        )
        for path, direct in cases:
            with self.subTest(path=path):
                self.assertEqual(ledger.affected_artifacts([path])['direct'], [*direct, 'release_status'])

    def test_install_licences_match_notice_impact(self):
        notice = ledger.affected_artifacts(['NOTICE'])
        self.assertEqual(notice['direct'], ['pdk_install', 'release_status'])
        self.assertEqual(notice['transitive'],
                         ['clkbuf_handoff', 'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure'])
        for path in ('LICENSE', 'LICENSES/Apache-2.0.txt'):
            with self.subTest(path=path):
                self.assertEqual(ledger.affected_artifacts([path]), {**notice, 'changed_files': [path]})

    def test_kit_covers_static_copy_sources(self):
        copy_anchors = {
            'checks/pex/post_sim/check.py', 'examples/analog/ldo/bench.py',
            'generators/pex/layout_ports.py', 'generators/pex/layout_rc.py', 'generators/pex/thkox.py',
        }
        components = json.loads((ROOT/'tech/kit.json').read_bytes())['components']
        paths = {path for group in components if group.get('required') and copy_anchors.intersection(group['files'])
                 for path in group['installed']}
        paths.update(('examples/analog/hvt_inverter/inv_svt.cdl', 'examples/analog/hvt_inverter/inv_hvt.cdl',
                      'generators/inductor/geometry.py', 'generators/pex/__init__.py', 'generators/pex/rules.py',
                      'env/python_requirement.py'))
        for directory in ('tech', 'devices', 'devices/hvt', 'devices/thkox', 'generators/pcells'):
            paths.update(path.relative_to(ROOT).as_posix() for path in (ROOT/directory).iterdir()
                         if path.suffix in ('.json', '.py'))
        paths.update(path.relative_to(ROOT).as_posix() for path in (ROOT/'LICENSES').rglob('*') if path.is_file())
        self.assertIn('tests/test_ldo_conditions.py', paths)
        for path in sorted(paths):
            with self.subTest(path=path):
                self.assertTrue((ROOT/path).is_file())
                self.assertIn('pdk_install', ledger.affected_artifacts([path])['direct'])

    def test_release_status_covers_environment_tree(self):
        for path in ('env/lock.py', 'env/Containerfile', 'env/future/settings.toml'):
            with self.subTest(path=path):
                self.assertIn('release_status', ledger.affected_artifacts([path])['direct'])

    def test_source_only_targets_affect_release_status_only(self):
        plan = ledger.affected_artifacts([TT_TARGETS])
        self.assertEqual(plan['direct'], ['release_status'])
        self.assertEqual(plan['transitive'], [])
        self.assertEqual(plan['reseal_order'], ['release_status'])

    def test_status_audit_follows_live_selectors(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            private_dir = 'contributor-notes'
            selector = f'{private_dir}/model-measurement.json'
            (root/private_dir).mkdir()
            (root/selector).write_text('{}\n', encoding='utf-8')
            with (root/GIT_ATTRIBUTES).open('a', encoding='utf-8') as attributes:
                attributes.write(f'/{private_dir}/ export-ignore\n')
            status = root/'checks/status_inputs.py'
            original = status.read_text(encoding='utf-8')
            self.assertEqual(ledger.verify_ledger(root)['status'], 'ok')

            for before, after in (
                (repr(TT_TARGETS), repr(selector)),
                ("'models', 'sources', 'tech'", f"'models', {selector!r}, 'sources', 'tech'"),
            ):
                with self.subTest(before=before):
                    self.assertIn(before, original)
                    status.write_text(original.replace(before, after), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, f'release_status: unmapped live status input {selector}'):
                        ledger.verify_ledger(root)

    def test_sram_covers_the_bit_tile_and_technology_inputs(self):
        paths = ('examples/sram/bit/bench.py', 'examples/sram/tile/layout.py', 'tech/layers.json',
                 'tech/rules.json', 'tech/stack.json', 'tech/kit.json', 'tech/hvt.json', 'tech/thkox.json')
        for path in paths:
            with self.subTest(path=path):
                self.assertIn('sram_core_and_a2', ledger.affected_artifacts([path])['direct'])
        self.assertIn('pdk_install', ledger.affected_artifacts(['tech/rules.json'])['direct'])

    def test_routed_spef_reader_reaches_power_closure_and_status(self):
        result = ledger.affected_artifacts(['checks/digital/routed_spef/reader.py'])
        self.assertEqual(result['direct'], ['clkbuf_handoff', 'sram_ctrl_spef', 'release_status'])
        self.assertEqual(result['transitive'], ['clkbuf_power', 'routed_power_closure'])
        self.assertEqual(result['reseal_order'],
                         ['clkbuf_handoff', 'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure', 'release_status'])

    def test_flow_receipt_inputs_reach_routed_power_and_release_status(self):
        for path in ('env/digital_tools.py', 'env/install_tools.py', 'sources/openroad-orfs-26Q2.json',
                     'tools/zpdk45_flow.py'):
            with self.subTest(path=path):
                self.assertTrue((ROOT/path).is_file())
                plan = ledger.affected_artifacts([path])
                self.assertIn('sram_ctrl_spef', plan['direct'])
                self.assertIn('routed_power_closure', plan['transitive'])
                self.assertEqual(plan['reseal_order'][-3:],
                                 ['sram_ctrl_spef', 'routed_power_closure', 'release_status'])

    def test_globs_match_checkout_path_components(self):
        new_nested = 'generators/digital/power/liberty/nested/module.py'
        self.assertEqual(ledger.affected_artifacts([new_nested])['reseal_order'], ['release_status'])
        new_module = 'generators/digital/power/liberty/module.py'
        self.assertEqual(ledger.affected_artifacts([new_module])['direct'], ['stdcell_power', 'release_status'])
        self.assertEqual(
            ledger.affected_artifacts(['generators/sram/timing/nested/module.py'])['direct'],
            ['sram_core_and_a2', 'release_status'],
        )

    def test_seal_table_change_requires_equivalence_proof(self):
        cases = (
            (SEAL_TABLE, 'stdcell_timing'),
            ('generators/sram/contract.py', 'sram_core_and_a2'),
        )
        for path, artifact in cases:
            with self.subTest(path=path):
                result = ledger.affected_artifacts([path])
                self.assertEqual(result['seal_table_warnings'], [path])
                self.assertIs(result['requires_equivalence_proof'], True)
                self.assertIn(artifact, result['direct'])

    def test_doc_changes_and_duplicate_paths(self):
        private_doc = 'contributor-notes/foo.md'
        result = ledger.affected_artifacts([private_doc, Path('./README.md'), 'README.md'])
        self.assertEqual(result, dict(changed_files=['README.md', private_doc], direct=['release_status'],
                                     transitive=[], reseal_order=['release_status'], seal_table_warnings=[],
                                     requires_equivalence_proof=False))
        outputs = ledger.affected_artifacts([private_doc, 'docs/status.md', 'docs/status.inputs.toml'])
        self.assertEqual(outputs['reseal_order'], [])

    def test_cycle_is_refused(self):
        install, *others = ledger.ARTIFACTS
        cyclic = replace(install, depends_on=('release_status',))
        with patch.object(ledger, 'ARTIFACTS', (cyclic, *others)):
            with self.assertRaisesRegex(ValueError, 'dependency cycle'):
                ledger.verify_ledger(ROOT)
            with self.assertRaisesRegex(ValueError, 'dependency cycle'):
                ledger.affected_artifacts([])

    def test_unknown_dependency_is_refused(self):
        install, *others = ledger.ARTIFACTS
        with patch.object(ledger, 'ARTIFACTS', (replace(install, depends_on=('unknown',)), *others)):
            with self.assertRaisesRegex(ValueError, 'pdk_install: unknown dependency unknown'):
                ledger.verify_ledger(ROOT)

    def test_missing_concrete_path_is_refused(self):
        install, *others = ledger.ARTIFACTS
        edited = replace(install, input_globs=(*install.input_globs, 'tech/missing.json'))
        with patch.object(ledger, 'ARTIFACTS', (edited, *others)):
            with self.assertRaisesRegex(ValueError, 'pdk_install: missing tech/missing.json'):
                ledger.verify_ledger(ROOT)

    def test_export_without_git_attributes_passes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            (root/GIT_ATTRIBUTES).unlink(missing_ok=True)
            self.assertEqual(ledger.verify_ledger(root)['status'], 'ok')

    def test_export_with_dangling_git_attributes_is_refused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            attributes = root/GIT_ATTRIBUTES
            attributes.unlink(missing_ok=True)
            attributes.symlink_to('nonexistent-target')
            with self.assertRaisesRegex(ValueError, 'release_status: expected a regular file'):
                ledger.verify_ledger(root)

    def test_export_without_reuse_manifest_is_refused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            (root/GIT_ATTRIBUTES).unlink(missing_ok=True)
            (root/'REUSE.toml').unlink()
            with self.assertRaisesRegex(ValueError, r'^release_status: missing REUSE\.toml$'):
                ledger.verify_ledger(root)

    def test_sram_standard_cell_binding_must_be_covered(self):
        artifacts = tuple(
            replace(spec, input_globs=tuple(p for p in spec.input_globs if p != 'generators/digital/stdcells/**'))
            if spec.name == 'sram_core_and_a2' else spec for spec in ledger.ARTIFACTS
        )
        with patch.object(ledger, 'ARTIFACTS', artifacts):
            with self.assertRaisesRegex(ValueError, 'unmapped live binding input .*stdcells/generate.py'):
                ledger.verify_ledger(ROOT)

    def test_ledger_must_cover_the_power_binding_files(self):
        artifacts = tuple(
            replace(spec, input_globs=tuple(p for p in spec.input_globs if p != ledger.POWER_SOURCES))
            if spec.name == 'stdcell_power' else spec for spec in ledger.ARTIFACTS
        )
        with patch.object(ledger, 'ARTIFACTS', artifacts):
            with self.assertRaisesRegex(ValueError, 'unmapped live binding input .*power/__init__.py'):
                ledger.verify_ledger(ROOT)

    def test_unmapped_live_power_module_and_selector_change_are_refused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            record = root/ledger.POWER_DIR/'record.py'
            code = record.read_text(encoding='utf-8')
            ledger.verify_ledger(root)
            extra = record.with_name('unmapped.py')
            extra.touch()
            with self.assertRaisesRegex(ValueError, 'power binding inventory drift.*unmapped.py'):
                ledger.verify_ledger(root)
            extra.unlink()
            record.write_text(code.replace(".glob('*.py')", ".rglob('*.py')"), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'live source selector changed'):
                ledger.verify_ledger(root)

    def test_transitive_import_audit_requires_own_or_ancestor_coverage(self):
        initializer = 'tools/ledger_fixture/__init__.py'
        middle = 'tools/ledger_fixture/middle.py'
        leaf = 'tools/ledger_fixture/leaf.py'
        sources = {
            'checks/liberty/power/clkbuf.py': 'def load():\n    from tools import ledger_fixture\n',
            initializer: 'from . import middle\n',
            middle: 'import tools.ledger_fixture.leaf as dependency\n',
            leaf: 'from ..ledger_fixture import middle\nraise AssertionError("audit executed source")\n',
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            (root/initializer).parent.mkdir()
            for path, source in sources.items():
                (root/path).write_text(source, encoding='utf-8')

            # Release status is a descendant. Its coverage cannot satisfy CLKBUF power.
            for own, ancestor, missing in (
                ((middle,), (leaf,), initializer),
                ((initializer, middle), (), leaf),
                ((initializer, middle), (leaf,), None),
            ):
                additions = {'clkbuf_power': own, 'pdk_install': ancestor, 'release_status': (leaf,)}
                artifacts = tuple(replace(spec, input_globs=(*spec.input_globs, *additions.get(spec.name, ())))
                                  for spec in ledger.ARTIFACTS)
                with self.subTest(missing=missing), patch.object(ledger, 'ARTIFACTS', artifacts):
                    if missing:
                        with self.assertRaises(ValueError) as caught:
                            ledger.verify_ledger(root)
                        self.assertIn(f'clkbuf_power: unmapped producer or repository import {missing}',
                                      str(caught.exception))
                    else:
                        self.assertEqual(ledger.verify_ledger(root)['status'], 'ok')

    def test_verify_cli_prints_json_and_reports_checkout_errors(self):
        result = cli('verify')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'ok')
        errors, output = StringIO(), StringIO()
        with TemporaryDirectory() as directory, patch.object(ledger, 'ROOT', Path(directory)):
            with redirect_stderr(errors), redirect_stdout(output):
                self.assertEqual(ledger.main(['verify']), 2)
        self.assertIn('stdcell_timing: missing', errors.getvalue())
        self.assertEqual(output.getvalue(), '')

    def test_live_passive_generator_import_must_be_covered(self):
        self.assertIn('pdk_install', ledger.affected_artifacts([PASSIVE])['direct'])
        siblings = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT/'models/passive').glob('*.py')
                          if path.relative_to(ROOT).as_posix() != PASSIVE)
        artifacts = []
        for spec in ledger.ARTIFACTS:
            if spec.name in ('pdk_install', 'sram_core_and_a2'):
                globs = tuple(pattern for pattern in spec.input_globs if not ledger._matches(PASSIVE, pattern))
                spec = replace(spec, input_globs=(*globs, *siblings))
            artifacts.append(spec)
        with patch.object(ledger, 'ARTIFACTS', tuple(artifacts)):
            with self.assertRaisesRegex(ValueError, f'pdk_install: unmapped producer or repository import {PASSIVE}'):
                ledger.verify_ledger(ROOT)

    def test_live_a2_runtime_qualifier_must_be_covered(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            qualifier = root/'tools/sram_a2_release.py'
            original = (ROOT/qualifier.relative_to(root)).read_text(encoding='utf-8')
            qualifier.write_text(original, encoding='utf-8')
            self.assertEqual(ledger.verify_ledger(root)['status'], 'ok')
            alternate = 'tools.alternate_qualifier'
            (root/'tools/alternate_qualifier.py').write_text('raise AssertionError("executed qualifier")\n',
                                                           encoding='utf-8')
            qualifier.write_text(original.replace('checks.sram.timing.check', alternate), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, r'sram_core_and_a2: .*tools/alternate_qualifier.py'):
                ledger.verify_ledger(root)

    def test_imports_discover_new_packages_bare_env_modules_and_mapping_defaults(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_checkout(root)
            producer = root/'checks/liberty/power/clkbuf.py'
            (root/'extra_package').mkdir()
            imports = ('extra_package/qualifier.py', 'extra_module.py', 'env/extra_helper.py',
                       'checks/liberty/power/relative_qualifier.py')
            for path in imports:
                (root/path).touch()
            # Give the new top-level entries coverage for the full-tests status row only.
            *others, status = ledger.ARTIFACTS
            status = replace(status, input_globs=(*status.input_globs, 'extra_package/**', 'extra_module.py'))
            producer.write_text(
                'import importlib as loader\n'
                'from pathlib import Path\nimport sys\nsys.path.insert(0, str(Path("env")))\n'
                'import extra_helper\n'
                'ALTERNATE = "extra_package.qualifier"\n'
                'NAMES = {"alternate": ALTERNATE}\n'
                'def qualify(kind, default="extra_module"):\n'
                '    return loader.import_module(name=NAMES.get(kind, default))\n'
                'def relative():\n'
                '    return loader.import_module(".relative_qualifier", __package__)\n',
                encoding='utf-8',
            )
            with patch.object(ledger, 'ARTIFACTS', (*others, status)), self.assertRaises(ValueError) as caught:
                ledger.verify_ledger(root)
            for path in imports:
                self.assertIn(f'clkbuf_power: unmapped producer or repository import {path}', str(caught.exception))

    def test_missing_producer_reports_cli_error(self):
        producers = {name: paths for name, paths in ledger.PRODUCERS.items() if name != 'pdk_install'}
        errors, output = StringIO(), StringIO()
        with patch.object(ledger, 'PRODUCERS', producers), redirect_stderr(errors), redirect_stdout(output):
            self.assertEqual(ledger.main(['verify']), 2)
        self.assertIn('pdk_install: no registered artifact producers', errors.getvalue())
        self.assertEqual(output.getvalue(), '')

    def test_cli_json_is_identical_across_hash_seeds(self):
        args = ('affected', '--json', '--files', SEAL_TABLE, ARCHITECTURE, BENCH, BENCH)
        first, second = cli(*args, seed='1'), cli(*args, seed='42')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(json.loads(first.stdout), ledger.affected_artifacts([SEAL_TABLE, ARCHITECTURE, BENCH]))

    def test_git_range_uses_nul_paths_and_reports_both_sides_of_a_rename(self):
        paths = [ARCHITECTURE, 'docs/new file\nname.md']
        payload = b''.join(os.fsencode(path) + b'\0' for path in paths)
        output = StringIO()
        process = subprocess.CompletedProcess([], 0, payload, b'')
        with patch.object(ledger.subprocess, 'run', return_value=process) as git:
            with redirect_stdout(output):
                self.assertEqual(ledger.main(['affected', '--git-range', 'base..head']), 0)
        command, = git.call_args.args
        self.assertIn('--no-renames', command)
        self.assertIn('-z', command)
        self.assertEqual(command[-2:], ['base..head', '--'])
        self.assertEqual(git.call_args.kwargs['cwd'], ROOT)
        self.assertEqual(json.loads(output.getvalue()), ledger.affected_artifacts(paths))

    def test_cli_refuses_malformed_ranges_and_paths(self):
        for args in (('--git-range', 'base...head'), ('--files', '../outside'),
                     ('--files', r'generators\sram\contract.py')):
            with self.subTest(args=args):
                result = cli('affected', *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b'')
                self.assertIn(b'Expected', result.stderr)
