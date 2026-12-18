# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Harvest replay: deduplication, the fail-closed controls, bounded reading and refused paths."""
import gzip
from hashlib import sha256
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks import run_all
from checks.digital import harvest_replay as replay
from checks.probes import hvt_lvf_gate as gate, sta_audit
from tests.test_sta_audit_lvf_si import CONSTRAINT_LVF, LVF, ROWS


def receipt(case_id, retained=0, **extra):
    record = dict(schema_version=1, case_id=case_id, domain='digital', verdict='PASS', summary='fixture', limit_ids=[],
                  metrics=dict(waveform_bytes_retained=retained), levers=[], consumer_gate='fixture',
                  indistinguishable_candidates=[], next_best_probe=None, negative_controls=[]) | extra
    return dict(record, sha256=replay.body_digest(record))


class HarvestReplayTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dirs = [self.root / 'w1', self.root / 'w2']
        list(map(Path.mkdir, self.dirs, (0o700, 0o700)))  # so only the overlap check refuses an output inside

    def put(self, source, name, record):
        (self.dirs[source] / name).write_bytes([bytes, gzip.compress]['gz' in name](replay.canonical_json(record)))

    def run_replay(self, *dirs, out='out/summary.json'):
        argv = [word for folder in dirs or self.dirs for word in ('--receipts-dir', str(folder))]
        code, path = replay.main(argv + ['--out', f'{self.root}/{out}']), self.root / out
        return code, None if code == 2 else replay.validate_receipt(replay.parse_strict_json(path.read_bytes(), 'out'))

    def assert_fails(self, *controls, **metrics):
        code, summary = self.run_replay()
        self.assertEqual((code, summary['verdict']), (1, 'FAIL'))
        self.assertEqual([c['control_id'] for c in summary['negative_controls'] if not c['passed']], list(controls))
        self.assertEqual({name: summary['metrics'][name] for name in metrics}, metrics)

    def test_copies_count_once_and_a_wide_output_parent_is_refused(self):
        self.put(0, 'a.json.gz', receipt('a', simulator='ngspice-44.2'))
        self.put(1, 'a.json.gz', receipt('a', simulator='ngspice-44.2'))
        self.put(1, 'b.json', receipt('b'))
        for mask in (0o022, 0o002):
            self.addCleanup(os.umask, os.umask(mask))
            code, summary = self.run_replay(out=f'out{mask}/summary.json')
            self.assertEqual((code, summary['verdict']), (0, 'PASS'))
            names = ('total_receipts', 'unique_case_ids', 'duplicate_copy_count', 'simulator_declared_count')
            self.assertEqual([summary['metrics'][name] for name in names], [2, 2, 1, 1])
            made = (self.root / f'out{mask}', self.root / f'out{mask}/summary.json')
            self.assertEqual([path.stat().st_mode & 0o777 for path in made], [0o700, 0o600])
            for mode in (0o755, 0o775):
                made[0].chmod(mode)
                self.assertEqual((self.run_replay(out=f'out{mask}/new')[0], os.listdir(made[0])), (2, ['summary.json']))
        self.assertEqual(summary.pop('sha256'), replay.body_digest(summary))
        self.assertNotIn('checks/digital/harvest_replay.py', run_all.unregistered())

    def test_no_evidence_failed_waveform_and_conflicting_receipts_fail(self):
        self.assert_fails('nonzero_evidence', 'nonzero_pass_evidence', total_receipts=0)
        self.put(1, 'b.json', receipt('b', verdict='FAIL', levers=['rerun']))
        self.assert_fails('nonzero_pass_evidence', fail_count=1)
        self.put(0, 'a.json.gz', receipt('a', retained=4096))
        self.assert_fails('zero_waveforms', waveform_violation_count=1, waveform_bytes_retained=0)
        self.put(0, 'b.json', receipt('b', note='other run'))
        self.assert_fails('zero_waveforms', 'zero_conflicting_duplicates', conflicting_case_count=1, unique_case_ids=2)

    def test_a_receipt_from_another_domain_is_not_digital_evidence(self):
        self.put(0, 'a.json', receipt('a', domain='analog', simulator='ngspice-44.2'))
        self.assert_fails('nonzero_evidence', 'nonzero_pass_evidence', 'every_input_accepted', total_receipts=0, pass_count=0, invalid_count=1)
        self.put(1, 'b.json', receipt('b'))
        self.assert_fails('every_input_accepted', total_receipts=1, pass_count=1, invalid_count=1)

    def test_any_edited_digit_fails(self):
        raw = replay.canonical_json(receipt('a', metrics=dict(delay_ps=1.0000000000000002, waveform_bytes_retained=0)))
        for edit in (b'1.5', b'1.0000000000000003'):  # a new value; then one that parses to the same binary float
            (self.dirs[0] / 'a.json').write_bytes(raw.replace(b'1.0000000000000002', edit))
            self.assert_fails('body_sha256_integrity', tampered_count=1)
        (self.dirs[0] / '0.json').write_bytes(raw)  # a genuine copy, read first, hides nothing
        self.assert_fails('body_sha256_integrity', 'zero_conflicting_duplicates', tampered_count=1)

    def test_an_unsigned_receipt_fails(self):
        body = receipt('a')
        digest = body.pop('sha256')
        for extra in ({}, dict(sha256=digest.upper()), dict(sha256=digest[1:]), dict(sha256=None)):
            self.put(0, 'a.json', body | extra)
            self.assert_fails('every_input_signed', unsigned_count=1, tampered_count=0, pass_count=1)
        raw = replay.canonical_json(body | dict(note=1.5)).replace(b'1.5', b'1.0000000000000003')
        (self.dirs[0] / 'a.json').write_bytes(raw)  # without a digest an inexact number is still refused
        self.assert_fails('body_sha256_integrity', 'every_input_signed', unsigned_count=1, tampered_count=1)

    def test_a_batch_without_a_pass_fails(self):
        probe = dict(probe_id='p', measurement='m', discriminates=['x'])
        for verdict in ('INCONCLUSIVE', 'UNSUPPORTED'):
            self.put(0, f'{verdict}.json', receipt(verdict, verdict=verdict, levers=['rerun'], next_best_probe=probe,
                                                   indistinguishable_candidates=['x']))
        self.assert_fails('nonzero_pass_evidence', total_receipts=2, pass_count=0, unsigned_count=0)

    def test_release_55_quarantines_hvt_variation_receipts(self):
        for case, extra in (('inv-lvf', dict(vt_family='hvt')), ('inv-lvf', dict(vt_flavor='HVT')), ('inv-lvf', dict(vt_family=['hvt'])),
                            ('inv', dict(vt_family='svt', vt_flavor='hvt', mc_formula_id='F1')),
                            ('r28-lvf:hvt:inv', {}), ('inv', dict(cell='INV_X1_HVT', consumer_gate='ocv')),
                            ('inv', dict(vt_family='hvt', metrics=dict(sigma_ps=1, waveform_bytes_retained=0)))):
            self.put(0, 'a.json', receipt(case, corner='tt', **extra))
            self.assert_fails('zero_quarantined_hvt_lvf', hvt_lvf_count=1, hvt_lvf_quarantined_count=1)
        self.put(0, 'a.json', receipt('inv-delay', vt_family='hvt'))  # high threshold, but no variation data
        self.put(1, 'b.json', receipt('inv-lvf', vt_family='svt', cell='INV_X1'))
        self.assertEqual(self.run_replay()[0], 0)

    def test_timing_rows_and_tables_alone_are_variation_data(self):
        rows = dict(rows=ROWS['rows'], negative_controls=ROWS['negative_controls'])
        for extra in (rows, dict(lvf_tables=LVF['lvf_tables']), dict(negative_controls=ROWS['negative_controls']),
                      dict(lvf_constraint_tables=CONSTRAINT_LVF['lvf_constraint_tables'])):
            self.put(0, 'a.json', receipt('inv-x1', vt_family='hvt', corner='ss', **extra))
            self.assert_fails('zero_quarantined_hvt_lvf', hvt_lvf_count=1, hvt_lvf_quarantined_count=1)
        self.put(0, 'a.json', receipt('inv-x1', vt_family='hvt', corner='ss', **rows))
        self.assertEqual(sta_audit.evaluate_table(self.dirs[0] / 'a.json', 'lvf')[0], 'PASS')  # STA accepts these rows
        self.put(0, 'a.json', receipt('inv-x1', rows=[ROWS['rows'][0] | dict(cell='INV_X1_HVT')]))
        self.assert_fails('zero_quarantined_hvt_lvf', hvt_lvf_count=1)
        for index, formula in enumerate(('F1', 'F2')):  # no HVT receipt at all
            self.put(index, 'a.json', receipt(f'{index}-lvf', vt_family='svt', mc_formula_id=formula))
        self.assert_fails('zero_quarantined_hvt_lvf', hvt_lvf_count=0, hvt_lvf_quarantined_count=1)

    def test_consumer_gate_identifies_hvt_in_both_releases(self):
        self.put(0, 'a.json', receipt('run-1', consumer_gate='B1-B3 HVT LVF dual-formula gate', corner='ss',
                                     mc_formula_id='F1', metrics=dict(sigma_ps=1, waveform_bytes_retained=0)))
        for allow in (False, True):
            with self.subTest(allow):
                summary = replay.replay([str(self.dirs[0])], allow_hvt_lvf=allow)
                metrics = summary['metrics']
                self.assertEqual((summary['verdict'], metrics['hvt_lvf_count'], metrics['hvt_lvf_quarantined_count']),
                                 ('FAIL', 1, 1))

    def test_an_allowed_hvt_batch_needs_the_tt_corner_and_one_formula(self):
        def outcome(*batch):
            for index, fields in enumerate(batch):
                self.put(0, f'{index}.json', receipt(**dict(case_id=f'{index}-lvf') | fields))
            summary = replay.replay([str(self.dirs[0])], allow_hvt_lvf=True)
            return (summary['verdict'], summary['metrics']['hvt_lvf_quarantined_count'],
                    [c['control_id'] for c in summary['negative_controls'] if not c['passed']])

        declared = dict(vt_family='hvt', corner='tt', mc_formula_id='F1',
                        b1b3_gate_verdict='PASS', sensitivity_vt_family='hvt')
        card = sha256(gate.TT_MODEL_CARD.read_bytes()).hexdigest()
        sensitivity = dict(vt_family='hvt', corner='tt', model_card_sha256=card)
        good = dict(declared, stages=dict.fromkeys(('b1', 'b2', 'b3', 'provenance'), 'PASS'),
                    identity=dict(expanded_model_sha256=card,
                                  sensitivity_json_sha256=sha256(replay.canonical_json(sensitivity)).hexdigest()),
                    sensitivity_record=sensitivity, metrics=dict(waveform_bytes_retained=0, arrival_delta_ps=1),
                    negative_controls=[dict(control_id='all_zero_sigma_table', expected='FAIL', observed='FAIL', passed=True)])
        refused = ('FAIL', 1, ['zero_quarantined_hvt_lvf'])
        svt, one = dict(vt_family='svt', corner='tt'), dict(vt_family='svt', corner='tt', mc_formula_id='F1')
        for other in (good | dict(pvt_corner='tt_1p00V_27C'), one, dict(case_id='inv-delay')):
            self.assertEqual(outcome(good, other), ('PASS', 0, []), other)
        for pair in ((one, one | dict(mc_formula_id='F2')), (good, svt),
                     (good, declared),
                     (good, one | dict(rows=[dict(mc_formula_id='F2')])),
                     (good, good | dict(rows=[dict(corner='ss')])), (good, dict(vt_family='hvt', rows=[good]))):
            self.assertEqual(outcome(*pair), refused, pair)
        # A blank formula fails the receipt and also conflicts with F1 in the batch.
        self.assertEqual(outcome(good, good | dict(mc_formula_id=' ')), ('FAIL', 2, refused[2]))
        for other in (good | dict(mc_formula_id='F2'), dict(mc_formula_id='F2'),
                      dict(vt_flavor='hvt', corner='tt'), good | dict(corner='ss'),
                      good | dict(pvt_corner='ss_0p90V_125C'), dict(vt_flavor='hvt', mc_formula_id='F1')):
            self.assertEqual(outcome(good, other), refused, other)

    def test_hostile_or_foreign_inputs_fail_and_reading_is_bounded(self):
        self.put(0, 'good.json', receipt('good'))
        self.put(0, 'other.json', receipt('other', simulator='ngspice-43'))
        for name, data in (('cut.json.gz', gzip.compress(replay.canonical_json(receipt('cut')))[:-9]),
                           ('big.json.gz', gzip.compress(b' ' * 4096)), ('nan.json', b'{"case_id": NaN}'),
                           ('edge.json.gz', gzip.compress(replay.canonical_json(receipt('good')).ljust(2048)))):
            (self.dirs[0] / name).write_bytes(data)
        (self.dirs[0] / 'link.json').symlink_to(self.dirs[0] / 'good.json')
        (self.dirs[1] / 'linked').symlink_to(self.dirs[0])
        os.mkfifo(self.dirs[1] / 'pipe.json')
        taken, real = [], gzip._GzipReader.read  # how far into each file the decompressor got
        spy = lambda reader, size=-1: (real(reader, size), taken.append(reader.tell()))[0]
        with patch.object(replay, 'MAX_BYTES', 2048), patch.object(gzip._GzipReader, 'read', spy):
            self.assert_fails('every_input_accepted', invalid_count=7, total_receipts=2, duplicate_copy_count=1)
        self.assertEqual(max(taken), 2049)

    def test_unsafe_roots_and_outputs_are_refused(self):
        self.put(0, 'a.json', receipt('a'))
        (self.root / 'alias').symlink_to(self.dirs[0])
        for bad in (self.root / 'alias', self.root / 'w2/../w1', self.root / 'absent', self.dirs[0] / 'a.json'):
            code, summary = self.run_replay(self.dirs[0], bad)
            self.assertEqual((code, summary['metrics']['invalid_count']), (1, 1), bad)
        (self.root / 'out/link.json').symlink_to(self.root / 'target')
        (self.root / 'own').write_bytes(b'original')
        for out, source in (('out/link.json', 'w1'), ('w1/summary.json', 'w1'), ('w2/../out/new.json', 'w1'),
                            ('alias/new.json', 'w1'), ('gone/s.json', 'gone'), ('gone', 'gone'), ('gone', 'gone/in'),
                            ('own', 'own'), ('w1/new.json', 'alias')):
            self.assertEqual(self.run_replay(self.root / source, out=out)[0], 2, (out, source))
        self.assertEqual(((self.root / 'own').read_bytes(), list(self.root.glob('[tg]*'))), (b'original', []))
