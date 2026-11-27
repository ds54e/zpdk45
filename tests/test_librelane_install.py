# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test offline wheel verification, destination ownership, and install retries."""
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks import common
from checks.digital.librelane import check
from env.lock import LIBRELANE_WHEEL_DIR
from generators.digital.librelane import install


class OfflineInstallTests(unittest.TestCase):
    def stub_install(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.destination = self.root/'nested'/'venv'
        self.python = self.destination/'bin/python'
        self.wheel = self.root/'test.whl'
        self.wheel.write_bytes(b'pinned')
        record = self.root/'record.json'
        record.write_text(json.dumps({'packages': [{
            'filename': self.wheel.name, 'sha256': sha256(self.wheel.read_bytes()).hexdigest(),
        }]}))
        self.enterContext(patch.object(install, 'SOURCE', record))
        self.create = self.enterContext(patch.object(install.venv.EnvBuilder, 'create',
                                                     side_effect=self.build_environment))
        self.run_pip = self.enterContext(patch.object(install.subprocess, 'run'))

    def build_environment(self, destination):
        python = destination/'bin/python'
        python.parent.mkdir(parents=True)
        python.touch()

    def assert_install_succeeds(self):
        self.assertEqual(install.install(self.destination, self.root), self.python)
        self.assertTrue(self.python.is_file())

    def test_install_uses_the_verified_local_wheels(self):
        self.stub_install()
        (self.root/'unlisted.whl').touch()
        self.assert_install_succeeds()
        self.create.assert_called_once_with(self.destination)
        args, = self.run_pip.call_args.args
        self.assertEqual(args[0], self.python)
        self.assertIn('--no-index', args)
        self.assertIn('--no-deps', args)
        self.assertEqual([path for path in args if str(path).endswith('.whl')], [str(self.wheel)])

    def test_install_refuses_a_changed_or_missing_wheel(self):
        self.stub_install()
        self.wheel.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'wheel hash mismatch: test.whl'):
            install.install(self.destination, self.root)
        self.assertFalse(self.destination.exists())
        self.wheel.unlink()
        with self.assertRaisesRegex(FileNotFoundError, 'found 0 of 1 pinned wheels'):
            install.install(self.destination, self.root)
        self.assertFalse(self.destination.exists())
        self.create.assert_not_called()
        self.run_pip.assert_not_called()

    def test_retry_after_builder_failure(self):
        self.stub_install()
        failure = RuntimeError('venv creation failed')

        def fail_after_writing_marker(destination):
            destination.mkdir(parents=True, exist_ok=True)
            (destination/'builder-marker').touch()
            raise failure

        self.create.side_effect = fail_after_writing_marker
        with self.assertRaises(RuntimeError) as raised:
            install.install(self.destination, self.root)
        self.assertIs(raised.exception, failure)
        self.assertFalse(self.destination.exists())
        self.assertTrue(self.destination.parent.is_dir())
        self.run_pip.assert_not_called()

        self.create.side_effect = self.build_environment
        self.assert_install_succeeds()
        self.run_pip.assert_called_once()

    def test_retry_after_opening_claim_fails(self):
        self.assert_retry_after_open_failure(OSError('could not open claimed directory'))

    def test_retry_after_opening_claim_runs_out_of_descriptors(self):
        self.assert_retry_after_open_failure(OSError(errno.EMFILE, os.strerror(errno.EMFILE)))

    def assert_retry_after_open_failure(self, failure):
        self.stub_install()
        open_directory = os.open

        def fail_opening_claim(path, flags, mode=0o777, *, dir_fd=None):
            if path == self.destination.name and dir_fd is not None:
                if flags & os.O_PATH:
                    self.assertTrue(self.destination.is_dir())
                    raise failure
                if failure.errno == errno.EMFILE:
                    raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
            return open_directory(path, flags, mode, dir_fd=dir_fd)

        with patch.object(install.os, 'open', fail_opening_claim):
            with self.assertRaises(OSError) as raised:
                install.install(self.destination, self.root)

        self.assertIs(raised.exception, failure)
        self.assertFalse(self.destination.exists())
        self.create.assert_not_called()
        self.run_pip.assert_not_called()
        self.assert_install_succeeds()

    def test_retry_after_pip_failure(self):
        self.stub_install()
        failure = subprocess.CalledProcessError(1, [self.python, '-m', 'pip'])

        def fail_after_build(command, *, check):
            self.assertEqual(command[0], self.python)
            self.assertTrue(self.python.is_file())
            self.assertTrue(check)
            raise failure

        self.run_pip.side_effect = fail_after_build
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            install.install(self.destination, self.root)
        self.assertIs(raised.exception, failure)
        self.assertFalse(self.destination.exists())

        self.run_pip.side_effect = None
        self.assert_install_succeeds()
        self.assertEqual(self.run_pip.call_count, 2)

    def test_close_failures_keep_original_pip_error(self):
        self.stub_install()
        failure = subprocess.CalledProcessError(1, [self.python, '-m', 'pip'])
        open_directory = os.open
        close_directory = os.close
        descriptors = {}
        closed = []

        def record_open(path, flags, mode=0o777, *, dir_fd=None):
            fd = open_directory(path, flags, mode, dir_fd=dir_fd)
            if path in (self.destination.parent, self.destination.name) and flags & os.O_DIRECTORY:
                descriptors[fd] = path
            return fd

        def fail_closing_directory(fd):
            close_directory(fd)
            if fd in descriptors:
                path = descriptors.pop(fd)
                closed.append(path)
                raise OSError(f'close failed for {path}')

        self.run_pip.side_effect = failure
        with (patch.object(install.os, 'open', record_open),
              patch.object(install.os, 'close', fail_closing_directory)):
            with self.assertRaises(Exception) as raised:
                install.install(self.destination, self.root)

        self.assertIs(raised.exception, failure)
        self.run_pip.assert_called_once()
        self.assertFalse(self.destination.exists())
        self.assertEqual(closed, [self.destination.name, self.destination.parent])
        self.assertEqual(len(failure.__notes__), 2)
        for path, note in zip(closed, failure.__notes__):
            self.assertIn(f'close failed for {path}', note)

    def test_failed_install_preserves_replacement_destination(self):
        self.stub_install()
        failure = RuntimeError('venv creation failed')
        moved = self.destination.with_name('moved-venv')
        sentinel = self.destination/'sentinel'

        def fail_after_replacing_destination(destination):
            (destination/'builder-marker').touch()
            destination.rename(moved)
            destination.mkdir()
            sentinel.write_bytes(b'replacement')
            raise failure

        self.create.side_effect = fail_after_replacing_destination
        with self.assertRaises(RuntimeError) as raised:
            install.install(self.destination, self.root)

        self.assertIs(raised.exception, failure)
        self.assertEqual(sentinel.read_bytes(), b'replacement')
        self.assertTrue((moved/'builder-marker').is_file())
        self.assertIn('destination changed', '\n'.join(failure.__notes__))
        self.run_pip.assert_not_called()

    def test_cleanup_uses_original_parent_when_symlink_is_retargeted(self):
        self.stub_install()
        original_parent = self.root/'original'
        new_parent = self.root/'replacement'
        sentinel = new_parent/self.destination.name/'sentinel'
        original_parent.mkdir()
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b'replacement')
        self.destination.parent.symlink_to(original_parent, target_is_directory=True)
        failure = RuntimeError('venv creation failed')

        def fail_after_retargeting_parent(destination):
            (destination/'builder-marker').touch()
            destination.parent.unlink()
            destination.parent.symlink_to(new_parent, target_is_directory=True)
            raise failure

        self.create.side_effect = fail_after_retargeting_parent
        with self.assertRaises(RuntimeError) as raised:
            install.install(self.destination, self.root)

        self.assertIs(raised.exception, failure)
        self.assertEqual(sentinel.read_bytes(), b'replacement')
        self.assertFalse((original_parent/self.destination.name).exists())
        self.run_pip.assert_not_called()

    def test_cleanup_failure_keeps_original_error(self):
        self.stub_install()
        for cleanup_error in (KeyboardInterrupt('interrupted'), OSError('cleanup denied')):
            with self.subTest(cleanup_error=cleanup_error):
                failure = RuntimeError('venv creation failed')
                self.create.side_effect = failure
                with patch.object(install.shutil, 'rmtree', side_effect=cleanup_error) as remove:
                    with self.assertRaises(BaseException) as raised:
                        install.install(self.destination, self.root)

                self.assertIs(raised.exception, failure)
                remove.assert_called_once()
                note, = failure.__notes__
                self.assertIn(type(cleanup_error).__name__, note)
                self.assertIn(str(cleanup_error), note)
                self.destination.rmdir()
        self.run_pip.assert_not_called()

    def test_install_preserves_existing_destination(self):
        self.stub_install()
        self.destination.mkdir(parents=True)
        sentinel = self.destination/'sentinel'
        sentinel.write_bytes(b'keep me')

        with self.assertRaisesRegex(ValueError, 'Use a fresh directory'):
            install.install(self.destination, self.root)

        self.assertEqual(list(self.destination.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b'keep me')
        self.create.assert_not_called()
        self.run_pip.assert_not_called()

    def test_install_preserves_destination_claimed_by_competitor(self):
        self.stub_install()
        self.destination.parent.mkdir()
        sentinel = self.destination/'sentinel'
        mkdir = os.mkdir

        def mkdir_with_competitor(name, mode=0o777, *, dir_fd=None):
            if name == self.destination.name and dir_fd is not None:
                mkdir(name, dir_fd=dir_fd)
                sentinel.write_bytes(b'competitor')
            mkdir(name, mode, dir_fd=dir_fd)

        with patch.object(install.os, 'mkdir', mkdir_with_competitor):
            with self.assertRaisesRegex(ValueError, 'Use a fresh directory'):
                install.install(self.destination, self.root)

        self.assertEqual(list(self.destination.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b'competitor')
        self.create.assert_not_called()
        self.run_pip.assert_not_called()

    def test_command_uses_prefix_or_override(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {**os.environ, 'TOOLS_PREFIX': str(root/'prefix'), 'PYTHONDONTWRITEBYTECODE': '1'}
        env.pop('ZPDK45_LIBRELANE_WHEELS', None)
        destination = root/'venv'
        for wheels, override in ((root/'prefix'/LIBRELANE_WHEEL_DIR, {}),
                                 (root/'custom wheels', {'ZPDK45_LIBRELANE_WHEELS': 'custom wheels'})):
            with self.subTest(wheels=wheels):
                result = subprocess.run([sys.executable, install.__file__, destination], cwd=root,
                                        env={**env, **override}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'{wheels} (found 0 of 29 pinned wheels)', result.stderr)
                self.assertFalse(destination.exists())


class CheckWheelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefix = self.root/'prefix'
        self.wheels = self.prefix/LIBRELANE_WHEEL_DIR
        self.build = self.root/'build/checks'
        self.report = self.build/'digital/librelane.json'
        self.enterContext(patch.object(common, 'BUILD', self.build))
        self.enterContext(patch('sys.argv', ['check.py', '--out', str(self.report)]))
        self.enterContext(patch('sys.stdout'))
        self.enterContext(patch.dict(os.environ, {'TOOLS_PREFIX': str(self.prefix), 'PATH': ''}, clear=True))
        bin_dir = self.prefix/'bin'
        bin_dir.mkdir(parents=True)
        for tool in ('python', 'yosys', 'openroad', 'klayout', 'netgen'):
            (bin_dir/tool).touch(mode=0o700)

    def assert_refused(self, error):
        with (patch.object(install.venv.EnvBuilder, 'create') as create,
              patch.object(check.subprocess, 'run') as run):
            self.assertEqual(common.main('digital/librelane', check.run), 2)
        result = json.loads(self.report.read_text())
        self.assertEqual(result['status'], 'could not run')
        self.assertIn(error, result['error'])
        create.assert_not_called()
        run.assert_not_called()
        return result['error']

    def test_absent_wheel_directory_refuses_even_with_an_existing_interpreter(self):
        with patch.dict(os.environ, ZPDK45_LIBRELANE_PYTHON=sys.executable):
            error = self.assert_refused(f'{self.wheels} (found 0 of 29 pinned wheels)')
        for fix in ('make tools', 'env/README.md', 'make image'):
            self.assertIn(fix, error)

    def test_missing_wheel_and_changed_wheel_refuse(self):
        packages = json.loads(install.SOURCE.read_text())['packages']
        for package in packages:
            package['sha256'] = sha256(b'pinned').hexdigest()
        source = self.root/'source.json'
        source.write_text(json.dumps({'packages': packages}))
        self.enterContext(patch.object(install, 'SOURCE', source))
        self.wheels.mkdir(parents=True)
        for package in packages[1:]:
            (self.wheels/package['filename']).write_bytes(b'pinned')
        (self.wheels/'unlisted.whl').touch()
        self.assert_refused(f'{self.wheels} (found 28 of 29 pinned wheels)')

        changed = packages[0]['filename']
        (self.wheels/changed).write_bytes(b'changed')
        self.assert_refused(f'LibreLane wheel hash mismatch: {changed}')
        with patch.dict(os.environ, ZPDK45_LIBRELANE_PYTHON=sys.executable):
            self.assert_refused(f'LibreLane wheel hash mismatch: {changed}')

    def test_check_installs_from_prefix_or_override(self):
        def qualify(command, **kwargs):
            executable, script, flag, work, top = command
            self.assertEqual(executable, sys.executable)
            self.assertEqual(script, check.__file__)
            self.assertEqual(flag, '--qualify')
            self.assertEqual(work.name, top)
            common.write_json(work/'observations.json', {
                'counts': {'taps': 0, 'matched_mos': 0, 'negative_controls': 0},
                'measurements': {},
            })
            return subprocess.CompletedProcess(command, 0)

        override = self.root/'custom wheels'
        with (patch.object(check, 'install', return_value=sys.executable) as installer,
              patch.object(check.subprocess, 'run', side_effect=qualify)):
            for wheels, settings in ((self.wheels, {}), (override, {'ZPDK45_LIBRELANE_WHEELS': str(override)})):
                with self.subTest(wheels=wheels), patch.dict(os.environ, settings):
                    installer.reset_mock()
                    self.assertEqual(common.main('digital/librelane', check.run), 0)
                    installer.assert_called_once()
                    self.assertEqual(installer.call_args.args[1], wheels)
                    self.assertEqual(tuple(json.loads(self.report.read_text())['counts']), check.EXAMPLES)
