# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the comparator OpenROAD launcher without running native tools."""
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.mixed import comparator_routing


class ComparatorRoutingTests(unittest.TestCase):
    def test_only_route_relaxes_openmp_limit_and_unchecked_failure_is_logged(self):
        argv = ['openroad', '-exit', 'route.tcl']
        failed = CompletedProcess(argv, 1, 'route stdout', 'route stderr')
        (ROOT/'build').mkdir(exist_ok=True)
        with (TemporaryDirectory(dir=ROOT/'build') as directory,
              patch.dict(os.environ, OMP_THREAD_LIMIT='1'),
              patch.object(comparator_routing, 'executable', return_value='openroad'),
              patch.object(comparator_routing.subprocess, 'run', return_value=failed) as run):
            work = Path(directory)
            result = comparator_routing.run_openroad(work, 'route.tcl', 'route.log', check=False)
            self.assertIs(result, failed)
            self.assertEqual(run.call_args.args[0], argv)
            self.assertEqual(run.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '2')
            self.assertEqual((work/'route.log').read_text(), 'route stdout\nroute stderr')
            self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '1')

            with self.assertRaisesRegex(RuntimeError, r'Native command failed; see .*/route\.log'):
                comparator_routing.run_openroad(work, 'route.tcl', 'route.log')

            run.return_value = CompletedProcess(['openroad', '-exit', 'inspect-odb.tcl'], 0, 'readback', '')
            self.assertEqual(comparator_routing.readback(work), 'readback')
            self.assertEqual(run.call_args.args[0], run.return_value.args)
            self.assertEqual(run.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '1')
