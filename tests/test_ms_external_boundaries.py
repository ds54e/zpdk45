# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify mixed-signal boundary declarations and the two ledger verdicts."""
import ast
from hashlib import sha256
from pathlib import Path
import unittest
from checks.digital.harvest_replay import body_digest
from generators.mixed import external_boundaries as audit

NETLIST = """* Mixed-signal boundary fixture
VDD src 0 DC 1
Rpkg src sense 1
Lpkg sense Vdd 1n
Vclk Clk 0 PULSE(0 1 1ns ; rise and fall on continuation
* Bcomment internal 0 V=1
+ 1ns 3ns 6ns 10ns)
Vin In 0 PWL(0 0 10n 1)
Cload Out 0 1p
.if (1)\nVref ref 0 1\n.else\nVref ref 0 0.9\n.endif
.if (1)\nRbias Out 0 10GOhm\n.elseif (0)\nrbias Out 0 20g\n.else\nRbias Out 0 30g\n.endif
Iprobe Out 0 DC 0
Xdut Vdd In Out dut
.subckt dut vdd in out
Mout out in 0 0 nfet w=1u l=50n
.ends
.control
print "quoted ; // text" ; comment
run
.endc
.end
"""
PINS = ['VDD', 'clk', 'IN', 'out', 'ref']
BIAS = {'category': audit.DC_BIAS, 'lsb_sensitivity_100x': 0.005}
BOUNDARIES = {**dict.fromkeys(('vdd', 'rpkg', 'lpkg', 'vref'), audit.SUPPLY), 'vclk': audit.CLOCK,
              'vin': audit.STIMULUS, 'cload': audit.STIMULUS, 'rbias': BIAS, 'iprobe': audit.PROBE}

