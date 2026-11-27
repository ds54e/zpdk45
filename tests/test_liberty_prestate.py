# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Finite pre-state reachability and opt-in timing stimuli."""
from dataclasses import replace
from decimal import Decimal
import unittest

from generators.digital.liberty import bench as shipped_bench, config
from generators.digital.liberty.prestate import bench, topology


class PreStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = config.contracts(('XOR2_X1', 'NAND2_X1'))

    def arc(self, cell, pin, side):
        return next(arc for arc in self.specs[cell]['arcs']
                    if arc['source'] == pin and arc['side'] == side)

    def test_xor_retains_charge_on_the_disconnected_nmos_stack(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        nodes = topology.internal_nodes(cell)
        self.assertEqual(nodes, ('AB', 'BB', 'NX', 'NY', 'PX'))
        before, after = topology.arc_vectors(cell, arc, True)
        self.assertEqual((before, after), ((0, 0), (0, 1)))
        start = topology.snapshots(cell)[before]
        self.assertEqual(start.driven, ('H', 'H', '?', 'L', 'H'))
        self.assertEqual(start.floating, ((nodes.index('NX'),),))
        self.assertEqual(topology.pre_states(cell, arc, True), (
            topology.PreState(((0, 1), (0, 0)), ('H', 'H', 'h', 'L', 'H')),
            topology.PreState(((1, 0), (0, 0)), ('H', 'H', 'L', 'L', 'H')),
            topology.PreState(((0, 0), (0, 1), (0, 0)), ('H', 'H', '?+h', 'L', 'H')),
            topology.PreState(((1, 0), (0, 1), (0, 0)), ('H', 'H', 'L+h', 'L', 'H')),
        ))
        self.assertEqual({state.levels[nodes.index('NX')] for state in topology.pre_states(cell, arc, False)},
                         {'?+h', 'L+h'})

    def test_nand_series_node_remembers_charge_when_pass_limited(self):
        cell = 'NAND2_X1'
        a = self.arc(cell, 'A', {'B': 1})
        b = self.arc(cell, 'B', {'A': 1})
        self.assertEqual(topology.internal_nodes(cell), ('NX',))
        self.assertEqual(topology.snapshots(cell)[(0, 1)].driven, ('h',))
        self.assertEqual(topology.snapshots(cell)[(1, 0)].driven, ('L',))
        self.assertEqual(topology.pre_states(cell, a, True), (
            topology.PreState(((0, 0), (0, 1)), ('?+h',)),
            topology.PreState(((1, 0), (0, 1)), ('L+h',)),
        ))
        for arc, rising in ((a, False), (b, True), (b, False)):
            self.assertEqual(topology.pre_states(cell, arc, rising), ())
        self.assertEqual(topology.reachable(cell)[(0, 0), ('h',)], ((0, 1), (0, 0)))
        self.assertEqual(topology.reachable(cell)[(0, 0), ('L',)], ((1, 0), (0, 0)))

    def test_unpowered_connected_nand_nodes_can_share_charge(self):
        cell = 'NAND3_X1'
        self.assertEqual(topology.internal_nodes(cell), ('NX', 'NY'))
        witness = topology.reachable(cell)[(0, 1, 0), ('L+h', 'L+h')]
        self.assertEqual(witness, ((1, 0, 1), (0, 1, 0)))
        graph = topology.snapshots(cell)
        self.assertEqual(graph[witness[0]].driven, ('L', 'h'))
        self.assertEqual(graph[witness[-1]].floating, ((0, 1),))

    def test_flip_flop_candidate_paths_follow_the_closed_latch(self):
        cell = 'DFFR_X2'
        stable = topology.storage_snapshots(cell)
        before = stable[(1, 0, 1)][0]
        after = stable[(1, 1, 1)][1]
        self.assertIn('SRNF0', {row[0] for row in before.channels})
        self.assertIn('SINF0', {row[0] for row in after.channels})
        self.assertEqual(before.floating, ())
        self.assertEqual(after.floating, ())
        self.assertTrue(stable[(0, 0, 0)][0].floating)
        histories = topology.storage_histories(cell)
        reset_released = [levels for key, levels in histories if key == ((0, 0, 1), 1)]
        self.assertEqual(len(reset_released), 1)
        self.assertEqual(reset_released[0][topology.internal_nodes(cell).index('M0X')], 'L+h')

    def test_default_delegates_for_both_grids_and_all_corners(self):
        for cell, spec in self.specs.items():
            for arc in spec['arcs']:
                for rising in (True, False):
                    for grid in config.GRIDS.values():
                        for slew, load in zip(grid.slews_ps, grid.loads_ff):
                            for corner in config.CORNERS:
                                args = cell, arc, rising, slew, load, self.specs, corner
                                with self.subTest(args=args[:5], corner=corner, grid=grid):
                                    self.assertEqual(bench.logic_deck(*args, grid=grid),
                                                     shipped_bench.logic_deck(*args, grid=grid))

    def test_conditioned_deck_only_counts_crossings_of_the_timed_edge(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        charged = topology.pre_states(cell, arc, True)[0]
        for grid in config.GRIDS.values():
            for slew in grid.slews_ps:
                for load in grid.loads_ff:
                    for corner in config.CORNERS:
                        with self.subTest(slew=slew, load=load, corner=corner):
                            deck = bench.logic_deck(cell, arc, True, slew, load, self.specs, corner,
                                                    grid=grid, pre_state=charged)
                            high = config.corner_conditions(corner)[0]
                            stimulus = next(line for line in deck.splitlines() if line.startswith('VB '))
                            pieces = stimulus.split('PWL(')[1][:-1].split()
                            self.assertEqual(list(map(float, pieces[1::2])), [high, high, 0, 0, high, high])
                            interval, launch = 500, 1000
                            times = [float(t[:-1]) for t in pieces[::2]]
                            self.assertEqual(times[:2], [0, interval])
                            self.assertAlmostEqual(times[2] - interval, bench.PRECONDITION_SLEW_PS/.6)
                            self.assertEqual(times[3], launch)
                            self.assertAlmostEqual(times[4] - launch, slew/.6)
                            self.assertIn(f'Cload Y 0 {load:g}f', deck)
                            self.assertEqual(deck.count(f'rise=1 td={launch-100}p'), 4)
                            self.assertIn(f'.meas tran y_before find v(Y) at={launch-100}p', deck)
                            self.assertIn(f'.meas tran y_at_launch find v(Y) at={launch}p', deck)

    def test_dwell_values_and_launch_tolerance(self):
        self.assertEqual((bench.HISTORY_DWELL_PS, bench.HISTORY_DWELL_STEP_PS,
                          bench.HISTORY_MAX_DWELL_PS, bench.LAUNCH_TOLERANCE_V),
                         (500, 250, 4000, .0005))

    def test_fixed_dwell_at_all_loads_drives_and_corners(self):
        specs = config.contracts(('NAND2_X1', 'NAND4_X1'))
        for cell, spec in specs.items():
            arc = next(arc for arc in spec['arcs'] if arc['source'] == 'A' and all(arc['side'].values()))
            state = next(state for state in topology.pre_states(cell, arc, True)
                         if len(state.history) == 2)
            for load in (0.25, 2, 16):
                for corner in config.CORNERS:
                    with self.subTest(cell=cell, load=load, corner=corner):
                        deck = bench.logic_deck(cell, arc, True, 20, load, specs, corner,
                                               grid=config.GRIDS['pilot'], pre_state=state)
                        self.assertIn('.meas tran y_at_launch find v(Y) at=1000p', deck)
                        self.assertIn(' 500p ', deck)

    def test_launch_error_uses_the_dc_output_at_both_sides_of_the_limit(self):
        dc = Decimal('0.8994')
        self.assertEqual(bench.launch_error_v('y_at_launch = 0.8994', dc), 0)
        for launch in ('0.8989', '0.8999'):
            self.assertEqual(bench.launch_error_v(f'y_at_launch = {launch}', dc), .0005)
        for launch in ('0.8988', '0.9000'):
            with self.assertRaisesRegex(bench.UnsettledLaunch, '0.6 mV from its DC level at launch'):
                bench.launch_error_v(f'y_at_launch = {launch}', dc)

    def test_launch_requires_one_finite_output_sample(self):
        for invalid in ('', 'y_at_launch = nan', 'y_at_launch = failed',
                        'y_at_launch = 0\ny_at_launch = 0'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                bench.launch_error_v(invalid, Decimal(0))

    def test_conditioned_measurement_requires_dc_reference_before_launch(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        state = topology.pre_states(cell, arc, True)[0]
        launches = []

        def execute(deck):
            launches.append(deck)
            return ('delay = 1.1e-11\ntransition = 2e-11\ny_before = 0.0006\n'
                    'y_at_launch = 0.0006\ny_after = 1\n')

        args = execute, cell, arc, True, 10, 1, self.specs, 'tt', config.SHIPPED_GRID, state
        with self.assertRaises(ValueError) as caught:
            bench.measure_conditioned(*args, dc_output_v=None)
        self.assertIs(type(caught.exception), ValueError)
        self.assertEqual(caught.exception.args, ('Missing DC output voltage',))
        self.assertEqual(len(launches), 0)

        timing = bench.measure_conditioned(*args, dc_output_v=Decimal('0.0006'))
        self.assertEqual(len(launches), 1)
        self.assertEqual(timing, dict(delay=1.1e-11, transition=2e-11, y_before=0.0006,
                                      y_after=1.0, dc_output_v=0.0006, launch_error_v=0.0,
                                      dwell_ps=500, settling_retries=[]))

    def test_reference_uses_the_initial_operating_point_and_reuses_it_per_state(self):
        def log(y):
            return ('Initial Transient Solution\n--------------------------\n\n'
                    f'Node    Voltage\n----    -------\ny    {y}\nxdut.y    0.1\n\n'
                    'y_before = 0.9\ny_at_launch = 0.9\n')

        refs = bench.DcReferences()
        self.assertEqual(refs.output_v('XOR2_X1', (0, 1), log('0.8994')), Decimal('0.8994'))
        self.assertEqual(refs.output_v('XOR2_X1', (0, 1), log('0.8995')), Decimal('0.8994'))
        self.assertEqual(refs.output_v('XOR2_X1', (1, 1), log('0.0006')), Decimal('0.0006'))
        self.assertEqual(refs.output_v('NOR2_X1', (0, 1), log('0.0002')), Decimal('0.0002'))
        other_corner = bench.DcReferences()
        self.assertEqual(other_corner.output_v('XOR2_X1', (0, 1), log('0.9497')), Decimal('0.9497'))
        with self.assertRaisesRegex(ValueError, 'DC output voltage'):
            refs.output_v('XOR2_X1', (0, 0), 'y    0.9\n')

    def test_longer_history_shifts_the_measurement_window(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        state = topology.pre_states(cell, arc, True)[-1]
        deck = bench.logic_deck(cell, arc, True, 10, 1, self.specs, pre_state=state)
        self.assertIn('VA A 0 PWL(0p 1 500p 1 516.6666666666666p 0 5500p 0)', deck)
        self.assertIn('.tran 0.1p 5500p 0 0.1p', deck)
        self.assertEqual(deck.count('rise=1 td=1400p'), 4)
        self.assertIn('.meas tran y_after find v(Y) at=4500p', deck)

    def test_deliberate_unreachable_history_is_refused(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        charged = topology.pre_states(cell, arc, True)[0]
        fault = replace(charged, history=((0, 0), (0, 0)))
        with self.assertRaisesRegex(ValueError, 'Unreachable pre-state'):
            bench.logic_deck(cell, arc, True, 10, 1, self.specs, pre_state=fault)

    def test_extrema_are_per_point_and_require_complete_measurements(self):
        cell = 'XOR2_X1'
        arc = self.arc(cell, 'B', {'A': 0})
        charged, discharged, *other = topology.pre_states(cell, arc, True)
        delays = {None: 11, charged: 9, discharged: 14, **dict.fromkeys(other, 12)}
        self.assertEqual(bench.extrema(cell, arc, True, delays), (charged, discharged))
        earliest_tied = delays | {charged: 12, discharged: 11}
        self.assertEqual(bench.extrema(cell, arc, True, earliest_tied), (None, charged))
        for incomplete in ({None: 11, charged: 9}, delays | {charged: float('nan')}):
            with self.assertRaisesRegex(ValueError, 'pre-state delay'):
                bench.extrema(cell, arc, True, incomplete)
