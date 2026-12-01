# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Budget accounting, fit provenance, replay isolation and receipt checks."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.models.thkox import check
from models.fit.thkox import inputs, nominal, records, search


class SearchTests(unittest.TestCase):
    def test_derivatives_use_the_same_budget_as_trials(self):
        calls = []

        def objective(x):
            calls.append(tuple(x))
            return [v-0.3 for v in x]

        for budget in range(1, 7):
            calls.clear()
            result = search.optimize(search.STARTS[0], objective, budget=budget)
            self.assertEqual((len(calls), result['evaluations']), (budget, budget))
            self.assertEqual(result['status'], 'truncated')
            self.assertNotIn('loss', result)
        self.assertEqual(len(set(calls[:5])), 5)

    def test_only_completed_finite_starts_can_win(self):
        starts = [dict(status='truncated', loss=0), dict(status='failed', loss=0),
                  dict(status='completed', loss=math.inf), dict(status='completed', loss=math.nan)]
        self.assertIsNone(search.select(starts))
        starts.extend(dict(status='completed', loss=x) for x in (0.5, 0.1, 0.1))
        self.assertEqual(search.select(starts), 5)
        bad = search.optimize(search.STARTS[0], lambda x: [math.nan] * 4)
        self.assertEqual((bad['status'], bad['evaluations']), ('failed', 1))

    def test_search_only_accepts_the_four_free_parameters(self):
        for p in ('n', 'p'):
            for parameter in ('toxe', 'epsrox', 'toxp', 'nsub'):
                vector = {k: 1 for k in nominal.FREE}
                vector[parameter] = 1
                with self.assertRaisesRegex(ValueError, 'exactly the four free parameters'):
                    nominal._nominal_deck(p, vector)


class RecordTests(unittest.TestCase):
    def files(self, p):
        directory = inputs.ROOT / 'models/fit/log/thkox' / p
        return [records.decode((directory / name).read_bytes()) for name in ('inputs.yaml', 'fit.yaml', 'replay.yaml')]

    def test_replay_method_lists_the_reviewed_paths(self):
        declaration = records.decode((inputs.ROOT / inputs.REPLAY_METHOD).read_bytes())
        self.assertEqual(sorted(declaration), [
            'models/fit/hvt/inputs.py',
            'models/fit/thkox/__main__.py',
            'models/fit/thkox/inputs.py',
            'models/fit/thkox/records.py',
        ])

    def test_both_input_sets_starts_selections_and_remeasured_rows(self):
        for p in ('n', 'p'):
            declaration, fit, replay = self.files(p)
            actual = inputs.inventory(p)
            self.assertEqual(declaration, records.manifest(p, declaration['files_sha256']))
            self.assertEqual(records.current_inputs(declaration['files_sha256']), actual)
            for record in (fit, replay):
                for path, digest in declaration['files_sha256'].items():
                    self.assertEqual(record['inputs_sha256'][path], digest, path)
                for path, digest in records.current_inputs(record['inputs_sha256']).items():
                    self.assertEqual(digest, hashlib.sha256((inputs.ROOT / path).read_bytes()).hexdigest(), path)
                self.assertEqual(record['polarity'], p)
                self.assertEqual(record['urls'], [])
            self.assertEqual(fit['search']['evaluation_limit'], 400)
            self.assertEqual(len(fit['starts']), 3)
            rows = nominal.target(p)
            length = nominal.row_key(rows[1])[2] / 1000
            for run, start in zip(fit['starts'], search.STARTS):
                self.assertEqual(run['start_vector'], search.parameters(start, fit['defaults'], length))
                self.assertTrue(0 < run['evaluations'] <= 400)
            index = fit['selected_start']
            self.assertEqual(index, search.select(fit['starts']))
            chosen = fit['starts'][index]
            self.assertEqual(fit['selected_vector'], search.parameters(chosen['coordinates'], fit['defaults'], length))
            self.assertEqual(fit['selected_vector'], replay['selected_vector'])
            self.assertEqual(index, replay['selected_start'])
            self.assertEqual(replay['rows'], fit['rows'])
            self.assertEqual([r['id'] for r in fit['rows']], [r['id'] for r in rows])
            self.assertEqual(fit['fixed_inputs'], nominal.fixed_inputs(p))
            self.assertEqual(fit['rows'][0]['epsrox'], fit['fixed_inputs']['epsrox'])
            for measured, target in zip(fit['rows'], rows):
                self.assertEqual(measured['residual'], measured['observed'] - target['value'])
                self.assertLessEqual(target['tolerance']['min'], measured['observed'])
                self.assertLessEqual(measured['observed'], target['tolerance']['max'])
                self.assertTrue(measured['passed'])
            self.assertEqual(chosen['residuals'], [r['normalized_residual'] for r in fit['rows'][1:]])
            self.assertEqual(chosen['loss'], sum(r*r for r in chosen['residuals']))
            self.assertTrue(replay['missing_crossing_rejected'])
            for key in set(nominal.FREE) - {'vth0'}:
                self.assertEqual(replay['shifted_vector'][key], fit['selected_vector'][key])
            failures = [r['id'] for r in replay['shifted_rows'] if not r['passed']]
            self.assertTrue(set(failures).intersection(row['id'] for row in rows[1:3]))

    def test_replay_refuses_foreign_or_changed_records(self):
        _, fit, _ = self.files('n')
        _, foreign, _ = self.files('p')
        with self.assertRaisesRegex(ValueError, 'foreign polarity'):
            records.compare_fit(fit, foreign, 'n')
        for key in ('starts', 'selected_start', 'selected_vector', 'rows', 'defaults', 'inputs_sha256', 'ngspice'):
            changed = deepcopy(fit)
            changed[key] = [] if key == 'starts' else None
            with self.assertRaisesRegex(ValueError, f'replay differs in .*{key}'):
                records.compare_fit(fit, changed, 'n')

    def test_manifest_lists_all_changed_and_missing_paths(self):
        declaration, _, _ = self.files('n')
        observed = inputs.inventory('n')
        del observed['models/fit/thkox/search.py']
        observed['env/tools.lock.json'] = '0' * 64
        with self.assertRaises(ValueError) as refusal:
            records.validate_manifest(declaration, 'n', observed)
        self.assertEqual(str(refusal.exception), 'nMOS: stale or foreign thick-oxide input inventory: '
                         'env/tools.lock.json, models/fit/thkox/search.py')


class RawReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def fixture(self, polarity):
        _, *rows = nominal.target(polarity)
        sign = 1 if polarity == 'n' else -1
        exact = 49 if polarity == 'n' else 54
        lower = exact + 2
        short_drive, long_drive = (290, 48) if polarity == 'n' else (-145, -24)
        expected = (sign * exact / 100, sign * (lower + 0.5) / 100, short_drive, long_drive)

        run = self.root / inputs.RUN_ROOT / polarity / 'replay-synthetic'
        point = run / 'point-9302'
        decoy = run / 'point-0001'
        point.mkdir(parents=True)
        decoy.mkdir()
        vector = dict(vth0=sign * 0.5, lvth0=0, u0=0.01, vsat=1e5)
        (point / 'bench.cir').write_text(nominal._nominal_deck(polarity, vector))
        (decoy / 'bench.cir').write_text(nominal._nominal_deck(polarity, dict(vector, vth0=sign * 0.7)))

        # At W=1000 nm, L=180/1800 nm and 100 nA per W/L.
        short_criterion = Decimal('5.555555555555555555555555556e-7')
        long_criterion = Decimal('5.555555555555555555555555556e-8')
        with (point / 'transfer.dat').open('w') as trace:
            for i in range(181):
                gate = sign * i / 100
                short = short_criterion * (Decimal('0.5') if i < exact else 1 if i == exact else 2)
                # Half and twice the criterion put the log crossing halfway between samples.
                long = long_criterion / 2 if i <= lower else long_criterion * 2
                print(gate, gate, sign / 10, sign * short, sign * long, file=trace)
        (point / 'drive.dat').write_text(f'1.8 {sign * 1.8} {sign * 1.8} '
                                         f'{short_drive / 1e6} {long_drive / 1e6}\n')
        observations = [dict(id=row['id'], unit=row['unit'], W_nm=row['condition']['W_nm'],
                             L_nm=row['condition']['L_nm'][0], observed=value, passed=True)
                        for row, value in zip(rows, expected)]
        records.document(run / 'replay.yaml', polarity=polarity,
                         selected_vector=vector, rows=observations)
        return run, point, rows

    def compare(self, polarity, run, rows):
        return check.compare_replay(polarity, run, check.read_receipt(polarity, run), rows)

    def test_signed_exact_and_off_grid_log_crossings(self):
        for polarity in ('n', 'p'):
            with self.subTest(polarity=polarity):
                run, point, rows = self.fixture(polarity)
                selected, differences, mismatches = self.compare(polarity, run, rows)
                self.assertEqual(selected, point)
                self.assertEqual(differences, {row['id']: 0.0 for row in rows})
                self.assertEqual(mismatches, {})

    def test_missing_repeated_or_incorrect_transfer_bias(self):
        run, point, rows = self.fixture('p')
        path = point / 'transfer.dat'
        original = path.read_text().splitlines()
        bad_scale = original[24].replace('-0.24 ', '-0.25 ', 1)
        for sample, diagnostic in (([], ': expected 181 samples, found 180'),
                                   ([original[23]], ' sample 25: VGS .*expected -0.24'),
                                   ([bad_scale], ' sample 25: scale .*expected -0.24')):
            with self.subTest(diagnostic=diagnostic):
                path.write_text('\n'.join(original[:24] + sample + original[25:]) + '\n')
                with self.assertRaisesRegex(ValueError, f'pMOS transfer.dat{diagnostic}'):
                    self.compare('p', run, rows)

    def test_five_finite_trace_columns_and_single_full_drive_bias(self):
        run, point, rows = self.fixture('n')
        path = point / 'drive.dat'
        for sample, diagnostic in (
                ('1.8 1.8 1.8 0.00029', ' sample 1: expected five columns'),
                ('nan 1.8 1.8 0.00029 0.000048', ' sample 1: nonfinite scale'),
                ('1.8 1.8 1.8 0.00029 inf', ' sample 1: nonfinite long ID'),
                ('1.8 1.8 1.7 0.00029 0.000048', ' sample 1: VDS .*expected 1.8'),
                ('1.8 1.8 1.8 0.00029 0.000048\n' * 2, ': expected 1 samples, found 2')):
            with self.subTest(diagnostic=diagnostic):
                path.write_text(sample.rstrip() + '\n')
                with self.assertRaisesRegex(ValueError, f'nMOS drive.dat{diagnostic}'):
                    self.compare('n', run, rows)

    def test_rejects_six_trace_columns(self):
        run, point, rows = self.fixture('n')
        path = point / 'drive.dat'
        path.write_text(path.read_text().rstrip() + ' 0\n')
        with self.assertRaisesRegex(ValueError, 'nMOS drive.dat sample 1: expected five columns, found 6'):
            self.compare('n', run, rows)

    def test_transfer_requires_one_rising_crossing_per_length(self):
        run, point, rows = self.fixture('n')
        path = point / 'transfer.dat'
        original = [line.split() for line in path.read_text().splitlines()]
        for current, start, diagnostic in (
                (original[49][3], 50, 'sample 51: repeated or falling criterion crossing'),
                (original[48][3], 49, 'no criterion crossing through sample 181'),
                ('-' + original[49][3], 49, 'sample 50: wrong drain-current sign')):
            with self.subTest(diagnostic=diagnostic):
                changed = deepcopy(original)
                for sample in changed[start:]:
                    sample[3] = current
                path.write_text(''.join(' '.join(sample) + '\n' for sample in changed))
                with self.assertRaisesRegex(ValueError, f'nMOS N-TO-05 transfer.dat:? {diagnostic}'):
                    self.compare('n', run, rows)

    def test_swapped_short_and_long_drive_currents(self):
        run, point, rows = self.fixture('p')
        path = point / 'drive.dat'
        scale, gate, drain, short, long = path.read_text().split()
        path.write_text(f'{scale} {gate} {drain} {long} {short}\n')
        _, differences, mismatches = self.compare('p', run, rows)
        self.assertEqual(set(differences), {'P-TO-05', 'P-TO-06'})
        self.assertEqual(set(mismatches), {'P-TO-07', 'P-TO-08'})
        self.assertIn('raw -24 µA/µm, receipt -145 µA/µm', mismatches['P-TO-07'])
        self.assertIn('raw -145 µA/µm, receipt -24 µA/µm', mismatches['P-TO-08'])

    def control_work(self):
        work = self.root / 'build/checks/models/thkox'
        sibling = work / 'n-trace-controls-older'
        sibling.mkdir(parents=True)
        sentinel = sibling / 'sentinel'
        sentinel.write_bytes(b'earlier replay\n')
        return work, sentinel

    def assert_retained_drive_edit(self, path, original):
        self.assertTrue(path.is_file(), 'expected the failed call to retain the edited drive trace')
        edited = path.read_text().split()
        self.assertEqual(edited[:3], original[:3])
        self.assertEqual(edited[4:], original[4:])
        self.assertNotEqual(edited[3], original[3])

    def test_repeated_isolated_edits_inside_passing_bands_are_cleaned_up(self):
        run, point, rows = self.fixture('n')
        work, sentinel = self.control_work()
        initial = set(work.iterdir())
        receipt = run / 'replay.yaml'
        original_files = {path: path.read_bytes() for path in (*point.iterdir(), receipt)}
        compare_replay = check.compare_replay

        def inspect_copy(polarity, copy, copied_receipt, conditions):
            self.assertEqual(copy.parent.parent, work)
            self.assertNotIn(copy.parent, initial)
            copied_point = copy / point.name
            for name in ('bench.cir', 'transfer.dat'):
                self.assertEqual((copied_point / name).read_bytes(), original_files[point / name])
            drive = original_files[point / 'drive.dat']
            if copy.name == 'drive':
                self.assertEqual((copy / 'replay.yaml').read_bytes(), original_files[receipt])
                original = drive.decode().split()
                edited = (copied_point / 'drive.dat').read_text().split()
                changed = [i for i, (old, new) in enumerate(zip(original, edited, strict=True)) if old != new]
                self.assertEqual(changed, [3])
                band = rows[2]['tolerance']
                self.assertTrue(band['min'] < float(edited[3]) * 1e6 < band['max'])
            else:
                self.assertEqual((copied_point / 'drive.dat').read_bytes(), drive)
                original = records.decode(original_files[receipt])
                edited = records.decode((copy / 'replay.yaml').read_bytes())
                threshold = edited['rows'][0]['observed']
                band = rows[0]['tolerance']
                self.assertTrue(band['min'] < threshold < band['max'])
                self.assertNotEqual(threshold, original['rows'][0]['observed'])
                edited['rows'][0]['observed'] = original['rows'][0]['observed']
                self.assertEqual(edited, original)
            return compare_replay(polarity, copy, copied_receipt, conditions)

        with patch.object(check, 'compare_replay', side_effect=inspect_copy):
            for call in (1, 2):
                with self.subTest(call=call):
                    counts = dict(detected_drive_edits=0, detected_threshold_edits=0)
                    diagnostics = {}
                    self.assertEqual(check.comparison_controls(work, 'n', run, point, rows, counts, diagnostics), [])
                    self.assertEqual(counts, dict(detected_drive_edits=1, detected_threshold_edits=1))
                    self.assertEqual(set(diagnostics), {'N-TO-05', 'N-TO-07'})
                    self.assertIn('nMOS N-TO-05 transfer.dat:', diagnostics['N-TO-05'])
                    self.assertIn('nMOS N-TO-07 drive.dat:', diagnostics['N-TO-07'])
                    self.assertEqual(set(work.iterdir()), initial)
                    self.assertEqual(sentinel.read_bytes(), b'earlier replay\n')
                    self.assertEqual({path: path.read_bytes() for path in original_files}, original_files)

    def test_escaped_threshold_edit_retains_control_copies(self):
        run, point, rows = self.fixture('n')
        work, sentinel = self.control_work()
        initial = set(work.iterdir())
        counts = dict(detected_drive_edits=0, detected_threshold_edits=0)
        diagnostics = {}
        compare_replay = check.compare_replay
        original_receipt = check.read_receipt('n', run)

        def miss_threshold_edit(polarity, copy, receipt, conditions):
            if copy.name == 'threshold':
                receipt = original_receipt
            return compare_replay(polarity, copy, receipt, conditions)

        with patch.object(check, 'compare_replay', side_effect=miss_threshold_edit):
            errors = check.comparison_controls(work, 'n', run, point, rows, counts, diagnostics)
        self.assertEqual(errors, ['nMOS N-TO-05: threshold control escaped the raw-to-receipt comparison'])
        self.assertEqual(counts, dict(detected_drive_edits=1, detected_threshold_edits=0))
        self.assertEqual(set(diagnostics), {'N-TO-07'})
        retained = set(work.iterdir()) - initial
        self.assertEqual(len(retained), 1)
        copies, = retained
        self.assertTrue((copies / 'drive' / point.name / 'drive.dat').is_file())
        self.assertNotEqual(check.read_receipt('n', copies / 'threshold'), original_receipt)
        self.assertEqual(sentinel.read_bytes(), b'earlier replay\n')

    def test_escaped_drive_edit_retains_control_copies(self):
        run, point, rows = self.fixture('n')
        work, sentinel = self.control_work()
        initial = set(work.iterdir())
        original_files = {path: path.read_bytes() for path in (*point.iterdir(), run / 'replay.yaml', sentinel)}
        original_receipt = check.read_receipt('n', run)
        counts = dict(detected_drive_edits=0, detected_threshold_edits=0)
        diagnostics = {}
        compare_replay = check.compare_replay

        def miss_drive_edit(polarity, copy, receipt, conditions):
            if copy.name == 'drive':
                return compare_replay(polarity, run, original_receipt, conditions)
            return compare_replay(polarity, copy, receipt, conditions)

        with patch.object(check, 'compare_replay', side_effect=miss_drive_edit):
            errors = check.comparison_controls(work, 'n', run, point, rows, counts, diagnostics)
        self.assertEqual(errors, ['nMOS N-TO-07: drive control escaped the raw-to-receipt comparison'])
        self.assertEqual(counts, dict(detected_drive_edits=0, detected_threshold_edits=1))
        self.assertEqual(set(diagnostics), {'N-TO-05'})
        self.assertIn('nMOS N-TO-05 transfer.dat:', diagnostics['N-TO-05'])

        retained = set(work.iterdir()) - initial
        self.assertEqual(len(retained), 1, 'expected the failed call to retain its control directory')
        copies, = retained
        self.assertEqual(set(work.iterdir()), initial | {copies})
        self.assertEqual({copy.name for copy in copies.iterdir()}, {'drive', 'threshold'})
        original_drive = original_files[point / 'drive.dat'].decode().split()
        self.assert_retained_drive_edit(copies / 'drive' / point.name / 'drive.dat', original_drive)
        edited_receipt = check.read_receipt('n', copies / 'threshold')
        original_threshold = original_receipt['rows'][0]['observed']
        self.assertNotEqual(edited_receipt['rows'][0]['observed'], original_threshold)
        edited_receipt['rows'][0]['observed'] = original_threshold
        self.assertEqual(edited_receipt, original_receipt)
        self.assertEqual({path: path.read_bytes() for path in original_files}, original_files)

    def test_comparison_exception_retains_control_trace(self):
        run, point, rows = self.fixture('n')
        work, sentinel = self.control_work()
        initial = set(work.iterdir())
        transfer = point / 'transfer.dat'
        original_trace = transfer.read_bytes()
        original_drive = (point / 'drive.dat').read_text().split()
        original_sentinel = sentinel.read_bytes()
        counts = dict(detected_drive_edits=0, detected_threshold_edits=0)
        diagnostics = {}
        compare_replay = check.compare_replay

        def swap_threshold_currents(polarity, copy, receipt, conditions):
            if copy.name == 'threshold':
                path = copy / point.name / transfer.name
                samples = [line.split() for line in path.read_text().splitlines()]
                for sample in samples:
                    sample[3], sample[4] = sample[4], sample[3]
                path.write_text(''.join(' '.join(sample) + '\n' for sample in samples))
            return compare_replay(polarity, copy, receipt, conditions)

        with patch.object(check, 'compare_replay', side_effect=swap_threshold_currents):
            with self.assertRaisesRegex(ValueError, '^nMOS N-TO-05 transfer.dat: '
                                        'no criterion crossing through sample 181'):
                check.comparison_controls(work, 'n', run, point, rows, counts, diagnostics)
        self.assertEqual(counts, dict(detected_drive_edits=1, detected_threshold_edits=0))
        self.assertEqual(set(diagnostics), {'N-TO-07'})
        self.assertIn('nMOS N-TO-07 drive.dat:', diagnostics['N-TO-07'])

        retained = set(work.iterdir()) - initial
        self.assertEqual(len(retained), 1, 'expected the failed call to retain its control directory')
        copies, = retained
        path = copies / 'threshold' / point.name / transfer.name
        original_samples = [line.split() for line in original_trace.decode().splitlines()]
        retained_samples = [line.split() for line in path.read_text().splitlines()]
        self.assertEqual(retained_samples, [sample[:3] + [sample[4], sample[3]] for sample in original_samples])
        self.assert_retained_drive_edit(copies / 'drive' / point.name / 'drive.dat', original_drive)
        self.assertEqual(transfer.read_bytes(), original_trace)
        self.assertEqual(sentinel.read_bytes(), original_sentinel)

    def test_copy_exception_retains_partial_control_copy(self):
        run, point, rows = self.fixture('n')
        work, sentinel = self.control_work()
        initial = set(work.iterdir())
        (point / 'transfer.dat').unlink()

        with self.assertRaisesRegex(FileNotFoundError, 'transfer.dat'):
            check.comparison_controls(work, 'n', run, point, rows, {}, {})
        retained = set(work.iterdir()) - initial
        self.assertEqual(len(retained), 1)
        copies, = retained
        copied_point = copies / 'drive' / point.name
        self.assertEqual(set(copied_point.iterdir()), {copied_point / 'bench.cir'})
        self.assertEqual((copied_point / 'bench.cir').read_bytes(), (point / 'bench.cir').read_bytes())
        self.assertEqual(sentinel.read_bytes(), b'earlier replay\n')

    def test_receipt_values_agree_within_roundoff(self):
        run, _, rows = self.fixture('n')
        path = run / 'replay.yaml'
        original = records.decode(path.read_bytes())
        row_ids = {row['id'] for row in rows}
        for index, trace in ((0, 'transfer.dat'), (2, 'drive.dat')):
            row_id = rows[index]['id']
            with self.subTest(row=row_id):
                receipt = deepcopy(original)
                observation = receipt['rows'][index]
                value = observation['observed']
                observation['observed'] = value + 1e-13
                records.document(path, **receipt)
                _, differences, mismatches = self.compare('n', run, rows)
                self.assertEqual(mismatches, {})
                self.assertEqual(differences.keys(), row_ids)
                self.assertGreater(differences[row_id], 0)

                observation['observed'] = value + 1e-9
                records.document(path, **receipt)
                _, differences, mismatches = self.compare('n', run, rows)
                self.assertEqual(mismatches.keys(), {row_id})
                self.assertIn(f'nMOS {row_id} {trace}:', mismatches[row_id])
                self.assertEqual(differences.keys(), row_ids - {row_id})

    def test_drive_current_is_normalized_by_drawn_width(self):
        run, _, nominal_rows = self.fixture('n')
        rows = deepcopy(nominal_rows)
        path = run / 'replay.yaml'
        receipt = records.decode(path.read_bytes())
        short = receipt['rows'][2]
        nominal_short = short['observed']
        for row, observation in zip(rows[2:], receipt['rows'][2:], strict=True):
            row['condition']['W_nm'] = 2000
            observation['W_nm'] = 2000
            observation['observed'] /= 2
        records.document(path, **receipt)
        _, differences, mismatches = self.compare('n', run, rows)
        self.assertEqual(mismatches, {})
        self.assertEqual(differences, {row['id']: 0.0 for row in rows})

        short['observed'] = nominal_short
        records.document(path, **receipt)
        _, differences, mismatches = self.compare('n', run, rows)
        self.assertEqual(mismatches.keys(), {'N-TO-07'})
        self.assertIn('raw 145 µA/µm, receipt 290 µA/µm', mismatches['N-TO-07'])
        self.assertEqual(differences.keys(), {'N-TO-05', 'N-TO-06', 'N-TO-08'})

    def test_receipt_requires_unique_rows_with_expected_geometry_and_unit(self):
        run, _, rows = self.fixture('n')
        path = run / 'replay.yaml'
        good = records.decode(path.read_bytes())
        for changes, diagnostic in (([], 'expected one receipt observation, found 0'),
                                    ([good['rows'][0]] * 2, 'expected one receipt observation, found 2'),
                                    ([dict(good['rows'][0], W_nm=1250)], 'receipt W_nm 1250, expected 1000'),
                                    ([dict(good['rows'][0], L_nm=1800)], 'receipt L_nm 1800, expected 180'),
                                    ([dict(good['rows'][0], unit='mV')], "receipt unit 'mV', expected 'V'")):
            with self.subTest(diagnostic=diagnostic):
                records.document(path, **dict(good, rows=changes + good['rows'][1:]))
                with self.assertRaisesRegex(ValueError, f'nMOS N-TO-05: {diagnostic}'):
                    self.compare('n', run, rows)

    def test_zero_or_two_matching_decks_in_the_reported_run(self):
        run, point, rows = self.fixture('n')
        deck = point / 'bench.cir'
        nominal_deck = deck.read_bytes()
        older = run.with_name('replay-older') / point.name
        older.mkdir(parents=True)
        (older / 'bench.cir').write_bytes(nominal_deck)
        deck.write_text('unrelated deck\n')
        with self.assertRaisesRegex(ValueError, 'nMOS replay.yaml selected_vector: .*found 0'):
            self.compare('n', run, rows)
        deck.write_bytes(nominal_deck)
        (run / 'point-0001/bench.cir').write_bytes(nominal_deck)
        with self.assertRaisesRegex(ValueError, 'nMOS replay.yaml selected_vector: .*found 2'):
            self.compare('n', run, rows)

    def test_child_directory_and_receipt_must_belong_to_the_requested_polarity(self):
        run, _, _ = self.fixture('p')
        report = str(run.relative_to(self.root)) + '\n'
        with patch.object(check, 'ROOT', self.root), patch.object(inputs, 'ROOT', self.root):
            self.assertEqual(check.replay_directory('p', report), run)
            with self.assertRaisesRegex(ValueError, 'nMOS: child did not report a local replay directory'):
                check.replay_directory('n', report)
        with self.assertRaisesRegex(ValueError, 'nMOS replay.yaml: wrong polarity'):
            check.read_receipt('n', run)

    def complete_receipts(self):
        receipts = {}
        for polarity, failed_threshold in (('n', 1), ('p', 2)):
            run, _, _ = self.fixture(polarity)
            oxide = nominal.target(polarity)[0]
            receipt = check.read_receipt(polarity, run)
            receipt['rows'].insert(0, dict(id=oxide['id'], unit=oxide['unit'],
                                           observed=oxide['value'], passed=True))
            receipt.update(ngspice='ngspice-44.2', missing_crossing_rejected=True,
                           shifted_rows=deepcopy(receipt['rows']))
            receipt['shifted_rows'][failed_threshold]['passed'] = False
            records.document(run / 'replay.yaml', **receipt)
            receipts[polarity] = (run, receipt)
        return receipts

    def run_receipts(self, receipts):
        work = self.root / 'build/checks/models/thkox'
        work.mkdir(parents=True, exist_ok=True)
        simulator = self.root / 'tools/bin/ngspice'
        simulator.parent.mkdir(parents=True, exist_ok=True)
        simulator.touch()

        def child(cmd, **kwargs):
            run, _ = receipts[cmd[-1]]
            return subprocess.CompletedProcess(cmd, 0, stdout=str(run.relative_to(self.root)) + '\n', stderr='')

        with (patch.object(check, 'ROOT', self.root),
              patch.object(check, 'kit_version', return_value=(1, 2)),
              patch.object(inputs, 'run_parent', side_effect=lambda p: self.root / inputs.RUN_ROOT / p),
              patch.dict(os.environ, TOOLS_PREFIX=str(simulator.parents[1])),
              patch.object(check.subprocess, 'run', side_effect=child) as replay):
            try:
                return check.run(work)
            finally:
                self.assertEqual([call.args[0][-1] for call in replay.call_args_list], ['n', 'p'])

    def test_complete_receipts_count_both_polarities_and_refuse_the_control_copies(self):
        receipts = self.complete_receipts()
        result = self.run_receipts(receipts)
        self.assertEqual(result['counts'], dict(
            reproduced_fits=2, nominal_rows=10, raw_comparisons=8, detected_threshold_shifts=2,
            rejected_missing_crossings=2, detected_drive_edits=2, detected_threshold_edits=2,
            rejected_duplicate_nominal_rows=2, rejected_incomplete_shifted_lists=2))
        diagnostics = result['measurements']['control_diagnostics']
        for polarity, (run, receipt) in receipts.items():
            label = f'{polarity}MOS replay.yaml'
            oxide = receipt['rows'][0]['id']
            threshold, = [row['id'] for row in receipt['shifted_rows'] if not row['passed']]
            missing = ', '.join(row['id'] for row in receipt['rows'] if row['id'] != threshold)
            self.assertEqual(diagnostics[f'{oxide} duplicate nominal row'],
                             f'{label} rows: duplicate IDs {oxide}')
            self.assertEqual(diagnostics[f'{threshold} incomplete shifted list'],
                             f'{label} shifted_rows: missing IDs {missing}')
            self.assertEqual(check.read_receipt(polarity, run), receipt)

    def test_damaged_receipts_keep_raw_comparisons_and_only_credit_the_other_polarity(self):
        receipts = self.complete_receipts()
        for polarity, (run, intact) in receipts.items():
            path = run / 'replay.yaml'
            oxide, short, long, drive, long_drive = [row['id'] for row in intact['rows']]
            failed, = [row for row in intact['shifted_rows'] if not row['passed']]
            missing = ', '.join(row['id'] for row in intact['rows'] if row['id'] != failed['id'])
            rows, shifted = intact['rows'], intact['shifted_rows']
            cases = (
                ({'rows': [*rows, dict(rows[0], passed=False)]}, f'rows: duplicate IDs {oxide}'),
                ({'rows': [*rows, dict(id='unknown', passed=False)]}, 'rows: unexpected IDs unknown'),
                ({'rows': rows[1:]}, f'rows: missing IDs {oxide}'),
                ({'rows': [rows[1], rows[0], *rows[2:]]},
                 f'rows: out-of-order IDs {short}, {oxide}, {long}, {drive}, {long_drive}; '
                 f'expected {oxide}, {short}, {long}, {drive}, {long_drive}'),
                ({'rows': [*rows, None]}, 'rows entry 6: expected an observation object, found NoneType'),
                ({'rows': [dict(rows[0], id=4), *rows[1:]]}, 'rows entry 1: expected a string ID, found 4'),
                ({'rows': [dict(id=oxide), *rows[1:]]}, f'rows {oxide}: missing passed flag'),
                ({'rows': [dict(rows[0], passed='true'), *rows[1:]]},
                 f"rows {oxide}: expected a boolean passed flag, found 'true'"),
                ({'rows': [dict(rows[0], passed=False), *rows[1:]]}, f'rows: failed nominal IDs {oxide}'),
                ({'shifted_rows': [failed]}, f'shifted_rows: missing IDs {missing}'),
                ({'shifted_rows': {}}, 'shifted_rows: expected a list of row observations, found dict'),
                ({'shifted_rows': [dict(shifted[0], passed=1), *shifted[1:]]},
                 f'shifted_rows {oxide}: expected a boolean passed flag, found 1'),
                ({'shifted_rows': [dict(row, passed=True) for row in shifted]},
                 f'shifted_rows: expected a failed threshold among {short}, {long}'),
                ({'missing_crossing_rejected': 'false'},
                 "missing_crossing_rejected: expected boolean true, found 'false'"),
            )
            for changes, reason in cases:
                with self.subTest(polarity=polarity, reason=reason):
                    records.document(path, **{**intact, **changes})
                    with self.assertRaises(check.CheckFailure) as failure:
                        self.run_receipts(receipts)
                    self.assertEqual(str(failure.exception), f'{polarity}MOS replay.yaml {reason}')
                    self.assertEqual(failure.exception.counts, dict(
                        reproduced_fits=1, nominal_rows=5, raw_comparisons=8, detected_threshold_shifts=1,
                        rejected_missing_crossings=1, detected_drive_edits=1, detected_threshold_edits=1,
                        rejected_duplicate_nominal_rows=1, rejected_incomplete_shifted_lists=1))
                    diagnostics = failure.exception.measurements['control_diagnostics']
                    other = 'p' if polarity == 'n' else 'n'
                    self.assertEqual(len(diagnostics), 4)
                    self.assertTrue(all(reason.startswith(f'{other}MOS ') for reason in diagnostics.values()))
            records.document(path, **intact)


