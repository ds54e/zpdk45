# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the integrated receipt, native batches, and planted refusals."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import indent
import unittest
from unittest.mock import patch

from checks.mixed import io_up_kickback_check as kickback
from examples.mixed.converter import dual_domain_bench as converter_bench
from tools import _receipt_io, v21_interop_closure as closure
from tools.shard_plan import OVERLAY_PREFIX

ROOT = closure.ROOT


class OpenMPAudit(unittest.TestCase):
    path = 'tools/synthetic_launcher.py'
    launch = "subprocess.run(['ngspice', '-b', 'probe.cir'], env=self.env)"

    def simulator(self, init='self.env = single_thread_env()', run=None, extra=''):
        return ('import os\nimport subprocess\nfrom checks.common import single_thread_env\n\n'
                'class Simulator:\n'
                '    def __init__(self, flag=False):\n' + indent(init, '        ') + '\n'
                '    def run(self):\n' + indent(self.launch if run is None else run, '        ') +
                '\n' + indent(extra, '    '))

    def assert_flagged(self, source, launch=None):
        launch = self.launch if launch is None else launch
        line, = [index for index, text in enumerate(source.splitlines(), 1) if launch in text]
        self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [f'{self.path}:{line}'])

    def test_real_production_tree_uses_capped_environments(self):
        _, missing = closure.omp_scan(ROOT, closure.OMP_SCOPE)
        self.assertEqual(missing, [])

    def test_sram_simulator_passes_class_analysis(self):
        fixture = self.simulator()
        self.assertTrue(closure.uncapped_launchers(self.path, fixture))
        self.assertEqual(closure.audit_uncapped_launchers(self.path, fixture), [])
        path = 'tools/v30_sram_reduction_equivalence.py'
        self.assertNotIn(path, closure.HASH_FROZEN_EXEMPTIONS)
        self.assertEqual(closure.audit_uncapped_launchers(path, (ROOT/path).read_text(encoding='utf-8')), [])

    def test_pins_instance_environment_with_right_hand_union(self):
        source = self.simulator(
            "self.env = os.environ | {'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1', 'LC_ALL': 'C'}"
        )
        self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [])

    def test_allows_read_only_environment_methods(self):
        run = "\n".join(f'self.env.{method}' for method in ('get("LC_ALL")', 'copy()', 'items()', 'keys()', 'values()'))
        self.assertEqual(closure.audit_uncapped_launchers(self.path, self.simulator(run=run + '\n' + self.launch)), [])

    def test_rejects_reversed_union_and_overwritten_or_missing_caps(self):
        for expression in (
            "{'OMP_THREAD_LIMIT': '1'} | os.environ",
            "{'OMP_THREAD_LIMIT': '1', **os.environ}",
            "os.environ | {'OMP_THREAD_LIMIT': '2'}",
            "{'OMP_NUM_THREADS': '1'}",
            "{'OMP_THREAD_LIMIT': '1', 'OMP_THREAD_LIMIT': '8'}",
            "{'OMP_THREAD_LIMIT': '1', key: '8'}",
            "{'OMP_THREAD_LIMIT': '1'} | {key: '8'}",
            "dict(OMP_THREAD_LIMIT='1', **os.environ)",
            "dict(**os.environ, OMP_THREAD_LIMIT='1')",
            "single_thread_env(omp_thread_limit=8)",
            "single_thread_env(**{'omp_thread_limit': 8})",
        ):
            with self.subTest(expression=expression):
                self.assert_flagged(self.simulator(f'self.env = {expression}'))

    def test_rejects_conditional_missing_or_late_initialization(self):
        for init in (
            'if flag: self.env = single_thread_env()',
            'pass',
            self.launch + '\nself.env = single_thread_env()',
            'if flag: return\nself.env = single_thread_env()',
            'self.env = alias = single_thread_env()',
        ):
            with self.subTest(init=init):
                source = self.simulator(init, run='pass' if self.launch in init else self.launch)
                self.assert_flagged(source)
        for decorator in ('staticmethod', 'classmethod', 'builtins.staticmethod'):
            with self.subTest(decorator=decorator):
                method = f'@{decorator}\ndef probe(self):\n    {self.launch}'
                self.assert_flagged(self.simulator(run='pass', extra=method))

    def test_rejects_environment_mutation_or_escape_anywhere_in_class(self):
        for action in (
            'other.env = os.environ',
            'other.env: dict = os.environ',
            "other.env |= {'OMP_THREAD_LIMIT': '8'}",
            "other.env['OMP_THREAD_LIMIT'] = '8'",
            'other.env[key] = value',
            "del other.env['OMP_THREAD_LIMIT']",
            'del other.env',
            "other.env.pop('OMP_THREAD_LIMIT', None)",
            'other.env.popitem()',
            'other.env.update(OMP_THREAD_LIMIT="8")',
            'other.env.clear()',
            'other.env.setdefault("OMP_THREAD_LIMIT", "8")',
            "setattr(other, 'env', os.environ)",
            "delattr(other, 'env')",
            "vars(other)['env'] = {}",
            "other.__dict__['env'] = {}",
            "e = other.env; e.pop('OMP_THREAD_LIMIT')",
            'helper(other.env)',
            'alias = other; alias.env.clear()',
            'peer.env.clear()',
            'def nested():\n    other.env.clear()',
        ):
            with self.subTest(action=action):
                self.assert_flagged(self.simulator(extra='def change(other):\n' + indent(action, '    ')))
        self.assert_flagged(self.simulator(extra='class Nested:\n    def change(nested):\n        nested.env.clear()'))

    def test_rejects_class_bindings_that_override_initialization_or_lookup(self):
        for extra in (
            '__init__ = another_initializer',
            'def __getattribute__(self, name):\n    return os.environ',
            '@property\ndef env(self):\n    return os.environ\n'
            '@env.setter\ndef env(self, value):\n    pass',
        ):
            with self.subTest(extra=extra):
                self.assert_flagged(self.simulator(extra=extra))

    def test_resolves_safe_initializer_expressions(self):
        for init in (
            "self.env: dict = {'OMP_THREAD_LIMIT': '8', 'OMP_THREAD_LIMIT': '1'}",
            "self.env = {**os.environ, **single_thread_env(omp_thread_limit='1')}",
            "self.env = dict(os.environ, OMP_THREAD_LIMIT='1')",
            "self.env = {'OMP_THREAD_LIMIT': '1'} | {'LC_ALL': 'C'}",
            "base = os.environ | {'LC_ALL': 'C'}\nself.env = base | {'OMP_THREAD_LIMIT': '1'}",
            "base = dict()\nself.env = base | {'OMP_THREAD_LIMIT': '1'}",
            "base = os.environ\nbase = single_thread_env()\nlocal = base\nself.env = local",
            "local = {}\nlocal.clear()\nlocal = single_thread_env()\nself.env = local",
        ):
            with self.subTest(init=init):
                self.assertEqual(closure.audit_uncapped_launchers(self.path, self.simulator(init)), [])

    def test_rejects_uncertain_or_mutable_initializer_locals(self):
        for init in (
            'local = local\nself.env = local',
            'base = local\nlocal = base\nself.env = local',
            'local = single_thread_env()\nif flag: local = os.environ\nself.env = local',
            'local = single_thread_env()\nlocal.clear()\nself.env = local',
            'local = single_thread_env()\nself.env = local\nlocal.clear()',
            'fetch = lambda: local\nlocal = single_thread_env()\nself.env = local\nfetch().clear()',
            'local = alias = single_thread_env()\nself.env = local',
        ):
            with self.subTest(init=init):
                self.assert_flagged(self.simulator(init))

    def test_checks_every_launch_on_the_flagged_line(self):
        prefix = f"argv = ['ngspice', '-b', 'probe.cir']\nbase = {{}}\n{self.launch}; "
        for second in (
            'subprocess.run(argv)',
            "subprocess.run(argv, env={'OMP_THREAD_LIMIT': '8'})",
            "subprocess.run(argv, env={'OMP_THREAD_LIMIT': '1', 'OMP_THREAD_LIMIT': '8'})",
            "subprocess.run(argv, env={'OMP_THREAD_LIMIT': '1', **os.environ})",
            "client.run(argv, env={'OMP_THREAD_LIMIT': '1'})",
        ):
            with self.subTest(second=second):
                self.assert_flagged(self.simulator(run=prefix + second))
        for second in (
            'subprocess.run(argv, env=single_thread_env())',
            "subprocess.run(argv, env=dict(OMP_THREAD_LIMIT='1'))",
            "subprocess.run(argv, env={'OMP_THREAD_LIMIT': '8', 'OMP_THREAD_LIMIT': '1'})",
            "subprocess.run(argv, env=base | {'OMP_THREAD_LIMIT': '1'})",
            "subprocess.run(['ngspice', '--version'])",
            "subprocess.run(['other-tool', 'input'])",
            'subprocess.run(argv, env=self.env)',
        ):
            with self.subTest(second=second):
                source = self.simulator(run=prefix + second)
                self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [])

    def test_accepts_other_launch_environment_arguments(self):
        for module, name, args in (
            ('checks.models.libraries', 'cpu_process', ', log, timeout, self.env'),
            ('checks.mixed.execution', 'timed_run', ', log, mode=mode, timeout=timeout, env=self.env'),
            ('checks.mixed.execution', 'timed_command', ', log, mode=mode, timeout=timeout, extra_env=self.env'),
            ('subprocess', 'Popen', ', env=self.env'),
        ):
            run = f"{name}(['ngspice', '-b', 'probe.cir']{args})"
            with self.subTest(run=run):
                source = f'from {module} import {name}\n' + self.simulator(run=run)
                self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [])

    def test_checks_verified_aliased_launchers_on_a_shared_line(self):
        for module, name in (('subprocess', 'run'), ('tools.zpdk45_drc', 'run_tool')):
            with self.subTest(module=module):
                sibling = "launch(['ngspice', '-b', 'probe.cir']"
                imported = f'from {module} import {name} as launch\n'
                self.assert_flagged(imported + self.simulator(run=f'{self.launch}; {sibling})'))
                source = imported + self.simulator(run=f'{self.launch}; {sibling}, env=self.env)')
                self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [])
                run = f"launch = client.run\n{self.launch}; {sibling}, env={{'OMP_THREAD_LIMIT': '1'}})"
                self.assert_flagged(imported + self.simulator(run=run))

    def test_rejects_unverified_launcher_targets(self):
        for target in ('self.call', 'client.run', 'super().run', 'timed_run'):
            with self.subTest(target=target):
                launch = self.launch.replace('subprocess.run', target)
                self.assert_flagged(self.simulator(run=launch), launch)
                other = launch.replace("'ngspice', '-b'", "'other-tool', '-i'")
                self.assert_flagged(self.simulator(run=f'{other}\n{self.launch}'))

    def test_rejects_launcher_import_shadowing(self):
        source = self.simulator()
        for changed in (
            source.replace('import subprocess\n', ''),
            source + '\nsubprocess = client\n',
            self.simulator(extra='subprocess = client'),
            source.replace('def run(self):', 'def run(self, subprocess):'),
            self.simulator(run=f'(subprocess := client)\n{self.launch}'),
            source + '\nsubprocess.run = client.run\n',
        ):
            with self.subTest(source=changed):
                self.assert_flagged(changed)
        launch = self.launch.replace('subprocess.run', 'run')
        source = 'from subprocess import run\n' + self.simulator(run=launch) + '\nrun = client.run\n'
        self.assert_flagged(source, launch)

    def test_rejects_dynamic_attribute_and_frame_access(self):
        for action in (
            "super().__setattr__('env', os.environ)",
            "object.__setattr__(other, 'env', os.environ)",
            "super().__delattr__('env')",
            'return peer.__dict__',
            'return globals()',
        ):
            with self.subTest(action=action):
                self.assert_flagged(self.simulator(extra=f'def change(other):\n    {action}'))
        self.assert_flagged(self.simulator(
            "d = single_thread_env()\nself.env = d\nlocals()['d']['OMP_THREAD_LIMIT'] = '8'"
        ))

    def test_rejects_module_local_subclasses_of_launcher_class(self):
        for setup, base in (
            ('', 'Simulator'),
            ('import module\n', 'module.Simulator'),
            ('import module\n', 'module.Simulator.Base'),
            ('Base = Simulator\n', 'Base'),
            ('Base = type(Simulator())\n', 'Base'),
            ('Base = Simulator().__class__\n', 'Base'),
            ('from pkg.mod import Simulator as Base\n', 'Base'),
            ('from .mod import Simulator as Base\n', 'Base'),
            ('cls_ref = Simulator\nBase = cls_ref\n', 'Base'),
            ('def Base():\n    pass\n', 'Base'),
            ('@decorate\nclass Base: pass\n', 'Base'),
            ('namespace = make_namespace()\n', 'namespace.Base'),
            ('import abc\nabc = make_namespace()\n', 'abc.Sized'),
            ('import abc\nabc.Sized = type(Simulator())\n', 'abc.Sized'),
            ('bases = (Simulator,)\n', '*bases'),
            ('', '*choose_bases()'),
            ('', 'choose_base()'),
            ('', 'registry[0]'),
        ):
            with self.subTest(setup=setup, base=base):
                child = (f'class Child({base}):\n'
                         "    def __init__(self):\n        self.env = {'OMP_THREAD_LIMIT': '8'}\n")
                self.assert_flagged(self.simulator() + '\n' + setup + child)

    def test_rejects_subclass_bases_written_through_module_aliases(self):
        for imports, assignment, base in (
            ('import unittest\nimport unittest as ut', 'ut.ProjectBase', 'unittest.ProjectBase'),
            ('import unittest\nimport unittest as ut', 'unittest.ProjectBase', 'ut.ProjectBase'),
            ('import pkg.mod\nimport pkg.mod as external', 'external.nested.Base', 'pkg.mod.nested.Base'),
        ):
            with self.subTest(assignment=assignment, base=base):
                source = (self.simulator() + f'\n{imports}\n{assignment} = type(Simulator())\n'
                          f'class Child({base}):\n'
                          "    def __init__(self):\n        self.env = {'OMP_THREAD_LIMIT': '8'}\n")
                self.assert_flagged(source)

    def test_rejects_dynamic_changes_through_imported_module_aliases(self):
        for action in ("setattr(ut, 'ProjectBase', type(Simulator()))", "delattr(ut, 'TestCase')"):
            with self.subTest(action=action):
                self.assert_flagged(self.simulator() + f'\nimport unittest as ut\n{action}\n')

    def test_rejects_import_from_of_launcher_class_without_a_base(self):
        self.assert_flagged(self.simulator() + '\nfrom pkg.mod import Simulator as Alias\n')

    def test_allows_proven_unrelated_class_bases(self):
        for declarations in (
            'import abc\nclass Other(abc.Sized): pass\n',
            'import unittest\nclass MyTest(unittest.TestCase): pass\n',
            'import pkg.mod as external\nclass Other(external.nested.Base): pass\n',
            'from abc import Sized as Base\nclass Other(Base): pass\n',
            'class Local(Exception): pass\nclass Other(Local): pass\n',
        ):
            with self.subTest(declarations=declarations):
                source = self.simulator() + '\n' + declarations
                self.assertEqual(closure.audit_uncapped_launchers(self.path, source), [])

    def test_rejects_launcher_class_passed_to_a_helper(self):
        self.assert_flagged(self.simulator() + '\nregister(Simulator)\n')

    def test_rejects_launcher_class_decorators_bases_and_metaclasses(self):
        for declaration in ('@wrap\nclass Simulator:', 'class Simulator(Base):', 'class Simulator(metaclass=Meta):'):
            with self.subTest(declaration=declaration):
                self.assert_flagged(self.simulator().replace('class Simulator:', declaration))

    def test_rejects_receiver_calls_before_environment_assignment(self):
        for action in ('self.run()', 'super().__init__()', 'register(self)'):
            with self.subTest(action=action):
                self.assert_flagged(self.simulator(f'{action}\nself.env = single_thread_env()'))

    def test_requires_verified_single_thread_env_import(self):
        source = self.simulator()
        for imported, helper in (
            ('from checks.mixed.execution import single_thread_env', 'single_thread_env'),
            ('from tests.test_omp_thread_limit import single_thread_env', 'single_thread_env'),
            ('from checks.common import single_thread_env as cap', 'cap'),
            ('from checks import common', 'common.single_thread_env'),
            ('import checks.common', 'checks.common.single_thread_env'),
        ):
            with self.subTest(imported=imported):
                changed = source.replace('from checks.common import single_thread_env', imported).replace(
                    'self.env = single_thread_env()', f'self.env = {helper}()'
                )
                self.assertEqual(closure.audit_uncapped_launchers(self.path, changed), [])

        for changed in (
            source.replace('from checks.common import single_thread_env\n', ''),
            source.replace('from checks.common import single_thread_env', 'from unknown import single_thread_env'),
            source + '\ndef single_thread_env():\n    return os.environ\n',
            self.simulator(extra='single_thread_env: object = other'),
            source.replace('flag=False', 'single_thread_env'),
            self.simulator('single_thread_env = lambda: os.environ\nself.env = single_thread_env()'),
            self.simulator('self.env = (single_thread_env := other)()'),
        ):
            with self.subTest(source=changed):
                self.assert_flagged(changed)

    def test_rejects_unknown_or_shadowed_union_left_operand(self):
        cap = "{'OMP_THREAD_LIMIT': '1'}"
        custom_dict = '\nclass Uncapped(dict):\n    def __or__(self, other):\n        return self\n'
        for init in (
            f"base = Uncapped(OMP_THREAD_LIMIT='8')\nself.env = base | {cap}",
            f'self.env = flag | {cap}',
            f'os = flag\nself.env = os.environ | {cap}',
            f'dict = Uncapped\nself.env = dict() | {cap}',
            f"self.env = (flag | {{'LC_ALL': 'C'}}) | {cap}",
        ):
            with self.subTest(init=init):
                self.assert_flagged(self.simulator(init) + custom_dict)

    def test_rejects_aliased_staticmethod_on_launch_or_initializer(self):
        source = 'static = staticmethod\n' + self.simulator()
        for declaration in ('def run', 'def __init__'):
            with self.subTest(declaration=declaration):
                self.assert_flagged(source.replace(f'    {declaration}', f'    @static\n    {declaration}'))


