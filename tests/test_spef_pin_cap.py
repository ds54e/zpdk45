# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the pin-capacitance policy on a complete one-net SPEF."""

import unittest

from checks.digital.paths.physical import read_spef


SPEF = """*SPEF "ieee 1481-1999"
*DESIGN "tiny"
*PROGRAM "PIN_CAP NONE"
// *DESIGN_FLOW "PIN_CAP INPUT_OUTPUT"
{design_flow}
*DELIMITER :
*C_UNIT 1 FF
*R_UNIT 1 OHM
*PORTS
q O
*D_NET q 1
*CONN
*P q O
*CAP
1 q 1
*END
"""


class SpefPinCapTests(unittest.TestCase):
    def test_pin_cap_none_in_either_field_order(self):
        scope, policy = '"NAME_SCOPE LOCAL"', '"PIN_CAP NONE"'
        for first, second in ((scope, policy), (policy, scope)):
            with self.subTest(first=first):
                design_flow = (f'*DESIGN_FLOW {first} /* "PIN_CAP INPUT_OUTPUT" */\n'
                               f'    "NOTE PIN_CAP INPUT_OUTPUT" {second}')
                spef = read_spef(SPEF.format(design_flow=design_flow))
                self.assertEqual(set(spef.wires), {'q'})
                self.assertEqual(spef.wires['q'].capacitors, {'q': 1.})
                self.assertEqual(spef.wires['q'].terminals, {'q': 'O'})

    def test_unrelated_declaration_after_policy(self):
        design_flow = '*DESIGN_FLOW "PIN_CAP NONE"\n*DESIGN_FLOW "NAME_SCOPE LOCAL"'
        spef = read_spef(SPEF.format(design_flow=design_flow))
        self.assertEqual(spef.wires['q'].capacitors, {'q': 1.})

    def test_rejects_ambiguous_or_missing_pin_cap(self):
        for design_flow in (
            '*DESIGN_FLOW "PIN_CAP NONE" "PIN_CAP INPUT_OUTPUT"',
            '*DESIGN_FLOW "PIN_CAP INPUT_OUTPUT" "PIN_CAP NONE"',
            '*DESIGN_FLOW "PIN_CAP NONE" "PIN_CAP NONE"',
            '*DESIGN_FLOW "NAME_SCOPE LOCAL"',
            '*DESIGN_FLOW "PIN_CAP NONE"\n*DESIGN_FLOW "PIN_CAP INPUT_OUTPUT"',
            '*DESIGN_FLOW "PIN_CAP INPUT_OUTPUT"\n*DESIGN_FLOW "PIN_CAP NONE"',
            '*DESIGN_FLOW "PIN_CAP NONE"\n*DESIGN_FLOW "PIN_CAP NONE"',
        ):
            with self.subTest(design_flow=design_flow):
                with self.assertRaisesRegex(ValueError, r'\bPIN_CAP\b'):
                    read_spef(SPEF.format(design_flow=design_flow))

    def test_pin_cap_must_precede_first_net(self):
        text = SPEF.format(design_flow='') + '*DESIGN_FLOW "PIN_CAP NONE"\n'
        with self.assertRaisesRegex(ValueError, r'\bPIN_CAP\b'):
            read_spef(text)
