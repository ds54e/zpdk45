# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test the voltage audit and run planted switching faults with pinned ngspice."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all
from checks.mixed import io_up_kickback_check as check
from examples.mixed.converter import dual_domain_bench as bench
from examples.mixed.converter import io_up_mitigation as mitigation
from generators.symbols.schematic import thkox_library_source


def scratch():
    build = bench.ROOT/'build'
    build.mkdir(exist_ok=True)
    return TemporaryDirectory(prefix='kickback-test-', dir=build)


class KickbackTests(unittest.TestCase):
    def test_audit_keeps_exact_peaks_and_only_waives_rail_tied_microvolts(self):
        names = ['rail', 'tap', 'return', 'signal', 'core']
        trace = bench.Trace([(0, 1.8, 1.8, 0, 0, 1.0),
                             (1, 1.8, 1.800014, 0, 1.800005, 1.100001)], names)
        devices = (
            ('xdut.xa', 'nfet_thkox_x', ('tap', 'signal', 'return', 'return')),
            ('xdut.xb', 'pfet_thkox_x', ('rail', 'return', 'rail', 'rail')),
            ('xdut.xc', 'nfet_core_x', ('core', 'return', 'return', 'return')),
        )
        rails = {'rail': 1.8, 'tap': 1.8, 'return': 0., '0': 0.}
        result = check.oxide_audit(trace, devices, {'xdut': 'converter'}, rails)
        self.assertEqual(result['terminal_maxima']['thick']['voltage_V'], 1.800014)
        self.assertEqual(result['terminal_maxima']['thin']['voltage_V'], 1.100001)
        self.assertEqual(result['thick_dynamic_maximum']['voltage_V'], 1.800005)
        self.assertEqual([row['device'] for row in result['rail_tied_noise']], ['xdut.xa'])
        self.assertEqual([row['device'] for row in result['overdrives']], ['xdut.xa', 'xdut.xc'])
        self.assertEqual(result['overdrives'][0]['nodes'], ('signal', 'return'))

    def test_guarded_inputs_fail_before_native_tools(self):
        nominal_model = thkox_library_source(bench.ROOT).read_bytes()
        contracts = check.all_contracts()
        for name in ('nfet_thkox', 'pfet_thkox'):
            contracts[name] = json.loads((bench.ROOT/'devices/thkox'/f'{name}.json').read_text())
        up, out = mitigation.mitigated()
        devices = list(up.devices)
        index = next(i for i, device in enumerate(devices) if device.model == 'nfet_thkox')
        devices[index] = replace(devices[index], width=900)
        invalid_size = replace(up, devices=tuple(devices)), out
        with scratch() as directory:
            root = Path(directory)
            model = root/bench.MODEL_DIR/bench.THICK_LIB
            model.parent.mkdir(parents=True)
            for arguments, data, circuits, expected in (
                (['--temp', '85'], nominal_model, (up, out), 'temperature'),
                ([], nominal_model + b' ', (up, out), 'SHA-256'),
                ([], nominal_model, invalid_size, 'out-of-range'),
                (['--v-core', '0.95'], nominal_model, (up, out), 'requires 1.0 V core'),
                (['--v-io', '1.75'], nominal_model, (up, out), 'requires 1.0 V core'),
                (['--timeout', '299'], nominal_model, (up, out), '300 s timeout'),
            ):
                with (self.subTest(expected=expected, arguments=arguments),
                      patch.object(bench, 'installed_kit', return_value=root),
                      patch.object(check, 'all_contracts', return_value=contracts),
                      patch.object(mitigation, 'mitigated', return_value=circuits),
                      patch.object(check, 'pinned_spice') as tool,
                      patch.object(bench, 'stage_models') as stage,
                      patch.object(bench, 'native') as native):
                    model.write_bytes(data)
                    receipt = root/'result.json'
                    self.assertEqual(check.main(['--out', str(receipt), *arguments]), 2)
                    result = json.loads(receipt.read_text())
                    self.assertEqual(result['status'], 2)
                    self.assertFalse(result['simulation_started'])
                    self.assertIn(expected, result['error'])
                    stage.assert_not_called()
                    tool.assert_not_called()
                    native.assert_not_called()

    def test_check_has_no_unregistered_entry_point(self):
        self.assertNotIn('checks/mixed/io_up_kickback_check.py', run_all.unregistered())

    def test_wire_order_is_independent_of_extractor_node_names(self):
        cell = '.subckt receiver A Y\nXn Y gate 0 0 nfet_thkox_x\n'
        first = cell + 'Rfirst A u 6\nRmid u v 1\nRlast v gate 5\nC1 A Y 1e-15\n.ends receiver\n'
        second = cell + 'Rfirst gate j 5\nRmid j k 1\nRlast k A 6\nC1 A Y 1e-15\n.ends receiver\n'
        ordered = mitigation.order_wire_nodes(first)
        self.assertEqual(ordered, mitigation.order_wire_nodes(second))
        self.assertEqual(ordered, mitigation.order_wire_nodes(ordered))

    def test_receive_damping_leaves_clamps_on_pad_side(self):
        receiver = """.subckt IO_IN_IO VSSIO VDDIO PAD Y
XLow VSSIO clamp_lo dio_np W=1000 L=2000
XHigh clamp_hi VDDIO dio_pn W=1000 L=2000
XOneN RECEIVE_BAR gn local_lo VSSIO nfet_thkox_x
XOneP RECEIVE_BAR gp local_hi VDDIO pfet_thkox_x
XTwoN Y RECEIVE_BAR output_lo VSSIO nfet_thkox_x
XTwoP Y RECEIVE_BAR output_hi VDDIO pfet_thkox_x
Rpad PAD pad_contact 2
Rclamp_lo pad_contact clamp_lo 1
Rclamp_hi pad_contact clamp_hi 1
Rsplit pad_contact gate_contact 3
Rgate_n gate_contact gn 1
Rgate_p gate_contact gp 1
.ends IO_IN_IO
"""
        altered = mitigation.condition_receiver(receiver, check.all_contracts())
        self.assertIn('Rsplit pad_contact RECEIVER_GATE_FEED 3', altered)
        self.assertIn('XRReceiveSlew RECEIVER_GATE_FEED gate_contact res_poly W=100 L=12000', altered)
        self.assertIn('XRReceiveOutHigh Y output_hi res_poly W=100 L=200000', altered)
        self.assertEqual(set(receiver.splitlines()) - set(altered.splitlines()),
                         {'Rsplit pad_contact gate_contact 3'})

    def test_core_slew_changes_only_the_named_instance_input(self):
        core = (
            '.subckt AOI211_X1 A1 A2 B C Y VDD VSS\n.ends AOI211_X1\n'
            '.subckt ramp_ctrl VDD VSS clk\n'
            'X5f39325f gate a2 b c out VDD VSS AOI211_X1\n'
            'Xother gate a2 b c out2 VDD VSS AOI211_X1\n'
            '.ends ramp_ctrl\n'
        )
        network = bench.Network(core, 'ramp_ctrl', {}, {})
        altered = mitigation.condition_controller(network, check.all_contracts())
        self.assertEqual(altered.spice, core.replace(
            'X5f39325f gate a2 b c out VDD VSS AOI211_X1',
            'X5f39325f AOI_A1_DAMPED a2 b c out VDD VSS AOI211_X1\n'
            'XRAoiA1_1 gate AOI_A1_R1 res_poly W=100 L=200000\n'
            'XRAoiA1_2 AOI_A1_R1 AOI_A1_R2 res_poly W=100 L=200000\n'
            'XRAoiA1_3 AOI_A1_R2 AOI_A1_R3 res_poly W=100 L=200000\n'
            'XRAoiA1_4 AOI_A1_R3 AOI_A1_DAMPED res_poly W=100 L=200000'))


