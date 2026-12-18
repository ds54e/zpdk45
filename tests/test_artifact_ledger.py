# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check release invalidation and the ledger's checkout and CLI boundaries."""
from itertools import product
from functools import cached_property
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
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
from tools import integrated_closure as closure
from tools import multicell_fast_harness as harness
from tools.strict_io import parse_strict_json

ROOT = ledger.ROOT
ARCHITECTURE = 'generators/digital/stdcells/architecture.json'
BENCH = 'generators/digital/power/bench.py'
PASSIVE = 'models/passive/generate.py'
TT_TARGETS = 'checks/models/tt_targets.expected.json'
SEAL_TABLE = 'generators/digital/liberty/characterize/shipped_inputs.py'
RESEAL_ORDER = ['stdcell_timing', 'sram_core_and_a2', 'pdk_install', 'stdcell_power', 'clkbuf_handoff',
                'clkbuf_power', 'sram_ctrl_spef', 'routed_power_closure', 'release_status']

def cli(*args, seed='1', direct=False, cwd=ROOT):
    entry = [str(ROOT/'tools/artifact_ledger.py')] if direct else ['-m', 'tools.artifact_ledger']
    return subprocess.run([sys.executable, '-B', *entry, *args], cwd=cwd,
        env={**os.environ, 'PYTHONHASHSEED': seed, 'PYTHONPATH': ''}, capture_output=True, check=False,)

def synthetic_receipt(fraction):
    """Build a characterization receipt using deterministic simulator measurements."""
    def sequential(cell, method, rising, slew, clock, load, setup, hold, *, probe):
        threshold = 10.5 if slew == 20 else 14.5
        return {'delay': 1e-11} if min(setup, hold) >= threshold else None
    measurement = dict(delay=1e-10, transition=2e-10, extended_to_full=False)
    with (patch.object(harness, 'Simulator') as simulator,
          patch.object(harness, 'measure_comb', return_value=measurement)):
        simulator.return_value.execute.return_value = 'delay = 1e-10\ntransition = 2e-10\ny_before = 1\ny_after = 0\n'
        simulator.return_value.sequential.side_effect = sequential
        comb = harness.run_combinational_suite(Path('.'), None, audit_fraction=fraction)
        seq = harness.run_sequential_suite(Path('.'), None, audit_fraction=fraction)
    return dict(schema_version=1, tool_versions={'ngspice': '44.2'}, omp_thread_limit=1,
                audit_fraction=fraction, half_window_ps=8, source_hashes=harness._source_hashes(ROOT),
                combinational=comb, sequential=seq, summary=harness._summary(comb, seq))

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

@contextmanager
def checkout():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        seed_checkout(root)
        yield root

def artifacts_without(name, pattern):
    return tuple(replace(spec, input_globs=tuple(p for p in spec.input_globs if p != pattern))
                 if spec.name == name else spec for spec in ledger.ARTIFACTS)

