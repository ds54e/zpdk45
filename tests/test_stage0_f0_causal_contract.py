# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Mathematical, receipt and pinned-ngspice tests for the Stage 0 contract."""
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools import stage0_f0_causal_contract as contract


def observations(values=(3, 9, -1, 13, 5, 17, -8, 24)):
    return {f'{i:03b}': dict(y_v=value, dc_op_v=1.0, c_diag_f=3e-12, g_diag_s=.003)
            for i, value in enumerate(values)}


def sealed(**fields):
    payload = dict(schema_version=1, **fields)
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n'
    return json.dumps({**payload, 'receipt_sha256': sha256(canonical.encode()).hexdigest()}).encode()


def candidate(nfactor=1.5):
    # Project test cards based on BSIM4 defaults, for exercising the live gate.
    return {polarity: {side: dict(binunit=1, vsat=8e4, vth0=threshold, toxe=3e-9, u0=.02, nfactor=nfactor, xw=0)
                       for side in ('short', 'long')}
            for polarity, threshold in (('n', .45), ('p', -.45))}


class CausalContractTests(unittest.TestCase):
    def test_exact_interactions_and_signed_shapley_values(self):
        result = contract.decompose(observations())
        self.assertEqual(list(result['mobius_v'].values()), [3, 6, -4, 8, 2, 6, -9, 12])
        self.assertEqual(result['shapley_v'], {'P': 4.5, 'S': -.5, 'W': 17.0})
        self.assertEqual(result['conservation_residual_v'], 0)

    def test_conservation_gate_checks_float_report(self):
        with self.assertRaisesRegex(ValueError, 'conservation'):
            contract.decompose(observations((0,) * 7 + (1e15,)))

    def test_diagonal_invariance_rejects_dc_and_capacitance_changes(self):
        masks = observations()
        for mask in ('010', '111'):
            for field, value in (('dc_op_v', 1.0 + 2e-9), ('c_diag_f', 3e-12 * (1 + 2e-9))):
                with self.subTest(mask=mask, field=field), self.assertRaisesRegex(ValueError, 'diagonal invariance'):
                    contract.decompose(masks | {mask: masks[mask] | {field: value}})

    def test_invalid_mask_inventory_or_readings(self):
        masks = observations()
        with self.assertRaisesRegex(ValueError, 'masks'):
            contract.decompose({key: value for key, value in masks.items() if key != '001'})
        for field, value in (('c_diag_f', 0), ('g_diag_s', 0), ('y_v', float('nan')), ('dc_op_v', True)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                contract.decompose(masks | {'000': masks['000'] | {field: value}})

    def test_all_receipt_schemas_reject_unknown_fields_and_bad_seals(self):
        examples = {
            contract.CAUSAL_RECEIPT: dict(masks=observations()),
            contract.ASSUMPTION_SENSITIVITY: dict(
                undeclared_bsim4_default_pct=0.0, assumptions=[dict(
                    name='substrate isolation', perturbation='double coupling', nominal_y_v=.01, perturbed_y_v=.02)]),
            contract.ECF_AND_LIMITS: dict(ecf=[dict(name='coupling', value=.03, unit='V')],
                                          limits=[dict(name='coupling', lower=0, upper=.1, unit='V')]),
            contract.MODEL_FORM_LIMITS: dict(
                limits=[dict(name='calibration', model='BSIM4', limitation='No silicon calibration')]),
            contract.OWNERSHIP_LEDGER: dict(double_counted_edges=0, edges=[dict(edge_id='edge_a', owner='substrate')]),
        }
        for name, fields in examples.items():
            with self.subTest(name=name):
                record = contract.validate_receipt(name, sealed(**fields))
                self.assertEqual(record['schema_version'], 1)
                for raw, reason in (
                    (sealed(**fields, unexpected=1), 'fields'),
                    (json.dumps(dict(schema_version=1, **fields)).encode(), 'fields'),
                    (json.dumps(record | {'receipt_sha256': '0' * 64}).encode(), 'SHA-256'),
                ):
                    with self.assertRaisesRegex(ValueError, reason):
                        contract.validate_receipt(name, raw)
                for field in fields.keys() & {'assumptions', 'ecf', 'limits', 'edges'}:
                    with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'nonempty array'):
                        contract.validate_receipt(name, sealed(**(fields | {field: []})))

    def test_receipt_rejects_duplicate_nested_keys_and_nonfinite_tokens(self):
        raw = sealed(masks=observations())
        for spelling, reason in ((b'3, "y_v": 3', 'duplicate'), (b'NaN', 'finite'),
                                 (b'Infinity', 'finite'), (b'1e400', 'finite')):
            with self.subTest(spelling=spelling), self.assertRaisesRegex(ValueError, reason):
                altered = raw.replace(b'"y_v": 3,', b'"y_v": ' + spelling + b',', 1)
                contract.validate_receipt(contract.CAUSAL_RECEIPT, altered)
        masks = observations()
        del masks['000']['g_diag_s']
        with self.assertRaisesRegex(ValueError, '000 must have'):
            contract.validate_receipt(contract.CAUSAL_RECEIPT, sealed(masks=masks))

    def test_default_and_ownership_faults_reject_even_when_resealed(self):
        name = contract.ASSUMPTION_SENSITIVITY
        with self.assertRaisesRegex(ValueError, 'undeclared_bsim4_default_pct'):
            contract.validate_receipt(name, sealed(undeclared_bsim4_default_pct=.1, assumptions=[]))
        raw = sealed(undeclared_bsim4_default_pct=0.0, assumptions=[])
        with self.assertRaisesRegex(ValueError, 'underflows'):
            contract.validate_receipt(name, raw.replace(b'0.0', b'1e-400', 1))
        edge = dict(edge_id='segment-4', owner='substrate')
        ledger = contract.ParasiticOwnershipLedger.from_json(sealed(double_counted_edges=0, edges=[edge]))
        self.assertEqual((ledger.edges, ledger.double_counted_edges), ((('segment-4', 'substrate'),), 0))
        for count, edges, reason in (
            (1, [edge], 'double_counted_edges'), (0, [edge, edge | {'owner': 'wire'}], 'duplicate edge_id'),
            (0, [edge, edge | {'edge_id': 'segment-4 '}], 'edge_id.*whitespace'),
            (0, [edge | {'owner': ' substrate'}], 'owner.*whitespace'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                contract.ParasiticOwnershipLedger.from_json(sealed(double_counted_edges=count, edges=edges))

    def test_ks3_refuses_invalid_card_constraints(self):
        for polarity, side, updates, reason in (
            ('n', 'short', dict(vsat=160001), 'vsat'), ('p', 'long', dict(vsat=100001), 'vsat'),
            ('n', 'long', dict(binunit=2), 'binunit'), ('n', 'short', dict(lvsat=1e6), 'effective vsat'),
            ('p', 'long', dict(wvsat=21000), 'L=0.72 um, W=1 um'),
            ('n', 'short', dict(pvsat=-14401), 'L=0.18 um, W=1 um'),
            ('p', 'long', dict(lvsat=-54000, wvsat=50001), 'L=1.8 um, W=1 um'),
            ('p', 'long', dict(wvsat=-30000, lvsat=32800), 'L=0.72 um, W=1.25 um'),
            ('n', 'short', dict(lint=90e-9), 'positive finite effective'),
            ('p', 'long', dict(wint=.5e-6), 'positive finite effective'),
            ('n', 'short', dict(lint=20e-9, lvsat=14000), 'effective vsat'),
            ('n', 'short', dict(wint=200e-9, wvsat=70000), 'effective vsat'),
            ('n', 'short', dict(at=4e5), 'vsat at T=-40 C'),
            ('p', 'short', dict(vsat=3e4, at=1e5), 'vsat at T=125 C'),
            ('p', 'short', dict(vsat=9e4, tnom=125), 'vsat at T=-40 C'),
            ('n', 'short', dict(tempmod=1), 'requires tempmod=0'),
            *(('n', 'short', {name: -1e-9}, f'geometry offset {name}=0')
              for name in ('xl', 'xw', 'll', 'lw', 'lwl', 'wl', 'ww', 'wwl')),
        ):
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, reason):
                cards = candidate()
                cards[polarity][side].update(dict(at=0) if 'tnom' not in updates else {}, **updates)
                contract.verify_ks3(cards)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Fast mode runs without native EDA tools')
class LiveContractTests(unittest.TestCase):
    def test_coupled_coupon_and_substrate_isolation_control(self):
        receipt, normal = contract.measure_coupon()
        doubled_receipt, doubled = contract.measure_coupon(double_substrate=True)
        for sealed_receipt, results in ((receipt, normal), (doubled_receipt, doubled)):
            contract.validate_receipt(contract.CAUSAL_RECEIPT, json.dumps(sealed_receipt).encode())
            for drift in ('max_dc_shift_v', 'max_c_diag_relative_shift', 'max_g_diag_relative_shift'):
                self.assertLessEqual(results['diagonal_invariance'][drift], 1e-9)
            self.assertLessEqual(results['conservation_residual_v'], 1e-12)
            for row in sealed_receipt['masks'].values():
                self.assertAlmostEqual(row['dc_op_v'], 1.0, delta=1e-9)
                self.assertAlmostEqual(row['c_diag_f'], 3e-12, delta=3e-21)
                self.assertAlmostEqual(row['g_diag_s'], .003, delta=3e-12)
        before, after = normal['shapley_v'], doubled['shapley_v']
        self.assertLess(before['P'], 0)
        self.assertGreater(min(before['W'], before['S']), 0)
        self.assertGreater(after['S'], before['S'])
        self.assertAlmostEqual(after['S'], 2 * before['S'], delta=1e-9)
        self.assertAlmostEqual(after['W'], before['W'], delta=1e-9)
        self.assertAlmostEqual(after['P'], before['P'], delta=1e-9)
        spice = contract._Ngspice()
        deck = contract._coupon_deck('111', False)
        for old, new in (('Cv victim 0 2p', 'Cv victim 0 3p'), ('Vbias bias 0 1', 'Vbias bias 0 1.01')):
            with self.subTest(fault=new), TemporaryDirectory(dir=contract.ROOT / 'build') as temp:
                faulty = contract._measure_mask(spice, Path(temp), deck.replace(old, new))
                with self.assertRaisesRegex(ValueError, 'diagonal invariance'):
                    contract.decompose(receipt['masks'] | {'111': faulty})

        masks = receipt['masks'].copy()
        for mask in ('000', '001', '010', '011'):
            with TemporaryDirectory(dir=contract.ROOT / 'build') as temp:
                faulty = contract._coupon_deck(mask, False) + '\nRcheat victim bias 1'
                masks[mask] = contract._measure_mask(spice, Path(temp), faulty)
        with self.assertRaisesRegex(ValueError, 'conductance diagonal invariance'):
            contract.decompose(masks)

    def test_identical_cards_across_grid(self):
        for nfactor in (1, 1.5):
            with self.subTest(nfactor=nfactor):
                receipt = contract.verify_ks3(candidate(nfactor))
                self.assertEqual(receipt['grid'], dict(widths_um=(1.0, 1.25), temps_c=(-40, 27, 125),
                                 vgs_abs_v=(.3, .9, 1.8), vds_abs_v=(.1, 1.8),
                                 vbs_abs_v={'n': (0.0, .65), 'p': (0.0, .75)}, point_count=144))
                for polarity in ('n', 'p'):
                    result = receipt[polarity]
                    self.assertEqual((result['id_relative_step'], result['gm_relative_step']), (0.0, 0.0))
                    self.assertLessEqual(result['id_log_slope_relative_step'], .005)
                    self.assertEqual(result['selected_models'], dict(short=f'{polarity}thkox.1', long=f'{polarity}thkox.2',
                                     short_seam=f'{polarity}thkox_short.1', long_seam=f'{polarity}thkox_long.2'))
                    self.assertGreater(result['min_c_diag_f'], 0)

    def test_threshold_discontinuities(self):
        for polarity in ('n', 'p'):
            cards = candidate()
            threshold = cards[polarity]['long']['vth0']
            near = r' 0\.00100[1-9]\d*,'
            for delta, detail in ((-23.45e-6, near), (23.45e-6, near), (.05 * threshold, '')):
                cards[polarity]['long']['vth0'] = threshold + delta
                reason = rf'C1 gate failed for {polarity} .*: relative Id step{detail}'
                with self.subTest(polarity=polarity, delta=delta), self.assertRaisesRegex(ValueError, reason):
                    contract.verify_ks3(cards)

    def test_grid_refuses_subthreshold_temperature_and_width_steps(self):
        for updates, axis in ((dict(nfactor=2), r'\|Vgs\|=0\.3'), (dict(kt1=-.4), 'T=-40'),
                              (dict(vth0=.50, wvth0=-.05625), 'W=1 um'),
                              (dict(vth0=.50, wvth0=-.05), 'W=1.25 um')):
            cards = candidate()
            cards['n']['long'].update(updates)
            with self.subTest(updates=updates), self.assertRaisesRegex(
                    ValueError, f'C1 gate failed for n .*{axis}.*: relative Id step'):
                contract.verify_ks3(cards)

    def test_log_slope_faults_with_continuous_seam(self):
        for parameter, coefficient in (('vth0', .15), ('vth0', .02), ('vth0', .005), ('u0', .005)):
            cards = candidate()
            nominal = cards['n']['short'][parameter]
            cards['n']['long'].update({f'l{parameter}': coefficient, parameter: nominal - coefficient / .72})
            with self.subTest(parameter=parameter, coefficient=coefficient), self.assertRaisesRegex(
                    ValueError, 'C1 gate failed for n .*: relative Id log-slope step'):
                contract.verify_ks3(cards)
