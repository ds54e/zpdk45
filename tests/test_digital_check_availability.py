# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check reports when digital prerequisites are missing, without running EDA."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.library import LIBERTY_PATH
from tests.library_fixture import file_inventory
from checks import common
from checks.digital import routed
from checks.digital.counter import check as counter
from checks.digital.divider import check as divider
from checks.digital.fracn import qualification as fracn
from checks.digital.platform import check as platform
from checks.digital.ramp import check as ramp
from checks.digital.tools import check as tools


class DigitalCheckAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(common, 'BUILD', self.root/'checks'))
        self.enterContext(patch.dict(os.environ, {'TOOLS_PREFIX': str(self.root/'empty-prefix')}))
        monitor = self.enterContext(patch.object(fracn, 'ProcessMemory'))
        memory = monitor.return_value.__enter__.return_value
        memory.measurements.return_value = {'peak_process_rss_kib': 0}
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Unexpected tool launch')))
        for module in (routed, platform, tools):
            self.enterContext(patch.object(module, 'ROOT', self.root))

    def assert_could_not_run(self, name, run, error):
        report = self.root/f'{name}.json'
        name = f'digital/{name}'
        with (patch('sys.argv', ['check.py', '--out', str(report)]),
              patch('sys.stdout', new_callable=io.StringIO) as output):
            self.assertEqual(common.main(name, run), 2)
        result = json.loads(report.read_text())
        self.assertEqual(result['status'], 'could not run')
        self.assertIn(error, result['error'])
        self.assertEqual(output.getvalue(), f'{name}: could not run\n')

    def test_unbuilt_checks_report_could_not_run(self):
        for name, check in (('counter', counter), ('fracn', fracn), ('platform', platform), ('ramp', ramp)):
            with self.subTest(check=name):
                self.assert_could_not_run(name, check.run, 'Missing installed platform RC')

    def test_routed_checks_with_missing_tools_report_could_not_run(self):
        rc = self.root/'build/pdk/libs.tech/openroad/rc.tcl'
        rc.parent.mkdir(parents=True)
        rc.touch()
        file_inventory(self.root/'build/pdk'/LIBERTY_PATH)
        for name, check, error in (
                ('counter', counter, 'Missing tool: yosys'),
                ('divider', divider, 'Missing tool: yosys'),
                ('fracn', fracn, 'Missing tool: yosys'),
                ('ramp', ramp, 'Missing tool: yosys'),
                ('platform', platform, 'missing digital tool: openroad')):
            with self.subTest(check=name):
                self.assert_could_not_run(name, check.run, error)

    def test_tools_check_without_tool_prefix_reports_could_not_run(self):
        file_inventory(self.root/'build/pdk'/LIBERTY_PATH)
        self.assert_could_not_run('tools', tools.run, 'missing prefix program: yosys')
