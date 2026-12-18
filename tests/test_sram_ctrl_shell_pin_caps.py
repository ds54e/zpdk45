# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the routed 8x2 SRAM shell's input loads and their effect in OpenSTA."""
from math import isfinite
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.common import ROOT, command
from checks.digital.sram_ctrl import physical, routed_power, routed_spef
from generators.klayout.manifest import executable

TT_LIBERTY = ROOT / 'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
INPUTS = ('CLK', 'CS', 'WE', 'A[0]', 'A[1]', 'A[2]', 'DIN[0]', 'DIN[1]')
PROBE = '''module probe (input stimulus, clk, write_enable, input [2:0] address,
              input [1:0] write_data, output observed);
  INV_X1 drive (.A(stimulus), .Y(observed));
  ZPDK45_SRAM_8X2 sram (.CLK(clk), .CS(observed), .WE(write_enable), .A(address), .DIN(write_data));
endmodule
'''
STA_SCRIPT = '''read_liberty cells.lib
read_liberty shell.lib
read_verilog probe.v
if {![link_design probe]} { error "Cannot link SRAM load probe" }
create_clock -name probe_clock -period 2
set_input_delay -clock probe_clock 0 [get_ports stimulus]
set_output_delay -clock probe_clock 0 [get_ports observed]
set_input_transition 0.020 [get_ports stimulus]
set_power_activity -input_ports [get_ports stimulus] -activity 1 -duty 0.5 -clock [get_clocks probe_clock]
set_load 0 [get_nets observed]
puts "@POWER"
report_power -digits 12 -instances [get_cells drive]
puts "@END_POWER"
set_load 0.001 [get_nets observed]
set paths [find_timing_paths -path_delay max_rise -from [get_ports stimulus] -to [get_ports observed]]
if {[llength $paths] != 1} { error "Expected one rising path through INV_X1" }
puts [format "arrival_ps %.9f" [expr {[[lindex $paths 0] data_arrival_time] * 1.0e12}]]
foreach net {clk observed write_enable address[0] address[1] address[2] write_data[0] write_data[1]} {
    report_net -digits 9 $net
}
'''


def change_capacitance(text, pin, attr):
    name = re.escape(pin)
    pattern = rf'(pin \("?{name}"?\) \{{ [^{{}}]*?)capacitance : [^;]+;'
    changed, count = re.subn(pattern, lambda match: match[1] + attr, text)
    if count != 1:
        raise AssertionError(f'Fault injection must edit exactly one {pin} capacitance')
    return changed


