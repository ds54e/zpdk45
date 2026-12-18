# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the sealed power producer against independent DC and long transients."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from generators.digital.power import bench, inventory
from models.fit import limits
from tests import test_kit55_seal_prep
from tools import code_budget_gate, m2_liberty_reseal as reseal

CELL = 'NOR4_X1'
CORNER = 'ss'


def rising_output(spec):
    return next(e for e in inventory.events(CELL, spec) if e.pin == 'D' and e.q1 > e.q0)


def dc_leakage(sim, spec, state, q):
    sources = bench.static_deck(CELL, spec, CORNER, state, q).split('.control\n')[0]
    log = sim.execute(sources + f'.control\nop\nlet watts = -{sim.voltage} * i(VDD)\n'
                      'print watts\nquit\n.endc\n.end\n')
    return float(re.search(r'(?m)^watts\s*=\s*(\S+)', log)[1])


class PowerLeakageAccountingTests(unittest.TestCase):
    def test_slow_nor4_falling_d_rising_output_matches_long_transient(self):
        nominal, corners, _ = reseal.verified_inputs(None)
        with TemporaryDirectory() as work, patch.object(reseal, 'SCRATCH', Path(work)), \
                patch.object(reseal, 'state_leakage', wraps=reseal.state_leakage) as static:
            sim = reseal.Simulator(Path(work), CELL, CORNER, nominal, corners, reseal.cell_view(CELL)[0])
            spec = sim.specs[CELL]
            event = rising_output(spec)
            before_w = dc_leakage(sim, spec, dict(event.before), event.q0)
            after_w = dc_leakage(sim, spec, event.after(), event.q1)
            for load, expected_fj in ((48., .368), (128., .237)):
                with self.subTest(load=load):
                    row = reseal.event_energy(sim, CELL, event, 2., load)
                    deck = bench.deck(CELL, spec, CORNER, event, 2., load)
                    deck = deck.replace(f'{bench.END_PS}p', f'{bench.END_PS + 48000}p')
                    deck = deck.replace(f'{bench.STOP_PS}p', f'{bench.STOP_PS + 48000}p')
                    extended = bench.measure_log(sim.execute(deck))
                    static_j = 1e-12 * ((bench.CENTER_PS - bench.START_PS) * before_w
                                        + (bench.END_PS + 48000 - bench.CENTER_PS) * after_w)
                    load_j = load * 1e-15 * sim.voltage * (extended['q_after'] - extended['q_before'])
                    self.assertGreater(row['internal_j'], .15e-15)
                    self.assertAlmostEqual(row['internal_j'], expected_fj * 1e-15, delta=.02e-15)
                    self.assertAlmostEqual(row['internal_j'], extended['gross'] - static_j - load_j, delta=.02e-15)
                    self.assertAlmostEqual(row['observations']['idle1'], after_w, delta=max(5e-9, .20 * after_w))
            self.assertEqual(static.call_count, 2)

    def test_unsettled_supply_draw_fails_after_all_windows(self):
        specs = inventory.plan((CELL,))
        event = rising_output(specs[CELL])
        baselines = {(tuple(sorted(event.before)), event.q0): 12e-9,
                     (tuple(sorted(event.after().items())), event.q1): 55e-9}
        measures = dict(gross=1e-13, idle0=12e-9, idle1=431e-9, q_start=0., q_before=0.,
                        q_after=.9, q_end=.9, in_before=.9, in_after=0., output_min=0., output_max=.9)
        log = '\n'.join(f'{key} = {value}' for key, value in measures.items())
        sim = SimpleNamespace(specs=specs, corner=CORNER, voltage=.9, execute=Mock(return_value=log))
        for load, windows in ((4., [0, 12000, 24000, 48000]), (128., [12000, 24000, 48000])):
            with self.subTest(load=load):
                sim.execute.reset_mock()
                with self.assertRaisesRegex(ValueError, 'After-edge supply draw did not settle to static leakage'):
                    reseal.event_energy(sim, CELL, event, 2., load, static_leakage=baselines)
                stops = [int(re.search(r'(?m)^tran \S+ (\d+)p ', call.args[0])[1])
                         for call in sim.execute.call_args_list]
                self.assertEqual(stops, [bench.STOP_PS + window for window in windows])

    def test_frozen_power_table_disclosure(self):
        marker = 'internal-power settling-window artifact'
        projection = limits.Projection
        with patch.object(limits, 'Projection', side_effect=lambda path: projection(path, selected=(4, 5))):
            self.assertNotIn(marker, limits.render())
        fixture = test_kit55_seal_prep.EvidenceCardLines()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch.object(limits, 'Projection', side_effect=lambda path: projection(path, selected=(5, 5))), \
                patch.object(limits, 'v55_lines', return_value=limits.v55_lines(fixture.root)):
            disclosure = next((p for p in limits.render().split('\n\n') if marker in p), '')
        for phrase in (marker, 'v4.0', 'v5.0', '128 fF', 'SS 0.90 V, 125 °C',
                       'unfinished load charging as after-state leakage', 'resealed in v6.0'):
            self.assertIn(phrase, disclosure)
        ratchet = getattr(code_budget_gate, 'LARGE_FILE_RATCHET', None)
        ceiling = ratchet['models/fit/limits.py'] if ratchet is not None else 2664
        self.assertLessEqual(len(Path(limits.__file__).read_text(encoding='utf-8').splitlines()), ceiling)
