# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Scan test cell, shift equivalence and the twelve high-threshold cells.

Parsing, fault-replay and receipt tests need no EDA tool. Tests that run ngspice, KLayout
or LVS are skipped in fast mode and run in the full and native checks.
"""
from dataclasses import replace
import os
from pathlib import Path
import re
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from checks.digital import hvt_stdcell_card as card
from checks.digital import scan_liberty
from checks.digital import scan_shift_equiv as equiv
from checks.evidence_schema import validate_receipt
from checks.liberty import validation
from generators.digital.liberty import writer
from generators.digital.stdcells import scan_attr
from generators.digital.liberty.parse import parse
from generators.digital.stdcells import hvt_library as hvt
from generators.digital.stdcells.generate import build, cdl
from tests.test_liberty import fixture

NATIVE = unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires the pinned EDA tools')


def changed_scan_cell(text, old, new):
    return validation.change_cell(text, 'SDFF_X1', lambda cell: cell.replace(old, new, 1))


def check_scan_controls(test, receipt):
    test.assertEqual({c['control_id'] for c in receipt['negative_controls']},
                     {'broken_scan_wire', 'open_si_wire', 'duplicate_test_cell', *equiv._faults()})
    test.assertTrue(all(c['passed'] and c['observed'] == 'FAIL' for c in receipt['negative_controls']))


class ScanTestCellTests(unittest.TestCase):
    names = ('DFF_X1', 'SDFF_X1')

    def replay_liberty(self, filename, text):
        with tempfile.TemporaryDirectory() as work:
            library = Path(work) / filename
            library.write_text(text)
            with patch.object(equiv, 'SHIPPED', library), patch.object(equiv, 'spice', return_value=[]):
                return equiv.run()

    def round_trip(self, text):
        injected = scan_attr.inject(text)
        self.assertEqual(scan_attr.strip(injected), text)
        return injected

    def test_injection_changes_no_measured_byte(self):
        text = equiv.SHIPPED.read_text()
        injected = self.round_trip(text)
        self.assertEqual(injected, scan_liberty.add_test_cell(text))
        self.assertEqual(injected.count('test_cell ()'), 1)
        for suffix in ('', '__min'):
            data = fixture(names=self.names)
            plain, emitted = writer.emit(data, library_suffix=suffix), scan_attr.emit(data, library_suffix=suffix)
            self.assertEqual(scan_attr.strip(emitted), plain)
            self.assertEqual(validation.scan_structure(parse(emitted), cdl(build('SDFF_X1'))), 13)

    def test_reset_scan_group_and_measured_bytes_in_both_line_endings(self):
        source = equiv.SHIPPED.parent/'v50/zpdk45_v50_tt_1p00V_27C.lib'
        plain = source.read_bytes().decode()
        expected = scan_liberty.add_test_cell(plain)
        reset = scan_attr.test_cell(cell_name='SDFFR_X1')
        self.assertEqual(reset, scan_liberty.test_cell('SDFFR_X1'))
        self.assertIn('next_state : "D"; clear : "!RN";', reset)
        self.assertIn('pin (RN) { direction : input; }', reset)
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=newline):
                injected = self.round_trip(plain.replace('\n', newline))
                self.assertEqual(injected, expected.replace('\n', newline))
                self.assertEqual(injected.count('test_cell ()'), 2)
                self.assertRaises(ValueError, scan_attr.inject, injected)
                self.assertEqual(equiv.liberty(None, injected), [])

    def test_reset_alone_and_before_the_other_scan_cell(self):
        for tail in ('', 'cell (SDFF_X1) {}'):
            text = 'library (x) { cell ("SDFFR_X1") {\n}\n' + tail + '}\n'
            injected = self.round_trip(text)
            self.assertIn('cell ("SDFFR_X1") {\n' + scan_liberty.test_cell('SDFFR_X1'), injected)
            self.assertEqual(injected.count('test_cell ()'), 1 + bool(tail))
        self.assertRaises(ValueError, scan_attr.test_cell, 'INV_X1')

    def test_foreign_group_and_duplicate_reset_are_rejected(self):
        prefix = 'library (x) { cell (SDFF_X1) {} cell (SDFFR_X1) {} '
        foreign = prefix + 'cell (INV_X1) { test_cell () {} } }'
        duplicate = prefix + 'cell ("SDFFR_X1") {} }'
        for operation in (scan_attr.inject, scan_attr.strip):
            self.assertRaisesRegex(ValueError, 'Unexpected test_cell.*INV_X1', operation, foreign)
            self.assertRaisesRegex(ValueError, 'exactly one SDFFR_X1', operation, duplicate)

    def test_complex_attributes_without_semicolons_do_not_hide_groups(self):
        for prefix in ('pin_equal (A, A)\n', 'pin_equal (A, A) /* gap */ other ("()")\r\n'):
            header = 'cell (SDFF_X1) {\n'
            for scan in ('', header + '  area : 1; }'):
                plain = 'library (x) { cell (INV_X1) { ' + prefix + 'test_cell () {} }' + scan + '}'
                annotated = plain.replace(header, header + scan_attr.test_cell())
                for operation, text in ((scan_attr.inject, plain), (scan_attr.strip, annotated)):
                    with self.subTest(prefix=prefix, scan=scan, operation=operation.__name__):
                        self.assertRaisesRegex(ValueError, 'Unexpected test_cell.*INV_X1', operation, text)
            for name in ('SDFF_X1', 'SDFFR_X1'):
                cell = prefix + f'cell ({name}) {{ \t\n}}'
                source = 'library (x) { ' + cell + '}'
                self.assertEqual(self.round_trip(source), source.replace('{ \t', '{' + scan_liberty.test_cell(name) + ' \t'))
                duplicate = 'library (x) { ' + cell * 2 + '}'
                self.assertRaisesRegex(ValueError, 'exactly one ' + name, scan_attr.inject, duplicate)

    def test_strip_rejects_damaged_missing_or_extra_reset_groups(self):
        clean = scan_attr.inject('library (x) { cell (SDFF_X1) {} cell (SDFFR_X1) {\n} }')
        reset = scan_attr.test_cell('SDFFR_X1')
        for replacement in ('', reset + reset, reset.replace('!RN', 'RN'), reset.replace('pin (RN)', 'pin (D)'),
                            reset.replace('}', '', 1), scan_attr.test_cell(), '/* moved */' + reset):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                scan_attr.strip(clean.replace(reset, replacement))

    def test_shift_controls_on_plain_and_annotated_euler_views(self):
        for version in ('v40', 'v50'):
            path = equiv.SHIPPED.parent/version/f'zpdk45_{version}_tt_1p00V_27C.lib'
            text = path.read_text()
            with self.subTest(version=version):
                with patch.object(equiv, 'spice', return_value=[]):
                    self.assertEqual(equiv.evaluate(text=text), [])
                annotated = scan_liberty.add_test_cell(text).replace('\n', '\r\n')
                decoy = '/*' + scan_liberty.test_cell().replace('\n', '\r\n') + '*/\r\n'
                for wire in equiv.BROKEN:
                    self.assertTrue(equiv.liberty(wire, decoy + annotated))
                receipt = self.replay_liberty(path.name, annotated)
                self.assertEqual(receipt['verdict'], 'PASS', receipt['levers'])
                check_scan_controls(self, receipt)

    def test_second_injection_and_missing_cell_raise(self):
        text = equiv.SHIPPED.read_text()
        self.assertRaisesRegex(ValueError, 'already has a test cell', scan_attr.inject, scan_attr.inject(text))
        for broken in (text.replace('cell (INV_X1)', 'cell (SDFF_X1)'), 'library (x) {\n}\n'):
            self.assertRaisesRegex(ValueError, 'exactly one', scan_attr.inject, broken)
        self.assertRaisesRegex(ValueError, 'canonical', scan_attr.strip, text)

    def test_library_without_scan_cell_passes_through(self):
        plain = 'library (x) {\n  cell (INV_X1) {\n    area : 1;\n  }\n  cell (DFF_X1) { }\n}\n'
        self.assertEqual(scan_attr.inject(plain), plain)
        self.assertEqual(scan_attr.strip(plain), plain)
        renamed = equiv.SHIPPED.read_text().replace('cell (SDFF_X1)', 'cell (SDFF_X2)')
        self.assertEqual(scan_attr.inject(renamed), renamed)
        decoy = 'library (x) {\n/* cell (SDFF_X1) { */\n  cell (INV_X1) { }\n}\n'
        self.assertEqual(scan_attr.inject(decoy), decoy)
        self.assertRaisesRegex(ValueError, 'already has a test cell', scan_attr.inject,
                               plain.replace('area : 1;', 'test_cell () {}'))

    def test_two_scan_cells_raise(self):
        text = 'library (x) {\n  cell (SDFF_X1) {\n  }\n  cell (SDFF_X1) {\n  }\n}\n'
        self.assertRaisesRegex(ValueError, 'exactly one', scan_attr.inject, text)

    def test_punctuation_in_cell_names_preserves_the_owner(self):
        for spelling in ('INV-X1', 'INV.A[2]', '"INV,X1"'):
            plain = f'library (x) {{ cell ({spelling}) {{ area : 1; }} }}'
            name, = parse(plain).children('cell')[0].args
            self.assertEqual(self.round_trip(plain), plain)
            both = plain.replace('cell', 'cell (SDFF_X1) {} cell')
            self.assertEqual(self.round_trip(both), scan_attr.inject(both.replace(spelling, 'INV_X1'))
                             .replace('INV_X1', spelling))
            for operation in (scan_attr.inject, scan_attr.strip):
                self.assertRaisesRegex(ValueError, 'Unexpected test_cell.*' + re.escape(name),
                                       operation, plain.replace('area : 1;', 'test_cell () {}'))
                self.assertRaises(ValueError, operation, plain.replace(spelling, 'INV,X1'))

    def test_padded_and_inline_crlf_headers_in_both_orders(self):
        names = ('SDFF_X1', 'SDFFR_X1')
        for header in ('\r\n', ' \t \r\n', ' ', ' /* inline */ '):
            for order in (names, names[::-1]):
                with self.subTest(header=header, order=order):
                    cells = [f'cell ({name}) {{{header}  area : 1; }}' for name in order]
                    text = 'library (x) {\r\n' + '\r\n'.join(cells) + '}'
                    annotated = self.round_trip(text)
                    self.assertNotRegex(annotated, r'(?<!\r)\n')
                    self.assertEqual([(c.args[0], len(c.children('test_cell'))) for c in parse(annotated).children('cell')],
                                     [(name, 1) for name in order])
        header = 'cell (SDFFR_X1) { \t\r\n'
        plain = 'library (x) {\r\n' + header + '  area : 1;\r\n}\r\n}\r\n'
        annotated = plain.replace(header, header + scan_liberty.test_cell('SDFFR_X1').replace('\n', '\r\n'))
        self.assertEqual(scan_attr.strip(annotated), plain)
        self.assertEqual(scan_attr.inject(plain), annotated)

    def test_round_trip_is_byte_exact_for_every_header_ending(self):
        shipped = equiv.SHIPPED.read_text()
        header = '  cell (SDFF_X1) {'
        for ending in ('\n', ' ', '\r\n', ' \n', '\t \n', '\t', ''):
            with self.subTest(ending=ending):
                text = shipped.replace(header + '\n', header + ending, 1)
                injected = self.round_trip(text)
                newline = '\r\n' if ending == '\r\n' else '\n'
                group = scan_attr.test_cell().replace('\n', newline)
                self.assertEqual(injected.replace(group, '', 1), text)
                self.assertEqual(injected.count('test_cell ()'), 1)
                self.assertEqual(equiv.liberty(None, text), [])
                if ending.endswith('\n') and ending != newline:
                    legacy = shipped.replace(header + '\n', header + scan_liberty.test_cell() + ending, 1)
                    self.assertTrue(injected == legacy, 'Padded LF moved the scan group')
                    self.assertEqual(scan_attr.strip(legacy), text)
                    self.assertEqual(equiv.liberty(None, legacy), [])

    def test_inline_and_hidden_duplicates_are_found(self):
        base = 'library (x) {\n  cell (SDFF_X1) {\n    pin (D) { direction : input; }%s\n  }\n}\n'
        for tail in (' test_cell () {}', ' test_cell () { ff (IQ, IQN) { next_state : "D"; } }'):
            with self.subTest(tail=tail), self.assertRaisesRegex(ValueError, 'already has a test cell'):
                scan_attr.inject(base % tail)
        self.assertRaisesRegex(ValueError, 'already has a test cell', scan_attr.inject, base % '\n    test_cell () {}')

    def test_comments_and_strings_are_not_groups_or_headers(self):
        decoy = 'library (x) {\n/*\n  cell (SDFF_X1) {\n*/\ncell(SDFF_X1) { }\n}\n'
        quoted = 'library (x) {\n  cell (SDFF_X1) {\n    pin (Q) { note : "test_cell () {"; }\n  }\n}\n'
        for injected in (scan_attr.inject(decoy), self.round_trip(quoted)):
            cell, = parse(injected).children('cell')
            self.assertEqual(len(cell.children('test_cell')), 1)

    def test_inject_keeps_neighbouring_cells_byte_identical(self):
        text = equiv.SHIPPED.read_text()
        injected, group = scan_attr.inject(text), scan_attr.test_cell()
        self.assertEqual(injected.replace(group, '', 1), text)
        self.assertEqual(injected.count(group), 1)

    def test_liberty_layer_rejects_every_fault_of_the_shipped_text(self):
        text = equiv.SHIPPED.read_text()
        self.assertEqual(equiv.liberty(None, text), [])
        faults = dict(equiv._faults())
        faults['liberty_setup_arc_from_q'] = lambda t: changed_scan_cell(
            t, 'related_pin : "CLK";', 'related_pin : "Q";')
        faults['liberty_next_state_ignores_si_on_the_cell_only'] = lambda t: changed_scan_cell(
            t, '(!SE & D) | (SE & SI)', 'D')
        self.assertGreaterEqual(len(faults), 5)
        for name, fault in faults.items():
            with self.subTest(fault=name):
                mutated = fault(text)
                self.assertNotEqual(mutated, text)
                self.assertTrue(equiv.liberty(None, mutated), name)
        for label, mutated in validation.mutations(text).items():
            if label.startswith('scan_'):
                with self.subTest(fault=label):
                    self.assertTrue(equiv.liberty(None, mutated), label)

    def test_shift_controls_ignore_decoys_and_comments_in_attributes(self):
        text = (equiv.SHIPPED.parent/'v50/zpdk45_v50_tt_1p00V_27C.lib').read_text()
        header = '  cell (SDFF_X1) {\n'
        decoys = ('    /* next_state : "(!SE & D) | (SE & SI)"; */\n    /* related_pin : "CLK"; */\n'
                  '    // timing_type : rising_edge; when : "SE";\n'
                  '    note : "escaped \\" } /* pin (Q) { */";\n')
        mode = 'timing_type : rising_edge;\n        when : "SE";'
        text = text.replace(header, header + decoys).replace(mode, mode.replace(';\n', '; /* Scan mode */\n'), 1)
        annotated = scan_attr.inject(text.replace('\n', '\r\n'))
        measured, _ = equiv._views(annotated)
        self.assertEqual(equiv.liberty(None, annotated), [])
        for name, fault in equiv._faults().items():
            with self.subTest(control=name):
                self.assertIn(decoys.replace('\n', '\r\n'), fault(measured))
                self.assertEqual(equiv._liberty_control(name, fault, measured)['observed'], 'FAIL')

    def test_only_the_selected_attribute_value_changes(self):
        state = '"(!SE & D) | (SE & SI)"'
        body = (f'other () {{ next_state : {state}; related_pin : "CLK"; }}'
                f'ff (IQ, IQN) {{ next_state /*}}*/: {state}; }}'
                'pin (D) { timing () { timing_type : hold_rising; related_pin : "CLK"; }'
                'timing () { related_pin : // target\n "CLK"; timing_type : setup_rising; }}'
                'pin (Q) { timing () { when : /* mode */ "SE"; timing_type : rising_edge; }}')
        text = self.round_trip('library (x) { cell ("SDFF_X1") {' + body + '}}')
        for name, old, new in (('liberty_next_state_ignores_si', state, '"D"'),
                               ('liberty_setup_arc_from_si', '"CLK"', '"SI"'),
                               ('liberty_clock_to_q_mode', '"SE"', '"!SE"')):
            before, _, after = text.rpartition(old)
            self.assertEqual(equiv._faults()[name](text), before + new + after)

    def test_output_must_drive_the_state_and_tables_must_hold_numbers(self):
        text = equiv.SHIPPED.read_text()

        high_z = changed_scan_cell(text, '    pin (Q) {', '    pin (Q) {\n      three_state : "SE";')
        self.assertTrue(any('does not drive IQ' in line for line in equiv.liberty(None, high_z)))
        other = changed_scan_cell(text, '    pin (Q) {\n      direction : output;\n      function : "IQ";',
                            '    pin (Q) {\n      direction : output;\n      function : "IQN";')
        self.assertTrue(equiv.liberty(None, other))
        emptied = validation.change_cell(text, 'SDFF_X1', lambda cell: re.sub(
            r'(when : "SE";\s+timing_sense : non_unate;\s+cell_rise \(delay\) \{)\s+values \([^;]+;', r'\1', cell, count=1))
        self.assertNotEqual(emptied, text)
        self.assertTrue(any('cell_rise has no numeric table' in line for line in equiv.liberty(None, emptied)))
        short = changed_scan_cell(
            text, 'values ("0.0175, 0.0165, 0.0165, 0.0175, 0.0185, 0.0225, 0.0285"', 'values ("1"')
        self.assertTrue(any('constraint has no numeric table' in line for line in equiv.liberty(None, short)))
        for name, mutated in (('three_state', high_z), ('empty_table', emptied)):
            with self.subTest(fault=name):
                self.assertEqual(self.replay_liberty('mutated.lib', mutated)['verdict'], 'FAIL')

    def test_non_finite_transistor_samples_are_mismatches(self):
        stdout = ''.join(f'q{k} = nan\n' for k in range(len(equiv.VECTORS)))
        done = CompletedProcess(['ngspice'], 0, stdout, '')
        with patch.object(equiv, 'run_tool', return_value=done), patch.object(equiv, 'executable', return_value='ngspice'):
            for text in ('nan', 'inf', '-inf'):
                done.stdout = stdout.replace('nan', text)
                self.assertEqual(len(equiv.spice(None)), len(equiv.VECTORS))
            done.stdout = stdout
            receipt = equiv.run()
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertGreaterEqual(receipt['metrics']['mismatches'], len(equiv.VECTORS))

    def test_damaged_outer_next_state_still_gives_a_fail_receipt(self):
        text = changed_scan_cell(
            equiv.SHIPPED.read_text(), 'next_state : "(!SE & D) | (SE & SI)";', 'next_state : "D";')
        receipt = self.replay_liberty('damaged.lib', text)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertIn('liberty next_state SE=1 D=0 SI=1: got 0', receipt['levers'][0] + ' '.join(receipt['levers']))
        self.assertIn('INCONCLUSIVE', {c['observed'] for c in receipt['negative_controls']})

    def test_local_axis_overrides_must_match_the_values(self):
        text = equiv.SHIPPED.read_text()
        self.assertEqual(equiv.liberty(None, text), [])
        mutated = validation.change_cell(text, 'SDFF_X1', lambda cell: re.sub(
            r'(when : "SE";\s+timing_sense : non_unate;\s+cell_rise \(delay\) \{)',
            r'\1\n          index_2 ("0.001, 0.002");', cell, count=1))
        self.assertNotEqual(mutated, text)
        self.assertTrue(any('cell_rise has no numeric table' in line for line in equiv.liberty(None, mutated)))
        self.assertEqual(self.replay_liberty('local_axis.lib', mutated)['verdict'], 'FAIL')

    def test_simple_values_attribute_is_not_a_table(self):
        text = equiv.SHIPPED.read_text()
        head = r'(when : "SE";\s+timing_sense : non_unate;\s+cell_rise \(delay\) \{)\s+values \([^;]+;'
        def table(body):
            return validation.change_cell(text, 'SDFF_X1', lambda cell: re.sub(head, lambda m: m.group(1) + body, cell, count=1))
        simple = table('\n          index_2 ("0.001");\n          values : "1234567";')
        complex_ = table('\n          index_2 ("0.001");\n          values ("1", "2", "3", "4", "5", "6", "7");')
        self.assertNotEqual(simple, text)
        diagnostic = 'cell_rise has no numeric table'
        self.assertTrue(any(diagnostic in line for line in equiv.liberty(None, simple)))
        self.assertFalse(any(diagnostic in line for line in equiv.liberty(None, complex_)))

    def test_next_state_is_evaluated_for_every_vector(self):
        text = equiv.SHIPPED.read_text().replace('(!SE & D) | (SE & SI)', '(!SE & D) | (SE & D)', 1)
        found = equiv.liberty(None, text)
        self.assertTrue(any('liberty next_state SE=1 D=0 SI=1: got 0' in line for line in found), found)

    def test_wiring_faults_fail_the_switch_and_liberty_layers(self):
        self.assertEqual(equiv.switch_level(None), [])
        self.assertEqual(equiv.liberty(None), [])
        for wire in equiv.BROKEN:
            with self.subTest(wire=wire):
                self.assertTrue(equiv.switch_level(wire))
                self.assertTrue(equiv.liberty(wire))

    def test_receipt_without_the_transistor_layer(self):
        with patch.object(equiv, 'spice', return_value=[]):
            receipt, broken = equiv.run(), equiv.run('broken_scan_wire')
        self.assertEqual(receipt['verdict'], 'PASS', receipt['levers'])
        self.assertEqual(broken['verdict'], 'FAIL')
        check_scan_controls(self, receipt)

    def test_expected_arcs_follow_the_state_function(self):
        for pin, expected in (('D', {'!SE'}), ('SI', {'SE'}), ('SE', {'!D & SI', 'D & !SI'})):
            self.assertEqual(equiv.sensitising(pin), expected, pin)


@NATIVE
class ScanLiveTests(unittest.TestCase):
    def test_equivalence_receipt_passes_with_controls(self):
        receipt = equiv.run()
        self.assertEqual(receipt['verdict'], 'PASS', receipt['levers'])
        self.assertEqual(receipt['consumer_gate'], 'v50-digital-scan-test-cell')
        check_scan_controls(self, receipt)
        validate_receipt(receipt)

    def test_broken_scan_wire_fails_in_every_layer(self):
        for wire in equiv.BROKEN:
            with self.subTest(wire=wire):
                receipt = equiv.run(wire)
                self.assertEqual(receipt['verdict'], 'FAIL')
                self.assertTrue(receipt['levers'])
                for layer in (equiv.switch_level, equiv.spice, equiv.liberty):
                    self.assertTrue(layer(wire), layer.__name__)
        self.assertEqual(equiv.spice(None), [])


def synthetic_table():
    row = dict(ioff_a_svt=2e-9, ioff_a_hvt=1e-9, tpd_s_svt=1e-11, tpd_s_hvt=2e-11)
    return {n: {c: dict(row) for c in card.CORNERS} for n in hvt.NAMES}


def synthetic_layout():
    rules = hvt.rules_nm()
    return dict(violations=dict(clean={}, gap_20nm={}, gap_10nm={'PRJ.VTH.2': 1}),
                lvs={**{n: 'match' for n in hvt.NAMES}, 'svt_reference': 'mismatch'},
                gap_nm=float(rules['PRJ.VTH.2']) + 400, widths=float(rules['PRJ.VTH.1']) + 100)


def check_hvt_controls(test, receipt):
    controls = {c['control_id']: c for c in receipt['negative_controls']}
    test.assertEqual(set(controls), {'svt_as_hvt', 'prj_vth_2_gap_10nm', 'lvs_svt_reference_for_hvt_layout'})
    test.assertTrue(all(c['passed'] and c['observed'] == 'FAIL' for c in controls.values()))


class HVTFaultReplayTests(unittest.TestCase):
    """Receipt logic on synthetic results, without any tool."""

    def qualify(self, layout=None, table=None, **options):
        return card.qualify(layout or synthetic_layout(), table or synthetic_table(), [], **options)

    def test_complete_results_pass(self):
        receipt = self.qualify()
        self.assertEqual(receipt['verdict'], 'PASS', receipt['levers'])
        self.assertEqual((receipt['metrics']['cells'], receipt['metrics']['corners']), (12, 3))
        self.assertEqual(receipt['model_file'], 'models/fit/v21_temp/zpdk45_hvt.lib')

    def test_failed_boundary_row_is_reported_not_raised(self):
        for row in ('clean', 'gap_20nm'):
            layout = synthetic_layout()
            layout['violations'][row] = {'PRJ.VTH.2': 1}
            receipt = self.qualify(layout)
            self.assertEqual(receipt['verdict'], 'FAIL')
            self.assertIn(f'DRC violations in the {row} row', receipt['summary'])

    def test_lvs_must_complete_with_a_mismatch_for_the_reference(self):
        for status, observed in (('match', 'PASS'), ('error', 'INCONCLUSIVE')):
            layout = synthetic_layout()
            layout['lvs']['svt_reference'] = status
            receipt = self.qualify(layout)
            control, = [c for c in receipt['negative_controls'] if c['control_id'].startswith('lvs_')]
            self.assertEqual((receipt['verdict'], control['observed'], control['passed']), ('FAIL', observed, False))
        layout = synthetic_layout()
        layout['lvs']['INV_X1_HVT'] = 'error'
        self.assertEqual(self.qualify(layout)['verdict'], 'FAIL')
        del layout['lvs']['NAND2_X1_HVT']
        self.assertEqual(self.qualify(layout)['verdict'], 'FAIL')

    def test_partial_or_incomplete_coverage_is_not_a_pass(self):
        one = {n: {c: r for c, r in v.items()} for n, v in synthetic_table().items() if n == 'INV_X1_HVT'}
        self.assertEqual(self.qualify(table=one, names=hvt.NAMES[:1])['verdict'], 'FAIL')
        for fields in (('DFF_X1_HVT', 'ff'), ('DFF_X1_HVT', 'ff', 'tpd_s_hvt'), ('AND2_X1_HVT',)):
            with self.subTest(fields=fields):
                table = synthetic_table()
                row = table
                for field in fields[:-1]:
                    row = row[field]
                del row[fields[-1]]
                receipt = self.qualify(table=table)
                self.assertEqual(receipt['verdict'], 'FAIL')
                if len(fields) == 3:
                    self.assertIn('measurement is missing', receipt['summary'])
        self.assertEqual(self.qualify(corners=('tt',))['verdict'], 'FAIL')
        with patch.object(card, 'check_layout', return_value=synthetic_layout()), \
                patch.object(card, 'characterise', return_value=one):
            self.assertEqual(card.card(names=hvt.NAMES[:1], corners=card.CORNERS)['verdict'], 'FAIL')

    def test_svt_as_hvt_substitution_fails(self):
        table = synthetic_table()
        self.assertEqual(card.judge(table, hvt.NAMES, card.CORNERS), [])
        self.assertTrue(card.judge(card.svt_as_hvt(table)))
        for name, corner, metric, reason in (('NAND2_X1_HVT', 'ss', 'ioff_a', 'I_off_HVT is not below I_off_SVT'),
            ('DFF_X1_HVT', 'ff', 'tpd_s', 't_pd_HVT is not above t_pd_SVT')):
            changed = synthetic_table()
            row = changed[name][corner]
            row[f'{metric}_hvt'] = row[f'{metric}_svt']
            self.assertEqual(card.judge(changed), [f'{name} {corner}: {reason}'])
        check_hvt_controls(self, self.qualify())

    def test_tier_is_the_twelve_cells(self):
        self.assertEqual(len(hvt.NAMES), 12)
        for index, name in ((0, 'INV_X1_HVT'), (-1, 'DFF_X1_HVT')):
            self.assertEqual(hvt.NAMES[index], name)
        self.assertTrue(set(hvt.CELLS_3) <= set(hvt.CELLS_12))
        self.assertRaises(ValueError, hvt.build_hvt, 'NOR4_X1_HVT')

    def test_guarded_netlists_use_only_hvt_devices(self):
        for name in hvt.NAMES:
            text = hvt.cdl_hvt(hvt.build_hvt(name))
            self.assertRegex(text, rf'\.subckt {name} ')
            self.assertNotRegex(text, r'(?m)(core|^M)')
            self.assertTrue(re.search(r'nfet_hvt_x', text) and re.search(r'pfet_hvt_x', text))

    def test_simulation_binds_the_named_model_at_the_kit_conditions(self):
        found = card.conditions()
        self.assertEqual({k: (v['vdd'], v['temp_c']) for k, v in found.items()},
                         {'tt': (1.0, 27.0), 'ss': (0.9, 125.0), 'ff': (1.1, -40.0)})
        self.assertEqual((found['tt']['delvto_n'], found['tt']['delvto_p']), (0.0, 0.0))
        self.assertEqual([(found[c]['delvto_n'], found[c]['delvto_p']) for c in ('ss', 'ff')],
                         [(0.0284, -0.0275), (-0.0284, 0.0275)])
        self.assertTrue(card.HVT_MODEL.is_file())
        self.assertTrue(str(card.HVT_MODEL).endswith('models/fit/v21_temp/zpdk45_hvt.lib'))
        self.assertIn('v21_temp/zpdk45_hvt.lib', card.model_line('hvt', 'ss'))
        self.assertNotIn('hvt_x', card.model_line('hvt', 'ff'))
        for corner in card.CORNERS:
            text = card.hvt_netlist('NAND2_X1_HVT', corner)
            self.assertNotRegex(text, r'(?m)^X|core')
            devices = re.findall(r'(?m)^M\S+ (?:\S+ ){4}([np])fet_hvt .*delvto=(\S+)$', text)
            self.assertEqual([p for p, _ in devices], ['n', 'n', 'p', 'p'])
            self.assertEqual({float(v) for p, v in devices if p == 'n'}, {found[corner]['delvto_n']})
            self.assertEqual({float(v) for p, v in devices if p == 'p'}, {found[corner]['delvto_p']})
        deck = card.deck('NAND2_X1', card.contracts(('NAND2_X1',))['NAND2_X1'], 'delay', 'hvt', 'ss', '/w')
        for fragment in ('.temp 125', 'VDD VDD 0 0.9', 'val=0.45'):
            self.assertIn(fragment, deck)

    def test_simulation_netlist_follows_the_hvt_cell_built_for_lvs(self):
        real = card.hvt_netlist('NAND2_X1_HVT', 'tt')
        substitute = replace(hvt.build_hvt('NOR2_X1_HVT'), name='NAND2_X1_HVT')
        self.assertEqual(len(substitute.devices), len(hvt.build_hvt('NAND2_X1_HVT').devices))
        with patch.object(card.hvt, 'build_hvt', return_value=substitute):
            swapped = card.hvt_netlist('NAND2_X1_HVT', 'tt')
        self.assertNotEqual(swapped, real)
        nor = card.hvt_netlist('NOR2_X1_HVT', 'tt')
        self.assertEqual(swapped.replace('NAND2_X1_HVT', 'X'), nor.replace('NOR2_X1_HVT', 'X'))


class HVTStaleReportTests(unittest.TestCase):
    def test_earlier_summaries_are_never_reused(self):
        names = hvt.NAMES[:1]
        with tempfile.TemporaryDirectory() as work, patch.object(card, 'executable', return_value='python'), \
                patch.object(card, '_run', return_value=CompletedProcess(['python'], 1, '', '')) as run:
            clean = '[{"id": "clean", "status": "clean"}, {"id": "gap_20nm", "status": "clean"}, ' \
                    '{"id": "gap_10nm", "status": "violations"}]'
            Path(work, 'drc-summary.json').write_text(clean)
            Path(work, 'lvs-summary.json').write_text(
                '[{"id": "INV_X1_HVT", "status": "match"}, {"id": "svt_reference", "status": "mismatch"}]')
            for key in ('clean', 'gap_20nm', 'gap_10nm'):
                Path(work, f'row_{key}.lyrdb').write_text('<name>PRJ.VTH.1</name><name>PRJ.VTH.2</name><name>PRJ.VTH.3</name>')
            self.assertRaisesRegex(ValueError, 'no summary', card.check_layout, work, names)
            with patch.object(card, 'characterise', return_value={}):
                self.assertRaises(ValueError, card.card, work, names)
            self.assertTrue(run.called)


@NATIVE
class HVTCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.receipt = card.card()

    def test_card_passes_with_validated_receipt(self):
        receipt = self.receipt
        self.assertEqual(receipt['verdict'], 'PASS', receipt['levers'])
        self.assertEqual(receipt['consumer_gate'], 'v50-digital-hvt-stdcells')
        validate_receipt(receipt)
        metrics = receipt['metrics']
        self.assertEqual((metrics['cells'], metrics['corners'], metrics['lvs_cells_matched']), (12, 3, 12))
        self.assertEqual((metrics['drc_violations_clean_rows'], metrics['raw_waveform_files']), (0, 0))
        self.assertGreaterEqual(metrics['min_vth_to_svt_gap_nm'], metrics['prj_vth_2_nm'])
        self.assertGreaterEqual(metrics['min_vth_width_nm'], metrics['prj_vth_1_nm'])

    def test_every_cell_leaks_less_and_is_slower_at_every_corner(self):
        table = self.receipt['table']
        self.assertEqual(set(table), set(hvt.NAMES))
        for name, corners in table.items():
            self.assertEqual(set(corners), {'tt', 'ss', 'ff'})
            for corner, row in corners.items():
                with self.subTest(cell=name, corner=corner):
                    self.assertLess(row['ioff_a_hvt'], row['ioff_a_svt'])
                    self.assertGreater(row['tpd_s_hvt'], row['tpd_s_svt'])
            # Delay orders ss, tt, ff at the kit supplies and temperatures, for both thresholds.
            for vt in ('svt', 'hvt'):
                self.assertGreater(corners['ss'][f'tpd_s_{vt}'], corners['tt'][f'tpd_s_{vt}'])
                self.assertGreater(corners['tt'][f'tpd_s_{vt}'], corners['ff'][f'tpd_s_{vt}'])

    def test_live_negative_controls_fail(self):
        check_hvt_controls(self, self.receipt)
        self.assertTrue(card.judge(card.svt_as_hvt(self.receipt['table'])))

    def test_vth_clearance_rule_is_enforced_by_the_deck(self):
        rows, _ = card.layout_rows(hvt.NAMES[:1])
        for gap in (10, 20):
            self.assertEqual(hvt.marker_gap_nm(rows[f'gap_{gap}nm']), float(gap))
        with tempfile.TemporaryDirectory() as work:
            found = card.check_layout(work, hvt.NAMES[:1])
        for row, violations in (('clean', {}), ('gap_20nm', {}), ('gap_10nm', {'PRJ.VTH.2': 1})):
            self.assertEqual(found['violations'][row], violations, row)
        self.assertEqual(found['lvs'], {'INV_X1_HVT': 'match', 'svt_reference': 'mismatch'})


@NATIVE
class HVTSubstitutedCellTests(unittest.TestCase):
    def test_substituted_circuit_fails_under_the_nand2_stimulus(self):
        substitute = replace(hvt.build_hvt('NOR2_X1_HVT'), name='NAND2_X1_HVT')
        spec = card.contracts(('NAND2_X1',))['NAND2_X1']
        with tempfile.TemporaryDirectory() as work, patch.object(card.hvt, 'build_hvt', return_value=substitute):
            card.write_netlists(work, ['NAND2_X1_HVT'], ('tt',))
            with self.assertRaisesRegex(ValueError, 'ngspice failed|missing delay measurement'):
                card.measure('NAND2_X1', spec, 'hvt', 'tt', work)


class LeakageAndStateRegressionTests(unittest.TestCase):
    def test_dff_leakage_initializes_each_state_and_rejects_bad_q(self):
        spec = card.contracts(('DFF_X1',))['DFF_X1']
        text = card.deck('DFF_X1', spec, 'leak', 'svt', 'tt', '/w')
        states = [(0, 0), (1, 0), (1, 1), (0, 1)]
        self.assertEqual([(v['D'], v['CLK']) for v in card.leakage_vectors(spec)], states)
        fields = re.search(r'VCLK CLK 0 PWL\(([^)]*)\)', text)[1].split()
        clock = list(zip(map(float, fields[::2]), map(float, fields[1::2])))
        fields = re.search(r'VD D 0 PWL\(([^)]*)\)', text)[1].split()
        data = list(zip(map(float, fields[::2]), map(float, fields[1::2])))
        for k, (q, clk) in enumerate(states):
            start, sample = k*card.HOLD, (k+.8)*card.HOLD
            self.assertEqual(next(v for t, v in reversed(data) if t <= start + 1.5e-9), q)
            changes = [v for (_, prev), (t, v) in zip(clock, clock[1:])
                       if start + 2*card.EDGE < t < sample and v != prev]
            self.assertEqual(changes, [1, 0] + [1]*clk)
            window = f'from={sample:.6g} to={(k+1)*card.HOLD:.6g}'
            self.assertIn(f'.meas tran q{k} avg v(Q) {window}', text)
            self.assertIn(f'.meas tran il{k} avg i(VDD) {window}', text)
        output = '\n'.join(f'il{k} = -1e-9\nq{k} = {q}' for k, q in enumerate((0, 1, 1, 1)))
        with patch.object(Path, 'write_text'), \
                patch.object(card, '_run', return_value=CompletedProcess([], 0, output, '')):
            with self.assertRaisesRegex(ValueError, r'q3=1 V, expected Q=0 with CLK=1'):
                card.measure('DFF_X1', spec, 'svt', 'tt', '/w')

    def test_liberty_next_state_syntax_and_truth_table(self):
        def mismatches(expr):
            cell, = parse(f'library (x) {{ cell (SDFF_X1) {{ ff (IQ, IQN) {{ next_state : "{expr}"; }} }} }}').children('cell')
            return equiv._state_mismatches(cell)

        for expr in ('(!SE * D) + (SE * SI)', '(!SE D) | (SE SI)', '(!SE & D) | (SE & SI)',
                     '((!SE)&D)|(SE&SI)', '!SE !!D ^ SE (SI) + 1 ^ 1'):
            with self.subTest(expr=expr):
                self.assertEqual(mismatches(expr), [])
        for expr in ('SE(D)', '2 | D', '', 'D + * SI', '01 | D', 'CLK', '(D', 'D)', 'D!SI'):
            with self.subTest(expr=expr):
                self.assertEqual(mismatches(expr), [f'liberty next_state {expr!r} cannot be evaluated'])
        self.assertIn('liberty next_state SE=0 D=0 SI=1: got 1', mismatches('D | SI'))
