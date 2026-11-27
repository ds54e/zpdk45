# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python checks for routed setup and hold comparisons."""

from dataclasses import asdict, replace
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.digital.paths.clock_wires import annotation_counts, write_routed_models
from checks.digital.paths.compare import paired_view_order, select_setup_path
from checks.digital.paths.combinational import cone_source, logical_slice, requirements
from checks.digital.paths.hold import render, selected_vectors
from checks.digital.paths.hold_spice import CLK, Q, HoldSlice
from checks.digital.paths.hold_vector import Stimulus
from checks.digital.paths.physical import Liberty, Wire, checked_wire, read_cdl, read_spef
from checks.digital.paths.results import arrival_interval, blocked_control, difference, load_control, partition
from checks.digital.paths.routed_rc import Model, read_geometry
from checks.digital.paths.slice import Circuit, audit_network, make_network, prepare
from checks.digital.paths.spice import (LAUNCH, MIN_RAMP_PS, Simulator, Trace, clock,
                                        full_trace, path_edges, wave)
from checks.digital.paths.timing import (Arc, canonical_port_loads, check_same_path,
                                         read_lookup, read_path, sensitized_lookup)
from checks.digital.paths.vector import NoStableSensitization, find_block
from checks.digital.paths.wire_spef import merge_spef, write_clock_spef

CDL = """*
.subckt DFF_X1 D CLK Q VDD VSS
.ends DFF_X1
.subckt NAND2_X1 A B Y VDD VSS
.ends NAND2_X1
.subckt INV_X1 A Y VDD VSS
.ends INV_X1
"""

ROUTED = CDL + """.subckt tiny clk q
X6c N6c64 clk q N564444 N565353 DFF_X1
X67 q N73696465 N64 N564444 N565353 NAND2_X1
X6f q N6f7574 N564444 N565353 INV_X1
X63 N64 clk N6371 N564444 N565353 DFF_X1
.ends tiny
"""
ROUTED_WITH_SIDE_FLOP = ROUTED.replace(
    '.ends tiny', 'X73 N7364 clk N73696465 N564444 N565353 DFF_X1\n.ends tiny')

LIBERTY = """library (tiny) {
  time_unit : "1ns";
  capacitive_load_unit (1,pf);
  input_threshold_pct_rise : 50;
  input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50;
  output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20;
  slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_rise : 80;
  slew_upper_threshold_pct_fall : 80;
  cell (DFF_X1) {
    pin (CLK) { direction : input; capacitance : 0.001; }
    pin (D) { direction : input; capacitance : 0.001; }
    pin (Q) { direction : output; }
  }
  cell (NAND2_X1) {
    pin (A) { direction : input; capacitance : 0.0005; rise_capacitance : 0.0004; }
    pin (B) { direction : input; capacitance : 0.0005; }
    pin (Y) {
      direction : output;
      timing () {
        related_pin : "A";
        timing_type : combinational;
        timing_sense : negative_unate;
        when : "B";
        cell_fall (delay) {
          index_1 ("0.01,0.16"); index_2 ("0.001,0.004");
          values ("0.095,0.095", "0.095,0.095");
        }
        fall_transition (delay) {
          index_1 ("0.01,0.16"); index_2 ("0.001,0.004");
          values ("0.04,0.04", "0.04,0.04");
        }
      }
    }
  }
  cell (INV_X1) {
    pin (A) { direction : input; capacitance : 0.0007; }
    pin (Y) { direction : output; }
  }
}
"""

SPEF = """*SPEF "ieee 1481-1999"
*DESIGN_FLOW "NAME_SCOPE LOCAL" "PIN_CAP NONE"
*DELIMITER :
*C_UNIT 1 FF
*R_UNIT 1 KOHM
*NAME_MAP
*1 q
*2 l
*3 g
*4 o
*PORTS
q O
*D_NET *1 1.35
*CONN
*P *1 O
*I *2:Q O *D DFF_X1
*I *3:A I *D NAND2_X1
*I *4:A I *D INV_X1
*CAP
1 *1:1 1.35
*RES
1 *2:Q *1:1 0.01
2 *3:A *1:1 0.001
3 *4:A *1:1 0.002
4 *1 *1:1 0.003
*END
"""

CLOCK_REFERENCE = SPEF.replace(
    '*DESIGN_FLOW', '*DESIGN "tiny"\n*DIVIDER /\n*BUS_DELIMITER []\n*DESIGN_FLOW',
).replace('q O\n*D_NET', 'q O\nclk I\n*D_NET')


def annotation_log(*lines):
    return '\n'.join(('OpenROAD timing report', *lines, 'Clock clk', ''))


