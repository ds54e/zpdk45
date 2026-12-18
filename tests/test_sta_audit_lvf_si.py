# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The sta-audit probe judges collected lvf_tables and mode_stats receipts, failing closed."""
import contextlib
import copy
import gzip as _gzip
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest

from checks.evidence_schema import validate_receipt
from checks.probes import sta_audit as probe


def control(name, expected, observed):
    return {'control_id': name, 'expected': expected, 'observed': observed, 'passed': True}


def collected(domain, controls, **body):
    return {'schema_version': 1, 'case_id': f'collected-{domain}', 'domain': domain, 'verdict': 'PASS',
            'negative_controls': controls, **body}


ARC = 'CLK_Q_uncond_fall:s20:l128'
LVF = collected('digital', [
    control('zero_variation_sigma_zero', '<=1e-6 ps', 0.0),
    control('pmos_spatial_sign_ss_correlated', 'slower_at_+20mV', True),
    control('mulu0_mobility_sensitivity', 'slower_at_mulu0=0.85', 3.4001),
], lvf_tables={ARC: dict(delay_mean_ps=647.2854, delay_sigma_ps=231.5749, early_sigma_ps=102.4716,
                         late_sigma_ps=203.5943, slew_mean_ps=926.3317, slew_sigma_ps=355.5359)},
    metrics=dict(mulu0_0p85_delta_ps=3.4001, n_plan_cases=18, n_runs=576, n_samples=32, wall_seconds=1565.706,
                 waveform_bytes_retained=0, zero_var_sigma_ps=0.0))
MODES = {name: dict(mean=mean, sigma=sigma, slew_mean_ps=slew) for name, mean, sigma, slew in (
    ('anti_phase_worst', 101.3622, 2.34, 114.4025), ('glitch_victim_quiet', 74.075, 1.3931, 0.0),
    ('in_phase_assist', 41.459, 0.4415, 62.2992), ('quiet_ref', 62.2471, 1.1146, 107.7115),
    ('skew_m20ps', 95.3088, 2.3068, 109.6904), ('skew_p20ps', 104.5054, 2.3924, 151.0012))}
SI = collected('physical', [control('zero_cc_identical_delay', '<=1e-3 ps', 1.9e-05),
    control('si_miller_monotonicity', 'anti>quiet>in_phase', True),], cc_scale=1.0, mode_stats=MODES,
    metrics=dict(anti_phase_delay_ps=101.3622, glitch_peak_mv=74.075, in_phase_delay_ps=41.459, quiet_delay_ps=62.2471,
    si_assist_ps=20.7881, si_pushout_ps=39.1151, wall_seconds=2.254, zero_cc_ctrl_diff_ps=1.9e-05))
ROW = dict(early_sigma_ps=1.0, late_sigma_ps=1.2, delay_sigma_ps=5.0, zero_variation_sigma_ps=0.0,
           pmos_polarity_ps_per_sigma=0.8, stage_sigma_ps=[3.0, 4.0])
ROW_CONTROLS = [control('zero_variation', '<=1e-6 ps', 0.0), control('pmos_polarity_inverted', 'FAIL', 'FAIL')]
ROWS = {'rows': [ROW], 'metrics': {}, 'negative_controls': ROW_CONTROLS}

# gzip+coexisting fixture: coexisting rows+lvf_tables, no early/late sigma, '> 0 ps' direction
_LVF_COEXIST = dict(delay_mean_ps=312.5, delay_sigma_ps=48.3, slew_mean_ps=410.2, slew_sigma_ps=72.1,
                    load_ff=16.0, slew_ps=20.0, n_samples=24)
LVF_COEXIST_ARC = 'CLK_Q_uncond_rise:s20:l16'
LVF_COEXIST = collected('digital', [control('zero_variation_sigma_zero', '<= 1e-6 ps', 0.0),
    control('pmos_spatial_sign_ss_correlated', '> 0 ps', 7.8889),
    control('mulu0_mobility_sensitivity', '> 0 ps', 4.2001),
    ], lvf_tables={LVF_COEXIST_ARC: _LVF_COEXIST}, rows=[dict(arc_key=LVF_COEXIST_ARC, **_LVF_COEXIST)],
    metrics=dict(n_runs=320, n_samples=24, wall_seconds=301.5, waveform_bytes_retained=0, zero_var_sigma_ps=0.0))
# alternative direction text: 'slower_baseline_at_...' variant
LVF_ALT_DIR = collected('digital', [
    control('zero_variation_sigma_zero', '<=1e-6 ps', 0.0),
    control('pmos_spatial_sign_ss_correlated', 'slower_baseline_at_+20mV', True),
    control('mulu0_mobility_sensitivity', 'slower_baseline_at_mulu0=0.85', 2.9),
], lvf_tables={ARC: LVF['lvf_tables'][ARC]},
   metrics=dict(n_runs=576, n_samples=32, wall_seconds=1500.0, waveform_bytes_retained=0, zero_var_sigma_ps=0.0))
