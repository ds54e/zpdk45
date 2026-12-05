# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Receipt controls and an explicitly selected native PEX replay test."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.io import v16_pex_closure as closure


def metadata(tag, rails):
    return {
        'frozen_sha': closure.FROZEN_SHA, 'thkox_sha256': closure.THKOX_SHA256,
        'temperature_C': 25, 'max_step_ns': 0.02, 'ngspice': '44.2',
        'thkox_corner': 'tt', 'core_corner': 'tt',
        'supply_tag': tag, 'v_core_V': rails[0], 'v_io_V': rails[1],
    }


def passing_row(rail):
    return {
        'converged': True, 'timing': dict.fromkeys(closure.TIMING, 1.0),
        'VOH_V': rail, 'VOL_V': 0.0, 'violations': [],
        'rail_currents': {rail: {'peak_abs_A': 5e-4} for rail in ('VDDC', 'VDDIO')},
        'thin_oxide': {'max_abs_V': {'VGS': 1.0, 'VGD': 1.0, 'VDS': 1.0}},
    }


def bidir_receipt(tag='nom', overrides=None):
    rails = closure.SPOT_RAILS[tag]
    bias = {'converged': True, 'disabled_pad_delta_V': 1e-6, 'disabled_leak_max_A': 1e-10,
            'thin_oxide': passing_row(rails[1])['thin_oxide']}
    return {
        **metadata(tag, rails), 'cell': closure.BIDIR, 'rc_corner': 'typ',
        'points': [{'slew_ns': 0.1, 'load_F': 2e-12, 'data': overrides or passing_row(rails[1]),
                    'bias': {str(ohms): {side: deepcopy(bias) for side in closure.BIAS_SIDES}
                             for ohms in closure.BIAS_OHMS}}],
    }


def four_cell_receipt(tag='nom', overrides=None):
    rails = closure.SPOT_RAILS[tag]
    cells = dict((cell, []) for cell in closure.FOUR_CELLS)
    for cell, corner in product(cells, closure.rp.CORNERS):
        rail = rails[0] if cell in ('IO_DOWN', 'IO_IN_IO') else rails[1]
        data = overrides if (overrides and (cell, corner) == ('IO_UP', 'typ')) else passing_row(rail)
        cells[cell].append({**data, 'slew_ns': 0.1, 'rc_corner': corner,
                            'load_F': 2e-12 if cell == 'IO_OUT_IO' else 1e-14})
    return {**metadata(tag, rails), 'rc_corners': list(closure.rp.CORNERS), 'cells': cells}


class Workspace(unittest.TestCase):
    def setUp(self):
        closure.BUILD.mkdir(exist_ok=True)
        directory = self.enterContext(TemporaryDirectory(prefix='v16-test-', dir=closure.BUILD))
        self.work = Path(directory)
        self.inputs = self.work/'receipts'
        self.inputs.mkdir()

    def put(self, record, name='receipt.json'):
        path = self.inputs/name
        path.write_text(json.dumps(record))
        return path

    def cli(self, *args):
        out = self.work/'closure.json'
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = closure.main(['--out', str(out), *map(str, args)])
        return status, json.loads(out.read_bytes())

    def audit(self, *paths):
        return closure.audit_receipts(paths, expected_thkox_sha256=closure.THKOX_SHA256,
                                      expected_frozen_sha=closure.FROZEN_SHA)


