# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check signed readings assembled from synthetic reverse-sweep observations."""

from decimal import Decimal
from functools import partial
from itertools import product
import json
import re
import unittest
from unittest.mock import patch

from generators.klayout import release


BODY_STEP_V = Decimal('0.05')
GATE_STEP_V = Decimal('0.01')
HIGH_BODY_MAGNITUDE_SAMPLE = 11
LOW_BODY_MAGNITUDE_SAMPLE = 19


def observations(group, vsb, contract, drain_A, body_A):
    """Voltages are absolute and terminal currents flow into the device."""
    settings = contract['bench']
    direction = 1 if contract['polarity'] == 'nmos' else -1
    body_V = settings['source_and_body_V']
    source_V = body_V + vsb
    for sample, (drain, body) in enumerate(zip(drain_A, body_A, strict=True)):
        gate = float(direction * sample * GATE_STEP_V)
        volts = {'0': 0.0, 'raw': settings['supply_V'], 'celsius': settings['temperature_C'],
                 'source': source_V, 'drain': source_V + direction * 0.1, 'gate': source_V + gate}
        volts.update({pin: volts[net] for pin, net in zip(group.pins.values(), group.nets, strict=True)})

        # At D the force source sinks ID. At S, the two force sources and IS
        # balance. The source force and the B meter then balance at the rail.
        terminal = dict(d=drain, g=0.0, s=-(drain + body), b=body)
        amps = {group.meters[pin]: current for pin, current in terminal.items()}
        amps.update(vdrain=-drain, vgate=0.0, vsource=body, vraw=0.0)
        yield {**{f'v({node})': value for node, value in volts.items()},
               **{f'i({branch})': value for branch, value in amps.items()}}


