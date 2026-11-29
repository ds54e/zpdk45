# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check each installed nMOS output comparison point against its acquired current."""

from collections import defaultdict
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from generators.klayout import release


ROW_ID = 'N-TO-12'
COUPON = (1250, 1800)
LABEL = f'{ROW_ID} nMOS {COUPON[0]} × {COUPON[1]} nm'
GATE = Decimal('1.8')
DRAINS = tuple(map(Decimal, ('0.45', '0.90', '1.35')))
MIDDLE = DRAINS[1]
ANCHOR = Decimal('1.8')
REFERENCE_RAIL = Decimal('5')
CLEAN = dict(zip((*DRAINS, ANCHOR), map(Decimal, ('37.5e-6', '58.75e-6', '56.25e-6', '62.5e-6')),
                 strict=True))
ALL_PASS = ('pass', 'pass', 'pass')
MIDDLE_FAILS = ('pass', 'fail', 'pass')


class ThickOxideFractionalDrainPoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not release.reached('1.2', release.kit_version()):
            raise unittest.SkipTest('Thick-oxide output comparison requires release 1.2')

    def setUp(self):
        from checks.models.thkox import bench, installed
        from models.fit.thkox import inputs
        from tests.test_thkox_targets import fixture

        self.bench = bench
        self.installed = installed
        self.contract = inputs.contract('n')
        self.paths = bench.libraries(inputs.ROOT / 'models/lib')
        self.work = inputs.ROOT / 'build'
        self.table, self.comparison, settings, self.coupons = fixture('nmos')
        self.settings = {key: settings[key] for key in ('supply_V', 'TOXE_nm', 'EPSROX')}

        target, = (row for row in self.table['rows'] if row['id'] == ROW_ID)
        self.bounds = tuple(Decimal(str(target['tolerance'][key])) for key in ('min_residual', 'max_residual'))
        trace, = (trace for trace in self.comparison['rows'][ROW_ID]['traces']
                  if trace['VGS_V'] == REFERENCE_RAIL and trace['VBS_V'] == 0)
        self.reference_currents = {}
        for drain in (*DRAINS, ANCHOR):
            reference_drain = drain / ANCHOR * REFERENCE_RAIL
            readings = [point['ID_mA'] for point in trace['readings']
                        if Decimal(str(point['VDS_V'])) == reference_drain]
            self.assertEqual(len(readings), 1, f'{LABEL} VDS {drain:+.2f} V reference reading count')
            self.reference_currents[drain] = Decimal(str(readings[0]))

    def measure_member(self, readings):
        def acquire(_executable, _work, _contract, _deck, width, length, _oxide):
            size = (width, length)
            if size in self.coupons:
                currents = self.coupons[size].copy()
            else:
                scale = Decimal(str(width)) / 1000
                currents = {bias: current * scale for bias, current in self.coupons[1000, length].items()}
            if size == COUPON:
                currents.update({(float(GATE), float(drain)): current for drain, current in readings.items()})
            geometry = dict(w=width * 1e-9, l=length * 1e-9, nf=1, m=1)
            return currents, self.settings.copy(), dict(geometry=geometry)

        with patch.object(self.bench, 'measure', side_effect=acquire):
            return self.installed.measure_pair_member(None, self.work, self.contract, self.table,
                                                      self.comparison, self.paths)

    def comparison_problems(self, measured, readings, statuses):
        member, errors = measured
        rows = [row for row in member['rows'] if row['id'] == ROW_ID]
        self.assertEqual([(row['W_nm'], row['L_nm']) for row in rows], [COUPON],
                         f'{LABEL} row inventory')
        row, = rows
        problems = []

        def compare(label, field, expected, observed):
            if expected != observed:
                problems.append(f'{label} {field}: expected {expected}, got {observed}')

        advertised = tuple(Decimal(str(drain)) for drain in row.get('project_VDS_V', ()))
        compare(LABEL, 'project_VDS_V', DRAINS, advertised)
        compare(f'{LABEL} VDS {ANCHOR:+.2f} V', 'anchor_VDS_V', ANCHOR,
                Decimal(str(row.get('anchor_VDS_V', 'NaN'))))
        compare(f'{LABEL} VDS {ANCHOR:+.2f} V', 'anchor_ID_A', readings[ANCHOR], row.get('anchor_ID_A'))

        points_by_bias = defaultdict(list)
        for point in row.get('points', ()):
            points_by_bias[Decimal(str(point['VDS_V']))].append(point)
        for drain in points_by_bias.keys() - set(DRAINS):
            compare(f'{LABEL} VDS {drain:+.2f} V', 'point count', 0, len(points_by_bias[drain]))

        failing_biases = []
        lo, hi = self.bounds
        for drain, wanted_status in zip(DRAINS, statuses, strict=True):
            bias_label = f'{LABEL} VDS {drain:+.2f} V'
            project = readings[drain] / readings[ANCHOR]
            reference = self.reference_currents[drain] / self.reference_currents[ANCHOR]
            residual = project - reference
            status = 'pass' if lo <= residual <= hi else 'fail'
            self.assertEqual(status, wanted_status, f'{bias_label} synthetic point verdict')
            if status == 'fail':
                failing_biases.append(f'{drain:+.2f} V')
            matches = points_by_bias.get(drain, ())
            compare(bias_label, 'point count', 1, len(matches))
            if len(matches) != 1:
                continue
            point, = matches
            gate = point.get('VGS_V')
            compare(bias_label, 'VGS_V', GATE, 'missing' if gate is None else Decimal(str(gate)))
            compare(bias_label, 'reference_VDS_V', drain / ANCHOR * REFERENCE_RAIL, point.get('reference_VDS_V'))
            compare(bias_label, 'reference_VGS_V', REFERENCE_RAIL, point.get('reference_VGS_V'))
            compare(bias_label, 'ID_A', readings[drain], point.get('ID_A'))
            compare(bias_label, 'project', project, point.get('project'))
            compare(bias_label, 'references.rail_fraction', reference, point.get('references', {}).get('rail_fraction'))
            compare(bias_label, 'residuals.rail_fraction', residual, point.get('residuals', {}).get('rail_fraction'))
            compare(bias_label, 'point status', status, point.get('status'))

        failed = bool(failing_biases)
        verdict_label = f"{LABEL} (failing VDS {', '.join(failing_biases)})" if failed else LABEL
        compare(verdict_label, 'row status', 'fail' if failed else 'pass', row.get('status'))
        other_failures = [(r['id'], r['W_nm'], r['L_nm']) for r in member['rows']
                          if r['id'] != ROW_ID and r['status'] != 'pass']
        compare(LABEL, 'other failing rows', [], other_failures)
        compare(verdict_label, 'member error count', int(failed), len(errors))
        if failed and len(errors) == 1:
            compare(LABEL, 'member error', json.loads(json.dumps(row, default=str)), json.loads(errors[0]))
        return problems

    def test_middle_acquisition_fails_then_recovers(self):
        readings = CLEAN.copy()
        self.assertEqual(self.comparison_problems(self.measure_member(readings), readings, ALL_PASS), [])
        readings[MIDDLE] = Decimal('43.75e-6')
        self.assertEqual(self.comparison_problems(self.measure_member(readings), readings, MIDDLE_FAILS), [])
        readings[MIDDLE] = CLEAN[MIDDLE]
        self.assertEqual(self.comparison_problems(self.measure_member(readings), readings, ALL_PASS), [])

    def test_missing_last_point_is_reported(self):
        format_row = self.installed.scored_row

        def omit_last(row, width, length, result):
            detail = format_row(row, width, length, result)
            if row['id'] == ROW_ID and (width, length) == COUPON:
                detail['points'] = detail['points'][:-1]
            return detail

        with patch.object(self.installed, 'scored_row', side_effect=omit_last):
            measured = self.measure_member(CLEAN)
        self.assertEqual(self.comparison_problems(measured, CLEAN, ALL_PASS), [
            f'{LABEL} VDS +1.35 V point count: expected 1, got 0',
        ])
        self.assertEqual(self.comparison_problems(self.measure_member(CLEAN), CLEAN, ALL_PASS), [])

    def test_missing_middle_gate_bias_is_reported(self):
        format_row = self.installed.scored_row

        def omit_middle_gate(row, width, length, result):
            detail = format_row(row, width, length, result)
            if row['id'] == ROW_ID and (width, length) == COUPON:
                for point in detail['points']:
                    if Decimal(str(point['VDS_V'])) == MIDDLE:
                        point.pop('VGS_V', None)
            return detail

        with patch.object(self.installed, 'scored_row', side_effect=omit_middle_gate):
            measured = self.measure_member(CLEAN)
        self.assertEqual(self.comparison_problems(measured, CLEAN, ALL_PASS), [
            f'{LABEL} VDS +0.90 V VGS_V: expected {GATE}, got missing',
        ])
        self.assertEqual(self.comparison_problems(self.measure_member(CLEAN), CLEAN, ALL_PASS), [])

    def test_endpoint_only_verdict_is_reported(self):
        from checks.models.thkox import criteria

        compare_output = criteria._compare_output
        readings = {**CLEAN, MIDDLE: Decimal('43.75e-6')}

        def endpoints_only(row, evidence, comparison, currents, fitted_vth):
            result = compare_output(row, evidence, comparison, currents, fitted_vth)
            points = result['points']
            result['status'] = 'pass' if points[0]['status'] == points[-1]['status'] == 'pass' else 'fail'
            return result

        with patch.object(criteria, '_compare_output', side_effect=endpoints_only):
            measured = self.measure_member(readings)
        self.assertEqual(self.comparison_problems(measured, readings, MIDDLE_FAILS), [
            f'{LABEL} (failing VDS +0.90 V) row status: expected fail, got pass',
            f'{LABEL} (failing VDS +0.90 V) member error count: expected 1, got 0',
        ])
        self.assertEqual(self.comparison_problems(self.measure_member(readings), readings, MIDDLE_FAILS), [])