class ReceiptTests(Workspace):
    def test_combines_both_schemas_with_stable_order_and_units(self):
        bidir = self.put(bidir_receipt(), 'bidir.json')
        four = self.put(four_cell_receipt(), 'four.json')
        expected = self.audit(bidir, four)
        self.assertEqual(expected, self.audit(four, bidir))
        self.assertEqual(expected['status'], 'pass', expected['errors'])
        self.assertEqual(len(expected['summary']), 13)
        self.assertEqual(sum(row['converged'] for row in expected['summary']), 13)
        by_cell = {(row['cell'], row['rc_corner']): row for row in expected['summary']}
        bidir_row = by_cell[closure.BIDIR, 'typ']
        self.assertEqual(bidir_row['max_disabled_pad_delta_V'], 1e-6)
        self.assertEqual(bidir_row['max_disabled_leak_A'], 1e-10)
        self.assertEqual(bidir_row['thin_oxide_measured_runs'], 5)
        receiver = by_cell['IO_DOWN', 'min']
        self.assertAlmostEqual(receiver['min_VOH_margin_V'], 0.1)
        self.assertAlmostEqual(receiver['min_VOL_margin_V'], 0.1)
        self.assertEqual(receiver['worst_timing_ns'], dict.fromkeys(closure.TIMING, 1.0))
        status, report = self.cli('--receipt-dir', self.inputs)
        self.assertEqual(status, 0)
        self.assertEqual(report['summary'], expected['summary'])
        self.assertIn('IO_BIDIR_IO | nom | typ | 1/1', (self.work/'closure.md').read_text())

    def test_real_wave6b_bias_layout_uses_current_and_marks_missing_thin_evidence(self):
        record = bidir_receipt()
        point = record['points'][0]
        del point['bias']
        del point['data']['thin_oxide']
        bias = point['data']['external_bias'] = {}
        for ohms, suffix in ((10_000, '10k'), (5_000, '5k')):
            for side in closure.BIAS_SIDES:
                bias[f'{side}_{suffix}'] = {
                    'converged': True, 'pull_ohm': ohms,
                    'points': {phase: {'bias_current_max_abs_A': 6e-9} for phase in closure.DISABLED_PHASES},
                    'rail_currents': passing_row(1.8)['rail_currents'], 'violations': [],
                }
        report = self.audit(self.put(record))
        self.assertEqual(report['status'], 'fail')
        row, = report['summary']
        self.assertEqual(row['converged'], 1)
        self.assertAlmostEqual(row['max_disabled_pad_delta_V'], 6e-5)
        self.assertIsNone(row['thin_oxide_violations'])
        self.assertEqual(row['thin_oxide_missing_runs'], 5)

    def test_bad_digest_temperature_and_supply_are_rejected_before_native_work(self):
        for field, value in (('thkox_sha256', '0' + closure.THKOX_SHA256[1:]),
                             ('temperature_C', 85), ('v_io_V', 1.98)):
            with self.subTest(field=field), patch.object(closure, 'live_spot') as live:
                record = bidir_receipt()
                record[field] = value
                self.put(record)
                status, report = self.cli('--receipt-dir', self.inputs, '--live-spot')
                self.assertEqual(status, 2)
                self.assertIn(field, report['errors'][0])
                live.assert_not_called()

    def test_cli_temperature_is_rejected_before_model_staging(self):
        with patch.object(closure, 'live_spot') as live:
            status, report = self.cli('--live-spot', '--temperature-C', 85)
        self.assertEqual(status, 2)
        self.assertIn('temperature_C', report['errors'][0])
        live.assert_not_called()

    def test_invalid_provenance_or_schema_has_exit_two(self):
        for field, value in (('frozen_sha', 'x'), ('v_core_V', 0), ('max_step_ns', 0.021),
                             ('max_step_ns', None), ('thkox_corner', 'ff'), ('ngspice', '44.3')):
            with self.subTest(field=field, value=value):
                record = four_cell_receipt()
                if value is None:
                    del record[field]
                else:
                    record[field] = value
                self.put(record)
                status, report = self.cli('--receipt-dir', self.inputs)
                self.assertEqual(status, 2)
                self.assertIn(field, report['errors'][0])

    def test_nonfinite_numbers_and_duplicate_fields_are_rejected_anywhere(self):
        valid = json.dumps(bidir_receipt())
        path = self.inputs/'receipt.json'
        for extra in ('"unknown": NaN', '"unknown": Infinity', '"unknown": -Infinity', '"unknown": 1e400',
                      '"temperature_C": 25'):
            with self.subTest(extra=extra):
                path.write_text('{' + extra + ', ' + valid[1:])
                status, report = self.cli('--receipt-dir', self.inputs)
                self.assertEqual(status, 2, report)

    def test_nonconvergence_and_leakage_name_the_failing_point(self):
        point = next(p for p in closure.default_spots() if (p.cell, p.supply_tag) == (closure.BIDIR, 'nom'))
        record = bidir_receipt()
        details = record['points'][0]
        details['data'] = {'converged': False}
        self.put(record)
        status, report = self.cli('--receipt-dir', self.inputs)
        self.assertEqual(status, 1)
        self.assertIn(f'{point.label}: data did not converge', report['errors'])
        self.assertEqual(report['summary'][0]['convergence_ratio'], 0)

        record = bidir_receipt()
        record['points'][0]['bias']['5000']['pull_down']['disabled_leak_max_A'] = 1e-4
        self.put(record)
        status, report = self.cli('--receipt-dir', self.inputs)
        self.assertEqual(status, 1)
        self.assertIn(f'{point.label}/Rbias=5000/pull_down disabled_leak_max_A', report['errors'][0])
        self.assertEqual(report['summary'][0]['max_disabled_leak_A'], 1e-4)

    def test_report_flags_measured_thin_overdrive_independently(self):
        receipt = four_cell_receipt()
        receipt['cells']['IO_UP'][1]['thin_oxide']['max_abs_V']['VGS'] = 1.11
        path = self.put(receipt)
        report = self.audit(path)
        self.assertEqual(report['status'], 'fail')
        self.assertEqual(sum(row['thin_oxide_violations'] for row in report['summary']), 1)
        self.assertIn('thin-oxide VGS', report['errors'][0])

    def test_compare_spot_uses_twenty_ps_floor_and_one_percent_for_long_delays(self):
        point = closure.default_spots()[0]
        live = passing_row(1.8)
        receipt = deepcopy(live)
        live['timing'].update(tPLH_ns=0.1, tPHL_ns=10.0)
        receipt['timing'].update(tPLH_ns=0.119, tPHL_ns=10.09)
        checks, errors = closure.compare_spot(point, receipt, live)
        self.assertFalse(errors)
        self.assertEqual(checks['tPLH_ns']['tolerance'], 0.02)
        self.assertEqual(checks['tPHL_ns']['tolerance'], 0.1)
        receipt['timing']['tPLH_ns'] += 0.5
        _, errors = closure.compare_spot(point, receipt, live)
        self.assertIn(f'{point.label}: replay mismatch for tPLH_ns', errors[0])


