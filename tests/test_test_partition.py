# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The cost split preserves discovery, corner samples and original full sweeps."""
import os
import unittest
from unittest.mock import patch
from run_tests import CLASS_FIXTURES, FULL_ONLY, SHARDED, execute, execute_group, group_jobs, plan
from sampling_support import points, shard


class PartitionTests(unittest.TestCase):
    def test_partition_preserves_all_ids_and_drawn_shards(self):
        fast = plan('fast'); full = plan('full')
        self.assertEqual({j[0] for j in full}-{j[0] for j in fast}, FULL_ONLY)
        for mode, jobs in (('fast', fast), ('full', full)):
            groups = group_jobs(jobs)
            self.assertCountEqual([job for group in groups for job in group], jobs)
            for identity in SHARDED:
                with self.subTest(mode=mode, shard_test=identity):
                    self.assertEqual([group for group in groups if group[0][0] == identity],
                                     [[(identity, i, 4)] for i in range(4)])
            for name in CLASS_FIXTURES:
                with self.subTest(mode=mode, class_name=name):
                    self.assert_fixture_group(mode, name, jobs, groups)
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE':'fast'}):
            self.assertEqual(points([0,9],[2,4,6],[1,3,5,7],[8]),[0,9,1,3,5])
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE':'full'}):
            self.assertEqual(points([0,9],[2,4,6],[1,3,5,7],[8]),[0,9,2,4,6,1,3,5,7,8])
        parts=[]
        for index in range(4):
            with patch.dict(os.environ, {'ZPDK45_TEST_SHARD':str(index),'ZPDK45_TEST_SHARDS':'4'}):
                parts.extend(shard(range(19)))
        self.assertEqual(sorted(parts),list(range(19)))

    def assert_fixture_group(self, mode, name, jobs, groups):
        selected = [job for job in jobs if job[0].rpartition('.')[0] == name]
        if mode == 'full':
            self.assertTrue(selected, f'Full test partition has no methods for fixture class {name}')
        self.assertEqual([group for group in groups if group[0][0].rpartition('.')[0] == name],
                         [selected] if selected else [])

    def test_full_partition_rejects_missing_fixture_class(self):
        missing = 'test_sram_liberty_release.RenamedFixture'
        jobs = plan('full')
        with self.assertRaisesRegex(
                AssertionError, r'no methods for fixture class test_sram_liberty_release\.RenamedFixture'):
            self.assert_fixture_group('full', missing, jobs, group_jobs(jobs))

    def test_runner_detects_failing_test(self):
        # unittest's failed import is a real failure, never a skipped job.
        first = ('nonexistent_test_module.Control.test_failure', 0, 1)
        other = ('nonexistent_test_module.Control.test_other', 0, 1)
        with patch.dict(os.environ):
            single = execute(first, 'fast')
            grouped = execute_group([first, other], 'fast')
        for job, result in zip((first, first, other), (single, *grouped), strict=True):
            with self.subTest(job=job):
                self.assertEqual(result['test'], job[0])
                self.assertEqual(result['status'], 'fail')
                self.assertIn('ERROR', result['output'])
        self.check_grouped_fixture_results()

    def check_grouped_fixture_results(self):
        def visit(stage):
            events.append(stage)
            if stage == fault:
                raise RuntimeError(f'{stage} control')

        class Fixture(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                cls.addClassCleanup(visit, 'class cleanup')
                visit('class setup')
                events.append(tuple(os.environ[name] for name in (
                    'ZPDK45_TEST_MODE', 'ZPDK45_TEST_SHARD', 'ZPDK45_TEST_SHARDS')))

            @classmethod
            def tearDownClass(cls):
                visit('class teardown')

            def setUp(self):
                self.addCleanup(visit, 'method cleanup')
                visit('method setup')
                if fault == 'first setup' and self.id().endswith('.test_first'):
                    visit('first setup')

            def tearDown(self):
                if self.id().endswith('.test_first'):
                    visit('first teardown')

            def test_first(self):
                visit('first body')
                if fault == 'assertion':
                    self.fail('assertion control')
                with self.subTest(sample=7):
                    if fault == 'subtest failure':
                        self.fail('subtest failure control')
                    visit('subtest error')
                self.addCleanup(visit, 'first cleanup')

            def test_second(self):
                visit('second body')

        for fault, verdicts in (
            (None, ('pass', 'pass')),
            ('assertion', ('fail', 'pass')),
            ('subtest failure', ('fail', 'pass')),
            ('subtest error', ('fail', 'pass')),
            ('first setup', ('fail', 'pass')),
            ('first teardown', ('fail', 'pass')),
            ('first cleanup', ('fail', 'pass')),
            ('class setup', ('fail', 'fail')),
            ('class teardown', ('fail', 'fail')),
            ('class cleanup', ('fail', 'fail')),
        ):
            orders = [('test_first', 'test_second')]
            if fault is None:
                orders.append(('test_second', 'test_first'))
            for order in orders:
                with self.subTest(fault=fault, order=order):
                    events = []
                    tests = [Fixture(method) for method in order]
                    jobs = [(test.id(), 0, 1) for test in tests]
                    with (patch.dict(os.environ),
                          patch('run_tests.time.monotonic', side_effect=(0, 4, 6, 7)),
                          patch.object(unittest.defaultTestLoader, 'loadTestsFromNames',
                                       return_value=unittest.TestSuite(tests)) as loader):
                        rows = execute_group(jobs, 'full')
                    loader.assert_called_once_with([job[0] for job in jobs])
                    self.assertEqual([row['test'] for row in rows], [job[0] for job in jobs])
                    self.assertEqual([row['status'] for row in rows], list(verdicts))
                    self.assertEqual([row['shard'] for row in rows], [0, 0])
                    self.assertEqual([row['wall_seconds'] for row in rows],
                                     [4, 0] if fault == 'class setup' else [4, 3])
                    self.assertEqual(events.count('class setup'), 1)
                    self.assertEqual(events.count('class cleanup'), 1)
                    self.assertEqual(events[0], 'class setup')
                    self.assertEqual(events[-1], 'class cleanup')
                    if fault == 'class setup':
                        self.assertEqual(events, ['class setup', 'class cleanup'])
                    else:
                        self.assertIn(('full', '0', '1'), events)
                        self.assertEqual(events.count('method setup'), 2)
                        self.assertEqual(events.count('method cleanup'), 2)
                        self.assertEqual(events[-2], 'class teardown')
                    if fault is None:
                        self.assertEqual([step for step in events if step in ('first body', 'second body')],
                                         [method.removeprefix('test_') + ' body' for method in order])
                    else:
                        for status, row in zip(verdicts, rows, strict=True):
                            self.assertEqual(f'{fault} control' in row['output'], status == 'fail')
                        if fault.startswith('subtest'):
                            self.assertIn('(sample=7)', rows[0]['output'])