class ClockWireTests(unittest.TestCase):
    def test_annotation_counts_accept_both_orders(self):
        lines = ('Found 7 unannotated drivers.', 'Found 2 partially unannotated drivers.')
        for report in (lines, lines[::-1]):
            with self.subTest(first_line=report[0]):
                counts = annotation_counts(annotation_log(*report))
                self.assertEqual(counts, {'unannotated': 7, 'partially_unannotated': 2})
                for count in counts.values():
                    self.assertIs(type(count), int)

    def test_annotation_counts_reject_duplicate_labels(self):
        for label, other in (('unannotated', 'partially unannotated'),
                             ('partially unannotated', 'unannotated')):
            for last in (7, 0):
                with self.subTest(label=label, last=last):
                    log = annotation_log(f'Found 7 {label} drivers.',
                                         f'Found 0 {other} drivers.',
                                         f'Found {last} {label} drivers.')
                    with self.assertRaisesRegex(
                        ValueError, rf'^Duplicate OpenSTA parasitic annotation count for {label}$'
                    ):
                        annotation_counts(log)

    def test_annotation_counts_reject_missing_labels(self):
        for label in ('unannotated', 'partially unannotated'):
            with self.subTest(present_label=label):
                log = annotation_log(f'Found 0 {label} drivers.')
                with self.assertRaisesRegex(ValueError, '^Missing OpenSTA parasitic annotation counts$'):
                    annotation_counts(log)

    def test_tiny_clock_spef(self):
        route = """DBU\t2000
NET\tclk\tCLOCK\t1
PIN\tclk\tINPUT\t
BOX\tmetal2\t-10\t-10\t10\t10
PIN\tl/CLK\tINPUT\tDFF_X1
BOX\tmetal2\t1990\t-10\t2010\t10
SEG\tmetal2\t140\t0\t0\t2000\t0
"""
        units, routes = read_geometry(route)
        model = Model(units)
        with patch.object(model, 'cap_per_nm', return_value=.002) as capacitance:
            wire, summary = model.extract('clk', routes['clk'])
        capacitance.assert_called_once_with('metal2', 70.)
        self.assertEqual(summary['length_um'], {'metal2': 1.})
        self.assertAlmostEqual(summary['res_ohm'], 250/70)
        self.assertEqual(wire.capacitors, {'clk': 1., 'l/CLK': 1.})
        clock = write_clock_spef(CLOCK_REFERENCE, {'clk': wire})
        self.assertIn('*D_NET clk 2\n*CONN\n*P clk I\n*I l:CLK I *D DFF_X1', clock)
        saved = read_spef(clock).wires['clk']
        self.assertEqual(saved.capacitors, wire.capacitors)
        self.assertAlmostEqual(saved.resistors[0][2], wire.resistors[0][2])

    def test_routed_models_cover_clock_and_data_with_the_same_resistance(self):
        geometry = """DBU\t1000
NET\tclk\tCLOCK\t1
PIN\tclk\tINPUT\t
BOX\tmetal2\t-10\t-10\t10\t10
PIN\tl/CLK\tINPUT\tDFF_X1
BOX\tmetal2\t990\t-10\t1010\t10
SEG\tmetal2\t70\t0\t0\t1000\t0
NET\tq\tSIGNAL\t1
PIN\tl/Q\tOUTPUT\tDFF_X1
BOX\tmetal3\t-10\t-10\t10\t10
PIN\tl/D\tINPUT\tDFF_X1
BOX\tmetal3\t490\t-10\t510\t10
PIN\tq\tOUTPUT\t
BOX\tmetal3\t990\t-10\t1010\t10
SEG\tmetal3\t70\t0\t0\t1000\t0
"""
        units, routes = read_geometry(geometry)
        design = read_cdl(CDL + """.subckt tiny clk q
X6c q clk q N564444 N565353 DFF_X1
.ends tiny
""", 'tiny', CDL)
        placement = Wire({'l/Q': 'O', 'l/D': 'I', 'q': 'O'},
                         {'l/Q': 'DFF_X1', 'l/D': 'DFF_X1'},
                         {'l/Q': .01}, [('l/Q', 'l/D', .5), ('l/Q', 'q', .5)])
        nominal = read_spef(write_clock_spef(CLOCK_REFERENCE, {'q': placement}))
        with TemporaryDirectory() as directory:
            out = Path(directory)
            write_routed_models(out, nominal, units, routes, {'clk'},
                                design.terminals(Liberty(LIBERTY)), design)
            clock = read_spef((out/'clock.spef').read_text()).wires
            merged = read_spef((out/'merged.spef').read_text()).wires
            routed = read_spef((out/'all-routed.spef').read_text()).wires
            substrate = read_spef((out/'substrate.spef').read_text()).wires
        self.assertEqual(clock, {'clk': routed['clk']})
        self.assertEqual(merged, {**nominal.wires, **clock})
        self.assertEqual(routed.keys(), {'clk', 'q'})
        self.assertEqual(substrate.keys(), routed.keys())
        for net, expected_substrate in (('clk', .0449), ('q', .0406)):
            with self.subTest(net=net):
                self.assertEqual(substrate[net].terminals, routed[net].terminals)
                self.assertEqual(substrate[net].resistors, routed[net].resistors)
                self.assertAlmostEqual(sum(routed[net].capacitors.values()), .0782, delta=.0001)
                self.assertAlmostEqual(sum(substrate[net].capacitors.values()),
                                       expected_substrate, delta=.0001)

    def test_merge_preserves_placement_and_converts_clock_units(self):
        wire = Wire({'clk': 'I', 'l/CLK': 'I'}, {'l/CLK': 'DFF_X1'},
                    {'clk': 1., 'l/CLK': .5}, [('clk', 'l/CLK', 12.)])
        ref = CLOCK_REFERENCE.replace('*C_UNIT 1 FF', '*C_UNIT 1 PF').replace('*R_UNIT 1 KOHM',
                                                                              '*R_UNIT 1 OHM')
        supplemental = write_clock_spef(ref, {'clk': wire})
        merged = merge_spef(CLOCK_REFERENCE, supplemental)
        self.assertTrue(merged.startswith(CLOCK_REFERENCE))
        self.assertEqual(read_spef(merged).wires,
                         {**read_spef(CLOCK_REFERENCE).wires, 'clk': wire})

    def test_routed_segments_can_join_through_a_pin(self):
        route = """DBU\t2000
NET\tclk\tCLOCK\t1
PIN\tclk\tINPUT\t
BOX\tmetal2\t-10\t-10\t10\t10
PIN\tj/A\tINPUT\tBUF_X1
BOX\tmetal2\t1990\t-10\t4010\t10
PIN\tl/CLK\tINPUT\tDFF_X1
BOX\tmetal2\t5990\t-10\t6010\t10
SEG\tmetal2\t140\t0\t0\t2000\t0
SEG\tmetal2\t140\t4000\t0\t6000\t0
"""
        units, routes = read_geometry(route)
        model = Model(units)
        with patch.object(model, 'cap_per_nm', return_value=.002):
            wire, _ = model.extract('clk', routes['clk'])
        self.assertEqual({(a, b) for a, b, _ in wire.resistors},
                         {('clk', 'j/A'), ('j/A', 'l/CLK')})
        self.assertEqual(wire.capacitors, {'clk': 1., 'j/A': 2., 'l/CLK': 1.})

    def test_merge_rejects_duplicate_even_with_named_alias(self):
        second = CLOCK_REFERENCE.replace('*1 q', '*9 q').replace('*1:', '*9:').replace('*P *1 ', '*P *9 ')
        second = second.replace('*D_NET *1 ', '*D_NET *9 ').replace('4 *1 ', '4 *9 ')
        with self.assertRaisesRegex(ValueError, 'Duplicate SPEF nets: q'):
            merge_spef(CLOCK_REFERENCE, second)

# Use the expanded textual form, including a separate asynchronous group.
def timing_report(detailed):
    def point(delay, time, edge, pin, master, slew='.040', fanout=None):
        header = (f'{fanout} ' if fanout else '') + slew + ' ' if detailed else ''
        return f'{header}{delay} {time} {edge} {pin} ({master})'

    rows = [
        'SUMMARY max',
        'Startpoint: rst_n (input port clocked by clk)',
        'Endpoint: l (recovery check against rising-edge clock clk)',
        'Path Group: asynchronous',
        'Path Type: max',
        '-10.000 slack (VIOLATED)',
        'Startpoint: l (rising edge-triggered flip-flop clocked by clk)',
        'Endpoint: c (rising edge-triggered flip-flop clocked by clk)',
        'Path Group: clk',
        'Path Type: max',
        '0.000 0.000 clock clk (rise edge)',
        point('0.000', '0.000', '^', 'clk', 'in', '.010', '2 .002'),
        point('0.000', '0.000', '^', 'l/CLK', 'DFF_X1', '.010'),
        point('0.100', '0.100', '^', 'l/Q', 'DFF_X1', '.047', '3 .00645'),
    ]
    if detailed:
        rows.append(point('0.005', '0.105', '^', 'g/A', 'NAND2_X1'))
    rows += [
        point('0.095' if detailed else '0.100', '0.200', 'v', 'g/Y', 'NAND2_X1', '.043', '1 .001'),
        point('0.030', '0.230', 'v', 'c/D', 'DFF_X1'),
        '0.230 data arrival time',
        '2.000 2.000 clock clk (rise edge)',
        point('0.000', '2.000', '^', 'clk', 'in', '.010', '2 .002'),
        point('0.000', '2.000', '^', 'c/CLK', 'DFF_X1', '.010'),
        '0.000 2.000 clock reconvergence pessimism',
        '-0.025 1.975 library setup time',
        '1.975 data required time',
        '-0.230 data arrival time',
        '1.745 slack (MET)',
        'SUMMARY min',
    ]
    return '\n'.join(rows)


