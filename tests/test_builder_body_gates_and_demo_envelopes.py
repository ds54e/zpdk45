# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live ngspice controls for body-bias qualification and demo operating limits."""
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch
import warnings

from examples.analog.sim import benches, netlist
from models.fit import v40_lib_builder as builder
from tests.test_v40_m1_lib_builder import canonical, fixture
from tools import pnp_bandgap as pnp

SHIPPED = builder.LIB_DIR / 'v40' / builder.LIB_NAME
BASE = builder.LIB_DIR / 'zpdk45.lib'
CORE = ('nfet_core', 'pfet_core')


class LiveBenches(unittest.TestCase):
    def setUp(self):
        build = builder.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='body-gates-', dir=build)))


class BodyGates(LiveBenches):
    def setUp(self):
        super().setUp()
        self.sim = builder.Ngspice(self.work)

    def test_strong_inversion_body_ac_drive(self):
        with self.assertRaises(builder.Rejected) as rejected:
            builder.check_strong_inversion_cgb(SHIPPED, self.sim)
        diagnostic = str(rejected.exception)
        self.assertRegex(diagnostic, r'nfet_core \|Vds\|=0 V: Cgb=-3\.67\d+e-15 F')
        self.assertRegex(diagnostic, r'nfet_core \|Vds\|=1 V: .*Cgs=1\.53\d+e-14 F .*Cgg=1\.26\d+e-14 F')
        self.assertIn('nfet_hvt |Vds|=0 V', diagnostic)
        self.assertIn('pfet_hvt |Vds|=0 V', diagnostic)

        control = self.work / 'zero_k2.lib'
        revised, count = re.subn(r'(?m)^\+ k2=\S+', '+ k2=0', SHIPPED.read_text())
        self.assertGreater(count, 0)
        control.write_text(revised)
        for path, expected_cgb_ff in ((BASE, 0.6083), (control, 0.0738)):
            with self.subTest(library=path.name):
                result = builder.check_strong_inversion_cgb(path, self.sim, families=CORE)
                self.assertAlmostEqual(result['nfet_core'][0]['cgb_f'] * 1e15, expected_cgb_ff, places=3)
                for family in CORE:
                    self.assertEqual(set(result[family]), {0, 1})
                    for row in result[family].values():
                        self.assertGreater(row['cgb_f'], 0)
                        self.assertLessEqual(row['cgs_f'], row['cgg_f'])

    def test_short_channel_reverse_bias(self):
        with self.assertRaises(builder.Rejected) as rejected:
            builder.check_reverse_body_effect(SHIPPED, self.sim)
        diagnostic = str(rejected.exception)
        self.assertRegex(diagnostic, r'pfet_core L=50 nm Ioff: .*\(23\.7\d*x\)')
        self.assertRegex(diagnostic, r'pfet_core L=50 nm Ion: .*\(1\.40\d*x\)')
        self.assertIn('pfet_hvt L=50 nm Ioff', diagnostic)
        self.assertIn('pfet_hvt L=50 nm Ion', diagnostic)
        long_channel = builder.check_reverse_body_effect(SHIPPED, self.sim, length_m=1e-6)
        self.assertEqual(set(long_channel), set(builder.BODY_GATE_FAMILIES))
        for row in long_channel.values():
            self.assertLess(row['ioff_reverse_a'], row['ioff_zero_a'])
            self.assertLess(row['ion_reverse_a'], row['ion_zero_a'])

    def test_builder_cli_runs_opt_in_gate_before_publication(self):
        inbox = self.work / 'inbox'
        inbox.mkdir()
        for family, card in fixture().items():
            if family == 'nfet_core':
                card['params']['bin_long']['k2'] = 0.206
            card['card_sha256'] = builder.digest(canonical(card['params']))
            (inbox / f'{family}.json').write_bytes(canonical(card))
        out = self.work / 'rejected'
        command = [sys.executable, '-B', '-m', 'models.fit.v40_lib_builder', str(inbox),
                   '--out', str(out), '--qualify-body-bias']
        result = subprocess.run(command, cwd=builder.ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('Strong-inversion Cgb gate failed: nfet_core', result.stderr)
        self.assertFalse(out.exists())


class DemoEnvelopes(LiveBenches):
    def test_bandgap_startup_ramp_limit(self):
        spice = pnp.Spice(self.work)
        nominal = pnp.dc_bandgap(spice, 'nominal')[0]['v_bg']
        self.assertEqual(pnp.SUPPORTED_STARTUP_RAMP_MAX_S, 1.3e-3)
        self.assertEqual(pnp.bandgap_deck('typ', pnp.VDD, transient=True),
                         pnp.bandgap_deck('typ', pnp.VDD, transient=True, ramp_s=100e-6))
        for ramp in (100e-6, pnp.SUPPORTED_STARTUP_RAMP_MAX_S):
            with self.subTest(ramp_s=ramp), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                metrics = pnp.run_startup(spice, nominal, ramp_s=ramp)
                self.assertEqual(caught, [])
                self.assertTrue(pnp.startup_passes(metrics), metrics)
                self.assertAlmostEqual(metrics['final_v_bg'], 1.219, places=3)
                self.assertGreater(metrics['peak_startup_current_a'], 0)
        warning = r'Startup ramp 1\.5 ms exceeds the supported 1\.3 ms maximum at 1\.8 V'
        with self.assertWarnsRegex(RuntimeWarning, warning):
            stalled = pnp.run_startup(spice, nominal, ramp_s=1.5e-3)
        self.assertFalse(pnp.startup_passes(stalled), stalled)
        self.assertLess(stalled['max_abs_v_bg'], 1e-3)
        self.assertLessEqual(stalled['peak_startup_current_a'], 1e-12)
        for invalid in (0, -1e-3, float('nan'), float('inf')):
            with self.subTest(ramp_s=invalid), self.assertRaisesRegex(ValueError, 'finite and positive'):
                pnp.bandgap_deck('typ', pnp.VDD, transient=True, ramp_s=invalid)

    def test_bandgap_drawn_emitter_resistance_exceeds_schematic_limit(self):
        spice = pnp.Spice(self.work)
        nominal = pnp.dc_bandgap(spice, 'nominal')[0]['v_bg']
        ideal = pnp.run_corners(spice, nominal)['max_v_bg_relative_shift']
        report = pnp.emitter_routing_sensitivity(spice, ideal)
        self.assertAlmostEqual(report['ideal_wire_relative_shift'] * 100, 0.4547, places=4)
        self.assertAlmostEqual(report['drawn_emitter_relative_shift'] * 100, 0.5808, places=4)
        self.assertLess(ideal, report['poly_corner_spread_limit'])
        self.assertGreater(report['drawn_emitter_relative_shift'], report['poly_corner_spread_limit'])
        self.assertFalse(report['drawn_emitter_passes'])
        resistances = pnp.emitter_routing_resistances()
        self.assertAlmostEqual(resistances['center_access_ohm'], 44.93, places=2)
        self.assertEqual(len(resistances['outer_links_ohm']), 7)
        for resistance in resistances['outer_links_ohm']:
            self.assertAlmostEqual(resistance, 20.80, places=2)

    def test_single_die_comparator_input_ceiling(self):
        sim = builder.Ngspice(self.work)
        plan = builder.ROOT / 'examples/mixed/single_die/pin_plan.toml'
        rail = Decimal(str(tomllib.loads(plan.read_text())['domains']['ANALOG']['volts']))
        self.assertEqual(rail, Decimal('0.75'))
        schematic = netlist.render(netlist.load('comparator'))
        cases = ((rail, 0.50, True), (rail, 0.65, True), (rail, 0.72, False),
                 (benches.SUPPLY_V, 0.72, True))
        for supply, vin, trips in cases:
            with self.subTest(supply=supply, vin=vin), patch.object(benches, 'SUPPLY_V', supply):
                circuit, meta = benches.deck('comparator_mid', schematic, library_dir=builder.LIB_DIR,
                                              comparator_vin=vin)
                waveform = self.work / meta['waveform']
                waveform.unlink(missing_ok=True)
                sim.run('-b', circuit)
                with waveform.open() as stream:
                    self.assertEqual(next(stream).split(), meta['columns'])
                    column = meta['columns'].index('cmp_v')
                    samples = [float(line.split()[column]) for line in stream]
                self.assertLess(samples[0], 0.1)
                if trips:
                    self.assertGreater(samples[-1], 0.99 * float(supply))
                else:
                    self.assertLess(max(samples), 0.1)
