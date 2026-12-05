# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Controls and a live pinned-ngspice audit of the multi-cell harness."""

from collections import Counter
from copy import deepcopy
import hashlib
from itertools import product
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from tools import v22_multicell_fast_harness as harness


def measurements(delay=1e-10, transition=2e-10, *, rising=True, compact=False):
    before, after = (1, 0) if rising else (0, 1)
    log = f'delay = {delay}\ntransition = {transition}\ny_before = {before}\ny_after = {after}\n'
    if compact:
        log += f'y_initial = {before}\ny_tail = {after}\n'
    return log


def fake_comb(execute, cell, arc, rising, slew, load, specs, corner, *, grid):
    return dict(delay=1e-10, transition=2e-10, extended_to_full=False)


def passes_at(threshold):
    return lambda offset: offset >= threshold


def capture(target_passes, hint_passes):
    def sequential(cell, method, rising, slew, clock, load, setup, hold, *, probe):
        if setup == hold:
            return {'delay': 1e-11}
        offset = hold if setup == 512 else setup
        passes = hint_passes if slew == 20 else target_passes
        return {'delay': 1e-11} if passes(offset) else None

    return sequential


def synthetic_suites(fraction, *, all_arcs=False):
    with patch.object(harness, 'Simulator') as simulator, patch.object(harness, 'measure_comb', fake_comb):
        simulator.return_value.execute.return_value = measurements()
        simulator.return_value.sequential.side_effect = capture(passes_at(14.5), passes_at(10.5))
        comb = harness.run_combinational_suite(Path('.'), None, audit_fraction=fraction, all_arcs=all_arcs)
        seq = harness.run_sequential_suite(Path('.'), None, audit_fraction=fraction)
    return comb, seq


def selected_keys(fraction):
    comb, seq = synthetic_suites(fraction)
    return [harness._comb_key(row) for row in comb if row['audited']] + [
        harness._seq_key(row) for row in seq if row['audited']]