# Small nMOS simulator double for fast tests. The threshold follows VTH0 so
# replay exercises the actual search, independent measurements and controls.
SIMULATOR = """
import sys
from pathlib import Path
Path(__file__).with_name('started').touch()
if '--version' in sys.argv:
    print('ngspice-44.2')
    sys.exit()
deck = Path('bench.cir').read_text()
params = dict(toxe=4e-9, toxp=4e-9, toxm=4e-9, epsrox=3.9, binunit=1,
              vth0=0.5, lvth0=0, u0=0.1, vsat=1e5)
for line in deck.splitlines():
    if line.startswith('+ ') and '=' in line:
        key, value = line[2:].split('=')
        params[key] = float(value)
print('model nfet_thkox')
for key, value in params.items():
    print(key, value)
if 'transfer.dat' in deck:
    with Path('transfer.dat').open('w') as data:
        for i in range(181):
            gate = i / 100
            short = (1e-7 * 1000 / 180) * 10 ** (gate - params['vth0'])
            print(i, gate, 0.1, short, short / 10, file=data)
    Path('drive.dat').write_text('0 1.8 1.8 3e-4 5e-5')
"""


class ReplayCommandTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kit = directory / 'kit'
        self.prefix = directory / 'tools'
        self.exe = self.prefix / 'bin/ngspice'
        self.exe.parent.mkdir(parents=True)
        self.exe.write_text(f'#!{sys.executable}\n' + SIMULATOR)
        self.exe.chmod(0o755)
        self.logs = self.kit / 'models/fit/log/thkox'
        self.replay_method = self.kit / inputs.REPLAY_METHOD
        paths = set(inputs.declared('n')) | set(inputs.declared('p'))
        paths.update(('checks/common.py', 'checks/models/thkox/check.py',
                      'generators/klayout/release.py', 'tech/kit.json'))
        paths.update(f'models/fit/log/thkox/{p}/inputs.yaml' for p in ('n', 'p'))
        for path in paths:
            dest = self.kit / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(inputs.ROOT / path, dest)
        # This fixture provides only the legacy DC replay inputs and simulator.
        marker = self.kit / 'tech/kit.json'
        config = json.loads(marker.read_bytes())
        config.update(version='1.2', selectable_versions=['1.2', '1.3'])
        marker.write_text(json.dumps(config))

    def command(self, *args):
        return subprocess.run([sys.executable, '-B', *args], cwd=self.kit,
                              env={**os.environ, 'TOOLS_PREFIX': str(self.prefix), 'PYTHONPATH': ''},
                              capture_output=True, text=True, timeout=30)

    def launch(self, mode):
        return self.command('-m', 'models.fit.thkox', '--mode', mode, '--polarity', 'n')

    def declare_test_runtime(self):
        # The fast suite can run with a later Python than the published fit.
        path = self.kit / 'env/tools.lock.json'
        lock = json.loads(path.read_bytes())
        next(i for i in lock['inputs'] if i['name'] == 'python')['version'] = '%d.%d' % sys.version_info[:2]
        path.write_text(json.dumps(lock))
        inventory = self.launch('inventory')
        self.assertEqual(inventory.returncode, 0, inventory.stderr)
        (self.logs / 'n/inputs.yaml').write_text(inventory.stdout)

    def test_swapped_input_manifest_refused_before_simulation_in_fit_and_replay(self):
        shutil.copyfile(self.logs / 'p/inputs.yaml', self.logs / 'n/inputs.yaml')
        for mode in ('fit', 'replay'):
            run = self.launch(mode)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn('nMOS: stale or foreign thick-oxide input inventory', run.stderr)
            self.assertFalse(self.exe.with_name('started').exists())

    def assert_replay_method_refused(self, reason):
        started = self.exe.with_name('started')
        with self.subTest(entry_point='replay'):
            run = self.launch('replay')
            self.assertFalse(started.exists(), run.stderr)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertEqual(run.stderr.strip(), reason)
        started.unlink(missing_ok=True)
        with self.subTest(entry_point='registered check'):
            run = self.command('checks/models/thkox/check.py', '--out', 'build/check.json')
            result = json.loads((self.kit / 'build/check.json').read_bytes())
            self.assertFalse(started.exists(), result.get('error'))
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertEqual(result['status'], 'fail')
            self.assertEqual(result['error'].partition(';')[0], reason)
            for polarity in ('n', 'p'):
                log = self.kit / f'build/checks/models/thkox/{polarity}.log'
                self.assertEqual(log.read_text().strip(), reason.replace('nMOS:', polarity + 'MOS:'))
        started.unlink(missing_ok=True)

    def test_replay_method_refuses_extra_pair_for_changed_search(self):
        path = 'models/fit/thkox/search.py'
        search_file = self.kit / path
        declaration = records.decode(self.replay_method.read_bytes())
        published = hashlib.sha256(search_file.read_bytes()).hexdigest()
        with search_file.open('ab') as stream:
            stream.write(b'\n# changed search\n')
        declaration[path] = dict(published=published, current=hashlib.sha256(search_file.read_bytes()).hexdigest())
        records.document(self.replay_method, **declaration)
        self.assert_replay_method_refused(f'ValueError: invalid replay method declaration: {inputs.REPLAY_METHOD}')

    def test_replay_method_refuses_missing_pair(self):
        declaration = records.decode(self.replay_method.read_bytes())
        del declaration['models/fit/thkox/inputs.py']
        records.document(self.replay_method, **declaration)
        self.assert_replay_method_refused(f'ValueError: invalid replay method declaration: {inputs.REPLAY_METHOD}')

    def test_replay_method_refuses_changed_published_hash(self):
        original = self.replay_method.read_bytes()
        declaration = records.decode(original)
        for path in declaration:
            with self.subTest(path=path):
                changed = deepcopy(declaration)
                changed[path]['published'] = '0' * 64
                try:
                    records.document(self.replay_method, **changed)
                    self.assert_replay_method_refused(f'ValueError: stale thick-oxide input inventory: {path}')
                finally:
                    self.replay_method.write_bytes(original)

    def test_replay_method_refuses_changed_current_file(self):
        declaration = records.decode(self.replay_method.read_bytes())
        for path in declaration:
            with self.subTest(path=path):
                current = self.kit / path
                original = current.read_bytes()
                try:
                    with current.open('ab') as stream:
                        stream.write(b'\n')
                    self.assert_replay_method_refused(
                        f'ValueError: nMOS: stale or foreign thick-oxide input inventory: {path}')
                finally:
                    current.write_bytes(original)

    def test_replay_with_a_byte_different_simulator_copy(self):
        self.declare_test_runtime()
        run = self.launch('fit')
        self.assertEqual(run.returncode, 0, run.stderr)
        fit = records.decode((self.kit / run.stdout.strip() / 'fit.yaml').read_bytes())
        fit['python'] = '%d.%d.999' % sys.version_info[:2]
        records.document(self.logs / 'n/fit.yaml', **fit)
        original = self.exe
        self.prefix = self.prefix.with_name('second-install')
        copy = self.prefix / 'bin/ngspice'
        copy.parent.mkdir(parents=True)
        shutil.copy2(original, copy)
        with copy.open('a') as stream:
            stream.write('# rebuilt copy\n')
        run = self.launch('replay')
        self.assertEqual(run.returncode, 0, run.stderr)
        receipt = records.decode((self.kit / run.stdout.strip() / 'replay.yaml').read_bytes())
        fresh = records.decode((self.kit / receipt['refit_record']).read_bytes())
        self.assertEqual(fresh['ngspice_sha256'], hashlib.sha256(copy.read_bytes()).hexdigest())
        self.assertNotEqual(fresh['ngspice_sha256'], fit['ngspice_sha256'])
        self.assertNotEqual(fresh['python'], fit['python'])
        self.assertEqual(receipt['rows'], fit['rows'])

    def test_replay_refuses_another_simulator_version(self):
        self.declare_test_runtime()
        self.exe.write_text(self.exe.read_text().replace('ngspice-44.2', 'ngspice-44.3'))
        run = self.launch('replay')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stderr.strip(), 'ValueError: ngspice 44.2 required by tool lock')

    def test_check_keeps_unexpected_absolute_simulator_paths_in_build_log(self):
        self.declare_test_runtime()
        self.exe.write_text(f'#!{sys.executable}\nimport sys\nsys.exit({str(self.exe)!r})\n')
        run = self.command('checks/models/thkox/check.py', '--out', 'build/check.json')
        self.assertEqual(run.returncode, 1, run.stderr)
        reason = json.loads((self.kit / 'build/check.json').read_bytes())['error']
        self.assertIn('see build/checks/models/thkox/n.log', reason)
        self.assertNotIn(str(self.prefix), reason)
        self.assertNotIn(sys.executable, reason)
        self.assertIn(str(self.exe), (self.kit / 'build/checks/models/thkox/n.log').read_text())

    def test_check_names_changed_code_lock_and_deleted_input(self):
        for path, delete in [('models/fit/thkox/search.py', False), ('env/tools.lock.json', False),
                             ('models/fit/thkox/search.py', True)]:
            with self.subTest(path=path, delete=delete):
                file = self.kit / path
                if delete:
                    file.unlink()
                else:
                    with file.open('ab') as stream:
                        stream.write(b'\n# changed\n' if path.endswith('.py') else b'\n')
                run = self.command('checks/models/thkox/check.py', '--out', 'build/check.json')
                self.assertEqual(run.returncode, 1, run.stderr)
                result = json.loads((self.kit / 'build/check.json').read_bytes())
                self.assertIn(path, result['error'])
                self.assertNotIn(str(self.kit), result['error'])
                self.assertNotIn(sys.executable, result['error'])
                for p in ('n', 'p'):
                    line = (self.kit / f'build/checks/models/thkox/{p}.log').read_text().strip()
                    self.assertIn(f'{p}MOS:', line)
                    self.assertTrue(line.endswith(path), line)
                    self.assertNotIn('CalledProcessError', line)
                    if p == 'n':
                        self.assertEqual(result['error'].split(';')[0], line)
                self.assertFalse(self.exe.with_name('started').exists())
                shutil.copyfile(inputs.ROOT / path, file)
