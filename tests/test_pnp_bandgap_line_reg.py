# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the ideal buffer's supply sweep claims and clamp behavior."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.manifest import executable
from tools import pnp_bandgap as pnp


class PnpBandgapLineRegTests(unittest.TestCase):
    def test_ideal_buffer_sweep_reports_unmodeled_feedthrough(self):
        metrics = pnp.line_metrics(pnp.SUPPLIES, [1.2186] * 5)
        self.assertIs(metrics['supply_feedthrough_modeled'], False)
        self.assertEqual(metrics['status'], 'not_modeled')
        self.assertEqual(metrics['points'], [(supply, 1.2186) for supply in pnp.SUPPLIES])
        self.assertEqual(metrics['max_mv_per_v'], 0.0)
        self.assertFalse(pnp.line_passes(metrics))
        self.assertTrue(pnp.line_operating_point_passes(metrics))

    def test_modeled_feedthrough_requires_slope_and_nominal_points(self):
        metrics = pnp.line_metrics(pnp.SUPPLIES, [1.2186] * 5)
        self.assertFalse(pnp.line_passes({'points': metrics['points'], 'max_mv_per_v': 0.0}))
        modeled = {'points': metrics['points'], 'supply_feedthrough_modeled': True, 'max_mv_per_v': 2.0}
        self.assertTrue(pnp.line_passes(modeled))
        self.assertFalse(pnp.line_passes(dict(modeled, max_mv_per_v=6.0)))
        for voltage in (1.26, 0.0):
            with self.subTest(voltage=voltage):
                out_of_band = pnp.line_metrics(pnp.SUPPLIES, [1.2186] * 4 + [voltage])
                self.assertFalse(pnp.line_operating_point_passes(out_of_band))
                self.assertFalse(pnp.line_passes(dict(modeled, points=out_of_band['points'])))

    def test_deck_has_ideal_ground_referenced_buffer(self):
        self.assertIn('Ebuffer drive 0 amp 0 1', pnp.bandgap_deck('typ', 1.8).splitlines())

    def test_lower_supply_engages_clamp(self):
        if not Path(executable('ngspice')).is_file():
            self.skipTest('Pinned ngspice is unavailable')
        build = pnp.ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as work:
            spice = pnp.Spice(Path(work))
            nominal, = pnp.dc_bandgap(spice, 'nominal', supply=1.8)
            clamped, = pnp.dc_bandgap(spice, 'clamped', supply=1.2)
        self.assertTrue(pnp.voltage_passes(nominal['v_bg']))
        self.assertAlmostEqual(clamped['ota_v'], 1.2)
        self.assertLess(clamped['v_bg'], 1.21)
        self.assertLess(clamped['v_bg'], nominal['v_bg'])
