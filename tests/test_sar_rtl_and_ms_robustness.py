# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify SAR timing and calibrated mixed-signal detection."""
from functools import partial, reduce
from hashlib import sha256
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import shutil
import subprocess
import unittest

from checks.common import BUILD
from checks.digital.fracn import functional
from checks.evidence_schema import validate_receipt
from checks.mixed import counterfactual_f0 as f0, ms_robustness_card as ms
from generators.mixed import sar_ctrl_rtl as sar
from tools.strict_io import canonical_json, strict_io_ast_audit

LIMIT = 4/1024
CONTROL = dict(control_id='broken_mask_diagonal_invariance', expected='FAIL', observed='FAIL', passed=True)
# A well-formed summary label. test_live_verilog_cycle_parity is the actual RTL comparison.
ICARUS = dict(ms.SAR_SUMMARY, verified_by='icarus-verilog')

def sealed(matrix):
    payload = {key: value for key, value in matrix.items() if key != 'sha256'}
    return dict(payload, sha256=sha256(canonical_json(payload)).hexdigest())

def sample(fault, corner, seed, terms):
    masks = {mask: sum(v for bit, v in zip(mask, terms, strict=True) if bit == '1')/1024 for mask in f0.MASKS}
    return dict(schema_version=1, corner=corner, seed=seed, fault_id=str(fault), mask_order=f0.PATHWAYS,
                runs={'active': {'masks': masks}})

def calibration(seed_count=2):
    rows = []
    for fault, corner in product(range(20), f0.CORNERS):
        size = 8 + fault * 2
        terms = (10, -2, 0) if fault == 0 else (0, size, 0) if (fault, corner) == (1, f0.CORNERS[-1]) else (size, 0, 0)
        rows.append(dict(fault_id=str(fault), corner=corner,
                         samples=[sample(fault, corner, seed, terms) for seed in range(seed_count)]))
    return sealed(dict(schema_version=1, rows=rows, negative_controls=[CONTROL]))

def refill(matrix, cell, *sizes):
    row = matrix['rows'][cell]
    row['samples'] = [sample(row['fault_id'], row['corner'], seed, (size, 0, 0)) for seed, size in enumerate(sizes)]
    return sealed(matrix)

def pick(result, *names):
    return (result['verdict'], *(result['metrics'][name] for name in names))

