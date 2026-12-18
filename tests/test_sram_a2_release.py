# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the Option A2 release CLI with complete inventories and rejection controls."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
import errno
from io import StringIO
import json
import os
from pathlib import Path
from shutil import copytree
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.timing import check, samples
from generators.sram import _a2_helpers as a2_helpers, install
from generators.sram.contract import resolve_member
from generators.sram.liberty_release import MEASURED
from generators.sram.timing import liberty, publish, sweep
from tests.test_sram_liberty_release import synthetic_collection
from tests.test_sram_member_install import LEGACY_LIBRARY, LEGACY_LOADER, contents
from tools import sram_a2_release as release


NARROW, WIDE = release.MASTERS
LEGACY = 'ZPDK45_SRAM_4X2'


class A2Release(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='sram-a2-release-')))
        self.store, self.jobs, self.kit, self.out = (
            self.work / name for name in ('pieces', 'jobs', 'installed/kit', 'out'))
        self.store.mkdir()
        self.kit.mkdir(parents=True)
        self.contract, self.shards = self.write_jobs(NARROW, self.jobs)

    def write_jobs(self, master, jobs):
        jobs.mkdir()
        contract = resolve_member(master)
        shards = sweep.inventory(contract)
        inputs = {corner: SimpleNamespace(numbering=b'test numbering') for corner in sweep.CORNERS_ORDER}
        sweep.atomic_json(jobs / 'freeze.json', sweep.freeze(contract, inputs, shards))
        (jobs / 'shards.txt').write_text(''.join(f'{number:03} {name} {len(cases)} cases   fixture\n' for number,
                                                 (name, cases) in enumerate(shards.items(), 1)), encoding='ascii')
        return contract, shards

    def write_pieces(self, master, jobs, shards):
        source, freeze_sha = self.store / master.lower(), sweep.digest((jobs / 'freeze.json').read_bytes())
        for name, cases in shards.items():
            shard = source / name
            directory = shard / 'cases'
            directory.mkdir(parents=True)
            for case in cases:
                sweep.case_path(shard, case).write_bytes(sweep.canonical(dict(case=asdict(case))))
            sweep.atomic_json(shard / 'progress.json', dict(
                shard=name, planned_cases=len(cases), complete_cases=len(cases), refused_cases=0))
            sweep.atomic_json(shard / '.complete', dict(
                master=master, shard=name, freeze_sha256=freeze_sha, case_count=len(cases)))
        return source

    def narrow_pieces(self):
        return self.write_pieces(NARROW, self.jobs, self.shards)

    def command(self, args, code=0):
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            actual = release.main([str(arg) for arg in args])
        self.assertEqual(actual, code, stdout.getvalue() + stderr.getvalue())
        return stderr.getvalue()

    def audit(self, *arguments, code=0, out=None):
        out = out or self.work / 'preflight.json'
        self.command(['preflight', '--piece-store', self.store, '--out', out, *arguments], code)
        return json.loads(out.read_bytes())

    def pipeline(self, *flags, code=0, master=NARROW, store=None, out=None):
        out = out or self.out
        diagnostic = self.command(['run', '--master', master, '--piece-store', store or self.store,
                                   '--jobs', self.jobs, '--kit', self.kit, '--out', out, *flags], code)
        path = out / release.RECEIPT
        if not path.is_file():
            path = Path(diagnostic.strip().split('(receipt: ', 1)[1].removesuffix(')'))
        result = json.loads(path.read_bytes())
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['master'], master)
        self.assertEqual(result['status'], 'pass' if code == 0 else 'fail')
        self.assertEqual(set(result['stages']), set(release.STAGES))
        self.assertTrue(all(stage['elapsed_s'] >= 0 for stage in result['stages'].values()))
        if code:
            self.assertTrue(result['error'])
        return result, path

    def assert_stage_statuses(self, result, **expected):
        for stage, status in expected.items():
            self.assertEqual(result['stages'][stage]['status'], status, stage)

    def stage_stubs(self, *, verify_error=None, opensta=True, after_verify_install=None, during_opensta=None):
        order = []
        freeze, raw = self.jobs / 'freeze.json', b'{ "complete": true }\n'
        freeze_sha, collection_sha = sweep.digest(freeze.read_bytes()), sweep.digest(raw)
        collected, published = self.out / 'collected', self.out / 'published'
        installed = self.kit / self.contract.data['library'] / 'liberty'
        views = {liberty.library_name(self.contract, corner, view) + '.lib': f'{corner} {view}\n'.encode('ascii')
                 for corner in sweep.CORNERS_ORDER for view in ('min', 'max')}
        record = sweep.canonical(dict(files=[dict(filename=name, sha256=sweep.digest(data))
                                             for name, data in views.items()]))

        def collect(args, contract, shards):
            order.append('reduce')
            self.assertEqual((args.out, args.freeze, args.core, args.qualification), (collected, freeze, None, None))
            self.assertEqual((contract, shards), (self.contract, self.shards))
            (collected / 'collection.json').write_bytes(raw)
            return dict(complete=True, completed_cases=9318, expected_cases=9318)

        def publish_fixture(jobs, collection, destination, **options):
            order.append('publish')
            self.assertEqual((jobs, collection, destination), (self.jobs, collected, published))
            self.assertEqual(options, dict(freeze_sha256=freeze_sha, collection_sha256=collection_sha, master=NARROW,
                                           core=None, qualification=None, work_dir=self.out / 'publish-verify'))
            self.assertEqual((collection / 'collection.json').read_bytes(), raw)
            published.mkdir()
            (published / 'record.json').write_bytes(record)
            for name, data in views.items():
                (published / name).write_bytes(data)

        def verify(record_path, frozen, accepted, work, **options):
            order.append('verify')
            self.assertEqual((record_path, frozen, accepted, work),
                             (published / 'record.json', freeze, collected / 'collection.json', self.out / 'verify'))
            self.assertEqual(options, dict(shipped_dir=published, master=NARROW, core=None, qualification=None))
            self.assertEqual(record_path.read_bytes(), record)
            if verify_error:
                raise ValueError(verify_error)

        def install_fixture(kit, master, source, *, provenance):
            order.append('install')
            self.assertEqual((kit, master, source, provenance), (self.kit, NARROW, published, MEASURED))
            copytree(source, installed)

        def verify_install(kit, master, *, provenance):
            order.append('verify_install')
            self.assertEqual((kit, master, provenance), (self.kit, NARROW, MEASURED))
            if after_verify_install is not None:
                after_verify_install(installed)

        def qualify(work, kit, master, source):
            order.append('opensta')
            self.assertEqual((work, kit, master, source), (self.out / 'opensta', self.kit, NARROW, installed))
            self.assertEqual(contents(source), contents(published))
            if during_opensta is not None:
                during_opensta(source)
            return dict(master=NARROW, liberty_views=6, path_queries=480, negative_controls=2,
                        opensta_version='fixture')

        for module, name, callback in ((sweep, 'collect_member', collect), (publish, 'publish', publish_fixture),
                (publish, 'verify_release', verify), (install, 'install_member_views', install_fixture),
                (install, 'verify_member_views', verify_install)):
            self.enterContext(patch.object(module, name, side_effect=callback))
        timing_module = SimpleNamespace(qualify_member_timing=qualify) if opensta else SimpleNamespace()
        self.enterContext(patch.object(release, 'import_module', return_value=timing_module))
        return order, (freeze_sha, collection_sha, sweep.digest(record))

    def test_audit_two_complete_members_and_exact_refusals(self):
        narrow, wide_jobs = self.narrow_pieces(), self.work / 'wide-jobs'
        _, wide_shards = self.write_jobs(WIDE, wide_jobs)
        wide = self.write_pieces(WIDE, wide_jobs, wide_shards)
        arguments = ['--master', 'all', '--freeze-8x2', self.jobs / 'freeze.json',
                     '--freeze-8x4', wide_jobs / 'freeze.json']
        report = self.audit(*arguments)
        self.assertTrue(report['ready'])
        for master, count in ((NARROW, 255), (WIDE, 279)):
            row = report['masters'][master]
            self.assertEqual(row, dict(present_count=count, expected_count=count, completion_pct=100.0,
                                       missing_shards=[], invalid_shards=[], partial_dirs=[], ready=True,
                                       freeze_sha256=row['freeze_sha256']))
        missing, tampered = next(iter(self.shards)), next(iter(wide_shards))
        (narrow / missing).rename(self.work / 'missing')
        report = self.audit('--master', NARROW, '--freeze-8x2', self.jobs / 'freeze.json', code=2)
        self.assertFalse(report['ready'])
        first = report['masters'][NARROW]
        self.assertEqual(
            release._a2_helpers.inspect_pieces(narrow, NARROW, self.shards, first['freeze_sha256'], jobs=1),
            release._a2_helpers.inspect_pieces(narrow, NARROW, self.shards, first['freeze_sha256'], jobs=4))
        marker = wide / tampered / '.complete'
        saved = sweep.read_json(marker)
        sweep.atomic_json(marker, dict(saved, freeze_sha256='0' * 64))
        wide_arguments = ('--master', WIDE, '--freeze-8x4', wide_jobs / 'freeze.json')
        report = self.audit(*wide_arguments, code=2)
        self.assertFalse(report['ready'])
        second = report['masters'][WIDE]
        self.assertEqual((first['present_count'], first['missing_shards'], first['invalid_shards']),
                         (254, [missing], []))
        self.assertEqual(first['completion_pct'], 100 * 254 / 255)
        self.assertEqual((second['present_count'], second['missing_shards'], second['invalid_shards']),
                         (279, [], [tampered]))
        self.assertEqual(second['completion_pct'], 100 * 278 / 279)
        self.assertFalse(first['ready'])
        self.assertFalse(second['ready'])
        sweep.atomic_json(marker, saved)
        partial = wide / (tampered + '.tmp.1')
        partial.mkdir()
        second = self.audit(*wide_arguments, code=2)['masters'][WIDE]
        self.assertEqual(second['invalid_shards'], [partial.name])
        self.assertEqual(second['partial_dirs'], [partial.name])

    def test_default_freeze_comes_from_the_members_jobs_directory(self):
        with patch.object(sweep, 'jobs_directory', return_value=self.jobs) as jobs:
            report = self.audit('--master', NARROW, code=2)
        jobs.assert_called_once_with(self.contract)
        self.assertEqual(report['masters'][NARROW]['missing_shards'], sorted(self.shards))

    def test_preflight_refuses_outputs_anywhere_in_the_piece_store(self):
        blob = self.store / '.a2-rc' / ('a' * 64)
        blob.parent.mkdir()
        blob.write_bytes(b'cached release bytes')
        wide_jobs = self.work / 'wide-jobs'
        self.write_jobs(WIDE, wide_jobs)
        freezes = {NARROW: self.jobs / 'freeze.json', WIDE: wide_jobs / 'freeze.json'}
        injected = self.store / WIDE.lower() / 'injected_dir'
        cases = ((NARROW, injected / 'preflight.json'), ('all', blob),
                 (NARROW, self.store / 'preflight.json'))
        for master, out in cases:
            with self.subTest(master=master, out=out), self.assertRaisesRegex(ValueError, 'must be separate'):
                release.preflight(self.store, out, freezes, master=master)
        self.assertFalse(injected.exists())
        self.assertFalse((self.store / 'preflight.json').exists())
        self.assertEqual(blob.read_bytes(), b'cached release bytes')

    def test_partial_explicit_freeze_pair_replaces_ready_report(self):
        path = self.work / 'preflight.json'
        for option in ('--freeze-8x2', '--freeze-8x4'):
            with self.subTest(option=option):
                sweep.atomic_json(path, dict(ready=True))
                report = self.audit('--master', 'all', option, self.jobs / 'freeze.json', code=2, out=path)
                self.assertFalse(report['ready'])
                self.assertEqual(report['masters'], {})
                self.assertIn('requires both --freeze-8x2 and --freeze-8x4 or neither', report['error'])

    def test_missing_freeze_replaces_ready_report(self):
        self.narrow_pieces()
        freeze = self.jobs / 'freeze.json'
        flags = ('--master', NARROW, '--freeze-8x2', freeze)
        self.assertTrue(self.audit(*flags)['ready'])
        freeze.unlink()
        report = self.audit(*flags, code=2)
        self.assertFalse(report['ready'])
        self.assertIn('freeze.json: expected a regular file', report['error'])

    def test_full_pipeline_chains_on_disk_bytes(self):
        self.narrow_pieces()
        self.assertTrue(self.audit('--master', NARROW, '--freeze-8x2', self.jobs / 'freeze.json')['ready'])
        order, digests = self.stage_stubs()
        result, path = self.pipeline('--require-opensta')
        self.assertEqual(path, self.out / release.RECEIPT)
        self.assertEqual(order, ['reduce', 'publish', 'verify', 'install', 'verify_install', 'opensta'])
        keys = ('freeze_sha256', 'collection_sha256', 'record_sha256')
        self.assertEqual(tuple(result[key] for key in keys), digests)
        stages = result['stages']
        self.assertTrue(all(row['status'] == 'pass' for row in stages.values()))
        self.assertEqual(tuple(stages['publish'][key] for key in keys), digests)
        self.assertEqual(stages['reduce']['collection_sha256'], digests[1])
        self.assertEqual(stages['install']['record_sha256'], digests[2])
        self.assertEqual(stages['opensta']['record_sha256'], digests[2])
        self.assertEqual(stages['opensta']['qualification'], dict(
            master=NARROW, liberty_views=6, path_queries=480, negative_controls=2, opensta_version='fixture'))
        self.assertEqual(list(self.out.glob('*.tmp.*')), [])

    def test_dry_run_writes_deterministic_exact_paths_and_enforces_readiness(self):
        order, _ = self.stage_stubs()
        result, _ = self.pipeline('--dry-run', code=2)
        self.assertEqual(result['mode'], 'plan')
        plan_path = self.out / 'pipeline-plan.json'
        incomplete = plan_path.read_bytes()
        self.assertFalse(json.loads(incomplete)['ready'])
        self.pipeline('--plan-only', '--allow-incomplete-dry-run')
        self.assertEqual(plan_path.read_bytes(), incomplete)
        self.narrow_pieces()
        self.pipeline('--dry-run')
        raw = plan_path.read_bytes()
        plan = json.loads(raw)
        self.assertTrue(plan['ready'])
        self.assertEqual(plan['preflight']['present_count'], 255)
        self.assertEqual(plan['stages']['reduce']['inputs']['piece_store'], str(self.store / NARROW.lower()))
        self.assertTrue(plan['stages']['reduce']['inputs']['require_same_fs'])
        self.assertEqual(plan['stages']['publish']['inputs']['collection'], str(self.out / 'collected/collection.json'))
        self.assertEqual(len(plan['stages']['publish']['outputs']), 7)
        self.assertEqual(plan['stages']['publish']['publish_work'], str(self.out / 'publish-verify'))
        self.assertIn(str(self.kit / 'libs.tech/openroad' / f'{NARROW.lower()}.tcl'),
                      plan['stages']['install']['outputs'])
        self.assertEqual(plan['stages']['opensta']['inputs']['installed_liberty'],
                         str(self.kit / self.contract.data['library'] / 'liberty'))
        self.pipeline('--dry-run')
        self.assertEqual(plan_path.read_bytes(), raw)
        self.assertEqual(order, [])
        self.assertEqual({path.name for path in self.out.iterdir()}, {release.RECEIPT, 'pipeline-plan.json'})

    def test_bad_jobs_on_retry_replaces_passing_dry_run_receipt(self):
        flags = ('--dry-run', '--allow-incomplete-dry-run')
        _, first = self.pipeline(*flags)
        result, retry = self.pipeline(*flags, '--jobs', '~zpdk45-missing-user/jobs', code=2)
        self.assertEqual(retry, first)
        self.assertIn('Could not determine home directory', result['error'])
        self.assertEqual(result['stages']['reduce']['status'], 'not_run')

    def test_retry_invalidates_passing_receipt_before_input_validation(self):
        flags = ('--dry-run', '--allow-incomplete-dry-run')
        _, receipt = self.pipeline(*flags)

        def interrupt(*_):
            self.assertFalse(receipt.exists())
            raise KeyboardInterrupt

        with patch.object(release, '_arguments', side_effect=interrupt):
            result, retry = self.pipeline(*flags, code=2)
        self.assertEqual(retry, receipt)
        self.assertIn('KeyboardInterrupt', result['error'])

    def test_refuses_bad_master_before_reduce(self):
        for master, error in ((LEGACY, 'requires an Option A2 master'), ('unknown', 'Unknown SRAM master')):
            with self.subTest(master=master), patch.object(release._a2_helpers, 'reduce') as reduce:
                result, _ = self.pipeline(master=master, code=2)
                self.assertIn(error, result['error'])
                reduce.assert_not_called()

    def test_refuses_overlap_in_both_directions_with_safe_receipt(self):
        outputs = (self.kit / 'out', self.store / 'out', self.jobs / 'out', self.kit.parent,
                   Path(f'/{self.store}/out'))
        with patch.object(release._a2_helpers, 'reduce') as reduce:
            for out in outputs:
                with self.subTest(out=out):
                    result, receipt = self.pipeline(out=out, code=2)
                    self.assertIn('must be separate', result['error'])
                    self.assertFalse((out / release.RECEIPT).exists())
                    self.assertFalse(any(receipt.is_relative_to(path) for path in (self.kit, self.store, self.jobs)))
            reduce.assert_not_called()
        self.assertEqual(list(self.kit.iterdir()), [])
        self.assertEqual(list(self.store.iterdir()), [])

    def test_refuses_symlinked_store_and_output_without_following_links(self):
        store_link = self.work / 'store link'
        store_link.symlink_to(self.store, target_is_directory=True)
        target = self.work / 'out target'
        target.mkdir()
        output_link = self.work / 'out link'
        output_link.symlink_to(target, target_is_directory=True)
        (self.store / NARROW.lower()).symlink_to(target, target_is_directory=True)
        with patch.object(release._a2_helpers, 'reduce') as reduce:
            for paths in (dict(store=store_link), dict(out=output_link), dict(out=output_link / 'child'), {}):
                with self.subTest(paths=paths):
                    result, _ = self.pipeline(code=2, **paths)
                    self.assertIn('symbolic links', result['error'])
            reduce.assert_not_called()
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(list(self.store.iterdir()), [self.store / NARROW.lower()])

    def test_refusal_receipt_skips_shared_parents(self):
        target = self.work / 'target'
        target.mkdir()
        for mode in (0o770, 0o777, 0o1777):
            with self.subTest(mode=oct(mode)):
                shared = self.work / oct(mode)
                shared.mkdir()
                shared.chmod(mode)
                link = shared / 'link'
                link.symlink_to(target, target_is_directory=True)
                result, receipt = self.pipeline(out=link / 'child', code=2)
                self.assertIn('symbolic links', result['error'])
                self.assertEqual(receipt.parent, self.work)
                self.assertEqual(list(shared.iterdir()), [link])
        self.assertEqual(list(target.iterdir()), [])

    def test_open_store_normalizes_dot_segments_without_ghost_directories(self):
        with a2_helpers.open_store(self.work / 'ghost_dir' / '..' / 'store', create=True):
            pass
        self.assertTrue((self.work / 'store').is_dir())
        self.assertFalse((self.work / 'ghost_dir').exists())

    def test_open_store_ignores_non_sticky_writable_cwd_stepped_out_of(self):
        cwd = self.work / 'open_cwd'
        cwd.mkdir()
        cwd.chmod(0o777)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(cwd)
        with a2_helpers.open_store(Path('../private_store'), create=True):
            pass
        self.assertTrue((self.work / 'private_store').is_dir())
        with self.assertRaises(ValueError):
            with a2_helpers.open_store(Path('child'), create=True):
                pass

    def test_open_store_still_refuses_symlink_components_after_normalizing(self):
        target = self.work / 'target'
        (target / 'inner').mkdir(parents=True)
        link = self.work / 'link'
        link.symlink_to(target, target_is_directory=True)
        for store in (link / 'inner', link / '.' / 'inner', self.work / 'x' / '..' / 'link' / 'inner'):
            with self.subTest(store=store), self.assertRaises((OSError, ValueError)):
                with a2_helpers.open_store(store):
                    pass

    def reduce_args(self, store, out=None, *, prune_orphans=False):
        return SimpleNamespace(master=NARROW, piece_store=Path(store), freeze=self.jobs / 'freeze.json',
                               out=Path(out or self.out), verify_only=True,
                               prune_orphans=prune_orphans, min_age_seconds=300, legacy_quiesced=False)

    def test_reduce_uses_one_store_identity_across_symlink_dotdot(self):
        lexical, physical = self.work / 'store', self.work / 'other' / 'store'
        for store in (lexical, physical):
            (store / NARROW.lower()).mkdir(parents=True)
        (physical.parent / 'child').mkdir()
        (self.work / 'link').symlink_to(physical.parent / 'child', target_is_directory=True)
        seen = []

        def observe(store, *_args, **_kwargs):
            seen.append(('scan', Path(os.path.normpath(store.absolute()))))
            return {key: [] for key in ('pruned', 'skipped_active', 'skipped_recent_legacy', 'unknown_ownership')}

        def inspect(source, *_args, **_kwargs):
            seen.append(('inspect', source.parent))
            return [], [f'{next(iter(self.shards))}.tmp.x']

        with (patch.object(a2_helpers, 'scan_partials', side_effect=observe),
              patch.object(a2_helpers, 'inspect_pieces', side_effect=inspect),
              redirect_stderr(StringIO())):
            a2_helpers.reduce(self.reduce_args(self.work / 'link' / '..' / 'store', prune_orphans=True))
        self.assertEqual({kind for kind, _ in seen}, {'scan', 'inspect'})
        self.assertEqual({path for _, path in seen}, {lexical})

    def test_reduce_overlap_check_covers_symlink_alias_of_store(self):
        alias = self.work / 'alias'
        alias.symlink_to(self.store, target_is_directory=True)
        for out in (self.store / 'child', alias / 'child'):
            with self.subTest(out=out):
                with self.assertRaisesRegex(release.shard_plan.Refusal, 'must be separate'):
                    a2_helpers.reduce(self.reduce_args(alias, out))

    def test_refusal_receipt_reports_when_no_safe_parent_exists(self):
        shared = self.work / 'shared'
        shared.mkdir()
        shared.chmod(0o1777)
        out = shared / 'link'
        out.symlink_to(self.out, target_is_directory=True)
        label = release.shard_plan.sha256(os.fsencode(out))[:16]
        name = f'pipeline-result.{label}.json'
        reserved = {parent / name for parent in shared.parents}
        protected_paths = release._protected_paths
        with patch.object(release, '_protected_paths', side_effect=lambda paths: protected_paths(paths) | reserved):
            diagnostic = self.command(['run', '--master', NARROW, '--piece-store', self.store,
                                       '--jobs', self.jobs, '--kit', self.kit, '--out', out], code=2)
        self.assertIn('cannot write failure receipt: No safe directory', diagnostic)
        self.assertIn('symbolic links', diagnostic)
        self.assertEqual(list(shared.iterdir()), [out])
        self.assertFalse(self.out.exists())
        self.assertFalse(any(path.exists() for path in reserved))

    def test_refusal_receipt_is_private_and_never_clobbers(self):
        out = self.store / 'out'
        _, receipt = self.pipeline(out=out, code=2)
        self.assertEqual(receipt.parent, self.work)
        with self.subTest(check='mode'):
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        sentinel = self.work / 'sentinel'
        sentinel.write_bytes(b'keep these bytes')
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                if symlink:
                    receipt.unlink()
                    receipt.symlink_to(sentinel)
                else:
                    receipt.write_bytes(sentinel.read_bytes())
                diagnostic = self.command(['run', '--master', NARROW, '--piece-store', self.store,
                                           '--jobs', self.jobs, '--kit', self.kit, '--out', out], code=2)
                self.assertEqual(receipt.is_symlink(), symlink)
                self.assertEqual(receipt.read_bytes(), b'keep these bytes')
                self.assertIn('cannot write failure receipt', diagnostic)
                self.assertIn('must be separate', diagnostic)
        self.assertFalse(out.exists())

    def test_refuses_missing_shard_before_publish(self):
        source, missing = self.narrow_pieces(), next(iter(self.shards))
        (source / missing).rename(self.work / 'missing')
        with patch.object(publish, 'publish') as publish_fixture:
            result, _ = self.pipeline(code=2)
            publish_fixture.assert_not_called()
        self.assertEqual(result['stages']['reduce']['status'], 'fail')
        self.assertEqual(result['stages']['reduce']['missing_shards'], [missing])
        self.assertEqual(result['stages']['publish']['status'], 'not_run')

    def test_require_same_fs_refuses_exdev_without_copying_or_changing_collection(self):
        source, first = self.narrow_pieces(), next(iter(self.shards))
        existing = self.work / 'kept collection'
        existing.mkdir()
        collection = existing / 'collection.json'
        collection.write_bytes(b'accepted fixture collection')
        before = contents(existing)
        original_link = os.link
        linked = {}

        def cross_device(src, dest):
            if not linked:
                original_links = src.stat().st_nlink
                original_link(src, dest)
                linked[src] = original_links
                return
            raise OSError(errno.EXDEV, 'fixture cross-device link')

        planner = release._a2_helpers
        with (patch.object(planner.os, 'link', side_effect=cross_device) as link,
              patch.object(planner.shutil, 'copy2') as copy,
              self.assertRaisesRegex(release.shard_plan.Refusal, '--require-same-fs')):
            planner.stage_pieces(source, existing, [first], require_same_fs=True)
        self.assertEqual(link.call_count, 2)
        copy.assert_not_called()
        self.assertEqual(contents(existing), before)
        self.assertEqual({path: path.stat().st_nlink for path in linked}, linked)
        with (patch.object(planner.os, 'link', side_effect=OSError(errno.EXDEV, 'fixture cross-device link')),
              patch.object(planner.shutil, 'copy2') as copy,
              patch.object(sweep, 'collect_member') as collect, redirect_stderr(StringIO())):
            reduced = self.work / 'literal reduce'
            code = planner.main(['reduce', '--master', NARROW, '--piece-store', str(self.store),
                                 '--freeze', str(self.jobs / 'freeze.json'), '--out', str(reduced),
                                 '--jobs', '4', '--require-same-fs'])
        self.assertEqual(code, 2)
        self.assertIn('--require-same-fs', sweep.read_json(reduced / 'reduce-status.json')['error'])
        self.assertEqual({path.name for path in reduced.iterdir()}, {'reduce-status.json'})
        copy.assert_not_called()
        collect.assert_not_called()
        separate = self.work / 'separate' / 'out'
        for out, flags in ((self.out, ()), (separate, ('--require-same-fs',))):
            with (self.subTest(flags=flags),
                  patch.object(planner.os, 'link', side_effect=OSError(errno.EXDEV, 'fixture cross-device link')),
                  patch.object(planner.shutil, 'copy2') as copy, patch.object(sweep, 'collect_member') as collect,
                  patch.object(publish, 'publish') as publish_fixture):
                result, _ = self.pipeline(*flags, out=out, code=2)
                collected = out / 'collected'
                self.assertIn('--require-same-fs', sweep.read_json(collected / 'reduce-status.json')['error'])
                self.assertEqual(set(path.name for path in collected.iterdir()), {'reduce-status.json'})
                self.assertEqual(result['stages']['publish']['status'], 'not_run')
                self.assertFalse((out / 'published').exists())
                collect.assert_not_called()
                publish_fixture.assert_not_called()
                copy.assert_not_called()

    def collection_staging_fixture(self, directory, *, parents=False):
        receipt = self.store / directory / 'receipt'
        receipt.parent.mkdir(parents=parents)
        receipt.write_bytes(b'piece receipt')
        self.out.mkdir()
        return release._a2_helpers, receipt

    def assert_collection_untouched(self, receipt, copy):
        copy.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(receipt.read_bytes(), b'piece receipt')
        self.assertEqual(receipt.stat().st_nlink, 1)

    def test_collection_staging_propagates_link_errors_without_copying(self):
        planner, receipt = self.collection_staging_fixture('shard')
        for error in (errno.ENOSPC, errno.EACCES, errno.ENOENT, errno.EEXIST,
                      errno.EMLINK, errno.EPERM, errno.EOPNOTSUPP):
            failure = OSError(error, os.strerror(error))
            with (self.subTest(error=errno.errorcode[error]),
                  patch.object(planner.os, 'link', side_effect=failure) as link,
                  patch.object(planner.shutil, 'copy2') as copy, self.assertRaises(OSError) as caught):
                planner.stage_pieces(self.store, self.out, ['shard'])
            self.assertIs(caught.exception, failure)
            link.assert_called_once()
            self.assert_collection_untouched(receipt, copy)

    def test_collection_staging_refuses_special_files_in_read_only_directories(self):
        planner, receipt = self.collection_staging_fixture('shard/nested', parents=True)
        for kind in ('fifo', 'dangling', 'alias'):
            with self.subTest(kind=kind):
                unsafe = receipt.with_name(kind)
                if kind == 'fifo':
                    os.mkfifo(unsafe)
                else:
                    unsafe.symlink_to(receipt.name if kind == 'alias' else 'missing')
                receipt.parent.chmod(0o555)
                try:
                    with (patch.object(planner.os, 'link', wraps=os.link) as link,
                          patch.object(planner.shutil, 'copy2') as copy,
                          self.assertRaisesRegex(ValueError, f'Unsafe tree entry: {kind}')):
                        planner.stage_pieces(self.store, self.out, ['shard'])
                    self.assertTrue(all(call.args[0] == receipt for call in link.call_args_list))
                    self.assert_collection_untouched(receipt, copy)
                    self.assertEqual(stat.S_IMODE(receipt.parent.stat().st_mode), 0o555)
                    if kind == 'fifo':
                        self.assertTrue(stat.S_ISFIFO(unsafe.lstat().st_mode))
                    else:
                        self.assertEqual(unsafe.readlink(), Path(receipt.name if kind == 'alias' else 'missing'))
                finally:
                    receipt.parent.chmod(0o755)
                    unsafe.unlink()

    def test_refuses_collection_rewrite_or_missing_reducer_receipt(self):
        self.narrow_pieces()
        order, _ = self.stage_stubs()
        reduce = release._a2_helpers.reduce

        def change_handoff(args):
            self.assertEqual(reduce(args), 0)
            if missing:
                (args.out / 'reduce-status.json').unlink()
            else:
                collection = args.out / 'collection.json'
                collection.write_bytes(collection.read_bytes() + b'\n')
            return 0

        cases = ((False, 'collection.json: SHA-256 differs from reduce-status.json'),
                 (True, 'reduce-status.json: expected a regular file'))
        for missing, error in cases:
            with (self.subTest(missing=missing),
                  patch.object(release._a2_helpers, 'reduce', side_effect=change_handoff)):
                order.clear()
                result, _ = self.pipeline(code=2)
                self.assertEqual(order, ['reduce'])
                self.assertIn(error, result['error'])
                self.assertEqual(result['stages']['reduce']['status'], 'fail')
                self.assertEqual(result['stages']['publish']['status'], 'not_run')

    def run_stubbed_pipeline(self, *flags, code=0, **stubs):
        self.narrow_pieces()
        order, _ = self.stage_stubs(**stubs)
        result, _ = self.pipeline(*flags, code=code)
        return result, order

    def test_refuses_verify_failure_before_install(self):
        result, order = self.run_stubbed_pipeline(code=2, verify_error='record differs from verified bytes')
        self.assertEqual(order, ['reduce', 'publish', 'verify'])
        self.assertIn('record differs', result['error'])
        self.assert_stage_statuses(result, publish='fail', install='not_run')

    def test_refuses_installed_record_that_differs_from_verified_publication(self):
        def rewrite_record(installed):
            record = installed / 'record.json'
            record.write_bytes(record.read_bytes() + b'\n')

        result, order = self.run_stubbed_pipeline(code=2, after_verify_install=rewrite_record)
        self.assertEqual(order, ['reduce', 'publish', 'verify', 'install', 'verify_install'])
        self.assertIn('Installed record.json differs from the verified publication digest', result['error'])
        self.assert_stage_statuses(result, install='fail', opensta='not_run')

    def test_refuses_installed_liberty_changed_during_qualification(self):
        filename = liberty.library_name(self.contract, 'tt', 'max') + '.lib'

        def rewrite_liberty(installed):
            view = installed / filename
            view.write_bytes(view.read_bytes() + b'\n')

        result, order = self.run_stubbed_pipeline(code=2, during_opensta=rewrite_liberty)
        self.assertEqual(order, ['reduce', 'publish', 'verify', 'install', 'verify_install', 'opensta'])
        self.assertIn(f'Installed {filename} differs from the verified publication digest', result['error'])
        self.assert_stage_statuses(result, install='pass', opensta='fail')
        self.assertNotIn('qualification', result['stages']['opensta'])

    def test_requires_opensta_when_requested(self):
        result, order = self.run_stubbed_pipeline('--require-opensta', code=2, opensta=False)
        self.assertEqual(order, ['reduce', 'publish', 'verify', 'install', 'verify_install'])
        self.assertEqual(result['stages']['opensta']['status'], 'fail')
        self.assertIn('qualification is unavailable', result['error'])

    def test_reports_optional_opensta_unavailable(self):
        result, _ = self.run_stubbed_pipeline(opensta=False)
        self.assertEqual(result['stages']['opensta']['status'], 'unavailable')

    def test_skip_install_and_incompatible_opensta_requirement(self):
        self.narrow_pieces()
        order, _ = self.stage_stubs()
        result, _ = self.pipeline('--skip-install', '--require-opensta', code=2)
        self.assertIn('--require-opensta requires installation', result['error'])
        self.assertEqual(order, [])
        result, _ = self.pipeline('--skip-install')
        self.assertEqual(order, ['reduce', 'publish', 'verify'])
        self.assert_stage_statuses(result, install='skipped', opensta='skipped')

    def test_dry_run_rejects_missing_or_invalid_launch_order(self):
        listing = self.jobs / 'shards.txt'
        listing.unlink()
        result, _ = self.pipeline('--dry-run', '--allow-incomplete-dry-run', code=2)
        self.assertIn('shards.txt: expected a regular file', result['error'])
        listing.write_text('001 wrong 1 cases   fixture\n', encoding='ascii')
        result, _ = self.pipeline('--dry-run', '--allow-incomplete-dry-run', code=2)
        self.assertIn('shards.txt: unexpected shard', result['error'])
        self.assertFalse((self.out / 'pipeline-plan.json').exists())