class TimingReportTests(unittest.TestCase):
    def test_expanded_worst_setup_report(self):
        compact = read_path(timing_report(False), detailed=False)
        full = read_path(timing_report(True), detailed=True)
        check_same_path(compact, full)
        self.assertEqual([arc.key for arc in full.data_arcs], [('l/CLK', 'l/Q'), ('g/A', 'g/Y')])
        self.assertEqual(full.data[0].load_ff, 6.45)
        self.assertEqual(full.data[-1].pin, 'c/D')
        self.assertEqual(full.arrival_ps, 230.)
        self.assertEqual(full.setup_ps, 25.)
        changed = replace(full, data=(*full.data[:-1], replace(full.data[-1], rising=True)))
        with self.assertRaisesRegex(ValueError, 'different data'):
            check_same_path(compact, changed)
        with self.assertRaisesRegex(ValueError, 'do not reconcile'):
            read_path(timing_report(True).replace('1.745 slack', '1.747 slack'), detailed=True)

    def test_setup_rejects_disagreeing_arrival_subtotal(self):
        for detailed in (False, True):
            with self.subTest(detailed=detailed):
                report = timing_report(detailed).replace('0.230 data arrival time',
                                                         '9.230 data arrival time', 1)
                with self.assertRaisesRegex(ValueError, 'data arrival time does not reconcile'):
                    read_path(report, detailed=detailed)

    def test_arrival_subtotal_reconciliation_limit(self):
        for detailed in (False, True):
            for subtotal, within_limit in (('0.229998', True), ('0.230002', True),
                                           ('0.229997999', False), ('0.230002001', False)):
                with self.subTest(detailed=detailed, subtotal=subtotal):
                    report = timing_report(detailed).replace('0.230 data arrival time',
                                                             f'{subtotal} data arrival time', 1)
                    if within_limit:
                        self.assertEqual(read_path(report, detailed=detailed).arrival_ps, 230.)
                    else:
                        with self.assertRaisesRegex(ValueError, 'data arrival time does not reconcile'):
                            read_path(report, detailed=detailed)

    def test_arrival_subtotal_uses_absolute_pin_time(self):
        report = """Startpoint: l (rising edge-triggered flip-flop clocked by clk)
Endpoint: c (rising edge-triggered flip-flop clocked by clk)
Path Group: clk
Path Type: max
0.125 0.125 clock clk (rise edge)
0.000 0.125 ^ clk (in)
0.020 0.145 ^ l/CLK (DFF_X1)
0.230 0.375 ^ l/Q (DFF_X1)
0.000 0.375 ^ c/D (DFF_X1)
0.375 data arrival time
2.125 2.125 clock clk (rise edge)
0.000 2.125 ^ clk (in)
0.020 2.145 ^ c/CLK (DFF_X1)
0.000 2.145 clock reconvergence pessimism
-0.025 2.120 library setup time
2.120 data required time
-0.375 data arrival time
1.745 slack (MET)
"""
        path = read_path(report, detailed=False)
        self.assertEqual((path.origin_ps, path.data[-1].time_ps, path.arrival_ps), (125., 375., 250.))
        altered = report.replace('0.375 data arrival time', '0.250 data arrival time', 1)
        with self.assertRaisesRegex(ValueError, 'data arrival time does not reconcile'):
            read_path(altered, detailed=False)

    def test_setup_fallback_uses_the_first_stable_path_and_keeps_the_worst(self):
        worst = read_path(timing_report(True), detailed=True)
        second = replace(worst, data=(*worst.data[:-1], replace(worst.data[-1], pin='d/D')),
                         slack_ps=worst.slack_ps + 1)
        third = replace(second, data=(*second.data[:-1], replace(second.data[-1], pin='e/D')),
                        slack_ps=second.slack_ps + 1)
        visited = []

        def vector_for(path):
            visited.append(path)
            if path == worst:
                raise NoStableSensitization('unstable side input')
            return 'stable witness'

        selected, witness, reason = select_setup_path(worst, lambda _: [worst, second, third], vector_for)
        self.assertEqual((selected, witness, reason), (second, 'stable witness', 'unstable side input'))
        self.assertEqual(visited, [worst, second])

        def invalid_state(path):
            raise ValueError('invalid routed state')

        with self.assertRaisesRegex(ValueError, 'invalid routed state'):
            select_setup_path(worst, lambda _: [second], invalid_state)

    def test_setup_fallback_propagates_errors_from_later_paths(self):
        worst = read_path(timing_report(True), detailed=True)
        later = replace(worst, data=(*worst.data[:-1], replace(worst.data[-1], pin='d/D')))

        def vector_for(path):
            if path == worst:
                raise NoStableSensitization('unstable side input')
            raise ValueError('invalid routed state')

        with self.assertRaisesRegex(ValueError, '^invalid routed state$'):
            select_setup_path(worst, lambda _: [worst, later], vector_for)

    def test_effective_lookup_capacitance_and_extrapolation(self):
        path = read_path(timing_report(True), detailed=True)
        native = """Library: tiny
Cell: NAND2_X1
A ^ -> Y v
------- input_net_transition = 0.040000000
|       total_output_net_capacitance = 0.000750000
Delay = 0.095000000
------- input_net_transition = 0.040000000
|       total_output_net_capacitance = 0.000750000
Slew = 0.040000000
Driver waveform slew = 0.043000000
"""
        arc = path.data_arcs[-1]
        lookup = read_lookup(native, Liberty(LIBERTY), arc, arc.sink.delay_ps)
        self.assertEqual((lookup.input_ps, lookup.second, lookup.table_slew_ps, lookup.condition),
                         (40., .75, 40., 'B'))
        self.assertTrue(lookup.extrapolated)
        self.assertEqual(sensitized_lookup(Liberty(LIBERTY), arc, lookup, {'B': 1}).condition, 'B')
        with self.assertRaisesRegex(ValueError, 'No delay calculation'):
            read_lookup(native, Liberty(LIBERTY), Arc(replace(arc.source, rising=False), arc.sink), 95.)