class ProofTests(unittest.TestCase):
    def private(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        return Path(self.enterContext(TemporaryDirectory(dir=BUILD)))

    def test_sar_exhaustive_and_boundary_cycles(self):
        for bits in (4, 10, 12):
            self.assertEqual(sar.verify_all_codes(bits=bits), dict(
                passed=True, bits=bits, codes_verified=1 << bits, cycle_count=bits + 2, verified_by='python-golden-model'))
        for target in (0, 1, 511, 512, 1022, 1023):
            result = sar.simulate_sar_conversion(target, hold_cycles=5)
            self.assertEqual([row[0] for row in result['trace']], ['IDLE', 'SAMPLE'] + ['TRIAL']*10 + ['DONE']*6)
            self.assertEqual(result['trace'][12:], [('DONE', False, False, True, target, 1023 ^ target)]*6)
            for *_, hi, lo in result['trace']:
                self.assertEqual((hi ^ lo, hi & lo), (1023, 0))
        reset = sar.simulate_sar_conversion(1023, reset_at_cycle=4)
        self.assertEqual((reset['code'], reset['done']), (0, False))
        self.assertEqual(reset['trace'][4:], [('IDLE', False, False, False, 0, 1023)]*12)

    def test_verilog_lint_and_write(self):
        source = sar.emit_sar_ctrl_verilog()
        for bits in range(4, 13):
            sar.lint_synthesizable_verilog(sar.emit_sar_ctrl_verilog(bits=bits), bits=bits)
        self.assertEqual(sar.lint_synthesizable_verilog('// test\n' + source),
                         dict(passed=True, sha256=sha256(('// test\n' + source).encode()).hexdigest()))
        edits = (('code <= trial_code', 'code = trial_code'), ('SAMPLE: state <=', 'SAMPLE: state ='),
                 ('hi = state == TRIAL ? trial_code : code', 'hi = code'), ('lo = ~hi', 'lo = hi'),
                 ('input wire clk', 'input clk'), ('posedge clk', 'posedge clk or negedge rst_n'),
                 ('    assign lo', '    buf (hi[0], cmp_out);\n    assign lo'), ('reg [1:0] state', 'logic [1:0] state'),
                 *(('    always @(posedge', f'    {text}\n    always @(posedge') for text in (
                     '// synopsys translate_off', '/* pragma translate_off */', '`ifdef SYNTHESIS')))
        mutants = [source.replace(old, new) for old, new in edits]
        self.assertNotIn(source, mutants)
        for mutant in (*mutants, source + 'initial #1 $display(1);', source + 'real x;', source + 'tri x;'):
            self.assertRaises(ValueError, sar.lint_synthesizable_verilog, mutant)
        for keyword in (dict(bits=True), dict(bits=2), dict(bits=10.0), dict(bits=13), dict(module_name='bad-name'),
                        *(dict(module_name=name) for name in ('module', 'logic', 'reg', 'always', 'else'))):
            self.assertRaises(ValueError, sar.emit_sar_ctrl_verilog, **keyword)
        out = self.private()/'sar.v'
        self.assertEqual((sar.write_sar_ctrl_verilog(out), out.read_bytes()), (source, source.encode()))
        self.assertEqual(strict_io_ast_audit([Path(ms.__file__), Path(sar.__file__), Path(__file__)]), [])

    def test_robustness_metrics_and_negative_controls(self):
        matrix = calibration()
        result = ms.robustness_card(canonical_json(matrix), limit_v=LIMIT, expected_seed_count=2,
                                    variant_id='nominal', sar_rtl_verification=ICARUS)
        self.assertIs(validate_receipt(result), result)
        self.assertEqual((result['verdict'], result['variant_id']), ('PASS', 'nominal'))
        self.assertEqual(result['metrics'], dict(
            disturbance_limit_v=LIMIT, fault_count=20, corner_count=6, cells_evaluated=120, min_seeds_per_cell=2,
            max_seeds_per_cell=2, above_limit_cells=120, ambiguous_cells=0, detection_rate=1.0, miss_rate=0.0,
            false_alarm_rate=0.0, above_limit_trials=240, missed_above_limit_trials=0, opposing_path_cells=6,
            pathway_attribution_stability=119/120, distinct_fault_signatures=20, indistinguishable_fault_pairs=0,
            held_out_above_limit_outside_range=0, unsupported_trials=0))
        self.assertEqual((result['evaluation_mode'], result['calibration_sha256'], result['expected_seed_count']),
                         ('leave-one-seed-out', sha256(canonical_json(matrix)).hexdigest(), 2))
        self.assertEqual([(c['control_id'], c['observed'], c['passed']) for c in result['negative_controls']], [
            ('broken_mask_diagonal_invariance', 'FAIL', True),
            ('tampered_blind_control', 'FAIL', True), ('swapped_fault_row', 'FAIL', True),
            ('incomplete_seeds_or_missing_corner', 'UNSUPPORTED', True), ('missed_above_limit_control', 'FAIL', True)])

    def test_held_out_miss_and_replay_disclosure(self):
        evaluate = partial(ms.robustness_card, limit_v=LIMIT, expected_seed_count=3, sar_rtl_verification=ICARUS)
        # Each is a miss, as the other seeds are within the limit. 8 matches no signature, 10 another fault's.
        for size, summary, verdict, n in ((8, ICARUS, 'UNSUPPORTED', 1), (10, ICARUS, 'FAIL', 0), (8, {}, 'FAIL', 1)):
            result = evaluate(refill(calibration(3), 0, size, 3, 3), sar_rtl_verification=summary)
            self.assertEqual(pick(result, 'missed_above_limit_trials', 'miss_rate', 'unsupported_trials'),
                             (verdict, 1, 1/358, n))
            self.assertEqual('0/tt/0' in result['levers'][0], bool(n))
        # The extreme seeds lie outside the other seeds' range: the held-out seed must not calibrate itself.
        spread = validate_receipt(evaluate(refill(calibration(3), 0, 5, 6, 7)))
        self.assertEqual(pick(spread, 'missed_above_limit_trials', 'unsupported_trials', 'detection_rate',
                              'held_out_above_limit_outside_range'), ('UNSUPPORTED', 0, 2, 1 - 2/360, 2))
        self.assertRegex(spread['levers'][0], '2 unsupported held-out.*are 0/tt/0, 0/tt/2')
        outlier = evaluate(refill(calibration(3), 0, 8, 8, 40.5))
        self.assertEqual(pick(outlier, 'unsupported_trials', 'miss_rate'), ('UNSUPPORTED', 1, 0.0))
        with patch.object(ms, '_score', return_value=(1, 0)):
            broken = evaluate(calibration(3))
        self.assertEqual((broken['verdict'], broken['negative_controls'][-1]['passed']), ('FAIL', False))
        for count in (1, 3):
            seedless, partly = calibration(count), calibration(count)
            for row in seedless['rows']:
                row['samples'] = [{k: v for k, v in item.items() if k != 'seed'} for item in row['samples']]
            partly['rows'][0]['samples'].append(seedless['rows'][0]['samples'][0])
            for incomplete in (seedless, partly):
                self.assertEqual(evaluate(sealed(incomplete), expected_seed_count=count)['verdict'], 'UNSUPPORTED')
        # The leave-one-out signature builder agrees with the loader's when no seed is left out.
        matrix = refill(calibration(3), 0, 5, 6, 7)
        profiles, _, opposing = ms.zprobe._read_calibration(canonical_json(matrix), limit=LIMIT)
        for row in matrix['rows']:
            points = [ms.zprobe._sample(item, row['corner']) for item in row['samples']]
            self.assertEqual(ms._profile(points, limit=LIMIT), (profiles[row['corner']][row['fault_id']],
                                                               opposing[row['corner']][row['fault_id']]))
        result = evaluate(calibration(1), expected_seed_count=1)
        self.assertEqual((result['verdict'], result['evaluation_mode'], result['seed_completeness_verified']),
                         ('PASS', 'calibration-interval-replay', True))
        self.assertEqual(result['negative_controls'][-1]['control_id'], 'missed_above_limit_control')
        self.assertIs(result['negative_controls'][-1]['passed'], True)
        self.assertIn('not an out-of-sample detection proof', result['summary'])
        for count in (1, 3):
            same = calibration(count)
            for cell in range(120):
                same = refill(same, cell, *[10] * count)
            result = evaluate(same, expected_seed_count=count)
            self.assertEqual(pick(result, 'distinct_fault_signatures', 'indistinguishable_fault_pairs'),
                             ('INCONCLUSIVE', 1, 190))
            self.assertEqual(len(result['indistinguishable_candidates']), 20)

    def test_continuous_loso_extrema_confusion_and_outlier(self):
        random = Random(2026)
        matrix = calibration(36)
        for row in matrix['rows']:
            fault, corner = int(row['fault_id']), row['corner']
            # Two overlapping groups of seven and four signatures yield 21 + 6 indistinguishable pairs.
            signature = 0 if fault < 7 else 7 if fault < 11 else fault
            row['samples'] = [
                sample(fault, corner, seed, (8 + 2 * signature + random.uniform(-0.2, 0.2), 0, 0))
                for seed in range(36)
            ]
            self.assertEqual(len({point['runs']['active']['masks']['111'] for point in row['samples']}), 36)
        evaluate = partial(ms.robustness_card, limit_v=LIMIT, sar_rtl_verification=ICARUS)
        result = validate_receipt(evaluate(sealed(matrix)))
        self.assertEqual(pick(result, 'held_out_above_limit_outside_range', 'above_limit_trials',
                              'unsupported_trials', 'missed_above_limit_trials', 'false_alarm_rate',
                              'detection_rate', 'indistinguishable_fault_pairs'),
                         ('INCONCLUSIVE', 240, 4320, 0, 0, 0.0, 1.0, 27))
        self.assertEqual(result['next_best_probe']['probe_id'], 'separate_faults')
        self.assertTrue(all(control['passed'] for control in result['negative_controls']))

        matrix['rows'][0]['samples'][0] = sample(0, f0.CORNERS[0], 0, (200, 0, 0))
        outlier = evaluate(sealed(matrix))
        self.assertEqual(pick(outlier, 'unsupported_trials', 'missed_above_limit_trials', 'false_alarm_rate'),
                         ('UNSUPPORTED', 1, 0, 0.0))
        self.assertIn('0/tt/0', outlier['levers'][0])

        near_limit = refill(matrix, 0, 4.02, *(3.9 + index/400 for index in range(35)))
        self.assertEqual(pick(evaluate(near_limit), 'unsupported_trials', 'missed_above_limit_trials'),
                         ('FAIL', 0, 1))
        clean_overlap = refill(matrix, 0, 0, *([1] * 35))
        self.assertEqual(pick(evaluate(clean_overlap), 'false_alarm_rate'), ('INCONCLUSIVE', 0.0))
        row = matrix['rows'][0]
        row['samples'] = [sample(0, row['corner'], seed, (8 + int(seed > 0), -8, 0)) for seed in range(36)]
        self.assertEqual(pick(evaluate(sealed(matrix)), 'false_alarm_rate'), ('FAIL', 1/6))

    def test_prediction_overlap_and_fold_excludes_the_observed_seed(self):
        matrix = calibration(4)
        for row in matrix['rows']:
            fault, corner = int(row['fault_id']), row['corner']
            start = 8 + fault / 4 if fault < 2 else 8 + 3 * fault  # Only faults 0 and 1 have overlapping bands.
            row['samples'] = [
                sample(fault, corner, seed, (0, size, 0) if fault < 2 and seed % 2 else (size, 0, 0))
                for seed, size in enumerate(start + index / 16 for index in range(4))
            ]
        evaluate = partial(ms.robustness_card, limit_v=LIMIT, expected_seed_count=4, sar_rtl_verification=ICARUS)
        predict = ms.zprobe.prediction_interval
        classify = ms.zprobe._classify
        with patch.object(ms.zprobe, 'prediction_interval', wraps=predict) as intervals:
            with patch.object(ms.zprobe, '_classify', wraps=classify) as scored:
                result = validate_receipt(evaluate(sealed(matrix)))
        self.assertEqual(pick(result, 'indistinguishable_fault_pairs', 'false_alarm_rate', 'missed_above_limit_trials'),
                         ('INCONCLUSIVE', 1, 0.0, 0))
        self.assertEqual(result['indistinguishable_candidates'], ['fault:0', 'fault:1'])
        self.assertEqual(intervals.call_count, 120 + 480)
        self.assertTrue(all(call.kwargs == {'limit': LIMIT} for call in intervals.call_args_list))

        full, _, _ = ms.zprobe._read_calibration(canonical_json(sealed(matrix)), limit=LIMIT)
        for (corner, rows), call in zip(full.items(), scored.call_args_list[-6:], strict=True):
            left, right = ([ms.zprobe._sample(point, corner)['disturbance_v'] for point in row['samples']]
                           for row in matrix['rows'] if row['corner'] == corner and row['fault_id'] in ('0', '1'))
            self.assertLess(max(left), min(right))
            self.assertGreater(rows['0']['disturbance_v']['upper'], rows['1']['disturbance_v']['lower'])
            self.assertEqual(call.args[1], rows)
            self.assertEqual(call.args[3:5], (0.0, LIMIT / 4))

        original_fold = scored.call_args_list[0].args[1]
        self.assertEqual(original_fold['0']['disturbance_v'],
                         predict([size / 1024 for size in (8.0625, 8.125, 8.1875)], limit=LIMIT))
        self.assertEqual({fault: band for fault, band in original_fold.items() if fault != '0'},
                         {fault: band for fault, band in full['tt'].items() if fault != '0'})
        matrix['rows'][0]['samples'][0] = sample(0, 'tt', 0, (200, 0, 0))
        with patch.object(ms.zprobe, '_classify', wraps=classify) as changed:
            outlier = evaluate(sealed(matrix))
        self.assertEqual(pick(outlier, 'unsupported_trials'), ('UNSUPPORTED', 1))
        self.assertEqual(changed.call_args_list[0].args[1], original_fold)
        self.assertNotEqual(changed.call_args_list[-6].args[1]['0'], full['tt']['0'])

    def test_package_only_overlap_requires_a_disturbance_gap(self):
        matrix = calibration(36)
        for row in matrix['rows']:
            fault = int(row['fault_id'])
            base_uv = 8072 if fault == 1 else 8000 + 2000 * fault
            row['samples'] = [sample(fault, row['corner'], seed, ((base_uv + 2 * seed) * 1024 / 1e6, 0, 0))
                              for seed in range(36)]
        evaluate = partial(ms.robustness_card, limit_v=0.004, sar_rtl_verification=ICARUS)
        result = evaluate(sealed(matrix))
        self.assertEqual(pick(result, 'indistinguishable_fault_pairs', 'above_limit_trials'),
                         ('INCONCLUSIVE', 1, 4320))
        self.assertEqual(result['indistinguishable_candidates'], ['fault:0', 'fault:1'])

        # A disturbance gap in one corner is enough, even with overlap in all other corners.
        separated = ((9000 + 2 * seed) * 1024 / 1e6 for seed in range(36))
        result = evaluate(refill(matrix, len(f0.CORNERS), *separated))
        self.assertEqual(pick(result, 'indistinguishable_fault_pairs'), ('PASS', 0))

    def test_loso_prediction_keeps_the_clean_probe_clear(self):
        matrix = calibration(36)
        for row in matrix['rows']:
            fault, corner = int(row['fault_id']), row['corner']
            sign = -1 if f0.CORNERS.index(corner) % 2 else 1
            for seed in range(36):
                half = sign * (4.25 + seed / 4) / 2
                terms = (half, half, 0) if fault == 0 else (18 + 2 * fault + seed / 128, 0, 0)
                row['samples'][seed] = sample(fault, corner, seed, terms)

        classify = ms.zprobe._classify
        replays = []

        def replay(receipt, profiles, opposing, lo, hi, limit):
            classify(receipt, profiles, opposing, lo, hi, limit)
            if lo == hi and limit < abs(lo) < 18/1024:  # Every held-out trial for fault 0.
                clean = dict(verdict='PASS', metrics={})
                classify(clean, profiles, opposing, 0.0, limit / 4, limit)
                band = profiles['0']['disturbance_v']
                inward = band['lower'] if lo > 0 else -band['upper']
                replays.append((clean['verdict'], inward))

        with patch.object(ms.zprobe, '_classify', side_effect=replay):
            result = ms.robustness_card(sealed(matrix), limit_v=LIMIT, sar_rtl_verification=ICARUS)
        self.assertEqual(len(replays), 216)
        self.assertEqual({verdict for verdict, _ in replays}, {'PASS'})
        self.assertEqual({bound for _, bound in replays}, {LIMIT})
        self.assertEqual(pick(result, 'above_limit_trials', 'ambiguous_cells', 'false_alarm_rate', 'detection_rate'),
                         ('INCONCLUSIVE', 4320, 6, 0.0, 1.0))

    def test_pass_requires_icarus_verification(self):
        evaluate = partial(ms.robustness_card, calibration(), limit_v=LIMIT, expected_seed_count=2)
        for summary in (None, sar.verify_all_codes()):
            result = validate_receipt(evaluate(sar_rtl_verification=summary))
            self.assertEqual((result['verdict'], result['indistinguishable_candidates']),
                             ('INCONCLUSIVE', ['python_model_only', 'rtl_silicon_parity']))
            self.assertIn('iverilog', result['next_best_probe']['measurement'])
        self.assertEqual(evaluate(sar_rtl_verification=ICARUS)['verdict'], 'PASS')
        bad_values = (dict(ICARUS, bits=float('nan')), dict(ICARUS, bits=object()), b'bad summary',
                      *(reduce(lambda inner, _: [inner], range(size), []) for size in (998, 100000)))
        # A seed count of 3 makes the calibration incomplete, so that card never reaches the SAR gate.
        for bad, (count, verdict) in product(bad_values, ((2, 'FAIL'), (3, 'UNSUPPORTED'))):
            result = validate_receipt(evaluate(sar_rtl_verification=bad, expected_seed_count=count))
            self.assertEqual((result['verdict'], result['sar_rtl_verification']), (verdict, 'refused: not finite JSON'))

    def test_classifier_not_failing_a_fault_is_a_miss(self):
        real = ms.zprobe._classify
        # Clean queries arrive as PASS and trials as UNSUPPORTED. Trials come before the six clean queries.
        def answer(word):
            return dict(side_effect=lambda row, *_: row.update(verdict=word) if row['verdict'] != 'PASS' else None)
        one = dict(side_effect=lambda *args: None if stub.call_count == 1 else real(*args))
        for count, mode in ((3, 'leave-one-seed-out'), (1, 'calibration-interval-replay')):
            total = 120 * count
            for behaviour, missed, unsupported, verdict in ((answer('PASS'), total, 0, 'FAIL'),
                (answer('UNSUPPORTED'), 0, total, 'UNSUPPORTED'), (answer('INCONCLUSIVE'), 0, 0, 'PASS'),
                (dict(return_value=None), 0, total, 'UNSUPPORTED'), (one, 0, 1, 'UNSUPPORTED')):
                with patch.object(ms.zprobe, '_classify', **behaviour) as stub:
                    result = ms.robustness_card(calibration(count), limit_v=LIMIT, expected_seed_count=count,
                                                sar_rtl_verification=ICARUS)
                self.assertEqual(pick(result, 'detection_rate', 'missed_above_limit_trials', 'unsupported_trials'),
                    (verdict, 1 - (missed + unsupported)/total, missed, unsupported))
                self.assertEqual((result['evaluation_mode'], stub.call_count), (mode, total + 6))

    def test_straddling_interval_and_integrity_failures(self):
        matrix = calibration(3)
        evaluate = partial(ms.robustness_card, limit_v=LIMIT, expected_seed_count=3)
        blind = sealed(dict(matrix, negative_controls=[dict(CONTROL, passed=False)]))
        for result in (evaluate(matrix, sar_rtl_verification={'passed': False}), evaluate(blind)):
            self.assertEqual(result['verdict'], 'FAIL')
        row = matrix['rows'][0]
        row['samples'][0] = sample(0, row['corner'], 0, (3, 0, 0))
        self.assertEqual(evaluate(matrix)['verdict'], 'FAIL')
        self.assertEqual(pick(evaluate(sealed(matrix)), 'ambiguous_cells'), ('INCONCLUSIVE', 1))
        # Opposing pathways cancel at zero, and the other seeds cover the clean probe's upper bound.
        row['samples'] = [sample(0, row['corner'], seed, terms)
                          for seed, terms in enumerate(((6, -6, 0), (1, 0, 0), (1, 0, 0)))]
        self.assertEqual(pick(evaluate(sealed(matrix)), 'false_alarm_rate'), ('FAIL', 1/6))

    def test_strict_summary_bytes_and_labels(self):
        matrix = calibration()
        evaluate = partial(ms.robustness_card, limit_v=LIMIT, expected_seed_count=2)
        good = sar.verify_all_codes()
        self.assertEqual(evaluate(matrix, sar_rtl_verification=dict(good, verified_by='icarus-verilog'))['verdict'], 'PASS')
        for bad in ({'passed': True}, sar.verify_all_codes(bits=4), dict(good, passed=1), dict(good, extra=0),
                    dict(good, codes_verified=7), dict(good, verified_by='assumed')):
            self.assertEqual(evaluate(matrix, sar_rtl_verification=bad)['verdict'], 'FAIL')
        underflow = canonical_json(matrix).replace(b'"000":0.0', b'"000":1e-999', 1)
        self.assertRegex(evaluate(underflow)['summary'], 'outside floating-point range')
        path = self.private()/'matrix.json'
        path.write_bytes(underflow)
        self.assertRaisesRegex(ValueError, 'floating-point range', evaluate, path)
        self.assertRaisesRegex(ValueError, 'harvest directory', evaluate, matrix, negative_controls=[CONTROL])
        swapped = calibration()
        first, second = swapped['rows'][:2]
        first['corner'], second['corner'] = second['corner'], first['corner']
        self.assertRegex(evaluate(sealed(swapped))['summary'], 'Calibration verification failed.*corner')
        matrix['rows'][0]['samples'][0]['fault_id'] = '7'
        self.assertRegex(evaluate(sealed(matrix))['summary'], 'Calibration verification failed.*fault_id differs')

    def test_no_above_limit_cell_is_never_a_pass(self):
        matrix = calibration(3)
        evaluate = partial(ms.robustness_card, limit_v=1.0, expected_seed_count=3)
        result = evaluate(matrix, sar_rtl_verification=sar.verify_all_codes())
        self.assertIs(validate_receipt(result), result)
        self.assertEqual(pick(result, 'above_limit_cells', 'above_limit_trials', 'distinct_fault_signatures'),
                         ('UNSUPPORTED', 0, 0, 20))
        self.assertIn('limit_v', result['summary'])
        self.assertFalse({'detection_rate', 'miss_rate'} & result['metrics'].keys())
        with patch.object(ms, '_negative_controls', return_value=[dict(CONTROL, observed='PASS', passed=False,
                                                                       control_id='x')]):
            broken = evaluate(matrix)
        failures = [evaluate(matrix, sar_rtl_verification={'passed': False}), broken]
        row = matrix['rows'][0]
        # The net is zero in the first seed, and its uncancelled magnitude exceeds 1 V.
        row['samples'] = [sample(0, row['corner'], seed, terms)
                          for seed, terms in enumerate(((600, -600, 0), (256, 0, 0), (256, 0, 0)))]
        alarm = evaluate(sealed(matrix))
        self.assertEqual(alarm['metrics']['false_alarm_rate'], 1/6)
        for result in (*failures, alarm):
            self.assertEqual(pick(result, 'above_limit_cells'), ('FAIL', 0))
            self.assertIs(validate_receipt(result), result)
        for sizes, verdict in (((256, 200, 200), 'UNSUPPORTED'), ((256, 256, 200), 'INCONCLUSIVE')):
            result = evaluate(refill(matrix, 0, *sizes), limit_v=220/1024)
            self.assertEqual(pick(result, 'above_limit_cells'), (verdict, 0))
            self.assertNotIn('miss_rate', result['metrics'])

    def test_missing_and_unexpected_seeds_and_missing_corner(self):
        matrix = calibration(36)
        rows = matrix['rows']
        for incomplete in ([dict(rows[0], samples=rows[0]['samples'][:-1]), *rows[1:]],
                           [dict(rows[0], samples=rows[0]['samples'][1:] + [dict(rows[0]['samples'][0], seed=36)]),
                            *rows[1:]], [row for row in rows if row['corner'] != 'ff_125c']):
            result = ms.robustness_card(sealed(dict(matrix, rows=incomplete)), limit_v=LIMIT)
            self.assertEqual(result['verdict'], 'UNSUPPORTED')

    def test_harvest_discovery_and_conflicts(self):
        root = self.private()
        a, b = root/'w03'/'run', root/'w04'/'run'
        for folder in (a, b):
            folder.mkdir(parents=True, mode=0o700)
        matrix = calibration(1)
        for index, row in enumerate(matrix['rows']):
            (a/f'{index}.json').write_bytes(canonical_json(row['samples'][0]))
        duplicate = b/'duplicate.json'
        duplicate.write_bytes((a/'0.json').read_bytes())
        self.assertEqual(len(ms.discover_calibration_samples(root)), 120)
        assembled = ms.assemble_calibration_matrix(root, seed_count=1, negative_controls=[CONTROL])
        self.assertEqual(ms.robustness_card(assembled, limit_v=LIMIT, expected_seed_count=1,
                                            sar_rtl_verification=ICARUS)['verdict'], 'PASS')
        for bad, message in ((dict(matrix['rows'][0]['samples'][0], extra=True), 'Conflicting'),
                             (b'{"seed":0,"seed":0}', 'duplicate key'), (b'{"seed":NaN}', 'NaN'),
                             (b'{"seed":1e999}', 'non-finite')):
            duplicate.write_bytes(bad if isinstance(bad, bytes) else canonical_json(bad))
            self.assertRaisesRegex(ValueError, message, ms.discover_calibration_samples, root)
        duplicate.unlink()
        duplicate.symlink_to(a/'0.json')
        self.assertRaisesRegex(ValueError, 'Unsafe path', ms.discover_calibration_samples, root)

    def test_receipt_publication(self):
        out = self.private()/'receipt.json'
        result = ms.write_receipt(out, calibration(), limit_v=LIMIT, expected_seed_count=2)
        self.assertEqual((out.read_bytes(), out.stat().st_mode & 0o777), (canonical_json(result), 0o600))
        self.assertRaises(FileExistsError, ms.publish, out, result)
        parent_link, file_link = out.with_name('directory'), out.with_name('file')
        parent_link.symlink_to(out.parent)
        file_link.symlink_to(out)
        for unsafe in (parent_link/'new.json', file_link):
            self.assertRaises(ValueError, ms.publish, unsafe, result)
        out.parent.chmod(0o755)
        self.assertRaisesRegex(ValueError, '0700', ms.publish, out.with_name('new.json'), result)

    def test_fracn_simulation_removes_waveform(self):
        Captured = type('Captured', (Exception,), {})  # compare() raises it, which ends verify() after one trace.
        root, wave = self.private(), functional.Stimulus()
        for index, (stage_error, read_error) in enumerate(((None, None), (None, AssertionError('read')),
                                                           (RuntimeError('stage'), None))):
            work = root/str(index)
            work.mkdir()

            def stage(name, *_, error=stage_error):
                (work/'functional'/(name+'.vcd')).write_text('wave')
                if error:
                    raise error

            def read(path, cycles, error=read_error):
                self.assertEqual(path.read_text(), 'wave')
                if error:
                    raise error
                return {}
            with patch.object(functional, 'Runner', return_value=SimpleNamespace(stage=stage)), \
                    patch.object(functional, 'samples', read), patch.object(functional, 'executable', str), \
                    patch.object(functional, 'compare', side_effect=Captured), \
                    self.assertRaises(type(stage_error or read_error or Captured())):
                functional.verify(work, work/'a.v', work/'b.v', work/'c.lib', work/'d.v', 1)
            self.assertTrue((work/'functional/rtl.ys').is_file())
            self.assertEqual(list(work.rglob('*.vcd')), [])

    @unittest.skipIf(shutil.which('iverilog') is None, 'Requires Icarus Verilog')
    def test_live_verilog_cycle_parity(self):
        root = self.private()
        dut, bench, executable = root/'dut.v', root/'bench.v', root/'run'
        sar.write_sar_ctrl_verilog(dut)
        lines = ['module bench; reg clk=0, rst_n=0, start=0; reg [9:0] target=0;',
                 'wire track, eval, done; wire [9:0] code, hi, lo;',
                 'zpdk45_sar10_ctrl dut(clk, rst_n, start, target >= hi, track, eval, done, code, hi, lo);',
                 'always #5 clk=~clk; initial begin']
        expected = []
        for target, reset in [(code, None) for code in (0, 1, 341, 511, 512, 682, 1023)] + [(682, 4)]:
            for cycle, (state, *pins) in enumerate(sar.simulate_sar_conversion(target, reset_at_cycle=reset)['trace']):
                if cycle == 0 and expected:
                    continue
                lines += [f'@(negedge clk); rst_n={int(cycle not in (0, reset))}; start={int(cycle == 1)}; target={target};',
                          '@(posedge clk); #1; $display("%d %d %d %d %d %d", dut.state, track, eval, done, hi, lo);']
                expected.append([('IDLE', 'SAMPLE', 'TRIAL', 'DONE').index(state), *pins])
        bench.write_text('\n'.join([*lines, '$finish; end endmodule\n']), encoding='ascii')
        subprocess.run(['iverilog', '-g2001', '-s', 'bench', '-o', executable, dut, bench], check=True, timeout=30)
        result = subprocess.run(['vvp', executable], text=True, capture_output=True, check=True, timeout=30)
        self.assertEqual([list(map(int, line.split())) for line in result.stdout.splitlines()
                          if line.split() and line.split()[0].isdigit()], expected)
