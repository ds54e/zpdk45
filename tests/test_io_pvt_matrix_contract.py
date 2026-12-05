# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the two-bank PVT contract with a synthetic characterization."""

from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from itertools import product
import json
import unittest
from unittest.mock import patch

from checks.io.pvt_matrix_contract import enumerate_matrix, main, verify_matrix


def point(core, thick, passive, vddc, vddio, temperature):
    return {'requested_sections': {'core': core, 'thick_oxide': thick, 'passive': passive},
            'vddc_v': vddc, 'vddio_v': vddio, 'temperature_c': temperature}


# Synthetic project values exercise the policy independently of released
# model coverage. The opposing corners use visibly different selectors.
SUPPORTED = [
    point('tt', 'tt', 'typ', 1.0, 1.8, 27),
    point('tt', 'tt', 'typ', 1.0, 1.8, 25),
    point('ss', 'ff', 'high', 0.9, 1.98, 125),
    point('ff', 'ss', 'low', 1.1, 1.62, -40),
    point('ss', 'ss', 'typ', 0.9, 1.62, 125),
    point('ff', 'ff', 'typ', 1.1, 1.98, -40),
]
PROHIBITED = point('ss', 'ff', 'high', 1.1, 1.98, 125)
SLEWS = [0.1, 0.2]
LOADS = {'PAD': [1e-14, 2e-12], 'Y': [1e-15, 1e-14]}
BIDIR = 'IO_BIDIR_IO'
CHECKS = dict.fromkeys(('terminal_stress', 'rail_contention', 'settling', 'input_acceptance',
                        'readback'), True)
DEFAULT = object()
DATA_EDGES = [
    ('rise', 'tPLH_ns', 'rise_ns', 'VOH_V'),
    ('fall', 'tPHL_ns', 'fall_ns', 'VOL_V'),
]
OE_EDGES = [
    ('pull_up', 'rise', ('enable_tPHL_ns', 'enable_fall_ns', 'VOL_V')),
    ('pull_down', 'rise', ('enable_tPLH_ns', 'enable_rise_ns', 'VOH_V')),
    ('pull_up', 'fall', ('release_tPLH_ns', 'release_rise_ns', 'VOH_V',
                         'release_delta_V', 'bias_current_max_abs_A')),
    ('pull_down', 'fall', ('release_tPHL_ns', 'release_fall_ns', 'VOL_V',
                           'release_delta_V', 'bias_current_max_abs_A')),
]


def expected_keys():
    arcs = [
        ('IO_UP', 'UP', 'A', 'Y'), ('IO_DOWN', 'DOWN', 'A', 'Y'),
        ('IO_IN_IO', 'DOWN', 'PAD', 'Y'), ('IO_OUT_IO', 'UP', 'A', 'PAD'),
        (BIDIR, 'UP', 'A', 'PAD'), (BIDIR, 'DOWN', 'PAD', 'Y'),
    ]
    cases = [(arc, 'none', polarity, metrics)
             for arc in arcs for polarity, *metrics in DATA_EDGES]
    cases += [((BIDIR, 'OE', 'OE', 'PAD'), bias, polarity, metrics)
              for bias, polarity, metrics in OE_EDGES]
    for condition, case, slew in product(SUPPORTED, cases, SLEWS):
        (cell, direction, source, target), bias, polarity, metrics = case
        pins = [(target, metric) for metric in metrics] + [
            ('VDDC', 'static_max_abs_A'), ('VDDC', 'peak_abs_A'),
            ('VDDIO', 'static_max_abs_A'), ('VDDIO', 'peak_abs_A'),
        ]
        for load, (pin, metric) in product(LOADS[target], pins):
            yield {'kit_version': '1.6', **condition,
                   'resolved_sections': dict(condition['requested_sections']),
                   'cell': cell, 'direction': direction, 'input_pin': source,
                   'input_slew_ns': slew, 'output_load_f': load, 'bias': bias,
                   'polarity': polarity, 'metric': metric, 'pin': pin}


