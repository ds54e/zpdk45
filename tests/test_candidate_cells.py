# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Circuit, fixture and inventory checks for the opt-in logic candidates."""
from bisect import bisect_right
from collections import Counter
from itertools import permutations, product
from pathlib import Path
import random
import re
import tempfile
import unittest
from unittest.mock import patch

from checks.cells import check as shipped
from checks.cells.candidates.delay import select
from checks.cells.candidates.measure import CAPTURE, CLOCK, DATA, crossing, input_cap, storage_agrees
from checks.cells.candidates.qualify import (
    check_abstract, levels_agree, narrow_parallel_group, qualify, rewire_terminal, row,
    swap_labels, truth_table, wrong_table,
)
from checks.cells.candidates.scan import SCAN_STOP, SCAN_STIMULI, scan_expectations
from checks.cells.candidates.scan_counter import (
    PATTERN, SCAN_INPUT, broken_scan, expected_scan_shift, scan_shift, stitch,
    wrong_order_scan,
)
from checks.cells.oracle import check_lef
from checks.cells.views import check_views
from checks.run_all import SCRIPTS
from generators.digital.liberty.config import ALL_NAMES as SHIPPED, contracts, switch_value
from generators.digital.stdcells import generate
from generators.digital.stdcells.candidate_topology import CANDIDATES, DRIVE_CELLS, LOGIC_X1, SCAN_CELL
from generators.digital.stdcells.generate import ALL_NAMES, build, cdl, topology
from generators.digital.stdcells.install import VERILOG_VIEW, install
from generators.digital.stdcells.lef import generate as cell_lef