# Two distinct 7-lane SI receipts with explicit case_ids
SI4 = collected('physical', [
    control('zero_cc_identical_delay', '<=1e-3 ps', 2.1e-05),
    control('si_miller_monotonicity', 'anti>quiet>in_phase', True),
], case_id='si7-metal4_l500_ff-cc100', cc_scale=1.0,
   mode_stats={n: dict(mean=m, sigma=0.5, slew_mean_ps=50.0) for n, m in (
       ('anti_phase_worst', 180.0), ('quiet_ref', 100.0), ('in_phase_assist', 60.0), ('glitch_victim_quiet', 80.0))},
   metrics=dict(n_runs=90, n_samples=18, wall_seconds=3.0, waveform_bytes_retained=0, zero_cc_ctrl_diff_ps=2.1e-05))
SI5 = collected('physical', [control('zero_cc_identical_delay', '<=1e-3 ps', 3.5e-06),
    control('si_miller_monotonicity', 'anti>quiet>in_phase', True),], case_id='si7-metal5_l150_ss-cc100',
    cc_scale=1.0, mode_stats={n: dict(mean=m, sigma=0.3, slew_mean_ps=30.0) for n, m in (
    ('anti_phase_worst', 95.0), ('quiet_ref', 55.0), ('in_phase_assist', 25.0), ('glitch_victim_quiet', 40.0))},
    metrics=dict(n_runs=72, n_samples=16, wall_seconds=2.1, waveform_bytes_retained=0, zero_cc_ctrl_diff_ps=3.5e-06))


CONSTRAINT_ARC = 'CLK_D_hold_rising_uncond_fall:dx20:ck20'
CONSTRAINT_LVF = collected('digital', [
    control('zero_variation_sigma_zero', '<=1e-6 ps', 0.0),
    control('pmos_spatial_sign_ss_correlated', 'slower_at_+20mV', True),
], lvf_constraint_tables={CONSTRAINT_ARC: dict(
    baseline_delay_mean_ps=82.6458, baseline_delay_sigma_ps=16.0155,
    constraint_mean_ps=-7.125, constraint_sigma_ps=2.3058,
    early_sigma_ps=1.4717, late_sigma_ps=1.6788)},
   metrics=dict(n_runs=124, n_samples=32, wall_seconds=800.0, waveform_bytes_retained=0, zero_var_sigma_ps=0.0))


def single_edits(path, changes):
    return [[(*path, key, value)] for key, value in changes]