class ShellPinCapacitanceTests(unittest.TestCase):
    def setUp(self):
        self.contract = physical.resolve_member(physical.MASTER)
        self.header = TT_LIBERTY.read_text()
        self.shell = physical.macro_liberty(self.contract, 'max', self.header)

    def test_both_shells_cover_all_input_bits_and_clock_allocation(self):
        for mode in ('min', 'max'):
            with self.subTest(mode=mode):
                shell = physical.macro_liberty(self.contract, mode, self.header)
                caps = physical.check_shell_pin_caps(shell, self.contract)
                self.assertEqual(caps.keys(), set(INPUTS))
                self.assertLess(caps['CLK'] + physical.WIRE_LIMIT_FF, physical.DRIVER_RATING_FF)
                wire = physical.WIRE_LIMIT_FF
                routed_spef.check_load(wire, dict(pin=caps['CLK'], wire=wire, total=caps['CLK'] + wire))
                for pin, ff in caps.items():
                    floor = {'CLK': 27.41, 'CS': 2.43, 'WE': 2.66, 'A': 2.66, 'DIN': 2.92}[pin.split('[')[0]]
                    self.assertGreaterEqual(ff, floor, pin)

    def test_missing_and_understated_capacitance_fail_for_each_input(self):
        for pin in INPUTS:
            below_native_pf = (physical.NATIVE_PIN_MAX_FF[pin] - 0.001) / 1000
            for attr, reason in (('', 'missing or invalid'),
                                 (f'capacitance : {below_native_pf};', 'below native'),
                                 ('capacitance : nan;', 'positive'),
                                 ('capacitance : inf;', 'positive')):
                with self.subTest(pin=pin, attr=attr):
                    bad = change_capacitance(self.shell, pin, attr)
                    with self.assertRaisesRegex(ValueError, rf'{re.escape(pin)}: .*{reason}'):
                        physical.check_shell_pin_caps(bad, self.contract)

    def test_empty_input_inventory_is_rejected(self):
        empty = self.shell.replace('direction : input;', 'direction : output;')
        with self.assertRaisesRegex(ValueError, 'Shell input ports differ'):
            physical.check_shell_pin_caps(empty, self.contract)

    def test_din0_shell_must_cover_native_160_ps_falling_edge(self):
        # This load is above the earlier bound and below the native FF measurement.
        for mode in ('min', 'max'):
            with self.subTest(mode=mode):
                shell = physical.macro_liberty(self.contract, mode, self.header)
                bad = change_capacitance(shell, 'DIN[0]', 'capacitance : 0.00293975;')
                with self.assertRaisesRegex(ValueError, r'DIN\[0\]: .*below native'):
                    physical.check_shell_pin_caps(bad, self.contract)

    def test_over_budget_clock_is_rejected(self):
        bad = change_capacitance(self.shell, 'CLK', 'capacitance : 0.028;')
        with self.assertRaisesRegex(ValueError, 'exceeds the driver budget'):
            physical.check_shell_pin_caps(bad, self.contract)

    def sta_probe(self, work, shell):
        work.mkdir()
        (work / 'cells.lib').symlink_to(TT_LIBERTY)
        (work / 'shell.lib').write_text(shell)
        (work / 'probe.v').write_text(PROBE)
        (work / 'probe.tcl').write_text(STA_SCRIPT)
        result = command([executable('sta'), '-threads', '1', '-exit', 'probe.tcl'], work / 'opensta.log',
                         cwd=work, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(routed_spef.has_diagnostic(result), result.stdout + result.stderr)
        _, body = result.stdout.split('@POWER\n')
        power, timing = body.split('@END_POWER\n')
        switching = routed_power.read_power(power)['drive']['switching'] * 1e6
        arrival, = re.findall(r'^arrival_ps (\S+)$', timing, flags=re.M)
        arrival = float(arrival)
        rows = re.findall(rf'^ sram/(\S+) input \({physical.MASTER}\) ([0-9.]+)$', timing, flags=re.M)
        caps = {pin: float(pf) * 1000 for pin, pf in rows}
        self.assertEqual(len(rows), len(caps), timing)
        self.assertTrue(all(isfinite(value) for value in (switching, arrival, *caps.values())), timing)
        return switching, arrival, caps

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Requires pinned OpenSTA')
    def test_opensta_cs_switching_power_and_arrival(self):
        (ROOT / 'build').mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='sram-shell-caps-', dir=ROOT / 'build') as folder:
            work = Path(folder)
            version = routed_spef.sta_version(executable('sta'), work)
            switching, arrival, sta_caps = self.sta_probe(work / 'native', self.shell)
            unloaded = change_capacitance(self.shell, 'CS', '')
            unloaded_switching, unloaded_arrival, _ = self.sta_probe(work / 'unloaded', unloaded)
        print(f'OpenSTA {version} INV_X1 -> CS ({switching:.6f} uW at 0 fF wire, '
              f'{arrival:.6f} ps at 1 fF wire). Stripped CS ({unloaded_switching:.6f} uW, '
              f'{unloaded_arrival:.6f} ps).', flush=True)
        caps = physical.check_shell_pin_caps(self.shell, self.contract)
        self.assertEqual(sta_caps.keys(), caps.keys())
        for pin, ff in caps.items():
            self.assertAlmostEqual(sta_caps[pin], ff, places=5, msg=pin)
        self.assertAlmostEqual(switching, 0.25 * caps['CS'], places=6)
        self.assertGreater(switching, 0.5)
        self.assertGreater(arrival, 30)
        self.assertEqual(unloaded_switching, 0.0)
        self.assertLess(unloaded_arrival, arrival)