class CandidateCells(unittest.TestCase):
    def test_pins_devices_and_functions(self):
        # Input tuples count upward in the declared pin order, first pin is MSB.
        # Each set gives the vectors for which the independent specification is high.
        cases = {
            'NAND2B_X1': (('A', 'B'), 6, {0, 2, 3}),
            'NOR2B_X1': (('A', 'B'), 6, {2}),
            'AOI31_X1': (('A1', 'A2', 'A3', 'B'), 8, set(range(0, 14, 2))),
            'OAI31_X1': (('A1', 'A2', 'A3', 'B'), 8, {1, *range(0, 16, 2)}),
            'OAI221_X1': (('A1', 'A2', 'B1', 'B2', 'C'), 10,
                          {*range(0, 32, 2), 1, 3, 5, 7, 9, 17, 25}),
            'AOI221_X1': (('A1', 'A2', 'B1', 'B2', 'C'), 10,
                          {0, 2, 4, 8, 10, 12, 16, 18, 20}),
        }
        self.assertEqual(LOGIC_X1, tuple(cases))
        for name, (pins, count, high) in cases.items():
            with self.subTest(cell=name):
                ports, rows = topology(name)
                self.assertEqual(ports, (*pins, 'Y', 'VDD', 'VSS'))
                cell = build(name)
                self.assertEqual(len(rows), count)
                self.assertEqual(len({r[0] for r in rows}), count)
                expected_devices = [(i, p+'fet_core', d, g, s, 'VSS' if p=='n' else 'VDD', 200, 50)
                                    for i, p, d, g, s in rows]
                self.assertEqual(list(cell.devices), expected_devices)
                table = {bits: int(i in high)
                         for i, bits in enumerate(product((0, 1), repeat=len(pins)))}
                self.assertEqual(truth_table(name), table)
                for bits, expected in table.items():
                    self.assertEqual(switch_value(rows, dict(zip(pins, bits)), 'Y'), expected)

    def test_drive_fingers_and_pins(self):
        # Independent multiplicities, relative to the unit netlist terminals.
        cases = {'NOR4_X2': (('A', 'B', 'C', 'D', 'Y'), 2),
                 'DFFR_X2': (('D', 'CLK', 'RN', 'Q'), 2),
                 'DFF_X2': (('D', 'CLK', 'Q'), 2),
                 'DFF_X4': (('D', 'CLK', 'Q'), 4),
                 'INV_X8': (('A', 'Y'), 8),
                 'BUF_X8': (('A', 'Y'), 8),
                 'NAND2_X4': (('A', 'B', 'Y'), 4),
                 'NOR2_X4': (('A', 'B', 'Y'), 4)}
        self.assertEqual(DRIVE_CELLS, tuple(cases))
        self.assertEqual(CANDIDATES, LOGIC_X1 + tuple(cases) + ('SDFF_X1',))
        for name, (pins, strength) in cases.items():
            with self.subTest(cell=name):
                base = name.split('_')[0]
                ports, unit_rows = topology(base+'_X1')
                self.assertEqual(ports, (*pins, 'VDD', 'VSS'))
                self.assertEqual(topology(name)[0], ports)
                cell = build(name, Wn=165, Wp=230)
                expected = Counter()
                for _, polarity, drain, gate, source in unit_rows:
                    copies = strength
                    if base.startswith('DFF') and (drain, gate) != ('Q', 'SB'):
                        copies = 1
                    if base == 'BUF' and gate == 'A':
                        copies = 2
                    body, width = ('VSS', 165) if polarity == 'n' else ('VDD', 230)
                    expected[polarity+'fet_core', drain, gate, source, body, width, 50] += copies
                self.assertEqual(Counter(d[1:] for d in cell.devices), expected)
                self.assertEqual(len({d[0] for d in cell.devices}), expected.total())
                self.assertEqual(cdl(cell).count(' NF=1 M=1'), expected.total())
                if base in ('INV', 'BUF', 'NAND2', 'NOR2'):
                    sibling = build(f'{base}_X{strength//2}', Wn=165, Wp=230)
                    counts = Counter(d[1:] for d in sibling.devices)
                    self.assertEqual(expected, counts + counts)
                if 'Y' in ports:
                    for bits, level in truth_table(name).items():
                        self.assertEqual(switch_value(unit_rows, dict(zip(pins, bits)), 'Y'), level)

    def test_buffer_rejects_zero_input_fingers(self):
        with patch.object(generate, 'SCALED_DRIVES', ('BUF_X2',)):
            with self.assertRaisesRegex(ValueError, 'BUF_X2: buffer input stage needs at least one finger'):
                topology('BUF_X2')

    def test_scan_topology_preserves_unit_storage(self):
        ports, rows = topology(SCAN_CELL)
        self.assertEqual(ports, ('D', 'SI', 'SE', 'CLK', 'Q', 'VDD', 'VSS'))
        self.assertEqual(len(rows), 24)
        unit_rows = topology('DFF_X1')[1]
        selector, storage = rows[:-len(unit_rows)], rows[-len(unit_rows):]
        self.assertEqual([a[0] for a, b in zip(unit_rows, storage, strict=True) if a != b],
                         ['MIN', 'MIP'])
        for original, candidate in zip(unit_rows, storage, strict=True):
            if original[-1] == 'D':
                self.assertEqual(candidate, (*original[:-1], 'SCAN_DATA'))
            else:
                self.assertEqual(candidate, original)
        for d, si, se in product((0, 1), repeat=3):
            self.assertEqual(switch_value(selector, dict(D=d, SI=si, SE=se), 'SCAN_DATA'),
                             si if se else d)

    def test_scan_expectations_hold_and_wrong_input(self):
        expected = ((400, 0), (1400, 1), (2400, 0), (3400, 1), (4400, 0))
        self.assertEqual(scan_expectations(SCAN_STIMULI), expected)
        wrong = scan_expectations(SCAN_STIMULI, wrong=True)
        self.assertEqual(wrong, ((400, 1), *expected[1:]))
        times = tuple(range(0, SCAN_STOP+1, 10))
        edges, levels = zip(*expected)
        values = tuple(levels[max(0, bisect_right(edges, t-50)-1)] for t in times)
        self.assertTrue(storage_agrees(times, values, expected, SCAN_STOP))
        self.assertFalse(storage_agrees(times, values, wrong, SCAN_STOP))
        # An output pulse at either select edge fails the same hold check.
        for event in SCAN_STIMULI['SE'][1]:
            index = times.index(event)
            jump = (*values[:index], 1-values[index], *values[index+1:])
            self.assertFalse(storage_agrees(times, jump, expected, SCAN_STOP))

    def test_scan_stitch_and_fault(self):
        source = 'module counter4(clk, q);\n' + '\n'.join(
            f'  DFF_X1 r{i} (\n    .CLK(clk),\n    .D(d[{i}]),\n    .Q(q[{i}])\n  );'
            for i in (2, 3, 0, 1)) + '\nendmodule\n'
        stitched, control = stitch(source)
        self.assertEqual(control, 'r2')
        self.assertIn('assign scan_out = q[3];', stitched)
        for i, previous in enumerate(('scan_in', 'q[0]', 'q[1]', 'q[2]')):
            self.assertIn(f'{SCAN_CELL} r{i} (\n    .CLK(clk),\n    .D(d[{i}]),'
                          f'\n    .Q(q[{i}]),\n    .SI({previous}),\n    .SE(scan_en)', stitched)
        faulty = broken_scan(stitched, control)
        self.assertEqual(faulty, stitched.replace('.SI(q[1])', ".SI(1'b0)"))
        misordered = wrong_order_scan(stitched)
        for i, previous in enumerate(('q[1]', 'q[2]', 'scan_in', 'q[0]')):
            self.assertIn(f'{SCAN_CELL} r{i} (\n    .CLK(clk),\n    .D(d[{i}]),'
                          f'\n    .Q(q[{i}]),\n    .SI({previous}),\n    .SE(scan_en)', misordered)
        self.assertIn('assign scan_out = q[3];', misordered)
        with self.assertRaisesRegex(ValueError, 'one synthesized register per counter bit'):
            stitch(source.replace('DFF_X1 r2', 'INV_X1 r2'))

    def test_scan_shift_rejects_every_reordered_or_shorter_chain(self):
        width = len(PATTERN)
        correct = tuple(range(width))
        expected = expected_scan_shift()
        for length in range(width+1):
            for order in permutations(correct, length):
                with self.subTest(order=order):
                    q = ['x'] * width
                    samples = []
                    for cycle, incoming in enumerate(SCAN_INPUT):
                        serial = incoming
                        if order:
                            serial = q[order[-1]]
                            for sink, source in zip(reversed(order[1:]), reversed(order[:-1]), strict=True):
                                q[sink] = q[source]
                            q[order[0]] = incoming
                        samples.append((cycle, serial, ''.join(reversed(q)), None))
                    observed = scan_shift(samples)
                    self.assertEqual(observed['readback'] == expected['readback'], length == width)
                    self.assertEqual(observed == expected, order == correct)

    def test_candidate_without_function_fails_closed(self):
        module = 'checks.cells.candidates.qualify'
        with tempfile.TemporaryDirectory() as tmp, patch(module+'.ROOT', Path(tmp)), \
                patch(module+'.topology', return_value=topology('DFF_X1')):
            with self.assertRaisesRegex(ValueError, 'DFF_X8: no functional qualification defined'):
                qualify('DFF_X8')

    def test_storage_stimulus_exercises_both_polarities(self):
        self.assertTrue(set(CLOCK).isdisjoint(DATA))
        # The new D level and the CLK level at every data edge.
        data_edges = {(index % 2, bisect_right(CLOCK, event) % 2)
                      for index, event in enumerate(DATA, start=1)}
        self.assertEqual(data_edges, set(product((0, 1), repeat=2)))

        # At falling clock edges, hold both a zero against D=1 and a one against D=0.
        captures, levels = zip(*CAPTURE)
        falling_edges = {(bisect_right(DATA, event) % 2, levels[bisect_right(captures, event)-1])
                         for event in CLOCK[1::2]}
        self.assertTrue({(1, 0), (0, 1)} <= falling_edges)

    def test_storage_hold_windows(self):
        times = (0, 200, 300, 380, 400, 600, 700, 780, 800, 1000, 1100, 1200)
        volts = (0, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0)
        edges = ((0, 0), (400, 1), (800, 0))
        self.assertTrue(storage_agrees(times, volts, edges, 1200))
        self.assertFalse(storage_agrees(times, volts, ((0, 0), (800, 1)), 1200))
        for bad in (0, .5, float('nan')):
            self.assertFalse(storage_agrees(times, (*volts[:6], bad, *volts[7:]), edges, 1200))
        self.assertFalse(storage_agrees(times[:7], volts[:7], edges, 1200))

    def test_delay_selection(self):
        # The larger absolute delay need not give the best delay per footprint.
        corner = dict(delay_in_buffers=3, static_ok=True, transition_ok=True, edge_difference=.2)
        small = dict(area_in_buffers=2, tt=corner, ff=corner)
        large = dict(area_in_buffers=2.9, tt=corner, ff=dict(corner, delay_in_buffers=4))
        self.assertEqual(select({'small': small, 'large': large}), 'small')
        for fault in (dict(area_in_buffers=3), dict(ff=dict(corner, delay_in_buffers=2.99)),
                      dict(tt=dict(corner, static_ok=False)), dict(ff=dict(corner, transition_ok=False)),
                      dict(ff=dict(corner, edge_difference=.25))):
            self.assertIsNone(select({'fault': {**small, **fault}}))

    def test_transient_measurement_controls(self):
        wave = {'time': (0, 20, 100, 110, 280, 300), 'v(A)': (0, 0, 0, 1, 1, 1),
                'i(VA)': (0, 0, -1e-4, -1e-4, 0, 0)}
        self.assertEqual(crossing(wave, 'v(A)', .5, True, 100), 105)
        with self.assertRaisesRegex(ValueError, 'Missing edge'):
            crossing(wave, 'v(A)', .5, False, 100)
        self.assertAlmostEqual(input_cap(wave, 'A', 100, 1), 13.5)
        with self.assertRaisesRegex(AssertionError, 'Incomplete rising ramp'):
            input_cap({**wave, 'v(A)': (0,)*6}, 'A', 100, 1)

    def test_templates_over_width_envelope(self):
        rng = random.Random(190)
        points = list(product((115, 250), repeat=2))
        points += [(rng.randrange(46, 101)*2.5, rng.randrange(46, 101)*2.5)
                   for _ in range(3)]
        for name in CANDIDATES:
            for wn, wp in points:
                with self.subTest(cell=name, wn=wn, wp=wp):
                    cell = build(name, Wn=wn, Wp=wp)
                    check_lef(cell_lef((cell,)), (cell,))
                    self.assertEqual({(d[1], d[-2], d[-1]) for d in cell.devices},
                                     {('nfet_core', wn, 50), ('pfet_core', wp, 50)})
            for params in ({'Wn': 112.5}, {'Wp': 252.5}, {'L': 55}):
                with self.assertRaises(ValueError):
                    build(name, **params)

    def test_qualified_cells_use_the_installed_views(self):
        names = set(CANDIDATES)
        self.assertTrue(names <= set(ALL_NAMES))
        self.assertTrue(names.isdisjoint(SHIPPED))
        self.assertTrue(names.isdisjoint(contracts()))
        self.assertFalse(any('candidate' in path for path in SCRIPTS.values()))
        with tempfile.TemporaryDirectory() as tmp:
            library = install(Path(tmp))
            for view in ('gds', 'lef', 'cdl'):
                self.assertTrue(names <= {p.stem for p in (library/view).iterdir()})
            modules = re.findall(r'^module (\w+)\(', (library/VERILOG_VIEW).read_text(), re.M)
            self.assertEqual(tuple(modules), ALL_NAMES)
            self.assertNotIn('DLY_X1', modules)

    def test_fault_controls(self):
        cell = build('NAND2B_X1')
        swapped = swap_labels(cell)
        self.assertEqual(swapped.rectangles, cell.rectangles)
        self.assertEqual(swapped.pins, cell.pins)
        labels = {n: (l, dt, x, y) for l, dt, n, x, y in cell.labels}
        faulty = {n: (l, dt, x, y) for l, dt, n, x, y in swapped.labels}
        self.assertEqual(faulty, {**labels, 'A': labels['B'], 'B': labels['A']})
        table = truth_table(cell.name)
        samples = {b: 0.98 if expected else 0.02 for b, expected in table.items()}
        self.assertTrue(levels_agree(table, samples))
        self.assertFalse(levels_agree(wrong_table(table), samples))
        for invalid in (0.5, 1.1, float('nan')):
            self.assertFalse(levels_agree(table, {**samples, (0, 0): invalid}))
        del samples[(0, 0)]
        self.assertFalse(levels_agree(table, samples))

    def test_cdl_terminal_order(self):
        cell = build('DFF_X1')
        gds = Path('DFF_X1.gds')
        lef = cell_lef((cell,))
        reference = cdl(cell)
        expected = 'D CLK Q VDD VSS'
        header = f'.subckt {cell.name} {expected}\n'
        with patch('checks.cells.views.read_gds', return_value=cell):
            self.assertIs(check_views(gds, lef, reference, cell), cell)
            for observed in ('CLK D Q VDD VSS', 'D CLK Q VSS VDD'):
                with self.subTest(terminals=observed):
                    faulty = reference.replace(header, f'.subckt {cell.name} {observed}\n', 1)
                    with self.assertRaises(AssertionError) as error:
                        check_views(gds, lef, faulty, cell)
                    self.assertEqual(str(error.exception),
                                     f'{cell.name} CDL terminal order mismatch '
                                     f'(expected {expected}, observed {observed})')

    def test_moved_abstract_pin_is_detected(self):
        for name in ('NAND2B_X1', 'AOI31_X1'):
            with self.subTest(cell=name), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                cell = build(name)
                lef = cell_lef((cell,))
                gds = work/(name+'.gds')
                # Run the real view comparison with the GDS reader replaced by its result.
                with patch('checks.cells.views.read_gds', return_value=cell):
                    check_abstract(gds, lef, cdl(cell), cell, work)
                    with patch('checks.cells.candidates.qualify.moved_pin', return_value=lef):
                        with self.assertRaisesRegex(AssertionError, 'Moved LEF pin escaped'):
                            check_abstract(gds, lef, cdl(cell), cell, work)

    def test_width_control_preserves_the_parallel_group(self):
        for name in DRIVE_CELLS:
            original = cdl(build(name)).splitlines()
            control = narrow_parallel_group('\n'.join(original)).splitlines()
            changed = [(a, b) for a, b in zip(original, control, strict=True) if a != b]
            terminals = changed[0][0].split()[1:6]
            self.assertGreaterEqual(len(changed), 2)
            self.assertEqual(len(changed), sum(line.split()[1:6] == terminals for line in original))
            for good, bad in changed:
                self.assertEqual(good.split()[1:6], terminals)
                self.assertEqual(good.replace(' W=200n ', ' W=150n '), bad)

    def test_terminal_fault_changes_one_connection(self):
        for name in CANDIDATES:
            with self.subTest(cell=name):
                cell = build(name)
                faulty = rewire_terminal(cell)
                self.assertCountEqual(faulty.labels, cell.labels)
                self.assertEqual(faulty.pins, cell.pins)
                self.assertNotEqual(faulty.rectangles, cell.rectangles)
                differences = [i for good, bad in zip(cell.devices, faulty.devices, strict=True)
                               for i, (old, new) in enumerate(zip(good, bad)) if old != new]
                self.assertEqual(len(differences), 1)
                self.assertIn(differences[0], (2, 4))  # Drain or source.

    def test_generic_neighbor_abuts_in_both_orientations(self):
        cell = build('AOI221_X1')
        neighbor_x = build('TAPCELL_X1').width + build('INV_X1').width + cell.width
        for mirrored, reflected in product((False, True), repeat=2):
            with self.subTest(mirrored=mirrored, reflected=reflected):
                fixture = row(cell, mirrored=mirrored, neighbor='reversed' if reflected else 'normal')
                self.assertEqual(fixture.width, row(cell).width + cell.width)
                self.assertCountEqual(
                    (label for label in fixture.labels if neighbor_x <= label[3] < neighbor_x + cell.width),
                    [(layer, purpose, name, neighbor_x + (cell.width - x if reflected else x),
                      cell.height - y if mirrored else y)
                     for layer, purpose, name, x, y in cell.labels],
                )
