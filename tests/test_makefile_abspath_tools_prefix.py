# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Make must keep the selected tools reachable after a change of directory."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
MAKE = shutil.which('gmake') or 'make'


class MakeToolsPrefixTests(unittest.TestCase):
    def make_environment(self, **overrides):
        env = os.environ.copy()
        for key in ('MAKEFLAGS', 'GNUMAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'MAKEOVERRIDES', 'PYTHON', 'TOOLS_PREFIX'):
            env.pop(key, None)
        return dict(env, **overrides)

    def dry_run(self, *targets, prefix=None, cwd=ROOT, **environment):
        env = self.make_environment(**environment)
        args = [MAKE, '-n', '--no-print-directory', '-f', ROOT / 'Makefile', *targets]
        if prefix is not None:
            args.append('TOOLS_PREFIX=' + prefix)
        return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=10)

    def commands(self, *targets, **options):
        result = self.dry_run(*targets, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [shlex.split(line) for line in result.stdout.splitlines()]

    def test_check_prefixes(self):
        absolute = str(Path('/tmp') / 'zpdk45 my tools')
        for prefix in (None, 'build/tools', 'rel/tools', 'rel/my tools', 'build/my tools',
                       './build/tools', '../alt/tools', 'rel/my /tools', 'rel/my  tools', absolute,
                       'rel/it\'s "quoted"', r'rel/back\slash', 'rel/`literal`'):
            expected = ROOT / (prefix or 'build/tools')
            for target in ('check-fast', 'check-full-tests', 'check', 'check-dev', 'liberty'):
                with self.subTest(target=target, prefix=prefix):
                    _, command = self.commands(target, prefix=prefix)
                    value, = [arg for arg in command if arg.startswith('TOOLS_PREFIX=')]
                    path = value.removeprefix('TOOLS_PREFIX=')
                    self.assertTrue(os.path.isabs(path))
                    if prefix and prefix.startswith(('./', '../')):
                        self.assertEqual(os.path.normpath(path), os.path.normpath(expected))
                    else:
                        self.assertEqual(path, str(expected))

    def test_bootstrap_prefixes(self):
        for target in ('tools', 'image', 'tools-check'):
            with self.subTest(target=target):
                command, = self.commands(target, prefix='rel/my tools')
                base = Path('/opt/zpdk45') if target == 'image' else ROOT
                self.assertEqual(command[command.index('--prefix') + 1], str(base / 'rel/my tools'))

    def test_image_build_argument(self):
        from tests.test_env import CacheTests

        self.addCleanup(CacheTests.doClassCleanups)
        CacheTests.setUpClass()
        self.addCleanup(CacheTests.tearDownClass)
        fixture = CacheTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        (fixture.project / 'sources').symlink_to(ROOT / 'sources', target_is_directory=True)
        recipe = fixture.env / 'Containerfile'
        base = fixture.pinned_input('name', 'almalinux')['image']
        recipe.write_text('FROM ' + base + '\n')
        # Isolate PATH so a broken stub can never fall through to real Podman.
        env = self.make_environment(PATH=str(fixture.root))
        (fixture.root / 'python3').symlink_to(sys.executable)
        podman = fixture.root / 'podman'
        podman.write_text('#!/usr/bin/env python3\nimport os, sys\nif sys.argv[1] == "build":\n'
                          '    print(os.environ["TOOLS_PREFIX"])\n'
                          '    print(sys.argv[sys.argv.index("--build-arg") + 1])\n')
        podman.chmod(0o755)
        for prefix in (None, 'build/my tools', '/opt/zpdk45/my tools', '/custom/my tools'):
            with self.subTest(prefix=prefix):
                command = fixture.make_command('image')
                command[0] = shutil.which(MAKE)
                if prefix is not None:
                    command.append('TOOLS_PREFIX=' + prefix)
                result = fixture.invoke_ok(command, cwd=fixture.project, env=env)
                expected = str(Path('/opt/zpdk45') / (prefix or 'build/tools'))
                self.assertEqual(result.stdout.splitlines()[-2:], [expected, 'TOOLS_PREFIX=' + expected])

    def test_literal_checkout_and_leading_space_directory(self):
        scratch = Path(subprocess.check_output(['mktemp', '-d'], text=True).strip()).resolve()
        self.addCleanup(shutil.rmtree, scratch)
        cwd = scratch / 'checkout $zpdk45_review_literal'
        cwd.mkdir()
        (cwd / 'env').symlink_to(ROOT / 'env', target_is_directory=True)
        tools = Path(os.environ.get('TOOLS_PREFIX', ROOT / 'build/tools')).absolute()
        for environment in ({}, {'TOOLS_PREFIX': ' /tools'}):
            with self.subTest(environment=environment):
                link = cwd / environment.get('TOOLS_PREFIX', 'build/tools')
                link.parent.mkdir()
                link.symlink_to(tools, target_is_directory=True)
                guard, command = self.commands('check-fast', cwd=cwd, **environment)
                self.assertEqual(guard[0], str(link / 'bin/python'))
                self.assertEqual(command[0], 'TOOLS_PREFIX=' + str(link))
                subprocess.run([MAKE, '-f', ROOT / 'Makefile', 'python-check'], cwd=cwd,
                               env=self.make_environment(**environment), check=True, timeout=10)

    def test_empty_prefix_is_rejected(self):
        result = self.dry_run('check', prefix='')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('TOOLS_PREFIX', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_pinned_tools_from_another_directory(self):
        scratch = Path(subprocess.check_output(['mktemp', '-d'], text=True).strip()).resolve()
        self.addCleanup(shutil.rmtree, scratch)
        tools = Path(os.environ.get('TOOLS_PREFIX', ROOT / 'build/tools')).absolute()
        for prefix in (None, 'rel/my tools'):
            with self.subTest(prefix=prefix):
                link = scratch / (prefix or 'build/tools')
                link.parent.mkdir()
                link.symlink_to(tools, target_is_directory=True)
                guard, command = self.commands('check-fast', prefix=prefix, cwd=scratch)
                self.assertEqual(guard, [str(link / 'bin/python'), 'env/python_requirement.py'])
                self.assertIn(guard[0], command)
                self.assertEqual(command[0], 'TOOLS_PREFIX=' + str(link))
                env = dict(os.environ, TOOLS_PREFIX=command[0].split('=', 1)[1])
                env.pop('NGSPICE', None)
                subprocess.run(guard, cwd=ROOT, env=env, check=True, timeout=10)
                case = 'tests.test_v40_m1_physics_closure.PhysicsClosure.test_small_s4_split_and_live_gummel'
                result = subprocess.run([guard[0], '-B', '-m', 'unittest', case], cwd=ROOT,
                                        env=env, text=True, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stderr)