class ExternalBoundaryTests(unittest.TestCase):
    def classify(self, text, claims=None, strict=True):
        return audit.classify_netlist(text, PINS, claims or {}, require_zero_dut_substitutes=strict)

    def test_external_only_passes_both_stages_and_seals_the_context(self):
        receipts = [self.classify(NETLIST, BOUNDARIES, gate) for gate in (False, True)]
        for receipt in receipts:
            self.assertEqual(receipt['verdict'], 'PASS')
            self.assertEqual(receipt['metrics'], dict(waveform_bytes_retained=0, external_boundary_count=9,
                                                     dut_ideal_substitute_count=0, unlisted_element_count=0))
            self.assertEqual(receipt['netlist_sha256'], sha256(NETLIST.encode()).hexdigest())
            self.assertEqual(receipt['sha256'], body_digest({k: v for k, v in receipt.items() if k != 'sha256'}))
            self.assertEqual(receipt['top_pins'], sorted(pin.lower() for pin in PINS))
            self.assertEqual(receipt['declared_boundaries']['rbias'], [audit.DC_BIAS, 0.005])
        self.assertNotEqual(receipts[0]['sha256'], receipts[1]['sha256'])

    def test_substitutes_and_unlisted_cards(self):
        for text, element, category in (
                ('.subckt bootstrap_drive in out\nBboost out 0 V=v(in)*2\n.ends', 'bootstrap_drive/Bboost', audit.DUT),
                ('Vdrive hidden 0 PWL(0 0 1n 1)', 'Vdrive', audit.STIMULUS),
                ('Sboot out 0 clk 0 sw', 'Sboot', audit.DUT), ('Acode out gain', 'Acode', audit.DUT),
                ('Wswitch out 0 VDD sw', 'Wswitch', audit.DUT), ('Tline in 0 out 0 Z0=50 TD=1n', 'Tline', audit.DUT)):
            with self.subTest(element=element):
                self.assertEqual(self.classify(text)['unlisted_elements'], [element])
                for strict, verdict in ((False, 'PASS'), (True, 'FAIL')):
                    receipt = self.classify(text, {element.lower(): category}, strict)
                    self.assertEqual(receipt['verdict'], verdict)
                    self.assertEqual(receipt['dut_substitutes'], [element])
                    self.assertEqual(receipt['metrics']['external_boundary_count'], 0)
                    self.assertIn('dut_ideal_substitute_count=1', receipt['summary'])

    def test_extracted_exemption_is_sealed_and_scopes_cannot_collide(self):
        text = ('.subckt pex a b\n.if (1)\nRwire a b 10\n.elseif (0)\nCwire b 0 1f\n.else\n.param unused=0\n.endif\n.ends\n')
        claims = {'pex': audit.EXTRACTED_RC}
        record = self.classify(text, claims)
        self.assertEqual((record['verdict'], record['extracted_exempt_elements']), ('PASS', ['pex/Rwire', 'pex/Cwire']))
        bad = self.classify(text.replace('.else\n', '.else\nBcheat b 0 I=1\n'), claims)
        self.assertEqual((bad['verdict'], bad['unlisted_elements']), ('FAIL', ['pex/Bcheat']))
        with self.assertRaisesRegex(ValueError, 'ambiguous SPICE subcircuit'):
            self.classify(text.replace('pex', 'core/pex') + '.subckt core a b\n' + text + '.ends', {'core/pex': audit.EXTRACTED_RC})

    def test_dc_convergence_guards(self):
        for value, proof in (('1G', .005), ('1e10farads', .005), ('10G', .05), ('10G', .01), ('10G', None),
                             ('10G', -.01), ('10G', True), ('10G', float('nan')), ('10G', float('inf')),
                             ('10G m=100', .005), ('1e999', .005)):
            with self.subTest(value=value, proof=proof):
                record = self.classify(f'Rbias Out 0 {value}', {'rbias': {**BIAS, 'lsb_sensitivity_100x': proof}})
                self.assertEqual((record['verdict'], record['invalid_boundaries']), ('FAIL', ['Rbias']))

    def test_package_links_must_be_in_series_with_a_declared_supply(self):
        for cards in ('VDD vdd 0 1\nRpkg vdd 0 1', 'VDD vdd 0 1\nRpkg in out 1', 'Rpkg vdd out 1',
                      'VDD src 0 1\nRpkg src vdd 1\nXdut out in vdd src dut', 'VDD src 0 1\nRpkg src 0 1',
                      'VDD xdut.bit 0 1\nRpkg xdut.bit vdd 1\nXdut vdd cell\n.subckt cell p\nRwire bit p 1\n.ends'):
            with self.subTest(cards=cards):
                receipt = self.classify(cards, dict(BOUNDARIES, cell=audit.EXTRACTED_RC), strict=False)
                self.assertEqual((receipt['verdict'], receipt['invalid_boundaries']), ('FAIL', ['Rpkg']))
    def test_unscanned_input_and_mutations_fail(self):
        self.assertEqual(audit._cards('print "a; // b" ; discard'), ['print "a; // b"'])
        for cards in ('', '.include "external ; cards.sp"', '.incpslt source.sp', '.lib models.lib tt', '.lib legacy.lib',
                      '.splice source.sp', '*# alter rbias=1', '.if (1)\nRbias out 0 20g\n.endif', 'Vref ref 0 1\nVref ref 0 0.9',
                      '.control\nalter rbias=1\nop\n.endc', '.control\nsource other.sp\n.endc'):
            with self.subTest(cards=cards):
                self.assertEqual(self.classify(cards + '\nRbias out 0 10g' if cards else '', BOUNDARIES)['verdict'], 'FAIL')
        with self.assertRaisesRegex(ValueError, 'unterminated SPICE string'):
            self.classify('Vclk clk 0 "unterminated ; comment', BOUNDARIES)
    def test_invalid_finite_edge_clocks_and_voltage_probes(self):
        for cards in ('Vclk clk 0 PULSE(0 1 0 0 1n 2n 6n)', 'Vclk clk 0 PWL(0 0 1n 1 1n 0)',
                      'Vclk clk 0 PULSE(0 1 0 1e999 1n 2n 6n)', 'Vclk clk 0 PULSE(0 1 0 1n 1n 100n 10n)',
                      'Vclk clk 0 PULSE(0 1 0 1n 1n 5n 10n .25)', 'Vclk clk 0 PULSE(0 1 -100n 1n 1n 5n 10n 1)',
                      'Vclk clk 0 PWL()', 'Vclk clk 0 PWL(-2n 0 -1n 1 0 0 10n 0)',
                      'Vclk clk 0 PWL(0 0 1n 1 2n 0)\nVtwo in 0 PWL(0 0 1n 1 2n 0)',
                      'Iprobe out 0 1n', 'Vprobe out 0 0', 'Vin in 0 PWL(0 0 1n NaN)', 'Rin in out 1'):
            with self.subTest(cards=cards):
                claims = dict(BOUNDARIES, vtwo=audit.CLOCK, vprobe=audit.PROBE, rin=audit.STIMULUS)
                self.assertEqual(self.classify(cards, claims)['verdict'], 'FAIL')
        for wave in ('PWL(0 0 1n 1 2n 0)', 'PULSE(0 1 0 1n 1n 5n 10n 1.8)', 'PULSE(0 1 0 1n 1n 5n 10n 10.7)'):
            self.assertEqual(self.classify(f'Vclk clk 0 {wave}', BOUNDARIES)['verdict'], 'PASS', wave)
    def test_production_imports_and_grammar(self):
        tree = ast.parse(Path(audit.__file__).read_text(), feature_version=(3, 9))
        imports = [name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names]
        imports += [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module]
        self.assertFalse([name for name in imports if name.split('.')[0] == 'checks'])
        ast.parse(Path(__file__).read_text(), feature_version=(3, 9))
