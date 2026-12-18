# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify shared kit permissions, full mutant coverage and shard membership."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
import unittest
from unittest.mock import patch

from models.fit.holdout_vault import GENESIS, evaluate_holdout
from tools import shard_plan
from tools.dropin_registry import load_registry, partition_lpt_shards
from tests.fast_kit_fixture import (MANIFEST, create_readonly_fixture, main, make_tech_overlay,
                                    teardown_readonly_fixture, weighted_set_cover)
from tools.zpdk45_assume import analyze_assumptions


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / 'pdk'
        for directory in ('tech', 'lib'):
            (self.source / directory).mkdir(parents=True)
        (self.source / 'tech/kit.json').write_bytes(b'{}\n')
        (self.source / 'lib/model').write_bytes(b'model\n')
        self.destination = self.root / 'fixture'

    def test_readonly_fixture_and_writable_overlay(self):
        fixture = create_readonly_fixture(self.source, self.destination)
        def hashes():
            return {name: hashlib.sha256((fixture / name).read_bytes()).hexdigest()
                    for name in ('tech/kit.json', 'lib/model')}

        before = hashes()
        manifest = (fixture / MANIFEST).read_bytes()
        expected = {'schema_version': 1, 'files': before}
        self.assertEqual(manifest.decode(), json.dumps(expected, sort_keys=True, separators=(',', ':')) + '\n')
        with patch.object(os, 'geteuid', return_value=os.geteuid() + 1):
            self.assertRaisesRegex(ValueError, 'effective UID', teardown_readonly_fixture, fixture)
        for path in (fixture, *fixture.rglob('*')):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o555 if path.is_dir() else 0o444)
        overlay = make_tech_overlay(fixture, self.root / 'overlay')
        self.assertFalse((overlay / 'tech').is_symlink())
        self.assertEqual({p.name for p in overlay.iterdir() if p.is_symlink()}, {'lib', MANIFEST})
        for path in (fixture / 'tech/kit.json', fixture / 'new', overlay / 'lib/model'):
            with self.subTest(path=path.name), self.assertRaises(PermissionError):
                path.write_bytes(b'blocked')
        (overlay / 'tech/kit.json').write_bytes(b'{"overlay": true}\n')
        self.assertEqual(hashes(), before)
        self.assertEqual((fixture / MANIFEST).read_bytes(), manifest)
        self.assertEqual((self.source / 'tech/kit.json').read_bytes(), b'{}\n')
        with patch.object(os, 'fchmod', wraps=os.fchmod) as chmod:
            teardown_readonly_fixture(fixture)
        self.assertCountEqual([call.args[1] for call in chmod.call_args_list], [0o700, 0o644] * 3)
        self.assertFalse(fixture.exists())

    def test_refuses_clobber_and_symlinks(self):
        self.destination.mkdir()
        (self.destination / 'keep').touch()
        (self.source / 'lib/link').symlink_to(self.source / 'tech', target_is_directory=True)
        self.assertRaises(FileExistsError, create_readonly_fixture, self.source, self.destination)
        self.assertTrue((self.destination / 'keep').exists())
        empty = self.root / 'new'
        self.assertRaisesRegex(ValueError, 'Symlink', create_readonly_fixture, self.source, empty)
        self.assertFalse(empty.exists())

    def test_teardown_refuses_nested_symlinks(self):
        fixture = create_readonly_fixture(self.source, self.destination)
        target = self.source / 'lib/model'
        target.chmod(0o440)
        link = fixture / 'tech/link'
        link.parent.chmod(0o755)
        link.symlink_to(target)
        self.assertRaisesRegex(ValueError, 'Symlink', teardown_readonly_fixture, fixture)
        self.assertTrue(link.is_symlink())
        self.assertEqual((target.read_bytes(), stat.S_IMODE(target.stat().st_mode)), (b'model\n', 0o440))
        self.assertTrue((fixture / 'lib/model').is_file())
        self.assertEqual(stat.S_IMODE(fixture.stat().st_mode), 0o555)