class PhysicalSliceTests(unittest.TestCase):
    def setUp(self):
        self.design = read_cdl(ROUTED, 'tiny', CDL)
        self.liberty = Liberty(LIBERTY)
        self.nets = self.design.terminals(self.liberty)
        self.spef = read_spef(SPEF)
        self.ports = canonical_port_loads('set_load -pin_load 0.004 [get_ports {q}]',
                                          self.design.ports)
        self.retained = {'g/A'}

    def test_spef_units_accept_both_orders(self):
        cap_unit, res_unit = '*C_UNIT 1 FF\n', '*R_UNIT 1 KOHM\n'
        expected = Wire(
            terminals={'q': 'O', 'l/Q': 'O', 'g/A': 'I', 'o/A': 'I'},
            masters={'l/Q': 'DFF_X1', 'g/A': 'NAND2_X1', 'o/A': 'INV_X1'},
            capacitors={'q/1': 1.35},
            resistors=[('l/Q', 'q/1', 10.), ('g/A', 'q/1', 1.),
                       ('o/A', 'q/1', 2.), ('q', 'q/1', 3.)],
        )
        for first, second in ((cap_unit, res_unit), (res_unit, cap_unit)):
            with self.subTest(first=first.strip()):
                spef = read_spef(SPEF.replace(cap_unit + res_unit, first + second))
                self.assertEqual(spef.wires, {'q': expected})
                loaded = read_spef(spef.with_load('q', 'l/Q', 4.)).wires['q']
                self.assertEqual(loaded, replace(expected, capacitors={'q/1': 1.35, 'l/Q': 4.}))
                self.assertAlmostEqual(sum(loaded.capacitors.values()), 5.35)

    def test_spef_accepts_compact_unit_header(self):
        declarations = '*C_UNIT 1 FF\n*R_UNIT 1 KOHM\n'
        for header in ('*T_UNIT 1 NS *C_UNIT 1 PF\n*R_UNIT 1 KOHM\n',
                       '*R_UNIT\n1 KOHM *C_UNIT 1 PF '):
            with self.subTest(header=header):
                source = SPEF.replace(declarations, header).replace('1.35', '0.00135')
                spef = read_spef(source)
                self.assertEqual(spef.wires, self.spef.wires)
                loaded = read_spef(spef.with_load('q', 'l/Q', 4.)).wires['q']
                self.assertAlmostEqual(sum(loaded.capacitors.values()), 5.35)

    def test_spef_rejects_repeated_units_in_compact_header(self):
        for key, declaration, conflict in (('*C_UNIT', '1 FF', '1 PF'),
                                            ('*R_UNIT', '1 KOHM', '1 OHM')):
            unit = f'{key} {declaration}'
            repeat = f'{key} {conflict}'
            for source in (SPEF.replace(unit, f'*T_UNIT 1 NS {repeat}\n{unit}'),
                           SPEF.replace(unit, f'{unit} {repeat}'),
                           SPEF.rstrip() + f' {repeat}\n'):
                with self.subTest(unit=key, source=source):
                    with self.assertRaisesRegex(ValueError, rf'^Duplicate SPEF {re.escape(key)}$'):
                        read_spef(source)

    def test_spef_ignores_commented_unit_declarations(self):
        source = SPEF.replace('*R_UNIT 1 KOHM\n',
                              '*R_UNIT 1 KOHM\n/* ignored units\n*C_UNIT 1 PF\n*/\n'
                              '// *R_UNIT 1 OHM\n')
        with_inline_comments = source.replace(
            '*DESIGN_FLOW', '*DESIGN "/* // *R_UNIT 1 OHM */" *DESIGN_FLOW',
        ).replace(
            '*R_UNIT 1 KOHM', '*R_UNIT /* *R_UNIT 1 OHM */ 1 KOHM',
        ).replace(
            '*D_NET *1 1.35', '*D_NET *1 1.35 // *C_UNIT 1 PF',
        ).replace(
            '*CAP\n', '*CAP\n// *C_UNIT 1 PF\n',
        ).replace(
            '*RES\n', '/*\n*C_UNIT 1 PF\n*/ *RES\n',
        )
        for case, text in (('header comments', source), ('inline and net comments', with_inline_comments)):
            with self.subTest(case=case):
                spef = read_spef(text)
                self.assertEqual(spef.wires, self.spef.wires)
                loaded_text = spef.with_load('q', 'l/Q', 4.)
                self.assertIn('/* ignored units\n*C_UNIT 1 PF\n*/', loaded_text)
                loaded = read_spef(loaded_text).wires['q']
                self.assertEqual(loaded.capacitors, {'q/1': 1.35, 'l/Q': 4.})
                self.assertAlmostEqual(sum(loaded.capacitors.values()), 5.35)

    def test_spef_adds_load_after_form_feed_in_comment(self):
        comment = '/* header\fcomment */'
        source = SPEF.replace('*C_UNIT', f'{comment}\n*C_UNIT')
        spef = read_spef(source)
        self.assertEqual(spef.wires, self.spef.wires)
        loaded_text = spef.with_load('q', 'l/Q', 4.)
        self.assertAlmostEqual(sum(read_spef(loaded_text).wires['q'].capacitors.values()), 5.35)
        expected = source.replace('*D_NET *1 1.35', '*D_NET *1 5.35').replace('*RES\n', '2 *2:Q 4\n*RES\n')
        self.assertEqual(loaded_text, expected)

    def test_spef_adds_load_with_comment_before_net_total(self):
        comment = '/* net total\n*C_UNIT 1 PF\n*/'
        source = SPEF.replace('*D_NET *1 1.35', f'*D_NET *1 {comment} 1.35')
        spef = read_spef(source)
        self.assertEqual(spef.wires, self.spef.wires)
        loaded_text = spef.with_load('q', 'l/Q', 4.)
        loaded = read_spef(loaded_text).wires['q']
        self.assertEqual(loaded, replace(self.spef.wires['q'], capacitors={'q/1': 1.35, 'l/Q': 4.}))
        self.assertAlmostEqual(sum(loaded.capacitors.values()), 5.35)
        self.assertIn(f'*D_NET *1 {comment} 5.35', loaded_text)
        with self.assertRaisesRegex(ValueError, 'Unexpected SPEF record after net total'):
            read_spef(source.replace('*/ 1.35', '*/ 1.35 2.7'))

    def test_spef_rejects_unterminated_quote_before_net_total(self):
        source = SPEF.replace('*D_NET *1 1.35', '*D_NET *1 "1.35')
        with self.assertRaisesRegex(ValueError, 'Invalid SPEF net total'):
            read_spef(source)

    def test_spef_rejects_unterminated_block_comment_before_units(self):
        source = SPEF.replace('*C_UNIT', '/* unterminated\n*C_UNIT')
        with self.assertRaisesRegex(ValueError, 'Unterminated SPEF block comment'):
            read_spef(source)

    def test_spef_rejects_surplus_unit_operands(self):
        for declaration, surplus in (('*C_UNIT 1 FF', '1 PF'), ('*R_UNIT 1 KOHM', '1 OHM')):
            key = declaration.split()[0]
            for separator in (' ', '\n'):
                with self.subTest(unit=key, separator=separator):
                    source = SPEF.replace(declaration, declaration + separator + surplus)
                    with self.assertRaisesRegex(ValueError, rf'Invalid SPEF {re.escape(key)} declaration'):
                        read_spef(source)

    def test_spef_rejects_repeated_units(self):
        for key, original, conflicting in (('*C_UNIT', '1 FF', '1 PF'),
                                           ('*R_UNIT', '1 KOHM', '1 OHM')):
            declaration = f'{key} {original}\n'
            conflict = f'{key} {conflicting}\n'
            for case, source in (
                ('identical before nets', SPEF.replace(declaration, declaration + declaration)),
                ('conflicting before nets', SPEF.replace(declaration, declaration + conflict)),
                ('conflicting after nets', SPEF + conflict),
            ):
                with self.subTest(unit=key, case=case):
                    with self.assertRaisesRegex(ValueError, rf'^Duplicate SPEF {re.escape(key)}$'):
                        read_spef(source)

    def test_spef_requires_both_units_before_first_net(self):
        for declaration in ('*C_UNIT 1 FF\n', '*R_UNIT 1 KOHM\n'):
            with self.subTest(unit=declaration.strip()):
                with self.assertRaisesRegex(ValueError, 'Missing SPEF units'):
                    read_spef(SPEF.replace(declaration, '') + declaration)

    def test_cdl_spef_cross_check(self):
        wire = checked_wire('q', 'l/Q', self.nets['q'], self.spef)
        self.assertEqual(wire.resistors[0], ('l/Q', 'q/1', 10.))
        self.assertEqual(wire.capacitors, {'q/1': 1.35})
        with self.assertRaisesRegex(ValueError, 'without included pin capacitance'):
            read_spef(SPEF.replace('PIN_CAP NONE', 'PIN_CAP INPUT_OUTPUT'))
        with self.assertRaisesRegex(ValueError, 'master differs from routed CDL'):
            broken = read_spef(SPEF.replace('*D INV_X1', '*D BUF_X1'))
            self.build(broken)
        with self.assertRaisesRegex(ValueError, 'terminals differ'):
            broken = read_spef(SPEF.replace('*3:A', '*3:B'))
            checked_wire('q', 'l/Q', self.nets['q'], broken)
        with self.assertRaisesRegex(ValueError, 'Disconnected'):
            broken = read_spef(SPEF.replace('2 *3:A *1:1 0.001\n', ''))
            checked_wire('q', 'l/Q', self.nets['q'], broken)
        changed = ROUTED.replace('X67 q', 'X67 N6c64')
        changed_nets = read_cdl(changed, 'tiny', CDL).terminals(self.liberty)
        with self.assertRaisesRegex(ValueError, 'terminals differ'):
            checked_wire('q', 'l/Q', changed_nets['q'], self.spef)

    def build(self, spef):
        return make_network(self.design, self.liberty, spef, self.nets,
                            'l/Q', True, self.retained, self.ports)

    def audit(self, network):
        audit_network(network, self.design, self.liberty, self.spef, self.nets['q'],
                      self.retained, self.ports)

    def test_load_accounting_and_added_load_location(self):
        net = self.build(self.spef)
        self.audit(net)
        self.assertEqual({load.terminal: (load.kind, load.ff) for load in net.loads},
                         {'g/A': ('transistor', .4), 'o/A': ('Liberty', .7),
                          'q': ('SDC output', 4.)})
        circuit = Circuit()
        nodes = circuit.emit_network(net, lumped=False)
        self.assertEqual(len([line for line in circuit.lines if line.startswith('R')]), 4)
        self.assertEqual(len([line for line in circuit.lines if line.startswith('C')]), 3)
        self.assertFalse(any(f' {nodes["g/A"]} 0 ' in line for line in circuit.lines
                             if line.startswith('C')))
        with self.assertRaisesRegex(ValueError, 'exactly once'):
            self.audit(replace(net, loads=net.loads + net.loads[:1]))
        with self.assertRaisesRegex(ValueError, 'wire elements differ'):
            self.audit(replace(net, resistors=net.resistors[1:]))
        with self.assertRaisesRegex(ValueError, 'load kind'):
            self.audit(replace(net, loads=[replace(net.loads[0], kind='Liberty'), *net.loads[1:]]))

        extra = read_spef(self.spef.with_load('q', 'l/Q', 4.))
        loaded = self.build(extra)
        self.assertAlmostEqual(loaded.total_ff-net.total_ff, 4.)
        self.assertEqual(loaded.wire_caps['l/Q'], 4.)
        self.assertEqual(loaded.resistors, net.resistors)

    def test_prepare_reconciles_load_ledger_with_analysed_capacitance(self):
        path = read_path(timing_report(True), detailed=True)
        slice_ = prepare(self.design, path, self.liberty, self.spef, self.ports,
                         self.nets, clock_branch=False)
        self.assertAlmostEqual(slice_.networks['l/Q'].total_ff, path.data[0].load_ff)
        self.assertAlmostEqual(slice_.networks['g/Y'].total_ff, path.data[2].load_ff)
        # A valid SPEF with a different wire load must still fail reconciliation.
        changed = read_spef(SPEF.replace('1.35', '1.45'))
        with self.assertRaisesRegex(ValueError, r'CDL/SPEF/SDC load differs from STA at l/Q: 6.55 vs 6.45'):
            prepare(self.design, path, self.liberty, changed, self.ports,
                    self.nets, clock_branch=False)


