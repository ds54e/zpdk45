# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Negative controls for mutation retirement and strict boundary verification."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from functools import partialmethod
from hashlib import sha256
from io import StringIO
import json
import math
import os
from pathlib import Path
import pickle
import stat
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks.contract_core import ContractResult
from tests import boundary_fuzzer as fuzzer
from tests import mutation_kill_matrix as matrix
from tools._receipt_io import canonical

ROOT = Path(__file__).resolve().parents[1]
COUNTS = {'strict_io': 70, 'release_hygiene': 50, 'compact_models': 60, 'passives_inductor': 55, 'pex_rcx': 60,
          'drc_lvs_erc': 55, 'stdcells_liberty': 50, 'sram_reduced': 50, 'mixed_converter_die': 40}
REFUSALS = {'duplicate_json_key': '^duplicate key$', 'json_nan_constant': '^NaN constant$',
            'json_infinity_constant': '^Infinity constant$', 'json_float_overflow_1e999': '^floating-point overflow$',
            'bool_for_int_field': '^expected exact integer$', 'missing_required_field': '^missing required member$',
            'unexpected_extra_field': '^unexpected member$', 'stale_sha256_digest': '^stale digest$',
            'symlink_input_leaf': '^input leaf is a link$', 'symlink_input_parent': '^input parent is a link$',
            'dangling_symlink_output': '^output is a link$', 'existing_output_clobber': '^output already exists$',
            'world_writable_parent_0777': '^other users can write to output parent$',
            'non_canonical_receipt_bytes': '^noncanonical input$'}


def _digest(payload):
    return sha256(canonical(payload)).hexdigest()


def build_fixture(root):
    source = root / 'in' / 'manifest.json'
    output = root / 'out' / 'receipt.json'
    source.parent.mkdir()
    output.parent.mkdir()
    payload = {'count': 1, 'voltage': 1.0, 'member': 'sample'}
    source.write_bytes(canonical({'payload': payload, 'sha256': _digest(payload)}))
    return fuzzer.BoundaryFixture(source, output)


def refresh(document, encode=canonical):
    document['sha256'] = sha256(encode(document['payload'])).hexdigest()


class _NumericToken(str):
    pass


def _refusal(diagnostic):
    return ContractResult(2, 'invalid_fixture', (diagnostic,), {})


def strict_verifier(fixture, *, accept_boolean=False, follow_parent=False, follow_leaf=False, array_root=False,
                    accept_number=None, encode_record=canonical, accept_duplicate=False, check_count=False,
                    require_member=False, accept_extra=False, package_members=None, hash_payload_bytes=False,
                    replace_output=False, write_bits=stat.S_IWOTH):
    """Check independent dimensions in a small manifest/receipt contract."""
    source, output = fixture.input, fixture.output

    def pairs(items):
        result = dict(items)
        if not accept_duplicate and len(result) != len(items):
            raise ValueError('invalid signed payload' if hash_payload_bytes else 'duplicate key')
        return result

    def constant(token):
        if token == accept_number:
            return _NumericToken(token)
        raise ValueError(f'{token} constant')

    def finite(token):
        value = float(token)
        if not math.isfinite(value):
            if token == accept_number:
                return _NumericToken(token)
            raise ValueError('floating-point overflow')
        return value

    try:
        if source != output.parent.parent / 'in' / 'manifest.json':
            raise ValueError('unexpected input path spelling')
        if not follow_leaf and source.is_symlink():
            raise ValueError('invalid input manifest' if require_member else 'input leaf is a link')
        if not follow_parent and any(parent.is_symlink() for parent in source.parents):
            raise ValueError('input parent is a link')
        if output.is_symlink():
            raise ValueError('output is a link')
        if not replace_output and output.exists():
            raise ValueError('output already exists')
        if output.parent.stat().st_mode & write_bits:
            raise ValueError('other users can write to output parent')
        raw = source.read_bytes()
        parsed = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant, parse_float=finite)
        document = parsed[0] if array_root else parsed
        payload = document['payload']
        expected = {'count', 'voltage', 'member'}
        if expected - payload.keys():
            raise ValueError('missing required member')
        if (set(document) - {'__boundary_extra__'} != {'payload', 'sha256'}
                or not accept_extra and '__boundary_extra__' in document or payload.keys() - expected):
            raise ValueError('unexpected member')
        if require_member and not (source.resolve().parent / payload['member']).is_file():
            raise ValueError('invalid input manifest')
        if type(payload['count']) not in ((int, bool) if accept_boolean else (int,)):
            raise ValueError('expected exact integer')
        if check_count and payload['count'] != len(payload['member']):
            raise ValueError('expected exact integer')

        def encode(record):
            token = payload['voltage']
            encoded = encode_record(record)
            if isinstance(token, _NumericToken):
                return encoded.replace(json.dumps(token).encode(), token.encode(), 1)
            return encoded

        if hash_payload_bytes:
            # This receipt hashes the encoded payload with a trailing newline.
            payload_bytes = raw.split(b'"payload":', 1)[1].rsplit(b',"sha256":', 1)[0] + b'\n'
        else:
            payload_bytes = encode(payload)
        if document['sha256'] != sha256(payload_bytes).hexdigest():
            raise ValueError('invalid signed payload' if hash_payload_bytes else 'stale digest')
        encoded = encode(parsed)
        if accept_duplicate:
            member = encode_record({'count': 1, 'voltage': 1.0}).split(b'"voltage"', 1)[0][1:]
            repeated = encoded.replace(member, member + member, 1)
            if raw == repeated:
                encoded = repeated
        if raw != encoded:
            raise ValueError('noncanonical input')
        if package_members is not None and {entry.name for entry in source.parent.parent.iterdir()} != package_members:
            raise ValueError('unexpected member')
    except ValueError as error:
        return _refusal(str(error))
    with output.open('wb' if replace_output else 'xb') as receipt:
        receipt.write(canonical({'accepted': True}))
    return ContractResult(0, 'pass', (), {})


def boundary_spec():
    return fuzzer.ContractSpec(build_fixture, strict_verifier, REFUSALS, ('payload', 'count'), ('payload', 'member'),
                               ('sha256',), ('payload', 'voltage'), refresh=refresh, refresh_numeric=refresh)


def _tree_bytes(root, *, entire_tree=False):
    result = {}
    for path in root.rglob('*'):
        relative = path.relative_to(root)
        top = relative.parts[0]
        if not entire_tree and (top == 'build' or '__pycache__' in relative.parts
                                or top.startswith('.') and top not in (matrix.GIT_ATTRIBUTES, '.gitignore')):
            continue
        if path.is_file():
            result[relative] = sha256(path.read_bytes()).digest()
    return result


def _flatten_suite_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _flatten_suite_ids(test)
        elif isinstance(test, unittest.loader._FailedTest):
            raise ValueError(f'failed to load test {test.id()}')
        else:
            yield test.id()


