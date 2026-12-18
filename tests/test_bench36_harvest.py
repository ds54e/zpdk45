# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Producer-shaped harvest fixtures and fail-closed controls."""
import ast
import gzip
from hashlib import sha256
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.harvest_replay import body_digest
from generators.mixed import bench36_harvest as harvest
from generators.zprobe import ms_check
from tests.test_zprobe_lut_size import isolated
from tests.test_zprobe_ms_check import sample
from tools.strict_io import canonical_json, parse_strict_json

CORNERS = ('tt', 'ss', 'ff', 'sf', 'fs', 'ff_125c')
DIAGONAL = dict(control_id='broken_mask_diagonal_invariance', expected='FAIL', observed='FAIL', passed=True)


class HarvestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def shard(self, variant='b01', corner='tt', *, name=None, drop=(), **changes):
        body = dict(schema_version=1, domain='mixed_signal', summary='Measured shard', variant_tag=variant,
                    verdict='PASS', metrics=dict(waveform_bytes_retained=0, fallback_solves=2),
                    limit_ids=[], levers=['Inspect shard.'], indistinguishable_candidates=[], next_best_probe=None,
                    consumer_gate='fixture', negative_controls=[])
        if variant.startswith('w'):
            libraries = {passive: sha256(f'{variant}:{corner}:{passive}'.encode()).hexdigest()
                         for passive in ('typ', 'low', 'high')}
            body.update(case_id=f'r30v4-sar-write-{variant}-{corner}', mos_corner=corner, receipts_count=72,
                        effective_lib_sha256_by_passive=libraries,
                        receipts_archive=f'{variant}-{corner}.receipts.json.gz', receipts_archive_sha256='b'*64,
                        points=[dict(passive=passive, effective_lib_sha256=digest,
                                     nom_disturbance_v=(int(variant[1:]) + i - 11)/1000)
                                for i, (passive, digest) in enumerate(tuple(libraries.items()) * 4)])
        else:
            body.update(case_id=f'r30v2-bench36-ms8m-{variant}-{corner}', corner=corner,
                        generation='r30v2', archive_sha='a'*40, negative_controls=[DIAGONAL])
            body['metrics']['max_shapley_residual_v'] = 1e-14
        body.update(changes)
        for key in drop:
            del body[key]
        path = self.root / (name or f'{variant}-{corner}.json')
        raw = canonical_json(dict(body, sha256=body_digest(body)))
        path.write_bytes(gzip.compress(raw) if path.suffix == '.gz' else raw)
        return path

    def card(self, *, generation='r30v2', **options):
        kind = 'sar_write_12c' if generation == 'r30v4' else 'bench36'
        return harvest.build_calibration_card(self.root, kind=kind, expected_generation=generation, **options)

    def assert_rejected(self, reason, generation='r30v2', *, require_complete=False, **options):
        self.assertRaisesRegex(ValueError, reason, harvest.load_shard_receipts, self.root,
                               expected_generation=generation, **options)
        result = self.card(generation=generation, require_complete=require_complete, **options)
        self.assertEqual((result['verdict'], result['source_shard_sha256']), ('FAIL', {}))
        self.assertRegex(result['summary'], reason)

    def test_tampered_shard_sha256_rejected_before_identity(self):
        path = self.shard()
        raw = path.read_bytes()
        for original, altered, reason in ((b'"b01"', b'"b02"', 'sha256'),
                                           (b'1e-14', b'1.00000000000000001e-14', 'rounded before digest')):
            path.write_bytes(raw.replace(original, altered, 1))
            self.assert_rejected(reason)

    def test_invalid_identity_and_receipt_schema(self):
        for changes, reason in ((dict(generation='r30'), 'generation'), (dict(domain='digital'), 'domain'),
                                (dict(drop=('archive_sha',)), 'archive_sha'), (dict(variant_tag=''), 'variant_tag'),
                                (dict(drop=('corner',)), 'corner'), (dict(drop=('summary',)), 'invalid receipt schema'),
                                (dict(case_id='r30v2-bench36-ms8m-b02-tt'), 'case_id')):
            with self.subTest(changes=changes):
                self.shard(**changes)
                self.assert_rejected(reason)

    def test_bench_matrix_completeness_and_measurements(self):
        for i, corner in product(range(1, 37), CORNERS):
            last = self.shard(f'b{i:02d}', corner)
        full = self.card()
        self.assertEqual((full['verdict'], full['metrics']['shards_verified']), ('PASS', 216))
        last.unlink()
        self.assertEqual(self.card()['verdict'], 'FAIL')
        partial = self.card(require_complete=False)
        self.assertEqual((partial['verdict'], partial['metrics']['shards_verified']), ('INCONCLUSIVE', 215))
        self.assertEqual(partial['next_best_probe']['probe_id'], 'harvest_b36_ff_125c')
        for metric, reason in (('max_shapley_residual_v', 'Shapley residual'), ('fallback_solves', 'fallback_solves')):
            metrics = dict(waveform_bytes_retained=0, fallback_solves=2, max_shapley_residual_v=1e-14)
            del metrics[metric]
            self.shard('b36', 'ff_125c', metrics=metrics)
            result = self.card()
            self.assertEqual(result['verdict'], 'FAIL')
            self.assertIn(reason, result['summary'])
            self.assertFalse({'fallback_solves_total', 'max_shapley_residual_v'} & result['metrics'].keys())
        self.shard('b36', 'ff_125c', metrics=dict(waveform_bytes_retained=0, fallback_solves=2,
                                                max_shapley_residual_v=0, shapley_residual_v=5.0))
        result = self.card()
        self.assertEqual((result['verdict'], result['metrics']['max_shapley_residual_v']), ('PASS', 5.0))
        self.shard('b37', 'ff_125c')
        extra = self.card()
        self.assertEqual(extra['verdict'], 'FAIL')
        self.assertIn('outside the bench36 matrix', extra['summary'])

    def test_retained_waveforms_and_numeric_types(self):
        for retained in (1, 0.0):
            self.shard(metrics=dict(waveform_bytes_retained=retained))
            self.assert_rejected('waveform_bytes_retained')
        self.shard(metrics=dict(waveform_bytes_retained=0, fallback_solves=2.0))
        self.assertIn('fallback_solves', self.card()['summary'])

    def test_file_boundaries_and_path_privacy(self):
        path = self.shard()
        (self.root / 'link.json').symlink_to(path)
        self.assert_rejected('symbolic link')
        (self.root / 'link.json').unlink()
        unsafe = self.root / '..' / self.root.name / path.name
        self.assertRaisesRegex(ValueError, 'root0:', harvest.load_shard_receipts, unsafe, expected_generation='r30v2')
        with patch.object(harvest.os, 'geteuid', return_value=path.stat().st_uid + 1):
            self.assert_rejected('caller-owned')
        for name, raw in (('large.json', b' ' * 1025), ('large.json.gz', gzip.compress(b' ' * 1025))):
            oversized = self.root / name
            oversized.write_bytes(raw)
            with patch.object(harvest, 'MAX_BYTES', 1024):
                self.assert_rejected('size limit')
            oversized.unlink()
        path.write_bytes(b'{"x":0,"x":1}')
        result = self.card()
        with TemporaryDirectory() as directory:
            (Path(directory) / path.name).write_bytes(path.read_bytes())
            self.assertEqual(result, harvest.build_calibration_card(directory, kind='bench36', expected_generation='r30v2'))
        self.assertTrue(result['summary'].endswith(f'root0/{path.name}: invalid JSON'))

    def test_archive_sha_and_duplicate_keys(self):
        self.assertRaisesRegex(ValueError, 'archive_sha', harvest.load_shard_receipts, self.shard(),
                               expected_generation='r30v2', expected_archive_sha='b'*40)
        self.shard('b02', archive_sha='b'*40)
        self.assert_rejected('archive_sha')
        (self.root / 'b02-tt.json').unlink()
        self.shard(name='copy.json')
        self.assertEqual(self.card()['metrics']['shards_verified'], 1)
        self.shard(name='copy.json', summary='Conflicting shard')
        self.assert_rejected('conflicting digests')

    def test_receipts_suffix_does_not_hide_shards(self):
        path = self.shard(name='b01.receipts.json.gz')
        for root in (path, self.root):
            self.assertEqual(list(harvest.load_shard_receipts(root, expected_generation='r30v2')), [('b01', 'tt')])

    def test_sar_producer_matrix_and_companion_bundle(self):
        for i, corner in product(range(1, 28), CORNERS[:5]):
            self.shard(f'w{i:02d}', corner)
        duplicate = self.shard('w01', name='copy.json.gz')
        bundle = dict(receipts_count=72, receipts={str(i): {} for i in range(72)})
        path = self.root / 'w01-tt.receipts.json.gz'
        path.write_bytes(gzip.compress(canonical_json(bundle)))
        self.assertRaisesRegex(ValueError, 'sha256', harvest.load_shard_receipts, path, expected_generation='r30v4')
        shards = harvest.load_shard_receipts(self.root, expected_generation='r30v4')
        self.assertEqual(len({canonical_json(shard['effective_lib_sha256_by_passive']) for shard in shards.values()}), 135)
        card = self.card(generation='r30v4')
        self.assertEqual((card['verdict'], card['archive_sha']), ('PASS', None))
        self.assertEqual(self.card(generation='r30v4', expected_archive_sha='a'*40)['verdict'], 'FAIL')
        self.assertEqual(card['metrics'], dict(shards_verified=135, shards_expected=135, corners_covered=5,
                         variants_covered=27, pass_count=135, fail_count=0, disturbance_v=dict(lower=-.01, upper=.027),
                         fallback_solves_total=270, waveform_bytes_retained=0))
        self.assertEqual(card['sha256'], body_digest({k: v for k, v in card.items() if k != 'sha256'}))
        duplicate.unlink()
        self.shard('w01', drop=('receipts_archive',))
        self.assert_rejected('invalid receipts_archive$', generation='r30v4', require_complete=True)
        self.shard('w01')
        points = shards['w27', 'fs']['points']
        del points[0]['nom_disturbance_v']
        self.shard('w27', 'fs', points=points)
        self.assertIn('missing or invalid SAR disturbance', self.card(generation='r30v4')['summary'])
        self.shard('w28', 'tt')
        self.assertIn('outside the sar_write_12c matrix', self.card(generation='r30v4')['summary'])

    def test_sar_archive_pin_and_unattributed_mixing(self):
        self.shard('w01')
        self.assert_rejected('archive_sha', generation='r30v4', expected_archive_sha='a'*40)
        self.shard('w02', archive_sha='a'*40)
        self.assert_rejected('archive_sha', generation='r30v4')
        self.shard('w01', generation='r30v4', archive_sha='a'*40)
        self.shard('w02')
        self.assert_rejected('archive_sha', generation='r30v4')
        self.shard('w02', archive_sha='a'*40)
        card = self.card(generation='r30v4', expected_archive_sha='a'*40, require_complete=False)
        self.assertEqual((card['verdict'], card['archive_sha']), ('INCONCLUSIVE', 'a'*40))
        self.shard('w02', archive_sha='b'*40)
        self.assert_rejected('archive_sha', generation='r30v4')

    def test_sar_provenance_fields_and_case_id(self):
        library_field = 'effective_lib_sha256_by_passive'
        for changes, reason in ((dict(generation='r30v3'), 'generation'), (dict(generation=None), 'generation'),
                                (dict(case_id='r30v3-sar-write-w02-tt'), 'case_id'),
                                (dict(case_id='r30v4-sar-write-w01-tt'), 'case_id'),
                                ({library_field: dict(typ='a'*64, low='b'*64, other='c'*64)}, library_field),
                                ({library_field: dict(typ='a'*64, low='b'*64, high='z'*64)}, library_field),
                                ({library_field: dict(typ='a'*64, low='b'*64, high='C'*64)}, library_field),
                                (dict(points=[dict(passive='typ', effective_lib_sha256='c'*64)]), 'SAR point passive'),
                                (dict(drop=('receipts_archive_sha256',)), 'receipts_archive_sha256'),
                                (dict(receipts_archive_sha256='z'*64), 'receipts_archive_sha256')):
            self.shard('w02', **changes)
            self.assert_rejected(reason, generation='r30v4')
        for name in ('', 'dir/name.receipts.json.gz', r'dir\name.receipts.json.gz', 'a..b.receipts.json.gz', 'name.gz'):
            self.shard('w02', receipts_archive=name)
            self.assert_rejected('invalid receipts_archive$', generation='r30v4')

    def test_calibration_round_trip_uses_shard_evidence(self):
        for index, corner in enumerate(CORNERS):
            rows = [dict(fault_id=f'f{i:02d}', corner=corner, samples=[
                dict(sample(corner, (i + index + seed/64, 0, 0)), seed=seed) for seed in range(36)])
                for i in range(1, 21)]
            path = self.shard(corner=corner, rows=rows, base_scales={'package_r_ohm': 1})
        payload = harvest.build_calibration_payload(self.root, variant_tag='b01')
        profiles, controls = ms_check.load_calibration(canonical_json(payload))
        self.assertEqual(profiles['ff_125c']['f01']['disturbance_v'], dict(lower=6/1024, upper=(6+35/64)/1024))
        self.assertEqual(controls, [DIAGONAL])
        record = parse_strict_json(path.read_bytes(), path.name)
        self.assertEqual(payload['rows'][-20:], record['rows'])
        self.assertEqual(payload['source_shard_sha256']['ff_125c'], record['sha256'])
        self.shard(corner='ff_125c', rows=rows, negative_controls=[])
        self.assertRaisesRegex(ValueError, 'broken_mask_diagonal_invariance', harvest.build_calibration_payload,
                               self.root, variant_tag='b01')
        for seed in (False, 1, 36):
            rows[0]['samples'][0]['seed'] = seed
            self.shard(corner='ff_125c', rows=rows, base_scales={'package_r_ohm': 1})
            self.assertRaisesRegex(ValueError, 'seeds', harvest.build_calibration_payload, self.root, variant_tag='b01')

    def test_calibration_rejects_truncated_seeds(self):
        for corner in CORNERS:
            rows = [dict(fault_id=f'f{i:02d}', corner=corner, samples=[dict(sample(corner, (1, 0, 0)), seed=0)])
                    for i in range(1, 21)]
            self.shard(corner=corner, rows=rows, base_scales={'package_r_ohm': 1})
        self.assertRaisesRegex(ValueError, 'seeds', harvest.build_calibration_payload, self.root, variant_tag='b01')

    def test_empty_and_failed_shards_do_not_pass(self):
        self.assertEqual(self.card(require_complete=False)['verdict'], 'FAIL')
        self.shard()
        self.shard('b02', verdict='FAIL', metrics=dict(waveform_bytes_retained=0, fallback_solves=9,
                                                      max_shapley_residual_v=0.1))
        card = self.card(require_complete=False)
        self.assertEqual((card['verdict'], card['metrics']['fail_count']), ('FAIL', 1))
        self.assertEqual(card['metrics']['fallback_solves_total'], 11)
        self.assertEqual(card['metrics']['max_shapley_residual_v'], 0.1)
        self.shard('b02', verdict='FAIL', metrics=dict(waveform_bytes_retained=0, max_shapley_residual_v=0.1))
        card = self.card(require_complete=False)
        self.assertEqual((card['verdict'], card['metrics']['fail_count']), ('FAIL', 1))
        self.assertEqual(card['metrics']['max_shapley_residual_v'], 0.1)
        self.assertNotIn('fallback_solves_total', card['metrics'])

    def test_no_checks_imports_and_python39_syntax(self):
        ast.parse(Path(__file__).read_text(), feature_version=(3, 9))
        tree = ast.parse(Path(harvest.__file__).read_text(), feature_version=(3, 9))
        modules = [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        modules += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
        self.assertFalse(any(name.split('.')[0] == 'checks' for name in modules))
        verdict = isolated("from generators.mixed.bench36_harvest import build_calibration_card\n"
                           "card = build_calibration_card(data, kind='bench36', expected_generation='r30v2',"
                           " require_complete=False)\nprint(json.dumps(card['verdict']))", str(self.shard()))
        self.assertEqual(verdict, 'INCONCLUSIVE')
