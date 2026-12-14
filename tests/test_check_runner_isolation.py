# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native checks without tools leave existing build evidence intact."""
from pathlib import Path
from shutil import copytree, ignore_patterns
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all as runner
from tests import test_check_runner


class CheckRunnerIsolationTests(unittest.TestCase):
    def test_native_checks_preserve_existing_build_files(self):
        source = runner.ROOT
        workspace = self.enterContext(TemporaryDirectory())
        existing = copytree(source, Path(workspace)/'existing', ignore=ignore_patterns(
            '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
        build = existing/'build'
        sentinels = {
            'checks/lvs/error.log': b'prior LVS evidence\n',
            'models/libraries.json': b'{"prior": "model libraries"}\n',
            'checks/fill/row.gds': b'\x00prior fill layout\xff',
        }
        for name, data in sentinels.items():
            path = build/name
            path.parent.mkdir(parents=True)
            path.write_bytes(data)

        checks = {name: runner.CHECKS[name] for name in ('lvs', 'models/libraries', 'fill')}
        launches = []
        launch = runner.launch_check

        def observe_launch(argv, *, name, **kwargs):
            checkout = runner.ROOT
            clean = not (checkout/'build').exists()
            code = launch(argv, name=name, **kwargs)
            launches.append((name, checkout, argv, clean, code))
            return code

        test = test_check_runner.ResultTests('test_every_registered_native_check_without_tools_is_could_not_run')
        self.addCleanup(test.doCleanups)
        with patch.multiple(runner, ROOT=existing, CHECKS=checks, launch_check=observe_launch):
            test.test_every_registered_native_check_without_tools_is_could_not_run()

        self.assertEqual({name: (build/name).read_bytes() for name in sentinels}, sentinels)
        self.assertEqual({path.relative_to(build).as_posix() for path in build.rglob('*') if path.is_file()},
                         set(sentinels))
        self.assertEqual([name for name, *_ in launches], list(checks))
        checkouts = {checkout for _, checkout, *_ in launches}
        self.assertEqual(len(checkouts), 1)
        self.assertTrue(checkouts.isdisjoint({source, existing}))
        for name, checkout, argv, clean, code in launches:
            with self.subTest(name=name):
                self.assertIn(str(checkout/runner.SCRIPTS[name]), argv)
                self.assertTrue(clean)
                self.assertEqual(code, 2)