class Workspace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'build').mkdir(exist_ok=True)
        directory = TemporaryDirectory(prefix='test-v21-interop-', dir=ROOT/'build')
        cls.addClassCleanup(directory.cleanup)
        cls.work = Path(directory.name)

    def copy_checkout(self):
        ignore_generated = ignore_patterns('.git', 'build', 'logs', '__pycache__')

        def ignore(directory, names):
            ignored = ignore_generated(directory, names)
            if Path(directory) == ROOT:
                ignored.update(name for name in names if name.startswith('.') and (ROOT/name).is_dir())
            return ignored

        return copytree(ROOT, self.work/'checkout', symlinks=True, ignore=ignore)

    def cli(self, seed, *args, direct=False, checkout=ROOT):
        entry = [str(checkout/'tools/v21_interop_closure.py')] if direct else ['-m', 'tools.v21_interop_closure']
        return subprocess.run([sys.executable, '-B', *entry, *map(str, args)], cwd=self.work if direct else checkout,
                              env={**os.environ, 'PYTHONHASHSEED': str(seed), 'PYTHONPATH': ''},
                              capture_output=True, timeout=360, check=False)

    def assert_cli(self, code, seed, *args, direct=False, checkout=ROOT):
        result = self.cli(seed, *args, direct=direct, checkout=checkout)
        self.assertEqual(result.returncode, code, result.stderr.decode(errors='replace'))
        return result


