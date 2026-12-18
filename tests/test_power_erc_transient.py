# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Power ERC checks for supply edges after multiple rails have settled."""
import unittest

from tests.test_power_erc import BULK, CORE, IO, VOLTAGE, audit, subcircuit


RAILS = {'domains': {'core': CORE, 'io': IO, 'aux': dict(IO, power='VDDA', ground='VSSA')}}


def mixed_precharge(device, io='VDDIO', aux='VDDA'):
    # VDD and VDDIO slowly bias G through A and B. The late VDDA edge
    # couples through P before the bleed resistor can discharge it.
    return subcircuit('xtop VDD VSS VDDIO VSSIO VDDA VSSA',
                      f'Rio {io} A 100k', 'Rcore VDD B 100k',
                      'Cio A G 1p', 'Ccore B G 1p', 'Ckick P G 1p',
                      f'Caux {aux} P 2p', 'Cp P VSS 1p', 'Rbleed P VSS 1k',
                      'Csh G VSS 1p', 'Cnode NODE VSS 1p', device)


class PowerErcTransientTests(unittest.TestCase):
    def test_well_and_io_settled_before_auxiliary_edge(self):
        device = 'Xcap NODE G NODE VDD pfet_thkox_x W=1u L=180n M=1'
        for io, aux, expected in (('VDDIO', 'VDDA', [(BULK, 'xtop/Xcap', 'B', 'aux,io')]),
                                  ('0', 'VDDA', []), ('VDDIO', '0', [])):
            with self.subTest(io=io, aux=aux):
                code, result = audit(mixed_precharge(device, io, aux), RAILS)
                self.assertEqual(code, int(bool(expected)), result)
                self.assertEqual([(v['rule'], v['instance'], v['terminal'], v['domain'])
                                  for v in result['violations']], expected)

    def test_two_settled_rails_lift_gate_above_core_oxide_limit(self):
        code, result = audit(mixed_precharge('Xcap VSS G VSS VSS nfet_core_x'), RAILS)
        self.assertEqual(code, 1, result)
        finding, = result['violations']
        self.assertEqual((finding['rule'], finding['instance'], finding['terminal']),
                         (VOLTAGE, 'xtop/Xcap', 'G'))
