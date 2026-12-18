# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Planning and piece verification must preserve completed SRAM receipts."""
from hashlib import sha256
import json
import subprocess
import sys
import unittest

from generators.sram import _a2_helpers
from tests import test_sram_a2_release as fixtures
from tools import sram_a2_release


class ReceiptIsolation(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.A2Release()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.out = self.fixture.out
        self.out.mkdir()

    def dry_run(self, jobs, code):
        receipt = self.out / 'pipeline-result.json'
        original = b'{"mode": "run", "status": "pass"}\n'
        receipt.write_bytes(original)
        result = subprocess.run(
            [sys.executable, '-B', sram_a2_release.__file__, 'run', '--master', 'ZPDK45_SRAM_8X2',
             '--dry-run', '--allow-incomplete-dry-run', '--piece-store', self.fixture.store,
             '--jobs', jobs, '--kit', self.fixture.kit, '--out', self.out],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(receipt.read_bytes(), original)
        return result.stderr

    def test_dry_run_preserves_completed_run(self):
        for jobs, code in ((self.fixture.work / 'missing', 2), (self.fixture.jobs, 0)):
            with self.subTest(jobs=jobs):
                self.dry_run(jobs, code)
                plan = json.loads((self.out / 'pipeline-plan-result.json').read_bytes())
                self.assertEqual(plan['mode'], 'plan')
                self.assertEqual(plan['status'], 'fail' if code else 'pass')
                if code:
                    self.assertIn('expected a directory', plan['error'])

    def test_refused_output_preserves_completed_run(self):
        diagnostic = self.dry_run(self.out, 2)
        self.assertIn('must be separate', diagnostic)
        refusal, = self.fixture.work.glob('pipeline-result.*.json')
        self.assertIn(str(refusal), diagnostic)
        self.assertEqual(json.loads(refusal.read_bytes())['mode'], 'plan')

    def test_verify_only_preserves_completed_reduction(self):
        source = self.fixture.narrow_pieces()
        shard = next(iter(self.fixture.shards))
        receipt = self.out / 'reduce-status.json'
        original = json.dumps(dict(status='complete', complete=True, collection_json_sha256='a' * 64)).encode()
        args = ['reduce', '--master', fixtures.NARROW, '--verify-only', '--jobs', '1',
                '--freeze', str(self.fixture.jobs / 'freeze.json'), '--piece-store', str(self.fixture.store),
                '--out', str(self.out)]
        for code in (0, 2):
            with self.subTest(code=code):
                if code:
                    (source / shard / '.complete').unlink()
                receipt.write_bytes(original)
                self.assertEqual(_a2_helpers.main(args), code)
                self.assertEqual(receipt.read_bytes(), original)
                report = json.loads((self.out / 'reduce-verify-status.json').read_bytes())
                self.assertEqual(report['status'], 'failed' if code else 'complete')
                self.assertEqual(report['invalid_shards'], [shard] if code else [])

    def test_run_writes_both_receipts_with_collection_digest(self):
        self.fixture.narrow_pieces()
        self.fixture.stage_stubs()
        self.fixture.command(['run', '--master', fixtures.NARROW, '--piece-store', self.fixture.store,
                              '--jobs', self.fixture.jobs, '--kit', self.fixture.kit, '--out', self.out])
        run = json.loads((self.out / 'pipeline-result.json').read_bytes())
        collected = self.out / 'collected'
        reduction = json.loads((collected / 'reduce-status.json').read_bytes())
        digest = sha256((collected / 'collection.json').read_bytes()).hexdigest()
        self.assertEqual((run['mode'], run['status'], run['collection_sha256']), ('run', 'pass', digest))
        self.assertIs(reduction['complete'], True)
        self.assertEqual(reduction['collection_json_sha256'], digest)