class KickbackLaunchTests(Workspace):
    def test_standalone_and_routed_simulators_cap_inherited_openmp_threads(self):
        stub = self.work/'ngspice-stub'
        stub.write_text(
            f'#!{sys.executable}\n'
            'import os, sys\n'
            'print(os.environ["OMP_THREAD_LIMIT"], os.environ["OMP_NUM_THREADS"])\n'
            'print("simulator stderr", file=sys.stderr)\n'
            'sys.exit(7)\n'
        )
        stub.chmod(0o700)

        standalone = kickback.StandaloneSimulation(stub, {}, self.work, {})
        spec = replace(kickback.switching.fixture('IO_UP'), devices=())
        network = converter_bench.Network('', 'converter', {}, {})
        routed = self.work/'routed'
        routed.mkdir()
        for deck, work, launch in (
            ('bench.cir', self.work/'standalone',
             lambda: standalone.run(spec, self.work/'standalone', (), (1,))),
            ('converter.cir', routed,
             lambda: converter_bench.simulate(stub, routed, (), network, ('', ()), kickback.NOMINAL, .55)),
        ):
            with self.subTest(deck=deck), patch.dict(os.environ, OMP_THREAD_LIMIT='8', OMP_NUM_THREADS='8'):
                with self.assertRaisesRegex(ValueError, 'ngspice-stub exited 7, see ngspice.log'):
                    launch()
                self.assertTrue((work/deck).is_file())
                self.assertCountEqual((work/'ngspice.log').read_text().splitlines(), ['1 1', 'simulator stderr'])