class MutationCatalogTests(unittest.TestCase):
    _CLI_DRC_MODULE = 'tests.test_cli_drc'
    SUPERVISORS = (
        ('tests.hvt_fit_fixture', ('tests/__init__.py', 'tests/hvt_fit_fixture.py',
                                   'env/python_requirement.py')),
        ('env.check_tools', ('env/check_tools.py', 'env/lock.py')),
    )

    def test_inventory_and_catalog_digest_are_stable_across_interpreters(self):
        expected_ids = {f'{domain}-{n:03}' for domain, count in COUNTS.items() for n in range(1, count + 1)}
        first = self.cli('list', extra_env={'PYTHONHASHSEED': '1'})
        second = self.cli('list', extra_env={'PYTHONHASHSEED': '21'})
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        listing = json.loads(first.stdout)
        self.assertEqual(len(listing['mutants']), 490)
        self.assertEqual({row['mutant_id'] for row in listing['mutants']}, expected_ids)
        self.assertEqual(Counter(row['domain'] for row in listing['mutants']), COUNTS)
        self.assertEqual(_digest(listing['mutants']), listing['catalog_sha256'])
        self.assertEqual(listing['catalog_sha256'], '6648bd5e6b4f361c7c0363f4b07c64c42c14ba480e91de1e1e0bd30e0a48f0b9')

    def test_all_patches_change_one_anchor_and_compile(self):
        sources = {path: (ROOT / path).read_text(encoding='utf-8')
                   for path in {mutant.target_file for mutant in matrix.CATALOG}}
        sites = set()
        for mutant in matrix.CATALOG:
            with self.subTest(mutant=mutant.mutant_id):
                source = sources[mutant.target_file]
                patched = matrix.patched_source(source, mutant)
                self.assertNotEqual(patched, source)
                sites.add((mutant.target_file, patched))
                module = mutant.verification.split('.')[1]
                self.assertTrue((ROOT / 'tests' / f'{module}.py').is_file())
        self.assertEqual(len(sites), 490)

    def test_one_based_shards_partition_catalog_and_domain(self):
        for domain in (None, *COUNTS):
            pieces = [matrix.select(domain, (index, 7)) for index in range(1, 8)]
            ids = [mutant.mutant_id for piece in pieces for mutant in piece]
            self.assertCountEqual(ids, [mutant.mutant_id for mutant in matrix.select(domain)])
        for shard in ((0, 7), (8, 7), (1, 491), (True, 7)):
            with self.subTest(shard=shard), self.assertRaises(ValueError):
                matrix.select(shard=shard)

    def _check_catalog_shard(self, index):
        unsharded = os.environ.get('ZPDK45_NO_MUTATION_SHARD') == '1'
        if unsharded and index != 0:
            return
        verifications = sorted({mutant.verification for mutant in matrix.CATALOG})
        self._check_catalog_selectors(verifications if unsharded else verifications[index::16])

    @classmethod
    def _split_cli_drc_selectors(cls):
        load = unittest.TestLoader().loadTestsFromName
        module = cls._CLI_DRC_MODULE
        discovered = sorted(_flatten_suite_ids(load(module)))
        if not discovered or len(discovered) != len(set(discovered)):
            raise ValueError(f'empty or duplicate test inventory for {module}')
        group = f'{module}.CLITest'
        selectors = list(dict.fromkeys(group if name.rpartition('.')[0] == group else name for name in discovered))
        expanded_ids = sorted(test_id for selector in selectors for test_id in _flatten_suite_ids(load(selector)))
        if len(selectors) <= 1 or module in selectors or expanded_ids != discovered:
            raise ValueError(f'verification units do not match the test inventory for {module}')
        return selectors, discovered

    @classmethod
    def _expand_catalog_verifications(cls, verifications):
        expanded, split_expectations = [], {}
        for name in verifications:
            if name == cls._CLI_DRC_MODULE:
                split_expectations[name] = cls._split_cli_drc_selectors()
            expanded.extend(split_expectations[name][0] if name in split_expectations else [name])
        return expanded, split_expectations

    def _check_catalog_selectors(self, verifications):
        expanded, split_expectations = self._expand_catalog_verifications(verifications)
        with TemporaryDirectory() as directory:
            work = Path(directory)
            snapshot = work / 'snapshot'
            matrix._snapshot(ROOT, snapshot)
            jobs = 1 if os.environ.get('ZPDK45_TEST_MODE') else min(6, matrix.job_budget())
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                results = matrix._check_nominal(work, snapshot, expanded, pool, read_only_catalog=(jobs == 1))
        failures = {name: result for name, result in results.items() if result[0] != 'survived'}
        self.assertEqual(failures, {})
        for selectors, expected_ids in split_expectations.values():
            executed = [test_id for selector in selectors for test_id in (results[selector][3] or ())]
            self.assertEqual(len(executed), len(set(executed)), 'duplicate executed test IDs across verification units')
            self.assertEqual(sorted(executed), expected_ids, 'executed test IDs differ from the discovered inventory')

    for _shard in range(16):
        locals()[f'test_catalog_selectors_shard_{_shard}'] = partialmethod(_check_catalog_shard, _shard)
    del _shard

    def test_catalog_selector_shards_cover_all_unique_verifications(self):
        expected = sorted({m.verification for m in matrix.CATALOG})
        for flag in ('0', '1'):
            shards = []
            with (self.subTest(flag=flag), patch.dict(os.environ, ZPDK45_NO_MUTATION_SHARD=flag),
                  patch.object(self, '_check_catalog_selectors', shards.append)):
                for index in range(16):
                    getattr(self, f'test_catalog_selectors_shard_{index}')()
                    layout = [expected] if flag == '1' else [expected[i::16] for i in range(index + 1)]
                    self.assertEqual(shards, layout)
                self.assertCountEqual([v for shard in shards for v in shard], expected)

    def test_nominal_and_mutant_preserve_snapshot_bytes(self):
        mutant = matrix.CATALOG[0]
        with TemporaryDirectory() as directory:
            work = Path(directory)
            snapshot = work / 'snapshot'
            matrix._snapshot(ROOT, snapshot)
            before = _tree_bytes(snapshot, entire_tree=True)
            nominal = matrix._run(work, snapshot, mutant.verification, read_only_catalog=True)
            self.assertEqual(nominal[0], 'survived')
            self.assertEqual(_tree_bytes(snapshot, entire_tree=True), before)
            changed = matrix._run(work, snapshot, mutant.verification, mutant, nominal[3])
            self.assertEqual(changed[0], 'detected')
            self.assertEqual(_tree_bytes(snapshot, entire_tree=True), before)

    def test_freeze_runs_a_real_mutant_without_changing_checkout_bytes(self):
        before = _tree_bytes(ROOT)
        mutant = matrix.CATALOG[0]
        with TemporaryDirectory() as directory:
            out = Path(directory) / 'matrix.json'
            out.write_bytes(b'old report')
            result = self.cli('freeze', '--domain', 'strict_io', '--slice', '1/70',
                              '--jobs', '1', '--out', out, extra_env={'OMP_THREAD_LIMIT': '7'})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            digest, rows = matrix._read_report(out)
            self.assertRegex(digest, r'^[0-9a-f]{64}$')
            self.assertEqual(list(rows), [mutant.mutant_id])
            self.assertEqual(rows[mutant.mutant_id]['status'], 'killed')
            self.assertTrue(rows[mutant.mutant_id]['killed_by'].startswith(mutant.verification))
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual(_tree_bytes(ROOT), before)

    def test_documented_list_command_uses_slice_and_lists_every_strict_io_mutant(self):
        result = self.cli('list', '--domain', 'strict_io', '--slice', '1/1')
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        ids = [row['mutant_id'] for row in json.loads(result.stdout)['mutants']]
        self.assertEqual(ids, [f'strict_io-{n:03d}' for n in range(1, COUNTS['strict_io'] + 1)])
        self.assertEqual(self.cli('list', '--domain', 'strict_io', '--shard', '1/1').returncode, 2)

    def test_verifier_execution_environment_and_infrastructure_errors(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / 'snapshot'
            checkout.mkdir()
            (checkout / 'tests').mkdir()
            (checkout / 'tests' / 'value.py').write_text('RESULT = True\n')
            (checkout / 'probe.py').write_text(
                'import os\nimport signal\nimport subprocess\nimport sys\nimport time\nimport unittest\nfrom value import RESULT\n'
                'class Good(unittest.TestCase):\n'
                '    def test_value(self):\n'
                '        self.assertEqual(os.environ["OMP_THREAD_LIMIT"], "1")\n'
                '        self.assertTrue(RESULT)\n'
                'class GoodSubTest(unittest.TestCase):\n'
                '    def test_value(self):\n'
                '        with self.subTest("control"):\n'
                '            self.assertTrue(RESULT)\n'
                'class Aborted(unittest.TestCase):\n'
                '    def test_abort(self):\n'
                '        if not RESULT:\n'
                '            os._exit(1)\n'
                'class Signaled(unittest.TestCase):\n'
                '    def test_signal(self):\n'
                '        if not RESULT:\n'
                '            os.kill(os.getpid(), signal.SIGKILL)\n'
                'class Slow(unittest.TestCase):\n'
                '    def test_wait(self):\n'
                '        if not RESULT:\n'
                '            time.sleep(60)\n'
                'class MissingTool(unittest.TestCase):\n'
                '    def test_missing_tool(self):\n'
                '        if not RESULT:\n'
                '            subprocess.run(["/nonexistent-zpdk45-test-command"], check=True)\n'
                'class BrokenSetup(unittest.TestCase):\n'
                '    @classmethod\n'
                '    def setUpClass(cls):\n'
                '        if not RESULT:\n'
                '            raise RuntimeError("broken class setup")\n'
                '    def test_never_runs(self):\n'
                '        pass\n'
                'class BrokenCommand(unittest.TestCase):\n'
                '    def test_command(self):\n'
                '        if not RESULT:\n'
                '            subprocess.run([sys.executable, "-c",\n'
                '                            "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"], check=True)\n'
                'class Refusal(unittest.TestCase):\n'
                '    def test_accepts_valid_value(self):\n'
                '        if not RESULT:\n'
                '            raise FileNotFoundError("missing product data")\n'
                'class Skipped(unittest.TestCase):\n'
                '    def test_nominal_test_disappears(self):\n'
                '        if not RESULT:\n'
                '            self.skipTest("product no longer exercised")\n'
                'class SkippedSubTest(unittest.TestCase):\n'
                '    def test_nominal_subtest_disappears(self):\n'
                '        with self.subTest("control"):\n'
                '            if not RESULT:\n'
                '                self.skipTest("check unavailable")\n',
            )
            nominal = matrix._run(root, checkout, 'probe.Good')
            self.assertEqual(nominal, ('survived', None, 0, ['probe.Good.test_value']))
            mutant = replace(matrix.CATALOG[0], target_file='tests/value.py', verification='probe.Good',
                             patch_spec=matrix.PatchSpec('True', 'False'))
            row = matrix._run_mutant(root, checkout, mutant, nominal)
            self.assertEqual((row['status'], row['killed_by'], row['rc']), ('killed', 'probe.Good.test_value', 1))
            for invalid in (matrix.PatchSpec('absent', 'False'), matrix.PatchSpec('True', 'if')):
                row = matrix._run_mutant(root, checkout, replace(mutant, patch_spec=invalid), nominal)
                self.assertEqual(row['status'], 'error')
                self.assertIsNone(row['killed_by'])
                self.assertIsNone(row['rc'])
            self.assertEqual(matrix._run(root, checkout, 'probe.Missing')[:2], ('error', None))
            for name, status in (('GoodSubTest', 'killed'), ('Aborted', 'error'), ('Signaled', 'error'),
                                 ('MissingTool', 'error'), ('BrokenSetup', 'error'), ('BrokenCommand', 'error'),
                                 ('Refusal', 'killed'), ('Skipped', 'error'), ('SkippedSubTest', 'error')):
                with self.subTest(name=name):
                    verification = f'probe.{name}'
                    nominal = matrix._run(root, checkout, verification)
                    self.assertEqual(nominal[0], 'survived')
                    row = matrix._run_mutant(root, checkout, mutant, nominal, verification)
                    self.assertEqual(row['status'], status)
            for exception in ('ImportError', 'ValueError', 'IndexError'):
                with self.subTest(exception=exception):
                    import_fault = replace(mutant, patch_spec=matrix.PatchSpec(
                        'RESULT = True', f'raise {exception}("import fault")',
                    ))
                    nominal = matrix._run(root, checkout, 'probe.Good')
                    self.assertEqual(matrix._run_mutant(root, checkout, import_fault, nominal)['status'], 'killed')
            setup_fault = replace(mutant, patch_spec=matrix.PatchSpec(
                'RESULT = True', 'RESULT = False\ndef check():\n    raise IndexError("product error")',
            ))
            with (checkout / 'probe.py').open('a') as source:
                source.write('class ProductSetup(unittest.TestCase):\n'
                             '    @classmethod\n'
                             '    def setUpClass(cls):\n'
                             '        if not RESULT:\n'
                             '            from value import check\n'
                             '            check()\n'
                             '    def test_value(self):\n'
                             '        pass\n')
            nominal = matrix._run(root, checkout, 'probe.ProductSetup')
            self.assertEqual(matrix._run_mutant(root, checkout, setup_fault, nominal,
                                                'probe.ProductSetup')['status'], 'killed')
            nominal = matrix._run(root, checkout, 'probe.Slow')
            self.assertEqual(nominal[0], 'survived')
            with patch.object(matrix, 'CHECK_TIMEOUT', 0.5):
                row = matrix._run_mutant(root, checkout, mutant, nominal, 'probe.Slow')
            self.assertEqual((row['status'], row['rc']), ('error', None))
            self.assertEqual((checkout / 'tests' / 'value.py').read_text(), 'RESULT = True\n')

    def test_test_body_command_exit_is_a_kill_but_signal_is_an_error(self):
        self._assert_mutant_verdict(
            '    def test_check(self):\n'
            '        if not RESULT:\n'
            '            subprocess.run([sys.executable, "-c", "raise SystemExit(1)"], check=True)\n',
            'killed',
        )
        self._assert_mutant_verdict('    def test_check(self):\n'
                                    '        if not RESULT:\n'
                                    '            raise subprocess.CalledProcessError(-9, ["probe-command"])\n', 'error')

    def test_translated_command_failure_keeps_infrastructure_errors(self):
        for translation in ('from None', 'from ValueError("tool unavailable")'):
            with self.subTest(translation=translation):
                self._assert_mutant_verdict(
                    '    def test_check(self):\n'
                    '        if not RESULT:\n'
                    '            cmd = ["./missing-probe-command"]\n'
                    '            try:\n'
                    '                subprocess.run(cmd, check=True)\n'
                    '            except FileNotFoundError:\n'
                    f'                raise subprocess.CalledProcessError(127, cmd) {translation}\n',
                    'error',
                )

    def test_pipe_allocation_failure_is_an_infrastructure_error(self):
        self._assert_mutant_verdict(
            '    def test_check(self):\n'
            '        if not RESULT:\n'
            '            import errno\n'
            '            import resource\n'
            '            limit = resource.getrlimit(resource.RLIMIT_NOFILE)\n'
            '            resource.setrlimit(resource.RLIMIT_NOFILE, (0, limit[1]))\n'
            '            try:\n'
            '                subprocess.run([sys.executable, "-c", "pass"], stdout=subprocess.PIPE, check=True)\n'
            '            except OSError as error:\n'
            '                self.assertEqual(error.errno, errno.EMFILE)\n'
            '                raise\n'
            '            finally:\n'
            '                resource.setrlimit(resource.RLIMIT_NOFILE, limit)\n',
            'error',
        )

    def test_fork_worker_launch_failure_is_an_infrastructure_error(self):
        process_code = ('        import errno\n'
                        '        import resource\n'
                        '        process = multiprocessing.get_context("fork").Process(target=int)\n'
                        '        limit = resource.getrlimit(resource.RLIMIT_NOFILE)\n'
                        '        try:\n'
                        '            if not RESULT:\n'
                        '                resource.setrlimit(resource.RLIMIT_NOFILE, (0, limit[1]))\n'
                        '            process.start()\n'
                        '        except OSError as error:\n'
                        '            self.assertEqual(error.errno, errno.EMFILE)\n'
                        '            self.assertEqual("multiprocessing.popen_fork" in sys.modules, preload)\n'
                        '            self.assertIsNone(process.pid)\n')
        cleanup = ('        finally:\n'
                   '            resource.setrlimit(resource.RLIMIT_NOFILE, limit)\n'
                   '            if process.pid is not None:\n'
                   '                process.join(timeout=5)\n'
                   '                status = process.exitcode\n'
                   '                if status is None:\n'
                   '                    process.kill()\n'
                   '                    process.join()\n'
                   '                process.close()\n'
                   '                self.assertEqual(status, 0)\n')
        for phase, translation in (
            ('test_check', 'raise'),
            ('test_check', 'raise subprocess.CalledProcessError(1, "fork process") from None'),
            ('setUp', 'raise AssertionError("process unavailable") from error'),
            ('tearDown', 'raise AssertionError("process unavailable") from error'),
        ):
            for preload in (True, False):
                with self.subTest(phase=phase, translation=translation, preload=preload):
                    methods = (f'    def {phase}(self):\n'
                               '        import multiprocessing\n'
                               f'        preload = {preload!r}\n'
                               '        if preload:\n'
                               '            import multiprocessing.popen_fork\n'
                               '        self.assertEqual("multiprocessing.popen_fork" in sys.modules, preload)\n'
                               + process_code + f'            {translation}\n' + cleanup)
                    if phase != 'test_check':
                        methods += '    def test_check(self):\n        pass\n'
                    self._assert_mutant_verdict(methods, 'error')

    def test_supervisor_launch_failure_is_an_infrastructure_error(self):
        for module, support_files in self.SUPERVISORS:
            for phase, translation in (
                ('test_check', 'raise'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from None'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from error'),
                ('setUp', 'raise AssertionError("command unavailable") from error'),
                ('tearDown', 'raise AssertionError("command unavailable") from error'),
            ):
                for clear_frames in (False, True):
                    with self.subTest(supervisor=module, phase=phase, translation=translation,
                                      clear_frames=clear_frames):
                        call = 'guarded_run(argv, operation="probe command", timeout=5, check=True)'
                        program = 'pass'
                        invocation = f'            {call}\n'
                        if clear_frames:
                            program = 'raise SystemExit(7)'
                            invocation = (
                                '            with self.assertRaises(subprocess.CalledProcessError) as caught:\n'
                                f'                {call}\n'
                                '            self.assertEqual(caught.exception.returncode, 7)\n')
                        methods = (
                            f'    def {phase}(self):\n'
                            f'        from {module} import guarded_run\n'
                            f'        argv = [sys.executable, "-c", {program!r}] if RESULT else ["./missing-probe-command"]\n'
                            '        try:\n'
                            + invocation +
                            '        except FileNotFoundError as error:\n'
                            f'            {translation}\n'
                        )
                        if phase != 'test_check':
                            methods += '    def test_check(self):\n        pass\n'
                        self._assert_mutant_verdict(methods, 'error', support_files=support_files)
            with self.subTest(supervisor=module, exit_status=7):
                self._assert_mutant_verdict(
                    '    def test_check(self):\n'
                    f'        from {module} import guarded_run\n'
                    '        argv = [sys.executable, "-c", "pass" if RESULT else "raise SystemExit(7)"]\n'
                    '        guarded_run(argv, operation="probe command", timeout=5, check=True)\n',
                    'killed',
                    support_files=support_files,
                )

    def test_supervisor_pipe_allocation_failure_is_an_infrastructure_error(self):
        for module, support_files in self.SUPERVISORS:
            for phase, translation in (
                ('test_check', 'raise'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from None'),
                ('setUp', 'raise AssertionError("command unavailable") from error'),
                ('tearDown', 'raise AssertionError("command unavailable") from error'),
            ):
                with self.subTest(supervisor=module, phase=phase, translation=translation):
                    methods = (f'    def {phase}(self):\n'
                               '        import errno\n'
                               '        import resource\n'
                               f'        from {module} import guarded_run\n'
                               '        argv = [sys.executable, "-c", "pass"]\n'
                               '        limit = resource.getrlimit(resource.RLIMIT_NOFILE)\n'
                               '        try:\n'
                               '            if not RESULT:\n'
                               '                resource.setrlimit(resource.RLIMIT_NOFILE, (0, limit[1]))\n'
                               '            guarded_run(argv, operation="probe command", timeout=5, check=True)\n'
                               '        except OSError as error:\n'
                               '            self.assertEqual(error.errno, errno.EMFILE)\n'
                               f'            {translation}\n'
                               '        finally:\n'
                               '            resource.setrlimit(resource.RLIMIT_NOFILE, limit)\n')
                    if phase != 'test_check':
                        methods += '    def test_check(self):\n        pass\n'
                    self._assert_mutant_verdict(methods, 'error', support_files=support_files)

    def test_supervisor_temporary_file_failure_is_an_infrastructure_error(self):
        for module, support_files in self.SUPERVISORS:
            fixture = module == 'tests.hvt_fit_fixture'
            # The fixture opens its pipe before its report. The native spool
            # is opened before either control pipe.
            soft_limit = 5 if fixture else 0
            outer_frame = 'fixture_timing' if fixture else 'spool'
            allocation_error = 'error.__context__' if fixture else 'error'
            for phase, translation in (
                ('test_check', 'raise'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from None'),
                ('setUp', 'raise AssertionError("command unavailable") from error'),
                ('tearDown', 'raise AssertionError("command unavailable") from error'),
            ):
                with self.subTest(supervisor=module, phase=phase, translation=translation):
                    methods = (f'    def {phase}(self):\n'
                               '        import errno\n'
                               '        import resource\n'
                               '        from traceback import walk_tb\n'
                               f'        from {module} import guarded_run\n'
                               '        argv = [sys.executable, "-c", "pass"]\n'
                               '        limit = resource.getrlimit(resource.RLIMIT_NOFILE)\n'
                               '        try:\n'
                               '            if not RESULT:\n'
                               f'                resource.setrlimit(resource.RLIMIT_NOFILE, ({soft_limit}, limit[1]))\n'
                               '            guarded_run(argv, operation="probe command", timeout=5,\n'
                               '                        check=True, capture_output=True)\n'
                               '        except OSError as error:\n'
                               '            frames = {f.f_code.co_name for f, _ in walk_tb(error.__traceback__)}\n'
                               f'            if error.errno != errno.EMFILE or {outer_frame!r} not in frames:\n'
                               '                return\n'
                               f'            allocation = {allocation_error}\n'
                               '            if (isinstance(allocation, OSError) and allocation.errno == errno.EMFILE\n'
                               '                    and any(f.f_code.co_name == "TemporaryFile"\n'
                               '                            for f, _ in walk_tb(allocation.__traceback__))):\n'
                               f'                {translation}\n'
                               '        finally:\n'
                               '            resource.setrlimit(resource.RLIMIT_NOFILE, limit)\n')
                    if phase != 'test_check':
                        methods += '    def test_check(self):\n        pass\n'
                    self._assert_mutant_verdict(methods, 'error', support_files=support_files)

    def test_fixture_supervisor_startup_handshake_failure_is_an_infrastructure_error(self):
        support_files = self.SUPERVISORS[0][1]
        # Limit the supervisor's launch report without limiting the verifier's
        # timing log. For a stalled startup, leave the acknowledgment pipe open.
        for error_type, message, startup, fault_setup in (
            ('UnpicklingError', 'pickle data was truncated',
             'import os, resource, runpy, sys\n'
             'scope = runpy.run_path("tests/hvt_fit_fixture.py")\n'
             'resource.setrlimit(resource.RLIMIT_FSIZE, (1, 1))\n'
             'os.dup(int(sys.argv[2]))  # Keep the pipe open through report cleanup.\n'
             'sys.exit(scope["supervise_command"](sys.argv[3:], int(sys.argv[1]), int(sys.argv[2])))\n',
             'argv = ["./missing-probe-command"]'),
            ('supervisor.FixtureHang', 'probe command startup hung',
             'import signal\nsignal.pause()\n', 'supervisor.REAP_SECONDS = 1'),
        ):
            for phase, translation in (
                ('test_check', 'raise'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from None'),
                ('setUp', 'raise AssertionError("command unavailable") from error'),
                ('tearDown', 'raise AssertionError("command unavailable") from error'),
            ):
                for clear_frames in (False, True):
                    with self.subTest(error_type=error_type, phase=phase, translation=translation,
                                      clear_frames=clear_frames):
                        call = ('supervisor.guarded_run(argv, operation="probe command", timeout=5,\n'
                                '                       check=True, capture_output=True)')
                        invocation = f'            {call}\n'
                        program = 'pass'
                        if clear_frames:
                            program = 'raise SystemExit(7)'
                            invocation = (
                                '            with self.assertRaises(subprocess.CalledProcessError) as caught:\n'
                                f'                {call}\n'
                                '            self.assertEqual(caught.exception.returncode, 7)\n')
                        methods = (f'    def {phase}(self):\n'
                                   '        from pickle import UnpicklingError\n'
                                   '        import tests.hvt_fit_fixture as supervisor\n'
                                   f'        argv = [sys.executable, "-c", {program!r}]\n'
                                   '        if not RESULT:\n'
                                   '            script = Path("startup-probe.py").absolute()\n'
                                   f'            script.write_text({startup!r})\n'
                                   '            supervisor.__file__ = str(script)\n'
                                   f'            {fault_setup}\n'
                                   '        try:\n' + invocation + '        except Exception as error:\n'
                                   f'            if type(error) is {error_type} and {message!r} in str(error):\n'
                                   f'                {translation}\n'
                                   '            if RESULT:\n'
                                   '                raise\n')
                        if phase != 'test_check':
                            methods += '    def test_check(self):\n        pass\n'
                        self._assert_mutant_verdict(methods, 'error', support_files=support_files)

    def test_fixture_supervisor_output_protocol_failures_are_infrastructure_errors(self):
        payload = bytearray(pickle.dumps((0,), protocol=4))
        payload[10] ^= 0x80  # Set the high bit of the FRAME length.
        with self.assertRaises(OverflowError):
            pickle.loads(payload)
        corrupt_frame = f'os.write(report, {bytes(payload)!r})'
        invalid_completion = 'invalid tool completion record (supervisor status 0)'
        # communicate() closes stdin, so the late report cannot arrive during
        # the initial read for a launch exception.
        for acknowledged, output, message in ((False, 'os.write(2, b"\\xff")',
                                               'supervisor exited with status 0 without acknowledging launch'),
                                              (False, 'os.write(report, b"\\x80")', invalid_completion),
                                              (True, 'os.write(report, b"\\x80\\x04")', invalid_completion),
                                              (False, corrupt_frame, invalid_completion),
                                              (True, corrupt_frame, invalid_completion)):
            startup = ('import os, subprocess, sys\n'
                       'report, ready = map(int, sys.argv[1:3])\n' + (
                           'subprocess.run(sys.argv[3:], check=True, stdin=subprocess.DEVNULL)\n'
                           'os.write(ready, b"1")\n' if acknowledged else '') + 'os.close(ready)\n'
                       'sys.stdin.buffer.read()\n'
                       f'{output}\n')
            for phase, translation in (
                ('test_check', 'raise'),
                ('test_check', 'raise subprocess.CalledProcessError(127, argv) from None'),
                ('setUp', 'raise AssertionError("command unavailable") from error'),
                ('tearDown', 'raise AssertionError("command unavailable") from error'),
            ):
                for clear_frames in (False, True):
                    with self.subTest(acknowledged=acknowledged, output=output, phase=phase,
                                      translation=translation, clear_frames=clear_frames):
                        call = ('supervisor.guarded_run(argv, operation="probe command", timeout=5,\n'
                                '                       check=True, capture_output=True,\n'
                                '                       encoding="utf-8", stdin=subprocess.PIPE)')
                        invocation = f'            {call}\n'
                        if clear_frames:
                            invocation = (
                                '            with self.assertRaises(subprocess.CalledProcessError) as caught:\n'
                                f'                {call}\n'
                                '            self.assertEqual(caught.exception.returncode, 7)\n')
                        program = 'raise SystemExit(7)' if clear_frames else 'pass'
                        methods = (
                            f'    def {phase}(self):\n'
                            '        import tests.hvt_fit_fixture as supervisor\n'
                            f'        argv = [sys.executable, "-c", {program!r} if RESULT else "pass"]\n'
                            '        if not RESULT:\n'
                            '            script = Path("output-probe.py").absolute()\n'
                            f'            script.write_text({startup!r})\n'
                            '            supervisor.__file__ = str(script)\n'
                            '        try:\n'
                            + invocation +
                            '        except Exception as error:\n'
                            f'            if type(error) is AssertionError and str(error) == "probe command: {message}":\n'
                            f'                {translation}\n'
                            '            if RESULT:\n'
                            '                raise\n'
                        )
                        if phase != 'test_check':
                            methods += '    def test_check(self):\n        pass\n'
                        self._assert_mutant_verdict(methods, 'error', support_files=self.SUPERVISORS[0][1])

    def test_native_supervisor_spool_encoding_failure_is_an_infrastructure_error(self):
        self._assert_mutant_verdict(
            '    def test_check(self):\n'
            '        from env.check_tools import guarded_run\n'
            '        try:\n'
            '            guarded_run([sys.executable, "-c", "pass"], operation="probe command",\n'
            '                        timeout=5, capture_output=True,\n'
            '                        encoding="utf-8" if RESULT else "unknown-probe-encoding")\n'
            '        except Exception as error:\n'
            '            if RESULT or (type(error) is LookupError and "unknown-probe-encoding" in str(error)):\n'
            '                raise\n',
            'error',
            support_files=self.SUPERVISORS[1][1],
        )

    def test_supervisor_setup_failure_without_a_launch_reply_is_an_infrastructure_error(self):
        for module, support_files in self.SUPERVISORS:
            with self.subTest(supervisor=module):
                if module == 'tests.hvt_fit_fixture':
                    setup = ('        if not RESULT:\n'
                             '            failed = Path("failed-supervisor.py").absolute()\n'
                             '            failed.write_text("open(\'missing-supervisor-input\')\\n")\n'
                             '            supervisor.__file__ = str(failed)\n'
                             '        options = {}\n')
                else:
                    setup = ('        options = {} if RESULT else {"fresh": ("missing-directory/output",)}\n')
                self._assert_mutant_verdict(
                    '    def test_check(self):\n'
                    f'        import {module} as supervisor\n'
                    + setup +
                    '        supervisor.guarded_run([sys.executable, "-c", "pass"], operation="probe command",\n'
                    '                               timeout=5, check=True, capture_output=True, **options)\n',
                    'error',
                    support_files=support_files,
                )

    def test_native_supervisor_validation_failure_is_a_kill(self):
        self._assert_mutant_verdict('    def test_check(self):\n'
                                    '        from env.check_tools import guarded_run\n'
                                    '        def validate(result):\n'
                                    '            self.assertEqual(result.returncode, 0)\n'
                                    '            if not RESULT:\n'
                                    '                Path("missing-probe-output").read_bytes()\n'
                                    '        guarded_run([sys.executable, "-c", "pass"], operation="probe command",\n'
                                    '                    timeout=5, check=True, validate=validate)\n', 'killed',
                                    support_files=('env/check_tools.py', 'env/lock.py'))

    def test_fixture_failure_requires_an_assertion_or_product_origin(self):
        for method in ('setUp', 'tearDown'):
            for fixture_code, status in (('        self.assertTrue(RESULT)\n', 'killed'),
                                         ('        with self.subTest("fixture"):\n'
                                          '            self.assertTrue(RESULT)\n', 'killed'),
                                         ('        if not RESULT:\n'
                                          '            Path("missing-fixture").read_bytes()\n', 'error'),
                                         ('        with self.subTest("fixture"):\n'
                                          '            if not RESULT:\n'
                                          '                Path("missing-fixture").read_bytes()\n', 'error'),
                                         ('        from value import check\n'
                                          '        check()\n', 'killed')):
                with self.subTest(method=method, fixture_code=fixture_code):
                    self._assert_mutant_verdict(f'    def {method}(self):\n' + fixture_code +
                                                '    def test_check(self):\n'
                                                '        pass\n', status)

    def _assert_mutant_verdict(self, methods, status, *, support_files=()):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / 'snapshot'
            (snapshot / 'tests').mkdir(parents=True)
            for name in support_files:
                path = snapshot / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((ROOT / name).read_bytes())
            (snapshot / 'tests' / 'value.py').write_text('RESULT = True\n'
                                                         'def check():\n'
                                                         '    if not RESULT:\n'
                                                         '        raise ValueError("product error")\n')
            (snapshot / 'probe.py').write_text('from pathlib import Path\n'
                                               'import subprocess\n'
                                               'import sys\n'
                                               'import unittest\n'
                                               'from value import RESULT\n'
                                               'class Probe(unittest.TestCase):\n' + methods)
            verification = 'probe.Probe.test_check'
            mutant = replace(matrix.CATALOG[0], target_file='tests/value.py', verification=verification,
                             patch_spec=matrix.PatchSpec('True', 'False'))
            nominal = matrix._run(root, snapshot, verification)
            self.assertEqual(nominal, ('survived', None, 0, [verification]))
            row = matrix._run_mutant(root, snapshot, mutant, nominal)
            self.assertEqual((row['status'], row['killed_by'], row['rc']),
                             (status, verification if status == 'killed' else None, 1))

    @staticmethod
    def cli(*args, extra_env=None):
        return subprocess.run([sys.executable, '-B', '-m', 'tests.mutation_kill_matrix', *map(str, args)], cwd=ROOT,
                              env={**os.environ, **(extra_env or {}), 'PYTHONDONTWRITEBYTECODE': '1'},
                              capture_output=True, text=True, timeout=90)


class BoundaryCatalogProbes(unittest.TestCase):
    def test_binary_float_limit(self):
        from tools import converter_closure as closure
        edge = Decimal(str(sys.float_info.max))
        for value in (edge, edge.copy_negate()):
            self.assertEqual(closure.number(value), value)
        with self.assertRaisesRegex(closure.EvidenceError, 'finite number'):
            closure.number(edge.next_plus())

    def test_private_group_accepts_its_owner_as_a_member(self):
        from tools import converter_closure as closure
        caller = SimpleNamespace(pw_name='owner', pw_uid=100, pw_gid=101)
        group = SimpleNamespace(gr_name='owner', gr_mem=['owner'])
        with (patch.object(closure.pwd, 'getpwuid', return_value=caller),
              patch.object(closure.pwd, 'getpwall', return_value=[caller]),
              patch.object(closure.grp, 'getgrgid', return_value=group)):
            self.assertTrue(closure.is_user_private_group(caller.pw_uid, caller.pw_gid))
            group.gr_mem.append('guest')
            self.assertFalse(closure.is_user_private_group(caller.pw_uid, caller.pw_gid))

    def test_installed_release_path_must_be_a_child(self):
        from generators.klayout import release
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.assertEqual(release._release_path(root / 'tech/kit.json', root=root), Path('tech/kit.json'))
            for path in (root, root.with_name('outside')):
                with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                    release._release_path(path, root=root)

    def test_public_input_inventory_keeps_dotfiles(self):
        from checks import status_inputs
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (matrix.GIT_ATTRIBUTES, '.gitignore', 'Makefile'):
                (root / name).touch()
            (root / '.private-folder').mkdir()
            self.assertEqual(set(status_inputs._full_test_paths(root)),
                             {matrix.GIT_ATTRIBUTES, '.gitignore', 'Makefile'})

    def test_release_fragments_keep_the_declared_replacement(self):
        from generators.klayout import release
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'fixture.txt').write_text('before\nnew option\nafter\n')
            groups = [{'fragments': [{'path': 'fixture.txt', 'start': 'new option', 'replacement': 'released option'}]}]
            with patch.object(release, 'ROOT', root):
                projected = release.installed_text('fixture.txt', omitted=groups)
            self.assertEqual(projected, 'before\nreleased option\nafter\n')

    def test_status_binding_changes_with_check_inputs(self):
        from generators.klayout.set_version import bind_inputs
        self.assertNotEqual(bind_inputs(b'page', {'check': 'a' * 64}), bind_inputs(b'page', {'check': 'b' * 64}))

    def test_status_verifier_checks_restored_publication(self):
        from generators.klayout import set_version
        page, companion = b'restored page', b'companion'
        config = (ROOT / 'tech/kit.json').read_bytes()
        version = json.loads(config)['version']
        others = [tag for tag in set_version.release.selectable_versions(json.loads(config)) if tag != version]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for fault, message in ((None, ''), ('page', 'Restored docs/status.md differs'),
                                   ('companion', 'Status companion changed'), ('inputs', 'rebuilt inputs')):
                with self.subTest(fault=fault):
                    commands = []

                    def copy_checkout(source, checkout):
                        (checkout / 'tech').mkdir()
                        (checkout / 'docs').mkdir()
                        (checkout / 'tech/kit.json').write_bytes(config)
                        return checkout

                    def run(command, *, cwd, **_):
                        commands.append(command[2:])
                        if command[-1] == version:
                            (cwd / 'docs/status.md').write_bytes(b'changed' if fault == 'page' else page)
                            (cwd / set_version.STATUS_INPUTS).write_bytes(
                                b'changed' if fault == 'companion' else companion,
                            )

                    expected = {'check': 'original'}
                    with (patch.object(set_version, 'ROOT', root),
                          patch.object(set_version, 'check_pinned_archive'),
                          patch.object(set_version, 'copy_checkout', side_effect=copy_checkout),
                          patch.object(set_version, 'read_companion'),
                          patch.object(set_version, 'matching_inputs', return_value=expected),
                          patch.object(set_version, 'input_digests'),
                          patch.object(set_version, 'bind_inputs', return_value=(
                              {'check': 'changed'} if fault == 'inputs' else expected)),
                          patch('builtins.print')):
                        if fault is None:
                            set_version.verify_status(page, companion, run=run)
                        else:
                            with self.assertRaisesRegex(ValueError, message):
                                set_version.verify_status(page, companion, run=run)
                    self.assertEqual(commands, [['generators.klayout.pdk'],
                                                *(['generators.klayout.set_version', tag] for tag in [*others, version])])


class CompactModelCatalogProbes(unittest.TestCase):
    def test_invalid_audit_length_and_drift_anchor(self):
        from tools import temp_qualification_diag as diag
        fixture = ROOT / 'models/lib/zpdk45.lib'
        with self.assertRaisesRegex(ValueError, 'model length must be finite and positive'):
            diag.audit_model_temperature_params(fixture, 'nfet_core', length_nm=0)
        sample = dict.fromkeys(diag.DC_FIELDS, 1.0)
        sample.update(converged=True, returncode=0, error_summary='')
        baseline = dict.fromkeys(diag.ANCHOR_LIMITS, 1.0)
        self.assertTrue(diag.anchor_drift({27: sample}, baseline)[1])
        for field in baseline:
            with self.subTest(field=field):
                drift, passed = diag.anchor_drift({27: sample}, baseline | {field: 0.0})
                self.assertIsNone(drift[field])
                self.assertFalse(passed)

    def test_temperature_target_requirements(self):
        from tools import temp_autofit as autofit
        row = dict(ioff_ratio_range=[0.5, 1.5], ion_monotonic_tt=True, vsat_zero_min_c=150)
        self.assertIn(27, autofit._target_rows({'27': row}, [27], 'targets'))
        with self.assertRaisesRegex(ValueError, 'missing or unknown thresholds'):
            autofit._target_rows({'85': row}, [85], 'targets')

    def test_zero_value_is_outside_a_log_band(self):
        from tools import temp_autofit as autofit
        self.assertEqual(autofit._band_errors(0, (1, 2), logarithmic=True), (2.0, 2.0))

    def test_temperature_screen_checks_the_preceding_sample(self):
        from tools import temp_autofit as autofit
        nominal = dict(ion_a=2.0, ioff_a=1.0, vth_v=.3, converged=True, returncode=0, error_summary='')
        samples = {25: nominal | {'ion_a': 1.0}, 27: nominal}
        target = dict(ioff_ratio_range=(.5, 1.5), ion_monotonic_tt=True, vsat_zero_min_c=150)
        audit = dict(t_vsat_zero_c=None, at_eff_m_s=0)
        _, _, (row,) = autofit._target_metrics(samples, [27], {27: target}, audit)
        self.assertEqual(row['failed_targets'], ['ion_monotonic_tt'])

    def test_fit_gate_keeps_static_and_nominal_checks(self):
        from tools import temp_autofit as autofit
        nominal = dict.fromkeys(autofit.diagnostics.DC_FIELDS, 1.0)
        sample = dict(nominal, converged=True, returncode=0, error_summary='')
        probe = SimpleNamespace(device='nfet_core', supply_v=1.0)
        metrics = dict(failed_temperatures_c=[], vth_intervals_v_per_c=[], ion_intervals_a_per_c=[])
        for reasons, expected_static in ((['convergence_failure'], 0.0), (['vsat_collapse'], 2.0)):
            with patch.object(autofit.diagnostics, 'evaluate_requalification_gate',
                              return_value=dict(reasons=reasons, metrics=metrics)):
                self.assertEqual(list(autofit._fit_gate_errors(probe, {}, {27: sample}, nominal)),
                                 [(expected_static, expected_static), (0.0, 0.0), (0.0, 0.0)])

    def test_exchange_equal_magnitude_currents(self):
        from checks.models.grid import readers
        row = [0, .002, .25, -11e-9, 9e-9, 2e-9, 11e-9, -9e-9, -2e-9]
        self.assertEqual(readers.exchange_details([row]), [])

    def test_ac_excitation_inventory_and_gate_ratio(self):
        from checks.models.grid import capacitance as cap

        def execute(work, deck):
            work.mkdir()
            (work / 'ngspice.log').touch()
            return {'exit_status': 0}

        readings = dict(d={'g': 2e-15, 'd': -3e-15, 'b': 1e-15}, s={'g': 4e-15, 's': -3e-15, 'b': 1e-15},
                        b={'d': 1e-15, 's': 1e-15})

        def read(path):
            return dict.fromkeys(('normal', 'swapped'), readings[path.parent.name])

        point = cap.points()[0]
        with TemporaryDirectory() as directory, patch.object(cap, 'read', side_effect=read):
            base = Path(directory)
            for gate, expected in ((0, {'d', 's', 'b'}), (1, {'d', 's'})):
                work = base / str(gate)
                work.mkdir()
                row = cap.sample(SimpleNamespace(execute=execute), work, 'fixture.lib', point, gate)
                self.assertEqual(set(row['execution']), expected)
                self.assertEqual(row['capacitances']['normal']['gate_drain_source_ratio'], .5)

    def test_ac_symmetry_coverage_and_values(self):
        from checks.models.grid import capacitance as cap
        values = dict.fromkeys(('cgd_f', 'cgs_f', 'cdb_f', 'csb_f'), 1e-15)
        point = cap.points()[0]
        rows = [dict(point=point, gate_magnitude_v=gate, drain_normalized_v=drain,
                     capacitances={'normal': values, 'swapped': values}) for gate, drain in ((0, 0), (0, 1), (1, 1))]
        with (patch.object(cap, 'symmetry_points', return_value=[point]), patch.object(cap, 'DRAIN_BIASES', (1,))):
            report = cap.symmetry(rows)
            self.assertTrue(report['passed'])
            self.assertEqual(report['worst']['relative'], 0)
            with self.assertRaisesRegex(ValueError, 'symmetry coverage'):
                cap.symmetry(rows + rows[:1])
            with self.assertRaisesRegex(ValueError, 'orientation coverage'):
                cap.symmetry([dict(rows[0], capacitances={'normal': values}), *rows[1:]])

    def test_ac_bank_requires_positive_budget(self):
        from checks.models.thkox import ac_grid
        with self.assertRaisesRegex(ValueError, 'positive per-unit drive budget'):
            list(ac_grid._bank({'budget_uA': 0}, [1]))


class GeometryCatalogProbes(unittest.TestCase):
    def test_filament_offsets_match_ordered_cell_pairs(self):
        from generators.inductor.filaments import _offsets
        for width, expected in ((2, {-1: .25, 0: .5, 1: .25}), (4, {-1.5: .25, -.5: .25, .5: .25, 1.5: .25})):
            with self.subTest(width=width):
                offsets, weights = _offsets(0, 2, width, 2)
                totals = Counter()
                for offset, weight in zip(offsets, weights, strict=True):
                    totals[offset] += weight
                self.assertEqual(totals, expected)

    def test_inductor_refuses_overflowing_aspect_ratio(self):
        from generators.inductor import segments
        wire = segments.Segment((0, 0), (1e150, 0), 0, 1e-200, 1e-200)
        with self.assertRaisesRegex(ValueError, 'aspect ratio'):
            segments.self_inductance_h(wire)

    def test_kelvin_wire_width_includes_cut_enclosures(self):
        from checks.pex import kelvin
        rules = {'cut_size': 20, 'enclosure_two_opposite_sides': 3, 'width': 8}
        inputs = SimpleNamespace(grid=2, value=lambda name, *_: rules[name])
        coupon = kelvin.via_chain(inputs)
        # A 20-unit cut plus two 3-unit enclosures rounds to 28 on the even grid.
        self.assertEqual({width for _, _, width in coupon.spans}, {28})

    def test_device_region_validation_and_substrate_exclusion(self):
        from generators.pex import capacitance as cap
        from tests.test_pex_capacitance import FakeTables
        shape = cap.Shape('wire', 'poly', (2, 1, 6, 12))
        tables = FakeTables()
        plain, _ = cap.extract([shape], tables, 'g', ['poly'])
        self.assertGreater(len(plain), 0)
        screened, _ = cap.extract([shape], tables, 'g', ['poly'], [(0, 0, 8, 13)])
        self.assertEqual(screened, [])
        with self.assertRaisesRegex(ValueError, 'Device regions'):
            cap.extract([shape], tables, 'g', ['poly'], [(0, 0, 0, 13)])

    def test_manhattan_polygon_requires_four_vertices(self):
        from generators.pex.capacitance import polygon_rectangles
        self.assertEqual(polygon_rectangles([[(0, 0), (2, 0), (2, 1), (0, 1)]]), [(0, 0, 2, 1)])
        with self.assertRaisesRegex(ValueError, 'requires Manhattan polygons'):
            polygon_rectangles([[(0, 0), (2, 0), (2, 1)]])

    def test_spef_reports_the_missing_terminal(self):
        from generators.digital.rcx import spef
        with self.assertRaisesRegex(ValueError, r"missing \['pin_b'\], extra \['pin_c'\]"):
            spef._wire('net', SimpleNamespace(landings={'pin_a': 1, 'pin_c': 2}), {'pin_a': 1, 'pin_b': 2}, set())

    def test_section_components_follow_connected_neighbors(self):
        from generators.pex.complete_sections import components
        groups = components(((0, 1), (0, 1), (2,)))
        self.assertEqual(next(groups), [0, 1])
        self.assertEqual(next(groups), [2])
        with self.assertRaises(StopIteration):
            next(groups)

    def test_complete_edge_ownership_requires_the_same_axis(self):
        from generators.pex.capacitance import Edge
        from generators.pex.complete_sections import Ownership, Run, Stretch
        owner = Ownership()
        owner.add(Stretch(0, 0, 10, Run('metal1', 0, 2, 'wire')))
        edge = Edge('wire', 'metal1', 0, 0, 0, 10, -1)
        self.assertTrue(owner.owns_edge(edge, 5, (0, 2)))
        self.assertFalse(owner.owns_edge(replace(edge, axis=1), 5, (0, 2)))

    def test_global_formal_port_binds_the_actual_net(self):
        from checks.lvs import power_erc
        from tests.test_power_erc import CORE
        source = ('.global VSS\n.subckt xtop VDD VSS\nXchild VDD leaf\n.ends\n'
                  '.subckt leaf VSS\n.ends\n')
        manifest = power_erc.parse_manifest(json.dumps({'domains': {'core': CORE}}))
        circuit = power_erc.flatten(source, 'xtop', manifest)
        self.assertEqual([(link.a.name, link.b.name, link.ohms) for link in circuit.links], [('VDD', 'VSS', 0)])

    def test_open_drain_crossing_uses_isolated_bulk_domain(self):
        from tests.test_power_erc import CORE, CROSSING, IO, audit, subcircuit

        manifest = {'domains': {'core': {**CORE, 'shared_ground': True},
                                'io': {**IO, 'power': 'VDD_IO', 'ground': 'VSS', 'shared_ground': True,
                                       'isolated_grounds': ['VSS_IO_WELL']}}}
        header = 'xtop EN PAD_OD VDD VDD_IO VSS'
        driver = ('Mpu SIG_1V0 EN VDD VDD pfet_core', 'Mpd SIG_1V0 EN VSS VSS nfet_core')
        receiver = 'Mod PAD_OD SIG_1V0 VSS {} nfet_thkox'
        source = subcircuit(header + ' VSS_IO_WELL', *driver, receiver.format('VSS_IO_WELL'))
        code, report = audit(source, manifest)
        self.assertEqual(code, 1, report)
        self.assertEqual([(row['rule'], row['terminal'], row['net'], row['domain']) for row in report['violations']],
                         [(CROSSING, 'G', 'SIG_1V0', 'core->io')])

        del manifest['domains']['io']['isolated_grounds']
        code, report = audit(subcircuit(header, *driver, receiver.format('VSS')), manifest)
        self.assertEqual((code, report['violations']), (0, []))

    def test_well_spacing_distinguishes_potential(self):
        from generators.klayout.generate import check_expression
        for kind, property_check in (('space_same_potential', 'props_eq'), ('space_different_potential', 'props_ne')):
            rule = dict(kind=kind, id='fixture', unit='nm', value=20)
            self.assertIn(f', {property_check})', check_expression(rule, 'well', 1))

    def test_cut_enclosure_allows_either_axis(self):
        from generators.klayout.generate import check_expression
        rule = dict(kind='enclosure_two_opposite_sides', id='fixture', unit='nm', value=20, relative_to=['via1'])
        expression = check_expression(rule, 'metal1', 1)
        self.assertEqual(expression.count('.not_inside(metal1)'), 2)
        self.assertEqual(expression.count(' | '), 1)
        self.assertEqual(expression.count(' & '), 1)


class OpenRcxCatalogProbes(unittest.TestCase):
    @staticmethod
    def sample(total, mutual=0):
        return {'signed_error_pct': {'fvm': {'c_total_F': total, 'c_c_F': mutual}}}

    def test_signed_mutual_error_uses_reference_difference(self):
        from tools import openrcx_diagmodel as diag
        sample = diag._comparison((10, diag.base.Capacitance(3e-15, 2e-15)),
                                  {'fvm': dict(r_ohm=10, c_gnd_F=3e-15, c_c_F=3e-15, c_total_F=6e-15)})
        self.assertAlmostEqual(sample['c_c_error_F']['fvm'] / 1e-15, -1)

    def test_total_gate_requires_inclusive_limit_and_real_improvement(self):
        from tools import openrcx_diagmodel as diag
        self.assertTrue(diag._total_gate(self.sample(diag.CORRELATION_LIMIT), self.sample(40)))
        self.assertFalse(diag._total_gate(self.sample(1), self.sample(1)))

    def test_mutual_gate_accepts_exact_limit(self):
        from tools import openrcx_diagmodel as diag
        for error in (diag.MUTUAL_LIMIT, -diag.MUTUAL_LIMIT):
            self.assertTrue(diag._mutual_gate(self.sample(0, error)))
        self.assertFalse(diag._mutual_gate(self.sample(0, None)))

    def test_overlapping_total_windows_are_compatible(self):
        from tools import openrcx_diagmodel as diag
        net = dict(on=self.sample(0), off=self.sample(30), fvm={'c_total_F': 10e-15}, native={'c_total_F': 11e-15})
        report = diag._interlayer_gates({'coupon': {'nets': {'n0': net}}}, ['coupon'])
        self.assertEqual(report['native_fvm_disjoint_total_windows'], [])

    def test_diagnostic_scope_selects_only_interlayer_cases(self):
        from tools import openrcx_diagmodel as diag
        sample = dict(context='inter_layer', layer_delta=1, pitch_multiple=2, diagunder_sensitive=True,
                      nets={'n0': {'on': {'c_c_F': 1e-15}, 'triple': {'c_c_F': 3e-15}}})
        scope = diag._coverage({'coupon': sample, 'via': {'context': 'via'}})
        self.assertEqual(scope['layer_delta_1_offset_2p']['sensitive'], ['coupon'])

    def test_total_failure_distinguishes_additive_ground(self):
        from tools import openrcx_diagmodel as diag
        report = dict(total_cap_gate_status=1, mutual_cap_gate_status=0, baseline_failures=[],
                      live_controls={}, total_cap_failures=['coupon_n0'], additive_ground_nets=['coupon_n0'])
        self.assertEqual(diag._verdict({'typ': report})['qualification_outcome'], 'negative_binary_additive_cgnd')
        report['additive_ground_nets'] = []
        self.assertEqual(diag._verdict({'typ': report})['qualification_outcome'], 'failed_fvm_total_capacitance')

    def test_samples_require_positive_resistance(self):
        from tools import openrcx_diagmodel as diag
        sample = dict(r_ohm=0, c_gnd_F=1e-15, c_c_F=1e-15, c_total_F=2e-15)
        with self.assertRaisesRegex(ValueError, 'resistance or capacitance'):
            diag._sample_result(sample, 'coupon')


class ConverterCatalogProbes(unittest.TestCase):
    def test_pex_timeout_scales_with_the_section_limit(self):
        from examples.mixed.converter import dual_domain_pex as pex
        self.assertEqual(pex.native_timeout(5), 110)

    def test_canonical_pex_keeps_device_calls_and_rc(self):
        from examples.mixed.converter import dual_domain_pex as pex
        body = [['Xdevice', 'px_1_10', 'p', 'device'], ['Rstitch', 'px_1_10', 'px_1_20', '5'],
                ['Cshunt', 'px_1_20', '0', '1p']]
        text = pex.canonical_block('coupon', ['p'], body)
        self.assertIn('Xdevice ', text)
        self.assertEqual(len([line for line in text.splitlines() if line.startswith(('R', 'C'))]), 2)

    def test_standalone_shifter_direction_and_bypass(self):
        from examples.mixed.converter import dual_domain_bench as bench
        controller = '.subckt ramp_ctrl VDD VSS start\n.ends ramp_ctrl\n'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            comparator = root / 'examples/analog/netlist/comparator.spice'
            comparator.parent.mkdir(parents=True)
            comparator.touch()
            with patch.object(bench.converter, 'controller_cdl', return_value=(controller, None)):
                nominal = bench.standalone(root, root, bench.Conditions(), {}, ('', {}))
                bypassed = bench.standalone(root, root, bench.Conditions(), {}, ('', {}), fault='bypassed-shifter')
        self.assertIn('Xup_done VSSC VDDC VSSIO VDDIO core_done io_done IO_UP', nominal.spice)
        self.assertIn('Xdown_start VSSC VDDC VSSIO VDDIO io_start core_start IO_DOWN', nominal.spice)
        self.assertEqual(nominal.probes['core_start'], 'xdut.core_start')
        self.assertNotIn('Xdown_start', bypassed.spice)
        self.assertEqual(bypassed.probes['core_start'], 'xdut.io_start')

    def test_mapped_controller_uses_typical_liberty(self):
        from examples.mixed.converter import dual_domain_bench as bench
        library = Mock()
        with (TemporaryDirectory() as directory, patch.object(bench, 'read', return_value=library),
              patch.object(bench, 'synthesis', return_value='fixture'),
              patch.object(bench, 'native'), patch.object(bench, 'executable', return_value='yosys')):
            work = Path(directory)
            (work / 'synth.json').write_text('{"modules":{"ramp_ctrl":{}}}')
            module, _ = bench.mapped_controller(work, work, 1)
            self.assertEqual(module, {})
        library.path.assert_called_once_with('tt')


class LibertyCatalogProbes(unittest.TestCase):
    def test_switch_inverter_resolves_both_inputs(self):
        from checks.liberty.validation import switch_function
        for state in (0, 1):
            self.assertEqual(switch_function('INV_X1', {'A': state}), 1 - state)

    def test_interpolation_compares_delay_and_transition_values(self):
        from checks.liberty import check, interpolation
        from generators.digital.liberty import writer
        from tests.test_liberty import fixture
        observed = 0.125
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tt.lib').write_text(writer.emit(fixture(names=('INV_X1',))))
            with patch.object(check, 'measure_key', return_value=observed), patch('builtins.print'):
                interpolation.measure(root, root, corners=('tt',), arcs_per_corner=1)
            rows = json.loads((root / 'interpolation.json').read_bytes())['rows']
        self.assertEqual(Counter(row['kind'] for row in rows), {'delay': 4, 'transition': 4})
        for row in rows:
            self.assertAlmostEqual(row['absolute_difference_ns'], abs(row['interpolated_ns'] - observed))


class SramCatalogProbes(unittest.TestCase):
    def test_unretained_trial_requires_six_cells(self):
        from tests.test_v30_sram_reduction_equivalence import comparison
        from tools import sram_reduction_equivalence as harness
        record = comparison(harness.Probe('8x4', 'tt', 0, 0, 1))
        record.update(active_row_retained=False, retained_cell_count=5)
        with self.assertRaisesRegex(ValueError, 'Invalid retained bitcell evidence'):
            harness.compare_record(record)

    def test_p99_uses_nearest_rank(self):
        from tools import sram_reduction_equivalence as harness
        rows = [harness.residual('delay_ps', str(index), 100, measured)
                for index, measured in enumerate((99.5, 100.25, 100.75))]
        self.assertEqual(harness.distributions(rows, [], [])['distributions']['delay_ps']['p99_abs'], .75)

    def test_disturb_control_requires_a_readback_failure(self):
        from tests.test_v30_sram_reduction_equivalence import comparison
        from tools import sram_reduction_equivalence as harness
        self.assertTrue(harness.control_detected('disturb', [comparison(failed=True)]))
        self.assertFalse(harness.control_detected('disturb', [comparison(bad_timing=True)]))

    def test_receipt_dispatches_a2_to_its_verifier(self):
        from tools import sram_reduction_equivalence as harness
        record = {'kind': 'a2-equivalence'}
        with patch.object(harness, 'verify_a2_payload', return_value='verified') as verify:
            self.assertEqual(harness.verify_payload(record), 'verified')
        verify.assert_called_once_with(record)

    def test_spot_receipt_checks_schema_and_selection(self):
        from tools import sram_reduction_equivalence as harness
        payload = dict(schema=2, band_policy=harness.BAND_POLICY, sffs_matrix=True, members=list(harness.MEMBERS),
                       corners=list(harness.SFFS_CORNERS), ran_controls=False, tool={}, inputs={}, stamps=[], slices={},
                       comparisons={}, slice_control=None, a2=None, summary={})
        # Stop after the receipt header so these checks need no measured data.
        with patch.object(harness, 'validate_tool', side_effect=ValueError('tool validation reached')):
            for record, message in ((payload, 'tool validation reached'),
                                    (payload | {'schema': 1}, 'Unknown receipt schema'),
                                    (payload | {'members': payload['members'][:1]}, 'spot matrix selection')):
                with self.assertRaisesRegex(ValueError, message):
                    harness.verify_payload(record)

    def test_retained_sites_keep_the_active_row(self):
        from generators.sram.timing.reduce_path import retained_cells
        bundle = SimpleNamespace(words=8, bits=4, cards=[], cells={})
        self.assertEqual(retained_cells(bundle, 2, 0, retain_active_row=False), {(2, 0), (2, 1), (3, 0), (3, 1), (7, 0), (7, 1)})

    def test_template_normalizes_extracted_storage_wire_names(self):
        from generators.sram.timing.reduce_path import cell_template
        from tests.test_v30_sram_reduction_equivalence import fixture

        def template(tap):
            bundle = fixture(additional=(f'Rstorage Q00 {tap} 100', f'Ctap {tap} VSS 0.2f'))
            return cell_template(bundle, (0, 0))

        self.assertIn('q_wire0', template('rc90_0'))
        self.assertEqual(template('rc91_0'), template('rc92_0'))

    def test_slice_digest_binds_mos_parameters(self):
        from generators.sram.timing import reduce_path
        from tests.test_v30_sram_reduction_equivalence import bind, fixture
        bundle = fixture()
        initial = reduce_path.slice_digests(bundle)
        self.assertEqual(reduce_path.verify_slice_isomorphism(bundle, expected=initial), initial)
        line = next(row for row in bundle.circuit.splitlines() if row.startswith(b'XXsite00_Mqdown '))
        changed = bundle.circuit.replace(line, line.replace(b'W=90n', b'W=95n'), 1)
        self.assertNotEqual(changed, bundle.circuit)
        updated = bind(changed, bundle.aliases, bundle.contract)
        with self.assertRaisesRegex(ValueError, 'digest differs from its reference'):
            reduce_path.verify_slice_isomorphism(updated, expected=initial)

    def test_family_loader_identifies_the_member_records(self):
        from generators.sram import install
        master = tuple(install._FAMILY_LIBRARIES)[-1]
        library = install._FAMILY_LIBRARIES[master]
        records = (install._VIEW_RECORD, 'liberty/record.json')
        with (TemporaryDirectory() as directory, patch.object(install, '_loader_inputs'),
              patch.object(install, '_standard_pair', return_value={}),
              patch.object(install, '_read_bytes', return_value=b'fixture'),
              patch.object(install, '_macro_bindings', return_value=(None, {})),
              patch.object(install, '_view_names', return_value=('lef/fixture.lef',))):
            root = Path(directory)
            text = install._family_loader_bytes(root, {master: (root, None, {})}, Path('generation')).decode()
        for record in records:
            self.assertIn(f'# SHA-256 {library / record} {sha256(b"fixture").hexdigest()}', text)

    def test_qualifier_propagates_missing_dependencies(self):
        from tools import sram_a2_release
        absent = ModuleNotFoundError(name='checks.sram.timing.check')
        broken = ModuleNotFoundError(name='unavailable_dependency')
        with patch.object(sram_a2_release, 'import_module', side_effect=[absent, broken]):
            self.assertIsNone(sram_a2_release._qualifier())
            with self.assertRaises(ModuleNotFoundError) as caught:
                sram_a2_release._qualifier()
        self.assertIs(caught.exception, broken)

    def test_install_checks_partially_present_legacy_views(self):
        from tools import sram_a2_release
        install = sram_a2_release.install
        with TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / install._VIEW_LIBRARY
            legacy.mkdir(parents=True)
            with (patch.object(install, 'verify_views', side_effect=ValueError('broken legacy kit')),
                  patch.object(install, 'install_member_views') as publish,
                  patch.object(install, 'verify_member_views')):
                with self.assertRaisesRegex(ValueError, 'broken legacy kit'):
                    sram_a2_release._install(root, 'fixture', root / 'published')
            publish.assert_not_called()

    def test_pipeline_receipt_keeps_canonical_bytes(self):
        from tools import sram_a2_release
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'receipt.json'
            sram_a2_release._atomic_json(path, {'ready': True})
            self.assertEqual(path.read_bytes(), b'{"ready":true}\n')


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.baseline = self.root / 'baseline.json'
        self.candidate = self.root / 'candidate.json'
        self.report = self.payload()
        self.write(self.baseline, self.report)

    def payload(self, *, domain=None, shard=None):
        return {'schema_version': 1, 'catalog_sha256': matrix.CATALOG_SHA256, 'source_sha256': 'c' * 64,
                'domain': domain, 'slice': shard, 'results': [{'mutant_id': item.mutant_id, 'status': 'killed',
                                                               'killed_by': item.verification, 'rc': 1, 'wall_s': 0.1}
                                                              for item in matrix.select(domain, shard)]}

    def write(self, path, report):
        path.write_bytes(canonical(matrix.seal(report)))

    def check(self, *args):
        return MutationCatalogTests.cli('check-retirement', '--baseline', self.baseline,
                                        '--candidate', self.candidate, *args)

    def test_accepts_identical_and_strict_superset_only(self):
        self.write(self.candidate, self.report)
        self.assertEqual(self.check().returncode, 0)
        first = dict(self.report['results'][0])
        last = self.report['results'][-1]
        self.report['results'][0].update(status='survived', killed_by=None, rc=0)
        self.write(self.candidate, self.report)
        rejected = self.check()
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(json.loads(rejected.stdout)['regressions'], [first['mutant_id']])
        self.write(self.baseline, self.report)
        self.report['results'][0] = first
        self.write(self.candidate, self.report)
        self.assertEqual(self.check().returncode, 0)
        last.update(status='error', killed_by=None, rc=None)
        self.write(self.candidate, self.report)
        rejected = self.check()
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(json.loads(rejected.stdout)['regressions'], [last['mutant_id']])

    def freeze_fixture(self):
        checkout = self.root / 'checkout'
        mutant = matrix.CATALOG[0]
        target = checkout / mutant.target_file
        target.parent.mkdir(parents=True)
        target.write_bytes((ROOT / mutant.target_file).read_bytes())
        test = checkout / 'tests' / 'control.py'
        test.parent.mkdir()
        (test.parent / '__init__.py').touch()
        report_path = self.root / 'one-slot.json'
        args = ['freeze', '--domain', 'strict_io', '--slice', '1/70', '--out', str(report_path),
                '--verify-with', 'tests.control.Control']
        return checkout, mutant.mutant_id, test, report_path, args

    def test_freeze_preserves_source_mtime_and_isolates_verifier_fixture_writes(self):
        checkout, mutant_id, test, report_path, args = self.freeze_fixture()
        (checkout / 'fixture').touch()
        target = checkout / matrix.CATALOG[0].target_file
        stamp = 1_600_000_000_123_456_789
        os.utime(target, ns=(stamp, stamp))
        code = ('from pathlib import Path\n'
                'import unittest\n'
                'from checks.contract_core import is_strict_int\n'
                'class Control(unittest.TestCase):\n'
                '    def test_fixture(self):\n'
                '        self.assertEqual(Path("fixture").read_bytes(), b"")\n'
                '        Path("fixture").write_bytes(b"changed")\n'
                '    def test_control(self):\n'
                f'        self.assertEqual(Path({matrix.CATALOG[0].target_file!r}).stat().st_mtime_ns, {stamp})\n')
        with patch.object(matrix, 'ROOT', checkout), redirect_stdout(StringIO()):
            for assertion, expected in (('        self.assertTrue(is_strict_int(1))\n', ('survived', None, 0)),
                                        ('        self.assertFalse(is_strict_int(True))\n',
                                         ('killed', 'tests.control.Control.test_control', 1))):
                with self.subTest(status=expected[0]):
                    test.write_text(code + assertion)
                    self.assertEqual(matrix.main(args), 0)
                    _, rows = matrix._read_report(report_path)
                    row = rows[mutant_id]
                    self.assertEqual((row['status'], row['killed_by'], row['rc']), expected)
        self.assertEqual(target.stat().st_mtime_ns, stamp)

    def test_freeze_and_retirement_reject_discovery_failure_and_skipped_assertion(self):
        checkout, mutant_id, test, report_path, args = self.freeze_fixture()
        code = ('import subprocess, sys, unittest\n'
                'from checks.contract_core import is_strict_int\n'
                'class Control(unittest.TestCase):\n'
                '    def test_assertion(self):\n'
                '        self.assertFalse(is_strict_int(True))\n')
        with patch.object(matrix, 'ROOT', checkout):
            test.write_text(code)
            with redirect_stdout(StringIO()):
                self.assertEqual(matrix.main(args), 0)
            _, rows = matrix._read_report(report_path)
            baseline = rows[mutant_id]
            self.assertEqual(baseline['status'], 'killed')
            self.report['results'][0] = baseline
            self.write(self.baseline, self.report)
            for altered, reason in (
                (code + 'if is_strict_int(True):\n'
                 '    subprocess.run([sys.executable, "-c", "raise SystemExit(7)"], check=True)\n',
                 'discovery: CalledProcessError'),
                (code.replace('        self.assertFalse', '        if is_strict_int(True):\n'
                              '            self.skipTest("resource unavailable")\n'
                              '        self.assertFalse'), 'test inventory changed'),
            ):
                with self.subTest(reason=reason):
                    test.write_text(altered)
                    diagnostic = StringIO()
                    with redirect_stdout(StringIO()), redirect_stderr(diagnostic):
                        self.assertEqual(matrix.main(args), 1)
                    self.assertIn(reason, diagnostic.getvalue())
                    _, rows = matrix._read_report(report_path)
                    candidate = rows[mutant_id]
                    self.assertEqual((candidate['status'], candidate['killed_by'], candidate['rc']), ('error', None, 1))
                    self.report['results'][0] = candidate
                    self.write(self.candidate, self.report)
                    rejected = self.check()
                    self.assertEqual(rejected.returncode, 1)
                    self.assertEqual(json.loads(rejected.stdout), {'regressions': [mutant_id], 'errors': [mutant_id]})

    def test_freeze_and_retirement_require_clean_replay_for_exceptions(self):
        checkout, mutant_id, test, report_path, args = self.freeze_fixture()
        fixture = self.root / 'independent.json'
        events = self.root / 'events.log'
        raw = b'{}\n'
        common = ('from pathlib import Path\n'
                  'import unittest\n'
                  f'fixture = Path({str(fixture)!r})\n'
                  'def note(event):\n'
                  f'    with Path({str(events)!r}).open("a") as log:\n'
                  '        print(event, file=log)\n')
        controls = (
            (
                'independent receipt at discovery',
                'from checks.contract_core import verify_pinned_report\n'
                'note("discovery")\n'
                f'verify_pinned_report(fixture.read_bytes(), {sha256(raw).hexdigest()!r}, {{}})\n'
                'class Control(unittest.TestCase):\n'
                '    def test_control(self):\n'
                '        note("body")\n'
                '        fixture.write_bytes(b"changed")\n',
                ['discovery', 'body', 'discovery', 'discovery'],
                'discovery: EvidenceError',
            ),
            (
                'missing fixture in test body',
                'class Control(unittest.TestCase):\n'
                '    def test_control(self):\n'
                '        note("body")\n'
                '        fixture.read_bytes()\n'
                '        fixture.unlink()\n',
                ['body', 'body', 'body'],
                'Control.test_control: FileNotFoundError',
            ),
        )
        with patch.object(matrix, 'ROOT', checkout):
            test.write_text('from checks.contract_core import EvidenceError, load_json_bounded\n'
                            'import unittest\n'
                            'try:\n'
                            '    load_json_bounded(b"{}", max_bytes=True)\n'
                            'except EvidenceError as error:\n'
                            '    if str(error) != "invalid JSON limits":\n'
                            '        raise\n'
                            'class Control(unittest.TestCase):\n'
                            '    def test_control(self):\n'
                            '        pass\n')
            with redirect_stdout(StringIO()):
                self.assertEqual(matrix.main(args), 0)
            _, rows = matrix._read_report(report_path)
            baseline = rows[mutant_id]
            self.assertEqual((baseline['status'], baseline['killed_by'], baseline['rc']),
                             ('killed', 'tests.control.Control', 1))
            self.report['results'][0] = baseline
            self.write(self.baseline, self.report)
            for name, code, expected_events, reason in controls:
                with self.subTest(control=name):
                    fixture.write_bytes(raw)
                    events.write_text('')
                    test.write_text(common + code)
                    diagnostic = StringIO()
                    with redirect_stdout(StringIO()), redirect_stderr(diagnostic):
                        self.assertEqual(matrix.main(args), 1)
                    self.assertIn('unmodified replay failed', diagnostic.getvalue())
                    self.assertIn(reason, diagnostic.getvalue())
                    self.assertEqual(events.read_text().splitlines(), expected_events)
                    _, rows = matrix._read_report(report_path)
                    candidate = rows[mutant_id]
                    self.assertEqual((candidate['status'], candidate['killed_by'], candidate['rc']), ('error', None, 1))
                    self.report['results'][0] = candidate
                    self.write(self.candidate, self.report)
                    rejected = self.check()
                    self.assertEqual(rejected.returncode, 1, rejected.stderr)
                    self.assertEqual(json.loads(rejected.stdout), {'regressions': [mutant_id], 'errors': [mutant_id]})

    def test_freeze_replays_an_assertion_about_an_unavailable_verifier(self):
        checkout, mutant_id, test, report_path, args = self.freeze_fixture()
        helper = self.root / 'verify.py'
        events = self.root / 'events.log'
        helper.write_text('from pathlib import Path\n'
                          f'with Path({str(events)!r}).open("a") as log:\n'
                          '    print("helper ran", file=log)\n')
        with patch.object(matrix, 'ROOT', checkout), redirect_stdout(StringIO()):
            test.write_text('import unittest\n'
                            'from checks.contract_core import is_strict_int\n'
                            'class Control(unittest.TestCase):\n'
                            '    def test_control(self):\n'
                            '        self.assertFalse(is_strict_int(True))\n')
            self.assertEqual(matrix.main(args), 0)
            _, rows = matrix._read_report(report_path)
            baseline = rows[mutant_id]
            self.assertEqual(baseline['status'], 'killed')
            self.report['results'][0] = baseline
            self.write(self.baseline, self.report)
            test.write_text('from pathlib import Path\n'
                            'import subprocess, sys, unittest\n'
                            f'helper = Path({str(helper)!r})\n'
                            'class Control(unittest.TestCase):\n'
                            '    def test_control(self):\n'
                            '        rc = subprocess.run([sys.executable, str(helper)]).returncode\n'
                            '        self.assertEqual(rc, 0)\n'
                            '        helper.unlink()\n')
            diagnostic = StringIO()
            with redirect_stderr(diagnostic):
                self.assertEqual(matrix.main(args), 1)
        self.assertIn('unmodified replay failed', diagnostic.getvalue())
        self.assertIn('AssertionError', diagnostic.getvalue())
        self.assertEqual(events.read_text().splitlines(), ['helper ran'])
        _, rows = matrix._read_report(report_path)
        candidate = rows[mutant_id]
        self.assertEqual((candidate['status'], candidate['killed_by'], candidate['rc']), ('error', None, 1))
        self.report['results'][0] = candidate
        self.write(self.candidate, self.report)
        rejected = self.check()
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertEqual(json.loads(rejected.stdout), {'regressions': [mutant_id], 'errors': [mutant_id]})

    def test_freeze_and_retirement_reject_a_one_invocation_verifier_outage(self):
        checkout, mutant_id, test, report_path, args = self.freeze_fixture()
        helper = self.root / 'verify.py'
        events = self.root / 'events.log'
        helper.write_text('from pathlib import Path\n'
                          'import sys\n'
                          f'events = Path({str(events)!r})\n'
                          'outage = events.exists() and len(events.read_text().splitlines()) == 1\n'
                          'with events.open("a") as log:\n'
                          '    print(sys.argv[1], "outage" if outage else "pass", Path.cwd(), sep="\\t", file=log)\n'
                          'sys.exit(7 if outage else 0)\n')
        test.write_text(
            'import subprocess, sys, unittest\n'
            'from checks.contract_core import is_strict_int\n'
            'class Control(unittest.TestCase):\n'
            '    def test_control(self):\n'
            f'        rc = subprocess.run([sys.executable, {str(helper)!r}, str(is_strict_int(True))]).returncode\n'
            '        self.assertEqual(rc, 0)\n'
        )
        diagnostic = StringIO()
        with patch.object(matrix, 'ROOT', checkout), redirect_stdout(StringIO()), redirect_stderr(diagnostic):
            self.assertEqual(matrix.main(args), 1)
        self.assertIn('mutant failure did not repeat', diagnostic.getvalue())
        runs = [line.split('\t') for line in events.read_text().splitlines()]
        self.assertEqual([run[:2] for run in runs],
                         [['False', 'pass'], ['True', 'outage'], ['False', 'pass'], ['True', 'pass']])
        self.assertEqual(len({run[2] for run in runs}), 4)
        _, rows = matrix._read_report(report_path)
        candidate = rows[mutant_id]
        self.assertEqual((candidate['status'], candidate['killed_by'], candidate['rc']), ('error', None, 1))
        self.report['results'][0] = candidate
        self.write(self.candidate, self.report)
        rejected = self.check()
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertEqual(json.loads(rejected.stdout), {'regressions': [mutant_id], 'errors': [mutant_id]})

    def test_rejects_missing_duplicate_and_wrong_catalog(self):
        for control in ('missing', 'duplicate', 'catalog'):
            with self.subTest(control=control):
                payload = self.payload()
                first = payload['results'][0]['mutant_id']
                if control == 'missing':
                    payload['results'].pop(0)
                    diagnostic = first
                elif control == 'duplicate':
                    payload['results'][-1] = payload['results'][0]
                    diagnostic = f'duplicate mutant_id: {first}'
                else:
                    payload['catalog_sha256'] = '0' * 64
                    diagnostic = 'catalog_sha256'
                self.write(self.candidate, payload)
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(diagnostic, result.stderr)

    def test_rejects_invalid_seals_types_and_links(self):
        raw = self.baseline.read_bytes()
        for broken, diagnostic in (
            (b' ' + raw, 'canonical'),
            (raw.replace(b'"wall_s":0.1', b'"wall_s":0.2', 1), 'seal_sha256'),
            (raw.replace(b'"rc":1', b'"rc":1,"rc":1', 1), 'duplicate JSON key'),
            (raw.replace(b'0.1', b'NaN', 1), 'nonfinite'),
            (raw.replace(b'0.1', b'1e999', 1), 'nonfinite'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.candidate.write_bytes(broken)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(diagnostic, result.stderr)
        payload = self.payload()
        payload['results'][0]['rc'] = True
        self.write(self.candidate, payload)
        self.assertIn('invalid matrix verdict', self.check().stderr)
        self.candidate.unlink()
        self.candidate.symlink_to(self.baseline)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Symlink', result.stderr)

    def test_merges_complete_disjoint_shards_with_a_common_source(self):
        other = self.root / 'other.json'
        self.write(self.candidate, self.payload(shard=(1, 2)))
        self.write(other, self.payload(shard=(2, 2)))
        self.assertEqual(self.check('--candidate', other).returncode, 0)
        incomplete = self.check()
        self.assertEqual(incomplete.returncode, 1)
        self.assertIn('inventory mismatch', incomplete.stderr)
        overlap = self.check('--candidate', self.candidate)
        self.assertEqual(overlap.returncode, 1)
        self.assertIn('duplicate mutant_id across shards', overlap.stderr)
        self.write(other, {**self.payload(shard=(2, 2)), 'source_sha256': 'b' * 64})
        self.assertIn('one source_sha256', self.check('--candidate', other).stderr)

    def test_output_refuses_leaf_and_parent_symlinks(self):
        real = self.root / 'real'
        real.mkdir()
        target = real / 'missing.json'
        self.candidate.symlink_to(target)
        parent_link = self.root / 'link'
        parent_link.symlink_to(real, target_is_directory=True)
        for out in (self.candidate, parent_link / target.name):
            with self.subTest(out=out), self.assertRaisesRegex(ValueError, 'Symlink'):
                matrix._publish(out, self.report)
            self.assertFalse(target.exists())


class BoundaryFuzzerTests(unittest.TestCase):
    def test_all_named_faults_refused_in_isolated_sandboxes(self):
        seen = []
        def observed(fixture):
            seen.append(fixture.output.parent.parent)
            return strict_verifier(fixture)
        self.assertEqual(tuple(fuzzer.FAULTS), tuple(REFUSALS))
        self.assertEqual(fuzzer.run(replace(boundary_spec(), verify=observed)), 14)
        self.assertEqual(sorted(Counter(seen).values()), [1] * 15 + [2])
        clobber = fuzzer.FAULTS.index('existing_output_clobber') + 1
        self.assertEqual(seen[clobber], seen[clobber + 1])
        self.assertTrue(all(not path.exists() for path in seen))

    def test_callable_can_write_logs_and_temp_files_in_each_case(self):
        seen = []
        def verify(fixture):
            root = fixture.root
            self.assertEqual(root, fixture.output.parent.parent)
            self.assertEqual(Path.cwd(), outer)
            self.assertEqual(tempfile.gettempdir(), directory)
            self.assertEqual({key: os.environ[key] for key in temp_env}, temp_env)
            with tempfile.NamedTemporaryFile(dir=root) as temporary:
                self.assertEqual(Path(temporary.name).parent, root)
            (root / 'verification.log').touch()
            seen.append(root)
            return strict_verifier(fixture)
        cwd = Path.cwd()
        with TemporaryDirectory() as directory:
            outer = Path(directory)
            temp_env = dict.fromkeys(('TMPDIR', 'TEMP', 'TMP'), directory)
            with patch.dict(os.environ, temp_env), patch.object(tempfile, 'tempdir', directory):
                os.chdir(outer)
                try:
                    spec = replace(boundary_spec(), verify=verify)
                    self.assertEqual(fuzzer.run(spec), 14)
                    self.assertEqual(sorted(Counter(seen).values()), [1] * 15 + [2])
                    self.assertEqual(list(outer.iterdir()), [])
                    self.assertEqual(Path.cwd(), outer)
                    self.assertEqual(tempfile.gettempdir(), directory)
                    self.assertEqual(os.environ['TMPDIR'], directory)
                    with self.assertRaisesRegex(fuzzer.BoundaryFailure, 'got 0'):
                        fuzzer.run(replace(spec, verify=lambda fixture: 0))
                    self.assertEqual(Path.cwd(), outer)
                    self.assertEqual(tempfile.gettempdir(), directory)
                    self.assertEqual(os.environ['TMPDIR'], directory)
                finally:
                    os.chdir(cwd)

    def test_callable_leaves_concurrent_relative_writes_in_the_caller_directory(self):
        entered = Event()
        written = Event()
        def audit():
            self.assertTrue(entered.wait(10))
            Path('audit.log').write_text('caller activity\n')
            written.set()
        def verify(fixture):
            entered.set()
            self.assertTrue(written.wait(10))
            return strict_verifier(fixture)
        cwd = Path.cwd()
        with TemporaryDirectory() as directory:
            caller = Path(directory)
            os.chdir(caller)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    audit_result = pool.submit(audit)
                    self.assertEqual(fuzzer.run(replace(boundary_spec(), verify=verify)), 14)
                    audit_result.result(timeout=10)
                self.assertEqual((caller / 'audit.log').read_text(), 'caller activity\n')
            finally:
                os.chdir(cwd)

    def test_callable_cannot_use_concurrent_stderr_as_its_refusal(self):
        entered = Event()
        written = Event()
        caller_stderr = StringIO()
        def audit():
            self.assertTrue(entered.wait(10))
            print('NaN constant', file=sys.stderr)
            written.set()
        def verify(fixture):
            if b'NaN' in fixture.input.read_bytes():
                entered.set()
                self.assertTrue(written.wait(10))
                return 2
            return strict_verifier(fixture)
        with redirect_stderr(caller_stderr), ThreadPoolExecutor(max_workers=1) as pool:
            audit_result = pool.submit(audit)
            with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^json_nan_constant: .*got 2: $'):
                fuzzer.run(replace(boundary_spec(), verify=verify))
            audit_result.result(timeout=10)
        self.assertEqual(caller_stderr.getvalue(), 'NaN constant\n')

    def test_duplicate_key_respects_the_contract_separator_spacing(self):
        def spaced(document):
            return (json.dumps(document, sort_keys=True, allow_nan=False) + '\n').encode()
        def build(root):
            fixture = build_fixture(root)
            document = json.loads(fixture.input.read_bytes())
            refresh(document, spaced)
            fixture.input.write_bytes(spaced(document))
            return fixture
        def verify(fixture, *, allow_duplicates=False):
            return strict_verifier(fixture, encode_record=spaced, accept_duplicate=allow_duplicates)
        refusals = {**REFUSALS, 'duplicate_json_key': '^(duplicate key|noncanonical input)$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals, encode=spaced,
                       refresh=lambda document: refresh(document, spaced))
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^duplicate_json_key: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, allow_duplicates=True)))

    def test_duplicate_key_preserves_the_raw_payload_digest(self):
        def verify(fixture, *, allow_duplicates=False):
            return strict_verifier(fixture, hash_payload_bytes=True, accept_duplicate=allow_duplicates)
        refusals = {**REFUSALS, 'duplicate_json_key': '^invalid signed payload$',
                    'stale_sha256_digest': '^invalid signed payload$'}
        spec = replace(boundary_spec(), verify=verify, refusals=refusals, refresh_duplicate=refresh)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^duplicate_json_key: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, allow_duplicates=True)))

    def test_duplicate_refresh_cannot_change_an_undeclared_field(self):
        def drift(document):
            document['payload']['voltage'] = True
            refresh(document)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^duplicate_json_key: .*outside its declared bindings'):
            fuzzer.run(replace(boundary_spec(), refresh_duplicate=drift))

    def test_extra_json_member_is_independent_of_directory_inventory(self):
        def verify(fixture, *, accept_extra=False):
            return strict_verifier(fixture, accept_extra=accept_extra, package_members={'in', 'out'})
        spec = replace(boundary_spec(), verify=verify)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^unexpected_extra_field: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, accept_extra=True)))

    def test_boolean_probe_preserves_the_value_checked_by_other_invariants(self):
        def build(root, member):
            fixture = build_fixture(root)
            document = json.loads(fixture.input.read_bytes())
            document['payload'].update(count=len(member), member=member)
            refresh(document)
            fixture.input.write_bytes(canonical(document))
            return fixture
        spec = replace(boundary_spec(), build=lambda root: build(root, 'a'),
                       verify=lambda fixture: strict_verifier(fixture, check_count=True))
        self.assertEqual(fuzzer.run(spec), 14)
        permissive = replace(spec, verify=lambda fixture: strict_verifier(
            fixture, check_count=True, accept_boolean=True))
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^bool_for_int_field: .*got 0'):
            fuzzer.run(permissive)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^bool_for_int_field: .*0 or 1'):
            fuzzer.run(replace(permissive, build=lambda root: build(root, 'abc')))

    def test_fixture_cannot_mutate_an_external_hard_link(self):
        with TemporaryDirectory() as directory:
            external = Path(directory) / 'outside.json'
            external.write_bytes(b'external content')
            def build(root):
                fixture = build_fixture(root)
                fixture.input.unlink()
                fixture.input.hardlink_to(external)
                return fixture
            with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^valid_fixture: .*input with one link'):
                fuzzer.run(replace(boundary_spec(), build=build))
            self.assertEqual(external.read_bytes(), b'external content')

    def test_each_of_fourteen_planted_acceptances_stops_immediately(self):
        cases = list(REFUSALS)
        cases.insert(cases.index('existing_output_clobber'), None)
        writable_parent = 'world_writable_parent_0777'
        cases.insert(cases.index(writable_parent), writable_parent)
        for invocation, fault in enumerate(cases, 2):
            if fault is None:
                continue
            with self.subTest(fault=fault):
                calls = []

                def planted(fixture):
                    calls.append(fixture)
                    if len(calls) == invocation:
                        return 0
                    return strict_verifier(fixture)

                with self.assertRaisesRegex(fuzzer.BoundaryFailure, f'^{fault}: .*got 0'):
                    fuzzer.run(replace(boundary_spec(), verify=planted))
                self.assertEqual(len(calls), invocation)

    def test_nonzero_with_an_unrelated_diagnostic_cannot_mask_a_fault(self):
        for diagnostic in ('', 'invalid file size'):
            with self.subTest(diagnostic=diagnostic):
                def refusal(fixture):
                    if b'NaN' in fixture.input.read_bytes():
                        return _refusal(diagnostic)
                    return strict_verifier(fixture)
                with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^json_nan_constant:'):
                    fuzzer.run(replace(boundary_spec(), verify=refusal))

    def test_callable_cli_cannot_hide_a_survivor_with_system_exit(self):
        def verify(fixture):
            if b'NaN' in fixture.input.read_bytes():
                sys.exit(0)
            return strict_verifier(fixture)

        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^json_nan_constant: .*got 0'):
            fuzzer.run(replace(boundary_spec(), verify=verify))

    def test_refusal_after_clobbering_output_fails(self):
        def clobber(fixture):
            if fixture.output.exists():
                fixture.output.write_bytes(b'changed\n')
            return strict_verifier(fixture)

        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber:.*changed'):
            fuzzer.run(replace(boundary_spec(), verify=clobber))

    def test_refusal_after_updating_its_own_valid_receipt_fails(self):
        def record_attempt(fixture):
            if fixture.output.is_file():
                try:
                    receipt = json.loads(fixture.output.read_bytes())
                except json.JSONDecodeError:
                    pass
                else:
                    if receipt.get('accepted') is True:
                        receipt['attempts'] = receipt.get('attempts', 0) + 1
                        fixture.output.write_bytes(canonical(receipt))
            return strict_verifier(fixture)

        with TemporaryDirectory() as directory:
            fixture = build_fixture(Path(directory))
            self.assertEqual(record_attempt(fixture).status, 0)
            self.assertEqual(fixture.output.read_bytes(), canonical({'accepted': True}))
            result = record_attempt(fixture)
            self.assertEqual((result.status, result.diagnostics), (2, ('output already exists',)))
            self.assertEqual(fixture.output.read_bytes(), canonical({'accepted': True, 'attempts': 1}))
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber:.*changed'):
            fuzzer.run(replace(boundary_spec(), verify=record_attempt))

    def test_existing_output_clobber_is_independent_of_publication_sidecar(self):
        def build(root):
            fixture = build_fixture(root)
            document = json.loads(fixture.input.read_bytes())
            document['payload']['member'] = root.name
            refresh(document)
            fixture.input.write_bytes(canonical(document))
            (root / 'pending').write_bytes(b'ready\n')
            return fixture

        def binding(source):
            raw = source.read_bytes()
            return {'input_sha256': sha256(raw).hexdigest(), 'input_path': str(source),
                    'serial': json.loads(raw)['payload']['member']}

        def verify(fixture, *, replace_output=False):
            output = fixture.output
            pending = fixture.root / 'pending'
            sidecar = output.with_name('index.json')
            staging = fixture.root / 'staging'
            existing = output.is_file()
            if existing and (json.loads(output.read_bytes()) != binding(fixture.input)
                             or sidecar.exists() or staging.exists() or not pending.is_file()):
                return _refusal('already published')
            result = strict_verifier(fixture, replace_output=replace_output)
            if result.diagnostics == ('output already exists',):
                return _refusal('already published')
            if result.status == 0:
                output.write_bytes(canonical(binding(fixture.input)))
                sidecar.write_bytes(canonical({'receipt': output.name}))
                staging.mkdir()
                staged = staging / 'entries'
                staged.mkdir()
                (staged / 'receipt').write_bytes(output.read_bytes())
                (staged / 'receipt').chmod(0o444)
                (staged / 'output-link').symlink_to(output.parent, target_is_directory=True)
                staged.chmod(0o555)
                staging.chmod(0o555)
                pending.unlink()
            return result

        refusals = {**REFUSALS, 'existing_output_clobber': '^already published$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, replace_output=True)))

    def test_existing_output_clobber_is_independent_of_publication_xattrs(self):
        attributes = {'user.catalog': b'original', 'user.pending': b'ready'}

        def catalog_entries(root):
            return root / 'catalog', root / 'catalog' / 'catalog.json'

        def build(root):
            fixture = build_fixture(root)
            catalog, index = catalog_entries(root)
            catalog.mkdir(mode=0o700)
            index.write_bytes(canonical({'entries': []}))
            index.chmod(0o600)
            for entry in (root, catalog, index):
                for name, value in attributes.items():
                    os.setxattr(entry, name, value, follow_symlinks=False)
            if links == 'retained':
                fixture.output.with_name('current.json').hardlink_to(index)
            return fixture

        def binding(fixture, generation):
            _, index = catalog_entries(fixture.root)
            return {'input': str(fixture.input), 'sha256': sha256(fixture.input.read_bytes()).hexdigest(),
                    'catalog_inode': index.lstat().st_ino, 'generation': generation}

        def verify(fixture, *, replace_output=False):
            catalog, index = catalog_entries(fixture.root)
            entries = (fixture.root, catalog, index)
            staged = fixture.output.with_name('staged-catalog.json')
            retry = fixture.output.is_file()
            if retry:
                if json.loads(fixture.output.read_bytes()) != binding(fixture, 1) or staged.exists():
                    return _refusal('already published')
                if links == 'retained' and not index.samefile(fixture.output.with_name('current.json')):
                    return _refusal('already published')
                for entry in entries:
                    names = os.listxattr(entry, follow_symlinks=False)
                    if 'user.published' in names:
                        return _refusal('already published')
                    self.assertEqual({name: os.getxattr(entry, name, follow_symlinks=False)
                                      for name in names if name.startswith('user.')}, attributes)
                self.assertEqual(index.read_bytes(), canonical({'entries': []}))
                self.assertEqual(stat.S_IMODE(index.lstat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(catalog.lstat().st_mode), 0o700)
            result = strict_verifier(fixture, replace_output=replace_output)
            if result.diagnostics == ('output already exists',):
                retries.append((result.status, json.loads(fixture.output.read_bytes())['generation']))
                return _refusal('already published')
            if result.status == 0:
                fixture.output.write_bytes(canonical(binding(fixture, 2 if retry else 1)))
                if retry:
                    retries.append((result.status, json.loads(fixture.output.read_bytes())['generation']))
                elif links == 'temporary':
                    staged.hardlink_to(index)
                for entry in entries:
                    os.setxattr(entry, 'user.published', b'true', follow_symlinks=False)
                    os.setxattr(entry, 'user.catalog', b'changed', follow_symlinks=False)
                    os.removexattr(entry, 'user.pending', follow_symlinks=False)
                index.chmod(0o444)
                catalog.chmod(0o555)
            return result

        refusals = {**REFUSALS, 'existing_output_clobber': '^already published$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals)
        iterdir = Path.iterdir

        def sorted_entries(path):
            return iter(sorted(iterdir(path)))

        # Visit the catalog before the sibling directory that holds the staging link.
        with patch.object(Path, 'iterdir', sorted_entries):
            for links in ('single', 'temporary', 'retained'):
                with self.subTest(links=links, publisher='strict'):
                    retries = []
                    self.assertEqual(fuzzer.run(spec), 14)
                    self.assertEqual(retries, [(2, 1)])
                with self.subTest(links=links, publisher='permissive'):
                    retries = []
                    with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber: .*got 0'):
                        fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, replace_output=True)))
                    self.assertEqual(retries, [(0, 2)])

    def test_existing_output_clobber_preserves_an_external_catalog_link(self):
        catalog_bytes = canonical({'entries': []})
        original_attrs = {'user.state': b'pending'}
        original_mtime = 1_700_000_000_000_000_000

        def attributes(path):
            return {name: os.getxattr(path, name) for name in os.listxattr(path) if name.startswith('user.')}

        def catalog_state(path):
            info = path.stat()
            return (info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns,
                    path.read_bytes(), attributes(path))

        with TemporaryDirectory() as directory:
            external = Path(directory) / 'external.json'

            def build(root):
                fixture = build_fixture(root)
                catalog = root / 'catalog.json'
                catalog.write_bytes(catalog_bytes)
                catalog.chmod(0o600)
                os.setxattr(catalog, 'user.state', b'pending')
                os.utime(catalog, ns=(original_mtime, original_mtime))
                fixture.output.with_name('current.json').hardlink_to(catalog)
                return fixture

            def receipt(fixture, generation):
                return {'sha256': sha256(fixture.input.read_bytes()).hexdigest(), 'generation': generation}

            def verify(fixture, *, replace_output=False):
                nonlocal published_state
                catalog = fixture.root / 'catalog.json'
                alias = fixture.output.with_name('current.json')
                retry = fixture.output.is_file()
                if retry:
                    self.assertEqual(json.loads(fixture.output.read_bytes()), receipt(fixture, 1))
                    for entry in (catalog, alias):
                        self.assertFalse(entry.samefile(external))
                        self.assertEqual(catalog_state(entry)[2:],
                                         (0o600, original_mtime, catalog_bytes, original_attrs))
                    self.assertEqual(catalog_state(external), published_state)
                    self.assertEqual(external.stat().st_nlink, 1)
                    self.assertTrue(catalog.samefile(alias))
                result = strict_verifier(fixture, replace_output=replace_output)
                if result.status == 0:
                    fixture.output.write_bytes(canonical(receipt(fixture, 2 if retry else 1)))
                    if not retry:
                        external.unlink(missing_ok=True)
                        external.hardlink_to(catalog)
                        if mutate_metadata:
                            os.setxattr(catalog, 'user.state', b'committed')
                            os.setxattr(catalog, 'user.published', b'true')
                            catalog.chmod(0o444)
                            published_mtime = original_mtime + 1_000_000_000
                            os.utime(catalog, ns=(published_mtime, published_mtime))
                        published_state = catalog_state(external)
                if retry:
                    retries.append((result.status, json.loads(fixture.output.read_bytes())['generation']))
                return result

            spec = replace(boundary_spec(), build=build, verify=verify)
            for mutate_metadata in (True, False):
                with self.subTest(mutate_metadata=mutate_metadata, publisher='strict'):
                    published_state = None
                    retries = []
                    self.assertEqual(fuzzer.run(spec), 14)
                    self.assertEqual(retries, [(2, 1)])
                    self.assertEqual(catalog_state(external), published_state)
                with self.subTest(mutate_metadata=mutate_metadata, publisher='permissive'):
                    published_state = None
                    retries = []
                    with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber: .*got 0'):
                        fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, replace_output=True)))
                    self.assertEqual(retries, [(0, 2)])
                    self.assertEqual(catalog_state(external), published_state)

    def test_world_writable_parent_checks_other_write_without_group_write(self):
        modes = []

        def build(root):
            fixture = build_fixture(root)
            fixture.output.parent.chmod(0o755)
            return fixture

        def verify(fixture, *, write_bits=stat.S_IWGRP | stat.S_IWOTH, create_output=False):
            mode = stat.S_IMODE(fixture.output.parent.stat().st_mode)
            result = strict_verifier(fixture, write_bits=write_bits)
            if mode != 0o755:
                if create_output:
                    fixture.output.touch()
                modes.append((mode, result.status, fixture.output.exists()))
            return result

        spec = replace(boundary_spec(), build=build, verify=verify)
        self.assertEqual(fuzzer.run(spec), 14)
        self.assertEqual(modes, [(0o777, 2, False), (0o757, 2, False)])
        modes.clear()
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^world_writable_parent_0777: .*0757.*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, write_bits=stat.S_IWGRP)))
        self.assertEqual(modes, [(0o777, 2, False), (0o757, 0, True)])
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^world_writable_parent_0777: .*created an output'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, create_output=True)))

    def test_world_writable_parent_preserves_private_group_permissions(self):
        def build(root):
            fixture = build_fixture(root)
            fixture.output.parent.chmod(0o700)
            return fixture

        def verify(fixture, *, reject_other_write=True):
            unsafe = stat.S_IRGRP | stat.S_IWGRP
            if reject_other_write:
                unsafe |= stat.S_IWOTH
            if fixture.output.parent.stat().st_mode & unsafe:
                return _refusal('unsafe mode')
            return strict_verifier(fixture, write_bits=0)

        refusals = {**REFUSALS, 'world_writable_parent_0777': '^unsafe mode$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^world_writable_parent_0777: .*0702.*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, reject_other_write=False)))

    def test_leaf_symlink_preserves_the_resolved_manifests_relative_member(self):
        def build(root):
            fixture = build_fixture(root)
            (fixture.input.parent / 'sample').write_text('manifest member\n')
            return fixture

        def verify(fixture, *, follow_leaf=False):
            if not fixture.input.resolve().is_relative_to(fixture.root):
                return _refusal('invalid input manifest')
            return strict_verifier(fixture, follow_leaf=follow_leaf, require_member=True)

        refusals = {**REFUSALS, 'symlink_input_leaf': '^invalid input manifest$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^symlink_input_leaf: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, follow_leaf=True)))

    def test_parent_symlink_preserves_a_manifest_member_above_the_input_directory(self):
        def build(root):
            fixture = build_fixture(root)
            shared = root / 'shared'
            shared.mkdir()
            (shared / 'sample').write_text('manifest member\n')
            document = json.loads(fixture.input.read_bytes())
            document['payload']['member'] = '../shared/sample'
            refresh(document)
            fixture.input.write_bytes(canonical(document))
            return fixture

        def verify(fixture, *, follow_parent=False):
            if not fixture.input.resolve().is_relative_to(fixture.root):
                return _refusal('invalid input manifest')
            return strict_verifier(fixture, follow_parent=follow_parent, require_member=True)

        refusals = {**REFUSALS, 'symlink_input_leaf': '^invalid input manifest$',
                    'symlink_input_parent': '^(input parent is a link|invalid input manifest)$'}
        spec = replace(boundary_spec(), build=build, verify=verify, refusals=refusals)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^symlink_input_parent: .*got 0'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, follow_parent=True)))

    def test_prepared_symlink_targets_preserve_fixed_package_inventory(self):
        def build(root):
            fixture = build_fixture(root)
            alternate = root / 'alternate'
            alternate.mkdir()
            (alternate / fixture.input.name).write_bytes(fixture.input.read_bytes())
            return fixture

        def target(fixture, fault):
            return Path('alternate', fixture.input.name) if fault == 'symlink_input_leaf' else Path('alternate')

        def verify(fixture, **options):
            if not fixture.input.resolve().is_relative_to(fixture.root):
                return _refusal('invalid input manifest')
            return strict_verifier(fixture, package_members={'in', 'alternate', 'out'}, **options)

        spec = replace(boundary_spec(), build=build, verify=verify, symlink_target=target)
        self.assertEqual(fuzzer.run(spec), 14)
        for fault, options in (('symlink_input_leaf', {'follow_leaf': True}),
                               ('symlink_input_parent', {'follow_parent': True})):
            with self.subTest(fault=fault), self.assertRaisesRegex(fuzzer.BoundaryFailure, f'^{fault}: .*got 0'):
                fuzzer.run(replace(spec, verify=lambda fixture: verify(fixture, **options)))

    def test_planted_boolean_coercion_and_symlink_following_are_detected(self):
        for fault, options in (('bool_for_int_field', {'accept_boolean': True}),
                               ('symlink_input_parent', {'follow_parent': True})):
            with self.subTest(fault=fault):
                def permissive(fixture):
                    return strict_verifier(fixture, **options)

                with self.assertRaisesRegex(fuzzer.BoundaryFailure, f'^{fault}: .*got 0'):
                    fuzzer.run(replace(boundary_spec(), verify=permissive))

    def test_planted_nonfinite_number_acceptance_is_detected_with_a_current_digest(self):
        for fault, token in (('json_nan_constant', 'NaN'), ('json_infinity_constant', 'Infinity'),
                             ('json_float_overflow_1e999', '1e999')):
            with self.subTest(fault=fault):
                def permissive(fixture):
                    return strict_verifier(fixture, accept_number=token)

                with self.assertRaisesRegex(fuzzer.BoundaryFailure, f'^{fault}: .*got 0'):
                    fuzzer.run(replace(boundary_spec(), verify=permissive))

    def test_existing_receipt_directory_must_keep_its_contents(self):
        def verify_directory(fixture, *, clobber=False):
            if clobber and fixture.output.is_dir():
                (fixture.output / 'receipt.json').unlink()
            result = strict_verifier(fixture)
            if result.status == 0:
                raw = fixture.output.read_bytes()
                fixture.output.unlink()
                fixture.output.mkdir()
                (fixture.output / 'receipt.json').write_bytes(raw)
            return result

        spec = replace(boundary_spec(), verify=verify_directory, directory_output=True)
        self.assertEqual(fuzzer.run(spec), 14)
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^existing_output_clobber:.*changed'):
            fuzzer.run(replace(spec, verify=lambda fixture: verify_directory(fixture, clobber=True)))

    def test_array_receipt_uses_indexed_field_paths(self):
        def build_array(root):
            fixture = build_fixture(root)
            fixture.input.write_bytes(canonical([json.loads(fixture.input.read_bytes())]))
            return fixture

        spec = replace(boundary_spec(), build=build_array,
                       verify=lambda fixture: strict_verifier(fixture, array_root=True),
                       integer_field=(0, 'payload', 'count'), required_field=(0, 'payload', 'member'),
                       digest_field=(0, 'sha256'), number_field=(0, 'payload', 'voltage'),
                       refresh=lambda document: refresh(document[0]),
                       refresh_numeric=lambda document, encode: refresh(document[0], encode))
        self.assertEqual(fuzzer.run(spec), 14)

    def test_command_verifier_receives_sandbox_paths_and_diagnostics(self):
        code = ('import os, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from pathlib import Path\n'
                'from tests.test_mutation_matrix_and_fuzzer import strict_verifier, fuzzer\n'
                'assert Path.cwd() == Path(sys.argv[2]) == Path(os.environ["TMPDIR"])\n'
                'assert os.environ["OMP_THREAD_LIMIT"] == "1"\n'
                'result = strict_verifier(fuzzer.BoundaryFixture(Path(sys.argv[3]), Path(sys.argv[4])))\n'
                'for diagnostic in result.diagnostics:\n'
                '    print(diagnostic, file=sys.stderr)\n'
                'sys.exit(result.status)\n')
        command = (sys.executable, '-B', '-c', code, str(ROOT), '{root}', '{input}', '{output}')
        self.assertEqual(fuzzer.run(replace(boundary_spec(), verify=command)), 14)

    def test_command_timeout_reaps_a_detached_child(self):
        code = ('from pathlib import Path\n'
                'import subprocess, sys\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],'
                ' start_new_session=True)\n'
                'Path(sys.argv[1]).write_text(str(child.pid))\n')
        with TemporaryDirectory() as directory:
            pid_file = Path(directory) / 'child.pid'
            spec = replace(boundary_spec(), timeout=3, verify=(sys.executable, '-B', '-c', code, str(pid_file)))
            with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^valid_fixture: .*timed out'):
                fuzzer.run(spec)
            self.assertFalse((Path('/proc') / pid_file.read_text()).exists())

    def test_clean_fixture_verification_precedes_faults(self):
        with self.assertRaisesRegex(fuzzer.BoundaryFailure, '^valid_fixture:'):
            fuzzer.run(replace(boundary_spec(), verify=lambda fixture: 2))