def key_digest(key):
    canonical = json.dumps(key, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    return hashlib.sha256(canonical).digest()


def synthetic_audit_groups():
    return {
        (cell, corner, sense): [['comb', corner, cell, sense, rising, slew, load]
                                for rising, (slew, load) in product(harness.EDGES, harness.POINTS)]
        for cell, corner, sense in product(range(110), harness.CORNERS, ('comb_pos', 'comb_neg'))
    }


def synthetic_audit_sample(fraction):
    pairs = [(key, stratum) for stratum, keys in synthetic_audit_groups().items() for key in keys]
    keys, strata = zip(*pairs, strict=True)
    return harness._audit_selection(keys, fraction, strata=strata)


def synthetic_receipt(fraction):
    comb, seq = synthetic_suites(fraction)
    hashes = {name: hashlib.sha256((harness.ROOT / name).read_bytes()).hexdigest() for name in harness.SOURCE_PATHS}
    return dict(schema_version=1, tool_versions={'ngspice': '44.2'}, omp_thread_limit=1, audit_fraction=fraction,
                half_window_ps=8, source_hashes=hashes, combinational=comb, sequential=seq,
                summary=harness._summary(comb, seq))


def combinational_strata(corners):
    strata = set(product(('INV_X1', 'NAND2_X1', 'NOR4_X1', 'AOI21_X1', 'XOR2_X1'), corners, ('comb_neg',)))
    return strata | set(product(('XOR2_X1',), corners, ('comb_pos',)))


class AuditTests(unittest.TestCase):
    def test_pilot_audit_strata_include_each_cell_corner_and_path_kind(self):
        corners = ('tt', 'ss', 'ff')
        comb, seq = synthetic_suites(0.05)
        expected_comb = combinational_strata(corners)
        expected_seq = set(product(('DFF_X1', 'DFFR_X1'), corners, ('setup', 'hold')))
        self.assertEqual(len(expected_comb), 18)
        self.assertEqual(len(expected_seq), 12)
        self.assertEqual(Counter(map(harness._comb_stratum, comb)), dict.fromkeys(expected_comb, 6))
        self.assertEqual(Counter(map(harness._seq_stratum, seq)), dict.fromkeys(expected_seq, 2))
        self.assertEqual(harness._audit_coverage(comb, harness._comb_stratum), (18, 18))
        self.assertEqual(harness._audit_coverage(seq, harness._seq_stratum), (12, 12))

    def test_stratified_sample_is_complete_and_hash_seed_independent(self):
        groups = synthetic_audit_groups()
        self.assertEqual(len(groups), 660)
        command = ('import json, sys; '
                   'from tests.test_v22_multicell_fast_harness import synthetic_audit_sample; '
                   'print(json.dumps(synthetic_audit_sample(float(sys.argv[1]))))')
        for fraction in (0.05, 0.001):
            with self.subTest(fraction=fraction):
                outputs = [subprocess.check_output([sys.executable, '-B', '-c', command, str(fraction)],
                                                   cwd=harness.ROOT, env={**os.environ, 'PYTHONHASHSEED': seed})
                           for seed in ('1', '42')]
                self.assertEqual(outputs[0], outputs[1])
                selection = iter(json.loads(outputs[0]))
                numerator, denominator = fraction.as_integer_ratio()
                for stratum, keys in groups.items():
                    sampled = [key for key in keys
                               if int.from_bytes(key_digest(key)) * denominator < numerator * 2**256]
                    expected = sampled or [min(keys, key=key_digest)]
                    self.assertEqual([key for key in keys if next(selection)], expected, stratum)
                self.assertEqual(list(selection), [])

    def test_audit_endpoints_and_unstratified_minimum(self):
        keys = selected_keys(1.0)
        self.assertEqual(Counter(key[0] for key in keys), {'comb': 108, 'seq': 24})
        self.assertEqual(harness._audit_selection(keys, 0.0), [False] * len(keys))
        selection = harness._audit_selection(keys, 1e-12)
        self.assertEqual([key for key, audited in zip(keys, selection, strict=True) if audited],
                         [min(keys, key=key_digest)])

    def test_all_arcs_expands_the_inventory(self):
        comb, _ = synthetic_suites(1.0, all_arcs=True)
        self.assertEqual(len(comb), 288)
        self.assertTrue(all(row['audited'] for row in comb))
        arcs = {(row['cell'], row['source'], row['when']) for row in comb}
        self.assertEqual(Counter(cell for cell, _, _ in arcs),
                         {'INV_X1': 1, 'NAND2_X1': 2, 'NOR4_X1': 4, 'AOI21_X1': 5, 'XOR2_X1': 4})
        self.assertEqual({row['positive'] for row in comb if row['cell'] == 'XOR2_X1'}, {True, False})

    def test_audited_combinational_drift_fails_on_either_quantity(self):
        for quantity in ('delay', 'transition'):
            with self.subTest(quantity=quantity), patch.object(harness, 'Simulator') as simulator:
                changed = {'delay': 1e-10, 'transition': 2e-10}
                changed[quantity] *= 1 + 2e-6
                execute = simulator.return_value.execute
                execute.side_effect = (measurements(**changed, compact=True), measurements())
                with self.assertRaisesRegex(harness.EquivalenceError, f'{quantity} relative error'):
                    harness.run_combinational_suite(Path('.'), None, cells=('INV_X1',), corners=('tt',),
                                                    points=((2, 0.25),), audit_fraction=1.0)
                fast_deck, ref_deck = (call.args[0] for call in execute.call_args_list)
                self.assertIn('.tran 0.1p 2n 0 0.1p\n', fast_deck)
                self.assertIn('.tran 0.1p 5n 0 0.1p\n', ref_deck)
                self.assertIn('y_after find v(Y) at=4n\n', ref_deck)
                self.assertNotIn('y_initial', ref_deck)

    def test_audited_nonmonotonic_crossing_fails_closed(self):
        def nonmonotone(offset):
            return 0 <= offset < 16 or offset >= 64

        with patch.object(harness, 'Simulator') as simulator:
            simulator.return_value.sequential.side_effect = capture(nonmonotone, passes_at(64.5))
            options = dict(cells=('DFF_X1',), corner='tt', axes=('setup',), rising_edges=(True,))
            row, = harness.run_sequential_suite(Path('.'), None, audit_fraction=0, **options)
            self.assertEqual((row['fail_ps'], row['pass_ps']), (63, 64))
            self.assertIsNone(row['delta_ps'])
            with self.assertRaisesRegex(harness.EquivalenceError, 'Warm-bracket mismatch'):
                harness.run_sequential_suite(Path('.'), None, audit_fraction=1.0, **options)

    def test_wider_window_avoids_fallback_for_four_ps_shift(self):
        for half_window, fallback, probes in ((8, False, 6), (4, True, 13)):
            with self.subTest(half_window=half_window), patch.object(harness, 'Simulator') as simulator:
                simulator.return_value.sequential.side_effect = capture(passes_at(14.5), passes_at(10.5))
                row, = harness.run_sequential_suite(Path('.'), None, cells=('DFF_X1',), corner='tt', axes=('setup',),
                                                    rising_edges=(False,), half_window_ps=half_window,
                                                    audit_fraction=1.0)
                self.assertEqual(row['hint_ps'], 10.5)
                self.assertEqual((row['fail_ps'], row['pass_ps']), (14, 15))
                self.assertEqual(row['delta_ps'], 0.0)
                self.assertIs(row['fallback_used'], fallback)
                self.assertIs(row['warm_hit'], not fallback)
                self.assertEqual(row['search_probes'], probes)

    def test_sequential_corner_selection_and_simulator_reuse(self):
        with patch.object(harness, 'Simulator') as simulator:
            simulator.return_value.sequential.side_effect = capture(passes_at(14.5), passes_at(10.5))
            work = Path('.')
            rows = harness.run_sequential_suite(work, None, corners=('ff', 'ss'))
            self.assertEqual(Counter(row['corner'] for row in rows), {'ff': 8, 'ss': 8})
            self.assertEqual([(call.args[0], call.args[2]) for call in simulator.call_args_list],
                             [(work / 'seq-ff', 'ff'), (work / 'seq-ss', 'ss')])
            rows = harness.run_sequential_suite(work, None, corner='tt')
            self.assertEqual(Counter(row['corner'] for row in rows), {'tt': 8})
            self.assertEqual(simulator.call_args.args[0], work / 'seq-tt')
            simulator.reset_mock()
            with self.assertRaisesRegex(harness.EquivalenceError, 'Specify either corner'):
                harness.run_sequential_suite(work, None, corner='tt', corners=('ff',))
            simulator.assert_not_called()

    def test_invalid_half_windows_are_rejected_before_sampling(self):
        with patch.object(harness, 'Simulator') as simulator:
            for value in (0, -8, 3, 8.0, True):
                with self.subTest(value=value), self.assertRaisesRegex(harness.EquivalenceError, 'half-window'):
                    harness.run_sequential_suite(Path('.'), None, half_window_ps=value)
            simulator.assert_not_called()


class ReceiptTests(unittest.TestCase):
    def test_receipt_rejects_mutated_evidence(self):
        receipt = synthetic_receipt(1.0)
        comb, seq = receipt['combinational'], receipt['sequential']
        self.assertTrue(harness.verify_receipt(receipt))
        for field, value in (('comb_max_rel_error', 2e-6), ('seq_max_delta_ps', 1.0), ('status', 'fail'),
                             ('comb_audited', 107), ('seq_audited', 0), ('comb_audited_strata', 17),
                             ('seq_total_strata', 13), ('seq_warm_hits_by_corner', {'tt': 8}),
                             ('seq_fallbacks_by_corner', {'tt': 0, 'ss': 0, 'ff': 1})):
            with self.subTest(field=field), self.assertRaises(harness.EquivalenceError):
                harness.verify_receipt(dict(receipt, summary=dict(receipt['summary'], **{field: value})))
        missing_hashes = dict(receipt)
        del missing_hashes['source_hashes']
        with self.assertRaises(harness.EquivalenceError):
            harness.verify_receipt(missing_hashes)
        for field, value in (('fast_wall_s', math.nan), ('ref_wall_s', math.nan), ('audited', False),
                             ('ref_transition_s', 3e-10)):
            changed = deepcopy(receipt)
            changed['combinational'][0][field] = value
            with self.subTest(field=field), self.assertRaises(harness.EquivalenceError):
                harness.verify_receipt(changed)
        trimmed = dict(receipt, combinational=comb[:-1], summary=harness._summary(comb[:-1], seq))
        with self.assertRaisesRegex(harness.EquivalenceError, 'grid coverage'):
            harness.verify_receipt(trimmed)
        invalid_probes = [dict(seq[0], simulator_calls=seq[0]['search_probes']), *seq[1:]]
        with self.assertRaisesRegex(harness.EquivalenceError, 'probe accounting'):
            harness.verify_receipt(dict(receipt, sequential=invalid_probes))

    def test_receipt_rejects_zero_audits(self):
        receipt = synthetic_receipt(0)
        self.assertIsNone(receipt['summary']['comb_max_rel_error'])
        self.assertIsNone(receipt['summary']['seq_max_delta_ps'])
        with self.assertRaisesRegex(harness.EquivalenceError, 'positive audit fraction'):
            harness.verify_receipt(receipt)

    def test_receipt_rejects_stripped_audit_evidence(self):
        receipt = synthetic_receipt(0.05)
        self.assertTrue(harness.verify_receipt(receipt))
        for row in receipt['combinational']:
            row.update(audited=False, delay_s=2 * row['delay_s'])
            for field in ('ref_wall_s', 'ref_delay_s', 'ref_transition_s', 'delay_rel_error', 'transition_rel_error'):
                del row[field]
        for row in receipt['sequential']:
            row.update(audited=False, delta_ps=None, simulator_calls=row['search_probes'])
        receipt['summary'] = harness._summary(receipt['combinational'], receipt['sequential'])
        with self.assertRaisesRegex(harness.EquivalenceError, 'uncovered audit stratum'):
            harness.verify_receipt(receipt)
        with self.assertRaisesRegex(harness.EquivalenceError, 'positive audit fraction'):
            harness.verify_receipt(dict(receipt, audit_fraction=0))

    def test_receipt_rejects_an_unaudited_stratum_even_with_updated_summary(self):
        receipt = synthetic_receipt(0.05)
        self.assertTrue(harness.verify_receipt(receipt))
        for suite, prefix, stratum_for in (('combinational', 'comb', harness._comb_stratum),
                                          ('sequential', 'seq', harness._seq_stratum)):
            with self.subTest(suite=suite):
                changed = deepcopy(receipt)
                stratum = stratum_for(changed[suite][0])
                for row in changed[suite]:
                    if stratum_for(row) == stratum:
                        row['audited'] = False
                summary = harness._summary(changed['combinational'], changed['sequential'])
                self.assertEqual(summary[f'{prefix}_audited_strata'], summary[f'{prefix}_total_strata'] - 1)
                for claimed_summary in (receipt['summary'], summary):
                    with self.assertRaisesRegex(harness.EquivalenceError, 'uncovered audit stratum'):
                        harness.verify_receipt(dict(changed, summary=claimed_summary))

    def test_receipt_rejects_substituting_a_different_audit_within_a_stratum(self):
        receipt = synthetic_receipt(1e-12)
        rows = [row for row in receipt['sequential'] if harness._seq_stratum(row) == ('DFF_X1', 'tt', 'setup')]
        winner, other = sorted(rows, key=lambda row: key_digest(harness._seq_key(row)))
        self.assertIs(winner['audited'], True)
        self.assertIs(other['audited'], False)
        winner['audited'], other['audited'] = False, True
        with self.assertRaisesRegex(harness.EquivalenceError, 'invalid audit selection'):
            harness.verify_receipt(receipt)

    def test_source_verification_rejects_a_changed_hex_digit(self):
        receipt = synthetic_receipt(0.05)
        self.assertTrue(harness.verify_sources(receipt))
        self.assertTrue(harness.verify_receipt(receipt, root=harness.ROOT))
        for name, digest in receipt['source_hashes'].items():
            with self.subTest(name=name):
                changed = ('0' if digest[0] != '0' else '1') + digest[1:]
                altered = dict(receipt, source_hashes=dict(receipt['source_hashes'], **{name: changed}))
                self.assertTrue(harness.verify_receipt(altered))
                with self.assertRaisesRegex(harness.EquivalenceError, 'Source hash mismatch'):
                    harness.verify_sources(altered)
                with self.assertRaisesRegex(harness.EquivalenceError, 'Source hash mismatch'):
                    harness.verify_receipt(altered, root=harness.ROOT)

    def test_partial_receipt_and_scratch_cleanup_on_success_and_failure(self):
        comb, seq = synthetic_suites(0.05)
        scratch_dirs = []

        def observe_scratch(work, *args, **kwargs):
            self.assertTrue(work.parent.is_dir())
            scratch_dirs.append(work.parent)
            work.mkdir()
            (work / 'example.log').touch()
            return comb

        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            with (patch.dict(os.environ, OMP_THREAD_LIMIT='1'),
                  patch.object(harness, 'pinned_ngspice', return_value=(None, '44.2')),
                  patch.object(harness, 'run_combinational_suite', side_effect=observe_scratch),
                  patch.object(harness, 'run_sequential_suite', return_value=seq) as run_seq):
                with patch.object(sys, 'argv', ['harness', '--out', str(out), '--audit-fraction', '0.05']):
                    harness.main()
                self.assertEqual(list(out.iterdir()), [out / 'receipt.json'])
                original = (out / 'receipt.json').read_bytes()
                receipt = json.loads(original)
                self.assertTrue(harness.verify_receipt(receipt, root=harness.ROOT))
                summary = receipt['summary']
                self.assertEqual((summary['comb_audited'], summary['comb_audited_strata']), (18, 18))
                self.assertEqual((summary['seq_audited'], summary['seq_audited_strata']), (12, 12))
                run_seq.side_effect = harness.EquivalenceError('planted failure')
                with self.assertRaisesRegex(harness.EquivalenceError, 'planted failure'):
                    harness.run_harness(out)
                self.assertEqual(list(out.iterdir()), [])
                (out / 'receipt.json').write_bytes(original)
                with self.assertRaisesRegex(harness.EquivalenceError, 'positive audit fraction'):
                    harness.run_harness(out, audit_fraction=0)
                self.assertEqual(list(out.iterdir()), [])
        self.assertEqual(len(scratch_dirs), 2)
        self.assertTrue(all(not path.exists() for path in scratch_dirs))


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Fast mode runs without ngspice')
class LiveEquivalenceTests(unittest.TestCase):
    def test_live_combinational_5pct(self):
        self.check_combinational(('tt', 'ss', 'ff'), 0.05, audited=18)

    def test_live_combinational_tt_100pct(self):
        self.check_combinational(('tt',), 1.0, audited=36)

    def test_live_combinational_ss_100pct(self):
        self.check_combinational(('ss',), 1.0, audited=36)

    def test_live_combinational_ff_100pct(self):
        self.check_combinational(('ff',), 1.0, audited=36)

    def test_live_sequential_dff_tt_5pct(self):
        self.check_sequential('DFF_X1', 'tt', 0.05, audited=2)

    def test_live_sequential_dff_ss_5pct(self):
        self.check_sequential('DFF_X1', 'ss', 0.05, audited=2)

    def test_live_sequential_dff_ff_5pct(self):
        self.check_sequential('DFF_X1', 'ff', 0.05, audited=2)

    def test_live_sequential_dffr_tt_5pct(self):
        self.check_sequential('DFFR_X1', 'tt', 0.05, audited=2)

    def test_live_sequential_dffr_ss_5pct(self):
        self.check_sequential('DFFR_X1', 'ss', 0.05, audited=2)

    def test_live_sequential_dffr_ff_5pct(self):
        self.check_sequential('DFFR_X1', 'ff', 0.05, audited=2)

    def test_live_sequential_dff_tt_100pct(self):
        self.check_sequential('DFF_X1', 'tt', 1.0, audited=4)

    def test_live_sequential_dff_ss_100pct(self):
        self.check_sequential('DFF_X1', 'ss', 1.0, audited=4)

    def test_live_sequential_dff_ff_100pct(self):
        self.check_sequential('DFF_X1', 'ff', 1.0, audited=4)

    def test_live_sequential_dffr_tt_100pct(self):
        self.check_sequential('DFFR_X1', 'tt', 1.0, audited=4)

    def test_live_sequential_dffr_ss_100pct(self):
        self.check_sequential('DFFR_X1', 'ss', 1.0, audited=4)

    def test_live_sequential_dffr_ff_100pct(self):
        self.check_sequential('DFFR_X1', 'ff', 1.0, audited=4)

    def run_live(self, run_suite, **options):
        with tempfile.TemporaryDirectory(prefix='v22-multicell-') as directory:
            work = Path(directory)
            with patch.dict(os.environ, single_thread_env()):
                ngspice, version = harness.pinned_ngspice()
                self.assertEqual(version, '44.2')
                rows = run_suite(work, ngspice, **options)
        self.assertFalse(work.exists())
        return rows

    def check_combinational(self, corners, fraction, *, audited):
        rows = self.run_live(harness.run_combinational_suite, corners=corners, audit_fraction=fraction)
        strata = combinational_strata(corners)
        expected = {(stratum, rising, slew, load)
                    for stratum, rising, (slew, load) in product(strata, (True, False), harness.POINTS)}
        actual = [(harness._comb_stratum(row), row['rising'], row['slew_ps'], row['load_ff']) for row in rows]
        self.assertCountEqual(actual, expected)
        harness._verify_audits(rows, harness._comb_key, harness._comb_stratum, fraction)
        harness._verify_comb(rows, 1e-6)
        summary = harness._summary(rows, [])
        self.assertEqual(summary['comb_audited'], audited)
        self.assertEqual(summary['comb_total_strata'], len(strata))
        self.assertEqual(summary['comb_audited_strata'], len(strata))
        self.assertLessEqual(summary['comb_max_rel_error'], 1e-6)
        print(f"\n{audited}/{len(rows)} points audited, max relative error {summary['comb_max_rel_error']}", flush=True)

    def check_sequential(self, cell, corner, fraction, *, audited):
        rows = self.run_live(harness.run_sequential_suite, cells=(cell,), corners=(corner,),
                             audit_fraction=fraction, half_window_ps=8)
        expected = set(product((cell,), (corner,), ('setup', 'hold'), (True, False), (20,), (40,), (4,)))
        fields = ('cell', 'corner', 'axis', 'rising', 'hint_slew_ps', 'target_slew_ps', 'load_ff')
        self.assertCountEqual([tuple(row[field] for field in fields) for row in rows], expected)
        harness._verify_audits(rows, harness._seq_key, harness._seq_stratum, fraction)
        harness._verify_seq(rows)
        summary = harness._summary([], rows)
        self.assertEqual(summary['seq_audited'], audited)
        self.assertEqual(summary['seq_total_strata'], 2)
        self.assertEqual(summary['seq_audited_strata'], 2)
        self.assertEqual(summary['seq_max_delta_ps'], 0.0)
        self.assertEqual(summary['seq_warm_hits_by_corner'], {corner: 4})
        self.assertEqual(summary['seq_fallbacks_by_corner'], {corner: 0})