class SavedReceiptTests(unittest.TestCase):
    bench = 'generators/digital/liberty/bench.py'
    fast = 'tools/fast_characterization.py'
    old_fast = 'tools/v22_fast_characterization.py'

    def test_characterization_cli_and_pillar_check_legacy_hashes(self):
        receipt = synthetic_receipt(0.05)
        canonical = receipt['source_hashes']
        self.assertEqual(canonical.keys(), {self.bench, self.fast})
        legacy = {self.bench: canonical[self.bench], self.old_fast: canonical[self.fast]}
        changed = bytearray.fromhex(canonical[self.fast])
        changed[0] ^= 1
        cases = ((legacy, None), ({**legacy, self.old_fast: changed.hex()}, 'Source hash mismatch'),
                 ({**legacy, self.fast: canonical[self.fast]}, 'Invalid source hashes'),
                 ({**legacy, 'unknown': canonical[self.fast]}, 'Invalid source hashes'),
                 ({self.old_fast: canonical[self.fast]}, 'Invalid source hashes'))
        with TemporaryDirectory() as directory:
            path = Path(directory)/'receipt.json'
            for hashes, error in cases:
                raw = json.dumps(dict(receipt, source_hashes=hashes)).encode()
                path.write_bytes(raw)
                bundle = {path.name: raw}
                with self.subTest(hashes=hashes), patch.object(sys, 'argv', ['harness', '--verify', str(path)]):
                    if error is None:
                        harness.main()
                        result = closure.verify_pillar('fast_characterization', bundle, path.parent)
                        self.assertEqual(result['receipt_sha256'], closure.sram.digest(raw))
                    else:
                        with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as refused:
                            harness.main()
                        self.assertEqual(refused.exception.code, 1)
                        self.assertIn(error, stderr.getvalue())
                        with self.assertRaisesRegex(ValueError, error):
                            closure.verify_pillar('fast_characterization', bundle, path.parent)
            # A matching file at the retired path cannot mask a changed promoted file.
            root = path.parent
            for name in (self.bench, self.fast, self.old_fast):
                (root/name).parent.mkdir(parents=True, exist_ok=True)
                (root/name).write_bytes((ROOT/(self.fast if name == self.old_fast else name)).read_bytes())
            with (root/self.fast).open('ab') as stream:
                stream.write(b' ')
            with self.assertRaisesRegex(harness.EquivalenceError, 'Source hash mismatch'):
                harness.verify_sources(dict(receipt, source_hashes=legacy), root)

    def test_replay_pre_promotion_closure(self):
        names = ('analog_pex_ext', 'fast_characterization', 'integrated_closure', 'mirrored_block_closure',
                 'mirrored_flow_ir_em', 'multicell_fast_harness', 'openrcx_diagmodel', 'openrcx_rules',
                 'sram_tile_invariance', 'utility_cells')
        def block(directory):
            for name in closure.VIEWS:
                (directory/name).write_bytes(name.encode())
            return {'transistors': 10}
        with (TemporaryDirectory() as directory, patch.object(closure, 'build_diagonal_abutment_block', block),
              patch.object(closure, 'job_budget', return_value=1),
              patch.object(closure, 'build_sram_members', return_value={})):
            out = Path(directory)/'closure'
            captured = closure.capture(out)
            self.assertEqual(closure.verify(out, allow_partial=True), captured)
            audit = captured['audit']
            ledger_rows = audit['artifact_ledger']
            self.assertEqual(ledger_rows.keys(), {f'tools/{name}.py' for name in names})
            local = audit['pillars']['fast_characterization']['local']
            hashes = local['source_sha256']
            self.assertEqual(hashes.keys(), {self.bench, self.fast})
            old_rows = {f'tools/v22_{name}.py': ledger_rows[f'tools/{name}.py'] for name in names}
            old_hashes = {self.bench: hashes[self.bench], self.old_fast: hashes[self.fast]}
            audit['artifact_ledger'] = old_rows
            local['source_sha256'] = old_hashes
            def reseal(record):
                (out/'receipt.json').unlink()
                closure.sram.write_receipt(out, record)
            reseal(captured)
            self.assertEqual(closure.verify(out, allow_partial=True), captured)
            self.assertRaisesRegex(ValueError, 'partial verification requires', closure.verify, out)
            changed = bytearray.fromhex(old_hashes[self.old_fast])
            changed[-1] ^= 1
            mixed_rows = dict(old_rows)
            mixed_rows[self.fast] = mixed_rows.pop(self.old_fast)
            for rows, sources in ((mixed_rows, old_hashes), (old_rows, hashes), (ledger_rows, old_hashes),
                ({**old_rows, 'tools/v22_unknown.py': []}, old_hashes), ({**old_rows, self.old_fast: []},
                    old_hashes), (old_rows, {**old_hashes, self.old_fast: changed.hex()}),):
                with self.subTest(rows=rows, sources=sources):
                    altered = deepcopy(captured)
                    altered['audit']['artifact_ledger'] = rows
                    altered['audit']['pillars']['fast_characterization']['local']['source_sha256'] = sources
                    reseal(altered)
                    self.assertRaises(closure.REGRESSION, closure.verify, out, allow_partial=True)
            reseal(dict(captured, geometry={'transistors': 11}))
            self.assertRaises(closure.REGRESSION, closure.verify, out, allow_partial=True)
            for name in closure.VIEWS:
                view = out/name
                original = view.read_bytes()
                view.write_bytes(original + b'!')
                artifacts = {**captured['artifacts'], name: closure.sram.digest(view.read_bytes())}
                reseal(dict(captured, artifacts=artifacts))
                with self.subTest(view=name), self.assertRaises(closure.REGRESSION):
                    closure.verify(out, allow_partial=True)
                view.write_bytes(original)
            reseal(captured)
            path = out/'receipt.json'
            sealed = parse_strict_json(path.read_bytes(), path.name)
            sealed['geometry']['transistors'] += 1
            path.write_bytes(closure.sram.canonical(sealed))
            self.assertRaisesRegex(ValueError, 'SHA-256 disagrees', closure.verify, out, allow_partial=True)