class InteropContracts(Workspace):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partial = cls.work/'partial'
        cls.record = closure.capture(cls.partial)

    def test_partial_receipt_requires_opt_in_and_is_private(self):
        result = self.assert_cli(2, 1, 'verify', '--dir', self.partial)
        self.assertIn(b'--allow-partial', result.stderr)
        self.assert_cli(0, 42, 'verify', '--dir', self.partial, '--allow-partial', direct=True)
        self.assertEqual(stat.S_IMODE(self.partial.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.partial/'receipt.json').stat().st_mode), 0o600)
        self.assertIsNone(self.record['native'])
        self.assertIsNone(self.record['negative'])
        self.assertEqual(self.record['registration'],
                         dict(count=60, unregistered=[], missing=[], standalone=closure.STANDALONE))
        self.assertEqual(self.record['seals'], closure.FROZEN_SEALS)

    @staticmethod
    def shared_primary_group():
        owner = closure.pwd.getpwuid(os.geteuid())
        group = closure.grp.getgrgid(os.getegid())
        shared = closure.grp.struct_group((group.gr_name, group.gr_passwd, group.gr_gid,
                                           [owner.pw_name, 'other_member']))
        return patch.object(closure.grp, 'getgrgid', return_value=shared)

    def test_capture_keeps_a_colliding_destination_absent_until_publication(self):
        self.addCleanup(os.umask, os.umask(0o002))

        def fixed_candidate_directory(**kwargs):
            with patch('tempfile._get_candidate_names', return_value=iter(('collision',))):
                return TemporaryDirectory(**kwargs)

        with (self.shared_primary_group(),
              patch.object(_receipt_io, 'TemporaryDirectory', side_effect=fixed_candidate_directory)):
            parent = self.work/'stage-only'
            parent.mkdir(mode=0o700)
            for basename in ('.receipt-collision', '.stage-receipt-collision'):
                with self.subTest(basename=basename):
                    out = parent/basename
                    with _receipt_io.stage_output(out) as stage:
                        self.assertNotEqual(stage.name, out.name)
                        self.assertFalse(out.exists())
                    self.assertTrue(out.is_dir())

            out = self.work/'.receipt-collision'
            write_receipt = closure.write_receipt

            def check_stage(stage, record):
                self.assertNotEqual(stage.name, out.name)
                self.assertFalse(out.exists())
                write_receipt(stage, record)

            with patch.object(closure, 'write_receipt', side_effect=check_stage) as write:
                record = closure.capture(out)
            write.assert_called_once()
            payload = {**record, 'receipt_sha256': closure.digest(closure.canonical(record))}
            self.assertEqual((out/closure.RECEIPT).read_bytes(), closure.canonical(payload))

    def test_runner_and_openmp_controls_can_run_without_native_tools(self):
        out = self.work/'controls'
        self.assert_cli(0, 1, 'capture', '--out', out, '--run-controls', direct=True)
        result = closure.verify(out, allow_partial=True)
        self.assertFalse(result['live'])
        self.assertTrue(result['controls'])
        self.assertEqual(result['reuse']['reused_after_tamper'], ['models/grid'])
        self.assertEqual(result['reuse']['launches'], 0)
        self.assertEqual(result['reuse']['refused_publication'], ['non_cold', 'reuse_list', 'reused_row'])
        self.assertEqual(result['elastic']['grants'], [[1, 4], [3, 4], [4, 4]])
        self.assertIn('symlink', result['elastic']['refused'])
        self.assertEqual(result['negative']['ledger_omission'], 'tools/v21_interop_closure.py')
        self.assertEqual(result['negative']['hardening'],
                         {**dict.fromkeys(closure.HARDENING, 2), 'private_group_0775': 0})
        self.assertEqual(result['omp']['synthetic_uncapped'], ['tools/synthetic_launcher.py:2'])

    def test_controls_accept_private_output_with_a_shared_primary_group(self):
        private, writable = self.work/'private-parent', self.work/'group-writable-parent'
        private.mkdir(mode=0o700)
        writable.mkdir()
        writable.chmod(0o775)
        with self.shared_primary_group():
            with redirect_stderr(StringIO()) as stderr:
                status = closure.main(['capture', '--out', str(writable/'receipt'), '--run-controls'])
            self.assertEqual(status, 2, stderr.getvalue())
            self.assertIn('not a private user group', stderr.getvalue())
            with redirect_stderr(StringIO()) as stderr:
                status = closure.main(['capture', '--out', str(private/'receipt'), '--run-controls'])
            self.assertEqual(status, 0, stderr.getvalue())
            result = closure.verify(private/'receipt', allow_partial=True)
        self.assertEqual(result['negative']['hardening'], closure.hardening_verdicts())
        self.assertFalse((writable/'receipt').exists())

    def test_verify_refuses_live_ledger_output_drift_or_failure(self):
        receipt = self.partial/closure.RECEIPT
        original = receipt.read_bytes()
        checkout = self.copy_checkout()
        ledger = checkout/'tools/artifact_ledger.py'
        source = ledger.read_text(encoding='utf-8')
        hint = closure.ledger.ARTIFACTS[0].reseal_hint
        for before, after, code, reason in (
            (hint, hint + ' Changed.', 2, 'live verification digest changed'),
            ("'NOTICE', TOOLS_LOCK),", "'NOTICE', TOOLS_LOCK, 'tech/missing.json'),", 1,
             'pdk_install: missing tech/missing.json'),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(source.count(before), 1)
                ledger.write_text(source.replace(before, after), encoding='utf-8')
                result = self.assert_cli(code, 1, 'verify', '--dir', self.partial, '--allow-partial', checkout=checkout)
                self.assertIn(reason.encode(), result.stderr)
        self.assertEqual(receipt.read_bytes(), original)

    def test_verify_refuses_a_moved_legacy_advisory_site(self):
        scratch = self.work/'legacy-fixture'
        relative = f'{OVERLAY_PREFIX}launch.py'
        launcher = scratch/relative
        launcher.parent.mkdir(parents=True)
        source = "subprocess.run(['ngspice', '-b', 'probe.cir'])\n"
        launcher.write_text(source, encoding='utf-8')
        scan = closure.omp_scan

        def scan_with_legacy_fixture(root, trees):
            return scan(scratch if trees == closure.LEGACY_SCOPE else root, trees)

        out = self.work/'legacy-receipt'
        closure.publish(out, dict(self.record, advisory_legacy_sites=[f'{relative}:1']))
        receipt = out/closure.RECEIPT
        original = receipt.read_bytes()
        with patch.object(closure, 'omp_scan', side_effect=scan_with_legacy_fixture):
            self.assertEqual(closure.verify(out, allow_partial=True)['advisory_legacy_sites'], [f'{relative}:1'])
            launcher.write_text('\n' + source, encoding='utf-8')
            with redirect_stderr(StringIO()) as stderr:
                status = closure.main(['verify', '--dir', str(out), '--allow-partial'])
            self.assertEqual(status, 2, stderr.getvalue())
            self.assertIn('advisory_legacy_sites', stderr.getvalue())
        self.assertEqual(receipt.read_bytes(), original)

    def test_production_scope_and_legacy_advisories(self):
        self.assertEqual(self.record['omp']['scope'], ['checks', 'generators', 'tools'])
        all_files = sum(1 for tree in ('checks', 'generators', 'tools') for _ in (ROOT/tree).rglob('*.py'))
        self.assertEqual(self.record['omp']['scanned'], all_files)
        self.assertEqual(self.record['omp']['uncapped'], [])
        _, legacy = closure.omp_scan(ROOT, (OVERLAY_PREFIX.removesuffix('/'), 'examples', 'models'))
        self.assertEqual(self.record['advisory_legacy_sites'], legacy)
        self.assertEqual(self.record['omp']['environment'], {
            'OMP_THREAD_LIMIT': '1', 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
            'RUBYOPT': '--disable-gems', 'QT_QPA_PLATFORM': 'offscreen',
        })

        scratch = self.work/'ast-fixture'
        for tree in closure.OMP_SCOPE + closure.LEGACY_SCOPE:
            path = scratch/tree/'nested'/'uncapped.py'
            path.parent.mkdir(parents=True)
            path.write_text("subprocess.run(['ngspice', '-b', 'probe.cir'])\n", encoding='utf-8')
        with patch.object(closure, 'ROOT', scratch):
            with self.assertRaisesRegex(closure.Regression, r'tools/nested/uncapped.py:1'):
                closure.omp_evidence(controls=False)
            for tree in closure.OMP_SCOPE:
                (scratch/tree/'nested/uncapped.py').write_text(
                    "subprocess.run(['ngspice', '-b', 'probe.cir'], env=single_thread_env())\n", encoding='utf-8')
            result, advisory = closure.omp_evidence(controls=True)
        self.assertEqual(result['scanned'], 3)
        self.assertEqual(result['uncapped'], [])
        self.assertEqual(advisory, [f'{tree}/nested/uncapped.py:1' for tree in closure.LEGACY_SCOPE])

    def test_analytic_and_qualification_boundaries(self):
        qualification = closure.qualification_evidence(controls=True)
        self.assertEqual(qualification['accepted'], [['nfet_core', 'ss', 125, 1.0], ['nfet_hvt', 'tt', 27, 1.0]])
        self.assertEqual(qualification['refused'], [['nfet_hvt', 'ss', 125, 1.0], ['pfet_thkox', 'tt', 125, 1.8]])
        kelvin = closure.kelvin_evidence(controls=True)
        self.assertEqual(kelvin['via_relative_tolerance'], 0.02)
        self.assertEqual(kelvin['unscaled_via1_low'], dict(total_ohm=63.55, total='accepted', via_residual='refused'))

    def test_batch_refuses_swapped_clean_reports(self):
        cells = {name: (self.work/f'{name}.gds', self.work/f'{name}.cdl') for name in closure.BATCH_CELLS}

        def write_batch(_entry, _batch_flag, manifest, _summary_flag, summary, *_args, **_kwargs):
            rows, clean_reports = [], []
            for entry in json.loads(manifest.read_bytes()):
                name = entry['id']
                fault = name not in cells
                report = Path(entry['report'])
                if kind == 'drc':
                    cell = 'NAND2_X1' if fault else name
                    markers = '<item><category>POLY.2</category></item>' if fault else ''
                    report.write_text(
                        f'<report-database><top-cell>{cell}</top-cell>'
                        '<categories><category><name>POLY.2</name></category></categories>'
                        f'<items>{markers}</items></report-database>', encoding='utf-8',
                    )
                    status = 'violation' if fault else 'clean'
                else:
                    cell = entry['cell']
                    report.write_text(f'#%lvsdb-klayout\nlayout(top({cell}) circuit({cell}))\n', encoding='utf-8')
                    status = 'mismatch' if fault else 'match'
                rows.append(dict(id=name, report=str(report), error=None, returncode=int(fault), status=status))
                if name in ('INV_X1', 'DFF_X1'):
                    clean_reports.append(report)
            if swap:
                first, second = clean_reports
                first_raw, second_raw = first.read_bytes(), second.read_bytes()
                first.write_bytes(second_raw)
                second.write_bytes(first_raw)
            summary.write_bytes(closure.canonical(rows))
            return subprocess.CompletedProcess([], 1)

        with patch.object(closure, 'write_gds'), patch.object(closure, 'run_cli', side_effect=write_batch):
            for kind, reason in (('drc', 'DRC report top cell'), ('lvs', 'LVS report circuit')):
                with self.subTest(kind=kind):
                    swap = False
                    closure.batch_evidence(self.work, cells, kind)
                    swap = True
                    with self.assertRaisesRegex(closure.Regression, f'{reason} does not match INV_X1'):
                        closure.batch_evidence(self.work, cells, kind)

    def test_receipt_rejects_malformed_and_rehashed_invalid_evidence(self):
        out = self.work/'bad-receipt'
        closure.publish(out, self.record)
        path = out/'receipt.json'
        original = path.read_bytes()
        for raw, error in (
            (b'\xff', 'utf-8'),
            (original + b'\n', 'canonical'),
            (original.replace(b'"schema":1', b'"schema":2'), 'schema'),
            (original.replace(b'"launches":0', b'"launches":1'), 'SHA-256'),
            (original.replace(b'"launches":0', b'"launches":1e9999'), 'non-finite'),
            (b'{"schema":1,' + original[1:], 'duplicate'),
        ):
            with self.subTest(error=error):
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, error):
                    closure.verify(out, allow_partial=True)
        modified = dict(self.record, reuse=dict(self.record['reuse'], launches=False))
        path.write_bytes(closure.canonical({**modified, 'receipt_sha256': closure.digest(closure.canonical(modified))}))
        with self.assertRaisesRegex(ValueError, 'reuse evidence'):
            closure.verify(out, allow_partial=True)
        path.write_bytes(original)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private ownership'):
            closure.verify(out, allow_partial=True)
        path.unlink()
        path.symlink_to(self.partial/'receipt.json')
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            closure.verify(out, allow_partial=True)

    def test_publish_is_no_replace_even_with_concurrent_writers(self):
        out = self.work/'race'

        def publish(record):
            try:
                closure.publish(out, record)
            except FileExistsError:
                return None
            return record

        records = [self.record, dict(self.record, ledger=dict(self.record['ledger'], verify_sha256='0'*64))]
        with ThreadPoolExecutor(max_workers=2) as pool:
            successes = [result for result in pool.map(publish, records) if result is not None]
        self.assertEqual(len(successes), 1)
        record = successes[0]
        self.assertEqual((out/'receipt.json').read_bytes(),
                         closure.canonical({**record, 'receipt_sha256': closure.digest(closure.canonical(record))}))

    def test_regression_exit_is_distinct_from_input_refusal(self):
        out = self.work/'regression'
        with patch.object(closure, 'registration', side_effect=closure.Regression('registration drift')), \
                redirect_stderr(StringIO()) as stderr:
            self.assertEqual(closure.main(['capture', '--out', str(out)]), 1)
        self.assertIn('registration drift', stderr.getvalue())
        self.assertFalse(out.exists())


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires the pinned KLayout application')
class NativeInterop(Workspace):
    def test_full_verify_refuses_direct_ledger_failure_or_extra_newline(self):
        out = self.work/'ledger-cli-receipt'
        self.assert_cli(0, 1, 'capture', '--out', out, '--run-live', '--run-controls')
        receipt = out/closure.RECEIPT
        original = receipt.read_bytes()
        checkout = self.copy_checkout()
        self.assert_cli(0, 42, 'verify', '--dir', out, checkout=checkout)

        ledger = checkout/'tools/artifact_ledger.py'
        source = ledger.read_text(encoding='utf-8')
        for before, after, reason in (
            ('sys.path[:] =', 'if __package__:\n    sys.path[:] =', b'ModuleNotFoundError'),
            ("print(output, end='')", "print(output, end='' if __package__ else '\\n')",
             b'Ledger CLI output depends on entry point or hash seed'),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(source.count(before), 1)
                ledger.write_text(source.replace(before, after), encoding='utf-8')
                result = self.assert_cli(1, 42, 'verify', '--dir', out, checkout=checkout)
                self.assertIn(reason, result.stderr)
                self.assertEqual(receipt.read_bytes(), original)

    def test_live_batch_and_controls_are_byte_identical_across_hash_seeds(self):
        receipts = []
        for seed in (1, 42):
            out = self.work/f'seed-{seed}'
            self.assert_cli(0, seed, 'capture', '--out', out, '--run-live', '--run-controls')
            self.assert_cli(0, seed, 'verify', '--dir', out)
            receipts.append((out/'receipt.json').read_bytes())
        self.assertEqual(*receipts)
        live = json.loads(receipts[0])['native']
        for name in ('INV_X1', 'NAND2_X1', 'DFF_X1'):
            self.assertEqual(live['drc']['entries'][name],
                             dict(returncode=0, status='clean', non_density_violations={}))
            self.assertEqual(live['lvs']['entries'][name], dict(returncode=0, status='match'))
        drc = live['drc']['entries']['poly-spacing']
        self.assertEqual(drc['status'], 'violation')
        self.assertGreater(drc['non_density_violations']['POLY.2'], 0)
        self.assertEqual(live['lvs']['entries']['swapped-input'], dict(returncode=1, status='mismatch'))
        self.assertEqual(live['erc']['clean']['violations'], 0)
        self.assertEqual(live['erc']['overvoltage']['exit_code'], 1)
        self.assertEqual(live['erc']['overvoltage']['rules'], ['ERC_THIN_OXIDE_OVERVOLTAGE'])
