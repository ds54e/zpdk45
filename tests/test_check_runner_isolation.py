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
from tools import artifact_ledger as ledger


SOURCE_ONLY_CHECKS = ('drc', 'models/grid', 'models', 'models/noise', 'models/thkox', 'sram/assembled')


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


class SourceOnlyInputTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', {'TOOLS_CACHE': str(self.workspace/'absent-cache')}))

    def test_import_edits_invalidate_only_affected_source_checks(self):
        checkout = copytree(runner.ROOT, self.workspace/'checkout', ignore=ignore_patterns(
            '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
        baseline = runner.input_digests(checkout, SOURCE_ONLY_CHECKS)
        self.assertEqual(baseline.keys(), set(SOURCE_ONLY_CHECKS))

        affected = {
            'checks/mixed/execution.py': {'models/grid', 'models', 'models/noise', 'models/thkox', 'sram/assembled'},
            'checks/mixed/process_watchdog.py': {'models/grid', 'models', 'models/noise', 'models/thkox',
                                                 'sram/assembled'},
            'checks/models/live_spice.py': {'models'},
            'tests/test_thkox_boundary_closure.py': {'drc'},
            'checks/models/grid/readers.py': {'models/grid', 'models/thkox'},
            'checks/models/junction/layout.py': {'models/thkox'},
        }
        for relative, expected in affected.items():
            with self.subTest(path=relative):
                path = checkout/relative
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b'\n# Changed dependency.\n')
                    current = runner.input_digests(checkout, SOURCE_ONLY_CHECKS)
                finally:
                    path.write_bytes(original)
                self.assertEqual(current.keys(), baseline.keys())
                self.assertEqual({name for name in current if current[name] != baseline[name]}, expected)

    def test_source_checks_digest_transitive_local_imports(self):
        root = runner.ROOT
        read_bytes = Path.read_bytes
        hashed = set()

        def record_read(path):
            if path.suffix == '.py':
                hashed.add(path.relative_to(root).as_posix())
            return read_bytes(path)

        for name in SOURCE_ONLY_CHECKS:
            with self.subTest(check=name):
                hashed.clear()
                with patch.object(Path, 'read_bytes', record_read):
                    self.assertIn(name, runner.input_digests(root, (name,)))

                entrypoint = root/runner.SCRIPTS[name]
                scripts = {runner.SCRIPTS[name]}
                scripts.update(path for path, owner in runner.CHILD_SCRIPTS.items() if owner == name)
                if name != 'models':
                    # Check the companion modules in each selected check directory,
                    # including the thick-oxide bench and its installed-check callers.
                    scripts.update(path.relative_to(root).as_posix() for path in entrypoint.parent.rglob('*.py')
                                   if '__pycache__' not in path.parts)
                spec = ledger.ArtifactSpec(name, (), tuple(sorted(hashed)), (), '')
                with patch.object(ledger, 'PRODUCERS', {name: tuple(sorted(scripts))}):
                    ledger._verify_imports(root, (spec,))
