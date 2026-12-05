# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.digital.routed_spef.reader import Wire
from checks.digital.sram_ctrl import functional, routed_power as check


def row(internal, switching, leakage):
    return dict(internal=internal, switching=switching, leakage=leakage,
                total=internal + switching + leakage)


class PowerTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_reconciles_instance_rows_in_watts(self):
        report = ('Internal Switching Leakage Total\n'
                  'Power Power Power Power (Watts)\n'
                  '-----\n'
                  '1.000e-06 2.000e-06 3.000e-06 6.000e-06 sram_clock')
        self.assertEqual(check.read_power(report), {'sram_clock': row(1e-6, 2e-6, 3e-6)})
        for bad in (report.replace('6.000', '7.000'), report.replace('Watts', 'nW'),
                    report.replace('2.000', '-2.000'), report + '\n' + report.splitlines()[-1]):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                check.read_power(bad)

    def test_excludes_macro_even_when_opensta_models_switching_at_its_output(self):
        result = check.power_totals({'logic': row(1e-6, 2e-6, 3e-6), check.DRIVER: row(4e-6, 5e-6, 6e-6),
                                    check.MACRO: row(0, 9e-6, 0)})
        self.assertAlmostEqual(result['characterized_w']['switching'], 7e-6, places=15)
        self.assertAlmostEqual(result['characterized_w']['total'], 21e-6, places=15)

    def test_macro_shell_rejects_power_models(self):
        shell = self.work / 'shell.lib'
        shell.write_text(f'library (shell) {{ nom_voltage : 1; voltage_unit : "1V"; '
                         f'cell ({check.physical.MASTER}) {{ pin (CLK) {{}} }} }}')
        info = check.check_shell(shell)
        self.assertEqual(info['status'], 'uncharacterized timing shell')
        self.assertFalse(info['included_in_characterized_total'])
        self.assertEqual(info['nom_voltage_v'], 1.0)
        self.assertEqual(info['power_w'], row(0, 0, 0))
        original = shell.read_text()
        for group in ('cell_leakage_power : 0;', 'leakage_power () { value : 5000; }',
                      'pin (Q) { internal_power () {} }'):
            with self.subTest(group=group):
                shell.write_text(original.replace('pin (CLK)', group + ' pin (CLK)'))
                with self.assertRaisesRegex(ValueError, 'timing shell without power tables'):
                    check.check_shell(shell)

    def test_characterize_refuses_opensta_internal_or_leakage_on_macro(self):
        vcd = self.work / 'window.vcd'
        vcd.write_text('$enddefinitions $end\n#0\n0a\n#1\n1a\n')
        pin = f'{check.MACRO}/CLK'
        instances = {check.MACRO: check.physical.MASTER}
        report = f'''@PARASITICS
@ACTIVITY
Annotated 1 pin activities.
vcd 1
unannotated 0
Annotated pins:
  vcd {pin}
Unannotated pins:
@INSTANCES
{check.MACRO}\t{check.physical.MASTER}
@POWER
Internal Switching Leakage Total
Power Power Power Power (Watts)
{{internal:.6e}} 1.000000e-06 {{leakage:.6e}} {{total:.6e}} {check.MACRO}
@END
'''
        for out, internal, leakage in (('nominal', 0, 0), ('internal', 2e-6, 0), ('leakage', 0, 5e-6)):
            response = SimpleNamespace(stderr='', stdout=report.format(
                internal=internal, leakage=leakage, total=1e-6 + internal + leakage))
            args = ('sta', self.work / out, self.work / 'routed.v', (self.work / 'shell.lib',),
                    vcd, None, {'clock': {pin: ('I', check.physical.MASTER)}}, instances)
            with self.subTest(out=out), patch.object(check, 'command', return_value=response):
                if out == 'nominal':
                    self.assertEqual(check.characterize(*args), ({check.MACRO: row(0, 1e-6, 0)}, 1))
                else:
                    with self.assertRaisesRegex(ValueError, 'OpenSTA assigned internal or leakage power'):
                        check.characterize(*args)

    def driver_power_fixture(self):
        handoff, candidate = self.work / 'handoff', self.work / 'power'
        parent = handoff / 'liberty'
        parent.mkdir(parents=True)
        candidate.mkdir()
        master = check.physical.DRIVER
        qualification = handoff / 'qualification.json'
        qualification.write_text(json.dumps({'master': master}))
        receipt = dict(schema=1, master=master, qualification_sha256=check.routed.digest(qualification), files={})
        for voltage, temperature, tag in check.CORNERS.values():
            for view in ('min', 'max'):
                name = f'zpdk45_clock_driver__{tag}__{view}.lib'
                timing = f'''
library ({tag}_{view}) {{
  nom_voltage : {voltage};
  nom_temperature : {temperature};
  time_unit : "1ns";
  capacitive_load_unit (1, pf);
  voltage_unit : "1V";
  leakage_power_unit : "1nW";
  cell ({master}) {{
    pin (Y) {{ direction : output; timing () {{ related_pin : "A"; }} }}
  }}
}}
'''
                (parent / name).write_text(timing)
                power = timing.replace('pin (Y)', 'leakage_power () { value : 1; } pin (Y)')
                power = power.replace('timing ()', 'internal_power () { related_pin : "A"; } timing ()')
                (candidate / name).write_text(power)
                receipt['files'][name] = dict(timing_sha256=check.routed.digest(parent / name),
                                              candidate_sha256=check.routed.digest(candidate / name))
        record = candidate / 'power-record.json'
        record.write_text(json.dumps(receipt))
        return qualification, record, receipt

    def test_driver_power_requires_qualification_bound_to_receipt(self):
        qualification, record, receipt = self.driver_power_fixture()
        args = record.parent, qualification, [check.physical.DRIVER]
        original = qualification.read_bytes()
        unbound = receipt | {'qualification_sha256': '0' * 64}
        record.write_text(json.dumps(unbound))
        qualification.unlink()
        with self.assertRaisesRegex(FileNotFoundError, r'qualification\.json'):
            check.load_driver_libraries(*args)

        qualification.write_bytes(original)
        with self.assertRaisesRegex(ValueError, 'differs from the routed handoff qualification digest'):
            check.load_driver_libraries(*args)
        unbound.pop('qualification_sha256')
        record.write_text(json.dumps(unbound))
        with self.assertRaisesRegex(ValueError, 'differs from the routed handoff qualification digest'):
            check.load_driver_libraries(*args)

        record.write_text(json.dumps(receipt))
        libraries, digest = check.load_driver_libraries(*args)
        self.assertEqual(libraries.keys(), check.CORNERS.keys())
        self.assertEqual(digest, receipt['qualification_sha256'])
        self.assertEqual(check.load_driver_libraries(*args, record_sha256=check.routed.digest(record)),
                         (libraries, digest))
        with self.assertRaisesRegex(ValueError, r'power-record\.json digest differs'):
            check.load_driver_libraries(*args, record_sha256='0' * 64)

    def test_driver_power_rejects_malformed_qualification_even_with_matching_digest(self):
        qualification, record, receipt = self.driver_power_fixture()
        args = record.parent, qualification, [check.physical.DRIVER]
        original = qualification.read_bytes()
        for malformed, diagnostic in ((b'{', 'Invalid JSON'), (b'\xff', 'Invalid JSON'),
                                      (b'{"master": "\xed\xa0\x80"}', 'Invalid JSON'),
                                      (b'{"value": NaN}', 'Invalid JSON'), (b'null', 'Expected a JSON object')):
            with self.subTest(malformed=malformed):
                qualification.write_bytes(malformed)
                bound = receipt | {'qualification_sha256': check.routed.digest(qualification)}
                record.write_text(json.dumps(bound))
                with self.assertRaisesRegex(ValueError, rf'{diagnostic}.*qualification\.json'):
                    check.load_driver_libraries(*args)

        qualification.write_bytes(original)
        record.write_text(json.dumps(receipt))
        libraries, digest = check.load_driver_libraries(*args)
        self.assertEqual(libraries.keys(), check.CORNERS.keys())
        self.assertEqual(digest, receipt['qualification_sha256'])

    def test_power_libraries_require_matching_payloads_and_bound_timing(self):
        qualification, record, receipt = self.driver_power_fixture()
        candidate = record.parent
        args = candidate, qualification, [check.physical.DRIVER]
        libraries, _ = check.load_driver_libraries(*args)
        self.assertEqual(libraries.keys(), check.CORNERS.keys())
        path = candidate / 'zpdk45_clock_driver__tt_1p00V_27C__min.lib'
        original = path.read_text()
        for fault, diagnostic in (
                (original.replace('direction : output', 'direction : input'), 'timing differs from the parent'),
                (original.replace('value : 1', 'value : 2'), 'power payloads differ')):
            with self.subTest(diagnostic=diagnostic):
                path.write_text(fault)
                receipt['files'][path.name]['candidate_sha256'] = check.routed.digest(path)
                record.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(ValueError, diagnostic):
                    check.load_driver_libraries(*args)

    def test_checks_native_pin_names_and_origin_even_when_counts_match(self):
        report = ('Annotated 3 pin activities.\nvcd 3\nunannotated 1\nAnnotated pins:\n'
                  '  vcd clk\n  vcd sram_clock/Y\n  vcd sram/CLK\nUnannotated pins:\n  VDD')
        pins = {'clk', 'sram_clock/Y', 'sram/CLK'}
        self.assertEqual(check.check_activity(report, pins), 3)
        with self.assertRaisesRegex(ValueError, r"Missing \['sram_clock/Y'\]"):
            check.check_activity(report.replace('sram_clock/Y', 'wrong/Y'), pins)
        with self.assertRaisesRegex(ValueError, 'counts, origins or pin lists disagree'):
            check.check_activity(report.replace('vcd sram/CLK', 'propagated sram/CLK'), pins)

    def test_vcd_control_removes_pin_declaration_but_preserves_alias(self):
        wave = self.work / 'nominal.vcd'
        wave.write_text('''$timescale 1ps $end
$scope module bench $end
$scope module dut $end
$var wire 1 a sram_clk $end
$scope module sram_clock $end
$var wire 1 a Y $end
$upscope $end
$scope module sram $end
$var wire 1 a CLK $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0a
#10
1a
#20
''')
        self.assertEqual(check.vcd_transitions(wave, {'sram_clock/Y', 'sram/CLK'}),
                         {'sram_clock/Y': 1, 'sram/CLK': 1})
        fault = self.work / 'fault.vcd'
        check.drop_vcd_pin(wave, fault, (*functional.DUT, check.DRIVER), 'Y')
        self.assertEqual(check.vcd_transitions(fault, {'sram/CLK'}), {'sram/CLK': 1})
        with self.assertRaisesRegex(ValueError, 'Missing VCD pin declarations'):
            check.vcd_transitions(fault, {'sram/CLK', 'sram_clock/Y'})

    def test_marks_vcd_initial_values_without_changing_transitions_or_duration(self):
        wave = '$enddefinitions $end\n#0\nb0 a\nb1 b\n#1\nb1 a\n#5\n'
        self.assertEqual(check.sta_vcd(wave),
                         wave.replace('#0\nb0 a\nb1 b\n', '#0\n$dumpvars\nb0 a\nb1 b\n$end\n'))
        with self.assertRaisesRegex(ValueError, 'initial values at tick zero'):
            check.sta_vcd(wave.replace('#0', '#2'))

    def test_switching_oracle_uses_spef_capacitance_and_transition_rate(self):
        decoded = SimpleNamespace(wires={
            'sram_clk': Wire(Decimal('0.5e-15'), terminals={
                'sram_clock/Y': ('O', 'CLKBUF_X4'), 'sram/CLK': ('I', check.physical.MASTER)}),
            'data': Wire(Decimal('3e-15'), terminals={'logic/Q': ('O', 'DFF_X1'), 'output': ('O',)}),
            'macro_out': Wire(Decimal('9e-15'), terminals={
                'sram/Q[0]': ('O', check.physical.MASTER), 'logic/D': ('I', 'DFF_X1')}),
        })
        loaded = {check.DRIVER: row(0, 1.25e-6, 0), 'logic': row(0, 1.375e-6, 0),
                  check.MACRO: row(0, 55e-6, 0)}
        no_wire = {name: row(0, 1e-6, 0) for name in loaded}
        counts = {'sram_clock/Y': 16, 'logic/Q': 4}
        result = check.switching_delta(loaded, no_wire, decoded, counts, 16e-9, 1.0)
        self.assertAlmostEqual(result[check.DRIVER]['independent_w'], 0.25e-6, places=15)
        self.assertAlmostEqual(result['logic']['independent_w'], 0.375e-6, places=15)
        self.assertNotIn(check.MACRO, result)
        self.assertAlmostEqual(check.clock_switching({check.DRIVER: row(0, 12.64e-6, 0)},
                                                     result, counts, 16e-9, 1.0), 12.64e-6, places=15)
        with self.assertRaisesRegex(ValueError, 'logic SPEF switching delta differs'):
            check.switching_delta(loaded, no_wire, decoded, counts | {'logic/Q': 5}, 16e-9, 1.0)

    def test_excluded_macro_switching_uses_wire_pin_and_corner_voltage(self):
        lib = self.work / 'load.lib'
        lib.write_text('library (loads) { cell (INV_X1) { pin (A) { capacitance : 0.001; } } }')
        decoded = SimpleNamespace(wires={
            f'data[{bit}]': Wire(Decimal(wire_cap), terminals={
                f'sram/DOUT[{bit}]': ('O', check.physical.MASTER), f'logic{bit}/A': ('I', 'INV_X1')})
            for bit, wire_cap in enumerate(('2e-15', '4e-15'))
        })
        loads = check.macro_output_loads(decoded, (lib,))
        transitions = {'sram/DOUT[0]': 4, 'sram/DOUT[1]': 2}
        for voltage, expected in ((0.9, 0.891e-6), (1, 1.1e-6), (1.1, 1.331e-6)):
            with self.subTest(voltage=voltage):
                estimate, scaled = check.macro_output_switching(loads, transitions, 10e-9, voltage, 0.8, 0.704e-6)
                self.assertAlmostEqual(estimate, expected, places=15)
                self.assertAlmostEqual(scaled, expected, places=15)
        with self.assertRaisesRegex(ValueError, 'Excluded SRAM output-load switching differs'):
            check.macro_output_switching(loads, transitions, 10e-9, 0.9, 0.8, 1.1e-6)

    def test_zeroes_both_capacitance_types_and_retains_resistance(self):
        sample = ('*D_NET n 3\n*CONN\n*I cell:Y O *D BUF_X1\n*CAP\n1 cell:Y 1\n'
                  '2 cell:Y neighbor:1 2\n*RES\n1 cell:Y n:1 52\n*END\n')
        expected = ('*D_NET n 0\n*CONN\n*I cell:Y O *D BUF_X1\n*CAP\n'
                    '*RES\n1 cell:Y n:1 52\n*END\n')
        self.assertEqual(check.zero_spef(sample), expected)
        with self.assertRaisesRegex(ValueError, 'incomplete SPEF'):
            check.zero_spef(sample.removesuffix('*RES\n1 cell:Y n:1 52\n*END\n'))

    def test_checks_outer_receipt_even_if_extraction_validation_passes(self):
        path = self.work / 'routed.spef'
        receipt = self.work / 'extraction.json'
        path.write_text('fixture')
        receipt.write_text(json.dumps({'spef_sha256': check.routed.digest(path)}))
        parsed = dict(spef_sha256=check.routed.digest(path), route_inputs={'routed.v': 'verilog'},
                      selected_kit_files={'views.lib': 'kit'})
        binding = parsed['route_inputs'], 'flow', parsed['selected_kit_files'], 'physical'
        summary = dict(selector='typ', spef_sha256=check.routed.digest(path),
                       extraction_receipt_sha256=check.routed.digest(receipt))
        with patch.object(check.routed, 'validate_output', return_value=parsed), \
             patch.object(check, 'read_spef', return_value='parsed'):
            self.assertEqual(check.load_spef(self.work, None, binding, 'typ', summary), (path, 'parsed'))
            with self.assertRaisesRegex(ValueError, 'differ from the routed SPEF result'):
                check.load_spef(self.work, None, binding, 'typ', summary | {'spef_sha256': 'stale'})
            receipt.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'differ from the routed SPEF result'):
                check.load_spef(self.work, None, binding, 'typ', summary)

    def test_checks_corner_order_for_each_power_group_and_mode(self):
        groups = ('controller_logic_w', 'clock_driver_w')
        corners = {
            corner: {'modes': {mode: {group: row(value, value, 4 - value) for group in groups}
                               for mode in functional.MODES}}
            for corner, value in [('ss', 1), ('tt', 2), ('ff', 3)]
        }
        check.corner_sanity(corners)
        for mode, component, corner in (('write', 'switching', 'ss'), ('read', 'internal', 'ss'),
                                        ('idle', 'leakage', 'ff')):
            for group in groups:
                with self.subTest(mode=mode, group=group, component=component):
                    faulty = corners[corner]['modes'][mode][group]
                    with patch.dict(faulty, {component: 4}), \
                         self.assertRaisesRegex(ValueError, f'{group} {component} power in {mode}'):
                        check.corner_sanity(corners)
