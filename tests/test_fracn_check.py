# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the wide divider stimulus at the serial register interface."""
import unittest
from unittest.mock import patch

from checks.digital.fracn import functional, qualification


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


class QualificationReportTest(unittest.TestCase):
    def test_fracn_uses_shared_limits_and_reports_resources_as_measurements(self):
        with patch.object(qualification, 'ProcessMemory') as monitor, patch.object(
                qualification, 'run_example', return_value={'counts': {}, 'measurements': {}}) as example:
            resources = {'peak_process_rss_kib': 1, 'sampled_tool_peak_rss_kib': {'klayout': 1}}
            monitor.return_value.__enter__.return_value.measurements.return_value = resources
            result = qualification.run(None)
        self.assertEqual(example.call_args.kwargs, {'hold_dont_touch': ('reset_sample',)})
        self.assertEqual(result['counts'], {})
        self.assertEqual(result['measurements'], resources)

    def test_hold_qualification_requires_each_margin_and_protected_net(self):
        repair = 'HOLD_PROTECTED_NET reset_sample\nHOLD_BEFORE\nworst slack min 0.020\nHOLD_BUFFERS 0\n'
        check = ('HOLD_AFTER\nworst slack min 0.020\nHOLD_DIRECT 0.020 launch/Q capture/D\n'
                 'HOLD_OTHER\nworst slack min 0.031\n')
        counts = qualification.hold_margins(repair, check, 0)
        self.assertEqual(counts['estimated_hold_direct_ns'], 0.020)
        self.assertEqual(counts['estimated_hold_other_ns'], 0.031)
        protection = 'HOLD_PROTECTED_NET reset_sample\n'
        controls = (
            (repair.removeprefix(protection), check, 0, 'synchronizer hold protection'),
            (protection + repair, check, 0, 'synchronizer hold protection'),
            (repair.replace('reset_sample', 'running'), check, 0, 'synchronizer hold protection'),
            (repair, check.replace('HOLD_DIRECT 0.020', 'HOLD_DIRECT 0.013'), 0, 'direct hold margin'),
            (repair, check.replace('0.031', '0.024'), 0, 'fast-corner hold margin'),
            (repair, check.replace('HOLD_DIRECT', 'OMITTED'), 0, 'direct hold margin report'),
            (repair, check, 1, 'buffer report disagrees'),
        )
        for repair_log, check_log, buffers, reason in controls:
            with self.subTest(reason=reason), self.assertRaisesRegex(AssertionError, reason):
                qualification.hold_margins(repair_log, check_log, buffers)