def synthetic_nand_trace(rc, side):
    # A first-order rising wire response drives the NAND transfer function.
    samples = []
    for t in range(81):
        launch = 1-math.exp(-t/rc)
        output = 1-launch if side else 1.
        samples.append((t, launch, output, output))
    return Trace(samples, ['l/Q', 'g/Y', 'c/D'])


class ControlTests(unittest.TestCase):
    def test_paired_arrival_uses_both_margins_and_detects_swapped_views(self):
        early, late = map(Path, ('recorded-tt-early.lib', 'recorded-tt-late.lib'))
        digests = {early.name: 'early content', late.name: 'late content'}
        record = dict(files={early.name: dict(view='min', sha256=digests[early.name]),
                             late.name: dict(view='max', sha256=digests[late.name])})
        libraries = SimpleNamespace(record=record)
        self.assertTrue(paired_view_order(libraries, (early, late), digests))
        self.assertFalse(paired_view_order(libraries, (late, early), digests))
        self.assertFalse(paired_view_order(libraries, (early, late),
                                          {early.name: digests[late.name], late.name: digests[early.name]}))
        observed = arrival_interval(100., 110., 105.)
        self.assertEqual((observed['early_margin_ps'], observed['late_margin_ps']), (5., 5.))
        self.assertTrue(observed['passed'])
        self.assertTrue(arrival_interval(100., 110., 90.)['passed'])
        self.assertTrue(arrival_interval(100., 110., 121.)['passed'])
        self.assertFalse(arrival_interval(100., 110., 89.99)['passed'])
        self.assertFalse(arrival_interval(100., 110., 121.01)['passed'])
        self.assertFalse(arrival_interval(110., 100., 105.)['passed'])

    def test_added_load_shift_tolerance_with_synthetic_waveforms(self):
        baseline = synthetic_nand_trace(10., 1).edge('c/D', False, 0., 80.)[0]
        loaded = synthetic_nand_trace(16., 1).edge('c/D', False, 0., 80.)[0]
        sta, sta_loaded = 10*math.log(2), 16*math.log(2)
        extra = load_control(sta, sta_loaded, baseline, loaded)
        self.assertTrue(extra['passed'])
        self.assertAlmostEqual(extra['shift']['delta_ps'], 0., places=2)
        self.assertFalse(load_control(sta, sta_loaded, baseline, baseline)['passed'])
        too_small = synthetic_nand_trace(14., 1).edge('c/D', False, 0., 80.)[0]
        self.assertFalse(load_control(sta, sta_loaded, baseline, too_small)['passed'])
        self.assertFalse(load_control(sta_loaded, sta, loaded, baseline)['passed'])
        self.assertTrue(load_control(0., 10., 0., 11.)['passed'])
        self.assertFalse(load_control(0., 10., 0., 11.01)['passed'])

    def test_controlling_value_edge_detection_with_synthetic_waveforms(self):
        path = read_path(timing_report(True), detailed=True)
        design = read_cdl(ROUTED, 'tiny', CDL)
        net, pin, output = find_block(design, path, {'side': 1})
        self.assertEqual((net, pin, output), ('side', 'g/B', 'g/Y'))
        normal = synthetic_nand_trace(10., 1)
        blocked = synthetic_nand_trace(10., 0)
        self.assertTrue(blocked_control(blocked, output, 'c/D', 0., 80.)['blocked'])
        broken = blocked_control(normal, output, 'c/D', 0., 80.)
        self.assertFalse(broken['blocked'])
        self.assertEqual(broken['edges_50_percent'], {output: 1, 'c/D': 1})


class IsolatedMeasurementTests(unittest.TestCase):
    edge_log = ('  delay = 2e-11 targ= 1.02e-09 trig= 1.00e-09\n'
                'slew = 1e-11 targ= 1.025e-09 trig= 1.015e-09\n'
                'before = 0 at= 9e-10\n'
                'settled = 1 at= 4e-09\n'
                'late = 1 at= 4.9e-09\n')

    def measure(self, log, *, required):
        with TemporaryDirectory() as directory:
            sim = Simulator(Path(directory)/'spice', 'model.lib', CDL, None)
            with patch.object(sim, 'run', return_value=log):
                return sim.measure('isolated-rise', Circuit(), 'in', True, 'out', True,
                                   sequential=False, required=required)

    def test_annotated_measurements_are_returned_in_picoseconds(self):
        log = ('Circuit: isolated rising edge\n\n'
               'No. of Data Rows : 50008\n\n'
               '  Measurements for Transient Analysis\n\n'
               + self.edge_log + '\nTotal analysis time (seconds) = 0.01\n')
        self.assertEqual(self.measure(log, required=True), {'delay': 20., 'slew': 10.})

    def test_optional_trial_without_a_measured_edge_returns_none(self):
        log = ('Error: measure delay trig(TARG) : out of interval\n'
               'Error: measure slew trig(TRIG) : out of interval\n'
               'before = 0 at= 9e-10\n'
               'settled = 0 at= 4e-09\n'
               'late = 0 at= 4.9e-09\n')
        self.assertIsNone(self.measure(log, required=False))

    def test_duplicate_measurements_are_rejected(self):
        cases = (('delay', '2e-11', True), ('slew', '-1e-11', True),
                 ('before', '1', True), ('settled', '0', True),
                 ('settled', '0', False), ('late', '0', True))
        for name, value, prepend in cases:
            duplicate = f'{name} = {value}\n'
            log = duplicate + self.edge_log if prepend else self.edge_log + duplicate
            for required in (True, False):
                with self.subTest(name=name, prepend=prepend, required=required):
                    with self.assertRaisesRegex(ValueError,
                                                rf'Duplicate SPICE measurement {name} in isolated-rise'):
                        self.measure(log, required=required)


