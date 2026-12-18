# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Scan Liberty and insertion qualification controls without EDA tools."""
from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks.common import ROOT
from checks.digital import scan_liberty
from checks.digital.scan_insertion import qualify
from checks.liberty import sta, validation
from generators.digital.liberty import record, writer
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import build, cdl
from tests.test_liberty import fixture


class ScanLibertyTests(unittest.TestCase):
    names = ('DFF_X1', 'SDFF_X1')

    def test_canonical_readback_preserves_measured_bytes(self):
        for suffix in ('', '__min', '__max'):
            with self.subTest(view=suffix):
                data = fixture(names=self.names)
                plain = writer.emit(data, library_suffix=suffix)
                text = scan_liberty.emit(data, library_suffix=suffix)
                self.assertEqual(scan_liberty.strip_test_cell(text), plain)
                readback = scan_liberty.read_library(text, 'tt', names=self.names, library_suffix=suffix)
                self.assertEqual(writer.validated(readback), writer.read_values(plain))
                for invalid in (plain, text.replace('test_scan_out;', 'test_scan_in;', 1)):
                    with self.assertRaisesRegex(ValueError, '[Tt]est cell'):
                        scan_liberty.read_library(invalid, 'tt', names=self.names, library_suffix=suffix)

    def test_independent_structure_rejects_wrong_scope_roles_clock_and_pins(self):
        text = scan_liberty.emit(fixture(names=self.names))
        netlist = cdl(build('SDFF_X1'))
        self.assertEqual(validation.scan_structure(parse(text), netlist), 13)
        group = scan_liberty.test_cell()
        mutations = (
            group.replace('test_scan_enable;', 'test_scan_enable_inverted;'),
            group.replace('clocked_on : "CLK"', 'clocked_on : "!CLK"'),
            group.replace('next_state : "D"', 'next_state : "SI"'),
            group.replace('ff (IQ, IQN)', 'ff (IQN, IQ)'),
            group.replace('function : "IQ"', 'function : "IQN"'),
            group.replace('direction : output;', 'direction : input;'),
            group.replace('    }\n', '      pin (EXTRA) { direction : input; }\n    }\n'),
        )
        for bad in mutations:
            with self.subTest(group=bad), self.assertRaisesRegex(ValueError, 'Incorrect SDFF_X1 test cell'):
                validation.scan_test_cell(parse(text.replace(group, bad, 1)))
        for bad in ('', group+group):
            with self.assertRaisesRegex(ValueError, 'Expected one SDFF_X1 test cell'):
                validation.scan_test_cell(parse(text.replace(group, bad, 1)))
        extra = text.replace('  cell (DFF_X1) {\n', '  cell (DFF_X1) {\n'+group, 1)
        with self.assertRaisesRegex(ValueError, 'Unexpected Liberty test cell'):
            validation.scan_test_cell(parse(extra))

    def test_independent_structure_preserves_cdl_order_and_se_constraints(self):
        text = scan_liberty.emit(fixture(names=self.names))
        netlist = cdl(build('SDFF_X1'))
        with self.assertRaisesRegex(ValueError, 'terminal order mismatch'):
            validation.scan_structure(parse(text), netlist.replace('SDFF_X1 D SI', 'SDFF_X1 SI D', 1))
        continued = netlist.replace('Q VDD VSS\n', 'Q VDD\n  + VSS\n', 1)
        self.assertNotEqual(continued, netlist)
        self.assertEqual(validation.scan_structure(parse(text), continued), 13)
        for continuation in ('+ EXTRA', '\n* Comment\n  + EXTRA'):
            extra_port = netlist.replace('Q VDD VSS\n', f'Q VDD VSS\n{continuation}\n', 1)
            with self.assertRaisesRegex(ValueError, 'terminal order mismatch'):
                validation.scan_structure(parse(text), extra_port)
        for condition in ('!D & SI', 'D & !SI'):
            fault = validation.remove_timing_group(text, 'SDFF_X1', 'CLK', condition=condition)
            with self.assertRaisesRegex(ValueError, 'sequential timing groups'):
                validation.scan_structure(parse(fault), netlist)