class ArtifactLedgerTests(unittest.TestCase):
    @cached_property
    def checkout(self):
        return self.enterContext(checkout())

    def assert_plan(self, result, direct, transitive, order=None):
        self.assertEqual(result['direct'], direct)
        self.assertEqual(result['transitive'], transitive)
        if order is not None:
            self.assertEqual(result['reseal_order'], order)

    def assert_table_refused(self, artifacts, message):
        with patch.object(ledger, 'ARTIFACTS', artifacts):
            self.assertRaisesRegex(ValueError, message, ledger.verify_ledger, ROOT)

    def assert_verify_cli_error(self, message):
        errors, output = StringIO(), StringIO()
        with redirect_stderr(errors), redirect_stdout(output):
            self.assertEqual(ledger.main(['verify']), 2)
        self.assertIn(message, errors.getvalue())
        self.assertEqual(output.getvalue(), '')

    def test_live_ledger(self):
        result = ledger.verify_ledger(ROOT)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual([spec['name'] for spec in result['artifacts']], RESEAL_ORDER)
        with self.assertRaises(FrozenInstanceError):
            ledger.ARTIFACTS[0].name = 'different'

    def test_v21_producers_are_audited(self):
        names = ('checks/lvs/power_erc.py', 'checks/models/qualification_matrix.py', 'checks/pex/kelvin.py',
                 'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py')
        self.assertTrue(set(names) <= set(ledger.PRODUCERS['release_status']))
        (self.checkout/'unmapped_dependency.py').touch()
        ordered = ledger._topological_order(ledger.ARTIFACTS)
        for name in names:
            with self.subTest(name=name):
                producer = self.checkout/name
                producer.write_text('import unmapped_dependency\n', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'release_status: .*unmapped_dependency.py'):
                    ledger._verify_imports(self.checkout, ordered)
                producer.write_bytes(b'')

    def test_v21_source_changes_affect_expected_seals(self):
        status_only = ('checks/lvs/power_erc.py', 'checks/models/qualification_matrix.py',
                       'checks/models/qualification_matrix.json', 'checks/run_all.py',
                       'tools/fast_characterization.py', 'tools/sram_tile_invariance.py')
        for path in status_only:
            with self.subTest(path=path):
                self.assert_plan(ledger.affected_artifacts([path]), ['release_status'], [], ['release_status'])
        for path in ('checks/pex/kelvin.py', 'tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py'):
            with self.subTest(path=path):
                self.assert_plan(ledger.affected_artifacts([path]),
                                 ['sram_core_and_a2', 'pdk_install', 'release_status'],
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
            for seed, direct in product(('1', '42'), (True, False)):
                with self.subTest(seed=seed, direct=direct):
                    result = cli('verify', seed=seed, direct=direct, cwd=directory if direct else ROOT)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, expected.stdout)

    def test_intended_checkout_precedes_another_checkout_on_pythonpath(self):
        modules = ('checks/run_all.py', 'checks/models/noise/verify_source.py')
        script = ('\nfrom pathlib import Path\n' 'import runpy\nimport sys\n\n'
            'entry = Path(sys.argv[1])\nroot = entry.parents[1]\n'
            'assert sys.path.index(sys.argv[2]) < sys.path.index(str(root))\n'
            'namespace = runpy.run_path(str(entry))\n' "if entry.name == 'artifact_ledger.py':\n"
            "    assert namespace['main'](['verify']) == 0\n"
            'from checks import run_all\nfrom checks.models.noise import verify_source\n'
            "assert Path(run_all.__file__).resolve() == root/'checks/run_all.py'\n"
            "assert Path(verify_source.__file__).resolve() == root/'checks/models/noise/verify_source.py'\n")
        with TemporaryDirectory() as directory:
            other = Path(directory)/'other-checkout'
            for name in modules:
                decoy = other/name
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text('raise AssertionError("imported another checkout")\n', encoding='utf-8')
            for entry in ('artifact_ledger.py',):
                with self.subTest(entry=entry):
                    result = subprocess.run([sys.executable, '-B', '-c', script, str(ROOT/'tools'/entry),
                            str(other)], cwd=directory, env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str,
                                (other, ROOT)))}, capture_output=True, check=False,)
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
        self.assert_plan(ledger.affected_artifacts([BENCH]), ['stdcell_power', 'clkbuf_power', 'release_status'],
            ['routed_power_closure'], ['stdcell_power', 'clkbuf_power', 'routed_power_closure', 'release_status'])

    def test_shared_sources_directly_invalidate_each_consumer(self):
        cases = (('generators/digital/liberty/config.py', ['stdcell_timing', 'sram_core_and_a2', 'pdk_install']),
            ('generators/pcells/mos.py', ['stdcell_timing', 'sram_core_and_a2', 'pdk_install']),
            ('generators/digital/power/inventory.py', ['stdcell_power', 'clkbuf_power']),
            ('generators/digital/power/liberty/tables.py', ['stdcell_power', 'clkbuf_power']),
            ('checks/digital/sram_ctrl/physical.py', ['clkbuf_handoff', 'sram_ctrl_spef']),
            ('checks/digital/sram_ctrl/routed_power.py',
                ['clkbuf_handoff', 'sram_ctrl_spef', 'routed_power_closure']), ('generators/digital/rcx/routed.py',
                ['clkbuf_handoff', 'sram_ctrl_spef']), ('checks/common.py', ['stdcell_timing', 'sram_core_and_a2',
                    'pdk_install']), ('checks/status_inputs.py', ['sram_core_and_a2', 'pdk_install']),
            ('tests/test_sram_abstract.py', ['sram_core_and_a2', 'pdk_install']))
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
        copy_anchors = {'checks/pex/post_sim/check.py', 'examples/analog/ldo/bench.py',
                        'generators/pex/layout_ports.py', 'generators/pex/layout_rc.py', 'generators/pex/thkox.py',
                        'generators/mixed/v45_sar10b.py'}
        components = parse_strict_json((ROOT/'tech/kit.json').read_bytes(), 'tech/kit.json')['components']
        paths = {path for group in components if group.get('required') and copy_anchors.intersection(group['files'])
                 for path in group['installed']}
        paths.update(('examples/analog/hvt_inverter/inv_svt.cdl', 'examples/analog/hvt_inverter/inv_hvt.cdl',
                      'generators/inductor/geometry.py', 'generators/pex/__init__.py', 'generators/pex/rules.py',
                      'env/python_requirement.py'))
        for directory in ('tech', 'devices', 'devices/hvt', 'devices/thkox', 'generators/pcells'):
            paths.update(path.relative_to(ROOT).as_posix() for path in (ROOT/directory).iterdir()
                         if path.suffix in ('.json', '.py'))
        paths.update(path.relative_to(ROOT).as_posix() for path in (ROOT/'LICENSES').rglob('*') if path.is_file())
        self.assertLessEqual({'tests/test_ldo_conditions.py', 'tools/release_closure.py', 'tools/strict_io.py'}, paths)
        for path in sorted(paths):
            with self.subTest(path=path):
                self.assertTrue((ROOT/path).is_file())
                self.assertIn('pdk_install', ledger.affected_artifacts([path])['direct'])

    def test_release_status_covers_environment_tree(self):
        for path in ('env/lock.py', 'env/Containerfile', 'env/future/settings.toml'):
            with self.subTest(path=path):
                self.assertIn('release_status', ledger.affected_artifacts([path])['direct'])

    def test_source_only_targets_affect_release_status_only(self):
        self.assert_plan(ledger.affected_artifacts([TT_TARGETS]), ['release_status'], [], ['release_status'])

    def test_status_audit_follows_live_selectors(self):
        private_dir = 'contributor-notes'
        selector = f'{private_dir}/model-measurement.json'
        (self.checkout/private_dir).mkdir()
        (self.checkout/selector).write_text('{}\n', encoding='utf-8')
        with (self.checkout/GIT_ATTRIBUTES).open('a', encoding='utf-8') as attributes:
            attributes.write(f'/{private_dir}/ export-ignore\n')
        status = self.checkout/'checks/status_inputs.py'
        original = status.read_text(encoding='utf-8')
        self.assertEqual(ledger.verify_ledger(self.checkout)['status'], 'ok')
        for before, after in ((repr(TT_TARGETS), repr(selector)),
                              ("'models', 'sources', 'tech'", f"'models', {selector!r}, 'sources', 'tech'")):
            with self.subTest(before=before):
                self.assertIn(before, original)
                status.write_text(original.replace(before, after), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, f'release_status: unmapped live status input {selector}'):
                    ledger.verify_ledger(self.checkout)

    def test_sram_covers_the_bit_tile_and_technology_inputs(self):
        paths = ('examples/sram/bit/bench.py', 'examples/sram/tile/layout.py', 'tech/layers.json',
                 'tech/rules.json', 'tech/stack.json', 'tech/kit.json', 'tech/hvt.json', 'tech/thkox.json')
        for path in paths:
            with self.subTest(path=path):
                self.assertIn('sram_core_and_a2', ledger.affected_artifacts([path])['direct'])
        self.assertIn('pdk_install', ledger.affected_artifacts(['tech/rules.json'])['direct'])

    def test_routed_spef_reader_reaches_power_closure_and_status(self):
        self.assert_plan(ledger.affected_artifacts(['checks/digital/routed_spef/reader.py']),
            ['clkbuf_handoff', 'sram_ctrl_spef', 'release_status'], ['clkbuf_power', 'routed_power_closure'],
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
        self.assertEqual(ledger.affected_artifacts(['generators/sram/timing/nested/module.py'])['direct'],
                         ['sram_core_and_a2', 'release_status'])

    def test_seal_table_change_requires_equivalence_proof(self):
        cases = ((SEAL_TABLE, 'stdcell_timing'), ('generators/sram/contract.py', 'sram_core_and_a2'))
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
            self.assertRaisesRegex(ValueError, 'dependency cycle', ledger.verify_ledger, ROOT)
            self.assertRaisesRegex(ValueError, 'dependency cycle', ledger.affected_artifacts, [])

    def test_unknown_dependency_is_refused(self):
        install, *others = ledger.ARTIFACTS
        artifacts = (replace(install, depends_on=('unknown',)), *others)
        self.assert_table_refused(artifacts, 'pdk_install: unknown dependency unknown')

    def test_missing_concrete_path_is_refused(self):
        install, *others = ledger.ARTIFACTS
        edited = replace(install, input_globs=(*install.input_globs, 'tech/missing.json'))
        self.assert_table_refused((edited, *others), 'pdk_install: missing tech/missing.json')

    def test_export_without_git_attributes_passes(self):
        (self.checkout/GIT_ATTRIBUTES).unlink(missing_ok=True)
        self.assertEqual(ledger.verify_ledger(self.checkout)['status'], 'ok')

    def test_export_with_dangling_git_attributes_is_refused(self):
        with checkout() as root:
            attributes = root/GIT_ATTRIBUTES
            attributes.unlink(missing_ok=True)
            attributes.symlink_to('nonexistent-target')
            self.assertRaisesRegex(ValueError, 'release_status: expected a regular file', ledger.verify_ledger, root)

    def test_export_without_reuse_manifest_is_refused(self):
        with checkout() as root:
            (root/GIT_ATTRIBUTES).unlink(missing_ok=True)
            (root/'REUSE.toml').unlink()
            self.assertRaisesRegex(ValueError, r'^release_status: missing REUSE\.toml$', ledger.verify_ledger, root)

    def test_sram_standard_cell_binding_must_be_covered(self):
        artifacts = artifacts_without('sram_core_and_a2', 'generators/digital/stdcells/**')
        self.assert_table_refused(artifacts, 'unmapped live binding input .*stdcells/generate.py')

    def test_ledger_must_cover_the_power_binding_files(self):
        artifacts = artifacts_without('stdcell_power', ledger.POWER_SOURCES)
        self.assert_table_refused(artifacts, 'unmapped live binding input .*power/__init__.py')

    def test_unmapped_live_power_module_and_selector_change_are_refused(self):
        record = self.checkout/ledger.POWER_DIR/'record.py'
        code = record.read_text(encoding='utf-8')
        ledger.verify_ledger(self.checkout)
        extra = record.with_name('unmapped.py')
        extra.touch()
        with self.assertRaisesRegex(ValueError, 'power binding inventory drift.*unmapped.py'):
            ledger.verify_ledger(self.checkout)
        extra.unlink()
        record.write_text(code.replace(".glob('*.py')", ".rglob('*.py')"), encoding='utf-8')
        self.assertRaisesRegex(ValueError, 'live source selector changed', ledger.verify_ledger, self.checkout)

    def test_transitive_import_audit_requires_own_or_ancestor_coverage(self):
        initializer = 'tools/ledger_fixture/__init__.py'
        middle = 'tools/ledger_fixture/middle.py'
        leaf = 'tools/ledger_fixture/leaf.py'
        sources = {'checks/liberty/power/clkbuf.py': 'def load():\n    from tools import ledger_fixture\n',
                   initializer: 'from . import middle\n', middle: 'import tools.ledger_fixture.leaf as dependency\n',
                   leaf: 'from ..ledger_fixture import middle\nraise AssertionError("audit executed source")\n'}
        (self.checkout/initializer).parent.mkdir()
        for path, source in sources.items():
            (self.checkout/path).write_text(source, encoding='utf-8')
        # Release status is a descendant. Its coverage cannot satisfy CLKBUF power.
        for own, ancestor, missing in (((middle,), (leaf,), initializer), ((initializer, middle), (), leaf),
                                       ((initializer, middle), (leaf,), None)):
            additions = {'clkbuf_power': own, 'pdk_install': ancestor, 'release_status': (leaf,)}
            artifacts = tuple(replace(spec, input_globs=(*spec.input_globs, *additions.get(spec.name, ())))
                              for spec in ledger.ARTIFACTS)
            with self.subTest(missing=missing), patch.object(ledger, 'ARTIFACTS', artifacts):
                if missing:
                    with self.assertRaises(ValueError) as caught:
                        ledger.verify_ledger(self.checkout)
                    self.assertIn(f'clkbuf_power: unmapped producer or repository import {missing}',
                                  str(caught.exception))
                else:
                    self.assertEqual(ledger.verify_ledger(self.checkout)['status'], 'ok')

    def test_verify_cli_prints_json_and_reports_checkout_errors(self):
        result = cli('verify')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(parse_strict_json(result.stdout, 'verify output')['status'], 'ok')
        with TemporaryDirectory() as directory, patch.object(ledger, 'ROOT', Path(directory)):
            self.assert_verify_cli_error('stdcell_timing: missing')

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
        message = f'pdk_install: unmapped producer or repository import {PASSIVE}'
        self.assert_table_refused(tuple(artifacts), message)

    def test_live_a2_runtime_qualifier_must_be_covered(self):
        qualifier = self.checkout/'tools/sram_a2_release.py'
        original = (ROOT/qualifier.relative_to(self.checkout)).read_text(encoding='utf-8')
        qualifier.write_text(original, encoding='utf-8')
        self.assertEqual(ledger.verify_ledger(self.checkout)['status'], 'ok')
        alternate = 'tools.alternate_qualifier'
        (self.checkout/'tools/alternate_qualifier.py').write_text('raise AssertionError("executed qualifier")\n',
                                                       encoding='utf-8')
        qualifier.write_text(original.replace('checks.sram.timing.check', alternate), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, r'sram_core_and_a2: .*tools/alternate_qualifier.py'):
            ledger.verify_ledger(self.checkout)

    def test_imports_discover_new_packages_bare_env_modules_and_mapping_defaults(self):
        producer = self.checkout/'checks/liberty/power/clkbuf.py'
        (self.checkout/'extra_package').mkdir()
        imports = ('extra_package/qualifier.py', 'extra_module.py', 'env/extra_helper.py',
                   'checks/liberty/power/relative_qualifier.py')
        for path in imports:
            (self.checkout/path).touch()
        # Give the new top-level entries coverage for the full-tests status row only.
        *others, status = ledger.ARTIFACTS
        status = replace(status, input_globs=(*status.input_globs, 'extra_package/**', 'extra_module.py'))
        producer.write_text('import importlib as loader\n'
            'from pathlib import Path\nimport sys\nsys.path.insert(0, str(Path("env")))\n'
            'import extra_helper\n' 'ALTERNATE = "extra_package.qualifier"\n'
            'NAMES = {"alternate": ALTERNATE}\n' 'def qualify(kind):\n    default = "extra_module"\n'
            '    return loader.import_module(name=NAMES.get(kind, default))\n' 'def relative():\n'
            '    return loader.import_module(".relative_qualifier", __package__)\n', encoding='utf-8')
        with patch.object(ledger, 'ARTIFACTS', (*others, status)), self.assertRaises(ValueError) as caught:
            ledger.verify_ledger(self.checkout)
        for path in imports:
            self.assertIn(f'clkbuf_power: unmapped producer or repository import {path}', str(caught.exception))

    def test_missing_producer_reports_cli_error(self):
        producers = {name: paths for name, paths in ledger.PRODUCERS.items() if name != 'pdk_install'}
        with patch.object(ledger, 'PRODUCERS', producers):
            self.assert_verify_cli_error('pdk_install: no registered artifact producers')

    def test_cli_json_is_identical_across_hash_seeds(self):
        args = ('affected', '--json', '--files', SEAL_TABLE, ARCHITECTURE, BENCH, BENCH)
        first, second = cli(*args, seed='1'), cli(*args, seed='42')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(parse_strict_json(first.stdout, 'affected output'),
                         ledger.affected_artifacts([SEAL_TABLE, ARCHITECTURE, BENCH]))

    def test_git_range_uses_nul_paths_and_reports_both_sides_of_a_rename(self):
        paths = [ARCHITECTURE, 'docs/new file\nname.md']
        payload = b''.join(os.fsencode(path) + b'\0' for path in paths)
        output = StringIO()
        process = subprocess.CompletedProcess([], 0, payload, b'')
        with patch.object(ledger.subprocess, 'run', return_value=process) as git, redirect_stdout(output):
            self.assertEqual(ledger.main(['affected', '--git-range', 'base..head']), 0)
        command, = git.call_args.args
        self.assertIn('--no-renames', command)
        self.assertIn('-z', command)
        self.assertEqual(command[-2:], ['base..head', '--'])
        self.assertEqual(git.call_args.kwargs['cwd'], ROOT)
        self.assertEqual(parse_strict_json(output.getvalue().encode(), 'affected output'), ledger.affected_artifacts(paths))

    def test_cli_refuses_malformed_ranges_and_paths(self):
        for args in (('--git-range', 'base...head'), ('--files', '../outside'),
                     ('--files', r'generators\sram\contract.py')):
            with self.subTest(args=args):
                result = cli('affected', *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b'')
                self.assertIn(b'Expected', result.stderr)


class DynamicImportAuditTests(unittest.TestCase):
    producer = 'tools/producer.py'
    target = 'tools/unmapped_mod.py'

    @cached_property
    def root(self):
        return Path(self.enterContext(TemporaryDirectory())).resolve()

    def write(self, path, source=''):
        destination = self.root/path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source, encoding='utf-8')
        return destination

    def audit(self, source, *mapped):
        self.write(self.producer, source)
        spec = ledger.ArtifactSpec('fixture', (), (self.producer, *mapped), (), '')
        with patch.object(ledger, 'PRODUCERS', {'fixture': (self.producer,)}):
            ledger._verify_imports(self.root, (spec,))

    def test_module_loaders_check_mapping_and_audit_imports(self):
        leaf = 'tools/recursive_leaf.py'
        self.write(self.target, 'import tools.recursive_leaf\n')
        self.write(leaf, 'raise AssertionError("audit executed source")\n')
        sources = (
            'import tools.unmapped_mod',
            '__import__("tools.unmapped_mod")',
            'for name in ("json", "tools.unmapped_mod"):\n    __import__(name=name)',
            'from runpy import run_module\nrun_module(mod_name="tools.unmapped_mod")',
            'import runpy\nrunpy.run_module("tools.unmapped_mod")',
            'import importlib\nimportlib.import_module("tools.unmapped_mod")',
        )
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/unmapped_mod.py'):
                    self.audit(source)
                with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/recursive_leaf.py'):
                    self.audit(source, self.target)
                self.audit(source, self.target, leaf)

    def test_builtin_fromlist_loads_package_children(self):
        initializer = 'tools/fixture/__init__.py'
        child = 'tools/fixture/child.py'
        self.write(initializer)
        self.write(child)
        for source in (
            'items = ("child", "attribute")\n__import__("tools.fixture", fromlist=items)',
            '__import__("fixture", globals(), None, ["child"], 1)',
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/fixture/child.py'):
                    self.audit(source, initializer)
                self.audit(source, initializer, child)

    def test_dotted_fromlist_audits_prefixes_of_missing_children(self):
        initializer = 'cells/__init__.py'
        leaf = 'timing_leaf.py'
        self.write(initializer)
        self.write(leaf, 'DELAY_PS = 42\n')
        for member, prefix in (
            ('corners.optional', 'cells/corners/__init__.py'),
            ('namespace.corners.optional', 'cells/namespace/corners/__init__.py'),
            ('module.optional', 'cells/module.py'),
        ):
            self.write(prefix, 'from timing_leaf import DELAY_PS\n')
            for source in (
                f'cells = __import__("cells", fromlist=[{member!r}])',
                f'try:\n    import cells.{member}\nexcept ModuleNotFoundError:\n    pass',
                f'try:\n    from cells.{member} import delay\nexcept ModuleNotFoundError:\n    pass',
            ):
                with self.subTest(source=source):
                    with self.assertRaisesRegex(ValueError, 'unmapped producer.*' + prefix) as error:
                        self.audit(source, initializer)
                    self.assertIn(f'unmapped producer or repository import {leaf}', str(error.exception))
                    with self.assertRaisesRegex(ValueError, 'unmapped producer.*' + leaf):
                        self.audit(source, initializer, prefix)
                    self.audit(source, initializer, prefix, leaf)
            with self.subTest(member=member, loader='missing runtime target'):
                with self.assertRaisesRegex(ValueError, 'cannot resolve repository runtime import'):
                    self.audit(f'__import__("cells.{member}")', initializer, prefix, leaf)

    def test_runpy_initial_globals_fail_closed(self):
        script = 'characterize.py'
        baseline = 'baseline.py'
        leaf = 'timing_leaf.py'
        self.write(script, 'if "corner" not in globals():\n    corner = "baseline"\n'
                           'DELAY_PS = __import__(corner).DELAY_PS\n')
        self.write(baseline, 'DELAY_PS = 24\n')
        self.write(leaf, 'DELAY_PS = 42\n')
        for method, target in (('run_path', script), ('run_module', 'characterize')):
            call = f'import runpy\nrunpy.{method}({target!r}'
            for args in ('', ', None', ', {}', ', init_globals=None', ', init_globals={}'):
                with self.subTest(method=method, args=args):
                    self.audit(call + args + ')', script, baseline)
            for args in (', init_globals={"corner": "timing_leaf"}', ', {"corner": "timing_leaf"}',
                         ', init_globals=options()', ', options()', ', {**options()}'):
                with self.subTest(method=method, args=args):
                    with self.assertRaisesRegex(ValueError, 'runpy init_globals'):
                        self.audit(call + args + ')', script, baseline)
                    with self.assertRaisesRegex(ValueError, 'runpy init_globals'):
                        self.audit(call + args + ')', script, baseline, leaf)

    def test_run_module_checks_package_main_and_its_imports(self):
        initializer = 'tools/fixture/__init__.py'
        main = 'tools/fixture/__main__.py'
        self.write(initializer)
        source = 'import runpy\nrunpy.run_module("tools.fixture")'
        with self.assertRaisesRegex(ValueError, 'cannot resolve runpy entry point'):
            self.audit(source, initializer)
        self.write(main, 'from .. import unmapped_mod\n')
        self.write(self.target)
        with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/fixture/__main__.py'):
            self.audit(source, initializer, self.target)
        with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/unmapped_mod.py'):
            self.audit(source, initializer, main)
        self.audit(source, initializer, main, self.target)

    def test_path_loaders_check_mapping_and_audit_imports(self):
        leaf = 'tools/recursive_leaf.py'
        self.write(self.target, 'import tools.recursive_leaf\n')
        self.write(leaf, 'raise AssertionError("audit executed source")\n')
        sources = (
            'import runpy\nrunpy.run_path(path_name="tools/unmapped_mod.py")',
            'from pathlib import Path\nfrom runpy import run_path\n'
            'location = Path(__file__).resolve().parent\nrun_path(str(location / "unmapped_mod.py"))',
            'import importlib.util\nfrom pathlib import Path\n'
            'ROOT = Path(__file__).resolve().parents[1]\n'
            'spec = importlib.util.spec_from_file_location("fixture", location=ROOT / "tools/unmapped_mod.py")\n'
            'module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)',
            'from importlib.util import spec_from_file_location\n'
            'spec_from_file_location("fixture", "tools/unmapped_mod.py")',
        )
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/unmapped_mod.py'):
                    self.audit(source)
                with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/recursive_leaf.py'):
                    self.audit(source, self.target)
                self.audit(source, self.target, leaf)

    def test_exec_module_requires_unmodified_module_from_matching_spec(self):
        self.write(self.target)
        setup = (
            'import importlib.util\nimport sys\n'
            'def configure(target):\n    target.corner = "fixture"\n'
            f'spec = importlib.util.spec_from_file_location("fixture", {self.target!r})\n'
        )
        create = 'module = importlib.util.module_from_spec(spec)\n'
        execute = 'spec.loader.exec_module(module)\n'
        self.audit(setup + create + execute, self.target)
        self.audit(setup + create + 'sys.modules["fixture"] = module\n' + execute, self.target)
        self.audit(setup + create + 'sys.modules[spec.name] = module\n' + execute, self.target)
        for mutation in (
            'module.corner = "fixture"',
            'module.__package__ = "alternate"',
            'module.__dict__["corner"] = "fixture"',
            'module.__dict__.update(corner="fixture")',
            'setattr(module, "corner", "fixture")',
            'configure(module)',
            'if enabled:\n    configure(module)',
            'alias = module',
            'module = fallback',
            'sys.modules["alternate"] = module',
            'sys.modules[spec.name] = module\nconfigure(sys.modules[spec.name])',
        ):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'exec_module'):
                self.audit(setup + create + mutation + '\n' + execute, self.target)

        for body in (
            execute,
            execute + create,
            'module = fallback\n' + execute,
            create.replace('module =', 'module = alias =') + execute,
            create + 'alias = module\nspec.loader.exec_module(alias)\n',
            f'other = importlib.util.spec_from_file_location("other", {self.target!r})\n'
            + create.replace('(spec)', '(other)') + execute,
            'def configure_global():\n    module.corner = "fixture"\n' + create + 'configure_global()\n' + execute,
            'if enabled:\n    ' + create + execute,
            create + 'if enabled:\n    ' + execute,
            create + 'consume(configure(module), spec.loader.exec_module(module))\n',
        ):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'exec_module'):
                self.audit(setup + body, self.target)

    def test_exec_module_rejects_computed_registration_key(self):
        self.write(self.target)
        source = (
            'import importlib.util\nimport sys\n'
            'names = {"ss": "fixture"}\n'
            'def configure(target):\n    target.corner = "ss"\n    return "ss"\n'
            f'spec = importlib.util.spec_from_file_location("fixture", {self.target!r})\n'
            'module = importlib.util.module_from_spec(spec)\n'
            'sys.modules[names[configure(module)]] = module\n'
            'spec.loader.exec_module(module)\n'
        )
        for mapped in ((), (self.target,)):
            with self.subTest(mapped=mapped), self.assertRaisesRegex(ValueError, 'exec_module'):
                self.audit(source, *mapped)

    def test_path_loader_audits_relative_imports_in_loaded_package(self):
        child = 'other_package/leaf.py'
        self.write(self.target, 'from . import leaf\n')
        self.write(child)
        source = (
            'import importlib.util\n'
            'importlib.util.spec_from_file_location("other_package.loaded", "tools/unmapped_mod.py")'
        )
        with self.assertRaisesRegex(ValueError, 'unmapped producer.*other_package/leaf.py'):
            self.audit(source, self.target)
        self.audit(source, self.target, child)

    def test_package_specs_require_a_matching_repository_package(self):
        initializer = 'tools/cells/__init__.py'
        sibling = 'tools/cells/timing_leaf.py'
        dependency = 'tools/cells/timing_stamp.py'
        self.write(sibling, 'from . import timing_stamp\n')
        self.write(dependency)
        (self.root/'tools/cells/namespace').mkdir()
        source = (
            'import importlib.util\nimport sys\n'
            f'spec = importlib.util.spec_from_file_location({{name!r}}, {initializer!r})\n'
            'module = importlib.util.module_from_spec(spec)\n'
            'sys.modules[spec.name] = module\nspec.loader.exec_module(module)'
        )
        for body in ('from . import timing_leaf', '__import__("", globals(), fromlist=["timing_leaf"], level=1)'):
            self.write(initializer, body)
            for name in ('cell_alias', 'tools.cell_alias', 'tools.cells.optional', 'tools.cells.namespace'):
                for mapped in ((initializer,), (initializer, sibling)):
                    with self.subTest(body=body, name=name, mapped=mapped):
                        with self.assertRaisesRegex(ValueError, 'runtime import package location'):
                            self.audit(source.format(name=name), *mapped)
            canonical = source.format(name='tools.cells')
            with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/cells/timing_leaf.py'):
                self.audit(canonical, initializer, dependency)
            with self.assertRaisesRegex(ValueError, 'unmapped producer.*tools/cells/timing_stamp.py'):
                self.audit(canonical, initializer, sibling)
            self.audit(canonical, initializer, sibling, dependency)

    def test_file_loaders_reject_missing_and_escaping_paths(self):
        outside = self.enterContext(TemporaryDirectory())
        external = Path(outside)/'outside.py'
        external.touch()
        (self.root/'tools').mkdir()
        (self.root/'tools/link.py').symlink_to(external)
        for path, error in (
            ('tools/absent.py', 'existing Python source file'),
            ('tools/', 'existing Python source file'),
            ('../outside.py', 'escapes the repository'),
            ('tools/link.py', 'escapes the repository'),
        ):
            for source in (
                f'import runpy\nrunpy.run_path({path!r})',
                f'import importlib.util\nimportlib.util.spec_from_file_location("fixture", {path!r})',
            ):
                with self.subTest(source=source), self.assertRaisesRegex(ValueError, error):
                    self.audit(source)

    def test_star_import_always_fails(self):
        initializer = 'tools/fixture/__init__.py'
        child = 'tools/fixture/hidden.py'
        self.write(initializer, '__all__ = ["hidden"]\n')
        self.write(child)
        for source in (
            'from tools.fixture import *',
            'from .fixture import *',
            'from json import *',
            '__import__("tools.fixture", fromlist=["*"])',
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'star import'):
                self.audit(source, initializer, child)

    def test_loader_references_and_rebinding_fail_closed(self):
        self.write(self.target)
        for source in (
            'import builtins\nbuiltins.__import__("tools.unmapped_mod")',
            'getattr(__import__("builtins"), "__import__")',
            '__builtins__["__import__"]("tools.unmapped_mod")',
            'from builtins import __import__ as load',
            'load = __import__',
            'import runpy as loader',
            'from runpy import run_path as loader',
            '__import__("runpy")',
            'from importlib import import_module\nimport_module("runpy")',
            'import runpy\ngetattr(runpy, selector)("tools.unmapped_mod")',
            'import runpy\nload = runpy.run_module',
            'import importlib\ngetattr(importlib, "import_module")("tools.unmapped_mod")',
            'import importlib\nload = importlib.import_module',
            'from importlib import import_module\nimport_module = select_loader()',
            'from importlib import util\nutil.spec_from_file_location("fixture", "tools/unmapped_mod.py")',
            'import importlib.util\nload = importlib.util.spec_from_file_location',
            'import importlib.util as loader',
            'import importlib.machinery',
            'from importlib import _bootstrap_external',
            'from pkgutil import get_loader',
            'import _frozen_importlib',
            'import _frozen_importlib_external',
            'import _imp',
            'select_loader().run_path("tools/unmapped_mod.py")',
            'getattr(other, "spec_from_file_location")',
            'import importlib.util\n'
            'importlib.util.spec_from_file_location("fixture", "tools/unmapped_mod.py", loader=other)',
            'import importlib.util\n'
            'spec = importlib.util.spec_from_file_location("fixture", "tools/unmapped_mod.py")\n'
            'spec.loader = other\nmodule = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)',
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'loader|runtime import'):
                self.audit(source, self.target)

    def test_unresolvable_or_expanded_loader_arguments_fail_closed(self):
        self.write(self.target)
        for source in (
            '__import__(module)',
            '__import__("tools.unmapped_mod", fromlist=members)',
            '__import__("tools.unmapped_mod", level=level)',
            '__import__("tools.absent")',
            '__import__(*("tools.unmapped_mod",))',
            'import runpy\nrunpy.run_module(**{"mod_name": "tools.unmapped_mod"})',
            'import runpy\nrunpy.run_module(target())',
            'import runpy\nrunpy.run_path(path_name=target())',
            'import importlib.util\nimportlib.util.spec_from_file_location("fixture", unknown / "file.py")',
            'import importlib.util\nimportlib.util.spec_from_file_location("fixture", "tools/unmapped_mod.py", **opts)',
            'from importlib import import_module\nimport_module("tools.unmapped_mod", **opts)',
            'from importlib import import_module\nimport_module(target())',
            'def load(name="tools.unmapped_mod"):\n    __import__(name)',
            'name = "tools.unmapped_mod"\nname, other = targets\n__import__(name)',
            'members = ["attribute"]\nmembers.append("hidden")\n__import__("tools", fromlist=members)',
            'names = {"safe": "json"}\nnames["safe"] = target\n__import__(names["safe"])',
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'runtime import|__import__ level'):
                self.audit(source, self.target)

    def test_exec_eval_and_compile_remain_allowed(self):
        self.audit('exec(compile("pass", "fixture", "exec"))\neval("1", {"__builtins__": {}}, {})\n'
                   'import builtins\nbuiltins.eval("1")\nfrom builtins import compile')

    def test_shared_mutable_selectors_fail_closed(self):
        self.write(self.target)
        self.write('tools/baseline.py')
        for source in (
            'names = active = ["json"]\nactive.append("tools.unmapped_mod")\n__import__(names[-1])',
            'import runpy\nfiles = active = {"timing": "tools/baseline.py"}\n'
            'active["timing"] = "tools/unmapped_mod.py"\nrunpy.run_path(files["timing"])',
            'import runpy\nfiles = active = {"timing": "tools.baseline"}\n'
            'active["timing"] = "tools.unmapped_mod"\nrunpy.run_module(files["timing"])',
            'items = active = {"baseline"}\nactive.add("unmapped_mod")\n__import__("tools", fromlist=items)',
            'active = (names := ["json"])\nactive.append("tools.unmapped_mod")\n__import__(names[-1])',
            'names = {"timing": "json"}\nget_name = names.get\n'
            'get_name.__self__["timing"] = "tools.unmapped_mod"\n__import__(names["timing"])',
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'mutable selector'):
                self.audit(source, 'tools/baseline.py')
        self.audit('names = active = ("tools.baseline",)\n__import__(names[0])', 'tools/baseline.py')
        self.audit('names = {"timing": "tools.baseline"}\n__import__(names.get("timing", "json"))',
                   'tools/baseline.py')

    def test_class_local_selector_cannot_hide_enclosing_binding(self):
        self.write(self.target)
        for body in (
            '    data = __import__(target)\n    target = "json"',
            '    if False:\n        target = "json"\n    data = __import__(target)',
        ):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'class-local name'):
                self.audit('target = "tools.unmapped_mod"\nclass Timing:\n' + body)
        with self.assertRaisesRegex(ValueError, 'class-local name'):
            self.audit('names = ["json"]\nclass Timing:\n    names.append("tools.unmapped_mod")\n'
                       '    names = []\n__import__(names[-1])')
        self.audit('target = "json"\nclass Timing:\n    local = __import__(target)')
        self.audit('target = "json"\nclass Timing:\n    target = "tools.unmapped_mod"\n'
                   '    def load(self):\n        return __import__(target)')

    def test_indirect_builtins_imports_and_dictionary_lookups_fail_closed(self):
        self.write(self.target)
        for expression in (
            'from os import __builtins__ as helpers\nload = helpers.get("__import__")',
            'from os import __builtins__ as helpers\nload = helpers.get(key)',
            'from os import __loader__ as loader',
            'load = globals().get("__builtins__").get("__import__")',
            'load = helpers.pop("__import__")',
            'load = helpers.setdefault("__import__", None)',
            'load = helpers.__getitem__("__import__")',
            'load = dict.get(helpers, "__import__")',
        ):
            for mapped in ((), (self.target,)):
                with self.subTest(expression=expression, mapped=mapped):
                    with self.assertRaisesRegex(ValueError, 'indirect.*loader'):
                        self.audit(f'{expression}\nload("tools.unmapped_mod")', *mapped)