class MeasurementTests(unittest.TestCase):
    def capture_clock_args(self, path, *, shared, phase):
        design = read_cdl(ROUTED, 'tiny', CDL)
        lib = Liberty(LIBERTY)
        slice_ = prepare(design, path, lib, read_spef(SPEF), {'q': 4.},
                         design.terminals(lib), clock_branch=shared)
        vector = SimpleNamespace(fixed={'side': 1})
        sim = SimpleNamespace(trace=lambda *_: None)
        with patch('checks.digital.paths.spice.clock', wraps=clock) as clock_source:
            full_trace(sim, 'fixture', slice_, path, vector, clock_branch=shared,
                       capture_phase=phase)
        return clock_source.call_args

    def test_shared_root_low_pulse_allows_the_launch_q_to_switch(self):
        path = read_path(timing_report(True), detailed=True)
        source = self.capture_clock_args(path, shared=True, phase='low')
        self.assertEqual(source.args, (10., 0.))
        width = source.kwargs['high_time']
        self.assertGreater(width, 100. + 47. / 2)
        self.assertLess(width, 230. - (40. + 10.) / 2)

    def test_low_pulse_keeps_routed_clock_ramps_in_order(self):
        path = read_path(timing_report(True), detailed=True)
        slew = 81.7
        path = replace(path, capture_clock=(*path.capture_clock[:-1],
                                           replace(path.capture_clock[-1], time_ps=2100., slew_ps=slew)))
        source = self.capture_clock_args(path, shared=False, phase='low')
        self.assertEqual(source.args, (slew, 100.))
        width = source.kwargs['high_time']
        with patch('checks.digital.paths.spice.wave', wraps=wave) as waveform:
            clock(*source.args, **source.kwargs)
        self.assertEqual(waveform.call_args.args[1][2:], [
            (LAUNCH + 100., True), (LAUNCH + 100. + width, False),
            (LAUNCH + 100. + path.period_ps, True)])
        self.assertGreater(width, 2 * slew / 1.2)

    def test_high_pulse_stays_high_for_a_long_path(self):
        path = read_path(timing_report(True), detailed=True)
        path = replace(path, data=(*path.data[:-1], replace(path.data[-1], time_ps=1180.)),
                       capture_clock=(*path.capture_clock[:-1],
                                      replace(path.capture_clock[-1], time_ps=2100., slew_ps=80.)))
        source = self.capture_clock_args(path, shared=False, phase='high')
        self.assertEqual(source.args, (80., 100.))
        width = source.kwargs['high_time']
        self.assertGreater(100. + width - 80. / 1.2, 1180. + 40. / 2)
        self.assertLess(width + 2 * 80. / 1.2, path.period_ps)

    def test_high_pulse_is_capped_to_leave_room_for_the_next_ramp(self):
        path = read_path(timing_report(True), detailed=True)
        slew = 60.
        path = replace(path, data=(*path.data[:-1], replace(path.data[-1], time_ps=1810.)),
                       capture_clock=(*path.capture_clock[:-1],
                                      replace(path.capture_clock[-1], slew_ps=slew)))
        source = self.capture_clock_args(path, shared=False, phase='high')
        self.assertEqual(source.args, (slew, 0.))
        width = source.kwargs['high_time']
        self.assertAlmostEqual(width, path.period_ps - 2 * slew / 1.2 - MIN_RAMP_PS)
        clock(*source.args, **source.kwargs)

    def test_capture_phase_is_checked_at_arrival_past_half_period(self):
        path = read_path(timing_report(True), detailed=True)
        design = read_cdl(ROUTED, 'tiny', CDL)
        lib = Liberty(LIBERTY)
        slice_ = prepare(design, path, lib, read_spef(SPEF), {'q': 4.},
                         design.terminals(lib), clock_branch=False)
        pins = ['l/CLK', 'c/CLK', 'l/Q', 'g/A', 'g/Y', 'c/D', 'c/Q']

        def traces(capture_fall):
            def voltage(t, rise, fall):
                return min(max((t-rise)/10, 0.), 1., max((fall+10-t)/10, 0.))

            return Trace([(t, voltage(t, 1995, 2995),
                           max(voltage(t, 1995, capture_fall), voltage(t, 3995, 5000)),
                           voltage(t, 2095, 5000), voltage(t, 2145, 5000),
                           1-voltage(t, 3095, 5000),
                           1-voltage(t, 3145, 5000) + .3*voltage(t, 3595, 3615),
                           1-voltage(t, 4095, 5000)) for t in range(1500, 4501)], pins)

        for phase, fall, level in (('low', 2045, 0.), ('high', 3495, 1.)):
            with self.subTest(phase=phase):
                trace = traces(fall)
                _, data, _, _, clk_level = path_edges(trace, path, slice_, False, phase)
                self.assertEqual(data['c/D'][0], 3150.)
                self.assertEqual(data['c/D'][1], 6.)
                self.assertEqual(clk_level, level)
        with self.assertRaisesRegex(ValueError, 'was not low throughout the D edge'):
            path_edges(traces(3145), path, slice_, False, 'low')

    def test_signed_residual_components_reconcile(self):
        path = read_path(timing_report(True), detailed=True)
        lookup = {arc.key: delta for arc, delta in zip(path.data_arcs, (1., -2.), strict=True)}
        selected = dict.fromkeys(lookup, -.5)
        distributed = {'arrival': difference(230., 226.), 'budget': difference(255., 249.)}
        lumped = {'arrival': difference(230., 225.), 'budget': difference(255., 248.)}
        split = partition(path, distributed, lumped, lookup, .5, False, selected)
        self.assertEqual(split['arrival']['table'], -1.)
        self.assertEqual(split['budget']['table'], -.5)
        for result in split.values():
            self.assertEqual(result['wire'], 1.)
            self.assertEqual(result['arc_sense'], -1.)
            self.assertEqual(result['after_arc_sense_ps'], result['total'] + 1.)
            self.assertEqual(sum(result[key] for key in ('table', 'wire', 'arc_sense', 'remaining')),
                             result['total'])

    def test_cut_vector_preserves_the_single_side_net(self):
        path = read_path(timing_report(True), detailed=True)
        design = read_cdl(ROUTED, 'tiny', CDL)
        before, sides = requirements(design, path)
        self.assertEqual(before, {'q': 0, 'd': 1})
        self.assertEqual(logical_slice(design, path), {'side': 1})
        # Treat the tiny fixture's held side wire as a top-level input for the cone.
        design.ports.add('side')
        source, boundary = cone_source(design, path, before, sides)
        self.assertEqual(boundary, ['side'])
        self.assertIn('assign side_bits[0] = held[0];', source)