class NativeControls(Workspace):
    def test_bytes_changed_after_real_staging_are_refused_before_ngspice(self):
        stage = closure.dds.stage_models

        def corrupt(pdk, work):
            version, directory, digest = stage(pdk, work)
            lib = directory/closure.THKOX_LIBRARY
            data = bytearray(lib.read_bytes())
            data[0] ^= 1
            lib.write_bytes(data)
            return version, directory, digest

        with patch.object(closure.dds, 'stage_models', side_effect=corrupt) as staged, \
             patch.object(closure.dds, 'pinned_ngspice') as ngspice:
            status, report = self.cli('--live-spot')
        staged.assert_called_once()
        self.assertEqual(status, 2, report)
        self.assertIn('SHA-256 mismatch after staging', report['errors'][0])
        ngspice.assert_not_called()

    def test_half_ns_plant_fails_against_rerun_of_native_pex_and_ngspice(self):
        status, report = self.cli('--live-spot')
        self.assertEqual(status, 0, report['errors'])
        live = report['live']
        self.assertEqual(live['ngspice'], '44.2')
        self.assertEqual(live['model_sha256'][closure.THKOX_LIBRARY], closure.THKOX_SHA256)
        for cell in ('IO_UP', closure.BIDIR):
            self.assertGreater(live['pex'][cell]['wire_R_sum_ohm'], 0)
            self.assertGreater(live['pex'][cell]['wire_C_sum_F'], 0)
        self.assertEqual(len(live['spots']), 4)
        for spot in live['spots']:
            cell, tag = (spot['conditions'][key] for key in ('cell', 'supply_tag'))
            data = spot['data']
            if (cell, tag) == ('IO_UP', 'nom'):
                planted = spot['point']
                data['timing']['tPLH_ns'] += 0.5
            make_receipt = bidir_receipt if cell == closure.BIDIR else four_cell_receipt
            self.put(make_receipt(tag, data), f'{cell}-{tag}.json')

        status, report = self.cli('--live-spot', '--receipt-dir', self.inputs)
        self.assertEqual(status, 1, report['errors'])
        self.assertEqual(len(report['errors']), 1, report['errors'])
        self.assertIn(f'{planted}: replay mismatch for tPLH_ns', report['errors'][0])
        compare = next(spot['receipt_comparison'] for spot in report['live']['spots'] if spot['point'] == planted)
        self.assertAlmostEqual(compare['tPLH_ns']['abs_delta'], 0.5, places=5)
        self.assertFalse(any(path.is_file() for path in closure.DEFAULT_OUT.parent.glob('run-*/spot-*/tran.dat')))


def load_tests(loader, suite, pattern):
    """Keep automatic discovery pure Python. Select NativeControls by class name."""
    return loader.loadTestsFromTestCase(ReceiptTests)
