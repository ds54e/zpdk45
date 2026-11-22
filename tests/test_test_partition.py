# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The cost split preserves discovery, corner samples and original full sweeps."""
import os
import unittest
from unittest.mock import patch
from run_tests import plan, FULL_ONLY, SHARDED, execute
from sampling_support import points, shard


class PartitionTests(unittest.TestCase):
    def test_partition_preserves_all_ids_and_drawn_shards(self):
        fast = plan('fast'); full = plan('full')
        self.assertEqual({j[0] for j in full}-{j[0] for j in fast}, FULL_ONLY)
        for identity in SHARDED:
            self.assertEqual([(i,n) for name,i,n in full if name==identity], [(i,4) for i in range(4)])
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE':'fast'}):
            self.assertEqual(points([0,9],[2,4,6],[1,3,5,7],[8]),[0,9,1,3,5])
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE':'full'}):
            self.assertEqual(points([0,9],[2,4,6],[1,3,5,7],[8]),[0,9,2,4,6,1,3,5,7,8])
        parts=[]
        for index in range(4):
            with patch.dict(os.environ, {'ZPDK45_TEST_SHARD':str(index),'ZPDK45_TEST_SHARDS':'4'}):
                parts.extend(shard(range(19)))
        self.assertEqual(sorted(parts),list(range(19)))

    def test_runner_detects_failing_test(self):
        # unittest's failed import is a real failure, never a skipped job.
        with patch.dict(os.environ):
            result=execute(('nonexistent_test_module.Control.test_failure',0,1),'fast')
        self.assertEqual(result['status'],'fail')
        self.assertIn('ERROR',result['output'])