@unittest.skipIf(release.kit_version() < (1, 2), 'reverse readings require the 1.2 IO devices')
class ThickOxideReverseReadingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import criteria, loaded
        from models.fit.thkox import inputs

        cls.loaded = loaded
        cls.contracts = {p: inputs.contract(p) for p in 'np'}
        cls.ranges = loaded.read_range(inputs.ROOT / loaded.DECLARATION, cls.contracts)['devices']
        cls.fits, cls.threshold_rows = {}, {}
        for polarity in cls.contracts:
            table_path = inputs.ROOT / inputs.frozen(polarity)[0]
            table = json.loads(table_path.read_bytes())
            cls.fits[polarity] = criteria.fit_rows(table)
            for row in table['rows']:
                condition = row['condition']
                if 'criterion_A_per_W_L' in condition:
                    length, = condition['L_nm']
                    cls.threshold_rows[polarity, length] = row['id']

    def setUp(self):
        self.traces, self.expected = {}, {}
        for polarity, contract in self.contracts.items():
            bounds = self.ranges[contract['name']]
            direction = 1 if polarity == 'n' else -1
            endpoint = max(abs(Decimal(str(limit))) for limit in bounds['VSB_V'])
            rail_span = max(abs(Decimal(str(limit))) for limit in bounds['VGB_V'])
            widths = contract['parameters']['W']
            lengths = sorted(contract['parameters']['L']['values'])
            for geometry, (width, length) in enumerate(product((widths['min'], widths['max']), lengths)):
                key = polarity, width, length
                traces = self.traces[key] = {}
                expected = self.expected[key] = {}
                target = 100e-9 * width / length
                for index in range(int(endpoint / BODY_STEP_V) + 1):
                    bias = index * BODY_STEP_V
                    vsb = float(direction * bias)
                    count = 1 + int((rail_span - bias) / GATE_STEP_V)
                    # Four different crossings per bias and room to move one by a sample.
                    lower = (20 if polarity == 'n' else 24) + geometry + 5 * index
                    self.assertLess(lower + 1, count - 1)
                    signed_target = direction * target
                    drain = ([signed_target / 4] * lower + [signed_target / 2, 2 * signed_target]
                             + [3 * signed_target] * (count - lower - 2))

                    # Synthetic currents for report coverage, with both extrema in the interior.
                    body = [-direction * 100e-12] * count
                    body[HIGH_BODY_MAGNITUDE_SAMPLE] = -direction * (200 + 5 * index + 4 * geometry) * 1e-12
                    body[LOW_BODY_MAGNITUDE_SAMPLE] = -direction * (40 + 2 * index + geometry) * 1e-12
                    traces[vsb] = drain, body
                    expected[vsb] = dict(Vth_V=float(direction * (lower + Decimal('0.5')) * GATE_STEP_V),
                                         threshold_ID_A=target, IB_min_A=min(body), IB_max_A=max(body))

    def acquire(self, contract, traces, circuit, analyses, *_):
        analyses_expected = [(f'vsb_{index:02}', len(drain))
                             for index, (drain, _) in enumerate(traces.values())]
        self.assertEqual([(label, count) for label, _, count in analyses], analyses_expected)
        group = circuit.banks['dut']
        for (label, _), (vsb, (drain, body)) in zip(analyses_expected, traces.items(), strict=True):
            yield label, list(observations(group, vsb, contract, drain, body))

    def score(self):
        reports = {}
        for key, traces in self.traces.items():
            polarity, width, length = key
            contract = self.contracts[polarity]
            audit = self.loaded.Audit()
            with patch.object(self.loaded, 'solve', partial(self.acquire, contract, traces)):
                report = self.loaded.sweep(None, release.ROOT / 'build', (), contract, width, length,
                                           self.fits[polarity], self.ranges[contract['name']], audit)
            self.assertEqual(audit.failures, [], key)
            # Keep the step records while releasing the raw samples before the next sweep.
            for step in report['steps']:
                del step['samples']
            reports[key] = report
        return reports

    def assert_readings(self, reports):
        self.assertCountEqual(reports.keys(), self.expected.keys())
        for key, expected in self.expected.items():
            polarity, width, length = key
            device = self.contracts[polarity]['name']
            size = f'{polarity}MOS {device} W={width:g} nm L={length:g} nm'
            report = reports[key]
            self.assertEqual((report['device'], report['W_nm'], report['L_nm']), (device, width, length), size)
            self.assertEqual(report['threshold_row'], self.threshold_rows[polarity, length], size)
            self.assertEqual([step['VSB_V'] for step in report['steps']], list(expected), f'{size} VSB_V')
            by_bias = {step['VSB_V']: step for step in report['steps']}
            for vsb, readings in expected.items():
                for field, value in readings.items():
                    where = f'{field} for {size} at VSB={vsb:g} V'
                    actual = by_bias[vsb][field]
                    self.assertIsInstance(actual, (int, float), where)
                    delta = 1e-12 if field == 'Vth_V' else 1e-18
                    self.assertAlmostEqual(actual, value, delta=delta, msg=where)

    def test_signed_crossings_and_body_extrema(self):
        reports = self.score()
        self.assert_readings(reports)

        polarity, width, length = key = max(key for key in reports if key[0] == 'p')
        vsb = -0.30
        step, = (step for step in reports[key]['steps'] if step['VSB_V'] == vsb)
        device = self.contracts[polarity]['name']
        for field, replacement in [('Vth_V', abs(step['Vth_V'])), ('IB_min_A', step['IB_max_A'])]:
            with self.subTest(field=field), patch.dict(step, {field: replacement}):
                diagnostic = f'{field} for pMOS {device} W={width:g} nm L={length:g} nm at VSB={vsb:g} V'
                with self.assertRaisesRegex(AssertionError, re.escape(diagnostic) + '$'):
                    self.assert_readings(reports)

    def test_input_changes_move_only_the_corresponding_reading(self):
        key = max(key for key in self.traces if key[0] == 'p')
        vsb = -0.30
        drain, _ = self.traces[key][vsb]
        expected = self.expected[key][vsb]
        lower = drain.index(-expected['threshold_ID_A'] / 2)
        crossing = slice(lower, lower + 3)
        original = drain[crossing]
        try:
            drain[crossing] = drain[lower - 1:lower + 2]
            with patch.dict(expected, Vth_V=expected['Vth_V'] - float(GATE_STEP_V)):
                self.assert_readings(self.score())
        finally:
            drain[crossing] = original

        key = min(key for key in self.traces if key[0] == 'n')
        vsb = 0.20
        _, body = self.traces[key][vsb]
        original = body[HIGH_BODY_MAGNITUDE_SAMPLE]
        try:
            body[HIGH_BODY_MAGNITUDE_SAMPLE] = 1.5 * original
            # observations() compensates this change in the terminal source current.
            with patch.dict(self.expected[key][vsb], IB_min_A=body[HIGH_BODY_MAGNITUDE_SAMPLE]):
                self.assert_readings(self.score())
        finally:
            body[HIGH_BODY_MAGNITUDE_SAMPLE] = original
        self.assert_readings(self.score())
