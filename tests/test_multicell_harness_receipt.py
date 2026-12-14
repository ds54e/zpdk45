# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the multicell harness publishes only verified receipts."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_artifact_ledger import synthetic_receipt
from tools import multicell_fast_harness as harness


class MulticellHarnessReceiptTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.out / 'receipt.json'
        self.receipt = synthetic_receipt(0.05)
        self.original = json.dumps(self.receipt).encode('utf-8')
        self.path.write_bytes(self.original)
        self.assertTrue(harness.verify_receipt(json.loads(self.path.read_bytes()), root=harness.ROOT))

    def test_refused_run_preserves_receipt(self):
        for env, arguments, reason in (
            ({}, {}, 'OMP_THREAD_LIMIT=1'),
            ({'OMP_THREAD_LIMIT': '1'}, {'audit_fraction': 0}, 'positive audit fraction'),
            ({'OMP_THREAD_LIMIT': '1'}, {'half_window_ps': 3}, 'positive power-of-two'),
        ):
            with self.subTest(reason=reason), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(harness.EquivalenceError, reason):
                    harness.run_harness(self.out, **arguments)
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_publish_only_after_verification(self):
        with (patch.dict(os.environ, {'OMP_THREAD_LIMIT': '1'}),
              patch.object(harness, 'pinned_ngspice', return_value=(None, harness.NGSPICE_VERSION)) as pin,
              patch.object(harness, 'run_combinational_suite', return_value=self.receipt['combinational']) as comb,
              patch.object(harness, 'run_sequential_suite', return_value=self.receipt['sequential']) as seq,
              patch.object(harness, 'verify_receipt', wraps=harness.verify_receipt) as verify):
            for name, step in (('simulator', pin), ('combinational', comb), ('sequential', seq), ('verification', verify)):
                with self.subTest(step=name):
                    step.side_effect = RuntimeError('simulated failure')
                    with self.assertRaisesRegex(RuntimeError, 'simulated failure'):
                        harness.run_harness(self.out)
                    step.side_effect = None
                    self.assertEqual(self.path.read_bytes(), self.original)

            with self.path.open('rb') as previous:
                new = harness.run_harness(self.out, half_window_ps=16)
                self.assertEqual(previous.read(), self.original)
            verify.assert_called_with(new, root=harness.ROOT)
        self.assertEqual(new, dict(self.receipt, half_window_ps=16))
        self.assertEqual(json.loads(self.path.read_bytes()), new)
        self.assertEqual(list(self.out.iterdir()), [self.path])