class NativeKickbackControls(unittest.TestCase):
    def assert_overdrive(self, variant, threshold):
        with scratch() as directory:
            receipt = Path(directory)/'result.json'
            self.assertEqual(check.main(['--out', str(receipt), '--standalone', variant]), 1)
            result = json.loads(receipt.read_text())
        self.assertEqual(result['status'], 1)
        self.assertEqual(result['ngspice'], '44.2')
        self.assertTrue(result['simulation_started'])
        shifter = result['standalone']['IO_UP']
        self.assertEqual(shifter['status'], 1)
        self.assertGreater(shifter['oxide']['terminal_maxima']['thick']['voltage_V'], threshold)
        self.assertTrue(any(peak['oxide'] == 'thick' and peak['voltage_V'] > threshold
                            for peak in shifter['oxide']['overdrives']))

    def test_unmitigated_baseline(self):
        self.assert_overdrive('baseline', 2.0)

    def test_bypassed_slew_resistors_and_isolation(self):
        self.assert_overdrive('bypassed', 1.85)


def load_tests(loader, tests, pattern):
    # Repository discovery is the tool-free suite. Selecting this module
    # directly also exercises the two transient controls with installed tools.
    if pattern is None:
        return tests
    return loader.loadTestsFromTestCase(KickbackTests)