class HoldTimingTests(unittest.TestCase):
    def reports(self, port, *, detailed=True):
        text = timing_report(detailed).split('SUMMARY min')[0]
        start = text.index('Startpoint: l ')
        text = text[start:].replace('Path Type: max', 'Path Type: min')
        text = (text.replace('2.000', '0.000')
                .replace('library setup time', 'library hold time')
                .replace('1.975', '-0.025').replace('1.745 slack', '0.255 slack'))
        if port:
            text = text.replace('Startpoint: l (rising edge-triggered flip-flop',
                                'Startpoint: q (input port')
            start, rest = text.split('0.000 0.000 clock clk (rise edge)\n', 1)
            head, tail = rest.split('l/Q (DFF_X1)\n', 1)
            self.assertIn('l/CLK', head)
            columns = '2 .002 .010 ' if detailed else ''
            text = (start + '0.000 0.000 clock clk (rise edge)\n'
                    f'{columns}.100 .100 ^ q (in)\n' + tail)
        return text

    def test_min_hold_path_and_port(self):
        from checks.digital.paths.timing import report_command

        reg = self.reports(False)
        port = self.reports(True).replace('0.255 slack', '0.250 slack').replace(
            '-0.025', '-0.020')
        text = 'SUMMARY max\n' + timing_report(True) + '\n' + port + reg
        worst = read_path(text, detailed=True, mode='min')
        self.assertEqual((worst.data[0].pin, worst.period_ps, worst.hold_ps), ('q', 0., -20.))
        self.assertEqual(worst.launch_clock, ())
        self.assertEqual([arc.key for arc in worst.data_arcs], [('g/A', 'g/Y')])
        self.assertIn('-rise_from [get_ports {q}]', report_command(worst.group, worst, mode='min'))
        register = read_path(text, detailed=True, mode='min', registers=True)
        self.assertEqual(register.data[0].pin, 'l/Q')
        self.assertEqual(register.slack_ps, 255.)

    def test_hold_rejects_disagreeing_arrival_subtotal(self):
        for detailed in (False, True):
            for port in (False, True):
                with self.subTest(detailed=detailed, port=port):
                    report = self.reports(port, detailed=detailed)
                    self.assertEqual(read_path(report, detailed=detailed, mode='min').arrival_ps, 230.)
                    altered = report.replace('0.230 data arrival time', '9.230 data arrival time', 1)
                    with self.assertRaisesRegex(ValueError, 'data arrival time does not reconcile'):
                        read_path(altered, detailed=detailed, mode='min')

    def test_paths_require_one_finite_arrival_subtotal(self):
        subtotals = ('', 'data arrival time\n', '1e309 data arrival time\n',
                     '0.230 data arrival time\n0.230 data arrival time\n',
                     '0.230 data arrival time\ndata arrival time\n',
                     '0.230 data arrival time\nNaN data arrival time\n')
        for detailed in (False, True):
            reports = (('max', 'register', timing_report(detailed)),
                       ('min', 'register', self.reports(False, detailed=detailed)),
                       ('min', 'port', self.reports(True, detailed=detailed)))
            for mode, start, report in reports:
                for subtotal in subtotals:
                    with self.subTest(detailed=detailed, mode=mode, start=start, subtotal=subtotal):
                        altered = report.replace('\n0.230 data arrival time\n', '\n'+subtotal, 1)
                        with self.assertRaisesRegex(ValueError, 'Expected one finite data arrival time'):
                            read_path(altered, detailed=detailed, mode=mode)

    def test_hold_check_uses_the_minimum_constraint_table(self):
        text = LIBERTY.replace('pin (D) { direction : input; capacitance : 0.001; }', '''
    pin (D) {
      direction : input;
      capacitance : 0.001;
      timing () {
        related_pin : "CLK";
        timing_type : hold_rising;
        fall_constraint (constraint) {
          index_1 ("0.01,0.16"); index_2 ("0.01,0.16");
          values ("-0.025,-0.025", "-0.025,-0.025");
        }
      }
    }''')
        path = read_path(self.reports(False), detailed=True, mode='min')
        arc = Arc(path.capture_clock[-1], path.data[-1])
        native = """Library: tiny
Cell: DFF_X1
CLK ^ -> D v
------- constrained_pin_transition = 0.040
|       related_pin_transition = 0.010
Check = -0.025
"""
        lookup = read_lookup(native, Liberty(text), arc, path.hold_ps, hold=True)
        self.assertEqual((lookup.value_ps, lookup.input_ps, lookup.second), (-25., 40., 10.))
        self.assertIsNone(lookup.table_slew_ps)

    def test_side_search_refuses_held_launch_and_keeps_switching_launch(self):
        from checks.digital.paths.hold_vector import changing_stimulus, search_vectors
        from checks.digital.paths.vector import snapshot

        design = read_cdl(ROUTED_WITH_SIDE_FLOP, 'tiny', CDL)
        path = read_path(self.reports(False), detailed=True, mode='min')
        flops = {cell.pins['Q']: cell for cell in design.instances.values() if 'CLK' in cell.pins}
        inputs = {'clk': 0, 'ld': 1, 'sd': 1}
        cases = []
        # D for the side flop is high on both edges. Only the second state
        # starts with Q low and can therefore change both NAND inputs.
        for side_bit in (1, 0):
            before, state = snapshot(design, {'q': 0, 'side': side_bit, 'cq': 0}, inputs, flops)
            after, _ = snapshot(design, state, inputs, flops)
            cases.append((before, after, {'modulus_changes': False}))
        before, after, _ = cases[0]
        cases.insert(0, (before, after, {'modulus_changes': True, 'edge': 1}))
        vectors, witnesses = search_vectors(design, path, cases, flops.keys())
        self.assertEqual(len(vectors), 1)
        self.assertEqual(vectors[0].changes, {'side': (0, 1)})
        self.assertEqual(witnesses[False]['switching_side_nets'], [])
        self.assertEqual(witnesses[True]['edge'], 1)
        with self.assertRaisesRegex(ValueError, 'incompatible with functional state'):
            before, after, _ = cases[0]
            changing_stimulus(design, path, before, after, flops.keys(), requested={'side'})

    def test_side_sampling_ranks_then_preserves_distinct_switching_sets(self):
        def stimulus(sides, agreement, upstream=()):
            return Stimulus({}, dict.fromkeys((*sides, *upstream), (0, 1)),
                            dict(switching_side_nets=list(sides), sta_edge_agreement=agreement))

        preferred = stimulus(('a', 'b'), 6)
        duplicate = stimulus(('a', 'b'), 6, ('upstream',))
        single = stimulus(('a',), 6)
        other_pair = stimulus(('b', 'c'), 5)
        alternatives = [stimulus(('a', 'b'), 5, (f'u{i}',)) for i in range(6)]
        others = [stimulus((pin,), 3) for pin in ('c', 'd', 'e')]
        cases = [duplicate, single, *alternatives, other_pair, *others, preferred]
        self.assertEqual(selected_vectors(cases[:-1]), cases[:-1])
        self.assertEqual(selected_vectors(cases),
                         [preferred, single, other_pair, *others, duplicate, alternatives[0]])

    def test_same_edge_source_centers_and_capture_offset(self):
        from checks.digital.paths.hold_spice import clock_wave, data_wave

        def crossing_times(stimulus):
            return [float(t) for t in re.findall(r'([\d.]+)p 0\.5\b', stimulus)]

        self.assertEqual(crossing_times(data_wave(0, 1, 40., LAUNCH, port=True))[-1], LAUNCH)
        self.assertEqual(crossing_times(clock_wave(10., LAUNCH))[-1], LAUNCH)
        self.assertEqual(crossing_times(clock_wave(10., LAUNCH+23., capture=True))[-1], LAUNCH+23.)
        self.assertEqual(crossing_times(data_wave(0, 1, 40., LAUNCH))[-1], 1350.)

    def test_hold_slice_wires_same_edge_flops_and_moves_only_capture_clock(self):
        design = read_cdl(ROUTED_WITH_SIDE_FLOP, 'tiny', CDL)
        liberty = Liberty(LIBERTY)
        path = read_path(self.reports(False), detailed=True, mode='min')
        stimulus = Stimulus({}, {'side': (0, 1)}, {'data_before': 1, 'data_after': 0})
        slice_ = HoldSlice(design, path, liberty, read_spef(SPEF), design.terminals(liberty),
                           {'q': 4.}, stimulus)
        self.assertEqual(slice_.networks['l/Q'].retained, {'g/A'})
        self.assertEqual(slice_.networks['s/Q'].retained, {'g/B'})
        self.assertEqual(slice_.networks['g/Y'].retained, {'c/D'})

        def voltage(circuit, node):
            source, = (line for line in circuit.lines if line.startswith('V')
                       and line.split()[1] == node)
            return source.split(maxsplit=3)[3]

        def crossings(signal):
            return [float(t) for t in re.findall(r'([\d.]+)p 0\.5\b', signal)]

        circuit, nodes = slice_.circuit(0., lumped=False)
        moved, moved_nodes = slice_.circuit(23., lumped=False)
        for pin in ('l/CLK', 's/CLK'):
            signal = voltage(circuit, nodes[pin])
            self.assertEqual(crossings(signal), [500., 650., 1000., 1200., LAUNCH])
            self.assertEqual(signal, voltage(moved, moved_nodes[pin]))
        self.assertEqual(crossings(voltage(circuit, nodes[CLK])), [800., 900., LAUNCH])
        self.assertEqual(crossings(voltage(moved, moved_nodes[CLK])), [800., 900., LAUNCH+23.])
        self.assertNotEqual(nodes['l/Q'], nodes['g/A'])
        cells = [line.split()[1:] for line in circuit.lines if line.startswith('X')]
        self.assertIn([nodes['g/A'], nodes['g/B'], nodes['c/D'], 'VDD', 'VSS', 'NAND2_X1'], cells)
        self.assertEqual(sum(pins[-1] == 'DFF_X1' for pins in cells), 3)
        self.assertTrue(any(pins[1:3] == [nodes['s/CLK'], nodes['g/B']] for pins in cells))
        self.assertTrue(any(pins[1:3] == [nodes[CLK], nodes[Q]] for pins in cells))

    def test_routed_hold_capture_branch_moves_at_its_root(self):
        design = read_cdl(ROUTED_WITH_SIDE_FLOP, 'tiny', CDL)
        liberty = Liberty(LIBERTY)
        path = read_path(self.reports(False), detailed=True, mode='min')
        stimulus = Stimulus({}, {'side': (0, 1)}, {'data_before': 1, 'data_after': 0})
        wire = Wire({'clk': 'I', 'l/CLK': 'I', 'c/CLK': 'I', 's/CLK': 'I'},
                    {f'{pin}/CLK': 'DFF_X1' for pin in ('l', 'c', 's')},
                    {'clk': 1.}, [('clk', f'{pin}/CLK', 21.) for pin in ('l', 'c', 's')])
        clock = write_clock_spef(CLOCK_REFERENCE, {'clk': wire})
        spef = read_spef(merge_spef(CLOCK_REFERENCE, clock))
        slice_ = HoldSlice(design, path, liberty, spef, design.terminals(liberty),
                           {'q': 4.}, stimulus, clock_branch=True)
        circuit, nodes = slice_.circuit(0., lumped=False)
        moved, _ = slice_.circuit(23., lumped=False)
        changes = [(a, b) for a, b in zip(circuit.lines, moved.lines, strict=True) if a != b]
        (original, shifted), = changes
        self.assertIn(f'{LAUNCH:g}p 0.5', original)
        self.assertIn(f'{LAUNCH+23:g}p 0.5', shifted)
        self.assertEqual(sum(line.startswith('R') and line.endswith(' 21') for line in circuit.lines), 6)
        self.assertFalse(any(line.startswith('V') and line.split()[1] in (nodes[CLK], nodes['l/CLK'])
                             for line in circuit.lines))

    def test_hold_report_distinguishes_stationary_and_blocked_launches(self):
        path = asdict(read_path(self.reports(False), detailed=True, mode='min'))
        empty = dict(candidate_count=0, runs=[], fastest=None)
        witness = {'modulus_changes': False}
        result = dict(design='divider', corner='tt', machine='test', status='measured', paths={})
        result['paths']['direct'] = dict(
            path={**path, 'data': (path['data'][0], path['data'][-1])}, held={'margin_ps': 30.},
            switching={'in_use': empty})
        result['paths']['gated'] = dict(
            path=path, held={'margin_ps': 30.}, split_ps={'wire': 1., 'capture_phase': -2.},
            switching={'in_use': {**empty, 'stationary_side_witness': witness},
                       'modulus_changes': {**empty, 'stationary_side_witness': None}})
        fastest = dict(stimulus={'proof': {'switching_side_nets': ['side'],
                                           'path_values': {'d': [1, 1]}}},
                       result={'margin_ps': 20., 'actual': {'side_edges': {'later/B': {}}}})
        result['paths']['blocked'] = dict(
            path=path, held={'margin_ps': 30.}, network_audit=[{'driver': 'g/Y', 'net': 'd'}],
            switching={'in_use': dict(candidate_count=1, runs=[fastest], fastest=fastest)})
        report = render(result)
        self.assertIn('| direct | stated use | — | — | — | no side gate on the path |', report)
        self.assertIn('| gated | stated use | — | — | — | no side input moves on the start edge |', report)
        self.assertIn('| gated | modulus changes | — | — | — | start edge does not occur', report)
        self.assertIn('| +1 | — | -2 |', report)
        self.assertIn('| 1 / 1 | 20.000 | — | separate launch (timed arc blocked at `g/Y`) |', report)

    def test_hold_capture_initialization_allows_slow_clock_ramps(self):
        from checks.digital.paths.hold_spice import BEFORE, CLK, STOP, clock_wave

        measured_edge = 1937.
        for slew in (24., 63.112006, 81.699796):
            with self.subTest(slew=slew):
                waveform = clock_wave(slew, measured_edge, capture=True)
                samples = [tuple(map(float, pair)) for pair in
                           re.findall(r'([\d.]+)p ([\d.]+)', waveform)]
                trace = Trace(samples, [CLK])
                self.assertEqual(trace.crossings(CLK, .5, True, 0., BEFORE), [800.])
                self.assertEqual(trace.at(CLK, BEFORE), 0.)
                arrival, transition = trace.edge(CLK, True, BEFORE, STOP)
                self.assertAlmostEqual(arrival, measured_edge)
                self.assertAlmostEqual(transition, slew, places=6)

    def test_hold_sweep_stops_at_pushout_before_wrong_value(self):
        from checks.digital.paths.hold_spice import CLK, Q, STOP, captured, hold_search
        from checks.digital.paths.spice import LAUNCH

        def trial(offset):
            t = LAUNCH + offset
            delay = 20. + max(0., offset-10.)
            clock = [(t-1, 0., 0.), (t+1, 1., 0.)]
            output = [] if offset > 19 else [(t+delay-1, 1., 0.), (t+delay+1, 1., 1.)]
            trace = Trace([(0., 0., 0.), *clock, *output, (STOP, 1., float(bool(output)))], [CLK, Q])
            return captured(trace, True)

        result = hold_search(trial)
        self.assertLessEqual(result['last_pass_ps'], 14.)
        self.assertGreater(result['first_fail_ps'], 14.)
        self.assertLessEqual(result['first_fail_ps']-result['last_pass_ps'], 1.)
        self.assertTrue(trial(result['first_fail_ps'])['correct'])
        self.assertEqual(result['late_status'], 'fails')
        self.assertTrue(result['late']['wrong'])


