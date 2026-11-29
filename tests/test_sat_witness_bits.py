# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the scalar and vector encodings of a single Yosys SAT model."""

import unittest

from checks.digital.paths.combinational import decode_bits


class SatWitnessBitsTests(unittest.TestCase):
    def test_scalar_for_each_signal_and_value(self):
        for bit in (0, 1):
            raw = {'signal': [
                {'name': 'side_bits', 'wave': f'{bit}4'},
                {'name': 'held', 'wave': f'{bit}4'},
            ]}
            for key in ('side_bits', 'held'):
                with self.subTest(key=key, bit=bit):
                    self.assertEqual(decode_bits(raw, ['net'], key), {'net': bit})

    def test_vector_assigns_low_bit_to_first_name(self):
        raw = {'signal': [{'name': 'side_bits', 'wave': '=4', 'data': ['10', '']}]}
        self.assertEqual(decode_bits(raw, ['first', 'second'], 'side_bits'),
                         {'first': 0, 'second': 1})

    def test_invalid_waveform_with_stray_data(self):
        for wave in ('x4', '14'):
            with self.subTest(wave=wave):
                raw = {'signal': [{'name': 'held', 'wave': wave, 'data': ['1', '']}]}
                with self.assertRaisesRegex(ValueError, 'held has an invalid waveform'):
                    decode_bits(raw, ['net'], 'held')

    def test_scalar_has_wrong_width_for_two_names(self):
        raw = {'signal': [{'name': 'side_bits', 'wave': '14'}]}
        with self.assertRaisesRegex(ValueError, 'side_bits must have width 2'):
            decode_bits(raw, ['first', 'second'], 'side_bits')

    def test_duplicate_entries_for_requested_signal(self):
        raw = {'signal': [{'name': 'held', 'wave': '04'}, {'name': 'held', 'wave': '04'}]}
        with self.assertRaisesRegex(ValueError, 'held must have exactly one signal entry'):
            decode_bits(raw, ['net'], 'held')

    def test_missing_requested_signal(self):
        raw = {'signal': [{'name': 'held', 'wave': '14'}]}
        with self.assertRaisesRegex(ValueError, 'side_bits must have exactly one signal entry'):
            decode_bits(raw, ['net'], 'side_bits')

    def test_invalid_vector_payload(self):
        for data, reason in (
            (None, 'must have exactly one vector value'),
            (['10'], 'must have exactly one vector value'),
            (['10', '01'], 'must have exactly one vector value'),
            (['10', '', '01'], 'must have exactly one vector value'),
            (['1x', ''], 'is not a binary assignment'),
            (['', ''], 'is not a binary assignment'),
            (['1', ''], 'must have width 2'),
        ):
            with self.subTest(data=data):
                raw = {'signal': [{'name': 'held', 'wave': '=4', 'data': data}]}
                with self.assertRaisesRegex(ValueError, f'held {reason}'):
                    decode_bits(raw, ['first', 'second'], 'held')