class ResetScanLibertyTests(unittest.TestCase):
    views = ROOT/'liberty/v50'
    typical = views/'zpdk45_v50_tt_1p00V_27C.lib'
    netlist = ('.SUBCKT SDFF_X1 D SI SE CLK Q VDD VSS\n.ENDS\n'
               '.SUBCKT SDFFR_X1 D SI SE CLK RN Q VDD VSS\n.ENDS\n')

    def test_shipped_56_cell_text_round_trip(self):
        sources = sorted(self.views.glob('*.lib'))
        self.assertEqual(len(sources), 3)
        for source in sources:
            with self.subTest(view=source.name):
                original = source.read_bytes()
                text = scan_liberty.add_test_cell(original.decode())
                lib = parse(text)
                self.assertEqual(len(lib.children('cell')), 56)
                self.assertEqual(validation.scan_structure(lib, self.netlist), 48)
                stripped = scan_liberty.strip_test_cell(text)
                self.assertEqual(stripped.encode(), original)
                self.assertEqual(scan_liberty.add_test_cell(stripped), text)

    def test_rejects_missing_malformed_swapped_and_extra_test_cells(self):
        text = scan_liberty.add_test_cell(self.typical.read_text())
        scan = scan_liberty.test_cell()
        reset = scan_liberty.test_cell('SDFFR_X1')
        scan_header = '  cell (SDFF_X1) {\n'
        reset_header = '  cell (SDFFR_X1) {\n'
        dffr_header = '  cell (DFFR_X1) {\n'
        swapped = text.replace(scan_header + scan, scan_header + reset, 1)
        swapped = swapped.replace(reset_header + reset, reset_header + scan, 1)
        missing_reset = text.replace(reset, '', 1)
        controls = {
            'missing reset group': missing_reset,
            'swapped groups': swapped,
            'missing clear': text.replace(reset, reset.replace(' clear : "!RN";', ''), 1),
            'missing RN': text.replace(reset, reset.replace('      pin (RN) { direction : input; }\n', ''), 1),
            'wrong signal type': text.replace(reset, reset.replace('test_scan_out;', 'test_scan_in;'), 1),
            'duplicate group': text.replace(reset, reset + reset, 1),
            'group on DFFR_X1': text.replace(dffr_header, dffr_header + scan, 1),
            'group moved to DFFR_X1': missing_reset.replace(dffr_header, dffr_header + reset, 1),
            'inline group on DFFR_X1': text.replace(dffr_header, '  cell (DFFR_X1) { test_cell () {}\n', 1),
        }
        for name, invalid in controls.items():
            with self.subTest(control=name):
                self.assertNotEqual(invalid, text)
                with self.assertRaisesRegex(ValueError, '[Tt]est cell'):
                    scan_liberty.strip_test_cell(invalid)
                with self.assertRaisesRegex(ValueError, '[Tt]est cell'):
                    validation.scan_test_cell(parse(invalid))

    def test_strip_rejects_noncanonical_boundaries(self):
        plain = self.typical.read_text()
        text = scan_liberty.add_test_cell(plain)
        reset = scan_liberty.test_cell('SDFFR_X1')
        header = '  cell (SDFFR_X1) {\n'
        malformed = '  cell (SDFFR_X1)  {\n'
        with self.assertRaisesRegex(ValueError, 'SDFFR_X1 header'):
            scan_liberty.add_test_cell(plain.replace(header, malformed, 1))
        controls = {
            'five-space closing brace': text.replace(reset, reset.replace('\n    }\n', '\n     }\n'), 1),
            'group preceded by another line': text.replace(header + reset, header + '\n' + reset, 1),
            'noncanonical reset header': text.replace(header, malformed, 1),
            'noncanonical reset header without group': text.replace(header + reset, malformed, 1),
        }
        for name, invalid in controls.items():
            with self.subTest(control=name):
                self.assertNotEqual(invalid, text)
                with self.assertRaisesRegex(ValueError, 'test cell'):
                    scan_liberty.strip_test_cell(invalid)

    def test_rejects_invalid_scan_inventory_and_repeated_injection(self):
        scan, reset = ('  cell (SDFF_X1) {\n', '  cell (SDFFR_X1) {\n')
        for headers in (reset, scan + scan + reset, scan + reset + reset):
            with self.subTest(headers=headers):
                for convert in (scan_liberty.add_test_cell, scan_liberty.strip_test_cell):
                    with self.assertRaisesRegex(ValueError, 'test cell'):
                        convert(headers)
        for header in ('    test_cell () {', '    area : 1; test_cell /* group */ () {'):
            with self.subTest(header=header), self.assertRaisesRegex(ValueError, 'test cell'):
                scan_liberty.add_test_cell(scan + header)