class InputCooperationTests(unittest.TestCase):
    def test_parallel_gate_and_parity_eligibility(self):
        from checks.digital.paths.hold_cells import cases
        from generators.digital.stdcells.generate import topology

        def edges(cell):
            return cases(cell, topology(cell)[0])[1]

        self.assertEqual(max(len(e.pins) for e in edges('NOR4_X1')), 4)
        self.assertEqual(max(len(e.pins) for e in edges('AOI211_X1')), 3)
        self.assertTrue(edges('MUX2_X1'))
        self.assertFalse(edges('XOR2_X1'))


class HoldPulseTests(unittest.TestCase):
    def test_pulse_search_brackets_first_failure_even_if_late_capture_passes(self):
        from checks.digital.paths.hold_spice import pulse_search

        def trial(offset):
            return {'delay_ps': None if 21 <= offset <= 35 else 20.,
                    'departure_window_ps': (22., 35.)}

        self.assertIsNotNone(trial(512.)['delay_ps'])
        result = pulse_search(trial, 0., 25.)
        self.assertLess(result['last_pass_ps'], 21.)
        self.assertGreaterEqual(result['first_fail_ps'], 21.)
        self.assertLessEqual(result['first_fail_ps']-result['last_pass_ps'], 1.)
        self.assertEqual(result['status'], 'passes')