def signed(receipt):
    """Add the digest as the producers do: compact sorted-key JSON of the body, with no final newline."""
    body = json.dumps(receipt, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return dict(receipt, sha256=hashlib.sha256(body.encode('utf-8')).hexdigest())


class CollectedReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='sta-collected-test-')))

    def full_result(self, kind, base, *edits, gz=False):
        """Apply edits, write as JSON (or gzip JSON), run the probe, return the full output record."""
        data = copy.deepcopy(base)
        for *keys, last, value in edits:
            node = data
            for key in keys:
                node = node[key]
            if value is None:
                del node[last]
            else:
                node[last] = value
        suffix, text = ('.json.gz' if gz else '.json'), re.sub(r'"raw:([^"]*)"', r'\1', json.dumps(data))
        path = self.tmp / f'receipt{suffix}'
        path.write_bytes(_gzip.compress(text.encode('utf-8'))) if gz else path.write_text(text, encoding='utf-8')
        code, record = self.run_table(kind, path)
        self.assertEqual(validate_receipt(record), record)
        self.assertEqual(code, {'PASS': 0, 'FAIL': 1, 'UNSUPPORTED': 2}[record['verdict']])
        self.assertEqual(record['metrics']['waveform_bytes_retained'], 0)
        return record

    def file_verdict(self, data, name, kind='lvf'):
        return self.run_table(kind, self.receipt_file(name, data))[1]['verdict']

    def receipt_file(self, name, data):
        path = self.tmp / name
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def check_distinct_ids(self, first, second, *keys):
        for key in keys:
            self.assertNotEqual(first.get(key), second.get(key), key)

    def edits(self, verdict, kind, base, *cases):
        self.expect(verdict, kind, base, cases)

    def run_table(self, kind, path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = probe.main([f'--{kind}-table', str(path)])
        return code, json.loads(out.getvalue())

    def verdict(self, kind, base, *edits):
        """Apply (key, ..., key, value) edits to a copy of base; None removes the entry, 'raw:N' writes the number N."""
        return self.full_result(kind, base, *edits)['verdict']

    def expect(self, verdict, kind, base, cases):
        for edits in cases:
            with self.subTest(kind=kind, edits=edits):
                self.assertEqual(self.verdict(kind, base, *edits), verdict)

    def control_edits(self, verdict, kind, base, index, *changes):
        self.expect(verdict, kind, base, single_edits(('negative_controls', index), changes))

    def test_collected_receipts_pass(self):
        entry = LVF['lvf_tables'][ARC]
        self.expect('PASS', 'lvf', LVF, [
            [], [('lvf_tables', {'A_Y_rise:s20:l16': entry}), ('negative_controls', 2, None)],  # combinational
            [('negative_controls', 0, 'expected', '<= 1e-6 ps')]])
        self.expect('PASS', 'si', SI, [[], [('mode_stats', 'skew_m20ps', None), ('mode_stats', 'skew_p20ps', None)],
            [('negative_controls', 0, 'expected', '<= 1e-3 ps')]])

    def test_collected_combinational_delay_crosses_zero(self):
        arc = 'A_Y_uncond_fall:s160:l0.1'
        entry = dict(arc_key=arc, cell='INV_X1', pin='Y', related_pin='A', edge='fall', slew_ps=160.0, load_ff=0.1,
                     n_samples=32, delay_mean_ps=-12.5, delay_sigma_ps=0.4, slew_mean_ps=12.0, slew_sigma_ps=0.8)
        direction = control('pmos_spatial_sign_ss_correlated', 'both_edges_slower_at_+20mV', True)
        combinational = dict(LVF, case_id='lvf-combinational-inverter', lvf_tables={arc: entry},
                             negative_controls=[LVF['negative_controls'][0], direction])
        self.assertEqual(probe.check_lvf_tables(combinational['lvf_tables'], combinational['metrics']), 1)
        # The same entry passes both collected formats, as do the sequential delay and constraint receipts.
        coexisting = dict(combinational, rows=[entry.copy()])
        for base in (combinational, coexisting, LVF_COEXIST, CONSTRAINT_LVF):
            with self.subTest(case=base['case_id'], rows='rows' in base):
                result = self.full_result('lvf', signed(base), gz=True)
                self.assertEqual((result['verdict'], result['metrics']['lvf_rows'], result['source_case_id']),
                                 ('PASS', 1, base['case_id']))
                self.assertTrue(all(c['passed'] for c in result['negative_controls']))
        for mean in (-500.0, -100.0, -20.0, 0.0, 1.2):
            self.expect('PASS', 'lvf', combinational, [[('lvf_tables', arc, 'delay_mean_ps', mean)]])
        for malformed in (123, None, []):
            with self.subTest(entry=malformed), self.assertRaisesRegex(probe.AuditError, 'not an object'):
                probe.check_lvf_tables({arc: malformed}, combinational['metrics'])
            self.expect('FAIL', 'lvf', combinational, [[('lvf_tables', {arc: malformed})]])
        sides = (('rows', 0), ('lvf_tables', arc))
        self.expect('FAIL', 'lvf', coexisting, [[(*sides[0], 'delay_mean_ps', 1.2)]])
        for field, values in (('delay_mean_ps', (-500.001, -1e6, -1e9, float('nan'), float('inf'), -float('inf'))),
                              ('delay_sigma_ps', (0, -0.1)), ('slew_mean_ps', (0, -0.1)),
                              ('slew_sigma_ps', (0, -0.1)), ('early_sigma_ps', (-0.1,)), ('late_sigma_ps', (-0.1,))):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(probe.AuditError, field):
                    probe.check_lvf_tables({arc: dict(entry, **{field: value})}, combinational['metrics'])
                self.expect('FAIL', 'lvf', combinational, [[(*sides[1], field, value)]])
        self.expect('PASS', 'lvf', combinational,
                    [[(*sides[1], field, 0) for field in ('early_sigma_ps', 'late_sigma_ps')]])
        self.expect('FAIL', 'lvf', combinational, [[('metrics', 'zero_var_sigma_ps', 2e-6)],
                                                   [('negative_controls', 0, 'observed', 2e-6)],
                                                   [('negative_controls', 1, 'observed', False)]])

    def test_collected_lvf_batch_covers_combinational_and_sequential_directions(self):
        comb = dict(LVF, lvf_tables={'A_Y_fall:s160:l0.1': dict(LVF['lvf_tables'][ARC], delay_mean_ps=-12.5)},
                    negative_controls=[LVF['negative_controls'][0],
                                       control('pmos_spatial_sign_ss_correlated', 'both_edges_slower_at_+20mV', True)])
        cases = [comb] * 71 + [LVF, LVF_ALT_DIR] * 17 + [CONSTRAINT_LVF]
        for index, base in enumerate(cases):
            case = dict(base, case_id=f'lvf-sample-{index}')
            with self.subTest(case=case['case_id']):
                result = self.full_result('lvf', signed(case))
                self.assertEqual((result['verdict'], result['metrics']['lvf_rows']), ('PASS', 1))

    def test_lvf_mutations_fail(self):
        zero, pmos, mobility = (('negative_controls', index) for index in range(3))
        cases = [[(*zero, 'observed', value)] for value in (2e-6, -1e-9, True, '0')]
        cases += [[(*zero, 'expected', value)] for value in (
            '<=1e-2 ps', '<=100 ps', '<=1e-6', '<=1e-6 ns', '<1e-6 ps', '<=1e-6 ps or more', '<=1e999 ps', 0.0, 'FAIL')]
        cases += [[(*pmos, key, value)] for key, value in (
            ('observed', False), ('observed', 1), ('passed', False), ('expected', 'anything'))]
        cases += [[(*pmos, 'expected', 'FAIL'), (*pmos, 'observed', 'FAIL')]]
        cases += [[(*mobility, key, value)] for key, value in (('observed', -0.5), ('observed', 0), ('passed', False))]
        cases += [[('lvf_tables', ARC, key, value)] for key, value in (
            ('delay_sigma_ps', 0), ('delay_sigma_ps', -1.0), ('delay_mean_ps', float('nan')), ('early_sigma_ps', -0.1),
            ('late_sigma_ps', -0.1), ('slew_mean_ps', -1), ('slew_sigma_ps', float('nan')), ('slew_sigma_ps', None))]
        cases += [[('metrics', 'zero_var_sigma_ps', value)] for value in (2e-6, -1e-9, None)]
        cases += [[('metrics', 'waveform_bytes_retained', 8)], [('verdict', None)], [('schema_version', None)],
                  [('schema_version', None), ('case_id', None)], [('lvf_tables', [])], [('rows', [{}])]]
        self.expect('FAIL', 'lvf', LVF, cases)

    def test_si_mutations_fail(self):
        modes = (('anti_phase_worst', 62.2471), ('anti_phase_worst', 50.0), ('in_phase_assist', 62.2471),
                 ('in_phase_assist', 70.0), ('in_phase_assist', 0), ('glitch_victim_quiet', -1.0))
        metrics = ('si_pushout_ps', 'si_assist_ps', 'anti_phase_delay_ps', 'quiet_delay_ps', 'in_phase_delay_ps')
        self.control_edits('FAIL', 'si', SI, 0, ('observed', 2e-3), ('observed', -1e-9), ('passed', False),
                           ('expected', '<=1 ps'), ('expected', '<=10 ps'), ('expected', 'anything'))
        self.control_edits('FAIL', 'si', SI, 1, ('observed', False), ('passed', False), ('expected', 'anything'))
        # Drop the reported metrics to exercise the ordering of the mode means directly.
        self.expect('FAIL', 'si', SI, [
            *([('metrics', {}), ('mode_stats', mode, 'mean', value)] for mode, value in modes),
            *single_edits(('mode_stats', 'skew_p20ps'), [('sigma', -1.0), ('slew_mean_ps', -1.0)]),
            *single_edits(('mode_stats',), [('quiet_ref', None), ('glitch_victim_quiet', None)]),
            *single_edits(('metrics',), [(key, SI['metrics'][key] + 0.01) for key in metrics]),
            *single_edits(('metrics',), [('zero_cc_ctrl_diff_ps', n) for n in (2e-3, -1e-9)])])

    def test_missing_evidence_is_unsupported(self):
        for kind, base, key in (('lvf', LVF, 'lvf_tables'), ('si', SI, 'mode_stats')):
            self.expect('UNSUPPORTED', kind, base, [[(key, {})], [(key, {}), ('rows', [])],
                [('negative_controls', 0, None)], [('negative_controls', 1, None)],
                [('negative_controls', [])], [('verdict', 'UNSUPPORTED'), ('levers', ['rerun'])]])
        # The other table option does not take this receipt: there it is an incomplete rows receipt.
        self.expect('FAIL', 'si', LVF, [[]])

    def test_limits_are_compared_as_written(self):
        """No binary rounding: each side of both canonical limits, in the stated limit and in the measured value."""
        zero = ('negative_controls', 0)
        for kind, base, cap, same, above, metric in (('lvf', LVF, '1e-6', '0.000001', '0.00000100000000000000001',
            'zero_var_sigma_ps'), ('si', SI, '1e-3', '0.001', '0.00100000000000000001', 'zero_cc_ctrl_diff_ps')):
            self.expect('PASS', kind, base, [*([(*zero, 'expected', f'<={bound} ps'), (*zero, 'observed', 0)]
                for bound in (cap, same, '0', '1e-400')),
                [(*zero, 'observed', f'raw:{cap}'), ('metrics', metric, f'raw:{cap}')]])
            self.expect('FAIL', kind, base, [*([(*zero, 'expected', f'<={bound} ps'), (*zero, 'observed', 0)]
                for bound in (above, f'1.00000000000000001e{cap[2:]}', '-1e-400', '1e-999999999999999999999')),
                *([(*zero, 'observed', f'raw:{value}')] for value in (above, '-1e-400')),
                [(*zero, 'expected', '<=1e-400 ps'), (*zero, 'observed', 'raw:1e-399')],
                *([('metrics', metric, f'raw:{value}')] for value in (above, '-1e-400', '1e-999999999999999999999'))])
        self.expect('FAIL', 'lvf', LVF, [[('lvf_tables', ARC, 'early_sigma_ps', 'raw:-1e-400')],
            [('metrics', 'waveform_bytes_retained', 'raw:1e-400')], [('metrics', 'n_samples', 'raw:1e-400')]])
        # The 1e-3 ps consistency tolerance is inclusive (101.3622 - 62.2471 = 39.1151) and differences are exact.
        tail = '0' * 27 + '1'
        for key, edge in (('si_pushout_ps', '39.1161'), ('si_assist_ps', '20.7891'), ('quiet_delay_ps', '62.2481')):
            for suffix, verdict in (('', 'PASS'), (tail, 'FAIL')):
                self.edits(verdict, 'si', SI, [('metrics', key, f'raw:{edge}{suffix}')])
        longer = ('mode_stats', 'anti_phase_worst', 'mean', f'raw:101.3622{tail}')
        self.expect('PASS', 'si', SI, [[longer, ('metrics', 'si_pushout_ps', 'raw:39.1161')]])
        self.expect('FAIL', 'si', SI, [[longer, ('metrics', 'si_pushout_ps', 'raw:39.1141')]])

    def test_recorded_sample_and_run_counts(self):
        spans = [('PASS', 32, 32), ('PASS', 1, 5), ('UNSUPPORTED', 0, 0), ('UNSUPPORTED', 0, 5), ('FAIL', -1, 5),
                 ('FAIL', -5, -1), ('FAIL', 5, 1), ('FAIL', 5, 0), ('FAIL', 'raw:1e-400', 5), ('FAIL', 32), ('FAIL',)]
        for kind, base in (('lvf', LVF), ('si', SI), ('lvf', ROWS)):
            for key in ('n_samples', 'n_runs'):
                for verdict, count in (('PASS', 1), ('UNSUPPORTED', 0), ('FAIL', -1)):
                    self.edits(verdict, kind, base, [('metrics', key, count)])
                for verdict, *bounds in spans if base is ROWS else [('FAIL', 32, 32)]:
                    self.edits(verdict, kind, base, [('metrics', key, dict(zip(('lower', 'upper'), bounds)))])
        # A failure outranks a zero count, and a negative count outranks an empty table.
        self.expect('FAIL', 'si', SI, [[('metrics', 'n_runs', 0), ('metrics', 'quiet_delay_ps', 1.0)]])
        for kind, base, key in (('lvf', LVF, 'lvf_tables'), ('si', SI, 'mode_stats')):
            self.expect('FAIL', kind, base, [[(key, {}), ('metrics', 'n_samples', -1)]])

    def test_rows_receipts_keep_their_control_forms(self):
        """Collected identifiers are ordinary extra controls in a rows receipt: numbers, intervals, verdict words."""
        names = [c['control_id'] for c in LVF['negative_controls'] + SI['negative_controls']]
        for expected, observed in ((3.4, 3.4), ({'lower': 0, 'upper': 5}, 3.4), ('FAIL', 'FAIL')):
            extra = [control(name, expected, observed) for name in names]
            self.expect('PASS', 'lvf', ROWS, [[('negative_controls', ROW_CONTROLS + extra)]])
            # They never stand in for the required rows controls.
            self.expect('UNSUPPORTED', 'lvf', ROWS, [[('negative_controls', extra)]])
        # Collected text belongs to collected receipts: in a rows receipt only zero_variation takes a "<=... ps" limit.
        self.expect('FAIL', 'lvf', ROWS, [[('negative_controls', ROW_CONTROLS + [item])]
                                          for item in LVF['negative_controls'] + SI['negative_controls']])

    def test_rows_receipts_take_the_unit_limit_but_keep_their_required_controls(self):
        self.expect('PASS', 'lvf', ROWS, [[]])
        self.control_edits('FAIL', 'lvf', ROWS, 0, ('expected', '<=100 ps'), ('observed', 2e-6),
                           ('expected', '<=0.00000100000000000000001 ps'), ('passed', False))
        self.expect('UNSUPPORTED', 'lvf', ROWS, [[('negative_controls', 1, None)]])

    def test_harvested_receipt_forms(self):
        # Alternative direction text, plus coexisting rows and tables with no early/late sigma.
        self.expect('PASS', 'lvf', LVF_ALT_DIR, [[]])
        r = self.full_result('lvf', LVF_COEXIST, gz=True)
        self.assertEqual(r['verdict'], 'PASS')
        self.assertEqual(r.get('source_case_id'), LVF_COEXIST['case_id'])
        self.assertIn('source_sha256', r)
        self.expect('PASS', 'lvf', LVF_COEXIST, [[]])
        self.edits('FAIL', 'lvf', LVF_COEXIST, [('rows', 0, 'delay_mean_ps', 999.0)],
                   [('rows', 0, 'arc_key', 'unknown_arc')], [('negative_controls', 1, 'observed', 0.0)])
        # A corrupt gzip header is rejected before the receipt body is read.
        corrupt = self.tmp / 'corrupt.json.gz'
        corrupt.write_bytes(b'\x1f\x8b' + b'X' * 20)
        self.assertEqual(self.run_table('lvf', corrupt)[1]['verdict'], 'FAIL')

        # (c) Two distinct SI receipts -> distinct case_id, source_case_id, source_sha256, JSON bytes
        r4, r5 = (self.full_result('si', base) for base in (SI4, SI5))
        for record in (r4, r5):
            self.assertEqual(record['verdict'], 'PASS')
        self.check_distinct_ids(r4, r5, 'case_id', 'source_case_id', 'source_sha256')
        self.assertNotEqual(json.dumps(r4, sort_keys=True), json.dumps(r5, sort_keys=True))

    def test_corrupt_and_contradictory_receipts(self):
        # A corrupt DEFLATE block raises a different decompressor error.
        corrupt = bytearray(_gzip.compress(json.dumps(LVF_COEXIST).encode('utf-8')))
        corrupt[10] |= 0x06
        corrupt_path = self.tmp / 'deflate_corrupt.json.gz'
        corrupt_path.write_bytes(bytes(corrupt))
        for path in (corrupt_path, self.receipt_file('plain.json.gz', LVF_COEXIST)):
            with self.subTest(path=path.name):
                code, record = self.run_table('lvf', path)
                self.assertEqual(record['verdict'], 'FAIL')
                self.assertEqual(code, 1)

        # Two rows use the same key even though there are two table entries.
        dup_base = copy.deepcopy(LVF_COEXIST)
        dup_base['lvf_tables']['CLK_Q_uncond_rise:s40:l64_b'] = dict(_LVF_COEXIST)
        dup_base['rows'] = [dict(arc_key=LVF_COEXIST_ARC, **_LVF_COEXIST) for _ in range(2)]
        self.assertEqual(self.file_verdict(dup_base, 'dup.json'), 'FAIL')
        # A missing mean or negative row-only early sigma is invalid.
        self.expect('FAIL', 'lvf', LVF_COEXIST, [[('rows', 0, 'delay_mean_ps', None)],
                                                [('rows', 0, 'early_sigma_ps', -0.1)]])

        # (d) same producer case_id, different content -> distinct output case_id and source_sha256
        r_a = self.full_result('si', SI4)
        si4_mod = copy.deepcopy(SI4)
        for mode, value in (('anti_phase_worst', 185.0), ('in_phase_assist', 55.0)):
            si4_mod['mode_stats'][mode]['mean'] = value
        si4_mod['metrics'].update(anti_phase_delay_ps=185.0, si_pushout_ps=85.0,
                                  in_phase_delay_ps=55.0, si_assist_ps=45.0)
        _, r_b = self.run_table('si', self.receipt_file('si4_mod.json', si4_mod))
        self.assertEqual(r_a.get('source_case_id'), r_b.get('source_case_id'))
        self.check_distinct_ids(r_a, r_b, 'source_sha256', 'case_id')

    def test_arc_values_in_rows_and_tables(self):
        row, entry = ('rows', 0), ('lvf_tables', LVF_COEXIST_ARC)
        both = lambda key, value: [(*row, key, value), (*entry, key, value)]
        self.expect('PASS', 'lvf', LVF_COEXIST, [
            [], both('n_samples', None), both('load_ff', None),  # older receipts omit these fields
            [(*row, 'n_samples', None)], [(*entry, 'slew_ps', None)],
            both('early_sigma_ps', 1.0)])
        self.expect('FAIL', 'lvf', LVF_COEXIST, [[(*row, 'load_ff', 64.0)], [(*row, 'slew_ps', 80.0)],
            [(*row, 'n_samples', 0)], [(*row, 'n_samples', 8), (*entry, 'n_samples', 16)], both('n_samples', -1),
            [(*row, 'delay_sigma_ps', True), (*entry, 'delay_sigma_ps', 1.0)], [(*row, 'early_sigma_ps', 'raw:null')],
            [(*entry, 'late_sigma_ps', 'raw:null')], both('early_sigma_ps', 'raw:null'), [(*row, 'late_sigma_ps', 1.0)],
            *(both(key, value) for key in ('early_sigma_ps', 'late_sigma_ps') for value in (True, -0.1)),
            *([(*side, key, value)] for side in (row, entry) for key in ('load_ff', 'slew_ps', 'n_samples')
            for value in (True, 'raw:null', 'raw:-1', '24', 'raw:NaN')),
            both('n_samples', 24.0), both('load_ff', 'raw:-1e-400')])
        self.expect('UNSUPPORTED', 'lvf', LVF_COEXIST, [
            both('n_samples', 0), [(*row, 'n_samples', 0), (*entry, 'n_samples', None)]])
        # Without the other form: a table-only and a rows-only receipt judge their arcs in the same way.
        for base, arc in ((LVF, ('lvf_tables', ARC)), (CONSTRAINT_LVF, ('lvf_constraint_tables', CONSTRAINT_ARC)),
                          (ROWS, ('rows', 0))):
            self.expect('PASS', 'lvf', base, [[(*arc, 'n_samples', 24)]])
            self.expect('UNSUPPORTED', 'lvf', base, [[(*arc, 'n_samples', 0)]])
            self.expect('FAIL', 'lvf', base, [[(*arc, 'n_samples', -1)], [(*arc, 'n_samples', True)],
                                              [(*arc, 'load_ff', 'raw:null')], [(*arc, 'slew_ps', -1.0)]])
        # One unsampled arc among sampled ones is enough; an invalid value elsewhere still outranks it.
        two = copy.deepcopy(LVF)
        entry = LVF['lvf_tables'][ARC]
        two['lvf_tables'] = {'a': dict(entry, n_samples=32), 'b': dict(entry, n_samples=0)}
        self.expect('UNSUPPORTED', 'lvf', two, [[]])
        self.expect('FAIL', 'lvf', two, [[('lvf_tables', 'a', 'n_samples', -1)]])

    def test_arc_identities_in_rows_and_tables(self):
        """Matching numbers are not enough: both forms must name the same edge and pin for an arc."""
        arcs = {f'a0_A_{edge[0]}': dict(_LVF_COEXIST, edge=edge, pin='A', delay_mean_ps=delay)
                for edge, delay in (('rise', 201.4), ('fall', 115.1))}
        base = dict(LVF_COEXIST, lvf_tables=arcs, rows=[dict(entry, arc_key=arc) for arc, entry in arcs.items()])
        sides = (('rows', 0), ('lvf_tables', 'a0_A_r'))
        self.expect('PASS', 'lvf', base, [[], *([(*side, key, None)] for side in sides for key in ('edge', 'pin'))])
        self.expect('FAIL', 'lvf', base, [[('rows', 0, 'edge', 'fall'), ('rows', 1, 'edge', 'rise')]])
        self.expect('FAIL', 'lvf', base, [
            *([(*side, key, value)] for side in sides for key, value in (('edge', 'fall'), ('pin', 'B'))),
            *([(*side, key, value) for side in sides] for key in ('related_pin', 'cell') for value in ('', True)),
            *([(*sides[0], key, 'X'), (*sides[1], key, 'Y')] for key in ('related_pin', 'cell'))])
        # An invalid value fails on one side too, and also when both sides agree on it.
        for value in ('raw:null', True, '', 1):
            for key in ('edge', 'pin'):
                self.expect('FAIL', 'lvf', base, [*([(*side, key, value)] for side in sides),
                    [(*side, key, value) for side in sides], [(*sides[0], key, value), (*sides[1], key, None)]])
        self.expect('FAIL', 'lvf', base, [[(*side, 'edge', 'sideways') for side in sides]])

    def test_entry_keys_and_shared_fields(self):
        """An entry's own arc_key must be its table key, and no field recorded on both sides may differ."""
        a, b = 'a0_A_r_s20_l16', 'a0_A_f_s20_l16'
        arcs = {a: dict(_LVF_COEXIST, arc_key=a), b: dict(_LVF_COEXIST, arc_key=b, delay_mean_ps=115.1)}
        base = dict(LVF_COEXIST, lvf_tables=arcs, rows=[dict(entry) for entry in arcs.values()])
        own = [('lvf_tables', arc, 'arc_key') for arc in (a, b)]
        swap = [(*own[0], b), (*own[1], a)]
        omit = [(*path, None) for path in own]
        table_only = {key: value for key, value in base.items() if key != 'rows'}
        for form in (base, table_only):
            self.expect('PASS', 'lvf', form, [[], omit, omit[:1]])
            wrong = ([(*own[0], value)] for value in (b, 'x', '', 1, True, 'raw:null'))
            self.expect('FAIL', 'lvf', form, [swap, *wrong])
        self.expect('FAIL', 'lvf', dict(table_only, lvf_tables={'': dict(arcs[a], arc_key='')}), [[]])
        entry = ('lvf_constraint_tables', CONSTRAINT_ARC, 'arc_key')
        self.expect('PASS', 'lvf', CONSTRAINT_LVF, [[(*entry, CONSTRAINT_ARC)]])
        self.expect('FAIL', 'lvf', CONSTRAINT_LVF, [[(*entry, value)] for value in (a, '', 1)])
        # Any other shared field, here one that the probe does not otherwise read.
        sides = (('rows', 0, 'extra'), ('lvf_tables', a, 'extra'))
        pair = lambda x, y: [(*sides[0], x), (*sides[1], y)]
        self.expect('PASS', 'lvf', base, [pair('ss', 'ss'), pair(1, 'raw:1.0'),
            pair([1, {'v': True}], [1, {'v': True}]), [(*sides[0], 'ss')], [(*sides[1], 'ss')]])
        self.expect('FAIL', 'lvf', base, [pair('ss', 'tt'), pair(1, 2), pair(1, True), pair(0, False),
            pair('1', 1), pair('raw:null', 0), pair([1], [True]), pair({'v': 1}, {'v': True}),
            pair([1], [1, 2]), pair({'v': 1}, {'w': 1}), pair(1, 'raw:1.00000000000000000000000000000001')])

    def test_deeply_nested_shared_field(self):
        """Accepted JSON nests deeper than Python can recurse: a shared field is still compared, not a crash."""
        def nested(leaf):
            for _ in range(600):
                leaf = {'child': leaf}
            return leaf

        for leaf, verdict in ((1, 'PASS'), (2, 'FAIL')):
            with self.subTest(leaf=leaf):
                edits = (('rows', 0, 'extra', nested(1)), ('lvf_tables', LVF_COEXIST_ARC, 'extra', nested(leaf)))
                record = self.full_result('lvf', LVF_COEXIST, *edits)
                self.assertEqual(record['verdict'], verdict)
        self.assertIn(f"arc {LVF_COEXIST_ARC}: field 'extra' differs", record['summary'])

    def test_signed_body_digest(self):
        """A recorded sha256 must be the digest of the body, so a value edited after signing fails."""
        for base in (LVF, LVF_COEXIST, CONSTRAINT_LVF, SI):
            kind, receipt = 'si' if base is SI else 'lvf', signed(base)
            self.expect('PASS', kind, receipt, [[], [('sha256', receipt['sha256'].upper())]])
        self.assertEqual(self.full_result('lvf', signed(LVF), gz=True)['verdict'], 'PASS')
        # Another spelling of a signed number passes. The last two edits below leave the binary float unchanged.
        mean, fine = ('lvf_tables', ARC, 'delay_mean_ps'), copy.deepcopy(LVF)
        fine['lvf_tables'][ARC]['delay_mean_ps'] = 1.2500000000000002
        self.expect('PASS', 'lvf', signed(LVF), [[(*mean, 'raw:6.4728540e2')]])
        # Each edit alone is a consistent receipt: without a digest it passes, under the old digest it fails.
        for base, edit in (
                (LVF, (*mean, 647.2855)), (LVF, ('metrics', 'wall_seconds', 1.0)),
                (LVF, ('metrics', 'n_runs', 'raw:576.0')), (LVF, ('added', 'x')),
                (fine, (*mean, 'raw:1.2500000000000003')), (LVF, (*mean, 'raw:647.28540000000000000001'))):
            with self.subTest(edit=edit):
                self.assertEqual(self.verdict('lvf', base, edit), 'PASS')
                record = self.full_result('lvf', signed(base), edit)
                self.assertEqual(record['verdict'], 'FAIL')
                self.assertIn('lvf: sha256 body digest mismatch (recorded=', record['summary'])
        digest = signed(LVF)['sha256']
        for value in ('', 'abc', digest[:63], digest + '0', digest + '\n', 'g' * 64, 12, 'raw:null'):
            with self.subTest(sha256=value):
                record = self.full_result('lvf', LVF, ('sha256', value))
                self.assertEqual(record['verdict'], 'FAIL')
                self.assertIn('sha256 field is not a valid 64-hex string', record['summary'])

    def test_constraint_tables(self):
        arc = ('lvf_constraint_tables', CONSTRAINT_ARC)
        self.edits('PASS', 'lvf', CONSTRAINT_LVF, [], [(*arc, 'constraint_mean_ps', -100.0)])
        fields = (('baseline_delay_sigma_ps', -1.0), ('baseline_delay_sigma_ps', 0),
                  ('constraint_sigma_ps', -1.0), ('constraint_sigma_ps', 0), ('baseline_delay_mean_ps', 0),
                  ('early_sigma_ps', -0.1), ('constraint_mean_ps', float('nan')))
        self.edits('FAIL', 'lvf', CONSTRAINT_LVF, *single_edits(arc, fields), [('rows', [{}])])
        self.edits('UNSUPPORTED', 'lvf', CONSTRAINT_LVF, [('lvf_constraint_tables', {})])