def band_and_value(key):
    metric, pin = key['metric'], key['pin']
    if metric in ('VOH_V', 'VOL_V'):
        rail = key['vddc_v'] if key['direction'] == 'DOWN' else key['vddio_v']
        return ((0.9, 1.05), 0.95 * rail) if metric == 'VOH_V' else ((-0.05, 0.1), 0)
    if metric == 'static_max_abs_A':
        return (0, 1e-4 if pin == 'VDDC' else 5e-4), 1e-5
    if metric == 'peak_abs_A':
        return (0, 1e-3 if pin == 'VDDC' else 1e-2), 1e-4
    if metric == 'bias_current_max_abs_A':
        return (0, 1e-7), 1e-8
    if metric == 'release_delta_V':
        return (0, 1e-3), 1e-4
    return (0, 70), 2


def fixture():
    bands = {}
    rows = []
    for key in expected_keys():
        (low, high), value = band_and_value(key)
        identity = {name: key[name] for name in ('cell', 'direction', 'metric', 'pin')}
        bands[tuple(identity.values())] = {**identity, 'min': low, 'max': high}
        rows.append({'key': key, 'value': value, 'source': 'measured',
                     'measured_temperature_c': key['temperature_c'], 'checks': dict(CHECKS)})
    contract = {'kit_version': '1.6', 'supported': SUPPORTED, 'prohibited': [PROHIBITED],
                'vddc_v': [0.9, 1.0, 1.1], 'vddio_v': [1.62, 1.8, 1.98],
                'temperature_c': [-40, 25, 27, 125], 'input_slew_ns': SLEWS,
                'output_load_f': LOADS, 'bands': list(bands.values())}
    return contract, rows


class IoPvtMatrixContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract, cls.rows = fixture()

    def rejects(self, code, detail, *, contract=DEFAULT, rows=DEFAULT, status=1):
        result = verify_matrix(self.contract if contract is DEFAULT else contract,
                               self.rows if rows is DEFAULT else rows)
        self.assert_refusal(result, status, code, detail)

    def assert_refusal(self, result, status, code, detail):
        self.assertEqual(result['status'], status, result)
        self.assertEqual(result['error']['code'], code, result)
        self.assertIn(detail, result['error']['message'])
        self.assertNotIn('extrema', result)
        self.assertNotIn('rail_current_extrema', result)

    def cli(self, rows_json, contract_json=None):
        output = StringIO()
        if contract_json is None:
            contract_json = json.dumps(self.contract)
        with (redirect_stdout(output),
              patch('checks.io.pvt_matrix_contract.Path.read_text',
                    side_effect=(contract_json, rows_json))):
            status = main(['contract.json', 'rows.json'])
        result = json.loads(output.getvalue(), parse_float=Decimal)
        self.assertEqual(result['status'], status, result)
        return result

    def index(self, **conditions):
        return next(i for i, row in enumerate(self.rows)
                    if all(row['key'][field] == value for field, value in conditions.items()))

    def changed(self, index, *, key=None, **fields):
        rows = self.rows.copy()
        rows[index] = self.rows[index] | fields
        if key is not None:
            rows[index]['key'] = self.rows[index]['key'] | key
        return rows

    def test_full_matrix_and_unsupported_ranges(self):
        keys = enumerate_matrix(self.contract)
        self.assertEqual(len(keys), 2784)
        self.assertCountEqual(map(lambda key: json.dumps(key, sort_keys=True), keys),
                              map(lambda row: json.dumps(row['key'], sort_keys=True), self.rows))
        result = verify_matrix(self.contract, self.rows)
        self.assertEqual(result['status'], 0, result)
        self.assertEqual(result['measurement_count'], 2784)
        self.assertCountEqual(result['supported_operating_points'], SUPPORTED)
        self.assertEqual(result['unsupported']['prohibited_operating_points'], [PROHIBITED])
        self.assertEqual(result['unsupported']['temperature_c'],
                         {'below': -40, 'above': 125, 'supported_samples': [-40, 25, 27, 125]})
        self.assertEqual(result['unsupported']['output_load_f']['PAD']['above'], 2e-12)
        self.assertEqual(len(result['extrema']), 60)

    def test_extrema_bind_winning_conditions_and_are_order_independent(self):
        rows = self.rows.copy()
        indices = [
            self.index(cell='IO_UP', temperature_c=125, vddio_v=1.98, polarity='fall',
                       input_slew_ns=0.2, output_load_f=1e-14, metric='tPHL_ns'),
            self.index(cell='IO_UP', temperature_c=-40, polarity='rise',
                       pin='VDDC', metric='static_max_abs_A'),
            self.index(cell=BIDIR, direction='OE', bias='pull_up', temperature_c=125,
                       polarity='fall', pin='VDDIO', metric='static_max_abs_A'),
        ]
        for index, value in zip(indices, (63, 9e-5, 4e-4), strict=True):
            rows[index] = rows[index] | {'value': value}

        result = verify_matrix(self.contract, rows)
        self.assertEqual(result['status'], 0, result)
        self.assertEqual(result, verify_matrix(self.contract, list(reversed(rows))))
        for index in indices:
            self.assertIn({field: rows[index][field] for field in ('key', 'value')}, result['extrema'])
        rail_maxima = {(item['key']['pin'], item['key']['metric']): item
                       for item in result['rail_current_extrema']}
        self.assertEqual(len(rail_maxima), 4)
        for index, pin in zip(indices[1:], ('VDDC', 'VDDIO'), strict=True):
            self.assertEqual(rail_maxima[pin, 'static_max_abs_A']['key'], rows[index]['key'])

    def test_section_substitution_refused_for_every_family(self):
        index = self.index(temperature_c=125, vddio_v=1.98)
        requested = self.rows[index]['key']['requested_sections']
        for family, fallback in (('thick_oxide', 'tt'), ('core', 'tt'), ('passive', 'typ')):
            with self.subTest(family=family):
                sections = requested | {family: fallback}
                self.rejects('section', 'resolved', rows=self.changed(
                    index, key={'resolved_sections': sections}))

    def test_mixed_case_cannot_bypass_nominal_thick_oxide_prohibition(self):
        original = SUPPORTED[2]
        sections = original['requested_sections'] | {'thick_oxide': 'TT'}
        mixed = original | {'requested_sections': sections}
        contract = self.contract | {'supported': [mixed if p == original else p for p in SUPPORTED]}
        rows = [
            row | {'key': row['key'] | {'requested_sections': sections, 'resolved_sections': sections}}
            if row['key']['requested_sections'] == original['requested_sections'] else row
            for row in self.rows
        ]
        self.rejects('schema', 'requested_sections.thick_oxide', contract=contract, rows=rows, status=2)
        self.rejects('schema', 'requested_sections.thick_oxide', rows=rows, status=2)

    def test_mixed_case_cannot_disguise_a_supported_point_in_prohibition(self):
        original = SUPPORTED[2]
        prohibited = original | {'requested_sections': original['requested_sections'] | {'core': 'SS'}}
        contract = self.contract | {'prohibited': [prohibited]}
        self.rejects('schema', 'requested_sections.core', contract=contract, status=2)

    def test_mixed_case_section_identity_rejected_for_every_family(self):
        for field, family in product(('requested_sections', 'resolved_sections'),
                                     ('core', 'thick_oxide', 'passive')):
            with self.subTest(field=field, family=family):
                sections = self.rows[0]['key'][field]
                rows = self.changed(0, key={field: sections | {family: sections[family].upper()}})
                self.rejects('schema', f'{field}.{family} must match', rows=rows, status=2)

    def test_removed_hot_falling_edge_is_incomplete(self):
        index = self.index(cell='IO_DOWN', temperature_c=125, polarity='fall', metric='tPHL_ns')
        self.rejects('completeness', 'missing 1 measurements',
                     rows=self.rows[:index] + self.rows[index + 1:])

    def test_transposed_supply_columns_and_overvoltage(self):
        key = self.rows[0]['key']
        for changes, rail in (
            ({'vddc_v': key['vddio_v'], 'vddio_v': key['vddc_v']}, 'VDDC'),
            ({'vddio_v': 2.0}, 'VDDIO'),
            ({'vddc_v': 0.95}, 'VDDC'),
        ):
            with self.subTest(changes=changes):
                self.rejects('supply', rail, rows=self.changed(0, key=changes))

    def test_load_slew_and_temperature_envelope(self):
        for field, excess in (('output_load_f', 2e-11), ('input_slew_ns', 0.3),
                              ('temperature_c', 126)):
            with self.subTest(field=field):
                self.rejects('envelope', field, rows=self.changed(0, key={field: excess}))

    def test_nominal_inference_and_temperature_binding(self):
        for temperature in (125, 25):
            with self.subTest(temperature=temperature):
                index = self.index(temperature_c=temperature)
                self.rejects('provenance', 'direct measurement',
                             rows=self.changed(index, source='nominal_inferred'))
                self.rejects('provenance', 'requested temperature',
                             rows=self.changed(index, measured_temperature_c=27))

    def test_duplicate_tuple_key(self):
        self.rejects('completeness', 'duplicate measurement', rows=self.rows + self.rows[:1])

    def test_prohibited_pairings_in_supported_set(self):
        for bad in (PROHIBITED, point('ss', 'tt', 'typ', 0.9, 1.98, 125)):
            with self.subTest(bad=bad):
                self.rejects('prohibited', 'prohibited' if bad == PROHIBITED else 'nominal thick oxide',
                             contract=self.contract | {'supported': SUPPORTED + [bad]})

    def test_prohibited_and_unlisted_measurement_conditions(self):
        for bad in (PROHIBITED, point('ff', 'ss', 'typ', 1.0, 1.8, 125)):
            with self.subTest(bad=bad):
                key = bad | {'resolved_sections': bad['requested_sections']}
                self.rejects('prohibited', 'not approved', rows=self.changed(0, key=key))

    def test_unapproved_direction(self):
        self.rejects('prohibited', 'IO_UP direction DOWN not approved',
                     rows=self.changed(0, key={'direction': 'DOWN'}))

    def test_operating_point_and_axis_coverage(self):
        self.rejects('completeness', 'missing nominal operating point',
                     contract=self.contract | {'supported': SUPPORTED[1:]})
        self.rejects('completeness', 'supported operating points do not cover temperature_c',
                     contract=self.contract | {'temperature_c': [-40, 25, 27, 85, 125]})
        self.rejects('schema', 'temperature_c needs cold and hot endpoints around nominal', status=2,
                     contract=self.contract | {'temperature_c': [-40, 25, 27]})
        self.rejects('schema', 'VDDC and VDDIO must have separate, ordered supply envelopes', status=2,
                     contract=self.contract | {'vddc_v': self.contract['vddio_v'],
                                               'vddio_v': self.contract['vddc_v']})

    def test_both_supply_axes_must_straddle_nominal(self):
        for rail, extreme in product(('vddc_v', 'vddio_v'), ('low', 'high')):
            with self.subTest(rail=rail, extreme=extreme):
                axis = self.contract[rail]
                samples = axis[1:] if extreme == 'low' else axis[:-1]
                self.rejects('schema', f'{rail} needs low and high endpoints around nominal', status=2,
                             contract=self.contract | {rail: samples})

    def test_opposing_strengths_require_coverage_or_an_explicit_reason(self):
        def without(points):
            sections = [point['requested_sections'] for point in points]
            return (self.contract | {'supported': [point for point in SUPPORTED if point not in points]},
                    [row for row in self.rows if row['key']['requested_sections'] not in sections])

        contract, rows = without(SUPPORTED[2:3])
        self.assertEqual(verify_matrix(contract, rows)['status'], 0)
        contract, rows = without(SUPPORTED[2:4])
        aligned = point('ss', 'ss', 'high', 1.1, 1.98, 125)
        for prohibited in ([], [PROHIBITED], [aligned | {'reason': 'Aligned pair excluded here.'}]):
            with self.subTest(prohibited=prohibited):
                self.rejects('completeness', 'opposing core/thick-oxide strengths',
                             contract=contract | {'prohibited': prohibited}, rows=rows)
        bad_reason = contract | {'prohibited': [PROHIBITED | {'reason': ' '}]}
        self.rejects('schema', 'reason must be a nonempty string', contract=bad_reason, rows=rows, status=2)
        excluded = PROHIBITED | {'reason': 'Opposing core and IO strengths are outside the fixture envelope.'}
        qualified = contract | {'prohibited': [excluded]}
        result = verify_matrix(qualified, rows)
        self.assertEqual(result['status'], 0, result)
        self.assertEqual(result['measurement_count'], len(rows))
        self.assertEqual(result['unsupported']['prohibited_operating_points'], [excluded])

    def test_band_miss_cannot_be_masked_by_passing_extrema(self):
        index = self.index(cell='IO_DOWN', metric='tPHL_ns')
        self.rejects('band', 'outside frozen band', rows=self.changed(index, value=-0.1))
        self.rejects('band', '71 outside frozen band [0, 70]', rows=self.changed(index, value=71))
        level = self.index(cell='IO_DOWN', metric='VOH_V', temperature_c=-40)
        self.rejects('band', 'VOH_V', rows=self.changed(level, value=0.95))

    def test_absolute_band_includes_both_endpoints(self):
        low = self.index(cell='IO_DOWN', metric='tPHL_ns', temperature_c=27)
        high = self.index(cell='IO_DOWN', metric='tPHL_ns', temperature_c=125)
        rows = self.changed(low, value=0)
        rows[high] = rows[high] | {'value': 70}
        result = verify_matrix(self.contract, rows)
        self.assertEqual(result['status'], 0, result)
        self.assertIn({'key': rows[high]['key'], 'value': 70}, result['extrema'])

    def test_rail_relative_band_uses_exact_inclusive_endpoints(self):
        low = self.index(cell='IO_DOWN', metric='VOH_V', vddc_v=1.1)
        high = self.index(cell='IO_DOWN', metric='VOL_V', vddc_v=0.9)
        rows = self.changed(low, value=0.99)
        rows[high] = rows[high] | {'value': 0.09}
        result = verify_matrix(self.contract, rows)
        self.assertEqual(result['status'], 0, result)
        cli_result = self.cli(json.dumps(rows))
        self.assertEqual(cli_result['status'], 0, cli_result)
        for index, value in ((low, 0.9899999999999999), (high, 0.09000000000000001)):
            with self.subTest(value=value):
                rows = self.changed(index, value=value)
                self.rejects('band', f'{value} outside frozen band', rows=rows)
                self.assert_refusal(self.cli(json.dumps(rows)), 1, 'band', f'{value} outside frozen band')

    def test_cli_uses_the_full_decimal_measurement(self):
        index = self.index(cell='IO_DOWN', metric='VOL_V', vddc_v=0.9)
        value = '0.09000000000000000000000000001'
        rows = self.changed(index, value='precise-value')
        self.rejects('band', f'{value} outside frozen band',
                     rows=self.changed(index, value=Decimal(value)))
        self.assert_refusal(self.cli(json.dumps(rows).replace('"precise-value"', value)),
                            1, 'band', f'{value} outside frozen band')

    def test_cli_reports_precise_winning_measurement_as_a_number(self):
        index = self.index(cell='IO_DOWN', metric='tPHL_ns')
        value = '2.00000000000000000000000000001'
        rows = self.changed(index, value='precise-value')
        rows_json = json.dumps(rows).replace('"precise-value"', value)
        result = self.cli(rows_json)
        self.assertEqual(result['status'], 0, result)
        key = json.loads(rows_json, parse_float=Decimal)[index]['key']
        self.assertIn({'key': key, 'value': Decimal(value)}, result['extrema'])

    def test_electrical_checks_are_mandatory(self):
        for name in CHECKS:
            with self.subTest(check=name):
                self.rejects(name, 'check failed',
                             rows=self.changed(0, checks=CHECKS | {name: False}))

    def test_non_finite_measurement(self):
        for value in (float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value):
                self.rejects('measurement', 'must be finite', rows=self.changed(0, value=value))

    def test_version_and_metric_pin_binding(self):
        self.rejects('version', 'kit 1.4', rows=self.changed(0, key={'kit_version': '1.4'}))
        self.rejects('matrix', 'unexpected measurement',
                     rows=self.changed(0, key={'pin': 'PAD'}))
        self.rejects('matrix', 'unexpected measurement',
                     rows=self.changed(0, key={'polarity': 'fall'}))

    def test_malformed_schema(self):
        self.rejects('schema', 'must be numeric', rows=self.changed(0, value='2'), status=2)
        self.rejects('schema', 'must be numeric', rows=self.changed(0, value=True), status=2)
        self.rejects('schema', 'row checks', rows=self.changed(0, checks={}), status=2)
        malformed = self.rows[0] | {'key': {'kit_version': '1.6'}}
        self.rejects('schema', 'row key', rows=[malformed], status=2)
        self.rejects('schema', 'bands do not match', status=2,
                     contract=self.contract | {'bands': self.contract['bands'][:-1]})

    def test_schema_validation_precedes_any_policy_refusal(self):
        faulty = self.changed(0, checks=CHECKS | {'readback': False})[0]
        cases = (
            (self.contract, [faulty, None], 'measurement requires exactly these fields'),
            (self.contract, [None, faulty], 'measurement requires exactly these fields'),
            (self.contract, self.changed(0, checks=faulty['checks'], value=[]), 'value must be numeric'),
            (self.contract, self.changed(0, key={'vddc_v': float('nan'), 'metric': 5}), 'metric must match'),
            (self.contract, self.changed(0, source='nominal_inferred', checks=[]), 'row checks requires'),
            (self.contract | {'supported': SUPPORTED + [PROHIBITED]}, None, 'measurements must be an array'),
            (self.contract | {'supported': SUPPORTED[1:]}, None, 'measurements must be an array'),
        )
        for index, (contract, rows, detail) in enumerate(cases):
            with self.subTest(case=index):
                self.rejects('schema', detail, contract=contract, rows=rows, status=2)
                self.assert_refusal(self.cli(json.dumps(rows), json.dumps(contract)), 2, 'schema', detail)

    def test_malformed_measurement_containers_and_checks(self):
        cases = (
            ({}, 'measurements must be an array'),
            ([self.rows[0] | {'extra': None}], 'measurement requires exactly these fields'),
            ([{key: value for key, value in self.rows[0].items() if key != 'value'}],
             'measurement requires exactly these fields'),
            (self.changed(0, key={'extra': None}), 'row key requires exactly these fields'),
            (self.changed(0, checks=CHECKS | {'readback': 1}), 'row checks must be booleans'),
        )
        for rows, detail in cases:
            with self.subTest(detail=detail):
                self.rejects('schema', detail, rows=rows, status=2)

    def test_malformed_contract_fields_and_axes(self):
        bands = self.contract['bands']
        cases = (
            (self.contract | {'extra': None}, 'contract requires exactly these fields'),
            ({key: value for key, value in self.contract.items() if key != 'vddc_v'},
             'contract requires exactly these fields'),
            (self.contract | {'bands': bands + bands[:1]}, 'duplicate band or reversed bounds'),
            (self.contract | {'bands': [bands[0] | {'min': bands[0]['max'] + 1}, *bands[1:]]},
             'duplicate band or reversed bounds'),
            (self.contract | {'supported': SUPPORTED + SUPPORTED[:1]},
             'supported operating point contains duplicate operating points'),
            (self.contract | {'prohibited': [PROHIBITED, PROHIBITED | {'reason': 'Fixture reason.'}]},
             'prohibited operating point contains duplicate operating points'),
            (self.contract | {'vddc_v': [1.0, 0.9, 1.1]}, 'vddc_v requires at least 2 increasing samples'),
            (self.contract | {'input_slew_ns': [0, *SLEWS]},
             'input_slew_ns requires at least 1 increasing samples above 0'),
        )
        for contract, detail in cases:
            with self.subTest(detail=detail):
                self.rejects('schema', detail, contract=contract, status=2)

    def test_cli_duplicate_json_field_in_valid_rows(self):
        valid = json.dumps(self.rows)
        duplicate = valid.replace('"value": ', '"value": 2, "value": ', 1)
        self.assertEqual(self.cli(valid)['status'], 0)
        self.assert_refusal(self.cli(duplicate), 2, 'schema', "duplicate JSON field 'value'")

    def test_cli_statuses_and_clean_restoration(self):
        cases = [
            (json.dumps(self.rows), 0),
            (json.dumps(self.rows[1:]), 1),
            ('[', 2),
            (json.dumps(self.rows), 0),
        ]
        for rows, status in cases:
            with self.subTest(status=status):
                result = self.cli(rows)
                self.assertEqual(result['status'], status, result)