class SetCoverTests(unittest.TestCase):
    def setUp(self):
        self.modules = [
            dict(name='hygiene', wall_s=0.1, mutants_killed=['headers']),
            dict(name='bulk', wall_s=4, mutants_killed=list('abcd')),
            dict(name='left', wall_s=3.1, mutants_killed=list('abe')),
            dict(name='right', wall_s=3.1, mutants_killed=list('cdf')),
            dict(name='strict-io', wall_s=0.2, mutants_killed=[]),
        ]
        self.mandatory = ('strict-io', 'hygiene')

    def test_minimum_cover_with_mandatory_modules(self):
        result = weighted_set_cover(self.modules, budget_s=6.5, mandatory=self.mandatory)
        self.assertEqual(result, {'selected': ['strict-io', 'hygiene', 'left', 'right'],
                                  'total_wall_s': 6.5, 'coverage_pct': 100.0})
        self.assertEqual(result, weighted_set_cover(reversed(self.modules), budget_s=6.5,
                                                   mandatory=self.mandatory))
        with patch('tests.fast_kit_fixture.MAX_SEARCH_NODES', 1):
            result = weighted_set_cover(self.modules, mandatory=self.mandatory)
            self.assertEqual((result['total_wall_s'], result['coverage_pct']), (10.5, 100.0))

    def test_refuses_over_budget_and_missing_coverage(self):
        with self.assertRaisesRegex(ValueError, 'exceeds budget'):
            weighted_set_cover(self.modules, budget_s=6.49, mandatory=self.mandatory)
        with self.assertRaisesRegex(ValueError, 'Missing mandatory modules'):
            weighted_set_cover(self.modules, mandatory=('ast',))
        with self.assertRaisesRegex(ValueError, 'Mandatory modules alone'):
            weighted_set_cover(self.modules, budget_s=0.2, mandatory=self.mandatory)
        self.modules[-1]['required_mutants'] = ['duplicate-json-key']
        with self.assertRaisesRegex(ValueError, 'Uncoverable mutants: duplicate-json-key'):
            weighted_set_cover(self.modules, mandatory=self.mandatory)

    def test_cli_refuses_invalid_module_json(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'modules.json'
        for raw in ('{}', '[null]', '[]', '[{"name":"a","wall_s":1,"mutants_killed":[]}]',
                    '[{"name":"a","name":"b","wall_s":1,"mutants_killed":["x"]}]'):
            data.write_text(raw, encoding='utf-8')
            with self.subTest(raw=raw), patch('sys.stderr'), self.assertRaisesRegex(SystemExit, '^2$'):
                main(['select-fast-set', str(data)])

class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.entry = dict(schema_version=1, kind='check', name='sample',
                          script='checks/sample.py', typical_seconds=4)

    def write(self, filename, **fields):
        (self.root / filename).write_text(json.dumps(self.entry | fields), encoding='utf-8')

    def test_load_sorted_dropins_and_reject_duplicates(self):
        self.write('z.json', name='z', script='checks/z.py')
        self.write('a.json')
        self.write('standalone.json', kind='standalone', name='manual', script='checks/manual.py')
        loaded = load_registry(self.root, base_checks={'base': 'checks/base.py'}, base_standalone={'checks/old.py'})
        self.assertEqual(list(loaded['checks']), ['base', 'sample', 'z'])
        self.assertEqual(set(loaded['standalone']), {'manual', 'checks/old.py'})
        with self.assertRaisesRegex(ValueError, 'Duplicate script'):
            load_registry(self.root, base_standalone={'checks/z.py'})
        for label, fields in (('check name', dict(kind='standalone', script='checks/unique.py')),
                              ('script', dict(name='unique'))):
            self.write('b.json', **fields)
            with self.assertRaisesRegex(ValueError, f'Duplicate {label}'):
                load_registry(self.root)

    def test_refuses_invalid_schema_and_json(self):
        for fields in (dict(kind='other'), dict(typical_seconds=0), dict(typical_seconds=-1),
                       dict(typical_seconds=True), dict(typical_seconds=float('nan')),
                       dict(schema_version=True), dict(schema_version=1.0), dict(extra=True)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.write('bad.json', **fields)
                load_registry(self.root)
        for nested, error in (('{"x":1,"x":2}', 'Duplicate JSON key'), ('1e999', 'Nonfinite')):
            raw = json.dumps(self.entry)[:-1] + ', "metadata":' + nested + '}'
            (self.root / 'bad.json').write_text(raw, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, error):
                load_registry(self.root)

    def test_refuses_manifest_symlinks(self):
        self.write('real')
        (self.root / 'linked.json').symlink_to('real')
        for path in (self.root, self.root / 'linked.json'):
            with self.assertRaisesRegex(ValueError, '[Ss]ymlink'):
                load_registry(path)

    def test_shards_are_balanced_disjoint_and_exhaustive(self):
        items = [dict(name=name, typical_seconds=seconds) for name, seconds in
                 [('sram/core', 10), ('sram/functional', 3), ('pair/a', 9), ('pair/b', 4),
                  ('a', 7), ('b', 6), ('c', 5), ('d', 4)]]
        items[2]['colocation_group'] = items[3]['colocation_group'] = 'pair'
        for count, totals in ((2, [24, 24]), (3, [18, 17, 13])):
            with self.subTest(count=count):
                slots = [dict(shard_count=count, shard_index=i) for i in range(1, count + 1)]
                shards = [partition_lpt_shards(reversed(items), **slot) for slot in slots]
                self.assertEqual(shards, [partition_lpt_shards(items, **slot) for slot in slots])
                names = [[row['name'] for row in shard] for shard in shards]
                self.assertCountEqual([name for shard in names for name in shard], [r['name'] for r in items])
                for pair in ({'sram/core', 'sram/functional'}, {'pair/a', 'pair/b'}):
                    self.assertTrue(any(pair.issubset(shard) for shard in names))
                self.assertEqual([sum(row['typical_seconds'] for row in s) for s in shards], totals)
        with self.assertRaises(ValueError):
            partition_lpt_shards(items, shard_count=2, shard_index=0)


class GuardTests(unittest.TestCase):
    def test_holdout_head_recovery_and_rollback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        anchor = root / 'holdout_ledger.head'
        evaluate_holdout(root, 'test', {}, dict)
        anchor.write_text(GENESIS, encoding='ascii')
        evaluate_holdout(root, 'test', {}, dict)
        anchor.write_text(GENESIS, encoding='ascii')
        with self.assertRaisesRegex(ValueError, 'rolled back'):
            evaluate_holdout(root, 'test', {}, dict)

    def test_holdout_refuses_symlinks(self):
        for name in ('holdout_ledger.head', 'holdout_ledger.json', '.holdout_ledger.lock'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                evaluate_holdout(root, 'test', {}, dict)
                path = root / name
                path.rename(root / 'saved')
                path.symlink_to('saved')
                with self.assertRaises((ValueError, OSError)):
                    evaluate_holdout(root, 'test', {}, dict)

    def test_constant_band_offset(self):
        ledger = analyze_assumptions({'p': .1}, {'p': (0, 1)}, {},
                                     lambda p: {'gain': 4 if p['p'] == .1 else 1},
                                     inventory={'gain': []})
        record, = ledger.records
        self.assertEqual((record.sensitivity, record.variance_fraction), (-.75, 1.0))

    def test_inline_python_command_guards(self):
        snapshot = shard_plan.Snapshot.__new__(shard_plan.Snapshot)
        snapshot.entries = {'dev.secret'.replace('.', '/') + '.py': ('100644', '')}
        snapshot.ignored = lambda paths: sorted(path for path in paths if path in snapshot.entries)
        for code, error in (('from models.fit import v40_pipeline', 'holdout'), ('import dev.secret', 'export-ignored'),
                            ("__import__('dev.secret')", 'export-ignored'),
                            ("importlib.import_module('dev.secret')", 'export-ignored'), ('import', 'invalid Python')):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, error):
                snapshot.check_paths({'cmd': 'python3 -c ' + shlex.quote(code), 'dir': '/stage'}, [], {})
        snapshot.check_paths({'cmd': "python3 -c 'print(1)'", 'dir': '/stage'}, [], {})
