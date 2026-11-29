# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the fractional-N stimulus and qualification decisions."""
import json
from pathlib import Path
import resource
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks import common
from checks.digital.fracn import functional, qualification
from generators.digital.flow import choices
from tests.librelane_steps import check_fracn_control_inventory, check_fracn_resident_memory


class WideDividerTest(unittest.TestCase):
    def test_wide_integer_is_exercised_with_an_active_fraction(self):
        wave = functional.boundary_stimulus()
        registers = {}
        writes = sorted(wave.writes.items())
        for index, (cycle, (address, value)) in enumerate(writes):
            registers[address] = value
            if address == functional.INTEGER and value == functional.WIDE_MODULUS:
                break
        else:
            self.fail('Wide divider load missing')
        self.assertGreater(value, 4096)
        self.assertEqual(registers[functional.MODE], 3)
        self.assertEqual(registers[functional.FRACTION], functional.SCALE // 2)
        # Both the base and incremented moduli must reach a completed tick.
        self.assertGreaterEqual(writes[index + 1][0] - cycle, 4 * (value + 1))


class PoweredRowsTest(unittest.TestCase):
    VDD_RAIL = '    + ROUTED m1 5 + SHAPE FOLLOWPIN ( 20 50 ) ( 100 50 )\n'
    VSS_RAIL = '    + ROUTED m1 5 + SHAPE FOLLOWPIN ( 20 30 ) ( 100 30 )\n'
    DEFINITION = (
        'ROW ROW_0 site 20 30 N DO 8 BY 1 STEP 10 0 ;\n'
        'SPECIALNETS 2 ;\n'
        '  - VDD ( * VDD ) + USE POWER\n' + VDD_RAIL + '    ;\n'
        '  - VSS ( * VSS ) + USE GROUND\n' + VSS_RAIL + '    ;\n'
        'END SPECIALNETS\nEND DESIGN\n'
    )

    def test_each_supply_needs_an_active_followpin(self):
        self.assertEqual(qualification.powered_rows(self.DEFINITION, 20, 'm1'), 1)
        for net, rail in (('VDD', self.VDD_RAIL), ('VSS', self.VSS_RAIL)):
            for replacement in ('# ' + rail, ''):
                definition = self.DEFINITION.replace(rail, replacement)
                with (self.subTest(net=net, commented=bool(replacement)),
                      self.assertRaisesRegex(
                          AssertionError, f'^Incomplete {net} followpins across the placement rows$')):
                    qualification.powered_rows(definition, 20, 'm1')

    def test_comments_do_not_add_rails_or_delimit_special_nets(self):
        for placement, definition in (
            ('before section', '# SPECIALNETS 0 ; END SPECIALNETS\n' + self.DEFINITION),
            ('inside net', self.DEFINITION.replace(
                self.VDD_RAIL, self.VDD_RAIL.rstrip('\n') +
                ' # NEW m1 5 + SHAPE FOLLOWPIN ( 0 60 ) ( 80 60 )\n')),
            ('between nets', self.DEFINITION.replace('  - VSS', '# END SPECIALNETS\n  - VSS')),
        ):
            with self.subTest(placement=placement):
                self.assertEqual(qualification.powered_rows(definition, 20, 'm1'), 1)

    def test_hash_in_a_name_or_quoted_value_preserves_active_routes(self):
        definition = self.DEFINITION.replace('ROW_0', 'ROW_0#tag').replace(
            '( * VDD )', '( tap#0 VDD )').replace(
            self.VDD_RAIL, self.VDD_RAIL +
            '    + PROPERTY note "# NEW m1 5 + SHAPE FOLLOWPIN ( 0 60 ) ( 80 60 ) ; END SPECIALNETS"\n')
        self.assertEqual(qualification.powered_rows(definition, 20, 'm1'), 1)


class QualificationReportTest(unittest.TestCase):
    def test_librelane_handoff_requires_control_inventory(self):
        check_fracn_control_inventory(self)

    def test_librelane_checks_resident_memory_at_the_kib_boundary(self):
        with patch.dict(sys.modules, {
            'checks.digital.librelane.handoffs': SimpleNamespace(verify_handoffs=None),
            'generators.digital.librelane.flow': SimpleNamespace(load_flow=None, start_flow=None),
        }):
            check_fracn_resident_memory(self)

    def test_fracn_checks_resident_memory_at_the_kib_boundary(self):
        passing_kib = choices.FRACN_PEAK_RSS_LIMIT_BYTES // 1024
        address_limit = choices.FRACN_ADDRESS_SPACE_BYTES
        for peak, status in ((passing_kib, 'pass'), (passing_kib + 1, 'fail')):
            with self.subTest(peak_process_rss_kib=peak), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                report = work/'result.json'
                resources = {'peak_process_rss_kib': peak, 'sampled_tool_peak_rss_kib': {'klayout': peak}}
                with (patch.object(common, 'BUILD', work/'checks'),
                      patch('sys.argv', ['check.py', '--out', str(report)]),
                      patch.object(resource, 'getrlimit', return_value=(resource.RLIM_INFINITY,) * 2),
                      patch.object(resource, 'setrlimit') as set_limit,
                      patch.object(qualification, 'ProcessMemory') as monitor,
                      patch.object(qualification, 'run_example') as example):
                    monitor.return_value.__enter__.return_value.measurements.return_value = resources
                    example.return_value = {'counts': {}, 'measurements': {}, 'tool_versions': {}}
                    self.assertEqual(qualification.main(), 0 if status == 'pass' else 1)
                result = json.loads(report.read_text())
                set_limit.assert_called_once_with(resource.RLIMIT_AS, (address_limit, address_limit))
                self.assertEqual(example.call_args.kwargs, {'hold_dont_touch': ('reset_sample',)})
                self.assertEqual(result['status'], status)
                self.assertEqual(result['counts'], {})
                self.assertEqual(result['measurements'], resources)
                if status == 'fail':
                    self.assertRegex(result['error'], 'exceeded .* of resident memory')

    def test_hold_qualification_requires_each_margin_and_protected_net(self):
        repair = 'HOLD_PROTECTED_NET reset_sample\nHOLD_BEFORE\nworst slack min 0.020\nHOLD_BUFFERS 0\n'
        direct = 'HOLD_DIRECT 0.020 launch/Q capture/D\n'
        check = (f'HOLD_AFTER\nworst slack min 0.020\n{direct}'
                 'HOLD_OTHER\nworst slack min 0.031\n')
        counts = qualification.hold_margins(repair, check, 0)
        self.assertEqual(counts['estimated_hold_direct_ns'], 0.020)
        self.assertEqual(counts['estimated_hold_other_ns'], 0.031)
        self.assertEqual(qualification.hold_margins(
            repair + 'HOLD_DIRECT none\n',
            check + 'HOLD_DIRECT_REPAIR_BEFORE 0.010\nnote HOLD_DIRECT none\n', 0), counts)
        protection = 'HOLD_PROTECTED_NET reset_sample\n'
        controls = (
            (repair.removeprefix(protection), check, 0, 'synchronizer hold protection'),
            (protection + repair, check, 0, 'synchronizer hold protection'),
            (repair.replace('reset_sample', 'running'), check, 0, 'synchronizer hold protection'),
            (repair, check.replace('HOLD_DIRECT 0.020', 'HOLD_DIRECT 0.013'), 0,
             'Estimated fast-corner direct hold margin missed'),
            (repair, check.replace('0.031', '0.024'), 0, 'fast-corner hold margin'),
            (repair, check.replace('HOLD_DIRECT', 'OMITTED'), 0, 'direct hold margin report'),
            (repair, check, 1, 'buffer report disagrees'),
        )
        for repair_log, check_log, buffers, reason in controls:
            with self.subTest(reason=reason), self.assertRaisesRegex(AssertionError, reason):
                qualification.hold_margins(repair_log, check_log, buffers)

        for records in ('HOLD_DIRECT none\n' + direct, direct + 'HOLD_DIRECT none\n',
                        direct + '  HOLD_DIRECT\n', 'HOLD_DIRECT none\n',
                        'HOLD_DIRECT 0.020 launch/Q\n', 'HOLD_DIRECT 1e999 launch/Q capture/D\n',
                        'HOLD_DIRECT 0.02e launch/Q capture/D\n'):
            with (self.subTest(records=records),
                  self.assertRaisesRegex(AssertionError, 'direct hold margin report')):
                qualification.hold_margins(repair, check.replace(direct, records), 0)
