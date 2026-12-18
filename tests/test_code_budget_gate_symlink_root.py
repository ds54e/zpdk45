# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check checkout discovery, loader restrictions and the frozen installed releases."""
import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks.status_inputs import installed_digest
from generators.klayout import pdk, release, set_version
from tests.test_kit_release import make_command
from tools import code_budget_gate as gate
from tools.strict_io import canonical_json

ROOT = Path(__file__).resolve().parents[1]


class CheckoutRootTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.link = self.work/'zpdk45-link'
        self.link.symlink_to(ROOT, target_is_directory=True)

    def test_cli_matches_the_real_checkout_from_an_unrelated_directory(self):
        hop = self.work/'second-link'
        hop.symlink_to(self.link, target_is_directory=True)

        def run(root, *args):
            result = subprocess.run([sys.executable, '-B', root/'tools/code_budget_gate.py', *args],
                                    cwd=self.work, env=dict(os.environ, PYTHONPATH=str(root)), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(result.stdout, canonical_json(json.loads(result.stdout)))
            return result.stdout

        for args in (('--report',), ('--enforce', '--stage', 'v60')):
            expected = run(ROOT, *args)
            for link in (self.link, hop):
                with self.subTest(link=link.name, args=args):
                    self.assertEqual(run(link, *args), expected)

    def test_explicit_links_still_fail(self):
        for report in (gate.budget_report, gate.limit_report):
            with self.subTest(report=report.__name__), self.assertRaises(ValueError):
                report(self.link)
        (self.work/'tools').mkdir()
        (self.work/'tools/linked.py').symlink_to(ROOT/'tools/code_budget_gate.py')
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            gate.budget_report(self.work)

    def test_loader_calls_and_references_are_refused(self):
        for source in (
                "sys.modules['importlib'].import_module('os')", "sys.modules['builtins'].__import__('os')",
                "json.__spec__.loader.load_module('os')", "factory().import_module('os')",
                "obj.__builtins__", "obj.__loader__", "obj.__spec__", "obj.__dict__", "obj.__import__('os')",
                "fn = d['import_module']\nfn('os')", "fn = d['__import__']\nfn('os')",
                "mod = sys.modules['importlib']\nuse(mod)", "fn = vars(m)['load_module']",
                "fn = d['run_path']", "fn = d['find_spec']", "fn = d['run_module']",
                "fn = d['module_from_spec']", "fn = d['spec_from_file_location']",
                "ref = d['builtins']", "ref = d['_imp']", "ref = d['runpy']", "ref = d['pkgutil']",
                "obj.load_module('os')", "obj.create_module(spec)", "obj.exec_module(m)",
                "fn = mod.import_module", "fn = importlib.import_module", "fn = mod.run_path",
                "mod.__dict__['import_module']('os')", "__dict__['import_module']('os')",
                "vars(importlib)['import_module']('os')", "sys.modules['builtins']['__import__']('os')",
                "handlers['import_' + 'module']('os')", "key = 'run_module'\nhandlers[key]('os')",
                "mod.__dict__[key]('os')", "sys.modules[name][key]('os')", "vars(mod)[key]('os')",
                "handlers['import_module'][key]('os')", "api['load_module']('os')", "loader['exec_module'](m)"):
            with self.subTest(source=source):
                _, errors = gate._audit_loader_calls(ast.parse(source), 'generators/example.py')
                self.assertTrue(errors)
        for source in ("handlers['draw'](cell)", "fn = handlers['draw']\nfn(cell)", "mod = sys.modules['json']",
                       "import importlib\nimportlib.import_module('json')"):
            self.assertFalse(gate._audit_loader_calls(ast.parse(source), 'generators/example.py')[1])

    def test_only_single_membership_checks_may_read_the_instance_dictionary(self):
        def errors(source):
            return gate._audit_loader_calls(ast.parse(source), 'generators/example.py')[1]

        for source in ('name in obj.__dict__', 'name not in obj.__dict__'):
            with self.subTest(source=source):
                self.assertEqual(errors(source), [])
        for source in ("obj.__dict__['import_module']", "obj.__dict__[name]", "d = obj.__dict__",
                       "obj.__dict__.get('x')", "obj.__dict__.values()", "obj.__dict__ in items",
                       "name is obj.__dict__", "x == name in obj.__dict__", "name in obj.__dict__ in items"):
            with self.subTest(source=source):
                self.assertTrue(errors(source))

    def test_only_the_budget_gate_may_update_its_runpy_registry(self):
        path = 'tools/code_budget_gate.py'
        update = ast.parse("members['runpy'].update(entries)")
        self.assertEqual(gate._audit_loader_calls(update, path)[1], [])
        self.assertTrue(gate._audit_loader_calls(update, 'tools/example.py')[1])
        for source in ("d['runpy']", "sys.modules['importlib']", "members['runpy']", "d['runpy'].update(entries)",
                       "members['runpy'].get(name)", "fn = members['runpy'].update", "members['importlib'].update(d)"):
            with self.subTest(source=source):
                self.assertTrue(gate._audit_loader_calls(ast.parse(source), path)[1])
        for key in (*gate._LOADER_PARAMS, *gate._FILE_LOADERS):
            with self.subTest(key=key):
                tree = ast.parse(f"members[{key!r}].update(entries)")
                self.assertTrue(gate._audit_loader_calls(tree, path)[1])

    def test_frozen_budget_sources(self):
        for project, expected in (
                (pdk.shipped_50_budget, '325dffa83ffb50089ceb0b115dd2ad0c7f5540ef0313b50fa659aadffef31bfd'),
                (pdk.shipped_55_budget, 'b47237af5fbbc906c3ccf2e96bdf7fa6420728410b0cdb9cde7ea9a64780a1ee')):
            with self.subTest(project=project.__name__):
                data = project(ROOT)
                self.assertEqual(sha256(data).hexdigest(), expected)
                self.assertIn(b'ROOT = Path(__file__).absolute().parents[1]\n', data)

    def test_unexpected_release_inputs_are_refused(self):
        limits = self.work/'docs/limits.md'
        limits.parent.mkdir()
        limits.write_bytes(b'changed\n' + (ROOT/'docs/limits.md').read_bytes())
        with self.assertRaisesRegex(ValueError, 'release 5.5 limits'):
            pdk.shipped_55_limits(self.work)
        name = 'generators/digital/flow/kit_select.py'
        selector = self.work/name
        selector.parent.mkdir(parents=True)
        selector.write_bytes((ROOT/name).read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'kit_select.py: installed source differs'):
            pdk.restore_installed_sources(self.work, release.later_components((5, 5)))


class FrozenBuildTests(unittest.TestCase):
    def test_direct_and_switched_kits_match_the_shipped_files(self):
        with TemporaryDirectory() as work:
            checkout = set_version.copy_checkout(ROOT, Path(work)/'checkout')
            for version, count, digest in (
                    ((4, 5), 716, 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20'),
                    ((5, 0), 763, 'bcba925f824c351981d0d896b733d5045dbce717d12fd124b9783b653c9164a1')):
                tag = '.'.join(map(str, version))
                with self.subTest(version=tag):
                    direct = pdk.build(Path(work)/tag, selected=version)
                    for args in (('kit-version', f'VERSION={tag}'), ('pdk',)):
                        result = make_command(checkout, *args)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    for kit in (direct, checkout/'build/pdk'):
                        setup = kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
                        self.assertNotIn('parallel disable', setup.read_text())
                        self.assertEqual(sum(p.is_file() for p in kit.rglob('*')), count)
                        self.assertEqual(installed_digest(kit), digest)