class A2ReleaseSmoke(unittest.TestCase):
    def test_real_publish_verify_and_klayout_install_with_legacy_kit_copy(self):
        work = Path(self.enterContext(TemporaryDirectory(prefix='sram-a2-release-smoke-')))
        contract = resolve_member(NARROW)
        jobs, collected, tool = synthetic_collection(work, contract)
        freeze, collection = jobs / 'freeze.json', collected / 'collection.json'
        report = sweep.read_json(collection)
        del report['provenance']
        sweep.atomic_json(collection, report)
        lock = work / 'tool-lock'
        lock.write_bytes(b'synthetic tool lock')
        for path in collected.glob('*/qualifications/*/qualification-result.json'):
            data = sweep.read_json(path)
            sweep.atomic_json(path, dict(data, measurements=dict(contract_sha256=contract.sha256)))
            if path.parent.parent.parent.name == 'replay-tt':
                (path.parent / 'loaded.spice').write_bytes(b'fixture')
        original = work / 'original kit'
        check._release_kit(original)
        install.install_views(original)
        kit = copytree(original, work / 'kit copy')
        before = (contents(kit / LEGACY_LIBRARY), contents(kit / LEGACY_LOADER))
        verified_before = install.verify_views(kit)
        out = work / 'out'
        published = out / 'published'
        args = SimpleNamespace(jobs=jobs, freeze=freeze, out=out, master=NARROW, core=None, qualification=None)
        freeze_sha, collection_sha = (sweep.digest(path.read_bytes()) for path in (freeze, collection))
        with (patch.object(publish, 'ROOT', work), patch.object(publish, 'DEFAULT_LOCK', lock),
              patch.object(sweep, 'qualified_numbering', return_value={}),
              patch('checks.mixed.check.ngspice_version', return_value=tool['ngspice_version']),
              patch.object(samples, '_collect', return_value=report) as collect, redirect_stdout(StringIO())):
            record_sha = release._publish(args, collected, published, freeze_sha, collection_sha)
        self.assertEqual(collect.call_count, 2)
        self.assertEqual(list(work.rglob('sram-liberty-verify-*')), [])
        self.assertEqual(record_sha, sweep.digest((published / 'record.json').read_bytes()))
        record = sweep.read_json(published / 'record.json')
        self.assertEqual((record['freeze_sha256'], record['collection_sha256']), (freeze_sha, collection_sha))
        self.assertTrue(any(row['earliest'].get('phase') == 'neighbor' for row in record['bounds']['propagation']))
        self.assertEqual(len(list(published.glob('*.lib'))), 6)
        self.assertTrue(release._install(kit, NARROW, published))
        release._verify_installed_release(kit / contract.data['library'] / 'liberty', contract, record_sha)
        selected, paths = install.verify_member_views(kit, NARROW)
        self.assertEqual(selected, contract)
        self.assertEqual({path.suffix for path in paths}, {'.gds', '.lef', '.cdl', '.v'})
        self.assertEqual(contents(kit / contract.data['library'] / 'liberty'), contents(published))
        self.assertTrue((kit / 'libs.tech/openroad' / f'{NARROW.lower()}.tcl').is_file())
        self.assertEqual(install.verify_views(kit), verified_before)
        self.assertEqual((contents(kit / LEGACY_LIBRARY), contents(kit / LEGACY_LOADER)), before)