class ScanQualificationTests(unittest.TestCase):
    def test_source_views_require_the_checkout_record(self):
        with TemporaryDirectory() as directory:
            scratch = Path(directory)
            source = scratch/'installed'
            out = scratch/'liberty'
            shutil.copytree(ROOT/'liberty', source)
            receipt = source/'record.json'
            published = json.loads(receipt.read_bytes())
            name, = [name for name, entry in published['files'].items()
                     if entry['corner'] == 'ss' and entry['view'] == 'max']
            path = source/name
            # Increase a max-view transition without changing the timing structure
            # or the corner-order summary. The edited copy can verify against itself.
            edited, count = re.subn(r'(rise_transition \(delay\) \{\n +values \(")([^,]+)',
                                   lambda m: m[1]+format(float(m[2])*1.001, writer.PRECISION),
                                   path.read_text(), count=1)
            self.assertEqual(count, 1)
            path.write_text(edited)
            netlist = cdl(build('SDFF_X1'))
            with self.assertRaisesRegex(ValueError, 'Installed Liberty file differs from the checkout record'):
                qualify.qualify_views(out, source, netlist)
            self.assertFalse(out.exists())
            self.assertFalse((scratch/'views.json').exists())

            published['files'][name]['sha256'] = record.digest(path.read_bytes())
            receipt.write_text(json.dumps(published)+'\n')
            self.assertEqual(record.verify(source), published)
            with self.assertRaisesRegex(ValueError, 'Installed Liberty record differs from the checkout record'):
                qualify.qualify_views(out, source, netlist)
            self.assertFalse(out.exists())
            self.assertFalse((scratch/'views.json').exists())

    def test_replacement_checks_functional_pins_across_net_numbering(self):
        def module(cell, first):
            state = list(range(first, first+4))
            data = list(range(first+4, first+8))
            return dict(netnames={'state': {'bits': state}, 'next': {'bits': data}},
                        cells={f'ff{i}': dict(type=cell, connections={'D': [data[i]], 'Q': [state[i]]})
                               for i in range(4)})

        synth = module(qualify.BASE, 2)
        scan = module(qualify.SCAN, 20)
        self.assertEqual(len(qualify.verify_replacement(scan, synth)), 4)

        feedback = deepcopy(scan)
        pins = feedback['cells']['ff3']['connections']
        pins['D'] = pins['Q']
        with self.assertRaisesRegex(ValueError, 'Functional D connection differs on ff3'):
            qualify.verify_replacement(feedback, synth)

        swapped = deepcopy(scan)
        first, last = (swapped['cells'][name]['connections'] for name in ('ff0', 'ff3'))
        first['Q'], last['Q'] = last['Q'], first['Q']
        with self.assertRaisesRegex(ValueError, 'Functional Q connection differs on ff0'):
            qualify.verify_replacement(swapped, synth)

    def test_fault_observation_requires_scan_out_difference(self):
        clean = [('0', '0000')]*4
        faulty = [('1', '0001'), *clean[1:]]
        verify = qualify.verify_fault_observation
        self.assertEqual(verify('control', clean, faulty, clean, faulty), ('0000', '1000'))
        with self.assertRaisesRegex(ValueError, 'escaped after functional capture'):
            verify('control', clean, clean, clean, faulty)
        with self.assertRaisesRegex(ValueError, 'clean trace differed'):
            verify('control', clean, faulty, faulty, faulty)
        with self.assertRaisesRegex(ValueError, 'fault trace differed'):
            verify('control', clean, faulty, clean, clean)

    def test_optimized_python_keeps_the_fault_observation_gate(self):
        result = subprocess.run(
            [sys.executable, '-O', '-m', 'unittest',
             'tests.test_liberty_scan.ScanQualificationTests.test_fault_observation_requires_scan_out_difference'],
            cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)

    def test_sta_data_report_checks_startpoint_pin_and_transition(self):
        report = """Startpoint: D (input port clocked by scan_clock)
Endpoint: dut (rising edge-triggered flip-flop clocked by scan_clock)
Path Type: min
   0.000000000    0.199999988 ^ dut/D (SDFF_X1)
                  0.000000000 ^ dut/CLK (SDFF_X1)
  -0.014500000   -0.014500000   library hold time
"""
        label = '0-min-rise-D'
        args = (-0.0145, 'library hold time')
        self.assertTrue(sta.scan_probe_row(label, report, *args)['passed'])
        scan_report = report.replace('Startpoint: D ', 'Startpoint: SI ').replace('dut/D ', 'dut/SI ')
        self.assertTrue(sta.scan_probe_row('1-min-rise-SI', scan_report, *args)['passed'])
        falling_report = report.replace('^ dut/D', 'v dut/D')
        self.assertTrue(sta.scan_probe_row('0-min-fall-D', falling_report, *args)['passed'])
        for bad in (scan_report, falling_report, report.replace('Startpoint: D ', 'Startpoint: SI '),
                    report.replace('dut/D ', 'dut/SI ')):
            row = sta.scan_probe_row(label, bad, *args)
            self.assertEqual(row['actual_ns'], args[0])
            self.assertFalse(row['passed'])
